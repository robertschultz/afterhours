"""Append compatible recordings within the running set's native worker."""
from collections import Counter
from dataclasses import dataclass, field
from itertools import combinations
from time import monotonic
import logging
import re

from hyphy_engine import copilot_commands, curated_opening, deck_rotation, dj_settings, genre_redirect, genre_trajectory, tempo_planner
from hyphy_engine.catalog import DiscoveryHints, NoDiscovery, locator_digest, recording_id
from hyphy_engine.contributor_credits import ContributorCreditCache, EMPTY_CONTRIBUTORS, exact_ref
from hyphy_engine.curation_feedback import playback_feedback_scope
from hyphy_engine.hyphy_curator_refill import (CHRISTIAN_GENRES, DIRECTED_GENRES, EXPLICIT_ROTATION_LIMIT, GENRE_REDIRECT,
    RelatedArtist, curated_artist_name, curator_artist_concentration, hint_key, opening_style_hints, requested_era, requested_opening_genres,
    unqualified_artist)
from hyphy_engine.native_sources import SOURCES, catalog_reference, exact_native_catalog_reference
from hyphy_engine.dj_bridge import BridgeError
from hyphy_engine.dj_discovery import DISCOVERY, HOUSE_STYLES, credit, credited_names, normalized, rank_candidates, set_slot, style_for
from hyphy_engine.playback_requests import matches_opening_selector, normalized_intent
from hyphy_engine.queue_eligibility import (automatic_measured_fit_miss, automatic_scan_miss, ordinary_tail_scope,
                                            requires_distinct_artist_rotation, unprotected_automatic_choice)
from hyphy_engine.queue_planning import finite, transition_cost
from hyphy_engine.vdj_discovery import (RELATED_PREFETCH_START_SECONDS, RELATED_PREFETCH_YIELD_SECONDS, TIMED_CATALOG_RESERVE_SECONDS,
                                        RollingCatalogRevoked, ordinary_tail_catalog_witness, related_catalog_witness,
                                        timed_catalog_identity, timed_catalog_scope, timed_refill_allowed,
                                        timed_reserve_catalog_witness, timed_reserve_provider, timed_reserve_scope)
from hyphy_engine.vdj_mixing import camelot_compatible
from hyphy_engine.vdj_session import TempoFitError, TimedRefillRevoked, song_identity
from hyphy_engine.track_metadata import repeats_work, work_credits, work_history


LOG = logging.getLogger(__name__)
MAX_VERIFIED_REFERENCES = 128
NATIVE_MISSES_BEFORE_FALLBACK = 2
EXPLICIT_GENRE_HISTORY = 12
NATIVE_GENRE_PAGE_COOLDOWN = 8
EXPLICIT_RESERVE_WITNESS_SECONDS = 120
ORDINARY_RELATED_SEARCH_SECONDS = 4
ORDINARY_RELATED_MAX_ROWS = 4
RECENT_ARTIST_TRACKS = 4
TIMED_ARTIST_SEARCH_SECONDS = 4
ORDINARY_TAIL_CATALOG_SECONDS = 8
EXPLICIT_TAIL_RETRY_BUDGET = TIMED_CATALOG_RESERVE_SECONDS + ORDINARY_TAIL_CATALOG_SECONDS
EXPLICIT_TAIL_RETRY_PAGES = 4
EXHAUSTED_GENRE_ARCHIVE_SECONDS = 4
EXPLICIT_RESERVE_BOOTSTRAP_SECONDS = RELATED_PREFETCH_YIELD_SECONDS + ORDINARY_TAIL_CATALOG_SECONDS
ORDINARY_TAIL_CATALOG_ROWS = 12
GENRE_REDIRECT_SECONDS = 5
TRAJECTORY_MEMBER_PROBE_SECONDS = 5
GENRE_REDIRECT_QUERIES = 2
GENRE_REDIRECT_CATALOG_ROWS = 16
UNSPECIFIED_GENRES = frozenset(('', 'other', 'unknown', 'music', 'dance', 'electronic', 'dance electronic',
                               'dance and electronic', 'various', 'uncategorized'))
ARTIST_ONLY_SUFFIX = re.compile(r' (?:only|exclusively|(?:and )?(?:no one else|nobody else|no other artists?))$')
ARTIST_ONLY_PREFIX = re.compile(r'^(?:only |solely |exclusively |nothing but |stick (?:to|with) |keep it to )')
PERFORMER_ONLY_SUFFIX = re.compile(r' (?:no one else|nobody else|no other artists?)$')
PLAY_REQUEST_PREFIX = re.compile(r'^(?:play|start playing|put on) ')
PERFORMER_PREFIX = re.compile(r'^(?:artist |(?:some )?(?:music|tracks|songs|recordings) (?:by|from) )')


def discovery_style(state, order):
    requested = style_for(state.get('agentDirection'))
    opening = normalized(order[0].get('genre'))
    latest = order[-1].get('genre')
    if requested:
        return requested
    if opening and opening not in ('dance', 'electronic', 'music', 'unknown'):
        return opening
    return style_for(latest) or normalized(latest)


def timed_genre(genre):
    """Retain only specific, native recording genres and equivalent catalog labels."""
    label = normalized(str(genre or '').replace('&',' and '))
    if label in UNSPECIFIED_GENRES:
        return ''
    if label in CHRISTIAN_GENRES:
        return 'christian and gospel'
    return style_for(label) or label


def requested_genre(state):
    """Extract the normalized genre and whether the operator explicitly asked to steer."""
    direction = normalized(str(state.get('agentDirection') or '').replace('&', ' and '))
    redirect = GENRE_REDIRECT.fullmatch(direction)
    genre = redirect[1] if redirect else direction
    genre = re.sub(r'(?: (?:next|now|please|music))+$', '', genre)
    return genre, bool(redirect)


def ordinary_requested_style(state):
    direction, redirect = requested_genre(state)
    return direction if redirect or direction in DIRECTED_GENRES else ''


def ordinary_style(state, order, requested_style):
    if requested_style:
        return requested_style
    tail = order[-1]
    if state['setlist'].get('sourceById', {}).get(tail['id']) == 'operator':
        return timed_genre(tail.get('genre')) or discovery_style(state,order)
    return discovery_style(state,order)


def ordinary_curator_allowed(state):
    control = state['copilot']
    return (not state.get('resumeBlocked') and not control.get('held')
            and (control.get('command') or {}).get('status') != 'pending')


def timed_style(state, tail, direction_limit=None):
    """Honor the verified genre or explicit redirect before using the tail label."""
    if direction_limit and direction_limit.kind == 'genre':
        return timed_genre(direction_limit.subject)
    genre, redirect = requested_genre(state)
    if genre in DIRECTED_GENRES:
        return timed_genre(genre)
    return '' if redirect else timed_genre(tail.get('genre'))

def discovery_tempo_window(state, order, handoff):
    if handoff is not None:
        return tempo_planner.native_recording_tempo_window(*handoff)
    target = state.get('quickTargetBpm') or order[-1]['bpm']
    return max(40,target*.90), min(300,target*1.11)

def discovery_genre_tempo(state, order):
    handoff = tempo_planner.protected_handoff_tempo(state,order)
    return handoff, discovery_tempo_window(state,order,handoff)


@dataclass(frozen=True)
class TimedDirectionLimit:
    kind: str
    subject: str

    def matches(self, recording, *, discovery=False):
        artist = normalized(recording.get('artist'))
        genre = normalized(recording.get('genre'))
        if self.kind == 'artist':
            return artist == self.subject
        if self.kind == 'genre':
            return genre == self.subject
        return discovery and (artist == self.subject or genre == self.subject.removesuffix(' music'))


def timed_direction_limit(direction, native_rows):
    """Resolve an exclusive request with native evidence or explicit performer wording."""
    value = normalized(normalized_intent(direction))
    subject, exclusive = ARTIST_ONLY_SUFFIX.subn('', value)
    subject, front = ARTIST_ONLY_PREFIX.subn('', subject)
    subject = PLAY_REQUEST_PREFIX.sub('', subject)
    subject, after_request = ARTIST_ONLY_PREFIX.subn('', subject)
    if not (exclusive or front or after_request):
        return None
    artist_phrase = PERFORMER_PREFIX.match(subject)
    if artist_phrase:
        subject = subject[artist_phrase.end():]
    if not subject:
        return None
    if PERFORMER_ONLY_SUFFIX.search(value) or artist_phrase:
        return TimedDirectionLimit('artist', subject)
    genre = subject.removesuffix(' music')
    if any(normalized(row.get('genre')) == genre for row in native_rows):
        return TimedDirectionLimit('genre', genre)
    if any(normalized(row.get('artist')) == subject for row in native_rows):
        return TimedDirectionLimit('artist', subject)
    return TimedDirectionLimit('unresolved', subject)


def timed_catalog_recording(track, folder, family, namespace, *, requested=()):
    """Check exact current catalog metadata without claiming playable audio."""
    if requested:
        return (timed_catalog_identity(track,folder,namespace) and not curated_opening.short_or_overlong(track)
                and curated_opening.rolling_native_genre_matches(requested,track))
    genre = timed_genre(track.get('genre'))
    return bool(family and timed_catalog_identity(track,folder,namespace)
                and (genre == family or family == 'house' and genre in HOUSE_STYLES))


def exact_catalog_provider(track):
    ref = exact_native_catalog_reference(track['id'],track.get('catalog'))
    return ref[0] if ref else None


def named_opener_provider(state, tail, folder, namespace):
    if state.get('curatorNamedOpener') is True and unqualified_artist(state) and timed_catalog_identity(tail,folder,namespace):
        return exact_catalog_provider(tail)
    return None


def artist_matches(track, name):
    expected = normalized(name)
    actual = track.get('artist')
    return bool(expected and (expected==normalized(actual) or expected in credit(actual)))


def relation_anchors(state, tracks):
    artist = curated_artist_name(state.get('curatorOpeningArtist'))
    return ({'artist':artist},*tracks) if artist else tuple(tracks)


NATIVE_FALLBACK_GENRES = frozenset(map(timed_genre, DIRECTED_GENRES))


def ordinary_families(label):
    """Only identifiable recording styles can establish a conflict."""
    genre = timed_genre(label)
    if not genre:
        return set()
    families = set(genre.split()) & {
        'house','christian','gospel','pop','rock','disco','funk','boogie','soul','jazz','techno',
        'trance','garage','country','folk','classical','metal','punk','reggae','noise',
    }
    for phrase in ('hip hop','r and b','drum and bass'):
        if phrase in genre:
            families.add(phrase)
    if families & {'christian','gospel'}:
        families.update(('christian','gospel'))
    if families & {'funk','disco','boogie'}:
        families.add('disco')
    return families


def ordinary_affinity(track, style, anchors, relations):
    """Keep fuzzy catalog hits from substituting for a grounded artist connection."""
    artist = track.get('artist')
    anchor_names = {name for row in anchors for name in credit(row.get('artist'))}
    display_names = {normalized(row.get('artist')) for row in anchors if row.get('artist')}
    display = normalized(artist)
    if display in display_names:
        return True
    # Keep punctuation in the main band's credit until the tribute check:
    # comma and ampersand can be parts of a single credited artist's name.
    acts = {normalized(part) for part in re.split(r'\s+(?:feat(?:uring)?\.?|ft\.?)\s+',
                                                 str(artist or ''), flags=re.I)}
    if acts & display_names or any(normalized(edge.name) in acts for edge in relations):
        return True
    if 'tribute' in display.split():
        # Match the credited name beside the explicit tribute phrase even
        # when another act or a descriptive suffix follows it.
        padded = f' {display} '
        if any(f' {name} tribute ' in padded or f' tribute to {name} ' in padded
               for name in display_names | anchor_names):
            return False
    if credit(artist) & anchor_names or any(artist_matches(track, edge.name) for edge in relations):
        return True
    brief = ordinary_families(style)
    recording = ordinary_families(track.get('genre'))
    return not brief or not recording or not brief.isdisjoint(recording)


def timed_tail_relation_allowed(state, pending, scope):
    """Only look ahead from an automatic, nonexclusive continuation."""
    committed = len(state['order'])
    staged = pending.get('tracks') or []
    if len(staged) <= committed or tuple(pending.get('timedScope') or ()) != scope:
        return False
    next_id = staged[committed]['id']
    automatic = pending.get('rollingTrackIds') or (pending.get('rollingTrackId'),)
    return (next_id in automatic and pending.get('sourceById', {}).get(next_id) == 'planner'
            and not (pending.get('mixTransitions') or pending.get('cueChoices'))
            and next_id not in state.get('setPins', ())
            and next_id not in state['setlist'].get('lockedIds', ())
            and not EXPLICIT_ROTATION_LIMIT.search(normalized(state.get('agentDirection'))))


TRAJECTORY_CATALOG_MAX_OFFSET = 2048


@dataclass
class ExhaustedGenreArchive:
    scope: tuple
    deadline: float
    submitted: bool = False
    finished: bool = False


@dataclass
class ExplicitGenreTailRetry:
    scope: tuple
    ready_at: float
    job: object
    resume_page: bool = False
    attempts: set[tuple[str,int]] = field(default_factory=set)
    completed_page_resumed: bool = False
    closed: bool = False
    archive: ExhaustedGenreArchive | None = None


@dataclass
class OrdinaryTailRetry:
    index: int
    scope: tuple
    future: object
    deadline: float
    job: object = None
    closed: bool = False


@dataclass
class ArtistRotationProbe:
    scope: tuple
    deadline: float
    job: object = None
    owns_job: bool = False


def recent_credits(order):
    return set().union(*(credit(row.get('artist')) for row in order[-RECENT_ARTIST_TRACKS:]))


def alternates_recent_artists(order, incoming):
    if len(order)<3:
        return False
    first, other, last = [credit(row.get('artist')) for row in order[-3:]]
    return bool(first & last and first.isdisjoint(other) and last.isdisjoint(other)
                and incoming & other and incoming.isdisjoint(last))


class RollingQueue:
    def __init__(self, discovery: DiscoveryHints | None = None):
        self.hyphy_curator = discovery if discovery is not None else NoDiscovery()
        self.artist_concentration = curator_artist_concentration() if self.hyphy_curator.enabled else None
        self.manual_program_id = None
        self.manual_program_work = set()
        self.searched = set()
        self.missed = set()
        self.live_matches = set()
        self.timed_scope = None
        self.timed_limit = None
        self.missed_titles = set()
        self.measured_fit_scope = None
        self.measured_fit_misses = set()
        self.measured_fit_works = set()
        self.feedback_scope = None
        self.verified_references = {}
        self.era_scope = None
        self.era_leads = {}
        self.related_attempt = None
        self.related_searched = set()
        self.related_artist_ids = set()
        self.related_matches = {}
        self.exact_native_misses = 0
        self.unresolved_exact_results = 0
        self.last_exact_search = None
        self.staged_native_supply = set()
        self.native_fallback_round = 0
        self.redirect_window = None
        self.early_native_slot = None
        self.trajectory_scope = None
        self.trajectory_probe_index = None
        self.trajectory_pages = {}
        self.opening_genre_scope = None
        self.opening_genre_pages = {}
        self.opening_genre_exact_turn = False
        self.timed_reserve_scope = None
        self.timed_reserve_matches = {}
        self.archive_preflight_scope = None
        self.archive_preflight_misses = {}
        self.ready_diversity_misses = {}
        self.ordinary_peer_attempt = None
        self.ordinary_peer_window = None
        self.ordinary_tail_retry = None
        self.timed_genre_tail_retry = None
        self.artist_rotation_probe = None

    def remember_manual_program(self, track):
        """Keep the recording already heard before taking over out of automatic picks."""
        self.manual_program_id=track['id']
        self.manual_program_work=work_credits(track)[0]

    def repeats_manual_program(self, track):
        if self.manual_program_id is None:
            return False
        return track.get('id')==self.manual_program_id or bool(work_credits(track)[0] & self.manual_program_work)

    def artist_profile_styles(self, state):
        read = getattr(type(self.hyphy_curator), 'artist_genres', None)
        return read(self.hyphy_curator,state) if callable(read) else ()

    def artist_genres(self, state):
        return () if state.get('curatorNamedOpener') is True else self.artist_profile_styles(state)

    def style_hints(self, state):
        hints = opening_style_hints(state)
        if state.get('curatorNamedOpener') is True and unqualified_artist(state):
            hints |= frozenset(self.artist_profile_styles(state))
        return hints

    def inferred_timed_style(self, state, tail, direction_limit=None):
        inferred = () if direction_limit else self.artist_genres(state)
        return timed_genre(inferred[0]) if inferred else timed_style(state,tail,direction_limit)

    @staticmethod
    def opening_archive_scope(session, *, owned_draft=None):
        """Bind the first exact-provider lookup independently of the pending cue plan."""
        if getattr(session,'native_analysis',False) is not True:
            return None
        state = session.state
        startup = state.get('startup') or {}
        order = state['order']
        cadence = state.get('entryCadence') or ()
        pending = state.get('queuedUpdate')
        if (not cadence or cadence[0]>60 or state['index']!=0
                or len(order)!=1 or len(requested_opening_genres(state))!=1 or requested_era(state)
                or state.get('genreTrajectory') or genre_redirect.active(state) or state.get('resumeBlocked')
                or (pending and (owned_draft is None or pending['id']!=owned_draft))
                or state['phase']!='playing' or not timed_refill_allowed(state)
                or session.cancel.is_set() or startup.get('status') not in ('analyzing','ready')
                or not startup.get('id') or not state.get('startedAt') or startup.get('playingAt')!=state['startedAt']
                or startup.get('requestedIds')!=[order[0]['id']] or startup.get('openingId')!=order[0]['id']):
            return None
        try:
            playing, paused = copilot_commands.playing_pair(state)
        except ValueError:
            return None
        tempo = startup.get('targetBpm')
        scope = timed_reserve_scope(state,session.folder)
        if (not scope[-1] or playing['deck']!=startup.get('deck') or playing.get('loaded') is not True
                or not finite(tempo) or not finite(playing.get('bpm')) or abs(playing['bpm']-tempo)>.15):
            return None
        return ('first-successor',scope,session._transport_generation,startup['id'],order[0]['id'],tempo,
                state.get('maxTempoShift',8),(playing['deck'],paused['deck'],paused.get('id'),paused.get('loaded')))

    def prefetch_opening_hints(self, session, *, verified_opener=False):
        """Start read-only discovery while the isolated opener scan is running."""
        if not self.hyphy_curator.enabled:
            return
        state = session.rolling_queue_snapshot()
        order = state['order']
        direction = normalized(state.get('agentDirection'))
        if (len(order) != 1 or not state['setlist']['allowReorder']
                or EXPLICIT_ROTATION_LIMIT.search(direction) or genre_redirect.active(state)):
            return
        genres, era = requested_opening_genres(state), requested_era(state)
        if state.get('entryCadence'):
            style = genres[0] if genres else self.inferred_timed_style(state, order[0])
        else:
            style = ordinary_style(state, order, genres[0] if genres else ordinary_requested_style(state))
        options = {'crate':session.crate} if era or genres else {}
        if (verified_opener and state.get('active') is True and state.get('phase')=='playing'
                and len(genres)==1 and not era):
            options['observe_opener'] = True
        try:
            ready = getattr(self.hyphy_curator,'ready_archive_native_hints',None)
            scope = self.opening_archive_scope(session)
            if scope:
                _,reserve,_,_,opener,tempo,max_shift,_ = scope
                state = {**state,'quickTargetBpm':tempo,'maxTempoShift':max_shift}
            if callable(ready) and scope:
                excluded = {row['id'] for row in state['candidates']} | {opener,self.manual_program_id}
                excluded.discard(None)
                excluded.update(row['trackId'] for row in state.get('recordingAvailability',()))
                ready(state,order,scope=scope,provider=reserve[-1],crate=session.crate,
                      max_shift=max_shift,excluded_ids=excluded)
            neighbors = ()
            related = getattr(self.hyphy_curator, 'related_artists', None)
            if scope and callable(related):
                folder = (session.folder or {}).get('id')
                history = self.native_genre_history(order,folder,reserve[-1],genres,session.loader.namespace)
                if history:
                    related(history)
            elif not (genres or era) and callable(related):
                anchors = relation_anchors(state,order)
                neighbors = tuple(edge for edge in related(anchors)
                    if isinstance(edge, RelatedArtist) and edge.public_seed_id()
                    and any(artist_matches(anchor,edge.anchor) for anchor in anchors))
            self.hyphy_curator.hints(state, order, style, neighbors, activity=session.event,
                                    searched=self.searched, **options)
        except (BridgeError, OSError, RuntimeError, ValueError) as error:
            # The opener still owns transport. The normal refill can retry.
            LOG.debug('Opening discovery prefetch unavailable: %s', type(error).__name__)

    @staticmethod
    def opening_working_candidate_current(session, track):
        state = session.state
        identity = track['id']
        policy = state['setlist']
        if (identity in state.get('setPins',()) or identity in policy.get('lockedIds',())
                or policy.get('sourceById',{}).get(identity)=='operator'):
            return False
        current = next((row for row in state['candidates'] if row['id']==identity),None)
        return (current is not None and current.get('engineChecked') is True
                and timed_reserve_catalog_witness(current)==timed_reserve_catalog_witness(track))

    def opening_successor_lead(self, session, scope):
        """One ranked exact lead for the other silent spare while the opener is measured."""
        state = session.rolling_queue_snapshot()
        ready = getattr(self.hyphy_curator,'ready_native_hints',None)
        completed = getattr(self.hyphy_curator,'completed_archive_native_hints',None)
        loader = session.loader
        if (self.opening_archive_scope(session)!=scope or state.get('mixStyle')!='phrase' or state.get('timedContinuation')
                or not ordinary_curator_allowed(state)
                or EXPLICIT_ROTATION_LIMIT.search(normalized(state.get('agentDirection')))
                or getattr(loader,'supports_exact_automatic_preparation',False) is not True
                or getattr(loader,'supports_scoped_load',False) is not True):
            return None
        opener = state['order'][0]
        folder = (session.folder or {}).get('id')
        genres, provider = scope[1][-2:]
        prior_credit = credit(opener.get('artist'))
        history = work_history((opener,))
        tempo, maximum_shift = scope[5:7]
        shift = maximum_shift/100 if finite(maximum_shift) and 0<=maximum_shift<=8 else .08
        unavailable = {row['trackId'] for row in state.get('recordingAvailability',())}
        unavailable.update(state.get('draftPreparationMissIds',()))

        def prepare(lead, track):
            ref = exact_native_catalog_reference(track['id'],track.get('catalog'))
            credits = credit(track.get('artist'))
            bpm = track.get('bpm')
            if (not ref or ref[0]!=provider or ref!=lead.get('native_reference')
                    or not self.matches_native_lead(lead,track)
                    or not timed_catalog_recording(track,folder,genres[0],loader.namespace,requested=genres)
                    or not prior_credit or not credits or prior_credit & credits
                    or repeats_work(track,history) or self.repeats_manual_program(track)
                    or track['id'] in self.missed or track['id'] in self.measured_fit_misses
                    or track['id'] in unavailable or not finite(bpm) or not tempo/(1+shift)<=bpm<=tempo/(1-shift)
                    or session.availability.blocked(track['id'])):
                return None
            return loader.automatic_preparation_handle(track)

        # The archive intentionally excludes working rows. Reuse the existing
        # Curator Future's exact native leads to corroborate those rows.
        if callable(ready):
            leads = ready(state,state['order'],genres[0])
            if isinstance(leads,(tuple,list)) and leads:
                working = {exact_native_catalog_reference(row['id'],row.get('catalog')):row
                           for row in state['candidates'] if row.get('engineChecked') is True}
                for lead in leads[:3]:
                    reference = lead.get('native_reference') if isinstance(lead,dict) else None
                    if (not isinstance(reference,tuple) or len(reference)!=2
                            or not all(isinstance(part,str) for part in reference)):
                        continue
                    track = working.get(reference)
                    if (track is not None and self.opening_working_candidate_current(session,track)
                            and (handle:=prepare(lead,track)) is not None):
                        return track,handle,'working-catalog'
        for lead, track in completed(scope) if callable(completed) else ():
            if handle := prepare(lead,track):
                return track,handle,'archive'
        return None

    def refresh_verified_references(self, state, catalog):
        scope = playback_feedback_scope(state)
        if scope != self.feedback_scope:
            self.feedback_scope = scope
            self.verified_references.clear()
        if catalog and getattr(catalog, 'feedback_scope', None) == scope:
            self.verified_references.update(catalog.resolved_references)
            while len(self.verified_references) > MAX_VERIFIED_REFERENCES:
                self.verified_references.pop(next(iter(self.verified_references)))

    def fresh_native_supply(self, state, order, style, folder, namespace, *, requested=None):
        used = {row['id'] for row in order} | self.missed | self.measured_fit_misses
        used.update(row['trackId'] for row in state.get('recordingAvailability', []))
        titles = {song_identity(row)[0] for row in order} | self.missed_titles
        history = work_history(order)
        genres = self.artist_genres(state) if requested is None else requested

        def accepts(row):
            return (row['id'] not in used and song_identity(row)[0] not in titles
                    and not self.repeats_manual_program(row)
                    and not repeats_work(row,history)
                    and (not self.measured_fit_works or not work_credits(row)[0] & self.measured_fit_works)
                    and timed_catalog_recording(row,folder,style,namespace,requested=genres))
        return accepts

    def observe_exact_native_search(self, catalog, state):
        if (catalog is self.last_exact_search or not catalog.done
                or getattr(catalog,'rolling_identity',None) is None):
            return
        self.last_exact_search = catalog
        if (not (catalog.examined or catalog.exact_empty_results is True)
                or (state.get('catalogSearch') or {}).get('status') != 'complete'):
            return
        self.unresolved_exact_results = min(NATIVE_MISSES_BEFORE_FALLBACK, self.unresolved_exact_results+1)

    def tick(self, session, slack, *, lookahead_seconds=0, tail_runway=None):
        artist_tail_runway = slack if tail_runway is None else tail_runway
        tail_runway = 0 if tail_runway is None else tail_runway
        with session.lock:
            if isinstance(getattr(session, 'active_playlist_id', None), str):
                return
            if session.retire_stale_queue_revision():
                return
            state = session.state
            pending = state.get('queuedUpdate') or {}
            if pending.get('pausedCueRecheck') and not session.queue_revision_authorized(pending):
                return
            self.observe_genre_redirect(session, state)
            rolling = state.get('rollingQueue') or {}
            ordinary_reservation = not state.get('entryCadence') and rolling.get('reason')=='curator-pending'
            if ordinary_reservation and (session.cancel.is_set() or not state['active'] or genre_redirect.crate_only(state)
                    or dj_settings.lead(state) != 'all' or not state['setlist']['allowReorder']
                    or not ordinary_curator_allowed(state)):
                # Await a fresh runway calculation before using another source.
                self.release_curator_reservation(session)
                return
            if (not state.get('rollingQueue') or not state['active'] or state['phase'] != 'playing' or dj_settings.lead(state) != 'all'
                    or not state['setlist']['allowReorder'] or state['copilot'].get('held')):
                return
            if slack < 4 or session.cancel.is_set():
                return
            # Ordinary sets wait until at most three committed tracks remain.
            # A no-work tick still collects catalog evidence in its original scope.
            if (not state.get('entryCadence') and not state.get('queuedUpdate')
                    and not session.background_job and not state.get('resumeBlocked')
                    and not self.measured_fit_misses and len(state['order']) - state['index'] > 3):
                self.refresh_verified_references({**state, 'catalogFolder': session.folder}, session.catalog_job)
                return
            state = session.rolling_queue_snapshot()
            pending = state.get('queuedUpdate') or {}
            order = state['order']
            timed_set = bool(state.get('entryCadence'))
            short_protected_gap = slack < TIMED_CATALOG_RESERVE_SECONDS and len(order)-state['index']==2
            direction_limit = None
            trajectory = genre_trajectory.refill_target(state)
            trajectory_scope = genre_trajectory.refill_scope(trajectory)
            if trajectory_scope!=self.trajectory_scope:
                job = session.catalog_job
                if (job and not job.done and getattr(job,'trajectory_scope',None) is not None
                        and job.trajectory_scope!=trajectory_scope):
                    job.finish(str(RollingCatalogRevoked()))
                self.trajectory_scope = trajectory_scope
                self.trajectory_probe_index = None
                self.trajectory_pages.clear()
                self.searched.clear()
            phase_context = genre_trajectory.draft_context(session.state,session.folder) if trajectory else None
            if trajectory:
                if phase_context is None:
                    return
                state['curatorGenrePhase'] = trajectory
                job = session.catalog_job
                if (job and job.done and getattr(job,'trajectory_scope',None)==trajectory_scope
                        and getattr(job,'genre_page',None)):
                    self.trajectory_pages[job.genre_page] = None if job.genre_page_exhausted else job.genre_page_next
            if timed_set and not timed_refill_allowed(state):
                return
            genre_brief = requested_opening_genres(state) if self.hyphy_curator.enabled else ()
            timed_genres = bool(timed_set and genre_brief and not requested_era(state))
            fit_miss = automatic_measured_fit_miss(state)
            if fit_miss or self.measured_fit_misses:
                plan = state.get('executionPlan') or {}
                scope = (*playback_feedback_scope(state), state['index'], plan.get('id'), plan.get('targetBpm'),
                         (state.get('copilot') or {}).get('selectionEpoch'), order[-1]['id'] if order else None)
                if self.measured_fit_scope != scope:
                    self.measured_fit_scope = scope
                    self.measured_fit_misses.clear()
                    self.measured_fit_works.clear()
            scan_miss = automatic_scan_miss(state)
            metadata_recheck = pending.get('metadataRecheckId')
            if metadata_recheck:
                miss = scan_miss if scan_miss == metadata_recheck == pending.get('metadataMissId') else None
            else:
                miss = pending.get('catalogMissId') or scan_miss
                if timed_set:
                    miss = miss or pending.get('analysisMissId') or fit_miss
                else:
                    miss = miss or fit_miss
            quarantined = session.quarantined_preparation_decks() if state.get('resumeBlocked') else ()
            if quarantined:
                # Keep an unresolved native Load off the retry path. A single
                # confirmed spare can be replaced by the other preparation deck.
                miss = (miss or pending.get('analysisMissId')) if not metadata_recheck and len(quarantined) == 1 else None
            elif timed_set and state.get('resumeBlocked'):
                return
            attempted = pending.get('rollingTrackIds') or [pending.get('rollingTrackId')]
            if (miss and pending.get('status')=='blocked' and miss in attempted
                    and (not state.get('resumeBlocked') or quarantined) and not session.background_job):
                route_rejected = miss == fit_miss and not pending.get('catalogMissId')
                exit_rejected = route_rejected and pending.get('measuredFitBasis') == 'preload-exit'
                if route_rejected:
                    rejected = next(t for t in pending['tracks'] if t['id'] == miss)
                    self.measured_fit_misses.add(miss)
                    if not exit_rejected:
                        self.measured_fit_works.update(work_credits(rejected)[0])
                else:
                    self.missed.add(miss)
                exact_scan_miss = miss == scan_miss and miss in (
                    pending.get('durationMissId'), pending.get('metadataMissId'), pending.get('exactLoadMissId'),
                )
                if not exact_scan_miss and not route_rejected and (timed_set or quarantined):
                    rejected = next((t for t in pending.get('tracks', []) if t['id'] == miss), None)
                    if rejected:
                        self.missed_titles.add(song_identity(rejected)[0])
                session.update(queuedUpdate=None,rollingQueue={'status':'searching'})
                message = (f"{rejected['title']} did not fit the verified exit. Checking another recording." if exit_rejected
                           else f"{rejected['title']} did not fit the measured tempo route. Checking another recording."
                           if route_rejected else 'The next candidate did not prepare. Looking for another recording.')
                session.event(message, 'queue', trackId=miss)
                pending={}
            if pending.get('status') == 'blocked' and state['rollingQueue'].get('status') != 'held':
                session.update(rollingQueue={'status': 'held'})
            catalog = session.catalog_job
            related_artists = ()
            genre_peers = ()
            related_matches = {}
            early_matches = set()
            live_matches = self.live_matches
            reserve_matches = set()
            tail_retry_matches = set()
            retry = self.timed_genre_tail_retry
            if timed_set:
                scope = timed_catalog_scope(state,session.folder)
                if self.timed_scope != scope:
                    self.timed_scope = scope
                    self.timed_limit = None
                    self.live_matches.clear()
                    self.searched.clear()
                    self.verified_references.clear()
                    self.related_attempt = None
                    self.related_searched.clear()
                    self.related_artist_ids.clear()
                    self.related_matches.clear()
                    self.exact_native_misses = 0
                    self.unresolved_exact_results = 0
                    self.last_exact_search = None
                    self.staged_native_supply.clear()
                    self.native_fallback_round = 0
                elif self.staged_native_supply and any(row['id'] in self.staged_native_supply for row in reversed(order)):
                    # Only adoption replenishes the verified queue. Merely
                    # staging a draft still leaves cue preparation to do.
                    self.exact_native_misses = 0
                    self.unresolved_exact_results = 0
                    self.staged_native_supply.clear()
                if catalog and getattr(catalog,'timed_scope',None) not in (scope,None) and not catalog.done:
                    catalog.finish('The timed catalog request changed. The playing queue was kept.')
                reserve_scope = timed_reserve_scope(session.state,session.folder)
                if reserve_scope != self.timed_reserve_scope:
                    self.timed_reserve_scope = reserve_scope
                    self.timed_reserve_matches.clear()
                if catalog and getattr(catalog,'timed_scope',None) == scope:
                    self.observe_exact_native_search(catalog,state)
                    relation = getattr(catalog,'related_prefetch',None)
                    early = getattr(catalog,'early_native_authority',None)
                    catalog_reserve = getattr(catalog,'timed_reserve_scope',None)
                    tail_retry_scope = getattr(catalog,'timed_tail_retry_scope',None)
                    if catalog_reserve is not None:
                        if catalog_reserve == reserve_scope:
                            self.timed_reserve_matches.update(
                                (key,(witness,catalog.timed_reserve_expires))
                                for key,witness in catalog.timed_reserve_witnesses.items())
                            while len(self.timed_reserve_matches)>MAX_VERIFIED_REFERENCES:
                                self.timed_reserve_matches.pop(next(iter(self.timed_reserve_matches)))
                    elif isinstance(early,tuple):
                        if self.early_native_authority(session, single_successor=timed_genres) == early:
                            early_matches = catalog.seen
                    elif tail_retry_scope is not None:
                        if (retry and not retry.closed and retry.job is catalog and catalog.done
                                and not catalog.timed_tail_retry_revoked
                                and min(slack,tail_runway) >= TIMED_CATALOG_RESERVE_SECONDS
                                and self.explicit_genre_tail_scope(session) == tail_retry_scope):
                            tail_retry_matches = {row['id'] for row in state['candidates']
                                                   if catalog.timed_reserve_witnesses.get(row['id'])
                                                   == timed_reserve_catalog_witness(row)}
                    elif relation:
                        self.related_matches.update((key,(relation,witness)) for key,witness in catalog.related_witnesses.items())
                    else:
                        self.live_matches.update(catalog.seen)
                for row in state['candidates']:
                    proof = self.related_matches.get(row['id'])
                    if proof and proof[1]==related_catalog_witness(row):
                        related_matches[row['id']] = proof[0]
                if self.timed_reserve_matches and not (requested_era(state) or trajectory
                                                        or genre_redirect.active(state)):
                    try:
                        copilot_commands.playing_pair(session.state)
                    except ValueError:
                        pass  # A changed or unconfirmed physical pair lends no preparation authority.
                    else:
                        now = monotonic()
                        reserve_matches = {row['id'] for row in state['candidates']
                                           if (proof := self.timed_reserve_matches.get(row['id']))
                                           and (proof[1] is None or now < proof[1])
                                           and proof[0] == timed_reserve_catalog_witness(row)}
                live_matches = self.live_matches | related_matches.keys() | early_matches | reserve_matches | tail_retry_matches
                if ((not self.timed_limit or self.timed_limit.kind == 'unresolved')
                        and EXPLICIT_ROTATION_LIMIT.search(normalized(state.get('agentDirection')))):
                    observed = [row for row in state['candidates'] if row['id'] in live_matches]
                    native_rows = [row for row in (*order,*observed)
                                   if timed_catalog_identity(row,scope[2],session.loader.namespace)]
                    self.timed_limit = timed_direction_limit(state.get('agentDirection'),native_rows)
                direction_limit = self.timed_limit
                if (direction_limit and catalog and not catalog.done and getattr(catalog,'timed_scope',None) == scope
                        and getattr(catalog,'rolling',False) and getattr(catalog,'direction_limit',None) != direction_limit):
                    catalog.finish('Discovery now follows the exclusive request. The playing queue was kept.')
                related = getattr(self.hyphy_curator,'related_artists',None)
                if (timed_genres and not short_protected_gap and len(genre_brief)==1 and not (direction_limit or trajectory
                        or requested_era(state) or genre_redirect.active(state) or state.get('resumeBlocked'))
                        and callable(related) and order and scope[2]):
                    provider = timed_reserve_provider(order,scope[2])
                    history = self.native_genre_history(order,scope[2],provider,genre_brief,session.loader.namespace)
                    if history:
                        _, window = discovery_genre_tempo(state,order)
                        preferred = self.less_exposed_genre_anchors(history,order,window)
                        genre_peers = related(history,preferred=preferred) if preferred else related(history)
                elif (not timed_genres and (not direction_limit or direction_limit.kind == 'genre')
                        and callable(related) and order and scope[2]):
                    family = self.inferred_timed_style(state,order[-1],direction_limit)
                    inferred = self.artist_genres(state) if not direction_limit else ()
                    anchors = (row for row in (order[0],order[-1])
                               if timed_catalog_recording(row,scope[2],family,session.loader.namespace,requested=inferred))
                    related_artists = related(relation_anchors(state,anchors))
            same_scope = not timed_set or getattr(catalog,'timed_scope',None) == scope
            self.refresh_verified_references(state, catalog if same_scope else None)
            state = {**state, 'curatorRecordingLinks': tuple(self.verified_references.items())}
            if pending or session.background_job:
                if (timed_set and pending.get('status') == 'analyzing' and pending.get('rollingTrackId')
                        and slack >= 20 and session.background_job
                        and session.background_job.revision == pending['id']
                        and session.background_job.navigation_idle()
                        and (not catalog or catalog.done)):
                    staged = pending['tracks']
                    used = {row['id'] for row in staged} | self.missed
                    used.update(row['trackId'] for row in state.get('recordingAvailability', []))
                    titles = {song_identity(row)[0] for row in staged} | self.missed_titles
                    staged_work = work_history(staged)
                    requested = genre_brief if timed_genres and not direction_limit else ()
                    style = requested[0] if requested else self.inferred_timed_style(state,staged[-1],direction_limit)
                    inferred = self.artist_genres(state) if not direction_limit else ()
                    available = [row for row in state['candidates'] if row['id'] in live_matches and row['id'] not in used
                                 and song_identity(row)[0] not in titles and not repeats_work(row, staged_work)
                                 and not self.repeats_manual_program(row)
                                 and timed_catalog_recording(row,self.timed_scope[2],style,session.loader.namespace,
                                                             requested=requested or inferred)
                                 and (not direction_limit or direction_limit.matches(row))]
                    previous = credit(staged[-1].get('artist'))
                    target = staged[-1]['bpm']
                    if related_artists and lookahead_seconds>RELATED_PREFETCH_START_SECONDS:
                        distinct = {normalized(row.get('artist')):names for row in available
                                    if (names := credit(row.get('artist'))) and previous.isdisjoint(names)
                                    and finite(row.get('bpm')) and target*.90<=row['bpm']<=target*1.11}
                        related = related_artists
                        enough_variety = len(distinct)>=2
                        if state['index'] == len(order)-1:
                            # Co-credited matches are one supply path here.
                            # Only the owned analyzing draft can look further.
                            enough_variety = any(a.isdisjoint(b) for a,b in combinations(distinct.values(),2))
                            anchors = relation_anchors(state,(order[0],order[-1]))
                            related = () if not timed_tail_relation_allowed(state,pending,scope) else tuple(
                                edge for edge in related if isinstance(edge,RelatedArtist) and edge.public_seed_id()
                                and any(artist_matches(row,edge.anchor) for row in anchors))
                        if related and not enough_variety and self.search_related(
                                session,state,staged,style,related,pending['id']):
                            return
                    if len(available) < 2:
                        if (len(requested)==1 and max(state['entryCadence'])<=60
                                and lookahead_seconds>=EXPLICIT_RESERVE_BOOTSTRAP_SECONDS
                                and not (trajectory or requested_era(state) or genre_redirect.active(state))
                                and self.start_timed_reserve_page(session,state,order,style,genre_peers,
                                                                  draft_id=pending['id'])):
                            session.event('Looking up future tracks while the next track is being verified.',
                                          'hyphy-curator-discovery',stage='native-reserve-during-analysis')
                            return
                        self.search(session, state, staged, style, timed_set, lookahead=True, relations=related_artists,
                                    direction_limit=direction_limit)
                return

            # Two spare decks still prepare at most two recordings at once.
            # Start replenishing timed sets earlier so a slow decode or search
            # does not consume all of the upcoming 30-second slots.
            if not order or len(order) - state['index'] > (8 if timed_set else 3):
                return
            quick = state['mixStyle'] == 'quick'
            if not quick and not (state.get('executionPlan') or {}).get('applied'):
                return
            ids = [track['id'] for track in order]
            titles = {song_identity(track)[0] for track in order} | self.missed_titles
            used_work = work_history(order)
            deferred = state.get('timedContinuation') or []
            deferred_ids = {row['id'] for row in deferred if row.get('queueSource')=='planner'}
            pins = set(state.get('setPins', ()))
            operator_deferred = {row['id'] for row in deferred
                                 if row.get('queueSource') == 'operator' or row['id'] in pins}
            unavailable = {row['trackId'] for row in state.get('recordingAvailability', [])}
            unavailable.update(state.get('draftPreparationMissIds', ()))
            tail = order[-1]
            tail_credit = credit(tail.get('artist'))
            genre = normalized(tail.get('genre'))
            style_hints = self.style_hints(state)
            preferred_member = genre_trajectory.preferred_member(session.state,trajectory)
            era = state.get('rollingEra')
            strict_era = bool(requested_era(state) and self.hyphy_curator.enabled)
            era_scope = (state['id'], state.get('startedAt'), requested_era(state)) if strict_era else None
            if era_scope != self.era_scope:
                self.era_scope = era_scope
                self.era_leads.clear()
            if strict_era and getattr(catalog, 'era_scope', None) == era_scope:
                self.era_leads.update(dict.fromkeys(catalog.seen, catalog.era_recording))
                while len(self.era_leads) > MAX_VERIFIED_REFERENCES:
                    self.era_leads.pop(next(iter(self.era_leads)))

            def score(candidate):
                same_genre = bool(genre and genre == normalized(candidate.get('genre')))
                musical_cost = transition_cost(tail, candidate, {}) + (0 if same_genre else 2.5)
                if style_hints and normalized(str(candidate.get('genre') or '').replace('&',' and ')) in style_hints:
                    musical_cost -= .65
                names = credit(candidate.get('artist'))
                distinct = bool(names and tail_credit and not names & tail_credit)
                candidate_style = timed_genre(candidate.get('genre'))
                exact_style = bool(destination and candidate_style == requested_family)
                families = ordinary_families(candidate.get('genre'))
                matches_direction = bool(destination & families)
                # A related artist can be a useful lead without being in this mix's style.
                exact_landing = landing_style and candidate_style == landing_style
                distinct_landing = distinct and (exact_landing or bool(landing_families & families))
                preferred_credit = distinct_landing and camelot_compatible(tail.get('camelot'), candidate.get('camelot'))
                if (ordinary_exposure is not None and preferred_credit
                        and candidate['id'] not in pins and candidate['id'] not in operator_deferred):
                    musical_cost += self.artist_concentration(ordinary_exposure, names, len(order))
                    if contributor_exposure:
                        musical_cost += contributors.penalty(exact_ref(candidate), contributor_exposure)
                member = genre_trajectory.genre_label(candidate.get('genre')) if trajectory else None
                outside_target = bool(trajectory and member not in trajectory['genres'])
                phase_rotation = bool(trajectory and not (distinct and camelot_compatible(tail.get('camelot'), candidate.get('camelot'))))
                misses_share = bool(preferred_member and member!=preferred_member)
                return (phase_rotation, outside_target, misses_share, not exact_style, not matches_direction,
                        not preferred_credit, musical_cost, not distinct_landing, candidate['id'])

            folder = ((session.folder if timed_set else state.get('catalogFolder')) or {}).get('id')
            named_provider = named_opener_provider(state,tail,folder,session.loader.namespace) if timed_set else None
            scoped_genre_refill = (timed_genres and len(genre_brief)==1
                                   and not (strict_era or trajectory or direction_limit or genre_redirect.active(state)))
            near_tail = len(order)-state['index'] <= 2
            lease = self.archive_preparation_scope(session) if scoped_genre_refill and near_tail else None
            if lease != self.archive_preflight_scope:
                self.archive_preflight_scope = lease
                self.archive_preflight_misses.clear()
                self.ready_diversity_misses.clear()
            distinct_rotation = scoped_genre_refill and requires_distinct_artist_rotation(session.state)

            def accepts_adjacent_artist(track, previous):
                names = credit(track.get('artist'))
                return track['id'] in operator_deferred or bool(previous and names and previous.isdisjoint(names))

            def eligible(track):
                identity = track['id']
                operator = identity in operator_deferred
                if strict_era and not operator and not self.matches_era(era, self.era_leads.get(identity), track):
                    return False
                if genre_brief and not operator and not curated_opening.rolling_native_genre_matches(genre_brief,track):
                    return False
                missed = self.archive_preflight_misses.get(identity)
                if not operator and missed is not None and missed == timed_reserve_catalog_witness(track):
                    return False
                return (identity not in unavailable and identity not in ids and identity not in self.missed
                        and song_identity(track)[0] not in titles
                        and (operator or not self.repeats_manual_program(track))
                        and (operator or (identity not in self.measured_fit_misses
                                         and (not self.measured_fit_works
                                              or not work_credits(track)[0] & self.measured_fit_works)))
                        and (not era or operator or ((strict_era or matches_opening_selector(track,era))
                                                    and not tail_credit & credit(track.get('artist'))))
                        and (operator or not repeats_work(track,used_work))
                        and finite(track.get('bpm')) and track['bpm']>0)

            candidates = [track for track in state['candidates'] if eligible(track)]
            inferred = self.artist_genres(state) if not direction_limit else ()
            if timed_set:
                requested = genre_brief if timed_genres and not direction_limit else ()
                style = requested[0] if requested else self.inferred_timed_style(state,tail,direction_limit)
            else:
                requested_style = genre_brief[0] if genre_brief else ordinary_requested_style(state)
                requested_family = timed_genre(requested_style)
                destination = ordinary_families(requested_style)
                style = ordinary_style(state,order,requested_style)
                if requested_style or state['setlist'].get('sourceById',{}).get(tail['id']) == 'operator':
                    inferred = ()
                elif inferred:
                    style = timed_genre(inferred[0])
                if trajectory:
                    style = trajectory['genres'][0]
                landing_style = timed_genre(style)
                landing_families = destination or ordinary_families(style)
            redirect = genre_redirect.active(state)
            crate_only_redirect = genre_redirect.crate_only(state)
            rotate_artists = timed_set and not (direction_limit or era or trajectory or redirect or crate_only_redirect)
            ordinary_exposure = None
            if (self.artist_concentration and candidates and not (timed_set or quick or era or strict_era
                    or trajectory or redirect or crate_only_redirect) and ordinary_curator_allowed(state)
                    and not timed_direction_limit(state.get('agentDirection'), ())):
                ordinary_exposure = Counter(name for row in order for name in credit(row.get('artist')))
            cache = getattr(self.hyphy_curator, 'contributor_credits', None)
            contributors = cache.current if isinstance(cache, ContributorCreditCache) else EMPTY_CONTRIBUTORS
            contributor_exposure = (contributors.exposure(order)
                                    if contributors.by_recording and (rotate_artists or ordinary_exposure is not None)
                                    else None)
            tail_retry = self.ordinary_tail_retry
            if (tail_retry and tail_retry.index == state['index']
                    and (not tail_retry.closed or ordinary_tail_scope(session.state,session.folder)==tail_retry.scope)):
                if not self.advance_ordinary_tail_retry(session,state,order,style,tail_retry,tail_runway):
                    return
                candidates = [row for row in candidates
                              if (row['id'],ordinary_tail_catalog_witness(row))==tail_retry.job.ordinary_tail_witness]
            else:
                tail_retry = None
                if (ordinary_reservation
                        and not self.pending_curator(state,order,style,False,len(order)-state['index']<=2)):
                    # Revoke the old lease before reading or using any result.
                    if (not (trajectory or redirect or crate_only_redirect)
                            and self.start_ordinary_tail_retry(session,state,order,style,tail_runway)):
                        return
                    self.release_curator_reservation(session)
                    return
            discovery_allowed = not crate_only_redirect and (not trajectory or trajectory['canDiscover'])
            curator_leads = ()
            reserved_until = None
            native_curator_ids = set()
            archived_curator_ids = set()
            ready_diversity_ids = set()
            if (not tail_retry and discovery_allowed and not timed_set and self.hyphy_curator.enabled and ordinary_curator_allowed(state)
                    and len(order) - state['index'] - 1 <= 2):
                lookup = getattr(self.hyphy_curator, 'related_artists', None)
                anchors = relation_anchors(state,(order[0],tail))
                if callable(lookup) and not (era or genre_brief):
                    related_artists = tuple(edge for edge in lookup(anchors)
                        if isinstance(edge, RelatedArtist) and edge.public_seed_id()
                        and any(artist_matches(anchor, edge.anchor) for anchor in anchors))
                if ordinary_reservation:
                    ready = getattr(self.hyphy_curator,'ready_reserved_hints',None)
                    if callable(ready) and not trajectory:
                        curator_leads,reserved_until = ready(state,order,style,searched=self.searched)
                else:
                    discovery_options = {'crate':session.crate} if strict_era or genre_brief else {}
                    curator_leads = self.hyphy_curator.hints(state,order,style,related_artists,
                                                            activity=session.event,searched=self.searched,**discovery_options)
                if era and not (trajectory or ordinary_reservation):
                    cached = self.recall_exact_era_leads(session,curator_leads,
                                                        set(ids)|{row['id'] for row in candidates})
                    candidates.extend(row for row in cached if eligible(row))
            if timed_set:
                eligible_ids = live_matches | deferred_ids
                live_candidates = [track for track in candidates if track['id'] in operator_deferred or (
                    track['id'] in eligible_ids
                    and timed_catalog_recording(track,folder,style,session.loader.namespace,requested=requested or inferred)
                    and (not named_provider or exact_catalog_provider(track)==named_provider)
                    and (not direction_limit or direction_limit.matches(track)))]
                if distinct_rotation and not any(accepts_adjacent_artist(row,tail_credit) for row in live_candidates):
                    live_candidates = []
                if (distinct_rotation and discovery_allowed and short_protected_gap and lease
                        and finite(lookahead_seconds) and lookahead_seconds >= 4
                        and live_candidates and not operator_deferred
                        and not any(row['id'] in pins for row in live_candidates)
                        and (not catalog or catalog.done)):
                    recent = recent_credits(order)
                    if recent and all(credit(row.get('artist')) & recent for row in live_candidates):
                        # The applied pair remains committed. Only an existing
                        # exact lead can compete for the subsequent draft.
                        diverse, _ = self.exact_genre_preparation_leads(
                            session,state,order,style,requested,candidates,archive_runway=0,
                            eligible=eligible,lease=lease,ready_only=True)
                        live_candidates.extend(diverse)
                        ready_diversity_ids = {track['id'] for track in diverse}
                        native_curator_ids.update(ready_diversity_ids)
                if (not live_candidates and scoped_genre_refill
                        and discovery_allowed and near_tail
                        and slack >= TIMED_CATALOG_RESERVE_SECONDS):
                    archive_runway = tail_runway if len(order)-state['index']==1 else lookahead_seconds
                    live_candidates, archived_curator_ids = self.exact_genre_preparation_leads(
                        session,state,order,style,requested,candidates,
                        archive_runway=min(slack,archive_runway),eligible=eligible,lease=lease)
                    native_curator_ids = {track['id'] for track in live_candidates}
                candidates = live_candidates

                def preferred(track):
                    identity = track['id']
                    fit = transition_cost(tail, track, {}) + (0 if track.get('engineChecked') else 3)
                    if contributor_exposure and identity not in pins and identity not in operator_deferred:
                        fit += contributors.penalty(exact_ref(track), contributor_exposure)
                    return (0 if identity in live_matches else 1), fit

                candidates, facts = rank_candidates(candidates, style, order[-5:], order[-5:], preferred,
                    set_slot=set_slot(str(state.get('agentDirection') or '')),style_hints=style_hints)
            elif trajectory:
                allowed = {*trajectory['genres'],*trajectory['fallbackGenres']}
                candidates = sorted((row for row in candidates if row['id'] in operator_deferred or (
                    timed_catalog_identity(row,folder,session.loader.namespace)
                    and genre_trajectory.genre_label(row.get('genre')) in allowed)), key=score)
            else:
                candidates = sorted((row for row in candidates if row['id'] in operator_deferred or era
                    or (curated_opening.rolling_native_genre_matches(inferred,row) if inferred
                        else ordinary_affinity(row, style, (order[0], tail), related_artists))), key=score)
            exact_ids = set()
            if redirect:
                exact = [row for row in candidates if self.matches_redirect(row, redirect, session.loader.namespace)]
                exact_ids = {row['id'] for row in exact}
                candidates = exact + [row for row in candidates if row['id'] not in exact_ids]
            if deferred:
                ranked = {t['id']: t for t in candidates}
                requested = [ranked[t['id']] for t in deferred if t['id'] in ranked]
                candidates = requested + [t for t in candidates if t['id'] not in {row['id'] for row in requested}]
            picked = []
            # A short gap after preloading is enough to start a batch when
            # verified tracks cover the next two handoffs. The pool pauses
            # native analysis before the mix and resumes it in the next gap.
            upcoming = len(order) - state['index'] - 1
            cadence_max = max(state.get('entryCadence') or (0,))
            # A long verified interval can grow a one-record cushion. If a
            # usable candidate already exists, stage it before browsing.
            bootstrap = upcoming==1 and not candidates and lookahead_seconds>=EXPLICIT_RESERVE_BOOTSTRAP_SECONDS
            explicit_reserve = (timed_genres and len(genre_brief)==1 and cadence_max<=60
                                and (2<=upcoming<=5 or bootstrap))
            inferred_reserve = (not timed_genres and style in NATIVE_FALLBACK_GENRES
                                and cadence_max<=30 and 1<=upcoming<=5)
            reserve_allowed = (timed_set and (explicit_reserve or inferred_reserve)
                               and not (era or trajectory or redirect or direction_limit)
                               and discovery_allowed
                               and lookahead_seconds > RELATED_PREFETCH_YIELD_SECONDS)
            if reserve_allowed and upcoming >= (2 if timed_genres else 3) and len(candidates) < 2 and not operator_deferred:
                active_page = (catalog and not catalog.done
                               and getattr(catalog,'timed_reserve_scope',None) == self.timed_reserve_scope
                               and catalog.timed_reserve_scope is not None
                               and catalog.clock() < catalog.deadline
                               and self.early_native_authority(session, reserve_page=True) == catalog.early_native_authority)
                if active_page or ((not catalog or catalog.done)
                                   and self.start_timed_reserve_page(session,state,order,style,genre_peers)):
                    return  # Commit a useful pair if the remaining on-air queue can afford this bounded page.
            has_catalog_supply = len(reserve_matches & {row['id'] for row in candidates}) >= 2
            batch_slack = 16 if upcoming >= 2 or has_catalog_supply else 23
            batch = 2 if timed_set and upcoming > 0 and slack >= batch_slack else 1
            concentration = self.artist_concentration if rotate_artists and candidates else None
            appearances = Counter(name for row in order for name in credit(row.get('artist'))) if concentration else None
            for _ in range(batch):
                ranked = candidates
                prefix = [*order[-RECENT_ARTIST_TRACKS:],*picked]
                recent = recent_credits(prefix) if rotate_artists else set()
                if timed_set:
                    previous = credit((picked[-1] if picked else tail).get('artist'))

                    def adjacency(row):
                        if row['id'] in operator_deferred or not previous:
                            return (0,0,0,0)
                        names = credit(row.get('artist'))
                        # Rank distinct credits ahead of an allowed repeat.
                        priority = 1 if names and previous.isdisjoint(names) else 2
                        relevance = row['id'] not in live_matches if concentration else 0
                        if not rotate_artists or row['id'] in pins:
                            return priority,0,relevance,0
                        rotation = 0 if names and names.isdisjoint(recent) else 1
                        if alternates_recent_artists(prefix,names):
                            rotation = 2
                        penalty = concentration(appearances,names,len(order)+len(picked)) if concentration else 0
                        if concentration:
                            facts[row['id']]['wholeSetArtistPenalty'] = round(penalty,3)
                        return priority,rotation,relevance,penalty

                    ranked = sorted(candidates, key=adjacency)
                for track in ranked:
                    if session.cancel.is_set():
                        return
                    operator = track['id'] in operator_deferred
                    if distinct_rotation and not accepts_adjacent_artist(track,previous):
                        continue
                    if track['id'] in native_curator_ids and previous & credit(track.get('artist')):
                        continue
                    if trajectory and discovery_allowed and upcoming and not operator and not operator_deferred:
                        member = genre_trajectory.genre_label(track.get('genre'))
                        if ((member not in trajectory['genres'] or tail_credit & credit(track.get('artist'))
                                or preferred_member and member!=preferred_member)
                                and self.probe_trajectory(session,state,order,style,related_artists,slack,
                                                          lookahead_seconds,member=preferred_member)):
                            return
                    if picked:
                        # Keep manual-only revisions distinct from autonomous failure recovery.
                        if operator != (picked[0]['id'] in operator_deferred):
                            if operator:
                                continue
                            break
                        if not operator and repeats_work(track, work_history(picked)):
                            continue
                    automatic_rotation = rotate_artists and not operator and track['id'] not in pins
                    if automatic_rotation:
                        names = credit(track.get('artist'))
                        cycle = alternates_recent_artists(prefix,names)
                        short_genre_return = distinct_rotation and names & recent_credits(prefix[-3:])
                        provider = timed_reserve_provider(order,folder) if short_genre_return else None
                        if cycle or provider:
                            tail_budget = artist_tail_runway if cycle else tail_runway
                            available = lookahead_seconds if upcoming else tail_budget
                            runway = min(slack,available) if cycle or finite(available) else 0
                            if picked:
                                # Stage the independent prefix without delaying the prepared mix.
                                if cycle or runway > RELATED_PREFETCH_YIELD_SECONDS:
                                    break
                            elif self.defer_timed_artist_repeat(session,state,order,style,related_artists,runway,
                                                               native_provider=provider):
                                return
                    if redirect and not operator_deferred and track['id'] not in exact_ids:
                        # Try frozen-route validation for every exact crate match
                        # before deciding whether the destination needs a search.
                        if self.reserve_genre_redirect(session, state, order, redirect, related_artists, lookahead_seconds):
                            return
                        self.finish_genre_redirect(session, redirect)
                        redirect = None
                    if (not crate_only_redirect and not timed_set and not trajectory and not quick and not operator and not redirect
                            and tail_credit & credit(track.get('artist'))
                            and (self.prefetch_distinct(session,state,order,style,related_artists,lookahead_seconds)
                                 or not operator_deferred and self.prefetch_curator_peer(
                                     session,state,order,style,curator_leads,lookahead_seconds,
                                     reserved_until=reserved_until))):
                        return
                    try:
                        session.revise_queue(ids + [t['id'] for t in picked] + [track['id']],
                                             reason=f"Continuing the set with {', '.join(t['title'] for t in picked+[track])}.",
                                             source='operator' if operator else 'planner')
                    except (ValueError, BridgeError) as error:
                        if not picked and track['id'] in ready_diversity_ids:
                            if (isinstance(error,(TimedRefillRevoked,RollingCatalogRevoked))
                                    or lease!=self.archive_preparation_scope(session)):
                                return
                            # A rejected optional nomination must not retry on
                            # every timing slice against the unchanged route.
                            self.ready_diversity_misses[track['id']] = timed_reserve_catalog_witness(track)
                        frozen_tempo_miss = (lease is not None and not operator and isinstance(error,TempoFitError)
                                             and track['id'] in error.reasons)
                        if not picked and (track['id'] in archived_curator_ids or frozen_tempo_miss):
                            self.archive_preflight_misses[track['id']] = timed_reserve_catalog_witness(track)
                            if frozen_tempo_miss:
                                session.event('The recording did not fit the protected tempo route. Checking another recording.',
                                              'queue',trackId=track['id'],stage='refill-tempo-preflight-rejected')
                        continue
                    picked.append(track)
                    if appearances is not None:appearances.update(credit(track.get('artist')))
                    candidates = [row for row in candidates if row['id'] != track['id']]
                    break
                else:
                    break
            if picked:
                selected = [t['id'] for t in picked]
                if timed_set:
                    self.staged_native_supply = set(selected)
                queued = session.state['queuedUpdate']
                if strict_era:
                    for row in queued['tracks']:
                        if row['id'] in selected and row['id'] in self.era_leads:
                            row['firstRelease'] = curated_opening.release_receipt(self.era_leads[row['id']])
                if selected[0] not in operator_deferred:
                    queued['rollingTrackId'] = selected[0]
                    if len(selected) > 1:
                        queued['rollingTrackIds'] = selected
                    if timed_set:
                        queued['timedScope'] = self.timed_scope
                        reserve_ids = [track_id for track_id in selected
                                       if track_id in reserve_matches or track_id in tail_retry_matches
                                       or track_id in native_curator_ids]
                        if reserve_ids:
                            queued['timedReserveScope'] = {'scope':self.timed_reserve_scope,'trackIds':reserve_ids}
                            if native_curator_ids.intersection(selected):
                                queued['timedReserveScope']['source'] = 'curator-reference'
                    if tail_retry:
                        queued['ordinaryTailScope'] = {'scope':tail_retry.scope,'trackId':selected[0],
                                                       'body':tail_retry.job.ordinary_tail_witness[1]}
                        tail_retry.closed = True  # This verified row gets one preparation opportunity.
                    if trajectory:
                        queued['genreTrajectoryScope'] = {'phase':trajectory_scope,'trackId':selected[0],
                                                          'context':phase_context}
                        session.event(f"Preparing {picked[0]['title']} for this genre trajectory.",'genre-selection',
                                      phaseIndex=trajectory['phaseIndex'],trackId=selected[0],
                                      genres=trajectory['genres'],
                                      **({'preferredGenre':preferred_member,
                                          'selectedGenre':genre_trajectory.genre_label(picked[0].get('genre'))}
                                         if preferred_member else {}),
                                      fallback=genre_trajectory.genre_label(picked[0].get('genre')) not in trajectory['genres'])
                if deferred:
                    session.update(timedContinuation=[t for t in deferred if t['id'] not in selected])
                if timed_set:
                    predecessor = tail
                    credit_history = list(order[-RECENT_ARTIST_TRACKS:])
                    for track in picked:
                        artist = credit(track.get('artist'))
                        evidence = {**facts[track['id']], 'adjacentCreditOverlap': sorted(
                            credit(predecessor.get('artist')) & artist)}
                        if rotate_artists and track['id'] not in operator_deferred and track['id'] not in pins:
                            overlap = artist & recent_credits(credit_history)
                            evidence['recentCreditOverlap'] = sorted(overlap)
                            evidence['artistRotation'] = ('continuity-fallback' if alternates_recent_artists(credit_history,artist)
                                                          else 'recent-artist' if overlap or not artist else 'fresh-artist')
                        if relation := related_matches.get(track['id']):
                            evidence['relatedArtistSupply'] = {'artist':relation.name,'artistId':relation.artist_id,
                                                               'sourceUrl':relation.source_url}
                        if track['id'] in native_curator_ids:
                            evidence['nativePreparationSource'] = 'curator-reference'
                        session.event(f"Selected {track['title']} for a measured queue slot.", 'queue',
                                      trackId=track['id'], currentCatalogMatch=track['id'] in live_matches,
                                      musicEvidence=evidence)
                        predecessor = track
                        credit_history.append(track)
                session.update(rollingQueue={'status': 'preparing', 'next': picked[0]['title']})
                if redirect and selected[0] not in operator_deferred:
                    if self.matches_redirect(picked[0], redirect, session.loader.namespace):
                        queued['genreRedirectScope'] = {
                            'requestId': redirect['requestId'], 'genre': redirect['genre'], 'trackId': selected[0],
                            'context': genre_redirect.context(state),
                        }
                        session.update(genreRedirect={**redirect, 'status': 'preparing', 'trackId': selected[0]})
                        session.event(f"Preparing {redirect['genre']} for a measured handoff.",
                                      'queue', trackId=selected[0], stage='genre-redirect-preparing')
                    else:
                        self.finish_genre_redirect(session, redirect)
                return

            if tail_retry:
                self.close_ordinary_tail_retry(session,tail_retry)
                return
            if redirect and not operator_deferred:
                if self.reserve_genre_redirect(session, state, order, redirect, related_artists, lookahead_seconds):
                    return
                self.finish_genre_redirect(session, redirect)
            if timed_set:
                self.staged_native_supply.clear()
                if self.unresolved_exact_results:
                    # The existing admission path has tried the available
                    # candidates against the frozen route and staged none.
                    self.exact_native_misses = min(NATIVE_MISSES_BEFORE_FALLBACK,
                                                   self.exact_native_misses+self.unresolved_exact_results)
                    self.unresolved_exact_results = 0
            if (preferred_member and discovery_allowed and upcoming and not operator_deferred
                    and self.probe_trajectory(session,state,order,style,related_artists,slack,
                                              lookahead_seconds,member=preferred_member)):
                return
            if session.catalog_job and not session.catalog_job.done:
                return
            if not discovery_allowed or slack < (9 if quick else TIMED_CATALOG_RESERVE_SECONDS):
                return
            retry_scope = (self.explicit_genre_tail_scope(session)
                           if timed_genres and not (era or trajectory or redirect or direction_limit) else None)
            retry_runway = min(slack, tail_runway)
            if retry_scope and retry and retry.scope == retry_scope:
                if (not retry.closed and retry.job is session.catalog_job and retry.job.done
                        and not retry.job.timed_tail_retry_revoked):
                    if tail_runway >= EXPLICIT_TAIL_RETRY_BUDGET and monotonic() < retry.ready_at:
                        return
                    if retry_runway >= EXPLICIT_TAIL_RETRY_BUDGET and len(retry.attempts) < EXPLICIT_TAIL_RETRY_PAGES:
                        resume = self.continued_genre_retry(session,retry,retry_runway)
                        if resume and monotonic() < resume[1]:
                            return
                        if self.search(session,state,order,style,True,low_reserve=True,tail_retry=retry,
                                       resumed_attempt=resume[0] if resume else None,relations=genre_peers):
                            return
                retry.closed = True
                if state['rollingQueue'].get('status') != 'held':
                    session.update(rollingQueue={'status':'held'})
                return
            if reserve_allowed and self.start_timed_reserve_page(session,state,order,style,genre_peers):
                return
            prioritize_neighbor = timed_set and upcoming <= 2 and lookahead_seconds > RELATED_PREFETCH_START_SECONDS
            early_authority = (self.early_native_authority(session, single_successor=timed_genres)
                          if (timed_genres and 1 <= upcoming <= 2
                              or timed_set and upcoming == 2 and self.exact_native_misses >= NATIVE_MISSES_BEFORE_FALLBACK)
                          and lookahead_seconds > RELATED_PREFETCH_START_SECONDS
                          else None)
            if early_authority and early_authority[0] == self.early_native_slot:
                early_authority = None
            searching = self.search(session,state,order,style,timed_set,relations=related_artists,
                                    direct_neighbor=prioritize_neighbor, low_reserve=upcoming<=1,
                                    direction_limit=direction_limit, ordinary_reservation=ordinary_reservation,
                                    early_authority=early_authority)
            # The next full overlap and preload can leave less than one catalog
            # window in a 30-second set. Use the last clear window at three.
            early_inferred_page = (upcoming == 3 and cadence_max == 30 and unqualified_artist(state)
                                   and lookahead_seconds >= TIMED_CATALOG_RESERVE_SECONDS)
            if (not searching and discovery_allowed and timed_set and (upcoming <= 2 or early_inferred_page) and style
                    and len((session.state.get('startup') or {}).get('requestedIds', ())) == 1
                    and self.hyphy_curator.enabled and not (direction_limit or era or trajectory or redirect
                                                            or requested_era(state) or timed_genres)):
                searching = self.search(session,state,order,style,True,inferred_genre_page=True)
            if not searching and retry_scope and self.schedule_explicit_genre_tail_retry(session,retry_scope,retry_runway):
                return
            if not searching and state['rollingQueue'].get('status') != 'held':
                session.update(rollingQueue={'status':'held',**({'reason':'no-verified-style-or-catalog'}
                               if timed_set and (not style or not folder) else {})})

    @staticmethod
    def timed_artist_scope(session):
        state = session.state
        return (timed_reserve_scope(state,session.folder),session._transport_generation,state['index'],
                (state.get('executionPlan') or {}).get('id'),tuple(row['id'] for row in state['order']),
                tempo_planner.protected_handoff_tempo(state))

    def defer_timed_artist_repeat(self, session, state, order, style, relations, runway, *, native_provider=None):
        """Give independently credited exact leads one bounded slot before a repeat."""
        folder = (session.folder or {}).get('id')
        if not self.hyphy_curator.enabled or not style or not folder or not ordinary_curator_allowed(session.state):
            return False
        scope = self.timed_artist_scope(session)
        now = monotonic()
        slack = runway-RELATED_PREFETCH_YIELD_SECONDS
        probe = self.artist_rotation_probe
        current = session.catalog_job
        identity = current.rolling_identity if current else None
        linked = identity[-1] if identity else None
        can_borrow = not native_provider or bool(linked and identity[3]
                                                and linked[0]==native_provider and current.required_folder==folder)
        recent = recent_credits(order)
        displaced = None
        if probe and probe.scope==scope:
            if now>=probe.deadline or slack<=0:
                if probe.owns_job and probe.job is current and not current.done:
                    current.finish('The artist search yielded to the next measured handoff.')
                return False
            if probe.job is not None:
                return current is probe.job and not current.done and (probe.owns_job or can_borrow)
        else:
            if not finite(slack) or slack<=0:
                return False
            probe = ArtistRotationProbe(scope,now+min(TIMED_ARTIST_SEARCH_SECONDS,slack))
        if current and not current.done:
            stamped = getattr(current,'artist_rotation_anchor',None)
            owner, anchor = stamped if isinstance(stamped,tuple) else (None,None)
            related = current.related_prefetch
            requested = identity[0] if identity else credit(related.name) if isinstance(related,RelatedArtist) else anchor
            if (not current.rolling or current.timed_scope!=self.timed_scope or current.external_request_id is not None
                    or not requested):
                return False
            if requested.isdisjoint(recent):
                if not can_borrow:
                    return False
                # Give an existing exact search a short chance. Its original
                # owner still controls the job, even if this wait expires.
                probe.job = current
                self.artist_rotation_probe = probe
                return True
            if not (owner==scope and anchor and anchor & recent):
                return False
            displaced = current
        self.artist_rotation_probe = probe

        def independent(name):
            names = credit(name)
            return bool(names and names.isdisjoint(recent))

        related = tuple(row for row in relations if isinstance(row,RelatedArtist) and row.public_seed_id()
                        and independent(row.name) and any(artist_matches(anchor,row.anchor) for anchor in (order[0],order[-1])))
        genres = requested_opening_genres(state)
        leads = self.hyphy_curator.hints(state,order,style,related,activity=session.event,searched=self.searched,
                                        **({'crate':session.crate} if genres else {}))
        exact = tuple(lead for lead in leads if independent(lead['artist']) and not self.repeats_manual_program(lead))
        if not (exact and self.search(session,state,order,style,True,only_leads=exact,displaced=displaced)
                or related and self.search_related(session,state,order,style,related,None,displaced=displaced)):
            if not self.pending_curator(state,order,style,True,len(order)-state['index']<=2):
                probe.deadline = now
                return False
            return monotonic()<probe.deadline

        job = probe.job = session.catalog_job
        probe.owns_job = True
        job.timed_artist_rotation = True
        job.required_folder = folder
        job.target = job.quota = 1
        job.max_rows = min(job.max_rows,8)
        job.deadline = job.clock() + max(0,probe.deadline-monotonic())
        prior_authorize, prior_accepts = job.authorize, job.rolling_accepts

        def authorize():
            prior_authorize()
            if (session.cancel.is_set() or session.catalog_job is not job or self.artist_rotation_probe is not probe
                    or self.timed_artist_scope(session)!=scope or session.state.get('queuedUpdate')
                    or monotonic()>=probe.deadline):
                raise RollingCatalogRevoked()

        def accepts(row):
            if not independent(row.get('artist')):
                return False
            if native_provider:
                reference = exact_native_catalog_reference(row['id'],row.get('catalog'))
                if not reference or reference[0]!=native_provider:
                    return False
            return prior_accepts(row)

        job.authorize = authorize
        job.rolling_accepts = accepts
        session.event('Checking for a different artist before the next mix.', 'hyphy-curator-discovery',
                      stage='artist-rotation-search')
        return True

    @staticmethod
    def explicit_genre_tail_scope(session):
        state = session.state
        order = state['order']
        if (not order or not timed_refill_allowed(state) or state['phase'] != 'playing' or state.get('resumeBlocked')
                or state.get('queuedUpdate') or session.background_job or not ordinary_curator_allowed(state)
                or len(order) - state['index'] != 1 or len(requested_opening_genres(state)) != 1
                or requested_era(state) or genre_trajectory.refill_target(state) or genre_redirect.active(state)):
            return None
        scope = timed_reserve_scope(state,session.folder)
        return (scope,discovery_genre_tempo(state,order),state['index'],order[-1]['id']) if scope[-1] else None

    @staticmethod
    def owned_explicit_genre_page(session, scope, job):
        state = session.state
        genres = requested_opening_genres(state)
        reserve, tempo_scope, _, _ = scope
        catalog_scope = reserve[0]
        folder = catalog_scope[2]
        feedback = playback_feedback_scope({**state,'catalogFolder':session.folder})
        page = (*feedback, dj_settings.selection_epoch(state), genres, reserve, tempo_scope, normalized(genres[0]))
        return (job and job.done and job.matched == 0 and job.timed_scope == catalog_scope and job.genre_page == page
                and (job.bpm_min,job.bpm_max) == tempo_scope[1]
                and job.required_folder == folder and (job.folder or {}).get('id') == folder)

    @staticmethod
    def confirmed_genre_cursor(session, scope, job):
        visible = job.genre_page_visible_rows
        start, next_row = job.genre_page_start, job.genre_page_next
        if (job.genre_page_index != session.state['index'] or job.examined < 1
                or type(visible) is not int or type(start) is not int or type(next_row) is not int
                or not 0 <= start < next_row < min(visible,TRAJECTORY_CATALOG_MAX_OFFSET)):
            return None
        try:
            current, _ = copilot_commands.playing_pair(session.state)
        except ValueError:
            return None
        if current.get('id') != scope[-1] or current.get('loaded') is not True:
            return None
        return job.genre_page[-1], next_row

    def interrupted_genre_cursor(self, session, scope, job):
        unavailable = job.genre_page_unavailable
        if (not isinstance(unavailable,tuple) or len(unavailable)!=2 or unavailable[0]!='read'
                or not finite(unavailable[1])):
            return None
        cursor = self.confirmed_genre_cursor(session,scope,job)
        return (cursor,unavailable[1]+NATIVE_GENRE_PAGE_COOLDOWN) if cursor else None

    def continued_genre_retry(self, session, retry, runway):
        """Continue a partially read base page without taking every fallback slot."""
        job = retry.job
        if (not retry.resume_page or not self.owned_explicit_genre_page(session,retry.scope,job)
                or job.genre_page_exhausted or job.examined <= job.native_rejections.get('unreadRow',0)):
            return None
        if job.genre_page_unavailable is not None:
            progress = self.interrupted_genre_cursor(session,retry.scope,job)
        elif (not retry.completed_page_resumed and job.genre_page_limit_cursor is not None
                and job.genre_page_limit_cursor == job.genre_page_next):
            cursor = self.confirmed_genre_cursor(session,retry.scope,job)
            progress = (cursor,monotonic()) if cursor else None
        else:
            return None
        if not progress:
            return None
        (key,cursor), ready_at = progress
        previous = [offset for term,offset in retry.attempts if term==key]
        if (not previous or cursor <= max(previous) or len(previous) >= EXPLICIT_TAIL_RETRY_PAGES-1
                or runway < EXPLICIT_TAIL_RETRY_BUDGET + max(0,ready_at-monotonic())):
            return None
        return progress

    def schedule_explicit_genre_tail_retry(self, session, scope, runway):
        """Retry an exhausted page or resume a positively observed unread slice."""
        if not finite(runway) or runway < EXPLICIT_TAIL_RETRY_BUDGET + NATIVE_GENRE_PAGE_COOLDOWN:
            return False
        retry = self.timed_genre_tail_retry
        job = session.catalog_job
        if (retry and retry.scope == scope) or not self.owned_explicit_genre_page(session,scope,job):
            return False
        resume = not job.genre_page_exhausted
        ready_at = monotonic()+NATIVE_GENRE_PAGE_COOLDOWN
        if resume:
            progress = self.interrupted_genre_cursor(session,scope,job)
            if not progress:
                return False
            ready_at = max(monotonic(),progress[1])
        self.timed_genre_tail_retry = ExplicitGenreTailRetry(scope,ready_at,job,resume_page=resume)
        session.update(rollingQueue={'status':'searching','reason':'native-genre-tail-retry'})
        if resume:
            session.event('The catalog read was interrupted. The same page will resume while the current track plays.',
                          'queue',stage='native-genre-tail-read-resume')
        else:
            session.event('The catalog page is exhausted. A same-genre retry is scheduled while the current track plays.',
                          'queue',stage='native-genre-tail-retry')
        return True

    def rearm_held_explicit_genre_tail(self, session, current, verified_runway):
        """Reopen the catalog retry window when a held penultimate page reaches the tail."""
        with session.lock:
            if (session.state.get('rollingQueue') != {'status':'held'} or not self.hyphy_curator.enabled
                    or session.cancel.is_set() or not finite(verified_runway)
                    or EXPLICIT_ROTATION_LIMIT.search(normalized(session.state.get('agentDirection')))):
                return False
            scope = self.explicit_genre_tail_scope(session)
            if not scope or current.get('id') != scope[-1] or current.get('playing') is not True:
                return False
            runway = min(verified_runway, session.recording_preparation_runway(scope[-1],current))
            return self.schedule_explicit_genre_tail_retry(session,scope,runway)

    def tick_explicit_genre_tail(self, session, current, slack, *, lookahead_seconds, tail_runway):
        if self.rearm_held_explicit_genre_tail(session,current,tail_runway):
            return  # The next deck sample budgets discovery with the new searching state.
        if self.recover_exhausted_genre_from_archive(session,current,tail_runway):
            return
        self.tick(session,slack,lookahead_seconds=lookahead_seconds,tail_runway=tail_runway)

    def exhausted_genre_archive_authority(self, session, current, verified_runway, retry):
        state = session.state
        if (state.get('rollingQueue') != {'status':'held'} or not session.native_analysis
                or not self.hyphy_curator.enabled or not finite(verified_runway)
                or not retry or not retry.closed or retry.job is not session.catalog_job):
            return None
        job = retry.job
        direction = state.get('agentDirection')
        startup = state.get('startup') or {}
        scope = self.explicit_genre_tail_scope(session)
        if (not scope or retry.scope!=scope or not isinstance(direction,str) or not direction.strip()
                or EXPLICIT_ROTATION_LIMIT.search(normalized(direction))
                or state.get('timedContinuation') or state.get('mixStyle')!='phrase'
                or not startup.get('id') or startup.get('status')!='ready'
                or startup.get('playingAt')!=state.get('startedAt')
                or startup.get('openingId')!=state['order'][0]['id']
                or not job.done or not job.rolling or job.timed_tail_retry_scope!=scope
                or job.external_request_id is not None or job.timed_tail_retry_revoked or job.matched
                or job.genre_page_unavailable is not None
                or not (job.genre_page_exhausted or job.examined>job.native_rejections.get('unreadRow',0))
                or (state.get('catalogSearch') or {}).get('status')!='complete'):
            return None
        folder = scope[0][0][2]
        if job.required_folder!=folder or (job.folder or {}).get('id')!=folder:
            return None
        lease = self.archive_preparation_scope(session)
        if (not lease or not lease[3] or lease[-1] is None
                or getattr(session.loader,'supports_exact_automatic_preparation',False) is not True
                or getattr(session.loader,'supports_scoped_load',False) is not True):
            return None
        try:
            playing, paused = copilot_commands.playing_pair(state)
        except ValueError:
            return None
        previous = state['transitions'][-1] if state['transitions'] else {}
        owned_paused = (paused.get('loaded') is False and not paused.get('id')
                        or state['index']>0 and paused.get('loaded') is True and previous.get('verified') is True
                        and paused.get('id')==state['order'][state['index']-1]['id']==previous.get('from')
                        and playing['id']==previous.get('to'))
        if (playing['id']!=scope[-1] or playing.get('loaded') is not True
                or current.get('id')!=playing['id'] or current.get('playing') is not True or not owned_paused):
            return None
        runway = min(verified_runway,copilot_commands.continuation_runway(state.get('analysis'),playing),
                     session.recording_preparation_runway(playing['id'],playing))
        return ('held-genre-archive',scope,startup['id'],lease),lease,runway

    def recover_exhausted_genre_from_archive(self, session, current, verified_runway):
        """Give an exhausted native retry one independent, metadata-only archive check."""
        observed_at = monotonic()
        with session.lock:
            retry = self.timed_genre_tail_retry
            probe = retry.archive if retry else None
            if probe is not None and (probe.finished or observed_at>=probe.deadline):
                probe.finished = True
                return False
            authority = self.exhausted_genre_archive_authority(session,current,verified_runway,retry)
            if not authority:
                if probe is not None:
                    probe.finished = True
                return False
            scope, lease, runway = authority
            ready = getattr(self.hyphy_curator,'ready_archive_native_hints',None)
            completed = getattr(self.hyphy_curator,'completed_archive_native_hints',None)
            status = getattr(self.hyphy_curator,'archive_native_lookup_status',None)
            if not all(map(callable,(ready,completed,status))):
                return False
            reserve = retry.scope[0]
            catalog_scope = reserve[0]
            folder, provider = catalog_scope[2], reserve[-1]
            if probe is None:
                available = runway-EXPLICIT_TAIL_RETRY_BUDGET
                if available<=0:
                    return False
                cutoff = observed_at+min(EXHAUSTED_GENRE_ARCHIVE_SECONDS,available)
                retry.archive = probe = ExhaustedGenreArchive(scope,cutoff)
            elif (probe.scope!=scope or monotonic()>=probe.deadline
                    or runway<EXPLICIT_TAIL_RETRY_BUDGET):
                probe.finished = True
                return False
            lookup = status(scope)
            if not probe.submitted:
                if lookup=='busy':
                    return False  # An older scope owns the worker. Keep the original deadline.
                state = session.rolling_queue_snapshot()
                order = state['order']
                excluded = ({row['id'] for row in (*state['candidates'],*order)}
                            | self.missed | self.measured_fit_misses | set(self.archive_preflight_misses)
                            | set(state.get('draftPreparationMissIds', ()))
                            | {row['trackId'] for row in state.get('recordingAvailability', ())})
                if monotonic()>=probe.deadline:
                    probe.finished = True
                    return False
                ready(state,order,scope=scope,provider=provider,crate=session.crate,
                      max_shift=state.get('maxTempoShift',8),excluded_ids=excluded)
                lookup = status(scope)
                if lookup not in ('pending','complete'):
                    return False
                probe.submitted = True
                session.event('Checking verified archive recordings while the current track plays.', 'queue',
                              stage='held-genre-archive-search')
            if lookup=='pending':
                return False
            if lookup!='complete' or monotonic()>=probe.deadline:
                probe.finished = True
                return False
            rows = completed(scope)
            probe.finished = True
            if not rows:
                return False
            state = session.rolling_queue_snapshot()
            order = state['order']

            def authorized():
                actual = self.exhausted_genre_archive_authority(session,current,verified_runway,retry)
                return bool(monotonic()<probe.deadline and actual and actual[:2]==(scope,lease)
                            and actual[2]>=EXPLICIT_TAIL_RETRY_BUDGET)

            genres = requested_opening_genres(state)
            style, = genres
            base_eligible = self.fresh_native_supply(state,order,style,folder,session.loader.namespace,requested=genres)
            failed = set(self.archive_preflight_misses) | set(state.get('draftPreparationMissIds', ()))
            previous = credit(order[-1].get('artist'))
            window = tempo_planner.native_recording_tempo_window(*lease[-1])
            if window is None:
                return False

            def matches_preparation(track, reference):
                names, bpm = credit(track.get('artist')),track.get('bpm')
                return (track['id'] not in failed and reference[0]==provider
                        and previous and names and previous.isdisjoint(names)
                        and finite(bpm) and window[0]<=bpm<=window[1]
                        and session.loader.automatic_preparation_handle(track) is not None)

            prior_candidates = session.state['candidates']
            try:
                tracks = self.admit_archived_preparation_leads(session,rows,provider,base_eligible,
                    matches_preparation,lease,limit=1,authorized=authorized)
                if not tracks:
                    return False
                track, = tracks
                track_id = track['id']
                session.revise_queue([*(row['id'] for row in order),track_id],source='planner',
                    reason=f"Continuing the set with {track['title']}.",announce=False,authorize_stage=authorized)
            except (BridgeError,ValueError,OSError):
                session.state['candidates'] = prior_candidates
                return False
            draft = session.state['queuedUpdate']
            draft.update(rollingTrackId=track_id,timedScope=catalog_scope,
                         timedReserveScope={'scope':reserve,'trackIds':[track_id],'source':'curator-reference'})
            self.staged_native_supply = {track_id}
            session.update(rollingQueue={'status':'preparing','next':track['title']})
            session.event('An exact archived recording is ready for normal mix preparation.', 'queue',
                          trackId=track_id,stage='held-genre-archive-preparing')
            return True

    def exact_genre_preparation_leads(self, session, state, order, style, genres, candidates, *,
                                      archive_runway, eligible, lease, ready_only=False):
        """Corroborate ranked native IDs for muted preparation only."""
        ready = getattr(self.hyphy_curator,'ready_native_hints',None)
        loader = session.loader
        folder = (session.folder or {}).get('id')
        provider = timed_reserve_provider(order,folder)
        plan = session.state.get('executionPlan') or {}
        if (not callable(ready) or not provider or not session.native_analysis or state.get('mixStyle')!='phrase'
                or state.get('resumeBlocked')
                or not ordinary_curator_allowed(state) or plan.get('orderIds') != [row['id'] for row in order]
                or getattr(loader,'supports_exact_automatic_preparation',False) is not True
                or getattr(loader,'supports_scoped_load',False) is not True):
            return [], set()
        try:
            playing, cued = copilot_commands.playing_pair(session.state)
        except ValueError:
            return [], set()
        if (playing.get('loaded') is not True
                or (state['index']+1 < len(order) and cued.get('loaded') is not True)):
            return [], set()
        previous = credit(order[-1].get('artist'))
        handoff = tempo_planner.protected_handoff_tempo(state,order)
        window = tempo_planner.native_recording_tempo_window(*handoff) if handoff else None
        recent = recent_credits(order) if ready_only else set()
        if ready_only and (not window or not recent or playing.get('id')==order[-1]['id']):
            return [], set()

        def matches_preparation(track, reference):
            names = credit(track.get('artist'))
            return (reference and reference[0] == provider and names and previous.isdisjoint(names)
                    and names.isdisjoint(recent)
                    and timed_catalog_recording(track,folder,style,loader.namespace,requested=genres)
                    and loader.automatic_preparation_handle(track) is not None)

        by_reference = {}
        operator_sources = state['setlist'].get('sourceById',{})
        pins = set(state.get('setPins',()))
        for track in candidates:
            if ready_only and (track['id'] in pins or operator_sources.get(track['id'])=='operator'):
                continue
            if ready_only and self.ready_diversity_misses.get(track['id'])==timed_reserve_catalog_witness(track):
                continue
            reference = exact_native_catalog_reference(track['id'],track.get('catalog'))
            if ((window is None or window[0] <= track['bpm'] <= window[1])
                    and matches_preparation(track,reference)):
                by_reference[reference] = track
        leads = ()
        if by_reference:
            if ready_only:
                leads = ready(state,order,style)
                if lease!=self.archive_preparation_scope(session):
                    return [], set()
            else:
                leads = ready(state,order,style,refresh_candidates=tuple(by_reference.values()),activity=session.event,
                              report_pending=True)
        found = {}
        for lead in leads[:3] if isinstance(leads,(tuple,list)) else ():
            reference = lead.get('native_reference') if isinstance(lead,dict) else None
            if not isinstance(reference,tuple) or len(reference)!=2 or not all(isinstance(part,str) for part in reference):
                continue
            track = by_reference.get(reference)
            if track is not None and self.matches_native_lead(lead,track):
                found.setdefault(track['id'],track)
        if ready_only or found or not lease or not callable(eligible):
            return list(found.values()), set()
        opening_scope = self.opening_archive_scope(session)
        completed = getattr(self.hyphy_curator,'completed_archive_native_hints',None)
        rows = ()
        if (opening_scope and session.state['startup']['status']=='ready'
                and callable(completed) and archive_runway >= TIMED_CATALOG_RESERVE_SECONDS):
            rows = self.admit_archived_preparation_leads(
                session,completed(opening_scope),provider,eligible,matches_preparation,lease,opening_scope=opening_scope)
            if rows:
                session.event('An exact first successor is ready for muted preparation.',
                              'hyphy-curator-discovery',stage='first-successor-prefetched')
        if not rows and archive_runway >= EXPLICIT_TAIL_RETRY_BUDGET:
            rows = self.recall_archived_preparation_leads(session,state,order,provider,eligible,matches_preparation,lease,
                                                          start_lookup=leads is not None)
        return rows, {track['id'] for track in rows}

    @staticmethod
    def matches_native_lead(lead, track):
        return (normalized(lead.get('title')) == normalized(track.get('title'))
                and credit(lead.get('artist')) == credit(track.get('artist'))
                and normalized(lead.get('version')) == normalized(track.get('remix')))

    @staticmethod
    def archive_preparation_scope(session):
        current = session.state
        if (not timed_refill_allowed(current) or current['phase']!='playing' or current.get('resumeBlocked')
                or current.get('queuedUpdate') or session.background_job or session.cancel.is_set()):
            return None
        try:
            current_pair = copilot_commands.playing_pair(current)
        except ValueError:
            return None
        plan = current.get('executionPlan') or {}
        order_ids = tuple(row['id'] for row in current['order'])
        if not plan.get('applied') or tuple(plan.get('orderIds',())) != order_ids:
            return None
        return (timed_reserve_scope(current,session.folder),session._transport_generation,
                current['index'],plan.get('id'),order_ids,current.get('maxTempoShift',8),
                tuple((deck['deck'],deck.get('id'),deck.get('loaded')) for deck in current_pair),
                tempo_planner.protected_handoff_tempo(current))

    def recall_archived_preparation_leads(self, session, state, order, provider, eligible, matches_preparation, lease, *,
                                          start_lookup):
        failed = frozenset(self.archive_preflight_misses)
        scope = lease,failed
        if start_lookup:
            ready = getattr(self.hyphy_curator,'ready_archive_native_hints',None)
            if not callable(ready):
                return []
            excluded = ({row['id'] for row in (*state['candidates'],*order)}
                        | failed | self.missed | self.measured_fit_misses | set(state.get('draftPreparationMissIds',()))
                        | {row['trackId'] for row in state.get('recordingAvailability',())})
            rows = ready(state,order,scope=scope,provider=provider,crate=session.crate,
                         max_shift=session.state.get('maxTempoShift',8),excluded_ids=excluded)
        else:
            completed = getattr(self.hyphy_curator,'completed_archive_native_hints',None)
            rows = completed(scope) if callable(completed) else ()
        return self.admit_archived_preparation_leads(session,rows,provider,eligible,matches_preparation,lease)

    def admit_archived_preparation_leads(self, session, rows, provider, eligible, matches_preparation, lease, *,
                                         opening_scope=None, limit=None, authorized=None):
        if not isinstance(rows,tuple):
            return []
        accepted = []
        for lead, track in rows:
            ref = exact_native_catalog_reference(track['id'],track.get('catalog'))
            if (ref is not None and ref==lead.get('native_reference') and eligible(track)
                    and self.matches_native_lead(lead,track) and matches_preparation(track,ref)):
                accepted.append(track)
                if limit is not None and len(accepted)==limit:
                    break
        if not accepted:
            return []
        preserve = (*self.live_matches,*self.verified_references,*self.timed_reserve_matches,*self.related_matches)
        admitted = session.admit_recalled_metadata(accepted,provider=provider,preserve=preserve,
            authorize=lambda: (authorized is None or authorized()) and self.archive_preparation_scope(session)==lease and (
                opening_scope is None or (self.opening_archive_scope(session)==opening_scope
                    and session.state['startup']['status']=='ready')))
        by_id = {row['id']:row for row in session.state['candidates']}
        return [by_id[tid] for tid in admitted]

    @staticmethod
    def matches_era(era, lead, track):
        if lead is None:
            return False
        from hyphy_curator.opening import OpeningBrief
        direction = OpeningBrief(genres=tuple(era.get('genres') or ([era['genre']] if era.get('genre') else [])),
                                 start_year=era['startYear'], end_year=era.get('endYear', era['startYear'] + 9))
        return curated_opening.record_matches(lead, direction, track)

    def recall_exact_era_leads(self, session, leads, keep):
        """Remember proven native IDs so the spare can verify them without browsing."""
        loader = getattr(session,'loader',None)
        if getattr(loader,'supports_exact_automatic_preparation',False) is not True:
            return ()
        ids = {}
        for lead in leads:
            recording_lead = lead.get('recording_lead')
            reference = getattr(recording_lead,'native_reference',None) or lead.get('public_reference')
            if not isinstance(reference,tuple) or len(reference)!=2:
                continue
            provider, key = reference
            source = next((item for item in SOURCES.values() if item.id==provider),None)
            if source is None:
                continue
            locator = f'netsearch://{source.prefix}{key}'
            if catalog_reference(locator)!=(source,key):
                continue
            identity = recording_id('virtualdj',locator_digest(locator))
            if identity not in keep and not session.availability.blocked(identity):
                ids[identity] = recording_lead
        if not ids:
            return ()
        era = session.state['rollingEra']
        verified = []
        for row in session.hydrate_records(list(ids),keep=keep):
            lead = ids.get(row['id'])
            if loader.automatic_preparation_handle(row) is not None and self.matches_era(era, lead, row):
                self.era_leads[row['id']] = lead
                verified.append(row)
        return verified

    def start_ordinary_tail_retry(self, session, state, order, style, runway):
        minimum = TIMED_CATALOG_RESERVE_SECONDS + ORDINARY_TAIL_CATALOG_SECONDS
        if (not finite(runway) or runway <= minimum or session.background_job
                or self.ordinary_tail_retry and self.ordinary_tail_retry.index==state['index']):
            return False
        scope = ordinary_tail_scope(session.state,session.folder)
        renew = getattr(self.hyphy_curator,'renew_expired_hints',None)
        if (not scope or not callable(renew) or session.catalog_job and not session.catalog_job.done
                or getattr(session.loader,'supports_scoped_load',False) is not True
                or EXPLICIT_ROTATION_LIMIT.search(normalized(state.get('agentDirection')))):
            return False
        discovery_options = {'crate':session.crate} if state.get('rollingEra') or requested_opening_genres(state) else {}
        future = renew(state,order,style,activity=session.event,searched=self.searched,**discovery_options)
        if future is None:
            return False
        deadline = self.hyphy_curator.clock()+runway-TIMED_CATALOG_RESERVE_SECONDS
        self.ordinary_tail_retry = OrdinaryTailRetry(state['index'],scope,future,deadline)
        session.event('Checking once more for a compatible recording before the last verified exit.','queue')
        return True

    def close_ordinary_tail_retry(self, session, retry, *, hold=True):
        retry.closed = True
        if self.hyphy_curator.future is retry.future:
            self.hyphy_curator.retire_pending_hints()
        if retry.job and session.catalog_job is retry.job and not retry.job.done:
            retry.job.finish(str(RollingCatalogRevoked()))
        if hold and session.state.get('rollingQueue'):
            session.update(rollingQueue={'status':'held'})

    def advance_ordinary_tail_retry(self, session, state, order, style, retry, runway):
        """Resolve a single renewal through the same native catalog and preparation path."""
        if retry.closed:
            return False
        clock = self.hyphy_curator.clock
        if ordinary_tail_scope(session.state,session.folder)!=retry.scope:
            self.close_ordinary_tail_retry(session,retry,hold=False)
            return False
        if not finite(runway) or runway<=TIMED_CATALOG_RESERVE_SECONDS or clock()>=retry.deadline:
            self.close_ordinary_tail_retry(session,retry)
            return False
        if retry.job:
            if session.catalog_job is not retry.job:
                self.close_ordinary_tail_retry(session,retry)
                return False
            return retry.job.done
        if (self.hyphy_curator.future is not retry.future
                or not self.pending_curator(state,order,style,False,True)):
            self.close_ordinary_tail_retry(session,retry)
            return False
        leads, lease = self.hyphy_curator.ready_reserved_hints(state,order,style,searched=self.searched)
        if lease is None:
            return False  # The exact admitted Future is still pending.
        now = clock()
        if not leads or now>=lease or not self.search(session,state,order,style,False,only_leads=leads):
            self.close_ordinary_tail_retry(session,retry)
            return False
        job = retry.job = session.catalog_job
        job.ordinary_tail_retry = True
        job.reuse_matches = True
        job.target = job.quota = 1
        job.max_rows = ORDINARY_TAIL_CATALOG_ROWS
        job.deadline = min(job.deadline,job.clock()+min(ORDINARY_TAIL_CATALOG_SECONDS,
                           now+runway-TIMED_CATALOG_RESERVE_SECONDS-clock(),
                           min(lease,retry.deadline)-clock()))
        baseline = job.authorize

        def authorize():
            baseline()
            if session.state.get('queuedUpdate') or ordinary_tail_scope(session.state,session.folder)!=retry.scope:
                raise RollingCatalogRevoked()

        job.authorize = authorize
        return False

    def probe_trajectory(self, session, state, order, style, relations, slack, lookahead, *, member=None):
        """Give another compatible genre or credit one bounded catalog window."""
        if not finite(slack) or not finite(lookahead):
            return False
        runway = min(slack,lookahead)
        reserve = TIMED_CATALOG_RESERVE_SECONDS
        if runway<=reserve or (member is not None and runway<reserve+1):
            return False
        job = session.catalog_job
        if job and not job.done:
            waiting = (getattr(job,'trajectory_scope',None)==self.trajectory_scope
                       and getattr(job,'trajectory_target_only',False)
                       and (member is None or getattr(job,'trajectory_member',None)==member)
                       and job.clock()<job.deadline)
            if waiting and member is not None:
                try:
                    job.authorize()
                except RollingCatalogRevoked as exc:
                    job.finish(str(exc))
                    return False
            return waiting
        if self.trajectory_probe_index==state['index']:
            return False
        if self.search(session,state,order,style,False,lookahead=True,relations=relations,
                       trajectory_only=True,trajectory_member=member):
            job = session.catalog_job
            job.trajectory_probe = True
            seconds = runway-reserve
            if member is not None:
                seconds = min(seconds,TRAJECTORY_MEMBER_PROBE_SECONDS)
                session.event(f'Checking {member} for the requested genre split.','genre-selection',
                              stage='probing-member',preferredGenre=member)
            job.deadline = min(job.deadline,job.clock()+seconds)
            self.trajectory_probe_index = state['index']
            return True
        return member is None and self.pending_curator(state,order,style,False,True)

    @staticmethod
    def matches_redirect(row, redirect, namespace):
        return (genre_redirect.style(row.get('genre')) == redirect['genre']
                and timed_catalog_identity(row, redirect['context']['folderId'], namespace))

    def finish_genre_redirect(self, session, redirect):
        session.update(genreRedirect={**redirect, 'status': 'fallback'})
        session.event(f"No compatible {redirect['genre']} recording was verified in time. Keeping the prepared set.",
                      'queue', stage='genre-redirect-fallback')

    def observe_genre_redirect(self, session, state):
        request = state.get('genreRedirect') or {}
        if request.get('status') != 'preparing':
            return
        if (state.get('id'), state.get('startedAt')) != (
                request['context']['sessionId'], request['context']['startedAt']):
            return
        target = request['trackId']
        if any(row['id'] == target for row in state['order'][request['context']['index']+2:]):
            session.update(genreRedirect={**request, 'status': 'queued'})
            session.event(f"A measured {request['genre']} recording is queued.", 'queue',
                          trackId=target, stage='genre-redirect-queued')
            return
        queued = state.get('queuedUpdate') or {}
        if queued.get('status') == 'blocked' or not any(row['id'] == target for row in queued.get('tracks', ())):
            self.finish_genre_redirect(session, request)

    def reserve_genre_redirect(self, session, state, order, redirect, relations, lookahead):
        if (genre_redirect.crate_only(state) or not finite(lookahead) or lookahead <= genre_redirect.CATALOG_RESERVE_SECONDS
                or state['index']+1 >= len(order)):
            return False
        request = redirect['requestId']
        clock = getattr(self.hyphy_curator, 'clock', monotonic)
        window = self.redirect_window
        if not window or window['requestId'] != request:
            window = {'requestId':request, 'index':state['index'], 'deadline':clock()+GENRE_REDIRECT_SECONDS,
                      'searched':set(), 'attempts':0}
            self.redirect_window = window
        elif window['index'] != state['index'] and redirect['status'] == 'queued':
            window.update(index=state['index'], deadline=clock()+GENRE_REDIRECT_SECONDS, attempts=0)
            # A genre query can now yield an unheard successor. Exact
            # artist/title leads remain single-use for this request.
            window['searched'].discard(redirect['genre'])
        if clock() >= window['deadline']:
            return False
        job = session.catalog_job
        if job and not job.done:
            return True
        if window['attempts'] >= GENRE_REDIRECT_QUERIES:
            return False
        if self.search(session,state,order,redirect['genre'],False,relations=relations,
                       genre_request=redirect, genre_window=window):
            session.event(f"Checking the native catalog for {redirect['genre']}.",
                          'hyphy-curator-discovery', stage='genre-redirect-search')
            return True
        pending = getattr(self.hyphy_curator, 'pending_hints', None)
        return bool(callable(pending) and pending(state, order, redirect['genre']))

    def authorize_genre_catalog(self, session, job, redirect, state, window):
        context = genre_redirect.context(state)
        job.genre_redirect = redirect['requestId']
        job.required_folder = context['folderId']
        job.deadline = min(job.clock()+GENRE_REDIRECT_SECONDS, window['deadline'])
        job.target = job.quota = 1
        job.max_rows = GENRE_REDIRECT_CATALOG_ROWS
        job.reuse_matches = True
        available = self.fresh_native_supply(state, state['order'], timed_genre(redirect['genre']),
                                             context['folderId'], session.loader.namespace)

        def authorize():
            with session.lock:
                current = {**session.state, 'catalogFolder':session.folder}
                active = genre_redirect.active(current)
                if (session.cancel.is_set() or session.catalog_job is not job or not active
                        or any(active[key] != redirect[key] for key in ('requestId', 'genre', 'status', 'context'))
                        or genre_redirect.context(current)!=context or job.clock()>=job.deadline):
                    raise RollingCatalogRevoked()

        job.authorize = authorize
        job.rolling_accepts = lambda row: (available(row)
                and self.matches_redirect(row,redirect,session.loader.namespace))

    @staticmethod
    def ordinary_peer_roles(state):
        try:
            current,cued = copilot_commands.playing_pair(state)
        except ValueError:
            return None
        if current.get('loaded') is True and cued.get('loaded') is True:
            return current['deck'],cued['deck']
        return None

    def prefetch_curator_peer(self, session, state, order, style, leads, seconds, *, reserved_until=None):
        """Give a ready exact Curator lead one measured window before a repeat."""
        job = session.catalog_job
        if job and not job.done and getattr(job,'ordinary_curator_peer',False) is True:
            try:
                job.authorize()
                if finite(seconds) and seconds>TIMED_CATALOG_RESERVE_SECONDS and job.clock()<job.deadline:
                    return True
                job.finish('The exact peer search yielded to the next measured handoff.')
            except BridgeError as error:
                job.finish(str(error))
            return False
        if (not finite(seconds) or seconds<=TIMED_CATALOG_RESERVE_SECONDS or not timed_genre(style)
                or not ordinary_curator_allowed(state) or session.background_job
                or EXPLICIT_ROTATION_LIMIT.search(normalized(state.get('agentDirection')))):
            return False
        authority = genre_redirect.context(state)
        roles = self.ordinary_peer_roles(session.state)
        if not authority or not roles:
            return False
        attempt = (state['id'],state['startedAt'],state['index'])
        if self.ordinary_peer_attempt==attempt:
            return False
        tail = order[-1]
        displaced = job if job and not job.done else None
        if displaced and not self.displaceable_artist_search(displaced,state,tail):
            return False
        previous = credit(tail.get('artist'))
        budget = min(ORDINARY_RELATED_SEARCH_SECONDS,seconds-TIMED_CATALOG_RESERVE_SECONDS)
        clock = getattr(self.hyphy_curator,'clock',monotonic)
        now = clock()
        window = self.ordinary_peer_window
        if window and window[0]==attempt:
            _, expected, expected_roles, deadline = window
            if authority!=expected or roles!=expected_roles or not finite(now) or now>=deadline:
                return False
            budget = min(budget,deadline-now)
        if reserved_until is not None:
            if not finite(now) or now>=reserved_until:
                return False
            budget = min(budget,reserved_until-now)
        for lead in leads:
            names = credit(lead['artist'])
            term = f"{lead['artist']} {lead['title']}"
            key = normalized(term)
            if (names and names.isdisjoint(previous) and key and key not in self.searched
                    and len(term)<=95 and ';' not in term and not self.repeats_manual_program(lead)):
                break
        else:
            pending = getattr(self.hyphy_curator,'pending_hints',None)
            if (reserved_until is not None or not finite(now) or not callable(pending)
                    or pending(state,order,style) is not True):
                return False
            if not window or window[0]!=attempt:
                self.ordinary_peer_window = (attempt,authority,roles,now+budget)
            return True
        if displaced:
            displaced.finish('The automatic same-artist lookup yielded to an exact Curator lead.')
        try:
            session.discover_more(term,bpm_min=max(40,tail['bpm']*.90),bpm_max=min(300,tail['bpm']*1.11))
        except (ValueError,BridgeError):
            return False
        job = session.catalog_job
        job.rolling = job.reuse_matches = True
        job.ordinary_curator_peer = True
        job.target = job.quota = 1
        job.max_rows = ORDINARY_RELATED_MAX_ROWS
        job.seconds = budget
        linked = session.catalog.linked_reference(lead)
        job.feedback_scope = playback_feedback_scope(state)
        job.set_rolling_seed(lead['artist'],lead['title'],version=lead.get('version'),
                             exact_credits=True,linked_provider_reference=linked,
                             public_reference=lead.get('public_reference'))
        fresh = self.ordinary_peer_supply(order,style,authority['folderId'],session.loader.namespace)
        job.rolling_accepts = lambda row: bool(credit(row.get('artist')) and previous.isdisjoint(credit(row.get('artist')))
                                              and fresh(row))
        self.authorize_reserved_catalog(session,job,state,order,style)
        reserved = job.authorize
        lease_end = now+budget if finite(now) else None
        if lease_end is not None:
            job.deadline = min(job.deadline,job.clock()+max(0,lease_end-clock()))

        def authorize():
            with session.lock:
                reserved()
                current = session.state
                if (genre_redirect.context(current,folder=session.folder)!=authority or current.get('queuedUpdate')
                        or self.ordinary_peer_roles(current)!=roles or (lease_end is not None and clock()>=lease_end)):
                    raise RollingCatalogRevoked()

        job.authorize = authorize
        self.searched.add(key)
        self.ordinary_peer_attempt = attempt
        if reserved_until is not None:
            session.update(rollingQueue={'status':'searching','term':term})
        session.event('Checking an exact recording by a different artist before the next handoff.',
                      'hyphy-curator-discovery',stage='ordinary-curator-peer')
        return True

    @staticmethod
    def displaceable_artist_search(job, state, tail):
        return (job.rolling and not (job.related_prefetch or job.timed_scope or job.rolling_identity
                or job.provisional_opening or job.recheck_missing) and job.external_request_id is None
                and len(job.terms)==1 and job.rolling_owner==(state['id'],state['startedAt'])
                and artist_matches(tail,job.terms[0]))

    def prefetch_distinct(self, session, state, order, style, relations, seconds):
        """Give one exact peer a chance before using the same-credit fallback."""
        job = session.catalog_job
        if job and not job.done and getattr(job, 'ordinary_related', False):
            try:
                job.authorize()
                if seconds > RELATED_PREFETCH_YIELD_SECONDS and job.clock() < job.deadline:
                    return True
                job.finish('Related-artist search yielded to the next measured handoff.')
            except BridgeError as error:
                job.finish(str(error))
            return False
        control = state['copilot']
        if (not finite(seconds) or seconds <= RELATED_PREFETCH_START_SECONDS or not relations or not timed_genre(style)
                or state.get('startedAt') is None or not (session.folder or {}).get('id')
                or not (state.get('executionPlan') or {}).get('id')
                or (control.get('command') or {}).get('status') == 'pending'
                or EXPLICIT_ROTATION_LIMIT.search(normalized(state.get('agentDirection')))
                or len(order) <= state['index'] + 1):
            return False
        displaced = job if job and not job.done else None
        if displaced and not self.displaceable_artist_search(displaced,state,order[-1]):
            return False
        return self.search_related(session, state, order, style, relations, None, ordinary=True, displaced=displaced)

    def ordinary_peer_supply(self, order, style, folder, namespace):
        genre = timed_genre(style)
        families = ordinary_families(style)
        tail_key = order[-1].get('camelot')
        history = work_history(order)
        used = {row['id'] for row in order} | self.missed | self.measured_fit_misses
        used_titles = {song_identity(row)[0] for row in order} | self.missed_titles

        def fresh(row):
            return (row['id'] not in used and song_identity(row)[0] not in used_titles
                    and not self.repeats_manual_program(row)
                    and timed_catalog_identity(row,folder,namespace)
                    and (timed_genre(row.get('genre'))==genre or bool(families & ordinary_families(row.get('genre'))))
                    and (not self.measured_fit_works or not work_credits(row)[0] & self.measured_fit_works)
                    and camelot_compatible(tail_key,row.get('camelot')) and not repeats_work(row,history))

        return fresh

    def search_related(self, session, state, staged, style, relations, revision, *, ordinary=False, displaced=None):
        scope = timed_catalog_scope(state, session.folder) if ordinary else self.timed_scope
        direction_limit = None if ordinary else self.timed_limit
        attempt = (*scope,state['index'])
        if not style or self.related_attempt==attempt or state.get('resumeBlocked'):
            return False
        previous = credit(staged[-1].get('artist'))
        relation = next((row for row in relations if normalized(row.name) not in self.related_searched
                         and normalized(row.name) not in self.searched
                         and row.artist_id not in self.related_artist_ids
                         and not previous & credit(row.name) and not artist_matches(staged[-1],row.name)),None)
        if relation is None:
            return False
        job_owner = session.background_job
        final_tail = revision is not None and state['index'] == len(state['order'])-1
        expected_order = tuple(row['id'] for row in staged)
        staged_ids = set(expected_order)
        plan_id = (state.get('executionPlan') or {}).get('id')
        handoff = tempo_planner.protected_handoff_tempo(state,staged)
        inferred = self.artist_genres(state) if not direction_limit else ()
        requested_artist = curated_artist_name(state.get('curatorOpeningArtist'))
        provider = named_opener_provider(state,staged[-1],scope[2],session.loader.namespace) if not ordinary else None

        def authorize():
            current = session.state
            pending = current.get('queuedUpdate') or {}
            if ordinary:
                control = current['copilot']
                plan = current.get('executionPlan') or {}
                allowed = (session.catalog_job is job and current.get('rollingQueue') and current['active']
                           and not current.get('entryCadence')
                           and current.get('mixStyle') == 'phrase' and plan_id and plan.get('id') == plan_id
                           and plan.get('applied') and len(current['order']) > current['index'] + 1
                           and dj_settings.lead(current) == 'all' and current['setlist']['allowReorder']
                           and not control.get('held') and (control.get('command') or {}).get('status') != 'pending')
            else:
                allowed = timed_refill_allowed(current)
            if (not allowed or current['phase']!='playing' or current.get('resumeBlocked')
                    or curated_artist_name(current.get('curatorOpeningArtist')) != requested_artist
                    or (*timed_catalog_scope(current,session.folder),current['index']) != attempt
                    or (revision is not None and (pending.get('id')!=revision or pending.get('status')!='analyzing'))
                    or (final_tail and (not timed_tail_relation_allowed(current,pending,scope)
                                        or tuple(row['id'] for row in pending['tracks'])!=expected_order))
                    or (revision is None and (pending or tuple(row['id'] for row in current['order'])!=expected_order))
                    or (handoff is not None and handoff != tempo_planner.protected_handoff_tempo(current,staged))
                    or (not direction_limit and inferred != self.artist_genres({**current,'catalogFolder':session.folder}))
                    or session.background_job is not job_owner):
                raise BridgeError('The related-artist search lost its current playback window.')

        low, high = discovery_tempo_window(state,staged,handoff)
        replace = {'_replace_catalog':(displaced,'The automatic same-artist lookup yielded to a related artist.')} if displaced else {}
        try:
            session.discover_more(relation.name,bpm_min=low,bpm_max=high,authorize=authorize,**replace)
        except (ValueError,BridgeError):
            return False
        job = session.catalog_job
        job.rolling = job.reuse_matches = True
        job.timed_scope = None if ordinary else scope
        job.direction_limit = direction_limit
        job.related_prefetch = relation
        job.ordinary_related = ordinary
        job.target = job.quota = 1 if ordinary else 2
        job.max_rows = ORDINARY_RELATED_MAX_ROWS if ordinary else 8
        job.deadline = job.clock() + (ORDINARY_RELATED_SEARCH_SECONDS if ordinary else 12)
        fresh = self.fresh_native_supply(state,staged,style,scope[2],session.loader.namespace) if final_tail else None
        if ordinary:
            fresh = self.ordinary_peer_supply(staged,style,scope[2],session.loader.namespace)

        job.rolling_accepts = lambda row: (row['id'] not in staged_ids and artist_matches(row,relation.name)
                and (not provider or exact_catalog_provider(row)==provider)
                and not previous & credit(row.get('artist'))
                and not self.repeats_manual_program(row)
                and (fresh(row) if fresh else timed_catalog_recording(row,scope[2],style,session.loader.namespace,
                                                                      requested=inferred))
                and (not inferred or curated_opening.rolling_native_genre_matches(inferred,row))
                and (not direction_limit or direction_limit.matches(row)))
        self.related_attempt = attempt
        self.related_searched.add(normalized(relation.name))
        if relation.public_seed_id():
            self.related_artist_ids.add(relation.artist_id)
        self.searched.add(normalized(relation.name))
        session.event(f'Checking the native catalog for related artist {relation.name}.', 'hyphy-curator-discovery',
                      stage='ordinary-related-prefetch' if ordinary else 'related-artist-prefetch' if revision is not None else 'related-artist-refill',
                      artistId=relation.artist_id, sourceUrl=relation.source_url)
        return True

    def native_fallbacks(self, order, style, scope, namespace, sourced, leads):
        artists = [(row.name,'related-artist') for row in sourced]
        artists.extend((lead['artist'],'lead-artist') for lead in leads if len(credit(lead['artist'])) == 1)
        anchors = [(str(row.get('artist') or '').strip(),'anchor-artist') for row in reversed(order[-3:])
                   if timed_catalog_recording(row,scope[2],style,namespace)]
        genres = [(style,'genre')] if style in NATIVE_FALLBACK_GENRES else []
        # Fresh public performer names must not monopolize fallback attempts.
        return (*genres,*anchors,*artists) if self.native_fallback_round%2 else (*artists,*genres,*anchors)

    @staticmethod
    def native_genre_history(order, folder, provider, genres, namespace):
        """Favor distinct recent credits but retain the original set anchor."""
        if not provider or not order:
            return ()
        verified = {}
        for row in (order[-1], order[0], *reversed(order[-EXPLICIT_GENRE_HISTORY:-1])):
            reference = exact_native_catalog_reference(row['id'], row.get('catalog'))
            names = credit(row.get('artist'))
            if (names and timed_catalog_identity(row,folder,namespace) and reference and reference[0]==provider
                    and curated_opening.rolling_native_genre_matches(genres,row)):
                verified.setdefault(frozenset(names),row)
        return tuple(verified.values())

    @staticmethod
    def native_genre_anchors(history, previous):
        labels = [str(row.get('label') or '').strip() for row in history]
        artists = [name for row in history for name in credited_names(row.get('artist')).values()
                   if previous.isdisjoint(credit(name))]
        return labels + artists

    @staticmethod
    def less_exposed_genre_anchors(history, order, window):
        """Rank measured, tempo-compatible anchors by complete set exposure."""
        exposure = Counter(name for row in order for name in credit(row.get('artist')))
        low, high = window
        return tuple(sorted((row for row in history if row.get('engineChecked') is True
                    and finite(row.get('bpm')) and low <= row['bpm'] <= high),
                    key=lambda row: max(exposure[name] for name in credit(row.get('artist')))))

    def native_genre_peer(self, history, relations, previous, *, order, window):
        """Select a proven search lead without granting its suggested recording authority."""
        if not isinstance(relations,(list,tuple)):
            return None,None
        history_credits = set().union(*(credit(row.get('artist')) for row in history))
        eligible = tuple(edge for edge in relations if isinstance(edge,RelatedArtist) and edge.public_seed_id()
                         and edge.artist_id not in self.related_artist_ids
                         and normalized(edge.name) not in self.related_searched
                         and normalized(edge.name) not in self.searched
                         and credit(edge.name) and not credit(edge.name) & (previous | history_credits))
        played = set().union(*(credit(row.get('artist')) for row in order))
        for anchor in self.less_exposed_genre_anchors(history,order,window):
            if edge := next((edge for edge in eligible if artist_matches(anchor,edge.anchor)
                             and not played & credit(edge.name)),None):
                return edge,anchor
        # Keep the prior cache order if no verified, less-exposed anchor has a new peer.
        for edge in eligible:
            if edge.preferred_only:
                continue
            if anchor := next((row for row in history if artist_matches(row,edge.anchor)),None):
                return edge,anchor
        return None,None

    def update_opening_genre_pages(self, scope, job):
        if scope != self.opening_genre_scope:
            self.opening_genre_scope = scope
            self.opening_genre_pages.clear()
            self.opening_genre_exact_turn = False
        if not (job and job.done and job.genre_page and job.genre_page[:-1] == scope):
            return
        offset = job.genre_page_next
        backoff = None
        if job.genre_page_exhausted:
            offset = None
        elif offset <= job.genre_page_start:
            # Keep no-progress backoff even if an exact lookup replaces this job.
            offset = job.genre_page_start
            backoff = job.genre_page_index, job.deadline + job.seconds, job.clock
        if isinstance(job.genre_page_unavailable,tuple):
            _, observed_at = job.genre_page_unavailable
            self.opening_genre_exact_turn = True
            retry_at = max(observed_at + NATIVE_GENRE_PAGE_COOLDOWN, backoff[1] if backoff else 0)
            backoff = job.genre_page_index, retry_at, job.clock
        self.opening_genre_pages[job.genre_page] = offset, backoff

    def start_timed_reserve_page(self, session, state, order, style, relations=(), *, draft_id=None):
        authority = self.early_native_authority(session, reserve_page=True,draft_id=draft_id)
        return bool(authority and authority[0] != self.early_native_slot
                    and self.search(session,state,order,style,True,early_authority=authority,reserve_supply=True,
                                    relations=relations,draft_reserve_id=draft_id))

    def early_native_authority(self, session, *, single_successor=False, reserve_page=False, draft_id=None):
        """Bind an early catalog step to the fresh native pair and the prepared route."""
        state = session.state
        if (not timed_refill_allowed(state) or state['phase'] != 'playing' or state.get('resumeBlocked')
                or not session.native_analysis or getattr(session.loader,'supports_scoped_load',False) is not True):
            return None
        index = state['index']
        upcoming = tuple(row['id'] for row in state['order'][index:])
        plan = session.state.get('executionPlan') or {}
        eligible_count = (1,2) if draft_id else range(2,7) if reserve_page else (2,3) if single_successor else (3,)
        if len(upcoming) not in eligible_count or not plan.get('applied') or tuple(plan.get('orderIds', ())[index:]) != upcoming:
            return None
        try:
            current, cued = copilot_commands.playing_pair(state)
        except ValueError:
            return None
        if reserve_page and requested_opening_genres(state) and (
                current.get('loaded') is not True or cued.get('loaded') is not True):
            return None
        draft_scope = ()
        if draft_id:
            draft = state.get('queuedUpdate') or {}
            pool = session.background_job
            tracks = draft.get('tracks') or ()
            committed = tuple(row['id'] for row in state['order'])
            staged = tuple(row['id'] for row in tracks)
            genres = requested_opening_genres(state)
            if (not reserve_page or session.decks!=deck_rotation.TWO or index<1 or len(genres)!=1
                    or max(state['entryCadence'])>60 or draft.get('id')!=draft_id or draft.get('status')!='analyzing'
                    or not draft.get('timedScope') or not session.queue_revision_authorized(draft)
                    or not pool or pool.revision!=draft_id or not pool.navigation_idle()
                    or len(staged)!=len(committed)+1 or staged[:-1]!=committed
                    or not unprotected_automatic_choice(state,draft,staged[-1],keep_siblings=True)
                    or (len(upcoming)==1 and cued.get('id')!=committed[index-1])):
                return None
            folder = (session.folder or {}).get('id')
            provider = timed_reserve_provider(state['order'],folder)
            track = tracks[-1]
            reference = exact_native_catalog_reference(track['id'],track.get('catalog'))
            if (not reference or reference[0]!=provider or not timed_catalog_identity(track,folder,session.loader.namespace)
                    or not curated_opening.rolling_native_genre_matches(genres,track)):
                return None
            draft_scope = (draft_id,staged[-1],ordinary_tail_catalog_witness(track),cued.get('id'),id(pool))
        slot = timed_catalog_scope(state,session.folder),index,upcoming
        command = state['copilot'].get('command') or {}
        return (slot,plan.get('id'),current['deck'],cued['deck'],command.get('id'),command.get('status'),
                tuple(state['entryCadence']),state.get('entryCadenceAnchor'),state.get('entryCadenceRevision'),*draft_scope)

    def pending_curator(self, state, order, style, timed_set, low_reserve):
        if not timed_set and (not low_reserve or state['mixStyle']!='phrase'
                or state.get('startedAt') is None or not (state.get('catalogFolder') or {}).get('id')
                or not ordinary_curator_allowed(state)
                or not callable(getattr(self.hyphy_curator,'retire_pending_hints',None))):
            return False
        pending = getattr(self.hyphy_curator, 'pending_hints', None)
        return callable(pending) and pending(state,order,style) is True

    def release_curator_reservation(self, session):
        retire = getattr(self.hyphy_curator,'retire_pending_hints',None)
        if callable(retire):
            retire()
        session.update(rollingQueue={'status':'held'})

    def search(self, session, state, order, style, timed_set, *, lookahead=False, relations=(), direct_neighbor=False,
               low_reserve=False, direction_limit=None, ordinary_reservation=False,
               genre_request=None, genre_window=None, early_authority=None, trajectory_only=False, only_leads=None,
               trajectory_member=None, reserve_supply=False, inferred_genre_page=False, tail_retry=None,
               resumed_attempt=None, displaced=None, draft_reserve_id=None):
        tail = order[-1]
        tempo_scope = discovery_genre_tempo(state,order)
        handoff,(low,high) = tempo_scope
        tail_retry_scope = tail_retry.scope if tail_retry else None
        scope = timed_catalog_scope(state,session.folder) if timed_set else None
        exact_subject = direction_limit and direction_limit.kind != 'genre'
        artist_scope = unqualified_artist(state)
        inferred = self.artist_genres(state) if not direction_limit else ()
        named_provider = named_opener_provider(state,tail,scope[2],session.loader.namespace) if timed_set else None
        trajectory = state.get('curatorGenrePhase')
        era = state.get('rollingEra') if not (trajectory or genre_request or exact_subject) else None
        dated_curator = era and self.hyphy_curator.enabled
        genres = ()
        if self.hyphy_curator.enabled and not (era or genre_request or exact_subject):
            genres = requested_opening_genres(state)
        opening_genres = genres
        strict_reserve = reserve_supply and bool(opening_genres)
        if reserve_supply:
            if (not timed_set or not early_authority or era or trajectory or genre_request or direction_limit
                    or (not strict_reserve and style not in NATIVE_FALLBACK_GENRES)):
                return False
            if strict_reserve:
                if (len(opening_genres)!=1 or max(state['entryCadence']) > 60
                        or (len(order)-state['index']-1 < 1 and not draft_reserve_id) or requested_era(state)):
                    return False
            else:
                genres = (style,)
        if inferred_genre_page:
            genres = (style,)
        if genres and not (state.get('catalogFolder') or {}).get('id'):
            return False
        genre_source = None
        recover_genre = bool(timed_set and opening_genres and low_reserve and not exact_subject
                             and (tail_retry_scope or self.exact_native_misses >= NATIVE_MISSES_BEFORE_FALLBACK))
        if genres:
            if recover_genre or strict_reserve:
                folder = state['catalogFolder']['id']
                genre_source = timed_reserve_provider(order,folder)
                if strict_reserve and not genre_source:
                    return False
            if not (reserve_supply or inferred_genre_page):
                from hyphy_curator.opening import opening_genre_matches
            if timed_set and not direction_limit:
                style = genres[0]
            genre_page_scope = (*playback_feedback_scope(state), dj_settings.selection_epoch(state), genres)
            if reserve_supply or (timed_set and len(opening_genres)==1):
                genre_page_scope = (*genre_page_scope, timed_reserve_scope(session.state,session.folder),tempo_scope)
            self.update_opening_genre_pages(genre_page_scope, session.catalog_job)
        if trajectory and (not trajectory['canDiscover'] or not (state.get('catalogFolder') or {}).get('id')
                           or not ordinary_curator_allowed(state)):
            return False
        trajectory_roles = None
        if trajectory_member is not None:
            if not trajectory or trajectory_member not in trajectory['genres']:
                return False
            trajectory_roles = self.ordinary_peer_roles(session.state)
            if trajectory_roles is None:
                return False
        if timed_set and (not (style or exact_subject or artist_scope) or not scope[1] or not scope[2]):
            return False
        if exact_subject:
            subject = direction_limit.subject
            term = next((row['artist'] for row in (*order,*state['candidates'])
                         if normalized(row.get('artist')) == subject), subject)
            terms = [term]
            if direction_limit.kind == 'unresolved' and subject.endswith(' music'):
                terms.append(subject.removesuffix(' music'))
        else:
            terms = [str(track.get('artist') or '').strip() for track in reversed(order[-3:])]
        anchors = relation_anchors(state,(order[0],order[-1]))
        sourced = () if exact_subject or dated_curator or genres else tuple(
                        row for row in relations if isinstance(row, RelatedArtist) and row.public_seed_id()
                        and any(artist_matches(anchor,row.anchor) for anchor in anchors))
        excluded = self.searched | genre_window['searched'] if genre_request else self.searched
        leads = () if trajectory_member is not None or reserve_supply or inferred_genre_page or tail_retry_scope else only_leads
        if leads is None:
            discovery_options = {'crate':session.crate} if dated_curator or genres else {}
            leads = () if exact_subject or (not timed_set and not ordinary_curator_allowed(state)) else self.hyphy_curator.hints(
                state, order, style, sourced, activity=session.event, searched=excluded,**discovery_options)
        if artist_scope and timed_set and not (inferred or direction_limit or reserve_supply or inferred_genre_page):
            pending = self.pending_curator(state,order,style,timed_set,low_reserve)
            if pending and not leads:
                session.update(rollingQueue={'status':'searching','reason':'curator-pending'})
                return True
            if not style:
                return False
        reserve_draft = (session.state['queuedUpdate']['tracks'][-1],) if draft_reserve_id else ()
        previous = credit((reserve_draft[0] if reserve_draft else tail).get('artist'))
        if trajectory or dated_curator or genres:
            leads = tuple(lead for lead in leads if not previous & credit(lead['artist']))
        if genres and not reserve_supply:
            leads = tuple(lead for lead in leads if opening_genre_matches(genres, lead.get('genres') or ()))
        if self.measured_fit_works:
            leads = tuple(lead for lead in leads if not work_credits(lead)[0] & self.measured_fit_works)
        if self.manual_program_id is not None:
            leads = tuple(lead for lead in leads if not self.repeats_manual_program(lead))
        if style_hints := self.style_hints(state):
            leads = tuple(sorted(leads,key=lambda lead: style_hints.isdisjoint(
                normalized(tag.replace('&',' and ')) for tag in (lead.get('genres') or ()) if isinstance(tag,str))))
        if direct_neighbor and sourced and (not inferred or not leads) and self.search_related(
                session,state,order,style,sourced,None):
            return True
        identified = {f"{lead['artist']} {lead['title']}": lead for lead in leads}
        peer = None
        peer_attempt = (*scope,state['index']) if strict_reserve or tail_retry_scope else None
        peer_scope = None
        peer_anchor = None
        if dated_curator or genres:
            terms = []
            if (genres and not ordinary_reservation and only_leads is None
                    and (timed_set or (not lookahead and not self.pending_curator(
                        state,order,style,timed_set,low_reserve)))):
                terms = ([] if tail_retry_scope and not tail_retry.resume_page
                         else list(genres if recover_genre else genres[:1]))
                if genre_source:
                    history = self.native_genre_history(order,state['catalogFolder']['id'],genre_source,
                                                       genres,session.loader.namespace)
                    terms.extend(self.native_genre_anchors(history,previous))
                    if (peer_attempt is not None and self.related_attempt!=peer_attempt and len(opening_genres)==1
                            and not (resumed_attempt or direction_limit or requested_era(state)
                                     or trajectory or genre_redirect.active(state))):
                        peer,anchor = self.native_genre_peer(history,relations,previous,order=order,window=(low,high))
                        if peer:
                            peer_scope = timed_reserve_scope(session.state,session.folder)
                            peer_anchor = anchor['id'], timed_reserve_catalog_witness(anchor), anchor.get('engineChecked')
                            terms.insert(0,peer.name)
        elif timed_set and not exact_subject:
            suggestions = DISCOVERY.hints(style, order, searched=self.searched) if style in HOUSE_STYLES else []
            terms = [f"{row['artist']} {row['title']}" for row in suggestions] + terms
            terms += [str(track.get('label') or '').strip() for track in reversed(order[-5:])]
            if style == 'house' and not style_for(state.get('agentDirection')):
                for related in ('deep house', 'tech house'):
                    terms += [f"{row['artist']} {row['title']}"
                              for row in DISCOVERY.hints(related, order, searched=self.searched)]
            if style != timed_genre(tail.get('genre')) and not inferred:
                terms = [style]
            else:
                terms += [style] if inferred else [str(tail.get('genre') or style).strip(), style]
        elif trajectory_member is not None:
            terms = [trajectory_member]
        elif trajectory:
            terms = (list(trajectory['genres']) if trajectory_only else [
                *trajectory['genres'],*trajectory['fallbackGenres'],*(row.name for row in sourced),*terms])
        else:
            terms = [row.name for row in sourced] + terms
        fallback = ()
        if timed_set and not (exact_subject or dated_curator or genres) and (low_reserve or early_authority) and self.exact_native_misses>=NATIVE_MISSES_BEFORE_FALLBACK:
            fallback = self.native_fallbacks(order,style,scope,session.loader.namespace,sourced,leads)
        # Use the same native search owner for exact Curator leads and the
        # bounded explicit genre fallback.
        if genre_request:
            terms = [style]
        native_terms = terms if only_leads is None else ()
        # Exact suggestions can keep refreshing faster than the native queue
        # can verify them. Give a bounded same-style page the next tail window.
        native_first = (reserve_supply or recover_genre) and not self.opening_genre_exact_turn
        probes = (*native_terms, *identified) if native_first else (*identified, *native_terms)
        standard = [(term, None) for term in probes]
        searched = genre_window['searched'] if genre_request else self.searched
        for term, kind in (*fallback,*standard):
            key = normalized(term)
            genre_page = bool(genres and term not in identified)
            genre_peer = peer if genre_page and peer and term == peer.name else None
            if genre_page:
                page = (*genre_page_scope, key)
                offset, backoff = self.opening_genre_pages.get(page, (0, None))
                if backoff:
                    retry_index, retry_at, clock = backoff
                    if state['index'] == retry_index and clock() < retry_at:
                        continue
            else:
                page = ((state['catalogFolder']['id'],key) if trajectory and key in trajectory['genres']
                        and term not in identified else None)
                offset = self.trajectory_pages.get(page,0) if page else 0
            if (not key or (key in searched and not page) or len(term)>95 or ';' in term
                    or (tail_retry and (key,offset) != resumed_attempt
                        and any(term==key for term,_ in tail_retry.attempts))
                    or offset is None or offset>=TRAJECTORY_CATALOG_MAX_OFFSET):
                continue
            if not genre_page:
                searched.add(key)
            if (dated_curator or genres) and term in identified:
                lead = identified[term]
                # A generic title can occupy an entire provider result window
                # without the proposed recording. A known native id still uses
                # the short title lookup, with exact identity checked below.
                precise = timed_set and opening_genres and not lead.get('native_reference')
                query = session.catalog.keywords(term, lead['title']) if precise else session.catalog.keywords(lead['title'])
            else:
                query = term
            if not query:
                continue
            replace = {'_replace_catalog':(displaced,'The automatic recent-artist lookup yielded to an exact Curator lead.')} if displaced else {}
            try:
                session.discover_more(query,bpm_min=low,bpm_max=high,**replace)
            except (ValueError, BridgeError):
                continue
            job = session.catalog_job
            job.rolling = True
            if tail_retry:
                job.timed_tail_retry_scope = tail_retry_scope
                previous_page = tail_retry.job
                if ((key,offset) == resumed_attempt and previous_page.genre_page_unavailable is None
                        and previous_page.genre_page_limit_cursor == offset):
                    tail_retry.completed_page_resumed = True
                tail_retry.job = job
                tail_retry.attempts.add((key,offset))
            if genres and timed_set:
                self.opening_genre_exact_turn = False
            artist_native_provider = named_provider
            if not kind and (lead := identified.get(term)):
                if dated_curator:
                    job.era_scope = (state['id'], state.get('startedAt'), requested_era(state))
                    job.era_recording = lead.get('recording_lead')
                else:
                    linked = lead.get('native_reference') or session.catalog.linked_reference(lead)
                    if linked and timed_set and (opening_genres or inferred or named_provider) and not lead.get('native_reference'):
                        anchor = exact_native_catalog_reference(tail['id'], tail.get('catalog'))
                        if anchor and anchor[0] != linked[0]:
                            if inferred:
                                artist_native_provider = anchor[0]
                            linked = None
                    job.feedback_scope = playback_feedback_scope(state)
                    job.set_rolling_seed(lead['artist'], lead['title'], version=lead.get('version'),
                                         exact_credits=True, linked_provider_reference=linked,
                                         public_reference=lead.get('public_reference'),
                                         strict_edition=bool((inferred or named_provider) and not linked))
            if genres:
                native_reference = identified.get(term, {}).get('native_reference')
                folder = (state.get('catalogFolder') or {}).get('id')
                used = {row['id'] for row in (*order,*reserve_draft)}
                used_works = work_history((*order,*reserve_draft))
                job.target = job.quota = 1
                job.reuse_matches = True
                job.max_rows = 8
                job.seconds = ORDINARY_TAIL_CATALOG_SECONDS
                job.deadline = job.clock() + job.seconds
                job.opening_genre_catalog = True
                job.explicit_timed_genre_diagnostics = bool(timed_set and opening_genres and not inferred_genre_page)
                if genre_page:
                    job.genre_page = page
                    job.genre_page_index = state['index']
                    job.genre_page_start = job.genre_page_next = job.position = offset
                if reserve_supply:
                    job.timed_reserve_scope = timed_reserve_scope(session.state,session.folder)
                    job.target = job.quota = 2
                    if strict_reserve:
                        job.timed_reserve_expires = job.clock() + EXPLICIT_RESERVE_WITNESS_SECONDS
                def native_genre_rejection(row):
                    if row['id'] in used:
                        return 'duplicateRecording'
                    if previous & credit(row.get('artist')):
                        return 'adjacentArtist'
                    if genre_peer and not artist_matches(row,genre_peer.name):
                        return 'relatedArtistMismatch'
                    if repeats_work(row,used_works):
                        return 'duplicateWork'
                    if tail_retry and self.archive_preflight_misses.get(row['id'])==timed_reserve_catalog_witness(row):
                        return 'protectedTempoRoute'
                    if not timed_catalog_identity(row,folder,session.loader.namespace):
                        return 'recordingIdentity'
                    if (strict_reserve or recover_genre) and genre_page and genre_source:
                        witness = exact_native_catalog_reference(row['id'],row.get('catalog'))
                        if not witness:
                            return 'recordingIdentity'
                        if witness[0] != genre_source:
                            return 'provider'
                    if curated_opening.short_or_overlong(row):
                        return 'duration'
                    genre_ok = (timed_catalog_recording(row,folder,style,session.loader.namespace,requested=inferred)
                                if (reserve_supply and not strict_reserve) or inferred_genre_page
                                else curated_opening.rolling_native_genre_matches(genres,row))
                    if not genre_ok:
                        return 'genreMismatch' if row.get('genre') else 'genreMissing'
                    if (native_reference and
                            exact_native_catalog_reference(row['id'],row.get('catalog')) != native_reference):
                        return 'recordingIdentity'
                    return None

                def accepts_native_genre(row):
                    rejection = native_genre_rejection(row)
                    if job.explicit_timed_genre_diagnostics:
                        job.last_rolling_rejection = rejection
                    return rejection is None

                job.rolling_accepts = accepts_native_genre
            if genre_request:
                genre_window['attempts'] += 1
                self.authorize_genre_catalog(session,job,genre_request,state,genre_window)
            elif trajectory:
                target_only = trajectory_only or term in identified or normalized(term) in trajectory['genres']
                allowed = trajectory['genres'] if target_only else (*trajectory['genres'],*trajectory['fallbackGenres'])
                if trajectory_member is not None:
                    allowed = (trajectory_member,)
                    job.trajectory_member = trajectory_member
                folder = state['catalogFolder']['id']
                used = {track['id'] for track in order}
                job.trajectory_scope = genre_trajectory.refill_scope(trajectory)
                job.trajectory_target_only = target_only
                if term in identified:
                    job.target = job.quota = 1
                    job.reuse_matches = True
                elif page:
                    job.genre_page = page
                    job.genre_page_next = job.position = offset
                    job.target = job.quota = 3
                    job.max_rows = 30
                    job.reuse_matches = True
                job.rolling_accepts = lambda row: (row['id'] not in used and not previous & credit(row.get('artist'))
                    and timed_catalog_identity(row,folder,session.loader.namespace)
                    and genre_trajectory.genre_label(row.get('genre')) in allowed)
                self.authorize_reserved_catalog(session,job,state,order,style,trajectory_roles=trajectory_roles)
            elif not timed_set and (ordinary_reservation or only_leads is not None) and term in identified:
                self.authorize_reserved_catalog(session,job,state,order,style)
            if genres:
                job.required_folder = folder
                prior_authorization = job.authorize
                selection_epoch = dj_settings.selection_epoch(state)
                command_id = (state['copilot'].get('command') or {}).get('id')

                def authorize_genre_search():
                    if prior_authorization:
                        prior_authorization()
                    current = session.state
                    if (session.catalog_job is not job or session.cancel.is_set()
                            or dj_settings.lead(current) != 'all' or not current['setlist']['allowReorder']
                            or not ordinary_curator_allowed(current) or genre_trajectory.refill_target(current)
                            or requested_opening_genres(current) != opening_genres
                            or (inferred_genre_page and (not current['order'] or requested_era(current)
                                or genre_redirect.active(current)
                                or self.inferred_timed_style({**current,'catalogFolder':session.folder},current['order'][-1]) != style))
                            or (reserve_supply and (not current['order'] or requested_era(current)
                                or genre_redirect.active(current)
                                or timed_reserve_scope(current,session.folder) != job.timed_reserve_scope
                                or (not strict_reserve and self.inferred_timed_style(
                                    {**current,'catalogFolder':session.folder},current['order'][-1]) != style)))
                            or dj_settings.selection_epoch(current) != selection_epoch
                            or (current['copilot'].get('command') or {}).get('id') != command_id
                            or (session.folder or {}).get('id') != folder):
                        raise RollingCatalogRevoked()

                job.authorize = authorize_genre_search
            if timed_set:
                expected_order = tuple(row['id'] for row in order) if kind or genre_peer else ()
                authorize_genre = job.authorize if genres else None

                def authorize():
                    with session.lock:
                        current = session.state
                        if (timed_catalog_scope(current,session.folder) != scope or not timed_refill_allowed(current)
                                or (handoff is not None and handoff != tempo_planner.protected_handoff_tempo(current,order))):
                            raise BridgeError('The timed catalog request changed. The playing queue was kept.')
                        if artist_scope and not direction_limit and inferred != self.artist_genres(
                                {**current,'catalogFolder':session.folder}):
                            raise RollingCatalogRevoked()
                        if authorize_genre:
                            authorize_genre()
                        if tail_retry_scope and self.explicit_genre_tail_scope(session) != tail_retry_scope:
                            raise RollingCatalogRevoked()
                        if genre_peer and (timed_reserve_scope(current,session.folder)!=peer_scope
                                           or not genre_peer.public_seed_id()
                                           or not any(row['id']==peer_anchor[0]
                                                      and timed_reserve_catalog_witness(row)==peer_anchor[1]
                                                      and row.get('engineChecked')==peer_anchor[2]
                                                      for row in current['order'])):
                            raise RollingCatalogRevoked()
                        if (genre_page and len(opening_genres)==1 and tuple(row['id'] for row in order)==tuple(
                                row['id'] for row in current['order'])
                                and discovery_genre_tempo(current,current['order']) != tempo_scope):
                            raise RollingCatalogRevoked()
                        if expected_order and (current['phase']!='playing' or current.get('resumeBlocked')
                                               or current['index']!=state['index']
                                               or tuple(row['id'] for row in current['order'])!=expected_order):
                            raise BridgeError('The native fallback lost its playback window. The playing queue was kept.')
                        if ((kind or genres) and early_authority
                                and self.early_native_authority(session, single_successor=bool(genres),
                                                               reserve_page=reserve_supply,
                                                               draft_id=draft_reserve_id) != early_authority):
                            raise RollingCatalogRevoked()

                job.authorize = authorize
                job.timed_scope = scope
                job.direction_limit = direction_limit

                accepts_genre = job.rolling_accepts if genres else None

                def matches_scope(row):
                    if exact_subject:
                        return (timed_catalog_identity(row,scope[2],session.loader.namespace)
                                and direction_limit.matches(row,discovery=True))
                    within_genre = (accepts_genre(row) if accepts_genre and not direction_limit
                                    else timed_catalog_recording(row,scope[2],style,session.loader.namespace,requested=inferred)
                                         and (not accepts_genre or accepts_genre(row)))
                    if artist_native_provider:
                        native = exact_native_catalog_reference(row['id'], row.get('catalog'))
                        if not native or native[0] != artist_native_provider:
                            return False
                    return within_genre and (not direction_limit or direction_limit.matches(row))

                job.rolling_accepts = matches_scope
                if kind:
                    accepts_native = self.fresh_native_supply(state,order,style,scope[2],session.loader.namespace)
                    job.rolling_accepts = lambda row: (accepts_native(row)
                        and (not named_provider or exact_catalog_provider(row)==named_provider)
                        and (not direction_limit or direction_limit.matches(row))
                        and (kind=='genre' or artist_matches(row,term)))
                if genres and early_authority:
                    self.early_native_slot = early_authority[0]
                    job.early_native_authority = early_authority
                if not genres:
                    job.reuse_matches = True
                    job.target = job.quota = 4
                    job.max_rows = 12
                    job.seconds = 18
            reason = {'reason':'native-reserve'} if reserve_supply else {}
            if genre_peer:
                self.related_attempt = peer_attempt
                self.related_artist_ids.add(genre_peer.artist_id)
                self.related_searched.add(key)
                reason = {'reason':'native-related-genre-page'}
                session.event('Checking a related artist in this set’s current music catalog.',
                              'hyphy-curator-discovery',stage=reason['reason'],
                              **({'retryPage':len(tail_retry.attempts),'retryPageLimit':EXPLICIT_TAIL_RETRY_PAGES}
                                 if tail_retry else {}))
            elif inferred_genre_page or recover_genre and genre_page:
                reason = {'reason':'native-style-page'}
                session.event(f'Checking the next catalog page for {style} recordings that fit this set.',
                              'hyphy-curator-discovery', stage=reason['reason'],
                              **({'retryPage':len(tail_retry.attempts),'retryPageLimit':EXPLICIT_TAIL_RETRY_PAGES}
                                 if tail_retry else {}),
                              **({'resumedOffset':offset} if (key,offset)==resumed_attempt else {}))
            if kind:
                self.exact_native_misses = 0
                self.native_fallback_round += 1
                job.target = job.quota = 2
                job.max_rows = 8
                job.seconds = 12
                if early_authority:
                    self.early_native_slot = early_authority[0]
                    job.early_native_authority = early_authority
                    job.deadline = job.clock() + job.seconds
                reason = {'reason':f'native-{kind}-after-exact-misses'}
                session.event(f'Exact leads yielded no ready successor. Searching the native catalog for {term}.',
                              'hyphy-curator-discovery',stage=reason['reason'])
            if era:
                scope_match = job.rolling_accepts
                job.rolling_accepts = lambda row: (
                    (self.matches_era(era, job.era_recording, row)
                     if dated_curator else matches_opening_selector(row,era))
                    and (not dated_curator or not previous & credit(row.get('artist')))
                    and (scope_match is None or scope_match(row)))
            if dated_curator:
                job.reuse_matches = True
                job.target = job.quota = 1
                job.max_rows = 12
            if self.manual_program_id is not None:
                accepts_before_manual_exclusion = job.rolling_accepts

                def accepts_after_manual_program(row):
                    if self.repeats_manual_program(row):
                        if job.explicit_timed_genre_diagnostics:
                            job.last_rolling_rejection = 'duplicateManualProgram'
                        return False
                    return accepts_before_manual_exclusion is None or accepts_before_manual_exclusion(row)

                job.rolling_accepts = accepts_after_manual_program
            if timed_set and not (genres or direction_limit or era or trajectory or early_authority
                                  or reserve_supply or inferred_genre_page or tail_retry_scope or genre_request):
                identity = job.rolling_identity
                anchor = identity[0] if isinstance(identity,tuple) else credit(term) if kind=='anchor-artist' else None
                if anchor:
                    job.artist_rotation_anchor = self.timed_artist_scope(session),anchor
            if not lookahead:
                session.update(rollingQueue={'status': 'searching', 'term': term, **reason})
            return True
        if (only_leads is None and not exact_subject and not lookahead and not genre_request
                and self.pending_curator(state,order,style,timed_set,low_reserve)):
            # The exact current lookup still owns time. Keep the measured
            # tail's preparation runway available while waiting for its leads.
            session.update(rollingQueue={'status': 'searching', 'reason': 'curator-pending'})
            return True
        return False

    def authorize_reserved_catalog(self, session, job, state, order, style, *, trajectory_roles=None):
        phase_scope = genre_trajectory.refill_scope(state.get('curatorGenrePhase'))
        phase_context = (genre_trajectory.draft_context(session.state,session.folder)
                         if trajectory_roles is not None else None)
        expected = hint_key(state,order,style) if phase_scope is None else None
        selection_epoch = dj_settings.selection_epoch(state)
        command_id = (state['copilot'].get('command') or {}).get('id')
        job.required_folder = state['catalogFolder']['id']
        job.deadline = job.clock() + job.seconds

        def authorize():
            with session.lock:
                current = session.state
                if (session.cancel.is_set() or current.get('entryCadence') or current['mixStyle'] != 'phrase'
                        or dj_settings.lead(current) != 'all' or not current['setlist']['allowReorder']
                        or not ordinary_curator_allowed(current) or session.catalog_job is not job
                        or (current['copilot'].get('command') or {}).get('id') != command_id
                        or job.clock() >= job.deadline):
                    raise RollingCatalogRevoked()
                if phase_scope is not None:
                    # A catalog read returns leads only. Revalidate full heard
                    # and protected orders when a resulting recording is staged.
                    phase_target = genre_trajectory.refill_target(current)
                    if (genre_trajectory.refill_scope(phase_target) != phase_scope
                            or dj_settings.selection_epoch(current)!=selection_epoch
                            or (session.folder or {}).get('id')!=job.required_folder):
                        raise RollingCatalogRevoked()
                    if trajectory_roles is not None:
                        if (phase_context is None or not phase_target['canDiscover'] or current['phase']!='playing'
                                or current.get('queuedUpdate')
                                or genre_trajectory.draft_context(current,session.folder)!=phase_context
                                or self.ordinary_peer_roles(current)!=trajectory_roles):
                            raise RollingCatalogRevoked()
                    return
                view = {**current, 'catalogFolder':session.folder,
                        'curatorRecordingLinks':tuple(self.verified_references.items()),
                        'recordingAvailability':session.availability.snapshot()}
                current_order = current['order']
                strict_genres = requested_opening_genres(current)
                requested_style = strict_genres[0] if strict_genres else ordinary_requested_style(current)
                if (not current_order or hint_key(view,current_order,
                    ordinary_style(current,current_order,requested_style)) != expected):
                    raise RollingCatalogRevoked()

        job.authorize = authorize
