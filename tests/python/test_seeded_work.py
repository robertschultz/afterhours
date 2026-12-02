"""A fixture's due work and decoder service are independent of host time."""

from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'eval'))
from seeded_analysis import FixturePreparation
from seeded_work import FixtureWorkSchedule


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

    def test_decoder_cannot_take_credit_for_hold_or_short_runway(self):
        now = [0.]
        connection = SimpleNamespace(monotonic=lambda:now[0])
        evidence = SimpleNamespace(decode_seconds=.24,report=Mock(return_value={'id':'candidate'}))
        prep = FixturePreparation('revision',[{'id':'candidate'}],{},evidence)
        for at,budget in ((0,12),(.12,12),(5,11.9),(9,11.9),(20,12),(30,12)):
            now[0] = at
            prep.step(connection,budget)
            self.assertFalse(prep.done)
        evidence.report.assert_not_called()
        now[0] = 30.12
        prep.step(connection,12)
        self.assertTrue(prep.done)
        evidence.report.assert_called_once()
        self.assertEqual(prep.cache,{'candidate':{'id':'candidate'}})
