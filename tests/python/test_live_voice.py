"""GPT-Live boundary with fake HTTP. No paid requests, microphone or uploads."""
import json,threading,unittest
from unittest.mock import Mock,patch
from urllib.error import URLError
from hyphy_engine.live_voice import CLIENT_LEASE_SECONDS, LiveVoice, START_CONTEXT_BYTES, startup_history
from hyphy_engine.dj_agent import DJAgent
from hyphy_engine.playback_requests import SIMPLE_STYLES
from test_dj_agent import Session

class Response:
    def __init__(self,data):self.data=json.dumps(data).encode()
    def __enter__(self):return self
    def __exit__(self,*args):pass
    def read(self,n):return self.data[:n]

class VoiceTests(unittest.TestCase):
    def setUp(self):
        self.key=patch('hyphy_engine.ai_mix.api_key',return_value='sk-fixture-not-a-real-key');self.key.start()
        self.agent=DJAgent(Session(),evaluator=Mock(side_effect=AssertionError('No inference expected')))
        self.requests=[]
        def provider(request,**kwargs):
            self.requests.append(request)
            return Response({} if request.full_url.endswith('/hangup') else {'session':{'id':'voice_fixture'},'transport':{'sdp':'v=0\r\nanswer'}})
        self.voice=LiveVoice(self.agent,opener=provider)
    def tearDown(self):
        if self.voice.timer:self.voice.timer.cancel()
        self.voice.stop_lease()
        self.key.stop()
    def start(self):return self.voice.create('v=0\r\noffer','request_123','nova',True)
    def test_no_approval_and_invalid_inputs_never_call_provider(self):
        for args in [('v=0','request_123','nova',False),('bad','request_123','nova',True),('v=0','short','nova',True),('v=0','request_123','unknown',True)]:
            with self.assertRaises(ValueError):self.voice.create(*args)
        self.assertEqual(self.requests,[])
    def test_configuration_and_response_hide_project_key(self):
        result=self.start();body=json.loads(self.requests[0].data)
        self.assertEqual(body['session']['model'],'gpt-live-1.1');self.assertEqual(body['session']['delegation'],{'type':'client'})
        self.assertFalse(body['session']['store']);self.assertEqual(body['session']['audio']['output']['voice'],'meridian')
        self.assertNotIn('sk-fixture',json.dumps(result));self.assertNotIn('sk-fixture',json.dumps(self.voice.status()))
        self.assertEqual(result['musicStyles'],sorted(SIMPLE_STYLES))
        self.assertNotIn('musicStyles',body['session'])
        self.assertEqual(self.agent.snapshot()['allowance']['remaining'],6);self.assertEqual(self.voice.timer.interval,120)

    def test_failed_typed_opener_releases_live_talk_without_waiting_for_expiry(self):
        self.agent.enable(True,seconds=180,requests=2)
        self.agent.text_turn = True
        self.agent.remaining -= 1
        revision = self.agent.state['revision']
        self.agent.playback_request = {'id':'warm-house','revision':revision,'source':'typed','status':'choosing'}
        self.agent.preparation_grant = {'revision':revision}
        with self.assertRaisesRegex(ValueError,'Finish the active text evaluation'):
            self.start()
        self.assertEqual(self.requests,[])

        self.agent.fail_curated_opening('warm-house','No playable opening was found.')
        self.assertFalse(self.agent.operator_allowance_active())
        self.assertIsNone(self.agent.preparation_grant)
        self.assertEqual(self.agent.snapshot()['playbackRequest']['status'],'failed')
        self.start()
        self.assertEqual(len(self.requests),1)

    def test_failed_voice_opener_preserves_the_talk_allowance(self):
        self.start()
        self.agent.playback_request = {'id':'spoken','revision':self.agent.state['revision'],
                                       'source':'voice','status':'choosing'}
        self.agent.fail_curated_opening('spoken','No playable opening was found.')
        self.assertEqual(self.agent.snapshot()['allowance']['remaining'],6)

    def test_rejected_native_start_also_releases_the_typed_turn(self):
        self.agent.enable(True,seconds=180,requests=2)
        self.agent.text_turn = True
        session = self.agent.session.snapshot()
        self.agent.playback_request = {'id':'typed-start','sessionId':session['id'],
            'revision':self.agent.state['revision'],'curatedOpening':True,'source':'typed',
            'status':'starting','orderIds':[]}
        self.assertTrue(self.agent.advance_playback())
        self.assertEqual(self.agent.playback_request['status'],'failed')
        self.start()
        self.assertEqual(len(self.requests),1)

    def test_confirmed_curated_genre_start_leaves_talk_available_while_music_plays(self):
        self.agent.enable(True,seconds=180,requests=2)
        self.agent.text_turn = True
        self.agent.session.plan(['a'])
        self.agent.session.update(active=True,phase='playing',curatorOpeningGenres=['deep house'],
            telemetry={'decks':[{'id':'a','playing':True}]})
        session = self.agent.session.snapshot()
        self.agent.playback_request = {'id':'typed-start','sessionId':session['id'],
            'revision':self.agent.state['revision'],'curatedOpening':True,'source':'typed',
            'status':'starting','orderIds':['a']}
        self.assertTrue(self.agent.advance_playback())
        self.assertEqual(self.agent.playback_request['status'],'playing')
        self.start()
        self.assertEqual(len(self.requests),1)
        self.assertTrue(self.agent.session.snapshot()['active'])
    def test_explicit_gleam_voice_reaches_the_provider(self):
        self.voice.create('v=0','gleam-request','nova',True,voice='gleam')
        body=json.loads(self.requests[0].data)
        self.assertEqual(body['session']['audio']['output']['voice'],'gleam')
        self.assertEqual(self.voice.status()['voice'],'gleam')

    def test_open_ended_music_is_delegated_before_progress_is_spoken(self):
        self.start()
        instructions=json.loads(self.requests[0].data)['session']['instructions']
        self.assertIn('"Surprise me", "play something else", and "you pick"',instructions)
        self.assertIn("Delegate the operator's original words once",instructions)
        self.assertIn('let the backend pick and start without another question',instructions)
        self.assertIn('Wait quietly through routine searching',instructions)
        self.assertIn('give its specific reason',instructions)

    def test_only_voice_stop_passes_the_request_identity_to_playback(self):
        session = self.agent.session
        session.stop_voice = Mock()
        session.stop = Mock()
        self.agent.message('Stop the music', source='voice', message_id='spoken')
        session.stop_voice.assert_called_once_with('spoken')
        session.stop.assert_not_called()
        self.agent.message('Stop the music', source='typed', message_id='typed')
        session.stop.assert_called_once_with(pause=True)
        session.stop_voice.assert_called_once_with('spoken')

    def test_startup_history_keeps_useful_facts_and_bounds_escaped_text(self):
        messages=[{'role':'user','text':'🪩'*5000} for _ in range(10)]
        messages.append({'role':'assistant','text':'The next blend is scheduled.'})
        room={'phase':'playing','index':1,'order':[{'title':'Previous'},{'title':'Current favorite'}],
              'candidates':[{'title':'Unrelated candidate'}]*200}
        history=startup_history({'name':'Dot','rules':'🎵'*1000},
                                {'direction':'House tonight','messages':messages},room)
        wire=json.dumps(history).encode()
        self.assertLessEqual(len(wire),START_CONTEXT_BYTES)
        self.assertEqual([m['role'] for m in history],['developer'])
        self.assertIn(b'Current favorite',wire)
        self.assertIn(b'House tonight',wire)
        self.assertIn(b'next blend is scheduled',wire)
        self.assertNotIn(b'Unrelated candidate',wire)

    def test_one_session_and_duplicate_attempt_guard(self):
        self.start()
        with self.assertRaises(ValueError):self.voice.create('v=0','request_456','rivet',True)
        self.voice.end();self.assertEqual(self.agent.snapshot()['allowance']['remaining'],0)
        with self.assertRaises(ValueError):self.start()
        self.assertEqual(len(self.requests),2)
    def test_explicit_long_talk_has_matching_server_deadline_and_decision_allowance(self):
        result=self.voice.create('v=0\r\noffer','long_request_123','nova',True,1800)
        self.assertEqual(result['maxSeconds'],1800)
        self.assertAlmostEqual(result['expiresAt']-result['startedAt'],1800,places=2)
        self.assertEqual(self.voice.timer.interval,1800)
        self.assertEqual(self.agent.snapshot()['allowance']['remaining'],60)
        self.assertIn('30-minute session limit',json.loads(self.requests[0].data)['session']['instructions'])
        self.voice.end();self.assertEqual(self.agent.snapshot()['allowance']['remaining'],0)
    def test_unbounded_or_coerced_session_durations_are_rejected_before_provider(self):
        for seconds in (0,3600,1800.0,'1800',True,None):
            with self.assertRaises(ValueError):self.voice.create('v=0','bounded_request','nova',True,seconds)
        self.assertEqual(self.requests,[])
    def test_final_usage_is_cumulative_and_stops_allowance(self):
        self.start();self.voice.receipt('voice_fixture',12,False);self.voice.receipt('voice_fixture',10,False)
        self.assertEqual(self.voice.status()['usageSeconds'],12)
        self.voice.receipt('voice_fixture',15,True)
        self.assertTrue(self.voice.status()['finalized']);self.assertEqual(self.agent.snapshot()['allowance']['remaining'],0)
        with self.assertRaises(ValueError):self.voice.require('voice_fixture')

    def test_hangup_and_final_receipt_preserve_only_started_set_allowance(self):
        from test_playback_requests import PlaybackSession
        self.agent.session=PlaybackSession();s=self.agent.session
        s.plan(['a','b','c']);s.update(executionPlan={'applied':True,'id':'prepared'})
        self.start();deadline=self.agent.deadline
        self.agent.message('start playing',source='voice',message_id='explicit-start');self.agent.tick()
        self.voice.end();self.voice.receipt('voice_fixture',10,True)
        self.assertEqual(self.voice.status()['status'],'closed')
        self.assertTrue(self.agent.snapshot()['allowance']['background'])
        self.assertEqual(self.agent.remaining,6);self.assertEqual(self.agent.deadline,deadline)
        self.voice.create('v=0\r\noffer','second_request','nova',True)
        self.assertEqual(self.agent.remaining,6);self.assertFalse(self.agent.background_allowance)

    def test_broad_spoken_artist_keeps_rolling_after_a_four_track_opening_and_hangup(self):
        from test_dj_agent import decision, settled
        from test_session_curation import RunSession, scoped

        session = self.agent.session = RunSession()
        catalog = session.snapshot()['candidates'][:6]
        for row in catalog[:4]:
            row.update(artist='Forrest Frank', genre='Christian Contemporary')
        opening = [row['id'] for row in catalog[:4]]
        proposal = scoped('finite',opening)
        proposal['sessionScope']['message'] = 'Four-track fresh start focused on Forrest Frank.'
        proposal['reply'] = proposal['sessionScope']['message']
        evaluator = self.agent.evaluator = Mock(return_value=(proposal,{}))
        self.start()
        deadline = self.agent.deadline
        with patch.object(session,'start',wraps=session.start) as start:
            self.agent.message('Play Forest Fran—',source='voice',message_id='broad-artist',
                               approved=True,approve_preparation=True)
            session.update(phase='catalog-ready',candidates=catalog,
                           catalogSearch={'status':'complete','query':'forest fran—','matched':4,'foundIds':opening})
            for _ in range(5):
                self.agent.tick(force=True);settled(self.agent)
                if (self.agent.playback_request or {}).get('status')=='playing':break
        start.assert_called_once_with(initialize_mixer=True,immediate=True,rolling_queue=True)
        self.assertEqual(self.agent.playback_request['status'],'playing')
        self.assertEqual(self.agent.playback_request['scope'],'ongoing')
        self.assertEqual(self.agent.snapshot()['sessionScope']['mode'],'ongoing')
        self.assertNotIn('Four-track fresh start', self.agent.snapshot()['messages'][-1]['text'])
        self.assertIsNone(self.agent.snapshot()['curation'])
        self.assertEqual(self.agent.remaining,5)
        self.voice.end()
        self.assertEqual(self.voice.status()['status'],'closed')
        self.assertTrue(self.agent.background_allowance)
        self.assertEqual(self.agent.deadline,deadline)
        self.assertEqual(self.agent.remaining,5)

        session.update(index=1)
        evaluator.return_value=(decision([*opening,catalog[4]['id']]),{})
        self.agent.tick(force=True);settled(self.agent)
        self.assertEqual(evaluator.call_args.args[0]['reason'],'refill upcoming queue')
        self.assertEqual([row['id'] for row in session.snapshot()['order']],[*opening,catalog[4]['id']])
        self.assertEqual(self.agent.remaining,4)
        self.assertEqual(self.agent.deadline,deadline)
        self.assertIsNone(self.agent.snapshot()['curation'])
        self.agent.message('Stop the music',source='voice',message_id='stop-artist')
        self.assertIn(('stop',),session.calls)
        self.assertFalse(self.agent.background_allowance)
        self.assertEqual(self.agent.remaining,0)
    def test_uncertain_start_has_no_automatic_retry(self):
        self.voice.opener=Mock(side_effect=URLError('Synthetic network failure'))
        with self.assertRaisesRegex(ValueError,'No automatic retry'):self.start()
        self.assertEqual(self.voice.opener.call_count,1);self.assertEqual(self.agent.snapshot()['allowance']['remaining'],0)
    def test_hangup_failure_is_explicit_and_does_not_claim_final_usage(self):
        self.start();self.voice.opener=Mock(side_effect=URLError('Synthetic failure'))
        state=self.voice.end();self.assertEqual(state['status'],'close-unconfirmed');self.assertFalse(state['finalized'])
        with self.assertRaises(ValueError):self.voice.create('v=0','request_456','nova',True)

    def test_closed_local_transport_releases_talk_after_a_failed_remote_hangup(self):
        self.start()
        provider=self.voice.opener
        self.voice.opener=Mock(side_effect=URLError('Temporary connection loss'))
        state=self.voice.end('voice_fixture',transport_closed=True)
        self.assertEqual(state['status'],'closed')
        self.assertFalse(state['finalized'])
        self.voice.opener=provider
        self.voice.create('v=0','request_456','nova',True)

    def test_missing_heartbeats_releases_an_abruptly_closed_browser(self):
        with patch('time.monotonic',return_value=10):
            receipt=self.voice.create('v=0','request_abc','nova',True,client_lease=True)
            self.assertEqual(receipt['clientLeaseSeconds'],CLIENT_LEASE_SECONDS)
        with patch('time.monotonic',return_value=15):
            self.voice.heartbeat('voice_fixture')
            deadline=self.voice.lease_deadline
        provider=self.voice.opener
        self.voice.opener=Mock(side_effect=URLError('Provider not reachable'))
        with patch('time.monotonic',return_value=deadline+1):
            self.voice.check_lease('voice_fixture')
        self.assertEqual(self.voice.status()['status'],'closed')
        self.assertFalse(self.voice.status()['finalized'])
        self.voice.opener=provider
        self.voice.create('v=0','request_def','nova',True,client_lease=True)
        self.assertEqual(self.voice.status()['status'],'active')

    def test_final_receipt_during_failed_hangup_is_preserved(self):
        self.start()
        def interrupted_hangup(request,**kwargs):
            self.voice.receipt('voice_fixture',12,True)
            raise URLError('Connection lost after remote close')
        self.voice.opener=interrupted_hangup
        state=self.voice.end()
        self.assertEqual(state['status'],'closed')
        self.assertTrue(state['finalized'])
        self.assertEqual(state['usageSeconds'],12)

    def test_next_explicit_connection_retries_unconfirmed_hangup(self):
        self.start();provider=self.voice.opener
        self.voice.opener=Mock(side_effect=URLError('Temporary connection loss'))
        self.assertEqual(self.voice.end()['status'],'close-unconfirmed')
        self.voice.opener=provider
        self.voice.create('v=0','request_456','nova',True)
        self.assertTrue(self.requests[-2].full_url.endswith('/hangup'))
        self.assertEqual(self.voice.status()['status'],'active')
    def test_expired_sessions_cannot_delegate_even_if_timer_is_delayed(self):
        self.start();self.voice.state['expiresAt']=0
        with self.assertRaises(ValueError):self.voice.require('voice_fixture')
    def test_cancel_during_creation_closes_returned_session(self):
        original=self.voice.opener;started=threading.Event();release=threading.Event();errors=[]
        def delayed(req,**kwargs):
            if not req.full_url.endswith('/hangup'):started.set();release.wait(2)
            return original(req,**kwargs)
        self.voice.opener=delayed
        def run():
            try:self.start()
            except ValueError as e:errors.append(str(e))
        t=threading.Thread(target=run);t.start();self.assertTrue(started.wait(1));self.voice.end();release.set();t.join(2)
        self.assertFalse(t.is_alive());self.assertIn('cancelled',errors[0]);self.assertEqual(self.voice.status()['status'],'closed')
        self.assertEqual(self.agent.snapshot()['allowance']['remaining'],0)

if __name__=='__main__':unittest.main()
