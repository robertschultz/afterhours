"""Exercise prompts through Engine and Curator using no paid or native I/O.

The model classification and provider responses are test fixtures. The real
Curator ranks the recordings and the real Engine checks the browser rows and
admits one exact opener. Dispatch of playback is checked separately.
"""
from concurrent.futures import Future
from contextlib import nullcontext
import copy
from datetime import date
from importlib.util import find_spec
import json
from pathlib import Path
from threading import Lock
import time
import unittest
from unittest.mock import Mock, patch

from hyphy_engine import curated_opening
from hyphy_engine.dj_agent import DJAgent
from hyphy_engine.rolling_queue import RollingQueue
from hyphy_engine.vdj_catalog import identity
from hyphy_engine.vdj_discovery import CatalogSearch
from hyphy_engine.vdj_session import DJSession
from hyphy_engine.virtualdj_playback import VirtualDJConnection
from test_cue_planner import fixture
from test_service_root_discovery import ExactSearchPeer


CASES = Path(__file__).resolve().parents[1] / 'fixtures/curator-opening-prompts.json'
HAS_CURATOR_OPENING = find_spec('hyphy_curator') and find_spec('hyphy_curator.opening')
MOOD_GENRES = {
    'mood-warmup':'House', 'mood-late-vinyl':'Deep House', 'mood-feel-good':'Disco',
    'mood-slow-morning':'Jazz', 'mood-surprise':'House',
}


def synchronous(work):
    future = Future()
    try:
        future.set_result(work())
    except Exception as exc:
        future.set_exception(exc)
    return future


class GenreSearchPeer(ExactSearchPeer):
    def query(self, script, kind=None):
        if script == 'get_browsed_genre' and self.rows:
            return self.rows[self.index][5]
        return super().query(script, kind)


@unittest.skipUnless(HAS_CURATOR_OPENING, 'Optional Hyphy Curator opener package is not installed.')
class CuratorOpeningCorpusTests(unittest.TestCase):
    def test_dated_refill_recalls_only_exact_native_handles(self):
        queue=RollingQueue(Mock(enabled=True))
        original='virtualdj:'+identity('netsearch://bp77')
        stale='virtualdj:'+identity('netsearch://bp78')
        rows=[{'id':original},{'id':stale}]
        session=Mock()
        session.loader.supports_exact_automatic_preparation=True
        session.loader.automatic_preparation_handle.side_effect=['exact-handle',None]
        session.hydrate_records.return_value=rows
        session.availability.blocked.return_value=False
        leads=[{'public_reference':('beatport','77')},{'public_reference':('beatport','78')},
               {'public_reference':('native-crate','some-cache-row')},
               {'public_reference':('musicbrainz','arbitrary-mbid')}]
        self.assertEqual(queue.recall_exact_era_leads(session,leads,{'playing'}),[rows[0]])
        session.hydrate_records.assert_called_once_with([original,stale],keep={'playing'})

    def test_dated_refill_searches_ranked_recordings_and_rejects_newer_editions(self):
        session=DJSession(Lock(),client_factory=Mock(side_effect=AssertionError('No native host')))
        self.addCleanup(session.crate.close)
        opener={'id':'opener','title':'Opener','artist':'First Artist','bpm':130}
        session.update(order=[opener],active=True,phase='playing',
                       rollingEra={'kind':'era','startYear':1990,'endYear':1999,'genre':None,'genres':['dance']})
        curator=Mock()
        curator.enabled=True
        curator.hints.return_value=({'title':'Fallback title','artist':'Second Artist','version':None},)
        queue=RollingQueue(curator)
        state=session.snapshot()
        self.assertTrue(queue.search(session,state,[opener],'house',False,low_reserve=True))
        self.assertEqual(session.catalog_job.terms,['Fallback title'])
        self.assertTrue(session.catalog_job.matches_rolling_seed(
            {'title':'Fallback title','artist':'Second Artist'}))
        row={'title':'Fallback title','artist':'Second Artist','genre':'Dance','year':1997}
        self.assertTrue(session.catalog_job.rolling_accepts(row))
        self.assertFalse(session.catalog_job.rolling_accepts({**row,'year':2024}))
        self.assertFalse(session.catalog_job.rolling_accepts({**row,'genre':'Gospel'}))
        self.assertFalse(session.catalog_job.rolling_accepts({**row,'artist':'First Artist'}))
        self.assertIs(curator.hints.call_args.kwargs['crate'],session.crate)

    def test_all_twenty_five_spoken_prompts_rank_and_admit_one_provider_recording(self):
        cases = json.loads(CASES.read_text())
        self.assertEqual(len(cases), 25)
        for index, case in enumerate(cases):
            with self.subTest(scenario=case['id']):
                self.check_opener(case, index)

    def test_a_curated_prompt_reaches_the_playing_worker_and_stages_a_refill(self):
        cases = json.loads(CASES.read_text())
        index = next(i for i, row in enumerate(cases) if row['id']=='artist-forrest-frank')
        self.check_opener(cases[index],index,run_worker=True)

    def check_opener(self, case, index, *, run_worker=False):
        from hyphy_curator.catalog import Recording
        from hyphy_curator.opening import recommend_opening

        ordinal = str(index + 100)
        locator = 'netsearch://bp' + ordinal
        opener_id = 'virtualdj:' + identity(locator)
        wanted = case['opener']
        artist = wanted.get('artist', 'Booth Fixture Artist')
        title = wanted.get('title', 'Booth Fixture Recording')
        genres = wanted.get('genres', ())
        style = genres[0] if genres else MOOD_GENRES.get(case['id'], 'House')
        start = wanted.get('startYear')
        year = start + 7 if start else 2009
        shape = {
            'mode':'open', 'artist':wanted.get('artist'), 'title':wanted.get('title'),
            'genres':[style] if genres or case['category']=='mood' else [],
            'start_year':start, 'end_year':start + 9 if start else None,
        }
        classifier = Mock(return_value=shape)
        catalog_row = Recording('beatport', ordinal, title, (artist,), '', (style,), 122,
                                released_on=date(year,1,1), duration_seconds=300)
        preview = Recording('beatport', '3999', title, (artist,), '', (style,), 122,
                            released_on=date(year,1,1), duration_seconds=30)
        discovery = Mock(return_value=(preview,catalog_row))

        def rank(brief, **kwargs):
            return recommend_opening(brief, discover=discovery, **kwargs)

        def resolve(text, candidates, crate):
            self.assertEqual(text,case['prompt'])
            return curated_opening.resolve(text,candidates,crate,interpreter=classifier,recommender=rank)

        native_connection = Mock(side_effect=AssertionError('No live VirtualDJ connection'))
        legacy_planner = Mock(side_effect=AssertionError('No generic planning before the opener'))
        session = DJSession(Lock(),client_factory=native_connection)
        try:
            now = 10.0
            agent = DJAgent(session,clock=lambda:now,opening_resolver=resolve,evaluator=legacy_planner)
            agent.enable(True,seconds=60,requests=5)
            jobs = []

            def record_job(*args, **kwargs):
                job = CatalogSearch(*args,clock=lambda:now,**kwargs)
                jobs.append(job)
                return job

            with (patch('hyphy_engine.curated_opening.begin',side_effect=synchronous),
                  patch('hyphy_engine.vdj_session.CatalogSearch',side_effect=record_job),
                  patch.object(session,'_launch',side_effect=lambda _,phase:session.update(active=True,phase=phase))):
                response = agent.message(case['prompt'],source='voice',message_id='corpus-' + ordinal,approved=True)
            receipt = response['playbackRequest'] or {}
            self.assertTrue(receipt.get('curatedOpening'),receipt)
            self.assertEqual(response['allowance']['remaining'],5-classifier.call_count)
            self.assertEqual(len(jobs),1)
            discovery.assert_called_once()
            if classifier.called:
                classifier.assert_called_once_with(case['prompt'])

            job = jobs[0]
            root = 'beatport:'
            query = session.catalog.keywords(title,artist)
            self.assertEqual(job.terms,[query])
            self.assertNotEqual(query.casefold(),case['prompt'].casefold())
            peer = GenreSearchPeer(root + '/Top 100', {(root, query):(
                ('netsearch://bp3999',title,30_000,artist,year,style),
                ('netsearch://bp4999',title,300_000,'Unrelated credit',year,style),
                (locator,title,300_000,artist,year,style),
            )})
            for _ in range(80):
                job.step(peer)
                if job.done:
                    break
                now += .25
            self.assertTrue(job.done)
            self.assertEqual(job.examined,3)
            self.assertEqual(job.first_playable,opener_id,session.snapshot()['catalogSearch'])
            self.assertEqual(peer.commands[0],(root + '/Top 100','browser_gotofolder "' + root + '"'))
            self.assertEqual(peer.commands[1],(root,'search "' + query + '"'))

            session.update(active=False,phase='catalog-ready')
            if run_worker:
                self.check_playing_worker(session,agent,locator,opener_id,root)
                native_connection.assert_not_called()
                legacy_planner.assert_not_called()
                return

            with patch.object(session,'start',return_value=None) as dispatch:
                agent.tick(force=True)
            self.assertEqual(agent.playback_request['status'],'starting')
            self.assertEqual(agent.playback_request['orderIds'],[opener_id])
            self.assertEqual([row['id'] for row in session.snapshot()['order']],[opener_id])
            self.assertEqual(dispatch.call_args.kwargs,{
                'immediate':True, 'initialize_mixer':True, 'rolling_queue':True,
                'startup_id':agent.playback_request['startupId'], '_single_rolling_opener':True,
            })
            native_connection.assert_not_called()
            legacy_planner.assert_not_called()
        finally:
            session.crate.close()

    def check_playing_worker(self, session, agent, locator, opener_id, root):
        trace = []
        roster = (1,2)
        folder_id = identity(root)
        first = session.snapshot()['candidates'][0]
        _, measured_report, _ = fixture(3)
        measured = copy.deepcopy(measured_report['tracks'][0])
        measured.update(first)
        peer_locator = 'netsearch://bp8190'
        successor = {
            **first, 'id':'virtualdj:' + identity(peer_locator),
            'title':'Simulated successor', 'artist':'Distinct Fixture Artist',
            'catalog':{'provider':'beatport','track_id':'8190'},
            'engine':{'selection_id':identity(peer_locator),'folder_id':folder_id},
        }

        class Deck:
            playing = False
            beat = 0
            marker = None
            scratch = None

            def status(self):
                return {'automix':False, 'decks':[{'playing':self.playing},{'playing':False}]}

            def query(self, command, kind=None):
                return {
                    'deck 1 get_filepath':locator, 'get_browsed_folder_path':root, 'get_browsed_folder':root,
                    'deck 1 level':.7, "get_var '$hyphy_og'":self.marker, "get_var '$hyphy_or'":self.scratch,
                }[command]

            def send_text(self, command, value):
                self.scratch = value

            def send(self, command):
                if command.startswith("set_var '$hyphy_og' "):
                    self.marker = int(command.split()[-1])
                elif command == "set_var '$hyphy_or' 0":
                    self.scratch = '0'
                elif command.startswith('( param_equal `get_decks` 2'):
                    assert self.scratch==locator
                    self.marker += 1
                    if 'deck 1 goto_first_beat' not in command:
                        self.playing = True
                        trace.append('play')

            def guarded_service_opening(self, **options):
                return VirtualDJConnection(self).guarded_service_opening(**options)

        deck = Deck()

        def read(_, field, physical=None, argument=None):
            if field=='deck_number':
                return physical
            if field=='playing':
                return deck.playing and physical==1
            return {'deck_count':2,'automix':False,'crossfader':0,'loaded':True,
                    'selection_id':identity(locator),'load_error':False,'duration_ms':300_000}[field]

        def telemetry(_, **options):
            if deck.playing:
                deck.beat += .2
            report = {
                'sampledAt':time.time(), 'crossfader':0,
                'decks':[{'deck':1,'id':opener_id,'playing':deck.playing,'loaded':True,
                          'bpm':first['bpm'],'beatPosition':deck.beat,'position':deck.beat*60/first['bpm']},
                         {'deck':2,'id':None,'playing':False,'loaded':False,
                          'bpm':first['bpm'],'beatPosition':0,'position':0}],
            }
            session.update(telemetry=report)
            return report

        def measured_opening(owner, _revision, tracks, _cache):
            self.assertIs(owner,session)
            self.assertEqual([row['id'] for row in tracks],[opener_id])
            self.assertEqual(trace,['play'])
            self.assertTrue(owner.snapshot()['telemetry']['decks'][0]['playing'])
            trace.append('analyze')
            return Mock(done=True,error=None,cache={},result=[measured],
                        snapshot=Mock(return_value={'message':'Simulated cue measured','status':'ready'}))

        staged = []
        rolling_tick = RollingQueue.tick

        def refill(roller, owner, slack, **options):
            self.assertEqual(trace,['play','analyze'])
            self.assertTrue(owner.snapshot()['telemetry']['decks'][0]['playing'])
            owner.update(candidates=[first,successor])
            rolling_tick(roller,owner,slack,**options)
            staged.append(owner.snapshot()['queuedUpdate'])
            owner.cancel.set()

        beat_before = session.state.get('startup')
        self.assertIsNone(beat_before)
        with (patch.object(session,'connect',side_effect=lambda **_:nullcontext(deck)),
              patch.object(session,'choose_rotation',return_value=roster),
              patch.object(session,'read',side_effect=read),
              patch.object(session,'telemetry',side_effect=telemetry),
              patch('hyphy_engine.opening_playback.BackgroundAnalysis',side_effect=measured_opening),
              patch('hyphy_engine.opening_playback.TransitionMixer',return_value=Mock(baselines={1:{'level':.7}})),
              patch('hyphy_engine.cue_planner.verify_receipts'),
              patch.object(RollingQueue,'tick',refill)):
            agent.tick(force=True)
            self.assertIsNotNone(session.worker,agent.playback_request)
            session.worker.join(2)
            self.assertFalse(session.worker.is_alive(),session.snapshot()['message'])

        state = session.snapshot()
        self.assertEqual(trace,['play','analyze'],state['message'])
        self.assertEqual(state['startup']['id'],agent.playback_request['startupId'])
        self.assertEqual(state['startup']['openingId'],opener_id)
        self.assertEqual(state['startup']['status'],'ready',state['message'])
        self.assertTrue(state['telemetry']['decks'][0]['playing'])
        self.assertEqual(len(staged),1)
        self.assertIsNotNone(staged[0],state['message'])
        self.assertEqual([row['id'] for row in staged[0]['tracks']],[opener_id,successor['id']])
        self.assertEqual(state['transitions'],[])  # The harness ends before native transition dispatch.
