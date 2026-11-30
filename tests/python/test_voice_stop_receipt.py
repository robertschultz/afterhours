"""Exercise the real Stop worker with controlled native deck replies."""
from contextlib import nullcontext
from hashlib import sha256
import threading
import time
import unittest
from unittest.mock import Mock

from hyphy_engine.dj_bridge import BridgeDeadlineReached
from hyphy_engine.vdj_session import DJSession, Cancelled
from hyphy_engine.catalog import locator_digest, recording_id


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
    def active(self, case='exact'):
        peer = Peer(case)
        session = DJSession(threading.Lock(), client_factory=lambda *args, **kwargs: nullcontext(peer))
        self.addCleanup(session.crate.close)
        ready, release = threading.Event(), threading.Event()
        track = recording_id('virtualdj', locator_digest('fixture'))
        def program(client):
            started = time.time()
            session.update(phase='playing', startedAt=started, endedAt=None, index=0,
                           order=[{'id': track}], startup={'id': 'a' * 32, 'playingAt': started})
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
