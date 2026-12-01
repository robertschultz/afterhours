"""A superseded Talk opening cannot move the native catalog browser."""

from threading import Lock
import unittest
from unittest.mock import Mock, patch

from hyphy_engine.dj_agent import DJAgent
from hyphy_engine.dj_bridge import BridgeError
from hyphy_engine.vdj_discovery import CatalogSearch
from hyphy_engine.vdj_session import DJSession
from test_service_root_discovery import BrowserPeer


class ServiceRootAuthorityTests(unittest.TestCase):
    def test_superseded_talk_opening_cannot_navigate_to_fallback(self):
        now = 10.0
        session = DJSession(Lock(), client_factory=Mock(side_effect=AssertionError('No native host')))
        self.addCleanup(session.crate.close)
        agent = DJAgent(session, clock=lambda: now, artist_clock=lambda: now,
                        evaluator=Mock(side_effect=AssertionError('No planner call')),
                        artist_resolver=Mock(return_value=None))
        agent.enable(True, seconds=60, requests=5)
        jobs = []

        def capture_job(*args, **kwargs):
            job = CatalogSearch(*args, clock=lambda: now, **kwargs)
            jobs.append(job)
            return job

        def defer_worker(worker, phase):
            session.update(active=True, phase=phase)

        with patch('hyphy_engine.vdj_session.CatalogSearch', side_effect=capture_job), \
                patch.object(session, '_launch', side_effect=defer_worker):
            agent.message('Play The Orb', source='voice', message_id='initial-opening', approved=True)
        job, = jobs
        beatport, apple = 'beatport:', 'applemusic:'
        peer = BrowserPeer(beatport, {
            beatport: (('netsearch://bp11', 'Continuous album', 4_000_000),),
            apple: (('netsearch://ap18', 'Apple fixture', 360_000),),
        })
        for _ in range(20):
            job.step(peer)
            now += .25
            if job.service_index == 1:
                break
        else:
            self.fail('Alternate service root was not scheduled')
        commands = list(peer.commands)

        agent.message('Tell me a little about the music', source='voice',
                      message_id='newer-turn', approved=True)
        self.assertEqual(agent.playback_request['status'], 'cancelled')
        try:
            job.step(peer)
        except BridgeError:
            pass

        self.assertEqual(peer.commands, commands)
        self.assertEqual(peer.folder, beatport)
        self.assertFalse(session.snapshot()['candidates'])
