"""Synthetic crate and queue checks; no native DJ or provider requests."""
import copy
import threading
import time
import unittest
from unittest.mock import Mock, patch
from hyphy_engine.background_analysis import BackgroundAnalysis
from hyphy_engine.catalog import locator_digest, recording_id
from hyphy_engine.dj_bridge import BridgeDeadlineReached, BridgeError
from hyphy_engine.playback import PlaybackReadTimeout
from hyphy_engine.preparation_pool import PreparationPool
from hyphy_engine.vdj_discovery import CatalogSearch, timed_catalog_scope
from hyphy_engine.vdj_session import DJSession, NativeStreamRejected, TrackMetadataChanged
from test_cue_planner import fixture
from hyphy_engine import ai_mix
from hyphy_engine import cue_planner


class DiscoveryTests(unittest.TestCase):
    def test_ordinary_related_prefetch_continues_after_row_timeout_but_yields_at_deadline(self):
        session = DJSession(threading.Lock())
        job = CatalogSearch(session, ['Related Artist'], '', '', 110, 130)
        job.related_prefetch = True
        job.phase = 'read'
        client = Mock()
        with (patch.object(session.catalog,'folder',return_value={'id':'folder'}),
              patch.object(session.catalog,'selected',side_effect=[
                  PlaybackReadTimeout('No OSC response'), BridgeDeadlineReached('Slice ended'),
              ]),
              patch.object(session.catalog,'advance') as advance):
            job.step(client)
            advance.assert_called_once_with(client,1,send=session.send)
            self.assertFalse(job.done)
            self.assertEqual(job.examined,1)
            with self.assertRaises(BridgeDeadlineReached):
                job.step(client)
            advance.assert_called_once()
            self.assertEqual(job.examined,1)
        self.assertFalse(job.seen)

    def test_rolling_catalog_receipt_separates_existing_matches_from_rejected_rows(self):
        session = DJSession(threading.Lock())
        session.update(active=True,phase='playing',startedAt=1,rollingQueue={'status':'searching'})
        job = CatalogSearch(session, ['Hayden James','Unstarted Query'], '', '', 120, 130, clock=lambda:1)
        job.rolling = job.reuse_matches = True
        job.target = 1
        job.folder = {'id':'folder'}
        job.deadline = 30
        job.rolling_accepts = lambda row: row.get('genre') == 'House'
        base = {'id':'row', 'title':'Example', 'artist':'Hayden James', 'bpm':126}
        tracks = [{**base,'id':'wrong-genre','genre':'Mainstage'},
                  {**base,'id':'wrong-tempo','bpm':139,'genre':'House'},
                  {**base,'id':'known-match','genre':'House'}]
        selected = [{'id':row['id'],'artist':row['artist'],'metadata':row} for row in tracks]
        with (patch.object(session.catalog,'folder',return_value=job.folder),
              patch.object(session.catalog,'selected',side_effect=selected),
              patch.object(session.catalog,'search') as search,
              patch.object(session.catalog,'reset'),
              patch.object(session.catalog,'advance'),
              patch.object(session,'remember_record',return_value=(None,False))):
            job.step(None)
            job.ready_at = 1
            job.step(None)
            for _ in tracks:
                job.step(None)
        self.assertTrue(job.done)
        self.assertEqual([call.args[1] for call in search.call_args_list],['Hayden James'])
        receipt = session.snapshot()['events'][-1]
        self.assertEqual(receipt['nativeLookup'],{'queriesRun':1,'rowsRead':3,
                         'eligibleRows':1,'newCandidates':0,'rejections':{'selectionPolicy':1,'tempo':1}})
        self.assertIn('1 eligible recording, 0 new candidates.',receipt['text'])

    def test_hyphy_curator_search_only_keeps_the_matching_native_recording(self):
        session = DJSession(threading.Lock())
        now = [0.0]
        job = CatalogSearch(session, ['Daft Punk Give Life Back to Music'], '', '', 110, 130, clock=lambda: now[0])
        job.set_rolling_seed('Daft Punk', 'Give Life Back to Music', version='10th Anniversary', exact_credits=True,
                             linked_provider_reference=('apple-music', '20'),
                             public_reference=('itunes-store', '20'))
        base = {'title': 'Give Life Back to Music', 'artist': 'Daft Punk', 'remix': '10th Anniversary', 'bpm': 122}
        variants = [
            {'catalog': {'provider': 'apple-music', 'track_id': '10'}},
            {'catalog': {'provider': 'apple-music', 'track_id': '20'}, 'artist': 'Daft Punk & Other'},
            {'catalog': {'provider': 'apple-music', 'track_id': '20'}, 'remix': 'Original Mix', 'duration':265.866},
            {'catalog': {'provider': 'apple-music', 'track_id': '20'}, 'duration':275.386},
            {'catalog': {'provider': 'beatport', 'track_id': '20'}},
            {'catalog': {'provider': None, 'track_id': None}, 'duration':275.386},
        ]
        rows = [{'id': str(i), 'artist': variant.get('artist', 'Daft Punk'),
                 'metadata': {**base, **variant, 'id': str(i)}} for i, variant in enumerate(variants)]
        with (patch('hyphy_engine.vdj_catalog.folder_state', return_value={'id': 'folder'}),
              patch('hyphy_engine.vdj_catalog.selection', side_effect=rows),
              patch.object(session, 'send')):
            job.step(None)
            now[0] = 2.0
            job.step(None)
            for _ in rows:
                job.step(None)
        self.assertEqual(job.seen, {'3'})
        self.assertEqual(job.resolved_references, {'3': ('itunes-store', '20')})
        self.assertEqual(session.snapshot()['order'], [])
        unlinked = CatalogSearch(session, ['Daft Punk'], 'Daft Punk', '', 110, 130)
        self.assertTrue(all(unlinked.matches_rolling_seed(row['metadata']) for row in rows))

    def test_paused_search_refreshes_deck_observation_without_transport(self):
        s=DJSession(threading.Lock());s.update(order=[{'id':'keep'}],telemetry={'sampledAt':0})
        job=Mock();job.done=False
        def finish(client): job.done=True;s.update(catalogSearch={'status':'complete','message':'Search complete.'})
        job.step.side_effect=finish
        with patch('hyphy_engine.vdj_session.CatalogSearch',return_value=job),patch.object(s,'_launch') as launch,patch.object(s,'telemetry') as observe,patch.object(s,'send') as send:
            s.discover_more('Requested artist')
            launch.call_args.args[0]('native-client')
            observe.assert_called_once_with('native-client');send.assert_not_called()
        self.assertEqual(s.snapshot()['order'],[{'id':'keep'}])

    def test_only_explicit_catalog_search_adopts_a_new_source(self):
        for explicit in (False,True):
            s=DJSession(threading.Lock());s.folder={'id':'old'};s.update(order=[{'id':'keep'}])
            job=CatalogSearch(s,['Artist'],'','',40,300,recheck_missing=explicit)
            with patch('hyphy_engine.vdj_catalog.folder_state',return_value={'id':'new'}),patch.object(s,'send'):
                if explicit:
                    job.step(None);self.assertEqual(s.folder['id'],'new')
                    self.assertEqual(s.snapshot()['order'],[{'id':'keep'}])
                else:
                    with self.assertRaisesRegex(BridgeError,'folder changed'):job.step(None)
                    self.assertEqual(s.folder['id'],'old')

    def test_public_search_progress_retains_names_tempo_and_actual_read_count(self):
        s=DJSession(threading.Lock());now=[0.0]
        job=CatalogSearch(s,['John Summit','Dom Dolla'],'John Summit; Dom Dolla','Tech House',124,128,clock=lambda:now[0])
        row={'id':'one','artist':'John Summit','metadata':{'id':'one','title':'Test title','artist':'John Summit','genre':'Tech House','bpm':126}}
        with patch('hyphy_engine.vdj_catalog.folder_state',return_value={'id':'folder'}),patch('hyphy_engine.vdj_catalog.selection',return_value=row),patch.object(s,'send'):
            job.step(None);state=s.snapshot()['catalogSearch']
            self.assertEqual(state['term'],'John Summit');self.assertEqual(state['examined'],0)
            self.assertEqual(state['filters'],{'artist':'John Summit; Dom Dolla','genre':'Tech House','bpmMin':124,'bpmMax':128})
            now[0]=2;job.step(None);job.step(None)
            state=s.snapshot()['catalogSearch'];self.assertEqual((state['examined'],state['added']),(1,1))
            self.assertEqual(state['foundIds'],['one'])
            # Reading an existing row is progress, never another found track.
            job.step(None);state=s.snapshot()['catalogSearch'];self.assertEqual((state['examined'],state['added']),(2,1))
            self.assertEqual(state['foundIds'],['one'])
            self.assertEqual(s.snapshot()['order'],[])

    def test_opening_search_keeps_old_finds_and_commits_after_three_new_recordings(self):
        s=DJSession(threading.Lock());s.update(candidates=[{'id':'old','title':'Old','artist':'Original'}])
        now=[0.0];job=CatalogSearch(s,['Reference one','Reference two'],'','House',120,130,clock=lambda:now[0])
        rows=iter({'id':str(i),'artist':'Fixture','metadata':{'id':str(i),'title':f'Track {i}',
            'artist':'Fixture','genre':'House','bpm':125}} for i in range(20))
        with patch('hyphy_engine.vdj_catalog.folder_state',return_value={'id':'folder'}),patch('hyphy_engine.vdj_catalog.selection',side_effect=lambda *a:next(rows)),patch.object(s,'send') as send:
            for _ in range(20):
                job.step(None);now[0]+=.8
                if job.done:break
            self.assertTrue(job.done);self.assertEqual(job.added,3)
            self.assertEqual([t['id'] for t in s.snapshot()['candidates']],['old','0','1','2'])
            self.assertEqual(s.snapshot()['order'],[])
            self.assertTrue(all(v.args[1].startswith(('search ','browser_')) for v in send.call_args_list))
            self.assertIn('Reference two',s.positions['2']['query'])

    def test_empty_search_has_a_short_deadline_and_partial_finds_survive(self):
        s=DJSession(threading.Lock());now=[0.0];job=CatalogSearch(s,['Missing'],'','',100,130,clock=lambda:now[0])
        with patch('hyphy_engine.vdj_catalog.folder_state',return_value={'id':'folder'}),patch.object(s,'send'):
            job.step(None);now[0]=26;job.step(None)
        self.assertTrue(job.done);self.assertIn('Keeping',s.snapshot()['catalogSearch']['message'])

    def test_playback_search_shares_worker_and_yields_before_transition(self):
        s=DJSession(threading.Lock());s.update(active=True,phase='playing',order=[{'id':'a'}])
        with patch.object(s,'_launch') as launch:
            s.discover_more('Some reference');launch.assert_not_called()
        job=s.catalog_job
        with patch.object(job,'step') as step:
            s.service_catalog(None,15.9);step.assert_not_called()
            s.service_catalog(None,20);step.assert_called_once()
            step.side_effect=BridgeError('Synthetic unavailable catalog')
            s.service_catalog(None,20)
        self.assertEqual(s.snapshot()['phase'],'playing')
        self.assertEqual(s.snapshot()['catalogSearch']['status'],'error')
        self.assertTrue(job.done)

    def test_preload_invalidates_search_cursor_without_losing_results(self):
        s=DJSession(threading.Lock());job=CatalogSearch(s,['Reference'],'','',40,300)
        job.phase='read';job.position=7;job.added=2;job.resume_search()
        self.assertEqual((job.phase,job.position,job.added),('begin',0,2))

    def test_timed_search_only_shares_a_spare_scan_after_exact_load(self):
        s = DJSession(threading.Lock())
        s.update(active=True,phase='playing',entryCadence=[60,30],rollingQueue={'status':'searching'})
        s.catalog_job = Mock(done=False,rolling=True)
        s.background_job = Mock()
        s.background_job.navigation_idle.return_value = False

        s.service_catalog(None,40)
        s.catalog_job.step.assert_not_called()
        s.background_job.navigation_idle.return_value = True
        s.service_catalog(None,17)
        s.catalog_job.step.assert_not_called()
        s.service_catalog(None,20)
        s.catalog_job.step.assert_called_once_with(None)
        s.update(rollingQueue=None)
        s.service_catalog(None,40)
        s.catalog_job.step.assert_called_once()
        s.catalog_job.finish.assert_called_once()
        s.catalog_job.rolling = False
        s.service_catalog(None,40)
        s.catalog_job.step.assert_called_once()

    def test_ordinary_rolling_catalog_rechecks_lease_during_native_reads(self):
        from hyphy_engine.dj_agent import DJAgent

        for boundary in ('folder','row'):
            with self.subTest(boundary=boundary):
                session = DJSession(threading.Lock())
                session.update(active=True,phase='playing',startedAt=10,rollingQueue={'status':'searching'})
                job = CatalogSearch(session,['Artist'],'','',40,300,clock=lambda:2)
                job.rolling = True
                job.phase = 'read'
                job.folder = {'id':'folder'}
                session.catalog_job = job
                agent = DJAgent(session,evaluator=Mock())
                agent.playback_request={'status':'playing','sessionId':session.state['id'],'scope':'ongoing'}

                def revoke():
                    message = 'Play those two and end the set'
                    agent.accept_session_scope({'sessionScope':{'mode':'finite','message':message},
                                                'trackIds':['0','1'],'search':None},
                                               agent.state['revision'],session.snapshot(),
                                               {'reason':'operator message','operatorRequest':{'text':message,'source':'voice'}})
                    self.assertIsNone(session.state['rollingQueue'])

                def folder(_client):
                    if boundary=='folder':revoke()
                    return {'id':'folder'}

                def selected(*_args):
                    revoke()
                    return {'id':'stale','artist':'Artist','metadata':{'id':'stale','title':'Stale','bpm':120}}

                with (patch('hyphy_engine.vdj_catalog.folder_state',side_effect=folder),
                      patch('hyphy_engine.vdj_catalog.selection',side_effect=selected) as select,
                      patch.object(session,'send') as send):
                    session.service_catalog(None,40)
                self.assertEqual(select.call_count,1 if boundary=='row' else 0)
                self.assertEqual(session.state['candidates'],[])
                self.assertEqual(job.examined,0)
                self.assertTrue(job.done)
                self.assertEqual(session.state['catalogSearch']['status'],'complete')
                send.assert_not_called()


class QueueRevisionTests(unittest.TestCase):
    def prepared(self):
        _,report,response=fixture();review=ai_mix.validate_plan(response,report,30)
        plan=cue_planner.compile_plan(review,report,report['tracks'],30);plan['applied']=True
        s=DJSession(threading.Lock());s.update(candidates=copy.deepcopy(report['tracks']),order=copy.deepcopy(report['tracks']),
            analysis=report,aiReview=review,executionPlan=plan,active=True,phase='playing',index=0)
        return s,plan

    def transitions(self,ids):
        return [{'fromId':a,'toId':b,'technique':'short-handoff','blendBeats':8,'reason':'A shorter restrained lead handoff.'}
                for a,b in zip(ids,ids[1:])]

    def test_rejected_preload_refits_the_measured_tail_without_touching_transport(self):
        s,original = self.prepared()
        s.update(index=1,entryCadence=[60,30],rollingQueue={'status':'preparing'},
                 queuedUpdate={'rollingTrackId':'future','tracks':s.state['order']})
        with patch('hyphy_engine.cue_planner.verify_receipts'),patch.object(s,'send') as send:
            order,plan = s.substitute_rejected_preload(2)
        self.assertEqual([row['id'] for row in order],['0','1','3'])
        self.assertEqual(plan['selections'][:2],original['selections'][:2])
        self.assertEqual(plan['orderIds'],['0','1','3'])
        self.assertTrue(plan['applied'])
        self.assertEqual(s.state['index'],1)
        self.assertIsNone(s.state['queuedUpdate'])
        send.assert_not_called()

    def test_ordinary_rolling_skips_only_the_exact_rejected_automatic_stream(self):
        s,original,_ = self.changed_preload()
        s.update(entryCadence=None, rollingQueue={'status':'ready'})
        s.state['telemetry']['decks'][0].update(loaded=False,id=None)
        with (patch('hyphy_engine.cue_planner.verify_receipts'), patch.object(s,'send') as send,
              patch.object(s.availability,'record') as record):
            order,plan=s.substitute_rejected_preload(2)
        self.assertEqual([row['id'] for row in order],['0','1','3'])
        self.assertEqual(plan['selections'][:2],original['selections'][:2])
        self.assertEqual(record.call_args.args[:2],('2','native-stream-rejected'))
        send.assert_not_called()

    def test_ordinary_rolling_does_not_skip_a_rejected_stream_after_deck_change(self):
        s,_,_ = self.changed_preload()
        s.update(entryCadence=None, rollingQueue={'status':'ready'})
        s.state['telemetry']['decks'][0].update(loaded=True,id='another')
        with self.assertRaises(NativeStreamRejected):
            s.substitute_rejected_preload(2)
        self.assertIsNone(s.availability.blocked('2'))
        self.assertEqual(len(s.state['order']),4)

    def test_rejected_preload_keeps_operator_queue_intact(self):
        s,_ = self.prepared()
        pending = {'tracks':s.state['order']}
        s.update(index=1,entryCadence=[60,30],rollingQueue={'status':'preparing'},queuedUpdate=pending)
        with self.assertRaises(NativeStreamRejected):
            s.substitute_rejected_preload(2)
        self.assertIs(s.state['queuedUpdate'],pending)
        self.assertEqual([row['id'] for row in s.state['order']],['0','1','2','3'])

    def changed_preload(self):
        s,plan = self.prepared()
        order = s.state['order']
        order[2].update(bpm=128.2051239013672, key='A major', camelot='11B')
        changed = TrackMetadataChanged({**order[2], 'bpm':126.76056671142578, 'key':'B-flat major',
                                        'camelot':'6B', 'engineChecked':True})
        s.state['setlist']['sourceById'] = {track['id']: 'planner' for track in order}
        s.update(index=1, entryCadence=[30,60], rollingQueue={'status':'preparing'},
                 candidates=[*order[:2],changed.track,order[3]],
                 telemetry={'sampledAt':time.time(),'crossfader':1,'decks':[
                     {'deck':1,'id':'2','playing':False}, {'deck':2,'id':'1','playing':True}]})
        s.analysis_cache['2'] = {'stale':True}
        return s,plan,changed

    def test_metadata_change_rebases_owned_timed_scan_without_revoking_available_recording(self):
        s,original,changed = self.changed_preload()
        staged = {'id':'4','title':'later measured pick'}
        s.update(queuedUpdate={'id':'draft','status':'ready','tracks':[*s.state['order'],staged],
                 'protectedIds':['0','1','2'], 'rollingTrackId':'4','sourceById':{'4':'planner'},
                 'timedScope':timed_catalog_scope(s.state,s.folder), 'partialTracks':s.state['order'],
                 'partialPrepared':{'stale':True}, 'prepared':{'stale':True}})
        job = s.background_job = Mock(revision='draft', tracks=[staged])
        with patch('hyphy_engine.cue_planner.verify_receipts') as verify, patch.object(s,'send') as send:
            order,plan = s.substitute_rejected_preload(2, metadata_change=changed)
        self.assertEqual([row['id'] for row in order],['0','1','3'])
        self.assertEqual(plan['selections'][:2],original['selections'][:2])
        self.assertEqual(plan['tempoSchedule'][:2],original['tempoSchedule'][:2])
        self.assertEqual(plan['transitions'][0],original['transitions'][0])
        draft = s.state['queuedUpdate']
        self.assertEqual((draft['id'],draft['status'],draft['protectedIds']), ('draft','analyzing',['0','1']))
        self.assertEqual([row['id'] for row in draft['tracks']], ['0','1','3','4'])
        self.assertEqual(draft['sourceById'], {'4':'planner'})
        self.assertIsNone(draft['prepared'])
        self.assertNotIn('partialPrepared',draft)
        self.assertIs(s.background_job,job)
        self.assertEqual(s.snapshot()['recordingAvailability'], [])
        self.assertEqual(s.state['candidates'][2],changed.track)
        self.assertNotIn('2',s.analysis_cache)
        self.assertEqual(s.state['events'][-1]['basis'], 'native-metadata-changed')
        verify.assert_called_once()
        send.assert_not_called()

    def test_metadata_change_does_not_replace_pins_holds_uncertain_pairs_or_operator_drafts(self):
        for condition in ('pin','lock','hold','command','operator','operator-draft','stale-scope','wrong-identity','audible'):
            with self.subTest(condition=condition):
                s,_,changed = self.changed_preload()
                if condition=='pin':s.update(setPins=['2'])
                if condition=='lock':s.state['setlist']['lockedIds']=['3']
                if condition=='hold':s.state['copilot']['held']=True
                if condition=='command':s.state['copilot']['command']={'status':'pending'}
                if condition=='operator':s.state['setlist']['sourceById']['2']='operator'
                if condition=='operator-draft':s.update(queuedUpdate={'tracks':s.state['order']})
                if condition=='stale-scope':s.update(queuedUpdate={'rollingTrackId':'4','timedScope':['stale']})
                if condition=='wrong-identity':changed.track['id']='wrong'
                if condition=='audible':s.state['telemetry']['decks'][0]['playing']=True
                before=s.snapshot()
                with patch.object(s,'send') as send,patch.object(s,'verify_analysis_receipts') as verify:
                    with self.assertRaises(ValueError if condition=='audible' else TrackMetadataChanged):
                        s.substitute_rejected_preload(2,metadata_change=changed)
                self.assertEqual(s.snapshot(),before)
                self.assertIn('2',s.analysis_cache)
                send.assert_not_called();verify.assert_not_called()

    def test_metadata_change_cannot_be_reintroduced_from_preserved_pool_and_child_caches(self):
        s,_,changed = self.changed_preload()
        track = {**s.state['order'][3], 'id':'4', 'title':'Independent measured pick'}
        retained = {'other':True}
        s.analysis_cache['4'] = retained
        s.update(queuedUpdate={'id':'draft','status':'ready','tracks':[*s.state['order'],track],
                 'protectedIds':['0','1','2'],'rollingTrackId':'4','sourceById':{'4':'planner'},
                 'timedScope':timed_catalog_scope(s.state,s.folder)})
        pool = s.background_job = PreparationPool(s,'draft',[track],s.analysis_cache)
        child = BackgroundAnalysis(s,pool.revision,[track],pool.cache,deck=3)
        pool.jobs.append(child)
        self.assertEqual(pool.cache['2'],{'stale':True})
        self.assertEqual(child.cache['2'],{'stale':True})
        native = Mock()
        with patch('hyphy_engine.cue_planner.verify_receipts'):
            s.substitute_rejected_preload(2,metadata_change=changed)
            self.assertNotIn('2',pool.cache)
            self.assertNotIn('2',child.cache)
            self.assertEqual(pool.cache['4'],retained)
            self.assertEqual(child.cache['4'],retained)
            pool.done=True;pool.error='Independent fixture preparation ended.'
            s.service_background(native,30)
        self.assertNotIn('2',s.analysis_cache)
        self.assertEqual(s.analysis_cache['4'],retained)
        self.assertEqual(s.snapshot()['recordingAvailability'],[])
        native.send.assert_not_called()

    def test_metadata_change_never_promotes_next_recording_with_exact_availability_restriction(self):
        for during_fit in (False,True):
            with self.subTest(during_fit=during_fit):
                s,_,changed = self.changed_preload()
                blocked = recording_id('virtualdj',locator_digest('blocked native fallback'))
                def exact_id(value):
                    if isinstance(value,dict):return {exact_id(k):exact_id(v) for k,v in value.items()}
                    if isinstance(value,list):return [exact_id(row) for row in value]
                    return blocked if value=='3' else value
                s.state=exact_id(s.state)
                observed = {'source':'operator-confirmed','reference':'verified-preview','sha256':'1'*64}
                def record_provider_restriction(*_):
                    s.availability.record_preview_only(blocked,'fixture provider',30,observed)
                if not during_fit:record_provider_restriction()
                before=copy.deepcopy(s.state)
                with patch('hyphy_engine.cue_planner.verify_receipts',
                           side_effect=record_provider_restriction if during_fit else None), patch.object(s,'send') as send:
                    with self.assertRaisesRegex(ValueError,'confirmed only a 30-second preview'):
                        s.substitute_rejected_preload(2,metadata_change=changed)
                self.assertEqual(s.state,before)
                self.assertNotIn('2',s.analysis_cache)
                self.assertEqual(s.availability.blocked(blocked)['code'],'provider-preview-only')
                self.assertIsNone(s.availability.blocked(changed.track['id']))
                send.assert_not_called()

    def test_prepared_future_order_waits_for_handoff_and_keeps_armed_transition(self):
        s,original=self.prepared();ids=['0','1','3','2']
        with patch.object(s,'send') as send,patch.object(s,'factory') as engine:
            result=s.revise_queue(ids,reason='Future musical direction',mix_transitions=self.transitions(ids))
            self.assertEqual([t['id'] for t in result['order']],['0','1','2','3'])
            self.assertEqual(result['queuedUpdate']['status'],'ready');send.assert_not_called();engine.assert_not_called()
            self.assertIsNone(result['lastQueueApplication'])
            queue_revision=result['queuedUpdate']['id']
            pending=result['queuedUpdate']['prepared']['executionPlan']
            self.assertEqual(pending['selections'][:2],original['selections'][:2])
            self.assertEqual(pending['transitions'][0],original['transitions'][0])
            with patch('hyphy_engine.cue_planner.verify_receipts') as verify:
                order,plan=s.adopt_queue(1);verify.assert_called_once()
            self.assertEqual([t['id'] for t in order],ids);self.assertTrue(plan['applied'])
            self.assertEqual(plan['selections'][2]['trackId'],'3')
            self.assertIsNone(s.snapshot()['queuedUpdate'])
            receipt=s.snapshot()['lastQueueApplication']
            self.assertEqual(receipt['queueRevision'],queue_revision)
            self.assertEqual(receipt['trackIds'],ids);self.assertEqual(receipt['planId'],plan['id'])
            self.assertGreater(receipt['appliedAt'],0)

    def test_incoming_current_locked_and_unmeasured_tracks_are_not_swapped_into_audio(self):
        s,_=self.prepared()
        for ids in (['1','0','2','3'],['0','2','1','3']):
            with self.assertRaisesRegex(ValueError,'protected'):s.revise_queue(ids)
        s.state['setlist']['lockedIds']=['2']
        with self.assertRaisesRegex(ValueError,'locked'):s.revise_queue(['0','1','3','2'])
        s.state['setlist']['lockedIds']=[]
        s.state['candidates'].append({'id':'new','title':'New recording','bpm':155})
        result=s.revise_queue(['0','1','new'],reason='New music requested')
        self.assertEqual(result['queuedUpdate']['status'],'needs-analysis')
        with patch('hyphy_engine.cue_planner.verify_receipts') as verify:
            self.assertIsNone(s.adopt_queue(1));verify.assert_not_called()
        self.assertEqual([t['id'] for t in s.snapshot()['order']],['0','1','2','3'])

    def test_stale_cue_evidence_or_late_revision_cannot_be_adopted(self):
        s,_=self.prepared();ids=['0','1','3','2']
        s.revise_queue(ids,mix_transitions=self.transitions(ids))
        with patch('hyphy_engine.cue_planner.verify_receipts',side_effect=ValueError('changed receipt')):
            with self.assertRaisesRegex(ValueError,'changed receipt'):s.adopt_queue(1)
        self.assertEqual([t['id'] for t in s.snapshot()['order']],['0','1','2','3'])
        self.assertIsNone(s.adopt_queue(2))
        self.assertEqual(s.snapshot()['queuedUpdate']['status'],'needs-review')

if __name__=='__main__':unittest.main()
