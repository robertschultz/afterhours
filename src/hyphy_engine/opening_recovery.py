"""Recover an uncommitted opening tempo route while the exact opener plays."""

import math
import time

from hyphy_engine import dj_settings
from hyphy_engine.audio_analysis import exceeds_scan_duration
from hyphy_engine.catalog import recording_digest
from hyphy_engine.dj_discovery import credit, credited_names, normalized
from hyphy_engine.playback import PlaybackError as BridgeError


REPLAN_LEAD_SECONDS = 28
MAX_RECOVERY_SEARCH_SECONDS = 18
GOSPEL_GENRES = frozenset(('christian','christian and gospel','christian gospel','contemporary christian',
                          'christian contemporary','christian pop','ccm'))
NON_SPECIFIC_GENRES = frozenset(('', 'other', 'unknown', 'music', 'dance', 'electronic'))


class OpeningRecoveryHeld(BridgeError):
    """An operator or policy still owns the uncommitted queue."""


def genre_family(track):
    value = normalized(str(track.get('genre') or '').replace('&',' and '))
    return 'christian and gospel' if value in GOSPEL_GENRES else value


def explicit_rotation_limit(direction):
    from hyphy_engine.rolling_queue import EXPLICIT_ROTATION_LIMIT

    return bool(EXPLICIT_ROTATION_LIMIT.search(normalized(direction)))


def automatic_successor(state, second):
    policy = state['setlist']
    return (bool(state.get('rollingQueue')) and not state.get('entryCadence') and not state.get('tempoTargets')
            and state.get('mixStyle') == 'phrase' and dj_settings.lead(state) == 'all'
            and policy['allowReorder'] and not policy['lockedIds'] and second['id'] not in state.get('setPins',())
            and policy['sourceById'].get(second['id']) == 'planner')


def provisional_direction(session, state, order):
    """Return the recovery genre and whether the proposed successor already conflicts."""
    from hyphy_engine.rolling_queue import ordinary_affinity, requested_genre, DIRECTED_GENRES, artist_matches
    from hyphy_engine.hyphy_curator_refill import RelatedArtist

    first, second = order[:2]
    if not automatic_successor(state, second):
        return None, False
    genre, redirect = requested_genre(state)
    requested = genre if redirect or genre in DIRECTED_GENRES else None
    style = requested or first.get('genre')
    if not style or ordinary_affinity(second,style,(first,),()):
        return requested, False
    lookup = getattr(session.discovery, 'related_artists', None)
    relations = [edge for edge in lookup((first,)) if isinstance(edge,RelatedArtist) and edge.public_seed_id()
                 and artist_matches(first,edge.anchor)] if callable(lookup) else ()
    if ordinary_affinity(second,style,(first,),relations):
        return requested, False
    return style, True


def prefer_distinct_successor(session, state, order, direction, target, ready_id):
    """Find the already-loaded automatic pick if it separates shared opening credits."""
    from hyphy_engine.rolling_queue import ordinary_affinity
    from hyphy_engine.track_metadata import repeats_work, work_history

    opener, next_track = order[:2]
    if (not automatic_successor(state, next_track) or state.get('genreTrajectory')
            or explicit_rotation_limit(state.get('agentDirection'))):
        return None
    names = credit(opener.get('artist'))
    if not names & credit(next_track.get('artist')):
        return None
    family = genre_family({'genre': direction}) if direction else genre_family(opener)
    if family in NON_SPECIFIC_GENRES:
        return None
    limit = state['maxTempoShift'] / 100
    history = work_history([opener])
    for candidate in order[2:]:
        if not automatic_successor(state, candidate):
            break  # The earlier manual or pinned pick keeps its place.
        if candidate['id'] != ready_id:
            continue
        candidate_names = credit(candidate.get('artist'))
        if (not candidate_names or candidate_names & names or genre_family(candidate) != family
                or not ordinary_affinity(candidate, direction or opener.get('genre'), (opener,), ())
                or repeats_work(candidate, history) or exceeds_scan_duration(candidate)
                or session.availability.blocked(candidate['id'])
                or not target / (1 + limit) <= candidate['bpm'] <= target / (1 - limit)):
            continue
        try:
            session.require_recording_identity(candidate)
        except BridgeError:
            continue
        return candidate
    return None


def require_authority(session, snapshot, startup, committed_ids, rejected_ids, successor_id=None, *, isolated_spare=None):
    """Only the original automatic owner may omit its uncommitted next track."""
    session.check()
    with session.lock:
        state = session.state
        current = state.get('startup') or {}
        policy = state['setlist']
        copilot = state['copilot']
        cleanup_blocked = (state.get('resumeBlocked')
                           and (isolated_spare is None or session.quarantined_preparation_decks() != (isolated_spare,)))
        if (state['id']!=snapshot['id'] or not state['active'] or state['phase']!='playing'
                or state['index']!=0 or state.get('startedAt')!=startup['playingAt']
                or current.get('id')!=startup['id'] or state.get('queuedUpdate')
                or cleanup_blocked or not state.get('rollingQueue') or state['mixStyle']!='phrase'
                or dj_settings.lead(snapshot)!='all' or dj_settings.lead(state)!='all'
                or copilot.get('held') or (copilot.get('command') or {}).get('status')=='pending'
                or dj_settings.selection_epoch(state)!=dj_settings.selection_epoch(snapshot)
                or state.get('agentDirection')!=snapshot.get('agentDirection')
                or snapshot.get('tempoTargets') or state.get('tempoTargets')
                or not policy['allowReorder'] or policy['lockedIds']
                or [row['id'] for row in state['order']]!=committed_ids):
            raise OpeningRecoveryHeld('The opening queue or its authority changed. The current track keeps playing.')
        pinned = set(state.get('setPins',()))
        sources = policy['sourceById']
        if any(tid in pinned or (tid in committed_ids and sources.get(tid)!='planner') for tid in rejected_ids):
            raise OpeningRecoveryHeld('The successor is pinned or operator-selected. Its queue position is preserved.')
        if successor_id is not None:
            prior = committed_ids[1:committed_ids.index(successor_id)] if successor_id in committed_ids else committed_ids[1:]
            if any(tid not in rejected_ids and (tid in pinned or sources.get(tid)=='operator') for tid in prior):
                raise OpeningRecoveryHeld('An earlier pinned or operator-selected recording keeps its position.')


def successor(session, client, snapshot, startup, committed_ids, order, rejected, measured, observe, searched, *,
              isolated_spare=None, direction=None):
    """Prefer retained candidates, then search the active native catalog within verified runway."""
    from hyphy_engine.track_metadata import repeats_work, work_history
    from hyphy_engine.vdj_session import song_identity

    opener = order[0]
    family = genre_family({'genre':direction}) if direction else genre_family(opener)
    namespace = session.loader.namespace
    if family in NON_SPECIFIC_GENRES or not recording_digest(opener['id'],namespace=namespace):
        return None
    history = work_history([opener])
    scheduled_works = work_history(row for row in order if row['id'] not in rejected)
    scheduled_titles = {song_identity(row)[0] for row in order if row['id'] not in rejected}
    eligible_cues = [cue['exitBeat'] for cue in measured.get('cueCandidates',())
                     if cue.get('replayVerified') is True and cue.get('maxBlendBeats',0)>=8]
    if not eligible_cues:
        return None

    def authority():
        require_authority(session,snapshot,startup,committed_ids,rejected,isolated_spare=isolated_spare)

    def runway():
        authority()
        current, physical = observe()
        return min(physical,(max(eligible_cues)-current['beatPosition'])*60/current['bpm']) - REPLAN_LEAD_SECONDS

    limit = snapshot.get('maxTempoShift',8)/100
    target = startup['targetBpm']
    low, high = target/(1+limit), target/(1-limit)

    def eligible(row):
        identifier, bpm = row['id'], row.get('bpm')
        if (identifier==opener['id'] or identifier in rejected or session.availability.blocked(identifier)
                or not recording_digest(identifier,namespace=namespace) or genre_family(row)!=family
                or repeats_work(row,history) or exceeds_scan_duration(row)
                or type(bpm) not in (int,float) or not math.isfinite(bpm)
                or not low-1e-6<=bpm<=high+1e-6):
            return False
        if direction:
            from hyphy_engine.rolling_queue import ordinary_affinity
            if not ordinary_affinity(row,direction,(opener,),()):
                return False
        try:
            session.require_recording_identity(row)
        except BridgeError:
            return False
        return True

    def eligible_discovery(row):
        return (eligible(row) and song_identity(row)[0] not in scheduled_titles
                and not repeats_work(row,scheduled_works))

    bound = runway()
    if bound <= 0:
        return None
    state = session.snapshot()
    policy = state['setlist']['sourceById']
    selected = {row['id'] for row in order}
    for row in order[1:]:
        if eligible(row):
            return row
        if row['id'] not in rejected and (policy.get(row['id'])=='operator' or row['id'] in state.get('setPins',())):
            return None  # Never pass an explicit future selection.
    for row in state['candidates']:
        if row['id'] not in selected and eligible_discovery(row):
            return row

    if (bound < 9 or not (state.get('catalogFolder') or {}).get('id') or
            (session.catalog_job and not session.catalog_job.done)):
        return None
    deadline = time.monotonic() + min(MAX_RECOVERY_SEARCH_SECONDS,bound)
    artists = credited_names(opener.get('artist'))
    terms = ((next(iter(artists.values()),''),frozenset(artists)),
             (str(direction or opener.get('genre') or '').strip(),frozenset()))
    for term, expected_credits in terms:
        key = normalized(term)
        if not key or key in searched or len(term)>95 or ';' in term or time.monotonic()>=deadline or runway()<9:
            continue
        try:
            session.discover_more(term,bpm_min=max(40,low),bpm_max=min(300,high),authorize=authority)
        except (BridgeError,ValueError):
            continue
        searched.add(key)
        job = session.catalog_job
        job.rolling = True
        job.reuse_matches = True
        job.target = job.quota = 4
        job.max_rows = 8
        job.seconds = 8
        try:
            while not job.done and time.monotonic()<deadline:
                available = runway()
                if available < 9:
                    break
                session.service_catalog(client, available)
                current = session.snapshot()
                for row in current['candidates']:
                    if (row['id'] in job.seen and eligible_discovery(row)
                            and (not expected_credits or credit(row.get('artist')) & expected_credits)):
                        return row
                session.sleep(.12)
        finally:
            if not job.done:
                job.finish('Opening successor search ended. Previously found records were kept.')
    return None
