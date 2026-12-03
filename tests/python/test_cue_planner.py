"""Cue and execution boundaries. Synthetic signals and provider responses only."""
import copy
import io
import json
import threading
import unittest
from urllib.error import HTTPError
from unittest.mock import Mock, patch
from hyphy_engine import ai_mix, copilot_commands
from hyphy_engine import cue_planner as cp
from hyphy_engine.vdj_session import DJSession


def fixture(count=4,seconds=30):
    span,blend=(128,64) if seconds==60 else (64,32)
    rows=[{'seconds':i*.5,'duration':.5,'rmsDb':-14,'lowDb':-20,'highDb':-24,'crestDb':8} for i in range(800)]
    tracks=[]
    for i in range(count):
        track={'id':str(i),'title':str(i),'artist':'Fixture','bpm':155,'camelot':'2A','genre':'Drum & Bass',
               'duration':400,'points':[],'energyMap':{'coverage':1,'reportDigest':'fixture'}}
        native={'anchorBeat':0,'offsetBeats':64,'entryBeat':64,'entrySeconds':64*60/155,
                'introEndSeconds':(64+blend)*60/155,'exitBeat':64+span,'exitSeconds':(64+span)*60/155,
                'endBeat':64+span+blend,'endSeconds':(64+span+blend)*60/155}
        track['cueCandidates']=[cp.candidate(track,rows,native,{'spanBeats':span,'blendBeats':blend,'medianRmsDb':-14})]
        track['cueCandidates'][0]['replayVerified']=True  # Simulated native result.
        tracks.append(track)
    report=cp.attach_candidates({'tracks':tracks},{t['id']:t['cueCandidates'] for t in tracks},seconds,155)
    response={'summary':'Measured excerpt plan; listening check required.','decision':'propose','missingEvidence':[],
              'selections':[{'trackId':t['id'],'candidateId':t['cueCandidates'][0]['id'],'reason':'Steady measured entrance.'} for t in tracks],
              'transitions':[{'fromId':a['id'],'toId':b['id'],'technique':'restrained-bass-swap','blendBeats':blend,
                              'reason':'Limit midrange overlap; vocals unknown.'} for a,b in zip(tracks,tracks[1:])]}
    return rows,report,response


class CueTests(unittest.TestCase):
    def cadence_fixture(self, entries=(0, 16, 32)):
        _, report, review = fixture()
        bpm = 119.99998474121094
        order = report['tracks']
        for track in order:
            track['bpm'] = bpm
        report['targetBpm'] = bpm
        track = order[2]
        track['title'] = 'OKAY!'
        source = track['cueCandidates'][0]
        track['cueCandidates'] = []
        for offset in entries:
            cue = copy.deepcopy(source)
            cue.update(id=f'okay-{offset}', entryBeat=offset-.000014, exitBeat=offset+63.999985,
                       endBeat=offset+95.999985, entrySeconds=65.211+offset/2,
                       introEndSeconds=81.211+offset/2, exitSeconds=97.211+offset/2,
                       endSeconds=113.211+offset/2)
            # The legacy signal score prefers entry zero when raw exit distances tie.
            cue['entry']['levelVariationDb'] = offset/8
            track['cueCandidates'].append(cue)
        review['selections'].pop(2)
        review['secondsBetweenEntries'] = 30
        for transition in review['transitions']:
            transition['blendBeats'] = 8
        state = {'analysis': report, 'aiReview': review,
                 'executionPlan': {'orderIds': [t['id'] for t in order], 'targetBpm': bpm},
                 'secondsPerTrack': 30, 'entryCadence': [30, 60], 'rollingQueue': True, 'mixStyle': 'phrase'}
        return state, order

    def fit_cadence_fixture(self, state, order, protected=2, cue_choices=None, *, use_proposals=True):
        transitions = state['aiReview']['transitions'] if use_proposals else None
        result = cp.complete_background_queue(state, order, [], 'Measured fixture', protected,
                                              transitions, cue_choices=cue_choices)
        plan = result['executionPlan']
        entry = plan['selections'][2]
        playing = {'id': order[2]['id'], 'bpm': plan['tempoSchedule'][2]['toBpm'],
                   'beatPosition': entry['entryBeat']+9}
        retimed = copilot_commands.retime({**result, 'index': 2, 'executionPlan': {**plan, 'applied': True}},
                                          playing, plan['transitions'][2]['fadeBeats'], entry_interval=state['entryCadence'][0])
        return plan, entry, retimed

    def test_automatic_timed_cue_prefers_a_playable_shift_to_30_seconds(self):
        state, order = self.cadence_fixture()
        plan, entry, timing = self.fit_cadence_fixture(state, order)
        self.assertEqual(entry['id'], 'okay-16')
        self.assertAlmostEqual(timing['mixAtBeat'], 76, places=3)
        self.assertAlmostEqual(timing['plannedEntryInterval'], 30, places=3)
        self.assertEqual(timing['fadeBeats'], 8)
        self.assertEqual([row['id'] for row in plan['selections'][:2]],
                         [row['candidateId'] for row in state['aiReview']['selections'][:2]])

    def test_automatic_cadence_keeps_safe_exit_without_verified_alternate(self):
        state, order = self.cadence_fixture(entries=(0, 16, 48))
        unverified = order[2]['cueCandidates'][1]
        unverified['replayVerified'] = False
        _, entry, timing = self.fit_cadence_fixture(state, order)
        self.assertEqual(entry['id'], 'okay-0')
        self.assertAlmostEqual(timing['mixAtBeat'], 64, places=3)
        self.assertAlmostEqual(timing['plannedEntryInterval'], 32, places=3)

    def test_automatic_cadence_respects_the_full_explicit_fade(self):
        state, order = self.cadence_fixture()
        state['aiReview']['transitions'][2]['blendBeats'] = 32
        _, entry, timing = self.fit_cadence_fixture(state, order)
        self.assertEqual(entry['id'], 'okay-0')
        self.assertEqual(timing['fadeBeats'], 32)
        self.assertAlmostEqual(timing['plannedEntryInterval'], 32, places=3)

    def test_automatic_cadence_keeps_operator_and_protected_cues(self):
        for policy in ('pinned', 'locked', 'selected', 'explicit', 'committed operator', 'pending operator'):
            with self.subTest(policy=policy):
                state, order = self.cadence_fixture()
                track_id = order[2]['id']
                protected, choices = 2, None
                if policy == 'pinned':
                    state['setPins'] = [track_id]
                elif policy == 'locked':
                    state['setlist'] = {'lockedIds': [track_id]}
                elif policy == 'selected':
                    state['aiReview']['selections'].insert(2, {'trackId':track_id, 'candidateId':'okay-0'})
                    protected = 3
                elif policy in ('committed operator', 'pending operator'):
                    layer = 'setlist' if policy == 'committed operator' else 'queuedUpdate'
                    state[layer] = {'sourceById':{track_id:'operator'}}
                else:
                    choices = [{'trackId':track_id, 'windowId':'okay-0', 'reason':'Operator chose the entrance.'}]
                _, entry, _ = self.fit_cadence_fixture(state, order, protected, choices)
                self.assertEqual(entry['id'], 'okay-0')

    def test_automatic_cadence_uses_the_compiled_short_fade_with_unknown_keys(self):
        state, order = self.cadence_fixture(entries=(0, 64, 96, 160, 256))
        state['entryCadence'] = [60, 30]
        state['analysis']['targetBpm'] = state['executionPlan']['targetBpm'] = 120
        for track in order:
            track.update(bpm=120, camelot=None)
        _, entry, timing = self.fit_cadence_fixture(state, order, use_proposals=False)
        self.assertEqual(entry['id'], 'okay-64')
        self.assertEqual(timing['fadeBeats'], 8)
        self.assertAlmostEqual(timing['plannedEntryInterval'], 60, places=3)

    def test_staged_partial_mix_transitions_use_the_default_measured_fit(self):
        state, order = self.cadence_fixture()
        for track in order:
            track['camelot'] = None
        session = DJSession(threading.Lock())
        self.addCleanup(session.crate.close)
        queued = {'status':'needs-analysis', 'tracks':order, 'reason':'Measured staged queue'}
        state['queuedUpdate'] = queued
        _, default = session.fit_background_tracks(state, queued, order, [], 2)
        partial = copy.deepcopy(state['aiReview']['transitions'][:2])
        partial[1]['blendBeats'] = 32
        queued['mixTransitions'] = partial

        _, prepared = session.fit_background_tracks(state, queued, order, [], 2)

        self.assertEqual(prepared, default)
        self.assertEqual([row['fadeBeats'] for row in prepared['executionPlan']['transitions']], [8, 8, 8])

    def test_automatic_cadence_keeps_the_best_entrance_at_settled_tempo(self):
        state, order = self.cadence_fixture(entries=(0, 32, 80, 96, 112))
        state['entryCadence'] = [60, 30]
        state['analysis']['targetBpm'] = state['executionPlan']['targetBpm'] = 120
        for track, bpm in zip(order, (120, 121.5, 123, 123)):
            track['bpm'] = bpm
        for track in order[:2]:
            cue = track['cueCandidates'][0]
            for field in ('exitBeat', 'endBeat'):
                cue[field] += 64
            for field in ('exitSeconds', 'endSeconds'):
                cue[field] += 32
        state['executionPlan']['tempoSchedule'] = [
            {'trackId':order[i]['id'], 'fromBpm':start, 'toBpm':stop, 'startOffsetBeats':offset,
             'durationBeats':48, 'settleBeats':8, 'maxPitchPercent':8}
            for i, (start, stop, offset) in enumerate(((120, 121.5, 4), (121.5, 123, 12)))
        ]
        plan, entry, timing = self.fit_cadence_fixture(state, order)
        self.assertEqual(plan['tempoSchedule'][2]['toBpm'], 123)
        self.assertEqual(entry['id'], 'okay-32')
        self.assertAlmostEqual(timing['plannedEntryInterval'], 60.4878, places=3)

    def rolling_tail_fixture(self, exits, legacy_entry, *, bpm=120, cadence=(30,60)):
        state, order = self.cadence_fixture()
        state.update(active=True,index=0,entryCadence=list(cadence))
        state['analysis']['targetBpm'] = state['executionPlan']['targetBpm'] = bpm
        state['executionPlan']['orderIds'] = [track['id'] for track in order[:2]]
        state['aiReview']['selections'] = state['aiReview']['selections'][:2]
        for track in order:
            track['bpm'] = bpm
        tail = order[2]
        prototype = tail['cueCandidates'][0]
        tail['cueCandidates'] = []
        for exit_beat in exits:
            entry = exit_beat-64
            cue = copy.deepcopy(prototype)
            cue.update(id=f'tail-{entry}',entryBeat=entry,exitBeat=exit_beat,endBeat=exit_beat+32,
                       entrySeconds=1+entry*60/bpm,introEndSeconds=1+(entry+32)*60/bpm,
                       exitSeconds=1+exit_beat*60/bpm,endSeconds=1+(exit_beat+32)*60/bpm)
            cue['entry']['levelVariationDb'] = 0 if entry==legacy_entry else 1+entry/100
            tail['cueCandidates'].append(cue)
        scope = ('fixture-set',1,'fixture-catalog','Christian',0)
        queued = {'reason':'Measured rolling refill','rollingTrackId':tail['id'],'timedScope':scope,
                  'tracks':order[:3],'sourceById':{tail['id']:'planner'}}
        state['queuedUpdate'] = queued
        return state,order,queued

    def test_ramp_adjustment_protects_downstream_exits_that_fit_both_clock_previews(self):
        order = [{'id': name, 'cueCandidates': []} for name in ('active', 'next', 'tail')]
        route = [{'trackId': 'active', 'fromBpm': 117, 'toBpm': 118, 'durationBeats': 32,
                  'startOffsetBeats': 20, 'maxPitchPercent': 8},
                 {'trackId': 'next', 'durationBeats': 0}, {'trackId': 'tail', 'durationBeats': 0}]
        plan = {'tempoSchedule': route, 'selections': [], 'transitions': [], 'targetBpm': 117}
        report = {'tracks': order, 'entryCadence': [30, 60]}

        def compile_candidate(*_args, frozen):
            return [*frozen, *route[len(frozen):]]

        for original_wall_error, adjusted_wall_error, allowed in (
            (2.16, 2.19, True), (1.95, 2.19, False), (2.16, float('inf'), False),
        ):
            with self.subTest(original=original_wall_error, adjusted=adjusted_wall_error):
                def preview(plan, index, *_args, wall_clock, **_options):
                    shortened = plan['tempoSchedule'][0]['durationBeats'] < 32
                    if index == 0:
                        return (1.1 if wall_clock else .7) if shortened else (2.7 if wall_clock else .8)
                    if shortened:
                        return adjusted_wall_error if wall_clock else 2.03
                    return original_wall_error if wall_clock else 2.0

                with (patch.object(cp.tempo_planner, 'schedule', side_effect=compile_candidate),
                      patch.object(cp, '_verified_cadence_error', side_effect=preview)):
                    prefix = cp._cadence_tempo_prefix(plan, report, order, eligible={'active'},
                                                      retained=set(), anchor=0)
                if allowed:
                    self.assertIsNotNone(prefix)
                    self.assertEqual([(row['durationBeats'], row['toBpm']) for row in prefix], [(28, 117.875)])
                else:
                    self.assertIsNone(prefix)

    def test_ramp_adjustment_preserves_a_late_but_measured_downstream_exit(self):
        def cue(track_id, exit_beat):
            return {'trackId': track_id, 'id': f'{track_id}-{exit_beat}', 'entryBeat': 0,
                    'entrySeconds': 0, 'exitBeat': exit_beat, 'exitSeconds': exit_beat / 2,
                    'endBeat': exit_beat + 16, 'endSeconds': (exit_beat + 16) / 2,
                    'maxBlendBeats': 16, 'replayVerified': True}

        order = [{'id': name, 'title': name, 'bpm': bpm} for name, bpm in
                 [('played', 118), ('active', 118), ('next', 119), ('tail', 120)]]
        exits = [[cue('played', 120)], [cue('active', 60), cue('active', 64)],
                 [cue('next', 64)], [cue('tail', 120)]]
        selections = [rows[0] for rows in exits]
        fades = [{'fadeBeats': 16}] * 3
        frozen = [{'trackId': 'played', 'fromBpm': 118, 'toBpm': 118, 'durationBeats': 0,
                   'startOffsetBeats': 4, 'settleBeats': 8, 'maxPitchPercent': 8}]
        route = cp.tempo_planner.schedule(order, selections, fades, 118, frozen=frozen)
        plan = {'targetBpm': 118, 'selections': selections, 'transitions': fades, 'tempoSchedule': route}
        report = {'entryCadence': [60, 30, 30], 'frozenTempo': frozen,
                  'tracks': [{**track, 'cueCandidates': cues} for track, cues in zip(order, exits)]}
        downstream = cp._verified_cadence_error(plan, 2, exits[2], 30, ramp_margin=2, wall_clock=True)
        self.assertAlmostEqual(downstream, 2.1594763421)
        self.assertIsNone(cp._cadence_tempo_prefix(plan, report, order, eligible={'active', 'next'},
                                                 retained=set(), anchor=0))

    def test_rolling_tempo_keeps_verified_cadence_without_changing_a_protected_route(self):
        for policy in ('automatic','frozen','explicit tempo','unverified exit','tempo incompatible',
                       'outside short cadence','operator choice','downstream operator','downstream pinned'):
            with self.subTest(policy=policy):
                downstream = policy.startswith('downstream')
                _, report, review = fixture(6 if downstream else 4)
                order = report['tracks']
                bpms = (94, 94, 94, 102.4 if policy=='tempo incompatible' else 94.625, 97, 97)
                for track, bpm in zip(order, bpms):
                    track['bpm'] = bpm
                for transition in review['transitions']:
                    transition['blendBeats'] = 16
                track = order[2]
                original = track['cueCandidates'][0]
                track['cueCandidates'].append({
                    **original,'id':'alternate-exit','exitBeat':112,'endBeat':128,
                    'exitSeconds':112*60/94,'endSeconds':128*60/94,'maxBlendBeats':16,
                    'replayVerified':policy!='unverified exit',
                })
                report.update(targetBpm=94, entryCadence=[30,60])
                if policy=='explicit tempo':
                    report['tempoTargets'] = [{'trackId':track['id'],'bpm':94.625}]
                report['fingerprint'] = cp.fingerprint(order)
                review = ai_mix.validate_plan(review,report,30)
                baseline = cp.compile_plan(review,report,order,30)
                report['frozenTempo'] = baseline['tempoSchedule'][:3 if policy=='frozen' else 2]
                if policy=='outside short cadence':
                    report['entryCadence'] = [30,90]
                retained = {order[4]['id']} if downstream else set()
                eligible = set() if policy=='operator choice' else {track['id']}
                prefix = cp._cadence_tempo_prefix(baseline,report,order,eligible=eligible,retained=retained,anchor=0)
                if prefix is not None:
                    report['frozenTempo'] = prefix
                revised = cp.compile_plan(review,report,order,30)
                route = revised['tempoSchedule']
                self.assertEqual(route[:2],baseline['tempoSchedule'][:2])
                self.assertEqual(revised['selections'],baseline['selections'])
                self.assertEqual(revised['transitions'],baseline['transitions'])
                self.assertEqual(revised,cp.compile_plan(review,report,order,30))
                self.assertGreater(baseline['tempoSchedule'][2]['durationBeats'],0)
                if policy=='automatic':
                    self.assertEqual(route[2]['toBpm'],94.5)
                    self.assertEqual(route[2]['durationBeats'],16)
                    self.assertLessEqual(cp._verified_cadence_error(revised,2,track['cueCandidates'],30,
                                                                  ramp_margin=2,wall_clock=True),2)
                    self.assertEqual(route[3]['fromBpm'],route[2]['toBpm'])
                    snapshot = {'analysis':report,'aiReview':review,'executionPlan':{**revised,'applied':True},
                                'entryCadence':[30,60],'secondsPerTrack':30,'mixStyle':'phrase',
                                'setlist':{'sourceById':{track['id']:'operator'}}}
                    change = cp.revise_prepared_queue(snapshot,order,review['transitions'],'Operator revision',2)
                    self.assertEqual(change['executionPlan']['tempoSchedule'],baseline['tempoSchedule'])
                    self.assertEqual(change['analysis']['frozenTempo'],route[:2])
                else:
                    self.assertEqual(route,baseline['tempoSchedule'])

    def test_paused_key_refinement_retains_the_verified_cadence_fit(self):
        _, report, review = fixture()
        order = report['tracks']
        for track, bpm, entry, body, blend in zip(order, (128, 129, 123, 124),
                                                  (0, 80, 48, 0), (128, 64, 64, 128), (32, 32, 8, 32)):
            track['bpm'] = bpm
            track['cueCandidates'][0].update(entryBeat=entry, entrySeconds=entry/2,
                exitBeat=entry+body, exitSeconds=(entry+body)/2,
                endBeat=entry+body+blend, endSeconds=(entry+body+blend)/2, maxBlendBeats=blend)
        for transition, fade in zip(review['transitions'], (16, 8, 8)):
            transition['blendBeats'] = fade
        report.update(targetBpm=124.5, entryCadence=[60, 30], fingerprint=cp.fingerprint(order))
        report['frozenTempo'] = [{'trackId': order[0]['id'], 'fromBpm': 124.5, 'toBpm': 124.5,
                                  'durationBeats': 0, 'startOffsetBeats': 4, 'settleBeats': 8,
                                  'maxPitchPercent': 8, 'reason': 'Keep the audible opener’s measured tempo.'}]
        review = ai_mix.validate_plan(review, report, 30)
        draft = cp.compile_plan(review, report, order, 30)
        eligible = {track['id'] for track in order}
        report['frozenTempo'] = cp._cadence_tempo_prefix(draft, report, order, eligible=eligible,
                                                        retained=set(), anchor=0)
        compiled = {**cp.compile_plan(review, report, order, 30), 'applied': True}
        self.assertEqual(compiled['tempoSchedule'][1]['durationBeats'], 32)
        state = {'active': True, 'index': 0, 'entryCadence': [60, 30], 'secondsPerTrack': 30,
                 'rollingQueue': {'status': 'ready'}, 'mixStyle': 'phrase', 'order': order,
                 'analysis': report, 'aiReview': review, 'executionPlan': compiled,
                 'setlist': {'sourceById': {track_id: 'planner' for track_id in eligible}}}
        session = DJSession(threading.Lock())
        self.addCleanup(session.crate.close)
        for policy in ('automatic', 'different BPM', 'changed blend', 'operator', 'pinned', 'playlist'):
            with self.subTest(policy=policy):
                current = copy.deepcopy(state)
                actual = {**order[1], 'camelot': '3A', 'key': 'Bbm'}
                if policy == 'different BPM':
                    actual['bpm'] += .1
                if policy == 'changed blend':
                    actual.update(camelot='7A', key='Dm')
                if policy == 'operator':
                    current['queuedUpdate'] = {'sourceById': {order[1]['id']: 'operator'}}
                if policy == 'pinned':
                    current['setPins'] = [order[1]['id']]
                if policy == 'playlist':
                    current['playlistOwnsQueue'] = True
                with patch('hyphy_engine.cue_planner.verify_receipts'):
                    _, prepared = session.refresh_key_plan(current, actual, 1)
                fitted = prepared['executionPlan']
                self.assertEqual(fitted['tempoSchedule'][0], compiled['tempoSchedule'][0])
                self.assertEqual(fitted['selections'], compiled['selections'])
                self.assertEqual(prepared['analysis']['tracks'][1]['camelot'], actual['camelot'])
                self.assertNotEqual(fitted['analysisFingerprint'], compiled['analysisFingerprint'])
                self.assertEqual(fitted['tempoSchedule'][1]['durationBeats'],
                                 {'automatic': 32, 'changed blend': 44}.get(policy, 36))
                if policy == 'automatic':
                    self.assertEqual(fitted['tempoSchedule'], compiled['tempoSchedule'])
                    self.assertEqual(prepared['analysis']['frozenTempo'], report['frozenTempo'])
                elif policy == 'changed blend':
                    self.assertNotEqual(fitted['transitions'][0]['fadeBeats'], compiled['transitions'][0]['fadeBeats'])
                    self.assertFalse(fitted['transitions'][0]['harmonicCompatible'])

    def test_wall_clock_preview_prefers_one_bar_shorter_when_it_fits(self):
        _, report, review = fixture(5, seconds=60)
        order = report['tracks']
        for track, rate in zip(order,(121,121,121,121,124)):
            track['bpm'] = rate
        for transition in review['transitions']:
            transition['blendBeats'] = 16
        source = order[3]
        first = source['cueCandidates'][0]
        source['cueCandidates'].append({
            **first,'id':'verified-close-exit','exitBeat':188,'endBeat':204,
            'exitSeconds':188*60/121,'endSeconds':204*60/121,'maxBlendBeats':16,'replayVerified':True,
        })
        report.update(targetBpm=121,entryCadence=[30,60],fingerprint=cp.fingerprint(order))
        review = ai_mix.validate_plan(review,report,60)
        original = cp.compile_plan(review,report,order,60)
        report['frozenTempo'] = original['tempoSchedule'][:3]
        self.assertEqual(original['tempoSchedule'][3]['durationBeats'],96)
        self.assertLess(cp._verified_cadence_error(original,3,source['cueCandidates'],60,ramp_margin=2),2)
        prefix = cp._cadence_tempo_prefix(original,report,order,eligible={source['id']},retained=set(),anchor=0)
        self.assertIsNotNone(prefix)
        observed = cp._verified_cadence_error(original,3,source['cueCandidates'],60,ramp_margin=2,wall_clock=True)
        self.assertAlmostEqual(observed,2.770559,places=5)
        self.assertEqual(prefix[:3],original['tempoSchedule'][:3])
        self.assertEqual(prefix[3]['durationBeats'],92)
        self.assertEqual(prefix[3]['toBpm'],123.875)
        report['frozenTempo'] = prefix
        changed = cp.compile_plan(review,report,order,60)
        self.assertEqual(changed['selections'],original['selections'])
        self.assertEqual(changed['transitions'],original['transitions'])
        self.assertLess(cp._verified_cadence_error(changed,3,source['cueCandidates'],60,ramp_margin=2,wall_clock=True),2)

    def test_shorter_ramp_recovers_the_nearest_exit_lost_to_settlement(self):
        _, report, review = fixture(5, seconds=60)
        order = report['tracks']
        for track, rate in zip(order,(90,90,90,90,92)):
            track['bpm'] = rate
        for transition in review['transitions']:
            transition['blendBeats'] = 16
        source = order[3]
        entrance = source['cueCandidates'][0]
        for length in (88, 92, 96):
            exit_beat = entrance['entryBeat'] + length
            source['cueCandidates'].append({
                **entrance,'id':f'closer-exit-{length}','exitBeat':exit_beat,'endBeat':exit_beat+16,
                'exitSeconds':exit_beat*60/90,'endSeconds':(exit_beat+16)*60/90,'maxBlendBeats':16,
            })
        report.update(targetBpm=90,entryCadence=[30,60],fingerprint=cp.fingerprint(order))
        review = ai_mix.validate_plan(review,report,60)
        original = cp.compile_plan(review,report,order,60)
        report['frozenTempo'] = original['tempoSchedule'][:3]
        self.assertEqual(original['tempoSchedule'][3]['durationBeats'],64)
        self.assertGreater(cp._verified_cadence_error(original,3,source['cueCandidates'],60,ramp_margin=2),2)
        prefix = cp._cadence_tempo_prefix(original,report,order,eligible={source['id']},retained=set(),anchor=0)
        self.assertEqual(prefix[:3],original['tempoSchedule'][:3])
        self.assertEqual(prefix[3]['durationBeats'],60)
        self.assertEqual(prefix[3]['toBpm'],91.875)
        report['frozenTempo'] = prefix
        changed = cp.compile_plan(review,report,order,60)
        self.assertEqual(changed['selections'],original['selections'])
        self.assertEqual(changed['transitions'],original['transitions'])
        self.assertLess(cp._verified_cadence_error(changed,3,source['cueCandidates'],60,ramp_margin=2,wall_clock=True),2)

    def test_rolling_tempo_is_fitted_once_after_the_measured_cue_search(self):
        state, order, queued = self.rolling_tail_fixture((64,80,96,128,160,272),0)
        tail, following = order[2:]
        session = DJSession(threading.Lock())
        self.addCleanup(session.crate.close)
        _, preview = session.fit_background_tracks(state,queued,order[:3],[],2)
        state.update(**preview)
        state['setlist'] = {'sourceById': {tail['id']:'planner'}}
        queued.update(tracks=order,rollingTrackId=following['id'],sourceById={following['id']:'planner'})
        following['bpm'] = 121
        with patch.object(cp,'_cadence_tempo_prefix',wraps=cp._cadence_tempo_prefix) as tempo_fit:
            updated, prepared = session.fit_background_tracks(state,queued,order,[following],2)
        self.assertEqual(tempo_fit.call_count,1)
        self.assertEqual(tempo_fit.call_args.args[0]['selections'],prepared['executionPlan']['selections'])
        rebuilt = cp.compile_plan(prepared['aiReview'],prepared['analysis'],updated,30)
        self.assertEqual(rebuilt['id'],prepared['executionPlan']['id'])

    def test_rolling_tail_keeps_a_verified_exit_before_successor_arrives(self):
        # Replayed native exit bands from the recorded Forrest 30/60 rehearsal.
        cases = (
            ('Even If', (96,112,128,144,160,176,192,288,320,416),224,118.625,(30,60)),
            ("Say I Won't", (80,96,112,128,144,160,176,336,384,416),16,120,(30,60)),
            ('Do It All Alone', (64,80,96,112,128,144,160,192,272,304),64,120,(60,30)),
        )
        session = DJSession(threading.Lock())
        self.addCleanup(session.crate.close)
        for title,exits,legacy_entry,bpm,cadence in cases:
            with self.subTest(title=title):
                state,order,queued = self.rolling_tail_fixture(exits,legacy_entry,bpm=bpm,cadence=cadence)
                tail = order[2]
                tail['title'] = title
                legacy = cp.complete_background_queue(state,order[:3],[],queued['reason'],2)
                _,prepared = session.fit_background_tracks(state,queued,order[:3],[],2)
                plan = prepared['executionPlan']
                self.assertEqual(legacy['executionPlan']['selections'][2]['entryBeat'],legacy_entry)
                self.assertNotEqual(plan['selections'][2]['entryBeat'],legacy_entry)
                self.assertEqual(plan['selections'][:2],legacy['executionPlan']['selections'][:2])
                self.assertEqual(plan['tempoSchedule'][:2],legacy['executionPlan']['tempoSchedule'][:2])
                self.assertEqual(plan['orderIds'],[track['id'] for track in order[:3]])
                self.assertTrue(prepared['aiReview']['selections'][2]['provisionalCadence'])
                self.assertLess(max(cp._verified_cadence_error(plan,2,tail['cueCandidates'],cadence[0],fade_beats=fade)
                                    for fade in (8,16)),.5)

    def test_short_entry_prefers_both_measured_bars_without_losing_rolling_cadence(self):
        # Saved fixed-grid Last Dance -> No Dither profile. Each pair is
        # [decoded RMS, bass, silent fraction] for one replayed four-beat bar.
        entry_profile = {
            0: (-20.57, -22.73, 1.46, [[-21.72,-24.18,0],[-19.94,-21.9,0]]),
            16: (-16.83, -18.37, 3.11, [[-20.63,-23.12,0],[-20.63,-22.61,0]]),
            32: (-14.79, -16.19, 1.47, [[-15.56,-17.03,0],[-14.19,-15.5,0]]),
        }
        session = DJSession(threading.Lock())
        self.addCleanup(session.crate.close)
        for condition in ('automatic','no following exit','unverified','variable grid','unmeasured bars','sparse bar','operator'):
            with self.subTest(condition=condition):
                exits = (64,80,96,128,160,336) if condition!='no following exit' else (64,80,96,128,336)
                state, records, queued = self.rolling_tail_fixture(exits,0,bpm=128.721542,cadence=(60,30))
                outgoing, incoming = records[1:3]
                outgoing.update(title='Last Dance',genre='Disco',camelot='11A',variableTempo=False)
                incoming.update(title='No Dither',genre='Disco',camelot='4A',bpm=131.99969482421875,
                                variableTempo=condition=='variable grid')
                outgoing['cueCandidates'][0]['exit'].update(rmsDb=-18.7,bassDb=-23.42)
                outgoing['cueCandidates'][0]['bassBars'] = {'exit':[[-18.98,-22.77,0],[-18.95,-23.3,0]]}
                for cue in incoming['cueCandidates']:
                    rms,bass,variation,bars = entry_profile.get(cue['entryBeat'],entry_profile[0])
                    cue['entry'].update(rmsDb=rms,bassDb=bass,levelVariationDb=variation)
                    cue['bassBars'] = {'entry':bars}
                    if cue['entryBeat']==32 and condition=='unverified':
                        cue['replayVerified'] = False
                    elif cue['entryBeat']==32 and condition=='unmeasured bars':
                        cue.pop('bassBars')
                    elif cue['entryBeat']==32 and condition=='sparse bar':
                        cue['bassBars']['entry'] = [bars[0],[*bars[1][:2],.02]]
                if condition=='operator':
                    queued['cueChoices'] = [{'trackId':incoming['id'],'windowId':'tail-0','reason':'Operator cue'}]
                _,prepared = session.fit_background_tracks(state,queued,records[:3],[],2)
                plan = prepared['executionPlan']
                self.assertEqual(plan['transitions'][1]['fadeBeats'],8)
                self.assertEqual(plan['selections'][2]['entryBeat'],32 if condition=='automatic' else 0)
                self.assertTrue(all(plan['selections'][i]['replayVerified'] for i in range(3)))
                self.assertLess(max(cp._verified_cadence_error(plan,2,incoming['cueCandidates'],60,fade_beats=fade)
                                    for fade in (8,16)),2)

    def test_verified_alternate_can_extend_a_future_curated_blend_without_moving_cadence(self):
        from hyphy_engine.dj_settings import DEFAULT_STYLE

        session = DJSession(threading.Lock())
        self.addCleanup(session.crate.close)
        for condition in ('automatic','operator','playing','pinned','playlist','short preference',
                          'unverified','incompatible key','too much bass','no following exit'):
            with self.subTest(condition=condition):
                exits = (64,80,120,256,272) if condition=='no following exit' else (64,80,120,136,256,272)
                state,records,queued = self.rolling_tail_fixture(exits,0,bpm=120,cadence=(60,30))
                outgoing,incoming = records[1:3]
                state['setlist'] = {'sourceById':{outgoing['id']:'operator' if condition=='operator' else 'planner'}}
                outgoing.update(camelot='11A',variableTempo=False)
                incoming.update(camelot='4A' if condition=='incompatible key' else '11A',variableTempo=False)
                outgoing['cueCandidates'][0]['exit'].update(rmsDb=-18,bassDb=-21)
                for cue in incoming['cueCandidates']:
                    cue['entry'].update(rmsDb=-23,bassDb=-21)
                    if cue['entryBeat']==16:
                        cue['entry'].update(rmsDb=-21,bassDb=-29 if condition=='too much bass' else -23,
                                            levelVariationDb=2)
                        cue['replayVerified'] = condition!='unverified'
                    if condition=='no following exit' and cue['exitBeat']==120:
                        cue['maxBlendBeats'] = 16
                if condition=='playing':
                    state['index'] = 1
                if condition=='pinned':
                    state['setPins'] = [incoming['id']]
                if condition=='playlist':
                    state['playlist'] = {'orderMode':'smart-shuffle'}
                if condition=='short preference':
                    queued['standingStyle'] = {**DEFAULT_STYLE,'blend':0}

                _,prepared = session.fit_background_tracks(state,queued,records[:3],[],2)
                plan = prepared['executionPlan']
                extended = condition=='automatic'
                self.assertEqual([row['fadeBeats'] for row in plan['transitions']],[8,16 if extended else 8])
                self.assertEqual(plan['orderIds'],[row['id'] for row in records[:3]])
                self.assertEqual(plan['selections'][1]['id'],outgoing['cueCandidates'][0]['id'])
                self.assertTrue(all(row['replayVerified'] for row in plan['selections']))
                self.assertFalse(plan['transitions'][1]['tonalOverlap'])
                if extended:
                    self.assertEqual(plan['selections'][2]['id'],'tail-16')
                    self.assertEqual(cp._verified_cadence_error(plan,1,outgoing['cueCandidates'],30,
                                                               wall_clock=True,ramp_margin=2),2.)
                    self.assertEqual(cp._verified_cadence_error(plan,2,incoming['cueCandidates'],60,fade_beats=16,
                                                               wall_clock=True,ramp_margin=2),0.)

    def test_longer_blend_defers_to_the_final_ramp_and_provisional_tail_timing(self):
        _,report,review = fixture(5)
        order = report['tracks']
        for track,bpm in zip(order,(94,94,94,94.625,94.625),strict=True):
            track.update(variableTempo=False,camelot='11A',bpm=bpm)
        order[1]['cueCandidates'][0]['exit'].update(rmsDb=-18,bassDb=-21)
        profiles = {
            2: ((64,128,-21,-21,0),(64,112,-21,-21,1)),
            3: ((0,28,-21,-21,0),(0,47.25,-21,-21,1)),
            4: ((0,91.5,-23,-21,0),(16,113.75,-21,-23,2),(130,205,-29,-21,4)),
        }
        for index,windows in profiles.items():
            track = order[index]
            prototype = track['cueCandidates'][0]
            cues = []
            for number,(entry,exit_beat,rms,bass,variation) in enumerate(windows):
                cue = copy.deepcopy(prototype)
                cue.update(id=f'{index}-{number}',entryBeat=entry,exitBeat=exit_beat,endBeat=exit_beat+16,maxBlendBeats=16)
                for name,beat in (('entry',entry),('exit',exit_beat),('end',exit_beat+16),('introEnd',entry+16)):
                    cue[name+'Seconds'] = 1+beat*60/track['bpm']
                cue['entry'].update(rmsDb=rms,bassDb=bass,levelVariationDb=variation)
                cue['exit'].update(rmsDb=-18,bassDb=-21)
                cues.append(cue)
            track['cueCandidates'] = cues
            review['selections'][index]['candidateId'] = cues[0]['id']
        report.update(tracks=order[:4],targetBpm=94,fingerprint=cp.fingerprint(order[:4]))
        review.update(selections=review['selections'][:4],transitions=review['transitions'][:3],
                      secondsBetweenEntries=30,analysisFingerprint=report['fingerprint'])
        for row,fade in zip(review['transitions'],(8,16,16),strict=True):
            row['blendBeats'] = fade
        old = {**cp.compile_plan(review,report,order[:4],30),'applied':True}
        state = {'active':True,'index':0,'entryCadence':[30,30,30,30,60],'mixStyle':'phrase',
                 'secondsPerTrack':30,'rollingQueue':True,'analysis':report,'aiReview':review,'executionPlan':old,
                 'setlist':{'sourceById':dict.fromkeys((track['id'] for track in order[:4]),'planner')},
                 'queuedUpdate':{'sourceById':{'4':'planner'}}}

        def fit():
            return cp.complete_background_queue(state,order,[order[-1]],'Measured refill',2,
                                                fit_provisional_tail=True)

        def following_error(plan):
            return cp._verified_cadence_error(plan,4,order[4]['cueCandidates'],60,fade_beats=16,
                                              wall_clock=True,ramp_margin=2)

        with patch.object(cp,'_cadence_tempo_prefix',return_value=None):
            provisional = fit()
        self.assertEqual(provisional['executionPlan']['transitions'][-1]['fadeBeats'],16)
        self.assertAlmostEqual(following_error(provisional['executionPlan']),1.982,places=3)
        repaired = fit()
        final = repaired['executionPlan']
        self.assertEqual(final['tempoSchedule'][2]['toBpm'],94.5)
        self.assertEqual(final['transitions'][-1]['fadeBeats'],8)
        self.assertEqual(final['selections'][-1]['id'],'4-0')
        self.assertAlmostEqual(following_error(final),1.905,places=3)
        late = cp.compile_plan(provisional['aiReview'],repaired['analysis'],order,30)
        self.assertAlmostEqual(following_error(late),2.063,places=3)

    def test_first_uncommitted_successor_fits_the_following_cadence(self):
        session = DJSession(threading.Lock())
        self.addCleanup(session.crate.close)
        for ownership in ('automatic','applied','operator','pinned','explicit cue'):
            with self.subTest(ownership=ownership):
                state, tracks, queued = self.rolling_tail_fixture((80,96,112,128,160,224,320),96)
                opener, successor, next_track = tracks[0], tracks[2], tracks[3]
                order = [opener,successor,next_track]
                incumbent = next(cue for cue in successor['cueCandidates'] if cue['entryBeat']==96)
                preferred = next(cue for cue in successor['cueCandidates'] if cue['entryBeat']==48)
                preferred['entry']['levelVariationDb'] = .25
                state['executionPlan']['orderIds'] = [opener['id']]
                state['executionPlan']['applied'] = True
                state['aiReview']['selections'] = state['aiReview']['selections'][:1]
                state['aiReview']['transitions'] = []
                state['order'] = order[:1]
                queued['tracks'] = order[:2]
                if ownership=='operator':
                    queued['sourceById'][successor['id']] = 'operator'
                elif ownership=='pinned':
                    state['setPins'] = [successor['id']]
                elif ownership=='explicit cue':
                    queued['cueChoices'] = [{'trackId':successor['id'],'windowId':incumbent['id'],'reason':'Approved cue'}]
                elif ownership=='applied':
                    previously_applied = cp.complete_background_queue(state,order[:2],[],queued['reason'],1)
                    previously_applied['executionPlan']['applied'] = True
                    previously_applied['aiReview']['selections'][1]['provisionalCadence'] = True
                    state.update(**previously_applied,order=order[:2],setlist={'sourceById':{successor['id']:'planner'}})
                    queued.update(tracks=order,rollingTrackId=next_track['id'],sourceById={next_track['id']:'planner'})

                measured = [next_track] if ownership=='applied' else []
                _, prepared = session.fit_background_tracks(state,queued,queued['tracks'],measured,1)
                plan = prepared['executionPlan']
                self.assertEqual(plan['selections'][0]['id'],state['aiReview']['selections'][0]['candidateId'])
                choice = plan['selections'][1]
                self.assertEqual(choice['id'],preferred['id'] if ownership=='automatic' else incumbent['id'])
                if ownership!='automatic':
                    continue
                self.assertTrue(prepared['aiReview']['selections'][1]['provisionalCadence'])
                queued.update(tracks=order,rollingTrackId=next_track['id'],sourceById={next_track['id']:'planner'})
                state.update(**prepared,order=order[:2],index=1,setlist={'sourceById':{successor['id']:'planner'}})
                _, extended = session.fit_background_tracks(state,queued,order,[next_track],2)
                plan = extended['executionPlan']
                self.assertEqual(plan['selections'][1],choice)
                self.assertEqual(plan['tempoSchedule'][1]['durationBeats'],0)
                current = {'id':successor['id'],'bpm':120,'beatPosition':choice['entryBeat']+75}
                applied = {**extended,'index':1,'executionPlan':{**plan,'applied':True}}
                for fade in (8,16):
                    timing = copilot_commands.retime(applied,current,fade,entry_interval=60,actual_entry=choice)
                    self.assertAlmostEqual(timing['plannedEntryInterval'],60)

    def test_rolling_tail_scores_only_fades_the_replayed_outros_can_support(self):
        session = DJSession(threading.Lock())
        self.addCleanup(session.crate.close)
        # The independent beat-92 outro gives the beat-32 entrance an exact 30-second fit.
        exits = (80,92,96,112,128,144,160,176,336,384,416)
        for limit in ('maximum blend','measured span','unverified longer span','verified longer span'):
            with self.subTest(limit=limit):
                state,order,queued = self.rolling_tail_fixture(exits,16)
                tail = order[2]
                tail['title'] = "Say I Won't"
                for cue in tail['cueCandidates']:
                    if limit == 'measured span':
                        cue.update(endBeat=cue['exitBeat']+8, endSeconds=cue['exitSeconds']+4)
                    elif limit == 'unverified longer span' and cue['exitBeat']==416:
                        cue['replayVerified'] = False
                    elif limit == 'verified longer span' and cue['exitBeat']==80:
                        cue['maxBlendBeats'] = 16
                    else:
                        cue['maxBlendBeats'] = 8
                _,prepared = session.fit_background_tracks(state,queued,order[:3],[],2)
                plan = prepared['executionPlan']
                eight_only = limit != 'verified longer span'
                self.assertEqual(plan['selections'][2]['entryBeat'],32 if eight_only else 16)
                self.assertTrue(prepared['aiReview']['selections'][2]['provisionalCadence'])
                self.assertEqual(cp._verified_cadence_error(plan,2,tail['cueCandidates'],30,fade_beats=8),0 if eight_only else 2)
                self.assertEqual(cp._verified_cadence_error(plan,2,tail['cueCandidates'],30,fade_beats=16),float('inf') if eight_only else 2)

    def test_rolling_tail_only_reconsiders_the_exact_unprotected_provisional_cue(self):
        session = DJSession(threading.Lock())
        self.addCleanup(session.crate.close)
        for policy in ('automatic','protected','cued','pinned','locked','pending operator','operator','explicit',
                       'existing choice','stale executable cue','successor already known'):
            with self.subTest(policy=policy):
                state,order,queued = self.rolling_tail_fixture((64,80,96,128,160,272),0)
                tail = order[2]
                # A newly measured successor permits an eight-beat fade. The
                # original single-track publication had only its incumbent cue.
                tail['camelot'] = order[3]['camelot'] = None
                evidence = copy.deepcopy(tail['cueCandidates'])
                tail['cueCandidates'] = evidence[:1]
                _,partial = session.fit_background_tracks(state,queued,order[:3],[],2)
                self.assertTrue(partial['aiReview']['selections'][2]['provisionalCadence'])
                self.assertEqual(partial['executionPlan']['selections'][2]['entryBeat'],0)
                queued.update(tracks=order,rollingTrackId=order[3]['id'],
                              sourceById={order[3]['id']:'planner'})
                state.update(**partial,setlist={'sourceById':{tail['id']:'planner'}},queuedUpdate=queued)
                measured = [{**tail,'cueCandidates':evidence},order[3]]
                protected = 2
                if policy=='protected':
                    protected = 3
                elif policy=='cued':
                    state['index'] = 1
                elif policy=='pinned':
                    state['setPins'] = [tail['id']]
                elif policy=='locked':
                    state['setlist']['lockedIds'] = [tail['id']]
                elif policy=='pending operator':
                    queued['sourceById'][tail['id']] = 'operator'
                elif policy=='operator':
                    state['setlist']['sourceById'][tail['id']] = 'operator'
                elif policy=='explicit':
                    queued['cueChoices'] = [{'trackId':tail['id'],'windowId':'tail-0','reason':'Requested cue'}]
                elif policy=='existing choice':
                    partial['aiReview']['selections'][2].pop('provisionalCadence')
                elif policy=='stale executable cue':
                    partial['executionPlan']['selections'][2]['id']='different-cue'
                elif policy=='successor already known':
                    partial['executionPlan']['orderIds'].append(order[3]['id'])
                _,prepared = session.fit_background_tracks(state,queued,order,measured,protected)
                plan = prepared['executionPlan']
                self.assertEqual(plan['selections'][:2],partial['executionPlan']['selections'][:2])
                self.assertEqual(plan['tempoSchedule'][:2],partial['executionPlan']['tempoSchedule'][:2])
                self.assertNotIn('provisionalCadence',prepared['aiReview']['selections'][2])
                self.assertEqual(plan['selections'][2]['entryBeat'],16 if policy=='automatic' else 0)

    def test_rolling_tail_keeps_incumbent_when_no_verified_cue_fits(self):
        state,order,queued = self.rolling_tail_fixture((80,176,256),16,cadence=(60,30))
        session = DJSession(threading.Lock())
        self.addCleanup(session.crate.close)
        without_fit = cp.complete_background_queue(state,order[:3],[],queued['reason'],2)
        _,prepared = session.fit_background_tracks(state,queued,order[:3],[],2)
        self.assertEqual(prepared['executionPlan'],without_fit['executionPlan'])
        self.assertTrue(prepared['aiReview']['selections'][2]['provisionalCadence'])

    def test_limited_audio_needs_verified_sound_extent_and_native_marker_agreement(self):
        rows,report,_=fixture();t=report['tracks'][0]
        t['points']=[{'label':'realEnd','seconds':30}]
        for row in rows[60:]:row['rmsDb']=-120
        self.assertIn('30 seconds',cp.limited_audio(t,rows))
        t['points'][0]['seconds']=399
        self.assertIsNone(cp.limited_audio(t,rows))
        t['points'][0]['seconds']=30;rows[200]['rmsDb']=-15
        self.assertIsNone(cp.limited_audio(t,rows))
        t['duration']=30
        self.assertIsNone(cp.limited_audio(t,rows))

    def test_quiet_and_unstable_entries_are_excluded(self):
        rows,report,_=fixture();t=report['tracks'][0]
        for row in rows[:80]:row.update(rmsDb=-50,lowDb=-60,highDb=-65)
        p=cp.propose_offsets(t,rows,.2,155,155,30)
        self.assertTrue(p['offsets']);self.assertEqual(p['spanBeats'],64)
        self.assertTrue(all(.2+v*60/155>=40 for v in p['offsets']))
        for row in rows:row.update(rmsDb=-120)
        with self.assertRaisesRegex(ValueError,'no usable signal'):cp.propose_offsets(t,rows,.2,155,155,30)

    def test_timed_cue_policy_keeps_nearby_early_alternatives(self):
        rows, report, _ = fixture()
        track = report['tracks'][0]
        standard = cp.propose_offsets(track, rows, .2, 126, 126, 30)
        timed = cp.propose_offsets(track, rows, .2, 126, 126, 30, limit=10, timed=True)
        self.assertEqual(timed['offsets'][:7], list(range(0, 112, 16)))
        self.assertNotIn(16, standard['offsets'])
        self.assertLessEqual(len(timed['offsets']), 10)
        self.assertEqual(timed['spanBeats'], standard['spanBeats'])

    def test_native_readbacks_cannot_move_into_silence_or_outside_track(self):
        rows,report,_=fixture();t=report['tracks'][0];native=t['cueCandidates'][0]
        policy={'spanBeats':64,'blendBeats':32,'medianRmsDb':-14}
        for row in rows:row['rmsDb']=-60
        with self.assertRaises(ValueError):cp.candidate(t,rows,native,policy)
        with self.assertRaises(ValueError):cp.window_stats(rows,390,401)

    def test_receipt_digest_changes_require_preparation(self):
        _,report,_=fixture();t=report['tracks'][0]
        with patch('hyphy_engine.cue_planner.read_scan',return_value=({'features':[]},'changed')):
            with self.assertRaisesRegex(ValueError,'changed'):cp.measured_rows(t)

    def test_identity_staleness_and_overlap_guards(self):
        _,report,response=fixture();review=ai_mix.validate_plan(response,report,30)
        plan=cp.compile_plan(review,report,report['tracks'],30)
        self.assertFalse(plan['applied']);self.assertFalse(plan['transitions'][0]['tonalOverlap'])
        mutations=[lambda v:v.update(analysisFingerprint='stale'),
                   lambda v:v['selections'][0].update(candidateId='invented'),
                   lambda v:v['transitions'][0].update(blendBeats=64),
                   lambda v:v['transitions'][0].update(technique='short-handoff'),
                   lambda v:v['selections'].reverse()]
        for mutate in mutations:
            v=copy.deepcopy(review);mutate(v)
            with self.assertRaises(ValueError):cp.compile_plan(v,report,report['tracks'],30)
        with self.assertRaises(ValueError):cp.compile_plan(review,report,report['tracks'],60)
        with self.assertRaises(ValueError):cp.compile_plan(review,report,report['tracks'],30,'quick')

    def test_missed_candidate_has_no_arbitrary_later_fallback(self):
        _,report,_=fixture();cue=report['tracks'][0]['cueCandidates'][0]
        self.assertEqual(cp.execution_window(cue,80,32)['mixAtBeat'],128)
        with self.assertRaisesRegex(ValueError,'missed'):cp.execution_window(cue,126,32)

    def test_compatible_keys_do_not_override_unknown_lead_guard_or_rewrite_ai_response(self):
        _,report,response=fixture();response['transitions'][0]['technique']='bass-swap'
        review=ai_mix.validate_plan(response,report,30);original=copy.deepcopy(review)
        plan=cp.compile_plan(review,report,report['tracks'],30);recipe=plan['transitions'][0]
        self.assertEqual(review,original)
        self.assertEqual(recipe['modelReason'],review['transitions'][0]['reason'])
        self.assertEqual(recipe['leadPolicy'],'single-lead-v1')
        self.assertFalse(recipe['tonalOverlap']);self.assertIn('One lead at a time',recipe['executionAdjustment'])

    def test_hold_has_no_executable_cues(self):
        _,report,response=fixture();response.update(decision='hold',missingEvidence=['Poor cue coverage.'])
        with self.assertRaises(ValueError):ai_mix.validate_plan(response,report,30)
        response.update(selections=[],transitions=[])
        self.assertEqual(ai_mix.validate_plan(response,report,30)['decision'],'hold')

    def test_one_bounded_provider_request_and_no_implicit_application(self):
        _,report,response=fixture()
        opener=Mock(return_value=io.BytesIO(json.dumps({'status':'completed','output':[{'type':'message','content':[
            {'type':'output_text','text':json.dumps(response)}]}]}).encode()))
        with patch('hyphy_engine.ai_mix.api_key',return_value='sk-fixture-only') as key:
            with self.assertRaises(ValueError):ai_mix.plan(report,30,opener=opener)
            key.assert_not_called();opener.assert_not_called()
            result=ai_mix.plan(report,30,approved=True,opener=opener)
        opener.assert_called_once();self.assertFalse(result['appliedToPlayback'])
        body=json.loads(opener.call_args.args[0].data)
        self.assertFalse(body['store']);self.assertLess(len(opener.call_args.args[0].data),ai_mix.MAX_BODY)
        self.assertFalse(json.loads(body['input'])['audioIncluded'])
        # A mistyped hash or another track's cue must be impossible under the
        # schema sent to the model, not merely caught after a billed response.
        schema=body['text']['format']['schema']['properties']
        selection_options=schema['selections']['items']['anyOf']
        transition_options=schema['transitions']['items']['anyOf']
        def allowed(row,options,fields):
            return any(all(row[field] in option['properties'][field]['enum'] for field in fields) for option in options)
        for row in response['selections']:
            self.assertTrue(allowed(row,selection_options,('trackId','candidateId')))
        bad=copy.deepcopy(response['selections'][0]);bad['candidateId']=response['selections'][1]['candidateId']
        self.assertFalse(allowed(bad,selection_options,('trackId','candidateId')))
        for row in response['transitions']:
            self.assertTrue(allowed(row,transition_options,('fromId','toId')))
        for to_id in ('mistyped-recording',report['tracks'][2]['id']):
            bad={**response['transitions'][0],'toId':to_id}
            self.assertFalse(allowed(bad,transition_options,('fromId','toId')))
        self.assertEqual(json.loads(body['input'])['transitionPairs'],[
            {'fromId':a['id'],'toId':b['id']} for a,b in zip(report['tracks'],report['tracks'][1:])])

    def test_provider_failure_or_invalid_identity_does_not_retry(self):
        _,report,response=fixture()
        response['transitions'][0]['toId']='not-in-this-set'
        bad=json.dumps({'status':'completed','output':[{'type':'message','content':[
            {'type':'output_text','text':json.dumps(response)}]}]}).encode()
        openers=[Mock(return_value=io.BytesIO(bad)),
                 Mock(side_effect=HTTPError('private',429,'',{},io.BytesIO(b'{"error":{"code":"credit_balance_exhausted"}}')))]
        for opener in openers:
            with patch('hyphy_engine.ai_mix.api_key',return_value='sk-fixture-only'),self.assertRaises(ValueError):
                ai_mix.plan(report,30,approved=True,opener=opener)
            opener.assert_called_once()

    def test_missing_cue_schema_is_rejected_before_key_or_network(self):
        _,report,_=fixture();report['tracks'][0]['cueCandidates']=[]
        with patch('hyphy_engine.ai_mix.api_key') as key:
            opener=Mock()
            with self.assertRaisesRegex(ValueError,'no request was sent'):
                ai_mix.plan(report,30,approved=True,opener=opener)
            key.assert_not_called();opener.assert_not_called()

    def test_unapplied_or_changed_plan_cannot_start_transport(self):
        _,report,response=fixture();review=ai_mix.validate_plan(response,report,30)
        s=DJSession(threading.Lock());s.update(candidates=report['tracks'],order=report['tracks'],phase='ready',analysis=report,aiReview=review)
        with patch.object(s,'_launch') as launch:
            with self.assertRaisesRegex(ValueError,'Apply'):s.start()
            p=cp.compile_plan(review,report,report['tracks'],30);p.update(applied=True,id='changed');s.update(executionPlan=p)
            with self.assertRaisesRegex(ValueError,'changed'):s.start()
            launch.assert_not_called()

    def test_apply_requires_current_receipt_and_never_starts_audio(self):
        _,report,response=fixture();review=ai_mix.validate_plan(response,report,30)
        s=DJSession(threading.Lock());s.update(candidates=report['tracks'],order=report['tracks'],analysis=report,aiReview=review)
        peer=Mock();peer.status.return_value={'automix':False,'decks':[{'playing':False},{'playing':False}]}
        with patch.object(s,'_launch',side_effect=lambda f,p:f(peer)),patch.object(s,'prepare_deck') as prepare,patch.object(s,'send') as send,patch.object(s,'telemetry'),patch('hyphy_engine.cue_planner.verify_receipts') as verify:
            s.apply_plan();verify.assert_called_once();self.assertEqual(prepare.call_count,2)
            send.assert_called_once_with(peer,'crossfader 0%')
            self.assertTrue(s.snapshot()['executionPlan']['applied'])
            verify.side_effect=ValueError('changed');prepare.reset_mock();send.reset_mock()
            with self.assertRaises(ValueError):s.apply_plan()
            prepare.assert_not_called();send.assert_not_called()

if __name__=='__main__':unittest.main()
