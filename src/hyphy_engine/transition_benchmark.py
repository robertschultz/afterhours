"""Deterministic audio benchmark for Hyphy Engine mixer and handoff commands.

The fixture transport approximates mixer EQ with isolated frequency-role stems.
The engine owns control decisions. This module does no native or network I/O.
"""
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import math
from pathlib import Path
import wave

import numpy as np

from hyphy_engine.cue_planner import execution_window, window_stats
from hyphy_engine.playback import Action, PlaybackError, Reading
from hyphy_engine.vdj_mixing import CONTROLS, NativeHandoff, TransitionMixer, transition_recipe


RATE = 24_000
TICK = 1 / 16
TARGET_RMS_DBFS = -23.0
PCM_RAIL = .999969
PREROLL = POSTROLL = 8
ARMS = ('straight', 'outgoing-loop', 'incoming-loop', 'arrangement-bass')
STEM_CONTROLS = CONTROLS[:3]
STAGING_SOURCE_STEP_DB = 6.33
STAGING_MAX_CUT_DB = 6.0
STAGING_DEADBAND_DB = 1.5
STAGING_SOLO_BEATS = 4
STAGING_MARGIN_BEATS = 1


@dataclass(frozen=True)
class Fixture:
    name: str
    genre: str
    bpm: int
    fade_beats: int
    bass_entry: int
    seed: int
    requested_entry_seconds: int


FIXTURES = (
    Fixture('house', 'Deep House', 124, 32, 16, 247, 30),
    Fixture('short-intro', 'Pop', 96, 16, 8, 196, 60),
)


@dataclass
class Deck:
    selection_id: str
    position_beats: float
    controls: dict
    playing: bool = False
    clock: float = 0.0
    loop_start: float | None = None
    loop_beats: int = 0


@dataclass(frozen=True)
class Ramp:
    name: str
    clock_deck: int
    control: str
    target_deck: int | None
    first_beat: float
    length: int
    start: float
    end: float


class BenchmarkTransport:
    """In-memory playback contract. Send time and readback share a beat clock."""

    supports_stems = False
    supports_continuous_loops = True

    def __init__(self, fixture, entry_beat, material):
        self.fixture = fixture
        self.beat = -PREROLL
        self.track_beats = entry_beat + fixture.fade_beats + POSTROLL + 4
        self.material = material
        self.deck = {
            number: Deck(sha256(f'{fixture.name}:{number}'.encode()).hexdigest(), 0.,
                         dict.fromkeys(CONTROLS, .5))
            for number in (1, 2)
        }
        self.deck[1].position_beats = entry_beat - PREROLL
        self.crossfader = 0.
        self.master = None
        self.ramps = {}
        self.events = []

    def read(self, reading: Reading):
        deck = self.deck.get(reading.deck)
        if reading.field == 'crossfader':
            return self.crossfader
        if reading.field in ('internal_mixer', 'eq_bypassed', 'mixer_bypassed'):
            return reading.field == 'internal_mixer'
        if deck is None:
            raise PlaybackError(f'Unexpected benchmark reading {reading}.')
        position_ms = deck.position_beats * 60_000 / self.fixture.bpm
        if reading.field == 'control':
            return deck.controls[reading.argument]
        values = {
            'playing': deck.playing,
            'loaded': True,
            'load_error': False,
            'crossfader_side': reading.argument == ('left' if reading.deck == 1 else 'right'),
            'master_deck': self.master == reading.deck,
            'selection_id': deck.selection_id,
            'recording_id': 'benchmark:' + deck.selection_id,
            'beat_position': deck.position_beats,
            'position_ms': position_ms,
            'duration_ms': self.duration_ms,
            'bar_phase': (deck.position_beats % 4) / 4,
            'bpm': self.fixture.bpm,
            'original_bpm': self.fixture.bpm,
            'signal_level': self.signal_level(reading.deck) if reading.field == 'signal_level' else None,
            'loop_active': deck.loop_start is not None,
            'loop_beats': deck.loop_beats,
            'loop_start_ms': (deck.loop_start or 0.) * 60_000 / self.fixture.bpm,
            'loop_end_ms': ((deck.loop_start or 0.) + deck.loop_beats) * 60_000 / self.fixture.bpm,
            'loop_roll_mode': False,
            'loop_quantized': True,
            'loop_back': False,
        }
        try:
            return values[reading.field]
        except KeyError:
            raise PlaybackError(f'Unexpected benchmark reading {reading}.') from None

    def signal_level(self, number):
        deck = self.deck[number]
        if not deck.playing:
            return 0.
        start = round(deck.position_beats * 60 / self.fixture.bpm * RATE)
        audio = self.material[number][:, start:start + RATE // 20]
        return rms(audio.sum(axis=0)) if audio.size else 0.

    @property
    def duration_ms(self):
        return self.track_beats * 60_000 / self.fixture.bpm

    def write_control(self, name, deck, level):
        if name == 'crossfader':
            self.crossfader = level
        else:
            self.deck[deck].controls[name] = level

    def execute(self, *actions):
        for action in actions:
            kind, number, args = action.kind, action.deck, action.args
            deck = self.deck.get(number)
            self.events.append({'beat': self.beat, **asdict(action)})
            if kind == 'set_master_deck':
                self.master = number
            elif kind in ('start', 'start_synced', 'pause'):
                deck.playing = kind != 'pause'
            elif kind == 'set_control':
                self.write_control(args[0], number, args[1])
            elif kind == 'set_crossfader':
                self.crossfader = args[0]
            elif kind == 'ramp':
                name, control, target, start, end, length = args
                self.write_control(control, target, start)
                self.ramps[name] = Ramp(name, number, control, target, deck.clock, length, start, end)
            elif kind == 'cancel_ramp':
                self.ramps.pop(args[0], None)
            elif kind == 'seek_fraction' and not deck.playing:
                deck.position_beats = args[0] * self.duration_ms * self.fixture.bpm / 60_000
            elif (deck.loop_start is None and
                  (kind == 'enter_loop' or kind == 'enter_continuous_loop_if_paused' and not deck.playing)):
                deck.loop_start, deck.loop_beats = deck.position_beats, args[0]
            elif kind == 'exit_loop' and deck.loop_start is not None:
                deck.loop_start, deck.loop_beats = None, 0
            else:
                raise PlaybackError(f'Unexpected benchmark action {action}.')

    def tick(self):
        self.beat += TICK
        for deck in self.deck.values():
            if not deck.playing:
                continue
            deck.clock += TICK
            deck.position_beats += TICK
            end = deck.loop_start + deck.loop_beats if deck.loop_start is not None else None
            if end is not None and deck.position_beats >= end - 1e-9:
                deck.position_beats -= deck.loop_beats
        for ramp in self.ramps.values():
            progress = min(1., (self.deck[ramp.clock_deck].clock - ramp.first_beat) / ramp.length)
            self.write_control(ramp.control, ramp.target_deck, ramp.start + (ramp.end - ramp.start) * progress)

    def snapshot(self):
        return {
            'beat': self.beat, 'crossfader': self.crossfader,
            'decks': {number: {'playing': deck.playing, 'position': deck.position_beats,
                               'controls': deck.controls.copy()}
                      for number, deck in self.deck.items()},
        }


def expected_timing(fixture):
    """Use the engine's measured window on the fixture's nearest bar marker."""
    # The marker grid is authored for these fixtures. This does not measure
    # whether the live session scheduler can find or hit a 30/60-second cue.
    beat = 4 * round(fixture.requested_entry_seconds * fixture.bpm / 240)
    cue = {'id': fixture.name + '-exit', 'entryBeat': 0, 'exitBeat': beat,
           'entrySeconds': 0, 'exitSeconds': beat * 60 / fixture.bpm}
    return execution_window(cue, beat - PREROLL, fixture.fade_beats)


def deck_state(transport, number):
    deck = transport.deck[number]
    return {
        'deck': number, 'id': 'benchmark:' + deck.selection_id, 'playing': deck.playing,
        'position': deck.position_beats * 60 / transport.fixture.bpm,
        'beatPosition': deck.position_beats, 'bpm': transport.fixture.bpm,
        'phase': deck.position_beats % 1, 'phaseClock': transport.beat * 60 / transport.fixture.bpm,
        'level': transport.read(Reading('signal_level', number)),
    }


def simulate(fixture, timing, material, *, arm='straight'):
    if arm not in ARMS:
        raise ValueError(f'Unknown benchmark arm {arm}.')
    transport = BenchmarkTransport(fixture, timing['mixAtBeat'], material)
    query = lambda client, reading: client.read(reading)
    send = lambda client, actions: client.execute(*actions)
    mixer = TransitionMixer(query, send)
    handoff = NativeHandoff(query, send, lambda _: None)
    recipe = transition_recipe({'genre': fixture.genre, 'camelot': '8A'},
                               {'genre': fixture.genre, 'camelot': '9A'})
    recipe['fadeBeats'] = fixture.fade_beats
    action_options = {}
    if arm == 'outgoing-loop':
        action_options['loop_recording'] = transport.deck[1].selection_id
    elif arm == 'incoming-loop':
        from hyphy_engine.bass_swap import loop_arrangement_swap
        from hyphy_engine.incoming_loop import find_short_intro, schedule_loop

        period = 60 / fixture.bpm
        cue = {'entrySeconds': 0., 'entryBeat': 0., 'replayVerified': True,
               'introEndSeconds': fixture.fade_beats * period}
        intro = find_short_intro(cue, {'variableTempo': False},
                                 feature_rows(fixture, material[2], 0, fixture.fade_beats),
                                 fixture.bpm, window_stats)
        plan = schedule_loop(intro, timing['mixAtBeat'], fixture.fade_beats)
        if plan is None:
            raise ValueError('Fixture has no eligible incoming-loop timing.')
        recipe['bassSwap'] = loop_arrangement_swap(
            *arrangement_bars(fixture, timing, material), fixture.fade_beats,
            landing_offset=round(plan.landing_master_beat - plan.mix_master_beat),
            landmark_offset=round(plan.landmark_beat - plan.start_beat))
        if recipe['bassSwap'] is None:
            raise ValueError('Fixture cannot supply measured bass continuity for the incoming loop.')
        action_options.update(incoming_loop=plan, incoming_recording=transport.deck[2].selection_id,
                              incoming_track_id='benchmark:' + transport.deck[2].selection_id)
    elif arm == 'arrangement-bass':
        from hyphy_engine.bass_swap import arrangement_swap

        bass_swap = arrangement_swap(*arrangement_bars(fixture, timing, material), fixture.fade_beats)
        if bass_swap is None:
            raise ValueError('Fixture has no supported measured bass entrance.')
        recipe['bassSwap'] = bass_swap
    mixer.preflight(transport)
    transport.execute(Action('start', 1))
    samples = []
    loop_result = None
    while transport.beat < fixture.fade_beats + POSTROLL:
        beat = transport.beat
        if beat == 0:
            mixer.arm(transport, 1, 2, recipe)
            mixer.validate_armed(transport)
            if recipe.get('bassSwap'):
                expected = tuple('benchmark:' + transport.deck[d].selection_id for d in (1, 2))
                action_options['before_crossfade'] = lambda: mixer.confirm_incoming(
                    deck_state(transport, 2), deck_state(transport, 1), expected_ids=expected)
            handoff.dispatch(transport, 1, 2, fixture.fade_beats, **action_options)
            mixer.begin(transport)
        if 0 <= beat <= fixture.fade_beats:
            incoming, outgoing = deck_state(transport, 2), deck_state(transport, 1)
            if arm == 'incoming-loop':
                loop_progress = handoff.advance_incoming_loop(transport, outgoing, incoming)
                incoming['looping'] = loop_progress['status'] == 'looping'
                incoming['loopLanded'] = loop_progress['status'] == 'landed'
            mixer.tick(transport, beat, incoming_state=incoming, outgoing_state=outgoing)
        if beat == fixture.fade_beats:
            mixer.verify_handoff(transport)
            if abs(transport.crossfader - 1.) > .001 or not transport.deck[2].playing:
                raise PlaybackError('Benchmark crossfade endpoint was not confirmed.')
            transport.execute(Action('pause', 1))
            handoff.cancel_ramps(transport)
            loop_result = handoff.release_loop(transport)
            if arm == 'incoming-loop':
                loop_result = handoff.incoming_progress.copy()
                if loop_result.get('status') != 'landed':
                    raise PlaybackError('The benchmark incoming loop did not confirm its phrase landing.')
            mixer.cancel_ramps(transport)
        samples.append(transport.snapshot())
        transport.tick()
    return samples, transport.events, recipe, loop_result, timing


def midi(note):
    return 440 * 2 ** ((note - 69) / 12)


def fixture_audio(fixture, deck, total_beats, sample_rate=RATE):
    """Play an original deterministic pattern with low, mid and high bands."""
    rng = np.random.default_rng(fixture.seed * 11 + deck)
    pattern = (45, 48, 43, 50) if deck == 1 else (43, 47, 50, 45)
    n = math.ceil(total_beats * sample_rate * 60 / fixture.bpm) + 2
    t = np.arange(n, dtype=np.float64) / sample_rate
    beat = t * fixture.bpm / 60
    pulse = (beat % 1) * 60 / fixture.bpm
    half = (beat % .5) * 60 / fixture.bpm
    bar = ((beat // 4) % len(pattern)).astype(np.intp)
    root = midi(np.asarray(pattern)[bar])
    arrangement = beat >= fixture.bass_entry if deck == 2 else np.ones(n, dtype=bool)
    # The low band shares kick and bass so attenuating the lows affects both.
    kick = .31 * np.sin(2 * np.pi * (49 * pulse + 2.3 * (1 - np.exp(-50 * pulse)))) * np.exp(-17 * pulse)
    offbeat = np.exp(-9 * ((beat + .5) % 1) * 60 / fixture.bpm)
    bass = .25 * np.sin(2 * np.pi * root * t) * offbeat
    low = arrangement * (.85 * kick + bass)

    chord = sum(np.sin(2 * np.pi * midi(np.asarray(pattern)[bar] + step) * t)
                for step in (12, 15, 19)) / 3
    stabs = .14 * chord * np.exp(-11 * half)
    if fixture.name == 'short-intro':
        # Synthesized vowel-like phrasing, with no recorded voice or lyrics.
        note = root * (4 if deck == 1 else 3)
        voice = (np.sin(2 * np.pi * note * t) + .35 * np.sin(2 * np.pi * note * 2 * t)) * .09
        phrasing = ((beat % 8) > 1) & ((beat % 8) < 5)
        mid = .75 * stabs + voice * phrasing * (.65 + .35 * np.sin(2 * np.pi * beat))
    else:
        synth = .05 * np.sin(2 * np.pi * root * (8 if deck == 1 else 6) * t)
        mid = stabs + synth * (.5 + .5 * np.sin(2 * np.pi * beat / 4))
    noise = rng.normal(0, .55, n)
    noise = np.diff(noise, prepend=0)
    high = .084 * noise * np.exp(-48 * half)
    high += .045 * noise * (np.floor(beat).astype(int) % 2) * np.exp(-26 * pulse)
    high += .012 * noise * (1 + .2 * np.sin(beat * np.pi / 2))
    # Short attacks at decoded buffer start avoid generator clicks.
    ramp = np.minimum(1, 180 * t)
    return np.asarray((low * ramp, mid * ramp, high * ramp), dtype=np.float32)


def render(fixture, samples, material, sample_rate=RATE):
    """Render what the observed control curve would pass through a model mixer."""
    samples_per_beat = sample_rate * 60 / fixture.bpm
    n = round(len(samples) * TICK * samples_per_beat)
    out = np.zeros((n, 2), dtype=np.float32)
    measured_bands = np.zeros((n, 2, 2), dtype=np.float32)
    for index, frame in enumerate(samples):
        following = samples[min(index + 1, len(samples) - 1)]
        first = round(index * TICK * samples_per_beat)
        last = round((index + 1) * TICK * samples_per_beat)
        count = last - first
        fraction = np.arange(count) / count
        for deck_index, deck in frame['decks'].items():
            if not deck['playing']:
                continue
            offset = round(deck['position'] * samples_per_beat)
            tracks = material[deck_index][:, offset:offset + count]
            previous_fader, next_fader = frame['crossfader'], following['crossfader']
            crossfader = previous_fader + fraction * (next_fader - previous_fader)
            cross_gain = np.cos(crossfader * np.pi / 2) if deck_index == 1 else np.sin(crossfader * np.pi / 2)
            controls = deck['controls']
            next_controls = following['decks'][deck_index]['controls']
            start = np.array([controls[key] for key in STEM_CONTROLS])[:, None]
            end = np.array([next_controls[key] for key in STEM_CONTROLS])[:, None]
            gain = 2 * (start + (end - start) * fraction)
            channel = controls['level'] + fraction * (next_controls['level'] - controls['level'])
            weighted = tracks * gain * (2 * channel * cross_gain)
            measured_bands[first:last, deck_index - 1, :] = weighted[:2].T
            pan = np.array((1., .88) if deck_index == 1 else (.88, 1.))
            out[first:last] += weighted.sum(axis=0)[:, None] * pan
    return out, measured_bands


def rms(values):
    return math.sqrt(float(np.mean(np.square(values, dtype=np.float64))))


def db(values):
    return 20 * math.log10(max(float(values), 1e-9))


def gain_for(audio):
    return min(10 ** (TARGET_RMS_DBFS / 20) / max(rms(audio), 1e-9),
               .96 / max(float(np.max(np.abs(audio))), 1e-9))


def mix_metrics(fixture, audio, measured_bands, samples, rate=RATE):
    """Measure the actual PCM and the matching simulated deck-grid readbacks."""
    hop = rate // 20
    start = round(PREROLL * 60 / fixture.bpm * rate)
    end = round((PREROLL + fixture.fade_beats) * 60 / fixture.bpm * rate)
    windows = [audio[i:i + hop] for i in range(start, end - hop + 1, hop)]
    longest_gap = gap = 0
    for mixed in windows:
        gap = gap + 1 if db(rms(mixed)) < -45 else 0
        longest_gap = max(longest_gap, gap)
    timings = []
    for frame in samples:
        if frame['beat'] < 0 or frame['beat'] >= fixture.fade_beats:
            continue
        a, b = frame['decks'].values()
        if a['playing'] and b['playing']:
            phase = abs(a['position'] - b['position']) % 1
            timings.append(min(phase, 1 - phase))
    beat_size = round(60 / fixture.bpm * rate)
    fade_bands = measured_bands[start:end]
    by_beat = [fade_bands[i:i + beat_size]
               for i in range(0, len(fade_bands) - beat_size // 2, beat_size)]
    low_levels = [max(-90., db(rms(bands[:, :, 0].sum(axis=1)))) for bands in by_beat]

    def concurrent_band(band):
        return round(100 * sum(all(db(rms(beats[:, deck, band])) > -33 for deck in (0, 1))
                               for beats in by_beat) / len(by_beat), 2)
    return {
        'integratedRmsDbfs': round(db(rms(audio)), 3),
        'peakDbfs': round(db(np.max(np.abs(audio))), 3),
        'longestBelowMinus45DbfsMs': round(longest_gap * hop * 1000 / rate),
        'lowBandBeatP10DbfsDuringFade': round(float(np.percentile(low_levels, 10)), 3),
        'lowBandBeatsBelowMinus48Dbfs': sum(level < -48 for level in low_levels),
        'concurrentBassBeatsPct': concurrent_band(0),
        'concurrentMidBandBeatsPct': concurrent_band(1),
        'maxPhaseErrorBeats': round(max(timings), 6) if timings else None,
    }


def feature_rows(fixture, stems, entry, beats):
    period = 60 / fixture.bpm
    rows = []
    for tick in range(entry * 4, (entry + beats) * 4):
        position = tick * period / 4
        start = round(position * RATE)
        end = round((tick + 1) * period / 4 * RATE)
        low, mid, high = stems[:, start:end]
        combined = low + mid + high
        level = max(-120., db(rms(combined)))
        rows.append({'seconds': position, 'duration': period / 4, 'rmsDb': level,
                     'lowDb': max(-120., db(rms(low))), 'highDb': max(-120., db(rms(high))),
                     'crestDb': max(0., db(np.max(np.abs(combined))) - level)})
    return rows


def arrangement_bars(fixture, timing, material):
    """Measure the original stems in the fixture's authored overlap windows."""
    period = 60 / fixture.bpm
    answer = []
    for number, entry in ((1, timing['mixAtBeat']), (2, 0)):
        rows = feature_rows(fixture, material[number], entry, fixture.fade_beats)
        answer.append([window_stats(rows, beat * period, (beat + 4) * period)
                       for beat in range(entry, entry + fixture.fade_beats, 4)])
    return answer


def cue_preview(fixture, timing, material):
    """Offline A/B cue audition, independent of the engine's committed mix."""
    period = 60 / fixture.bpm
    out_beat = timing['mixAtBeat']
    count = round(4 * period * RATE)
    start = round(out_beat * period * RATE)
    a = material[1][:, start:start + count]
    b = material[2][:, :count]
    drift_samples = round(period * RATE / 8)
    delayed_b = np.pad(b[:, :count - drift_samples], ((0, 0), (drift_samples, 0)))
    sequence = (('outgoing', a.sum(axis=0)), ('incoming', b.sum(axis=0)),
                ('aligned preview', (a + b).sum(axis=0) / math.sqrt(2)),
                ('late cue control', (a + delayed_b).sum(axis=0) / math.sqrt(2)))
    sections = []
    segments = []
    edge = RATE // 125
    taper = np.ones(count, dtype=np.float32)
    taper[:edge] = np.linspace(0, 1, edge)
    taper[-edge:] = taper[:edge][::-1]
    for i, (name, audio) in enumerate(sequence):
        segments.append(audio * taper)
        sections.append({'name': name, 'startSeconds': i * count / RATE,
                         'durationSeconds': count / RATE})
    mono = np.concatenate(segments)
    stereo = np.repeat(mono[:, None], 2, axis=1)
    stereo *= gain_for(stereo)
    metrics = {
        'alignedPhaseOffsetBeats': 0,
        'lateCueControl': {'delaySamples': drift_samples,
                           'phaseOffsetBeats': round(drift_samples / RATE / period, 6)},
        'rawLowBandDbfs': {name: round(db(rms(stems[0])), 3)
                          for name, stems in (('outgoing', a), ('incoming', b))},
        'rawMidBandDbfs': {name: round(db(rms(stems[1])), 3)
                          for name, stems in (('outgoing', a), ('incoming', b))},
        'note': 'Mid band is an energy proxy only. No vocal recognition or live headphone routing.',
    }
    return stereo, sections, metrics


def event_metrics(events, samples, fixture, timing, arm, loop):
    """Measure the observed handoff and, when used, its scheduled loop exit."""
    dispatch = next(row for row in events if row['kind'] == 'start_synced')
    entry_seconds = (timing['mixAtBeat'] + dispatch['beat']) * 60 / fixture.bpm
    report = {
        'requestedEntrySeconds': fixture.requested_entry_seconds,
        'fixtureCueSeconds': round(timing['exitSeconds'], 6),
        'observedEntrySeconds': round(entry_seconds, 6),
        'fixtureEntryErrorSeconds': round(entry_seconds - timing['exitSeconds'], 6),
        'requestOffsetSeconds': round(entry_seconds - fixture.requested_entry_seconds, 6),
    }
    if arm == 'incoming-loop':
        target = loop['landingMasterBeat'] - timing['mixAtBeat']
        release = next(row for row in events if row['kind'] == 'exit_loop' and row['deck'] == 2)
        prediction = release['beat'] + fixture.bass_entry
        landing = next((sample['beat'] for sample in samples if sample['decks'][2]['position'] >= fixture.bass_entry), None)
        jumps = sum(a['decks'][2]['position'] > b['decks'][2]['position']
                    for a, b in zip(samples, samples[1:]))
        report.update(loopReleaseBeat=release['beat'], predictedLandingBeat=prediction,
                      releaseMasterBeat=loop['observedReleaseMasterBeat'],
                      landingMasterBeat=loop['observedLandingMasterBeat'],
                      releaseSeconds=round(loop['observedReleaseMasterBeat'] * 60 / fixture.bpm, 6),
                      landingSeconds=round(loop['observedLandingMasterBeat'] * 60 / fixture.bpm, 6),
                      observedLandingBeat=landing, targetLandingBeat=target,
                      landingErrorBeats=round(landing - target, 6) if landing is not None else None,
                      incomingLoopWraps=jumps)
    return report


def write_wav(path, audio, sample_rate=RATE):
    pcm = np.rint(np.clip(audio, -PCM_RAIL, PCM_RAIL) * 32767).astype('<i2')
    with wave.open(str(path), 'wb') as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(pcm.tobytes())


def fixture_sources(fixture, timing):
    beats = timing['mixAtBeat'] + fixture.fade_beats + POSTROLL + 4
    return {number: fixture_audio(fixture, number, beats) for number in (1, 2)}


def rms_frames_dbfs(audio):
    """100 ms RMS on all channels, with the incomplete last frame dropped."""
    size = RATE // 10
    blocks = audio[:len(audio) // size * size].reshape((-1, size, *audio.shape[1:]))
    power = np.mean(np.square(blocks, dtype=np.float64), axis=tuple(range(1, blocks.ndim)))
    return 10 * np.log10(np.maximum(power, 1e-18))


def staging_level_metrics(audio):
    frames = rms_frames_dbfs(audio)
    return {
        'medianRmsDbfs': round(float(np.median(frames)), 3),
        'quietest100msDbfs': round(float(np.min(frames)), 3),
        'quiet100msWindowsBelowMinus65Dbfs': int(np.count_nonzero(frames < -65)),
        'windowCount': len(frames),
        'peakDbfs': round(db(np.max(np.abs(audio))), 3),
        'prePcmRailSamples': int(np.count_nonzero(np.abs(audio) >= PCM_RAIL)),
    }


def staged_level_pair(output, fixture, timing, sources):
    """Replay one control curve with the same master gain and a pre-cue trim."""
    period = 60 / fixture.bpm
    lead = STAGING_MARGIN_BEATS
    length = STAGING_SOLO_BEATS
    fade = fixture.fade_beats
    exit_beat = timing['mixAtBeat']

    def sample(beat):
        return round(beat * period * RATE)

    source_windows = {'outgoing': (1, sample(exit_beat - lead - length), sample(exit_beat - lead)),
                      'incoming': (2, sample(fade + lead), sample(fade + lead + length))}

    def decoded_levels(material):
        # The outgoing cue window and the incoming post-intro body window are
        # available in the decoded buffers before the mixer begins the handoff.
        levels = []
        for deck, start, end in source_windows.values():
            mono = material[deck][:, start:end].sum(axis=0)
            levels.append(float(np.median(rms_frames_dbfs(mono))))
        return levels

    outgoing, incoming = decoded_levels(sources)
    material = {1: sources[1], 2: sources[2] * 10 ** ((STAGING_SOURCE_STEP_DB - incoming + outgoing) / 20)}
    # Keep the synthetic decoded sources within digital headroom without
    # changing their level difference.
    source_peak = max(float(np.max(np.abs(stems.sum(axis=0)))) for stems in material.values())
    if source_peak > .96:
        material = {deck: stems * (.96 / source_peak) for deck, stems in material.items()}

    outgoing, incoming = decoded_levels(material)
    step = incoming - outgoing
    trim_db = -min(step, STAGING_MAX_CUT_DB) if step > STAGING_DEADBAND_DB else 0.
    prepared = {1: material[1], 2: material[2] * 10 ** (trim_db / 20)}
    samples, _, _, _, _ = simulate(fixture, timing, material)
    windows = {'outgoing': (PREROLL - lead - length, PREROLL - lead),
               'overlap': (PREROLL, PREROLL + fade),
               'incoming': (PREROLL + fade + lead, PREROLL + fade + lead + length)}
    windows = {name: (sample(start), sample(end)) for name, (start, end) in windows.items()}
    baseline_audio, _ = render(fixture, samples, material)
    start, end = windows['outgoing']
    reference = float(np.median(rms_frames_dbfs(baseline_audio[start:end])))
    master_gain = 10 ** ((TARGET_RMS_DBFS - reference) / 20)
    prepared_audio, _ = render(fixture, samples, prepared)
    arms = {}
    for name, audio, trim in (('baseline', baseline_audio, 0.), ('prepared', prepared_audio, trim_db)):
        audio *= master_gain
        levels = {phase: staging_level_metrics(audio[start:end]) for phase, (start, end) in windows.items()}
        levels['entireRender'] = staging_level_metrics(audio)
        solo_step = levels['incoming']['medianRmsDbfs'] - levels['outgoing']['medianRmsDbfs']
        filename = f'{fixture.name}-level-staging-{name}.wav'
        write_wav(output / filename, audio)
        arms[name] = {'audio': filename, 'incomingPreCueTrimDb': trim,
                      'incomingMinusOutgoingMedianRmsDb': round(solo_step, 3), 'levels': levels}
    return {
        'scope': 'Synthetic recordings and straight mixer controls, with one shared master gain for both renders.',
        'configuredSourceStepDb': STAGING_SOURCE_STEP_DB,
        'decodedSoloMedianRmsDbfs': {'outgoing': round(outgoing, 3), 'incoming': round(incoming, 3)},
        'commonMasterGainDb': round(db(master_gain), 3),
        'outgoingReferenceMedianRmsDbfs': TARGET_RMS_DBFS,
        'preCuePolicy': {'maxAttenuationDb': STAGING_MAX_CUT_DB, 'deadbandDb': STAGING_DEADBAND_DB},
        'decodedMeasurementWindows': {name: {'deck': deck, 'startSample': start, 'endSample': end}
                                      for name, (deck, start, end) in source_windows.items()},
        'measurementWindows': {name: {'startSample': start, 'endSample': end}
                               for name, (start, end) in windows.items()},
        'arms': arms,
    }


def run(output: Path, *, arms=ARMS, fixtures=FIXTURES, include_level_staging=False):
    output.mkdir(parents=True, exist_ok=False)
    report = {
        'schemaVersion': 1,
        'scope': 'Hyphy Engine mixer and handoff command replay, synthesized audio, simulated playback readback',
        'listening': 'unscored',
        'sampleRate': RATE,
        'beatClock': 'deterministic synchronized decks at 1/16-beat readback intervals',
        'audioModel': 'Original generated low/mid/high bands, equal-power crossfader, linear normalized controller gains',
        'levelTarget': {'basis': 'integrated RMS dBFS (not LUFS)', 'dbfs': TARGET_RMS_DBFS},
        'fixtures': [],
    }
    for fixture in fixtures:
        timing = expected_timing(fixture)
        sources = fixture_sources(fixture, timing)
        shadow, sections, preview_metrics = cue_preview(fixture, timing, sources)
        preview_name = f'{fixture.name}-cue-preview.wav'
        write_wav(output / preview_name, shadow)
        source_digests = {label: sha256(sources[number].astype('<f4', copy=False).tobytes()).hexdigest()
                          for number, label in ((1, 'outgoing'), (2, 'incoming'))}
        result = {'fixture': asdict(fixture), 'sourcePcmDigests': source_digests, 'arms': {},
                  'shadowCuePreview': {'audio': preview_name, 'sections': sections, 'metrics': preview_metrics}}
        for arm in arms:
            samples, events, recipe, loop_result, timing = simulate(fixture, timing, sources, arm=arm)
            audio, measured_bands = render(fixture, samples, sources)
            gain = gain_for(audio)
            audio *= gain
            measured_bands *= gain
            name = f'{fixture.name}-{arm}.wav'
            write_wav(output / name, audio)
            result['arms'][arm] = {
                'audio': name,
                'gainDb': round(db(gain), 3),
                'metrics': mix_metrics(fixture, audio, measured_bands, samples),
                'recipe': recipe, 'loop': loop_result, 'actions': events,
                'timing': event_metrics(events, samples, fixture, timing, arm, loop_result),
            }
        baseline = result['arms'].get('straight')
        if baseline:
            pinned = baseline['metrics']
            result['comparedWithStraight'] = {}
            for name, variant in result['arms'].items():
                if name == 'straight':
                    continue
                measured = variant['metrics']
                result['comparedWithStraight'][name] = {
                    'rmsDeltaDb': round(measured['integratedRmsDbfs'] - pinned['integratedRmsDbfs'], 3),
                    'maxGapDeltaMs': measured['longestBelowMinus45DbfsMs'] - pinned['longestBelowMinus45DbfsMs'],
                    'lowBandDropoutBeatDelta': (measured['lowBandBeatsBelowMinus48Dbfs']
                                                - pinned['lowBandBeatsBelowMinus48Dbfs']),
                }
        if include_level_staging:
            result['levelStaging'] = staged_level_pair(output, fixture, timing, sources)
        report['fixtures'].append(result)
    (output / 'comparison.json').write_text(json.dumps(report, indent=2, allow_nan=False) + '\n')
    return report
