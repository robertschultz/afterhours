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
        self.supports_local_first_beat = False
        self.local_first_beat = 22.665
        self.position = 23
        self.beat_position = .0004
        self.local_reads = 0
        self.on_local_read = None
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
        if command == 'deck 4 get_firstbeat_local':
            self.local_reads += 1
            if self.on_local_read:
                self.on_local_read(self.local_reads)
            return self.reply(self.local_first_beat)
        if command == 'deck 4 get_time elapsed absolute':
            return self.position
        if command == 'deck 4 get_beatpos':
            return self.beat_position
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

    def local_fixture(self):
        session, peer, track = self.paused_analysis(repeat(PlaybackReadTimeout('No direct first-beat reply.')))
        peer.supports_local_first_beat = True
        peer.bpm = 76.00181579589844
        track['bpm'] = 76
        return session, peer, track

    def test_supported_local_field_is_not_used_for_one_first_beat_miss_or_for_other_fields(self):
        failure = PlaybackReadTimeout('A native read did not reply.')
        session, peer, track = self.paused_analysis([failure,23,23,23,23])
        peer.supports_local_first_beat = True
        measured = session.analyze_deck(peer,track,4,clock=lambda: peer.now)
        self.assertNotIn('firstBeatReadback',measured)
        self.assertEqual(peer.local_reads,0)

        session, peer, track = self.local_fixture()
        query = peer.query
        def no_key(command,kind=None):
            if command=='deck 4 get_key':return peer.reply(failure)
            return query(command,kind)
        peer.query = no_key
        with self.assertRaises(PausedMetadataReadTimeout):
            session.analyze_deck(peer,track,4,clock=lambda: peer.now)
        self.assertEqual((peer.first_beat_reads,peer.local_reads),(0,0))
        self.assert_one_preparation(session,peer,track)

    def test_missing_local_reply_returns_to_the_preferred_direct_measurement(self):
        failure = PlaybackReadTimeout('No first-beat reply.')
        session, peer, track = self.paused_analysis([failure,failure,23,23,23,23])
        peer.supports_local_first_beat = True
        peer.local_first_beat = failure
        measured = session.analyze_deck(peer,track,4,clock=lambda: peer.now)
        self.assertNotIn('firstBeatReadback',measured)
        self.assertEqual((peer.first_beat_reads,peer.local_reads),(6,1))
        self.assert_one_preparation(session,peer,track)

    def test_local_fallback_requires_four_matching_reads_with_absolute_pointer_at_grid_origin(self):
        session, peer, track = self.local_fixture()
        # A small first measurement variation still needs four subsequent
        # matching observations, even if both values are individually plausible.
        peer.on_local_read = lambda count: setattr(peer,'local_first_beat',22.650 if count==1 else 22.665)
        measured = session.analyze_deck(peer,track,4,clock=lambda: peer.now)
        self.assertEqual(measured['bpm'],peer.bpm)
        self.assertEqual(measured['firstBeatReadback'],{
            'source':'native-first-phrase-at-beat-zero','milliseconds':22.665,
            'positionMilliseconds':23,'beatPosition':.0004})
        self.assertEqual(peer.first_beat_reads,2)
        self.assertEqual(peer.local_reads,5)
        self.assert_one_preparation(session,peer,track)

    def test_local_fallback_does_not_back_project_the_actual_good_day_mid_track_sample(self):
        session, peer, track = self.local_fixture()
        peer.beat_position = 74.86094665527344
        peer.position = 59122
        peer.local_first_beat = 50547.91796875
        with self.assertRaises(PausedMetadataReadTimeout):
            session.analyze_deck(peer,track,4,clock=lambda: peer.now)
        self.assertGreater(peer.first_beat_reads,2)
        self.assertEqual(peer.local_reads,0)
        self.assert_one_preparation(session,peer,track)

    def test_local_fallback_rejects_absolute_pointer_that_does_not_agree_with_origin(self):
        session, peer, track = self.local_fixture()
        peer.position = 27  # A beat near zero alone does not establish the downbeat.
        with self.assertRaises(PausedMetadataReadTimeout):
            session.analyze_deck(peer,track,4,clock=lambda: peer.now)
        self.assertGreater(peer.local_reads,0)
        self.assert_one_preparation(session,peer,track)

    def test_local_fallback_yields_on_manually_changed_transport_or_selection(self):
        for field, value in (('playing',True),('locator','another recording'),('loaded',False)):
            with self.subTest(field=field):
                session, peer, track = self.local_fixture()
                peer.on_local_read = lambda _count:setattr(peer,field,value)
                session.remember_record = Mock()
                with self.assertRaisesRegex(PlaybackError,'paused deck or recording changed|paused recording was unloaded'):
                    session.analyze_deck(peer,track,4,clock=lambda: peer.now)
                session.remember_record.assert_not_called()
                self.assert_one_preparation(session,peer,track)

    def test_stop_or_late_clock_during_final_local_read_prevents_publish(self):
        for stop in (True,False):
            with self.subTest(stop=stop):
                session, peer, track = self.local_fixture()
                session.remember_record = Mock()

                def disrupt(count):
                    if count==4:
                        if stop:session.stop()
                        else:peer.now += 15
                peer.on_local_read = disrupt
                with self.assertRaises(Cancelled if stop else PlaybackReadTimeout):
                    session.analyze_deck(peer,track,4,clock=lambda: peer.now)
                session.remember_record.assert_not_called()
                self.assertEqual(peer.local_reads,4)
                self.assert_one_preparation(session,peer,track)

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
