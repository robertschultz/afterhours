"""Evidence and timing for a short, continuous incoming loop."""
from dataclasses import dataclass
import math


RELEASE_DEADLINE_BEATS = 0.65
LANDING_TOLERANCE_BEATS = 0.25
MAX_WRAPS = 4


@dataclass(frozen=True)
class IncomingLoopPlan:
    start_beat: float
    start_ms: float
    end_ms: float
    beats: int
    landmark_beat: float
    release_master_beat: float
    landing_master_beat: float
    mix_master_beat: float

    def __post_init__(self):
        numbers = (self.start_beat, self.start_ms, self.end_ms, self.landmark_beat,
                   self.release_master_beat, self.landing_master_beat, self.mix_master_beat)
        if (not all(type(n) in (int, float) and math.isfinite(n) for n in numbers)
                or type(self.beats) is not int or self.beats not in (4, 8)
                or not 0 <= self.start_ms < self.end_ms <= 86_400_000
                or self.release_master_beat <= self.mix_master_beat
                or self.landmark_beat - self.start_beat < self.beats
                or abs((self.landmark_beat - self.start_beat)
                       - (self.landing_master_beat - self.release_master_beat)) > .01):
            raise ValueError('Invalid measured incoming-loop plan.')


@dataclass(frozen=True)
class ShortIntro:
    start_beat: float
    start_ms: float
    period_ms: float
    landmark_beats: int


def find_short_intro(cue, evidence, feature_rows, bpm, window_stats):
    """Detect a measured energy change at a bar boundary in the selected cue.

    Require a stable source beat grid. The energy change is an arrangement
    estimate, not a vocal or drop label. Dispatch checks the loop's actual
    start and end against this plan before letting it play.
    """
    if (not evidence or evidence.get('variableTempo') is not False
            or cue.get('replayVerified') is not True or not 40 <= bpm <= 300):
        return None
    start = cue['entrySeconds']
    # Limit this technique to a real early intro, where repetition can add
    # runway without re-playing the middle of the recording.
    if not 0 <= start <= 8:
        return None
    period = 60 / bpm
    for offset in (8, 12, 16):
        boundary = start + offset * period
        if boundary > cue['introEndSeconds'] + .025:
            break
        try:
            first = window_stats(feature_rows, start, start + 4 * period)
            before = window_stats(feature_rows, boundary - 4 * period, boundary)
            after = window_stats(feature_rows, boundary, boundary + 4 * period)
        except ValueError:
            continue
        if (first['silentFraction'] <= .02 and first['rmsDb'] >= -36
                and first['levelVariationDb'] <= 6
                and abs(first['rmsDb'] - before['rmsDb']) <= 3
                and after['silentFraction'] <= .02
                and (after['bassDb'] - before['bassDb'] >= 4 or after['rmsDb'] - before['rmsDb'] >= 4)):
            return ShortIntro(cue['entryBeat'], start * 1000, period * 1000, offset)
    return None


def schedule_loop(intro, mix_beat, fade_beats):
    if intro is None:
        return None
    # Leave at least one full bar of natural playback after the B landmark.
    # Prefer the latest usable landmark, but keep repeats bounded.
    for tail in (4, 8):
        repeat_beats = fade_beats - tail - intro.landmark_beats
        for length in (4, 8):
            if (repeat_beats % length == 0 and intro.landmark_beats % length == 0
                    and 1 <= repeat_beats // length <= MAX_WRAPS):
                return IncomingLoopPlan(
                    start_beat=intro.start_beat, start_ms=intro.start_ms,
                    end_ms=intro.start_ms + length * intro.period_ms, beats=length,
                    landmark_beat=intro.start_beat + intro.landmark_beats,
                    release_master_beat=mix_beat + repeat_beats,
                    landing_master_beat=mix_beat + fade_beats - tail,
                    mix_master_beat=mix_beat,
                )
    return None
