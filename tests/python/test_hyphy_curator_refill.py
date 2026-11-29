"""Preserve queue ownership across asynchronous discovery hints."""

from datetime import datetime, timedelta, timezone
from importlib.util import find_spec
from threading import Event
import unittest
from unittest.mock import Mock, patch

from hyphy_engine.catalog import RankedRecording
from hyphy_engine.hyphy_curator_refill import (
    HyphyCuratorRefill, PlaybackConstraints, SearchMemory, exact_playback_constraints, propose,
)
from hyphy_engine.native_sources import linked_apple_recording
from hyphy_engine.vdj_catalog import VirtualDJCatalog
from hyphy_engine.rolling_queue import RollingQueue, discovery_style


def exact_track(key, artist, provider, provider_id, folder='active'):
    return {'id': 'virtualdj:' + key * 64, 'artist': artist, 'title': key, 'genre': 'house', 'bpm': 124,
            'catalog': {'provider': provider, 'track_id': provider_id},
            'engine': {'selection_id': key * 64, 'folder_id': folder}}


class HyphyCuratorRefillTests(unittest.TestCase):
    def test_current_flag_takes_precedence_over_previous_setting(self):
        for flags, expected in [
            ({}, False),
            ({"AFTERHOURS_ALGORHYTHM": "1"}, True),
            ({"HYPHY_ENGINE_HYPHY_CURATOR": "1"}, True),
            ({"AFTERHOURS_HYPHY_CURATOR": "1"}, True),
            ({"HYPHY_ENGINE_HYPHY_CURATOR": "0", "AFTERHOURS_ALGORHYTHM": "1"}, False),
        ]:
            with self.subTest(flags=flags), patch.dict("os.environ", flags, clear=True):
                self.assertEqual(HyphyCuratorRefill().enabled, expected)

    @unittest.skipUnless(find_spec("hyphy_curator"), "optional Hyphy Curator is not installed")
    def test_installed_curator_returns_a_catalog_recording_for_native_lookup(self):
        from hyphy_curator.catalog import Recording

        class OfflineCatalog:
            def search_artist(self, artist, *, limit):
                if artist != 'Neighbor':
                    return ()
                return (Recording("fixture", "night", "Open Skies", (artist,),
                                  "https://example.com/night", ("house",), 124),)

        order = [{"id": "first", "artist": "Quay", "title": "Daylight", "genre": "house", "bpm": 124}]
        leads = propose(order, "house", ("Neighbor",), memory=SearchMemory(search=OfflineCatalog()), excluded=())
        self.assertEqual([row["public_reference"] for row in leads], [("fixture", "night")])
        self.assertEqual(leads[0]["title"], "Open Skies")

    @unittest.skipUnless(find_spec("hyphy_curator"), "optional Hyphy Curator is not installed")
    def test_resolved_ranking_uses_the_catalog_pool_and_existing_order_without_provider_calls(self):
        opener = exact_track('a', 'Anchor', 'apple-music', '100')
        tail = exact_track('b', 'Tail', 'apple-music', '101')
        repeats_tail = exact_track('c', 'Tail & Neighbor', 'apple-music', '102')
        viable = exact_track('d', 'Neighbor', 'beatport', '200')
        state = {'id': 'set', 'startedAt': 1, 'catalogFolder': {'id': 'active'},
                 'candidates': [opener, tail, repeats_tail, viable],
                 'curatorRecordingLinks': [(tail['id'], ('itunes-store', '101'))]}
        worker = HyphyCuratorRefill(enabled=True)
        with patch('hyphy_curator.sources.public_catalog_search', side_effect=AssertionError('provider lookup')):
            self.assertIsNone(worker.rank_resolved(state, [opener, tail], 'house', [repeats_tail, viable], 1))
            worker.ranking_future.result(timeout=2)
            result = worker.rank_resolved(state, [opener, tail], 'house', [repeats_tail, viable], 1)
        self.assertEqual([row.track_id for row in result], [viable['id']])
        self.assertIn('catalog genre matches brief', result[0].reasons)

    def test_resolved_rank_drops_results_for_a_previous_direction_or_plan(self):
        opener = exact_track('a', 'Anchor', 'beatport', '100')
        old = exact_track('b', 'Old', 'beatport', '101')
        new = exact_track('c', 'New', 'beatport', '102')
        entered, finish = Event(), Event()
        self.addCleanup(finish.set)
        calls = []

        def ranker(order, pool, style, limit, constraints):
            calls.append(style)
            if style == 'house':
                entered.set()
                if not finish.wait(2):
                    raise TimeoutError('Fixture ranking did not finish.')
                return (RankedRecording(old['id']),)
            return (RankedRecording(new['id']),)

        worker = HyphyCuratorRefill(enabled=True, ranker=ranker)
        state = {'id': 'night', 'startedAt': 1, 'agentDirection': 'house', 'executionPlan': {'id': 'p1'}}
        self.assertIsNone(worker.rank_resolved(state, [opener], 'house', [old, new], 1))
        self.assertTrue(entered.wait(2))
        old_future = worker.ranking_future
        changed = {**state, 'agentDirection': 'disco', 'executionPlan': {'id': 'p2'}}
        self.assertIsNone(worker.rank_resolved(changed, [opener], 'disco', [old, new], 1))
        finish.set()
        old_future.result(timeout=2)
        self.assertIsNone(worker.rank_resolved(changed, [opener], 'disco', [old, new], 1))
        worker.ranking_future.result(timeout=2)
        picks = worker.rank_resolved(changed, [opener], 'disco', [old, new], 1)
        self.assertEqual(picks, (RankedRecording(new['id']),))
        self.assertEqual(calls, ['house', 'disco'])

    def test_exact_feedback_uses_only_known_active_catalog_and_verified_aliases(self):
        opener = exact_track('a', 'Opener', 'apple-music', '100')
        blocked = exact_track('b', 'Blocked', 'apple-music', '101')
        foreign = exact_track('c', 'Foreign', 'apple-music', '102', 'other-folder')
        timeout = exact_track('d', 'Uncertain', 'apple-music', '103')
        state = {'catalogFolder': {'id': 'active'}, 'candidates': [blocked, foreign, timeout],
                 'recordingAvailability': [
                     {'trackId': blocked['id'], 'code': 'provider-preview-only'},
                     {'trackId': foreign['id'], 'code': 'native-stream-rejected'},
                     {'trackId': timeout['id'], 'code': 'analysis-timeout'},
                     {'trackId': 'virtualdj:' + 'f' * 64, 'code': 'recording-unavailable'}],
                 'curatorRecordingLinks': [(opener['id'], ('itunes-store', '100')),
                                           (blocked['id'], ('itunes-store', '101'))]}
        feedback = exact_playback_constraints(state, [opener])
        self.assertEqual(feedback.unavailable_recordings, {('apple-music', '101'), ('itunes-store', '101')})

    @unittest.skipUnless(find_spec("hyphy_curator"), "optional Hyphy Curator is not installed")
    def test_installed_curator_filters_exact_record_and_keeps_another_edition(self):
        from hyphy_curator.catalog import Recording
        from hyphy_curator.rolling import RollingCurator
        from hyphy_curator.transition_evidence import PlaybackFeedback

        class OfflineCatalog:
            def search_artist(self, artist, *, limit):
                return ()

        opener = exact_track('a', 'Opener', 'apple-music', '100')
        rows = [Recording('itunes-store', value, 'Shared Track', ('Neighbor',), '', ('house',), 124,
                          version=edition) for value, edition in (('101', 'Radio Edit'), ('102', 'Extended Mix'))]
        state = PlaybackConstraints(
            frozenset({('itunes-store', '101')}),
            ((opener['id'], ('itunes-store', '100')),))
        observed = []
        original = RollingCurator.refill

        def observe(curator, now, **kwargs):
            observed.append((kwargs['prefix'].selections[-1].recording.ref, kwargs['playback_feedback']))
            return original(curator, now, **kwargs)

        with patch.object(RollingCurator, 'refill', observe):
            leads = propose([opener], 'house', (), memory=SearchMemory(
                search=OfflineCatalog(), catalog={entry.ref: entry for entry in rows}), excluded=(),
                constraints=state)
        self.assertEqual(observed, [(('itunes-store', '100'),
                                    PlaybackFeedback(state.unavailable_recordings))])
        self.assertEqual(leads[0]['public_reference'], ('itunes-store', '102'))
        self.assertNotIn(('itunes-store', '101'), [row['public_reference'] for row in leads])

    def test_activity_reports_each_current_lookup_once(self):
        order = [{'id':'one','title':'Song','artist':'Artist'}]
        state = {'id':'set','startedAt':1}
        activity = Mock()
        worker = HyphyCuratorRefill(lambda *_, **kwargs: ({'artist':'Other','title':'Lead'},), enabled=True)
        self.assertFalse(worker.hints(state, order, 'house', (), activity=activity))
        worker.future.result(timeout=2)
        for _ in range(3):
            self.assertTrue(worker.hints(state, order, 'house', (), activity=activity))
        self.assertEqual([call.kwargs['stage'] for call in activity.call_args_list], ['searching','leads'])
        self.assertIn('lead for Hyphy Engine to verify', activity.call_args.args[0])

    def test_apple_reference_requires_the_same_id_on_the_public_track_link(self):
        ref = ('itunes-store','1771106780')
        self.assertEqual(linked_apple_recording(ref, 'https://music.apple.com/us/album/hero/1771106656?i=1771106780&uo=4'),
                         ('apple-music','1771106780'))
        self.assertIsNone(linked_apple_recording(ref, 'https://music.apple.com/us/album/hero/1771106656?i=1770891033'))
        self.assertIsNone(linked_apple_recording(ref, 'https://music.apple.com.invalid/us/song/1771106780'))

    def test_stale_result_is_dropped_when_direction_changes(self):
        started, finish = Event(), Event()
        seen = []

        def lookup(order, style, neighbors, **kwargs):
            seen.append((tuple(row['id'] for row in order), style, neighbors))
            started.set()
            if style == 'house':
                if not finish.wait(3):
                    raise TimeoutError
            return ({'artist':'Artist', 'title':style},)

        order = [{'id':str(i), 'artist':'Artist', 'title':str(i)} for i in range(10)]
        state = {'id':'session', 'startedAt':1}
        worker = HyphyCuratorRefill(lookup, enabled=True)
        self.addCleanup(finish.set)
        self.assertFalse(worker.hints(state, order, 'house', ('Related',)))
        self.assertTrue(started.wait(2))
        stale = worker.future
        self.assertFalse(worker.hints(state, order, 'gospel', ()))
        self.assertIs(worker.future, stale)
        finish.set()
        stale.result(timeout=2)
        self.assertFalse(worker.hints(state, order, 'gospel', ()))
        worker.future.result(timeout=2)
        self.assertEqual(worker.hints(state, order, 'gospel', ()), ({'artist':'Artist', 'title':'gospel'},))
        self.assertEqual(seen[0], (tuple(str(i) for i in range(10)), 'house', ('Related',)))

    def test_new_native_failure_invalidates_an_unfinished_hint(self):
        began, finish = Event(), Event()
        self.addCleanup(finish.set)
        calls = []
        opener = exact_track('a', 'Opener', 'beatport', '100')
        blocked = exact_track('b', 'Blocked', 'beatport', '101')
        state = {'id': 'set', 'startedAt': 1, 'catalogFolder': {'id': 'active'}, 'candidates': [blocked]}

        def lookup(order, style, neighbors, *, memory, excluded, constraints):
            calls.append(constraints)
            if not constraints.unavailable_recordings:
                began.set()
                if not finish.wait(2):
                    raise TimeoutError('Fixture lookup did not finish.')
                return ({'artist': 'Blocked', 'title': 'Old hint'},)
            return ({'artist': 'New', 'title': 'Current hint'},)

        worker = HyphyCuratorRefill(lookup, enabled=True)
        self.assertFalse(worker.hints(state, [opener], 'house', ()))
        self.assertTrue(began.wait(2))
        prior = worker.future
        state['recordingAvailability'] = [{'trackId': blocked['id'], 'code': 'native-stream-rejected'}]
        self.assertFalse(worker.hints(state, [opener], 'house', ()))
        finish.set()
        prior.result(timeout=2)
        self.assertFalse(worker.hints(state, [opener], 'house', ()))
        worker.future.result(timeout=2)
        self.assertEqual(worker.hints(state, [opener], 'house', ())[0]['title'], 'Current hint')
        self.assertEqual(calls[-1].unavailable_recordings, {('beatport', '101')})

    def test_consumed_leads_rotate_without_forgetting_catalog_history(self):
        now = [0.]
        seen = []

        def lookup(order, style, neighbors, *, memory, excluded, constraints):
            seen.append((memory, excluded))
            if excluded:
                self.assertIn('already-searched', memory.searched_artists)
                return ({'artist':'Other','title':'Fresh track'},)
            memory.searched_artists.add('already-searched')
            return ({'artist':'Other','title':'First lead'},)

        worker = HyphyCuratorRefill(lookup, enabled=True, clock=lambda: now[0])
        state = {'id':'set','startedAt':1}
        order = [{'id':'opener','artist':'Artist','title':'Opener'}]
        worker.hints(state, order, 'house', ())
        worker.future.result(timeout=2)
        excluded = ('other first lead',)
        self.assertFalse(worker.hints(state, order, 'house', (), searched=excluded))
        self.assertEqual(len(seen), 1)
        now[0] = 21
        self.assertFalse(worker.hints(state, order, 'house', (), searched=excluded))
        worker.future.result(timeout=2)
        self.assertIs(seen[0][0], seen[1][0])
        self.assertEqual(worker.hints(state, order, 'house', (), searched=excluded)[0]['title'], 'Fresh track')

    def test_native_search_resolves_hyphy_curator_metadata_without_revising_queue(self):
        queue = RollingQueue()
        queue.hyphy_curator = Mock()
        queue.hyphy_curator.hints.return_value = ({
            'artist':'Artist Two', 'title':'New Track', 'version':'Extended Mix',
            'public_reference':('itunes-store','123'),
            'source_url':'https://music.apple.com/us/song/123',
        },)
        session = Mock()
        session.catalog = VirtualDJCatalog()
        order = [{'id':'opener', 'artist':'Artist One', 'title':'Opener', 'bpm':124, 'genre':'house'}]
        with patch('hyphy_engine.rolling_queue.DISCOVERY') as discovery:
            discovery.hints.return_value = []
            self.assertTrue(queue.search(session, {}, order, 'house', True))
        session.discover_more.assert_called_once_with('Artist Two New Track', bpm_min=124*.90, bpm_max=124*1.11)
        call = session.catalog_job.set_rolling_seed.call_args
        self.assertEqual(call.args, ('Artist Two','New Track'))
        self.assertEqual(call.kwargs['version'], 'Extended Mix')
        self.assertTrue(call.kwargs['exact_credits'])
        self.assertNotIn('catalog_reference', call.kwargs)
        self.assertEqual(call.kwargs['linked_provider_reference'], ('apple-music','123'))
        session.revise_queue.assert_not_called()

    def test_catalog_discovery_keeps_the_opening_genre_unless_explicitly_redirected(self):
        order = [{'genre': 'Christian & Gospel'}, {'genre': 'Deep House'}]
        self.assertEqual(discovery_style({'agentDirection':'play Forrest Frank'}, order), 'christian gospel')
        self.assertEqual(discovery_style({'agentDirection':'move into deep house'}, order), 'deep house')

    def test_genre_lookup_continues_after_a_page_with_no_eligible_leads(self):
        now = [0.0]
        pages = []

        def lookup(order, style, neighbors, *, memory, excluded, constraints):
            page = memory.genre_pages.get(style, 0)
            pages.append(page)
            memory.genre_pages[style] = page + 1
            return ({'artist': 'Neighbor', 'title': 'Fresh track'},) if page else ()

        worker = HyphyCuratorRefill(lookup, enabled=True, clock=lambda: now[0])
        state = {'id': 'set', 'startedAt': 1}
        order = [{'id': 'opener', 'artist': 'Artist', 'title': 'Opener'}]
        self.assertFalse(worker.hints(state, order, 'house', ()))
        worker.future.result(timeout=2)
        self.assertFalse(worker.hints(state, order, 'house', ()))
        self.assertEqual(pages, [0])
        now[0] = 21
        self.assertFalse(worker.hints(state, order, 'house', ()))
        worker.future.result(timeout=2)
        self.assertEqual(worker.hints(state, order, 'house', ()), ({'artist': 'Neighbor', 'title': 'Fresh track'},))
        self.assertEqual(pages, [0, 1])

    def test_genre_refresh_wakes_a_parked_lookup_without_a_queue_change(self):
        now = [0.0]
        origin = datetime(2026, 11, 28, tzinfo=timezone.utc)
        refresh_at = origin + timedelta(minutes=2)
        calls = []

        def lookup(order, style, neighbors, *, memory, excluded, constraints):
            calls.append(now[0])
            if memory.scheduled_lookup_due(origin + timedelta(seconds=now[0])):
                return ({'artist': 'Neighbor', 'title': 'Fresh catalog recording'},)
            memory.genre_pages[style] = None
            memory.genre_refresh_after[style] = refresh_at
            return ()

        worker = HyphyCuratorRefill(lookup, enabled=True, clock=lambda: now[0],
                                 wall_clock=lambda: origin + timedelta(seconds=now[0]))
        state = {'id': 'set', 'startedAt': 1}
        order = [{'id': 'opener', 'artist': 'Artist', 'title': 'Opener'}]
        worker.hints(state, order, 'house', ())
        worker.future.result(timeout=2)
        now[0] = 21
        worker.hints(state, order, 'house', ())
        worker.future.result(timeout=2)
        now[0] = 119
        self.assertFalse(worker.hints(state, order, 'house', ()))
        self.assertEqual(calls, [0, 21])
        now[0] = 120
        worker.hints(state, order, 'house', ())
        worker.future.result(timeout=2)
        self.assertEqual(worker.hints(state, order, 'house', ())[0]['title'], 'Fresh catalog recording')
        self.assertEqual(calls, [0, 21, 120])

    def test_provider_error_retries_when_its_backoff_expires(self):
        now = [0.0]
        origin = datetime(2026, 11, 28, tzinfo=timezone.utc)
        calls = []

        def lookup(order, style, neighbors, *, memory, excluded, constraints):
            calls.append(now[0])
            if not memory.lookup_retry_after:
                memory.lookup_retry_after['genre:house'] = origin + timedelta(seconds=30)
                raise RuntimeError('Catalog provider unavailable')
            memory.lookup_retry_after.clear()
            return ({'artist': 'Neighbor', 'title': 'Recovered lead'},)

        worker = HyphyCuratorRefill(lookup, enabled=True, clock=lambda: now[0],
                                 wall_clock=lambda: origin + timedelta(seconds=now[0]))
        state = {'id': 'set', 'startedAt': 1}
        order = [{'id': 'opener', 'artist': 'Artist', 'title': 'Opener'}]
        worker.hints(state, order, 'house', ())
        with self.assertRaises(RuntimeError):
            worker.future.result(timeout=2)
        now[0] = 29
        self.assertFalse(worker.hints(state, order, 'house', ()))
        self.assertEqual(calls, [0])
        now[0] = 30
        worker.hints(state, order, 'house', ())
        worker.future.result(timeout=2)
        self.assertEqual(worker.hints(state, order, 'house', ())[0]['title'], 'Recovered lead')
        self.assertEqual(calls, [0, 30])
