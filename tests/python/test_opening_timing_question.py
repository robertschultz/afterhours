"""An ambiguous scene clock can prompt a question without playback authority."""
from itertools import product
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from hyphy_engine import curated_opening
import test_curated_opening as fixtures


AMBIGUOUS = 'Give me a set for a concrete loading bay after midnight, with room for it to develop.'


class OpeningTimingQuestionTests(unittest.TestCase):
    def booth(self, origin):
        booth = fixtures.CuratedOpeningTests()
        booth.setUp()
        self.addCleanup(booth.doCleanups)
        if origin=='typed':
            booth.agent.disable()
        selection = fixtures.opening()
        booth.resolver.return_value = curated_opening.OpeningSelection('open',
            SimpleNamespace(start_year=None,end_year=None,genres=('house',)),selection.leads)
        return booth

    @staticmethod
    def turn(booth, origin, text, message='scene', *, approved=True):
        return booth.agent.message(text,source=origin,message_id=message,
            approved=approved,approve_preparation=True)

    def test_question_has_no_start_authority_until_the_same_operator_confirms_now(self):
        for origin, answer in product(('typed','voice'),('Yes, now.','Play it now.')):
            with self.subTest(origin=origin,answer=answer):
                booth = self.booth(origin)
                with (patch('hyphy_engine.curated_opening.begin',side_effect=lambda work:fixtures.completed(work())),
                      patch.object(booth.session,'discover_more') as discover,
                      patch.object(booth.session,'start_rolling_opening') as start):
                    question = self.turn(booth,origin,AMBIGUOUS)
                    self.assertIsNone(question['playbackRequest'])
                    self.assertEqual(question['clarification']['kind'],'opening-timing')
                    self.assertEqual(question['clarification']['requestId'],'scene')
                    self.assertIsNone(booth.agent.start_candidate)
                    self.assertIsNone(booth.agent.curated_job)
                    booth.resolver.assert_not_called()
                    discover.assert_not_called()
                    start.assert_not_called()
                    repeat = self.turn(booth,origin,AMBIGUOUS)
                    self.assertEqual(repeat['clarification'],question['clarification'])

                    confirmed = self.turn(booth,origin,answer,message='answer')
                    self.assertIsNone(confirmed['clarification'])
                    self.assertEqual(confirmed['playbackRequest']['id'],'answer')
                    self.assertTrue(confirmed['playbackRequest']['curatedOpening'])
                    operator = next(row for row in confirmed['messages'] if row['id']=='answer')
                    self.assertEqual(operator['text'],answer)
                    brief = booth.resolver.call_args.args[0]
                    self.assertIn('start now',brief.casefold())
                    self.assertIn('concrete loading bay after midnight',brief.casefold())
                    discover.assert_called_once()
                    start.assert_not_called()

                    witness = {**booth.native_opening(),'genre':'House'}
                    folder = witness['engine']['folder_id']
                    booth.session.folder = {'id':folder,'name':'Beatport'}
                    booth.session.update(phase='catalog-ready',candidates=[witness],catalogSearch={
                        'status':'complete','folder':folder,
                        'openingNonce':confirmed['playbackRequest']['firstRecordSearch'],
                        'firstPlayableId':witness['id'],'foundIds':[witness['id']]})
                    booth.agent.tick(force=True)
                    start.assert_called_once()
                    self.assertEqual(start.call_args.args,(witness['id'],))

    def test_later_expiry_other_origin_and_operator_takeover_cannot_reuse_the_brief(self):
        for case in ('later','expired','other source','control changed','operator deck','unapproved'):
            with self.subTest(case=case):
                booth = self.booth('voice')
                question = self.turn(booth,'voice',AMBIGUOUS)
                self.assertEqual(question['clarification']['requestId'],'scene')
                if case=='expired':
                    booth.now += 91
                elif case=='control changed':
                    booth.session.state['copilot']['selectionEpoch'] += 1
                elif case=='operator deck':
                    booth.session.update(telemetry={'decks':[{'deck':1,'playing':True}]})
                origin = 'typed' if case=='other source' else 'voice'
                answer = 'After midnight.' if case=='later' else 'Yes, now.'
                with (patch('hyphy_engine.curated_opening.begin',side_effect=AssertionError('No curation from this answer')),
                      patch.object(booth.session,'discover_more') as discover,
                      patch.object(booth.session,'start_rolling_opening') as start):
                    response = self.turn(booth,origin,answer,message='answer',approved=case!='unapproved')
                    self.assertIsNone(response['clarification'])
                    self.assertIsNone(response['playbackRequest'])
                    if case!='later':
                        self.assertIn('no longer active',response['messages'][-1]['text'])
                    booth.resolver.assert_not_called()
                    discover.assert_not_called()
                    start.assert_not_called()

    def test_voice_question_requires_a_current_operator_talk_allowance(self):
        booth = self.booth('voice')
        booth.agent.disable()
        booth.agent.enable(True, seconds=60, requests=5, talk=False)
        with (patch('hyphy_engine.dj_agent.threading.Thread') as worker,
              patch.object(booth.session,'discover_more') as discover,
              patch.object(booth.session,'start_rolling_opening') as start):
            reply = self.turn(booth,'voice',AMBIGUOUS)
            self.assertIsNone(reply['clarification'])
            self.assertIsNone(reply['playbackRequest'])
            self.assertIsNone(booth.agent.opening_timing_question)
            self.assertFalse(any('planning a set for later' in message['text'] for message in reply['messages']))
            self.assertFalse(worker.call_args.kwargs['args'][0].get('canRequestStart'))
            discover.assert_not_called()
            start.assert_not_called()

    def test_talk_question_expires_with_its_shorter_assigned_turn(self):
        booth = self.booth('voice')
        reply = self.turn(booth,'voice',AMBIGUOUS)
        self.assertEqual(reply['clarification']['expiresAt'],booth.agent.deadline)
        booth.now = reply['clarification']['expiresAt']
        self.assertIsNone(booth.agent.snapshot()['clarification'])
        with (patch('hyphy_engine.curated_opening.begin',side_effect=AssertionError('Expired Talk turn')),
              patch.object(booth.session,'discover_more') as discover):
            refused = self.turn(booth,'voice','Yes, right now.',message='expired-yes')
            self.assertIsNone(refused['playbackRequest'])
            discover.assert_not_called()

    def test_stop_keeps_its_ordinary_transport_path_and_retires_the_question(self):
        for origin in ('typed','voice'):
            with self.subTest(origin=origin):
                booth = self.booth(origin)
                self.turn(booth,origin,AMBIGUOUS)
                operation = 'stop_voice' if origin=='voice' else 'stop'
                with (patch.object(booth.session,operation) as stop,
                      patch.object(booth.session,'discover_more') as discover):
                    state = self.turn(booth,origin,'Stop.',message='stop')
                stop.assert_called_once()
                self.assertIsNone(state['clarification'])
                self.assertIsNone(booth.agent.opening_timing_question)
                discover.assert_not_called()

    def test_explicit_holds_are_not_timing_questions(self):
        for prompt in (
            AMBIGUOUS.rstrip('.')+'; wait for my approval.',
            'Build me a downloadable house playlist for a concrete loading bay after midnight.',
            'Give me a set for a concrete loading bay after midnight without playback.',
            'Start now with music for a concrete loading bay after midnight.',
        ):
            with self.subTest(prompt=prompt):
                self.assertIsNone(curated_opening.ambiguous_scene_opening(prompt))


if __name__ == '__main__':
    unittest.main()
