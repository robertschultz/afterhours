"""Synthetic tempo routing/native command checks. No real music or model use."""
import copy,threading,unittest
from unittest.mock import Mock,patch
from hyphy_engine.tempo_planner import schedule,estimate,TempoRouteError,TempoRamp
from hyphy_engine.vdj_catalog import identity
from hyphy_engine.dj_bridge import BridgeError
from hyphy_engine.vdj_session import Cancelled,DJSession,RollingContinuationHeld,validate_order,TempoFitError
from test_cue_planner import fixture
from hyphy_engine import ai_mix, copilot_commands, cue_planner, tempo_planner

def tracks(bpms):
    return [{'id':str(i),'title':f'Track {i}','bpm':b,'engine':{'selection_id':identity(str(i))}} for i,b in enumerate(bpms)]

class Routes(unittest.TestCase):
    def test_ramp_clock_integrates_entry_ramp_and_settled_tempo(self):
        from hyphy_engine.tempo_planner import ramp_seconds

        row = {'fromBpm':120,'toBpm':124,'startOffsetBeats':20,'durationBeats':128}
        self.assertEqual(ramp_seconds(row,10),5)
        self.assertGreater(ramp_seconds(row,160),160*60/124)
        self.assertLess(ramp_seconds(row,160),80)
        self.assertGreater(ramp_seconds(row,160,start_delay=2),ramp_seconds(row,160))
        self.assertAlmostEqual(ramp_seconds(row,164)-ramp_seconds(row,160),4*60/124)
        decelerating = {**row,'fromBpm':124,'toBpm':120}
        self.assertLess(ramp_seconds(decelerating,160,start_delay=2),ramp_seconds(decelerating,160))
        self.assertEqual(ramp_seconds({**row,'durationBeats':0,'toBpm':120},160),80)

    def test_native_float_bpm_does_not_add_a_bar_at_the_ramp_boundary(self):
        pool=tracks([118.76122283935547,121.94110107421875,127.99922943115234])
        route=estimate(pool,30)
        self.assertEqual(route[0]['durationBeats'],52)
        self.assertEqual(route[1]['durationBeats'],20)
        for row in route:
            self.assertLessEqual(abs(row['toBpm']-row['fromBpm']),row['durationBeats']*1/32+1e-6)
            self.assertLessEqual(row['startOffsetBeats']+row['durationBeats'],56)

    def test_timed_measured_opening_holds_shared_pitch_and_fits_replayed_exit(self):
        samples, report, _ = fixture()
        pool = report['tracks']
        opener_bpm = 117.99850463867188
        for track, bpm in zip(pool, (opener_bpm, 120, 120, 120)):
            track['bpm'] = bpm
        pool[0]['title'] = 'LEMONADE'
        pool[1]['title'] = 'joy.'
        report['targetBpm'] = opener_bpm
        cues = []
        for entry in (32, 16):
            seconds = 60 / opener_bpm
            native = {'entryBeat': entry, 'entrySeconds': entry * seconds,
                      'introEndSeconds': (entry + 32) * seconds,
                      'exitBeat': entry + 64, 'exitSeconds': (entry + 64) * seconds,
                      'endBeat': entry + 96, 'endSeconds': (entry + 96) * seconds}
            cue = cue_planner.candidate(pool[0], samples, native,
                {'spanBeats': 64, 'blendBeats': 32, 'medianRmsDb': -14})
            cues.append({**cue, 'replayVerified': True})
        pool[0]['cueCandidates'] = cues
        snapshot = {'analysis': report, 'executionPlan': {'orderIds': [], 'targetBpm': opener_bpm},
                    'aiReview': {'decision': 'propose', 'secondsBetweenEntries': 30,
                                 'selections': [{'trackId': '0', 'candidateId': cues[0]['id']}], 'transitions': []},
                    'secondsPerTrack': 30, 'mixStyle': 'phrase', 'rollingQueue': True}

        def compile_opening(state):
            return cue_planner.complete_background_queue(state, pool, [], 'Opening buffer', 0)

        ordinary = compile_opening(snapshot)['executionPlan']
        self.assertEqual(ordinary['tempoSchedule'][0]['durationBeats'], 52)
        self.assertAlmostEqual(ordinary['tempoSchedule'][0]['toBpm'], 119.623505, places=6)
        prepared = compile_opening({**snapshot, 'entryCadence': [30, 60]})
        plan = prepared['executionPlan']
        self.assertEqual([row['durationBeats'] for row in plan['tempoSchedule']], [0, 0, 0, 0])
        self.assertEqual(plan, cue_planner.compile_plan(prepared['aiReview'], prepared['analysis'], pool, 30))
        self.assertEqual(plan['targetBpm'], 120)
        current = {'id': '0', 'bpm': plan['targetBpm'], 'beatPosition': 36}
        state = {**prepared, 'executionPlan': {**plan, 'applied': True}, 'index': 0}
        window = copilot_commands.retime(state, current, plan['transitions'][0]['fadeBeats'], entry_interval=30)
        self.assertEqual(window['mixAtBeat'], 92)
        self.assertAlmostEqual(window['plannedEntryInterval'], 30, places=3)

    def test_timed_hold_preserves_intent_pitch_limits_and_frozen_rows(self):
        cues = [{'entryBeat': 32, 'exitBeat': 96}] * 3
        blends = [{'fadeBeats': 8}] * 2
        for tempos, limit, targets in [
                ([118, 120, 120], 8, [{'trackId': '1', 'bpm': 120}]),
                ([118, 120, 126], 8, None),
                ([118, 120, 120], 1, None)]:
            with self.subTest(tempos=tempos, limit=limit, targets=targets):
                pool = tracks(tempos)
                options = {'limit': limit, 'targets': targets}
                existing = schedule(pool, cues, blends, **options)
                self.assertGreater(existing[0]['durationBeats'], 0)
                self.assertEqual(schedule(pool, cues, blends, shared_tempo_seconds=30, **options), existing)
        pool = tracks([118, 120, 120])
        existing = schedule(pool, cues, blends)
        frozen = existing[:1]
        route = schedule(pool, cues, blends, frozen=frozen, shared_tempo_seconds=30)
        self.assertEqual(route[:1], frozen)
        self.assertEqual(route[1]['fromBpm'], frozen[0]['toBpm'])
        self.assertEqual(route, existing)

    def test_timed_opening_retains_append_after_two_or_three_protected_records(self):
        for count in (2, 3):
            with self.subTest(count=count):
                pool = tracks([117.99850463867188] + [120] * (count - 1) + [130])
                cues = [{'entryBeat': 32, 'exitBeat': 96}] * count
                blends = [{'fadeBeats': 16}] * (count - 1)
                legacy = schedule(pool[:count], cues, blends)
                opening = schedule(pool[:count], cues, blends, shared_tempo_seconds=30)
                launch = opening[0]['fromBpm']
                self.assertEqual(launch, legacy[-1]['toBpm'])
                self.assertTrue(all(row['fromBpm'] == row['toBpm'] == launch for row in opening))
                ids = [track['id'] for track in pool]
                self.assertEqual(validate_order(ids, pool, frozen=opening, opening=launch), pool)

    def test_timed_opening_retains_interior_departure_for_partial_queue_replacement(self):
        pool = tracks([120, 118, 118, 120])
        cues = [{'entryBeat': 32, 'exitBeat': 96}] * 4
        blends = [{'fadeBeats': 8}] * 3
        legacy = schedule(pool, cues, blends)
        route = schedule(pool, cues, blends, shared_tempo_seconds=30)
        self.assertEqual(route, legacy)
        self.assertEqual([row['toBpm'] for row in route[:2]], [118.375, 118])
        replacement = pool[:2] + tracks([120, 118, 110])[2:]
        self.assertEqual(validate_order([t['id'] for t in replacement], replacement,
                                        frozen=route[:2], opening=route[0]['fromBpm']), replacement)

    def test_shared_opening_preserves_future_estimated_excerpt_length(self):
        pool = tracks([96.25, 94, 94])
        cues = [{'entryBeat': 32, 'exitBeat': 96}] * 3
        blends = [{'fadeBeats': 8}] * 2
        legacy = schedule(pool, cues, blends)
        route = schedule(pool, cues, blends, shared_tempo_seconds=30)
        self.assertEqual(route, legacy)
        self.assertEqual(cue_planner.excerpt_beats(30, route[0]['fromBpm']), 64)
        self.assertEqual(cue_planner.excerpt_beats(30, route[-1]['toBpm']), 32)
        extended = pool + tracks([96.25, 94, 94, 86.5])[3:]
        self.assertEqual(validate_order([t['id'] for t in extended], extended,
                                        frozen=route[:2], opening=route[0]['fromBpm']), extended)

    def test_long_route_can_progress_from_120_to_150_without_overpitch(self):
        pool=tracks([120,124,128,132,136,140,144,148,150])
        route=estimate(pool,300)
        self.assertEqual(route[0]['fromBpm'],120);self.assertEqual(route[-1]['toBpm'],150)
        for i,(r,t) in enumerate(zip(route,pool)):
            self.assertLessEqual(abs(r['toBpm']-r['fromBpm']),4)
            self.assertLessEqual(abs(r['toBpm']/t['bpm']-1),.08)
            if i:self.assertEqual(r['fromBpm'],route[i-1]['toBpm'])
        self.assertEqual(validate_order([t['id'] for t in pool],pool,8,300),pool)
    def test_direct_120_to_150_and_impossible_short_request_are_held(self):
        with self.assertRaises(TempoRouteError):estimate(tracks([120,150]),300)
        with self.assertRaises(TempoFitError):validate_order(['0','1'],tracks([120,150]))
        with self.assertRaises(TempoRouteError):estimate(tracks([125,128]),30,targets=[{'trackId':'0','bpm':128}])
    def test_quick_preview_cannot_accept_a_route_it_will_not_execute(self):
        pool=tracks([120,124,128,132,136,140,144,148,150])
        with self.assertRaises(TempoFitError):validate_order([t['id'] for t in pool],pool,8,300,fixed=True)
        with self.assertRaises(ValueError):validate_order(['0','1'],pool[:2],tempo_targets=[{'trackId':'0','bpm':121}],fixed=True)
    def test_actual_protected_timing_is_not_replaced_by_generic_selection_overlap(self):
        pool=tracks([125,126.5,128]);cues=[{'entryBeat':0,'exitBeat':64}]*3
        actual=schedule(pool,cues,[{'fadeBeats':8}]*2)
        self.assertEqual(actual[1]['durationBeats'],44)
        generic=estimate(pool,30,frozen=actual)
        self.assertEqual(generic,actual)
    def test_rolling_estimate_retains_original_excerpt_and_matches_the_full_route(self):
        pool = tracks([96.25,94,94,93.5,95,96])
        frozen = estimate(pool,30)[:5]
        targets = [{'trackId':pool[0]['id'], 'bpm':frozen[0]['toBpm']}]
        full = estimate(pool,30,targets=targets,frozen=frozen)
        self.assertNotEqual(cue_planner.excerpt_beats(30,pool[0]['bpm']),
                            cue_planner.excerpt_beats(30,frozen[2]['fromBpm']))
        routes = []

        def capture(*args, **kwargs):
            result = schedule(*args, **kwargs)
            routes.append(result)
            return result

        with patch.object(tempo_planner,'schedule',side_effect=capture):
            tempo_planner.check_extension(pool,30,8,targets,None,frozen,heard=3)
        self.assertEqual(routes,[full[2:]])
        changed = [{**row, 'trackId':'replaced'} if i==1 else row for i,row in enumerate(frozen)]
        with self.assertRaisesRegex(ValueError,'tempo route changed'):
            tempo_planner.check_extension(pool,30,8,targets,None,changed,heard=3)

    def test_ramps_exclude_previous_blend_and_leave_settling_space(self):
        pool=tracks([125,127,129]);cues=[{'entryBeat':80,'exitBeat':208}]*3
        trans=[{'fadeBeats':64}]*2;route=schedule(pool,cues,trans)
        for i,r in enumerate(route):
            self.assertGreaterEqual(r['startOffsetBeats'],(64 if i else 0)+4)
            self.assertLessEqual(r['startOffsetBeats']+r['durationBeats'],120)
            self.assertLessEqual(abs(r['toBpm']-r['fromBpm']),r['durationBeats']/32+1e-6)
    def test_protected_targets_and_invalid_numbers_cannot_be_overridden(self):
        pool=tracks([125,126,127]);route=estimate(pool,60)
        again=estimate(pool,60,frozen=route[:2]);self.assertEqual(again[:2],route[:2])
        with self.assertRaises(ValueError):estimate(pool,60,frozen=route[:2],targets=[{'trackId':'0','bpm':124}])
        for n in (float('nan'),float('inf'),True,1000):
            with self.subTest(n=n),self.assertRaises(ValueError):estimate(pool,60,targets=[{'trackId':'1','bpm':n}])
    def test_legacy_approved_plans_keep_fixed_tempo(self):
        _,report,response=fixture();report.pop('tempoVersion')
        review=ai_mix.validate_plan(response,report,30);plan=cue_planner.compile_plan(review,report,report['tracks'],30)
        self.assertNotIn('tempoSchedule',plan)
    def test_restart_preserves_a_measured_route_that_needs_a_shorter_actual_overlap(self):
        _,report,answer=fixture()
        ids={t['id']:'virtualdj:'+identity(t['id']) for t in report['tracks']}
        for i,t in enumerate(report['tracks']):
            t.update(id=ids[t['id']],bpm=155+i,engine={'selection_id':ids[str(i)].removeprefix('virtualdj:'),'folder_id':identity('folder')})
        for r in answer['selections']:r['trackId']=ids[r['trackId']]
        for r in answer['transitions']:r.update(fromId=ids[r['fromId']],toId=ids[r['toId']],blendBeats=8)
        targets=[{'trackId':ids['0'],'bpm':156},{'trackId':ids['1'],'bpm':157.25}]
        report.update(fingerprint=cue_planner.fingerprint(report['tracks']),tempoTargets=targets)
        review=ai_mix.validate_plan(answer,report,30)
        with self.assertRaises(TempoFitError):validate_order(list(ids.values()),report['tracks'],tempo_targets=targets)
        plan=cue_planner.compile_plan(review,report,report['tracks'],30)
        saved={'candidates':report['tracks'],'order':report['tracks'],'secondsPerTrack':30,
               'mixStyle':'phrase','analysis':report,'aiReview':review,'executionPlan':plan,'tempoTargets':targets}
        session=DJSession(threading.Lock())
        with patch('hyphy_engine.cue_planner.verify_receipts'),patch.object(session,'factory') as native:
            restored=session.restore(saved)
        native.assert_not_called();self.assertFalse(restored['active']);self.assertIsNone(restored['executionPlan'])
        self.assertEqual(restored['tempoTargets'],targets)
    def test_background_plan_preserves_protected_cues_and_discloses_local_policy(self):
        _,report,response=fixture();review=ai_mix.validate_plan(response,report,30)
        plan=cue_planner.compile_plan(review,report,report['tracks'],30);plan['applied']=True
        s={'executionPlan':plan,'analysis':report,'aiReview':review,'secondsPerTrack':30,'mixStyle':'phrase','maxTempoShift':8}
        result=cue_planner.complete_background_queue(s,report['tracks'],[], 'continue',2)
        self.assertEqual(result['executionPlan']['selections'][:2],plan['selections'][:2])
        self.assertEqual(result['executionPlan']['tempoSchedule'][:2],plan['tempoSchedule'][:2])
        self.assertIn('local measured',result['aiReview']['source'])
        self.assertTrue(all(t['fadeBeats']<=16 for t in result['executionPlan']['transitions'][1:]))

class NativeRamp(unittest.TestCase):
    def setup_ramp(self):
        self.sent=[];self.readings={'pitch_lock':False,'deck 1 get_bpm absolute':125,
            'deck 1 pitch_range':.08,'deck 1 pitch':.5,'deck 1 get_filepath':'0'}
        self.client=Mock();self.client.send.side_effect=self.sent.append
        self.ramp=TempoRamp(lambda c,s,k=None:self.readings[s],lambda c,s:self.sent.append(s))
        self.row={'fromBpm':125,'toBpm':126,'startOffsetBeats':4,'durationBeats':32,
                  'settleBeats':8,'maxPitchPercent':8,'reason':'Gradual lift'}
        self.ramp.arm(tracks([125])[0],1,self.row,0)
    def tick(self,beat,bpm,*,handoff_beat=None):
        return self.ramp.tick(self.client,{'id':'0','playing':True,'beatPosition':beat,'bpm':bpm},
                              {'playing':False},handoff_beat=handoff_beat)
    def test_one_native_ramp_and_verified_endpoint(self):
        self.setup_ramp();self.tick(1,125);self.assertEqual(self.sent,[])
        self.tick(4,125);self.tick(20,125.5);self.tick(36,126)
        self.assertTrue(self.ramp.done);self.assertEqual(len(self.sent),2)
        self.assertIn('32bt & deck 1 pitch',self.sent[0]);self.assertIn('0.550000000',self.sent[0])
        self.assertTrue(self.sent[0].startswith('deck 1 repeat_start_fade'))
        self.assertTrue(self.sent[1].startswith('deck 1 repeat_stop'))
        self.tick(38,126);self.assertEqual(len(self.sent),2)
    def test_near_endpoint_does_not_stop_native_ramp_early(self):
        self.setup_ramp();self.tick(4,125);self.tick(36,125.88)
        self.assertFalse(self.ramp.done);self.assertEqual(len(self.sent),1)
        self.tick(37.5,126)
        self.assertTrue(self.ramp.done);self.assertEqual(len(self.sent),2)
    def test_small_native_pitch_quantization_is_only_accepted_after_settling(self):
        self.setup_ramp()
        self.tick(4,125)
        self.tick(36,125.94)
        self.assertFalse(self.ramp.done)
        self.tick(38.1,125.94)
        self.assertTrue(self.ramp.done)
        self.setup_ramp()
        self.tick(4,125)
        with self.assertRaisesRegex(BridgeError, 'endpoint'):
            self.tick(38.1,125.85)

    def test_missed_window_bad_range_and_linked_pitch_send_no_ramp(self):
        for field,value in [('pitch_lock',True),('deck 1 get_filepath','swapped'),('deck 1 pitch_range',.001)]:
            self.setup_ramp();self.readings[field]=value
            with self.subTest(field=field),self.assertRaises((BridgeError,ValueError)):self.tick(4,125)
            self.assertFalse(self.sent)
        self.setup_ramp()
        with self.assertRaises(BridgeError):self.tick(7,125)
        self.assertFalse(self.sent)

    def test_timed_ramp_can_start_on_the_next_bar_after_preload(self):
        self.setup_ramp()
        self.ramp.arm(tracks([125])[0],1,{**self.row,'startOffsetBeats':12},64)
        self.assertEqual(self.tick(79.5,125,handoff_beat=128)['status'],'waiting')
        self.assertFalse(self.sent)
        self.tick(80.2,125,handoff_beat=128)
        self.assertIn('32bt & deck 1 pitch',self.sent[0])
        self.tick(112.5,126,handoff_beat=128)
        self.assertTrue(self.ramp.done)

    def test_timed_ramp_stays_held_if_full_length_cannot_fit(self):
        self.setup_ramp()
        with self.assertRaisesRegex(BridgeError,'No compressed ramp'):
            self.tick(7.5,125,handoff_beat=48)
        self.assertFalse(self.sent)

    def preload_session(self, beat):
        self.setup_ramp()
        session=DJSession(threading.Lock(),client_factory=Mock(side_effect=AssertionError('No physical deck')))
        self.addCleanup(session.crate.close)
        order=tracks([125,126])
        row={**self.row,'trackId':'0','startOffsetBeats':12}
        self.ramp.arm(order[0],1,row,64)
        self.ramp.send=session.send
        session.tempo_ramp=self.ramp
        cue={'id':'measured','trackId':'0','entryBeat':64,'entrySeconds':30.72,'exitBeat':124.,
             'exitSeconds':59.52,'endBeat':156.,'endSeconds':74.88,'replayVerified':True,'maxBlendBeats':32}
        session.update(active=True,phase='playing',index=0,startedAt=15.,order=order,entryCadence=[30,60],
            executionPlan={'id':'applied-plan','applied':True,'selections':[cue],'tempoSchedule':[row],
                           'transitions':[{'fadeBeats':8}]},
            analysis={'tracks':[{'id':'0','cueCandidates':[cue]}]})
        current={'id':'0','playing':True,'beatPosition':beat,'bpm':125}
        following={'playing':False}
        session.telemetry=Mock(return_value={'decks':[current,following],'crossfader':0.})
        def native_read(client,field,deck=None):
            return {'deck_count':2,'crossfader':0.,'selection_id':order[0]['engine']['selection_id'],
                    'playing':current['playing'] if deck==1 else following['playing'],
                    'beat_position':current['beatPosition']}[field]
        session.read=Mock(side_effect=native_read)
        return session,current,following

    def test_timed_preload_service_starts_full_ramp_on_a_late_but_verified_bar(self):
        session,current,_=self.preload_session(71.)
        with session.timed_preload_ramp(self.client,0):
            self.assertFalse(self.sent)
            current['beatPosition']=80.2
            session.wait_observed(self.client,0)
            self.assertEqual(len(self.sent),1)
            self.assertIn('32bt & deck 1 pitch',self.sent[0])
            current.update(beatPosition=112.4,bpm=126)
            session.wait_observed(self.client,0)
            self.assertTrue(self.ramp.done)
            self.assertTrue(self.sent[1].startswith('deck 1 repeat_stop'))
        self.assertIsNone(session._preparation_authority.timed_preload_loop_seconds)

    def test_timed_preload_prioritizes_a_ramp_that_can_start_before_next_load(self):
        session,_,_=self.preload_session(76.2)
        with session.timed_preload_ramp(self.client,0):
            self.assertTrue(self.ramp.running)
            self.assertEqual(len(self.sent),1)

    def test_timed_observer_keeps_pre_read_authority_and_skips_the_copy_for_a_running_ramp(self):
        session,current,_=self.preload_session(76.2)
        reading=session.telemetry.return_value

        def replace_plan(*args,**kwargs):
            session.update(executionPlan={**session.state['executionPlan'],'id':'changed-during-read'})
            return reading

        session.telemetry.side_effect=replace_plan
        session._preparation_authority.timed_preload_loop_seconds=0
        with patch.object(session,'snapshot',wraps=session.snapshot) as state_copy:
            self.assertIs(session.service_telemetry(self.client,refresh=True),reading)
            state_copy.assert_called_once_with()
        self.assertFalse(self.ramp.running)
        self.assertFalse(self.sent)

        session.telemetry.side_effect=None
        session.service_telemetry(self.client,refresh=True)
        self.assertTrue(self.ramp.running)
        self.assertEqual(len(self.sent),1)
        current.update(beatPosition=110.,bpm=126)
        with patch.object(session,'snapshot',side_effect=AssertionError('Running ramp does not copy the set')):
            self.assertIs(session.service_telemetry(self.client,refresh=True),reading)
        self.assertTrue(self.ramp.done)
        self.assertEqual(len(self.sent),2)

    def native_zero_slack_session(self):
        session,current,following=self.preload_session(53.)
        first,second=session.state['order']
        first.update(bpm=121.42799377441406);second.update(bpm=126.76056671142578)
        current['bpm']=121.22158813476562
        plan=session.state['executionPlan']
        cue=plan['selections'][0]
        cue.update(entryBeat=47.999939,entrySeconds=23.657,exitBeat=111.999939,exitSeconds=55.11,
                   endBeat=143.999939,endSeconds=70.922)
        row=plan['tempoSchedule'][0]
        row.update(fromBpm=121.25,toBpm=122.625,durationBeats=44)
        self.ramp.arm(first,1,row,cue['entryBeat'])
        self.readings['deck 1 get_bpm absolute']=first['bpm']
        return session,current,following,cue

    def test_timed_native_zero_slack_ramp_keeps_all_44_beats_and_reserves_a_verified_exit(self):
        session,current,_,cue=self.native_zero_slack_session()
        observe=session.read.side_effect
        fresh=[62.15]
        session.read.side_effect=lambda client,field,deck: fresh[0] if field=='beat_position' else observe(client,field,deck)
        with session.timed_preload_ramp(self.client,0):
            current['beatPosition']=60.12
            session.wait_observed(self.client,0)
            self.assertFalse(self.sent)
            self.assertFalse(self.ramp.running)
            self.assertIsNone(self.ramp.reserved_exit)
            current['beatPosition']=64.11;fresh[0]=64.25
            session.wait_observed(self.client,0)
        self.assertTrue(self.ramp.running)
        self.assertEqual(self.ramp.start,64.25)
        self.assertEqual(len(self.sent),1)
        self.assertIn('44bt & deck 1 pitch',self.sent[0])
        original=copilot_commands.retime(session.snapshot(),current,8,entry_interval=30)
        foreground=copilot_commands.retime(session.snapshot(),current,8,entry_interval=30,
                                           minimum_exit_beat=self.ramp.reserved_exit)
        self.assertAlmostEqual(original['mixAtBeat'],111.999939)
        self.assertAlmostEqual(foreground['mixAtBeat'],119.999939)
        self.assertAlmostEqual(foreground['mixAtBeat'],self.ramp.reserved_exit)
        self.assertGreaterEqual(self.ramp.reserved_exit,self.ramp.start+44+8)
        self.assertEqual((foreground['requestedEntryInterval'],foreground['entryBeat']),(30,cue['entryBeat']))

    def test_late_ramp_holds_without_compressing_outside_bounded_verified_timing(self):
        for obstruction in ('late-sample','no-later-bar','only-distant-bar','unverified-bar'):
            with self.subTest(obstruction=obstruction):
                session,current,following,cue=self.native_zero_slack_session()
                if obstruction!='late-sample':
                    cue.update(maxBlendBeats=8,endBeat=119.999939)
                    if obstruction in ('only-distant-bar','unverified-bar'):
                        exit_beat=123.999939 if obstruction=='only-distant-bar' else 119.999939
                        session.state['analysis']['tracks'][0]['cueCandidates'].append({**cue,'id':'second',
                            'exitBeat':exit_beat,'endBeat':exit_beat+8,
                            'replayVerified':obstruction=='only-distant-bar'})
                current['beatPosition']=68.1 if obstruction=='late-sample' else 64.25
                reading={'crossfader':0.,'decks':[current,following]}
                with self.assertRaisesRegex(RollingContinuationHeld,'current track keeps playing'):
                    session.start_timed_ramp(self.client,session.snapshot(),reading,self.ramp,current,following,0)
                self.assertTrue(current['playing'])
                self.assertFalse(self.sent)
                self.assertIsNone(self.ramp.reserved_exit)

    def test_later_exit_never_authorizes_a_ramp_after_operator_or_mixer_change(self):
        for action in ('hold','stop','other-deck','crossfader'):
            with self.subTest(action=action):
                session,current,following,_=self.native_zero_slack_session()
                read_pitch=self.ramp.q
                observe=session.read.side_effect
                moving_fader=[False]
                def interrupt(client,script,kind=None):
                    if script=='deck 1 get_filepath':
                        if action=='hold':session.state['copilot']['held']=True
                        if action=='stop':session.stop()
                        if action=='other-deck':following['playing']=True
                        if action=='crossfader':moving_fader[0]=True
                    return read_pitch(client,script,kind)
                self.ramp.q=interrupt
                session.read.side_effect=lambda client,field,deck: .5 if field=='crossfader' and moving_fader[0] else observe(client,field,deck)
                with session.timed_preload_ramp(self.client,0):
                    current['beatPosition']=64.25
                    if action=='stop':
                        with self.assertRaises(Cancelled):session.wait_observed(self.client,0)
                    else:
                        session.wait_observed(self.client,0)
                self.assertFalse(self.sent)
                self.assertFalse(self.ramp.running)
                self.assertIsNone(self.ramp.reserved_exit)

    def test_timed_preload_never_shortens_or_dispatches_when_last_read_misses_the_window(self):
        session,_,_=self.preload_session(80.2)
        observe=session.read.side_effect
        session.read.side_effect=lambda client,field,deck:84.5 if field=='beat_position' else observe(client,field,deck)
        with self.assertRaisesRegex(BridgeError,'No compressed ramp'):
            with session.timed_preload_ramp(self.client,0):
                self.fail('No next load should be attempted')
        self.assertFalse(self.sent)
        self.assertFalse(self.ramp.running)

    def test_timed_preload_does_not_dispatch_if_next_track_no_longer_has_a_verified_exit(self):
        session,current,_=self.preload_session(71.)
        with session.timed_preload_ramp(self.client,0):
            current['beatPosition']=80.2
            session.state['analysis']['tracks'][0]['cueCandidates'][0]['replayVerified']=False
            with self.assertRaisesRegex(BridgeError,'No verified handoff'):
                session.wait_observed(self.client,0)
        self.assertFalse(self.sent)

    def test_timed_preload_does_not_dispatch_if_hold_or_stop_wins_during_the_native_pitch_read(self):
        for action in ('hold','stop'):
            with self.subTest(action=action):
                session,current,_=self.preload_session(71.)
                read_pitch=self.ramp.q
                def interrupt_at_identity(client,script,kind=None):
                    if script=='deck 1 get_filepath':
                        if action=='hold':
                            session.state['copilot']['held']=True
                        else:
                            session.stop()
                    return read_pitch(client,script,kind)
                self.ramp.q=interrupt_at_identity
                with session.timed_preload_ramp(self.client,0):
                    current['beatPosition']=80.2
                    if action=='stop':
                        with self.assertRaises(Cancelled):
                            session.wait_observed(self.client,0)
                    else:
                        session.wait_observed(self.client,0)
                self.assertFalse(self.sent)
                self.assertFalse(self.ramp.running)

    def test_timed_preload_rechecks_all_physical_decks_after_native_pitch_read(self):
        for foreign in (2,4):
            with self.subTest(foreign=foreign):
                session,current,following=self.preload_session(71.)
                deck_started=False
                read_pitch=self.ramp.q
                native_read=session.read.side_effect
                def start_other_at_identity(client,script,kind=None):
                    nonlocal deck_started
                    value=read_pitch(client,script,kind)
                    if script=='deck 1 get_filepath':
                        deck_started=True
                        if foreign==2:
                            following['playing']=True
                    return value
                def read_native_state(client,field,deck):
                    if field=='deck_count':
                        return foreign
                    if field=='playing' and deck==4:
                        return deck_started
                    return native_read(client,field,deck)
                self.ramp.q=start_other_at_identity
                session.read.side_effect=read_native_state
                with session.timed_preload_ramp(self.client,0):
                    current['beatPosition']=80.2
                    session.wait_observed(self.client,0)
                self.assertTrue(deck_started)
                self.assertFalse(self.sent)
                self.assertFalse(self.ramp.running)

    def test_operator_pitch_change_cancels_instead_of_catching_up(self):
        self.setup_ramp();self.tick(4,125)
        with self.assertRaises(BridgeError):self.tick(20,128)
        self.assertEqual(len(self.sent),2);self.assertTrue(self.sent[-1].startswith('deck 1 repeat_stop'))
    def test_cancellation_survives_session_cancel_flag(self):
        self.setup_ramp();self.tick(4,125);self.ramp.send=Mock(side_effect=AssertionError('session stopped'))
        self.ramp.cancel(self.client);self.assertFalse(self.ramp.running)
        self.assertTrue(self.sent[-1].startswith('deck 1 repeat_stop'))

if __name__=='__main__':unittest.main()
