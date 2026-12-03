"""Two isolated preparation decks, serviced by the sole playback OSC owner.

Only one mailbox is serviced per slice. Loading owns catalog navigation until
its exact recording is confirmed; afterward C/D share slices, weighted toward
the earliest queued recording. No audio output or model request is created.
"""
import copy
import time
from hyphy_engine.background_analysis import BackgroundAnalysis,SpareLoadIdentityUnconfirmed,guard_deck
from hyphy_engine.dj_bridge import BridgeError,as_bool
from hyphy_engine import cue_planner


def fresh_queue_recording_ids(draft):
    reserve = draft.get('timedReserveScope') or {}
    ids = list(reserve.get('trackIds', ())) if reserve.get('source') == 'curator-reference' else []
    if (draft.get('ordinaryTailScope') or draft.get('pausedCueRecheck')) and (recheck := draft.get('metadataRecheckId')):
        ids.append(recheck)
    return frozenset(ids)


class PreparationPool:
    def __init__(self,session,revision,tracks,cache=None,*,solo_opening_cadence=None):
        self.session=session;self.revision=revision;self.tracks=copy.deepcopy(tracks)
        self.cache=copy.deepcopy(cache or {});self.result=[];self.jobs=[];self.pending=[]
        self.done=False;self.error=None;self.analysis_timed_out=False;self.suspended=True;self.slice=0;self.closed=False
        self.catalog_miss=None
        self.analysis_miss=None
        self.end_marker_miss=None
        self.duration_miss=None
        self.exact_track_failure=None
        self.exact_load_miss=None
        self.authorize=None
        self.timed_scope_revoked=False
        self.opening_spare_fallback = None
        self.playlist_retry_guard = None
        self.playlist_retry = None
        self.only_deck = None
        self.first_successor_cadence = None
        self.opening_decode_reuse = None
        self.solo_opening_cadence = solo_opening_cadence
        state = session.snapshot()
        self.timed = bool(state.get('entryCadence'))
        draft = state.get('queuedUpdate') or {}
        self.fresh_decode_ids = fresh_queue_recording_ids(draft) if draft.get('id')==revision else frozenset()
        for track_id in self.fresh_decode_ids:
            self.cache.pop(track_id,None)
        self.automatic_ids = frozenset()
        self.exact_handles = None
        loader = getattr(session,'loader',None)
        if getattr(loader,'supports_exact_automatic_preparation',False) is True and state.get('rollingQueue'):
            if draft.get('id')==revision:
                selected = draft.get('rollingTrackIds') or [draft.get('rollingTrackId')]
                sources = draft.get('sourceById') or {}
                self.automatic_ids = frozenset(tid for tid in selected if sources.get(tid)=='planner')
            elif not draft and len(self.tracks)==1 and state['active'] and state['phase']=='playing':
                opener = self.tracks[0]
                startup = state.get('startup') or {}
                if (startup.get('id')==revision and startup.get('status')=='analyzing'
                        and state.get('startedAt') is not None and startup.get('playingAt')==state['startedAt']
                        and startup.get('openingId')==opener['id'] and startup.get('requestedIds')==[opener['id']]):
                    # The guarded opener already confirmed this exact recording
                    # on air. Skip the XML/browser lookup for its muted copy.
                    if handle := loader.automatic_preparation_handle(opener):
                        self.exact_handles = {opener['id']:handle}
        allow_midtrack = (self.timed and state.get('active') is True and state.get('index', -1) >= 1
                          and getattr(session,'native_analysis',False) is True
                          and draft.get('id') == revision and draft.get('timedScope')
                          and not (draft.get('mixTransitions') or draft.get('cueChoices')))
        self.midtrack_outro_ids = self.automatic_ids if allow_midtrack else frozenset()
        for track in self.tracks:
            try:session.availability.require_track(track)
            except BridgeError as exc:
                self.error=str(exc);self.done=True;self.result=[];self.pending=[];return
            cached=self.cache.get(track['id'])
            if (cue_planner.cached_cue_preparation(cached,state['secondsPerTrack'],self.timed)
                    and (solo_opening_cadence is None or cue_planner.cached_solo_opening_exit(cached,solo_opening_cadence))):
                try:
                    rows = cue_planner.measured_rows(cached)
                    self.result.append(cue_planner.with_band_evidence(cached,rows))
                    continue
                except (ValueError,OSError):pass
            self.pending.append(track)

    def decks(self):
        choose=getattr(self.session,'preparation_decks',None)
        decks = choose() if choose else (3,4)
        if self.playlist_retry is not None:
            return tuple(deck for deck in decks if deck==self.playlist_retry['deck'])
        return tuple(deck for deck in decks if deck==self.only_deck) if self.only_deck else decks

    @classmethod
    def for_opening_successor(cls, session, startup_id, track, handle, deck, authorize, *, following_cadence):
        """A single provisional track may use the unclaimed second silent spare."""
        pool = cls(session,startup_id,[track])
        pool.only_deck = deck
        pool.authorize = authorize
        pool.exact_handles = {track['id']:handle}
        pool.fresh_decode_ids = frozenset((track['id'],))
        pool.first_successor_cadence = following_cadence
        return pool

    def navigation_idle(self):
        """Catalog navigation is free once every preparation load is verified."""
        return not self.pending and all(job.done or job.loaded is not None for job in self.jobs)

    def suspend(self):
        """Stop every child's active-time budget while transport owns the worker."""
        if self.suspended:
            return
        self.suspended=True
        for job in self.jobs:
            if not job.done:
                job.clock(suspended=True)

    def release(self,client,deck):
        """The set needs this deck now. End its preparation; its record goes back to the front of the line."""
        for job in self.jobs:
            if job.deck!=deck or getattr(job,'pool_closed',False):continue
            unfinished=not job.done
            job.cancelled.set();self.cache.update(job.cache)
            job.close(client);job.pool_closed=True
            if unfinished:
                job.done=True;self.pending[:0]=copy.deepcopy(job.tracks)
            elif job.error:self.remember_failure(job)
            else:self.result.extend(job.result)

    def invalidate_catalog(self):
        for job in self.jobs:
            if not job.done:job.invalidate_catalog()

    def invalidate_cached_recording(self, track_id):
        """Drop a stale measurement copied into this pool and its child caches."""
        self.cache.pop(track_id,None)
        for job in self.jobs:
            job.cache.pop(track_id,None)

    def remember_failure(self,job):
        self.error=job.error
        self.analysis_timed_out=job.analysis_timed_out
        self.catalog_miss=getattr(job,'catalog_miss',None)
        self.analysis_miss=getattr(job,'analysis_miss',None)
        self.end_marker_miss=getattr(job,'end_marker_miss',None)
        self.duration_miss=getattr(job,'duration_miss',None)
        self.exact_track_failure=getattr(job,'exact_track_failure',None)
        self.done=True

    def retry_rejected_playlist_stream(self,client,job,remaining):
        """Rearm one settled native rejection with the same guarded spare and track."""
        if (self.playlist_retry_guard is None or self.playlist_retry is not None or remaining<20
                or len(self.tracks)!=1 or len(self.jobs)!=1 or self.result or self.pending
                or job.deck not in (3,4) or job.owned or not job.pool_closed or job.load_dispatches!=1):
            return False
        track = self.tracks[0]
        selection = track.get('engine',{}).get('selection_id')
        cleanup = job.cleanup_state
        if (not selection or not job.playlist_owner or job.exact_track_failure != (track['id'],'native-stream-rejected')
                or job.requested_load!=selection or cleanup.get('selectionId')!=selection
                or cleanup.get('ownerId')!=job.owner_id or cleanup.get('deck')!=job.deck or cleanup.get('loadPending') is not False
                or any(cleanup.get(key) for key in ('error','identityChanged','identityUnconfirmed','isolatedPendingLoad'))
                or not job.baseline):
            return False
        cutoff = time.monotonic()+remaining-12
        try:
            self.playlist_retry_guard(client,reserve=True,cutoff=cutoff)
        except (BridgeError,OSError,ValueError):
            return False
        self.playlist_retry = {'deck':job.deck,'baseline':copy.deepcopy(job.baseline),'cutoff':cutoff}
        self.cache.pop(track['id'],None)
        job.cache.pop(track['id'],None)
        self.pending.append(copy.deepcopy(track))
        return True

    def step(self,client,seconds_available):
        if seconds_available<12:
            self.suspend()
            return
        self.suspended=False
        if self.done or self.closed:return
        if self.authorize:self.authorize()
        # A deck that joined the playing pair is no longer a spare.
        pair=getattr(self.session,'pair_decks',None) or ()
        for job in self.jobs:
            if not job.done and job.deck in pair and len(getattr(self.session,'decks',()))>2:self.release(client,job.deck)
        try:
            for track in self.tracks:self.session.availability.require_track(track)
        except BridgeError as exc:
            self.error=str(exc);self.done=True;return
        if self.exact_handles is None:
            self.exact_handles = {}
            for track in self.tracks:
                if track['id'] not in self.automatic_ids:
                    continue
                handle = self.session.loader.automatic_preparation_handle(track)
                if handle is None:
                    self.exact_load_miss = track['id']
                    self.error = f"Exact native loading is unconfirmed for {track['title']}. No preparation deck was claimed."
                    self.done = True
                    return
                self.exact_handles[track['id']] = handle
        for job in list(self.jobs):
            if job.done and not getattr(job,'pool_closed',False):
                closing_at = time.monotonic() if self.playlist_retry_guard is not None else None
                self.cache.update(job.cache)
                if self.only_deck is not None:
                    # The optional opening lane owns a separate native cleanup
                    # budget. Report its result before attempting any restore.
                    if job.error:
                        self.remember_failure(job)
                    else:
                        self.result.extend(job.result)
                        self.done=True
                    return
                recover = self.opening_spare_fallback is not None and job.opening_read_failure
                try:job.close(client)
                except SpareLoadIdentityUnconfirmed:
                    if not recover:raise
                job.pool_closed=True
                if recover:
                    self.authorize = self.opening_spare_fallback(job)
                    self.opening_spare_fallback = None
                    # Cleanup is complete or retained by the session. The
                    # pool cannot touch the failed deck again.
                    self.jobs.remove(job)
                    for other in self.jobs:other.authorize = self.authorize
                    self.pending[:0] = copy.deepcopy(job.tracks)
                    continue
                if job.error:
                    if closing_at is not None and self.retry_rejected_playlist_stream(
                            client,job,seconds_available-(time.monotonic()-closing_at)):
                        return  # The next bounded playback slice checks the retry again.
                    self.remember_failure(job);return
                self.result.extend(job.result)
        active=[j for j in self.jobs if not j.done]
        # A loading child owns the shared catalog. Its measured scan can share
        # the connection once Load has an exact identity readback.
        loading=next((j for j in active if j.loaded is None),None)
        if self.pending and len(active)<2 and loading is None:
            occupied={j.deck for j in active}
            for deck in self.decks():
                if deck in occupied:continue
                guard_deck(client,deck)
                if (as_bool(client.query(f'deck {deck} loaded','bool')) or
                        as_bool(client.query(f'deck {deck} play','bool')) or
                        as_bool(client.query(f'deck {deck} effect_active 1','bool'))):continue
                track=self.pending.pop(0)
                job=BackgroundAnalysis(self.session,self.revision,[track],self.cache,deck=deck)
                job.authorize=self.authorize
                if self.playlist_retry is not None:
                    def preflight(connection):
                        self.playlist_retry_guard(connection,cutoff=self.playlist_retry['cutoff'])

                    try:preflight(client)
                    except (BridgeError,OSError,ValueError) as exc:
                        self.error=str(exc);self.done=True;return
                    job.authorize=self.playlist_retry_guard
                    job.playlist_retry_preflight=preflight
                    job.playlist_retry_baseline=self.playlist_retry['baseline']
                    job.playlist_retry_cutoff=self.playlist_retry['cutoff']
                job.exact_preparation=self.exact_handles.get(track['id'])
                job.require_fresh_decode=track['id'] in self.fresh_decode_ids
                job.first_successor_cadence=self.first_successor_cadence
                if job.require_fresh_decode and self.opening_decode_reuse is not None:
                    job.opening_decode_reuse = self.opening_decode_reuse
                    self.opening_decode_reuse = None
                job.solo_opening_cadence=self.solo_opening_cadence
                job.reserve_midtrack_outros=track['id'] in self.midtrack_outro_ids
                self.jobs.append(job);active.append(job);loading=job;break
            if not active:
                self.error='Both preparation decks are in use. Current playback keeps priority.';self.done=True;return
        if not active:
            self.done=not self.pending
            ids={t['id']:i for i,t in enumerate(self.tracks)}
            self.result.sort(key=lambda t:ids[t['id']]);return
        # Prioritize the immediate next item, while letting the later decoder
        # and analysis progress every third slice.
        if loading and (not self.timed or loading is active[0]):
            job = loading
        else:
            job = active[0 if len(active)==1 or self.slice%3 else 1]
        self.slice+=1;job.step(client,seconds_available)

    def close(self,client):
        self.closed=True;errors=[]
        for job in self.jobs:job.cancelled.set()
        for job in self.jobs:
            self.cache.update(job.cache)
            try:job.close(client)
            except (BridgeError,OSError,ValueError) as exc:errors.append(f'Deck {job.deck}: {exc}')
        if errors:raise BridgeError('; '.join(errors))

    def cleanup_descriptors(self):
        return [row for job in self.jobs for row in job.cleanup_descriptors()]

    def snapshot(self):
        active=[j for j in self.jobs if not j.done or j.owned]
        status='blocked' if self.error else 'complete' if self.done else 'analyzing' if active else 'queued'
        message=self.error or ('Upcoming recordings verified.' if self.done else
            ' · '.join(f"Deck {'ABCD'[j.deck-1]}: {j.message}" for j in active) or 'Preparing the upcoming queue.')
        return {'revision':self.revision,'status':status,'message':message,
                'completed':len(self.result),'total':len(self.tracks),'deck':active[0].deck if active else None,
                'decks':[{'deck':j.deck,'trackId':j.tracks[0]['id'],'title':j.tracks[0].get('title'),
                          'artist':j.tracks[0].get('artist'),'bpm':j.tracks[0].get('bpm'),
                          'status':j.status,'loaded':j.loaded is not None,'owned':j.owned} for j in active],
                'operations':sum(j.serviced for j in self.jobs),'suspendedForMix':self.suspended,'audioSaved':False}
