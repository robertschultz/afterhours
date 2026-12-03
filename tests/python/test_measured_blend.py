import unittest
from unittest.mock import patch

from hyphy_engine import cue_planner
from hyphy_engine.bass_swap import support_swap_for_cues, valid_swap
from hyphy_engine.measured_blend import band_profile, better_exit, overlap_penalty
from test_cue_planner import fixture


def window(name, rows, highs):
    return {'id':name,'anchorBeat':0,'entryBeat':32.0,'entrySeconds':16.0,'introEndSeconds':24.0,'exitBeat':160.0,
            'exitSeconds':80.0,'replayVerified':True,'maxBlendBeats':16,
            'bassBars':{'entry':rows,'exit':rows},'highBars':{'entry':highs,'exit':highs}}


class MeasuredBlendTests(unittest.TestCase):
    def setUp(self):
        self.body = [(-16,-20,0)] * 4
        self.outgoing = window('out', self.body, [-25] * 4)

    def test_high_and_mid_timing_change_with_what_is_in_the_two_windows(self):
        bright = window('bright', [(-13,-21,0)] * 4, [-19] * 4)
        gentle = window('gentle', self.body, [-29] * 4)
        bright_mix = band_profile(self.outgoing, bright, 16)
        gentle_mix = band_profile(self.outgoing, gentle, 16)
        self.assertLess(bright_mix['high']['entryLevel'],gentle_mix['high']['entryLevel'])
        self.assertGreater(bright_mix['high']['inBeat'],gentle_mix['high']['inBeat'])
        self.assertLess(bright_mix['channel']['entryLevel'],gentle_mix['channel']['entryLevel'])
        self.assertEqual(gentle_mix['binding'],{'outCueId':'out','inCueId':'gentle','outBeat':160.0,'inBeat':32.0})

        clearing = window('clearing',[(-12,-20,0)]*2+[(-21,-22,0)]*2,[-27]*4)
        clear_mix = band_profile(clearing, gentle, 16)
        self.assertLess(clear_mix['mid']['outBeat'],gentle_mix['mid']['outBeat'])
        self.assertGreaterEqual(clear_mix['mid']['inBeat'],clear_mix['mid']['outBeat']+clear_mix['mid']['outRampBeats'])
        self.assertGreater(clear_mix['high']['outBeat'],clear_mix['mid']['outBeat'])

    def test_weak_beat_aligned_intro_costs_more_than_a_supported_entrance(self):
        thin = window('thin',[(-17,-43,0)] * 4,[-26] * 4)
        strong = window('strong',self.body,[-26] * 4)
        self.assertGreater(overlap_penalty(self.outgoing,thin,16),overlap_penalty(self.outgoing,strong,16)+10)
        self.assertIsNone(band_profile(self.outgoing,thin,16))
        self.assertIsNotNone(band_profile(self.outgoing,strong,16))
        self.assertIsNone(band_profile(self.outgoing,strong,8))
        self.assertIsNone(band_profile(self.outgoing,{**strong,'replayVerified':False},16))
        self.assertIsNone(band_profile(self.outgoing,{**strong,'highBars':{}},16))

    def test_sustained_bass_uses_a_supported_bar_without_waiting_for_a_synthetic_rise(self):
        incoming = window('new', self.body, [-25] * 4)
        swap = support_swap_for_cues(self.outgoing,incoming,160,32,16)
        self.assertEqual(swap,{'outBeat':6,'inBeat':8,'rampBeats':2,'basis':'measured-bass-support'})
        self.assertTrue(valid_swap(swap,16))
        self.assertIsNone(support_swap_for_cues(self.outgoing,incoming,161,32,16))
        empty = window('empty', [(-20,-50,0)] * 4, [-25] * 4)
        self.assertIsNone(support_swap_for_cues(self.outgoing,empty,160,32,16))

    def test_alternate_exit_preserves_the_verified_entry_and_removes_a_bass_gap(self):
        runway = [self.body[0],(-36,-45,0),*self.body[2:]]
        original = window('gap',runway,[-25] * 4)
        same_entry = {**self.outgoing,'exitBeat':152.0}
        changed_grid = {**same_entry,'anchorBeat':1,'id':'changed-grid'}
        unverified = {**same_entry,'replayVerified':False}
        incoming = window('in',self.body,[-25] * 4)
        self.assertIsNone(better_exit(original,incoming,(changed_grid,unverified),16))
        donor = {**same_entry,'entryBeat':24.0,'entrySeconds':12.0}
        self.assertEqual(better_exit(original,incoming,(changed_grid,donor),16),donor)

    def test_rolling_plan_can_combine_independently_measured_entry_and_exit(self):
        _, report, review = fixture(count=2)
        tracks = report['tracks']
        rows = [{'seconds':i/2,'duration':.5,'rmsDb':-14,'lowDb':-20,'highDb':-24,'crestDb':8}
                for i in range(800)]
        out = tracks[0]['cueCandidates'][0]
        dip = out['exitSeconds'] + 4 * 60 / 155
        for row in rows:
            if dip-.4 <= row['seconds'] < dip+2:
                row['lowDb'] = -58

        def measured(track, shift=0):
            track['variableTempo'] = False
            old = track['cueCandidates'][0]
            native = {key:old[key]+shift*(60/155 if key.endswith('Seconds') else 1)
                      for key in ('offsetBeats','entryBeat','entrySeconds','introEndSeconds',
                                  'exitBeat','exitSeconds','endBeat','endSeconds')}
            native['anchorBeat'] = old['anchorBeat']
            signal = rows if track is tracks[0] else [{**row,'lowDb':-20} for row in rows]
            return {**cue_planner.candidate(track,signal,native,{'spanBeats':64,'blendBeats':32,'medianRmsDb':-14}),
                    'replayVerified':True}

        original, donor = measured(tracks[0]), measured(tracks[0],16)
        incoming = measured(tracks[1])
        tracks[0]['cueCandidates'] = [original,donor]
        tracks[1]['cueCandidates'] = [incoming]
        for slot,cue in zip(review['selections'],[original,incoming],strict=True):
            slot['candidateId'] = cue['id']
        review['secondsBetweenEntries'] = 30
        snapshot = {'executionPlan':{'orderIds':['0','1'],'targetBpm':155},'analysis':report,
                    'aiReview':review,'mixStyle':'phrase','secondsPerTrack':30,'rollingQueue':True}
        with patch.object(cue_planner,'measured_rows',return_value=rows):
            result = cue_planner.complete_background_queue(snapshot,tracks,[],'Measured fixture',0)
        fitted = result['executionPlan']['selections'][0]
        self.assertEqual(fitted['entryBeat'],original['entryBeat'])
        self.assertEqual(fitted['exitBeat'],donor['exitBeat'])
        self.assertNotEqual(fitted['id'],donor['id'])
        self.assertEqual(fitted['exitSourceId'],donor['id'])
        self.assertEqual(result['executionPlan']['transitions'][0]['bandProfile']['binding']['outCueId'],fitted['id'])
