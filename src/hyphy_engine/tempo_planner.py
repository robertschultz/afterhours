"""Bounded tempo routes and native beat-timed ramps. No provider calls.

The agent may request a tempo for each track's outgoing handoff. The engine
validates playable overlap, measured space outside blends, and slew limits.
Legacy plans retain their fixed tempo until deliberately prepared again.
"""
import math
from hyphy_engine.playback import Action, PlaybackError as BridgeError, as_bool, execute_playback
from hyphy_engine.vdj_mixing import PlaybackAutomation

VERSION = 'afterhours.tempo.v1'
BPM_PER_BEAT = 1 / 32  # at most 2 BPM over sixteen bars
MAX_CHANGE = 4.0
SHARED_TEMPO_PITCH_PERCENT = 3.0
SETTLE_BEATS = 8
LATE_START_TOLERANCE_BEATS = 2
MAX_LATE_START_BEATS = 8
MAX_LATE_EXIT_SHIFT_BEATS = 8

class TempoRouteError(ValueError):
    def __init__(self, track, message):
        self.track = track
        super().__init__(message)


class RampWindowMissed(BridgeError):
    def __init__(self):
        super().__init__('The tempo ramp window was missed. No compressed ramp was sent.')

class FlatTempoChanged(BridgeError):
    """A solo track moved off its flat planned tempo without an active ramp."""
    def __init__(self):
        super().__init__('Tempo changed outside the prepared route. Take over or prepare again.')


def ramp_seconds(row, beats, *, start_delay=0):
    """Estimate elapsed seconds over an entry tempo and a linear per-beat ramp."""
    entry_tempo, exit_tempo = row['fromBpm'], row['toBpm']
    duration = row['durationBeats']
    if not duration or entry_tempo == exit_tempo:
        return beats * 60 / entry_tempo
    before = min(beats,row['startOffsetBeats']+start_delay)
    during = min(beats-before,duration)
    slope = (exit_tempo-entry_tempo) / duration
    elapsed = before * 60 / entry_tempo
    elapsed += 60 / slope * math.log1p(slope*during/entry_tempo)
    return elapsed + (beats-before-during) * 60 / exit_tempo


def ramp_start_bar(start, beat):
    delay = beat - start
    if delay > MAX_LATE_START_BEATS:
        raise RampWindowMissed()
    if delay <= LATE_START_TOLERANCE_BEATS:
        return start
    return start + 4 * math.ceil((delay - LATE_START_TOLERANCE_BEATS) / 4)


def delayed_ramp_start(row, start, beat, handoff_beat):
    """Check a full late ramp against a verified handoff and return its next bar."""
    next_bar = ramp_start_bar(start, beat)
    if (next_bar != start and (handoff_beat is None or
            max(beat, next_bar) + row['durationBeats'] + row['settleBeats'] + LATE_START_TOLERANCE_BEATS > handoff_beat)):
        raise RampWindowMissed()
    return next_bar

def finite(value, low, high):
    if type(value) not in (int,float) or not math.isfinite(value) or not low <= value <= high:
        raise ValueError('Invalid tempo plan value.')
    return float(value)

def required_ramp_beats(change):
    # Allow floating-point noise at an exact bar boundary.
    return math.ceil((abs(change)-1e-6)/(BPM_PER_BEAT*4))*4 if abs(change)>.02 else 0

def protected_handoff_tempo(state, order=None):
    """Tempo and pitch limit the exact applied route promises to a new recording."""
    recorded = state.get('order') or ()
    index = state.get('index')
    # A single-recording opener ranks with its separate startup tempo witness.
    if (len(recorded) < 2 or not state.get('entryCadence') or state.get('active') is not True or type(index) is not int
            or not 0 <= index < len(recorded) <= index + 2):
        return None
    if order is not None and order is not recorded and tuple(row['id'] for row in order) != tuple(
            row['id'] for row in recorded):
        return None  # A staged or reordered tail has no applied departure yet.
    if 'protectedHandoffTempo' in state:
        return state['protectedHandoffTempo']
    plan = state.get('executionPlan') or {}
    rows = plan.get('tempoSchedule') or ()
    if (plan.get('applied') is not True or len(rows) != len(recorded)
            or tuple(plan.get('orderIds') or ()) != tuple(track['id'] for track in recorded)):
        return None
    tail = rows[-1]
    limit = state.get('maxTempoShift',8)
    if tail.get('trackId') != recorded[-1]['id'] or tail.get('maxPitchPercent') != limit:
        return None
    try:
        return finite(tail.get('toBpm'),40,300), finite(limit,0,8)
    except ValueError:
        return None

def native_recording_tempo_window(target, max_pitch):
    """Invert the deck's pitch rule: native BPM × (1 + pitch) = handoff BPM."""
    shift = max_pitch / 100
    return max(40,(target-1e-6)/(1 + shift)), min(300,(target+1e-6)/(1 - shift))

def _requests(order, targets):
    if targets is None:
        return {}
    if not isinstance(targets,list) or len(targets)>len(order):
        raise ValueError('Invalid tempo targets.')
    known = {track['id'] for track in order}
    result = {}
    for row in targets:
        track_id = row.get('trackId') if isinstance(row,dict) else None
        if not isinstance(track_id,str) or track_id not in known or track_id in result:
            raise ValueError('Tempo targets must name distinct selected tracks.')
        result[track_id] = finite(row.get('bpm'),40,300)
    return result


def schedule(order, cues, transitions, opening=None, limit=8, targets=None, frozen=None, _estimated=False, *, shared_tempo_seconds=None):
    """Use exact measured spans, never ramp during a two-track overlap.

    frozen holds already heard/playing/cued rows when extending a running set.
    Explicit targets outside feasible space are held, never silently clipped.
    """
    finite(limit,0,8)
    if not order or len(cues)!=len(order):raise ValueError('Tempo planning needs every measured cue.')
    requests = _requests(order, targets)
    bpm=finite(opening if opening is not None else order[0]['bpm'],40,300)
    rows=[];frozen=frozen or []
    for i,track in enumerate(order):
        native=finite(track['bpm'],40,300);lo=native*(1-limit/100);hi=native*(1+limit/100)
        if not lo-1e-6<=bpm<=hi+1e-6:
            raise TempoRouteError(track,f'{track["title"]} needs {(bpm/native-1)*100:+.1f}% pitch at {bpm:g} BPM. Add intermediate tracks or use a separate set; the limit is {limit:g}%.')
        cue=cues[i];span=finite(cue['exitBeat']-cue['entryBeat'],8,4096)
        previous_blend=transitions[i-1]['fadeBeats'] if i else 0
        start=math.ceil((previous_blend+4)/4)*4
        beats=max(0,math.floor((span-SETTLE_BEATS-start)/4)*4)
        allowed=min(MAX_CHANGE,beats*BPM_PER_BEAT)
        if _estimated and i<len(frozen):
            # A running prefix was compiled against its actual cue/overlap.
            # The generic selection estimate must not replace those timings.
            allowed=min(MAX_CHANGE,finite(frozen[i].get('durationBeats'),0,4096)*BPM_PER_BEAT)
        next_track=order[i+1] if i+1<len(order) else None
        # The outgoing target must be playable by both recordings. The ramp
        # itself stays within this deck's pitch range at every point.
        if next_track:
            n=finite(next_track['bpm'],40,300)
            lo=max(lo,n*(1-limit/100));hi=min(hi,n*(1+limit/100))
        lo=max(lo,bpm-allowed);hi=min(hi,bpm+allowed)
        if lo>hi+1e-6:
            t=next_track or track
            raise TempoRouteError(t,f'{track["title"]} → {t["title"]} has no safe tempo route in this excerpt. Add an intermediate track or allow longer playback; {beats//4} bars permit at most {allowed:g} BPM of change.')
        desired=requests.get(track['id'], next_track['bpm'] if next_track else bpm)
        if i<len(frozen):
            row=dict(frozen[i])
            if row.get('trackId')!=track['id'] or abs(row['fromBpm']-bpm)>.001:
                raise ValueError('Protected tempo route changed.')
            desired=row['toBpm']
            if track['id'] in requests and abs(requests[track['id']]-desired)>.001:
                raise ValueError('The playing and cued tempo targets are protected.')
            frozen_duration=finite(row.get('durationBeats'),0,4096 if _estimated else beats)
            frozen_start=finite(row.get('startOffsetBeats'),0 if _estimated or not frozen_duration else start,4096 if _estimated else span)
            if (abs(desired-bpm)>frozen_duration*BPM_PER_BEAT+1e-6 or
                    not _estimated and frozen_start+frozen_duration>span-SETTLE_BEATS or row.get('maxPitchPercent')!=limit):
                raise ValueError('Protected tempo ramp is outside measured limits.')
            if not lo-1e-6<=desired<=hi+1e-6:raise TempoRouteError(next_track or track,'The new recording cannot join the protected tempo route. Keep the cued handoff and choose an intermediate track.')
            rows.append(row);bpm=desired;continue
        if track['id'] in requests and not lo-1e-6<=desired<=hi+1e-6:
            raise TempoRouteError(track,f'Requested {desired:g} BPM is outside the measured ramp for {track["title"]}; this excerpt permits {lo:.2f}–{hi:.2f} BPM.')
        target=round(max(lo,min(hi,desired)),6)
        change=target-bpm
        # Native BPM readings are floats. Rounding a target to six decimals
        # can put an exact bar-length ramp a fraction of a micro-BPM above
        # its boundary; do not invent another four beats for that noise.
        ramp_beats=required_ramp_beats(change)
        if ramp_beats==0:target=bpm
        if ramp_beats>beats:raise ValueError('Tempo ramp exceeds the available measured body.')
        rows.append({'trackId':track['id'],'fromBpm':round(bpm,6),'toBpm':target,
            'startOffsetBeats':start,'durationBeats':ramp_beats,'settleBeats':SETTLE_BEATS,
            'maxPitchPercent':limit,'reason':('Hold tempo through the handoff.' if not ramp_beats else
            f'Gradually move {bpm:.2f} → {target:.2f} BPM over {ramp_beats//4} bars, outside the blend.')})
        bpm=target
    if shared_tempo_seconds is not None and not frozen and not requests and any(row['durationBeats'] for row in rows):
        # Keep the legacy route's terminal pitch so a later append retains its
        # full runway, even when every row of this opening becomes protected.
        terminal = rows[-1]['toBpm']
        tolerance = min(limit, SHARED_TEMPO_PITCH_PERCENT) / 100
        # A revision can retain just the first two rows. Preserve the legacy
        # departure at every such boundary, including interior turns.
        from hyphy_engine.cue_planner import excerpt_beats
        launch = opening if opening is not None else order[0]['bpm']
        same_span = excerpt_beats(shared_tempo_seconds, launch) == excerpt_beats(shared_tempo_seconds, terminal)
        stable_departures = all(abs(row['toBpm'] - terminal) <= 1e-6 for row in rows[1:])
        if same_span and stable_departures and all(abs(terminal / track['bpm'] - 1) <= tolerance + 1e-12 for track in order):
            holds = [{'trackId': track['id'], 'bpm': terminal} for track in order]
            return schedule(order, cues, transitions, terminal, limit, holds)
    return rows

def estimate(order,seconds=30,limit=8,targets=None,opening=None,frozen=None,*,excerpt_tempo=None):
    # Selection-time feasibility; compilation rechecks actual measured spans.
    from hyphy_engine.cue_planner import excerpt_beats
    opening=opening if opening is not None else order[0]['bpm']
    span=excerpt_beats(seconds,opening if excerpt_tempo is None else excerpt_tempo)
    blend=min(32 if seconds<=30 else 64,span//2)
    cues=[{'entryBeat':0,'exitBeat':span} for t in order]
    return schedule(order,cues,[{'fadeBeats':blend} for _ in order[1:]],opening,limit,targets,frozen,_estimated=True)


def check_extension(order, seconds, limit, targets, opening, frozen, heard):
    """Check a live suffix from the final already-measured recording."""
    offset = heard-1
    requests = _requests(order, targets)
    for index in range(heard):
        row = frozen[index]
        track_id = order[index]['id']
        if row.get('trackId') != track_id:
            raise ValueError('Protected tempo route changed.')
        if track_id in requests and abs(requests[track_id]-row['toBpm'])>.001:
            raise ValueError('The playing and cued tempo targets are protected.')
    suffix = order[offset:]
    future_targets = [{'trackId': track['id'], 'bpm': requests[track['id']]}
                      for track in suffix if track['id'] in requests]
    # Keep one frozen boundary row so the playing row retains its preceding
    # overlap and the new suffix begins at the actual handoff tempo.
    estimate(suffix, seconds, limit, future_targets, frozen[offset]['fromBpm'], frozen[offset:],
             excerpt_tempo=opening if opening is not None else order[0]['bpm'])

class TempoRamp(PlaybackAutomation):
    """One full-length native ramp with readbacks for drift and takeover."""
    NAME='hyphy_engine_tempo'
    def __init__(self,q,send,event=lambda *a,**k:None):
        self.q=q;self.send=send;self.event=event;self.running=False;self.done=False
        self.row=None;self.samples=[];self.reserved_exit=None;self.reserved_owner=None
        self.observed_flat=False;self.original_target=None
        self.opening_refinements=0;self.opening_successor_committed=False
    def arm(self,track,deck,row,entry):
        self.track=track;self.deck=deck;self.row=dict(row);self.entry=entry
        self.running=False;self.done=not row['durationBeats'];self.samples=[]
        self.reserved_exit=None;self.reserved_owner=None
        self.observed_flat=False
        self.original_target=row['toBpm']
        self.opening_refinements=0;self.opening_successor_committed=False

    def accept_observed_flat(self, current):
        bpm=current['bpm']
        self.observed_flat=True
        self.row={**self.row,'fromBpm':bpm,'toBpm':bpm,
                  'reason':'Held the verified native tempo on the unchanged playing recording.'}
        self.samples=[{'beat':current['beatPosition'],'bpm':bpm}]

    def observed_tempo_for_flat_row(self,row):
        if self.observed_flat and not row['durationBeats'] and abs(row['fromBpm']-self.original_target)<=.001:
            return self.row['toBpm']
        return None
    def tick(self,client,current,incoming,*,handoff_beat=None):
        if not self.row:return None
        row=self.row;beat=current['beatPosition'];start=self.entry+row['startOffsetBeats']
        if current.get('id')!=self.track['id'] or not current.get('playing'):
            raise BridgeError('Tempo scheduling stopped after a deck or transport change.')
        if self.running and incoming and incoming.get('playing'):
            self.cancel(client);raise BridgeError('The other deck started during a solo tempo ramp. Scheduling stopped.')
        if self.done:
            if abs(current['bpm']-row['toBpm'])>.2:
                if (not row['durationBeats'] and (not self.observed_flat
                        or self.opening_successor_committed and self.opening_refinements==1)):
                    raise FlatTempoChanged()
                raise BridgeError('Tempo changed outside the prepared route. Take over or prepare again.')
            result={'status':'complete','targetBpm':row['toBpm']}
            if self.observed_flat:
                result.update(plannedBpm=self.original_target,basis='verified-flat-recovery')
            return result
        if not self.running:
            if abs(current['bpm']-row['fromBpm'])>.2:raise BridgeError('Playing tempo changed before its ramp. No tempo command sent.')
            if beat<start:return {'status':'waiting','targetBpm':row['toBpm']}
            # A following load can occupy the first beats, but only a
            # verified future exit can authorize the original full ramp.
            if beat < delayed_ramp_start(row,start,beat,handoff_beat):
                return {'status':'waiting','targetBpm':row['toBpm']}
            if incoming and incoming.get('playing'):raise BridgeError('Tempo ramps require a solo playing deck.')
            if as_bool(self.read_field(client, 'linked_pitch')):raise BridgeError('Turn off linked pitch before the set; the tempo ramp did not change it.')
            native=finite(self.read_field(client, 'original_bpm', self.deck),40,300)
            ratio=row['toBpm']/native
            if abs(ratio-1)>row['maxPitchPercent']/100+1e-6:raise BridgeError('Native tempo refinement exceeds the ramp pitch limit.')
            width=finite(self.read_field(client, 'pitch_range', self.deck),.001,1)
            slider=finite(self.read_field(client, 'pitch_slider', self.deck),0,1)
            goal=.5+(ratio-1)/(2*width)
            if not 0<=goal<=1:raise BridgeError('The native pitch slider range cannot reach the planned tempo.')
            if self.read_field(client, 'selection_id', self.deck)!=self.track['engine']['selection_id']:
                raise BridgeError('The ramp recording changed.')
            # Native timing continues smoothly between network polls. Register
            # ownership BEFORE dispatch so errors/takeover always cancel it.
            self.running=True;self.start=beat
            # Bind the repeat's beat clock as well as its pitch action to the
            # playing deck; background catalog/loading can change selection.
            self.execute(client, Action('ramp', self.deck,
                                       (self.NAME, 'pitch_slider', self.deck, slider, goal, row['durationBeats'])))
            if beat-start>LATE_START_TOLERANCE_BEATS:
                self.event('Started the full tempo ramp at a nearby bar before the verified handoff.','tempo')
            self.event(row['reason'],'tempo')
        progress=max(0,min(1,(beat-self.start)/row['durationBeats']))
        expected=row['fromBpm']+(row['toBpm']-row['fromBpm'])*progress
        if abs(current['bpm']-expected)>.45:
            self.cancel(client);raise BridgeError('Native tempo diverged from its ramp. Scheduling stopped for manual control.')
        self.samples.append({'beat':beat,'bpm':current['bpm']});self.samples=self.samples[-64:]
        if beat>=self.start+row['durationBeats']:
            error = abs(current['bpm']-row['toBpm'])
            settled = beat>self.start+row['durationBeats']+2
            # Native pitch ramp quantization can settle a few hundredths of
            # a BPM from target. Keep the tight early readback, then accept
            # the settled endpoint only inside the handoff's matching budget.
            if error <= .03 or (settled and error <= .10):
                self.cancel(client);self.done=True
                self.event(f'Tempo confirmed at {current["bpm"]:.2f} BPM.','tempo-complete')
            elif settled:
                self.cancel(client);raise BridgeError('Tempo ramp endpoint was not confirmed. No transition was started.')
        return {'status':'complete' if self.done else 'ramping','fromBpm':row['fromBpm'],
                'targetBpm':row['toBpm'],'progress':progress,'observedBpm':current['bpm']}
    def cancel(self,client):
        if self.running:
            # Cleanup must work even after the session cancellation flag is set.
            execute_playback(client, Action('cancel_ramp', self.deck, (self.NAME,)))
            self.running=False
