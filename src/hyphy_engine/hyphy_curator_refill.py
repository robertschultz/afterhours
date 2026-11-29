"""Optional background discovery for the native rolling queue."""

from concurrent.futures import Future
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import logging
from math import isfinite
import os
from hyphy_engine.paths import setting
from threading import Thread
from time import monotonic

from hyphy_engine.catalog import RankedRecording, recording_digest
from hyphy_engine.curation_feedback import playback_feedback_scope, queue_route_scope
from hyphy_engine.native_sources import linked_apple_recording as linked_apple_recording
from hyphy_engine.dj_discovery import credited_names, normalized
from hyphy_engine.recording_availability import LIFETIMES, PREVIEW_ONLY

LOG = logging.getLogger(__name__)
RETRY_INTERVAL = 20
CATALOG_CACHE_LIMIT = 512
KNOWN_UNAVAILABLE_CODES = frozenset(LIFETIMES) | {PREVIEW_ONLY}


CatalogRef = tuple[str, str]


@dataclass(frozen=True)
class PlaybackConstraints:
    unavailable_recordings: frozenset[CatalogRef] = frozenset()
    public_references: tuple[tuple[str, CatalogRef], ...] = ()
    declined_firsts: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ResolvedRecording:
    track_id: str
    ref: CatalogRef
    title: str
    artists: tuple[str, ...]
    genre: str
    bpm: float | None
    camelot: str | None
    edition: str | None
    duration: float | None

    def catalog_record(self):
        from hyphy_curator.catalog import Recording

        return Recording(*self.ref, self.title, self.artists, '', (self.genre,) if self.genre else (), self.bpm,
                         version=self.edition, duration_seconds=self.duration, camelot=self.camelot)


def recording_ref(track):
    catalog = track.get('catalog') or {}
    provider, provider_id = catalog.get('provider'), catalog.get('track_id')
    if all(isinstance(value, str) and value.strip() for value in (provider, provider_id)):
        return provider, provider_id
    return 'hyphy-engine', track['id']


def project_recording(row, aliases):
    duration = row.get('duration')
    return ResolvedRecording(row['id'], aliases.get(row['id'], recording_ref(row)), row['title'],
                             tuple(credited_names(row.get('artist')).values()), row.get('genre') or '',
                             row.get('bpm'), row.get('camelot'), row.get('remix'),
                             duration if type(duration) in (int, float) and isfinite(duration) and duration >= 1 else None)


def resolved_identity(row):
    engine = row.get('engine') or {}
    digest = recording_digest(row['id'], namespace=engine.get('name'))
    return bool(digest and digest == engine.get('selection_id'))


def exact_playback_constraints(state, order):
    """Build constraints only from exact local identities and current evidence."""
    folder = (state.get('catalogFolder') or {}).get('id')
    rows = {track['id']: track for track in (*state.get('candidates', ()), *order)}
    refs = {}
    for identity, row in rows.items():
        engine = row.get('engine') or {}
        if resolved_identity(row) and (not folder or engine.get('folder_id') == folder):
            refs[identity] = recording_ref(row)
    aliases = {identity: reference for identity, reference in state.get('curatorRecordingLinks', ())
               if identity in refs}

    def known_refs(identity):
        return {refs[identity], aliases.get(identity, refs[identity])}

    unavailable = frozenset(ref for item in state.get('recordingAvailability', ())
                            if item.get('code') in KNOWN_UNAVAILABLE_CODES and item.get('trackId') in refs
                            for ref in known_refs(item['trackId']))
    return PlaybackConstraints(unavailable, tuple(sorted(aliases.items())))


def continuation_context(order, style, limit, now, neighbors=()):
    from hyphy_curator.catalog import ArtistRadio
    from hyphy_curator.curation import GENRE_FAMILIES, Selection, SetBrief, SetDirection, SetProposal

    seed = order[0].artists[0]
    family = 'christian' if style in GENRE_FAMILIES['christian'] else style
    genres = GENRE_FAMILIES.get(family, (style,) if style else ())
    brief = SetBrief(seed, (len(order) + limit) * 150, genres=genres)
    selections = tuple(Selection(track.catalog_record(), index * 150, 150, ()) for index, track in enumerate(order))
    prefix = SetProposal(brief, selections, limit * 150, SetDirection('requested', genres, brief.target_bpm))
    radio = ArtistRadio('', seed, now, '', (), tuple((name, name) for name in neighbors))
    return brief, prefix, radio


def curate_resolved(order, candidates, style, limit, constraints):
    """Choose a suffix from the supplied native pool without opening a provider."""
    from hyphy_curator.curation import curate
    from hyphy_curator.transition_evidence import PlaybackFeedback

    if not order[0].artists or not candidates:
        return ()
    references = {}
    for track in candidates:
        references.setdefault(track.ref, []).append(track)
    prefix_refs = {track.ref for track in order}
    unambiguous = {ref: rows[0] for ref, rows in references.items() if len(rows) == 1 and ref not in prefix_refs}
    declined_edges = frozenset((order[-1].ref, ref) for ref, track in unambiguous.items()
                               if track.track_id in constraints.declined_firsts)
    now = datetime.now(timezone.utc)
    brief, prefix, radio = continuation_context(order, style, limit, now)
    result = curate(brief, as_of=now, radio=radio, prefix=prefix,
                    candidates=tuple(track.catalog_record() for track in unambiguous.values()), max_new_tracks=limit,
                    playback_feedback=PlaybackFeedback(unavailable_recordings=constraints.unavailable_recordings,
                                                       rejected_edges=declined_edges))
    return tuple(RankedRecording(unambiguous[row.recording.ref].track_id, row.reasons)
                 for row in result.selections[len(order):])


@dataclass
class SearchMemory:
    catalog: dict = field(default_factory=dict)
    searched_artists: set = field(default_factory=set)
    genre_pages: dict = field(default_factory=dict)
    genre_refresh_after: dict = field(default_factory=dict)
    lookup_retry_after: dict = field(default_factory=dict)
    search: object = None

    def position(self):
        return frozenset(self.searched_artists), self.genre_pages.copy(), self.genre_refresh_after.copy()

    def scheduled_lookup_due(self, now):
        return (
            any(now >= scheduled for scheduled in self.lookup_retry_after.values())
            or any(self.genre_pages.get(genre) is None and now >= scheduled
                   and now >= self.lookup_retry_after.get(f'genre:{genre}', now)
                   for genre, scheduled in self.genre_refresh_after.items())
        )


def propose(order, style, neighbors, *, memory, excluded, constraints=PlaybackConstraints()):
    """Translate the full existing queue into a Hyphy Curator continuation brief."""
    from hyphy_curator.rolling import RollingCurator
    from hyphy_curator.sources import public_catalog_search
    from hyphy_curator.transition_evidence import PlaybackFeedback

    now = datetime.now(timezone.utc)
    aliases = dict(constraints.public_references)
    records = tuple(project_recording(row, aliases) for row in order)
    if not records[0].artists or not style:
        return ()
    brief, prefix, radio = continuation_context(records, style, 4, now, neighbors)
    if memory.search is None:
        memory.search = public_catalog_search()
    plan, attempts = RollingCurator(brief, radio, memory.search, catalog=memory.catalog,
                                    searched_artists=memory.searched_artists, genre_pages=memory.genre_pages,
                                    genre_refresh_after=memory.genre_refresh_after,
                                    lookup_retry_after=memory.lookup_retry_after).refill(
        now, prefix=prefix, max_new_tracks=4, search_budget=2, excluded_queries=excluded,
        playback_feedback=PlaybackFeedback(unavailable_recordings=constraints.unavailable_recordings),
    )
    overflow = max(0, len(memory.catalog) - CATALOG_CACHE_LIMIT)
    for key in tuple(memory.catalog)[:overflow]:
        del memory.catalog[key]
    if len(plan.selections) == len(order) and attempts and all(row['status'] == 'provider-error' for row in attempts):
        raise RuntimeError('Catalog provider unavailable')
    return tuple({'artist':', '.join(row.recording.artists), 'title':row.recording.title,
                  'version':row.recording.version, 'public_reference':row.recording.ref,
                  'source_url':row.recording.source_url}
                 for row in plan.selections[len(order):])


class HyphyCuratorRefill:
    def __init__(self, lookup=propose, *, enabled=None, clock=monotonic, wall_clock=None, ranker=curate_resolved):
        self.enabled = setting('HYPHY_CURATOR', os.getenv('AFTERHOURS_ALGORHYTHM')) == '1' if enabled is None else enabled
        self.lookup = lookup
        self.clock = clock
        self.wall_clock = wall_clock or (lambda: datetime.now(timezone.utc))
        self.key = None
        self.future = None
        self.reported = False
        self.scope = None
        self.memory = None
        self.requested_at = -float('inf')
        self.search_position = None
        self.ranker = ranker
        self.ranking_key = None
        self.ranking_future = None
        self.ranking_reported = False

    def rank_resolved(self, state, order, style, candidates, limit, *,
                      activity=None, declined_firsts=()) -> tuple[RankedRecording, ...] | None:
        """Poll one off-worker ranking for the exact order and catalog snapshot."""
        if not self.enabled or not order or not candidates:
            return ()
        constraints = replace(exact_playback_constraints(state, order), declined_firsts=frozenset(declined_firsts))
        aliases = dict(constraints.public_references)
        prefix = tuple(project_recording(row, aliases) for row in order)
        viable = tuple(project_recording(row, aliases) for row in candidates if resolved_identity(row))
        if not viable:
            return ()
        key = (queue_route_scope(state, order), style, limit, prefix, viable, constraints)
        if self.ranking_future is not None:
            if not self.ranking_future.done():
                return None
            if self.ranking_key == key:
                try:
                    return self.ranking_future.result()
                except Exception as exc:
                    if not self.ranking_reported:
                        LOG.debug('Curator resolved ranking unavailable: %s', type(exc).__name__)
                        if activity:
                            activity('Curator could not rank the resolved recordings.', 'hyphy-curator-ranking',
                                     stage='unavailable')
                        self.ranking_reported = True
                    return ()
        self.ranking_key = key
        self.ranking_reported = False
        self.ranking_future = future = Future()

        def work():
            try:
                future.set_result(self.ranker(prefix, viable, style, limit, constraints))
            except Exception as exc:
                future.set_exception(exc)

        Thread(target=work, name='hyphy-curator-resolved-ranking', daemon=True).start()
        return None

    def hints(self, state, order, style, neighbors, *, activity=None, searched=()):
        if not self.enabled or not order or not style:
            return ()
        scope = (*playback_feedback_scope(state), style)
        constraints = exact_playback_constraints(state, order)
        key = scope + (tuple(row['id'] for row in order), constraints)
        excluded = frozenset(searched)
        now = self.clock()
        if self.future is not None:
            if not self.future.done():
                return ()
            if self.key == key:
                lookup_due = self.memory.scheduled_lookup_due(self.wall_clock())
                try:
                    rows = self.future.result()
                except Exception:
                    if activity and not self.reported:
                        activity('Background catalog lookup is unavailable. Hyphy Engine can continue searching its crate.',
                                 'hyphy-curator-discovery', stage='unavailable')
                        self.reported = True
                    if (now - self.requested_at < RETRY_INTERVAL
                            or (self.memory.lookup_retry_after and not lookup_due)):
                        return ()
                else:
                    fresh = tuple(row for row in rows if normalized(f"{row['artist']} {row['title']}") not in excluded)
                    if activity and not self.reported:
                        count = len(fresh)
                        message = (
                            f'Found {count} catalog {"lead" if count == 1 else "leads"} for Hyphy Engine to verify.'
                            if count else 'No new matches from the background lookup. Hyphy Engine can check other sources.'
                        )
                        activity(message, 'hyphy-curator-discovery', stage='leads' if count else 'no-match')
                        self.reported = True
                    searched_more = self.memory.position() != self.search_position
                    if fresh or (not rows and not searched_more and not lookup_due) or now - self.requested_at < RETRY_INTERVAL:
                        return fresh
        if self.scope != scope:
            self.scope, self.memory = scope, SearchMemory()
        self.key = key
        self.requested_at = now
        self.search_position = self.memory.position()
        self.reported = False
        self.future = future = Future()
        snapshot = tuple({**row, 'catalog':dict(row.get('catalog') or {})} for row in order)
        neighbor_snapshot = tuple(neighbors)
        memory = self.memory

        def work():
            try:
                future.set_result(self.lookup(snapshot, style, neighbor_snapshot, memory=memory, excluded=excluded,
                                              constraints=constraints))
            except Exception as exc:
                LOG.debug('Hyphy Curator lookup unavailable: %s', type(exc).__name__)
                future.set_exception(exc)

        Thread(target=work, name='hyphy-engine-hyphy-curator-refill', daemon=True).start()
        if activity:
            activity('Checking related tracks to refill the queue.', 'hyphy-curator-discovery', stage='searching')
        return ()
