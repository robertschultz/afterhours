"""Exercise the semantic playback contract without VirtualDJ scripts or OSC."""

from contextlib import contextmanager
from threading import Lock
import time
import unittest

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
