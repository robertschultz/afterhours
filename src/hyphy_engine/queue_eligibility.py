"""Local omission of an explicitly restricted future recording, never a retry.

The crate and provider evidence stay intact. Only the queue's remaining exact
recordings survive, in the same order; later cue fitting still has to succeed.
"""
import copy

from hyphy_engine import copilot_commands, dj_settings, genre_redirect, genre_trajectory
from hyphy_engine.dj_bridge import BridgeError
from hyphy_engine.dj_discovery import credit
from hyphy_engine.recording_availability import PREVIEW_ONLY
from hyphy_engine.vdj_discovery import ordinary_tail_catalog_witness


class QueueEligibilityHeld(BridgeError):
    def __init__(self, failure):
        self.failure=copy.deepcopy(failure)
        super().__init__(failure['reason'])


def requires_distinct_artist_rotation(state):
    """An ongoing set started from one recording delegates its remaining selection."""
    startup = state.get('startup') or {}
    order = state.get('order') or ()
    started = state.get('startedAt')
    if (not state.get('rollingQueue') or not order or started is None
            or startup.get('playingAt') != started
            or startup.get('requestedIds') != [order[0]['id']]):
        return False
    from hyphy_engine.rolling_queue import timed_direction_limit

    limit = timed_direction_limit(state.get('agentDirection'), order)
    return not limit or limit.kind != 'artist'


def require_distinct_artist_additions(state, order, new_sources):
    """Validate newly planned handoffs while keeping the original and manual choices."""
    if not requires_distinct_artist_rotation(state):
        return
    current = state['order']
    kept_edges = {(left['id'], right['id']) for left, right in zip(current, current[1:])}
    sources = {**state['setlist'].get('sourceById', {}), **new_sources}
    pinned = set(state.get('setPins', ()))
    for outgoing, incoming in zip(order, order[1:]):
        edge = outgoing['id'], incoming['id']
        if edge in kept_edges or sources.get(incoming['id']) != 'planner' or incoming['id'] in pinned:
            continue
        outgoing_credits, incoming_credits = credit(outgoing.get('artist')), credit(incoming.get('artist'))
        if not outgoing_credits or not incoming_credits or not outgoing_credits.isdisjoint(incoming_credits):
            raise ValueError('Automatic continuation needs a different credited artist for the next track.')


def unprotected_automatic_choice(state, queued, track_id, *, keep_siblings=False):
    """Check that this automatic draft can be changed without losing an operator choice."""
    committed = {row['id'] for row in state.get('order', [])}
    retained = set(queued.get('protectedIds', ())) | set(state.get('setPins', ()))
    retained.update(state.get('setlist', {}).get('lockedIds', ()))
    sources = queued.get('sourceById', {})
    if (not track_id or track_id in committed or track_id in retained or sources.get(track_id) != 'planner'
            or track_id not in (queued.get('rollingTrackIds') or [queued.get('rollingTrackId')])
            or not any(track['id'] == track_id for track in queued.get('tracks', []))):
        return False
    if keep_siblings:
        retained.update(tid for tid, source in sources.items() if source == 'operator')
        if any(row['id'] not in committed and row['id'] in retained for row in queued['tracks']):
            return False
    return True


def automatic_scan_miss(state):
    """Return the exact uncommitted automatic recording with a confirmed preparation failure."""
    queued = state.get('queuedUpdate') or {}
    exact_miss = queued.get('durationMissId') or queued.get('metadataMissId') or queued.get('exactLoadMissId')
    miss = exact_miss or (not state.get('entryCadence') and queued.get('endMarkerMissId'))
    return _automatic_failure_choice(state, queued, miss, keep_siblings=bool(exact_miss))


def automatic_measured_fit_miss(state):
    """Return a measured rejection only when the entire draft can be reranked."""
    queued = state.get('queuedUpdate') or {}
    return _automatic_failure_choice(state, queued, queued.get('measuredFitMissId'), keep_siblings=True)


def _automatic_failure_choice(state, queued, miss, *, keep_siblings):
    copilot = state.get('copilot') or {}
    if (queued.get('status') != 'blocked' or state.get('resumeBlocked') or copilot.get('held')
            or copilot.get('mode') == 'off' or (copilot.get('command') or {}).get('status') == 'pending'):
        return None
    return miss if unprotected_automatic_choice(state, queued, miss, keep_siblings=keep_siblings) else None


def ordinary_tail_owner(state, folder):
    control = state['copilot']
    command = control.get('command') or {}
    plan = state.get('executionPlan') or {}
    order, index = state['order'], state['index']
    folder_id = (folder or {}).get('id')
    if (not folder_id or not state.get('startedAt') or not state.get('rollingQueue') or not state['active']
            or state['phase']!='playing' or state.get('resumeBlocked') or state.get('entryCadence')
            or state['mixStyle']!='phrase' or control.get('mode')!='leading' or control.get('held')
            or command.get('status')=='pending' or not state['setlist']['allowReorder']
            or dj_settings.lead(state) != 'all'
            or not plan.get('applied') or not order or index!=len(order)-1
            or genre_redirect.active(state) or genre_redirect.crate_only(state)
            or genre_trajectory.refill_target(state)):
        return None
    track_id = order[index]['id']
    selections = plan.get('selections') or ()
    cue = selections[index] if len(selections)>index else {}
    if cue.get('replayVerified') is not True or cue.get('trackId')!=track_id or not cue.get('id'):
        return None
    return (state['id'], state['startedAt'], folder_id, state.get('agentDirection'),
            dj_settings.selection_epoch(state), command.get('id'), command.get('status'), plan.get('id'),
            index, cue['id'], track_id)


def ordinary_tail_pair(state):
    try:
        outgoing, incoming = copilot_commands.playing_pair(state)
    except ValueError:
        return None
    if (outgoing.get('loaded') is not True or any(row.get('playing') is not False
            for row in state['telemetry']['decks'] if row['deck']!=outgoing['deck'])):
        return None
    return outgoing, incoming


def ordinary_tail_scope(state, folder):
    """Exact operator, plan and observed deck authority for a final-record retry."""
    owner = ordinary_tail_owner(state,folder)
    pair = ordinary_tail_pair(state) if owner else None
    return (*owner,pair[0]['deck']) if pair else None


def ordinary_metadata_occupancy(draft, state, folder):
    stamp = draft.get('ordinaryTailScope') or {}
    recording = draft.get('metadataRecheckId')
    if not recording or recording != stamp.get('trackId') or stamp.get('recordingChanged'):
        return None
    previous = tuple(stamp['scope'])
    if previous[:-1] != ordinary_tail_owner(state,folder):
        return None
    pair = ordinary_tail_pair(state)
    if not pair:
        return 'unverified'
    outgoing, incoming = pair
    if outgoing['deck'] != previous[-1]:
        return None
    if incoming.get('loaded') is not True or not incoming.get('id'):
        return 'unverified'
    return 'original' if incoming['id'] == recording else 'foreign'


def ordinary_tail_draft_authorized(draft, state, folder):
    stamp = draft.get('ordinaryTailScope')
    if not stamp:
        return True
    if stamp.get('recordingChanged') or draft.get('metadataOperatorCue'):
        return False
    recording = stamp['trackId']
    if draft.get('metadataRecheckId') == recording:
        if ordinary_metadata_occupancy(draft,state,folder) != 'original':
            return False
    elif tuple(stamp['scope']) != ordinary_tail_scope(state,folder):
        return False
    body = tuple(stamp.get('body') or ())
    current = next((row for row in state['candidates'] if row['id']==recording),None)
    if current is None or ordinary_tail_catalog_witness(current)!=body:
        return False
    slot = len(state['order'])
    return all(len(rows)>slot and rows[slot]['id']==recording and ordinary_tail_catalog_witness(rows[slot])==body
               for rows in (draft['tracks'],draft.get('partialTracks')) if rows is not None)


def preview_failure(availability, tracks, reason=None):
    """Bind only an exact current restriction, not a spare-deck guess."""
    for track in tracks:
        row=availability.blocked(track['id'])
        if row and row['code']==PREVIEW_ONLY and (reason is None or row['reason']==reason):
            return {'trackId':track['id'],'title':track.get('title','Recording'),
                    'code':PREVIEW_ONLY,'reason':row['reason']}
    return None


def preview_tail(availability, snapshot, tracks, protected=2):
    """Return an exact filtered tail or a constraint-bound held receipt.

    A generic source='operator' tag is provenance, not a must-play lock. Exact
    standing pins, fixed positions, the protected prefix, and reorder-off are
    authoritative. Unknown/temporary lookup or decode failures never qualify.
    """
    if not isinstance(tracks,list) or not 2<=len(tracks)<=12:
        raise ValueError('A continuation needs a bounded selected queue.')
    ids=[track['id'] for track in tracks]
    if len(set(ids))!=len(ids) or type(protected) is not int or not 0<=protected<=len(tracks):
        raise ValueError('The continuation queue or protected prefix changed.')
    skipped=[]
    for track in tracks:
        failure=preview_failure(availability,[track])
        if failure:skipped.append(failure)
    if not skipped:return None
    policy=snapshot.get('setlist') or {}
    locked=set(policy.get('lockedIds',[]));pinned=set(snapshot.get('setPins',[]))
    removed={row['trackId'] for row in skipped}
    kept=[track for track in tracks if track['id'] not in removed]
    retained=[track['id'] for track in kept]
    def hold(failure,detail):
        raise QueueEligibilityHeld({**failure,'reason':failure['reason']+' '+detail})
    for failure in skipped:
        tid=failure['trackId']
        if tid in ids[:protected]:hold(failure,'The current or prepared opening pair stays in place.')
        if tid in pinned:hold(failure,'This exact recording is pinned; its request remains held.')
        if tid in locked:hold(failure,'This recording is locked in the queue; its request remains held.')
    if (snapshot.get('copilot') or {}).get('mode')=='mix':
        hold(skipped[0],'Mixing-only control keeps the chosen queue; the exact request remains held.')
    if not policy.get('allowReorder',True):hold(skipped[0],'Queue reordering is off; the selected order stays in place.')
    if any(index>=len(retained) or retained[index]!=tid for index,tid in enumerate(ids) if tid in locked):
        hold(skipped[0],'Omitting it would move a locked queue position; the selected order stays in place.')
    if len(kept)<2:hold(skipped[0],'Fewer than two eligible recordings remain; the selected order stays in place.')
    targets=snapshot.get('tempoTargets')
    return {'tracks':copy.deepcopy(kept),'skipped':skipped,'requestedIds':ids,'retainedIds':retained,
            'tempoTargets':[copy.deepcopy(row) for row in targets if row['trackId'] in retained] if targets else targets}


def skipped_message(rows):
    names=', '.join(row['title'] for row in rows)
    return f'{names} {"is" if len(rows)==1 else "are"} preview-only. Continuing with the remaining selected recordings in order.'
