"""Measured excerpt candidates and identity-bound executable mix plans.

Numerical structure estimates are not vocal recognition or a musical audition.
All positions exposed to the model are measured again on the playback adapter's beat grid.
"""
from bisect import bisect_right
import copy
from dataclasses import dataclass
import hashlib
import json
import math
import statistics
from hyphy_engine import measured_blend, tempo_planner
from hyphy_engine.bass_swap import bass_transfer_gap, support_swap_for_cues, swap_for_cues

from hyphy_engine.audio_analysis import read_scan
from hyphy_engine.vdj_mixing import SHORT_EQ_FADE_BEATS, transition_recipe


VERSION = 'afterhours.cues.v1'
FIRST_SUCCESSOR_CUE_SCOPE = 'first-successor'
SOLO_OPENING_CUE_SCOPE = 'solo-opening'
FIRST_SUCCESSOR_CUE_LIMIT = 4
FIRST_SUCCESSOR_PROBE_LIMIT = 6
TIMED_CUE_FIT_SECONDS = 2
BASS_CUE_IMPROVEMENT_DB = 4
BASS_CUE_MIN_RUNWAY_BEATS = 128
BASS_CUE_BODY_REDUCTIONS = (16, 32)


@dataclass(frozen=True)
class SoloOpeningCadence:
    entry_beat: float
    interval_seconds: int
    program_bpm: float


def solo_opening_windows(request, anchor, policy, track_bpm):
    """Offer whole-bar exits ahead of the existing ordinary cue windows."""
    if not policy['offsets'] or abs(track_bpm-request.program_bpm) > .15:
        return ()
    interval_beats = request.interval_seconds*request.program_bpm/60
    target = request.entry_beat+interval_beats-anchor
    # Existing candidates may move forward within their measured outro window.
    if policy['offsets'][0]+policy['spanBeats'] <= target:
        return ()
    whole_bar = round(target/4)*4
    if abs(whole_bar-target)*60/request.program_bpm > TIMED_CUE_FIT_SECONDS:
        return ()
    qualify = ((offset,whole_bar-offset) for offset in policy['offsets']
               if 32<=whole_bar-offset<policy['spanBeats'])
    return tuple(qualify)[:2]


def cadence_interval(pattern, index, anchor=0):
    """Start a cadence at the first outgoing index it governs."""
    return pattern[(index - anchor) % len(pattern)] if pattern else None


class LimitedAudio(ValueError):
    """Verified decoded sound is only a short part of the advertised recording."""


def limited_audio(evidence, rows):
    # A catalog duration alone is not proof of a full playable recording. Some
    # provider loads expose a 30-second preview inside a full-length zero buffer.
    # Require the verified PCM and native sound-end marker to agree; do not
    # classify unknown/unscanned tracks or normal musical breaks as previews.
    duration=evidence.get('duration') or 0
    end=next((p['seconds'] for p in evidence.get('points',[]) if p['label']=='realEnd'),None)
    signal=[r for r in rows if r['rmsDb']>-55]
    observed=signal[-1]['seconds']+signal[-1]['duration'] if signal else 0
    if duration>90 and end is not None and 0<observed<=35 and abs(observed-end)<1 and observed<duration*.35:
        return f"{evidence['title']} has only {end:.0f} seconds of decoded audio available. It cannot fill this mix."
    return None


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def measured_rows(evidence, *, read_features=None):
    energy = evidence.get('energyMap')
    observed = (read_features(evidence['id']) if read_features is not None
                else read_scan(evidence['id'].removeprefix('virtualdj:')))
    if not energy or not observed or observed[1] != energy.get('reportDigest'):
        raise ValueError('Verified audio changed. Prepare track analysis again.')
    return observed[0]['features']


CUE_SEEK_VERSION = 1


def padded_cue_duration(saved, energy):
    """Identify the quiet-padding receipt class that needs a new seek check."""
    decoded = (energy or {}).get('duration')
    if (type(saved) in (int,float) and type(decoded) in (int,float)
            and .05 < decoded-saved <= 1):
        return decoded
    return None


def cached_cue_preparation(cached, seconds, timed):
    if (not cached or not cached.get('cueCandidates') or cached.get('preparationSeconds') != seconds
            or cached.get('cuePreparationScope') in (FIRST_SUCCESSOR_CUE_SCOPE,SOLO_OPENING_CUE_SCOPE)
            or bool(cached.get('timedPreparation')) != timed):
        return False
    return (not timed or not padded_cue_duration(cached.get('duration'),cached.get('energyMap'))
            or cached.get('cueSeekVersion') == CUE_SEEK_VERSION)


def cached_solo_opening_exit(cached, request):
    """Reuse ordinary evidence when it already supports the requested short exit."""
    from hyphy_engine.copilot_commands import HANDOFF_LEAD_BEATS, NoVerifiedHandoff, verified_outro

    bpm = cached.get('bpm')
    if (cached.get('variableTempo') is not False
            or type(bpm) not in (int,float) or not math.isfinite(bpm)
            or abs(bpm-request.program_bpm)>.15):
        return False
    target = request.entry_beat+request.interval_seconds*request.program_bpm/60
    try:
        cue = verified_outro(cached['cueCandidates'],request.entry_beat+HANDOFF_LEAD_BEATS,
                            target,16,allow_bar_shift=True)
    except NoVerifiedHandoff:
        return False
    return abs(cue['exitBeat']-target)*60/request.program_bpm <= TIMED_CUE_FIT_SECONDS


def fixed_playlist_exit_probe(cues, timing, policy):
    """Offer one nearby whole-bar exit for an otherwise uncovered playlist arrival."""
    from hyphy_engine.copilot_commands import HANDOFF_LEAD_BEATS, NoVerifiedHandoff, verified_outro
    from hyphy_engine.playlists import preview_arrival_bpm

    first = min(cues,key=lambda cue:cue['entryBeat'])
    for bpm in (timing['bpm'],preview_arrival_bpm(timing,first)):
        if bpm is None:
            continue
        target_span = timing['interval']*bpm/60
        target = first['entryBeat']+target_span
        # Test the full 16-beat overlap, even when the next fit may select eight.
        try:
            existing = verified_outro(cues,first['entryBeat']+16+HANDOFF_LEAD_BEATS,target,16,
                                     allow_bar_shift=True)
        except NoVerifiedHandoff:
            continue
        if (existing['exitBeat']-target)*60/bpm <= TIMED_CUE_FIT_SECONDS:
            continue
        span = round(target_span/4)*4
        if (max(32,policy['blendBeats']) <= span < policy['spanBeats']
                and policy['spanBeats']-span <= 16 and abs(span-target_span)*60/bpm <= TIMED_CUE_FIT_SECONDS):
            return first, {**policy,'spanBeats':span}, bpm


def measured_outros(source):
    """Look up evidence for an already selected exit, including playlist-only proof."""
    ordinary = source.get('cueCandidates', ())
    optional = (source.get('playlistCadenceExit') or {}).get('cue')
    return (*ordinary, optional) if optional else ordinary


def window_stats(rows, start, end):
    if not (0 <= start < end) or end > rows[-1]['seconds'] + rows[-1]['duration'] + .05:
        raise ValueError('Cue window is outside the measured audio.')
    selected = [(r, max(0, min(end, r['seconds']+r['duration'])-max(start, r['seconds'])))
                for r in rows if r['seconds'] < end and r['seconds']+r['duration'] > start]
    weight = sum(w for _, w in selected)
    if weight < end-start-.05:
        raise ValueError('Cue window is not fully measured.')
    def energy(key):
        return 10*math.log10(max(1e-12, sum(10**(r[key]/10)*w for r,w in selected)/weight))
    rms = energy('rmsDb')
    return {'rmsDb': round(rms, 2), 'bassDb': round(energy('lowDb'), 2),
            'highDb': round(energy('highDb'), 2),
            'crestDb': round(sum(r['crestDb']*w for r,w in selected)/weight, 2),
            'levelVariationDb': round(statistics.pstdev(r['rmsDb'] for r,_ in selected), 2),
            'silentFraction': round(sum(w for r,w in selected if r['rmsDb'] < -55)/weight, 3)}


def excerpt_beats(seconds, target_bpm):
    # Choose a complete 8/16/32-bar span closest to the requested entry spacing.
    desired = seconds*target_bpm/60
    return min((32,64,128,256,512,1024,2048), key=lambda n: abs(n-desired))


def propose_offsets(evidence, rows, anchor_seconds, bpm, target_bpm, seconds, limit=8, *, timed=False,
                    span_beats=None, reserve_midtrack_outros=False):
    """Rank candidate grid offsets locally; native seek/readback follows."""
    span = excerpt_beats(seconds, target_bpm) if span_beats is None else span_beats
    blend = min(32 if seconds <= 30 else 64, span//2)
    duration = evidence['duration']
    end = next((p['seconds'] for p in evidence['points'] if p['label']=='realEnd'), duration)
    period = 60/bpm
    levels = [r['rmsDb'] for r in rows if r['rmsDb'] > -55]
    if not levels:
        raise ValueError('The measured recording has no usable signal.')
    median = statistics.median(levels)
    possibilities=[]
    # Four-bar steps let the evidence move away from a misleading fixed offset.
    for offset in range(0, min(4000, int((end-anchor_seconds)/period)), 16):
        entry = anchor_seconds+offset*period
        exit_at = entry+span*period
        finish = exit_at+blend*period
        if entry < .01 or finish > end-.5:
            continue
        a=window_stats(rows,entry,entry+blend*period)
        b=window_stats(rows,exit_at,finish)
        before=window_stats(rows,max(entry,exit_at-16*period),exit_at)
        if a['rmsDb'] < max(-40,median-7) or a['silentFraction'] > .02 or b['silentFraction'] > .05:
            continue
        if a['highDb']-a['rmsDb'] < -31 or a['levelVariationDb'] > 9:
            continue
        # A steady entrance and a measurable change near the exit outrank a
        # quiet intro. This score is a signal heuristic, never a vocal label.
        change=abs(b['rmsDb']-before['rmsDb'])+abs(b['bassDb']-before['bassDb'])*.4
        score=change*.6-a['levelVariationDb']*.4-abs(a['rmsDb']-median)*.15
        possibilities.append((score, offset))
    # Keep early eligible exits available alongside the highest-scoring
    # windows. A live opener cannot seek to a better-scoring late entrance.
    ranked=[]
    early_count, early_spacing = (7, 16) if timed else (2, 32)
    for _,offset in possibilities:
        if len(ranked)>=min(early_count,limit):break
        if all(abs(offset-other)>=early_spacing for other in ranked):
            ranked.append(offset)
    early = tuple(ranked)
    for _,offset in sorted(possibilities,reverse=True):
        if len(ranked)>=limit:break
        if all(abs(offset-other)>=32 for other in ranked):
            ranked.append(offset)
    later = ranked[len(early):]
    bridge = []
    if (reserve_midtrack_outros and timed and len(later) > 1 and early
            and min(later) - early[-1] > max(32, blend)):
        # These do not replace the measured exits used by other blend lengths.
        # The isolated analysis worker can probe them if it has spare runway.
        previous = early[-1]
        step = max(16, blend - 16)
        first_distant = min(later)
        for _ in range(min(2, len(later) - 1)):
            nearby = [offset for _,offset in possibilities
                      if previous + 16 <= offset <= previous + blend and offset < first_distant]
            if not nearby:
                break
            target = previous + step
            previous = min(nearby, key=lambda offset: (abs(offset - target), offset))
            bridge.append(previous)
    policy = {'offsets':sorted(ranked), 'spanBeats':span, 'blendBeats':blend,
              'medianRmsDb':round(median,2)}
    if bridge:
        policy['midtrackOffsets'] = tuple(bridge)
    if len(bridge) == 2 and first_distant-bridge[-1] > 3*blend:
        # Keep both near windows. An additional farther window is useful only
        # when the far fallback still leaves a large gap after those proofs.
        prior = bridge[-1]
        later_bridge = [offset for _,offset in possibilities
                        if prior+blend <= offset <= prior+2*blend and offset < first_distant]
        if later_bridge:
            target = prior+3*blend/2
            policy['laterMidtrackOffset'] = min(later_bridge,key=lambda offset:(abs(offset-target),offset))
    return policy

def first_successor_offsets(offsets, span, blend, following_seconds, tempo):
    """Probe an early entry, a cadence-near outro, and a reserve outro first."""
    if not offsets:
        return ()
    target = offsets[0] + following_seconds * tempo / 60 - span
    shift = max(0,blend-16)
    ready = sorted(offsets,key=lambda offset:(max(0,offset-target,target-offset-shift),
                                             abs(offset-target),offset))
    return tuple(dict.fromkeys((offsets[0],ready[0],offsets[-1],*offsets[:2],
                               *ready[1:2],*offsets[-2:-1],*offsets)))


def _bar_features(rows, start, end, beats):
    """Compact four-beat evidence bounded to a replayed cue window."""
    count = beats // 4
    if not 4 <= count <= 32:
        return []
    edges = [row['seconds'] for row in rows]
    result = []
    for index in range(count):
        left = start + (end - start) * index / count
        right = start + (end - start) * (index + 1) / count
        first = max(0, bisect_right(edges, left) - 1)
        last = bisect_right(edges, right)
        try:
            values = window_stats(rows[first:last], left, right)
        except (ValueError, IndexError):
            return []
        result.append(values)
    return result


def bass_bars(rows, start, end, beats):
    return [[bar[key] for key in ('rmsDb', 'bassDb', 'silentFraction')]
            for bar in _bar_features(rows, start, end, beats)]


def cue_supports_bass(outgoing, incoming):
    args = (outgoing, incoming, outgoing['exitBeat'], incoming['entryBeat'], 16)
    return bool(swap_for_cues(*args) or support_swap_for_cues(*args))


def supported_bass_gap(outgoing, incoming):
    if support_swap_for_cues(outgoing, incoming, outgoing['exitBeat'], incoming['entryBeat'], 16):
        return bass_transfer_gap(outgoing, incoming)
    return math.inf


def bass_entry_probe(evidence, rows, anchor, anchor_time, bpm, target_bpm, seconds, span, outgoing, current):
    """Shortlist one handoff from audio; admission still needs native replay."""
    if span < BASS_CUE_MIN_RUNWAY_BEATS or not outgoing:
        return None
    pairs = [(left, right) for left in outgoing for right in current]
    if any(cue_supports_bass(left, right) for left, right in pairs):
        return None
    baseline = min((bass_transfer_gap(left, right) for left, right in pairs), default=math.inf)
    if not math.isfinite(baseline):
        return None
    seen = {cue['offsetBeats'] for cue in current}
    period = 60 / bpm
    choices = []
    for reduction in BASS_CUE_BODY_REDUCTIONS:
        policy = propose_offsets(evidence, rows, anchor_time, bpm, target_bpm, seconds, span_beats=span-reduction)
        for offset in policy['offsets']:
            if offset in seen:
                continue
            at = anchor_time + offset * period
            incoming = {'entryBeat': anchor + offset,
                        'bassBars': {'entry': bass_bars(rows, at, at + 16 * period, 16)}}
            gap = min(supported_bass_gap(left, incoming) for left in outgoing)
            if gap + BASS_CUE_IMPROVEMENT_DB <= baseline:
                choices.append((gap, reduction, offset, policy))
    if not choices:
        return None
    _, _, offset, policy = min(choices, key=lambda row: row[:3])
    return offset, policy, baseline


def _cue_bands(rows, entry, intro_end, exit_at, end, beats):
    local = {'entry':_bar_features(rows, entry, intro_end, beats),
             'exit':_bar_features(rows, exit_at, end, beats)}
    return {'bassBars': {edge:[[bar[key] for key in ('rmsDb', 'bassDb', 'silentFraction')] for bar in bars]
                         for edge,bars in local.items()},
            'highBars': {edge:[bar['highDb'] for bar in bars] for edge,bars in local.items()}}


def with_band_evidence(track, rows):
    """Add band windows to saved fixed-grid cues after their source digest was verified."""
    if track.get('variableTempo') is not False:
        return track
    cues = []
    for cue in track.get('cueCandidates', ()):
        if cue.get('replayVerified') is True and 'highBars' not in cue:
            fields = tuple(cue.get(key) for key in ('entrySeconds','introEndSeconds','exitSeconds','endSeconds'))
            beats = cue.get('maxBlendBeats')
            if (all(type(value) in (int,float) and math.isfinite(value) for value in fields)
                    and 0 <= fields[0] < fields[1] <= fields[2] < fields[3]
                    and type(beats) is int and beats in (16,32,64,128)):
                bands = _cue_bands(rows,*fields,beats)
                if all(bands['highBars'].values()):
                    cue = {**cue,**bands}
        cues.append(cue)
    return {**track,'cueCandidates':cues} if cues else track


def combine_verified_exit(source, entry, exit_cue):
    """Keep the same replayed entrance and adopt a measured outro on the same grid."""
    if source.get('variableTempo') is not False:
        return None
    span = exit_cue['exitBeat'] - entry['entryBeat']
    if abs(span-round(span/4)*4) > .15:
        return None
    try:
        rows = measured_rows(source)
        body = window_stats(rows,entry['entrySeconds'],exit_cue['endSeconds'])
    except (OSError,ValueError):
        return None
    exit_fields = ('exitBeat','exitSeconds','endBeat','endSeconds','exit','exitChangeDb','exitBassChangeDb')
    combined = {**entry,**{key:exit_cue[key] for key in exit_fields},'body':body,'spanBeats':round(span),
                'id':fingerprint([VERSION,source['id'],entry['id'],exit_cue['id']])[:20],
                'entrySourceId':entry['id'],'exitSourceId':exit_cue['id']}
    combined.pop('exitReplayVerified',None)
    if exit_cue.get('exitReplayVerified') is True:
        combined['exitReplayVerified'] = True
    for field in ('bassBars','highBars'):
        if field in entry and field in exit_cue:
            combined[field] = {'entry':entry[field]['entry'],'exit':exit_cue[field]['exit']}
        else:
            combined.pop(field,None)
    return combined


def candidate(evidence, rows, native, policy):
    """native holds readbacks, not guessed milliseconds or model timestamps."""
    entry, exit_at, end = native['entrySeconds'], native['exitSeconds'], native['endSeconds']
    first_blend_end = native['introEndSeconds']
    if not entry < first_blend_end <= exit_at < end <= evidence['duration']:
        raise ValueError('Native cue positions are not in a usable order.')
    a=window_stats(rows,entry,first_blend_end)
    b=window_stats(rows,exit_at,end)
    before=window_stats(rows,max(entry,exit_at-(end-exit_at)),exit_at)
    body=window_stats(rows,entry,end)
    # Native fluid-grid timing can differ from the initial estimate. Reject a
    # candidate that became silent or left its measured bounds after readback.
    if a['rmsDb'] < max(-40,policy['medianRmsDb']-7) or a['silentFraction'] > .02 or b['silentFraction'] > .05:
        raise ValueError('The native cue lands in a low-signal region.')
    if a['highDb']-a['rmsDb'] < -31 or a['levelVariationDb'] > 9:
        raise ValueError('The native cue lacks a stable, broadband entrance.')
    bass = {}
    if evidence.get('variableTempo') is False:
        # Interpolation from the replayed endpoints is valid on a fixed grid.
        bass = _cue_bands(rows,entry,first_blend_end,exit_at,end,policy['blendBeats'])
    return {'id': fingerprint([VERSION,evidence['id'],evidence['energyMap']['reportDigest'],native])[:20],
            **{k:round(v,6) for k,v in native.items()},
            'spanBeats':policy['spanBeats'],'maxBlendBeats':policy['blendBeats'],
            'recordingDuration':evidence['duration'],
            'entry':a,'exit':b,'body':body,
            **bass,
            'exitChangeDb':round(b['rmsDb']-before['rmsDb'],2),
            'exitBassChangeDb':round(b['bassDb']-before['bassDb'],2),
            'gridSource':'VirtualDJ paused seek and readback',
            'phraseConfidence':'estimated','vocals':'unknown'}


def attach_candidates(report, candidates, seconds, target_bpm, tempo_targets=None, max_pitch=8):
    result=copy.deepcopy(report)
    for track in result['tracks']:
        track['cueCandidates']=candidates.get(track['id'],[])
    result.update(cueVersion=VERSION,secondsBetweenEntries=seconds,targetBpm=target_bpm)
    result.update(tempoVersion=tempo_planner.VERSION,tempoTargets=tempo_targets,maxPitchPercent=max_pitch)
    result['fingerprint']=fingerprint(result['tracks'])
    return result


def prefer_supported_bass_cues(review, report, order, seconds, style):
    """Adjust only un-applied four-bar requests and recompile the whole result."""
    if review.get('decision') != 'propose' or review.get('appliedToPlayback'):
        return report, review
    revised_report = copy.deepcopy(report)
    tracks = revised_report['tracks']
    selections = copy.deepcopy(review['selections'])
    transitions = copy.deepcopy(review['transitions'])
    adjustments = {}
    for index, transition in enumerate(transitions, 1):
        option = tracks[index].get('bassCueAlternative')
        if not option or transition['blendBeats'] != 16 or transition['technique'] == 'short-handoff':
            continue
        outgoing = next(c for c in tracks[index-1]['cueCandidates'] if c['id']==selections[index-1]['candidateId'])
        current = next(c for c in tracks[index]['cueCandidates'] if c['id']==selections[index]['candidateId'])
        option['bassMatchOriginalCueId'] = current['id']
        if not bass_choice_valid(outgoing, current, option, tracks[index-1]['id']):
            continue
        before, after = bass_transfer_gap(outgoing, current), bass_transfer_gap(outgoing, option)
        adjustments[option['id']] = {'fromId':tracks[index-1]['id'],'toId':tracks[index]['id'],
                                     'originalCueId':current['id'],'modelReason':transition['reason']}
        tracks[index]['cueCandidates'].append(tracks[index].pop('bassCueAlternative'))
        note = f'The replay-verified cue at {option["entrySeconds"]:.3f}s narrows the measured bass gap from {before:.1f} to {after:.1f} dB.'
        selections[index] = {**selections[index], 'candidateId':option['id'], 'reason':note}
        transition['reason'] = note
    if not adjustments:
        return report, review
    revised_report['fingerprint'] = fingerprint(tracks)
    revised = {**review, 'selections':selections, 'transitions':transitions, 'bassCueAdjustments':adjustments,
               'analysisFingerprint':revised_report['fingerprint'],
               'summary':'The plan uses replay-verified cues and closer measured bass levels for the adjusted handoffs. Listening is still needed to judge phrasing.'}
    try:
        compile_plan(revised, revised_report, order, seconds, style)
    except ValueError:
        return report, review
    return revised_report, revised


def bass_choice_valid(outgoing, original, alternative, predecessor_id):
    if (original is None or alternative.get('bassMatchFromTrackId') != predecessor_id
            or alternative.get('replayVerified') is not True or alternative.get('exitReplayVerified') is not True
            or original.get('bassMatchFromTrackId') or cue_supports_bass(outgoing, original)
            or original['spanBeats']-alternative['spanBeats'] not in BASS_CUE_BODY_REDUCTIONS):
        return False
    if (abs(alternative['exitBeat']-original['exitBeat']) > .15
            or abs(alternative['exitSeconds']-original['exitSeconds']) > .2
            or abs(alternative['endBeat']-original['endBeat']) > .15
            or abs(alternative['endSeconds']-original['endSeconds']) > .2):
        return False
    base_gap = bass_transfer_gap(outgoing, original)
    return (math.isfinite(base_gap)
            and supported_bass_gap(outgoing, alternative) + BASS_CUE_IMPROVEMENT_DB <= base_gap
            and measured_blend.band_profile(outgoing, alternative, 16) is not None)


def compile_plan(review, report, order, seconds, style='phrase'):
    if style != 'phrase':
        raise ValueError('Choose genre-aware EQ mixing before applying an analyzed plan.')
    if (review.get('decision')!='propose' or review.get('analysisFingerprint')!=report.get('fingerprint')
            or report.get('cueVersion')!=VERSION or review.get('secondsBetweenEntries')!=seconds
            or report.get('secondsBetweenEntries')!=seconds):
        raise ValueError('The mix plan is held or stale. Prepare and plan this exact set again.')
    ids=[t['id'] for t in order]
    if ids != [t['id'] for t in report['tracks']]:
        raise ValueError('The track order changed after analysis.')
    selections=review.get('selections',[])
    transitions=review.get('transitions',[])
    if len(selections)!=len(ids) or len(transitions)!=len(ids)-1:
        raise ValueError('The AI plan does not cover the whole set.')
    cues=[]
    for selected,track,source in zip(selections,order,report['tracks']):
        if selected.get('trackId')!=track['id']:
            raise ValueError('The AI plan changed a recording identity.')
        cue=next((c for c in (source.get('cueCandidates') or ())
                  if isinstance(c,dict) and c.get('id')==selected.get('candidateId')),None)
        if not cue:
            raise ValueError('The AI plan cited a cue absent from this recording.')
        if cue.get('trackId',track['id'])!=track['id']:
            raise ValueError('The selected cue belongs to a different recording.')
        if cue.get('replayVerified') is not True:
            raise ValueError('The selected cue has not passed native replay verification.')
        if not source.get('energyMap') or source['energyMap'].get('coverage')!=1:
            raise ValueError('The whole-track analysis is no longer available.')
        cues.append({'trackId':track['id'],'reason':selected.get('reason',''),**copy.deepcopy(cue)})
    if cues[0].get('bassMatchFromTrackId'):
        raise ValueError('A paired bass cue cannot open a set.')
    recipes=[]
    for i,(row,a,b) in enumerate(zip(transitions,order,order[1:])):
        if row.get('fromId')!=a['id'] or row.get('toId')!=b['id']:
            raise ValueError('The AI plan changed a transition identity.')
        beats=row.get('blendBeats')
        if type(beats) is not int or beats not in (8,16,32,64,128) or beats > min(cues[i]['maxBlendBeats'],cues[i+1]['maxBlendBeats']):
            raise ValueError('The AI overlap exceeds the measured cue windows.')
        recipe=transition_recipe(a,b,style,seconds,report['targetBpm'])
        technique=row.get('technique')
        if technique not in ('bass-swap','restrained-bass-swap','short-handoff'):
            raise ValueError('The AI requested an unsupported technique.')
        if technique=='short-handoff' and beats>16:
            raise ValueError('A short handoff must use four bars or less.')
        incoming = cues[i+1]
        paired_bass = incoming.get('bassMatchFromTrackId')
        if paired_bass:
            original = next((cue for cue in report['tracks'][i+1]['cueCandidates']
                             if cue['id']==incoming.get('bassMatchOriginalCueId')),None)
            if (beats!=16 or technique=='short-handoff'
                    or not bass_choice_valid(cues[i],original,incoming,a['id'])):
                raise ValueError('The paired bass cue cannot fit this handoff.')
        label={'bass-swap':'Bass swap','restrained-bass-swap':'Restrained bass swap','short-handoff':'Short handoff'}[technique]
        # Preserve the paid model response. Local execution policy bounds it;
        # key compatibility alone must never authorize competing lead parts.
        adjustment='One lead at a time: use ready native stems, otherwise a restricted midrange handoff. Vocal phrase boundaries remain unverified.'
        recipe.update(technique=technique,label=label,modelReason=row.get('reason',''),
                      executionAdjustment=adjustment,reason=(row.get('reason','')+' '+adjustment).strip(),
                      fadeBeats=beats,tonalOverlap=False,phraseBeats=4,
                      basis='AI selection from measured native cue candidates')
        if technique != 'short-handoff' and (profile := measured_blend.band_profile(cues[i],cues[i+1],beats)):
            recipe['bandProfile'] = profile
        if paired_bass:
            audit = (review.get('bassCueAdjustments') or {}).get(incoming['id'],{})
            recipe.update(basis='Local paired bass selection and reviewed native cue plan',
                          cueSelectionSource='local-measured-bass', modelReason=audit.get('modelReason',''))
        recipes.append(recipe)
    result={'version':VERSION,'analysisFingerprint':report['fingerprint'],
            'secondsBetweenEntries':seconds,'orderIds':ids,'targetBpm':report['targetBpm'],
            'selections':cues,'transitions':recipes,'source':review.get('source','OpenAI'),
            'model':review.get('model'),'summary':review.get('summary',''),
            'musicalAcceptance':'not-auditioned','applied':False}
    if report.get('tempoVersion')==tempo_planner.VERSION:
        tempo_cues = cues
        if exits := report.get('playlistDepartureExits'):
            from hyphy_engine.playlists import usable_departure_exit

            tempo_cues = cues.copy()
            frozen = report.get('frozenTempo') or ()
            for i,cue in enumerate(cues):
                if not (exit_id:=exits.get(cue['trackId'])):
                    continue
                source = report['tracks'][i]
                exit_cue = next((c for c in (source.get('cueCandidates') or ())
                                 if isinstance(c,dict) and c.get('id')==exit_id),None)
                if (i>=len(recipes) or i>=len(frozen) or not frozen[i]['durationBeats'] or exit_cue is None
                        or not usable_departure_exit(source['id'],exit_cue,cue,recipes[i]['fadeBeats'],cue['exitBeat'])):
                    raise ValueError('The measured later playlist exit is no longer verified.')
                # Only the tempo planner gets the extra verified space. The
                # incoming selection and both mix bindings retain their cues.
                tempo_cues[i] = {**cue,'exitBeat':exit_cue['exitBeat']}
            result['playlistDepartureExits'] = copy.deepcopy(exits)
        result['tempoSchedule']=tempo_planner.schedule(order,tempo_cues,recipes,report['targetBpm'],
            report.get('maxPitchPercent',8),report.get('tempoTargets'),report.get('frozenTempo'),
            shared_tempo_seconds=seconds if report.get('entryCadence') else None)
        if report.get('entryCadence') and not report.get('tempoTargets') and not report.get('frozenTempo'):
            launch = result['tempoSchedule'][0]['fromBpm']
            if launch != round(result['targetBpm'], 6):
                result['targetBpm'] = launch
    result['id']=fingerprint(result)
    return result


UNFIT='That window does not fit the planned tempo or blend.'


def window_choices(choices, ids, evidence, protected, transitions):
    """Check the planner's mix-window picks against what the engine measured.

    A pick is used only for a queued recording that is not playing or cued,
    naming by exact ID one of its replay-verified windows that can carry the
    blends planned either side of it. Everything else is refused with a plain
    reason and the engine keeps its own window. Returns (picks by track, report).
    """
    picked={};ignored=[]
    for row in choices if isinstance(choices,list) else []:
        if not isinstance(row,dict):continue
        track=row.get('trackId');wanted=row.get('windowId');reason=None
        if not isinstance(track,str) or track not in ids:reason='That record is not in the queue.'
        elif track in picked:reason='A window was already chosen for that record.'
        elif ids.index(track)<protected:reason='That record is already playing or cued.'
        else:
            cue=next((c for c in (evidence.get(track) or {}).get('cueCandidates',[])
                      if isinstance(wanted,str) and wanted and c.get('id')==wanted),None)
            at=ids.index(track)
            beside=[transitions[i] for i in (at-1,at) if 0<=i<len(transitions) and isinstance(transitions[i],dict)]
            limit=(cue or {}).get('maxBlendBeats')
            if not cue or cue.get('bassMatchFromTrackId'):reason='That is not one of this recording’s measured windows.'
            elif cue.get('replayVerified') is not True:reason='That window has not passed replay verification.'
            elif type(limit) is not int:reason=UNFIT
            elif any(type(b.get('blendBeats')) is int and b['blendBeats']>limit for b in beside):
                reason='That window is too short for the planned blend.'
        if reason:ignored.append({'trackId':track if isinstance(track,str) else '','reason':reason})
        else:picked[track]={'trackId':track,'candidateId':cue['id'],'reason':str(row.get('reason',''))[:400]}
    return picked,{'applied':list(picked),'ignored':ignored}


def with_choices(build, picked, told):
    """Build the plan with the picks; if it cannot be built with them, build it without.

    A window can pass every check above and still not fit the tempo route or
    the handoff the plan needs. The engine's own windows are always the fallback.
    """
    if picked:
        try:return build(picked),told
        except (ValueError,KeyError,TypeError,ArithmeticError):
            told={'applied':[],'ignored':told['ignored']+[{'trackId':track,'reason':UNFIT} for track in picked]}
    return build({}),told


def revise_prepared_queue(snapshot, order, transitions, reason, protected, tempo_targets=None, cue_choices=None):
    """Compile a new future order using only already verified, selected cues.

    No timestamps are guessed and no new audio is decoded. Unmeasured tracks
    return None so they remain explicitly staged instead of entering playback.
    """
    old=snapshot.get('executionPlan');report=snapshot.get('analysis');review=snapshot.get('aiReview')
    if not old or not old.get('applied') or not report or not review:return None
    ids=[t['id'] for t in order];old_ids=old['orderIds']
    if ids[:protected]!=old_ids[:protected]:raise ValueError('The playing and cued prefix changed.')
    cues={s['trackId']:s for s in old['selections']}
    evidence={t['id']:t for t in report['tracks']}
    if any(i not in cues or i not in evidence for i in ids):return None
    if not isinstance(transitions,list) or len(transitions)!=len(ids)-1:
        raise ValueError('The queue needs a measured transition decision for each new pair.')
    selected={s['trackId']:s for s in review['selections']}
    revised_report=copy.deepcopy(report);revised_report['tracks']=[copy.deepcopy(evidence[i]) for i in ids]
    revised_report['tempoTargets']=tempo_targets
    revised_report['entryCadence']=copy.deepcopy(snapshot.get('entryCadence'))
    if protected:revised_report['targetBpm']=old['targetBpm']
    if old.get('tempoSchedule'):revised_report['frozenTempo']=copy.deepcopy(old['tempoSchedule'][:protected])
    revised_report['fingerprint']=fingerprint(revised_report['tracks'])
    revised_review=copy.deepcopy(review)
    fixed=copy.deepcopy(transitions)
    # These transitions are already scheduled or audible. A new model response
    # may steer only after the frozen prefix, even if it proposes other values.
    fixed[:max(0,protected-1)]=copy.deepcopy(review['transitions'][:max(0,protected-1)])
    picked,told=window_choices(cue_choices,ids,evidence,protected,fixed)
    def build(picks):
        review=copy.deepcopy(revised_review)
        review.update(selections=[copy.deepcopy(picks.get(i) or selected[i]) for i in ids],transitions=copy.deepcopy(fixed),
                      analysisFingerprint=revised_report['fingerprint'],summary=reason,
                      source='AI queue revision using verified cues')
        plan=compile_plan(review,revised_report,order,snapshot['secondsPerTrack'],snapshot['mixStyle'])
        return {'analysis':revised_report,'aiReview':review,'executionPlan':plan}
    result,told=with_choices(build,picked,told)
    if cue_choices:result['cueChoices']=told
    return result


def complete_background_queue(snapshot, order, measured, reason, protected, transitions=None, tempo_targets=None,
                              standing_style=None, cue_choices=None, *, fit_provisional_tail=False, playlist_departure=False):
    """Fit the queue with the planner's window choices; without them if they cannot be fitted."""
    arguments=(snapshot,order,measured,reason,protected,transitions,tempo_targets,standing_style)
    if not cue_choices:return _background_fit(*arguments,fit_provisional_tail=fit_provisional_tail,
                                              playlist_departure=playlist_departure)
    try:return _background_fit(*arguments,cue_choices=cue_choices,fit_provisional_tail=fit_provisional_tail)
    except (ValueError,KeyError,TypeError,ArithmeticError):
        # The engine's own windows are always the fallback; a failure that is
        # not about the choices is raised again here, exactly as before.
        result=_background_fit(*arguments)
        tracks=list(dict.fromkeys(row.get('trackId') for row in cue_choices if isinstance(row,dict) and isinstance(row.get('trackId'),str))) if isinstance(cue_choices,list) else []
        result['cueChoices']={'applied':[],'ignored':[{'trackId':track,'reason':UNFIT} for track in tracks]}
        return result


def _verified_cadence_error(plan, index, exits, interval, *, fade_beats=None, ramp_margin=0, wall_clock=False):
    from hyphy_engine.copilot_commands import HANDOFF_LEAD_BEATS, NoVerifiedHandoff, verified_outro

    row = plan['tempoSchedule'][index]
    cue = plan['selections'][index]
    entry = cue['entryBeat']
    bpm = row['toBpm']
    incoming = plan['transitions'][index-1]['fadeBeats'] if index else 0
    earliest = entry + max(incoming + HANDOFF_LEAD_BEATS,
                           row['startOffsetBeats'] + row['durationBeats'] + row['settleBeats']
                           + (ramp_margin if row['durationBeats'] else 0))
    target = entry + interval * bpm / 60
    if fade_beats is None:
        fade_beats = plan['transitions'][index]['fadeBeats']
    if cue['maxBlendBeats'] < fade_beats:
        return math.inf
    try:
        exit_cue = verified_outro(exits, earliest, target, fade_beats, allow_bar_shift=True)
    except NoVerifiedHandoff:
        return math.inf
    if wall_clock and row['durationBeats']:
        span = exit_cue['exitBeat']-entry
        return max(abs(tempo_planner.ramp_seconds(row,span,start_delay=delay)-interval)
                   for delay in (0,ramp_margin))
    return abs(exit_cue['exitBeat'] - target) * 60 / bpm


def _cadence_tempo_prefix(plan, report, order, *, eligible, retained, anchor):
    """Keep an optional ramp only when it fits the verified handoff cadence."""
    cadence = report.get('entryCadence')
    if not eligible or not cadence or report.get('tempoTargets') or any(interval not in (30,60) for interval in cadence):
        return None
    route = plan['tempoSchedule']
    frozen = len(report.get('frozenTempo') or ())
    through = None
    exits = {row['id']:row['cueCandidates'] for row in report['tracks']}

    def cadence_error(candidate, index, *, wall_clock=False):
        interval = cadence_interval(cadence,index,anchor)
        return _verified_cadence_error({**plan,'tempoSchedule':candidate},index,exits[order[index]['id']],interval,
                                      ramp_margin=tempo_planner.LATE_START_TOLERANCE_BEATS,wall_clock=wall_clock)

    def previews(candidate, index):
        return cadence_error(candidate,index),cadence_error(candidate,index,wall_clock=True)

    def preserves_downstream_exits(candidate, index):
        for downstream in range(index+1,len(order)-1):
            before, after = previews(route,downstream),previews(candidate,downstream)
            if max(before) <= TIMED_CUE_FIT_SECONDS < max(after):
                return False
            if any(math.isfinite(old) and not math.isfinite(new) for old,new in zip(before,after)):
                return False
        return True

    for index, track in enumerate(order[frozen:-1],start=frozen):
        row = route[index]
        if track['id'] not in eligible or not row['durationBeats']:
            continue
        nominal = cadence_error(route,index)
        clock_late = cadence_error(route,index,wall_clock=True) > TIMED_CUE_FIT_SECONDS
        if nominal <= TIMED_CUE_FIT_SECONDS and not clock_late:
            continue
        flat = {**row,'toBpm':row['fromBpm'],'startOffsetBeats':0,'durationBeats':0,
                'reason':'Hold the entry tempo for an on-time verified handoff.'}
        options = []
        if clock_late:
            direction = math.copysign(1,row['toBpm']-row['fromBpm'])
            for duration in (row['durationBeats']-4,row['durationBeats']-8):
                if duration >= 4:
                    bpm = round(row['fromBpm']+direction*duration*tempo_planner.BPM_PER_BEAT,6)
                    options.append({**row,'toBpm':bpm,'durationBeats':duration,
                                    'reason':'Shorten the tempo ramp to keep the verified handoff on time.'})
        for replacement in (*options,flat):
            try:
                candidate = tempo_planner.schedule(order,plan['selections'],plan['transitions'],plan['targetBpm'],
                                                   row['maxPitchPercent'],frozen=[*route[:index],replacement])
            except ValueError:
                continue
            if max(previews(candidate,index)) > TIMED_CUE_FIT_SECONDS:
                continue
            # Keep any downstream locked or operator tempo row exactly as compiled.
            if any(row['trackId'] in retained and row != candidate[i] for i,row in enumerate(route)):
                continue
            # Keep a measured exit available even if it already misses cadence.
            if not preserves_downstream_exits(candidate,index):
                continue
            route,through = candidate,index+1
            break
    return route[:through] if through is not None else None


def _short_overlap_bars(cue, edge):
    """Two decoded bars on the cue's replay-verified, fixed native grid."""
    measured = cue.get('bassBars')
    bars = measured.get(edge) if isinstance(measured,dict) else None
    if not isinstance(bars,(list,tuple)) or len(bars) < 2:
        return None
    first_two = bars[:2]
    if any(not isinstance(bar,(list,tuple)) or len(bar) != 3
           or any(type(value) not in (int,float) or not math.isfinite(value) for value in bar)
           or not 0 <= bar[2] <= 1
           for bar in first_two):
        return None
    return first_two


def _supported_short_entries(outgoing, current, entries):
    reference = _short_overlap_bars(outgoing,'exit')
    original = _short_overlap_bars(current,'entry')
    if reference is None or original is None:
        return ()

    def deficit(bars):
        return tuple(max(0, previous[0]-incoming[0]) for previous,incoming in zip(reference,bars,strict=True))

    initial = deficit(original)
    if not any(initial):
        return ()
    choices = []
    for cue in entries:
        bars = _short_overlap_bars(cue,'entry')
        if bars is None or any(new[2]>old[2] for new,old in zip(bars,original,strict=True)):
            continue
        delta = deficit(bars)
        if delta != initial and all(new<=old for new,old in zip(delta,initial,strict=True)):
            choices.append((max(delta),sum(delta),abs(cue['entryBeat']-current['entryBeat']),cue))
    return tuple(row[-1] for row in sorted(choices,key=lambda row:row[:3]))


def _background_fit(snapshot, order, measured, reason, protected, transitions=None, tempo_targets=None,
                    standing_style=None, cue_choices=None, *, fit_provisional_tail=False, playlist_departure=False):
    """Keep the agent's selection; fit verified cues locally without a paid call.

    This transparent fallback is signal-based, not another model decision or
    vocal classifier. It never changes an already cued/armed selection.
    """
    preferred_beats=16
    if standing_style is not None:
        from hyphy_engine.dj_settings import style_context
        # Unknown lead activity keeps the existing conservative ceiling. A
        # short preference can tighten it; a long preference cannot bypass it.
        preferred_beats=min(16,style_context(standing_style)['preferredBlendBeats'])
    old=snapshot['executionPlan'];report=copy.deepcopy(snapshot['analysis'])
    if protected:report['targetBpm']=old['targetBpm']
    evidence={t['id']:copy.deepcopy(t) for t in report['tracks']}
    evidence.update({t['id']:copy.deepcopy(t) for t in measured})
    review=copy.deepcopy(snapshot['aiReview']);selected={s['trackId']:s for s in review['selections']}
    ids=[t['id'] for t in order]
    if ids[:protected]!=old['orderIds'][:protected]:raise ValueError('The protected queue changed during background preparation.')
    offered = [None] * (len(order)-1)
    if transitions and len(transitions) == len(offered):
        for i, (row, outgoing, incoming) in enumerate(zip(transitions, order, order[1:])):
            if (i >= protected-1 and isinstance(row, dict)
                    and row.get('fromId') == outgoing['id'] and row.get('toId') == incoming['id']):
                offered[i] = row
    picked,told=window_choices(cue_choices,ids,evidence,protected,offered)
    policy = snapshot.get('setlist') or {}
    retained = set(policy.get('lockedIds', ())) | set(snapshot.get('setPins', ()))
    committed_sources = policy.get('sourceById', {})
    staged_sources = (snapshot.get('queuedUpdate') or {}).get('sourceById', {})
    for sources in (committed_sources, staged_sources):
        retained.update(track_id for track_id, source in sources.items() if source == 'operator')
    sources = {**committed_sources, **staged_sources}
    cadence = snapshot.get('entryCadence')
    cadence_anchor = snapshot.get('entryCadenceAnchor', 0)
    # Protect a cued successor only when it exists in the current plan. A solo
    # opener has no incoming cue to freeze in the first staged revision.
    protected_cues = (max(protected,min(len(old['orderIds']),snapshot.get('index',-1)+2))
                      if snapshot.get('active') else protected)
    committed_cues = {row['trackId']:row['id'] for row in old.get('selections',())} if fit_provisional_tail else {}
    last_index = len(order)-1
    alternatives = {}
    short_entries = set()
    chosen=[];cues=[]
    for i,track in enumerate(order):
        source=evidence.get(track['id'])
        if not source:raise ValueError('A queued recording is not measured yet.')
        previous=picked.get(track['id']) or selected.get(track['id'])
        candidates=[c for c in source.get('cueCandidates',[]) if c.get('replayVerified')
                    and (not c.get('bassMatchFromTrackId') or previous and c['id']==previous['candidateId'])]
        if not candidates:raise ValueError('No replay-verified cue for a queued recording.')
        cue=next((c for c in candidates if previous and c['id']==previous['candidateId']),None)
        can_fit_tail = (fit_provisional_tail and cadence and snapshot.get('rollingQueue')
                        and i >= protected_cues and sources.get(track['id']) == 'planner'
                        and track['id'] not in retained and track['id'] not in picked)
        reconsider = (can_fit_tail and i < last_index and cue is not None
                      and previous.get('provisionalCadence') is True
                      and old['orderIds'][-1:] == [track['id']]
                      and committed_cues.get(track['id']) == cue['id'])
        new_tail = can_fit_tail and i == last_index and previous is None
        if cue is None or reconsider:
            def cost(c):
                before=cues[-1]['exit'] if cues else c['entry']
                continuity = measured_blend.overlap_penalty(cues[-1],c,preferred_beats) if cues else 0
                return (continuity + abs(c['entry']['rmsDb']-before['rmsDb']) + .4*abs(c['entry']['bassDb']-before['bassDb'])
                        + c['entry']['levelVariationDb'] + c['entry']['silentFraction']*100)
            if cadence:
                bpm = report['targetBpm']
                target = cadence_interval(cadence, i, cadence_anchor) * bpm / 60
                exits = [c['exitBeat'] for c in candidates if c['maxBlendBeats'] >= 8]
                if exits and snapshot.get('rollingQueue'):
                    # The first eligible exit targets the cadence. Keep a
                    # second measured exit available if discovery or decoding
                    # needs most of the early track's runway.
                    last_exit = max(exits)
                    reserve = [c for c in candidates if last_exit - c['entryBeat'] >= target + bpm * .75]
                    if not reserve:
                        reserve = [c for c in candidates if last_exit - c['entryBeat'] >= target + 16]
                    if reserve:
                        candidates = reserve
                if len(candidates) > 1 and protected <= i and track['id'] not in retained and (i < last_index or new_tail):
                    alternatives[i] = sorted(candidates, key=cost)
                    if (can_fit_tail and i and not offered[i-1] and (i == last_index or not offered[i])
                            and source.get('variableTempo') is False
                            and evidence[ids[i-1]].get('variableTempo') is False):
                        short_entries.add(i)
                def cadence_error(c):
                    return min((abs(exit_beat-c['entryBeat']-target) for exit_beat in exits
                                if exit_beat-c['entryBeat'] >= 16), default=math.inf)
                best_error = min(map(cadence_error, candidates))
                if math.isfinite(best_error):
                    candidates = [c for c in candidates if cadence_error(c) <= best_error + 4]
                    # Prefer a nearby alternative exit when the next load
                    # clears the exact target by only a few bars.
                    flexible = [c for c in candidates if any(4 <= beat-c['entryBeat']-target <= bpm/6 for beat in exits)]
                    if flexible:
                        candidates = flexible
            elif snapshot.get('rollingQueue'):
                usable=[c for c in candidates if c['maxBlendBeats']>=8]
                if usable:
                    last_exit=max(c['exitSeconds'] for c in usable)
                    reserve=[c for c in usable if last_exit-c['exitSeconds']>=45]
                    # An entrance near the end can exhaust every verified
                    # exit while the next record is still being prepared.
                    candidates=reserve or [min(usable,key=lambda c:c['exitSeconds'])]
            if cue is None:
                cue=min(candidates,key=cost)
                previous={'trackId':track['id'],'candidateId':cue['id'],
                    'reason':'Local measured cue fit: stable entrance, similar level and controlled bass overlap; vocals remain unknown.'}
                if new_tail:
                    # The successor is still unknown. This local choice may
                    # be reconsidered only before a later preload protects it.
                    previous['provisionalCadence'] = True
        if fit_provisional_tail and previous.get('provisionalCadence') is True and (i < last_index or not can_fit_tail):
            previous = {name:value for name,value in previous.items() if name != 'provisionalCadence'}
        if (not cadence and i > protected_cues and not offered[i-1]
                and ids[i-1] not in retained and ids[i-1] not in picked):
            outgoing = evidence[ids[i-1]]
            beats = min(preferred_beats, cues[-1]['maxBlendBeats'], cue['maxBlendBeats'])
            better = (measured_blend.better_exit(cues[-1],cue,outgoing['cueCandidates'],beats)
                      if outgoing.get('variableTempo') is False else None)
            if better is not None and (combined := combine_verified_exit(outgoing,cues[-1],better)):
                outgoing['cueCandidates'].append(combined)
                cues[-1] = combined
                chosen[-1].update(candidateId=combined['id'],reason='Nearby measured exit keeps the groove through the bass handoff.')
        chosen.append(copy.deepcopy(previous));cues.append(cue)
    report['tracks']=[evidence[i] for i in ids];report['fingerprint']=fingerprint(report['tracks'])
    report.update(tempoVersion=tempo_planner.VERSION,tempoTargets=tempo_targets,
                  maxPitchPercent=snapshot.get('maxTempoShift',8), entryCadence=copy.deepcopy(snapshot.get('entryCadence')))
    # Legacy fixed-tempo playback is also frozen; new tracks may ramp later.
    report['frozenTempo']=copy.deepcopy(old.get('tempoSchedule') or [
        {'trackId':t,'fromBpm':old['targetBpm'],'toBpm':old['targetBpm'],'startOffsetBeats':4,
         'durationBeats':0,'settleBeats':8,'maxPitchPercent':snapshot.get('maxTempoShift',8),'reason':'Protected fixed-tempo handoff.'}
        for t in old['orderIds']])[:protected]
    playlist_exits = dict(report.get('playlistDepartureExits') or {})

    def timed_blend_fit(outgoing,incoming,harmonic):
        level_gap = abs(outgoing['exit']['rmsDb']-incoming['entry']['rmsDb'])
        bass_gap = abs(outgoing['exit']['bassDb']-incoming['entry']['bassDb'])
        return harmonic and level_gap<=4 and bass_gap<=6,level_gap,bass_gap

    def build(cues, chosen):
        pairs=[]
        for i,(a,b) in enumerate(zip(order,order[1:])):
            if i<protected-1:pairs.append(copy.deepcopy(review['transitions'][i]));continue
            if offered[i]:pairs.append(copy.deepcopy(offered[i]));continue
            recipe=transition_recipe(a,b,snapshot['mixStyle'],snapshot['secondsPerTrack'],report['targetBpm'])
            # Blend length depends on the actual pair of measured cues.
            max_beats=min(cues[i]['maxBlendBeats'],cues[i+1]['maxBlendBeats'],preferred_beats)
            choices = (8, 16)
            reason_detail = ''
            if cadence:
                gradual,level_gap,bass_gap = timed_blend_fit(cues[i],cues[i+1],recipe['harmonicCompatible'])
                choices = (8, 16) if gradual else (8,)
                reason_detail = (f' Measured level gap {level_gap:.1f} dB, bass gap {bass_gap:.1f} dB.'
                                 + (' Both support a longer blend.' if gradual else ' Use a shorter overlap.'))
            beats=max((n for n in choices if n<=max_beats),default=0)
            if not beats:raise ValueError('Measured cue windows do not support a background handoff.')
            pairs.append({'fromId':a['id'],'toId':b['id'],'blendBeats':beats,'technique':'restrained-bass-swap',
                'reason':'Local measured transition. '+recipe['reason']+reason_detail})
        source = ('Saved playlist; local measured cue and transition planning' if snapshot.get('playlist')
                  else 'AI queue selection; local measured cue and transition planning')
        if playlist_departure:
            from hyphy_engine.playlists import fit_terminal_departure

            edge = pairs[protected-1]
            try:
                row, later_exit = fit_terminal_departure(snapshot,order[protected],edge['blendBeats'])
            except ValueError:
                if edge['blendBeats']<=8:
                    raise
                row, later_exit = fit_terminal_departure(snapshot,order[protected],8)
                edge.update(blendBeats=8,reason=edge['reason']+' The verified exit supports an eight-beat overlap.')
            report['frozenTempo'][protected-1] = row
            if row['durationBeats']:
                report['playlistDepartureExits'] = {**playlist_exits,
                    row['trackId']:later_exit or cues[protected-1]['id']}
        next_review = {**review, 'selections':chosen, 'transitions':pairs, 'analysisFingerprint':report['fingerprint'],
                       'missingEvidence':[], 'summary':reason, 'source':source}
        return next_review, compile_plan(next_review, report, order, snapshot['secondsPerTrack'], snapshot['mixStyle'])

    fitted_review, plan = build(cues, chosen)
    longer_entries = {}
    if alternatives:
        affected = range(max(0, protected-1), len(order)-1)
        provisional_fades = ()
        if last_index in alternatives:
            # Compare every proposed entrance against the same fade classes.
            # A longer fade is relevant only if a replayed outro can fit it.
            tail_exits = evidence[ids[last_index]]['cueCandidates']
            provisional_fades = tuple(fade for fade in (8,16) if fade <= preferred_beats and any(
                cue.get('replayVerified') is True and cue['maxBlendBeats'] >= fade
                and cue['endBeat']-cue['exitBeat']+1e-4 >= fade for cue in tail_exits))

        def error(candidate_plan, index, *, wall_clock=False):
            try:
                exits = evidence[ids[index]]['cueCandidates']
                interval = cadence_interval(cadence, index, cadence_anchor)
                margin = {'wall_clock':True,'ramp_margin':2} if wall_clock else {}
                if index == last_index:
                    return max((_verified_cadence_error(candidate_plan,index,exits,interval,fade_beats=fade,**margin)
                                for fade in provisional_fades), default=math.inf)
                return _verified_cadence_error(candidate_plan,index,exits,interval,**margin)
            except (KeyError, TypeError, ArithmeticError):
                return math.inf

        def choose_supported_entry(index, entries, width):
            nonlocal cues, chosen, fitted_review, plan, errors
            if not entries:
                return
            edge = index-1
            baseline_wall = {i:error(plan,i,wall_clock=True) for i in errors}
            for cue in entries:
                draft = cues.copy()
                draft[index] = cue
                pick_reason = ('Local measured cue fit: a verified entrance supports the sixteen-beat overlap.' if width==16
                               else 'Local measured cue fit: the opening bars better support the short overlap.')
                selections = chosen.copy()
                selections[index] = {**chosen[index], 'candidateId':cue['id'],'reason':pick_reason}
                try:
                    candidate_review, candidate_plan = build(draft,selections)
                except ValueError:
                    continue
                previous, revised = plan['transitions'], candidate_plan['transitions']
                if any(new['fadeBeats'] != (width if i==edge else old['fadeBeats'])
                       for i,(new,old) in enumerate(zip(revised,previous,strict=True))):
                    continue
                # Only the new blend may change. Keep any following
                # departure bound to its original exit region and mix.
                previous_tempo, revised_tempo = plan['tempoSchedule'], candidate_plan['tempoSchedule']
                if width==16 and (revised[:edge]!=previous[:edge] or revised[index:]!=previous[index:]
                        or revised_tempo[:index]!=previous_tempo[:index] or revised_tempo[index+1:]!=previous_tempo[index+1:]
                        or any(revised_tempo[index][field]!=previous_tempo[index][field] for field in
                            ('fromBpm','toBpm','durationBeats'))
                        or index<last_index and any(cue[field]!=cues[index][field] for field in
                            ('exitBeat','exitSeconds','endBeat','endSeconds','maxBlendBeats'))):
                    continue
                fitted_errors = {i:error(candidate_plan,i) for i in errors}
                checked = (edge,index) if width==16 else (index,)
                if (any(fitted_errors[i]>TIMED_CUE_FIT_SECONDS for i in checked)
                        or any(value > errors[i]+.05 or errors[i] <= TIMED_CUE_FIT_SECONDS < value
                               for i,value in fitted_errors.items())):
                    continue
                wall = {i:error(candidate_plan,i,wall_clock=True) for i in baseline_wall}
                if (any(wall[i]>TIMED_CUE_FIT_SECONDS for i in checked)
                        or any(value > baseline_wall[i]+.05 or baseline_wall[i] <= TIMED_CUE_FIT_SECONDS < value
                               for i,value in wall.items())):
                    continue
                cues, chosen, fitted_review, plan = draft, selections, candidate_review, candidate_plan
                errors = fitted_errors
                return

        errors = {index:error(plan,index) for index in affected}
        for index, entries in alternatives.items():
            if index == last_index:
                errors[index] = error(plan,index)
            for cue in entries:
                if cue['id'] == cues[index]['id'] or errors[index] <= .05:
                    continue
                draft = cues.copy(); draft[index] = cue
                selections = chosen.copy(); selections[index] = {**chosen[index], 'candidateId':cue['id']}
                try:
                    candidate_review, candidate_plan = build(draft, selections)
                except ValueError:
                    continue
                fit = error(candidate_plan, index)
                old = errors[index]
                if fit > TIMED_CUE_FIT_SECONDS or (old <= TIMED_CUE_FIT_SECONDS and fit >= old-.05):
                    continue
                other_errors = {i:error(candidate_plan,i) for i in affected if i != index}
                if any(value > errors[i]+.05 or (errors[i] <= TIMED_CUE_FIT_SECONDS < value)
                       for i,value in other_errors.items()):
                    continue
                cues, chosen, fitted_review, plan = draft, selections, candidate_review, candidate_plan
                errors = {**other_errors, index:fit}
            if index not in short_entries or plan['transitions'][index-1]['fadeBeats'] != SHORT_EQ_FADE_BEATS:
                continue
            edge = index-1
            outgoing = ids[edge]
            choose_supported_entry(index,_supported_short_entries(cues[edge],cues[index],entries),8)
            if (preferred_beats==16 and edge>snapshot['index'] and sources.get(outgoing)=='planner'
                    and outgoing not in retained and outgoing not in picked and not snapshot.get('playlist')
                    and not tempo_targets and not snapshot.get('tempoTargets')
                    and cues[edge]['maxBlendBeats']>=16 and all(interval in (30,60) for interval in cadence)):
                harmonic = plan['transitions'][edge]['harmonicCompatible']
                longer = tuple(cue for cue in entries if cue['id']!=cues[index]['id'] and cue['maxBlendBeats']>=16
                               and timed_blend_fit(cues[edge],cue,harmonic)[0])[:2]
                if longer:
                    longer_entries[index] = longer
    if fit_provisional_tail and cadence and snapshot.get('rollingQueue') and not snapshot.get('tempoTargets'):
        eligible = {a['id'] for a,b in zip(order,order[1:])
            if all(sources.get(track['id'])=='planner' and track['id'] not in retained for track in (a,b))}
        tempo_prefix = _cadence_tempo_prefix(plan,report,order,eligible=eligible,retained=retained,anchor=cadence_anchor)
        if tempo_prefix is not None:
            # Store the selected measured route, not the authority to retime another revision.
            report['frozenTempo'] = tempo_prefix
            plan = compile_plan(fitted_review,report,order,snapshot['secondsPerTrack'],snapshot['mixStyle'])
    if longer_entries:
        # The optional tempo repair owns the finalized eight-beat plan. Fit
        # longer entrances against that exact route, including the next exit.
        errors = {i:error(plan,i) for i in errors}
        for index,entries in longer_entries.items():
            if plan['transitions'][index-1]['fadeBeats']==SHORT_EQ_FADE_BEATS:
                choose_supported_entry(index,entries,16)
    result={'analysis':report,'aiReview':fitted_review,'executionPlan':plan}
    if cue_choices:result['cueChoices']=told
    return result


def verify_receipts(report, *, read_features=None):
    """Check the exact local measurements again before paid planning or transport."""
    for track in report['tracks']:
        measured_rows(track, read_features=read_features) if read_features is not None else measured_rows(track)


def verified_overlap_end(analysis, track_id, window, *, extra_beats):
    end = window['endBeat']
    track = next((row for row in analysis.get('tracks', ()) if row['id'] == track_id), {})
    for cue in measured_outros(track):
        if cue['id'] != window['candidateId'] or cue.get('replayVerified') is not True:
            continue
        if cue['exitBeat'] <= window['mixAtBeat']:
            measured_end = min(cue['endBeat'], cue['exitBeat'] + cue['maxBlendBeats'])
            return max(end, min(end + extra_beats, measured_end))
    return end


def execution_window(cue, current, fade_beats, final=False):
    goal=cue['exitBeat']
    if current > goal-4:
        raise ValueError('The analyzed transition window was missed. Take over; no substitute cue was used.')
    end=goal+(0 if final else fade_beats)
    return {'entryBeat':cue['entryBeat'],'mixAtBeat':goal,'endBeat':end,
            'segmentBeats':end-cue['entryBeat'],'phraseBeats':4,
            'fadeBeats':0 if final else fade_beats,'basis':'measured-audio-candidate',
            'candidateId':cue['id'],'entrySeconds':cue['entrySeconds'],'exitSeconds':cue['exitSeconds']}
