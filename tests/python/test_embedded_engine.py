"""Exercise the public API from an installed wheel without a DJ host."""
from contextlib import contextmanager
import unittest
from unittest.mock import patch

from hyphy_engine.catalog import locator_digest, recording_id
from hyphy_engine.engine import create_session


class SimulatedLibrary:
    supports_stems = False
    namespace = 'simulated'
    name = 'Simulated playback'
    settle_seconds = 0

    def __init__(self):
        self.scope = locator_digest('test crate')
        self.tracks = [self.track(title) for title in ('Opening theme', 'After midnight')]
        self.cursor = 0
        self.loaded = {}
        self.commands = []
        self.connections = 0
        self.crossfader = 0.5
        self.playing = {1: False, 2: False}
        self.position = {1: 0, 2: 0}
        self.master = None

    def track(self, title):
        digest = locator_digest(title)
        return {
            'id': recording_id(self.namespace, digest),
            'engine': {'name': self.namespace, 'selection_id': digest, 'folder_id': self.scope},
            'title': title, 'artist': 'Test artist', 'genre': 'House',
            'bpm': 124, 'key': 'Am', 'camelot': '8A', 'engineChecked': True,
        }

    @contextmanager
    def connect(self, *, timeout, budget_seconds=None):
        self.connections += 1
        yield self

    def status(self):
        return {'automix': False, 'decks': [{'playing': playing} for playing in self.playing.values()]}

    def read(self, reading):
        track = self.loaded.get(reading.deck, {})
        deck = reading.deck
        if reading.field == 'beat_position' and self.playing[deck]:
            self.position[deck] += 1
        beat = self.position.get(deck, 0)
        fields = {
            'loaded': bool(track), 'playing': self.playing.get(deck, False), 'load_error': False,
            'selection_id': (track.get('engine') or {}).get('selection_id'),
            'recording_id': track.get('id'), 'title': track.get('title'),
            'artist': track.get('artist'), 'bpm': track.get('bpm'),
            'original_bpm': track.get('bpm'), 'key': track.get('key'),
            'first_beat_ms': 0, 'beat_position': beat, 'bar_phase': (beat % 4) / 4,
            'position_ms': beat * 60_000 / 124, 'signal_level': 1, 'synced': self.playing.get(deck, False),
            'crossfader': self.crossfader, 'control': 0.5, 'variable_beat_grid': False,
            'crossfader_side': reading.argument == ('left' if deck == 1 else 'right'),
            'master_deck': self.master == deck,
        }
        return fields[reading.field]

    def execute(self, *actions):
        for action in actions:
            self.commands.append(action.kind)
            if action.kind == 'set_crossfader':
                self.crossfader = action.args[0]
            elif action.kind == 'unload':
                self.loaded.pop(action.deck, None)
            elif action.kind in {'start', 'start_synced', 'pause'}:
                self.playing[action.deck] = action.kind != 'pause'
            elif action.kind == 'set_master_deck':
                self.master = action.deck
            elif action.kind == 'ramp':
                self.crossfader = action.args[-2]
            elif action.kind == 'seek_first_beat':
                self.position[action.deck] = 0
            elif action.kind not in {'key_lock', 'set_pitch_ratio', 'cancel_ramp'}:
                raise AssertionError(f'Unexpected command {action.kind}')

    def console_controls(self, deck, loaded):
        return {'sampledAt': 0}

    def refresh_console_controls(self, deck, cached):
        return cached

    def validate_query(self, query):
        pass

    def keywords(self, *values):
        return ' '.join(value for value in values if value)

    def folder(self, connection):
        return {'id': self.scope, 'name': 'Test crate'}

    def selected(self, connection, include_details=False):
        track = self.tracks[self.cursor]
        row = {'id': track['engine']['selection_id'], 'artist': track['artist']}
        if include_details:
            row['metadata'] = track
        return row

    def search(self, connection, query, *, send):
        self.cursor = 0

    def reset(self, connection, *, send):
        self.cursor = 0

    def advance(self, connection, amount, *, send):
        self.cursor = min(len(self.tracks) - 1, max(0, self.cursor + amount))

    def count(self, connection, *, query):
        return len(self.tracks)

    def load_selected(self, connection, deck, digest, scope, *, wait, before_dispatch):
        track = self.tracks[self.cursor]
        if scope != self.scope or track['engine']['selection_id'] != digest:
            raise AssertionError('Exact selection or catalog scope changed.')
        before_dispatch()
        self.loaded[deck] = track
        return {'sent': True, 'verified': True}


class EmbeddedEngineTests(unittest.TestCase):
    def test_discover_plan_and_prepare_with_independent_adapters(self):
        simulated = SimulatedLibrary()
        with patch('hyphy_engine.dj_bridge.VirtualDJ', side_effect=AssertionError('VirtualDJ opened')):
            session = create_session(playback=simulated, catalog=simulated, loader=simulated)
            self.addCleanup(session.crate.close)
            self.assertFalse(session.snapshot()['active'])
            self.assertEqual(simulated.connections, 0)
            self.assertTrue(session.observe_once())
            session.discover('house')
            session.worker.join(timeout=5)
            self.assertFalse(session.worker.is_alive())
            discovered = session.snapshot()
            self.assertEqual(discovered['phase'], 'catalog-ready', discovered['lastError'])
            ids = [track['id'] for track in simulated.tracks]
            self.assertEqual([track['id'] for track in discovered['candidates']], ids)
            session.plan(ids, excerpt_bars=0, mix_style='quick')
            session.prepare()
            session.worker.join(timeout=12)
            self.assertFalse(session.worker.is_alive())
            prepared = session.snapshot()
            self.assertEqual(prepared['phase'], 'ready', prepared['lastError'])
            self.assertEqual([deck['id'] for deck in prepared['telemetry']['decks']], ids)
            self.assertFalse(any(deck['playing'] for deck in prepared['telemetry']['decks']))
            self.assertEqual(simulated.commands.count('set_pitch_ratio'), 2)
            with self.assertRaisesRegex(ValueError, 'no measured analysis adapter'):
                session.prepare_analysis()
            with self.assertRaisesRegex(ValueError, 'needs a prepared set'):
                session.start(immediate=True)


    def test_quick_set_completes_a_synchronized_handoff(self):
        simulated = SimulatedLibrary()
        session = create_session(playback=simulated, catalog=simulated, loader=simulated)
        self.addCleanup(session.crate.close)
        with patch.object(session, 'sleep', side_effect=lambda _: session.check()):
            session.discover('house')
            session.worker.join(timeout=5)
            ids = [track['id'] for track in simulated.tracks]
            session.plan(ids, seconds=15, excerpt_bars=0, mix_style='quick')
            session.start()
            session.worker.join(timeout=10)
        self.assertFalse(session.worker.is_alive())
        state = session.snapshot()
        self.assertEqual(state['phase'], 'completed', state['lastError'])
        self.assertEqual(len(state['transitions']), 1)
        transition = state['transitions'][0]
        self.assertEqual((transition['from'], transition['to']), tuple(ids))
        self.assertTrue(transition['verified'])
        self.assertEqual(simulated.commands.count('start'), 1)
        self.assertEqual(simulated.commands.count('start_synced'), 1)
        self.assertFalse(any(simulated.playing.values()))


    def test_analysis_receipt_is_read_through_injected_service(self):
        simulated = SimulatedLibrary()
        track_id = simulated.tracks[0]['id']
        report = {'tracks': [{'id': track_id, 'energyMap': {'reportDigest': 'verified-digest'}}]}

        class MeasuredFeatures:
            def read_features(self, identifier):
                if identifier == track_id:
                    return {'features': [{'rmsDb': -15}]}, 'verified-digest'

        session = create_session(playback=simulated, catalog=simulated, loader=simulated,
                                 analysis=MeasuredFeatures())
        self.addCleanup(session.crate.close)
        with patch('hyphy_engine.cue_planner.read_scan', side_effect=AssertionError('Native receipt opened')):
            session.verify_analysis_receipts(report)
            report['tracks'][0]['energyMap']['reportDigest'] = 'old-digest'
            with self.assertRaisesRegex(ValueError, 'Verified audio changed'):
                session.verify_analysis_receipts(report)
        self.assertEqual(simulated.connections, 0)


if __name__ == '__main__':
    unittest.main()
