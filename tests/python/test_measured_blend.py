import copy
import unittest
from unittest.mock import patch

from hyphy_engine import ai_mix, cue_planner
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

    def test_full_body_hot_cues_offer_one_shorter_bass_matched_probe(self):
        # Measured outgoing and regular incoming rows from the same four-bar case.
        outro = [(-12.57,-21.20,0),(-13.63,-22.29,0),(-13.68,-22.93,0),(-14.83,-24.04,0)]
        hot = [(-7.52,-9.16,0),(-7.93,-9.44,0),(-8.02,-9.63,0),(-7.78,-9.28,0)]
        outgoing = window('out',outro,[-25]*4)
        current = [{**window(str(beat),hot,[-23]*4),'entryBeat':beat,'offsetBeats':beat}
                   for beat in (0,32)]
        evidence = {'duration':210.555646,'points':[{'label':'realEnd','seconds':206.14966}]}
        rows = [{'seconds':i/10,'duration':.1,'rmsDb':-13,'lowDb':-21 if 65.25<=i/10<73 else -9,
                 'highDb':-24,'crestDb':8} for i in range(2105)]

        def probe(alternatives):
            return cue_planner.bass_entry_probe(evidence,rows,0,34.58,125,125,120,256,[outgoing],alternatives)

        self.assertEqual(cue_planner.propose_offsets(evidence,rows,34.58,125,125,120)['offsets'],[0,32])
        offset, policy, gap = probe(current)
        self.assertEqual((offset,policy['spanBeats'],policy['blendBeats']),(64,224,64))
        self.assertAlmostEqual(34.58+offset*60/125,65.30)
        self.assertAlmostEqual(gap,12.29)
        self.assertIsNone(probe([{**current[0],'bassBars':{'entry':outro}}]))

    def test_paused_review_can_choose_only_the_verified_four_bar_improvement(self):
        _, report, review = fixture(count=2,seconds=120)
        outgoing, incoming = report['tracks']
        out, hot = outgoing['cueCandidates'][0], incoming['cueCandidates'][0]
        out['bassBars'] = {'exit':[(-13,-21.2,0),(-14,-22.29,0),(-14,-22.93,0),(-15,-24.04,0)]}
        out['highBars'] = {'exit':[-25]*4}
        hot['bassBars'] = {'entry':[(-8,-9.16,0),(-8,-9.44,0),(-8,-9.63,0),(-8,-9.28,0)]}
        matched = {**copy.deepcopy(hot),'id':'bass-fit','bassMatchFromTrackId':outgoing['id'],
                   'spanBeats':hot['spanBeats']-16,'exitReplayVerified':True,'highBars':{'entry':[-24]*4},
                   'bassBars':{'entry':[(-13,-18.75,0),(-14,-22.30,0),(-14,-21.08,0),(-15,-22.06,0)]}}
        incoming['bassCueAlternative']=matched
        review.update(analysisFingerprint=report['fingerprint'],secondsBetweenEntries=120)
        review['transitions'][0].update(blendBeats=16,reason='Original reason for the first incoming cue.')

        def prefer():
            report['fingerprint']=review['analysisFingerprint']=cue_planner.fingerprint(report['tracks'])
            return cue_planner.prefer_supported_bass_cues(review,report,report['tracks'],120,'phrase')

        prepared,result=prefer()
        self.assertEqual(result['selections'][1]['candidateId'],'bass-fit')
        plan=cue_planner.compile_plan(result,prepared,report['tracks'],120)
        self.assertEqual(plan['selections'][1]['id'],'bass-fit')
        self.assertEqual(plan['transitions'][0]['bandProfile']['binding']['inCueId'],'bass-fit')
        self.assertEqual(plan['transitions'][0]['cueSelectionSource'],'local-measured-bass')
        self.assertEqual(plan['transitions'][0]['modelReason'],'Original reason for the first incoming cue.')
        self.assertIn('measured bass gap',plan['transitions'][0]['reason'])
        self.assertNotIn('Original reason',plan['transitions'][0]['reason'])
        self.assertNotEqual(plan['summary'],review['summary'])
        self.assertNotEqual(prepared['fingerprint'],report['fingerprint'])
        self.assertEqual(result['analysisFingerprint'],prepared['fingerprint'])
        self.assertEqual(review['selections'][1]['candidateId'],hot['id'])
        third = fixture(count=3,seconds=120)[1]['tracks'][2]
        snapshot = {'analysis':prepared,'aiReview':result,'executionPlan':{**plan,'applied':True},
                    'secondsPerTrack':120,'mixStyle':'phrase','rollingQueue':True,'active':True,'index':0}
        extended = cue_planner.complete_background_queue(snapshot,[*prepared['tracks'],third],[third],'Extend the set.',2)
        self.assertEqual([c['id'] for c in extended['executionPlan']['selections'][:2]],[out['id'],'bass-fit'])
        self.assertEqual(extended['executionPlan']['selections'][1]['exitBeat'],hot['exitBeat'])
        for state in (report,prepared):
            self.assertNotIn('bass-fit',str(ai_mix.plan_packet(state,120)))
            self.assertNotIn('bass-fit',str(ai_mix.plan_schema(state)))
        provider_reply={key:result[key] for key in ai_mix.PLAN_SCHEMA['properties']}
        with self.assertRaisesRegex(ValueError,'outside the supplied review choices'):
            ai_mix.validate_plan(provider_reply,prepared,120,hosted=True)
        forged = copy.deepcopy(result)
        forged['transitions'][0]['blendBeats']=32
        with self.assertRaisesRegex(ValueError,'paired bass cue'):
            cue_planner.compile_plan(forged,prepared,report['tracks'],120)

        matched['replayVerified']=False
        self.assertIs(prefer()[1],review)
        matched['replayVerified']=True
        matched['exitReplayVerified']=False
        self.assertIs(prefer()[1],review)
        matched['exitReplayVerified']=True
        matched['bassMatchFromTrackId']='unrelated'
        self.assertIs(prefer()[1],review)
        matched['bassMatchFromTrackId']=outgoing['id']
        review['transitions'][0]['technique']='short-handoff'
        self.assertIs(prefer()[1],review)
        review['transitions'][0]['technique']='restrained-bass-swap'
        review['appliedToPlayback']=True
        self.assertIs(prefer()[1],review)
        review.pop('appliedToPlayback')
        review['transitions'][0]['blendBeats']=32
        self.assertIs(prefer()[1],review)

    def test_matching_bass_does_not_allow_a_broadband_drop_or_change_the_saved_exit(self):
        outgoing = window('out',[(-9,-20,0)]*4,[-22]*4)
        original = {**window('hot',[(-7,-7,0)]*4,[-21]*4),'spanBeats':256,'endSeconds':88,'endBeat':176}
        matched = {**window('matched',[(-12,-22,0)]*4,[-24]*4),'spanBeats':224,'endSeconds':88,'endBeat':176,
                   'bassMatchFromTrackId':'outgoing','exitReplayVerified':True}
        self.assertTrue(cue_planner.bass_choice_valid(outgoing,original,matched,'outgoing'))
        moved = {**matched,'exitBeat':208,'exitSeconds':104,'endBeat':224,'endSeconds':112}
        self.assertFalse(cue_planner.bass_choice_valid(outgoing,original,moved,'outgoing'))
        quiet = {**matched,'bassBars':{'entry':[(-21,-22,0)]*4}}
        self.assertIsNotNone(support_swap_for_cues(outgoing,quiet,160,32,16))
        self.assertIsNone(band_profile(outgoing,quiet,16))
        self.assertFalse(cue_planner.bass_choice_valid(outgoing,original,quiet,'outgoing'))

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
