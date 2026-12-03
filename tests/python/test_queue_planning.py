"""Fresh starts, insertion and planning deadlines against disposable sessions."""

from contextlib import contextmanager, nullcontext
from concurrent.futures import Future
from datetime import datetime, timedelta, timezone
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import ANY, Mock, patch

from hyphy_engine import dj_agent, dj_discovery, queue_planning, tempo_planner
from hyphy_engine.agent_loop import Lookups
from hyphy_engine.catalog import locator_digest
from hyphy_engine.dj_bridge import BridgeDeadlineReached, BridgeError
from hyphy_engine.hyphy_curator_refill import HyphyCuratorRefill, PENDING_LOOKUP_SECONDS, RelatedArtist, hint_key
from hyphy_engine.rolling_queue import RollingQueue, timed_catalog_scope
from hyphy_engine.playback import PlaybackReadTimeout
from hyphy_engine.vdj_discovery import CatalogSearch, RollingCatalogRevoked
from hyphy_engine.vdj_session import DJSession, TimedRefillRevoked
from test_contributor_credit_refill import role_credit
from test_dj_agent import decision, settled


def track(identifier, key='8A', bpm=125):
    return {'id': identifier, 'title': identifier.upper(), 'bpm': bpm, 'camelot': key}


def catalog_track(locator, title, artist, *, bpm=125, remix=None):
    digest = locator_digest(locator)
    return {**track('virtualdj:'+digest,bpm=bpm),'title':title,'artist':artist,'remix':remix,
            'genre':'House','engine':{'selection_id':digest}}


class QueuePlanningTests(unittest.TestCase):
    def test_idle_background_poll_does_not_copy_full_playback_history(self):
        self.session.update(queuedUpdate=None)
        client=Mock()
        with patch.object(self.session,'snapshot',side_effect=AssertionError('Unneeded full playback history')):
            self.session.service_background(client,30)
        self.assertEqual(client.mock_calls,[])

    def test_timed_discovery_and_preparation_do_not_copy_report_payloads(self):
        class RetainedReport:
            def __deepcopy__(self, memo):
                raise AssertionError('Copied a retained analysis or transition payload')

        session = self.session
        self.timed_set(['a','b'])
        report = RetainedReport()
        current = session.state['order']
        session.state.update(
            transitions=[report],
            analysis={'tracks': [{'id': row['id'], 'energyMap': report} for row in current]},
            queuedUpdate={'id':'revision', 'status':'analyzing', 'tracks': [*current, {'id':'new-track'}],
                          'prepared':report, 'partialPrepared':report},
        )
        session.state['executionPlan']['selections'] = report
        job = Mock(revision='revision', done=False, result=[])
        job.snapshot.return_value = {'message':'Reading a spare deck.'}
        with patch.object(session, 'snapshot', side_effect=AssertionError('Unneeded full playback history')):
            refill = session.rolling_queue_snapshot()
            self.assertEqual([row['id'] for row in refill['order']], [row['id'] for row in current])
            self.assertEqual(refill['executionPlan'], {'id':'plan','applied':True,'targetBpm':125})
            self.assertEqual(refill['queuedUpdate']['tracks'][-1]['id'], 'new-track')
            refill['order'][0]['title'] = 'Test copy'
            self.assertNotEqual(current[0]['title'], refill['order'][0]['title'])
            RollingQueue().tick(session, 16)
            catalog = CatalogSearch(session, ['Another artist'], '', '', 40, 300)
            self.assertEqual(catalog.rolling_owner, (session.state['id'], 1))
            self.assertEqual(catalog.target, 6)
            with patch.object(session, 'verify_preparation_quarantine'), \
                 patch('hyphy_engine.vdj_session.BackgroundAnalysis', return_value=job) as new_job:
                session.service_background(Mock(), 16)
                self.assertEqual(new_job.call_args.args[2], [{'id':'new-track'}])
                job.step.assert_called_once()
        self.assertEqual(session.state['backgroundAnalysis']['message'], 'Reading a spare deck.')

    def test_native_tempo_match_uses_current_pitch_limit_without_snapshot(self):
        session = self.session
        row = self.tracks[0]
        readings = {'playing':False, 'original_bpm':125, 'variable_beat_grid':False, 'bpm':125}
        transport = Mock()
        with patch.object(session, 'snapshot', side_effect=AssertionError('Unneeded full playback history')), \
             patch.object(session, 'matches_recording', return_value=True), \
             patch.object(session, 'read', side_effect=lambda _, key, deck: readings[key]), \
             patch.object(session, 'execute', transport), patch.object(session, 'sleep'):
            session.match_tempo(None, row, 2, 125)
            self.assertEqual(transport.call_args.args[1].kind, 'set_pitch_ratio')
            transport.reset_mock()
            session.state['maxTempoShift'] = 1
            with self.assertRaisesRegex(BridgeError, 'pitch limit'):
                session.match_tempo(None, row, 2, 127)
            transport.assert_not_called()

    def test_ordinary_runway_collects_scoped_evidence_without_copying_history(self):
        from hyphy_engine.curation_feedback import playback_feedback_scope

        session = self.session
        roller = RollingQueue()
        session.folder = {'id': 'current-folder'}
        session.update(active=True, phase='playing', index=0, startedAt=1,
                       rollingQueue={'status':'ready'}, setPins=['a'],
                       executionPlan={'id':'plan','applied':True,'targetBpm':125})
        job = Mock(feedback_scope=playback_feedback_scope(session.snapshot()),
                   resolved_references={'a':'public-recording-a'})
        session.catalog_job = job
        with patch.object(session, 'snapshot', side_effect=AssertionError('Unneeded history')):
            roller.tick(session, 30)
            self.assertEqual(roller.verified_references, {'a':'public-recording-a'})
            session.folder = {'id': 'different-folder'}
            roller.tick(session, 30)
            self.assertFalse(roller.verified_references)
        self.assertEqual(session.state['setPins'], ['a'])
        self.assertIsNone(session.state['queuedUpdate'])
        session.catalog_job = None
        session.update(index=1)
        roller.tick(session, 30)
        self.assertEqual(session.state['queuedUpdate']['rollingTrackId'], 'x')

    def setUp(self):
        self.session = DJSession(threading.Lock(), client_factory=Mock(side_effect=AssertionError('No native connection')))
        self.tracks = [track('a'), track('b', '4A'), track('c'), track('d'), track('x')]
        self.session.update(candidates=self.tracks)
        self.session.plan(['a', 'b', 'c', 'd'])

    def timed_set(self, labels, *, rows=None, seen=None, index=0):
        session = self.session
        folder = locator_digest('timed catalog fixture')
        session.folder = {'id':folder}
        pool = {}
        for row in self.tracks if rows is None else rows:
            native = row.get('engine') or {}
            exact = native.get('selection_id') or locator_digest(row['id'])
            pool[row['id']] = {'genre':'House','artist':'Fixture Artist',**row,'id':'virtualdj:'+exact,
                               'engine':{'selection_id':exact,'folder_id':folder}}
        session.update(candidates=list(pool.values()))
        session.plan([pool[label]['id'] for label in labels])
        session.update(index=index,active=True,phase='playing',rollingQueue={'status':'ready'},startedAt=1,
                       entryCadence=[60,30],executionPlan={'id':'plan','applied':True,'targetBpm':125})
        job = CatalogSearch(session,['Fixture search'],'','',40,300)
        job.done = True
        job.timed_scope = timed_catalog_scope(session.snapshot(),session.folder)
        job.seen = {pool[label]['id'] for label in (pool if seen is None else seen)}
        session.catalog_job = job
        return pool

    def test_ordinary_refill_defers_decoy_until_a_compatible_neighbor_arrives(self):
        seed = {**track('a'), 'artist':'Daft Punk', 'genre':'House'}
        tail = {**seed, **track('b')}
        decoy = {**track('c'), 'artist':'Daft Punk Tribute', 'genre':'Noise'}
        neighbor = {**track('d'), 'artist':'Neighbor', 'genre':'Deep House'}
        self.session.update(candidates=[seed,tail,decoy])
        self.session.plan(['a','b'])
        self.session.update(index=1,active=True,phase='playing',rollingQueue={'status':'ready'},
                            executionPlan={'id':'plan','applied':True,'targetBpm':125})
        roller = RollingQueue()
        roller.tick(self.session, 8)
        self.assertFalse(self.session.state['queuedUpdate'])
        self.assertEqual(roller.searched,set())
        self.session.update(candidates=[seed,tail,decoy,neighbor])
        roller.tick(self.session, 30)
        self.assertEqual(self.session.state['queuedUpdate']['rollingTrackId'],'d')

    def test_era_run_does_not_queue_a_newer_song_even_if_genre_and_tempo_fit(self):
        seed = {**track('a'), 'artist':'Seed', 'genre':'House', 'year':1996}
        tail = {**track('b'), 'artist':'Tail', 'genre':'House', 'year':1997}
        decoy = {**track('c'), 'artist':'Newer peer', 'genre':'House', 'year':2019}
        match = {**track('d'), 'artist':'Release peer', 'genre':'House', 'year':1999}
        self.session.update(candidates=[seed,tail,decoy,match])
        self.session.plan(['a','b'])
        self.session.update(index=1,active=True,phase='playing',rollingQueue={'status':'ready'},
                            rollingEra={'kind':'era','startYear':1990,'genre':None},
                            executionPlan={'id':'plan','applied':True,'targetBpm':125})
        RollingQueue().tick(self.session,30)
        self.assertEqual(self.session.state['queuedUpdate']['rollingTrackId'],'d')

    def test_tribute_suffix_cannot_borrow_a_partial_credit_from_the_seed(self):
        from hyphy_engine.rolling_queue import ordinary_affinity
        seed = {'artist':'Earth, Wind & Fire', 'genre':'Funk'}
        tribute = {'artist':'Earth, Wind & Fire Tribute', 'genre':'Noise'}
        self.assertFalse(ordinary_affinity(tribute, 'funk', (seed,), ()))
        self.assertTrue(ordinary_affinity(tribute, 'noise', (tribute,), ()))

    def test_explicit_refill_destination_precedes_tail_credit_if_feasible(self):
        for offered, expected in [('both','d'),('unfit destination','c'),('same only','c'),('manual','c')]:
            with self.subTest(offered=offered):
                seed = {**track('a'),'artist':'Seed','genre':'Christian Pop'}
                tail = {**seed, **track('b')}
                familiar = {**seed, **track('c')}
                destination = {**track('d', bpm=240 if offered=='unfit destination' else 125),
                               'artist':'House Artist','genre':'Deep House'}
                available = [seed,tail,familiar]
                if offered!='same only':
                    available.append(destination)
                self.session.update(candidates=available,active=False,queuedUpdate=None)
                self.session.plan(['a','b'])
                self.session.update(index=1,active=True,phase='playing',rollingQueue={'status':'ready'},
                                    agentDirection='switch to house',
                                    executionPlan={'id':'plan','applied':True,'targetBpm':125})
                if offered=='manual':
                    self.session.update(timedContinuation=[{**familiar,'queueSource':'operator'}])
                RollingQueue().tick(self.session,8)
                self.assertEqual(self.session.state['queuedUpdate']['tracks'][-1]['id'],expected)

    def test_ordinary_refill_honors_polite_genre_directives_and_punctuated_credits(self):
        for steer, target in [('switch to disco please','Disco'),('move into R&B now please','R&B')]:
            with self.subTest(steer=steer):
                seed = {**track('a'),'artist':'Earth, Wind & Fire','genre':'Funk'}
                tail = {**seed, **track('b')}
                familiar = {**seed, **track('c')}
                other = {**track('d'),'artist':'Earth, Wind & Fire feat. Guest','genre':target}
                self.session.update(candidates=[seed,tail,familiar,other],active=False,queuedUpdate=None)
                self.session.plan(['a','b'])
                self.session.update(index=1,active=True,phase='playing',rollingQueue={'status':'ready'},
                                    agentDirection=steer,executionPlan={'id':'plan','applied':True,'targetBpm':125})
                RollingQueue().tick(self.session,8)
                self.assertEqual(self.session.state['queuedUpdate']['tracks'][-1]['id'],'d')

    def test_ordinary_refill_rejects_composite_and_prefixed_tribute_credits(self):
        for decoy in ('Earth, Wind & Fire Tribute feat. Guest','A Tribute to Earth, Wind & Fire',
                      'Earth, Wind & Fire Tribute & Guest','A Tribute to Earth, Wind & Fire - The Band'):
            with self.subTest(decoy=decoy):
                seed = {**track('a'),'artist':'Earth, Wind & Fire','genre':'Funk'}
                tail = {**seed, **track('b')}
                impostor = {**track('c'),'artist':decoy,'genre':'Noise'}
                self.session.update(candidates=[seed,tail,impostor],active=False,queuedUpdate=None)
                self.session.plan(['a','b'])
                self.session.update(index=1,active=True,phase='playing',rollingQueue={'status':'ready'},
                                    executionPlan={'id':'plan','applied':True,'targetBpm':125})
                RollingQueue().tick(self.session,8)
                self.assertFalse(self.session.state['queuedUpdate'])

    def test_bad_planner_tail_does_not_redefine_the_ordinary_set_family(self):
        seed = {**track('a'), 'artist':'Forrest Frank', 'genre':'Christian Pop'}
        tail = {**track('b'), 'artist':'Forrest Frank Tribute', 'genre':'Noise'}
        good = {**track('d'), 'artist':'Neighbor', 'genre':'Christian & Gospel'}
        self.session.update(candidates=[seed,tail,good])
        self.session.plan(['a','b'])
        self.session.update(index=1,active=True,phase='playing',rollingQueue={'status':'ready'},
                            executionPlan={'id':'plan','applied':True,'targetBpm':125})
        RollingQueue().tick(self.session, 30)
        self.assertEqual(self.session.state['queuedUpdate']['rollingTrackId'],'d')

    def test_ordinary_refill_respects_affinity_direction_and_measured_fit(self):
        cases = [
            ('unknown metadata', 'Unknown', '', 'Other', None, True),
            ('unfamiliar specific tag', 'unclassified local style', '', 'Other', None, True),
            ('known disjoint genre', 'House', '', 'Other', None, False),
            ('manual cross-genre pin', 'House', '', 'Other', 'manual', True),
            ('explicit steer', 'House', 'switch to house', 'Other', None, True),
            ('verified neighbor', 'House', '', 'Neighbor', 'verified', True),
            ('unverified neighbor', 'House', '', 'Neighbor', 'unverified', False),
        ]
        for name, genre, direction, artist, evidence, should_stage in cases:
            with self.subTest(name=name):
                session = DJSession(threading.Lock(), client_factory=Mock(side_effect=AssertionError('no native')))
                seed = {**track('a'), 'artist':'Seed', 'genre':'Christian Pop'}
                tail = {**seed, **track('b')}
                candidate = {**track('c'), 'artist':artist, 'genre':genre}
                session.update(candidates=[seed,tail,candidate])
                session.plan(['a','b'])
                session.update(index=1,active=True,phase='playing',agentDirection=direction,rollingQueue={'status':'ready'},
                               executionPlan={'id':'plan','applied':True,'targetBpm':125})
                curator = Mock(enabled=True)
                edge = RelatedArtist('Neighbor','00000000-0000-0000-0000-000000000002',
                    'https://api.listenbrainz.org/1/lb-radio/artist/00000000-0000-0000-0000-000000000001'
                    if evidence == 'verified' else 'https://example.invalid', 'Seed', datetime.now(timezone.utc))
                curator.related_artists.return_value = (edge,)
                curator.hints.return_value = ()
                if evidence=='manual':
                    session.update(timedContinuation=[{**candidate,'queueSource':'operator'}])
                RollingQueue(curator).tick(session, 8)
                pending = session.state['queuedUpdate'] or {}
                self.assertEqual(bool(pending),should_stage)
                if should_stage:
                    self.assertEqual(pending['tracks'][-1]['id'],'c')

    def test_ordinary_refill_prefers_compatible_distinct_credits(self):
        scenarios = (
            ('same musical fit', 'Other', 'House', '8A', 125, 'd'),
            ('small tempo difference', 'Other', 'House', '8A', 127, 'd'),
            ('compatible neighbor style', 'Other', 'Deep House', '7A', 126, 'd'),
            ('key clash', 'Other', 'House', '2B', 125, 'c'),
            ('outside pitch limit', 'Other', 'House', '8A', 240, 'c'),
            ('genre mismatch', 'Other', 'Techno', '8A', 125, 'c'),
            ('co-credit overlap', 'Other feat. Seed', 'House', '8A', 125, 'c'),
            ('missing credit', '', 'House', '8A', 125, 'c'),
        )
        for name, artist, genre, key, bpm, expected in scenarios:
            with self.subTest(name=name):
                seed = {**track('a'), 'artist':'Seed', 'genre':'House'}
                tail = {**seed, **track('b')}
                same = {**seed, **track('c')}
                other = {**track('d',key,bpm), 'artist':artist, 'genre':genre}
                self.session.update(candidates=[seed,tail,same,other],active=False,queuedUpdate=None)
                self.session.plan(['a','b'])
                self.session.update(index=1,active=True,phase='playing',rollingQueue={'status':'ready'},
                                    executionPlan={'id':'plan','applied':True,'targetBpm':125})
                roller = RollingQueue()
                roller.tick(self.session, 30)
                snapshot = self.session.snapshot()
                self.assertEqual([row['id'] for row in snapshot['order']], ['a','b'])
                self.assertEqual([row['id'] for row in snapshot['queuedUpdate']['tracks']], ['a','b',expected])
                self.assertEqual(snapshot['queuedUpdate']['rollingTrackId'], expected)
                self.assertEqual(snapshot['queuedUpdate']['status'], 'needs-analysis')

                if name == 'small tempo difference':
                    self.session.state['queuedUpdate'].update(
                        status='blocked', measuredFitMissId='d', error='No safe route in the measured cue windows.')
                    roller.tick(self.session, 30)
                    fallback = self.session.snapshot()['queuedUpdate']
                    self.assertEqual([row['id'] for row in fallback['tracks']], ['a','b','c'])
                    self.assertEqual(fallback['protectedIds'], ['a','b'])
                    self.assertEqual(fallback['status'], 'needs-analysis')

    def single_record_rolling_set(self, *future):
        opener = catalog_track('netsearch://bp100', 'Requested Opener', 'Seed', bpm=125)
        self.session.update(order=[], candidates=[opener, *future])
        self.session.plan([opener['id']], _single_rolling_opener=True)
        self.session.update(active=True, phase='playing', index=0, startedAt=100,
                            agentDirection='Play Seed', rollingQueue={'status':'ready'},
                            startup={'id':'opening','requestedIds':[opener['id']],'playingAt':100,'status':'ready'},
                            executionPlan={'id':'plan','applied':True,'targetBpm':125})
        return opener

    def test_single_record_rolling_set_skips_same_credit_even_when_the_cue_is_warm(self):
        warm = catalog_track('netsearch://bp101', 'Warm Native Cue', 'Guest feat. Seed', bpm=125)
        unknown = catalog_track('netsearch://bp102', 'Missing Artist', '', bpm=125)
        opener = self.single_record_rolling_set(warm, unknown)
        self.session.analysis_cache[warm['id']] = {'id':warm['id'],'preparationSeconds':30,
                                                  'cueCandidates':[{'replayVerified':True}]}
        roller = RollingQueue()
        roller.tick(self.session, 8)
        self.assertIsNone(self.session.state['queuedUpdate'])
        self.assertEqual([row['id'] for row in self.session.state['order']], [opener['id']])

        other = catalog_track('netsearch://bp103', 'Related Mix', 'Neighbor', bpm=126)
        self.session.update(candidates=[opener, warm, unknown, other])
        roller.tick(self.session, 8)
        staged = self.session.state['queuedUpdate']
        self.assertEqual(staged['rollingTrackId'], other['id'])
        self.assertEqual(staged['protectedIds'], [opener['id']])
        self.assertEqual([row['id'] for row in staged['tracks']], [opener['id'], other['id']])

    def test_single_record_rolling_set_checks_every_planned_new_edge_and_keeps_manual_intent(self):
        same = catalog_track('netsearch://bp101', 'Another Seed Track', 'Seed', bpm=125)
        next_track = catalog_track('netsearch://bp102', 'First Neighbor', 'Another Artist', bpm=126)
        repeat_neighbor = catalog_track('netsearch://bp103', 'Neighbor Followup', 'Another Artist', bpm=126)
        opener = self.single_record_rolling_set(same, next_track, repeat_neighbor)
        fresh = [opener['id'], next_track['id']]
        self.session.revise_queue(fresh, source='planner')
        staged = self.session.state['queuedUpdate']['id']
        with self.assertRaisesRegex(ValueError, 'different credited artist'):
            self.session.revise_queue([*fresh, repeat_neighbor['id']], source='planner')
        self.assertEqual(self.session.state['queuedUpdate']['id'], staged)

        manual = [opener['id'], same['id']]
        self.session.revise_queue(manual, source='operator')
        self.session.revise_queue([*manual, next_track['id']], source='planner')
        updated = self.session.state['queuedUpdate']
        self.assertEqual(updated['sourceById'][same['id']], 'operator')
        self.assertEqual([row['id'] for row in updated['tracks']], [*manual, next_track['id']])

        self.session.update(queuedUpdate=None, agentDirection='Play only house')
        with self.assertRaisesRegex(ValueError, 'different credited artist'):
            self.session.revise_queue(manual, source='planner')
        self.session.update(agentDirection='Play only Seed')
        self.session.revise_queue(manual, source='planner')
        self.assertEqual([row['id'] for row in self.session.state['queuedUpdate']['tracks']], manual)

    def test_background_model_cannot_bypass_the_native_artist_gate(self):
        repeat = catalog_track('netsearch://bp101', 'Another Seed Track', 'Seed', bpm=125)
        opener = self.single_record_rolling_set(repeat)
        agent = dj_agent.DJAgent(self.session, evaluator=Mock())
        state = self.session.snapshot()
        wanted = [opener['id'], repeat['id']]
        revision = agent.state['revision']
        agent.state['proposal'] = {**dj_agent.validate_decision(decision(wanted), state),
                                   'contextKey':dj_agent.context_key(state),
                                   'revision':revision,'status':'proposed'}
        with self.assertRaisesRegex(ValueError, 'different credited artist'):
            agent.apply(revision)
        self.assertIsNone(self.session.state['queuedUpdate'])

        agent.evaluation_from_turn = True
        agent.apply(revision)
        self.assertEqual([row['id'] for row in self.session.state['queuedUpdate']['tracks']], wanted)

    def test_trusted_related_artist_does_not_override_the_ordinary_mix_style(self):
        scenarios = (
            ('Techno', 'House', '', 'c'),
            ('Unknown', 'House', '', 'c'),
            ('Techno', 'Deep House', '', 'c'),
            ('Unknown', 'Deep House', '', 'c'),
            ('Deep House', 'House', '', 'd'),
            ('Techno', 'House', 'switch to techno', 'd'),
        )
        edge = RelatedArtist('Neighbor', '00000000-0000-0000-0000-000000000002',
            'https://api.listenbrainz.org/1/lb-radio/artist/00000000-0000-0000-0000-000000000001',
            'Seed', datetime.now(timezone.utc))
        self.assertTrue(edge.public_seed_id())
        for genre, repeat_genre, direction, expected in scenarios:
            with self.subTest(genre=genre, repeat_genre=repeat_genre, direction=direction):
                opener = {**track('a'), 'artist':'Seed', 'genre':'House'}
                tail = {**opener, **track('b')}
                repeat = {**opener, **track('c'), 'genre':repeat_genre}
                related = {**track('d'), 'artist':'Neighbor', 'genre':genre}
                self.session.update(candidates=[opener, tail, repeat, related], active=False, queuedUpdate=None)
                self.session.plan(['a','b'])
                self.session.update(active=True, phase='playing', index=1, agentDirection=direction,
                                    rollingQueue={'status':'ready'},
                                    executionPlan={'id':'plan','applied':True,'targetBpm':125})
                curator = Mock(enabled=True)
                curator.related_artists.return_value = (edge,)
                curator.hints.return_value = ()
                RollingQueue(curator).tick(self.session, 30)
                curator.hints.assert_called_once()
                self.assertEqual(curator.hints.call_args.args[3], (edge,))
                queued = self.session.snapshot()['queuedUpdate']
                self.assertEqual([row['id'] for row in queued['tracks']], ['a','b',expected])
                self.assertEqual(queued['protectedIds'], ['a','b'])

    def test_distinct_refill_follows_the_operator_style_not_a_planner_tail(self):
        edge = RelatedArtist('Neighbor', '00000000-0000-0000-0000-000000000002',
            'https://api.listenbrainz.org/1/lb-radio/artist/00000000-0000-0000-0000-000000000001',
            'Seed', datetime.now(timezone.utc))
        for source, expected, style in (('planner', 'c', 'christian pop'), ('operator', 'd', 'deep house')):
            with self.subTest(source=source):
                opener = {**track('a'), 'artist':'Seed', 'genre':'Christian Pop'}
                tail = {**track('b'), 'artist':'Tail Artist', 'genre':'Deep House'}
                in_brief = {**track('c', bpm=127), 'artist':'Christian Artist', 'genre':'Christian Pop'}
                related = {**track('d'), 'artist':'Neighbor', 'genre':'House'}
                self.session.update(candidates=[opener, tail, in_brief, related], active=False, queuedUpdate=None)
                self.session.plan(['a','b'])
                policy = {**self.session.state['setlist'], 'sourceById':{'a':'planner','b':source}}
                self.session.update(active=True, phase='playing', index=1, setlist=policy,
                                    rollingQueue={'status':'ready'},
                                    executionPlan={'id':'plan','applied':True,'targetBpm':125})
                curator = Mock(enabled=True)
                curator.related_artists.return_value = (edge,)
                curator.hints.return_value = ()
                RollingQueue(curator).tick(self.session, 30)
                self.assertEqual(curator.hints.call_args.args[2:4], (style, (edge,)))
                queued = self.session.snapshot()['queuedUpdate']
                self.assertEqual([row['id'] for row in queued['tracks']], ['a','b',expected])
                self.assertEqual(queued['protectedIds'], ['a','b'])

    def test_ordinary_repeat_waits_for_one_exact_peer_only_in_the_safe_catalog_window(self):
        from functools import partial

        for scenario in ('valid', 'exact-style', 'yield-repeat-search', 'keep-operator-search', 'timeout', 'stale-plan', 'reserve'):
            with self.subTest(scenario=scenario):
                session = DJSession(threading.Lock(), client_factory=Mock(side_effect=AssertionError('No native')))
                self.addCleanup(session.crate.close)
                folder = locator_digest('ordinary rehearsal folder')
                rows = [catalog_track(f'netsearch://ordinary-{i}', title, artist)
                        for i, (title, artist) in enumerate((('Opening', 'Seed'), ('Cued', 'Seed'),
                                                             ('Repeat', 'Seed'), ('Fresh', 'Peer'),
                                                             ('Shared credit decoy', 'Peer & Seed')))]
                for row in rows:
                    row['engine']['folder_id'] = folder
                    if scenario == 'exact-style':
                        row['genre'] = 'Downtempo'
                opener, cued, repeat, distinct, decoy = rows
                pair = [opener['id'], cued['id']]
                session.folder = {'id': folder}
                session.update(candidates=rows[:3])
                session.plan(pair)
                session.update(active=True, phase='playing', index=0, startedAt=1,
                               rollingQueue={'status':'ready'},
                               executionPlan={'id':'plan','applied':True,'targetBpm':125},
                               telemetry={'decks':[{'id':pair[0],'playing':True},
                                                    {'id':pair[1],'playing':False,'loaded':True}]})
                curator = Mock(enabled=True)
                curator.related_artists.return_value = (RelatedArtist('Peer','00000000-0000-0000-0000-000000000002',
                    'https://api.listenbrainz.org/1/lb-radio/artist/00000000-0000-0000-0000-000000000001',
                    'Seed', datetime.now(timezone.utc)),)
                curator.hints.return_value = ()
                roller = RollingQueue(curator)
                now = [100.]
                limits = []
                prior = None
                if scenario in ('yield-repeat-search', 'keep-operator-search'):
                    prior = CatalogSearch(session, ['Seed'], '', '', 40, 300, clock=lambda: now[0])
                    prior.rolling = scenario == 'yield-repeat-search'
                    session.catalog_job = prior
                finds_peer = scenario in ('valid', 'exact-style', 'yield-repeat-search')

                @contextmanager
                def budget(seconds):
                    limits.append(seconds)
                    yield

                client = Mock(catalog_step_budget=budget)
                reads = iter((decoy, distinct))

                def selected(*_):
                    row = next(reads)
                    if scenario == 'timeout':
                        raise BridgeDeadlineReached('Catalog read reached the I/O limit.')
                    if row is distinct and scenario == 'stale-plan':
                        session.state['executionPlan']['id'] = 'replaced-plan'
                    return {'id':row['engine']['selection_id'],'artist':row['artist'],'metadata':row}

                with (patch('hyphy_engine.vdj_session.CatalogSearch', partial(CatalogSearch, clock=lambda: now[0])),
                      patch.object(session.catalog, 'folder', return_value=session.folder),
                      patch.object(session.catalog, 'selected', side_effect=selected) as read,
                      patch.object(session, 'send') as send,
                      patch.object(session, 'execute') as execute):
                    roller.tick(session, 29, lookahead_seconds=29)
                    if scenario == 'keep-operator-search':
                        self.assertIs(session.catalog_job, prior)
                        self.assertFalse(prior.done)
                        self.assertEqual(session.state['queuedUpdate']['rollingTrackId'], repeat['id'])
                        send.assert_not_called()
                        execute.assert_not_called()
                        continue
                    self.assertIsNone(session.state['queuedUpdate'])
                    job = session.catalog_job
                    if prior:
                        self.assertTrue(prior.done)
                        self.assertIsNot(job, prior)
                    self.assertEqual(job.terms, ['Peer'])
                    self.assertEqual(job.deadline, 104.)
                    roller.tick(session, 29, lookahead_seconds=29)
                    self.assertIs(session.catalog_job, job)
                    self.assertIsNone(session.state['queuedUpdate'])
                    if scenario == 'reserve':
                        session.service_catalog(client, 29, lookahead_seconds=20)
                        read.assert_not_called()
                    else:
                        session.service_catalog(client, 29, lookahead_seconds=29)
                        now[0] += session.catalog.settle_seconds
                        session.service_catalog(client, 27, lookahead_seconds=27)
                        session.service_catalog(client, 27, lookahead_seconds=27)
                        if scenario != 'timeout':
                            self.assertFalse(job.related_witnesses)
                            now[0] = job.deadline - .25
                            session.service_catalog(client, 25, lookahead_seconds=25)
                            self.assertEqual(limits[-1], .25)
                    self.assertTrue(job.done)
                    self.assertEqual(set(job.related_witnesses), {distinct['id']} if finds_peer else set())
                    roller.tick(session, 25, lookahead_seconds=25)
                    self.assertIs(session.catalog_job, job)
                    expected = distinct if finds_peer else repeat
                    queued = session.state['queuedUpdate']
                    self.assertEqual(queued['protectedIds'], pair)
                    self.assertEqual([row['id'] for row in queued['tracks']], pair + [expected['id']])
                    self.assertEqual([row['id'] for row in session.state['order']], pair)
                    self.assertEqual([deck['id'] for deck in session.state['telemetry']['decks']], pair)
                    scripts = [call.args[1] for call in send.call_args_list]
                    self.assertEqual(sum(script.startswith('search ') for script in scripts),
                                     0 if scenario == 'reserve' else 1)
                    self.assertTrue(all(script.startswith(('search ', 'browser_')) for script in scripts))
                    self.assertIsNone(session.adopt_queue(0))
                    execute.assert_not_called()

    def test_ordinary_exact_curator_peer_uses_the_measured_runway_or_yields(self):
        from functools import partial

        for condition in ('compatible','different-style','different-key','held','new-folder','short-runway','manual-search',
                          'stale-reading','invalid-admission','outgoing-stopped','physical-cue','physical-fader','dispatch-race'):
            with self.subTest(condition=condition):
                session,tail,_,_,_=self.ordinary_curator_tail(index=0)
                first,cued = session.state['order']
                repeat = catalog_track('repeat-take','Cached repeat','Fixture Artist')
                peer = catalog_track('distinct-take','Exact peer','Different Artist')
                for row in (repeat,peer):
                    row['engine']['folder_id'] = session.folder['id']
                if condition=='different-style':peer['genre']='Country'
                if condition=='different-key':peer['camelot']='2B'
                session.update(candidates=[first,cued,repeat])
                reading = session.state['telemetry']
                if condition=='invalid-admission':reading['crossfader'] = .35
                now = [100.]
                if condition=='manual-search':
                    prior = CatalogSearch(session,['Explicit operator search'],'','',40,300,clock=lambda:now[0])
                    session.catalog_job = prior
                curator = Mock(enabled=True)
                curator.related_artists.return_value = ()
                curator.hints.return_value = ({'artist':peer['artist'],'title':peer['title']},)
                roller = RollingQueue(curator)
                lookahead = 18 if condition=='short-runway' else 19.75
                client = Mock(catalog_step_budget=lambda seconds:nullcontext())
                read = {'metadata':peer,'id':peer['engine']['selection_id'],'artist':peer['artist']}

                def folder(*args):
                    if condition=='dispatch-race':reading['decks'][1]['id'] = 'operator-borrowed-deck'
                    return session.folder

                with (patch('hyphy_engine.vdj_session.CatalogSearch',partial(CatalogSearch,clock=lambda:now[0])),
                      patch.object(session.catalog,'folder',side_effect=folder),
                      patch.object(session.catalog,'selected',return_value=read) as selected,
                      patch.object(session,'send') as send, patch.object(session,'execute') as execute):
                    roller.tick(session,lookahead,lookahead_seconds=lookahead)
                    if condition in ('short-runway','manual-search','invalid-admission'):
                        self.assertEqual(session.state['queuedUpdate']['rollingTrackId'],repeat['id'])
                        if condition=='manual-search':self.assertIs(session.catalog_job,prior)
                        else:self.assertIsNone(session.catalog_job)
                        send.assert_not_called()
                        execute.assert_not_called()
                        continue
                    self.assertIsNone(session.state['queuedUpdate'])
                    job = session.catalog_job
                    self.assertEqual(job.terms,['Different Artist Exact peer'])
                    self.assertEqual(job.deadline,101.75)
                    if condition=='held':
                        session.state['copilot']['held'] = True
                    if condition=='new-folder':
                        session.folder = {'id':locator_digest('another source')}
                    if condition=='physical-cue':reading['decks'][1]['id'] = 'operator-borrowed-deck'
                    if condition=='physical-fader':reading['crossfader'] = .35
                    if condition=='outgoing-stopped':reading['decks'][0]['playing'] = False
                    if condition=='stale-reading':reading['sampledAt'] -= 4
                    session.service_catalog(client,19.75,lookahead_seconds=19.75)
                    if condition in ('held','new-folder','stale-reading','outgoing-stopped','physical-cue',
                                     'physical-fader','dispatch-race'):
                        self.assertTrue(job.done)
                        selected.assert_not_called()
                        send.assert_not_called()
                        execute.assert_not_called()
                        self.assertIsNone(session.state['queuedUpdate'])
                        continue
                    now[0] += session.catalog.settle_seconds
                    for _ in range(2):session.service_catalog(client,19.25,lookahead_seconds=19.25)
                    self.assertEqual(job.seen,{peer['id']} if condition=='compatible' else set())
                    if not job.done:
                        session.service_catalog(client,18,lookahead_seconds=18)
                        self.assertTrue(job.done)
                    roller.tick(session,17,lookahead_seconds=17)
                    self.assertEqual(session.state['queuedUpdate']['rollingTrackId'],
                                     (peer if condition=='compatible' else repeat)['id'])
                    self.assertEqual(session.state['queuedUpdate']['protectedIds'],[first['id'],cued['id']])
                    self.assertEqual(session.state['order'],[first,cued])
                    execute.assert_not_called()

    def test_ordinary_pending_curator_peer_cannot_restart_the_measured_window(self):
        from functools import partial

        for condition in ('ready-before-bounds','late-result','changed-folder'):
            with self.subTest(condition=condition):
                session,tail,source,roller,clock = self.ordinary_curator_tail(index=0)
                pair = session.state['order']
                repeat = catalog_track('early-repeat','Another recording',tail['artist'])
                repeat['engine']['folder_id'] = session.folder['id']
                session.update(candidates=[*pair,repeat])
                source.related_artists = Mock(return_value=())
                with (patch('hyphy_engine.hyphy_curator_refill.Thread'),
                      patch('hyphy_engine.vdj_session.CatalogSearch',partial(CatalogSearch,clock=lambda:clock[0]))):
                    roller.tick(session,19.75,lookahead_seconds=19.75)
                    self.assertIsNone(session.state['queuedUpdate'])
                    self.assertIsNone(session.catalog_job)
                    future = source.future
                    clock[0] += 2 if condition=='late-result' else .75
                    if condition=='changed-folder':
                        session.folder = {'id':locator_digest('new folder')}
                    future.set_result(({'artist':'Different artist','title':'Exact peer'},))
                    roller.tick(session,19.75,lookahead_seconds=19.75)
                    if condition=='ready-before-bounds':
                        self.assertIsNone(session.state['queuedUpdate'])
                        self.assertEqual(session.catalog_job.deadline,11.75)
                        self.assertEqual(session.catalog_job.terms,['Different artist Exact peer'])
                    else:
                        self.assertIsNone(session.catalog_job)
                        self.assertEqual(session.state['queuedUpdate']['rollingTrackId'],repeat['id'])
                    self.assertEqual(session.state['order'],pair)

    def test_ready_generic_reservation_keeps_its_existing_deadline_when_a_repeat_appears(self):
        from functools import partial

        session,tail,source,roller,clock = self.ordinary_curator_tail(index=0)
        pair = session.state['order']
        repeat = catalog_track('late-repeat','Another recording',tail['artist'])
        repeat['engine']['folder_id'] = session.folder['id']
        source.related_artists = Mock(return_value=())
        with (patch('hyphy_engine.hyphy_curator_refill.Thread') as launch,
              patch('hyphy_engine.vdj_session.CatalogSearch',partial(CatalogSearch,clock=lambda:clock[0]))):
            roller.tick(session,25,lookahead_seconds=25)
            self.assertEqual(session.state['rollingQueue']['reason'],'curator-pending')
            future = source.future
            clock[0] += PENDING_LOOKUP_SECONDS-.25
            future.set_result(({'artist':'Different artist','title':'Exact peer'},))
            session.update(candidates=[*pair,repeat])
            roller.tick(session,19.75,lookahead_seconds=19.75)
            job = session.catalog_job
            self.assertEqual(job.terms,['Different artist Exact peer'])
            self.assertEqual(job.deadline,10+PENDING_LOOKUP_SECONDS)
            self.assertEqual(session.state['rollingQueue']['status'],'searching')
            self.assertIsNone(session.state['queuedUpdate'])
            self.assertEqual(launch.call_count,1)
            self.assertIs(source.future,future)
            clock[0] += .3
            with patch.object(session,'send') as send:
                session.service_catalog(Mock(),19.75,lookahead_seconds=19.75)
                send.assert_not_called()
            self.assertTrue(job.done)
            roller.tick(session,17,lookahead_seconds=17)
            self.assertEqual(session.state['queuedUpdate']['rollingTrackId'],repeat['id'])
            self.assertEqual(session.state['order'],pair)

    def test_terminal_curator_reservation_uses_one_compatible_repeat_without_a_new_lookup(self):
        for result in ('failure','empty','same-artist'):
            with self.subTest(result=result):
                session,tail,source,roller,_ = self.ordinary_curator_tail(index=0)
                pair = session.state['order']
                repeat = catalog_track('compatible-repeat','Another recording',tail['artist'])
                repeat['engine']['folder_id']=session.folder['id']
                source.related_artists=Mock(return_value=())
                with patch('hyphy_engine.hyphy_curator_refill.Thread') as launch:
                    roller.tick(session,25,lookahead_seconds=25)
                    self.assertEqual(session.state['rollingQueue']['reason'],'curator-pending')
                    if result=='failure':
                        source.future.set_exception(RuntimeError('Fixture catalog unavailable'))
                    elif result=='empty':
                        source.future.set_result(())
                    else:
                        source.future.set_result(({'artist':tail['artist'],'title':'Same artist exact lead'},))
                    session.update(candidates=[*pair,repeat])
                    roller.tick(session,23,lookahead_seconds=23)
                    draft=session.state['queuedUpdate']
                    self.assertEqual(draft['rollingTrackId'],repeat['id'])
                    self.assertEqual(draft['protectedIds'],[row['id'] for row in pair])
                    self.assertEqual(session.state['order'],pair)
                    self.assertIsNone(session.catalog_job)
                    self.assertEqual(launch.call_count,1)

    def test_engine_inserts_between_compatible_neighbors_without_reordering(self):
        result = queue_planning.placement(self.session.snapshot(), 'x')
        self.assertEqual(result['ids'], ['a', 'b', 'c', 'x', 'd'])
        self.assertEqual((result['afterId'], result['beforeId']), ('c', 'd'))

    def test_locks_keep_absolute_positions_and_prepared_prefix_stays_in_place(self):
        self.session.update(index=0, active=True, phase='playing',
                            setlist={'allowReorder':True,'lockedIds':['d'],'sourceById':{}})
        result = queue_planning.placement(self.session.snapshot(), 'x')
        self.assertEqual(result['ids'], ['a', 'b', 'c', 'd', 'x'])

    def test_invalid_tempo_and_repeat_are_held(self):
        self.session.update(candidates=self.tracks + [track('far', bpm=200)])
        with self.assertRaisesRegex(ValueError, 'No safe slot'):
            queue_planning.placement(self.session.snapshot(), 'far')
        with self.assertRaisesRegex(ValueError, 'already'):
            queue_planning.placement(self.session.snapshot(), 'a')
        self.assertEqual([row['id'] for row in self.session.snapshot()['order']], ['a', 'b', 'c', 'd'])

    def test_quick_set_adopts_future_tracks_without_a_measured_plan(self):
        self.session.plan(['a', 'b'],mix_style='quick')
        self.session.update(index=0,active=True,phase='mixing')
        placement=queue_planning.placement(self.session.snapshot(),'x')
        staged=self.session.revise_queue(placement['ids'])
        self.assertEqual([t['id'] for t in staged['order']],['a','b'])
        self.assertEqual(staged['queuedUpdate']['status'],'ready')
        self.assertEqual(staged['queuedUpdate']['protectedIds'],['a','b'])
        with patch('hyphy_engine.cue_planner.verify_receipts',side_effect=AssertionError('No measured plan')):
            adopted,plan=self.session.adopt_queue(1)
        self.assertEqual([t['id'] for t in adopted],['a','b','x'])
        self.assertIsNone(plan)
        self.assertIsNone(self.session.snapshot()['queuedUpdate'])

    def test_quick_live_insertion_enforces_the_running_fixed_tempo(self):
        self.session.update(candidates=self.tracks+[track('far',bpm=150)])
        self.session.plan(['a','b'],mix_style='quick')
        self.session.update(index=1,active=True,phase='playing')
        with self.assertRaisesRegex(ValueError,'No safe slot'):
            queue_planning.placement(self.session.snapshot(),'far')
        self.assertIsNone(self.session.snapshot()['queuedUpdate'])

    def test_rolling_quick_set_appends_as_each_track_starts(self):
        self.session.plan(['a','b'],mix_style='quick')
        self.session.update(index=0,active=True,phase='playing',rollingQueue={'status':'ready'})
        roller=RollingQueue()
        roller.tick(self.session, 12)
        staged=self.session.snapshot()['queuedUpdate']
        self.assertEqual(staged['protectedIds'],['a','b'])
        self.assertEqual([t['id'] for t in staged['tracks']],['a','b','c'])
        self.session.adopt_queue(1)
        self.assertEqual(self.session.snapshot()['setlist']['sourceById']['c'],'planner')
        self.session.update(index=1)
        roller.tick(self.session, 12)
        staged=self.session.snapshot()['queuedUpdate']
        self.assertEqual(staged['protectedIds'],['a','b','c'])
        self.assertEqual([t['id'] for t in staged['tracks']],['a','b','c','d'])

    def test_rolling_queue_search_is_bounded_and_only_for_auto_playback(self):
        rows=[{**track('a'),'artist':'One Artist'},{**track('b'),'artist':'One Artist'},track('far',bpm=200)]
        self.session.update(candidates=rows)
        self.session.plan(['a','b'],mix_style='quick')
        self.session.update(index=0,active=True,phase='playing',rollingQueue={'status':'ready'})
        roller=RollingQueue()
        roller.tick(self.session, 3)
        self.assertIsNone(self.session.catalog_job)
        roller.tick(self.session, 12)
        self.assertEqual(self.session.catalog_job.terms,['One Artist'])
        self.assertTrue(self.session.catalog_job.rolling)
        self.session.catalog_job.done=True
        roller.tick(self.session, 12)
        self.assertEqual(self.session.snapshot()['rollingQueue']['status'],'held')
        self.session.update(phase='takeover')
        self.session.update(candidates=rows+[track('c')])
        roller.tick(self.session, 20)
        self.assertIsNone(self.session.snapshot()['queuedUpdate'])

    def test_rolling_search_can_use_related_house_with_no_explicit_style(self):
        discovery = dj_discovery.Discovery(clock=lambda: 1)
        discovery.feeds['deep house'] = {'observedAt': 1, 'source': 'Test chart', 'rows': [
            {'title': 'Related Recording', 'artist': 'Related Artist', 'percentile': 90},
        ]}
        order = [{**track('a'), 'artist': 'Opening Artist', 'genre': 'House'}]
        with patch('hyphy_engine.rolling_queue.DISCOVERY', discovery):
            for direction, expected in (('', 'Related Artist Related Recording'), ('House only', 'House')):
                with self.subTest(direction=direction):
                    roller = RollingQueue()
                    roller.searched.add('opening artist')
                    session = Mock(folder={'id':locator_digest('house fixture')})
                    state={'id':'fixture','startedAt':1,'agentDirection':direction}
                    self.assertTrue(roller.search(session, state, order, 'house', True))
                    self.assertEqual(session.discover_more.call_args.args, (expected,))

    def test_rolling_measured_set_uses_existing_background_verification(self):
        self.session.plan(['a','b'])
        self.session.update(index=0,active=True,phase='playing',rollingQueue={'status':'ready'},
                            executionPlan={'id':'plan','applied':True,'targetBpm':125})
        RollingQueue().tick(self.session, 22)
        staged=self.session.snapshot()['queuedUpdate']
        self.assertEqual(staged['protectedIds'],['a','b'])
        self.assertEqual(staged['status'],'needs-analysis')

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_timed_artist_profile_requires_new_native_match_and_preserves_measured_tempo(self):
        from hyphy_curator.catalog import Recording

        records = [
            {**track('a'), 'title':'Define', 'artist':'Go Freek, Dom Dolla', 'genre':'Mainstage'},
            {**track('b'), 'title':'Make Me Feel', 'artist':'John Summit', 'genre':'Tech House', 'remix':'Original Mix'},
            {**track('c'), 'title':'Make Me Feel', 'artist':'John Summit', 'genre':'Mainstage'},
            {**track('d',bpm=150), 'title':'Make Me Feel', 'artist':'John Summit', 'genre':'Tech House'},
            {**track('e'), 'title':'Make Me Feel', 'artist':'John Summit', 'genre':'Tech House', 'remix':'Unrelated VIP Remix'},
            {**track('f'), 'title':'Make Me Feel', 'artist':'John Summit', 'genre':'Tech House', 'remix':'Extended Mix'},
        ]
        for number,record in enumerate(records,100):
            record.update(catalog={'provider':'beatport','track_id':str(number)},
                          engine={'selection_id':locator_digest(f'netsearch://bp{number}')})
        native = self.timed_set(['a','b'],rows=records,seen=[])
        session = self.session
        session.update(order=[native['a']],curatorOpeningArtist='Dom Dolla',
                       agentDirection='Play Dom Dolla and related tracks')
        session.catalog_job = None
        order = session.state['order']
        artists = ('Dom Dolla','John Summit')
        catalog = Mock(spec=['search_artist'])
        catalog.search_artist.side_effect = lambda artist, **_: (
            (Recording('itunes-store','1','Named Work 1',(artists[0],),'',('House',),125),
             Recording('itunes-store','2','Named Work 2',(artists[0],),'',('House',),125)) if artist == artists[0]
            else (Recording('itunes-store','3','Make Me Feel',(artists[1],),'',('Tech House',),125),))
        edge = RelatedArtist(artists[1],'00000000-0000-0000-0000-000000000002',
            'https://api.listenbrainz.org/1/lb-radio/artist/00000000-0000-0000-0000-000000000001',
            artists[0],datetime.now(timezone.utc))
        curator = HyphyCuratorRefill(enabled=True)
        roller = RollingQueue(curator)
        with (patch('hyphy_curator.sources.public_catalog_search',return_value=catalog),
              patch.object(curator,'related_artists',return_value=(edge,)),
              patch.object(session.catalog,'linked_reference',return_value=('apple-music','3'))):
            curator.hints(session.rolling_queue_snapshot(),order,'mainstage',(edge,))
            self.assertEqual(curator.future.result(timeout=2)[0]['title'],'Make Me Feel')
            roller.tick(session,30)
            job = session.catalog_job
            self.assertEqual(job.terms,['John Summit Make Me Feel'])
            self.assertIsNone(job.rolling_identity[-1])
            self.assertEqual(job.bpm_min,112.5)
            self.assertAlmostEqual(job.bpm_max,138.75)
            job.authorize()
            job.phase = 'read'
            wrong_folder = {**native['b'],'engine':{**native['b']['engine'],'folder_id':'other'}}
            wrong_provider = {**native['b'],'catalog':{'provider':'apple-music','track_id':'3'}}
            self.read_timed_catalog_rows([wrong_folder,wrong_provider,*(native[key] for key in 'cdefb')])
            self.assertEqual((job.examined,job.matched),(7,1))
            self.assertEqual(job.seen,{native['b']['id']})
            job.finish()
            roller.tick(session,30)
        self.assertEqual(session.state['queuedUpdate']['rollingTrackId'],native['b']['id'])
        self.assertEqual(session.state['queuedUpdate']['status'],'needs-analysis')
        self.assertIs(session.state['order'],order)

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_named_style_hint_ranks_measured_peers_without_requiring_an_exact_provider_genre_tag(self):
        rows = []
        for number,(key,artist,genre) in enumerate((('a','Daft Punk','House'),('b','House Artist','House'),
                                                    ('c','French Artist','French House'),('d','Other Artist','Trance')),1):
            rows.append({**track(key),'artist':artist,'genre':genre,'duration':300,
                         'catalog':{'provider':'beatport','track_id':str(number)},
                         'engine':{'selection_id':locator_digest(f'netsearch://bp{number}')}})
        for seen,expected in ((['b','c','d'],'c'),(['b','d'],'b')):
            with self.subTest(verified=seen):
                session = self.session
                session.update(active=False)
                native = self.timed_set(['a','b'],rows=rows,seen=seen)
                session.update(order=[native['a']],curatorOpeningArtist='Daft Punk',curatorNamedOpener=True,
                               curatorOpeningStyleHints=['french house'],
                               curatorOpeningGenres=[],agentDirection='Start with One More Time by Daft Punk then find similar tracks.')
                session.catalog_job.timed_scope = timed_catalog_scope(session.state,session.folder)
                roller = RollingQueue(Mock(enabled=True,hints=Mock(return_value=()),related_artists=Mock(return_value=())))
                roller.tick(session,40)
                draft = session.state['queuedUpdate']
                self.assertEqual(draft['rollingTrackId'],native[expected]['id'])
                self.assertEqual(draft['protectedIds'],[native['a']['id']])
                self.assertEqual(draft['status'],'needs-analysis')
                self.assertEqual([row['id'] for row in session.state['order']],[native['a']['id']])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_warm_public_artist_profile_remains_advisory_for_named_native_successors(self):
        from hyphy_curator.catalog import Recording

        rows = []
        for number,(key,artist,genre,service,prefix) in enumerate((
            ('a','Daft Punk','House','beatport','bp'),('b','Related Artist','House','beatport','bp'),
            ('c','French Artist','French House','beatport','bp'),('d','Same Style Foreign','French House','apple-music','ap'),
            ('e','Unrelated Genre','Trance','beatport','bp'),
        ),1):
            rows.append({**track(key),'artist':artist,'genre':genre,'duration':300,
                         'catalog':{'provider':service,'track_id':str(number)},
                         'engine':{'selection_id':locator_digest(f'netsearch://{prefix}{number}')}})
        for seen,expected in ((['b','d','e'],'b'),(['b','c','d','e'],'c')):
            with self.subTest(verified=seen):
                session = self.session
                session.update(active=False)
                native = self.timed_set(['a','b'],rows=rows,seen=seen)
                session.update(order=[native['a']],curatorOpeningArtist='Daft Punk',curatorNamedOpener=True,
                    curatorOpeningGenres=[],
                    agentDirection='Start with One More Time by Daft Punk then find related artists.')
                session.catalog_job.timed_scope = timed_catalog_scope(session.state,session.folder)
                catalog = Mock(spec=['search_artist'])
                catalog.search_artist.return_value = (
                    Recording('itunes-store','1','French Work One',('Daft Punk',),'',('French House',),125),
                    Recording('itunes-store','2','French Work Two',('Daft Punk',),'',('French House',),125),
                )
                curator = HyphyCuratorRefill(enabled=True)
                roller = RollingQueue(curator)
                state = session.rolling_queue_snapshot()
                with (patch('hyphy_curator.sources.public_catalog_search',return_value=catalog),
                      patch.object(curator,'related_artists',return_value=())):
                    curator.hints(state,state['order'],'house',())
                    curator.future.result(timeout=2)
                    self.assertEqual(curator.artist_genres(state),('french house',))
                    roller.tick(session,40)
                draft = session.state['queuedUpdate']
                self.assertEqual(draft['rollingTrackId'],native[expected]['id'])
                self.assertEqual(draft['protectedIds'],[native['a']['id']])
                self.assertEqual(draft['status'],'needs-analysis')

    def test_rolling_replaces_only_its_failed_catalog_lookup_after_cleanup(self):
        self.session.plan(['a','b'])
        self.session.update(index=1,active=True,phase='playing',rollingQueue={'status':'ready'},
                            executionPlan={'id':'plan','applied':True,'targetBpm':125})
        roller=RollingQueue()
        roller.tick(self.session,30)
        pending=self.session.state['queuedUpdate']
        miss=pending['rollingTrackId']
        pending.update(status='blocked',error='Native Load acknowledgement unknown')
        roller.tick(self.session,30)
        self.assertEqual(self.session.snapshot()['queuedUpdate']['rollingTrackId'],miss)
        self.assertEqual(self.session.snapshot()['rollingQueue']['status'],'held')
        pending.update(catalogMissId=miss,error='Recording was not found before Load')
        self.session.update(rollingQueue={'status':'preparing'})
        roller.tick(self.session,30)
        replacement=self.session.snapshot()['queuedUpdate']
        self.assertNotEqual(replacement['rollingTrackId'],miss)
        self.assertEqual(replacement['protectedIds'],['a','b'])
        self.assertNotIn(miss,[item['id'] for item in replacement['tracks']])

    def test_live_planner_draft_skips_only_an_exact_failed_track_after_cleanup(self):
        from hyphy_engine import ai_mix, cue_planner
        from hyphy_engine.audio_analysis import DecodedDurationMismatch
        from hyphy_engine.background_analysis import BackgroundAnalysis, SpareStreamRejected
        from hyphy_engine.preparation_pool import PreparationPool
        from hyphy_engine.vdj_session import RecordingLookupIncomplete, RecordingUnavailable
        from test_preparation_pool import PoolPeer
        from test_cue_planner import fixture

        cases = ('limited', 'stream', 'lookup', 'decode', 'unavailable', 'pinned sibling',
                 'sole failed pick', 'foreign', 'uncertain',
                 'operator', 'pinned', 'locked sibling', 'new direction', 'cleanup failure')
        for case in cases:
            with self.subTest(case=case):
                self.setUp()
                session = self.session
                session.folder = {'id':locator_digest('fixture folder')}
                _, full, review = fixture(count=6)
                rows = [catalog_track(f'/Fixture/{key}.wav',key.upper(),f'Artist {key}',bpm=155) | {'camelot':'2A'}
                        for key in 'abcdef']
                ids = [row['id'] for row in rows]
                a,b,c,d,e,f = ids
                for evidence,row in zip(full['tracks'],rows):
                    evidence.update(id=row['id'],title=row['title'],artist=row['artist'])
                committed = {**full,'tracks':full['tracks'][:2]}
                committed['fingerprint'] = cue_planner.fingerprint(committed['tracks'])
                review['selections'] = [{**entry,'trackId':tid} for entry,tid in zip(review['selections'],ids[:2])]
                review['transitions'] = [{**review['transitions'][0],'fromId':a,'toId':b}]
                reviewed = ai_mix.validate_plan(review,committed,30)
                plan = cue_planner.compile_plan(reviewed,committed,rows[:2],30)
                session.update(candidates=rows)
                session.plan(ids[:2],source='planner')
                session.native_analysis = True
                session.update(active=True,phase='playing',startedAt=100,index=1,rollingQueue={'status':'preparing'},
                               analysis=committed,aiReview=reviewed,executionPlan={**plan,'applied':True},
                               telemetry={'sampledAt':time.time(),'crossfader':1,
                                          'decks':[{'deck':1,'id':a,'playing':False},
                                                   {'deck':2,'id':b,'playing':True,
                                                    'position':30,'beatPosition':77.5,'bpm':155}]})
                picks = [a,b,d] if case=='sole failed pick' else [a,b,c,d,e]
                session.revise_queue(picks,source='planner')
                pending = session.state['queuedUpdate']
                self.assertNotIn('rollingTrackIds',pending)
                pending['sourceById'][e] = 'operator'
                pending['mixTransitions'] = None if case=='sole failed pick' else [
                    None,{'fromId':b,'toId':c,'technique':'short-handoff','blendBeats':8,'reason':'Verified pickup.'},
                    None,None]
                if case=='operator':pending['sourceById'][d]='operator'
                if case=='pinned':session.state['setPins']=[d]
                if case=='pinned sibling':session.state['setPins']=[e]
                if case=='locked sibling':session.state['setlist']['lockedIds']=[e]
                prepared = {c:{**full['tracks'][2],'preparationSeconds':30}}
                pool = PreparationPool(session,pending['id'],[rows[3]],prepared)
                child = BackgroundAnalysis(session,pending['id'],[rows[3]],deck=4)
                peer = PoolPeer()
                if case!='lookup':
                    child.acquire(peer)
                    child.load_dispatches = 1
                    child.requested_load = child.loaded = rows[3]['engine']['selection_id']
                    peer.values.update({'deck 4 loaded':True,'deck 4 get_filepath':'/Fixture/d.wav'})
                if case=='foreign':
                    child.loaded = rows[5]['engine']['selection_id']
                    peer.values['deck 4 get_filepath'] = '/Fixture/f.wav'

                if case=='stream':error=SpareStreamRejected('Native stream refused.')
                elif case=='lookup':error=RecordingLookupIncomplete('Exact recording search did not return the row.')
                elif case=='decode':error=DecodedDurationMismatch(rows[3]['engine']['selection_id'])
                elif case=='uncertain':error=BridgeError('Native Load outcome unconfirmed.')
                elif case=='unavailable':error=RecordingUnavailable('Exact recording was withdrawn.')
                else:error=cue_planner.LimitedAudio('D has only 30 seconds of decoded audio available. It cannot fill this mix.')
                amend = child.close
                def close(client):
                    amend(client)
                    if case=='new direction':session.update(agentDirection='New direction')
                    if case=='cleanup failure':raise BridgeError('Could not confirm spare cleanup.')
                if case == 'limited':
                    evidence={**full['tracks'][3],'points':[{'label':'realEnd','seconds':30}]}
                    measured=[{'seconds':29.5,'duration':.5,'rmsDb':-14}]
                    with (patch.object(DJSession,'analyze_deck',return_value=rows[3]),
                          patch('hyphy_engine.background_analysis.track_analysis',return_value={'tracks':[evidence]}),
                          patch('hyphy_engine.background_analysis.verified_waveform',return_value=True),
                          patch.object(cue_planner,'measured_rows',return_value=measured)):
                        child.run()
                    self.assertIn('only 30 seconds of decoded audio',child.error)
                else:
                    with patch.object(DJSession,'analyze_deck',side_effect=error):
                        child.run()
                child.close = close
                pool.jobs = [child]
                pool.pending.clear()
                with (patch('hyphy_engine.vdj_session.BackgroundAnalysis',return_value=pool),
                      patch.object(session,'verify_analysis_receipts')):
                    if case=='cleanup failure':
                        with self.assertRaises(BridgeError):
                            session.service_background(peer,35)
                    else:
                        session.service_background(peer,35)
                    self.assertIsNone(session.background_job)
                    self.assertEqual([row['id'] for row in session.state['order']],[a,b])
                    self.assertEqual(session.state['executionPlan']['id'],plan['id'])
                    self.assertTrue(all(command.startswith('deck 4 ') for command in peer.commands))
                    updated = session.state['queuedUpdate']
                    if case in ('foreign','uncertain','operator','pinned','locked sibling','new direction','cleanup failure'):
                        self.assertIs(updated,pending)
                        self.assertEqual(updated['status'],'blocked')
                        self.assertEqual([row['id'] for row in updated['tracks']],picks)
                        self.assertEqual(session.draft_preparation_misses(),())
                    elif case=='sole failed pick':
                        self.assertIsNone(updated)
                        self.assertEqual(session.draft_preparation_misses(),(d,))
                        self.assertEqual(session.state['rollingQueue']['status'],'ready')
                        roller = RollingQueue(Mock(enabled=False))
                        roller.tick(session,35)
                        self.assertNotIn(d,[row['id'] for row in session.state['queuedUpdate']['tracks']])
                    else:
                        self.assertNotEqual(updated['id'],pending['id'])
                        self.assertEqual([row['id'] for row in updated['tracks']],[a,b,c,e])
                        self.assertEqual([row['id'] for row in updated['partialTracks']],[a,b,c])
                        self.assertEqual(updated['sourceById'][e],'operator')
                        self.assertEqual(updated['mixTransitions'][1]['toId'],c)
                        self.assertIsNone(updated['mixTransitions'][2])
                        self.assertEqual(updated['status'],'ready')
                        self.assertEqual(session.analysis_cache[c],prepared[c])
                        self.assertEqual(session.draft_preparation_misses(),(d,))
                        self.assertEqual(session.state['lastQueueRepair']['skipped'][0]['trackId'],d)
                        self.assertEqual(updated['partialPrepared']['executionPlan']['selections'][:2],plan['selections'][:2])
                        adopted,_ = session.adopt_queue(1,expected_revision=updated['id'])
                        self.assertEqual([row['id'] for row in adopted],[a,b,c])
                        rest = session.state['queuedUpdate']
                        self.assertEqual([row['id'] for row in rest['tracks']],[a,b,c,e])
                        self.assertEqual(rest['sourceById'][e],'operator')
                        if case=='lookup':
                            self.assertIsNone(session.availability.blocked(d))
                            for phase in ('mixing','loading'):
                                session.update(phase=phase)
                                with self.assertRaisesRegex(ValueError,'already failed preparation'):
                                    session.revise_queue([a,b,c,d,e],source='planner')
                                self.assertIs(session.state['queuedUpdate'],rest)
                            session._transport_generation+=1
                            self.assertEqual(session.draft_preparation_misses(),())

    def test_ordinary_tail_replaces_a_confirmed_missing_end_marker_with_runway_left(self):
        self.check_missing_end_marker_after_cleanup(pinned=False)

    def test_ordinary_tail_keeps_a_pinned_recording_after_confirmed_missing_end_marker(self):
        self.check_missing_end_marker_after_cleanup(pinned=True)

    def test_verified_duration_miss_replaces_only_the_owned_automatic_tail(self):
        for pinned in (False,True):
            with self.subTest(pinned=pinned):
                self.setUp()
                self.check_missing_end_marker_after_cleanup(pinned=pinned,duration_miss=True)

    def test_timed_exact_miss_keeps_distinct_work_with_the_same_title(self):
        for field in ('durationMissId','metadataMissId'):
            with self.subTest(field=field):
                self.setUp()
                rows = [{**track(key), 'title':title, 'artist':artist} for key,title,artist in (
                    ('a','Warm up','Artist A'),('b','Current','Artist B'),
                    ('c','Home','Rejected Artist'),('d','Home','Distinct Artist'))]
                tracks = self.timed_set(['a','b'],rows=rows,seen=['c','d'],index=1)
                a,b,c,d = (tracks[key]['id'] for key in 'abcd')
                session = self.session
                session.revise_queue([a,b,c],source='planner')
                session.state['queuedUpdate'].update(status='blocked',rollingTrackId=c,
                    timedScope=session.catalog_job.timed_scope,**{field:c})
                roller = RollingQueue()
                roller.tick(session,35)
                revision = session.state['queuedUpdate']
                self.assertEqual(roller.missed,{c})
                self.assertFalse(roller.missed_titles)
                self.assertEqual([row['id'] for row in revision['tracks']],[a,b,d])

    def test_timed_exact_miss_does_not_drop_an_uncommitted_pinned_sibling(self):
        for field in ('durationMissId','metadataMissId'):
            with self.subTest(field=field):
                self.setUp()
                tracks = self.timed_set(['a','b'],seen=['c','d','x'],index=1)
                a,b,c,d = (tracks[key]['id'] for key in 'abcd')
                session = self.session
                session.revise_queue([a,b,c,d],source='planner')
                session.crate.upsert(tracks['d'])
                session.set_pins([d])
                revision = session.state['queuedUpdate']
                revision.update(status='blocked',rollingTrackId=c,rollingTrackIds=[c,d],
                    timedScope=timed_catalog_scope(session.snapshot(),session.folder),**{field:c})
                roller = RollingQueue()
                roller.tick(session,35)
                self.assertFalse(roller.missed)
                self.assertEqual(session.state['queuedUpdate']['status'],'blocked')
                self.assertEqual([row['id'] for row in session.state['queuedUpdate']['tracks']],[a,b,c,d])
                self.assertEqual(session.state['setPins'],[d])

    def test_automatic_load_proof_miss_keeps_the_exact_alternate_and_any_pin(self):
        for pinned in (False,True):
            with self.subTest(pinned=pinned):
                self.setUp()
                rows = [{**track(key),'title':title,'artist':'Daft Punk'} for key,title in (
                    ('a','One More Time'),('b','Around the World'),('c','Derezzed'),('d','Derezzed'))]
                rows[2]['engine'] = {'selection_id':locator_digest('netsearch://va6649')}
                rows[3]['engine'] = {'selection_id':locator_digest('netsearch://ap5540')}
                rows[3]['catalog'] = {'provider':'apple-music','track_id':'5540'}
                native = self.timed_set(['a','b'],rows=rows,seen=['c','d'],index=1)
                a,b,c,d = (native[key]['id'] for key in 'abcd')
                s = self.session
                s.native_analysis = True
                s.revise_queue([a,b,c],source='planner')
                pending = s.state['queuedUpdate']
                pending.update(rollingTrackId=c,timedScope=s.catalog_job.timed_scope)
                if pinned:
                    s.crate.upsert(native['c'])
                    s.set_pins([c])
                peer = Mock()
                s.service_background(peer,35)
                self.assertEqual(pending['exactLoadMissId'],c)
                self.assertEqual(pending['status'],'blocked')
                self.assertIsNone(s.background_job)
                self.assertEqual(peer.mock_calls,[])
                roller = RollingQueue()
                roller.tick(s,35)
                self.assertFalse(roller.missed_titles)
                self.assertIsNone(s.availability.blocked(c))
                if pinned:
                    self.assertIs(s.state['queuedUpdate'],pending)
                    self.assertFalse(roller.missed)
                else:
                    self.assertEqual(roller.missed,{c})
                    self.assertEqual(s.state['queuedUpdate']['rollingTrackId'],d)

    def test_metadata_recheck_consumes_only_its_owned_failure_without_dropping_late_pins(self):
        from types import SimpleNamespace
        from hyphy_engine.queue_eligibility import automatic_scan_miss

        for kind in ('analysis_miss','catalog_miss'):
            for outcome in ('target','sibling','pin-target','pin-sibling'):
                with self.subTest(kind=kind,outcome=outcome):
                    self.setUp()
                    rows = [{**track(key),'title':title,'artist':artist} for key,title,artist in (
                        ('a','Warm up','Artist A'),('b','Current','Artist B'),('c','Home','Rejected Artist'),
                        ('d','Next','Artist D'),('x','Home','Distinct Artist'))]
                    records = self.timed_set(['a','b'],rows=rows,seen=['c','x'],index=1)
                    a,b,c,d,x = (records[key]['id'] for key in 'abcdx')
                    session = self.session
                    session.revise_queue([a,b,c,d],source='planner')
                    draft = session.state['queuedUpdate']
                    draft.update(status='analyzing',rollingTrackId=c,rollingTrackIds=[c,d],metadataRecheckId=c,
                                 timedScope=timed_catalog_scope(session.snapshot(),session.folder))
                    if outcome.startswith('pin-'):
                        label = 'c' if outcome=='pin-target' else 'd'
                        session.crate.upsert(records[label])
                        step = Mock(side_effect=lambda *_:session.set_pins([records[label]['id']]))
                    else:
                        step = Mock()
                    job = SimpleNamespace(revision=draft['id'],done=True,error='Owned spare recheck failed.',
                        cache={},step=step,close=Mock(),snapshot=lambda:{'message':'Recheck failed','status':'blocked'},
                        **{kind:d if outcome=='sibling' else c})
                    session.background_job = job
                    session.service_background(Mock(),35)
                    self.assertIs(session.state['queuedUpdate'],draft)
                    self.assertEqual(draft['status'],'blocked')
                    self.assertEqual(automatic_scan_miss(session.state),c if outcome=='target' else None)
                    self.assertFalse(set(draft) & {'analysisMissId','catalogMissId'})
                    if outcome.startswith('pin-'):
                        self.assertFalse(session.queue_revision_authorized(draft))
                        session.service_background(Mock(),35)
                        job.close.assert_called_once()
                        step.assert_called_once()
                        # Stale legacy failure markers cannot bypass the recheck fence.
                        field = 'analysisMissId' if kind=='analysis_miss' else 'catalogMissId'
                        draft[field] = c
                    roller = RollingQueue()
                    roller.tick(session,35)
                    self.assertFalse(roller.missed_titles)
                    self.assertIsNone(session.availability.blocked(c))
                    if outcome=='target':
                        self.assertEqual(roller.missed,{c})
                        self.assertEqual([row['id'] for row in session.state['queuedUpdate']['tracks']],[a,b,x])
                    else:
                        self.assertFalse(roller.missed)
                        self.assertIs(session.state['queuedUpdate'],draft)
                        self.assertEqual([row['id'] for row in draft['tracks']],[a,b,c,d])

    def check_missing_end_marker_after_cleanup(self, *, pinned, duration_miss=False):
        from hyphy_engine.audio_analysis import DecodedDurationMismatch
        from hyphy_engine import copilot_commands
        from hyphy_engine.background_analysis import BackgroundAnalysis
        from hyphy_engine.preparation_pool import PreparationPool
        from test_background_analysis import Peer

        previous = catalog_track('previous', "Acceptable In the 80's", 'Calvin Harris')
        current = catalog_track('warm', 'Warm Up', 'Dragosh')
        rejected_locator = '/Fixture/Music/Tropical Soundclash.flac'
        rejected = catalog_track(rejected_locator, 'Tropical Soundclash', 'DJ Gregory')
        alternate = catalog_track('alternate', 'Different recording', 'Another artist')
        previous_id, current_id, rejected_id, alternate_id = (row['id'] for row in
                                                             (previous, current, rejected, alternate))
        session = self.session
        session.recordings.remember_observed(rejected_locator)
        session.update(candidates=[previous, current, rejected, alternate])
        session.plan([previous_id, current_id])
        measured = {'tracks': [{'id': current_id, 'duration': 520.565, 'cueCandidates': [
            {'exitBeat': 832, 'endBeat': 864, 'maxBlendBeats': 32, 'replayVerified': True}]}]}
        session.update(index=1, active=True, phase='playing', nativeAnalysis=True, analysis=measured,
                       rollingQueue={'status': 'preparing'}, executionPlan={'applied': True, 'targetBpm': 122})
        session.state['copilot']['mode'] = 'leading'
        session.revise_queue([previous_id, current_id, rejected_id], source='planner')
        pending = session.state['queuedUpdate']
        pending.update(status='analyzing', rollingTrackId=rejected_id)
        if pinned:
            session.crate.upsert(rejected)
            self.assertEqual(session.set_pins([rejected_id])['setPins'], [rejected_id])
        pool = PreparationPool(session, pending['id'], [rejected])
        child = BackgroundAnalysis(session, pending['id'], [rejected])
        peer = Peer()
        child.acquire(peer)
        child.loaded = rejected['engine']['selection_id']
        peer.values.update({'deck 3 loaded': True, 'deck 3 get_filepath': rejected_locator})
        first_read={'tracks':[{'points':[]}]}
        if duration_miss:
            reads=[first_read,DecodedDurationMismatch(rejected['engine']['selection_id'])]
            scan=patch('hyphy_engine.background_analysis.scan_track',return_value={})
        else:
            reads=[first_read]
            from contextlib import nullcontext
            scan=nullcontext()
        with (patch.object(DJSession,'analyze_deck',return_value=rejected),
              patch('hyphy_engine.background_analysis.track_analysis',side_effect=reads),scan):
            child.run()
        field='durationMissId' if duration_miss else 'endMarkerMissId'
        self.assertEqual(child.duration_miss if duration_miss else child.end_marker_miss,rejected_id)
        self.assertIn('saved recording duration' if duration_miss else 'A native end-of-sound marker is required',child.error)
        pool.jobs = [child]
        pool.pending.clear()
        session.background_job = pool
        session.native_analysis = True
        native = {'id': current_id, 'position': 173, 'beatPosition': 350, 'bpm': 122, 'playing': True}
        physical = session.final_preparation_runway(current, 1, native)
        verified = copilot_commands.continuation_runway(measured, native)
        self.assertGreater(min(physical, verified), 16)

        session.service_background(peer, physical)
        self.assertIsNone(session.background_job)
        self.assertFalse(child.owned)
        self.assertEqual(session.state['queuedUpdate'][field], rejected_id)
        recovery_runway = session.final_preparation_runway(current, 1, native)
        roller = RollingQueue()
        roller.tick(session, min(physical, verified))
        self.assertEqual([row['id'] for row in session.state['order']], [previous_id, current_id])
        self.assertTrue(all(command.startswith('deck 3 ') for command in peer.commands))
        if pinned:
            self.assertEqual(recovery_runway, 0)
            self.assertEqual(session.state['queuedUpdate']['id'], pending['id'])
            self.assertEqual(session.state['queuedUpdate']['status'], 'blocked')
            self.assertEqual(session.state['setPins'], [rejected_id])
            self.assertFalse(roller.missed)
            return
        self.assertGreater(recovery_runway, 16)
        self.assertEqual(roller.missed, {rejected_id})
        self.assertEqual([row['id'] for row in session.state['queuedUpdate']['tracks']],
                         [previous_id, current_id, alternate_id])

    def test_missing_end_marker_does_not_replace_manual_locked_or_unsettled_preparation(self):
        for case in ('operator', 'locked', 'cleanup-pending', 'active-job', 'stop', 'no-exit-runway'):
            with self.subTest(case=case):
                self.setUp()
                session = self.session
                session.plan(['a', 'b'])
                session.update(index=1, active=True, phase='playing', rollingQueue={'status': 'preparing'},
                               executionPlan={'applied': True, 'targetBpm': 125})
                roller = RollingQueue()
                roller.tick(session, 30)
                pending = session.state['queuedUpdate']
                miss = pending['rollingTrackId']
                pending.update(status='blocked', endMarkerMissId=miss)
                if case == 'operator':
                    pending['sourceById'][miss] = 'operator'
                elif case == 'locked':
                    session.state['setlist']['lockedIds'] = [miss]
                elif case == 'cleanup-pending':
                    session.update(resumeBlocked=True)
                elif case == 'active-job':
                    session.background_job = Mock()
                elif case == 'stop':
                    session.cancel.set()
                roller.tick(session, 0 if case == 'no-exit-runway' else 30)
                self.assertEqual(session.state['queuedUpdate']['id'], pending['id'])
                self.assertFalse(roller.missed)

    def test_duration_miss_cannot_replace_a_protected_or_operator_controlled_recording(self):
        from hyphy_engine.queue_eligibility import automatic_scan_miss
        for cadence in ([],[30,60]):
            for guard in ('automatic','operator','protected','pin','locked','committed','pending command','held','off'):
                with self.subTest(cadence=cadence,guard=guard):
                    state={'entryCadence':cadence,'copilot':{'mode':'leading'},'order':[{'id':'playing'}],
                           'setlist':{},'queuedUpdate':{'status':'blocked','durationMissId':'next',
                           'rollingTrackIds':['next'],'sourceById':{'next':'planner'},'tracks':[{'id':'next'}]}}
                    if guard=='operator':state['queuedUpdate']['sourceById']['next']='operator'
                    if guard=='protected':state['queuedUpdate']['protectedIds']=['next']
                    if guard=='pin':state['setPins']=['next']
                    if guard=='locked':state['setlist']['lockedIds']=['next']
                    if guard=='committed':state['order'].append({'id':'next'})
                    if guard=='pending command':state['copilot']['command']={'status':'pending'}
                    if guard=='held':state['copilot']['held']=True
                    if guard=='off':state['copilot']['mode']='off'
                    self.assertEqual(automatic_scan_miss(state),'next' if guard=='automatic' else None)

    def test_missing_end_marker_does_not_authorize_replacement_after_an_uncertain_retry(self):
        session = self.session
        session.plan(['a', 'b'])
        session.update(index=1, active=True, phase='playing', rollingQueue={'status': 'preparing'},
                       executionPlan={'applied': True, 'targetBpm': 125})
        roller = RollingQueue()
        roller.tick(session, 30)
        blocked = session.state['queuedUpdate']
        miss, old_revision = blocked['rollingTrackId'], blocked['id']
        blocked.update(status='blocked', endMarkerMissId=miss)
        retry = session.retry_background()['queuedUpdate']
        self.assertNotEqual(retry['id'], old_revision)
        self.assertNotIn('endMarkerMissId', retry)

        error = 'Background stream load was not confirmed; no repeat load was sent.'
        job = Mock(revision=retry['id'], done=True, error=error, catalog_miss=None,
                   analysis_miss=None, end_marker_miss=None, cache={})
        job.snapshot.return_value = {'status': 'blocked', 'message': error}
        session.native_analysis = True
        session.background_job = job
        session.service_background(Mock(), 30)
        retry = session.state['queuedUpdate']
        self.assertEqual(retry['error'], error)
        self.assertNotIn('endMarkerMissId', retry)
        roller.tick(session, 30)
        self.assertEqual(session.state['queuedUpdate']['id'], retry['id'])
        self.assertFalse(roller.missed)

    def test_timed_refill_starts_when_seven_upcoming_slots_remain(self):
        tracks = [track(chr(97+i)) for i in range(11)]
        native = self.timed_set([row['id'] for row in tracks[:9]], rows=tracks)
        roller = RollingQueue()
        roller.tick(self.session, 35)
        self.assertIsNone(self.session.snapshot()['queuedUpdate'])
        self.session.update(index=1)
        roller.tick(self.session, 35)
        update = self.session.snapshot()['queuedUpdate']
        self.assertEqual(update['rollingTrackIds'], [native[key]['id'] for key in ('j','k')])
        self.assertEqual(update['protectedIds'], [native[key]['id'] for key in ('a','b','c')])

    def test_timed_refill_keeps_two_spares_busy_across_short_handoff_gaps(self):
        native = self.timed_set(['a','b','c'])
        roller = RollingQueue()

        roller.tick(self.session, 18)

        update = self.session.snapshot()['queuedUpdate']
        self.assertCountEqual(update['rollingTrackIds'], [native[key]['id'] for key in ('d','x')])
        self.assertEqual(update['protectedIds'], [native[key]['id'] for key in ('a','b')])
        self.assertEqual(update['status'], 'needs-analysis')

    def test_timed_queue_recovers_a_rejected_measured_fit_but_preserves_uncertain_load(self):
        native = self.timed_set(['a','b'])
        roller = RollingQueue()
        roller.tick(self.session, 20)
        pending = self.session.state['queuedUpdate']
        miss = pending['rollingTrackId']
        pending.update(status='blocked', error='Native load remains unconfirmed.')
        roller.tick(self.session, 20)
        self.assertEqual(self.session.state['queuedUpdate']['rollingTrackId'], miss)
        pending['measuredFitMissId'] = miss
        roller.tick(self.session, 20)
        self.assertNotEqual(self.session.state['queuedUpdate']['rollingTrackId'], miss)
        self.assertEqual(self.session.state['queuedUpdate']['protectedIds'], [native[key]['id'] for key in ('a','b')])

    def test_timed_batch_recovers_exact_measured_tempo_rejection_during_final_record(self):
        from test_cue_planner import fixture

        session = self.session
        rows = [{**track(label), 'artist':f'Artist {label}'} for label in ('a','b','c','d')]
        self.timed_set(['a','b'], rows=rows)
        roller = RollingQueue()
        roller.tick(session, 30)
        draft = session.state['queuedUpdate']
        playing, rejected, sibling = draft['tracks'][1:]
        self.assertEqual(len(draft['rollingTrackIds']), 2)
        committed = draft['protectedIds']
        original_plan = session.state['executionPlan']
        _, report, review = fixture()
        measured = [{**sample, **row} for sample, row in zip(report['tracks'],draft['tracks'])]
        measured[2]['bpm'] = 137
        for selection, row in zip(review['selections'], measured):
            selection['trackId'] = row['id']
        review['transitions'] = [{**review['transitions'][0], 'fromId':committed[0],
                                  'toId':committed[1], 'blendBeats':8}]
        review['secondsBetweenEntries'] = 30
        original_plan['orderIds'] = committed[:]
        session.update(index=1, secondsPerTrack=30, analysis={**report,'tracks':measured[:2]}, aiReview=review,
                       rollingQueue={'status':'held'})
        draft['status'] = 'analyzing'
        job = Mock(revision=draft['id'], done=True, error=None, result=measured[2:], cache={})
        job.snapshot.return_value = {'message':'Both spare recordings measured.'}
        session.native_analysis = True
        session.background_job = job
        peer = Mock()

        session.service_background(peer, 30)

        peer.assert_not_called()
        job.close.assert_called_once_with(peer)
        blocked = session.state['queuedUpdate']
        self.assertEqual(blocked['status'], 'blocked')
        self.assertIn('cannot join the protected tempo route', blocked['error'])
        self.assertEqual(blocked['measuredFitMissId'], rejected['id'])
        self.assertGreater(session.final_preparation_runway(playing,1,{'position':70}), 30)
        edition = {**rejected, 'id':'virtualdj:'+locator_digest('rejected edit'),
                   'title':rejected['title']+' (Extended Mix)', 'remix':'Extended Mix',
                   'engine':{**rejected['engine'],'selection_id':locator_digest('rejected edit')}}
        session.state['candidates'].append(edition)
        session.catalog_job.seen.add(edition['id'])

        roller.tick(session, 30)

        replacement = session.state['queuedUpdate']
        self.assertEqual(replacement['protectedIds'], committed)
        self.assertEqual(replacement['rollingTrackId'], sibling['id'])
        self.assertEqual([row['id'] for row in replacement['tracks'][2:]], [sibling['id']])
        self.assertEqual(roller.measured_fit_misses, {rejected['id']})
        self.assertFalse(roller.missed)
        self.assertEqual([row['id'] for row in session.state['order']], committed)
        self.assertIs(session.state['executionPlan'], original_plan)

        session.update(queuedUpdate=None, candidates=[*session.state['order'], rejected],
                       executionPlan={**original_plan, 'id':'different route'})
        roller.tick(session, 30)
        self.assertFalse(roller.measured_fit_misses)
        self.assertFalse(roller.measured_fit_works)
        self.assertEqual(session.state['queuedUpdate']['rollingTrackId'], rejected['id'])

    def test_timed_batch_keeps_a_pinned_sibling_or_an_unattributed_failure(self):
        for reason in ('pinned sibling','protected rejection','generic error'):
            with self.subTest(reason=reason):
                session = self.session
                session.update(active=False, queuedUpdate=None, setPins=[])
                self.timed_set(['a','b'])
                roller = RollingQueue()
                roller.tick(session, 30)
                pending = session.state['queuedUpdate']
                protected, rejected, sibling = pending['tracks'][1:]
                if reason == 'pinned sibling':
                    session.update(setPins=[sibling['id']])
                failure = (ValueError(reason) if reason == 'generic error' else tempo_planner.TempoRouteError(
                    protected if reason == 'protected rejection' else rejected, reason))
                job = Mock(revision=pending['id'], done=True, error=None, result=[rejected,sibling], cache={})
                job.snapshot.return_value = {'message':'Both spare recordings measured.'}
                session.native_analysis = True
                session.background_job = job
                with patch.object(session,'fit_background_tracks',side_effect=failure):
                    session.service_background(Mock(), 30)
                roller.tick(session, 30)
                held = session.state['queuedUpdate']
                self.assertEqual(held['id'], pending['id'])
                self.assertEqual(held['status'], 'blocked')
                self.assertNotIn('measuredFitMissId', held)

    def test_timed_single_draft_does_not_blame_its_track_for_a_generic_fit_error(self):
        session = self.session
        rows = [{**track(label),'artist':f'Artist {label}'} for label in 'abc']
        self.timed_set(['a','b'],rows=rows)
        roller = RollingQueue()
        roller.tick(session,30)
        pending = session.state['queuedUpdate']
        rejected = pending['tracks'][-1]
        self.assertEqual(pending['rollingTrackId'],rejected['id'])
        self.assertEqual(len(pending['tracks']),len(pending['protectedIds'])+1)
        job = Mock(revision=pending['id'],done=True,error=None,result=[rejected],cache={})
        job.snapshot.return_value = {'message':'Spare recording measured.'}
        session.native_analysis = True
        session.background_job = job
        error = 'The protected queue changed during background preparation.'

        with patch.object(session,'fit_background_tracks',side_effect=ValueError(error)):
            session.service_background(Mock(),30)
        roller.tick(session,30)

        held = session.state['queuedUpdate']
        self.assertEqual((held['id'],held['status'],held['error']),(pending['id'],'blocked',error))
        self.assertNotIn('measuredFitMissId',held)
        self.assertFalse(roller.measured_fit_misses)
        self.assertFalse(roller.measured_fit_works)

    def test_ordinary_phrase_refill_replaces_only_a_measured_route_failure(self):
        self.session.plan(['a', 'b'])
        self.session.update(index=1, active=True, phase='playing', rollingQueue={'status': 'ready'},
                            executionPlan={'id': 'live-plan', 'applied': True, 'targetBpm': 125})
        roller = RollingQueue()
        roller.tick(self.session, 25)
        pending = self.session.state['queuedUpdate']
        miss = pending['rollingTrackId']
        pending.update(status='blocked', error='Native load remains unconfirmed.')
        roller.tick(self.session, 25)
        self.assertIs(self.session.state['queuedUpdate'], pending)

        pending.update(measuredFitMissId=miss, error='No safe tempo route with the measured bars.')
        roller.tick(self.session, 25)
        replacement = self.session.state['queuedUpdate']
        self.assertNotEqual(replacement['rollingTrackId'], miss)
        self.assertEqual(replacement['protectedIds'], ['a', 'b'])
        self.assertNotIn(miss, roller.missed)
        self.assertEqual(roller.measured_fit_misses, {miss})

        self.session.update(queuedUpdate=None, executionPlan={'id': 'new-route', 'applied': True, 'targetBpm': 125})
        roller.tick(self.session, 25)
        self.assertEqual(self.session.state['queuedUpdate']['rollingTrackId'], miss)

    def test_ordinary_phrase_refill_keeps_an_explicit_operator_revision(self):
        self.session.plan(['a', 'b'])
        self.session.update(index=1, active=True, phase='playing', rollingQueue={'status': 'ready'},
                            executionPlan={'id': 'live-plan', 'applied': True, 'targetBpm': 125})
        self.session.revise_queue(['a', 'b', 'c'], source='operator')
        pending = self.session.state['queuedUpdate']
        pending.update(status='blocked', measuredFitMissId='c', rollingTrackId='c')
        RollingQueue().tick(self.session, 25)
        self.assertIs(self.session.state['queuedUpdate'], pending)

    def test_automatic_refill_skips_an_alternate_mix_from_another_provider(self):
        original = catalog_track('netsearch://bp100','House + Disco = Love','Fixture Producer')
        remix = catalog_track('netsearch://ap100','House + Disco = Love (Windy City Classics Extended Remix)',
                              'Fixture Producer & Guest Remixer',remix='Windy City Classics Extended Remix')
        opening = catalog_track('netsearch://bp099','Lift Off','Fixture Producer')
        alternative = catalog_track('netsearch://bp101','New Direction','Fixture Producer',bpm=128)
        order = [opening, original]
        self.session.update(candidates=[*order,remix,alternative])
        self.session.plan([row['id'] for row in order])
        self.session.update(index=1,active=True,phase='playing',rollingQueue={'status':'ready'},
                            executionPlan={'id':'measured','applied':True,'targetBpm':125})
        RollingQueue().tick(self.session,25)
        staged = self.session.snapshot()['queuedUpdate']
        self.assertEqual([row['id'] for row in staged['tracks']],
                         [opening['id'],original['id'],alternative['id']])
        self.assertEqual(staged['protectedIds'],[opening['id'],original['id']])

        # An explicitly selected version remains a distinct native recording.
        self.session.update(queuedUpdate=None)
        self.session.revise_queue([opening['id'],original['id'],remix['id']],source='operator')
        explicit = self.session.snapshot()['queuedUpdate']
        self.assertEqual(explicit['tracks'][-1],remix)
        self.assertEqual(explicit['sourceById'][remix['id']],'operator')

    def test_timed_native_refill_and_direct_planner_stage_skip_lofi_editions(self):
        original = catalog_track('netsearch://bp100','JESUS IS COMING BACK SOON','Forrest Frank')
        opener = catalog_track('netsearch://bp099','joy.','Forrest Frank')
        fresh = catalog_track('netsearch://bp101','Different Song','Related Artist',bpm=127)
        for suffix in (' (LOFI)', ' [Lo-Fi Remix]', ' – Lo‑Fi', ' (Extended Mix) [LOFI]'):
            with self.subTest(suffix=suffix):
                duplicate = catalog_track('netsearch://ap100',original['title']+suffix,'The Figs & Forrest Frank')
                order = [opener,original]
                native = self.timed_set([row['id'] for row in order], rows=[*order,duplicate,fresh],
                                        seen=[duplicate['id'],fresh['id']], index=1)
                prefix = [native[row['id']]['id'] for row in order]
                repeated = native[duplicate['id']]['id']
                alternate = native[fresh['id']]['id']
                with self.assertRaisesRegex(ValueError, 'another version'):
                    self.session.revise_queue([*prefix,repeated],source='planner')
                self.assertIsNone(self.session.state['queuedUpdate'])
                RollingQueue().tick(self.session,25)
                queued = self.session.snapshot()['queuedUpdate']
                self.assertEqual([row['id'] for row in queued['tracks']], [*prefix,alternate])
                self.assertEqual(queued['protectedIds'],prefix)
                self.session.update(queuedUpdate=None)
                self.session.revise_queue([*prefix,repeated],source='operator')
                self.assertEqual(self.session.state['queuedUpdate']['tracks'][-1]['id'],repeated)
                self.session.update(active=False)

    def test_quick_named_opening_keeps_requested_version_and_chooses_another_work(self):
        original = catalog_track('netsearch://bp100','Hello','Fixture Producer',bpm=125)
        lofi = catalog_track('netsearch://ap100','Hello (LOFI)','Fixture Producer',bpm=125)
        distinct = catalog_track('netsearch://bp101','Other Song','Fixture Producer',bpm=127)
        rows = [original,lofi,distinct]
        candidates = {'candidates':rows,'maxTempoShift':8}
        found = [row['id'] for row in rows]
        self.assertEqual(queue_planning.quick_opening(candidates,'Hello (LOFI)',found),[lofi['id'],distinct['id']])
        self.assertEqual(queue_planning.quick_opening(candidates,'Hello',found),[original['id'],distinct['id']])

    def test_quick_artist_opening_prefers_same_genre_distinct_credits(self):
        opener = catalog_track('netsearch://bp100','Exact opener','Fixture Producer',bpm=125)
        shared = catalog_track('netsearch://ap100','Same credit','Fixture Producer & Guest',bpm=125)
        off_style = catalog_track('netsearch://bp101','Other genre','Another artist',bpm=125)
        off_style['genre']='Techno'
        distinct = catalog_track('netsearch://bp102','Same genre','Independent artist',bpm=127)
        rows=[opener,shared,off_style,distinct]
        view={'candidates':rows,'maxTempoShift':8,'secondsPerTrack':30,
              'telemetry':{'decks':[{'deck':2,'id':distinct['id'],'loaded':True,'playing':False}]}}
        found=[row['id'] for row in rows]
        self.assertEqual(queue_planning.quick_opening(view,'Fixture Producer',found),[opener['id'],distinct['id']])
        self.assertEqual(queue_planning.quick_opening(view,'Fixture Producer',found,prefer_distinct=False),
                         [opener['id'],shared['id']])
        cached={distinct['id']:{'id':distinct['id'],'cueCandidates':[{'replayVerified':True}],'preparationSeconds':30}}
        self.assertEqual(queue_planning.quick_start_order(view,'Fixture Producer',found,{},prefer_distinct=True),
                         [opener['id'],shared['id']])
        self.assertEqual(queue_planning.quick_start_order(view,'Fixture Producer',found,cached,prefer_distinct=True),
                         [opener['id'],shared['id'],distinct['id']])

    def test_automatic_work_repeat_checks_past_the_recent_queue_window(self):
        first = catalog_track('netsearch://bp100','Old Favorite (Radio Edit)','Fixture Producer')
        order = [first]+[catalog_track(f'netsearch://bp{i}',f'Work {i}','Another Fixture') for i in range(101,117)]
        replay = catalog_track('netsearch://ap100','Old Favorite','Fixture Producer')
        alternative = catalog_track('netsearch://ap117','Fresh Work','Another Fixture',bpm=127)
        self.session.update(candidates=[*order,replay,alternative],order=order,index=len(order)-1,
                            active=True,phase='playing',rollingQueue={'status':'ready'},
                            executionPlan={'id':'measured','applied':True,'targetBpm':125})
        RollingQueue().tick(self.session,25)
        staged = self.session.snapshot()['queuedUpdate']
        self.assertEqual([row['id'] for row in staged['tracks']],
                         [row['id'] for row in order]+[alternative['id']])

    def mature_rolling_set(self, heard):
        order = [catalog_track(f'record-{i}', f'Record {i:03d}', f'Artist {i % 3}', bpm=124)
                 for i in range(heard+3)]
        edition = catalog_track('earlier-work', 'Record 004 (Extended Mix)', order[4]['artist'], bpm=124)
        distinct = catalog_track('new-work', 'A distinct recording', 'New Artist', bpm=124)
        route = tempo_planner.estimate(order, seconds=60)
        self.session.update(candidates=[*order,edition,distinct], order=order, index=heard, active=True,
                            phase='playing', startedAt=1, secondsPerTrack=60, mixStyle='phrase',
                            rollingQueue={'status':'ready'}, queuedUpdate=None,
                            executionPlan={'id':'measured', 'applied':True, 'targetBpm':124, 'tempoSchedule':route})
        return order, edition, distinct, route

    @unittest.skipUnless(find_spec('hyphy_curator'), 'optional Hyphy Curator is not installed')
    def test_ordinary_measured_refill_uses_whole_set_artist_exposure(self):
        session = self.session
        frequent = 'Familiar Artist'
        order = [catalog_track(f'exposure-{index}', f'Record {index}', frequent if index in {0, 2, 4}
                               else f'Artist {index}') for index in range(10)]
        popular = catalog_track('exposure-popular', 'One more from a familiar artist', frequent)
        fresh = catalog_track('exposure-fresh', 'A new artist', 'Independent Artist', bpm=126)
        incompatible = {**fresh, 'camelot':'11B'}
        route = tempo_planner.estimate(order, seconds=60)
        curator = HyphyCuratorRefill(enabled=True)
        roller = RollingQueue(curator)
        if roller.artist_concentration is None:
            self.skipTest('installed Curator predates the whole-set signal')

        for available, expected in (([popular, fresh], fresh), ([popular], popular),
                                    ([popular, incompatible], popular)):
            with self.subTest(available=len(available), expected=expected['artist']):
                session.update(candidates=[*order, *available], order=order, index=7, active=True,
                               phase='playing', startedAt=1, secondsPerTrack=60, mixStyle='phrase',
                               rollingQueue={'status':'ready'}, queuedUpdate=None,
                               executionPlan={'id':'measured','applied':True,'targetBpm':125,'tempoSchedule':route})
                with patch.object(curator, 'related_artists', return_value=()), \
                     patch.object(curator, 'hints', return_value=()):
                    roller.tick(session, 35)
                draft = session.state['queuedUpdate']
                self.assertEqual(draft['rollingTrackId'], expected['id'])
                self.assertEqual(draft['protectedIds'], [row['id'] for row in order[:9]])
                self.assertEqual(session.state['order'], order)

    def test_rolling_refill_after_256_heard_tracks_validates_only_the_tempo_suffix(self):
        for heard in (256,257,720):
            with self.subTest(heard=heard):
                order, edition, distinct, route = self.mature_rolling_set(heard)
                roller = RollingQueue(HyphyCuratorRefill(enabled=False))
                with patch.object(tempo_planner,'schedule',wraps=tempo_planner.schedule) as schedule:
                    roller.tick(self.session,35)
                # Retain a measured boundary before the playing track, with
                # three committed rows still pending and one new recording.
                self.assertEqual([len(call.args[0]) for call in schedule.call_args_list], [5])
                self.assertEqual(schedule.call_args.args[0][0]['id'], order[heard-1]['id'])
                self.assertEqual(schedule.call_args.args[6], route[heard-1:heard+2])
                draft = self.session.state['queuedUpdate']
                self.assertEqual(draft['tracks'], [*order,distinct])
                self.assertEqual(draft['protectedIds'], [row['id'] for row in order[:heard+2]])
                self.assertEqual(self.session.state['order'],order)
                self.assertEqual(self.session.state['executionPlan']['tempoSchedule'],route)
                self.assertNotEqual(draft['rollingTrackId'],edition['id'])

    def test_long_refill_cannot_modify_history_or_reuse_an_older_work(self):
        heard = 257
        order, edition, distinct, route = self.mature_rolling_set(heard)
        ids = [row['id'] for row in order]
        changed_history = [ids[1],ids[0],*ids[2:]]
        changed_pair = [*ids[:heard],ids[heard+1],ids[heard],*ids[heard+2:]]
        for selection, error, kwargs in (
            (changed_history, 'current and cued', {}),
            (changed_pair, 'current and cued', {}),
            ([*ids,ids[0]], 'distinct tracks', {}),
            ([*ids,edition['id']], 'another version', {}),
            ([*ids,distinct['id']], 'tempo targets are protected',
             {'tempo_targets':[{'trackId':ids[4], 'bpm':route[4]['toBpm']+1}]}),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError,error):
                self.session.revise_queue(selection,source='planner',**kwargs)
        self.assertIsNone(self.session.state['queuedUpdate'])
        self.assertEqual(self.session.state['order'], order)

        # Refreshing catalog metadata must not change the recorded credit of
        # heard tracks or the analysis-bound values of the prepared pair.
        candidates = self.session.state['candidates']
        candidates[4] = {**candidates[4], 'title':'Retagged result', 'artist':'Different credit'}
        candidates[heard] = {**candidates[heard], 'bpm':160}
        with self.assertRaisesRegex(ValueError,'another version'):
            self.session.revise_queue([*ids,edition['id']],source='planner')
        self.session.revise_queue([*ids,distinct['id']],source='planner')
        self.assertEqual(self.session.state['queuedUpdate']['tracks'][:heard+2],order[:heard+2])

    def test_distinct_works_keep_lyrics_and_require_overlapping_artist_credits(self):
        for title, artist in (('Hello (In the Mix)','Fixture Producer'),
                              ('Hello (Not the Original Mix)','Fixture Producer'),
                              ('Hello (Not the Extended Mix)','Fixture Producer'),
                              ('Hello (LOFI can wait)','Fixture Producer'),
                              ('Hello (Lofi)','Unrelated Artist'),
                              ('Hello (I Miss You)','Fixture Producer'),
                              ('Hello (Extended Mix)','Unrelated Artist')):
            with self.subTest(title=title,artist=artist):
                opening = catalog_track('netsearch://bp099','Lift Off','Fixture Producer')
                original = catalog_track('netsearch://bp100','Hello','Fixture Producer')
                distinct = catalog_track('netsearch://ap100',title,artist)
                same_title = catalog_track('netsearch://ap101','Hello','Unrelated Artist')
                order = [opening,original]
                self.session.update(candidates=[*order,distinct,same_title],queuedUpdate=None,active=False)
                self.session.plan([row['id'] for row in order])
                self.session.update(index=1,active=True,phase='playing',rollingQueue={'status':'ready'},
                                    executionPlan={'id':'measured','applied':True,'targetBpm':125})
                RollingQueue().tick(self.session,25)
                staged = self.session.snapshot()['queuedUpdate']
                self.assertEqual(staged['tracks'][-1]['id'],distinct['id'])

    def test_timed_batch_keeps_only_one_edition_of_a_new_work(self):
        opening = catalog_track('netsearch://bp098','Lift Off','Other Fixture')
        next_track = catalog_track('netsearch://bp099','Keep Moving','Other Fixture')
        original = catalog_track('netsearch://bp100','House + Disco = Love','Fixture Producer')
        variant = catalog_track('netsearch://ap100','House + Disco = Love [Windy City Classics Remix]',
                                'Fixture Producer',remix='Windy City Classics Remix')
        alternative = catalog_track('netsearch://bp101','New Work','Third Fixture',bpm=128)
        order = [opening,next_track]
        self.timed_set([row['id'] for row in order],rows=[*order,original,variant,alternative])
        roller = RollingQueue()
        roller.tick(self.session,35)
        staged = self.session.snapshot()['queuedUpdate']
        self.assertEqual(len(staged['rollingTrackIds']),2)
        self.assertEqual(len({original['id'],variant['id']} & set(staged['rollingTrackIds'])),1)
        self.assertIn(alternative['id'],staged['rollingTrackIds'])

    def test_timed_refill_prefetches_catalog_while_a_spare_decodes(self):
        self.timed_set(['a','b'],seen=['c'])
        roller = RollingQueue()
        roller.tick(self.session,20)
        queued = self.session.state['queuedUpdate']
        queued['status'] = 'analyzing'
        self.session.catalog_job = None
        self.session.background_job = Mock(revision=queued['id'])
        self.session.background_job.navigation_idle.return_value = False

        roller.tick(self.session,30)
        self.assertIsNone(self.session.catalog_job)
        self.session.background_job.navigation_idle.return_value = True
        roller.tick(self.session,30)
        self.assertTrue(self.session.catalog_job.rolling)
        self.assertIs(self.session.state['queuedUpdate'],queued)
        self.assertEqual(self.session.snapshot()['rollingQueue']['status'],'preparing')

    def ordinary_curator_tail(self, index=1):
        session = DJSession(threading.Lock(),client_factory=Mock(side_effect=AssertionError('No native connection')))
        self.addCleanup(session.crate.close)
        session.folder = {'id':locator_digest('ordinary tail catalog')}
        order = [catalog_track(name,title,'Fixture Artist') for name,title in
                 (('old','Previous recording'),('new','Playing tail'))]
        for recording in order:
            recording['engine']['folder_id'] = session.folder['id']
        tail = order[-1]
        session.update(candidates=order,order=order,index=index,active=True,phase='playing',startedAt=1,
                       rollingQueue={'status':'ready'},executionPlan={'id':'plan','applied':True,'targetBpm':125},
                       analysis={'tracks':[{**tail, 'duration':240,
                           'cueCandidates':[{'exitBeat':256, 'endBeat':272, 'maxBlendBeats':16, 'replayVerified':True}]}]})
        if index==0:
            session.update(telemetry={'sampledAt':time.time(),'crossfader':0,'decks':[
                {'deck':number,'id':row['id'],'loaded':True,'playing':number==1}
                for number,row in enumerate(order,1)]})
        clock = [10]
        relation_cache = Mock()
        relation_cache.get.return_value.status = 'unavailable'
        source = HyphyCuratorRefill(enabled=True, clock=lambda:clock[0], artist_relations=relation_cache)
        roller = RollingQueue(source)
        roller.searched.add('fixture artist')
        return session, tail, source, roller, clock

    def expired_ordinary_tail(self):
        session, tail, source, roller, clock = self.ordinary_curator_tail()
        session.loader = Mock(namespace='virtualdj',supports_scoped_load=True)
        order = session.state['order']
        session.state['executionPlan']['selections'] = [
            {'id':f"cue-{i}",'trackId':row['id'],'replayVerified':True} for i,row in enumerate(order)]
        session.update(telemetry={'sampledAt':time.time(),'crossfader':1,'decks':[
            {'deck':1,'id':order[0]['id'],'loaded':True,'playing':False},
            {'deck':2,'id':tail['id'],'loaded':True,'playing':True},
        ]})
        roller.tick(session,25)
        self.assertEqual(session.state['rollingQueue'].get('reason'),'curator-pending')
        old = source.future
        clock[0] += PENDING_LOOKUP_SECONDS+.1
        return session,source,roller,clock,old

    def test_expired_tail_renews_one_exact_request_without_using_the_stale_result(self):
        with patch('hyphy_engine.hyphy_curator_refill.Thread') as worker:
            session,source,roller,clock,old = self.expired_ordinary_tail()
            old_memory = source.memory
            roller.tick(session,80,tail_runway=80)
            fresh = source.future
            self.assertIsNot(fresh,old)
            self.assertIsNot(source.memory,old_memory)
            old.set_result(({'artist':'Stale Artist','title':'Never Use This'},))
            roller.tick(session,80,tail_runway=80)
            self.assertIsNone(session.catalog_job)
            fresh.set_result(())
            for _ in range(4):
                clock[0] += 9
                roller.tick(session,70,tail_runway=70)
            self.assertIs(source.future,fresh)
            self.assertEqual(worker.call_count,2)
            self.assertIsNone(session.catalog_job)
            self.assertIsNone(session.state['queuedUpdate'])
            self.assertEqual(session.state['rollingQueue']['status'],'held')
            self.assertTrue(session.state['telemetry']['decks'][1]['playing'])

    def test_expired_tail_refuses_unsafe_or_changed_renewal(self):
        for change in ('short runway','folder','direction','foreign cue','foreign plan','fader','paused',
                       'hold','pending control','new confirmed control','mix','off','detached','unsafe loader'):
            with self.subTest(change=change), patch('hyphy_engine.hyphy_curator_refill.Thread') as worker:
                session,source,roller,_,old = self.expired_ordinary_tail()
                state = session.state
                control = state['copilot']
                reading = state['telemetry']
                if change=='folder': session.folder = {'id':locator_digest('new folder')}
                if change=='direction': session.update(agentDirection='Play something different.')
                if change=='foreign cue': state['executionPlan']['selections'][1]['trackId'] = 'different track'
                if change=='foreign plan': state['executionPlan']['id'] = 'different plan'
                if change=='fader': reading['crossfader'] = .4
                if change=='paused': reading['decks'][1]['playing'] = False
                if change=='hold': control['held'] = True
                if change=='pending control': control['command'] = {'id':'go','status':'pending'}
                if change=='new confirmed control': control['command'] = {'id':'go','status':'confirmed'}
                if change in ('mix','off'): control['mode'] = change
                if change=='detached': session.update(rollingQueue=None)
                if change=='unsafe loader': session.loader.supports_scoped_load = False
                roller.tick(session,80,tail_runway=25 if change=='short runway' else 80)
                self.assertIs(source.future,old)
                self.assertEqual(worker.call_count,1)
                self.assertIsNone(session.catalog_job)
                self.assertIsNone(session.state['queuedUpdate'])
                if change=='hold': self.assertTrue(control['held'])
                if change=='detached': self.assertIsNone(state['rollingQueue'])

    def test_renewed_tail_catalog_rechecks_physical_and_operator_ownership(self):
        from functools import partial

        for change in ('folder race','direction','hold','fader','paused','detached','manual draft','expired source lease'):
            with self.subTest(change=change), patch('hyphy_engine.hyphy_curator_refill.Thread'):
                session,source,roller,clock,_ = self.expired_ordinary_tail()
                with patch('hyphy_engine.vdj_session.CatalogSearch',partial(CatalogSearch,clock=lambda:clock[0])):
                    roller.tick(session,80,tail_runway=80)
                    if change=='expired source lease': clock[0] += PENDING_LOOKUP_SECONDS-.2
                    source.future.set_result(({'artist':'New Artist','title':'Exact Recording'},))
                    roller.tick(session,80,tail_runway=80)
                job = session.catalog_job
                self.assertEqual(job.terms,['New Artist Exact Recording'])
                self.assertAlmostEqual(job.deadline,clock[0]+(.2 if change=='expired source lease' else 8))
                if change=='expired source lease': clock[0] += .3
                if change=='manual draft':
                    manual = catalog_track('manual-tail','Operator Recording','Operator Artist')
                    session.update(candidates=[*session.state['order'],manual])
                    session.revise_queue([*[row['id'] for row in session.state['order']],manual['id']], source='operator')
                draft = session.state['queuedUpdate']
                if change=='direction': session.update(agentDirection='A different set.')
                if change=='hold': session.state['copilot']['held'] = True
                if change=='fader': session.state['telemetry']['crossfader'] = 0
                if change=='paused': session.state['telemetry']['decks'][1]['playing'] = False
                if change=='detached': session.update(rollingQueue=None)
                folder = {'id':locator_digest('different folder')} if change=='folder race' else session.folder
                client = Mock(catalog_step_budget=lambda seconds:nullcontext())
                with (patch.object(session.catalog,'folder',return_value=folder),
                      patch.object(session.catalog,'search') as search,
                      patch.object(session,'execute') as execute):
                    session.service_catalog(client,80)
                self.assertTrue(job.done)
                search.assert_not_called()
                execute.assert_not_called()
                self.assertIs(session.state['queuedUpdate'],draft)

    def renewed_tail_catalog(self):
        from functools import partial

        session,source,roller,clock,_ = self.expired_ordinary_tail()
        with patch('hyphy_engine.vdj_session.CatalogSearch',partial(CatalogSearch,clock=lambda:clock[0])):
            roller.tick(session,80,tail_runway=80)
            source.future.set_result(({'artist':'Fresh Artist','title':'Fresh Recording'},))
            roller.tick(session,80,tail_runway=80)
        fresh = catalog_track('fresh-tail','Fresh Recording','Fresh Artist')
        fresh['engine']['folder_id'] = session.folder['id']
        return session,roller,clock,fresh

    def scan_renewed_tail(self, session, clock, fresh, *, selected_id=None, selected_folder=None):
        job = session.catalog_job
        picked = {'metadata':fresh,'id':selected_id or fresh['engine']['selection_id'],'artist':fresh['artist'],
                  'folder':selected_folder or session.folder}
        client = Mock(catalog_step_budget=lambda seconds:nullcontext())
        with (patch.object(session.catalog,'folder',return_value=session.folder),
              patch.object(session.catalog,'search'), patch.object(session.catalog,'reset'),
              patch.object(session.catalog,'selected',return_value=picked), patch.object(session.catalog,'advance'),
              patch.object(session,'execute') as execute):
            session.service_catalog(client,80)
            clock[0] += session.catalog.settle_seconds+.01
            session.service_catalog(client,80)
            job.position = job.max_rows-1
            session.service_catalog(client,80)
        self.assertTrue(job.done)
        execute.assert_not_called()
        return job

    def test_renewed_tail_requires_fresh_exact_recording_body_before_staging(self):
        for change in ('foreign cache','foreign source','changed selected folder','changed selected ID',
                       'modified after scan','changed provider after scan','exact normalized body'):
            with self.subTest(change=change), patch('hyphy_engine.hyphy_curator_refill.Thread'):
                session,roller,clock,fresh = self.renewed_tail_catalog()
                if change=='foreign cache':
                    foreign = {**fresh,'title':'Wrong Recording','artist':'Unrelated Credit'}
                    session.update(candidates=[*session.state['order'],foreign])
                if change=='foreign source': fresh['engine']['folder_id'] = locator_digest('foreign source')
                folder = {'id':locator_digest('foreign selected folder')} if change=='changed selected folder' else None
                selection = locator_digest('another recording') if change=='changed selected ID' else None
                job = self.scan_renewed_tail(session,clock,fresh,selected_folder=folder,selected_id=selection)
                conflicted = change in ('foreign cache','foreign source','changed selected folder','changed selected ID')
                self.assertEqual(job.matched,0 if conflicted else 1)
                self.assertEqual(job.ordinary_tail_witness is None,conflicted)
                if change=='foreign cache': self.assertIn(fresh['id'],job.seen)
                if change=='modified after scan':
                    session.state['candidates'][-1]['title'] = 'Wrong Recording'
                if change=='changed provider after scan':
                    session.state['candidates'][-1]['catalog'] = {'provider':'foreign','track_id':'metadata-only'}
                if change=='exact normalized body':
                    session.state['candidates'][-1]['title'] = 'FRESH recording'
                roller.tick(session,80,tail_runway=80)
                queued = session.state['queuedUpdate']
                if change=='exact normalized body':
                    self.assertEqual(queued['ordinaryTailScope']['trackId'],fresh['id'])
                else:
                    self.assertIsNone(queued)
                    self.assertEqual(session.state['rollingQueue']['status'],'held')
                self.assertTrue(session.state['telemetry']['decks'][1]['playing'])

    def test_renewed_tail_draft_revokes_without_removing_an_operator_sibling(self):
        for change in ('direction','cache body','draft body','partial body'):
            with self.subTest(change=change), patch('hyphy_engine.hyphy_curator_refill.Thread'):
                session,roller,clock,fresh = self.renewed_tail_catalog()
                self.scan_renewed_tail(session,clock,fresh)
                manual = catalog_track('manual-tail','Operator Recording','Operator Artist')
                manual['engine']['folder_id'] = session.folder['id']
                session.state['candidates'].append(manual)
                roller.tick(session,80,tail_runway=80)
                draft = session.state['queuedUpdate']
                self.assertEqual(draft['ordinaryTailScope']['trackId'],fresh['id'])
                committed = [row['id'] for row in session.state['order']]
                session.revise_queue([*committed,fresh['id'],manual['id']], source='operator')
                edited = session.state['queuedUpdate']
                self.assertEqual(edited['sourceById'],{fresh['id']:'planner',manual['id']:'operator'})
                self.assertTrue(session.queue_revision_authorized(edited))
                if change=='direction': session.update(agentDirection='Play a different style.')
                if change=='cache body': session.state['candidates'][-2]['artist'] = 'Unexpected Credit'
                if change=='draft body': edited['tracks'][len(committed)]['title'] = 'Unexpected Recording'
                if change=='partial body':
                    edited['partialTracks'] = [*edited['tracks'][:len(committed)],{**fresh,'remix':'Foreign Edition'}]
                self.assertFalse(session.queue_revision_authorized(edited))
                with self.assertRaises(TimedRefillRevoked):
                    session.require_queue_revision(edited['id'])
                edited['status'] = 'ready'
                self.assertIsNone(session.adopt_queue(session.state['index'],expected_revision=edited['id']))
                session.retire_stale_queue_revision()
                remaining = session.state['queuedUpdate']
                self.assertEqual([row['id'] for row in remaining['tracks']],[*committed,manual['id']])
                self.assertEqual(remaining['sourceById'],{manual['id']:'operator'})
                self.assertNotIn('ordinaryTailScope',remaining)
                self.assertTrue(roller.ordinary_tail_retry.closed)

    def test_ordinary_tail_keeps_runway_for_the_exact_pending_curator_request(self):
        session, tail, source, roller, clock = self.ordinary_curator_tail(index=0)
        order = session.snapshot()['order']
        next_track = catalog_track('late-successor','Next Recording','New Artist')
        next_track['engine']['folder_id'] = session.folder['id']
        selected = {'id':next_track['engine']['selection_id'], 'artist':'New Artist', 'metadata':next_track}
        outgoing = {'id':tail['id'], 'position':27.36, 'beatPosition':57, 'bpm':125}
        from hyphy_engine.copilot_commands import continuation_runway
        verified = continuation_runway(session.state['analysis'],outgoing)
        with patch('hyphy_engine.hyphy_curator_refill.Thread'):
            roller.tick(session,25)
            self.assertEqual(session.state['rollingQueue'], {'status':'searching','reason':'curator-pending'})
            self.assertIsNone(session.catalog_job)
            session.update(index=1)  # The same planned order advanced to its final recording.
            clock[0] += 17
            source.future.set_result(({'artist':'New Artist','title':'Next Recording'},))

            roller.tick(session,5.88)
            self.assertIsNone(session.catalog_job)  # The native search floor still applies.
            runway = min(verified,session.final_preparation_runway(tail,1,outgoing))
            self.assertGreater(runway,90)
            roller.tick(session,runway)
            self.assertEqual(session.catalog_job.terms,['New Artist Next Recording'])
            session.catalog_job.clock = lambda:clock[0]
            session.catalog_job.deadline = clock[0] + session.catalog_job.seconds
            with (patch.object(session.catalog,'folder',return_value=session.folder),
                  patch.object(session.catalog,'search'),
                  patch.object(session.catalog,'reset'),
                  patch.object(session.catalog,'selected',return_value=selected),
                  patch.object(session.catalog,'advance'),
                  patch.object(session,'send') as send):
                for _ in range(8):
                    session.service_catalog(None,runway)
                    clock[0] += .4
                    if session.catalog_job.done:
                        break
                roller.tick(session,runway)
            send.assert_not_called()

        self.assertEqual(session.state['queuedUpdate']['rollingTrackId'],next_track['id'])
        self.assertEqual(session.state['queuedUpdate']['protectedIds'],[row['id'] for row in order])
        self.assertEqual(session.state['order'],order)
        self.assertEqual(session.state['index'],1)
        self.assertEqual(session.state['phase'],'playing')

    def test_ordinary_tail_rejects_an_expired_or_replaced_curator_reservation(self):
        for change in ('expired','folder','run','direction','ownership','cleanup'):
            with self.subTest(change=change), patch('hyphy_engine.hyphy_curator_refill.Thread'):
                session, tail, source, roller, clock = self.ordinary_curator_tail(index=0)
                roller.tick(session,25)
                request = source.future
                self.assertEqual(session.state['rollingQueue'].get('reason'),'curator-pending')
                if change=='expired':
                    clock[0] += PENDING_LOOKUP_SECONDS
                    request.set_result(({'artist':'New Artist','title':'Next Recording'},))
                elif change=='folder':
                    session.folder = {'id':locator_digest('replacement catalog')}
                elif change=='run':
                    session.update(startedAt=2)
                elif change=='direction':
                    session.update(agentDirection='switch to deep house')
                elif change=='ownership':
                    session.state['copilot']['command'] = {'id':'go','action':'go','status':'pending'}
                else:
                    session.update(resumeBlocked=True)
                roller.tick(session,25)
                self.assertEqual(session.state['rollingQueue']['status'],'held')
                self.assertIs(source.future,request)
                self.assertEqual(session.final_preparation_runway(tail,1,{'position':27.36}),0)
                if not request.done():
                    request.set_result(({'artist':'New Artist','title':'Next Recording'},))
                # The penultimate record still has native runway. Subsequent
                # ticks must neither revive this request nor start one while
                # an operator control or recovery check still owns the queue.
                for _ in range(2):
                    roller.tick(session,25)
                    self.assertIsNone(session.catalog_job)
                    self.assertIsNone(session.state['queuedUpdate'])
                if change in ('ownership','cleanup'):
                    self.assertIs(source.future,request)
                else:
                    self.assertIsNot(source.future,request)

    def test_ordinary_reserved_native_job_rechecks_authority_before_search(self):
        for change in ('cached folder','native folder','run','direction','ownership','confirmed control',
                       'cleanup','hold','order','deadline'):
            with self.subTest(change=change), patch('hyphy_engine.hyphy_curator_refill.Thread'):
                session, _, source, roller, clock = self.ordinary_curator_tail(index=0)
                roller.tick(session,25)
                source.future.set_result(({'artist':'New Artist','title':'Next Recording'},))
                roller.tick(session,25)
                job = session.catalog_job
                self.assertEqual(job.terms,['New Artist Next Recording'])
                job.clock = lambda:clock[0]
                job.deadline = clock[0] + job.seconds
                native_folder = session.folder
                changed_folder = {'id':locator_digest('replacement catalog')}
                if change=='cached folder':
                    session.folder = changed_folder
                elif change=='native folder':
                    native_folder = changed_folder
                elif change=='run':
                    session.update(startedAt=2)
                elif change=='direction':
                    session.update(agentDirection='switch to deep house')
                elif change=='ownership':
                    session.state['copilot']['command'] = {'id':'go','action':'go','status':'pending'}
                elif change=='confirmed control':
                    session.state['copilot']['command'] = {'id':'go','action':'go','status':'confirmed'}
                elif change=='cleanup':
                    session.update(resumeBlocked=True)
                elif change=='hold':
                    session.state['copilot']['held'] = True
                elif change=='order':
                    session.update(order=session.state['order'][:1])
                else:
                    clock[0] += job.seconds
                with (patch.object(session.catalog,'folder',return_value=native_folder),
                      patch.object(session.catalog,'search') as search,
                      patch.object(session,'send') as send):
                    session.service_catalog(None,25)
                    search.assert_not_called()
                    send.assert_not_called()
                self.assertTrue(job.done)
                self.assertIsNone(session.state['queuedUpdate'])

    def test_expired_ordinary_reservation_leaves_an_independent_catalog_job(self):
        session, _, source, roller, clock = self.ordinary_curator_tail(index=0)
        with patch('hyphy_engine.hyphy_curator_refill.Thread'):
            roller.tick(session,25)
            session.discover_more('independent import')
            job = session.catalog_job
            source.future.set_result(({'artist':'New Artist','title':'Next Recording'},))
            clock[0] += PENDING_LOOKUP_SECONDS
            roller.tick(session,25)
            roller.tick(session,25)
        self.assertIs(session.catalog_job,job)
        self.assertFalse(job.done)
        with (patch.object(session.catalog,'folder',return_value=session.folder),
              patch.object(session.catalog,'search') as search):
            session.service_catalog(None,25)
        self.assertEqual(search.call_args.args[1],'independent import')

    def test_ordinary_tail_does_not_act_on_a_completed_lookup_after_stop_or_hold(self):
        for action in ('stop','hold'):
            with self.subTest(action=action), patch('hyphy_engine.hyphy_curator_refill.Thread'):
                session, _, source, roller, _ = self.ordinary_curator_tail()
                roller.tick(session,25)
                if action=='stop':
                    session.stop()
                else:
                    session.state['copilot']['held'] = True
                source.future.set_result(({'artist':'New Artist','title':'Next Recording'},))
                with patch.object(session,'discover_more') as discover:
                    roller.tick(session,25)
                discover.assert_not_called()
                self.assertIsNone(session.catalog_job)
                self.assertIsNone(session.state['queuedUpdate'])

    def test_timed_final_record_waits_for_current_curator_hints_with_safe_runway(self):
        native = self.timed_set(['a', 'b'], index=1, seen=[])
        self.session.state['analysis'] = {'tracks': [{**native['b'], 'duration': 539.005}]}
        now = [10]
        relation_cache = Mock()
        relation_cache.get.return_value.status = 'unavailable'
        worker = HyphyCuratorRefill(enabled=True, clock=lambda: now[0], artist_relations=relation_cache)
        roller = RollingQueue(worker)
        roller.timed_scope = timed_catalog_scope(self.session.snapshot(), self.session.folder)
        roller.searched.update({'fixture artist', 'house'})
        previous_catalog = self.session.catalog_job

        with (patch('hyphy_engine.hyphy_curator_refill.Thread'),
              patch('hyphy_engine.rolling_queue.DISCOVERY.hints', return_value=())):
            roller.tick(self.session, 35)
            self.assertEqual(self.session.state['rollingQueue'], {'status': 'searching', 'reason': 'curator-pending'})
            self.assertIs(self.session.catalog_job, previous_catalog)
            self.assertGreater(self.session.final_preparation_runway(native['b'], 1, {'position': 123.072}), 300)

            future_start = self.session.snapshot()
            self.assertFalse(worker.pending_hints({**future_start, 'startedAt': 2}, future_start['order'], 'house'))
            self.assertFalse(worker.pending_hints(future_start, future_start['order'], 'gospel'))
            revoked = {**future_start, 'copilot': {**future_start['copilot'], 'selectionEpoch': 1}}
            self.assertFalse(worker.pending_hints(revoked, future_start['order'], 'house'))
            worker.future.set_result(({'artist': 'New Artist', 'title': 'New Recording'},))
            # The result may complete before this worker can consume it.
            self.assertTrue(worker.pending_hints(future_start, future_start['order'], 'house'))
            roller.tick(self.session, 35)

        self.assertFalse(worker.pending_hints(future_start, future_start['order'], 'house'))
        self.assertEqual(self.session.catalog_job.terms, ['New Artist New Recording'])
        self.assertEqual(self.session.state['rollingQueue']['status'], 'searching')
        self.assertIsNone(self.session.state['queuedUpdate'])

    def test_timed_final_record_does_not_wait_for_an_overdue_curator_lookup(self):
        self.timed_set(['a', 'b'], index=1, seen=[])
        now = [10]
        relation_cache = Mock()
        relation_cache.get.return_value.status = 'unavailable'
        worker = HyphyCuratorRefill(enabled=True, clock=lambda: now[0], artist_relations=relation_cache)
        roller = RollingQueue(worker)
        roller.timed_scope = timed_catalog_scope(self.session.snapshot(), self.session.folder)
        roller.searched.update({'fixture artist', 'house'})
        with (patch('hyphy_engine.hyphy_curator_refill.Thread'),
              patch('hyphy_engine.rolling_queue.DISCOVERY.hints', return_value=())):
            roller.tick(self.session, 35)
            now[0] += PENDING_LOOKUP_SECONDS
            roller.tick(self.session, 35)
        self.assertEqual(self.session.state['rollingQueue']['status'], 'held')
        self.assertIsNone(self.session.state['queuedUpdate'])

    def test_timed_refill_uses_distinct_catalog_credit_before_shared_credit(self):
        rows = [{**track(key, bpm=120), 'artist': artist, 'genre': 'Christian'} for key, artist in (
            ('a', 'Forrest Frank'), ('b', 'Jordan & Joy'), ('c', 'Jordan & New Friend'),
            ('d', 'Unrelated Artist'), ('e', 'Unrelated Artist feat. Sam'), ('f', 'Joy & Producer'))]
        native = self.timed_set(['a', 'b'], rows=rows, seen=['c', 'd', 'e', 'f'])
        # The ranker alone prefers a shared credit and would follow a fresh
        # artist with a second recording by the same fresh artist.
        order = [native[key] for key in ('c', 'd', 'e', 'f')]
        with patch('hyphy_engine.rolling_queue.rank_candidates', return_value=(order, {row['id']: {} for row in order})):
            RollingQueue().tick(self.session, 35)
        staged = self.session.state['queuedUpdate']
        self.assertEqual(staged['rollingTrackIds'], [native['d']['id'], native['c']['id']])
        self.assertEqual(staged['protectedIds'], [native[key]['id'] for key in ('a', 'b')])
        events = [row['musicEvidence'] for row in self.session.state['events'] if 'musicEvidence' in row]
        self.assertEqual([row['adjacentCreditOverlap'] for row in events], [[], []])

    def test_timed_refill_retries_a_distinct_recording_after_a_compatible_bridge(self):
        rows = [{**track(key, bpm=bpm), 'artist': artist} for key, artist, bpm in (
            ('a', 'Artist A', 125), ('b', 'Artist B', 125), ('c', 'Artist C', 136.3),
            ('d', 'Artist D', 125), ('e', 'Artist D feat. Artist E', 125))]
        native = self.timed_set(['a', 'b'], rows=rows, seen=['c', 'd', 'e'])
        prefix = self.session.state['order']
        self.session.state['executionPlan']['tempoSchedule'] = tempo_planner.estimate(prefix)
        ranked = [native[key] for key in ('c', 'd', 'e')]
        with (patch('hyphy_engine.rolling_queue.rank_candidates', return_value=(ranked, {row['id']: {} for row in ranked})),
              patch.object(self.session, 'revise_queue', wraps=self.session.revise_queue) as stage):
            RollingQueue().tick(self.session, 35)
        self.assertEqual([call.args[0][-1] for call in stage.call_args_list], [native[key]['id'] for key in 'cdc'])
        self.assertEqual(self.session.state['queuedUpdate']['rollingTrackIds'], [native[key]['id'] for key in 'dc'])

    def exhaust_timed_exact_leads(self, roller, leads):
        session = self.session
        for lead in leads:
            roller.hyphy_curator.hints.return_value = (lead,)
            roller.tick(session, 30)
            job = session.catalog_job
            self.assertEqual(job.terms, [lead['artist']+' '+lead['title']])
            self.assertTrue(job.rolling_identity[3])
            self.assertEqual((job.target, job.max_rows, job.seconds), (4,12,18))
            job.phase = 'read'
            # VirtualDJ can return plausible but different recordings for a
            # public title. Exercise catalog admission instead of setting a
            # miss flag on the queue planner.
            misses = []
            for index in range(12):
                row = catalog_track(f'native-decoy-{index}', f'Different Recording {index}', lead['artist'])
                row['engine']['folder_id'] = session.folder['id']
                misses.append(row)
            self.read_timed_catalog_rows(misses)
            self.assertEqual((job.examined,job.matched,job.done),(12,0,True))

    def read_timed_catalog_rows(self, rows, *, lookahead_seconds=0, exact=False):
        session = self.session
        client = Mock(catalog_step_budget=Mock(side_effect=lambda _:nullcontext()))
        options = {'lookahead_seconds':lookahead_seconds}
        if session.catalog_job.timed_tail_retry_scope is not None:
            options['explicit_retry_deadline'] = time.monotonic()+30
        with (patch.object(session.catalog,'folder',return_value=session.folder),
              patch.object(session.catalog,'selected',side_effect=[
                  {'id':row['engine']['selection_id'] if exact else row['id'],
                   'artist':row['artist'],'metadata':row} for row in rows]),
              patch.object(session,'send') as send):
            for _ in rows:
                session.service_catalog(client,30,**options)
            self.assertTrue(all(call.args[1].startswith('browser_') for call in send.call_args_list))
        return client

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_explicit_timed_genre_finds_a_successor_while_the_next_track_is_cued(self):
        rows = [{**track(key),'artist':artist,'genre':'Funky House','duration':300}
                for key,artist in (('a','Opener'),('b','Prepared'),('c','Next Artist'))]
        successor = catalog_track('netsearch://bp123','Next Record','Next Artist',remix='Original Mix')
        rows[2].update({key:value for key,value in successor.items() if key not in ('id','genre')},
                       catalog={'provider':'beatport','track_id':'123'})
        native = self.timed_set(['a','b'],rows=rows,seen=[])
        session = self.session
        ids = [native[key]['id'] for key in 'abc']
        session.state['executionPlan']['orderIds'] = ids[:2]
        session.update(curatorOpeningGenres=['funky house'],entryCadence=[30]*2,telemetry={
            'sampledAt':time.time(),'crossfader':0,'decks':[
                {'deck':1,'id':ids[0],'playing':True},
                {'deck':2,'id':ids[1],'playing':False}]})
        curator = Mock(enabled=True)
        curator.hints.return_value = (
            {'artist':'Other Artist','title':'Wrong Genre','genres':('Tech House',)},
            {'artist':'Next Artist','title':'Next Record','version':'Original Mix',
             'genres':('Funky House',),'native_reference':('beatport','123')},
        )
        roller = RollingQueue(curator)

        roller.tick(session,28,lookahead_seconds=28)
        job = session.catalog_job
        self.assertEqual((job.terms,job.target,job.max_rows,job.seconds),(['Next Record'],1,8,8))
        self.assertEqual(job.timed_scope,timed_catalog_scope(session.snapshot(),session.folder))
        self.assertIsInstance(job.early_native_authority,tuple)
        self.assertEqual(roller.exact_native_misses,0)
        self.assertIsNone(session.state['queuedUpdate'])
        self.assertIs(curator.hints.call_args.kwargs['crate'],session.crate)

        job.phase = 'read'
        self.read_timed_catalog_rows([{**native['c'],'genre':'Tech House'},native['c']],lookahead_seconds=28)
        self.assertEqual((job.examined,job.seen,job.done),(2,{ids[2]},True))
        roller.tick(session,27,lookahead_seconds=27)
        pending = session.state['queuedUpdate']
        self.assertEqual(pending['rollingTrackId'],ids[2])
        self.assertEqual(pending['protectedIds'],ids[:2])
        self.assertEqual(pending['status'],'needs-analysis')
        self.assertEqual(session.state['index'],0)

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_broad_timed_dance_brief_admits_a_compatible_subgenre(self):
        rows = [{**track(key),'artist':artist,'genre':genre,'duration':300}
                for key,artist,genre in (('a','Opening Artist','Dance'),('b','Next Artist','Dance'),
                                         ('c','Eurodance Artist','Eurodance'))]
        native = self.timed_set(['a','b'],rows=rows,seen=[],index=1)
        session = self.session
        session.update(curatorOpeningGenres=['dance'],entryCadence=[30])
        curator = Mock(enabled=True)
        curator.hints.return_value = ()
        roller = RollingQueue(curator)

        roller.tick(session,35,tail_runway=35)
        job = session.catalog_job
        self.assertEqual(job.terms,['dance'])
        job.phase = 'read'
        self.read_timed_catalog_rows([native['c']],lookahead_seconds=0)
        self.assertEqual(job.seen,{native['c']['id']})
        roller.tick(session,35,tail_runway=35)
        self.assertEqual(session.state['queuedUpdate']['rollingTrackId'],native['c']['id'])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_explicit_timed_genre_pages_native_results_while_public_discovery_is_pending(self):
        rows = [{**track(key),'artist':artist,'genre':genre,'duration':300}
                for key,artist,genre in (('a','Opener','Funky House'),('b','Tail Artist','Funky House'),
                                         ('c','Other Artist','Tech House'),('d','Next Artist','Funky House'))]
        native = self.timed_set(['a','b'],rows=rows,seen=[],index=1)
        session = self.session
        session.update(curatorOpeningGenres=['funky house'],entryCadence=[30]*2)
        curator = Mock(enabled=True)
        curator.hints.return_value = ()
        curator.pending_hints.return_value = True
        roller = RollingQueue(curator)

        roller.tick(session,30,lookahead_seconds=0)
        job = session.catalog_job
        self.assertEqual((job.terms,job.max_rows),(['funky house'],8))
        self.assertGreater(job.deadline,job.clock())
        job.phase = 'read'
        client = self.read_timed_catalog_rows([native['c'],native['d']])
        self.assertEqual((job.examined,job.seen,job.done),(2,{native['d']['id']},True))
        self.assertEqual(len(client.catalog_step_budget.call_args_list),2)
        self.assertIsNone(session.state['queuedUpdate'])
        roller.tick(session,27)
        self.assertEqual(session.state['queuedUpdate']['rollingTrackId'],native['d']['id'])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_distinct_refill_excludes_the_exact_manual_program_and_its_other_edition(self):
        rows=[{**track(key),'title':title,'artist':artist,'genre':'Funky House','duration':300}
              for key,title,artist in (
                  ('a','New claimed opener','Opener'),('b','Ready follow-up','Prepared'),
                  ('c','Manual record','Manual artist'),('d','Manual record (Extended Mix)','Manual artist'),
                  ('e','Different work','Different artist'))]
        for index,row in enumerate(rows,1):
            row['catalog']={'provider':'beatport','track_id':str(index)}
            row['engine']={'selection_id':locator_digest(f'netsearch://bp{index}')}
        rows[3]['remix']='Extended Mix'
        native=self.timed_set(['a','b'],rows=rows,seen=['c','d','e'],index=1)
        self.session.update(curatorOpeningGenres=['funky house'],entryCadence=[30,60])
        roller=RollingQueue(Mock(enabled=True,hints=Mock(return_value=()),pending_hints=Mock(return_value=False)))
        roller.remember_manual_program(native['c'])
        self.assertTrue(roller.repeats_manual_program({'id':'virtualdj:'+locator_digest('netsearch://ap77'),
            'title':'Manual record','artist':'Manual artist','catalog':{'provider':'apple-music','track_id':'77'}}))
        accepts=roller.fresh_native_supply(self.session.state,self.session.state['order'],'house',
                                          self.session.folder['id'],self.session.loader.namespace)
        self.assertEqual([key for key in 'cde' if accepts(native[key])],['e'])
        order=[native[k]['id'] for k in 'ab']
        self.session.state['executionPlan']['orderIds']=order
        roller.tick(self.session,35,tail_runway=35)
        self.assertEqual(self.session.state['queuedUpdate']['rollingTrackId'],native['e']['id'])
        self.assertEqual([row['id'] for row in self.session.state['order']],order)

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_timed_disco_reuses_verified_composite_tags_without_artist_or_work_repeats(self):
        composite = 'Nu Disco / Disco'
        rows = []
        for number, (key, artist, genre) in enumerate((
                ('a','Opening Artist',composite), ('b','Tail Artist',composite),
                ('c','Nu Disco Artist','Nu Disco'), ('d','Tail Artist feat. Guest',composite),
                ('e','Opening Artist',composite), ('f','Wrong Tag Artist','Nu Disco / House'),
                ('g','New Artist',composite)),1):
            digest = locator_digest(f'netsearch://bp{number}')
            rows.append({**track(key),'artist':artist,'genre':genre,'duration':300,
                         'catalog':{'provider':'beatport','track_id':str(number)},
                         'engine':{'selection_id':digest}})
        rows[4].update(title='A (Extended Mix)',remix='Extended Mix')
        native = self.timed_set(['a','b'],rows=rows,seen=[],index=1)
        session = self.session
        session.update(curatorOpeningGenres=['disco'],entryCadence=[30,60])
        curator = Mock(enabled=True,hints=Mock(return_value=()),pending_hints=Mock(return_value=True))
        roller = RollingQueue(curator)

        roller.tick(session,35,tail_runway=35)
        page = session.catalog_job
        self.assertEqual(page.terms,['disco'])
        self.assertEqual(page.required_folder,session.folder['id'])
        page.phase = 'read'
        self.read_timed_catalog_rows([native[key] for key in 'cdefg'])
        self.assertEqual(page.seen,{native['g']['id']})
        roller.tick(session,34,tail_runway=34)
        pending = session.state['queuedUpdate']
        self.assertEqual(pending['rollingTrackId'],native['g']['id'])
        self.assertEqual(pending['tracks'][-1]['genre'],composite)
        self.assertEqual(pending['protectedIds'],[native[key]['id'] for key in 'ab'])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_timed_genre_tail_yields_fresh_exact_leads_to_native_pages(self):
        rows = []
        for number, (key, artist, genre, provider, prefix) in enumerate((
                ('a','Opener','Funky House','beatport','bp'),
                ('b','Tail Artist','Funky House','beatport','bp'),
                ('c','Wrong Genre','Tech House','beatport','bp'),
                ('d','Tail Artist feat. Another','Funky House','beatport','bp'),
                ('e','Opener','Funky House','beatport','bp'),
                ('f','Foreign Artist','Funky House','apple-music','ap'),
                ('g','Next Artist','Funky House','beatport','bp'),
        ), 1):
            rows.append({**track(key),'artist':artist,'genre':genre,'duration':300,
                         'catalog':{'provider':provider,'track_id':str(number)},
                         'engine':{'selection_id':locator_digest(f'netsearch://{prefix}{number}')}})
        rows[1]['label'] = 'Verified Label'
        rows[4].update(title='A (Extended Mix)',remix='Extended Mix')
        native = self.timed_set(['a','b'],rows=rows,seen=[],index=1)
        session = self.session
        session.update(curatorOpeningGenres=['funky house'],entryCadence=[30,60])
        curator = Mock(enabled=True, pending_hints=Mock(return_value=True))
        roller = RollingQueue(curator)

        for artist in ('First Public Artist', 'Second Public Artist'):
            curator.hints.return_value = ({'artist':artist,'title':'Youth','genres':['Funky House'],
                                            'public_reference':('itunes-store','789'),
                                            'source_url':'https://music.apple.com/us/song/789'},)
            roller.tick(session,40)
            job = session.catalog_job
            self.assertEqual(job.terms,[f'{artist} Youth'])
            self.assertFalse(job.matches_rolling_seed(native['g']))
            self.assertIsNone(job.rolling_identity[-1])
            job.phase = 'read'
            self.read_timed_catalog_rows([native['c']] * 3)
            self.assertTrue(job.done)
            self.assertFalse(job.matched)

        # Another public batch is ready, but it cannot use the next window.
        curator.hints.return_value = ({'artist':'Third Public Artist','title':'New lead','genres':['Funky House']},)
        roller.tick(session,40)
        page = session.catalog_job
        self.assertEqual(page.terms,['funky house'])
        self.assertEqual(session.state['rollingQueue']['reason'],'native-style-page')
        self.assertEqual(page.required_folder,session.folder['id'])
        page.phase = 'read'
        client = Mock(catalog_step_budget=Mock(side_effect=lambda _:nullcontext()))
        with (patch.object(session.catalog,'folder',return_value=session.folder),
              patch.object(session.catalog,'selected',return_value=None)):
            session.service_catalog(client,40)
        self.assertTrue(page.genre_page_exhausted)

        roller.tick(session,40)
        page = session.catalog_job
        self.assertEqual(page.terms,['Verified Label'])
        self.assertEqual(page.genre_page_start,0)
        self.assertTrue(page.rolling_accepts(native['g']))
        self.assertFalse(page.rolling_accepts({**native['g'],'engine':{
            **native['g']['engine'],'folder_id':locator_digest('another folder')}}))
        page.phase = 'read'
        self.read_timed_catalog_rows([native[key] for key in 'cdefg'])
        self.assertEqual(page.seen,{native['g']['id']})
        roller.tick(session,35)
        queued = session.state['queuedUpdate']
        self.assertEqual(queued['rollingTrackId'],native['g']['id'])
        self.assertEqual(queued['protectedIds'],[native[key]['id'] for key in 'ab'])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_timed_opening_genre_page_confirms_empty_results_without_reading_a_row(self):
        self.timed_set(['a','b'],seen=[],index=1)
        session = self.session
        session.update(curatorOpeningGenres=['house'])
        curator = Mock(enabled=True,hints=Mock(return_value=()))
        RollingQueue(curator).tick(session,30)
        page = session.catalog_job
        self.assertTrue(page.timed_opening_genre_page())
        clock = [4.]
        page.clock = lambda:clock[0]
        page.deadline = clock[0]+8
        page.phase = 'settle'
        client = Mock(catalog_step_budget=Mock(side_effect=lambda _:nullcontext()))

        with (patch.object(session.catalog,'folder',return_value=session.folder),
              patch.object(session.catalog,'count',return_value=0) as count,
              patch.object(session.catalog,'selected') as selected,
              patch.object(session.catalog,'reset') as reset):
            session.service_catalog(client,30)
            self.assertFalse(page.done)
            self.assertEqual(page.phase,'confirm-page-size')
            clock[0] = 4.25
            session.service_catalog(client,30)
            self.assertEqual(count.call_count,2)
            selected.assert_not_called()
            reset.assert_not_called()
        self.assertTrue(page.genre_page_exhausted)
        self.assertTrue(page.done)
        self.assertEqual(page.examined,0)
        self.assertIsNone(page.genre_page_unavailable)
        self.assertEqual(session.state['phase'],'playing')

    def exhausted_explicit_genre_tail(self, *, penultimate=False, request=None, cadence=None):
        session = self.session
        rows = [{**track(key),'artist':artist,'genre':genre,'duration':300,
                 'catalog':{'provider':provider,'track_id':str(number)},
                 'engine':{'selection_id':locator_digest(f'netsearch://{prefix}{number}')}}
                for number,(key,artist,genre,provider,prefix) in enumerate((
                    ('a','Opener feat. Guest, Another','Funky House','beatport','bp'),
                    ('b','CURRENT LABEL','Funky House','beatport','bp'),
                    ('c','Replacement','Funky House','beatport','bp'),
                    ('d','Wrong Genre','Tech House','beatport','bp'),
                    ('x','Wrong Provider','Funky House','apple-music','ap'),
                ),1)]
        rows[0]['label'] = 'Opener Label'
        rows[1]['label'] = 'Current Label'
        native = self.timed_set(['a','b'],rows=rows,seen=[],index=0 if penultimate else 1)
        if cadence is not None:
            session.update(entryCadence=cadence)
        session.update(curatorOpeningGenres=['funky house'],mixStyle='phrase',analysis={'tracks':[
            {'id':native['b']['id'],'duration':300,'cueCandidates':[
                {'exitBeat':400,'endBeat':432,'maxBlendBeats':32,'replayVerified':True}]}]})
        if request:
            ids = [native[key]['id'] for key in 'ab']
            session.state['analysis']['tracks'].insert(0,{'id':ids[0],'duration':300})
            session.update(agentDirection=request,
                startup={'id':'start','status':'ready','playingAt':1,'openingId':ids[0]},
                transitions=[{'from':ids[0],'to':ids[1],'verified':True}],
                executionPlan={'id':'plan','applied':True,'targetBpm':125,'orderIds':ids,
                    'tempoSchedule':[{'trackId':identity,'fromBpm':125,'toBpm':125,
                        'startOffsetBeats':4,'durationBeats':0,'settleBeats':8,'maxPitchPercent':8}
                        for identity in ids]},
                candidates=[native[key] for key in 'ab'])
        roller = RollingQueue(Mock(enabled=True,hints=Mock(return_value=())))
        if request:
            curator = roller.hyphy_curator
            submitted = set()

            def submit(*args, scope, **kwargs):
                submitted.add(scope)
                return ()

            def archive_status(scope):
                if scope not in submitted:
                    return 'available'
                return 'complete' if curator.completed_archive_native_hints.return_value else 'pending'

            curator.ready_archive_native_hints.side_effect = submit
            curator.completed_archive_native_hints.return_value = ()
            curator.archive_native_lookup_status.side_effect = archive_status
        roller.tick(session,45)
        page = session.catalog_job
        self.assertEqual(page.terms,['funky house'])
        page.phase = 'read'
        client = Mock(catalog_step_budget=Mock(side_effect=lambda _:nullcontext()))
        with (patch.object(session.catalog,'folder',return_value=session.folder),
              patch.object(session.catalog,'selected',return_value=None)):
            session.service_catalog(client,45)
        self.assertTrue(page.genre_page_exhausted)
        return roller,native,page

    @contextmanager
    def exhausted_genre_archive(self, *, cadence=None, current_frame=None):
        session = self.session
        roller,native,page = self.exhausted_explicit_genre_tail(request='Play a funky house set', cadence=cadence)
        current = {'deck':2,'id':native['b']['id'],'position':98,'beatPosition':200,'bpm':125,
                   'playing':True,'loaded':True,**(current_frame or {})}
        retired = {'deck':1,'id':native['a']['id'],'playing':False,'loaded':True}
        session.update(telemetry={'sampledAt':time.time(),'crossfader':1,'decks':[retired,current]})
        clock = [10.]
        with patch('hyphy_engine.rolling_queue.monotonic',side_effect=lambda:clock[0]):
            roller.tick(session,45,tail_runway=45)
            for _ in range(4):
                clock[0] += 9
                roller.tick(session,45,tail_runway=45)
                self.assertIsNot(session.catalog_job,page)
                page = session.catalog_job
                page.folder = session.folder
                page.examined = 8
                page.finish()
            clock[0] += 9
            roller.tick(session,45,tail_runway=45)
            self.assertTrue(roller.timed_genre_tail_retry.closed)
            self.assertEqual(session.state['rollingQueue'],{'status':'held'})
            self.assertEqual(session.final_preparation_runway(native['b'],1,current),0)
            self.assertIsNone(session.state['queuedUpdate'])
            roller.hyphy_curator.ready_archive_native_hints.reset_mock()
            roller.hyphy_curator.completed_archive_native_hints.reset_mock()
            yield roller,native,current,clock

    @staticmethod
    def held_archive_row(row):
        catalog = row['catalog']
        return ({'native_reference':(catalog['provider'],catalog['track_id']),
                 'title':row['title'],'artist':row['artist'],'version':row.get('remix')},row)

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_exhausted_genre_archived_lead_stages_one_fresh_exact_candidate_without_transport(self):
        session = self.session
        with self.exhausted_genre_archive() as (roller,native,current,clock), \
             patch.object(session,'discover_more') as search, patch.object(session,'send') as send:
            curator = roller.hyphy_curator
            old_order = session.state['order']
            page = session.catalog_job
            self.assertEqual(page.examined,8)
            self.assertEqual(page.matched,0)
            roller.tick_explicit_genre_tail(session,current,0,lookahead_seconds=0,tail_runway=45)
            self.assertIsNone(session.state['queuedUpdate'])
            curator.ready_archive_native_hints.assert_called_once()
            args = curator.ready_archive_native_hints.call_args.kwargs
            self.assertEqual(args['provider'],'beatport')
            self.assertEqual(args['excluded_ids'],{row['id'] for row in old_order})
            bad = [{**native['c'],'bpm':160},{**native['c'],'artist':'Current Label feat. Guest'},
                   {**native['c'],'title':'A'},{**native['c'],'duration':30},
                   {**native['c'],'engine':{**native['c']['engine'],'folder_id':locator_digest('another root')}}]
            alternative = {**native['c'],'title':'Later Lead','artist':'Guest Artist',
                           'catalog':{'provider':'beatport','track_id':'23'}}
            selection = locator_digest('netsearch://bp23')
            alternative.update(id='virtualdj:'+selection,engine={**native['c']['engine'],'selection_id':selection})
            curator.completed_archive_native_hints.return_value = tuple(
                self.held_archive_row(row) for row in [native['d'],native['x'],*bad,native['c'],alternative])
            clock[0] += .1
            roller.tick_explicit_genre_tail(session,current,0,lookahead_seconds=0,tail_runway=45)
            pending = session.state['queuedUpdate']
            self.assertIsNotNone(pending)
            self.assertEqual(pending['status'],'needs-analysis')
            self.assertEqual(pending['rollingTrackId'],native['c']['id'])
            self.assertEqual(pending['protectedIds'],[row['id'] for row in old_order])
            self.assertEqual(pending['tracks'][:-1],old_order)
            self.assertNotIn(alternative['id'],[row['id'] for row in session.state['candidates']])
            self.assertTrue(session.queue_revision_authorized(pending))
            self.assertEqual(pending['timedReserveScope']['source'],'curator-reference')
            self.assertEqual(session.state['rollingQueue'],{'status':'preparing','next':'C'})
            self.assertGreater(session.final_preparation_runway(native['b'],1,current),45)
            self.assertIsNone(session.adopt_queue(1))
            self.assertIs(session.state['order'],old_order)
            self.assertEqual(session.state['phase'],'playing')
            self.assertIs(session.catalog_job,page)
            curator.completed_archive_native_hints.assert_called_once_with(args['scope'])
            search.assert_not_called()
            send.assert_not_called()

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_exhausted_genre_uses_archive_ranker_and_resolves_exact_recording_without_a_catalog_read(self):
        from concurrent.futures import Future
        from hyphy_engine.background_analysis import BackgroundAnalysis
        from hyphy_engine.copilot_commands import continuation_runway
        from hyphy_engine.hyphy_curator_refill import ArchiveNativeLookup
        from hyphy_engine.record_crate import RecordCrate
        from hyphy_engine.recording_availability import RecordingAvailability
        from test_preparation_pool import PoolPeer

        session = self.session
        with self.exhausted_genre_archive() as (roller,native,current,clock):
            session.crate.close()
            session.crate = RecordCrate()
            session.availability = RecordingAvailability()
            session.crate.availability = session.availability
            self.addCleanup(session.crate.close)
            for track in native.values():
                session.crate.upsert({**track,'playback_verified':True},source='analysis',analysis='analyzed')
            curator = HyphyCuratorRefill(enabled=True,clock=lambda:clock[0],artist_relations=Mock())
            roller.hyphy_curator = curator
            older = ArchiveNativeLookup(('earlier-runway',),clock[0],Future())
            curator.archive_native_lookup = older
            with (patch.object(session,'discover_more') as search,patch.object(session,'send') as send,
                  patch.object(session.crate,'read_exact_metadata',wraps=session.crate.read_exact_metadata) as read):
                roller.tick_explicit_genre_tail(session,current,0,lookahead_seconds=0,tail_runway=45)
                self.assertIs(curator.archive_native_lookup,older)
                probe = roller.timed_genre_tail_retry.archive
                cutoff = probe.deadline
                self.assertFalse(probe.submitted)
                self.assertNotIn('held-genre-archive-search',[e.get('stage') for e in session.state['events']])
                clock[0] += .2
                older.future.set_result(())
                roller.tick_explicit_genre_tail(session,current,0,lookahead_seconds=0,tail_runway=45)
                lookup = curator.archive_native_lookup
                self.assertEqual(lookup.scope,probe.scope)
                self.assertEqual(probe.deadline,cutoff)
                self.assertTrue(probe.submitted)
                result = lookup.future.result(timeout=2)
                self.assertEqual([row['id'] for _,row in result],[native['c']['id']])
                clock[0] += .1
                roller.tick_explicit_genre_tail(session,current,0,lookahead_seconds=0,tail_runway=45)
                read.assert_called_once_with((native['c']['id'],))
                search.assert_not_called()
                send.assert_not_called()
            self.assertEqual(sum(e.get('stage')=='held-genre-archive-search' for e in session.state['events']),1)
            pending = session.state['queuedUpdate']
            self.assertEqual(pending['rollingTrackId'],native['c']['id'])
            self.assertEqual(pending['status'],'needs-analysis')
            candidate = next(row for row in session.state['candidates'] if row['id']==native['c']['id'])
            self.assertIsNot(candidate.get('playback_verified'),True)
            self.assertIsNot(pending['tracks'][-1].get('playback_verified'),True)
            self.assertIsNone(session.adopt_queue(1))
            entry = {'entryBeat':100}
            nominal = 30-(current['beatPosition']-entry['entryBeat'])*60/current['bpm']
            self.assertLess(nominal,0)
            physical = session.final_preparation_runway(native['b'],1,current)
            tail = min(physical,continuation_runway(session.state['analysis'],current))
            self.assertGreater(tail,26)
            peer = PoolPeer()
            with patch.object(BackgroundAnalysis,'step',autospec=True) as step:
                session.service_background(peer,max(nominal,physical))
            step.assert_called_once()
            child, = session.background_job.jobs
            self.assertTrue(child.require_fresh_decode)
            self.assertEqual(child.exact_preparation.value_for(native['c']['engine']['selection_id']),'netsearch://bp3')
            self.assertEqual(session.state['queuedUpdate']['status'],'analyzing')
            self.assertEqual([row['id'] for row in session.state['order']],[native[key]['id'] for key in 'ab'])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_archive_tail_replay_keeps_program_playing_until_verified_successor_adoption(self):
        for outcome in ('recover', 'different-root', 'operator-takeover'):
            with self.subTest(outcome=outcome):
                self.setUp()
                # The original cue has just passed, but the browser pages
                # finished empty with replay-verified exits still ahead.
                frame = {'beatPosition':80.77, 'position':40.78, 'controls':{'durationMs':197320}}
                with self.exhausted_genre_archive(cadence=[30, 60], current_frame=frame) as replay:
                    self.replay_archive_tail(*replay, outcome)

    def replay_archive_tail(self, roller, native, current, clock, outcome):
        from copy import deepcopy
        from hyphy_engine import copilot_commands, cue_planner
        from hyphy_engine.record_crate import RecordCrate
        from test_analysis_cleanup import CleanupPeer
        from test_cue_planner import fixture

        session = self.session
        session.crate.close()
        session.crate = RecordCrate()
        self.addCleanup(session.crate.close)
        peer = CleanupPeer()
        features, report, review = fixture(2)
        digests = {}
        for row, track in zip(report['tracks'], (native['a'], native['b']), strict=True):
            row.update(track)
            digest = track['engine']['selection_id']
            digests[digest] = digest
            row.update(duration=197.32, energyMap={'coverage':1, 'reportDigest':digest},
                       points=[{'label':'realEnd', 'seconds':197.32}])
            original = row['cueCandidates'][0]
            exits = (80, 96, 112, 128, 144, 160, 176, 192, 272, 336)
            row['cueCandidates'] = []
            for exit_beat in exits:
                entry = exit_beat - 64
                row['cueCandidates'].append({
                    **original, 'id':f'fixture-cue-{exit_beat}', 'entryBeat':entry, 'entrySeconds':entry*.48,
                    'introEndSeconds':(entry+32)*.48, 'exitBeat':exit_beat, 'exitSeconds':exit_beat*.48,
                    'endBeat':exit_beat+32, 'endSeconds':(exit_beat+32)*.48,
                })
        report['targetBpm'] = 125
        review['selections'] = [
            {'trackId':track['id'], 'candidateId':'fixture-cue-80', 'reason':'Measured fixture cue.'}
            for track in report['tracks']
        ]
        review['transitions'] = [{
            **review['transitions'][0], 'fromId':native['a']['id'], 'toId':native['b']['id'],
            'blendBeats':8,
        }]
        review['secondsBetweenEntries'] = 30
        old_order = deepcopy(session.state['order'])
        existing_plan = session.state['executionPlan']
        existing_plan['selections'] = [
            {'trackId':track['id'], **track['cueCandidates'][0]} for track in report['tracks']
        ]
        session.update(analysis=report, aiReview=review)
        old_entry = deepcopy(existing_plan['selections'][1])
        held_beat, held_position = current['beatPosition'], current['position']
        self.assertGreater(held_beat, old_entry['exitBeat'])
        interval = session.state['entryCadence'][1]
        self.assertLess((current['beatPosition']-old_entry['entryBeat'])*60/current['bpm'], interval)
        self.assertEqual(session.final_preparation_runway(native['b'], 1, current), 0)
        runway = min(session.recording_preparation_runway(native['b']['id'], current),
                     copilot_commands.continuation_runway(report, current))
        self.assertGreater(runway, 120)
        self.assertNotIn(native['c']['id'], [row['id'] for row in session.state['candidates']])
        session.crate.upsert({**native['c'], 'playback_verified':True}, source='analysis', analysis='analyzed')
        curator = HyphyCuratorRefill(enabled=True, clock=lambda:clock[0], artist_relations=Mock())
        roller.hyphy_curator = curator
        peer.values['deck 2 play'] = True
        root = session.folder
        # No live decoder or provider is consulted. The worker still claims its
        # spare, validates exact identity and binds the cue report to a new scan.
        lead = native['c']
        exact = lead['engine']['selection_id']
        locator = 'netsearch://bp3'
        fresh_digest = 'f'*64
        archived = {**lead, 'duration':197.32, 'energyMap':{'coverage':1, 'reportDigest':'a'*64},
                    'points':[{'label':'realEnd', 'seconds':197.32}]}
        measured = {**archived, 'energyMap':{'coverage':1, 'reportDigest':fresh_digest}}
        digests[exact] = fresh_digest
        successor_cues = deepcopy(report['tracks'][0]['cueCandidates'])

        def claim(client, deck, command, *, dispatch):
            self.assertEqual(deck, 3)
            self.assertFalse(client.values['deck 3 loaded'])
            return dispatch(command), True

        def load(client, deck, handle, digest, folder, target, *, dispatch, **options):
            self.assertEqual((deck, digest, folder), (3, exact, root['id']))
            self.assertEqual(handle.value_for(digest), locator)
            self.assertTrue(options['require_empty'])
            dispatch('deck 3 load fixture')
            client.values.update({'deck 3 loaded':True, 'deck 3 get_filepath':locator})

        def analyze(helper, client, row, deck, **options):
            helper.load(client, row, deck)
            return lead

        def scan(client, row, sound_end, *, deck, isolated, **options):
            self.assertEqual((deck, isolated, row['id'], sound_end), (3, True, lead['id'], 197.32))
            self.assertEqual(client.query('deck 3 volume'), 0)
            self.assertEqual(client.query('deck 3 get_filepath', 'text'), locator)
            return {'reportDigest':fresh_digest}

        with (patch.object(session, 'discover_more') as search,
              patch.object(session.catalog, 'folder', return_value=root),
              patch.object(session.loader, 'paused_target', return_value=object()),
              patch.object(session.loader, 'dispatch_restored', side_effect=load),
              patch('hyphy_engine.background_analysis.dispatch_empty_spare', side_effect=claim),
              patch('hyphy_engine.background_analysis.track_analysis',
                    side_effect=[{'tracks':[archived]}, {'tracks':[measured]}]),
              patch('hyphy_engine.background_analysis.scan_track', side_effect=scan) as decoded,
              patch.object(DJSession, 'analyze_deck', autospec=True, side_effect=analyze),
              patch.object(DJSession, 'measure_cues', return_value=successor_cues) as cues,
              patch.object(cue_planner, 'read_scan', side_effect=lambda key:({'features':features},digests[key]))):
            roller.tick_explicit_genre_tail(session, current, 0, lookahead_seconds=0, tail_runway=runway)
            lookup = curator.archive_native_lookup
            self.assertEqual([row['id'] for _,row in lookup.future.result(timeout=2)], [lead['id']])
            clock[0] += .2
            roller.tick_explicit_genre_tail(session, current, 0, lookahead_seconds=0, tail_runway=runway)
            pending = session.state['queuedUpdate']
            self.assertEqual(pending['rollingTrackId'], lead['id'])
            self.assertEqual(pending['status'], 'needs-analysis')
            self.assertIsNone(session.adopt_queue(1, expected_revision=pending['id']))
            # Keep advancing Deck B while servicing the real spare mailbox.
            started = time.monotonic()
            while session.state['queuedUpdate']['status'] in ('needs-analysis', 'analyzing'):
                elapsed = time.monotonic() - started
                self.assertLess(elapsed, 3, session.state.get('backgroundAnalysis'))
                current.update(position=held_position+elapsed, beatPosition=held_beat+elapsed*current['bpm']/60)
                session.service_background(peer, runway-elapsed)
                time.sleep(.003)
            prepared = session.state['queuedUpdate']
            self.assertEqual(prepared['status'], 'ready', prepared.get('error'))
            self.assertEqual(session.state['order'], old_order)
            self.assertEqual(prepared['prepared']['analysis']['tracks'][-1]['energyMap']['reportDigest'],
                             fresh_digest)
            decoded.assert_called_once()
            cues.assert_called_once()
            self.assertEqual(cues.call_args.kwargs['deck'], 3)
            self.assertTrue(cues.call_args.kwargs['isolated'])
            search.assert_not_called()
            if outcome == 'different-root':
                session.folder = {'id':locator_digest('another fixture root')}
            elif outcome == 'operator-takeover':
                session.state['copilot']['mode'] = 'off'
            adopted = session.adopt_queue(1, expected_revision=pending['id'])
        if outcome == 'recover':
            order, plan = adopted
            self.assertEqual(order[:2], old_order)
            self.assertEqual(order[-1]['id'], lead['id'])
            self.assertEqual(session.state['lastQueueApplication']['queueRevision'], pending['id'])
            window = copilot_commands.retime(session.snapshot(), current, plan['transitions'][1]['fadeBeats'],
                                             entry_interval=interval, actual_entry=old_entry, continuation=True)
            self.assertGreater(window['mixAtBeat'], current['beatPosition'])
            self.assertEqual(window['entryBeat'], old_entry['entryBeat'])
            self.assertLessEqual(abs(window['plannedEntryInterval']-interval), 2)
        else:
            self.assertIsNone(adopted)
            self.assertEqual(session.state['order'], old_order)
        self.assertTrue(peer.values['deck 2 play'])
        self.assertFalse(peer.values['deck 3 loaded'])
        self.assertGreater(current['beatPosition'], held_beat)
        self.assertEqual(peer.commands.count('deck 3 load fixture'), 1)
        self.assertTrue(all(command.startswith('deck 3 ') for command in peer.commands))
        self.assertNotIn('deck 3 play', peer.commands)

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_spent_archive_allows_normal_queue_tick_without_reopening_the_catalog_retry(self):
        session = self.session
        with self.exhausted_genre_archive() as (roller,_,current,clock), \
             patch.object(session,'discover_more') as search, patch.object(roller,'tick',wraps=roller.tick) as tick:
            curator = roller.hyphy_curator
            page = session.catalog_job
            roller.tick_explicit_genre_tail(session,current,0,lookahead_seconds=0,tail_runway=45)
            clock[0] += 1
            roller.tick_explicit_genre_tail(session,current,0,lookahead_seconds=0,tail_runway=45)
            clock[0] += 3
            roller.tick_explicit_genre_tail(session,current,45,lookahead_seconds=0,tail_runway=45)
            self.assertEqual(tick.call_count,3)
            tick.assert_called_with(session,45,lookahead_seconds=0,tail_runway=45)
            self.assertIs(session.catalog_job,page)
            self.assertTrue(roller.timed_genre_tail_retry.archive.finished)
            self.assertIsNone(session.state['queuedUpdate'])
            scopes = [call.kwargs['scope'] for call in curator.ready_archive_native_hints.call_args_list]
            scoped = roller.timed_genre_tail_retry.archive.scope
            self.assertEqual(scopes.count(scoped),1)
            curator.completed_archive_native_hints.assert_not_called()
            search.assert_not_called()

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_busy_archive_worker_cannot_start_a_recovery_after_its_deadline(self):
        from concurrent.futures import Future
        from hyphy_engine.hyphy_curator_refill import ArchiveNativeLookup

        session = self.session
        with self.exhausted_genre_archive() as (roller,_,current,clock):
            curator = HyphyCuratorRefill(enabled=True,clock=lambda:clock[0],artist_relations=Mock())
            older = ArchiveNativeLookup(('still-busy',),clock[0],Future())
            curator.archive_native_lookup = older
            roller.hyphy_curator = curator
            with patch.object(curator,'ready_archive_native_hints',wraps=curator.ready_archive_native_hints) as start:
                roller.tick_explicit_genre_tail(session,current,0,lookahead_seconds=0,tail_runway=45)
                probe = roller.timed_genre_tail_retry.archive
                clock[0] = probe.deadline-.01
                roller.tick_explicit_genre_tail(session,current,0,lookahead_seconds=0,tail_runway=45)
                self.assertFalse(probe.finished)
                self.assertFalse(probe.submitted)
                clock[0] = probe.deadline
                older.future.set_result(())
                roller.tick_explicit_genre_tail(session,current,0,lookahead_seconds=0,tail_runway=45)
                self.assertTrue(probe.finished)
                self.assertIs(curator.archive_native_lookup,older)
                self.assertIsNone(session.state['queuedUpdate'])
            start.assert_not_called()
            self.assertNotIn('held-genre-archive-search',[e.get('stage') for e in session.state['events']])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_exhausted_genre_archive_revokes_on_loss_of_runway_or_playback_scope(self):
        for condition in ('unread','remaining','physical-end','foreign-deck','stale-decks',
                          'slow-start','stop','root-changed','tempo-plan','request','generation','worker-replaced',
                          'expired','late-draft'):
            with self.subTest(condition=condition):
                self.setUp()
                session = self.session
                with self.exhausted_genre_archive() as (roller,native,current,clock), \
                     patch.object(session,'discover_more') as search, patch.object(session,'send') as send:
                    curator = roller.hyphy_curator
                    launch = lambda runway=45: roller.tick_explicit_genre_tail(
                        session,current,0,lookahead_seconds=0,tail_runway=runway)
                    if condition == 'unread':
                        page = session.catalog_job
                        page.native_rejections['unreadRow'] = page.examined
                    elif condition == 'physical-end':
                        current['controls'] = {'durationMs':100_000}
                    elif condition == 'foreign-deck':
                        session.state['telemetry']['decks'][0]['id'] = native['x']['id']
                    elif condition == 'stale-decks':
                        session.state['telemetry']['sampledAt'] -= 4
                    if condition == 'slow-start':
                        snapshot = session.rolling_queue_snapshot

                        def slow_snapshot():
                            clock[0] += 4
                            return snapshot()

                        with patch.object(session,'rolling_queue_snapshot',side_effect=slow_snapshot):
                            launch()
                        launch()
                    else:
                        launch(15 if condition=='remaining' else 45)
                    if condition in ('unread','remaining','physical-end','foreign-deck','stale-decks','slow-start'):
                        curator.ready_archive_native_hints.assert_not_called()
                    else:
                        curator.ready_archive_native_hints.assert_called_once()
                        curator.completed_archive_native_hints.return_value = (self.held_archive_row(native['c']),)
                        if condition == 'stop':
                            session.cancel.set()
                        elif condition == 'root-changed':
                            session.folder = {'id':locator_digest('a different root')}
                        elif condition == 'tempo-plan':
                            session.state['executionPlan']['id'] = 'changed-plan'
                        elif condition == 'request':
                            session.state['agentDirection'] = 'Play a disco set'
                        elif condition == 'generation':
                            session._transport_generation += 1
                        elif condition == 'worker-replaced':
                            curator.archive_native_lookup_status.side_effect = lambda _: 'available'
                        elif condition == 'expired':
                            clock[0] += 4
                        from hyphy_engine.vdj_session import validate_order

                        def validate_then_expire(*args, **kwargs):
                            validated = validate_order(*args,**kwargs)
                            clock[0] += 4
                            return validated

                        if condition == 'late-draft':
                            with patch('hyphy_engine.vdj_session.validate_order',side_effect=validate_then_expire):
                                launch()
                        else:
                            launch()
                        launch()
                        curator.ready_archive_native_hints.assert_called_once()
                    self.assertFalse(any(row['id']==native['c']['id'] for row in session.state['candidates']))
                    self.assertIsNone(session.state['queuedUpdate'])
                    search.assert_not_called()
                    send.assert_not_called()

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_penultimate_hold_carries_into_short_tail_and_rearms_from_measured_exit(self):
        from hyphy_engine.copilot_commands import continuation_runway
        session = self.session
        roller,native,page = self.exhausted_explicit_genre_tail(penultimate=True)
        roller.tick(session,45)
        self.assertEqual(session.state['rollingQueue'],{'status':'held'})
        session.update(index=1)
        # Final track is already on air and has 11.2 nominal seconds left.
        current = {'id':native['b']['id'],'position':43.039,'beatPosition':88.667,'bpm':125,'playing':True}
        nominal = (111.999 - current['beatPosition']) * 60 / current['bpm']
        exit_runway = continuation_runway(session.state['analysis'],current)
        self.assertLess(nominal,18)
        self.assertGreater(exit_runway,100)
        self.assertEqual(session.final_preparation_runway(native['b'],1,current),0)
        clock = [47.]
        with (patch('hyphy_engine.rolling_queue.monotonic',side_effect=lambda:clock[0]),
              patch.object(session,'send') as send):
            self.assertFalse(roller.rearm_held_explicit_genre_tail(session,{**current,'id':native['a']['id']},exit_runway))
            self.assertFalse(roller.rearm_held_explicit_genre_tail(session,current,0))
            self.assertFalse(roller.rearm_held_explicit_genre_tail(session,{
                **current,'controls':{'durationMs':45_000}},exit_runway))
            correct_folder = page.folder
            page.folder = {'id':locator_digest('old folder')}
            self.assertFalse(roller.rearm_held_explicit_genre_tail(session,current,exit_runway))
            page.folder = correct_folder
            self.assertTrue(roller.rearm_held_explicit_genre_tail(session,current,exit_runway))
            self.assertEqual(session.state['rollingQueue'],{'status':'searching','reason':'native-genre-tail-retry'})
            self.assertIs(session.catalog_job,page)
            self.assertIsNone(session.state['queuedUpdate'])
            self.assertGreater(session.final_preparation_runway(native['b'],1,current),100)
            self.assertFalse(roller.rearm_held_explicit_genre_tail(session,current,exit_runway))
            clock[0] += 12
            current.update(position=55.039,beatPosition=113.667)
            exit_runway = continuation_runway(session.state['analysis'],current)
            roller.tick(session,min(session.final_preparation_runway(native['b'],1,current),exit_runway),
                        tail_runway=exit_runway)
            self.assertEqual(session.catalog_job.terms,['Current Label'])
            self.assertIsNot(session.catalog_job,page)
            self.assertIsNone(session.state['queuedUpdate'])
            send.assert_not_called()

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_timed_catalog_filters_against_applied_handoff_instead_of_native_original(self):
        from hyphy_engine import tempo_planner

        tempo = 112.41397094726562
        rows = []
        for number,(key,artist,genre,bpm) in enumerate((
                ('a','First Artist','Disco',tempo),('b','Playing Artist','Disco',120),
                ('c','New Artist','Disco',106),('d','Fast Artist','Disco',125),
                ('e','Other Style','House',106),('f','Playing Artist','Disco',106)),1):
            rows.append({**track(key,'2A',bpm),'artist':artist,'genre':genre,'duration':210,
                         'catalog':{'provider':'apple-music','track_id':str(number)},
                         'engine':{'selection_id':locator_digest(f'netsearch://ap{number}')}})
        native = self.timed_set(['a','b'],rows=rows,seen=[],index=1)
        session = self.session
        order = session.state['order']
        ids = [row['id'] for row in order]
        plan = {'id':'measured','applied':True,'targetBpm':tempo,'orderIds':ids,
                'tempoSchedule':[{'trackId':identity,'fromBpm':tempo,'toBpm':tempo,
                                  'startOffsetBeats':4,'durationBeats':0,'settleBeats':8,'maxPitchPercent':8}
                                 for identity in ids]}
        session.update(curatorOpeningGenres=['disco'],entryCadence=[30,60],executionPlan=plan,maxTempoShift=8)
        curator = Mock(enabled=True,hints=Mock(return_value=()),ready_native_hints=Mock(return_value=()),
                       ready_archive_native_hints=Mock(return_value=()))
        roller = RollingQueue(curator)
        roller.tick(session,45,tail_runway=100)
        page = session.catalog_job
        self.assertEqual(page.terms,['disco'])
        self.assertAlmostEqual(page.bpm_min,tempo/1.08,places=5)
        self.assertAlmostEqual(page.bpm_max,tempo/.92,places=5)
        self.assertEqual(order[-1]['bpm'],120)
        self.assertEqual(tempo_planner.protected_handoff_tempo(session.rolling_queue_snapshot(),order),(tempo,8))
        self.assertIsNone(tempo_planner.protected_handoff_tempo(session.rolling_queue_snapshot(),[order[0],native['c']]))
        self.assertIsNone(tempo_planner.protected_handoff_tempo({**session.state,'index':0},[*order,native['c']]))
        self.assertIsNone(tempo_planner.protected_handoff_tempo({**session.state,'executionPlan':{**plan,'applied':False}}))
        rebound = {**plan,'tempoSchedule':[plan['tempoSchedule'][0],{**plan['tempoSchedule'][1],'toBpm':tempo+1}]}
        session.update(executionPlan=rebound)
        with self.assertRaisesRegex(BridgeError,'timed catalog request changed'):
            page.authorize()
        session.update(executionPlan=plan)
        page.phase = 'read'
        self.read_timed_catalog_rows([native['d'],native['e'],native['f'],native['c']],exact=True)
        self.assertEqual(page.matched,1)
        self.assertEqual(page.seen,{native['c']['id']})
        roller.tick(session,45,tail_runway=100)
        self.assertEqual(session.state['queuedUpdate']['rollingTrackId'],native['c']['id'])
        self.assertEqual([row['id'] for row in session.state['order']],ids)
        self.assertEqual(session.state['executionPlan'],plan)

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_timed_tail_resumes_a_read_timeout_after_nominal_discovery_runway_is_lost(self):
        from hyphy_engine.copilot_commands import continuation_runway
        from hyphy_engine.vdj_discovery import timed_reserve_catalog_witness

        for outcome in ('match','held','stale-pair','unknown-cursor','expired','repeated-timeout',
                        'continued-read','continued-cap','continued-unread','continued-expired',
                        'continued-new-tempo','continued-new-pitch','productive-match','productive-limit',
                        'productive-generic-finish','productive-no-runway','productive-exhausted','productive-stale'):
            with self.subTest(outcome=outcome):
                if outcome!='match':
                    self.setUp()
                rows = []
                for number,(key,genre,bpm,provider,prefix) in enumerate((
                    ('a','Disco',112.414,'apple-music','ap'),('b','Disco',120,'apple-music','ap'),
                    ('c','Disco',117,'apple-music','ap'),('d','Disco',120,'beatport','bp'),
                    ('e','Disco',125,'apple-music','ap'),('f','House',116,'apple-music','ap')),1):
                    rows.append({**track(key,'2A',bpm),'artist':f'Artist {key}','genre':genre,'duration':210,
                                 'catalog':{'provider':provider,'track_id':str(number)},
                                 'engine':{'selection_id':locator_digest(f'netsearch://{prefix}{number}')}})
                rows[1]['label'] = 'Same Service Label'
                native = self.timed_set(['a','b'],rows=rows,seen=[],index=1)
                s = self.session
                # The first transition has already protected both tempo rows.
                tempo = 112.414
                order = s.state['order']
                ids = [row['id'] for row in order]
                plan = {'id':'opened','applied':True,'targetBpm':tempo,'orderIds':ids,
                        'tempoSchedule':[{'trackId':row['id'],'fromBpm':tempo,'toBpm':tempo,
                                          'startOffsetBeats':4,'durationBeats':0,'settleBeats':8,
                                          'maxPitchPercent':8} for row in order]}
                s.update(curatorOpeningGenres=['disco'],entryCadence=[30,60],executionPlan=plan,
                         analysis={'tracks':[{'id':ids[1],'duration':210,'cueCandidates':[
                            {'exitBeat':320,'endBeat':352,'maxBlendBeats':32,'replayVerified':True}]}]})
                current = {'deck':2,'id':ids[1],'position':32,'beatPosition':60,'bpm':tempo,
                           'playing':True,'loaded':True}

                def refresh_pair(age=0):
                    s.update(telemetry={'sampledAt':time.time()-age,'crossfader':1,'decks':[
                        {'deck':1,'id':ids[0],'playing':False,'loaded':True},current]})

                refresh_pair()
                curator = Mock(enabled=True,hints=Mock(return_value=()),ready_native_hints=Mock(return_value=()),
                               ready_archive_native_hints=Mock(return_value=()))
                roller = RollingQueue(curator)
                roller.tick(s,45,tail_runway=110)
                failed = s.catalog_job
                self.assertEqual(failed.terms,['disco'])
                clock = [10.]
                failed.clock = lambda:clock[0]
                failed.deadline = 15
                failed.phase = 'read'
                start_offset = 6 if outcome.startswith('continued-') else 10
                failed.genre_page_start = start_offset-4
                failed.genre_page_next = failed.position = start_offset
                failed.genre_page_visible_rows = 25 if outcome!='unknown-cursor' else None
                failed.genre_page_skipped_row = True
                failed.examined = 4
                peer = Mock(catalog_step_budget=lambda _:nullcontext())
                with (patch.object(s.catalog,'folder',return_value=s.folder),
                      patch.object(s.catalog,'selected',side_effect=PlaybackReadTimeout('Synthetic read outage'))):
                    s.service_catalog(peer,45)
                self.assertTrue(failed.done)
                self.assertFalse(failed.genre_page_exhausted)
                self.assertEqual(failed.genre_page_unavailable,('read',10.))
                roller.archive_preflight_scope = roller.archive_preparation_scope(s)
                roller.archive_preflight_misses[native['e']['id']] = timed_reserve_catalog_witness(native['e'])
                verified = continuation_runway(s.state['analysis'],current)
                with patch('hyphy_engine.rolling_queue.monotonic',side_effect=lambda:clock[0]):
                    if outcome=='match':
                        roller.tick(s,45,tail_runway=verified)
                    else:
                        s.update(rollingQueue={'status':'held'})
                        if outcome=='expired':
                            current['controls']={'durationMs':45_000}
                        refresh_pair(age=4 if outcome=='stale-pair' else 0)
                        roller.tick_explicit_genre_tail(s,current,11.2,lookahead_seconds=0,tail_runway=verified)
                    blocked = outcome in ('stale-pair','unknown-cursor','expired')
                    if blocked:
                        self.assertEqual(s.state['rollingQueue'],{'status':'held'})
                        self.assertIsNone(roller.timed_genre_tail_retry)
                        self.assertIs(s.catalog_job,failed)
                        continue
                    self.assertEqual(s.state['rollingQueue'],{'status':'searching','reason':'native-genre-tail-retry'})
                    clock[0] = 17.9
                    roller.tick(s,110,tail_runway=verified)
                    self.assertIs(s.catalog_job,failed)
                    clock[0] = 18.1
                    refresh_pair()
                    roller.tick(s,110,tail_runway=verified)
                    retried = s.catalog_job
                    self.assertIsNot(retried,failed)
                    self.assertEqual((retried.terms,retried.genre_page_start),(['disco'],start_offset))
                    self.assertEqual(retried.required_folder,s.folder['id'])
                    self.assertFalse(retried.rolling_accepts(native['d']))
                    self.assertFalse(retried.rolling_accepts(native['e']))
                    retried.phase = 'seek'
                    with (patch.object(s.catalog,'folder',return_value=s.folder),
                          patch.object(s.catalog,'advance') as advance):
                        s.service_catalog(peer,45,explicit_retry_deadline=time.monotonic()+30)
                    advance.assert_called_once()
                    self.assertEqual(advance.call_args.args[:2],(peer,start_offset))
                    self.assertEqual(retried.phase,'read')
                    if outcome=='repeated-timeout':
                        retried.finish_unavailable_genre_page(timed_out=True)
                        roller.tick(s,110,tail_runway=verified)
                        self.assertIsNot(s.catalog_job,retried)
                        self.assertEqual(s.catalog_job.terms,['Same Service Label'])
                        self.assertEqual(roller.timed_genre_tail_retry.attempts,{('disco',10),('same service label',0)})
                        continue
                    if outcome.startswith('productive-'):
                        rejects = []
                        for number in range(20,26):
                            selection = locator_digest(f'netsearch://ap{number}')
                            rejects.append({**native['e'],'id':f'virtualdj:{selection}',
                                            'catalog':{'provider':'apple-music','track_id':str(number)},
                                            'engine':{**native['e']['engine'],'selection_id':selection}})

                        def spend_read_budget(job):
                            job.phase = 'read'
                            job.clock = lambda:clock[0]
                            job.deadline = clock[0]+8
                            job.genre_page_visible_rows = (
                                35 if outcome=='productive-limit' else 18 if outcome=='productive-exhausted' else 25)
                            self.read_timed_catalog_rows(rejects,exact=True)
                            if outcome=='productive-generic-finish':
                                job.finish('The window ended early.')
                                return
                            with (patch.object(s.catalog,'folder',return_value=s.folder),
                                  patch.object(s.catalog,'selected',side_effect=PlaybackReadTimeout('One unread row')),
                                  patch.object(s.catalog,'advance')):
                                for _ in range(2):
                                    s.service_catalog(peer,45,explicit_retry_deadline=time.monotonic()+30)
                            self.read_timed_catalog_rows([native['f']],exact=True)
                            self.assertEqual((job.examined,job.matched), (8,0))
                            self.assertEqual(job.native_rejections,{'tempo':6,'unreadRow':1,'genreMismatch':1})
                            self.assertEqual(job.genre_page_limit_cursor,job.genre_page_start+8)

                        spend_read_budget(retried)
                        self.assertTrue(retried.done)
                        self.assertFalse(retried.genre_page_exhausted)
                        self.assertIsNone(retried.genre_page_unavailable)
                        refresh_pair(age=4 if outcome=='productive-stale' else 0)
                        roller.tick(s,110,tail_runway=25.9 if outcome=='productive-no-runway' else verified)
                        if outcome=='productive-no-runway':
                            self.assertEqual(s.state['rollingQueue'],{'status':'held'})
                            self.assertIs(s.catalog_job,retried)
                            continue
                        if outcome in ('productive-generic-finish','productive-exhausted','productive-stale'):
                            self.assertEqual(s.catalog_job.terms,['Same Service Label'])
                            self.assertFalse(roller.timed_genre_tail_retry.completed_page_resumed)
                            self.assertIsNone(s.state['queuedUpdate'])
                            continue
                        next_page = s.catalog_job
                        self.assertEqual((next_page.terms,next_page.genre_page_start),(['disco'],18))
                        self.assertEqual(next_page.required_folder,retried.required_folder)
                        self.assertEqual((next_page.bpm_min,next_page.bpm_max),(retried.bpm_min,retried.bpm_max))
                        self.assertEqual(next_page.timed_tail_retry_scope,retried.timed_tail_retry_scope)
                        self.assertTrue(roller.timed_genre_tail_retry.completed_page_resumed)
                        if outcome=='productive-limit':
                            spend_read_budget(next_page)
                            roller.tick(s,110,tail_runway=verified)
                            self.assertEqual(s.catalog_job.terms,['Same Service Label'])
                            self.assertEqual(roller.timed_genre_tail_retry.attempts,
                                             {('disco',10),('disco',18),('same service label',0)})
                            continue
                        next_page.phase = 'read'
                    if outcome.startswith('continued-'):
                        for _ in range(3 if outcome=='continued-cap' else 1):
                            retried.clock = lambda:clock[0]
                            retried.deadline = clock[0]+8
                            retried.genre_page_visible_rows = 25
                            if outcome!='continued-unread':
                                self.read_timed_catalog_rows([native['d'],native['e'],native['f']],exact=True)
                            with (patch.object(s.catalog,'folder',return_value=s.folder),
                                  patch.object(s.catalog,'selected',side_effect=PlaybackReadTimeout('Synthetic outage')),
                                  patch.object(s.catalog,'advance')):
                                for _step in range(3):
                                    s.service_catalog(peer,45,explicit_retry_deadline=time.monotonic()+30)
                            self.assertTrue(retried.done)
                            self.assertEqual(retried.genre_page_next,retried.genre_page_start+
                                             (1 if outcome=='continued-unread' else 4))
                            remaining = 27 if outcome=='continued-expired' else verified
                            refresh_pair()
                            roller.tick(s,110,tail_runway=remaining)
                            if outcome in ('continued-unread','continued-expired') or retried.genre_page_start==14:
                                self.assertEqual(s.catalog_job.terms,['Same Service Label'])
                                break
                            self.assertIs(s.catalog_job,retried)
                            clock[0] += 7.9
                            roller.tick(s,110,tail_runway=verified)
                            self.assertIs(s.catalog_job,retried)
                            clock[0] += .2
                            if outcome in ('continued-new-tempo','continued-new-pitch'):
                                next_tempo = 114 if outcome=='continued-new-tempo' else tempo
                                next_pitch = 7 if outcome=='continued-new-pitch' else 8
                                new_schedule = [{**row,'fromBpm':next_tempo,'toBpm':next_tempo,
                                                 'maxPitchPercent':next_pitch} for row in plan['tempoSchedule']]
                                s.update(executionPlan={**plan,'targetBpm':next_tempo,'tempoSchedule':new_schedule},
                                         maxTempoShift=next_pitch)
                                current['bpm'] = next_tempo
                                refresh_pair()
                                roller.tick(s,110,tail_runway=verified)
                                fresh = s.catalog_job
                                self.assertEqual((fresh.terms,fresh.genre_page_start),(['disco'],0))
                                self.assertNotEqual(fresh.genre_page,retried.genre_page)
                                self.assertIsNone(fresh.timed_tail_retry_scope)
                                self.assertAlmostEqual(fresh.bpm_min,next_tempo/(1+next_pitch/100),places=5)
                                self.assertFalse(any('resumedOffset' in e for e in s.state['events']))
                                self.assertIsNone(s.state['queuedUpdate'])
                                break
                            roller.tick(s,110,tail_runway=verified)
                            expected_offset = retried.genre_page_next
                            retried = s.catalog_job
                            self.assertEqual((retried.terms,retried.genre_page_start),(['disco'],expected_offset))
                            self.assertTrue(any(e.get('resumedOffset')==expected_offset for e in s.state['events']))
                            retried.phase = 'read'
                        if outcome in ('continued-new-tempo','continued-new-pitch'):
                            continue
                        if outcome!='continued-read':
                            attempts = roller.timed_genre_tail_retry.attempts
                            if outcome=='continued-cap':
                                self.assertEqual(attempts,{('disco',6),('disco',10),('disco',14),('same service label',0)})
                                final = s.catalog_job
                                final.finish()
                                roller.tick(s,110,tail_runway=verified)
                                self.assertIs(s.catalog_job,final)
                                self.assertEqual(s.state['rollingQueue'],{'status':'held'})
                            else:
                                self.assertEqual(attempts,{('disco',6),('same service label',0)})
                            self.assertIsNone(s.state['queuedUpdate'])
                            continue
                    self.read_timed_catalog_rows([native['d'],native['e'],native['c']],exact=True)
                    roller.tick(s,110,tail_runway=verified)
                draft = s.state['queuedUpdate']
                self.assertEqual(draft['rollingTrackId'],native['c']['id'])
                self.assertEqual(draft['protectedIds'],ids)
                self.assertEqual([row['id'] for row in s.state['order']],ids)
                self.assertTrue(s.queue_revision_authorized(draft))
                s.update(entryCadenceRevision=2)
                self.assertFalse(s.queue_revision_authorized(draft))

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_audio_worker_rearm_does_not_spend_stale_nominal_budget_in_the_same_slice(self):
        session = self.session
        roller,native,page = self.exhausted_explicit_genre_tail(penultimate=True)
        roller.tick(session,45)
        self.assertEqual(session.state['rollingQueue'],{'status':'held'})
        session.update(index=1)
        current = {'id':native['b']['id'],'position':16,'beatPosition':33,'bpm':125,'playing':True}
        clock = [100.]
        with (patch('hyphy_engine.rolling_queue.monotonic',side_effect=lambda:clock[0]),
              patch.object(roller,'tick',wraps=roller.tick) as tick):
            # The worker sampled nominal slack while Held, before this call can rearm.
            roller.tick_explicit_genre_tail(session,current,22.674,lookahead_seconds=0,tail_runway=144)
            tick.assert_not_called()
            self.assertEqual(session.state['rollingQueue'],{'status':'searching','reason':'native-genre-tail-retry'})
            self.assertIs(session.catalog_job,page)
            clock[0] += 2
            roller.tick_explicit_genre_tail(session,current,21,lookahead_seconds=0,tail_runway=142)
            self.assertEqual(session.state['rollingQueue']['status'],'searching')
            self.assertIs(session.catalog_job,page)
            clock[0] += 7
            roller.tick_explicit_genre_tail(session,current,135,lookahead_seconds=0,tail_runway=135)
            self.assertIsNot(session.catalog_job,page)
            self.assertEqual(session.catalog_job.terms,['Current Label'])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_exhausted_explicit_genre_keeps_verified_runway_after_nominal_goal(self):
        from hyphy_engine.copilot_commands import continuation_runway
        session = self.session
        roller,native,page = self.exhausted_explicit_genre_tail()
        current = {'id':native['b']['id'],'position':98,'beatPosition':200,'bpm':125}
        clock = [10.]

        def post_nominal_tick():
            verified = continuation_runway(session.state['analysis'],current)
            physical = session.final_preparation_runway(native['b'],1,current)
            roller.tick(session,min(max(-59,physical),verified),tail_runway=verified)

        with patch('hyphy_engine.rolling_queue.monotonic',side_effect=lambda:clock[0]):
            post_nominal_tick()
            self.assertEqual(session.state['rollingQueue'],{'status':'searching','reason':'native-genre-tail-retry'})
            clock[0] += 7.9
            post_nominal_tick()
            self.assertIs(session.catalog_job,page)
            clock[0] += .2
            post_nominal_tick()
            first = session.catalog_job
            self.assertIsNot(first,page)
            self.assertEqual(first.terms,['Current Label'])
            post_nominal_tick()
            self.assertIs(session.catalog_job,first)
            first.phase = 'read'
            client = Mock(catalog_step_budget=lambda _:nullcontext())
            with (patch.object(session.catalog,'folder',return_value=session.folder),
                  patch.object(session.catalog,'selected',return_value=None)):
                session.service_catalog(client,45,explicit_retry_deadline=time.monotonic()+45)
            self.assertTrue(first.done)
            self.assertFalse(first.timed_reserve_witnesses)
            post_nominal_tick()
            retry = session.catalog_job
            self.assertIsNot(retry,first)
            self.assertEqual(retry.terms,['Opener Label'])
            self.assertEqual(retry.required_folder,session.folder['id'])
            self.assertFalse(retry.rolling_accepts(native['d']))
            self.assertFalse(retry.rolling_accepts(native['x']))
            self.assertFalse(retry.rolling_accepts({**native['c'],'engine':{
                **native['c']['engine'],'folder_id':locator_digest('different folder')}}))
            retry.phase = 'read'
            self.read_timed_catalog_rows([native['d'],native['x'],native['c']],exact=True)
            post_nominal_tick()
        draft = session.state['queuedUpdate']
        self.assertEqual(draft['rollingTrackId'],native['c']['id'])
        self.assertEqual([row['id'] for row in session.state['order']],[native[key]['id'] for key in 'ab'])
        self.assertTrue(session.state['active'])
        self.assertEqual(session.state['phase'],'playing')
        self.assertTrue(session.queue_revision_authorized(draft))
        session.update(entryCadenceRevision=2)
        self.assertFalse(session.queue_revision_authorized(draft))

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_explicit_genre_tail_retry_is_bounded_and_requires_runway_and_authority(self):
        session = self.session
        for stop in ('no-exit','expired-exit','operator','spent','lost-between-pages','folder-changed'):
            with self.subTest(stop=stop):
                session.state['active'] = False
                session.state['copilot']['mode'] = 'leading'
                roller,_,page = self.exhausted_explicit_genre_tail()
                clock = [10.]
                with patch('hyphy_engine.rolling_queue.monotonic',side_effect=lambda:clock[0]):
                    roller.tick(session,45,tail_runway=0 if stop=='no-exit' else 45)
                    self.assertIs(session.catalog_job,page)
                    clock[0] += 9
                    if stop=='operator':
                        session.state['copilot']['mode'] = 'off'
                    roller.tick(session,45,tail_runway=12 if stop in ('no-exit','expired-exit') else 45)
                    if stop in ('spent','lost-between-pages','folder-changed'):
                        last = page
                        terms = []
                        for _ in range(4 if stop=='spent' else 1):
                            retry = session.catalog_job
                            self.assertIsNot(retry,last)
                            terms.extend(term.casefold() for term in retry.terms)
                            if stop=='folder-changed':
                                client = Mock(catalog_step_budget=lambda _:nullcontext())
                                with patch.object(session.catalog,'folder',return_value={'id':locator_digest('new folder')}):
                                    session.service_catalog(client,45,explicit_retry_deadline=time.monotonic()+45)
                                self.assertTrue(retry.done)
                                self.assertTrue(retry.timed_tail_retry_revoked)
                            else:
                                retry.finish()
                            last = retry
                            clock[0] += 9
                            roller.tick(session,45,tail_runway=12 if stop=='lost-between-pages' else 45)
                        if stop=='spent':
                            self.assertEqual(terms,['current label','opener label','opener','guest'])
                        clock[0] += 9
                        roller.tick(session,45,tail_runway=45)
                        self.assertIs(session.catalog_job,last)
                        self.assertEqual(session.state['rollingQueue']['status'],'held')
                    else:
                        self.assertIs(session.catalog_job,page)
                    self.assertIsNone(session.state['queuedUpdate'])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_timed_explicit_genre_retry_does_not_admit_result_after_cadence_changes(self):
        session = self.session
        roller,native,_ = self.exhausted_explicit_genre_tail()
        with patch('hyphy_engine.rolling_queue.monotonic',return_value=10):
            roller.tick(session,45,tail_runway=45)
        with patch('hyphy_engine.rolling_queue.monotonic',return_value=19):
            roller.tick(session,45,tail_runway=45)
        job = session.catalog_job
        job.phase = 'read'
        self.read_timed_catalog_rows([native['c']],exact=True)
        self.assertEqual(job.seen,{native['c']['id']})
        self.assertTrue(job.done)
        session.update(entryCadenceRevision=2)
        with self.assertRaises(BridgeError):
            job.authorize()
        roller.tick(session,45,tail_runway=45)
        self.assertNotIn(native['c']['id'],roller.live_matches)
        self.assertIsNone(session.state['queuedUpdate'])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_explicit_genre_retry_reports_only_aggregate_actual_rejection_reasons(self):
        session = self.session
        roller,native,_ = self.exhausted_explicit_genre_tail()
        with patch('hyphy_engine.rolling_queue.monotonic',return_value=10):
            roller.tick(session,45,tail_runway=45)
        with patch('hyphy_engine.rolling_queue.monotonic',return_value=19):
            roller.tick(session,45,tail_runway=45)
        first = session.catalog_job

        def row(number, **fields):
            selection = locator_digest(f'netsearch://bp{number}')
            return {**native['c'],'id':'virtualdj:'+selection,'title':f'Private Test Track {number}',
                    'artist':f'Diagnostic Artist {number}','catalog':{'provider':'beatport','track_id':str(number)},
                    'engine':{'selection_id':selection,'folder_id':session.folder['id']},**fields}

        def selected(candidate, **details):
            return {'id':candidate['engine']['selection_id'],'artist':candidate['artist'],
                    'metadata':candidate,**details}

        def finish(job, rows):
            job.phase = 'read'
            client = Mock(catalog_step_budget=lambda _:nullcontext())
            with (patch.object(session.catalog,'folder',return_value=session.folder),
                  patch.object(session.catalog,'selected',side_effect=rows),
                  patch.object(session,'send') as send):
                for _ in rows:
                    session.service_catalog(client,45,explicit_retry_deadline=time.monotonic()+45)
                self.assertTrue(all(call.args[1].startswith('browser_') for call in send.call_args_list))
            self.assertTrue(job.done)
            return session.state['events'][-1]

        first_event = finish(first,[
            selected(row(31,genre=None)),
            selected(row(32,genre='Tech House')),
            selected(row(33,bpm=90)),
            selected(native['x']),
            selected(row(34),id='0'*64),
            selected(native['a']),
            selected(row(35,artist=native['b']['artist'])),
            selected(row(36),detail_read_complete=False,unread_fields=['year']),
        ])
        self.assertEqual(first_event['nativeRejections'],{
            'genreMissing':1,'genreMismatch':1,'tempo':1,'provider':1,'recordingIdentity':1,
            'duplicateRecording':1,'adjacentArtist':1,'unreadDetails':1})
        self.assertEqual((first_event['rowsExamined'],first_event['eligibleRows']),(8,0))
        self.assertEqual(set(first_event),{'at','kind','text','nativeRejections','rowsExamined','eligibleRows'})
        self.assertNotIn('Private Test Track',str(first_event))
        self.assertFalse(first.timed_reserve_witnesses)

        manual = row(40)
        roller.remember_manual_program(manual)
        roller.tick(session,45,tail_runway=45)
        second = session.catalog_job
        conflicted = row(37)
        session.update(candidates=[*session.state['candidates'],{**conflicted,'title':'Conflicting Working Row'}])
        second_event = finish(second,[selected(conflicted),selected(
            row(38,genre=None),detail_read_complete=False,unread_fields=['genre']),
            selected(manual),selected(row(39))])
        self.assertEqual(second_event['nativeRejections'],{
            'metadataConflict':1,'unreadGenre':1,'duplicateManualProgram':1})
        self.assertEqual((second_event['rowsExamined'],second_event['eligibleRows']),(4,1))
        self.assertNotIn(conflicted['id'],second.timed_reserve_witnesses)
        roller.tick(session,45,tail_runway=45)
        self.assertEqual(session.state['queuedUpdate']['rollingTrackId'],row(39)['id'])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_regular_timed_explicit_genre_page_and_exact_lead_share_admission_counts(self):
        session = self.session

        def recording(key, provider, number, **fields):
            prefix = 'bp' if provider == 'beatport' else 'ap'
            return {**track(key),'artist':f'Diagnostic Artist {key}','genre':'Funky House','duration':300,
                    'catalog':{'provider':provider,'track_id':str(number)},
                    'engine':{'selection_id':locator_digest(f'netsearch://{prefix}{number}')},**fields}

        for phase in ('page','exact'):
            with self.subTest(phase=phase):
                session.update(active=False)
                rows = [recording(key,provider,number,**fields)
                        for number,(key,provider,fields) in enumerate((
                            ('a','beatport',{}),('b','beatport',{}),('c','beatport',{}),
                            ('d','beatport',{'genre':None}),('e','beatport',{'genre':'Tech House'}),
                            ('f','apple-music',{}),('g','beatport',{}),
                        ),1)]
                native = self.timed_set(['a','b'],rows=rows,seen=[],index=1)
                session.update(curatorOpeningGenres=['funky house'])
                exact = {'artist':native['c']['artist'],'title':native['c']['title'],
                         'genres':['Funky House'],'native_reference':('beatport','3')}
                roller = RollingQueue(Mock(enabled=True,hints=Mock(return_value=(exact,) if phase=='exact' else ())))
                if phase=='page':
                    roller.timed_scope = timed_catalog_scope(session.snapshot(),session.folder)
                    roller.exact_native_misses = 2
                roller.tick(session,45)
                job = session.catalog_job
                self.assertIsNone(job.timed_tail_retry_scope)
                self.assertEqual(job.timed_opening_genre_page(),phase=='page')
                job.phase = 'read'
                if phase=='page':
                    observed = [native['d'],native['e'],native['c']]
                    expected = {'genreMissing':1,'genreMismatch':1}
                else:
                    observed = [native['f'],native['g'],{**native['c'],'artist':'Different Credit'},native['c']]
                    expected = {'provider':1,'recordingIdentity':1,'exactLead':1}
                self.read_timed_catalog_rows(observed,exact=True)
                self.assertTrue(job.done)
                self.assertEqual(job.seen,{native['c']['id']})
                event = session.state['events'][-1]
                self.assertEqual(event['nativeRejections'],expected)
                self.assertEqual((event['rowsExamined'],event['eligibleRows']),(len(observed),1))
                self.assertNotIn('Diagnostic Artist',str(event))

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_timed_explicit_retry_yields_when_physical_runway_collapses_before_nominal_goal(self):
        from hyphy_engine.copilot_commands import continuation_runway
        session = self.session
        for ongoing in (False,True):
            with self.subTest(ongoing=ongoing):
                session.update(active=False)
                roller,native,page = self.exhausted_explicit_genre_tail()
                current = {'id':native['b']['id'],'position':43,'beatPosition':89,'bpm':125,'playing':True}
                verified = continuation_runway(session.state['analysis'],current)
                nominal = 46
                with patch('hyphy_engine.rolling_queue.monotonic',return_value=10):
                    roller.tick(session,nominal,tail_runway=verified)
                if ongoing:
                    with patch('hyphy_engine.rolling_queue.monotonic',return_value=19):
                        roller.tick(session,nominal,tail_runway=verified)
                    job = session.catalog_job
                    self.assertIsNot(job,page)
                    self.assertFalse(job.done)
                current['controls'] = {'durationMs':45_000}
                physical = session.recording_preparation_runway(native['b']['id'],current)
                self.assertEqual(physical,0)
                self.assertGreater(verified,100)
                remaining = min(physical,verified)
                if ongoing:
                    client = Mock(catalog_step_budget=Mock(side_effect=lambda _:nullcontext()))
                    with patch.object(job,'step') as step:
                        session.service_catalog(client,nominal,lookahead_seconds=nominal,
                                                explicit_retry_deadline=time.monotonic()+remaining)
                    step.assert_not_called()
                    self.assertTrue(job.done)
                    client.catalog_step_budget.assert_not_called()
                else:
                    with patch('hyphy_engine.rolling_queue.monotonic',return_value=19):
                        roller.tick(session,nominal,tail_runway=remaining)
                    self.assertIs(session.catalog_job,page)
                    self.assertEqual(session.state['rollingQueue'],{'status':'held'})
                self.assertIsNone(session.state['queuedUpdate'])
                self.assertTrue(session.state['active'])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_timed_genre_page_keeps_existing_cursor_when_count_is_unavailable(self):
        self.timed_set(['a','b'],seen=[],index=1)
        session = self.session
        session.update(curatorOpeningGenres=['house'])
        curator = Mock(enabled=True,hints=Mock(return_value=()))
        RollingQueue(curator).tick(session,30)
        page = session.catalog_job
        page.phase = 'settle'
        client = Mock(catalog_step_budget=Mock(side_effect=lambda _:nullcontext()))
        with (patch.object(session.catalog,'folder',return_value=session.folder),
              patch.object(session.catalog,'count',side_effect=PlaybackReadTimeout('No OSC response')),
              patch.object(session.catalog,'reset') as reset):
            session.service_catalog(client,30)
            reset.assert_called_once()
        self.assertEqual(page.phase,'read')
        self.assertFalse(page.genre_page_exhausted)
        self.assertIsNone(page.genre_page_unavailable)

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_timed_genre_page_read_timeout_leaves_a_window_for_exact_scoped_leads(self):
        rows = []
        for number,(key,artist) in enumerate((('a','Opener'),('b','DJ Dan, WhiteNoize'),('c','Next Artist')),1):
            rows.append({**track(key),'artist':artist,'genre':'Funky House','duration':300,
                         'catalog':{'provider':'beatport','track_id':str(number)},
                         'engine':{'selection_id':locator_digest(f'netsearch://bp{number}')}})
        native = self.timed_set(['a','b'],rows=rows,seen=[],index=1)
        session = self.session
        session.update(curatorOpeningGenres=['funky house'],entryCadence=[30,60])
        exact = {'artist':native['c']['artist'],'title':native['c']['title'],'genres':['Funky House'],
                 'native_reference':('beatport','3')}
        curator = Mock(enabled=True,hints=Mock(return_value=(exact,)))
        roller = RollingQueue(curator)
        roller.timed_scope = timed_catalog_scope(session.snapshot(),session.folder)
        roller.exact_native_misses = 2

        roller.tick(session,35)
        page = session.catalog_job
        self.assertEqual(page.terms,['funky house'])
        page.phase = 'read'
        client = Mock(catalog_step_budget=Mock(side_effect=lambda _:nullcontext()))
        with (patch.object(session.catalog,'folder',return_value=session.folder),
              patch.object(session.catalog,'selected',side_effect=PlaybackReadTimeout('No OSC response')),
              patch.object(session,'send') as write):
            session.service_catalog(client,35)
            write.assert_not_called()
        self.assertTrue(page.done)
        self.assertEqual(page.genre_page_unavailable[0],'read')
        self.assertFalse(page.genre_page_exhausted)
        self.assertEqual(session.state['catalogSearch']['unavailablePagePhase'],'read')

        # Another genre or performer page cannot consume the alternative window.
        roller.tick(session,35)
        lead = session.catalog_job
        self.assertEqual(lead.terms,[native['c']['title']])
        self.assertIsNone(lead.genre_page)
        lead.phase = 'read'
        self.read_timed_catalog_rows([native['c']])
        roller.tick(session,35)
        draft = session.state['queuedUpdate']
        self.assertEqual(draft['rollingTrackId'],native['c']['id'])
        self.assertEqual(draft['protectedIds'],[native[key]['id'] for key in 'ab'])
        history = roller.native_genre_history(session.state['order'],session.folder['id'],
                                              'beatport',('funky house',),session.loader.namespace)
        self.assertEqual(roller.native_genre_anchors(history,dj_discovery.credit(native['b']['artist'])),
                         ['', '', 'Opener'])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_timed_genre_page_can_pass_one_unreadable_row_and_admit_next_native_recording(self):
        rows = [{**track(key),'artist':f'Artist {key}','genre':'Funky House','duration':300,
                 'catalog':{'provider':'beatport','track_id':str(number)},
                 'engine':{'selection_id':locator_digest(f'netsearch://bp{number}')}}
                for number,key in enumerate('abc',1)]
        native = self.timed_set(['a','b'],rows=rows,seen=[],index=1)
        session = self.session
        session.update(curatorOpeningGenres=['funky house'])
        roller = RollingQueue(Mock(enabled=True,hints=Mock(return_value=())))
        roller.tick(session,35)
        page = session.catalog_job
        page.phase = 'settle'
        client = Mock(catalog_step_budget=Mock(side_effect=lambda _:nullcontext()))
        selected = {'id':native['c']['engine']['selection_id'], 'artist':native['c']['artist'],
                    'folder':session.folder, 'metadata':native['c']}
        with (patch.object(session.catalog,'folder',return_value=session.folder),
              patch.object(session.catalog,'count',return_value=3),
              patch.object(session.catalog,'selected',side_effect=[PlaybackReadTimeout('No OSC response'), selected]),
              patch.object(session,'send') as send):
            for _ in range(4):
                session.service_catalog(client,35)
            self.assertEqual([call.args[1] for call in send.call_args_list],
                             ["browser_window 'songs' & browser_scroll 'top'", 'browser_scroll +1'])
        self.assertEqual(page.seen,{native['c']['id']})
        self.assertEqual(page.examined,2)
        self.assertTrue(page.done)
        self.assertIsNone(page.genre_page_unavailable)
        roller.tick(session,35)
        draft = session.state['queuedUpdate']
        self.assertEqual(draft['rollingTrackId'],native['c']['id'])
        self.assertEqual(draft['protectedIds'],[native[key]['id'] for key in 'ab'])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_empty_exact_lookups_release_next_page_without_global_cooldown(self):
        rows = [{**track(key),'artist':f'Artist {key}','genre':'Funky House','duration':300,
                 'catalog':{'provider':'beatport','track_id':str(number)},
                 'engine':{'selection_id':locator_digest(f'netsearch://bp{number}')}}
                for number,key in enumerate('ab',1)]
        rows[1]['label'] = 'Verified Label'
        self.timed_set(['a','b'],rows=rows,seen=[],index=1)
        session = self.session
        session.update(curatorOpeningGenres=['funky house'])
        lead = {'artist':'Public Artist','title':'Empty Title','genres':['Funky House']}
        curator = Mock(enabled=True,hints=Mock(return_value=(lead,)))
        roller = RollingQueue(curator)
        roller.timed_scope = timed_catalog_scope(session.snapshot(),session.folder)
        roller.exact_native_misses = 2
        roller.tick(session,35)
        page = session.catalog_job
        self.assertEqual(page.terms,['funky house'])
        page.phase = 'read'
        client = Mock(catalog_step_budget=Mock(side_effect=lambda _:nullcontext()))
        with (patch.object(session.catalog,'folder',return_value=session.folder),
              patch.object(session.catalog,'selected',side_effect=PlaybackReadTimeout('No OSC response'))):
            session.service_catalog(client,35)
        self.assertTrue(page.done)
        self.assertEqual(session.state['events'][-1]['nativePage']['phase'],'read')
        self.assertEqual(session.state['events'][-1]['nativePage']['offset'],0)
        roller.tick(session,35)
        exact = session.catalog_job
        self.assertEqual(exact.terms,['Public Artist Empty Title'])
        clock = [4.]
        exact.clock = lambda:clock[0]
        exact.deadline = 12.
        exact.phase = 'settle'
        with (patch.object(session.catalog,'folder',return_value=session.folder),
              patch.object(session.catalog,'count',return_value=0) as count,
              patch.object(session.catalog,'selected') as selected,
              patch.object(session.catalog,'reset') as reset):
            session.service_catalog(client,35)
            clock[0] += .25
            session.service_catalog(client,35)
            self.assertEqual(count.call_count,2)
            selected.assert_not_called()
            reset.assert_not_called()
        self.assertTrue(exact.exact_empty_results)
        self.assertTrue(exact.done)
        roller.tick(session,35)
        self.assertEqual(session.catalog_job.terms,['Verified Label'])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_timed_artist_tail_pages_verified_style_when_exact_leads_run_out(self):
        rows = [{**track(key), 'artist':artist, 'genre':genre, 'duration':300}
                for key, artist, genre in (('a','Opener','House'), ('b','Tail Artist','House'),
                                            ('c','Wrong Genre','Trance'), ('d','Tail Artist','House'),
                                            ('e','Distinct Artist','House'), ('f','Opener','House'))]
        rows[-1].update(title='A (Extended Mix)', remix='Extended Mix')
        native = self.timed_set(['a','b'],rows=rows,seen=[],index=1)
        session = self.session
        session.update(agentDirection='Play something by Opener',entryCadence=[30,60],
                       startup={'requestedIds':[native['a']['id']]})
        curator = Mock(enabled=True, hints=Mock(return_value=()), related_artists=Mock(return_value=()),
                       pending_hints=Mock(return_value=False))
        roller = RollingQueue(curator)
        roller.timed_scope = timed_catalog_scope(session.snapshot(),session.folder)
        roller.searched = {'opener','tail artist','house'}

        from hyphy_engine.rolling_queue import DISCOVERY
        with patch.object(DISCOVERY,'hints',return_value=()):
            roller.tick(session,40,tail_runway=40)
        job = session.catalog_job
        self.assertEqual(job.terms,['house'])
        self.assertEqual(job.genre_page_start,0)
        self.assertTrue(job.opening_genre_catalog)
        job.phase = 'read'
        self.read_timed_catalog_rows([native[key] for key in 'cdfe'])
        self.assertEqual((job.examined,job.seen,job.genre_page_next),(4,{native['e']['id']},4))
        roller.tick(session,35,tail_runway=35)
        self.assertEqual(session.state['queuedUpdate']['rollingTrackId'],native['e']['id'])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_timed_genre_early_page_yields_at_the_prepared_handoff_reserve(self):
        native = self.timed_set(['a','b'],seen=[])
        session = self.session
        ids = [native[key]['id'] for key in 'ab']
        session.state['executionPlan']['orderIds'] = ids
        session.update(curatorOpeningGenres=['house'],entryCadence=[30]*2,telemetry={
            'sampledAt':time.time(),'crossfader':0,'decks':[
                {'deck':1,'id':ids[0],'playing':True},
                {'deck':2,'id':ids[1],'playing':False}]})
        curator = Mock(enabled=True)
        curator.hints.return_value = ()
        roller = RollingQueue(curator)
        roller.tick(session,28,lookahead_seconds=28)
        job = session.catalog_job
        self.assertIsInstance(job.genre_page,tuple)
        self.assertIsInstance(job.early_native_authority,tuple)
        client = Mock(catalog_step_budget=Mock(side_effect=lambda _:nullcontext()))
        with patch.object(job,'step') as step:
            session.service_catalog(client,28,lookahead_seconds=19.9)
        step.assert_not_called()
        self.assertTrue(job.done)

    @staticmethod
    def genre_peer(name, anchor):
        return RelatedArtist(name,'00000000-0000-0000-0000-000000000002',
                             'https://api.listenbrainz.org/1/lb-radio/artist/00000000-0000-0000-0000-000000000001',
                             anchor,datetime.now(timezone.utc))

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_explicit_genre_reserve_searches_verified_new_peer_without_disturbing_signed_pair(self):
        from dataclasses import replace

        session,native,ids,_,roller = self.generic_timed_reserve(explicit=True,genre='Disco')
        curator = roller.hyphy_curator
        curator.hints.return_value = ()
        peer = self.genre_peer(native['d']['artist'],native['a']['artist'])
        curator.related_artists.return_value = (
            replace(peer,anchor='Unrelated artist'),
            replace(peer,name=native['b']['artist']),
            replace(peer,name='Expired artist',observed_at=peer.observed_at-timedelta(days=8)),
            peer,
        )
        plan = session.state['executionPlan']
        roller.tick(session,45,lookahead_seconds=45)
        reserve = session.catalog_job
        self.assertEqual(reserve.terms,[peer.name])
        self.assertEqual(reserve.max_rows,8)
        self.assertEqual(reserve.seconds,8)
        self.assertEqual(reserve.required_folder,session.folder['id'])
        self.assertCountEqual([row['id'] for row in curator.related_artists.call_args.args[0]],ids[:2])
        self.assertFalse(reserve.rolling_accepts(native['e']))
        self.assertFalse(reserve.rolling_accepts({**native['d'],'genre':'Tech House'}))
        self.assertFalse(reserve.rolling_accepts({**native['d'],'engine':{
            **native['d']['engine'],'folder_id':locator_digest('another root')}}))
        first, cued = session.state['order']
        reserve.authorize()
        session.update(order=[{**first,'genre':'Tech House'},cued])
        with self.assertRaises(BridgeError):
            reserve.authorize()
        session.update(order=[first,cued])
        session.update(entryCadenceRevision=2)
        with self.assertRaises(BridgeError):
            reserve.authorize()
        self.assertIsNone(session.state['queuedUpdate'])
        self.assertIs(session.state['executionPlan'],plan)

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_explicit_genre_reserve_prefers_the_measured_less_exposed_anchor(self):
        for scenario in ('preferred ready','preferred cold','no measured preference'):
            with self.subTest(scenario=scenario):
                if scenario!='preferred ready':
                    self.setUp()
                session,native,ids,_,roller = self.generic_timed_reserve(committed_count=4,explicit=True,genre='Disco')
                self.addCleanup(session.crate.close)
                preferred_eligible = scenario!='no measured preference'
                a,b,f,g = session.state['order']
                order = [
                    {**a,'artist':'Frequent Artist','engineChecked':preferred_eligible},
                    {**b,'artist':'New Artist, New Collaborator, Third Artist',
                     'bpm':155. if preferred_eligible else 110.,'engineChecked':True},
                    {**f,'bpm':110.,'engineChecked':True},
                    {**g,'artist':'Frequent Artist, Frequent Collaborator','engineChecked':preferred_eligible},
                ]
                session.update(order=order,index=2,telemetry={'sampledAt':time.time(),'crossfader':0.,'decks':[
                    {'deck':1,'id':ids[2],'playing':True,'loaded':True},
                    {'deck':2,'id':ids[3],'playing':False,'loaded':True}]})
                frequent = self.genre_peer(native['d']['artist'],order[0]['artist'])
                fresh = self.genre_peer(native['e']['artist'],order[1]['artist'])
                cached = {frequent.anchor:frequent}
                if scenario=='preferred ready':
                    cached[fresh.anchor] = fresh

                def view(name):
                    edge = cached.get(name)
                    if edge is None:
                        return SimpleNamespace(status='missing',radio=None)
                    radio = SimpleNamespace(source_url=edge.source_url,observed_at=edge.observed_at,
                                            related_artists=((edge.artist_id,edge.name),))
                    return SimpleNamespace(status='ready',radio=radio)

                cache = Mock(get=Mock(side_effect=view))
                curator = HyphyCuratorRefill(enabled=True,artist_relations=cache,clock=lambda:100.)
                curator.relation_requested_at = 100.
                curator.hints = Mock(return_value=())
                roller.hyphy_curator = curator
                roller.tick(session,45,lookahead_seconds=45)
                reserve = session.catalog_job
                self.assertEqual(reserve.terms,[fresh.name if scenario=='preferred ready' else frequent.name])
                reads = [call.args[0] for call in cache.get.call_args_list]
                self.assertEqual(reads[:4],[order[3]['artist'],frequent.anchor,'Frequent Collaborator',f['artist']])
                self.assertEqual(reads[4:],[fresh.anchor] if preferred_eligible else [])
                cache.refresh.assert_not_called()
                if scenario=='preferred ready':
                    self.assertTrue(reserve.rolling_accepts(native['e']))
                    self.assertFalse(reserve.rolling_accepts({**native['e'],'genre':'Tech House'}))
                    reserve.authorize()
                    session.update(order=[order[0],{**order[1],'bpm':110.},*order[2:]])
                    with self.assertRaises(BridgeError):
                        reserve.authorize()
                self.assertIsNone(session.state['queuedUpdate'])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_explicit_genre_retry_uses_peer_instead_of_current_credit_and_stages_only_native_match(self):
        session = self.session
        roller,native,base = self.exhausted_explicit_genre_tail()
        peer = self.genre_peer(native['c']['artist'],'Opener')
        roller.hyphy_curator.related_artists.return_value = (peer,)
        with patch('hyphy_engine.rolling_queue.monotonic',return_value=10):
            roller.tick(session,45,tail_runway=45)
        with patch('hyphy_engine.rolling_queue.monotonic',return_value=19):
            roller.tick(session,45,tail_runway=45)
        job = session.catalog_job
        self.assertIsNot(job,base)
        self.assertEqual(job.terms,[peer.name])
        self.assertEqual(roller.timed_genre_tail_retry.attempts,{('replacement',0)})
        self.assertEqual(job.required_folder,session.folder['id'])
        wrong_provider = {**native['x'],'artist':peer.name}
        wrong_style = {**native['d'],'artist':peer.name}
        job.phase = 'read'
        self.read_timed_catalog_rows([wrong_provider,wrong_style,native['c']],exact=True)
        self.assertEqual(job.seen,{native['c']['id']})
        self.assertEqual(job.native_rejections,{'genreMismatch':1,'provider':1})
        roller.tick(session,45,tail_runway=45)
        draft = session.state['queuedUpdate']
        self.assertEqual(draft['rollingTrackId'],native['c']['id'])
        self.assertEqual(draft['protectedIds'],[native['a']['id'],native['b']['id']])
        self.assertTrue(session.queue_revision_authorized(draft))

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_explicit_genre_peers_do_not_start_the_general_related_prefetch_during_analysis(self):
        session,native,_,_,roller = self.generic_timed_reserve(explicit=True,genre='Funky House')
        roller.hyphy_curator.related_artists.return_value = (self.genre_peer(native['e']['artist'],native['a']['artist']),)
        roller.hyphy_curator.hints.return_value = ()
        pending = {'id':'analyzing','status':'analyzing','tracks':[*session.state['order'],native['d']],
                   'rollingTrackId':native['d']['id']}
        session.update(queuedUpdate=pending)
        session.background_job = Mock(revision='analyzing',navigation_idle=Mock(return_value=True))
        with patch.object(roller,'search_related') as general_prefetch:
            roller.tick(session,45,lookahead_seconds=45)
            general_prefetch.assert_not_called()
        self.assertIs(session.state['queuedUpdate'],pending)

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_timed_tail_stocks_next_candidate_while_its_primary_cues_are_measured(self):
        from hyphy_engine.background_analysis import BackgroundAnalysis
        from hyphy_engine.preparation_pool import PreparationPool

        session,native,ids,full,roller = self.generic_timed_reserve(explicit=True,genre='Disco')
        roller.hyphy_curator.hints.return_value = ()
        playing = {'deck':2,'id':ids[1],'playing':True,'loaded':True}
        paused = {'deck':1,'id':ids[0],'playing':False,'loaded':True}
        original_telemetry = {'sampledAt':time.time(),'crossfader':1,'decks':[paused,playing]}
        session.update(index=1,telemetry=original_telemetry)
        primary = native['d']['id']
        secondary = native['e']['id']
        session.revise_queue([*ids[:2],primary],'Existing automatic choice',source='planner')
        draft = session.state['queuedUpdate']
        draft.update(status='analyzing',rollingTrackId=primary,timedScope=timed_catalog_scope(session.state,session.folder))
        pool = PreparationPool(session,draft['id'],[native['d']])
        pool.pending.clear()
        child = BackgroundAnalysis(session,draft['id'],[native['d']],deck=3)
        pool.jobs = [child]
        session.background_job = pool
        original_page = session.catalog_job
        roller.tick(session,42,lookahead_seconds=34)
        self.assertIs(session.catalog_job,original_page)
        child.loaded = native['d']['engine']['selection_id']
        roller.tick(session,42,lookahead_seconds=34)
        page = session.catalog_job
        self.assertIsNotNone(page.timed_reserve_scope)
        self.assertEqual(page.required_folder,session.folder['id'])
        self.assertEqual(page.max_rows,8)
        self.assertIs(session.state['queuedUpdate'],draft)
        self.assertEqual(len(session.state['order']),2)
        page.authorize()
        self.read_reserve_page(session,[native['d'],native['c'],native['e']])
        self.assertEqual(page.seen,{native['e']['id']})
        self.assertEqual(page.native_rejections,{'duplicateRecording':1,'genreMismatch':1})
        self.assertIs(session.state['queuedUpdate'],draft)

        child.loaded = None
        with self.assertRaisesRegex(BridgeError,'look|catalog|changed'):
            page.authorize()
        child.loaded = native['d']['engine']['selection_id']
        control = session.state['copilot']
        control['held'] = True
        with self.assertRaises(BridgeError):
            page.authorize()
        control['held'] = False
        session.update(telemetry={'sampledAt':time.time(),'crossfader':1,
                                  'decks':[{**paused,'id':native['c']['id']},playing]})
        with self.assertRaisesRegex(BridgeError,'look|catalog|changed'):
            page.authorize()
        session.update(telemetry=original_telemetry)
        page.finish('Genre page completed.')
        roller.tick(session,40,lookahead_seconds=32)
        self.assertEqual(len([e for e in session.state['events'] if e.get('stage')=='native-reserve-during-analysis']),1)

        pool.done = True
        pool.result = [row for row in full['tracks'] if row['id']==primary]
        with (patch.object(pool,'step'),patch.object(pool,'close'),patch.object(session,'verify_analysis_receipts')):
            session.service_background(Mock(),35)
            applied,_ = session.adopt_queue(1)
        self.assertEqual([row['id'] for row in applied],[*ids[:2],primary])
        session.update(telemetry={**original_telemetry,'sampledAt':time.time(),
                                  'decks':[{**paused,'id':primary},playing]})
        roller.tick(session,35,lookahead_seconds=25)
        secondary_draft = session.state['queuedUpdate']
        self.assertEqual(secondary_draft['rollingTrackId'],secondary)
        self.assertEqual(secondary_draft['status'],'needs-analysis')
        self.assertEqual(secondary_draft['protectedIds'],[*ids[:2],primary])
        self.assertEqual([row['id'] for row in session.state['order']],[*ids[:2],primary])
        complete = Mock(done=True,error=None,revision=secondary_draft['id'],cache={},
                        result=[row for row in full['tracks'] if row['id']==secondary])
        complete.snapshot.return_value = {'message':'Replay-verified second recording.'}
        with (patch('hyphy_engine.vdj_session.BackgroundAnalysis',return_value=complete),
              patch.object(session,'verify_preparation_quarantine'),patch.object(session,'verify_analysis_receipts')):
            session.service_background(Mock(),25)
            applied,_ = session.adopt_queue(1)
        self.assertEqual([row['id'] for row in applied],[*ids[:2],primary,secondary])


    def generic_timed_reserve(self, *, committed_count=2, explicit=False, genre='Tech House', provider='beatport'):
        from hyphy_engine import ai_mix, cue_planner
        from test_cue_planner import fixture

        committed = 'ab' + 'fghijklmn'[:committed_count-2]
        stock = [(key, f'Prepared Artist {key}', genre) for key in committed]
        stock.extend((('c','Other Genre','Gospel'), ('d','Reserve Artist One',genre),
                      ('e','Reserve Artist Two',genre)))
        rows = [{**track(key,'2A',155),'artist':artist,'genre':genre,'duration':240,
                  'catalog':{'provider':provider,'track_id':str(index+1)}}
                for index,(key,artist,genre) in enumerate(stock)]
        if explicit:
            provider_prefix = 'ap' if provider=='apple-music' else 'bp'
            for index,row in enumerate(rows,1):
                row['engine'] = {'selection_id':locator_digest(f'netsearch://{provider_prefix}{index}')}
        native = self.timed_set(list(committed),rows=rows,seen=[])
        session = self.session
        order = session.state['order']
        _,full,review = fixture(count=len(rows))
        ids = [native[key]['id'] for key in committed + 'cde']
        for evidence,track_id in zip(full['tracks'],ids):
            evidence['id'] = track_id
        prefix = {**full,'tracks':full['tracks'][:committed_count]}
        prefix['fingerprint'] = cue_planner.fingerprint(prefix['tracks'])
        review['selections'] = [{**selection,'trackId':track_id}
                                for selection,track_id in zip(review['selections'],ids[:committed_count])]
        review['transitions'] = [{**transition,'fromId':first,'toId':second,'technique':'short-handoff','blendBeats':8}
                                 for transition,first,second in zip(review['transitions'],ids,ids[1:committed_count])]
        approved = ai_mix.validate_plan(review,prefix,30)
        plan = cue_planner.compile_plan(approved,prefix,order,30)
        session.update(analysis=prefix, aiReview=approved, executionPlan={**plan,'applied':True},
                       entryCadence=[60,30] if explicit else [30], secondsPerTrack=30,
                       curatorOpeningGenres=[genre.casefold()] if explicit else None,
                       telemetry={'sampledAt':time.time(),'crossfader':0,'decks':[
                           {'deck':1,'id':ids[0],'playing':True,'loaded':True},
                           {'deck':2,'id':ids[1],'playing':False,'loaded':True}]})
        curator = Mock(enabled=True)
        curator.related_artists.return_value = ()
        curator.hints.return_value = ({'artist':'Exact Lead Artist','title':'Unavailable Recording'},)
        return session, native, ids, full, RollingQueue(curator)

    def read_reserve_page(self, session, rows):
        job = session.catalog_job
        job.phase = 'read'
        client = Mock(catalog_step_budget=Mock(side_effect=lambda _:nullcontext()))
        with (patch.object(session.catalog,'folder',return_value=session.folder),
              patch.object(session.catalog,'selected',side_effect=[
                  {'id':row['engine']['selection_id'],'artist':row['artist'],'metadata':row} for row in rows]),
              patch.object(session,'send')):
            for _ in rows:
                session.service_catalog(client,23,lookahead_seconds=23)
        return job

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_short_timed_artist_reads_same_genre_page_at_three_upcoming(self):
        scenarios = (
            ('short artist set', [30], 'Named Artist', 18.8, 18.8, True),
            ('outside budget', [30], 'Named Artist', 17.8, 18.8, False),
            ('unverified lookahead', [30], 'Named Artist', 18.8, 17.8, False),
            ('longer cadence', [60,30], 'Named Artist', 18.8, 18.8, False),
            ('no artist scope', [30], None, 18.8, 18.8, False),
        )
        for scenario,cadence,artist,slack,lookahead,expected in scenarios:
            with self.subTest(scenario=scenario):
                self.setUp()
                session,_,ids,_,roller = self.generic_timed_reserve(committed_count=4,genre='Breakbeat')
                session.update(startup={'requestedIds':[ids[0]]},entryCadence=cadence,
                               curatorOpeningArtist=artist,agentDirection='Choose a first record, then related artists.')
                roller.hyphy_curator.hints.return_value = ()
                original = session.catalog_job
                original.timed_scope = timed_catalog_scope(session.rolling_queue_snapshot(),session.folder)
                roller.timed_scope = original.timed_scope
                roller.searched = {'breakbeat',*(row['artist'].casefold() for row in session.state['order'])}
                roller.tick(session,slack,lookahead_seconds=lookahead)
                if expected:
                    self.assertIsNot(session.catalog_job,original)
                    self.assertEqual(session.catalog_job.terms,['breakbeat'])
                    self.assertEqual(session.catalog_job.genre_page_start,0)
                    self.assertEqual(session.catalog_job.required_folder,session.folder['id'])
                    session.catalog_job.authorize()
                    self.assertEqual(session.state['rollingQueue']['reason'],'native-style-page')
                    self.assertIsNone(session.state.get('queuedUpdate'))
                    session.update(curatorOpeningGenres=['disco'])
                    with self.assertRaises(RollingCatalogRevoked):
                        session.catalog_job.authorize()
                else:
                    self.assertIs(session.catalog_job,original)

    @staticmethod
    def archive_fixture_record(template, catalog_id, bpm):
        digest = locator_digest(f'netsearch://bp{catalog_id}')
        return {**template,'id':'virtualdj:'+digest,'bpm':bpm,
                'title':f'Archive recording {catalog_id}','artist':f'Archive artist {catalog_id}',
                'engine':{**template['engine'],'selection_id':digest},
                'catalog':{'provider':'beatport','track_id':str(catalog_id)}}

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_timed_exact_curator_hint_uses_muted_preparation_without_reopening_catalog(self):
        from concurrent.futures import Future

        from hyphy_engine.hyphy_curator_refill import hint_key, propose_native_genre

        session, native, ids, _, roller = self.generic_timed_reserve(explicit=True,genre='Funky House')
        state = session.rolling_queue_snapshot()
        order = state['order']
        hints = propose_native_genre(order,('funky house',),folder=session.folder['id'],
                                    tempo=155,max_shift=8,candidates=[native['d']])
        self.assertEqual(hints[0]['native_reference'],('beatport',native['d']['catalog']['track_id']))
        now = [15]
        curator = HyphyCuratorRefill(enabled=True,clock=lambda:now[0],artist_relations=Mock())
        curator.key = (hint_key(state,order,'funky house'),())
        curator.requested_at = 10
        curator.requested_plan = 'plan-before-adoption'
        curator.future = Future()
        curator.future.set_result(hints)
        self.assertEqual(curator.ready_native_hints(state,order,'funky house'),hints)
        now[0] = 40
        self.assertEqual(curator.ready_native_hints(state,order,'funky house'),())
        now[0] = 15
        roller.hyphy_curator = curator
        # A browser label collision does not revoke an exact scoped reference.
        roller.timed_scope = timed_catalog_scope(state,session.folder)
        roller.searched.add(dj_discovery.normalized(f"{native['d']['artist']} {native['d']['title']}"))
        committed_plan = session.state['executionPlan']
        playing = session.state['telemetry']
        with (patch.object(session,'discover_more') as browse, patch.object(session,'send') as send):
            roller.tick(session,30)
            browse.assert_not_called()
            send.assert_not_called()
        draft = session.state['queuedUpdate']
        selected = native['d']['id']
        self.assertEqual(draft['status'],'needs-analysis')
        self.assertEqual(draft['protectedIds'],ids[:2])
        self.assertEqual(draft['rollingTrackId'],selected)
        self.assertEqual(draft['timedReserveScope']['source'],'curator-reference')
        self.assertIs(session.state['executionPlan'],committed_plan)
        self.assertIs(session.state['telemetry'],playing)
        event = next(row for row in reversed(session.state['events']) if row.get('trackId')==selected)
        self.assertEqual(event['musicEvidence']['nativePreparationSource'],'curator-reference')
        self.assertFalse(event['currentCatalogMatch'])

        # Exact locator support withdrawn before the actual spare load.
        # Prior analysis cannot authorize adoption of this draft.
        session.analysis_cache[selected] = {'id':selected}
        client = Mock()
        with patch.object(session.loader,'automatic_preparation_handle',return_value=None) as handle:
            session.service_background(client,30)
            handle.assert_called_once()
        self.assertEqual(client.mock_calls,[])
        self.assertEqual(session.state['queuedUpdate']['exactLoadMissId'],selected)
        self.assertEqual(session.state['queuedUpdate']['status'],'blocked')
        self.assertIs(session.state['executionPlan'],committed_plan)
        self.assertEqual([row['id'] for row in session.state['order']],ids[:2])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_timed_archive_supply_survives_a_working_reference_without_a_ranked_lead(self):
        from concurrent.futures import Future
        from hyphy_engine.hyphy_curator_refill import hint_key

        for working_bpm in (155,169):
            with self.subTest(working_bpm=working_bpm):
                if working_bpm!=155:
                    self.session.crate.close()
                    self.setUp()
                session, native, ids, _, roller = self.generic_timed_reserve(explicit=True,genre='Disco')
                archive = native['e']
                working = {**native['d'],'bpm':working_bpm}
                tail = {**native['b'],'bpm':165}
                session.crate.upsert(archive)
                session.crate.upsert(working)
                session.update(index=1,entryCadence=[30,60],order=[native['a'],tail],
                               candidates=[native['a'],tail,working],telemetry={
                    'sampledAt':time.time(),'crossfader':1,'decks':[
                        {'deck':1,'id':ids[0],'playing':False,'loaded':True},
                        {'deck':2,'id':ids[1],'playing':True,'loaded':True,'bpm':155}]})
                state = session.rolling_queue_snapshot()
                curator = HyphyCuratorRefill(enabled=True,clock=lambda:10,artist_relations=Mock())
                curator.key = (hint_key(state,state['order'],'disco'),())
                curator.requested_at = 9
                curator.future = working_result = Future()
                roller.hyphy_curator = curator
                read_started, read_released = threading.Event(), threading.Event()
                read_exact = session.crate.read_exact_metadata

                def archive_read(recording_ids):
                    read_started.set()
                    if not read_released.wait(2):
                        raise AssertionError('Fixture did not release the archive read.')
                    return read_exact(recording_ids)

                with (patch.object(roller,'search',return_value=False),
                      patch.object(session.crate,'read_exact_metadata',side_effect=archive_read) as read,
                      patch.object(session,'send') as send):
                    try:
                        if working_bpm==155:
                            roller.tick(session,48,tail_runway=48)
                            self.assertIsNone(curator.archive_native_lookup)
                            working_result.set_result(())
                        roller.tick(session,48,tail_runway=25)
                        self.assertIsNone(curator.archive_native_lookup)
                        roller.tick(session,48,tail_runway=48)
                        self.assertTrue(read_started.wait(2))
                        active = curator.archive_native_lookup
                        roller.tick(session,48,tail_runway=48)
                        self.assertIs(curator.archive_native_lookup,active)
                        self.assertIsNone(session.state['queuedUpdate'])
                    finally:
                        read_released.set()
                    self.assertEqual([row['id'] for _,row in active.future.result(timeout=2)],[archive['id']])
                    read.assert_called_once_with((archive['id'],))
                    # A new working rank can be pending when the independent
                    # archive result arrives. Keep its already-owned result.
                    curator.future = Future()
                    roller.tick(session,48,tail_runway=48)
                    send.assert_not_called()

                draft = session.state['queuedUpdate']
                self.assertEqual(draft['rollingTrackId'],archive['id'])
                self.assertEqual(draft['timedReserveScope']['source'],'curator-reference')
                self.assertEqual([row['id'] for row in session.state['order']],ids[:2])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_timed_archive_lead_reaches_fresh_spare_preparation_without_browser_actions(self):
        from hyphy_engine.background_analysis import BackgroundAnalysis
        from hyphy_engine.record_crate import RecordCrate
        from hyphy_engine.recording_availability import RecordingAvailability
        from hyphy_engine.track_metadata import catalog_track
        from test_preparation_pool import PoolPeer

        session, native, ids, _, roller = self.generic_timed_reserve(explicit=True,genre='Funky House')
        session.crate.close()
        session.crate = RecordCrate()
        session.availability = RecordingAvailability()
        session.crate.availability = session.availability
        self.addCleanup(session.crate.close)
        selected = native['d']['id']
        for committed in (native['a'],native['b']):
            session.crate.upsert(committed)
        preview = {**native['c'],'genre':'Funky House','playback_verified':True}
        session.crate.upsert(preview)
        session.availability.record_preview_only(preview['id'],'beatport',30,{
            'source':'native-dialog','reference':'preview-fixture','sha256':'a'*64})
        scanned = catalog_track({**native['d'],'id':native['d']['engine']['selection_id'],
                                 'folder':session.folder,'duration_ms':240_000},
                                namespace='virtualdj',source='native-catalog')
        self.assertIs(scanned['playback_verified'],False)
        measured, _ = session.crate.upsert(scanned,source='analysis',analysis='analyzed')
        self.assertIs(measured['engineChecked'],True)
        decoded_short = self.archive_fixture_record(native['d'],11,155)
        session.crate.upsert({**decoded_short,'playback_verified':True})
        session.availability.record(decoded_short['id'],'limited-decoded-audio','Fixture decoder only received 30 seconds.')
        tagged_short = self.archive_fixture_record(native['d'],12,155)
        session.crate.upsert({**tagged_short,'duration':30,'playback_verified':True})
        tempo_decoy = self.archive_fixture_record(native['d'],6,147)
        session.crate.upsert(tempo_decoy)
        wrong_root = {**native['e'],'engine':{**native['e']['engine'],'folder_id':locator_digest('other root')}}
        session.crate.upsert(wrong_root)
        initial_plan = session.state['executionPlan']
        zero_pitch = [{**row,'maxPitchPercent':0} for row in initial_plan['tempoSchedule']]
        session.update(index=1,candidates=[native['a'],native['b']],maxTempoShift=0,
                       executionPlan={**initial_plan,'tempoSchedule':zero_pitch},telemetry={
            'sampledAt':time.time(),'crossfader':0,'decks':[
                {'deck':1,'id':ids[1],'playing':True,'loaded':True},
                {'deck':2,'id':ids[0],'playing':False,'loaded':True}]})
        curator = HyphyCuratorRefill(enabled=True,clock=lambda:10,artist_relations=Mock())
        roller.hyphy_curator = curator
        plan, playing = session.state['executionPlan'], session.state['telemetry']
        real_read = session.crate.read_exact_metadata
        owner = threading.current_thread()
        read_started, finish_read = threading.Event(), threading.Event()

        def worker_read(recording_ids):
            self.assertIsNot(threading.current_thread(),owner)
            read_started.set()
            if not finish_read.wait(2):
                raise AssertionError('Fixture did not release archive read')
            return real_read(recording_ids)

        with (patch.object(session.crate,'read_exact_metadata',side_effect=worker_read) as read,
              patch.object(session,'discover_more',side_effect=BridgeError('Fixture browser closed')) as browse,
              patch.object(session,'send') as send):
            try:
                roller.tick(session,45,tail_runway=25)
                self.assertIsNone(curator.archive_native_lookup)
                roller.tick(session,45,tail_runway=45)
                self.assertTrue(read_started.wait(2))
                self.assertIsNone(session.state['queuedUpdate'])
            finally:
                finish_read.set()
            earlier = curator.archive_native_lookup
            result = earlier.future.result(timeout=2)
            read.assert_called_once_with((selected,))
            self.assertEqual([row['id'] for _,row in result],[selected])
            session.cancel.set()
            try:
                roller.tick(session,45,tail_runway=45)
                self.assertIs(curator.archive_native_lookup,earlier)
                self.assertIsNone(session.state['queuedUpdate'])
            finally:
                session.cancel.clear()
            session.update(entryCadenceRevision=1)
            roller.tick(session,45,tail_runway=45)
            replacement = curator.archive_native_lookup
            self.assertNotEqual(replacement.scope,earlier.scope)
            self.assertIsNone(session.state['queuedUpdate'])
            self.assertNotIn(selected,[row['id'] for row in session.state['candidates']])
            replacement.future.result(timeout=2)
            browse.reset_mock()
            with patch.object(session,'hydrate_records',side_effect=AssertionError('No transport hydration')):
                roller.tick(session,45,tail_runway=45)
            browse.assert_not_called()
            send.assert_not_called()

        draft = session.state['queuedUpdate']
        self.assertEqual(draft['rollingTrackId'],selected)
        self.assertEqual(draft['timedReserveScope']['source'],'curator-reference')
        candidate = next(row for row in session.state['candidates'] if row['id']==selected)
        self.assertNotIn('engineChecked',candidate)
        self.assertIs(candidate['playback_verified'],False)
        self.assertIs(session.state['executionPlan'],plan)
        self.assertIs(session.state['telemetry'],playing)
        self.assertIsNone(session.adopt_queue(1))
        self.assertEqual([row['id'] for row in session.state['order']],ids[:2])

        peer = PoolPeer()
        with patch.object(BackgroundAnalysis,'step',autospec=True):
            session.service_background(peer,45)
        child = session.background_job.jobs[0]
        self.assertTrue(child.require_fresh_decode)
        self.assertEqual(child.exact_preparation.value_for(native['d']['engine']['selection_id']), 'netsearch://bp4')

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_first_successor_prefetch_waits_for_the_same_measured_opener_route(self):
        from hyphy_engine.background_analysis import BackgroundAnalysis
        from hyphy_engine.record_crate import RecordCrate
        from test_preparation_pool import PoolPeer

        for change in ('none','root','tempo','stop','request','still-verifying'):
            with self.subTest(change=change):
                if change!='none':
                    self.setUp()
                session, native, _, _, roller = self.generic_timed_reserve(explicit=True,genre='Disco')
                session.crate.close()
                session.crate = RecordCrate()
                session.crate.availability = session.availability
                self.addCleanup(session.crate.close)
                cadence = [30,60]
                folder = locator_digest('applemusic:')
                session.folder = {'id':folder}

                def exact_record(template, provider, number, bpm):
                    prefix = 'ap' if provider=='apple-music' else 'bp'
                    digest = locator_digest(f'netsearch://{prefix}{number}')
                    return {**template,'id':'virtualdj:'+digest,'bpm':bpm,
                            'engine':{'selection_id':digest,'folder_id':folder},
                            'catalog':{'provider':provider,'track_id':str(number)}}

                opener = exact_record(native['a'],'apple-music',1,112.414)
                prior = exact_record(native['b'],'beatport',1,125)
                successor = exact_record(native['d'],'apple-music',2,120)
                mismatch = exact_record(native['e'],'beatport',2,112.414)
                too_fast = exact_record(native['e'],'apple-music',3,122.785)
                for row in (successor,mismatch,too_fast):
                    session.crate.upsert(row,source='analysis',analysis='analyzed')
                original = session.state['executionPlan']
                plan = {**original,'orderIds':[opener['id']],'targetBpm':opener['bpm'],
                        'tempoSchedule':[{**original['tempoSchedule'][0],'trackId':opener['id'],
                                          'fromBpm':opener['bpm'],'toBpm':opener['bpm']}]}
                startup = {'id':'opening-start','status':'analyzing','playingAt':1,'openingId':opener['id'],
                           'requestedIds':[opener['id']],'deck':2,'targetBpm':opener['bpm']}
                telemetry = {'sampledAt':time.time(),'crossfader':1,'decks':[
                    {'deck':1,'id':prior['id'],'playing':False,'loaded':True},
                    {'deck':2,'id':opener['id'],'playing':True,'loaded':True,'bpm':opener['bpm']}]}
                session.update(index=0,order=[opener],candidates=[opener,prior],executionPlan=None,startup=startup,
                               entryCadence=cadence,telemetry=telemetry)
                roller.remember_manual_program(prior)
                clock = [0.]
                curator = HyphyCuratorRefill(lookup=Mock(return_value=()),enabled=True,clock=lambda:clock[0],
                                             artist_relations=Mock())
                roller.hyphy_curator = curator
                with (patch.object(session,'discover_more',side_effect=BridgeError('Fixture browser exhausted')) as browse,
                      patch.object(session,'send') as send):
                    with session.lock:
                        roller.prefetch_opening_hints(session)
                    self.assertIsNotNone(curator.archive_native_lookup)
                    lookup = curator.archive_native_lookup
                    self.assertEqual([row['id'] for _,row in lookup.future.result(timeout=2)],[successor['id']])
                    clock[0] = 19.3
                    roller.tick(session,22,tail_runway=22)
                    self.assertIsNone(session.state['queuedUpdate'])
                    self.assertEqual(session.state['candidates'],[opener,prior])
                    self.assertIs(curator.archive_native_lookup,lookup)
                    if change!='still-verifying':
                        startup['status'] = 'ready'
                    analysis = session.state['analysis']
                    session.update(executionPlan=plan,startup=startup,analysis={
                        **analysis,'tracks':[{**analysis['tracks'][0],'id':opener['id']}]})
                    if change=='root':
                        session.folder = {'id':locator_digest('beatport:')}
                    elif change=='tempo':
                        startup['targetBpm'] = 114
                        telemetry['decks'][1]['bpm'] = 114
                    elif change=='stop':
                        session.cancel.set()
                    elif change=='request':
                        session.update(agentDirection='Start a different Disco set')
                    roller.tick(session,22,tail_runway=22)
                    send.assert_not_called()

                draft = session.state['queuedUpdate']
                if change!='none':
                    self.assertIsNone(draft)
                    self.assertNotIn(successor['id'],{row['id'] for row in session.state['candidates']})
                    continue
                browse.assert_not_called()
                self.assertEqual(draft['source'],'planner')
                self.assertEqual(draft['status'],'needs-analysis')
                self.assertEqual(draft['rollingTrackId'],successor['id'])
                self.assertEqual(draft['timedReserveScope']['source'],'curator-reference')
                self.assertTrue(any(event.get('stage')=='first-successor-prefetched'
                                    for event in session.state['events']))
                self.assertEqual(session.state['order'],[opener])
                self.assertIs(session.state['telemetry'],telemetry)
                self.assertIsNone(session.adopt_queue(0))
                with patch.object(BackgroundAnalysis,'step',autospec=True):
                    session.service_background(PoolPeer(),22)
                child = session.background_job.jobs[0]
                self.assertTrue(child.require_fresh_decode)
                self.assertEqual(child.exact_preparation.value_for(successor['engine']['selection_id']),
                                 'netsearch://ap2')

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_first_successor_prepares_on_a_second_spare_before_the_first_handoff(self):
        import copy
        import queue
        from types import SimpleNamespace
        from hyphy_engine import copilot_commands, cue_planner, deck_rotation
        from hyphy_engine.background_analysis import BackgroundAnalysis, VerifiedOpeningDecode
        from hyphy_engine.opening_playback import OpeningHandoffHeld, prepare_rolling_opener
        from hyphy_engine.vdj_session import Cancelled
        from test_analysis_cleanup import CleanupPeer
        from test_cue_planner import fixture

        for outcome in ('verified','occupied','wrong-provider','changed-root','native-root','stale-receipt',
                        'stop','late','fit-rejected','cleanup-window','fast-opener','pending-load','unsafe-pending-load',
                        'four-deck-rotation','working-catalog','working-pinned','working-changed-at-release',
                        'working-synced','playhead-jump','beat-jump','tempo-jump','loop-started','after-measurement-jump',
                        'release-clock-jump','initially-frozen','frozen-program','frozen-position','frozen-beat',
                        'early-native-loop','native-loop-at-release','unknown-loop-at-release',
                        'next-cadence-unproven','no-following-reserve','inverse-cadence','inverse-cadence-revoked',
                        'decode-only','carry-cues','carry-no-exit','carry-native-root','carry-peer-play','carry-expired',
                        'carry-peer-during-release','carry-peer-at-loop-read','carry-peer-between-slices','carry-stop'):
            with self.subTest(outcome=outcome):
                if outcome!='verified':
                    self.setUp()
                session, native, _, _, roller = self.generic_timed_reserve(explicit=True,genre='Disco')
                four_decks = outcome=='four-deck-rotation'
                working = outcome.startswith('working-')
                inverse = outcome.startswith('inverse-cadence')
                carry = outcome.startswith('carry-')
                first_interval, following_interval = (60,30) if inverse else (30,60)
                stalled = outcome in ('initially-frozen','frozen-program','frozen-position','frozen-beat')
                opening_deck = 1 if four_decks or carry else 2
                if four_decks:
                    session.decks = deck_rotation.FOUR
                folder = locator_digest('applemusic:')
                session.folder = {'id':folder}
                opener_url, successor_url = 'netsearch://ap1', 'netsearch://ap2'
                if outcome=='wrong-provider':
                    successor_url = 'netsearch://bp2'

                def recording(template, locator, provider, number):
                    digest = locator_digest(locator)
                    return {**template,'id':'virtualdj:'+digest,'bpm':120,
                            'engine':{'selection_id':digest,'folder_id':folder},
                            'catalog':{'provider':provider,'track_id':number}}

                first = recording(native['a'],opener_url,'apple-music','1')
                provider = 'beatport' if outcome=='wrong-provider' else 'apple-music'
                next_track = recording(native['d'],successor_url,provider,'2')
                if working:
                    next_track['engineChecked'] = True
                    session.crate.upsert(next_track,source='analysis',analysis='analyzed')
                prior = recording(native['b'],'netsearch://bp1','beatport','1')
                roller.remember_manual_program(prior)
                features, report, _ = fixture(2,seconds=first_interval)
                evidence = {}
                for deck, track in ((3,first),(4,next_track)):
                    row = {**report['tracks'][deck-3],**track,'energyMap':{'reportDigest':f'report-{deck}','coverage':1},
                           'points':[{'label':'realEnd','seconds':238}], 'preparationSeconds':first_interval,
                           'timedPreparation':True}
                    cue = row['cueCandidates'][0]
                    opening_exit = 64+first_interval*2
                    cue.update(entryBeat=64,entrySeconds=32,exitBeat=opening_exit,exitSeconds=opening_exit/2,
                               endBeat=opening_exit+32,endSeconds=opening_exit/2+16)
                    if deck==3 and carry:
                        if outcome=='carry-no-exit':
                            cue.update(maxBlendBeats=8,endBeat=opening_exit+8,endSeconds=opening_exit/2+4)
                        else:
                            later = {**cue,'id':'carry-later-outro'}
                            for field in ('entryBeat','exitBeat','endBeat'):
                                later[field] += 64
                            for field in ('entrySeconds','introEndSeconds','exitSeconds','endSeconds'):
                                later[field] += 32
                            row['cueCandidates'].append(later)
                    if deck==4:
                        if outcome=='decode-only' or carry:
                            row['energyMap'].update(reportDigest='4'*64,verification='two-stable-scans-and-native-sound-end')
                        cue.update(introEndSeconds=48,exitBeat=128,exitSeconds=64,endBeat=160,endSeconds=80,
                                   spanBeats=64,maxBlendBeats=32)
                        offsets = ((0,16,32) if outcome=='next-cadence-unproven'
                                   else (0,48) if outcome=='no-following-reserve' else (0,16,48,112))
                        variants = []
                        for offset in offsets:
                            variant = {**cue,'id':f"successor-{offset}",'offsetBeats':offset}
                            for field in ('entryBeat','exitBeat','endBeat'):
                                variant[field] += offset
                            for field in ('entrySeconds','exitSeconds','endSeconds'):
                                variant[field] += offset/2
                            variants.append(variant)
                        row['cueCandidates'] = variants
                    evidence[deck] = row
                elapsed = [0.]
                begin = time.time()
                local_clock = SimpleNamespace(monotonic=lambda:elapsed[0],time=lambda:begin+elapsed[0])
                startup = {'id':'interleaved','status':'analyzing','playingAt':begin,'entryBeat':64,'entrySeconds':32,
                           'requestedIds':[first['id']],'openingId':first['id'],'deck':opening_deck,'targetBpm':120}
                session.update(order=[first],candidates=[first,prior]+([next_track] if working else []),
                               startup=startup.copy(),startedAt=begin,
                               analysis=None,aiReview=None,executionPlan=None,secondsPerTrack=first_interval,
                               entryCadence=[first_interval,following_interval])
                lead = {'native_reference':(provider,'2'),'title':next_track['title'],'artist':next_track['artist']}
                if working:
                    roller.hyphy_curator = HyphyCuratorRefill(lookup=Mock(return_value=()),enabled=True,
                        clock=local_clock.monotonic,artist_relations=Mock())
                else:
                    roller.hyphy_curator = Mock(enabled=True,ready_native_hints=Mock(return_value=()),
                        completed_archive_native_hints=Mock(return_value=((lead,next_track),)))
                prefetch = roller.prefetch_opening_hints

                def ready_lookup(owner, *, verified_opener):
                    self.assertIs(verified_opener, True)
                    prefetch(owner)
                    if working:
                        curator = roller.hyphy_curator
                        self.assertEqual(curator.archive_native_lookup.future.result(timeout=2),())
                        self.assertEqual([row['native_reference'] for row in curator.future.result(timeout=2)],
                                         [('apple-music','2')])

                release_timeout_charged = False
                metadata_changed = False
                release_seek = False
                at_release = False
                cadence_changed = False
                native_loop_reads = []

                class DeadlinePeer(CleanupPeer):
                    deadline = None

                    @contextmanager
                    def native_deadline(self, cutoff):
                        previous = self.deadline
                        self.deadline = cutoff if previous is None else min(cutoff,previous)
                        try:
                            yield
                        finally:
                            self.deadline = previous

                    def query(self, script, kind=None):
                        nonlocal release_timeout_charged, metadata_changed, release_seek, at_release, cadence_changed
                        if (outcome=='cleanup-window' and script=='deck 4 play' and not release_timeout_charged
                                and any(deck==4 for deck,_,_ in trace)):
                            release_timeout_charged = True
                            elapsed[0] += .87
                        if (outcome=='working-changed-at-release' and script=='deck 4 play' and not metadata_changed
                                and any(deck==4 for deck,_,_ in trace)):
                            metadata_changed = True
                            session.update(candidates=[first,prior,{**next_track,'remix':'Replaced working edition'}])
                        if (outcome=='release-clock-jump' and script=='deck 4 play'
                                and any(deck==4 for deck,_,_ in trace)):
                            release_seek = True
                        if (outcome=='carry-peer-during-release' and script=='deck 4 play'
                                and any(deck==4 for deck,_,_ in trace)):
                            self.values['deck 3 play'] = True
                        if (outcome=='carry-peer-at-loop-read' and script==f'deck {opening_deck} loop'
                                and any(deck==4 for deck,_,_ in trace)):
                            self.values['deck 3 play'] = True
                        if (outcome in ('native-loop-at-release','unknown-loop-at-release') and script=='deck 4 play'
                                and any(deck==4 for deck,_,_ in trace)):
                            at_release = True
                        if (outcome=='inverse-cadence-revoked' and script=='deck 4 play' and not cadence_changed
                                and any(deck==4 for deck,_,_ in trace)):
                            cadence_changed = True
                            session.update(entryCadence=[60,60],entryCadenceRevision='changed-cadence')
                        if self.deadline is not None and elapsed[0] >= self.deadline:
                            raise BridgeDeadlineReached('Injected native deadline')
                        if script==f'deck {opening_deck} loop':
                            native_loop_reads.append(self.deadline)
                            if at_release and outcome=='unknown-loop-at-release':
                                raise PlaybackReadTimeout('Native loop read did not reply.')
                            return outcome=='early-native-loop' or at_release
                        return super().query(script,kind)

                peer = DeadlinePeer()
                if carry:
                    peer.values.update({'deck 1 play':True,'deck 1 get_filepath':opener_url,
                                        "deck 1 cross_assign 'left'":True,'crossfader':0,'automix':False})
                if outcome=='occupied':
                    peer.values.update({'deck 4 loaded':True,'deck 4 get_filepath':'/Fixture/Operator.flac'})
                trace = []
                loads = []
                children = []
                changed = False

                def observe():
                    nonlocal changed
                    if not changed and elapsed[0] >= 8:
                        changed = True
                        if outcome=='changed-root':
                            session.folder = {'id':locator_digest('beatport:')}
                        elif outcome=='stop':
                            session.cancel.set()
                        elif outcome=='working-pinned':
                            session.update(setPins=[next_track['id']])
                    if outcome=='carry-peer-play' and session.state['startup']['status']=='ready':
                        peer.values['deck 3 play'] = True
                    if outcome=='carry-peer-between-slices' and elapsed[0]>=23:
                        peer.values['deck 3 play'] = True
                    if outcome=='carry-stop' and session.state['startup']['status']=='ready':
                        session.cancel.set()
                    changed_clock = 8 <= elapsed[0] < 8.2
                    seeking = release_seek or changed_clock and outcome in ('playhead-jump','after-measurement-jump')
                    beat_jump = changed_clock and outcome=='beat-jump'
                    synced = outcome in ('working-synced','playhead-jump','beat-jump','tempo-jump',
                                         'loop-started','after-measurement-jump','release-clock-jump') or stalled
                    movement = max(0,elapsed[0]-.28) if outcome=='initially-frozen' else elapsed[0]
                    position_seconds = 0 if outcome in ('frozen-program','frozen-position') else movement
                    beat_seconds = 0 if outcome in ('frozen-program','frozen-beat') else movement
                    current = {'deck':opening_deck,'id':first['id'],'playing':True,'loaded':True,
                               'bpm':121 if changed_clock and outcome=='tempo-jump' else 120,
                               'phaseClock':elapsed[0],'sync':synced,
                               'controls':{'loop':changed_clock and outcome=='loop-started'},
                               'position':32+position_seconds+(4 if seeking else 0),
                               'beatPosition':64+2*beat_seconds+(8 if seeking or beat_jump else 0)}
                    paused = {'deck':3-opening_deck,'id':prior['id'],'playing':False,'loaded':True}
                    decks = [current,paused] if opening_deck==1 else [paused,current]
                    if four_decks:
                        decks.extend({'deck':deck,'playing':False,'loaded':peer.values[f'deck {deck} loaded']}
                                     for deck in (3,4))
                    session.update(telemetry={'sampledAt':time.time(),'crossfader':opening_deck-1,'decks':decks})
                    return current, 200-elapsed[0]

                def load(client, deck, handle, digest, scope, target, *, dispatch, **options):
                    self.assertIs(client,peer)
                    self.assertTrue(options['require_empty'])
                    self.assertEqual(scope,folder)
                    url = opener_url if deck==3 else successor_url
                    self.assertEqual(handle.value_for(digest),url)
                    if deck==4 and outcome=='initially-frozen':
                        self.assertGreater(elapsed[0],.28)
                    dispatch(f'deck {deck} load')
                    loads.append((deck,elapsed[0]))
                    if deck==3 or outcome not in ('pending-load','unsafe-pending-load'):
                        peer.values.update({f'deck {deck} loaded':True,f'deck {deck} get_filepath':url})

                def claim(client, deck, action, *, dispatch):
                    self.assertIs(client,peer)
                    if peer.values[f'deck {deck} play'] or peer.values[f'deck {deck} loaded']:
                        return None, False
                    return dispatch(action), True

                def child(owner, revision, tracks, cache, *, deck):
                    job = BackgroundAnalysis(owner,revision,tracks,cache,deck=deck)
                    children.append(job)
                    identity = tracks[0]['engine']['selection_id']
                    started = elapsed[0]
                    complete = (6 if outcome=='fast-opener' else 22.08 if carry else 19.36) if deck==3 else (
                        50 if outcome=='carry-expired' else 23.5 if carry else
                        20.7 if outcome=='late' else 4 if outcome=='after-measurement-jump' else 19.4)

                    def native_slice(client, runway, kind, script, argument):
                        response = queue.Queue()
                        job.pending.put((kind,script,argument,response))
                        BackgroundAnalysis.step(job,client,runway)
                        return response.get_nowait()

                    def service(client, runway):
                        if job.thread is None:
                            job.acquire(client)
                            job.thread = Mock()
                            result = native_slice(client,runway,'load','',{'browserEpoch':0,'track':tracks[0],
                                'folderId':folder,'located':(job.exact_preparation,object())})
                            self.assertIsNone(result)
                            return
                        if deck==4 and outcome in ('pending-load','unsafe-pending-load'):
                            if elapsed[0]-started >= 5:
                                if outcome=='unsafe-pending-load':
                                    peer.values['deck 4 volume'] = .27
                                job.error='The muted native load did not settle.'
                                job.done=True
                            return
                        if job.loaded is None and elapsed[0]-started >= (.04 if stalled else 1.8):
                            job.loaded = identity  # Simulated exact post-Load native reply.
                        if carry and deck==4 and job.verified_opening_decode is None and elapsed[0]>=12.92:
                            job.verified_opening_decode = VerifiedOpeningDecode(identity,'4'*64,238,240,local_clock.time(),2)
                        if carry and deck==4 and elapsed[0]>=22 and elapsed[0]-started < complete:
                            # A pending muted cue operation must not run before
                            # the verified opener and completed native lease.
                            self.assertEqual(session.state['startup']['status'],'ready')
                        if elapsed[0]-started < complete:
                            return
                        result = native_slice(client,runway,'send',f'deck {deck} effect_button 1 1',None)
                        self.assertIsNone(result)
                        trace.append((deck,elapsed[0],session.state['startup']['status']))
                        if deck==3:
                            job.result = [evidence[deck]]
                            job.done = True
                        else:
                            job.run()
                    job.step = service
                    return job

                def decoded(_client, track, sound_end, *, deck, **_options):
                    self.assertEqual((deck,track['id'],sound_end),(4,next_track['id'],238))
                    return {'recordingId':track['engine']['selection_id'],'reportDigest':evidence[4]['energyMap']['reportDigest'],
                            'soundEndSeconds':sound_end,'passes':2,
                            'verifiedAt':begin-1 if outcome=='stale-receipt' else local_clock.time(),
                            'method':'two-stable-scans-and-native-sound-end'}

                def read_scan(digest):
                    for source in evidence.values():
                        if digest==source['engine']['selection_id']:
                            return {'features':features},source['energyMap']['reportDigest']

                observe()
                fit = (Mock(return_value=False) if outcome=='fit-rejected' else session.fit_prepared_prefix)
                cue_measurement = {'return_value':evidence[4]['cueCandidates']}
                if outcome=='decode-only':
                    cue_measurement = {'side_effect':BridgeError(
                        f'No usable measured excerpt was found for {next_track["title"]}. Try another recording.')}
                read_folder = {'id':locator_digest('beatport:') if outcome in ('native-root','carry-native-root') else folder}
                with (patch('hyphy_engine.opening_successor.time',local_clock),
                      patch('hyphy_engine.opening_playback.time',local_clock),
                      patch('hyphy_engine.preparation_pool.BackgroundAnalysis',side_effect=child),
                      patch('hyphy_engine.cue_planner.read_scan',side_effect=read_scan),
                      patch('hyphy_engine.background_analysis.dispatch_empty_spare',side_effect=claim),
                      patch('hyphy_engine.background_analysis.track_analysis',return_value={'tracks':[evidence[4]]}),
                      patch('hyphy_engine.background_analysis.scan_track',side_effect=decoded) as scan,
                      patch.object(DJSession,'analyze_deck',return_value=next_track),
                      patch.object(DJSession,'measure_cues',**cue_measurement) as cues,
                      patch.object(session.loader,'dispatch_restored',side_effect=load),
                      patch.object(session.catalog,'folder',return_value=read_folder),
                      patch.object(session,'fit_prepared_prefix',side_effect=fit),
                      patch.object(roller,'prefetch_opening_hints',side_effect=ready_lookup),
                      patch.object(session,'sleep',side_effect=lambda seconds:elapsed.__setitem__(0,elapsed[0]+seconds))):
                    args = session,peer,session.snapshot(),startup,[first],observe,roller
                    if outcome in ('stop','carry-stop'):
                        with self.assertRaises(Cancelled):
                            prepare_rolling_opener(*args)
                    elif outcome=='unsafe-pending-load':
                        with self.assertRaises(OpeningHandoffHeld):
                            prepare_rolling_opener(*args)
                    else:
                        _, _, _, window = prepare_rolling_opener(*args)
                        self.assertEqual(session.state['startup']['status'],'ready')
                self.assertTrue(session.state['telemetry']['decks'][opening_deck-1]['playing'])
                self.assertTrue(all(command.startswith(('deck 3 ','deck 4 ')) for command in peer.commands))
                self.assertFalse(any(command.endswith(' play') for command in peer.commands))
                self.assertEqual([row['id'] for row in session.state['order']],[first['id']])
                pending = session.state['queuedUpdate']
                if outcome in ('verified','cleanup-window','working-catalog','working-synced','initially-frozen',
                               'inverse-cadence','carry-cues'):
                    self.assertEqual([deck for deck,_ in loads],[3,4])
                    self.assertLess(loads[1][1],trace[0][1])
                    self.assertEqual([sample[2] for sample in trace],['analyzing','ready'])
                    if carry:
                        self.assertGreater(trace[1][1],22)
                        self.assertLess(trace[1][1],28)
                    else:
                        self.assertLess(trace[1][1],22)
                    self.assertGreater(trace[0][1]+19.4,30)
                    self.assertEqual(pending['status'],'ready')
                    self.assertEqual(pending['rollingTrackId'],next_track['id'])
                    self.assertEqual(pending['protectedIds'],[first['id']])
                    self.assertEqual(pending['timedReserveScope']['openingPair'],
                                     [opening_deck,3-opening_deck,prior['id'],True])
                    self.assertTrue(session.queue_revision_authorized(pending))
                    compiled = pending['prepared']['executionPlan']
                    proposed = {**session.snapshot(),**pending['prepared'],
                                'executionPlan':{**compiled,'applied':True}}
                    current = session.state['telemetry']['decks'][opening_deck-1]
                    scheduled = copilot_commands.retime(proposed,current,compiled['transitions'][0]['fadeBeats'],
                                    entry_interval=first_interval,actual_entry=window,continuation=True)
                    if carry:
                        self.assertGreaterEqual(scheduled['plannedEntryInterval'],first_interval)
                    else:
                        self.assertEqual(scheduled['plannedEntryInterval'],first_interval)
                    incoming = compiled['selections'][1]
                    next_window = copilot_commands.retime({**proposed,'index':1},
                        {'id':next_track['id'],'bpm':compiled['tempoSchedule'][1]['toBpm'],
                         'beatPosition':incoming['entryBeat']+12},16,entry_interval=following_interval,continuation=True)
                    if inverse:
                        self.assertLessEqual(abs(next_window['plannedEntryInterval']-following_interval),
                                             cue_planner.TIMED_CUE_FIT_SECONDS)
                    else:
                        self.assertEqual(next_window['plannedEntryInterval'],following_interval)
                    scoped = pending['prepared']['analysis']['tracks'][1]
                    self.assertEqual(scoped['cuePreparationScope'],cue_planner.FIRST_SUCCESSOR_CUE_SCOPE)
                    self.assertFalse(cue_planner.cached_cue_preparation(scoped,first_interval,True))
                    self.assertNotIn(next_track['id'],session.analysis_cache)
                    self.assertTrue(copilot_commands.continuation_runway(
                        pending['prepared']['analysis'],session.state['telemetry']['decks'][opening_deck-1]))
                    scan.assert_called_once()
                    self.assertEqual(release_timeout_charged,outcome=='cleanup-window')
                    if release_timeout_charged:
                        self.assertGreater(elapsed[0],22)
                else:
                    self.assertIsNone(pending)
                    if outcome in ('occupied','wrong-provider','four-deck-rotation',
                                   'frozen-program','frozen-position','frozen-beat','early-native-loop'):
                        self.assertEqual([deck for deck,_ in loads],[3])
                    else:
                        self.assertEqual([deck for deck,_ in loads],[3,4])
                    if outcome not in ('stale-receipt','fit-rejected','native-root',
                                       'working-changed-at-release','after-measurement-jump','release-clock-jump',
                                       'native-loop-at-release','unknown-loop-at-release',
                                       'next-cadence-unproven','no-following-reserve','inverse-cadence-revoked','decode-only',
                                       'carry-peer-during-release','carry-peer-at-loop-read'):
                        scan.assert_not_called()
                    if outcome in ('after-measurement-jump','release-clock-jump'):
                        scan.assert_called_once()
                    self.assertFalse(any('Upcoming tracks queued' in event['text']
                                         for event in session.state['events']))
                if outcome in ('pending-load','unsafe-pending-load'):
                    self.assertTrue(session.state['resumeBlocked'])
                    retained, = session.state['cleanupPending']['analysis']
                    self.assertEqual((retained['deck'],retained['selectionId']),(4,next_track['engine']['selection_id']))
                    self.assertTrue(retained['loadPending'])
                    self.assertFalse(retained['restoreRequested'])
                    self.assertFalse(any('unload' in script for script in peer.commands if script.startswith('deck 4 ')))
                    if outcome=='pending-load':
                        self.assertTrue(retained['isolatedPendingLoad'])
                        self.assertEqual(session.quarantined_preparation_decks(),(4,))
                        self.assertEqual(session.state['startup']['status'],'ready')
                        self.assertIn('isolated spare needs inspection',session.state['backgroundAnalysis']['message'])
                    else:
                        self.assertNotIn('isolatedPendingLoad',retained)
                        self.assertEqual(session.quarantined_preparation_decks(),())
                        self.assertEqual(session.state['startup']['status'],'handoff-held')
                        self.assertEqual(peer.values['deck 4 volume'],.27)
                else:
                    self.assertFalse(any(job.owned for job in children if job.deck==4))
                reuse = session._first_successor_decode
                if outcome=='decode-only':
                    self.assertEqual((reuse.track_id,reuse.deck,reuse.proof.digest),(next_track['id'],4,'4'*64))
                    self.assertEqual(reuse.proof.sound_end,238)
                    self.assertIsNone(pending)
                    self.assertNotIn(next_track['id'],session.analysis_cache)
                    scan.assert_called_once()
                    cues.assert_called_once()
                    [decode] = [event for event in session.state['events']
                                if event.get('stage')=='first-successor-decode-verified']
                    self.assertEqual((decode['trackId'],decode['deck'],decode['decodePasses']),(next_track['id'],4,2))
                elif outcome in ('carry-no-exit','carry-expired'):
                    self.assertEqual((reuse.track_id,reuse.deck),(next_track['id'],4))
                else:
                    self.assertIsNone(reuse)
                if carry:
                    continuation = [event for event in session.state['events']
                                    if event.get('stage')=='first-successor-cues-continued']
                    resumed = ('carry-cues','carry-expired','carry-peer-during-release',
                               'carry-peer-at-loop-read','carry-peer-between-slices')
                    self.assertEqual(len(continuation),int(outcome in resumed))
                    self.assertEqual(len([deck for deck,_ in loads if deck==4]),1)
                    self.assertEqual(cues.call_count,int(outcome in ('carry-cues','carry-peer-during-release',
                                                                   'carry-peer-at-loop-read')))
                if outcome=='fast-opener':
                    self.assertLess(elapsed[0],9)
                if four_decks:
                    roller.hyphy_curator.ready_archive_native_hints.assert_called_once()
                    roller.hyphy_curator.completed_archive_native_hints.assert_not_called()
                    self.assertFalse(any(script.startswith('deck 4 ') for script in peer.commands))
                    self.assertLess(elapsed[0],19.6)
                if working:
                    roller.hyphy_curator.lookup.assert_not_called()
                    progress = [event for event in session.state['events']
                                if event.get('stage') in ('first-successor-decode-started','first-successor-prepared')]
                    self.assertEqual(len(progress),2 if outcome in ('working-catalog','working-synced') else 1)
                    self.assertEqual({event['source'] for event in progress},{'working-catalog'})
                    self.assertFalse(any(successor_url in str(event) for event in progress))
                    known = next(row for row in session.state['candidates'] if row['id']==next_track['id'])
                    if outcome=='working-changed-at-release':
                        self.assertEqual(known['remix'],'Replaced working edition')
                    else:
                        self.assertIs(known,next_track)
                if outcome=='occupied':
                    self.assertEqual(peer.values['deck 4 get_filepath'],'/Fixture/Operator.flac')
                if inverse:
                    self.assertEqual(cues.call_args.args[4],60)
                    self.assertEqual(cues.call_args.kwargs['first_successor_cadence'],(30,120))
                    scan.assert_called_once()
                    self.assertEqual(cadence_changed,outcome=='inverse-cadence-revoked')
                if outcome in ('early-native-loop','native-loop-at-release','unknown-loop-at-release'):
                    self.assertEqual(len(native_loop_reads),1 if outcome=='early-native-loop' else 2)
                    self.assertTrue(all(deadline is not None for deadline in native_loop_reads))
                    self.assertIs(session.state['telemetry']['decks'][opening_deck-1]['controls']['loop'],False)

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_archive_preflight_frozen_route_rejects_batch_and_reads_next_ranked_lead(self):
        from hyphy_engine.hyphy_curator_refill import propose_native_genre
        from hyphy_engine.record_crate import RecordCrate

        session, native, ids, _, roller = self.generic_timed_reserve(explicit=True,genre='Funky House')
        session.crate.close()
        session.crate = RecordCrate()
        session.crate.availability = session.availability
        self.addCleanup(session.crate.close)
        rejected = [self.archive_fixture_record(native['d'],i,bpm) for i,bpm in enumerate((145,147,148),7)]
        valid = self.archive_fixture_record(native['d'],10,167)
        for row in (*rejected,valid):
            session.crate.upsert(row)
        plan = session.state['executionPlan']
        frozen = [{**row,'fromBpm':165,'toBpm':165,'durationBeats':0} for row in plan['tempoSchedule']]
        session.update(index=1,candidates=[native['a'],native['b']],executionPlan={
            **plan,'targetBpm':165,'tempoSchedule':frozen},telemetry={
                'sampledAt':time.time(),'crossfader':0,'decks':[
                    {'deck':1,'id':ids[1],'playing':True,'loaded':True},
                    {'deck':2,'id':ids[0],'playing':False,'loaded':True}]})
        curator = HyphyCuratorRefill(enabled=True,clock=lambda:10,artist_relations=Mock())
        roller.hyphy_curator = curator

        def stale_rank(*args, **options):
            return propose_native_genre(*args,**{**options,'tempo':145})

        with (patch.object(session,'discover_more',side_effect=BridgeError('Fixture browser closed')),
              patch.object(session,'revise_queue',wraps=session.revise_queue) as revise):
            # Feed a stale rank to exercise the final route validation even
            # though normal archive discovery now rejects these BPMs earlier.
            with patch('hyphy_engine.hyphy_curator_refill.propose_native_genre',side_effect=stale_rank):
                roller.tick(session,60,tail_runway=60)
                first = curator.archive_native_lookup
                rejected_ids = {row['id'] for row in rejected}
                self.assertEqual({row['id'] for _,row in first.future.result(timeout=2)},rejected_ids)
            roller.tick(session,60,tail_runway=60)
            self.assertIsNone(session.state['queuedUpdate'])
            self.assertEqual({call.args[0][-1] for call in revise.call_args_list},rejected_ids)
            self.assertEqual(set(roller.archive_preflight_misses),rejected_ids)

            roller.tick(session,60,tail_runway=60)
            second = curator.archive_native_lookup
            self.assertIsNot(second,first)
            self.assertEqual([row['id'] for _,row in second.future.result(timeout=2)],[valid['id']])
            roller.tick(session,60,tail_runway=60)
        draft = session.state['queuedUpdate']
        self.assertEqual(draft['rollingTrackId'],valid['id'])
        self.assertEqual(draft['timedReserveScope']['source'],'curator-reference')
        self.assertEqual([row['id'] for row in session.state['order']],ids[:2])
        self.assertFalse(roller.missed & rejected_ids)

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_historical_browser_match_cannot_mask_a_viable_archive_refill(self):
        for case in ('co-credit','frozen pitch','live alternate','new route','explicit artist','operator pick'):
            with self.subTest(case=case):
                self.session.crate.close()
                self.setUp()
                session, native, ids, _, roller = self.generic_timed_reserve(explicit=True,genre='Funky House')
                first, tail, historical = native['a'],native['b'],dict(native['d'])
                archive = native['e']
                repeated_artist = case in ('co-credit','explicit artist','operator pick')
                if repeated_artist:
                    historical['artist'] = tail['artist'] if case=='explicit artist' else tail['artist']+', Collaborator'
                else:
                    historical['bpm'] = 148
                session.crate.upsert(archive)
                working = [first,tail,historical]
                native_seen = {historical['id']}
                if case=='live alternate':
                    working.append(archive)
                    native_seen.add(archive['id'])
                plan = session.state['executionPlan']
                frozen = [{**row,'fromBpm':165,'toBpm':165,'durationBeats':0} for row in plan['tempoSchedule']]
                route = plan if repeated_artist else {**plan,'targetBpm':165,'tempoSchedule':frozen}
                telemetry = {'sampledAt':time.time(),'crossfader':0,'decks':[
                    {'deck':1,'id':tail['id'],'playing':True,'loaded':True},
                    {'deck':2,'id':first['id'],'playing':False,'loaded':True}]}
                session.update(index=1,candidates=working,executionPlan=route,telemetry=telemetry,
                               startup={'requestedIds':[first['id']],'playingAt':session.state['startedAt']})
                if case=='explicit artist':
                    session.update(agentDirection=f"Play only {tail['artist']}")
                if case=='operator pick':
                    session.update(timedContinuation=[{**historical,'queueSource':'operator'}])
                session.catalog_job.seen = native_seen
                if case=='explicit artist':
                    session.catalog_job.timed_scope = timed_catalog_scope(session.state,session.folder)
                curator = HyphyCuratorRefill(lookup=Mock(return_value=()),enabled=True,artist_relations=Mock())
                roller.hyphy_curator = curator

                with (patch.object(session,'discover_more',side_effect=BridgeError('Fixture browser exhausted')),
                      patch.object(session,'revise_queue',wraps=session.revise_queue) as revise,
                      patch.object(session,'send') as send):
                    roller.tick(session,60,tail_runway=60)
                    if case in ('frozen pitch','new route'):
                        revise.assert_called_once()
                        self.assertEqual(set(roller.archive_preflight_misses),{historical['id']})
                        self.assertIsNone(curator.archive_native_lookup)
                        self.assertIsNone(session.state['queuedUpdate'])
                    if case=='new route':
                        session.update(executionPlan={**plan,'id':'new measured route'})
                        roller.tick(session,60,tail_runway=60)
                        self.assertFalse(roller.archive_preflight_misses)
                    if case in ('co-credit','frozen pitch'):
                        if case=='co-credit':
                            revise.assert_not_called()
                        else:
                            roller.tick(session,60,tail_runway=60)
                        recalled = curator.archive_native_lookup.future.result(timeout=2)
                        self.assertEqual([row['id'] for _,row in recalled],[archive['id']])
                        roller.tick(session,60,tail_runway=60)
                    else:
                        self.assertIsNone(curator.archive_native_lookup)
                    if case=='live alternate':
                        staged = session.state['queuedUpdate']
                        roller.tick(session,60,tail_runway=60)
                        self.assertIs(session.state['queuedUpdate'],staged)
                        self.assertIsNone(curator.archive_native_lookup)
                    send.assert_not_called()

                draft = session.state['queuedUpdate']
                wanted = archive if case in ('co-credit','frozen pitch','live alternate') else historical
                self.assertEqual(draft['tracks'][-1]['id'],wanted['id'])
                self.assertEqual(draft['protectedIds'],ids[:2])
                self.assertEqual([row['id'] for row in session.state['order']],ids[:2])
                self.assertIs(session.state['telemetry'],telemetry)
                if case in ('co-credit','frozen pitch'):
                    self.assertEqual(draft['timedReserveScope']['source'],'curator-reference')
                    self.assertEqual(draft['status'],'needs-analysis')
                if case=='operator pick':
                    self.assertEqual(draft['source'],'operator')


    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_timed_tail_renews_expired_curator_result_without_retrying_browser_queries(self):
        from concurrent.futures import Future

        from hyphy_engine.hyphy_curator_refill import SearchMemory, hint_key, propose_native_genre

        session, native, ids, _, roller = self.generic_timed_reserve(committed_count=11,explicit=True,genre='Funky House')
        session.update(index=10,telemetry={'sampledAt':time.time(),'crossfader':0,'decks':[
            {'deck':1,'id':ids[10],'playing':True,'loaded':True},
            {'deck':2,'id':ids[9],'playing':False,'loaded':True}]})
        state = session.rolling_queue_snapshot()
        order = state['order']
        style = 'funky house'
        clock = [29.9]
        lookup = Mock(side_effect=AssertionError('No external catalog lookup'))
        curator = HyphyCuratorRefill(lookup=lookup,enabled=True,clock=lambda:clock[0],artist_relations=Mock())
        key = hint_key(state,order,style)
        curator.key = (key,())
        curator.scope = key[0]
        curator.memory = SearchMemory()
        curator.search_position = curator.memory.position()
        curator.pending_key = key
        curator.requested_at = 0
        curator.future = old_result = Future()
        public_lead = {'artist':'Public Lead','title':'Unresolved Title','genres':(style,)}
        old_result.set_result((public_lead,))
        self.assertEqual(curator.hints(state,order,style,()),(public_lead,))
        roller.hyphy_curator = curator
        roller.timed_scope = timed_catalog_scope(state,session.folder)
        excluded = dj_discovery.normalized(f"{native['d']['artist']} {native['d']['title']}")
        roller.searched.add(excluded)
        roller.missed.add(native['e']['id'])
        native_ranking_started, finish_ranking = threading.Event(), threading.Event()

        def rank_once(*args,**options):
            native_ranking_started.set()
            if not finish_ranking.wait(2):
                raise AssertionError('Fixture did not release the ranker')
            return propose_native_genre(*args,**options)

        playing, plan = session.state['telemetry'], session.state['executionPlan']
        with (patch('hyphy_engine.hyphy_curator_refill.propose_native_genre',side_effect=rank_once) as ranker,
              patch.object(session,'discover_more',side_effect=BridgeError('Fixture browser closed')) as browse,
              patch.object(session,'send') as send):
            try:
                roller.tick(session,60)
                self.assertIs(curator.future,old_result)
                self.assertIsNone(session.state['queuedUpdate'])
                clock[0] = PENDING_LOOKUP_SECONDS
                self.assertEqual(curator.hints(state,order,style,()),(public_lead,))
                self.assertIs(curator.future,old_result)
                roller.tick(session,60)
                self.assertTrue(native_ranking_started.wait(1))
                refresh = curator.future
                self.assertIsNot(refresh,old_result)
                roller.tick(session,60)
                self.assertIs(curator.future,refresh)
                self.assertIsNone(session.state['queuedUpdate'])
            finally:
                finish_ranking.set()
            self.assertEqual(len(refresh.result(timeout=2)),1)
            self.assertEqual(curator.hints(state,order,style,(),searched=roller.searched),())
            browse.reset_mock()
            roller.tick(session,60)
            browse.assert_not_called()
            send.assert_not_called()
        lookup.assert_not_called()
        ranker.assert_called_once()
        self.assertIn(excluded,roller.searched)
        draft = session.state['queuedUpdate']
        self.assertIs(session.state['telemetry'],playing)
        self.assertIs(session.state['executionPlan'],plan)
        self.assertEqual(draft['protectedIds'],ids[:11])
        self.assertEqual(draft['timedReserveScope']['source'],'curator-reference')
        self.assertEqual(draft['rollingTrackId'],native['d']['id'])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_timed_exact_curator_preserves_handback_and_work_exclusions(self):
        for case in ('co-credit','manual repeat','missing handle','public reference','genre changed','quick draft',
                     'cue moved','catalog title changed'):
            with self.subTest(case=case):
                self.session.crate.close()
                self.setUp()
                session, native, ids, _, roller = self.generic_timed_reserve(explicit=True,genre='Funky House')
                selected = native['d']
                if case=='co-credit':
                    selected['artist'] += f", {native['b']['artist']}"
                    session.update(candidates=[row if row['id']!=selected['id'] else selected
                                               for row in session.state['candidates']])
                elif case=='manual repeat':
                    roller.remember_manual_program(selected)
                elif case=='genre changed':
                    session.update(curatorOpeningGenres=['tech house'])
                elif case=='cue moved':
                    session.state['telemetry']['decks'][1]['id']=native['e']['id']
                elif case=='quick draft':
                    session.update(mixStyle='quick')
                reference = ('beatport',selected['catalog']['track_id'])
                lead = {'public_reference' if case=='public reference' else 'native_reference':reference,
                        'artist':selected['artist'],
                        'title':'Former title' if case=='catalog title changed' else selected['title']}
                roller.hyphy_curator.ready_native_hints.return_value = (lead,)
                protect = (patch.object(session.loader,'automatic_preparation_handle',return_value=None)
                           if case=='missing handle' else nullcontext())
                with (protect, patch.object(session,'discover_more', side_effect=BridgeError('Fixture only')),
                      patch.object(session,'send') as send):
                    roller.tick(session,30)
                    send.assert_not_called()
                self.assertIsNone(session.state['queuedUpdate'])
                self.assertEqual([row['id'] for row in session.state['order']],ids[:2])

    def test_fixed_timed_reserve_uses_one_page_before_exact_leads_and_prepares_two_candidates(self):
        session, native, ids, full, roller = self.generic_timed_reserve()
        roller.tick(session,23,lookahead_seconds=23)
        job = session.catalog_job
        self.assertEqual((job.terms,job.target,job.max_rows),(['tech house'],2,8))
        self.assertIsNotNone(job.early_native_authority)
        roller.hyphy_curator.hints.assert_not_called()
        self.assertIsNone(session.state['queuedUpdate'])

        self.read_reserve_page(session,[native['c'],native['d'],native['e']])
        self.assertEqual(job.seen,set(ids[3:]))
        self.assertTrue(job.done)

        roller.tick(session,22,lookahead_seconds=22)
        pending = session.state['queuedUpdate']
        self.assertCountEqual(pending['rollingTrackIds'],ids[3:])
        self.assertEqual(pending['protectedIds'],ids[:2])
        self.assertEqual(pending['status'],'needs-analysis')

        complete = Mock(done=True,error=None,revision=pending['id'],cache={},result=full['tracks'][3:])
        complete.snapshot.return_value = {'message':'Replay-verified fixture'}
        with (patch('hyphy_engine.vdj_session.BackgroundAnalysis',return_value=complete),
              patch.object(session,'verify_preparation_quarantine'),
              patch.object(session,'verify_analysis_receipts')):
            session.service_background(Mock(),22)
        pending = session.state['queuedUpdate']
        self.assertEqual(pending['status'],'ready')
        self.assertEqual(pending['prepared']['executionPlan']['orderIds'][:2],ids[:2])
        self.assertCountEqual(pending['prepared']['executionPlan']['orderIds'][2:],ids[3:])
        self.assertEqual([row['id'] for row in session.state['order']],ids[:2])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_explicit_funky_house_reserve_prepares_only_matching_native_recordings(self):
        session, native, ids, full, roller = self.generic_timed_reserve(
            committed_count=3,explicit=True,genre='Funky House')
        roller.tick(session,23,lookahead_seconds=23)
        first = session.catalog_job
        self.assertEqual(first.terms,['funky house'])
        self.assertEqual((first.target,first.max_rows),(2,8))
        self.assertIsNotNone(first.timed_reserve_scope)
        self.assertEqual(first.required_folder,session.folder['id'])
        self.assertIsNone(session.state['queuedUpdate'])
        roller.hyphy_curator.hints.assert_not_called()
        wrong_source_id = locator_digest('netsearch://ap4001')
        wrong_source = {**native['d'],'id':'virtualdj:'+wrong_source_id,
                        'catalog':{'provider':'apple-music','track_id':'4001'},
                        'engine':{**native['d']['engine'],'selection_id':wrong_source_id}}
        wrong_folder_id = locator_digest('netsearch://bp9001')
        wrong_folder = {**native['d'],'id':'virtualdj:'+wrong_folder_id,
                        'catalog':{'provider':'beatport','track_id':'9001'},
                        'engine':{'selection_id':wrong_folder_id,'folder_id':locator_digest('Other folder')}}
        wrong_tag_id = locator_digest('netsearch://bp9002')
        wrong_tag = {**native['d'],'id':'virtualdj:'+wrong_tag_id,'genre':'House',
                     'catalog':{'provider':'beatport','track_id':'9002'},
                     'engine':{**native['d']['engine'],'selection_id':wrong_tag_id}}
        self.read_reserve_page(session,[native['c'],wrong_source,wrong_folder,wrong_tag,native['d'],native['e']])
        self.assertEqual(first.seen,set(ids[-2:]))
        roller.tick(session,22,lookahead_seconds=22)
        pending = session.state['queuedUpdate']
        self.assertCountEqual(pending['timedReserveScope']['trackIds'],ids[-2:])
        self.assertEqual(pending['protectedIds'],ids[:2])
        self.assertEqual([row['id'] for row in session.state['order']],ids[:3])

        completed = Mock(done=True,error=None,revision=pending['id'],cache={},result=full['tracks'][-2:])
        completed.snapshot.return_value = {'message':'Ready measured cues'}
        with (patch('hyphy_engine.vdj_session.BackgroundAnalysis',return_value=completed),
              patch.object(session,'verify_preparation_quarantine'),
              patch.object(session,'verify_analysis_receipts')):
            session.service_background(Mock(),22)
        self.assertEqual(session.state['queuedUpdate']['status'],'ready')
        self.assertCountEqual(session.state['queuedUpdate']['prepared']['executionPlan']['orderIds'][-2:],ids[-2:])
        session.update(curatorOpeningGenres=['house'])
        self.assertFalse(session.queue_revision_authorized(session.state['queuedUpdate']))
        session.retire_stale_queue_revision()
        self.assertIsNone(session.state['queuedUpdate'])
        self.assertEqual([row['id'] for row in session.state['order']],ids[:3])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_explicit_reserve_requires_enough_verified_runway_for_the_remaining_queue(self):
        for committed, runway in ((2,27.99),(3,20)):
            with self.subTest(committed=committed,runway=runway):
                self.session.crate.close()
                self.setUp()
                session, _, _, _, roller = self.generic_timed_reserve(committed_count=committed,explicit=True)
                roller.tick(session,35,lookahead_seconds=runway)
                self.assertIsNone(session.catalog_job.timed_reserve_scope)

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_explicit_one_successor_bootstrap_yields_without_delaying_picks_or_handoffs(self):
        for scenario in ('available candidate','find candidate','timing cutoff'):
            with self.subTest(scenario=scenario):
                self.session.crate.close()
                self.setUp()
                session, native, ids, _, roller = self.generic_timed_reserve(committed_count=2,explicit=True)
                old_catalog = session.catalog_job
                if scenario=='available candidate':
                    old_catalog.seen.add(native['d']['id'])
                roller.tick(session,35,lookahead_seconds=28)
                if scenario=='available candidate':
                    self.assertIs(session.catalog_job,old_catalog)
                else:
                    bootstrap = session.catalog_job
                    self.assertIsNotNone(bootstrap.timed_reserve_scope)
                    self.assertEqual((bootstrap.seconds,bootstrap.target),(8,2))
                    self.assertIsNone(session.state['queuedUpdate'])
                    if scenario=='timing cutoff':
                        with patch.object(bootstrap,'step') as step:
                            client = Mock(catalog_step_budget=lambda _:nullcontext())
                            session.service_catalog(client,28,lookahead_seconds=20)
                        step.assert_not_called()
                        self.assertTrue(bootstrap.done)
                        self.assertIsNone(session.state['queuedUpdate'])
                        continue
                    self.read_reserve_page(session,[native['d']])
                    self.assertFalse(bootstrap.done)
                    roller.tick(session,28,lookahead_seconds=27)
                pending = session.state['queuedUpdate']
                self.assertEqual(pending['rollingTrackId'],native['d']['id'])
                self.assertEqual(pending['protectedIds'],ids[:2])
                self.assertEqual(pending['status'],'needs-analysis')

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_explicit_reserve_yields_to_changed_pair_and_revokes_stale_evidence(self):
        for change in ('outgoing','incoming','folder','genre','metadata','expiry','cadence'):
            with self.subTest(change=change):
                self.session.crate.close()
                self.setUp()
                session, native, ids, _, roller = self.generic_timed_reserve(committed_count=3,explicit=True)
                roller.tick(session,23,lookahead_seconds=23)
                page = session.catalog_job
                if change in ('outgoing','incoming','folder'):
                    if change=='folder':
                        session.folder={'id':locator_digest('Other root')}
                    else:
                        deck = 0 if change=='outgoing' else 1
                        session.state['telemetry']['decks'][deck]['id']='foreign-recording'
                    with patch.object(page,'step') as step:
                        session.service_catalog(Mock(catalog_step_budget=lambda _:nullcontext()),23,lookahead_seconds=23)
                    step.assert_not_called()
                    self.assertTrue(page.done)
                    continue
                self.read_reserve_page(session,[native['d'],native['e']])
                if change=='genre':
                    session.update(curatorOpeningGenres=['house'])
                elif change=='cadence':
                    session.update(entryCadenceRevision='new cadence')
                elif change=='metadata':
                    for row in session.state['candidates']:
                        if row['id'] in ids[-2:]:
                            row['bpm']-=1
                now = page.timed_reserve_expires + 1 if change=='expiry' else page.clock()
                with patch('hyphy_engine.rolling_queue.monotonic',return_value=now):
                    roller.tick(session,30,lookahead_seconds=0)
                self.assertIsNone(session.state['queuedUpdate'])
                self.assertEqual([row['id'] for row in session.state['order']],ids[:3])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_explicit_reserve_and_regular_page_share_pagination(self):
        session, native, _, _, roller = self.generic_timed_reserve(committed_count=3,explicit=True)
        roller.tick(session,23,lookahead_seconds=23)
        page = self.read_reserve_page(session,[native['d']])
        self.assertEqual(page.genre_page_next,1)
        page.finish()
        state = session.rolling_queue_snapshot()
        self.assertTrue(roller.search(session,state,state['order'],'tech house',True))
        self.assertEqual(session.catalog_job.terms,page.terms)
        self.assertEqual(session.catalog_job.genre_page,page.genre_page)
        self.assertEqual(session.catalog_job.genre_page_start,1)
        self.assertIsNone(session.catalog_job.timed_reserve_scope)

    def test_fixed_timed_reserve_fills_two_slots_while_three_to_five_successors_remain(self):
        for committed_count in (4,6):
            with self.subTest(committed_count=committed_count):
                self.session.crate.close()
                self.setUp()
                session, native, ids, _, roller = self.generic_timed_reserve(committed_count=committed_count)
                session.catalog_job.seen.add(ids[-2])
                roller.tick(session,23,lookahead_seconds=23)
                job = session.catalog_job
                self.assertEqual(job.terms,['tech house'])
                self.assertIsNotNone(job.early_native_authority)
                self.assertIsNone(session.state['queuedUpdate'])
                roller.hyphy_curator.hints.assert_not_called()

                self.read_reserve_page(session,[native['d']])
                self.assertFalse(job.done)
                roller.tick(session,22,lookahead_seconds=22)
                self.assertIsNone(session.state['queuedUpdate'])
                self.read_reserve_page(session,[native['e']])
                roller.tick(session,22,lookahead_seconds=22)
                pending = session.state['queuedUpdate']
                self.assertCountEqual(pending['rollingTrackIds'],ids[-2:])
                self.assertEqual(pending['protectedIds'],ids[:2])
                self.assertIs(session.catalog_job,job)
                roller.tick(session,22,lookahead_seconds=22)
                self.assertIs(session.state['queuedUpdate'],pending)

    def test_fixed_timed_reserve_does_not_wait_for_two_when_next_track_is_needed(self):
        for committed_count in (2,3,6):
            with self.subTest(committed_count=committed_count):
                self.session.crate.close()
                self.setUp()
                session, native, ids, _, roller = self.generic_timed_reserve(committed_count=committed_count)
                roller.tick(session,23,lookahead_seconds=23)
                job = self.read_reserve_page(session,[native['d']])
                self.assertFalse(job.done)
                cutoff = 19.9 if committed_count==6 else 22
                roller.tick(session,22,lookahead_seconds=cutoff)
                pending = session.state['queuedUpdate']
                self.assertEqual(pending['rollingTrackId'],ids[-2])
                self.assertNotIn('rollingTrackIds',pending)
                self.assertEqual(pending['status'],'needs-analysis')

    def test_fixed_timed_reserve_does_not_reuse_a_stale_fingerprint_or_scope(self):
        for change in ('bpm','cadence'):
            with self.subTest(change=change):
                self.session.crate.close()
                self.setUp()
                session, native, ids, _, roller = self.generic_timed_reserve()
                roller.tick(session,23,lookahead_seconds=23)
                job = self.read_reserve_page(session,[native['d'],native['e']])
                self.assertTrue(job.done)
                if change == 'bpm':
                    for row in session.state['candidates']:
                        if row['id']==ids[3]:
                            row['bpm'] = 152
                else:
                    session.update(entryCadenceRevision='different-cadence')
                roller.tick(session,22,lookahead_seconds=22)
                if change=='bpm':
                    self.assertEqual(session.state['queuedUpdate']['rollingTrackId'],ids[4])
                else:
                    self.assertIsNone(session.state['queuedUpdate'])

    def stage_generic_timed_reserve(self):
        session, native, ids, full, roller = self.generic_timed_reserve()
        roller.tick(session,23,lookahead_seconds=23)
        self.read_reserve_page(session,[native['d'],native['e']])
        roller.tick(session,22,lookahead_seconds=22)
        pending = session.state['queuedUpdate']
        self.assertCountEqual(pending['timedReserveScope']['trackIds'],ids[3:])
        return session, ids, full, pending

    def test_fixed_timed_reserve_retires_before_starting_spare_preparation_on_new_cadence(self):
        session, ids, _, pending = self.stage_generic_timed_reserve()
        self.assertTrue(session.queue_revision_authorized(pending))
        session.update(entryCadenceRevision='new-cadence')
        self.assertFalse(session.queue_revision_authorized(pending))
        with patch('hyphy_engine.vdj_session.BackgroundAnalysis') as spare:
            session.service_background(Mock(),22)
        spare.assert_not_called()
        self.assertIsNone(session.state['queuedUpdate'])
        self.assertEqual([row['id'] for row in session.state['order']],ids[:2])
        self.assertEqual(session.state['backgroundAnalysis']['status'],'cancelled')

    def test_fixed_timed_reserve_cadence_change_blocks_ready_adoption(self):
        session, ids, full, pending = self.stage_generic_timed_reserve()
        complete = Mock(done=True,error=None,revision=pending['id'],cache={},result=full['tracks'][3:])
        complete.snapshot.return_value = {'message':'Replay-verified fixture'}
        with (patch('hyphy_engine.vdj_session.BackgroundAnalysis',return_value=complete),
              patch.object(session,'verify_preparation_quarantine'),
              patch.object(session,'verify_analysis_receipts')):
            session.service_background(Mock(),22)
        pending = session.state['queuedUpdate']
        self.assertEqual(pending['status'],'ready')
        session.update(entryCadence=[60],entryCadenceRevision='slow-cadence')
        with patch.object(session,'verify_analysis_receipts') as check:
            self.assertIsNone(session.adopt_queue(0))
        check.assert_not_called()
        session.retire_stale_queue_revision()
        self.assertIsNone(session.state['queuedUpdate'])
        self.assertEqual([row['id'] for row in session.state['order']],ids[:2])

    def test_ready_timed_reserve_cannot_commit_when_stop_is_pending(self):
        for during_receipt in (False,True):
            with self.subTest(during_receipt=during_receipt):
                self.session.crate.close()
                self.setUp()
                session, ids, full, pending = self.stage_generic_timed_reserve()
                pending['timedReserveScope']['source'] = 'curator-reference'
                complete = Mock(done=True,error=None,revision=pending['id'],cache={},result=full['tracks'][3:])
                complete.snapshot.return_value = {'message':'Replay-verified fixture'}
                with (patch('hyphy_engine.vdj_session.BackgroundAnalysis',return_value=complete),
                      patch.object(session,'verify_preparation_quarantine'),
                      patch.object(session,'verify_analysis_receipts')):
                    session.service_background(Mock(),22)
                ready = session.state['queuedUpdate']
                plan = session.state['executionPlan']
                self.assertEqual(ready['status'],'ready')
                if not during_receipt:
                    session.cancel.set()
                with patch.object(session,'verify_analysis_receipts',side_effect=lambda _:session.cancel.set()) as check:
                    self.assertIsNone(session.adopt_queue(0))
                    self.assertEqual(check.call_count,int(during_receipt))
                self.assertEqual(session.state['phase'],'playing')
                self.assertIs(session.state['queuedUpdate'],ready)
                self.assertIs(session.state['executionPlan'],plan)
                self.assertEqual([row['id'] for row in session.state['order']],ids[:2])
                self.assertIsNone(session.state.get('lastQueueApplication'))

    def test_fixed_timed_reserve_keeps_an_adopted_prefix_when_its_tail_loses_authority(self):
        session, ids, full, pending = self.stage_generic_timed_reserve()
        first, second = pending['rollingTrackIds']
        measured = next(row for row in full['tracks'] if row['id']==first)
        pending['status'] = 'analyzing'
        job = Mock(revision=pending['id'],result=[measured],cache={})
        session.background_job = job
        with patch.object(session,'verify_analysis_receipts'):
            session.publish_prepared_prefix(job)
            committed = session.adopt_queue(0)
        self.assertIsNotNone(committed)
        self.assertEqual(session.state['queuedUpdate']['timedReserveScope']['trackIds'],[second])
        session.update(entryCadenceRevision='new-cadence')
        session.service_background(Mock(),22)
        job.step.assert_not_called()
        job.close.assert_called_once()
        self.assertIsNone(session.state['queuedUpdate'])
        self.assertEqual([row['id'] for row in session.state['order']],[*ids[:2],first])

    def test_fixed_timed_reserve_revocation_preserves_independent_operator_addition(self):
        session, ids, _, pending = self.stage_generic_timed_reserve()
        session.revise_queue([row['id'] for row in pending['tracks']]+[ids[2]],source='operator')
        self.assertCountEqual(session.state['queuedUpdate']['timedReserveScope']['trackIds'],ids[3:])
        session.update(entryCadenceRevision='new-cadence')
        session.retire_stale_queue_revision()
        pending = session.state['queuedUpdate']
        self.assertEqual([row['id'] for row in pending['tracks']],ids[:3])
        self.assertEqual(pending['sourceById'],{ids[2]:'operator'})
        self.assertNotIn('timedReserveScope',pending)

    def test_fixed_timed_reserve_yields_to_changed_cue_or_the_mix_cutoff(self):
        for fault in ('changed cue','cutoff'):
            with self.subTest(fault=fault):
                self.session.crate.close()
                self.setUp()
                session, _, ids, _, roller = self.generic_timed_reserve()
                roller.tick(session,23,lookahead_seconds=23)
                job = session.catalog_job
                if fault=='changed cue':
                    session.state['telemetry']['decks'][1]['id'] = ids[3]
                client = Mock(catalog_step_budget=Mock(side_effect=lambda _:nullcontext()))
                with patch.object(job,'step') as step:
                    session.service_catalog(client,23,lookahead_seconds=19.9 if fault=='cutoff' else 23)
                step.assert_not_called()
                self.assertTrue(job.done)
                self.assertEqual(job.timed_reserve_witnesses,{})
                self.assertIsNone(session.state['queuedUpdate'])

    def test_timed_tail_searches_native_performer_after_two_exact_misses_and_stages_only_exact_credit(self):
        rows = [{**track('a'),'artist':'Opening Artist'}, {**track('b'),'artist':'Tail Artist'},
                {**track('c'),'artist':'Catalog Artist Tribute'}, {**track('d'),'artist':'Catalog Artist','genre':'Gospel'},
                {**track('e'),'artist':'Catalog Artist','title':'Native Alternate'},
                {**track('f'),'artist':'Catalog Artist','title':'B'}]
        native = self.timed_set(['a','b'],rows=rows,seen=[],index=1)
        session = self.session
        curator = Mock(enabled=True)
        curator.related_artists.return_value = ()
        roller = RollingQueue(curator)
        self.exhaust_timed_exact_leads(roller, (
            {'artist':'Lead A','title':'Unavailable One'}, {'artist':'Lead B','title':'Unavailable Two'},
        ))
        fresh_leads = ({'artist':'Old & Guest','title':'Another Unavailable'}, {'artist':'Catalog Artist','title':'New Lead'})
        curator.hints.return_value = fresh_leads
        roller.tick(session, 17)
        self.assertTrue(session.catalog_job.done)
        roller.tick(session, 30)
        job = session.catalog_job
        self.assertEqual(job.terms,['Catalog Artist'])
        self.assertIsNone(job.rolling_identity)
        self.assertEqual((job.target,job.max_rows,job.seconds),(2,8,12))
        self.assertEqual(session.snapshot()['rollingQueue']['reason'],'native-lead-artist-after-exact-misses')
        job.phase = 'read'
        wrong_folder = {**native['e'],'engine':{**native['e']['engine'],'folder_id':'other folder'}}
        self.read_timed_catalog_rows([native['c'],native['d'],native['f'],wrong_folder,native['e']])
        self.assertEqual(job.seen,{native['e']['id']})
        job.finish()
        roller.tick(session,30)
        self.assertEqual(session.state['queuedUpdate']['rollingTrackId'],native['e']['id'])
        self.assertEqual([row['id'] for row in session.state['order']],[native['a']['id'],native['b']['id']])

    def test_two_committed_successors_leave_time_to_prepare_an_earlier_native_fallback(self):
        from hyphy_engine import ai_mix, cue_planner
        from test_cue_planner import fixture

        artists = ('Opening Artist','Cued Artist','Prepared Artist','Catalog Artist','Catalog Artist')
        rows = [{**track(key,'2A',155),'artist':artist,'genre':'Christian Pop'}
                for key,artist in zip('abcde',artists)]
        native = self.timed_set(['a','b','c'],rows=rows,seen=[])
        session = self.session
        order = session.state['order']
        _,full,review = fixture(count=len(rows))
        ids = [native[key]['id'] for key in 'abcde']
        for evidence,track_id in zip(full['tracks'],ids):
            evidence['id'] = track_id
        prefix = {**full,'tracks':full['tracks'][:3]}
        prefix['fingerprint'] = cue_planner.fingerprint(prefix['tracks'])
        review['selections'] = [{**selection,'trackId':track_id}
                                for selection,track_id in zip(review['selections'],ids[:3])]
        review['transitions'] = [{**transition,'fromId':first,'toId':second,'technique':'short-handoff','blendBeats':8}
                                 for transition,first,second in zip(review['transitions'],ids,ids[1:3])]
        approved = ai_mix.validate_plan(review,prefix,30)
        plan = cue_planner.compile_plan(approved,prefix,order,30)
        session.update(analysis=prefix,aiReview=approved,executionPlan={**plan,'applied':True},secondsPerTrack=30,
                       setPins=[ids[2]],
                       telemetry={'sampledAt':time.time(),'crossfader':0,'decks':[
                           {'deck':1,'id':ids[0],'playing':True}, {'deck':2,'id':ids[1],'playing':False}]})

        curator = Mock(enabled=True)
        curator.related_artists.return_value = ()
        roller = RollingQueue(curator)
        self.exhaust_timed_exact_leads(roller, (
            {'artist':'Lead A','title':'Unavailable One'}, {'artist':'Lead B','title':'Unavailable Two'},
        ))
        curator.hints.return_value = ({'artist':'Catalog Artist','title':'Metadata Lead'},)

        roller.tick(session,40,lookahead_seconds=40)
        job = session.catalog_job
        self.assertEqual(job.terms,['Catalog Artist'])
        self.assertEqual((job.target,job.max_rows,job.seconds),(2,8,12))
        job.phase = 'read'
        client = self.read_timed_catalog_rows([native['d'],native['e']],lookahead_seconds=20.5)
        self.assertEqual([call.args for call in client.catalog_step_budget.call_args_list],[(.5,),(.5,)])
        self.assertEqual(job.seen,set(ids[3:]))
        job.finish()
        roller.tick(session,40)
        pending = session.state['queuedUpdate']
        self.assertEqual(pending['rollingTrackIds'],ids[3:])
        self.assertEqual(pending['protectedIds'],ids[:2])

        # The catalog returned exact recordings, but a separate measured
        # spare response is still required before they can be adopted.
        complete = Mock(done=True,error=None,revision=pending['id'],cache={},result=full['tracks'][3:])
        complete.snapshot.return_value = {'message':'Synthetic replay-verified audio'}
        with (patch('hyphy_engine.vdj_session.BackgroundAnalysis',return_value=complete),
              patch.object(session,'verify_preparation_quarantine'),
              patch.object(session,'verify_analysis_receipts')):
            session.service_background(Mock(),35)
        pending = session.state['queuedUpdate']
        self.assertEqual(pending['status'],'ready')
        self.assertEqual(pending['prepared']['executionPlan']['orderIds'],ids)
        self.assertEqual(pending['prepared']['executionPlan']['selections'][:3],plan['selections'][:3])
        self.assertEqual([row['id'] for row in session.state['order']],ids[:3])

    def test_early_native_fallback_leaves_ownership_and_short_windows_to_the_ordinary_policy(self):
        for condition in ('open','short','no adapter','no loader','changed plan','wrong cue','stale read',
                          'pending handoff','resume blocked','exclusive request','already tried'):
            with self.subTest(condition=condition):
                self.session.crate.close()
                self.setUp()
                native = self.timed_set(['a','b','c'],seen=[])
                session = self.session
                ids = [native[key]['id'] for key in 'abc']
                state = session.state
                state['executionPlan']['orderIds'] = ids
                state['telemetry'] = {'sampledAt':time.time(),'crossfader':0,'decks':[
                    {'deck':1,'id':ids[0],'playing':True}, {'deck':2,'id':ids[1],'playing':False}]}
                runway = 40
                if condition=='short':
                    runway = 24
                elif condition=='no adapter':
                    session.native_analysis = False
                elif condition=='no loader':
                    session.loader = Mock(supports_scoped_load=False,namespace=session.loader.namespace)
                elif condition=='changed plan':
                    state['executionPlan']['orderIds'] = ids[:2]
                elif condition=='wrong cue':
                    state['telemetry']['decks'][1]['id'] = ids[2]
                elif condition=='stale read':
                    state['telemetry']['sampledAt'] -= 4
                elif condition=='pending handoff':
                    state['copilot']['command'] = {'status':'pending'}
                elif condition=='resume blocked':
                    state['resumeBlocked'] = True
                elif condition=='exclusive request':
                    state['agentDirection'] = 'Play only Fixture Artist'

                curator = Mock(enabled=True)
                curator.related_artists.return_value = ()
                curator.hints.return_value = ({'artist':'Catalog Artist','title':'Missing Title'},)
                roller = RollingQueue(curator)
                roller.timed_scope = timed_catalog_scope(state,session.folder)
                roller.exact_native_misses = 2
                if condition=='already tried':
                    roller.early_native_slot = roller.timed_scope,0,tuple(ids)

                roller.tick(session,40,lookahead_seconds=runway)
                expected = ['Catalog Artist'] if condition=='open' else ['Catalog Artist Missing Title']
                if condition in ('pending handoff','resume blocked'):
                    expected = ['Fixture search']
                elif condition=='exclusive request':
                    expected = ['Fixture Artist']
                self.assertEqual(session.catalog_job.terms,expected)
                self.assertIsNone(state['queuedUpdate'])

    def test_early_catalog_rechecks_authority_before_search_and_before_using_a_seen_row(self):
        for cause in ('cue changed','fader changed','plan replaced','command confirmed','cadence changed',
                      'budget spent','stale result','cue changed during selection'):
            with self.subTest(cause=cause):
                self.session.crate.close()
                self.setUp()
                rows = self.timed_set(['a','b','c'],seen=[])
                session = self.session
                state = session.state
                ids = [rows[key]['id'] for key in 'abc']
                state['executionPlan']['orderIds'] = ids
                state['telemetry'] = {'sampledAt':time.time(),'crossfader':0,'decks':[
                    {'deck':1,'id':ids[0],'playing':True}, {'deck':2,'id':ids[1],'playing':False}]}
                curator = Mock(enabled=True)
                curator.related_artists.return_value = ()
                curator.hints.return_value = ({'artist':'Fixture Artist','title':'Unusable Exact Lead'},)
                roller = RollingQueue(curator)
                roller.timed_scope = timed_catalog_scope(state,session.folder)
                roller.exact_native_misses = 2
                roller.tick(session,40,lookahead_seconds=40)
                job = session.catalog_job
                self.assertEqual(job.terms,['Fixture Artist'])
                self.assertGreater(job.deadline,job.clock())

                if cause in ('cue changed','stale result'):
                    state['telemetry']['decks'][1]['id'] = ids[2]
                elif cause=='fader changed':
                    state['telemetry']['crossfader'] = .2
                elif cause=='plan replaced':
                    state['executionPlan']['id'] = 'replacement plan'
                elif cause=='command confirmed':
                    state['copilot']['command'] = {'id':'manual skip','status':'confirmed'}
                elif cause=='cadence changed':
                    state['entryCadenceRevision'] = 'replacement cadence'

                peer = Mock(catalog_step_budget=Mock(side_effect=lambda _:nullcontext()))
                if cause=='stale result':
                    job.seen.add(rows['d']['id'])
                    job.finish()
                    roller.tick(session,40,lookahead_seconds=40)
                    self.assertNotIn(rows['d']['id'],roller.live_matches)
                elif cause=='cue changed during selection':
                    job.phase = 'read'
                    def move_cue(*args):
                        state['telemetry']['decks'][1]['id'] = ids[2]
                        row = rows['d']
                        return {'id':row['id'],'artist':row['artist'],'metadata':row}
                    with (patch.object(session.catalog,'folder',return_value=session.folder),
                          patch.object(session.catalog,'selected',side_effect=move_cue),
                          patch.object(session,'send') as send):
                        session.service_catalog(peer,40,lookahead_seconds=40)
                        send.assert_not_called()
                    self.assertFalse(job.seen)
                else:
                    with patch.object(session.catalog,'search') as search:
                        session.service_catalog(peer,40,lookahead_seconds=20 if cause=='budget spent' else 40)
                        search.assert_not_called()
                self.assertTrue(job.done)
                self.assertIsNone(state['queuedUpdate'])
                self.assertEqual([row['id'] for row in state['order']],ids)

    def test_timed_tail_alternates_sourced_artist_then_requested_genre_without_resetting_search_scope(self):
        rows = [{**track('a'),'artist':'Original'}, {**track('b'),'artist':'Original'},
                {**track('c'),'artist':'Different Performer'}]
        native = self.timed_set(['a','b'],rows=rows,seen=[],index=1)
        session = self.session
        session.update(agentDirection='switch to house')
        curator = Mock(enabled=True)
        curator.related_artists.return_value = ()
        roller = RollingQueue(curator)
        peer_row = {**native['c'], 'artist':'Verified Peer'}
        manual_program = {**peer_row, 'id':'previous-deck-recording', 'title':'Former Opener'}
        roller.remember_manual_program(manual_program)
        self.exhaust_timed_exact_leads(roller, (
            {'artist':'Lead A','title':'Missing A'}, {'artist':'Lead B','title':'Missing B'},
        ))
        source = 'https://api.listenbrainz.org/1/lb-radio/artist/00000000-0000-0000-0000-000000000001'
        curator.related_artists.return_value = (
            RelatedArtist('Verified Peer','00000000-0000-0000-0000-000000000002',source,
                          'Original',datetime.now(timezone.utc)),
        )
        curator.hints.return_value = ({'artist':'Fresh Solo','title':'Missing C'},)
        roller.tick(session,30)
        job = session.catalog_job
        self.assertEqual(job.terms,['Verified Peer'])
        self.assertEqual(session.snapshot()['rollingQueue']['reason'],'native-related-artist-after-exact-misses')
        self.assertTrue(job.rolling_accepts(peer_row))
        self.assertFalse(job.rolling_accepts({**peer_row,'title':manual_program['title']}))
        self.assertFalse(job.rolling_accepts(native['c']))
        job.finish()
        self.exhaust_timed_exact_leads(roller, (
            {'artist':'Lead C','title':'Missing C'}, {'artist':'Lead D','title':'Missing D'},
        ))
        curator.hints.return_value = ({'artist':'Yet Another Solo','title':'Missing E'},)
        roller.tick(session,30)
        job = session.catalog_job
        self.assertEqual(job.terms,['house'])
        self.assertEqual(session.snapshot()['rollingQueue']['reason'],'native-genre-after-exact-misses')
        self.assertIn('verified peer',roller.searched)
        self.assertEqual(job.timed_scope,roller.timed_scope)
        self.assertTrue(job.rolling_accepts(native['c']))
        self.assertFalse(job.rolling_accepts({**native['c'],'genre':'Gospel'}))
        session.update(index=0)
        with self.assertRaisesRegex(BridgeError,'lost its playback window'):
            job.authorize()
        session.update(index=1)
        session.update(agentDirection='switch to tech house')
        with patch.object(job,'step') as step:
            session.service_catalog(None,30)
            step.assert_not_called()
        self.assertTrue(job.done)
        self.assertIsNone(session.state['queuedUpdate'])
        roller.tick(session,30)
        self.assertEqual(session.catalog_job.terms,['Yet Another Solo Missing E'])
        self.assertEqual((roller.exact_native_misses,roller.native_fallback_round),(0,0))

    def test_timed_tail_counts_native_hits_the_frozen_tempo_cannot_admit(self):
        rows = [{**track(key,bpm=bpm),'artist':artist} for key, bpm, artist in (
            ('a',125,'Opening'), ('b',125,'Tail'), ('c',136.3,'Fast First'),
            ('d',136.4,'Fast Second'), ('e',125,'Catalog Artist'),
        )]
        native = self.timed_set(['a','b'],rows=rows,seen=[],index=1)
        session = self.session
        original = session.state['order']
        session.state['executionPlan']['tempoSchedule'] = tempo_planner.estimate(original)
        curator = Mock(enabled=True)
        curator.related_artists.return_value = ()
        roller = RollingQueue(curator)
        with patch.object(session,'revise_queue',wraps=session.revise_queue) as revise:
            for key in ('c','d'):
                row = native[key]
                curator.hints.return_value = ({'artist':row['artist'],'title':row['title']},)
                roller.tick(session,30)
                job = session.catalog_job
                self.assertTrue(job.rolling_identity[3])
                job.phase = 'read'
                self.read_timed_catalog_rows([row])
                self.assertEqual((job.matched,job.seen),(1,{row['id']}))
                job.finish()
                self.assertIsNone(session.state['queuedUpdate'])
            curator.hints.return_value = ({'artist':'Catalog Artist','title':'Public Lead'},)
            roller.tick(session,30)
            job = session.catalog_job
            self.assertEqual(job.terms,['Catalog Artist'])
            self.assertEqual(set(call.args[0][-1] for call in revise.call_args_list),
                             {native['c']['id'],native['d']['id']})
            self.assertIsNone(session.state['queuedUpdate'])
            job.phase = 'read'
            self.read_timed_catalog_rows([native['e']])
            job.finish()
            roller.tick(session,30)
        self.assertEqual(session.state['queuedUpdate']['rollingTrackId'],native['e']['id'])
        self.assertEqual(session.state['order'],original)

    def test_timed_exact_draft_is_not_counted_as_verified_supply_until_adopted(self):
        rows = [{**track(key),'artist':artist} for key,artist in (
            ('a','Opening'), ('b','Tail'), ('c','Exact Artist'),
        )]
        native = self.timed_set(['a','b'],rows=rows,seen=[],index=1)
        session = self.session
        curator = Mock(enabled=True)
        curator.related_artists.return_value = ()
        roller = RollingQueue(curator)
        self.exhaust_timed_exact_leads(roller, ({'artist':'Missing Artist','title':'Missing Track'},))
        curator.hints.return_value = ({'artist':'Exact Artist','title':native['c']['title']},)
        roller.tick(session,30)
        job = session.catalog_job
        job.phase = 'read'
        self.read_timed_catalog_rows([native['c']])
        job.finish()
        roller.tick(session,30)
        staged = session.state['queuedUpdate']
        self.assertEqual(staged['rollingTrackId'],native['c']['id'])
        self.assertEqual((roller.exact_native_misses,roller.unresolved_exact_results),(1,1))
        roller.tick(session,30)
        self.assertEqual((roller.exact_native_misses,roller.unresolved_exact_results),(1,1))
        session.update(order=staged['tracks'],queuedUpdate=None)
        roller.tick(session,30)
        self.assertEqual((roller.exact_native_misses,roller.unresolved_exact_results),(0,0))

    def related_fixture(self, *, relations=True):
        self.session = DJSession(threading.Lock(),client_factory=Mock(side_effect=AssertionError('No native connection')))
        rows = [{**track(key,bpm=120),'artist':artist,'genre':genre} for key,artist,genre in (
            ('a','Forrest Frank','Christian'),('b','Independent Artist','Christian Pop'),
            ('c','Forrest Frank & The Figs','Contemporary Christian'),('d','Forrest Frank','Christian Pop'),
            ('e','for KING & COUNTRY','Christian Pop'),('x','for KING & COUNTRY','Deep House'),
            ('y','for KING & COUNTRY & Forrest Frank','Christian Pop'))]
        native = self.timed_set(['a','b'],rows=rows,seen=['c'])
        session = self.session
        session.update(entryCadence=[60,30])
        discovery = Mock(enabled=True)
        discovery.hints.return_value = ()
        relation = RelatedArtist('for KING & COUNTRY','verified-public-artist','https://example.test/relation')
        discovery.related_artists.return_value = (relation,) if relations else ()
        roller = RollingQueue(discovery)
        roller.tick(session,20)
        pending = session.state['queuedUpdate']
        self.assertEqual(pending['rollingTrackId'],native['c']['id'])
        pending['status']='analyzing'
        session.background_job=Mock(revision=pending['id'])
        session.background_job.navigation_idle.return_value=True
        return roller,native,pending

    def test_low_buffer_related_artist_precedes_weak_lead_and_requires_native_evidence(self):
        for provenance in ('sourced','unverified','already-searched','late'):
            with self.subTest(provenance=provenance):
                roller,native,pending = self.related_fixture()
                session = self.session
                session.update(order=pending['tracks'],queuedUpdate=None,index=1)
                session.background_job = None
                session.catalog_job = None
                discovery = roller.hyphy_curator
                source = 'https://api.listenbrainz.org/1/lb-radio/artist/00000000-0000-0000-0000-000000000001'
                neighbor = RelatedArtist('for KING & COUNTRY','00000000-0000-0000-0000-000000000002',
                                         source if provenance != 'unverified' else '',
                                         'Forrest Frank', datetime.now(timezone.utc))
                discovery.related_artists.return_value = (neighbor,)
                discovery.hints.return_value = ({'artist':'Tag Artist','title':'Tag Song'},)
                if provenance == 'already-searched':
                    roller.searched.add(dj_discovery.normalized(neighbor.name))
                runway = 24 if provenance == 'late' else 35
                roller.tick(session,35,lookahead_seconds=runway)
                job = session.catalog_job
                expected_neighbors = () if provenance == 'unverified' else (neighbor,)
                self.assertEqual(discovery.hints.call_args.args[3],expected_neighbors)
                if provenance != 'sourced':
                    self.assertEqual(job.terms,['Tag Artist Tag Song'])
                    self.assertFalse(job.related_prefetch)
                    continue
                self.assertEqual(job.terms,[neighbor.name])
                self.assertEqual((job.quota,job.max_rows),(2,8))
                job.phase='read'
                wrong= native['x']
                right= native['e']
                client=Mock(catalog_step_budget=lambda _:nullcontext())
                with (patch.object(session.catalog,'folder',return_value=session.folder),
                      patch.object(session.catalog,'selected',side_effect=[
                          {'id':row['id'],'artist':row['artist'],'metadata':row} for row in (wrong,right)]),
                      patch.object(session,'send')):
                    for _ in range(2):
                        session.service_catalog(client,35,lookahead_seconds=35)
                self.assertEqual(set(job.related_witnesses),{right['id']})
                job.done=True
                roller.tick(session,35,lookahead_seconds=35)
                self.assertEqual(session.state['queuedUpdate']['rollingTrackId'],right['id'])

    def test_final_tail_searches_beyond_raw_repeats_and_keeps_a_continuation(self):
        for outcome in ('related match','scarce catalog','last safe bar','operator draft','artist only',
                        'spare navigating','unverified relation','known artist alias','draft becomes ready'):
            with self.subTest(outcome=outcome):
                roller,native,pending = self.related_fixture()
                session = self.session
                session.update(index=1)
                scope = 'https://api.listenbrainz.org/1/lb-radio/artist/00000000-0000-0000-0000-000000000001'
                neighbor = RelatedArtist('for KING & COUNTRY','00000000-0000-0000-0000-000000000002',
                                         '' if outcome=='unverified relation' else scope,
                                         'Forrest Frank',datetime.now(timezone.utc))
                roller.hyphy_curator.related_artists.return_value = (neighbor,)
                other_id = locator_digest('second same-credit candidate')
                other = {**native['d'],'id':'virtualdj:'+other_id,'title':'Same artist alternate',
                         'engine':{**native['d']['engine'],'selection_id':other_id}}
                session.update(candidates=[*session.state['candidates'],other])
                roller.live_matches.update((native['d']['id'],other['id']))
                prior_search = session.catalog_job
                if outcome=='operator draft':
                    pending['sourceById'][native['c']['id']] = 'operator'
                if outcome=='artist only':
                    session.update(agentDirection='Forrest Frank only')
                    pending['timedScope'] = timed_catalog_scope(session.snapshot(),session.folder)
                    prior_search.timed_scope = pending['timedScope']
                    prior_search.seen.update(roller.live_matches)
                if outcome=='spare navigating':
                    session.background_job.navigation_idle.return_value = False
                if outcome=='known artist alias':
                    roller.related_artist_ids.add(neighbor.artist_id)

                margin = 24 if outcome=='last safe bar' else 34
                roller.tick(session,60,lookahead_seconds=margin)
                job = session.catalog_job
                if outcome in ('related match','scarce catalog','draft becomes ready'):
                    self.assertIsNot(job,prior_search)
                    self.assertEqual(job.terms,[neighbor.name])
                    self.assertIs(job.related_prefetch,neighbor)
                    job.phase = 'read'
                    row = native['e' if outcome=='related match' else 'd']
                    observed = {'id':row['id'],'artist':row['artist'],'metadata':row}
                    client = Mock(catalog_step_budget=lambda _:nullcontext())
                    if outcome=='draft becomes ready':
                        pending['status'] = 'ready'
                    with (patch.object(session.catalog,'folder',return_value=session.folder),
                          patch.object(session.catalog,'selected',return_value=observed) as read,
                          patch.object(session,'send') as send):
                        session.service_catalog(client,60,lookahead_seconds=34)
                        if outcome=='draft becomes ready':
                            read.assert_not_called()
                            send.assert_not_called()
                        else:
                            read.assert_called_once()
                            self.assertTrue(all(call.args[1].startswith('browser_') for call in send.call_args_list))
                    job.finish()
                    self.assertIn(neighbor.artist_id,roller.related_artist_ids)
                    self.assertEqual(set(job.related_witnesses),{row['id']} if outcome=='related match' else set())
                    roller.tick(session,60,lookahead_seconds=34)
                    self.assertIs(session.catalog_job,job)  # One sourced query per playing recording.
                else:
                    self.assertIs(job,prior_search)
                self.assertIs(session.state['queuedUpdate'],pending)
                self.assertEqual([t['id'] for t in session.state['order']],[native[key]['id'] for key in ('a','b')])

                session.update(order=pending['tracks'],queuedUpdate=None,index=2)
                session.background_job = None
                roller.tick(session,20)
                chosen = session.state['queuedUpdate']
                if outcome=='related match':
                    self.assertEqual(chosen['rollingTrackId'],native['e']['id'])
                else:
                    self.assertIn(chosen['rollingTrackId'],(native['d']['id'],other['id']))
                self.assertEqual(chosen['protectedIds'],[row['id'] for row in pending['tracks']])
                facts = next(event['musicEvidence'] for event in reversed(session.state['events']) if 'musicEvidence' in event)
                self.assertEqual(facts['adjacentCreditOverlap'],[] if outcome=='related match' else ['forrest frank'])

    def artist_rotation_fixture(self, order, seen):
        artists = {'a':'Go Freek, Dom Dolla','b':'Graymaxx','c':'Go Freek, Dom Dolla',
                   'd':'Graymaxx','e':'Independent Artist','x':'Graymaxx, New Collaborator'}
        native = self.timed_set(order,rows=[{**track(key),'artist':name} for key,name in artists.items()],
                                seen=seen,index=len(order)-1)
        self.session.update(agentDirection='Put on something by Dom Dolla and mix in some related tracks',
                            startup={'requestedIds':[native['a']['id']],'playingAt':1})
        self.session.catalog_job.timed_scope = timed_catalog_scope(self.session.state,self.session.folder)
        return native

    def test_timed_artist_rotation_prefers_a_fresh_credit_over_a_higher_ranked_return(self):
        native = self.artist_rotation_fixture(['a','b'],['c','e'])
        repeat, fresh = native['c'], native['e']
        # Popularity, label and catalogue relevance can favor a collaborator.
        # The final admission still needs to prefer a compatible fresh credit.
        with patch('hyphy_engine.rolling_queue.rank_candidates',
                   return_value=([repeat,fresh],{repeat['id']:{},fresh['id']:{}})):
            RollingQueue().tick(self.session,20)
        draft=self.session.state['queuedUpdate']
        self.assertEqual(draft['rollingTrackId'],fresh['id'])
        self.assertEqual(draft['protectedIds'],[native[key]['id'] for key in ('a','b')])
        proof=next(event['musicEvidence'] for event in self.session.state['events'] if 'musicEvidence' in event)
        self.assertEqual(proof['recentCreditOverlap'],[])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'optional Hyphy Curator is not installed')
    def test_timed_native_refill_prefers_less_exposed_artist_without_requiring_it(self):
        labels = 'abcdefghij'
        frequent = 'Familiar Artist'
        rows = [{**track(key),'artist':frequent if key in 'ace' else f'Artist {key}'} for key in labels]
        rows.extend(({**track('popular'),'artist':frequent}, {**track('fresh'),'artist':'Independent Artist'}))
        native = self.timed_set(labels,rows=rows,seen=('popular','fresh'),index=len(labels)-1)
        prefix = [native[key]['id'] for key in labels]
        popular, fresh = native['popular'], native['fresh']
        roller = RollingQueue(HyphyCuratorRefill(enabled=True))
        if roller.artist_concentration is None:
            self.skipTest('installed Curator predates the whole-set signal')

        for candidates, expected in (([popular,fresh],fresh), ([popular],popular)):
            with self.subTest(available=len(candidates)):
                self.session.update(queuedUpdate=None)
                with patch('hyphy_engine.rolling_queue.rank_candidates',
                           return_value=(candidates,{row['id']:{} for row in candidates})):
                    roller.tick(self.session,20)
                draft = self.session.state['queuedUpdate']
                self.assertEqual(draft['rollingTrackId'],expected['id'])
                self.assertEqual(draft['protectedIds'],prefix)
                proof = next(event['musicEvidence'] for event in reversed(self.session.state['events']) if 'musicEvidence' in event)
                self.assertEqual(proof['recentCreditOverlap'],[])
                self.assertEqual(proof['wholeSetArtistPenalty']>0,expected is popular)

    @unittest.skipUnless(find_spec('hyphy_curator.contributor_evidence') if find_spec('hyphy_curator') else False,
                         'optional Curator contributor support is unavailable')
    def test_timed_candidate_staging_preserves_exact_contributor_ranking_and_playlist_ownership(self):
        labels = 'abcdefghij'
        alternate = ('repeat', 'fresh')
        rows = []
        for number, key in enumerate((*labels, *alternate), 100):
            row = catalog_track(f'netsearch://bp{number}', f'Work {number}', f'Artist {number}')
            rows.append({**row,'id':key,'catalog':{'provider':'beatport','track_id':str(number)}})
        native = self.timed_set(labels,rows=rows,seen=alternate,index=len(labels)-1)
        repeated, fresh = (native[key] for key in alternate)
        with TemporaryDirectory() as directory:
            evidence = Path(directory)/'credits.json'
            evidence.write_text(json.dumps({'schema_version':1,'credits':[role_credit('100'),role_credit('110')]}))
            with patch.dict('os.environ',{'HYPHY_ENGINE_CURATOR_CONTRIBUTOR_EVIDENCE':str(evidence)}):
                curator = HyphyCuratorRefill(enabled=True,artist_relations=Mock())
            roller = RollingQueue(curator)
            order = [native[key] for key in labels]
            roller.tick(self.session,20)
            self.assertEqual(self.session.state['queuedUpdate']['rollingTrackId'],repeated['id'])
            self.session.update(queuedUpdate=None)
            curator.contributor_credits.refresh()
            with patch.object(curator.contributor_credits,'refresh',
                              side_effect=AssertionError('Never read role files on the native worker.')):
                roller.tick(self.session,20)
                self.assertEqual(self.session.state['queuedUpdate']['rollingTrackId'],fresh['id'])
                for bpm, camelot in ((130,'2B'), (133,'8A')):
                    with self.subTest(bpm=bpm, camelot=camelot):
                        poorer_fit = {**fresh,'bpm':bpm,'camelot':camelot}
                        self.session.update(queuedUpdate=None,candidates=[*order,repeated,poorer_fit])
                        roller.tick(self.session,20)
                        self.assertEqual(self.session.state['queuedUpdate']['rollingTrackId'],repeated['id'])
                self.session.update(queuedUpdate=None)
                self.session.active_playlist_id = 'fixed-fixture'
                roller.tick(self.session,20)
                self.assertIsNone(self.session.state['queuedUpdate'])
                self.assertEqual(self.session.state['order'],order)

    def test_timed_alternating_artists_give_exact_related_supply_one_bounded_opportunity(self):
        for outcome in ('exact','related','expired','existing-exact','owned-recent-exact','owned-recent-related','owned-recent-unresolved',
                        'owned-recent-invalid-exact','owned-recent-invalid-related','foreground-recent-exact',
                        'zero-runway','no-runway','incompatible-fresh','operator','artist-only','stop','new-cadence','new-root'):
            with self.subTest(outcome=outcome):
                if outcome!='exact':
                    self.session.crate.close()
                    self.setUp()
                native = self.artist_rotation_fixture(['a','b','c'],['d'])
                session = self.session
                first_job = session.catalog_job
                curator = Mock(enabled=True)
                curator.pending_hints.return_value = outcome=='owned-recent-unresolved'
                curator.hints.return_value = (({'artist':'Independent Artist','title':native['e']['title']},)
                                              if outcome in ('exact','owned-recent-exact','foreground-recent-exact') else ())
                relation = RelatedArtist('Unsupported / Artist' if outcome=='owned-recent-invalid-related' else 'Independent Artist',
                    '00000000-0000-0000-0000-000000000002',
                    'https://api.listenbrainz.org/1/lb-radio/artist/00000000-0000-0000-0000-000000000001',
                    'Dom Dolla',datetime.now(timezone.utc))
                curator.related_artists.return_value = () if outcome in (
                    'exact','owned-recent-unresolved','owned-recent-invalid-exact') else (relation,)
                if outcome=='owned-recent-invalid-exact':
                    curator.hints.return_value = ({'artist':'Independent Artist','title':'Unsupported / Title'},)
                if outcome=='operator':
                    session.update(timedContinuation=[{**native['d'],'queueSource':'operator'}])
                    first_job.seen.add(native['e']['id'])
                if outcome=='incompatible-fresh':
                    native['e']['bpm'] = 165
                    first_job.seen.add(native['e']['id'])
                if outcome=='artist-only':
                    session.update(agentDirection='Graymaxx only')
                    first_job.timed_scope = timed_catalog_scope(session.state,session.folder)
                if outcome in ('existing-exact','foreground-recent-exact'):
                    first_job.rolling = True
                    first_job.done = False
                    if outcome=='existing-exact':
                        first_job.set_rolling_seed('Independent Artist',native['e']['title'],exact_credits=True)
                    else:
                        first_job.set_rolling_seed('Graymaxx',native['d']['title'],exact_credits=True)
                        first_job.external_request_id = 'operator-request'
                roller = RollingQueue(curator)
                if outcome.startswith('owned-recent-'):
                    roller.timed_scope = timed_catalog_scope(session.state,session.folder)
                    self.assertTrue(roller.search(session,session.state,session.state['order'],'house',True,
                        only_leads=({'artist':'Graymaxx','title':native['d']['title']},)))
                    first_job = session.catalog_job
                    first_job.seen.add(native['d']['id'])
                clock = [100.]
                seconds = 20 if outcome in ('no-runway','incompatible-fresh') else 27
                with patch('hyphy_engine.rolling_queue.monotonic',side_effect=lambda:clock[0]):
                    roller.tick(session,seconds,tail_runway=0 if outcome=='zero-runway' else seconds)
                    if outcome in ('exact','related','expired','stop','new-cadence','new-root','owned-recent-exact','owned-recent-related'):
                        self.assertIsNone(session.state['queuedUpdate'])
                        job = session.catalog_job
                        self.assertIsNot(job,first_job)
                        self.assertLessEqual(job.deadline-job.clock(),4)
                        if outcome in ('owned-recent-exact','owned-recent-related'):
                            self.assertTrue(first_job.done)
                            curator.hints.assert_called_once()
                        if outcome=='expired':
                            clock[0] += 4.01
                            roller.tick(session,seconds,tail_runway=seconds)
                            self.assertTrue(job.done)
                        elif outcome in ('stop','new-cadence','new-root'):
                            if outcome=='stop':
                                session.cancel.set()
                            elif outcome=='new-root':
                                session.folder = {'id':locator_digest('new source root')}
                            else:
                                session.update(entryCadenceRevision='updated')
                            with patch.object(job,'step') as native_step:
                                session.service_catalog(Mock(),seconds)
                            native_step.assert_not_called()
                            self.assertTrue(job.done)
                            self.assertIsNone(session.state['queuedUpdate'])
                            continue
                        else:
                            row = native['e']
                            self.assertTrue(job.rolling_accepts(row))
                            self.assertFalse(job.rolling_accepts(native['x']))
                            job.phase='read'
                            client=Mock(catalog_step_budget=lambda _:nullcontext())
                            with (patch.object(session.catalog,'folder',return_value=session.folder),
                                  patch.object(session.catalog,'selected',return_value={
                                      'id':row['engine']['selection_id'],'artist':row['artist'],'metadata':row}),
                                  patch.object(session,'send')):
                                session.service_catalog(client,seconds)
                            job.finish()
                            roller.tick(session,seconds,tail_runway=seconds)
                        self.assertIs(session.catalog_job,job)
                    else:
                        self.assertIs(session.catalog_job,first_job)
                        if outcome=='foreground-recent-exact':
                            self.assertFalse(first_job.done)
                            curator.hints.assert_not_called()
                        if outcome=='zero-runway':
                            curator.hints.assert_not_called()
                        if outcome.startswith('owned-recent-invalid-'):
                            self.assertFalse(first_job.done)
                        if outcome=='owned-recent-unresolved':
                            self.assertIsNone(session.state['queuedUpdate'])
                            self.assertFalse(first_job.done)
                            clock[0] += 4.01
                            roller.tick(session,seconds,tail_runway=seconds)
                            self.assertFalse(first_job.done)
                        if outcome=='existing-exact':
                            self.assertIsNone(session.state['queuedUpdate'])
                            clock[0] += 4.01
                            roller.tick(session,seconds,tail_runway=seconds)
                            self.assertFalse(first_job.done)
                    draft = session.state['queuedUpdate']
                    selected = native['e' if outcome in ('exact','related','owned-recent-exact','owned-recent-related') else 'd']['id']
                    self.assertEqual(draft['tracks'][-1]['id'],selected)
                    if outcome in ('expired','existing-exact','no-runway','incompatible-fresh'):
                        proof=next(event['musicEvidence'] for event in reversed(session.state['events']) if 'musicEvidence' in event)
                        self.assertEqual(proof['artistRotation'],'continuity-fallback')
                        self.assertEqual(proof['recentCreditOverlap'],['graymaxx'])

    def test_scoped_genre_rotation_searches_before_a_short_gap_artist_return(self):
        cases = ('distance-two', 'distance-three', 'two-artist-cycle', 'no-runway', 'unmeasured-runway',
                 'ready-fresh', 'existing-exact', 'artist-only', 'operator', 'no-provider', 'invalid-runway',
                 'prepared-next', 'existing-unlinked', 'existing-foreign', 'existing-unbound-root')
        for mode in cases:
            with self.subTest(mode=mode):
                self.session.crate.close()
                self.setUp()
                session = self.session
                labels = ['a','b','c'] if mode in ('distance-three','two-artist-cycle') else ['a','b']
                artists = {'a':'Ottawan', 'b':'Cerrone', 'c':'Donna Summer', 'r':'Ottawan', 'x':'Carol Douglas'}
                if mode=='two-artist-cycle':
                    artists.update(c='Ottawan',r='Cerrone')
                if mode=='distance-three':
                    artists['a'] = 'Ottawan, Collaborator'
                rows = [{**track(key), 'artist':artist, 'genre':'Disco',
                         'catalog':{'provider':'apple-music','track_id':str(index)},
                         'engine':{'selection_id':locator_digest(f'netsearch://ap{index}')}}
                        for index,(key,artist) in enumerate(artists.items(),11)]
                if mode=='no-provider':
                    for row in rows:
                        row.pop('catalog')
                index = 0 if mode=='prepared-next' else len(labels)-1
                native = self.timed_set(labels,rows=rows,index=index,
                                        seen=['r','x'] if mode=='ready-fresh' else ['r'])
                direction = 'Ottawan only' if mode=='artist-only' else "Put on some disco. I'd like extended grooves."
                session.update(agentDirection=direction,curatorOpeningGenres=['disco'],
                               startup={'requestedIds':[native['a']['id']],'playingAt':1})
                if mode=='distance-two':
                    session.update(candidates=[row for row in session.state['candidates'] if row['id']!=native['x']['id']])
                original = session.catalog_job
                original.timed_scope = timed_catalog_scope(session.state,session.folder)
                if mode=='artist-only':
                    session.update(index=0,order=[native['a']])
                if mode=='operator':
                    session.update(timedContinuation=[{**native['r'],'queueSource':'operator'}])
                if mode.startswith('existing-'):
                    linked = None if mode=='existing-unlinked' else (
                        'beatport' if mode=='existing-foreign' else 'apple-music','15')
                    original_folder = original.required_folder = (
                        None if mode=='existing-unbound-root' else session.folder['id'])
                    original.rolling = True
                    original.done = False
                    original.rolling_owner = session.state['id'],session.state['startedAt']
                    original_authorize = original.authorize = lambda: None
                    original.set_rolling_seed(native['x']['artist'],native['x']['title'],exact_credits=True,
                                              linked_provider_reference=linked)
                    original_identity = original.rolling_identity
                digest = locator_digest('netsearch://bp15')
                foreign = {**native['x'],'id':'virtualdj:'+digest,
                           'engine':{**native['x']['engine'],'selection_id':digest},
                           'catalog':{'provider':'beatport','track_id':'15'}}
                curator = Mock(enabled=True)
                curator.hints.return_value = ({'artist':native['x']['artist'],'title':native['x']['title'],
                                               'genres':('disco',)},)
                curator.pending_hints.return_value = False
                curator.related_artists.return_value = ()
                roller = RollingQueue(curator)
                clock = [100.]
                runway = {'no-runway':0,'unmeasured-runway':None,'invalid-runway':float('nan')}.get(mode,28)
                with patch('hyphy_engine.rolling_queue.monotonic',side_effect=lambda:clock[0]):
                    roller.tick(session,28,lookahead_seconds=28,tail_runway=runway)
                    if mode in ('distance-two','distance-three','two-artist-cycle','prepared-next'):
                        job = session.catalog_job
                        self.assertIsNot(job,original)
                        self.assertIsNone(session.state['queuedUpdate'])
                        self.assertEqual([row['id'] for row in session.state['order']],
                                         [native[key]['id'] for key in labels])
                        self.assertLessEqual(job.deadline-job.clock(),4)
                        self.assertTrue(job.rolling_accepts(native['x']))
                        self.assertFalse(job.rolling_accepts(native['r']))
                        if mode!='two-artist-cycle':
                            self.assertFalse(job.rolling_accepts(foreign))
                        if mode=='distance-two':
                            found = native['x']
                            job.phase = 'read'
                            client = Mock(catalog_step_budget=lambda _:nullcontext())
                            clock[0] = 103.95
                            def slow_archive(row, **options):
                                clock[0] = 104.15
                                return row, True

                            with (patch.object(session.catalog,'folder',return_value=session.folder),
                                  patch.object(session.catalog,'selected',return_value={
                                      'id':found['engine']['selection_id'],'artist':found['artist'],'metadata':found}),
                                  patch.object(session,'send'),
                                  patch.object(session,'remember_record',side_effect=slow_archive) as archive):
                                session.service_catalog(client,28)
                            archive.assert_not_called()
                            self.assertIn(found['id'],job.seen)
                            self.assertIn(found['id'],[row['id'] for row in session.state['candidates']])
                            self.assertEqual(session.positions[found['id']],{'position':0,'query':job.terms[0]})
                            self.assertEqual((job.matched,job.added),(1,1))
                        else:
                            clock[0] += 4.01
                        roller.tick(session,28,lookahead_seconds=28,tail_runway=28)
                        self.assertTrue(job.done)
                    elif mode=='existing-exact':
                        self.assertIs(session.catalog_job,original)
                        self.assertFalse(original.done)
                        self.assertIsNone(session.state['queuedUpdate'])
                        original.phase = 'read'
                        with (patch.object(session.catalog,'folder',return_value=session.folder),
                              patch.object(session.catalog,'selected',return_value={
                                  'id':digest,'artist':foreign['artist'],'metadata':foreign}),
                              patch.object(session,'send')):
                            session.service_catalog(Mock(),28)
                        self.assertEqual(original.examined,1)
                        self.assertNotIn(foreign['id'],original.seen)
                        clock[0] += 4.01
                        roller.tick(session,28,tail_runway=28)
                    else:
                        self.assertIs(session.catalog_job,original)
                        curator.hints.assert_not_called()
                    if mode.startswith('existing-'):
                        self.assertFalse(original.done)
                        self.assertIs(original.rolling_identity,original_identity)
                        self.assertIs(original.authorize,original_authorize)
                        self.assertEqual(original.required_folder,original_folder)
                        self.assertFalse(getattr(original,'timed_artist_rotation',False))
                draft = session.state['queuedUpdate']
                expected = native['x' if mode in ('distance-two','ready-fresh') else 'r']['id']
                self.assertEqual(draft['tracks'][-1]['id'],expected)
                if mode=='operator':
                    self.assertEqual(draft['source'],'operator')
                if mode=='prepared-next':
                    self.assertEqual(draft['protectedIds'],[native[key]['id'] for key in labels])
                    self.assertEqual(session.state['index'],index)

    def test_short_protected_gap_uses_only_ready_diverse_curator_recordings(self):
        cases = ('ready','preparation-miss','pending','expired','wrong-provider','wrong-folder','wrong-edition',
                 'changed-request','changed-command','changed-cue','wrong-tempo','preflight-miss',
                 'once-per-witness','changed-witness','revoked-preflight','no-lookahead','operator','stopped')
        for case in cases:
            with self.subTest(case=case):
                self.session.crate.close()
                self.setUp()
                session,native,_,_,roller = self.generic_timed_reserve(explicit=True,genre='Disco',provider='apple-music')
                first,tail = native['a'],native['b']
                repeat = {**native['d'],'artist':first['artist']}
                diverse = {**native['e'],'bpm':180} if case=='wrong-tempo' else native['e']
                if case=='wrong-folder':
                    diverse = {**diverse,'engine':{**diverse['engine'],'folder_id':locator_digest('different provider view')}}
                session.update(candidates=[first,tail,repeat,diverse],agentDirection='Play a disco set.',
                               startup={'requestedIds':[first['id']],'playingAt':session.state['startedAt']})
                previous = session.catalog_job
                previous.seen={repeat['id']}
                previous.timed_scope=timed_catalog_scope(session.state,session.folder)
                if case=='operator':
                    session.update(timedContinuation=[{**repeat,'queueSource':'operator'}])

                curator = HyphyCuratorRefill(enabled=True,clock=lambda:100,lookup=Mock(),artist_relations=Mock())
                roller.hyphy_curator = curator
                curator.future = Future()
                curator.requested_at = 100-(PENDING_LOOKUP_SECONDS if case=='expired' else 1)
                state = session.rolling_queue_snapshot()
                curator.key = (hint_key(state,state['order'],'disco'),())
                curator.requested_command = None
                if case!='pending':
                    source = 'beatport' if case=='wrong-provider' else 'apple-music'
                    curator.future.set_result(({'native_reference':(source,diverse['catalog']['track_id']),
                        'title':diverse['title'],'artist':diverse['artist'],
                        'version':'Different mix' if case=='wrong-edition' else None},))
                if case=='changed-request':
                    session.update(agentDirection='Keep the set in disco.')
                    previous.timed_scope=timed_catalog_scope(session.state,session.folder)
                if case=='changed-command':
                    session.state['copilot']['command'] = {'id':'newer-command','status':'confirmed'}
                if case=='changed-cue':
                    session.state['telemetry']['decks'][1]['id'] = diverse['id']
                if case=='stopped':session.cancel.set()
                before_order = session.snapshot()['order']
                before_plan = session.snapshot()['executionPlan']
                revise_queue = session.revise_queue
                attempts = []

                def revise(ids,*args,**kwargs):
                    attempts.append(ids[-1])
                    if case=='preflight-miss' and ids[-1]==diverse['id']:
                        raise ValueError('No feasible measured route for this candidate.')
                    if case in ('once-per-witness','changed-witness') and len(attempts)<=2:
                        raise ValueError('Neither record passed preflight on this slice.')
                    if case=='revoked-preflight' and len(attempts)==1:
                        raise TimedRefillRevoked('The pending draft lost its authority.')
                    return revise_queue(ids,*args,**kwargs)

                with (patch.object(curator,'ready_native_hints',wraps=curator.ready_native_hints) as ready,
                      patch.object(curator,'hints',side_effect=AssertionError('Do not start or refresh a worker')),
                      patch.object(curator,'related_artists',side_effect=AssertionError('Do not start a related lookup')),
                      patch.object(curator,'ready_archive_native_hints',side_effect=AssertionError('Do not read archive')),
                      patch.object(session,'discover_more',side_effect=AssertionError('Do not search the browser')),
                      patch.object(session,'revise_queue',side_effect=revise),
                      patch.object(session,'send',side_effect=AssertionError('Do not send native commands'))):
                    roller.tick(session,4.926,lookahead_seconds=0 if case=='no-lookahead' else 4.926)
                    if case=='preparation-miss':
                        draft = session.state['queuedUpdate']
                        self.assertEqual(draft['rollingTrackId'],diverse['id'])
                        draft.update(status='blocked',analysisMissId=diverse['id'])
                        roller.tick(session,4.8,lookahead_seconds=4.8)
                    if case in ('once-per-witness','changed-witness','revoked-preflight'):
                        self.assertIsNone(session.state['queuedUpdate'])
                        if case=='revoked-preflight':
                            self.assertFalse(roller.ready_diversity_misses)
                        if case=='changed-witness':
                            session.update(candidates=[{**row,'camelot':'3A'} if row['id']==diverse['id'] else row
                                                       for row in session.state['candidates']])
                        roller.tick(session,4.8,lookahead_seconds=4.8)
                        expected_retry = repeat['id'] if case=='once-per-witness' else diverse['id']
                        expected_first = [diverse['id']] if case=='revoked-preflight' else [diverse['id'],repeat['id']]
                        self.assertEqual(attempts,[*expected_first,expected_retry])

                draft = session.state['queuedUpdate']
                self.assertEqual(session.state['order'],before_order)
                self.assertEqual(session.state['executionPlan'],before_plan)
                self.assertIs(session.catalog_job,previous)
                if case=='stopped':
                    ready.assert_not_called()
                    self.assertIsNone(draft)
                    continue
                self.assertEqual(draft['protectedIds'],[first['id'],tail['id']])
                diverse_selected = case in ('ready','changed-witness','revoked-preflight')
                self.assertEqual(draft['tracks'][-1]['id'],diverse['id'] if diverse_selected else repeat['id'])
                if diverse_selected:
                    self.assertEqual(draft['status'],'needs-analysis')
                    self.assertEqual(draft['timedReserveScope']['source'],'curator-reference')
                    self.assertEqual(ready.call_args.kwargs,{})
                    proof = next(event['musicEvidence'] for event in reversed(session.state['events'])
                                 if event.get('trackId')==diverse['id'] and 'musicEvidence' in event)
                    self.assertEqual(proof['artistRotation'],'fresh-artist')
                else:
                    self.assertIsNone(draft.get('timedReserveScope'))

    def test_owned_artist_lookup_publishes_only_inside_its_lease_with_current_metadata(self):
        for mode in ('expired-read','expired-admission','conflicting-metadata','conflicting-selection','unread-details'):
            with self.subTest(mode=mode):
                self.session.crate.close()
                self.setUp()
                session = self.session
                native = self.artist_rotation_fixture(['a','b','c'],['d'])
                curator = Mock(enabled=True)
                curator.hints.return_value = ({'artist':native['e']['artist'],'title':native['e']['title']},)
                curator.pending_hints.return_value = False
                curator.related_artists.return_value = ()
                roller = RollingQueue(curator)
                clock = [100.]
                original_bound = session._bounded_candidates
                row = native['e']
                if mode=='expired-admission':
                    session.update(candidates=[track for track in session.state['candidates'] if track['id']!=row['id']])
                    session.positions[native['a']['id']] = {'position':2,'query':'Existing record'}
                candidates_before = tuple(track['id'] for track in session.state['candidates'])
                positions_before = dict(session.positions)

                def selected(*args, **kwargs):
                    if mode=='expired-read':
                        clock[0] = 104.15
                    metadata = {**row,'bpm':row['bpm']+1} if mode=='conflicting-metadata' else row
                    identifier = 'changed' if mode=='conflicting-selection' else row['engine']['selection_id']
                    return {'id':identifier,'artist':row['artist'],'metadata':metadata,
                            'detail_read_complete':mode!='unread-details'}

                def bound(records, **options):
                    result = original_bound(records,**options)
                    if mode=='expired-admission':
                        self.assertIn(row['id'],[track['id'] for track in result])
                        clock[0] = 104.15
                    return result

                with patch('hyphy_engine.rolling_queue.monotonic',side_effect=lambda:clock[0]):
                    roller.tick(session,28,tail_runway=28)
                    job = session.catalog_job
                    self.assertTrue(job.timed_artist_rotation)
                    self.assertIsNone(session.state['queuedUpdate'])
                    job.phase = 'read'
                    clock[0] = 103.95
                    client = Mock(catalog_step_budget=lambda _:nullcontext())
                    with (patch.object(session.catalog,'folder',return_value=session.folder),
                          patch.object(session.catalog,'selected',side_effect=selected),
                          patch.object(session,'send'),
                          patch.object(session,'remember_record') as archive,
                          patch.object(session,'_bounded_candidates',side_effect=bound) as trim):
                        session.service_catalog(client,28)
                    archive.assert_not_called()
                    self.assertEqual(trim.call_count,int(mode=='expired-admission'))
                    self.assertEqual(tuple(track['id'] for track in session.state['candidates']),candidates_before)
                    self.assertEqual(session.positions,positions_before)
                    self.assertNotIn(row['id'],job.seen)
                    self.assertEqual((job.matched,job.added,job.per_term),(0,0,0))
                    clock[0] = 104.15
                    roller.tick(session,28,tail_runway=28)
                    self.assertTrue(job.done)
                    receipt = session.state['catalogSearch']
                    self.assertEqual((receipt['matched'],receipt['added']),(0,0))
                    self.assertEqual(session.state['queuedUpdate']['rollingTrackId'],native['d']['id'])

    def test_timed_genre_artist_search_does_not_inherit_ordinary_only_authority(self):
        native = self.artist_rotation_fixture(['a','b','c'],['d'])
        session = self.session
        session.update(curatorOpeningGenres=['house'])
        state = {**session.state,'catalogFolder':session.folder}
        roller = RollingQueue(Mock(enabled=True))
        roller.timed_scope = timed_catalog_scope(state,session.folder)
        lead = {'artist':'Independent Artist','title':native['e']['title'],'genres':('house',)}
        self.assertTrue(roller.search(session,state,state['order'],'house',True,only_leads=(lead,)))
        job = session.catalog_job
        job.authorize()
        self.assertTrue(job.rolling_accepts(native['e']))
        self.assertFalse(job.rolling_accepts({**native['e'],'genre':'Rock'}))
        session.folder = {'id':locator_digest('new source root')}
        with self.assertRaises(BridgeError):
            job.authorize()

    def test_artist_only_subject_preserves_open_and_genre_only_directions(self):
        from hyphy_engine.rolling_queue import timed_direction_limit, TimedDirectionLimit

        native = [{'artist':'Forrest Frank','genre':'Christian Pop'},
                  {'artist':'The House Crew','genre':'House'},{'artist':'Jazz','genre':'Jazz'}]
        self.assertEqual(timed_direction_limit('Could you play music by The House Crew, and no one else, please?',[]),
                         TimedDirectionLimit('artist','the house crew'))
        self.assertEqual(timed_direction_limit('The House Crew only',native),TimedDirectionLimit('artist','the house crew'))
        self.assertEqual(timed_direction_limit('Play only Forrest Frank',native),TimedDirectionLimit('artist','forrest frank'))
        self.assertEqual(timed_direction_limit('Play only Forrest Frank',[]),TimedDirectionLimit('unresolved','forrest frank'))
        self.assertIsNone(timed_direction_limit('Play Forrest Frank',native))
        self.assertEqual(timed_direction_limit('Jazz only',native),TimedDirectionLimit('genre','jazz'))
        self.assertEqual(timed_direction_limit('House music only',native),TimedDirectionLimit('genre','house'))

    def test_genre_only_direction_keeps_distinct_automatic_catalog_supply(self):
        cases = (('Christian pop music only','Christian Pop'),('house music only','House'),('jazz only','Jazz'),
                 ('progressive house only','Progressive House'),('country only','Country'))
        for direction,genre in cases:
            with self.subTest(direction=direction):
                self.session.crate.close()
                self.setUp()
                rows = [{**track(key),'artist':artist,'genre':genre} for key,artist in (
                    ('a','Opening Artist'),('b','Tail Artist'),('c','Distinct Artist'),
                )]
                native = self.timed_set(['a','b'],rows=rows,seen=[],index=1)
                session = self.session
                session.update(agentDirection=direction)
                session.catalog_job = None
                curator = Mock(enabled=True)
                curator.related_artists.return_value = ()
                curator.hints.return_value = ({'artist':native['c']['artist'],'title':native['c']['title']},)
                roller = RollingQueue(curator)
                roller.tick(session,35,lookahead_seconds=28)
                job = session.catalog_job
                self.assertEqual(job.terms,[f"{native['c']['artist']} {native['c']['title']}"])
                self.assertEqual(roller.timed_limit.kind,'genre')
                self.assertFalse(job.rolling_accepts({**native['c'],'genre':'Deep House' if 'House' in genre else 'House'}))
                job.phase = 'read'
                self.read_timed_catalog_rows([native['c']])
                self.assertEqual(job.seen,{native['c']['id']})
                job.finish()

                roller.tick(session,35)
                self.assertEqual(session.state['queuedUpdate']['rollingTrackId'],native['c']['id'])
                self.assertEqual(session.state['queuedUpdate']['protectedIds'],[native[key]['id'] for key in ('a','b')])

    def test_bare_artist_limit_needs_a_native_witness_in_the_current_scope(self):
        for provenance in ('current','different folder','unseen'):
            with self.subTest(provenance=provenance):
                self.session.crate.close()
                self.setUp()
                rows = [{**track(key),'artist':artist,'genre':'Christian Pop'} for key,artist in (
                    ('a','Opening Artist'),('b','Tail Artist'),('c','Forrest Frank'),('d','Other Artist'),
                )]
                native = self.timed_set(['a','b'],rows=rows,seen=[] if provenance=='unseen' else ['c'],index=1)
                session = self.session
                session.update(agentDirection='Forrest Frank only')
                broad = session.catalog_job
                broad.timed_scope = timed_catalog_scope(session.snapshot(),session.folder)
                broad.rolling = True
                broad.done = False
                if provenance=='different folder':
                    next(row for row in session.state['candidates'] if row['id']==native['c']['id'])['engine']['folder_id'] = 'different'
                roller = RollingQueue()
                roller.tick(session,35)
                self.assertEqual(roller.timed_limit.subject,'forrest frank')
                self.assertEqual(roller.timed_limit.kind,'artist' if provenance=='current' else 'unresolved')
                self.assertTrue(broad.done)
                if provenance=='current':
                    self.assertEqual(session.state['queuedUpdate']['rollingTrackId'],native['c']['id'])
                else:
                    self.assertIsNone(session.state['queuedUpdate'])

    def test_unresolved_exclusive_subject_rejects_witnessed_unrelated_candidates(self):
        cases = (('Forrest Frank only','unresolved','Forrest Frank','Christian Pop'),
                 ('Play music from Forrest Frank only','artist','Forrest Frank','Christian Pop'),
                 ('Jazz music only','unresolved','Jazz Artist','Jazz'))
        for direction,initial,artist,genre in cases:
            with self.subTest(direction=direction):
                self.session.crate.close()
                self.setUp()
                rows = [{**track(key),'artist':name,'genre':'Christian Pop'} for key,name in (
                    ('a','Opening Artist'),('b','Tail Artist'),('c','Unrelated Artist'),
                )]
                native = self.timed_set(['a','b'],rows=rows,seen=['c'],index=1)
                session = self.session
                session.update(agentDirection=direction)
                session.catalog_job.timed_scope = timed_catalog_scope(session.snapshot(),session.folder)
                curator = Mock(enabled=True)
                roller = RollingQueue(curator)
                roller.tick(session,35,lookahead_seconds=30)
                self.assertIsNone(session.state['queuedUpdate'])
                self.assertEqual(roller.timed_limit.kind,initial)
                job = session.catalog_job
                self.assertIn(job.terms[0],('forrest frank','jazz music'))
                curator.hints.assert_not_called()
                curator.related_artists.assert_not_called()

                digest = locator_digest('new exact performer or genre recording')
                row = {**native['c'],'id':'virtualdj:'+digest,'title':'Exact Subject Track','artist':artist,
                       'genre':genre,'engine':{**native['c']['engine'],'selection_id':digest}}
                job.phase = 'read'
                self.read_timed_catalog_rows([native['c'],row])
                self.assertEqual(job.seen,{row['id']})
                self.assertIsNone(session.state['queuedUpdate'])
                job.finish()
                roller.tick(session,35,lookahead_seconds=30)
                self.assertEqual(roller.timed_limit.kind,'genre' if genre=='Jazz' else 'artist')
                self.assertEqual(session.state['queuedUpdate']['rollingTrackId'],row['id'])
                self.assertEqual(session.state['queuedUpdate']['protectedIds'],[native[key]['id'] for key in ('a','b')])

    def test_unresolved_explicit_performer_search_does_not_widen(self):
        native = self.timed_set(['a','b'],seen=['c'],index=1)
        session = self.session
        session.update(agentDirection='Play music by An Unresolved Artist only')
        session.catalog_job.timed_scope = timed_catalog_scope(session.snapshot(),session.folder)
        curator = Mock(enabled=True)
        roller = RollingQueue(curator)
        roller.tick(session,35,lookahead_seconds=30)
        job = session.catalog_job
        self.assertEqual(job.terms,['an unresolved artist'])
        curator.hints.assert_not_called()
        curator.related_artists.assert_not_called()
        self.assertIsNone(session.state['queuedUpdate'])
        job.phase = 'read'
        self.read_timed_catalog_rows([native['c']])
        self.assertEqual(job.seen,set())
        job.finish()

        roller.tick(session,35)
        self.assertIs(session.catalog_job,job)
        self.assertIsNone(session.state['queuedUpdate'])
        self.assertEqual(session.state['rollingQueue']['status'],'held')

    def test_explicit_artist_only_limits_both_final_lookup_and_automatic_admission(self):
        for direction in ('Play Forrest Frank and no one else','Forrest Frank only'):
            with self.subTest(direction=direction):
                roller,native,pending = self.related_fixture()
                session = self.session
                session.update(index=1,agentDirection=direction)
                pending['timedScope'] = timed_catalog_scope(session.snapshot(),session.folder)
                session.catalog_job = None
                curator = roller.hyphy_curator
                source = 'https://api.listenbrainz.org/1/lb-radio/artist/00000000-0000-0000-0000-000000000001'
                neighbor = RelatedArtist('for KING & COUNTRY','00000000-0000-0000-0000-000000000002',
                                         source,'Forrest Frank',datetime.now(timezone.utc))
                curator.related_artists.return_value = (neighbor,)
                curator.hints.return_value = ({'artist':neighbor.name,'title':native['e']['title']},)
                curator.related_artists.reset_mock()
                curator.hints.reset_mock()

                roller.tick(session,60,lookahead_seconds=34)
                job = session.catalog_job
                self.assertEqual(job.terms,['Forrest Frank'])
                self.assertFalse(job.related_prefetch)
                self.assertIs(session.state['queuedUpdate'],pending)
                curator.hints.assert_not_called()
                curator.related_artists.assert_not_called()

                job.phase = 'read'
                rows = [native[key] for key in ('e','c','d')]
                client = Mock(catalog_step_budget=lambda _:nullcontext())
                with (patch.object(session.catalog,'folder',return_value=session.folder),
                      patch.object(session.catalog,'selected',side_effect=[
                          {'id':row['id'],'artist':row['artist'],'metadata':row} for row in rows]),
                      patch.object(session,'send')):
                    for _ in rows:
                        session.service_catalog(client,60,lookahead_seconds=34)
                self.assertEqual(job.seen,{native['d']['id']})
                job.finish()

                session.update(order=pending['tracks'],queuedUpdate=None,index=2)
                session.background_job = None
                protected = [row['id'] for row in pending['tracks']]
                # Simulate an earlier exact catalog witness in this scope.
                # Discovery filtering alone must not admit it to the queue.
                roller.live_matches.add(native['e']['id'])
                roller.tick(session,30,lookahead_seconds=30)
                automatic = session.state['queuedUpdate']
                self.assertEqual(automatic['protectedIds'],protected)
                self.assertEqual(automatic['rollingTrackId'],native['d']['id'])

                session.update(queuedUpdate=None)
                roller.missed.add(native['d']['id'])
                roller.tick(session,30,lookahead_seconds=30)
                self.assertIsNone(session.state['queuedUpdate'])
                self.assertEqual(session.state['rollingQueue']['status'],'held')
                self.assertIs(session.catalog_job,job)  # The exact query did not widen under scarcity.

                for source in ('operator','planner'):
                    session.update(queuedUpdate=None,timedContinuation=[{**native['e'],'queueSource':source}],
                                   setPins=[native['e']['id']] if source=='planner' else [])
                    roller.tick(session,30,lookahead_seconds=30)
                    operator = session.state['queuedUpdate']
                    self.assertEqual([row['id'] for row in operator['tracks']], [*protected,native['e']['id']])
                    self.assertEqual(operator['sourceById'][native['e']['id']],'operator')
                    self.assertEqual([row['id'] for row in session.state['order']],protected)

    def test_final_tail_treats_shared_alternate_credits_as_one_supply_path(self):
        for collab in (True,False):
            with self.subTest(collaboration=collab):
                roller,native,pending = self.related_fixture()
                session = self.session
                session.update(index=1)
                source = 'https://api.listenbrainz.org/1/lb-radio/artist/00000000-0000-0000-0000-000000000001'
                neighbor = RelatedArtist('for KING & COUNTRY','00000000-0000-0000-0000-000000000002',
                                         source,'Forrest Frank',datetime.now(timezone.utc))
                roller.hyphy_curator.related_artists.return_value = (neighbor,)
                artists = ('Jervis Campbell', 'Rend Collective & Jervis Campbell' if collab else 'Rend Collective')
                rows = []
                for i,artist in enumerate(artists):
                    identity = locator_digest(f'alternate recording {i}')
                    rows.append({**native['d'],'id':'virtualdj:'+identity,'title':f'Alternate {i}','artist':artist,
                                 'engine':{**native['d']['engine'],'selection_id':identity}})
                session.update(candidates=[*session.state['candidates'],*rows])
                roller.live_matches.update(row['id'] for row in rows)
                previous = session.catalog_job
                roller.tick(session,30,lookahead_seconds=30)
                if collab:
                    self.assertIs(session.catalog_job.related_prefetch,neighbor)
                else:
                    self.assertIs(session.catalog_job,previous)
                self.assertIs(session.state['queuedUpdate'],pending)

    def test_related_prefetch_broadens_exact_timed_supply_and_keeps_measured_fallback(self):
        for reject_new_route in (False,True):
            with self.subTest(reject_new_route=reject_new_route):
                roller,native,pending = self.related_fixture()
                session = self.session
                roller.tick(session,30,lookahead_seconds=25)
                job = session.catalog_job
                self.assertEqual(job.terms,['for KING & COUNTRY'])
                job.phase='read'
                native_bad = {**native['e'],'id':'virtualdj:'+locator_digest('wrong locator')}
                rows = [native['x'],native['y'],native_bad,native['e']]
                step_limits = []

                @contextmanager
                def budget(seconds):
                    step_limits.append(seconds)
                    yield

                client = Mock(catalog_step_budget=budget)
                with (patch.object(session.catalog,'folder',return_value=session.folder),
                      patch.object(session.catalog,'selected',side_effect=[
                          {'id':row['id'],'artist':row['artist'],'metadata':row} for row in rows]),
                      patch.object(session.crate,'upsert') as archive,
                      patch.object(session,'send') as send):
                    for _ in rows:
                        session.service_catalog(client,35,lookahead_seconds=20.5)
                    self.assertEqual(job.seen,{native['e']['id']})
                    self.assertEqual(step_limits,[.5]*4)
                    self.assertTrue(all(command.args[1].startswith('browser_') for command in send.call_args_list))
                    archive.assert_not_called()
                    self.assertEqual(session.positions[native['e']['id']]['query'],'for KING & COUNTRY')
                self.assertIs(session.state['queuedUpdate'],pending)
                session.update(order=pending['tracks'],queuedUpdate=None,index=1)
                session.background_job=None
                job.done=True
                roller.live_matches.add(native['d']['id'])
                actual = session.revise_queue
                attempted = []

                def stage(ids, **kwargs):
                    attempted.append(ids[-1])
                    if ids[-1]==native['e']['id'] and reject_new_route:
                        raise ValueError('The measured route did not accept this tempo.')
                    return actual(ids,**kwargs)

                with patch.object(session,'revise_queue',side_effect=stage):
                    roller.tick(session,20)
                staged = session.state['queuedUpdate']
                expected = native['d' if reject_new_route else 'e']
                self.assertEqual(attempted,[native['e']['id'],native['d']['id']] if reject_new_route else [native['e']['id']])
                self.assertEqual(staged['rollingTrackId'],expected['id'])
                self.assertEqual(staged['protectedIds'],[row['id'] for row in pending['tracks']])
                evidence = next(event['musicEvidence'] for event in reversed(session.state['events']) if 'musicEvidence' in event)
                self.assertEqual(evidence['adjacentCreditOverlap'],['forrest frank'] if reject_new_route else [])
                self.assertEqual('relatedArtistSupply' in evidence,not reject_new_route)

    def test_related_prefetch_reserves_the_measured_window_and_releases_on_lost_ownership(self):
        for scenario in ('reserve','command','redirect','artist-owner','folder','decoder','ready','expired',
                         'operator-search','late-read'):
            with self.subTest(scenario=scenario):
                roller,_,pending = self.related_fixture()
                session = self.session
                if scenario=='artist-owner':session.update(curatorOpeningArtist='Forrest Frank')
                roller.tick(session,30,lookahead_seconds=25)
                job = session.catalog_job
                self.assertTrue(job.related_prefetch)
                remaining = 20 if scenario=='reserve' else 30
                if scenario=='command':session.state['copilot']['command']={'status':'pending'}
                if scenario=='redirect':session.update(agentDirection='switch to House')
                if scenario=='artist-owner':session.update(curatorOpeningArtist=None)
                if scenario=='folder':session.folder={'id':locator_digest('other folder')}
                if scenario=='decoder':session.background_job.navigation_idle.return_value=False
                if scenario=='ready':pending['status']='ready'
                if scenario=='expired':job.deadline=job.clock()
                if scenario=='operator-search':session.discover_more('Explicit operator term')
                client = Mock(catalog_step_budget=lambda _seconds:nullcontext())
                with patch.object(job,'step',side_effect=BridgeDeadlineReached('Late read')) as step:
                    session.service_catalog(client,100,lookahead_seconds=remaining)
                    if scenario=='late-read':step.assert_called_once_with(client)
                    else:step.assert_not_called()
                self.assertTrue(job.done)
                self.assertIs(session.state['queuedUpdate'],pending)
                self.assertFalse(job.seen)

    def test_related_match_never_inherits_a_stale_candidate_or_changes_run_scope(self):
        for change in ('before-read','after-read','new-run'):
            with self.subTest(change=change):
                roller,native,pending = self.related_fixture()
                session = self.session
                roller.tick(session,30,lookahead_seconds=25)
                job = session.catalog_job
                job.phase='read'
                row = {**native['e']}
                track_id=row['id']
                existing = next(item for item in session.state['candidates'] if item['id']==track_id)
                if change=='before-read':
                    existing['artist']='Unrelated stale artist'
                    session.positions[track_id]={'query':'prior working locator','position':4}
                client=Mock(catalog_step_budget=lambda _seconds:nullcontext())
                read={'id':track_id,'artist':row['artist'],'metadata':row}
                with (patch.object(session.catalog,'folder',return_value=session.folder),
                      patch.object(session.catalog,'selected',return_value=read),
                      patch.object(session,'send')):
                    session.service_catalog(client,30,lookahead_seconds=25)
                self.assertIn(track_id,job.seen)  # Exact native row was visible.
                if change=='before-read':
                    self.assertNotIn(track_id,job.related_witnesses)
                    self.assertEqual(session.positions[track_id],{'query':'prior working locator','position':4})
                if change=='after-read':
                    self.assertIn(track_id,job.related_witnesses)
                    existing['genre']='Gospel'
                    existing['artist']='Unrelated stale artist'
                roller.tick(session,20)  # Import only valid proof for the current root.
                session.update(order=pending['tracks'],queuedUpdate=None,index=1)
                session.background_job=None
                job.done=True
                if change=='new-run':
                    session.update(id='different-root',startedAt=2)
                    current = CatalogSearch(session,['Exact fallback'],'','',40,300)
                    current.timed_scope = timed_catalog_scope(session.snapshot(),session.folder)
                    current.seen = {native['d']['id']}
                    current.done=True
                    session.catalog_job=current
                else:
                    roller.live_matches.add(native['d']['id'])
                roller.tick(session,20)
                self.assertEqual(session.state['queuedUpdate']['rollingTrackId'],native['d']['id'])
                self.assertEqual(session.state['queuedUpdate']['protectedIds'],[r['id'] for r in pending['tracks']])
                evidence=next(event for event in reversed(session.state['events']) if 'musicEvidence' in event)
                self.assertNotIn('relatedArtistSupply',evidence['musicEvidence'])

    def test_conflicting_related_rows_do_not_fill_prefetch_quota_or_replay(self):
        roller,native,pending = self.related_fixture()
        session = self.session
        roller.tick(session,30,lookahead_seconds=25)
        job = session.catalog_job
        job.phase='read'
        conflicted = [{**native[key],'artist':'for KING & COUNTRY','genre':'Christian Pop'} for key in ('x','y')]
        another_id = locator_digest('another exact related candidate')
        another = {**native['e'],'title':'Another Song','id':'virtualdj:'+another_id,
                   'engine':{**native['e']['engine'],'selection_id':another_id}}
        rows = [conflicted[0],conflicted[0],conflicted[1],native['e'],another]
        client=Mock(catalog_step_budget=lambda _seconds:nullcontext())
        with (patch.object(session.catalog,'folder',return_value=session.folder),
              patch.object(session.catalog,'selected',side_effect=[
                  {'id':row['id'],'artist':row['artist'],'metadata':row} for row in rows]),
              patch.object(session,'send') as send):
            for _ in rows[:-1]:
                session.service_catalog(client,30,lookahead_seconds=25)
                self.assertFalse(job.done)
            progress=session.state['catalogSearch']
            self.assertEqual((progress['examined'],progress['relatedConflicts'],job.matched,job.per_term),(4,2,1,1))
            self.assertEqual(progress['foundIds'],[native['e']['id']])
            self.assertEqual(job.seen,{native[key]['id'] for key in ('x','y','e')})
            session.service_catalog(client,30,lookahead_seconds=25)
            self.assertEqual(send.call_count,4)
        self.assertTrue(job.done)
        self.assertIs(session.state['queuedUpdate'],pending)
        outcome=session.state['catalogSearch']
        self.assertEqual((outcome['matched'],outcome['relatedConflicts']),(2,2))
        self.assertCountEqual(outcome['foundIds'],[native['e']['id'],another['id']])

    def test_no_related_graph_or_start_reserve_preserves_timed_catalog_fallback(self):
        for relations, runway in ((False,25),(True,24)):
            with self.subTest(relations=relations,runway=runway):
                roller,native,pending = self.related_fixture(relations=relations)
                session = self.session
                roller.tick(session,30,lookahead_seconds=runway)
                job = session.catalog_job
                self.assertFalse(job.related_prefetch)
                self.assertEqual(job.terms,['Forrest Frank & The Figs'])
                self.assertIs(session.state['queuedUpdate'],pending)
                self.assertEqual(pending['rollingTrackId'],native['c']['id'])

    def test_related_row_rechecks_direction_after_an_exact_native_read(self):
        roller,native,pending = self.related_fixture()
        session = self.session
        roller.tick(session,30,lookahead_seconds=25)
        job = session.catalog_job
        job.phase='read'
        client=Mock(catalog_step_budget=lambda _seconds:nullcontext())

        def read(*_):
            session.update(agentDirection='switch to House')
            row = native['e']
            return {'id':row['id'],'artist':row['artist'],'metadata':row}

        with (patch.object(session.catalog,'folder',return_value=session.folder),
              patch.object(session.catalog,'selected',side_effect=read),
              patch.object(session,'keep_catalog_candidate') as add,
              patch.object(session,'send') as send):
            session.service_catalog(client,35,lookahead_seconds=30)
            add.assert_not_called()
            send.assert_not_called()
        self.assertTrue(job.done)
        self.assertFalse(job.seen)
        self.assertIs(session.state['queuedUpdate'],pending)

    def test_timed_christian_search_prepares_first_scoped_match_and_reserves_decoder_time(self):
        rows = [{**track('a',bpm=120),'genre':'Christian','title':'UP!','artist':'Forrest Frank'},
                {**track('b',bpm=120),'genre':'Christian & Gospel','title':'joy.','artist':'Forrest Frank'},
                {**track('c',bpm=120.43598),'genre':'Christian Pop','title':'Praise Adonai','artist':'Paul Baloche'},
                {**track('d',bpm=120),'genre':'Deep House','title':'Decoy','artist':'Forrest Frank'}]
        native = self.timed_set(['a','b'],rows=rows,seen=[])
        session = self.session
        session.update(entryCadence=[30],executionPlan={'id':'measured','applied':True,'targetBpm':120})
        roller = RollingQueue()
        with patch('hyphy_engine.rolling_queue.DISCOVERY.hints') as public:
            roller.tick(session,32)
            public.assert_not_called()
        job = session.catalog_job
        self.assertEqual(job.terms,['Forrest Frank'])
        self.assertFalse(job.done)
        job.clock = lambda: 3
        with (patch.object(session.catalog,'folder',return_value=session.folder),
              patch.object(session.catalog,'selected',side_effect=[
                  {'id':native[key]['id'],'artist':native[key]['artist'],'metadata':native[key]} for key in ('d','c')]),
              patch.object(session,'send') as send):
            job.phase='read'
            session.service_catalog(None,29)
            self.assertFalse(job.seen)
            roller.tick(session,29)
            self.assertIsNone(session.snapshot()['queuedUpdate'])
            session.service_catalog(None,28)
            self.assertEqual(job.seen,{native['c']['id']})
            roller.tick(session,28)
            pending = session.state['queuedUpdate']
            self.assertEqual(pending['rollingTrackId'],native['c']['id'])
            self.assertEqual(pending['protectedIds'],[native[key]['id'] for key in ('a','b')])
            self.assertEqual(session.snapshot()['rollingQueue']['next'],'Praise Adonai')
            sends = send.call_count
            session.service_catalog(None,28)
            self.assertEqual(send.call_count,sends)
            self.assertFalse(job.done)
            pending['status']='analyzing'
            session.background_job=Mock()
            session.background_job.navigation_idle.return_value=False
            with patch.object(job,'step') as step:
                session.service_catalog(None,25)
                step.assert_not_called()
                session.background_job.navigation_idle.return_value=True
                session.service_catalog(None,17.5)
                step.assert_not_called()
                session.service_catalog(None,24)
                step.assert_called_once()

    def test_timed_refill_retires_old_scope_and_does_not_browse_unknown_as_house(self):
        rows = [{**row,'genre':'Unknown'} for row in self.tracks]
        self.timed_set(['a','b'],rows=rows,seen=['c'])
        session = self.session
        roller = RollingQueue()
        old_scope = session.catalog_job.timed_scope
        session.update(agentDirection='Different unresolved direction')
        with (patch('hyphy_engine.rolling_queue.DISCOVERY.hints') as public,
              patch.object(session,'discover_more') as discover):
            roller.tick(session,30)
            discover.assert_not_called()
            public.assert_not_called()
        self.assertNotEqual(roller.timed_scope,old_scope)
        self.assertFalse(roller.live_matches)
        self.assertIsNone(session.snapshot()['queuedUpdate'])
        self.assertEqual(session.snapshot()['rollingQueue']['reason'],'no-verified-style-or-catalog')

    def test_timed_catalog_releases_stale_request_even_below_playback_reserve(self):
        self.timed_set(['a','b'],seen=[])
        session = self.session
        roller = RollingQueue()
        roller.tick(session,30)
        job = session.catalog_job
        self.assertIsNotNone(job.authorize)
        self.assertFalse(job.done)
        session.folder = {'id':locator_digest('new catalog source')}
        with patch.object(job,'step') as step:
            session.service_catalog(None,5)
            step.assert_not_called()
        self.assertTrue(job.done)
        self.assertIn('request changed',session.snapshot()['catalogSearch']['message'])
        session.discover_more('Operator lookup')
        self.assertEqual(session.catalog_job.terms,['Operator lookup'])
        self.assertIsNone(session.catalog_job.timed_scope)

    def test_timed_refill_uses_explicit_new_genre_instead_of_the_old_tail(self):
        rows = [{**row,'genre':'Tech House' if row['id']=='d' else 'House'} for row in self.tracks]
        native = self.timed_set(['a','b'],rows=rows,seen=['c'])
        session = self.session
        session.update(agentDirection='Switch to Tech House next')
        session.catalog_job.timed_scope = timed_catalog_scope(session.snapshot(),session.folder)
        roller = RollingQueue()
        with patch('hyphy_engine.rolling_queue.DISCOVERY.hints',return_value=[]):
            roller.tick(session,30)
            self.assertIsNone(session.snapshot()['queuedUpdate'])
            self.assertEqual(session.catalog_job.terms,['tech house'])
            job = session.catalog_job
            job.seen.update(native[key]['id'] for key in ('c','d'))
            roller.tick(session,30)
        self.assertEqual(session.snapshot()['queuedUpdate']['rollingTrackId'],native['d']['id'])
        self.assertEqual([row['id'] for row in session.snapshot()['order']], [native[key]['id'] for key in ('a','b')])

    def test_timed_refill_retires_stale_automatic_draft_before_any_spare_work(self):
        native = self.timed_set(['a','b'],seen=['c'])
        session = self.session
        roller = RollingQueue()
        roller.tick(session,24)
        original = session.snapshot()
        session.update(agentDirection='Switch to Tech House next',setPins=[native['c']['id']])
        with patch('hyphy_engine.vdj_session.BackgroundAnalysis') as create:
            session.service_background(None,23)
            create.assert_not_called()
        self.assertIsNone(session.snapshot()['queuedUpdate'])
        self.assertEqual(session.snapshot()['order'],original['order'])
        self.assertEqual(session.snapshot()['setPins'],[native['c']['id']])
        self.assertEqual(session.snapshot()['backgroundAnalysis']['status'],'cancelled')

    def test_timed_refill_rechecks_authority_during_preparation_and_drains_exact_spare(self):
        native = self.timed_set(['a','b'],seen=['c'])
        session = self.session
        roller = RollingQueue()
        roller.tick(session,24)
        pending = session.snapshot()['queuedUpdate']
        job = Mock(revision=pending['id'],done=False,result=[],cache={})
        native_send = Mock()

        def step(*_):
            session.folder = {'id':locator_digest('new source during spare preflight')}
            job.authorize()
            native_send()

        job.step.side_effect=step
        with patch('hyphy_engine.vdj_session.BackgroundAnalysis',return_value=job):
            session.service_background(None,23)
        native_send.assert_not_called()
        self.assertIs(session.background_job,job)
        self.assertIsNone(session.snapshot()['queuedUpdate'])
        session.service_background(None,5)
        job.close.assert_not_called()
        session.service_background(None,23)
        job.close.assert_called_once_with(None)
        self.assertIsNone(session.background_job)
        self.assertEqual([row['id'] for row in session.snapshot()['order']], [native[key]['id'] for key in ('a','b')])

    def test_stale_timed_ready_revision_cannot_commit_and_operator_revision_can(self):
        native = self.timed_set(['a','b'],seen=['c'])
        session = self.session
        roller = RollingQueue()
        roller.tick(session,24)
        prepared = {'analysis': {}, 'executionPlan': {'id':'verified-plan','transitions':[]}}
        session.state['queuedUpdate'].update(status='ready',prepared=prepared)
        session.update(agentDirection='tech house')
        self.assertIsNone(session.adopt_queue(0))
        self.assertEqual([row['id'] for row in session.snapshot()['order']], [native[key]['id'] for key in ('a','b')])
        session.revise_queue([native[key]['id'] for key in ('a','b','c')],source='operator')
        self.assertNotIn('timedScope',session.state['queuedUpdate'])
        session.state['queuedUpdate'].update(status='ready',prepared=prepared)
        with patch.object(session,'verify_analysis_receipts'):
            order,_ = session.adopt_queue(0)
        self.assertEqual([row['id'] for row in order], [native[key]['id'] for key in ('a','b','c')])

    def test_timed_refill_retries_search_terms_in_a_new_catalog_scope(self):
        self.timed_set(['a','b'],seen=[])
        session = self.session
        roller = RollingQueue()
        with patch('hyphy_engine.rolling_queue.DISCOVERY.hints',return_value=[]):
            roller.tick(session,30)
            original = session.catalog_job
            original.done = True
            roller.tick(session,30)
            self.assertNotEqual(original.terms,session.catalog_job.terms)
            session.folder = {'id':locator_digest('new timed catalog source')}
            roller.tick(session,30)
        self.assertEqual(session.catalog_job.terms,original.terms)
        self.assertNotEqual(session.catalog_job.timed_scope,original.timed_scope)

    def test_timed_catalog_resumes_by_reopening_the_term_after_spare_owns_cursor(self):
        native = self.timed_set(['a','b'],seen=[])
        session = self.session
        RollingQueue().tick(session,30)
        job = session.catalog_job
        job.phase='read';job.folder=session.folder;job.deadline=60;job.clock=lambda:3
        job.seen={native['c']['id']};job.examined=2;job.per_term=1
        session.background_job = Mock()
        session.background_job.navigation_idle.return_value = False
        session.service_catalog(None,25)
        self.assertEqual(job.phase,'begin')
        session.background_job.navigation_idle.return_value = True
        with (patch.object(session.catalog,'folder',return_value=session.folder),
              patch.object(session.catalog,'search') as restart,
              patch.object(session.catalog,'selected') as read):
            session.service_catalog(None,25)
        restart.assert_called_once()
        read.assert_not_called()
        self.assertEqual(job.seen,{native['c']['id']})
        self.assertEqual((job.deadline,job.examined,job.per_term),(60,2,1))

    def test_timed_queue_replaces_exact_failed_scan_in_parallel_batch(self):
        native = self.timed_set(['a','b'])
        roller=RollingQueue()
        roller.tick(self.session,35)
        pending=self.session.state['queuedUpdate']
        good,miss=pending['rollingTrackIds']
        pending.update(status='blocked',analysisMissId=miss,error='Exact recording grid did not settle')
        roller.tick(self.session,35)
        replacement=self.session.state['queuedUpdate']
        ids=[track['id'] for track in replacement['tracks']]
        self.assertEqual(ids[:2],[native[key]['id'] for key in ('a','b')])
        self.assertIn(good,ids)
        self.assertNotIn(miss,ids)
        self.assertNotIn('analysisMissId',replacement)

    def test_timed_queue_prepares_explicit_opening_tail_in_order(self):
        native = self.timed_set(['a','b'],seen=[])
        self.session.update(timedContinuation=[{**native[key],'queueSource':'operator'} for key in ('x','d')])
        RollingQueue().tick(self.session, 20)
        state = self.session.snapshot()
        self.assertEqual([row['id'] for row in state['queuedUpdate']['tracks']], [native[key]['id'] for key in ('a','b','x')])
        self.assertEqual([row['id'] for row in state['timedContinuation']], [native['d']['id']])

    def test_timed_queue_commits_the_measured_prefix_and_keeps_its_preparation_owner(self):
        native = self.timed_set(['a','b'])
        original = self.session.snapshot()['order']
        roller = RollingQueue()
        roller.tick(self.session, 30)
        queued = self.session.state['queuedUpdate']
        first, second = queued['tracks'][-2:]
        queued['status'] = 'analyzing'
        job = Mock(revision=queued['id'], result=[first])
        self.session.background_job = job
        prepared = {'analysis': {}, 'executionPlan': {'id':'verified-plan','transitions':[]}}
        with patch.object(self.session, 'fit_background_tracks', return_value=(original+[first], prepared)), \
                patch('hyphy_engine.cue_planner.verify_receipts'):
            self.session.publish_prepared_prefix(job)
            order, plan = self.session.adopt_queue(0)
        self.assertEqual([t['id'] for t in order], [native['a']['id'],native['b']['id'],first['id']])
        self.assertTrue(plan['applied'])
        self.assertIs(self.session.background_job, job)
        pending = self.session.state['queuedUpdate']
        self.assertEqual(pending['id'], queued['id'])
        self.assertEqual(pending['status'], 'analyzing')
        self.assertEqual(pending['tracks'][-1]['id'], second['id'])
        self.assertEqual(pending['rollingTrackId'], second['id'])
        self.assertNotIn('rollingTrackIds', pending)
        job.done = True
        job.error = None
        job.result = [first, second]
        job.cache = {}
        job.snapshot.return_value = {'message':'Both tracks have measured cues.'}
        failure = tempo_planner.TempoRouteError(second,'No protected tempo route')
        with patch.object(self.session,'fit_background_tracks',side_effect=failure):
            self.session.service_background(Mock(), 24)
        self.assertEqual(self.session.state['queuedUpdate']['measuredFitMissId'], second['id'])
        self.assertEqual([track['id'] for track in self.session.state['order']], [native['a']['id'],native['b']['id'],first['id']])

    def test_agent_requests_insertion_and_executor_stages_existing_order(self):
        self.session.update(index=0, active=True, phase='playing',
                            executionPlan={'id':'plan','applied':True,'targetBpm':125})
        agent = dj_agent.DJAgent(self.session, evaluator=Mock(return_value=(
            {**decision(), 'trackInsertion': {'trackId':'x'}}, {})))
        agent.message('Please fit X into this set', message_id='insert', approved=True)
        settled(agent)
        state = self.session.snapshot()
        self.assertEqual([row['id'] for row in state['order']], ['a','b','c','d'])
        self.assertEqual([row['id'] for row in state['queuedUpdate']['tracks']], ['a','b','c','x','d'])
        self.assertEqual(state['queuedUpdate']['status'], 'needs-analysis')
        self.assertEqual(state['queuedUpdate']['protectedIds'], ['a','b'])

    def test_fresh_start_rotates_recent_openers_and_starts_new_order(self):
        old_session = self.session.snapshot()['id']
        played = []
        self.session.start = Mock(side_effect=lambda **_: played.append([t['id'] for t in self.session.snapshot()['order']]))
        agent = dj_agent.DJAgent(self.session, evaluator=Mock(return_value=(decision(['a','b','c','d']), {})))
        agent.message('Start a fresh queue', message_id='fresh', approved=True)
        settled(agent)
        self.assertNotEqual(self.session.snapshot()['id'], old_session)
        agent.tick(force=True)
        self.assertEqual(played, [['c','d','a','b']])
        self.assertEqual(agent.evaluator.call_args.args[0]['music']['recentOpeningIds'], ['a','b'])

    def test_fresh_start_requires_approval_and_preserves_playing_session(self):
        agent = dj_agent.DJAgent(self.session, evaluator=Mock())
        session_id = self.session.snapshot()['id']
        with self.assertRaisesRegex(ValueError, 'Approve'):
            agent.message('Start a fresh queue', message_id='fresh')
        self.session.update(active=True, phase='playing', index=0)
        with self.assertRaisesRegex(ValueError, 'Pause playback'):
            agent.message('Start a fresh queue', message_id='fresh', approved=True)
        self.assertEqual(self.session.snapshot()['id'], session_id)
        agent.evaluator.assert_not_called()

    def test_idle_voice_play_builds_new_queue_without_replenishing_talk_budget(self):
        from hyphy_engine import playback_requests
        old=self.session.snapshot()['id']
        self.session.start=Mock()
        provider=Mock(return_value=({**decision(['c','d']), 'reply':'Opening pair selected.'}, {}))
        agent=dj_agent.DJAgent(self.session, evaluator=provider)
        agent.enable(True,seconds=120,requests=6)
        self.session.discover_more=Mock(side_effect=lambda _, **kwargs: self.session.update(
            phase='discovering',catalogSearch={'status':'searching'}))
        deadline=agent.deadline
        result=agent.message('Play Daft Punk',source='voice',message_id='voice-fresh',approved=True)
        self.session.discover_more.assert_called_once_with(
            'daft punk',opening_nonce=agent.playback_request['fastOpeningNonce'],search_services=True,
            opening_match=True,authorize=ANY,opening_pick=ANY)
        self.assertEqual(result['status'],'searching')
        provider.assert_not_called()
        self.session.update(phase='catalog-ready',catalogSearch={'status':'complete','matched':2})
        agent.tick(force=True)
        settled(agent)
        provider.assert_called_once()
        self.assertEqual(provider.call_args.args[0]['reason'],'choose from catalog results')
        self.assertNotEqual(self.session.snapshot()['id'],old)
        self.assertEqual(agent.state['messages'][0]['queueMode'],'fresh-start')
        self.assertTrue(agent.playback_request['freshQueue'])
        self.assertEqual(agent.deadline,deadline)
        self.assertLessEqual(agent.remaining,6)
        self.assertFalse(playback_requests.fresh_voice_request('Play the current queue',self.session.snapshot()))
        self.assertFalse(playback_requests.fresh_voice_request('Play Daft Punk',{'telemetry':{'decks':[{'playing':True}]}}))

    def test_runway_uses_fresh_clock_and_verified_cues(self):
        state = self.session.snapshot()
        state.update(index=0, active=True, phase='playing', timing={'mixAtBeat':32},
                     executionPlan={'applied':True,'targetBpm':120,'selections':[
                        {'trackId':row['id'],'entryBeat':0,'exitBeat':32,'replayVerified':True}
                        for row in state['order']
                     ]}, telemetry={'sampledAt':100,'decks':[
                        {'id':'a','playing':True,'beatPosition':12,'bpm':120}
                     ]})
        self.assertEqual(queue_planning.runway(state, 101), 57)
        self.assertIsNone(queue_planning.runway(state, 104))
        state['executionPlan']['selections'][1]['replayVerified'] = False
        self.assertIsNone(queue_planning.runway(state, 101))

    def test_voice_artist_start_rolls_the_queue_unless_the_request_is_finite(self):
        agent=dj_agent.DJAgent(self.session, evaluator=Mock())
        self.session.start=Mock()
        state=self.session.snapshot()
        request={'status':'preparing','source':'voice','sessionId':state['id'],
                 'revision':agent.state['revision'],'orderIds':[t['id'] for t in state['order']],
                 'expiresAt':agent.clock()+60,'fastOpeningQuery':'daft punk'}
        for scope in ('ongoing',None,'finite'):
            with self.subTest(scope=scope):
                agent.playback_request={**request,'scope':scope}
                self.session.start.reset_mock()
                self.assertTrue(agent.advance_playback())
                self.assertEqual(self.session.start.call_args.kwargs.get('rolling_queue',False),scope!='finite')
        agent.playback_request={**request,'scope':'ongoing','intent':'Play only Daft Punk'}
        self.assertTrue(agent.advance_playback())
        self.assertFalse(self.session.start.call_args.kwargs['opening_variety'])

    def test_voice_title_by_artist_starts_that_recording_with_a_distinct_followup(self):
        self.session.start=Mock()
        self.session.discover_more=Mock(side_effect=lambda _, **kwargs:self.session.update(
            phase='discovering',catalogSearch={'status':'searching'}))
        evaluator=Mock(side_effect=AssertionError('Exact live matches should start without a planning call'))
        agent=dj_agent.DJAgent(self.session,evaluator=evaluator)
        agent.enable(True,seconds=120,requests=5)
        agent.message('Play Around the World by Daft Punk',source='voice',message_id='title-by-artist',approved=True)
        search='around the world by daft punk; daft punk'
        nonce=agent.playback_request['fastOpeningNonce']
        self.session.discover_more.assert_called_once_with(search,opening_nonce=nonce,search_services=True,opening_match=True,authorize=ANY)
        candidates=[{**track('cover'),'title':'Around the World','artist':'Cover Artist'},
                    {**track('requested'),'title':'Around the World','artist':'Daft Punk'},
                    {**track('remix',bpm=125.2),'title':'Around the World','artist':'Daft Punk'},
                    {**track('next',bpm=126),'title':'Digital Love','artist':'Daft Punk'}]
        self.session.update(candidates=candidates,phase='catalog-ready',catalogSearch={
            'status':'complete','query':search,'openingNonce':nonce,'foundIds':[item['id'] for item in candidates]})
        agent.tick(force=True)
        self.assertEqual([item['id'] for item in self.session.snapshot()['order']],['requested','next'])
        self.assertEqual(agent.playback_request['scope'],'finite')
        self.session.start.assert_called_once_with(initialize_mixer=True,immediate=True,
                                                  startup_id=agent.playback_request['startupId'])
        evaluator.assert_not_called()

    def test_next_track_prefers_a_verified_cue_between_key_matches(self):
        rows = [track('out'), track('close'), track('ready', bpm=126)]
        book = Lookups({'executionPlan':{'selections':[{'trackId':'ready','replayVerified':True}]}}, rows)
        request = {'afterId':'out','limit':2}
        result = book.suggest(request)
        baseline = book.suggest(request, prefer_prepared=False)
        self.assertEqual([row['id'] for row in result['matches']], ['ready','close'])
        self.assertEqual([row['id'] for row in baseline['matches']], ['close','ready'])

    def test_live_deadline_prevents_dispatch(self):
        times = iter([0, 41])
        with patch.object(dj_agent.ai_mix, 'api_key', return_value='fixture'), \
             patch.object(dj_agent, 'provider_call') as send, \
             patch.object(dj_agent, 'planning_request', return_value=(b'final', {})):
            with self.assertRaises(dj_agent.PlanningDeadline):
                dj_agent.evaluate({}, clock=lambda: next(times), time_budget=40)
        send.assert_not_called()

    def test_configured_model_cannot_exceed_existing_approval(self):
        env = {'HYPHY_ENGINE_PLANNER_MODEL':'fixture-model',
               'HYPHY_ENGINE_PLANNER_INPUT_USD_PER_MILLION':'0.25',
               'HYPHY_ENGINE_PLANNER_OUTPUT_USD_PER_MILLION':'5'}
        with patch.dict('os.environ',env), patch.object(dj_agent.ai_mix,'api_key',return_value='fixture'), \
             patch.object(dj_agent,'provider_call') as provider:
            with self.assertRaisesRegex(ValueError,'pricing needs verification'):
                dj_agent.evaluate({'typedTurn':True})
        provider.assert_not_called()

    def test_profile_scoped_track_preference_appears_in_planning_and_can_be_cleared(self):
        evaluator = Mock(return_value=(decision(), {}))
        agent = dj_agent.DJAgent(self.session, evaluator=evaluator)
        agent.profile_context = lambda: {'id':'resident'}
        agent.record_track_feedback('x', 'avoid', 'Save that for the late set')
        agent.message('Recheck this queue', message_id='first', approved=True)
        settled(agent)
        row = next(row for row in evaluator.call_args.args[0]['music']['catalog'] if row['id']=='x')
        self.assertEqual(row['operatorPreference'], 'avoid')
        agent.profile_context = lambda: {'id':'guest'}
        agent.message('Recheck this queue', message_id='second', approved=True)
        settled(agent)
        row = next(row for row in evaluator.call_args.args[0]['music']['catalog'] if row['id']=='x')
        self.assertNotIn('operatorPreference', row)
        agent.profile_context = lambda: {'id':'resident'}
        self.assertEqual(agent.record_track_feedback('x', 'clear')['trackFeedback'], [])

    def test_fresh_start_keeps_the_operator_opening_choice_after_clarification(self):
        self.session.start = Mock()
        clarify = {**decision(), 'sessionScope':{'mode':'clarify','message':'Which opening track?'}}
        selected = {**decision(['a','b','c','d']), 'sessionScope':{'mode':'finite','message':'Opening with A.'}}
        agent = dj_agent.DJAgent(self.session, evaluator=Mock(side_effect=[(clarify,{}),(selected,{})]))
        agent.message('Start a fresh queue', message_id='fresh', approved=True)
        settled(agent)
        self.assertEqual(agent.playback_request['status'], 'clarifying')
        agent.message('Open with A', message_id='opener', approved=True)
        settled(agent)
        agent.tick(force=True)
        self.assertEqual([row['id'] for row in self.session.snapshot()['order']], ['a','b','c','d'])
        self.session.start.assert_called_once()
