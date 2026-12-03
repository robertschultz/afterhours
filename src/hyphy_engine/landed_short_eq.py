"""Evidence for restoring two owned, fully landed cuts after a short handoff."""

from dataclasses import dataclass
import time

from hyphy_engine import deck_rotation
from hyphy_engine.catalog import recording_digest
from hyphy_engine.playback import Reading, read_playback
from hyphy_engine.vdj_mixing import SHORT_EQ_FADE_BEATS


BANDS = ('eq_low_freq','eq_mid_freq')
MAX_SAMPLE_SECONDS = .5
OWNERSHIP_SECONDS = 300


@dataclass(frozen=True)
class LandedCuts:
    pair: tuple
    ids: tuple
    count: int
    fader: float
    positions: tuple
    sampled_from: float
    sampled_to: float


def landed_context(session):
    """Select the before-treble failure with two acknowledged, exact zero cuts."""
    mixer, handoff = session.mixer, session.handoff
    stage = getattr(handoff,'short_fade',None)
    active = session.state.get('activeHandoff') or {}
    retry = (stage or {}).get('outgoingTrebleSignalRetry') or {}
    first = retry.get('first') or {}
    controls = (retry.get('controlReadback') or {}).get('outgoing') or {}
    if (not session.native_analysis or not mixer or not stage or stage.get('phase')!='overlap'
            or handoff.short_fade_final_attempted or handoff.play_confirmed_at is None or handoff.loop
            or mixer.lead_mode!='frequency-eq' or mixer.recipe.get('fadeBeats')!=SHORT_EQ_FADE_BEATS
            or active.get('status')!='held' or active.get('shortFade',{}).get('outgoingTrebleSignalRetry') is not retry
            or first.get('step')!='out_high' or first.get('status')!='signal-quiet'
            or not retry.get('controlReadbackWithinWindow')
            or any(not exact_number(controls.get(band),0) for band in BANDS)
            or mixer.done!={'out_low','out_lead','in_low','in_lead'}):
        return None
    pair = (mixer.outgoing,mixer.incoming)
    ids = (active.get('from'),active.get('to'))
    if (pair!=session.pair_decks or pair not in ((1,2),(2,1))
            or ids!=tuple(row['id'] for row in session.state['order'][session.state['index']:session.state['index']+2])
            or any(not recording_digest(tid,namespace='virtualdj') for tid in ids)
            or any(mixer.ramps.get(name)!=pair[0] for name in ('out_low','out_mid'))
            or any(not exact_number(mixer.armed.get(pair[0],{}).get(band),.5) for band in BANDS)):
        return None
    target = deck_rotation.crossfader_end(pair[0])
    fader = round(.4+.2*target,1)
    if not exact_number(stage.get('hold'),fader):
        return None
    return pair,ids,fader


def exact_number(value, expected):
    return type(value) in (int,float) and value==expected


def observe(client, context, *, paused, expected_count=None):
    """Observe only the original native pair and fixed controls, never write to them."""
    pair, ids, fader = context

    def read(field,deck=None,argument=None):
        return read_playback(client,Reading(field,deck,argument))

    start = time.monotonic()
    raw_count = read('deck_count')
    if (type(raw_count) not in (int,float) or raw_count not in (2,4)
            or expected_count is not None and raw_count!=expected_count):
        return None
    count = int(raw_count)
    routed = read('crossfader')
    if (tuple(read('playing',deck) for deck in range(1,count+1))
            != tuple(not paused and deck in pair for deck in range(1,count+1))
            # OSC's float32 representation of 40% or 60% differs from the
            # Python float. The actuator still compares the exact native %.
            or type(routed) not in (int,float) or not abs(routed-fader)<=1e-6
            or any(read('recording_id',deck)!=tid for deck,tid in zip(pair,ids,strict=True))
            or any(read('crossfader_side',deck,deck_rotation.side(deck)) not in (True,1) for deck in pair)
            or any(not exact_number(read('control',pair[0],band),0) for band in BANDS)):
        return None
    positions = tuple(read('position_ms',deck) for deck in pair)
    finish = time.monotonic()
    if (finish-start>MAX_SAMPLE_SECONDS
            or any(type(value) not in (int,float) or not -3_600_000<=value<=86_400_000 or int(value)!=value
                   for value in positions)):
        return None
    return LandedCuts(pair,ids,count,fader,positions,start,finish)


def paused_cuts(client, prior):
    current = observe(client,(prior.pair,prior.ids,prior.fader),paused=True,expected_count=prior.count)
    if current is None:
        return None
    age = current.sampled_to-prior.sampled_from
    if (not 0<=age<=OWNERSHIP_SECONDS or
            any(not 0<=after-before<=1000*(age+MAX_SAMPLE_SECONDS)
                for before,after in zip(prior.positions,current.positions,strict=True))):
        return None
    return current
