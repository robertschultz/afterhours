"""Measure synthesized PCM driven by the isolated booth's actual mixer state."""
from bisect import bisect_right
from hashlib import sha256
from itertools import groupby
import json
from math import isfinite, ulp

import numpy as np


RATE = 12_000
FRAME_SECONDS = .05
CONTEXT_SECONDS = .75
SILENCE_DBFS = -65
LEVEL_HOLE_DB = 16
MAX_SILENCE_MS = 100
MAX_LEVEL_HOLE_MS = 250


def digest(value):
    content = json.dumps(value,sort_keys=True,ensure_ascii=True,separators=(',',':'),allow_nan=False)
    return sha256(content.encode()).hexdigest()


def source_profile(seed, recording):
    values = bytes.fromhex(digest((seed,recording)))
    return (38 + values[0] % 18, 144 + values[1] % 126, 1400 + values[2] * 9,
            .72 + values[3] / 720, values[4] / 255)


def source_bands(beat, bpm, profile):
    bass, melody, hat, level, phase = profile
    seconds = beat * 60 / bpm
    pulse = (beat % 1) * 60 / bpm
    offbeat = ((beat + .5) % 1) * 60 / bpm
    kick = .22 * np.sin(2*np.pi*(47*pulse + 2*(1-np.exp(-45*pulse)))) * np.exp(-17*pulse)
    low = kick + .14 * np.sin(2*np.pi*bass*seconds) * np.exp(-9*offbeat)
    phrase = .66 + .34*np.sin(2*np.pi*(beat / 8 + phase))
    mid = .11 * np.sin(2*np.pi*melody*seconds) * phrase * (.42 + .58*np.exp(-9*pulse))
    high = .035 * (np.sin(2*np.pi*hat*seconds) + .37*np.sin(2*np.pi*(hat+113)*seconds))
    high *= .3 + .7*np.exp(-21*offbeat)
    return level * np.asarray((low,mid,high),dtype=np.float32)


def render_window(frames, frame_ends, lower, upper, pair, profiles):
    first = round(lower * RATE)
    size = round(upper * RATE) - first
    pcm = np.zeros((size,2),dtype=np.float32)
    levels = np.zeros((size,2,2),dtype=np.float32)
    covered = np.zeros(size,dtype=bool)
    foreign = np.zeros(size,dtype=bool)
    active = np.zeros((size,2),dtype=bool)
    for frame_index in range(bisect_right(frame_ends,lower),len(frames)):
        (start, fader, decks), (end, next_fader, next_decks) = frames[frame_index]
        if start >= upper:
            break
        left, right = max(first,round(start*RATE)), min(first+size,round(end*RATE))
        if left >= right:
            continue
        scan = slice(left-first,right-first)
        elapsed = np.arange(left,right,dtype=np.float64)/RATE - start
        fraction = np.clip(elapsed/(end-start),0,1)
        angle = (fader + (next_fader-fader)*fraction) * np.pi/2
        covered[scan] = True
        for index,(deck, following) in enumerate(zip(decks,next_decks)):
            if deck is None:
                continue
            recording,bpm,position,ratio,loop,loop_beats,controls = deck
            advance = position + elapsed*bpm*ratio/60
            if loop is not None and loop_beats:
                advance = loop + (advance-loop) % loop_beats
            mix_gain = np.cos(angle) if index == 0 else np.sin(angle)
            last_controls = following[-1] if following and following[0] == recording else controls
            start_values = np.asarray(controls)[:,None]
            end_values = np.asarray(last_controls)[:,None]
            gains = 2 * (start_values + (end_values-start_values)*fraction)
            weighted = source_bands(advance,bpm,profiles[recording]) * gains[:3] * gains[3] * mix_gain
            pan = (1.,.88) if index == 0 else (.88,1.)
            pcm[scan] += weighted.sum(axis=0)[:,None] * pan
            witness = (recording,index+1)
            if witness in pair:
                role = pair.index(witness)
                active[scan,role] = True
                levels[scan,role,:] = weighted[:2].T
            else:
                foreign[scan] |= np.abs(gains[3]*mix_gain) > .02
    return pcm,levels,covered,foreign,active


def rms_windows(audio, *, stereo=False):
    count = round(RATE * FRAME_SECONDS)
    windows = audio[:len(audio)//count*count].reshape(-1,count,*audio.shape[1:])
    power = np.square(windows,dtype=np.float64).mean(axis=(1,2) if stereo else 1)
    return 10*np.log10(np.maximum(power,1e-18))


def longest_ms(windows):
    return round(1000*FRAME_SECONDS*max((sum(1 for _ in run) for quiet,run in groupby(windows) if quiet),default=0))


def measure(frames, frame_ends, link, before, incoming, epoch, profiles):
    pair = link['from'],link['to']
    mix_start = link.get('at')
    mix_end = link.get('completedAt')
    if (before['deck'] not in (1,2) or incoming['deck'] not in (1,2) or before['deck'] == incoming['deck']
            or not all(type(value) in (float,int) and isfinite(value) for value in (mix_start,mix_end))
            or not 0 < mix_end-mix_start <= 120
            or abs(mix_start-epoch-incoming['commandAt']) > .25):
        return {'from':pair[0],'to':pair[1],'status':'unmeasured','reason':'unbound mixer timestamps'}
    start, end = mix_start-epoch, mix_end-epoch
    if 'fixturePlaySeconds' in incoming:
        # Transport frames and the actual Play use relative time. Subtracting
        # the Engine's large epoch can move an otherwise exact sample by one.
        played_at = incoming['fixturePlaySeconds']
        if (type(played_at) not in (int,float) or not isfinite(played_at)
                or round(played_at,4) != incoming['commandAt']
                or abs(mix_start - (epoch + played_at)) > 2 * ulp(mix_start) or played_at >= end):
            return {'from':pair[0],'to':pair[1],'status':'unmeasured','reason':'unbound fixture Play timestamp'}
        start = played_at
    lower = max(frames[0][0][0],start-CONTEXT_SECONDS)
    upper = min(frame_ends[-1],end+CONTEXT_SECONDS)
    if lower > start or upper < end:
        return {'from':pair[0],'to':pair[1],'status':'unmeasured','reason':'incomplete blend clock coverage'}
    witness = ((pair[0],before['deck']),(pair[1],incoming['deck']))
    pcm,bands,covered,foreign,active = render_window(frames,frame_ends,lower,upper,witness,profiles)
    opening = round(start*RATE)-round(lower*RATE)
    closing = round(end*RATE)-round(lower*RATE)
    blend = pcm[opening:closing]
    any_interruption = bool(foreign[opening:closing].any() or not covered[opening:closing].all())
    blend_db = rms_windows(blend,stereo=True)
    before_db = rms_windows(pcm[:opening],stereo=True)
    after_db = rms_windows(pcm[closing:],stereo=True)
    baseline = float(np.median(before_db)) if len(before_db) else None
    quiet_ms = longest_ms(blend_db < SILENCE_DBFS)
    hole_ms = longest_ms(blend_db < baseline-LEVEL_HOLE_DB) if baseline is not None else None
    clipped = int(np.count_nonzero(np.max(np.abs(blend),axis=1)>=1))
    role_db = rms_windows(bands[opening:closing])
    # Levels are for fixture-generated bands, not isolated real recording stems.
    overlap = (role_db > -34).all(axis=1)
    observed_roles = active[opening:closing,0].any() and active[opening:closing,1].all()
    checked = (not any_interruption and observed_roles and len(blend_db)>0
               and baseline is not None and baseline>SILENCE_DBFS)
    feature = {
        'from':pair[0],'to':pair[1],'fromDeck':before['deck'],'toDeck':incoming['deck'],
        'entrySeconds':round(incoming['firstAdvancingReadAt']-before['firstAdvancingReadAt'],4),
        'incomingPlayAt':incoming['commandAt'],'blendStartAt':round(start,4),'blendEndAt':round(end,4),
        'blendSampleFrames':len(blend),'clippedSampleFrames':clipped,
        'longestSilenceMs':quiet_ms,'longestRmsDropMs':hole_ms,
        'medianBlendDbfs':round(float(np.median(blend_db)),2) if len(blend_db) else None,
        'soloLevelStepDb':round(float(np.median(after_db))-baseline,2) if baseline is not None and len(after_db) else None,
        'dualLowBandWindowPercent':round(100*float(np.mean(overlap[:,0])),2) if len(overlap) else None,
        'dualMidBandWindowPercent':round(100*float(np.mean(overlap[:,1])),2) if len(overlap) else None,
        'pcmSha256':sha256(blend.astype('<f4',copy=False).tobytes()).hexdigest(),
    }
    if not checked:
        return {**feature,'status':'unmeasured','reason':'incomplete samples or mismatched fixture recording'}
    gates = {'noSilence':quiet_ms < MAX_SILENCE_MS,'noClipping':clipped==0,'noRmsHole':hole_ms < MAX_LEVEL_HOLE_MS}
    return {**feature,'gates':gates,'status':'pass' if all(gates.values()) else 'fail'}


def review(case, run_id, target_handoffs, drop_after, frames, starts, transitions, epoch):
    seed = digest({'case':case,'handoffs':target_handoffs,'dropAfter':drop_after})
    identities = {deck[0] for beginning,_ in frames for deck in beginning[2] if deck}
    profiles = {recording:source_profile(seed,recording) for recording in identities}
    ends = [end[0] for _,end in frames]
    exact_pairs = {(a['recordingId'],b['recordingId']):(a,b) for a,b in zip(starts,starts[1:])}
    observed = []
    used = set()
    for link in transitions:
        if link.get('verified') is not True:
            continue
        pair = link['from'],link['to']
        adjacent = exact_pairs.get(pair)
        if not frames or not adjacent or pair in used:
            observed.append({'from':pair[0],'to':pair[1],'status':'unmeasured','reason':'no adjacent advancing fixture starts'})
            continue
        used.add(pair)
        observed.append(measure(frames,ends,link,*adjacent,epoch,profiles))
    passed = sum(row['status']=='pass' for row in observed)
    expected = max(target_handoffs,len(observed))
    return {
        'scope':'synthesized PCM from executed semantic fixture decks and mixer automation',
        'runId':run_id,'caseSeedSha256':seed,'sampleRate':RATE,'requestedEntrySeconds':case.get('entrySeconds',30),
        'requestedEntryCadence':case.get('fixtureCadence') or [case.get('entrySeconds',30)],
        'gatePolicy':{'silenceBelowDbfs':SILENCE_DBFS,'silenceAtMs':MAX_SILENCE_MS,
                      'rmsDropDb':LEVEL_HOLE_DB,'rmsDropAtMs':MAX_LEVEL_HOLE_MS},
        'targetHandoffs':target_handoffs,'measuredHandoffs':sum(row['status']!='unmeasured' for row in observed),
        'passedHandoffs':passed,'score':round(10*passed/expected,2),
        'status':'pass' if passed==expected else 'fail','handoffs':observed,
    }
