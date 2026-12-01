"""Check prerecorded proof and request isolation for the Talk opener observer."""
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import unittest


SCRIPT = Path(__file__).resolve().parents[2] / 'scripts/benchmark-openers.py'
spec = spec_from_file_location('benchmark_openers', SCRIPT)
benchmark = module_from_spec(spec)
spec.loader.exec_module(benchmark)


class OpeningBenchmarkTests(unittest.TestCase):
    def setUp(self):
        self.cases = {row['id']: row for row in json.loads(benchmark.CASES.read_text())}
        self.case = self.cases['era-nineties-dance']
        self.trace = benchmark.OpeningTrace(self.case, 100)
        self.opener = {'id':'opening', 'title':'Around the World', 'artist':'Daft Punk', 'genre':'Dance', 'year':1997}
        self.incoming = {'id':'incoming', 'title':'Music Sounds Better With You'}
        self.actor = {
            'playbackRequest': {'id':'voice-request', 'sessionId':'fresh', 'startupId':'run', 'curatedOpening':True, 'status':'playing'},
            'messages': [{'id':'voice-request', 'role':'user', 'source':'voice', 'text':self.case['prompt'], 'at':101}],
        }
        self.session = {
            'id':'fresh', 'startedAt':106, 'active':True, 'phase':'playing', 'order':[self.opener],
            'startup': {'id':'run', 'openingId':'opening', 'playingAt':106, 'requestedIds':['opening']},
            'telemetry': {'sampledAt':106.8, 'decks':[{'id':'opening', 'playing':True}]},
        }

    def refill(self, *, same_run=True):
        self.session['lastQueueApplication'] = {
            'startupId':'run' if same_run else 'other',
            'appliedAt':120, 'trackIds':['opening','incoming'],
        }

    def handoff(self, *, verified=True):
        self.session['transitions'] = [{'from':'opening', 'to':'incoming', 'at':135, 'verified':verified}]

    def test_corpus_spans_each_request_category(self):
        self.assertEqual(len(self.cases), 25)
        counts = {group:sum(case['category'] == group for case in self.cases.values())
                  for group in ('artist','title','genre','era','mood')}
        self.assertEqual(set(counts.values()), {5})
        self.assertEqual(len({benchmark.normalized(row['prompt']) for row in self.cases.values()}), 25)

    def test_requires_live_proof_of_the_same_start_and_its_first_handoff(self):
        self.trace.sample(self.actor,self.session,107)
        self.refill()
        self.handoff()
        self.trace.sample(self.actor,self.session,136)
        self.assertTrue(self.trace.complete())
        result = self.trace.report(self.session,opener_target=10)
        self.assertEqual(result['status'],'passed',result)
        self.assertEqual(result['requestToConfirmedOpeningSeconds'],5)
        self.assertEqual(result['openingToVerifiedRefillSeconds'],14)
        self.assertEqual(result['openingToVerifiedFirstHandoffSeconds'],29)

    def test_unrelated_transcript_and_first_unverified_attempt_do_not_pass(self):
        self.actor['messages'][0]['at'] = 99
        self.trace.sample(self.actor,self.session,107)
        self.assertIn('no-matching-talk-request',self.trace.report(self.session,opener_target=10)['failures'])
        self.actor['messages'][0]['at'] = 101
        self.trace.sample(self.actor,self.session,107)
        self.refill(same_run=False)
        self.handoff(verified=False)
        self.trace.sample(self.actor,self.session,136)
        self.assertFalse(self.trace.complete())
        self.assertEqual(self.trace.report(self.session,opener_target=4)['failures'],
                         ['opening-too-slow','no-verified-refill-while-playing','first-handoff-not-confirmed'])

    def test_a_deferred_announcement_without_deck_play_does_not_count(self):
        self.session['telemetry']['decks'][0]['playing'] = False
        self.actor['playbackRequest'].update(status='failed',message='Catalog did not supply an exact edition.')
        self.trace.sample(self.actor,self.session,107)
        result = self.trace.report(self.session,opener_target=10)
        self.assertEqual(result['failures'],['request-failed','opening-not-confirmed'])
        self.assertIsNone(result['requestToConfirmedOpeningSeconds'])

    def test_era_fit_requires_a_year_that_is_not_estimated(self):
        self.opener['provenance'] = {'year':{'estimated':True}}
        self.trace.sample(self.actor,self.session,107)
        self.assertIn('opener-metadata-incomplete',self.trace.report(self.session,opener_target=10)['failures'])

    def test_stale_deck_readback_cannot_confirm_an_opening(self):
        self.trace.sample(self.actor,self.session,112)
        self.assertIn('opening-not-confirmed',self.trace.report(self.session,opener_target=10)['failures'])

    def test_legacy_transport_cannot_pass_as_a_curator_opening(self):
        del self.actor['playbackRequest']['curatedOpening']
        self.trace.sample(self.actor,self.session,107)
        self.refill()
        self.handoff()
        self.trace.sample(self.actor,self.session,136)
        result = self.trace.report(self.session,opener_target=10)
        self.assertEqual(result['failures'],['curator-opening-not-confirmed'])
        self.assertEqual(result['requestToConfirmedOpeningSeconds'],5)

    def test_a_new_request_can_replace_a_previous_idle_session_during_classification(self):
        self.actor['playbackRequest'] = {'id':'voice-request','sessionId':'old','status':'choosing'}
        self.trace.sample(self.actor,{'id':'old','phase':'error'},102)
        self.assertFalse(self.trace.complete())
        self.actor['playbackRequest'].update(sessionId='fresh',startupId='run',curatedOpening=True,status='playing')
        self.trace.sample(self.actor,self.session,107)
        self.assertEqual(self.trace.start,106)

    def test_accept_next_talk_records_a_transcription_difference(self):
        self.trace.accept_next_talk = True
        self.actor['messages'][0]['text'] = 'Can you go play a nineties dance music set?'
        self.trace.sample(self.actor,self.session,107)
        result = self.trace.report(self.session,opener_target=10)
        self.assertEqual(result['requestToConfirmedOpeningSeconds'],5)
        self.assertFalse(result['transcriptMatchesPrompt'])
