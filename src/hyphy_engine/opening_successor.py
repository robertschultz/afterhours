"""Overlap one exact successor's silent preparation with the rolling opener."""
from contextlib import nullcontext
from dataclasses import dataclass
import time

from hyphy_engine import copilot_commands, cue_planner
from hyphy_engine.background_analysis import (
    VerifiedOpeningDecode, guard_isolation, SpareLoadIdentityUnconfirmed, SpareLoadPending,
)
from hyphy_engine.deck_rotation import TWO
from hyphy_engine.dj_bridge import BridgeDeadlineReached, BridgeError, as_bool
from hyphy_engine.preparation_pool import PreparationPool
from hyphy_engine.native_sources import exact_native_catalog_reference
from hyphy_engine.track_metadata import finite_number


POST_OPENER_GRACE_SECONDS = 2.5
CUE_CARRY_SECONDS = 6
CUE_CARRY_YIELD_SECONDS = .45  # Leave one native read timeout before the original cutoff.
SPARE_RELEASE_SECONDS = 1.25
ISOLATION_READ_SECONDS = .35
LOOKUP_POLL_SECONDS = .2
PROGRAM_CLOCK_CONFIRM_SECONDS = .1
PROGRAM_CLOCK_SLACK_SECONDS = .45  # Adjacent native clock observations can straddle one OSC round trip.
PROGRAM_POSITION_ADVANCE_SECONDS = .01
PROGRAM_BEAT_ADVANCE = .01
DECODE_REUSE_SECONDS = 12


@dataclass(frozen=True)
class OpeningDecodeReuse:
    """A scoped decode receipt with no cue or transport authority."""
    scope: tuple
    proof: VerifiedOpeningDecode
    track_id: str
    deck: int
    expires: float

    @property
    def folder_id(self):
        return self.scope[1][0][2]

    def authorized(self, session, revision, track):
        from hyphy_engine.rolling_queue import RollingQueue

        with session.lock:
            state = session.state
            draft = state.get('queuedUpdate') or {}
            reserve = draft.get('timedReserveScope') or {}
            reference = exact_native_catalog_reference(track['id'],track.get('catalog'))
            engine = track.get('engine') or {}
            return (time.monotonic()<self.expires and session.decks==TWO
                    and (state.get('startup') or {}).get('status')=='ready'
                    and not state.get('timedContinuation') and draft.get('id')==revision
                    and track['id']==self.track_id and draft.get('rollingTrackId')==self.track_id
                    and draft.get('protectedIds')==[self.scope[4]]
                    and (draft.get('sourceById') or {}).get(self.track_id)=='planner'
                    and reserve.get('source')=='curator-reference' and reserve.get('trackIds')==[self.track_id]
                    and reserve.get('scope')==self.scope[1] and reference is not None
                    and reference[0]==self.scope[1][-1] and engine.get('folder_id')==self.folder_id
                    and engine.get('selection_id')==self.proof.selection_id
                    and session.queue_revision_authorized(draft)
                    and RollingQueue.opening_archive_scope(session,owned_draft=revision)==self.scope)


class OpeningSuccessor:
    def __init__(self, session, rolling, startup, authorize_opener):
        self.session = session
        self.rolling = rolling
        self.startup = startup
        self.authorize_opener = authorize_opener
        self.scope = None
        self.pool = None
        self.cutoff = None
        self.early_cutoff = None
        self.carry_cutoff = None
        self.carry_started = False
        self.track = None
        self.source = None
        self.next_lookup = 0
        self.claimed_at = None
        self.measurement = None
        self.decode_reuse = None
        self.finished = False
        self.lead = None
        self.quarantined_deck = None
        self.clock_anchor = None
        self.clock_last = None

    def following_interval(self):
        cadence, anchor = self.scope[1][1:3]
        return cue_planner.cadence_interval(cadence,1,anchor or 0)

    def proves_following_exit(self, prepared):
        """Keep a paced outro and one later verified window on the new lead."""
        plan = prepared['executionPlan']
        selected = plan['selections'][1]
        row = plan['tempoSchedule'][1]
        source = prepared['analysis']['tracks'][1]
        if (selected['trackId']!=self.track['id'] or source['id']!=self.track['id']
                or source.get('cuePreparationScope')!=cue_planner.FIRST_SUCCESSOR_CUE_SCOPE):
            return False
        bpm = row['toBpm']
        entry = selected['entryBeat']
        target = entry + self.following_interval() * bpm / 60
        release = entry + max(plan['transitions'][0]['fadeBeats']+copilot_commands.HANDOFF_LEAD_BEATS,
                              row['startOffsetBeats']+row['durationBeats']+row['settleBeats'])
        fade = min(16,selected['maxBlendBeats'])
        if fade < 8:
            return False
        cues = source['cueCandidates']
        try:
            outgoing = copilot_commands.verified_outro(cues,release,target,fade,allow_bar_shift=True)
            reserve = max(release,target+16)
            copilot_commands.verified_outro(cues,reserve,reserve,fade,allow_bar_shift=True)
        except copilot_commands.NoVerifiedHandoff:
            return False
        error = abs(outgoing['exitBeat']-target)
        return error<=4 and error*60/bpm<=cue_planner.TIMED_CUE_FIT_SECONDS

    def observe_program_clock(self, current):
        # is_sync describes phase/tempo alignment. Preparation depends on
        # continuous transport, including on a deck that reports alignment.
        if (current.get('controls') or {}).get('loop') is True:
            return False
        sampled = finite_number(current.get('phaseClock'),0,1e12)
        position = finite_number(current.get('position'),-3600,3600)
        beat = finite_number(current.get('beatPosition'),-10000,100000)
        bpm = finite_number(current.get('bpm'),40,300)
        if None in (sampled,position,beat,bpm) or abs(bpm-self.scope[5])>.15:
            return False
        reading = sampled,position,beat
        if self.clock_anchor is None:
            self.clock_anchor = self.clock_last = reading
            return True
        previous_clock, previous_position, previous_beat = self.clock_last
        if sampled == previous_clock:
            return reading==self.clock_last
        if sampled < previous_clock or position < previous_position-.04 or beat < previous_beat-.08:
            return False
        beat_rate = self.scope[5]/60
        for clock, prior_position, prior_beat in (self.clock_anchor,self.clock_last):
            elapsed = sampled-clock
            if (abs(position-prior_position-elapsed)>PROGRAM_CLOCK_SLACK_SECONDS
                    or abs(beat-prior_beat-elapsed*beat_rate)>max(.5,PROGRAM_CLOCK_SLACK_SECONDS*beat_rate)):
                return False
        self.clock_last = reading
        return True

    def program_clock_advances(self):
        anchor_clock, anchor_position, anchor_beat = self.clock_anchor
        clock, position, beat = self.clock_last
        return (clock-anchor_clock >= PROGRAM_CLOCK_CONFIRM_SECONDS
                and position-anchor_position >= PROGRAM_POSITION_ADVANCE_SECONDS
                and beat-anchor_beat >= PROGRAM_BEAT_ADVANCE)

    def authorize(self):
        self.authorize_opener()
        with self.session.lock:
            if (time.monotonic() >= self.cutoff
                    or self.rolling.opening_archive_scope(self.session)!=self.scope
                    or self.session.state.get('timedContinuation')
                    or (self.source=='working-catalog'
                        and not self.rolling.opening_working_candidate_current(self.session,self.track))
                    or self.pool.only_deck not in self.session.preparation_decks()):
                raise BridgeError('The first successor no longer owns its silent preparation window.')

    def decoded_child(self):
        child = next(iter(self.pool.jobs),None) if self.pool else None
        if child and not child.error and child.owned and child.loaded==self.track['engine']['selection_id']:
            proof = child.verified_opening_decode
            if (isinstance(proof,VerifiedOpeningDecode) and child.deck==self.pool.only_deck
                    and proof.selection_id==child.loaded and self.claimed_at<=proof.verified_at<=time.time()):
                return child

    def require_carry_route(self, client):
        from hyphy_engine.opening_playback import require_solo_opening_route

        s = self.session
        if s.catalog.folder(client)['id']!=self.scope[1][0][2]:
            raise BridgeError('The native catalog changed during the retained first successor’s cues.')
        if as_bool(s.read(client,'loop_active',self.startup['deck'])):
            raise BridgeError('A native loop started during the retained first successor’s cues.')
        require_solo_opening_route(s,client,self.startup['deck'],self.startup['openingId'],range(1,5),s.state['telemetry'])

    def continue_cues(self, client, current, physical_runway, observed_at):
        """Resume the same exact spare only with a still-usable measured exit."""
        s = self.session
        with s.lock:
            self.authorize()
            remaining = copilot_commands.continuation_runway(s.state['analysis'],current)
            cutoff = min(self.carry_cutoff,observed_at+min(physical_runway,remaining)-self.lead)
        deadline = getattr(client,'native_deadline',None)
        if time.monotonic()>=cutoff or not callable(deadline):
            return False
        with deadline(cutoff):
            child = self.decoded_child()
            if child is None:
                return False
            guard_isolation(client,child.deck)
            if s.read(client,'selection_id',child.deck)!=child.loaded:
                raise BridgeError('The retained first successor changed before its cues could continue.')
            self.require_carry_route(client)
        with s.lock:
            self.authorize()
            if time.monotonic()>=cutoff:
                return False
            self.cutoff = cutoff
            self.carry_started = True
            s.event('Continuing the verified first successor’s cues on its existing muted deck.', 'analysis',
                    stage='first-successor-cues-continued',trackId=self.track['id'],deck=child.deck)
        return True

    def step(self, client, opener_pool, current, physical_runway, *, observed_at, window=None):
        if self.finished:
            if (self.measurement is not None or self.decode_reuse is not None) and not self.observe_program_clock(current):
                self.measurement = None
                self.decode_reuse = None
            return
        if self.scope is None:
            with self.session.lock:
                scope = self.rolling.opening_archive_scope(self.session)
            if not isinstance(scope,tuple) or scope[0]!='first-successor':
                self.finished = True
                return
            self.scope = scope
            bpm = scope[5]
            # Preserve two full bars for native handoff checks, plus time to
            # close the silent spare and authorize the normal paused load.
            self.lead = max(8, copilot_commands.HANDOFF_LEAD_BEATS*60/bpm+3)
        interval = self.scope[1][1][0]
        nominal = interval - max(0,current['position']-self.startup['entrySeconds'])
        if window is not None:
            nominal = min(nominal,(window['mixAtBeat']-current['beatPosition'])*60/current['bpm'])
        cutoff = observed_at + min(nominal,physical_runway) - self.lead
        if self.early_cutoff is None:
            self.early_cutoff = self.cutoff = cutoff
        elif not self.carry_started and (window is None or self.carry_cutoff is None):
            self.early_cutoff = min(self.early_cutoff,cutoff)
        if self.carry_cutoff is None:
            self.cutoff = min(self.cutoff,self.early_cutoff)
        elif not self.carry_started:
            self.carry_cutoff = min(self.carry_cutoff,self.early_cutoff+CUE_CARRY_SECONDS)
            self.cutoff = min(self.cutoff,self.carry_cutoff)
        if physical_runway < 12 or not self.observe_program_clock(current):
            self.close(client,retain_decode=False)
            return
        now = time.monotonic()
        if (self.carry_cutoff is None and window is None and self.startup['deck']==1
                and interval==30 and callable(getattr(client,'native_deadline',None))
                and self.decoded_child()):
            # Time spent finishing the independent opener must not restart a
            # verified decoder. Park at the original lead without servicing
            # queued native commands until a measured outgoing exit exists.
            self.carry_cutoff = self.early_cutoff+CUE_CARRY_SECONDS
            self.cutoff = self.carry_cutoff
        if now >= self.cutoff:
            self.close(client)
            return
        recheck_carry = self.carry_started
        if self.carry_cutoff is not None and not self.carry_started and now+CUE_CARRY_YIELD_SECONDS>=self.early_cutoff:
            if window is None:
                return
            try:
                if not self.continue_cues(client,current,physical_runway,observed_at):
                    self.close(client)
                    return
            except (BridgeError,OSError,ValueError):
                self.close(client,retain_decode=False)
                return
        if self.carry_started:
            # A subsequent live sample may contract physical or measured
            # runway. An already resumed cue job never receives extra time.
            remaining = copilot_commands.continuation_runway(self.session.state['analysis'],current)
            self.cutoff = min(self.cutoff,observed_at+min(physical_runway,remaining)-self.lead)
            if now>=self.cutoff:
                self.close(client)
                return
        if not self.program_clock_advances():
            return
        try:
            if recheck_carry:
                # A previously valid muted job has no right to continue when
                # a physical deck or the native provider changes later.
                with client.native_deadline(self.cutoff):
                    self.require_carry_route(client)
            self.step_pool(client,opener_pool,physical_runway)
        except BridgeDeadlineReached:
            self.close(client,retain_decode=time.monotonic()>=self.cutoff)
        except (BridgeError, OSError, ValueError):
            # An optional miss or revoked request never blocks the opener.
            self.close(client,retain_decode=False)

    def step_pool(self, client, opener_pool, physical_runway):
        native_deadline = getattr(client,'native_deadline',None)
        service_cutoff = self.cutoff if self.carry_started else min(self.cutoff,self.early_cutoff)
        if self.pool is None:
            # Hold the opener's spare until its exact Load has settled. The
            # successor never competes for the opener's deck or browser.
            child = next(iter(opener_pool.jobs), None)
            if not child or not child.loaded or child.deck not in (3,4):
                return
            other = 4 if child.deck==3 else 3
            if other not in self.session.preparation_decks():
                self.finished = True
                return
            if time.monotonic()<self.next_lookup:
                return
            self.next_lookup = time.monotonic()+LOOKUP_POLL_SECONDS
            with self.session.lock:
                candidate = self.rolling.opening_successor_lead(self.session,self.scope)
            if candidate is None:
                return
            with native_deadline(service_cutoff) if callable(native_deadline) else nullcontext():
                if as_bool(self.session.read(client,'loop_active',self.startup['deck'])):
                    self.finished = True
                    return
            self.track, handle, self.source = candidate
            self.claimed_at = time.time()
            self.pool = PreparationPool.for_opening_successor(
                self.session,self.startup['id'],self.track,handle,other,self.authorize,
                following_cadence=(self.following_interval(),self.scope[5]))
            self.session.event('Verifying the first successor on the other muted spare.','analysis',
                               stage='first-successor-decode-started',trackId=self.track['id'],source=self.source)
        with native_deadline(service_cutoff) if callable(native_deadline) else nullcontext():
            self.pool.step(client,physical_runway)
            if not self.pool.done:
                return
            self.authorize()
            child = next(iter(self.pool.jobs),None)
            receipt = child.fresh_decode_receipt if child else None
            if (not self.pool.error and receipt and len(self.pool.result)==1
                    and (measurement:=self.pool.result[0])['id']==self.track['id']
                    and receipt.get('recordingId')==self.track['engine']['selection_id']
                    and receipt.get('method')=='two-stable-scans-and-native-sound-end'
                    and (observed:=finite_number(receipt.get('verifiedAt'),0,1e11)) is not None
                    and self.claimed_at <= observed <= time.time()
                    and receipt.get('reportDigest')==(measurement.get('energyMap') or {}).get('reportDigest')
                    and any(cue.get('replayVerified') is True for cue in measurement.get('cueCandidates',()))
                    and self.session.catalog.folder(client)['id']==self.scope[1][0][2]):
                self.authorize()
                self.measurement = measurement
        self.close(client)

    def loading_confirmed(self):
        return bool(self.pool and any(child.loaded for child in self.pool.jobs))

    def opener_ready(self):
        if self.cutoff is None:
            return
        grace = time.monotonic()+POST_OPENER_GRACE_SECONDS
        if self.carry_cutoff is None or grace<self.early_cutoff-CUE_CARRY_YIELD_SECONDS:
            self.carry_cutoff = None
            self.cutoff = min(self.early_cutoff,grace)

    def close(self, client, *, retain_decode=True):
        if self.finished:
            return
        self.finished = True
        child = next(iter(self.pool.jobs),None) if self.pool else None
        if child is None:
            return
        self.pool.closed = True
        native_deadline = getattr(client,'native_deadline',None)
        deadline = min(time.monotonic(),self.cutoff) + SPARE_RELEASE_SECONDS
        proof = child.verified_opening_decode if retain_decode and child.owned else None
        try:
            with native_deadline(deadline) if callable(native_deadline) else nullcontext():
                child.close(client)
        except (BridgeError, OSError, ValueError) as exc:
            self.measurement = None
            self.retain_cleanup(client,child,exc,deadline)
        else:
            if (isinstance(proof,VerifiedOpeningDecode) and not child.owned and child.loaded==proof.selection_id
                    and child.deck==self.pool.only_deck and proof.selection_id==self.track['engine']['selection_id']
                    and self.claimed_at<=proof.verified_at<=time.time() and time.monotonic()<deadline):
                self.decode_reuse = OpeningDecodeReuse(self.scope,proof,self.track['id'],child.deck,
                                                       self.cutoff+DECODE_REUSE_SECONDS)

    def retain_decode(self):
        if self.decode_reuse is None:
            return
        s = self.session
        with s.lock:
            if (time.monotonic()>=self.decode_reuse.expires
                    or self.rolling.opening_archive_scope(s)!=self.scope
                    or s.state['startup']['status']!='ready' or s.state.get('timedContinuation')):
                return
            try:
                current, _ = copilot_commands.playing_pair(s.state)
            except ValueError:
                return
            if self.observe_program_clock(current):
                s._first_successor_decode = self.decode_reuse

    def retain_cleanup(self, client, child, error, deadline):
        s = self.session
        # An unresolved exact Load on an otherwise verifiably isolated C/D
        # spare can be parked. Lost isolation or a partial restore still holds.
        stage = child.cleanup_state
        if (isinstance(error,(SpareLoadPending,SpareLoadIdentityUnconfirmed))
                and child.owned and child.requested_load and child.deck in (3,4)
                and s.decks==TWO and child.deck in s.preparation_decks()
                and not (stage.get('unloadRequested') or stage.get('restoreRequested'))):
            native_deadline = getattr(client,'native_deadline',None)
            bound = min(deadline,time.monotonic()+ISOLATION_READ_SECONDS)
            try:
                with native_deadline(bound) if callable(native_deadline) else nullcontext():
                    guard_isolation(client,child.deck)
            except (BridgeError,OSError,ValueError):
                pass
            else:
                witness = 'isolatedPendingLoad' if isinstance(error,SpareLoadPending) else 'identityUnconfirmed'
                child.cleanup_state[witness] = True
                self.quarantined_deck = child.deck
        s.remember_cleanup_failure('background',child)
        if self.quarantined_deck is not None:
            s.event('The optional preparation deck is isolated with an unresolved load. The opener keeps playing.',
                    'analysis',stage='first-successor-spare-isolated',deck=child.deck)

    def quarantine_allows_opener(self):
        return (self.quarantined_deck is not None
                and self.session.quarantined_preparation_decks()==(self.quarantined_deck,))

    def publish(self, client, observe):
        """Use ordinary queue revision, measured fit and verified receipt gates."""
        if self.measurement is None:
            return
        deadline = self.cutoff + SPARE_RELEASE_SECONDS
        if time.monotonic() >= deadline:
            return
        native_deadline = getattr(client,'native_deadline',None)
        try:
            with native_deadline(deadline) if callable(native_deadline) else nullcontext():
                received_at = time.monotonic()
                observed, physical = observe()
                if self.carry_started:
                    self.require_carry_route(client)
                elif as_bool(self.session.read(client,'loop_active',self.startup['deck'])):
                    return
        except (BridgeError,OSError,ValueError):
            if self.carry_started:
                self.decode_reuse = None
            return
        s = self.session
        with s.lock:
            if time.monotonic() >= deadline:
                return
            lease = self.rolling.archive_preparation_scope(s)
            if (not lease or self.rolling.opening_archive_scope(s)!=self.scope
                    or s.state['startup']['status']!='ready' or s.state.get('timedContinuation')):
                return
            current, paused = copilot_commands.playing_pair(s.state)
            if type(paused.get('loaded')) is not bool or not self.observe_program_clock(current):
                return
            if self.carry_started and (current!=observed or time.monotonic()-received_at+self.lead>=min(
                    physical,copilot_commands.continuation_runway(s.state['analysis'],current))):
                self.decode_reuse = None
                return
            previous_candidates = s.state['candidates']
            provider = self.scope[1][-1]
            allowed = lambda: (time.monotonic()<deadline and self.rolling.archive_preparation_scope(s)==lease
                               and self.rolling.opening_archive_scope(s)==self.scope)
            if self.source=='working-catalog':
                if not allowed() or not self.rolling.opening_working_candidate_current(s,self.track):
                    return
            elif not s.admit_recalled_metadata([self.track],provider=provider,authorize=allowed,
                                               preserve=tuple(row['id'] for row in previous_candidates)):
                    return
            track_id = self.track['id']
            published = False
            draft = None
            try:
                s.revise_queue([self.startup['openingId'],track_id],
                               reason=f"Continuing the set with {self.track['title']}.",source='planner',announce=False)
                draft = s.state['queuedUpdate']
                draft.update(status='analyzing',rollingTrackId=track_id,timedScope=self.scope[1][0],
                             timedReserveScope={'scope':self.scope[1],'trackIds':[track_id],
                                                'source':'curator-reference','openingPair':list(self.scope[7])})
                if s.queue_revision_authorized(draft):
                    published = s.fit_prepared_prefix(s.snapshot(),draft,{track_id:self.measurement},complete=True,
                                                      accept=self.proves_following_exit)
            except (BridgeError, OSError, ValueError):
                pass
            finally:
                if not published:
                    if draft is not None and s.state['queuedUpdate'] is draft:
                        s.update(queuedUpdate=None)
                    if self.source=='archive':
                        s.state['candidates'] = previous_candidates
            if published:
                s.update(rollingQueue={'status':'preparing','next':self.track['title']},
                         message='First successor verified for the next safe handoff.')
                s.event('The first successor is verified for the normal handoff.','queue-ready',
                        stage='first-successor-prepared',trackId=track_id,source=self.source)
