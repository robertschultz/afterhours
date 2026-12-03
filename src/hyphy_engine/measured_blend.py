"""Choose a measured lead-in from the exact four-beat windows on both decks."""

import math
from statistics import median


def _bars(cue, edge, beats):
    bands = cue.get('bassBars') or {}
    rows = bands.get(edge) if isinstance(bands, dict) else None
    count = beats // 4
    if (cue.get('replayVerified') is not True or count < 2
            or not isinstance(rows, (list, tuple)) or len(rows) < count):
        return ()
    rows = tuple(rows[:count])
    if any(not isinstance(row, (list, tuple)) or len(row) != 3
           or any(type(value) not in (int, float) or not math.isfinite(value) for value in row)
           or not (-120 <= row[0] <= 0 and -120 <= row[1] <= 0 and 0 <= row[2] <= 1)
           for row in rows):
        return ()
    return rows


def overlap_penalty(outgoing, incoming, beats):
    """Penalize a loss of lows or total level around the likely bass transfer."""
    left, right = _bars(outgoing, 'exit', beats), _bars(incoming, 'entry', beats)
    if not left or not right:
        return 0.0
    center = len(left) // 2
    runway = left[:center] + right[center:]
    outgoing_levels = [row[0] for row in left[:center]]
    outgoing_bass = [row[1] for row in left[:center]]
    outgoing_body = max(median(outgoing_levels),max(outgoing_levels)-3)
    bass_body = max(median(outgoing_bass),max(outgoing_bass)-3)
    # Keep a kick or bass line across the transfer instead of treating a quiet
    # but beat-aligned intro as interchangeable with a supported entrance.
    return max(max(0, outgoing_body - rms - 4) + .7 * max(0, bass_body - bass - 5) + 50 * silence
               for rms, bass, silence in runway)


def better_exit(outgoing, incoming, candidates, beats):
    """Keep the prepared entry and prefer a nearby verified exit with more support."""
    if not _bars(outgoing,'exit',beats) or not _bars(incoming,'entry',beats):
        return None
    baseline = overlap_penalty(outgoing,incoming,beats)
    best = None
    score = baseline - 2
    for cue in candidates:
        if (cue['id'] == outgoing['id'] or cue.get('bassMatchFromTrackId')
                or cue.get('maxBlendBeats',0) != outgoing['maxBlendBeats']
                or cue.get('anchorBeat') != outgoing.get('anchorBeat')
                or cue['exitBeat']-outgoing['entryBeat'] < max(32,outgoing['maxBlendBeats'])
                or cue['exitSeconds'] < outgoing['introEndSeconds']
                or not 0 < abs(cue['exitBeat']-outgoing['exitBeat']) <= 32
                or not _bars(cue,'exit',beats)):
            continue
        cost = overlap_penalty(cue,incoming,beats) + abs(cue['exitBeat']-outgoing['exitBeat'])/32
        if cost < score:
            best, score = cue, cost
    return best


def _treble(cue, edge, count):
    bands = cue.get('highBars') or {}
    values = bands.get(edge) if isinstance(bands, dict) else None
    if not isinstance(values, (list, tuple)) or len(values) < count:
        return ()
    values = values[:count]
    if any(type(value) not in (int, float) or not math.isfinite(value) or not -120 <= value <= 0 for value in values):
        return ()
    return values


def _mid_density(bar, high):
    # Relative broadband energy after the measured lows and highs. This is a
    # spectral proxy for midrange occupancy, with no claim about vocal content.
    rms, bass, _ = bar
    return 10 * math.log10(max(1e-12, 10 ** (rms / 10) - 10 ** (bass / 10) - 10 ** (high / 10)))


def band_profile(outgoing, incoming, beats):
    if beats not in (16, 32, 64, 128):
        return None
    left, right = _bars(outgoing, 'exit', beats), _bars(incoming, 'entry', beats)
    if not left or not right:
        return None
    left_high, right_high = _treble(outgoing, 'exit', len(left)), _treble(incoming, 'entry', len(right))
    if not left_high or not right_high or overlap_penalty(outgoing, incoming, beats) > 7:
        return None
    # Hold the groove while the new treble arrives. The full-range level is
    # attenuation-only and recovers before the final outgoing release.
    initial_level = median(bar[0] for bar in right[:2]) - median(bar[0] for bar in left[:2])
    entry_level = round(max(.55, min(.84, .84 * 10 ** (-max(0,initial_level-1)/20))),2)
    bright = median(right_high[:2]) - median(left_high[:2]) > 2.5
    treble_in = 2 if bright else 1
    center, ramp = beats // 2, max(2, beats // 8)
    first_mid = max(2, center - ramp - 1)
    last_mid = center + 1
    lead_delta = _mid_density(left[len(left) // 2], left_high[len(left) // 2]) - _mid_density(left[0], left_high[0])
    mid_out = first_mid if lead_delta < -3 else last_mid
    mid_ramp = min(ramp, (beats - mid_out - 3) // 2)
    treble_out = beats - ramp - 3
    if treble_out == mid_out:
        treble_out -= 1
    return {
        'basis': 'measured-band-windows',
        'binding': {'outCueId':outgoing['id'],'inCueId':incoming['id'],
                    'outBeat':outgoing['exitBeat'],'inBeat':incoming['entryBeat']},
        'channel': {'entryLevel': entry_level,
                    'openBeat': center, 'rampBeats': ramp},
        'mid': {'outBeat':mid_out,'outRampBeats':mid_ramp,
                'inBeat':mid_out+mid_ramp,'inRampBeats':mid_ramp},
        'high': {'entryLevel': .25 if bright else .37, 'inBeat':treble_in,
                 'inRampBeats':ramp, 'outBeat':treble_out,'outRampBeats':ramp},
    }
