"""Choose a conservative bass handoff from verified arrangement measurements."""
import math
from statistics import median


MEASURED_BASS_SWAP = 'measured-bass-entry'
MEASURED_BASS_SUPPORT = 'measured-bass-support'
LOOP_BASS_SWAP = 'measured-loop-landing'


def _bar_values(bar):
    # The cue store keeps a compact triple. Measurement and benchmark callers
    # can also pass named fields from window statistics.
    if isinstance(bar, dict):
        return bar.get('rmsDb'), bar.get('bassDb'), bar.get('silentFraction')
    if isinstance(bar, (list, tuple)) and len(bar) == 3:
        return tuple(bar)
    return None, None, None


def _usable(bar):
    rms, bass, silence = _bar_values(bar)
    return (all(type(value) in (int, float) and math.isfinite(value) for value in (rms, bass, silence))
            and -42 <= rms <= 0 and -120 <= bass <= 0 and 0 <= silence <= .05)


def bass_transfer_gap(outgoing, incoming):
    """Compare the two bars on each side of a four-bar bass transfer."""
    left = (outgoing.get('bassBars') or {}).get('exit', ())[:2]
    right = (incoming.get('bassBars') or {}).get('entry', ())[2:4]
    if len(left) != 2 or len(right) != 2 or not all(map(_usable, (*left, *right))):
        return math.inf
    return abs(median(_bar_values(bar)[1] for bar in right) - median(_bar_values(bar)[1] for bar in left))


def arrangement_swap(outgoing_bars, incoming_bars, fade_beats):
    """Find a sustained, early bass entrance card for this exact transition.

    Both inputs start at the intended overlap and contain verified four-beat
    bar measurements. A single loud bar is insufficient. The outgoing bass
    has to carry through the last bar before the new bass enters. When the
    evidence does not distinguish a better moment, retain the stock blend.
    """
    if type(fade_beats) is not int or fade_beats not in (16, 32, 64, 128):
        return None
    ramp = fade_beats // 8
    first = max(1, math.ceil((ramp + 2) / 4))
    last = min(fade_beats * 5 // 32, len(outgoing_bars), len(incoming_bars) - 2)
    for index in range(first, last + 1):
        before, entrance, after = incoming_bars[index - 1:index + 2]
        out = outgoing_bars[index - 1]
        if not all(map(_usable, (before, entrance, after, out))):
            continue
        before_rms, before_bass, _ = _bar_values(before)
        rms, bass, _ = _bar_values(entrance)
        _, after_bass, _ = _bar_values(after)
        _, outgoing_bass, _ = _bar_values(out)
        # Treat this as an arrangement cue only when the low-end rise lasts
        # across a bar boundary and is distinct from a broadband level jump.
        rise = bass - before_bass
        if (rise < 4 or rise - (rms - before_rms) < 2 or after_bass < bass - 3
                or bass < -38 or outgoing_bass < -38):
            continue
        at = index * 4
        if at == fade_beats * 3 / 8:
            continue
        return {'outBeat': at - ramp, 'inBeat': at, 'rampBeats': ramp, 'basis': MEASURED_BASS_SWAP}
    return None


def _aligned_bars(outgoing, incoming, exit_beat, entry_beat):
    """Limit evidence to the selected grid position, including retimed outros."""
    if (not outgoing or not incoming or type(exit_beat) not in (int, float)
            or type(entry_beat) not in (int, float)):
        return None
    incoming_anchor, outgoing_anchor = incoming.get('entryBeat'), outgoing.get('exitBeat')
    if (type(incoming_anchor) not in (int, float) or not math.isfinite(incoming_anchor)
            or type(outgoing_anchor) not in (int, float) or not math.isfinite(outgoing_anchor)
            or not math.isfinite(entry_beat) or abs(entry_beat - incoming_anchor) > .15
            or not math.isfinite(exit_beat)):
        return None
    drift = exit_beat - outgoing_anchor
    bars = round(drift / 4)
    if bars < 0 or abs(drift - bars * 4) > .15:
        return None
    out = (outgoing.get('bassBars') or {}).get('exit', ())
    inc = (incoming.get('bassBars') or {}).get('entry', ())
    if not isinstance(out, (list, tuple)) or not isinstance(inc, (list, tuple)):
        return None
    return out[bars:], inc


def swap_for_cues(outgoing, incoming, exit_beat, entry_beat, fade_beats):
    bars = _aligned_bars(outgoing, incoming, exit_beat, entry_beat)
    return arrangement_swap(*bars, fade_beats) if bars else None


def support_swap_for_cues(outgoing, incoming, exit_beat, entry_beat, fade_beats):
    """Pick a supported bar boundary when the incoming lows already have a groove."""
    if fade_beats not in (16, 32, 64, 128):
        return None
    aligned = _aligned_bars(outgoing, incoming, exit_beat, entry_beat)
    if aligned is None:
        return None
    left, right = aligned
    ramp = fade_beats // 8
    choices = []
    for index in range(1, min(len(left), len(right)-1, fade_beats * 5 // 32) + 1):
        at = index * 4
        if at-ramp < 2:
            continue
        together = (left[index-1],right[index],right[index+1])
        if not all(map(_usable,together)):
            continue
        levels = [_bar_values(row) for row in together]
        if any(bass < max(-38, rms-14) for rms,bass,_ in levels):
            continue
        bass = [row[1] for row in levels]
        gap = max(abs(value-bass[0]) for value in bass[1:])
        if gap <= 6:
            choices.append((gap + abs(at-fade_beats/2)/fade_beats, at))
    if not choices:
        return None
    _, at = min(choices)
    return {'outBeat':at-ramp,'inBeat':at,'rampBeats':ramp,'basis':MEASURED_BASS_SUPPORT}


def loop_arrangement_swap(outgoing_bars, incoming_bars, fade_beats, *, landing_offset, landmark_offset):
    """Require real bass support on both sides of an incoming loop release."""
    if (type(fade_beats) is not int or fade_beats not in (16, 32, 64, 128)
            or not all(type(offset) is int and offset > 0 and offset % 4 == 0
                       for offset in (landing_offset, landmark_offset))
            or not landmark_offset < landing_offset <= fade_beats - 4):
        return None
    outgoing_index, incoming_index = landing_offset // 4, landmark_offset // 4
    if outgoing_index > len(outgoing_bars) or incoming_index + 2 > len(incoming_bars):
        return None
    through_exit = outgoing_bars[outgoing_index - 2:outgoing_index]
    after_landmark = incoming_bars[incoming_index:incoming_index + 2]
    for bar in (*through_exit, *after_landmark):
        if not _usable(bar):
            return None
        rms, bass, _ = _bar_values(bar)
        if bass < max(-38, rms - 12):
            return None
    return {'outBeat': landing_offset - 1, 'inBeat': landing_offset, 'rampBeats': 1, 'basis': LOOP_BASS_SWAP}


def loop_swap_for_cues(outgoing, incoming, exit_beat, entry_beat, fade_beats, *, landing_offset, landmark_offset):
    bars = _aligned_bars(outgoing, incoming, exit_beat, entry_beat)
    if bars:
        return loop_arrangement_swap(*bars, fade_beats, landing_offset=landing_offset, landmark_offset=landmark_offset)
    return None


def valid_swap(value, fade_beats):
    """Validate a timing card before it can change live mixer commands."""
    if not isinstance(value, dict) or fade_beats not in (16, 32, 64, 128):
        return False
    out, incoming, ramp = (value.get(key) for key in ('outBeat', 'inBeat', 'rampBeats'))
    if not (all(type(beat) is int for beat in (out, incoming, ramp))
            and incoming % 4 == 0 and out == incoming - ramp and out >= 2):
        return False
    if value.get('basis') == LOOP_BASS_SWAP:
        return ramp == 1 and incoming <= fade_beats - 4
    return (value.get('basis') in (MEASURED_BASS_SWAP, MEASURED_BASS_SUPPORT) and ramp == fade_beats // 8
            and incoming <= fade_beats * 5 / 8)
