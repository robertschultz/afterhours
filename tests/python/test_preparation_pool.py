"""C/D isolation, queue priority and catalog ownership without live audio."""
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from hyphy_engine import copilot_commands
from hyphy_engine.preparation_pool import PreparationPool
from hyphy_engine.background_analysis import BackgroundAnalysis,VerifiedOpeningDecode,allowed
from hyphy_engine.catalog import locator_digest
from hyphy_engine.dj_bridge import BridgeError
from hyphy_engine.opening_successor import OpeningDecodeReuse, OpeningSuccessor
from hyphy_engine.playback import PlaybackReadTimeout
from hyphy_engine.rolling_queue import RollingQueue
from hyphy_engine.vdj_session import DJSession
from test_background_analysis import Peer


class PoolPeer(Peer):
    def __init__(self):
        super().__init__()
        self.values.update({k.replace('deck 3','deck 4'):v for k,v in list(self.values.items()) if k.startswith('deck 3')})
        self.values['deck 4 get_deck']=4
    def send(self,script):
        if 'deck 4' not in script:return super().send(script)
        self.commands.append(script)
        if 'deck 4 volume 0%' in script:self.values['deck 4 volume']=0
        if 'deck 4 unload' in script:self.values['deck 4 loaded']=False
        if 'deck 4 volume 100.' in script:self.values['deck 4 volume']=1


class PoolTests(unittest.TestCase):
    @staticmethod
    def track(locator, title, provider=None, native_id=None):
        digest = locator_digest(locator)
        return {'id':'virtualdj:'+digest,'title':title,'engine':{'selection_id':digest},
                'catalog':{'provider':provider,'track_id':native_id}}

    def draft(self, session, tracks, source='planner'):
        ids = [row['id'] for row in tracks]
        session.update(active=True,phase='playing',rollingQueue={'status':'preparing'},
            queuedUpdate={'id':'exact-draft','status':'analyzing','tracks':tracks,'protectedIds':[],
                          'sourceById':dict.fromkeys(ids,source),'rollingTrackIds':ids})
        return PreparationPool(session,'exact-draft',tracks)

    def test_opaque_or_forged_provider_handle_defers_before_any_spare_claim(self):
        for provider, expected in ((None,None),('apple-music','44')):
            with self.subTest(provider=provider):
                s=DJSession(threading.Lock());peer=PoolPeer()
                exact=self.track('netsearch://va6649','Derezzed',provider,expected)
                pool=self.draft(s,[exact])
                with patch.object(s.recordings,'find',side_effect=AssertionError('Playback worker must not read XML')):
                    pool.step(peer,11.9)
                    self.assertFalse(pool.done)
                    pool.step(peer,35)
                self.assertTrue(pool.done)
                self.assertEqual(pool.exact_load_miss,exact['id'])
                self.assertEqual(pool.jobs,[])
                self.assertEqual((peer.queries,peer.commands),([],[]))
                self.assertNotIn('netsearch',pool.snapshot()['message'])

    def test_exact_apple_beatport_and_observed_local_handles_keep_spare_claims_disjoint(self):
        s=DJSession(threading.Lock());peer=PoolPeer()
        apple='netsearch://ap99';beatport='netsearch://bp99';local='/Fixture/Music/Original.flac'
        records=[self.track(apple,'Original','apple-music','99'),self.track(beatport,'Same title','beatport','99'),
                 self.track(local,'Local')]
        s.recordings.remember_observed(local)
        pool=self.draft(s,records)
        with (patch.object(s.recordings,'find',side_effect=AssertionError('Playback worker must not read XML')),
              patch.object(BackgroundAnalysis,'step',autospec=True)):
            pool.step(peer,35)
            self.assertEqual([job.deck for job in pool.jobs],[3])
            pool.jobs[0].loaded=records[0]['engine']['selection_id']
            pool.step(peer,35)
            self.assertEqual([job.deck for job in pool.jobs],[3,4])
        self.assertEqual([job.exact_preparation.value_for(records[i]['engine']['selection_id'])
                          for i,job in enumerate(pool.jobs)],[apple,beatport])
        self.assertEqual(pool.exact_handles[records[2]['id']].value_for(records[2]['engine']['selection_id']),local)
        self.assertTrue(all(value not in str(pool.snapshot()) for value in (apple,beatport,local)))

    def test_explicit_operator_legacy_selection_keeps_the_original_preparation_path(self):
        s=DJSession(threading.Lock());peer=PoolPeer()
        track=self.track('netsearch://va881','Manually selected')
        pool=self.draft(s,[track],source='operator')
        with patch.object(BackgroundAnalysis,'step',autospec=True) as step:
            pool.step(peer,35)
        step.assert_called_once()
        self.assertIsNone(pool.exact_load_miss)
        self.assertIsNone(pool.jobs[0].exact_preparation)

    def test_reserve_midtrack_outros_only_for_later_timed_native_planner_revisions(self):
        for index, source, control, expected in ((1,'planner',{},True), (0,'planner',{},False),
                 (1,'operator',{},False), (1,'planner',{'cueChoices':{'chosen':'operator'}},False)):
            with self.subTest(index=index,source=source,control=control):
                session=DJSession(threading.Lock())
                self.addCleanup(session.crate.close)
                track=self.track('netsearch://bp19','Original','beatport','19')
                identity=track['id']
                session.update(active=True,phase='playing',index=index,entryCadence=[30,60],
                    rollingQueue={'status':'preparing'},queuedUpdate={
                        'id':'exact-draft','status':'analyzing','tracks':[track],'protectedIds':[],
                        'sourceById':{identity:source},'rollingTrackIds':[identity],
                        'timedScope':('exact-scope',),**control})
                pool=PreparationPool(session,'exact-draft',[track])
                with patch.object(BackgroundAnalysis,'step',autospec=True):
                    pool.step(PoolPeer(),35)
                self.assertEqual(pool.jobs[0].reserve_midtrack_outros,expected)

    def test_scoped_queue_requires_fresh_decoder_scan_even_with_verified_archived_features(self):
        for case in ('curator-reference','changed-scan-receipt','ordinary-metadata','ordinary'):
            with self.subTest(case=case):
                session=DJSession(threading.Lock())
                self.addCleanup(session.crate.close)
                peer=PoolPeer()
                selected={**self.track('netsearch://bp101','Scoped opener','beatport','101'),'bpm':125}
                identity=selected['id']
                session.update(active=True,phase='playing',entryCadence=None if case=='ordinary-metadata' else [60,30],
                    rollingQueue={'status':'preparing'},
                    queuedUpdate={'id':'exact-draft','status':'analyzing','tracks':[selected],'protectedIds':[],
                                  'sourceById':{identity:'planner'},'rollingTrackIds':[identity],
                                  'timedReserveScope':({'source':'curator-reference','trackIds':[identity]}
                                                       if case in ('curator-reference','changed-scan-receipt') else None),
                                  'ordinaryTailScope':({'trackId':identity} if case=='ordinary-metadata' else None),
                                  'metadataRecheckId':(identity if case=='ordinary-metadata' else None)})
                pool=PreparationPool(session,'exact-draft',[selected])
                with patch.object(BackgroundAnalysis,'step',autospec=True):
                    pool.step(peer,35)
                child=pool.jobs[0]
                self.assertEqual(child.require_fresh_decode,case!='ordinary')
                archived={'id':identity,'duration':240,'points':[{'label':'realEnd','seconds':239}],
                          'energyMap':{'reportDigest':'verified-archive'}}
                fresh={**archived,'energyMap':{'reportDigest':'fresh-decoder'}}
                reports=([{'tracks':[archived]}] if case=='ordinary'
                         else [{'tracks':[archived]},{'tracks':[fresh]}])
                with (patch.object(DJSession,'analyze_deck',return_value=selected),
                      patch.object(DJSession,'measure_cues',return_value=[{'replayVerified':True}]) as cues,
                      patch('hyphy_engine.background_analysis.track_analysis',side_effect=reports) as analysis,
                      patch('hyphy_engine.background_analysis.scan_track',return_value={
                          'reportDigest':'different-report' if case=='changed-scan-receipt' else 'fresh-decoder'}) as scan,
                      patch('hyphy_engine.background_analysis.scan_waveform') as waveform):
                    child.run()
                    waveform.assert_not_called()
                    if case=='ordinary':
                        scan.assert_not_called()
                        self.assertEqual(cues.call_args.args[2]['energyMap']['reportDigest'],'verified-archive')
                    else:
                        scan.assert_called_once()
                        self.assertEqual(scan.call_args.args[2],239)
                        self.assertEqual(scan.call_args.kwargs['deck'],3)
                        self.assertTrue(scan.call_args.kwargs['isolated'])
                        self.assertTrue(analysis.call_args.kwargs['require_duration_match'])
                        if case=='changed-scan-receipt':
                            cues.assert_not_called()
                            self.assertIn('fresh decoder scan',child.error)
                            self.assertFalse(child.result)
                        else:
                            self.assertEqual(cues.call_args.args[2]['energyMap']['reportDigest'],'fresh-decoder')
                if case!='changed-scan-receipt':
                    self.assertTrue(child.result[0]['cueCandidates'][0]['replayVerified'])
                self.assertEqual(peer.commands,[])

    def test_first_successor_decode_is_reused_once_without_reusing_cue_proof(self):
        for mode in ('verified','changed-digest','changed-sound-end','changed-duration','native-folder','folder-timeout',
                     'identity-timeout','isolation-timeout','expired','different-recording','cadence-revoked',
                     'foreign-spare','nonisolated','unknown-error','cancelled'):
            with self.subTest(mode=mode):
                session = DJSession(threading.Lock())
                self.addCleanup(session.crate.close)
                peer = PoolPeer()
                folder = locator_digest('applemusic:')
                session.folder = {'id':folder}
                opener = self.track('netsearch://ap101','Opener','apple-music','101')
                track = self.track('netsearch://ap102','Successor','apple-music','102')
                for row in (opener,track):
                    row['engine']['folder_id'] = folder
                    row.update(bpm=120,genre='Disco')
                opened = time.time()
                session.update(active=True,phase='playing',order=[opener],index=0,startedAt=opened,
                    rollingQueue={'status':'ready'},entryCadence=[30,60],curatorOpeningGenres=['disco'],
                    startup={'id':'start','status':'ready','openingId':opener['id'],'playingAt':opened,
                             'requestedIds':[opener['id']],'deck':1,'targetBpm':120},
                    telemetry={'sampledAt':opened,'crossfader':0,'decks':[
                        {'id':opener['id'],'deck':1,'loaded':True,'playing':True,'bpm':120},
                        {'id':None,'deck':2,'loaded':False,'playing':False}]})
                scope = RollingQueue.opening_archive_scope(session)
                proof = VerifiedOpeningDecode(track['engine']['selection_id'],'4'*64,239,240,opened,2)
                witness_id = opener['id'] if mode=='different-recording' else track['id']
                expires = time.monotonic() + (-1 if mode=='expired' else 20)
                session._first_successor_decode = OpeningDecodeReuse(scope,proof,witness_id,4,expires)
                session.update(queuedUpdate={'id':'next','status':'needs-analysis','tracks':[opener,track],
                    'protectedIds':[opener['id']],'rollingTrackId':track['id'],'sourceById':{track['id']:'planner'},
                    'timedScope':scope[1][0],
                    'timedReserveScope':{'scope':scope[1],'trackIds':[track['id']],'source':'curator-reference'}},
                    analysis={'tracks':[opener]})
                with patch.object(BackgroundAnalysis,'step',autospec=True) as step:
                    session.service_background(peer,35)
                step.assert_called_once()
                self.assertIsNone(session._first_successor_decode)
                pool = session.background_job
                child, = pool.jobs
                self.assertIsNone(pool.opening_decode_reuse)
                self.assertTrue(child.require_fresh_decode)
                self.assertEqual(child.opening_decode_reuse is not None,mode not in ('expired','different-recording'))

                if mode=='cadence-revoked':
                    session.update(entryCadenceRevision='changed')
                checked = {**track,'engineChecked':True}
                evidence = {**checked,'duration':240,
                    'points':[{'label':'realEnd','seconds':238 if mode=='changed-sound-end' else 239}],
                    'energyMap':{'reportDigest':'5'*64 if mode=='changed-digest' else '4'*64,
                                 'verification':'two-stable-scans-and-native-sound-end'}}
                fresh = {**evidence,'energyMap':{'reportDigest':'6'*64}}
                child.loaded = track['engine']['selection_id']
                current_folder = locator_digest('beatport:') if mode=='native-folder' else folder
                folder_read = {'side_effect':PlaybackReadTimeout('Unconfirmed folder')} if mode=='folder-timeout' else {
                    'return_value':{'id':current_folder}}

                def match_recording(*_):
                    if mode=='identity-timeout':
                        raise PlaybackReadTimeout('Unconfirmed optional identity')
                    if mode=='unknown-error':
                        raise BridgeError('Unexpected native read failure')
                    if mode=='cancelled':
                        child.cancelled.set()
                    return mode!='foreign-spare'

                def isolate(*_):
                    if mode=='isolation-timeout':
                        raise PlaybackReadTimeout('Unconfirmed optional isolation')
                    if mode=='nonisolated':
                        raise BridgeError('The spare has started playing')

                with (patch.object(DJSession,'analyze_deck',return_value=checked),
                      patch.object(DJSession,'read',return_value=30000 if mode=='changed-duration' else 240000),
                      patch.object(DJSession,'matches_recording',side_effect=match_recording),
                      patch.object(session.catalog,'folder',**folder_read),
                      patch('hyphy_engine.background_analysis.guard_isolation',side_effect=isolate) as isolation,
                      patch('hyphy_engine.background_analysis.track_analysis',
                            side_effect=[{'tracks':[evidence]},{'tracks':[fresh]}]) as reports,
                      patch('hyphy_engine.background_analysis.scan_track',return_value={'reportDigest':'6'*64}) as scan,
                      patch.object(DJSession,'measure_cues',return_value=[{'replayVerified':True}]) as cues):
                    child.run()
                if mode!='cadence-revoked':
                    self.assertIsNone(child.opening_decode_reuse)
                if mode in ('cadence-revoked','foreign-spare','nonisolated','unknown-error','cancelled'):
                    scan.assert_not_called()
                    cues.assert_not_called()
                    self.assertEqual(child.status,'cancelled' if mode=='cancelled' else 'blocked')
                    continue
                if mode=='verified':
                    scan.assert_not_called()
                    isolation.assert_called_once()
                    reports.assert_called_once()
                else:
                    scan.assert_called_once()
                    self.assertEqual(reports.call_count,2)
                cues.assert_called_once()
                self.assertEqual(cues.call_args.args[2]['energyMap']['reportDigest'],'4'*64 if mode=='verified' else '6'*64)
                self.assertNotIn('first_successor_cadence',cues.call_args.kwargs)
                self.assertEqual(peer.commands,[])
                receipt = [event for event in session.state['events'] if event.get('stage')=='first-successor-decode-reused']
                self.assertEqual(len(receipt),int(mode=='verified'))

    def test_failed_or_late_spare_cleanup_cannot_transfer_a_verified_decode(self):
        for mode in ('failed','late','wrong-deck'):
            with self.subTest(mode=mode):
                session = DJSession(threading.Lock())
                self.addCleanup(session.crate.close)
                recording = self.track('netsearch://ap102','Successor','apple-music','102')
                selection = recording['engine']['selection_id']
                successor = OpeningSuccessor(session,Mock(),{},Mock())
                successor.cutoff = 22
                successor.claimed_at = 500
                successor.track = recording
                child = Mock(owned=True,loaded=selection,deck=3 if mode=='wrong-deck' else 4,
                             verified_opening_decode=VerifiedOpeningDecode(selection,'4'*64,239,240,501,2))
                successor.pool = Mock(jobs=[child],only_deck=4)
                clock = [22.]

                def close(_client):
                    if mode=='failed':
                        raise BridgeError('Cannot confirm cleanup')
                    child.owned = False
                    if mode=='late':
                        clock[0] += 2

                child.close.side_effect = close
                with (patch('hyphy_engine.opening_successor.time.monotonic',side_effect=lambda:clock[0]),
                      patch('hyphy_engine.opening_successor.time.time',return_value=502),
                      patch.object(successor,'retain_cleanup') as cleanup):
                    successor.close(Mock(native_deadline=None))
                self.assertEqual(cleanup.call_count,int(mode=='failed'))
                self.assertIsNone(successor.decode_reuse)
                self.assertIsNone(session._first_successor_decode)

    def test_stale_playing_pair_during_decode_retention_keeps_ordinary_preparation(self):
        session = DJSession(threading.Lock())
        self.addCleanup(session.crate.close)
        folder = locator_digest('applemusic:')
        session.folder = {'id':folder}
        opener = self.track('netsearch://ap101','Opener','apple-music','101')
        track = self.track('netsearch://ap102','Successor','apple-music','102')
        opener['engine']['folder_id'] = folder
        opener.update(bpm=120,genre='Disco')
        opened = time.time()
        startup = {'id':'start','status':'ready','openingId':opener['id'],'playingAt':opened,
                   'requestedIds':[opener['id']],'deck':1,'targetBpm':120}
        session.update(active=True,phase='playing',order=[opener],index=0,startedAt=opened,
                       rollingQueue={'status':'ready'},entryCadence=[30,60],curatorOpeningGenres=['disco'],
                       startup=startup,telemetry={'sampledAt':opened,'crossfader':0,'decks':[
                           {'id':opener['id'],'deck':1,'loaded':True,'playing':True,'bpm':120,
                            'position':25,'beatPosition':50,'phaseClock':5},
                           {'id':None,'deck':2,'loaded':False,'playing':False}]})
        successor = OpeningSuccessor(session,RollingQueue(),startup,Mock())
        successor.scope = RollingQueue.opening_archive_scope(session)
        self.assertIsNotNone(successor.scope)
        proof = VerifiedOpeningDecode(track['engine']['selection_id'],'4'*64,239,240,opened,2)
        successor.decode_reuse = OpeningDecodeReuse(successor.scope,proof,track['id'],4,time.monotonic()+12)

        boundary = SimpleNamespace(time=Mock(side_effect=(opened+2.999,opened+3.001)))
        with patch.object(copilot_commands,'time',boundary):
            successor.retain_decode()
        self.assertIsNone(session._first_successor_decode)
        self.assertEqual(session.state['phase'],'playing')
        self.assertIsNone(session.state['queuedUpdate'])

    def test_confirmed_single_opener_uses_its_exact_muted_spare_handle(self):
        for provider, locator in (('beatport','netsearch://bp101'), ('apple-music','netsearch://ap101')):
            with self.subTest(provider=provider):
                s=DJSession(threading.Lock());peer=PoolPeer()
                opener = self.track(locator,'Opening Track',provider,'101')
                s.update(active=True,phase='playing',order=[opener],startedAt=10,rollingQueue={'status':'ready'},
                    startup={'id':'start','status':'analyzing','openingId':opener['id'],'playingAt':10,
                             'requestedIds':[opener['id']]})
                with (patch.object(s.recordings,'find',side_effect=AssertionError('Opener should skip native XML')),
                      patch.object(BackgroundAnalysis,'step',autospec=True) as step):
                    pool = PreparationPool(s,'start',[opener])
                    pool.step(peer,35)
                step.assert_called_once()
                self.assertEqual([job.deck for job in pool.jobs],[3])
                self.assertEqual(pool.jobs[0].exact_preparation.value_for(opener['engine']['selection_id']),locator)
                self.assertFalse(peer.commands)

    def test_stale_opening_or_unavailable_handle_keeps_original_spare_preparation(self):
        for revision, provider in (('old-start','beatport'), ('start','unsupported')):
            with self.subTest(revision=revision,provider=provider):
                s=DJSession(threading.Lock());peer=PoolPeer()
                opener = self.track('netsearch://bp101','Opening Track',provider,'101')
                s.update(active=True,phase='playing',order=[opener],startedAt=10,rollingQueue={'status':'ready'},
                    startup={'id':'start','status':'analyzing','openingId':opener['id'],'playingAt':10,
                             'requestedIds':[opener['id']]})
                with (patch.object(s.recordings,'observed_exact',return_value=None),
                      patch.object(BackgroundAnalysis,'step',autospec=True) as step):
                    pool = PreparationPool(s,revision,[opener])
                    pool.step(peer,35)
                step.assert_called_once()
                self.assertIsNone(pool.jobs[0].exact_preparation)
                self.assertIsNone(pool.exact_load_miss)

    def test_navigation_stays_owned_until_both_spare_loads_are_confirmed(self):
        session = DJSession(threading.Lock())
        pool = PreparationPool(session,'rev',[{'id':'first'},{'id':'second'}])
        first = Mock(done=False,loaded='first')
        second = Mock(done=False,loaded=None)

        pool.pending.pop(0)
        pool.jobs.append(first)
        self.assertFalse(pool.navigation_idle())
        pool.pending.pop(0)
        pool.jobs.append(second)
        self.assertFalse(pool.navigation_idle())
        second.loaded = 'second'
        self.assertTrue(pool.navigation_idle())

    def test_deck_d_has_the_same_isolation_guards_and_cannot_address_another_deck(self):
        peer=PoolPeer();s=DJSession(threading.Lock());job=BackgroundAnalysis(s,'rev',[],deck=4)
        job.acquire(peer);job.close(peer)
        self.assertTrue(all('deck 4' in cmd and 'deck 3' not in cmd for cmd in peer.commands))
        self.assertTrue(allowed('deck 4 goto 30%',True,4))
        for command in ('deck 3 goto 30%','deck 1 play','deck 4 play','crossfader 50%'):
            self.assertFalse(allowed(command,True,4))

    def test_loading_serializes_catalog_then_both_scans_share_one_owner(self):
        s=DJSession(threading.Lock());peer=PoolPeer();calls=[]
        tracks=[{'id':str(i),'title':str(i)} for i in range(3)]
        class Job:
            def __init__(j,s,rev,tracks,cache,deck):
                j.tracks=tracks;j.deck=deck;j.loaded=None;j.done=False;j.error=None;j.cache={};j.result=[]
                j.owned=True;j.serviced=0;j.status='analyzing';j.message='checking';j.cancelled=threading.Event()
                j.suspended=True
            def clock(j, *, suspended=None):
                if suspended is not None:j.suspended=suspended
                return 0
            def step(j,c,seconds):
                j.clock(suspended=seconds<12)
                calls.append((j.tracks[0]['id'],j.deck));j.serviced+=1
            def close(j,c):j.owned=False
            def invalidate_catalog(j):pass
        with patch('hyphy_engine.preparation_pool.BackgroundAnalysis',Job):
            pool=PreparationPool(s,'rev',tracks)
            pool.step(peer,40);pool.step(peer,40)
            self.assertEqual(calls,[('0',3),('0',3)]);self.assertEqual(len(pool.jobs),1)
            pool.jobs[0].loaded='0';pool.step(peer,40)
            self.assertEqual(calls[-1],('1',4));pool.jobs[1].loaded='1'
            for _ in range(6):pool.step(peer,40)
            self.assertEqual(calls[-6:].count(('0',3)),4);self.assertEqual(calls[-6:].count(('1',4)),2)
            self.assertTrue(all(not j.suspended for j in pool.jobs))
            count=len(calls);pool.step(peer,11);self.assertEqual(len(calls),count)
            self.assertTrue(all(j.suspended for j in pool.jobs))
            self.assertEqual([r['deck'] for r in pool.snapshot()['decks']],[3,4])
            pool.jobs[0].done=True;pool.jobs[0].result=[tracks[0]];pool.step(peer,40)
            self.assertEqual(calls[-1],('2',3))
            pool.close(peer);self.assertTrue(all(j.cancelled.is_set() for j in pool.jobs))

    def test_owned_or_loaded_spares_are_never_replaced(self):
        s=DJSession(threading.Lock());peer=PoolPeer()
        peer.values.update({'deck 3 loaded':True,'deck 4 play':True})
        pool=PreparationPool(s,'rev',[{'id':'x','title':'X'}]);pool.step(peer,40)
        self.assertTrue(pool.done);self.assertIn('in use',pool.error);self.assertEqual(peer.commands,[])

    def test_failure_stops_other_work_without_retrying_a_load(self):
        s=DJSession(threading.Lock());pool=PreparationPool(s,'rev',[]);peer=PoolPeer()
        job=BackgroundAnalysis(s,'rev',[],deck=4);job.done=True;job.error='Load unconfirmed'
        pool.jobs=[job];pool.step(peer,40);pool.step(peer,40)
        self.assertEqual(pool.error,'Load unconfirmed');self.assertTrue(pool.done);self.assertEqual(peer.commands,[])

if __name__=='__main__':unittest.main()
