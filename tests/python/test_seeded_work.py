"""A fixture's due work and decoder service are independent of host time."""

from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'eval'))
from seeded_analysis import FixturePreparation
from seeded_decks import Deck, FixtureTransport, fixture_recording
from seeded_work import FixtureWorkSchedule
from hyphy_engine.playback import PlaybackError


class SeededWorkTests(unittest.TestCase):
    def test_callbacks_are_visible_in_due_time_and_submission_order(self):
        now = [0.]
        ran = []
        schedule = FixtureWorkSchedule(lambda:now[0])
        first = schedule.thread(target=ran.append,args=('first refill',),name='hyphy-engine-hyphy-curator-refill')
        second = schedule.thread(target=ran.append,args=('second refill',),name='hyphy-engine-hyphy-curator-refill')
        relation = schedule.thread(target=ran.append,args=('relations',),name='hyphy-curator-artist-relations')
        for job in (first,second,relation):
            job.start()
        now[0] = .23
        schedule.complete_ready()
        self.assertEqual(ran,[])
        self.assertTrue(first.is_alive())
        self.assertEqual(schedule.next_ready_at,.24)
        now[0] = .24
        schedule.complete_ready()
        self.assertEqual(ran,['relations'])
        self.assertFalse(relation.is_alive())
        now[0] = .48
        schedule.complete_ready()
        self.assertEqual(ran,['relations','first refill','second refill'])
        self.assertIsNone(schedule.next_ready_at)

    def preparation(self, count=1):
        tracks = [fixture_recording(i, f'Track {i}', f'Artist {i}', 'House', 124, 'beatport')
                  for i in range(count)]
        session = SimpleNamespace(preparation_decks=lambda: (3, 4))
        evidence = SimpleNamespace(decode_seconds=.24, report=Mock(side_effect=lambda row: {'id': row['id']}))
        return FixturePreparation(session, 'revision', tracks, {}, evidence), FixtureTransport(tracks), tracks

    def test_decoder_cannot_take_credit_for_hold_or_short_runway(self):
        prep, connection, (track,) = self.preparation()
        for at,budget in ((0,12),(.12,12),(5,11.9),(9,11.9),(20,12),(30,12)):
            connection.seconds = at
            prep.step(connection,budget)
            self.assertFalse(prep.done)
        prep.evidence.report.assert_not_called()
        connection.seconds = 30.12
        prep.step(connection,12)
        self.assertTrue(prep.done)
        prep.evidence.report.assert_called_once_with(track)
        self.assertEqual(prep.cache, {track['id']: {'id': track['id']}})
        self.assertIsNone(connection.decks[3].track)

    def test_navigation_observes_exact_muted_spares_without_touching_program(self):
        prep, connection, tracks = self.preparation(count=2)
        original_decks = connection.decks.copy()
        self.assertFalse(prep.navigation_idle())
        self.assertEqual(prep.jobs, [])
        prep.step(connection, 12)
        self.assertFalse(prep.navigation_idle())
        first, = prep.jobs
        self.assertEqual((first.deck, first.loaded), (3, tracks[0]['engine']['selection_id']))
        self.assertEqual(connection.decks[3].controls['level'], 0)
        self.assertFalse(connection.decks[3].playing)
        prep.step(connection, 12)
        self.assertTrue(prep.navigation_idle())
        self.assertEqual([job.deck for job in prep.jobs], [3, 4])
        self.assertIsNot(getattr(connection, 'supports_exact_automatic_preparation', False), True)
        prep.close(connection)
        self.assertEqual(connection.decks, original_decks)
        prep.evidence.report.assert_not_called()

    def test_close_keeps_foreign_paused_deck_and_releases_other_claim(self):
        prep, connection, tracks = self.preparation(count=2)
        original_d = connection.decks[4]
        prep.step(connection, 12)
        prep.step(connection, 12)
        # Even an operator's reload of the same recording is not this claim.
        foreign = connection.decks[3] = Deck(track=tracks[0])
        with self.assertRaisesRegex(PlaybackError, 'no longer owns'):
            prep.close(connection)
        self.assertIs(connection.decks[3], foreign)
        self.assertIs(connection.decks[4], original_d)
        prep.evidence.report.assert_not_called()

    def test_releasing_a_spare_preserves_the_exact_pending_recording(self):
        prep, connection, (track,) = self.preparation()
        prep.step(connection, 12)
        prep.session.preparation_decks = lambda: (4,)
        prep.step(connection, 12)
        self.assertIsNone(connection.decks[3].track)
        self.assertEqual(connection.decks[4].track, track)
        self.assertTrue(prep.jobs[0].done)
