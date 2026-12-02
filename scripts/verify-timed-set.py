#!/usr/bin/env python3
"""Observe a real Hyphy Engine set. Optionally start an approved native rehearsal."""
import argparse
import json
from math import isfinite
import sys
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

BASE = 'http://127.0.0.1:8765'
SESSION = '/api/set-session'


def request(path, body=None, token=None):
    headers = {'X-DJ-Token': token} if token else {}
    if body is not None:
        headers['Content-Type'] = 'application/json'
    req = Request(BASE + path, headers=headers, data=json.dumps(body).encode() if body is not None else None)
    try:
        with urlopen(req, timeout=8) as response:
            return json.load(response)
    except HTTPError as exc:
        raise RuntimeError(json.load(exc).get('error', exc.reason)) from None


def verified_treble(row, controls):
    stage = row.get('shortFade') or {}
    if 'outgoingTreble' not in stage:
        return any(sample['outgoing']['eq_high_freq'] <= .30 for sample in controls)
    proof = stage['outgoingTreble']
    if not isinstance(proof, dict) or proof.get('status') != 'verified' or not controls:
        return False
    value, fader, sampled = (proof.get(field) for field in ('value','crossfader','sampledAt'))
    start, finish = stage.get('finalDispatchedAt'), row.get('completedAt')
    outgoing = controls[-1].get('outgoingDeck')
    return (type(outgoing) is int and type(proof.get('deck')) is int and proof['deck'] == outgoing
            and all(type(number) in (int,float) and isfinite(number) for number in (value,fader,sampled,start,finish))
            and 0 <= value <= .30 and .05 < fader < .95 and start < sampled < finish)


def handoff_checks(row, previous, requested_interval, loop_strategy="outgoing", *, tolerance=10):
    samples = row.get('samples', [])
    controls = row.get('mixerSamples', [])
    incoming_loop = loop_strategy == 'incoming'
    loop = (row.get('incomingLoop' if incoming_loop else 'loop') or {})
    phase = max((s['phaseDifference'] for s in samples), default=None)
    bpm = max((abs(s['bpmA'] - s['bpmB']) for s in samples), default=None)
    interval = row['at'] - previous
    bass_readback = bool(controls and
                         min(s['outgoing']['eq_low_freq'] for s in controls) <= .03 and
                         max(s['incoming']['eq_low_freq'] for s in controls) >= .45)
    treble_readback = verified_treble(row, controls)
    lead_readback = bool(controls and (
        any(s['leadControl'] == 'stems' and s['outgoing']['stem Vocal'] <= .03
            and s['incoming']['stem Vocal'] >= .45 for s in controls)
        or any(s['leadControl'] == 'frequency-eq' and s['outgoing']['eq_mid_freq'] <= .03
               and s['incoming']['eq_mid_freq'] >= .45 for s in controls)))
    loop_verified = loop.get('wraps', 0) >= 1 and loop.get('released') is True
    if incoming_loop:
        loop_verified = loop_verified and loop.get('status') == 'landed'
    checks = {
        'transport': row.get('verified') is True,
        'timing': abs(interval - requested_interval) <= tolerance,
        'beatmatch': len(samples) >= 4 and phase <= .125 and bpm <= .15,
        'loop': loop_strategy == 'none' or loop_verified,
        'eq': bass_readback and lead_readback and treble_readback,
    }
    return {'interval': round(interval, 3), 'targetInterval': requested_interval,
            'phaseDifferenceBeats': phase, 'tempoDifferenceBpm': bpm,
            'loopBeats': loop.get('beats'), 'loopWraps': loop.get('wraps'),
            'loopStrategy': loop_strategy, 'landingErrorBeats': loop.get('landingErrorBeats'),
            'fadeBeats': row['timing']['fadeBeats'], 'checks': checks,
            'eqReadbacks': {'bass': bass_readback, 'lead': lead_readback, 'treble': treble_readback}}


def emit(kind, **payload):
    print(json.dumps({'type': kind, **payload}, ensure_ascii=False), flush=True)


def confirmed_start(state, previous_start):
    started = state.get('startedAt')
    if state['active'] and state['phase'] in ('playing', 'mixing') and started != previous_start:
        return started
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seconds', type=int, default=3600)
    parser.add_argument('--minimum-handoffs', type=int, default=1,
                        help='Require this many verified handoffs in addition to the cadence minimum.')
    parser.add_argument('--start', action='store_true', help='Start the already selected queue with alternating 60/30 seconds.')
    parser.add_argument('--entry-interval', type=int, choices=(30, 60),
                        help='Start or verify a fixed cadence instead of the default alternating cadence.')
    parser.add_argument('--entry-tolerance', type=float, default=10,
                        help='Maximum difference from each requested entry interval in seconds.')
    parser.add_argument('--prepare', action='store_true', help='Verify the opening buffer while paused before starting.')
    parser.add_argument('--loop-strategy', choices=('outgoing', 'incoming', 'none'),
                        help='Choose and verify a loop policy on a new run, or expect it when observing.')
    parser.add_argument('--provider', help='Require every observed recording to have this exact native provider.')
    parser.add_argument('--provider-sequence', help='Require this comma-separated sequence at the start of the set.')
    args = parser.parse_args()
    if args.prepare and not args.start:
        parser.error('--prepare requires --start.')
    if args.seconds < 30:
        parser.error('Observe at least 30 seconds.')
    if args.minimum_handoffs < 1:
        parser.error('Require at least one verified handoff.')
    if not 0 < args.entry_tolerance <= 10:
        parser.error('Entry tolerance must be greater than zero and at most 10 seconds.')
    requested_cadence = [args.entry_interval] if args.entry_interval else None
    expected_sources = tuple(source.strip() for source in args.provider_sequence.split(',')) if args.provider_sequence else ()
    if len(expected_sources) > 12 or not all(expected_sources):
        parser.error('Supply up to twelve nonempty provider IDs in order.')
    state = request(SESSION)
    previous_start = state.get('startedAt') if args.start else None
    if args.start:
        if state['active'] or any(d.get('playing') for d in (state.get('telemetry') or {}).get('decks', [])):
            raise ValueError('The decks are already in use.')
        token = request('/api/config')['token']
        start_cadence = requested_cadence or [60, 30]
        if args.prepare:
            state = request(SESSION, {'action': 'prepare-analysis', 'entryCadence': start_cadence}, token)
            preparation_deadline = time.monotonic() + 15*60
            previous = None
            while state['active']:
                if time.monotonic() >= preparation_deadline:
                    raise RuntimeError('The paused opening buffer did not finish.')
                if previous != state['message']:
                    emit('preparing', detail=state['message'])
                    previous = state['message']
                time.sleep(1)
                state = request(SESSION)
            if not (state.get('executionPlan') or {}).get('applied'):
                raise RuntimeError(state['message'])
        loop_options = {'loopStrategy': args.loop_strategy} if args.loop_strategy else {'loopHandoffs': True}
        state = request(SESSION, {'action': 'start', 'prepareWhilePlaying': True, 'rollingQueue': True,
                                  'entryCadence': start_cadence, **loop_options}, token)
    session = state['id']
    started_at = confirmed_start(state, previous_start)
    loop_strategy = args.loop_strategy or state.get('loopStrategy') or 'outgoing'
    cadence = state.get('entryCadence') or [60, 30]
    counts = {'handoffs': 0, 'passedHandoffs': 0, 'queueChanges': 0, 'catalogMatches': 0}
    last_order = ()
    last_event = 0
    last_draft = None
    last_entry = None
    max_observation_gap = 0
    last_music = None
    deck_meter_seen = set()
    heard = set()
    provider_sequence = []
    deadline = time.monotonic() + args.seconds + 45
    while time.monotonic() < deadline:
        state = request(SESSION)
        if state['id'] != session:
            raise RuntimeError('A different set replaced the observed session.')
        started = state.get('startedAt')
        if started_at is not None and started != started_at:
            raise RuntimeError('A different run replaced the observed session.')
        if started_at is None:
            started_at = confirmed_start(state, previous_start)
            if started_at is not None:
                cadence = state.get('entryCadence') or [60, 30]
                loop_strategy = args.loop_strategy or state.get('loopStrategy') or 'outgoing'
        if started_at is not None and requested_cadence and state.get('entryCadence') != requested_cadence:
            raise RuntimeError('The running set does not have the requested entry cadence.')
        order = state['order']
        ordered_ids = tuple(t['id'] for t in order)
        titles = {t['id']: t.get('title') for t in order}
        providers = {t['id']: (t.get('catalog') or {}).get('provider') for t in order}
        if ordered_ids != last_order:
            counts['queueChanges'] += 1
            emit('queue', index=state['index'], order=[titles[k] for k in ordered_ids], at=time.time())
            last_order = ordered_ids
        draft = state.get('queuedUpdate') or {}
        draft_change = draft.get('id'), draft.get('status'), draft.get('error')
        if draft_change != last_draft and (last_draft is not None or draft):
            emit('draft', index=state['index'], revision=draft_change[0], status=draft_change[1],
                 error=draft_change[2], recordingIds=draft.get('rollingTrackIds') or
                 ([draft['rollingTrackId']] if draft.get('rollingTrackId') else []), at=time.time())
        last_draft = draft_change
        for event in state.get('events', []):
            if event['at'] <= last_event:
                continue
            if event.get('kind') in ('analysis', 'catalog', 'error', 'loaded', 'queue-applied', 'queue-ready',
                                     'queue-skipped', 'stream-recovered', 'timing'):
                emit(event['kind'], detail=event['text'], at=event['at'])
            if 'currentCatalogMatch' in event:
                counts['catalogMatches'] += int(event['currentCatalogMatch'])
                emit('selection', foundInCurrentSearch=event['currentCatalogMatch'], detail=event['text'],
                     musicEvidence=event['musicEvidence'], at=event['at'])
            last_event = event['at']
        transitions = state['transitions'] if started_at is not None else ()
        for row in transitions[counts['handoffs']:]:
            if last_entry is None:
                last_entry = started_at
                provider_sequence.append(providers.get(row['from']))
            provider_sequence.append(providers.get(row['to']))
            if args.provider and any(providers.get(row[key]) != args.provider for key in ('from','to')):
                raise ValueError('A verified handoff used a different or unclassified provider.')
            if tuple(provider_sequence[:len(expected_sources)]) != expected_sources[:len(provider_sequence)]:
                raise ValueError('The heard provider sequence diverged from the expected opening.')
            checks = handoff_checks(row, last_entry, cadence[counts['handoffs'] % len(cadence)], loop_strategy,
                                    tolerance=args.entry_tolerance)
            heard.update((row['from'], row['to']))
            counts['handoffs'] += 1
            counts['passedHandoffs'] += int(all(checks['checks'].values()))
            emit('handoff', fromTrack=titles.get(row['from']), toTrack=titles.get(row['to']),
                 fromProvider=providers.get(row['from']), toProvider=providers.get(row['to']), at=row['at'], **checks)
            last_entry = row['at']
        now = time.time()
        if started_at is not None:
            telemetry = state.get('telemetry') or {}
            playing = [d for d in telemetry.get('decks', []) if d.get('playing')]
            deck_meter_seen.update(d['id'] for d in playing if d.get('level', 0) > .025)
            if playing and now - telemetry.get('sampledAt', 0) < 3:
                if last_music is not None:
                    max_observation_gap = max(max_observation_gap, now-last_music)
                last_music = now
            elapsed = now - started_at
            if elapsed >= args.seconds and state['active']:
                # Do not disturb the running set when observation finishes.
                required = 0
                latest = 0
                while latest + cadence[required % len(cadence)] + args.entry_tolerance < args.seconds:
                    latest += cadence[required % len(cadence)] + args.entry_tolerance
                    required += 1
                required = max(args.minimum_handoffs, required)
                passed = (counts['handoffs'] == counts['passedHandoffs'] and counts['handoffs'] >= required
                          and heard <= deck_meter_seen and max_observation_gap <= 4
                          and len(provider_sequence) >= len(expected_sources))
                emit('complete', seconds=round(elapsed, 1), nativeMeterTracks=len(deck_meter_seen),
                     minimumHandoffs=required, maxObservationGapSeconds=round(max_observation_gap, 2),
                     passed=passed, **counts)
                return 0 if passed else 1
        if not state['active'] and state['phase'] in ('error', 'takeover', 'completed', 'stopped'):
            emit('ended', phase=state['phase'], message=state['message'], at=now, **counts)
            return 1
        time.sleep(1)
    raise RuntimeError('The engine did not reach the observation duration.')


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
