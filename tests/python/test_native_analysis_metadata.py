"""The paused native analysis loop treats incomplete metadata as missing."""
from itertools import repeat
from threading import Lock
import unittest
from unittest.mock import Mock

from hyphy_engine.catalog import locator_digest, recording_id
from hyphy_engine.native_analysis import NativeAnalysisUnsettled, PausedMetadataReadTimeout
from hyphy_engine.playback import PlaybackError, PlaybackReadTimeout
from hyphy_engine.vdj_session import Cancelled, DJSession


class PausedMetadataPeer:
    def __init__(self, first_beats):
        self.now = 0.
        self.locator = 'fixture recording'
        self.playing = False
        self.loaded = False
        self.bpm = 123.0063
        self.first_beats = iter(first_beats)
        self.first_beat_delay = {}
        self.identity_readings = None
        self.identity_reads = 0
        self.identity_delay = {}
        self.on_identity_read = None
        self.sample_starts = []
        self.first_beat_reads = 0
        self.timeouts = 0
        self.commands = []

    def query(self, command, kind=None):
        if command == 'deck 4 get_bpm absolute':
            self.sample_starts.append(self.now)
            return self.bpm
        if command == 'deck 4 get_firstbeat':
            self.first_beat_reads += 1
            self.now += self.first_beat_delay.get(self.first_beat_reads, 0)
            return self.reply(next(self.first_beats))
        if command == 'deck 4 get_filepath':
            self.identity_reads += 1
            self.now += self.identity_delay.get(self.identity_reads, 0)
            if self.on_identity_read:
                self.on_identity_read(self.identity_reads)
            return self.reply(next(self.identity_readings) if self.identity_readings is not None else self.locator)
        return {
            'deck 4 get_key': 'Am',
            'deck 4 loaded': self.loaded,
            'deck 4 play': self.playing,
        }[command]

    def reply(self, value):
        if isinstance(value, PlaybackReadTimeout):
            self.timeouts += 1
            self.now += .45
        if isinstance(value, Exception):
            raise value
        return value

    def send(self, command):
        self.commands.append(command)


class NativeAnalysisMetadataTests(unittest.TestCase):
    def paused_analysis(self, first_beats, on_wait=None):
        peer = PausedMetadataPeer(first_beats)
        digest = locator_digest(peer.locator)
        track = {'id': recording_id('virtualdj', digest), 'title': 'Fixture recording', 'bpm': 120,
                 'engine': {'selection_id': digest}, 'engineChecked': True}
        session = DJSession(Lock())
        self.addCleanup(session.crate.close)
        session.update(active=True, phase='preparing')
        session.load = Mock(side_effect=lambda *_: setattr(peer, 'loaded', True))

        def wait(seconds):
            if on_wait and peer.timeouts:
                on_wait(session, peer)
            session.check()
            peer.now += seconds

        session.sleep = wait
        return session, peer, track

    def assert_one_preparation(self, session, peer, track):
        session.load.assert_called_once_with(peer, track, 4)
        self.assertEqual(peer.commands, ['deck 4 master_tempo on', 'deck 4 goto_first_beat'])

    def test_timeout_discards_three_previous_samples_and_requires_four_new_ones(self):
        failure = PlaybackReadTimeout('One first-beat reply is missing.')
        session, peer, track = self.paused_analysis([100, 100, 100, failure, 100, 100, 100, 100])
        measured = session.analyze_deck(peer, track, 4, clock=lambda: peer.now)
        self.assertEqual(measured['bpm'], 123.0063)
        self.assertEqual(measured['camelot'], '8A')
        self.assertEqual(peer.first_beat_reads, 8)
        self.assert_one_preparation(session, peer, track)

    def test_persistent_no_reply_expires_the_original_metadata_window(self):
        failure = PlaybackReadTimeout('No first-beat reply.')
        session, peer, track = self.paused_analysis(repeat(failure))
        with self.assertRaisesRegex(PausedMetadataReadTimeout, 'within 15 seconds') as error:
            session.analyze_deck(peer, track, 4, clock=lambda: peer.now)
        self.assertIs(error.exception.__cause__, failure)
        elapsed = peer.now - peer.sample_starts[0]
        self.assertGreaterEqual(elapsed, 15)
        self.assertLessEqual(elapsed, 15.45)
        self.assertTrue(all(start < peer.sample_starts[0] + 15 for start in peer.sample_starts))
        self.assertGreater(peer.first_beat_reads, 1)
        self.assert_one_preparation(session, peer, track)

    def test_other_playback_error_propagates_without_repeating_the_read(self):
        failure = PlaybackError('Native metadata was unusable.')
        session, peer, track = self.paused_analysis([failure])
        with self.assertRaises(PlaybackError) as error:
            session.analyze_deck(peer, track, 4, clock=lambda: peer.now)
        self.assertIs(error.exception, failure)
        self.assertEqual(peer.first_beat_reads, 1)
        self.assert_one_preparation(session, peer, track)

    def test_stop_during_wait_cancels_analysis_before_the_next_sample(self):
        failure = PlaybackReadTimeout('One first-beat reply is missing.')
        session, peer, track = self.paused_analysis([failure], lambda session, _: session.stop())
        with self.assertRaises(Cancelled):
            session.analyze_deck(peer, track, 4, clock=lambda: peer.now)
        self.assertTrue(session.cancel.is_set())
        self.assertEqual(peer.first_beat_reads, 1)
        self.assert_one_preparation(session, peer, track)

    def test_resume_refuses_a_playing_or_different_recording(self):
        for field, value in (('playing', True), ('locator', 'different recording')):
            with self.subTest(field=field):
                failure = PlaybackReadTimeout('One first-beat reply is missing.')
                session, peer, track = self.paused_analysis([failure], lambda _, peer: setattr(peer, field, value))
                with self.assertRaisesRegex(PlaybackError, 'paused deck or recording changed'):
                    session.analyze_deck(peer, track, 4, clock=lambda: peer.now)
                self.assertEqual(peer.first_beat_reads, 1)
                self.assert_one_preparation(session, peer, track)

    def test_fourth_sample_after_deadline_cannot_normalize_the_grid(self):
        session, peer, track = self.paused_analysis([100, 100, 100, 100])
        track['bpm'] = 172
        peer.bpm = 86
        peer.first_beat_delay[4] = 14
        with self.assertRaises(NativeAnalysisUnsettled):
            session.analyze_deck(peer, track, 4, clock=lambda: peer.now)
        self.assertEqual(peer.first_beat_reads, 4)
        self.assert_one_preparation(session, peer, track)

    def test_final_identity_confirmation_after_deadline_cannot_approve_metadata(self):
        failure = PlaybackReadTimeout('One first-beat reply is missing.')
        session, peer, track = self.paused_analysis([failure, 100, 100, 100, 100])
        track['bpm'] = 172
        peer.bpm = 86
        peer.identity_delay[2] = 14
        with self.assertRaisesRegex(PlaybackReadTimeout, 'within 15 seconds') as error:
            session.analyze_deck(peer, track, 4, clock=lambda: peer.now)
        self.assertIs(type(error.exception), PlaybackReadTimeout)
        self.assertEqual(peer.identity_reads, 2)
        self.assertEqual(peer.first_beat_reads, 5)
        self.assert_one_preparation(session, peer, track)

    def test_missing_paused_identity_read_requires_another_exact_check_before_sampling(self):
        failure = PlaybackReadTimeout('One first-beat reply is missing.')
        session, peer, track = self.paused_analysis([failure, 100, 100, 100, 100])
        peer.identity_readings = iter([PlaybackReadTimeout('Recording identity did not reply.'),
                                       peer.locator, peer.locator])
        measured = session.analyze_deck(peer, track, 4, clock=lambda: peer.now)
        self.assertEqual(measured['bpm'], 123.0063)
        self.assertEqual(peer.identity_reads, 3)
        self.assertEqual(peer.first_beat_reads, 5)
        self.assert_one_preparation(session, peer, track)

    def test_stop_in_final_identity_read_prevents_publishing_the_observed_metadata(self):
        failure = PlaybackReadTimeout('One first-beat reply is missing.')
        session, peer, track = self.paused_analysis([failure, 100, 100, 100, 100])
        session.remember_record = Mock()

        def stop_during_confirmation(read_count):
            if read_count == 2:
                session.stop()

        peer.on_identity_read = stop_during_confirmation
        with self.assertRaises(Cancelled):
            session.analyze_deck(peer, track, 4, clock=lambda: peer.now)
        session.remember_record.assert_not_called()
        self.assertEqual(peer.first_beat_reads, 5)
        self.assert_one_preparation(session, peer, track)
