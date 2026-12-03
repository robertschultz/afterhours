"""Cooperative metadata-only crate discovery. Never loads, seeks or plays audio."""
from collections import Counter
import copy
from contextlib import nullcontext
import re
from sqlite3 import Error as CrateError
import time
from hyphy_engine import dj_settings
from hyphy_engine.audio_analysis import exceeds_scan_duration
from hyphy_engine.catalog import CatalogSelectionNotObserved, CatalogTemporarilyUnavailable, recording_digest
from hyphy_engine.curated_opening import RankedOpeningMatch
from hyphy_engine.dj_bridge import BridgeDeadlineReached, BridgeError
from hyphy_engine.dj_discovery import credit, normalized
from hyphy_engine.native_sources import SOURCES, exact_native_catalog_reference
from hyphy_engine.opening_artist import CORRECTED_SEARCH_SECONDS
from hyphy_engine.playback import PlaybackReadTimeout
from hyphy_engine.playback_requests import named_recording
from hyphy_engine.track_metadata import portable_recording_edition, work_credits


TIMED_CATALOG_RESERVE_SECONDS = 18
RELATED_PREFETCH_START_SECONDS = 24
RELATED_PREFETCH_YIELD_SECONDS = 20
CATALOG_RETRY_DELAYS = (1, 2, 4)
SERVICE_ROOT_NAVIGATION_SECONDS = .8
OPENING_GENRE_RECOVERY_ROWS = 8
OPENING_GENRE_RESERVE_SECONDS = 12
LOCAL_GENRE_OPENING_SECONDS = 4.5
OPENING_ALTERNATE_ROOT_MIN_SECONDS = 5
MAX_OPENING_ATTEMPTS = 11  # Three ranks, two cache probes, an early page and up to two genre roots.
OPENING_DIAGNOSTIC_PROVIDERS = frozenset(source.id for source in SOURCES.values())
CACHED_OPENING_SECONDS = 5
CACHED_OPENING_FIRST_SECONDS = CACHED_OPENING_SECONDS / 2
GENRE_PAGE_EMPTY_RECHECK_SECONDS = .2


class RollingCatalogRevoked(BridgeError):
    """The running set stopped authorizing automatic catalog work."""

    def __init__(self):
        super().__init__('Automatic catalog search ended. The playing queue was kept.')


class _CachedOpeningExpired(BridgeDeadlineReached):
    """An exact cache proof lost its admission window before publication."""


def timed_catalog_scope(state, folder):
    return (state['id'], state.get('startedAt'), (folder or {}).get('id'),
            state.get('agentDirection'), dj_settings.selection_epoch(state))


def timed_reserve_provider(order, folder):
    """Use the current catalog's last corroborated native provider."""
    if not folder:
        return None
    return next((reference[0] for row in reversed(order)
                 if (row.get('engine') or {}).get('folder_id')==folder
                 and (reference := exact_native_catalog_reference(row['id'],row.get('catalog')))), None)


def timed_reserve_scope(state, folder):
    """Metadata from an authorized reserve page belongs to this running set."""
    command = state['copilot'].get('command') or {}
    genres = state.get('curatorOpeningGenres') or ()
    genres = (tuple(genre for genre in genres if isinstance(genre,str) and genre.strip())
              if isinstance(genres,(tuple,list)) else ())
    provider = timed_reserve_provider(state.get('order') or (), (folder or {}).get('id')) if genres else None
    return (timed_catalog_scope(state, folder), tuple(state.get('entryCadence') or ()),
            state.get('entryCadenceAnchor'), state.get('entryCadenceRevision'),
            command.get('id'), command.get('status'), genres, provider)



def timed_scope_matches(stamp, state, folder):
    return stamp is None or tuple(stamp) == timed_catalog_scope(state, folder)


def timed_refill_allowed(state):
    control = state['copilot']
    return (state.get('rollingQueue') and state.get('entryCadence')
            and state['active'] and state['phase'] in ('playing', 'mixing')
            and dj_settings.lead(state) == 'all' and not control.get('held')
            and (control.get('command') or {}).get('status') != 'pending'
            and state['setlist']['allowReorder'])


def timed_catalog_identity(track, folder, namespace):
    identity = track.get('engine') or {}
    digest = recording_digest(track['id'], namespace=namespace)
    return bool(folder and digest and identity.get('selection_id') == digest and identity.get('folder_id') == folder)


def related_catalog_witness(track):
    engine = track.get('engine') or {}
    return (engine.get('selection_id'),engine.get('folder_id'),
            *(normalized(track.get(field)) for field in ('artist','genre','title','remix')))


def ordinary_tail_catalog_witness(track):
    reference = track.get('catalog') or {}
    return (*related_catalog_witness(track), reference.get('provider'), reference.get('track_id'))


def timed_reserve_catalog_witness(track):
    """Metadata used to rank and prepare a native timed reserve candidate."""
    return (*ordinary_tail_catalog_witness(track), track.get('bpm'), track.get('duration'),
            track.get('camelot'), track.get('key'), track.get('year'))


class CatalogSearch:
    def __init__(self, session, terms, artist, genre, bpm_min, bpm_max, clock=time.monotonic, recheck_missing=False,
                 external_request_id=None,authorize=None,finish=None,opening_nonce=None,required_folder=None,
                 opening_ready=None, search_services=False, opening_match=False, opening_pick=None,
                 opening_picks=(), opening_recovery=None, opening_exclude_id=None, opening_previous_order=None,
                 exact_native_opening=False):
        self.session=session;self.terms=terms;self.clock=clock;self.folder=None
        self.external_request_id=external_request_id;self.authorize=authorize;self.external_finish=finish
        self.opening_nonce=opening_nonce;self.required_folder=required_folder
        self.provisional_opening=required_folder is not None and authorize is not None
        self.opening_ready=opening_ready if self.provisional_opening else None
        self.recheck_missing=recheck_missing
        self.search_services=search_services
        self.service_roots=None
        self.service_index=0
        self.service_navigation=None
        self.service_origin=None
        self.service_searched=False
        self.first_verified_root=None
        self.opening_match=opening_match
        self.opening_pick=opening_pick
        self.opening_picks=opening_picks
        self.exact_native_opening=exact_native_opening
        self.opening_recovery=opening_recovery
        self.cached_opening_deadline=None
        self.cached_opening_attempt_deadline=None
        self.cached_opening_terms=0
        self.cached_opening_selection_advanced=False
        self.manual_cached_candidate=None
        self.manual_cached_selected=False
        self.opening_exclude_id=opening_exclude_id
        self.opening_previous_order=opening_previous_order
        self.local_genre_deadline=None
        self.local_genre_attempted=False
        self.deferred_cached_opening=None
        self.recovery_rows=None
        self.genre_opening_header_attempts=set()
        self.first_playable=None
        self.opening_attempts = [] if opening_nonce and opening_picks else None
        self.opening_started = None
        self.opening_first_query = None
        self.opening_attempt = None
        self.service_opening_found=False
        title,requested_artist=named_recording(terms[0]) if opening_match else (None,None)
        self.opening_title=normalized(title)
        self.opening_artist=normalized(requested_artist)
        self.opening_literal=normalized(terms[0])
        self.artist=[v.strip().casefold() for v in artist.split(';') if v.strip()]
        self.genre=re.sub(r'[^a-z0-9]','',genre.casefold())
        self.bpm_min=bpm_min;self.bpm_max=bpm_max
        self.filters={'artist':artist,'genre':genre,'bpmMin':bpm_min,'bpmMax':bpm_max}
        self.examined=0
        self.term_index=0;self.position=0;self.added=0;self.per_term=0
        self.matched=0;self.seen=set();self.opening_found=[]
        self.phase='begin';self.ready_at=0;self.deadline=None;self.done=False
        self.last_id=None;self.repeated=0
        self.latest=None
        self.rolling = False
        self.rolling_identity = None
        self.rolling_strict_edition = False
        self.timed_scope = None
        self.rolling_accepts = None
        self.last_rolling_rejection = None
        self.genre_page = None
        self.genre_page_next = 0
        self.genre_page_exhausted = False
        self.genre_page_limit_cursor = None
        self.genre_page_unavailable = None
        self.genre_page_credits = set()
        self.genre_page_visible_rows = None
        self.genre_page_skipped_row = False
        self.exact_empty_results = False
        self.related_prefetch = None
        self.related_prefetch_running = False
        self.related_witnesses = {}
        self.timed_reserve_scope = None
        self.timed_tail_retry_scope = None
        self.timed_tail_retry_revoked = False
        self.explicit_timed_genre_diagnostics = False
        self.native_rejections = Counter()
        self.timed_reserve_witnesses = {}
        self.timed_reserve_expires = None
        self.ordinary_tail_witness = None
        self.public_reference = None
        self.resolved_references = {}
        self.catalog_retries = 0
        self.retry_at = None
        self.retry_owner = None
        self.attempt_owner = None
        # A set opening can reuse its first matching records immediately.
        # An explicit import or expansion must dig beyond known archive rows.
        with session.lock:
            self.rolling_owner = (session.state['id'], session.state.get('startedAt'))
            opening = not session.state.get('order') and not recheck_missing
        self.reuse_matches=opening
        self.target=3 if opening else 6
        self.max_rows=6 if opening_picks else 12 if opening else 30
        self.seconds=CORRECTED_SEARCH_SECONDS if opening_nonce and required_folder else 25 if opening else 45
        self.quota=max(2,self.target//len(terms))

    def set_rolling_seed(self, artist, title, *, version=None, exact_credits=False, linked_provider_reference=None,
                         public_reference=None, strict_edition=False):
        """Require a discovery lead to match the native recording's public metadata."""
        edition = portable_recording_edition(title,version) if strict_edition else (normalized(title),normalized(version))
        title, version = edition or ('','')
        self.rolling_identity = (credit(artist), title, version, exact_credits, linked_provider_reference)
        self.rolling_strict_edition = strict_edition
        self.public_reference = tuple(public_reference) if linked_provider_reference and public_reference else None

    def matches_rolling_seed(self, track):
        if self.rolling_identity is None:
            return True
        artists, title, version, exact_credits, linked = self.rolling_identity
        catalog = track.get('catalog') or {}
        if linked and (catalog.get('provider'),catalog.get('track_id')) != linked:
            if self.explicit_timed_genre_diagnostics:
                self.last_rolling_rejection = 'provider' if catalog.get('provider') != linked[0] else 'recordingIdentity'
            return False
        actual_artists = credit(track.get('artist'))
        artist_matches = actual_artists == artists if exact_credits else bool(actual_artists & artists)
        native_title, native_version = track.get('title'), track.get('remix')
        if self.rolling_strict_edition:
            observed = portable_recording_edition(native_title,native_version)
            edition_matches = bool(title and (observed == (title,version)
                or (version and not normalized(native_version) and observed == (f'{title} {version}',''))))
        else:
            edition_matches = (normalized(native_title) == title
                               and (not version or normalized(native_version) == version))
        matches = artist_matches and edition_matches
        if not matches and self.explicit_timed_genre_diagnostics:
            self.last_rolling_rejection = 'exactLead'
        return matches

    def timed_opening_genre_probe(self):
        return self.timed_scope is not None and getattr(self, 'opening_genre_catalog', False) is True

    def timed_opening_genre_page(self):
        return self.genre_page is not None and self.timed_opening_genre_probe()

    def finish_unavailable_genre_page(self, *, timed_out):
        self.genre_page_unavailable = self.phase, self.clock()
        message = ('The native catalog page timed out. Checking other scoped leads.' if timed_out else
                   'The native catalog page is temporarily unavailable. Checking other scoped leads.')
        self.finish(message, nativePage={'query':self.terms[self.term_index], 'phase':self.phase,
                                         'offset':self.position, 'visibleRows':self.genre_page_visible_rows})

    @staticmethod
    def opening_error_code(error):
        if isinstance(error, CatalogTemporarilyUnavailable):
            return 'unavailable'
        if isinstance(error, PlaybackReadTimeout):
            return 'read-timeout'
        if isinstance(error, BridgeDeadlineReached):
            return 'deadline'
        return 'lookup-error'

    def begin_opening_attempt(self):
        if self.opening_attempts is None or len(self.opening_attempts) >= MAX_OPENING_ATTEMPTS:
            return
        now = self.clock()
        if self.opening_first_query is None:
            self.opening_first_query = round(now - self.opening_started, 3)
        provider = self.service_roots[self.service_index]['provider'] if self.service_roots else None
        if provider not in OPENING_DIAGNOSTIC_PROVIDERS:
            provider = None
        path = ('local-genre-first' if self.local_genre_deadline is not None else
                'cache-exact' if self.cached_opening_deadline is not None else
                'genre-recovery' if self.recovery_rows is not None else 'ranked-exact')
        self.opening_attempt = {
            'provider': provider, 'path': path, 'rowsRead': 0, 'eligibleRows': 0,
            'rejections': Counter(), 'issue': None, 'emptyObserved': False, 'started': now,
        }

    def end_opening_attempt(self, outcome=None):
        attempt = self.opening_attempt
        if attempt is None:
            return outcome
        self.opening_attempt = None
        empty_observed = attempt.pop('emptyObserved')
        if outcome is None:
            outcome = (attempt['issue'] or ('filtered' if attempt['rowsRead'] else
                       'no-row-observed' if empty_observed else 'unverified'))
        started = attempt.pop('started')
        attempt.update(outcome=outcome, elapsedSeconds=round(self.clock() - started, 3),
                       rejections=dict(attempt['rejections']))
        if attempt['issue'] is None:
            del attempt['issue']
        self.opening_attempts.append(attempt)
        return outcome

    def publish(self,status,message, *, opening_outcome=None):
        found = self.related_witnesses if self.related_prefetch else self.seen
        diagnostics = {}
        if self.opening_started is not None and status in ('complete','error'):
            outcome = self.end_opening_attempt(opening_outcome)
            diagnostics = {'openingDiagnostics': {
                'outcome': ('verified' if self.first_playable else outcome or
                            ('lookup-error' if status == 'error' else 'no-verified-match')),
                'elapsedSeconds': round(self.clock() - self.opening_started, 3),
                'firstQueryAttemptSeconds': self.opening_first_query,
                'attempts': list(self.opening_attempts),
            }}
        self.session.update(catalogSearch={'status':status,'query':'; '.join(self.terms), **diagnostics,
            **({'externalRequestId':self.external_request_id} if self.external_request_id else {}),
            **({'openingNonce':self.opening_nonce,'folder':self.folder['id'] if self.folder else None} if self.opening_nonce else {}),
            **({'relatedConflicts':len(self.seen)-len(found)} if self.related_prefetch else {}),
            'term':self.terms[min(self.term_index,len(self.terms)-1)],'filters':copy.deepcopy(self.filters),
            'examined':self.examined,'added':self.added,'matched':self.matched,'latest':self.latest,
            'foundIds':list(self.opening_found) if self.opening_ready else sorted(found)[:32],
            **({'firstPlayableId':self.first_playable} if self.first_playable else {}),
            **({'openingRecovery':'cached-native-genre'} if self.cached_opening_deadline is not None or self.manual_cached_selected else
               {'openingRecovery':'native-genre'} if self.recovery_rows is not None else {}),
            **({'unavailablePagePhase':self.genre_page_unavailable[0]} if self.genre_page_unavailable else {}),
            'message':message,'updated':time.time()})
        if self.external_finish and status in ('complete','error'):
            self.external_finish('confirmed' if status=='complete' else 'blocked',
                'The engine recorded the catalog search outcome.',
                'engine-confirmed' if status=='complete' else 'discovery-failed')

    def finish(self,message=None, *, opening_outcome=None, **evidence):
        self.done=True
        if self.explicit_timed_genre_diagnostics:
            evidence.update(rowsExamined=self.examined, eligibleRows=self.matched,
                            nativeRejections=dict(sorted(self.native_rejections.items())))
        if self.related_prefetch and message is None:
            message = f'Related-artist search verified {self.matched} exact catalog matches.'
        self.publish('complete',message or f'{self.added} new recordings added to the crate.',
                     opening_outcome=opening_outcome)
        self.session.event(message or f'Crate search finished: {self.added} new recordings. Existing queue kept.',
                           'catalog',**evidence)

    def resume_search(self):
        # Preloading may use a different browser search on the same engine.
        # Re-enter this term before reading more rows; retain every found track.
        if not self.done:
            self.phase='begin';self.position=self.genre_page_next if self.genre_page else 0
            self.last_id=None;self.repeated=0
            self.genre_page_visible_rows=None

    def retry_catalog(self):
        """Back off only for an adapter-confirmed metadata outage."""
        now = self.clock()
        if self.catalog_retries >= len(CATALOG_RETRY_DELAYS):
            self.catalog_unavailable()
            return
        retry_at = now + CATALOG_RETRY_DELAYS[self.catalog_retries]
        if self.deadline is None or retry_at >= self.deadline:
            self.catalog_unavailable()
            return
        with self.session.lock:
            state = self.session.state
            if self.retry_owner is None:
                if self.attempt_owner!=self.catalog_owner(state):
                    self.finish(str(RollingCatalogRevoked()))
                    return
                self.retry_owner = self.attempt_owner
            self.catalog_retries += 1
            self.retry_at = retry_at
            self.resume_search()
            self.publish('searching','The catalog is temporarily unavailable. Keeping the prepared queue while retrying.')

    def catalog_owner(self,state):
        command = (state['copilot'].get('command') or {})
        return (*timed_catalog_scope(state,self.session.folder),command.get('id'))

    def catalog_unavailable(self):
        self.done = True
        message = 'The catalog is still unavailable. The prepared queue was kept.'
        self.publish('error',message,opening_outcome='unavailable')
        self.session.event(message,'catalog')

    def matches_opening_literal(self, track):
        title=normalized(track.get('title'))
        artists=credit(track.get('artist'))
        if self.opening_title and self.opening_artist:
            return title==self.opening_title and self.opening_artist in artists
        return self.opening_literal==title or self.opening_literal in artists

    def can_reserve_genre_opening(self):
        return (self.opening_recovery is not None and self.first_verified_root is not None
                and self.opening_nonce and self.authorize is not None
                and self.opening_exclude_id is None and self.opening_previous_order is None)

    def genre_reserve_due(self):
        return (self.recovery_rows is None and self.cached_opening_deadline is None
                and self.can_reserve_genre_opening()
                and self.clock() >= self.deadline - OPENING_GENRE_RESERVE_SECONDS)

    def has_alternate_genre_root(self):
        return (self.local_genre_deadline is None and self.recovery_rows == {} and self.can_reserve_genre_opening()
                and self.service_index == self.first_verified_root and len(self.service_roots) > 1)

    def genre_root_cutoff(self):
        return self.deadline - OPENING_ALTERNATE_ROOT_MIN_SECONDS - SERVICE_ROOT_NAVIGATION_SECONDS

    def recover_genre_opening_header(self, client, authorize, send, cutoff):
        """Enter one native result when a verified service search is still on its header."""
        bound = getattr(client,'native_deadline',None)
        if self.position!=0 or cutoff is None or not callable(bound) or self.clock()>=cutoff:
            return False
        session = self.session
        root = self.service_roots[self.service_index]['id']
        # An empty early page says nothing about a new search at that root.
        attempt = root, self.local_genre_deadline is not None
        if attempt in self.genre_opening_header_attempts:
            return False
        self.genre_opening_header_attempts.add(attempt)

        def require_scope():
            with session.lock:
                session.check()
                authorize()
                published = session.state.get('catalogSearch') or {}
                if (session.catalog_job is not self or published.get('status')!='searching'
                        or published.get('openingNonce')!=self.opening_nonce or published.get('folder')!=root
                        or (session.folder or {}).get('id')!=root
                        or any(deck.get('playing') for deck in (session.state.get('telemetry') or {}).get('decks',()))):
                    raise BridgeError('The request or catalog root changed before selecting the first genre result.')
                if self.clock()>=cutoff:
                    raise BridgeDeadlineReached('The genre opening lookup window ended.')

        def require_root():
            require_scope()
            if session.catalog.folder(client)['id']!=root:
                raise BridgeError('The catalog root changed before selecting the first genre result.')

        try:
            with bound(cutoff):
                require_root()
                require_scope()
                try:
                    visible = session.catalog.count(client,query=session.q)
                except BridgeError:
                    return False
                if type(visible) is not int or visible<=0:
                    return False
                require_root()
                with session.lock:
                    require_scope()
                    session.catalog.advance(client,1,send=send)
        except (PlaybackReadTimeout,BridgeDeadlineReached,CatalogTemporarilyUnavailable):
            return False
        return True

    def restart_opening_query(self):
        self.folder = None
        self.phase = 'begin'
        self.position = self.per_term = self.repeated = 0
        self.last_id = None

    def begin_local_genre_probe(self):
        now = self.clock()
        cache_runway = max(0,self.cached_opening_deadline-now) if self.cached_opening_deadline is not None else 0
        if (self.local_genre_attempted or not self.can_reserve_genre_opening()
                or not self.opening_recovery.try_local_first
                or self.deadline-now < OPENING_GENRE_RESERVE_SECONDS+LOCAL_GENRE_OPENING_SECONDS+cache_runway):
            return False
        if self.cached_opening_terms:
            # Pause the already-admitted alternate's clock while the local
            # page runs. Its term remains ahead of the public ranks.
            self.deferred_cached_opening=(self.cached_opening_terms,cache_runway)
            self.cached_opening_terms=0
            self.cached_opening_deadline=None
            self.cached_opening_attempt_deadline=None
        self.local_genre_attempted=True
        self.local_genre_deadline=now+LOCAL_GENRE_OPENING_SECONDS
        self.term_index=len(self.terms)
        self.terms=[*self.terms,self.opening_recovery.query]
        self.recovery_rows={}
        return True

    def next_ranked_opening_search(self, *, retry_cached=True):
        """Try the current lead in each service before moving to a lower rank."""
        self.end_opening_attempt()
        if self.cached_opening_deadline is not None:
            skip = 1
            if (retry_cached and self.cached_opening_terms > 1
                    and self.clock()+self.session.catalog.settle_seconds < self.cached_opening_deadline):
                self.cached_opening_terms -= 1
                self.cached_opening_attempt_deadline = self.cached_opening_deadline
                self.cached_opening_selection_advanced = False
            else:
                skip = self.cached_opening_terms
                self.cached_opening_terms = 0
                self.cached_opening_attempt_deadline = None
                self.cached_opening_deadline = None
            self.terms = self.terms[skip:]
            self.opening_picks = self.opening_picks[skip:]
            if self.begin_local_genre_probe():
                self.restart_opening_query()
                return
        else:
            self.service_index += 1
            if self.service_index == len(self.service_roots):
                self.service_index = 0
                self.term_index += 1
        if self.term_index == len(self.terms) or self.genre_reserve_due():
            if self.opening_recovery is None or self.first_verified_root is None:
                self.finish('No proposed opening recording was verified in the available VirtualDJ services.')
                return
            self.term_index = len(self.terms)
            self.terms = [*self.terms,self.opening_recovery.query]
            self.service_index = self.first_verified_root
            self.recovery_rows = {}
        self.restart_opening_query()
        if self.recovery_rows is not None:
            self.publish('searching','The opening shortlist was unavailable. Checking verified recordings in the requested genre.')

    def prefer_cached_opening(self, root, now):
        recovery = self.opening_recovery
        if recovery is None or self.term_index!=0:
            return False
        session = self.session
        try:
            tracks = recovery.cached_picks(session.crate,root['id'],root['provider'],session.availability,
                                           accepts_candidate=self.accepts_manual_cached_track if self.opening_exclude_id else None,
                                           alternate=self.opening_exclude_id is None and self.opening_previous_order is None)
            if self.opening_exclude_id:
                self.manual_cached_candidate = tracks[0] if tracks else None
            choices = []
            for track in tracks:
                query = session.catalog.keywords(track['title'],track['artist'])
                if query and len(query)<=160 and ';' not in query:
                    choices.append((query,track['id']))
        except (CrateError, OSError, ValueError):
            return False  # A missing cache must not change normal discovery.
        if not choices:
            return False
        self.terms = [*(query for query,_ in choices),*self.terms]
        self.opening_picks = (*(lambda row, track_id=track_id: row['id']==track_id and recovery.accepts(row,cached=True)
                               for _,track_id in choices), *self.opening_picks)
        self.cached_opening_terms = len(choices)
        self.cached_opening_deadline = min(self.deadline,now+CACHED_OPENING_SECONDS)
        self.cached_opening_attempt_deadline = (min(self.cached_opening_deadline,now+CACHED_OPENING_FIRST_SECONDS)
                                                if len(choices)>1 else self.cached_opening_deadline)
        return True

    def accepts_manual_cached_track(self, track):
        state = self.session.state
        decks = (state.get('telemetry') or {}).get('decks',())
        playing = next((deck for deck in decks if deck.get('id') == self.opening_exclude_id
                        and deck.get('playing') is True),None)
        if not playing or any(deck.get('id') == track['id'] and deck.get('loaded') for deck in decks):
            return False
        outgoing = next((row for row in (*state['candidates'],*state['order'])
                         if row['id']==self.opening_exclude_id),playing)
        adjacent = credit(outgoing.get('artist'))
        names = credit(track.get('artist'))
        played_titles = {title for title,_ in work_credits(outgoing)[0]}
        titles = {title for title,_ in work_credits(track)[0]}
        return bool(track['id'] != self.opening_exclude_id and played_titles and titles
                    and names.isdisjoint(adjacent) and titles.isdisjoint(played_titles))

    def admit_manual_cached_opening(self, client, authorize):
        """Stage an exact lead for the existing guarded muted handoff."""
        track = self.manual_cached_candidate
        session = self.session
        loader = session.loader
        if (not track or not self.opening_exclude_id or self.opening_previous_order is None
                or not self.opening_nonce or self.authorize is None or self.clock()>=self.deadline
                or self.first_verified_root is None
                or getattr(loader,'supports_exact_automatic_preparation',False) is not True):
            return None
        root = self.service_roots[self.first_verified_root]
        folder = root['id']
        if ((self.folder or {}).get('id')!=folder or (session.folder or {}).get('id')!=folder
                or session.catalog.folder(client).get('id')!=folder):
            return None
        session.check()
        authorize()
        current = next((row for row in session.state['candidates'] if row['id']==track['id']),None)
        candidate = current if current is not None else track
        reference = exact_native_catalog_reference(candidate['id'],candidate.get('catalog'))
        bpm = candidate.get('bpm')
        if (not reference or reference[0]!=root['provider']
                or (candidate.get('engine') or {}).get('folder_id')!=folder
                or type(bpm) not in (int,float) or not self.bpm_min<=bpm<=self.bpm_max
                or not self.opening_recovery.accepts(candidate,cached=True)
                or not self.accepts_manual_cached_track(candidate)
                or session.availability.blocked(candidate['id'])
                or loader.automatic_preparation_handle(candidate) is None):
            return None
        if self.clock()>=self.deadline:
            return None
        metadata = {key:value for key,value in candidate.items() if key!='engineChecked'}
        session.keep_catalog_candidate({**metadata,'playback_verified':False},None,None,replace=True)
        if not any(row['id']==track['id'] for row in session.state['candidates']):
            return None
        self.seen.add(track['id'])
        self.manual_cached_selected = True
        return track['id']

    def finish_opening_recovery(self, client, authorize, *, timed_out=False):
        if (not timed_out and self.has_alternate_genre_root()
                and self.deadline - self.clock() >= OPENING_ALTERNATE_ROOT_MIN_SECONDS):
            self.end_opening_attempt()
            self.service_index = (self.service_index + 1) % len(self.service_roots)
            self.restart_opening_query()
            self.publish('searching','The first catalog had no verified opening. Checking the requested genre in the other service.')
            return
        self.first_playable = self.opening_recovery.pick(tuple(self.recovery_rows.values()))
        outcome = 'rank-no-match' if self.recovery_rows else 'deadline' if timed_out else None
        if self.first_playable:
            self.finish('Curator ranked a verified recording from the requested genre. Preparing it for playback.',
                        opening_outcome='verified')
        elif self.local_genre_deadline is not None and self.clock() < self.deadline:
            self.end_opening_attempt(outcome)
            self.terms = self.terms[:-1]
            self.term_index = 0
            self.local_genre_deadline = None
            if self.deferred_cached_opening is not None:
                self.cached_opening_terms,cache_runway = self.deferred_cached_opening
                self.cached_opening_deadline=min(self.deadline,self.clock()+cache_runway)
                self.cached_opening_attempt_deadline=self.cached_opening_deadline
                self.deferred_cached_opening=None
            self.recovery_rows = None
            self.restart_opening_query()
            self.publish('searching','No verified opener on the first genre page. Checking the remaining ranked recordings.')
        elif track_id := self.admit_manual_cached_opening(client,authorize):
            self.first_playable = track_id
            self.finish('A recently measured recording in the requested genre is ready for a muted playback check.',
                        opening_outcome=outcome)
        else:
            self.finish('The proposed openings were unavailable and no verified recording in the requested genre was found.',
                        opening_outcome=outcome)

    def select_service_root(self, client, current, now, send):
        """Dispatch once, then verify the native folder before searching it."""
        catalog=self.session.catalog
        if self.service_roots is None:
            choose_roots=getattr(type(catalog),'search_roots',None)
            self.service_roots=choose_roots(catalog,client,current) if choose_roots else ()
            self.service_origin=current['id']
        if not self.service_roots:
            if self.opening_picks:
                raise BridgeError('No supported VirtualDJ service root could be verified. Check that a music service is enabled.')
            return False
        order=tuple(track['id'] for track in self.session.state.get('order',()))
        if order != (self.opening_previous_order or ()):
            raise BridgeError('The queue changed before the new catalog search. The prepared queue was kept.')
        root=self.service_roots[self.service_index]
        if self.service_navigation is None and current['id']!=self.service_origin:
            raise BridgeError('The VirtualDJ folder changed before the next service search. No new search was sent.')
        if current['id']==root['id']:
            self.service_navigation=None
            self.service_origin=current['id']
            self.service_searched=True
            if self.first_verified_root is None:
                self.first_verified_root=self.service_index
                if self.prefer_cached_opening(root,now):
                    return True  # Recheck the live root after the cache read.
                self.begin_local_genre_probe()
            return False
        if self.service_navigation is None:
            catalog.go_to_root(client,root,send=send)
            self.service_navigation=(current['id'],now+SERVICE_ROOT_NAVIGATION_SECONDS)
            self.publish('searching',f'Opening the full {root["name"]} catalog.')
            return True
        previous,deadline=self.service_navigation
        if current['id']!=previous:
            raise BridgeError('The VirtualDJ browser changed before the service root was verified. No catalog rows were used.')
        if now<deadline:
            return True
        self.service_navigation=None
        if self.recovery_rows is not None:
            raise BridgeError('The verified service root did not reopen. No genre recovery search was sent.')
        if self.opening_picks:
            if not self.service_searched and self.service_index + 1 == len(self.service_roots):
                raise BridgeError('No supported VirtualDJ service root could be verified. Check that a music service is enabled.')
            self.next_ranked_opening_search()
            return True
        if self.service_index+1<len(self.service_roots):
            self.service_index+=1
            return True
        if not self.service_searched:
            raise BridgeError('No supported VirtualDJ service root could be verified. Check that a music service is enabled.')
        self.finish('No playable matches were found in the available VirtualDJ service catalogs.')
        return True

    def step(self,client):
        """One bounded browser operation; the music worker chooses a safe gap."""
        s=self.session;now=self.clock();s.check()
        if self.done:return
        tail_retry = getattr(self,'ordinary_tail_retry',False) is True
        artist_rotation = getattr(self,'timed_artist_rotation',False) is True and not self.related_prefetch
        exact_peer = getattr(self,'ordinary_curator_peer',False) is True or tail_retry or artist_rotation
        scoped = self.rolling or self.timed_scope is not None or self.provisional_opening or (self.search_services and self.authorize is not None)
        guard = s.lock if scoped else nullcontext()

        def authorize():
            state = s.state
            if self.rolling and (not state.get('rollingQueue') or not state['active']
                                 or state['phase'] not in ('playing','mixing')
                                 or (state['id'], state.get('startedAt')) != self.rolling_owner):
                raise RollingCatalogRevoked()
            if self.retry_owner is not None:
                control = state['copilot']
                if (self.catalog_owner(state)!=self.retry_owner or control.get('held')
                        or (control.get('command') or {}).get('status')=='pending'):
                    raise RollingCatalogRevoked()
            if self.authorize:self.authorize()

        def authorize_cached_admission():
            s.check()
            authorize()
            if (s.folder or {}).get('id')!=self.folder['id']:
                raise BridgeError('The catalog source changed before the cached opener could be verified.')
            state = s.state
            decks = (state.get('telemetry') or {}).get('decks') or ()
            if (state.get('order') or (state['active'] and state['phase']!='discovering')
                    or not decks or any(deck.get('playing') is not False for deck in decks)):
                raise BridgeError('The program decks could not be confirmed paused for the cached opener.')
            if self.clock()>=min(self.cached_opening_deadline,self.deadline):
                raise _CachedOpeningExpired('The cached opening lookup window ended.')

        with guard:
            authorize()
            if self.rolling:
                self.attempt_owner = self.catalog_owner(s.state)
            if self.deadline is None:
                self.deadline=now+self.seconds
                if self.opening_attempts is not None:
                    self.opening_started = now
            if now>=self.deadline:
                if self.recovery_rows is not None:self.finish_opening_recovery(client,authorize,timed_out=True)
                elif self.retry_at is None:self.finish('Search window ended. Keeping the recordings already found.',
                                                      opening_outcome='deadline')
                else:self.catalog_unavailable()
                return
            if self.local_genre_deadline is not None and now>=self.local_genre_deadline:
                self.finish_opening_recovery(client,authorize,timed_out=True)
                return
            if self.phase in ('settle','read') and self.genre_reserve_due():
                self.next_ranked_opening_search()
                return
            if (self.phase in ('settle','read') and self.has_alternate_genre_root()
                    and now >= self.genre_root_cutoff()):
                self.finish_opening_recovery(client,authorize)
                return
            if self.cached_opening_attempt_deadline is not None and now>=self.cached_opening_attempt_deadline:
                self.end_opening_attempt('deadline')
                self.next_ranked_opening_search()
                return
            if self.retry_at is not None:
                if now<self.retry_at:return
                self.retry_at=None
            if (self.timed_scope is not None or self.opening_ready or self.genre_page or exact_peer) and self.examined >= self.max_rows:
                self.finish('Search row limit reached. Keeping the recordings already found.');return
        if self.phase in ('settle', 'confirm-page-size') and now<self.ready_at:return
        current_folder=s.catalog.folder(client)
        if self.required_folder is not None and current_folder['id']!=self.required_folder:
            if self.rolling:
                if self.timed_tail_retry_scope is not None:
                    self.timed_tail_retry_revoked = True
                raise RollingCatalogRevoked()
            raise BridgeError('The opening catalog source changed before the artist correction could be verified.')
        cached_command_expired = False

        def send(client, script):
            nonlocal cached_command_expired
            with s.lock:
                authorize()
                if (self.cached_opening_attempt_deadline is not None
                        and self.clock()>=self.cached_opening_attempt_deadline):
                    cached_command_expired = True
                    raise BridgeDeadlineReached('The cached opening lookup window ended.')
                if self.local_genre_deadline is not None and self.clock()>=self.local_genre_deadline:
                    raise BridgeDeadlineReached('The first genre page lookup window ended.')
                if self.can_reserve_genre_opening() and self.clock() >= self.deadline:
                    raise BridgeDeadlineReached('The genre opening lookup window ended.')
                return s.send(client, script)

        browser_send = send if scoped else s.send

        def abandon_cached_probe(*, retry=False):
            if self.cached_opening_deadline is None:
                return False
            with guard:
                authorize()
                self.next_ranked_opening_search(retry_cached=retry)
            return True

        def browser_step(operation, *args):
            try:
                operation(client,*args,send=browser_send)
            except (CatalogTemporarilyUnavailable, BridgeDeadlineReached, PlaybackReadTimeout) as error:
                if self.opening_attempt is not None:
                    self.opening_attempt['issue'] = self.opening_error_code(error)
                if self.local_genre_deadline is not None:
                    with guard:
                        authorize()
                        self.finish_opening_recovery(client,authorize,timed_out=isinstance(error,BridgeDeadlineReached))
                    return False
                if not abandon_cached_probe(retry=cached_command_expired):
                    raise
                return False
            return True

        if self.search_services and self.folder is None and self.select_service_root(client,current_folder,now,browser_send):
            return
        if self.folder is None:
            self.folder=current_folder
            # Explicit Catalog search adopts the source the operator selected.
            # Automatic set expansion keeps its existing source binding. Every
            # later load still revalidates the exact opaque recording identity.
            if (s.folder and s.folder['id']!=self.folder['id'] and s.snapshot()['order']
                    and self.opening_previous_order is None and not self.recheck_missing):
                raise BridgeError('Catalog folder changed. The playing queue was kept.')
            with guard:
                if scoped:authorize()
                s.folder=self.folder
        elif current_folder['id']!=self.folder['id']:
            raise BridgeError('Catalog folder changed during discovery. The queue was kept.')
        term=self.terms[self.term_index]
        idle_cached_opening = (self.cached_opening_deadline is not None and self.search_services
                               and self.opening_nonce and self.authorize is not None
                               and self.opening_exclude_id is None and self.opening_previous_order is None)
        if self.phase=='begin':
            self.latest=None
            self.begin_opening_attempt()
            if not browser_step(s.catalog.search,term):return
            self.ready_at=now+s.catalog.settle_seconds;self.phase='settle'
            with guard:
                if scoped:authorize()
                source = f' in the full {self.service_roots[self.service_index]["name"]} catalog' if self.service_roots else ''
                self.publish('searching',f'Looking for {term}{source}. Keeping the current queue.')
            return
        if self.phase in ('settle', 'confirm-page-size'):
            if self.timed_opening_genre_probe():
                try:
                    visible = s.catalog.count(client,query=s.q)
                except (BridgeDeadlineReached, CatalogTemporarilyUnavailable):
                    raise
                except BridgeError:
                    visible = None
                self.genre_page_visible_rows = visible if type(visible) is int else None
                if type(visible) is int and visible <= self.position:
                    # A provider can briefly report zero before search results
                    # appear. Confirm the result window before declaring it empty.
                    if self.phase=='settle':
                        self.ready_at = now + GENRE_PAGE_EMPTY_RECHECK_SECONDS
                        self.phase = 'confirm-page-size'
                        return
                    with guard:
                        authorize()
                        if self.genre_page:
                            self.genre_page_exhausted = True
                            self.finish('The current catalog search has no further rows.')
                        else:
                            self.exact_empty_results = True
                            self.finish('The native catalog returned no rows for this exact lookup.')
                    return
            if browser_step(s.catalog.reset):
                self.phase='seek' if self.genre_page and self.position else 'read'
            return
        if self.phase=='seek':
            if browser_step(s.catalog.advance,self.position):self.phase='read'
            return
        if self.phase=='recover-cached-selection':
            if browser_step(s.catalog.advance,1):self.phase='read'
            return
        if self.phase=='skip-unreadable-row':
            s.catalog.advance(client,1,send=browser_send)
            self.position+=1
            self.genre_page_next=self.position
            self.phase='read'
            return
        with guard:
            if scoped:authorize()
            if (self.cached_opening_attempt_deadline is not None
                    and self.clock()>=self.cached_opening_attempt_deadline):
                self.end_opening_attempt('deadline')
                self.next_ranked_opening_search()
                return
        empty_row = False
        opening_read_deadline = None
        if self.can_reserve_genre_opening() and self.cached_opening_deadline is None:
            if self.local_genre_deadline is not None:
                opening_read_deadline = self.local_genre_deadline
            elif self.recovery_rows is None:
                opening_read_deadline = self.deadline - OPENING_GENRE_RESERVE_SECONDS
            else:
                opening_read_deadline = self.genre_root_cutoff() if self.has_alternate_genre_root() else self.deadline
        genre_only = (self.recovery_rows is not None and opening_read_deadline is not None
                      and getattr(s.catalog,'supports_opening_genre_details',False) is True)
        try:
            native_deadline = getattr(client,'native_deadline',None)
            budget = (native_deadline(opening_read_deadline)
                      if opening_read_deadline is not None and callable(native_deadline) else nullcontext())
            with budget:
                options = {'opening_genre_only':True} if genre_only else {}
                selected = s.catalog.selected(client,True,**options)
            empty_row = selected is None
        except CatalogTemporarilyUnavailable:
            if self.opening_attempt is not None:
                self.opening_attempt['issue'] = 'unavailable'
            if abandon_cached_probe():return
            if self.local_genre_deadline is not None or self.has_alternate_genre_root():
                with guard:
                    authorize()
                    self.finish_opening_recovery(client,authorize)
                return
            raise
        except (BridgeDeadlineReached, PlaybackReadTimeout) as error:
            if self.opening_attempt is not None:
                self.opening_attempt['issue'] = self.opening_error_code(error)
            if (isinstance(error,CatalogSelectionNotObserved) and self.cached_opening_deadline is not None
                    and self.clock()<self.cached_opening_attempt_deadline and self.position==0
                    and not self.cached_opening_selection_advanced and self.opening_nonce and self.authorize is not None
                    and self.opening_exclude_id is None and self.opening_previous_order is None):
                # VirtualDJ can leave provider results at the header after a reset.
                # Advance once under the same lookup authority, then verify an exact row.
                self.cached_opening_selection_advanced=True
                self.phase='recover-cached-selection'
                return
            if (isinstance(error,CatalogSelectionNotObserved) and self.recovery_rows is not None
                    and self.recover_genre_opening_header(client,authorize,browser_send,opening_read_deadline)):
                return
            attempt = self.opening_attempt
            unseen_after_scroll = (isinstance(error,CatalogSelectionNotObserved) and self.position==0
                                   and self.cached_opening_selection_advanced)
            mismatch_before_timeout = (isinstance(error,PlaybackReadTimeout) and attempt is not None
                                       and attempt['rowsRead']>0 and attempt['eligibleRows']==0)
            if abandon_cached_probe(retry=unseen_after_scroll or mismatch_before_timeout):return
            visible = self.genre_page_visible_rows
            if (isinstance(error,PlaybackReadTimeout) and self.timed_opening_genre_page() and not self.genre_page_skipped_row
                    and visible is not None and self.position + 1 < visible):
                # No track identity was verified. Spend one bounded slice on
                # the next row only when this exact query proved one exists.
                self.genre_page_skipped_row=True
                self.examined+=1
                if self.explicit_timed_genre_diagnostics:
                    self.native_rejections['unreadRow'] += 1
                self.phase='skip-unreadable-row'
                return
            if self.genre_page or exact_peer or (self.related_prefetch and isinstance(error,BridgeDeadlineReached)):
                raise
            selected=None
        except BridgeError:
            if self.opening_attempt is not None:
                self.opening_attempt['issue'] = 'read-error'
            if self.genre_page or exact_peer:
                raise
            selected=None
        matches=False
        rejection = None
        if selected:
            track=selected['metadata'];bpm=track.get('bpm')
            self.last_rolling_rejection = None
            if self.recheck_missing:
                with guard:
                    if scoped:authorize()
                    self.session.availability.found_again(track['id'])
            matches=(not self.artist or any(a in selected['artist'].casefold() for a in self.artist))
            matches = matches and self.matches_rolling_seed(track)
            matches=matches and (not self.genre or self.genre in re.sub(r'[^a-z0-9]','',str(track.get('genre') or '').casefold()))
            if not matches:
                rejection = self.last_rolling_rejection or 'searchFilter'
            elif type(bpm) not in (int,float) or not self.bpm_min<=bpm<=self.bpm_max:
                rejection = 'tempo'
            elif self.rolling_accepts is not None and not self.rolling_accepts(track):
                rejection = self.last_rolling_rejection or 'selectionPolicy'
            if rejection is None and s.availability.blocked(track['id']):
                rejection = 'unavailable'
            matches = rejection is None
            if self.service_roots and matches:
                root=self.service_roots[self.service_index]
                if exceeds_scan_duration(track):
                    rejection = 'duration'
                elif ((track.get('catalog') or {}).get('provider')!=root['provider']
                      or (selected.get('folder') or {}).get('id')!=root['id']):
                    rejection = 'providerScope'
                matches = rejection is None
            if matches and (self.timed_reserve_scope or self.timed_tail_retry_scope or artist_rotation):
                if selected['id'] != (track.get('engine') or {}).get('selection_id'):
                    rejection = 'recordingIdentity'
                elif selected.get('detail_read_complete') is False:
                    rejection = 'unreadDetails'
                matches = rejection is None
            if self.opening_exclude_id and track.get('id')==self.opening_exclude_id:
                matches=False
                rejection = 'currentRecording'
            if matches and (self.recovery_rows is not None or self.cached_opening_deadline is not None):
                engine = track.get('engine') or {}
                if selected['id']!=engine.get('selection_id') or engine.get('folder_id')!=self.folder['id']:
                    rejection = 'recordingIdentity'
                elif (selected.get('opening_genre_details_complete') is not True if genre_only
                      else selected.get('detail_read_complete') is False):
                    rejection = 'unreadDetails'
                elif self.cached_opening_deadline is not None:
                    if not self.opening_picks[self.term_index](track):
                        rejection = 'exactLead'
                else:
                    rejection = self.opening_recovery.rejection(track)
                matches = rejection is None
            elif matches and self.opening_picks:
                pick = self.opening_picks[self.term_index]
                if not exact_native_catalog_reference(track['id'], track.get('catalog')):
                    rejection = 'recordingIdentity'
                elif isinstance(pick,RankedOpeningMatch):
                    rejection = pick.rejection(track)
                elif not pick(track):
                    rejection = 'exactLead'
                if rejection is None and self.exact_native_opening:
                    engine = track.get('engine') or {}
                    if selected.get('detail_read_complete') is not True:
                        rejection = 'unreadDetails'
                    elif selected.get('id')!=engine.get('selection_id') or engine.get('folder_id')!=self.folder['id']:
                        rejection = 'recordingIdentity'
                matches = rejection is None
            if tail_retry and matches:
                folder = selected.get('folder')
                matches = (timed_catalog_identity(track,self.required_folder,s.loader.namespace)
                           and selected['id']==track['engine']['selection_id']
                           and (folder is None or folder.get('id')==self.required_folder))
            if self.genre_page:
                names=credit(track.get('artist'))
                if matches and (not names or not self.genre_page_credits.isdisjoint(names)):
                    matches = False
                    rejection = 'artistCredit'
        with guard:
            if scoped:authorize()
            if self.local_genre_deadline is not None and self.clock()>=self.local_genre_deadline:
                self.finish_opening_recovery(client,authorize,timed_out=True)
                return
            if self.related_prefetch or exact_peer:
                client.check_budget()
                if self.clock()>=self.deadline:
                    self.finish('The exact recording search window ended.' if exact_peer else
                                'The related-artist search window ended.');return
            attempt = self.opening_attempt
            new_native_row = selected and selected['id'] != self.last_id
            if attempt is not None:
                if empty_row:
                    attempt['emptyObserved'] = True
                elif new_native_row:
                    attempt['rowsRead'] += 1
                    if not matches:
                        attempt['rejections'][rejection or 'selectionPolicy'] += 1
                    elif not idle_cached_opening:
                        attempt['eligibleRows'] += 1
            if (self.opening_ready or self.opening_picks) and self.clock()>=self.deadline:
                if self.recovery_rows is not None:self.finish_opening_recovery(client,authorize,timed_out=True)
                else:self.finish('Search window ended. Keeping the recordings already found.',opening_outcome='deadline')
                return
            if self.cached_opening_attempt_deadline is not None:
                observed_at = self.clock()
                # Keep an exact row from the read already in flight at the split.
                # The shared cutoff still prevents publication of expired proof.
                if observed_at>=self.cached_opening_attempt_deadline and (
                        not matches or observed_at>=self.cached_opening_deadline):
                    self.end_opening_attempt('deadline')
                    self.next_ranked_opening_search()
                    return
            self.examined+=1
            repeated_page_row = False
            if self.genre_page:
                if selected is None or (self.last_id==selected['id'] and self.repeated>=1):
                    self.genre_page_exhausted=True
                    self.finish()
                    return
                repeated_page_row = self.last_id==selected['id']
                if not repeated_page_row:self.genre_page_next=self.position+1
            if selected:
                self.repeated=self.repeated+1 if selected['id']==self.last_id else 0;self.last_id=selected['id']
                if self.explicit_timed_genre_diagnostics and not repeated_page_row:
                    if not matches:
                        if rejection == 'genreMissing' and 'genre' in (selected.get('unread_fields') or ()):
                            rejection = 'unreadGenre'
                        self.native_rejections[rejection or 'selectionPolicy'] += 1
                    elif track['id'] in self.seen:
                        self.native_rejections['duplicateObservation'] += 1
                self.latest={key:str(track.get(key) or '')[:120] for key in ('title','artist')}
                if matches and self.opening_match and self.matches_opening_literal(track):
                    self.service_opening_found=True
                if matches and track['id'] not in self.seen:
                    usable = True
                    if idle_cached_opening:
                        # Keep this lookup in memory. Analysis can archive the
                        # recording after the guarded playback path takes over.
                        try:
                            usable, inserted = s.keep_scoped_catalog_candidate(
                                track,term,self.position,authorize=authorize_cached_admission,replace=True)
                        except _CachedOpeningExpired:
                            self.end_opening_attempt('deadline')
                            self.next_ranked_opening_search()
                            return
                        if usable and attempt is not None and new_native_row:
                            attempt['eligibleRows'] += 1
                    elif self.related_prefetch or exact_peer or getattr(self,'genre_redirect',None) or self.genre_page:
                        # The speculative window has no spare budget for
                        # SQLite contention. Normal analysis archives accepted rows.
                        timed_witness = self.timed_reserve_scope or self.timed_tail_retry_scope
                        if timed_witness or artist_rotation:
                            body = timed_reserve_catalog_witness
                        else:
                            body = ordinary_tail_catalog_witness if tail_retry else related_catalog_witness
                        witness = body(track)
                        current = next((row for row in s.state['candidates'] if row['id']==track['id']),None)
                        usable = current is None or body(current)==witness
                        if self.explicit_timed_genre_diagnostics and not usable:
                            self.native_rejections['metadataConflict'] += 1
                        inserted = False
                        if usable:
                            if artist_rotation:
                                def authorize_artist_admission():
                                    client.check_budget()
                                    authorize()

                                usable, inserted = s.keep_scoped_catalog_candidate(
                                    track,term,self.position,authorize=authorize_artist_admission)
                            else:
                                inserted = s.keep_catalog_candidate(track,term,self.position)
                            if usable:
                                if tail_retry:
                                    self.ordinary_tail_witness = track['id'], witness
                                if self.related_prefetch:
                                    self.related_witnesses[track['id']] = witness
                                if timed_witness:
                                    self.timed_reserve_witnesses[track['id']] = witness
                    else:
                        # Keep the archive record even if the working pool is full.
                        _,inserted=s.remember_record(track,source='discovery',query=term,position=self.position)
                    if usable or not (idle_cached_opening or artist_rotation):
                        self.seen.add(track['id'])
                    if usable:
                        if self.recovery_rows is not None:self.recovery_rows[track['id']]=track
                        if self.genre_page:self.genre_page_credits.update(names)
                        self.matched+=1
                        if self.opening_ready:self.opening_found.append(track['id'])
                        self.per_term+=int(inserted or self.reuse_matches)
                        self.added+=int(inserted)
                if (matches and self.public_reference and (not artist_rotation or track['id'] in self.seen)
                        and (not tail_retry or (self.ordinary_tail_witness or (None,))[0]==track['id'])):
                    native = track.get('catalog') or {}
                    if (native.get('provider'), native.get('track_id')) == self.rolling_identity[-1]:
                        self.resolved_references[track['id']] = self.public_reference
            if self.recovery_rows is None and matches and track['id'] in self.seen and (
                    self.opening_picks or (self.opening_pick and self.opening_pick(track))):
                self.first_playable=track['id']
                self.finish('Found a playable opener. The rest of the set will be prepared while it plays.',
                            opening_outcome='verified')
                return
            self.publish('searching',f'{self.added} new recordings found. Existing queue kept.')
            if not repeated_page_row:self.position+=1
            if self.recovery_rows is not None:
                if (empty_row or self.repeated>=2 or self.position>=OPENING_GENRE_RECOVERY_ROWS
                        or (selected is None and self.can_reserve_genre_opening())):
                    self.finish_opening_recovery(client,authorize)
                else:
                    browser_step(s.catalog.advance,1)
                return
            if self.opening_picks and (empty_row or self.repeated >= 2 or self.position >= self.max_rows
                                      or self.genre_reserve_due()):
                self.next_ranked_opening_search()
                return
            progress=self.matched if self.reuse_matches else self.added
            if self.opening_ready:
                if matches and self.opening_ready(tuple(self.opening_found)):
                    self.finish('The catalog supplied an exact opening and a compatible second recording.')
                    return
                if self.examined>=self.max_rows:
                    self.finish('Search row limit reached. Keeping the recordings already found.')
                    return
                target_met=False
            else:
                target_met=progress>=self.target
            usable_source=not self.opening_match or not self.service_roots or self.service_opening_found
            quota_ready=usable_source and self.opening_pick is None
            target_met=target_met and quota_ready
            scan_done=self.examined>=self.max_rows if self.genre_page else self.position>=self.max_rows
            term_done=(self.repeated>=2 or scan_done
                       or (not self.opening_ready and quota_ready and self.per_term>=self.quota))
            if term_done or target_met:
                self.term_index+=1;self.position=0;self.per_term=0;self.repeated=0;self.last_id=None
                if self.term_index>=len(self.terms) or target_met:
                    matched_source=self.service_opening_found if self.opening_match else self.matched>0
                    if ((self.opening_pick is not None or not matched_source) and self.service_roots
                            and self.service_index+1<len(self.service_roots)):
                        self.service_index+=1
                        self.term_index=0
                        self.folder=None
                        self.seen.clear()
                        self.matched=0
                    else:
                        if (self.timed_tail_retry_scope and self.genre_page and scan_done
                                and self.matched == 0 and not repeated_page_row):
                            # The reader reached its row budget normally. A later
                            # retry may use this cursor under the same ownership.
                            self.genre_page_limit_cursor = self.genre_page_next
                        self.finish()
                        return
                self.phase='begin'
                return
        browser_step(s.catalog.advance,1)


class CrateDig:
    """Walk the catalog on its own and keep everything it is shown.

    The digger searches for names the crate already holds (artists first, then
    labels and genres), reads each result row and stores the recording in the
    persistent crate. New recordings bring new names, so it keeps moving
    outward. It is metadata only: it never loads, seeks or plays audio, never
    changes the working set or the queue, and runs one browser step at a time
    in the gaps the playing set leaves it.
    """
    MAX_ROWS = 100       # rows read for one name
    PUBLISH_EVERY = 10
    MAX_CRATE = 20000    # recordings; the digger stops adding to a crate this large
    EMPTY_READS = 8      # unanswered reads in a row before a name is given up; results can take a moment to load

    def __init__(self, session, clock=time.monotonic):
        self.session=session;self.clock=clock
        self.terms=[];self.term=None;self.phase='begin';self.ready_at=0
        self.position=0;self.term_examined=0;self.term_added=0
        self.examined=0;self.added=0;self.terms_done=0
        self.last_id=None;self.repeated=0;self.empty=0;self.term_seen=0;self.done=False

    def publish(self,status,message=''):
        self.session.update(crateDig={'status':status,'term':self.term,'examined':self.examined,'added':self.added,
            'termsDone':self.terms_done,'crateCount':self.session.crate.summary()['count'],
            'message':message,'updated':time.time()})

    def stop(self,status,message):
        self.done=True;self.publish(status,message)

    def resume_search(self):
        """Another job used the browser. Search this name again before reading on."""
        if not self.done and self.term:
            self.phase='begin';self.position=0;self.last_id=None;self.repeated=0

    def next_term(self):
        if not self.terms:
            self.terms=self.session.crate.dig_candidates(limit=8)
        self.term=self.terms.pop(0) if self.terms else None
        self.phase='begin';self.position=0;self.term_examined=0;self.term_added=0
        self.last_id=None;self.repeated=0;self.empty=0;self.term_seen=0
        return self.term

    def finish_term(self):
        # A name that showed no rows at all is recorded as such, so it is tried again soon.
        self.session.crate.mark_dug(self.term,self.term_seen,self.term_added)
        self.terms_done+=1
        self.publish('digging',f'{self.added} recordings added to the crate.')
        self.term=None

    def fault(self,message,passing=False):
        """End the dig after a fault and set its name aside, so it is not searched again at once.

        A passing fault (the bridge timed out) sets the name aside for an hour,
        like a name that showed nothing; any other fault sets it aside as dug.
        """
        try:
            if self.term:self.session.crate.mark_dug(self.term,0 if passing else max(1,self.term_seen),self.term_added)
        except Exception:pass
        self.done=True
        try:self.publish('paused',message)
        except Exception:pass

    def step(self,client):
        """One bounded browser operation. Whatever goes wrong ends the dig; it never reaches the set."""
        try:self._step(client)
        except (BridgeError,OSError) as exc:self.fault(str(exc)[:160],passing=True)
        except Exception:
            # Storage faults and malformed rows included. Say what happened in
            # plain words; never the interpreter's text.
            self.fault('Digging stopped after a fault. The crate is kept.')

    def _step(self,client):
        s=self.session
        if self.done:return
        if not s.folder:return self.stop('idle','Digging waits for a selected catalog.')
        count=s.crate.summary()['count']
        if count>=self.MAX_CRATE:
            return self.stop('idle',f'The crate is full at {count} recordings. Digging stopped.')
        if self.term is None and not self.next_term():
            return self.stop('idle','Nothing new to follow yet.')
        if s.catalog.folder(client)['id']!=s.folder['id']:
            return self.stop('paused','The catalog folder changed. Digging stopped; the crate is kept.')
        now=self.clock()
        if self.phase=='begin':
            s.catalog.search(client, self.term, send=s.send);self.ready_at=now+s.catalog.settle_seconds;self.phase='settle'
            self.publish('digging',f'Digging through {self.term}.');return
        if self.phase=='settle':
            if now<self.ready_at:return
            s.catalog.reset(client, send=s.send);self.phase='read';return
        try:selected=s.catalog.selected(client,True)
        except BridgeError:selected=None
        self.examined+=1;self.term_examined+=1
        if selected:
            self.empty=0;self.term_seen+=1
            self.repeated=self.repeated+1 if selected['id']==self.last_id else 0;self.last_id=selected['id']
            track=selected['metadata']
            if not self.repeated and not s.availability.blocked(track['id']):
                # One row the crate refuses is skipped; the name carries on.
                try:_,inserted=s.crate.upsert(track,source='dig',query=self.term,position=self.position)
                except ValueError:inserted=False
                self.added+=int(inserted);self.term_added+=int(inserted)
            self.position+=1
        else:
            # Nothing is selected yet: the results may still be loading, or
            # the list starts unselected. Step on and look again.
            self.empty+=1
        if self.empty>=self.EMPTY_READS or self.repeated>=2 or self.position>=self.MAX_ROWS:
            self.finish_term();return
        if self.examined%self.PUBLISH_EVERY==0:
            self.publish('digging',f'{self.added} recordings added to the crate.')
        s.catalog.advance(client, 1, send=s.send)
