"""Start the selected opening recording before preparing its handoff.

Runs inside the session's sole OSC worker. A/B stay under that owner while
the existing isolated Deck 3 mailbox measures the opening pair. No model
request, audible-deck scan, speculative transition, or repeated Play occurs.
"""
from contextlib import nullcontext, suppress
import copy
import math
import queue
from statistics import median
import threading
import time
import uuid
from hyphy_engine.playback import Action, PlaybackError as BridgeError, as_bool
from hyphy_engine.vdj_mixing import TransitionMixer
from hyphy_engine.background_analysis import SpareLoadIdentityUnconfirmed
from hyphy_engine.preparation_pool import PreparationPool as BackgroundAnalysis
from hyphy_engine.opening_successor import OpeningSuccessor
from hyphy_engine import copilot_commands, cue_planner, deck_rotation, opening_recovery, tempo_planner
from hyphy_engine.deck_rotation import TWO
from hyphy_engine.catalog import recording_digest
from hyphy_engine.queue_eligibility import preview_tail, QueueEligibilityHeld, skipped_message
from hyphy_engine.recording_availability import PREVIEW_ONLY
from hyphy_engine.track_metadata import musical_key, repeats_work, work_history


OPENING_VARIETY_PROBE_SECONDS = .25
OPENING_TEMPO_GUARD_BPM = .15
OPENING_SETTLEMENT_MAX_BPM = .35
OPENING_SETTLEMENT_MAX_RATIO = .0025
OPENING_SETTLEMENT_AGREEMENT_BPM = .03
OPENING_SETTLEMENT_CLOCK_SLACK_SECONDS = .5
OPENING_STALL_BEAT_LIMIT = .025
OPENING_STALL_SECONDS_LIMIT = .025
OPENING_CONFIRM_BEAT_ADVANCE = .05
OPENING_CONFIRM_CLOCK_SLACK_SECONDS = .25
OPENING_CONFIRM_GRID_SLACK_BEATS = .125
OPENING_GRID_SETTLEMENT_SECONDS = 1.65
OPENING_GRID_SETTLEMENT_MEDIA_SLACK = .075
OPENING_GRID_SETTLEMENT_SPREAD = .10
OPENING_GRID_CLOCK_READ_SECONDS = .12
OPENING_GRID_CHANGED = 'The opening beat grid changed while verifying playback. No second Play was sent.'
ROLLING_OPENER_PREPARE = (Action('reset_pitch',1),Action('key_lock',1),Action('seek_first_beat',1),
                          Action('set_crossfader',args=(0,)))


class OpeningHandoffHeld(BridgeError):
    """The opening is confirmed playing, but its next handoff needs evidence."""
    pass


class SoloOpeningUnconfirmed(BridgeError):
    """A solo native Play was sent without a confirmed opening clock."""


class OpeningAlternateRevoked(OpeningHandoffHeld):
    """Only the optional pick lost authority. The original handoff still owns the slot."""


class OpeningClockStalled(BridgeError):
    """The confirmed Play stayed at the exact cue and produced no signal."""


class OpeningClockFrozenWithMeter(BridgeError):
    """The native cue and its positive deck meter repeated without advancing."""
    def __init__(self, evidence, message):
        self.evidence = evidence
        super().__init__(message)


def measured_plan(snapshot, order, measured, current, lead_seconds=28):
    """Fit a future verified exit while leaving the already playing audio alone."""
    evidence={row['id']:copy.deepcopy(row) for row in measured}
    first=evidence[order[0]['id']]
    first['cueCandidates'] = [cue for cue in first['cueCandidates'] if cue.get('replayVerified') is True]
    cadence = snapshot.get('entryCadence')
    entry = snapshot.get('startup') or {}
    if cadence and 'entryBeat' in entry:
        # Keep the measured windows in the plan. Their final feasibility is
        # established after the incoming deck and mixer are actually ready.
        target = entry['entryBeat'] + cadence[0] * current['bpm'] / 60
        media_window = (copilot_commands.playlist_opening_media_window(current,entry,cadence[0])
                        if 'playlistOpeningNativeBpm' in entry else None)
        opening = copilot_commands.verified_outro(first['cueCandidates'],
            current['beatPosition']+copilot_commands.HANDOFF_LEAD_BEATS, target, 8, allow_bar_shift=True,
            media_window=media_window)
        reason = 'Measured exit near the requested first entry interval, pending the incoming deck and mixer readback.'
    else:
        earliest=current['beatPosition']+lead_seconds*current['bpm']/60
        default_exits = [cue for cue in first['cueCandidates'] if cue['exitBeat'] >= earliest]
        if not default_exits:
            raise ValueError('The opening track is playing, but no verified exit remains with enough time to prepare the next deck.')
        usable=[c for c in default_exits if c['maxBlendBeats']>=8]
        if not usable:
            raise ValueError('The opening track is playing, but no verified exit supports a handoff.')
        # This candidate supplies the exit only. The playing entry is fixed.
        opening = min(usable,key=lambda c:c['exitBeat'])
        reason = 'Earliest verified exit with time to prepare the incoming deck.'
    tracks=[evidence[t['id']] for t in order]
    report=cue_planner.attach_candidates({'tracks':tracks},
        {t['id']:t['cueCandidates'] for t in tracks},snapshot['secondsPerTrack'],current['bpm'],
        snapshot.get('tempoTargets'),snapshot.get('maxTempoShift',8))
    fixed={'trackId':order[0]['id'],'fromBpm':current['bpm'],'toBpm':current['bpm'],
           'startOffsetBeats':4,'durationBeats':0,'settleBeats':8,
           'maxPitchPercent':snapshot.get('maxTempoShift',8),'reason':'Opening recording is already playing at its observed tempo.'}
    seed={**snapshot,'analysis':report,
          'executionPlan':{'applied':True,'orderIds':[order[0]['id']],'targetBpm':current['bpm'],'tempoSchedule':[fixed]},
          'aiReview':{'decision':'propose','secondsBetweenEntries':snapshot['secondsPerTrack'],
                      'selections':[{'trackId':order[0]['id'],'candidateId':opening['id'],
                                     'reason':reason}],
                      'transitions':[]}}
    prepared=cue_planner.complete_background_queue(seed,order,tracks,
        'Opening music started first; the upcoming handoff uses verified spare-deck measurements.',1,
        tempo_targets=snapshot.get('tempoTargets'))
    prepared['executionPlan']['source']='Operator-requested start; local measured cue planning'
    prepared['aiReview']['source']=prepared['executionPlan']['source']
    # Recompile after setting provenance so the execution identity is reproducible.
    prepared['executionPlan']=cue_planner.compile_plan(prepared['aiReview'],prepared['analysis'],order,
                                                       snapshot['secondsPerTrack'],snapshot['mixStyle'])
    return prepared


def timed_opening_window(prepared, current, actual_entry, interval, fade_beats, *, pair_ready=False):
    """Retiming never seeks the opening or shortens the verified fade."""
    try:
        return copilot_commands.retime({**prepared,'index':0},current,fade_beats,
                                       entry_interval=interval,actual_entry=actual_entry,
                                       cadence_stage='opening-pair-ready' if pair_ready else 'opening-started')
    except copilot_commands.NoVerifiedHandoff as exc:
        raise OpeningHandoffHeld(str(exc)) from exc


def opening_cue_at_entry(beat, seconds, entry_beat, entry_seconds):
    return (all(type(value) in (float,int) and math.isfinite(value) for value in (beat,seconds))
            and abs(beat-entry_beat)<=OPENING_STALL_BEAT_LIMIT
            and abs(seconds-entry_seconds)<=OPENING_STALL_SECONDS_LIMIT)


def quiet_opening_cue(current, entry_beat, entry_seconds):
    level = current.get('level')
    return (type(level) in (float,int) and level==0
            and opening_cue_at_entry(current.get('beatPosition'),current.get('position'),entry_beat,entry_seconds))


def require_solo_opening_route(session, client, deck, track_id, roster, reading):
    """Check peers outside the regular A/B telemetry as well as observed controls."""
    if (reading.get('crossfader')!=0 or any(row.get('playing') is not False for row in reading['decks'] if row['deck']!=deck)
            or session.read(client,'deck_count')!=len(roster)
            or as_bool(session.read(client,'automix'))
            or not as_bool(session.read(client,'crossfader_side',deck,'left'))
            or any(as_bool(session.read(client,'playing',peer)) for peer in roster if peer!=deck)
            or session.read(client,'crossfader')!=0
            or session.read(client,'recording_id',deck)!=track_id
            or not as_bool(session.read(client,'playing',deck))):
        raise BridgeError('The solo opening route changed while verifying playback. No second Play was sent.')


def require_initial_grid_ownership(session, client, deck, track_id, roster, reading, bpm, authorize, cutoff):
    """Bracket an exceptional clock witness with exact native control readbacks."""
    deadline = getattr(client,'native_deadline',None)
    if not callable(deadline) or time.monotonic() >= cutoff:
        raise BridgeError(OPENING_GRID_CHANGED)
    with deadline(cutoff):
        authorize()
        native = session.read(client,'original_bpm',deck)
        pitch = session.read(client,'pitch_slider',deck)
        linked_decks = (deck, deck+2) if deck+2 in roster else (deck,)
        if (any(type(value) not in (int,float) or not math.isfinite(value) for value in (native,pitch))
                or abs(native-bpm) > OPENING_SETTLEMENT_AGREEMENT_BPM or abs(pitch-.5) > .0001
                or as_bool(session.read(client,'linked_pitch'))
                or any(as_bool(session.read(client,'dual_deck_mode',other)) for other in linked_decks)
                or as_bool(session.read(client,'loop_active',deck)) or as_bool(session.read(client,'loop_roll_mode',deck))):
            raise BridgeError(OPENING_GRID_CHANGED)
        require_solo_opening_route(session,client,deck,track_id,roster,reading)
        authorize()
        if time.monotonic() >= cutoff:
            raise BridgeError(OPENING_GRID_CHANGED)


def read_initial_grid_clock(session, client, deck, cutoff):
    """Keep elapsed and beat readings adjacent to avoid the full telemetry skew."""
    from hyphy_engine.vdj_session import number

    started = time.monotonic()
    with client.native_deadline(min(cutoff,started+OPENING_GRID_CLOCK_READ_SECONDS)):
        bpm = number(session.read(client,'bpm',deck),40,300)
        before = number(session.read(client,'position_ms',deck),-3_600_000,3_600_000)/1000
        beat = number(session.read(client,'beat_position',deck),-10000,100000)
        after = number(session.read(client,'position_ms',deck),-3_600_000,3_600_000)/1000
    finished = time.monotonic()
    if (finished>=cutoff or finished-started>=OPENING_GRID_CLOCK_READ_SECONDS
            or not 0<=after-before<=finished-started+OPENING_STALL_SECONDS_LIMIT):
        raise BridgeError(OPENING_GRID_CHANGED)
    return beat,(before+after)/2,bpm,started,finished


def settle_initial_grid(session, client, deck, track_id, roster, reading, entry_beat, entry_seconds,
                        initial_bpm, dispatched, authorize):
    """Resolve one possible first-frame beat origin change without transport writes."""
    cutoff = dispatched+OPENING_GRID_SETTLEMENT_SECONDS
    if not callable(getattr(client,'native_deadline',None)):
        return None
    beat,position,bpm,_,_ = read_initial_grid_clock(session,client,deck,cutoff)
    baseline_bpm = bpm
    possible_origin = beat-(position-entry_seconds)*bpm/60
    if abs(possible_origin-entry_beat)<=OPENING_CONFIRM_GRID_SLACK_BEATS:
        return None  # The apparent change was only the full telemetry read skew.
    if abs(abs(possible_origin-entry_beat)-1)>OPENING_CONFIRM_GRID_SLACK_BEATS:
        raise BridgeError(OPENING_GRID_CHANGED)

    origins = []
    previous = first_frame = None
    for index in range(3):
        if index:
            session.sleep(.2)
            with client.native_deadline(cutoff):
                reading=session.telemetry(client,clock_only=True)
        current = reading['decks'][deck-1]
        if current.get('id')!=track_id or current.get('playing') is not True:
            raise BridgeError(OPENING_GRID_CHANGED)
        require_initial_grid_ownership(session,client,deck,track_id,roster,reading,bpm,authorize,cutoff)
        # This clock group follows the last native ID/route read, including on
        # the terminal frame, so a same-recording seek during that read is seen.
        frame = read_initial_grid_clock(session,client,deck,cutoff)
        beat,position,current_bpm,started,finished = frame
        origin = beat-(position-entry_seconds)*current_bpm/60
        elapsed = position-entry_seconds
        slack = OPENING_GRID_SETTLEMENT_MEDIA_SLACK
        if (abs(origin-possible_origin)>OPENING_GRID_SETTLEMENT_SPREAD
                or abs(current_bpm-initial_bpm)>OPENING_TEMPO_GUARD_BPM
                or abs(current_bpm-baseline_bpm)>OPENING_SETTLEMENT_AGREEMENT_BPM
                or started<=dispatched or not OPENING_STALL_SECONDS_LIMIT<elapsed<=finished-dispatched+slack):
            raise BridgeError(OPENING_GRID_CHANGED)
        if previous is not None:
            movement = position-previous[1]
            beat_movement = beat-previous[0]
            if (started<=previous[4] or movement<=OPENING_STALL_SECONDS_LIMIT
                    or not started-previous[4]-slack<=movement<=finished-previous[3]+slack
                    or position-first_frame[1]<started-first_frame[4]-slack
                    or beat_movement<=OPENING_CONFIRM_BEAT_ADVANCE
                    or abs(beat_movement-movement*current_bpm/60)>OPENING_GRID_SETTLEMENT_SPREAD
                    or any(abs(origin-other)>OPENING_GRID_SETTLEMENT_SPREAD for other in origins)):
                raise BridgeError(OPENING_GRID_CHANGED)
        else:
            first_frame = frame
        authorize()
        if time.monotonic()>=cutoff:
            raise BridgeError(OPENING_GRID_CHANGED)
        origins.append(origin)
        previous = frame
        bpm = current_bpm

    decks = list(reading['decks'])
    decks[deck-1] = {**decks[deck-1],'beatPosition':beat,'position':position,'bpm':bpm}
    return {**reading,'decks':decks,'entryGridSettlement':{'entryBeat':median(origins),
                                                        'previousBeat':entry_beat,'frames':len(origins)}}


def confirm_started(session, client, deck, track_id, entry_beat, *, stalled_entry=None, play_requested_at=None,
                    solo_roster=(), grid_authorize=None, initial_native_bpm=None):
    """A Play flag alone does not confirm that the native audio clock is running."""
    stayed_quiet = stalled_entry is not None
    could_be_frozen = stayed_quiet and bool(solo_roster) and play_requested_at is not None
    frozen = None
    previous = (entry_beat,stalled_entry,None,play_requested_at,play_requested_at) if stayed_quiet else None
    sampled_after_play = False
    for _ in range(12):
        session.sleep(.2)
        before_read = time.monotonic() if previous is not None else None
        reading=session.telemetry(client)
        after_read = time.monotonic() if previous is not None else None
        current=reading['decks'][deck-1]
        if not current.get('playing') or current.get('id')!=track_id:
            raise BridgeError('Playback was not confirmed. No second Play was sent.')
        beat = current['beatPosition']
        if previous is None:
            if beat>entry_beat+OPENING_CONFIRM_BEAT_ADVANCE:
                return reading
            continue  # Other playback paths retain their original confirmation rules.
        seconds,bpm = current.get('position'),current.get('bpm')
        if (any(type(value) not in (float,int) or not math.isfinite(value) for value in (beat,seconds,bpm))
                or not 40<=bpm<=300):
            raise BridgeError('The opening clock reading was unavailable. No second Play was sent.')
        if solo_roster:
            require_solo_opening_route(session,client,deck,track_id,solo_roster,reading)
        previous_beat, previous_seconds, previous_bpm, previous_start, previous_end = previous
        elapsed_advance = seconds-previous_seconds
        beat_advance = beat-previous_beat
        # Deck A's value can arrive well before the other deck reads finish.
        # The latest possible current reading minus the earliest prior reading bounds its advance.
        if (elapsed_advance < -OPENING_STALL_SECONDS_LIMIT or previous_start is not None
                and elapsed_advance > max(0,after_read-previous_start)+OPENING_CONFIRM_CLOCK_SLACK_SECONDS):
            raise BridgeError('The opening position changed while verifying playback. No second Play was sent.')
        skew = after_read-before_read + (previous_end-previous_start if sampled_after_play else 0)
        min_beats = max(0,elapsed_advance-skew)*min(bpm,previous_bpm or bpm)/60-OPENING_CONFIRM_GRID_SLACK_BEATS
        max_beats = max(0,elapsed_advance+skew)*max(bpm,previous_bpm or bpm)/60+OPENING_CONFIRM_GRID_SLACK_BEATS
        grid_changed = beat_advance>max_beats or beat_advance < -OPENING_CONFIRM_GRID_SLACK_BEATS
        origin_shift = beat_advance-elapsed_advance*bpm/60
        # Full telemetry reads beat before elapsed. Their separation can
        # reduce the apparent origin shift by up to this read span in beats.
        could_hide_origin_shift = origin_shift+skew*bpm/60>=1-OPENING_CONFIRM_GRID_SLACK_BEATS
        if (not sampled_after_play and callable(grid_authorize) and solo_roster and play_requested_at is not None
                and initial_native_bpm is not None and (grid_changed or elapsed_advance>OPENING_STALL_SECONDS_LIMIT
                    and (abs(origin_shift)>.5 or could_hide_origin_shift))):
            settled = settle_initial_grid(session,client,deck,track_id,solo_roster,reading,entry_beat,
                                          stalled_entry,initial_native_bpm,play_requested_at,grid_authorize)
            if settled is not None:
                return settled
        if grid_changed:
            raise BridgeError(OPENING_GRID_CHANGED)
        if (sampled_after_play and before_read>previous_end and beat_advance>=min_beats
                and elapsed_advance>OPENING_STALL_SECONDS_LIMIT and seconds>stalled_entry+OPENING_STALL_SECONDS_LIMIT
                and beat_advance>OPENING_CONFIRM_BEAT_ADVANCE and beat>entry_beat+OPENING_CONFIRM_BEAT_ADVANCE):
            return reading
        if could_be_frozen:
            level = current.get('level')
            evidence = (beat,seconds,level)
            could_be_frozen = (before_read>previous_end and type(level) in (int,float) and 0<level<=1
                               and opening_cue_at_entry(beat,seconds,entry_beat,stalled_entry)
                               and (frozen is None or evidence==frozen))
            if could_be_frozen:
                frozen = evidence
        previous = (beat,seconds,bpm,before_read,after_read)
        sampled_after_play = True
        if stayed_quiet:
            stayed_quiet = (reading.get('crossfader')==0 and quiet_opening_cue(current,entry_beat,stalled_entry)
                            and all(row.get('playing') is False for row in reading['decks'] if row is not current))
    message = 'Playback was reported but the playhead did not advance. Check the audio output. No second Play was sent.'
    if could_be_frozen and frozen is not None:
        raise OpeningClockFrozenWithMeter(frozen,message)
    failure = OpeningClockStalled if stayed_quiet else BridgeError
    raise failure(message)


def pause_stalled_opening(session, client, track, startup, folder_id, roster, authorize, *, frozen=None):
    from hyphy_engine.vdj_catalog import valid_stalled_opening_cue
    from hyphy_engine.vdj_session import number
    from hyphy_engine.virtualdj_playback import StalledOpeningCleanupUnconfirmed

    pause = getattr(client,'guarded_stalled_opening_pause',None)
    deadline = getattr(client,'native_deadline',None)
    if not callable(pause) or not callable(deadline):
        return False
    cutoff = time.monotonic()+2

    def exact_route(playing):
        if (any(as_bool(session.read(client,'playing',deck))!=(playing and deck==1) for deck in roster)
                or as_bool(session.read(client,'automix')) or number(session.read(client,'crossfader'),0,1)!=0
                or not session.matches_recording(client,track,1)):
            return False
        if frozen is not None:
            if (session.read(client,'deck_count')!=len(roster) or as_bool(session.read(client,'loop_active',1))
                    or not as_bool(session.read(client,'crossfader_side',1,'left'))):
                return False
            if not playing:
                return True
            level = session.read(client,'signal_level',1)
            return type(level) in (int,float) and level==frozen[2]
        meters = (session.read(client,'signal_level'), session.read(client,'pre_fader_signal_level'),
                  session.read(client,'pre_fader_signal_level',1))
        return all(type(level) in (int,float) and level==0 for level in meters)

    def raw_clock():
        return (number(session.read(client,'beat_position',1),-10_000,100_000),
                number(session.read(client,'position_ms',1),-3_600_000,3_600_000))

    try:
        with deadline(cutoff), session.preparation_authority(authorize):
            if not exact_route(True):
                return False
            latest = session.telemetry(client,clock_only=True)['decks'][0]
            if latest.get('id')!=track['id'] or latest.get('playing') is not True:
                return False
            options = {}
            if frozen is not None:
                beat, position_ms = raw_clock()
                if ((latest.get('beatPosition'),latest.get('position'),latest.get('level'))!=frozen
                        or (beat,position_ms/1000)!=frozen[:2]):
                    return False
                options['frozen_level'] = frozen[2]
            else:
                if not quiet_opening_cue(latest,startup['entryBeat'],startup['entrySeconds']):
                    return False
                beat, position_ms = latest['beatPosition'],round(latest['position']*1000,6)
            if not pause(selection_id=track['engine']['selection_id'],folder_id=folder_id,deck_count=len(roster),
                         beat=beat,position_ms=position_ms,cutoff=cutoff,
                         dispatch=lambda command:session.send(client,command),**options):
                return False
            paused = session.telemetry(client,clock_only=True)
            after = paused['decks'][0]
            if (after.get('id')!=track['id'] or paused['crossfader']!=0
                    or any(row.get('playing') is not False for row in paused['decks']) or not exact_route(False)):
                return False
            if frozen is not None:
                if ((after.get('beatPosition'),after.get('position'))!=frozen[:2]
                        or raw_clock()!=(beat,position_ms) or not exact_route(False)):
                    return False
                with session.lock:
                    authorize()
                    return time.monotonic()<cutoff
            if not quiet_opening_cue(after,startup['entryBeat'],startup['entrySeconds']):
                return False
            target = session.loader.paused_target(client,1)
            paused_beat, paused_ms = raw_clock()
            cue={'beat':paused_beat,'positionMs':paused_ms,
                 'crossfader':0,'deckCount':len(roster),'target':target}
            if (cue['beat']!=after['beatPosition'] or abs(cue['positionMs']-after['position']*1000)>.000001
                    or not as_bool(session.read(client,'crossfader_side',1,'left')) or not exact_route(False)
                    or not valid_stalled_opening_cue(cue,track['engine']['selection_id'])):
                return False
            with session.lock:
                authorize()
                return cue if time.monotonic()<cutoff else False
    except StalledOpeningCleanupUnconfirmed:
        session.remember_cleanup_failure('stalled-opener-guard',None)
        session.event('The stalled opener guard could not be cleared. Stop to verify native cleanup before restarting.',
                      'opening',deck=1,status='cleanup-pending')
        return False
    except (BridgeError,OSError,ValueError):
        return False  # An unconfirmed Pause never grants a new opening.


def ready_opening_alternate(session, state, order, prepared, direction, current, incoming):
    """Consider only a cached exact cue already loaded on the paused incoming deck."""
    if incoming.get('loaded') is not True or incoming.get('playing') is not False:
        return None
    baseline = prepared['executionPlan']
    original = baseline['selections'][0]
    runway = (original['exitBeat'] - current['beatPosition']) * 60 / current['bpm']
    # Reserve the local comparison, the native readback and an equal margin.
    reserve = opening_recovery.REPLAN_LEAD_SECONDS + 3 * OPENING_VARIETY_PROBE_SECONDS
    if runway < reserve:
        return None
    track = opening_recovery.prefer_distinct_successor(session,state,order,direction,current['bpm'],incoming.get('id'))
    if track is None:
        return None
    cached = session.analysis_cache.get(track['id'])
    if (not cue_planner.cached_cue_preparation(cached,state['secondsPerTrack'],False)
            or cached.get('id')!=track['id'] or not any(cue.get('replayVerified') is True for cue in cached['cueCandidates'])):
        return None
    results = queue.SimpleQueue()

    def compare():
        # This worker never sees the native connection or updates the session.
        # Slow cache storage cannot keep the original prepared exit waiting.
        try:
            cue_planner.verify_receipts({'tracks':[cached]})
            candidate = {**track,'bpm':cached['bpm'],'camelot':cached.get('camelot'),'engineChecked':True}
            alternate = measured_plan(state,[order[0],candidate],[prepared['analysis']['tracks'][0],cached],current)
        except (OSError,ValueError,KeyError,TypeError):
            results.put(None)
        else:
            results.put((candidate,alternate))

    before = time.monotonic()
    try:
        threading.Thread(target=compare,daemon=True,name='opening-variety-cache').start()
        result = results.get(timeout=OPENING_VARIETY_PROBE_SECONDS)
    except (queue.Empty,RuntimeError):
        return None
    if result is None:
        return None
    candidate, alternate = result
    plan = alternate['executionPlan']
    if (time.monotonic()-before > OPENING_VARIETY_PROBE_SECONDS
            or plan['selections'][0]['exitBeat'] != original['exitBeat']
            or plan['transitions'][0]['fadeBeats'] != baseline['transitions'][0]['fadeBeats']):
        return None
    return candidate, alternate


def confirm_ready_alternate(session, client, candidate, plan, opener, authorize):
    """Read a pre-cued deck only. Optional rotation never seeks or changes pitch."""
    from hyphy_engine.vdj_session import number

    deadline = getattr(client,'native_deadline',None)
    if not callable(deadline):
        return None
    cutoff = time.monotonic() + OPENING_VARIETY_PROBE_SECONDS
    cue = plan['selections'][1]
    target = plan['tempoSchedule'][1]['fromBpm']
    try:
        with deadline(cutoff):
            authorize()
            if not session.matches_recording(client,candidate,2) or as_bool(session.read(client,'playing',2)):
                raise OpeningHandoffHeld('The paused opening deck changed. No alternate cue was used.')
            native_bpm = number(session.read(client,'original_bpm',2),40,300)
            _, native_key = musical_key(session.read(client,'key',2))
            if (not native_key or native_key != candidate.get('camelot')
                    or abs(native_bpm-candidate['bpm']) > .15
                    or abs(target/native_bpm-1) > session.tempo_shift_limit()
                    or not as_bool(session.read(client,'key_lock',2))
                    or (as_bool(session.read(client,'variable_beat_grid',2))
                        and not as_bool(session.read(client,'tempo_stabilizer',2)))):
                return None
            reading = session.telemetry(client,clock_only=True)
            current, paused = reading['decks'][:2]
            if (current.get('id') != opener['id'] or current.get('playing') is not True
                    or reading['crossfader'] > .02 or paused.get('id') != candidate['id']
                    or paused.get('loaded') is not True or paused.get('playing') is not False):
                raise OpeningHandoffHeld('The opening decks changed during alternate cue verification.')
            if abs(number(current.get('bpm'),40,300)-plan['tempoSchedule'][0]['fromBpm']) > .15:
                raise OpeningHandoffHeld('The opening tempo changed during alternate cue verification.')
            if (abs(number(paused.get('bpm'),40,300)-target) > .03
                    or abs(number(paused.get('beatPosition'),-10000,100000)-cue['entryBeat']) > .2
                    or abs(number(paused.get('position'),-3600,3600)-cue['entrySeconds']) > .2):
                return None
            authorize()
            return reading if time.monotonic() < cutoff else None
    except OpeningHandoffHeld:
        raise
    except (BridgeError,OSError,ValueError):
        return None


def prepare_rolling_opener(session, client, snapshot, startup, order, observe, rolling, *, solo=False):
    """Verify the already playing opener's exits, then release it to rolling refill."""
    from hyphy_engine.vdj_session import number

    s=session
    first=order[0]
    opening_deck=startup.get('deck',1)
    owner=(snapshot['id'],startup['id'],startup['playingAt'])
    def authorize():
        s.check()
        with s.lock:
            state=s.state
            control=state['copilot']
            cleanup_held = state.get('resumeBlocked') and (successor is None or not successor.quarantine_allows_opener())
            if (not state['active'] or state['phase']!='playing' or cleanup_held
                    or not state.get('rollingQueue') or control.get('mode')!='leading' or control.get('held')
                    or (control.get('command') or {}).get('status')=='pending'
                    or (state['id'],(state.get('startup') or {}).get('id'),state.get('startedAt'))!=owner
                    or [row['id'] for row in state['order']]!=[first['id']] or state.get('queuedUpdate')):
                raise OpeningHandoffHeld('The opening preparation lost its current playback authority.')

    def settled_native_bpm():
        authorize()
        native = number(s.read(client,'original_bpm',opening_deck),40,300)
        pitch = number(s.read(client,'pitch_slider',opening_deck),0,1)
        if (abs(native - measured['bpm']) > OPENING_SETTLEMENT_AGREEMENT_BPM
                or abs(pitch - .5) > .0001
                or as_bool(s.read(client,'loop_active',opening_deck))
                or s.read(client,'selection_id',opening_deck) != first['engine']['selection_id']
                or not as_bool(s.read(client,'playing',opening_deck))):
            raise OpeningHandoffHeld('Opening tempo changed during analysis. The handoff is held.')
        return native

    def verify_settled_tempo(reading, native):
        if (reading['deck'] != opening_deck or abs(reading['bpm'] - native) > OPENING_SETTLEMENT_AGREEMENT_BPM
                or abs(reading['bpm'] - started_bpm) > settlement_limit):
            raise OpeningHandoffHeld('Opening tempo changed during analysis. The handoff is held.')

    def observe_settlement(previous, previous_observation_started):
        native = settled_native_bpm()
        observation_started = time.monotonic()
        reading, _ = observe()
        verify_settled_tempo(reading, native)
        # Bound both clocks from the earliest possible prior OSC read to the
        # latest current one. A seek can preserve the track, pitch and Play flag.
        elapsed = time.monotonic() - previous_observation_started
        maximum_advance = elapsed + OPENING_SETTLEMENT_CLOCK_SLACK_SECONDS
        position_advance = reading['position'] - previous['position']
        beat_advance = reading['beatPosition'] - previous['beatPosition']
        if (not 0 < position_advance <= maximum_advance
                or not .01 < beat_advance <= maximum_advance * reading['bpm'] / 60):
            raise OpeningHandoffHeld('The opening playhead did not advance continuously. The handoff is held.')
        return reading, observation_started

    successor = None
    try:
        with s.lock:
            authorize()
            if rolling is not None:
                rolling.prefetch_opening_hints(s, verified_opener=True)
        cadence = snapshot.get('entryCadence') or ()
        options = {}
        if solo and s.native_analysis and s.playback is None and cadence and 30<=cadence[0]<=60:
            options['solo_opening_cadence'] = cue_planner.SoloOpeningCadence(
                startup['entryBeat'],cadence[0],startup['targetBpm'])
        job=BackgroundAnalysis(s,startup['id'],[first],s.analysis_cache,**options)
        s.background_job=job
        if getattr(s.loader,'supports_scoped_load',False) is True:
            job.authorize=authorize
        if rolling is not None and s.native_analysis and s.decks==TWO:
            successor = OpeningSuccessor(s,rolling,startup,authorize)
        previous=None
        while not job.done:
            authorize()
            observed_at = time.monotonic()
            current,remaining=observe()
            if remaining<12:
                raise OpeningHandoffHeld('The opening track is nearly finished and its measured exits are unavailable.')
            job.step(client,remaining)
            if successor is not None and not job.done:
                successor.step(client,job,current,remaining,observed_at=observed_at)
            progress=job.snapshot()
            s.update(backgroundAnalysis=progress)
            if progress['message']!=previous:
                previous=progress['message']
                s.event(previous,'analysis')
            s.sleep(.04)
        s.analysis_cache.update(job.cache)
        try:
            job.close(client)
        except (BridgeError,OSError,ValueError):
            s.remember_cleanup_failure('background',job)
            raise
        s.background_job=None
        if job.error or len(job.result)!=1 or job.result[0]['id']!=first['id']:
            raise OpeningHandoffHeld(job.error or 'The opening recording has no verified cue measurement.')
        measured=job.result[0]
        first.update(bpm=measured['bpm'],camelot=measured.get('camelot'),engineChecked=True)
        observation_started = time.monotonic()
        current,_=observe()
        started_bpm = startup['targetBpm']
        delta = abs(current['bpm'] - started_bpm)
        settlement_limit = min(OPENING_SETTLEMENT_MAX_BPM, started_bpm * OPENING_SETTLEMENT_MAX_RATIO)
        settled = delta > OPENING_TEMPO_GUARD_BPM
        if settled:
            if delta > settlement_limit:
                raise OpeningHandoffHeld('Opening tempo changed during analysis. The handoff is held.')
            verify_settled_tempo(current, settled_native_bpm())
            s.sleep(.12)
            fresh, observation_started = observe_settlement(current, observation_started)
            if abs(fresh['bpm'] - current['bpm']) > OPENING_SETTLEMENT_AGREEMENT_BPM:
                raise OpeningHandoffHeld('Opening tempo changed during analysis. The handoff is held.')
            current = fresh
        fitted_bpm = current['bpm']
        prepared=measured_plan({**snapshot,'startup':startup},order,job.result,current)
        cue_planner.verify_receipts(prepared['analysis'])
        if settled:
            current, _ = observe_settlement(current, observation_started)
        else:
            current,_=observe()
        tolerance = OPENING_SETTLEMENT_AGREEMENT_BPM if settled else OPENING_TEMPO_GUARD_BPM
        if abs(current['bpm'] - fitted_bpm) > tolerance:
            raise OpeningHandoffHeld('Opening tempo changed during analysis. The handoff is held.')
        t=s.state['telemetry']
        plan=prepared['executionPlan']
        plan['applied']=True
        window=cue_planner.execution_window(plan['selections'][0],current['beatPosition'],0,final=True)
        window.update(entryBeat=startup['entryBeat'],entrySeconds=startup['entrySeconds'],
                      segmentBeats=window['endBeat']-startup['entryBeat'])
        isolated = successor is not None and successor.quarantine_allows_opener()
        if isolated:
            s.verify_preparation_quarantine(client)
        opening_message = ('Opening cue verified. The isolated spare needs inspection.' if isolated
                           else 'Opening cue verified. Finding the next track.')
        with s.lock:
            authorize()
            startup.update(status='ready',preparedAt=time.time())
            if settled:
                startup['targetBpm'] = fitted_bpm
            s.update(order=order,**prepared,startup=copy.deepcopy(startup),mixPlans=[],
                     backgroundAnalysis={**job.snapshot(),'status':'ready','message':opening_message})
        if settled:
            s.event(f'Opening recording settled at its measured native tempo of {fitted_bpm:.2f} BPM.','analysis',
                    trackId=first['id'],initialBpm=started_bpm,settledBpm=fitted_bpm)
        s.event(opening_message,'queue-ready')
        if successor is not None:
            # The opener is already ready. Let only an exact, loaded spare
            # finish within the original early analysis window.
            successor.opener_ready()
            while not successor.finished and successor.loading_confirmed():
                observed_at = time.monotonic()
                current,remaining=observe()
                successor.step(client,job,current,remaining,observed_at=observed_at,window=window)
                if not successor.finished:
                    s.sleep(.04)
            successor.close(client)
            if successor.quarantine_allows_opener():
                s.verify_preparation_quarantine(client)
                if not isolated:
                    s.update(backgroundAnalysis={**job.snapshot(),'status':'ready',
                        'message':'Opening cue verified. The isolated spare needs inspection.'})
            authorize()
            successor.publish(client,observe)
            successor.retain_decode()
            t=s.state['telemetry']
        return order,plan,t,window
    except (BridgeError,ValueError,OSError) as exc:
        with s.lock:
            if (s.state.get('startup') or {}).get('id')==startup['id']:
                startup['status']='handoff-held'
                s.update(startup=copy.deepcopy(startup))
        raise OpeningHandoffHeld(str(exc)) from exc
    finally:
        if successor is not None:
            successor.close(client)


def start_manual_and_prepare(session, client, order, startup, snapshot, outgoing, authorize_request, rolling):
    from hyphy_engine.manual_opening import replace
    from hyphy_engine.vdj_session import number

    first = order[0]
    control = snapshot['copilot']
    folder_id = (snapshot.get('catalogFolder') or {}).get('id')

    def authorize():
        authorize_request()
        session.check()
        state = session.state
        live = state['copilot']
        if (state['id']!=snapshot['id'] or not state['active'] or state['phase']!='loading'
                or (state.get('startup') or {}).get('id')!=startup['id'] or state.get('resumeBlocked')
                or (session.folder or {}).get('id')!=folder_id or [row['id'] for row in state['order']]!=[first['id']]
                or live.get('mode')!=control.get('mode') or live.get('held')
                or live.get('selectionEpoch')!=control.get('selectionEpoch') or live.get('command')!=control.get('command')):
            raise BridgeError('The manual handoff lost authority. Check playback before trying again.')

    session.update(startup=copy.deepcopy(startup),index=0,phase='loading',
                   message='Loading the requested opener on the other deck.')
    reading, deck, _, _ = replace(session,client,outgoing,first,folder_id,authorize)
    current = reading['decks'][deck-1]
    with session.lock:
        authorize()
        if rolling is not None:
            rolling.remember_manual_program(reading['decks'][outgoing['deck']-1])
        # The new program begins at the confirmed routing change. Earlier
        # muted proof and fading should not shorten the first on-air interval.
        startup.update(status='analyzing',deck=deck,entryBeat=current['beatPosition'],
                       entrySeconds=current['position'],openingId=first['id'],
                       playingAt=reading['sampledAt'],targetBpm=current['bpm'])
        session.active_deck=deck
        session.state['copilot'].update(mode='leading',held=False)
        session.update(startup=copy.deepcopy(startup),startedAt=startup['playingAt'],endedAt=None,
                       phase='playing',mixerBaselines=copy.deepcopy(session.mixer.baselines),
                       message=f'Playing {first["title"]}. Preparing the next handoff.')
    session.event('The requested opener replaced the manual recording.','playing',
                  deck=deck,manualHandoff=True,secondsToPlayback=startup['playingAt']-startup['requestedAt'])

    def observe():
        session.check()
        sampled = session.telemetry(client)
        current = sampled['decks'][deck-1]
        if (current.get('id')!=first['id'] or current.get('playing') is not True
                or abs(sampled['crossfader']-deck_rotation.crossfader_end(deck))>.02
                or any(row.get('playing') is not False for row in sampled['decks'] if row['deck']!=deck)):
            raise BridgeError('Playback changed after the manual handoff. Background preparation yielded.')
        duration = number(session.read(client,'duration_ms',deck),1000,86_400_000)/1000
        return current, duration-current['position']

    return prepare_rolling_opener(session,client,snapshot,startup,order,observe,rolling)


def start_and_prepare(session,client,requested,*,startup_id=None,opening_variety=True,single=False,
                      replaces_rejected=None,replaces_stalled=None,rolling=None,manual_playing=None,authorize_request=None,
                      playlist=False):
    from hyphy_engine.catalog import LoadCleanupUnconfirmed
    from hyphy_engine.vdj_catalog import valid_stalled_opening_cue
    from hyphy_engine.vdj_session import NativeStreamRejected,RecordingUnavailable,TrackMetadataChanged,number,validate_order
    from hyphy_engine.virtualdj_playback import OpeningDispatchRefused
    s=session;snapshot=s.snapshot();order=copy.deepcopy(requested);skipped=[]
    transport_generation=s._transport_generation
    startup={'id':startup_id or uuid.uuid4().hex,'status':'loading','requestedIds':[t['id'] for t in order],
             'requestedAt':time.time(),'skipped':skipped}
    if manual_playing:
        return start_manual_and_prepare(s,client,order,startup,snapshot,manual_playing,authorize_request,rolling)
    try:
        omission=None if single or playlist else preview_tail(s.availability,snapshot,order,min(2,len(order)))
        if omission:
            order=validate_order(omission['retainedIds'],omission['tracks'],snapshot.get('maxTempoShift',8),
                                 snapshot['secondsPerTrack'],omission['tempoTargets'])
            snapshot={**snapshot,'tempoTargets':omission['tempoTargets']}
            skipped.extend(omission['skipped'])
    except QueueEligibilityHeld as exc:
        startup.update(status='blocked',failure=exc.failure)
        s.update(startup=copy.deepcopy(startup));raise
    s.update(startup=copy.deepcopy(startup),index=0,transitions=[],activeHandoff=None,
             analysis=None,aiReview=None,executionPlan=None,queuedUpdate=None,phase='loading',
             message='Loading the opening recording. Mix analysis follows playback.')
    if omission:
        s.update(order=order,tempoTargets=snapshot.get('tempoTargets'),lastQueueRepair={'id':uuid.uuid4().hex,'queueRevision':startup['id'],
            'requestedIds':omission['requestedIds'],'retainedIds':omission['retainedIds'],
            'skipped':copy.deepcopy(skipped),'at':time.time(),'basis':'known-provider-preview-only'})
        s.event(skipped_message(skipped),'queue-skipped',skipped=copy.deepcopy(skipped))
    single_roster=()
    folder_id=(snapshot.get('catalogFolder') or {}).get('id')
    if single:
        dispatch_opening=getattr(client,'guarded_service_opening',None)
        if not callable(dispatch_opening):
            raise BridgeError('The native adapter cannot guard a single-record start.')
        count=number(s.read(client,'deck_count'),2,4)
        if count not in (2,4) or count<max(s.decks):
            raise BridgeError('The physical deck roster could not be verified before opening playback.')
        single_roster=tuple(range(1,int(count)+1))
        if any(number(s.read(client,'deck_number',deck),1,4)!=deck for deck in single_roster):
            raise BridgeError('The physical deck roster could not be verified before opening playback.')

    def require_paused_opening(stage):
        from hyphy_engine.vdj_catalog import search_root_class

        observed = s.catalog.folder(client).get('id') if folder_id else None
        if not folder_id or observed!=folder_id:
            with suppress(Exception):
                s.event('The opening catalog changed before the next native action.', 'opening-folder',
                        stage=stage, expectedRoot=search_root_class(folder_id), observedRoot=search_root_class(observed))
            raise BridgeError('The browser folder changed before the opening. The selected recording was kept paused.')
        if as_bool(s.read(client,'automix')):
            raise BridgeError('VirtualDJ Automix is active. The opening start was cancelled.')
        for deck in single_roster:
            if as_bool(s.read(client,'playing',deck)):
                raise BridgeError(f'VirtualDJ deck {deck} is playing. The opening start was cancelled.')

    def authorize_solo_opening():
        s.check()
        state=s.state
        control=state['copilot']
        original=snapshot['copilot']
        if (state['id']!=snapshot['id'] or s._transport_generation!=transport_generation
                or not state['active'] or state['phase']!='loading'
                or (state.get('startup') or {}).get('id')!=startup['id']
                or (s.folder or {}).get('id')!=folder_id
                or [row['id'] for row in state['order']]!=[first['id']]
                or state.get('resumeBlocked') or control.get('mode')!='leading' or control.get('held')
                or control.get('selectionEpoch')!=original.get('selectionEpoch')
                or control.get('command')!=original.get('command')):
            raise BridgeError('The authority for the opening recording changed.')

    def authorize_replacement_load():
        authorize_solo_opening()
        require_paused_opening('replacement-load')
        loaded = as_bool(s.read(client,'loaded',1))
        if (replaces_stalled and not loaded) or (loaded and s.read(client,'selection_id',1)!=replaces_rejected):
            raise BridgeError('The paused deck changed after the rejected opening. No replacement was loaded.')
        if replaces_stalled is not None and (
                not valid_stalled_opening_cue(replaces_stalled,replaces_rejected)
                or len(single_roster)!=replaces_stalled['deckCount']
                or number(s.read(client,'crossfader'),0,1)!=replaces_stalled['crossfader']
                or not as_bool(s.read(client,'crossfader_side',1,'left'))
                or number(s.read(client,'beat_position',1),-10_000,100_000)!=replaces_stalled['beat']
                or number(s.read(client,'position_ms',1),-3_600_000,3_600_000)!=replaces_stalled['positionMs']
                or s.loader.paused_target(client,1)!=replaces_stalled['target']):
            raise BridgeError('The paused opening cue or mixer changed. No replacement was loaded.')

    if single:require_paused_opening('load')
    policy=snapshot.get('setlist') or {}
    can_omit=policy.get('allowReorder',True) and not policy.get('lockedIds')
    mixing_only=(snapshot.get('copilot') or {}).get('mode')=='mix'
    pinned=set(snapshot.get('setPins',[]))
    # Only a conclusive missing recording can fall through to the next pick.
    # A load timeout or other uncertain transport result is never retried.
    while order:
        first=order[0]
        try:
            blocked=s.availability.blocked(first['id'])
            if blocked:
                if blocked['code']==PREVIEW_ONLY:
                    failure={'trackId':first['id'],'title':first.get('title','Recording'),
                        'code':PREVIEW_ONLY,'reason':blocked['reason']+' The current or prepared opening pair stays in place.'}
                    startup.update(status='blocked',failure=failure)
                    s.update(startup=copy.deepcopy(startup))
                    raise QueueEligibilityHeld(failure)
                if not can_omit or mixing_only or first['id'] in pinned or len(order)<3:raise BridgeError(blocked['reason'])
                skipped.append(copy.deepcopy(blocked));order.pop(0);continue
            s.availability.require_track(first)
            same=(as_bool(s.read(client, 'loaded', 1)) and
                  s.read(client, 'selection_id', 1)==first['engine']['selection_id'])
            if replaces_rejected:
                with s.lock:
                    authorize_replacement_load()
                with s.preparation_authority(authorize_replacement_load):
                    s.load(client,first,1,reuse_selected=True,
                           **({'stalled_occupant':replaces_rejected,'stalled_cue':replaces_stalled}
                              if replaces_stalled is not None else {}))
            elif not same:
                s.load(client,first,1,reuse_selected=True)
            if as_bool(s.read(client, 'load_error', 1)):raise BridgeError('The opening recording could not be loaded.')
            break
        except LoadCleanupUnconfirmed:
            if replaces_stalled is not None:
                s.remember_cleanup_failure('stalled-opener-guard',None)
            raise
        except NativeStreamRejected as exc:
            if single:
                with s.lock:
                    authorize_solo_opening()
                    require_paused_opening('rejected-load')
                    startup.update(status='blocked',rejectedLoad={
                        'trackId':first['id'],'selectionId':first['engine']['selection_id'], 'folderId':folder_id,
                    })
                    s.availability.record(first['id'],'native-stream-rejected',str(exc))
                    s.update(startup=copy.deepcopy(startup))
            raise
        except RecordingUnavailable as exc:
            s.availability.record(first['id'],'recording-unavailable',str(exc))
            if not can_omit or mixing_only or first['id'] in pinned or len(order)<3:raise
            skipped.append({'trackId':first['id'],'code':'recording-unavailable','reason':str(exc)})
            order.pop(0)
    first=order[0]
    play_dispatch = None
    play_dispatch_clock = None

    def guarded_opening(**options):
        require_paused_opening('prepare-cue' if options.get('actions') else 'play')

        def dispatch(command):
            nonlocal play_dispatch, play_dispatch_clock
            with s.lock:
                authorize_solo_opening()
                if not options.get('actions'):
                    if s.solo_opening_recovery:
                        try:s.solo_opening_recovery.arm_solo_opening()
                        except (OSError,ValueError) as exc:
                            s.remember_cleanup_failure('solo-opening',None)
                            raise BridgeError('The opening safety hold could not be saved. No Play was sent.') from exc
                    play_dispatch = time.time()
                    startup.update(deck=1,playDispatchedAt=play_dispatch,playAcknowledged=False)
                    s.update(startup=copy.deepcopy(startup))
                    play_dispatch_clock = time.monotonic()
                return s.send(client,command)

        with s.preparation_authority(authorize_solo_opening):
            dispatch_opening(selection_id=first['engine']['selection_id'],folder_id=folder_id,
                deck_count=len(single_roster),level=(s.mixer.baselines.get(1) or {}).get('level'),
                dispatch=dispatch,**options)

    # The opening is the only audible deck. Start at native speed and use
    # the running deck's measured tempo when preparing the first handoff.
    s.mixer=TransitionMixer(s.q,s.send)
    if single:
        s.mixer.preflight(client)
        fader=number(s.read(client,'crossfader'),0,1)
        guarded_opening(actions=ROLLING_OPENER_PREPARE,expected_fader=fader)
    else:
        if playlist:
            s.require_paused_playlist_decks(client,prepare=True)
        elif any(as_bool(s.read(client, 'playing', deck)) for deck in (1,2)):
            raise BridgeError('A deck started manually. The opening start was cancelled.')
        s.execute(client,*ROLLING_OPENER_PREPARE[:3])
        s.execute(client,ROLLING_OPENER_PREPARE[3])
        s.mixer.initialize_opening(client)
    before=s.telemetry(client)
    if before['crossfader']>.02 or before['decks'][0].get('id')!=first['id'] or any(d.get('playing') for d in before['decks']):
        raise BridgeError('The opening recording and paused mixer could not be confirmed.')
    duration=number(s.read(client, 'duration_ms', 1),1000,86_400_000)/1000
    startup.update(entryBeat=before['decks'][0]['beatPosition'],entrySeconds=before['decks'][0]['position'],
                   openingId=first['id'],targetBpm=number(before['decks'][0]['bpm'],40,300),status='starting')
    s.update(order=order,startup=copy.deepcopy(startup),mixerBaselines=copy.deepcopy(s.mixer.baselines))
    s.availability.require_track(first)
    play_requested_at = time.monotonic() if single else None
    play_acknowledged = False
    pause_verified = False

    def authorize_grid_settlement():
        with s.lock:
            authorize_solo_opening()
            if not play_acknowledged:
                raise BridgeError(OPENING_GRID_CHANGED)

    def confirm_opening():
        nonlocal play_acknowledged, pause_verified
        if single:
            guarded_opening()
            play_acknowledged = True
            with s.lock:
                if (s.state['id']==snapshot['id'] and s._transport_generation==transport_generation
                        and (s.state.get('startup') or {}).get('id')==startup['id']):
                    startup['playAcknowledged']=True
                    s.update(startup=copy.deepcopy(startup))
        else:
            if playlist:s.require_paused_playlist_decks(client,prepare=True)
            s.execute(client, Action('start', 1))
        try:
            options = {}
            if single:
                options.update(stalled_entry=startup['entrySeconds'],play_requested_at=play_requested_at,
                               solo_roster=single_roster)
                if play_dispatch_clock is not None and not (replaces_rejected or replaces_stalled) and s.playback is None:
                    options.update(play_requested_at=play_dispatch_clock,grid_authorize=authorize_grid_settlement,
                                   initial_native_bpm=startup['targetBpm'])
            return confirm_started(s,client,1,first['id'],startup['entryBeat'],**options)
        except OpeningClockFrozenWithMeter as exc:
            startup['status']='blocked'
            if pause_stalled_opening(s,client,first,startup,folder_id,single_roster,authorize_solo_opening,
                                     frozen=exc.evidence):
                pause_verified = True
                with s.lock:
                    authorize_solo_opening()
                    startup['frozenOpeningPause']={'trackId':first['id'],'pauseVerified':True}
                    s.update(startup=copy.deepcopy(startup))
                    message = 'The opening playhead froze. VirtualDJ confirmed Deck A paused.'
                    s.event(message,'opening',deck=1,trackId=first['id'],status='paused',basis='frozen-native-clock-with-meter')
                raise BridgeError(message) from exc
            raise
        except OpeningClockStalled:
            startup['status']='blocked'
            paused_cue = pause_stalled_opening(s,client,first,startup,folder_id,single_roster,authorize_solo_opening)
            if paused_cue:
                pause_verified = True
                with s.lock:
                    authorize_solo_opening()
                    startup['stalledOpening']={'trackId':first['id'],'selectionId':first['engine']['selection_id'],
                                              'folderId':folder_id,'pauseVerified':True,'pausedCue':paused_cue}
                    s.update(startup=copy.deepcopy(startup))
                    s.event('Paused the exact silent opening after its clock failed to advance.',
                            'opening',deck=1,trackId=first['id'],status='paused')
            raise

    try:
        t=confirm_opening()
        target=number(t['decks'][0]['bpm'],40,300)
        signal = t['decks'][0].get('level')
        clock_evidence = {'clockBasis':'native-elapsed-and-beat',
                          'deckSignalObserved':signal>0 if type(signal) in (float,int) and math.isfinite(signal) else None}
        with s.lock:
            if single:
                authorize_solo_opening()
                if s.solo_opening_recovery:
                    s.solo_opening_recovery.clear_solo_opening()
                startup['deck'] = 1
                if grid := t.get('entryGridSettlement'):
                    startup.update(entryBeat=grid['entryBeat'],entryGridSettlement=grid)
                    clock_evidence.update(clockBasis='native-elapsed-and-settled-beat',entryGridSettlement=grid)
            startup.update(status='analyzing',playingAt=time.time(),targetBpm=target,skipped=copy.deepcopy(skipped))
            s.update(startup=copy.deepcopy(startup),startedAt=startup['playingAt'],endedAt=None,phase='playing',
                     message=f'Playing {first["title"]}. Preparing the next handoff on muted spare decks.')
            s.state['copilot'].update(mode='mix' if s.state['copilot']['mode']=='mix' else 'leading',held=False)
            s.event('Opening recording confirmed playing before audio analysis.','playing',
                    secondsToPlayback=startup['playingAt']-startup['requestedAt'],**(clock_evidence if single else {}))
    except (BridgeError,OSError,ValueError) as exc:
        if (single and play_dispatch is not None and s.solo_opening_recovery
                and (pause_verified or isinstance(exc,OpeningDispatchRefused))):
            with s.lock:
                try:s.solo_opening_recovery.clear_solo_opening()
                except (OSError,ValueError):
                    s.remember_cleanup_failure('solo-opening',None)
                    startup['status']='blocked'
                    s.update(startup=copy.deepcopy(startup))
                    raise BridgeError('VirtualDJ did not start the opening. Checkpoint cleanup remains unresolved.') from exc
        if (single and (play_dispatch is not None or play_acknowledged) and not pause_verified
                and not isinstance(exc,OpeningDispatchRefused)):
            exact_playing = False
            if play_acknowledged:
                with suppress(BridgeError,OSError,ValueError):
                    cutoff = time.monotonic()+.6
                    limit = getattr(client,'native_deadline',None)
                    with limit(cutoff) if callable(limit) else nullcontext():
                        frame = s.telemetry(client)
                        require_solo_opening_route(s,client,1,first['id'],single_roster,frame)
                        if frame['decks'][0].get('id')!=first['id'] or s.read(client,'recording_id',1)!=first['id']:
                            raise BridgeError('The opening recording changed before the hold could be verified.')
                    with s.lock:
                        authorize_solo_opening()
                        exact_playing = time.monotonic()<cutoff
            with s.lock:
                s.check()
                if (s.state['id']!=snapshot['id'] or s._transport_generation!=transport_generation
                        or (s.state.get('startup') or {}).get('id')!=startup['id']):
                    raise
                status = 'playback-held' if exact_playing else 'playback-unconfirmed'
                startup.update(status=status,deck=1,playDispatchedAt=play_dispatch,
                               playAcknowledged=play_acknowledged)
                s.remember_cleanup_failure('solo-opening',None)
                s.update(startup=copy.deepcopy(startup))
            raise SoloOpeningUnconfirmed(
                'VirtualDJ still reports the exact opening on Deck A playing. Its playback clock could not be verified.'
                if exact_playing else
                'VirtualDJ opening playback could not be verified. Check the native deck before continuing.') from exc
        startup['status']='blocked';s.update(startup=copy.deepcopy(startup));raise
    initial_incoming=t['decks'][1].get('id')
    committed_ids=[row['id'] for row in order]
    rejected={}
    searched=set()
    isolated_spare = None
    preferred = None
    incoming_readback = t['decks'][1]

    def require_isolated_spare():
        if isolated_spare is None:return
        if s.snapshot().get('resumeBlocked'):
            safe = s.verify_preparation_quarantine(client) == (isolated_spare,)
        else:
            safe = (not as_bool(s.read(client, 'playing', isolated_spare))
                    and not as_bool(s.read(client, 'loaded', isolated_spare)))
        if not safe:
            raise OpeningHandoffHeld('Preparation deck isolation could not be confirmed. The opening keeps playing.')

    def observe():
        nonlocal incoming_readback
        s.check()
        require_isolated_spare()
        reading=s.telemetry(client)
        current,incoming=reading['decks'][:2]
        if (current.get('id')!=first['id'] or current.get('playing') is not True or reading['crossfader']>.02
                or incoming.get('playing') is not False or incoming.get('id')!=initial_incoming
                or rejected and any(deck.get('playing') is not False for deck in reading['decks'][2:])):
            raise BridgeError('The opening decks changed. Background preparation yielded to manual control.')
        incoming_readback = incoming
        return current,duration-current['position']

    if single:
        return prepare_rolling_opener(s,client,snapshot,startup,order,observe,rolling,solo=True)

    def require_recovery(successor_id=None):
        try:
            with s.lock:
                original = committed_ids[1] if preferred is not None else successor_id
                opening_recovery.require_authority(s,snapshot,startup,committed_ids,rejected,original,
                                                   isolated_spare=isolated_spare)
                if preferred is not None:
                    if not opening_recovery.automatic_successor(s.state,preferred):
                        raise OpeningAlternateRevoked('The alternate opening pick is no longer automatic.')
                    try:
                        opening_recovery.require_authority(s,snapshot,startup,committed_ids,rejected,preferred['id'],
                                                           isolated_spare=isolated_spare)
                    except opening_recovery.OpeningRecoveryHeld as exc:
                        raise OpeningAlternateRevoked(str(exc)) from exc
        except opening_recovery.OpeningRecoveryHeld as exc:
            raise OpeningHandoffHeld(str(exc)) from exc

    def require_paused_spares():
        require_isolated_spare()
        if s.native_analysis and any(as_bool(s.read(client,'playing',deck)) for deck in (3,4) if deck not in s.decks):
            raise OpeningHandoffHeld('A spare deck is playing. The current opening keeps playing without an automatic handoff.')

    def recover_opening_spare(failed_job):
        nonlocal isolated_spare
        if isolated_spare is not None or s.decks != TWO or failed_job.deck not in (3, 4):
            raise OpeningHandoffHeld('The preparation deck identity is unconfirmed. No repeat Load was sent.')
        require_recovery()
        isolated_spare = failed_job.deck
        s.failed_opening_spare = isolated_spare
        if failed_job.owned:
            s.remember_cleanup_failure('background', failed_job)
        current, _ = observe()
        s.sleep(.12)
        fresh, remaining = observe()
        require_recovery()
        if fresh['beatPosition'] <= current['beatPosition'] + .01 or remaining <= opening_recovery.REPLAN_LEAD_SECONDS:
            raise OpeningHandoffHeld('No verified runway remains to prepare the opening on another deck.')
        s.event(f'Preparation deck {isolated_spare} is isolated. Checking the same recording on the other spare.',
                'analysis', deck=isolated_spare)
        return lambda: require_recovery(failed_job.tracks[0]['id'])

    try:
        direction, semantic_rejection = opening_recovery.provisional_direction(s,snapshot,order)
        needs_successor = semantic_rejection
        while True:
            pair = order[:2] if can_omit else order
            if needs_successor:
                failed = pair[1]
                rejected[failed['id']] = {'fromId':first['id'],'toId':failed['id'],
                    'reason':'The proposed opening successor conflicts with the set direction.'}
            scans = pair[:1] if needs_successor else pair
            job=BackgroundAnalysis(s,startup['id'],scans,s.analysis_cache);s.background_job=job
            if s.native_analysis and s.decks == TWO and isolated_spare is None:
                job.opening_spare_fallback = recover_opening_spare
            scoped_preparation = bool(rejected) or isolated_spare is not None
            if scoped_preparation:
                require_paused_spares()
                job.authorize=lambda: require_recovery(None if needs_successor else pair[1]['id'])
            previous=None
            while not job.done:
                if scoped_preparation:require_recovery()
                _,remaining=observe()
                if remaining<12:raise BridgeError('The opening recording is nearly finished; no unverified handoff was started.')
                job.step(client,remaining)
                progress=job.snapshot();s.update(backgroundAnalysis=progress)
                if progress['message']!=previous:
                    previous=progress['message'];s.event(previous,'analysis')
                s.sleep(.04)
            s.analysis_cache.update(job.cache);job.close(client);s.background_job=None
            if not job.error:
                measured={row['id']:row for row in job.result}
                for track in scans:
                    row=measured[track['id']];track.update(bpm=row['bpm'],camelot=row.get('camelot'),engineChecked=True)
                current,_=observe()
                if abs(current['bpm']-target)>.15:raise BridgeError('Opening tempo changed during analysis. Music keeps playing; the handoff is held.')
                if playlist and snapshot.get('entryCadence'):
                    # Native speed was requested before Play. Check it only
                    # after the running deck and its scan have been confirmed.
                    native_bpm = number(s.read(client,'original_bpm',1),40,300)
                    if abs(native_bpm-current['bpm'])>.15:
                        raise OpeningHandoffHeld('The playlist opening is no longer at native speed. The current track keeps playing.')
                    startup['playlistOpeningNativeBpm'] = native_bpm
                if needs_successor:
                    require_recovery()
                    try:
                        replacement = opening_recovery.successor(s,client,snapshot,startup,committed_ids,order,
                            rejected,measured[first['id']],observe,searched,isolated_spare=isolated_spare,
                            direction=direction)
                    except opening_recovery.OpeningRecoveryHeld as exc:
                        raise OpeningHandoffHeld(str(exc)) from exc
                    if replacement is None:
                        raise OpeningHandoffHeld('The opener is playing. No compatible verified successor was found within its runway.')
                    require_recovery(replacement['id'])
                    order=[first,copy.deepcopy(replacement),*[row for row in order[2:] if row['id']!=replacement['id']]]
                    s.event('Preparing a compatible opening successor on the spare deck.', 'queue',
                            previousId=pair[1]['id'],nextId=replacement['id'])
                    needs_successor = False
                    continue
                targets=snapshot.get('tempoTargets')
                subset={**snapshot,'tempoTargets':[r for r in targets if r['trackId'] in {t['id'] for t in pair}] if targets else targets}
                try:
                    prepared=measured_plan({**subset,'startup':startup},pair,job.result,current)
                except copilot_commands.NoVerifiedHandoff as exc:
                    raise OpeningHandoffHeld(str(exc)) from exc
                except tempo_planner.TempoRouteError as exc:
                    failed=pair[1]
                    if (len(rejected)>=2 or exc.track.get('id')!=failed['id']
                            or not recording_digest(failed['id'],namespace=s.loader.namespace)):
                        raise OpeningHandoffHeld(str(exc)) from exc
                    rejected[failed['id']]={'fromId':first['id'],'toId':failed['id'],'reason':str(exc)}
                    require_recovery()
                    require_paused_spares()
                    try:
                        replacement=opening_recovery.successor(s,client,snapshot,startup,committed_ids,order,
                                                               rejected,measured[first['id']],observe,searched,
                                                               isolated_spare=isolated_spare,direction=direction)
                    except opening_recovery.OpeningRecoveryHeld as changed:
                        raise OpeningHandoffHeld(str(changed)) from changed
                    if replacement is None:
                        raise OpeningHandoffHeld(str(exc)+' No verified compatible successor was found.') from exc
                    require_recovery(replacement['id'])
                    order=[first,copy.deepcopy(replacement),*[row for row in order[2:] if row['id']!=replacement['id']]]
                    s.event('The first measured tempo route did not fit. Preparing another exact successor.',
                            'queue',previousId=failed['id'],nextId=replacement['id'],reason=str(exc))
                    continue
                break
            if rejected or isolated_spare is not None:
                raise OpeningHandoffHeld(job.error)
            if job.analysis_timed_out:
                t=s.telemetry(client)
                if (t['decks'][0].get('id')==first['id'] and t['decks'][0].get('playing')
                        and t['crossfader']<=.02 and not any(deck.get('playing') for deck in t['decks'][1:])):
                    raise OpeningHandoffHeld(job.error)
            # Only this exact conclusive preparation failure can omit a pick.
            # A new preview restriction on the protected opening pair holds;
            # it cannot mask another uncertain Load or authorize a replay.
            unavailable=[r for r in pair[1:] if (failure:=s.availability.blocked(r['id']))
                         and failure['reason']==job.error
                         and failure['code'] in ('recording-unavailable','limited-decoded-audio')]
            if (not can_omit or mixing_only or not unavailable or any(t['id'] in pinned for t in unavailable)
                    or len(order)-len(unavailable)<2):raise BridgeError(job.error)
            for track in unavailable:
                failure=s.availability.blocked(track['id']);skipped.append(copy.deepcopy(failure))
                order=[t for t in order if t['id']!=track['id']]
            startup['skipped']=copy.deepcopy(skipped);s.update(order=order,startup=copy.deepcopy(startup))
            committed_ids=[row['id'] for row in order]
        cue_planner.verify_receipts(prepared['analysis'])
        recovered = bool(rejected) or isolated_spare is not None
        original_required = False

        def finish_opening(pair, order, prepared, t):
            plan = prepared['executionPlan']
            if (t['decks'][0].get('id')!=first['id'] or not t['decks'][0].get('playing') or t['crossfader']>.02
                    or t['decks'][1].get('id')!=pair[1]['id'] or t['decks'][1].get('playing')):
                raise BridgeError('Opening pair was not confirmed; no handoff was started.')
            if recovered:require_paused_spares()
            plan['applied']=True
            if cadence:=snapshot.get('entryCadence'):
                window=timed_opening_window(prepared,t['decks'][0],startup,cadence[0],plan['transitions'][0]['fadeBeats'])
            else:
                window=cue_planner.execution_window(plan['selections'][0],t['decks'][0]['beatPosition'],plan['transitions'][0]['fadeBeats'])
                window.update(entryBeat=startup['entryBeat'],entrySeconds=startup['entrySeconds'],
                              segmentBeats=window['endBeat']-startup['entryBeat'])
            edition_omissions = []
            with s.lock:
                s.check()
                live = s.state
                if ((live.get('startup') or {}).get('id') != startup['id']
                        or [row['id'] for row in live['order']] != committed_ids or live.get('queuedUpdate')):
                    raise OpeningHandoffHeld('The upcoming queue changed during opening preparation. The new queue stays in place.')
                if recovered or preferred is not None or original_required:require_recovery(pair[1]['id'])
                startup.update(status='ready',preparedAt=time.time(),skipped=copy.deepcopy(skipped))
                if rejected:
                    startup['openingSuccessorRecovery' if semantic_rejection else 'measuredRouteRecovery']={'orderIds':[row['id'] for row in order],'rejected':list(rejected.values())}
                elif preferred is not None:
                    startup['openingSuccessorRecovery']={'orderIds':[row['id'] for row in order],'rejected':[],
                                                         'basis':'distinct-opening-artist'}
                live_policy = live['setlist']
                sources = live_policy['sourceById']
                current_ids = {row['id'] for row in pair}
                policy = {**live_policy,'sourceById':{tid:source for tid,source in sources.items() if tid in current_ids}}
                if rejected:
                    policy['sourceById'].setdefault(pair[1]['id'],'planner')
                future = None
                deferred = []
                tail = order[len(pair):]
                if tail and live.get('entryCadence') and live.get('rollingQueue') and can_omit and not targets and (
                        live_policy['allowReorder'] and not live_policy['lockedIds']):
                    pins = set(live.get('setPins', ()))
                    history = work_history([*pair, *(row for row in tail if sources.get(row['id']) == 'operator' or row['id'] in pins)])
                    first_next = next((i for i, row in enumerate(tail)
                                       if sources.get(row['id']) == 'operator' or row['id'] in pins
                                       or not repeats_work(row, history)), len(tail))
                    edition_omissions = [{'trackId':row['id'],'title':row['title'],'code':'duplicate-work-edition',
                                          'reason':'Another recording of this work is already in the set.'}
                                         for row in tail[:first_next]]
                    tail = tail[first_next:first_next+1]
                    deferred = [{**row,'queueSource':sources.get(row['id'],'planner')}
                                for row in order[len(pair)+first_next+1:]]
                    if edition_omissions:
                        startup['timedEditionOmission'] = {'omittedIds':[row['trackId'] for row in edition_omissions],
                            'retainedIds':[row['id'] for row in [*pair,*tail,*deferred]]}
                        startup['skipped'].extend(edition_omissions)
                if tail:
                    future={'id':uuid.uuid4().hex,'tracks':copy.deepcopy([*pair,*tail]),'protectedIds':[t['id'] for t in pair],
                            'status':'needs-analysis','reason':'Continue the selected session after the opening pair.',
                            'prepared':None,'mixTransitions':None,'tempoTargets':targets,
                            'startId':startup['id'],'skipped':copy.deepcopy(startup['skipped']),
                            'sourceById':copy.deepcopy(sources)}
                s.update(order=pair,**prepared,queuedUpdate=future,timedContinuation=deferred,setlist=policy,startup=copy.deepcopy(startup),
                         tempoTargets=subset['tempoTargets'],mixPlans=plan['transitions'],
                         backgroundAnalysis={**job.snapshot(),'status':'ready','message':'Opening handoff verified. Music has continued playing.'})
                checked={t['id']:t for t in pair}
                s.state['candidates']=[copy.deepcopy(checked.get(t['id'],t)) for t in s.state['candidates']]
            if edition_omissions:
                s.event('Skipped alternate editions of works already in the set.', 'queue-skipped', skipped=edition_omissions)
            if preferred is not None:
                s.event('The first handoff is prepared with a different artist.', 'queue',trackId=preferred['id'])
            s.event('Opening handoff verified without stopping or seeking the playing deck.','queue-ready')
            return pair,plan,t,window

        if (opening_variety and not recovered and not semantic_rejection and len(order)>2
                and getattr(s.loader,'supports_scoped_load',False) is True
                and callable(getattr(client,'native_deadline',None))):
            alt = ready_opening_alternate(s,{**subset,'startup':startup},order,prepared,direction,current,incoming_readback)
            if alt is not None:
                preferred, alternate_plan = alt

                def authorize_alternate():
                    require_recovery()
                    require_paused_spares()

                try:
                    alternate_readback = confirm_ready_alternate(s,client,preferred,alternate_plan['executionPlan'],
                                                                first,authorize_alternate)
                    if alternate_readback is not None:
                        rotated = [first,preferred,*(row for row in order[1:] if row['id']!=preferred['id'])]
                        # finish_opening rechecks authority under the same lock as adoption.
                        return finish_opening(rotated[:2],rotated,alternate_plan,alternate_readback)
                except OpeningAlternateRevoked:
                    pass
                preferred = None
                require_recovery(pair[1]['id'])
                original_required = True

        plan = prepared['executionPlan']
        if recovered:require_paused_spares()
        authority=(s.preparation_authority(lambda: require_recovery(pair[1]['id']))
                   if recovered or original_required else nullcontext())
        with authority:
            try:s.prepare_deck(client,pair[1],2,plan['tempoSchedule'][1]['fromBpm'],cue=plan['selections'][1])
            except TrackMetadataChanged as exc:
                pair,prepared=s.refresh_key_plan({**s.snapshot(),**prepared,'order':pair,
                    'executionPlan':{**plan,'applied':True}},exc.track,1)
                plan=prepared['executionPlan']
                s.prepare_deck(client,pair[1],2,plan['tempoSchedule'][1]['fromBpm'],cue=plan['selections'][1],checked=exc.track)
        t=s.telemetry(client)
        return finish_opening(pair,order,prepared,t)
    except OpeningHandoffHeld:
        with s.lock:
            if (s.state.get('startup') or {}).get('id') == startup['id']:
                startup['status']='handoff-held';s.update(startup=copy.deepcopy(startup))
        raise
    except SpareLoadIdentityUnconfirmed as exc:
        with s.lock:
            if (s.state.get('startup') or {}).get('id') == startup['id']:
                startup['status']='handoff-held';s.update(startup=copy.deepcopy(startup))
        raise OpeningHandoffHeld(str(exc)) from exc
    except Exception:
        startup['status']='blocked';s.update(startup=copy.deepcopy(startup));raise
