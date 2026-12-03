"""Bounded DJ transition recipes; native ramps execute timing, not an LLM.

Native stems protect a lead handoff when high-quality separation is ready.
This controls competing parts; it does not identify vocals or musical phrases.
Frequency-specific EQ remains the explicit, less selective fallback.
"""
from contextlib import nullcontext

from hyphy_engine import deck_rotation
from hyphy_engine.bass_swap import LOOP_BASS_SWAP, valid_swap
from hyphy_engine.dj_bridge import BridgeDeadlineReached
from hyphy_engine.incoming_loop import IncomingLoopPlan, LANDING_TOLERANCE_BEATS, MAX_WRAPS, RELEASE_DEADLINE_BEATS
import math
import re
import time
from hyphy_engine.playback import (
    Action, PlaybackError as BridgeError, PlaybackReadTimeout, Reading, as_bool, execute_playback, read_playback,
)


CONTROLS = ('eq_low_freq', 'eq_mid_freq', 'eq_high_freq', 'level')
LEAD_CONTROLS = ('stem Vocal', 'stem Instru')
LEAD_POLICY = 'single-lead-v1'
BAND_PROFILE_BASIS = 'measured-band-windows'
BAND_FADE_FINAL_BEATS = 2
BAND_FADE_HOLD = .35
BAND_OUTGOING_HIGH = .30
CONTROL_LABELS = dict(zip(CONTROLS + LEAD_CONTROLS,
                          ('bass', 'midrange', 'treble', 'channel fader', 'vocal stem', 'instrumental stem')))
LOOP_LAUNCH_EARLY_BEATS = .2
SHORT_EQ_FADE_BEATS = 8
SHORT_EQ_FIRST_BEATS = 3
SHORT_EQ_FINAL_BEATS = 2
SHORT_EQ_TREBLE_MAX = .30
SHORT_EQ_TEMPO_TOLERANCE_BPM = .15


class MixerControlChanged(BridgeError):
    """An operator changed the owned mixer before a blend was dispatched."""


class BandReleaseInputUnverified(MixerControlChanged):
    """The incoming signal or its beat grid did not confirm the release."""

    def __init__(self, observation):
        reason = {
            'meter-unavailable': 'The incoming deck’s routed meter was unavailable',
            'signal-quiet': 'The incoming deck’s routed signal stayed below the release threshold',
            'phase-unverified': 'The decks’ synchronized phase could not be confirmed',
            'bar-unverified': 'The decks’ bar alignment could not be confirmed',
        }[observation['status']]
        super().__init__(reason+' during the blend. No outgoing Pause was sent.')


class ShortEQControlUnverified(MixerControlChanged):
    """The observed EQ or level did not confirm a planned short overlap."""


class ShortEQInputUnverified(MixerControlChanged):
    """The incoming signal or its clock could not authorize an EQ step."""
    def __init__(self, proof):
        self.proof = proof
        reason = {'meter-unavailable':'The incoming deck signal reading was unavailable',
                  'signal-quiet':'The incoming deck signal was below the verification floor',
                  'phase-unverified':'The decks’ synchronized phase could not be confirmed'}[proof['status']]
        super().__init__(reason+' during the short EQ handoff.')


class ShortEQEndpointUnverified(MixerControlChanged):
    """Existing endpoint gates refused release of the outgoing deck."""
    def __init__(self, proof):
        self.proof = proof
        reason = {
            'meter-unavailable': 'The incoming deck signal reading was unavailable',
            'signal-quiet': 'The incoming deck signal was below the verification floor',
            'phase-unverified': 'The decks’ synchronized phase could not be confirmed',
            'tempo-unverified': 'The deck tempo did not match the verified blend',
            'playhead-unverified': 'A playhead moved outside the verified range',
            'timing-unverified': 'Verification did not finish in time',
        }[proof['status']]
        super().__init__(reason+' at the short crossfade endpoint.')


def camelot_compatible(outgoing_key, incoming_key):
    a = re.fullmatch(r'(1[0-2]|[1-9])([AB])', outgoing_key or '')
    b = re.fullmatch(r'(1[0-2]|[1-9])([AB])', incoming_key or '')
    if not a or not b:
        return False
    gap = abs(int(a[1]) - int(b[1]))
    return gap == 0 or (a[2] == b[2] and min(gap, 12 - gap) == 1)


def transition_recipe(outgoing, incoming, style='phrase', seconds=None, bpm=None, *, quick_blend_seconds=None):
    if style == 'quick':
        fade=8
        reason='Short listening preview using the native crossfader.'
        if quick_blend_seconds is not None:
            fade=4*round(quick_blend_seconds*bpm/240)
            reason='Native crossfader blend aligned to four-beat bars.'
        return {'technique':'crossfade','label':'Quick crossfade','reason':reason,
                'fadeBeats':fade,'phraseBeats':4}
    compatible = camelot_compatible(outgoing.get('camelot'), incoming.get('camelot'))
    def family(track):
        genre=re.sub(r'[^a-z0-9]', '', (track.get('genre') or '').lower())
        if 'drumandbass' in genre or 'drumbass' in genre or genre=='dnb':return 'dnb'
        if 'techno' in genre:return 'techno'
        if 'house' in genre or 'progressive' in genre or 'trance' in genre:return 'house'
        if any(g in genre for g in ('hiphop','rnb','pop','openformat')):return 'short'
        return 'unknown'
    first,second=family(outgoing),family(incoming)
    genre=first if first==second else 'unknown'
    profiles={
        'dnb':('D&B bass swap',64,64,.85),
        'house':('House blend',128 if compatible else 64,64,.8),
        'techno':('Percussion blend',64,64,.8),
        'short':('Short bass handoff',16,16,.75),
        'unknown':('Restrained handoff',32,32,.75),
    }
    label,fade,block,entry=profiles[genre]
    # A compatible key never establishes that two voices or lead lines fit.
    # No trusted, time-specific vocal/lead evidence exists in this version.
    reason=f'{label}: hand over one lead at a time; vocal and melody activity is unverified.'
    result = {'technique':'bass-swap' if compatible else 'restrained-bass-swap',
            'label':label,'reason':reason,'fadeBeats':fade,'phraseBeats':block,
            'entryLevel':entry,'genreFamily':genre,'tonalOverlap':False,
            'harmonicCompatible':compatible,'leadPolicy':LEAD_POLICY,
            'basis':'catalog genre and native key estimates; no vocal or section detection'}
    if seconds is not None and seconds <= 30:
        # Leave at least half the trial interval for the next track to load.
        # These are shortened audition mixes, not detected musical phrases.
        cap = max(8, min(32, int(seconds * bpm / 60 / 2 / 8) * 8))
        result.update(fadeBeats=min(fade, cap), phraseBeats=4, trial=True)
        result['reason'] += ' Short trial: overlap is capped to leave preload time.'
    return result


def band_profile_for_recipe(recipe):
    """Accept bounded per-band moves over a measured overlap, never a short blend."""
    length = recipe.get('fadeBeats')
    profile = recipe.get('bandProfile')
    if length not in (16, 32, 64, 128) or not isinstance(profile, dict) or profile.get('basis') != BAND_PROFILE_BASIS:
        return None
    binding, channel, mid, high = (profile.get(part) for part in ('binding', 'channel', 'mid', 'high'))
    if not all(isinstance(part, dict) for part in (binding, channel, mid, high)):
        return None
    if (not all(isinstance(binding.get(key), str) and binding[key] for key in ('outCueId', 'inCueId'))
            or not all(type(binding.get(key)) in (int, float) and math.isfinite(binding[key])
                       for key in ('outBeat', 'inBeat'))):
        return None

    def bounded_step(part, start, ramp, minimum):
        beat, span = part.get(start), part.get(ramp)
        return (type(beat) is int and type(span) is int and beat >= minimum and span >= 1
                and beat + span <= length - BAND_FADE_FINAL_BEATS - 1)

    def bounded_level(part, low, high):
        level = part.get('entryLevel')
        return type(level) in (int, float) and low <= level <= high

    if not (bounded_level(channel, .55, .85) and bounded_level(high, .20, .42)
            and bounded_step(channel, 'openBeat', 'rampBeats', 2)
            and bounded_step(mid, 'outBeat', 'outRampBeats', 2)
            and bounded_step(mid, 'inBeat', 'inRampBeats', 3)
            and bounded_step(high, 'inBeat', 'inRampBeats', 0)
            and bounded_step(high, 'outBeat', 'outRampBeats', 2)
            and mid['outBeat'] + mid['outRampBeats'] <= mid['inBeat']
            and high['inBeat'] + high['inRampBeats'] <= high['outBeat']
            and high['inBeat'] < mid['outBeat']
            and high['outBeat'] > max(mid['outBeat'], length*5//8)):
        return None
    return profile


def value(raw):
    if isinstance(raw, bool):
        raise BridgeError('Invalid mixer control reading.')
    try:
        result = float(raw)
    except (ValueError,TypeError) as exc:
        raise BridgeError('Missing mixer control reading.') from exc
    if not math.isfinite(result) or not 0 <= result <= 1:
        raise BridgeError('Mixer control reading is outside 0–1.')
    return result


def mixer_control_readback(controls):
    return ', '.join(f'{CONTROL_LABELS[name]} {position:.0%}' for name,position in controls.items())


def loop_cleanup_descriptor(value):
    """Only an exact native recording and supported loop size may be recovered."""
    if (not isinstance(value, dict) or type(value.get('deck')) is not int
            or value['deck'] not in deck_rotation.FOUR or type(value.get('beats')) is not int
            or value['beats'] not in (4, 8) or not re.fullmatch(r'[a-f0-9]{64}', str(value.get('recording')))):
        raise BridgeError('Invalid retained loop ownership.')
    start = value.get('startMs')
    if start is not None and (type(start) not in (int, float) or not math.isfinite(start) or not 0 <= start <= 86_400_000):
        raise BridgeError('Invalid retained loop marker.')
    result = {key: value.get(key) for key in ('deck', 'recording', 'beats', 'startMs')}
    if value.get('kind') == 'incoming':
        end = value.get('endMs')
        if end is not None and (type(end) not in (int, float) or not math.isfinite(end)
                                or start is None or not start < end <= 86_400_000):
            raise BridgeError('Invalid retained incoming loop endpoint.')
        result.update(kind='incoming', endMs=end)
        if 'plannedMarkers' in value:
            planned = value['plannedMarkers']
            if (start is not None or end is not None or not isinstance(planned, dict)
                    or set(planned) != {'startMs', 'endMs'}
                    or any(type(marker) not in (int, float) or not math.isfinite(marker) for marker in planned.values())
                    or not 0 <= planned['startMs'] < planned['endMs'] <= 86_400_000):
                raise BridgeError('Invalid retained incoming loop plan.')
            result['plannedMarkers'] = dict(planned)
    return result


class PlaybackAutomation:
    def read_field(self, client, field, deck=None, argument=None):
        return read_playback(client, Reading(field, deck, argument), query=self.q)

    def execute(self, client, *actions):
        return execute_playback(client, *actions, send=self.send)


class NativeHandoff(PlaybackAutomation):
    """One explicitly addressed start and one owned native crossfade.

    The pair is one step of the set's deck rotation: A/B alternating, or
    A, B, C, D in order on a four-deck layout. Odd decks sit on the left of
    the crossfader and even decks on the right; both assignments are read back
    before anything starts, and in a four-deck rotation no other deck may be
    playing, because the fade would bring it up on the incoming side.

    A global mix_now can choose a selected preparation deck in a four-deck
    setup. Keep transport, sync reference and the fade's beat clock explicit;
    a missing acknowledgement must never cause another Play or fade.
    """
    def __init__(self, query, send, sleep):
        self.q, self.send, self.sleep = query, send, sleep
        self.ramps = {}
        self.dispatched = False
        self.loop = None
        self.incoming_plan = None
        self.incoming_progress = None
        self.incoming_last_position = None
        self.incoming_last_master = None
        self.hold_loop = False
        self.prepared_transport = None
        self.play_receipt = None
        self.play_confirmed_at = None
        self.short_fade = None
        self.short_fade_final_attempted = False
        self.band_fade = None

    def prepare_transport(self, client, outgoing, incoming, beats, decks=deck_rotation.TWO, *, keep_master=False):
        """Prepare the sync reference, or only verify it after a missed Play window."""
        if self.dispatched:
            raise BridgeError('This transition was already dispatched. No repeat was sent.')
        if (decks not in (deck_rotation.TWO,deck_rotation.FOUR) or not deck_rotation.pair(outgoing,incoming,decks)
                or type(beats) is not int or not 1 <= beats <= 256):
            raise BridgeError('Invalid addressed transition.')
        start=value(self.read_field(client, 'crossfader'))
        end=deck_rotation.crossfader_end(incoming)
        if abs(start-(1-end))>.02:
            raise MixerControlChanged('Crossfader moved before the transition. No playback was started.')
        if (not as_bool(self.read_field(client, 'playing', outgoing)) or
                as_bool(self.read_field(client, 'playing', incoming))):
            raise MixerControlChanged('Deck playback changed before the transition. No playback was started.')
        if not all(as_bool(self.read_field(client, 'crossfader_side', deck, deck_rotation.side(deck)))
                   for deck in sorted((outgoing,incoming))):
            raise MixerControlChanged('Deck crossfader assignments changed. No playback was started.')
        if any(as_bool(self.read_field(client, 'playing', deck)) for deck in decks if deck not in (outgoing,incoming)):
            raise MixerControlChanged('Another deck is playing. No playback was started.')
        # play_sync uses the selected master as reference on four-deck skins.
        # Setting it does not seek or restart the outgoing recording.
        if not keep_master:
            self.execute(client, Action('set_master_deck', outgoing))
        if not as_bool(self.read_field(client, 'master_deck', outgoing)):
            raise BridgeError('The outgoing sync reference was not confirmed. Playback was not started.')
        self.prepared_transport = ((outgoing,incoming,beats,decks),start)
        return start

    def dispatch(self, client, outgoing, incoming, beats, decks=deck_rotation.TWO, *, loop_recording=None,
                 incoming_loop=None, incoming_recording=None, incoming_track_id=None, before_crossfade=None,
                 play_guard=None, short_fade_guard=None, band_fade_guard=None):
        if self.dispatched:
            raise BridgeError('This transition was already dispatched. No repeat was sent.')
        if play_guard is None:
            start = self.prepare_transport(client,outgoing,incoming,beats,decks)
        else:
            if (not self.prepared_transport or self.prepared_transport[0] != (outgoing,incoming,beats,decks)
                    or loop_recording is not None or incoming_loop is not None):
                raise BridgeError('The guarded transition lost its prepared transport. No Play was sent.')
            start = self.prepared_transport[1]
        if short_fade_guard is not None and (play_guard is None or beats != SHORT_EQ_FADE_BEATS):
            raise BridgeError('A short EQ handoff needs guarded eight-beat transport.')
        if band_fade_guard is not None and (beats not in (16, 32, 64, 128) or short_fade_guard is not None
                or incoming_loop is not None or loop_recording is not None or before_crossfade is None):
            raise BridgeError('A measured band fade needs an exact non-looped overlap and source proof.')
        end=deck_rotation.crossfader_end(incoming)
        if loop_recording is not None and incoming_loop is not None:
            raise ValueError('Only one deck can be looped per handoff.')
        if incoming_loop is not None:
            bpm = self.read_field(client, 'bpm', outgoing)
            if type(bpm) not in (int, float) or not 40 <= bpm <= 300:
                raise BridgeError('The outgoing tempo was unavailable for the loop launch. No Play was sent.')
            seconds_per_beat = 60 / bpm
            outgoing_id = self.read_field(client, 'recording_id', outgoing)
            native_deadline = getattr(client, 'native_deadline', None)
            bound = native_deadline if callable(native_deadline) else lambda _: nullcontext()
            arm_cutoff = self.prepare_incoming_loop(client, outgoing, incoming, beats, incoming_loop,
                                                    incoming_recording, incoming_track_id, outgoing_id,
                                                    seconds_per_beat, bound)
            self.start_at_loop_launch(client, outgoing, incoming, start, incoming_loop.mix_master_beat,
                                      outgoing_id, incoming_track_id, seconds_per_beat, bound, arm_cutoff)
        elif play_guard is None:
            if loop_recording is not None:
                self.engage_loop(client, outgoing, loop_recording, 8 if beats >= 16 else 4)
            self.dispatched=True
            self.execute(client, Action('start_synced', incoming))
        else:
            with play_guard() as receipt:
                self.dispatched=True
                self.execute(client, Action('start_synced', incoming))
                self.play_receipt = receipt
        for attempt in range(4):
            if as_bool(self.read_field(client, 'playing', incoming)):
                self.play_confirmed_at = time.time()
                break
            if attempt<3:self.sleep(.05)
        else:
            raise BridgeError('Incoming playback was not confirmed. No fade or repeat Play was sent.')
        # Do not make a silent or changed pair audible after an uncertain start.
        if (not as_bool(self.read_field(client, 'playing', outgoing)) or
                not as_bool(self.read_field(client, 'master_deck', outgoing)) or
                abs(value(self.read_field(client, 'crossfader'))-start)>.02):
            raise MixerControlChanged('The playing pair changed after start. No crossfade was sent.')
        if self.incoming_plan and (
                not as_bool(self.read_field(client, 'loop_active', incoming))
                or self.read_field(client, 'recording_id', incoming) != incoming_track_id
                or not self.continuous_mode(client, incoming)):
            raise MixerControlChanged('The incoming loop changed after sync. No crossfade was sent.')
        if before_crossfade is not None:
            before_crossfade()
            if abs(value(self.read_field(client, 'crossfader')) - start) > .02:
                raise MixerControlChanged('Crossfader moved while checking incoming playback. No crossfade was sent.')
        # A looped deck's beat position wraps. Run the crossfade from the
        # other deck so native ramp time stays independent of the loop.
        clock = incoming if self.loop and self.loop.get('kind') != 'incoming' else outgoing
        self.ramps['crossfade'] = clock
        if self.incoming_plan:
            self.incoming_fade_end = end
            self.incoming_fade_end_beat = self.incoming_plan.mix_master_beat + beats
            first_leg = round(self.incoming_plan.landing_master_beat - self.incoming_plan.mix_master_beat)
            self.incoming_fade_hold = start + .4 * (end - start)
            self.execute(client, Action('ramp', clock, ('hyphy_engine_crossfade', 'crossfader', None,
                                                       start, self.incoming_fade_hold, first_leg)))
        elif short_fade_guard is not None:
            hold = start + .4 * (end - start)
            self.short_fade = {'hold':hold, 'end':end, 'phase':'starting'}
            with short_fade_guard(start, SHORT_EQ_FIRST_BEATS, 'first') as beat:
                self.execute(client, Action('ramp', clock, ('hyphy_engine_crossfade', 'crossfader', None,
                                                           start, hold, SHORT_EQ_FIRST_BEATS)))
                self.short_fade.update(phase='overlap', firstDispatchedAt=time.time(), firstStartBeat=beat)
        elif band_fade_guard is not None:
            hold = start + BAND_FADE_HOLD * (end - start)
            self.band_fade = {'hold':hold, 'start':start, 'end':end, 'phase':'starting'}
            first_beats = min(4, beats // 8)
            with band_fade_guard(start, first_beats, 'first') as beat:
                self.execute(client, Action('ramp', clock, ('hyphy_engine_crossfade', 'crossfader', None,
                                                           start, hold, first_beats)))
                self.band_fade.update(phase='overlap', firstDispatchedAt=time.time(), firstStartBeat=beat)
        else:
            self.execute(client, Action('ramp', clock, ('hyphy_engine_crossfade', 'crossfader', None, start, end, beats)))
        return self.incoming_progress

    def loop_launch_sample(self, client, outgoing, goal, seconds_per_beat, bound, maximum=None):
        # A reply can carry a beat sampled as early as the read's issue time.
        # Never add its remaining beat allowance to the time it returned.
        issued_at = time.monotonic()
        read_cutoff = issued_at + (LOOP_LAUNCH_EARLY_BEATS + RELEASE_DEADLINE_BEATS) * seconds_per_beat
        if maximum is not None:
            read_cutoff = min(read_cutoff, maximum)
        try:
            with bound(read_cutoff):
                master = float(self.read_field(client, 'beat_position', outgoing))
        except (BridgeDeadlineReached, PlaybackReadTimeout) as error:
            raise BridgeError('The outgoing beat read missed the loop launch window. No Play was sent.') from error
        except (TypeError, ValueError) as error:
            raise BridgeError('The outgoing beat was unavailable for the loop launch. No Play was sent.') from error
        offset = master - goal
        if not -LOOP_LAUNCH_EARLY_BEATS <= offset <= RELEASE_DEADLINE_BEATS:
            raise BridgeError('Loop preparation missed the launch beat. No Play was sent.')
        cutoff = issued_at + (RELEASE_DEADLINE_BEATS - offset) * seconds_per_beat
        if maximum is not None:
            cutoff = min(cutoff, maximum)
        if time.monotonic() >= cutoff:
            raise BridgeError('The outgoing beat reply was too old for the loop launch. No Play was sent.')
        return master, cutoff

    def start_at_loop_launch(self, client, outgoing, incoming, start, goal,
                             outgoing_id, incoming_id, seconds_per_beat, bound, arm_cutoff):
        _, cutoff = self.loop_launch_sample(client, outgoing, goal, seconds_per_beat, bound, arm_cutoff)
        try:
            with bound(cutoff):
                if (not as_bool(self.read_field(client, 'playing', outgoing))
                        or not as_bool(self.read_field(client, 'master_deck', outgoing))
                        or self.read_field(client, 'recording_id', outgoing) != outgoing_id
                        or as_bool(self.read_field(client, 'playing', incoming))):
                    raise MixerControlChanged('The playing or cued deck changed before the loop launch. No Play was sent.')
                if self.incoming_plan:
                    if (not as_bool(self.read_field(client, 'loop_active', incoming))
                            or not self.continuous_mode(client, incoming, query=self.q)):
                        raise MixerControlChanged('The armed incoming loop changed before launch. No Play was sent.')
                    markers = self.loop_markers(client, incoming, query=self.q)
                    if (markers['beats'] != self.loop['beats']
                            or abs(markers['startMs'] - self.loop['startMs']) > 3
                            or abs(markers['endMs'] - self.loop['endMs']) > 3):
                        raise MixerControlChanged('The armed incoming loop markers changed before launch. No Play was sent.')
                if (abs(value(self.read_field(client, 'crossfader')) - start) > .02
                        or self.read_field(client, 'recording_id', incoming) != incoming_id):
                    raise MixerControlChanged('The incoming recording or crossfader changed before launch. No Play was sent.')
                if time.monotonic() >= cutoff:
                    raise BridgeError('The final loop launch checks missed their window. No Play was sent.')
                self.dispatched = True
                self.execute(client, Action('start_synced', incoming))
        except (BridgeDeadlineReached, PlaybackReadTimeout) as error:
            if self.dispatched:
                raise
            raise BridgeError('The final loop launch checks missed their window. No Play was sent.') from error

    def finish_short_fade(self, client, guard):
        stage = self.short_fade
        if not stage or stage['phase'] != 'overlap':
            raise BridgeError('This short crossfade has no pending final leg.')
        with guard(stage['hold'], SHORT_EQ_FINAL_BEATS, 'final') as beat:
            self.short_fade_final_attempted = True
            self.execute(client, Action('ramp', self.ramps['crossfade'], ('hyphy_engine_crossfade', 'crossfader',
                         None, stage['hold'], stage['end'], SHORT_EQ_FINAL_BEATS)))
            stage.update(phase='finishing', finalDispatchedAt=time.time(), finalStartBeat=beat)

    def finish_band_fade(self, client, guard):
        stage = self.band_fade
        if not stage or stage['phase'] != 'overlap' or stage.get('finalAttempted'):
            raise BridgeError('This measured crossfade has no pending final leg.')
        with guard(stage['hold'], BAND_FADE_FINAL_BEATS, 'final') as beat:
            stage['finalAttempted'] = True
            self.execute(client, Action('ramp', self.ramps['crossfade'], ('hyphy_engine_crossfade', 'crossfader',
                         None, stage['hold'], stage['end'], BAND_FADE_FINAL_BEATS)))
            stage.update(phase='finishing', finalDispatchedAt=time.time(), finalStartBeat=beat)

    def prepare_incoming_loop(self, client, outgoing, incoming, fade_beats, plan, recording, track_id,
                              outgoing_id, seconds_per_beat, bound):
        if (not isinstance(plan, IncomingLoopPlan)
                or not re.fullmatch(r'[a-f0-9]{64}', str(recording))
                or not isinstance(track_id, str) or not track_id.endswith(':' + recording)):
            raise ValueError('An incoming loop needs the planned exact recording.')
        start_master = plan.mix_master_beat
        landing = plan.landing_master_beat - start_master
        if landing != round(landing) or not 4 <= fade_beats - landing <= 8:
            raise ValueError('An incoming loop needs a post-landmark blend of one or two bars.')
        repeated = plan.release_master_beat - start_master
        if repeated % plan.beats != 0 or not 1 <= repeated / plan.beats <= MAX_WRAPS:
            raise ValueError('An incoming loop needs one to four complete repeats.')
        self.incoming_progress = {'kind': 'incoming', 'status': 'skipped'}
        if getattr(client, 'supports_continuous_loops', False) is not True:
            self.incoming_progress['reason'] = 'Playback adapter does not verify continuous loops.'
            return
        if (self.read_field(client, 'recording_id', incoming) != track_id
                or self.read_field(client, 'selection_id', incoming) != recording):
            raise MixerControlChanged('The incoming recording changed before loop entry.')
        if as_bool(self.read_field(client, 'loop_active', incoming)):
            raise MixerControlChanged('The incoming deck already has a loop. No loop or Play was sent.')
        try:
            continuous = self.continuous_mode(client, incoming, query=self.q)
        except (BridgeError, OSError):
            self.incoming_progress['reason'] = 'The backend did not confirm continuous loop mode.'
            return
        if not continuous:
            self.incoming_progress['reason'] = 'The deck is configured for loop-back or loop-roll.'
            return
        if (abs(float(self.read_field(client, 'beat_position', incoming)) - plan.start_beat) > .20
                or abs(float(self.read_field(client, 'position_ms', incoming)) - plan.start_ms) > 45):
            self.incoming_progress['reason'] = 'The incoming pause does not match the verified loop anchor.'
            return
        master, cutoff = self.loop_launch_sample(client, outgoing, start_master, seconds_per_beat, bound)
        try:
            with bound(cutoff):
                if time.monotonic() >= cutoff:
                    raise BridgeError('Loop activation missed the launch window. No Play was sent.')
                self.loop = {'kind': 'incoming', 'deck': incoming, 'recording': recording, 'beats': plan.beats,
                             'startMs': None, 'endMs': None}
                self.execute(client, Action('enter_continuous_loop_if_paused', incoming, (plan.beats,)))
                self.loop['plannedMarkers'] = {'startMs': plan.start_ms, 'endMs': plan.end_ms}
                if not as_bool(self.read_field(client, 'loop_active', incoming)):
                    self.loop = None
                    raise BridgeError('Incoming loop activation was not confirmed. No Play was sent.')
                if (self.read_field(client, 'recording_id', incoming) != track_id
                        or as_bool(self.read_field(client, 'playing', incoming))
                        or not self.continuous_mode(client, incoming, query=self.q)):
                    raise MixerControlChanged('The incoming deck changed during loop activation. No Play was sent.')
                actual = self.loop_markers(client, incoming, query=self.q)
                if (actual['beats'] != plan.beats or abs(actual['startMs'] - plan.start_ms) > 35
                        or abs(actual['endMs'] - plan.end_ms) > 45):
                    raise BridgeError('Incoming loop anchors did not match the plan. No Play was sent.')
        except (BridgeDeadlineReached, PlaybackReadTimeout) as error:
            raise BridgeError('Loop activation was not verified in the launch window. No Play was sent.') from error
        self.loop.update(startMs=actual['startMs'], endMs=actual['endMs'])
        self.loop.pop('plannedMarkers', None)
        self.incoming_plan = plan
        self.incoming_outgoing = outgoing
        self.incoming_outgoing_id = outgoing_id
        self.incoming_last_master_move = time.monotonic()
        self.incoming_last_position = plan.start_beat
        self.incoming_last_master = master
        self.incoming_progress.update(status='looping', deck=incoming, trackId=track_id,
                                      startMasterBeat=start_master, releaseMasterBeat=plan.release_master_beat,
                                      landingMasterBeat=plan.landing_master_beat, landmarkBeat=plan.landmark_beat,
                                      wraps=0, released=False, **actual)
        return cutoff

    @staticmethod
    def continuous_mode(client, deck, *, query=None):
        return not (as_bool(read_playback(client, Reading('loop_back', deck), query=query))
                    or as_bool(read_playback(client, Reading('loop_roll_mode', deck), query=query)))

    @staticmethod
    def loop_markers(client, deck, *, query=None):
        markers = {
            'beats': float(read_playback(client, Reading('loop_beats', deck), query=query)),
            'startMs': float(read_playback(client, Reading('loop_start_ms', deck), query=query)),
            'endMs': float(read_playback(client, Reading('loop_end_ms', deck), query=query)),
        }
        if (markers['beats'] not in (4, 8) or not all(math.isfinite(n) for n in markers.values())
                or not 0 <= markers['startMs'] < markers['endMs'] <= 86_400_000):
            raise BridgeError('Invalid incoming loop readback.')
        return markers

    def advance_incoming_loop(self, client, outgoing, incoming):
        plan, evidence = self.incoming_plan, self.incoming_progress
        if plan is None or evidence['status'] == 'landed':
            return evidence
        if (incoming.get('id') != evidence['trackId'] or not incoming.get('playing')
                or outgoing.get('id') != self.incoming_outgoing_id or not outgoing.get('playing')):
            raise MixerControlChanged('The playing pair changed during the incoming loop.')
        master, local = outgoing['beatPosition'], incoming['beatPosition']
        if not all(type(n) in (int, float) and math.isfinite(n) for n in (master, local)):
            raise BridgeError('The incoming loop clock is unavailable.')
        if evidence['status'] == 'released':
            if local >= plan.landmark_beat:
                # Project the master beat back to the exact landmark from the
                # first observation at or beyond it. A late tick cannot by
                # itself make a properly aligned release appear late.
                landing = master - (local - plan.landmark_beat)
                error = landing - plan.landing_master_beat
                evidence.update(observedLandingMasterBeat=landing, landingErrorBeats=error)
                if abs(error) > LANDING_TOLERANCE_BEATS:
                    raise BridgeError('Incoming phrase landing could not be verified.')
                # The loop intro can be bass-light. Keep A at a useful level
                # until B reaches its measured landmark, then finish the blend.
                if getattr(client, 'supports_source_signal', False) is True:
                    metered = {**incoming, 'level': self.read_field(client, 'source_signal_level', evidence['deck'])}
                    if TransitionMixer.signal_proof(metered, outgoing) is None:
                        raise MixerControlChanged('Incoming signal or phase was lost before completing the loop blend.')
                crossfader = value(self.read_field(client, 'crossfader'))
                if abs(crossfader - self.incoming_fade_hold) > .055:
                    raise MixerControlChanged('Crossfader was not at its expected incoming loop hold.')
                remaining = round(self.incoming_fade_end_beat - master)
                if remaining < 2:
                    raise BridgeError('Incoming phrase arrived too late to complete a verified blend.')
                self.execute(client, Action('cancel_ramp', self.incoming_outgoing, ('hyphy_engine_crossfade',)),
                             Action('ramp', self.incoming_outgoing,
                                    ('hyphy_engine_crossfade', 'crossfader', None, crossfader,
                                     self.incoming_fade_end, remaining)))
                evidence['status'] = 'landed'
            return evidence
        self.hold_loop = True
        elapsed = master - self.incoming_last_master
        now = time.monotonic()
        if not -.05 <= elapsed < plan.beats / 2 or now - self.incoming_last_master_move > 1:
            raise BridgeError('Incoming loop clock jumped or became stale. Loop release is on hold.')
        if elapsed > .01:
            self.incoming_last_master_move = now
        if not plan.start_beat - .2 <= local <= plan.start_beat + plan.beats + .2:
            raise BridgeError('Incoming loop position moved outside its verified window.')
        if local < self.incoming_last_position - plan.beats / 2:
            evidence['wraps'] += 1
        self.incoming_last_master, self.incoming_last_position = master, local
        if evidence['wraps'] > MAX_WRAPS or master > plan.release_master_beat + RELEASE_DEADLINE_BEATS:
            raise BridgeError('Incoming loop release window was missed. No late release was sent.')
        if master < plan.release_master_beat or evidence['wraps'] == 0:
            self.hold_loop = False
            return evidence
        phase = local - plan.start_beat
        if not -.2 <= phase <= RELEASE_DEADLINE_BEATS:
            raise BridgeError('Incoming loop release did not coincide with its first beat. Release is on hold.')
        if self.release_loop(client, timed=True) != 'released':
            raise MixerControlChanged('The incoming loop changed before release. The handoff is on hold.')
        self.hold_loop = False
        evidence.update(status='released', released=True)
        return evidence

    def engage_loop(self, client, deck, recording, beats):
        if self.read_field(client, 'selection_id', deck) != recording:
            raise MixerControlChanged('The outgoing recording changed before loop entry.')
        if as_bool(self.read_field(client, 'loop_active', deck)):
            raise MixerControlChanged('The outgoing deck already has a loop. No loop or Play was sent.')
        self.loop = {'deck': deck, 'recording': recording, 'beats': beats, 'startMs': None}
        self.execute(client, Action('enter_loop', deck, (beats,)))
        if (not as_bool(self.read_field(client, 'loop_active', deck))
                or float(self.read_field(client, 'loop_beats', deck)) != beats):
            raise BridgeError('The outgoing beat loop was not confirmed. Incoming playback was not started.')
        start = float(self.read_field(client, 'loop_start_ms', deck))
        if not math.isfinite(start) or not 0 <= start <= 86_400_000:
            raise BridgeError('The outgoing loop marker was not confirmed.')
        self.loop['startMs'] = start

    def release_loop(self, client, *, timed=False):
        if self.loop is None:
            return None
        loop = self.loop
        if self.hold_loop and not timed:
            raise BridgeError('An incoming loop missed verification. Stop explicitly to clean it up.')
        deck = loop['deck']
        if (read_playback(client, Reading('selection_id', deck)) != loop['recording']
                or not as_bool(read_playback(client, Reading('loop_active', deck)))):
            self.loop = None
            return 'already-inactive'
        planned = loop.get('plannedMarkers') if loop.get('kind') == 'incoming' and loop['startMs'] is None else None
        if planned is not None:
            # Play was never sent. A matching plan is only cleanable after a
            # new paused-deck proof, including both native marker readbacks.
            if timed or as_bool(read_playback(client, Reading('playing', deck))):
                raise BridgeError('Pause the incoming deck before checking its retained loop.')
            if not self.continuous_mode(client, deck):
                self.loop = None
                return 'ownership-changed'
            if as_bool(read_playback(client, Reading('playing', deck))):
                raise BridgeError('Pause the incoming deck before checking its retained loop.')
            markers = self.loop_markers(client, deck)
            if (markers['beats'] != loop['beats']
                    or abs(markers['startMs'] - planned['startMs']) > 35
                    or abs(markers['endMs'] - planned['endMs']) > 45
                    or read_playback(client, Reading('selection_id', deck)) != loop['recording']):
                self.loop = None
                return 'ownership-changed'
        elif loop['startMs'] is None:
            raise BridgeError('Outgoing loop ownership is unconfirmed. Inspect the deck.')
        elif (float(read_playback(client, Reading('loop_beats', deck))) != loop['beats']
                or abs(float(read_playback(client, Reading('loop_start_ms', deck)))-loop['startMs']) > 3):
            self.loop = None
            return 'ownership-changed'
        if loop.get('kind') == 'incoming' and planned is None:
            markers = self.loop_markers(client, deck)
            if (not self.continuous_mode(client, deck) or loop.get('endMs') is None
                    or abs(markers['endMs'] - loop['endMs']) > 3):
                self.loop = None
                return 'ownership-changed'
            if timed:
                outgoing = self.incoming_outgoing
                master = float(read_playback(client, Reading('beat_position', outgoing)))
                local = float(read_playback(client, Reading('beat_position', deck)))
                plan = self.incoming_plan
                if (not 0 <= master - plan.release_master_beat <= RELEASE_DEADLINE_BEATS
                        or not -.2 <= local - plan.start_beat <= RELEASE_DEADLINE_BEATS
                        or abs((master - plan.release_master_beat) - (local - plan.start_beat)) > LANDING_TOLERANCE_BEATS):
                    raise BridgeError('Incoming loop release window expired before dispatch.')
                self.incoming_progress.update(observedReleaseMasterBeat=master,
                                              observedReleaseIncomingBeat=local)
        execute_playback(client, Action('exit_loop', deck))
        if as_bool(read_playback(client, Reading('loop_active', deck))):
            raise BridgeError('Outgoing loop release was not confirmed.')
        self.loop = None
        return 'released'

    def cancel_ramps(self, client):
        if self.ramps:
            # Bypass a cancelled worker's send guard, exactly as owned EQ ramps.
            execute_playback(client, Action('cancel_ramp', self.ramps['crossfade'], ('hyphy_engine_crossfade',)))
            self.ramps.clear()


class TransitionMixer(PlaybackAutomation):
    def __init__(self, query, send):
        self.q, self.send = query, send
        self.baselines = {}
        self.ramps = {}
        self.done = set()
        self.recipe = None
        self.incoming = None
        self.outgoing = None
        self.lead_mode = None
        self.armed = None
        self.arm_readback = None
        self.preserve_paused_arm_on_stop = False
        self.short_midrange_dispatch = None
        self.resume_controls = {}
        self.signal_pair = None
        self.band_profile = None

    @staticmethod
    def band_meter(client):
        if getattr(client, 'supports_source_signal', False) is True:
            return 'source_signal_level'
        if getattr(client, 'supports_pre_fader_signal', False) is True:
            return 'pre_fader_signal_level'
        return None

    @staticmethod
    def lead_controls(client):
        # Older raw transports had stems before an explicit capability flag.
        supported = getattr(client, 'supports_stems', None)
        if supported is None:
            supported = not callable(getattr(type(client), 'read', None))
        return LEAD_CONTROLS if supported is True else ()

    def read(self, client, deck):
        return {name:value(self.read_field(client, 'control', deck, name)) for name in CONTROLS+self.lead_controls(client)}

    def stems_ready(self, client, deck):
        # Readiness is for the current playhead, not the whole recording.
        return (bool(self.lead_controls(client))
                and as_bool(self.read_field(client, 'stem_quality', deck)) and
                as_bool(self.read_field(client, 'stems_ready', deck)))

    def preflight(self, client):
        if not as_bool(self.read_field(client, 'internal_mixer')):
            raise BridgeError('EQ mixing needs internal mixer mode.')
        if as_bool(self.read_field(client, 'eq_bypassed')) or as_bool(self.read_field(client, 'mixer_bypassed')):
            raise BridgeError('EQ/mixer processing is bypassed. Restore internal processing before EQ mixing.')
        for deck in (1,2):
            if as_bool(self.read_field(client, 'playing', deck)):
                raise BridgeError('Pause both decks before initializing EQ mixing.')
            controls = self.read(client,deck)
            blocked = {name:position for name,position in controls.items()
                       if (position < .1 if name == 'level' else abs(position-.5) > .025)}
            if blocked:
                raise BridgeError('Restore both decks’ frequency EQ and vocal/instrument stems to neutral, '
                                  'and raise their channel faders before mixing. '
                                  f'Deck {deck_rotation.letter(deck)} readback shows {mixer_control_readback(blocked)}.')
            self.baselines[deck] = controls

    def initialize_opening(self,client):
        """An explicit Start music hands paused channels to the automatic mixer.

        Keep the outgoing channel's usable level and the master output setting.
        Reset frequency EQ/stems/filter, and give the cued channel the same level
        behind the already-confirmed closed crossfader. Never normalize live audio.
        """
        if not as_bool(self.read_field(client, 'internal_mixer')) or as_bool(self.read_field(client, 'eq_bypassed')) or as_bool(self.read_field(client, 'mixer_bypassed')):
            raise BridgeError('Internal mixer processing is required before starting music.')
        if value(self.read_field(client, 'crossfader'))>.02:
            raise BridgeError('The opening crossfader was not confirmed. Playback remains stopped.')
        level=self.read(client,1)['level'];level=level if level>=.1 else .5
        for deck in (1,2):
            if any(as_bool(self.read_field(client, 'playing', d)) for d in (1,2)):
                raise BridgeError('A deck started manually. Opening mixer setup stopped.')
            self.set_controls(client,deck,{**{k:.5 for k in CONTROLS[:3]+self.lead_controls(client)},'level':level})
            self.execute(client, Action('set_control', deck, ('filter', .5)))
            if abs(value(self.read_field(client, 'control', deck, 'filter'))-.5)>.025:
                raise BridgeError('The opening filter was not confirmed. Playback remains stopped.')
        self.preflight(client)

    def adopt(self, client, deck, level, audible):
        """Bring a deck the set has not used yet under the automatic mixer.

        On a four-deck layout C and D start outside the opening preflight, and
        may have been left with the fader down by track preparation. The deck
        must be paused and closed off by the crossfader, so nothing here can be
        heard: it gets neutral EQ, stems and filter, and the playing level.
        """
        cross=value(self.read_field(client, 'crossfader'))
        if as_bool(self.read_field(client, 'playing', deck)) or abs(cross-deck_rotation.crossfader_end(audible))>.02:
            raise BridgeError(f'Deck {deck_rotation.letter(deck)} is not confirmed silent; its mixer controls were not changed.')
        controls=self.set_controls(client,deck,{**{k:.5 for k in CONTROLS[:3]+self.lead_controls(client)},'level':level if level>=.1 else .5})
        self.execute(client, Action('set_control', deck, ('filter', .5)))
        if abs(value(self.read_field(client, 'control', deck, 'filter'))-.5)>.025:
            raise BridgeError(f'Deck {deck_rotation.letter(deck)} filter was not confirmed.')
        self.baselines[deck]=controls

    def resume_preflight(self, client, playing, baselines, adopt_playing=False, paused_current=False, decks=deck_rotation.TWO):
        """Resume an owned set without changing the audible channel.

        Keep the original neutral baselines for future silent-deck resets.
        An explicit handback may accept the playing channel's current controls
        as the start of this fade, never as the next track's neutral baseline.
        Only the confirmed silent, paused deck is restored here.
        """
        if playing not in decks or not isinstance(baselines,dict):
            raise BridgeError('The original mixer baselines are unavailable. Prepare a new stopped set.')
        if not as_bool(self.read_field(client, 'internal_mixer')) or as_bool(self.read_field(client, 'eq_bypassed')) or as_bool(self.read_field(client, 'mixer_bypassed')):
            raise BridgeError('Internal mixer processing is required to resume.')
        checked={}
        paused=deck_rotation.following(playing,decks)
        for deck in decks:
            saved=baselines.get(deck,baselines.get(str(deck)))
            # The opening pair always has baselines; C and D only once used.
            if saved is None and deck not in (1,2,playing):continue
            saved=saved or {}
            checked[deck]={name:value(saved.get(name)) for name in CONTROLS+self.lead_controls(client)}
            if any(abs(checked[deck][k]-.5)>.025 for k in CONTROLS[:3]+self.lead_controls(client)) or checked[deck]['level']<.1:
                raise BridgeError('The original neutral mixer baseline is invalid.')
        actual=self.read(client,playing)
        if adopt_playing and actual['level'] < .1:
            raise BridgeError('The playing channel fader is down. Raise it before handing the mix back.')
        if not adopt_playing and any(abs(actual[k]-v)>.03 for k,v in checked[playing].items()):
            raise BridgeError('The playing mixer controls changed. Restore them before resuming Copilot.')
        cross=value(self.read_field(client, 'crossfader'))
        if abs(cross-deck_rotation.crossfader_end(playing))>.02:
            raise BridgeError('The incoming channel is not confirmed silent.')
        if any(as_bool(self.read_field(client, 'playing', deck)) for deck in decks if deck not in (playing,paused)):
            raise BridgeError('Another deck is playing. Resume is held.')
        if as_bool(self.read_field(client, 'playing', playing)) == paused_current or as_bool(self.read_field(client, 'playing', paused)):
            raise BridgeError('The playing pair changed during resume checks.')
        self.baselines=checked
        self.resume_controls={playing:actual} if adopt_playing else {}
        if paused in checked:self.reset_paused(client,paused)
        else:self.adopt(client,paused,checked[playing]['level'],playing)

    def set_controls(self, client, deck, controls):
        self.execute(client, *(Action('set_control', deck, (name, amount)) for name, amount in controls.items()))
        actual=self.read(client,deck)
        if any(abs(actual[k]-v)>.025 for k,v in controls.items()):
            raise BridgeError('Mixer setting was not confirmed; it was not replayed.')
        return actual

    def arm(self, client, outgoing, incoming, recipe, *, guarded_short=False):
        self.arm_readback = None
        self.short_midrange_dispatch = None
        if as_bool(self.read_field(client, 'playing', incoming)):
            raise BridgeError('Incoming deck started manually; EQ was not changed.')
        self.outgoing,self.incoming,self.recipe = outgoing,incoming,recipe
        self.done = set()
        self.signal_pair = None
        if outgoing not in self.baselines:
            raise BridgeError('The playing deck has no mixer baseline. Prepare a new stopped set.')
        if incoming not in self.baselines:self.adopt(client,incoming,self.baselines[outgoing]['level'],outgoing)
        controls = self.read(client,outgoing)
        expected=self.resume_controls.get(outgoing,self.baselines[outgoing])
        if any(abs(controls[k]-expected[k])>.03 for k in CONTROLS+self.lead_controls(client)):
            raise MixerControlChanged('Playing deck mixer controls changed.')
        incoming_controls=self.read(client,incoming)
        if any(abs(incoming_controls[k]-.5)>.025 for k in self.lead_controls(client)):
            raise BridgeError('Incoming vocal/instrument controls changed; restore them before preparing a mix.')
        band_meter = self.band_meter(client)
        self.band_profile = band_profile_for_recipe(recipe) if band_meter else None
        # Prepared stem controls alone do not verify an audible overlap. The
        # short guarded path checks both routed decks before releasing the mix.
        stems = not guarded_short and all(self.stems_ready(client, deck) for deck in (outgoing,incoming))
        self.lead_mode = 'stems' if stems else 'frequency-eq'
        if guarded_short:
            note = 'Short rolling handoff uses frequency EQ with routed overlap checks.'
        elif stems:
            note = 'Native vocal and instrument handoff; phrase boundaries remain unverified.'
        else:
            note = 'High-quality stems not ready; midrange EQ reduces overlap but cannot isolate vocals.'
        # Record the actual control path in the reusable session evidence.
        recipe.update(leadPolicy=LEAD_POLICY,tonalOverlap=False,leadControl=self.lead_mode,leadControlNote=note)
        if 'bandProfile' in recipe:
            recipe['bandProfileStatus'] = 'armed' if self.band_profile else 'fixed-fallback'
        entry_level = recipe['entryLevel']
        entry_high = .5
        if self.band_profile:
            entry_level = self.band_profile['channel']['entryLevel']
            entry_high = self.band_profile['high']['entryLevel']
        settings={'eq_low_freq':0, 'eq_mid_freq':.5 if self.lead_mode=='stems' else 0,
                  'eq_high_freq':entry_high, 'level':self.baselines[incoming]['level']*entry_level}
        if self.lead_mode=='stems':settings.update(dict.fromkeys(LEAD_CONTROLS,0))
        actual=self.set_controls(client,incoming,settings)
        self.armed={outgoing:controls,incoming:actual}
        self.arm_readback=(incoming_controls,settings)
        self.resume_controls.pop(outgoing,None)
        return actual

    def restrict_band_profile(self, client, *, window, incoming_cue, incoming_beat, looping=False):
        """Fall back while the incoming channel is still silent if the cued window moved."""
        profile = self.band_profile
        if profile is None:
            return None
        binding = profile['binding']
        if (not looping and self.band_meter(client) and window['fadeBeats'] == self.recipe['fadeBeats']
                and (window.get('candidateId'), (incoming_cue or {}).get('id'))
                == (binding['outCueId'], binding['inCueId'])
                and abs(window['mixAtBeat'] - binding['outBeat']) <= .15
                and abs(incoming_beat - binding['inBeat']) <= .15):
            return self.band_meter(client)
        self.validate_armed(client)
        if (as_bool(self.read_field(client, 'playing', self.incoming))
                or abs(value(self.read_field(client, 'crossfader')) - deck_rotation.crossfader_end(self.outgoing)) > .02):
            raise MixerControlChanged('The measured overlap moved after the incoming channel left its silent preparation state.')
        settings = {'eq_high_freq': .5, 'level': self.baselines[self.incoming]['level'] * self.recipe['entryLevel']}
        self.armed[self.incoming] = self.set_controls(client, self.incoming, settings)
        if self.arm_readback is not None:
            before, written = self.arm_readback
            self.arm_readback = before, {**written, **settings}
        self.band_profile = None
        self.recipe['bandProfileStatus'] = 'fixed-fallback'
        return None

    def fallback_from_unready_stems(self, client):
        if self.lead_mode!='stems' or all(self.stems_ready(client,d) for d in (self.outgoing,self.incoming)):
            return False
        if (as_bool(self.read_field(client, 'playing', self.incoming))
                or abs(value(self.read_field(client, 'crossfader'))-deck_rotation.crossfader_end(self.outgoing))>.02):
            raise MixerControlChanged('The incoming channel is no longer silent. No transition was started.')
        self.validate_armed(client,check_stems=False)
        settings = {'eq_mid_freq':0,**dict.fromkeys(LEAD_CONTROLS,.5)}
        self.armed[self.incoming]=self.set_controls(client,self.incoming,settings)
        if self.arm_readback is not None:
            before,written = self.arm_readback
            self.arm_readback=(before,{**written,**settings})
        self.lead_mode='frequency-eq'
        self.recipe.update(leadControl=self.lead_mode,
            leadControlNote='Stems lost readiness before the mix; midrange EQ reduces overlap but cannot isolate vocals.')
        return True

    def validate_armed(self, client, *, check_stems=True):
        # Called before Mix, not after an incoming deck has become audible.
        if check_stems and self.lead_mode=='stems' and not all(self.stems_ready(client,d) for d in (self.outgoing,self.incoming)):
            raise BridgeError('High-quality stems are no longer ready. No transition was started.')
        for deck,target in self.armed.items():
            actual=self.read(client,deck)
            if any(abs(actual[k]-v)>.03 for k,v in target.items()):
                raise MixerControlChanged('Armed mixer controls changed. No transition was started.')

    def targets(self):
        """Declared controls this mixer will move, for display only."""
        if self.incoming is None or self.outgoing is None:return None
        return {str(self.incoming): {'fader':self.baselines[self.incoming]['level'], 'low':.5},
                str(self.outgoing): {'low':0}}

    def ramp(self, client, name, deck, control, start, end, beats):
        # Each bounded native ramp has a unique owned name and is cancellable.
        # An incoming loop resets its playhead. Schedule its mixer automation
        # from the continuous outgoing clock during this measured handoff.
        looping = (self.recipe.get('bassSwap') or {}).get('basis') == LOOP_BASS_SWAP
        clock = self.outgoing if looping and deck == self.incoming else deck
        self.ramps[name]=clock
        self.execute(client, Action('ramp', clock, (f'hyphy_engine_{name}', control, deck, start, end, beats)))
        if (name=='in_mid' and control=='eq_mid_freq' and deck==clock==self.incoming
                and self.recipe.get('fadeBeats')==SHORT_EQ_FADE_BEATS):
            self.short_midrange_dispatch = time.monotonic(),beats

    def begin(self, client):
        self.arm_readback = None
        if self.band_profile:
            return
        level=self.baselines[self.incoming]['level']
        beats=self.recipe['fadeBeats']
        self.ramp(client,'in_level',self.incoming,'level',level*self.recipe['entryLevel'],level,beats//2)

    def unstarted_arm_readback(self, client, recipe):
        if self.recipe is not recipe or self.arm_readback is None or self.ramps or self.done:
            return {}
        actual = self.read(client,self.incoming)
        expected = self.armed[self.incoming]
        before,written = self.arm_readback
        if any(name not in actual or abs(actual[name]-position)>.001
               for settings in (expected,written) for name,position in settings.items()):
            return {}
        return {name:{'before':before[name],'observed':actual[name]} for name in written
                if abs(actual[name]-before[name])>.001}

    @staticmethod
    def signal_observation(incoming, outgoing):
        """Separate level from paired-clock evidence without retaining raw state."""
        def checked(sample, name, low=None, high=None):
            raw = (sample or {}).get(name)
            return raw if (type(raw) in (int,float) and math.isfinite(raw)
                           and (low is None or low <= raw <= high)) else None

        level = checked(incoming,'level',0,1)
        ibpm,obpm = checked(incoming,'bpm',40,300),checked(outgoing,'bpm',40,300)
        iphase,ophase = checked(incoming,'phase',0,1),checked(outgoing,'phase',0,1)
        iclock,oclock = checked(incoming,'phaseClock'),checked(outgoing,'phaseClock')
        offset = iclock-oclock if iclock is not None and oclock is not None else None
        if offset is not None and not math.isfinite(offset):
            offset = None
        error = None
        if None not in (ibpm,obpm,iphase,ophase,offset) and abs(offset)<=.45:
            delta = ((ophase + offset * obpm / 60) - iphase) % 1
            error = min(delta,1-delta)
        paired = (incoming or {}).get('playing') is True and (outgoing or {}).get('playing') is True
        phase_ok = paired and error is not None and error<=.15 and abs(ibpm-obpm)<=SHORT_EQ_TEMPO_TOLERANCE_BPM
        status = ('meter-unavailable' if level is None else 'phase-unverified' if not phase_ok
                  else 'signal-quiet' if level<.01 else 'verified')
        return {'level':level,'incomingBpm':ibpm,'outgoingBpm':obpm,'playingPair':paired,
                'phaseReadOffsetSeconds':offset,'phaseErrorBeats':error,'status':status}

    @classmethod
    def signal_proof(cls, incoming, outgoing):
        """Return the incoming signal and phase error from one paired observation."""
        observed = cls.signal_observation(incoming,outgoing)
        if observed['status']=='verified':
            return {name:observed[name] for name in ('level','phaseErrorBeats')}
        return None

    @classmethod
    def band_signal_observation(cls, incoming, outgoing):
        """Retain bar and meter results separately during a measured blend."""
        observed = cls.signal_observation(incoming, outgoing)
        if observed['status'] not in ('verified', 'signal-quiet'):
            return observed
        offset = (incoming['phaseClock'] - outgoing['phaseClock']) * outgoing['bpm'] / 60
        phases = (outgoing.get('barPhase'), incoming.get('barPhase'))
        if all(type(phase) in (int, float) and math.isfinite(phase) for phase in phases):
            delta = (4 * (phases[0] - phases[1]) + offset) % 4
        else:
            beats = (outgoing.get('beatPosition'), incoming.get('beatPosition'))
            if not all(type(beat) in (int, float) and math.isfinite(beat) for beat in beats):
                return {**observed, 'status':'bar-unverified'}
            delta = (beats[0] - beats[1] + offset) % 4
        error = min(delta, 4-delta)
        return {**observed, 'barErrorBeats':error,
                'status':observed['status'] if error <= .20 else 'bar-unverified'}

    @classmethod
    def band_signal_proof(cls, incoming, outgoing):
        observed = cls.band_signal_observation(incoming, outgoing)
        if observed['status'] != 'verified':
            return None
        return {key:observed[key] for key in ('level', 'phaseErrorBeats', 'barErrorBeats')}

    def confirm_incoming(self, incoming, outgoing, *, expected_ids=None):
        """Keep the crossfader closed until the synchronized incoming source is proven."""
        pair = (outgoing.get('id'), incoming.get('id')) if incoming and outgoing else ()
        proof = self.signal_proof(incoming, outgoing)
        if (not proof or not all(pair) or len(pair) != 2 or pair[0] == pair[1]
                or (expected_ids is not None and pair != expected_ids)):
            raise MixerControlChanged('Incoming signal and synchronized phase could not be confirmed. The crossfader stays on the outgoing track.')
        self.signal_pair = pair
        return proof

    def tick(self, client, beats, *, incoming_state=None, outgoing_state=None, step_guard=None, routed_input=False):
        # Never compress missed steps into an uncontrolled burst.
        length=self.recipe['fadeBeats']
        # Leave the early overlap available for stream recovery. The short
        # guarded treble ramp can settle during the two-beat final crossfade.
        high_at = length*5/8 if length==SHORT_EQ_FADE_BEATS else length*3/4
        high_beats = 1 if length == SHORT_EQ_FADE_BEATS and step_guard is not None else length//4
        swap = self.recipe.get('bassSwap')
        measured = valid_swap(swap, length)
        out_at, in_at, ramp_beats = ((swap['outBeat'], swap['inBeat'], swap['rampBeats'])
                                     if measured else (length/4, length*3/8, length//8))
        profile = self.band_profile
        out_lead, in_lead = length/4, length/2
        out_lead_beats, in_lead_beats = length//4, length//8
        if profile:
            mid, high, channel = (profile[part] for part in ('mid', 'high', 'channel'))
            out_lead, in_lead = mid['outBeat'], mid['inBeat']
            out_lead_beats, in_lead_beats = mid['outRampBeats'], mid['inRampBeats']
            high_at, high_beats = high['outBeat'], high['outRampBeats']
        steps=[(out_at,'out_low'),(out_lead,'out_lead'),(in_at,'in_low'),
               (in_lead,'in_lead'),(high_at,'out_high')]
        if profile:
            steps.extend(((high['inBeat'], 'in_high'), (channel['openBeat'], 'in_level')))
            steps.sort()
            ramp_spans = {'in_high': high['inRampBeats'], 'out_high': high_beats,
                          'out_lead': out_lead_beats, 'in_lead': in_lead_beats,
                          'in_level': channel['rampBeats'], 'out_low': ramp_beats, 'in_low': ramp_beats}
        proof = None
        source_guarded = measured or profile is not None
        if (source_guarded and self.signal_pair and incoming_state and outgoing_state
                and (outgoing_state.get('id'), incoming_state.get('id')) == self.signal_pair):
            proof = (self.band_signal_proof if profile else self.signal_proof)(incoming_state, outgoing_state)
        # Incoming bass depends on the *observed completion* of outgoing bass.
        # Native short ramps can settle after their nominal one-beat duration.
        # Allow a bounded extra window for that dependency, still leaving time
        # to finish the incoming ramp before the crossfade endpoint. Check all
        # missed deadlines before dispatching any new control in this tick.
        def step_end(at, name):
            end = at + (min(4,length/4) if name in ('in_low','in_lead') else min(4,length/8))
            if profile:
                end = min(end, length - ramp_spans[name] - .5)
            return end

        for at,name in steps:
            slack=step_end(at,name)-at
            if beats>=at and name not in self.done and beats-at>slack:
                if profile and name.startswith('out_') and not routed_input:
                    raise MixerControlChanged('Routed incoming playback was not confirmed before the measured EQ window closed.')
                if source_guarded and proof is None:
                    raise MixerControlChanged('Incoming signal or phase could not be reconfirmed in the EQ window.')
                raise BridgeError('EQ timing window was missed. Future automation stopped; take over the mix.')
        for at,name in steps:
            if beats < at or name in self.done or (source_guarded and proof is None):
                continue
            if profile and name.startswith('out_') and not routed_input:
                continue

            def ramp(ramp_name, deck, control, start, end, duration):
                if step_guard is None:
                    self.ramp(client,ramp_name,deck,control,start,end,duration)
                else:
                    with step_guard(name,step_end(at,name)):
                        self.ramp(client,ramp_name,deck,control,start,end,duration)

            if name=='out_low':
                before_low = self.armed[self.outgoing]['eq_low_freq']
                if source_guarded and abs(value(self.read_field(client, 'control', self.outgoing, 'eq_low_freq')) - before_low) > .03:
                    raise MixerControlChanged('Outgoing bass control changed before the measured transfer.')
                ramp(name,self.outgoing,'eq_low_freq',before_low,0,ramp_beats)
            elif name=='out_lead':
                leads = LEAD_CONTROLS if self.lead_mode == 'stems' else ('eq_mid_freq',)
                labels = ('out_vocal', 'out_instru') if self.lead_mode == 'stems' else ('out_mid',)
                if profile:
                    if self.lead_mode == 'stems' and not all(self.stems_ready(client,d) for d in (self.outgoing,self.incoming)):
                        raise BridgeError('High-quality stems lost readiness before the measured lead handoff.')
                    self.require_profile_controls(client, self.outgoing, leads)
                for control, label in zip(leads, labels):
                    ramp(label, self.outgoing, control, self.armed[self.outgoing][control], 0, out_lead_beats)
            elif name=='in_low':
                if measured and swap['basis'] == LOOP_BASS_SWAP and not incoming_state.get('loopLanded'):
                    continue
                # Do not bring a second bassline in until the first is down.
                if value(self.read_field(client, 'control', self.outgoing, 'eq_low_freq'))>.03:
                    continue
                if source_guarded and value(self.read_field(client, 'control', self.incoming, 'eq_low_freq')) > .03:
                    raise MixerControlChanged('Incoming bass control changed before the measured transfer.')
                ramp(name,self.incoming,'eq_low_freq',0,.5,ramp_beats)
            elif name=='in_lead':
                leads=LEAD_CONTROLS if self.lead_mode=='stems' else ('eq_mid_freq',)
                # Never restore the new lead just because the clock says so.
                if any(value(self.read_field(client, 'control', self.outgoing, control))>.03 for control in leads):
                    continue
                if any(value(self.read_field(client, 'control', self.incoming, control))>.03 for control in leads):
                    raise BridgeError('Incoming lead controls changed during the handoff. Automation stopped.')
                if self.lead_mode=='stems':
                    if not all(self.stems_ready(client,d) for d in (self.outgoing,self.incoming)):
                        raise BridgeError('High-quality stems lost readiness during the handoff. Take over the mix.')
                    for stem in ('Vocal','Instru'):
                        ramp('in_'+stem.lower(),self.incoming,'stem '+stem,0,.5,in_lead_beats)
                else:
                    ramp('in_mid',self.incoming,'eq_mid_freq',0,.5,in_lead_beats)
            elif name=='in_high':
                self.require_profile_controls(client, self.incoming, ('eq_high_freq',))
                ramp(name, self.incoming, 'eq_high_freq', self.armed[self.incoming]['eq_high_freq'], .5,
                     high['inRampBeats'])
            elif name=='in_level':
                self.require_profile_controls(client, self.incoming, ('level',))
                ramp(name, self.incoming, 'level', self.armed[self.incoming]['level'],
                     self.baselines[self.incoming]['level'], channel['rampBeats'])
            elif name=='out_high':
                before = self.armed[self.outgoing]['eq_high_freq']
                if profile:
                    self.require_profile_controls(client, self.outgoing, ('eq_high_freq',))
                    if abs(value(self.read_field(client, 'control', self.incoming, 'eq_high_freq')) - .5) > .03:
                        continue
                ramp(name,self.outgoing,'eq_high_freq',before,min(BAND_OUTGOING_HIGH, before) if profile else .2,high_beats)
            self.done.add(name)
        high_phase = high_at if profile else length*3/4
        phase = ('Introducing rhythm' if beats<out_at else 'Clearing outgoing bass and lead' if beats<in_at else
                 'Bringing in incoming bass' if beats<in_lead else 'Handing over the lead' if beats<high_phase else 'Clearing the outgoing track')
        sampled_at = time.time()
        controls = {'outgoing':self.read(client,self.outgoing), 'incoming':self.read(client,self.incoming)}
        return {'technique':self.recipe['label'], 'phase':phase, 'beat':beats,
                'sampledAt':sampled_at,
                **({'readCompletedAt':time.time()} if step_guard is not None else {}),
                'leadControl':self.lead_mode,'leadControlNote':self.recipe['leadControlNote'],
                'outgoingDeck':self.outgoing, 'incomingDeck':self.incoming,
                **({'bassSwap':swap, 'incomingSignalProof':proof} if measured else {}),
                **({'bandProfile': profile, 'incomingSignalProof': proof} if profile else {}),
                **controls}

    def require_profile_controls(self, client, deck, names):
        expected = self.armed[deck]
        if any(abs(value(self.read_field(client, 'control', deck, name)) - expected[name]) > .03 for name in names):
            raise MixerControlChanged('A measured response control changed during the handoff. No ramp was sent.')

    def short_fade_ready(self, controls, *, before_treble=False):
        steps = {'out_low','out_lead','in_low','in_lead'}
        if not before_treble:
            steps.add('out_high')
        if not steps.issubset(self.done):
            return False
        outgoing,incoming = controls['outgoing'],controls['incoming']
        return (outgoing['eq_low_freq'] <= .03 and outgoing['eq_mid_freq'] <= .03
                and abs(incoming['eq_low_freq']-.5) <= .03 and abs(incoming['eq_mid_freq']-.5) <= .03
                and abs(incoming['eq_high_freq']-.5) <= .03
                and abs(incoming['level']-self.baselines[self.incoming]['level']) <= .03)

    def verify_short_fade_controls(self, client, *, before_treble=False, readback=None):
        outgoing = {control:value(self.read_field(client,'control',self.outgoing,control))
                    for control in ('eq_low_freq','eq_mid_freq')}
        incoming = {control:value(self.read_field(client,'control',self.incoming,control)) for control in CONTROLS}
        if before_treble:
            outgoing['eq_high_freq'] = value(self.read_field(client,'control',self.outgoing,'eq_high_freq'))
        if readback is not None:
            readback.update(outgoing=outgoing,incoming=incoming)
        if before_treble and abs(outgoing['eq_high_freq']-self.armed[self.outgoing]['eq_high_freq'])>.025:
            raise ShortEQControlUnverified('The outgoing treble was not confirmed before the short EQ recheck.')
        if not self.short_fade_ready({'incoming':incoming,'outgoing':outgoing},before_treble=before_treble):
            if before_treble:
                raise ShortEQControlUnverified('The planned EQ or channel level was not confirmed before the short EQ recheck.')
            raise MixerControlChanged('EQ or level changed before the final short crossfade.')

    def verify_handoff(self, client):
        required = {'out_lead','in_lead','in_low'}
        if self.band_profile:
            required.update(('in_high', 'out_high', 'in_level'))
        if not required.issubset(self.done):
            raise BridgeError('Bass/lead handoff was not confirmed. Inspect the mixer before continuing.')
        actual=self.read(client,self.incoming)
        target={**self.baselines[self.incoming], 'eq_low_freq':.5,'eq_mid_freq':.5,'eq_high_freq':.5}
        if any(abs(actual[k]-v)>.03 for k,v in target.items()):
            raise BridgeError('Incoming EQ/level endpoint was not confirmed. Inspect the mixer before continuing.')
        if self.band_profile:
            if not self.band_outgoing_settled(self.read(client,self.outgoing)):
                raise BridgeError('The outgoing EQ changed before release. Inspect the mixer before continuing.')

    def band_outgoing_settled(self, outgoing):
        mids = LEAD_CONTROLS if self.lead_mode == 'stems' else ('eq_mid_freq',)
        return (all(outgoing.get(name,1) <= .03 for name in ('eq_low_freq',*mids))
                and abs(outgoing['eq_high_freq']-min(BAND_OUTGOING_HIGH,self.armed[self.outgoing]['eq_high_freq']))<=.03)

    def band_fade_ready(self, controls):
        """Check held-overlap readback before dispatching the two-beat release."""
        return ({'in_high','out_high','out_lead','in_lead','in_low','in_level'}.issubset(self.done)
                and all(abs(controls['incoming'][name]-target)<=.03 for name,target in self.baselines[self.incoming].items())
                and self.band_outgoing_settled(controls['outgoing']))

    def reset_paused(self, client, deck):
        if as_bool(self.read_field(client, 'playing', deck)):
            raise BridgeError('Deck is still playing; its EQ was not reset.')
        self.set_controls(client,deck,self.baselines[deck])
        if deck == self.incoming:
            self.arm_readback = None

    def cancel_ramps(self, client):
        # Direct sends intentionally ignore the session cancel flag so takeover
        # can stop already-dispatched ramps. Leave live controls at their values.
        if self.ramps:
            execute_playback(client, *(Action('cancel_ramp', deck, (f'hyphy_engine_{name}',))
                                       for name, deck in sorted(self.ramps.items())))
            self.ramps.clear()
