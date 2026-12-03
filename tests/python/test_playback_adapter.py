"""Exercise the semantic playback contract without VirtualDJ scripts or OSC."""

from contextlib import contextmanager, nullcontext
import re
from threading import Lock
import time
import unittest
from unittest.mock import Mock, patch

from hyphy_engine.playback import Action, PlaybackError, Reading
from hyphy_engine.vdj_mixing import NativeHandoff
from hyphy_engine.vdj_session import DJSession


class TestPlaybackBackend:
    name = 'In-memory decks'

    def __init__(self):
        self.crossfader = 0
        self.playing = {1: True, 2: False}
        self.master = None
        self.actions = []
        self.budgets = []
        self.recording = 'memory:' + 'a' * 64

    @contextmanager
    def connect(self, *, timeout, budget_seconds=None):
        self.budgets.append((timeout, budget_seconds))
        yield self

    def read(self, reading: Reading):
        field, deck = reading.field, reading.deck
        if field == 'playing':
            return self.playing[deck]
        if field == 'loaded':
            return deck == 1
        values = {
            'recording_id': self.recording,
            'title': 'A verified record', 'artist': 'An artist',
            'position_ms': 1000, 'beat_position': 2, 'bar_phase': .5,
            'bpm': 120, 'signal_level': .7, 'synced': False, 'control': .5,
            'crossfader': self.crossfader, 'master_deck': self.master == deck,
            'crossfader_side': (deck in (1, 2)
                                and reading.argument == ('left' if deck == 1 else 'right')),
        }
        if field not in values:
            raise PlaybackError(f'Unexpected reading {reading}.')
        return values[field]

    def execute(self, *actions: Action):
        for action in actions:
            self.actions.append(action)
            if action.kind == 'set_master_deck':
                self.master = action.deck
            elif action.kind == 'start_synced':
                self.playing[action.deck] = True
            elif action.kind == 'pause':
                self.playing[action.deck] = False
            elif action.kind != 'ramp':
                raise PlaybackError(f'Unexpected action {action}.')

    def console_controls(self, deck, loaded):
        return {'sampledAt': time.time(), 'unavailable': [], 'durationMs': 10000}

    def refresh_console_controls(self, deck, cached):
        return cached

    def control(self, data):
        self.execute(Action(data['control'], data['deck']))
        return {'control': data['control'], 'verified': not self.playing[data['deck']],
                'message': 'Pause confirmed by the in-memory deck.'}


class PlaybackAdapterTests(unittest.TestCase):
    def test_native_successor_pitch_rejects_changes_at_dispatch_and_revokes_receipt(self):
        from hyphy_engine.catalog import locator_digest
        from hyphy_engine.dj_bridge import BridgeDeadlineReached, VirtualDJ, encode_osc
        from hyphy_engine.playback import PlaybackReadTimeout
        from hyphy_engine.virtualdj_playback import SuccessorPitchCleanupUnconfirmed, VirtualDJConnection

        locators = ('netsearch://ap101','netsearch://bp12345678')
        original = {'get_beatpos':-.008,'get_time elapsed absolute':-4,
                    'get_bpm':127.46810913085938,'get_bpm absolute':128.72154235839844,'pitch':49.5}
        changes = {
            'unchanged':{}, 'two-deck':{}, 'outgoing-load':{'deck 1':'netsearch://ap202'},
            'incoming-load':{'deck 2':'netsearch://bp87654321'}, 'seek':{'get_beatpos':4},
            'position':{'get_time elapsed absolute':0}, 'pitch':{'pitch':49.501},
            'bpm':{'get_bpm':127.5}, 'source-tempo':{'get_bpm absolute':128.8},
            'playing':{'playing':True}, 'linked':{'linked':True}, 'staged-outgoing-swap':{},
            'revoked':{}, 'lost-receipt':{}, 'receipt-times-out':{}, 'cleanup-times-out':{},
        }

        for case,edit in changes.items():
            with self.subTest(case=case):
                class Peer:
                    deadline = 100.9
                    now = 100
                    variables = {}
                    pitch_writes = []
                    attempts = []
                    native_scopes = []
                    scratch_clears = []

                    @contextmanager
                    def native_deadline(self, cutoff):
                        prior = self.deadline
                        self.deadline = min(prior,cutoff)
                        self.native_scopes.append(self.deadline)
                        try:
                            yield
                        finally:
                            self.deadline = prior

                    def send(self, script):
                        marker,value = re.fullmatch(r"set_var '([^']+)' (\d+)",script).groups()
                        if self.now >= self.deadline:
                            raise BridgeDeadlineReached('Test deadline reached.')
                        if value=='0':
                            self.scratch_clears.append(marker)
                        self.variables[marker] = value

                    def send_text(self, script, text):
                        name, = re.fullmatch(r"set_var '([^']+)'",script).groups()
                        self.variables[name] = text

                    def query(self, script, kind):
                        if script=='deck 1 get_filepath':
                            return ('netsearch://ap202' if case=='staged-outgoing-swap' and self.variables
                                    else locators[0])
                        if script=='deck 2 get_filepath':
                            return locators[1]
                        name, = re.fullmatch(r"get_var '([^']+)'",script).groups()
                        if (case in ('cleanup-times-out','receipt-times-out') and name=='$hpt'
                                and self.attempts and self.variables[name]!='0'):
                            self.now = 100.9 if case=='cleanup-times-out' else self.deadline
                            raise PlaybackReadTimeout('The guarded pitch receipt is late.')
                        return self.variables[name]

                    def dispatch(self, script):
                        self.attempts.append(script)
                        self.assert_private_operands(script)
                        if case=='revoked':
                            raise PlaybackError('The playback request was revoked.')
                        if case not in ('lost-receipt','cleanup-times-out','receipt-times-out'):
                            self.apply(script)

                    def apply(self, script):
                        marker,ready = re.search(r"param_equal `get_var '([^']+)'` (\d+)",script).groups()
                        if self.variables[marker] != ready:
                            return
                        self.variables[marker] = str(int(ready)+2)
                        match = not (edit.get('playing') or edit.get('linked'))
                        for deck,before in enumerate(locators,1):
                            slot, = re.search(rf"param_equal `deck {deck} get_filepath` `get_var '([^']+)'`",script).groups()
                            current = edit.get(f'deck {deck}',before)
                            match = current.casefold()==self.variables[slot].casefold() and match
                        values = {**original,**edit}
                        for verb in original:
                            operand = re.search(rf'param_equal `deck 2 {re.escape(verb)}` ([-.\d]+)%? \?',script)
                            match = float(operand[1]) == values[verb] and match
                        if match:
                            correction, = re.search(r'deck 2 pitch ([.\d]+)% &',script).groups()
                            self.pitch_writes.append(float(correction))
                            self.variables[marker] = str(int(ready)+1)

                    def assert_private_operands(self, script):
                        for required in ('pitch_lock ? nothing','deck 2 play ? nothing',
                                         'param_equal `crossfader` 0%'):
                            if required not in script:
                                raise AssertionError(f'Missing guard {required}')
                        if (case!='two-deck' and 'deck 4 play ? nothing' not in script
                                or any(locator in script for locator in locators) or 'deck 1 pitch' in script):
                            raise AssertionError('The pitch guard exposed a locator or targeted the wrong deck.')

                peer = Peer()
                native = VirtualDJConnection(peer)
                selections = tuple(locator_digest(locator) for locator in locators)
                roster = 2 if case=='two-deck' else 4
                scope = dict(beat=-.008,position_ms=-4,bpm=original['get_bpm'],pitch=.495,
                             original_bpm=original['get_bpm absolute'],ratio=.98808735,cutoff=101.2,
                             dispatch=peer.dispatch)
                if case in ('unchanged','two-deck'):
                    native.guarded_successor_pitch(selections,roster,**scope)
                else:
                    exception,pattern = {
                        'revoked':(PlaybackError,'was revoked'),
                        'lost-receipt':(PlaybackError,'could not be confirmed'),
                        'receipt-times-out':(PlaybackReadTimeout,'is late'),
                        'cleanup-times-out':(SuccessorPitchCleanupUnconfirmed,'Stop to verify cleanup'),
                    }.get(case,(PlaybackError,'live pair changed'))
                    with self.assertRaisesRegex(exception,pattern):
                        native.guarded_successor_pitch(selections,roster,**scope)
                self.assertEqual(len(peer.attempts),0 if case=='staged-outgoing-swap' else 1)
                self.assertEqual(peer.pitch_writes,[98.808735] if case in ('unchanged','two-deck') else [])
                self.assertEqual(len(peer.native_scopes),2)
                self.assertAlmostEqual(peer.native_scopes[0],100.55)
                self.assertEqual(peer.native_scopes[1],100.9)
                if peer.attempts:
                    path = '/vdj/'+VirtualDJ.path(peer.attempts[0])
                    self.assertLessEqual(len(path.encode('ascii')),950)
                    self.assertLessEqual(len(encode_osc(path)),960)
                if case=='cleanup-times-out':
                    self.assertNotEqual(peer.variables['$hpt'],'0')
                    self.assertEqual(peer.variables['$hpo'],locators[0])
                else:
                    self.assertEqual(peer.scratch_clears,['$hpt','$hpo','$hpl'])
                    self.assertEqual(list(peer.variables.values()),['0']*3)
                    if peer.attempts:
                        peer.apply(peer.attempts[0])  # Duplicate delivery cannot consume a revoked nonce.
                        self.assertEqual(len(peer.pitch_writes),int(case in ('unchanged','two-deck')))

    def test_native_successor_pitch_never_stages_local_or_noncanonical_paths(self):
        from hyphy_engine.catalog import locator_digest
        from hyphy_engine.virtualdj_playback import VirtualDJConnection

        for bad in ('/music/Exact.mp3','/music/exact.mp3','netsearch://bpabc123','netsearch://AP123'):
            for target in (0,1):
                with self.subTest(locator=bad, deck=target+1):
                    pair = ['netsearch://bp101','netsearch://ap202']
                    pair[target] = bad
                    peer = Mock(deadline=None)
                    peer.native_deadline.return_value = nullcontext()
                    peer.query.side_effect = pair
                    dispatch = Mock()
                    with self.assertRaisesRegex(PlaybackError,'no verified streaming pitch guard'):
                        VirtualDJConnection(peer).guarded_successor_pitch(tuple(map(locator_digest,pair)),4,
                            beat=-.008,position_ms=-4,bpm=127.4681,pitch=.495,original_bpm=128.7215,
                            ratio=.98808735,cutoff=101,dispatch=dispatch)
                    self.assertEqual([call.args[0] for call in peer.query.call_args_list],
                                     ['deck 1 get_filepath','deck 2 get_filepath'])
                    peer.send_text.assert_not_called()
                    peer.send.assert_not_called()
                    dispatch.assert_not_called()

    def test_paused_mixer_restore_wire_guards_exact_cue_and_only_writes_the_incoming_controls(self):
        from hyphy_engine.catalog import locator_digest, recording_id
        from hyphy_engine.dj_bridge import VirtualDJ, encode_osc
        from hyphy_engine.virtualdj_playback import (PAUSED_MIXER_ARM_SCRATCH, PausedMixerRestoreUnconfirmed,
                                                   VirtualDJConnection)

        marker,*slots = PAUSED_MIXER_ARM_SCRATCH
        locators = ('netsearch://bp12345678','netsearch://ap1234567890')
        ids = tuple(recording_id('virtualdj',locator_digest(locator)) for locator in locators)
        observed = {'eq_low_freq':0.,'eq_high_freq':.5,'eq_mid_freq':.5,'stem Vocal':0.,'stem Instru':0.,'level':.421875}
        restore = {'eq_low_freq':.5,'stem Vocal':.5,'stem Instru':.5,'level':.5625}
        cue = {'beat':31.99121856689453,'positionMs':15963.}
        for pair in ((1,2),(2,1)):
            for outcome in ('accepted','still-ready','pending','invalid-locator'):
                with self.subTest(pair=pair,outcome=outcome):
                    outgoing,incoming = pair
                    peer = Mock()
                    values = dict.fromkeys(PAUSED_MIXER_ARM_SCRATCH,'0')
                    scratch_clears = []
                    actions = []
                    peer.native_deadline.side_effect = lambda cutoff:nullcontext()

                    def query(script, _kind):
                        if script.startswith('get_var '):return values[script.split("'")[1]]
                        if script==f'deck {outgoing} get_filepath':return locators[0]
                        return '/exact/other.wav' if outcome=='invalid-locator' else locators[1]

                    def write(script, value=None):
                        name = script.split("'")[1]
                        values[name] = value if value is not None else script.split()[-1]
                        if values[name]=='0':scratch_clears.append(name)

                    def dispatch(script):
                        actions.append(script)
                        self.assertEqual([values[slot] for slot in slots],list(locators))
                        for deck,slot in zip(pair,slots,strict=True):
                            self.assertIn(f"param_equal `deck {deck} get_filepath` `get_var '{slot}'` ?",script)
                            side = 'left' if deck==1 else 'right'
                            self.assertIn(f"deck {deck} cross_assign '{side}' ?",script)
                        self.assertIn("get_decks 4 ?",script)
                        self.assertIn(f'deck {outgoing} play ?',script)
                        self.assertIn(f'deck {incoming} play ? :',script)
                        self.assertIn('deck 3 play ? :',script)
                        self.assertIn('deck 4 play ? :',script)
                        self.assertIn(f'param_equal `deck {incoming} get_beatpos` {cue["beat"]} ?',script)
                        self.assertIn(f'param_equal `deck {incoming} get_time elapsed absolute` {cue["positionMs"]} ?',script)
                        self.assertNotIn(' && ',script)
                        self.assertFalse(any(locator in script for locator in locators))
                        for name,value in restore.items():
                            self.assertIn(f'param_equal `deck {incoming} {name}` {observed[name]*100:.8g}% ?',script)
                            self.assertIn(f'deck {incoming} {name} {value*100:.4f}% &',script)
                        self.assertEqual(re.findall(r'deck ([12]) (?:level|eq_[a-z_]+|stem [A-Za-z]+) [\d.]+% &',script),
                                         [str(incoming)]*len(restore))
                        self.assertNotRegex(script,r'deck [1-4] (?:pause|play_sync|unload|goto|loop_exit)\b')
                        self.assertLessEqual(len(encode_osc('/vdj/'+VirtualDJ.path(script))),960)
                        nonce = int(values[marker])
                        self.assertRegex(script,rf"get_var '{re.escape(marker)}'` {nonce} \? set_var '{re.escape(marker)}' {nonce+2} &")
                        values[marker] = str(nonce+{'accepted':1,'still-ready':0,'pending':2}[outcome])

                    peer.send.side_effect = write
                    peer.send_text.side_effect = write
                    peer.query.side_effect = query
                    native = VirtualDJConnection(peer)
                    args = dict(cue=cue,observed=observed,restore=restore,cutoff=101.25,dispatch=dispatch)
                    if outcome in ('still-ready','pending'):
                        with self.assertRaises(PausedMixerRestoreUnconfirmed):
                            native.guarded_paused_mixer_restore(pair,ids,**args)
                    else:
                        self.assertEqual(native.guarded_paused_mixer_restore(pair,ids,**args),outcome=='accepted')
                    self.assertEqual(len(actions),int(outcome!='invalid-locator'))
                    self.assertEqual(scratch_clears,list(PAUSED_MIXER_ARM_SCRATCH) if actions else [])

    def test_virtualdj_pre_fader_read_is_independent_of_measured_transitions(self):
        from hyphy_engine.virtualdj_playback import VirtualDJConnection

        native = Mock()
        native.query.return_value = .2
        with patch('hyphy_engine.virtualdj_playback.setting',return_value='0'):
            connection = VirtualDJConnection(native)
        self.assertTrue(connection.supports_pre_fader_signal)
        self.assertFalse(connection.supports_source_signal)
        self.assertEqual(connection.read(Reading('pre_fader_signal_level',2)),.2)
        native.query.assert_called_once_with('deck 2 get_level',None)

    def test_custom_software_supplies_observed_identity_and_manual_control(self):
        playback = TestPlaybackBackend()
        session = DJSession(Lock(), playback=playback)
        self.assertTrue(session.observe_once())
        program = session.program()
        self.assertEqual(program['backend'], playback.name)
        self.assertEqual(program['current'], playback.recording)
        self.assertEqual(program['positionSeconds'], 1)
        self.assertTrue(program['playing'])
        with session.lock:
            session.state['phase'] = 'takeover'
        result = session.console_control({'control': 'pause', 'deck': 1,
                                          'expectedTrackId': playback.recording,
                                          'observedAt': time.time()})
        self.assertTrue(result['verified'])
        self.assertEqual(playback.actions, [Action('pause', 1)])
        self.assertFalse(session.program()['playing'])
        self.assertEqual(playback.budgets, [(.2, 2), (.3, 4)])

    def test_handoff_sends_one_addressed_start_then_gated_crossfade(self):
        playback = TestPlaybackBackend()
        session = DJSession(Lock(), playback=playback)
        handoff = NativeHandoff(session.q, session.send, session.sleep)
        with session.connect(timeout=.4) as connection:
            handoff.dispatch(connection, 1, 2, 8)
            with self.assertRaisesRegex(PlaybackError, 'already dispatched'):
                handoff.dispatch(connection, 1, 2, 8)
        self.assertEqual(playback.actions, [
            Action('set_master_deck', 1), Action('start_synced', 2),
            Action('ramp', 1, ('hyphy_engine_crossfade', 'crossfader', None, 0, 1, 8)),
        ])
