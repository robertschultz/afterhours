"""Mailbox scheduling and deck isolation with simulated native replies only."""
import queue,threading,time,unittest
from unittest.mock import Mock,patch
from hyphy_engine.background_analysis import BackgroundAnalysis,MailboxClient,AnalysisCancelled,SpareLoadIdentityUnconfirmed,SpareStreamRejected,guard_deck,guard_isolation,allowed
from hyphy_engine.dj_bridge import BridgeError
from hyphy_engine.playback import PlaybackReadTimeout
from hyphy_engine.preparation_pool import PreparationPool
from hyphy_engine.vdj_catalog import identity
from hyphy_engine.vdj_session import DJSession

class Peer:
    def __init__(self):
        self.commands=[];self.queries=[];self.values={'get_decks':4,'deck 3 get_deck':3,
            'deck 3 loaded':False,'deck 3 play':False,'deck 3 volume':1,'deck 3 pfl':False,'deck 3 deck_has_error':False,
            'deck 3 get_effect_name 1':'Flanger','deck 3 effect_active 1':False,'deck 3 get_filepath':'test'}
    def query(self,s,k=None):self.queries.append(s);return self.values[s]
    def send(self,s):
        self.commands.append(s)
        if 'deck 3 volume 0%' in s:self.values['deck 3 volume']=0
        if 'deck 3 pfl off' in s:self.values['deck 3 pfl']=False
        if 'unload' in s:self.values['deck 3 loaded']=False
        if 'volume 100.' in s:self.values['deck 3 volume']=1
        if s.startswith('deck 3 effect_select 1 '):self.values['deck 3 get_effect_name 1']=s.split('"')[1]
        if s=='deck 3 effect_active 1 off':self.values['deck 3 effect_active 1']=False

class BackgroundTests(unittest.TestCase):
    def job(self):return BackgroundAnalysis(DJSession(threading.Lock()),'revision',[{'id':'test','title':'Test'}])
    def test_pool_suspends_both_child_budgets_and_restarts_with_the_next_slice(self):
        now = [100.]
        with patch('hyphy_engine.background_analysis.time.monotonic',side_effect=lambda:now[0]):
            session = DJSession(threading.Lock())
            self.addCleanup(session.crate.close)
            pool = PreparationPool(session,'revision',[])
            jobs = [BackgroundAnalysis(session,'revision',[{'id':f'test-{deck}'}],deck=deck) for deck in (3,4)]
            for job in jobs:
                job.thread = Mock()
                job.loaded = identity(job.tracks[0]['id'])
            pool.jobs = jobs
            session.background_job = pool
            client = Mock()

            # Both children begin with full service. A native handoff takes
            # a long wall-clock gap without using their analysis budget.
            pool.step(client,24)
            pool.step(client,24)
            now[0] = 102
            pool.step(client,11.99)
            now[0] = 124
            self.assertTrue(pool.suspended)
            self.assertEqual([job.clock() for job in jobs],[2,2])
            self.assertTrue(all(job.suspended for job in jobs))

            pool.step(client,12)
            pool.step(client,12)
            self.assertFalse(pool.suspended)
            self.assertTrue(all(not job.suspended for job in jobs))
            now[0] = 128
            self.assertEqual([job.clock() for job in jobs],[6,6])

            # A direct transport cutoff can occur without another low-slack
            # pool service call. The hard wall-clock guard still runs.
            session.suspend_background_preparation()
            now[0] = 140
            self.assertEqual([job.clock() for job in jobs],[6,6])
            now[0] = 1001
            for job in jobs:
                with self.assertRaisesRegex(BridgeError,'exceeded its time limit'):
                    job.check()
            self.assertEqual(client.mock_calls,[])

    def test_two_deck_alias_and_in_use_deck_send_nothing(self):
        for values in ({'get_decks':2,'deck 3 get_deck':1},{'deck 3 loaded':True},{'deck 3 play':True},{'deck 3 effect_active 1':True}):
            peer=Peer();peer.values.update(values);job=self.job();job.start(peer)
            self.assertTrue(job.done);self.assertTrue(job.error);self.assertEqual(peer.commands,[])
    def test_acquire_and_cleanup_touch_only_isolated_deck(self):
        peer=Peer();job=self.job();job.acquire(peer);self.assertTrue(job.owned);guard_isolation(peer)
        job.loaded=identity('test');peer.values['deck 3 loaded']=True
        job.close(peer);self.assertFalse(job.owned)
        self.assertTrue(all('deck 3' in c and 'deck 1' not in c and 'deck 2' not in c for c in peer.commands))
        self.assertFalse(peer.values['deck 3 loaded']);self.assertEqual(peer.values['deck 3 volume'],1)

    def test_playlist_stream_retry_needs_the_unchanged_spare_baseline(self):
        for changed in (None,'deck 3 volume','deck 3 pfl','deck 3 get_effect_name 1','deck 3 loaded'):
            with self.subTest(changed=changed):
                peer,job = Peer(),self.job()
                self.addCleanup(job.session.crate.close)
                job.playlist_retry_baseline = {'volume':1.,'pfl':False,'effect':'Flanger'}
                if changed:
                    peer.values[changed] = .5 if changed.endswith('volume') else 'Echo' if changed.endswith('name 1') else True

                def dispatch_claim(client,deck,action,*,dispatch):
                    self.assertIs(client,peer)
                    self.assertEqual(deck,3)
                    return dispatch(action),True

                with patch('hyphy_engine.background_analysis.dispatch_empty_spare',side_effect=dispatch_claim) as claim:
                    if changed:
                        with self.assertRaises(BridgeError):
                            job.acquire(peer)
                        claim.assert_not_called()
                        self.assertEqual(peer.commands,[])
                        self.assertFalse(job.owned)
                    else:
                        job.acquire(peer)
                        claim.assert_called_once()
                        self.assertTrue(job.owned)
                        self.assertEqual(peer.commands,['deck 3 volume 0% & deck 3 pfl off'])
    def test_cold_start_empty_spare_slot_initializes_inactive_analyzer(self):
        from hyphy_engine.audio_analysis import PLUGIN
        peer=Peer();peer.values['deck 3 get_effect_name 1']='';job=self.job()
        job.acquire(peer)
        self.assertTrue(job.owned);guard_isolation(peer)
        self.assertEqual(peer.values['deck 3 get_effect_name 1'],PLUGIN)
        self.assertFalse(peer.values['deck 3 effect_active 1'])
        job.close(peer)
        self.assertEqual(peer.values['deck 3 volume'],1)
        self.assertEqual(peer.values['deck 3 get_effect_name 1'],PLUGIN)
        self.assertFalse(peer.values['deck 3 effect_active 1'])
        self.assertFalse(any('deck 1' in c or 'deck 2' in c or 'effect_active 1 on' in c for c in peer.commands))

    def test_automatic_claim_and_effect_initialization_do_not_touch_a_late_operator_load(self):
        from hyphy_engine.native_recording import ExactRecording
        from hyphy_engine.vdj_catalog import AutomaticSpareOccupied

        marker = '$hyphy_engine_spare_gate_3'
        claim = 'deck 3 volume 0% & deck 3 pfl off'

        class GatePeer(Peer):
            def __init__(self, takeover):
                super().__init__()
                self.takeover=takeover
                self.receipt=None
                self.foreign_controls={'deck 3 loaded':True,'deck 3 get_filepath':'operator recording',
                    'deck 3 volume':.71,'deck 3 pfl':True,'deck 3 get_effect_name 1':'Filter'}
                if takeover=='effect':
                    self.values['deck 3 get_effect_name 1'] = ''

            def query(self,script,kind=None):
                if script==f"get_var '{marker}'":
                    if self.receipt is None:
                        raise PlaybackReadTimeout('An unset marker has no response')
                    return self.receipt
                return super().query(script,kind)

            def send(self,script):
                if script.startswith(f"set_var '{marker}' "):
                    self.receipt = int(script.rsplit(' ', 1)[1])
                    return
                applied = self.receipt + 1
                reject = f"set_var '{marker}' {applied+1}"
                prefix = f"deck 3 play ? ( {reject} ) : deck 3 loaded ? ( {reject} ) : ( "
                suffix = f" & set_var '{marker}' {applied} )"
                if not (script.startswith(prefix) and script.endswith(suffix)):
                    raise AssertionError(f'Automatic mutation did not guard paused and empty: {script}')
                action = script[len(prefix):-len(suffix)]
                if self.takeover==('claim' if action==claim else 'effect'):
                    self.values.update(self.foreign_controls)
                busy = self.values['deck 3 loaded'] or self.values['deck 3 play']
                self.receipt = applied+int(busy)
                if not busy:
                    super().send(action)

        for takeover in ('claim','effect'):
            with self.subTest(takeover=takeover):
                job=self.job()
                job.exact_preparation=ExactRecording(identity('netsearch://ap20'),'netsearch://ap20')
                peer=GatePeer(takeover)
                with self.assertRaises(AutomaticSpareOccupied):
                    job.acquire(peer)
                self.assertFalse(job.owned)
                self.assertEqual(job.cleanup_descriptors(),[])
                job.close(peer)
                self.assertEqual(peer.commands,[] if takeover=='claim' else [claim])
                self.assertEqual({key:peer.values[key] for key in peer.foreign_controls},peer.foreign_controls)
    def test_changed_recording_or_level_is_not_unloaded_or_overwritten(self):
        for values in ({'deck 3 loaded':True,'deck 3 get_filepath':'operator'},{'deck 3 volume':.7},{'deck 3 play':True}):
            peer=Peer();job=self.job();job.acquire(peer);job.loaded=identity('test');peer.values.update(values);peer.commands.clear()
            try:job.close(peer)
            except BridgeError:pass
            self.assertEqual(peer.commands,[])
    def test_auto_headphone_cue_is_cleared_only_for_our_confirmed_load(self):
        for changed in ({},{'deck 3 play':True},{'deck 3 volume':.7},{'deck 3 get_filepath':'operator'}):
            peer=Peer();job=self.job();job.acquire(peer);job.thread=Mock();job.loaded=identity('test')
            peer.values.update({'deck 3 pfl':True,'deck 3 loaded':True,**changed});peer.commands.clear()
            response=queue.Queue();job.pending.put(('isolate-loaded','',identity('test'),response))
            job.step(peer,40);result=response.get_nowait()
            if changed:
                self.assertIsInstance(result,BridgeError);self.assertFalse(peer.commands)
            else:
                self.assertIsNone(result);guard_isolation(peer)
                self.assertEqual(peer.commands,['deck 3 play ? nothing : deck 3 pfl off'])
    def test_native_spare_mailbox_forwards_optional_local_anchor_read_on_its_own_deck(self):
        from hyphy_engine.playback import Reading
        from hyphy_engine.virtualdj_playback import VirtualDJConnection
        raw = Peer()
        raw.values['deck 3 get_firstbeat_local'] = 22.665
        connection = VirtualDJConnection(raw)
        job = self.job()
        with patch.object(job,'run'):
            job.start(connection)
            job.thread.join(1)
        mailbox = MailboxClient(job)
        self.assertTrue(mailbox.supports_local_first_beat)
        self.assertEqual(connection.read(Reading('local_first_beat_ms',3)),22.665)
        reply = queue.Queue()
        job.pending.put(('query','deck 3 get_firstbeat_local',None,reply))
        job.step(connection,40)
        self.assertEqual(reply.get_nowait(),22.665)
        self.assertTrue(allowed('deck 3 get_firstbeat_local',False,3))
        self.assertFalse(allowed('deck 4 get_firstbeat_local',False,3))
        self.assertFalse(allowed('deck 3 get_firstbeat_local',True,3))
        job.close(connection)

    def test_no_background_rpc_is_serviced_near_a_mix(self):
        peer=Peer();job=self.job();job.thread=Mock();response=queue.Queue();job.pending.put(('query','get_decks',None,response))
        job.step(peer,11);self.assertTrue(response.empty());self.assertEqual(peer.queries,[])
        job.step(peer,40);self.assertEqual(response.get_nowait(),4)

    def test_paused_fraction_seek_targets_only_the_owned_spare(self):
        from hyphy_engine.playback import Action
        from hyphy_engine.virtualdj_playback import native_action

        seek = native_action(Action('seek_fraction_if_paused',3,(.25,)))
        self.assertEqual(seek,'deck 3 play ? nothing : deck 3 goto 25.000000000%')
        self.assertTrue(allowed(seek,True,3))
        self.assertFalse(allowed(seek,True,4))
        self.assertFalse(allowed(seek+' & deck 3 play',True,3))
        self.assertFalse(allowed(seek.replace('25.','100.').replace('000%','001%'),True,3))

        peer = Peer()
        job = self.job()
        job.acquire(peer)
        job.thread = Mock()
        job.loaded = identity('test')
        peer.values['deck 3 loaded'] = True
        peer.commands.clear()
        first = queue.Queue()
        job.pending.put(('send',seek,None,first))
        job.step(peer,40)
        self.assertIsNone(first.get_nowait())
        self.assertEqual(peer.commands,[seek])

        peer.values['deck 3 get_filepath'] = 'operator recording'
        second = queue.Queue()
        job.pending.put(('send',seek,None,second))
        job.step(peer,40)
        self.assertIsInstance(second.get_nowait(),BridgeError)
        self.assertEqual(peer.commands,[seek])

    def test_optional_cue_mailbox_preserves_ordinary_runway_after_queueing(self):
        from contextlib import contextmanager
        from hyphy_engine.background_analysis import OptionalCueBudgetReached

        now = 20.0
        peer = Peer()
        job = self.job()
        job.acquire(peer)
        peer.commands.clear()
        job.thread = Mock()
        job.loaded = identity('test')
        sought = 'deck 3 goto 25%'
        deadlines = []

        @contextmanager
        def budget(cutoff):
            deadlines.append(cutoff)
            yield

        peer.native_deadline = budget
        with patch('hyphy_engine.background_analysis.time.monotonic', side_effect=lambda:now):
            job.clock(suspended=False,seconds_available=19)
            self.assertIsNone(job.begin_midtrack_cues())
            job.clock(suspended=False,seconds_available=21)
            cue_budget = job.begin_midtrack_cues()
            self.assertEqual(job.guard_optional_cue(cue_budget),24)
            positive = queue.Queue()
            job.pending.put(('send',sought,None,positive,cue_budget))
            job.step(peer,21)
            self.assertIsNone(positive.get_nowait())
            self.assertEqual(deadlines,[24])

            shrinking = queue.Queue()
            job.pending.put(('send',sought,None,shrinking,cue_budget))
            now = 21.0
            job.step(peer,15)
            self.assertIsInstance(shrinking.get_nowait(),OptionalCueBudgetReached)
            self.assertEqual(peer.commands,[sought])

            resumed = queue.Queue()
            job.pending.put(('query','get_decks',None,resumed,cue_budget))
            now = 22.0
            job.step(peer,40)
            self.assertIsInstance(resumed.get_nowait(),OptionalCueBudgetReached)

            replacement = job.begin_midtrack_cues()
            self.assertEqual(job.guard_optional_cue(replacement),26)
            with self.assertRaises(OptionalCueBudgetReached):
                job.guard_optional_cue(cue_budget)
            expired = queue.Queue()
            job.pending.put(('query','get_decks',None,expired,replacement))
            now = 26.0
            job.step(peer,40)
            self.assertIsInstance(expired.get_nowait(),OptionalCueBudgetReached)
            self.assertEqual(deadlines,[24])

    def test_optional_cue_mailbox_distinguishes_guard_reads_from_dispatch_errors(self):
        from contextlib import nullcontext
        from hyphy_engine.background_analysis import OptionalCueReadUnavailable

        peer = Peer()
        job = self.job()
        job.acquire(peer)
        job.loaded = identity('test')
        peer.native_deadline = lambda cutoff: nullcontext()
        job.clock(suspended=False,seconds_available=40)
        cue_budget = job.begin_midtrack_cues()
        seek = 'deck 3 goto 25%'
        read = peer.query

        for getter in ('deck 3 play', 'deck 3 get_filepath'):
            with self.subTest(getter=getter):
                def timeout(script, kind=None):
                    if script == getter:
                        raise PlaybackReadTimeout('Missing read')
                    return read(script,kind)

                with (patch.object(peer,'query',side_effect=timeout),
                      patch.object(peer,'send') as send,
                      self.assertRaises(OptionalCueReadUnavailable)):
                    job.service_optional_cue(peer,'send',seek,None,cue_budget)
                send.assert_not_called()

        with (patch.object(peer,'send',side_effect=PlaybackReadTimeout('Dispatch error')) as send,
              self.assertRaisesRegex(PlaybackReadTimeout,'Dispatch error')):
            job.service_optional_cue(peer,'send',seek,None,cue_budget)
        send.assert_called_once_with(seek)
        peer.values['deck 3 get_filepath'] = 'changed'
        with self.assertRaisesRegex(BridgeError,'recording changed'):
            job.service_optional_cue(peer,'send',seek,None,cue_budget)

    def test_provisional_spare_authority_is_checked_after_native_read_before_write(self):
        peer=Peer();job=self.job();job.acquire(peer);job.thread=Mock();peer.commands.clear()
        original=peer.query
        revoked=False

        def query(script, kind=None):
            nonlocal revoked
            if script=='deck 3 pfl':revoked=True
            return original(script,kind)

        def authorize():
            if revoked:raise BridgeError('Operator changed direction.')

        peer.query=query;job.authorize=authorize
        response=queue.Queue();job.pending.put(('send','deck 3 goto 40%',None,response))
        job.step(peer,40)
        self.assertIsInstance(response.get_nowait(),BridgeError)
        self.assertEqual(peer.commands,[])
        job.close(peer)
        self.assertEqual(peer.values['deck 3 volume'],1)
    def test_socketless_client_unblocks_on_cancel(self):
        job=self.job();result=[]
        def run():
            try:MailboxClient(job).query('get_decks')
            except AnalysisCancelled:result.append('cancelled')
        thread=threading.Thread(target=run);thread.start();time.sleep(.02);job.cancelled.set();thread.join(.5)
        self.assertEqual(result,['cancelled']);self.assertFalse(thread.is_alive())
    def test_foreground_catalog_change_reselects_without_loading_the_wrong_row(self):
        peer=Peer();peer.values['deck 3 volume']=0;job=self.job();job.thread=Mock()
        response=queue.Queue();job.pending.put(('load','',{'track':{},'browserEpoch':0},response))
        job.invalidate_catalog();job.step(peer,40)
        self.assertIsInstance(response.get_nowait(),BridgeError);self.assertEqual(peer.commands,[])
        helper=Mock();helper.folder={'id':'current-scope'};track={'engine':{'selection_id':identity('test')}}
        helper.locate_for_load.side_effect=lambda *a, **k:job.invalidate_catalog() if helper.locate_for_load.call_count==1 else None
        sent=[]
        def request(kind,script,arg):
            if kind=='isolate-loaded':return
            if arg['browserEpoch']!=job.browser_epoch:
                from hyphy_engine.background_analysis import CatalogInterrupted
                raise CatalogInterrupted('Yielded')
            sent.append(arg)
        job.request=request;job.wait=lambda seconds:None;peer.values.update({'deck 3 loaded':True,'deck 3 deck_has_error':False})
        job.load(helper,peer,track,3)
        self.assertEqual(helper.locate_for_load.call_count,2);self.assertEqual(len(sent),1)
    def test_background_load_uses_verified_search_scope_instead_of_origin_folder(self):
        peer=Peer();job=self.job();job.acquire(peer);job.thread=Mock()
        track={'engine':{'selection_id':identity('test'),'folder_id':'old-origin'}}
        response=queue.Queue();job.pending.put(('load','',{'track':track,'browserEpoch':0,'folderId':'current-scope'},response))
        with patch('hyphy_engine.vdj_catalog.require_selection') as guard:
            job.step(peer,40)
        self.assertIsNone(response.get_nowait())
        guard.assert_called_once_with(peer,identity('test'),'current-scope')
        self.assertIn('deck 3 play ? nothing : deck 3 load',peer.commands)

    def test_scoped_spare_load_checks_authority_after_last_browser_read(self):
        peer=Peer();job=self.job();job.acquire(peer);job.thread=Mock()
        track={'engine':{'selection_id':identity('test')}}
        response=queue.Queue();job.pending.put(('load','',{'track':track,'browserEpoch':0,'folderId':'current-source'},response))
        changed=False

        def authorize():
            if changed:raise BridgeError('Timed direction changed.')

        def selected(*_):
            nonlocal changed
            changed=True

        job.authorize=authorize
        peer.commands.clear()
        with patch('hyphy_engine.vdj_catalog.require_selection',side_effect=selected):
            job.step(peer,40)
        self.assertIsInstance(response.get_nowait(),BridgeError)
        self.assertEqual(peer.commands,[])
        self.assertEqual(job.load_dispatches,0)
        self.assertIsNone(job.requested_load)

    def test_rpc_scope_rejects_transport_live_decks_and_unscoped_audio(self):
        for script in ('deck 1 load','deck 2 pause','deck 3 play','play','crossfader 50%','deck 3 goto 50% & deck 1 play'):
            self.assertFalse(allowed(script,True),script)
        for script in ('deck 3 effect_button 1 1','deck 3 goto 40%','search "Fixture Artist"'):
            self.assertTrue(allowed(script,True),script)
    def test_decoder_readback_timeout_does_not_repeat_the_load(self):
        job=self.job();job.wait=lambda seconds:None
        helper=Mock();helper.folder={'id':'current-scope'};helper.locate_for_load.return_value=None;sent=[];job.request=lambda *args:sent.append(args)
        track={'engine':{'selection_id':identity('test')}}
        class DecodingPeer:
            pending=True
            def query(self,script,kind=None):
                if self.pending:
                    self.pending=False;raise BridgeError('Decoder busy')
                return {'deck 3 deck_has_error':False,'deck 3 loaded':True,
                        'deck 3 get_filepath':'test'}[script]
        job.load(helper,DecodingPeer(),track,3)
        helper.locate_for_load.assert_called_once()
        self.assertEqual([call[0] for call in sent],['load','isolate-loaded'])
        self.assertEqual(sent[0][0],'load')
        self.assertEqual(job.loaded,track['engine']['selection_id'])
    def test_loaded_spare_with_persistent_missing_filepath_retains_one_load(self):
        for native_reason in ('no-reply', 'not-loaded', 'error', 'different'):
            with self.subTest(native_reason=native_reason):
                job = self.job()
                job.owned = True
                clock = [0.0]
                job.clock = lambda: clock[0]
                job.wait = lambda seconds: clock.__setitem__(0, clock[0]+seconds)
                helper = Mock()
                helper.folder = {'id':'scope'}
                helper.locate_for_load.return_value = None
                track = {'engine':{'selection_id':identity('test')}}
                sent = []

                def request(kind, _script, arg):
                    sent.append(kind)
                    job.requested_load = arg['track']['engine']['selection_id']
                    job.load_dispatches += 1

                class DecodingPeer:
                    def query(self, script, kind=None):
                        if script == 'deck 3 get_filepath':
                            if native_reason != 'different':raise PlaybackReadTimeout('silent get_filepath')
                            return 'other recording'
                        return {'deck 3 loaded': native_reason != 'not-loaded',
                                'deck 3 deck_has_error': native_reason == 'error'}[script]

                job.request = request
                with self.assertRaises(BridgeError) as caught:
                    job.load(helper, DecodingPeer(), track, 3)
                self.assertEqual(isinstance(caught.exception, SpareLoadIdentityUnconfirmed), native_reason=='no-reply')
                helper.locate_for_load.assert_called_once()
                self.assertEqual(sent, ['load'])
                self.assertIsNone(job.loaded)
                self.assertEqual(job.cleanup_descriptors()[0]['selectionId'], identity('test'))

    def test_native_stream_rejection_is_exact_and_never_replays_load(self):
        expected = identity('test')
        for loaded, path, error in ((False,'',SpareStreamRejected), (True,'operator',BridgeError)):
            with self.subTest(loaded=loaded,path=path):
                peer = Peer()
                job = self.job()
                job.acquire(peer)
                peer.values.update({'deck 3 deck_has_error':True,'deck 3 loaded':loaded,
                                    'deck 3 get_filepath':path})
                helper = Mock()
                helper.folder = {'id':'current-scope'}
                helper.locate_for_load.return_value = None
                job.wait = Mock()
                job.requested_load = expected
                job.request = Mock()
                with self.assertRaises(error) as failed:
                    job.load(helper,peer,{'engine':{'selection_id':expected}},3)
                self.assertIs(type(failed.exception),error)
                job.request.assert_called_once()

    def test_missing_end_marker_requires_typed_failure_and_owned_loaded_identity(self):
        from hyphy_engine.audio_analysis import AudioEndMarkerMissing

        track = {'id': 'test', 'title': 'Test', 'engine': {'selection_id': identity('test')}}
        message = 'A native end-of-sound marker is required before scanning this recording.'
        for owned, loaded, error, expected in (
                (True, identity('test'), AudioEndMarkerMissing(message), 'test'),
                (True, identity('test'), BridgeError(message), None),
                (False, identity('test'), AudioEndMarkerMissing(message), None),
                (True, identity('other'), AudioEndMarkerMissing(message), None)):
            with self.subTest(owned=owned, loaded=loaded, typed=type(error)):
                job = BackgroundAnalysis(DJSession(threading.Lock()), 'revision', [track])
                job.owned, job.loaded = owned, loaded
                with patch.object(DJSession, 'analyze_deck', return_value=track), \
                        patch('hyphy_engine.background_analysis.track_analysis', return_value={'tracks': [{'points': []}]}), \
                        patch('hyphy_engine.background_analysis.scan_track', side_effect=error):
                    job.run()
                self.assertEqual(job.end_marker_miss, expected)
                self.assertIsNone(job.analysis_miss)
                self.assertIsNone(job.catalog_miss)

    def test_metadata_recheck_failure_does_not_change_provider_availability(self):
        from hyphy_engine.cue_planner import LimitedAudio
        from hyphy_engine.vdj_session import RecordingUnavailable

        sid = identity('test')
        track = {'id':'virtualdj:'+sid,'title':'Test','engine':{'selection_id':sid}}
        for error in (RecordingUnavailable('Exact lookup failed.'),LimitedAudio('Decoded audio limited.')):
            for owned in (True,False):
                with self.subTest(error=type(error),owned=owned):
                    session = DJSession(threading.Lock())
                    session.update(queuedUpdate={'id':'revision','metadataRecheckId':track['id']})
                    job = BackgroundAnalysis(session,'revision',[track])
                    job.owned,job.loaded = owned,sid
                    with patch.object(DJSession,'analyze_deck',side_effect=error):
                        job.run()
                    self.assertIsNone(session.availability.blocked(track['id']))
                    self.assertEqual(job.analysis_miss,track['id'] if owned and isinstance(error,LimitedAudio) else None)
                    self.assertEqual(job.catalog_miss,track['id'] if isinstance(error,RecordingUnavailable) else None)

    def test_empty_work_list_reuses_evidence_without_reserving_deck(self):
        peer=Peer();job=BackgroundAnalysis(DJSession(threading.Lock()),'rev',[]);job.step(peer,40)
        self.assertTrue(job.done);self.assertFalse(peer.commands);self.assertFalse(peer.queries)
    def test_finished_or_replaced_queue_cancels_analysis_before_another_command(self):
        s=DJSession(threading.Lock());job=self.job();job.close=Mock();s.background_job=job
        s.service_background(None,11);job.close.assert_not_called()
        s.service_background(None,20);job.close.assert_called_once();self.assertIsNone(s.background_job)

    def test_complete_two_scan_verification_runs_only_on_isolated_deck_while_ab_play(self):
        import tempfile
        from pathlib import Path
        from test_audio_analysis import Peer as AudioPeer,TRACK
        from hyphy_engine.audio_analysis import scan_track,verified_energy
        class IsolatedPeer(AudioPeer):
            def query(self,script,kind=None):
                if script=='get_decks':return 4
                if script=='deck 3 get_deck':return 3
                if script=='deck 3 volume':return 0
                if script=='deck 3 pfl':return False
                if script=='deck 3 play':return False
                self.assert_scope(script)
                return super().query(script.replace('deck 3','deck 1'),kind)
            def assert_scope(self,script):
                if 'deck 1' in script or 'deck 2' in script:raise AssertionError('Protected decks addressed')
            def send(self,script):
                self.assert_scope(script);super().send(script.replace('deck 3','deck 1'))
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);peer=IsolatedPeer(root);peer.playing=True
            result=scan_track(peer,TRACK,9.8,root=root,clock=peer.clock,wait=peer.wait,deck=3)
            self.assertGreaterEqual(result['passes'],2)
            self.assertTrue(peer.playing);self.assertFalse(peer.active);self.assertEqual(peer.effect,'Flanger')
            self.assertEqual(verified_energy(TRACK['engine']['selection_id'],10,root)['coverage'],1)

    def test_background_missing_waveform_refreshes_source_before_measuring_cues(self):
        track={'id':'virtualdj:'+'a'*64,'title':'Test','bpm':125,'engine':{'selection_id':'a'*64}}
        old={'duration':10,'points':[{'label':'realEnd','seconds':9.8}],'energyMap':{'reportDigest':'old'}}
        fresh={**old,'energyMap':{'reportDigest':'fresh'}}
        job=BackgroundAnalysis(DJSession(threading.Lock()),'revision',[track]);sequence=[]
        def scan(client,t,end,**kwargs):
            self.assertEqual(kwargs['deck'],3);sequence.append('features')
        def waveform(client,t,evidence,**kwargs):
            self.assertEqual(evidence['energyMap']['reportDigest'],'fresh');self.assertEqual(kwargs['deck'],3);sequence.append('waveform')
        def cues(client,t,evidence,*args,**kwargs):
            self.assertEqual(evidence['energyMap']['reportDigest'],'fresh');self.assertEqual(kwargs['deck'],3);sequence.append('cues');return [{'verified':True}]
        with patch.object(DJSession,'analyze_deck',return_value=track), \
             patch.object(DJSession,'measure_cues',side_effect=cues), \
             patch('hyphy_engine.background_analysis.track_analysis',side_effect=[{'tracks':[old]},{'tracks':[fresh]}]), \
             patch('hyphy_engine.background_analysis.verified_waveform',return_value=None), \
             patch('hyphy_engine.background_analysis.scan_track',side_effect=scan), \
             patch('hyphy_engine.background_analysis.scan_waveform',side_effect=waveform):
            job.run()
        self.assertIsNone(job.error);self.assertEqual(job.status,'complete')
        self.assertEqual(sequence,['features','waveform','cues'])
        self.assertEqual(job.result[0]['energyMap']['reportDigest'],'fresh')

    def test_timed_refill_still_verifies_audio_and_cues_without_display_waveform(self):
        track = {'id':'virtualdj:'+'a'*64,'title':'Test','bpm':125,'engine':{'selection_id':'a'*64}}
        cold = {'duration':10,'points':[{'label':'realEnd','seconds':9.8}]}
        verified = {**cold,'energyMap':{'reportDigest':'fresh'}}
        session = DJSession(threading.Lock())
        session.update(entryCadence=[60,30])
        job = BackgroundAnalysis(session,'revision',[track])
        with patch.object(DJSession,'analyze_deck',return_value=track), \
             patch.object(DJSession,'measure_cues',return_value=[{'replayVerified':True}]) as cues, \
             patch('hyphy_engine.background_analysis.track_analysis',side_effect=[{'tracks':[cold]},{'tracks':[verified]}]), \
             patch('hyphy_engine.background_analysis.scan_track') as features, \
             patch('hyphy_engine.background_analysis.scan_waveform') as waveform:
            job.run()
        features.assert_called_once()
        waveform.assert_not_called()
        self.assertEqual(cues.call_args.args[2]['energyMap'],verified['energyMap'])
        self.assertTrue(cues.call_args.kwargs['timed'])
        self.assertTrue(job.result[0]['timedPreparation'])

if __name__=='__main__':unittest.main()
