"""Playlist fixtures preserve the operator's order and issue no real transport."""
import copy
from contextlib import nullcontext
import queue
import re
import threading
import time
import unittest
from unittest.mock import Mock, patch

from hyphy_engine import ai_mix, copilot_commands, cue_planner, tempo_planner
from hyphy_engine.background_analysis import BackgroundAnalysis
from hyphy_engine.catalog import locator_digest, recording_id
from hyphy_engine.dj_bridge import BridgeError
from hyphy_engine.opening_playback import measured_plan
from hyphy_engine.playlists import FixedPlaylist, cadence_for_preparation, loaded_scope, playlist_context
from hyphy_engine.vdj_session import DJSession, RecordingLookupIncomplete
from test_cue_planner import fixture


PATH = 'beatport:/Winter Test'
FOLDER = {'id':locator_digest(PATH), 'name':'Winter Test', 'provider':'beatport'}


def recording(number, *, title=None, bpm=155):
    digest=locator_digest(f'netsearch://bp{10000+number}')
    return {'id':recording_id('virtualdj',digest),'title':title or f'Track {number}','artist':f'Artist {number}',
            'bpm':bpm,'duration':240,'camelot':'8A',
            'engine':{'selection_id':digest,'folder_id':FOLDER['id']},
            'catalog':{'provider':'beatport','track_id':str(10000+number)}}


class SavedPlaylistLoadPeer:
    """Simulate only the exact private-load commands, without an OSC connection."""

    def __init__(self):
        self.folder=PATH
        self.loaded={}
        self.scratch={}
        self.loads=[]
        self.controls={}

    def query(self, script, kind=None):
        if marker:=re.fullmatch(r"get_var '([^']+)'",script):
            return self.scratch[marker[1]]
        if script=='get_browsed_folder_path':return self.folder
        if script=='get_browsed_folder':return FOLDER['name']
        if script=='get_decks':return 4
        if script=='automix':return False
        if match:=re.fullmatch(r'deck ([1-4]) (.+)',script):
            deck=int(match[1])
            loaded=self.loaded.get(deck,'')
            if (deck,match[2]) in self.controls:
                return self.controls[deck,match[2]]
            return {'get_deck':deck,'play':False,'loaded':bool(loaded),'get_filepath':loaded,'volume':0,'pitch':1,
                    'pfl':False,'deck_has_error':False,'effect_active 1':False,
                    'get_effect_name 1':'Fixture Analyzer'}[match[2]]
        raise AssertionError('Unexpected playlist read.')

    def native_deadline(self, cutoff):
        return nullcontext()

    def send_text(self, script, value):
        marker=re.fullmatch(r"set_var '([^']+)'",script)
        if not marker:raise AssertionError('Unexpected playlist scratch field.')
        self.scratch[marker[1]]=value

    def send(self, script):
        if marker:=re.fullmatch(r"set_var '([^']+)' (\d+)",script):
            self.scratch[marker[1]]=int(marker[2])
            return '/fixture'
        load=re.search(r"get_var '([^']+)' & param_cast 'text' & deck ([1-4]) load & set_var '([^']+)' (\d+)",script)
        if not load:raise AssertionError('Only an exact guarded Load may be sent.')
        deck=int(load[2])
        if not script.startswith(f'deck {deck} play ?') or f'deck {deck} loaded' not in script:
            raise AssertionError('The paused target must be checked in the Load script.')
        locator=self.scratch[load[1]]
        self.loaded[deck]=locator
        self.scratch[load[3]]=int(load[4])
        self.loads.append((deck,locator_digest(locator)))
        return '/fixture'


class PlaylistPlaybackTests(unittest.TestCase):

    def test_fixed_playlist_sixty_second_optional_exit_is_scoped_to_the_exact_arrival(self):
        bpm = 122.625
        track_id = recording(8)['id']
        ordinary = {'id':'ordinary-exit','trackId':track_id,'replayVerified':True,
                    'entryBeat':16,'entrySeconds':8,'exitBeat':144,'exitSeconds':72,
                    'endBeat':208,'endSeconds':104,'maxBlendBeats':64}
        extra = {**ordinary,'id':'verified-beat-140','exitReplayVerified':True,
                 'exitBeat':140,'exitSeconds':70,'endBeat':204,'endSeconds':102,
                 'bassBars':{'exit':[[-14,-20,0.]]*16},'highBars':{'exit':[-24]*16}}
        source = {'id':track_id,'variableTempo':False,'cueCandidates':[ordinary],'playlistCadenceExit':{
            'playlistId':'playlist','index':1,'interval':60,'bpm':bpm,'entryCandidateId':ordinary['id'],'cue':extra}}
        row = {'trackId':track_id,'fromBpm':bpm,'toBpm':bpm,'startOffsetBeats':4,
               'durationBeats':0,'settleBeats':8,'maxPitchPercent':8}
        plan = {'applied':True,'selections':[{},ordinary], 'tempoSchedule':[{},row]}
        snapshot = {'index':1,'playlistOwnsQueue':True,'playlist':{'id':'playlist'},
                    'executionPlan':plan,'analysis':{'tracks':[source]},'entryCadence':[60]}
        current = {'id':track_id,'beatPosition':45,'bpm':bpm}

        for blend in (8,16):
            with self.subTest(blend=blend):
                chosen = copilot_commands.retime(snapshot,current,blend,entry_interval=60)
                self.assertEqual((chosen['candidateId'],chosen['mixAtBeat'],chosen['fadeBeats']),
                                 (extra['id'],140,blend))
                self.assertAlmostEqual(chosen['plannedEntryInterval'],60.672782874618)
                self.assertEqual(chosen['cadenceSelection']['selectedExitSource'],'playlist-replay-verified-cadence')
                self.assertEqual(cue_planner.verified_overlap_end(snapshot['analysis'],track_id,chosen,extra_beats=4),
                                 140+blend+4)
        for edit in (
            {'playlistOwnsQueue':False}, {'playlist':{'id':'other'}}, {'entryCadence':[30]},
            {'entryCadence':[30,60],'entryCadenceAnchor':1},
        ):
            with self.subTest(edit=edit):
                window = copilot_commands.retime({**snapshot,**edit},current,16,entry_interval=60)
                self.assertEqual(window['mixAtBeat'],144)
                self.assertAlmostEqual(window['plannedEntryInterval'],62.629969419)
        for scope_edit, cue_edit in (({'entryCandidateId':'another-entry'},{}), ({},{'exitReplayVerified':False}),
                                     ({},{'entryBeat':12}), ({},{'endBeat':148}), ({'bpm':125.},{}),
                                     ({},{'highBars':{}}), ({},{'bassBars':{}})):
            with self.subTest(scope=scope_edit,cue=cue_edit):
                wrong = {**source,'playlistCadenceExit':{**source['playlistCadenceExit'],**scope_edit,
                                                        'cue':{**extra,**cue_edit}}}
                window = copilot_commands.retime({**snapshot,'analysis':{'tracks':[wrong]}},current,16,entry_interval=60)
                self.assertEqual(window['mixAtBeat'],144)
        late = copilot_commands.retime(snapshot,{**current,'beatPosition':133},16,entry_interval=60)
        self.assertEqual(late['mixAtBeat'],144)
        ordinary_already_fits = {**source,'cueCandidates':[{**ordinary,'exitBeat':140,'exitSeconds':70}]}
        preserved = copilot_commands.retime({**snapshot,'analysis':{'tracks':[ordinary_already_fits]}},
                                             current,16,entry_interval=60)
        self.assertEqual(preserved['candidateId'],ordinary['id'])

        reserved = {**ordinary,'id':'exact-reserved-exit','exitReplayVerified':True,
                    'exitBeat':164,'exitSeconds':82,'endBeat':228,'endSeconds':114}
        ramp = {**row,'durationBeats':36,'toBpm':124}
        reserved_plan = {**plan,'tempoSchedule':[{},ramp],'playlistDepartureExits':{track_id:reserved['id']}}
        reserved_source = {**source,'cueCandidates':[ordinary,reserved]}
        reserved_state = {**snapshot,'executionPlan':reserved_plan,
                          'analysis':{'tracks':[reserved_source],'playlistDepartureExits':{track_id:reserved['id']}}}
        exact_window = copilot_commands.retime(reserved_state,current,16,entry_interval=60,
                                                minimum_exit_beat=164,latest_beat=164)
        self.assertEqual((exact_window['candidateId'],exact_window['mixAtBeat']), (reserved['id'],164))

    def test_optional_cadence_scope_requires_one_exact_playlist_append_and_inherited_flat_tempo(self):
        prior,next_track = recording(1,bpm=123),recording(2,bpm=126)
        row = {'trackId':prior['id'],'fromBpm':122.625,'toBpm':122.625,'durationBeats':0,'maxPitchPercent':8}
        plan = {'applied':True,'tempoSchedule':[row]}
        pending = {'playlistId':'playlist','tracks':[prior,next_track]}
        for mode in ('saved','smart-shuffle'):
            with self.subTest(mode=mode):
                snapshot = {'order':[prior],'active':True,'playlistOwnsQueue':True,'executionPlan':plan,
                            'playlist':{'id':'playlist','orderMode':mode},'entryCadence':[30,60]}
                self.assertEqual(cadence_for_preparation(snapshot,pending,next_track,'playlist'),
                                 {'playlistId':'playlist','index':1,'interval':60,'bpm':122.625,'cadenceRevision':None})
                for changes in ({'playlistOwnsQueue':False}, {'entryCadenceAnchor':1},
                                {'executionPlan':{**plan,'tempoSchedule':[{**row,'durationBeats':36}]}}):
                    self.assertIsNone(cadence_for_preparation({**snapshot,**changes},pending,next_track,'playlist'))
                self.assertIsNone(cadence_for_preparation(snapshot,{**pending,'playlistDeparture':True},next_track,'playlist'))
                self.assertIsNone(cadence_for_preparation(snapshot,pending,{**next_track,'bpm':150},'playlist'))
                self.assertIsNone(cadence_for_preparation(snapshot,pending,next_track,'foreign'))

    def test_background_fixed_playlist_witness_stays_out_of_direct_replay_cache(self):
        previous, track = recording(1,bpm=123),recording(2,bpm=126)
        records = [previous,track]
        playlist = FixedPlaylist.create(playlist_id='fixture-cadence',folder=FOLDER,records=records,
                                        session_id=self.session.state['id'],loaded_scope=loaded_scope(self.session.state))
        self.session.fixed_playlist = playlist
        self.session.active_playlist_id = playlist.id
        pending = {'id':'fixture-revision','tracks':records,'playlistId':playlist.id}
        self.session.update(order=[previous],candidates=records,active=True,phase='playing',queuedUpdate=pending,
                            playlist=playlist.status(),entryCadence=[30,60],secondsPerTrack=60,
                            executionPlan={'applied':True,'tempoSchedule':[{
                                'trackId':previous['id'],'fromBpm':122.625,'toBpm':122.625,
                                'durationBeats':0,'maxPitchPercent':8}]})
        samples, report, _ = fixture(1,seconds=60)
        evidence = {**report['tracks'][0],'id':track['id'],'bpm':track['bpm'],'variableTempo':False}
        ordinary = evidence['cueCandidates'][0]
        scope = {'playlistId':playlist.id,'index':1,'interval':60,'bpm':122.625,'cadenceRevision':None}
        optional = {**ordinary,'id':'playlist-only-native-proof','exitReplayVerified':True,
                    'playlistCadence':{**scope,'entryCandidateId':ordinary['id']}}
        job = BackgroundAnalysis(self.session,pending['id'],[track],deck=3)
        job.authorize = Mock()
        with (patch.object(DJSession,'analyze_deck',return_value=track),
              patch('hyphy_engine.background_analysis.track_analysis',return_value={'tracks':[evidence]}),
              patch('hyphy_engine.background_analysis.scan_track') as scan,
              patch.object(DJSession,'measure_cues',return_value=[copy.deepcopy(ordinary),optional]) as measure):
            job.run()
            self.assertEqual(measure.call_args.kwargs['playlist_cadence'],scope)
            scan.assert_not_called()
        self.assertIsNone(job.error)
        self.assertEqual(job.result[0]['playlistCadenceExit']['cue']['id'],optional['id'])
        self.assertEqual(job.result[0]['cueCandidates'],[ordinary])
        self.assertNotIn('playlistCadenceExit',job.cache[track['id']])

        replay = BackgroundAnalysis(self.session,pending['id'],[track],cache=job.cache,deck=3)
        replay.authorize = Mock()
        with (patch.object(cue_planner,'measured_rows',return_value=samples),
              patch.object(DJSession,'analyze_deck') as analyze, patch.object(DJSession,'measure_cues') as measure):
            replay.run()
            analyze.assert_not_called()
            measure.assert_not_called()
        self.assertIsNone(replay.error)
        self.assertNotIn('playlistCadenceExit',replay.result[0])
    def setUp(self):
        self.session=DJSession(threading.Lock())
        self.addCleanup(self.session.crate.close)
        self.session.state['phase']='stopped'
        self.prior=recording(91)
        self.session.state['order']=[self.prior]
        self.rows=[recording(1),recording(2),recording(3)]
        self.native=Mock()
        self.statuses={'deck_count':4,'automix':False,'playing':False}
        self.read=self.enterContext(patch.object(self.session,'read',side_effect=lambda peer,verb,deck=None:
                                                deck if verb=='deck_number' else self.statuses[verb]))

    def load(self, reader, **options):
        session=self.session
        def inline(work, phase, *, on_read_exit):
            session.state.update(active=True,phase=phase)
            try:work(self.native)
            finally:
                on_read_exit()
                session.state['active']=False
        with (patch.object(session.catalog,'read_playlist',side_effect=reader) as catalog,
              patch.object(session,'_launch',side_effect=inline)):
            result=session.load_playlist(PATH,playlist_context(session.state),**options)
            catalog.assert_called_once()
        return result

    def finish_worker(self):
        self.session.worker.join(2)
        self.assertFalse(self.session.worker.is_alive())
        result=self.session.snapshot()
        self.assertFalse(result['active'])
        return result

    def own_playlist(self):
        preview=self.load(lambda *args,**kwargs:(FOLDER,self.rows))
        with patch.object(self.session,'start',return_value={'phase':'loading'}):
            self.session.start_playlist({'sessionId':preview['id'],'playlistId':preview['playlist']['id']})
        self.session.state.update(active=True,phase='loading',index=0)
        self.assertFalse(self.session.positions)
        return preview['playlist']['id']

    def test_load_verifies_all_native_decks_and_preserves_prior_queue_without_play(self):
        result=self.load(lambda peer,path,**kwargs:(FOLDER,self.rows))
        self.assertEqual(result['playlist'],{'id':result['playlist']['id'],'name':'Winter Test','count':3,
                                            'status':'ready','position':0,'ownsQueue':False,
                                            'orderMode':'saved','message':'Ready to mix the saved playlist in order.'})
        self.assertEqual(result['playlistOrderModes'],['saved','smart-shuffle'])
        self.assertFalse(result['playlistOwnsQueue'])
        self.assertEqual(result['order'],[self.prior])
        self.assertEqual(result['phase'],'stopped')
        self.native.send.assert_not_called()
        self.assertEqual([args.args[-1] for args in self.read.call_args_list if args.args[1]=='playing'],
                         [1,2,3,4,1,2,3,4])
        self.assertEqual(self.session.fixed_playlist.ids,tuple(row['id'] for row in self.rows))

    def test_load_refusal_is_explicit_and_keeps_the_existing_queue(self):
        for case in ('catalog incomplete','duplicate exact row','missing tempo'):
            with self.subTest(case=case):
                def reader(*args,**kwargs):
                    if case=='catalog incomplete':
                        raise BridgeError('Only part of the source could be read.')
                    if case=='duplicate exact row':
                        return FOLDER,[*self.rows,self.rows[0]]
                    return FOLDER,[*self.rows,recording(4,bpm=None)]
                result=self.load(reader)
                self.assertEqual(result['playlist']['status'],'error')
                self.assertEqual(result['playlist']['count'],0)
                self.assertEqual(result['order'],[self.prior])
                self.native.send.assert_not_called()

    def test_start_accepts_only_the_loaded_scope_and_opts_into_regular_measured_mix(self):
        result=self.load(lambda *a,**k:(FOLDER,self.rows))
        expected={'sessionId':result['id'],'playlistId':result['playlist']['id']}
        session=self.session
        with patch.object(session,'start',return_value={'phase':'loading'}) as start:
            with self.assertRaisesRegex(ValueError,'matching paused playlist'):
                session.start_playlist({**expected,'playlistId':'stale'})
            start.assert_not_called()
            session.start_playlist(expected)
            start.assert_called_once_with(immediate=True,initialize_mixer=True,opening_variety=False,
                                          _fixed_playlist=session.fixed_playlist)
        self.assertEqual([row['id'] for row in session.state['order']],[row['id'] for row in self.rows[:2]])
        self.assertEqual(session.state['setlist']['allowReorder'],False)
        self.assertTrue(session.snapshot()['playlist']['ownsQueue'])
        for phase,status in (('playing','playing'),('stopped','stopped'),('completed','completed'),('takeover','error')):
            session.state.update(phase=phase,index=1)
            view=session.snapshot()['playlist']
            self.assertTrue(view['ownsQueue'])
            self.assertEqual(view['position'],2)
            self.assertEqual(view['status'],status)

    def test_newly_prepared_set_cannot_be_replaced_by_a_loaded_playlist(self):
        result=self.load(lambda *a,**k:(FOLDER,self.rows))
        expected={'sessionId':result['id'],'playlistId':result['playlist']['id']}
        session=self.session
        session.state['order']=[recording(92)]
        with self.assertRaisesRegex(ValueError,'matching paused playlist'):
            session.start_playlist(expected)
        self.assertEqual(session.state['order'],[recording(92)])

    def test_smart_shuffle_freezes_all_exact_recordings_before_explicit_start(self):
        session=self.session
        source=[recording(i,bpm=122+i%6) for i in range(1,18)]
        ready=self.load(lambda *args,**kwargs:(FOLDER,source),order_mode='smart-shuffle')
        self.assertEqual(ready['playlist']['status'],'ready')
        self.assertEqual(ready['playlist']['orderMode'],'smart-shuffle')
        self.assertEqual(ready['playlist']['count'],len(source))
        self.assertEqual(ready['order'],[self.prior])
        chosen=session.fixed_playlist
        self.assertNotEqual(chosen.ids,tuple(row['id'] for row in source))
        self.assertCountEqual(chosen.ids,[row['id'] for row in source])
        self.native.send.assert_not_called()

        expected={'sessionId':ready['id'],'playlistId':ready['playlist']['id']}
        previous_cadence=session.standing_mix_cadence
        session.standing_mix_cadence='test-60'
        with self.assertRaisesRegex(ValueError,'Mix timing changed'):
            session.start_playlist(expected)
        session.standing_mix_cadence=previous_cadence
        with patch.object(session,'start',return_value={'phase':'loading'}):
            session.start_playlist(expected)
        self.assertEqual(session.snapshot()['playlist']['orderMode'],'smart-shuffle')
        self.assertEqual([row['id'] for row in session.state['order']],list(chosen.ids[:2]))

    def test_smart_shuffle_refuses_unroutable_metadata_and_leaves_prior_set_intact(self):
        source=[recording(1,bpm=90),recording(2,bpm=170),recording(3,bpm=270)]
        result=self.load(lambda *args,**kwargs:(FOLDER,source),order_mode='smart-shuffle')
        self.assertEqual(result['playlist']['status'],'error')
        self.assertEqual(result['playlist']['orderMode'],'smart-shuffle')
        self.assertIn('fits the whole playlist',result['playlist']['message'])
        self.assertFalse(result['playlistOwnsQueue'])
        self.assertEqual(result['order'],[self.prior])
        self.native.send.assert_not_called()

    def test_smart_shuffle_can_append_a_third_track_to_the_real_measured_opening(self):
        session=self.session
        source=[recording(i,bpm=bpm) for i,bpm in enumerate((100,107,112),1)]
        ready=self.load(lambda *args,**kwargs:(FOLDER,source),order_mode='smart-shuffle')
        self.assertEqual(ready['playlist']['status'],'ready')
        chosen=session.fixed_playlist
        self.assertCountEqual(chosen.ids,[row['id'] for row in source])
        self.assertEqual(chosen.tracks[0]['bpm'],107)
        # The old whole-list estimate admitted a route that relies on a ramp
        # the rolling worker never gets to add to its locked opening pair.
        reverse=tuple(reversed(source))
        self.assertTrue(any(row['durationBeats'] for row in tempo_planner.estimate(reverse,120)))
        wrong=chosen.shuffled(reverse,(120,()))

        _,report,_=fixture(seconds=30,count=3)
        base=report['tracks'][0]

        def measured(track):
            reading={**copy.deepcopy(base),**track}
            cue=reading['cueCandidates'][0]
            for key in ('entrySeconds','introEndSeconds','exitSeconds','endSeconds'):
                cue[key]*=155/track['bpm']
            return reading

        for playlist in (wrong,chosen):
            with self.subTest(opener=playlist.tracks[0]['bpm']):
                opening,follow,third=playlist.tracks
                session.fixed_playlist=playlist
                session.active_playlist_id=playlist.id
                session.state.update(active=True,phase='playing',index=0,playlist=playlist.status(),
                    rollingQueue={'status':'ready'},queuedUpdate=None,order=[opening,follow],candidates=[opening,follow],
                    executionPlan=None,analysis=None,aiReview=None,secondsPerTrack=30,
                    setlist={'allowReorder':False,'lockedIds':[],'sourceById':{row['id']:'operator' for row in (opening,follow)}})
                prepared=measured_plan(session.snapshot(),[opening,follow],[measured(opening),measured(follow)],
                                       {'bpm':opening['bpm'],'beatPosition':1})
                prepared['executionPlan']['applied']=True
                session.state.update(prepared)
                frozen=prepared['executionPlan']['tempoSchedule']
                self.assertEqual([row['toBpm'] for row in frozen],[opening['bpm']]*2)
                playlist.tick(session,80)
                queued=session.state['queuedUpdate']
                if playlist is wrong:
                    self.assertIsNone(queued)
                    self.assertEqual(session.snapshot()['playlist']['status'],'error')
                    self.assertIn('Playlist recording 3',session.snapshot()['playlist']['message'])
                    continue
                self.assertEqual([row['id'] for row in queued['tracks']],list(playlist.ids))
                tracks,full=session.fit_background_tracks(session.snapshot(),queued,queued['tracks'],[measured(third)],2)
                self.assertEqual(full['executionPlan']['tempoSchedule'][:2],frozen)
                self.assertEqual([row['toBpm'] for row in full['executionPlan']['tempoSchedule']],[107]*3)
                self.assertEqual([row['id'] for row in tracks],list(playlist.ids))

    def test_new_previews_and_failed_start_preserve_previous_playlist_ownership(self):
        session=self.session
        original=self.load(lambda *args,**kwargs:(FOLDER,self.rows))
        with patch.object(session,'start',return_value={'phase':'loading'}):
            session.start_playlist({'sessionId':original['id'],'playlistId':original['playlist']['id']})
        session.state.update(phase='completed',index=1)
        previous_order=copy.deepcopy(session.state['order'])
        self.assertTrue(session.snapshot()['playlistOwnsQueue'])

        def unreadable(*args,**kwargs):
            loading=session.snapshot(compact=True)
            self.assertEqual(loading['playlist']['status'],'loading')
            self.assertFalse(loading['playlist']['ownsQueue'])
            self.assertTrue(loading['playlistOwnsQueue'])
            raise BridgeError('Only part of the source could be read.')

        result=self.load(unreadable)
        self.assertEqual(result['playlist']['status'],'error')
        self.assertFalse(result['playlist']['ownsQueue'])
        self.assertTrue(result['playlistOwnsQueue'])
        self.assertEqual(result['order'],previous_order)
        with self.assertRaisesRegex(ValueError,'saved playlist play control'):
            session.start()

        replacement=[recording(6),recording(7),recording(8)]
        result=self.load(lambda *args,**kwargs:(FOLDER,replacement))
        self.assertEqual(result['playlist']['status'],'ready')
        self.assertFalse(result['playlist']['ownsQueue'])
        self.assertTrue(result['playlistOwnsQueue'])
        self.assertEqual(result['order'],previous_order)
        with self.assertRaisesRegex(ValueError,'saved playlist play control'):
            session.start()
        with self.assertRaisesRegex(ValueError,'owns the running queue'):
            session.revise_queue([row['id'] for row in previous_order],source='operator')

        expected={'sessionId':result['id'],'playlistId':result['playlist']['id']}
        with patch.object(session,'start',side_effect=BridgeError('Control unavailable.')):
            with self.assertRaisesRegex(BridgeError,'Control unavailable'):
                session.start_playlist(expected)
        after_failure=session.snapshot()
        self.assertFalse(after_failure['playlist']['ownsQueue'])
        self.assertTrue(after_failure['playlistOwnsQueue'])
        self.assertEqual(after_failure['order'],previous_order)

        with patch.object(session,'start',return_value={'phase':'loading'}):
            session.start_playlist(expected)
        current=session.snapshot()
        self.assertTrue(current['playlistOwnsQueue'])
        self.assertTrue(current['playlist']['ownsQueue'])
        self.assertEqual(current['order'],replacement[:2])
        self.assertFalse(session.new_set()['playlistOwnsQueue'])

    def test_read_worker_connect_or_lock_failure_allows_retry_without_changing_retained_queue(self):
        session=self.session
        original=self.load(lambda *args,**kwargs:(FOLDER,self.rows))
        with patch.object(session,'start',return_value={'phase':'loading'}):
            session.start_playlist({'sessionId':original['id'],'playlistId':original['playlist']['id']})
        session.state.update(phase='stopped',index=1,startedAt=10,endedAt=20)
        previous_order=copy.deepcopy(session.state['order'])

        with patch.object(session.catalog,'read_playlist',return_value=(FOLDER,self.rows)) as catalog:
            with session.control_lock:
                with self.assertRaisesRegex(ValueError,'busy'):
                    session.load_playlist(PATH,playlist_context(session.state))
            self.assertTrue(session.snapshot()['playlist']['ownsQueue'])
            with patch.object(session,'connect',side_effect=BridgeError('Native interface unavailable.')) as connect:
                session.load_playlist(PATH,playlist_context(session.state))
                refused=self.finish_worker()
            connect.assert_called_once()
            self.assertEqual(refused['playlist']['status'],'error')
            self.assertIn('verification did not finish',refused['playlist']['message'])
            self.assertTrue(refused['playlistOwnsQueue'])
            self.assertFalse(refused['playlist']['ownsQueue'])
            self.assertEqual((refused['phase'],refused['endedAt'],refused['order']),('stopped',20,previous_order))

            contested=Mock()
            contested.acquire.side_effect=[False,False]
            with (patch.object(session,'observing',True),
                  patch.object(session,'control_lock',contested),
                  patch.object(session,'connect') as connect):
                session.load_playlist(PATH,playlist_context(session.state))
                refused=self.finish_worker()
            connect.assert_not_called()
            self.assertEqual([args.kwargs for args in contested.acquire.call_args_list],
                             [{'blocking':False},{'timeout':3}])
            self.assertEqual(refused['playlist']['status'],'error')
            self.assertTrue(refused['playlistOwnsQueue'])
            self.assertEqual((refused['phase'],refused['endedAt'],refused['order']),('stopped',20,previous_order))
            catalog.assert_not_called()

            with patch.object(session,'connect',return_value=nullcontext(self.native)):
                session.load_playlist(PATH,playlist_context(session.state))
                ready=self.finish_worker()
            catalog.assert_called_once()
        self.assertEqual(ready['playlist']['status'],'ready')
        self.assertEqual((ready['phase'],ready['endedAt'],ready['order']),('stopped',20,previous_order))
        with patch.object(session,'start',return_value={'phase':'loading'}):
            session.start_playlist({'sessionId':ready['id'],'playlistId':ready['playlist']['id']})
        self.assertTrue(session.snapshot()['playlist']['ownsQueue'])

    def test_two_deck_playlist_preview_is_readable_but_start_never_touches_transport(self):
        session=self.session
        self.statuses['deck_count']=2
        preview=self.load(lambda *args,**kwargs:(FOLDER,self.rows))
        self.assertEqual(preview['playlist']['status'],'ready')
        expected={'sessionId':preview['id'],'playlistId':preview['playlist']['id']}
        with (patch.object(session,'connect',return_value=nullcontext(self.native)),
              patch.object(session,'prepare_deck') as prepare, patch.object(session,'execute') as execute):
            session.start_playlist(expected)
            refused=self.finish_worker()
        self.assertEqual(refused['playlist']['status'],'error')
        self.assertIn('needs four VirtualDJ decks',refused['playlist']['message'])
        self.assertIn('silent cue analysis',refused['playlist']['message'])
        prepare.assert_not_called()
        execute.assert_not_called()
        self.native.send.assert_not_called()
        self.native.status.assert_not_called()

    def test_saved_opener_and_cued_recording_load_exactly_without_a_search_cursor(self):
        session=self.session
        owner=self.own_playlist()
        peer=SavedPlaylistLoadPeer()
        with (patch.object(session,'select',side_effect=AssertionError('Unexpected browser search.')),
              patch.object(session,'wait_observed')):
            for deck,track in enumerate(self.rows[:2],1):
                session.load(peer,track,deck,reuse_selected=(deck==1))
            session.load(peer,self.rows[0],2,measured_rearm=True)
            self.assertEqual(peer.loads,[(1,self.rows[0]['engine']['selection_id']),
                                        (2,self.rows[1]['engine']['selection_id']),
                                        (2,self.rows[0]['engine']['selection_id'])])
            with self.assertRaisesRegex(RecordingLookupIncomplete,'outside the prepared'):
                session.load(peer,self.rows[2],2)
            with self.assertRaisesRegex(RecordingLookupIncomplete,'outside the prepared'):
                session.playlist_load_handle(recording(91),owner=owner)
        self.assertTrue(all(value==0 or name.startswith('$hyphy_engine_spare_gate_')
                            for name,value in peer.scratch.items()))

    def test_spare_load_uses_the_staged_playlist_occurrence_and_rechecks_owner_at_dispatch(self):
        session=self.session
        owner=self.own_playlist()
        first,second,third=self.rows
        session.state.update(phase='playing',queuedUpdate={
            'id':'next','playlistId':owner,'tracks':self.rows,'status':'analyzing',
        })
        job=BackgroundAnalysis(session,'next',[third],deck=3)
        job.thread=Mock()
        job.owned=True
        target={'loaded':False,'selectionId':None,'volume':0.,'pitch':1.,'pfl':False}
        peer=SavedPlaylistLoadPeer()
        owned,handle=session.playlist_load_handle(third)
        request={'track':third,'browserEpoch':job.browser_epoch,'folderId':FOLDER['id'],
                 'located':(handle,target),'playlistOwner':owned}

        helper=Mock()
        helper.loader=session.loader
        helper.folder=FOLDER
        helper.locate_for_load.side_effect=AssertionError('Unexpected browser search.')

        def exchange(kind,script,arg,**options):
            response=queue.Queue()
            job.pending.put((kind,script,arg,response))
            job.step(peer,40)
            value=response.get_nowait()
            if isinstance(value,Exception):raise value
            return value

        with patch.object(job,'request',side_effect=exchange),patch.object(job,'wait'):
            job.load(helper,peer,first,3)  # Opening decode can reuse its owned spare for the next row.
            job.load(helper,peer,third,3)  # The later queued row uses the same exact route.
        helper.locate_for_load.assert_not_called()
        self.assertEqual(peer.loads,[(3,first['engine']['selection_id']),(3,third['engine']['selection_id'])])
        self.assertEqual(job.requested_load,third['engine']['selection_id'])

        job.playlist_retry_preflight = Mock(side_effect=BridgeError('The native retry scope changed.'))
        with (patch.object(job,'request',side_effect=exchange),patch.object(job,'wait'),
              self.assertRaisesRegex(BridgeError,'native retry scope changed')):
            job.load(helper,peer,third,3)
        job.playlist_retry_preflight.assert_called_once_with(peer)
        self.assertEqual(len(peer.loads),2)
        job.playlist_retry_preflight = None

        response=queue.Queue()
        peer.loaded.clear()
        job.loaded=None
        session.state['queuedUpdate']=None
        job.pending.put(('load','',request,response))
        job.step(peer,40)
        self.assertIsInstance(response.get_nowait(),RecordingLookupIncomplete)
        self.assertEqual(len(peer.loads),2)
        session.state.update(active=False,phase='stopped')
        with self.assertRaisesRegex(RecordingLookupIncomplete,'playlist changed'):
            job.load(helper,peer,first,3)
        helper.locate_for_load.assert_not_called()

    def test_playlist_retry_rechecks_spare_controls_after_the_playback_pair_check(self):
        session = self.session
        owner = self.own_playlist()
        recording = self.rows[-1]
        session.update(phase='playing',queuedUpdate={
            'id':'next','playlistId':owner,'tracks':self.rows,'status':'analyzing'})
        for change in (None,('volume',.35),('pfl',True),('pitch',.85),
                       ('get_effect_name 1','Echo'),('effect_active 1',True)):
            with self.subTest(change=change):
                peer = SavedPlaylistLoadPeer()
                job = BackgroundAnalysis(session,'next',[recording],deck=3)
                job.thread = Mock()
                job.owned = True
                job.playlist_retry_baseline = {'volume':1.,'pfl':False,'effect':'Fixture Analyzer'}
                job.playlist_retry_cutoff = time.monotonic()+5
                owned,handle = session.playlist_load_handle(recording)
                target = session.loader.paused_target(peer,3)

                def pair_preflight(connection):
                    self.assertIs(connection,peer)
                    if change:
                        control,value = change
                        peer.controls[3,control] = value

                job.playlist_retry_preflight = Mock(side_effect=pair_preflight)
                response = queue.Queue()
                request = {'track':recording,'browserEpoch':job.browser_epoch,'folderId':FOLDER['id'],
                           'located':(handle,target),'playlistOwner':owned}
                job.pending.put(('load','',request,response))
                job.step(peer,40)
                result = response.get_nowait()
                job.playlist_retry_preflight.assert_called_once_with(peer)
                if change:
                    self.assertIsInstance(result,BridgeError)
                    self.assertEqual(peer.loads,[])
                    self.assertEqual(job.load_dispatches,0)
                    self.assertIsNone(job.requested_load)
                else:
                    self.assertIsNone(result)
                    self.assertEqual(peer.loads,[(3,recording['engine']['selection_id'])])
                    self.assertEqual(job.load_dispatches,1)

    def test_playlist_retry_refuses_effect_or_time_change_while_staging_the_locator(self):
        session = self.session
        owner = self.own_playlist()
        recording = self.rows[-1]
        session.update(phase='playing',queuedUpdate={
            'id':'next','playlistId':owner,'tracks':self.rows,'status':'analyzing'})
        for changed in (None,'effect','active-effect','deadline'):
            with self.subTest(changed=changed):
                peer = SavedPlaylistLoadPeer()
                clock = [100.]
                send_text = peer.send_text

                def stage_locator(command,value):
                    send_text(command,value)
                    if changed=='effect':
                        peer.controls[3,'get_effect_name 1']='Echo'
                    elif changed=='active-effect':
                        peer.controls[3,'effect_active 1']=True
                    elif changed=='deadline':
                        clock[0]=105.

                with (patch.object(peer,'send_text',side_effect=stage_locator) as staging,
                      patch('hyphy_engine.background_analysis.time.monotonic',side_effect=lambda:clock[0])):
                    job = BackgroundAnalysis(session,'next',[recording],deck=3)
                    job.thread = Mock()
                    job.owned = True
                    job.playlist_retry_baseline = {'volume':1.,'pfl':False,'effect':'Fixture Analyzer'}
                    job.playlist_retry_preflight = Mock()
                    job.playlist_retry_cutoff = 104.
                    owned,handle = session.playlist_load_handle(recording)
                    target = session.loader.paused_target(peer,3)
                    request = {'track':recording,'browserEpoch':job.browser_epoch,'folderId':FOLDER['id'],
                               'located':(handle,target),'playlistOwner':owned}
                    response = queue.Queue()
                    job.pending.put(('load','',request,response))
                    job.step(peer,40)
                    result = response.get_nowait()
                    staging.assert_called_once()
                    self.assertEqual(peer.scratch['$hyphy_engine_restore_3'],0)
                    if changed:
                        self.assertIsInstance(result,BridgeError)
                        self.assertEqual(peer.loads,[])
                        self.assertEqual(job.load_dispatches,0)
                        self.assertIsNone(job.requested_load)
                        if changed=='deadline':
                            self.assertIn('ran out of preparation time',str(result))
                            with self.assertRaisesRegex(BridgeError,'ran out of preparation time'):
                                job.check()  # Thread-side authorization also rejects the expired lease.
                        else:
                            self.assertIn('preparation effect changed',str(result))
                    else:
                        self.assertIsNone(result)
                        self.assertEqual(peer.loads,[(3,recording['engine']['selection_id'])])
                        self.assertEqual(job.load_dispatches,1)
                        clock[0] = 105.
                        job.check()  # A dispatched Load keeps the ordinary decoder budget.

    def test_fixed_playlist_retries_one_conclusive_isolated_stream_failure(self):
        session = self.session
        owner = self.own_playlist()
        first,second,third = self.rows
        session.pair_decks = (1,2)
        frame = {'crossfader':0.,'decks':[
            {'deck':1,'id':first['id'],'loaded':True,'playing':True,'position':30.,'beatPosition':77.5},
            {'deck':2,'id':second['id'],'loaded':True,'playing':False,'position':20.,'beatPosition':51.6}]}
        read = self.read.side_effect
        self.read.side_effect = lambda peer,verb,deck=None: deck==1 if verb=='playing' else read(peer,verb,deck)
        self.enterContext(patch.object(session,'telemetry',return_value=frame))
        peer = SavedPlaylistLoadPeer()
        planned = {'id':'measured-playlist-plan','applied':True}
        for mode in ('saved-success','shuffle-success','second-rejection','ambiguous-load','preview-only',
                     'cleanup-custody-changed','fingerprint-changed','operator-changed','physical-layout-changed',
                     'native-browser-changed','paused-cue-changed','short-runway'):
            with self.subTest(mode=mode):
                playlist = session.fixed_playlist
                if mode in ('saved-success','shuffle-success'):
                    playlist = FixedPlaylist.create(playlist_id=owner,folder=FOLDER,records=self.rows,
                        session_id=session.state['id'],loaded_scope=loaded_scope(session.state))
                    if mode=='shuffle-success':
                        playlist = playlist.shuffled(tuple(self.rows),timing=(30,(30,60)))
                    session.fixed_playlist = playlist
                session.update(phase='playing',active=True,startedAt=10.,index=0,telemetry=copy.deepcopy(frame),
                               rollingQueue={'status':'ready'},queuedUpdate=None,playlist=playlist.status(),
                               executionPlan=planned,analysis={'tracks':[first,second],'fingerprint':'measured-prefix'})
                playlist.tick(session,40)
                revision = session.state['queuedUpdate']['id']
                self.assertEqual(session.state['queuedUpdate']['tracks'][-1]['id'],third['id'])
                attempts,cleanups = [],[]
                selection = third['engine']['selection_id']

                def step(child,_peer,_slack):
                    attempts.append((child.deck,child.tracks[0]['id']))
                    child.owned = True
                    child.load_dispatches = 1
                    child.requested_load = selection
                    child.baseline = {'volume':1.,'pfl':False,'effect':'Analyzer'}
                    if len(attempts)==1 or mode=='second-rejection':
                        child.error = 'Stream could not be prepared on the analysis deck.'
                        code = 'limited-decoded-audio' if mode=='preview-only' else 'native-stream-rejected'
                        child.exact_track_failure = None if mode=='ambiguous-load' else (third['id'],code)
                    else:
                        self.assertIsNotNone(child.playlist_retry_preflight)
                        child.playlist_retry_preflight(peer)
                        child.result = [third]
                    child.done = True

                def close(child,_peer):
                    if child.owned:
                        cleanups.append(child.deck)
                        child.owned = False
                        child.cleanup_state = {'selectionId':selection,'loadPending':False,'deck':child.deck,
                                               'ownerId':'foreign' if mode=='cleanup-custody-changed' else child.owner_id}

                succeeded = mode.endswith('-success')
                retried = succeeded or mode=='second-rejection'
                fit = Mock(return_value=(self.rows,{'analysis':{'tracks':self.rows}}))
                with (patch.object(BackgroundAnalysis,'step',autospec=True,side_effect=step),
                      patch.object(BackgroundAnalysis,'close',autospec=True,side_effect=close),
                      patch.object(session,'fit_background_tracks',fit),
                      patch.object(session,'verify_analysis_receipts')):
                    session.service_background(peer,40)
                    if mode=='fingerprint-changed':
                        session.state['analysis']['fingerprint']='replaced-analysis'
                    if mode=='operator-changed':
                        session.state['copilot']['selectionEpoch']+=1
                    if mode=='physical-layout-changed':
                        self.statuses['deck_count']=2
                    if mode=='native-browser-changed':
                        peer.folder='beatport:/Other fixture'
                    if mode=='paused-cue-changed':
                        frame['decks'][1]['position']=21.
                    session.service_background(peer,17 if mode=='short-runway' else 40)
                    self.statuses['deck_count']=4
                    peer.folder=PATH
                    frame['decks'][1]['position']=20.
                    if retried:
                        session.service_background(peer,40)
                        session.service_background(peer,40)
                    session.service_background(peer,40)  # A blocked second failure never authorizes a third attempt.
                self.assertEqual(attempts,[(3,third['id'])]*(2 if retried else 1))
                self.assertEqual(cleanups,[3]*(2 if retried else 1))
                pending = session.state['queuedUpdate']
                self.assertEqual(pending['id'],revision)
                self.assertEqual(pending['status'],'ready' if succeeded else 'blocked')
                self.assertEqual(pending.get('playlistStreamRetried',False),retried)
                self.assertEqual(session.state['order'],self.rows[:2])
                self.assertEqual(fit.call_count,int(succeeded))
                self.assertFalse(peer.loads)

    def test_missing_future_provider_handle_blocks_explicit_play_before_any_deck_changes(self):
        session=self.session
        mismatched={**self.rows[2],'catalog':{'provider':'beatport','track_id':'not the same recording'}}
        preview=self.load(lambda *args,**kwargs:(FOLDER,[*self.rows[:2],mismatched]))
        with patch.object(session,'start') as transport:
            with self.assertRaisesRegex(ValueError,'Playlist recording 3 has no verified exact load handle'):
                session.start_playlist({'sessionId':preview['id'],'playlistId':preview['playlist']['id']})
            transport.assert_not_called()
        self.assertEqual(session.snapshot()['order'],[self.prior])

    def terminal_departure_fixture(self, *, later=None, mode='saved'):
        session = self.session
        records = [recording(i,bpm=bpm) for i,bpm in enumerate((126.,126.,126.,127.000885,120.,117.),1)]
        prefix = records[:-1]
        _,report,proposal = fixture(len(records),seconds=60)
        for track,measured,selected in zip(records,report['tracks'],proposal['selections'],strict=True):
            measured.update(id=track['id'],bpm=track['bpm'],title=track['title'],duration=track['duration'])
            selected['trackId'] = track['id']
            cue = measured['cueCandidates'][0]
            cue.pop('trackId',None)  # Raw VirtualDJ candidates belong to the parent track report.
            for key in ('entry','exit','end'):
                cue[key+'Seconds'] = cue[key+'Beat']*60/track['bpm']
            cue['introEndSeconds'] = (cue['entryBeat']+cue['maxBlendBeats'])*60/track['bpm']
        measured_next = report['tracks'].pop()
        proposal['selections'].pop()
        proposal['transitions'].pop()
        for i,transition in enumerate(proposal['transitions']):
            transition.update(fromId=records[i]['id'],toId=records[i+1]['id'],blendBeats=8)
        if later is not None:
            cues = report['tracks'][-1]['cueCandidates']
            earlier = cues[0]
            earlier.update(exitBeat=96.,exitSeconds=48.,endBeat=112.,endSeconds=56.,maxBlendBeats=16)
            cues.append({**earlier,'id':'verified-later-outro','exitBeat':160.,'exitSeconds':80.,
                         'endBeat':176.,'endSeconds':88.,'exitReplayVerified':later})
            cues.append({**earlier,'id':'unverified-exit-near-cadence','exitBeat':188.,'exitSeconds':94.,
                         'endBeat':204.,'endSeconds':102.,'exitReplayVerified':False})
        report.update(targetBpm=126.,fingerprint=cue_planner.fingerprint(report['tracks']),entryCadence=[60],
                      tempoVersion=tempo_planner.VERSION,maxPitchPercent=8,
                      tempoTargets=[{'trackId':row['id'],'bpm':127.000885} for row in prefix])
        review = ai_mix.validate_plan(proposal,report,60)
        plan = cue_planner.compile_plan(review,report,prefix,60)
        report.update(frozenTempo=plan['tempoSchedule'],tempoTargets=None)
        plan = cue_planner.compile_plan(review,report,prefix,60)
        plan['applied'] = True
        playlist = FixedPlaylist.create(playlist_id='fixture-departure',folder=FOLDER,records=records,
                                        session_id=session.state['id'],loaded_scope=loaded_scope(session.state))
        if mode=='smart-shuffle':
            playlist = playlist.shuffled(tuple(records),timing=(60,(60,)))
        session.fixed_playlist = playlist
        session.active_playlist_id = playlist.id
        session.folder = FOLDER
        session.update(order=prefix,candidates=prefix,analysis=report,executionPlan=plan,aiReview=review,
                       active=True,phase='playing',startedAt=10.,secondsPerTrack=60,entryCadence=[60],
                       playlist=playlist.status(),rollingQueue={'status':'ready'},queuedUpdate=None,
                       setlist={'allowReorder':False,'lockedIds':[],'sourceById':dict.fromkeys(playlist.ids,'operator')})
        self.terminal_departure_readback(records,2)
        return playlist,records,plan,measured_next

    def terminal_departure_readback(self, records, index):
        self.session.update(index=index,telemetry={'decks':[
            {'id':records[index]['id'],'playing':True}, {'id':records[index+1]['id'],'playing':False}]})

    def prepare_terminal_departure(self, measured_next):
        pool = Mock(revision=self.session.state['queuedUpdate']['id'],done=True,error=None,cache={},
                    result=[measured_next],timed_scope_revoked=False)
        pool.snapshot.return_value = {'status':'complete','message':'Measured the exact successor.'}
        with patch('hyphy_engine.vdj_session.BackgroundAnalysis',return_value=pool):
            self.session.service_background(self.native,60.)

    def test_playlist_terminal_departure_adopts_the_same_order_and_previous_mix(self):
        session = self.session
        for mode,later in (('saved',None),('smart-shuffle',True)):
            with self.subTest(mode=mode):
                playlist,records,old,measured_next = self.terminal_departure_fixture(later=later,mode=mode)
                boundary = len(records)-2
                playlist.tick(session,60)
                staged = session.state['queuedUpdate']
                self.assertIsNotNone(staged.get('playlistDeparture'))
                self.assertEqual(session.state['executionPlan'],old)
                self.assertEqual(session.state['order'],records[:-1])
                with patch.object(session,'verify_analysis_receipts'):
                    session.update(phase='mixing',telemetry={'decks':[
                        {'id':records[2]['id'],'playing':True},{'id':records[3]['id'],'playing':True}]})
                    self.assertTrue(session.queue_revision_authorized(staged))
                    session.update(phase='playing')
                    self.terminal_departure_readback(records,2)
                    self.prepare_terminal_departure(measured_next)
                    self.assertEqual(session.state['queuedUpdate']['status'],'ready',
                                     session.state['queuedUpdate'].get('error'))
                    self.terminal_departure_readback(records,3)
                    adopted,plan = session.adopt_queue(3)
                self.assertEqual([track['id'] for track in adopted],list(playlist.ids))
                self.assertEqual(plan['selections'][:-1],old['selections'])
                self.assertEqual(plan['transitions'][:-1],old['transitions'])
                self.assertEqual(plan['tempoSchedule'][:boundary],old['tempoSchedule'][:boundary])
                row = plan['tempoSchedule'][boundary]
                self.assertEqual(row['fromBpm'],127.000885)
                self.assertAlmostEqual(row['toBpm'],126.359,places=5)
                self.assertLess(abs(row['toBpm']/records[-1]['bpm']-1),.08)
                self.assertEqual(row['durationBeats'],24)
                if later:
                    self.assertEqual(plan['selections'][boundary]['exitBeat'],96.)
                    self.assertEqual(session.state['analysis']['playlistDepartureExits'],
                                     {records[boundary]['id']:'verified-later-outro'})
                    ready = {**session.snapshot(),'index':boundary}
                    current = {'id':records[boundary]['id'],'beatPosition':72.,'bpm':127.000885}
                    fade = plan['transitions'][boundary]['fadeBeats']
                    tempo = copilot_commands.retime(ready,current,fade,entry_interval=60)
                    self.assertEqual(tempo['entryBeat'],64.)
                    self.assertEqual(tempo['candidateId'],'verified-later-outro')
                    self.assertGreaterEqual(tempo['mixAtBeat'],160.)
                    self.assertLessEqual(tempo['endBeat'],176.)
                    resumed = copilot_commands.retime(ready,current,fade,actual_entry=tempo)
                    self.assertEqual(resumed['candidateId'],'verified-later-outro')
                    too_late = {**current,'beatPosition':175.}
                    self.assertEqual(copilot_commands.continuation_runway(ready['analysis'],too_late),0.)
                    with self.assertRaises(copilot_commands.NoVerifiedHandoff):
                        copilot_commands.retime(ready,too_late,fade,entry_interval=60,actual_entry=tempo,
                                                cadence_stage='later-play-window-retry',dispatch_slack_beats=1)
                    stale = {**tempo,'candidateId':'unverified-exit-near-cadence','mixAtBeat':188.,'endBeat':188.+fade}
                    with self.assertRaises(copilot_commands.NoVerifiedHandoff):
                        copilot_commands.go_handoff(ready,too_late,stale,None)
                    evidence = copy.deepcopy(ready)
                    source = evidence['analysis']['tracks'][boundary]
                    for key,value in (('exitReplayVerified',False),('trackId',records[-1]['id']),('endSeconds',None)):
                        with self.subTest(invalid_cue_field=key):
                            candidate = source['cueCandidates'][1]
                            source['cueCandidates'][1] = {**candidate,key:value}
                            with self.assertRaisesRegex(copilot_commands.NoVerifiedHandoff,'departure exit changed'):
                                copilot_commands.retime(evidence,current,fade,entry_interval=60)
                            with self.assertRaisesRegex(ValueError,'later playlist exit is no longer verified'):
                                cue_planner.compile_plan(evidence['aiReview'],evidence['analysis'],adopted,60)
                            source['cueCandidates'][1] = candidate
                else:
                    self.assertEqual(plan['playlistDepartureExits'][records[boundary]['id']],
                                     plan['selections'][boundary]['id'])
                recompiled = cue_planner.compile_plan(session.state['aiReview'],session.state['analysis'],adopted,60)
                self.assertEqual(recompiled['id'],plan['id'])
                self.native.send.assert_not_called()

    def test_future_playlist_departure_yields_if_the_track_is_live_or_exit_is_unverified(self):
        session = self.session
        for case in ('already-live','audible-tail','unverified-exit','measured-outside-route','changed-analysis','became-live'):
            with self.subTest(case=case):
                playlist,records,old,measured_next = self.terminal_departure_fixture(
                    later=False if case=='unverified-exit' else None)
                boundary = len(records)-2
                if case=='already-live':
                    self.terminal_departure_readback(records,boundary)
                if case=='audible-tail':
                    session.state['telemetry']['decks'].append({'id':records[boundary]['id'],'playing':True})
                playlist.tick(session,60)
                if case=='measured-outside-route':
                    with patch.object(session,'verify_analysis_receipts'):
                        self.prepare_terminal_departure({**measured_next,'bpm':100.})
                    self.assertEqual(session.state['queuedUpdate']['status'],'blocked')
                    self.assertIsNone(session.adopt_queue(session.state['index']))
                    playlist.tick(session,60)
                if case in ('changed-analysis','became-live'):
                    with patch.object(session,'verify_analysis_receipts'):
                        self.prepare_terminal_departure(measured_next)
                        self.assertEqual(session.state['queuedUpdate']['status'],'ready')
                        if case=='changed-analysis':
                            session.state['analysis']['fingerprint']='changed-measurements'
                        else:
                            self.terminal_departure_readback(records,boundary)
                        self.assertIsNone(session.adopt_queue(session.state['index']))
                    playlist.tick(session,60)
                self.assertEqual(session.state['executionPlan'],old)
                self.assertEqual(session.state['order'],records[:-1])
                self.assertEqual(session.state['playlist']['status'],'error')
                self.native.send.assert_not_called()

    def test_exact_prefix_extends_past_twelve_through_measured_queue_adoption(self):
        session=self.session
        originals,report,response=fixture(seconds=30)
        records=[{**originals[0],'id':str(index),'title':f'Record {index}','bpm':155}
                 for index in range(16)]
        report['tracks']=report['tracks'][:2]
        report['fingerprint']=cue_planner.fingerprint(report['tracks'])
        response={**response,'selections':response['selections'][:2],'transitions':response['transitions'][:1]}
        review=ai_mix.validate_plan(response,report,30)
        plan=cue_planner.compile_plan(review,report,records[:2],30)
        plan['applied']=True
        playlist=FixedPlaylist.create(playlist_id='playlist',folder=FOLDER,records=records,
                                      session_id=session.state['id'],loaded_scope=loaded_scope(session.state))
        session.fixed_playlist=playlist
        session.active_playlist_id=playlist.id
        session.state.update(active=True,phase='playing',index=0,playlist=playlist.status(),
                             rollingQueue={'status':'ready'},order=records[:2],candidates=records[:2],
                             executionPlan=plan,analysis=report,aiReview=review,secondsPerTrack=30,
                             setlist={'allowReorder':False,'lockedIds':[],'sourceById':{'0':'operator','1':'operator'}})
        with self.assertRaisesRegex(ValueError,'owns the running queue'):
            session.revise_queue(['0','1','2'],source='operator')
        self.assertFalse(session.queue_revision_authorized({'tracks':records[:3]}))
        self.enterContext(patch.object(session,'verify_analysis_receipts'))
        for next_index in range(2,len(records)):
            with self.subTest(next_index=next_index):
                state=session.state
                state['index']=next_index-2
                playlist.tick(session,80)
                queued=state['queuedUpdate']
                self.assertEqual([track['id'] for track in queued['tracks']],list(playlist.ids[:next_index+1]))
                incoming=copy.deepcopy(report['tracks'][1])
                incoming.update(id=str(next_index),title=records[next_index]['title'])
                tracks,prepared=session.fit_background_tracks(session.snapshot(),queued,queued['tracks'],[incoming],next_index)
                queued.update(status='ready',prepared=prepared,tracks=tracks)
                adopted,_=session.adopt_queue(next_index-2)
                self.assertEqual([track['id'] for track in adopted],list(playlist.ids[:next_index+1]))
        playlist.tick(session,80)
        self.assertIsNone(session.state['rollingQueue'])
        self.assertIsNone(session.state['queuedUpdate'])
