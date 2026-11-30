"""Measure an archived master clip against an exact native handoff receipt."""

from hashlib import sha256
import io
import math
import wave

import numpy as np

from hyphy_engine.catalog import is_recording_id

CAPTURE_SCHEMA = 'native-master-pcm16-v1'
MAX_WAV_BYTES = 24 * 1024 * 1024
SILENCE_DBFS = -65
GUARD_SECONDS = 1
SOLO_SECONDS = 2
MAX_OBSERVATION_LAG_SECONDS = 3


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def recording_pair(row):
    return tuple(row[role]['id'] for role in ('from', 'to'))


def bind_handoff(manifest, transitions):
    run = manifest['run']
    owner, started = run['id'], run['at']
    start, end = manifest['nativeStartAt'], manifest['nativeCompletedAt']
    pair = manifest['outgoingRecordingId'], manifest['incomingRecordingId']
    if (not isinstance(owner, str) or not owner.strip()
            or not all(finite(t) for t in (started, start, end)) or not 0 < started <= start < end
            or not all(is_recording_id(item) for item in pair) or pair[0] == pair[1]):
        raise ValueError('The capture manifest needs an exact run, recording pair and ordered handoff timestamps.')
    matching = [row for row in transitions if row.get('type') == 'transition'
                and row.get('verified') is True and (row.get('owner'), row.get('startedAt'), row.get('at'))
                == (owner, started, start)]
    if len(matching) != 1:
        raise ValueError('The capture needs one matching verified handoff.')
    handoff = matching[0]
    if recording_pair(handoff) != pair or handoff.get('completedAt') != end:
        raise ValueError('The captured recording pair or native completion does not match.')
    request = run.get('startRequestId')
    if (request != handoff.get('startRequestId')
            or (request is not None and (not isinstance(request, str) or not request.strip()))):
        raise ValueError('The capture request does not match the handoff owner.')
    return {'owner': owner, 'startedAt': started, 'from': pair[0], 'to': pair[1],
            'at': start, 'completedAt': end, **({'startRequestId': request} if request else {})}


def validate_riff(wav):
    if (len(wav) < 12 or wav[:4] != b'RIFF' or wav[8:12] != b'WAVE'
            or int.from_bytes(wav[4:8], 'little') + 8 != len(wav)):
        raise ValueError('The WAV container size or signature does not match.')
    offset, data_chunks = 12, 0
    while offset < len(wav):
        if offset + 8 > len(wav):
            raise ValueError('The WAV chunk header is truncated.')
        kind = wav[offset:offset + 4]
        size = int.from_bytes(wav[offset + 4:offset + 8], 'little')
        offset += 8 + size + size % 2
        if offset > len(wav):
            raise ValueError('The WAV chunk payload is truncated.')
        if kind == b'data':
            if size % 4:
                raise ValueError('The PCM payload has a partial stereo frame.')
            data_chunks += 1
    if data_chunks != 1:
        raise ValueError('The WAV needs one PCM data chunk.')


def read_capture(path, manifest):
    with path.open('rb') as source:
        wav = source.read(MAX_WAV_BYTES + 1)
    if len(wav) > MAX_WAV_BYTES:
        raise ValueError('The capture exceeds the size limit for an individual handoff.')
    digest = sha256(wav).hexdigest()
    if digest != manifest['wavSha256']:
        raise ValueError('The WAV digest does not match the capture receipt.')
    validate_riff(wav)
    with wave.open(io.BytesIO(wav), 'rb') as source:
        rate, frame_count = source.getframerate(), source.getnframes()
        if source.getnchannels() != 2 or source.getsampwidth() != 2 or not 8000 <= rate <= 192000 or rate % 10:
            raise ValueError('Expected stereo PCM16 with a sample rate divisible into 100 ms windows.')
        pcm = source.readframes(frame_count + 1)
    if len(pcm) != frame_count * 4:
        raise ValueError('The PCM payload is truncated or has a partial stereo frame.')
    duration = manifest['windowSeconds']
    if not finite(duration) or abs(frame_count / rate - duration) > 1 / rate:
        raise ValueError('The audio frame count does not match the capture receipt.')
    return rate, np.frombuffer(pcm, dtype='<i2').reshape(-1, 2), digest, sha256(pcm).hexdigest()


def alignment(manifest, blend, duration):
    observed = manifest['observedMixingAtSeconds']
    lag = manifest.get('observedMixingLagSeconds')
    if not finite(observed) or not 0 < observed < duration:
        raise ValueError('The observed mix position must be inside the capture.')
    if lag is not None and (not finite(lag) or not 0 <= lag <= MAX_OBSERVATION_LAG_SECONDS):
        raise ValueError('The observed mix lag is outside the capture protocol.')
    # A reported polling lag is descriptive. The legacy receipt has no
    # independent sample-clock anchor with which to narrow this interval.
    earliest, latest = observed - MAX_OBSERVATION_LAG_SECONDS, observed
    before_end = earliest - GUARD_SECONDS
    after_start = latest + blend + GUARD_SECONDS
    return earliest, latest, {
        'outgoing': (before_end - SOLO_SECONDS, before_end),
        'blend': (latest + GUARD_SECONDS, earliest + blend - GUARD_SECONDS),
        'incoming': (after_start, after_start + SOLO_SECONDS),
    }


def section_levels(rms, ranges):
    levels = {}
    for name, (start, end) in ranges.items():
        first, last = math.ceil(start * 10), math.floor(end * 10)
        if not 0 <= first < last <= len(rms) or last - first < 10:
            raise ValueError(f'The capture lacks one second of guarded {name} audio.')
        bins = rms[first:last]
        levels[name] = {'medianRmsDbfs': float(np.median(bins)),
                        'quietestRmsDbfs': float(np.min(bins)), 'windowCount': len(bins),
                        'startFrame100ms': first, 'endFrame100ms': last}
    return levels


def measure_native_handoff(manifest, wav_path, transitions):
    """Measure a capture without making claims about playback beyond the clip."""
    binding = bind_handoff(manifest, transitions)
    discontinuities = manifest.get('packetDiscontinuities')
    if discontinuities is not None and (type(discontinuities) is not int or discontinuities != 0):
        raise ValueError('The capture reports a packet discontinuity or an invalid continuity receipt.')
    rate, stereo, wav_digest, pcm_digest = read_capture(wav_path, manifest)
    duration = len(stereo) / rate
    blend = binding['completedAt'] - binding['at']
    earliest, latest, ranges = alignment(manifest, blend, duration)
    width = rate // 10
    count = len(stereo) // width
    signal = stereo[:count * width].reshape(-1, width, 2).astype(np.float64) / 32768
    rms = 20 * np.log10(np.maximum(1e-6, np.sqrt(np.mean(signal**2, axis=(1, 2)))))
    levels = section_levels(rms, ranges)
    medians = {key: row['medianRmsDbfs'] for key, row in levels.items()}
    first_frame = math.floor((earliest - GUARD_SECONDS) * 10)
    last_frame = math.ceil((latest + blend + GUARD_SECONDS) * 10)
    handoff_rms = rms[first_frame:last_frame]
    quiet = handoff_rms < SILENCE_DBFS
    edges = np.flatnonzero(np.diff(np.r_[False, quiet, False]))
    rails = (stereo <= -32767) | (stereo >= 32767)
    audible_solos = min(medians['outgoing'], medians['incoming']) >= SILENCE_DBFS
    return {
        'scope': CAPTURE_SCHEMA,
        'binding': {**binding, 'wavSha256': wav_digest, 'pcmSha256': pcm_digest},
        'durationSeconds': duration,
        'sampleRate': rate,
        'sampleCount': int(stereo.size),
        'windowCount': count,
        'gapThresholdDbfs': SILENCE_DBFS,
        'maximumGapMs': int(np.max(edges[1::2] - edges[::2], initial=0)) * 100,
        'quietWindows': int(np.sum(quiet)),
        'clippedSamples': int(np.sum(rails[first_frame * width:last_frame * width])),
        'clipDiagnostic': {'quietWindows': int(np.sum(rms < SILENCE_DBFS)),
                           'clippedSamples': int(np.sum(rails))},
        'railBasis': 'absolute-pcm16-at-or-above-32767',
        'masterSignalObserved': bool(np.max(handoff_rms) >= SILENCE_DBFS),
        'packetContinuity': 'unverified',
        'reportedPacketDiscontinuities': discontinuities,
        'signalInAllRegions': min(medians.values()) >= SILENCE_DBFS,
        'levelMeasurement': 'median-rms-100ms',
        'levelStepDb': medians['incoming'] - medians['outgoing'] if audible_solos else None,
        'overlapAboveLouderSoloDb': (medians['blend'] - max(medians['incoming'], medians['outgoing'])
                                      if audible_solos and medians['blend'] >= SILENCE_DBFS else None),
        'outgoingWindowCount': levels['outgoing']['windowCount'],
        'blendWindowCount': levels['blend']['windowCount'],
        'incomingWindowCount': levels['incoming']['windowCount'],
        'levels': levels,
        'alignment': {'earliestEntrySeconds': earliest, 'latestEntrySeconds': latest,
                      'reportedLagSeconds': manifest.get('observedMixingLagSeconds'),
                      'handoffStartFrame100ms': first_frame, 'handoffEndFrame100ms': last_frame,
                      'guardSeconds': GUARD_SECONDS, 'soloSeconds': SOLO_SECONDS},
    }
