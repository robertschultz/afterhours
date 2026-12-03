import json
import unittest
from contextlib import contextmanager, nullcontext
from pathlib import Path
from datetime import date
from importlib.util import find_spec
from types import SimpleNamespace
from concurrent.futures import Future
from threading import Lock
from unittest.mock import Mock, patch

from hyphy_engine import curated_opening, playback_requests
from hyphy_engine.dj_agent import DJAgent, context_key
from hyphy_engine.dj_bridge import BridgeError
from hyphy_engine.vdj_catalog import identity
from hyphy_engine.playback import Reading
from hyphy_engine.opening_playback import start_and_prepare
from hyphy_engine.virtualdj_playback import VirtualDJConnection
from hyphy_engine.vdj_discovery import CatalogSearch
from hyphy_engine.vdj_session import DJSession, NativeStreamRejected
from test_service_root_discovery import BrowserPeer, ExactSearchPeer


def completed(value):
    future = Future()
    future.set_result(value)
    return future


def opening():
    brief = SimpleNamespace(start_year=1990, end_year=1999, genres=())
    def dated(title, artist, version, key):
        ref = ('musicbrainz', key)
        released = date(1998,1,1)
        url = f'https://musicbrainz.org/recording/{key}'
        proof = SimpleNamespace(recording_reference=ref, first_released_on=released,
                                source_url=url, precision='year')
        return SimpleNamespace(title=title, artists=(artist,), version=version, reference=ref,
                               source_url=url, released_on=released, duration_seconds=300,
                               release_evidence=proof)
    tracks = (dated('Exact opener','The Fixture','Club Mix','one'),
              dated('An alternate','Another Artist',None,'two'))
    return curated_opening.OpeningSelection('open', brief, tracks)


class CuratedOpeningTests(unittest.TestCase):
    def setUp(self):
        self.now = 10.0
        self.session = DJSession(Lock(), client_factory=Mock(side_effect=AssertionError('No native host')))
        self.addCleanup(self.session.crate.close)
        self.resolver = Mock(return_value=opening())
        self.planner = Mock(side_effect=AssertionError('Do not use the legacy planner for a curated opening'))
        self.agent = DJAgent(self.session, clock=lambda:self.now, opening_resolver=self.resolver, evaluator=self.planner)
        self.agent.enable(True, seconds=60, requests=5, talk=True)

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_typed_warm_house_checks_native_style_when_the_shortlist_is_empty(self):
        from hyphy_curator.opening import OpeningBrief

        self.agent.disable()
        selection = curated_opening.OpeningSelection('open',OpeningBrief(genres=('deep house','soulful house')),())
        self.resolver.return_value = selection
        with (patch('hyphy_engine.curated_opening.begin',side_effect=lambda work:completed(work())),
              patch.object(self.session,'discover_more') as discover):
            self.agent.message('play some warm house',source='typed',message_id='warm-house',
                               approved=True,approve_preparation=True)
        self.assertEqual(self.agent.playback_request['openingDiagnostics']['shortlistOutcome'],'native-genre')
        options = discover.call_args.kwargs
        self.assertTrue(options['native_genre_opening'])
        self.assertNotIn('opening_recovery',options)
        self.assertEqual([term for term,_ in options['opening_shortlist']],['deep house','soulful house'])

        root = 'beatport:'
        first, second, third = ('netsearch://bp901','netsearch://bp902','netsearch://bp903')
        peer = ExactSearchPeer(root,{(root,'deep house'):
            ((first,'Wrong style',300_000),(second,'Unread style',300_000),(third,'Warm groove',300_000))})
        original = self.session.catalog.selected
        genres = {identity(first):'Techno',identity(second):'Deep House',identity(third):'Deep House'}

        def selected(*args,**kwargs):
            row = original(*args,**kwargs)
            if row and row['id'] in genres:
                row['metadata']['genre'] = genres[row['id']]
                row['detail_read_complete'] = row['id']!=identity(second)
            return row

        job = CatalogSearch(self.session,[term for term,_ in options['opening_shortlist']], '', '', 40, 300,
            clock=lambda:self.now,authorize=options['authorize'],search_services=True,
            opening_nonce=options['opening_nonce'],opening_picks=tuple(check for _,check in options['opening_shortlist']),
            exact_native_opening=True)
        with patch.object(self.session.catalog,'selected',side_effect=selected):
            for _ in range(75):
                job.step(peer)
                if job.done:
                    break
                self.now += .2
        match = 'virtualdj:'+identity(third)
        self.assertEqual(job.first_playable,match,self.session.snapshot()['catalogSearch'])
        with patch.object(self.session,'start_rolling_opening') as start:
            self.agent.tick(force=True)
        start.assert_called_once()
        self.assertEqual(start.call_args.args,(match,))

    def test_native_adapter_reads_automix_for_the_guarded_opener(self):
        peer=Mock()
        peer.query.return_value=False
        self.assertIs(VirtualDJConnection(peer).read(Reading('automix')),False)
        peer.query.assert_called_once_with('automix','bool')

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_ranked_genre_search_qualifies_the_title_and_reports_exact_row_rejections(self):
        from hyphy_curator.opening import OpeningBrief

        root = 'beatport:'
        artist = 'D.J. Producer'
        featured = 'Featured Artist'
        title = 'Signal / Fire?'
        version = 'Club Mix'
        genre = 'Soulful House'
        opener = 'netsearch://bp880904'
        lead = SimpleNamespace(title=title, artists=(artist,featured), version=version,
                               reference=('musicbrainz','fixture-recording'))
        direction = OpeningBrief(genres=(genre,))
        self.resolver.return_value = curated_opening.OpeningSelection('open',direction,(lead,))
        jobs = []

        def make_job(*args, **kwargs):
            job = CatalogSearch(*args,clock=lambda:self.now,**kwargs)
            jobs.append(job)
            return job

        with (patch('hyphy_engine.vdj_session.CatalogSearch',side_effect=make_job),
              patch.object(self.session,'_launch',side_effect=lambda _,phase:self.session.update(active=True,phase=phase)),
              patch('hyphy_engine.curated_opening.begin',side_effect=lambda work:completed(work()))):
            self.agent.message('Play a soulful house set.',source='voice',message_id='qualified-genre',approved=True)

        class GenrePeer(ExactSearchPeer):
            def query(self, script, kind=None):
                if self.rows and script=='get_browsed_genre':
                    return self.rows[self.index][5]
                if self.rows and script=="get_browsed_song 'remix'":
                    return self.rows[self.index][4]
                return super().query(script,kind)

        credit = f'{artist} & {featured}'
        peer = GenrePeer(root,{
            (root,'Signal Fire'):(('netsearch://bp880899',title,300_000,'Unrelated Studio',version,genre),),
            (root,'Signal Fire D.J. Producer'):(
                ('netsearch://ap880905',title,300_000,credit,version,genre),
                ('netsearch://bp880905',title,30_000,credit,version,genre),
                ('netsearch://bp880906',title,300_000,credit,'Radio Edit',genre),
                ('netsearch://bp880907',title,300_000,artist,version,genre),
                ('netsearch://bp880908',title,300_000,credit,version,'House'),
                (opener,title,300_000,credit,version,genre),
            ),
        })
        job, = jobs
        for _ in range(80):
            job.step(peer)
            if job.done:
                break
            self.now += .25
        match = 'virtualdj:'+identity(opener)
        self.assertEqual(job.first_playable,match,(job.opening_attempts,peer.commands))
        self.assertEqual([cmd for _,cmd in peer.commands if cmd.startswith('search ')],
                         ['search "soulful house"','search "Signal Fire D.J. Producer"'])
        self.assertEqual(job.opening_attempts[0]['path'],'local-genre-first')
        self.assertEqual(job.opening_attempts[1]['rejections'],
                         dict(providerScope=1,duration=1,edition=1,artistCredit=1,genreMismatch=1))
        self.assertEqual([row['id'] for row in self.session.state['candidates']],[match])
        self.assertEqual(self.session.snapshot()['catalogSearch']['openingDiagnostics']['outcome'],'verified')
        exact_lead = SimpleNamespace(**{**vars(lead),'reference':('beatport','880908')})
        self.assertEqual(curated_opening.ranked_recording_rejection(
            exact_lead,direction,self.session.state['candidates'][0]),'providerRecording')

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_ranked_genre_qualification_preserves_bounded_and_named_queries(self):
        from hyphy_curator.opening import OpeningBrief

        catalog = self.session.catalog
        title = 'A' * 150
        artist = 'A long artist credit'
        long_lead = SimpleNamespace(title=title, artists=(artist,))
        no_artist = SimpleNamespace(title='Without metadata', artists=())
        semicolon = SimpleNamespace(title='Safe title', artists=('Unsafe; separator',))
        genre = OpeningBrief(genres=('house',))

        def terms(direction, leads, qualify=catalog.ranked_opening_keywords):
            selection = curated_opening.OpeningSelection('open',direction,leads)
            return tuple(query for query,_ in curated_opening.shortlist(
                selection,catalog.keywords,qualify_ranked=qualify))

        self.assertEqual(terms(genre,(long_lead,no_artist,semicolon)),(title,'Without metadata','Safe title'))
        lead = SimpleNamespace(title='Public title', artists=('Primary Artist','Second Artist'))
        self.assertEqual(terms(genre,(lead,)),('Public title Primary Artist',))
        self.assertEqual(terms(genre,(lead,),None),('Public title',))
        self.assertEqual(terms(OpeningBrief(artist='Primary Artist',genres=('house',)),(lead,)),('Public title',))
        self.assertEqual(terms(OpeningBrief(genres=('house',),start_year=1990,end_year=1999),(lead,)),('Public title',))

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_outage_opens_only_the_exact_named_recording_from_verified_service_root(self):
        from hyphy_curator.musicbrainz import MusicBrainzDeferred

        text = ('Start the set with “One More Time” by Daft Punk. '
                'After that, find other artists who work in the same pocket.')
        decision = {'mode':'open','artist':'Daft Punk','title':'One More Time','genres':[],
                    'start_year':None,'end_year':None}
        self.resolver.side_effect = lambda command,*_: curated_opening.resolve(command,(),None,
            interpreter=Mock(return_value=decision),recommender=Mock(side_effect=MusicBrainzDeferred(1,503)))
        with (patch('hyphy_engine.curated_opening.begin',side_effect=lambda work:completed(work())),
              patch.object(self.session,'discover_more') as discover):
            self.agent.message(text,source='voice',message_id='native-exact-outage',approved=True)
        options = discover.call_args.kwargs
        (term, check), = options['opening_shortlist']
        self.assertEqual(term,'One More Time')
        self.assertTrue(options['exact_native_opening'])
        beatport, apple, child = 'beatport:', 'applemusic:', 'beatport:/Top 100'
        peer = ExactSearchPeer(child,{
            (beatport,term):(('netsearch://bp10','One More Time (Club Mix)',300_000,'Daft Punk'),
                            ('netsearch://bp11','One More Time',300_000,'Different Artist')),
            (apple,term):(('netsearch://ap20','One More Time',30_000,'Daft Punk'),
                         ('netsearch://ap21','One More Time',300_000,'Daft Punk'),
                         ('netsearch://ap22','One More Time',300_000,'Daft Punk')),
        })
        job = CatalogSearch(self.session,[term],'','',40,300,clock=lambda:self.now,
            authorize=options['authorize'],search_services=True,opening_nonce=options['opening_nonce'],
            opening_picks=(check,),exact_native_opening=True)
        selected = self.session.catalog.selected

        def read_row(*args,**kwargs):
            reading = selected(*args,**kwargs)
            if reading and reading['id']==identity('netsearch://ap21'):
                reading['detail_read_complete'] = False
            return reading

        with patch.object(self.session.catalog,'selected',side_effect=read_row):
            for _ in range(100):
                job.step(peer)
                if job.done:
                    break
                self.now += .15
        self.assertTrue(job.done)
        self.assertEqual([(folder,script) for folder,script in peer.commands if script.startswith('search ')],
                         [(beatport,f'search "{term}"'),(apple,f'search "{term}"')])
        self.assertTrue(all(script.startswith(('search ','browser_')) for _,script in peer.commands))
        self.assertEqual(job.matched,1)
        expected='virtualdj:'+identity('netsearch://ap22')
        self.assertEqual(self.session.state['catalogSearch']['firstPlayableId'],expected)

        with patch.object(self.session,'start_rolling_opening') as start:
            self.agent.tick(force=True)
        start.assert_called_once()
        self.assertEqual(start.call_args.args,(expected,))
        self.assertEqual(start.call_args.kwargs['expected_folder'],identity(apple))
        self.assertEqual(self.agent.playback_request['openingRecovery'],'native-exact-title')

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_named_native_outage_proof_rejects_unbound_or_constrained_requests(self):
        from hyphy_curator.musicbrainz import MusicBrainzDeferred

        decision = {'mode':'open','artist':'Daft Punk','title':'One More Time','genres':[],
                    'start_year':None,'end_year':None}
        named = 'Start the set with One More Time by Daft Punk.'
        for text, resolved in (
                ('Play something by Daft Punk.',decision),
                ('Play One More Time by Daft Punk.',decision),
                (named,{**decision,'artist':'Different Artist'}),
                (named,{**decision,'title':'Aerodynamic'}),
                (named,{**decision,'start_year':2000,'end_year':2009}),
                (named+' Then actually start with Aerodynamic by Daft Punk.',decision),
                (named+' Then keep the whole set in the nineties.',decision),
                (named+' Then play only one more track.',decision),
                ('Tomorrow, '+named,decision)):
            with self.subTest(text=text,resolved=resolved):
                with self.assertRaises(MusicBrainzDeferred):
                    curated_opening.resolve(text,(),None,interpreter=Mock(return_value=resolved),
                                            recommender=Mock(side_effect=MusicBrainzDeferred(1,503)))
                empty = curated_opening.resolve(text,(),None,interpreter=Mock(return_value=resolved),
                                                 recommender=Mock(return_value=()))
                self.assertEqual(curated_opening.shortlist(empty,self.session.catalog.keywords,request_text=text),())
        with self.assertRaises(MusicBrainzDeferred):
            curated_opening.resolve(named,(),None,interpreter=Mock(return_value=decision),
                                     recommender=Mock(side_effect=MusicBrainzDeferred(1,404)))

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_talk_cannot_recover_a_native_opener_after_the_model_drops_an_instruction(self):
        from hyphy_curator.musicbrainz import MusicBrainzDeferred

        named = 'Start the set with One More Time by Daft Punk.'
        decision = {'mode':'open','artist':'Daft Punk','title':'One More Time','genres':[],
                    'start_year':None,'end_year':None,'continuation_genres':None}
        guarded_text = named+' Then find related tracks.'
        verified = curated_opening.resolve(guarded_text,(),None,interpreter=Mock(return_value=decision),
                                           recommender=Mock(return_value=()))
        self.assertTrue(curated_opening.shortlist(verified,self.session.catalog.keywords,request_text=guarded_text))
        for index, continuation in enumerate((
                ' Then scratch that and start with Aerodynamic by Daft Punk.',
                ' Then find related songs, and wait for my approval before playing anything.',
                ' Then keep the entire set in disco.')):
            text = named + continuation
            for outage in (False,True):
                with self.subTest(continuation=continuation,outage=outage):
                    session = DJSession(Lock(),client_factory=Mock(side_effect=AssertionError('No native host')))
                    self.addCleanup(session.crate.close)
                    rank = Mock(side_effect=MusicBrainzDeferred(1,503)) if outage else Mock(return_value=())

                    def resolve(command,*_):
                        return curated_opening.resolve(command,(),None,interpreter=Mock(return_value=decision),
                                                       recommender=rank)

                    agent = DJAgent(session,clock=lambda:self.now,opening_resolver=resolve,evaluator=self.planner)
                    agent.enable(True,seconds=60,requests=5,talk=True)
                    with (patch('hyphy_engine.curated_opening.Thread',
                                side_effect=lambda *,target,**_:SimpleNamespace(start=target)),
                          patch('hyphy_engine.dj_agent.threading.Thread'),
                          patch.object(session,'discover_more') as discover,
                          patch.object(session,'start_rolling_opening') as start):
                        agent.message(text,source='voice',message_id=f'dropped-{index}-{outage}',approved=True)
                        agent.tick(force=True)
                    discover.assert_not_called()
                    start.assert_not_called()
                    if index == 1:
                        # An explicit wait now stops before either catalog path.
                        self.assertTrue(curated_opening.withholds_start(text))
                        rank.assert_not_called()
                        self.assertIsNone(agent.playback_request)
                    else:
                        rank.assert_called_once()
                        self.assertEqual(agent.playback_request['status'],'failed')
                    self.assertEqual(curated_opening.shortlist(verified,session.catalog.keywords,request_text=text),())

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_native_opener_recovery_accepts_neutral_continuation(self):
        decision = {'mode':'open','artist':'Daft Punk','title':'One More Time','genres':[],
                    'start_year':None,'end_year':None}
        for continuation in ('keep going','continue playing','find related tracks',
                             'find other artists who work in the same pocket','follow it with similar songs'):
            with self.subTest(continuation=continuation):
                text = f'Play One More Time by Daft Punk, then {continuation}.'
                choice = curated_opening.resolve(text,(),None,interpreter=Mock(return_value=decision),
                                                  recommender=Mock(return_value=()))
                (term,_), = curated_opening.shortlist(choice,self.session.catalog.keywords,request_text=text)
                self.assertEqual(term,'One More Time')

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_named_native_outage_requires_exact_edition_style_and_readable_recording(self):
        from hyphy_curator.opening import OpeningBrief

        text = 'Start with “One More Time (Club Mix)” by Daft Punk, then choose related music.'
        explicit = OpeningBrief('Daft Punk','One More Time (Club Mix)',('disco',))
        native = curated_opening.named_native_opening(text,explicit)
        selection = curated_opening.OpeningSelection('open',explicit,native_title=native)
        (_, accept), = curated_opening.shortlist(selection,self.session.catalog.keywords,request_text=text)
        track = {**self.native_opening('One More Time'),'artist':'Daft Punk','genre':'Disco'}
        self.assertTrue(accept(track))
        self.assertTrue(accept({**track,'title':'One More Time (Club Mix)'}))
        for update in ({'remix':''}, {'remix':'Different VIP Mix'}, {'remix':'Original Mix','title':'One More Time (Club Mix)'},
                       {'genre':'Tech House'}, {'genre':None}, {'duration':None}, {'duration':30},
                       {'catalog':None}, {'catalog':{'provider':'beatport','track_id':'9'}},
                       {'artist':'Daft Punk & Different Artist'}):
            with self.subTest(update=update):
                self.assertFalse(accept({**track,**update}))
        self.assertEqual(curated_opening.shortlist(selection,self.session.catalog.keywords,
                         request_text=text.replace('Daft Punk','Different Artist')),())

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_chat_and_talk_keep_the_exact_named_opener_and_publish_only_soft_inferred_style(self):
        from hyphy_curator.opening import recommend_opening
        from hyphy_engine.hyphy_curator_refill import requested_opening_genres, unqualified_artist

        base = 'Start the set with “One More Time” by Daft Punk. '
        same_pocket = 'After that, find other artists who work in the same pocket.'
        term, root = 'One More Time','beatport:'

        class HousePeer(ExactSearchPeer):
            def query(self, script, kind=None):
                if script=='get_browsed_genre' and self.rows:
                    return opener['genre']
                return super().query(script,kind)

        cases = (
            ('typed',base+same_pocket,'House',[],['French House'],(),('french house',)),
            ('voice',base+same_pocket,'House',['French House'],None,(),('french house',)),
            ('typed',base+'Then switch to UKG.','House',[],['UK Garage'],('uk garage',),()),
            ('voice',base+'Then make it exclusively French touch.','House',[],['French House'],('french house',),()),
            ('typed',base+'Use French House for the opener, Tech House for the rest of the set.',
             'French House',['French House'],['Tech House'],('tech house',),()),
            ('voice',base+'French touch on the opening record, UKG after that.',
             'French House',['French House'],['UK Garage'],('uk garage',),()),
        )
        for source,text,tag,genres,follow,required,hints in cases:
            with self.subTest(source=source,text=text):
                self.setUp()
                opener = {**self.native_opening(term),'year':2000,'artist':'Daft Punk','genre':tag,'remix':''}
                if source=='typed':
                    self.agent.disable()
                    self.session.restore_lead_mode('off')
                model = {'mode':'open','artist':'Daft Punk','title':term,'genres':genres,
                         'continuation_genres':follow,'start_year':None,'end_year':None}
                self.resolver.side_effect = lambda command,*_: curated_opening.resolve(command,(opener,),None,
                    interpreter=Mock(return_value=model),recommender=lambda brief,**options:
                        recommend_opening(brief,discover=None,**options))

                def capture(*args,**kwargs):
                    job = CatalogSearch(*args,clock=lambda:self.now,**kwargs)
                    self.session.catalog_job = job
                    return job

                with (patch('hyphy_engine.curated_opening.begin',side_effect=lambda work:completed(work())),
                      patch('hyphy_engine.vdj_session.CatalogSearch',side_effect=capture),
                      patch.object(self.session,'_launch'),
                      patch.object(self.session,'verify_manual_opening'),
                      patch.object(self.session,'start_rolling_opening') as start):
                    result = self.agent.message(text,source=source,message_id=f'named-style-{source}',approved=True,
                                                approve_preparation=source=='typed')
                    job = self.session.catalog_job
                    self.assertIsInstance(job,CatalogSearch,result.get('playbackRequest'))
                    if tag=='French House':
                        self.assertFalse(job.opening_picks[0]({**opener,'genre':'House'}))
                    peer = HousePeer(root,{(root,term):(
                        ('netsearch://bp12',term,300_000,'Different Artist'),
                        ('netsearch://bp13',term,300_000,'Daft Punk'),
                        ('netsearch://bp11',term,300_000,'Daft Punk'),
                    )})
                    for _ in range(75):
                        job.step(peer)
                        if job.done:
                            break
                        self.now += .15
                    self.assertTrue(job.done)
                    self.assertEqual(self.session.state['catalogSearch'].get('firstPlayableId'),opener['id'])
                    self.agent.tick(force=True)
                    start.assert_called_once()
                    self.assertEqual(start.call_args.args,(opener['id'],))
                    self.assertEqual(start.call_args.kwargs['curator_artist'],'Daft Punk')
                    self.assertEqual(start.call_args.kwargs['expected_folder'],identity(root))
                state = self.session.rolling_queue_snapshot()
                self.assertTrue(state.get('curatorNamedOpener'))
                self.assertEqual(requested_opening_genres(state),required)
                self.assertEqual(tuple(state.get('curatorOpeningStyleHints',())),hints)
                if not required:
                    self.assertEqual(unqualified_artist({**state,'curatorOpeningArtist':'Daft Punk'}),'Daft Punk')

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_named_style_requires_an_independent_genre_reference_and_preserves_explicit_scope(self):
        base = 'Start the set with One More Time by Daft Punk.'
        model = {'mode':'open','artist':'Daft Punk','title':'One More Time','genres':[],
                 'continuation_genres':['French House'],'start_year':None,'end_year':None}
        examples = (
            (base+' Then stay in French house.',model,(),('french house',),()),
            (base+' Then switch to DnB.',{**model,'continuation_genres':['Drum and Bass']},
             (),('drum and bass',),()),
            ('Play a French house set. '+base,{**model,'genres':['French House'],
              'continuation_genres':['Tech House']},('french house',),None,()),
            ('Start the set with French House by Daft Punk and keep going.',{**model,'title':'French House'},
             (),None,('french house',)),
            ('Start the set with Tech House Then by Daft Punk. Then find related tracks.',
             {**model,'title':'Tech House Then','genres':['Tech House'],'continuation_genres':None},
             (),None,('tech house',)),
            (base+' Use French House for the opener and Tech House for the rest.',
             {**model,'genres':['French House','House'],'continuation_genres':['Tech House']},
             ('french house',),('tech house',),()),
        )
        for text, decision, start, follow, hints in examples:
            with self.subTest(text=text):
                selection = curated_opening.resolve(text,(),None,interpreter=Mock(return_value=decision),
                                                     recommender=Mock(return_value=()))
                self.assertEqual((selection.direction.genres,selection.continuation_genres,selection.style_hints),
                                 (start,follow,hints))
        dated = curated_opening.resolve(base+' Play only tracks from 2000 to 2009.',(),None,
            interpreter=Mock(return_value={**model,'start_year':2000,'end_year':2009}),recommender=Mock(return_value=()))
        self.assertEqual((dated.direction.start_year,dated.direction.end_year),(2000,2009))
        self.assertIsNone(dated.native_title)

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_named_genre_exclusions_fail_closed_before_catalog_or_playback(self):
        base = 'Start the set with One More Time by Daft Punk.'
        model = {'mode':'open','artist':'Daft Punk','title':'One More Time','genres':[],
                 'continuation_genres':['Tech House'],'start_year':None,'end_year':None}
        examples = (
            ('typed',base+' No French House for the opener. Then play Tech House.'),
            ('voice',base+' Then avoid French house, but only Tech House.'),
            ('typed',base+' Then avoid French house and play tech house.'),
            ('voice',base+' Then play anything but French house or tech house.'),
        )
        for source,text in examples:
            with self.subTest(source=source,text=text):
                self.setUp()
                if source=='typed':
                    self.agent.disable()
                    self.session.restore_lead_mode('off')
                rank = Mock(side_effect=AssertionError('Unsupported exclusions never reach the catalog'))
                self.resolver.side_effect = lambda command,*_: curated_opening.resolve(command,(),None,
                    interpreter=Mock(return_value=model),recommender=rank)
                with (patch('hyphy_engine.curated_opening.Thread',
                            side_effect=lambda *,target,**_:SimpleNamespace(start=target)),
                      patch.object(self.session,'discover_more') as discover,
                      patch.object(self.session,'start_rolling_opening') as start):
                    self.agent.message(text,source=source,message_id=f'excluded-{source}',approved=True,
                                       approve_preparation=source=='typed')
                    self.agent.tick(force=True)
                rank.assert_not_called()
                discover.assert_not_called()
                start.assert_not_called()
                request = self.agent.playback_request or {}
                self.assertEqual(request.get('status'),'failed',self.agent.state)
                self.assertIn('Genre exclusions for a named opener',request.get('message',''))

    def test_named_genre_exclusion_keeps_separate_transport_conditions(self):
        named = 'Start the set with One More Time by Daft Punk. '
        exclusion = "I don't want French house afterward."
        for text in (named+exclusion,named+exclusion+' Wait until midnight.',
                     named+"I don't want to start just yet.",
                     named+"I don't want French house afterward or music now.",
                     'If you are ready, '+named+exclusion):
            self.assertFalse(curated_opening.may_start(text),text)

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_structured_requested_artist_reaches_the_exact_co_credited_native_start(self):
        from hyphy_curator.opening import OpeningBrief

        text = 'Put on something by Dom Dolla and mix in some related tracks.'
        release = opening().leads[0]
        lead = SimpleNamespace(**{**vars(release),'artists':('Go Freek','Dom Dolla')})
        brief = OpeningBrief(artist='Dom Dolla',genres=('tech house',))
        self.resolver.return_value = curated_opening.OpeningSelection('open',brief,(lead,))
        witness = {**self.native_opening(),'artist':'Go Freek, Dom Dolla','genre':'Tech House'}
        folder = witness['engine']['folder_id']
        with (patch('hyphy_engine.curated_opening.begin',side_effect=lambda work:completed(work())),
              patch.object(self.session,'discover_more'),patch.object(self.session,'start') as start):
            self.agent.message(text,source='voice',message_id='curated-artist',approved=True)
            request = self.agent.playback_request
            self.session.folder={'id':folder,'name':'Beatport'}
            self.session.update(phase='catalog-ready',candidates=[witness],catalogSearch={
                'status':'complete','folder':folder,'openingNonce':request['firstRecordSearch'],
                'firstPlayableId':witness['id'],'foundIds':[witness['id']],
            })
            self.agent.tick(force=True)
            start.assert_called_once()
        state = self.session.rolling_queue_snapshot()
        self.assertEqual(state['curatorOpeningArtist'],'Dom Dolla')
        self.assertEqual(state['curatorOpeningGenres'],['tech house'])
        self.assertEqual([row['artist'] for row in state['order']],['Go Freek, Dom Dolla'])

    def test_typed_funky_house_uses_the_curated_opening_from_an_idle_manual_booth(self):
        text='play a funky house set'
        self.agent.disable()
        self.session.restore_lead_mode('off')
        selections=opening()
        self.resolver.return_value=curated_opening.OpeningSelection('open',
            SimpleNamespace(start_year=None,end_year=None,genres=('funky house',)),selections.leads)
        with (patch('hyphy_engine.curated_opening.begin',side_effect=lambda work:completed(work())),
              patch.object(self.session,'verify_manual_opening') as verify,
              patch.object(self.session,'discover_more') as discover,
              patch.object(self.session,'start_rolling_opening') as start):
            state=self.agent.message(text,source='typed',message_id='curated-house',
                                     approved=True,approve_preparation=True)
            request=state['playbackRequest']
            self.assertEqual((request['id'],request['source'],request['status']),
                             ('curated-house','typed','choosing'))
            self.assertTrue(request['curatedOpening'])
            self.assertEqual(self.session.snapshot()['copilot']['leadMode'],'all')
            verify.assert_called_once()
            self.assertTrue(state['allowance']['typedTurn'])
            self.assertEqual(state['allowance']['remaining'],2)
            self.assertIsNone(state['curation'])
            self.resolver.assert_called_once()
            discover.assert_called_once()
            self.assertTrue(discover.call_args.kwargs['search_services'])
            self.assertEqual([term for term,_ in discover.call_args.kwargs['opening_shortlist']],
                             ['Exact opener','An alternate'])
            witness={**self.native_opening(), 'genre':'Funky House'}
            folder=witness['engine']['folder_id']
            self.session.folder={'id':folder,'name':'Beatport'}
            self.session.update(phase='catalog-ready',candidates=[witness],catalogSearch={
                'status':'complete','folder':folder,'openingNonce':request['firstRecordSearch'],
                'firstPlayableId':witness['id'],'foundIds':[witness['id']]})
            self.agent.tick(force=True)
            start.assert_called_once()
            self.assertEqual(start.call_args.args,(witness['id'],))
            self.assertEqual(self.agent.playback_request['status'],'starting')
            self.assertEqual(self.session.state['curatorOpeningGenres'],['funky house'])
        self.planner.assert_not_called()

    def test_talk_keeps_its_budget_while_manual_and_waits_for_curator_before_taking_over(self):
        self.session.restore_lead_mode('off')
        self.agent.tick(force=True)
        self.assertEqual(self.agent.snapshot()['allowance']['remaining'],5)
        future=Future()
        with (patch('hyphy_engine.curated_opening.begin',return_value=future),
              patch.object(self.session,'connect',return_value=nullcontext(object())),
              patch.object(self.session,'read',side_effect=lambda _client,field,deck=None:4 if field=='deck_count' else False) as read,
              patch.object(self.session,'discover_more') as discover):
            state=self.agent.message('play funky house',source='voice',message_id='manual-voice',approved=True)
            self.assertEqual(state['status'],'pending')
            self.assertEqual(self.session.snapshot()['copilot']['leadMode'],'off')
            read.assert_not_called()
            future.set_result(opening())
            self.agent.tick(force=True)
            request=self.agent.snapshot()['playbackRequest']
            self.assertEqual((request['id'],request['source'],request['status']),('manual-voice','voice','choosing'))
            self.assertEqual(self.session.snapshot()['copilot']['leadMode'],'all')
            self.assertEqual([call.args[2] for call in read.call_args_list if call.args[1]=='playing'],[1,2,3,4])
            self.agent.message('play funky house',source='voice',message_id='manual-voice',approved=True)
            discover.assert_called_once()

    def test_a_native_playing_spare_keeps_manual_ownership_and_reports_the_reason(self):
        self.session.restore_lead_mode('off')
        before=self.session.snapshot()
        with (patch('hyphy_engine.curated_opening.begin',side_effect=lambda work:completed(work())),
              patch.object(self.session,'connect',return_value=nullcontext(object())),
              patch.object(self.session,'read',side_effect=lambda _client,field,deck=None:4 if field=='deck_count' else deck==3),
              patch.object(self.session,'discover_more') as discover):
            state=self.agent.message('play funky house',source='voice',message_id='occupied-booth',approved=True)
        request=state['playbackRequest']
        self.assertEqual((request['id'],request['status']),('occupied-booth','failed'))
        self.assertIn('playing under manual control',request['message'])
        after=self.session.snapshot()
        for key in ('id','order','telemetry','phase','copilot'):
            self.assertEqual(after[key],before[key])
        discover.assert_not_called()

    def test_status_and_an_explicit_off_command_do_not_take_over_a_manual_booth(self):
        self.session.restore_lead_mode('off')
        self.agent.message('what is playing',source='voice',message_id='status',approved=True)
        self.agent.message('Copilot off',source='voice',message_id='off',approved=True)
        self.agent.tick(force=True)
        state=self.agent.snapshot()
        self.assertEqual(state['allowance']['remaining'],5)
        self.assertEqual(self.session.snapshot()['copilot']['leadMode'],'off')
        self.resolver.assert_not_called()
        self.planner.assert_not_called()

    def test_a_named_request_cannot_rearm_a_playing_manual_deck(self):
        self.session.restore_lead_mode('off')
        self.session.update(telemetry={'decks':[{'deck':1,'playing':True}]})
        for source,prep in [('voice',False),('typed',True)]:
            state=self.agent.message('play funky house',source=source,message_id=f'occupied-{source}',
                                     approved=True,approve_preparation=prep)
            reply=state['messages'][-1]
            self.assertEqual(reply['playbackStatus'],'blocked')
            self.assertIn('playing under manual control',reply['text'])
            self.assertEqual(self.session.snapshot()['copilot']['leadMode'],'off')
        self.resolver.assert_not_called()

    def test_manual_chat_and_talk_look_up_the_opener_before_replacing_the_playing_deck(self):
        for source in ('typed','voice'):
            with self.subTest(source=source):
                self.agent.disable()
                if source=='voice':
                    self.agent.enable(True,seconds=60,requests=5,talk=True)
                self.session.update(telemetry=None)
                lead='off' if source=='typed' else 'all'
                self.session.restore_lead_mode(lead)
                manual=self.native_opening('What I started','netsearch://bp99')
                opener=self.native_opening()
                self.session.update(phase='takeover',order=[manual],telemetry={'crossfader':.5,'decks':[
                    {'deck':1,'playing':True,'id':manual['id']},{'deck':2,'playing':False}]})
                scope={'deck':1,'id':manual['id'],'crossfader':.5}
                witness={**scope,'incomingDeck':2,'incomingId':None,'deckCount':4}
                with (patch('hyphy_engine.curated_opening.begin',side_effect=lambda work:completed(work())),
                      patch.object(self.session,'capture_manual_opening',return_value=witness) as capture,
                      patch.object(self.session,'discover_more') as discover,
                      patch.object(self.session,'start_rolling_opening') as start):
                    message_id=f'manual-active-{source}'
                    state=self.agent.message('play a funky house set',source=source,message_id=message_id,
                                             approved=True,approve_preparation=source=='typed')
                    capture.assert_called_once_with(scope)
                    request=state['playbackRequest']
                    self.assertEqual((request['id'],request['status']),(message_id,'choosing'))
                    self.assertEqual(self.session.snapshot()['order'],[manual])
                    self.assertEqual(self.session.snapshot()['copilot']['leadMode'],lead)
                    self.assertTrue(self.session.snapshot()['telemetry']['decks'][0]['playing'])
                    self.assertEqual(discover.call_args.kwargs['manual_playing'],scope)
                    discover.call_args.kwargs['authorize']()
                    start.assert_not_called()
                    folder=opener['engine']['folder_id']
                    self.session.folder={'id':folder,'name':'Beatport'}
                    self.session.update(candidates=[manual,opener],catalogSearch={'status':'complete','folder':folder,
                        'openingNonce':request['firstRecordSearch'],'firstPlayableId':opener['id'],'foundIds':[opener['id']]})
                    self.agent.tick(force=True)
                    start.assert_called_once()
                    self.assertEqual(start.call_args.args,(opener['id'],))
                    self.assertEqual(start.call_args.kwargs['manual_playing'],witness)
                    start.call_args.kwargs['authorize_request']()
                    self.agent.generation+=1
                    with self.assertRaisesRegex(BridgeError,'request changed'):
                        start.call_args.kwargs['authorize_request']()

    def test_manual_request_never_searches_after_the_outgoing_record_changed(self):
        self.session.restore_lead_mode('off')
        outgoing=self.native_opening('Operator selection','netsearch://bp101')
        changed=self.native_opening('Operator changed selection','netsearch://bp102')
        first={'deck':1,'id':outgoing['id'],'playing':True}
        self.session.update(telemetry={'crossfader':0,'decks':[first]})
        future=Future()
        with (patch('hyphy_engine.curated_opening.begin',return_value=future),
              patch.object(self.session,'capture_manual_opening',return_value={'id':outgoing['id']}),
              patch.object(self.session,'discover_more') as discover,
              patch.object(self.session,'start_rolling_opening') as start):
            self.agent.message('play a funky house set',source='voice',message_id='manual-changing',approved=True)
            self.session.update(telemetry={'crossfader':0,'decks':[{**first,'id':changed['id']}]})
            future.set_result(opening())
            self.agent.tick(force=True)
        self.assertEqual(self.agent.snapshot()['playbackRequest']['status'],'failed')
        self.assertEqual(self.session.snapshot()['copilot']['leadMode'],'off')
        discover.assert_not_called()
        start.assert_not_called()

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_compound_manual_request_keeps_previous_set_until_one_exact_opener_is_verified(self):
        from hyphy_curator.opening import recommend_opening
        from hyphy_engine.hyphy_curator_refill import requested_opening_genres

        text = 'Play Forrest Frank, then stay in contemporary Christian pop for the rest of the set.'
        opener = {**self.native_opening('Sunlit Opener'),'artist':'Forrest Frank','genre':'Christian'}
        manual = self.native_opening('Operator record','netsearch://bp99')
        scope = {'deck':1,'id':manual['id'],'crossfader':.5}
        witness = {**scope,'incomingDeck':2,'incomingId':None,'deckCount':4}
        model = {'mode':'open','artist':'Forrest Frank','title':None,'genres':[],
                 'continuation_genres':['Contemporary Christian Pop'],'start_year':None,'end_year':None}
        output = {'output':[{'type':'message','content':[{'type':'output_text','text':json.dumps(model)}]}]}
        provide = Mock(return_value=output)

        def rank(brief, **kwargs):
            return recommend_opening(brief,discover=None,**kwargs)

        def resolve(text, candidates, _crate):
            return curated_opening.resolve(text,(*candidates,opener),None,recommender=rank,
                interpreter=lambda direction:curated_opening.interpret(direction,opener=None,provider_call=provide))

        self.agent.opening_resolver = resolve
        for source in ('typed','voice'):
            with self.subTest(source=source):
                self.agent.disable()
                if source=='voice':
                    self.agent.enable(True,seconds=60,requests=5,talk=True)
                self.session.update(telemetry=None)
                self.session.restore_lead_mode('off' if source=='typed' else 'all')
                self.session.update(phase='takeover',order=[manual],candidates=[manual],
                    curatorOpeningGenres=['funky house'],telemetry={'crossfader':.5,'decks':[
                        {'deck':1,'playing':True,'id':manual['id']},{'deck':2,'playing':False}]})
                with (patch('hyphy_engine.curated_opening.begin',side_effect=lambda work:completed(work())),
                      patch('hyphy_engine.ai_mix.api_key',return_value='fixture'),
                      patch('hyphy_engine.ai_mix.request_cost',return_value=0),
                      patch.object(self.session,'capture_manual_opening',return_value=witness),
                      patch.object(self.session,'discover_more') as discover,
                      patch.object(self.session,'start_rolling_opening') as start):
                    decision = self.agent.message(text,source=source,message_id=f'compound-{source}',
                        approved=True,approve_preparation=source=='typed')
                    request = decision['playbackRequest']
                    self.assertEqual(request['status'],'choosing')
                    self.assertEqual(requested_opening_genres(self.session.state),('funky house',))
                    self.assertEqual(self.session.state['order'],[manual])
                    shortlist, = discover.call_args.kwargs['opening_shortlist']
                    self.assertTrue(shortlist[1](opener))
                    start.assert_not_called()

                    folder = opener['engine']['folder_id']
                    self.session.folder = {'id':folder,'name':'Beatport'}
                    self.session.update(candidates=[manual,opener],catalogSearch={'status':'complete','folder':folder,
                        'openingNonce':request['firstRecordSearch'],'firstPlayableId':opener['id'],
                        'foundIds':[opener['id']]})
                    self.agent.tick(force=True)
                    self.assertEqual(start.call_args.args,(opener['id'],))
                    self.assertEqual(start.call_args.kwargs['manual_playing'],witness)
                    self.assertEqual(self.agent.playback_request['status'],'starting')
                    genres = requested_opening_genres(self.session.rolling_queue_snapshot())
                    self.assertEqual(genres,('contemporary christian pop',))
                    self.assertTrue(curated_opening.rolling_native_genre_matches(genres,{'genre':'Contemporary Christian Pop'}))
                    self.assertFalse(curated_opening.rolling_native_genre_matches(genres,opener))
        self.assertEqual(provide.call_count,2)
        body = json.loads(provide.call_args.args[0])
        schema = body['text']['format']['schema']
        self.assertIn('continuation_genres',schema['required'])
        self.assertEqual(json.loads(body['input'])['operatorRequest'],text)
        self.planner.assert_not_called()

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_manual_talk_uses_exact_measured_archive_after_44_browser_misses(self):
        from hyphy_curator.opening import OpeningBrief
        from hyphy_engine.catalog import CatalogTemporarilyUnavailable

        self.session.restore_lead_mode('off')
        root, alternate = 'beatport:', 'applemusic:'
        genre = 'Funky House'
        outgoing = {**self.native_opening('Manual program','netsearch://bp201'),'genre':genre}
        cached = {**self.native_opening('Recently measured','netsearch://bp202'),
                  'genre':genre,'artist':'Other Good Artist','playback_verified':False}
        same_work = {**outgoing,'id':self.native_opening(locator='netsearch://bp203')['id'],
                     'catalog':{'provider':'beatport','track_id':'203'}, 'artist':'Changed Credits', 'remix':'Remaster'}
        same_work['engine'] = {**outgoing['engine'],'selection_id':identity('netsearch://bp203')}
        occupied = {**self.native_opening('Paused program','netsearch://bp204'),
                    'genre':genre,'artist':'Third Artist'}
        blocked = {**self.native_opening('Provider preview','netsearch://bp205'),
                   'genre':genre,'artist':'Fourth Artist'}
        for row in (outgoing,cached,same_work,occupied,blocked):
            self.session.crate.upsert(row,source='analysis',analysis='analyzed')
        self.session.availability.record_preview_only(blocked['id'],'Beatport',30,{
            'source':'native-dialog','reference':'preview-fixture','sha256':'a'*64})
        telemetry = {'crossfader':1.,'decks':[
            {'deck':1,'id':occupied['id'],'loaded':True,'playing':False},
            {'deck':2,'id':outgoing['id'],'loaded':True,'playing':True}]}
        self.session.update(phase='takeover',order=[outgoing],candidates=[outgoing,occupied],telemetry=telemetry)
        witness = {'deck':2,'id':outgoing['id'],'crossfader':1.,'incomingDeck':1,
                   'incomingId':occupied['id'],'deckCount':4}
        ranks = tuple(SimpleNamespace(title=f'Rank {i}',artists=(f'Named Artist {i}',),version=None,
                                      reference=('musicbrainz',str(i))) for i in range(3))
        self.resolver.return_value = curated_opening.OpeningSelection('open',OpeningBrief(genres=(genre.lower(),)),ranks)
        with (patch('hyphy_engine.curated_opening.begin',side_effect=lambda work:completed(work())),
              patch.object(self.session,'capture_manual_opening',return_value=witness),
              patch.object(self.session,'discover_more') as discover):
            self.agent.message('Play funky house',source='voice',message_id='manual-style',approved=True)
        options = discover.call_args.kwargs
        request = self.agent.playback_request
        terms = [term for term,_ in options['opening_shortlist']]
        results = {(folder,term):tuple((f'netsearch://{prefix}{100+i}',f'Unrelated {i}',300_000)
                                      for i in range(6))
                   for folder,prefix in ((root,'bp'),(alternate,'ap')) for term in terms}
        results[(root,genre.lower())] = tuple((f'netsearch://bp{310+i}',f'Wrong genre {i}',300_000) for i in range(8))
        results[(root,'Recently measured Other Good Artist')] = (('netsearch://bp302','Unrelated archive search',300_000),)
        peer = ExactSearchPeer(root,results)
        job = CatalogSearch(self.session,terms,'','',40,300,clock=lambda:self.now,
            authorize=options['authorize'],search_services=True,opening_nonce=options['opening_nonce'],
            opening_picks=tuple(pick for _,pick in options['opening_shortlist']),
            opening_recovery=options['opening_recovery'],opening_exclude_id=outgoing['id'],
            opening_previous_order=(outgoing['id'],))
        selected = self.session.catalog.selected

        def read_row(*args,**kwargs):
            if job.cached_opening_deadline is not None:
                raise CatalogTemporarilyUnavailable('The archive title search returned no usable rows.')
            return selected(*args,**kwargs)

        with patch.object(self.session.catalog,'selected',side_effect=read_row):
            for _ in range(180):
                job.step(peer)
                if job.done:
                    break
                self.now += .15
        self.assertTrue(job.done)
        self.assertEqual((job.examined,job.matched,job.added),(44,0,0))
        catalog = self.session.state['catalogSearch']
        self.assertEqual(catalog['openingRecovery'],'cached-native-genre')
        self.assertEqual(catalog['firstPlayableId'],cached['id'])
        match = next(row for row in self.session.state['candidates'] if row['id']==cached['id'])
        self.assertFalse(match['playback_verified'])
        self.assertNotIn('engineChecked',match)
        self.assertEqual(self.session.state['order'],[outgoing])
        self.assertTrue(self.session.state['telemetry']['decks'][1]['playing'])
        self.assertTrue(all(script.startswith(('search ','browser_')) for _,script in peer.commands))
        with patch.object(self.session,'start_rolling_opening') as start:
            self.agent.tick(force=True)
        start.assert_called_once()
        self.assertEqual(start.call_args.args,(cached['id'],))
        self.assertEqual(start.call_args.kwargs['manual_playing'],witness)
        self.assertEqual(start.call_args.kwargs['expected_folder'],identity(root))
        self.assertIs(self.agent.playback_request,request)
        self.assertEqual((request['id'],request['status']),('manual-style','starting'))

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_manual_archive_admission_expires_during_same_root_readback(self):
        from hyphy_curator.opening import OpeningBrief

        outgoing = self.native_opening('Manual program','netsearch://bp201')
        cached = {**self.native_opening('Recently measured','netsearch://bp202'),
                  'artist':'Other Artist','genre':'Funky House'}
        root = {'id':identity('beatport:'),'name':'Beatport','provider':'beatport'}
        self.session.folder = root
        self.session.update(order=[outgoing],candidates=[outgoing],telemetry={'decks':[
            {'deck':2,'id':outgoing['id'],'loaded':True,'playing':True}]})
        chosen = curated_opening.OpeningSelection('open',OpeningBrief(genres=('funky house',)))
        authorize = Mock()
        job = CatalogSearch(self.session,['Funky House'],'','',40,300,clock=lambda:self.now,
            authorize=authorize,search_services=True,opening_nonce='manual-test',
            opening_recovery=curated_opening.native_genre_recovery(chosen,self.session.catalog.keywords),
            opening_exclude_id=outgoing['id'],opening_previous_order=(outgoing['id'],))
        job.manual_cached_candidate = cached
        job.service_roots = (root,)
        job.first_verified_root = 0
        job.folder = root
        job.deadline = self.now + .10

        def slow_root(_):
            self.now = job.deadline
            return root

        with patch.object(self.session.catalog,'folder',side_effect=slow_root) as read:
            self.assertIsNone(job.admit_manual_cached_opening(object(),authorize))
        read.assert_called_once()
        self.assertEqual(self.session.state['candidates'],[outgoing])
        self.assertEqual(job.seen,set())

    def test_manual_shortlist_retains_the_previous_queue_and_can_leave_a_service_subfolder(self):
        self.session.restore_lead_mode('off')
        child='beatport:/Top 100'
        self.session.folder={'id':identity(child),'name':'Top 100'}
        manual=self.native_opening('Manual record','netsearch://bp99')
        scope={'deck':1,'id':manual['id'],'crossfader':0}
        self.session.update(phase='takeover',order=[manual],telemetry={'crossfader':0,'decks':[
            {'deck':1,'playing':True,'id':manual['id']},{'deck':2,'playing':False}]})
        jobs=[]
        def make_job(*args,**kwargs):
            job=CatalogSearch(*args,clock=lambda:self.now,**kwargs)
            jobs.append(job)
            return job
        with (patch('hyphy_engine.curated_opening.begin',side_effect=lambda work:completed(work())),
              patch.object(self.session,'capture_manual_opening',return_value=scope),
              patch('hyphy_engine.vdj_session.CatalogSearch',side_effect=make_job),
              patch.object(self.session,'_launch',side_effect=lambda _,phase:self.session.update(active=True,phase=phase))):
            self.agent.message('play a funky house set',source='voice',message_id='browse-manual',approved=True)
        job,=jobs
        root='beatport:'
        peer=BrowserPeer(child,{root:(
            ('netsearch://bp99','Exact opener (Club Mix)',300_000,'The Fixture',1998),
            ('netsearch://bp11','Exact opener (Club Mix)',300_000,'The Fixture',1998),
        )})
        for _ in range(30):
            job.step(peer)
            if job.done:break
            self.now+=.25
        self.assertEqual(job.first_playable,'virtualdj:'+identity('netsearch://bp11'))
        self.assertEqual(self.session.snapshot()['order'],[manual])
        self.assertEqual(peer.commands[:2],[(child,'browser_gotofolder "beatport:"'),(root,'search "Exact opener"')])

    def test_optional_paid_session_curation_does_not_enable_manual_booth(self):
        self.session.restore_lead_mode('off')
        state=self.agent.message('play a funky house set',source='typed',message_id='paid-manual',
                                 approved=True,approve_preparation=True,approve_session_curation=True)
        self.assertEqual(state['playbackRequest']['status'],'failed')
        self.assertIn('before starting a set with session curation',state['playbackRequest']['message'])
        self.assertEqual(self.session.snapshot()['copilot']['leadMode'],'off')
        self.resolver.assert_not_called()

    def test_an_unresolved_play_direction_does_not_enable_manual_booth(self):
        self.session.restore_lead_mode('off')
        self.resolver.return_value=curated_opening.OpeningSelection('other',None,())
        with (patch('hyphy_engine.curated_opening.begin',side_effect=lambda work:completed(work())),
              patch.object(self.session,'verify_manual_opening') as verify):
            state=self.agent.message('play chess',source='voice',message_id='non-music',approved=True)
        self.assertEqual(state['playbackRequest']['status'],'failed')
        self.assertEqual(self.session.snapshot()['copilot']['leadMode'],'off')
        verify.assert_not_called()

    def test_spoken_set_uses_curated_recordings_and_starts_one_verified_edition(self):
        spoken = 'Could you take me back to a late-90s club floor for a while?'
        jobs = []

        def capture_job(*args, **kwargs):
            job = CatalogSearch(*args, clock=lambda:self.now, **kwargs)
            jobs.append(job)
            return job

        with patch('hyphy_engine.vdj_session.CatalogSearch', side_effect=capture_job), \
                patch.object(self.session, '_launch', side_effect=lambda worker, phase:self.session.update(active=True,phase=phase)), \
                patch('hyphy_engine.curated_opening.begin', side_effect=lambda work:completed(work())):
            result = self.agent.message(spoken, source='voice', message_id='club-night', approved=True)
        self.resolver.assert_called_once()
        self.assertEqual(self.resolver.call_args.args[0], spoken)
        self.assertTrue(result['playbackRequest']['curatedOpening'])
        self.assertEqual(result['allowance']['remaining'], 4)
        job, = jobs
        self.assertEqual(job.terms, ['Exact opener', 'An alternate'])
        root = 'beatport:'
        peer = BrowserPeer(root, {root:(
            ('netsearch://bp11', 'Exact opener (Club Mix)', 320_000, 'The Fixture', 2024),
            ('netsearch://bp12', 'Exact opener (Dub Mix)', 300_000, 'The Fixture', 1998),
            ('netsearch://bp14', 'Exact opener (Club Mix)', 30_000, 'The Fixture', 1998),
            ('netsearch://bp13', 'Exact opener (Club Mix)', 300_000, 'The Fixture', 1998),
        )})
        for _ in range(30):
            job.step(peer)
            if job.done:
                break
            self.now += .25
        self.assertTrue(job.done)
        self.assertEqual(job.examined, 4)
        state = self.session.snapshot()
        self.assertEqual(next(row for row in state['candidates'] if row['id']==job.first_playable)['year'], 1998)
        self.session.update(active=False,phase='catalog-ready')
        with patch.object(self.session,'start_rolling_opening') as start:
            self.agent.tick(force=True)
        start.assert_called_once()
        self.assertEqual(start.call_args.args,(job.first_playable,))
        self.assertEqual(start.call_args.kwargs['first_release']['year'],1998)
        self.assertEqual(self.agent.playback_request['status'],'starting')
        self.assertEqual(self.session.state['rollingEra']['endYear'],1999)
        self.planner.assert_not_called()

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_genre_recovery_ranks_only_verified_rows_in_the_original_service(self):
        from hyphy_curator.opening import OpeningBrief, recommend_opening

        class GenrePeer(ExactSearchPeer):
            def query(self, script, kind=None):
                if script=='get_browsed_genre' and self.rows:
                    return self.rows[self.index][5]
                return super().query(script, kind)

        self.resolver.return_value=curated_opening.OpeningSelection('open',OpeningBrief(genres=('house',)),opening().leads)
        jobs = []

        def capture_job(*args, **kwargs):
            job = CatalogSearch(*args, clock=lambda:self.now, **kwargs)
            jobs.append(job)
            return job

        with (patch('hyphy_engine.vdj_session.CatalogSearch',side_effect=capture_job),
              patch.object(self.session,'_launch',side_effect=lambda work, phase:self.session.update(active=True,phase=phase)),
              patch('hyphy_engine.curated_opening.begin',side_effect=lambda work:completed(work()))):
            request = self.agent.message("Let's hear some house. You pick the opener.",source='voice',
                                        message_id='genre-recovery',approved=True)['playbackRequest']
        root = 'beatport:'
        peer = GenrePeer(root,{(root,'house'):(
            ('netsearch://bp11','Off genre',300_000,'Wrong Band',None,'Techno'),
            ('netsearch://ap12','Foreign service result',300_000,'Wrong Provider',None,'House'),
            ('netsearch://bp13','Stream preview',30_000,'Preview',None,'House'),
            ('netsearch://bp14','A family tag',300_000,'Earlier Artist',None,'Deep House'),
            ('netsearch://bp15','A direct tag',300_000,'Preferred Artist',None,'Funky House / House'),
            ('netsearch://bp16','Unknown duration',0,'Incomplete',None,'House'),
            ('netsearch://bp17','The next rank',300_000,'Third Artist',None,'House'),
            ('netsearch://bp18','Another match',300_000,'Fourth Artist',None,'House'),
            ('netsearch://bp19','Beyond the row limit',300_000,'Late Artist',None,'House'),
        ),('applemusic:','house'):(('netsearch://ap99','Other service',300_000,'Mock Artist',None,'House'),)})
        job, = jobs
        with patch('hyphy_curator.opening.recommend_opening',wraps=recommend_opening) as curator:
            for _ in range(95):
                job.step(peer)
                if job.done:
                    break
                self.now += .25
        self.assertTrue(job.done)
        curator.assert_called_once()
        self.assertIsNone(curator.call_args.kwargs['discover'])
        self.assertEqual([row.title for row in curator.call_args.kwargs['evidence']],
                         ['A family tag','A direct tag','The next rank','Another match'])
        queries = [(folder,cmd) for folder,cmd in peer.commands if cmd.startswith('search ')]
        self.assertEqual(queries,[(root,'search "Exact opener The Fixture"'),
                                 ('applemusic:','search "Exact opener The Fixture"'),
                                 (root,'search "An alternate Another Artist"'),
                                 ('applemusic:','search "An alternate Another Artist"'),
                                 (root,'search "house"')])
        catalog = self.session.snapshot()['catalogSearch']
        self.assertEqual(catalog['openingNonce'],request['firstRecordSearch'])
        self.assertEqual(catalog['openingRecovery'],'native-genre')
        self.assertEqual(catalog['firstPlayableId'],'virtualdj:'+identity('netsearch://bp15'))
        self.session.update(active=False,phase='catalog-ready')
        with patch.object(self.session,'start_rolling_opening') as start:
            self.agent.tick(force=True)
        start.assert_called_once()
        self.assertEqual(start.call_args.args,(catalog['firstPlayableId'],))
        self.assertEqual(start.call_args.kwargs['expected_folder'],identity(root))
        self.assertEqual(self.agent.playback_request['openingRecovery'],'native-genre')
        diagnostics = self.agent.playback_request['openingDiagnostics']['native']
        self.assertEqual(diagnostics['outcome'],'verified')
        recovery = diagnostics['attempts'][-1]
        self.assertEqual((recovery['path'],recovery['rowsRead'],recovery['eligibleRows']),
                         ('genre-recovery',8,4))
        self.assertEqual(recovery['rejections'],{'genreMismatch':1,'providerScope':1,'duration':2})
        self.planner.assert_not_called()

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_simple_style_admits_a_ranked_local_page_before_slow_speculative_probes(self):
        from hyphy_curator.opening import OpeningBrief

        class GenrePeer(ExactSearchPeer):
            def query(self, script, kind=None):
                if script=='get_browsed_genre' and self.rows:
                    return self.rows[self.index][4]
                return super().query(script, kind)

        root = 'beatport:'
        match = 'netsearch://bp522'
        terms = ['Speculative first','Speculative second']
        selection = curated_opening.OpeningSelection('open', OpeningBrief(genres=('disco',)), opening().leads)

        def run(request):
            self.now = 10
            self.session.update(candidates=[])
            recovery = curated_opening.native_genre_recovery(selection,self.session.catalog.keywords,
                                                            request_text=request)
            peer = GenrePeer(root,{(root,'disco'):(
                ('netsearch://ap521','Wrong provider',300_000,'Foreign Artist','Disco'),
                ('netsearch://bp521','Wrong genre',300_000,'Other Artist','Techno'),
                (match,'Verified Disco',300_000,'Opener Artist','Disco'),
            )})
            job = CatalogSearch(self.session,terms,'','',40,300,clock=lambda:self.now,
                authorize=lambda:None,search_services=True,opening_nonce='ranked',
                opening_picks=(lambda _:False,lambda _:False),opening_recovery=recovery)
            read = self.session.catalog.selected

            def read_with_slow_misses(*args,**kwargs):
                if job.recovery_rows is None:
                    self.now += 1.25
                return read(*args,**kwargs)

            with patch.object(self.session.catalog,'selected',side_effect=read_with_slow_misses):
                for _ in range(90):
                    job.step(peer)
                    if job.done:
                        break
                    self.now += .2
            self.assertEqual(job.first_playable,'virtualdj:'+identity(match))
            receipt = self.session.snapshot()['catalogSearch']['openingDiagnostics']
            queries = [(folder,command) for folder,command in peer.commands if command.startswith('search ')]
            return receipt, queries

        early, local = run('Put on some disco.')
        baseline, serial = run('Put on disco. You pick the opener.')
        self.assertEqual(local,[(root,'search "disco"')])
        self.assertGreaterEqual(len(serial),4)
        self.assertGreater(baseline['elapsedSeconds']-early['elapsedSeconds'],7)
        self.assertEqual(early['attempts'][0]['path'],'local-genre-first')
        self.assertEqual(early['attempts'][0]['rejections'],{'providerScope':1,'genreMismatch':1})
        for counter in (501, 502):
            cached = {**self.native_opening(f'Cached {counter}',f'netsearch://bp{counter}'),'genre':'Disco'}
            self.session.crate.upsert(cached,source='analysis',analysis='analyzed')
        warm, warm_searches = run('Put on some disco.')
        self.assertEqual([attempt['path'] for attempt in warm['attempts']],['cache-exact','local-genre-first'])
        self.assertEqual(len(warm_searches),2)
        self.assertEqual(warm_searches[-1],(root,'search "disco"'))

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_local_style_page_keeps_the_cached_alternate_and_declines_without_runway(self):
        from hyphy_curator.opening import OpeningBrief

        class GenrePeer(ExactSearchPeer):
            def query(self, script, kind=None):
                if script=='get_browsed_genre' and self.rows:
                    return 'Disco'
                return super().query(script,kind)

        root = 'beatport:'
        catalog = self.session.catalog
        selection = curated_opening.OpeningSelection('open',OpeningBrief(genres=('disco',)),opening().leads)
        for counter in (503,504):
            row = {**self.native_opening(f'Cached {counter}',f'netsearch://bp{counter}'),'genre':'Disco'}
            self.session.crate.upsert(row,source='analysis',analysis='analyzed')
        baseline = curated_opening.native_genre_recovery(selection,catalog.keywords)
        first,second = baseline.cached_picks(self.session.crate,identity(root),'beatport',
                                             self.session.availability,alternate=True)
        queries = [catalog.keywords(row['title'],row['artist']) for row in (first,second)]
        locator = 'netsearch://bp'+second['catalog']['track_id']

        def run(seconds, request=None):
            self.now = 10
            self.session.update(candidates=[],telemetry={'decks':[{'deck':1,'playing':False}]})
            recovery = curated_opening.native_genre_recovery(selection,catalog.keywords,request_text=request)
            peer = GenrePeer(root,{(root,queries[1]):((locator,second['title'],300_000,second['artist']),)})
            job = CatalogSearch(self.session,['Public rank'],'','',40,300,clock=lambda:self.now,
                authorize=lambda:None,search_services=True,opening_nonce='ranked',
                opening_picks=(lambda _:False,),opening_recovery=recovery)
            job.seconds=seconds
            for _ in range(90):
                job.step(peer)
                if job.done:
                    break
                self.now += .2
            self.assertEqual(job.first_playable,second['id'])
            receipt = self.session.snapshot()['catalogSearch']['openingDiagnostics']
            commands = [command for folder,command in peer.commands if command.startswith('search ')]
            return receipt,commands

        early, commands = run(25,'Play disco.')
        self.assertEqual(commands,[f'search "{queries[0]}"','search "disco"',f'search "{queries[1]}"'])
        self.assertEqual([attempt['path'] for attempt in early['attempts']],
                         ['cache-exact','local-genre-first','cache-exact'])
        for runway in (16,19):
            with self.subTest(runway=runway):
                self.assertEqual(run(runway,'Play disco.'),run(runway))

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_local_style_priority_preserves_other_opening_constraints(self):
        from hyphy_curator.opening import OpeningBrief

        select = curated_opening.OpeningSelection
        exact = OpeningBrief(genres=('disco',))
        for request, brief, following in (
            ('Play disco by a single artist.',exact,None),
            ('Play disco. No remixes.',exact,None),
            ('Play disco. Think of Get Lucky as the opener.',exact,None),
            ('Play disco. I would like extended grooves.',exact,None),
            ('Play 1970s disco.',exact,None),
            ('Play house.',exact,None),
            ('Play disco.',exact,('house',)),
            ('Play disco.',OpeningBrief(artist='Named Artist',genres=('disco',)),None),
            ('Play disco.',OpeningBrief(title='Named Work',genres=('disco',)),None),
            ('Play disco.',OpeningBrief(genres=('disco',),start_year=1977),None),
        ):
            with self.subTest(request=request,brief=brief,following=following):
                recovery = curated_opening.native_genre_recovery(select('open',brief,(),following),
                    self.session.catalog.keywords,request_text=request)
                self.assertFalse(recovery and recovery.try_local_first)

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_structured_mix_preferences_leave_the_explicit_genre_eligible_for_early_native_ranking(self):
        from hyphy_curator.opening import recommend_opening

        prompt = "Put on some disco. I'd like extended grooves with little stop-start."
        decision = {'mode':'open','artist':None,'title':None,'genres':['Disco'],'continuation_genres':None,
                    'start_year':None,'end_year':None,'opener_binding':'explicit-genre',
                    'additional_requirements':'mix-preferences'}
        # A public rank is available but its native title search has no result.
        lead = self.native_opening('Speculative lead','netsearch://bp520')
        lead['genre'] = 'Disco'
        output = {'output':[{'type':'message','content':[{'type':'output_text','text':json.dumps(decision)}]}]}
        provider = Mock(return_value=output)

        def resolver(text, candidates, crate):
            return curated_opening.resolve(text,(*candidates,lead),None,
                interpreter=lambda source:curated_opening.interpret(source,opener=None,provider_call=provider),
                recommender=lambda brief,**options:recommend_opening(brief,discover=None,**options))

        def capture_search(*args, **options):
            job = CatalogSearch(*args,clock=lambda:self.now,**options)
            self.session.catalog_job = job
            return job

        self.agent.disable()
        self.agent.opening_resolver = resolver
        with (patch('hyphy_engine.ai_mix.api_key',return_value='fixture'),
              patch('hyphy_engine.ai_mix.request_cost',return_value=0),
              patch('hyphy_engine.curated_opening.begin',side_effect=lambda work:completed(work())),
              patch('hyphy_engine.vdj_session.CatalogSearch',side_effect=capture_search),
              patch.object(self.session,'_launch',side_effect=lambda work,phase:self.session.update(active=True,phase=phase))):
            request = self.agent.message(prompt,source='typed',message_id='structured-genre',
                                         approved=True,approve_preparation=True)['playbackRequest']
        provider.assert_called_once()
        body = json.loads(provider.call_args.args[0])
        self.assertEqual(json.loads(body['input'])['operatorRequest'],prompt)
        self.assertLessEqual(body['max_output_tokens'],400)
        self.assertTrue(request['openingDiagnostics']['localGenrePageEligible'])
        job = self.session.catalog_job
        root, locator = 'beatport:', 'netsearch://bp522'

        class GenrePeer(ExactSearchPeer):
            def query(self, script, kind=None):
                if script=='get_browsed_genre' and self.rows:
                    return self.rows[self.index][4]
                return super().query(script,kind)

        peer = GenrePeer(root,{(root,'disco'):(
            ('netsearch://ap520','Wrong service',300_000,'Foreign Artist','Disco'),
            ('netsearch://bp521','Wrong style',300_000,'Different Artist','Techno'),
            (locator,'Verified Disco',300_000,'Opener Artist','Disco'),
        )})
        for _ in range(45):
            job.step(peer)
            if job.done:
                break
            self.now += .2
        match = 'virtualdj:'+identity(locator)
        self.assertEqual(job.first_playable,match)
        self.assertEqual([command for _,command in peer.commands if command.startswith('search ')],['search "disco"'])
        self.assertEqual(self.session.state['order'],[])
        self.assertEqual(self.session.state['catalogSearch']['openingDiagnostics']['attempts'][0]['path'],'local-genre-first')
        self.session.update(active=False,phase='catalog-ready')
        with patch.object(self.session,'start_rolling_opening') as start:
            self.agent.tick(force=True)
        start.assert_called_once()
        self.assertEqual(start.call_args.args,(match,))
        self.assertEqual(start.call_args.kwargs['expected_folder'],identity(root))

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_structured_route_defaults_to_strict_for_missing_or_protected_requirements(self):
        from dataclasses import replace
        from hyphy_curator.opening import OpeningBrief

        prompt = "Put on some disco. I'd like extended grooves with little stop-start."
        routing = {'opener_binding':'explicit-genre','additional_requirements':'mix-preferences'}
        style = curated_opening.OpeningSelection('open',OpeningBrief(genres=('disco',)),**routing)
        cases = (
            (prompt,replace(style,opener_binding=None)),
            (prompt,replace(style,opener_binding='other')),
            (prompt,replace(style,additional_requirements=None)),
            (prompt,replace(style,additional_requirements='protected-or-unclear')),
            (prompt,replace(style,additional_requirements='none')),
            (prompt,replace(style,direction=OpeningBrief(genres=('house',)))),
            (prompt,replace(style,continuation_genres=('house',))),
            ('Play disco. I like that single from the radio.',replace(style,additional_requirements='protected-or-unclear')),
            ('Play disco. Follow the venue playlist.',replace(style,additional_requirements='protected-or-unclear')),
            ('Play disco. No remixes.',style),
            ('Play disco. Use the radio edit.',style),
            ('Play disco. Only use extended mixes.',style),
            ('Play disco. Keep it to twelve minutes.',style),
            ('Play disco. Start with Donna Summer.',style),
            ('Play disco. “I Feel Love” is the reference.',style),
            ('Play disco. Keep it in the 1970s.',style),
            ('Play disco. Hold off until I approve.',style),
        )
        for request, selection in cases:
            with self.subTest(request=request,selection=selection):
                recovery = curated_opening.native_genre_recovery(selection,self.session.catalog.keywords,
                                                                request_text=request)
                self.assertFalse(recovery.try_local_first)

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_fallback_genre_search_rechecks_its_own_header_on_the_same_provider(self):
        from hyphy_curator.opening import OpeningBrief
        from hyphy_engine.playback import PlaybackReadTimeout

        root = 'beatport:'
        locator = 'netsearch://bp525'
        selection = curated_opening.OpeningSelection('open',OpeningBrief(genres=('disco',)),opening().leads)
        recovery = curated_opening.native_genre_recovery(selection,self.session.catalog.keywords,
                                                        request_text='Play disco.')
        job = CatalogSearch(self.session,['Public rank'],'','',40,300,clock=lambda:self.now,
            authorize=lambda:None,search_services=True,opening_nonce='header-scope',
            opening_picks=(lambda _:False,),opening_recovery=recovery)
        self.session.catalog_job=job
        header_counts = []
        header_scrolls = []

        class HeaderPeer(ExactSearchPeer):
            genre_searches = 0
            at_header = False

            def native_deadline(self, cutoff):
                return nullcontext()

            def send(self, script):
                if self.folder==root and script=='search "disco"':
                    self.genre_searches += 1
                if script.startswith('browser_window ') and self.rows:
                    self.at_header=True
                if script=='browser_scroll +1' and self.at_header:
                    header_scrolls.append(self.genre_searches)
                    self.at_header=False
                    self.commands.append((self.folder,script))
                    return
                if script.startswith('search '):
                    self.at_header=False
                super().send(script)

            def query(self, script, kind=None):
                if self.at_header and script=='get_browsed_filepath':
                    raise PlaybackReadTimeout('No native row is selected')
                if self.at_header and script=='file_count':
                    count = 0 if self.genre_searches==1 else len(self.rows)
                    header_counts.append(count)
                    return count
                if script=='get_browsed_genre' and self.rows:
                    return 'Disco'
                return super().query(script,kind)

        peer = HeaderPeer(root,{(root,'disco'):((locator,'Verified Disco',300_000,'Opener Artist'),)})
        for _ in range(90):
            job.step(peer)
            if job.done:
                break
            self.now += .2
        self.assertEqual(peer.genre_searches,2)
        self.assertEqual(header_counts,[0,1])
        self.assertEqual(header_scrolls,[2])
        self.assertEqual(job.first_playable,'virtualdj:'+identity(locator))
        self.assertEqual(self.session.state['catalogSearch']['openingRecovery'],'native-genre')

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_slow_ranked_opening_keeps_time_to_try_genre_in_both_services(self):
        from hyphy_curator.opening import OpeningBrief
        from hyphy_engine.dj_bridge import BridgeDeadlineReached
        from hyphy_engine.playback import PlaybackReadTimeout

        apple, beatport = 'applemusic:', 'beatport:'
        wrong, match = 'netsearch://ap521', 'netsearch://bp523'
        terms = ['Rank one', 'Rank two', 'Rank three']
        selection = curated_opening.OpeningSelection('open', OpeningBrief(genres=('soulful house',)), ())
        recovery = curated_opening.native_genre_recovery(selection,self.session.catalog.keywords)

        class GenrePeer(ExactSearchPeer):
            cutoff = None

            @contextmanager
            def native_deadline(self, cutoff):
                self.cutoff = cutoff
                try:
                    yield
                finally:
                    self.cutoff = None

            def query(self, script, kind=None):
                if script == 'get_browsed_genre' and self.rows:
                    return self.rows[self.index][4]
                return super().query(script,kind)

        peer = GenrePeer(apple, {
            (apple,'soulful house'): ((wrong,'Unrelated',300_000,'Other Artist','Techno'),),
            (beatport,'soulful house'): ((match,'Warm Opener',300_000,'Match Artist','Soulful House'),),
        })
        job = CatalogSearch(self.session,terms, '', '',40,300,clock=lambda:self.now,
            authorize=lambda:None,search_services=True,opening_nonce='runway',
            opening_picks=tuple(lambda row:False for _ in terms),opening_recovery=recovery)
        native_selected = self.session.catalog.selected

        def selected(*args, **kwargs):
            if job.recovery_rows is None:
                if peer.cutoff is not None and self.now + 3.2 >= peer.cutoff:
                    self.now = peer.cutoff
                    raise BridgeDeadlineReached('The reserved genre window began')
                self.now += 3.2
                return None
            if peer.folder == apple and job.position == 1:
                self.now = peer.cutoff if peer.cutoff is not None else job.deadline
                raise PlaybackReadTimeout('Apple result read reached its native deadline')
            return native_selected(*args, **kwargs)

        with patch.object(self.session.catalog,'selected',side_effect=selected):
            for _ in range(80):
                job.step(peer)
                if job.done:
                    break
                self.now += .2

        self.assertTrue(job.done)
        receipt = self.session.snapshot()['catalogSearch']
        self.assertEqual(job.first_playable,'virtualdj:'+identity(match),(receipt,peer.commands,self.now))
        self.assertEqual(job.deadline,35)
        self.assertLess(self.now,job.deadline)
        queries = [(folder,cmd) for folder,cmd in peer.commands if cmd.startswith('search ')]
        self.assertEqual(queries[:2],[(apple,'search "Rank one"'),(beatport,'search "Rank one"')])
        self.assertEqual(queries[-2:],[(apple,'search "soulful house"'),(beatport,'search "soulful house"')])
        self.assertTrue(all('Rank three' not in cmd for _,cmd in queries))
        self.assertEqual(receipt['folder'],identity(beatport))
        self.assertEqual(receipt['openingDiagnostics']['attempts'][-2]['rejections'],{'genreMismatch':1})
        self.assertEqual(receipt['openingDiagnostics']['attempts'][-1]['outcome'],'verified')

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_genre_recovery_reselects_one_proven_header_row_within_its_catalog_scope(self):
        from threading import Thread
        from hyphy_curator.opening import OpeningBrief
        from hyphy_engine.playback import PlaybackReadTimeout

        apple, beatport = 'applemusic:', 'beatport:'
        track = 'netsearch://ap523'
        alternate = 'netsearch://bp524'
        for outcome in ('verified','zero','unreadable-count','still-unselected','other-provider',
                        'changed-root','new-request','changed-job','expired'):
            with self.subTest(outcome=outcome):
                session = DJSession(Lock(), client_factory=self.session.factory)
                self.addCleanup(session.crate.close)
                self.now = 0
                brief = OpeningBrief(genres=('soulful house',))
                selection = curated_opening.OpeningSelection('open',brief,())
                recovery = curated_opening.native_genre_recovery(selection,session.catalog.keywords)
                job = CatalogSearch(session,['Wider shortlist'], '', '',40,300,clock=lambda:self.now,
                    authorize=lambda:None, search_services=True, opening_nonce='scoped-header',
                    opening_picks=(lambda row:False,), opening_recovery=recovery)
                session.catalog_job = job
                count_checks = []
                scrolled = []
                clock = self

                class HeaderPeer(ExactSearchPeer):
                    cutoff = None
                    at_header = False

                    @contextmanager
                    def native_deadline(self, cutoff):
                        earlier, self.cutoff = self.cutoff, cutoff
                        try:
                            yield
                        finally:
                            self.cutoff = earlier

                    def send(self, script):
                        if script.startswith('browser_window ') and self.rows:
                            self.at_header = True
                        if script=='browser_scroll +1' and self.at_header:
                            scrolled.append((self.folder,self.cutoff))
                            self.at_header = (outcome=='still-unselected'
                                              or outcome=='other-provider' and self.folder==apple)
                            self.commands.append((self.folder,script))
                            return
                        if script.startswith('search '):
                            self.at_header = False
                        super().send(script)

                    def query(self, script, kind=None):
                        if script=='file_count':
                            count_checks.append((self.folder,self.cutoff))
                            if outcome=='unreadable-count':
                                raise PlaybackReadTimeout('Catalog count is unknown')
                            if outcome=='changed-root':
                                self.folder = beatport
                            elif outcome=='new-request':
                                def revoke():
                                    with session.lock:
                                        session.state['catalogSearch']['openingNonce'] = 'replacement'

                                operator = Thread(target=revoke,daemon=True)
                                operator.start()
                                operator.join(.5)
                                clock.assertFalse(operator.is_alive(),'A native read blocked request revocation.')
                            elif outcome=='changed-job':
                                session.catalog_job = object()
                            elif outcome=='expired':
                                clock.now = self.cutoff
                            return 0 if outcome=='zero' else len(self.rows)
                        if script=='get_browsed_filepath' and self.at_header:
                            raise PlaybackReadTimeout('No native row is selected')
                        if script=='get_browsed_genre' and self.rows:
                            return 'Soulful House'
                        return super().query(script,kind)

                rows = {(apple,'soulful house'):((track,'Warm Fixture',300_000,'Fixture Artist'),)}
                if outcome=='other-provider':
                    rows[(beatport,'soulful house')] = ((alternate,'Second Fixture',300_000,'Fixture Artist'),)
                peer = HeaderPeer(apple, rows)

                def exercise():
                    for _ in range(100):
                        job.step(peer)
                        if job.done:
                            return
                        self.now += .25
                    self.fail('The bounded genre opening search did not complete.')

                if outcome in ('changed-root','new-request','changed-job'):
                    with self.assertRaisesRegex(BridgeError,'changed'):
                        exercise()
                else:
                    exercise()
                witnesses = [(apple,job.genre_root_cutoff())]
                if outcome=='other-provider':
                    witnesses.append((beatport,job.deadline))
                self.assertEqual(count_checks,witnesses)
                expected_scroll = witnesses if outcome in ('verified','still-unselected','other-provider') else []
                self.assertEqual(scrolled,expected_scroll)
                picked = {'verified':track,'other-provider':alternate}.get(outcome)
                identifier = 'virtualdj:'+identity(picked) if picked else None
                self.assertEqual(job.first_playable,identifier)
                self.assertEqual([row['id'] for row in session.state['candidates']],[identifier] if identifier else [])
                if identifier:
                    self.assertEqual(session.positions[identifier]['position'],0)

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_genre_opening_requires_its_own_native_row_proof_without_optional_album(self):
        from hyphy_curator.opening import OpeningBrief
        from hyphy_engine.playback import PlaybackReadTimeout

        apple, beatport = 'applemusic:', 'beatport:'
        for outcome in ('verified','missing-genre','missing-duration','missing-edition','wrong-genre',
                        'wrong-provider','short-preview','changed-recording','changed-folder','mixed-edition'):
            with self.subTest(outcome=outcome):
                session = DJSession(Lock(), client_factory=self.session.factory)
                self.addCleanup(session.crate.close)
                self.now = 0
                brief = OpeningBrief(genres=('soulful house',))
                selection = curated_opening.OpeningSelection('open',brief,())
                recovery = curated_opening.native_genre_recovery(selection,session.catalog.keywords)
                job = CatalogSearch(session,['Wider shortlist'], '', '',40,300,clock=lambda:self.now,
                    authorize=lambda:None, search_services=True, opening_nonce='genre-proof',
                    opening_picks=(lambda row:False,), opening_recovery=recovery)
                fields_read = []
                locator = 'netsearch://bp527' if outcome=='wrong-provider' else 'netsearch://ap527'

                class GenreDetailsPeer(ExactSearchPeer):
                    exact_reads = 0

                    def query(self, script, kind=None):
                        if self.rows:
                            fields_read.append(script)
                        if script=='get_browsed_album' and self.rows:
                            raise PlaybackReadTimeout('Optional album is unavailable')
                        required = {'get_browsed_genre':'missing-genre',
                                    "get_browsed_song 'length' 'ms'":'missing-duration',
                                    "get_browsed_song 'remix'":'missing-edition'}
                        if self.rows and script in required and outcome==required[script]:
                            raise PlaybackReadTimeout('Required genre-opener fact is unavailable')
                        if script=='get_browsed_genre' and self.rows:
                            return 'House' if outcome=='wrong-genre' else 'Soulful House'
                        if script=="get_browsed_song 'remix'" and self.rows and outcome=='mixed-edition':
                            return 'Continuous DJ Mix'
                        if script=='get_browsed_filepath' and self.rows:
                            self.exact_reads+=1
                            if self.exact_reads%2==0:
                                if outcome=='changed-recording':
                                    return 'netsearch://ap528'
                                if outcome=='changed-folder':
                                    self.folder=beatport
                        return super().query(script,kind)

                duration = 30_000 if outcome=='short-preview' else 300_000
                peer = GenreDetailsPeer(apple,{(apple,'soulful house'):((locator,'Warm Fixture',duration,'Fixture Artist'),)})
                def exercise():
                    for _ in range(100):
                        job.step(peer)
                        if job.done:
                            return
                        self.now += .25
                    self.fail('The bounded genre opening search did not complete.')

                if outcome=='changed-folder':
                    with self.assertRaisesRegex(BridgeError,'folder changed'):
                        exercise()
                else:
                    exercise()
                self.assertNotIn('get_browsed_album',fields_read)
                self.assertIn('get_browsed_genre',fields_read)
                if outcome!='missing-genre':
                    self.assertIn("get_browsed_song 'length' 'ms'",fields_read)
                self.assertEqual(job.first_playable,'virtualdj:'+identity(locator) if outcome=='verified' else None)

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_failed_genre_opener_retains_scoped_native_attempt_causes(self):
        from hyphy_curator.opening import OpeningBrief
        from hyphy_engine.playback import PlaybackReadTimeout

        self.resolver.return_value = curated_opening.OpeningSelection(
            'open', OpeningBrief(genres=('disco',)), opening().leads)
        jobs = []

        def capture(*args, **kwargs):
            job = CatalogSearch(*args, clock=lambda: self.now, **kwargs)
            jobs.append(job)
            return job

        def resolve(work):
            self.now += .75
            return completed(work())

        with (patch('hyphy_engine.vdj_session.CatalogSearch', side_effect=capture),
              patch.object(self.session, '_launch', side_effect=lambda work, phase: self.session.update(
                  active=True, phase=phase)),
              patch('hyphy_engine.curated_opening.begin', side_effect=resolve)):
            self.agent.message("Put on some disco. I'd like extended grooves.", source='voice',
                               message_id='failed-native-genre', approved=True)

        root, apple = 'beatport:', 'applemusic:'

        class Peer(ExactSearchPeer):
            def query(self, script, kind=None):
                if script == 'get_browsed_genre' and self.rows:
                    return 'Disco'
                return super().query(script, kind)

        peer = Peer(root, {
            (apple, 'Exact opener The Fixture'): (('netsearch://ap12', 'Private unrelated title', 300_000),),
            (root, 'disco'): (('netsearch://bp13', 'Private matching genre', 300_000),),
        })
        job, = jobs
        original_read = self.session.catalog.selected

        def read(client, details, **options):
            if peer.folder == root and job.terms[job.term_index] == 'An alternate Another Artist':
                raise PlaybackReadTimeout('Private native failure text')
            return original_read(client, details, **options)

        with (patch.object(self.session.catalog, 'selected', side_effect=read),
              patch('hyphy_curator.opening.recommend_opening', return_value=()) as rank):
            for _ in range(100):
                job.step(peer)
                if job.done:
                    break
                self.now += .25

        self.assertTrue(job.done)
        self.assertIsNone(job.first_playable)
        rank.assert_called_once()
        self.session.update(active=False, phase='catalog-ready')
        with patch.object(self.session, 'start_rolling_opening') as start:
            self.agent.tick(force=True)
        start.assert_not_called()
        request = self.agent.playback_request
        self.assertEqual(request['status'], 'failed')
        diagnosis = request['openingDiagnostics']
        self.assertEqual(diagnosis['shortlistSeconds'], .75)
        self.assertEqual(diagnosis['rankedSearches'], 2)
        self.assertEqual(diagnosis['native']['outcome'], 'rank-no-match')
        self.assertEqual([(a['provider'], a['outcome']) for a in diagnosis['native']['attempts']], [
            ('beatport', 'no-row-observed'), ('apple-music', 'filtered'),
            ('beatport', 'read-timeout'), ('apple-music', 'no-row-observed'),
            ('beatport', 'rank-no-match'),
        ])
        self.assertEqual(diagnosis['native']['attempts'][-1]['eligibleRows'], 1)
        self.assertEqual(diagnosis['native']['attempts'][1]['rejections'], {'title':1})
        self.assertGreater(diagnosis['native']['elapsedSeconds'], 0)
        self.assertEqual(diagnosis['native']['firstQueryAttemptSeconds'], 0)
        for private in ('Private', 'netsearch:', 'Exact opener', 'An alternate', request['firstRecordSearch']):
            self.assertNotIn(private, json.dumps(diagnosis))

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_genre_recovery_does_not_relax_an_artist_track_era_or_multiple_styles(self):
        from hyphy_curator.opening import OpeningBrief

        for brief in (OpeningBrief(artist='The Fixture',genres=('disco',)),
                      OpeningBrief(title='Named recording',genres=('disco',)),
                      OpeningBrief(genres=('disco',),start_year=1970,end_year=1979),
                      OpeningBrief(genres=('disco','house')), OpeningBrief()):
            with self.subTest(brief=brief):
                selection = curated_opening.OpeningSelection('open',brief,opening().leads)
                self.assertIsNone(curated_opening.native_genre_recovery(selection,self.session.catalog.keywords))
                if brief.genres != ('disco','house'):
                    self.assertEqual(curated_opening.native_genre_shortlist(
                        selection,self.session.catalog.keywords,request_text='play some disco'),())

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_cold_style_lookup_rejects_echoed_prompts_and_dropped_constraints(self):
        from hyphy_curator.opening import OpeningBrief

        def searches(prompt, genre):
            selection = curated_opening.OpeningSelection('open',OpeningBrief(genres=(genre,)),())
            return curated_opening.native_genre_shortlist(selection,self.session.catalog.keywords,request_text=prompt)

        self.assertEqual(searches('play some warm house','play some warm house'),())
        self.assertEqual(searches('play house but no tech house','tech house'),())
        self.assertEqual(searches('play house by The Fixture','house'),())
        self.assertEqual(searches('play 1990s house','house'),())
        self.assertEqual(searches('play a nineties warm house set','deep house'),())
        self.assertEqual([term for term,_ in searches('play some laid-back jazz','jazz')],['jazz'])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_recent_measured_discovery_is_ranked_only_after_the_current_root_is_verified(self):
        from hyphy_curator.opening import OpeningBrief, recommend_opening

        class GenrePeer(ExactSearchPeer):
            def query(self, script, kind=None):
                if script=='get_browsed_genre' and self.rows:
                    return 'Nu Disco / Disco'
                return super().query(script, kind)

        selected = curated_opening.OpeningSelection('open',OpeningBrief(genres=('disco',)),opening().leads)
        self.resolver.return_value = selected
        root, child = 'beatport:', 'beatport:/Top 100'
        crate = self.session.crate
        cache_time = 200_000
        jobs = []
        def capture_job(*args, **kwargs):
            job = CatalogSearch(*args,clock=lambda:self.now,**kwargs)
            jobs.append(job)
            return job

        with patch.object(crate,'clock',side_effect=lambda:cache_time):
            old = {**self.native_opening('Stale Disco','netsearch://bp201'),'genre':'Disco'}
            crate.upsert(old,source='analysis',analysis='analyzed')
            cache_time += 24*3600+1
            expected = {**self.native_opening('Recent Disco','netsearch://bp202'),'genre':'Nu Disco / Disco'}
            foreign_scope = {**self.native_opening('Nested Chart','netsearch://bp203'),'genre':'Disco'}
            foreign_scope['engine']['folder_id'] = identity(child)
            unmeasured = {**self.native_opening('Unmeasured','netsearch://bp204'),'genre':'Disco','engineChecked':True}
            unsuitable = {**self.native_opening('Same Provider Different Genre','netsearch://bp205'),'genre':'Nu Disco'}
            foreign_provider = {**self.native_opening('Foreign Provider','netsearch://ap206'),'genre':'Disco',
                                'catalog':{'provider':'apple-music','track_id':'206'}}
            for row in (expected,foreign_scope,unsuitable,foreign_provider):
                crate.upsert(row,source='analysis',analysis='analyzed')
            crate.upsert(unmeasured,source='discovery')
            with (patch('hyphy_engine.vdj_session.CatalogSearch',side_effect=capture_job),
                  patch.object(self.session,'_launch',side_effect=lambda work,phase:self.session.update(active=True,phase=phase)),
                  patch('hyphy_engine.curated_opening.begin',side_effect=lambda work:completed(work())),
                  patch('hyphy_curator.opening.recommend_opening',wraps=recommend_opening) as rank):
                request = self.agent.message('Play some disco.',source='voice',message_id='cached-style',approved=True)['playbackRequest']
                job, = jobs
                self.session.state['telemetry'] = {'decks':[{'deck':deck,'playing':False} for deck in (1,2)]}
                peer = GenrePeer(child,{(root,'Recent Disco'):(
                    ('netsearch://bp299','Recent Disco',300_000,'Different Edition',None),
                    ('netsearch://bp202','Recent Disco',300_000,'The Fixture',None),
                )})
                for _ in range(32):
                    job.step(peer)
                    if job.done:
                        break
                    self.now += .25
                rank.assert_called_once()
                self.assertEqual([row.ref for row in rank.call_args.kwargs['evidence']],[('beatport','202')])
                self.assertIsNone(rank.call_args.kwargs['discover'])

        self.assertTrue(job.done)
        self.assertEqual(peer.commands[:2],[(child,'browser_gotofolder "beatport:"'),(root,'search "Recent Disco"')])
        self.assertEqual([script for _,script in peer.commands if script.startswith('search ')],['search "Recent Disco"'])
        self.assertEqual(job.first_playable,expected['id'])
        self.assertEqual(self.session.snapshot()['catalogSearch']['openingNonce'],request['firstRecordSearch'])
        self.session.update(active=False,phase='catalog-ready')
        with patch.object(self.session,'start_rolling_opening') as start:
            self.agent.tick(force=True)
        start.assert_called_once()
        self.assertEqual(start.call_args.args,(expected['id'],))
        self.assertEqual(start.call_args.kwargs['expected_folder'],identity(root))
        self.assertEqual(self.agent.playback_request['openingRecovery'],'cached-native-genre')

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_cached_probe_miss_goes_back_to_normal_public_ranks_within_same_deadline(self):
        from hyphy_curator.opening import OpeningBrief

        selected = curated_opening.OpeningSelection('open',OpeningBrief(genres=('disco',)),opening().leads)
        root = 'beatport:'
        cached = {**self.native_opening('Recent Disco','netsearch://bp202'),'genre':'Disco'}
        self.session.crate.upsert(cached,source='analysis',analysis='analyzed')
        job = CatalogSearch(self.session,['Public rank'], '', '', 40, 300, clock=lambda:self.now,
            authorize=lambda:None,search_services=True,opening_nonce='test',opening_picks=(lambda row:True,),
            opening_recovery=curated_opening.native_genre_recovery(selected,self.session.catalog.keywords))
        peer = ExactSearchPeer(root,{(root,'Public rank'):(('netsearch://bp12','Public rank',300_000),)})
        for _ in range(45):
            job.step(peer)
            if job.done:
                break
            self.now += .25
        self.assertTrue(job.done)
        self.assertEqual([(folder,script) for folder,script in peer.commands if script.startswith('search ')],
                         [(root,'search "Recent Disco"'),(root,'search "Public rank"')])
        self.assertEqual(job.deadline,35)
        self.assertEqual(job.first_playable,'virtualdj:'+identity('netsearch://bp12'))
        self.assertNotIn('openingRecovery',self.session.snapshot()['catalogSearch'])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_cached_probe_unavailable_does_not_hide_the_public_shortlist(self):
        from hyphy_curator.opening import OpeningBrief
        from hyphy_engine.catalog import CatalogTemporarilyUnavailable

        chosen = curated_opening.OpeningSelection('open',OpeningBrief(genres=('disco',)),opening().leads)
        cached = {**self.native_opening('Recent Disco','netsearch://bp202'),'genre':'Disco'}
        self.session.crate.upsert(cached,source='analysis',analysis='analyzed')
        job = CatalogSearch(self.session,['Public rank'], '', '', 40, 300, clock=lambda:self.now,
            authorize=lambda:None,search_services=True,opening_nonce='test',opening_picks=(lambda row:True,),
            opening_recovery=curated_opening.native_genre_recovery(chosen,self.session.catalog.keywords))
        root = 'beatport:'
        peer = ExactSearchPeer(root,{(root,'Public rank'):(('netsearch://bp12','Public rank',300_000),)})
        native_selected = self.session.catalog.selected

        def selected(*args,**kwargs):
            if job.cached_opening_deadline is not None:
                raise CatalogTemporarilyUnavailable()
            return native_selected(*args,**kwargs)

        with patch.object(self.session.catalog,'selected',side_effect=selected):
            for _ in range(45):
                job.step(peer)
                if job.done:
                    break
                self.now += .25
        self.assertTrue(job.done)
        self.assertEqual(job.first_playable,'virtualdj:'+identity('netsearch://bp12'))
        self.assertNotIn('openingRecovery',self.session.snapshot()['catalogSearch'])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_cached_probe_browser_transients_leave_public_order_and_deadline_intact(self):
        from hyphy_curator.opening import OpeningBrief
        from hyphy_engine.catalog import CatalogTemporarilyUnavailable
        from hyphy_engine.dj_bridge import BridgeDeadlineReached
        from hyphy_engine.playback import PlaybackReadTimeout

        chosen = curated_opening.OpeningSelection('open',OpeningBrief(genres=('disco',)),opening().leads)
        recovery = curated_opening.native_genre_recovery(chosen,self.session.catalog.keywords)
        cached = {**self.native_opening('Recent Disco','netsearch://bp202'),'genre':'Disco'}
        self.session.crate.upsert(cached,source='analysis',analysis='analyzed')
        root = 'beatport:'
        public_terms = ['Public first rank','Public second rank']
        faults = (('search',CatalogTemporarilyUnavailable),('reset',BridgeDeadlineReached),
                  ('advance',PlaybackReadTimeout))

        for method, exc in faults:
            with self.subTest(method=method):
                self.now = 10
                peer = ExactSearchPeer(root,{
                    (root,'Recent Disco'):(('netsearch://bp203','Wrong cached row',300_000),),
                    (root,'Public second rank'):(('netsearch://bp12','Public second rank',300_000),),
                })
                job = CatalogSearch(self.session,public_terms[:], '', '', 40, 300, clock=lambda:self.now,
                    authorize=lambda:None,search_services=True,opening_nonce='test',
                    opening_picks=(lambda row:False,lambda row:row['title']=='Public second rank'),
                    opening_recovery=recovery)
                browser_method = getattr(self.session.catalog,method)
                failures = []

                def fail_on_cached_probe(*args, **kwargs):
                    if job.cached_opening_deadline is not None:
                        failures.append(job.phase)
                        raise exc('Temporary catalog failure.')
                    return browser_method(*args, **kwargs)

                with patch.object(self.session.catalog,method,side_effect=fail_on_cached_probe):
                    for _ in range(60):
                        job.step(peer)
                        if job.done:
                            break
                        self.now += .25

                self.assertEqual(len(failures),1)
                self.assertTrue(job.done)
                self.assertEqual(job.first_playable,'virtualdj:'+identity('netsearch://bp12'))
                self.assertEqual(job.deadline,35)
                self.assertEqual(job.terms,public_terms)
                self.assertEqual(len(job.opening_picks),len(public_terms))
                self.assertEqual([(folder,script) for folder,script in peer.commands
                                  if script.startswith('search "Public')],
                    [(root,'search "Public first rank"'),('applemusic:','search "Public first rank"'),
                     (root,'search "Public second rank"')])
                self.assertNotIn('openingRecovery',self.session.snapshot()['catalogSearch'])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_cached_probe_rechecks_the_native_folder_before_sending_its_exact_search(self):
        from hyphy_curator.opening import OpeningBrief

        selected = curated_opening.OpeningSelection('open',OpeningBrief(genres=('disco',)),opening().leads)
        cached = {**self.native_opening('Recent Disco','netsearch://bp202'),'genre':'Disco'}
        self.session.crate.upsert(cached,source='analysis',analysis='analyzed')
        job = CatalogSearch(self.session,['Public rank'], '', '', 40, 300, clock=lambda:self.now,
            authorize=lambda:None,search_services=True,opening_nonce='test',opening_picks=(lambda row:True,),
            opening_recovery=curated_opening.native_genre_recovery(selected,self.session.catalog.keywords))
        peer = ExactSearchPeer('beatport:',{})
        job.step(peer)
        self.assertIsNotNone(job.cached_opening_deadline)
        peer.folder = 'applemusic:'
        with self.assertRaisesRegex(BridgeError,'folder changed'):
            job.step(peer)
        self.assertEqual(peer.commands,[])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_cached_apple_opening_retries_only_an_initial_unselected_locator(self):
        from hyphy_curator.opening import OpeningBrief
        from hyphy_engine.playback import PlaybackReadTimeout

        root = 'applemusic:'
        locator = 'netsearch://ap202'
        track = self.native_opening('Recent Disco',locator)
        track.update(genre='Disco',catalog={'provider':'apple-music','track_id':'202'})
        track['engine']['folder_id'] = identity(root)
        self.session.crate.upsert(track,source='analysis',analysis='analyzed')
        self.session.state['telemetry'] = {'decks':[{'deck':deck,'playing':False} for deck in (1,2)]}
        opening_selection = curated_opening.OpeningSelection('open',OpeningBrief(genres=('disco',)),opening().leads)
        recovery = curated_opening.native_genre_recovery(opening_selection,self.session.catalog.keywords)

        unselected = {'unselected','wrong-row','persistent','ranked','expired','late-folder','revoked','folder'}
        for fault in ('unselected','already-first','wrong-row','persistent','metadata','confirmation',
                      'ranked','expired','late-folder','revoked','folder'):
            with self.subTest(fault=fault):
                test = self
                self.now = 10
                authorized = True

                def authorize():
                    if not authorized:
                        raise BridgeError('Opening authorization ended.')

                class Peer(ExactSearchPeer):
                    term = None
                    locator_reads = 0
                    fault_observed = False

                    def send(self, script):
                        super().send(script)
                        if script.startswith('search '):
                            self.term = script.split('"')[1]
                            self.locator_reads = 0
                        if (script.startswith('browser_window ') and self.rows
                                and self.term == ('Public rank' if fault == 'ranked' else 'Recent Disco')
                                and fault in unselected):
                            self.index = -1

                    def query(self, script, kind=None):
                        nonlocal authorized
                        if script == 'get_browsed_folder_path' and self.fault_observed and fault == 'late-folder':
                            test.now = max(test.now,15)
                        if script == 'get_browsed_filepath':
                            self.locator_reads += 1
                        if ((script == 'get_browsed_filepath' and self.index == -1)
                                or (self.term == 'Recent Disco' and (
                                    (script == 'get_browsed_filepath' and (
                                        fault == 'persistent' or (fault == 'confirmation' and self.locator_reads == 2)))
                                    or (script == 'get_browsed_bpm' and fault == 'metadata')))):
                            self.fault_observed = True
                            if fault == 'expired':
                                test.now = 15
                            elif fault == 'revoked':
                                authorized = False
                            elif fault == 'folder':
                                self.folder = 'beatport:'
                            raise PlaybackReadTimeout('No selection response.')
                        if script == 'get_browsed_genre' and self.rows:
                            return 'Disco'
                        return super().query(script,kind)

                peer = Peer(root,{
                    (root,'Recent Disco'):(
                        (('netsearch://ap203' if fault in ('ranked','wrong-row') else locator),
                         'Recent Disco',300_000,'The Fixture'),),
                    (root,'Public rank'):(('netsearch://ap12','Public rank',300_000,'The Fixture'),),
                })
                job = CatalogSearch(self.session,['Public rank'],'','',40,300,clock=lambda:self.now,
                    authorize=authorize,search_services=True,opening_nonce='test',
                    opening_picks=(lambda row:row['title']=='Public rank',),opening_recovery=recovery)

                def search_until(predicate):
                    for _ in range(60):
                        job.step(peer)
                        if predicate():
                            return
                        self.now += .25
                    self.fail('Catalog search did not reach its expected state.')

                if fault in ('revoked','folder'):
                    with self.assertRaisesRegex(BridgeError,'authorization ended|folder changed'):
                        search_until(lambda:job.done)
                    self.assertIsNone(job.first_playable)
                elif fault == 'ranked':
                    search_until(lambda:peer.fault_observed)
                    self.assertIsNone(job.first_playable)
                else:
                    search_until(lambda:job.done)
                    expected = track['id'] if fault in ('unselected','already-first') else 'virtualdj:'+identity('netsearch://ap12')
                    self.assertEqual(job.first_playable,expected)
                commands = [script for _,script in peer.commands]
                if fault in ('unselected','persistent'):
                    self.assertEqual(commands.count('browser_scroll +1'),1)
                elif fault == 'wrong-row':
                    self.assertNotIn('virtualdj:'+identity('netsearch://ap203'),job.seen)
                    self.assertEqual(commands.count('browser_scroll +1'),3)
                elif fault != 'ranked':
                    self.assertNotIn('browser_scroll +1',commands)
                else:
                    # Two ordinary scans past the wrong cached row, then one regular ranked advance.
                    self.assertEqual(commands.count('browser_scroll +1'),3)
                self.assertTrue(all(script.startswith(('search ','browser_')) for script in commands))

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_cached_apple_opening_checks_two_exact_recordings_with_one_deadline(self):
        from hyphy_curator.opening import OpeningBrief
        from hyphy_engine.catalog import CatalogTemporarilyUnavailable
        from hyphy_engine.playback import PlaybackReadTimeout

        root = 'applemusic:'
        cached_titles = ('Recent Disco', 'Another Disco')
        primary, alternate = [self.native_opening(title, f'netsearch://ap{index}')
                              for index,title in enumerate(cached_titles,202)]
        for row in (alternate,primary):
            row.update(genre='Disco',artist=row['title']+' Artist',
                       catalog={'provider':'apple-music','track_id':str(202 if row is primary else 203)})
            row['engine']['folder_id'] = identity(root)
        same_artist = self.native_opening('Same Artist Disco','netsearch://ap207')
        same_artist.update(genre='Disco', artist=primary['artist'],
                           catalog={'provider':'apple-music','track_id':'207'})
        same_artist['engine']['folder_id'] = identity(root)
        for row in (alternate,same_artist,primary):
            self.session.crate.upsert(row,source='analysis',analysis='analyzed')
        selection = curated_opening.OpeningSelection('open',OpeningBrief(genres=('disco',)),opening().leads)
        recovery = curated_opening.native_genre_recovery(selection,self.session.catalog.keywords)
        queries = tuple(self.session.catalog.keywords(row['title'],row['artist']) for row in (primary,alternate))
        cached_records = recovery.cached_picks(self.session.crate, identity(root), 'apple-music',
                                               self.session.availability, alternate=True)
        self.assertEqual([row['id'] for row in cached_records],[primary['id'],alternate['id']])

        primary_hits = ('primary-hit','recorded-primary','late-primary')
        primary_exact = ('single','hard-cutoff',*primary_hits)
        proof_times = {'recorded-primary':12.447,'late-primary':12.58,'hard-cutoff':15.0}
        for fault in ('success','primary-invisible','both-invisible','both-miss','provider-outage',
                      'stop','root-changed','cutoff',*primary_hits,'hard-cutoff','single'):
            with self.subTest(fault=fault):
                session = DJSession(Lock(), client_factory=Mock(side_effect=AssertionError('No native host')))
                self.addCleanup(session.crate.close)
                session.state['telemetry'] = {'decks':[{'deck':deck,'playing':False} for deck in (1,2)]}
                for row in (alternate,same_artist,primary):
                    session.crate.upsert(row,source='analysis',analysis='analyzed')
                self.now = 10
                test = self
                allowed = True
                header_scrolls = []

                def authorize():
                    if not allowed:
                        raise BridgeError('Opening authorization ended.')

                class Peer(ExactSearchPeer):
                    term = None
                    late = False
                    metadata_read = False

                    def send(self, script):
                        if script=='browser_scroll +1' and self.index==-1:
                            header_scrolls.append(self.term)
                        super().send(script)
                        if script.startswith('search '):
                            self.term = script.split('"')[1]
                            self.metadata_read = False
                        if script.startswith('browser_window ') and self.term in queries:
                            self.index = -1

                    def query(self, script, kind=None):
                        if self.late and script=='get_browsed_folder_path':
                            self.late = False
                            test.now = 15
                        if script=='get_browsed_filepath' and self.term==queries[0] and fault=='provider-outage':
                            test.now = 12.6
                            raise CatalogTemporarilyUnavailable('The current provider is unavailable.')
                        if script=='get_browsed_filepath' and self.index==-1:
                            test.now += .2
                            raise PlaybackReadTimeout('The result header has no locator.')
                        if (script=='get_browsed_filepath' and self.term==queries[0] and self.metadata_read
                                and fault in proof_times):
                            test.now = max(test.now,proof_times[fault])
                        if script=='get_browsed_filepath' and ((self.term == queries[0] and fault=='primary-invisible')
                                                               or (self.term in queries and fault=='both-invisible')):
                            raise PlaybackReadTimeout('The cache probe still has no locator after one scroll.')
                        if script=='get_browsed_genre' and self.rows:
                            self.metadata_read = True
                            return 'Dance' if self.term==queries[0] and fault not in primary_exact else 'Disco'
                        return super().query(script,kind)

                peer = Peer(root,{
                    (root,queries[0]):tuple((f'netsearch://ap{number}',primary['title'],300_000,primary['artist'])
                                            for number in ((202,) if fault in primary_exact else range(210,218))),
                    (root,queries[1]):((f"netsearch://ap{204 if fault=='both-miss' else 203}",
                                       alternate['title'],300_000,alternate['artist']),),
                    (root,'Public rank'):(('netsearch://ap12','Public rank',300_000,'The Fixture'),),
                })
                job = CatalogSearch(session,['Public rank'],'','',40,300,clock=lambda:self.now,
                    authorize=authorize,search_services=True,opening_nonce='test',
                    opening_picks=(lambda row:row['title']=='Public rank',),opening_recovery=recovery)

                def step_until(predicate):
                    for _ in range(140):
                        job.step(peer)
                        if predicate():
                            return
                        self.now += .1
                    self.fail('Catalog search did not settle within the test budget.')

                if fault=='single':
                    with patch.object(session.crate,'opening_style_evidence',return_value=cached_records[:1]):
                        step_until(lambda:job.cached_opening_deadline is not None)
                    self.assertEqual((job.cached_opening_terms,job.cached_opening_deadline,
                                      job.cached_opening_attempt_deadline),(1,15,15))
                    step_until(lambda:job.done)
                    self.assertEqual(job.first_playable,primary['id'])
                elif fault in primary_hits:
                    step_until(lambda:job.done)
                    self.assertEqual(job.first_playable,primary['id'])
                    self.assertEqual([script for _,script in peer.commands if script.startswith('search ')],
                                     [f'search "{queries[0]}"'])
                    if fault=='late-primary':
                        self.assertGreater(self.now,job.cached_opening_attempt_deadline)
                    self.assertLess(self.now,job.cached_opening_deadline)
                elif fault in ('provider-outage','hard-cutoff'):
                    step_until(lambda:job.done)
                    self.assertEqual(job.first_playable,'virtualdj:'+identity('netsearch://ap12'))
                    self.assertEqual([script for _,script in peer.commands if script.startswith('search ')],
                                     [f'search "{queries[0]}"','search "Public rank"'])
                    self.assertEqual(job.opening_attempts[0]['outcome'],
                                     'unavailable' if fault=='provider-outage' else 'deadline')
                else:
                    step_until(lambda:job.terms[0]==queries[1])
                    self.assertEqual((job.cached_opening_terms,job.cached_opening_deadline,
                                      job.cached_opening_attempt_deadline),(1,15,15))
                    self.assertFalse(job.cached_opening_selection_advanced)
                    if fault=='stop':
                        allowed = False
                    elif fault=='root-changed':
                        peer.folder = 'beatport:'
                    elif fault=='cutoff':
                        peer.late = True
                    if fault in ('stop','root-changed'):
                        with self.assertRaisesRegex(BridgeError,'authorization ended|folder changed'):
                            step_until(lambda:job.done)
                        self.assertIsNone(job.first_playable)
                    else:
                        step_until(lambda:job.done)
                        self.assertEqual(job.first_playable,alternate['id'] if fault in ('success','primary-invisible') else
                                         'virtualdj:'+identity('netsearch://ap12'))
                    expected = [queries[0]]
                    if fault in ('success','primary-invisible','both-invisible','both-miss'):
                        expected.append(queries[1])
                    if fault in ('both-invisible','both-miss','cutoff'):
                        expected.append('Public rank')
                    self.assertEqual([(folder,script) for folder,script in peer.commands if script.startswith('search ')],
                                     [(root,f'search "{term}"') for term in expected])
                    if fault=='success':
                        self.assertEqual(header_scrolls,list(queries))
                        self.assertLess(self.now,15)
                        self.assertEqual([attempt['path'] for attempt in job.opening_attempts],['cache-exact','cache-exact'])
                        self.assertGreater(job.opening_attempts[0]['rejections']['exactLead'],0)
                    if fault in ('primary-invisible','both-invisible'):
                        self.assertEqual(header_scrolls,list(queries))
                        self.assertEqual((job.opening_attempts[0]['rowsRead'],job.opening_attempts[0]['outcome']),
                                         (0,'read-timeout'))
                        self.assertLess(job.opening_attempts[0]['elapsedSeconds'],2.35)
                self.assertTrue(all(script.startswith(('search ','browser_')) for _,script in peer.commands))
                self.assertFalse(any(session.availability.blocked(row['id']) for row in (primary,alternate)))

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_idle_cache_opener_rechecks_deadline_and_authority_at_admission(self):
        from hyphy_curator.opening import OpeningBrief
        from hyphy_engine.record_crate import RecordCrate
        from tempfile import TemporaryDirectory

        root = 'beatport:'
        track = {**self.native_opening('Recent Disco', 'netsearch://bp721'), 'genre':'Disco'}
        selection = curated_opening.OpeningSelection('open',OpeningBrief(genres=('disco',)),opening().leads)
        query = self.session.catalog.keywords(track['title'],track['artist'])
        ranked_id = 'virtualdj:'+identity('netsearch://bp722')
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for fault in ('deadline','request','root','missing','unknown','playing','ready'):
            with self.subTest(fault=fault):
                session = DJSession(Lock(), crate=RecordCrate(Path(directory.name)/f'{fault}.sqlite'),
                                    client_factory=Mock(side_effect=AssertionError('No native host')))
                self.addCleanup(session.crate.close)
                session.crate.upsert(track,source='analysis',analysis='analyzed')
                session.state.update(active=True,phase='discovering',candidates=[track],
                                     telemetry={'decks':[{'deck':1,'playing':False},{'deck':2,'playing':False}]})
                previous_position = {'query':'Previous search','position':3}
                session.positions[track['id']] = previous_position
                self.now = 10
                authority = True

                def authorize():
                    if not authority:
                        raise BridgeError('Opening authorization ended.')

                class Peer(ExactSearchPeer):
                    def query(self, script, kind=None):
                        if self.rows and script == 'get_browsed_genre':
                            return 'Disco'
                        return super().query(script,kind)

                peer = Peer(root,{
                    (root,query):(('netsearch://bp721',track['title'],300_000,track['artist']),),
                    (root,'Public rank'):(('netsearch://bp722','Public rank',300_000),),
                })
                recovery = curated_opening.native_genre_recovery(selection,session.catalog.keywords)
                job = CatalogSearch(session,['Public rank'],'','',40,300,clock=lambda:self.now,
                    authorize=authorize,search_services=True,opening_nonce='test',
                    opening_picks=(lambda row:row['id']==ranked_id,),opening_recovery=recovery)
                bounded_candidates = session._bounded_candidates
                staged = []

                def stage(records, **options):
                    nonlocal authority
                    prepared = bounded_candidates(records,**options)
                    if job.cached_opening_deadline is not None and any(row['id']==track['id'] for row in prepared):
                        staged.append(self.now)
                        if fault=='deadline':
                            self.now = job.cached_opening_deadline
                        elif fault=='request':
                            authority = False
                        elif fault=='root':
                            session.folder = {'id':identity('applemusic:')}
                        elif fault=='missing':
                            session.state['telemetry'] = None
                        elif fault in ('unknown','playing'):
                            session.state['telemetry']['decks'][0]['playing'] = None if fault=='unknown' else True
                    return prepared

                def run():
                    for _ in range(65):
                        job.step(peer)
                        if job.done:
                            return
                        self.now += .2
                    self.fail('Catalog search did not finish.')

                with patch.object(session,'_bounded_candidates',side_effect=stage):
                    if fault in ('request','root','missing','unknown','playing'):
                        with self.assertRaisesRegex(BridgeError,'authorization ended|catalog.*changed|paused'):
                            run()
                    else:
                        run()
                self.assertEqual(len(staged),1)
                self.assertLess(staged[0],15)
                self.assertIsNone(session.crate.locator(track['id']))
                self.assertEqual([script for _,script in peer.commands if script.startswith('search ')],
                                 [f'search "{query}"', 'search "Public rank"'] if fault=='deadline'
                                 else [f'search "{query}"'])
                working = next(row for row in session.state['candidates'] if row['id']==track['id'])
                if fault=='ready':
                    self.assertEqual(job.first_playable,track['id'])
                    self.assertEqual(working['bpm'],122)
                    self.assertEqual(session.positions[track['id']],{'query':query,'position':0})
                else:
                    self.assertEqual(working,track)
                    self.assertEqual(session.positions[track['id']],previous_position)
                    self.assertNotIn(track['id'],job.seen)
                    if fault=='deadline':
                        self.assertEqual(job.first_playable,ranked_id)
                        self.assertEqual(job.matched,1)
                        attempt = job.opening_attempts[0]
                        self.assertEqual((attempt['outcome'],attempt['rowsRead'],attempt['eligibleRows']),('deadline',1,0))
                    else:
                        self.assertIsNone(job.first_playable)
                        self.assertEqual((job.matched,job.added),(0,0))

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_disco_recovery_accepts_affirmative_native_tags_without_punctuation_expansion(self):
        from hyphy_curator.opening import OpeningBrief

        selection = curated_opening.OpeningSelection('open',OpeningBrief(genres=('disco',)),opening().leads)
        recovery = curated_opening.native_genre_recovery(selection,self.session.catalog.keywords)
        plain = {**self.native_opening(locator='netsearch://bp12'),'genre':'Disco'}
        combined = {**self.native_opening(locator='netsearch://bp13'),'genre':'Nu Disco / Disco'}
        self.assertTrue(recovery.accepts(plain))
        self.assertTrue(recovery.accepts(combined))
        self.assertEqual(recovery.pick([combined]),combined['id'])
        for unsupported in ('Nu Disco','Nu Disco/Disco','Nu Disco /// Disco','Nu Disco / !Disco',
                            'Nu Disco / Disco / Dance'):
            with self.subTest(tag=unsupported):
                self.assertFalse(recovery.accepts({**plain,'genre':unsupported}))

    @staticmethod
    def native_opening(title='Exact opener', locator='netsearch://bp11'):
        digest = identity(locator)
        return {'id':'virtualdj:'+digest,'title':title,'artist':'The Fixture','bpm':124,
                'year':1998,'duration':300,'remix':'Club Mix',
                'catalog':{'provider':'beatport','track_id':locator.removeprefix('netsearch://bp')},
                'engine':{'selection_id':digest,'folder_id':identity('beatport:')}}

    def rejected_curated_session(self, *, attempts=(), witnessed=True, selection=None):
        track=self.native_opening()
        identifier=track['id']
        request_id='stream-opening'
        nonce='a'*32
        startup_id='b'*32
        self.session.folder={'id':identity('beatport:'),'name':'Beatport'}
        receipt={'id':startup_id,'status':'blocked','requestedIds':[identifier]}
        if witnessed:
            receipt['rejectedLoad']={'trackId':identifier,'selectionId':track['engine']['selection_id'],
                                     'folderId':self.session.folder['id']}
        self.session.update(active=False,phase='error',order=[track],candidates=[track],startup=receipt,
                            lastError='Native stream rejected before Play.',startedAt=None)
        self.agent.state['messages']=[{'role':'user','id':request_id,'source':'voice','text':'Play a house set.'}]
        selection = selection or opening()
        shortlist = curated_opening.shortlist(selection,self.session.catalog.keywords,
                                              qualify_ranked=self.session.catalog.ranked_opening_keywords)
        self.agent.curated_opening_match=(nonce,shortlist,selection)
        self.agent.playback_request={'id':request_id,'sessionId':self.session.state['id'],
            'revision':self.agent.state['revision'],'status':'starting','source':'voice','freshQueue':True,
            'curatedOpening':True,'firstRecordSearch':nonce,'firstRecordEpoch':0,
            'orderIds':[identifier],'startupId':startup_id,'expiresAt':20,'firstRecordDeadline':19,
            'rejectedOpeners':list(attempts),'intent':'Play a house set.'}
        return track

    def test_rejected_curated_opening_reuses_original_shortlist_and_request(self):
        failed=self.rejected_curated_session()
        request=self.agent.playback_request
        original_session=request['sessionId']
        with patch.object(self.session,'discover_more') as discover:
            self.agent.tick(force=True)
        discover.assert_called_once()
        options=discover.call_args.kwargs
        searches=options['opening_shortlist']
        self.assertEqual([term for term,_ in searches],['Exact opener','An alternate'])
        self.assertFalse(searches[0][1](failed))
        self.assertTrue(searches[0][1](self.native_opening(locator='netsearch://bp12')))
        self.assertTrue(options['search_services'])
        self.assertIs(self.agent.playback_request,request)
        self.assertEqual(request['status'],'choosing')
        self.assertNotEqual(request['sessionId'],original_session)
        self.assertEqual(request['firstRecordDeadline'],19)
        self.assertEqual(request['rejectedOpeners'],[failed['id']])
        self.assertEqual(request['replacesRejected'],failed['engine']['selection_id'])
        self.assertNotIn('startupId',request)
        self.assertEqual(self.session.state['order'],[])
        self.planner.assert_not_called()
        self.resolver.assert_not_called()
        options['authorize']()
        self.now=19
        with self.assertRaisesRegex(BridgeError,'replacement opening lookup timed out'):
            options['authorize']()

    def test_rejected_ranked_genre_opener_keeps_qualified_queries_and_diagnostics(self):
        from hyphy_curator.opening import OpeningBrief

        selection = curated_opening.OpeningSelection('open', OpeningBrief(genres=('house',)), opening().leads)
        rejected = self.rejected_curated_session(selection=selection)
        with patch.object(self.session,'discover_more') as discover:
            self.agent.tick(force=True)
        candidates = discover.call_args.kwargs['opening_shortlist']
        self.assertEqual([term for term,_ in candidates],['Exact opener The Fixture','An alternate Another Artist'])
        self.assertEqual(candidates[0][1].rejection(rejected),'rejectedOpening')
        alternate = {**self.native_opening('An alternate','netsearch://bp12'),
                     'artist':'Another Artist','remix':None,'genre':'House'}
        check = candidates[1][1]
        self.assertTrue(check(alternate))
        self.assertEqual(check.rejection({**alternate,'artist':'Wrong Artist'}),'artistCredit')

    def test_rejected_start_fails_closed_after_play_or_changed_control_and_budget(self):
        for failure in ('unconfirmed','post-play','epoch','expired','exhausted','new-operator'):
            with self.subTest(failure=failure):
                self.now=10
                self.session.state['copilot']['selectionEpoch']=0
                options={'witnessed':failure!='unconfirmed',
                         'attempts':('earlier-1','earlier-2') if failure=='exhausted' else ()}
                self.rejected_curated_session(**options)
                if failure=='post-play':
                    self.session.state['startup']['playingAt']=11
                if failure=='epoch':
                    self.session.state['copilot']['selectionEpoch']=1
                if failure=='expired':
                    self.now=19
                if failure=='new-operator':
                    self.agent.state['messages'].append({'role':'user','id':'newer-request'})
                with patch.object(self.session,'discover_more') as discover:
                    self.agent.tick(force=True)
                discover.assert_not_called()
                self.assertEqual(self.agent.playback_request['status'],'failed')

    def test_stalled_curated_replacement_requires_verified_pause_and_same_deck(self):
        for case in ('voice','typed','unknown pause','foreign paused deck','another deck playing','seek','fader'):
            with self.subTest(case=case):
                failed = self.rejected_curated_session(witnessed=False)
                request = self.agent.playback_request
                if case=='typed':
                    request['source'] = 'typed'
                    self.agent.state['messages'][-1]['source'] = 'typed'
                receipt = self.session.state['startup']
                digest=failed['engine']['selection_id']
                cue={'beat':-.008,'positionMs':-4,'crossfader':0,'deckCount':4,
                     'target':{'loaded':True,'selectionId':digest,'volume':.7,'pitch':.5,'pfl':False}}
                receipt['stalledOpening']={'trackId':failed['id'],'selectionId':failed['engine']['selection_id'],
                    'folderId':self.session.folder['id'],'pauseVerified':case!='unknown pause','pausedCue':cue}
                deck_id = 'foreign' if case=='foreign paused deck' else failed['id']
                deck={'deck':1,'id':deck_id,'playing':False,'position':30 if case=='seek' else -.004,'beatPosition':-.008}
                self.session.update(telemetry={'crossfader':.66 if case=='fader' else 0,'decks':[deck,
                    {'deck':2,'id':None,'playing':case=='another deck playing'}]})
                with patch.object(self.session,'discover_more') as discover:
                    self.agent.tick(force=True)
                    if case in ('voice','typed'):
                        discover.assert_called_once()
                        allowed = discover.call_args.kwargs['opening_shortlist'][0][1]
                        self.assertFalse(allowed(failed))
                        self.assertTrue(allowed(self.native_opening(locator='netsearch://bp12')))
                        self.assertEqual(request['replacesStalled'],cue)
                        self.assertEqual(request['replacesRejected'],failed['engine']['selection_id'])
                        self.assertEqual(request['status'],'choosing')
                    else:
                        discover.assert_not_called()
                        self.assertEqual(request['status'],'failed')
                self.planner.assert_not_called()
                self.resolver.assert_not_called()

    def test_verified_stall_gets_one_bounded_replacement_window(self):
        for case in ('recovery window', 'early stall', 'after rejected Load', 'agent expiry', 'request expiry',
                     'already extended', 'late receipt'):
            with self.subTest(case=case):
                self.now = {'late receipt':55, 'early stall':14, 'after rejected Load':30}.get(case,35.1)
                self.agent.deadline = 43 if case == 'agent expiry' else 100
                failed = self.rejected_curated_session(
                    attempts=('prior',) if case in ('after rejected Load','already extended') else (), witnessed=False)
                request = self.agent.playback_request
                request.update(firstRecordDeadline=40 if case == 'already extended' else 35,
                               expiresAt=42 if case == 'request expiry' else 100)
                if case == 'already extended':
                    request['stalledRecoveryGranted'] = True
                digest = failed['engine']['selection_id']
                cue = {'beat':-.008,'positionMs':-4,'crossfader':0,'deckCount':4,
                       'target':{'loaded':True,'selectionId':digest,'volume':.7,'pitch':.5,'pfl':False}}
                startup = self.session.state['startup']
                startup['stalledOpening'] = {
                    'trackId':failed['id'],'selectionId':digest,'folderId':self.session.folder['id'],
                    'pauseVerified':True,'pausedCue':cue,
                }
                self.session.update(telemetry={'crossfader':0,'decks':[
                    {'deck':1,'id':failed['id'],'playing':False,'position':-.004,'beatPosition':-.008},
                    {'deck':2,'id':None,'playing':False},
                ]})
                with patch.object(self.session,'discover_more') as discover:
                    self.agent.tick(force=True)
                if case == 'late receipt':
                    discover.assert_not_called()
                    self.assertEqual(request['status'],'failed')
                    continue
                discover.assert_called_once()
                cutoff = {'agent expiry':43, 'request expiry':42, 'already extended':40}.get(case,55)
                self.assertAlmostEqual(request['firstRecordDeadline'],cutoff)
                self.assertTrue(request['stalledRecoveryGranted'])
                authorize = discover.call_args.kwargs['authorize']
                self.now = cutoff - .1
                authorize()
                self.now = cutoff
                with self.assertRaisesRegex(BridgeError,'replacement opening lookup timed out'):
                    authorize()
                self.now = cutoff - .1
                self.agent.playback_request = {**request}
                with self.assertRaisesRegex(BridgeError,'no longer owns'):
                    authorize()

    def test_single_worker_publishes_rejection_only_for_conclusive_load_errors(self):
        failures = (NativeStreamRejected('Native stream rejected.'),BridgeError('Native readback unconfirmed.'))
        for index, failure in enumerate(failures, start=11):
            with self.subTest(failure=type(failure).__name__):
                track=self.native_opening(locator=f'netsearch://bp{index}')
                self.session.folder={'id':track['engine']['folder_id'],'name':'Beatport'}
                self.session.update(active=True,phase='loading',order=[track],candidates=[track])
                readings={'deck_count':2,'automix':False,'playing':False,'loaded':False}
                with (patch.object(self.session,'read',side_effect=lambda _,field,deck=None:
                                   deck if field=='deck_number' else readings[field]),
                      patch.object(self.session.catalog,'folder',return_value=self.session.folder),
                      patch.object(self.session,'load',side_effect=failure) as load,
                      self.assertRaises(type(failure))):
                    start_and_prepare(self.session,Mock(),[track],single=True)
                load.assert_called_once()
                receipt=(self.session.state['startup'] or {}).get('rejectedLoad')
                self.assertEqual(bool(receipt),isinstance(failure,NativeStreamRejected))
                if receipt:
                    self.assertEqual(receipt['trackId'],track['id'])
                    self.assertEqual(self.session.availability.blocked(track['id'])['code'],'native-stream-rejected')

    def test_worker_will_not_replace_a_foreign_paused_recording(self):
        track=self.native_opening()
        self.session.folder={'id':track['engine']['folder_id'],'name':'Beatport'}
        self.session.update(active=True,phase='loading',order=[track],candidates=[track])
        readings={'deck_count':2,'automix':False,'playing':False,'loaded':True,
                  'selection_id':identity('netsearch://bp98')}
        with (patch.object(self.session,'read',side_effect=lambda _,field,deck=None:
                           deck if field=='deck_number' else readings[field]),
              patch.object(self.session.catalog,'folder',return_value=self.session.folder),
              patch.object(self.session,'load') as load, self.assertRaisesRegex(BridgeError,'paused deck changed')):
            start_and_prepare(self.session,Mock(),[track],single=True,
                              replaces_rejected=identity('netsearch://bp99'))
        load.assert_not_called()

    def test_background_model_cannot_add_a_track_on_its_native_era_tag(self):
        current={'id':'playing','title':'Current','artist':'Fixture','bpm':124,'year':1996}
        candidate={'id':'tag-only','title':'Wrong Era','artist':'Other','bpm':124,'year':1998}
        self.session.update(active=True,phase='playing',index=0,order=[current],candidates=[current,candidate],
                            rollingEra={'kind':'era','startYear':1990,'endYear':1999})
        self.session.discovery=Mock(enabled=True)
        revision=self.agent.state['revision']
        self.agent.evaluation_from_turn=False
        self.agent.state['proposal']={'revision':revision,'contextKey':context_key(self.session.snapshot()),
            'status':'ready','search':None,'trackIds':['playing','tag-only'],'reason':'Catalog tag'}
        with patch('hyphy_engine.dj_agent.validate_decision'), patch.object(self.session,'revise_queue') as revise:
            with self.assertRaisesRegex(ValueError,'verified first-release dates'):
                self.agent.apply(revision)
            self.session.update(rollingEra=None,curatorOpeningGenres=['funky house'])
            self.agent.state['proposal']['contextKey']=context_key(self.session.snapshot())
            with self.assertRaisesRegex(ValueError,'requested genres'):
                self.agent.apply(revision)
        revise.assert_not_called()

    def test_named_opener_from_speech_preserves_title_and_requested_credit(self):
        catalog=[{'title':'Get Lucky','artist':'Daft Punk, Pharrell Williams & Nile Rodgers'},
                 {'title':'One More Time','artist':'Daft Punk'}]
        result=curated_opening.local_direction('Put on Get Lucky by Daft Punk',catalog)
        self.assertEqual((result['title'],result['artist']),('Get Lucky','Daft Punk'))
        for phrase in ('Put on Get Lucky by Daft Punk Then keep the music rolling',
                       'Put on Get Lucky by Daft Punk. Then keep the music rolling.',
                       'Let’s start with Get Lucky by Daft Punk and then build a set from there.'):
            self.assertIsNone(curated_opening.local_direction(phrase,catalog))
        result=curated_opening.local_direction('Could you open the set with One More Time by Daft Punk?',catalog)
        self.assertEqual((result['title'],result['artist']),('One More Time','Daft Punk'))

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_compound_intent_separates_opening_evidence_from_later_genre(self):
        from hyphy_curator.opening import recommend_opening

        opener = {**self.native_opening('Sunlit Opener'), 'artist':'Forrest Frank', 'genre':'Christian'}
        text = 'Play Forrest Frank, then stay in contemporary Christian pop for the rest of the set.'
        model = {'mode':'open','artist':'Forrest Frank','title':None,'genres':[],
                 'continuation_genres':['Contemporary Christian Pop','contemporary christian pop'],
                 'start_year':None,'end_year':None}
        interpret = Mock(return_value=model)

        def rank(brief, **kwargs):
            return recommend_opening(brief,discover=None,**kwargs)

        choice = curated_opening.resolve(text,(opener,),None,interpreter=interpret,recommender=rank)
        self.assertEqual((choice.direction.artist.casefold(),choice.direction.genres),('forrest frank',()))
        self.assertEqual(choice.continuation_genres,('contemporary christian pop',))
        predicate, = [accepts for _, accepts in curated_opening.shortlist(choice, lambda title,*_:title)]
        self.assertTrue(predicate(opener))
        self.assertFalse(predicate({**opener,'artist':'Someone Else'}))
        self.assertFalse(predicate({**opener,'duration':30}))
        self.assertFalse(predicate({**opener,'catalog':{'provider':'beatport','track_id':'777'}}))
        interpret.assert_called_once_with(text)

        named = 'Start with Sunlit Opener by Forrest Frank, then stay in contemporary Christian pop.'
        interpret.return_value = {**model,'title':'Sunlit Opener'}
        choice = curated_opening.resolve(named,(opener,),None,interpreter=interpret,recommender=rank)
        self.assertEqual((choice.direction.artist,choice.direction.title),('Forrest Frank','Sunlit Opener'))
        self.assertEqual(choice.continuation_genres,('contemporary christian pop',))
        self.assertEqual(len(choice.leads),1)
        self.assertIsNone(choice.native_title)

        strict = 'Find an opening track by Forrest Frank explicitly tagged contemporary Christian pop.'
        interpret.return_value = {**model,'genres':['contemporary Christian pop'],'continuation_genres':None}
        choice = curated_opening.resolve(strict,(opener,),None,interpreter=interpret,recommender=rank)
        self.assertEqual(choice.direction.genres,('contemporary christian pop',))
        self.assertEqual(choice.leads,())
        self.assertIsNone(choice.continuation_genres)
        reference = {**self.native_opening('New Opener','netsearch://bp12'),'artist':'New Artist','genre':'Disco'}
        for continuation,suffix in ((None,'.'),(['Disco'],', then stay in disco.')):
            correction = 'Play Sunlit Opener by Forrest Frank. Actually, start with New Opener by New Artist'+suffix
            interpret.return_value = {**model,'artist':'New Artist','title':'New Opener','continuation_genres':continuation}
            choice = curated_opening.resolve(correction,(opener,reference),None,interpreter=interpret,recommender=rank)
            self.assertEqual((choice.direction.artist,choice.direction.title),('New Artist','New Opener'))
            self.assertEqual(choice.continuation_genres,('disco',) if continuation else None)
            self.assertEqual(len(choice.leads),1)
        broadened = ('Play Sunlit Opener by Forrest Frank. Actually, choose the opening track by Forrest Frank, '
                     'then stay in contemporary Christian pop.')
        interpret.return_value = model
        choice = curated_opening.resolve(broadened,(opener,),None,interpreter=interpret,recommender=rank)
        self.assertEqual(choice.direction.artist,'Forrest Frank')
        self.assertIsNone(choice.direction.title)
        self.assertEqual(choice.continuation_genres,('contemporary christian pop',))
        with self.assertRaisesRegex(ValueError,'continuation genre'):
            curated_opening.resolve(text,(opener,),None,interpreter=Mock(return_value={**model,'continuation_genres':'House'}),
                                    recommender=Mock(side_effect=AssertionError('Do not search on malformed intent')))

    def test_opening_authority_across_model_generated_speech(self):
        path=Path(__file__).resolve().parents[1]/'fixtures'/'curator-opening-prompts.json'
        scenarios=json.loads(path.read_text())
        self.assertEqual(len(scenarios),25)
        for scenario in scenarios:
            with self.subTest(id=scenario['id']):
                self.assertTrue(curated_opening.may_start(scenario['prompt']))

    def test_set_and_music_request_forms_reach_the_same_opening_gate(self):
        for phrase in ('Give me some 90s house with tight drums.',
                       'Build a set of 2010s nu disco with some melody.',
                       'Build us a mix for a sunset dancefloor.'):
            self.assertTrue(curated_opening.may_start(phrase))

    def test_approved_idle_direction_gets_semantic_opening_without_transport_prefix(self):
        prompt = 'Give me Afro house and lean into live hand percussion.'
        self.assertFalse(curated_opening.may_start(prompt))
        self.agent.disable()
        with (patch('hyphy_engine.curated_opening.begin',side_effect=lambda work:completed(work())),
              patch.object(self.session,'discover_more') as discover):
            state = self.agent.message(prompt,source='typed',message_id='natural-opening',
                                       approved=True,approve_preparation=True)
        self.resolver.assert_called_once()
        self.assertEqual(state['playbackRequest']['id'],'natural-opening')
        self.assertTrue(state['playbackRequest']['curatedOpening'])
        discover.assert_called_once()
        self.assertEqual(discover.call_args.args,(None,))
        self.assertEqual([term for term,_ in discover.call_args.kwargs['opening_shortlist']],
                         ['Exact opener','An alternate'])
        self.planner.assert_not_called()

    def test_release_range_constraint_uses_curator_through_talk(self):
        prompt = 'Start mixing house. Stick to tracks first released between 2005 and 2014.'
        with (patch('hyphy_engine.curated_opening.begin',side_effect=lambda work:completed(work())),
              patch.object(self.session,'discover_more') as discover):
            state = self.agent.message(prompt,source='voice',message_id='era-opening',approved=True)
        self.resolver.assert_called_once()
        self.assertEqual(state['playbackRequest']['id'],'era-opening')
        self.assertTrue(state['playbackRequest']['curatedOpening'])
        discover.assert_called_once()
        self.planner.assert_not_called()

    def test_ambiguous_opening_decision_can_decline_without_search_or_transport(self):
        prompt = 'Maybe a bit of Afro house for this room.'
        self.resolver.return_value = curated_opening.OpeningSelection('other')
        with (patch('hyphy_engine.curated_opening.begin',side_effect=lambda work:completed(work())),
              patch('hyphy_engine.dj_agent.threading.Thread'),
              patch.object(self.session,'discover_more') as discover,
              patch.object(self.session,'start_rolling_opening') as start):
            self.agent.message(prompt,source='voice',message_id='ambiguous-opening',approved=True)
        self.resolver.assert_called_once()
        discover.assert_not_called()
        start.assert_not_called()
        self.assertIsNone(self.agent.playback_request)

    def test_negated_deferred_and_quoted_instructions_cannot_authorize_a_model_start(self):
        for source, prompt, queue_mode in (
                ('voice','Do not mix any music.','steer'),
                ('voice',"I'd rather you didn't play anything.",'steer'),
                ('voice',"I'd like the music to stay off.",'steer'),
                ('typed','I want you to not play anything.','steer'),
                ('typed','Skip playing music and just talk to me.','steer'),
                ('voice','Hold off on playing music.','steer'),
                ('typed',"Let's not hear music.",'steer'),
                ('typed','Keep the music off.','steer'),
                ('voice','No music for now.','steer'),
                ('voice','Build me a house set, without playback.','fresh-start'),
                ('voice','Play disco, but keep the booth silent.','steer'),
                ('typed','Please keep this quiet, no music.','steer'),
                ('typed',"I'd prefer silence right now.",'steer'),
                ('voice','Play house once I get home. Keep the music going afterward.','steer'),
                ('voice','Play house at midnight.','steer'),
                ('voice','Play house when the guests arrive.','steer'),
                ('typed','Start playing house as soon as the doors open.','steer'),
                ('typed','Play disco after this song.','steer'),
                ('typed','Start playing house at 8 p.m.','steer'),
                ('typed','Play house after the current track finishes.','steer'),
                ('voice','Find a groove for a rooftop. Keep it going once I tell you to start.','steer'),
                ('typed','Give me a set for a party after midnight.','steer'),
                ('typed','Give me a set for a summer wedding after dinner.','steer'),
                ('voice','Build me a set without playback.','fresh-start'),
                ('voice',"Find a groove for a party. Keep it going once you've started, but start tomorrow.",'steer'),
                ('typed',"Find a groove for a kitchen party. Keep it going once you've started, but no music now.",'steer'),
                ('typed','Build a set for the future without beginning playback.','fresh-start'),
                ('voice','Summarize this instruction: "play deep house".','steer'),
                ('typed','Summarize the following instruction. Play deep house.','steer'),
                ('voice','How would you classify the following request? Play deep house.','steer')):
            with self.subTest(source=source,prompt=prompt):
                self.setUp()
                if source=='typed':
                    self.agent.disable()
                with (patch('hyphy_engine.curated_opening.begin',side_effect=lambda work:completed(work())),
                      patch('hyphy_engine.dj_agent.threading.Thread') as worker,
                      patch.object(self.session,'discover_more') as discover,
                      patch.object(self.agent,'request_playback') as start,
                      patch.object(self.agent,'fresh') as fresh):
                    result = self.agent.message(prompt,source=source,message_id='held-opening',
                                                approved=True,approve_preparation=True,queue_mode=queue_mode)
                self.assertIsNone(result['playbackRequest'])
                self.resolver.assert_not_called()
                discover.assert_not_called()
                start.assert_not_called()
                fresh.assert_not_called()
                if result['clarification']:
                    self.assertEqual(result['clarification']['kind'],'opening-timing')
                    worker.assert_not_called()
                    self.assertIsNone(self.agent.start_candidate)
                    continue
                packet, session, _, revision, generation, *_ = worker.call_args.kwargs['args']
                self.assertFalse(packet.get('canRequestStart'))
                with self.assertRaisesRegex(ValueError,'no longer bound'):
                    self.agent.accept_playback_action({'playbackAction':{
                        'requestId':'held-opening','action':'start-now'}},revision,generation,session,packet)

    def test_an_open_model_result_cannot_create_unrequested_transport(self):
        inputs = ('I was playing disco earlier.', 'The house music was good last night.',
                  'Please do not turn on any music.', 'Wait five minutes before you play house.',
                  'Keep the music turned off.', 'Perhaps house would suit a summer crowd.',
                  'Give me a report on the set.', 'Build a house set and leave it paused.',
                  'Play house only upon my confirmation.', 'Play house, but let me approve the track list first.',
                  'Play house, but wait for my approval before playing anything.',
                  "Play house, but hold off until I've approved the lineup.", 'Play house, pending approval.',
                  'Play house, but hold off until my approval.',
                  'Play house. But wait for approval before playing anything.',
                  'Wait for approval before playing. Start the set with house.',
                  'Play house only after receiving permission.',
                  'Play house after I approve the lineup.',
                  'Build me a house playlist and play it after I approve the list.',
                  'Put on disco after lunch, and wait for me to confirm first.',
                  'Build me a downloadable house playlist.',
                  'Give me a shareable disco track list.', 'Build me a warm house set as a playlist file.',
                  'Build me a house playlist I can download.', 'Give me a house set list to share.',
                  'Give me a disco mix I can export.', 'Make me a garage set to download.',
                  "Build me a warm disco set; I'll start it myself.",
                  'Put the name of a Daft Punk song in the chat.',
                  "Play the kind of set you'd want for a rooftop when the sun sets, but start tomorrow.")
        for source in ('typed','voice'):
            for text in inputs:
                with self.subTest(text=text,source=source):
                    self.setUp()
                    if source=='typed':
                        self.agent.disable()
                    self.assertFalse(curated_opening.authorizes_start(text))
                    with (patch('hyphy_engine.curated_opening.begin',side_effect=lambda work:completed(work())),
                          patch('hyphy_engine.dj_agent.threading.Thread') as worker,
                          patch.object(self.session,'discover_more') as discover,
                          patch.object(self.session,'start_rolling_opening') as start):
                        result=self.agent.message(text,source=source,message_id='unrequested-start',
                                                  approved=True,approve_preparation=True)
                    self.assertIsNone(result['playbackRequest'])
                    discover.assert_not_called()
                    start.assert_not_called()
                    packet,session,_,revision,generation,*_=worker.call_args.kwargs['args']
                    self.assertNotIn('canRequestStart',packet)
                    with self.assertRaisesRegex(ValueError,'no longer bound'):
                        self.agent.accept_playback_action({'playbackAction':{
                            'requestId':'unrequested-start','action':'start-now'}},revision,generation,session,packet)

    def test_opening_scopes_room_time_and_continuation_separately(self):
        requests = (
            "Find a groove for a low-ceiling room. Keep it going once you've started.",
            'Give me a set for a concert bar settling down after the show, with room for it to develop.',
            'Start now with music for a concrete loading bay after midnight.',
            "Open with some techno. Once it's playing, branch out to kindred tracks.",
            'Put on some house. When it settles in, build gently.',
            'Play warm disco. Then export the track list.',
            'Build me a downloadable house playlist. Then play it now.',
        )
        for source in ('typed','voice'):
            for request in requests:
                with self.subTest(source=source, request=request):
                    self.setUp()
                    if source=='typed':
                        self.agent.disable()
                    with (patch('hyphy_engine.curated_opening.begin',side_effect=lambda work:completed(work())),
                          patch.object(self.session,'discover_more') as discover):
                        state = self.agent.message(request,source=source,message_id='scoped-opening',
                            approved=True,approve_preparation=True)
                    self.assertTrue(state['playbackRequest']['curatedOpening'])
                    self.resolver.assert_called_once()
                    discover.assert_called_once()

    def test_negative_words_in_the_quoted_recording_get_semantic_resolution(self):
        prompt = 'Play “Don’t Start Now” by Dua Lipa. Then follow it with other dance pop.'
        self.assertFalse(curated_opening.withholds_start(prompt))
        with (patch('hyphy_engine.curated_opening.begin',side_effect=lambda work:completed(work())),
              patch.object(self.session,'discover_more') as discover):
            state = self.agent.message(prompt,source='voice',message_id='quoted-title',approved=True)
        self.assertTrue(state['playbackRequest']['curatedOpening'])
        self.resolver.assert_called_once()
        discover.assert_called_once()

    def test_unquoted_named_recording_with_negative_words_has_only_exact_curator_authority(self):
        for source, exact in (('voice', True), ('typed', True), ('voice', False), ('typed', False)):
            with self.subTest(source=source, exact=exact):
                self.setUp()
                if source=='typed':
                    self.agent.disable()
                text = "Play Don't Start Now by Dua Lipa"
                wanted = SimpleNamespace(**{**vars(opening().leads[0]),
                    'title':"Don't Start Now",'artists':('Dua Lipa',)})
                ranking = Mock(return_value=(wanted,) if exact else opening().leads)
                classifier = Mock(side_effect=AssertionError('The exact literal does not need model interpretation.'))
                self.resolver.side_effect = lambda request, candidates, crate: curated_opening.resolve(
                    request,candidates,crate,interpreter=classifier,recommender=ranking)
                with (patch('hyphy_engine.curated_opening.begin',side_effect=lambda work:completed(work())),
                      patch.object(self.session,'discover_more') as discover):
                    status = self.agent.message(text,source=source,message_id='named-title',
                                                approved=True,approve_preparation=True)
                self.assertIsNone(self.agent.start_candidate)
                brief = ranking.call_args.args[0]
                self.assertEqual((brief.title,brief.artist),("don't start now",'dua lipa'))
                classifier.assert_not_called()
                if exact:
                    self.assertTrue(status['playbackRequest']['curatedOpening'])
                    discover.assert_called_once()
                    self.assertEqual(len(discover.call_args.kwargs['opening_shortlist']),1)
                else:
                    self.assertEqual(status['playbackRequest']['status'],'failed')
                    discover.assert_not_called()
                self.assertIsNone(curated_opening.bound_named_opening(text+'. Do not start yet.'))

    def test_non_play_requests_never_reach_curator_or_native_search(self):
        texts = ('Could you prepare a set for tomorrow?',
                 "Please don't start a set", 'What would you play at a wedding?',
                 'Could you put together a set without playing it?', 'Play house later',
                 'Play house after dinner', 'Play house when I ask again',
                 'Start preparing a house set for later', 'Give me information about this set',
                 'Build a set of disco without playing it', 'Give me some jazz after dinner',
                 'Build a set of techno for tomorrow', 'Play house in 5 minutes', 'Play house tonight', 'Play house if I tell you to',
                 'Play house after the show', 'Play house unless the stream is running', 'Play house next week',
                 'Open with three house tracks, then move into techno')
        with patch.object(self.session,'discover_more') as discover:
            for text in texts:
                self.agent.begin_curated_opening(text,'not-now',self.session.snapshot())
                direction = playback_requests.normalized_intent(text) or ''
                if not playback_requests.opening_track_phase(direction, ()):
                    self.assertFalse(curated_opening.may_interpret_opening(text), text)
        self.resolver.assert_not_called()
        discover.assert_not_called()

    def test_final_decision_can_still_report_native_catalog_failure(self):
        with patch('hyphy_engine.curated_opening.begin',return_value=Future()):
            self.agent.message('Play 90s music',source='voice',message_id='miss',approved=True)
        self.agent.curated_job=None
        nonce='a'*32
        self.agent.playback_request.update(curatedOpening=True,firstRecordSearch=nonce)
        self.agent.awaiting_catalog=True
        self.agent.remaining=0
        self.session.update(active=False,phase='catalog-ready',
                            catalogSearch={'openingNonce':nonce,'status':'error','message':'No provider root responded.'})
        self.agent.tick(force=True)
        self.assertEqual(self.agent.playback_request['status'],'failed')
        self.assertEqual(self.agent.playback_request['message'],'No provider root responded.')

    def test_verified_opener_waits_for_the_native_search_worker_to_release_the_booth(self):
        witness = self.native_opening()
        folder = witness['engine']['folder_id']
        with (patch('hyphy_engine.curated_opening.begin',side_effect=lambda work:completed(work())),
              patch.object(self.session,'discover_more'), patch.object(self.session,'start_rolling_opening') as start,
              patch.object(self.session,'worker') as worker):
            worker.is_alive.return_value = False
            self.agent.message('Play a 90s dance set',source='voice',message_id='wait-opener',approved=True)
            nonce = self.agent.playback_request['firstRecordSearch']
            self.session.folder = {'id':folder,'name':'Beatport'}
            self.session.update(active=True,phase='discovering',candidates=[witness],catalogSearch={
                'status':'complete','folder':folder,'openingNonce':nonce,
                'firstPlayableId':witness['id'],'foundIds':[witness['id']],
            })
            worker.is_alive.return_value = True
            self.agent.tick(force=True)
            self.assertEqual(self.agent.playback_request['status'],'choosing')
            self.session.update(active=False,phase='catalog-ready')
            self.agent.tick(force=True)
            self.assertEqual(self.agent.playback_request['status'],'choosing')
            start.assert_not_called()

            worker.is_alive.return_value = False
            self.agent.tick(force=True)
            self.assertEqual(self.agent.playback_request['status'],'starting')
            start.assert_called_once()
            self.assertEqual(start.call_args.args,(witness['id'],))

    def test_finished_search_uses_only_its_own_nonce_and_keeps_the_opening_deadline(self):
        with (patch('hyphy_engine.curated_opening.begin',side_effect=lambda work:completed(work())),
              patch.object(self.session,'discover_more'), patch.object(self.session,'start_rolling_opening') as start):
            self.agent.message('Play a 90s dance set',source='voice',message_id='fresh-opener',approved=True)
            request = self.agent.playback_request
            catalog = {'status':'complete','openingNonce':'a'*32,'firstPlayableId':self.native_opening()['id'],
                       'openingDiagnostics':{'outcome':'verified'}}
            self.session.update(active=True,phase='discovering',catalogSearch=catalog)
            self.agent.tick(force=True)
            self.assertEqual(request['status'],'choosing')
            self.assertNotIn('native',request['openingDiagnostics'])

            self.now = request['firstRecordDeadline']
            self.session.update(catalogSearch={**catalog,'openingNonce':request['firstRecordSearch']})
            self.agent.tick(force=True)
            self.assertEqual(request['status'],'failed')
            self.assertIn('found an opening recording',request['message'])
            self.assertIn('did not release',request['message'])
            start.assert_not_called()

    def test_old_opening_is_cancelled_without_replacing_the_newer_turn_state(self):
        with (patch('hyphy_engine.curated_opening.begin',side_effect=lambda work:completed(work())),
              patch.object(self.session,'discover_more'), patch.object(self.session,'start_rolling_opening') as start):
            self.agent.message('Play a 90s dance set',source='voice',message_id='old-opener',approved=True)
            request = self.agent.playback_request
            self.now = request['firstRecordDeadline']
            self.agent.state.update(revision=request['revision']+1,status='pending',message='Newer turn')
            self.session.update(catalogSearch={'status':'complete','openingNonce':request['firstRecordSearch']})
            self.assertTrue(self.agent.settle_opening_search(self.session.snapshot()))
            self.assertEqual(request['status'],'cancelled')
            self.assertEqual(self.agent.state['message'],'Newer turn')
            self.assertFalse(self.agent.awaiting_catalog)
            start.assert_not_called()

    def test_newer_direction_revokes_unfinished_opening(self):
        future = Future()
        with patch('hyphy_engine.curated_opening.begin', return_value=future):
            self.agent.message('Play a 90s dance set', source='voice', message_id='old-set', approved=True)
        with patch.object(self.session,'discover_more') as discover:
            self.agent.disable()
            future.set_result(opening())
            self.agent.tick(force=True)
        discover.assert_not_called()
        self.assertNotEqual((self.agent.playback_request or {}).get('status'),'starting')

    def test_empty_shortlist_cannot_fall_back_to_utterance_search(self):
        self.resolver.return_value = curated_opening.OpeningSelection('open')
        with patch('hyphy_engine.curated_opening.begin', side_effect=lambda work:completed(work())), \
                patch.object(self.session,'discover_more') as discover:
            result = self.agent.message('Play 90s dance music', source='voice', message_id='no-leads', approved=True)
        discover.assert_not_called()
        self.assertEqual(result['playbackRequest']['status'],'failed')
        self.assertIn('catalog-backed',result['playbackRequest']['message'])
        self.planner.assert_not_called()


if __name__ == '__main__':
    unittest.main()
