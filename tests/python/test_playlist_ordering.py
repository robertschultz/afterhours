"""Smart Shuffle operates only on the supplied verified recording IDs."""

import unittest
from unittest.mock import Mock, patch

from hyphy_engine import tempo_planner
from hyphy_engine.playlist_ordering import smart_order
from test_playlist_playback import recording


class PlaylistOrderingTests(unittest.TestCase):
    def test_full_500_record_route_keeps_every_record_without_mutating_input(self):
        tracks=[recording(index,bpm=111+index%18) for index in range(500)]
        before=list(tracks)
        check=Mock()
        order=smart_order(tracks,seconds=120,timed=False,cache={},seed='fixture',check=check)
        self.assertEqual(tracks,before)
        self.assertNotEqual(list(order),tracks)
        self.assertCountEqual([row['id'] for row in order],[row['id'] for row in tracks])
        self.assertEqual(len(tempo_planner.estimate(order,120)),500)
        self.assertLessEqual(check.call_count,13)

    def test_shuffling_can_keep_the_only_viable_opener_when_the_source_is_already_well_ordered(self):
        tracks=[recording(1,bpm=107), recording(2,bpm=112), recording(3,bpm=100)]
        order=smart_order(tracks,seconds=120,timed=False,cache={},seed='fixture',check=lambda:None)
        self.assertEqual([row['bpm'] for row in order],[107,100,112])

    def test_pair_scoring_uses_only_compatible_replay_verified_cue_windows(self):
        tracks=[recording(i) for i in range(1,5)]
        first,second,third,_=[row['id'] for row in tracks]
        good={'replayVerified':True,'exitReplayVerified':True,
              'entry':{'rmsDb':-12,'bassDb':-19},'exit':{'rmsDb':-14,'bassDb':-15}}
        cache={first:{'preparationSeconds':120,'cueCandidates':[good]},
               second:{'preparationSeconds':30,'cueCandidates':[good]},
               third:{'preparationSeconds':120,'cueCandidates':[{**good,'exitReplayVerified':False}]}}
        with patch('hyphy_engine.playlist_ordering.transition_cost',return_value=0) as cost:
            smart_order(tracks,seconds=120,timed=False,cache=cache,seed='fixture',check=lambda:None)
        self.assertTrue(cost.called)
        for call in cost.call_args_list:
            self.assertEqual(call.args[2],{first:good})
