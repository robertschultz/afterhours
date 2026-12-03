"""Real planning with simulated native I/O; never touches live decks."""
from contextlib import contextmanager, nullcontext
import copy
import os
import queue
import threading
import time
import unittest
from unittest.mock import Mock,patch
from hyphy_engine import ai_mix, copilot_commands, dj_agent
from hyphy_engine import cue_planner
from hyphy_engine.background_analysis import BackgroundAnalysis
from hyphy_engine.dj_bridge import BridgeDeadlineReached, BridgeError
from hyphy_engine.playback import PlaybackReadTimeout
from hyphy_engine.native_recording import ExactRecording
from hyphy_engine.opening_playback import (
    OpeningHandoffHeld, confirm_started, measured_plan, prepare_rolling_opener, start_and_prepare, start_manual_and_prepare,
    timed_opening_window,
)
from hyphy_engine.rolling_queue import RollingQueue, timed_catalog_scope
from hyphy_engine.vdj_discovery import CatalogSearch
from test_analysis_cleanup import CleanupPeer
from test_cue_planner import fixture
from hyphy_engine.vdj_catalog import identity
from hyphy_engine.virtualdj_playback import VirtualDJConnection
from hyphy_engine.vdj_session import Cancelled,DJSession,TrackMetadataChanged


class OpeningTests(unittest.TestCase):
    def test_manual_cadence_anchors_to_the_confirmed_program_clock(self):
        session=DJSession(threading.Lock())
        self.addCleanup(session.crate.close)
        order=[{'id':'opener','title':'Requested opener'}]
        session.folder={'id':identity('beatport:'),'name':'Beatport'}
        session.restore_lead_mode('off')
        session.update(active=True,order=order,phase='loading')
        session.mixer=Mock(baselines={2:{'level':.7}})
        old={'deck':1,'id':'old','title':'Previously heard','artist':'Manual artist','playing':False}
        reading={'sampledAt':102.4,'decks':[old,
            {'deck':2,'id':'opener','playing':True,'beatPosition':8.2,'position':4.35,'bpm':120}]}
        startup={'id':'manual-fixture','requestedAt':95}
        rolling=Mock()
        with (patch('hyphy_engine.manual_opening.replace',return_value=(reading,2,0,0)),
              patch('hyphy_engine.opening_playback.prepare_rolling_opener') as prepare):
            start_manual_and_prepare(session,object(),order,startup,session.snapshot(),{'deck':1},lambda:None,rolling)
        self.assertEqual((session.state['startedAt'],startup['entryBeat'],startup['entrySeconds']), (102.4,8.2,4.35))
        self.assertEqual(prepare.call_args.args[3]['entryBeat'],8.2)
        self.assertEqual(session.active_deck,2)
        rolling.remember_manual_program.assert_called_once_with(old)

    def setup_session(self):
        _,report,_=fixture(3)
        order=copy.deepcopy(report['tracks'])
        for i,t in enumerate(order):t['engine']={'selection_id':identity(str(i))}
        s=DJSession(threading.Lock());s.update(order=order,candidates=order,phase='ready')
        playing=[False];trace=[];beat=[0.]
        def telemetry(client):
            value={'decks':[{'deck':1,'id':'0','playing':playing[0],'bpm':155,
                            'beatPosition':beat[0],'position':beat[0]*60/155},
                           {'deck':2,'id':None if 'prepare-next' not in trace else '1','playing':False}],
                   'crossfader':0}
            s.update(telemetry=value);return value
        def send(client,script):
            trace.append(script)
            if script=='deck 1 play':playing[0]=True;beat[0]=1
        def q(client,script,kind=None):
            return {'deck 1 loaded':True,'deck 1 get_filepath':'0','deck 1 deck_has_error':False,
                    'deck 1 play':playing[0],'deck 2 play':False,'deck 1 get_bpm absolute':155,
                    'deck 1 get_time total absolute':400000}[script]
        s.send=send;s.q=q;s.telemetry=telemetry;s.sleep=lambda _:None;s.match_tempo=Mock()
        s.prepare_deck=Mock(side_effect=lambda *a,**k:trace.append('prepare-next'))
        return s,report,trace,playing,beat

    def forrest_opening(self, *, discover=False, protected=None, retained_tail=False):
        _, report, _=fixture(5 if retained_tail else 4)
        title_artist=(('LEMONADE','Forrest Frank'),('Oceans','Hillsong UNITED'),
                      ('UP!','Forrest Frank'),('Other style','Fixture DJ'),('joy.','Forrest Frank'))
        genre=('Christian','Christian & Gospel','Contemporary Christian','Tech House','Christian')
        live_bpm=(117.9985,123.0063,120.0,118.1,118.1)
        folder_id=identity('fixture-catalog')
        locators=('0','1','netsearch://bp123789','3','4')
        for row,(title,artist),style,bpm,locator in zip(report['tracks'],title_artist,genre,live_bpm,locators):
            row.update(id='virtualdj:'+identity(locator),title=title,artist=artist,genre=style,bpm=bpm,
                       engine={'selection_id':identity(locator),'folder_id':folder_id})
        opener=report['tracks'][0]
        early=opener['cueCandidates'][0]
        early.update(entryBeat=0,exitBeat=60,endBeat=76,entrySeconds=0,
                     introEndSeconds=16*60/live_bpm[0],exitSeconds=60*60/live_bpm[0],
                     endSeconds=76*60/live_bpm[0])
        late=copy.deepcopy(early)
        late.update(id='later-verified-exit',exitBeat=188,endBeat=204,
                    exitSeconds=188*60/live_bpm[0],endSeconds=204*60/live_bpm[0])
        opener['cueCandidates'].append(late)
        chosen=copy.deepcopy(report['tracks'][:2 if discover else 5 if retained_tail else 3])
        chosen[1]['bpm']=120  # Catalog estimate passes at ±2%, then exact native scan reports 123.0063.
        s=DJSession(threading.Lock())
        s.folder={'id':folder_id,'name':'Catalog fixture'}
        s.update(candidates=chosen)
        s.plan([row['id'] for row in chosen],max_tempo_shift=2,
               source='operator' if protected=='operator' else 'planner')
        if protected=='pin':
            s.set_pins([chosen[1]['id']])
        trace=[];playing=[False];prepared=[];ready=threading.Event()

        def telemetry(_client):
            beat=1.0 if playing[0] else 0.0
            value={'decks':[{'deck':1,'id':opener['id'],'playing':playing[0],'bpm':live_bpm[0],
                            'beatPosition':beat,'position':beat*60/live_bpm[0]},
                           {'deck':2,'id':prepared[-1] if prepared else None,'playing':False,
                            'bpm':live_bpm[0],'beatPosition':64}],
                   'crossfader':0}
            s.update(telemetry=value)
            return value

        def send(_client,script):
            trace.append(script)
            if script=='deck 1 play':playing[0]=True
            if 'deck 1 pause' in script:playing[0]=False

        def read(_client,script,kind=None):
            return {'deck 1 loaded':True,'deck 1 get_filepath':'0','deck 1 deck_has_error':False,
                    'deck 1 play':playing[0],'deck 2 play':False,'deck 1 get_bpm absolute':live_bpm[0],
                    'deck 3 play':protected=='spare-playing' or (protected=='late-spare-playing' and bool(prepared)),
                    'deck 4 play':False,
                    'deck 1 get_time total absolute':400000}[script]

        class Peer:
            def status(self):return {'automix':False,'decks':[{'playing':playing[0]},{'playing':False}]}
            def query(self,script,kind=None):return read(self,script,kind)
            def send(self,script):return send(self,script)

        peer=Peer()
        s.connect=lambda **kwargs:nullcontext(peer)
        s.q=read;s.send=send;s.telemetry=telemetry
        s.prepare_deck=Mock(side_effect=lambda _client,row,*args,**kwargs:prepared.append(row['id']))

        if discover:
            catalog=Mock(settle_seconds=0)
            cursor=[0]
            else_genre,compatible=report['tracks'][3],report['tracks'][2]
            def search(client,term,*,send):
                self.assertIs(client,peer)
                self.assertIs(threading.current_thread(),s.worker)
                self.assertTrue(playing[0])
                trace.append('search:'+term)
            def selected(*_args):
                row=(else_genre,compatible)[min(cursor[0],1)]
                return {'id':row['id'],'artist':row['artist'],'metadata':copy.deepcopy(row)}
            def reset(*_args,**_kwargs):
                cursor[0]=0
            def advance(*_args,**_kwargs):
                cursor[0]+=1
            catalog.search.side_effect=search
            catalog.selected.side_effect=selected
            catalog.reset.side_effect=reset
            catalog.advance.side_effect=advance
            catalog.folder.return_value=s.folder
            s.catalog=catalog

        def analysis(_session,_revision,tracks,_cache):
            self.assertIs(threading.current_thread(),s.worker)
            self.assertTrue(playing[0])
            expected=[row['id'] for row in tracks]
            trace.append('measure:'+tracks[-1]['title'])
            if protected=='late-pin':
                if tracks[1]['title']=='UP!':
                    s.set_pins([chosen[1]['id']])
            return Mock(done=True,error=None,cache={},result=[copy.deepcopy(row) for row in report['tracks'] if row['id'] in expected],
                        snapshot=Mock(return_value={'message':'Checked','status':'ready'}))

        def arm(*_args,**_kwargs):
            ready.set()
            s.sleep(5)

        self.addCleanup(lambda:(s.stop(),s.worker.join(2)) if s.worker and s.active else None)
        return s,report,trace,prepared,analysis,arm,ready

    def test_opening_reuses_healthy_spare_after_a_typed_read_failure(self):
        for signature, revoke in (
            ('filepath', None), ('firstbeat', None),
            ('filepath', 'direction'), ('filepath', 'takeover'),
            ('filepath', 'unsafe-spare'), ('filepath', 'opener'), ('firstbeat', 'stop'),
            ('filepath', 'last-dispatch'),
        ):
            with self.subTest(signature=signature, revoke=revoke):
                s, report, trace, prepared, _, _, _ = self.forrest_opening()
                ids = [row['id'] for row in report['tracks']]
                peer = CleanupPeer()
                peer.values.update({'deck 4 get_effect_name 1': 'Flanger'})
                original_q = s.q
                original_telemetry = s.telemetry
                opening_beat = 0
                dispatched = []
                reached_dispatch_boundary = []
                paused_failure = False
                requested_change = False

                def q(client, script, kind=None):
                    if script.startswith(('deck 3 ', 'deck 4 ')):
                        return peer.query(script, kind)
                    return original_q(client, script, kind)

                def telemetry(client):
                    nonlocal opening_beat
                    result = original_telemetry(client)
                    if result['decks'][0]['playing']:
                        opening_beat += .02
                        result['decks'][0].update(beatPosition=opening_beat,position=opening_beat*60/117.9985)
                    if paused_failure and revoke == 'opener':
                        result['decks'][0]['id'] = 'operator-recording'
                    return result

                def child(session, revision, tracks, cache, *, deck):
                    job = BackgroundAnalysis(session, revision, tracks, cache, deck=deck)
                    track = tracks[0]
                    expected = track['engine']['selection_id']
                    locator = {ids[0]: '0', ids[1]: '1', ids[2]: 'netsearch://bp123789'}[track['id']]
                    slices = 0

                    def step(client, _remaining):
                        nonlocal slices, paused_failure, requested_change
                        slices += 1
                        if slices == 1:
                            job.acquire(client)
                            job.thread = Mock()
                            response = queue.Queue()
                            job.pending.put(('load', '', {'track': track, 'browserEpoch': job.browser_epoch,
                                                          'folderId': s.folder['id']}, response))
                            BackgroundAnalysis.step(job, client, _remaining)
                            load_result = response.get_nowait()
                            if isinstance(load_result, Exception):
                                self.assertEqual(job.load_dispatches, 0)
                                self.assertIsNone(job.requested_load)
                                job.error, job.done = str(load_result), True
                                return
                            self.assertEqual(job.requested_load, expected)
                            self.assertEqual(job.load_dispatches, 1)
                            dispatched.append((deck,track['id']))
                            peer.values.update({f'deck {deck} loaded': True, f'deck {deck} get_filepath': locator})
                            if deck != 4 or signature == 'firstbeat':job.loaded = expected
                            return
                        if deck == 4:
                            paused_failure = True
                            job.opening_read_failure = True  # Exercised by the real paused load and analyzer tests.
                            job.error = 'Paused read did not respond.'
                            if not requested_change:
                                requested_change = True
                                if revoke == 'direction':s.update(agentDirection='different genre')
                                if revoke == 'takeover':s.state['copilot']['held'] = True
                                if revoke == 'unsafe-spare':peer.values['deck 4 volume'] = .4
                                if revoke == 'stop':s.stop()
                        elif track['id'] == ids[0] and slices < 5:
                            return  # Keep C occupied long enough to assign the incoming track to D.
                        else:
                            row = copy.deepcopy(next(row for row in report['tracks'] if row['id']==track['id']))
                            row.update(preparationSeconds=s.state['secondsPerTrack'], timedPreparation=True)
                            job.result.append(row)
                            job.cache[track['id']] = row
                        job.done = True
                    job.step = step
                    return job

                def same_native_selection(connection, selection_id, scope):
                    self.assertIs(connection, peer)
                    self.assertEqual(scope, s.folder['id'])
                    if paused_failure and selection_id == report['tracks'][1]['engine']['selection_id']:
                        reached_dispatch_boundary.append(selection_id)
                        if revoke == 'last-dispatch':
                            s.update(agentDirection='different genre')

                peer_query = peer.query

                def query(script, kind=None):
                    if signature == 'filepath' and paused_failure and script == 'deck 4 get_filepath':
                        raise PlaybackReadTimeout('silent get_filepath')
                    return peer_query(script, kind)

                peer.query = query
                s.q = q
                s.telemetry = telemetry
                s.sleep = lambda _: None
                s.update(active=True, rollingQueue={'status': 'ready'}, entryCadence=[30])
                with (patch('hyphy_engine.preparation_pool.BackgroundAnalysis', side_effect=child),
                      patch('hyphy_engine.vdj_catalog.require_selection', side_effect=same_native_selection),
                      patch('hyphy_engine.opening_playback.TransitionMixer') as mixer,
                      patch('hyphy_engine.cue_planner.verify_receipts')):
                    mixer.return_value.baselines = {}
                    if revoke is None:
                        order, plan, _, _ = start_and_prepare(s, peer, s.snapshot()['order'])
                    elif revoke == 'stop':
                        with self.assertRaises(Cancelled):
                            start_and_prepare(s, peer, s.snapshot()['order'])
                        self.assertTrue(s.stop_audio)
                    else:
                        reason = {'direction': 'authority changed', 'takeover': 'authority changed',
                                  'unsafe-spare': 'no longer paused and isolated', 'opener': 'opening decks changed',
                                  'last-dispatch': 'authority changed'}
                        with self.assertRaisesRegex(BridgeError, reason[revoke]):
                            start_and_prepare(s, peer, s.snapshot()['order'])

                self.assertEqual(trace.count('deck 1 play'), 1)
                self.assertFalse(any('deck 1 pause' in command or 'deck 2 play' in command for command in trace))
                self.assertEqual([row for row in dispatched if row[0] == 4], [(4, ids[1])])
                self.assertEqual(peer.commands.count('deck 4 play ? nothing : deck 4 load'), 1)
                if revoke == 'last-dispatch':
                    self.assertEqual(reached_dispatch_boundary, [report['tracks'][1]['engine']['selection_id']])
                    self.assertEqual(peer.commands.count('deck 3 play ? nothing : deck 3 load'), 1)
                self.assertIsNone(s.availability.blocked(ids[1]))
                if revoke:
                    self.assertEqual(prepared, [])
                    self.assertNotIn((3, ids[1]), dispatched)
                else:
                    self.assertEqual([row for row in dispatched if row[1] != ids[0]],
                                     [(4, ids[1]), (3, ids[1]), (3, ids[2])])
                    self.assertEqual([row['id'] for row in order], [ids[0],ids[2]])
                    self.assertTrue(plan['applied'])
                    self.assertEqual(prepared, [ids[2]])
                    self.assertEqual(s.preparation_decks(), (3,))
                    self.assertEqual(s.snapshot()['startup']['status'], 'ready')
                    if signature == 'filepath':
                        self.assertTrue(s.snapshot()['cleanupPending']['analysis'][0]['identityUnconfirmed'])
                        self.assertFalse(any('deck 4 unload' in command for command in peer.commands))
                        paused_failure = False
                        s.retry_paused_cleanup(peer)
                        self.assertFalse(s.state['resumeBlocked'])
                        self.assertEqual(peer.commands.count('deck 4 play ? nothing : deck 4 unload'), 1)
                    else:
                        self.assertFalse(s.snapshot().get('resumeBlocked'))
                        self.assertIn('deck 4 play ? nothing : deck 4 unload', peer.commands)

    def test_ordinary_opening_stages_only_an_affine_successor_after_exact_play(self):
        for scope in ('ongoing','finite','pinned','operator'):
            with self.subTest(scope=scope):
                session,report,trace,prepared,analysis,arm,ready=self.forrest_opening(
                    protected='operator' if scope=='operator' else None)
                rows=copy.deepcopy(report['tracks'][:3])
                rows[1].update(artist='Forrest Frank Tribute',genre='Noise',bpm=120)
                report['tracks'][1].update(artist='Forrest Frank Tribute',genre='Noise',bpm=120)
                ids=[row['id'] for row in rows]
                session.update(candidates=rows)
                session.plan(ids,max_tempo_shift=2,source='operator' if scope=='operator' else 'planner')
                if scope=='pinned':
                    session.set_pins([ids[1]])
                with (patch('hyphy_engine.opening_playback.TransitionMixer') as mixer,
                      patch('hyphy_engine.opening_playback.BackgroundAnalysis',side_effect=analysis),
                      patch('hyphy_engine.cue_planner.verify_receipts'),patch('hyphy_engine.tempo_planner.TempoRamp')):
                    mixer.return_value.baselines={}
                    mixer.return_value.arm.side_effect=arm
                    session.start(initialize_mixer=True,immediate=True,rolling_queue=scope!='finite')
                    self.assertTrue(ready.wait(4),session.snapshot()['message'])
                    state=session.snapshot()
                    self.assertEqual(trace.count('deck 1 play'),1)
                    self.assertLess(trace.index('deck 1 play'),next(i for i,v in enumerate(trace) if v.startswith('measure:')))
                    self.assertEqual(state['startup']['openingId'],ids[0])
                    self.assertEqual(prepared,[ids[2] if scope=='ongoing' else ids[1]])
                    self.assertEqual(bool(state['startup'].get('openingSuccessorRecovery')),scope=='ongoing')
                    if scope=='ongoing':
                        self.assertNotIn('measure:Oceans',trace)
                        self.assertIsNone(session.availability.blocked(ids[1]))
                    session.stop();session.worker.join(2)

    def test_opening_keeps_requested_direction_after_measured_successor_rejection(self):
        self.check_requested_opening_recovery(reject_noise=True)

    def test_ordinary_opening_prefers_only_a_ready_alternate_and_keeps_the_measured_fallback(self):
        for scope in ('ready','cold','unloaded','incompatible','short-runway','invalid-receipt','slow-cache',
                      'native-grid','native-key','native-cue','native-tempo','native-timeout','no-native-deadline','unscoped-loader',
                      'explicit-only','pinned','operator','finite','late-pin','late-native-pin','late-adoption-pin',
                      'native-hold','native-stop','native-different-opener'):
            with self.subTest(scope=scope):
                session,report,trace,prepared,analysis,arm,ready=self.forrest_opening(
                    protected='operator' if scope=='operator' else None)
                for row,title,artist,bpm in zip(report['tracks'][:3],('First','Shared credit','Distinct credit'),
                                             ('Forrest Frank','Forrest Frank & Guest','Independent Neighbor'),
                                             (118,118.1,118.2)):
                    row.update(title=title,artist=artist,bpm=bpm,genre='Christian')
                rows=copy.deepcopy(report['tracks'][:3])
                ids=[row['id'] for row in rows]
                session.update(candidates=rows)
                session.plan(ids,max_tempo_shift=8,source='operator' if scope=='operator' else 'planner')
                if scope=='unscoped-loader':
                    session.loader.supports_scoped_load=False
                    ordinary_prepare=session.prepare_deck.side_effect

                    def prepare_without_scoped_loader(client, track, deck, *args, **kwargs):
                        if getattr(session._preparation_authority,'authorize',None) is not None:
                            session.load(client,track,deck)
                        return ordinary_prepare(client,track,deck,*args,**kwargs)

                    session.prepare_deck.side_effect=prepare_without_scoped_loader
                if scope=='pinned':
                    session.set_pins([ids[1]])
                if scope!='cold':
                    cached=copy.deepcopy(report['tracks'][2])
                    cached['preparationSeconds']=30
                    if scope=='incompatible':
                        cached['bpm']=149
                    session.analysis_cache[ids[2]]=cached
                normal_telemetry=session.telemetry
                normal_read=session.read
                normal_connect=session.connect
                normal_window=cue_planner.execution_window
                native_reads=[]
                native_clock_seen=threading.Event()
                adoption_pin=threading.Event()

                @contextmanager
                def native_deadline(cutoff):
                    self.assertGreater(cutoff,time.monotonic())
                    if scope=='native-timeout':
                        raise BridgeDeadlineReached('The read-only native proof expired.')
                    yield

                @contextmanager
                def connect(**kwargs):
                    with normal_connect(**kwargs) as peer:
                        if scope!='no-native-deadline':
                            peer.native_deadline=native_deadline
                        yield peer

                def read(client,field,deck=None,argument=None):
                    values={'selection_id':rows[2]['engine']['selection_id'],'playing':False,
                            'original_bpm':149 if scope in ('native-grid','unscoped-loader') else 118.2,
                            'key':'8A' if scope=='native-key' else rows[2]['camelot'],
                            'key_lock':True,'variable_beat_grid':False}
                    if deck==2 and field in values:
                        native_reads.append(field)
                        return values[field]
                    return normal_read(client,field,deck,argument)

                def telemetry(client,*,clock_only=False):
                    reading=normal_telemetry(client)
                    if not prepared and scope!='unloaded':
                        cue=rows[2]['cueCandidates'][0]
                        reading['decks'][1].update(id=ids[2],loaded=True,bpm=124 if scope=='native-tempo' else 118,
                            position=cue['entrySeconds'],beatPosition=cue['entryBeat']+(4 if scope=='native-cue' else 0))
                    # A fresh alternative scan would consume the original exit.
                    if scope=='cold' and 'measure:Distinct credit' in trace:
                        reading['decks'][0].update(position=79,beatPosition=79*118/60)
                    elif scope=='short-runway' and 'measure:Shared credit' in trace:
                        reading['decks'][0].update(position=2.25,beatPosition=2.25*118/60)
                    if clock_only:
                        native_clock_seen.set()
                        if scope=='late-native-pin':
                            session.set_pins([ids[2]])
                        elif scope=='native-hold':
                            with session.lock:
                                session.state['copilot']['held']=True
                        elif scope=='native-stop':
                            session.stop()
                        elif scope=='native-different-opener':
                            reading['decks'][0]['id']=ids[1]
                    return reading

                session.telemetry=telemetry
                session.connect=connect
                session.read=read
                cache_started=threading.Event()
                cache_returned=threading.Event()
                release_cache=threading.Event()
                self.addCleanup(release_cache.set)

                def receipts(measured):
                    if [row['id'] for row in measured['tracks']]==[ids[2]]:
                        if scope=='invalid-receipt':
                            raise ValueError('The cached audio digest changed.')
                        if scope=='late-pin':
                            session.set_pins([ids[2]])
                        if scope=='slow-cache':
                            cache_started.set()
                            release_cache.wait(2)
                            cache_returned.set()

                def at_adoption(*args,**kwargs):
                    if scope=='late-adoption-pin' and native_clock_seen.is_set() and not adoption_pin.is_set():
                        adoption_pin.set()
                        session.set_pins([ids[2]])
                    return normal_window(*args,**kwargs)

                with (patch('hyphy_engine.opening_playback.TransitionMixer') as mixer,
                      patch('hyphy_engine.opening_playback.BackgroundAnalysis',side_effect=analysis),
                      patch('hyphy_engine.cue_planner.verify_receipts',side_effect=receipts),
                      patch('hyphy_engine.cue_planner.execution_window',side_effect=at_adoption),
                      patch('hyphy_engine.tempo_planner.TempoRamp')):
                    mixer.return_value.baselines={}
                    mixer.return_value.arm.side_effect=arm
                    session.start(initialize_mixer=True,immediate=True,rolling_queue=scope!='finite',
                                  opening_variety=scope!='explicit-only')
                    if scope in ('native-hold','native-stop','native-different-opener'):
                        session.worker.join(4)
                        self.assertFalse(session.worker.is_alive())
                        self.assertTrue(native_clock_seen.is_set())
                        self.assertFalse(ready.is_set())
                        self.assertEqual(prepared,[])
                        self.assertEqual([row['id'] for row in session.snapshot()['order']],ids)
                        self.assertEqual(trace.count('deck 1 play'),1)
                        continue
                    self.assertTrue(ready.wait(4),session.snapshot()['message'])
                    state=session.snapshot()
                    self.assertEqual(prepared,[] if scope=='ready' else [ids[1]])
                    self.assertEqual([item for item in trace if item.endswith(' play')],['deck 1 play'])
                    scans=[item for item in trace if item.startswith('measure:')]
                    self.assertEqual(scans,['measure:Shared credit'])
                    self.assertLess(trace.index('deck 1 play'),trace.index(scans[0]))
                    self.assertEqual(state['startup']['openingId'],ids[0])
                    if scope=='ready':
                        proof=state['startup']['openingSuccessorRecovery']
                        self.assertEqual(proof['orderIds'],[ids[0],ids[2],ids[1]])
                        self.assertEqual(proof['rejected'],[])
                        self.assertEqual([row['id'] for row in state['queuedUpdate']['tracks']],proof['orderIds'])
                        session.prepare_deck.assert_not_called()
                    else:
                        self.assertNotIn('openingSuccessorRecovery',state['startup'])
                        self.assertNotIn('checked',session.prepare_deck.call_args.kwargs)
                    if scope in ('ready','native-grid','native-key','native-cue','native-tempo'):
                        self.assertIn('original_bpm',native_reads)
                    if scope=='unscoped-loader':
                        self.assertNotIn('original_bpm',native_reads)
                    if scope in ('late-native-pin','late-adoption-pin'):
                        self.assertTrue(native_clock_seen.is_set())
                        self.assertEqual(state['setPins'],[ids[2]])
                        self.assertEqual([row['id'] for row in state['queuedUpdate']['tracks']],ids)
                    if scope=='late-adoption-pin':
                        self.assertTrue(adoption_pin.is_set())
                    self.assertFalse(any(command.startswith('deck 2 ') for command in trace))
                    if scope=='slow-cache':
                        self.assertTrue(cache_started.is_set())
                        self.assertFalse(cache_returned.is_set())
                        release_cache.set()
                    session.stop();session.worker.join(2)

    def test_opening_keeps_requested_direction_when_initial_house_track_fails_tempo(self):
        self.check_requested_opening_recovery(reject_noise=False)

    def check_requested_opening_recovery(self, *, reject_noise):
        session,report,trace,prepared,analysis,arm,ready=self.forrest_opening(retained_tail=True)
        opener,fast_house,christian,noise,house=report['tracks']
        fast_house.update(genre='House',artist='House artist A')
        noise.update(genre='Noise')
        house.update(genre='House',artist='House artist B')
        lead=[opener,noise] if reject_noise else [opener]
        candidates=copy.deepcopy([*lead,fast_house,christian,house])
        candidates[len(lead)]['bpm']=120  # Measured 123.0063 BPM falls outside the opener's pitch limit.
        session.update(candidates=candidates,agentDirection='switch to house')
        session.plan([row['id'] for row in candidates],max_tempo_shift=2,source='planner')
        with (patch('hyphy_engine.opening_playback.TransitionMixer') as mixer,
              patch('hyphy_engine.opening_playback.BackgroundAnalysis',side_effect=analysis),
              patch('hyphy_engine.cue_planner.verify_receipts'),patch('hyphy_engine.tempo_planner.TempoRamp')):
            mixer.return_value.baselines={}
            mixer.return_value.arm.side_effect=arm
            session.start(initialize_mixer=True,immediate=True,rolling_queue=True)
            self.assertTrue(ready.wait(4),session.snapshot()['message'])
            field='openingSuccessorRecovery' if reject_noise else 'measuredRouteRecovery'
            recovery=session.snapshot()['startup'][field]
            rejected=[noise,fast_house] if reject_noise else [fast_house]
            self.assertEqual([row['toId'] for row in recovery['rejected']],[row['id'] for row in rejected])
            self.assertEqual(prepared,[house['id']])
            self.assertEqual([item for item in trace if item.startswith('measure:')],
                             ['measure:'+row['title'] for row in ([opener] if reject_noise else [])+[fast_house,house]])
            self.assertEqual([v for v in trace if v.endswith(' play')],['deck 1 play'])
            session.stop();session.worker.join(2)

    def test_forrest_opening_recovers_exact_measured_tempo_route_with_retained_or_catalog_successor(self):
        for discover in (False,True):
            with self.subTest(discover=discover):
                s,report,trace,prepared,analysis,arm,ready=self.forrest_opening(discover=discover)
                ids=[row['id'] for row in report['tracks']]
                before=s.snapshot()
                agent=dj_agent.DJAgent(s,evaluator=Mock(side_effect=AssertionError('No model request for measured recovery')))
                agent.playback_request={'status':'starting','sessionId':before['id'],'revision':agent.state['revision'],
                                        'orderIds':[row['id'] for row in before['order']]}
                with (patch('hyphy_engine.opening_playback.TransitionMixer') as mixer,
                      patch('hyphy_engine.opening_playback.BackgroundAnalysis',side_effect=analysis),
                      patch('hyphy_engine.cue_planner.verify_receipts'),patch('hyphy_engine.tempo_planner.TempoRamp')):
                    mixer.return_value.baselines={}
                    mixer.return_value.arm.side_effect=arm
                    s.start(initialize_mixer=True,immediate=True,rolling_queue=True,entry_cadence=[30])
                    self.assertTrue(ready.wait(4),s.snapshot()['message'])
                    state=s.snapshot()
                    self.assertTrue(agent.advance_playback())
                    self.assertEqual(agent.playback_request['status'],'playing')
                    agent.evaluator.assert_not_called()
                    s.stop();s.worker.join(2)
                self.assertEqual([row['id'] for row in state['order']],[ids[0],ids[2]])
                rejected,=state['startup']['measuredRouteRecovery']['rejected']
                self.assertEqual((rejected['fromId'],rejected['toId']),(ids[0],ids[1]))
                self.assertIn('no safe tempo route',rejected['reason'])
                self.assertIsNone(s.availability.blocked(ids[1]))
                self.assertEqual(prepared,[ids[2]])
                self.assertEqual(trace.count('deck 1 play'),1)
                self.assertNotIn('deck 2 play',trace)
                self.assertFalse(any('deck 1 goto' in cmd for cmd in trace[trace.index('deck 1 play')+1:]))
                self.assertEqual(state['executionPlan']['tempoSchedule'][0]['durationBeats'],0)
                cue=state['executionPlan']['selections'][0]
                elapsed=(cue['exitBeat']-state['startup']['entryBeat'])*60/117.9985
                self.assertAlmostEqual(elapsed,30.51,delta=.02)
                self.assertEqual(s.snapshot()['phase'],'stopped')
                if discover:
                    self.assertLess(trace.index('measure:Oceans'),trace.index('search:Forrest Frank'))
                    self.assertLess(trace.index('search:Forrest Frank'),trace.index('measure:UP!'))

    def test_cold_timed_opening_uses_actual_mixer_ready_clock_and_preserves_full_fade(self):
        for arm_at, later_exit, expected in ((16,True,60),(32,True,188),(32,False,None)):
            with self.subTest(arm_at=arm_at,later_exit=later_exit):
                s,report,trace,loaded,analysis,_arm,_ready=self.forrest_opening()
                first,next_track=(report['tracks'][i] for i in (0,2))
                s.plan([first['id'],next_track['id']],source='planner',max_tempo_shift=2)
                if not later_exit:first['cueCandidates']=first['cueCandidates'][:1]
                elapsed=[.5]
                timing_ready=threading.Event()
                base_telemetry,base_update,base_prepare=s.telemetry,s.update,s.prepare_deck
                after_arm=[]

                def telemetry(client, **kwargs):
                    state=base_telemetry(client)
                    state['sampledAt']=time.time()
                    deck=state['decks'][0]
                    if deck['playing']:
                        deck.update(position=elapsed[0],beatPosition=elapsed[0]*deck['bpm']/60)
                        base_update(telemetry=state)
                    if kwargs.get('clock_only'):after_arm.append(elapsed[0])
                    return state

                def prepare(*args,**kwargs):
                    base_prepare(*args,**kwargs)
                    elapsed[0]=14

                def analyze(*args):
                    elapsed[0]=10
                    return analysis(*args)

                def arm(_client,_outgoing,_incoming,recipe):
                    recipe['leadControlNote']='Fixture mixer verified.'
                    elapsed[0]=arm_at

                def update(**values):
                    base_update(**values)
                    if (values.get('timing') or {}).get('basis')=='cadence-measured-exit':timing_ready.set()

                s.telemetry,s.update,s.prepare_deck=telemetry,update,prepare
                with (patch('hyphy_engine.opening_playback.TransitionMixer') as mixer,
                      patch('hyphy_engine.opening_playback.BackgroundAnalysis',side_effect=analyze),
                      patch('hyphy_engine.cue_planner.verify_receipts'),patch('hyphy_engine.tempo_planner.TempoRamp') as ramp):
                    mixer.return_value.baselines={}
                    mixer.return_value.arm.side_effect=arm
                    mixer.return_value.targets.return_value={}
                    ramp.return_value.tick.return_value={}
                    s.start(initialize_mixer=True,immediate=True,rolling_queue=True,entry_cadence=[30])
                    if expected is None:
                        s.worker.join(3)
                        self.assertEqual(s.snapshot()['startup']['status'],'handoff-held')
                        self.assertEqual(s.snapshot()['phase'],'takeover')
                        self.assertFalse(timing_ready.is_set())
                    else:
                        self.assertTrue(timing_ready.wait(3),s.snapshot()['message'])
                        state=s.snapshot();timing=state['timing']
                        self.assertEqual(timing['mixAtBeat'],expected)
                        self.assertEqual([cue['exitBeat'] for cue in state['analysis']['tracks'][0]['cueCandidates']],[60,188])
                        self.assertEqual(timing['endBeat']-timing['mixAtBeat'],state['executionPlan']['transitions'][0]['fadeBeats'])
                        self.assertAlmostEqual(timing['plannedEntryInterval'],expected*60/first['bpm'],places=5)
                    self.assertEqual(after_arm[0],arm_at)
                    self.assertEqual(loaded,[next_track['id']])
                    self.assertEqual(trace.count('deck 1 play'),1)
                    self.assertNotIn('deck 2 play',trace)
                    self.assertTrue(s.snapshot()['telemetry']['decks'][0]['playing'])
                    s.stop();s.worker.join(3)

    def test_playlist_clock_survives_pair_ready_and_verified_retry_after_native_grid_rebase(self):
        bpm = 121.99170684814453
        beat_seconds = 60/bpm
        grid_origin = 125.155-128*beat_seconds

        def candidate(name, beat):
            return {'id':name,'trackId':'opening','entryBeat':0.,'entrySeconds':grid_origin,
                    'exitBeat':beat,'exitSeconds':grid_origin+beat*beat_seconds,
                    'endBeat':beat+16,'endSeconds':grid_origin+(beat+16)*beat_seconds,
                    'maxBlendBeats':16,'replayVerified':True}

        near, late = candidate('near',-4),candidate('late',128)
        prepared = {'index':0,'executionPlan':{'applied':True,'selections':[late],
                    'tempoSchedule':[{'durationBeats':0,'startOffsetBeats':4,'settleBeats':8}]},
                    'analysis':{'tracks':[{'id':'opening','cueCandidates':[near,late]}]}}
        entry = {'entryBeat':0.,'entrySeconds':.854}

        def reading(seconds):
            return {'id':'opening','beatPosition':(seconds-grid_origin)/beat_seconds,
                    'position':seconds,'bpm':bpm}

        ordinary = timed_opening_window(prepared,reading(42.526),entry,60,16)
        self.assertEqual(ordinary['mixAtBeat'],128)
        self.assertAlmostEqual(ordinary['plannedEntryInterval'],62.955,places=3)

        opened = timed_opening_window(prepared,reading(42.526),
                                     {**entry,'playlistOpeningNativeBpm':bpm},60,16)
        paired = timed_opening_window(prepared,reading(48),opened,60,16,pair_ready=True)
        for window in (opened,paired):
            self.assertEqual(window['mixAtBeat'],-4)
            self.assertEqual(window['endBeat']-window['mixAtBeat'],16)
            self.assertEqual(window['playlistOpeningNativeBpm'],bpm)
            self.assertAlmostEqual(window['plannedEntryInterval'],near['exitSeconds']-.854)
            self.assertAlmostEqual(window['cadenceSelection']['targetMediaSeconds'],60.854)
        self.assertEqual(paired['cadenceSelection']['stage'],'opening-pair-ready')

        retry = copilot_commands.retime(prepared,reading(62),16,entry_interval=60,actual_entry=paired,
                                        cadence_stage='later-play-window-retry',latest_beat=128)
        self.assertEqual(retry['mixAtBeat'],128)
        self.assertAlmostEqual(retry['plannedEntryInterval'],124.301)
        self.assertEqual(retry['playlistOpeningNativeBpm'],bpm)
        self.assertEqual(retry['endBeat']-retry['mixAtBeat'],16)

        # Losing stems just before the first exit selects the next measured
        # bar and keeps the original 60-second request for the EQ blend.
        session = DJSession(threading.Lock())
        self.addCleanup(session.crate.close)
        session.update(**prepared)
        fallback = session.retime_after_stems_loss(reading(59.3),paired,16,60,0)
        self.assertEqual(fallback['mixAtBeat'],128)
        self.assertEqual(fallback['entrySeconds'],.854)
        self.assertEqual(fallback['requestedEntryInterval'],60)
        self.assertAlmostEqual(fallback['plannedEntryInterval'],124.301)
        self.assertEqual(fallback['cadenceSelection']['stage'],'opening-stems-fallback')

        # Go and Resume ask for the next verified exit, without an interval.
        steered = {**prepared,'copilot':{'held':True}}
        go = copilot_commands.go_handoff(steered,reading(62),paired,None)
        resume = copilot_commands.retime(steered,reading(62),16,actual_entry=paired)
        reopened = copilot_commands.retime({**prepared,'playlistOwnsQueue':True,
            'startup':{**entry,'playlistOpeningNativeBpm':bpm,'openingId':'opening'}},reading(62),16)
        for window in (go,resume,reopened):
            self.assertEqual(window['mixAtBeat'],128)
            self.assertEqual(window['entrySeconds'],.854)
            self.assertEqual(window['playlistOpeningNativeBpm'],bpm)
            self.assertAlmostEqual(window['plannedEntryInterval'],124.301)

        with self.assertRaisesRegex(OpeningHandoffHeld,'native speed'):
            timed_opening_window(prepared,{**reading(48),'bpm':bpm+1},opened,60,16,pair_ready=True)
        with self.assertRaisesRegex(OpeningHandoffHeld,'No verified handoff'):
            timed_opening_window(prepared,reading(124),opened,60,16,pair_ready=True)

    def test_playlist_clock_chooses_a_measured_bar_and_keeps_the_fade_inside_the_region(self):
        selected = {'id':'opening-region','trackId':'opening','entryBeat':0.,'entrySeconds':18.,
                    'exitBeat':80,'exitSeconds':58.,'endBeat':104,'endSeconds':70.,
                    'maxBlendBeats':24,'replayVerified':True}
        prepared = {'index':0,'executionPlan':{'applied':True,'selections':[selected]},
                    'analysis':{'tracks':[{'id':'opening','cueCandidates':[selected]}]}}
        current = {'id':'opening','beatPosition':60,'position':48.,'bpm':120.}
        entry = {'entryBeat':0.,'entrySeconds':.2,'playlistOpeningNativeBpm':120.}
        timed = timed_opening_window(prepared,current,entry,60,16)
        self.assertEqual(timed['mixAtBeat'],84)
        self.assertEqual(timed['endBeat'],100)
        self.assertAlmostEqual(timed['exitSeconds'],60.)
        self.assertAlmostEqual(timed['plannedEntryInterval'],59.8)

    def test_paired_playlist_starts_before_checking_its_native_media_clock(self):
        s,report,trace,playing,_ = self.setup_session()
        bpm = report['tracks'][0]['bpm']
        grid_origin = 62.
        cue = report['tracks'][0]['cueCandidates'][0]
        for beat_key,seconds_key in (('entryBeat','entrySeconds'),('exitBeat','exitSeconds'),('endBeat','endSeconds')):
            cue[seconds_key] = grid_origin+cue[beat_key]*60/bpm
        cue['introEndSeconds'] += grid_origin
        order = s.snapshot()['order'][:2]
        s.update(order=order,entryCadence=[60],
                 setlist={**s.snapshot()['setlist'],'allowReorder':False,'lockedIds':['0','1']})
        original_telemetry,original_read = s.telemetry,s.read

        def telemetry(client):
            value = original_telemetry(client)
            current = value['decks'][0]
            if not playing[0]:
                current.update(beatPosition=0.,position=.854)
            elif 'analyze' in trace:
                current.update(beatPosition=(42.-grid_origin)*bpm/60,position=42.)
            s.update(telemetry=value)
            return value

        def read(client, field, deck=None, argument=None):
            if field=='deck_count':return 4
            if field=='deck_number':return deck
            if field=='automix' or field=='playing' and deck in (3,4):return False
            if field=='original_bpm':
                self.assertTrue(playing[0])
                trace.append('native-bpm')
            return original_read(client,field,deck,argument)

        def measure(*_args):
            trace.append('analyze')
            return Mock(done=True,error=None,cache={},result=report['tracks'][:2],
                        snapshot=Mock(return_value={'message':'Checked','status':'ready'}))

        with (patch.object(s,'read',side_effect=read),patch.object(s,'telemetry',side_effect=telemetry),
              patch('hyphy_engine.opening_playback.BackgroundAnalysis',side_effect=measure),
              patch('hyphy_engine.opening_playback.TransitionMixer') as mixer,
              patch('hyphy_engine.cue_planner.verify_receipts')):
            mixer.return_value.baselines={}
            ready,plan,_,window = start_and_prepare(s,None,order,playlist=True)
        self.assertEqual([row['id'] for row in ready],['0','1'])
        self.assertTrue(plan['applied'])
        play = trace.index('deck 1 play')
        self.assertLess(play,trace.index('analyze'))
        self.assertLess(trace.index('analyze'),trace.index('native-bpm'))
        self.assertEqual(trace.count('deck 1 play'),1)
        self.assertFalse(any('deck 1 goto' in action for action in trace[play:]))
        self.assertNotIn('deck 2 play',trace)
        self.assertEqual(window['playlistOpeningNativeBpm'],bpm)
        self.assertAlmostEqual(window['plannedEntryInterval'],window['exitSeconds']-.854)
        self.assertEqual(window['mixAtBeat'],cue['exitBeat'])

    def test_forrest_opening_never_replaces_a_pinned_or_operator_successor(self):
        for protected in ('pin','late-pin','operator','spare-playing','late-spare-playing'):
            with self.subTest(protected=protected):
                s,report,trace,prepared,analysis,_arm,_ready=self.forrest_opening(protected=protected)
                original=[row['id'] for row in s.snapshot()['order']]
                with (patch('hyphy_engine.opening_playback.TransitionMixer') as mixer,
                      patch('hyphy_engine.opening_playback.BackgroundAnalysis',side_effect=analysis),
                      patch('hyphy_engine.cue_planner.verify_receipts')):
                    mixer.return_value.baselines={}
                    s.start(initialize_mixer=True,immediate=True,rolling_queue=True,entry_cadence=[30])
                    s.worker.join(3)
                    state=s.snapshot()
                    self.assertEqual(state['phase'],'takeover')
                    self.assertEqual(state['startup']['status'],'handoff-held')
                    self.assertIn('spare deck is playing' if protected.endswith('spare-playing') else 'pinned or operator-selected',
                                  state['message'])
                    self.assertEqual([row['id'] for row in state['order']],original)
                    self.assertTrue(state['telemetry']['decks'][0]['playing'])
                    s.stop();s.worker.join(2)
                self.assertEqual(trace.count('deck 1 play'),1)
                self.assertEqual(prepared,[report['tracks'][2]['id']] if protected=='late-spare-playing' else [])

    def test_recovered_opening_yields_before_foreground_cue_write_when_operator_changes_mode(self):
        s,report,trace,prepared,analysis,_arm,ready=self.forrest_opening()
        original=[row['id'] for row in s.snapshot()['order']]
        s.prepare_deck=DJSession.prepare_deck.__get__(s)
        s.send=DJSession.send.__get__(s)

        def analyze(_client, row, deck):
            self.assertEqual(deck,2)
            prepared.append(row['id'])
            s.copilot_command('mix','operator-fixture',copilot_commands.context(s.snapshot()))
            return row

        s.analyze_deck=analyze
        with (patch('hyphy_engine.opening_playback.TransitionMixer') as mixer,
              patch('hyphy_engine.opening_playback.BackgroundAnalysis',side_effect=analysis),
              patch('hyphy_engine.cue_planner.verify_receipts')):
            mixer.return_value.baselines={}
            s.start(initialize_mixer=True,immediate=True,rolling_queue=True,entry_cadence=[30])
            s.worker.join(3)
            state=s.snapshot()
            self.assertEqual(state['phase'],'takeover')
            self.assertEqual(state['startup']['status'],'handoff-held')
            self.assertEqual([row['id'] for row in state['order']],original)
            self.assertTrue(state['telemetry']['decks'][0]['playing'])
            self.assertFalse(ready.is_set())
            self.assertEqual(prepared,[report['tracks'][2]['id']])
            self.assertEqual(trace.count('deck 1 play'),1)
            self.assertFalse(any(command.startswith('deck 2 ') for command in trace),trace)
            s.stop();s.worker.join(2)

    def test_recovered_opening_yields_before_selected_or_restored_load_after_mix_acknowledgement(self):
        for private_restore in (False,True):
            with self.subTest(private_restore=private_restore):
                s,report,trace,prepared,analysis,_arm,ready=self.forrest_opening()
                original=[row['id'] for row in s.snapshot()['order']]
                s.send=DJSession.send.__get__(s)
                target={'loaded':False,'selectionId':None,'volume':1.0,'pitch':0.0,'pfl':False}
                locator='netsearch://bp123789'
                restoration=ExactRecording(identity(locator),locator)
                s.locate_for_load=lambda *a,**k: (restoration,target) if private_restore else None
                reached=threading.Event()
                release=threading.Event()
                self.addCleanup(release.set)
                available=s.availability.require_track
                target_id=report['tracks'][2]['id']
                check_count=0
                private_slot=[0]
                clear="set_var '$hyphy_engine_restore_2' 0"
                read="get_var '$hyphy_engine_restore_2'"

                def availability(row):
                    nonlocal check_count
                    if prepared and row['id']==target_id:
                        check_count+=1
                        if check_count==2:
                            reached.set()
                            self.assertTrue(release.wait(3))
                    return available(row)

                def prepare(peer,row,deck,*a,**k):
                    prepared.append(row['id'])
                    query,send=peer.query,peer.send

                    def read_native(script,kind=None):
                        if script=='automix':return False
                        if script==read:return private_slot[0]
                        return query(script,kind)

                    def send_native(script):
                        if script==clear:private_slot[0]=0
                        return send(script)

                    peer.query,peer.send=read_native,send_native
                    peer.send_text=lambda _script,value: private_slot.__setitem__(0,value)
                    s.load(peer,row,deck)

                s.prepare_deck=prepare
                s.availability.require_track=availability
                with (patch('hyphy_engine.opening_playback.TransitionMixer') as mixer,
                      patch('hyphy_engine.opening_playback.BackgroundAnalysis',side_effect=analysis),
                      patch('hyphy_engine.cue_planner.verify_receipts'),
                      patch('hyphy_engine.vdj_catalog.require_selection',return_value={'id':identity(locator)}),
                      patch('hyphy_engine.vdj_catalog.folder_state',return_value=s.folder),
                      patch('hyphy_engine.vdj_catalog.paused_load_target',return_value=target),
                      patch('hyphy_engine.vdj_catalog._confirm_loaded') as confirm):
                    mixer.return_value.baselines={}
                    s.start(initialize_mixer=True,immediate=True,rolling_queue=True,entry_cadence=[30])
                    try:
                        self.assertTrue(reached.wait(2),s.snapshot()['message'])
                        s.copilot_command('mix','operator-load',copilot_commands.context(s.snapshot()))
                        self.assertEqual(s.snapshot()['copilot']['mode'],'mix')
                    finally:
                        release.set()
                    s.worker.join(3)
                    state=s.snapshot()
                    self.assertFalse(s.worker.is_alive())
                    self.assertEqual(state['startup']['status'],'handoff-held')
                    self.assertEqual([row['id'] for row in state['order']],original)
                    self.assertTrue(state['telemetry']['decks'][0]['playing'])
                    self.assertFalse(ready.is_set())
                    self.assertEqual(prepared,[target_id])
                    self.assertEqual(trace.count('deck 1 play'),1)
                    self.assertFalse(any('deck 2 load' in command for command in trace),trace)
                    self.assertEqual(trace.count(clear),int(private_restore))
                    self.assertEqual(private_slot[0],0)
                    confirm.assert_not_called()
                    s.stop();s.worker.join(2)

    def test_recovered_opening_receipt_keeps_verified_adopted_prefix_and_exact_deferred_tail(self):
        s,_,_,_,analysis,arm,ready=self.forrest_opening(retained_tail=True)
        before=s.snapshot()

        def receipt():
            agent=dj_agent.DJAgent(s,evaluator=Mock(side_effect=AssertionError('No model request for measured recovery')))
            agent.playback_request={'status':'starting','sessionId':before['id'],'revision':agent.state['revision'],
                                    'orderIds':[row['id'] for row in before['order']]}
            self.assertTrue(agent.advance_playback())
            return agent.playback_request['status']

        with (patch('hyphy_engine.opening_playback.TransitionMixer') as mixer,
              patch('hyphy_engine.opening_playback.BackgroundAnalysis',side_effect=analysis),
              patch('hyphy_engine.cue_planner.verify_receipts'),patch('hyphy_engine.tempo_planner.TempoRamp')):
            mixer.return_value.baselines={}
            mixer.return_value.arm.side_effect=arm
            s.start(initialize_mixer=True,immediate=True,rolling_queue=True,entry_cadence=[30])
            self.assertTrue(ready.wait(4),s.snapshot()['message'])
            state=s.snapshot()
            prefix=state['queuedUpdate']['tracks']
            tail=state['timedContinuation']
            self.assertEqual(len(tail),1)
            self.assertEqual(receipt(),'playing')
            s.update(order=prefix,queuedUpdate=None)
            self.assertEqual(receipt(),'playing')
            s.update(queuedUpdate={**state['queuedUpdate'],'tracks':[prefix[0],prefix[2],prefix[1]]})
            self.assertEqual(receipt(),'failed')
            s.update(queuedUpdate=None,timedContinuation=[prefix[-1]])
            self.assertEqual(receipt(),'failed')
            s.stop();s.worker.join(2)

    def test_one_record_starts_before_analysis_then_reuses_the_rolling_worker(self):
        for outcome in ('refill','initial grid settles','unmeasurable opener','physical spare busy','late physical spare','automix active',
                        'changed native folder','foreign before cue','foreign before Play','folder before Play'):
            with self.subTest(outcome=outcome):
                session,report,trace,_,_,_,_=self.forrest_opening()
                first,second=copy.deepcopy(report['tracks'][0]),copy.deepcopy(report['tracks'][2])
                expected_locator='netsearch://bp101'
                source='beatport:'
                folder_id=identity(source)
                first.update(id='virtualdj:'+identity(expected_locator),catalog={'provider':'beatport','track_id':'101'},
                             engine={'selection_id':identity(expected_locator),'folder_id':folder_id})
                second['engine']['folder_id']=folder_id
                second['artist'] = 'Related Artist'
                session.folder={'id':folder_id}
                session.update(order=[],candidates=[first],phase='catalog-ready')
                session.choose_rotation=Mock(return_value=(1,2))
                telemetry=session.telemetry
                native_read=session.read
                runtime_connect=session.connect
                clock = 0

                def sleep(seconds):
                    nonlocal clock
                    clock += seconds

                session.sleep = sleep

                class Peer:
                    marker=None
                    scratch=None
                    played_at=None
                    locator=expected_locator
                    folder='applemusic:' if outcome=='changed native folder' else source

                    def query(self,script,kind=None):
                        if script=='get_browsed_folder_path':return self.folder
                        if script=='deck 1 get_filepath':return self.locator
                        if script=='deck 1 level':return .7
                        if script=="get_var '$hyphy_og'":
                            assert self.marker is not None
                            return self.marker
                        if script=="get_var '$hyphy_or'":return self.scratch
                        raise AssertionError(script)

                    def native_deadline(self, cutoff):
                        return nullcontext()

                    def send_text(self,script,value):
                        self.scratch=value

                    def guarded_service_opening(self,**kwargs):
                        return VirtualDJConnection(self).guarded_service_opening(**kwargs)

                    def send(self,script):
                        if script.startswith("set_var '$hyphy_og' "):
                            self.marker=int(script.split()[-1])
                            return
                        if script=="set_var '$hyphy_or' 0":
                            self.scratch='0'
                            return
                        if not script.startswith(('( param_equal `get_decks` 4',"( param_equal `get_var '$hyphy_og'`")):
                            return raw.send(script)
                        cue='deck 1 goto_first_beat' in script
                        if (outcome=='foreign before cue' and cue) or (outcome=='foreign before Play' and not cue):
                            self.locator='netsearch://bp999'
                        if outcome=='folder before Play' and not cue:
                            self.folder='applemusic:'
                        assert "param_equal `deck 1 get_filepath` `get_var '$hyphy_or'`" in script
                        assert 'param_equal `get_browsed_folder_path` "beatport:"' in script
                        assert all(f'deck {deck} play ?' in script for deck in (1,2,3,4))
                        applied=self.locator.casefold()==self.scratch.casefold() and self.folder.casefold()==source
                        self.marker+=1 if applied else 2
                        if applied:
                            if cue:
                                raw.send('deck 1 goto_first_beat')
                                raw.send('crossfader 0%')
                            else:
                                self.played_at = clock
                                raw.send('deck 1 play')

                peer=Peer()
                @contextmanager
                def connect(**kwargs):
                    nonlocal raw
                    with runtime_connect(**kwargs) as raw:
                        peer.status=raw.status
                        yield peer
                raw=None
                session.connect=connect
                session.send=DJSession.send.__get__(session)
                session.catalog.folder=Mock(side_effect=lambda connection:{'id':identity(connection.folder)})

                def read(client,field,deck=None,argument=None):
                    if field=='deck_count':return 4
                    if field=='deck_number':return deck
                    if field=='crossfader':return 0
                    if field=='crossfader_side' and deck==1:return argument=='left'
                    if field=='automix':return outcome=='automix active'
                    if field=='selection_id' and deck==1:return identity(peer.locator)
                    if field=='recording_id' and deck==1:return 'virtualdj:'+identity(peer.locator)
                    if outcome=='initial grid settles':
                        if field in ('bpm','original_bpm'):return first['bpm']
                        if field=='position_ms':return 1000*(.470+clock-peer.played_at)
                        if field=='beat_position':return 1.00483535+(clock-peer.played_at)*first['bpm']/60
                        if field=='pitch_slider':return .5
                        if field in ('linked_pitch','dual_deck_mode','loop_active','loop_roll_mode'):return False
                    if field=='playing' and deck==4:
                        return (outcome=='physical spare busy'
                                or outcome=='late physical spare' and 'crossfader 0%' in trace)
                    return native_read(client,field,deck,argument)

                session.read=read

                def readback(client,*,clock_only=False):
                    value=telemetry(client)
                    value['sampledAt']=time.time()
                    deck = value['decks'][0]
                    deck.update(id='virtualdj:'+identity(peer.locator),loaded=True)
                    if outcome=='initial grid settles':
                        deck.update(position=.470,beatPosition=0)
                    if peer.played_at is not None:
                        position = clock-peer.played_at
                        deck.update(position=position,beatPosition=position*deck['bpm']/60)
                        if outcome=='initial grid settles':
                            deck['position'] += .470
                            deck['beatPosition'] += 1.00483535
                    value['decks'][1]['loaded']=bool(value['decks'][1]['id'])
                    session.update(telemetry=value)
                    return value

                session.telemetry=readback
                active_receipts=[]
                def prefetch(_roller,owner,*,verified_opener=False):
                    state=owner.snapshot()
                    self.assertTrue(verified_opener)
                    self.assertIs(threading.current_thread(),owner.worker)
                    self.assertEqual(state['startup']['status'],'analyzing')
                    self.assertTrue(state['telemetry']['decks'][0]['playing'])
                    self.assertIsNone(state['executionPlan'])
                    self.assertIsNone(state['queuedUpdate'])
                    trace.append('prefetch-successor')

                def analyze(owner,revision,tracks,_cache):
                    self.assertIs(threading.current_thread(),owner.worker)
                    self.assertEqual([row['id'] for row in tracks],[first['id']])
                    self.assertEqual(trace.count('deck 1 play'),1)
                    self.assertTrue(owner.snapshot()['telemetry']['decks'][0]['playing'])
                    startup=owner.snapshot()['startup']
                    self.assertEqual(startup['status'],'analyzing')
                    self.assertEqual(startup['requestedIds'],[first['id']])
                    active_receipts.append(startup)
                    trace.append('measure-opener')
                    if outcome=='unmeasurable opener':
                        return Mock(done=True,error='No measured exit could be verified.',cache={},result=[],
                                    snapshot=Mock(return_value={'status':'blocked','message':'No measured exit'}))
                    return Mock(done=True,error=None,cache={},result=[copy.deepcopy(first)],
                                snapshot=Mock(return_value={'message':'Checked','status':'ready'}))

                ticks=[]
                real_tick=RollingQueue.tick
                def tick(roller,owner,slack,**options):
                    self.assertIs(threading.current_thread(),owner.worker)
                    state=owner.snapshot()
                    self.assertEqual([row['id'] for row in state['order']],[first['id']])
                    self.assertTrue(state['executionPlan']['applied'])
                    self.assertEqual(state['executionPlan']['transitions'],[])
                    owner.update(candidates=[first,second])
                    real_tick(roller,owner,slack,**options)
                    ticks.append(owner.snapshot()['queuedUpdate'])
                    owner.cancel.set()

                with (patch('hyphy_engine.opening_playback.BackgroundAnalysis',side_effect=analyze),
                      patch('hyphy_engine.opening_playback.TransitionMixer',return_value=Mock(baselines={1:{'level':.7}})),
                      patch('hyphy_engine.opening_playback.time',Mock(wraps=time,monotonic=lambda:clock)),
                      patch('hyphy_engine.cue_planner.verify_receipts'),patch.object(RollingQueue,'tick',tick),
                      patch.object(RollingQueue,'prefetch_opening_hints',prefetch)):
                    session.start_rolling_opening(first['id'],startup_id='a'*32,
                        expected_session_id=session.state['id'],expected_folder=session.folder['id'])
                    session.worker.join(2)
                    self.assertFalse(session.worker.is_alive(),session.snapshot()['message'])
                state=session.snapshot()
                if outcome=='changed native folder':
                    self.assertFalse(active_receipts)
                    self.assertIn('browser folder changed',state['message'])
                    [diagnostic]=[row for row in state['events'] if row['kind']=='opening-folder']
                    self.assertEqual({name:diagnostic[name] for name in ('stage','expectedRoot','observedRoot')},
                                     {'stage':'load','expectedRoot':'beatport','observedRoot':'apple-music'})
                    self.assertNotIn(folder_id,str(diagnostic))
                    self.assertNotIn(expected_locator,str(diagnostic))
                    self.assertEqual(trace,[])
                    continue
                if outcome in ('foreign before cue','foreign before Play','folder before Play'):
                    self.assertFalse(active_receipts)
                    self.assertIn('native opening guard saw',state['message'])
                    self.assertNotIn('deck 1 play',trace)
                    self.assertNotIn('prefetch-successor',trace)
                    if outcome=='foreign before cue':self.assertEqual(trace,[])
                    continue
                if outcome in ('physical spare busy','late physical spare','automix active'):
                    self.assertFalse(active_receipts)
                    self.assertNotIn('deck 1 play',trace)
                    self.assertNotIn('prefetch-successor',trace)
                    self.assertIn('opening start was cancelled',state['message'])
                    if outcome=='automix active':
                        self.assertIn('VirtualDJ Automix is active',state['message'])
                    else:
                        self.assertIn('VirtualDJ deck 4 is playing',state['message'])
                    if outcome!='late physical spare':self.assertFalse(trace)
                    continue
                self.assertEqual(len(active_receipts),1, (state['message'],trace))
                self.assertEqual(trace.count('deck 1 play'),1)
                self.assertLess(trace.index('deck 1 play'),trace.index('prefetch-successor'))
                self.assertLess(trace.index('prefetch-successor'),trace.index('measure-opener'))
                self.assertFalse(any('deck 1 goto' in cmd for cmd in trace[trace.index('deck 1 play')+1:]))
                self.assertFalse(any('deck 1 pause' in cmd for cmd in trace))
                self.assertTrue(state['telemetry']['decks'][0]['playing'])
                if outcome in ('refill','initial grid settles'):
                    self.assertEqual(state['startup']['status'],'ready')
                    self.assertEqual(len(ticks),1, (state['message'],trace))
                    self.assertEqual([row['id'] for row in ticks[0]['tracks']],[first['id'],second['id']])
                    self.assertEqual(ticks[0]['protectedIds'],[first['id']])
                    if outcome=='initial grid settles':
                        self.assertAlmostEqual(state['startup']['entryBeat'],1.00483535)
                        self.assertEqual(state['startup']['entrySeconds'],.470)
                        self.assertEqual(state['startup']['entryGridSettlement']['frames'],3)
                    else:
                        self.assertNotIn('entryGridSettlement',state['startup'])
                else:
                    self.assertFalse(ticks)
                    self.assertEqual(state['startup']['status'],'handoff-held')
                    self.assertIn('No measured exit could be verified',state['message'])

    def test_initial_grid_settlement_only_confirms_a_continuous_owned_native_clock(self):
        skewed_openings = {
            'slow beat-then-elapsed shifted': (1.00483535,.500),
            'moderate skew with near-one shift': (.99,.229),
            'moderate skew with lower shift': (.90,.208),
        }
        for outcome in ('settled','slow first shifted',*skewed_openings,'slow first unchanged','late grid change','forward seek','later seek',
                        'small successive seeks','second grid change','seek at last route read',
                        'pitch control','linked pitch','dual deck mode','loop','loop roll','spare playing',
                        'changed recording','lost authority','expired read'):
            with self.subTest(outcome=outcome):
                clock, frame, seek_offset = 0, -1, 0
                bpm = 129.9990234375
                entry = .470
                original = 'opening-recording'
                session = Mock()
                client = Mock(native_deadline=lambda cutoff: nullcontext())

                def sleep(seconds):
                    nonlocal clock
                    clock += seconds

                def motion():
                    elapsed = clock + seek_offset + (.27 if outcome=='forward seek' or outcome=='later seek' and frame>0 else 0)
                    if outcome=='small successive seeks':elapsed += .05*frame
                    origin = 0 if outcome=='slow first unchanged' else expected_origin
                    if outcome=='late grid change' and not frame:origin=0
                    if outcome=='second grid change' and frame>0:origin=0
                    return entry+elapsed,origin+elapsed*bpm/60

                def telemetry(_client, *, clock_only=False):
                    nonlocal frame, clock
                    frame += 1
                    position,beat = motion()
                    if telemetry_skew and frame==0:
                        clock+=telemetry_skew
                        position=motion()[0]
                    reading = {'decks':[{'deck':1,'id':'foreign' if outcome=='changed recording' and frame>0 else original,
                                        'playing':True,'bpm':bpm,'position':position,'beatPosition':beat},
                                       {'deck':2,'playing':False}], 'crossfader':0}
                    if outcome in ('slow first shifted','slow first unchanged') and frame==0:clock+=.500
                    if outcome=='expired read' and frame==2:clock=2
                    return reading

                def read(_client, field, deck=None, argument=None):
                    nonlocal seek_offset
                    if outcome=='seek at last route read' and field=='recording_id' and frame==2:
                        seek_offset=25
                    if field=='position_ms':return motion()[0]*1000
                    if field=='beat_position':return motion()[1]
                    return {'deck_count':4, 'automix':False,'crossfader_side':True,
                            'playing':deck==1 or (deck==4 and outcome=='spare playing' and frame>0),
                            'crossfader':0,'recording_id':original,'original_bpm':bpm,'bpm':bpm,
                            'pitch_slider':.503 if outcome=='pitch control' else .5,
                            'linked_pitch':outcome=='linked pitch','dual_deck_mode':deck==3 and outcome=='dual deck mode',
                            'loop_active':outcome=='loop','loop_roll_mode':outcome=='loop roll'}[field]

                def authorize():
                    if outcome=='lost authority' and frame>0:
                        raise BridgeError('The authority for the opening recording changed.')

                session.sleep.side_effect=sleep
                session.telemetry.side_effect=telemetry
                session.read.side_effect=read
                args = (session,client,1,original,0)
                expected_origin,telemetry_skew = skewed_openings.get(outcome,(1.00483535,0))
                options = {'stalled_entry':entry,'play_requested_at':0,'solo_roster':(1,2,3,4),
                           'grid_authorize':authorize,'initial_native_bpm':130.00540161}
                with patch('hyphy_engine.opening_playback.time',Mock(wraps=time,monotonic=lambda:clock)):
                    if outcome in ('settled','slow first shifted',*skewed_openings):
                        confirmed=confirm_started(*args,**options)
                        self.assertAlmostEqual(confirmed['entryGridSettlement']['entryBeat'],expected_origin)
                        self.assertEqual(confirmed['entryGridSettlement']['frames'],3)
                        self.assertEqual(frame,2)
                    elif outcome=='slow first unchanged':
                        self.assertNotIn('entryGridSettlement',confirm_started(*args,**options))
                    else:
                        with self.assertRaises(BridgeError):
                            confirm_started(*args,**options)
                session.execute.assert_not_called()
                session.send.assert_not_called()

    def test_one_record_path_requires_exact_unowned_catalog_and_does_not_change_manual_plan_rules(self):
        session,report,trace,*_=self.forrest_opening()
        first=report['tracks'][0]
        session.update(order=[],candidates=[first],phase='catalog-ready')
        with self.assertRaisesRegex(ValueError,'2–12 distinct'):
            session.plan([first['id']])
        for options in (
            {'expected_session_id':'replaced session','expected_folder':session.folder['id']},
            {'expected_session_id':session.state['id'],'expected_folder':identity('replaced folder')},
        ):
            with self.assertRaisesRegex(ValueError,'cannot start'):
                session.start_rolling_opening(first['id'],startup_id='a'*32,**options)
        self.assertEqual(session.snapshot()['order'],[])
        self.assertEqual(trace,[])

    def test_single_opening_accepts_only_a_small_measured_native_tempo_settlement(self):
        initial_bpm = 112.63887786865234
        settled_bpm = 112.41397094726562
        for outcome in ('settlement','right deck settlement','operator pitch','late pitch','mismatched spare','changed recording',
                        'operator loop','stalled playhead','large change','early forward seek',
                        'late forward seek','late backward seek'):
            with self.subTest(outcome=outcome):
                _, report, _=fixture(1)
                measured = report['tracks'][0]
                exact = identity('netsearch://ap401961622')
                live_bpm = 111.9 if outcome=='large change' else settled_bpm
                measured.update(id='virtualdj:'+exact,bpm=live_bpm,engine={'selection_id':exact})
                if outcome=='mismatched spare':
                    measured['bpm'] += .1
                cue = measured['cueCandidates'][0]
                cue.update(entryBeat=0,entrySeconds=0,exitBeat=112,endBeat=144,
                           exitSeconds=112*60/settled_bpm,endSeconds=144*60/settled_bpm)
                order = [{**measured,'bpm':initial_bpm}]
                session = DJSession(threading.Lock())
                self.addCleanup(session.crate.close)
                startup = {'id':'opening','status':'analyzing','playingAt':1.,'entryBeat':0.,
                           'entrySeconds':0.,'targetBpm':initial_bpm}
                opening_deck=2 if outcome=='right deck settlement' else 1
                if opening_deck==2:
                    startup['deck']=opening_deck
                session.state['copilot'].update(mode='leading',held=False)
                session.update(order=order,active=True,phase='playing',startedAt=1.,startup=startup.copy(),
                               rollingQueue={'status':'ready'},entryCadence=[60,30],secondsPerTrack=30)
                observations = []

                def observe():
                    sample = len(observations)
                    beat_step = .25 * sample
                    position_step = beat_step * 60 / live_bpm
                    if outcome=='stalled playhead':
                        beat_step = position_step = 0
                    if (outcome=='early forward seek' and sample==1
                            or outcome=='late forward seek' and sample==2):
                        beat_step, position_step = 16, 16 * 60 / live_bpm
                    if outcome=='late backward seek' and sample==2:
                        beat_step, position_step = -9.25, -4.75
                    reading = {'deck':opening_deck,'id':measured['id'],'playing':True,'bpm':live_bpm,
                               'beatPosition':60.5+beat_step,'position':52.6+position_step}
                    observations.append(reading)
                    session.update(telemetry={'decks':[reading],'crossfader':float(opening_deck-1)})
                    return reading, 190.

                def read(_client,field,deck):
                    self.assertEqual(deck,opening_deck)
                    values = {'original_bpm':live_bpm,'playing':True,'loop_active':outcome=='operator loop',
                              'selection_id':identity('different track') if outcome=='changed recording' else exact,
                              'pitch_slider':.503 if (outcome=='operator pitch'
                                                     or outcome=='late pitch' and len(observations)>=2) else .5}
                    return values[field]

                job = Mock(done=True,error=None,cache={},result=[measured],
                           snapshot=Mock(return_value={'message':'Exact recording measured.'}))
                client = Mock()
                with (patch('hyphy_engine.opening_playback.BackgroundAnalysis',return_value=job),
                      patch('hyphy_engine.cue_planner.verify_receipts'),
                      patch.object(session,'read',side_effect=read),
                      patch.object(session,'send') as send,
                      patch.object(session,'sleep')):
                    if outcome in ('settlement','right deck settlement'):
                        _, plan, _, window = prepare_rolling_opener(
                            session,client,session.snapshot(),startup,order,observe,None)
                        self.assertEqual(plan['targetBpm'],settled_bpm)
                        self.assertEqual(plan['tempoSchedule'][0]['fromBpm'],settled_bpm)
                        self.assertTrue(plan['applied'])
                        self.assertEqual(window['entryBeat'],0)
                        self.assertEqual(session.state['startup']['status'],'ready')
                        self.assertEqual(session.state['startup']['targetBpm'],settled_bpm)
                        self.assertEqual(len(observations),3)
                    else:
                        reason = ('opening playhead did not advance continuously'
                                  if 'seek' in outcome or outcome=='stalled playhead' else 'Opening tempo changed')
                        with self.assertRaisesRegex(OpeningHandoffHeld,reason):
                            prepare_rolling_opener(session,client,session.snapshot(),startup,order,observe,None)
                        self.assertEqual(session.state['startup']['status'],'handoff-held')
                        self.assertEqual(session.state['startup']['targetBpm'],initial_bpm)
                        self.assertIsNone(session.state['executionPlan'])
                    send.assert_not_called()
                    client.assert_not_called()
                self.assertTrue(session.state['telemetry']['decks'][0]['playing'])

    def test_curated_opening_binds_optional_cadence_before_start(self):
        for value, expected in (('', None), ('30, 60', [30, 60]), ('20,60', None), ('bad', None)):
            with self.subTest(value=value):
                session, report, trace, *_ = self.forrest_opening()
                selection_id = identity('netsearch://bp101')
                first = {**report['tracks'][0], 'id':'virtualdj:'+selection_id,
                         'catalog':{'provider':'beatport', 'track_id':'101'},
                         'engine':{'selection_id':selection_id, 'folder_id':session.folder['id']}}
                session.update(order=[], candidates=[first], phase='catalog-ready')
                with (patch.dict(os.environ, HYPHY_ENGINE_ROLLING_ENTRY_CADENCE=value),
                      patch.object(session, 'start') as start):
                    def admit():
                        return session.start_rolling_opening(first['id'], startup_id='a'*32,
                            expected_session_id=session.state['id'], expected_folder=session.folder['id'],
                            curator_artist='Dom Dolla')

                    if value and expected is None:
                        with self.assertRaisesRegex(ValueError, 'one to eight comma-separated intervals'):
                            admit()
                        start.assert_not_called()
                        self.assertEqual(session.snapshot()['order'], [])
                    else:
                        admit()
                        self.assertEqual([track['id'] for track in session.snapshot()['order']], [first['id']])
                        self.assertEqual(session.rolling_queue_snapshot()['curatorOpeningArtist'],'Dom Dolla')
                        start.assert_called_once_with(immediate=True, initialize_mixer=True, rolling_queue=True,
                            startup_id='a'*32, _single_rolling_opener=True,
                            **({'entry_cadence':expected} if expected else {}))
                    self.assertFalse(trace)

    def test_restored_booth_preference_overrides_curator_environment_after_an_explicit_save(self):
        for mode,intervals,seconds in ((None,[30,60],75),('measured',None,120),('test-60',None,60)):
            with self.subTest(mode=mode):
                session,report,trace,*_=self.forrest_opening()
                selection_id=identity('netsearch://bp101')
                first={**report['tracks'][0],'id':'virtualdj:'+selection_id,
                       'catalog':{'provider':'beatport','track_id':'101'},
                       'engine':{'selection_id':selection_id,'folder_id':session.folder['id']}}
                session.update(order=[],candidates=[first],phase='catalog-ready',secondsPerTrack=75)
                agent=dj_agent.DJAgent(session,evaluator=Mock())
                agent.restore_settings()
                if mode is not None:
                    expected=agent.snapshot()['settings']['expected']
                    agent.settings_action('pacing',{'kind':'mixCadence','value':mode},expected)
                with (patch.dict(os.environ,HYPHY_ENGINE_ROLLING_ENTRY_CADENCE='30,60'),
                      patch.object(session,'start') as start):
                    session.start_rolling_opening(first['id'],startup_id='a'*32,
                        expected_session_id=session.state['id'],expected_folder=session.folder['id'])
                    self.assertEqual(start.call_args.kwargs.get('entry_cadence'),intervals)
                self.assertEqual(session.snapshot()['secondsPerTrack'],seconds)
                self.assertFalse(trace)

    def test_a_new_unscoped_set_drops_the_previous_curated_artist(self):
        session, _, _, _, _ = self.setup_session()
        session.update(curatorOpeningArtist='Dom Dolla')
        with patch.object(session,'_launch') as launch:
            session.start(immediate=True,rolling_queue=True)
        launch.assert_called_once()
        self.assertIsNone(session.rolling_queue_snapshot().get('curatorOpeningArtist'))

    def test_play_precedes_analysis_and_only_opening_pair_blocks_first_handoff(self):
        self.check_opening('leading')

    def test_fast_opening_preserves_mixing_only_while_preparing_spare_decks(self):
        self.check_opening('mix')

    def test_timed_opening_edition_omission_keeps_exact_start_receipt_and_live_controls(self):
        for change in (None, 'sparse', 'operator', 'pin', 'late-pin', 'late-unpin', 'reorder-off', 'queue-changed'):
            with self.subTest(change=change):
                s, report, trace, _, _ = self.setup_session()
                tracks = s.snapshot()['order']
                tracks[1].update(title='JESUS IS COMING BACK SOON', artist='Forrest Frank')
                repeated = {**tracks[1], 'id':'virtualdj:'+identity('lofi'), 'title':'JESUS IS COMING BACK SOON (LOFI)',
                            'artist':'Forrest Frank & The Figs', 'engine':{'selection_id':identity('lofi')}}
                later = {**tracks[2], 'id':'fourth', 'title':'Fourth song'}
                tail = [] if change=='sparse' else [tracks[2],later]
                requested = [*tracks[:2],repeated,*tail]
                requested_ids = [row['id'] for row in requested]
                s.update(candidates=requested)
                s.plan(requested_ids,source='operator' if change=='operator' else 'planner')
                if change in ('pin','late-unpin'):
                    s.set_pins([repeated['id']])
                s.update(entryCadence=[30],rollingQueue={'status':'ready'})
                job = Mock(done=True,error=None,cache={},result=copy.deepcopy(report['tracks'][:2]),
                           snapshot=Mock(return_value={'message':'Checked','status':'ready'}))
                independent = {'id':'new-staged-edit','status':'needs-analysis','tracks':tracks}

                def during_analysis(*_args):
                    self.assertEqual(trace.count('deck 1 play'),1)
                    if change=='late-pin':s.set_pins([repeated['id']])
                    if change=='late-unpin':s.set_pins([])
                    if change=='reorder-off':s.set_reorder_preference(False)
                    if change=='queue-changed':
                        s.update(queuedUpdate=independent)
                    return job

                with (patch('hyphy_engine.opening_playback.BackgroundAnalysis',side_effect=during_analysis),
                      patch('hyphy_engine.opening_playback.TransitionMixer') as mixer,
                      patch('hyphy_engine.cue_planner.verify_receipts')):
                    mixer.return_value.baselines={}
                    if change=='queue-changed':
                        with self.assertRaisesRegex(OpeningHandoffHeld,'new queue stays in place'):
                            start_and_prepare(s,None,s.snapshot()['order'])
                        self.assertEqual(s.state['queuedUpdate'],independent)
                        self.assertNotIn('timedEditionOmission',s.state['startup'])
                        self.assertTrue(s.state['telemetry']['decks'][0]['playing'])
                        continue
                    start_and_prepare(s,None,s.snapshot()['order'])
                state = s.snapshot()
                self.assertEqual([row['id'] for row in state['order']], ['0','1'])
                queued = state['queuedUpdate']
                receipt = state['startup'].get('timedEditionOmission')
                if change in ('operator','pin','late-pin','reorder-off'):
                    expected = requested_ids if change=='reorder-off' else requested_ids[:3]
                    self.assertEqual([row['id'] for row in queued['tracks']],expected)
                    self.assertIsNone(receipt)
                    if change=='reorder-off':self.assertFalse(state['setlist']['allowReorder'])
                    continue
                if change=='sparse':
                    self.assertIsNone(queued)
                    self.assertEqual(state['timedContinuation'],[])
                else:
                    self.assertEqual([row['id'] for row in queued['tracks']],['0','1','2'])
                    self.assertEqual([row['id'] for row in state['timedContinuation']],['fourth'])
                self.assertEqual(receipt['omittedIds'],[repeated['id']])
                self.assertEqual(receipt['retainedIds'],['0','1'] if change=='sparse' else ['0','1','2','fourth'])
                self.assertEqual(state['startup']['skipped'][0]['code'],'duplicate-work-edition')
                self.assertIsNone(s.availability.blocked(repeated['id']))

                agent = dj_agent.DJAgent(s,evaluator=Mock())
                agent.save = Mock()
                request = {'status':'starting','sessionId':state['id'],'revision':agent.state['revision'],
                           'orderIds':requested_ids}
                agent.playback_request = copy.deepcopy(request)
                agent.advance_playback()
                self.assertEqual(agent.playback_request['status'],'playing')
                s.update(startedAt=state['startedAt']+1)
                agent.playback_request = copy.deepcopy(request)
                agent.advance_playback()
                self.assertEqual(agent.playback_request['status'],'failed')

    def test_timed_opening_deferral_preserves_only_a_trusted_operator_edition(self):
        for source in ('operator','planner','unknown','pinned'):
            with self.subTest(source=source):
                s,report,_,_,_=self.setup_session()
                tracks=s.snapshot()['order']
                s.folder={'id':identity('test catalog')}
                for row in tracks:row['genre']='House'
                tracks[0].update(title='House + Disco = Love',artist='Fixture Producer')
                edition={**tracks[0],'id':'virtualdj:'+identity('edition'),'title':'House + Disco = Love (Extended Remix)',
                         'engine':{'selection_id':identity('edition')}}
                alternative={**tracks[0],'id':'virtualdj:'+identity('other'),'title':'Another Work','artist':'Another Producer',
                             'engine':{'selection_id':identity('other'),'folder_id':s.folder['id']}}
                s.update(candidates=[*tracks,edition,alternative])
                s.plan([row['id'] for row in [*tracks,edition]],source='operator' if source=='operator' else 'planner')
                if source=='pinned':s.set_pins([edition['id']])
                s.update(entryCadence=[30,60],rollingQueue={'status':'ready'})
                job=Mock(done=True,error=None,cache={},result=copy.deepcopy(report['tracks'][:2]),
                         snapshot=Mock(return_value={'message':'Checked','status':'ready'}))
                with (patch('hyphy_engine.opening_playback.BackgroundAnalysis',return_value=job),
                      patch('hyphy_engine.opening_playback.TransitionMixer') as mixer,
                      patch('hyphy_engine.cue_planner.verify_receipts')):
                    mixer.return_value.baselines={}
                    start_and_prepare(s,None,s.snapshot()['order'])
                state=s.snapshot()
                deferred=state['timedContinuation']
                self.assertEqual([row['id'] for row in deferred],[edition['id']])
                self.assertEqual(deferred[0]['queueSource'],'operator' if source=='operator' else 'planner')
                if source=='unknown':deferred[0].pop('queueSource')
                # The first staged continuation has been adopted as the pair advances.
                committed=state['queuedUpdate']['tracks']
                s.update(order=committed,index=2,active=True,queuedUpdate=None,timedContinuation=deferred)
                roller=RollingQueue()
                catalog=CatalogSearch(s,['Another Producer'],'','',40,300)
                catalog.timed_scope=timed_catalog_scope(s.snapshot(),s.folder)
                catalog.done=True;catalog.seen={alternative['id']};s.catalog_job=catalog
                roller.tick(s,25)
                pending=s.snapshot()['queuedUpdate']
                chosen=edition['id'] if source in ('operator','pinned') else alternative['id']
                self.assertEqual([row['id'] for row in pending['tracks']],['0','1','2',chosen])
                self.assertEqual(pending['sourceById'][chosen],'operator' if source in ('operator','pinned') else 'planner')
                self.assertEqual(pending.get('rollingTrackId'),None if source in ('operator','pinned') else alternative['id'])

    def check_opening(self,mode):
        s,report,trace,playing,beat=self.setup_session()
        s.state['copilot']['mode']=mode
        class Analysis:
            def __init__(job,session,revision,tracks,cache):
                self.assertTrue(playing[0]);self.assertEqual([t['id'] for t in tracks],['0','1'])
                trace.append('analyze');job.done=False;job.cache={};job.error=None
                job.result=copy.deepcopy(report['tracks'][:2])
            def step(job,c,remaining):job.done=True
            def snapshot(job):return {'message':'Checked','status':'complete','deck':3}
            def close(job,c):trace.append('close-analysis')
        with patch('hyphy_engine.opening_playback.BackgroundAnalysis',Analysis),patch('hyphy_engine.opening_playback.TransitionMixer') as mixer,patch('hyphy_engine.cue_planner.verify_receipts'):
            mixer.return_value.baselines={}
            order,plan,t,window=start_and_prepare(s,None,s.snapshot()['order'])
        self.assertLess(trace.index('deck 1 play'),trace.index('analyze'))
        self.assertLess(trace.index('analyze'),trace.index('prepare-next'))
        self.assertEqual(trace.count('deck 1 play'),1)
        s.match_tempo.assert_not_called()
        self.assertIn('deck 1 pitch 100%', trace[0])
        self.assertFalse(any('deck 1 goto' in c for c in trace[trace.index('deck 1 play')+1:]))
        self.assertTrue(plan['applied']);self.assertEqual(window['entryBeat'],0)
        self.assertEqual([t['id'] for t in order],['0','1'])
        self.assertEqual([t['id'] for t in s.state['queuedUpdate']['tracks']],['0','1','2'])
        self.assertTrue(playing[0]);self.assertEqual(s.state['startup']['status'],'ready')
        self.assertEqual(s.state['copilot']['mode'],mode)
        review=s.state['aiReview']
        recovered=ai_mix.validate_plan({k:review.get(k) for k in ai_mix.PLAN_SCHEMA['properties']},s.state['analysis'],30)
        self.assertEqual(recovered['selections'],review['selections'])
        self.assertEqual(recovered['missingEvidence'],[])

    def test_opening_uses_early_verified_exit_even_if_late_entrance_scores_better(self):
        s,report,_,_,_=self.setup_session()
        first=report['tracks'][0]
        early=first['cueCandidates'][0]
        early['entry']['levelVariationDb']=7
        later={**early,'id':'late','entry':{**early['entry'],'levelVariationDb':0}}
        for field in ('entryBeat','exitBeat','endBeat'):later[field]+=400
        for field in ('entrySeconds','introEndSeconds','exitSeconds','endSeconds'):later[field]+=400*60/155
        first['cueCandidates'].insert(0,later)
        prepared=measured_plan(s.snapshot(),s.state['order'][:2],report['tracks'][:2],{'beatPosition':12,'bpm':155})
        self.assertEqual(prepared['executionPlan']['selections'][0]['id'],early['id'])

    def test_rolling_set_leaves_verified_exit_runway_on_the_incoming_record(self):
        s,report,_,_,_=self.setup_session()
        incoming=report['tracks'][1]
        early=incoming['cueCandidates'][0]
        early['entry']['levelVariationDb']=7
        late=copy.deepcopy(early)
        late['id']='late-quiet-entrance'
        late['entry']['levelVariationDb']=0
        for field in ('entryBeat','exitBeat','endBeat'):late[field]+=320
        for field in ('entrySeconds','introEndSeconds','exitSeconds','endSeconds'):late[field]+=320*60/155
        incoming['cueCandidates'].append(late)
        args=(s.state['order'][:2],report['tracks'][:2],{'beatPosition':12,'bpm':155})
        ordinary=measured_plan(s.snapshot(),*args)
        rolling=measured_plan({**s.snapshot(),'rollingQueue':{'status':'ready'}},*args)
        self.assertEqual(ordinary['executionPlan']['selections'][1]['id'],late['id'])
        self.assertEqual(rolling['executionPlan']['selections'][1]['id'],early['id'])

    def test_analysis_timeout_holds_handoff_without_replaying_or_stopping_opening(self):
        s,_,trace,playing,_=self.setup_session()
        job=Mock(done=True,error='Audio analysis did not settle in time.',analysis_timed_out=True,cache={})
        with patch('hyphy_engine.opening_playback.BackgroundAnalysis',return_value=job),patch('hyphy_engine.opening_playback.TransitionMixer') as mixer:
            mixer.return_value.baselines={}
            with self.assertRaises(OpeningHandoffHeld):start_and_prepare(s,None,s.snapshot()['order'])
        self.assertTrue(playing[0])
        self.assertEqual(s.snapshot()['startup']['status'],'handoff-held')
        self.assertEqual(trace.count('deck 1 play'),1)
        self.assertNotIn('prepare-next',trace)

    def test_playlist_rechecks_physical_spares_before_mixer_setup_and_play(self):
        for stage in ('before setup','before play'):
            with self.subTest(stage=stage):
                s,_,trace,playing,_=self.setup_session()
                native_read=s.read
                spare=[stage=='before setup']

                def read(client, field, deck=None, argument=None):
                    if field=='deck_count':return 4
                    if field=='deck_number':return deck
                    if field=='automix':return False
                    if field=='playing' and deck in (3,4):return spare[0] and deck==4
                    return native_read(client,field,deck,argument)

                def start_spare(_client):
                    spare[0]=True

                with (patch.object(s,'read',side_effect=read),
                      patch('hyphy_engine.opening_playback.BackgroundAnalysis') as job,
                      patch('hyphy_engine.opening_playback.TransitionMixer') as mixer):
                    mixer.return_value.baselines={}
                    mixer.return_value.initialize_opening.side_effect=start_spare
                    with self.assertRaisesRegex(BridgeError,'Pause all VirtualDJ decks'):
                        start_and_prepare(s,None,s.snapshot()['order'][:2],playlist=True)
                    self.assertEqual(mixer.return_value.initialize_opening.call_count,int(stage=='before play'))
                    job.assert_not_called()
                self.assertFalse(playing[0])
                self.assertNotIn('deck 1 play',trace)
                if stage=='before setup':self.assertEqual(trace,[])

    def test_unknown_start_result_never_replays_play_or_starts_analysis(self):
        s,report,trace,playing,beat=self.setup_session()
        send=s.send
        def uncertain(c,v):
            send(c,v)
            if v=='deck 1 play':playing[0]=False
        s.send=uncertain
        with patch('hyphy_engine.opening_playback.BackgroundAnalysis') as job,patch('hyphy_engine.opening_playback.TransitionMixer') as mixer:
            mixer.return_value.baselines={}
            with self.assertRaisesRegex(BridgeError,'No second Play'):start_and_prepare(s,None,s.snapshot()['order'])
            job.assert_not_called()
        self.assertEqual(trace.count('deck 1 play'),1)

    def test_play_flag_with_a_stalled_native_clock_does_not_start_analysis(self):
        s,_,trace,_,beat=self.setup_session()
        send=s.send
        def stalled(client,script):
            send(client,script)
            if script=='deck 1 play':beat[0]=0
        s.send=stalled
        with patch('hyphy_engine.opening_playback.BackgroundAnalysis') as job,patch('hyphy_engine.opening_playback.TransitionMixer'):
            with self.assertRaisesRegex(BridgeError,'playhead did not advance'):
                start_and_prepare(s,None,s.snapshot()['order'])
            job.assert_not_called()
        self.assertEqual(s.snapshot()['startup']['status'],'blocked')
        self.assertIsNone(s.snapshot().get('startedAt'))
        self.assertEqual(trace.count('deck 1 play'),1)

    def test_no_future_measured_exit_never_fabricates_or_seeks_an_exit(self):
        s,report,_,_,_=self.setup_session()
        with self.assertRaisesRegex(ValueError,'no verified exit'):
            measured_plan(s.snapshot(),s.state['order'],report['tracks'],{'beatPosition':120,'bpm':155})

    def test_key_only_refinement_preserves_playing_cues_and_recalculates_future_handoff(self):
        s,report,_,_,_=self.setup_session();_,_,answer=fixture(3)
        review=ai_mix.validate_plan(answer,report,30)
        plan=cue_planner.compile_plan(review,report,s.state['order'],30);plan['applied']=True
        s.update(analysis=report,aiReview=review,executionPlan=plan)
        actual={**s.state['order'][2],'camelot':'3B','key':'C#'}
        with patch('hyphy_engine.cue_planner.verify_receipts'):
            order,prepared=s.refresh_key_plan(s.snapshot(),actual,2)
        self.assertEqual(order[2]['camelot'],'3B')
        self.assertEqual(prepared['executionPlan']['selections'],plan['selections'])
        self.assertEqual(prepared['executionPlan']['transitions'][0],plan['transitions'][0])
        self.assertEqual(prepared['executionPlan']['tempoSchedule'][:2],plan['tempoSchedule'][:2])
        self.assertEqual(s.state['order'][2]['camelot'],'2A')
        for bad in ({**actual,'id':'other'},{**actual,'bpm':160},{**actual,'camelot':None}):
            with self.assertRaises(TrackMetadataChanged):s.refresh_key_plan(s.snapshot(),bad,2)

if __name__=='__main__':unittest.main()
