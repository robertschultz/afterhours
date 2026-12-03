"""Identity-bound operator steering, without provider calls or transport writes.

The session's single OSC worker executes accepted changes. These pure helpers
only recognize explicit controls and choose from already measured recordings.
Holding does not synthesize a loop or invent another cue: the recorded audio
continues, and Go requires a replay-verified exit still ahead of the playhead.
"""
from hyphy_engine import deck_rotation
import copy
import math
import re
import time

from hyphy_engine import cue_planner


def intent(text):
    if not isinstance(text, str):
        return None
    request = text.strip().casefold().replace('’', "'")
    value = re.sub(r"[.!?]+$", "", request)
    value = re.sub(r'\b(?:um|uh)\b|[,;]', ' ', value)
    value = ' '.join(value.split())
    # Speech commonly contains a repeated lead-in. Match the entire imperative,
    # never a keyword inside a question, negation, or future instruction.
    value = re.sub(r'\b(\w+)(?:\s+\1)+\b', r'\1', value)
    value = re.sub(r'^(?:you )?(?:can|could|would|will) you (?:please )?', '', value)
    value = re.sub(r'^(?:okay |ok |yes |just |please )+', '', value)
    value = re.sub(r"^please\s+|,?\s+please$", "", value).strip()
    value = re.sub(r'^go ahead and ', '', value)
    if value == 'transition next':
        return None if '?' in request else 'go'
    phrases = {
        'hold': {'hold', 'hold it', 'hold the mix', 'wait', 'wait a sec', 'not yet'},
        'go': {'go', 'go now', 'go for it', 'bring it in', 'mix now', 'resume the mix',
               'mix it in', 'mix it in. go for it', 'mix into the next track',
               'next', 'next track', 'play the next track', 'skip to the next track',
               'play next', 'go to the next track', 'next song', 'play the next song',
               'start mixing into the next track', 'start mixing the next track',
               'transition to the next track', 'transition into the next track',
               'transition up to the next track', 'mix in the next track',
               'bring in the next track', 'start the next transition',
               'start the next mix', 'mix to the next track', 'transition now',
               'start transitioning to the next track', 'start transitioning into the next track',
               'beat match into the next track', 'beatmatch into the next track',
               'beat match the next track', 'beatmatch the next track'},
        'skip': {'skip', 'skip this pick', 'skip the next track', 'something else', 'another track'},
        'off': {'copilot off', 'turn copilot off', 'take over', 'takeover'},
        'on': {'copilot on', 'turn copilot on'},
        'resume': {'resume copilot', 'take back over', 'take over again', 'you take over',
               'copilot take over', 'take control back', 'resume automatic mixing'},
    }
    return next((name for name, values in phrases.items() if value in values), None)



def conversational_queue_action(text):
    """Identify the scope of a candidate operator directive for model review."""
    if not isinstance(text, str) or re.search(r'[?";“”‘’]|\b(?:if|unless|when|once|until|before|after|later|tomorrow|not|never)\b', text, re.I):
        return None
    value = ' '.join(text.casefold().strip().rstrip('.!').split())
    value = re.sub(r'^(?:(?:okay|ok|yes|please)[, ]+|(?:you can|could you|would you|go ahead and) )+', '', value)
    target = r'(?:the |this )?(?:queue|mix(?:ing)?|(?:next )?(?:mix|transition))'
    keep_playing = r'(?:,? (?:but |and )?(?:let|keep) (?:the |this |current )*(?:song|track|record|music|it) (?:keep )?(?:playing|play|continue))?'
    if re.fullmatch(rf'(?:hold|pause|wait on) {target}(?: for now)?{keep_playing}(?: please)?', value):
        return 'hold'
    if re.fullmatch(rf'(?:resume|continue|go back to|get back to|carry on|carry on with|pick back up) {target}(?: now)?(?: please)?', value):
        return 'resume'
    return None


def context(snapshot):
    index = snapshot.get('index', -1)
    return {'sessionId': snapshot.get('id'), 'startedAt': snapshot.get('startedAt'),
            'planId': (snapshot.get('executionPlan') or {}).get('id'), 'index': index,
            'trackIds': [t['id'] for t in snapshot.get('order', [])[max(0, index):max(0, index)+2]]}


def cadence_context(snapshot, *, index=None):
    """Bind the incumbent handoff and its successor, independent of refills."""
    index = snapshot.get('index', -1) if index is None else index
    plan = snapshot.get('executionPlan') or {}
    if (snapshot.get('active') is not True or not snapshot.get('entryCadence') or
            type(index) is not int or index < 0 or not isinstance(plan, dict) or not plan.get('applied')):
        return None
    collections = (snapshot.get('order') or (), plan.get('selections') or (), plan.get('tempoSchedule') or ())
    if any(not isinstance(value, (list, tuple)) for value in collections):
        return None
    protected = slice(index, index + 3)
    tracks, cues, tempos = (value[protected] for value in collections)
    if (len(tracks) != 3 or len(cues) != 3 or
            any(not isinstance(row, dict) for row in (*tracks, *cues, *tempos))):
        return None
    tempo_keys = ('trackId', 'fromBpm', 'toBpm', 'startOffsetBeats', 'durationBeats', 'settleBeats',
                  'maxPitchPercent')
    return {'sessionId': snapshot.get('id'), 'startedAt': snapshot.get('startedAt'), 'index': index,
            'trackIds': [track['id'] for track in tracks], 'cueIds': [cue.get('id') for cue in cues],
            'tempoRoute': [{key: row.get(key) for key in tempo_keys} for row in tempos],
            'selectionEpoch': (snapshot.get('copilot') or {}).get('selectionEpoch', 0),
            'cadenceRevision': snapshot.get('entryCadenceRevision')}


def check_context(snapshot, expected):
    if not isinstance(expected, dict) or expected != context(snapshot):
        raise ValueError('The set changed before this command arrived. No control was sent.')


def held_recording(snapshot):
    """Pause receipt, deck and recording expected by an explicit handback."""
    copilot = snapshot.get('copilot') or {}
    receipt = copilot.get('command') or {}
    tracks = context(snapshot)['trackIds']
    decks = (snapshot.get('telemetry') or {}).get('decks') or []
    if (snapshot.get('active') or snapshot.get('phase') != 'takeover' or copilot.get('mode') != 'off'
            or receipt.get('action') != 'off' or receipt.get('status') != 'confirmed'
            or not isinstance(receipt.get('id'), str) or not tracks
            or any(deck.get('playing') is not False for deck in decks)):
        return None
    lead = [deck for deck in decks if deck.get('id') == tracks[0] and deck.get('loaded') is True]
    return [receipt['id'], lead[0]['deck'], tracks[0]] if len(lead) == 1 else None


def rotation_of(decks):
    """The rotation these readings cover: A/B, or A to D in order. Anything else is not a set."""
    numbers = tuple(d.get('deck') for d in decks) if isinstance(decks, list) else ()
    return numbers if numbers in (deck_rotation.TWO, deck_rotation.FOUR) else None


def playing_pair(snapshot, now=None):
    telemetry = snapshot.get('telemetry') or {}
    sampled = telemetry.get('sampledAt')
    now = time.time() if now is None else now
    if (type(sampled) not in (int, float) or not math.isfinite(sampled)
            or not 0 <= now-sampled <= 3):
        raise ValueError('Fresh deck readings are required. No control was sent.')
    decks = telemetry.get('decks', [])
    playing = [d for d in decks if d.get('playing') is True]
    index = snapshot.get('index', -1)
    order = snapshot.get('order', [])
    rotation = rotation_of(decks)
    if rotation is None or len(playing) != 1 or not 0 <= index < len(order):
        raise ValueError('This control needs one playing deck outside a blend.')
    current = playing[0]
    if current.get('id') != order[index]['id'] or current.get('deck') not in rotation:
        raise ValueError('The playing recording changed. No control was sent.')
    incoming = next((d for d in decks if d.get('deck') == deck_rotation.following(current['deck'], rotation)), None)
    if not incoming or incoming.get('playing') is not False:
        raise ValueError('The incoming deck is not confirmed paused.')
    if index+1 < len(order) and incoming.get('id') != order[index+1]['id']:
        raise ValueError('The cued recording changed. No control was sent.')
    cross = telemetry.get('crossfader')
    if (type(cross) not in (int, float) or not math.isfinite(cross)
            or not 0 <= cross <= 1 or abs(cross-deck_rotation.crossfader_end(current['deck'])) > .02):
        raise ValueError('The incoming deck is not confirmed silent at the crossfader.')
    return current, incoming


def resumable(snapshot):
    """Only an owned manual set or a known pre-dispatch alignment stop.

    Older builds recorded alignment as a generic error. Catalog searches may
    clear lastError, so retain the latest error event as its recovery evidence.
    Unknown failures and unconfirmed cleanup never authorize transport.
    """
    if snapshot.get('resumeBlocked'):
        return False
    if snapshot.get('phase') == 'takeover':
        return True
    if snapshot.get('phase') != 'error':
        return False
    error = snapshot.get('lastError') or next((e.get('text') for e in reversed(snapshot.get('events', []))
                                              if e.get('kind') == 'error'), None)
    return error == 'Deck tempos moved after alignment. No transition was sent.'


def resume_pair(snapshot, allow_paused=False):
    """Explicit handback can close a silent channel and resume paused audio.

    Inspect the real pair first. A synthetic playing flag is used only to reuse
    identity/freshness validation; it is never stored or published as telemetry.
    """
    telemetry = snapshot.get('telemetry') or {}
    decks = telemetry.get('decks', [])
    playing = [d for d in decks if d.get('playing') is True]
    if len(playing) == 1:
        current = playing[0]
    elif allow_paused and rotation_of(decks) and all(d.get('playing') is False for d in decks):
        index = snapshot.get('index', -1)
        order = snapshot.get('order', [])
        current = next((d for d in decks if 0 <= index < len(order) and d.get('id') == order[index]['id']), None)
        if current is None:
            raise ValueError('The paused recording changed. No playback was started.')
    else:
        raise ValueError('Handback needs one playing deck or the paused prepared pair, outside a blend.')
    rotation = rotation_of(decks)
    if rotation is None or current.get('deck') not in rotation:
        raise ValueError('The current deck is unavailable.')
    check = copy.deepcopy(snapshot)
    check['telemetry']['crossfader'] = deck_rotation.crossfader_end(current['deck'])
    for deck in check['telemetry']['decks']:
        if deck['deck'] == current['deck']:
            deck['playing'] = True
    playing_pair(check)
    # Require a real, finite crossfader reading even when it needs closing.
    cross = telemetry.get('crossfader')
    if type(cross) not in (int, float) or not math.isfinite(cross) or not 0 <= cross <= 1:
        raise ValueError('The crossfader reading is unavailable.')
    return current, next(d for d in decks if d['deck'] == deck_rotation.following(current['deck'], rotation))


class NoVerifiedHandoff(ValueError):
    """No replayed outro can fit this handoff ahead of the playing deck."""


HANDOFF_LEAD_BEATS = 8  # Two bars for bounded native readbacks.


def _outro_bars(candidate, blend):
    span = candidate['endBeat'] - candidate['exitBeat']
    return math.floor((min(span, candidate['maxBlendBeats']) - blend + 1e-4) / 4)


def verified_outro(candidates, earliest, target, blend, *, allow_bar_shift, latest_beat=None, selected_cue_id=None,
                   media_window=None):
    """Choose a replayed exit whose measured span fits the full blend."""
    valid = []
    for candidate in candidates:
        if (candidate.get('replayVerified') is not True or candidate['maxBlendBeats'] < blend
                or candidate.get('bassMatchFromTrackId') and candidate['id'] != selected_cue_id):
            continue
        exit_beat = candidate['exitBeat']
        if not allow_bar_shift:
            if (exit_beat >= earliest and (latest_beat is None or exit_beat <= latest_beat)
                    and (media_window is None or candidate['exitSeconds'] >= media_window[0])):
                valid.append(candidate)
            continue
        # Both endpoints were verified on the native grid. Leave all the
        # beats required for the fade inside the measured audible span.
        span = candidate['endBeat']-exit_beat
        first_bar = max(0, math.ceil((earliest-exit_beat)/4))
        last_bar = _outro_bars(candidate, blend)
        target_bar = (target-exit_beat)/4
        if media_window is not None:
            exit_seconds, end_seconds = candidate['exitSeconds'],candidate['endSeconds']
            if (span <= 0 or not all(math.isfinite(seconds) for seconds in (exit_seconds,end_seconds))
                    or end_seconds <= exit_seconds):
                continue
            seconds_per_bar = (end_seconds-exit_seconds)*4/span
            if not math.isfinite(seconds_per_bar) or seconds_per_bar <= 0:
                continue
            first_bar = max(first_bar, math.ceil((media_window[0]-exit_seconds)/seconds_per_bar))
            target_bar = (media_window[1]-exit_seconds)/seconds_per_bar
        if latest_beat is not None:
            last_bar = min(last_bar, math.floor((latest_beat-exit_beat)/4))
        if first_bar > last_bar:
            continue
        bars = min(last_bar, max(first_bar, round(target_bar)))
        if bars:
            seconds = (candidate['endSeconds']-candidate['exitSeconds']) * bars*4/span
            valid.append({**candidate,'exitBeat':exit_beat+bars*4,'exitSeconds':candidate['exitSeconds']+seconds})
        else:
            valid.append(candidate)
    if not valid:
        raise NoVerifiedHandoff('No verified handoff remains ahead. The current track keeps playing; take over or prepare another exit.')
    if media_window is not None:
        return min(valid, key=lambda c: (abs(c['exitSeconds']-media_window[1]), c['exitBeat']))
    return min(valid, key=lambda c: (abs(c['exitBeat']-target), c['exitBeat']))


def playlist_opening_media_window(current, entry, interval, *, settle_beats=0):
    """Map a native-speed opening request to recording time, not its provisional beat zero."""
    native_bpm = entry['playlistOpeningNativeBpm']
    position, opened_at, live_bpm = current.get('position'),entry.get('entrySeconds'),current.get('bpm')
    if (not all(type(value) in (int,float) and math.isfinite(value) for value in
                (position,opened_at,live_bpm,native_bpm)) or not 40<=native_bpm<=300
            or abs(live_bpm-native_bpm)>.15 or position<opened_at):
        raise NoVerifiedHandoff('The playlist opening clock could not be verified at native speed. The current track keeps playing.')
    beat_seconds = 60/native_bpm
    earliest = max(position+HANDOFF_LEAD_BEATS*beat_seconds,opened_at+settle_beats*beat_seconds)
    return earliest,earliest if interval is None else opened_at+interval


def playlist_departure_outro(snapshot, blend):
    """Use only the exact replayed region that authorized a playlist ramp."""
    index = snapshot['index']
    plan = snapshot.get('executionPlan') or {}
    report = snapshot.get('analysis') or {}
    compiled_exits = plan.get('playlistDepartureExits') or {}
    measured_exits = report.get('playlistDepartureExits') or {}
    if not compiled_exits and not measured_exits:
        return None
    cue = plan['selections'][index]
    recording = cue['trackId']
    intended = compiled_exits.get(recording)
    observed = measured_exits.get(recording)
    if intended is None and observed is None:
        return None
    from hyphy_engine.playlists import usable_departure_exit

    source = next((t for t in (report.get('tracks') or ()) if isinstance(t,dict) and t.get('id')==recording),{})
    candidate = next((row for row in (source.get('cueCandidates') or ())
                      if isinstance(row,dict) and row.get('id')==intended),None)
    rows = plan.get('tempoSchedule') or ()
    if (intended != observed or candidate is None or index>=len(rows) or not rows[index]['durationBeats']):
        raise NoVerifiedHandoff('The verified playlist departure exit changed. The current track keeps playing.')
    row = rows[index]
    goal = cue['entryBeat']+row['startOffsetBeats']+row['durationBeats']+row['settleBeats']
    if not usable_departure_exit(source.get('id'),candidate,cue,blend,goal):
        raise NoVerifiedHandoff('The verified playlist departure exit changed. The current track keeps playing.')
    return candidate


def retime(snapshot, current, fade_beats, final=False, *, entry_interval=None, actual_entry=None,
           latest_beat=None, elapsed_loop_seconds=0, continuation=False, minimum_exit_beat=None,
           allow_bar_shift=False, dispatch_slack_beats=0, cadence_stage='measured-exit'):
    """Earliest verified exit with lead time, preserving the actual entry.

    A different candidate supplies only its measured exit region. The track is
    never sought or restarted, and a pending tempo ramp keeps its settle margin.
    Dispatch slack reserves measured overlap without changing the fade duration.
    """
    index = snapshot['index']
    plan = snapshot.get('executionPlan') or {}
    if not plan.get('applied'):
        raise ValueError('Steering the handoff needs an applied measured mix plan.')
    cue = plan['selections'][index]
    if current.get('id') != cue['trackId']:
        raise ValueError('The playing recording changed before retiming.')
    position = current.get('beatPosition')
    if type(position) not in (int, float) or not math.isfinite(position):
        raise ValueError('The native beat position is unavailable.')
    lead_minimum = position+HANDOFF_LEAD_BEATS
    earliest = lead_minimum
    if minimum_exit_beat is not None:
        earliest = max(earliest, minimum_exit_beat)
    if continuation and entry_interval is None and actual_entry and 'mixAtBeat' in actual_entry:
        # An ordinary rolling refill may extend the scheduled play, never
        # displace it with an earlier measured outro.
        earliest = max(earliest, actual_entry['mixAtBeat'])
    entry = actual_entry or cue
    opening = snapshot.get('startup') or {}
    if (index == 0 and snapshot.get('playlistOwnsQueue') and opening.get('openingId') == current['id']
            and 'playlistOpeningNativeBpm' in opening):
        # A resumed worker can have only the original startup receipt. Its
        # measured plan's entry cue describes the analysis, not that Play.
        entry = opening
    playlist_media = index == 0 and 'playlistOpeningNativeBpm' in entry
    rows = plan.get('tempoSchedule') or []
    tempo_minimum = None
    settle_beats = 0
    if index < len(rows):
        row = rows[index]
        # A pending physical ramp uses its compiled entry. A stable opening
        # may already have started before the cue that supplies its outro.
        if playlist_media:
            if row['durationBeats']:
                raise NoVerifiedHandoff('The native-speed playlist opening cannot use a tempo ramp.')
            settle_beats = row['startOffsetBeats']+row['settleBeats']
        else:
            ramp_entry = cue['entryBeat'] if row['durationBeats'] else entry['entryBeat']
            tempo_minimum = ramp_entry+row['startOffsetBeats']+row['durationBeats']+row['settleBeats']
            earliest = max(earliest, tempo_minimum)
    source = next((t for t in (snapshot.get('analysis') or {}).get('tracks', []) if t['id'] == current['id']), {})
    if entry_interval is not None or playlist_media:
        if (type(elapsed_loop_seconds) not in (int, float) or not math.isfinite(elapsed_loop_seconds)
                or elapsed_loop_seconds < 0):
            raise ValueError('The elapsed incoming loop time is invalid.')
    # A continuous loop spends wall time while replaying the same local
    # beats. Keep the original cue and aim for an earlier verified exit.
    interval = None if entry_interval is None else entry_interval-elapsed_loop_seconds
    media_window = None
    entry_beat = entry['entryBeat']
    if playlist_media:
        media_window = playlist_opening_media_window(current,entry,interval,settle_beats=settle_beats)
        # This projection is for progress and diagnostics. The selected bar
        # uses the verified media span and its own native beat label.
        rate = entry['playlistOpeningNativeBpm']/60
        entry_beat = position+(entry['entrySeconds']-current['position'])*rate
        target = position+(media_window[1]-current['position'])*rate
    else:
        target = earliest if interval is None else entry_beat+interval*current['bpm']/60
    blend = 0 if final else fade_beats+dispatch_slack_beats
    departure = playlist_departure_outro(snapshot,blend)
    candidates = [departure] if departure is not None else source.get('cueCandidates', [])
    selected = verified_outro(candidates, earliest, target, blend,
                              allow_bar_shift=not final and (entry_interval is not None or continuation or allow_bar_shift),
                              latest_beat=latest_beat, selected_cue_id=cue['id'],media_window=media_window)
    extra = source.get('playlistCadenceExit')
    if (extra and source.get('variableTempo') is False and snapshot.get('playlistOwnsQueue')
            and not final and not playlist_media and departure is None
            and minimum_exit_beat is None and latest_beat is None and not elapsed_loop_seconds
            and index < len(rows) and not rows[index]['durationBeats'] and index == extra['index']
            and extra['playlistId'] == (snapshot.get('playlist') or {}).get('id')
            and extra.get('cadenceRevision') == snapshot.get('entryCadenceRevision')
            and entry_interval == extra['interval'] == cue_planner.cadence_interval(
                snapshot.get('entryCadence'),index,snapshot.get('entryCadenceAnchor',0))
            and extra['bpm'] == rows[index]['fromBpm'] == rows[index]['toBpm']
            and abs(current['bpm']-extra['bpm']) <= .15 and cue['id'] == extra['entryCandidateId']
            and (selected['exitBeat']-target)*60/current['bpm'] > cue_planner.TIMED_CUE_FIT_SECONDS):
        alternative = extra['cue']
        if (alternative.get('exitReplayVerified') is True and alternative.get('replayVerified') is True
                and (alternative.get('bassBars') or {}).get('exit')
                and (alternative.get('highBars') or {}).get('exit')
                and alternative['entryBeat'] == entry_beat == cue['entryBeat']
                and alternative['entrySeconds'] == entry['entrySeconds'] == cue['entrySeconds']
                and min(alternative['maxBlendBeats'],alternative['endBeat']-alternative['exitBeat']+1e-4) >= blend
                and earliest <= alternative['exitBeat'] < selected['exitBeat']
                and abs(alternative['exitBeat']-target)*60/current['bpm'] <= cue_planner.TIMED_CUE_FIT_SECONDS):
            selected = alternative
    window = cue_planner.execution_window(selected, position, fade_beats, final)
    window.update(entryBeat=entry_beat, entrySeconds=entry['entrySeconds'],
                  segmentBeats=window['endBeat']-entry_beat,
                  basis='operator-steered-measured-exit', originalCandidateId=cue['id'])
    if playlist_media or entry_interval is not None:
        position_seconds = (selected['exitSeconds']-entry['entrySeconds'] if playlist_media else
                            (selected['exitBeat']-entry_beat)*60/current['bpm'])
        window['plannedEntryInterval'] = position_seconds+elapsed_loop_seconds
    if playlist_media:
        window['playlistOpeningNativeBpm'] = entry['playlistOpeningNativeBpm']
    if entry_interval is not None:
        guard = 'playhead-lead'
        if earliest > lead_minimum:
            guard = 'explicit-minimum' if earliest == minimum_exit_beat else 'tempo-settle'
        selection = {'stage':cadence_stage,'playheadBeat':position,'targetBeat':target,
                     'leadMinimumBeat':lead_minimum,'earliestExitBeat':earliest,'earliestExitGuard':guard,
                     'selectedExitBeat':selected['exitBeat']}
        if extra and selected is extra['cue']:
            selection['selectedExitSource'] = 'playlist-replay-verified-cadence'
        if minimum_exit_beat is not None:
            selection['explicitMinimumBeat'] = minimum_exit_beat
        if tempo_minimum is not None:
            selection['tempoMinimumBeat'] = tempo_minimum
        if latest_beat is not None:
            selection['latestExitBeat'] = latest_beat
        if playlist_media:
            selection.update(targetMediaSeconds=media_window[1],earliestExitMediaSeconds=media_window[0],
                             selectedExitMediaSeconds=selected['exitSeconds'])
        window.update(basis='cadence-measured-exit',requestedEntryInterval=entry_interval,cadenceSelection=selection)
        if elapsed_loop_seconds:
            window['elapsedLoopSeconds'] = elapsed_loop_seconds
    elif continuation:
        window['basis'] = 'measured-continuation-exit'
    elif allow_bar_shift and minimum_exit_beat is not None:
        window['tempoRampReservedExitBeat'] = minimum_exit_beat
    return window


def go_handoff(snapshot, current, window, reserved_exit):
    """Advance the full blend only when an earlier verified exit is available."""
    source = next((track for track in (snapshot.get('analysis') or {}).get('tracks', [])
                   if track['id'] == current['id']), {})
    original = window['mixAtBeat']
    keep_scheduled = (not snapshot['copilot']['held'] and current['beatPosition'] <= original
                      and (reserved_exit is None or reserved_exit <= original))
    if departure := playlist_departure_outro(snapshot,window['fadeBeats']):
        # An already scheduled window is only reusable within the same
        # measured exit. Do not revive a superseded unverified outro.
        keep_scheduled = (keep_scheduled and window['candidateId']==departure['id']
                          and departure['exitBeat']<=original
                          and window['endBeat']<=min(departure['endBeat'],departure['exitBeat']+departure['maxBlendBeats']))
    try:
        advanced = retime(snapshot,current,window['fadeBeats'],actual_entry=window,
                          minimum_exit_beat=reserved_exit,latest_beat=original if keep_scheduled else None,
                          allow_bar_shift=reserved_exit is not None or source.get('variableTempo') is False)
    except NoVerifiedHandoff:
        if not keep_scheduled:
            raise
        return window
    return window if keep_scheduled and abs(advanced['mixAtBeat']-original) <= .001 else advanced


def handoff_schedule(current, previous, scheduled):
    """A clock estimate of the schedule change, before any Play is sent."""
    before, after = previous['mixAtBeat'], scheduled['mixAtBeat']
    outcome = 'advanced' if after < before-.001 else 'rescheduled' if after > before+.001 else 'unchanged'
    wait = max(0, (after-current['beatPosition'])*60/current['bpm'])
    message = {
        'advanced':'The next mix is scheduled earlier',
        'unchanged':'The next mix is already scheduled for the earliest verified cue',
        'rescheduled':'The next mix is scheduled for the next available verified cue',
    }[outcome]
    seconds = round(wait)
    estimate = 'in less than a second' if wait < 1 else (
        'in about one second' if seconds == 1 else f'in about {seconds} seconds')
    return f'{message}, {estimate}.', {'outcome':outcome,'previousMixAtBeat':before,
                                       'mixAtBeat':after,'estimatedSeconds':round(wait,3)}


def continuation_runway(analysis, current):
    """Seconds until the last usable bar for the minimum supported eight-beat fade."""
    position, bpm = current.get('beatPosition'), current.get('bpm')
    if (type(position) not in (int, float) or not math.isfinite(position)
            or type(bpm) not in (int, float) or not math.isfinite(bpm) or bpm <= 0):
        return 0
    source = next((row for row in (analysis or {}).get('tracks', []) if row['id'] == current.get('id')), {})
    named = ((analysis or {}).get('playlistDepartureExits') or {}).get(current.get('id'))
    exits = [cue['exitBeat'] + bars * 4 for cue in source.get('cueCandidates', [])
             if (named is None or cue['id']==named)
             and cue.get('replayVerified') is True and not cue.get('bassMatchFromTrackId')
             and (bars := _outro_bars(cue, 8)) >= 0]
    # Keep the same eight-beat native readback lead required by retime().
    return max(0, (max(exits, default=position) - position - HANDOFF_LEAD_BEATS) * 60 / bpm)


def continuation_lookup_margin(snapshot, current, entry, interval, loop_seconds):
    """Bound a metadata-only lookahead by the next timed, verified outro."""
    bpm, position = current['bpm'], current['beatPosition']
    nominal = interval - loop_seconds - (position-entry['entryBeat'])*60/bpm
    if nominal <= 0:
        return 0
    exits = []
    for fade in (8, 16):
        try:
            window = retime(snapshot,current,fade,entry_interval=interval,actual_entry=entry,
                            elapsed_loop_seconds=loop_seconds,continuation=True)
        except NoVerifiedHandoff:
            continue
        exits.append((window['mixAtBeat']-position)*60/bpm)
    return min(nominal,*exits) if exits else 0


def skip_plan(snapshot):
    """Choose another prepared future record, preserving heard/current tracks."""
    index = snapshot['index']
    order = snapshot['order']
    policy = snapshot.get('setlist') or {}
    if not policy.get('allowReorder', True):
        raise ValueError('Queue reordering is off. The pick is unchanged.')
    if snapshot.get('queuedUpdate'):
        raise ValueError('Finish the pending queue revision before replacing this pick.')
    if index+2 >= len(order):
        raise ValueError('There is no other prepared recording after this pick yet.')
    protected = index+1
    current = order[index]
    def rank(i):
        track = order[i]
        same_key = bool(current.get('camelot')) and track.get('camelot') == current['camelot']
        return (not same_key, abs(track['bpm']-current['bpm']), i)
    errors = []
    for replacement in sorted(range(index+2, len(order)), key=rank):
        revised = copy.deepcopy(order)
        revised[index+1], revised[replacement] = revised[replacement], revised[index+1]
        if any(t['id'] in policy.get('lockedIds', []) and t['id'] != revised[i]['id'] for i, t in enumerate(order)):
            continue
        try:
            prepared = cue_planner.complete_background_queue(snapshot, revised, [],
                'Operator requested another pick. Selected a prepared recording with a feasible measured tempo route.', protected)
            # Completion publishes this plan only after the silent-deck load is
            # confirmed. The old queue remains authoritative until then.
            return revised, prepared
        except ValueError as exc:
            errors.append(str(exc))
    raise ValueError(errors[0] if errors else 'The remaining prepared picks are locked. The queue is unchanged.')
