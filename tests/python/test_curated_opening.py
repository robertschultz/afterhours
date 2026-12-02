import json
import unittest
from pathlib import Path
from datetime import date
from types import SimpleNamespace
from concurrent.futures import Future
from threading import Lock
from unittest.mock import Mock, patch

from hyphy_engine import curated_opening
from hyphy_engine.dj_agent import DJAgent, context_key
from hyphy_engine.playback import Reading
from hyphy_engine.virtualdj_playback import VirtualDJConnection
from hyphy_engine.vdj_discovery import CatalogSearch
from hyphy_engine.vdj_session import DJSession
from test_service_root_discovery import BrowserPeer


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
        self.agent.enable(True, seconds=60, requests=5)

    def test_native_adapter_reads_automix_for_the_guarded_opener(self):
        peer=Mock()
        peer.query.return_value=False
        self.assertIs(VirtualDJConnection(peer).read(Reading('automix')),False)
        peer.query.assert_called_once_with('automix','bool')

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
        with (patch('hyphy_engine.dj_agent.validate_decision'),
              patch.object(self.session,'revise_queue') as revise,
              self.assertRaisesRegex(ValueError,'verified first-release dates')):
            self.agent.apply(revision)
        revise.assert_not_called()

    def test_named_opener_from_speech_preserves_title_and_requested_credit(self):
        catalog=[{'title':'Get Lucky','artist':'Daft Punk, Pharrell Williams & Nile Rodgers'},
                 {'title':'One More Time','artist':'Daft Punk'}]
        for phrase in ('Put on Get Lucky by Daft Punk Then keep the music rolling',
                       'Put on Get Lucky by Daft Punk. Then keep the music rolling.',
                       'Let’s start with Get Lucky by Daft Punk and then build a set from there.'):
            result=curated_opening.local_direction(phrase,catalog)
            self.assertEqual((result['title'],result['artist']),('Get Lucky','Daft Punk'))
        result=curated_opening.local_direction('Could you open the set with One More Time by Daft Punk?',catalog)
        self.assertEqual((result['title'],result['artist']),('One More Time','Daft Punk'))

    def test_opening_authority_across_model_generated_speech(self):
        path=Path(__file__).resolve().parents[1]/'fixtures'/'curator-opening-prompts.json'
        scenarios=json.loads(path.read_text())
        self.assertEqual(len(scenarios),25)
        for scenario in scenarios:
            with self.subTest(id=scenario['id']):
                self.assertTrue(curated_opening.may_start(scenario['prompt']))

    def test_non_play_requests_never_reach_curator_or_native_search(self):
        texts = ('Could you prepare a set for tomorrow?',
                 "Please don't start a set", 'What would you play at a wedding?',
                 'Could you put together a set without playing it?', 'Play house later',
                 'Play house after dinner', 'Play house when I ask again',
                 'Start preparing a house set for later', 'Give me information about this set',
                 'Play house in 5 minutes', 'Play house tonight', 'Play house if I tell you to',
                 'Play house after the show', 'Play house unless the stream is running', 'Play house next week',
                 'Open with three house tracks, then move into techno')
        with patch.object(self.session,'discover_more') as discover:
            for text in texts:
                self.agent.begin_curated_opening(text,'not-now',self.session.snapshot())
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
