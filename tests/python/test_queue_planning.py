"""Fresh starts, insertion and planning deadlines against disposable sessions."""

import threading
import unittest
from importlib.util import find_spec
from unittest.mock import Mock, patch

from hyphy_engine import dj_agent, dj_discovery, queue_planning
from hyphy_engine.agent_loop import Lookups
from hyphy_engine.catalog import RankedRecording
from hyphy_engine.hyphy_curator_refill import HyphyCuratorRefill
from hyphy_engine.rolling_queue import RollingQueue
from hyphy_engine.vdj_session import DJSession
from test_dj_agent import decision, settled


def track(identifier, key='8A', bpm=125):
    return {'id': identifier, 'title': identifier.upper(), 'bpm': bpm, 'camelot': key}


class QueuePlanningTests(unittest.TestCase):
    def setUp(self):
        self.session = DJSession(threading.Lock(), client_factory=Mock(side_effect=AssertionError('No native connection')))
        self.tracks = [track('a'), track('b', '4A'), track('c'), track('d'), track('x')]
        self.session.update(candidates=self.tracks)
        self.session.plan(['a', 'b', 'c', 'd'])

    def test_engine_inserts_between_compatible_neighbors_without_reordering(self):
        result = queue_planning.placement(self.session.snapshot(), 'x')
        self.assertEqual(result['ids'], ['a', 'b', 'c', 'x', 'd'])
        self.assertEqual((result['afterId'], result['beforeId']), ('c', 'd'))

    def test_locks_keep_absolute_positions_and_prepared_prefix_stays_in_place(self):
        self.session.update(index=0, active=True, phase='playing',
                            setlist={'allowReorder':True,'lockedIds':['d'],'sourceById':{}})
        result = queue_planning.placement(self.session.snapshot(), 'x')
        self.assertEqual(result['ids'], ['a', 'b', 'c', 'd', 'x'])

    def test_invalid_tempo_and_repeat_are_held(self):
        self.session.update(candidates=self.tracks + [track('far', bpm=200)])
        with self.assertRaisesRegex(ValueError, 'No safe slot'):
            queue_planning.placement(self.session.snapshot(), 'far')
        with self.assertRaisesRegex(ValueError, 'already'):
            queue_planning.placement(self.session.snapshot(), 'a')
        self.assertEqual([row['id'] for row in self.session.snapshot()['order']], ['a', 'b', 'c', 'd'])

    def test_quick_set_adopts_future_tracks_without_a_measured_plan(self):
        self.session.plan(['a', 'b'],mix_style='quick')
        self.session.update(index=0,active=True,phase='mixing')
        placement=queue_planning.placement(self.session.snapshot(),'x')
        staged=self.session.revise_queue(placement['ids'])
        self.assertEqual([t['id'] for t in staged['order']],['a','b'])
        self.assertEqual(staged['queuedUpdate']['status'],'ready')
        self.assertEqual(staged['queuedUpdate']['protectedIds'],['a','b'])
        with patch('hyphy_engine.cue_planner.verify_receipts',side_effect=AssertionError('No measured plan')):
            adopted,plan=self.session.adopt_queue(1)
        self.assertEqual([t['id'] for t in adopted],['a','b','x'])
        self.assertIsNone(plan)
        self.assertIsNone(self.session.snapshot()['queuedUpdate'])

    def test_quick_live_insertion_enforces_the_running_fixed_tempo(self):
        self.session.update(candidates=self.tracks+[track('far',bpm=150)])
        self.session.plan(['a','b'],mix_style='quick')
        self.session.update(index=1,active=True,phase='playing')
        with self.assertRaisesRegex(ValueError,'No safe slot'):
            queue_planning.placement(self.session.snapshot(),'far')
        self.assertIsNone(self.session.snapshot()['queuedUpdate'])

    def test_rolling_quick_set_appends_as_each_track_starts(self):
        self.session.plan(['a','b'],mix_style='quick')
        self.session.update(index=0,active=True,phase='playing',rollingQueue={'status':'ready'})
        roller=RollingQueue()
        roller.tick(self.session, 12)
        staged=self.session.snapshot()['queuedUpdate']
        self.assertEqual(staged['protectedIds'],['a','b'])
        self.assertEqual([t['id'] for t in staged['tracks']],['a','b','c'])
        self.session.adopt_queue(1)
        self.assertEqual(self.session.snapshot()['setlist']['sourceById']['c'],'planner')
        self.session.update(index=1)
        roller.tick(self.session, 12)
        staged=self.session.snapshot()['queuedUpdate']
        self.assertEqual(staged['protectedIds'],['a','b','c'])
        self.assertEqual([t['id'] for t in staged['tracks']],['a','b','c','d'])

    def test_rolling_queue_search_is_bounded_and_only_for_auto_playback(self):
        rows=[{**track('a'),'artist':'One Artist'},{**track('b'),'artist':'One Artist'},track('far',bpm=200)]
        self.session.update(candidates=rows)
        self.session.plan(['a','b'],mix_style='quick')
        self.session.update(index=0,active=True,phase='playing',rollingQueue={'status':'ready'})
        roller=RollingQueue()
        roller.tick(self.session, 3)
        self.assertIsNone(self.session.catalog_job)
        roller.tick(self.session, 12)
        self.assertEqual(self.session.catalog_job.terms,['One Artist'])
        self.assertTrue(self.session.catalog_job.rolling)
        self.session.catalog_job.done=True
        roller.tick(self.session, 12)
        self.assertEqual(self.session.snapshot()['rollingQueue']['status'],'held')
        self.session.update(phase='takeover')
        self.session.update(candidates=rows+[track('c')])
        roller.tick(self.session, 20)
        self.assertIsNone(self.session.snapshot()['queuedUpdate'])

    def test_rolling_search_can_use_related_house_with_no_explicit_style(self):
        discovery = dj_discovery.Discovery(clock=lambda: 1)
        discovery.feeds['deep house'] = {'observedAt': 1, 'source': 'Test chart', 'rows': [
            {'title': 'Related Recording', 'artist': 'Related Artist', 'percentile': 90},
        ]}
        order = [{**track('a'), 'artist': 'Opening Artist', 'genre': 'House'}]
        with patch('hyphy_engine.rolling_queue.DISCOVERY', discovery):
            for direction, expected in (('', 'Related Artist Related Recording'), ('House only', 'House')):
                with self.subTest(direction=direction):
                    roller = RollingQueue()
                    roller.searched.add('opening artist')
                    session = Mock()
                    self.assertTrue(roller.search(session, {'agentDirection':direction}, order, 'house', True))
                    self.assertEqual(session.discover_more.call_args.args, (expected,))

    def test_rolling_measured_set_uses_existing_background_verification(self):
        self.session.plan(['a','b'])
        self.session.update(index=0,active=True,phase='playing',rollingQueue={'status':'ready'},
                            executionPlan={'id':'plan','applied':True,'targetBpm':125})
        RollingQueue().tick(self.session, 22)
        staged=self.session.snapshot()['queuedUpdate']
        self.assertEqual(staged['protectedIds'],['a','b'])
        self.assertEqual(staged['status'],'needs-analysis')

    def test_rolling_replaces_only_its_failed_catalog_lookup_after_cleanup(self):
        self.session.plan(['a','b'])
        self.session.update(index=1,active=True,phase='playing',rollingQueue={'status':'ready'},
                            executionPlan={'id':'plan','applied':True,'targetBpm':125})
        roller=RollingQueue()
        roller.tick(self.session,30)
        pending=self.session.state['queuedUpdate']
        miss=pending['rollingTrackId']
        pending.update(status='blocked',error='Native Load acknowledgement unknown')
        roller.tick(self.session,30)
        self.assertEqual(self.session.snapshot()['queuedUpdate']['rollingTrackId'],miss)
        self.assertEqual(self.session.snapshot()['rollingQueue']['status'],'held')
        pending.update(catalogMissId=miss,error='Recording was not found before Load')
        self.session.update(rollingQueue={'status':'preparing'})
        roller.tick(self.session,30)
        replacement=self.session.snapshot()['queuedUpdate']
        self.assertNotEqual(replacement['rollingTrackId'],miss)
        self.assertEqual(replacement['protectedIds'],['a','b'])
        self.assertNotIn(miss,[item['id'] for item in replacement['tracks']])

    def test_timed_refill_starts_when_seven_upcoming_slots_remain(self):
        tracks = [track(chr(97+i)) for i in range(11)]
        self.session.update(candidates=tracks)
        self.session.plan([row['id'] for row in tracks[:9]])
        self.session.update(index=0, active=True, phase='playing', rollingQueue={'status':'ready'},
                            entryCadence=[60,30], executionPlan={'applied':True,'targetBpm':125})
        roller = RollingQueue()
        roller.live_matches.update(row['id'] for row in tracks)
        roller.tick(self.session, 35)
        self.assertIsNone(self.session.snapshot()['queuedUpdate'])
        self.session.update(index=1)
        roller.tick(self.session, 35)
        update = self.session.snapshot()['queuedUpdate']
        self.assertEqual(update['rollingTrackIds'], ['j', 'k'])
        self.assertEqual(update['protectedIds'], ['a', 'b', 'c'])

    def test_timed_refill_keeps_two_spares_busy_across_short_handoff_gaps(self):
        self.session.plan(['a', 'b', 'c'])
        self.session.update(index=0, active=True, phase='playing', rollingQueue={'status':'ready'},
                            entryCadence=[60,30], executionPlan={'applied':True,'targetBpm':125})
        roller = RollingQueue()
        roller.live_matches.update(row['id'] for row in self.tracks)

        roller.tick(self.session, 18)

        update = self.session.snapshot()['queuedUpdate']
        self.assertCountEqual(update['rollingTrackIds'], ['d', 'x'])
        self.assertEqual(update['protectedIds'], ['a', 'b'])
        self.assertEqual(update['status'], 'needs-analysis')

    def test_curator_sequence_stages_as_one_ordered_refill_without_local_reranking(self):
        tracks = [{**track(key), 'id': 'virtualdj:' + key * 64, 'genre': 'House', 'artist': f'Artist {key}',
                   'engine': {'selection_id': key * 64}} for key in 'abcd']
        ids = [row['id'] for row in tracks]
        self.session.update(candidates=tracks)
        self.session.plan(ids[:2])
        self.session.update(index=0, active=True, phase='playing', rollingQueue={'status': 'ready'},
                            entryCadence=[30, 60], executionPlan={'applied': True, 'targetBpm': 125})
        calls = []

        def ranker(order, pool, style, limit, constraints):
            calls.append((tuple(record.track_id for record in order), tuple(record.track_id for record in pool), limit))
            self.assertNotEqual(threading.current_thread(), threading.main_thread())
            return (RankedRecording(ids[3], ('Curator preferred this first.',)), RankedRecording(ids[2]))

        adapter = HyphyCuratorRefill(enabled=True, lookup=lambda *args, **kwargs: (), ranker=ranker)
        roller = RollingQueue(adapter)
        roller.live_matches.update(ids)
        with (patch('hyphy_engine.rolling_queue.rank_candidates', side_effect=AssertionError('local rerank')),
              patch.object(self.session, 'revise_queue', wraps=self.session.revise_queue) as stage):
            roller.tick(self.session, 35)
            self.assertIsNone(self.session.snapshot()['queuedUpdate'])
            adapter.ranking_future.result(timeout=2)
            roller.tick(self.session, 35)
        self.assertEqual(calls, [(tuple(ids[:2]), tuple(ids[2:]), 2)])
        self.assertEqual(stage.call_count, 1)
        staged = self.session.snapshot()['queuedUpdate']
        self.assertEqual([row['id'] for row in staged['tracks']], ids[:2] + [ids[3], ids[2]])
        self.assertEqual(staged['protectedIds'], ids[:2])
        self.assertEqual(staged['status'], 'needs-analysis')
        self.assertEqual([row['id'] for row in self.session.snapshot()['order']], ids[:2])

    def test_in_flight_curator_sequence_does_not_overwrite_operator_revision(self):
        tracks = [{**track(key), 'id': 'virtualdj:' + key * 64, 'genre': 'House', 'artist': f'Artist {key}',
                   'engine': {'selection_id': key * 64}} for key in 'abcd']
        ids = [row['id'] for row in tracks]
        self.session.update(candidates=tracks)
        self.session.plan(ids[:2])
        self.session.update(index=0, active=True, phase='playing', rollingQueue={'status': 'ready'},
                            executionPlan={'applied': True, 'targetBpm': 125})
        adapter = HyphyCuratorRefill(enabled=True, lookup=lambda *args, **kwargs: (),
                                     ranker=lambda *args: (RankedRecording(ids[3]),))
        roller = RollingQueue(adapter)
        roller.tick(self.session, 30)
        operator = self.session.revise_queue(ids[:3], reason='Operator selected C.', source='operator')['queuedUpdate']
        adapter.ranking_future.result(timeout=2)
        roller.tick(self.session, 30)
        self.assertEqual(self.session.snapshot()['queuedUpdate']['id'], operator['id'])
        self.assertEqual(self.session.snapshot()['queuedUpdate']['sourceById'], {ids[2]: 'operator'})

    @unittest.skipUnless(find_spec('hyphy_curator'), 'optional Hyphy Curator is not installed')
    def test_curator_reranks_after_no_write_on_a_native_tempo_rejection(self):
        tracks = [{**track(key), 'id': 'virtualdj:' + key * 64, 'genre': 'House', 'artist': f'Artist {key}',
                   'engine': {'selection_id': key * 64}} for key in 'abcd']
        tracks[2]['bpm'] = 127
        tracks[3]['camelot'] = '4B'
        ids = [row['id'] for row in tracks]
        self.session.update(candidates=tracks)
        self.session.plan(ids[:2], max_tempo_shift=1, mix_style='quick')
        self.session.update(index=1, active=True, phase='playing', rollingQueue={'status': 'ready'}, quickTargetBpm=125)
        adapter = HyphyCuratorRefill(enabled=True, lookup=lambda *args, **kwargs: ())
        roller = RollingQueue(adapter)
        with patch.object(self.session, 'revise_queue', wraps=self.session.revise_queue) as stage:
            roller.tick(self.session, 20)
            first_future = adapter.ranking_future
            self.assertEqual(first_future.result(timeout=2)[0].track_id, ids[2])
            roller.tick(self.session, 20)
            self.assertIsNone(self.session.snapshot()['queuedUpdate'])
            self.assertEqual(roller.declined_firsts, {ids[2]})

            roller.tick(self.session, 20)
            self.assertIsNot(adapter.ranking_future, first_future)
            self.assertEqual(adapter.ranking_future.result(timeout=2)[0].track_id, ids[3])
            roller.tick(self.session, 20)

        self.assertEqual([call.args[0] for call in stage.call_args_list], [ids[:3], ids[:2] + [ids[3]]])
        staged = self.session.snapshot()['queuedUpdate']
        self.assertEqual([row['id'] for row in staged['tracks']], ids[:2] + [ids[3]])
        self.assertEqual(staged['status'], 'ready')
        self.assertFalse(self.session.snapshot()['recordingAvailability'])

    def test_timed_queue_recovers_a_rejected_measured_fit_but_preserves_uncertain_load(self):
        self.session.plan(['a','b'])
        self.session.update(index=0, active=True, phase='playing', rollingQueue={'status':'ready'},
                            entryCadence=[60,30], executionPlan={'id':'plan','applied':True,'targetBpm':125})
        roller = RollingQueue()
        roller.tick(self.session, 20)
        pending = self.session.state['queuedUpdate']
        miss = pending['rollingTrackId']
        pending.update(status='blocked', error='Native load remains unconfirmed.')
        roller.tick(self.session, 20)
        self.assertEqual(self.session.state['queuedUpdate']['rollingTrackId'], miss)
        pending['measuredFitMissId'] = miss
        roller.tick(self.session, 20)
        self.assertNotEqual(self.session.state['queuedUpdate']['rollingTrackId'], miss)
        self.assertEqual(self.session.state['queuedUpdate']['protectedIds'], ['a','b'])

    def test_timed_refill_prefetches_catalog_while_a_spare_decodes(self):
        self.session.plan(['a','b'])
        self.session.update(index=0,active=True,phase='playing',rollingQueue={'status':'ready'},
                            entryCadence=[60,30],executionPlan={'applied':True,'targetBpm':125})
        roller = RollingQueue()
        roller.tick(self.session,20)
        queued = self.session.state['queuedUpdate']
        queued['status'] = 'analyzing'
        self.session.background_job = Mock(revision=queued['id'])
        self.session.background_job.navigation_idle.return_value = False

        roller.tick(self.session,30)
        self.assertIsNone(self.session.catalog_job)
        self.session.background_job.navigation_idle.return_value = True
        roller.tick(self.session,30)
        self.assertTrue(self.session.catalog_job.rolling)
        self.assertIs(self.session.state['queuedUpdate'],queued)
        self.assertEqual(self.session.snapshot()['rollingQueue']['status'],'preparing')

    def test_timed_queue_replaces_exact_failed_scan_in_parallel_batch(self):
        self.session.plan(['a','b'])
        self.session.update(index=0,active=True,phase='playing',rollingQueue={'status':'ready'},
                            entryCadence=[60,30],executionPlan={'applied':True,'targetBpm':125})
        roller=RollingQueue()
        roller.live_matches.update(t['id'] for t in self.tracks)
        roller.tick(self.session,35)
        pending=self.session.state['queuedUpdate']
        good,miss=pending['rollingTrackIds']
        pending.update(status='blocked',analysisMissId=miss,error='Exact recording grid did not settle')
        roller.tick(self.session,35)
        replacement=self.session.state['queuedUpdate']
        ids=[track['id'] for track in replacement['tracks']]
        self.assertEqual(ids[:2],['a','b'])
        self.assertIn(good,ids)
        self.assertNotIn(miss,ids)
        self.assertNotIn('analysisMissId',replacement)

    def test_timed_queue_prepares_explicit_opening_tail_in_order(self):
        self.session.plan(['a','b'])
        self.session.update(index=0, active=True, phase='playing', rollingQueue={'status':'ready'},
                            timedContinuation=[self.tracks[-1], self.tracks[-2]],
                            entryCadence=[60,30], executionPlan={'id':'plan','applied':True,'targetBpm':125})
        RollingQueue().tick(self.session, 20)
        state = self.session.snapshot()
        self.assertEqual([row['id'] for row in state['queuedUpdate']['tracks']], ['a','b','x'])
        self.assertEqual([row['id'] for row in state['timedContinuation']], ['d'])

    def test_timed_queue_commits_the_measured_prefix_and_keeps_its_preparation_owner(self):
        self.session.plan(['a','b'])
        original = self.session.snapshot()['order']
        self.session.update(index=0, active=True, phase='playing', rollingQueue={'status':'ready'},
                            entryCadence=[60,30], executionPlan={'id':'plan','applied':True,'targetBpm':125})
        roller = RollingQueue()
        roller.live_matches.update(t['id'] for t in self.tracks)
        roller.tick(self.session, 30)
        queued = self.session.state['queuedUpdate']
        first, second = queued['tracks'][-2:]
        queued['status'] = 'analyzing'
        job = Mock(revision=queued['id'], result=[first])
        self.session.background_job = job
        prepared = {'analysis': {}, 'executionPlan': {'id':'verified-plan','transitions':[]}}
        with patch.object(self.session, 'fit_background_tracks', return_value=(original+[first], prepared)), \
                patch('hyphy_engine.cue_planner.verify_receipts'):
            self.session.publish_prepared_prefix(job)
            order, plan = self.session.adopt_queue(0)
        self.assertEqual([t['id'] for t in order], ['a','b',first['id']])
        self.assertTrue(plan['applied'])
        self.assertIs(self.session.background_job, job)
        pending = self.session.state['queuedUpdate']
        self.assertEqual(pending['id'], queued['id'])
        self.assertEqual(pending['status'], 'analyzing')
        self.assertEqual(pending['tracks'][-1]['id'], second['id'])
        self.assertEqual(pending['rollingTrackId'], second['id'])
        self.assertNotIn('rollingTrackIds', pending)
        job.done = True
        job.error = None
        job.result = [first, second]
        job.cache = {}
        job.snapshot.return_value = {'message':'Both tracks have measured cues.'}
        with patch.object(self.session, 'fit_background_tracks', side_effect=ValueError('No protected tempo route')):
            self.session.service_background(Mock(), 24)
        self.assertEqual(self.session.state['queuedUpdate']['measuredFitMissId'], second['id'])
        self.assertEqual([track['id'] for track in self.session.state['order']], ['a','b',first['id']])

    def test_agent_requests_insertion_and_executor_stages_existing_order(self):
        self.session.update(index=0, active=True, phase='playing',
                            executionPlan={'id':'plan','applied':True,'targetBpm':125})
        agent = dj_agent.DJAgent(self.session, evaluator=Mock(return_value=(
            {**decision(), 'trackInsertion': {'trackId':'x'}}, {})))
        agent.message('Please fit X into this set', message_id='insert', approved=True)
        settled(agent)
        state = self.session.snapshot()
        self.assertEqual([row['id'] for row in state['order']], ['a','b','c','d'])
        self.assertEqual([row['id'] for row in state['queuedUpdate']['tracks']], ['a','b','c','x','d'])
        self.assertEqual(state['queuedUpdate']['status'], 'needs-analysis')
        self.assertEqual(state['queuedUpdate']['protectedIds'], ['a','b'])

    def test_fresh_start_rotates_recent_openers_and_starts_new_order(self):
        old_session = self.session.snapshot()['id']
        played = []
        self.session.start = Mock(side_effect=lambda **_: played.append([t['id'] for t in self.session.snapshot()['order']]))
        agent = dj_agent.DJAgent(self.session, evaluator=Mock(return_value=(decision(['a','b','c','d']), {})))
        agent.message('Start a fresh queue', message_id='fresh', approved=True)
        settled(agent)
        self.assertNotEqual(self.session.snapshot()['id'], old_session)
        agent.tick(force=True)
        self.assertEqual(played, [['c','d','a','b']])
        self.assertEqual(agent.evaluator.call_args.args[0]['music']['recentOpeningIds'], ['a','b'])

    def test_fresh_start_requires_approval_and_preserves_playing_session(self):
        agent = dj_agent.DJAgent(self.session, evaluator=Mock())
        session_id = self.session.snapshot()['id']
        with self.assertRaisesRegex(ValueError, 'Approve'):
            agent.message('Start a fresh queue', message_id='fresh')
        self.session.update(active=True, phase='playing', index=0)
        with self.assertRaisesRegex(ValueError, 'Pause playback'):
            agent.message('Start a fresh queue', message_id='fresh', approved=True)
        self.assertEqual(self.session.snapshot()['id'], session_id)
        agent.evaluator.assert_not_called()

    def test_idle_voice_play_builds_new_queue_without_replenishing_talk_budget(self):
        from hyphy_engine import playback_requests
        old=self.session.snapshot()['id']
        self.session.start=Mock()
        provider=Mock(return_value=({**decision(['c','d']), 'reply':'Opening pair selected.'}, {}))
        agent=dj_agent.DJAgent(self.session, evaluator=provider)
        agent.enable(True,seconds=120,requests=6)
        self.session.discover_more=Mock(side_effect=lambda _: self.session.update(
            phase='discovering',catalogSearch={'status':'searching'}))
        deadline=agent.deadline
        result=agent.message('Play Daft Punk',source='voice',message_id='voice-fresh',approved=True)
        self.session.discover_more.assert_called_once_with('daft punk')
        self.assertEqual(result['status'],'searching')
        provider.assert_not_called()
        self.session.update(phase='catalog-ready',catalogSearch={'status':'complete','matched':2})
        agent.tick(force=True)
        settled(agent)
        provider.assert_called_once()
        self.assertEqual(provider.call_args.args[0]['reason'],'choose from catalog results')
        self.assertNotEqual(self.session.snapshot()['id'],old)
        self.assertEqual(agent.state['messages'][0]['queueMode'],'fresh-start')
        self.assertTrue(agent.playback_request['freshQueue'])
        self.assertEqual(agent.deadline,deadline)
        self.assertLessEqual(agent.remaining,6)
        self.assertFalse(playback_requests.fresh_voice_request('Play the current queue',self.session.snapshot()))
        self.assertFalse(playback_requests.fresh_voice_request('Play Daft Punk',{'telemetry':{'decks':[{'playing':True}]}}))

    def test_runway_uses_fresh_clock_and_verified_cues(self):
        state = self.session.snapshot()
        state.update(index=0, active=True, phase='playing', timing={'mixAtBeat':32},
                     executionPlan={'applied':True,'targetBpm':120,'selections':[
                        {'trackId':row['id'],'entryBeat':0,'exitBeat':32,'replayVerified':True}
                        for row in state['order']
                     ]}, telemetry={'sampledAt':100,'decks':[
                        {'id':'a','playing':True,'beatPosition':12,'bpm':120}
                     ]})
        self.assertEqual(queue_planning.runway(state, 101), 57)
        self.assertIsNone(queue_planning.runway(state, 104))
        state['executionPlan']['selections'][1]['replayVerified'] = False
        self.assertIsNone(queue_planning.runway(state, 101))

    def test_voice_artist_start_rolls_the_queue_unless_the_request_is_finite(self):
        agent=dj_agent.DJAgent(self.session, evaluator=Mock())
        self.session.start=Mock()
        state=self.session.snapshot()
        request={'status':'preparing','source':'voice','sessionId':state['id'],
                 'revision':agent.state['revision'],'orderIds':[t['id'] for t in state['order']],
                 'expiresAt':agent.clock()+60,'fastOpeningQuery':'daft punk'}
        for scope in (None,'finite'):
            with self.subTest(scope=scope):
                agent.playback_request={**request,'scope':scope}
                self.session.start.reset_mock()
                self.assertTrue(agent.advance_playback())
                self.assertEqual(self.session.start.call_args.kwargs.get('rolling_queue',False),scope is None)

    def test_voice_title_by_artist_starts_that_recording_with_a_distinct_followup(self):
        self.session.start=Mock()
        self.session.discover_more=Mock(side_effect=lambda _:self.session.update(
            phase='discovering',catalogSearch={'status':'searching'}))
        evaluator=Mock(side_effect=AssertionError('Exact live matches should start without a planning call'))
        agent=dj_agent.DJAgent(self.session,evaluator=evaluator)
        agent.enable(True,seconds=120,requests=5)
        agent.message('Play Around the World by Daft Punk',source='voice',message_id='title-by-artist',approved=True)
        search='around the world by daft punk; daft punk'
        self.session.discover_more.assert_called_once_with(search)
        candidates=[{**track('cover'),'title':'Around the World','artist':'Cover Artist'},
                    {**track('requested'),'title':'Around the World','artist':'Daft Punk'},
                    {**track('remix',bpm=125.2),'title':'Around the World','artist':'Daft Punk'},
                    {**track('next',bpm=126),'title':'Digital Love','artist':'Daft Punk'}]
        self.session.update(candidates=candidates,phase='catalog-ready',catalogSearch={
            'status':'complete','query':search,'foundIds':[item['id'] for item in candidates]})
        agent.tick(force=True)
        self.assertEqual([item['id'] for item in self.session.snapshot()['order']],['requested','next'])
        self.session.start.assert_called_once_with(initialize_mixer=True,immediate=True,rolling_queue=True)
        evaluator.assert_not_called()

    def test_next_track_prefers_a_verified_cue_between_key_matches(self):
        rows = [track('out'), track('close'), track('ready', bpm=126)]
        book = Lookups({'executionPlan':{'selections':[{'trackId':'ready','replayVerified':True}]}}, rows)
        request = {'afterId':'out','limit':2}
        result = book.suggest(request)
        baseline = book.suggest(request, prefer_prepared=False)
        self.assertEqual([row['id'] for row in result['matches']], ['ready','close'])
        self.assertEqual([row['id'] for row in baseline['matches']], ['close','ready'])

    def test_live_deadline_prevents_dispatch(self):
        times = iter([0, 41])
        with patch.object(dj_agent.ai_mix, 'api_key', return_value='fixture'), \
             patch.object(dj_agent, 'provider_call') as send, \
             patch.object(dj_agent, 'planning_request', return_value=(b'final', {})):
            with self.assertRaises(dj_agent.PlanningDeadline):
                dj_agent.evaluate({}, clock=lambda: next(times), time_budget=40)
        send.assert_not_called()

    def test_configured_model_cannot_exceed_existing_approval(self):
        env = {'HYPHY_ENGINE_PLANNER_MODEL':'fixture-model',
               'HYPHY_ENGINE_PLANNER_INPUT_USD_PER_MILLION':'0.25',
               'HYPHY_ENGINE_PLANNER_OUTPUT_USD_PER_MILLION':'5'}
        with patch.dict('os.environ',env), patch.object(dj_agent.ai_mix,'api_key',return_value='fixture'), \
             patch.object(dj_agent,'provider_call') as provider:
            with self.assertRaisesRegex(ValueError,'pricing needs verification'):
                dj_agent.evaluate({'typedTurn':True})
        provider.assert_not_called()

    def test_profile_scoped_track_preference_appears_in_planning_and_can_be_cleared(self):
        evaluator = Mock(return_value=(decision(), {}))
        agent = dj_agent.DJAgent(self.session, evaluator=evaluator)
        agent.profile_context = lambda: {'id':'resident'}
        agent.record_track_feedback('x', 'avoid', 'Save that for the late set')
        agent.message('Recheck this queue', message_id='first', approved=True)
        settled(agent)
        row = next(row for row in evaluator.call_args.args[0]['music']['catalog'] if row['id']=='x')
        self.assertEqual(row['operatorPreference'], 'avoid')
        agent.profile_context = lambda: {'id':'guest'}
        agent.message('Recheck this queue', message_id='second', approved=True)
        settled(agent)
        row = next(row for row in evaluator.call_args.args[0]['music']['catalog'] if row['id']=='x')
        self.assertNotIn('operatorPreference', row)
        agent.profile_context = lambda: {'id':'resident'}
        self.assertEqual(agent.record_track_feedback('x', 'clear')['trackFeedback'], [])

    def test_fresh_start_keeps_the_operator_opening_choice_after_clarification(self):
        self.session.start = Mock()
        clarify = {**decision(), 'sessionScope':{'mode':'clarify','message':'Which opening track?'}}
        selected = {**decision(['a','b','c','d']), 'sessionScope':{'mode':'finite','message':'Opening with A.'}}
        agent = dj_agent.DJAgent(self.session, evaluator=Mock(side_effect=[(clarify,{}),(selected,{})]))
        agent.message('Start a fresh queue', message_id='fresh', approved=True)
        settled(agent)
        self.assertEqual(agent.playback_request['status'], 'clarifying')
        agent.message('Open with A', message_id='opener', approved=True)
        settled(agent)
        agent.tick(force=True)
        self.assertEqual([row['id'] for row in self.session.snapshot()['order']], ['a','b','c','d'])
        self.session.start.assert_called_once()
