"""Provider query labels in the seeded catalog retain authored row evidence."""

from importlib.util import find_spec
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'tests/eval'))
from seeded_decks import FixtureTransport, fixture_recording


class SeededSelectionTests(unittest.TestCase):
    def test_draw_uses_category_for_generated_ids_and_supports_legacy_ids(self):
        with patch.object(sys, 'path', [str(ROOT / 'scripts'), *sys.path]):
            select = runpy.run_path(str(ROOT / 'scripts/eval-seeded-sets.py'))['seeded_selection']

        corpus = {f'fresh-{category}-001': {'category': category}
                  for category in ('artist', 'title', 'genre', 'era')}
        corpus['mood-legacy'] = {}
        self.assertEqual(select(corpus, 42), list(corpus))
        del corpus['fresh-title-001']
        with self.assertRaisesRegex(ValueError, 'no title prompts'):
            select(corpus, 42)


class SeededCatalogLabelTests(unittest.TestCase):
    def setUp(self):
        self.rows = [
            fixture_recording(0,'Morning Room','The Neighbors','Contemporary Christian',114,'beatport'),
            fixture_recording(1,'East Room','Night Tracks','Christian & Gospel',115,'apple-music'),
            fixture_recording(2,'West Room','Quiet Sound','Gospel',116,'beatport'),
            fixture_recording(3,'Late Room','Quiet Sound','Christian Pop',115,'beatport'),
        ]

    def test_native_literal_alias_returns_original_metadata_and_exact_lookup(self):
        fixture = FixtureTransport(self.rows)
        for label in ('Christian and Gospel','Christian & Gospel','Contemporary Christian'):
            with self.subTest(label=label):
                fixture.search(fixture,label,send=None)
                self.assertEqual(fixture.visible,self.rows[:2])
                self.assertIs(fixture.selected(fixture,include_details=True)['metadata'],self.rows[0])
                self.assertEqual(fixture.audit[-1]['query'],label)
        fixture.search(fixture,'West Room Quiet Sound',send=None)
        self.assertIs(fixture.selected(fixture,include_details=True)['metadata'],self.rows[2])

    @unittest.skipUnless(find_spec('hyphy_curator'), 'Optional Hyphy Curator is not installed.')
    def test_public_alias_keeps_source_labels_and_page_offsets(self):
        with patch.object(sys,'path',[str(ROOT/'scripts'),*sys.path]):
            runner = runpy.run_path(str(ROOT/'scripts/eval-seeded-sets.py'))
        catalog = runner['Catalog'](self.rows)
        for label in ('Christian and Gospel','Christian & Gospel','Contemporary Christian'):
            with self.subTest(label=label):
                first, = catalog.search_genre(label,limit=1,page=0)
                second, = catalog.search_genre(label,limit=1,page=1)
                self.assertEqual(first.genres,('Contemporary Christian',))
                self.assertEqual(first.ref,('beatport','1'))
                self.assertEqual(second.genres,('Christian & Gospel',))
                self.assertEqual(second.ref,('apple-music','2'))
                self.assertEqual(catalog.search_genre(label,limit=1,page=2),[])
        self.assertEqual([row.ref for row in catalog.search_genre('Gospel',limit=4,page=0)],[('beatport','3')])
