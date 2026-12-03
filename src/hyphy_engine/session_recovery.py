"""Metadata-only queue checkpoints. Recovery never restores transport or budgets."""
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import threading
import uuid
from hyphy_engine.catalog import recording_digest
from hyphy_engine.dj_bridge import BridgeError
from hyphy_engine.background_analysis import merge_cleanup_pending
from hyphy_engine.playback_requests import solo_opening_held, solo_play_unverified
from hyphy_engine.record_crate import WORKING_LIMIT

FIELDS=('candidates','order','setlist','secondsPerTrack','excerptBars','maxTempoShift',
        'mixStyle','quickBlendSeconds','tempoTargets','query','artistFilter','genreFilter','bpmMin','bpmMax',
        'analysis','aiReview','resumeBlocked','cleanupPending','recoveryHistory','recoveryRemainder',
        'recoveryHistoryTruncated')
VERSION = 2
MAX_BYTES = 2_000_000
MAX_REMAINING = 12
LEGACY_HISTORY_ROWS = 256
# At the shortest supported 15-second cadence, three hours need 720 rows.
AUDIT_HISTORY_ROWS = 1024
SINGLE_RECOVERY_MESSAGE = ('The final remaining recording is retained in Catalog. '
                           'Add another recording to prepare a new queue. Playback remains off.')
SOLO_OPENING_CLEANUP = {'resumeBlocked':True,'cleanupPending':{'soloOpening':True}}
LANDED_EQ_CLEANUP = {'resumeBlocked':True,'cleanupPending':{'landedEqScratch':True}}


def _operator_draft(session, state, committed):
    """Select a pending operator choice only while its reserved prefix still holds."""
    draft = state.get('queuedUpdate') or {}
    if (draft.get('source') != 'operator' or draft.get('status') not in ('needs-analysis', 'analyzing', 'ready')
            or not draft.get('tracks') or not session.queue_revision_authorized(draft)):
        return {}
    reserved = draft.get('protectedIds')
    if not isinstance(reserved, list) or len(reserved)>len(committed):
        return {}
    index = state.get('index', -1)
    protected = max(len(reserved), min(len(committed), max(0, index)+2))
    current = [track['id'] for track in committed[:protected]]
    proposed = [track['id'] for track in draft['tracks'][:protected]]
    if reserved != current[:len(reserved)] or proposed != current:
        return {}
    return draft


def recovery_state(session):
    # Copy only recovery metadata while holding the state lock. Live telemetry,
    # waveform samples, command receipts and running workers are never saved.
    with session.lock:
        state = session.state
        catalog = state.get('candidates', [])
        if not catalog:
            return None
        current_order = state.get('order', [])
        pending = _operator_draft(session, state, current_order)
        order = pending.get('tracks') or current_order
        index = state.get('index', -1)
        compact_queue = len(order) > MAX_REMAINING or (bool(state.get('recoveryHistory')) and index > 0)
        fields = [key for key in FIELDS if key in state and key not in ('order', 'candidates')]
        if compact_queue:
            fields = [key for key in fields if key not in ('analysis', 'aiReview')]
        saved = {key: copy.deepcopy(state[key]) for key in fields}
        saved['catalogFolder'] = copy.deepcopy(session.folder)
        if pending.get('tracks'):
            # Keep even an unprepared operator choice. Never revive its worker.
            saved.update(analysis=None, aiReview=None, tempoTargets=copy.deepcopy(pending.get('tempoTargets')))
            saved['setlist']['sourceById'].update(pending.get('sourceById', {}))
        ids = [track['id'] for track in order]
        selected = set(ids)
        saved['setlist']['sourceById'] = {key: value for key, value in saved['setlist']['sourceById'].items()
                                          if key in selected}
        if compact_queue:
            _compact_window(saved, order, ids, current_order, index, catalog, session.loader.namespace)
        else:
            saved.update(order=copy.deepcopy(order), candidates=copy.deepcopy(catalog))
    saved['recordingAvailability'] = session.availability.snapshot()
    return saved


def _audit_tracks(rows, *, limit=AUDIT_HISTORY_ROWS, namespace=None):
    if (not isinstance(rows,list) or len(rows)>limit or
            any(not isinstance(t,dict) or set(t)!={'id','title','artist'} or
                recording_digest(t['id'], namespace=namespace) is None or
                not isinstance(t['title'],str) or not t['title'].strip() or not isinstance(t['artist'],str)
                for t in rows) or len({t['id'] for t in rows})!=len(rows)):
        raise ValueError('Saved recovery history is invalid.')
    return copy.deepcopy(rows)


def _audit_reference(track):
    return {'id':track['id'], 'title':track.get('title'), 'artist':track.get('artist')}


def _compact_window(saved, order, ids, current_order, index, catalog, namespace):
    """Save exact selected recordings and a separate non-playable audit history."""
    if (type(index) is not int or not 0<index<len(ids) or
            not 1<=len(ids)-index<=MAX_REMAINING or ids[:index]!=[t['id'] for t in current_order[:index]]):
        raise ValueError('The long queue has no valid heard-history boundary.')
    catalog_ids = [track['id'] for track in catalog]
    available = set(catalog_ids)
    queue_ids = set(ids)
    if len(available) != len(catalog_ids) or len(queue_ids) != len(ids) or not queue_ids <= available:
        raise ValueError('Saved long queue history does not match its exact order.')

    remaining_ids = ids[index:]
    keep = set(remaining_ids)
    old = _audit_tracks(saved.get('recoveryHistory', []), namespace=namespace)
    history = {row['id']: row for row in old if row['id'] not in keep}
    for track in order[max(0, index-AUDIT_HISTORY_ROWS):index]:
        history.pop(track['id'], None)
        history[track['id']] = _audit_reference(track)
    retained = _audit_tracks(list(history.values())[-AUDIT_HISTORY_ROWS:], namespace=namespace)

    saved.update(candidates=copy.deepcopy(_working_catalog(catalog, queue_ids, keep, ids[index-1])),
                 order=copy.deepcopy(order[index:]), analysis=None, aiReview=None,
                 recoveryHistory=retained, recoveryRemainder=[],
                 recoveryHistoryTruncated=(saved.get('recoveryHistoryTruncated') is True
                                           or max(index, len(history))>AUDIT_HISTORY_ROWS),
                 recoveryWindow={'remainingIds':remaining_ids, 'heardCount':len(retained)})
    _project_window_preferences(saved, queue_ids, set(remaining_ids))


def _working_catalog(catalog, queue_ids, remaining, fallback):
    # Keep exact remaining tracks first, then the latest other catalog finds.
    extras = [track['id'] for track in catalog if track['id'] not in queue_ids]
    keep = remaining.union(extras[-(WORKING_LIMIT-len(remaining)):])
    if len(keep) < 2:
        keep.add(fallback)
    return [track for track in catalog if track['id'] in keep]


def _restore_window(saved, version, session):
    """Retain heard identities for audit, never restore a running index/grant."""
    saved = copy.deepcopy(saved)
    namespace = session.loader.namespace
    if 'recoveryHistoryTruncated' in saved and type(saved['recoveryHistoryTruncated']) is not bool:
        raise ValueError('The recovery history retention marker is invalid.')
    history = _audit_tracks(saved.get('recoveryHistory', []),
                            limit=LEGACY_HISTORY_ROWS if version==1 else AUDIT_HISTORY_ROWS,
                            namespace=namespace if version==VERSION else None)
    remainder = _audit_tracks(saved.get('recoveryRemainder', []), limit=1,
                              namespace=namespace if version==VERSION else None)
    window = saved.get('recoveryWindow')
    if window is None:
        order = saved.get('order')
        if isinstance(order, list) and len(order) == 1:
            track = order[0]
            candidates = saved.get('candidates')
            if (not isinstance(track, dict) or recording_digest(track.get('id'), namespace=namespace) is None
                    or not isinstance(candidates, list)):
                raise ValueError('The saved single recording is invalid.')
            selected = next((row for row in candidates if isinstance(row, dict) and row.get('id') == track['id']), None)
            if selected is None:
                raise ValueError('The saved single recording is missing from the catalog.')
            saved.setdefault('setlist', {'allowReorder': True, 'lockedIds': [], 'sourceById': {}})
            return _restore_tail(saved, [selected], history, {selected['id']})
        # A new selected queue supersedes the old final-single recovery note.
        if saved.get('order'):
            remainder = []
        elif version == VERSION and remainder:
            catalog = saved.get('candidates')
            if not isinstance(catalog, list) or not any(isinstance(row, dict) and row.get('id')==remainder[0]['id']
                                                        for row in catalog):
                raise ValueError('The final recovery recording is missing from the saved catalog.')
        return saved,history,remainder,False
    if version == VERSION:
        return _restore_compact_window(saved, window, history, remainder)
    order=saved.get('order')
    if (not isinstance(window,dict) or set(window)!={'heardIds','remainingIds'} or
            not isinstance(order,list) or not MAX_REMAINING<len(order)<=LEGACY_HISTORY_ROWS+MAX_REMAINING or
            not isinstance(window['heardIds'],list) or not 1<=len(window['heardIds'])<=LEGACY_HISTORY_ROWS or
            not isinstance(window['remainingIds'],list) or not 1<=len(window['remainingIds'])<=MAX_REMAINING or
            any(not isinstance(t,dict) or not isinstance(t.get('id'),str) for t in order)):
        raise ValueError('Saved long queue history is invalid.')
    ids=[t['id'] for t in order]
    catalog=saved.get('candidates')
    if not isinstance(catalog,list) or any(not isinstance(t,dict) or not isinstance(t.get('id'),str) for t in catalog):
        raise ValueError('Saved long queue catalog is invalid.')
    catalog_ids={t['id'] for t in catalog}
    if window['heardIds']+window['remainingIds']!=ids or len(set(ids))!=len(ids) or any(tid not in catalog_ids for tid in ids):
        raise ValueError('Saved long queue history does not match its exact order.')
    offset=len(window['heardIds'])
    history=_audit_tracks([_audit_reference(t) for t in order[:offset]], limit=LEGACY_HISTORY_ROWS,
                          namespace=namespace)
    if len(catalog)>100:
        # Version 1 could write a catalog containing every heard track, past
        # the ordinary restore limit. Check all of it before dropping history.
        if len(catalog)>LEGACY_HISTORY_ROWS+WORKING_LIMIT:
            raise ValueError('Saved long queue catalog is invalid.')
        _, folders = session._restore_catalog_bindings(catalog)
        if saved.get('catalogFolder') is None and len(folders)!=1:
            raise ValueError('A saved multi-catalog crate needs a current catalog folder binding.')
        saved['candidates'] = _working_catalog(catalog, set(ids), set(ids[offset:]), ids[offset-1])
    return _restore_tail(saved, order[offset:], history, set(ids))


def _restore_compact_window(saved, window, history, remainder):
    if (not isinstance(window,dict) or set(window)!={'remainingIds','heardCount'} or
            type(window['heardCount']) is not int or window['heardCount']!=len(history) or not history or remainder or
            not isinstance(window['remainingIds'],list) or not 1<=len(window['remainingIds'])<=MAX_REMAINING):
        raise ValueError('Saved long queue history is invalid.')
    order = saved.get('order')
    catalog = saved.get('candidates')
    if (not isinstance(order,list) or not 1<=len(order)<=MAX_REMAINING or
            not isinstance(catalog,list) or not 2<=len(catalog)<=WORKING_LIMIT or
            any(not isinstance(t,dict) or not isinstance(t.get('id'),str) for t in (*order, *catalog))):
        raise ValueError('Saved long queue catalog is invalid.')
    ids = [track['id'] for track in order]
    remaining = set(ids)
    heard = {track['id'] for track in history}
    if (window['remainingIds']!=ids or len(remaining)!=len(ids) or remaining & heard or
            not remaining <= {track['id'] for track in catalog} or saved.get('analysis') is not None or
            saved.get('aiReview') is not None):
        raise ValueError('Saved long queue history does not match its exact order.')
    return _restore_tail(saved, order, history, remaining)


def _restore_tail(saved, tail, history, ids):
    # One last recording stays in Catalog with a receipt. No substitute is
    # selected to make a pair.
    remainder = _audit_tracks([_audit_reference(tail[0])], limit=1) if len(tail)==1 else []
    saved.update(order=tail if len(tail)>=2 else [], analysis=None, aiReview=None)
    _project_window_preferences(saved, ids, {t['id'] for t in saved['order']})
    return saved,history,remainder,True


def _compact_explicit_snapshot(session, state, order):
    """Project a paused runtime snapshot onto the durable recovery window."""
    if state.get('active') is not False or state.get('phase') != 'stopped':
        raise ValueError('A long saved set must have a confirmed stopped boundary.')
    if 'recoveryHistoryTruncated' in state and type(state['recoveryHistoryTruncated']) is not bool:
        raise ValueError('The recovery history retention marker is invalid.')
    catalog = state.get('candidates')
    if (not isinstance(catalog, list) or
            any(not isinstance(row, dict) or not isinstance(row.get('id'), str)
                for rows in (order, catalog) for row in rows)):
        raise ValueError('Saved long queue catalog or order is invalid.')
    ids = [row['id'] for row in order]
    namespace = session.loader.namespace
    excluded = {'order', 'candidates', 'analysis', 'aiReview'}
    compacted = {key: copy.deepcopy(state[key])
                 for key in (*FIELDS, 'catalogFolder', 'recordingAvailability')
                 if key in state and key not in excluded}
    compacted.setdefault('setlist', {'allowReorder': True, 'lockedIds': [], 'sourceById': {}})
    _compact_window(compacted, order, ids, order, state.get('index'), catalog, namespace)
    # Verify even catalog rows that are removed from the playable window.
    _, folders = session._restore_catalog_bindings(catalog)
    if compacted.get('catalogFolder') is None and len(folders) != 1:
        raise ValueError('A saved multi-catalog crate needs a current catalog folder binding.')
    return compacted


def _window_message(order, remainder):
    if remainder:
        return SINGLE_RECOVERY_MESSAGE
    return (f'The remaining {len(order)} records are restored, paused and awaiting fresh preparation. '
            'Earlier played records are retained in recovery history.')


def restore_explicit_set(session, saved):
    """Recover a manually supplied snapshot or an archive's final set without playback."""
    state = saved.get('final', saved) if isinstance(saved, dict) else None
    order = state.get('order') if isinstance(state, dict) else None
    if not isinstance(order, list):
        return session.restore(saved)
    if len(order) > MAX_REMAINING and state.get('recoveryWindow') is None:
        state = _compact_explicit_snapshot(session, state, order)
    if len(order) != 1 and state.get('recoveryWindow') is None:
        if not _restore_paused_order(session, state):
            session.update(message='The saved queue is restored. Its previous mix analysis needs refreshing.')
        return session.snapshot()
    projected, history, remainder, _ = _restore_window(state, VERSION, session)
    session.restore(projected)
    session.update(recoveryHistory=history, recoveryRemainder=remainder,
                   recoveryHistoryTruncated=projected.get('recoveryHistoryTruncated', False),
                   message=_window_message(projected['order'], remainder))
    return session.snapshot()


def _restore_paused_order(session, state):
    try:
        session.restore(state)
    except (ValueError, OSError, BridgeError):
        if not state.get('analysis') and not state.get('aiReview'):
            raise
        session.restore({**state, 'analysis':None, 'aiReview':None})
        return False
    return True


def _project_window_preferences(saved, ids, kept):
    policy=saved.get('setlist')
    if not isinstance(policy,dict):raise ValueError('Saved setlist preferences are invalid.')
    if (type(policy.get('allowReorder')) is not bool or not isinstance(policy.get('lockedIds'),list) or
            any(not isinstance(tid,str) for tid in policy['lockedIds']) or len(set(policy['lockedIds']))!=len(policy['lockedIds']) or
            not isinstance(policy.get('sourceById'),dict)):
        raise ValueError('Saved setlist preferences are invalid.')
    # Validate the full policy before projecting its heard prefix away.
    if any(tid not in ids for tid in policy['lockedIds']) or any(tid not in ids or value not in ('planner','operator') for tid,value in policy['sourceById'].items()):
        raise ValueError('Saved setlist preferences are invalid.')
    policy['lockedIds']=[tid for tid in policy['lockedIds'] if tid in kept]
    policy['sourceById']={tid:value for tid,value in policy['sourceById'].items() if tid in kept}
    targets=saved.get('tempoTargets')
    if targets is not None:
        if (not isinstance(targets,list) or any(not isinstance(row,dict) or set(row)!={'trackId','bpm'} or
                not isinstance(row.get('trackId'),str) or row['trackId'] not in ids or type(row.get('bpm')) not in (int,float) or
                not math.isfinite(row['bpm']) or not 40<=row['bpm']<=300 for row in targets) or
                len({row['trackId'] for row in targets})!=len(targets)):
            raise ValueError('Saved tempo targets are invalid.')
        saved['tempoTargets']=[row for row in targets if row['trackId'] in kept] or None


def _restore_cleanup_metadata(session, saved):
    """Restore an unresolved ownership latch, never a worker or engine command."""
    if not isinstance(saved,dict) or saved.get('resumeBlocked') is not True:return
    with session.lock:
        sources=[saved]
        if session.state.get('resumeBlocked'):
            sources.append(session.state)
        # Restored descriptors are evidence only. Explicit Stop revalidates
        # their exact native identity/isolation before any bounded cleanup.
        session.update(resumeBlocked=True,cleanupPending=merge_cleanup_pending(
            *(source.get('cleanupPending') for source in sources)))


def _without_guard_projection(saved,key):
    if not isinstance(saved,dict) or not isinstance(saved.get('cleanupPending'),dict):
        return saved
    if saved['cleanupPending'].get(key) is not True:
        return saved
    pending = merge_cleanup_pending(saved['cleanupPending'])
    pending.pop(key)
    blocked = any(pending.values())
    return {**saved,'resumeBlocked':blocked,'cleanupPending':pending if blocked else None}


class SessionRecovery:
    def __init__(self,path):
        self.path=Path(path);self.digest=None;self.cancel=threading.Event();self.thread=None
        self.last_error=None
        self.solo_opening_path=self.path.with_name(self.path.name+'.solo-opening')
        self.landed_eq_path=self.path.with_name(self.path.name+'.landed-eq')

    def _sync_directory(self):
        directory=os.open(self.path.parent,os.O_RDONLY)
        try:os.fsync(directory)
        finally:os.close(directory)

    def arm_solo_opening(self):
        """Persist a metadata-only hold before any guarded opening Play."""
        self._arm_marker(self.solo_opening_path,b'{"soloOpening":true}\n')

    def arm_landed_eq(self):
        """Persist only the need to revoke the fixed EQ scratch slots."""
        self._arm_marker(self.landed_eq_path,b'{"landedEqScratch":true}\n')

    def _arm_marker(self,path,body):
        path.parent.mkdir(parents=True,exist_ok=True)
        fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,'wb') as mark:
            mark.write(body)
            mark.flush()
            os.fsync(mark.fileno())
        self._sync_directory()

    def clear_solo_opening(self):
        self._clear_marker(self.solo_opening_path)

    def clear_landed_eq(self):
        self._clear_marker(self.landed_eq_path)

    def _clear_marker(self,path):
        if path.is_symlink():
            raise ValueError('The native guard checkpoint must be a regular local file.')
        if path.exists():
            path.unlink()
            self._sync_directory()

    def restore_solo_opening(self,session):
        session.solo_opening_recovery=self
        path=self.solo_opening_path
        if path.exists() or path.is_symlink():
            # An interrupted marker write still requires verification. No
            # path, identity, clock or playback authority is ever decoded.
            _restore_cleanup_metadata(session,SOLO_OPENING_CLEANUP)

    def restore_landed_eq(self,session):
        session.landed_eq_recovery=self
        path=self.landed_eq_path
        if path.exists() or path.is_symlink():
            _restore_cleanup_metadata(session,LANDED_EQ_CLEANUP)

    def save(self,session):
        with session.lock:
            state=recovery_state(session)
            # A search can leave fewer than two candidates. Ownership of
            # uncertain native automation must survive even without a queue.
            state_cleanup=session.state
            cleanup=({'resumeBlocked':True,'cleanupPending':copy.deepcopy(state_cleanup.get('cleanupPending'))}
                     if state_cleanup.get('resumeBlocked') else None)
            if solo_play_unverified(state_cleanup):
                pending=SOLO_OPENING_CLEANUP['cleanupPending']
                earlier=(cleanup['cleanupPending'],) if cleanup else ()
                cleanup={'resumeBlocked':True,'cleanupPending':merge_cleanup_pending(*earlier,pending)}
        record={'version':VERSION,'session':state,'cleanup':cleanup,
                'soloOpeningMarker':True,'landedEqMarker':True}
        body=json.dumps(record,sort_keys=True,separators=(',',':'),allow_nan=False).encode()
        if len(body)>MAX_BYTES and state is not None and (state.get('analysis') is not None or state.get('aiReview') is not None):
            state['analysis']=None;state['aiReview']=None
            body=json.dumps(record,sort_keys=True,separators=(',',':'),allow_nan=False).encode()
        if len(body)>MAX_BYTES:raise ValueError('The queue recovery record exceeds its size limit.')
        digest=hashlib.sha256(body).hexdigest()
        if digest==self.digest:return False
        if self.path.is_symlink():raise ValueError('The queue recovery path must be a regular local file.')
        self.path.parent.mkdir(parents=True,exist_ok=True)
        temporary=self.path.with_name(self.path.name+'.'+uuid.uuid4().hex+'.tmp')
        fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        try:
            with os.fdopen(fd,'wb') as stream:
                stream.write(body);stream.flush();os.fsync(stream.fileno())
            os.replace(temporary,self.path)
        finally:
            temporary.unlink(missing_ok=True)
        self.digest=digest;self.last_error=None
        return True

    def restore(self,session):
        self.restore_solo_opening(session)
        self.restore_landed_eq(session)
        if not self.path.exists() and not self.path.is_symlink():
            if solo_opening_held(session.state):
                session.update(message='Native opening verification is unresolved. Check the decks before starting another set.')
                return {'status':'cleanup-required','restored':False,'cleanupRequired':True,'autoplay':False}
            if (session.state.get('cleanupPending') or {}).get('landedEqScratch') is True:
                session.update(message='Paused EQ cleanup is unresolved. Stop explicitly before starting another set.')
                return {'status':'cleanup-required','restored':False,'cleanupRequired':True,'autoplay':False}
            return {'status':'empty','restored':False}
        if self.path.is_symlink() or not self.path.is_file() or self.path.stat().st_size>MAX_BYTES:
            raise ValueError('The queue recovery record is not a bounded regular file.')
        record=json.loads(self.path.read_bytes())
        if (not isinstance(record,dict) or type(record.get('version')) is not int or
                record['version'] not in (1, VERSION) or 'session' not in record):
            raise ValueError('The queue recovery record has an unsupported format.')
        cleanup=record.get('cleanup')
        state=record['session']
        # A periodic save can finish after a dedicated marker was cleared.
        # Only each marker's current presence governs its corresponding latch.
        for marker,key in (('soloOpeningMarker','soloOpening'),('landedEqMarker','landedEqScratch')):
            if record.get(marker) is True:
                cleanup=_without_guard_projection(cleanup,key)
                state=_without_guard_projection(state,key)
        _restore_cleanup_metadata(session,cleanup)
        if state is None:
            if session.state.get('resumeBlocked'):
                session.update(message='Native automation cleanup remains unconfirmed. Stop playback and verify cleanup before starting another set.')
                return {'status':'cleanup-required','restored':False,'cleanupRequired':True,'autoplay':False}
            return {'status':'empty','restored':False}
        if not isinstance(state,dict):raise ValueError('The saved queue is invalid.')
        # Legacy version 1 records stored cleanup only inside the queue. Keep
        # that safety evidence even if unrelated queue validation then fails.
        _restore_cleanup_metadata(session,state)
        if 'final' in state:
            raise ValueError('The saved queue cannot contain an archive wrapper.')
        state,history,remainder,windowed=_restore_window(state, record['version'], session)
        # The existing restore transaction validates exact recording identity,
        # catalog scope, ordering, cue digests and policy before committing.
        if _restore_paused_order(session, state):
            truncated = state.get('recoveryHistoryTruncated', False)
            session.update(recoveryHistory=history, recoveryRemainder=remainder, recoveryHistoryTruncated=truncated)
            if windowed or remainder:
                session.update(message=_window_message(state['order'], remainder))
                return {'status':'needs-analysis' if not remainder else 'catalog-only','restored':True,'tracks':len(state['order']),
                    'playedHistoryCount':len(history),'playedHistoryTruncated':truncated,
                    'remainingInCatalog':len(remainder),'analysisPreserved':False,'autoplay':False}
            return {'status':'restored','restored':True,'tracks':len(state['order']),
                    'analysisPreserved':bool(state.get('analysis')),'autoplay':False}
        session.update(recoveryHistory=history, recoveryRemainder=remainder,
                       recoveryHistoryTruncated=state.get('recoveryHistoryTruncated', False))
        session.update(message='The saved queue is restored. Its previous mix analysis needs refreshing.')
        return {'status':'needs-analysis','restored':True,'tracks':len(state['order']),
                'analysisPreserved':False,'autoplay':False}

    def retain_invalid(self):
        if self.path.is_file() and not self.path.is_symlink():
            backup=self.path.with_name(self.path.name+'.invalid-'+uuid.uuid4().hex)
            os.replace(self.path,backup)
            return backup
        return None

    def start(self,session,interval=1):
        if self.thread and self.thread.is_alive():return
        session.solo_opening_recovery=self
        session.landed_eq_recovery=self
        def save():
            try:self.save(session)
            except (OSError,ValueError,TypeError,KeyError):
                if self.last_error is None:
                    self.last_error='The current queue could not be saved for recovery.'
                    session.event(self.last_error,'recovery')
        save()
        def run():
            while not self.cancel.wait(interval):save()
        self.thread=threading.Thread(target=run,name='queue-checkpoint',daemon=True);self.thread.start()

    def close(self,session):
        self.cancel.set()
        if self.thread:self.thread.join(2)
        self.save(session)
