"""One addressed fade from a manually playing VirtualDJ deck to a requested opener."""

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from math import isfinite
from secrets import randbelow
from time import monotonic

from hyphy_engine import deck_rotation
from hyphy_engine.catalog import locator_digest, recording_digest
from hyphy_engine.curated_opening import MIN_DURATION_SECONDS, REISSUE_DURATION_TOLERANCE_SECONDS
from hyphy_engine.dj_bridge import BridgeDeadlineReached
from hyphy_engine.native_sources import catalog_reference, exact_native_catalog_reference
from hyphy_engine.playback import Action, PlaybackError, PlaybackReadTimeout, Reading, as_bool, read_playback
from hyphy_engine.virtualdj_playback import native_action
from hyphy_engine.vdj_mixing import CONTROLS, TransitionMixer

GAIN_FLOOR = .1
SIGNAL_FLOOR = .01
FADE_STEPS = 8
FADE_STEP_SECONDS = .34
MINIMUM_PREPARATION_SECONDS = 12
MIXER_EPSILON = .003
RELEASE_READ_SECONDS = .9
RELEASE_READ_INTERVAL = .10
RELEASE_READ_ATTEMPTS = 4
RELEASE_UNCONFIRMED = 'The fade reached the requested deck. VirtualDJ did not confirm the Pause of the original deck.'
GUARD = '$hmo'
SLOTS = ('$hm0', '$hm1')
NATIVE_SCRIPT_LIMIT = 950
SERVICE_ROOTS = {'beatport': 'beatport:', 'apple-music': 'applemusic:'}


class OpenerAudioFailed(PlaybackError):
    """A definite loss of signal or advancement on the requested opener."""


class ManualReleasePending(PlaybackError):
    """The fade reached its endpoint, but the original deck's Pause is unverified."""


def number(value, low, high, label):
    if type(value) not in (int, float) or not isfinite(value) or not low <= value <= high:
        raise PlaybackError(f'The native {label} could not be verified.')
    return float(value)


def _confirmed_network_locator(client, deck, identifier):
    locator = client.query(f'deck {deck} get_filepath', 'text')
    if (not isinstance(locator, str) or catalog_reference(locator)[0] is None
            or locator_digest(locator) != recording_digest(identifier, namespace='virtualdj')):
        raise PlaybackError('Manual handoff needs confirmed streaming records on the two addressed decks.')
    return locator


def capture(session, client, expected=None):
    """Read the exact manual playing deck and bind the opposite paused occupant."""
    read = lambda field, deck=None, arg=None: session.read(client, field, deck, arg)
    count = read('deck_count')
    if type(count) not in (int, float) or count not in (2, 4):
        raise PlaybackError('The full physical deck roster could not be verified.')
    physical = tuple(range(1, int(count) + 1))
    if any(read('deck_number', deck) != deck for deck in physical):
        raise PlaybackError('The physical decks do not have unique, addressable numbers.')
    if (as_bool(read('automix')) or as_bool(read('linked_pitch')) or not as_bool(read('internal_mixer'))
            or as_bool(read('eq_bypassed')) or as_bool(read('mixer_bypassed'))
            or as_bool(client.query('crossfader_disable','bool')) or as_bool(client.query('crossfader_hamster','bool'))):
        raise PlaybackError('Manual handoff needs the internal mixer and normal crossfader routing with Automix and linked pitch off.')
    playing = [deck for deck in physical if as_bool(read('playing', deck))]
    if len(playing) != 1 or playing[0] not in deck_rotation.TWO:
        raise PlaybackError('Manual handoff needs exactly one playing deck on A or B.')
    outgoing = playing[0]
    incoming = deck_rotation.following(outgoing)
    if any(not as_bool(read('crossfader_side', deck, deck_rotation.side(deck)))
           or as_bool(read('crossfader_side', deck, deck_rotation.side(3-deck))) for deck in (outgoing, incoming)):
        raise PlaybackError('The two native decks are not assigned to opposite crossfader lanes.')
    cross = number(read('crossfader'), 0, 1, 'crossfader')
    if abs(cross - deck_rotation.crossfader_end(incoming)) <= MIXER_EPSILON:
        raise PlaybackError('The manual deck must be routed to the master before a handoff.')
    current = read('recording_id', outgoing)
    incoming_loaded = as_bool(read('loaded', incoming))
    occupant = read('recording_id', incoming) if incoming_loaded else None
    if (not as_bool(read('loaded', outgoing)) or as_bool(read('load_error', outgoing))
            or as_bool(read('loop_active', outgoing))
            or not recording_digest(current, namespace='virtualdj')
            or incoming_loaded and not recording_digest(occupant, namespace='virtualdj')):
        raise PlaybackError('The manual deck or its paused neighbor could not be verified.')
    level = number(read('control', outgoing, 'level'), GAIN_FLOOR, 1, 'manual channel level')
    witness = {'deck': outgoing, 'id': current, 'crossfader': cross, 'incomingDeck': incoming,
               'incomingId': occupant, 'deckCount': int(count), 'outgoingLevel': level}
    if expected and any(
            abs(witness[key] - expected[key]) > MIXER_EPSILON if key in ('crossfader', 'outgoingLevel')
            else witness[key] != expected[key]
            for key in witness if key in expected):
        raise PlaybackError('The manually playing deck or its paused neighbor changed. No handoff was started.')
    _confirmed_network_locator(client, outgoing, current)
    if incoming_loaded:
        _confirmed_network_locator(client, incoming, occupant)
    return witness


def _receipt(client):
    value = client.query(f"get_var '{GUARD}'", 'text')
    try:
        return float(value) if type(value) in (int, float, str) else None
    except ValueError:
        return None


@contextmanager
def _stage_locators(client, pair, ids):
    """Stage only private, identity-checked locators for the native predicates."""
    staged = []
    try:
        for deck, identifier, slot in zip(pair, ids, SLOTS, strict=True):
            if identifier is None:
                continue
            locator = _confirmed_network_locator(client, deck, identifier)
            staged.append(slot)
            client.send_text(f"set_var '{slot}'", locator)
            if client.query(f"get_var '{slot}'", 'text') != locator:
                raise PlaybackError('The native recording guard could not be staged.')
        yield
    finally:
        cleared = True
        for slot in staged:
            try:
                client.send(f"set_var '{slot}' 0")
                cleared = client.query(f"get_var '{slot}'", 'text') in (0, '0', '0.0') and cleared
            except (PlaybackError, OSError):
                cleared = False
        if not cleared:
            raise PlaybackError('Private native recording guard cleanup is unconfirmed. No command was repeated.')


@dataclass(frozen=True)
class NativeGuard:
    session: object
    client: object
    witness: dict
    folder_id: str
    root: str
    authorize: object
    authorize_safety: object = None

    @property
    def pair(self):
        return self.witness['deck'], self.witness['incomingDeck']

    def dispatch(self, script, ids, *, playing, cross, incoming_level=None, prepare=False):
        return self._dispatch(script, ids, playing=playing, cross=cross,
                              incoming_level=incoming_level,prepare=prepare)

    def _dispatch(self, script, ids, *, playing, cross, incoming_level=None, prepare=False, recovery=False,
                  routing=False, release=False, starting=False):
        """Use an atomic native predicate so a stale read cannot pause a changed deck."""
        first, second = self.pair
        count = self.witness['deckCount']
        ready = 3 * (randbelow(999_999) + 1)
        accepted, skipped = ready + 1, ready + 2
        reject = f"set_var '{GUARD}' {skipped}"
        loading = incoming_level is None
        forbid = ['automix']
        require = [f'get_decks {count}', f'param_equal `crossfader` {cross * 100:.8g}%']
        for deck in range(1, count + 1):
            (require if deck in playing else forbid).append(f'deck {deck} play')
        for deck, identifier, slot in zip(self.pair, ids, SLOTS, strict=True):
            if identifier is None:
                forbid.append(f'deck {deck} loaded')
            else:
                require.append(f"param_equal `deck {deck} get_filepath` `get_var '{slot}'`")
        if loading:
            require.append(f'param_equal `get_browsed_folder_path` "{self.root}"')
        else:
            require.extend(('mixermode', f'param_equal `deck {first} level` {self.witness["outgoingLevel"] * 100:.8g}%',
                            f'param_equal `deck {second} level` {incoming_level * 100:.8g}%'))
            forbid.append('fake_mixer')
            for deck in self.pair:
                require.append(f"deck {deck} cross_assign '{deck_rotation.side(deck)}'")
            if not recovery:
                forbid.append(f'deck {second} deck_has_error')
            if prepare:
                forbid.append('pitch_lock')
            else:
                forbid.append(f'deck {second} pfl')
            if starting:
                require.append(f'deck {second} key_lock')
                forbid.extend(f'deck {deck} loop' for deck in self.pair)
            if routing or release:
                forbid.extend(('crossfader_disable','crossfader_hamster'))
            if release:
                require.append(f'deck {second} is_audible')
                forbid.append(f'deck {first} is_audible')
        command = f"( ( {script} ) & set_var '{GUARD}' {accepted} )"
        for predicate in reversed(forbid):
            command = f'{predicate} ? nothing : ( {command} )'
        for predicate in reversed(require):
            command = f'{predicate} ? ( {command} ) : nothing'
        # VirtualDJ's installed OSC command path can drop long expressions.
        # Use one rejection receipt and keep the native command below the verified limit.
        command = f"( param_equal `get_var '{GUARD}'` {ready} ? ( {reject} & ( {command} ) ) : nothing )"
        if len(command.encode('ascii')) + len('/vdj/') > NATIVE_SCRIPT_LIMIT:
            raise PlaybackError('The addressed manual handoff guard is too long. No native control was sent.')

        authority = self.authorize_safety if recovery else self.authorize
        if authority is None:
            raise PlaybackError('The transport does not own this recovery.')
        with self.session.lock:
            authority()
            if self.session.catalog.folder(self.client)['id'] != self.folder_id:
                raise PlaybackError('The verified provider root changed before the manual handoff.')
            self.client.send(f"set_var '{GUARD}' {ready}")
            if _receipt(self.client) != ready:
                raise PlaybackError('The native manual handoff receipt could not be staged.')
            if release and self.session.catalog.folder(self.client)['id'] != self.folder_id:
                raise PlaybackError('The verified provider root changed before the original deck could be paused.')
            authority()
            # The same native worker still holds the transport when a planning
            # lease expires. It may undo its own output without starting music.
            if recovery:
                address = self.client.send(command)
            else:
                address = self.session.send(self.client, command)
        try:
            receipt = _receipt(self.client)
        except (PlaybackError, OSError) as error:
            if release:
                raise ManualReleasePending(RELEASE_UNCONFIRMED) from error
            raise
        if receipt == skipped:
            if release:
                raise ManualReleasePending(
                    'The fade reached the requested deck. The native guard refused to pause the original deck.'
                )
            raise PlaybackError('A deck, mixer control, or provider root changed before the manual handoff command.')
        if receipt != accepted:
            if release:
                raise ManualReleasePending(RELEASE_UNCONFIRMED)
            raise PlaybackError('The manual handoff command is unconfirmed. No repeat was sent.')
        return address

    def actions(self, actions, ids, *, prepare=False, recovery=False, **expected):
        if recovery:
            incoming = self.pair[1]
            pause = Action('pause', incoming)
            original = self.witness['crossfader']
            restore = (Action('set_crossfader', args=(original,)), Action('set_control', incoming, ('level', 0)))
            muted_pause = tuple(actions) == (pause,) and expected['cross'] == original and expected['incoming_level'] == 0
            if prepare or not (muted_pause or tuple(actions) in (restore, (*restore, pause))):
                raise PlaybackError('Recovery can only restore the original route or pause the exact incoming deck.')
            commands = [f'crossfader {original*100:.8g}%' if action.kind=='set_crossfader' else native_action(action)
                        for action in actions]
            return self._dispatch(' & '.join(commands), ids, recovery=True,
                                  routing=tuple(actions)!=(pause,),**expected)
        commands = [native_action(action) for action in actions]
        if prepare:
            commands.append(f'deck {self.pair[1]} pfl off')
        routing = any(action.kind=='set_crossfader' for action in actions)
        release = tuple(actions)==(Action('pause',self.pair[0]),)
        starting = tuple(actions)==(Action('start',self.pair[1]),)
        return self._dispatch(' & '.join(commands),ids,prepare=prepare,routing=routing,release=release,
                              starting=starting,**expected)


def _load(session, client, guard, first):
    first_id = first['id']
    outgoing, incoming = guard.pair
    wanted = first['engine']['selection_id']
    previous = guard.witness['incomingId']
    if previous == first_id:
        return
    loader = session.loader
    handle = loader.automatic_preparation_handle(first)
    empty = previous is None
    if handle is None:
        raise PlaybackError('The requested opener has no verified native loading handle.')
    target = loader.paused_target(client, incoming, require_empty=empty)
    if target.get('selectionId') != recording_digest(previous, namespace='virtualdj'):
        raise PlaybackError('The paused deck occupancy changed before loading the opener.')
    ids = guard.witness['id'], previous
    with _stage_locators(client, guard.pair, ids):
        result = loader.load_restored(client, incoming, handle, wanted, guard.folder_id, target,
                                      require_empty=empty,
                                      before_dispatch=None,
                                      wait=session.sleep,
                                      dispatch=lambda script: guard.dispatch(
                                          script, ids, playing=(outgoing,), cross=guard.witness['crossfader']))
    if result.get('verified') is not True:
        raise PlaybackError('The requested opener load was not verified. No Play was sent.')


def _restore_manual_route(guard, ids, cross, incoming_level, *, faded):
    client = guard.client
    outgoing, incoming = guard.pair
    original = guard.witness['crossfader']
    read = lambda field, deck=None, arg=None: read_playback(client, Reading(field, deck, arg))
    matches = lambda: tuple(read('recording_id', deck) for deck in guard.pair) == ids
    guard.authorize_safety()
    if (not matches() or not as_bool(read('playing', outgoing))
            or abs(number(read('crossfader'), 0, 1, 'crossfader') - cross) > MIXER_EPSILON
            or abs(number(read('control', incoming, 'level'), 0, 1, 'incoming level') - incoming_level) > MIXER_EPSILON
            or abs(number(read('control', outgoing, 'level'), 0, 1, 'manual channel level') -
                   guard.witness['outgoingLevel']) > MIXER_EPSILON):
        raise PlaybackError('The native pair or mixer changed before recovery.')
    still_playing = as_bool(read('playing', incoming))
    actions = []
    if faded:
        if number(read('pre_fader_signal_level', outgoing), 0, 1, 'original source signal') < SIGNAL_FLOOR:
            raise PlaybackError('The original recording no longer supplies signal.')
        actions.extend((Action('set_crossfader', args=(original,)), Action('set_control', incoming, ('level', 0))))
    if still_playing:
        actions.append(Action('pause', incoming))
    if actions:
        guard.actions(actions, ids, playing=guard.pair if still_playing else (outgoing,),
                      cross=cross, incoming_level=incoming_level, recovery=True)
    if (not matches() or not as_bool(read('playing', outgoing)) or as_bool(read('playing', incoming))
            or abs(number(read('crossfader'), 0, 1, 'restored crossfader') - original) > MIXER_EPSILON
            or number(read('control', incoming, 'level'), 0, 1, 'muted incoming level') > MIXER_EPSILON):
        raise PlaybackError('Recovery was dispatched but the original route and muted deck could not be confirmed.')
    if faded and number(read('signal_level', outgoing), 0, 1, 'restored manual signal') < SIGNAL_FLOOR:
        raise PlaybackError('The restored route did not confirm audible manual signal.')


def _wait_for_release(guard, ids, cross, incoming_level, verify_runway):
    """Wait briefly for the native audibility predicate without sending controls."""
    session, client = guard.session, guard.client
    outgoing, incoming = guard.pair
    count = guard.witness['deckCount']
    cutoff = monotonic() + RELEASE_READ_SECONDS
    bound = getattr(client,'native_deadline',None)
    read = lambda field, deck=None, arg=None: session.read(client, field, deck, arg)
    try:
        with (bound(cutoff) if callable(bound) else nullcontext()):
            for attempt in range(RELEASE_READ_ATTEMPTS):
                guard.authorize()
                if monotonic() >= cutoff:
                    break
                if (read('deck_count') != count
                        or tuple(read('recording_id',deck) for deck in guard.pair) != ids
                        or any(as_bool(read('playing',deck)) != (deck in guard.pair)
                               for deck in range(1,count+1))):
                    raise PlaybackError('The native deck ownership changed before release.')
                if session.catalog.folder(client)['id'] != guard.folder_id:
                    raise PlaybackError('The verified provider root changed before release.')
                if (abs(number(read('crossfader'),0,1,'crossfader')-cross) > MIXER_EPSILON
                        or abs(number(read('control',outgoing,'level'),0,1,'manual level')-
                               guard.witness['outgoingLevel']) > MIXER_EPSILON
                        or abs(number(read('control',incoming,'level'),0,1,'incoming level')-incoming_level)
                               > MIXER_EPSILON
                        or not as_bool(read('internal_mixer')) or as_bool(read('mixer_bypassed'))
                        or as_bool(read('automix')) or as_bool(read('load_error',incoming))
                        or any(not as_bool(read('crossfader_side',deck,deck_rotation.side(deck)))
                               for deck in guard.pair)
                        or any(as_bool(client.query(script,'bool')) for script in (
                            'crossfader_disable','crossfader_hamster',f'deck {incoming} pfl'))):
                    raise PlaybackError('The native mixer or routing changed before release.')
                if (as_bool(client.query(f'deck {incoming} is_audible','bool'))
                        and not as_bool(client.query(f'deck {outgoing} is_audible','bool'))
                        and number(read('signal_level',incoming),0,1,'routed opener signal') >= SIGNAL_FLOOR):
                    verify_runway(after_fade=True)
                    if monotonic() < cutoff:
                        return
                if attempt < RELEASE_READ_ATTEMPTS - 1 and (remaining := cutoff - monotonic()) > 0:
                    session.sleep(min(RELEASE_READ_INTERVAL,remaining))
    except (PlaybackReadTimeout, BridgeDeadlineReached) as error:
        raise ManualReleasePending(
            'The fade reached the requested deck. VirtualDJ timed out while checking whether the original deck could be paused.'
        ) from error
    raise ManualReleasePending(
        'The fade reached the requested deck. VirtualDJ could not verify audibility, so Pause was not sent to the original deck.'
    )


def replace(session, client, outgoing, first, folder_id, authorize):
    """Prepare an addressed opener, then crossfade without moving the manual playhead."""
    from hyphy_engine.vdj_session import Cancelled

    if (not callable(getattr(client, 'send_text', None))
            or not callable(getattr(client, 'query', None))
            or getattr(client, 'supports_pre_fader_signal', False) is not True
            or getattr(session.loader, 'supports_exact_automatic_preparation', False) is not True):
        raise PlaybackError('This playback adapter cannot verify a manual-to-set handoff.')
    authorize()
    reference = exact_native_catalog_reference(first['id'], first.get('catalog'))
    root = SERVICE_ROOTS.get(reference[0]) if reference else None
    if (not root or locator_digest(root) != folder_id
            or (first.get('engine') or {}).get('folder_id') != folder_id):
        raise PlaybackError('The opener no longer belongs to its verified streaming catalog.')
    witness = capture(session, client, outgoing)

    def owner():
        state = session.state
        return state['id'], (state.get('startup') or {}).get('id'), session._transport_generation

    with session.lock:
        scope = owner()

    def authorize_safety():
        with session.lock:
            state = session.state
            if owner() != scope or not state['active'] or state['phase'] != 'loading':
                raise PlaybackError('Another transport owns the booth. No recovery was sent.')

    guard = NativeGuard(session, client, witness, folder_id, root, authorize, authorize_safety)
    previous, incoming = guard.pair
    first_id = first['id']
    if witness['id'] == first_id:
        raise PlaybackError('The requested opener is already playing on the manual deck.')
    destination = deck_rotation.crossfader_end(incoming)
    cross = witness['crossfader']
    level = witness['outgoingLevel']
    candidate_duration = first.get('duration')
    cadence = session.state.get('entryCadence') or ()
    follow_on = max(MINIMUM_PREPARATION_SECONDS,cadence[0]) if cadence else MINIMUM_PREPARATION_SECONDS
    minimum_remaining = follow_on + FADE_STEPS*FADE_STEP_SECONDS
    session.availability.require_track(first)
    _load(session, client, guard, first)
    ids = witness['id'], first_id
    mixer = TransitionMixer(session.q, session.send)
    bands = {key: .5 for key in CONTROLS[:3] + mixer.lead_controls(client)}
    read = lambda field, deck=None, arg=None: session.read(client, field, deck, arg)

    def verify_runway(position_ms=None, *, after_fade=False):
        duration = number(read('duration_ms',incoming),1000,86_400_000,'opener duration')/1000
        if (duration < MIN_DURATION_SECONDS or (
                type(candidate_duration) in (int,float) and isfinite(candidate_duration) and candidate_duration>0
                and abs(duration-candidate_duration) > REISSUE_DURATION_TOLERANCE_SECONDS)):
            raise OpenerAudioFailed('The incoming opener duration does not match the full recording.')
        if position_ms is None:
            position_ms = number(read('position_ms',incoming),-3_600_000,3_600_000,'incoming playhead')
        if duration-position_ms/1000 < (follow_on if after_fade else minimum_remaining):
            raise OpenerAudioFailed('The incoming opener is too close to its end for the next handoff.')

    previous_position = number(read('position_ms',previous),-3_600_000,3_600_000,'manual playhead')
    start_confirmed = False
    fade_dispatched = False
    observed_level = 0.
    with _stage_locators(client, guard.pair, ids):
        original_level = number(read('control', incoming, 'level'), 0, 1, 'incoming channel level')
        guard.actions([Action('set_control', incoming, ('level', 0))],ids,playing=(previous,),
                      cross=cross,incoming_level=original_level,prepare=True)
        preparation = [Action('set_control', incoming, (name, value)) for name, value in {**bands,'filter':.5}.items()]
        preparation.extend(Action(kind, incoming) for kind in ('reset_pitch','key_lock','seek_first_beat'))
        for offset in range(0,len(preparation),2):
            guard.actions(preparation[offset:offset+2],ids,playing=(previous,),cross=cross,
                          incoming_level=0,prepare=True)
        prepared = mixer.read(client, incoming)
        if (any(abs(prepared[name] - value) > MIXER_EPSILON for name, value in {**bands, 'level': 0}.items())
                or as_bool(client.query(f'deck {incoming} pfl', 'bool'))
                or not as_bool(client.query(f'deck {incoming} key_lock', 'bool'))):
            raise PlaybackError('The requested opener mixer controls were not confirmed. No Play was sent.')
        if abs(number(read('control', incoming, 'filter'), 0, 1, 'incoming filter') - .5) > .025:
            raise PlaybackError('The requested opener filter was not confirmed. No Play was sent.')
        entry_beat = number(read('beat_position', incoming), -10000, 100000, 'incoming beat clock')
        entry_seconds = number(read('position_ms', incoming), -3_600_000, 3_600_000, 'incoming playhead') / 1000
        # Native beat positions can stay on one count while preparation runs.
        # Use the running deck's time clock and wait briefly for an actual sample.
        for _ in range(4):
            if read('recording_id',previous)!=witness['id'] or not as_bool(read('playing',previous)):
                raise PlaybackError('The manual recording changed before Play. No new Play was sent.')
            position = number(read('position_ms',previous),-3_600_000,3_600_000,'manual playhead')
            if position > previous_position+25:
                break
            session.sleep(.09)
        else:
            raise PlaybackError('The manual record is not advancing. No new Play was sent.')
        session.availability.require_track(first)
        try:
            guard.actions([Action('start', incoming)], ids, playing=(previous,), cross=cross, incoming_level=0)
            start_confirmed = True
            advancing = False
            for _ in range(12):
                session.sleep(.17)
                authorize()
                if read('recording_id', incoming) != first_id:
                    raise PlaybackError('The requested opener changed before fading.')
                if not as_bool(read('playing', incoming)) or as_bool(read('load_error', incoming)):
                    raise OpenerAudioFailed('The requested opener stopped before fading.')
                position = number(read('position_ms', incoming), -3_600_000, 3_600_000, 'incoming playhead')
                signal = number(read('pre_fader_signal_level', incoming), 0, 1, 'incoming signal')
                if position > entry_seconds * 1000 + 25 and signal >= SIGNAL_FLOOR:
                    verify_runway(position)
                    advancing = True
                    break
            if not advancing:
                raise OpenerAudioFailed('The muted opener did not advance with signal. No crossfade was sent.')
            for step in range(1, FADE_STEPS + 1):
                fraction = step / FADE_STEPS
                next_cross = round((witness['crossfader'] + (destination - witness['crossfader']) * fraction) * 100) / 100
                next_level = round(level * min(1, fraction * 2), 6)
                if number(read('pre_fader_signal_level', incoming), 0, 1, 'incoming signal') < SIGNAL_FLOOR:
                    raise OpenerAudioFailed('The requested opener lost signal during the manual handoff.')
                if step==1:
                    verify_runway()
                fade_dispatched = True
                guard.actions([Action('set_control', incoming, ('level', next_level)),
                               Action('set_crossfader', args=(next_cross,))], ids,
                              playing=guard.pair, cross=cross, incoming_level=observed_level)
                cross, observed_level = next_cross, next_level
                position = number(read('position_ms', incoming), -3_600_000, 3_600_000, 'incoming playhead')
                session.sleep(FADE_STEP_SECONDS)
            if abs(number(read('crossfader'), 0, 1, 'crossfader') - destination) > MIXER_EPSILON:
                raise PlaybackError('The crossfader changed before the manual record could be released.')
            if (number(read('position_ms', incoming), -3_600_000, 3_600_000, 'incoming playhead') <= position + 25
                    or number(read('signal_level', incoming), 0, 1, 'routed opener signal') < SIGNAL_FLOOR):
                raise OpenerAudioFailed('The routed opener stopped advancing or supplying signal.')
            try:
                _wait_for_release(guard,ids,destination,observed_level,verify_runway)
                guard.actions([Action('pause', previous)], ids, playing=guard.pair, cross=destination,
                              incoming_level=observed_level)
            except (ManualReleasePending, OpenerAudioFailed):
                raise
            except (PlaybackError, OSError, ValueError) as error:
                raise ManualReleasePending(
                    f'The fade reached the requested deck. The original deck release is unconfirmed. {error}'
                ) from error
        except ManualReleasePending:
            raise
        except (PlaybackError, OSError, ValueError, Cancelled) as error:
            if start_confirmed and (not fade_dispatched or isinstance(error, OpenerAudioFailed)):
                try:
                    _restore_manual_route(guard, ids, cross, observed_level, faded=fade_dispatched)
                except (PlaybackError, OSError, ValueError):
                    message = str(error) or 'The manual handoff was interrupted.'
                    route = 'The manual handoff route is unsettled.' if fade_dispatched else 'The muted incoming deck could not be confirmed paused.'
                    raise PlaybackError(f'{message} {route} Check VirtualDJ; no command was repeated.') from error
                if fade_dispatched:
                    raise PlaybackError(f'{error} The original manual route was restored and the opener is paused.') from error
            elif fade_dispatched:
                message = str(error) or 'The manual handoff was interrupted.'
                raise PlaybackError(f'{message} The manual handoff route is unsettled. Check VirtualDJ; no command was repeated.') from error
            raise
    authorize()
    baseline = mixer.read(client, incoming)
    telemetry = session.telemetry(client, clock_only=True)
    new = deck_rotation.row(telemetry, incoming)
    old = deck_rotation.row(telemetry, previous)
    if (new.get('id') != first_id or new.get('playing') is not True
            or old.get('id') != witness['id'] or old.get('playing') is not False
            or abs(telemetry['crossfader'] - destination) > MIXER_EPSILON
            or any(abs(baseline[name] - value) > MIXER_EPSILON for name, value in {**bands, 'level': level}.items())
            or new.get('position', entry_seconds) <= entry_seconds):
        raise PlaybackError('The requested opener handoff is unconfirmed. No command was repeated.')
    mixer.baselines[incoming] = baseline
    session.mixer = mixer
    return telemetry, incoming, entry_beat, entry_seconds
