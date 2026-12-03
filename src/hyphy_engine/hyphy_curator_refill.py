"""Optional background discovery for the native rolling queue."""

from collections import Counter
from concurrent.futures import Future
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
import logging
from math import isfinite
import os
import re
from hyphy_engine.paths import setting
from threading import Thread
from time import monotonic

from hyphy_engine import dj_settings, genre_redirect, tempo_planner
from hyphy_engine.catalog import recording_digest
from hyphy_engine.contributor_credits import ContributorCreditCache, EMPTY_CONTRIBUTORS
from hyphy_engine.curation_feedback import playback_feedback_scope
from hyphy_engine.native_sources import exact_native_catalog_reference, native_recording_id
from hyphy_engine.native_sources import linked_apple_recording as linked_apple_recording
from hyphy_engine.dj_discovery import HOUSE_STYLES, credit, credited_names, normalized, style_for
from hyphy_engine.recording_availability import LIFETIMES, PREVIEW_ONLY
from hyphy_engine.track_metadata import repeats_work, work_history
from hyphy_engine.vdj_mixing import camelot_compatible

LOG = logging.getLogger(__name__)
RETRY_INTERVAL = 20
PENDING_LOOKUP_SECONDS = 30
CATALOG_CACHE_LIMIT = 512
OBSERVED_GENRE_REFILL_RESERVE = range(3,6)
KNOWN_UNAVAILABLE_CODES = frozenset(LIFETIMES) | {PREVIEW_ONLY}
PUBLIC_LOOKUP_SOURCES = frozenset(('itunes-store', 'listenbrainz-tags', 'musicbrainz', 'apple-music', 'beatport'))
PUBLIC_LOOKUP_STATUSES = frozenset(('searched', 'unsupported', 'unavailable', 'provider-error'))
LOOKUP_NO_MATCH_TEXT = {
    'catalog-duplicates': 'The catalog returned recordings already seen for this set.',
    'leads-already-searched': 'The catalog returned leads the queue already checked.',
    'no-catalog-results': 'The public catalog returned no recordings for these searches.',
    'no-eligible-leads': 'None of the available catalog recordings fit this set’s current filters.',
    'no-new-lookup': 'There are no new public catalog searches available yet.',
    'providers-unavailable': 'The public catalog sources could not complete this lookup.',
    'query-unsupported': 'The connected catalog sources do not support this kind of search.',
}
EXPLICIT_ROTATION_LIMIT = re.compile(r'\b(?:only|solely|exclusively|nothing but|no one else|nobody else|no other artists?|stick (?:to|with)|keep it to)\b')
GENRE_REDIRECT = re.compile(r'(?:(?:switch|shift|change|move|transition|go)(?: the set)? '
                            r'(?:from .{1,60}? )?(?:to|into)|genre|new direction) (.+)')
CHRISTIAN_GENRES = frozenset(('christian','christian gospel','christian and gospel','christian contemporary',
                              'contemporary christian','christian pop','ccm'))
DIRECTED_GENRES = frozenset((*HOUSE_STYLES, *CHRISTIAN_GENRES, 'gospel', 'disco', 'funk', 'soul',
                            'pop', 'hip hop', 'r and b', 'techno', 'trance', 'drum and bass', 'garage'))


CatalogRef = tuple[str, str]


@dataclass(frozen=True)
class RelatedArtist:
    name: str
    artist_id: str
    source_url: str
    anchor: str = ''
    observed_at: datetime | None = None
    preferred_only: bool = False

    def public_seed_id(self):
        # Public artist radio binds the seed MBID in the URL. Opaque caller
        # hints and recording/release tag URLs cannot assert this edge.
        mbid = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
        if (not self.anchor or not self.name or len(self.name) > 95 or ';' in self.name
                or not isinstance(self.observed_at, datetime) or self.observed_at.utcoffset() is None
                or not timedelta(0) <= datetime.now(timezone.utc)-self.observed_at < timedelta(days=7)):
            return None
        match = re.fullmatch(r"https://api[.]listenbrainz[.]org/1/lb-radio/artist/("+mbid+r")(?:[?][^#]*)?",self.source_url or '')
        return match[1] if match and self.artist_id != match[1] and re.fullmatch(mbid,self.artist_id or '') else None


def artist_relation_cache():
    try:
        from hyphy_curator.artist_relations import ArtistRelationCache
    except ModuleNotFoundError as error:
        if error.name not in ('hyphy_curator','hyphy_curator.artist_relations'):
            raise
        return None
    return ArtistRelationCache()


@dataclass(frozen=True)
class PlaybackConstraints:
    unavailable_recordings: frozenset[CatalogRef] = frozenset()
    public_references: tuple[tuple[str, CatalogRef], ...] = ()
    handoff_tempo: tuple[float, float] | None = None


@dataclass(frozen=True)
class ArchiveNativeLookup:
    scope: tuple
    requested_at: float
    future: Future


def recording_ref(track):
    catalog = track.get('catalog') or {}
    provider, provider_id = catalog.get('provider'), catalog.get('track_id')
    if all(isinstance(value, str) and value.strip() for value in (provider, provider_id)):
        return provider, provider_id
    return 'hyphy-engine', track['id']


def requested_era(state):
    """Freeze the native set's release range and genre in discovery ownership."""
    era = state.get('rollingEra')
    if not isinstance(era, dict) or era.get('kind') != 'era':
        return None
    start = era.get('startYear')
    if type(start) is not int or not 1900 <= start <= 2100:
        return None
    end = era.get('endYear', min(2100, start + 9))
    if type(end) is not int or not start <= end <= 2100:
        return None
    genres = era.get('genres') or (era.get('genre'),)
    return start, end, tuple(genre for genre in genres if isinstance(genre, str) and genre.strip())


def requested_opening_genres(state):
    genres = state.get('curatorOpeningGenres')
    if (state.get('curatorGenrePhase') or genre_redirect.active(state)
            or not isinstance(genres, (list, tuple))):
        return ()
    return tuple(genre for genre in genres if isinstance(genre, str) and genre.strip())


def opening_style_hints(state):
    if any(state.get(key) for key in ('curatorOpeningGenres','rollingEra','curatorGenrePhase',
                                     'genreRedirect','genreTrajectory')):
        return frozenset()
    hints = state.get('curatorOpeningStyleHints')
    return frozenset(genre for genre in hints if isinstance(genre,str)) if isinstance(hints,(list,tuple)) else frozenset()


def curated_artist_name(value):
    if (isinstance(value,str) and 0<len(value.strip())<=120 and ';' not in value
            and all(character.isprintable() for character in value) and normalized(value)):
        return value.strip()
    return None


def unqualified_artist(state):
    artist = curated_artist_name(state.get('curatorOpeningArtist'))
    if not artist or any(state.get(key) for key in ('curatorOpeningGenres', 'rollingEra', 'curatorGenrePhase',
                                                    'genreRedirect', 'genreTrajectory')):
        return None
    direction = normalized(str(state.get('agentDirection') or '').replace('&', ' and '))
    literal_genre = re.sub(r'(?: (?:next|now|please|music))+$', '', direction)
    requested_house_style = style_for(direction)
    if (EXPLICIT_ROTATION_LIMIT.search(direction) or GENRE_REDIRECT.fullmatch(direction)
            or literal_genre in DIRECTED_GENRES
            or (state.get('curatorNamedOpener') is not True and requested_house_style
                and requested_house_style != style_for(artist))):
        return None
    return artist


def observed_house_genre(state, order, style):
    """Corroborate a native house label while the measured reserve can absorb discovery."""
    folder = (state.get('catalogFolder') or {}).get('id')
    index = state.get('index',-1)
    if (style != 'house' or not folder or len(order) < 2 or not state.get('entryCadence')
            or type(index) is not int or not 0 <= index < len(order)
            or len(order)-index-1 not in OBSERVED_GENRE_REFILL_RESERVE
            or requested_era(state) or requested_opening_genres(state) or state.get('curatorGenrePhase')
            or genre_redirect.active(state) or style_for(state.get('agentDirection'))):
        return None
    opener, tail = order[0], order[-1]
    genre = normalized(opener.get('genre'))
    initial_credit, tail_credit = credit(opener.get('artist')), credit(tail.get('artist'))
    if (not genre.endswith(' house') or style_for(genre) != style or normalized(tail.get('genre')) != genre
            or not initial_credit or not tail_credit or initial_credit & tail_credit or opener['id'] == tail['id']):
        return None
    for row in (opener, tail):
        engine = row.get('engine') or {}
        if (row.get('engineChecked') is not True or engine.get('folder_id') != folder
                or engine.get('selection_id') != recording_digest(row['id'], namespace='virtualdj')
                or not exact_native_catalog_reference(row['id'],row.get('catalog'))):
            return None
    return genre


def hint_scope(state, style, *, observed_genre=None):
    phase = state.get('curatorGenrePhase') or {}
    # The source tag and the inferred style belong to the same artist request.
    style = None if unqualified_artist(state) else style
    return (*playback_feedback_scope(state), dj_settings.selection_epoch(state), style, requested_era(state),
            requested_opening_genres(state), normalized(curated_artist_name(state.get('curatorOpeningArtist'))),
            observed_genre,
            phase.get('requestId'), phase.get('phaseIndex'), phase.get('genres'))


def exact_playback_constraints(state, order):
    """Build constraints only from exact local identities and current evidence."""
    folder = (state.get('catalogFolder') or {}).get('id')
    rows = {track['id']: track for track in (*state.get('candidates', ()), *order)}
    refs = {}
    for identity, row in rows.items():
        engine = row.get('engine') or {}
        digest = recording_digest(identity, namespace=engine.get('name'))
        if digest and digest == engine.get('selection_id') and (not folder or engine.get('folder_id') == folder):
            refs[identity] = recording_ref(row)
    aliases = {identity: reference for identity, reference in state.get('curatorRecordingLinks', ())
               if identity in refs}

    def known_refs(identity):
        return {refs[identity], aliases.get(identity, refs[identity])}

    unavailable = frozenset(ref for item in state.get('recordingAvailability', ())
                            if item.get('code') in KNOWN_UNAVAILABLE_CODES and item.get('trackId') in refs
                            for ref in known_refs(item['trackId']))
    return PlaybackConstraints(unavailable, tuple(sorted(aliases.items())),
                               tempo_planner.protected_handoff_tempo(state,order))


def hint_key(state, order, style):
    return (hint_scope(state, style, observed_genre=observed_house_genre(state,order,style)),
            tuple(row['id'] for row in order), exact_playback_constraints(state, order))


def phase_hint_current(previous, current):
    """One appended slot does not invalidate read-only leads in the same phase."""
    if not previous:
        return False
    old_scope, old_order, old_constraints = previous
    scope, order, constraints = current
    phase_request, _, _ = scope[-3:]
    return (phase_request is not None and old_scope==scope and old_constraints==constraints
            and len(order)==len(old_order)+1 and order[:-1]==old_order)


@dataclass
class SearchMemory:
    catalog: dict = field(default_factory=dict)
    searched_artists: set = field(default_factory=set)
    genre_pages: dict = field(default_factory=dict)
    genre_refresh_after: dict = field(default_factory=dict)
    lookup_retry_after: dict = field(default_factory=dict)
    search: object = None
    artist_direction: object = None

    def curator(self, brief, radio):
        from hyphy_curator.rolling import RollingCurator

        return RollingCurator(brief, radio, self.search, catalog=self.catalog, searched_artists=self.searched_artists,
                              genre_pages=self.genre_pages, genre_refresh_after=self.genre_refresh_after,
                              lookup_retry_after=self.lookup_retry_after)

    def position(self):
        return frozenset(self.searched_artists), self.genre_pages.copy(), self.genre_refresh_after.copy()

    def scheduled_lookup_due(self, now):
        return (
            any(now >= scheduled for scheduled in self.lookup_retry_after.values())
            or any(self.genre_pages.get(genre) is None and now >= scheduled
                   and now >= self.lookup_retry_after.get(f'genre:{genre}', now)
                   for genre, scheduled in self.genre_refresh_after.items())
        )


def public_lookup_receipt(attempts, order, relations, memory, before, excluded):
    """Project public search evidence without retaining locators or provider payloads."""
    from hyphy_curator.curation import GENRE_FAMILIES
    from hyphy_curator.opening import DANCE_STYLES, ERA_OPEN_STYLES

    artists = {normalized(row.name) for row in relations}
    genres = {normalized(name) for name in (*DANCE_STYLES, *ERA_OPEN_STYLES)}
    genres.update(normalized(name) for group in GENRE_FAMILIES.values() for name in group)
    for row in order:
        if exact_native_catalog_reference(row['id'], row.get('catalog')):
            artists.update(credited_names(row.get('artist')))
            artists.add(normalized(row.get('artist') or ''))
            genres.add(normalized(row.get('genre') or ''))
    for track in memory.catalog.values():
        if track.source in PUBLIC_LOOKUP_SOURCES:
            artists.update(normalized(name) for name in track.artists)
            genres.update(normalized(name) for name in track.genres)

    searches = []
    for attempt in attempts[:2]:
        status = attempt.get('status')
        candidates = attempt.get('candidates',0)
        if status not in PUBLIC_LOOKUP_STATUSES or type(candidates) is not int or not 0 <= candidates <= 30:
            continue
        kind = 'genre' if 'genre' in attempt else 'artist'
        term = attempt.get(kind)
        query = {'kind':kind}
        if (isinstance(term, str) and 0 < len(term) <= 120
                and all(char.isalnum() or char in " .,'’&()-+!" for char in term)
                and normalized(term) in (genres if kind == 'genre' else artists)):
            query['term'] = term
        if kind == 'genre' and type(attempt.get('page')) is int:
            query['page'] = attempt['page']
        providers = [{'source':row['provider'], 'status':row['status'], 'candidates':row['candidates']}
                     for row in attempt.get('providers', ())[:4]
                     if row.get('provider') in PUBLIC_LOOKUP_SOURCES and row.get('status') in PUBLIC_LOOKUP_STATUSES
                     and type(row.get('candidates')) is int and 0 <= row['candidates'] <= 30]
        searches.append({'query':query, 'status':status, 'candidates':candidates, 'providers':providers})

    return {'source':'public-catalog', 'attempts':searches,
            'returnedCandidates':sum(row['candidates'] for row in searches),
            'newCatalogCandidates':len(memory.catalog.keys()-before),
            'cachedCatalogCandidates':len(before),
            'excludedCatalogCandidates':sum(normalized(' '.join((*row.artists,row.title))) in excluded
                                            for row in memory.catalog.values())}


def lookup_activity_facts(receipt, proposed=0, fresh=0):
    if not receipt:
        return {}
    attempts = receipt['attempts']
    returned = receipt['returnedCandidates']
    status = {row['status'] for row in attempts}
    if fresh:
        outcome = 'eligible-leads'
    elif proposed:
        outcome = 'leads-already-searched'
    elif 'provider-error' in status and 'searched' not in status:
        outcome = 'providers-unavailable'
    elif returned and not receipt['newCatalogCandidates']:
        outcome = 'catalog-duplicates'
    elif returned or receipt['cachedCatalogCandidates']:
        outcome = 'no-eligible-leads'
    elif status == {'unsupported'}:
        outcome = 'query-unsupported'
    else:
        outcome = 'no-catalog-results' if attempts else 'no-new-lookup'
    return {'lookupReceipt':{**receipt, 'outcome':outcome, 'eligibleLeads':fresh,
                             'leadsAlreadySearched':proposed-fresh}}


def infer_artist_set_direction(seed, now, memory, constraints):
    from hyphy_curator.catalog import ArtistRadio
    from hyphy_curator.curation import RELEASE_GROUP_TAG, SetBrief, infer_direction

    if memory.artist_direction is not None:
        return ()
    brief = SetBrief(seed)
    empty = ArtistRadio('', seed, now, '', (), ())
    # Use one of the existing two source queries to establish the named
    # artist's genre. The untrusted opener tag does not contribute a vote.
    previous = frozenset(normalized(' '.join((*row.artists,row.title))) for row in memory.catalog.values())
    _, attempts = memory.curator(brief, empty).refill(now, search_budget=1, max_new_tracks=1,
                                                    excluded_queries=previous)
    # Different editions or featured-credit spellings of one named work
    # should not turn one genre observation into multiple artist votes.
    exact_public_recordings = tuple(replace(track, artists=(seed,)) for track in memory.catalog.values()
                                    if track.source == 'itunes-store'
                                    and normalized(seed) in track.credits
                                    and track.genre_evidence != RELEASE_GROUP_TAG
                                    and (not track.released_on or track.released_on <= now.date())
                                    and track.ref not in constraints.unavailable_recordings)
    direction = infer_direction(brief, exact_public_recordings)
    if direction.basis == 'artist-catalog':
        memory.artist_direction = direction
    return attempts


def propose(order, style, neighbors, *, memory, excluded, constraints=PlaybackConstraints(), phase_genres=(),
            requested_artist=None, infer_artist_genre=False, receipt=None, observed_genre=None,
            named_native_fallback=False, contributor_credits=EMPTY_CONTRIBUTORS):
    """Translate the full existing queue into a Hyphy Curator continuation brief."""
    from hyphy_curator.catalog import ArtistRadio, Recording
    from hyphy_curator.curation import GENRE_FAMILIES, Selection, SetBrief, SetDirection, SetProposal
    from hyphy_curator.sources import public_catalog_search
    from hyphy_curator.transition_evidence import PlaybackFeedback

    now = datetime.now(timezone.utc)
    seed_names = credited_names(order[0].get('artist'))
    requested_artist = curated_artist_name(requested_artist)
    infer_artist_genre = bool(infer_artist_genre and requested_artist and not phase_genres)
    if not (requested_artist or seed_names) or (not style and not infer_artist_genre):
        return ()
    verified = [row for row in neighbors if isinstance(row,RelatedArtist) and row.public_seed_id()]
    full_credit = str(order[0].get('artist') or '').strip()
    seed = requested_artist or (full_credit if any(normalized(row.anchor) == normalized(full_credit) for row in verified)
                               else next(iter(seed_names.values())))
    family = 'christian' if style in GENRE_FAMILIES['christian'] else style
    genres = phase_genres or GENRE_FAMILIES.get(family, (style,))
    handoff = constraints.handoff_tempo[0] if constraints.handoff_tempo else None
    brief = SetBrief(seed, (len(order) + 4) * 150, genres=genres)
    selections = []
    aliases = dict(constraints.public_references)
    for index, row in enumerate(order):
        source, identity = aliases.get(row['id'], recording_ref(row))
        bpm = handoff if handoff is not None and index == len(order)-1 else row.get('bpm')
        track = Recording(source, identity, row['title'], tuple(credited_names(row.get('artist')).values()), '',
                          (row['genre'],) if row.get('genre') else (), bpm,
                          version=row.get('remix'), camelot=row.get('camelot'))
        selections.append(Selection(track, index * 150, 150, ()))
    sourced = [row for row in verified if normalized(row.anchor) == normalized(seed)]
    if sourced:
        first = sourced[0]
        radio = ArtistRadio(first.public_seed_id(), seed, first.observed_at, first.source_url, (),
                            tuple((row.artist_id,row.name) for row in sourced if row.source_url == first.source_url))
    else:
        radio = ArtistRadio('', seed, now, '', (), tuple((name,name) for name in neighbors if isinstance(name,str)))
    if memory.search is None:
        memory.search = public_catalog_search()
    before = frozenset(memory.catalog) if receipt is not None else None
    profile_attempts = ()
    if infer_artist_genre:
        profile_attempts = infer_artist_set_direction(seed, now, memory, constraints)
        direction = memory.artist_direction or SetDirection('unresolved', (), brief.target_bpm)
        brief = replace(brief, genres=())
    else:
        direction = SetDirection('requested', genres, brief.target_bpm)
    prefix = SetProposal(brief, tuple(selections), 4 * 150, direction)
    curator = memory.curator(brief, radio)
    feedback = PlaybackFeedback(unavailable_recordings=constraints.unavailable_recordings)
    contributor_options = {}
    if contributor_credits.by_recording:
        evidence = contributor_credits.for_curator(order, (row.recording.ref for row in selections))
        if evidence:
            contributor_options['contributor_evidence'] = evidence
    plan, attempts = curator.refill(
        now, prefix=prefix, max_new_tracks=4, search_budget=2-len(profile_attempts), excluded_queries=excluded,
        playback_feedback=feedback, **contributor_options,
    )
    fallback_genres = genres if named_native_fallback and style else ()
    if not fallback_genres and observed_genre and not (infer_artist_genre and memory.artist_direction):
        fallback_genres = (observed_genre,)
    if len(plan.selections)==len(order) and fallback_genres and not phase_genres:
        observed = SetDirection('native-rolling-genre',fallback_genres,brief.target_bpm)
        plan, _ = curator.refill(now,prefix=replace(prefix,direction=observed),max_new_tracks=4,search_budget=0,
                                 excluded_queries=excluded,playback_feedback=feedback,**contributor_options)
    attempts = (*profile_attempts, *attempts)
    if receipt is not None:
        try:
            receipt.update(public_lookup_receipt(attempts,order,verified,memory,before,excluded))
        except (AttributeError, KeyError, RuntimeError, TypeError, ValueError) as exc:
            LOG.debug('Public lookup receipt unavailable: %s',type(exc).__name__)
    overflow = max(0, len(memory.catalog) - CATALOG_CACHE_LIMIT)
    for key in tuple(memory.catalog)[:overflow]:
        del memory.catalog[key]
    if len(plan.selections) == len(order) and attempts and all(row['status'] == 'provider-error' for row in attempts):
        raise RuntimeError('Catalog provider unavailable')
    return tuple({'artist':', '.join(row.recording.artists), 'title':row.recording.title,
                  'version':row.recording.version, 'public_reference':row.recording.ref,
                  'source_url':row.recording.source_url, 'genres':row.recording.genres}
                 for row in plan.selections[len(order):])


def curator_artist_concentration():
    """Find the optional whole-set ranking signal at the Curator boundary."""
    try:
        from hyphy_curator import curation
    except ModuleNotFoundError as error:
        if error.name != 'hyphy_curator':
            raise
        return None
    return getattr(curation,'artist_concentration_penalty',None)


def propose_native_genre(order, genres, *, folder, tempo, max_shift, candidates=(), crate=None,
                         excluded=(), unavailable_ids=(), constraints=PlaybackConstraints(),
                         contributor_credits=EMPTY_CONTRIBUTORS):
    """Offer same-genre native observations as bounded search leads."""
    from hyphy_curator.curation import valid_bpm
    from hyphy_curator.opening import OpeningBrief, opening_genre_matches
    from hyphy_engine.curated_opening import NATIVE_DISCO_COMPOSITE, catalog_evidence, rolling_native_genre_tags

    sources = [exact_native_catalog_reference(row['id'], row.get('catalog')) for row in reversed(order)
               if (row.get('engine') or {}).get('folder_id') == folder]
    source = next((reference[0] for reference in sources if reference), None)
    if not (folder and source):
        return ()
    brief = OpeningBrief(genres=genres)
    previous = credit(order[-1].get('artist'))
    history = work_history(order)
    used = {recording_ref(row) for row in order} | constraints.unavailable_recordings
    limit = max_shift if type(max_shift) in (int, float) and 0 <= max_shift <= 8 else 8
    window = tempo_planner.native_recording_tempo_window(tempo,limit) if valid_bpm(tempo) else None

    def eligible(track):
        artist = ', '.join(track.artists)
        return (track.ref[0] == source and track.ref not in used
                and opening_genre_matches(genres, track.genres) and not (previous & credit(artist))
                and normalized(f'{artist} {track.title}') not in excluded
                and not repeats_work({'title':track.title, 'artist':artist, 'remix':track.version}, history)
                and valid_bpm(track.bpm) and (window is None or window[0] <= track.bpm <= window[1]))

    aliases = (NATIVE_DISCO_COMPOSITE,) if brief.genres == ('disco',) else ()
    records = catalog_evidence(crate, brief, candidates, excluded_ids=unavailable_ids, style_aliases=aliases)
    if aliases:
        records = tuple(replace(track,genres=tuple(dict.fromkeys(
            evidence for tag in track.genres for evidence in rolling_native_genre_tags(brief.genres,tag))))
            for track in records if track.ref[0] == source)
    concentration = curator_artist_concentration()
    appearances = Counter(name for row in order for name in credit(row.get('artist'))) if concentration else None
    contributors = contributor_credits.exposure(order) if contributor_credits.by_recording else Counter()
    ranked = sorted((track for track in records if eligible(track)), key=lambda track: (
        not camelot_compatible(order[-1].get('camelot'), track.camelot),
        concentration(appearances, credit(', '.join(track.artists)), len(order)) if concentration else 0,
        (abs(track.bpm - tempo) if valid_bpm(tempo) else 0) + contributor_credits.penalty(track.ref, contributors),
    ))
    return tuple({'artist':', '.join(track.artists), 'title':track.title, 'version':track.version,
                  'native_reference':track.ref, 'genres':track.genres} for track in ranked[:3])


def propose_era(order, era, *, tempo, max_shift, candidates=(), crate=None, excluded=(),
                unavailable_ids=(), constraints=PlaybackConstraints()):
    """Find dated successors without importing modern artist-radio candidates."""
    from hyphy_curator.curation import valid_bpm
    from hyphy_curator.opening import OpeningBrief, recommend_opening
    from hyphy_engine.curated_opening import catalog_evidence

    start, end, genres = era
    # Keep the same catalog query as an opener without a requested genre.
    # Musical fit is checked against the measured playing deck below.
    brief = OpeningBrief(genres=genres, start_year=start, end_year=end)
    aliases = dict(constraints.public_references)
    unavailable_refs = constraints.unavailable_recordings | frozenset(
        ref for row in order for ref in (recording_ref(row), aliases.get(row['id'], recording_ref(row))))
    previous = credit(order[-1].get('artist'))
    used_titles = {normalized(row.get('title')) for row in order}
    history = work_history(order)
    target = tempo if type(tempo) in (int, float) and isfinite(tempo) and 40 <= tempo <= 300 else None
    limit = max_shift if type(max_shift) in (int, float) and 0 <= max_shift <= 8 else 8
    window = tempo_planner.native_recording_tempo_window(target,limit) if target is not None else None

    def eligible(track):
        artist = ', '.join(track.artists)
        artists = credit(artist)
        bpm = track.bpm
        return (track.ref not in unavailable_refs and normalized(track.title) not in used_titles
                and bool(artists) and not previous & artists
                and normalized(f'{artist} {track.title}') not in excluded
                and not repeats_work({'title':track.title,'artist':artist,'remix':track.version}, history)
                and (window is None or not valid_bpm(bpm) or window[0] <= bpm <= window[1]))

    native = catalog_evidence(crate, brief, candidates, excluded_ids=unavailable_ids)
    leads = recommend_opening(brief, evidence=tuple(track for track in native if eligible(track)),
                             limit=3, eligible=eligible, historical_pages=4)
    return tuple({'artist':', '.join(lead.artists), 'title':lead.title, 'version':lead.version,
                  'public_reference':lead.reference, 'source_url':lead.source_url, 'recording_lead':lead}
                 for lead in leads)


class HyphyCuratorRefill:
    def __init__(self, lookup=propose, *, enabled=None, clock=monotonic, wall_clock=None, artist_relations=None):
        self.enabled = setting('HYPHY_CURATOR', os.getenv('AFTERHOURS_ALGORHYTHM')) == '1' if enabled is None else enabled
        self.contributor_credits = ContributorCreditCache(setting('CURATOR_CONTRIBUTOR_EVIDENCE') if self.enabled else None)
        self.lookup = lookup
        self.clock = clock
        self.wall_clock = wall_clock or (lambda: datetime.now(timezone.utc))
        self.key = None
        self.future = None
        self.lookup_receipt = {}
        self.pending_key = None
        self.reported = False
        self.scope = None
        self.memory = None
        self.requested_at = -float('inf')
        self.requested_command = None
        self.requested_plan = None
        self.requested_exclusions = frozenset()
        self.requested_native_only = False
        self.archive_native_lookup = None
        self.search_position = None
        self.artist_relations = artist_relations if artist_relations is not None else artist_relation_cache() if self.enabled else None
        self.relation_worker = None
        self.relation_requested_at = -float('inf')

    def related_artists(self, anchors, *, preferred=()):
        """Read Curator's verified artist cache and refresh it off the playback worker."""
        cache = self.artist_relations
        if not self.enabled or cache is None:
            return ()
        names = {}
        for track in anchors:
            artist = str(track.get('artist') or '').strip()
            if artist and len(artist) <= 120:
                # Try the complete display credit first, including band names
                # that use an ampersand. Individual co-credits can warm next.
                names.setdefault(normalized(artist),artist)
                for key, name in credited_names(artist).items():
                    names.setdefault(key,name)
        original_keys = tuple(key for key in tuple(names)[:4] if key)
        # Keep the original cache budget and result order. Explore one display
        # credit per preferred recording separately so a collaboration cannot
        # replace the ready fallback reads with its individual credits.
        preferred_keys = tuple(dict.fromkeys(key for track in preferred
            if (key := normalized(track.get('artist'))) and key in names))[:4]
        views = {key:cache.get(names[key]) for key in dict.fromkeys((*original_keys,*preferred_keys))}

        def edges(keys):
            results = {}
            for key in keys:
                view = views[key]
                if view.status=='ready' and view.radio is not None:
                    for artist_id, name in view.radio.related_artists:
                        name_key = normalized(name)
                        if name_key and name_key not in names and 0 < len(name) <= 95 and ';' not in name:
                            edge = RelatedArtist(name,artist_id,view.radio.source_url,names[key],getattr(view.radio,'observed_at',None))
                            results.setdefault(name_key,edge)
            return tuple(results.values())[:12]

        fallback = edges(original_keys)
        now = self.clock()
        if (now-self.relation_requested_at >= RETRY_INTERVAL
                and (self.relation_worker is None or not self.relation_worker.is_alive())):
            missing = next((names[key] for key in original_keys if views[key].status=='missing'),None)
            if missing and fallback:
                # Spend only an already available refresh slot on exploration.
                # A cold fallback keeps its original first request.
                missing = next((names[key] for key in preferred_keys if views[key].status=='missing'),missing)
            if missing:
                def refresh():
                    try:cache.refresh(missing)
                    except Exception as error:
                        LOG.debug('Curator artist relations unavailable: %s',type(error).__name__)

                self.relation_requested_at = now
                self.relation_worker = Thread(target=refresh,name='hyphy-curator-artist-relations',daemon=True)
                self.relation_worker.start()
        return (*fallback,*(replace(edge,preferred_only=True) for edge in edges(preferred_keys) if edge not in fallback))

    def suggest_opening_artist(self, name):
        if not self.enabled:
            return None
        from hyphy_curator.artist_identity import opening_artist_evidence
        return opening_artist_evidence(name)

    def pending_hints(self, state, order, style):
        """Whether this set has requested hints it hasn't consumed yet."""
        if (not self.enabled or state.get('playlistOwnsQueue') or self.requested_native_only or self.pending_key is None
                or not 0 <= self.clock() - self.requested_at < PENDING_LOOKUP_SECONDS):
            return False
        key = hint_key(state, order, style)
        return self.pending_key == key or phase_hint_current(self.pending_key,key)

    def ready_reserved_hints(self, state, order, style, *, searched=()):
        """Read only the completed result already owned by this exact reservation."""
        if (self.future is None or not self.future.done() or self.key is None
                or self.key[0]!=self.pending_key or not self.pending_hints(state,order,style)):
            return (), None
        try:
            rows = self.future.result()
        except Exception:
            rows = ()
        excluded = frozenset(searched)
        fresh = tuple(row for row in rows if normalized(f"{row['artist']} {row['title']}") not in excluded)
        return fresh, self.requested_at+PENDING_LOOKUP_SECONDS

    def ready_native_hints(self, state, order, style, *, refresh_candidates=(), activity=None,
                           report_pending=False):
        """Read exact native leads, optionally using None before a current ranking completes."""
        pending = None if report_pending else ()
        command = ((state.get('copilot') or {}).get('command') or {}).get('id')
        if (not self.enabled or state.get('playlistOwnsQueue') or not self.key or self.key[0] != hint_key(state,order,style)
                or self.requested_command != command
                or self.future is None or not self.future.done()):
            return pending
        age = self.clock()-self.requested_at
        if not 0 <= age < PENDING_LOOKUP_SECONDS:
            if (refresh_candidates and PENDING_LOOKUP_SECONDS <= age < float('inf')
                    and state.get('entryCadence') and len(requested_opening_genres(state)) == 1):
                self.hints(state,order,style,(),activity=activity,_native_candidates=refresh_candidates)
            return pending
        try:
            rows = self.future.result()
        except Exception:
            return ()
        # A failed browser query does not invalidate a corroborated native ID.
        return tuple(row for row in rows if isinstance(row,dict) and row.get('native_reference'))[:3]

    def archive_native_lookup_status(self, scope):
        """Tell one caller whether the shared archive worker holds its lookup."""
        lookup = self.archive_native_lookup
        if lookup is None:
            return 'available'
        if lookup.scope == scope and 0 <= self.clock()-lookup.requested_at < PENDING_LOOKUP_SECONDS:
            return 'complete' if lookup.future.done() else 'pending'
        return 'available' if lookup.future.done() else 'busy'

    def completed_archive_native_hints(self, scope):
        """Poll a particular read-only lookup without starting any more work."""
        lookup = self.archive_native_lookup
        if (lookup and lookup.scope == scope and lookup.future.done()
                and 0 <= self.clock()-lookup.requested_at < PENDING_LOOKUP_SECONDS):
            return lookup.future.result()
        return ()

    def ready_archive_native_hints(self, state, order, *, scope, provider, crate, max_shift, excluded_ids):
        """Return ranked exact archived facts only from a completed discovery worker."""
        genres = requested_opening_genres(state)
        if not self.enabled or state.get('playlistOwnsQueue') or not order or len(genres)!=1 or not scope:
            return ()
        lookup = self.archive_native_lookup
        now = self.clock()
        if lookup:
            if not lookup.future.done():
                return ()
            if lookup.scope == scope and 0 <= now-lookup.requested_at < PENDING_LOOKUP_SECONDS:
                return lookup.future.result()
        folder = state['catalogFolder']['id']
        constraints = exact_playback_constraints(state,order)
        tempo,max_shift = constraints.handoff_tempo or (state.get('quickTargetBpm') or order[-1]['bpm'],max_shift)
        order = tuple({**row,'catalog':dict(row.get('catalog') or {})} for row in order)
        excluded_ids = frozenset(excluded_ids)
        future = Future()
        self.archive_native_lookup = ArchiveNativeLookup(scope,now,future)

        def work():
            try:
                from hyphy_engine.curated_opening import NATIVE_DISCO_COMPOSITE

                style_labels = (*genres,NATIVE_DISCO_COMPOSITE) if genres==('disco',) else genres
                native_rows = crate.opening_style_evidence(style_labels,native_scope=(folder,provider),
                                                          excluded_ids=excluded_ids)
                # Catalog snapshots default to playback_verified=False. Exact
                # availability evidence supplies exclusions for this lookup.
                leads = propose_native_genre(order,genres,folder=folder,tempo=tempo,max_shift=max_shift,
                                             candidates=native_rows,unavailable_ids=excluded_ids,constraints=constraints,
                                             contributor_credits=self.contributor_credits.refresh())
                wanted = {}
                for lead in leads:
                    ref = lead['native_reference']
                    identity = native_recording_id(ref)
                    if identity and ref[0]==provider and identity not in excluded_ids:
                        wanted.setdefault(identity,lead)
                records = crate.read_exact_metadata(tuple(wanted))
                rows = tuple((wanted[row['id']],row) for row in records)
            except Exception as exc:
                LOG.debug('Archived native metadata unavailable: %s',type(exc).__name__)
                rows = ()
            future.set_result(rows)

        Thread(target=work,name='hyphy-engine-native-archive-refill',daemon=True).start()
        return ()

    def retire_pending_hints(self):
        """Discard this result without overlapping workers that share search memory."""
        if self.pending_key is not None:
            self.pending_key = None
            self.key = None

    def renew_expired_hints(self, state, order, style, *, activity=None, searched=(), crate=None):
        """Start a new request only for the exact expired reservation."""
        key = hint_key(state, order, style)
        age = self.clock() - self.requested_at
        command = ((state.get('copilot') or {}).get('command') or {}).get('id')
        plan = (state.get('executionPlan') or {}).get('id')
        if (not self.enabled or state.get('playlistOwnsQueue') or self.requested_native_only or self.pending_key != key
                or self.requested_command != command or self.requested_plan != plan
                or not PENDING_LOOKUP_SECONDS <= age < float('inf')):
            return None
        # An expired worker may still be mutating its private pagination cache.
        # The replacement cannot see its results or share any of that memory.
        self.retire_pending_hints()
        self.future = None
        self.scope = None
        self.hints(state, order, style, (), activity=activity, searched=searched, crate=crate)
        return self.future

    def artist_genres(self, state):
        """Expose only corroborated styles owned by the current artist request."""
        command = ((state.get('copilot') or {}).get('command') or {}).get('id')
        if (unqualified_artist(state) and self.scope == hint_scope(state, None)
                and self.requested_command == command and self.memory.artist_direction):
            return self.memory.artist_direction.genres
        return ()

    def hints(self, state, order, style, neighbors, *, activity=None, searched=(), crate=None, _native_candidates=None,
              observe_opener=False):
        era = requested_era(state)
        genres = requested_opening_genres(state)
        artist_scope = unqualified_artist(state)
        if not self.enabled or state.get('playlistOwnsQueue') or not order or not (style or era or artist_scope):
            return ()
        key = hint_key(state, order, style)
        _, _, constraints = key
        scope = hint_scope(state,style)
        renewing_native = _native_candidates is not None
        neighbors = () if era else tuple(neighbors)
        excluded = frozenset(searched)
        now = self.clock()
        command = ((state.get('copilot') or {}).get('command') or {}).get('id')
        owns_artist_profile = not artist_scope or self.requested_command == command
        if self.future is not None:
            plan = state.get('executionPlan') or {}
            if (self.pending_key == key and self.requested_plan is None and self.requested_command == command
                    and plan.get('applied') is True):
                # A read-only prefetch may precede the opening cue plan. Bind
                # its retry lease once the same run has a measured plan.
                self.requested_plan = plan.get('id')
            if not self.future.done():
                return ()
            same_owner = self.key and self.key[0] == key and self.requested_command == command
            if (self.requested_native_only and same_owner
                    and 0 <= now-self.requested_at < PENDING_LOOKUP_SECONDS
                    and not self.future.cancelled() and self.future.exception() is None and self.future.result()):
                return ()  # A native-only result belongs to the muted preparation route.
            prior = self.key[0] if self.key else None
            phase_append = 0 <= now-self.requested_at < PENDING_LOOKUP_SECONDS and phase_hint_current(prior,key)
            if (owns_artist_profile and not (renewing_native or self.requested_native_only)
                    and (self.key == (key,neighbors) or phase_append)):
                self.pending_key = None
                lookup_due = self.memory.scheduled_lookup_due(self.wall_clock())
                receipt = self.lookup_receipt if self.requested_command == command else {}
                try:
                    rows = self.future.result()
                except Exception:
                    if activity and not self.reported:
                        facts = lookup_activity_facts(receipt)
                        message = LOOKUP_NO_MATCH_TEXT.get(facts.get('lookupReceipt',{}).get('outcome'),
                            'Background catalog lookup is unavailable. Hyphy Engine can continue searching its crate.')
                        activity(message,'hyphy-curator-discovery',stage='unavailable',**facts)
                        self.reported = True
                    if (now - self.requested_at < RETRY_INTERVAL
                            or (self.memory.lookup_retry_after and not lookup_due)):
                        return ()
                else:
                    if phase_append:
                        # The new recording may be one of the old leads. Its
                        # queue position is already owned, even if unplayed.
                        tail = order[-1]
                        excluded = excluded | {normalized(f"{tail['artist']} {tail['title']}")}
                    fresh = tuple(row for row in rows if normalized(f"{row['artist']} {row['title']}") not in excluded)
                    if activity and not self.reported:
                        count = len(fresh)
                        facts = lookup_activity_facts(receipt,len(rows),count)
                        message = (
                            f'Found {count} catalog {"lead" if count == 1 else "leads"} for Hyphy Engine to verify.'
                            if count else LOOKUP_NO_MATCH_TEXT.get(facts.get('lookupReceipt',{}).get('outcome'),
                                'No new matches from the background lookup. Hyphy Engine can check other sources.')
                        )
                        activity(message,'hyphy-curator-discovery',stage='leads' if count else 'no-match',**facts)
                        self.reported = True
                    searched_more = self.memory.position() != self.search_position
                    hold = (not rows and not searched_more and not lookup_due) or now - self.requested_at < RETRY_INTERVAL
                    if fresh or (hold and not ((era or genres) and excluded != self.requested_exclusions)):
                        return fresh
        if self.scope != scope or not owns_artist_profile:
            self.scope, self.memory = scope, SearchMemory()
        self.key = (key,neighbors)
        self.pending_key = key
        self.requested_at = now
        self.requested_command = command
        self.requested_plan = (state.get('executionPlan') or {}).get('id')
        self.requested_exclusions = excluded
        self.requested_native_only = renewing_native
        self.search_position = self.memory.position()
        self.reported = False
        self.future = future = Future()
        self.lookup_receipt = receipt = {}
        snapshot = tuple({**row, 'catalog':dict(row.get('catalog') or {})} for row in order)
        neighbor_snapshot = tuple(neighbors)
        memory = self.memory
        phase_genres = (state.get('curatorGenrePhase') or {}).get('genres')
        phase_options = {'phase_genres':phase_genres or genres} if phase_genres or genres else {}
        if self.lookup is propose:
            phase_options['receipt'] = receipt
            if observed_genre := observed_house_genre(state,order,style):
                phase_options['observed_genre'] = observed_genre
        if requested_artist := curated_artist_name(state.get('curatorOpeningArtist')):
            phase_options['requested_artist'] = requested_artist
        if artist_scope and self.lookup is propose:
            phase_options['infer_artist_genre'] = True
            tail = snapshot[-1]
            folder = (state.get('catalogFolder') or {}).get('id')
            engine = tail.get('engine') or {}
            if (state.get('curatorNamedOpener') is True and folder and engine.get('folder_id') == folder
                    and exact_native_catalog_reference(tail['id'],tail.get('catalog'))
                    and engine.get('selection_id') == recording_digest(tail['id'],namespace='virtualdj')):
                phase_options['named_native_fallback'] = True
        if era or genres:
            candidates = tuple(state.get('candidates', ()) if not renewing_native else _native_candidates)
            unavailable = frozenset(row['trackId'] for row in state.get('recordingAvailability', ())
                                    if row.get('code') in KNOWN_UNAVAILABLE_CODES)
            if genres and not era:
                unavailable |= frozenset(state.get('draftPreparationMissIds', ()))
            tempo,max_shift = constraints.handoff_tempo or (state.get('quickTargetBpm') or snapshot[-1].get('bpm'),
                                                          state.get('maxTempoShift',8))
            folder = (state.get('catalogFolder') or {}).get('id')

        def work():
            try:
                if era:
                    rows = propose_era(snapshot, era, tempo=tempo, max_shift=max_shift, candidates=candidates,
                                       crate=crate, excluded=excluded, unavailable_ids=unavailable,
                                       constraints=constraints)
                else:
                    credits = self.contributor_credits.refresh()
                    credit_options = {'contributor_credits':credits} if credits.by_recording else {}
                    rows = propose_native_genre(snapshot, genres, folder=folder, tempo=tempo, max_shift=max_shift,
                        candidates=candidates, crate=crate, excluded=excluded, unavailable_ids=unavailable,
                        constraints=constraints, **credit_options) if genres else ()
                    if not rows and not renewing_native:
                        if self.lookup is propose:
                            phase_options.update(credit_options)
                        rows = self.lookup(snapshot, style, neighbor_snapshot, memory=memory, excluded=excluded,
                                           constraints=constraints, **phase_options)
                future.set_result(rows)
            except Exception as exc:
                LOG.debug('Hyphy Curator lookup unavailable: %s', type(exc).__name__)
                future.set_exception(exc)
            if observe_opener:
                # Publish the successor result first. Opening context cannot hold the next cue.
                try:
                    from hyphy_engine.curated_opening import observe_native_opener

                    observe_native_opener(snapshot[0])
                except Exception as exc:
                    LOG.debug('Hyphy Curator opener context unavailable: %s', type(exc).__name__)

        Thread(target=work, name='hyphy-engine-hyphy-curator-refill', daemon=True).start()
        if activity:
            if renewing_native:
                activity('Ranking exact catalog recordings for fresh cue preparation.',
                         'hyphy-curator-discovery', stage='native-reference-refresh')
            else:
                message = 'Checking same-era tracks to refill the queue.' if era else 'Checking related tracks to refill the queue.'
                activity(message, 'hyphy-curator-discovery', stage='searching')
        return ()
