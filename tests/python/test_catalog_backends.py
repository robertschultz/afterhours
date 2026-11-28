"""Catalog search, exact load and recovery with an independent metadata adapter."""
from contextlib import nullcontext
import unittest

from hyphy_engine.catalog import locator_digest
from hyphy_engine.engine import create_session
from hyphy_engine.playback import PlaybackError
from hyphy_engine.track_metadata import catalog_track


class MemoryCatalog:
    settle_seconds = 0

    def __init__(self, title_prefix, provider):
        self.scope = {"id": locator_digest(provider), "name": provider}
        self.index = 0
        self.rows = [self.record(f"{title_prefix} {number}", provider) for number in (1, 2)]

    def record(self, title, provider):
        row = {"id": locator_digest(f"{provider}-{title}"), "title": title, "artist": "DJ Artist",
               "bpm": 122, "folder": self.scope, "catalog": {"provider": provider, "track_id": title}}
        row["metadata"] = catalog_track(row, namespace="memory-decks", source="fixture.catalog")
        return row

    def validate_query(self, query):
        pass

    def keywords(self, *values):
        return next((value for value in values if value), None)

    def folder(self, connection):
        return self.scope

    def selected(self, connection, include_details=False):
        return self.rows[self.index]

    def search(self, connection, query, *, send):
        self.index = 0

    def reset(self, connection, *, send):
        self.index = 0

    def advance(self, connection, amount, *, send):
        self.index = min(self.index + amount, len(self.rows) - 1)

    def count(self, connection, *, query):
        return len(self.rows)

    def linked_reference(self, lead):
        return None


class MemoryDecks:
    name = "memory-decks"

    def connect(self, *, timeout, budget_seconds=None):
        return nullcontext(self)

    def status(self):
        return {"automix": False, "decks": [{"playing": False}, {"playing": False}]}


class MemoryLoader:
    namespace = "memory-decks"

    def __init__(self, catalog):
        self.catalog = catalog
        self.loads = []

    def find(self, digest):
        return None

    def paused_target(self, connection, deck):
        return None

    def load_selected(self, connection, deck, digest, scope, *, wait, before_dispatch):
        if self.catalog.selected(connection)["id"] != digest or self.catalog.folder(connection)["id"] != scope:
            raise PlaybackError("The catalog selection changed.")
        before_dispatch()
        self.loads.append((deck, digest))
        return {"verified": True, "sent": True}


class CatalogBackendsTest(unittest.TestCase):
    def test_search_restore_and_load_with_swappable_catalog(self):
        for provider in ("local-collection", "external-collection"):
            with self.subTest(provider=provider):
                playback = MemoryDecks()
                catalog = MemoryCatalog("Demo", provider)
                loader = MemoryLoader(catalog)
                session = create_session(playback=playback, catalog=catalog, loader=loader)
                self.addCleanup(session.crate.close)
                session.discover("DJ Artist")
                session.worker.join(timeout=3)
                snapshot = session.snapshot()
                self.assertEqual(snapshot["phase"], "catalog-ready")
                self.assertEqual(len(snapshot["candidates"]), 2)
                self.assertEqual({track["catalog"]["provider"] for track in snapshot["candidates"]}, {provider})
                self.assertFalse(loader.loads)

                ids = [track["id"] for track in snapshot["candidates"]]
                snapshot = session.plan(ids, mix_style="quick")
                reopened = create_session(playback=playback, catalog=catalog, loader=loader)
                self.addCleanup(reopened.crate.close)
                restored = reopened.restore(snapshot)
                self.assertEqual([track["id"] for track in restored["order"]], ids)
                reopened.load(playback, restored["order"][1], 2)
                self.assertEqual(loader.loads, [(2, catalog.rows[1]["id"])])

                foreign_track = {**restored["order"][1], "id": "other:" + catalog.rows[1]["id"]}
                with self.assertRaisesRegex(PlaybackError, "[Rr]ecording identity"):
                    reopened.load(playback, foreign_track, 2)

                blocked = restored["order"][0]
                reopened.availability.record_preview_only(blocked["id"], provider, 30,
                    {"source": "operator-confirmed", "reference": "fixture", "sha256": "a" * 64})
                with self.assertRaisesRegex(PlaybackError, "30-second preview"):
                    reopened.load(playback, blocked, 1)
                self.assertEqual(len(loader.loads), 1)
