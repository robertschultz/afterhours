"""Exercise the semantic playback contract without VirtualDJ scripts or OSC."""

from contextlib import contextmanager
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
        from hyphy_engine.virtualdj_playback import VirtualDJConnection

        locator = 'netsearch://bp12345678'
        original = {'get_beatpos':-.008,'get_time elapsed absolute':-4,
                    'get_bpm':127.46810913085938,'get_bpm absolute':128.72154235839844,'pitch':49.5}
        changes = {'unchanged':{},'load':{'locator':'netsearch://bp87654321'},'seek':{'get_beatpos':4},
                   'position':{'get_time elapsed absolute':0},'pitch':{'pitch':49.501},
                   'bpm':{'get_bpm':127.5},'source-tempo':{'get_bpm absolute':128.8},
                   'playing':{'playing':True},'linked':{'linked':True},'lost-receipt':{}}

        for case,edit in changes.items():
            with self.subTest(case=case):
                class Peer:
                    variables = {}
                    pitch_writes = []
                    attempts = []

                    def send(self, script):
                        marker,value = re.fullmatch(r"set_var '([^']+)' (\d+)",script).groups()
                        self.variables[marker] = value

                    def send_text(self, script, text):
                        name, = re.fullmatch(r"set_var '([^']+)'",script).groups()
                        self.variables[name] = text

                    def query(self, script, kind):
                        if script=='deck 2 get_filepath':
                            return locator
                        name, = re.fullmatch(r"get_var '([^']+)'",script).groups()
                        return self.variables[name]

                    def dispatch(self, script):
                        self.attempts.append(script)
                        self.assert_literal_operands(script)
                        marker,ready = re.search(r"param_equal `get_var '([^']+)'` (\d+)",script).groups()
                        if case=='lost-receipt':
                            return  # No matching outcome ever arrived. Never replay this send.
                        if self.variables[marker] != ready:
                            return
                        self.variables[marker] = str(int(ready)+2)
                        slot, = re.search(r"param_equal `deck 2 get_filepath` `get_var '([^']+)'`",script).groups()
                        values = {**original,'locator':locator,**edit}
                        match = (values['locator'].casefold() == self.variables[slot].casefold()
                                 and not (edit.get('playing') or edit.get('linked')))
                        for verb in original:
                            operand = re.search(rf'param_equal `deck 2 {re.escape(verb)}` ([-.\d]+)%? \?',script)
                            match = float(operand[1]) == values[verb] and match
                        if match:
                            correction, = re.search(r'deck 2 pitch ([.\d]+)% &',script).groups()
                            self.pitch_writes.append(float(correction))
                            self.variables[marker] = str(int(ready)+1)

                    def assert_literal_operands(self, script):
                        for required in ('pitch_lock ? nothing','deck 2 play ? nothing','deck 4 play ? nothing'):
                            if required not in script:
                                raise AssertionError(f'Missing guard {required}')
                        if locator in script or 'deck 1 pitch' in script:
                            raise AssertionError('The pitch command exposed a locator or targeted the playing deck.')

                peer = Peer()
                native = VirtualDJConnection(peer)
                scope = dict(beat=-.008,position_ms=-4,bpm=original['get_bpm'],pitch=.495,
                             original_bpm=original['get_bpm absolute'],ratio=.98808735,dispatch=peer.dispatch)
                if case == 'unchanged':
                    native.guarded_successor_pitch(locator_digest(locator),4,**scope)
                else:
                    pattern = 'could not be confirmed' if case=='lost-receipt' else 'paused successor changed'
                    with self.assertRaisesRegex(PlaybackError,pattern):
                        native.guarded_successor_pitch(locator_digest(locator),4,**scope)
                self.assertEqual(len(peer.attempts),1)
                self.assertEqual(peer.pitch_writes,[98.808735] if case=='unchanged' else [])
                self.assertEqual(list(peer.variables.values()),['0','0'])
                if case=='unchanged':
                    peer.dispatch(peer.attempts[0])  # A delayed duplicate cannot consume the revoked nonce.
                    self.assertEqual(peer.pitch_writes,[98.808735])

    def test_native_successor_pitch_never_stages_local_or_noncanonical_paths(self):
        from hyphy_engine.catalog import locator_digest
        from hyphy_engine.virtualdj_playback import VirtualDJConnection

        for locator in ('/music/Exact.mp3','/music/exact.mp3','netsearch://bpabc123','netsearch://AP123'):
            with self.subTest(locator=locator):
                peer = Mock()
                peer.query.return_value = locator
                dispatch = Mock()
                with self.assertRaisesRegex(PlaybackError,'no verified streaming pitch guard'):
                    VirtualDJConnection(peer).guarded_successor_pitch(locator_digest(locator),4,
                        beat=-.008,position_ms=-4,bpm=127.4681,pitch=.495,original_bpm=128.7215,
                        ratio=.98808735,dispatch=dispatch)
                peer.query.assert_called_once_with('deck 2 get_filepath','text')
                peer.send_text.assert_not_called()
                peer.send.assert_not_called()
                dispatch.assert_not_called()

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
