"""Exercise the real Stop worker with controlled native deck replies."""
from contextlib import nullcontext
from hashlib import sha256
import threading
import time
import unittest
from unittest.mock import Mock, patch

from hyphy_engine import copilot_commands, dj_settings
from hyphy_engine.dj_agent import DJAgent
from hyphy_engine.opening_playback import start_manual_and_prepare
from hyphy_engine.dj_bridge import BridgeDeadlineReached, BridgeError
from hyphy_engine.vdj_session import DJSession, Cancelled
from hyphy_engine.catalog import locator_digest, recording_id
from hyphy_engine.voice_stop_requests import HISTORY_LIMIT, MESSAGES, WAIT_SECONDS


class Peer:
    def __init__(self, case):
        self.case = case
        self.playing = case != 'already-paused'
        self.other_playing = False
        self.locator = 'foreign' if case == 'foreign' else 'fixture'
        self.commands = []
        self.identity_reads = 0
        self.before_pause = threading.Event()
        self.resume_read = threading.Event()
        if case == 'unbounded-adapter':
            self.native_deadline = None

    def native_deadline(self, cutoff):
        if self.case == 'unsupported-deadline':
            raise NotImplementedError('The backend cannot bound an evidence read')
        return nullcontext()

    def query(self, name, kind=None):
        if name == 'deck 1 play':
            return self.playing
        if name == 'deck 2 play':
            return self.other_playing
        if name == 'deck 1 get_filepath':
            self.identity_reads += 1
            if self.case == 'timeout':
                raise BridgeDeadlineReached('Synthetic evidence timeout')
            if self.case == 'unsupported-recording':
                raise NotImplementedError('This backend does not expose an exact recording identity')
            if self.case == 'changed-during-read' and not self.commands:
                self.playing = False
            if self.case == 'other-deck-start' and self.commands:
                self.other_playing = True
            if self.case == 'matched-deck-restarts' and self.identity_reads == 4:
                self.playing = True
            if self.case == 'blocked-read' and not self.commands:
                self.before_pause.set()
                self.resume_read.wait(2)
            return self.locator
        raise AssertionError(name)

    def send(self, command):
        self.commands.append(command)
        self.playing = self.case == 'unconfirmed-pause'
        if self.case == 'changed-track':
            self.locator = 'foreign'


class VoiceStopReceiptTests(unittest.TestCase):
    def active(self, case='exact', *, manual_handoff=None):
        peer = Peer(case)
        session = DJSession(threading.Lock(), client_factory=lambda *args, **kwargs: nullcontext(peer))
        self.addCleanup(session.crate.close)
        ready, release = threading.Event(), threading.Event()
        track = recording_id('virtualdj', locator_digest('fixture'))
        if manual_handoff is not None:
            session.restore_lead_mode(manual_handoff)
            session.folder = {'id':locator_digest('fixture folder')}

        def program(client):
            started = time.time()
            if manual_handoff is None:
                session.update(phase='playing', startedAt=started, endedAt=None, index=0,
                               order=[{'id': track}], startup={'id': 'a' * 32, 'playingAt': started})
            else:
                order = [{'id':track,'title':'Requested opener'}]
                session.update(order=order)
                session.mixer = Mock(baselines={})
                reading = {'sampledAt':started,'crossfader':0,'decks':[
                    {'deck':1,'id':track,'loaded':True,'playing':True,'position':1,'beatPosition':2,'bpm':120},
                    {'deck':2,'id':'manual-record','playing':False}]}
                session.update(telemetry=reading)
                with (patch('hyphy_engine.manual_opening.replace',return_value=(reading,1,2,1)),
                      patch('hyphy_engine.opening_playback.prepare_rolling_opener')):
                    start_manual_and_prepare(session,client,order,{'id':'a'*32,'requestedAt':started-.2},
                                             session.snapshot(),{'deck':2},lambda:None,Mock())
            ready.set()
            if not release.wait(5):
                raise AssertionError('The test did not release the worker')
            session.check()
        session._launch(program, 'loading')
        self.assertTrue(ready.wait(2))
        self.addCleanup(release.set)
        self.addCleanup(peer.resume_read.set)
        return session, peer, release, track

    def finish(self, session, release):
        release.set()
        session.worker.join(3)
        self.assertFalse(session.worker.is_alive())
        self.assertFalse(session.snapshot()['active'])
        return session.snapshot()

    def agent(self, session):
        return DJAgent(session, evaluator=Mock(side_effect=AssertionError('Spoken Stop needs no inference.')))

    def test_agent_settles_the_exact_spoken_stop_from_the_worker(self):
        for case, expected in (('exact', 'confirmed'), ('changed-track', 'unconfirmed')):
            with self.subTest(case=case):
                session, peer, release, _ = self.active(case)
                agent = self.agent(session)
                def readout(status):
                    return {'id':'spoken-stop','status':status,'message':MESSAGES[status],'current':True}
                accepted = agent.message('Stop the music', source='voice', message_id='spoken-stop')
                self.assertEqual(accepted['voiceStopRequest'], readout('pending'))
                self.assertEqual(accepted['messages'][-1]['text'], MESSAGES['pending'])
                result = self.finish(session, release)
                after = agent.snapshot()
                self.assertEqual(after['voiceStopRequest'], readout(expected))
                self.assertEqual(after['messages'][-1]['text'], MESSAGES['pending'])
                self.assertEqual(peer.commands, ['deck 1 pause & deck 2 pause'])
                self.assertEqual('voiceStop' in result, expected == 'confirmed')
                self.assertEqual(agent.snapshot(voice_stop_request_id='another-id')['voiceStopRequest'], None)

    def test_agent_stop_timeout_is_bounded_and_never_upgrades_an_issued_uncertainty(self):
        session, peer, release, _ = self.active()
        agent = self.agent(session)
        clock = [10.0]
        agent.voice_stop_requests.clock = lambda: clock[0]
        session._voice_stop_clock = agent.voice_stop_requests.clock
        agent.message('Stop.', source='voice', message_id='timeout')
        clock[0] += WAIT_SECONDS
        for _ in range(2):
            timed_out = agent.snapshot()['voiceStopRequest']
            self.assertEqual((timed_out['status'],timed_out['current']), ('unconfirmed',True))
        state = self.finish(session, release)
        self.assertIn('voiceStop',state)
        repeated = agent.message('Stop.', source='voice', message_id='timeout')
        self.assertEqual(repeated['voiceStopRequest'],timed_out)
        self.assertEqual(peer.commands, ['deck 1 pause & deck 2 pause'])

    def test_spoken_stop_deadline_is_independent_of_polling_frequency(self):
        for completion_time, poll_during_wait, expected in (
                (WAIT_SECONDS-1,False,'confirmed'), (WAIT_SECONDS-1,True,'confirmed'),
                (WAIT_SECONDS+1,False,'unconfirmed'), (WAIT_SECONDS+1,True,'unconfirmed')):
            with self.subTest(completion_time=completion_time,poll_during_wait=poll_during_wait):
                session, peer, release, _ = self.active()
                agent = self.agent(session)
                clock = [100.0]
                agent.voice_stop_requests.clock = lambda: clock[0]
                session._voice_stop_clock = agent.voice_stop_requests.clock
                agent.message('Stop.', source='voice', message_id='timed')
                if poll_during_wait:
                    clock[0] += min(completion_time-.1, WAIT_SECONDS)
                    intermediate = 'pending' if completion_time < WAIT_SECONDS else 'unconfirmed'
                    self.assertEqual(agent.snapshot()['voiceStopRequest']['status'],intermediate)
                clock[0] = 100+completion_time
                self.assertIn('voiceStop', self.finish(session, release))
                clock[0] = 100+WAIT_SECONDS+2
                self.assertEqual(agent.snapshot()['voiceStopRequest']['status'],expected)
                self.assertEqual(peer.commands, ['deck 1 pause & deck 2 pause'])

    def test_agent_stop_loses_its_claim_on_same_run_resume_between_polls(self):
        session, peer, release, _ = self.active()
        agent = self.agent(session)
        self.assertEqual(agent.message('Stop.',source='voice',message_id='resume-race')['voiceStopRequest']['status'],
                         'pending')
        terminal = self.finish(session, release)
        self.assertIn('voiceStop',terminal)
        resumed, finish_resume = threading.Event(), threading.Event()
        def resume(client):
            peer.playing = True
            session.update(phase='playing', endedAt=None)
            resumed.set()
            self.assertTrue(finish_resume.wait(3))
        session._launch(resume,'loading')
        try:
            self.assertTrue(resumed.wait(2))
            live = session.snapshot()
            self.assertEqual((live['id'],live['startedAt'],live['startup']),
                             (terminal['id'],terminal['startedAt'],terminal['startup']))
            self.assertNotIn('voiceStop',live)
            receipt = agent.snapshot(voice_stop_request_id='resume-race')['voiceStopRequest']
            self.assertEqual((receipt['status'], receipt['current']), ('superseded', False))
            self.assertTrue(peer.playing)
        finally:
            finish_resume.set()
            session.worker.join(3)

    def test_delayed_voice_override_cannot_claim_a_restarted_worker_with_the_same_run(self):
        session, peer, release, _ = self.active()
        agent = self.agent(session)
        default_stop = session.stop
        entered, forward, resumed, finish_resume = (threading.Event() for _ in range(4))
        replies = []
        def delayed_stop(pause):
            entered.set()
            if not forward.wait(3):
                raise RuntimeError('The test did not release the Stop override.')
            return default_stop(pause=pause)
        def resume(client):
            peer.playing = True
            session.update(phase='playing', endedAt=None)
            resumed.set()
            if not finish_resume.wait(3):
                raise RuntimeError('The test did not release the resumed worker.')
            session.check()
        session.stop = delayed_stop
        caller = threading.Thread(target=lambda: replies.append(
            agent.message('Stop.',source='voice',message_id='delayed')['voiceStopRequest']))
        caller.start()
        try:
            self.assertTrue(entered.wait(2))
            default_stop()
            self.finish(session, release)
            session._launch(resume,'loading')
            self.assertTrue(resumed.wait(2))
            forward.set()
            caller.join(3)
            self.assertEqual([(r['status'],r['current']) for r in replies],[('superseded',False)])
            self.assertNotIn('voiceStop',self.finish(session,finish_resume))
            self.assertEqual(peer.commands,['deck 1 pause & deck 2 pause']*2)
        finally:
            forward.set()
            finish_resume.set()
            caller.join(3)

    def test_agent_tracks_the_new_worker_created_by_an_idle_spoken_stop(self):
        session, peer, release, _ = self.active()
        session.stop()
        self.finish(session, release)
        agent = self.agent(session)
        with session.control_lock:
            before = session.voice_stop_progress()['transportGeneration']
            initial = agent.message('Stop.',source='voice',message_id='idle-request')['voiceStopRequest']
            self.assertEqual((initial['status'],initial['current']),('pending',True))
            self.assertEqual(session.voice_stop_progress()['transportGeneration'],before+1)
        self.finish(session, release)
        settled = agent.snapshot()['voiceStopRequest']
        self.assertEqual((settled['status'],settled['current']),('unconfirmed',True))
        self.assertEqual(peer.commands, ['deck 1 pause & deck 2 pause'] * 2)

    def test_operator_handback_supersedes_spoken_stop_without_claiming_pause(self):
        session, peer, release, _ = self.active()
        agent = self.agent(session)
        agent.message('Stop.',source='voice',message_id='prior-stop')
        session.stop(pause=False)
        state = self.finish(session, release)
        self.assertEqual(state['phase'],'takeover')
        result = agent.snapshot()['voiceStopRequest']
        self.assertEqual((result['status'],result['current']),('superseded',False))
        self.assertEqual(peer.commands, [])

    def test_agent_duplicate_and_new_spoken_stops_keep_exact_request_scope(self):
        session, peer, release, _ = self.active()
        agent = self.agent(session)
        first = agent.message('Stop.',source='voice',message_id='first')
        duplicate = agent.message('Stop.',source='voice',message_id='first')
        self.assertEqual(first['voiceStopRequest'], duplicate['voiceStopRequest'])
        second = agent.message('Stop.',source='voice',message_id='second')
        self.assertEqual(second['voiceStopRequest']['id'],'second')
        older = agent.snapshot(voice_stop_request_id='first')['voiceStopRequest']
        self.assertEqual(older,{'id':'first','status':'superseded','message':MESSAGES['superseded'],'current':False})
        state = self.finish(session, release)
        self.assertEqual(state['voiceStop']['requestIdDigest'], sha256(b'first').hexdigest())
        latest = agent.snapshot()['voiceStopRequest']
        self.assertEqual((latest['id'],latest['status'],latest['current']),('second','unconfirmed',True))
        self.assertEqual(agent.message('Stop.', source='voice', message_id='first')['voiceStopRequest'], older)
        self.assertEqual(peer.commands, ['deck 1 pause & deck 2 pause'])

    def test_agent_stop_never_masks_a_replacement_start_under_the_same_session(self):
        for replacement in ('direct', 'new-startup', 'new-intent'):
            with self.subTest(replacement=replacement):
                session, _, release, _ = self.active()
                agent = self.agent(session)
                agent.message('Stop.',source='voice',message_id='old-stop')
                stopped = self.finish(session, release)
                self.assertEqual(agent.snapshot()['voiceStopRequest']['status'],'confirmed')
                if replacement == 'direct':
                    session.update(active=True,phase='loading')
                elif replacement == 'new-startup':
                    session.update(active=True,phase='playing',startup={'id':'b'*32,'playingAt':stopped['startedAt']})
                else:
                    agent.playback_request={'id':'new-play','sessionId':stopped['id'],'status':'choosing'}
                old = agent.snapshot(voice_stop_request_id='old-stop')['voiceStopRequest']
                self.assertEqual((old['status'],old['current']),('superseded',False))
                self.assertEqual(session.state['id'],stopped['id'])

    def test_agent_stop_history_is_bounded_and_rejects_an_unchanged_worker_receipt(self):
        session, _, release, _ = self.active()
        agent = self.agent(session)
        agent.message('Stop.',source='voice',message_id='prior')
        self.finish(session, release)
        other = self.agent(session)
        session.stop_voice = Mock()
        unchanged = other.message('Stop.',source='voice',message_id='prior')['voiceStopRequest']
        self.assertEqual(unchanged['status'],'unconfirmed')
        for index in range(HISTORY_LIMIT):
            other.message('Stop.',source='voice',message_id=f'new-{index}')
        self.assertIsNone(other.snapshot(voice_stop_request_id='prior')['voiceStopRequest'])
        self.assertEqual(len(other.voice_stop_requests.requests),HISTORY_LIMIT)

    def test_confirmed_stop_returns_only_a_still_owned_manual_delegation(self):
        for case, expected in (
                ('scoped','off'), ('voice','off'), ('originally leading','all'),
                ('explicit on','all'), ('explicit mix','mix'), ('different startup','all'),
                ('unconfirmed pause','all'), ('unconfirmed cleanup','all')):
            with self.subTest(case=case):
                peer_case = 'unconfirmed-pause' if case=='unconfirmed pause' else 'exact'
                original_lead = 'all' if case=='originally leading' else 'off'
                session, peer, release, _ = self.active(peer_case,manual_handoff=original_lead)
                before = session.snapshot()
                self.assertEqual(dj_settings.lead(before),'all')
                self.assertNotIn('manualStopLeadOwner',before)
                if case in ('explicit on','explicit mix'):
                    session.copilot_command(case.removeprefix('explicit '),'new-lead',
                                            copilot_commands.context(before))
                if case=='different startup':
                    session.update(startup={**before['startup'],'id':'b'*32})
                if case=='unconfirmed cleanup':
                    session.retry_paused_cleanup = Mock(side_effect=BridgeError('Synthetic cleanup was not verified.'))
                if case=='voice':
                    session.stop_voice('manual-stop')
                else:
                    session.stop(expected={'sessionId':before['id'],'startedAt':before['startedAt']})
                state = self.finish(session,release)
                self.assertEqual(dj_settings.lead(state),expected)
                restored = [event for event in state['events']
                            if event['text']=='Manual control restored after the set stopped.']
                self.assertEqual(len(restored),int(expected=='off'))
                self.assertEqual(peer.commands,['deck 1 pause & deck 2 pause'])
                if case=='voice':
                    self.assertEqual(state['voiceStop']['status'],'paused')
                    self.assertEqual(state['voiceStop']['requestIdDigest'],sha256(b'manual-stop').hexdigest())
                else:
                    self.assertEqual(state['scopedStop']['status'],
                                     'pending' if case=='unconfirmed pause' else 'paused')

    def test_only_the_first_voice_stop_owns_the_active_pause(self):
        session, peer, release, track = self.active()
        session.stop_voice('first')
        session.stop_voice('second')
        with self.assertRaisesRegex(ValueError, 'spoken Stop is already pending'):
            session.stop(expected={'sessionId': session.state['id'], 'startedAt': session.state['startedAt']})
        session.stop()
        state = self.finish(session, release)
        self.assertEqual(peer.commands, ['deck 1 pause & deck 2 pause'])
        receipt = session.snapshot(compact=True)['voiceStop']
        self.assertEqual(receipt['status'], 'paused')
        self.assertEqual(receipt['source'], 'voice')
        self.assertEqual(receipt['requestIdDigest'], sha256(b'first').hexdigest())
        self.assertEqual((receipt['sessionId'], receipt['startedAt'], receipt['startupId']),
                         (state['id'], state['startedAt'], 'a' * 32))
        self.assertEqual((receipt['beforePause']['deck'], receipt['beforePause']['recordingId']), (1, track))
        self.assertEqual(receipt['pausedDecks'], [1, 2])
        self.assertLessEqual(receipt['requestedAt'], receipt['beforePause']['sampledAt'])
        self.assertLessEqual(receipt['beforePause']['sampledAt'], receipt['dispatchedAt'])
        self.assertLessEqual(receipt['dispatchedAt'], receipt['confirmedAt'])
        self.assertLessEqual(receipt['confirmedAt'], state['endedAt'])
        self.assertEqual(receipt['endedAt'], state['endedAt'])
        self.assertNotIn('first', receipt.values())

    def test_direct_stop_and_later_idle_voice_stop_cannot_claim_the_run(self):
        session, peer, release, _ = self.active()
        owner = {'sessionId': session.state['id'], 'startedAt': session.state['startedAt']}
        session.stop(expected=owner)
        session.stop_voice('late')
        state = self.finish(session, release)
        self.assertNotIn('voiceStop', state)
        self.assertEqual(state['scopedStop']['status'], 'paused')
        session.stop_voice('idle')
        state = self.finish(session, release)
        self.assertNotIn('voiceStop', state)
        self.assertEqual(peer.commands, ['deck 1 pause & deck 2 pause'] * 2)

    def test_voice_can_stop_a_direct_run_without_claiming_a_talk_opening(self):
        session, peer, release, _ = self.active()
        session.update(startRequestId='b' * 32)
        session.stop_voice('turn')
        self.assertNotIn('voiceStop', self.finish(session, release))
        self.assertEqual(peer.commands, ['deck 1 pause & deck 2 pause'])

    def test_voice_respects_a_session_override_of_public_stop(self):
        session, peer, release, _ = self.active()
        default_stop = session.stop
        session.stop = Mock(return_value=session.snapshot())
        session.stop_voice('turn')
        session.stop.assert_called_once_with(pause=True)
        self.assertIsNone(session._voice_stop)
        default_stop()
        self.assertNotIn('voiceStop', self.finish(session, release))
        self.assertEqual(peer.commands, ['deck 1 pause & deck 2 pause'])

    def test_voice_respects_a_synchronous_override_waiting_for_the_worker(self):
        session, peer, release, _ = self.active()
        default_stop = session.stop
        def synchronous_stop(pause):
            default_stop(pause=pause)
            return self.finish(session, release)
        session.stop = synchronous_stop
        self.assertEqual(session.stop_voice('turn')['voiceStop']['status'], 'paused')
        self.assertEqual(peer.commands, ['deck 1 pause & deck 2 pause'])

    def test_voice_turn_cannot_inherit_a_replacement_startup(self):
        session, peer, release, _ = self.active()
        default_stop = session.stop
        def stop_after_replacement(pause):
            new_start = session.state['startedAt'] + .01
            session.update(startedAt=new_start, startup={'id': 'b' * 32, 'playingAt': new_start})
            return default_stop(pause=pause)
        session.stop = stop_after_replacement
        session.stop_voice('old-turn')
        self.assertNotIn('voiceStop', self.finish(session, release))
        self.assertEqual(peer.commands, ['deck 1 pause & deck 2 pause'])

    def test_uncertain_evidence_never_earns_receipt_or_prevents_pause(self):
        for case in ('already-paused', 'timeout', 'foreign', 'changed-track',
                     'unconfirmed-pause', 'unbounded-adapter', 'unsupported-deadline',
                     'unsupported-recording', 'changed-during-read', 'other-deck-start',
                     'matched-deck-restarts'):
            with self.subTest(case=case):
                session, peer, release, _ = self.active(case)
                session.stop_voice(case)
                state = self.finish(session, release)
                self.assertNotIn('voiceStop', state)
                self.assertEqual(peer.commands, ['deck 1 pause & deck 2 pause'])
                if case in ('other-deck-start', 'matched-deck-restarts'):
                    self.assertIn('paused state is unconfirmed', state['message'])

    def test_takeover_revokes_pending_voice_attribution(self):
        session, peer, release, _ = self.active('blocked-read')
        session.stop_voice('turn')
        release.set()
        self.assertTrue(peer.before_pause.wait(2))
        session.stop(pause=False)
        peer.resume_read.set()
        self.assertNotIn('voiceStop', self.finish(session, release))
        self.assertEqual(session.state['phase'], 'takeover')
        self.assertEqual(peer.commands, [])
