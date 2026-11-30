"""Playback contract for DJ software adapters.

A connection is scoped to one engine operation. It must honor the caller's
time budget and raise PlaybackError for unavailable or inconclusive readings.
No command may be retried automatically when delivery is uncertain.
"""
from dataclasses import dataclass
from typing import ContextManager, Protocol


class PlaybackError(RuntimeError):
    """The engine could not dispatch or verify an operation."""


class PlaybackReadTimeout(PlaybackError):
    """A read-only request produced no matching reply before its timeout."""


def as_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str) and value.lower() in ("true", "false", "0", "1"):
        return value.lower() in ("true", "1")
    raise PlaybackError("The playback adapter did not return a definite boolean state")


@dataclass(frozen=True)
class Reading:
    """Read a semantic engine field, optionally addressed to one deck.

    Reads use logical deck numbers 1–4. Boolean fields report observed state,
    or raise PlaybackError on uncertainty. Return BPM for bpm/original_bpm,
    signed milliseconds for position_ms/first_beat_ms, milliseconds for
    duration_ms/loop_start_ms/loop_end_ms, beats for beat_position/loop_beats, and values
    in [0, 1] for crossfader, bar_phase (one four-beat bar), signal_level
    and normalized mixer controls. pitch_range is the positive fractional
    limit around zero pitch. pitch_slider is normalized with .5 at zero pitch.

    local_first_beat_ms is optional. Adapters exposing
    supports_local_first_beat report the current phrase onset in original
    signed milliseconds. This is only a first-beat witness at beat zero.

    source_signal_level is optional. It reports a normalized signal peak
    before the channel is opened into the mix. Adapters that can read it
    while the crossfader is closed expose supports_source_signal=True.

    pre_fader_signal_level is optional. Adapters exposing
    supports_pre_fader_signal report normalized deck activity upstream of
    channel level and crossfader attenuation. This reading does not establish
    pre-EQ signal, audible master output, or a separate headphone route.

    selection_id is the opaque digest used by the recording loader;
    recording_id is the same digest with its adapter namespace. Neither
    carries a provider credential or location. control takes a mixer control
    name: eq_low_freq, eq_mid_freq, eq_high_freq, level, filter, and additionally
    stem Vocal and stem Instru when supports_stems is true. crossfader_side
    takes 'left' or 'right' and returns whether the addressed deck is assigned
    there.
    """
    field: str
    deck: int | None = None
    argument: str | int | None = None


@dataclass(frozen=True)
class Action:
    """Dispatch one explicit transport, mixer, or beat-grid operation.

    start, start_synced, pause, unload, unload_if_paused, set_master_deck,
    key_lock, seek_first_beat, reset_pitch, stabilize_tempo and exit_loop take
    no args. unload_if_paused must check playback at dispatch in the backend.
    seek_beats takes an integer relative offset. seek_fraction and
    seek_fraction_if_paused take a fraction of recording duration. The latter
    must check playback at dispatch. set_bpm takes the native-grid BPM and
    set_pitch_ratio the playback/native tempo ratio. set_crossfader takes a
    normalized position.
    set_control takes the mixer control name and normalized position.
    enter_loop takes a beat count. enter_continuous_loop_if_paused requires an
    idle paused deck in forward continuous-loop mode at dispatch. cancel_ramp
    takes an owned ramp name.
    ramp takes (name, control, target_deck, start, end, beats). Its deck is
    the beat clock, which can differ from its target deck. Crossfader ramps
    have target_deck None, and tempo ramps target pitch_slider. Software must
    schedule ramps against its beat clock.
    """
    kind: str
    deck: int | None = None
    args: tuple = ()


class PlaybackConnection(Protocol):
    supports_stems: bool

    def read(self, reading: Reading):
        """Return the observed value, or raise PlaybackError."""

    def execute(self, *actions: Action):
        """Dispatch the ordered group once. Preserve any paused-deck guard."""

    def status(self) -> dict:
        """Return {'automix': bool, 'decks': [{'playing': bool}, ...]}.

        automix is true whenever the software has its own automated mixing
        active. A missing deck state is an observation error, not a pause.
        """

    def console_controls(self, deck: int, loaded: bool) -> dict:
        """Return a console snapshot with sampledAt and unavailable fields.

        sampledAt is Unix seconds. Include durationMs or originalBpm when
        available. Return a partial snapshot if hardware lacks UI controls.
        """

    def refresh_console_controls(self, deck: int, cached: dict) -> dict:
        """Refresh the cached console controls with current readbacks."""

    def control(self, data: dict) -> dict:
        """Validate current recording and dispatch at most one manual action.

        The request carries control, deck, expectedTrackId and observedAt, plus
        value or slot where relevant. Return control, sent, verified and
        message. Verify the loaded recording and the requested readback. An
        uncertain result must leave verified false and must not replay it.
        """


class PlaybackBackend(Protocol):
    name: str

    def connect(self, *, timeout: float,
                budget_seconds: float | None = None) -> ContextManager[PlaybackConnection]:
        """Open an exclusive addressed connection for the current operation."""


def _method(client, name):
    # Legacy transport fakes are allowed to expose only query/send.
    return getattr(client, name) if callable(getattr(type(client), name, None)) else None


def read_playback(client, reading, *, query=None):
    method = _method(client, 'read')
    if method:
        return method(reading) if query is None else query(client, reading)
    from hyphy_engine.virtualdj_playback import native_read

    return native_read(query or (lambda c, script, kind: c.query(script, kind)), client, reading)


def execute_playback(client, *actions, send=None):
    method = _method(client, 'execute')
    if method:
        return method(*actions) if send is None else send(client, actions)
    from hyphy_engine.virtualdj_playback import native_action

    script = ' & '.join(native_action(action) for action in actions)
    return client.send(script) if send is None else send(client, script)


def console_controls(client, deck, loaded):
    method = _method(client, 'console_controls')
    if method:
        return method(deck, loaded)
    from hyphy_engine.vdj_controls import bounded_controls

    return bounded_controls(client, deck, loaded)


def refresh_console_controls(client, deck, cached):
    method = _method(client, 'refresh_console_controls')
    if method:
        return method(deck, cached)
    from hyphy_engine.vdj_controls import live_controls

    return live_controls(client, deck, cached)


def console_control(client, data):
    method = _method(client, 'control')
    if method:
        return method(data)
    from hyphy_engine.vdj_controls import perform_control

    return perform_control(client, data)
