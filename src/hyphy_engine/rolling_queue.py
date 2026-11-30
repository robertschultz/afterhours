"""Append compatible recordings within the running set's native worker."""
import re

from hyphy_engine import dj_settings
from hyphy_engine.catalog import DiscoveryHints, NoDiscovery, recording_digest
from hyphy_engine.curation_feedback import playback_feedback_scope
from hyphy_engine.dj_bridge import BridgeError
from hyphy_engine.dj_discovery import DISCOVERY, HOUSE_STYLES, credit, normalized, rank_candidates, set_slot, style_for
from hyphy_engine.queue_eligibility import automatic_end_marker_miss
from hyphy_engine.queue_planning import finite, transition_cost
from hyphy_engine.vdj_discovery import TIMED_CATALOG_RESERVE_SECONDS, timed_catalog_scope, timed_refill_allowed
from hyphy_engine.vdj_session import song_identity


MAX_VERIFIED_REFERENCES = 128
BRACKETED_EDITION = re.compile(r'\(([^()]+)\)\s*$|\[([^\[\]]+)\]\s*$')
KNOWN_EDITION = re.compile(r'\b(?:original mix|extended (?:mix|remix|edit|version)|radio (?:edit|mix)|'
                           r'club (?:mix|remix|edit)|remastered(?: \d{4})?)$')
EDITION_TYPE = re.compile(r'\b(?:mix|remix|edit|version|dub|remaster|remastered)\b')
CHRISTIAN_GENRES = frozenset(('christian','christian gospel','christian and gospel','christian contemporary',
                              'contemporary christian','christian pop','ccm'))
UNSPECIFIED_GENRES = frozenset(('', 'other', 'unknown', 'music', 'dance', 'electronic', 'dance electronic',
                               'dance and electronic', 'various', 'uncategorized'))
DIRECTED_GENRES = frozenset((*HOUSE_STYLES, *CHRISTIAN_GENRES, 'gospel', 'disco', 'funk', 'soul',
                            'pop', 'hip hop', 'r and b', 'techno', 'trance', 'drum and bass', 'garage'))
GENRE_REDIRECT = re.compile(r'(?:(?:switch|shift|change|move|transition|go)(?: the set)? '
                            r'(?:from .{1,60}? )?(?:to|into)|genre|new direction) (.+)')


def work_credits(track):
    """Use a confirmed version suffix only to prevent automatic work repeats."""
    title, edition = song_identity(track)
    match = BRACKETED_EDITION.search(title)
    base = normalized(title[:match.start()]) if match else ''
    suffix = normalized(match[1] or match[2]) if base else ''
    variant = bool(suffix and (KNOWN_EDITION.search(suffix)
                              or (suffix == normalized(edition) and EDITION_TYPE.search(suffix))))
    name = base if variant else normalized(title)
    return {(name, artist) for artist in credit(track.get('artist')) if name}, variant


def work_history(order):
    all_works, known_editions = set(), set()
    for track in order:
        keys, variant = work_credits(track)
        all_works.update(keys)
        if variant:
            known_editions.update(keys)
    return all_works, known_editions


def repeats_work(track, history):
    keys, variant = work_credits(track)
    all_works, known_editions = history
    return bool(keys & (all_works if variant else known_editions))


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


def timed_style(state, tail):
    """Honor a recognized explicit genre, otherwise use a verified tail label."""
    direction = normalized(str(state.get('agentDirection') or '').replace('&', ' and '))
    redirect = GENRE_REDIRECT.fullmatch(direction)
    genre = redirect[1] if redirect else direction
    genre = re.sub(r'(?: (?:next|now|please|music))+$', '', genre)
    if genre in DIRECTED_GENRES:
        return timed_genre(genre)
    return '' if redirect else timed_genre(tail.get('genre'))


def timed_catalog_recording(track, folder, family, namespace):
    """Check exact current catalog metadata without claiming playable audio."""
    identity = track.get('engine') or {}
    digest = recording_digest(track['id'], namespace=namespace)
    genre = timed_genre(track.get('genre'))
    return bool(folder and family and digest and identity.get('selection_id') == digest
                and identity.get('folder_id') == folder
                and (genre == family or family == 'house' and genre in HOUSE_STYLES))


class RollingQueue:
    def __init__(self, discovery: DiscoveryHints | None = None):
        self.hyphy_curator = discovery if discovery is not None else NoDiscovery()
        self.searched = set()
        self.missed = set()
        self.live_matches = set()
        self.timed_scope = None
        self.missed_titles = set()
        self.measured_fit_scope = None
        self.measured_fit_misses = set()
        self.feedback_scope = None
        self.verified_references = {}

    def with_verified_references(self, state, catalog):
        scope = playback_feedback_scope(state)
        if scope != self.feedback_scope:
            self.feedback_scope = scope
            self.verified_references.clear()
        if catalog and getattr(catalog, 'feedback_scope', None) == scope:
            self.verified_references.update(catalog.resolved_references)
            while len(self.verified_references) > MAX_VERIFIED_REFERENCES:
                self.verified_references.pop(next(iter(self.verified_references)))
        return {**state, 'curatorRecordingLinks': tuple(self.verified_references.items())}

    def tick(self, session, slack):
        with session.lock:
            session.retire_stale_timed_revision()
            state = session.snapshot()
            if (not state.get('rollingQueue') or not state['active'] or state['phase'] != 'playing' or dj_settings.lead(state) != 'all'
                    or not state['setlist']['allowReorder'] or state['copilot'].get('held')):
                return
            if slack < 4 or session.cancel.is_set():
                return
            pending = state.get('queuedUpdate') or {}
            order = state['order']
            timed_set = bool(state.get('entryCadence'))
            if timed_set and not timed_refill_allowed(state):
                return
            fit_miss = pending.get('measuredFitMissId')
            if not timed_set and (fit_miss or self.measured_fit_misses):
                plan = state.get('executionPlan') or {}
                scope = (*playback_feedback_scope(state), state['index'], plan.get('id'), plan.get('targetBpm'),
                         (state.get('copilot') or {}).get('selectionEpoch'), order[-1]['id'] if order else None)
                if self.measured_fit_scope != scope:
                    self.measured_fit_scope = scope
                    self.measured_fit_misses.clear()
            miss = pending.get('catalogMissId')
            if timed_set:
                miss = miss or pending.get('analysisMissId') or fit_miss
            elif not miss:
                miss = automatic_end_marker_miss(state)
                if not miss and pending.get('sourceById', {}).get(fit_miss) == 'planner':
                    miss = fit_miss
            quarantined = session.quarantined_preparation_decks() if state.get('resumeBlocked') else ()
            if quarantined:
                # Keep an unresolved native Load off the retry path. A single
                # confirmed spare can be replaced by the other preparation deck.
                miss = (miss or pending.get('analysisMissId')) if len(quarantined) == 1 else None
            elif timed_set and state.get('resumeBlocked'):
                return
            attempted = pending.get('rollingTrackIds') or [pending.get('rollingTrackId')]
            if (miss and pending.get('status')=='blocked' and miss in attempted
                    and (not state.get('resumeBlocked') or quarantined) and not session.background_job):
                route_rejected = not timed_set and miss == fit_miss and not pending.get('catalogMissId')
                if route_rejected:
                    self.measured_fit_misses.add(miss)
                else:
                    self.missed.add(miss)
                if not route_rejected and (timed_set or quarantined):
                    rejected = next((t for t in pending.get('tracks', []) if t['id'] == miss), None)
                    if rejected:
                        self.missed_titles.add(song_identity(rejected)[0])
                session.update(queuedUpdate=None,rollingQueue={'status':'searching'})
                message = ('The next recording did not fit the measured transition. Checking another candidate.'
                           if route_rejected else 'The next candidate did not prepare. Looking for another recording.')
                session.event(message, 'queue')
                pending={}
            if pending.get('status') == 'blocked' and state['rollingQueue'].get('status') != 'held':
                session.update(rollingQueue={'status': 'held'})
            catalog = session.catalog_job
            if timed_set:
                scope = timed_catalog_scope(state,session.folder)
                if self.timed_scope != scope:
                    self.timed_scope = scope
                    self.live_matches.clear()
                    self.searched.clear()
                    self.verified_references.clear()
                if catalog and getattr(catalog,'timed_scope',None) not in (scope,None) and not catalog.done:
                    catalog.finish('The timed catalog request changed. The playing queue was kept.')
                if catalog and getattr(catalog,'timed_scope',None) == scope:
                    self.live_matches.update(catalog.seen)
            same_scope = not timed_set or getattr(catalog,'timed_scope',None) == scope
            state = self.with_verified_references(state, catalog if same_scope else None)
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
                    style = timed_style(state, staged[-1])
                    supply = sum(row['id'] in self.live_matches and row['id'] not in used
                                 and song_identity(row)[0] not in titles and not repeats_work(row, staged_work)
                                 and timed_catalog_recording(row,self.timed_scope[2],style,session.loader.namespace)
                                 for row in state['candidates'])
                    if supply < 2:
                        self.search(session, state, staged, style, timed_set, lookahead=True)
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
            operator_deferred = {row['id'] for row in deferred if row.get('queueSource') == 'operator'}
            unavailable = {row['trackId'] for row in state.get('recordingAvailability', [])}
            tail = order[-1]
            artists = [normalized(track.get('artist')) for track in order[-2:]]
            genre = normalized(tail.get('genre'))

            def score(candidate):
                candidate_artist = normalized(candidate.get('artist'))
                same_genre = bool(genre and genre == normalized(candidate.get('genre')))
                relationship = 0 if candidate_artist in artists else 1.5
                repetition = 2 if len(set(artists)) == 1 and candidate_artist in artists else 0
                return (transition_cost(tail, candidate, {}) + relationship + repetition
                        + (0 if same_genre else 2.5), candidate['id'])

            folder = ((session.folder if timed_set else state.get('catalogFolder')) or {}).get('id')
            candidates = [track for track in state['candidates']
                          if track['id'] not in unavailable and track['id'] not in ids and track['id'] not in self.missed
                          and track['id'] not in self.measured_fit_misses
                          and song_identity(track)[0] not in titles
                          and (track['id'] in operator_deferred or not repeats_work(track, used_work))
                          and finite(track.get('bpm')) and track['bpm'] > 0]
            style = timed_style(state,tail) if timed_set else discovery_style(state,order)
            if not timed_set and self.hyphy_curator.enabled and len(order) - state['index'] - 1 <= 2:
                self.hyphy_curator.hints(state, order, discovery_style(state, order), (),
                                     activity=session.event, searched=self.searched)
            if timed_set:
                eligible_ids = self.live_matches | deferred_ids
                candidates = [track for track in candidates if track['id'] in operator_deferred or (
                    track['id'] in eligible_ids
                    and timed_catalog_recording(track,folder,style,session.loader.namespace))]
                candidates, facts = rank_candidates(candidates, style, order[-5:], order[-5:], lambda track: (
                    0 if track['id'] in self.live_matches else 1,
                    transition_cost(tail, track, {}) + (0 if track.get('engineChecked') else 3)),
                    set_slot=set_slot(str(state.get('agentDirection') or '')))
            else:
                candidates = sorted(candidates, key=score)
            if deferred:
                ranked = {t['id']: t for t in candidates}
                requested = [ranked[t['id']] for t in deferred if t['id'] in ranked]
                candidates = requested + [t for t in candidates if t['id'] not in {row['id'] for row in requested}]
            picked = []
            # A short gap after preloading is enough to start a batch when
            # verified tracks cover the next two handoffs. The pool pauses
            # native analysis before the mix and resumes it in the next gap.
            upcoming = len(order) - state['index'] - 1
            batch_slack = 16 if upcoming >= 2 else 23
            batch = 2 if timed_set and upcoming > 0 and slack >= batch_slack else 1
            for track in candidates:
                if session.cancel.is_set():
                    return
                operator = track['id'] in operator_deferred
                if picked:
                    # Keep manual-only revisions distinct from autonomous failure recovery.
                    if operator != (picked[0]['id'] in operator_deferred):
                        break
                    if not operator and repeats_work(track, work_history(picked)):
                        continue
                try:
                    session.revise_queue(ids + [t['id'] for t in picked] + [track['id']],
                                         reason=f"Continuing the set with {', '.join(t['title'] for t in picked+[track])}.",
                                         source='operator' if operator else 'planner')
                except (ValueError, BridgeError):
                    continue
                picked.append(track)
                if len(picked) >= batch:
                    break
            if picked:
                selected = [t['id'] for t in picked]
                queued = session.state['queuedUpdate']
                if selected[0] not in operator_deferred:
                    queued['rollingTrackId'] = selected[0]
                    if len(selected) > 1:
                        queued['rollingTrackIds'] = selected
                    if timed_set:
                        queued['timedScope'] = self.timed_scope
                if deferred:
                    session.update(timedContinuation=[t for t in deferred if t['id'] not in selected])
                if timed_set:
                    for track in picked:
                        session.event(f"Selected {track['title']} for a measured queue slot.", 'queue',
                                      trackId=track['id'], currentCatalogMatch=track['id'] in self.live_matches,
                                      musicEvidence=facts[track['id']])
                session.update(rollingQueue={'status': 'preparing', 'next': picked[0]['title']})
                return

            if session.catalog_job and not session.catalog_job.done:
                return
            if slack < (9 if quick else TIMED_CATALOG_RESERVE_SECONDS):
                return
            if not self.search(session, state, order, style, timed_set) and state['rollingQueue'].get('status') != 'held':
                session.update(rollingQueue={'status':'held',**({'reason':'no-verified-style-or-catalog'}
                               if timed_set and (not style or not folder) else {})})

    def search(self, session, state, order, style, timed_set, *, lookahead=False):
        tail = order[-1]
        scope = timed_catalog_scope(state,session.folder) if timed_set else None
        if timed_set and (not style or not scope[1] or not scope[2]):
            return False
        terms = [str(track.get('artist') or '').strip() for track in reversed(order[-3:])]
        leads = self.hyphy_curator.hints(state, order, style if timed_set else discovery_style(state, order), (),
                                     activity=session.event, searched=self.searched)
        identified = {f"{lead['artist']} {lead['title']}": lead for lead in leads}
        if timed_set:
            suggestions = DISCOVERY.hints(style, order, searched=self.searched) if style in HOUSE_STYLES else []
            terms = [f"{row['artist']} {row['title']}" for row in suggestions] + terms
            terms += [str(track.get('label') or '').strip() for track in reversed(order[-5:])]
            if style == 'house' and not style_for(state.get('agentDirection')):
                for related in ('deep house', 'tech house'):
                    terms += [f"{row['artist']} {row['title']}"
                              for row in DISCOVERY.hints(related, order, searched=self.searched)]
            if style != timed_genre(tail.get('genre')):
                terms = [style]
            else:
                terms += [str(tail.get('genre') or style).strip(), style]
        for term in (*identified, *terms):
            key = normalized(term)
            if not key or key in self.searched or len(term) > 95 or ';' in term:
                continue
            self.searched.add(key)
            target = state.get('quickTargetBpm') or tail['bpm']
            try:
                session.discover_more(term, bpm_min=max(40, target * .90), bpm_max=min(300, target * 1.11))
            except (ValueError, BridgeError):
                continue
            job = session.catalog_job
            job.rolling = True
            if lead := identified.get(term):
                linked = session.catalog.linked_reference(lead)
                job.feedback_scope = playback_feedback_scope(state)
                job.set_rolling_seed(lead['artist'], lead['title'], version=lead.get('version'),
                                     exact_credits=True, linked_provider_reference=linked,
                                     public_reference=lead.get('public_reference'))
            if timed_set:
                def authorize():
                    with session.lock:
                        current = session.state
                        if timed_catalog_scope(current,session.folder) != scope or not timed_refill_allowed(current):
                            raise BridgeError('The timed catalog request changed. The playing queue was kept.')

                job.authorize = authorize
                job.timed_scope = scope
                job.rolling_accepts = lambda row: timed_catalog_recording(row,scope[2],style,session.loader.namespace)
                job.reuse_matches = True
                job.target = job.quota = 4
                job.max_rows = 12
                job.seconds = 18
            if not lookahead:
                session.update(rollingQueue={'status': 'searching', 'term': term})
            return True
        return False
