"""Translate Hyphy Engine deck and mixer operations to VirtualDJ OSC."""
from contextlib import contextmanager
import math
import secrets
from hyphy_engine.paths import setting

from hyphy_engine.catalog import locator_digest, recording_id
from hyphy_engine.dj_bridge import VirtualDJ
from hyphy_engine.native_sources import catalog_reference
from hyphy_engine.playback import Action, PlaybackError, Reading

LOOP_BACK_SETTING = "setting 'loopBackMode'"

# Field names are independent of wire commands and return normalized identities.
READ_FIELDS = {
    'deck_count': ('get_decks', None),
    'deck_number': ('get_deck', None),
    'automix': ('automix', 'bool'),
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
ARMED_MIXER_CONTROLS = frozenset(('eq_low_freq', 'eq_mid_freq', 'eq_high_freq', 'level'))
MIXER_ARM_SCRATCH = ('$hma', '$hmo', '$hmi')
MIXER_ARM_CLEAR_RESERVE = .35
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
    if kind == 'set_pitch_ratio_if_unlinked_paused':
        ratio, = args
        if action.deck is None or type(ratio) not in (int,float) or not .92<=ratio<=1.08:
            raise ValueError('Invalid guarded pitch ratio or deck.')
        return f'pitch_lock ? nothing : {prefix}play ? nothing : {prefix}pitch {ratio*100:.6f}%'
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


class MixerArmCleanupUnconfirmed(PlaybackError):
    """The private nonce or locator slots might still be armed."""


class VirtualDJConnection:
    supports_local_first_beat = True
    supports_stems = True
    supports_continuous_loops = True
    supports_pre_fader_signal = True
    supports_guarded_pitch = True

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

    def clear_mixer_arm_scratch(self):
        """Revoke the marker before clearing locators, without mixer writes."""
        client = self.client
        failed = False
        for slot in MIXER_ARM_SCRATCH:
            try:
                client.send(f"set_var '{slot}' 0")
            except (PlaybackError,OSError):
                failed = True
        try:
            if failed or any(client.query(f"get_var '{slot}'",'text') not in (0,0.0,'0','0.0')
                             for slot in MIXER_ARM_SCRATCH):
                raise MixerArmCleanupUnconfirmed('The paused mixer guard was not cleared.')
        except (PlaybackError,OSError) as exc:
            raise MixerArmCleanupUnconfirmed('Paused mixer guard cleanup is unconfirmed. No command was repeated.') from exc

    def guarded_mixer_disarm(self, pair, ids, deck_count, *, controls, cutoff, dispatch):
        """Restore only a never-started arm while the exact incoming deck is silent."""
        from hyphy_engine import deck_rotation
        from hyphy_engine.manual_opening import NATIVE_SCRIPT_LIMIT

        outgoing, incoming = pair
        if (type(deck_count) is not int or deck_count not in (2,4)
                or not any(deck_rotation.pair(outgoing,incoming,rotation)
                           for rotation in (deck_rotation.TWO,deck_rotation.FOUR) if len(rotation)<=deck_count)
                or not controls or not controls.keys() <= ARMED_MIXER_CONTROLS
                or any(not all(type(position) in (int,float) and 0<=position<=1 for position in readings.values())
                       or readings.keys() != {'before','observed'} for readings in controls.values())):
            return False
        client = self.client
        locators = [client.query(f'deck {deck} get_filepath','text') for deck in pair]
        # VDJScript compares text case-insensitively. The allowed locator is
        # constrained to a fixed provider token and a numeric recording ID.
        if any(not isinstance(locator,str) or not catalog_reference(locator)[0]
               or recording_id('virtualdj',locator_digest(locator)) != expected
               for locator,expected in zip(locators,ids,strict=True)):
            return False

        marker, *slots = MIXER_ARM_SCRATCH
        ready = 3*(secrets.randbelow(999_999)+1)
        accepted,rejected = ready+1,ready+2
        command = ' & '.join([*(native_action(Action('set_control',incoming,(name,row['before'])))
                                for name,row in controls.items()), f"set_var '{marker}' {accepted}"])
        forbid = ['automix','fake_mixer','crossfader_disable','crossfader_hamster',f'deck {incoming} pfl']
        forbid.extend(f'deck {deck} play' for deck in range(1,deck_count+1) if deck!=outgoing)
        require = [f'get_decks {deck_count}','mixermode',f'deck {outgoing} play',
                   f'param_equal `crossfader` {deck_rotation.crossfader_end(outgoing):.0%}']
        for deck,slot in zip(pair,slots,strict=True):
            require.extend((f"param_equal `deck {deck} get_filepath` `get_var '{slot}'`",
                            f"deck {deck} cross_assign '{deck_rotation.side(deck)}'"))
        require.extend(f"param_equal `deck {incoming} {name}` {row['observed']*100:.8g}%"
                       for name,row in controls.items())
        for condition in reversed(forbid):
            command = f'{condition} ? nothing : ( {command} )'
        for condition in reversed(require):
            command = f'{condition} ? ( {command} ) : nothing'
        command = (f"( param_equal `get_var '{marker}'` {ready} ? "
                   f"( set_var '{marker}' {rejected} & ( {command} ) ) : nothing )")
        if len(command.encode('ascii'))+len('/vdj/') > NATIVE_SCRIPT_LIMIT:
            return False

        def receipt():
            return str(client.query(f"get_var '{marker}'",'text')).removesuffix('.0')

        staged = False
        try:
            with client.native_deadline(cutoff-MIXER_ARM_CLEAR_RESERVE):
                client.check_budget()
                staged = True
                for slot,locator in zip(slots,locators,strict=True):
                    client.send_text(f"set_var '{slot}'",locator)
                    if client.query(f"get_var '{slot}'",'text')!=locator:
                        return False
                client.send(f"set_var '{marker}' {ready}")
                if receipt()!=str(ready):
                    return False
                if any(client.query(f'deck {deck} get_filepath','text')!=locator
                       for deck,locator in zip(pair,locators,strict=True)):
                    return False
                dispatch(command)
                outcome = receipt()
                if outcome==str(rejected):
                    return False
                if outcome!=str(accepted):
                    raise PlaybackError('Paused mixer restore is unconfirmed. No command was repeated.')
                if any(self.read(Reading('recording_id',deck))!=expected for deck,expected in zip(pair,ids,strict=True)):
                    raise PlaybackError('Paused mixer restore identity readback is unconfirmed.')
                for name,row in controls.items():
                    actual = self.read(Reading('control',incoming,name))
                    if type(actual) not in (int,float) or not math.isfinite(actual) or abs(actual-row['before'])>.001:
                        raise PlaybackError('Paused mixer restore readback is unconfirmed. No command was repeated.')
                return True
        finally:
            if staged:
                self.clear_mixer_arm_scratch()

    def guarded_stream_switch(self, pair, ids, deck_count, *, promote=False, dispatch):
        """Start a paused successor, or route it after its clock is confirmed."""
        from hyphy_engine import deck_rotation

        outgoing, incoming = pair
        if (type(deck_count) is not int or deck_count not in (2, 4)
                or not (deck_rotation.pair(outgoing, incoming, deck_rotation.TWO)
                        or deck_count == 4 and deck_rotation.pair(outgoing, incoming, deck_rotation.FOUR))):
            raise PlaybackError('The stream recovery deck assignment could not be verified.')
        client = self.client
        locators = [client.query(f'deck {deck} get_filepath', 'text') for deck in pair]
        if any(not isinstance(locator, str) or not catalog_reference(locator)[0]
               or recording_id('virtualdj', locator_digest(locator)) != expected
               for locator, expected in zip(locators, ids, strict=True)):
            raise PlaybackError('The native streaming identifiers changed before recovery.')

        marker = '$hyphy_stream'
        ready = 3 * (secrets.randbelow(999_999) + 1)
        accepted, rejected = ready + 1, ready + 2
        reject = f"set_var '{marker}' {rejected}"
        client.send(f"set_var '{marker}' {ready}")
        if str(client.query(f"get_var '{marker}'", 'text')) not in (str(ready), f'{ready}.0'):
            raise PlaybackError('The native stream recovery receipt could not be initialized.')

        start_fader = deck_rotation.crossfader_end(outgoing)
        action = (Action('set_crossfader', args=(deck_rotation.crossfader_end(incoming),))
                  if promote else Action('start', incoming))
        command = f"( {native_action(action)} & set_var '{marker}' {accepted} )"
        forbidden = ['automix', 'fake_eq', 'fake_mixer', f'deck {incoming} deck_has_error']
        forbidden.extend(f'deck {deck} play' for deck in range(1, deck_count + 1)
                         if not promote or deck != incoming)
        for condition in reversed(forbidden):
            command = f'{condition} ? {reject} : ( {command} )'
        required = [f"param_equal `get_var '{marker}'` {ready}", f'param_equal `get_decks` {deck_count}',
                    'mixermode', f'param_equal `crossfader` {start_fader:.0%}', f'deck {outgoing} deck_has_error']
        slots = '$hyphy_sto', '$hyphy_sti'
        for deck, slot in zip(pair, slots, strict=True):
            required.extend((f"param_equal `deck {deck} get_filepath` `get_var '{slot}'`",
                             f"deck {deck} cross_assign '{deck_rotation.side(deck)}'"))
        if promote:
            required.append(f'deck {incoming} play')
        for condition in reversed(required):
            command = f'{condition} ? ( {command} ) : {reject}'
        staged = []
        try:
            for slot, locator in zip(slots, locators, strict=True):
                staged.append(slot)
                client.send_text(f"set_var '{slot}'", locator)
                if client.query(f"get_var '{slot}'", 'text') != locator:
                    raise PlaybackError('The native stream recovery identifiers could not be staged.')
            dispatch(f'( {command} )')
            result = str(client.query(f"get_var '{marker}'", 'text'))
            if result in (str(rejected), f'{rejected}.0'):
                raise PlaybackError('The native mixer, playback or stream changed before recovery.')
            if result not in (str(accepted), f'{accepted}.0'):
                raise PlaybackError('Native stream recovery dispatch could not be confirmed.')
        finally:
            for slot in staged:
                client.send(f"set_var '{slot}' 0")

    def guarded_overlap_restore(self, pair, ids, deck_count, *, hold, observed, restore, ramps, dispatch):
        """Restore an owned eight-beat frequency-EQ overlap to its outgoing deck."""
        from hyphy_engine import deck_rotation

        outgoing, incoming = pair
        start = deck_rotation.crossfader_end(outgoing)
        bands = {'eq_low_freq', 'eq_mid_freq', 'eq_high_freq'}
        expected_hold = start + .4 * (1 - 2 * start)
        owned_names = {'crossfade', 'in_level', 'out_low', 'out_mid', 'in_low', 'in_mid', 'out_high'}
        if (type(deck_count) is not int or deck_count not in (2, 4) or max(pair) > deck_count
                or not any(deck_rotation.pair(outgoing,incoming,rotation)
                           for rotation in (deck_rotation.TWO,deck_rotation.FOUR) if len(rotation) <= deck_count)
                or type(hold) not in (int,float) or not math.isfinite(hold) or abs(hold-expected_hold) > 1e-6
                or set(observed) != bands | {'level'} or not restore.keys() <= bands
                or not all(type(value) in (int,float) and 0 <= value <= 1
                           for value in (*observed.values(), *restore.values()))
                or ('crossfade',outgoing) not in ramps or any(name not in owned_names or clock not in pair
                                                              for name,clock in ramps)):
            raise PlaybackError('The native overlap controls are outside the supported recovery scope.')
        client = self.client
        locators = [client.query(f'deck {deck} get_filepath','text') for deck in pair]
        if any(not isinstance(locator,str) or not catalog_reference(locator)[0]
               or recording_id('virtualdj',locator_digest(locator)) != expected
               for locator,expected in zip(locators,ids,strict=True)):
            raise PlaybackError('The overlap recording identities changed before recovery.')

        marker = '$hyphy_overlap'
        ready = 3 * (secrets.randbelow(999_999) + 1)
        accepted, rejected = ready + 1, ready + 2
        reject = f"set_var '{marker}' {rejected}"
        client.send(f"set_var '{marker}' {ready}")
        if str(client.query(f"get_var '{marker}'",'text')) not in (str(ready),f'{ready}.0'):
            raise PlaybackError('The native overlap recovery receipt could not be initialized.')
        # Cancel only this handoff's owned automation. Restore the outgoing
        # bands before routing that deck alone, without touching transport.
        actions = [Action('cancel_ramp',clock,(f'hyphy_engine_{name}',)) for name,clock in ramps]
        actions.extend(Action('set_control',outgoing,(name,value)) for name,value in restore.items())
        actions.append(Action('set_crossfader',args=(start,)))
        command = ' & '.join([*(native_action(action) for action in actions), f"set_var '{marker}' {accepted}"])
        command = f'( {command} )'
        forbidden = ['automix', 'fake_eq', 'fake_mixer', f'deck {outgoing} deck_has_error']
        forbidden.extend(f'deck {deck} play' for deck in range(1,deck_count+1) if deck != outgoing)
        forbidden.extend(f'deck {deck} loop' for deck in pair)
        for condition in reversed(forbidden):
            command = f'{condition} ? {reject} : ( {command} )'
        required = [f"param_equal `get_var '{marker}'` {ready}", f'param_equal `get_decks` {deck_count}',
                    'mixermode', f'deck {outgoing} play', f'deck {outgoing} masterdeck',
                    f'deck {incoming} deck_has_error', f'param_equal `crossfader` {hold*100:.8g}%']
        slots = '$hyphy_oro', '$hyphy_ori'
        for deck, slot in zip(pair,slots,strict=True):
            required.extend((f"param_equal `deck {deck} get_filepath` `get_var '{slot}'`",
                             f"deck {deck} cross_assign '{deck_rotation.side(deck)}'"))
        required.extend(f'param_equal `deck {outgoing} {control}` {value*100:.8g}%'
                        for control,value in observed.items())
        for condition in reversed(required):
            command = f'{condition} ? ( {command} ) : {reject}'
        staged = []
        try:
            for slot, locator in zip(slots,locators,strict=True):
                staged.append(slot)
                client.send_text(f"set_var '{slot}'",locator)
                if client.query(f"get_var '{slot}'",'text') != locator:
                    raise PlaybackError('The native overlap recording identities could not be staged.')
            dispatch(f'( {command} )')
            result = str(client.query(f"get_var '{marker}'",'text'))
            if result in (str(rejected),f'{rejected}.0'):
                raise PlaybackError('The native overlap controls changed. No recovery was sent.')
            if result not in (str(accepted),f'{accepted}.0'):
                raise PlaybackError('Native overlap recovery dispatch could not be confirmed.')
        finally:
            for slot in staged:
                client.send(f"set_var '{slot}' 0")

    def guarded_service_opening(self, *, selection_id, folder_id, deck_count, level, dispatch,
                                actions=None, expected_fader=0):
        """Issue one guarded cue preparation or Play for a numeric streaming record."""
        from hyphy_engine.opening_playback import ROLLING_OPENER_PREPARE

        if actions not in (None,ROLLING_OPENER_PREPARE):
            raise ValueError('Unknown guarded opening action.')
        if (type(deck_count) is not int or deck_count not in (2,4)
                or type(level) not in (int,float) or not math.isfinite(level) or not .1<=level<=1
                or type(expected_fader) not in (int,float) or not math.isfinite(expected_fader)
                or not 0<=expected_fader<=1 or (actions is None and expected_fader!=0)):
            raise PlaybackError('The opening booth or mixer level could not be confirmed.')
        client=self.client
        locator=client.query('deck 1 get_filepath','text')
        source,_=catalog_reference(locator) if isinstance(locator,str) else (None,None)
        root={'beatport':'beatport:', 'apple-music':'applemusic:'}.get(source.id) if source else None
        if not root or locator_digest(locator)!=selection_id or locator_digest(root)!=folder_id:
            raise PlaybackError('This recording has no verified service-root playback guard.')
        folder=client.query('get_browsed_folder_path','text')
        if folder!=root:
            raise PlaybackError('The browser folder changed before opening Play.')

        marker='$hyphy_og'
        slot='$hyphy_or'
        lookup=f"get_var '{slot}'"
        clear=f"set_var '{slot}' 0"

        def receipt():
            value=client.query(f"get_var '{marker}'",'text')
            try:
                return float(value) if type(value) in (int,float,str) else None
            except ValueError:
                return None

        ready=3*(secrets.randbelow(999_999)+1)
        client.send(f"set_var '{marker}' {ready}")
        if receipt()!=ready:
            raise PlaybackError('The native opening guard receipt could not be verified.')
        accepted,rejected=ready+1,ready+2
        reject=f"set_var '{marker}' {rejected}"
        action=' & '.join(native_action(action) for action in (actions or (Action('start',1),)))
        command=f"( {action} & set_var '{marker}' {accepted} )"
        # VirtualDJ compares text case-insensitively. A native service reference
        # has only a fixed scheme/provider token and a numeric track ID. This
        # is never used as authority over a case-sensitive local filename.
        predicates=(
            f"param_equal `get_decks` {deck_count}",
            f'param_equal `get_browsed_folder_path` "{root}"',
            'mixermode',
            f'param_equal `crossfader` {expected_fader*100:.8g}%',
            f"param_equal `deck 1 get_filepath` `{lookup}`",
            f'param_equal `deck 1 level` {level*100:.8g}%',
        )
        forbidden=['automix','fake_eq','fake_mixer','deck 1 deck_has_error']
        forbidden.extend(f'deck {deck} play' for deck in range(1,deck_count+1))
        for condition in reversed(forbidden):
            command=f"{condition} ? {reject} : ( {command} )"
        for condition in reversed(predicates):
            command=f"{condition} ? ( {command} ) : {reject}"

        staged=False
        try:
            staged=True
            client.send_text(f"set_var '{slot}'",locator)
            if client.query(lookup,'text')!=locator:
                raise PlaybackError('The exact streaming recording guard could not be staged.')
            native_level=client.query('deck 1 level')
            if type(native_level) not in (float,int) or native_level!=level:
                raise PlaybackError('The opening channel level changed before Play.')
            dispatch(f'( {command} )')
            outcome=receipt()
            if outcome==rejected:
                raise PlaybackError('The native opening guard saw a folder, deck or mixer change.')
            if outcome!=accepted:
                raise PlaybackError('Opening dispatch is unconfirmed. No command was repeated.')
        finally:
            if staged:
                try:
                    client.send(clear)
                    if client.query(lookup,'text') not in (0,0.0,'0','0.0'):
                        raise PlaybackError('The native opening guard scratch value was not cleared.')
                except (PlaybackError,OSError):
                    raise PlaybackError('The native opening guard cleanup is unconfirmed. No Play was repeated.') from None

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
