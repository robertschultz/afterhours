"""Translate Hyphy Engine deck and mixer operations to VirtualDJ OSC."""
from contextlib import contextmanager
from hyphy_engine.paths import setting

from hyphy_engine.catalog import locator_digest, recording_id
from hyphy_engine.dj_bridge import VirtualDJ
from hyphy_engine.playback import PlaybackError

LOOP_BACK_SETTING = "setting 'loopBackMode'"

# Field names are independent of wire commands and return normalized identities.
READ_FIELDS = {
    'deck_count': ('get_decks', None),
    'deck_number': ('get_deck', None),
    'crossfader': ('crossfader', None),
    'crossfader_side': ("cross_assign '{}'", 'bool'),
    'playing': ('play', 'bool'),
    'loaded': ('loaded', 'bool'),
    'load_error': ('deck_has_error', 'bool'),
    'recording_id': ('get_filepath', 'text'),
    'selection_id': ('get_filepath', 'text'),
    'title': ('get_title', 'text'),
    'artist': ('get_artist', 'text'),
    'bpm': ('get_bpm', None),
    'original_bpm': ('get_bpm absolute', None),
    'key': ('get_key', 'text'),
    'first_beat_ms': ('get_firstbeat', None),
    'local_first_beat_ms': ('get_firstbeat_local', None),
    'position_ms': ('get_time elapsed absolute', None),
    'duration_ms': ('get_time total absolute', None),
    'beat_position': ('get_beatpos', None),
    'bar_phase': ('get_beat_bar', None),
    'signal_level': ('get_vu_meter', None),
    'source_signal_level': ('get_level_peak', None),
    'pre_fader_signal_level': ('get_level', None),
    'synced': ('is_sync', 'bool'),
    'master_deck': ('masterdeck', 'bool'),
    'linked_pitch': ('pitch_lock', 'bool'),
    'pitch_range': ('pitch_range', None),
    'pitch_slider': ('pitch', None),
    'variable_beat_grid': ('is_fluid', 'bool'),
    'tempo_stabilizer': ('bpm_stabilizer', 'bool'),
    'loop_active': ('loop', 'bool'),
    'loop_beats': ('get_active_loop', None),
    'loop_start_ms': ('get_loop_in_time', None),
    'loop_end_ms': ('get_loop_out_time', None),
    'loop_back': (LOOP_BACK_SETTING, 'text'),
    'loop_roll_mode': ('loop_roll_mode', 'bool'),
    'internal_mixer': ('mixermode', 'bool'),
    'eq_bypassed': ('fake_eq', 'bool'),
    'mixer_bypassed': ('fake_mixer', 'bool'),
    'stem_quality': ('has_stems "2.0"', 'bool'),
    'stems_ready': ('has_stems "ready"', 'bool'),
}
CONTROLS = frozenset(('eq_low_freq', 'eq_mid_freq', 'eq_high_freq', 'level', 'stem Vocal', 'stem Instru', 'filter'))
ACTION_TEMPLATES = {
    'start': 'play',
    'start_synced': 'play_sync',
    'pause': 'pause',
    'unload': 'unload',
    'key_lock': 'master_tempo on',
    'set_master_deck': 'masterdeck on',
    'seek_first_beat': 'goto_first_beat',
    'seek_beats': 'goto +{:d}',
    'seek_fraction': 'goto {:.9f}%',
    'set_bpm': 'set_bpm {:.6f}',
    'set_pitch_ratio': 'pitch {:.6f}%',
    'reset_pitch': 'pitch 100%',
    'stabilize_tempo': 'bpm_stabilizer on',
    'set_crossfader': 'crossfader {:d}%',
    'enter_loop': 'loop {:d}',
    'exit_loop': 'loop_exit',
    'cancel_ramp': "repeat_stop '{}'",
}
RAMP_CONTROLS = CONTROLS | {'pitch_slider', 'crossfader'}


def deck_prefix(deck):
    if deck is None:
        return ''
    if type(deck) is not int or not 1 <= deck <= 4:
        raise ValueError('Deck must be 1 to 4.')
    return f'deck {deck} '


def ramp_name(name):
    # The core owns these names. Never accept a quote or delimiter on the wire.
    if not isinstance(name, str) or not name.isascii() or not name.startswith('hyphy_engine_') or not name.replace('_', '').isalnum():
        raise ValueError('Invalid owned ramp name.')
    return name


def native_read(query, client, reading):
    if reading.field == 'control':
        if reading.argument not in CONTROLS:
            raise ValueError('Unknown mixer control.')
        script, kind = reading.argument, None
    else:
        script, kind = READ_FIELDS[reading.field]
        if reading.argument is not None:
            if reading.field != 'crossfader_side' or reading.argument not in ('left', 'right'):
                raise ValueError('Invalid deck observation argument.')
            script = script.format(reading.argument)
    value = query(client, deck_prefix(reading.deck) + script, kind)
    if reading.field == 'loop_back':
        # Smart starts the loop at the playhead when activated on a paused deck.
        mode = value.strip().lower() if isinstance(value, str) else None
        if mode not in ('no', 'smart', 'yes'):
            raise PlaybackError('VirtualDJ did not confirm its loop-back setting.')
        return mode == 'yes'
    if reading.field in ('recording_id', 'selection_id'):
        digest = locator_digest(str(value))
        return recording_id('virtualdj', digest) if reading.field == 'recording_id' else digest
    return value


def native_action(action):
    kind, args = action.kind, action.args
    prefix = deck_prefix(action.deck)
    if kind == 'enter_continuous_loop_if_paused':
        length, = args
        if action.deck is None or type(length) is not int or length not in (4, 8):
            raise ValueError('Invalid paused loop length or deck.')
        loop = f'{prefix}loop {length}'
        return (f'{prefix}play ? nothing : {prefix}loop ? nothing : '
                f'{prefix}loop_roll_mode ? nothing : '
                f"{prefix}param_equal `{LOOP_BACK_SETTING}` 'no' ? {loop} : "
                f"{prefix}param_equal `{LOOP_BACK_SETTING}` 'smart' ? {loop} : nothing")
    if kind == 'unload_if_paused':
        return prefix + 'play ? nothing : ' + prefix + 'unload'
    if kind == 'seek_fraction_if_paused':
        fraction, = args
        if action.deck is None or type(fraction) not in (int,float) or not 0 <= fraction <= 1:
            raise ValueError('Invalid paused seek fraction or deck.')
        return f'{prefix}play ? nothing : {prefix}goto {fraction*100:.9f}%'
    if kind == 'set_control':
        control, amount = args
        if control not in CONTROLS:
            raise ValueError('Unknown mixer control.')
        return f'{prefix}{control} {amount * 100:.4f}%' if control != 'filter' else f'{prefix}filter {amount * 100:g}%'
    if kind == 'ramp':
        name, control, target_deck, start, end, beats = args
        if control not in RAMP_CONTROLS:
            raise ValueError('Unknown ramp target.')
        # OSC expects slider positions rather than BPM or pitch percentage.
        command = 'pitch' if control == 'pitch_slider' else control
        digits = 9 if control == 'pitch_slider' else 6
        return (f"{prefix}repeat_start_fade '{ramp_name(name)}' {start:.{digits}f} {end:.{digits}f} {beats:d}bt"
                f" & {deck_prefix(target_deck)}{command}")
    if kind == 'cancel_ramp':
        args = (ramp_name(args[0]),)
    elif kind == 'set_pitch_ratio':
        args = (args[0] * 100,)
    elif kind == 'set_crossfader':
        args = (round(args[0] * 100),)
    elif kind == 'seek_fraction':
        args = (args[0] * 100,)
    return prefix + ACTION_TEMPLATES[kind].format(*args)


class VirtualDJPlayback:
    name = 'VirtualDJ'

    def __init__(self, port=7474, client_factory=VirtualDJ):
        self.port = port
        self.client_factory = client_factory

    @contextmanager
    def connect(self, *, timeout, budget_seconds=None):
        options = {'timeout': timeout}
        if budget_seconds is not None:
            options['budget_seconds'] = budget_seconds
        with self.client_factory(self.port, **options) as client:
            yield VirtualDJConnection(client)


class VirtualDJConnection:
    supports_local_first_beat = True
    supports_stems = True
    supports_continuous_loops = True
    supports_pre_fader_signal = True

    def __init__(self, client):
        self.client = client
        # The deck peak is documented upstream of master volume. Hosts opt
        # in while the peak with a closed crossfader is validated in practice.
        self.supports_source_signal = setting('MEASURED_TRANSITIONS') == '1'

    def read(self, reading):
        return native_read(lambda c, script, kind: c.query(script, kind), self.client, reading)

    def execute(self, *actions):
        return self.client.send(' & '.join(native_action(action) for action in actions))

    def status(self):
        return self.client.status()

    def guarded_opening_dispatch(self, deck_count, script, *, selection_id, dispatch):
        """Run one recovery write only while the complete booth is paused."""
        if type(deck_count) is not int or deck_count not in (2,4):
            raise ValueError('Opening recovery requires an exact native deck roster.')
        if isinstance(script,tuple):
            script=' & '.join(native_action(action) for action in script)
        client=self.client
        marker='$hyphy_engine_opening_gate'
        slot='$hyphy_engine_opening_recording'
        lookup=f"get_var '{slot}'"

        def receipt():
            try:
                return float(client.query(f"get_var '{marker}'",'text'))
            except (TypeError,ValueError):
                return None

        prior=receipt()
        if prior not in (0,2,3,4,5):
            raise PlaybackError('The native opening guard receipt could not be verified.')
        accepted=4 if prior in (2,3) else 2
        rejected=accepted+1
        reject=f"set_var '{marker}' {rejected}"
        confirm=f"set_var '{marker}' {accepted}"
        clear=f"set_var '{slot}' 0"
        if selection_id is not None:
            reject=f"( {clear} & {reject} )"
            confirm=f'{clear} & {confirm}'
        command=f"( {script} & {confirm} )"
        if selection_id is not None:
            command=(f"param_equal `deck 1 get_filepath` `{lookup}` ? {command} : {reject}")
            command=f'deck 1 deck_has_error ? {reject} : {command}'
        command=f"param_equal `crossfader` 0% ? {command} : {reject}"
        for deck in range(deck_count,0,-1):
            command=f'deck {deck} play ? {reject} : {command}'
        command=f'automix ? {reject} : {command}'
        command=f"param_equal `get_decks` {deck_count} ? ( {command} ) : {reject}"

        staged=False
        try:
            if selection_id is not None:
                locator=client.query('deck 1 get_filepath','text')
                if not isinstance(locator,str) or not locator or locator_digest(locator)!=selection_id:
                    raise PlaybackError('The confirmed fallback recording changed before dispatch.')
                staged=True
                client.send_text(f"set_var '{slot}'",locator)
                if client.query(lookup,'text')!=locator:
                    raise PlaybackError('The exact fallback recording guard could not be staged.')
            address=dispatch(command)
            outcome=receipt()
            if outcome in (accepted,rejected):staged=False
            if outcome==rejected:
                raise PlaybackError('The native opening guard saw a change. Playback was not started.')
            if outcome!=accepted:
                raise PlaybackError('Opening dispatch could not be confirmed. No repeat command was sent.')
            return address
        finally:
            if staged:
                try:client.send(clear)
                except (PlaybackError,OSError):
                    raise PlaybackError('The native opening guard cleanup is unconfirmed. No command was repeated.') from None

    def console_controls(self, deck, loaded):
        from hyphy_engine.vdj_controls import bounded_controls

        return bounded_controls(self.client, deck, loaded)

    def refresh_console_controls(self, deck, cached):
        from hyphy_engine.vdj_controls import live_controls

        return live_controls(self.client, deck, cached)

    def control(self, data):
        from hyphy_engine.vdj_controls import perform_control

        return perform_control(self.client, data)

    def __getattr__(self, name):
        # The optional catalog and spare-deck plugin adapters also share the
        # open transport and use its OSC-specific methods directly.
        return getattr(self.client, name)
