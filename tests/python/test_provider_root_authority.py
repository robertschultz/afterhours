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
    def test_decade_uses_a_cached_title_as_a_lead_and_checks_the_live_edition(self):
        now = 10.0
        session = DJSession(Lock(), client_factory=Mock(side_effect=AssertionError('No native host')))
        self.addCleanup(session.crate.close)
        root = 'beatport:'
        cached = BrowserPeer(root,{root:(('netsearch://bp11', 'Era fixture', 300_000, 'Fixture', 1997),)})
        cached.send('search "Era fixture"')
        session.remember_record(session.catalog.selected(cached, True)['metadata'],source='discovery')
        agent = DJAgent(session, clock=lambda: now, artist_clock=lambda: now,
                        evaluator=Mock(side_effect=AssertionError('No planner call')))
        agent.enable(True, seconds=60, requests=5)
        jobs = []

        def capture_job(*args, **kwargs):
            job = CatalogSearch(*args, clock=lambda: now, **kwargs)
            jobs.append(job)
            return job

        with patch('hyphy_engine.vdj_session.CatalogSearch', side_effect=capture_job), \
                patch.object(session, '_launch', side_effect=lambda worker, phase: session.update(active=True, phase=phase)):
            agent.message('Can you go play a 90s electronica music set', source='voice',
                          message_id='era-one-record', approved=True)
        job, = jobs
        peer = BrowserPeer(root,{root:(
            ('netsearch://bp12', 'Era fixture', 300_000, 'Fixture', 2019),
            ('netsearch://bp11', 'Era fixture', 300_000, 'Fixture', 1997),
        )})
        for _ in range(20):
            job.step(peer)
            now += .25
            if job.done:
                break
        self.assertEqual(job.terms, ['Era fixture'])
        self.assertTrue(job.done)
        self.assertEqual(job.examined,2)
        self.assertEqual(session.snapshot()['catalogSearch']['firstPlayableId'],job.first_playable)
        chosen=next(row for row in session.snapshot()['candidates'] if row['id']==job.first_playable)
        self.assertEqual(chosen['year'],1997)
        agent.evaluator.assert_not_called()

    def test_single_exact_record_leaves_search_and_starts_without_planner_or_pair(self):
        now = 10.0
        session = DJSession(Lock(), client_factory=Mock(side_effect=AssertionError('No native host')))
        self.addCleanup(session.crate.close)
        agent = DJAgent(session, clock=lambda: now, artist_clock=lambda: now,
                        evaluator=Mock(side_effect=AssertionError('No planner call')))
        agent.enable(True, seconds=60, requests=5)
        jobs = []

        def capture_job(*args, **kwargs):
            job = CatalogSearch(*args, clock=lambda: now, **kwargs)
            jobs.append(job)
            return job

        with patch('hyphy_engine.vdj_session.CatalogSearch', side_effect=capture_job), \
                patch.object(session, '_launch', side_effect=lambda worker, phase: session.update(active=True, phase=phase)):
            agent.message('Play me some music by The Orb', source='voice', message_id='one-record', approved=True)
        job, = jobs
        peer = BrowserPeer('beatport:', {'beatport:': (
            ('netsearch://bp12', 'Different artist', 300_000, 'Orbital'),
            ('netsearch://bp13', 'First exact recording', 300_000),
        )})
        for _ in range(20):
            job.step(peer)
            now += .25
            if job.done:
                break
        self.assertTrue(job.done)
        self.assertEqual(job.terms,['the orb'])
        self.assertEqual(job.examined, 2)
        opener = session.snapshot()['catalogSearch']['firstPlayableId']
        self.assertEqual(next(row for row in session.snapshot()['candidates'] if row['id']==opener)['title'],
                         'First exact recording')
        session.update(active=False, phase='catalog-ready')
        agent.remaining = 0  # Native completion owns the accepted request even after planner budget runs out.
        with patch.object(session, 'start_rolling_opening') as start:
            agent.tick(force=True)
            start.assert_called_once()
            self.assertEqual(start.call_args.args, (opener,))
            self.assertEqual(agent.playback_request['orderIds'], [opener])
            self.assertEqual(agent.playback_request['status'], 'starting')
        agent.evaluator.assert_not_called()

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
