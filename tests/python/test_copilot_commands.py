"""Operator command integration against measured fixtures, never live audio."""
import copy
import threading
import unittest
from unittest.mock import Mock, patch

from hyphy_engine import ai_mix
from hyphy_engine import copilot_commands as cc
from hyphy_engine import cue_planner
from hyphy_engine.dj_agent import DJAgent
from hyphy_engine.dj_bridge import BridgeError
from hyphy_engine.tempo_planner import TempoRamp
from test_cue_planner import fixture
from hyphy_engine.vdj_session import DJSession, Cancelled


def running():
    _, report, answer = fixture()
    review = ai_mix.validate_plan(answer, report, 30)
    plan = cue_planner.compile_plan(review, report, report['tracks'], 30)
    plan['applied'] = True
    s = DJSession(threading.Lock())
    s.update(phase='playing', active=True, startedAt=10, index=0,
        candidates=copy.deepcopy(report['tracks']), order=copy.deepcopy(report['tracks']),
        analysis=report, aiReview=review, executionPlan=plan, maxTempoShift=8,
        telemetry={'sampledAt':100, 'crossfader':0, 'decks':[
            {'deck':1,'id':'0','playing':True,'bpm':155,'beatPosition':80},
            {'deck':2,'id':'1','playing':False,'bpm':155,'beatPosition':64}]},
        timing=cue_planner.execution_window(plan['selections'][0], 80, 32), fadeBeats=32)
    return s


class CopilotControlTests(unittest.TestCase):
    def setUp(self):
        self.clock = patch('time.time', return_value=100)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.receipts = patch('hyphy_engine.cue_planner.verify_receipts')
        self.receipts.start()
        self.addCleanup(self.receipts.stop)

    def command(self, s, name, identity=None):
        return s.copilot_command(name, identity or name, cc.context(s.snapshot()))

    def test_guarded_resume_keeps_the_explicit_off_owner_at_acceptance(self):
        s = running()
        s.update(active=False, phase='takeover')
        s.state['copilot'].update(mode='off', command={'id': 'first-off', 'action': 'off', 'status': 'confirmed'})
        for deck in s.state['telemetry']['decks']:
            deck.update(loaded=True, playing=False)
        expected = cc.context(s.snapshot())
        held = cc.held_recording(s.snapshot())
        self.assertEqual(held, ['first-off', 1, '0'])
        s.state['copilot']['command']['id'] = 'second-off'
        self.assertEqual(cc.context(s.snapshot()), expected)
        agent = DJAgent(s, evaluator=Mock())
        with patch.object(s, 'start') as start:
            with self.assertRaisesRegex(ValueError, 'held recording changed'):
                agent.copilot_action('resume', 'stale-resume', expected, held_recording=held)
            start.assert_not_called()
            valid = cc.held_recording(s.snapshot())
            result = agent.copilot_action('resume', 'safe-resume', expected, held_recording=valid)
            start.assert_called_once_with(resume=True, adopt_mixer=True, resume_paused=True, held_recording=valid)
            self.assertEqual(result['copilot']['command']['heldRecording'], valid)
            with self.assertRaisesRegex(ValueError, 'different request'):
                agent.copilot_action('resume', 'safe-resume', expected, held_recording=held)

    def test_guarded_resume_rechecks_the_paused_deck_before_worker_writes(self):
        s = running()
        s.update(active=False, phase='takeover')
        s.state['copilot'].update(mode='off', command={'id': 'off', 'action': 'off', 'status': 'confirmed'})
        for deck in s.state['telemetry']['decks']:
            deck.update(loaded=True, playing=False)
        reading = copy.deepcopy(s.state['telemetry'])
        reading['decks'][0]['playing'] = True
        peer = Mock()
        peer.status.return_value = {'automix': False, 'decks': reading['decks']}
        with patch.object(s, '_launch', side_effect=lambda work, phase: work(peer)), \
                patch.object(s, 'telemetry', return_value=reading), \
                patch.object(s, 'send') as send, patch.object(s, 'prepare_deck') as prepare:
            with self.assertRaisesRegex(BridgeError, 'held recording changed before handback'):
                s.copilot_command('resume', 'guarded', cc.context(s.snapshot()), held_recording=['off', 1, '0'])
            send.assert_not_called()
            prepare.assert_not_called()

    def test_only_explicit_controls_bypass_the_language_model(self):
        for text, action in [('please hold.', 'hold'),('go now', 'go'),('something else', 'skip'),
                             ('copilot off', 'off'),('turn copilot on, please', 'on')]:
            self.assertEqual(cc.intent(text), action)
        for text in ['why hold?', 'go deeper', 'skip the warnings', 'Goa trance',
                     'do not go', 'do not hold', 'could you explain hold', None]:
            self.assertIsNone(cc.intent(text))

    def test_spoken_mix_requests_use_the_direct_control_without_extra_confirmation(self):
        phrases=['start mixing into the next track',
                 'you, can you um transition up to the next track',
                 'Just just mix it in. Go for it', 'could you please mix in the next track?']
        for text in phrases:
            self.assertEqual(cc.intent(text),'go',text)
            s=running();provider=Mock();agent=DJAgent(s,evaluator=provider)
            result=agent.message(text,source='voice',message_id='spoken')
            provider.assert_not_called()
            self.assertEqual(result['copilotControl']['action'],'go')
            self.assertEqual(result['copilotControl']['status'],'pending')
        for text in ['do not mix it in','can you explain the next transition?',
                     'mix into the next track later','when will you transition now',
                     'I said mix it in yesterday','mix now or wait?']:
            self.assertIsNone(cc.intent(text),text)

    def test_hold_freezes_countdown_without_sending_audio_commands(self):
        s = running()
        with patch.object(s, 'send') as send, patch.object(s, 'factory') as factory:
            result = self.command(s, 'hold')
        self.assertTrue(result['copilot']['held'])
        self.assertEqual(result['copilot']['heldCountdownBeats'], 48)
        self.assertEqual(result['copilot']['command']['status'], 'confirmed')
        self.assertTrue(result['telemetry']['decks'][0]['playing'])
        send.assert_not_called(); factory.assert_not_called()

    def test_engine_error_is_reported_instead_of_another_start_confirmation(self):
        s=running();s.update(active=False,phase='error',lastError='Incoming cue moved.',message='Catalog refreshed.')
        provider=Mock();agent=DJAgent(s,evaluator=provider)
        result=agent.message('start mixing into the next track',source='voice',message_id='mix')
        self.assertEqual(result['copilotControl']['status'],'blocked')
        self.assertIn('Incoming cue moved.',result['messages'][-1]['text'])
        self.assertNotIn('confirmation',result['messages'][-1]['text']);provider.assert_not_called()
        from hyphy_engine.dj_agent import music_context,playback_policy
        self.assertEqual(music_context(s.snapshot())['executionError'],'Incoming cue moved.')
        self.assertIn('no confirmation is missing',playback_policy(s.snapshot(),None))

    def test_stale_context_or_start_identity_never_accepts_a_control(self):
        for field, value in [('sessionId','old'),('startedAt',9),('planId','old'),('index',1),('trackIds',['0','2'])]:
            s = running(); expected = cc.context(s.snapshot()); expected[field] = value
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'set changed'):
                s.copilot_command('hold','one',expected)
            self.assertIsNone(s.snapshot()['copilot']['command'])

    def test_stale_incomplete_or_manual_decks_fail_before_a_command(self):
        mutations = [lambda t:t.update(sampledAt=96), lambda t:t.update(sampledAt=101),
                     lambda t:t.update(sampledAt=float('nan')), lambda t:t.update(crossfader=.5),
                     lambda t:t['decks'][1].update(playing=True), lambda t:t['decks'][1].update(playing=None),
                     lambda t:t['decks'][0].update(id='changed'), lambda t:t['decks'][1].update(id='changed')]
        for mutate in mutations:
            s=running(); mutate(s.state['telemetry'])
            with self.subTest(mutate=mutate), self.assertRaises(ValueError):self.command(s,'hold')
            self.assertIsNone(s.snapshot()['copilot']['command'])

    def test_retime_preserves_actual_entry_and_uses_only_verified_future_exits(self):
        s=running(); current=copy.deepcopy(s.state['telemetry']['decks'][0]); current['beatPosition']=140
        original=s.state['executionPlan']['selections'][0]
        later=copy.deepcopy(original); later.update(id='later-measured',entryBeat=128,entrySeconds=128*60/155,exitBeat=192,exitSeconds=192*60/155,endBeat=224)
        s.state['analysis']['tracks'][0]['cueCandidates'].append(later)
        window=cc.retime(s.snapshot(),current,32)
        self.assertEqual(window['entryBeat'],64); self.assertEqual(window['mixAtBeat'],192)
        self.assertEqual(window['candidateId'],'later-measured')
        self.assertEqual(window['originalCandidateId'],original['id'])
        later['replayVerified']=False
        with self.assertRaisesRegex(ValueError,'No verified'):cc.retime(s.snapshot(),current,32)

    def test_timed_exit_uses_nearest_verified_option_and_reports_interval(self):
        s = running()
        current = s.state['telemetry']['decks'][0]
        original = s.state['executionPlan']['selections'][0]
        candidates = s.state['analysis']['tracks'][0]['cueCandidates']
        for beat in (140, 220, 280):
            candidates.append({**original, 'id': f'candidate-{beat}', 'exitBeat': beat,
                               'exitSeconds': beat*60/155, 'endBeat': beat+16,
                               'endSeconds': (beat+16)*60/155, 'replayVerified': beat != 280})
        first = cc.retime(s.snapshot(), current, 16, entry_interval=30)
        second = cc.retime(s.snapshot(), current, 16, entry_interval=60)
        self.assertEqual(first['mixAtBeat'], 140)
        self.assertEqual(second['mixAtBeat'], 220)
        self.assertEqual(second['requestedEntryInterval'], 60)
        self.assertAlmostEqual(second['plannedEntryInterval'], (220-64)*60/155)
        opening = cc.retime(s.snapshot(), current, 16, entry_interval=60,
                           actual_entry={'entryBeat':0, 'entrySeconds':0})
        self.assertEqual(opening['entryBeat'], 0)
        self.assertEqual(opening['mixAtBeat'], 144)

    def test_retime_avoids_generic_donation_from_a_paired_bass_cue(self):
        s=running()
        current=copy.deepcopy(s.state['telemetry']['decks'][0])
        current['beatPosition']=140
        plan=s.state['executionPlan']
        paired={**plan['selections'][0],'id':'paired-cue','bassMatchFromTrackId':'exact-predecessor',
                'exitBeat':192,'exitSeconds':192*60/155,'endBeat':224,'endSeconds':224*60/155}
        s.state['analysis']['tracks'][0]['cueCandidates'].append(paired)
        with self.assertRaisesRegex(ValueError,'No verified'):
            cc.retime(s.snapshot(),current,32)
        plan['selections'][0]=paired
        window=cc.retime(s.snapshot(),current,32)
        self.assertEqual(window['candidateId'],'paired-cue')
        self.assertEqual(window['entryBeat'],paired['entryBeat'])

    def test_alternating_cadence_counts_incoming_loop_time(self):
        session = running()
        original = session.state['executionPlan']['selections'][0]
        current = {**session.state['telemetry']['decks'][0], 'bpm': 120}
        source = session.state['analysis']['tracks'][0]
        source['cueCandidates'] = [
            {**original, 'id': f'exit-{beat}', 'exitBeat': beat, 'exitSeconds': beat / 2,
             'endBeat': beat + 16, 'endSeconds': (beat + 16) / 2}
            for beat in (112, 124, 172, 184)
        ]
        for requested, straight, looped in ((30, 124, 112), (60, 184, 172), (30, 124, 112)):
            with self.subTest(interval=requested):
                normal = cc.retime(session.snapshot(), current, 16, entry_interval=requested)
                window = cc.retime(session.snapshot(), current, 16, entry_interval=requested,
                                   elapsed_loop_seconds=6)
                self.assertEqual(normal['mixAtBeat'], straight)
                self.assertEqual(window['mixAtBeat'], looped)
                self.assertEqual(window['entryBeat'], original['entryBeat'])
                self.assertEqual(window['endBeat'], looped + 16)
                self.assertEqual(window['requestedEntryInterval'], requested)
                self.assertEqual(window['plannedEntryInterval'], requested)
                self.assertEqual(window['elapsedLoopSeconds'], 6)

    def test_loop_cadence_waits_for_a_verified_exit_if_early_exit_is_unsafe(self):
        session = running()
        original = session.state['executionPlan']['selections'][0]
        current = {**session.state['telemetry']['decks'][0], 'bpm': 120, 'beatPosition': 105}
        source = session.state['analysis']['tracks'][0]
        source['cueCandidates'] = [
            {**original, 'id': f'exit-{beat}', 'exitBeat': beat, 'exitSeconds': beat / 2,
             'endBeat': beat + 16, 'endSeconds': (beat + 16) / 2, 'replayVerified': verified}
            for beat, verified in ((112, True), (116, False), (120, True))
        ]
        window = cc.retime(session.snapshot(), current, 16, entry_interval=30, elapsed_loop_seconds=6)
        self.assertEqual(window['mixAtBeat'], 120)
        self.assertEqual(window['plannedEntryInterval'], 34)
        with self.assertRaisesRegex(ValueError, 'No verified handoff'):
            cc.retime(session.snapshot(), current, 16, entry_interval=30, elapsed_loop_seconds=6, latest_beat=118)

    def test_timed_exit_moves_one_bar_inside_a_verified_outro_after_late_preload(self):
        s = running()
        current = {**s.state['telemetry']['decks'][0], 'beatPosition': 123}
        window = cc.retime(s.snapshot(), current, 16, entry_interval=25)
        self.assertEqual(window['mixAtBeat'], 132)
        self.assertEqual(window['endBeat'], 148)
        self.assertLessEqual(window['endBeat'], s.state['executionPlan']['selections'][0]['endBeat'])

    def test_cadence_evidence_captures_which_guard_moved_the_same_verified_outro(self):
        s = running()
        plan = s.state['executionPlan']
        cue = {**plan['selections'][0], 'exitBeat':63.99, 'endBeat':95.99,
               'exitSeconds':30.7152, 'endSeconds':46.0752, 'maxBlendBeats':32}
        s.state['analysis']['tracks'][0]['cueCandidates'] = [cue]
        plan['tempoSchedule'] = [{'startOffsetBeats':12,'durationBeats':0,'settleBeats':8}]
        actual_entry = {'entryBeat':0, 'entrySeconds':0}
        current = {**s.state['telemetry']['decks'][0], 'bpm':125, 'beatPosition':54}
        options = {'entry_interval':30, 'actual_entry':actual_entry, 'latest_beat':70, 'cadence_stage':'prepared-pair'}

        on_time = cc.retime(s.snapshot(), current, 16, **options)
        self.assertAlmostEqual(on_time['mixAtBeat'], 63.99)
        late = cc.retime(s.snapshot(), {**current,'beatPosition':57}, 16, **options)
        self.assertAlmostEqual(late['mixAtBeat'], 67.99)
        self.assertEqual(late['candidateId'], on_time['candidateId'])
        self.assertEqual(late['cadenceSelection'], {
            'stage':'prepared-pair', 'playheadBeat':57, 'targetBeat':62.5, 'leadMinimumBeat':65,
            'earliestExitBeat':65, 'earliestExitGuard':'playhead-lead',
            'selectedExitBeat':late['mixAtBeat'], 'tempoMinimumBeat':20, 'latestExitBeat':70,
        })
        reserved = cc.retime(s.snapshot(), current, 16, minimum_exit_beat=66, **options)
        self.assertEqual(reserved['cadenceSelection']['earliestExitGuard'], 'explicit-minimum')
        self.assertEqual(reserved['cadenceSelection']['explicitMinimumBeat'], 66)
        self.assertEqual(reserved['mixAtBeat'], late['mixAtBeat'])

        plan['tempoSchedule'][0]['startOffsetBeats'] = 58
        ramp = cc.retime(s.snapshot(), current, 16, **options)
        self.assertEqual(ramp['cadenceSelection']['earliestExitGuard'], 'tempo-settle')
        self.assertEqual(ramp['cadenceSelection']['earliestExitBeat'], 66)
        self.assertEqual(ramp['mixAtBeat'], late['mixAtBeat'])
        ordinary = cc.retime(s.snapshot(), current, 16, actual_entry=actual_entry, allow_bar_shift=True)
        self.assertNotIn('cadenceSelection', ordinary)

    def test_rolling_continuation_recovers_the_full_measured_fade_after_late_load(self):
        session = running()
        original = session.state['executionPlan']['selections'][0]
        actual = {'entryBeat': 0, 'entrySeconds': 31.288, 'mixAtBeat': 128}
        later = {**original, 'id': 'last-outro', 'exitBeat': 256.000031, 'exitSeconds': 149.441,
                 'endBeat': 288, 'endSeconds': 164.21, 'maxBlendBeats': 32}
        session.state['analysis']['tracks'][0]['cueCandidates'] = [later]
        snapshot = session.snapshot()
        current = {**session.state['telemetry']['decks'][0], 'bpm': 122, 'beatPosition': 259.7}
        with self.assertRaises(cc.NoVerifiedHandoff):
            cc.retime(snapshot, current, 16)
        for cadence in (None, 60):
            with self.subTest(cadence=cadence):
                window = cc.retime(snapshot, current, 16, entry_interval=cadence, actual_entry=actual, continuation=True)
                self.assertAlmostEqual(window['mixAtBeat'], 268.000031)
                self.assertEqual(window['fadeBeats'], 16)
                self.assertLessEqual(window['endBeat'], later['endBeat'])
                self.assertEqual((window['entryBeat'], window['entrySeconds']), (0, 31.288))
        with self.assertRaises(cc.NoVerifiedHandoff):
            cc.retime(snapshot, {**current, 'beatPosition': 265}, 16, continuation=True)
        self.assertGreater(cc.continuation_runway(snapshot['analysis'], current), 0)
        self.assertEqual(cc.continuation_runway(snapshot['analysis'], {**current, 'beatPosition': 273}), 0)

    def test_final_lookup_protects_the_earlier_verified_full_fade_and_cadence(self):
        session = running()
        self.addCleanup(session.crate.close)
        cue = session.state['executionPlan']['selections'][0]
        outro = {**cue,'exitBeat':136,'exitSeconds':68,'endBeat':152,'endSeconds':76,'maxBlendBeats':16}
        session.state['analysis']['tracks'][0]['cueCandidates'] = [outro]
        current = {**session.state['telemetry']['decks'][0],'bpm':120}
        self.assertEqual(cc.continuation_lookup_margin(session.state,current,cue,60,0),28)
        self.assertEqual(cc.continuation_lookup_margin(session.state,current,cue,30,8),14)
        self.assertEqual(cc.continuation_lookup_margin(session.state,{**current,'beatPosition':145},cue,60,0),0)
        outro['replayVerified'] = False
        self.assertEqual(cc.continuation_lookup_margin(session.state,current,cue,60,0),0)

    def test_rolling_continuation_keeps_the_original_ordinary_exit_when_still_reachable(self):
        session = running()
        original = session.state['executionPlan']['selections'][0]
        early = {**original, 'id': 'early', 'exitBeat': 90, 'endBeat': 120}
        session.state['analysis']['tracks'][0]['cueCandidates'].append(early)
        current = {**session.state['telemetry']['decks'][0], 'beatPosition': 80}
        actual = {**original, 'mixAtBeat': original['exitBeat']}
        window = cc.retime(session.snapshot(), current, 16, actual_entry=actual, continuation=True)
        self.assertEqual(window['mixAtBeat'], original['exitBeat'])

    def test_delayed_mixer_check_can_only_retry_within_the_bounded_verified_outro(self):
        s = running()
        current = {**s.state['telemetry']['decks'][0], 'beatPosition': 123}
        window = cc.retime(s.snapshot(), current, 16, entry_interval=25, latest_beat=132)
        self.assertEqual((window['mixAtBeat'], window['endBeat']), (132, 148))
        with self.assertRaisesRegex(ValueError, 'No verified handoff'):
            cc.retime(s.snapshot(), current, 16, entry_interval=25, latest_beat=131)

    def test_go_failure_keeps_hold_and_does_not_seek_or_mix(self):
        s=running(); self.command(s,'hold')
        s.state['telemetry']['decks'][0]['beatPosition']=140
        self.command(s,'go')
        with patch.object(s,'send') as send:
            result=s.service_copilot(None,s.state['telemetry']['decks'][0],2,Mock(),155,s.state['timing'])
        self.assertIsNone(result);self.assertTrue(s.state['copilot']['held'])
        self.assertEqual(s.state['copilot']['command']['status'],'failed');send.assert_not_called()

    def test_next_intents_advance_the_cued_record_instead_of_skipping_it(self):
        for phrase in ('next','please play the next track','skip to the next track','transition now',
                       'transition next','Please transition next!'):
            self.assertEqual(cc.intent(phrase),'go')
        self.assertEqual(cc.intent('skip the next track'),'skip')

    def test_transition_next_only_accepts_an_immediate_instruction(self):
        for phrase in ('transition next?', 'What does transition next mean?',
                       'Please do not transition next', "Don't transition next",
                       'transition next after the chorus'):
            with self.subTest(phrase=phrase):
                self.assertIsNone(cc.intent(phrase))

    def test_quick_go_uses_the_cued_native_grid_and_keeps_the_fade(self):
        s=running()
        s.update(mixStyle='quick',executionPlan=None,analysis=None,
                 timing={'entryBeat':64,'mixAtBeat':128,'endBeat':136,'phraseBeats':4,
                         'fadeBeats':8,'basis':'native-beat-grid','segmentBeats':72})
        self.command(s,'go')
        current=s.state['telemetry']['decks'][0]
        with patch.object(s,'send') as send:
            window=s.service_copilot(None,current,2,Mock(),155,s.state['timing'])['window']
        self.assertEqual((window['mixAtBeat'],window['endBeat']),(84,92))
        self.assertEqual(s.state['copilot']['command']['status'],'confirmed')
        send.assert_not_called()

    def test_go_is_consumed_once_and_clears_hold_after_a_valid_window(self):
        s=running();self.command(s,'hold');expected=cc.context(s.snapshot());self.command(s,'go')
        current=s.state['telemetry']['decks'][0]
        change=s.service_copilot(None,current,2,Mock(),155,s.state['timing'])
        self.assertEqual(change['window']['mixAtBeat'],128);self.assertFalse(s.state['copilot']['held'])
        s.copilot_command('go','go',expected)
        self.assertIsNone(s.service_copilot(None,current,2,Mock(),155,s.state['timing']))
        with self.assertRaisesRegex(ValueError,'different request'):s.copilot_command('skip','go',expected)

    def test_spoken_go_uses_the_preserved_outro_at_the_next_bar_with_a_full_blend(self):
        from hyphy_engine.opening_playback import measured_plan

        s = running()
        self.addCleanup(s.crate.close)
        bpm = 122.88107299804688
        native_entry = {'entryBeat':-.000046,'entrySeconds':31.31727}
        source = s.state['analysis']['tracks'][0]
        source.update(title='One More Time',bpm=bpm,variableTempo=False)
        s.state['order'][0].update(title=source['title'],bpm=bpm)
        s.state['order'][1].update(title='Around the World',bpm=121.289794921875)
        pattern = source['cueCandidates'][0]
        def measured(offset):
            absolute = lambda beats: native_entry['entrySeconds'] + beats*60/bpm
            return {**pattern,'id':f'exit-after-{offset}','offsetBeats':offset,
                    'entryBeat':native_entry['entryBeat']+offset,'entrySeconds':absolute(offset),
                    'introEndSeconds':absolute(offset+32),'exitBeat':native_entry['entryBeat']+offset+64,
                    'exitSeconds':absolute(offset+64),'endBeat':native_entry['entryBeat']+offset+96,
                    'endSeconds':absolute(offset+96)}
        source['cueCandidates'] = [measured(offset) for offset in (0,32,64,128,160,400,432,464)]
        order = s.state['order'][:2]
        active = s.state['telemetry']['decks'][0]
        active.update(beatPosition=63.279,bpm=bpm)
        s.state['telemetry']['decks'][1]['bpm'] = bpm
        prepared = measured_plan(s.snapshot(),order,s.state['analysis']['tracks'][:2],{**active,'beatPosition':61})
        plan = prepared['executionPlan']
        plan['applied'] = True
        default = plan['selections'][0]
        self.assertAlmostEqual(default['exitBeat'],128,places=3)
        fade = plan['transitions'][0]['fadeBeats']
        self.assertEqual(fade,16)
        timing = {**cue_planner.execution_window(default,active['beatPosition'],fade),**native_entry}
        timing['segmentBeats'] = timing['endBeat']-timing['entryBeat']
        s.update(**prepared,order=order,timing=timing,fadeBeats=fade)
        trimmed = copy.deepcopy(s.state)
        old_candidates = trimmed['analysis']['tracks'][0]['cueCandidates']
        trimmed['analysis']['tracks'][0]['cueCandidates'] = [c for c in old_candidates if c['exitBeat']>=127]
        old_go = cc.retime(trimmed,active,fade)
        self.assertAlmostEqual(old_go['mixAtBeat'],128,places=3)
        self.assertEqual(len(s.state['analysis']['tracks'][0]['cueCandidates']),8)

        provider, ready = Mock(), Mock()
        agent = DJAgent(s,evaluator=provider)
        pending = agent.message('Transition next, please.',source='voice',message_id='spoken-go')
        self.assertEqual(pending['copilotControl']['status'],'pending')
        with patch.object(s,'send') as send:
            revised = s.service_copilot(None,active,2,ready,bpm,timing)['window']
        provider.assert_not_called()
        ready.assert_not_called()
        send.assert_not_called()
        self.assertEqual(revised['candidateId'],'exit-after-0')
        self.assertAlmostEqual(revised['mixAtBeat'],72,places=3)
        self.assertAlmostEqual(revised['endBeat'],88,places=3)
        self.assertEqual({key:revised[key] for key in native_entry},native_entry)
        self.assertEqual(revised['fadeBeats'],16)
        result = agent.snapshot()
        receipt = result['copilotControl']
        self.assertEqual(receipt['handoffSchedule']['outcome'],'advanced')
        self.assertAlmostEqual(receipt['handoffSchedule']['estimatedSeconds'],4.258,places=3)
        self.assertIn('scheduled earlier, in about 4 seconds',result['messages'][-1]['text'])
        self.assertEqual(s.state['transitions'],[])  # The receipt schedules a mix, not a Play.

    def test_go_keeps_the_imminent_mix_when_no_earlier_full_exit_is_verified(self):
        s = running()
        self.addCleanup(s.crate.close)
        active = s.state['telemetry']['decks'][0]
        active['beatPosition'] = 124
        timing = s.state['timing']
        source = s.state['analysis']['tracks'][0]
        cue = source['cueCandidates'][0]
        source['variableTempo'] = False
        source['cueCandidates'] += [
            {**cue,'id':'unverified-earlier','exitBeat':120,'endBeat':184,'replayVerified':False},
            {**cue,'id':'verified-later','exitBeat':160,'endBeat':192},
        ]
        self.command(s,'go')
        ready = Mock()
        with patch.object(s,'send') as send:
            self.assertEqual(s.service_copilot(None,active,2,ready,155,timing)['window'],timing)
        ready.assert_not_called()
        send.assert_not_called()
        receipt = s.state['copilot']['command']
        self.assertEqual(receipt['handoffSchedule']['outcome'],'unchanged')
        self.assertEqual(receipt['handoffSchedule']['mixAtBeat'],128)
        self.assertIn('already scheduled',receipt['message'])

    def test_go_needs_fixed_grid_evidence_to_shift_a_bar_and_never_shortens_the_fade(self):
        s = running()
        self.addCleanup(s.crate.close)
        source = s.state['analysis']['tracks'][0]
        cue = source['cueCandidates'][0]
        active = {**s.state['telemetry']['decks'][0],'beatPosition':83}
        short = {**cue,'id':'short','exitBeat':92,'endBeat':100,'maxBlendBeats':8}
        earlier = {**cue,'id':'earlier','exitBeat':84,'endBeat':116,'maxBlendBeats':32}
        source['cueCandidates'] += [short,earlier]
        timing = {**s.state['timing'],'endBeat':144,'fadeBeats':16}
        for variable, reserved, expected in ((True,None,128),(None,None,128),(False,None,92),(False,128,128)):
            with self.subTest(variable=variable,reserved=reserved):
                source['variableTempo'] = variable
                selected = cc.go_handoff(s.snapshot(),active,timing,reserved)
                self.assertEqual(selected['mixAtBeat'],expected)
                self.assertEqual(selected['endBeat']-selected['mixAtBeat'],16)
                self.assertNotEqual(selected['candidateId'],'short')

    def test_go_rechecks_context_after_cue_validation_before_publishing_its_schedule(self):
        s = running()
        self.addCleanup(s.crate.close)
        self.command(s,'go')
        active = s.state['telemetry']['decks'][0]
        timing = copy.deepcopy(s.state['timing'])
        def revise(_):
            s.state['executionPlan']['id'] = 'a new plan'
        with patch.object(s,'verify_analysis_receipts',side_effect=revise),patch.object(s,'send') as send:
            self.assertIsNone(s.service_copilot(None,active,2,Mock(),155,timing))
        send.assert_not_called()
        receipt = s.state['copilot']['command']
        self.assertEqual(receipt['status'],'failed')
        self.assertNotIn('handoffSchedule',receipt)
        self.assertEqual(s.state['timing'],timing)

    def reserve_timed_exit(self, s):
        plan=s.state['executionPlan']
        cue=plan['selections'][0]
        s.update(entryCadence=[30,60],fadeBeats=8,timing=cue_planner.execution_window(cue,80,8))
        ramp=s.tempo_ramp=TempoRamp(Mock(),Mock())
        ramp.arm(s.state['order'][0],1,plan['tempoSchedule'][0],cue['entryBeat'])
        ramp.reserved_owner=(s.state['id'],s.state['startedAt'])
        ramp.reserved_exit=132

    def test_unowned_or_changed_ramp_reservation_does_not_enable_shifted_go(self):
        for changed in ('owner','deck','tempo-row','cue'):
            with self.subTest(changed=changed):
                s=running();self.reserve_timed_exit(s)
                self.command(s,'hold')
                if changed=='owner':s.update(startedAt=11)
                if changed=='deck':s.tempo_ramp.deck=2
                if changed=='tempo-row':s.tempo_ramp.row['fromBpm']+=.1
                if changed=='cue':s.tempo_ramp.entry+=4
                current=s.state['telemetry']['decks'][0]
                current['beatPosition']=124
                self.command(s,'go')
                with patch.object(s,'send') as send:
                    self.assertIsNone(s.service_copilot(None,current,2,Mock(),155,s.state['timing']))
                    send.assert_not_called()
                self.assertTrue(s.state['copilot']['held'])
                self.assertEqual(s.state['copilot']['command']['status'],'failed')

    def test_owned_timed_skip_rechecks_shifted_exit_after_the_silent_deck_load(self):
        s=running();self.reserve_timed_exit(s);self.command(s,'skip')
        current=s.state['telemetry']['decks'][0]
        reading=copy.deepcopy(s.state['telemetry'])
        reading['decks'][0]['beatPosition']=126;reading['decks'][1]['id']='2'
        ready=Mock()
        with patch.object(s,'telemetry',return_value=reading):
            change=s.service_copilot(None,current,2,ready,155,s.state['timing'])
        ready.assert_called_once()
        self.assertEqual(change['plan']['orderIds'],['0','2','1','3'])
        self.assertEqual((change['window']['mixAtBeat'],change['window']['fadeBeats']),(136,16))
        self.assertEqual(s.state['copilot']['command']['status'],'confirmed')

    def test_skip_replans_verified_tracks_and_preserves_current_cue(self):
        s=running(); order, prepared=cc.skip_plan(s.snapshot())
        self.assertEqual([t['id'] for t in order],['0','2','1','3'])
        self.assertEqual(prepared['executionPlan']['selections'][0],s.state['executionPlan']['selections'][0])
        self.assertEqual([t['id'] for t in s.state['order']],['0','1','2','3'])
        self.assertEqual(prepared['executionPlan']['transitions'][0]['fadeBeats'],16)

    def test_skip_is_not_published_until_the_silent_deck_load_is_confirmed(self):
        s=running(); self.command(s,'skip');ready=Mock()
        def load(*args):
            self.assertEqual([t['id'] for t in s.state['order']],['0','1','2','3'])
            self.assertEqual(args[2],2)
            self.assertEqual(args[1]['id'],'2')
        ready.side_effect=load
        reading=copy.deepcopy(s.state['telemetry']);reading['decks'][1]['id']='2'
        with patch('hyphy_engine.cue_planner.verify_receipts'),patch.object(s,'telemetry',return_value=reading):
            change=s.service_copilot(None,s.state['telemetry']['decks'][0],2,ready,155,s.state['timing'])
        self.assertEqual([t['id'] for t in s.state['order']],['0','2','1','3'])
        self.assertEqual(change['plan']['orderIds'],['0','2','1','3'])
        self.assertTrue(change['plan']['applied']);ready.assert_called_once()
        self.assertEqual(s.state['copilot']['command']['status'],'confirmed')

    def test_uncertain_skip_is_never_retried_or_published_as_a_queue_change(self):
        s=running(); self.command(s,'skip');expected=cc.context(s.snapshot())
        ready=Mock(side_effect=BridgeError('Native load unconfirmed'))
        with patch('hyphy_engine.cue_planner.verify_receipts'), self.assertRaises(BridgeError):
            s.service_copilot(None,s.state['telemetry']['decks'][0],2,ready,155,s.state['timing'])
        self.assertEqual([t['id'] for t in s.state['order']],['0','1','2','3'])
        self.assertEqual(s.state['copilot']['command']['status'],'unconfirmed')
        s.copilot_command('skip','skip',expected)
        self.assertIsNone(s.service_copilot(None,s.state['telemetry']['decks'][0],2,ready,155,s.state['timing']))
        ready.assert_called_once()

    def test_changed_current_during_skip_cannot_be_retimed(self):
        s=running(); self.command(s,'skip');reading=copy.deepcopy(s.state['telemetry'])
        reading['decks'][0]['id']='3';reading['decks'][1]['id']='2'
        with patch('hyphy_engine.cue_planner.verify_receipts'),patch.object(s,'telemetry',return_value=reading),self.assertRaises(ValueError):
            s.service_copilot(None,s.state['telemetry']['decks'][0],2,Mock(),155,s.state['timing'])
        self.assertEqual([t['id'] for t in s.state['order']],['0','1','2','3'])

    def test_skip_respects_locks_and_pending_background_revision(self):
        s=running();s.state['setlist']['lockedIds']=['1']
        with self.assertRaisesRegex(ValueError,'locked'):self.command(s,'skip')
        s.state['setlist']['lockedIds']=[];s.state['queuedUpdate']={'status':'analyzing'}
        with self.assertRaisesRegex(ValueError,'pending queue'):self.command(s,'skip')
        s.state['queuedUpdate']=None;s.state['setlist']['allowReorder']=False
        with self.assertRaisesRegex(ValueError,'reordering'):self.command(s,'skip')

    def test_off_cancels_a_pending_command_and_preserves_takeover_receipt(self):
        s=running();self.command(s,'skip');self.command(s,'off')
        self.assertTrue(s.cancel.is_set());self.assertEqual(s.state['copilot']['mode'],'off')
        self.assertFalse(s.stop_audio)
        self.assertEqual(s.copilot_requests['skip']['status'],'cancelled')
        s._copilot_result('unconfirmed','Old result','skip')
        self.assertEqual(s.state['copilot']['command']['action'],'off')
        self.assertEqual(s.state['copilot']['command']['status'],'pending')

    def test_off_confirms_only_after_worker_cleanup_and_reports_uncertain_ramp_cancellation(self):
        from contextlib import nullcontext
        for failed in (False,True):
            s=running();self.command(s,'off')
            s.factory=lambda *args,**kwargs:nullcontext(Mock())
            if failed:s.mixer=Mock(cancel_ramps=Mock(side_effect=BridgeError('No acknowledgement')))
            s.control_lock.acquire()
            s._work(lambda client:s.check())
            self.assertEqual(s.state['phase'],'takeover');self.assertFalse(s.active)
            self.assertEqual(s.state['copilot']['command']['status'],'unconfirmed' if failed else 'confirmed')

    def test_takeover_during_skip_never_commits_a_late_revision(self):
        s=running();self.command(s,'skip');reading=copy.deepcopy(s.state['telemetry']);reading['decks'][1]['id']='2'
        def load(*args):self.command(s,'off')
        with patch('hyphy_engine.cue_planner.verify_receipts'),patch.object(s,'telemetry',return_value=reading),self.assertRaises(Cancelled):
            s.service_copilot(None,s.state['telemetry']['decks'][0],2,load,155,s.state['timing'])
        self.assertEqual([t['id'] for t in s.state['order']],['0','1','2','3'])
        self.assertEqual(s.state['copilot']['command']['action'],'off')

    def test_on_while_paused_does_not_start_playback(self):
        s=running();s.update(active=False,phase='takeover')
        for deck in s.state['telemetry']['decks']:deck['playing']=False
        with patch.object(s,'start') as start,patch.object(s,'send') as send:
            result=self.command(s,'on')
        self.assertEqual(result['copilot']['mode'],'leading');start.assert_not_called();send.assert_not_called()

    def test_voice_and_typed_controls_share_the_same_provider_free_path(self):
        for source in ('typed','voice'):
            s=running();provider=Mock();agent=DJAgent(s,evaluator=provider)
            with self.subTest(source=source):
                first=agent.message('hold',source=source,message_id='message',approved=True)
                second=agent.message('hold',source=source,message_id='message',approved=True)
                self.assertTrue(s.state['copilot']['held']);provider.assert_not_called()
                self.assertEqual(first['messages'],second['messages'])
                self.assertEqual(first['copilotControl']['status'],'confirmed')
                self.assertEqual(first['allowance']['remaining'],0)

    def test_agent_updates_the_same_reply_when_async_control_finishes(self):
        s=running();provider=Mock();agent=DJAgent(s,evaluator=provider)
        result=agent.message('transition next',message_id='one')
        self.assertEqual(result['copilotControl']['action'],'go')
        self.assertEqual(result['copilotControl']['status'],'pending')
        s.service_copilot(None,s.state['telemetry']['decks'][0],2,Mock(),155,s.state['timing'])
        reply=agent.snapshot()
        self.assertEqual(reply['copilotControl']['status'],'confirmed')
        self.assertEqual(reply['messages'][-1]['id'],'one-reply')
        self.assertIn('verified cue',reply['messages'][-1]['text'])
        provider.assert_not_called()


class CopilotHTTPTests(unittest.TestCase):
    def test_native_endpoint_and_chat_voice_path_keep_auth_identity_and_no_provider_calls(self):
        import http.client
        import json
        from http.server import ThreadingHTTPServer
        from hyphy_engine import server
        s=running();provider=Mock();agent=DJAgent(s,evaluator=provider)
        httpd=ThreadingHTTPServer(('127.0.0.1',0),server.Handler)
        thread=threading.Thread(target=httpd.serve_forever,daemon=True);thread.start()
        def call(path,body,token=True,origin=None):
            connection=http.client.HTTPConnection('127.0.0.1',httpd.server_port,timeout=3)
            headers={'Content-Type':'application/json'}
            if token:headers['X-DJ-Token']=server.TOKEN
            if origin:headers['Origin']=origin
            connection.request('POST',path,json.dumps(body),headers)
            response=connection.getresponse();result=response.status,json.loads(response.read());connection.close();return result
        try:
            with patch('time.time',return_value=100),patch.object(server,'DJ_SESSION',s),patch.object(server,'DJ_AGENT',agent),patch.object(server,'LIVE_VOICE') as voice:
                voice.lock=threading.RLock()
                body={'action':'copilot','command':'hold','commandId':'native','expected':cc.context(s.snapshot())}
                self.assertEqual(call('/api/set-session',body,token=False)[0],403)
                self.assertEqual(call('/api/set-session',body,origin='https://example.com')[0],403)
                wrong={**body,'expected':{**body['expected'],'planId':'stale'}}
                self.assertEqual(call('/api/set-session',wrong)[0],409)
                status,result=call('/api/set-session',body)
                self.assertEqual(status,202);self.assertTrue(result['copilot']['held'])
                duplicate=call('/api/set-session',body)[1]
                self.assertEqual(duplicate['copilot']['command']['id'],'native')
                status,result=call('/api/dj-agent',{'action':'message','text':'transition next','messageId':'voice-control','source':'voice','sessionId':'voice-session'})
                self.assertEqual(status,200);self.assertEqual(result['copilotControl']['status'],'pending')
                self.assertEqual(result['copilotControl']['action'],'go')
                voice.require.assert_called_once_with('voice-session')
                provider.assert_not_called()

                s.update(active=False, phase='takeover')
                s.state['copilot'].update(mode='off', command={'id':'new-off','action':'off','status':'confirmed'})
                for deck in s.state['telemetry']['decks']:
                    deck.update(loaded=True, playing=False)
                resume={'action':'copilot','command':'resume','commandId':'http-resume',
                        'expected':cc.context(s.snapshot()),'heldRecording':['old-off',1,'0']}
                with patch.object(s, 'start') as start:
                    self.assertEqual(call('/api/set-session',resume)[0],409)
                    start.assert_not_called()
                    status,result=call('/api/set-session',{**resume,'heldRecording':['new-off',1,'0']})
                    self.assertEqual(status,200)
                    self.assertEqual(result['copilot']['command']['heldRecording'],['new-off',1,'0'])
                    start.assert_called_once()
        finally:
            httpd.shutdown();httpd.server_close();thread.join(2)


if __name__ == '__main__':unittest.main()
