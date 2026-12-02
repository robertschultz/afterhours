"""One-use evidence for silent cleanup after a held native bass transfer."""

from dataclasses import dataclass
import math
import time

from hyphy_engine import deck_rotation
from hyphy_engine.catalog import recording_digest
from hyphy_engine.playback import PlaybackError, Reading, as_bool, read_playback
from hyphy_engine.vdj_mixing import valid_swap


BANDS = ('eq_low_freq', 'eq_mid_freq')
RAMP_BEATS = (1, 2)
MAX_CAPTURE_AGE = .5
WITNESS_AGE = 300
MATCH_TOLERANCE = .001
VIRTUALDJ_EQ_RAMP_STEP = 1/64


@dataclass(frozen=True)
class HeldEQ:
    owner: tuple
    pair: tuple
    ids: tuple
    deck_count: int
    hold: float
    controls: tuple
    captured_at: float


def owner(session):
    return session.state['id'], session.state.get('startedAt'), session._transport_generation


def unconfirmed(message):
    return PlaybackError(f'{message} No mixer cleanup was repeated.')


def native_value(client, field, deck=None, argument=None):
    value = read_playback(client, Reading(field, deck, argument))
    if type(value) not in (float, int) or not math.isfinite(value):
        raise PlaybackError('The native mixer readback is unavailable.')
    return value


def quantized_eq_step(position):
    return round(position/VIRTUALDJ_EQ_RAMP_STEP)*VIRTUALDJ_EQ_RAMP_STEP


def capture_context(session, exc):
    """Identify the exact outgoing ramps and untouched incoming arm before cancellation."""
    proof = exc.proof
    handoff, mixer = session.handoff, session.mixer
    stage = getattr(handoff, 'short_fade', None)
    arm = getattr(mixer,'_held_eq_arm',None)
    if (not session.native_analysis or not stage or mixer is None or stage['phase'] != 'overlap'
            or proof.get('step') != 'in_low' or proof.get('status') != 'signal-quiet'
            or mixer.lead_mode != 'frequency-eq' or mixer.done != {'out_low','out_lead'}
            or valid_swap(mixer.recipe.get('bassSwap'),8) or arm is None):
        return None
    with session.lock:
        state = session.state
        active = state.get('activeHandoff') or {}
        control = state['copilot']
        pair = session.pair_decks
        if (session.cancel.is_set() or not state['active'] or state['phase'] != 'mixing'
                or control['mode'] != 'leading' or control.get('held')
                or (control.get('command') or {}).get('status') == 'pending'
                or pair != (mixer.outgoing,mixer.incoming) or pair != arm[0] or active.get('status') != 'held'
                or any(mixer.ramps.get(name)!=pair[0] for name in ('out_low','out_mid'))):
            return None
        outgoing,_ = pair
        now_playing = state['order'][state['index']:state['index']+2]
        ids = tuple(track['id'] for track in now_playing)
        sample = state.get('transitionControl') or {}
        sampled_at = sample.get('readCompletedAt')
        if (ids!=(active.get('from'),active.get('to'))
                or any(not recording_digest(tid,namespace='virtualdj') for tid in ids)
                or (sample.get('outgoingDeck'),sample.get('incomingDeck'))!=pair
                or type(sampled_at) not in (float,int) or not 0<=time.time()-sampled_at<=MAX_CAPTURE_AGE):
            return None
        return (owner(session),pair,ids,stage['hold'],proof['outgoingBpm'],sampled_at,
                tuple(sample['outgoing'][band] for band in BANDS),
                tuple(mixer.armed[outgoing][band] for band in BANDS),
                arm[1],arm[2])


def capture(session, client, context, *, ramp_cancelled_at):
    """Observe stable owned values after cancellation, without issuing a mixer write."""
    scope,pair,ids,hold,bpm,sampled_at,last,original,prior_incoming,armed = context
    # Project the last confirmed step to the cancel dispatch. Later native
    # readbacks can only prove that this frozen value is still present.
    age = ramp_cancelled_at-sampled_at
    if (not 0<=age<=MAX_CAPTURE_AGE or not callable(getattr(client,'guarded_paused_eq_restore',None))):
        return None
    cutoff = time.monotonic()+.35
    deadline = getattr(client,'native_deadline',None)
    if not callable(deadline):
        return None

    def observe():
        count = native_value(client,'deck_count')
        if (count not in (2,4) or max(pair)>count
                or tuple(as_bool(read_playback(client,Reading('playing',deck))) for deck in range(1,int(count)+1))
                != tuple(deck in pair for deck in range(1,int(count)+1))
                or not all(read_playback(client,Reading('recording_id',deck))==tid for deck,tid in zip(pair,ids,strict=True))
                or abs(native_value(client,'crossfader')-hold)>MATCH_TOLERANCE):
            return None
        values = tuple(native_value(client,'control',deck,band) for deck in pair for band in BANDS)
        return int(count),values

    with deadline(cutoff):
        first = observe()
        if first is None:
            return None
        count,values = first
        # The supported native ramp produces quantized EQ reads. Require the
        # exact projected step and refuse intermediate settings off that step.
        if any(abs(value-quantized_eq_step(value))>MATCH_TOLERANCE for value in last):
            return None
        projected = tuple(max(0,prior-age*start*bpm/(60*beats))
                          for prior,start,beats in zip(last,original,RAMP_BEATS,strict=True))
        if (any(not 0<=value<=1 or abs(value-quantized_eq_step(target))>MATCH_TOLERANCE
                for value,target in zip(values[:2],projected,strict=True))
                or any(abs(value-target)>MATCH_TOLERANCE for value,target in zip(values[2:],armed,strict=True))):
            return None
        session.sleep(.035)
        second = observe()
    if second != first or time.monotonic()>=cutoff:
        return None
    controls = tuple((deck,band,value,target)
                     for deck,band,value,target in zip((pair[0],pair[0],pair[1],pair[1]),BANDS*2,values,
                                                        original+prior_incoming,strict=True)
                     if abs(value-target)>MATCH_TOLERANCE)
    with session.lock:
        if controls and owner(session)==scope and not session.cancel.is_set():
            return HeldEQ(scope,pair,ids,count,hold,controls,time.monotonic())
    return None


def eligible(session, *, stopping=False):
    witness = session._held_eq
    scope = owner(session)
    return (witness if witness is not None and 0<=time.monotonic()-witness.captured_at<=WITNESS_AGE
            and (scope[0],scope[1],scope[2]-int(stopping))==witness.owner else None)


def restore(session, client, *, stopping=False):
    with session.lock:
        witness = eligible(session,stopping=stopping)
        if witness is None:
            return False
        scope = owner(session)
        # Consume once, including a rejected or uncertain physical dispatch.
        session._held_eq = None
    guarded = getattr(client,'guarded_paused_eq_restore',None)
    if not callable(guarded):
        return False

    def dispatch(command):
        with session.lock:
            state = session.state
            if (owner(session)!=scope or (stopping and (not session.stop_audio or state['phase']!='stopped'))
                    or (not stopping and state['active'])):
                raise unconfirmed('The held mixer owner changed.')
            return client.send(command)

    changed = guarded(witness.pair,witness.ids,witness.deck_count,hold=witness.hold,controls=witness.controls,
                      dispatch=dispatch)
    if changed:
        session.event('Restored the previous mix’s frequency EQ on the paused decks.','mixer-cleanup')
    return changed
