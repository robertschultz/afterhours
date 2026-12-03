"""Preserve queue ownership across asynchronous discovery hints."""

from datetime import date, datetime, timedelta, timezone
from importlib.util import find_spec
from threading import Event, current_thread
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from hyphy_engine.catalog import locator_digest
from hyphy_engine.hyphy_curator_refill import (
    HyphyCuratorRefill, PENDING_LOOKUP_SECONDS, PlaybackConstraints, RelatedArtist, SearchMemory,
    exact_playback_constraints, hint_key, hint_scope, observed_house_genre, propose, propose_era,
    propose_native_genre, unqualified_artist,
)
from hyphy_engine.native_sources import linked_apple_recording, native_recording_id
from hyphy_engine.vdj_catalog import VirtualDJCatalog
from hyphy_engine.rolling_queue import RollingQueue, discovery_style


def exact_track(key, artist, provider, provider_id, folder='active'):
    return {'id': 'virtualdj:' + key * 64, 'artist': artist, 'title': key, 'genre': 'house', 'bpm': 124,
            'catalog': {'provider': provider, 'track_id': provider_id},
            'engine': {'selection_id': key * 64, 'folder_id': folder}}


class HyphyCuratorRefillTests(unittest.TestCase):
    @staticmethod
    def observed_ambient_order():
        def observed(number, artist):
            row = exact_track('a',artist,'beatport',str(number))
            identifier = native_recording_id(('beatport',str(number)))
            return {**row, 'id':identifier, 'title':f'Heard recording {number}',
                    'genre':'Ambient House','engineChecked':True,
                    'engine':{**row['engine'],'selection_id':identifier.split(':')[1]}}

        return [observed(1,'Opening Artist'), observed(2,'First Peer'),
                observed(3,'Second Peer'), observed(4,'Another Artist')]

    @unittest.skipUnless(find_spec('hyphy_curator'), 'optional Hyphy Curator is not installed')
    def test_native_genre_hint_keeps_lower_exposure_exact_recording_in_contest(self):
        from hyphy_curator import curation

        if not hasattr(curation,'artist_concentration_penalty'):
            self.skipTest('installed Curator predates the whole-set signal')

        def row(number, artist, bpm):
            found = exact_track('a',artist,'beatport',str(number))
            identifier = native_recording_id(('beatport',str(number)))
            return {**found,'id':identifier,'title':f'Catalog recording {number}','genre':'House','bpm':bpm,
                    'camelot':'8A','duration':290,
                    'engine':{**found['engine'],'selection_id':identifier.split(':')[1]}}

        history = [row(n,'Familiar Artist' if n in (1,3,5) else f'Artist {n}',124) for n in range(1,11)]
        catalog = [row(11,'Familiar Artist',124),row(12,'New Credit',125)]
        native = propose_native_genre(history,('house',),folder='active',tempo=124,max_shift=8,candidates=catalog)
        self.assertEqual([lead['native_reference'] for lead in native],[('beatport','12'),('beatport','11')])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'optional Hyphy Curator is not installed')
    def test_timed_house_refill_can_recover_a_cached_subgenre_without_displacing_a_lead(self):
        from hyphy_curator.catalog import Recording

        order = self.observed_ambient_order()
        state = {'catalogFolder':{'id':'active'},'entryCadence':[30],'index':0}
        ambient = Recording('beatport','5','Far horizon',('Ambient peer',),'',('Ambient House',),124)
        deep = Recording('beatport','6','After dark',('Deep peer',),'',('Deep House',),125)
        for broad in (None,deep):
            with self.subTest(prior_lead=bool(broad)):
                available = (ambient,broad) if broad else (ambient,)
                public = Mock(search_artist=Mock(return_value=available),search_genre=Mock(return_value=()))
                refill = HyphyCuratorRefill(enabled=True,artist_relations=Mock())
                with patch('hyphy_curator.sources.public_catalog_search',return_value=public):
                    self.assertEqual(refill.hints(state,order,'house',()),())
                    rows = refill.future.result(timeout=2)
                self.assertEqual([lead['public_reference'] for lead in rows],[(broad or ambient).ref])
                self.assertEqual(public.search_genre.call_args.args,('house',))
                self.assertEqual(public.search_genre.call_count,1)
                self.assertEqual(public.search_artist.call_count,1)
                self.assertNotIn('native_reference',rows[0])

    def test_timed_house_observed_genre_is_scoped_to_distinct_checked_catalog_records(self):
        order = self.observed_ambient_order()
        state = {'catalogFolder':{'id':'active'},'entryCadence':[30],'index':0}
        exact = hint_key(state,order,'house')
        self.assertEqual(observed_house_genre(state,order,'house'),'ambient house')
        for update in ({'entryCadence':None}, {'index':-1}, {'curatorOpeningGenres':['house']},
                       {'curatorGenrePhase':{'genres':('house',)}}, {'agentDirection':'Play house'},
                       {'rollingEra':{'kind':'era','startYear':1990,'endYear':1999}}):
            with self.subTest(update=update):
                self.assertIsNone(observed_house_genre({**state,**update},order,'house'))
        tail = order[-1]
        for change in ({'artist':'Opening Artist & Another Artist'}, {'engineChecked':False}, {'genre':'Deep House'},
                       {'catalog':{'provider':'beatport','track_id':'9'}},
                       {'engine':{**tail['engine'],'folder_id':'foreign'}}):
            with self.subTest(change=change):
                altered = [*order[:-1],{**tail,**change}]
                self.assertIsNone(observed_house_genre(state,altered,'house'))
                self.assertNotEqual(hint_key(state,altered,'house'),exact)
        self.assertIsNone(observed_house_genre(state,order[:2],'house'))
        self.assertIsNone(observed_house_genre(state,order*4,'house'))

    @unittest.skipUnless(find_spec('hyphy_curator'), 'optional Hyphy Curator is not installed')
    def test_observed_subgenre_keeps_a_corroborated_public_artist_direction(self):
        from hyphy_curator.catalog import Recording
        from hyphy_curator.curation import SetDirection

        ambient = Recording('beatport','5','Far horizon',('Ambient peer',),'',('Ambient House',),124)
        public = Mock(search_artist=Mock(return_value=()),search_genre=Mock(return_value=()))
        memory = SearchMemory(search=public,catalog={ambient.ref:ambient},
                              artist_direction=SetDirection('artist-catalog',('tech house',),124))
        self.assertEqual(propose(self.observed_ambient_order(),'house',(),memory=memory,excluded=(),
                                 requested_artist='Opening Artist',infer_artist_genre=True,
                                 observed_genre='ambient house'),())
        self.assertEqual(public.search_genre.call_args.args,('tech house',))

    @unittest.skipUnless(find_spec('hyphy_curator'), 'optional Hyphy Curator is not installed')
    def test_artist_profile_displaces_an_opener_tag_with_same_budget_and_exact_related_results(self):
        from hyphy_curator.catalog import Recording

        opener = {**exact_track('a','Go Freek, Dom Dolla','beatport','6875201'),
                  'title':'Define (Club Mix)', 'genre':'Mainstage'}
        now = datetime.now(timezone.utc)
        edge = RelatedArtist('John Summit','00000000-0000-0000-0000-000000000002',
            'https://api.listenbrainz.org/1/lb-radio/artist/00000000-0000-0000-0000-000000000001','Dom Dolla',now)

        def recording(i, title, artists, genre, bpm=124):
            return Recording('itunes-store',str(i),title,artists,'',(genre,),bpm)

        found = {
            'Dom Dolla': (
                recording(1,'Define',('Dom Dolla','Go Freek'),'House'),
                recording(2,'You',('Dom Dolla',),'House'),
                recording(3,'Rhyme Dust',('Dom Dolla','MK'),'Dance'),
                recording(4,'Mixed Only (Mixed)',('Dom Dolla',),'Mainstage'),
            ),
            'John Summit': (recording(5,'Make Me Feel',('John Summit',),'Tech House'),
                            recording(6,'Unrelated Club Track',('John Summit',),'Mainstage')),
        }
        catalog = Mock(spec=['search_artist','search_genre'])
        catalog.search_artist.side_effect = lambda artist, **_: found.get(artist, ())
        catalog.search_genre.return_value = ()
        baseline = propose([opener],'mainstage',(edge,),memory=SearchMemory(search=catalog),
                           excluded=(),requested_artist='Dom Dolla')
        self.assertEqual([row['title'] for row in baseline],['Unrelated Club Track'])
        catalog.reset_mock()

        state = {'id':'run','startedAt':1,'curatorOpeningArtist':'Dom Dolla',
                 'agentDirection':'Put on something by Dom Dolla and mix in some related tracks.'}
        refill = HyphyCuratorRefill(enabled=True)
        with patch('hyphy_curator.sources.public_catalog_search',return_value=catalog):
            self.assertEqual(refill.hints(state,[opener],'mainstage',(edge,)),())
            worker = refill.future
            leads = worker.result(timeout=2)
            self.assertEqual({row['title'] for row in leads},{'Make Me Feel','You'})
            self.assertEqual(leads[0]['title'],'Make Me Feel')
            self.assertEqual(refill.artist_genres(state),('house','deep house','tech house'))
            self.assertEqual(hint_scope(state,'mainstage'),hint_scope(state,'house'))
            self.assertEqual(refill.hints(state,[opener],'house',(edge,)),leads)
            self.assertIs(refill.future,worker)
            self.assertEqual(refill.artist_genres({**state,'startedAt':2}),())
            self.assertEqual(refill.artist_genres({**state,'copilot':{'command':{'id':'operator'}}}),())
        self.assertEqual([call.args[0] for call in catalog.search_artist.call_args_list],['Dom Dolla','John Summit'])
        catalog.search_genre.assert_not_called()

    @unittest.skipUnless(find_spec('hyphy_curator'), 'optional Hyphy Curator is not installed')
    def test_artist_profile_keeps_corroborated_gospel_and_rejects_single_or_mixed_style_evidence(self):
        from hyphy_curator.catalog import Recording

        opener = {**exact_track('a','Forrest Frank','beatport','200'),'title':'LEMONADE','genre':'Christian & Gospel'}
        now = datetime.now(timezone.utc)
        edge = RelatedArtist('Related Band','00000000-0000-0000-0000-000000000002',
            'https://api.listenbrainz.org/1/lb-radio/artist/00000000-0000-0000-0000-000000000001','Forrest Frank',now)
        rows = (Recording('itunes-store','1','Good Day',('Forrest Frank',),'',('Christian & Gospel',),125),
                Recording('itunes-store','2','Child of God',('Forrest Frank',),'',('Christian Pop',),124))
        neighbor = (Recording('itunes-store','3','Worship Recording',('Related Band',),'',('Gospel',),124),
                    Recording('itunes-store','4','Deep House Recording',('Related Band',),'',('Deep House',),124))
        catalog = Mock(spec=['search_artist'])
        duplicate = Recording('itunes-store','5','Good Day (Extended Mix)',
                              ('Forrest Frank','Guest Vocalist'),'',('Christian & Gospel',),125)
        mixed = Recording('itunes-store','9','Mixed Recording (Mixed)',('Forrest Frank',),'',('House',),124)
        for profile, expected in ((rows,{'Worship Recording','Good Day','Child of God'}),
                                  ((rows[0],duplicate,mixed),set())):
            with self.subTest(expected=expected):
                memory = SearchMemory(search=catalog)
                catalog.search_artist.side_effect = lambda artist, **_: profile if artist=='Forrest Frank' else neighbor
                leads = propose([opener],'christian and gospel',(edge,),memory=memory,excluded=(),
                                requested_artist='Forrest Frank',infer_artist_genre=True)
                self.assertTrue({row['title'] for row in leads} <= expected)
                self.assertEqual(bool(memory.artist_direction),bool(expected))
                if expected:
                    self.assertEqual(leads[0]['title'],'Worship Recording')
                    self.assertIn('gospel',memory.artist_direction.genres)

    def test_artist_genre_inference_revokes_for_explicit_genre_era_trajectory_and_exclusive_requests(self):
        state = {'curatorOpeningArtist':'Example Artist','agentDirection':'Play Example Artist'}
        self.assertEqual(unqualified_artist(state),'Example Artist')
        for override in ({'curatorOpeningGenres':['tech house']}, {'rollingEra':{'kind':'era'}},
                         {'curatorGenrePhase':{'genres':['techno']}}, {'genreTrajectory':[{'genre':'disco'}]},
                         {'genreRedirect':{'status':'pending'}}, {'agentDirection':'Move to disco music'},
                         {'agentDirection':'Disco music'}, {'agentDirection':'Tech house around Example Artist'},
                         {'agentDirection':'Play Example Artist only'}):
            with self.subTest(override=override):
                self.assertIsNone(unqualified_artist({**state,**override}))

    @unittest.skipUnless(find_spec('hyphy_curator'), 'optional Hyphy Curator is not installed')
    def test_named_scope_can_use_cached_public_native_family_after_profile_miss(self):
        from hyphy_curator.catalog import Recording
        from hyphy_curator.curation import SetDirection

        opener = {**exact_track('a','Daft Punk','beatport','1'),'title':'One More Time','genre':'House'}
        compatible = Recording('itunes-store','2','Eligible recording',('Other artist',),'',('House',),124)
        wrong = Recording('itunes-store','3','Outside family',('Another artist',),'',('Trance',),124)
        for named in (False,True):
            with self.subTest(named=named):
                source = Mock(search_artist=Mock(return_value=()),search_genre=Mock(return_value=()))
                memory = SearchMemory(search=source,catalog={record.ref:record for record in (compatible,wrong)},
                    artist_direction=SetDirection('artist-catalog',('french house',),None))
                leads = propose((opener,),'house',(),memory=memory,excluded=(),requested_artist='Daft Punk',
                    infer_artist_genre=True,named_native_fallback=named)
                self.assertEqual([lead['public_reference'] for lead in leads],[compatible.ref] if named else [])
                self.assertLessEqual(source.search_artist.call_count + source.search_genre.call_count,2)

    def test_native_only_lookup_releases_browser_discovery_after_empty_or_failed_result(self):
        style = 'funky house'
        state = {'curatorOpeningGenres':[style], 'entryCadence':[30,60], 'catalogFolder':{'id':'active'}}
        order = [exact_track('a','Opening Artist','beatport','1')]
        candidate = exact_track('b','Catalog Neighbor','beatport','2')
        public = ({'artist':'Public Artist','title':'Public Lead'},)
        native = ({'artist':'Catalog Neighbor','title':'Exact Lead','native_reference':('beatport','2')},)

        for outcome in ('empty','failed','found'):
            with self.subTest(outcome=outcome):
                clock = [0]
                lookup = Mock(return_value=public)
                refill = HyphyCuratorRefill(lookup=lookup,enabled=True,clock=lambda:clock[0],artist_relations=Mock())
                native_started, finish_native = Event(), Event()

                def rank(*args,candidates,**options):
                    if not candidates:
                        return ()
                    native_started.set()
                    if not finish_native.wait(2):
                        raise AssertionError('Fixture did not release the ranker')
                    if outcome=='failed':
                        raise RuntimeError('Fixture dropped the lookup')
                    return native if outcome=='found' else ()

                with patch('hyphy_engine.hyphy_curator_refill.propose_native_genre',side_effect=rank) as ranker:
                    self.assertEqual(refill.hints(state,order,style,()),())
                    self.assertEqual(refill.future.result(timeout=2),public)
                    clock[0] = PENDING_LOOKUP_SECONDS
                    try:
                        self.assertEqual(refill.ready_native_hints(state,order,style,refresh_candidates=(candidate,)),())
                        self.assertTrue(native_started.wait(1))
                        renewal = refill.future
                        self.assertEqual(refill.hints(state,order,style,()),())
                        self.assertIs(refill.future,renewal)
                        lookup.assert_called_once()
                    finally:
                        finish_native.set()

                    if outcome=='found':
                        self.assertEqual(renewal.result(timeout=2),native)
                        self.assertEqual(refill.hints(state,order,style,()),())
                        self.assertIs(refill.future,renewal)
                        self.assertEqual(refill.ready_native_hints(state,order,style),native)
                        lookup.assert_called_once()
                        continue

                    error = renewal.exception(timeout=2)
                    self.assertEqual(bool(error),outcome=='failed')
                    self.assertEqual(refill.ready_native_hints(state,order,style,refresh_candidates=(candidate,)),())
                    self.assertEqual(refill.hints(state,order,style,()),())
                    standard = refill.future
                    self.assertIsNot(standard,renewal)
                    self.assertEqual(standard.result(timeout=2),public)
                    self.assertEqual(refill.hints(state,order,style,()),public)
                    self.assertEqual(refill.ready_native_hints(state,order,style,refresh_candidates=(candidate,)),())
                    self.assertIs(refill.future,standard)
                    self.assertEqual(lookup.call_count,2)
                    self.assertEqual(sum(bool(call.kwargs['candidates']) for call in ranker.call_args_list),1)

    @unittest.skipUnless(find_spec("hyphy_curator"), "optional Hyphy Curator is not installed")
    def test_explicit_genre_refill_uses_fit_ranked_native_evidence_before_public_lookup(self):
        def recording(number, artist, title, *, genre='Funky House', bpm=124, provider='beatport'):
            prefix = 'bp' if provider == 'beatport' else 'ap'
            digest = locator_digest(f'netsearch://{prefix}{number}')
            return {'id':f'virtualdj:{digest}', 'artist':artist, 'title':title,
                    'genre':genre, 'bpm':bpm, 'camelot':'8A', 'duration':310,
                    'catalog':{'provider':provider,'track_id':str(number)},
                    'engine':{'name':'virtualdj','folder_id':'active','selection_id':digest}}

        opener = recording(10,'Opening Artist','Opener')
        best = recording(11,'Closer Artist','Closest groove')
        next_best = recording(12,'Other Artist','Another groove',bpm=126)
        preview = {**recording(18,'Preview Artist','Preview'),'duration':29}
        blocked = recording(19,'Rejected Artist','Previously rejected')
        wrong_identity = recording(17,'Outside Work','Wrong identity')
        wrong_identity['catalog']['track_id'] = '20'
        observations = [next_best, recording(13,'Opening Artist','Repeated artist'),
                        recording(14,'Outside Genre','Wrong style',genre='Techno'),
                        recording(15,'Apple Artist','Other provider',provider='apple-music'),
                        recording(16,'Fast Artist','Unusable tempo',bpm=153),
                        wrong_identity, preview, blocked, best]
        crate = Mock(opening_style_evidence=Mock(return_value=observations),planner_facts=Mock(return_value=()))
        public = Mock(return_value=())
        refill = HyphyCuratorRefill(lookup=public,enabled=True)
        state = {'curatorOpeningGenres':['funky house'], 'catalogFolder':{'id':'active'},
                 'recordingAvailability':[{'trackId':blocked['id'],'code':'native-stream-rejected'}]}
        self.assertEqual(refill.hints(state,[opener],'funky house',(),crate=crate),())
        self.assertEqual([lead['native_reference'] for lead in refill.future.result(timeout=2)],
                         [('beatport','11'),('beatport','12')])
        public.assert_not_called()
        refill.hints(state,[opener],'funky house',(),crate=crate,
                     searched={'closer artist closest groove','other artist another groove'})
        self.assertEqual(refill.future.result(timeout=2),())
        self.assertEqual(public.call_args.kwargs['phase_genres'],('funky house',))

    @unittest.skipUnless(find_spec('hyphy_curator'), 'optional Hyphy Curator is not installed')
    def test_timed_curator_uses_the_same_protected_tempo_for_working_archive_and_public_leads(self):
        from hyphy_curator.rolling import RollingCurator

        def recording(number, artist, tempo, *, genre='Disco', provider='apple-music'):
            prefix = 'ap' if provider=='apple-music' else 'bp'
            digest = locator_digest(f'netsearch://{prefix}{number}')
            return {'id':f'virtualdj:{digest}', 'artist':artist, 'title':f'Record {number}',
                    'genre':genre, 'bpm':tempo, 'duration':210,
                    'catalog':{'provider':provider,'track_id':str(number)},
                    'engine':{'name':'virtualdj','selection_id':digest,'folder_id':'active'}}

        tempo = 112.41397094726562
        order = [recording(1,'Opening Artist',tempo),recording(2,'Playing Artist',120)]
        before = recording(3,'Fresh Artist',106)
        too_fast = recording(4,'Fast Artist',125)
        over_limit = recording(5,'Near Artist',122)  # Fits 8%, but the protected plan gives 7%.
        observations = [too_fast, over_limit, recording(6,'Playing Artist',106),
                        recording(7,'Wrong Provider',106,provider='beatport'),
                        recording(8,'Wrong Genre',106,genre='Tech House'), before]
        ids = [row['id'] for row in order]
        schedule = [{'trackId':identity,'toBpm':tempo,'maxPitchPercent':7} for identity in ids]
        plan = {'id':'applied','applied':True,'orderIds':ids,'tempoSchedule':schedule}
        state = {'order':order,'active':True,'index':1,'entryCadence':[30,60],'maxTempoShift':7,
                 'curatorOpeningGenres':['disco'],'catalogFolder':{'id':'active'},'executionPlan':plan,
                 'candidates':observations}
        public = Mock(side_effect=AssertionError('Native evidence should supply this exact lead'))
        refill = HyphyCuratorRefill(lookup=public,enabled=True)
        self.assertEqual(refill.hints(state,order,'disco',()),())
        working = refill.future.result(timeout=2)
        self.assertEqual([lead['native_reference'] for lead in working],[('apple-music','3')])
        self.assertEqual(refill.ready_native_hints(state,order,'disco'),working)
        changed = {**state,'executionPlan':{**plan,'tempoSchedule':[schedule[0],{**schedule[1],'toBpm':120}]}}
        self.assertEqual(refill.ready_native_hints(changed,order,'disco'),())
        public.assert_not_called()

        crate = Mock(opening_style_evidence=Mock(return_value=observations),
                     read_exact_metadata=Mock(return_value=(before,)))
        options = {'scope':('archive-test',),'provider':'apple-music','crate':crate,
                   'max_shift':8,'excluded_ids':()}
        self.assertEqual(refill.ready_archive_native_hints(state,order,**options),())
        archived = refill.archive_native_lookup.future.result(timeout=2)
        self.assertEqual(archived,((working[0],before),))
        crate.read_exact_metadata.assert_called_once_with((before['id'],))

        constraints = exact_playback_constraints(state,order)
        with patch.object(RollingCurator,'refill',autospec=True,
                          side_effect=lambda _self,_now,*,prefix,**_options:(prefix,())) as evaluate:
            propose(order,'disco',(),memory=SearchMemory(search=Mock()),excluded=(),constraints=constraints)
        prefix = evaluate.call_args.kwargs['prefix']
        self.assertIsNone(prefix.direction.target_bpm)
        self.assertEqual(prefix.selections[-1].recording.bpm,tempo)
        self.assertEqual(order[-1]['bpm'],120)

    @unittest.skipUnless(find_spec("hyphy_curator"), "optional Hyphy Curator is not installed")
    def test_native_disco_cache_reuses_only_the_affirmative_disco_component(self):
        def track(number, artist, tag):
            digest = locator_digest(f'netsearch://bp{number}')
            return {**exact_track('a',artist,'beatport',str(number)),'id':f'virtualdj:{digest}',
                    'engine':{'selection_id':digest,'folder_id':'active'},'title':f'Record {number}',
                    'genre':tag,'duration':300}

        opener = track(10,'Opening Artist','Nu Disco / Disco')
        ranked = track(11,'New Artist','Nu Disco / Disco')
        decoys = (track(12,'Another Artist','Nu Disco'),track(13,'Another Artist','Nu Disco /// Disco'),
                  track(14,'Another Artist','Funky House / House'),track(15,'Opening Artist','Nu Disco / Disco'))
        crate = Mock(opening_style_evidence=Mock(return_value=[*decoys,ranked]),planner_facts=Mock(return_value=()))
        wanted = dict(folder='active',tempo=124,max_shift=8,crate=crate)
        leads = propose_native_genre([opener],('disco',),**wanted)
        self.assertEqual([(lead['native_reference'],lead['genres']) for lead in leads],
                         [(('beatport','11'),('Nu Disco / Disco','Disco'))])
        crate.opening_style_evidence.assert_called_once_with(('disco','nu disco disco'))
        self.assertEqual(propose_native_genre([opener],('house',),**wanted),())

    def test_related_artist_cache_refresh_never_blocks_playback_and_retains_provenance(self):
        entered, allow_finish = Event(), Event()
        cache = Mock()
        radio = SimpleNamespace(source_url='https://example.test/public-artist', related_artists=(
            ('seed','Original Artist'), ('peer','Related Band'), ('duplicate','Related Band')))
        state = SimpleNamespace(status='missing',radio=None)
        cache.get.side_effect=lambda _:state

        def refresh(name):
            entered.set()
            allow_finish.wait(1)
            state.status='ready'
            state.radio=radio

        cache.refresh.side_effect=refresh
        refill = HyphyCuratorRefill(enabled=True,artist_relations=cache)
        anchors = [{'artist':'Original Artist'}]
        self.assertEqual(refill.related_artists(anchors),())
        self.assertTrue(entered.wait(1))
        self.assertEqual(refill.related_artists(anchors),())
        self.assertEqual(cache.refresh.call_count,1)
        allow_finish.set()
        refill.relation_worker.join(1)
        self.assertEqual(refill.related_artists(anchors),(
            RelatedArtist('Related Band','peer','https://example.test/public-artist','Original Artist'),))

    def test_related_artist_exploration_uses_only_the_existing_refresh_slot(self):
        names = ('Original','Legacy Two','Legacy Three','Legacy Four','Preferred')
        anchors = [{'artist':name} for name in names]
        ready = SimpleNamespace(status='ready',radio=SimpleNamespace(
            source_url='https://example.test/public-artist',related_artists=(('peer','Related Band'),)))
        missing = SimpleNamespace(status='missing',radio=None)
        for ready_names,expected in (((), 'Original'),(('Original',), 'Preferred'), (names[:4],None)):
            with self.subTest(ready_names=ready_names):
                cache = Mock(get=Mock(side_effect=lambda name:ready if name in ready_names else missing))
                refill = HyphyCuratorRefill(enabled=True,artist_relations=cache,clock=lambda:100.)
                with patch('hyphy_engine.hyphy_curator_refill.Thread',
                           side_effect=lambda *,target,**_:Mock(start=Mock(side_effect=target),is_alive=lambda:False)):
                    results = refill.related_artists(anchors,preferred=anchors[-1:])
                    refill.related_artists(anchors,preferred=anchors[-1:])
                if expected is None:
                    cache.refresh.assert_not_called()
                else:
                    cache.refresh.assert_called_once_with(expected)
                self.assertEqual(tuple(edge.anchor for edge in results),('Original',) if ready_names else ())

    def test_current_flag_takes_precedence_over_previous_setting(self):
        for flags, expected in [
            ({}, False),
            ({"AFTERHOURS_ALGORHYTHM": "1"}, True),
            ({"HYPHY_ENGINE_HYPHY_CURATOR": "1"}, True),
            ({"AFTERHOURS_HYPHY_CURATOR": "1"}, True),
            ({"HYPHY_ENGINE_HYPHY_CURATOR": "0", "AFTERHOURS_ALGORHYTHM": "1"}, False),
        ]:
            with self.subTest(flags=flags), patch.dict("os.environ", flags, clear=True):
                self.assertEqual(HyphyCuratorRefill().enabled, expected)

    @unittest.skipUnless(find_spec("hyphy_curator"), "optional Hyphy Curator is not installed")
    def test_installed_curator_returns_a_catalog_recording_for_native_lookup(self):
        from hyphy_curator.catalog import Recording

        class OfflineCatalog:
            def search_artist(self, artist, *, limit):
                if artist != 'Neighbor':
                    return ()
                return (Recording("fixture", "night", "Open Skies", (artist,),
                                  "https://example.com/night", ("house",), 124),)

        order = [{"id": "first", "artist": "Quay", "title": "Daylight", "genre": "house", "bpm": 124}]
        leads = propose(order, "house", ("Neighbor",), memory=SearchMemory(search=OfflineCatalog()), excluded=())
        self.assertEqual([row["public_reference"] for row in leads], [("fixture", "night")])
        self.assertEqual(leads[0]["title"], "Open Skies")

    @unittest.skipUnless(find_spec("hyphy_curator"), "optional Hyphy Curator is not installed")
    def test_sourced_seed_neighbors_reach_curator_with_original_identity_and_observation(self):
        from datetime import datetime, timezone
        from hyphy_curator.rolling import RollingCurator
        now = datetime.now(timezone.utc)
        seed_id = '11111111-1111-1111-1111-111111111111'
        source = 'https://api.listenbrainz.org/1/lb-radio/artist/'+seed_id
        peer = RelatedArtist('Neighbor','22222222-2222-2222-2222-222222222222',source,'Seed',now)
        other = RelatedArtist('Other peer','33333333-3333-3333-3333-333333333333',source,'Tail',now)
        order = [{'id':'first','artist':'Seed','title':'Opening','bpm':124,'genre':'house'}]
        with patch('hyphy_curator.rolling.RollingCurator', wraps=RollingCurator) as curator:
            propose(order,'house',(peer,other),memory=SearchMemory(search=Mock(search_artist=lambda *a,**k:(),
                    search_genre=None)),excluded=())
        radio = curator.call_args.args[1]
        self.assertEqual((radio.artist_id,radio.artist,radio.source_url,radio.observed_at),(seed_id,'Seed',source,now))
        self.assertEqual(radio.related_artists,((peer.artist_id,'Neighbor'),))

    @unittest.skipUnless(find_spec("hyphy_curator"), "optional Hyphy Curator is not installed")
    def test_requested_artist_owns_refill_radio_ahead_of_the_first_display_credit(self):
        from hyphy_curator.rolling import RollingCurator

        now = datetime.now(timezone.utc)
        dom_id = '11111111-1111-1111-1111-111111111111'
        other_id = '22222222-2222-2222-2222-222222222222'
        source = 'https://api.listenbrainz.org/1/lb-radio/artist/'
        dom = RelatedArtist('Requested neighbor','33333333-3333-3333-3333-333333333333',source+dom_id,'Dom Dolla',now)
        other = RelatedArtist('Co-credit neighbor','44444444-4444-4444-4444-444444444444',source+other_id,'Go Freek',now)
        order = [{'id':'first','artist':'Go Freek, Dom Dolla','title':'Define','bpm':122,'genre':'Mainstage'}]
        catalog = Mock(search_artist=Mock(return_value=()),search_genre=None)
        with patch('hyphy_curator.rolling.RollingCurator', wraps=RollingCurator) as curator:
            propose(order,'mainstage',(dom,other),memory=SearchMemory(search=catalog),excluded=(),
                    requested_artist='Dom Dolla',phase_genres=('tech house',))
        brief, radio = curator.call_args.args[:2]
        self.assertEqual((brief.artist,brief.genres),('Dom Dolla',('tech house',)))
        self.assertEqual((radio.artist_id,radio.artist,radio.source_url),(dom_id,'Dom Dolla',source+dom_id))
        self.assertEqual(radio.related_artists,((dom.artist_id,dom.name),))
        self.assertEqual(catalog.search_artist.call_args_list[0].args,(dom.name,))
        self.assertEqual(order[0]['artist'],'Go Freek, Dom Dolla')

    def test_a_changed_requested_artist_cannot_reuse_an_existing_curator_result(self):
        public = Mock(return_value=())
        refill = HyphyCuratorRefill(lookup=public,enabled=True,artist_relations=Mock())
        order = [{'id':'same-row','artist':'Go Freek, Dom Dolla','title':'Define','bpm':122,'genre':'Mainstage'}]
        original = {'curatorOpeningArtist':'Dom Dolla'}
        refill.hints(original,order,'mainstage',())
        old = refill.future
        old.result(timeout=2)
        refill.hints({'curatorOpeningArtist':'Go Freek'},order,'mainstage',())
        self.assertIsNot(refill.future,old)
        refill.future.result(timeout=2)
        self.assertEqual([call.kwargs['requested_artist'] for call in public.call_args_list],['Dom Dolla','Go Freek'])

    def test_opening_prefetch_prioritizes_the_requested_artist_in_relation_lookup(self):
        curator = Mock(enabled=True)
        curator.related_artists.return_value = ()
        roller = RollingQueue(curator)
        state = {'order':[{'artist':'Go Freek, Dom Dolla','genre':'Mainstage'}],
                 'setlist':{'allowReorder':True},'entryCadence':[30,60],'curatorOpeningArtist':'Dom Dolla'}
        session = Mock(native_analysis=False)
        session.rolling_queue_snapshot.return_value = state
        roller.prefetch_opening_hints(session)
        curator.related_artists.assert_called_once_with(({'artist':'Dom Dolla'},state['order'][0]))
        curator.hints.assert_called_once()
        self.assertEqual(curator.hints.call_args.args[2],'mainstage')

    def test_exact_feedback_uses_only_known_active_catalog_and_verified_aliases(self):
        opener = exact_track('a', 'Opener', 'apple-music', '100')
        blocked = exact_track('b', 'Blocked', 'apple-music', '101')
        foreign = exact_track('c', 'Foreign', 'apple-music', '102', 'other-folder')
        timeout = exact_track('d', 'Uncertain', 'apple-music', '103')
        state = {'catalogFolder': {'id': 'active'}, 'candidates': [blocked, foreign, timeout],
                 'recordingAvailability': [
                     {'trackId': blocked['id'], 'code': 'provider-preview-only'},
                     {'trackId': foreign['id'], 'code': 'native-stream-rejected'},
                     {'trackId': timeout['id'], 'code': 'analysis-timeout'},
                     {'trackId': 'virtualdj:' + 'f' * 64, 'code': 'recording-unavailable'}],
                 'curatorRecordingLinks': [(opener['id'], ('itunes-store', '100')),
                                           (blocked['id'], ('itunes-store', '101'))]}
        feedback = exact_playback_constraints(state, [opener])
        self.assertEqual(feedback.unavailable_recordings, {('apple-music', '101'), ('itunes-store', '101')})

    @unittest.skipUnless(find_spec("hyphy_curator"), "optional Hyphy Curator is not installed")
    def test_installed_curator_filters_exact_record_and_keeps_another_edition(self):
        from hyphy_curator.catalog import Recording
        from hyphy_curator.rolling import RollingCurator
        from hyphy_curator.transition_evidence import PlaybackFeedback

        class OfflineCatalog:
            def search_artist(self, artist, *, limit):
                return ()

        opener = exact_track('a', 'Opener', 'apple-music', '100')
        rows = [Recording('itunes-store', value, 'Shared Track', ('Neighbor',), '', ('house',), 124,
                          version=edition) for value, edition in (('101', 'Radio Edit'), ('102', 'Extended Mix'))]
        state = PlaybackConstraints(
            frozenset({('itunes-store', '101')}),
            ((opener['id'], ('itunes-store', '100')),))
        observed = []
        original = RollingCurator.refill

        def observe(curator, now, **kwargs):
            observed.append((kwargs['prefix'].selections[-1].recording.ref, kwargs['playback_feedback']))
            return original(curator, now, **kwargs)

        with patch.object(RollingCurator, 'refill', observe):
            leads = propose([opener], 'house', (), memory=SearchMemory(
                search=OfflineCatalog(), catalog={entry.ref: entry for entry in rows}), excluded=(),
                constraints=state)
        self.assertEqual(observed, [(('itunes-store', '100'),
                                    PlaybackFeedback(state.unavailable_recordings))])
        self.assertEqual(leads[0]['public_reference'], ('itunes-store', '102'))
        self.assertNotIn(('itunes-store', '101'), [row['public_reference'] for row in leads])

    def test_activity_reports_each_current_lookup_once(self):
        order = [{'id':'one','title':'Song','artist':'Artist'}]
        state = {'id':'set','startedAt':1}
        activity = Mock()
        worker = HyphyCuratorRefill(lambda *_, **kwargs: ({'artist':'Other','title':'Lead'},), enabled=True)
        self.assertFalse(worker.hints(state, order, 'house', (), activity=activity))
        worker.future.result(timeout=2)
        for _ in range(3):
            self.assertTrue(worker.hints(state, order, 'house', (), activity=activity))
        self.assertEqual([call.kwargs['stage'] for call in activity.call_args_list], ['searching','leads'])
        self.assertIn('lead for Hyphy Engine to verify', activity.call_args.args[0])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'optional Hyphy Curator is not installed')
    def test_current_lookup_activity_distinguishes_empty_catalog_rejected_rows_and_source_failure(self):
        from hyphy_curator.catalog import CatalogSearchReceipt, CatalogSearchResult, Recording

        opener = exact_track('a','Opening Artist','beatport','100')
        opener['id'] = native_recording_id(('beatport','100'))
        unrelated = Recording('itunes-store','private-recording-id','Unrelated',('Other Artist',),
                              'https://example.org/catalog?token=secret',('rock',),124)
        state = {'id':'set','startedAt':1}
        for rows, failure, reason in (((), False, 'no-catalog-results'),
                                      ((unrelated,), False, 'no-eligible-leads'),
                                      ((), True, 'providers-unavailable')):
            with self.subTest(reason=reason):
                status = 'unavailable' if failure else 'searched'
                result = CatalogSearchResult(rows, (
                    CatalogSearchReceipt('itunes-store',status,len(rows)),
                    CatalogSearchReceipt('listenbrainz-tags','unsupported',0),
                    CatalogSearchReceipt('https://example.org/?token=secret',status,len(rows)),
                ))
                catalog = Mock(spec=['search_artist'])
                catalog.search_artist.return_value = result
                activity = Mock()
                worker = HyphyCuratorRefill(enabled=True)
                with patch('hyphy_curator.sources.public_catalog_search',return_value=catalog):
                    self.assertFalse(worker.hints(state,[opener],'house',(),activity=activity))
                    if failure:
                        with self.assertRaises(RuntimeError):
                            worker.future.result(timeout=2)
                    else:
                        self.assertEqual(worker.future.result(timeout=2),())
                    for _ in range(2):
                        self.assertFalse(worker.hints(state,[opener],'house',(),activity=activity))
                self.assertEqual(activity.call_count,2)
                receipt = activity.call_args.kwargs['lookupReceipt']
                self.assertEqual(receipt['outcome'],reason)
                self.assertEqual(receipt['returnedCandidates'],len(rows))
                self.assertEqual(receipt['newCatalogCandidates'],len(rows))
                self.assertEqual(receipt['eligibleLeads'],0)
                self.assertEqual(receipt['attempts'][0]['query'],{'kind':'artist','term':'Opening Artist'})
                self.assertEqual(receipt['attempts'][0]['providers'],[
                    {'source':'itunes-store','status':status,'candidates':len(rows)},
                    {'source':'listenbrainz-tags','status':'unsupported','candidates':0},
                ])
                self.assertNotIn('private-recording-id',str(receipt))
                self.assertNotIn('token=',str(receipt))

    @unittest.skipUnless(find_spec('hyphy_curator'), 'optional Hyphy Curator is not installed')
    def test_lookup_receipt_aggregates_already_seen_rows_and_omits_private_seed(self):
        from hyphy_curator.catalog import CatalogSearchReceipt, CatalogSearchResult, Recording

        opener = {'id':'local-private-id','title':'Private Recording','artist':'An Unreleased Demo'}
        candidate = Recording('itunes-store','103','Shareable Title',('Shared Artist',),'',('rock',),124)
        catalog = Mock(spec=['search_artist'])
        catalog.search_artist.return_value = CatalogSearchResult((candidate,), (
            CatalogSearchReceipt('itunes-store','searched',1),
        ))
        state = {'id':'set','startedAt':1}
        worker = HyphyCuratorRefill(enabled=True)
        worker.scope = hint_scope(state,'house')
        worker.memory = SearchMemory(search=catalog,catalog={candidate.ref:candidate})
        activity = Mock()
        excluded = {'shared artist shareable title'}
        worker.hints(state,[opener],'house',(),activity=activity,searched=excluded)
        self.assertEqual(worker.future.result(timeout=2),())
        worker.hints(state,[opener],'house',(),activity=activity,searched=excluded)

        receipt = activity.call_args.kwargs['lookupReceipt']
        self.assertEqual(receipt['attempts'][0]['query'],{'kind':'artist'})
        self.assertEqual(receipt['outcome'],'catalog-duplicates')
        self.assertEqual(receipt['returnedCandidates'],1)
        self.assertEqual(receipt['newCatalogCandidates'],0)
        self.assertEqual(receipt['excludedCatalogCandidates'],1)
        self.assertNotIn('An Unreleased Demo',str(receipt))
        self.assertNotIn('Shareable Title',str(receipt))

    @unittest.skipUnless(find_spec('hyphy_curator'), 'optional Hyphy Curator is not installed')
    def test_lookup_receipt_distinguishes_unusable_public_lead_and_unsupported_genre_source(self):
        from hyphy_curator.catalog import CatalogSearchReceipt, CatalogSearchResult, Recording

        opener = exact_track('a','Opening Artist','beatport','100')
        lead = Recording('itunes-store','103','Public Lead',('Related Artist',),'',('house',),124)
        catalog = Mock(spec=['search_artist','search_genre','supports_genre_refresh'])
        catalog.supports_genre_refresh = False
        catalog.search_artist.return_value = CatalogSearchResult((lead,), (
            CatalogSearchReceipt('itunes-store','searched',1),
        ))
        catalog.search_genre.return_value = CatalogSearchResult((), (
            CatalogSearchReceipt('listenbrainz-tags','unsupported',0),
        ))
        state = {'id':'set','startedAt':1}
        worker = HyphyCuratorRefill(enabled=True)
        activity = Mock()
        with patch('hyphy_curator.sources.public_catalog_search',return_value=catalog):
            worker.hints(state,[opener],'house',(),activity=activity)
            self.assertEqual(len(worker.future.result(timeout=2)),1)
            self.assertFalse(worker.hints(state,[opener],'house',(),activity=activity,
                                         searched={'related artist public lead'}))

        receipt = activity.call_args.kwargs['lookupReceipt']
        self.assertEqual(receipt['outcome'],'leads-already-searched')
        self.assertEqual(receipt['leadsAlreadySearched'],1)
        self.assertEqual(receipt['attempts'][1],{
            'query':{'kind':'genre','term':'house','page':0}, 'status':'unsupported', 'candidates':0,
            'providers':[{'source':'listenbrainz-tags','status':'unsupported','candidates':0}],
        })

    def test_opening_prefetch_reuses_exact_genre_future_after_cue_measurement(self):
        opener = exact_track('a','Opening Artist','beatport','100')
        lead = {'artist':'Different Artist','title':'Next Record'}
        lookup = Mock(return_value=(lead,))
        curator = HyphyCuratorRefill(lookup, enabled=True)
        roller = RollingQueue(curator)
        state = {'id':'set','startedAt':1,'index':0,'entryCadence':[30,60],
                 'order':[opener],'catalogFolder':{'id':'active'},'setlist':{'allowReorder':True},
                 'curatorOpeningGenres':['funky house']}
        session = Mock()
        session.rolling_queue_snapshot.return_value = state
        with patch('hyphy_engine.hyphy_curator_refill.propose_native_genre',return_value=()):
            roller.prefetch_opening_hints(session)
            future = curator.future
            future.result(timeout=2)
            measured = {**state,'order':[{**opener,'engineChecked':True}],
                        'executionPlan':{'id':'measured','applied':True}}
            self.assertEqual(curator.hints(measured,measured['order'],'funky house',(),crate=session.crate),(lead,))
        self.assertIs(curator.future,future)
        self.assertEqual(curator.requested_plan,'measured')
        lookup.assert_called_once()
        self.assertEqual(lookup.call_args.kwargs['phase_genres'],('funky house',))
        session.discover_more.assert_not_called()
        session.start.assert_not_called()

    @unittest.skipUnless(find_spec('hyphy_curator'), 'optional Hyphy Curator is not installed')
    def test_verified_opener_context_runs_after_successor_result_in_discovery_worker(self):
        from hyphy_curator import opening
        from hyphy_engine.curated_opening import catalog_evidence, observe_native_opener

        digest = locator_digest('netsearch://ap123')
        opener = {**exact_track('a','Exact Artist','apple-music','123'), 'id':'virtualdj:'+digest,
                  'title':'Confirmed Opener','genre':'Disco','duration':243.4,'remix':'Original Mix',
                  'engine':{'selection_id':digest,'folder_id':'active'}}
        expected, = catalog_evidence(None,opening.OpeningBrief(genres=('Disco',)),(opener,))
        lead = {'artist':'Different Artist','title':'Next Record'}
        curator = HyphyCuratorRefill(Mock(return_value=(lead,)),enabled=True,artist_relations=Mock())
        roller = RollingQueue(curator)
        session = Mock()
        session.rolling_queue_snapshot.return_value = {
            'id':'set','startedAt':1,'index':0,'entryCadence':[30,60],
            'order':[opener],'active':True,'phase':'playing',
            'catalogFolder':{'id':'active'},'setlist':{'allowReorder':True},
            'curatorOpeningGenres':['disco'],
        }
        caller = current_thread()
        entered, release, exited = Event(), Event(), Event()
        observations = []

        def observe(recording):
            observations.append((recording,current_thread()))
            entered.set()
            release.wait(3)
            exited.set()

        with (patch.object(opening,'observe_opening_context',side_effect=observe,create=True) as observer,
              patch('hyphy_engine.hyphy_curator_refill.propose_native_genre',return_value=())):
            try:
                roller.prefetch_opening_hints(session,verified_opener=True)
                self.assertTrue(entered.wait(2))
                self.assertEqual(curator.future.result(timeout=1),(lead,))
                self.assertFalse(exited.is_set())
                observed, thread = observations[0]
                self.assertEqual(observed,expected)
                self.assertIsNot(thread,caller)
                self.assertEqual(observed.source_url,'')
            finally:
                release.set()
            self.assertTrue(exited.wait(2))
            observe_native_opener({**opener,'catalog':{'provider':'beatport','track_id':'123'}})
            observe_native_opener({**opener,'catalog':None})
            observe_native_opener({**opener,'duration':None})
            observer.assert_called_once_with(expected)
        with patch.object(opening,'observe_opening_context',None,create=True):
            observe_native_opener(opener)
        session.discover_more.assert_not_called()
        session.start.assert_not_called()

    @unittest.skipUnless(find_spec('hyphy_curator'), 'optional Hyphy Curator is not installed')
    def test_dated_continuation_filters_incompatible_and_unsupported_candidates(self):
        from hyphy_curator.catalog import Recording
        from hyphy_curator.opening import DatedRecording, ReleaseEvidence, recommend_opening

        def fact(index, title, artist, *, year=1997, genre='house', bpm=130):
            key=f'10000000-0000-0000-0000-{index:012d}'
            ref=('musicbrainz',key)
            link=f'https://musicbrainz.org/recording/{key}'
            year_start=date(year,1,1)
            return DatedRecording(*ref,title,(artist,),link,(genre,),bpm,released_on=year_start,
                                  release_evidence=ReleaseEvidence(ref,year_start,link,'year'))

        order = [{'id':'prior','title':'Already Heard','artist':'Prior Artist'},
                 {'id':'playing','title':'Current','artist':'Current Artist'}]
        blocked = fact(1,'Bad Decode','Unplayable Artist')
        public = (
            blocked, fact(2,'Already Heard','Prior Artist'), fact(3,'Same Act','Current Artist'),
            fact(4,'Modern','Other',year=2016), fact(5,'Wrong Genre','Other',genre='gospel'),
            fact(6,'Tempo Mismatch','Other',bpm=95), fact(7,'Searched','Other'),
            Recording('beatport','11','Tag Only',('Other',),'',('house',),released_on=date(1997,1,1)),
            fact(8,'Verified Era','Fresh Artist'),
        )
        discover=Mock(return_value=public)
        with patch('hyphy_curator.opening.recommend_opening',
                   side_effect=lambda brief, **kwargs: recommend_opening(brief,discover=discover,**kwargs)):
            result=propose_era(order,(1990,1999,('dance',)),tempo=130,max_shift=8,excluded={'other searched'},
                               constraints=PlaybackConstraints(frozenset({blocked.ref})))
        self.assertEqual([row['title'] for row in result],['Verified Era'])
        self.assertEqual(result[0]['recording_lead'].release_evidence.first_released_on.year,1997)
        brief=discover.call_args.args[0]
        self.assertEqual((brief.genres,brief.start_year,brief.end_year),(('dance',),1990,1999))

    def test_era_owns_its_work_and_refreshes_after_native_search_exclusions(self):
        opener = exact_track('a', 'Opener', 'beatport', '100')
        era = {'kind':'era', 'startYear':1990, 'endYear':1999, 'genres':['dance']}
        state = {'id':'set','startedAt':1,'rollingEra':era,'candidates':[opener]}
        wanted = {'artist':'Choice','title':'First'}
        backup = {'artist':'Alternate','title':'Next'}
        generic = Mock(side_effect=AssertionError('No generic artist-radio continuation'))
        worker = HyphyCuratorRefill(generic, enabled=True, clock=lambda:0)
        with patch('hyphy_engine.hyphy_curator_refill.propose_era', side_effect=((wanted,), (backup,))) as choices:
            self.assertFalse(worker.hints(state, [opener], 'house', ('Related',)))
            initial = worker.future
            initial.result(timeout=2)
            self.assertEqual(worker.hints(state, [opener], 'house', ('Different Related',)), (wanted,))
            moved = dict(state, rollingEra={**era, 'startYear':2000, 'endYear':2009})
            self.assertFalse(worker.pending_hints(moved, [opener], 'house'))
            self.assertFalse(worker.hints(state, [opener], 'house', (), searched={'choice first'}))
            self.assertIsNot(worker.future, initial)
            self.assertEqual(worker.future.result(timeout=2), (backup,))
        generic.assert_not_called()
        self.assertEqual(choices.call_args.kwargs['excluded'], {'choice first'})

    def test_apple_reference_requires_the_same_id_on_the_public_track_link(self):
        ref = ('itunes-store','1771106780')
        self.assertEqual(linked_apple_recording(ref, 'https://music.apple.com/us/album/hero/1771106656?i=1771106780&uo=4'),
                         ('apple-music','1771106780'))
        self.assertIsNone(linked_apple_recording(ref, 'https://music.apple.com/us/album/hero/1771106656?i=1770891033'))
        self.assertIsNone(linked_apple_recording(ref, 'https://music.apple.com.invalid/us/song/1771106780'))

    def test_stale_result_is_dropped_when_direction_changes(self):
        started, finish = Event(), Event()
        seen = []

        def lookup(order, style, neighbors, **kwargs):
            seen.append((tuple(row['id'] for row in order), style, neighbors))
            started.set()
            if style == 'house':
                if not finish.wait(3):
                    raise TimeoutError
            return ({'artist':'Artist', 'title':style},)

        order = [{'id':str(i), 'artist':'Artist', 'title':str(i)} for i in range(10)]
        state = {'id':'session', 'startedAt':1}
        worker = HyphyCuratorRefill(lookup, enabled=True)
        self.addCleanup(finish.set)
        self.assertFalse(worker.hints(state, order, 'house', ('Related',)))
        self.assertTrue(started.wait(2))
        stale = worker.future
        self.assertFalse(worker.hints(state, order, 'gospel', ()))
        self.assertIs(worker.future, stale)
        finish.set()
        stale.result(timeout=2)
        self.assertFalse(worker.hints(state, order, 'gospel', ()))
        worker.future.result(timeout=2)
        self.assertEqual(worker.hints(state, order, 'gospel', ()), ({'artist':'Artist', 'title':'gospel'},))
        self.assertEqual(seen[0], (tuple(str(i) for i in range(10)), 'house', ('Related',)))

    def test_current_phase_leads_survive_only_one_recent_append_with_the_same_authority(self):
        opener = exact_track('a','Anchor','beatport','100')
        next_track = exact_track('b','Upcoming','beatport','101')
        extra = exact_track('c','Queued','beatport','102')
        future = {'artist':'Distinct artist','title':'An unheard recording'}
        already_committed = {key:next_track[key] for key in ('artist','title')}
        phase = {'requestId':'opening','phaseIndex':1,'genres':('soulful house',)}
        state = {'id':'run','startedAt':1,'catalogFolder':{'id':'active'},'curatorGenrePhase':phase}
        for changed, order, age in (
                ({}, [opener,next_track], 29),
                ({}, [opener,next_track], 30),
                ({}, [opener,next_track,extra], 29),
                ({'catalogFolder':{'id':'new'}}, [opener,next_track], 29),
                ({'curatorGenrePhase':{**phase,'phaseIndex':2}}, [opener,next_track], 29),
                ({'copilot':{'selectionEpoch':7}}, [opener,next_track], 29),
                ({'agentDirection':'A changed direction'}, [opener,next_track], 29),
                ({}, [next_track,opener], 29)):
            with self.subTest(changed=changed,order=order,age=age):
                now = [100]
                refill = HyphyCuratorRefill(enabled=True,clock=lambda:now[0])
                with patch('hyphy_engine.hyphy_curator_refill.Thread'):
                    refill.hints(state,[opener],'soulful house',())
                    original = refill.future
                    now[0] += age
                    current = dict(state,**changed)
                    retained = not changed and order==[opener,next_track] and age<30
                    self.assertEqual(refill.pending_hints(current,order,'soulful house'),retained)
                    original.set_result((already_committed,future))
                    self.assertEqual(refill.hints(current,order,'soulful house',()),(future,) if retained else ())
                    self.assertEqual(refill.future is original,retained)

    def test_new_native_failure_invalidates_an_unfinished_hint(self):
        began, finish = Event(), Event()
        self.addCleanup(finish.set)
        calls = []
        opener = exact_track('a', 'Opener', 'beatport', '100')
        blocked = exact_track('b', 'Blocked', 'beatport', '101')
        state = {'id': 'set', 'startedAt': 1, 'catalogFolder': {'id': 'active'}, 'candidates': [blocked]}

        def lookup(order, style, neighbors, *, memory, excluded, constraints):
            calls.append(constraints)
            if not constraints.unavailable_recordings:
                began.set()
                if not finish.wait(2):
                    raise TimeoutError('Fixture lookup did not finish.')
                return ({'artist': 'Blocked', 'title': 'Old hint'},)
            return ({'artist': 'New', 'title': 'Current hint'},)

        worker = HyphyCuratorRefill(lookup, enabled=True)
        self.assertFalse(worker.hints(state, [opener], 'house', ()))
        self.assertTrue(began.wait(2))
        prior = worker.future
        state['recordingAvailability'] = [{'trackId': blocked['id'], 'code': 'native-stream-rejected'}]
        self.assertFalse(worker.hints(state, [opener], 'house', ()))
        finish.set()
        prior.result(timeout=2)
        self.assertFalse(worker.hints(state, [opener], 'house', ()))
        worker.future.result(timeout=2)
        self.assertEqual(worker.hints(state, [opener], 'house', ())[0]['title'], 'Current hint')
        self.assertEqual(calls[-1].unavailable_recordings, {('beatport', '101')})

    def test_consumed_leads_rotate_without_forgetting_catalog_history(self):
        now = [0.]
        seen = []

        def lookup(order, style, neighbors, *, memory, excluded, constraints):
            seen.append((memory, excluded))
            if excluded:
                self.assertIn('already-searched', memory.searched_artists)
                return ({'artist':'Other','title':'Fresh track'},)
            memory.searched_artists.add('already-searched')
            return ({'artist':'Other','title':'First lead'},)

        worker = HyphyCuratorRefill(lookup, enabled=True, clock=lambda: now[0])
        state = {'id':'set','startedAt':1}
        order = [{'id':'opener','artist':'Artist','title':'Opener'}]
        worker.hints(state, order, 'house', ())
        worker.future.result(timeout=2)
        excluded = ('other first lead',)
        self.assertFalse(worker.hints(state, order, 'house', (), searched=excluded))
        self.assertEqual(len(seen), 1)
        now[0] = 21
        self.assertFalse(worker.hints(state, order, 'house', (), searched=excluded))
        worker.future.result(timeout=2)
        self.assertIs(seen[0][0], seen[1][0])
        self.assertEqual(worker.hints(state, order, 'house', (), searched=excluded)[0]['title'], 'Fresh track')

    def test_native_search_resolves_hyphy_curator_metadata_without_revising_queue(self):
        queue = RollingQueue()
        queue.hyphy_curator = Mock()
        queue.hyphy_curator.hints.return_value = ({
            'artist':'Artist Two', 'title':'New Track', 'version':'Extended Mix',
            'public_reference':('itunes-store','123'),
            'source_url':'https://music.apple.com/us/song/123',
        },)
        session = Mock(folder={'id':'fixture-folder'})
        session.catalog = VirtualDJCatalog()
        order = [{'id':'opener', 'artist':'Artist One', 'title':'Opener', 'bpm':124, 'genre':'house'}]
        with patch('hyphy_engine.rolling_queue.DISCOVERY') as discovery:
            discovery.hints.return_value = []
            self.assertTrue(queue.search(session, {'id':'fixture','startedAt':1}, order, 'house', True))
        session.discover_more.assert_called_once_with('Artist Two New Track', bpm_min=124*.90, bpm_max=124*1.11)
        call = session.catalog_job.set_rolling_seed.call_args
        self.assertEqual(call.args, ('Artist Two','New Track'))
        self.assertEqual(call.kwargs['version'], 'Extended Mix')
        self.assertTrue(call.kwargs['exact_credits'])
        self.assertNotIn('catalog_reference', call.kwargs)
        self.assertEqual(call.kwargs['linked_provider_reference'], ('apple-music','123'))
        session.revise_queue.assert_not_called()

    def test_catalog_discovery_keeps_the_opening_genre_unless_explicitly_redirected(self):
        order = [{'genre': 'Christian & Gospel'}, {'genre': 'Deep House'}]
        self.assertEqual(discovery_style({'agentDirection':'play Forrest Frank'}, order), 'christian gospel')
        self.assertEqual(discovery_style({'agentDirection':'move into deep house'}, order), 'deep house')

    def test_genre_lookup_continues_after_a_page_with_no_eligible_leads(self):
        now = [0.0]
        pages = []

        def lookup(order, style, neighbors, *, memory, excluded, constraints):
            page = memory.genre_pages.get(style, 0)
            pages.append(page)
            memory.genre_pages[style] = page + 1
            return ({'artist': 'Neighbor', 'title': 'Fresh track'},) if page else ()

        worker = HyphyCuratorRefill(lookup, enabled=True, clock=lambda: now[0])
        state = {'id': 'set', 'startedAt': 1}
        order = [{'id': 'opener', 'artist': 'Artist', 'title': 'Opener'}]
        self.assertFalse(worker.hints(state, order, 'house', ()))
        worker.future.result(timeout=2)
        self.assertFalse(worker.hints(state, order, 'house', ()))
        self.assertEqual(pages, [0])
        now[0] = 21
        self.assertFalse(worker.hints(state, order, 'house', ()))
        worker.future.result(timeout=2)
        self.assertEqual(worker.hints(state, order, 'house', ()), ({'artist': 'Neighbor', 'title': 'Fresh track'},))
        self.assertEqual(pages, [0, 1])

    def test_genre_refresh_wakes_a_parked_lookup_without_a_queue_change(self):
        now = [0.0]
        origin = datetime(2026, 11, 28, tzinfo=timezone.utc)
        refresh_at = origin + timedelta(minutes=2)
        calls = []

        def lookup(order, style, neighbors, *, memory, excluded, constraints):
            calls.append(now[0])
            if memory.scheduled_lookup_due(origin + timedelta(seconds=now[0])):
                return ({'artist': 'Neighbor', 'title': 'Fresh catalog recording'},)
            memory.genre_pages[style] = None
            memory.genre_refresh_after[style] = refresh_at
            return ()

        worker = HyphyCuratorRefill(lookup, enabled=True, clock=lambda: now[0],
                                 wall_clock=lambda: origin + timedelta(seconds=now[0]))
        state = {'id': 'set', 'startedAt': 1}
        order = [{'id': 'opener', 'artist': 'Artist', 'title': 'Opener'}]
        worker.hints(state, order, 'house', ())
        worker.future.result(timeout=2)
        now[0] = 21
        worker.hints(state, order, 'house', ())
        worker.future.result(timeout=2)
        now[0] = 119
        self.assertFalse(worker.hints(state, order, 'house', ()))
        self.assertEqual(calls, [0, 21])
        now[0] = 120
        worker.hints(state, order, 'house', ())
        worker.future.result(timeout=2)
        self.assertEqual(worker.hints(state, order, 'house', ())[0]['title'], 'Fresh catalog recording')
        self.assertEqual(calls, [0, 21, 120])

    def test_provider_error_retries_when_its_backoff_expires(self):
        now = [0.0]
        origin = datetime(2026, 11, 28, tzinfo=timezone.utc)
        calls = []

        def lookup(order, style, neighbors, *, memory, excluded, constraints):
            calls.append(now[0])
            if not memory.lookup_retry_after:
                memory.lookup_retry_after['genre:house'] = origin + timedelta(seconds=30)
                raise RuntimeError('Catalog provider unavailable')
            memory.lookup_retry_after.clear()
            return ({'artist': 'Neighbor', 'title': 'Recovered lead'},)

        worker = HyphyCuratorRefill(lookup, enabled=True, clock=lambda: now[0],
                                 wall_clock=lambda: origin + timedelta(seconds=now[0]))
        state = {'id': 'set', 'startedAt': 1}
        order = [{'id': 'opener', 'artist': 'Artist', 'title': 'Opener'}]
        worker.hints(state, order, 'house', ())
        with self.assertRaises(RuntimeError):
            worker.future.result(timeout=2)
        now[0] = 29
        self.assertFalse(worker.hints(state, order, 'house', ()))
        self.assertEqual(calls, [0])
        now[0] = 30
        worker.hints(state, order, 'house', ())
        worker.future.result(timeout=2)
        self.assertEqual(worker.hints(state, order, 'house', ())[0]['title'], 'Recovered lead')
        self.assertEqual(calls, [0, 30])
