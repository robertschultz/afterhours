"""Optional offline contributor credit fixtures for the real refill boundary."""

from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch

from hyphy_engine.contributor_credits import ContributorCreditCache
from hyphy_engine.hyphy_curator_refill import HyphyCuratorRefill, PlaybackConstraints, SearchMemory, propose
from hyphy_engine.native_sources import native_recording_id


COMA_CAT = '16924339'


def role_credit(identifier, role='remixer'):
    slug = 'coma-cat' if identifier == COMA_CAT else 'fixture'
    return {'source':'beatport', 'recording_id':identifier, 'role':role, 'credit_field':role+'s',
            'source_url':f'https://www.beatport.com/track/{slug}/{identifier}', 'contributor_id':'130259',
            'profile_url':'https://www.beatport.com/artist/purple-disco-machine/130259'}


def item(number, *, bpm=122):
    number = str(number)
    identity = native_recording_id(('beatport', number))
    return {'id':identity, 'title':'Coma Cat' if number == COMA_CAT else f'Fixture {number}',
            'artist':'Tensnake' if number == COMA_CAT else f'Artist {number}',
            'genre':'Disco', 'bpm':bpm, 'camelot':'7A', 'duration':309,
            'remix':'Purple Disco Machine Extended Re-Work' if number == COMA_CAT else None,
            'catalog':{'provider':'beatport', 'track_id':number},
            'engine':{'name':'virtualdj', 'selection_id':identity.split(':')[1], 'folder_id':'active'}}


@unittest.skipUnless(find_spec('hyphy_curator.contributor_evidence') if find_spec('hyphy_curator') else False,
                     'optional Curator contributor support is unavailable')
class ContributorRefillTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.file = Path(self.directory.name) / 'credits.json'
        self.order = [item(COMA_CAT), *(item(number) for number in range(20, 30))]
        self.repeat, self.fresh = item(91), item(92)
        self.write(role_credit(COMA_CAT), role_credit('91'))

    def write(self, *rows):
        self.file.write_text(json.dumps({'schema_version':1, 'credits':list(rows)}))

    def test_read_through_cache_keeps_failed_updates_neutral(self):
        cache = ContributorCreditCache(self.file)
        self.assertFalse(cache.current.by_recording)
        seen = cache.refresh()
        self.assertIs(cache.refresh(), seen)
        self.assertEqual(seen.exposure(self.order)[('beatport','130259','remixer')], 1)
        wrong = {**self.order[0], 'id':item('23962155')['id']}
        self.assertFalse(seen.exposure((wrong,)))
        self.file.write_text('{')
        self.assertFalse(cache.refresh().by_recording)
        self.write(role_credit('91', role='producer'))
        self.assertIn(('beatport','130259','producer'), cache.refresh().by_recording[('beatport','91')])
        target = self.file.with_name('other.json')
        self.file.rename(target)
        self.file.symlink_to(target)
        self.assertFalse(cache.refresh().by_recording)
        self.assertFalse(ContributorCreditCache('~nonexistent_credit_fixture/credits.json').refresh().by_recording)

    def test_public_refill_uses_exact_native_history_with_or_without_a_verified_alias(self):
        from hyphy_curator.catalog import Recording

        records = tuple(Recording('beatport', str(n), f'Fixture {n}', (f'Artist {n}',), '', ('Disco',),
                                  bpm=122, duration_seconds=309, camelot='7A') for n in range(91,96))
        credits = ContributorCreditCache(self.file).refresh()
        native = self.order[0]
        resolved = PlaybackConstraints(public_references=((native['id'], ('verified-public', 'same-edition')),))
        wrong_edition = PlaybackConstraints(public_references=((native['id'], ('beatport', '23962155')),))
        for order, constraints, candidate in (
            (self.order, PlaybackConstraints(), records[1]),
            (self.order, resolved, records[1]),
            (self.order, wrong_edition, records[0]),
            ([{**native, 'id':item('23962155')['id']}, *self.order[1:]], PlaybackConstraints(), records[0]),
        ):
            with self.subTest(native=order[0]['id'], aliases=constraints.public_references):
                memory = SearchMemory(catalog={row.ref:row for row in records},
                                      search=Mock(search_artist=Mock(return_value=()), search_genre=Mock(return_value=())))
                rows = propose(order, 'disco', (), memory=memory, excluded=(), constraints=constraints,
                               contributor_credits=credits)
                self.assertEqual(rows[0]['public_reference'], candidate.ref)

    def test_working_and_archived_native_lanes_use_the_same_cached_credits(self):
        state = {'catalogFolder':{'id':'active'},'curatorOpeningGenres':['disco'],
                 'candidates':[self.repeat,self.fresh], 'index':len(self.order)-1}
        crate = Mock(opening_style_evidence=Mock(return_value=(self.repeat,self.fresh)),
                     planner_facts=Mock(return_value=()))
        records = {row['id']:row for row in state['candidates']}
        crate.read_exact_metadata.side_effect = lambda ids: tuple(records[value] for value in ids)
        with patch.dict('os.environ', {'HYPHY_ENGINE_CURATOR_CONTRIBUTOR_EVIDENCE':str(self.file)}):
            refill = HyphyCuratorRefill(enabled=True, artist_relations=Mock())
        owner = threading.current_thread()
        read = refill.contributor_credits.refresh
        readers = []

        def read_off_worker():
            readers.append(threading.current_thread())
            return read()

        with patch.object(refill.contributor_credits,'refresh',side_effect=read_off_worker):
            refill.hints(state,self.order,'disco',(),crate=crate)
            self.assertEqual([row['native_reference'] for row in refill.future.result(timeout=2)],
                             [('beatport','92'),('beatport','91')])
            refill.ready_archive_native_hints(state,self.order,scope=('archive',),provider='beatport',
                                              crate=crate,max_shift=8,excluded_ids=())
            archive = refill.archive_native_lookup.future.result(timeout=2)
            self.assertEqual([track['id'] for _,track in archive],[self.fresh['id'],self.repeat['id']])
        self.assertEqual(len(readers),2)
        self.assertTrue(all(reader is not owner for reader in readers))

    def test_fixed_playlist_does_not_read_or_rank_credits(self):
        with patch.dict('os.environ', {'HYPHY_ENGINE_CURATOR_CONTRIBUTOR_EVIDENCE':str(self.file)}):
            refill = HyphyCuratorRefill(enabled=True, artist_relations=Mock())
        state = {'catalogFolder':{'id':'active'},'playlistOwnsQueue':True,
                 'curatorOpeningGenres':['disco'], 'candidates':[self.repeat,self.fresh]}
        with patch.object(refill.contributor_credits,'refresh') as refresh:
            self.assertEqual(refill.hints(state,self.order,'disco',()), ())
            self.assertEqual(refill.ready_archive_native_hints(state,self.order,scope=('archive',),
                provider='beatport',crate=Mock(),max_shift=8,excluded_ids=()), ())
            self.assertIsNone(refill.future)
            self.assertIsNone(refill.archive_native_lookup)
            refresh.assert_not_called()
