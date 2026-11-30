import io
import json
import threading
import unittest
from unittest.mock import Mock, patch

from hyphy_engine import copilot_commands
from hyphy_engine.dj_agent import DJAgent, planning_request
from test_dj_agent import Session, decision, settled


CORRECTION = 'I said thirty then sixty before. Make it a minute first, then thirty.'


class CadenceSession(Session):
    def __init__(self):
        super().__init__()
        self.update(active=True, phase='playing', index=0, startedAt=1, entryCadence=[30,60],
                    executionPlan={'id':'measured','applied':True,
                                   'selections':[{'id':'cue-'+row['id']} for row in self.state['order']]},
                    copilot={'mode':'leading','held':False})
        self.prior_cadences={}

    def request_cadence(self, intervals, request_id, expected):
        if expected != copilot_commands.cadence_context(self.state):
            raise ValueError('The exact playing pair changed.')
        self.calls.append(('cadence', intervals, request_id, expected))
        preceding=self.state.get('cadenceControl')
        if preceding:
            self.prior_cadences[preceding['id']]={**preceding,'status':'superseded',
                                                 'message':'A newer timing request replaced this one.'}
        receipt={'id':request_id,'action':'cadence','status':'pending',
                 'message':'Waiting for the first handoff after this pair.','effectiveIndex':1}
        self.update(cadenceControl=receipt)
        return receipt

    def cancel_cadence(self, request_id):
        if self.state.get('cadenceControl',{}).get('id')==request_id:
            self.state['cadenceControl'].update(status='cancelled',message='The pending cadence change was cancelled.')

    def cadence_receipt(self, request_id):
        latest=self.state.get('cadenceControl',{})
        return latest if latest.get('id')==request_id else self.prior_cadences.get(request_id)


def cadence_decision(packet, *, request_id=None):
    request_id=request_id or packet['cadencePolicy']['requestId']
    return {**decision(),'cadenceChange':{'requestId':request_id,'intervalsSeconds':[60,30]}}, {}


class ActiveCadenceAgentTests(unittest.TestCase):
    def test_cadence_scope_accepts_missing_tempo_route_and_skips_untimed_plans(self):
        session=CadenceSession()
        session.state['executionPlan']['tempoSchedule']=None
        self.assertEqual(copilot_commands.cadence_context(session.state)['tempoRoute'],[])
        session.state['executionPlan']['tempoSchedule']={'legacy':'unknown'}
        self.assertIsNone(copilot_commands.cadence_context(session.state))
        session.state['entryCadence']=None
        session.state['executionPlan']['selections']=['legacy']
        self.assertIsNone(copilot_commands.cadence_context(session.state))

    def test_http_cadence_uses_the_local_token_and_returns_worker_receipt(self):
        from hyphy_engine import server

        session=CadenceSession()
        expected=copilot_commands.cadence_context(session.snapshot())
        body={'action':'cadence','intervalsSeconds':[60,30],'requestId':'cadence-http','expected':expected}

        def post(payload, *, authenticated=True):
            raw=json.dumps(payload).encode()
            headers={'Content-Length':str(len(raw))}
            if authenticated:headers['X-DJ-Token']=server.TOKEN
            handler=Mock(path='/api/set-session',server=Mock(server_port=1),valid_host=Mock(return_value=True),
                         headers=headers,rfile=io.BytesIO(raw))
            server.Handler.do_POST(handler)
            return handler.reply.call_args.args

        with patch.object(server,'DJ_SESSION',session):
            self.assertEqual(post(body,authenticated=False)[1],403)
            self.assertEqual(post({**body,'expected':{**expected,'index':1}})[1],409)
            receipt,status=post(body)
        self.assertEqual(status,202)
        self.assertEqual(receipt['id'],'cadence-http')
        self.assertEqual(receipt['status'],'pending')
        self.assertEqual(session.calls,[('cadence',[60,30],'cadence-http',expected)])

    def test_natural_timing_correction_reaches_scoped_native_action_and_matching_receipt(self):
        session=CadenceSession()
        model=Mock(side_effect=cadence_decision)
        agent=DJAgent(session,evaluator=model)
        scope=copilot_commands.cadence_context(session.snapshot())
        agent.message(CORRECTION,source='voice',message_id='cadence-voice',approved=True)
        pending=settled(agent)
        self.assertEqual(session.calls,[('cadence',[60,30],'cadence-voice',scope)])
        self.assertEqual(model.call_args.args[0]['operatorRequest']['text'],CORRECTION)
        self.assertEqual(pending['copilotControl']['status'],'pending')
        self.assertIn('Waiting',pending['messages'][-1]['text'])

        native=session.state['cadenceControl']
        native.update(id='different-request',status='confirmed',message='Unrelated')
        self.assertEqual(agent.snapshot()['copilotControl']['status'],'pending')
        native.update(id='cadence-voice',status='confirmed',message='Changed the next uncommitted handoff to 60 seconds.')
        self.assertEqual(agent.snapshot()['copilotControl']['status'],'confirmed')
        self.assertIn('60 seconds',agent.snapshot()['messages'][-1]['text'])

    def test_model_cannot_change_cadence_with_a_stale_pair_or_mismatched_id(self):
        for invalid in ('changed-pair','wrong-id','mixed-actions'):
            with self.subTest(invalid=invalid):
                session=CadenceSession()

                def respond(packet):
                    result,meta=cadence_decision(packet,request_id='unapproved' if invalid=='wrong-id' else None)
                    if invalid=='changed-pair':session.update(index=1)
                    if invalid=='mixed-actions':result['trackIds']=['b','a']
                    return result,meta

                agent=DJAgent(session,evaluator=respond)
                agent.message(CORRECTION,source='voice',message_id='cadence-voice',approved=True)
                self.assertEqual(settled(agent)['copilotControl']['status'],'blocked')
                self.assertEqual(session.calls,[])

    def test_closing_talk_cancels_the_pending_cadence_request(self):
        session=CadenceSession()
        agent=DJAgent(session,evaluator=cadence_decision)
        agent.message(CORRECTION,source='voice',message_id='cadence-voice',approved=True)
        self.assertEqual(settled(agent)['copilotControl']['status'],'pending')
        agent.disable(preserve_playback=True)
        self.assertEqual(agent.snapshot()['copilotControl']['status'],'cancelled')
        self.assertTrue(session.state['active'])

    def test_native_supersession_reports_the_exact_older_talk_receipt(self):
        session=CadenceSession()
        agent=DJAgent(session,evaluator=cadence_decision)
        agent.message(CORRECTION,source='voice',message_id='cadence-voice',approved=True)
        self.assertEqual(settled(agent)['copilotControl']['status'],'pending')
        session.request_cadence([30],'direct-change',copilot_commands.cadence_context(session.snapshot()))
        previous=agent.snapshot()['copilotControl']
        self.assertEqual(previous['id'],'cadence-voice')
        self.assertEqual(previous['status'],'superseded')
        self.assertEqual(session.state['cadenceControl']['id'],'direct-change')

    def test_conversation_preserves_the_older_receipt_after_another_talk_request(self):
        for succeeds in (False, True):
            with self.subTest(succeeds=succeeds):
                session=CadenceSession()

                def reply(packet):
                    identifier=packet['cadencePolicy']['requestId']
                    if identifier=='second-cadence' and not succeeds:identifier='unapproved'
                    return cadence_decision(packet,request_id=identifier)

                agent=DJAgent(session,evaluator=reply)
                agent.message(CORRECTION,source='voice',message_id='first-cadence',approved=True)
                self.assertEqual(settled(agent)['copilotControl']['status'],'pending')
                agent.message(CORRECTION,source='voice',message_id='second-cadence',approved=True)
                second=settled(agent)['copilotControl']
                if not succeeds:
                    session.state['cadenceControl'].update(status='confirmed',message='First change applied.')
                state=agent.snapshot()
                first=next(row for row in state['messages'] if row['id']=='first-cadence-reply')
                self.assertEqual(first['text'],session.cadence_receipt('first-cadence')['message'])
                first_turn=next(row for row in state['conversation']['turns'] if row['id']=='control:first-cadence')
                self.assertEqual(first_turn['status'],'superseded' if succeeds else 'confirmed')
                self.assertEqual(state['copilotControl'],second)

    def test_model_schema_only_exposes_cadence_to_an_exact_operator_turn(self):
        packet={'reason':'operator message','operatorRequest':{'role':'user','id':'my-cadence','text':CORRECTION},
                'cadencePolicy':{'requestId':'my-cadence','currentIntervalsSeconds':[30,60]}}
        encoded,_=planning_request(packet)
        schema=json.loads(encoded)['text']['format']['schema']['properties']['cadenceChange']
        self.assertEqual(schema['anyOf'][1]['properties']['requestId']['enum'],['my-cadence'])
        with self.assertRaisesRegex(ValueError,'approved operator turn'):
            planning_request({**packet,'reason':'refill upcoming queue'})
        packet.pop('cadencePolicy')
        encoded,_=planning_request(packet)
        self.assertEqual(json.loads(encoded)['text']['format']['schema']['properties']['cadenceChange'],{'type':'null'})

    def test_unapproved_message_cannot_grant_a_cadence_change(self):
        session=CadenceSession()

        def reply(packet):
            self.assertNotIn('cadencePolicy',packet)
            return cadence_decision(packet,request_id='unapproved')

        agent=DJAgent(session,evaluator=reply)
        agent.enable(True,seconds=120,requests=2)
        agent.message(CORRECTION,source='voice',message_id='unapproved',approved=False)
        settled(agent)
        self.assertEqual(session.calls,[])

    def test_unrelated_turn_leaves_an_accepted_cadence_request_pending(self):
        for approved in (False,True):
            with self.subTest(approved=approved):
                session=CadenceSession()

                def reply(packet):
                    if packet['operatorRequest']['text']==CORRECTION:
                        return cadence_decision(packet)
                    return decision(),{}

                agent=DJAgent(session,evaluator=reply)
                agent.message(CORRECTION,source='voice',message_id='cadence-voice',approved=True)
                self.assertEqual(settled(agent)['copilotControl']['status'],'pending')
                agent.message('This is a pleasant evening.',source='typed',message_id='generic',approved=approved)
                settled(agent)
                self.assertEqual(session.cadence_receipt('cadence-voice')['status'],'pending')
                self.assertEqual(len(session.calls),1)

    def test_closing_talk_while_the_model_is_running_revokes_unaccepted_cadence(self):
        session=CadenceSession()
        entered=threading.Event()
        release=threading.Event()

        def reply(packet):
            entered.set()
            release.wait(2)
            return cadence_decision(packet)

        agent=DJAgent(session,evaluator=reply)
        try:
            agent.message(CORRECTION,source='voice',message_id='cadence-voice',approved=True)
            self.assertTrue(entered.wait(2))
            agent.disable(preserve_playback=True)
        finally:
            release.set()
        settled(agent)
        self.assertEqual(session.calls,[])
