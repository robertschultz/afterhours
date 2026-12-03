"""State and guard regressions. Synthetic engine; live evidence is separate."""
from contextlib import contextmanager, nullcontext
import copy
import re
import threading
import unittest
from unittest.mock import Mock, patch
from hyphy_engine.dj_bridge import BridgeError
from hyphy_engine.vdj_session import DJSession, Cancelled, NativeStreamRejected, validate_order, number, search_terms, song_identity, segment_window
from test_vdj_catalog import CatalogPeer
from hyphy_engine.vdj_catalog import load_selected
from hyphy_engine.vdj_catalog import identity


def tracks():
    return [{'id':'a','bpm':120,'title':'A'},{'id':'b','bpm':124,'title':'B'},
            {'id':'c','bpm':140,'title':'C'}]


class SessionTests(unittest.TestCase):
    def test_agent_control_snapshot_preserves_exact_pair_and_terminal_error(self):
        from hyphy_engine import copilot_commands
        from hyphy_engine.dj_agent import execution_error
        from hyphy_engine.set_plan import played_pins

        session = DJSession(threading.Lock())
        session.state.update(order=tracks(), index=1, phase='error', startedAt=1, lastError=None,
                             executionPlan={'id': 'measured', 'selections': [{'trackId': 'b'}]},
                             setPins=['a', 'c'], events=[{'kind': 'error', 'text': 'Prior error.'},
                                                       {'kind': 'error', 'text': 'Current error.'}])
        full = session.snapshot()
        control = session.reconciliation_snapshot()
        self.assertEqual(copilot_commands.context(control), copilot_commands.context(full))
        self.assertEqual(execution_error(control), execution_error(full))
        self.assertEqual(played_pins(control), played_pins(full))
        self.assertNotIn('transitions', control)
        self.assertEqual(control['executionPlan'], {'id': 'measured'})
        mode = session.state['copilot']['mode']
        control['order'][1]['id'] = 'unrelated'
        control['copilot']['mode'] = 'off'
        self.assertEqual(session.state['order'][1]['id'], 'b')
        self.assertEqual(session.state['copilot']['mode'], mode)

    def test_idle_agent_tick_skips_full_set_snapshot(self):
        from hyphy_engine.dj_agent import DJAgent

        session = DJSession(threading.Lock())
        agent = DJAgent(session, evaluator=Mock())
        session.state.update(active=True, phase='playing', index=1, order=tracks())
        with patch.object(session, 'snapshot', side_effect=AssertionError('Whole session copied during idle tick')):
            agent.tick()
        agent.evaluator.assert_not_called()

    def test_spare_deck_cue_is_rechecked_at_all_measured_timestamps(self):
        session = DJSession(threading.Lock())
        cue = {'id':'cue', 'anchorBeat':0, 'entryBeat':16, 'exitBeat':80, 'endBeat':112,
               'entrySeconds':20, 'introEndSeconds':36, 'exitSeconds':52, 'endSeconds':68,
               'maxBlendBeats':32, 'recordingDuration':100, 'replayVerified':True}
        track = {'engine':{'selection_id':identity('exact')}}
        client = Mock()
        position = 0

        def seek(command):
            nonlocal position
            position = float(command.split()[-1].removesuffix('%'))

        def query(command, kind=None):
            match command.split(' ',2)[-1]:
                case 'play': return False
                case 'get_filepath': return 'exact'
                case 'get_time elapsed absolute': return position * 1000
                case 'get_beatpos': return 16 + (position - 20) * 2 + 24
            raise AssertionError(command)

        client.send.side_effect = seek
        client.query.side_effect = query
        with patch.object(session,'wait_observed'):
            verified, = session.recheck_cue_grid(client,2,track,{'cueCandidates':[cue]},24)
            self.assertEqual(client.send.call_count,4)
            self.assertEqual((verified['entryBeat'],verified['exitBeat'],verified['endBeat']),(40,104,136))
            self.assertEqual(verified['entrySeconds'],20)
            self.assertEqual(cue['entryBeat'],16)
            client.query.side_effect = lambda command, kind=None: (
                110 if command.endswith('get_beatpos') and position==52 else query(command,kind))
            self.assertEqual(session.recheck_cue_grid(client,2,track,{'cueCandidates':[cue]},24),[])

    def padded_cue_fixture(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from test_audio_analysis import LOCATOR, SID, Peer, report
        from hyphy_engine.audio_analysis import read_scan, scan_track, verified_energy

        saved, decoded = 137.14, 137.682
        root = Path(self.enterContext(TemporaryDirectory()))
        data = report()
        frames = round(decoded*data['sampleRate'])
        data.update(duration=decoded,totalFrames=frames,coveredFrames=frames)
        prototype = data['features'][0]
        data['features'] = [{**prototype,'seconds':i/2,'duration':min(.5,decoded-i/2),
                             'rmsDb':-20 if i<272 else -80} for i in range(276)]
        peer = Peer(root)
        track = {'id':'virtualdj:'+SID,'title':'Quiet decoder padding fixture','artist':'Fixture',
                 'bpm':128.0023193359375,'camelot':'4B','engine':{'selection_id':SID}}
        end = 135.590667
        with patch('test_audio_analysis.report',side_effect=lambda:copy.deepcopy(data)):
            scan_track(peer,track,end,root=root,clock=peer.clock,wait=peer.wait)
        energy = verified_energy(SID,saved,root,require_duration_match=True)
        self.enterContext(patch('hyphy_engine.cue_planner.read_scan',side_effect=lambda sid:read_scan(sid,root)))
        self.enterContext(patch('hyphy_engine.vdj_session.verified_energy',side_effect=lambda sid,length:verified_energy(sid,length,root)))
        evidence = {'id':track['id'],'title':track['title'],'duration':saved,'energyMap':energy,
                    'points':[{'label':'realEnd','seconds':end}],'variableTempo':False}
        session = DJSession(threading.Lock())
        self.addCleanup(session.crate.close)
        self.enterContext(patch.object(session,'sleep'))
        self.enterContext(patch.object(session,'wait_observed'))
        self.enterContext(patch.object(session,'match_tempo'))
        return session,track,evidence,LOCATOR

    def fraction_peer(self, track, locator, *, scale=137.682, deck=1, offset=0, read_duration=True):
        from types import SimpleNamespace

        anchor = 15.6
        period = 60/track['bpm']
        peer = SimpleNamespace(position=anchor,commands=[],playing=False,locator=locator)
        def duration():
            if not read_duration:
                raise BridgeError('No absolute duration read')
            return round(scale*1000)
        peer.duration = duration
        def query(command,kind=None):
            if command in (f'deck {deck} play','deck 2 play'):
                return peer.playing
            fields = {f'deck {deck} get_time elapsed absolute':lambda:round(peer.position*1000),
                      f'deck {deck} get_time total absolute':lambda:peer.duration(),
                      f'deck {deck} get_beatpos':lambda:(peer.position-anchor)/period+.0+offset,
                      f'deck {deck} get_filepath':lambda:peer.locator}
            return fields[command]()
        def send(command):
            peer.commands.append(command)
            if command == f'deck {deck} goto_first_beat':
                peer.position = anchor
            elif command.startswith(f'deck {deck} goto +'):
                peer.position += int(command.rsplit('+',1)[1])*period
            elif command == f'deck {deck} master_tempo on':
                return
            elif command.startswith(f'deck {deck} play ? nothing : deck {deck} goto '):
                if not peer.playing:
                    peer.position = float(command.split()[-1][:-1])*scale/100
            elif command.startswith(f'deck {deck} goto '):
                peer.position = float(command.split()[-1][:-1])*scale/100
            else:
                raise AssertionError(command)
        peer.query,peer.send = query,send
        return peer

    def test_all_mix_cadences_use_bounded_native_cues_and_measured_keeps_a_longer_phrase(self):
        from hyphy_engine.dj_settings import MIX_CADENCE_SECONDS

        session,track,evidence,locator=self.padded_cue_fixture()
        spans={}
        for mode,seconds in MIX_CADENCE_SECONDS.items():
            with self.subTest(mode=mode):
                peer=self.fraction_peer(track,locator)
                cues=session.measure_cues(peer,track,evidence,track['bpm'],seconds,timed=mode!='measured')
                self.assertTrue(cues)
                for cue in cues:
                    self.assertTrue(cue['replayVerified'])
                    self.assertLess(cue['entrySeconds'],cue['exitSeconds'])
                    self.assertLess(cue['exitSeconds'],cue['endSeconds'])
                    self.assertLessEqual(cue['endSeconds'],evidence['points'][0]['seconds'])
                spans[mode]=max(cue['exitSeconds']-cue['entrySeconds'] for cue in cues)
        self.assertAlmostEqual(spans['test-30'],30,delta=4)
        self.assertAlmostEqual(spans['test-60'],60,delta=4)
        self.assertGreater(spans['measured'],spans['test-60']+20)

    def test_quiet_padding_replays_later_cues_with_native_fraction_duration(self):
        from hyphy_engine import copilot_commands

        session,track,evidence,locator = self.padded_cue_fixture()
        test_bpm = 118.75
        baseline = self.fraction_peer(track,locator,read_duration=False)
        previous = session.measure_cues(baseline,track,evidence,track['bpm'],30,timed=True)
        self.assertEqual([cue['offsetBeats'] for cue in previous],[0,16])
        self.assertTrue(all('seekCalibration' not in cue for cue in previous))
        old_exit = copilot_commands.verified_outro(previous,20,test_bpm,8,allow_bar_shift=True)
        self.assertAlmostEqual(old_exit['exitBeat'],104,places=3)

        paused = self.fraction_peer(track,locator)
        cues = session.measure_cues(paused,track,evidence,track['bpm'],30,timed=True)
        self.assertIn(32,[cue['offsetBeats'] for cue in cues])
        chosen = copilot_commands.verified_outro(cues,20,test_bpm,8,allow_bar_shift=True)
        self.assertAlmostEqual(chosen['exitBeat'],120,places=3)
        self.assertAlmostEqual(chosen['exitBeat']*60/test_bpm,60.632,places=3)
        self.assertEqual(cues[0]['recordingDuration'],137.14)
        self.assertEqual(cues[0]['seekCalibration'],{'duration':137.682,'reportDigest':evidence['energyMap']['reportDigest']})
        self.assertTrue(any('play ? nothing : deck 1 goto ' in command for command in paused.commands))

        cue = next(row for row in cues if row['offsetBeats']==32)
        # The isolated recording and the later performance deck can expose
        # different supported denominators. Re-read the exact paused target.
        target = self.fraction_peer(track,locator,scale=137.14,deck=2)
        session.prepare_deck(target,track,2,test_bpm,cue=cue,checked=track)
        self.assertAlmostEqual(target.position,cue['entrySeconds'],places=3)
        session.match_tempo.assert_called_once_with(target,track,2,test_bpm)
        self.assertEqual(len([cmd for cmd in target.commands if 'goto ' in cmd]),1)

        shifted = self.fraction_peer(track,locator,deck=2,offset=24)
        replayed, = session.recheck_cue_grid(shifted,2,track,{'cueCandidates':[cue]},24)
        self.assertAlmostEqual(replayed['entryBeat'],cue['entryBeat']+24,places=3)
        self.assertEqual(replayed['seekCalibration'],cue['seekCalibration'])
        self.assertEqual(len(shifted.commands),4)
        self.assertTrue(all(cmd.startswith('deck 2 play ? nothing : deck 2 goto ') for cmd in shifted.commands))

    def test_calibrated_cue_guards_uncertain_duration_identity_and_lease_before_writes(self):
        from hyphy_engine.vdj_session import TimedRefillRevoked

        session,track,evidence,locator = self.padded_cue_fixture()
        saved_peer = self.fraction_peer(track,locator)
        cues = session.measure_cues(saved_peer,track,evidence,track['bpm'],30,timed=True)
        cue = next(row for row in cues if row['offsetBeats']==32)
        for problem in ('unknown scale','unavailable','unstable','identity','playing','revoked','wrong receipt'):
            with self.subTest(problem=problem):
                changed = copy.deepcopy(cue)
                target = self.fraction_peer(track,locator,deck=2,
                                            scale=138.15 if problem=='unknown scale' else 137.682,
                                            read_duration=problem!='unavailable')
                reads = []
                plain = target.duration
                def duration():
                    reads.append(True)
                    if problem=='unstable':
                        return 137682+len(reads)*50
                    if len(reads)==2:
                        if problem=='identity':target.locator = 'different exact recording'
                        if problem=='playing':target.playing = True
                    return plain()
                target.duration = duration
                def authorize():
                    if problem=='revoked' and len(reads)>=2:
                        raise TimedRefillRevoked('Automatic lease was revoked')
                if problem=='wrong receipt':
                    changed['seekCalibration']['reportDigest'] = 'changed'
                with session.preparation_authority(authorize), self.assertRaises(BridgeError):
                    session.prepare_deck(target,track,2,118.75,cue=changed,checked=track)
                self.assertEqual(target.commands,[])
        session.match_tempo.assert_not_called()

    def test_calibration_keeps_cue_readback_tolerance_and_refreshes_only_padded_timed_cache(self):
        from hyphy_engine import cue_planner
        from hyphy_engine.preparation_pool import PreparationPool

        session,track,evidence,locator = self.padded_cue_fixture()
        peer = self.fraction_peer(track,locator)
        cues = session.measure_cues(peer,track,evidence,track['bpm'],30,timed=True)
        cue = next(row for row in cues if row['offsetBeats']==32)
        session.update(entryCadence=[30,60],secondsPerTrack=30)
        cached = {**evidence,'cueCandidates':[cue],'preparationSeconds':30,'timedPreparation':True}
        old_pool = PreparationPool(session,'old',[track],{track['id']:cached})
        self.assertEqual(old_pool.pending,[track])
        current = {**cached,'cueSeekVersion':cue_planner.CUE_SEEK_VERSION}
        current_pool = PreparationPool(session,'current',[track],{track['id']:current})
        self.assertEqual(current_pool.result,[current])
        usual = {**cached,'energyMap':{**evidence['energyMap'],'duration':137.14}}
        self.assertTrue(cue_planner.cached_cue_preparation(usual,30,True))

        target = self.fraction_peer(track,locator,deck=2)
        send = target.send
        def drift(command):
            send(command)
            if 'goto ' in command:
                target.position += .12  # The time fits, but the beat has moved beyond .2.
        target.send = drift
        with self.assertRaisesRegex(BridgeError,'selected cue moved'):
            session.prepare_deck(target,track,2,118.75,cue=cue,checked=track)
        session.match_tempo.assert_not_called()
        self.assertEqual(len([cmd for cmd in target.commands if 'goto ' in cmd]),1)

    def test_key_change_keeps_exact_preparation_but_invalidates_partial_fit(self):
        session = DJSession(threading.Lock())
        current, cued, upcoming = tracks()
        session.state['queuedUpdate'] = {
            'id':'refill', 'status':'ready', 'tracks':[current,cued,upcoming],
            'partialTracks':[current,cued], 'partialPrepared':{'oldKey':True},
            'prepared':{'oldKey':True},
        }
        job = Mock(revision='refill')
        session.background_job = job

        session.refresh_preparing_queue([current, {**cued,'camelot':'2A'}])

        queue = session.state['queuedUpdate']
        self.assertIs(session.background_job, job)
        self.assertEqual(queue['id'], 'refill')
        self.assertEqual(queue['status'], 'analyzing')
        self.assertEqual(queue['tracks'][1]['camelot'], '2A')
        self.assertEqual(queue['tracks'][2], upcoming)
        self.assertIsNone(queue['prepared'])
        self.assertNotIn('partialTracks', queue)
        self.assertNotIn('partialPrepared', queue)

    def test_control_state_is_a_small_isolated_cache_read(self):
        s=DJSession(threading.Lock())
        telemetry={'sampledAt':123,'crossfader':.25,'decks':[{'deck':1,'playing':False,'controls':{'volume':.8}}]}
        s.update(telemetry=telemetry,candidates=[{'id':'large-library','data':'x'*100000}],analysis={'data':'y'*100000})
        # A control read must not copy the library, map the program, or request
        # a new OSC sample. It remains available while the engine owns OSC.
        with patch.object(s,'snapshot',side_effect=AssertionError('full snapshot')),patch.object(s,'program',side_effect=AssertionError('full program')),patch.object(s,'factory',side_effect=AssertionError('OSC')):
            with s.control_lock:
                reading=s.control_state()
        self.assertEqual(set(reading),{'sessionId','telemetry'})
        self.assertEqual(reading['sessionId'],s.state['id'])
        self.assertEqual(reading['telemetry'],telemetry)
        reading['telemetry']['decks'][0]['controls']['volume']=0
        self.assertEqual(s.state['telemetry']['decks'][0]['controls']['volume'],.8)

    def test_control_state_preserves_absent_readings_and_new_session_identity(self):
        s=DJSession(threading.Lock())
        before=s.control_state()
        self.assertIsNone(before['telemetry'])
        s.new_set()
        after=s.control_state()
        self.assertNotEqual(after['sessionId'],before['sessionId'])
        self.assertIsNone(after['telemetry'])

    def test_worker_waits_for_read_only_poll_without_losing_or_replaying_command(self):
        commands=[]
        class Peer:
            def __enter__(self):return self
            def __exit__(self,*args):pass
        control=threading.Lock();control.acquire()
        s=DJSession(control,client_factory=lambda *args,**kwargs:Peer());s.observing=True
        s._launch(lambda client:commands.append('prepare-once'),'preparing')
        self.assertTrue(s.snapshot()['active']);self.assertEqual(commands,[])
        with self.assertRaisesRegex(ValueError,'already running'):
            s._launch(lambda client:commands.append('duplicate'),'preparing')
        with s.lock:s.observing=False;control.release()
        s.worker.join(2)
        self.assertFalse(s.worker.is_alive());self.assertEqual(commands,['prepare-once'])
        self.assertFalse(s.snapshot()['active'])

    def test_relocated_record_waits_for_native_browser_selection(self):
        s=DJSession(threading.Lock());s.folder={'id':'folder'}
        track={'id':'record','engine':{'selection_id':'wanted'}}
        s.positions={'record':{'query':'Daft Punk','position':0}}
        state={'row':0,'pending':False};rows=['first','wanted']
        def send(client,script):
            if script=='browser_scroll +1':state['pending']=True
            elif 'top' in script:state['row']=0
        def settle(seconds):
            if state['pending']:state.update(row=min(1,state['row']+1),pending=False)
        with patch('hyphy_engine.vdj_catalog.folder_state',return_value={'id':'folder'}),patch('hyphy_engine.vdj_catalog.selection',side_effect=lambda c:{'id':rows[state['row']]}),patch.object(s,'q',return_value=2),patch.object(s,'send',side_effect=send),patch.object(s,'sleep',side_effect=settle),patch.object(s,'wait_observed'),patch.object(s,'service_telemetry'):
            s.select(None,track)
        self.assertEqual(s.positions['record']['position'],1)

    def test_guarded_stop_requires_exact_active_session_timestamp_and_nonce(self):
        for phase, started in (('loading', None), ('playing', 100.0)):
            with self.subTest(phase=phase):
                session = DJSession(threading.Lock())
                nonce = 'a'*32
                session.update(phase=phase,active=True,startedAt=started,startRequestId=nonce)
                owner = {'sessionId':session.state['id'],'startedAt':started,'startRequestId':nonce}
                invalid = [None, {**owner,'sessionId':'foreign'}, {**owner,'startRequestId':'b'*32},
                           {**owner,'startedAt':101.0},{**owner,'startedAt':True}]
                if phase=='loading':invalid += [{'sessionId':owner['sessionId'],'startedAt':None}]
                before = session.snapshot()
                for expected in invalid:
                    with self.assertRaisesRegex(ValueError,'No control was sent'):
                        session.stop(expected=expected)
                    self.assertEqual(session.snapshot(),before)
                    self.assertFalse(session.cancel.is_set())
                    self.assertFalse(session.stop_audio)
                if phase=='playing':
                    session.update(phase='loading')
                    with self.assertRaisesRegex(ValueError,'owner changed'):
                        session.stop(expected=owner)
                    session.update(phase=phase)
                session.stop(expected=owner)
                self.assertTrue(session.cancel.is_set())
                self.assertTrue(session.stop_audio)
                session.cancel.clear()
                session.update(active=False,phase='takeover')
                with patch.object(session,'_launch') as launch:
                    with self.assertRaisesRegex(ValueError,'owner changed'):
                        session.stop(expected=owner)
                    launch.assert_not_called()
                self.assertFalse(session.cancel.is_set())

    def test_guarded_pending_stop_uses_the_native_pause_readback_without_inventing_run_end(self):
        commands = []
        class Peer:
            def __enter__(self):return self
            def __exit__(self,*_args):pass
            def send(self,script):commands.append(script)
            def query(self,_script,_kind=None):return False

        session = DJSession(threading.Lock(),client_factory=lambda *args,**kwargs:Peer())
        nonce = 'a'*32
        session.update(startedAt=None,endedAt=None,startRequestId=nonce,
                       telemetry={'decks':[{'deck':1,'playing':False},{'deck':2,'playing':False}]})
        waiting = threading.Event()

        def pending(_client):
            waiting.set()
            session.cancel.wait(1)
            session.check()

        session._launch(pending,'loading')
        self.assertTrue(waiting.wait(1))
        owner = {'sessionId':session.state['id'],'startedAt':None,'startRequestId':nonce}
        session.stop(expected=owner)
        session.worker.join(2)
        state = session.snapshot()
        self.assertEqual(commands,['deck 1 pause & deck 2 pause'])
        self.assertIsNone(state['endedAt'])
        stamp = state['scopedStop']['confirmedAt']
        self.assertIsInstance(stamp,float)
        self.assertEqual(state['scopedStop'],{**owner,'status':'paused','confirmedAt':stamp,'decks':[1,2]})
        self.assertEqual(state['phase'],'stopped')

    def test_scoped_opening_clock_failure_pauses_only_the_exact_owned_native_recording(self):
        for case in ('exact','foreign','operator','unconfirmed-pause','ambiguous-play'):
            with self.subTest(case=case):
                commands = []
                native = {'playing':False,'selected':'exact'}

                class Peer:
                    def __enter__(self):return self
                    def __exit__(self,*args):pass
                    def send(self,script):
                        commands.append(script)
                        if script == 'deck 1 play':
                            native['playing'] = True
                            if case == 'ambiguous-play':
                                raise BridgeError('Play dispatch returned no confirmation')
                        if script == 'deck 1 pause' and case != 'unconfirmed-pause':
                            native['playing'] = False

                session = DJSession(threading.Lock(),client_factory=lambda *args,**kwargs:Peer())
                track = {**tracks()[0],'engine':{'selection_id':'exact'}}
                owner = {'sessionId':session.state['id'],'startRequestId':'a'*32,'startedAt':None}
                session.update(startRequestId=owner['startRequestId'],startedAt=None,order=[track])

                def read(_client, field, deck=None):
                    if field == 'deck_count':return 4
                    if field == 'selection_id':return native['selected']
                    if field == 'playing':return native['playing'] if deck == 1 else deck == 4 and case == 'operator'
                    self.fail((field,deck))

                def fail_confirmation(*_):
                    if case == 'foreign':native['selected'] = 'different'
                    raise BridgeError('The native opening clock did not advance')

                with (patch.object(session,'read',side_effect=read),
                      patch('hyphy_engine.vdj_session.confirm_started',side_effect=fail_confirmation)):
                    session._launch(lambda client:session.confirm_scoped_opening(client,track,0,owner),'loading')
                    session.worker.join(2)
                state = session.snapshot()
                self.assertFalse(state['active'])
                self.assertEqual(state['phase'],'error')
                self.assertIsNone(state['startedAt'])
                self.assertEqual(commands.count('deck 1 play'),1)
                self.assertEqual(commands[1:],['deck 1 pause'] if case in ('exact','unconfirmed-pause') else [])
                self.assertEqual(state['scopedStartCleanup']['status'],'paused' if case=='exact' else 'manual-attention')
                self.assertEqual(state['scopedStartCleanup']['recordingId'],track['id'])
                with self.assertRaisesRegex(ValueError,'owner changed'):
                    session.stop(expected=owner)

    def test_control_state_copies_native_telemetry_with_its_current_start_scope(self):
        session = DJSession(threading.Lock())
        telemetry = {'sampledAt':101.0,'decks':[{'deck':1,'playing':True}]}
        session.update(startRequestId='a'*32,startedAt=100.0,telemetry=telemetry)
        witness = session.control_state(include_scope=True)
        session.update(startRequestId='b'*32,startedAt=102.0,telemetry=None)
        self.assertEqual(witness,{'sessionId':session.state['id'],'startedAt':100.0,
                                  'startRequestId':'a'*32,'telemetry':telemetry})

    def test_scoped_stop_and_the_first_native_play_dispatch_share_the_same_lock(self):
        sending = threading.Event()
        probed = threading.Event()
        stopped = threading.Event()
        dispatches = []
        admission = []

        class Peer:
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def query(self,_script,_kind=None):return False
            def send(self,script):
                if script == 'deck 1 play':
                    sending.set()
                    probed.wait(1)
                dispatches.append((script,session.cancel.is_set()))

        session = DJSession(threading.Lock(),client_factory=lambda *args,**kwargs:Peer())
        track = tracks()[0]
        owner = {'sessionId':session.state['id'],'startRequestId':'d'*32,'startedAt':None}
        session.update(startRequestId=owner['startRequestId'],startedAt=None,order=[track])

        def operator():
            if not sending.wait(1):return
            took_lock = session.lock.acquire(blocking=False)
            if took_lock:session.lock.release()
            admission.append(took_lock)
            probed.set()
            session.stop(expected=owner)
            stopped.set()

        def confirm(*_):
            stopped.wait(1)
            session.check()

        thread = threading.Thread(target=operator)
        thread.start()
        with patch('hyphy_engine.vdj_session.confirm_started',side_effect=confirm):
            session._launch(lambda client:session.confirm_scoped_opening(client,track,0,owner),'loading')
            session.worker.join(2)
        thread.join(2)
        self.assertEqual(admission,[False])
        self.assertEqual(dispatches,[('deck 1 play',False),('deck 1 pause & deck 2 pause',True)])
        self.assertEqual(session.snapshot()['scopedStop']['status'],'paused')

    def test_guarded_start_admits_only_current_prepared_plan_and_publishes_nonce_atomically(self):
        session = DJSession(threading.Lock())
        session.update(candidates=tracks()[:2])
        session.plan(['a','b'],mix_style='quick')
        session.update(executionPlan={'id':'plan','applied':True},analysis={'cueVersion':'fixture'},
                       aiReview={'selection':'fixture'},startedAt=99.0)
        expected = {'sessionId':session.state['id'],'planId':'plan','trackIds':['a','b']}
        nonce = 'c'*32
        started = []

        def worker(_work):
            started.append(session.snapshot())
            session.control_lock.release()

        with (patch.object(session,'_work',side_effect=worker),
              patch.object(session,'verify_analysis_receipts'),
              patch('hyphy_engine.cue_planner.compile_plan',return_value={'id':'plan'})):
            with self.assertRaisesRegex(ValueError,'prepared set changed'):
                session.start(request_id=nonce,expected={**expected,'trackIds':['b','a']})
            self.assertFalse(session.snapshot()['active'])
            self.assertFalse(started)
            response = session.start(request_id=nonce,expected=expected)
            session.worker.join(1)
        self.assertEqual(response['startRequestId'],nonce)
        self.assertEqual(len(started),1)
        self.assertIsNone(started[0]['startedAt'])
        self.assertEqual(started[0]['startRequestId'],nonce)

    def test_guarded_start_worker_passes_admitted_owner_to_native_opening(self):
        peer = Mock()
        peer.status.return_value = {'automix':False,'decks':[{'playing':False},{'playing':False}]}
        session = DJSession(threading.Lock())
        session.update(candidates=tracks()[:2])
        session.plan(['a','b'],mix_style='quick')
        plan = {'id':'plan','applied':True,'selections':[{},{}],'targetBpm':120}
        session.update(executionPlan=plan,analysis={'cueVersion':'fixture'},aiReview={'selection':'fixture'})
        expected = {'sessionId':session.state['id'],'planId':'plan','trackIds':['a','b']}
        nonce = 'a'*32
        telemetry = {'crossfader':0,'decks':[
            {'deck':1,'id':'a','beatPosition':8},{'deck':2,'id':'b','beatPosition':0},
        ]}
        work = []

        def admit(operation, phase):
            session.update(active=True,phase=phase)
            work.append(operation)

        with (patch.object(session,'_launch',side_effect=admit),
              patch.object(session,'choose_rotation',return_value=(1,2)),
              patch.object(session,'prepare_deck'),
              patch.object(session,'telemetry',return_value=telemetry),
              patch.object(session,'verify_analysis_receipts'),
              patch('hyphy_engine.cue_planner.compile_plan',return_value=plan),
              patch.object(session,'confirm_scoped_opening',side_effect=BridgeError('Native checkpoint')) as opening):
            session.start(request_id=nonce,expected=expected)
            with self.assertRaisesRegex(BridgeError,'Native checkpoint'):
                work[0](peer)
        opening.assert_called_once_with(peer,session.snapshot()['order'][0],8,
            {'sessionId':expected['sessionId'],'startRequestId':nonce,'startedAt':None})

    def test_idle_stop_waits_for_telemetry_owner_then_pauses_once(self):
        commands=[]
        class Peer:
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def send(self,script):commands.append(script)
            def query(self,script,kind=None):return False
        control=threading.Lock();control.acquire()
        s=DJSession(control,client_factory=lambda *args,**kwargs:Peer())
        stopped=s.stop()
        self.assertTrue(stopped['active']);self.assertEqual(commands,[])
        control.release();s.worker.join(2)
        self.assertFalse(s.worker.is_alive());self.assertFalse(s.snapshot()['active'])
        self.assertEqual(commands,['deck 1 pause & deck 2 pause'])
        self.assertEqual(s.snapshot()['phase'],'stopped')

    def test_takeover_from_paused_ready_set_changes_mode_without_audio_command(self):
        s=DJSession(threading.Lock());s.update(phase='ready',active=False,executionPlan={'applied':True})
        with patch.object(s,'factory') as engine:
            result=s.stop(pause=False)
            self.assertEqual(result['phase'],'takeover')
            self.assertTrue(result['executionPlan']['applied'])
            self.assertFalse(result['active'])
            engine.assert_not_called()

    def test_setlist_locks_reorder_policy_and_plan_invalidation(self):
        s=DJSession(threading.Lock());pool=[{'id':str(i),'title':str(i),'bpm':155} for i in range(4)];s.update(candidates=pool);s.plan(['0','1','2','3'])
        with patch.object(s,'factory') as engine:
            s.edit_setlist('lock','1',True)
            with self.assertRaisesRegex(ValueError,'locked'):s.edit_setlist('reorder',ids=['1','0','2','3'])
            with self.assertRaisesRegex(ValueError,'locked'):s.plan(['0','2','1','3'])
            s.edit_setlist('allow-reorder',value=False)
            with self.assertRaisesRegex(ValueError,'off'):s.plan(['3','1','2','0'])
            s.update(analysis={'fixture':True},aiReview={'fixture':True},executionPlan={'applied':True})
            changed=s.edit_setlist('reorder',ids=['0','1','3','2'])
            self.assertIsNone(changed['analysis']);self.assertIsNone(changed['executionPlan']);self.assertEqual(changed['setlist']['sourceById']['3'],'operator');self.assertIn('1',changed['setlist']['lockedIds'])
            s.update(active=True)
            with self.assertRaisesRegex(ValueError,'Stop'):s.edit_setlist('lock','1',False)
            s.update(active=False,telemetry={'decks':[{'playing':True}]})
            with self.assertRaisesRegex(ValueError,'Stop'):s.edit_setlist('allow-reorder',value=True)
            engine.assert_not_called()

    def test_remove_future_track_keeps_live_and_cued_decks_and_other_staged_edits(self):
        s=DJSession(threading.Lock())
        s.update(candidates=[{'id':str(i),'title':str(i),'bpm':124} for i in range(5)])
        s.plan(['0','1','2','3'],mix_style='quick')
        s.set_reorder_preference(False)
        s.update(active=True,index=0,phase='playing')
        with patch.object(s,'factory') as engine:
            s.revise_queue(['0','1','2','3','4'],source='operator')
            for protected in ('0','1'):
                with self.assertRaisesRegex(ValueError,'protected'):
                    s.edit_setlist('remove',protected)
            result=s.edit_setlist('remove','2')
            self.assertEqual([t['id'] for t in result['order']],['0','1','2','3'])
            self.assertEqual([t['id'] for t in result['queuedUpdate']['tracks']],['0','1','3','4'])
            self.assertEqual(result['queuedUpdate']['sourceById']['4'],'operator')
            order,_=s.adopt_queue(1)
            self.assertEqual([t['id'] for t in order],['0','1','3','4'])
            self.assertFalse(s.snapshot()['setlist']['allowReorder'])
            engine.assert_not_called()

    def test_remove_while_paused_preserves_locks_and_requires_a_complete_set(self):
        s=DJSession(threading.Lock())
        s.update(candidates=[{'id':str(i),'title':str(i),'bpm':124} for i in range(3)])
        s.plan(['0','1','2'])
        s.edit_setlist('lock','1',True)
        with self.assertRaisesRegex(ValueError,'Unlock'):
            s.edit_setlist('remove','1')
        result=s.edit_setlist('remove','2')
        self.assertEqual([t['id'] for t in result['order']],['0','1'])
        with self.assertRaisesRegex(ValueError,'at least two'):
            s.edit_setlist('remove','0')

    def test_phrase_window_includes_blend_and_anchors_to_cue(self):
        w=segment_window(63.9999,64.5,60,155)
        self.assertEqual((w['mixAtBeat'],w['endBeat'],w['fadeBeats']),(192,256,64))
        # Incoming was audible before the previous blend/load finished.
        self.assertEqual(segment_window(64,150,60,155),w)
        short=segment_window(64,64,20,155)
        self.assertEqual((short['mixAtBeat'],short['fadeBeats']),(116,24))
        self.assertEqual(short['mixAtBeat']%4,0)
        late=segment_window(64,202,60,155)
        self.assertEqual(late['mixAtBeat'],256)
        self.assertEqual(late['endBeat'],320)
        final=segment_window(64,140,60,155,final=True)
        self.assertEqual((final['mixAtBeat'],final['endBeat'],final['fadeBeats']),(256,256,0))

    def test_style_validation_and_quick_preview(self):
        s=DJSession(threading.Lock());s.update(candidates=tracks())
        for style in ('unknown',{},None):
            with self.assertRaises(ValueError):s.plan(['a','b'],mix_style=style)
        with self.assertRaises(ValueError):s.plan(['a','b'],excerpt_bars=3)
        self.assertEqual(s.plan(['a','b'],mix_style='quick')['fadeBeats'],8)
        self.assertEqual(segment_window(64,64,20,155,'quick')['fadeBeats'],8)

    def test_wait_services_clock_and_cancels_without_transport(self):
        s=DJSession(threading.Lock());s.update(phase='playing',index=0)
        now=[0.0];samples=[]
        def sleep(seconds):now[0]+=seconds
        def telemetry(c,preloading=False):
            samples.append(now[0]);s.update(telemetry={'sampledAt':now[0]})
        with (patch('hyphy_engine.vdj_session.time.monotonic',side_effect=lambda:now[0]),
              patch('hyphy_engine.vdj_session.time.time',side_effect=lambda:now[0]),
              patch.object(s,'sleep',side_effect=sleep),patch.object(s,'telemetry',side_effect=telemetry),
              patch.object(s,'snapshot',side_effect=AssertionError('Ordinary waits do not copy the set')),
              patch.object(s,'send') as send):
            s.wait_observed(None,5)
            self.assertGreaterEqual(len(samples),8)
            self.assertLessEqual(max(b-a for a,b in zip(samples,samples[1:])),.81)
            send.assert_not_called()
            s.cancel.set()
            with self.assertRaises(Cancelled):s.wait_observed(None,5)

    def test_observer_refresh_reads_only_a_playing_pair_without_copying_the_set(self):
        session=DJSession(threading.Lock())
        self.addCleanup(session.crate.close)
        reading={'sampledAt':10.}
        session.update(phase='playing',index=0,telemetry=reading)
        with (patch('hyphy_engine.vdj_session.time.time',return_value=10.1),
              patch.object(session,'snapshot',side_effect=AssertionError('Ordinary refresh does not copy the set')),
              patch.object(session,'telemetry',side_effect=[reading,BridgeError('No native readback')]) as observe,
              patch.object(session,'sleep') as sleep):
            self.assertIsNone(session.service_telemetry(None))
            observe.assert_not_called()
            self.assertIs(session.service_telemetry(None,refresh=True),reading)
            self.assertIsNone(session.service_telemetry(None,refresh=True))
            self.assertIs(session.state['telemetry'],reading)
            session.update(index=-1)
            self.assertIsNone(session.service_telemetry(None,refresh=True))
            session.update(phase='loading')
            session.wait_observed(None,.2)
            self.assertEqual(observe.call_count,2)
            observe.assert_called_with(None,preloading=True)
            sleep.assert_called_once_with(.2)

    def test_loading_deck_does_not_erase_valid_audible_clock(self):
        s=DJSession(threading.Lock())
        readings={'loaded':True,'get_beatpos':88,'get_beat_bar':.25,'get_filepath':'a',
                  'get_title':'A','get_artist':'Artist','play':True,'get_bpm':155,
                  'get_time elapsed absolute':12345,'get_vu_meter':.2,'is_sync':False}
        def q(c,script,kind=None):
            if script=='crossfader':return 0
            if script.startswith('deck 2'):raise BridgeError('Track still loading')
            return readings[script.removeprefix('deck 1 ')]
        with patch.object(s,'q',side_effect=q):
            t=s.telemetry(None,preloading=True)
            self.assertTrue(s.program()['playing'])
            self.assertTrue(t['decks'][1]['unavailable'])
            self.assertIsNone(t['decks'][1]['playing'])
            with self.assertRaises(BridgeError):s.telemetry(None)
        with patch.object(s,'q',side_effect=lambda c,v,k=None:1 if v=='crossfader' else q(c,v,k)):
            with self.assertRaises(BridgeError):s.telemetry(None,preloading=True)

    def test_explicit_restore_validates_identity_and_never_starts_audio(self):
        pool=[{'id':'virtualdj:'+identity(str(i)),'title':str(i),'artist':'Fixture Artist','bpm':155,
               'engine':{'selection_id':identity(str(i)),'folder_id':identity('fixture-folder')}} for i in range(4)]
        saved={'final':{'candidates':pool,'order':pool,'secondsPerTrack':20}}
        s=DJSession(threading.Lock())
        with patch.object(s,'factory') as factory,patch.object(s,'send') as send:
            result=s.restore(saved)
            self.assertEqual(result['phase'],'stopped');self.assertFalse(result['active'])
            self.assertIsNone(result['telemetry']);self.assertEqual(len(result['order']),4)
            factory.assert_not_called();send.assert_not_called()
        broken=copy.deepcopy(saved);broken['final']['candidates'][0]['engine']['selection_id']='bad'
        with self.assertRaises(ValueError):s.restore(broken)
        self.assertEqual(s.snapshot()['order'],result['order'])

    def test_catalog_search_without_an_order_can_be_restored_without_engine_commands(self):
        pool=[{'id':'virtualdj:'+identity(str(i)),'title':str(i),'artist':'Fixture Artist','bpm':125,
               'engine':{'selection_id':identity(str(i)),'folder_id':identity('fixture-folder')}} for i in range(3)]
        s=DJSession(threading.Lock())
        with patch.object(s,'factory') as factory,patch.object(s,'send') as send:
            result=s.restore({'candidates':pool,'order':[],'query':'Fresh house'})
            self.assertEqual(result['phase'],'catalog-ready');self.assertEqual(result['order'],[])
            self.assertEqual(result['candidates'],pool);self.assertEqual(result['query'],'Fresh house')
            self.assertFalse(result['active']);factory.assert_not_called();send.assert_not_called()

    def test_multi_catalog_recovery_preserves_provenance_and_requires_an_explicit_search_scope(self):
        peer=CatalogPeer()
        pool=[{'id':'virtualdj:'+identity(locator),'title':str(i),'artist':'Fixture Artist','bpm':120,
               'engine':{'selection_id':identity(locator),'folder_id':identity('origin-'+str(i))}}
              for i,locator in enumerate([peer.locator,'synthetic://track/43'])]
        saved={'candidates':pool,'order':pool,'secondsPerTrack':20}
        s=DJSession(threading.Lock())
        with patch.object(s,'factory') as engine,patch.object(s,'send') as send:
            with self.assertRaisesRegex(ValueError,'folder binding'):s.restore(saved)
            saved['catalogFolder']={'id':identity(peer.folder)}
            result=s.restore(saved)
            self.assertEqual(result['candidates'],pool)
            self.assertEqual(result['catalogFolder'],saved['catalogFolder'])
            self.assertFalse(result['active']);self.assertIsNone(result['executionPlan'])
            engine.assert_not_called();send.assert_not_called()
            invalid=copy.deepcopy(saved);invalid['catalogFolder']['id']='unverified'
            with self.assertRaisesRegex(ValueError,'binding is invalid'):s.restore(invalid)
            self.assertEqual(s.snapshot()['catalogFolder'],saved['catalogFolder'])
        with patch.object(s,'sleep'):
            s.load(peer,pool[0],2)
        self.assertEqual(peer.loaded_locator,peer.locator)
        self.assertFalse(peer.playing)
        self.assertEqual(sum(command.endswith('deck 2 load') for command in peer.sent),1)

    def test_recovered_multi_catalog_scope_cannot_change_during_exact_identity_load(self):
        peer=CatalogPeer()
        pool=[{'id':'virtualdj:'+identity(locator),'title':str(i),'artist':'Fixture Artist','bpm':120,
               'engine':{'selection_id':identity(locator),'folder_id':identity('origin-'+str(i))}}
              for i,locator in enumerate([peer.locator,'synthetic://track/43'])]
        s=DJSession(threading.Lock());s.restore({'candidates':pool,'order':pool,'catalogFolder':{'id':identity(peer.folder)}})
        original_send=peer.send
        def move_folder(command):
            original_send(command)
            if command.startswith('search '):peer.folder='synthetic://another-folder'
        with patch.object(s,'sleep'),patch.object(peer,'send',side_effect=move_folder):
            with self.assertRaisesRegex(BridgeError,'folder changed'):s.load(peer,pool[0],2)
        self.assertEqual(peer.loaded_locator,'')
        self.assertFalse(any(command.endswith('deck 2 load') for command in peer.sent))

    def test_fresh_set_clears_old_program_without_transport_and_refuses_active_playback(self):
        s=DJSession(threading.Lock());old=s.state['id'];record={'id':'virtualdj:'+identity('old-track'),'title':'Old track'};s.update(candidates=[record])
        with patch.object(s,'send') as send:
            fresh=s.new_set();self.assertNotEqual(fresh['id'],old);self.assertEqual(fresh['candidates'],[record])
            self.assertEqual(fresh['order'],[])
            self.assertEqual(s.program()['library'],[]);self.assertFalse(s.program()['playing']);send.assert_not_called()
        s.update(telemetry={'decks':[{'playing':True}]})
        with self.assertRaises(ValueError):s.new_set()

    def test_paid_plan_recovery_revalidates_receipts_without_network_or_transport(self):
        from test_cue_planner import fixture
        from hyphy_engine import ai_mix, cue_planner
        _,report,answer=fixture()
        ids={t['id']:'virtualdj:'+identity('recover-'+t['id']) for t in report['tracks']}
        for track in report['tracks']:
            track['id']=ids[track['id']]
            track['engine']={'selection_id':track['id'].removeprefix('virtualdj:'),'folder_id':identity('fixture-folder')}
        for row in answer['selections']:row['trackId']=ids[row['trackId']]
        for row in answer['transitions']:
            row['fromId']=ids[row['fromId']];row['toId']=ids[row['toId']]
        report['fingerprint']=cue_planner.fingerprint(report['tracks'])
        review=ai_mix.validate_plan(answer,report,30)
        saved={'candidates':report['tracks'],'order':report['tracks'],'secondsPerTrack':30,
               'mixStyle':'phrase','analysis':report,'aiReview':{**review,'appliedToPlayback':True},
               'executionPlan':{'applied':True},'active':True}
        s=DJSession(threading.Lock())
        with patch('hyphy_engine.cue_planner.verify_receipts') as receipts,patch.object(s,'factory') as engine,patch('hyphy_engine.ai_mix.plan') as paid:
            result=s.restore(saved)
            receipts.assert_called_once_with(report);engine.assert_not_called();paid.assert_not_called()
            self.assertEqual(result['aiReview']['selections'],review['selections'])
            self.assertFalse(result['aiReview']['appliedToPlayback']);self.assertFalse(result['active'])
            self.assertIsNone(result['executionPlan'])
            with self.assertRaisesRegex(ValueError,'Apply'):s.start()
            for mutation in ('changed-report','stale-plan','changed-receipt'):
                bad=copy.deepcopy(saved)
                if mutation=='changed-report':bad['analysis']['tracks'][0]['duration']+=1
                elif mutation=='stale-plan':bad['aiReview']['analysisFingerprint']='old'
                else:receipts.side_effect=ValueError('changed receipt')
                with self.subTest(mutation=mutation),self.assertRaises(ValueError):s.restore(bad)
                self.assertEqual(s.snapshot()['aiReview'],result['aiReview'])
            engine.assert_not_called();paid.assert_not_called()

    def test_four_track_phrase_run_survives_preload_and_long_fades(self):
        self.simulate_run(60,64,192)

    def test_thirty_second_trial_keeps_entry_spacing_after_preload(self):
        self.simulate_run(30,32,128)

    def test_a_four_deck_set_plays_a_b_c_d_in_rotation(self):
        self.simulate_run(30,8,128,four=True)

    def test_a_four_deck_set_keeps_long_blends_inside_each_pair(self):
        self.simulate_run(60,64,192,four=True)

    def test_saved_playlist_mixes_in_order_on_a_b_and_stops_after_its_last_track(self):
        self.simulate_run(30,8,128,background=True,control='fixed-playlist',four=True)

    def test_saved_playlist_handback_proves_the_physical_roster_before_resuming(self):
        for case in ('playing','paused','spare-playing','missing-spares','spare-before-play'):
            with self.subTest(case=case):
                self.simulate_run(30,8,128,background=True,control=f'fixed-playlist-resume-{case}',four=True)

    def test_four_track_two_bar_handoffs_preserve_preload_and_spacing(self):
        self.simulate_run(30,8,128)

    def test_live_queue_revision_is_executed_after_handoff_by_the_same_worker(self):
        self.simulate_run(30,8,128,revise=True)

    def test_gradual_tempo_route_survives_preloading_and_three_real_executor_handoffs(self):
        self.simulate_run(30,8,128,bpms=[125,125.5,126,126.5])

    def test_background_additions_ready_during_last_track_extend_running_set(self):
        self.simulate_run(30,8,128,background=True)

    def test_four_deck_preparation_selection_cannot_receive_the_performance_handoff(self):
        for spare in (3,4):
            with self.subTest(selected=spare):
                self.simulate_run(30,8,128,background=True,selected_spare=spare)

    def test_held_worker_passes_original_exit_then_go_uses_verified_later_exit(self):
        self.simulate_run(30,8,128,control='hold-go')

    def test_go_sends_one_native_handoff_at_an_earlier_verified_bar(self):
        self.simulate_run(30,16,128,control='early-go')

    def test_skip_replaces_only_the_silent_deck_then_executes_the_revised_set(self):
        self.simulate_run(30,8,128,control='skip')

    def test_resume_keeps_the_playing_recording_without_reloading_or_restarting_it(self):
        self.simulate_run(30,8,128,control='resume')

    def test_explicit_handback_executes_three_handoffs_from_changed_live_eq(self):
        self.simulate_run(30,8,128,control='handback')

    def test_paused_alignment_handback_resumes_current_position_and_completes_three_handoffs(self):
        self.simulate_run(30,8,128,control='paused-handback')

    def test_phrase_start_requires_measurements_after_order_changes(self):
        s=DJSession(threading.Lock());pool=[{'id':str(i),'title':str(i),'bpm':155} for i in range(4)]
        s.update(candidates=pool);s.plan(['0','1','2','3'])
        with patch.object(s,'_launch') as launch:
            with self.assertRaisesRegex(ValueError,'Analyze'):s.start()
            s.update(analysis={'cueVersion':'fixture'},executionPlan={'applied':True})
            s.edit_setlist('reorder',ids=['0','1','3','2'])
            with self.assertRaisesRegex(ValueError,'Analyze'):s.start()
            launch.assert_not_called()
            s.plan(['0','1','3','2'],mix_style='quick');s.start()
            launch.assert_called_once()

    def test_quick_playback_adopts_an_insertion_during_a_fade_and_extends_its_final_track(self):
        self.simulate_run(15,8,104,quick_insert=True)

    def test_final_record_keeps_runway_when_native_duration_is_temporarily_missing(self):
        s=DJSession(threading.Lock())
        track={'id':'current'}
        s.update(queuedUpdate={'status':'analyzing','tracks':[track,{'id':'next'}]},
                 analysis={'tracks':[{'id':'previous','duration':400},{'id':'current','duration':336.149}]})
        s.state['copilot']['mode']='leading'
        for controls in ({},{'durationMs':0},{'durationMs':None}):
            with self.subTest(controls=controls):
                self.assertGreater(s.final_preparation_runway(track,0,{'position':99.584,'controls':controls}),200)
        self.assertLess(s.final_preparation_runway(track,0,{'position':330,'controls':{}}),16)
        self.assertEqual(s.final_preparation_runway(track,0,{'position':100,'controls':{'durationMs':98000}}),0)
        self.assertEqual(s.final_preparation_runway({'id':'previous'},0,{'position':100,'controls':{}}),0)

    def test_measured_set_keeps_playing_until_the_staged_handoff_is_verified(self):
        self.simulate_run(30,8,128,background=True,late_background=True)

    def test_rolling_tail_keeps_playing_after_an_untagged_verified_audio_block(self):
        for tail in ('missing','blocked','stop','takeover','finite','finite-before-exit','finite-after-exit','finite-ready'):
            with self.subTest(tail=tail):
                self.doCleanups()
                self.simulate_run(30,8,128,background=True,late_background=True,tail=tail)

    def test_finite_request_retires_automatic_draft_without_regranting_rolling(self):
        from test_copilot_commands import running
        from hyphy_engine.dj_agent import DJAgent
        from hyphy_engine.rolling_queue import RollingQueue
        from hyphy_engine.vdj_discovery import timed_catalog_scope
        from hyphy_engine.vdj_session import TimedRefillRevoked

        for index in (0,1):
            for origin in ('timed','ordinary','operator'):
                with self.subTest(index=index,origin=origin):
                    session = running()
                    full = session.snapshot()
                    session.update(order=full['order'][:2],index=index,entryCadence=[30,60],
                                   rollingQueue={'status':'preparing'})
                    session.folder = {'id':'current-catalog'}
                    draft = {'id':'old-draft','status':'ready','tracks':full['order'],
                             'protectedIds':['0','1'],'prepared':{field:full[field]
                                 for field in ('analysis','aiReview','executionPlan')}}
                    if origin != 'operator':
                        draft['rollingTrackId'] = '2'
                    if origin == 'timed':
                        draft['timedScope'] = timed_catalog_scope(session.state,session.folder)
                    session.update(queuedUpdate=draft)
                    self.assertTrue(session.queue_revision_authorized(draft))
                    agent = DJAgent(session,evaluator=Mock())
                    agent.playback_request={'status':'playing','sessionId':full['id'],'scope':'ongoing'}
                    message = 'Play those two and end the set'
                    agent.accept_session_scope({'sessionScope':{'mode':'finite','message':message},
                                                'trackIds':['0','1'],'search':None},
                                               agent.state['revision'],session.snapshot(),
                                               {'reason':'operator message','operatorRequest':{'text':message,'source':'voice'}})
                    self.assertIsNone(session.state['rollingQueue'])
                    if origin == 'operator':
                        with patch.object(session,'verify_analysis_receipts'):
                            self.assertIsNotNone(session.adopt_queue(index))
                        continue
                    with self.assertRaises(TimedRefillRevoked):
                        session.require_queue_revision(draft['id'])
                    self.assertIsNone(session.adopt_queue(index))
                    session.update(agentDirection='Finish these two tracks')
                    RollingQueue().tick(session,0)
                    self.assertIsNone(session.state['queuedUpdate'])
                    self.assertIsNone(session.state['rollingQueue'])
                    self.assertEqual([row['id'] for row in session.state['order']],['0','1'])
                    job = Mock(revision=draft['id'],cache={},done=False)
                    session.background_job = job
                    session.service_background(Mock(),30)
                    job.step.assert_not_called()
                    job.close.assert_called_once()
                    self.assertIsNone(session.background_job)

    def test_rolling_set_preloads_before_committing_and_uses_a_later_bar_in_the_same_outro(self):
        self.simulate_run(30,8,128,background=True,late_background=True,rolling_rescue='shifted')

    def test_verified_timed_successor_gets_the_next_transport_slice_before_catalog_work(self):
        self.simulate_run(30,8,128,background=True,late_background=True,rolling_rescue='ready-priority')

    def test_rolling_preload_refines_a_moved_grid_on_the_paused_record_before_commit(self):
        self.simulate_run(30,8,128,background=True,late_background=True,rolling_rescue='grid')

    def test_unverified_grid_correction_remeasures_the_timed_successor_once(self):
        self.simulate_run(30,8,128,background=True,late_background=True,rolling_rescue='cue-recheck')

    def test_repeated_timed_grid_drift_uses_another_measured_recording(self):
        self.simulate_run(30,8,128,background=True,late_background=True,rolling_rescue='cue-repeat')

    def test_timed_grid_remeasurement_declines_a_replaced_deck(self):
        self.simulate_run(30,8,128,background=True,late_background=True,rolling_rescue='cue-wrong-deck')

    def test_timed_grid_remeasurement_discards_reads_from_an_old_cadence(self):
        self.simulate_run(30,8,128,background=True,late_background=True,rolling_rescue='cue-cadence')

    def test_independently_ready_timed_successor_remeasures_a_non_bar_cue_move(self):
        self.simulate_run(30,8,128,background=True,late_background=True,rolling_rescue='moved-cue')

    def test_repeated_non_bar_cue_move_uses_another_recording(self):
        self.simulate_run(30,8,128,background=True,late_background=True,rolling_rescue='moved-cue-repeat')

    def test_moved_cue_recovery_requires_unchanged_paused_recording_and_a_numeric_clock(self):
        for reason in ('missing','wrong-deck','cadence','foreign-during-scan','missing-during-scan','seek-during-scan'):
            with self.subTest(reason=reason):
                self.simulate_run(30,8,128,background=True,late_background=True,
                                  rolling_rescue='moved-cue-'+reason)

    def test_moved_cue_recovery_keeps_same_recording_seeks_before_stamping(self):
        for reason in ('before-stamp','beat-before-stamp','before-restamp'):
            with self.subTest(reason=reason):
                self.simulate_run(30,8,128,background=True,late_background=True,
                                  rolling_rescue='moved-cue-'+reason)

    def test_moved_cue_recovery_rechecks_physical_spares_before_mutation_and_adoption(self):
        for reason in ('spare-during-scan','spare-after-preparation','spare-before-adoption','automix-during-scan'):
            with self.subTest(reason=reason):
                self.simulate_run(30,8,128,background=True,late_background=True,
                                  rolling_rescue='moved-cue-'+reason)

    def test_recovered_timed_cue_keeps_same_recording_seeks_before_arm_or_adoption(self):
        for reason in ('seek-after-preparation','seek-before-adoption','seek-during-adoption-read'):
            with self.subTest(reason=reason):
                self.simulate_run(30,8,128,background=True,late_background=True,
                                  rolling_rescue='moved-cue-'+reason)

    def test_rolling_set_never_commits_or_dispatches_when_preload_exhausts_the_verified_outro(self):
        self.simulate_run(30,8,128,background=True,late_background=True,rolling_rescue='exhausted')

    def test_ordinary_rolling_preload_fit_rejection_keeps_playing_and_checks_another_recording(self):
        for outcome in ('retry','pin','physical'):
            with self.subTest(outcome=outcome):
                self.doCleanups()
                self.simulate_run(30,8,128,background=True,late_background=True,
                                  rolling_rescue=f'preload-fit-{outcome}')

    def test_rolling_tail_continues_at_a_later_verified_shorter_exit(self):
        self.simulate_run(30,16,128,background=True,late_background=True,rolling_rescue='shorter-exit')

    def test_shorter_rolling_exit_respects_stop_manual_cues_and_physical_end(self):
        for mode in ('shorter-exit-foreign','shorter-exit-physical','shorter-exit-stop','shorter-exit-pinned',
                     'shorter-exit-late-pin'):
            with self.subTest(mode=mode):
                self.doCleanups()
                self.simulate_run(30,16,128,background=True,late_background=True,rolling_rescue=mode)

    def test_shorter_rolling_exit_rechecks_operator_authority_during_native_metadata_wait(self):
        for mode in ('shorter-exit-replaced-after-load','shorter-exit-pin-after-load'):
            with self.subTest(mode=mode):
                self.doCleanups()
                self.simulate_run(30,16,128,background=True,late_background=True,rolling_rescue=mode)

    def test_shorter_rolling_exit_rechecks_operator_authority_before_queue_adoption(self):
        for mode in ('shorter-exit-replaced-before-adoption','shorter-exit-pin-before-adoption'):
            with self.subTest(mode=mode):
                self.doCleanups()
                self.simulate_run(30,16,128,background=True,late_background=True,rolling_rescue=mode)

    def test_revoked_timed_draft_cannot_write_to_the_incoming_deck_or_commit(self):
        self.simulate_run(30,8,128,background=True,late_background=True,rolling_rescue='revoked-scope')

    def test_ordinary_rolling_replaces_missing_end_marker_after_the_original_exit(self):
        self.simulate_run(30,8,128,background=True,late_background=True,rolling_rescue='missing-end')

    def test_timed_rolling_replaces_changed_committed_cue_with_the_owned_measured_draft(self):
        self.simulate_run(30,8,128,background=True,late_background=True,rolling_rescue='changed-preload')

    def test_timed_committed_cue_move_remeasures_the_same_recording_without_reloading_the_incoming_deck(self):
        for mode in ('moved-cue-committed','moved-cue-committed-pinned','moved-cue-committed-operator-seek',
                     'moved-cue-committed-no-spare'):
            with self.subTest(mode=mode):
                self.simulate_run(30,8,128,background=True,late_background=True,rolling_rescue=mode)

    def test_committed_cue_recovery_keeps_an_operator_seek_during_metadata_settle(self):
        self.simulate_run(30,8,128,background=True,late_background=True,
                          rolling_rescue='moved-cue-committed-seek-during-settle')

    def test_changed_timed_successor_is_remeasured_before_the_handoff(self):
        self.simulate_run(30,8,128,background=True,late_background=True,rolling_rescue='metadata-recheck')

    def test_ordinary_metadata_recheck_will_not_reload_a_paused_deck_changed_by_an_operator(self):
        from hyphy_engine.vdj_catalog import PausedTargetChanged

        session = DJSession(threading.Lock())
        self.addCleanup(session.crate.close)
        candidate = {'id':'candidate', 'bpm':125, 'title':'Candidate'}
        for already_loaded in (False, True):
            with (self.subTest(replaced_during_settle=already_loaded),
                  patch.object(session,'read',side_effect=lambda _client, field, _deck: field=='loaded'),
                  patch.object(session,'matches_recording',side_effect=[already_loaded, False]),
                  patch.object(session,'wait_observed'),
                  patch.object(session,'load') as load,
                  patch.object(session,'execute') as execute):
                with self.assertRaisesRegex(PausedTargetChanged,'No seek was sent' if already_loaded else 'No Load was sent'):
                    session.analyze_deck(Mock(),candidate,2,keep_loaded=True)
                load.assert_not_called()
                self.assertEqual([call.args[1].kind for call in execute.call_args_list],
                                 ['key_lock'] if already_loaded else [])

    def test_ordinary_rolling_successor_metadata_changes_are_remeasured(self):
        self.simulate_run(30,8,128,background=True,late_background=True,rolling_rescue='ordinary-metadata-recheck')

    def test_ordinary_rolling_replaces_a_successor_when_native_metadata_drifts_again(self):
        self.simulate_run(30,8,128,background=True,late_background=True,rolling_rescue='ordinary-metadata-repeat')

    def test_ordinary_rolling_metadata_recovery_yields_to_stop_or_foreign_deck(self):
        for mode in ('ordinary-metadata-stop','ordinary-metadata-wrong-deck'):
            with self.subTest(mode=mode):
                self.doCleanups()
                self.simulate_run(30,8,128,background=True,late_background=True,rolling_rescue=mode)

    def test_ordinary_rolling_preserves_an_operator_cue_loaded_during_remeasurement(self):
        self.simulate_run(30,8,128,background=True,late_background=True,
                          rolling_rescue='ordinary-metadata-replacement-during-scan')

    def test_ordinary_rolling_waits_for_a_missing_deck_read_during_remeasurement(self):
        self.simulate_run(30,8,128,background=True,late_background=True,
                          rolling_rescue='ordinary-metadata-missing-read')

    def test_timed_successor_halftime_and_repeated_drift_do_not_use_stale_cues(self):
        for mode in ('metadata-halftime','metadata-repeat'):
            with self.subTest(mode=mode):
                self.doCleanups()
                self.simulate_run(30,8,128,background=True,late_background=True,rolling_rescue=mode)

    def test_timed_successor_metadata_recovery_does_not_override_new_controls(self):
        for mode in ('metadata-stop','metadata-finite','metadata-wrong-deck'):
            with self.subTest(mode=mode):
                self.doCleanups()
                self.simulate_run(30,8,128,background=True,late_background=True,rolling_rescue=mode)

    def test_timed_worker_uses_the_verified_exit_reserved_by_the_late_ramp(self):
        self.simulate_run(30,8,128,bpms=[121.25,121.25,122.625,122.625],control='ramp-reserved')

    def test_timed_worker_hold_then_go_or_resume_keeps_the_shifted_verified_exit(self):
        for control in ('ramp-reserved-go','ramp-reserved-resume'):
            with self.subTest(control=control):
                self.simulate_run(30,8,128,bpms=[121.25,121.25,122.625,122.625],control=control)

    def test_exhausted_rolling_handoff_releases_control_without_pausing_the_audible_deck(self):
        from hyphy_engine.vdj_session import RollingContinuationHeld

        session = DJSession(threading.Lock())
        session.update(active=True, phase='playing', rollingQueue={'status': 'ranking'},
                       telemetry={'decks': [{'id': 'playing', 'playing': True}, {'playing': False}]})
        peer = Mock()
        session.control_lock.acquire()
        with patch.object(session, 'connect', return_value=nullcontext(peer)):
            session._work(Mock(side_effect=RollingContinuationHeld('No verified handoff remains ahead.')))
        state = session.snapshot()
        self.assertEqual((state['phase'], state['copilot']['mode'], state['active']), ('takeover', 'off', False))
        self.assertEqual(state['rollingQueue'], {'status': 'held', 'reason': 'verified-exit'})
        self.assertTrue(state['telemetry']['decks'][0]['playing'])
        self.assertEqual(peer.mock_calls, [])

    def test_measured_set_crossfades_on_time_when_stems_drop_before_play(self):
        self.simulate_run(30,8,128,control='stems-drop')

    def test_playlist_launch_requires_the_original_media_clock_and_a_matching_exit_readback(self):
        session = DJSession(threading.Lock())
        self.addCleanup(session.crate.close)
        proof = {'openingId':'opening','entrySeconds':.854,'playlistOpeningNativeBpm':120.}
        session.update(startup=proof)
        window = {'entrySeconds':.854,'playlistOpeningNativeBpm':120.,'exitSeconds':60.}
        outgoing = {'id':'opening','position':59.7,'bpm':120.}
        # The earlier elapsed read can precede the downbeat after mixer checks.
        session.require_playlist_opening_exit(window,outgoing,.15)
        for changed in ({'entrySeconds':12.},{'playlistOpeningNativeBpm':None}):
            with self.subTest(changed=changed),self.assertRaisesRegex(BridgeError,'opening clock was lost'):
                session.require_playlist_opening_exit({**window,**changed},outgoing,.15)
        for changed in ({'position':90.},{'position':59.},{'bpm':121.}):
            with self.subTest(changed=changed),self.assertRaisesRegex(BridgeError,'opening position changed'):
                session.require_playlist_opening_exit(window,{**outgoing,**changed},.15)
        with self.assertRaisesRegex(BridgeError,'opening clock was lost'):
            session.require_playlist_opening_exit(window,{**outgoing,'id':'another-recording'},.15)

    def test_guard_records_the_native_paused_beat_and_existing_elapsed_read(self):
        session = DJSession(threading.Lock())
        self.addCleanup(session.crate.close)
        outgoing = {'deck':1,'id':'outgoing','playing':True,'bpm':120.,'beatPosition':100.}
        incoming = {'deck':2,'id':'incoming','playing':False,'bpm':120.,'beatPosition':63.7}
        cue = {'entryBeat':64.,'entrySeconds':32.}
        pair = outgoing,incoming
        session.mixer = Mock()
        for position in (32.04,None):
            reading = {'decks':[outgoing,{**incoming,'position':position}],'crossfader':0.}
            trace = Mock()
            trace.clock.side_effect = [1_000.,1_001.]
            trace.telemetry.return_value = reading
            handoff = Mock()
            handoff.read_field.side_effect = [120.,120.,64.08,100.1]
            trace.attach_mock(handoff.read_field,'native')
            with (self.subTest(position=position),patch.object(session,'telemetry',trace.telemetry),
                  patch.object(session,'matches_recording',return_value=True),
                  patch.object(session,'timed_handoff_route_matches',return_value=True),
                  patch('hyphy_engine.vdj_session.time.time',trace.clock)):
                proof = session.observe_timed_mixer_exit(None,1,2,outgoing,'incoming',100.,handoff,cue,pair,(1,2))[2]
                self.assertEqual([call[0] for call in trace.mock_calls],
                                 ['clock','telemetry','native','native','native','native']+(['clock'] if position is not None else []))
                self.assertEqual([call.args[1:] for call in handoff.read_field.call_args_list],
                                 [('bpm',1,None),('bpm',2,None),('beat_position',2,None),('beat_position',1)])
                self.assertNotIn('incomingCueProof',reading)
                if position is None:
                    self.assertNotIn('incomingCueProof',proof)
                else:
                    self.assertEqual(proof['incomingCueProof'],
                                     {'recordingId':'incoming','deck':2,'paused':True,'observedBeat':64.08,
                                      'observedPositionSeconds':32.04,'intendedBeat':64.,
                                      'intendedPositionSeconds':32.,'readStartedAt':1_000.,'checkedAt':1_001.})

    def test_ordinary_rolling_handoff_budgets_slow_mixer_readback_before_play(self):
        self.simulate_run(30,8,128,bpms=[120]*4,control='slow-mixer',ordinary_mixer=True)

    def test_ordinary_rolling_short_blend_reports_staged_meter(self):
        self.simulate_run(30,8,128,bpms=[120]*4,control='short-eq-final-meter-verified',ordinary_mixer=True)

    def test_timed_rolling_proves_routed_overlap_with_ready_stems(self):
        self.simulate_run(30,8,128,bpms=[120]*4,control='short-eq-prefader-rolling',ordinary_mixer=True)

    def test_later_timed_rolling_successor_uses_exact_handle_or_one_browser_lookup(self):
        for route in ('exact', 'browser', 'lost', 'changed-target'):
            with self.subTest(route=route):
                self.doCleanups()
                self.simulate_run(30,8,128,background=True,late_background=True,
                                  rolling_rescue='ready-priority', later_rearm=route)

    def test_ordinary_rolling_handoff_still_refuses_changed_mixer_controls(self):
        self.simulate_run(30,8,128,bpms=[120]*4,control='slow-mixer-takeover',ordinary_mixer=True)

    def test_slow_serial_mixer_readback_finishes_inside_the_alternating_handoff_windows(self):
        self.simulate_run(30,8,128,bpms=[120]*4,control='slow-mixer')

    def test_timed_incoming_loop_fallback_prepares_ordinary_sync_before_the_beat(self):
        self.simulate_run(30,8,128,bpms=[120]*4,control='slow-mixer',loop_fallback=True)

    def test_timed_incoming_loop_fallback_never_dispatches_after_a_second_deadline_miss(self):
        self.simulate_run(30,8,128,bpms=[120]*4,control='slow-mixer-expired',loop_fallback=True)

    def test_timed_handoff_recovers_once_on_a_nearby_verified_bar_without_new_setup_writes(self):
        for control in ('slow-mixer-retry-once','slow-mixer-retry-preparation'):
            with self.subTest(control=control):
                self.doCleanups()
                self.simulate_run(30,8,128,bpms=[120]*4,control=control)

    def test_unlaunched_incoming_loop_fallback_recovers_with_a_plain_verified_fade(self):
        self.simulate_run(30,8,128,bpms=[120]*4,control='slow-mixer-retry-once',loop_fallback=True)

    def test_unsent_rolling_handoff_uses_first_later_replay_verified_exit(self):
        self.simulate_run(30,8,128,bpms=[120]*4,control='slow-mixer-retry-later-verified')

    def test_saved_playlist_retries_once_at_a_later_verified_exit_after_the_nearby_exit_misses(self):
        for mode in ('verified','smart-shuffle'):
            with self.subTest(mode=mode):
                self.simulate_run(30,8,128,bpms=[120]*4,background=True,four=True,
                                  control='slow-mixer-retry-once',fixed_later=mode)

    def test_saved_playlist_later_retry_never_reuses_lost_authority_or_an_uncertain_play(self):
        for reason in ('lost-owner','changed-cue','missing-later-proof','missed-later','uncertain-nearby','uncertain-later'):
            with self.subTest(reason=reason):
                self.simulate_run(30,8,128,bpms=[120]*4,background=True,four=True,
                                  control='slow-mixer-retry-once',fixed_later=reason)

    def test_later_verified_retry_requires_physical_runway_and_current_rolling_authority(self):
        for reason in ('finite','duration','missing-duration','loop','no-proof','fade-edge',
                       'new-owner','after-reserve','second'):
            with self.subTest(reason=reason):
                self.doCleanups()
                self.simulate_run(30,8,128,bpms=[120]*4,control='slow-mixer-retry-later-'+reason)

    def test_reserved_later_handoff_rechecks_policy_and_native_runway_before_play(self):
        for reason in ('wait-roll-ended','wait-reorder-off','final-roll-ended','final-reorder-off',
                       'final-loop','final-duration'):
            with self.subTest(reason=reason):
                self.doCleanups()
                self.simulate_run(30,8,128,bpms=[120]*4,control='slow-mixer-retry-later-'+reason)

    def test_later_handoff_preserves_changed_route_and_pending_native_cleanup(self):
        for reason in ('final-fader-after-runway','final-master-after-runway','wait-cleanup-pending',
                       'final-resume-blocked','final-cleanup-after-runway'):
            with self.subTest(reason=reason):
                self.doCleanups()
                self.simulate_run(30,8,128,bpms=[120]*4,control='slow-mixer-retry-later-'+reason)

    def test_later_handoff_rechecks_addressed_clocks_after_runway(self):
        for reason in ('outgoing-jump','outgoing-elapsed','incoming-beat','incoming-elapsed','normal-advance'):
            with self.subTest(reason=reason):
                self.doCleanups()
                self.simulate_run(30,8,128,bpms=[120]*4,
                                  control=f'slow-mixer-retry-later-final-{reason}-after-runway')

    def test_preflight_cannot_retime_twice_across_a_change_to_plain_fade(self):
        self.simulate_run(30,16,128,bpms=[120]*4,control='slow-mixer-retry-legacy-window',loop_fallback=True)

    def test_retimed_handoff_does_not_reuse_bass_evidence_from_the_missed_exit(self):
        self.simulate_run(30,16,128,bpms=[120]*4,control='slow-mixer-retry-bass-rescope')

    def test_expired_timed_handoff_holds_when_retime_authority_or_measured_runway_is_lost(self):
        for control in ('slow-mixer-retry-too-late','slow-mixer-retry-second',
                        'slow-mixer-retry-owner','slow-mixer-retry-cadence','slow-mixer-retry-cue',
                        'slow-mixer-retry-after-reserve'):
            with self.subTest(control=control):
                self.doCleanups()
                self.simulate_run(30,8,128,bpms=[120]*4,control=control)

    def test_slow_mixer_rechecks_controls_before_play_after_early_readback(self):
        self.simulate_run(30,8,128,bpms=[120]*4,control='slow-mixer-takeover')

    def test_slow_native_transport_uses_actual_play_timestamps_and_keeps_the_window(self):
        self.simulate_run(30,8,128,bpms=[120]*4,control='slow-mixer-transport')

    def test_timed_play_guard_rejects_transport_lateness_and_final_hardware_changes(self):
        for control in ('slow-mixer-expired','slow-mixer-fader','slow-mixer-cue','slow-mixer-spare','slow-mixer-side'):
            with self.subTest(control=control):
                self.simulate_run(30,8,128,bpms=[120]*4,control=control)

    def test_missed_timed_play_reports_residual_mixer_without_writing_to_either_deck(self):
        self.simulate_run(30,8,128,bpms=[120]*4,control='slow-mixer-expired-arm')

    def test_missed_timed_play_omits_stale_mixer_diagnostic_when_hardware_changed(self):
        self.simulate_run(30,8,128,bpms=[120]*4,control='slow-mixer-expired-arm-changed')

    def test_second_timed_miss_checks_mixer_after_transport_and_preserves_operator_edits_on_stop(self):
        for change in ('none', 'fader-read', 'recording-during-eq', 'fader-during-eq', 'play-during-eq',
                       'slow-eq', 'stop'):
            with self.subTest(change=change):
                self.doCleanups()
                self.simulate_run(30,8,128,bpms=[120]*4,control=f'slow-mixer-retry-second-arm-{change}',
                                  loop_fallback=True)

    def test_expired_transport_preparation_reports_the_paused_arm_without_a_second_command(self):
        self.simulate_run(30,8,128,bpms=[120]*4,control='slow-mixer-expired-arm-preparation')

    def test_missed_timed_play_omits_mixer_diagnostic_after_native_recording_changes(self):
        self.simulate_run(30,8,128,bpms=[120]*4,control='slow-mixer-expired-arm-recording')

    def test_uncertain_play_sends_no_retry_or_stale_mixer_diagnostic(self):
        self.simulate_run(30,8,128,bpms=[120]*4,control='slow-mixer-uncertain-arm')

    def test_timed_mixer_warning_expires_if_control_changes_during_spare_cleanup(self):
        for action in ('takeover','stop','scope','age'):
            with self.subTest(action=action):
                self.doCleanups()
                self.simulate_run(30,8,128,bpms=[120]*4,control='slow-mixer-expired-arm-close-'+action)

    def test_short_eq_fade_waits_for_confirmed_frequency_controls(self):
        self.simulate_run(30,8,128,bpms=[120]*4,control='short-eq')

    def test_short_eq_final_overlap_captures_both_routed_decks_in_both_directions(self):
        self.simulate_run(30,8,128,bpms=[120]*4,control='short-eq-final-meter-verified')

    def test_short_eq_final_overlap_omits_unverified_samples_without_delaying_pause(self):
        for fault in ('meter-timeout','foreign-recording','mixer-bypassed','mixer-bypassed-before-meter','frozen-beat'):
            with self.subTest(fault=fault):
                self.simulate_run(30,8,128,bpms=[120]*4,control=f'short-eq-final-meter-{fault}')

    def test_measured_band_fade_can_release_and_pause_both_ways(self):
        self.simulate_run(30,16,128,bpms=[120]*4,control='band-fade')

    def test_measured_band_fade_holds_on_a_silent_route_before_any_outgoing_cut_or_pause(self):
        self.simulate_run(30,16,128,bpms=[120]*4,control='band-fade-silent')

    def test_measured_band_fade_recovers_a_brief_routed_signal_dip(self):
        self.simulate_run(30,16,128,bpms=[120]*4,control='band-fade-release-dip')

    def test_measured_band_fade_leaves_the_outgoing_deck_playing_after_sustained_loss(self):
        self.simulate_run(30,16,128,bpms=[120]*4,control='band-fade-release-quiet')

    def test_measured_band_fade_does_not_wait_for_a_dip_near_the_endpoint(self):
        self.simulate_run(30,16,128,bpms=[120]*4,control='band-fade-release-late')

    def test_measured_band_fade_stops_a_signal_recheck_if_a_spare_starts(self):
        self.simulate_run(30,16,128,bpms=[120]*4,control='band-fade-release-spare')

    def test_measured_ab_band_fades_complete_on_a_four_deck_layout(self):
        self.simulate_run(30,16,128,bpms=[120]*4,control='band-fade-physical-four')

    def test_measured_ab_band_fade_holds_if_a_spare_starts(self):
        for boundary in ('before-play','release','endpoint'):
            with self.subTest(boundary=boundary):
                self.simulate_run(30,16,128,bpms=[120]*4,control=f'band-fade-spare-{boundary}')

    def test_measured_ab_band_fade_counts_the_roster_against_the_play_window(self):
        for delay in ('slow', 'expired', 'clock-jump'):
            with self.subTest(delay=delay):
                self.simulate_run(30,16,128,bpms=[120]*4,control=f'band-fade-roster-{delay}')

    def test_measured_ab_band_fade_checks_spares_after_the_last_route_read(self):
        for boundary in ('release-route', 'endpoint-route', 'pause-readback'):
            with self.subTest(boundary=boundary):
                self.simulate_run(30,16,128,bpms=[120]*4,control=f'band-fade-spare-{boundary}')

    def test_measured_band_fade_rechecks_incoming_identity_after_the_last_play_clock(self):
        self.simulate_run(30,16,128,bpms=[120]*4,control='band-fade-roster-replacement')

    def test_measured_band_fade_requires_fresh_routed_signal_after_outgoing_pause(self):
        for fault in ('quiet', 'stream-error', 'frozen-clock', 'elapsed-jump', 'late-sample'):
            with self.subTest(fault=fault):
                self.simulate_run(30,16,128,bpms=[120]*4,control=f'band-fade-receipt-{fault}')

    def test_paused_cleanup_cancels_retained_incoming_treble_ramp(self):
        session = DJSession(threading.Lock())
        session.update(resumeBlocked=True,cleanupPending={'ramps':['2:hyphy_engine_in_high']})

        class Peer:
            def __init__(self):
                self.commands = []

            def send(self, script):
                self.commands.append(script)

            def query(self, script, kind=None):
                if script in ('deck 1 play','deck 2 play') and kind == 'bool':
                    return False
                raise AssertionError(f'Unexpected read {script}')

        peer = Peer()
        session.retry_paused_cleanup(peer)
        self.assertEqual(peer.commands,["deck 2 repeat_stop 'hyphy_engine_in_high'"])
        self.assertFalse(session.state['resumeBlocked'])
        self.assertIsNone(session.state['cleanupPending'])

    def test_short_eq_confirms_treble_with_native_ramp_lag(self):
        self.simulate_run(30,8,128,bpms=[125]*4,control='short-eq-treble-lag')

    def test_short_eq_reports_unsettled_or_expired_treble_without_interrupting_transport(self):
        for control in ('short-eq-treble-unsettled','short-eq-treble-expired'):
            with self.subTest(control=control):
                self.simulate_run(30,8,128,bpms=[125]*4,control=control)

    def test_short_overlap_stream_rejection_skips_only_the_failed_recording(self):
        self.simulate_run(30,8,128,bpms=[120]*4,control='short-eq-stream-rejected')

    def test_short_overlap_stream_rejection_keeps_a_manually_loaded_incoming_recording(self):
        self.simulate_run(30,8,128,bpms=[120]*4,control='short-eq-stream-rejected-foreign')

    def test_short_eq_handoff_preserves_outgoing_side_after_recorded_read_gap(self):
        self.simulate_run(30,8,128,bpms=[120]*4,control='short-eq-gap')

    def test_short_eq_finishes_a_delayed_final_sample_inside_verified_overlap(self):
        for side in ('a','b'):
            with self.subTest(side=side):
                self.simulate_run(30,8,128,bpms=[120]*4,control=f'short-eq-final-runway-{side}')

    def test_short_eq_does_not_finish_past_the_last_verified_beat(self):
        for missing in ('outgoing','incoming'):
            with self.subTest(missing=missing):
                self.simulate_run(30,8,128,bpms=[120]*4,control=f'short-eq-final-runway-unverified-{missing}')

    def test_short_eq_handoff_fences_late_control_pair_and_stop_changes(self):
        for control in ('short-eq-controls','short-eq-side','short-eq-stop','short-eq-silent','short-eq-dependency-gap',
                        'short-eq-early-end','short-eq-seek','short-eq-tempo','short-eq-phase','short-eq-signal-loss',
                        'short-eq-source-loss','short-eq-endpoint-seek','short-eq-endpoint-silent',
                        'short-eq-endpoint-quiet','short-eq-endpoint-phase','short-eq-endpoint-tempo',
                        'short-eq-endpoint-pair-tempo','short-eq-endpoint-late-quiet','short-eq-endpoint-delayed'):
            with self.subTest(control=control):
                self.simulate_run(30,8,128,bpms=[120]*4,control=control)

    def test_short_eq_endpoint_restarts_the_entire_proof_after_one_native_timeout(self):
        self.simulate_run(30,8,128,bpms=[120]*4,control='short-eq-endpoint-timeout-once')

    def test_short_eq_endpoint_rechecks_a_briefly_quiet_routed_meter_once(self):
        self.simulate_run(30,8,128,bpms=[120]*4,control='short-eq-endpoint-recheck-transient')

    def test_short_eq_endpoint_quiet_recheck_never_releases_on_uncertain_proof(self):
        for condition in ('persistent','late','missing','stop','fader','master','spare','shared-budget',
                          'incoming-eq','control','final-read-expired','foreign-after-roles',
                          'final-identity-expired','final-identity-control'):
            with self.subTest(condition=condition):
                self.simulate_run(30,8,128,bpms=[120]*4,control=f'short-eq-endpoint-recheck-{condition}',
                                  four=condition=='spare')

    def test_short_eq_endpoint_rejects_persistent_timeout_and_never_repeats_pause(self):
        for control in ('short-eq-endpoint-timeout-persistent','short-eq-endpoint-changed-after-retry',
                        'short-eq-endpoint-pause-unconfirmed','short-eq-endpoint-pause-ignored',
                        'short-eq-endpoint-outgoing-changed','short-eq-endpoint-identity-expired',
                        'short-eq-endpoint-loaded-after-pause','short-eq-endpoint-pause-receipt-expired'):
            with self.subTest(control=control):
                self.simulate_run(30,8,128,bpms=[120]*4,control=control)

    def test_short_eq_pre_fader_input_can_verify_a_low_band_intro(self):
        self.simulate_run(30,8,128,bpms=[120]*4,control='short-eq-prefader-intro')

    def test_short_eq_pre_fader_proof_preserves_silence_phase_and_missing_meter_holds(self):
        for scenario in ('silent','offphase','meter-drift','unavailable'):
            with self.subTest(scenario=scenario):
                self.simulate_run(30,8,128,bpms=[120]*4,control=f'short-eq-prefader-{scenario}')

    def test_short_eq_rechecks_one_quiet_incoming_bass_sample_inside_its_window(self):
        self.simulate_run(30,8,128,bpms=[124]*4,control='short-eq-bass-retry-transient')

    def test_short_eq_rechecks_one_quiet_incoming_lead_sample_inside_its_window(self):
        self.simulate_run(30,8,128,bpms=[123]*4,control='short-eq-lead-retry-transient')

    def test_short_eq_lead_recheck_stays_on_hold_without_current_proof(self):
        for case in ('persistent','zero','missing','late','insufficient','owner','master','spare','fader','cue','eq','stop',
                     'automix','identity','phase','late-both-cues','late-window','late-tempo'):
            with self.subTest(case=case):
                self.simulate_run(30,8,128,bpms=[123]*4,control=f'short-eq-lead-retry-{case}',four=case=='spare')

    def test_short_eq_rechecks_nonzero_routed_signal_before_the_outgoing_treble_cut(self):
        self.simulate_run(30,8,128,bpms=[124]*4,control='short-eq-routed-treble-transient')

    def test_short_eq_routed_recheck_waits_for_the_owned_midrange_schedule(self):
        self.simulate_run(30,8,128,bpms=[124]*4,control='short-eq-routed-treble-mid-delayed')

    def test_short_eq_routed_recheck_holds_for_edited_or_unsettled_midrange(self):
        for condition in ('mid-edited','mid-too-late'):
            with self.subTest(condition=condition):
                self.simulate_run(30,8,128,bpms=[124]*4,control=f'short-eq-routed-treble-{condition}')

    def test_short_eq_routed_treble_recheck_never_cuts_on_quiet_or_changed_controls(self):
        for case in ('persistent','cue','fader','owner','late','incoming-eq','other-playing',
                     'outgoing-quiet','late-owner','late-identity','late-pause','stream-error','stop',
                     'late-other-playing','late-master'):
            with self.subTest(case=case):
                self.simulate_run(30,8,128,bpms=[124]*4,control=f'short-eq-routed-treble-{case}',
                                  four=case in ('other-playing','late-other-playing'))

    def test_short_eq_early_bass_recheck_preserves_hold_and_operator_authority(self):
        for case in ('persistent','insufficient','late','phase','silent','owner','cue','low-guard','stream-error'):
            with self.subTest(case=case):
                self.simulate_run(30,8,128,bpms=[124]*4,control=f'short-eq-bass-retry-{case}')

    def test_short_eq_bass_recheck_bounds_prerequisite_reads_and_late_replies(self):
        for case in ('low-timeout','low-late'):
            with self.subTest(case=case):
                self.simulate_run(30,8,128,bpms=[124]*4,control=f'short-eq-bass-retry-{case}')

    def test_short_eq_takeover_reports_actual_unverified_input(self):
        from hyphy_engine.vdj_mixing import ShortEQInputUnverified

        session = DJSession(threading.Lock())
        session.update(active=True,phase='mixing')
        session.control_lock.acquire()
        with patch.object(session,'connect',return_value=nullcontext(Mock())):
            session._work(Mock(side_effect=ShortEQInputUnverified({'status':'signal-quiet'})))
        self.assertEqual(session.state['phase'],'takeover')
        self.assertIn('signal was below the verification floor',session.state['message'])
        self.assertIn('Automatic mixing is paused',session.state['message'])

    def test_short_eq_takeover_reports_endpoint_evidence_without_claiming_on_air_audio(self):
        from hyphy_engine.vdj_mixing import ShortEQEndpointUnverified

        session = DJSession(threading.Lock())
        session.update(active=True,phase='mixing')
        session.control_lock.acquire()
        failure = ShortEQEndpointUnverified({'status':'signal-quiet','level':.008})
        with patch.object(session,'connect',return_value=nullcontext(Mock())):
            session._work(Mock(side_effect=failure))
        self.assertEqual(session.state['phase'],'takeover')
        self.assertEqual(session.state['message'],
                         'The incoming deck signal was below the verification floor at the short crossfade endpoint. '
                         'Automatic mixing is paused.')
        self.assertEqual(session.state['events'][-1]['text'],session.state['message'])

    def test_short_eq_takeover_reports_unconfirmed_controls_without_attributing_an_operator_edit(self):
        from hyphy_engine.vdj_mixing import ShortEQControlUnverified

        session = DJSession(threading.Lock())
        session.update(active=True,phase='mixing')
        session.control_lock.acquire()
        reason = 'The planned EQ or channel level was not confirmed before the short EQ recheck.'
        with patch.object(session,'connect',return_value=nullcontext(Mock())):
            session._work(Mock(side_effect=ShortEQControlUnverified(reason)))
        self.assertEqual(session.state['phase'],'takeover')
        self.assertEqual(session.state['message'],reason+' Automatic mixing is paused.')

    def test_bounded_flat_tempo_recovery_needs_a_fresh_exact_matched_pair_and_exit(self):
        for evidence in ('matched','matched-background','unmatched','changed-deck','changed-fader',
                         'unverified-cue','pending','pitch-limit','linked','cleanup','late-cleanup'):
            with self.subTest(evidence=evidence):
                self.simulate_run(30,8,128,bpms=[120]*4,control='flat-drift-'+evidence,
                                  background=evidence=='matched-background')

    def test_fixed_playlist_flat_tempo_confirmation_requires_two_coherent_exact_pair_witnesses(self):
        from hyphy_engine.playlists import FixedPlaylist, loaded_scope
        from hyphy_engine.tempo_planner import FlatTempoChanged, TempoRamp
        from hyphy_engine.vdj_mixing import MixerControlChanged

        cases = {
            'transient': (2,None), 'trigger-identity': (0,'pair-or-cue'), 'trigger-cue': (0,'pair-or-cue'),
            'persistent-drift': (1,'tempo-unconfirmed'), 'late-identity': (2,'pair-or-cue'),
            'late-native-identity': (2,'native-route-or-controls'),
            'late-cue': (2,'pair-or-cue'), 'late-native-cue': (2,'native-route-or-controls'),
            'late-drift': (2,'tempo-unconfirmed'), 'late-seek': (2,'clock-unconfirmed'),
            'late-native-seek': (2,'clock-unconfirmed'), 'changed-roster': (0,'native-route-or-controls'),
            'late-controls': (2,'native-route-or-controls'), 'late-pitch': (2,'native-route-or-controls'),
            'late-spare': (2,'native-route-or-controls'), 'late-arm': (2,'authority'), 'late-retime': (2,'authority'),
            'operator': (2,'authority'), 'timed-out': (2,'authority'), 'runway': (0,'runway'),
            'recording-tail': (2,'runway'),
        }
        for mode in ('saved','smart-shuffle'):
            for case,(sample_count,reason) in cases.items():
                with self.subTest(mode=mode,case=case):
                    session = DJSession(threading.Lock())
                    self.addCleanup(session.crate.close)
                    session.native_analysis = True
                    active, incoming = session.pair_decks = (1,2) if mode=='saved' else (2,1)
                    session.folder = {'id':identity('folder'), 'name':'Fixture playlist'}
                    target = 121.9850769
                    order = [{'id':name,'bpm':target,'engine':{'selection_id':identity(name)}}
                             for name in ('exact-outgoing','exact-incoming','later-exact-slot')]
                    playlist = FixedPlaylist.create(playlist_id='fixture-playlist',folder=session.folder,
                        records=order,session_id=session.state['id'],loaded_scope=loaded_scope(session.state))
                    if mode=='smart-shuffle':
                        playlist = playlist.shuffled(tuple(reversed(playlist.tracks)),timing=(60,(30,60)))
                        order = list(playlist.tracks)
                    session.fixed_playlist,session.active_playlist_id = playlist,playlist.id
                    cue = {'trackId':order[1]['id'],'entryBeat':32.,'entrySeconds':15.963,'replayVerified':True}
                    row = {'toBpm':target,'fromBpm':target,'startOffsetBeats':0,'durationBeats':0}
                    plan = {'id':'verified-fixed-plan','applied':True,'selections':[{},cue], 'tempoSchedule':[row]}
                    window = {'mixAtBeat':117. if case=='runway' else 128.,'endBeat':136.}
                    session.update(active=True,phase='playing',index=0,startedAt=46.,order=order,executionPlan=plan,
                                   playlist=playlist.status('playing',position=1),entryCadence=[60],timing=window)
                    session.state['setlist']['allowReorder'] = False
                    ramp = session.tempo_ramp = TempoRamp(Mock(),Mock())
                    ramp.arm(order[0],active,row,0.)
                    mixer = session.mixer = Mock(outgoing=active,incoming=incoming,ramps={},armed={active:{},incoming:{}})
                    now,observations = [100.],[]
                    cross = 0. if active==1 else 1.

                    def frame(bpm, *, wrong_id=False, cue_shift=0., seek=0.):
                        elapsed = now[0]-100.
                        playing = {'deck':active,'id':order[0]['id'],'loaded':True,'playing':True,
                                   'bpm':bpm,'beatPosition':110+elapsed*target/60,
                                   'position':54+elapsed+seek,'phaseClock':now[0]}
                        paused = {'deck':incoming,'id':'wrong' if wrong_id else order[1]['id'],
                                  'loaded':True,'playing':False,'bpm':121.98509979,
                                  'beatPosition':cue['entryBeat'],'position':cue['entrySeconds']+cue_shift}
                        return {'decks':sorted((playing,paused),key=lambda deck:deck['deck']),
                                'sampledAt':now[0],'crossfader':cross}

                    def telemetry(_client, *, clock_only):
                        self.assertTrue(clock_only)
                        now[0] += .07
                        observations.append(now[0])
                        late = len(observations)==2
                        if late and case=='operator':session._transport_generation += 1
                        if late and case=='timed-out':now[0] += .65
                        if late and case=='late-arm':mixer.ramps['in_level'] = incoming
                        if late and case=='late-retime':session.update(timing={**window,'mixAtBeat':132.})
                        bpm = 121.74 if case=='persistent-drift' or late and case=='late-drift' else 121.9609375
                        return frame(bpm,wrong_id=late and case=='late-identity',
                                     cue_shift=.006 if late and case=='late-cue' else 0.,
                                     seek=.3 if late and case=='late-seek' else 0.)

                    def read(_client, field, deck=None, argument=None):
                        late = len(observations)==2
                        elapsed = now[0]-100.
                        last_seek = 1 if late and case=='late-native-seek' else 0
                        return {'deck_count':2. if case=='changed-roster' else 4.,
                                'automix':False,'linked_pitch':False,'internal_mixer':True,
                                'mixer_bypassed':False,'eq_bypassed':False,'load_error':False,'loop_active':False,
                                'pitch_slider':.52 if late and case=='late-pitch' and deck==incoming else .5,
                                'master_deck':deck==active,'playing':deck==active or late and case=='late-spare' and deck==3,
                                'crossfader_side':True,'crossfader':cross,'loaded':True,
                                'beat_position':110+elapsed*target/60 if deck==active else cue['entryBeat'],
                                'duration_ms':60_000 if case=='recording-tail' else 200_000,
                                'position_ms':1000*(54+elapsed+last_seek) if deck==active else
                                    1000*cue['entrySeconds']+(6 if late and case=='late-native-cue' else 0)}[field]

                    def validate(_client, *, check_stems):
                        self.assertFalse(check_stems)
                        if len(observations)==2 and case=='late-controls':
                            raise MixerControlChanged('Fixture armed control movement.')

                    def wait(seconds):
                        now[0] += seconds

                    def selection_matches(_client, _track, deck):
                        return not (case=='late-native-identity' and len(observations)==2 and deck==incoming)

                    client = Mock()
                    client.native_deadline.side_effect = lambda _:nullcontext()
                    mixer.validate_armed.side_effect = validate
                    with (patch('hyphy_engine.vdj_session.time.monotonic',side_effect=lambda:now[0]),
                          patch('hyphy_engine.vdj_session.time.time',side_effect=lambda:now[0]),
                          patch.object(session,'telemetry',side_effect=telemetry),patch.object(session,'read',side_effect=read),
                          patch.object(session,'matches_recording',side_effect=selection_matches),
                          patch.object(session,'execute') as execute,patch.object(session,'send') as send,
                          patch.object(session,'sleep',side_effect=wait)):
                        initial = frame(121.74,wrong_id=case=='trigger-identity',
                                        cue_shift=.25 if case=='trigger-cue' else 0.)
                        with self.assertRaises(FlatTempoChanged):
                            ramp.tick(client,initial['decks'][active-1],initial['decks'][incoming-1])
                        args = client,playlist,ramp,initial,99.99,window,session.pair_decks,tuple(order[:2])
                        if reason:
                            with self.assertRaises(FlatTempoChanged):
                                session.confirm_fixed_playlist_flat_tempo(*args)
                        else:
                            session.confirm_fixed_playlist_flat_tempo(*args)
                            observed = frame(121.9609375)['decks']
                            self.assertEqual(ramp.tick(client,observed[active-1],observed[incoming-1])['targetBpm'],target)
                        execute.assert_not_called()
                        send.assert_not_called()
                    self.assertEqual(len(observations),sample_count)
                    self.assertEqual(ramp.row,row)
                    self.assertFalse(ramp.observed_flat)
                    self.assertEqual(session.state['executionPlan'],plan)
                    self.assertEqual(session.state['order'],order)
                    event = session.state['events'][-1]
                    self.assertEqual(event['stage'],'fixed-playlist-flat-tempo-check')
                    self.assertEqual((event['outcome'],event.get('reason')),('held',reason) if reason else ('transient',None))
                    if reason is None:
                        self.assertEqual((event['triggerBpm'],event['firstBpm'],event['secondBpm']),
                                         (121.74,121.9609375,121.9609375))
                        self.assertEqual(session.state['timing'],window)

    def test_tempo_hold_restores_only_the_exact_still_owned_paused_playlist_arm(self):
        from hyphy_engine.playlists import FixedPlaylist, loaded_scope
        from hyphy_engine.vdj_mixing import TransitionMixer

        cases = ('restored','foreign-recording','moved-cue','operator-eq','active-spare','native-refused',
                 'revoked','unconfirmed')
        before = {'eq_low_freq':.5,'eq_high_freq':.5,'eq_mid_freq':.5,'stem Vocal':.5,'stem Instru':.5,'level':.5625}
        written = {'eq_low_freq':0.,'stem Vocal':0.,'stem Instru':0.,'level':.421875}
        for case in cases:
            with self.subTest(case=case):
                session = DJSession(threading.Lock())
                self.addCleanup(session.crate.close)
                session.native_analysis = True
                session.pair_decks = pair = (1,2)
                session.folder = {'id':identity('playlist-folder'),'name':'Fixture'}
                order = [{'id':name,'bpm':121.985,'engine':{'selection_id':identity(name)}} for name in ('out','in','later')]
                playlist = FixedPlaylist.create(playlist_id='playlist',folder=session.folder,records=order,
                    session_id=session.state['id'],loaded_scope=loaded_scope(session.state))
                session.fixed_playlist,session.active_playlist_id = playlist,playlist.id
                cue = {'trackId':'in','entryBeat':32.,'entrySeconds':15.963,'replayVerified':True}
                session.update(active=True,phase='playing',index=0,startedAt=1.,order=order,entryCadence=[60],
                    playlist=playlist.status('playing'),executionPlan={'id':'measured','applied':True,'selections':[{},cue]})
                session.state['setlist']['allowReorder'] = False
                recipe = {'fadeBeats':8}
                mixer = session.mixer = TransitionMixer(Mock(),Mock())
                mixer.outgoing,mixer.incoming,mixer.recipe = 1,2,recipe
                mixer.arm_readback = before,written
                armed = {**before,**written}
                mixer.armed = {1:before,2:armed}
                controls = {**armed}
                if case=='operator-eq':controls['stem Vocal'] = .125
                cue_frame = {'id':'in','playing':False,'beatPosition':32.,'position':15.963}
                authority = session.timed_play_retry_scope(),session._transport_generation
                client = Mock()
                client.native_deadline.side_effect = lambda cutoff:nullcontext()

                def read(_client, field, deck=None, argument=None):
                    return {'deck_count':4.,'automix':False,'crossfader':0.,'crossfader_side':True,
                            'master_deck':deck==1,'playing':deck==1 or case=='active-spare' and deck==3,
                            'beat_position':32.,'position_ms':15963.+(10. if case=='moved-cue' else 0.)}[field]

                def native_restore(pair, ids, *, cue, observed, restore, cutoff, dispatch):
                    self.assertEqual((pair,ids,cue),((1,2),('out','in'),{'beat':32.,'positionMs':15963.}))
                    self.assertEqual(observed,armed)
                    self.assertEqual(restore,{name:before[name] for name in written})
                    if case=='revoked':session._transport_generation += 1
                    dispatch('synthetic restore')
                    if case=='native-refused':return False
                    if case=='restored':controls.update(restore)
                    return True

                client.guarded_paused_mixer_restore.side_effect = native_restore
                with (patch.object(session,'read',side_effect=read),patch.object(session,'send') as send,
                      patch.object(session,'matches_recording',side_effect=lambda client,track,deck:
                          not (case=='foreign-recording' and deck==2)),
                      patch.object(mixer,'read',side_effect=lambda client,deck:controls.copy() if deck==2 else before.copy())):
                    message = session.restore_fixed_playlist_paused_arm(client,playlist,authority,pair,tuple(order[:2]),
                                                                        recipe,cue,cue_frame)
                    allowed_send = case in ('restored','native-refused','unconfirmed')
                    self.assertEqual(send.call_count,int(allowed_send))
                    if allowed_send:send.assert_called_once_with(client,'synthetic restore')
                event = session.state['events'][-1]
                self.assertEqual((event['stage'],event['deck']),('fixed-playlist-paused-mixer-cleanup',2))
                self.assertEqual(session.state['order'],order)
                self.assertEqual(session.state['phase'],'playing')
                self.assertIn('Deck B',message)
                if case=='restored':
                    self.assertEqual(controls,before)
                    self.assertIsNone(mixer.arm_readback)
                    self.assertEqual(event['outcome'],'restored')
                else:
                    expected = {**armed,'stem Vocal':.125} if case=='operator-eq' else armed
                    self.assertEqual(controls,expected)
                    self.assertEqual(event['outcome'],'unconfirmed' if case=='unconfirmed' else 'held')
                self.assertEqual(bool(session.state.get('resumeBlocked')),case=='unconfirmed')
                if case=='unconfirmed':
                    self.assertEqual(session.state['cleanupPending'],{'ramps':[],'unknown':False,
                                                                     'pausedMixerArm':{'deck':2,'controls':before}})
                    paused = [False]

                    def recovery_read(reading):
                        if reading.field=='deck_count':return 4.
                        if reading.field=='playing':return not paused[0] and reading.deck==3
                        if reading.field=='control':return controls[reading.argument]
                        raise AssertionError(reading)

                    class RecoveryPeer:
                        read = staticmethod(recovery_read)
                        native_deadline = staticmethod(lambda cutoff:nullcontext())
                        clear_paused_mixer_restore_scratch = Mock()
                        execute = Mock()

                    recovery = RecoveryPeer()
                    with self.assertRaisesRegex(BridgeError,'Stop explicitly'):
                        session.retry_paused_cleanup(recovery,fresh_set_decks=(1,2))
                    recovery.clear_paused_mixer_restore_scratch.assert_not_called()
                    with self.assertRaisesRegex(BridgeError,'Pause all four decks'):
                        session.retry_paused_cleanup(recovery)
                    recovery.clear_paused_mixer_restore_scratch.assert_not_called()
                    paused[0] = True
                    with self.assertRaisesRegex(BridgeError,'Deck B mixer controls still differ'):
                        session.retry_paused_cleanup(recovery)
                    self.assertTrue(session.state['resumeBlocked'])
                    controls.update(before)  # The operator restores the affected controls in VirtualDJ.
                    session.retry_paused_cleanup(recovery)
                    self.assertFalse(session.state['resumeBlocked'])
                    self.assertIsNone(session.state['cleanupPending'])
                    self.assertEqual(recovery.clear_paused_mixer_restore_scratch.call_count,2)
                    recovery.execute.assert_not_called()

    def test_stop_coalesced_with_a_held_playlist_arm_does_not_reset_either_mixer(self):
        from hyphy_engine.playback import Action
        from hyphy_engine.vdj_mixing import TransitionMixer

        for held in (False,True):
            with self.subTest(held=held):
                session = DJSession(threading.Lock())
                self.addCleanup(session.crate.close)
                mixer = session.mixer = TransitionMixer(Mock(),Mock())
                mixer.baselines = {1:{'level':.5625},2:{'level':.5625}}
                mixer.preserve_paused_arm_on_stop = held
                session.update(active=True,phase='playing')

                class StopPeer:
                    execute = Mock()

                    def read(self, reading):
                        self_field = reading.field
                        if self_field=='playing':return False
                        raise AssertionError(reading)

                stop = StopPeer()

                def failed_worker(_client):
                    session.stop_audio = True  # An operator Stop joined the terminal handoff worker.
                    raise BridgeError('Fixture pre-Play tempo hold.')

                session.control_lock.acquire()
                with patch.object(session,'connect',side_effect=lambda **kwargs:nullcontext(stop)):
                    session._work(failed_worker)
                self.assertEqual(stop.execute.call_args_list[0].args,(Action('pause',1),Action('pause',2)))
                self.assertEqual([call.args for call in stop.execute.call_args_list[1:]],
                    [] if held else [(Action('set_control',deck,('level',.5625)),) for deck in (1,2)])

    def test_solo_opening_tempo_recovery_requires_native_settlement_and_current_authority(self):
        from hyphy_engine.tempo_planner import FlatTempoChanged, TempoRamp

        cases = ('settled','transient','unstable','pitch','linked','automix','spare','wrong-side',
                 'changed-cue','seek','stalled','native-mismatch','too-large','no-runway','revoked','operator')
        for case in cases:
            with self.subTest(case=case):
                session = DJSession(threading.Lock())
                self.addCleanup(session.crate.close)
                session.mixer = Mock()
                session.pair_decks = (1,2)
                track = {'id':'opened'}
                target = 127.46811676
                settled = 127.19335175
                row = {'toBpm':target,'fromBpm':target,'startOffsetBeats':4,'durationBeats':0}
                applied = {'id':'sole-opening-plan','applied':True,'orderIds':[track['id']],'tempoSchedule':[row]}
                analysis = {'tracks':[{'id':track['id'],'duration':200,
                    'cueCandidates':[{'exitBeat':230,'endBeat':260,'maxBlendBeats':16,'replayVerified':True}]}]}
                session.update(active=True,phase='playing',index=0,order=[track],executionPlan=applied,
                               analysis=analysis,startedAt=99.0,rollingQueue={'status':'ready'},
                               startup={'id':'operator-request','status':'ready','deck':1,'openingId':track['id'],'playingAt':99.0},
                               queuedUpdate={'id':'current-draft','status':'analyzing',
                                             'source':'operator' if case=='operator' else 'planner'})
                ramp = session.tempo_ramp = TempoRamp(Mock(),Mock())
                ramp.arm(track,1,row,0)
                clock = [100.]
                observations = []

                def frame(bpm,elapsed=0,paused='existing'):
                    return {'decks':[
                        {'deck':1,'id':track['id'],'loaded':True,'playing':True,
                         'bpm':bpm,'position':45+elapsed,'beatPosition':96+elapsed*settled/60},
                        {'deck':2,'id':paused,'loaded':True,'playing':False}],
                        'sampledAt':clock[0],'crossfader':0}

                def telemetry(_client, *, clock_only):
                    self.assertTrue(clock_only)
                    observations.append(clock[0])
                    second = len(observations)==2
                    bpm = { 'transient':target, 'too-large':127.081,
                            'unstable':settled + (.08 if second else 0)}.get(case,settled)
                    elapsed = (0 if case=='stalled' else clock[0]-99.97) + (8 if case=='seek' and second else 0)
                    if case=='revoked' and second:
                        session._transport_generation += 1
                    return frame(bpm,elapsed,'operator-cue' if case=='changed-cue' and second else 'existing')

                def read(_client, field, deck=None, argument=None):
                    if field=='playing':
                        return deck==1 or (case=='spare' and deck==3 and len(observations)==2)
                    return {'deck_count':4,'automix':case=='automix','crossfader':0,
                            'crossfader_side':case!='wrong-side','recording_id':track['id'],
                            'original_bpm':target if case in ('transient','native-mismatch') else 127.081
                                if case=='too-large' else settled+(.08 if case=='unstable' and len(observations)==2 else 0),
                            'pitch_slider':.52 if case=='pitch' else .49999997,
                            'linked_pitch':case=='linked','loop_active':False}[field]

                def wait(seconds):
                    clock[0] += seconds

                client = Mock()
                client.native_deadline.side_effect = lambda _:nullcontext()
                if case=='no-runway':
                    analysis['tracks'][0]['cueCandidates'].clear()
                with (patch('hyphy_engine.vdj_session.time.monotonic',side_effect=lambda:clock[0]),
                      patch('hyphy_engine.vdj_session.time.time',side_effect=lambda:clock[0]),
                      patch.object(session,'telemetry',side_effect=telemetry),patch.object(session,'read',side_effect=read),
                      patch.object(session,'execute') as execute,patch.object(session,'sleep',side_effect=wait)):
                    initial = frame(settled)
                    with self.assertRaises(FlatTempoChanged):
                        ramp.tick(client,initial['decks'][0],initial['decks'][1])
                    if case not in ('settled','transient'):
                        with self.assertRaises(FlatTempoChanged):
                            session.recover_solo_opening_tempo(client,ramp,initial,99.97)
                        self.assertFalse(ramp.observed_flat)
                    else:
                        result, sampled_at = session.recover_solo_opening_tempo(client,ramp,initial,99.97)
                        self.assertEqual(len(observations),2)
                        self.assertEqual(sampled_at,observations[-1])
                        if case=='settled':
                            self.assertEqual(ramp.observed_tempo_for_flat_row(row),settled)
                            self.assertEqual(session.state['tempoControl']['basis'],'verified-solo-opening-tempo')
                            self.assertEqual(session.state['events'][-1]['stage'],'solo-opening-tempo-settled')
                            with self.assertRaises(FlatTempoChanged):
                                session.recover_solo_opening_tempo(client,ramp,result,clock[0])
                            self.assertEqual(len(observations),2)
                        else:
                            self.assertFalse(ramp.observed_flat)
                            self.assertEqual(ramp.tick(client,result['decks'][0],result['decks'][1])['targetBpm'],target)
                    execute.assert_not_called()
                ramp.send.assert_not_called()
                self.assertEqual(session.state['executionPlan'],applied)
                self.assertEqual(session.state['queuedUpdate']['id'],'current-draft')

    def test_solo_opening_settles_and_passes_native_tempo_to_the_first_handoff(self):
        for readback in ('drift','borderline','transient'):
            with self.subTest(readback=readback):
                self.simulate_run(30,8,128,control='solo-flat-'+readback,background=True)

    def test_solo_opening_tempo_step_during_successor_setup_preserves_the_paused_cue(self):
        self.simulate_run(30,8,128,control='solo-flat-successor',background=True)

    def test_uncertain_successor_pitch_cleanup_blocks_start_until_explicit_paused_retry(self):
        from hyphy_engine import playback_requests, session_recovery
        from hyphy_engine.playback import Reading
        from hyphy_engine.virtualdj_playback import SuccessorPitchCleanupUnconfirmed

        session = DJSession(threading.Lock())
        self.addCleanup(session.crate.close)
        session.pair_decks = (1,2)
        tracks = [{'id':name,'engine':{'selection_id':identity(name)}} for name in ('opener','successor')]
        opener,successor = tracks
        ramp = Mock(track=opener,observed_flat=False,row={'toBpm':127.2})
        frame = {'crossfader':0,'sampledAt':100,'decks':[
            {'deck':1,'id':opener['id'],'playing':True,'bpm':127.2},
            {'deck':2,'id':successor['id'],'playing':False,'bpm':127.47,'position':4.,'beatPosition':8.},
        ]}
        cue = {'replayVerified':True,'trackId':successor['id'],'entryBeat':8.,'entrySeconds':4.}
        prepared = {'beat':8.,'position':4.,'bpm':127.47,'pitch':.495}
        values = {Reading('deck_count'):4,Reading('beat_position',2):8.,Reading('position_ms',2):4000.,
                  Reading('loaded',2):True,Reading('pitch_slider',2):.495,Reading('pitch_range',2):.08,
                  Reading('bpm',2):127.47, Reading('playing',1):True, Reading('playing',2):False,
                  Reading('playing',3):False, Reading('playing',4):False}
        class Peer:
            def read(self, reading):
                return values[reading]

            def execute(self, *actions):
                writes(*actions)

        client = Peer()
        writes = Mock()
        client.clear_successor_pitch_scratch = Mock()
        client.guarded_successor_pitch = Mock()
        client.guarded_successor_pitch.side_effect = SuccessorPitchCleanupUnconfirmed('The pitch guard remains armed.')
        authorize = Mock()
        session.update(index=0,order=tracks,active=True,phase='playing',telemetry=frame)
        with (patch.object(session,'connect',return_value=nullcontext(client)),
              patch('hyphy_engine.copilot_commands.time.time',return_value=100),
              patch('hyphy_engine.opening_playback.require_solo_opening_route'),
              patch.object(session,'matches_recording',return_value=True),
              patch.object(session,'recover_solo_opening_tempo',return_value=(frame,100)),
              patch.object(session,'match_tempo',side_effect=lambda *a,**kw: kw['dispatch_guarded_ratio'](.993,128.1))):
            session.control_lock.acquire()
            session._work(lambda c: session.realign_solo_opening_successor(c,ramp,frame,99.8,successor,
                                                                           cue,prepared,authorize))
        self.assertEqual(session.state['phase'],'error')
        self.assertFalse(session.state['active'])
        self.assertEqual(session.state['lastError'],'The pitch guard remains armed.')
        self.assertTrue(session.state['resumeBlocked'])
        self.assertEqual(session.state['cleanupPending'],{'ramps':[],'unknown':False,'successorPitchScratch':True})
        self.assertEqual(client.guarded_successor_pitch.call_args.args,
                         ((opener['engine']['selection_id'],successor['engine']['selection_id']),4))
        writes.assert_not_called()

        restored = DJSession(threading.Lock())
        self.addCleanup(restored.crate.close)
        session_recovery._restore_cleanup_metadata(restored,session.snapshot())
        values[Reading('playing',1)] = False
        frame['decks'][0]['playing'] = False
        restored.update(phase='error',telemetry=frame)
        with self.assertRaisesRegex(playback_requests.FreshSetBlocked,'Stop explicitly with all physical decks paused'):
            restored.prepare_fresh_set()
        client.clear_successor_pitch_scratch.assert_not_called()
        values[Reading('playing',3)] = True  # An operator-owned spare is outside ordinary A/B state.
        with self.assertRaisesRegex(BridgeError,'All physical decks must be paused'):
            restored.retry_paused_cleanup(client)
        self.assertTrue(restored.state['resumeBlocked'])
        client.clear_successor_pitch_scratch.assert_not_called()

        values[Reading('playing',3)] = False
        with patch.object(restored,'connect',side_effect=lambda **_: nullcontext(client)):
            restored.stop(pause=True)
            restored.worker.join(timeout=2)
        self.assertFalse(restored.worker.is_alive())
        self.assertFalse(restored.state['resumeBlocked'])
        self.assertIsNone(restored.state['cleanupPending'])
        client.clear_successor_pitch_scratch.assert_called_once_with()
        self.assertEqual([action.kind for action in writes.call_args.args],['pause','pause'])

    def test_solo_opening_tempo_step_after_cached_successor_adopts_uses_the_same_cue(self):
        for change in ('','-cue','-manual-pitch','-tail'):
            with self.subTest(change=change):
                self.simulate_run(30,8,128,control='solo-flat-successor-adopted'+change,background=True)

    def test_committed_opening_corrects_two_native_fluid_steps_and_holds_on_unsafe_changes(self):
        for change in ('','-third','-excess','-static','-pitch','-late'):
            with self.subTest(change=change):
                self.simulate_run(60,16,256,control='solo-flat-successor-adopted-fluid'+change,background=True)

    def test_solo_opening_tempo_step_leaves_an_operator_cue_and_pitch_untouched(self):
        for change in ('cue','pitch'):
            with self.subTest(change=change):
                self.simulate_run(30,8,128,control='solo-flat-successor-'+change,background=True)

    def test_recovered_pitch_write_is_native_guarded_if_pitch_link_changes_during_dispatch(self):
        from hyphy_engine.playback import Reading
        from hyphy_engine.virtualdj_playback import VirtualDJConnection
        session=DJSession(threading.Lock())
        recording={'id':'2','engine':{'selection_id':identity('2')}}
        session.sleep=lambda _seconds:None

        class Peer:
            linked=False
            writes=[]
            def query(self,script,kind=None):
                return {'pitch_lock':self.linked,'deck 2 play':False,'deck 2 get_filepath':'2',
                        'deck 2 get_bpm absolute':120,'deck 2 is_fluid':False}[script]
            def send(self,script):
                self.linked=True  # Native state changed after the host's last read.
                self.writes.append(script)
                if not script.startswith('pitch_lock ? nothing :'):
                    raise AssertionError('An unconditional pitch write would move the playing deck.')

        peer=Peer()
        client=VirtualDJConnection(peer)
        with self.assertRaisesRegex(BridgeError,'unlinked pitch'):
            session.match_tempo(client,recording,2,120.4,guarded_pitch=True)
        self.assertEqual(peer.writes,['pitch_lock ? nothing : deck 2 play ? nothing : deck 2 pitch 100.333333%'])
        self.assertTrue(client.read(Reading('linked_pitch')))

    def simulate_run(self,seconds,blend,mix_at,revise=False,bpms=None,background=False,control=None,selected_spare=None,four=False,quick_insert=False,late_background=False,rolling_rescue=None,tail=None,*,loop_fallback=False,ordinary_mixer=False,fixed_later=None,later_rearm=None):
        """Deterministic peer simulation; this does not play or assess music."""
        flat_drift=control.removeprefix('flat-drift-') if control and control.startswith('flat-drift-') else None
        solo_successor_drift = bool(control and control.startswith('solo-flat-successor'))
        adopted_successor_drift = bool(control and control.startswith('solo-flat-successor-adopted'))
        fluid_opening = adopted_successor_drift and control.startswith('solo-flat-successor-adopted-fluid')
        successor_tail = control=='solo-flat-successor-adopted-tail'
        solo_drift = solo_successor_drift or control in ('solo-flat-drift','solo-flat-borderline','solo-flat-transient')
        opening_bpm = 127.4681167602539 if fluid_opening else 155.
        settled_opening_bpm = (127.19335174560547 if fluid_opening else
                               {'solo-flat-borderline':154.805,'solo-flat-transient':155.}.get(control,154.725))
        second_opening_bpm = 126.4 if control and control.endswith('-excess') else 126.58032989501953
        solo_proof_reads = []
        successor_step = []
        fluid_opening_guarded_writes = []
        successor_tail_revisions = []
        flat_observations=[]
        short_eq = bool(control and control.startswith('short-eq'))
        short_eq_with_ready_stems = control=='short-eq-prefader-rolling'
        fixed_playlist = bool(fixed_later or control and control.startswith('fixed-playlist'))
        playlist_resume = control.removeprefix('fixed-playlist-resume-') if control and control.startswith('fixed-playlist-resume-') else None
        band_spare = control.removeprefix('band-fade-spare-') if control and control.startswith('band-fade-spare-') else None
        band_roster = control.removeprefix('band-fade-roster-') if control and control.startswith('band-fade-roster-') else None
        band_roster_reads = []
        band_receipt = control.removeprefix('band-fade-receipt-') if control and control.startswith('band-fade-receipt-') else None
        band_release = control.removeprefix('band-fade-release-') if control and control.startswith('band-fade-release-') else None
        band_release_samples = []
        band_receipt_changes = []
        band_spare_started = []
        in_band_release_proof = False
        band_play_beats = []
        physical_band_layout = (control=='band-fade-physical-four' or band_spare is not None
                                or band_roster is not None or band_release=='spare')
        band_fade = physical_band_layout or band_receipt is not None or band_release is not None or control in ('band-fade','band-fade-silent')
        overlap_failure = control in ('short-eq-stream-rejected','short-eq-stream-rejected-foreign')
        overlap_foreign = control=='short-eq-stream-rejected-foreign'
        overlap_failed = []
        overlap_restored = []
        bass_retry = (control.removeprefix('short-eq-bass-retry-')
                      if short_eq and control.startswith('short-eq-bass-retry-') else None)
        bass_retry_reads = []
        bass_retry_waits = []
        lead_retry = (control.removeprefix('short-eq-lead-retry-')
                      if short_eq and control.startswith('short-eq-lead-retry-') else None)
        lead_retry_reads = []
        lead_probe_routed = []
        lead_late_mutation = lead_retry in ('identity','late-both-cues','late-window','late-tempo')
        treble_retry = (control.removeprefix('short-eq-routed-treble-')
                        if short_eq and control.startswith('short-eq-routed-treble-') else None)
        treble_initial = []
        treble_probes = []
        treble_retry_waits = []
        mid_dispatches = []
        endpoint_retry = (control.removeprefix('short-eq-endpoint-recheck-')
                          if short_eq and control.startswith('short-eq-endpoint-recheck-') else None)
        endpoint_meter_reads = []
        final_meter_case = (control.removeprefix('short-eq-final-meter-')
                            if short_eq and control.startswith('short-eq-final-meter-') else None)
        final_meter_cutoffs = []
        deferred_worker = []
        bass_read_cutoffs = []
        first_bass_cutoffs = []
        native_deadlines = []
        pre_fader = band_fade or short_eq and (control.startswith('short-eq-prefader-') or
                                              bass_retry is not None or lead_retry is not None)
        final_runway = short_eq and control.startswith('short-eq-final-runway-')
        late_index = 1 if control=='short-eq-final-runway-b' else 0
        final_runway_delay = []
        ready_priority = rolling_rescue == 'ready-priority'
        preload_fit = rolling_rescue.removeprefix('preload-fit-') if rolling_rescue and rolling_rescue.startswith('preload-fit-') else None
        fit_refusals = []
        ordinary_metadata = bool(rolling_rescue and rolling_rescue.startswith('ordinary-metadata-'))
        if ordinary_metadata:
            rolling_rescue = rolling_rescue.removeprefix('ordinary-')
        shorter_exit = bool(rolling_rescue and rolling_rescue.startswith('shorter-exit'))
        short_exit_settle = rolling_rescue in ('shorter-exit-replaced-after-load','shorter-exit-pin-after-load')
        short_exit_adoption = rolling_rescue in ('shorter-exit-replaced-before-adoption','shorter-exit-pin-before-adoption')
        seek_during_rescan = rolling_rescue == 'moved-cue-seek-during-scan'
        changed_during_rescan = (seek_during_rescan or rolling_rescue in
                                 ('metadata-replacement-during-scan','moved-cue-foreign-during-scan'))
        missing_during_rescan = rolling_rescue in ('metadata-missing-read','moved-cue-missing-during-scan')
        rescan_interruptions = []
        cue_recheck = bool(rolling_rescue and rolling_rescue.startswith('cue-'))
        moved_cue = bool(rolling_rescue and rolling_rescue.startswith('moved-cue'))
        committed_cue = bool(rolling_rescue and rolling_rescue.startswith('moved-cue-committed'))
        committed_seek_during_settle = rolling_rescue == 'moved-cue-committed-seek-during-settle'
        refused_committed_cue = committed_cue and rolling_rescue != 'moved-cue-committed'
        settling_seek = []
        cue_cadence_changed = rolling_rescue in ('cue-cadence','moved-cue-cadence')
        measured_cue = moved_cue or cue_recheck
        metadata_recheck = measured_cue or bool(rolling_rescue and rolling_rescue.startswith('metadata-'))
        seek_before_stamp = rolling_rescue in ('moved-cue-before-stamp','moved-cue-beat-before-stamp','moved-cue-before-restamp')
        seek_before_restamp = rolling_rescue == 'moved-cue-before-restamp'
        unstamped_seek = []
        takeover_during_scan = rolling_rescue in ('moved-cue-spare-during-scan','moved-cue-automix-during-scan')
        prepared_seek = rolling_rescue in ('moved-cue-seek-after-preparation','moved-cue-seek-before-adoption',
                                           'moved-cue-seek-during-adoption-read')
        physical_takeover = takeover_during_scan or prepared_seek or rolling_rescue in (
            'moved-cue-spare-after-preparation','moved-cue-spare-before-adoption')
        physical_claims = []
        final_cue_frames = []
        metadata_fallback = seek_before_restamp or rolling_rescue in (
            'metadata-halftime','metadata-repeat','cue-repeat','moved-cue-repeat')
        metadata_revoked = rolling_rescue in ('metadata-stop','metadata-finite','metadata-wrong-deck','cue-wrong-deck',
                                              'moved-cue-missing','moved-cue-wrong-deck')
        recovery_basis = ('native-committed-paused-cue-moved' if committed_cue else 'native-paused-cue-moved' if moved_cue else
                          'native-cue-grid-changed' if cue_recheck else 'native-metadata-changed')
        metadata_updates = []
        metadata_declines = []
        stale_cue_read = []
        finite_before_exit = tail in ('finite-before-exit','finite-ready')
        before_preload = []
        tail_lookup_budgets = []
        earlier_tail_runway = []
        slow_mixer = bool(control and control.startswith('slow-mixer'))
        slow_transport = slow_mixer and control not in ('slow-mixer','slow-mixer-takeover')
        timed_retry = control.removeprefix('slow-mixer-retry-') if control and control.startswith('slow-mixer-retry-') else None
        later_timed_retry = bool(timed_retry and timed_retry.startswith('later-'))
        later_wait_change = timed_retry.removeprefix('later-wait-') if timed_retry and timed_retry.startswith('later-wait-') else None
        later_final_change = timed_retry.removeprefix('later-final-') if timed_retry and timed_retry.startswith('later-final-') else None
        later_changed = []
        after_later_runway = []
        later_position_shift = {}
        incoming_cue_beat_at = [None]
        fresh_cue_reads = []
        earlier_dispatch_beat = []
        later_success = timed_retry=='later-verified' or later_final_change=='normal-advance-after-runway'
        second_arm_change = timed_retry.removeprefix('second-arm-') if timed_retry and timed_retry.startswith('second-arm-') else None
        if second_arm_change:
            timed_retry = 'second'
        miss_limit = 2 if fixed_later or timed_retry in ('second','later-second') else 1
        if fixed_later == 'missed-later':miss_limit = 3
        if fixed_later == 'uncertain-nearby':miss_limit = 1
        arm_expiry = bool(control and control.startswith('slow-mixer-expired-arm'))
        uncertain_play = control=='slow-mixer-uncertain-arm'
        close_prefix = 'slow-mixer-expired-arm-close-'
        close_action = control.removeprefix(close_prefix) if control and control.startswith(close_prefix) else None
        missed = []
        probes = []
        ramp_reserved=control in ('ramp-reserved','ramp-reserved-go','ramp-reserved-resume')
        ramp_command=control.removeprefix('ramp-reserved-') if control in ('ramp-reserved-go','ramp-reserved-resume') else None
        s=DJSession(threading.Lock());pool=[{'id':str(i),'title':str(i),'bpm':155,'genre':'Drum & Bass','camelot':'2A'} for i in range(4)]
        if fluid_opening:
            bpms = [opening_bpm,128.72154235839844,128.,128.]
            for track,bpm in zip(pool,bpms,strict=True):
                track['bpm'] = bpm
        for track in pool:
            track['engine'] = {'selection_id':identity(track['id'])}
        if ordinary_metadata or shorter_exit or later_rearm or preload_fit:
            s.folder = {'id':identity('folder')}
            for track in pool:
                track['engine']['folder_id'] = s.folder['id']
                if preload_fit:
                    track['artist'] = f"Artist {track['id']}"
        s.update(candidates=pool);s.plan([t['id'] for t in pool],seconds=seconds)
        from test_cue_planner import fixture
        from hyphy_engine import ai_mix, cue_planner
        _,report,response=fixture(seconds=seconds)
        if control=='early-go':
            opener=report['tracks'][0]
            original=opener['cueCandidates'][0]
            opener['variableTempo']=False
            opener['cueCandidates'].append({**original,'id':'verified-earlier','entryBeat':16,
                'entrySeconds':16*60/155,'introEndSeconds':48*60/155,
                'exitBeat':80,'exitSeconds':80*60/155,'endBeat':112,'endSeconds':112*60/155})
            report['fingerprint']=cue_planner.fingerprint(report['tracks'])
        if control == 'hold-go' or (late_background and (metadata_recheck or shorter_exit or preload_fit or
                rolling_rescue in (None, 'missing-end', 'changed-preload'))):
            extended=report['tracks'][1 if late_background else 0]
            later=copy.deepcopy(extended['cueCandidates'][0])
            late_exit = 384 if tail or metadata_recheck or shorter_exit or preload_fit else 224 if rolling_rescue == 'changed-preload' else 192
            late_span = 8 if shorter_exit else 32
            later.update(id='verified-later',entryBeat=128,exitBeat=late_exit,endBeat=late_exit+late_span,
                         entrySeconds=128*60/155,exitSeconds=late_exit*60/155,endSeconds=(late_exit+late_span)*60/155)
            if shorter_exit:
                later['maxBlendBeats'] = late_span
            extended['cueCandidates'].append(later)
            if tail:
                extended['cueCandidates'].append({**later,'id':'verified-nearer','exitBeat':256,'endBeat':288,
                    'exitSeconds':256*60/155,'endSeconds':288*60/155})
            report['fingerprint']=cue_planner.fingerprint(report['tracks'])
        if bpms:
            for t,e,bpm in zip(pool,report['tracks'],bpms):
                t.update(bpm=bpm,engine={'selection_id':identity(t['id'])});e['bpm']=bpm
            report['targetBpm']=bpms[0];report['fingerprint']=cue_planner.fingerprint(report['tracks'])
        if fluid_opening:
            opener,successor = report['tracks'][:2]
            opener['cueCandidates'][0].update(entryBeat=0.,entrySeconds=1.603,exitBeat=256.,exitSeconds=122.316,
                                              endBeat=272.,endSeconds=129.90)
            successor['cueCandidates'][0].update(entryBeat=32.,entrySeconds=15.208)
            report['fingerprint'] = cue_planner.fingerprint(report['tracks'])
        if slow_mixer or short_eq:
            for track, exit_beat in zip(report['tracks'], (124,184,124,128)):
                cue = track['cueCandidates'][0]
                span = 8 if control=='short-eq-final-runway-unverified-outgoing' else 32
                cue.update(entrySeconds=32, introEndSeconds=48, exitBeat=exit_beat,
                           exitSeconds=exit_beat/2, endBeat=exit_beat+span, endSeconds=(exit_beat+span)/2)
            if overlap_failure:
                opener = report['tracks'][0]
                opener['cueCandidates'].append({**opener['cueCandidates'][0],
                    'id':'verified-overlap-recovery','exitBeat':164,'exitSeconds':82,'endBeat':196,'endSeconds':98})
            if timed_retry=='legacy-window':
                opener = report['tracks'][0]
                opener['cueCandidates'].append({**opener['cueCandidates'][0],
                    'id':'verified-after-second-miss','exitBeat':152,'exitSeconds':76,
                    'endBeat':184,'endSeconds':92})
            if later_timed_retry or fixed_later:
                opener = report['tracks'][0]
                later_cue = {**opener['cueCandidates'][0],
                    'id':'later-verified-exit','exitBeat':164,'exitSeconds':82,'endBeat':196,'endSeconds':98,
                    'replayVerified':timed_retry!='later-no-proof' and fixed_later!='missing-later-proof'}
                if timed_retry=='later-fade-edge':
                    later_cue.update(endBeat=172,endSeconds=86,maxBlendBeats=8)
                opener['cueCandidates'].append(later_cue)
            if timed_retry=='bass-rescope':
                from test_bass_swap import bar
                report['tracks'][0]['cueCandidates'][0]['bassBars']={'exit':[bar(-18)]*4+[bar(-60)]*4}
                report['tracks'][1]['cueCandidates'][0]['bassBars']={'entry':[bar(-35)]+[bar(-18)]*7}
            if control=='short-eq-final-runway-unverified-incoming':
                report['tracks'][1]['cueCandidates'][0]['maxBlendBeats'] = 8
            report['fingerprint'] = cue_planner.fingerprint(report['tracks'])
        for row in response['transitions']:
            row['blendBeats']=blend
            if blend==8:row['technique']='short-handoff'
        review=ai_mix.validate_plan(response,report,seconds)
        plan=cue_planner.compile_plan(review,report,pool,seconds);plan['applied']=True
        if band_fade:
            from test_vdj_mixing import measured_recipe
            for recipe,outgoing,incoming in zip(plan['transitions'],plan['selections'],plan['selections'][1:]):
                profile = measured_recipe()['bandProfile']
                profile['binding'] = {'outCueId':outgoing['id'],'inCueId':incoming['id'],
                                      'outBeat':outgoing['exitBeat'],'inBeat':incoming['entryBeat']}
                recipe['bandProfile'] = profile
        s.update(analysis=report,aiReview=review,executionPlan=plan)
        if overlap_failure:
            s.update(order=pool,candidates=pool)
            s.state['setlist']['sourceById'] = {track['id']:'planner' for track in pool}
        full_report=copy.deepcopy(report)
        changed_preload = rolling_rescue == 'changed-preload'
        if background:
            length = 3 if changed_preload or committed_cue else 2
            report=copy.deepcopy(report);report['tracks']=report['tracks'][:length];report['fingerprint']=cue_planner.fingerprint(report['tracks'])
            response=copy.deepcopy(response);response['selections']=response['selections'][:length];response['transitions']=response['transitions'][:length-1]
            review=ai_mix.validate_plan(response,report,seconds);plan=cue_planner.compile_plan(review,report,pool[:length],seconds);plan['applied']=True
            s.update(order=pool[:length],analysis=report,aiReview=review,executionPlan=plan,
                     setlist={**s.state['setlist'],'sourceById':{t['id']:'planner' for t in pool[:length]}})
        if fixed_playlist:
            from hyphy_engine.playlists import FixedPlaylist, loaded_scope
            folder={'id':identity('playlist'),'name':'Winter Test'}
            playlist=FixedPlaylist.create(playlist_id='playlist',folder=folder,
                                          records=pool,session_id=s.state['id'],loaded_scope=loaded_scope(s.state))
            if fixed_later=='smart-shuffle':playlist=playlist.shuffled(pool,timing=(30,(30,60)))
            s.fixed_playlist=playlist
            s.active_playlist_id=playlist.id
            if fixed_later:s.folder=folder
            s.update(playlist=playlist.status(),setlist={'allowReorder':False,'lockedIds':[],
                                                       'sourceById':{t['id']:'operator' for t in pool[:2]}})
        if quick_insert:s.plan(['0','1'],seconds=seconds,excerpt_bars=0,mix_style='quick')
        now=[0.0];cross=[0.0];fade=[None];sent=[];reads=[];ramps={};revised=[False];steered=[];loads=[]
        insertions=[]
        tail_observations=[]
        tail_terminal=[]
        finite_scopes=[]
        failed_scan_beat=[]
        revoked_draft=[]
        scan_jobs=[]
        master=[selected_spare or 1];sync_sources=[]
        from hyphy_engine import deck_rotation
        numbers=deck_rotation.FOUR if four or physical_band_layout or solo_successor_drift else deck_rotation.TWO
        controls={n:{'eq_low_freq':.5,'eq_mid_freq':.5,'eq_high_freq':.5,'level':1,'stem Vocal':.5,'stem Instru':.5} for n in numbers}
        decks=[{'deck':n,'loaded':True,'playing':False,'id':'','bpm':155,'beatPosition':64,'phase':0,'level':.2,'sync':True} for n in numbers]
        changed_assignments = set()
        source_levels = {}
        pre_fader_reads = []
        endpoint_attempts = []
        pause_ambiguous = control=='short-eq-endpoint-pause-unconfirmed'
        if control=='slow-mixer-spare':
            decks.extend({'deck':n,'playing':False,'id':f'spare-{n}','bpm':120,'beatPosition':0} for n in (3,4))
        if four:
            # C and D start as track preparation left them: fader down, filter off centre.
            for n in (3,4):controls[n].update(level=0,filter=.3)
            s.choose_rotation=lambda client:deck_rotation.FOUR
        if selected_spare:
            decks.extend({'deck':n,'loaded':True,'playing':False,'id':f'spare-{n}',
                          'bpm':111 if n==3 else 90,'beatPosition':0,'phase':0,'level':0,'sync':False} for n in (3,4))
        if control in ('resume','handback','paused-handback') or playlist_resume:
            s.update(phase='takeover',index=0,startedAt=-10,mixerBaselines=copy.deepcopy(controls))
            decks[0].update(id='0',playing=True,beatPosition=80)
            decks[1].update(id='1')
            if control=='handback':
                s.state['copilot']['mode']='off'
                controls[1].update(eq_low_freq=.77,eq_mid_freq=.86,eq_high_freq=1,level=.48)
            if control=='paused-handback' or playlist_resume in ('paused','spare-before-play'):
                s.update(phase='error',lastError='Deck tempos moved after alignment. No transition was sent.')
                decks[0]['playing']=False;cross[0]=.46
            if playlist_resume=='spare-playing':decks[2]['playing']=True
        class Peer:
            supports_source_signal = control=='short-eq-source-loss' or loop_fallback or timed_retry=='bass-rescope'
            supports_continuous_loops = loop_fallback
            supports_pre_fader_signal = pre_fader
            supports_guarded_pitch = solo_successor_drift
            def status(self):return {'automix':False,'decks':decks[:2]}
            def send(self,script):return send(self,script)
            def query(self,script,kind=None):return query(self,script,kind)
            @contextmanager
            def native_deadline(self,cutoff):
                native_deadlines.append(min(cutoff,native_deadlines[-1]) if native_deadlines else cutoff)
                try:
                    yield
                finally:
                    native_deadlines.pop()

            catalog_step_budget = (lambda self,seconds:nullcontext()) if ready_priority or tail=='missing' else None

            if solo_successor_drift:
                def guarded_successor_pitch(peer,selections,count,*,beat,position_ms,bpm,pitch,original_bpm,ratio,cutoff,dispatch):
                    assert (selections,count) == ((identity('0'),identity('1')),4)
                    assert cutoff > now[0]
                    assert (beat,position_ms) == (decks[1]['beatPosition'],decks[1]['position']*1000)
                    initial_bpm = settled_opening_bpm if fluid_opening_guarded_writes else opening_bpm
                    assert abs(bpm-initial_bpm)<.00001 and original_bpm==pool[1]['bpm']
                    assert abs(pitch-(.5+(bpm/original_bpm-1)/.16))<.000001
                    if successor_tail:
                        assert [track['id'] for track in s.state['order']]==['0','1','2']
                        assert successor_tail_revisions != [s.state['executionPlan']['id']]
                    dispatch(f'fixture exact paused deck 2 pitch {ratio*100:.6f}%')
                    if fluid_opening:
                        fluid_opening_guarded_writes.append((bpm,ratio*original_bpm,position_ms))

            if overlap_failure:
                def guarded_overlap_restore(self,pair,ids,count,*,hold,observed,restore,ramps,dispatch):
                    assert (pair,ids,count) == ((1,2),('0','1'),2)
                    overlap_restored.append(tuple(restore.items()))
                    dispatch('restore rejected overlap')

        def sleep(seconds):
            if tail:
                s.check()
            if (lead_retry and not lead_retry_reads and s.state['phase']=='mixing' and s.state['index']==0
                    and {'out_low','out_lead','in_low'} <= s.mixer.done):
                cue = round(s.state['executionPlan']['selections'][1]['entryBeat'])
                progress = decks[1]['beatPosition']-cue
                if progress<4 and progress+seconds*decks[1]['bpm']/60>=4:
                    seconds = (4.451860427856445-progress)*60/decks[1]['bpm']
            if (final_runway and not final_runway_delay and seconds==.045
                    and s.state['phase']=='mixing' and s.state['index']==late_index
                    and 'out_high' in s.mixer.done):
                target = s.state['timing']['mixAtBeat']
                outgoing = decks[late_index]
                position = outgoing['beatPosition']
                seconds = max(seconds, (target+6.02081298828125-position)*60/outgoing['bpm'])
                final_runway_delay.append(position + seconds*outgoing['bpm']/60-target)
            now[0]+=seconds
            for d in decks:
                if d['playing']:d['beatPosition']+=seconds*d['bpm']/60
            if fade[0]:
                start,initial,endpoint,tempo,actual_blend=fade[0];fraction=min(1,(now[0]-start)/(actual_blend*60/tempo))
                cross[0]=initial+(endpoint-initial)*fraction
            if band_spare=='before-play' and s.state['phase']=='playing' and decks[0]['beatPosition']>=mix_at:
                decks[2]['playing']=True
            if band_spare in ('release','endpoint') and s.handoff and s.handoff.band_fade:
                stage = s.handoff.band_fade
                if (band_spare=='release' and stage['phase']=='overlap' and cross[0]>=stage['hold']
                        or band_spare=='endpoint' and stage['phase']=='finishing' and cross[0]>=stage['end']):
                    decks[3]['playing']=True
            for start,deck,key,a,b,duration in ramps.values():
                fraction=max(0,min(1,(now[0]-start)/duration))
                controls[deck][key]=a+(b-a)*fraction
                if key=='pitch':
                    d=decks[deck-1];d['bpm']=pool[int(d['id'])]['bpm']*(1+(controls[deck][key]-.5)*.16)
            if bass_retry and bass_retry_reads and not bass_retry_waits and seconds==.08:
                bass_retry_waits.append(now[0])
                if bass_retry=='owner':
                    s.state['copilot']['command']={'id':'operator-control','action':'hold','status':'pending'}
                elif bass_retry=='cue':
                    decks[1]['beatPosition']+=1
                elif bass_retry=='low-guard':
                    controls[1]['eq_low_freq']=.5
                elif bass_retry=='stream-error':
                    decks[1]['error']=True
            if treble_initial and not treble_retry_waits and seconds>=.12:
                treble_retry_waits.append(now[0])
                if treble_retry=='cue':
                    decks[1]['beatPosition']+=1
                elif treble_retry=='fader':
                    cross[0]=.2
                elif treble_retry=='owner':
                    s.state['copilot']['command']={'id':'operator-control','action':'hold','status':'pending'}
                elif treble_retry=='incoming-eq':
                    controls[2]['eq_mid_freq']=.26
                    ramps.pop('hyphy_engine_in_mid',None)
                elif treble_retry=='other-playing':
                    decks[2]['playing']=True
                elif treble_retry=='outgoing-quiet':
                    decks[0]['level']=.007
                elif treble_retry=='stream-error':
                    decks[1]['error']=True
                elif treble_retry=='mid-edited':
                    controls[2]['eq_mid_freq']=.33333334
                    ramps.pop('hyphy_engine_in_mid',None)
        def telemetry(c,**kwargs):
            if later_timed_retry or fixed_later:
                for deck in decks:
                    deck['position'] = deck['beatPosition']/2
                if timed_retry=='later-duration':
                    decks[0]['controls'] = {'durationMs':80_000}
                if (later_success and s.state['phase']=='playing' and s.state['index']==1
                        and len(s.state['transitions'])==1 and not s.cancel.is_set()):
                    s.stop(pause=False)
            if overlap_failure and s.state['index'] >= 2:
                s.update(rollingQueue=None)
            if overlap_foreign and overlap_restored and s.state['phase']=='playing' and decks[1]['id']=='1':
                decks[1].update(id='3',error=False)
            if (overlap_failure and not overlap_failed and s.state['phase']=='mixing' and s.state['index']==0
                    and abs(cross[0]-.4)<.001 and all(controls[1][band]<.001
                                                       for band in ('eq_low_freq','eq_mid_freq'))):
                decks[1].update(playing=False, error=True)
                overlap_failed.append(now[0])
            if flat_drift=='matched-background' and s.state['index']==3:
                s.update(rollingQueue=None)  # End the finite witness after the staged queue adopts.
            if solo_drift and s.state['phase']=='playing':
                if successor_tail and s.state['index']==0 and len(s.state['order'])==2 and not successor_tail_revisions:
                    successor_tail_revisions.append(s.state['executionPlan']['id'])
                    s.revise_queue(['0','1','2'],source='planner')
                drift_after_adoption = len(s.state['order']) >= (3 if successor_tail else 2)
                if (s.state['index']==0 and s.state.get('timing')
                        and (drift_after_adoption if adopted_successor_drift else not solo_successor_drift or loads)):
                    rate = settled_opening_bpm
                    if fluid_opening:
                        elapsed = now[0] - s.state['startedAt']
                        second_step = 116. if control.endswith('-late') else 112.157
                        rate = opening_bpm if elapsed<55.071 else settled_opening_bpm
                        if elapsed>=second_step:
                            rate = second_opening_bpm
                            if control.endswith('-third') and elapsed>=116.:
                                rate = 126.29
                            if control.endswith('-pitch') and len(fluid_opening_guarded_writes)==1:
                                decks[1]['bpm'] = settled_opening_bpm+.08
                    if (not solo_successor_drift and control!='solo-flat-drift' and len(s.state['order'])==1
                            and not kwargs.get('clock_only')):
                        rate = 154.795
                    decks[0]['bpm'] = rate
                    if adopted_successor_drift and not successor_step:
                        successor_step.append(now[0])
                        if control.endswith('-cue'):
                            decks[1]['beatPosition'] += .06
                        elif control.endswith('-manual-pitch'):
                            decks[1]['bpm'] = 155.08
                elif s.state['index']==1:
                    s.update(rollingQueue=None)
                for row in decks:
                    if fluid_opening and row['id']=='0':
                        if row['playing']:
                            row['position'] = now[0]-s.state['startedAt']+1.603
                        continue
                    if fluid_opening and row['id']=='1':
                        row['position'] = 15.208+(row['beatPosition']-32)*60/pool[1]['bpm']
                        continue
                    rate = 155 if row['deck']==1 or solo_successor_drift else row['bpm']
                    row['position'] = row['beatPosition'] * 60 / rate
            if flat_drift and s.state['phase']=='playing' and s.state['index']==0 and s.state.get('timing'):
                if not flat_observations:
                    decks[0]['bpm']=120.4
                    if flat_drift!='unmatched':decks[1]['bpm']=120.4
                    if flat_drift=='unverified-cue':s.state['analysis']['tracks'][0]['cueCandidates']=[]
                elif len(flat_observations)==1:
                    if flat_drift=='changed-deck':decks[1]['id']='3'
                    if flat_drift=='changed-fader':cross[0]=.25
                    if flat_drift=='pending':s.state['copilot']['command']={'id':'operator','status':'pending'}
                    if flat_drift=='cleanup':s.update(resumeBlocked=True,cleanupPending={'unknown':True})
                elif len(flat_observations)==2 and flat_drift=='late-cleanup':
                    s.update(resumeBlocked=True,cleanupPending={'unknown':True})
                flat_observations.append(now[0])
                decks[1]['position']=s.state['executionPlan']['selections'][1]['entrySeconds']
            if short_eq:
                for deck in decks:
                    deck['phaseClock']=now[0]
                if (treble_retry and not treble_initial and s.state['phase']=='mixing' and s.state['index']==0
                        and kwargs.get('clock_only') and s.mixer
                        and {'out_low','out_lead','in_low','in_lead'}<=s.mixer.done
                        and decks[1]['beatPosition']-s.state['executionPlan']['selections'][1]['entryBeat']>=5):
                    decks[1]['level']=.009385183453559875 if treble_retry.startswith('mid-') else .0082276
                    treble_initial.append(now[0])
                if control=='short-eq-gap' and s.state['phase']=='mixing' and s.state['index']==0:
                    previous = s.state['transitionControl']
                    if previous is None:
                        sleep(.566/2-.16)
                    elif abs(previous['beat']-.566)<1e-8:
                        sleep(4.888-.16)
                if control=='short-eq-silent' and s.state['phase']=='mixing':
                    decks[1]['level']=0
                if pre_fader and s.state['phase']=='mixing' and s.state['index']==0:
                    decks[1]['level'] = .004 if controls[2]['eq_low_freq'] < .3 else .2
                    if (lead_retry and not lead_retry_reads and {'out_low','out_lead','in_low'} <= s.mixer.done
                            and decks[1]['beatPosition']-round(s.state['executionPlan']['selections'][1]['entryBeat'])>=4):
                        decks[1]['level']=.0036361776292324066
                    if control=='short-eq-prefader-offphase':
                        decks[1]['phase'] = .40
            if rolling_rescue and s.state['index'] >= 2:
                s.update(rollingQueue={'status':'held'})
            if late_background:
                for deck in decks:
                    # Optional native controls timed out on the final playing
                    # deck while the next waveform was still being measured.
                    # A grid-origin correction changes the beat label and
                    # preserves the audio timestamp at the same verified cue.
                    beat = deck['beatPosition'] - deck.get('gridFixtureOffset',0)
                    deck.update(position=beat*60/155,controls={})
            if cue_cadence_changed and len(stale_cue_read)==1 and kwargs.get('clock_only'):
                s.update(entryCadenceRevision='new-cadence')
                native = copy.deepcopy(decks)
                native[0]['id'] = '3'
                stale_cue_read.append('returned')
                return {'decks':native,'crossfader':cross[0],'sampledAt':now[0]}
            if (rolling_rescue in ('moved-cue-spare-before-adoption','moved-cue-seek-before-adoption',
                                  'moved-cue-seek-during-adoption-read') and not final_cue_frames
                    and len(loads)==4 and s.mixer and (s.mixer.outgoing,s.mixer.incoming)==(2,1)
                    and (s.state.get('queuedUpdate') or {}).get('status')=='ready'):
                final_cue_frames.append(True)
                if rolling_rescue=='moved-cue-seek-before-adoption':
                    seek_prepared_cue(1)
                elif rolling_rescue=='moved-cue-spare-before-adoption':
                    physical_claims.append(len(sent))
            if (ready_priority and s.state['index']==1 and ('2',1) not in loads
                    and (s.state.get('queuedUpdate') or {}).get('status') == 'ready'):
                clock_only = kwargs.get('clock_only', False)
                before_preload.append(('deck-clock',clock_only))
                if not clock_only:
                    sleep(.7)  # Optional console, cue and EQ reads.
            if shorter_exit and s.state['index']==1 and (s.state.get('queuedUpdate') or {}).get('status')=='ready':
                if rolling_rescue=='shorter-exit-foreign':
                    decks[0]['id'] = 'operator-cue'
                elif rolling_rescue=='shorter-exit-physical':
                    decks[1]['controls']['durationMs'] = (decks[1]['position']+2)*1000
                elif rolling_rescue=='shorter-exit-pinned':
                    s.update(setPins=['2'])
            if preload_fit and s.state['index']==1:
                pending = s.state.get('queuedUpdate') or {}
                if pending.get('status')=='ready' and pending.get('rollingTrackId')=='2':
                    evidence = pending['prepared']['analysis']['tracks'][1]
                    evidence['cueCandidates'] = [cue for cue in evidence['cueCandidates'] if cue['id']!='verified-later']
                    if preload_fit=='pin':
                        s.update(setPins=['2'])
                    elif preload_fit=='physical':
                        decks[1]['controls']['durationMs'] = (decks[1]['position']+2)*1000
            t={'decks':copy.deepcopy(decks[:4 if four and not fixed_playlist else 2]),'crossfader':cross[0],'sampledAt':now[0]}
            if band_fade:
                if in_band_release_proof and not band_spare_started:
                    decks[3]['playing'] = True
                    band_spare_started.append(True)
                for deck in t['decks']:
                    beat = deck['beatPosition']
                    deck.update(phaseClock=now[0],phase=beat%1,barPhase=(beat%4)/4,
                                position=beat*60/deck['bpm'])
                    if (control=='band-fade-silent' and s.state['phase']=='mixing'
                            and deck['deck']==s.mixer.incoming):
                        deck['level'] = 0
                    if (band_release and s.state['index']==0 and s.state['phase']=='mixing'
                            and deck['deck']==s.mixer.incoming and s.handoff and (stage := s.handoff.band_fade)
                            and stage['phase']=='finishing'):
                        travel = (cross[0]-stage['hold'])/(stage['end']-stage['hold'])
                        if band_release!='late' or travel>.7:
                            band_release_samples.append(now[0])
                            if len(band_release_samples)==1 or band_release=='quiet':
                                deck['level'] = .007
                            if band_release=='spare' and len(band_release_samples)==2:
                                decks[2]['playing'] = True
            s.update(telemetry=t);reads.append(now[0])
            if tail and s.state['index']==1 and s.state['phase']=='playing' and s.state['fadeBeats']==0:
                current = decks[1]
                goal = s.state['targetBeat']
                if current['playing'] and current['beatPosition']>=goal+12 and not tail_observations:
                    tail_observations.append(current['beatPosition'])
                    self.assertEqual(s.final_preparation_runway(pool[1],1,current),0)
                    if tail=='stop':
                        s.stop(expected={'sessionId':s.state['id'],'startedAt':s.state['startedAt']})
                    elif tail=='takeover':
                        s.stop(pause=False)
                if ((finite_before_exit or tail=='finite-after-exit') and not finite_scopes
                        and current['playing'] and current['beatPosition']>=goal+(-4 if finite_before_exit else 12)):
                    from hyphy_engine.dj_agent import DJAgent
                    agent = DJAgent(s,evaluator=Mock())
                    agent.playback_request={'status':'playing','sessionId':s.state['id'],'scope':'ongoing'}
                    message = 'Play those two and end the set'
                    agent.accept_session_scope({'sessionScope':{'mode':'finite','message':message},
                                                'trackIds':['0','1'],'search':None},
                                               agent.state['revision'],s.snapshot(),
                                               {'reason':'operator message','operatorRequest':{'text':message,'source':'voice'}})
                    self.assertIsNone(s.state['rollingQueue'])
                    self.assertEqual(agent.playback_request['scope'],'finite')
                    finite_scopes.append(goal)
                    if tail=='finite-ready':
                        s.state['queuedUpdate'].update(status='ready')
            if ramp_command and s.state['phase']=='playing' and s.state['index']==1:
                from hyphy_engine.copilot_commands import context
                active_beat=decks[1]['beatPosition']
                if not steered and active_beat>=108:
                    held=s.copilot_command('hold','reserved-hold',context(s.snapshot()))
                    self.assertTrue(held['copilot']['held']);steered.append('hold')
                elif steered==['hold'] and active_beat>=124:
                    s.copilot_command(ramp_command,'reserved-steer',context(s.snapshot()))
                    steered.append(ramp_command)
                elif steered==['hold',ramp_command] and active_beat>=128:
                    self.assertFalse(s.state['copilot']['held'],s.state['copilot']['command']['message'])
            if control in ('hold-go','skip','early-go') and s.state['phase']=='playing' and s.state['index']==0:
                from hyphy_engine.copilot_commands import context
                if not steered and decks[0]['beatPosition']>=80:
                    action={'hold-go':'hold','skip':'skip','early-go':'go'}[control]
                    s.copilot_command(action,action,context(s.snapshot()));steered.append(action)
                elif control=='hold-go' and steered==['hold'] and decks[0]['beatPosition']>=140:
                    self.assertFalse(any('play_sync' in command or command.startswith('mix_now') for command,_,_ in sent))
                    s.copilot_command('go','go',context(s.snapshot()));steered.append('go')
            if fixed_playlist and not steered and s.state['phase']=='playing' and s.state['index']==0:
                from hyphy_engine.copilot_commands import context

                steered.append('reject fixed skip')
                changed=s.set_reorder_preference(True)
                self.assertFalse(changed['setlist']['allowReorder'])
                self.assertNotIn('skip',changed['copilot']['supportedCommands'])
                expected=context(changed)
                with self.assertRaisesRegex(ValueError,'saved playlist order'):
                    s.copilot_command('skip','playlist-skip',expected)
                self.assertNotIn('playlist-skip',s.copilot_requests)
                # A stale pending command still cannot replace the prepared deck.
                s.state['copilot']['command']={
                    'action':'skip','id':'pending-playlist-skip','context':expected,'status':'pending',
                }
                replacement=Mock()
                self.assertIsNone(s.service_copilot(c,decks[0],2,replacement,128,{}))
                replacement.assert_not_called()
                self.assertEqual(s.state['copilot']['command']['status'],'failed')
            if revise and not revised[0] and s.state['phase']=='playing':
                revised[0]=True;ids=['0','1','3','2']
                s.revise_queue(ids,mix_transitions=[{'fromId':a,'toId':b,'technique':'short-handoff',
                    'blendBeats':blend,'reason':'Synthetic live steer.'} for a,b in zip(ids,ids[1:])])
                self.assertEqual([t['id'] for t in s.state['order']],['0','1','2','3'])
            if quick_insert and not insertions and s.state['phase']=='mixing' and s.state['activeHandoff']:
                staged=s.revise_queue(['0','1','2'])
                self.assertEqual(staged['queuedUpdate']['protectedIds'],['0','1'])
                insertions.append('2')
            if (quick_insert and insertions==['2'] and s.state['phase']=='playing'
                    and s.state['index']==2 and s.state['fadeBeats']==0):
                staged=s.revise_queue(['0','1','2','3'])
                self.assertEqual(staged['queuedUpdate']['protectedIds'],['0','1','2'])
                insertions.append('3')
            if background and not fixed_playlist and not revised[0] and s.state['phase']=='playing':
                revised[0]=True;ids=['0','1','2','3']
                if committed_cue:
                    return t
                if solo_drift:
                    s.revise_queue(ids[:2],source='planner')
                    return t
                if tail:
                    if tail!='missing':
                        s.revise_queue(ids[:3],source='planner')
                        s.state['queuedUpdate'].update(status='blocked',rollingTrackId='2',
                                                       error='Verified audio changed. Scan the recording again.')
                    s.update(rollingQueue={'status':'held'})
                    return t
                if changed_preload:
                    from hyphy_engine.vdj_discovery import timed_catalog_scope
                    s.revise_queue(ids, source='planner')
                    q=s.state['queuedUpdate']
                    q.update(rollingTrackId='3', timedScope=timed_catalog_scope(s.state,s.folder))
                    return t
                if rolling_rescue == 'missing-end':
                    s.revise_queue(ids[:3], source='planner')
                    s.state['queuedUpdate']['rollingTrackId'] = '2'
                    return t
                if shorter_exit or metadata_recheck or later_rearm or preload_fit:
                    from hyphy_engine.vdj_discovery import timed_catalog_scope
                    s.revise_queue(ids[:3],source='planner')
                    s.state['queuedUpdate']['rollingTrackId'] = '2'
                    if not (ordinary_metadata or preload_fit):
                        s.state['queuedUpdate']['timedScope'] = timed_catalog_scope(s.state,s.folder)
                    return t
                s.revise_queue(ids,mix_transitions=[{'fromId':a,'toId':b,'technique':'short-handoff',
                    'blendBeats':blend,'reason':'Synthetic new selections.'} for a,b in zip(ids,ids[1:])])
                self.assertEqual(s.state['queuedUpdate']['status'],'needs-analysis')
                if ready_priority or rolling_rescue=='revoked-scope':
                    from hyphy_engine.vdj_discovery import timed_catalog_scope
                    s.state['queuedUpdate']['timedScope']=timed_catalog_scope(s.state,s.folder)
            return t
        def prepare(c,track,deck,target,cue=None,checked=None,*,guarded_pitch=False,measured_rearm=False,keep_loaded=False):
            if later_rearm and track['id']=='2':
                self.assertEqual(measured_rearm, later_rearm != 'browser')
                if measured_rearm:
                    self.assertEqual(s._preparation_authority.first_successor_target, [2,1,'0',True])
                with patch('hyphy_engine.vdj_session.recording_digest', side_effect=lambda tid, **kwargs: identity(tid)):
                    s.load(c,track,deck,measured_rearm=measured_rearm)
                if not measured_rearm:
                    sleep(1.6)
            if solo_drift and track['id']=='1':
                initial_bpm = opening_bpm if solo_successor_drift else settled_opening_bpm
                self.assertAlmostEqual(target,initial_bpm,places=5)
                self.assertEqual((deck,guarded_pitch),(2,not solo_successor_drift and control!='solo-flat-transient'))
            if shorter_exit and track['id']=='2':
                self.assertTrue(measured_rearm)
                self.assertEqual(s._preparation_authority.first_successor_target,[2,1,'0',True])
                if short_exit_settle:
                    def confirm_atomic_load(_peer, row, target_deck, *, measured_rearm):
                        self.assertTrue(measured_rearm)
                        self.assertEqual(decks[target_deck-1]['id'],'0')
                        self.assertFalse(decks[target_deck-1]['playing'])
                        loads.append((row['id'],target_deck))
                        decks[target_deck-1]['id'] = row['id']

                    def operator_edit(_peer, seconds):
                        if rolling_rescue=='shorter-exit-pin-after-load':
                            s.update(setPins=['2'])
                        else:
                            decks[deck-1]['id'] = 'operator-cue'
                        sleep(seconds)

                    with (patch.object(s,'load',side_effect=confirm_atomic_load),
                          patch.object(s,'wait_observed',side_effect=operator_edit)):
                        return DJSession.analyze_deck(s,c,track,deck,measured_rearm=True)
            if flat_drift and target==120.4:self.assertTrue(guarded_pitch)
            if quick_insert and track['id']=='3' and checked is None:
                from hyphy_engine.vdj_session import TrackMetadataChanged
                raise TrackMetadataChanged({**track,'camelot':'1A'})
            rescue_load = rolling_rescue and not changed_preload and track['id']=='2' and s.state['index']==1
            if rescue_load:
                if ordinary_metadata or moved_cue:
                    self.assertEqual(keep_loaded, bool(metadata_updates) and not cue_cadence_changed)
                if committed_cue and not metadata_updates:
                    self.assertEqual([row['id'] for row in s.state['order']], ['0','1','2'])
                    self.assertIsNone(s.state['queuedUpdate'])
                else:
                    self.assertEqual([row['id'] for row in s.state['order']], ['0','1'])
                    self.assertEqual(s.state['queuedUpdate']['status'], 'ready')
                if cue_cadence_changed and len(stale_cue_read)==2:
                    self.assertEqual(s.state['queuedUpdate']['id'], stale_cue_read[0])
                    self.assertNotIn('metadataRecheckId', s.state['queuedUpdate'])
                    stale_cue_read.append('kept')
            if rolling_rescue=='revoked-scope' and rescue_load:
                from hyphy_engine.playback import Action
                revoked_draft.append(s.state['queuedUpdate']['id'])
                s.update(agentDirection='Switch to Tech House next')
                s.execute(c,Action('set_control',deck,('eq_low_freq',.71)))
            if rolling_rescue=='grid' and rescue_load and checked is not None:
                self.assertEqual((checked['id'], cue['entryBeat']), ('2', 72))
                decks[deck-1].update(beatPosition=cue['entryBeat'],gridFixtureOffset=8)
                return
            decks[deck-1].pop('gridFixtureOffset',None)
            if committed_cue and rescue_load and keep_loaded:
                self.assertEqual(decks[deck-1]['id'],track['id'])
                self.assertTrue(decks[1]['playing'])
                if committed_seek_during_settle:
                    paused = decks[deck-1]

                    def operator_seek(_peer, _seconds):
                        paused['beatPosition'] += 32
                        paused['position'] += 32*60/155
                        settling_seek.append((paused['beatPosition'],paused['position']))

                    def forbid_seek(_peer, action):
                        settling_seek.append(action.kind)
                        if action.kind != 'key_lock':
                            raise AssertionError('A manual cue was about to be overwritten.')

                    with (patch.object(s,'wait_observed',side_effect=operator_seek),
                          patch.object(s,'execute',side_effect=forbid_seek)):
                        return DJSession.analyze_deck(s,c,track,deck,keep_loaded=True)
            else:
                loads.append((track['id'],deck))
            s.wait_observed(c,10 if rescue_load and rolling_rescue=='exhausted' else 5)
            if cue:self.assertEqual(cue['trackId'],track['id'])
            else:self.assertTrue(quick_insert)
            decks[deck-1].update(id=track['id'],bpm=target,playing=False,beatPosition=cue['entryBeat'] if cue else 64)
            if solo_successor_drift:
                decks[deck-1]['loaded'] = True
            if ordinary_metadata:
                decks[deck-1].update(title=track['title'],artist=track.get('artist'))
            if overlap_failure:
                decks[deck-1]['error'] = False
            if metadata_recheck and rescue_load and len(metadata_updates)<(2 if metadata_fallback and rolling_rescue!='metadata-halftime' else 1):
                from hyphy_engine.vdj_session import CueGridOriginChanged, TrackMetadataChanged
                checked_bpm = 155.35 if committed_cue else 155 if measured_cue else 77.1 if rolling_rescue=='metadata-halftime' else 146 if metadata_updates else 150
                metadata_updates.append({**track,'bpm':checked_bpm,'engineChecked':True})
                if moved_cue:
                    from hyphy_engine.vdj_session import PausedCueMoved
                    read = s.read
                    paused = decks[deck-1]
                    paused['beatPosition'] = cue['entryBeat'] + .8
                    paused['position'] = cue['entrySeconds'] + .29
                    paused['gridFixtureOffset'] = paused['beatPosition'] - paused['position']*155/60

                    def misaligned(peer, field, native_deck=None, argument=None):
                        if field == 'beat_position':
                            return paused['beatPosition']
                        if field == 'position_ms':
                            if rolling_rescue == 'moved-cue-missing':
                                return None
                            if rolling_rescue == 'moved-cue-wrong-deck':
                                decks[deck-1]['id']='3'
                            return paused['position'] * 1000
                        return read(peer,field,native_deck,argument)

                    with (patch.object(s,'analyze_deck',return_value=metadata_updates[-1]),
                          patch.object(s,'execute'),patch.object(s,'read',side_effect=misaligned)):
                        if cue_cadence_changed:
                            stale_cue_read.append(s.state['queuedUpdate']['id'])
                        try:
                            return DJSession.prepare_deck(s,c,track,deck,target,cue={**cue,'seekCalibration':None})
                        except PausedCueMoved:
                            if rolling_rescue=='moved-cue-committed-pinned':
                                s.update(setPins=['2'])
                            elif rolling_rescue=='moved-cue-committed-operator-seek':
                                paused['beatPosition'] += 24
                            if seek_before_stamp and (len(metadata_updates)==2 if seek_before_restamp else True):
                                paused['beatPosition'] += 24
                                if rolling_rescue == 'moved-cue-beat-before-stamp':
                                    paused['gridFixtureOffset'] += 24
                                else:
                                    paused['position'] += 24*60/155
                                unstamped_seek.append((len(sent),paused['beatPosition'],paused['position']))
                            raise
                if rolling_rescue=='metadata-stop':
                    s.stop(expected={'sessionId':s.state['id'],'startedAt':s.state['startedAt']})
                elif rolling_rescue=='metadata-finite':
                    from hyphy_engine.dj_agent import DJAgent
                    agent = DJAgent(s,evaluator=Mock())
                    agent.playback_request={'status':'playing','sessionId':s.state['id'],'scope':'ongoing'}
                    request = 'Play those two and end the set'
                    agent.accept_session_scope({'sessionScope':{'mode':'finite','message':request},
                                                'trackIds':['0','1'],'search':None},
                                               agent.state['revision'],s.snapshot(),
                                               {'reason':'operator message','operatorRequest':{'text':request,'source':'voice'}})
                elif rolling_rescue=='metadata-wrong-deck':
                    decks[deck-1]['id'] = '3'
                if cue_recheck:
                    raise CueGridOriginChanged(metadata_updates[-1], 8)
                raise TrackMetadataChanged(metadata_updates[-1])
            if changed_preload and track['id']=='2':
                from hyphy_engine.vdj_session import TrackMetadataChanged
                self.assertIs(s.background_job,scan_jobs[0])
                self.assertEqual(s.state['queuedUpdate']['status'],'analyzing')
                self.assertTrue(decks[1]['playing'])
                raise TrackMetadataChanged({**track,'bpm':153.25,'camelot':'6B','engineChecked':True})
            if rolling_rescue=='grid' and rescue_load:
                from hyphy_engine.vdj_session import CueGridOriginChanged
                raise CueGridOriginChanged(track, 8)
            if rolling_rescue=='moved-cue-spare-after-preparation' and rescue_load and keep_loaded:
                physical_claims.append(len(sent))
            if rolling_rescue=='moved-cue-seek-after-preparation' and rescue_load and keep_loaded:
                seek_prepared_cue(deck)

        def seek_prepared_cue(deck):
            paused = decks[deck-1]
            paused['beatPosition'] += 24
            paused['position'] = (paused['beatPosition']-paused.get('gridFixtureOffset',0))*60/155
            physical_claims.append(len(sent))

        def send(c,script):
            sent.append((script,now[0],copy.deepcopy(decks)))
            if script=='crossfader 0%':cross[0]=0
            elif solo_successor_drift and script.startswith('fixture exact paused deck 2 pitch '):
                self.assertFalse(decks[1]['playing'])
                decks[1]['bpm'] = pool[1]['bpm'] * float(script.split()[-1].rstrip('%')) / 100
            elif short_exit_settle and script=='deck 1 master_tempo on':pass
            elif short_exit_settle and script=='deck 1 goto_first_beat':
                raise BridgeError('The fixture observed an unexpected Seek after the operator edit.')
            elif script=='restore rejected overlap':
                self.assertTrue(decks[0]['playing'])
                self.assertTrue(decks[1]['error'])
                self.assertFalse(decks[1]['playing'])
                cross[0] = 0; fade[0] = None
                ramps.clear()
                controls[1].update(eq_low_freq=.5,eq_mid_freq=.5,eq_high_freq=.5)
                sleep(.02)
            elif script=='deck 1 play':decks[0]['playing']=True
            elif script.startswith('mix_now'):
                # Reproduce the native failure: a global mix selected C/D.
                incoming=selected_spare or (2 if cross[0]<.5 else 1)
                decks[incoming-1]['playing']=True;fade[0]=(now[0],cross[0],float(incoming==2),decks[incoming-1]['bpm'],int(script.split()[1][:-2]))
            elif script.endswith(' masterdeck on'):
                master[0]=int(script.split()[1])
            elif script.endswith(' play_sync'):
                incoming=int(script.split()[1]);sync_sources.append((incoming,master[0]))
                if band_roster:
                    band_play_beats.append(decks[master[0]-1]['beatPosition'])
                decks[incoming-1].update(playing=True,bpm=decks[master[0]-1]['bpm'])
                if band_fade:
                    target, reference = decks[incoming-1], decks[master[0]-1]
                    delta = (reference['beatPosition']-target['beatPosition']+.5)%1-.5
                    target['beatPosition'] += delta
                if uncertain_play or fixed_later in ('uncertain-nearby','uncertain-later'):
                    from hyphy_engine.dj_bridge import BridgeDeadlineReached
                    raise BridgeDeadlineReached('Response lost after Play.')
            elif script.endswith(' pause'):
                if endpoint_retry=='foreign-after-roles' and script=='deck 1 pause' and decks[0]['id']=='3':
                    self.fail('Outgoing Pause targeted the replacement recording.')
                if control=='short-eq-endpoint-pause-ignored' and s.state['phase']=='mixing':
                    return
                for command in script.split(' & '):
                    decks[int(command.split()[1])-1]['playing']=False
                if control=='short-eq-endpoint-loaded-after-pause' and s.state['phase']=='mixing':
                    decks[0]['id']='3'
                if pause_ambiguous and s.state['phase']=='mixing':
                    from hyphy_engine.playback import PlaybackReadTimeout
                    raise PlaybackReadTimeout('Fixture uncertain outgoing Pause.')
            elif script.endswith(' unload'):
                n=int(script.split()[1]);self.assertFalse(decks[n-1]['playing']);decks[n-1].update(id='')
            elif "repeat_start_fade 'hyphy_engine_crossfade'" in script:
                clock_deck,a,b,beats=re.fullmatch(r"deck (\d) repeat_start_fade 'hyphy_engine_crossfade' ([\d.]+) ([\d.]+) (\d+)bt & crossfader",script).groups()
                fade[0]=(now[0],float(a),float(b),decks[int(clock_deck)-1]['bpm'],int(beats))
            elif 'repeat_start_fade' in script:
                clock_deck,name,a,b,beats,deck,key=re.fullmatch(r"(?:deck (\d) )?repeat_start_fade '([^']+)' ([\d.]+) ([\d.]+) (\d+)bt & deck (\d) ([\w ]+)",script).groups()
                self.assertEqual(clock_deck,deck)
                lag = 0
                if name=='hyphy_engine_out_high':
                    lag = {'short-eq-treble-lag':.18,'short-eq-treble-unsettled':2}.get(control,0)
                if name=='hyphy_engine_in_mid' and treble_retry and treble_retry.startswith('mid-') and s.state['index']==0:
                    self.assertEqual(beats,'1')
                    sleep(.425 if treble_retry=='mid-too-late' else .18)
                    mid_dispatches.append(now[0])
                ramps[name]=(now[0]+lag,int(deck),key,float(a),float(b),int(beats)*60/decks[int(deck)-1]['bpm'])
            elif 'repeat_stop ' in script:
                for command in script.split(' & '):
                    name=command.split("'")[1]
                    if name=='hyphy_engine_crossfade':fade[0]=None
                    else:ramps.pop(name,None)
            else:
                for command in script.split(' & '):
                    head,amount=command.rsplit(' ',1);_,deck,key=head.split(maxsplit=2)
                    controls[int(deck)][key]=float(amount.rstrip('%'))/100
        def query(c,script,kind=None):
            if playlist_resume=='missing-spares' and script=='get_decks':return 2
            if (playlist_resume=='spare-before-play' and script=='deck 3 play'
                    and s.mixer and s.mixer.baselines):
                return True
            if script=='automix' and lead_retry:
                return lead_retry=='automix' and len(lead_retry_reads)==2
            if script=='automix' and solo_drift:
                solo_proof_reads.append(now[0])
                self.assertLessEqual(len(solo_proof_reads),12,'Solo tempo checks starved the rolling queue')
                if control=='solo-flat-successor-cue' and len(solo_proof_reads)==2:
                    decks[1]['beatPosition'] += .06
                    decks[1]['position'] += .06*60/155
                return False
            if script=='get_decks':
                if (band_roster and band_roster!='replacement' and not band_roster_reads
                        and not decks[1]['playing'] and s.state['index']==0
                        and decks[0]['beatPosition']>=s.state['timing']['mixAtBeat']):
                    band_roster_reads.append(native_deadlines[-1] if native_deadlines else None)
                    if band_roster=='clock-jump':
                        decks[0]['beatPosition'] += 8
                    else:
                        sleep(.08 if band_roster=='slow' else .85)
                if rolling_rescue=='moved-cue-seek-during-adoption-read' and final_cue_frames and not physical_claims:
                    seek_prepared_cue(1)
                return 4 if physical_takeover or committed_cue and rolling_rescue!='moved-cue-committed-no-spare' else len(decks)
            if script=='automix' and moved_cue:
                return bool(physical_claims) and rolling_rescue=='moved-cue-automix-during-scan'
            if script=='automix':return False
            if script in ('deck 3 play','deck 4 play') and physical_takeover:
                return script=='deck 3 play' and bool(physical_claims) and 'spare' in rolling_rescue
            if script in ('deck 3 play','deck 4 play') and committed_cue:
                return False
            if (band_spare=='pause-readback' and script=='deck 1 play' and not band_spare_started
                    and s.state['index']==0 and s.handoff and s.handoff.band_fade
                    and s.handoff.band_fade['phase']=='finishing' and not decks[0]['playing']):
                decks[3]['playing'] = True
                band_spare_started.append(True)
            if (band_receipt and script=='deck 1 play' and not band_receipt_changes and s.state['index']==0
                    and s.handoff and s.handoff.band_fade and s.handoff.band_fade['phase']=='finishing'
                    and not decks[0]['playing']):
                band_receipt_changes.append(True)
                if band_receipt=='quiet':
                    decks[1]['level'] = 0
                elif band_receipt=='stream-error':
                    decks[1]['error'] = True
            if script=='crossfader':
                if (band_spare=='endpoint-route' and not band_spare_started and s.state['index']==0
                        and s.handoff and (stage := s.handoff.band_fade)
                        and stage['phase']=='finishing' and cross[0]>=.999):
                    decks[3]['playing'] = True
                    band_spare_started.append(True)
                if lead_late_mutation and len(lead_retry_reads)==2 and not lead_probe_routed:
                    lead_probe_routed.append(True)
                    if lead_retry=='identity':
                        decks[1]['id']='3'
                    elif lead_retry=='late-tempo':
                        for deck in decks[:2]:
                            deck['bpm']+=.30
                    else:
                        if lead_retry=='late-window':
                            sleep(.08)
                        for deck in decks[:2]:
                            deck['beatPosition']+=8 if lead_retry=='late-both-cues' else .29
                if (control=='short-eq-early-end' and s.handoff and s.handoff.short_fade
                        and s.handoff.short_fade['phase']=='finishing'):
                    cross[0]=1
                return cross[0]
            if script=='mixermode':return True
            if script=='pitch_lock':return flat_drift=='linked' and len(flat_observations)>1
            if script in ('fake_eq','fake_mixer'):
                if (script=='fake_mixer' and native_deadlines and native_deadlines[-1]<=now[0]+.056
                        and s.handoff and (stage := s.handoff.short_fade) and stage['phase']=='finishing'):
                    metered = bool(final_meter_cutoffs) and native_deadlines[-1]==final_meter_cutoffs[-1]
                    return ((final_meter_case=='mixer-bypassed' and metered)
                            or (final_meter_case=='mixer-bypassed-before-meter' and not metered))
                return False
            _,deck,key=script.split(maxsplit=2);deck=int(deck)
            if (key=='get_filepath' and final_meter_case=='foreign-recording' and native_deadlines
                    and final_meter_cutoffs and native_deadlines[-1]==final_meter_cutoffs[-1]):
                return 'foreign-fixture-recording'
            if key=='masterdeck':
                if endpoint_retry=='foreign-after-roles' and deck==2 and len(endpoint_meter_reads)==2:
                    decks[0]['id']='3'
                return master[0]==deck
            if key.startswith('cross_assign'):
                return deck not in changed_assignments and key==("cross_assign 'left'" if deck%2 else "cross_assign 'right'")
            if key.startswith('has_stems'):
                if short_eq_with_ready_stems:
                    return True
                return not (short_eq or arm_expiry or uncertain_play or
                            (control=='stems-drop' and s.state['index']==0 and deck==2
                             and decks[0]['beatPosition']>=mix_at-9))
            if key=='get_beatpos':
                if (final_meter_case=='frozen-beat' and native_deadlines and final_meter_cutoffs
                        and native_deadlines[-1]==final_meter_cutoffs[-1]):
                    return s.handoff.short_fade['finalStartBeat']+1
                if (band_roster=='replacement' and deck==1 and not band_roster_reads and s.state['index']==0
                        and s.handoff and s.handoff.prepared_transport and not s.handoff.dispatched):
                    band_roster_reads.append(True)
                    decks[1]['id'] = '2'
                if band_receipt=='frozen-clock' and band_receipt_changes and deck==2:
                    return s.state['telemetry']['decks'][1]['beatPosition']
                if fixed_later in ('verified','smart-shuffle') and deck==2 and s.state['index']==0:
                    incoming_cue_beat_at[0] = now[0]
                return decks[deck-1]['beatPosition']
            if band_fade and key=='get_time elapsed absolute':
                position = decks[deck-1]['beatPosition']*60_000/decks[deck-1]['bpm']
                if band_receipt=='elapsed-jump' and band_receipt_changes and deck==2:
                    return position+8000
                return position
            if solo_successor_drift and key=='get_time elapsed absolute':
                return decks[deck-1]['position']*1000
            if (later_timed_retry or fixed_later) and key=='loop':
                return deck==1 and (timed_retry=='later-loop' or (later_final_change=='loop' and bool(later_changed)))
            if (later_timed_retry or fixed_later) and key=='get_time elapsed absolute':
                # Differentiate the later guard's exact elapsed read from
                # the earlier telemetry position for the same paused deck.
                later_cue = (fixed_later in ('verified','smart-shuffle') and deck==2
                             and s.state['index']==0 and decks[0]['beatPosition']>=164)
                if later_cue:
                    fresh_cue_reads.append((incoming_cue_beat_at[0],now[0]))
                return decks[deck-1]['beatPosition']*500+later_position_shift.get(deck,0)+(60 if later_cue else 0)
            if (later_timed_retry or fixed_later) and key=='get_time total absolute':
                if timed_retry=='later-missing-duration':
                    from hyphy_engine.playback import PlaybackReadTimeout
                    raise PlaybackReadTimeout('Native recording duration unavailable.')
                if deck==1 and later_final_change=='duration' and later_changed:
                    return decks[0]['beatPosition']*500+3_000
                return 80_000 if timed_retry=='later-duration' else 400_000
            if key=='get_time elapsed absolute' and moved_cue:return decks[deck-1]['position']*1000
            if key=='get_beat_bar':
                if control=='short-eq-prefader-intro' and s.state['phase']=='mixing':
                    position = now[0]*2+.01  # This peer's synced deck phase advances with its shared clock.
                    sleep(.01)
                    return (position%1)/4
                return decks[deck-1]['phase']/4
            if key=='get_vu_meter':
                if final_meter_case and s.handoff and (stage := s.handoff.short_fade) and stage['phase']=='finishing':
                    travel = (cross[0]-stage['hold'])/(stage['end']-stage['hold'])
                    if 0<travel<.67 and native_deadlines and native_deadlines[-1]<=now[0]+.056:
                        cutoff = native_deadlines[-1]
                        final_meter_cutoffs.append(cutoff)
                        if final_meter_case=='meter-timeout':
                            from hyphy_engine.dj_bridge import BridgeDeadlineReached
                            sleep(cutoff-now[0])
                            raise BridgeDeadlineReached('Optional routed meter missed its slot.')
                        return .024 if deck==s.mixer.outgoing else .08
                if band_receipt=='late-sample' and band_receipt_changes and deck==2:
                    sleep(.26)
                if endpoint_retry and deck==2 and endpoint_attempts and s.state['index']==0:
                    endpoint_meter_reads.append(now[0])
                    if len(endpoint_meter_reads)==1 or endpoint_retry=='persistent':
                        return .003955803345888853
                    if endpoint_retry=='late':
                        sleep(.8)
                    elif endpoint_retry=='missing':
                        from hyphy_engine.playback import PlaybackReadTimeout
                        raise PlaybackReadTimeout('The recheck returned no meter response.')
                    elif endpoint_retry=='fader':
                        cross[0]=.6
                    elif endpoint_retry=='master':
                        master[0]=2
                    elif endpoint_retry=='spare':
                        decks[2]['playing']=True
                    elif endpoint_retry=='incoming-eq':
                        controls[2]['eq_mid_freq']=.2
                    elif endpoint_retry=='control':
                        s.state['copilot']['command']={'id':'operator','action':'hold','status':'pending'}
                    elif endpoint_retry=='stop':
                        stopper = threading.Thread(target=s.stop,daemon=True)
                        stopper.start()
                        stopper.join(.5)
                        self.assertFalse(stopper.is_alive(),'Read-only endpoint proof blocked Stop.')
                    return .043
                if control=='short-eq-endpoint-late-quiet' and deck==2 and endpoint_attempts:
                    sleep(.3)
                    return .008
                if (deck==2 and treble_retry_waits and not treble_probes and 'out_high' not in s.mixer.done):
                    treble_probes.append(now[0])
                    if treble_retry=='late':
                        sleep(.65)
                    elif treble_retry=='late-owner':
                        s.state['copilot']['command']={'id':'operator-control','action':'hold','status':'pending'}
                    elif treble_retry=='late-identity':
                        decks[1]['id']='3'
                    elif treble_retry=='late-pause':
                        decks[1]['playing']=False
                    elif treble_retry=='late-other-playing':
                        decks[1]['level']=.04
                        decks[2]['playing']=True
                    elif treble_retry=='late-master':
                        decks[1]['level']=.04
                        master[0]=2
                    elif treble_retry=='stop':
                        stopper = threading.Thread(target=s.stop,daemon=True)
                        stopper.start()
                        stopper.join(.5)
                        self.assertFalse(stopper.is_alive(),'Read-only proof blocked the user Stop.')
                    elif treble_retry in ('transient','mid-delayed','mid-edited','mid-too-late'):
                        decks[1]['level']=.04
                return decks[deck-1]['level']
            if key=='get_level_peak':return source_levels.get(deck,decks[deck-1]['level'])
            if key=='get_level':
                pre_fader_reads.append((deck,decks[deck-1]['level']))
                if (lead_retry and s.state['index']==0 and deck==2 and {'out_low','out_lead','in_low'} <= s.mixer.done
                        and 'in_lead' not in s.mixer.done):
                    first = not lead_retry_reads
                    lead_retry_reads.append((now[0],native_deadlines[-1]))
                    if first:
                        if lead_retry=='insufficient':
                            sleep(.39)
                        return 0 if lead_retry=='zero' else .007113608531653881
                    if lead_retry=='missing':
                        from hyphy_engine.playback import PlaybackReadTimeout
                        raise PlaybackReadTimeout('Fixture lost the lead meter reply.')
                    if lead_retry=='late':
                        sleep(.6)
                    elif lead_retry=='owner':
                        s.state['copilot']['command']={'id':'operator-control','action':'hold','status':'pending'}
                    elif lead_retry=='master':
                        master[0]=2
                    elif lead_retry=='spare':
                        decks[2]['playing']=True
                    elif lead_retry=='fader':
                        cross[0]=.2
                    elif lead_retry=='cue':
                        decks[1]['beatPosition']+=1
                    elif lead_retry=='phase':
                        decks[1]['phase']=.4
                    elif lead_retry=='eq':
                        controls[2]['eq_mid_freq']=.2
                    elif lead_retry=='stop':
                        stopper = threading.Thread(target=s.stop,daemon=True)
                        stopper.start()
                        stopper.join(.5)
                        self.assertFalse(stopper.is_alive(),'Read-only proof blocked the user Stop.')
                    if lead_retry!='persistent':
                        decks[1]['level']=.04
                    return .007113608531653881 if lead_retry=='persistent' else .023
                if (bass_retry and s.state['index']==0 and deck==2
                        and {'out_low','out_lead'} <= s.mixer.done and 'in_low' not in s.mixer.done):
                    bass_retry_reads.append(now[0])
                    if not first_bass_cutoffs:
                        first_bass_cutoffs.append(native_deadlines[-1])
                    if bass_retry=='insufficient':
                        last = s.state['executionPlan']['selections'][1]['entryBeat'] + 5
                        sleep((last-decks[1]['beatPosition'])*60/decks[1]['bpm']-.12)
                    elif bass_retry=='late' and len(bass_retry_reads)==2:
                        sleep(.9)
                    elif bass_retry=='phase':
                        decks[1]['phase']=.4
                    elif bass_retry=='silent':
                        return 0
                    return .007 if len(bass_retry_reads)==1 or bass_retry=='persistent' else .022
                if control=='short-eq-prefader-meter-drift':
                    decks[deck-1]['phase']=.4
                if control=='short-eq-prefader-unavailable':
                    from hyphy_engine.playback import PlaybackReadTimeout
                    raise PlaybackReadTimeout('Fixture lost the pre-fader read.')
                return 0 if control=='short-eq-prefader-silent' else .2
            if (control=='short-eq-treble-expired' and key=='eq_high_freq'
                    and s.handoff and s.handoff.short_fade and s.handoff.short_fade['phase']=='finishing'
                    and deck==s.mixer.outgoing and .05<cross[0]<.95):
                sleep(.070)
            if (short_eq and control.startswith('short-eq-endpoint-') and s.state['index']==0 and
                    s.state['phase']=='mixing' and cross[0]>=.999 and key=='get_filepath' and deck==1):
                from hyphy_engine.playback import PlaybackReadTimeout
                endpoint_attempts.append(now[0])
                if (control=='short-eq-endpoint-timeout-persistent' or
                        control in ('short-eq-endpoint-timeout-once','short-eq-endpoint-changed-after-retry',
                                    'short-eq-endpoint-recheck-shared-budget')
                        and len(endpoint_attempts)==1):
                    sleep(.14)
                    raise PlaybackReadTimeout('Fixture lost a native endpoint identity response.')
                if control=='short-eq-endpoint-delayed':
                    sleep(.3)
                elif control in ('short-eq-endpoint-seek','short-eq-endpoint-changed-after-retry'):
                    decks[1]['beatPosition']+=1
                elif control in ('short-eq-endpoint-silent','short-eq-endpoint-quiet'):
                    decks[1]['level']=0 if control.endswith('silent') else .008
                elif control=='short-eq-endpoint-phase':
                    decks[1]['phase']=.4
                elif control=='short-eq-endpoint-tempo':
                    decks[1]['bpm']=120.5
                elif control=='short-eq-endpoint-pair-tempo':
                    decks[0]['bpm'],decks[1]['bpm']=119.9,120.1
                elif control=='short-eq-endpoint-outgoing-changed' and len(endpoint_attempts)==2:
                    decks[0]['id']='3'
                elif control=='short-eq-endpoint-identity-expired' and len(endpoint_attempts)==2:
                    sleep(.75)
                elif control=='short-eq-endpoint-pause-receipt-expired' and len(endpoint_attempts)==3:
                    sleep(.35)
                elif endpoint_retry=='final-read-expired' and len(endpoint_meter_reads)==2 and len(endpoint_attempts)==4:
                    sleep(.3)
                    raise PlaybackReadTimeout('The final read-only endpoint guard did not respond.')
                elif len(endpoint_attempts)==5 and endpoint_retry=='final-identity-expired':
                    sleep(.3)
                elif len(endpoint_attempts)==5 and endpoint_retry=='final-identity-control':
                    s.state['copilot']['command']={'id':'operator','action':'hold','status':'pending'}
            if key=='get_bpm':return decks[deck-1]['bpm']
            if key=='loaded':return decks[deck-1]['loaded']
            if key=='deck_has_error':return decks[deck-1].get('error',False)
            if key=='get_bpm absolute':
                if solo_drift and deck==1:
                    if fluid_opening:return decks[0]['bpm']
                    return 154.800 if control=='solo-flat-borderline' else settled_opening_bpm
                return 111.3 if flat_drift=='pitch-limit' and flat_observations else pool[int(decks[deck-1]['id'])]['bpm']
            if key=='get_filepath':return decks[deck-1]['id']
            if key=='pitch_range':return .08
            if key=='pitch' and solo_drift and deck==1:return .502 if control=='solo-flat-successor-pitch' else .5
            if key=='is_fluid' and solo_successor_drift:return deck==1 and not control.endswith('-static')
            if key=='loop' and solo_drift:return False
            if key=='pitch':return .5+(decks[deck-1]['bpm']/pool[int(decks[deck-1]['id'])]['bpm']-1)/.16
            if (bass_retry in ('low-timeout','low-late') and bass_retry_waits and not bass_read_cutoffs
                    and deck==1 and key=='eq_low_freq' and 'in_low' not in s.mixer.done):
                self.assertTrue(native_deadlines,'Outgoing bass prerequisite read needs the original native deadline')
                cutoff = native_deadlines[-1]
                bass_read_cutoffs.append(cutoff)
                sleep(cutoff-now[0]+(.01 if bass_retry=='low-late' else 0))
                if bass_retry=='low-timeout':
                    from hyphy_engine.dj_bridge import BridgeDeadlineReached
                    raise BridgeDeadlineReached('Outgoing bass read reached its native deadline.')
            if (control=='short-eq-dependency-gap' and s.state['phase']=='mixing' and deck==1 and key=='eq_low_freq'
                    and 'out_low' in s.mixer.done and 'in_low' not in s.mixer.done and decks[1]['beatPosition']>=67):
                sleep(4.9)
            if key=='get_deck' and fixed_playlist:return deck
            return decks[deck-1]['playing'] if key=='play' else controls[deck][key]
        class MeasuredJob:
            def __init__(self,session,revision,tracks,cache):
                self.revision=revision;self.tracks=tracks;self.cache={};self.done=False;self.error=None
                self.result=copy.deepcopy(full_report['tracks'][3 if changed_preload else 2:])
                if fixed_playlist:
                    selected_ids={track['id'] for track in tracks}
                    self.result=[row for row in self.result if row['id'] in selected_ids]
                if solo_drift:
                    ids = {track['id'] for track in tracks}
                    ids &= {'1','2'} if successor_tail else {'1'}
                    self.result = [row for row in copy.deepcopy(full_report['tracks']) if row['id'] in ids]
                scan_jobs.append(self)
                if metadata_recheck or shorter_exit or later_rearm or preload_fit:
                    wanted = {track['id'] for track in tracks}
                    self.result = [row for row in self.result if row['id'] in wanted]
                    if metadata_updates and not measured_cue and '2' in wanted:
                        self.result[0].update(bpm=150)
                    if committed_cue and wanted == {'2'}:
                        self.result[0].update(bpm=155.35)
                    if moved_cue and (session.state['queuedUpdate'] or {}).get('metadataRecheckId')=='2':
                        from hyphy_engine.preparation_pool import fresh_queue_recording_ids
                        self.assert_fresh = fresh_queue_recording_ids(session.state['queuedUpdate']) == {'2'}
                if rolling_rescue == 'missing-end':
                    self.track_id = tracks[0]['id']
                    self.result = [row for row in self.result if row['id'] == self.track_id]
            def invalidate_cached_recording(self, track_id):
                self.cache.pop(track_id,None)
            def step(self,c,slack):
                if fixed_playlist:
                    self.done=slack>=16
                    return
                if solo_drift:
                    self.done = slack >= 16
                    return
                current = s.state.get('queuedUpdate') or {}
                if takeover_during_scan and current.get('metadataRecheckId')=='2' and not physical_claims:
                    physical_claims.append(len(sent))
                if ((changed_during_rescan or missing_during_rescan) and not rescan_interruptions
                        and current.get('metadataRecheckId')=='2' and self.revision==current['id']):
                    self.assert_was_remeasuring = current['status']=='analyzing'
                    self.commands_at_interruption = len(sent)
                    rescan_interruptions.append(self.revision)
                    if changed_during_rescan:
                        if seek_during_rescan:
                            decks[0]['beatPosition'] += 12
                        else:
                            decks[0].update(id='operator-cue',title='Operator cue')
                        telemetry(c, clock_only=True)
                        return
                    saved = s.state['telemetry']
                    s.update(telemetry={**saved,'sampledAt':saved['sampledAt']-5})
                    if s.retire_stale_queue_revision() is not None or s.state.get('queuedUpdate') is None:
                        raise AssertionError('A missing read retired the active remeasurement.')
                    if s.queue_revision_authorized(current):
                        raise AssertionError('A missing read authorized remeasurement.')
                    s.update(telemetry=saved)
                    return
                ready_beat = 183 if shorter_exit or preload_fit else 121 if ready_priority else mix_at+(0 if rolling_rescue else 4)
                self.done=(s.state['index']==1 and slack>=16
                           and (not late_background or decks[1]['beatPosition']>ready_beat))
                if self.done and rolling_rescue == 'missing-end' and self.track_id == '2':
                    self.error = 'A native end-of-sound marker is required before scanning this recording.'
                    self.end_marker_miss = self.track_id
                    failed_scan_beat.append(decks[1]['beatPosition'])
            def close(self,c):pass
            def snapshot(self):return {'status':'analyzing','message':'Synthetic preparation','completed':0,'total':2}
        if band_spare=='release-route':
            prove_route = s.prove_band_fade_route

            def change_spare_during_release(*args, **kwargs):
                nonlocal in_band_release_proof
                in_band_release_proof = not kwargs.get('endpoint', False)
                try:
                    return prove_route(*args, **kwargs)
                finally:
                    in_band_release_proof = False

            self.enterContext(patch.object(s,'prove_band_fade_route',side_effect=change_spare_during_release))
        from hyphy_engine.background_analysis import BackgroundAnalysis
        def launch(fn,phase):
            s.update(active=True)
            if treble_retry=='stop' or endpoint_retry=='stop' or lead_retry=='stop':
                # Real Start returns before the worker enters the probe, which
                # leaves the state lock available to concurrent Stop.
                deferred_worker.append(fn)
                return
            if (second_arm_change or arm_expiry or uncertain_play or tail or later_timed_retry or fixed_later
                    or rolling_rescue not in (None,'exhausted','revoked-scope')):
                s.control_lock.acquire()
                with patch.object(s,'connect',return_value=nullcontext(Peer())):
                    s._work(fn)
                if tail or metadata_revoked:
                    # The synchronous fixture runs inside Start's admission.
                    # Capture the worker receipt before that admission clears prior Stop data.
                    tail_terminal.append(s.snapshot())
                return
            fn(Peer())
        if tail or rolling_rescue and rolling_rescue != 'missing-end':
            roller = self.enterContext(patch('hyphy_engine.rolling_queue.RollingQueue'))
        if preload_fit:
            def check_alternate_fit(session, slack, **_options):
                pending = session.state.get('queuedUpdate') or {}
                if pending.get('measuredFitBasis')!='preload-exit' or fit_refusals:
                    return
                from hyphy_engine.queue_eligibility import automatic_measured_fit_miss

                self.assertEqual(automatic_measured_fit_miss(session.state),'2')
                self.assertEqual(loads,[('0',1),('1',2)])
                self.assertTrue(decks[1]['playing'])
                self.assertFalse(decks[0]['playing'])
                self.assertIsNone(session.availability.blocked('2'))
                self.assertGreater(slack,16)
                fit_refusals.append(pending['id'])
                session.revise_queue(['0','1','3'],source='planner')
                session.state['queuedUpdate']['rollingTrackId'] = '3'
            roller.return_value.tick.side_effect = check_alternate_fit
        if tail=='missing':
            def observe_tail_retry_budget(session, slack, *, lookahead_seconds, tail_runway=0):
                current = decks[1]
                if (not earlier_tail_runway and session.state['index']==1 and current['playing']
                        and current['beatPosition']<session.state['targetBeat'] and tail_runway>0):
                    from hyphy_engine.copilot_commands import continuation_runway
                    verified = continuation_runway(session.state['analysis'],current)
                    earlier_tail_runway.append(tail_runway)
                    self.assertGreater(tail_runway,26)
                    self.assertLessEqual(tail_runway,verified)

            roller.return_value.tick.side_effect = observe_tail_retry_budget
        if metadata_fallback:
            def recover_alternate(session, slack, *, lookahead_seconds, tail_runway=0):
                pending = session.state.get('queuedUpdate') or {}
                if pending.get('metadataMissId') != '2' or metadata_declines:
                    return
                from hyphy_engine.queue_eligibility import automatic_scan_miss
                from hyphy_engine.vdj_discovery import timed_catalog_scope
                self.assertEqual(automatic_scan_miss(session.state),'2')
                self.assertTrue(decks[1]['playing'])
                self.assertFalse(decks[0]['playing'])
                self.assertIsNone(session.availability.blocked('2'))
                self.assertGreater(slack,16)
                metadata_declines.append(pending['error'])
                session.revise_queue(['0','1','3'], source='planner')
                session.state['queuedUpdate']['rollingTrackId'] = '3'
                if not ordinary_metadata:
                    session.state['queuedUpdate']['timedScope'] = timed_catalog_scope(session.state,session.folder)
            roller.return_value.tick.side_effect = recover_alternate
        if ready_priority:
            def track_lookup_budget(session, slack, *, lookahead_seconds):
                pending = session.state.get('queuedUpdate') or {}
                if session.state['index']==1 and pending.get('status')=='analyzing':
                    tail_lookup_budgets.append((decks[1]['beatPosition'],lookahead_seconds))

            roller.return_value.tick.side_effect = track_lookup_budget

            def catalog_slice(client, slack, *, lookahead_seconds):
                if (s.state['index']==1 and ('2',1) not in loads
                        and (s.state.get('queuedUpdate') or {}).get('status') == 'ready'):
                    before_preload.append(('catalog',slack))
                    sleep(1.6)  # A bounded search step that can wait for the next slice.
            self.enterContext(patch.object(s,'service_catalog',side_effect=catalog_slice))
        if rolling_rescue=='grid':
            def replay_on_adjusted_grid(client, deck, track, source, offset):
                self.assertEqual((deck, track['id'], offset), (1, '2', 8))
                self.assertFalse(decks[deck-1]['playing'])
                return [{**cue, **{key: cue[key]+offset for key in ('anchorBeat','entryBeat','exitBeat','endBeat')}}
                        for cue in source['cueCandidates']]
            self.enterContext(patch.object(s, 'recheck_cue_grid', side_effect=replay_on_adjusted_grid))
        if cue_recheck:
            def failed_grid_replay(client, deck, track, source, offset):
                self.assertEqual((deck, track['id'], offset), (1, '2', 8))
                self.assertFalse(decks[deck-1]['playing'])
                if rolling_rescue=='cue-wrong-deck':
                    decks[deck-1]['id'] = '3'
                if rolling_rescue=='cue-cadence':
                    stale_cue_read.append(s.state['queuedUpdate']['id'])
                return []
            self.enterContext(patch.object(s, 'recheck_cue_grid', side_effect=failed_grid_replay))
        late_ramp_read=[]
        if ramp_reserved:
            def solo_clock(client,ramp):
                if not late_ramp_read:
                    late_ramp_read.append(decks[ramp.deck-1]['beatPosition'])
                    sleep(1.4)
                return decks[ramp.deck-1]['beatPosition']
            self.enterContext(patch.object(s,'timed_ramp_solo_beat',side_effect=solo_clock))
        mixer_validations = []
        timed_options = {'entry_cadence':[30,60]}
        if loop_fallback:
            from hyphy_engine.incoming_loop import ShortIntro, schedule_loop
            from hyphy_engine.vdj_mixing import NativeHandoff

            # The backend supports loops and source metering. The measured
            # intro cannot land with a complete bar in this eight-beat fade.
            timed_options['loop_strategy'] = 'incoming'
            self.enterContext(patch.object(s, 'incoming_loop_intro', return_value=ShortIntro(64, 1000, 500, 8)))
            if timed_retry=='legacy-window':
                from hyphy_engine import vdj_session
                legacy_reads = []
                observe = s.observe_timed_mixer_exit

                def delay_nonplain_read(client, active, incoming, current, expected, goal, *proof):
                    if goal==124 and not proof and not legacy_reads:
                        legacy_reads.append(goal)
                        sleep(4.1)
                    return observe(client,active,incoming,current,expected,goal,*proof)

                self.enterContext(patch.object(s, 'observe_timed_mixer_exit', side_effect=delay_nonplain_read))
                self.enterContext(patch.object(s, '_measured_loop_bass', return_value={'fixture':'loop-eligible'}))
                self.enterContext(patch.object(vdj_session, 'schedule_loop',
                    side_effect=lambda intro,goal,fade: schedule_loop(intro,goal,fade)
                    if s.state['index']==0 and goal==124 else None))
            original_prepare = NativeHandoff.prepare_transport
            prepare_started = []

            def prepare_with_serial_delay(handoff, client, outgoing, incoming, beats, *args, **kwargs):
                started = decks[outgoing-1]['beatPosition']
                result = original_prepare(handoff, client, outgoing, incoming, beats, *args, **kwargs)
                if not prepare_started and control=='slow-mixer':
                    sleep(.95)
                prepare_started.append(started)
                return result

            self.enterContext(patch.object(NativeHandoff, 'prepare_transport', prepare_with_serial_delay))
        if slow_mixer:
            from hyphy_engine.vdj_mixing import NativeHandoff, TransitionMixer
            validate_armed = TransitionMixer.validate_armed
            read_field = NativeHandoff.read_field

            def delayed_validation(mixer, client, *, check_stems=True):
                mixer_validations.append(decks[mixer.outgoing-1]['beatPosition'])
                sleep(.01 if slow_transport else .76)
                if control=='slow-mixer-takeover' and len(mixer_validations)==2:
                    controls[mixer.incoming]['eq_high_freq']=.75
                return validate_armed(mixer,client,check_stems=check_stems)

            self.enterContext(patch.object(TransitionMixer,'validate_armed',delayed_validation))
            if timed_retry=='bass-rescope':
                bass_windows = []
                arm_bass = s._arm_measured_bass
                def log_bass_window(client, *, recipe, index, window, **options):
                    gate = arm_bass(client,recipe=recipe,index=index,window=window,**options)
                    if index==0:
                        bass_windows.append((window['mixAtBeat'],bool(gate),'bassSwap' in recipe))
                    return gate
                self.enterContext(patch.object(s,'_arm_measured_bass',side_effect=log_bass_window))
            def change_later_scope(change):
                later_changed.append(len(sent))
                if change=='roll-ended':
                    s.update(rollingQueue=None)
                elif change=='reorder-off':
                    s.set_reorder_preference(False)
                elif change=='cleanup-pending':
                    s.update(cleanupPending={'unknown':True})
                elif change=='resume-blocked':
                    s.remember_cleanup_failure('handoff',None)

            if timed_retry in ('after-reserve','later-after-reserve') or later_wait_change:
                event = s.event
                def change_control_after_reserve(message, kind, **fields):
                    receipt = event(message,kind,**fields)
                    if later_wait_change and fields.get('stage')=='rolling-later-verified-exit':
                        change_later_scope(later_wait_change)
                    elif fields.get('nextBeat'):
                        s.state['copilot']['command']={'id':'new-operator-turn','action':'go','status':'confirmed'}
                    return receipt
                self.enterContext(patch.object(s,'event',side_effect=change_control_after_reserve))
            if later_final_change:
                observe = s.observe_timed_mixer_exit

                def change_after_final_read(client,active,incoming,current,expected,goal,prepared=None,*proof):
                    readback = observe(client,active,incoming,current,expected,goal,prepared,*proof)
                    if goal==164 and prepared is not None and prepared is s.handoff and readback is not None and not later_changed:
                        change_later_scope(later_final_change)
                    return readback

                self.enterContext(patch.object(s,'observe_timed_mixer_exit',side_effect=change_after_final_read))
                if later_final_change.endswith('-after-runway'):
                    physical_runway = s.later_exit_physical_runway

                    def change_after_runway(*args):
                        runway = physical_runway(*args)
                        if later_changed and not after_later_runway:
                            after_later_runway.append(len(sent))
                            if later_final_change=='fader-after-runway':
                                cross[0]=.25
                            elif later_final_change=='master-after-runway':
                                master[0]=2
                            elif later_final_change=='outgoing-jump-after-runway':
                                decks[0]['beatPosition'] += 8
                            elif later_final_change=='outgoing-elapsed-after-runway':
                                later_position_shift[1] = 4000
                            elif later_final_change=='incoming-beat-after-runway':
                                decks[1]['beatPosition'] += 8
                                later_position_shift[2] = -4000  # Isolate a grid change from an elapsed seek.
                            elif later_final_change=='incoming-elapsed-after-runway':
                                later_position_shift[2] = 4000
                            elif later_final_change=='normal-advance-after-runway':
                                earlier_dispatch_beat.append(decks[0]['beatPosition'])
                                sleep(.06)
                            else:
                                s.update(cleanupPending={'unknown':True})
                        return runway

                    self.enterContext(patch.object(s,'later_exit_physical_runway',side_effect=change_after_runway))
            if fixed_later=='changed-cue':
                record_event = s.event

                def edit_fixed_cue(message, kind, **fields):
                    record_event(message,kind,**fields)
                    if fields.get('stage') == 'rolling-later-verified-exit':
                        decks[1]['beatPosition'] += 2

                self.enterContext(patch.object(s,'event',side_effect=edit_fixed_cue))
            if second_arm_change not in (None, 'none'):
                observe = s.observe_expired_mixer_arm
                read = s.read

                def edit_during_fader_read(client, field, deck=None, argument=None):
                    if field == 'crossfader':
                        controls[2]['eq_low_freq'] = .71
                    return read(client,field,deck,argument)

                def observe_terminal_arm(client, expired):
                    if second_arm_change == 'fader-read':
                        with patch.object(s,'read',side_effect=edit_during_fader_read):
                            return observe(client,expired)
                    if second_arm_change == 'stop':
                        receipt = observe(client,expired)
                        self.assertIsNotNone(receipt)
                        decks[1]['id'] = '3'
                        controls[2]['eq_low_freq'] = .71
                        s.stop()
                        return receipt

                    read_controls = s.mixer.read

                    def edit_during_eq_read(peer, deck):
                        if second_arm_change == 'recording-during-eq':
                            decks[1]['id'] = '3'
                        elif second_arm_change == 'fader-during-eq':
                            cross[0] = .25
                        elif second_arm_change == 'play-during-eq':
                            decks[1]['playing'] = True
                        elif second_arm_change == 'slow-eq':
                            sleep(2.1)
                        return read_controls(peer,deck)

                    with patch.object(s.mixer,'read',side_effect=edit_during_eq_read):
                        return observe(client,expired)

                self.enterContext(patch.object(s,'observe_expired_mixer_arm',side_effect=observe_terminal_arm))
            if close_action:
                observe = s.observe_expired_mixer_arm

                def observe_before_close(client, expired):
                    result = observe(client,expired)
                    probes.append(result)
                    return result

                def after_probe(_client):
                    self.assertEqual(len(probes),1)
                    self.assertIsNotNone(probes[0])
                    if close_action in ('takeover','stop'):
                        s.stop(pause=close_action=='stop')
                    elif close_action=='scope':
                        s.update(agentDirection='Switch to disco')
                    else:
                        sleep(2.1)

                spare = Mock(cache={}, snapshot=Mock(return_value={'status':'ready'}), close=Mock(side_effect=after_probe))
                self.enterContext(patch.object(s,'observe_expired_mixer_arm',side_effect=observe_before_close))
            if slow_transport:
                def delayed_transport_read(handoff, client, field, deck=None, argument=None):
                    if not handoff.dispatched:
                        if not timed_retry or not missed:
                            sleep(.105)
                        if control=='slow-mixer-expired-arm-preparation' and field=='master_deck' and not missed:
                            from hyphy_engine.dj_bridge import BridgeDeadlineReached
                            missed.append(len(sent))
                            raise BridgeDeadlineReached('Sync reference read missed the deadline.')
                        if timed_retry=='preparation' and field=='master_deck' and not missed:
                            from hyphy_engine.dj_bridge import BridgeDeadlineReached
                            sleep(5)
                            missed.append(len(sent))
                            raise BridgeDeadlineReached('Sync reference read missed the deadline.')
                        if handoff.prepared_transport is not None and field=='crossfader':
                            if control=='slow-mixer-expired' or arm_expiry:
                                sleep(9 if arm_expiry else 5)
                                missed.append(len(sent))
                                if close_action:
                                    s.background_job=spare
                            if (timed_retry and timed_retry!='preparation' and s.state['index']==0
                                    and len(missed)<miss_limit):
                                sleep(12 if later_timed_retry else 9 if timed_retry=='too-late' else 5)
                                missed.append(len(sent))
                                if fixed_later=='lost-owner' and len(missed)==2:
                                    s.active_playlist_id = None
                                if timed_retry=='owner':
                                    s.state['copilot']['command']={'id':'new-operator-turn','action':'go','status':'confirmed'}
                                elif timed_retry=='cadence':
                                    s.state['entryCadenceRevision']='new-cadence'
                                elif timed_retry=='cue':
                                    decks[1]['beatPosition']=65
                                elif timed_retry=='later-new-owner':
                                    s.state['copilot']['command']={'id':'new-operator-turn','action':'hold','status':'confirmed'}
                            if control=='slow-mixer-fader':
                                cross[0]=.2
                        if s.state['phase']=='playing' and field=='master_deck' and control=='slow-mixer-cue':
                            decks[1]['beatPosition']=65
                        if handoff.prepared_transport is not None and field=='master_deck' and control=='slow-mixer-spare':
                            decks[2]['playing']=True
                        if handoff.prepared_transport is not None and field=='crossfader_side' and control=='slow-mixer-side':
                            changed_assignments.add(deck)
                    reading = read_field(handoff,client,field,deck,argument)
                    if missed and field=='beat_position':
                        if control=='slow-mixer-expired-arm-changed':
                            controls[2]['eq_high_freq']=.71
                        elif control=='slow-mixer-expired-arm-recording':
                            decks[1]['id']='3'
                    return reading

                self.enterContext(patch.object(NativeHandoff,'read_field',delayed_transport_read))
        if control in ('short-eq-controls','short-eq-side','short-eq-stop','short-eq-seek','short-eq-tempo',
                       'short-eq-phase','short-eq-signal-loss','short-eq-source-loss'):
            from hyphy_engine.vdj_mixing import TransitionMixer
            verify = TransitionMixer.verify_short_fade_controls
            def final_read(mixer,client):
                if control=='short-eq-controls':
                    controls[mixer.incoming]['eq_mid_freq']=.75
                elif control=='short-eq-side':
                    changed_assignments.add(mixer.incoming)
                elif control=='short-eq-stop':
                    s.stop()
                elif control=='short-eq-source-loss':
                    source_levels[mixer.incoming]=0
                else:
                    deck=decks[mixer.incoming-1]
                    key,delta = {'short-eq-seek':('beatPosition',1),'short-eq-tempo':('bpm',.6),
                                 'short-eq-phase':('phase',.4),'short-eq-signal-loss':('level',-.2)}[control]
                    deck[key]+=delta
                return verify(mixer,client)
            self.enterContext(patch.object(TransitionMixer,'verify_short_fade_controls',final_read))
        if control=='short-eq-source-loss':
            self.enterContext(patch('hyphy_engine.vdj_session.swap_for_cues',return_value=None))
        if bass_retry or lead_retry:
            record_failure = self.enterContext(patch.object(s.availability,'record',wraps=s.availability.record))
        wire = (nullcontext() if rolling_rescue=='revoked-scope' or short_exit_settle or ramp_reserved or flat_drift=='late-cleanup'
                else patch.object(s,'send',side_effect=send))
        with patch('hyphy_engine.vdj_session.BackgroundAnalysis',MeasuredJob if background else BackgroundAnalysis),patch('hyphy_engine.cue_planner.verify_receipts'),patch.object(s,'_launch',side_effect=launch),patch.object(s,'prepare_deck',side_effect=prepare),patch.object(s,'sleep',side_effect=sleep),patch.object(s,'telemetry',side_effect=telemetry),wire,patch.object(s,'q',side_effect=query),patch('hyphy_engine.vdj_session.time.monotonic',side_effect=lambda:now[0]),patch('hyphy_engine.vdj_session.time.time',side_effect=lambda:now[0]):
            if control in ('handback','paused-handback'):
                from hyphy_engine.dj_agent import DJAgent
                telemetry(Peer());provider=Mock();agent=DJAgent(s,evaluator=provider)
                agent.message('take back over' if control=='paused-handback' else 'go ahead and beat match into the next track',message_id='handback')
                self.assertEqual(s.state['copilot']['command']['status'],'confirmed')
                provider.assert_not_called()
            elif fixed_playlist:
                with patch('hyphy_engine.rolling_queue.RollingQueue.tick',side_effect=AssertionError('Do not curate the playlist.')):
                    if playlist_resume in ('spare-playing','missing-spares','spare-before-play'):
                        refusals={'spare-playing':'only the current playlist deck', 'missing-spares':'needs four VirtualDJ decks',
                                  'spare-before-play':'Pause all VirtualDJ decks'}
                        with self.assertRaisesRegex(BridgeError,refusals[playlist_resume]):
                            s.start(resume=True,resume_paused=playlist_resume=='spare-before-play')
                        self.assertFalse(any(script=='deck 1 play' for script,_,_ in sent))
                        if playlist_resume!='spare-before-play':
                            self.assertEqual(sent,[])
                            self.assertEqual(loads,[])
                        return
                    s.start(_fixed_playlist=playlist,resume=bool(playlist_resume),resume_paused=playlist_resume=='paused',
                            **(timed_options if fixed_later else {}))
                if fixed_later:
                    result=s.snapshot()
                    exits=[row for row in result['events'] if row.get('nextBeat')]
                    self.assertEqual(len(exits),1 if fixed_later in ('lost-owner','missing-later-proof','uncertain-nearby') else 2,
                                     result['message'])
                    self.assertEqual(exits[0]['missedBeat'],124)
                    if len(exits)==2:
                        self.assertEqual(exits[1]['stage'],'rolling-later-verified-exit')
                        self.assertEqual(exits[1]['missedBeat'],exits[0]['nextBeat'])
                        self.assertEqual(exits[1]['nextBeat'],164)
                    self.assertEqual(len(missed),miss_limit)
                    if fixed_later in ('verified','smart-shuffle'):
                        self.assertEqual(result['phase'],'completed',result['message'])
                        self.assertEqual(result['playlist']['orderMode'],playlist.order_mode)
                        self.assertEqual([row['id'] for row in result['order']],list(playlist.ids))
                        self.assertEqual([(row['from'],row['to'],row['verified']) for row in result['transitions']],
                                         [('0','1',True),('1','2',True),('2','3',True)])
                        self.assertTrue(all('shortBlend' not in row for row in result['transitions']))
                        self.assertEqual(result['transitions'][0]['timing']['mixAtBeat'],164)
                        first = result['transitions'][0]
                        proof = first['incomingCueProof']
                        self.assertEqual((proof['recordingId'],proof['deck'],proof['paused']),('1',2,True))
                        self.assertAlmostEqual(proof['observedPositionSeconds']-proof['intendedPositionSeconds'],.06)
                        self.assertAlmostEqual(proof['observedBeat'],proof['intendedBeat'])
                        beat_at,elapsed_at = fresh_cue_reads[0]
                        self.assertEqual(proof['readStartedAt'],beat_at)
                        self.assertLessEqual(beat_at,elapsed_at)
                        self.assertLessEqual(elapsed_at,proof['checkedAt'])
                        self.assertLessEqual(proof['checkedAt'],first['at'])
                        next_proof = result['transitions'][1]['incomingCueProof']
                        self.assertEqual((next_proof['recordingId'],next_proof['deck']),('2',1))
                        self.assertAlmostEqual(next_proof['observedPositionSeconds'],next_proof['intendedPositionSeconds'])
                        self.assertLessEqual(next_proof['readStartedAt'],next_proof['checkedAt'])
                        self.assertEqual(sync_sources,[(2,1),(1,2),(2,1)])
                    else:
                        self.assertEqual(result['transitions'],[])
                        self.assertNotIn('incomingCueProof',result.get('activeHandoff') or {})
                        self.assertEqual(sync_sources,[(2,1)] if fixed_later in ('uncertain-nearby','uncertain-later') else [])
                        self.assertTrue(decks[0]['playing'])
                        self.assertEqual(cross[0],0)
                        self.assertTrue(playlist.order_matches(result['order']))
                    return
                if playlist_resume:
                    self.assertEqual(sum(script=='deck 1 play' for script,_,_ in sent),int(playlist_resume=='paused'))
                    self.assertNotIn(('0',1),loads)
                result=s.snapshot()
                self.assertEqual(result['phase'],'completed')
                self.assertEqual(result['playlist']['status'],'completed')
                self.assertEqual(steered,['reject fixed skip'])
                self.assertEqual(result['deckRotation'],[1,2])
                self.assertEqual([row['id'] for row in result['order']],['0','1','2','3'])
                self.assertEqual([(r['from'],r['to'],r['verified']) for r in result['transitions']],
                                 [('0','1',True),('1','2',True),('2','3',True)])
                self.assertEqual(sync_sources,[(2,1),(1,2),(2,1)])
                self.assertFalse(any(row['playing'] for row in result['telemetry']['decks']))
                self.assertFalse(any(row['playing'] for row in decks))
                return
            elif tail:
                s.start(rolling_queue=tail!='finite')
                result, = tail_terminal
                if tail=='missing':
                    self.assertEqual(len(earlier_tail_runway),1)
                finite = tail.startswith('finite')
                self.assertEqual(len(tail_observations),0 if tail=='finite' or finite_before_exit else 1)
                self.assertEqual([row['id'] for row in result['order']],['0','1'])
                self.assertEqual(sync_sources,[(2,1)])
                self.assertEqual(loads,[('0',1),('1',2)])
                self.assertEqual(any(e['kind']=='completed' for e in result['events']),finite)
                if finite:
                    self.assertEqual(result['phase'],'completed')
                    self.assertFalse(any(d['playing'] for d in decks))
                    if finite_scopes:
                        self.assertIsNone(result['rollingQueue'])
                        target = finite_scopes[0] if finite_before_exit else 256
                        self.assertTrue(target<=decks[1]['beatPosition']<=target+1)
                elif tail=='stop':
                    self.assertEqual(result['phase'],'stopped')
                    self.assertEqual(result['scopedStop']['status'],'paused')
                    self.assertFalse(any(d['playing'] for d in decks))
                elif tail=='takeover':
                    self.assertEqual(result['phase'],'takeover')
                    self.assertEqual(result['copilot']['mode'],'off')
                    self.assertTrue(decks[1]['playing'])
                    self.assertEqual([cmd for cmd,_,_ in sent if cmd.endswith(' pause')],['deck 1 pause'])
                else:
                    self.assertEqual(result['phase'],'takeover')
                    self.assertEqual(result['rollingQueue'],{'status':'held','reason':'verified-exit'})
                    self.assertIsNone(result['endedAt'])
                    self.assertGreaterEqual(decks[1]['beatPosition'],376)
                    self.assertEqual([cmd for cmd,_,_ in sent if cmd.endswith(' pause')],['deck 1 pause'])
                    self.assertTrue(decks[1]['playing'])
                    if tail=='blocked':
                        self.assertEqual(result['queuedUpdate']['status'],'blocked')
                        self.assertIsNone(result['queuedUpdate'].get('analysisMissId'))
                        self.assertEqual(result['queuedUpdate']['error'],'Verified audio changed. Scan the recording again.')
                return
            elif rolling_rescue=='exhausted':
                from hyphy_engine.vdj_session import RollingContinuationHeld
                with self.assertRaisesRegex(RollingContinuationHeld, 'No verified handoff'):
                    s.start(rolling_queue=True)
                result = s.snapshot()
                self.assertEqual([row['id'] for row in result['order']], ['0','1'])
                self.assertIsNone(result['lastQueueApplication'])
                self.assertEqual(result['queuedUpdate']['status'], 'blocked')
                diagnostic, = [event['foregroundPreparation'] for event in result['events']
                               if event.get('stage')=='rolling-foreground-not-adopted']
                self.assertEqual(diagnostic['queueRevision'],result['queuedUpdate']['id'])
                self.assertEqual(diagnostic['stagesMs']['incomingSetup'],10_000)
                self.assertNotIn('queueAdoption',diagnostic['stagesMs'])
                self.assertGreaterEqual(diagnostic['totalMs'],10_000)
                self.assertEqual(sync_sources, [(2,1)])
                self.assertEqual([cmd for cmd,_,_ in sent if cmd.endswith(' pause')], ['deck 1 pause'])
                self.assertTrue(decks[1]['playing'])
                return
            elif rolling_rescue=='revoked-scope':
                from hyphy_engine.vdj_session import RollingContinuationHeld
                with self.assertRaisesRegex(RollingContinuationHeld,'No verified handoff'):
                    s.start(rolling_queue=True,entry_cadence=[30])
                result = s.snapshot()
                self.assertEqual(len(revoked_draft),1)
                self.assertEqual([row['id'] for row in result['order']],['0','1'])
                self.assertIsNone(result['queuedUpdate'])
                self.assertIsNone(result['lastQueueApplication'])
                self.assertFalse(any('71.0000%' in command for command,_,_ in sent))
                self.assertEqual(sync_sources,[(2,1)])
                self.assertTrue(decks[1]['playing'])
                return
            elif ordinary_mixer:
                from hyphy_engine.vdj_mixing import MixerControlChanged
                from hyphy_engine.vdj_session import RollingContinuationHeld

                if control=='slow-mixer-takeover':
                    with self.assertRaisesRegex(MixerControlChanged,'Armed mixer controls changed'):
                        s.start(rolling_queue=True,loop_strategy='none')
                    self.assertEqual(sync_sources,[])
                    self.assertTrue(decks[0]['playing'])
                    self.assertFalse(decks[1]['playing'])
                    return
                with self.assertRaisesRegex(RollingContinuationHeld,'No verified handoff'):
                    s.start(rolling_queue=True,loop_strategy='none',
                            entry_cadence=[30,60] if short_eq_with_ready_stems else None)
                state = s.snapshot()
                handoffs = state['transitions']
                self.assertEqual(len(handoffs), 3)
                self.assertEqual(sync_sources, [(2,1),(1,2),(2,1)])
                self.assertEqual(state['entryCadence'],[30,60] if short_eq_with_ready_stems else None)
                self.assertTrue(all(row['verified'] and
                    0<=row['observedStartBeat']-row['timing']['mixAtBeat']<=1 for row in handoffs))
                short_blend = {
                    'mode': 'short-eq' if short_eq else 'standard',
                    'preparedPlay': True,
                    'leadControl': 'frequency-eq' if short_eq else 'stems',
                    'preFadeSignalGate': None,
                }
                if short_eq:
                    short_blend['earlyInputMeter'] = 'pre_fader_signal_level' if pre_fader else 'signal_level'
                self.assertEqual([row['shortBlend'] for row in handoffs], [short_blend]*3)
                if short_eq_with_ready_stems:
                    for row in handoffs:
                        fade = row['shortFade']
                        self.assertEqual(fade['incomingSignalProof']['meter'],'signal_level')
                        self.assertGreater(fade['finalDispatchedAt'],fade['firstDispatchedAt'])
                    self.assertFalse(any('hyphy_engine_in_vocal' in cmd or 'hyphy_engine_in_instru' in cmd
                                         for cmd,_,_ in sent))
                self.assertTrue(any(deck['playing'] for deck in decks))
                return
            elif control=='slow-mixer-takeover':
                from hyphy_engine.vdj_mixing import MixerControlChanged
                with self.assertRaisesRegex(MixerControlChanged,'Armed mixer controls changed'):
                    s.start(entry_cadence=[30,60])
                self.assertEqual(len(mixer_validations),2)
                self.assertLess(mixer_validations[0],124)
                self.assertEqual(sync_sources,[])
                self.assertTrue(decks[0]['playing'])
                self.assertFalse(decks[1]['playing'])
                return
            elif arm_expiry or uncertain_play:
                s.start(entry_cadence=[30,60])
                state = s.snapshot()
                warnings = [e['mixerArm'] for e in state['events'] if e.get('mixerArm')]
                if close_action:
                    spare.close.assert_called_once()
                    self.assertEqual(warnings,[])
                    self.assertNotIn('prepared mixer settings',state['message'])
                    self.assertEqual(sync_sources,[])
                    self.assertEqual(decks[0]['playing'],close_action!='stop')
                    self.assertFalse(decks[1]['playing'])
                    if close_action=='stop':
                        self.assertEqual(sent[missed[0]][0],'deck 1 pause & deck 2 pause')
                        self.assertIn('Both decks are paused',state['message'])
                    else:
                        self.assertEqual(missed,[len(sent)])
                        self.assertEqual((controls[2]['eq_low_freq'],controls[2]['eq_mid_freq']),(0,0))
                    return
                self.assertTrue(decks[0]['playing'])
                self.assertEqual(cross[0],0)
                self.assertEqual((controls[2]['eq_low_freq'],controls[2]['eq_mid_freq']),(0,0))
                if uncertain_play:
                    self.assertEqual(state['lastError'],'Response lost after Play.')
                    self.assertTrue(decks[1]['playing'])
                    self.assertEqual(sync_sources,[(2,1)])
                    self.assertEqual(sent[-1][0],'deck 2 play_sync')
                    self.assertEqual(warnings,[])
                    return
                self.assertEqual(state['phase'],'takeover')
                self.assertFalse(state.get('resumeBlocked'))
                self.assertFalse(decks[1]['playing'])
                self.assertEqual(sync_sources,[])
                self.assertEqual(missed,[len(sent)],'The missed-handoff diagnostic must send no commands.')
                if control in ('slow-mixer-expired-arm-changed','slow-mixer-expired-arm-recording'):
                    self.assertEqual(warnings,[])
                    self.assertNotIn('prepared mixer settings',state['message'])
                    if control=='slow-mixer-expired-arm-changed':
                        self.assertEqual(controls[2]['eq_high_freq'],.71)
                    else:
                        self.assertEqual(decks[1]['id'],'3')
                    return
                self.assertEqual(len(warnings),1)
                self.assertEqual(warnings[0]['deck'],2)
                self.assertEqual(warnings[0]['controls'], {
                    'eq_low_freq':{'before':.5,'observed':0},
                    'eq_mid_freq':{'before':.5,'observed':0},
                    'level':{'before':1,'observed':.85},
                })
                self.assertIn('Deck B was paused with its prepared mixer settings (bass 0%, midrange 0%',state['message'])
                # A fresh measured Start sees physical controls after the prior worker exits.
                self.assertIsNone(s.mixer)
                decks[0]['playing']=False
                already_sent = len(sent)
                s.start(entry_cadence=[30,60])
                self.assertIn('Deck B readback shows bass 0%, midrange 0%',s.snapshot()['lastError'])
                self.assertFalse(any(cmd.endswith((' play','play_sync')) for cmd,_,_ in sent[already_sent:]))
                controls[2].update(eq_low_freq=.5,eq_mid_freq=.5)
                from hyphy_engine.vdj_mixing import TransitionMixer
                TransitionMixer(s.q,s.send).preflight(Peer())
                return
            elif solo_drift:
                from hyphy_engine.opening_playback import measured_plan
                from hyphy_engine.vdj_mixing import TransitionMixer

                def open_solo(session,client,order,*,startup_id,opening_variety,single,rolling):
                    self.assertTrue(single and rolling)
                    self.assertEqual([row['id'] for row in order],['0'])
                    first = decks[0]
                    selected = full_report['tracks'][0]['cueCandidates'][0]
                    first.update(id='0',beatPosition=selected['entryBeat'],position=selected['entrySeconds'],bpm=opening_bpm)
                    decks[1].update(loaded=False,id=None)
                    startup = {'id':startup_id,'status':'ready','deck':1,'openingId':'0','playingAt':now[0],
                               'entryBeat':first['beatPosition'],'entrySeconds':first['position'],'targetBpm':opening_bpm}
                    prepared = measured_plan({**session.snapshot(),'startup':startup},order,
                                             full_report['tracks'][:1],first,lead_seconds=0)
                    prepared['executionPlan']['applied'] = True
                    session.mixer = TransitionMixer(session.q,session.send)
                    session.mixer.preflight(client)
                    first['playing'] = True
                    session.update(**prepared,phase='playing',index=0,startedAt=now[0],startup=startup)
                    reading = telemetry(client)
                    window = cue_planner.execution_window(prepared['executionPlan']['selections'][0],
                                                          first['beatPosition'],0,final=True)
                    return order,prepared['executionPlan'],reading,window

                original_read = s.read
                def read(client,field,deck=None,argument=None):
                    return decks[deck-1]['id'] if field=='recording_id' else original_read(client,field,deck,argument)

                s.update(order=pool[:1],index=-1,analysis=None,executionPlan=None,aiReview=None)
                rejected_solo = {
                    'solo-flat-successor-cue':'paused cue changed',
                    'solo-flat-successor-pitch':'Tempo changed outside the prepared route',
                    'solo-flat-successor-adopted-cue':'paused cue changed',
                    'solo-flat-successor-adopted-manual-pitch':'paused successor tempo changed',
                }.get(control)
                if fluid_opening and control!='solo-flat-successor-adopted-fluid':
                    rejected_solo = ('paused successor tempo changed' if control.endswith('-pitch') else
                                     'Tempo changed outside the prepared route')
                with (patch('hyphy_engine.opening_playback.start_and_prepare',side_effect=open_solo),
                      patch.object(s,'read',side_effect=read)):
                    if rejected_solo:
                        with self.assertRaisesRegex(BridgeError,rejected_solo):
                            s.start(immediate=True,rolling_queue=True,startup_id='a'*32,_single_rolling_opener=True)
                    else:
                        s.start(immediate=True,rolling_queue=True,startup_id='a'*32,_single_rolling_opener=True)
                state = s.snapshot()
                self.assertTrue(scan_jobs)
                self.assertEqual([row['id'] for row in scan_jobs[0].tracks],['1'])
                pitch_writes = [cmd for cmd,_,_ in sent if re.search(r'deck [12] pitch ',cmd)]
                if fluid_opening:
                    expected_tempos = [settled_opening_bpm]
                    if not rejected_solo or control.endswith('-third'):
                        expected_tempos.append(second_opening_bpm)
                    self.assertEqual([corrected for _,corrected,_ in fluid_opening_guarded_writes],expected_tempos)
                    self.assertEqual([cue for _,_,cue in fluid_opening_guarded_writes],[15_208.]*len(expected_tempos))
                    self.assertEqual(len(pitch_writes),len(expected_tempos))
                    self.assertEqual(sync_sources,[] if rejected_solo else [(2,1)])
                    if rejected_solo:
                        self.assertTrue(decks[0]['playing'])
                        self.assertFalse(decks[1]['playing'])
                    else:
                        transition, = state['transitions']
                        self.assertTrue(transition['verified'])
                        self.assertEqual(transition['tempoPlan']['toBpm'],second_opening_bpm)
                    return
                if rejected_solo:
                    self.assertEqual(pitch_writes,[])
                    self.assertTrue(decks[0]['playing'])
                    self.assertFalse(decks[1]['playing'])
                    self.assertEqual(sync_sources,[])
                    self.assertEqual([row['id'] for row in state['order']],['0','1'] if adopted_successor_drift else ['0'])
                    if control.endswith('-manual-pitch'):
                        self.assertEqual(decks[1]['bpm'],155.08)
                    return
                if solo_successor_drift:
                    pitch, = pitch_writes
                    self.assertTrue(pitch.startswith('fixture exact paused deck 2 pitch '))
                    events = [event['kind'] for event in state['events']]
                    aligned,adopted = events.index('tempo-aligned'),events.index('queue-applied')
                    self.assertLess(adopted,aligned) if adopted_successor_drift else self.assertLess(aligned,adopted)
                expected_transitions = [('0','1'),('1','2')] if successor_tail else [('0','1')]
                self.assertEqual([(row['from'],row['to']) for row in state['transitions']],expected_transitions)
                self.assertEqual(state['transitions'][0]['tempoPlan']['toBpm'],settled_opening_bpm)
                self.assertEqual(state['executionPlan']['tempoSchedule'][0]['toBpm'],155)
                settlements = [event for event in state['events'] if event.get('stage')=='solo-opening-tempo-settled']
                self.assertEqual(len(settlements),int(control!='solo-flat-transient'))
                self.assertFalse(any('deck 1 pitch' in command for command,_,_ in sent))
                return
            elif flat_drift:
                from hyphy_engine.tempo_planner import FlatTempoChanged
                if flat_drift in ('matched','matched-background'):
                    s.start(rolling_queue=background,**timed_options)
                    recovered=[row for row in s.state['events'] if row.get('observedBpm')==120.4
                               and row.get('previousBpm')==120]
                    self.assertEqual(len(recovered),1)
                    self.assertEqual(s.state['executionPlan']['tempoSchedule'][0]['toBpm'],120)
                    self.assertEqual(s.state['transitions'][0]['tempoPlan']['toBpm'],120.4)
                    self.assertEqual(sync_sources,[(2,1),(1,2),(2,1)])
                    self.assertFalse(any('deck 1 pitch' in cmd for cmd,_,_ in sent))
                    if background:
                        self.assertTrue(revised[0] and scan_jobs)
                        self.assertEqual(s.state['lastQueueApplication']['trackIds'],['0','1','2','3'])
                else:
                    if flat_drift=='late-cleanup':
                        with self.assertRaisesRegex(BridgeError,'held for native cleanup'):s.start(**timed_options)
                    else:
                        with self.assertRaises(FlatTempoChanged):s.start(**timed_options)
                    self.assertTrue(decks[0]['playing'])
                    self.assertFalse(decks[1]['playing'])
                    self.assertEqual(sync_sources,[])
                return
            elif control in ('slow-mixer-expired','slow-mixer-fader','slow-mixer-cue','slow-mixer-spare','slow-mixer-side'):
                from hyphy_engine.vdj_session import RollingContinuationHeld
                from hyphy_engine.vdj_mixing import MixerControlChanged
                with self.assertRaises(RollingContinuationHeld if control=='slow-mixer-expired' else MixerControlChanged):
                    s.start(**timed_options)
                if loop_fallback:
                    self.assertEqual(len(prepare_started), 2)
                    self.assertLess(prepare_started[0], 124)
                self.assertEqual(sync_sources,[])
                self.assertTrue(decks[0]['playing'])
                self.assertFalse(decks[1]['playing'])
                self.assertFalse(any('hyphy_engine_crossfade' in cmd for cmd,_,_ in sent))
                return
            elif second_arm_change:
                s.start(**timed_options)
                state = s.snapshot()
                receipts = [row['mixerArm'] for row in state['events'] if row.get('mixerArm')]
                self.assertEqual(len([row for row in state['events'] if row.get('nextBeat')]),1)
                self.assertEqual(missed,[missed[0]]*2)
                self.assertEqual(state['transitions'],[])
                self.assertEqual(sync_sources,[])
                self.assertEqual(cross[0],.25 if second_arm_change == 'fader-during-eq' else 0)
                self.assertEqual(decks[1]['playing'],second_arm_change == 'play-during-eq')
                after_miss = [cmd for cmd,_,_ in sent[missed[-1]:]]
                if second_arm_change == 'stop':
                    self.assertEqual(after_miss,['deck 1 pause & deck 2 pause'])
                    self.assertFalse(decks[0]['playing'])
                    self.assertIn('Both decks are paused',state['message'])
                else:
                    self.assertEqual(after_miss,[])
                    self.assertEqual(state['phase'],'takeover')
                    self.assertTrue(decks[0]['playing'])
                if second_arm_change == 'none':
                    self.assertEqual(len(receipts),1)
                    self.assertEqual(receipts[0]['controls']['eq_low_freq'],{'before':.5,'observed':0})
                    self.assertEqual(controls[2]['eq_low_freq'],0)
                else:
                    self.assertEqual(receipts,[])
                    self.assertEqual(controls[2]['eq_low_freq'],.71 if second_arm_change in ('fader-read','stop') else 0)
                self.assertEqual(decks[1]['id'],'3' if second_arm_change in ('recording-during-eq','stop') else '1')
                return
            elif later_timed_retry:
                s.start(rolling_queue=timed_retry!='later-finite',**timed_options)
                state = s.snapshot()
                recovered = [event for event in state['events'] if event.get('nextBeat')]
                if timed_retry in ('later-verified','later-second','later-after-reserve') or later_wait_change or later_final_change:
                    self.assertEqual(len(recovered),1,state['message'])
                    event, = recovered
                    self.assertEqual((event['missedBeat'],event['nextBeat']),(124,164))
                    self.assertGreater(event['observedBeat'],140)
                    self.assertEqual(event['stage'],'rolling-later-verified-exit')
                else:
                    self.assertEqual(recovered,[])
                plays = [deck for command,_,deck in sent if command.endswith(' play_sync')]
                if later_success:
                    transition, = state['transitions']
                    self.assertEqual((transition['from'],transition['to']),('0','1'))
                    self.assertTrue(transition['verified'])
                    self.assertEqual(transition['timing']['mixAtBeat'],164)
                    self.assertEqual(transition['timing']['requestedEntryInterval'],30)
                    self.assertEqual(transition['timing']['plannedEntryInterval'],50)
                    self.assertEqual(len(plays),1)
                    self.assertEqual(sync_sources,[(2,1)])
                    if earlier_dispatch_beat:
                        self.assertGreater(transition['observedStartBeat'],earlier_dispatch_beat[0])
                        self.assertAlmostEqual(transition['observedStartBeat'],plays[0][0]['beatPosition'])
                else:
                    self.assertEqual(state['transitions'],[])
                    self.assertEqual(plays,[])
                    self.assertTrue(decks[0]['playing'])
                    self.assertFalse(decks[1]['playing'])
                    self.assertEqual(len(missed),2 if timed_retry=='later-second' else 1)
                    if later_wait_change or later_final_change:
                        cut, = later_changed
                        self.assertTrue(all('repeat_stop' in command for command,_,_ in sent[cut:]), sent[cut:])
                    if later_final_change and later_final_change.endswith('-after-runway'):
                        self.assertEqual(after_later_runway,later_changed)
                        self.assertEqual(cross[0],.25 if later_final_change=='fader-after-runway' else 0)
                        self.assertEqual(master[0],2 if later_final_change=='master-after-runway' else 1)
                return
            elif timed_retry not in (None,'once','preparation','bass-rescope'):
                from hyphy_engine.vdj_session import TimedHandoffWindowExpired
                from hyphy_engine.vdj_mixing import MixerControlChanged
                expected_error = MixerControlChanged if timed_retry=='after-reserve' else TimedHandoffWindowExpired
                with self.assertRaises(expected_error):
                    s.start(**timed_options)
                retried = [row for row in s.state['events'] if row.get('nextBeat')]
                self.assertEqual(len(retried), int(timed_retry in ('second','after-reserve')))
                self.assertEqual(sync_sources, [])
                self.assertEqual(missed, [len(sent)]*(2 if timed_retry=='second' else 1))
                self.assertTrue(decks[0]['playing'])
                self.assertFalse(decks[1]['playing'])
                self.assertEqual(s.state['transitions'], [])
                if timed_retry=='legacy-window':
                    self.assertEqual(legacy_reads,[124])
                    self.assertTrue(any(row['text']=='Mixer readback arrived late. Waiting for a nearby verified bar.'
                                        for row in s.state['events']))
                return
            elif overlap_failure:
                if overlap_foreign:
                    from hyphy_engine.vdj_session import RollingContinuationHeld
                    with self.assertRaisesRegex(RollingContinuationHeld,'failed incoming recording changed'):
                        s.start(rolling_queue=True,**timed_options)
                    self.assertEqual(loads,[('0',1),('1',2)])
                    self.assertEqual(decks[1]['id'],'3')
                    self.assertTrue(decks[0]['playing'])
                    self.assertEqual(cross[0],0)
                    self.assertEqual(s.state['transitions'],[])
                    self.assertEqual(len(overlap_restored),1)
                    return
                s.start(rolling_queue=True,**timed_options)
                result = s.snapshot()
                self.assertEqual(result['phase'],'completed',result['message'])
                self.assertEqual([track['id'] for track in result['order']],['0','2','3'])
                self.assertEqual([(row['from'],row['to']) for row in result['transitions'] if row['verified']],
                                 [('0','2'),('2','3')])
                self.assertEqual(len(overlap_failed),1)
                self.assertEqual(len(overlap_restored),1)
                self.assertEqual(loads,[('0',1),('1',2),('2',2),('3',1)])
                self.assertEqual([decks[int(command.split()[1])-1]['id'] for command,_,decks in sent
                                  if command.endswith(' play_sync')],['1','2','3'])
                return
            elif lead_retry and lead_retry!='transient':
                from hyphy_engine.playback import PlaybackError
                from hyphy_engine.vdj_session import Cancelled
                with self.assertRaises(Cancelled if lead_retry=='stop' else PlaybackError):
                    s.start(entry_cadence=[30,60])
                    if deferred_worker:
                        deferred_worker[0](Peer())
                self.assertEqual(len(lead_retry_reads),1 if lead_retry in ('zero','insufficient') else 2)
                self.assertTrue(decks[0]['playing'])
                self.assertTrue(decks[1]['playing'])
                self.assertEqual(s.state['transitions'],[])
                self.assertFalse(any("'hyphy_engine_in_mid'" in cmd or cmd.endswith(' pause') for cmd,_,_ in sent))
                self.assertEqual(sum(cmd.startswith("deck 1 repeat_start_fade 'hyphy_engine_crossfade'") for cmd,_,_ in sent),1)
                record_failure.assert_not_called()
                if lead_retry not in ('zero','insufficient','stop'):
                    proof=s.state['activeHandoff']['shortFade']['incomingLeadSignalRetry']
                    self.assertEqual(proof['first']['level'],.007113608531653881)
                    self.assertLess(lead_retry_reads[1][1],lead_retry_reads[0][1])
                    statuses = {'persistent':'signal-quiet','missing':'meter-unavailable','phase':'phase-unverified'}
                    if lead_retry in statuses:
                        self.assertEqual(proof['retry']['status'],statuses[lead_retry])
                if lead_late_mutation:
                    self.assertEqual(lead_probe_routed,[True])
                return
            elif short_eq and final_meter_case is None and lead_retry is None and bass_retry!='transient' and treble_retry not in ('transient','mid-delayed') and endpoint_retry!='transient' and control not in ('short-eq','short-eq-treble-lag','short-eq-treble-unsettled',
                                               'short-eq-treble-expired','short-eq-endpoint-timeout-once','short-eq-prefader-intro',
                                               'short-eq-final-runway-a','short-eq-final-runway-b'):
                from hyphy_engine.playback import PlaybackError
                from hyphy_engine.vdj_session import Cancelled
                errors = {'short-eq-gap':'EQ timing window was missed','short-eq-controls':'EQ or level changed',
                          'short-eq-side':'playing pair or crossfader changed', 'short-eq-silent':'signal was below',
                          'short-eq-dependency-gap':'short EQ step in_low missed',
                          'short-eq-early-end':'before the verified short fade finished',
                          'short-eq-seek':'playhead or tempo moved','short-eq-tempo':'playhead or tempo moved',
                          'short-eq-phase':'Incoming signal or phase changed','short-eq-signal-loss':'Incoming signal or phase changed',
                          'short-eq-source-loss':'Incoming signal or phase changed',
                          'short-eq-endpoint-seek':'playhead moved outside the verified range at the short crossfade endpoint',
                          'short-eq-endpoint-silent':'signal was below the verification floor at the short crossfade endpoint',
                          'short-eq-endpoint-quiet':'signal was below the verification floor at the short crossfade endpoint',
                          'short-eq-endpoint-phase':'synchronized phase could not be confirmed at the short crossfade endpoint',
                          'short-eq-endpoint-tempo':'tempo did not match the verified blend at the short crossfade endpoint',
                          'short-eq-endpoint-pair-tempo':'tempo did not match the verified blend at the short crossfade endpoint',
                          'short-eq-endpoint-late-quiet':'Verification did not finish in time at the short crossfade endpoint',
                          'short-eq-endpoint-recheck-persistent':'signal was below the verification floor at the short crossfade endpoint',
                          'short-eq-endpoint-recheck-late':'endpoint readback timed out during playback',
                          'short-eq-endpoint-recheck-missing':'endpoint readback timed out during playback',
                          'short-eq-endpoint-recheck-fader':'crossfader moved at the short crossfade endpoint',
                          'short-eq-endpoint-recheck-master':'master deck changed',
                          'short-eq-endpoint-recheck-spare':'playing pair or crossfader changed',
                          'short-eq-endpoint-recheck-shared-budget':'signal was below the verification floor at the short crossfade endpoint',
                          'short-eq-endpoint-recheck-incoming-eq':'Incoming EQ/level endpoint was not confirmed',
                          'short-eq-endpoint-recheck-control':'endpoint recheck lost its playback authority',
                          'short-eq-endpoint-recheck-final-read-expired':'endpoint recheck expired. No outgoing Pause was sent.',
                          'short-eq-endpoint-recheck-foreign-after-roles':'The outgoing recording changed. No Pause was sent.',
                          'short-eq-endpoint-recheck-final-identity-expired':'The short crossfade endpoint proof expired. No outgoing Pause was sent.',
                          'short-eq-endpoint-recheck-final-identity-control':'endpoint recheck lost its playback authority',
                          'short-eq-endpoint-delayed':'endpoint readback timed out during playback',
                          'short-eq-endpoint-timeout-persistent':'endpoint readback timed out during playback',
                          'short-eq-endpoint-changed-after-retry':'playhead moved outside the verified range at the short crossfade endpoint',
                          'short-eq-endpoint-pause-unconfirmed':'No repeat Pause was sent',
                          'short-eq-endpoint-pause-ignored':'Outgoing deck did not pause',
                          'short-eq-endpoint-outgoing-changed':'The outgoing recording changed',
                          'short-eq-endpoint-identity-expired':'The short crossfade endpoint proof expired',
                          'short-eq-endpoint-loaded-after-pause':'The outgoing recording changed before Pause readback',
                          'short-eq-endpoint-pause-receipt-expired':'Outgoing Pause readback timed out',
                          'short-eq-final-runway-unverified-outgoing':'no longer fits the verified overlap',
                          'short-eq-final-runway-unverified-incoming':'no longer fits the verified overlap',
                          'short-eq-prefader-silent':'signal was below',
                          'short-eq-prefader-offphase':'synchronized phase could not be confirmed',
                          'short-eq-prefader-meter-drift':'synchronized phase could not be confirmed',
                          'short-eq-prefader-unavailable':'signal reading was unavailable',
                          'short-eq-bass-retry-persistent':'signal was below',
                          'short-eq-bass-retry-insufficient':'signal was below',
                          'short-eq-bass-retry-late':'in_low missed its timing window',
                          'short-eq-bass-retry-phase':'synchronized phase could not be confirmed',
                          'short-eq-bass-retry-silent':'signal was below',
                          'short-eq-bass-retry-owner':'lost its playback authority',
                          'short-eq-bass-retry-cue':'playhead, tempo or crossfader moved',
                          'short-eq-bass-retry-low-guard':'Outgoing bass was not confirmed down',
                          'short-eq-bass-retry-low-timeout':'Outgoing bass read reached its native deadline',
                          'short-eq-bass-retry-low-late':'in_low missed its timing window',
                          'short-eq-bass-retry-stream-error':'A playing deck reported an error',
                          'short-eq-routed-treble-persistent':'signal was below',
                          'short-eq-routed-treble-cue':'playhead or tempo moved',
                          'short-eq-routed-treble-fader':'playing pair or crossfader changed',
                          'short-eq-routed-treble-owner':'lost its playback authority',
                          'short-eq-routed-treble-late':'missed its timing window',
                          'short-eq-routed-treble-incoming-eq':'planned EQ or channel level was not confirmed',
                          'short-eq-routed-treble-other-playing':'playing pair or crossfader changed',
                          'short-eq-routed-treble-outgoing-quiet':'Outgoing signal could not be confirmed',
                          'short-eq-routed-treble-late-owner':'lost its playback authority',
                          'short-eq-routed-treble-late-identity':'playing pair or crossfader changed',
                          'short-eq-routed-treble-late-pause':'playing pair or crossfader changed|playhead or tempo moved',
                          'short-eq-routed-treble-stream-error':'A playing deck reported an error',
                          'short-eq-routed-treble-late-other-playing':'playing pair or crossfader changed',
                          'short-eq-routed-treble-late-master':'playing pair or crossfader changed',
                          'short-eq-routed-treble-mid-edited':'planned EQ or channel level was not confirmed before the short EQ recheck',
                          'short-eq-routed-treble-mid-too-late':'signal was below the verification floor'}
                with self.assertRaisesRegex(Cancelled if control=='short-eq-stop' or treble_retry=='stop' or endpoint_retry=='stop'
                                            else PlaybackError,errors.get(control,'')):
                    s.start(entry_cadence=[30,60])
                    if deferred_worker:
                        deferred_worker[0](Peer())
                self.assertEqual(sync_sources,[(2,1)])
                final_sent = control=='short-eq-early-end' or control.startswith('short-eq-endpoint-')
                if not final_sent:
                    self.assertLessEqual(cross[0],.4)
                self.assertEqual(s.state['transitions'],[])
                paused = pause_ambiguous or control in ('short-eq-endpoint-loaded-after-pause',
                                                        'short-eq-endpoint-pause-receipt-expired')
                self.assertEqual(decks[0]['playing'],not paused)
                self.assertEqual(decks[1]['playing'],treble_retry!='late-pause')
                if control=='short-eq-gap':
                    self.assertAlmostEqual(cross[0],.4)
                    self.assertEqual(controls[1]['eq_low_freq'],.5)
                    self.assertEqual(controls[1]['eq_mid_freq'],.5)
                    receipt=s.state['activeHandoff']
                    self.assertEqual((receipt['status'],receipt['shortFade']['phase'],receipt['steps']),('held','overlap',[]))
                    self.assertAlmostEqual(receipt['lastEQBeat'],.566)
                if final_runway:
                    self.assertEqual(len(final_runway_delay),1)
                    self.assertGreater(final_runway_delay[0],6)
                    self.assertEqual(s.state['activeHandoff']['shortFade']['phase'],'overlap')
                if bass_retry:
                    self.assertEqual(len(bass_retry_reads),2 if bass_retry in ('persistent','late') else 1)
                    no_wait = bass_retry in ('insufficient','phase','silent')
                    self.assertEqual(len(bass_retry_waits),0 if no_wait else 1)
                    receipt = s.state['activeHandoff']
                    self.assertEqual(receipt['steps'],['out_lead','out_low'])
                    self.assertFalse(any("'hyphy_engine_in_low'" in cmd for cmd,_,_ in sent))
                    record_failure.assert_not_called()
                    if bass_retry in ('low-timeout','low-late'):
                        self.assertEqual(bass_read_cutoffs,first_bass_cutoffs)
                    if bass_retry=='persistent':
                        proof = receipt['shortFade']['incomingBassRetry']
                        self.assertEqual([proof[turn]['level'] for turn in ('first','retry')],[.007,.007])
                    elif no_wait:
                        self.assertNotIn('incomingBassRetry',receipt['shortFade'])
                elif treble_retry:
                    self.assertEqual(len(treble_initial),1)
                    self.assertEqual(len(treble_retry_waits),0 if treble_retry=='mid-too-late' else 1)
                    self.assertEqual(len(treble_probes),int(treble_retry in ('persistent','late','cue','incoming-eq',
                                                                         'late-owner','late-identity','late-pause','stop',
                                                                         'late-other-playing','late-master','mid-edited')))
                    self.assertFalse(any("'hyphy_engine_out_high'" in cmd for cmd,_,_ in sent))
                    if treble_retry=='mid-too-late':
                        stage = s.state['activeHandoff']['shortFade']
                        self.assertNotIn('outgoingTrebleSignalRetry',stage)
                        self.assertEqual(stage['inputProof']['status'],'signal-quiet')
                    elif treble_retry!='stop':
                        proof = s.state['activeHandoff']['shortFade']['outgoingTrebleSignalRetry']
                        self.assertEqual(proof['first']['level'],
                                         .009385183453559875 if treble_retry=='mid-edited' else .0082276)
                        if treble_retry=='persistent':
                            self.assertEqual(proof['retry']['status'],'signal-quiet')
                        elif treble_retry=='mid-edited':
                            self.assertEqual(proof['controlReadback']['incoming']['eq_mid_freq'],.33333334)
                            self.assertTrue(proof['controlReadbackWithinWindow'])
                            self.assertNotIn('retry',proof)
                elif pre_fader or control=='short-eq-silent':
                    self.assertEqual(s.state['activeHandoff']['steps'],[])
                    proof = s.state['activeHandoff']['shortFade']['inputProof']
                    phase_mismatch = control in ('short-eq-prefader-offphase','short-eq-prefader-meter-drift')
                    self.assertEqual(proof['meter'],'pre_fader_signal_level' if pre_fader else 'signal_level')
                    self.assertEqual(proof['status'],'phase-unverified' if phase_mismatch else
                                     'meter-unavailable' if control=='short-eq-prefader-unavailable' else 'signal-quiet')
                    self.assertEqual((proof['incomingBpm'],proof['outgoingBpm']),(120,120))
                    self.assertAlmostEqual(proof['phaseErrorBeats'],.4 if phase_mismatch else 0)
                    self.assertEqual(proof['level'],.2 if phase_mismatch else
                                     None if control=='short-eq-prefader-unavailable' else 0)
                    self.assertFalse(any('hyphy_engine_out_low' in cmd or 'hyphy_engine_out_mid' in cmd
                                         for cmd,_,_ in sent))
                    if control=='short-eq-prefader-meter-drift':
                        self.assertEqual(proof['clockBasis'],'native-after-meter')
                self.assertEqual(len([cmd for cmd,_,_ in sent if "repeat_start_fade 'hyphy_engine_crossfade'" in cmd]),
                                 2 if final_sent else 1)
                pause_sent = paused or control=='short-eq-endpoint-pause-ignored'
                self.assertEqual(sum(cmd=='deck 1 pause' for cmd,_,_ in sent),int(pause_sent))
                if control=='short-eq-endpoint-loaded-after-pause':
                    self.assertFalse(any(cmd.startswith('deck 1 eq_') and deck_state[0]['id']=='3'
                                         for cmd,_,deck_state in sent))
                if control in ('short-eq-endpoint-delayed','short-eq-endpoint-timeout-persistent',
                               'short-eq-endpoint-changed-after-retry'):
                    self.assertEqual(len(endpoint_attempts),2)
                    self.assertEqual(s.state['activeHandoff']['shortFade']['endpointReadRetries'],1)
                elif endpoint_retry:
                    self.assertEqual(len(endpoint_meter_reads),1 if endpoint_retry=='shared-budget' else 2)
                    if endpoint_retry=='foreign-after-roles':
                        self.assertEqual(decks[0]['id'],'3')
                        self.assertFalse(any('deck 1 pause' in cmd for cmd,_,_ in sent))
                    if endpoint_retry!='stop':
                        stage = s.state['activeHandoff']['shortFade']
                        self.assertEqual(stage['endpointReadRetries'],1)
                        self.assertNotIn('endpointSignalProof',stage)
                        if endpoint_retry=='shared-budget':
                            self.assertNotIn('endpointSignalRetry',stage)
                        else:
                            self.assertEqual(stage['endpointSignalRetry']['first']['level'],.003955803345888853)
                        if endpoint_retry=='persistent':
                            self.assertEqual(stage['endpointFailureProof']['level'],.003955803345888853)
                elif control in ('short-eq-endpoint-seek','short-eq-endpoint-silent','short-eq-endpoint-quiet',
                                 'short-eq-endpoint-phase','short-eq-endpoint-tempo','short-eq-endpoint-pair-tempo',
                                 'short-eq-endpoint-late-quiet'):
                    rechecked = control=='short-eq-endpoint-quiet'
                    self.assertEqual(len(endpoint_attempts),3 if rechecked else 1)
                    stage = s.state['activeHandoff']['shortFade']
                    self.assertEqual(stage['endpointReadRetries'],int(rechecked))
                    self.assertNotIn('endpointSignalProof',stage)
                    self.assertGreaterEqual(stage['incomingSignalProof']['level'],.01)
                    proof = stage['endpointFailureProof']
                    if control.endswith('late-quiet'):
                        self.assertEqual(proof['status'],'timing-unverified')
                        self.assertEqual(proof['lateObservation']['meter'],'signal_level')
                        self.assertEqual(proof['lateObservation']['level'],.008)
                    elif control.endswith(('silent','quiet','phase','pair-tempo')):
                        self.assertEqual(proof['meter'],'signal_level')
                        self.assertEqual(proof['level'],
                                         0 if control.endswith('silent') else .008 if control.endswith('quiet') else .2)
                        self.assertTrue(proof['playingPair'])
                        self.assertEqual(proof['status'],
                                         'phase-unverified' if control.endswith('phase') else
                                         'tempo-unverified' if control.endswith('pair-tempo') else 'signal-quiet')
                    else:
                        self.assertEqual(proof['status'],
                                         'tempo-unverified' if control.endswith('tempo') else 'playhead-unverified')
                        self.assertNotIn('level',proof)
                        self.assertEqual(proof['clock']['deck'],2)
                        self.assertEqual(proof['clock']['previousBpm'],120)
                        self.assertGreater(abs(proof['clock']['observedBpm']-120)
                                           if control.endswith('tempo') else
                                           abs(proof['clock']['observedAdvanceBeats']-proof['clock']['expectedAdvanceBeats']),
                                           .15 if control.endswith('tempo') else .30)
                elif control in ('short-eq-endpoint-pause-unconfirmed','short-eq-endpoint-outgoing-changed',
                                 'short-eq-endpoint-identity-expired'):
                    self.assertEqual(len(endpoint_attempts),2)  # Endpoint proof plus pre-Pause identity.
                    self.assertEqual(s.state['activeHandoff']['status'],'held')
                    self.assertEqual(s.state['activeHandoff']['shortFade']['endpointReadRetries'],0)
                elif control in ('short-eq-endpoint-pause-ignored','short-eq-endpoint-loaded-after-pause',
                                 'short-eq-endpoint-pause-receipt-expired'):
                    self.assertEqual(len(endpoint_attempts),3)
                    self.assertEqual(s.state['activeHandoff']['status'],'held')
                return
            elif slow_mixer or short_eq:
                s.start(**timed_options)
                if lead_retry:
                    handoff, *_ = s.state['transitions']
                    self.assertTrue(handoff['verified'])
                    self.assertEqual(len(lead_retry_reads),2)
                    self.assertLess(lead_retry_reads[1][1],lead_retry_reads[0][1])
                    proof=handoff['shortFade']['incomingLeadSignalRetry']
                    self.assertEqual([proof[key]['status'] for key in ('first','retry')],['signal-quiet','verified'])
                    self.assertEqual([proof[key]['level'] for key in ('first','retry')],[.007113608531653881,.023])
                    self.assertTrue(all(proof[key]['meter']=='pre_fader_signal_level' for key in ('first','retry')))
                    self.assertAlmostEqual(proof['first']['beat'],4.451860427856445)
                    self.assertEqual(proof['first']['routedLevel'],.0036361776292324066)
                    self.assertLess(proof['retry']['beat'],5)
            elif ready_priority:
                if not later_rearm:
                    s.start(rolling_queue=True, entry_cadence=[60,30])
                else:
                    exact = later_rearm != 'browser'
                    occupant = 'operator-cue' if later_rearm=='changed-target' else '0'
                    native_target = {'loaded':True,'selectionId':identity(occupant)}
                    handle = object() if exact else None
                    def checked_load(*args, before_dispatch, **kwargs):
                        before_dispatch()
                        if later_rearm=='lost':
                            raise BridgeError('Response lost after Load.')
                        return {'verified':True}
                    with (patch.object(s.loader,'automatic_preparation_handle', return_value=handle),
                          patch.object(s.loader,'atomic_rolling_owner', return_value=identity('1')),
                          patch.object(s.loader,'paused_target', return_value=native_target),
                          patch.object(s.loader,'load_restored', side_effect=checked_load) as restored,
                          patch.object(s.loader,'load_selected', side_effect=checked_load) as selected,
                          patch.object(s,'locate_for_load', return_value=None) as locate):
                        s.start(rolling_queue=True, entry_cadence=[60,30])
                    self.assertEqual(restored.call_count, int(exact and later_rearm!='changed-target'), s.state['message'])
                    self.assertEqual(selected.call_count, int(not exact), s.state['message'])
                    self.assertEqual(locate.call_count, int(not exact), s.state['message'])
                    if restored.called:
                        self.assertEqual(restored.call_args.args[1:4], (1,handle,identity('2')))
                        self.assertEqual(restored.call_args.kwargs['atomic_target'],native_target)
                        self.assertEqual(restored.call_args.kwargs['rolling_owner'],(2,identity('1')))
                    receipts = s.state['transitions']
                    if later_rearm in ('lost','changed-target'):
                        if later_rearm=='lost':
                            self.assertIn('Response lost after Load.',s.state['message'])
                        else:
                            self.assertTrue(any(event.get('reason')=='The paused incoming recording changed. No Load was sent.'
                                                for event in s.state['events']))
                        self.assertEqual(len(receipts),1)
                        self.assertTrue(decks[1]['playing'])
                        self.assertFalse(decks[0]['playing'])
                    elif later_rearm=='browser':
                        self.assertIn('No verified handoff remains ahead.',s.state['message'])
                        self.assertEqual(len(receipts),1)
                        self.assertTrue(decks[1]['playing'])
                        self.assertFalse(decks[0]['playing'])
                    else:
                        self.assertEqual(len(receipts),2,s.state['message'])
                        self.assertAlmostEqual(receipts[-1]['at']-receipts[-2]['at'],30,delta=2)
                        self.assertGreaterEqual(receipts[-1]['timing']['mixAtBeat']
                                                - receipts[-1]['timing']['cadenceSelection']['playheadBeat'],8)
                    return
            elif preload_fit:
                with patch.object(s.loader,'automatic_preparation_handle',return_value=object()):
                    s.start(rolling_queue=True)
                state = s.snapshot()
                if preload_fit=='retry':
                    self.assertEqual(len(fit_refusals),1,state['message'])
                    self.assertEqual(loads,[('0',1),('1',2),('3',1)])
                    self.assertEqual([(row['from'],row['to']) for row in state['transitions']],[('0','1'),('1','3')])
                    self.assertTrue(all(row['verified'] for row in state['transitions']))
                else:
                    self.assertFalse(fit_refusals)
                    self.assertEqual(state['phase'],'takeover')
                    self.assertTrue(decks[1]['playing'])
                    self.assertEqual(loads,[('0',1),('1',2)])
                    self.assertNotIn('measuredFitMissId',state['queuedUpdate'])
                return
            elif shorter_exit:
                operator_edits = []
                if short_exit_adoption:
                    from hyphy_engine import copilot_commands
                    retime = copilot_commands.retime

                    def operator_edit_before_adoption(*args, **kwargs):
                        chosen = retime(*args, **kwargs)
                        if not operator_edits and s.mixer.incoming==1 and len(loads)==3:
                            operator_edits.append(True)
                            if rolling_rescue=='shorter-exit-pin-before-adoption':
                                s.update(setPins=['2'])
                            else:
                                decks[0]['id'] = 'operator-cue'
                        return chosen

                    self.enterContext(patch.object(copilot_commands,'retime',side_effect=operator_edit_before_adoption))

                def exact_handle(_track):
                    if rolling_rescue=='shorter-exit-stop':
                        s.stop(expected={'sessionId':s.state['id'],'startedAt':s.state['startedAt']})
                    elif rolling_rescue=='shorter-exit-late-pin':
                        s.update(setPins=['2'])
                    return object()
                with patch.object(s.loader,'automatic_preparation_handle',side_effect=exact_handle):
                    s.start(rolling_queue=True,entry_cadence=[30,60])
                state = s.snapshot()
                restores = [e for e in state['events'] if e.get('stage')=='shorter-rolling-handoff']
                if rolling_rescue=='shorter-exit':
                    self.assertEqual(len(restores),1,state['message'])
                    self.assertEqual(loads,[('0',1),('1',2),('2',1)])
                    self.assertEqual([(r['from'],r['to']) for r in state['transitions']],[('0','1'),('1','2')])
                    mix = state['transitions'][-1]
                    self.assertTrue(mix['verified'])
                    self.assertEqual(mix['timing']['mixAtBeat'],384)
                    self.assertEqual(mix['timing']['fadeBeats'],8)
                    self.assertEqual(mix['timing']['requestedEntryInterval'],60)
                    self.assertEqual(restores[0]['requestedEntryInterval'],60)
                    self.assertGreaterEqual(restores[0]['mixAtBeat']-restores[0]['observedBeat'],8)
                else:
                    self.assertEqual(restores,[])
                    self.assertEqual(loads,[('0',1),('1',2)]+([('2',1)] if short_exit_settle or short_exit_adoption else []))
                    self.assertEqual(len(state['transitions']),1)
                    self.assertEqual(decks[1]['playing'],rolling_rescue!='shorter-exit-stop')
                    if short_exit_settle:
                        self.assertEqual([script for script,_,_ in sent if script in
                                          ('deck 1 master_tempo on','deck 1 goto_first_beat')],['deck 1 master_tempo on'])
                    if short_exit_adoption:
                        self.assertEqual(operator_edits,[True])
                    self.assertEqual([row['id'] for row in state['order']],['0','1'])
                    if rolling_rescue in ('shorter-exit-foreign','shorter-exit-replaced-after-load',
                                          'shorter-exit-replaced-before-adoption'):
                        self.assertEqual(decks[0]['id'],'operator-cue')
                    if rolling_rescue=='shorter-exit-stop':
                        self.assertEqual(state['phase'],'stopped')
                        self.assertFalse(decks[0]['playing'])
                return
            elif metadata_recheck:
                s.start(rolling_queue=True,entry_cadence=None if ordinary_metadata else [30,60])
                state=s.snapshot()
                if committed_cue:
                    self.assertEqual(loads,[('0',1),('1',2),('2',1)])
                    if committed_seek_during_settle:
                        job, = scan_jobs
                        self.assertTrue(job.assert_fresh)
                        self.assertEqual(state['phase'],'takeover',state['message'])
                        self.assertEqual([row['id'] for row in state['order']],['0','1'])
                        self.assertTrue(decks[1]['playing'])
                        self.assertFalse(decks[0]['playing'])
                        self.assertEqual(sync_sources,[(2,1)])
                        self.assertEqual(settling_seek,['key_lock',(decks[0]['beatPosition'],decks[0]['position'])])
                        return
                    self.assertEqual([row['id'] for row in state['order']],['0','1','2'],state['message'])
                    self.assertTrue(any('native tempo refined' in event['text'] for event in state['events']))
                    if refused_committed_cue:
                        self.assertFalse(scan_jobs)
                        self.assertIsNone(state.get('queuedUpdate'))
                        self.assertTrue(decks[1]['playing'])
                        self.assertEqual(sync_sources,[(2,1)])
                    else:
                        job, = scan_jobs
                        self.assertTrue(job.assert_fresh)
                        self.assertEqual([row['id'] for row in job.tracks],['2'])
                        self.assertEqual([(row['from'],row['to']) for row in state['transitions']],[('0','1'),('1','2')])
                        self.assertTrue(all(row['verified'] for row in state['transitions']))
                        changes = [event for event in state['events'] if event.get('basis')==recovery_basis]
                        self.assertEqual([(row['beatDelta'],row['secondsDelta']) for row in changes],[(.8,.29)])
                    return
                if seek_before_stamp:
                    (cut,beat,position), = unstamped_seek
                    self.assertEqual(len(scan_jobs),1+seek_before_restamp,state['message'])
                    self.assertEqual(state['phase'],'takeover')
                    self.assertEqual([row['id'] for row in state['order']],['0','1'])
                    self.assertEqual((decks[0]['id'],decks[0]['beatPosition'],decks[0]['position']),('2',beat,position))
                    self.assertTrue(decks[1]['playing'])
                    self.assertEqual(sync_sources,[(2,1)])
                    self.assertTrue(all('repeat_stop' in command for command,_,_ in sent[cut:]), sent[cut:])
                    self.assertEqual(sum(event.get('basis')==recovery_basis for event in state['events']),int(seek_before_restamp))
                    self.assertFalse(metadata_declines)
                    return
                if physical_takeover:
                    cut, = physical_claims
                    self.assertEqual(len(scan_jobs),2,state['message'])
                    self.assertEqual(state['phase'],'takeover')
                    self.assertEqual([row['id'] for row in state['order']],['0','1'])
                    self.assertEqual(sync_sources,[(2,1)])
                    self.assertTrue(decks[1]['playing'])
                    self.assertEqual(len(loads),3 if takeover_during_scan else 4)
                    self.assertTrue(all('repeat_stop' in command for command,_,_ in sent[cut:]), sent[cut:])
                    if prepared_seek:
                        self.assertIn('cue',state['message'].lower())
                        self.assertEqual(decks[0]['id'],'2')
                        self.assertGreater(decks[0]['beatPosition'],80)
                    return
                if changed_during_rescan:
                    self.assertEqual(len(scan_jobs),2,state['message'])
                    self.assertEqual(rescan_interruptions,[scan_jobs[1].revision])
                    self.assertTrue(scan_jobs[1].assert_was_remeasuring)
                    self.assertEqual(state['phase'],'takeover')
                    self.assertEqual(state['copilot']['mode'],'off')
                    self.assertEqual([row['id'] for row in state['order']],['0','1'])
                    after = sent[scan_jobs[1].commands_at_interruption:]
                    self.assertTrue(all('repeat_stop' in cmd for cmd,_,_ in after), after)
                    self.assertEqual(decks[0]['id'],'2' if seek_during_rescan else 'operator-cue')
                    self.assertTrue(decks[1]['playing'])
                    self.assertEqual(loads,[('0',1),('1',2),('2',1)])
                    self.assertTrue(any('Your recording was kept' in event.get('reason','')
                                        for event in state['events'] if event['kind']=='takeover'))
                    return
                if missing_during_rescan:
                    self.assertEqual(rescan_interruptions,[scan_jobs[1].revision])
                if metadata_revoked:
                    terminal, = tail_terminal
                    self.assertEqual(len(scan_jobs),1,terminal['message'])
                    self.assertEqual([row['id'] for row in terminal['order']],['0','1'])
                    self.assertEqual(sync_sources,[(2,1)])
                    self.assertEqual(loads,[('0',1),('1',2),('2',1)])
                    self.assertFalse(any(event.get('basis')==recovery_basis for event in terminal['events']))
                    expected_phase = {'metadata-stop':'stopped','metadata-finite':'completed',
                                      'metadata-wrong-deck':'error','cue-wrong-deck':'takeover',
                                      'moved-cue-missing':'error','moved-cue-wrong-deck':'error'}
                    self.assertEqual(terminal['phase'], expected_phase[rolling_rescue])
                    self.assertEqual(decks[1]['playing'],rolling_rescue.endswith('wrong-deck') or moved_cue)
                    if rolling_rescue=='metadata-stop':
                        self.assertEqual(terminal['scopedStop']['status'],'paused')
                    elif rolling_rescue=='metadata-wrong-deck':
                        self.assertIn('cued recording changed', terminal['message'])
                    elif rolling_rescue=='cue-wrong-deck':
                        self.assertTrue(any('cue grid verification' in event.get('reason','')
                                            for event in terminal['events'] if event['kind']=='takeover'))
                        self.assertEqual(terminal['queuedUpdate']['status'],'ready')
                        self.assertEqual(decks[0]['id'],'3')
                    return
                next_id = '3' if metadata_fallback else '2'
                retried = rolling_rescue!='metadata-halftime'
                rescanned = retried and not cue_cadence_changed
                self.assertEqual(len(scan_jobs),1+int(rescanned)+int(metadata_fallback),state['message'])
                self.assertEqual([row['id'] for row in state['order']],['0','1',next_id],state['message'])
                self.assertEqual(state['order'][-1]['bpm'],155 if metadata_fallback or measured_cue else 150)
                self.assertEqual([(row['from'],row['to']) for row in state['transitions']],[('0','1'),('1',next_id)])
                self.assertEqual([cmd for cmd,_,_ in sent if cmd=='deck 1 play'],['deck 1 play'])
                self.assertEqual(loads,[('0',1),('1',2),('2',1)]+[('2',1)]*retried+[('3',1)]*metadata_fallback)
                if metadata_fallback:
                    self.assertEqual(len(metadata_declines),1)
                    self.assertIn('tempo range' if not retried else 'changed again',metadata_declines[0])
                if cue_recheck:
                    changes = [event for event in state['events'] if event.get('basis')==recovery_basis]
                    self.assertEqual([event['gridOffsetBeats'] for event in changes], [8] * (rescanned+metadata_fallback))
                if moved_cue:
                    if rescanned:
                        self.assertTrue(scan_jobs[1].assert_fresh)
                    changes = [event for event in state['events'] if event.get('basis')==recovery_basis]
                    self.assertEqual([(row['beatDelta'],row['secondsDelta']) for row in changes],[(.8,.29)]*(rescanned+metadata_fallback))
                if cue_cadence_changed:
                    self.assertEqual(stale_cue_read[1:], ['returned','kept'])
                return
            elif band_fade:
                if band_release=='spare':
                    with self.assertRaisesRegex(BridgeError,'Another physical deck started'):
                        s.start()
                    self.assertTrue(decks[2]['playing'])
                    self.assertFalse(any(cmd.endswith(' pause') for cmd,_,_ in sent))
                    self.assertEqual(s.state['transitions'],[])
                    return
                if band_release in ('quiet','late'):
                    from hyphy_engine.vdj_mixing import BandReleaseInputUnverified
                    with self.assertRaisesRegex(BandReleaseInputUnverified,'routed signal stayed below'):
                        s.start()
                    self.assertEqual(len(band_release_samples),2 if band_release=='quiet' else 1)
                    if band_release=='quiet':
                        self.assertAlmostEqual(band_release_samples[1]-band_release_samples[0],.05)
                    self.assertTrue(decks[0]['playing'])
                    self.assertFalse(any(cmd.endswith(' pause') for cmd,_,_ in sent))
                    self.assertEqual(sync_sources,[(2,1)])
                    stage = s.state['activeHandoff']['bandFade']
                    self.assertEqual(stage['status'],'held')
                    self.assertEqual(stage['releaseSignalHold']['level'],.007)
                    self.assertLess(stage['releaseSignalHold']['crossfader'],stage['end'])
                    if band_release=='late':
                        self.assertNotIn('releaseSignalRecheck',stage)
                    return
                if band_roster=='replacement':
                    with self.assertRaisesRegex(BridgeError,'incoming recording changed'):
                        s.start()
                    self.assertEqual(band_roster_reads,[True])
                    self.assertEqual(sync_sources,[])
                    self.assertTrue(decks[0]['playing'])
                    self.assertEqual(decks[1]['id'],'2')
                    self.assertFalse(decks[1]['playing'])
                    return
                if band_receipt:
                    expected = {'quiet':'incoming deck was not audible','stream-error':'incoming stream fault',
                                'frozen-clock':'incoming native clock','elapsed-jump':'incoming native clock',
                                'late-sample':'proof expired'}[band_receipt]
                    with self.assertRaisesRegex(BridgeError,expected):
                        s.start()
                    self.assertEqual(band_receipt_changes,[True])
                    self.assertEqual(sync_sources,[(2,1)])
                    self.assertEqual([cmd for cmd,_,_ in sent if cmd.endswith(' pause')],['deck 1 pause'])
                    self.assertEqual(s.state['transitions'],[])
                    self.assertEqual(s.state['activeHandoff']['bandFade']['status'],'held')
                    return
                if band_roster in ('expired','clock-jump'):
                    with self.assertRaisesRegex(BridgeError,'measured Play window expired'):
                        s.start()
                    self.assertTrue(all(deadline is not None for deadline in band_roster_reads))
                    self.assertEqual(len(band_roster_reads),1)
                    self.assertEqual(sync_sources,[])
                    self.assertTrue(decks[0]['playing'])
                    self.assertEqual(s.state['transitions'],[])
                    return
                if band_spare:
                    from hyphy_engine.vdj_mixing import MixerControlChanged
                    expected = 'deck is playing' if band_spare=='before-play' else 'deck started'
                    with self.assertRaisesRegex(MixerControlChanged,expected):
                        s.start()
                    fades = [cmd for cmd,_,_ in sent if "repeat_start_fade 'hyphy_engine_crossfade'" in cmd]
                    self.assertEqual(len(fades),{'before-play':0,'release':1,'endpoint':2,
                                               'release-route':1,'endpoint-route':2,'pause-readback':2}[band_spare])
                    self.assertEqual(sync_sources,[] if band_spare=='before-play' else [(2,1)])
                    self.assertEqual(decks[0]['playing'],band_spare!='pause-readback')
                    self.assertTrue(decks[2 if band_spare=='before-play' else 3]['playing'])
                    self.assertEqual([cmd for cmd,_,_ in sent if cmd.endswith(' pause')],
                                     ['deck 1 pause'] if band_spare=='pause-readback' else [])
                    self.assertEqual(s.state['transitions'],[])
                    if band_spare!='before-play':
                        self.assertEqual(s.state['activeHandoff']['bandFade']['status'],'held')
                    return
                if control=='band-fade-silent':
                    from hyphy_engine.vdj_mixing import MixerControlChanged
                    with self.assertRaisesRegex(MixerControlChanged,'Routed incoming playback was not confirmed'):
                        s.start()
                    fades = [cmd for cmd,_,_ in sent if "repeat_start_fade 'hyphy_engine_crossfade'" in cmd]
                    self.assertEqual(len(fades),1)
                    self.assertIn(' 0.350000 2bt & crossfader',fades[0])
                    self.assertTrue(decks[0]['playing'])
                    self.assertFalse(any(cmd.endswith(' pause') or 'hyphy_engine_out_' in cmd for cmd,_,_ in sent))
                    self.assertEqual(s.state['activeHandoff']['bandFade']['status'],'held')
                    return
                s.start()
            elif changed_preload:
                s.start(rolling_queue=True, entry_cadence=[30,60])
            elif ramp_reserved:
                s.start(entry_cadence=[30])
            else:s.start(resume=control=='resume', rolling_queue=bool(rolling_rescue))
        result=s.snapshot();self.assertEqual(result['phase'],'takeover' if rolling_rescue else 'completed')
        if band_fade:
            transitions = result['transitions']
            self.assertEqual(len(transitions),3)
            for row in transitions:
                self.assertTrue(row['verified'])
                stage = row['bandFade']
                pair = {'outgoingDeck':int(row['from'])%2+1,'incomingDeck':int(row['to'])%2+1,'meter':'signal_level'}
                self.assertEqual(row['samplePair'],pair)
                for sample in row['samples']:
                    self.assertLessEqual(row['at'],sample['sampledAt'])
                    self.assertLessEqual(sample['sampledAt'],row['completedAt'])
                    self.assertGreaterEqual(sample['outgoingBeat'],row['observedStartBeat'])
                self.assertEqual(stage['routedReleaseProof']['meter'],'signal_level')
                self.assertEqual(stage['endpointSignalProof']['meter'],'signal_level')
                self.assertLess(stage['routedReleaseProof']['barErrorBeats'],.2)
                solo = stage['incomingSoloProof']
                self.assertEqual(solo['meter'],'signal_level')
                self.assertEqual(solo['deck'],int(row['to'])%2+1)
                self.assertGreaterEqual(solo['level'],.01)
                self.assertGreater(solo['beatPosition'],row['incomingCueBeat'])
                self.assertAlmostEqual(solo['positionSeconds'],solo['beatPosition']/2)
                self.assertLess(row['completedAt'],stage['outgoingPauseConfirmedAt'])
                self.assertLessEqual(stage['outgoingPauseConfirmedAt'],solo['meterSampledAt'])
                self.assertLessEqual(solo['meterSampledAt'],solo['sampledAt'])
            self.assertEqual([row['bandFade']['hold'] for row in transitions],[.35,.65,.35])
            if band_release=='dip':
                recheck = transitions[0]['bandFade']['releaseSignalRecheck']
                self.assertEqual(recheck['first']['level'],.007)
                self.assertEqual(recheck['first']['status'],'signal-quiet')
                self.assertEqual(recheck['retry']['status'],'verified')
                self.assertAlmostEqual(band_release_samples[1]-band_release_samples[0],.05)
                self.assertEqual(sync_sources,[(2,1),(1,2),(2,1)])
            if band_roster=='slow':
                self.assertEqual(len(band_roster_reads),1)
                self.assertIsNotNone(band_roster_reads[0])
                self.assertEqual(transitions[0]['observedStartBeat'],band_play_beats[0])
                self.assertLessEqual(transitions[0]['observedStartBeat'],transitions[0]['timing']['mixAtBeat']+1)
            if physical_band_layout:
                self.assertEqual(s.decks,deck_rotation.TWO)
                self.assertEqual(sync_sources,[(2,1),(1,2),(2,1)])
                self.assertEqual([cmd for cmd,_,_ in sent if cmd.endswith(' pause')],
                                 ['deck 1 pause','deck 2 pause','deck 1 pause','deck 2 pause'])
            return
        if short_eq:
            transitions=result['transitions']
            self.assertTrue(all('shortBlend' not in row for row in transitions))
            fades=[cmd.rsplit(' & ',1)[0] for cmd,_,_ in sent if "repeat_start_fade 'hyphy_engine_crossfade'" in cmd]
            self.assertEqual(len(fades),6)
            self.assertEqual([cmd.rsplit(' ',1)[1] for cmd in fades],['3bt','2bt']*3)
            self.assertEqual(sync_sources,[(2,1),(1,2),(2,1)])
            self.assertTrue(all(row['verified'] for row in transitions))
            self.assertTrue(all(row['shortFade']['finalDispatchedAt']>row['shortFade']['firstDispatchedAt'] for row in transitions))
            self.assertTrue(all(row['shortFade']['incomingSignalProof']['meter']=='signal_level' for row in transitions))
            self.assertTrue(all(row['shortFade']['endpointSignalProof']['level']>.01 for row in transitions))
            for row in transitions:
                stage = row['shortFade']
                treble = stage['outgoingTreble']
                if control=='short-eq-treble-expired':
                    self.assertEqual(treble,{'status':'unverified'})
                    continue
                self.assertEqual(treble['deck'],row['mixerSamples'][-1]['outgoingDeck'])
                if control=='short-eq-treble-unsettled':
                    self.assertEqual(treble['status'],'above-target')
                    self.assertGreater(treble['value'],.30)
                else:
                    self.assertEqual(treble['status'],'verified')
                    self.assertLessEqual(treble['value'],.30)
                self.assertTrue(.05<treble['crossfader']<.95)
                self.assertGreater(treble['sampledAt'],stage['finalDispatchedAt'])
                self.assertLess(treble['sampledAt'],row['completedAt'])
            if final_meter_case:
                valid = final_meter_case=='verified'
                self.assertEqual([cmd for cmd,_,_ in sent if cmd.endswith(' pause')],
                                 ['deck 1 pause','deck 2 pause','deck 1 pause','deck 2 pause'])
                for row,(incoming,outgoing) in zip(transitions,sync_sources,strict=True):
                    stage = row['shortFade']
                    samples = stage['finalOverlapSamples']
                    self.assertEqual(row['samplePair'],{'outgoingDeck':outgoing,'incomingDeck':incoming,'meter':'signal_level'})
                    outcomes = stage['finalOverlapWindows']
                    self.assertEqual(len(outcomes),2)
                    self.assertEqual(outcomes.count('sampled'),len(samples))
                    if final_meter_case in ('meter-timeout','mixer-bypassed','mixer-bypassed-before-meter'):
                        expected = 'read-deadline' if final_meter_case=='meter-timeout' else 'route-unverified'
                        self.assertEqual(outcomes,[expected,expected])
                    if final_meter_case=='frozen-beat':
                        self.assertIn('position-unverified',outcomes)
                        self.assertLessEqual(len(samples),1,'A frozen clock cannot prove two distinct overlap points.')
                    else:
                        self.assertEqual(len(samples),2 if valid else 0)
                    self.assertLessEqual(row['completedAt']-stage['finalDispatchedAt'],1.08)
                    for sample in samples:
                        self.assertEqual((sample['outgoingDeck'],sample['incomingDeck']),(outgoing,incoming))
                        self.assertEqual((sample['outgoingId'],sample['incomingId']),(row['from'],row['to']))
                        self.assertEqual((sample['meter'],sample['outgoingLevel'],sample['incomingLevel']),
                                         ('signal_level',.024,.08))
                        self.assertTrue(stage['finalDispatchedAt']<sample['sampledAt']<=sample['readCompletedAt']
                                        <row['completedAt'])
                        self.assertTrue(stage['finalStartBeat']<sample['outgoingBeat']<stage['finalStartBeat']+2)
                        self.assertTrue(.05<sample['faderBefore']<.95 and .05<sample['crossfader']<.95)
                    self.assertEqual(samples,sorted(samples,key=lambda sample:sample['outgoingBeat']))
                self.assertEqual(len(final_meter_cutoffs),
                                 {'meter-timeout':6,'mixer-bypassed-before-meter':0}.get(final_meter_case,12))
            if final_runway:
                self.assertEqual(len(final_runway_delay),1)
                receipt = transitions[late_index]['shortFade']
                self.assertGreater(receipt['finalStartBeat']+2,receipt['plannedEndBeat'])
                self.assertLessEqual(receipt['finalStartBeat']+2,receipt['verifiedEndBeat'])
            if control=='short-eq-endpoint-timeout-once':
                self.assertEqual(len(endpoint_attempts),5)  # Two proofs and three ownership checks.
                self.assertEqual([row['shortFade']['endpointReadRetries'] for row in transitions],[1,0,0])
                self.assertEqual([cmd for cmd,_,_ in sent if cmd.endswith(' pause')],
                                 ['deck 1 pause','deck 2 pause','deck 1 pause','deck 2 pause'])
            if endpoint_retry=='transient':
                stage = transitions[0]['shortFade']
                self.assertEqual(stage['endpointReadRetries'],1)
                self.assertEqual(stage['endpointSignalRetry']['first']['level'],.003955803345888853)
                self.assertEqual(stage['endpointSignalProof']['level'],.043)
                self.assertEqual(len(endpoint_meter_reads),2)
                self.assertLess(endpoint_meter_reads[1],stage['finalDispatchedAt']+1.7)
                initial_pause = next(at for cmd,at,_ in sent if cmd=='deck 1 pause')
                self.assertGreaterEqual(initial_pause,endpoint_meter_reads[1])
            if bass_retry:
                self.assertEqual(len(bass_retry_reads),2)
                self.assertAlmostEqual(bass_retry_reads[1]-bass_retry_reads[0],.08)
                proof = transitions[0]['shortFade']['incomingBassRetry']
                self.assertEqual([proof[turn]['level'] for turn in ('first','retry')],[.007,.022])
                self.assertEqual([proof[turn]['status'] for turn in ('first','retry')],['signal-quiet','verified'])
                self.assertLess(proof['retry']['beat'],5)
                ramps = [at for cmd,at,_ in sent if "repeat_start_fade 'hyphy_engine_in_low'" in cmd]
                self.assertEqual(len(ramps),3)
                self.assertGreaterEqual(ramps[0],bass_retry_reads[1])
            elif treble_retry:
                proof = transitions[0]['shortFade']['outgoingTrebleSignalRetry']
                self.assertEqual([proof[turn]['status'] for turn in ('first','retry')],['signal-quiet','verified'])
                self.assertEqual([proof[turn]['meter'] for turn in ('first','retry')],['signal_level']*2)
                self.assertEqual(proof['retry']['level'],.04)
                self.assertLess(proof['retry']['beat'],6)
                self.assertEqual(len(treble_probes),1)
                ramps = [at for cmd,at,_ in sent if "repeat_start_fade 'hyphy_engine_out_high'" in cmd]
                self.assertEqual(len(ramps),3)
                self.assertGreaterEqual(ramps[0],treble_probes[0])
                if treble_retry=='mid-delayed':
                    dispatched, = mid_dispatches
                    self.assertGreater(treble_probes[0]-treble_initial[0],.12)
                    self.assertGreaterEqual(treble_probes[0]+1e-9,dispatched+60/124)
                    self.assertEqual(proof['controlReadback']['incoming']['eq_mid_freq'],.5)
                    self.assertTrue(proof['controlReadbackWithinWindow'])
            elif pre_fader and not lead_retry:
                self.assertIn((2,.004),pre_fader_reads)
                early = transitions[0]['shortFade']['earlyInputProof']
                self.assertEqual((early['clockBasis'],early['step'],early['level'],early['routedLevel']),
                                 ('native-after-meter','out_low',.2,.004))
                self.assertAlmostEqual(early['phaseReadOffsetSeconds'],.01)
                self.assertAlmostEqual(early['phaseErrorBeats'],0)
                self.assertGreater(transitions[0]['shortFade']['endpointSignalProof']['level'],.01)
            return
        if slow_mixer:
            transitions = result['transitions']
            if timed_retry:
                recovered = [row for row in result['events'] if row.get('nextBeat')]
                self.assertEqual(len(recovered),1)
                proof = recovered[0]
                first = transitions[0]
                self.assertEqual(proof['missedBeat'],124)
                self.assertGreater(proof['observedBeat'],125)
                if timed_retry=='once':
                    self.assertEqual(proof['nextBeat'],140)
                self.assertLessEqual(proof['nextBeat'],140)
                self.assertEqual(first['timing']['mixAtBeat'],proof['nextBeat'])
                self.assertEqual(first['timing']['rescheduledFromBeat'],124)
                self.assertEqual(first['timing']['requestedEntryInterval'],30)
                self.assertGreater(first['timing']['plannedEntryInterval'],30)
                self.assertEqual(first['timing']['fadeBeats'],blend)
                self.assertEqual(sent[missed[0]][0],'deck 2 play_sync')
                self.assertEqual(len(missed),1)
                self.assertEqual(sync_sources,[(2,1),(1,2),(2,1)])
                self.assertTrue(all(row['verified'] and
                    0<=row['observedStartBeat']-row['timing']['mixAtBeat']<=1 for row in transitions))
                if loop_fallback:
                    self.assertEqual(len(prepare_started),4)
                    self.assertFalse(any(' loop ' in cmd for cmd,_,_ in sent))
                if timed_retry=='bass-rescope':
                    self.assertEqual(bass_windows, [(124,True,True),(140,False,False)])
                return
            self.assertEqual([row['timing']['mixAtBeat'] for row in transitions],[124,184,124])
            if loop_fallback:
                self.assertEqual(len(prepare_started), 3)
                self.assertTrue(all(start < row['timing']['mixAtBeat'] for start, row in zip(prepare_started, transitions)))
                self.assertEqual([row['incomingLoop']['status'] for row in transitions], ['skipped']*3)
                self.assertFalse(any(' loop ' in command for command, _, _ in sent))
            self.assertTrue(all(row['verified'] and 0<=row['observedStartBeat']-row['timing']['mixAtBeat']<=1
                                for row in transitions))
            entries = [at for cmd,at,_ in sent if cmd.endswith((' play','play_sync'))]
            for (start,end),requested in zip(zip(entries,entries[1:]),(30,60,30)):
                self.assertAlmostEqual(end-start,requested,delta=.5)
            self.assertEqual(sync_sources,[(2,1),(1,2),(2,1)])
            self.assertGreaterEqual(len(mixer_validations),6)
            self.assertFalse(any(row.get('missedBeat') for row in result['events']))
            play_receipts = [(at,deck_state[1 if cmd.startswith('deck 1 ') else 0]['beatPosition'])
                             for cmd,at,deck_state in sent if cmd.endswith(' play_sync')]
            self.assertEqual(play_receipts,[(row['at'],row['observedStartBeat']) for row in transitions])
            self.assertTrue(all(row['playConfirmedAt'] >= row['at'] for row in transitions))
            return
        if ramp_reserved:
            actual=[cmd for cmd,_,_ in sent if cmd.startswith("deck 2 repeat_start_fade 'hyphy_engine_tempo'")]
            self.assertEqual(len(actual),1)
            self.assertIn('44bt & deck 2 pitch',actual[0])
            reservation=next(e for e in result['events'] if e.get('reservedExitBeat'))
            self.assertGreater(reservation['rampStartBeat'],late_ramp_read[0]+2)
            self.assertEqual(reservation['reservedExitBeat'],136)
            handoff=result['transitions'][1]
            self.assertTrue(handoff['verified'])
            self.assertEqual(handoff['timing']['mixAtBeat'],136)
            self.assertEqual(handoff['timing']['fadeBeats'],8)
            if ramp_command:
                self.assertEqual(steered,['hold',ramp_command])
                self.assertEqual(result['copilot']['command']['status'],'confirmed')
                self.assertFalse(result['copilot']['held'])
            else:
                self.assertEqual(handoff['timing']['requestedEntryInterval'],30)
            return
        if ready_priority:
            self.assertEqual(loads,[('0',1),('1',2),('2',1),('3',2)])
            self.assertEqual([(t['from'],t['to']) for t in result['transitions']],[('0','1'),('1','2'),('2','3')])
            continuation = result['transitions'][1]
            self.assertTrue(continuation['verified'])
            self.assertEqual(continuation['timing']['requestedEntryInterval'],30)
            self.assertEqual(continuation['timing']['mixAtBeat'],144)
            selected = next(e for e in result['events'] if e.get('stage')=='rolling-exit-selected')
            self.assertEqual(selected['text'],'Upcoming tracks are ready. Using the verified exit on the playing recording.')
            self.assertEqual(selected['requestedEntryInterval'],30)
            self.assertEqual(selected['mixAtBeat'],144)
            self.assertGreaterEqual(selected['mixAtBeat']-selected['observedBeat'],8)
            self.assertAlmostEqual(continuation['at']-result['transitions'][0]['at'],80*60/155,delta=.3)
            self.assertEqual(before_preload,[('deck-clock',True)])
            self.assertTrue(any(seconds>24 for _,seconds in tail_lookup_budgets))
            self.assertTrue(any(0<seconds<20 for _,seconds in tail_lookup_budgets))
            for beat,seconds in tail_lookup_budgets:
                self.assertLessEqual(seconds,30-(beat-64)*60/155+.001)
            self.assertEqual(result['lastQueueApplication']['queueRevision'],scan_jobs[0].revision)
            return
        if changed_preload:
            self.assertEqual(len(scan_jobs),1)
            self.assertEqual(loads,[('0',1),('1',2),('2',1),('3',1)])
            self.assertEqual([(t['from'],t['to']) for t in result['transitions']],[('0','1'),('1','3')])
            self.assertTrue(all(t['verified'] for t in result['transitions']))
            self.assertEqual(result['lastQueueApplication']['queueRevision'],scan_jobs[0].revision)
            self.assertEqual(result['recordingAvailability'],[])
            roller.return_value.missed.add.assert_called_once_with('2')
            return
        if rolling_rescue == 'missing-end':
            self.assertEqual(len(failed_scan_beat), 1)
            self.assertGreater(failed_scan_beat[0], mix_at)
            self.assertEqual([row['id'] for row in result['order']], ['0','1','3'])
            self.assertEqual(loads, [('0',1),('1',2),('3',1)])
            self.assertEqual([(row['from'], row['to']) for row in result['transitions']], [('0','1'),('1','3')])
            self.assertEqual(result['transitions'][-1]['timing']['basis'], 'measured-continuation-exit')
            self.assertLess(result['transitions'][-1]['timing']['mixAtBeat'], 224)
            return
        if quick_insert:
            self.assertEqual(insertions,['2','3'])
            self.assertEqual(loads,[('0',1),('1',2),('2',1),('3',2)])
            self.assertEqual([(t['from'],t['to']) for t in result['transitions']],[('0','1'),('1','2'),('2','3')])
            self.assertTrue(all(t['timing']['basis']=='native-beat-grid' and t['timing']['fadeBeats']==8
                                for t in result['transitions']))
            self.assertIsNone(result['queuedUpdate'])
            self.assertEqual(result['order'][3]['camelot'],'1A')
            self.assertFalse(any(d['playing'] for d in decks))
            return
        if revise:
            self.assertEqual([t['id'] for t in result['order']],['0','1','3','2'])
            self.assertEqual([(t['from'],t['to']) for t in result['transitions']],[('0','1'),('1','3'),('3','2')])
        self.assertEqual(len(result['transitions']),3,result['message'])
        blends=[16]*3 if control=='skip' else [blend]*3
        fades=[command for command,_,_ in sent if "repeat_start_fade 'hyphy_engine_crossfade'" in command]
        self.assertEqual(len(fades),3)
        self.assertEqual([int(command.split('bt')[0].rsplit(' ',1)[1]) for command in fades],blends)
        self.assertEqual(sync_sources,[(2,1),(3,2),(4,3)] if four else [(2,1),(1,2),(2,1)])
        self.assertFalse(any(command.startswith('mix_now') for command,_,_ in sent))
        if selected_spare:
            self.assertTrue(all(d['beatPosition']==0 and not d['playing'] for d in decks[2:]))
            self.assertFalse(any('deck 3 ' in command or 'deck 4 ' in command for command,_,_ in sent))
        windows=([128,152,136 if rolling_rescue=='grid' else 128] if rolling_rescue else [128,192,128] if late_background else
                 [192,128,128] if control=='hold-go' else [mix_at]*3)
        if control=='early-go':
            timing=result['transitions'][0]['timing']
            self.assertIn(timing['mixAtBeat'],(88,92))
            self.assertEqual(timing['candidateId'],'verified-earlier')
            receipt=result['copilot']['command']['handoffSchedule']
            self.assertEqual(receipt['outcome'],'advanced')
            self.assertEqual(receipt['mixAtBeat'],timing['mixAtBeat'])
            windows[0]=receipt['mixAtBeat']
            start=[state for command,_,state in sent if 'deck 2 play_sync' in command][0]
            self.assertGreaterEqual(start[0]['beatPosition'],windows[0])
            self.assertLess(start[0]['beatPosition'],windows[0]+1)
        self.assertEqual([t['timing']['mixAtBeat'] for t in result['transitions']],windows)
        if late_background:
            self.assertEqual(result['transitions'][1]['timing']['basis'],'measured-continuation-exit')
        if rolling_rescue=='shifted':
            diagnostic, = [event['foregroundPreparation'] for event in result['events']
                           if event.get('stage')=='rolling-exit-selected']
            self.assertEqual(diagnostic['queueRevision'],result['lastQueueApplication']['queueRevision'])
            self.assertEqual(diagnostic['stagesMs']['incomingSetup'],5000)
            self.assertTrue({'retime','deckClockReadback','queueAdoption'}<=diagnostic['stagesMs'].keys())
            self.assertGreaterEqual(diagnostic['totalMs'],5000)
        self.assertTrue(all(t['completedAt']-t['at']>=t['timing']['fadeBeats']*60/(t.get('tempoPlan',{}).get('toBpm',155))-.1 for t in result['transitions']))
        if control=='skip':
            self.assertEqual([t['id'] for t in result['order']],['0','2','1','3'])
            self.assertEqual(loads[:3],[('0',1),('1',2),('2',2)])
        if control in ('resume','handback'):
            self.assertFalse(any(command=='deck 1 play' for command,_,_ in sent))
            self.assertNotIn(('0',1),loads)
            self.assertEqual(result['startedAt'],-10)
        if control=='paused-handback':
            starts=[(command,state) for command,_,state in sent if command=='deck 1 play']
            self.assertEqual(len(starts),1);self.assertEqual(starts[0][1][0]['beatPosition'],80)
            self.assertNotIn(('0',1),loads)
            self.assertEqual(result['startedAt'],-10)
        if bpms:
            self.assertEqual(len([x for x in sent if "repeat_start_fade 'hyphy_engine_tempo'" in x[0]]),3)
            self.assertAlmostEqual(result['telemetry']['decks'][1]['bpm'],bpms[-1],delta=.15)
        if background:self.assertEqual([t['id'] for t in result['order']],['0','1','2','3'])
        if seconds==30 and not bpms and not control and not late_background:
            for a,b in zip(result['transitions'],result['transitions'][1:]):
                self.assertAlmostEqual(b['at']-a['at'],64*60/155,delta=.3)
        self.assertTrue(all(t['timing']['basis'] in ('measured-audio-candidate','operator-steered-measured-exit',
                                                  'measured-continuation-exit') for t in result['transitions']))
        self.assertEqual(sum(d['playing'] for d in decks),1 if rolling_rescue else 0)
        if four:
            # Each record is loaded once, on the next deck round; each blend
            # fades to the incoming deck's side and stays inside its pair.
            self.assertEqual(loads,[('0',1),('1',2),('2',3),('3',4)])
            self.assertEqual([command.split()[-4] for command in fades],['1.000000','0.000000','1.000000'])
            self.assertEqual([command.split()[1] for command in fades],['1','2','3'])
            pauses=[command for command,_,_ in sent if command.endswith(' pause')]
            self.assertEqual(pauses,['deck 1 pause','deck 2 pause','deck 3 pause','deck 4 pause'])
            for (a,b),first,last in zip(((1,2),(2,3),(3,4)),fades,fades[1:]+[None]):
                begin=next(i for i,(command,_,_) in enumerate(sent) if command==first)
                end=next((i for i,(command,_,_) in enumerate(sent) if command==f'deck {a} pause'),len(sent))
                inside=[command for command,_,_ in sent[begin:end]]
                outside=[n for n in (1,2,3,4) if n not in (a,b)]
                self.assertFalse(any(f'deck {n} ' in command for n in outside for command in inside),(a,b))
            self.assertEqual(result['deckRotation'],[1,2,3,4])
            # A finished record leaves its deck empty for track preparation.
            self.assertEqual([command for command,_,_ in sent if command.endswith(' unload')],
                             [f'deck {n} play ? nothing : deck {n} unload' for n in (1,2,3)])
            self.assertEqual(controls[3]['level'],1);self.assertEqual(controls[4]['filter'],.5)
        observed=reads
        if control=='paused-handback':
            playing_at=next(at for command,at,_ in sent if command=='deck 1 play')
            observed=[at for at in reads if at>=playing_at]
        self.assertLess(max(b-a for a,b in zip(observed,observed[1:])),1)
        self.assertEqual(controls[1]['eq_low_freq'],.5)
        self.assertEqual(controls[2]['eq_low_freq'],.5)
        for index,transition in enumerate(result['transitions']):
            fallback=control=='stems-drop' and index==0
            self.assertEqual(transition['recipe']['leadControl'],'frequency-eq' if fallback else 'stems')
            for sample in transition['mixerSamples']:
                for lead in ('eq_mid_freq',) if fallback else ('stem Vocal','stem Instru'):
                    self.assertFalse(sample['outgoing'][lead]>.03 and sample['incoming'][lead]>.03)
        for deck in (1,2):
            self.assertEqual(controls[deck]['stem Vocal'],.5)
            self.assertEqual(controls[deck]['stem Instru'],.5)
        self.assertTrue(all(t['mixerSamples'] for t in result['transitions']))

    def test_prepare_refines_small_tempo_change_and_matches_after_seek(self):
        s=DJSession(threading.Lock());source={'id':'a','title':'Fixture','bpm':162.5,'camelot':'2A','engine':{'selection_id':'fixture'}}
        s.update(order=[source],excerptBars=16);sent=[]
        def match(c,t,d,b):sent.append('MATCH')
        with patch.object(s,'analyze_deck',return_value={**source,'bpm':163.0}),patch.object(s,'send',side_effect=lambda c,v:sent.append(v)),patch.object(s,'sleep'),patch.object(s,'match_tempo',side_effect=match):
            s.prepare_deck(None,source,1,155)
        self.assertEqual(sent[-2:],["deck 1 goto +64",'MATCH'])
        self.assertEqual(s.snapshot()['order'][0]['bpm'],163)
        self.assertFalse(any(' play' in c for c in sent))

    def test_foreground_setup_diagnostics_separate_nested_load_from_cue_and_pitch(self):
        from hyphy_engine.vdj_session import _ForegroundPreparationTiming

        session = DJSession(threading.Lock())
        source = {'id':'a','title':'Fixture','bpm':120,'camelot':'2A'}
        clock = [10.]

        def wait(seconds):
            clock[0] += seconds

        def analyze(*args):
            with session.first_successor_load_span('exact-load-readback',1):
                wait(2)
            with session.first_successor_load_span('extended-load-readback',1):
                wait(3)
            wait(.5)  # Native metadata settling outside loader readbacks.
            return source

        with (patch('hyphy_engine.vdj_session.time.monotonic',side_effect=lambda:clock[0]),
              patch.object(session,'analyze_deck',side_effect=analyze),
              patch.object(session,'send') as sent, patch.object(session,'sleep',side_effect=wait),
              patch.object(session,'match_tempo',side_effect=lambda *args:wait(.85)) as match):
            timing = _ForegroundPreparationTiming()
            timing.revision = 'fixture-revision'
            session._preparation_authority.foreground_timing = timing
            with timing.span('incomingSetup'):
                session.prepare_deck(None,source,1,120)
            match.assert_called_once_with(None,source,1,120)
            receipt = timing.receipt()
        self.assertEqual(receipt,{'queueRevision':'fixture-revision','totalMs':6500,
            'stagesMs':{'incomingAnalysis':5500,'cuePitch':1000,'incomingSetup':6500},
            'loadSubstagesMs':{'exact-load-readback':2000,'extended-load-readback':3000}})
        self.assertFalse(any('play' in call.args[1] for call in sent.call_args_list))

    def test_large_tempo_or_key_change_still_requires_replanning(self):
        s=DJSession(threading.Lock());source={'id':'a','title':'Fixture','bpm':162.5,'camelot':'2A'}
        for actual in ({**source,'bpm':170},{**source,'camelot':'9B'}):
            with self.subTest(actual=actual),patch.object(s,'analyze_deck',return_value=actual),patch.object(s,'send') as send:
                with self.assertRaises(BridgeError):s.prepare_deck(None,source,1,155)
                send.assert_not_called()

    def test_tempo_alignment_checks_identity_pause_and_pitch_bound(self):
        s=DJSession(threading.Lock());path='fixture';track={'engine':{'selection_id':identity(path)}}
        readings={'deck 1 play':False,'deck 1 get_filepath':path,'deck 1 get_bpm absolute':163,'deck 1 get_bpm':155,'deck 1 is_fluid':False}
        with patch.object(s,'q',side_effect=lambda c,v,k=None:readings[v]),patch.object(s,'sleep'),patch.object(s,'send') as send:
            s.match_tempo(None,track,1,155)
            send.assert_called_once_with(None,'deck 1 pitch 95.092025%')
            for field,value in [('deck 1 play',True),('deck 1 get_filepath','different'),('deck 1 get_bpm absolute',180)]:
                before=readings[field];readings[field]=value;send.reset_mock()
                with self.assertRaises(BridgeError):s.match_tempo(None,track,1,155)
                send.assert_not_called();readings[field]=before

    def test_fluid_grid_stabilizes_before_pitch_without_starting_audio(self):
        s=DJSession(threading.Lock());path='fixture';track={'engine':{'selection_id':identity(path)}}
        readings={'deck 1 play':False,'deck 1 get_filepath':path,'deck 1 get_bpm absolute':163,'deck 1 get_bpm':155,'deck 1 is_fluid':True,'deck 1 bpm_stabilizer':False};sent=[]
        def send(c,script):
            sent.append(script)
            if script=='deck 1 bpm_stabilizer on':readings['deck 1 bpm_stabilizer']=True
        with patch.object(s,'q',side_effect=lambda c,v,k=None:readings[v]),patch.object(s,'sleep'),patch.object(s,'send',side_effect=send):
            s.match_tempo(None,track,1,155)
        self.assertEqual(sent,['deck 1 bpm_stabilizer on','deck 1 pitch 95.092025%'])

    def test_tempo_confirmation_survives_one_matching_sample_then_native_grid_refinement(self):
        s=DJSession(threading.Lock());path='fixture';track={'engine':{'selection_id':identity(path)}}
        sent=[];native=[128.332857];tempo=[127.000885];reads=[0]
        def query(c,script,kind=None):
            if script=='deck 2 get_bpm':
                reads[0]+=1
                if reads[0]==2:native[0]=127.999229;tempo[0]=126.671577
                return tempo[0]
            return {'deck 2 play':False,'deck 2 get_filepath':path,'deck 2 get_bpm absolute':native[0],
                    'deck 2 is_fluid':False}[script]
        def send(c,script):
            sent.append(script)
            if len(sent)==2:tempo[0]=127.000885
        with patch.object(s,'q',side_effect=query),patch.object(s,'sleep'),patch.object(s,'send',side_effect=send):
            s.match_tempo(None,track,2,127.000885)
        self.assertEqual(len(sent),2)
        self.assertTrue(all(command.startswith('deck 2 pitch ') for command in sent))
        self.assertGreaterEqual(reads[0],6)
        self.assertTrue(s.snapshot()['events'][-1]['gridRefined'])

    def test_tempo_confirmation_rechecks_identity_before_refinement(self):
        s=DJSession(threading.Lock());path='fixture';track={'engine':{'selection_id':identity(path)}}
        sent=[]
        def query(c,script,kind=None):
            return {'deck 2 play':bool(sent),'deck 2 get_filepath':path,'deck 2 get_bpm absolute':128,
                    'deck 2 is_fluid':False}[script]
        with patch.object(s,'q',side_effect=query),patch.object(s,'sleep'),patch.object(s,'send',side_effect=lambda c,v:sent.append(v)):
            with self.assertRaisesRegex(BridgeError,'Incoming deck changed'):s.match_tempo(None,track,2,127)
        self.assertEqual(len(sent),1)

    def test_half_time_analysis_changes_grid_without_starting_or_pitching_audio(self):
        s=DJSession(threading.Lock());path='fixture-track';source={'id':'a','title':'Fixture','bpm':165,'camelot':'11A','engine':{'selection_id':identity(path)}}
        s.update(candidates=[source]);bpm=[86.0];sent=[]
        def query(client,script,kind=None):
            return {'deck 1 loaded':True,'deck 1 play':False,'deck 1 get_filepath':path,'deck 1 get_bpm absolute':bpm[0],
                    'deck 1 get_key':'F#m','deck 1 get_firstbeat':9000}[script]
        def send(client,script):
            sent.append(script)
            if 'set_bpm' in script:bpm[0]=172
        with patch.object(s,'q',side_effect=query),patch.object(s,'send',side_effect=send),patch.object(s,'sleep'):
            actual=s.analyze_deck(None,source,1)
        self.assertEqual(actual['bpm'],172)
        self.assertTrue(actual['engineChecked'])
        self.assertFalse(any(' play' in c or ' pitch' in c for c in sent))

    def test_negative_first_grid_anchor_is_valid_without_a_negative_audio_seek(self):
        s=DJSession(threading.Lock());path='free-your-mind';source={'id':'a','title':'Fixture','bpm':128,'camelot':'12A','engine':{'selection_id':identity(path)}}
        s.update(candidates=[source]);sent=[]
        readings={'deck 1 loaded':True,'deck 1 play':False,'deck 1 get_filepath':path,'deck 1 get_bpm absolute':128,
                  'deck 1 get_key':'C#m','deck 1 get_firstbeat':-2.494}
        with patch.object(s,'q',side_effect=lambda c,v,k=None:readings[v]),patch.object(s,'send',side_effect=lambda c,v:sent.append(v)),patch.object(s,'sleep'):
            actual=s.analyze_deck(None,source,1)
        self.assertEqual(actual['bpm'],128);self.assertTrue(actual['engineChecked'])
        self.assertEqual(sent,['deck 1 master_tempo on','deck 1 goto_first_beat'])

    def test_changed_preparation_returns_to_planner_without_playback(self):
        s=DJSession(threading.Lock());pool=tracks()[:2];s.update(candidates=pool,order=pool)
        class Peer:
            def status(self):return {'automix':False,'decks':[{'playing':False},{'playing':False}]}
        sent=[]
        with patch.object(s,'_launch',side_effect=lambda fn,phase:fn(Peer())),patch.object(s,'analyze_deck',side_effect=lambda c,t,d:{**t,'bpm':t['bpm']+1,'camelot':None}),patch.object(s,'q',return_value=False),patch.object(s,'send',side_effect=lambda c,x:sent.append(x)),patch.object(s,'sleep'):
            s.prepare()
        self.assertEqual(s.snapshot()['phase'],'catalog-ready')
        self.assertFalse(any(' play' in c for c in sent))

    def test_multi_search_is_bounded_and_deduplicated(self):
        self.assertEqual(search_terms('Goldie; Photek; LTJ Bukem; Goldie'), ['Goldie','Photek','LTJ Bukem'])
        for value in ('a;b;c;d;e', ' ; ; ', 'a" & play'):
            with self.assertRaises(ValueError): search_terms(value)

    def test_different_remixes_are_distinct(self):
        self.assertNotEqual(song_identity({'title':'Same','metadata':{'remix':'Original'}}),
                            song_identity({'title':'Same','metadata':{'remix':'Remix'}}))

    def test_rejects_stale_duplicate_and_excessive_tempo_order(self):
        for ids in (['a','a'],['a','missing'],['a','c'],['a']):
            with self.subTest(ids=ids),self.assertRaises(ValueError):
                validate_order(ids,tracks())
        self.assertEqual([t['id'] for t in validate_order(['b','a'],tracks())],['b','a'])

    def test_measured_queue_rejects_tracks_beyond_native_scan_limit(self):
        catalog=tracks()
        catalog[0]['duration']=3374.95
        with self.assertRaisesRegex(ValueError,'measured-mix scan limit'):
            validate_order(['a','b'],catalog)

    def test_plan_does_not_send_engine_commands_and_preserves_catalog(self):
        s=DJSession(threading.Lock());s.update(candidates=tracks(),phase='catalog-ready')
        result=s.plan(['a','b'],20,16)
        self.assertEqual(result['phase'],'ready')
        self.assertEqual(result['secondsPerTrack'],20)
        self.assertEqual(len(s.snapshot()['candidates']),3)
        self.assertFalse(s.control_lock.locked())
        for seconds in (float('nan'),14,301,True):
            with self.assertRaises(ValueError):s.plan(['a','b'],seconds)

    def test_session_snapshot_cannot_mutate_runtime(self):
        s=DJSession(threading.Lock());s.update(candidates=tracks())
        snapshot=s.snapshot();snapshot['candidates'][0]['bpm']=999
        self.assertEqual(s.snapshot()['candidates'][0]['bpm'],120)

    def test_busy_engine_rejects_worker_without_queuing(self):
        lock=threading.Lock();lock.acquire();s=DJSession(lock)
        with self.assertRaises(ValueError):s.discover('test')
        self.assertFalse(s.active)
        self.assertIsNone(s.worker)
        lock.release()

    def test_cancel_prevents_the_next_command(self):
        s=DJSession(threading.Lock());s.cancel.set()
        with self.assertRaises(Exception):s.send(None,'mix_now 8bt')

    def test_program_uses_engine_clock_and_expires(self):
        s=DJSession(threading.Lock())
        deck={'id':'a','playing':True,'bpm':120,'beatPosition':20}
        s.update(order=tracks(),telemetry={'decks':[deck,deck], 'crossfader':0,'sampledAt':100})
        with patch('hyphy_engine.vdj_session.time.time',return_value=101):
            p=s.program();self.assertTrue(p['connected']);self.assertTrue(p['playing']);self.assertEqual(p['clock']['beatPosition'],20)
        with patch('hyphy_engine.vdj_session.time.time',return_value=104):
            p=s.program();self.assertFalse(p['connected']);self.assertFalse(p['playing'])

    def test_240_record_program_summary_keeps_current_clock_without_full_timeline(self):
        session = DJSession(threading.Lock())
        order = [{'id': str(i), 'title': f'Recording {i}', 'bpm': 120} for i in range(240)]
        ready_index = 237
        playing, following = order[ready_index:ready_index+2]
        energy = {'coverage': 1, 'contour': [[0, .5, -18]]}
        detailed = {'segments': [{'trackId': t['id'], 'contour': [[12, .5, -22]]}
                                 for t in (playing, following)]}
        session.state.update(order=order, index=ready_index, active=True, phase='playing',
            startedAt=12, timing={'mixAtBeat': 175},
            analysis={'tracks': [{'id': t['id'], 'duration': 220, 'energyMap': energy} for t in order]},
            executionPlan={'applied': True, 'selections': [{'trackId': t['id'], 'exitBeat': 200} for t in order]},
            transitions=[{'mixerSamples': [{'beat': i} for i in range(48)]} for _ in range(ready_index)],
            telemetry={'sampledAt': 100, 'crossfader': 0, 'decks': [
                {'id': playing['id'], 'playing': True, 'bpm': 120, 'beatPosition': 125, 'position': 62.5},
                {'id': following['id'], 'playing': False, 'bpm': 120, 'beatPosition': 40}]})
        with patch('hyphy_engine.vdj_session.time.time', return_value=101), \
                patch('hyphy_engine.vdj_session.set_timeline', return_value=detailed) as timeline:
            expected = session.program()
            with patch.object(session, 'snapshot', side_effect=AssertionError('History was copied.')):
                summary = session.program(summary=True)

        timeline.assert_called_once()
        self.assertEqual(expected['setTimeline'], detailed)
        self.assertEqual(summary, {**expected, 'setTimeline': None})
        self.assertEqual(summary['transitionInSeconds'], 25)
        self.assertEqual(summary['nextTrack'], following)
        self.assertEqual(summary['energyMap'], energy)
        self.assertEqual(len(summary['library']), 240)
        summary['energyMap']['contour'].clear()
        self.assertTrue(energy['contour'])

    def test_idle_copilot_does_not_copy_history_at_the_playback_clock(self):
        session = DJSession(threading.Lock())
        with patch.object(session, 'snapshot', side_effect=AssertionError('History was copied.')):
            self.assertIsNone(session.service_copilot(None, {}, 2, None, 120, {}))

    def test_program_countdown_follows_go_without_applying_old_window_to_incoming(self):
        s=DJSession(threading.Lock())
        decks=[{'id':'a','playing':True,'bpm':120,'beatPosition':100},
               {'id':'b','playing':False,'bpm':120,'beatPosition':40}]
        s.update(order=tracks(),active=True,phase='playing',index=0,timing={'mixAtBeat':120},
                 executionPlan={'applied':True,'selections':[{'trackId':'a','exitBeat':160},{'trackId':'b','exitBeat':180}]},
                 telemetry={'decks':decks,'crossfader':0,'sampledAt':100})
        with patch('hyphy_engine.vdj_session.time.time',return_value=101):
            self.assertEqual(s.program()['transitionInSeconds'],10)
            decks[1]['playing']=True
            s.update(phase='mixing',telemetry={'decks':decks,'crossfader':.75,'sampledAt':100})
            self.assertEqual(s.program()['current'],'b')
            self.assertEqual(s.program()['transitionInSeconds'],70)

    def test_completed_program_does_not_switch_tracks_when_only_crossfader_moves(self):
        s=DJSession(threading.Lock())
        decks=[{'id':'a','playing':False,'loaded':True},{'id':'b','playing':False,'loaded':True}]
        s.update(order=tracks()[:2],index=1,phase='completed',telemetry={'decks':decks,'crossfader':0,'sampledAt':100})
        with patch('hyphy_engine.vdj_session.time.time',return_value=101):
            p=s.program();self.assertEqual(p['current'],'b');self.assertIsNone(p['nextTrack']);self.assertFalse(p['playing'])
            decks[0]['id']='manual-recording'
            s.update(telemetry={'decks':decks,'crossfader':0,'sampledAt':100})
            self.assertEqual(s.program()['current'],'manual-recording')

    def test_transient_load_read_timeout_recovers_without_second_load(self):
        peer=CatalogPeer();original=peer.query;failed=False
        def query(script,kind=None):
            nonlocal failed
            if peer.sent and not failed:
                failed=True;raise BridgeError('Stream is still preparing')
            return original(script,kind)
        with patch.object(peer,'query',side_effect=query),patch('hyphy_engine.vdj_catalog.time.sleep'):
            result=load_selected(peer,2,**peer.options())
        self.assertTrue(result['verified']);self.assertEqual(len(peer.sent),1)
        self.assertNotIn(' play',peer.sent[0].split(' : ')[-1])

    def test_rejected_foreground_load_is_recoverable_only_for_the_paused_empty_or_exact_deck(self):
        session = DJSession(threading.Lock())
        session.folder = {'id':'catalog'}
        track = {'engine':{'selection_id':identity('exact')}}
        client = Mock()
        for playing, loaded, position, expected in (
                (False,False,'',NativeStreamRejected), (False,True,'exact',NativeStreamRejected),
                (False,True,'another',BridgeError), (True,False,'',BridgeError)):
            with self.subTest(playing=playing,loaded=loaded,position=position):
                readings = {'deck 2 play':playing,'deck 2 loaded':loaded,
                            'deck 2 get_filepath':position,'deck 2 deck_has_error':True}
                client.query.side_effect = lambda script, kind=None: readings[script]
                with patch.object(session,'locate_for_load',return_value=None),patch.object(session,'wait_observed'), \
                        patch('hyphy_engine.vdj_catalog.load_selected',return_value={'sent':True,'verified':False}) as load:
                    with self.assertRaises(expected) as result:
                        session.load(client,track,2)
                self.assertIs(type(result.exception),expected)
                load.assert_called_once()

    def test_nonfinite_engine_measurements_are_not_live_values(self):
        for value in (float('nan'),float('inf'),True,'',-1):
            with self.assertRaises(BridgeError):number(value,0,1)

if __name__=='__main__':unittest.main()
