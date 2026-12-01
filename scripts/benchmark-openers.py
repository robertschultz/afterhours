#!/usr/bin/env python3
"""List opening scenarios or observe one operator-initiated Talk request read-only."""
import argparse
from dataclasses import dataclass, field
import json
from pathlib import Path
import time
from urllib.error import URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from hyphy_engine.dj_discovery import credit, normalized


CASES = Path(__file__).resolve().parents[1] / 'tests/fixtures/curator-opening-prompts.json'
BASE = 'http://127.0.0.1:8765'
TERMINAL = {'failed', 'blocked', 'cancelled', 'expired', 'held', 'clarifying', 'stopped'}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, file, code, message, headers, url):
        return None


def read_state(path, token=None):
    request = Request(BASE + path, headers={'X-DJ-Token': token} if token else {})
    with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=4) as response:
        return json.load(response)


def opener_fit(expectation, track):
    checks = {}
    if 'artist' in expectation:
        name = normalized(expectation['artist'])
        checks['artist'] = name == normalized(track.get('artist')) or name in credit(track.get('artist'))
    if 'title' in expectation:
        checks['title'] = normalized(track.get('title')) == normalized(expectation['title'])
    if 'genres' in expectation:
        genre = normalized(track.get('genre'))
        checks['genre'] = genre in {normalized(allowed) for allowed in expectation['genres']} if genre else None
    if 'startYear' in expectation:
        year = track.get('year')
        provenance = (track.get('provenance') or {}).get('year') or {}
        if type(year) is not int or not isinstance(provenance, dict) or provenance.get('estimated') is True:
            checks['era'] = None
        else:
            checks['era'] = expectation['startYear'] <= year < expectation['startYear'] + 10
    return checks


@dataclass
class OpeningTrace:
    case: dict
    armed_at: float
    request_id: str | None = None
    issued_at: float | None = None
    session_id: str | None = None
    opening_id: str | None = None
    curated_opening: bool = False
    start: float | None = None
    refilled_at: float | None = None
    handoff_at: float | None = None
    opener: dict = field(default_factory=dict)
    handoff: dict = field(default_factory=dict)
    opener_checks: dict = field(default_factory=dict)
    categories: list = field(default_factory=list)
    detail: str | None = None
    accept_next_talk: bool = False
    transcript_matches_prompt: bool = False

    def sample(self, actor, session, now):
        if self.issued_at is None:
            prompt = normalized(self.case['prompt'])
            matching = next((m for m in actor.get('messages', []) if m.get('role') == 'user'
                             and m.get('source') == 'voice' and m.get('at', 0) >= self.armed_at
                             and (m.get('id') == self.request_id if self.request_id else
                                  self.accept_next_talk or normalized(m.get('text')) == prompt)), None)
            if matching is None:
                return
            self.request_id = matching['id']
            self.issued_at = matching['at']
            self.transcript_matches_prompt = normalized(matching.get('text')) == prompt

        receipt = actor.get('playbackRequest') or {}
        if receipt.get('id') != self.request_id:
            if self.session_id is not None:
                self.categories.append('request-replaced')
            return
        expected_session = receipt.get('sessionId')
        if self.session_id is None:
            if expected_session != session.get('id'):
                return  # The two reads may straddle a fresh session reset.
            if receipt.get('startupId') or receipt.get('curatedOpening') is True:
                self.session_id = expected_session
        elif self.session_id != expected_session or self.session_id != session.get('id'):
            self.categories.append('session-replaced')
            return

        startup = session.get('startup') or {}
        tracks = {t['id']: t for t in session.get('order', [])}
        telemetry = session.get('telemetry') or {}
        opened_at = startup.get('playingAt')
        opening_id = startup.get('openingId')
        sampled_at = telemetry.get('sampledAt')
        opener_deck = (sampled_at is not None and 0 <= now - sampled_at <= 3
                       and any(d.get('id') == opening_id and d.get('playing') is True
                               for d in telemetry.get('decks', [])))
        proven_start = (opened_at is not None and opening_id in tracks and self.issued_at <= opened_at <= now
                        and session.get('startedAt') == opened_at and receipt.get('startupId') == startup.get('id')
                        and receipt.get('startupId') and opener_deck)
        if self.start is None and proven_start:
            self.start = opened_at
            self.opening_id = opening_id
            self.curated_opening = receipt.get('curatedOpening') is True
            row = tracks[opening_id]
            self.opener_checks = opener_fit(self.case['opener'], row)
            self.opener = {'title': row.get('title'), 'artist': row.get('artist'),
                           'genre': row.get('genre'), 'year': row.get('year'),
                           'provider': (row.get('catalog') or {}).get('provider')}

        if self.start is not None:
            if session.get('startedAt') != self.start:
                self.categories.append('different-playback-start')
                return
            self.measure_refill(session, now, opener_deck)
            self.measure_handoff(session, now)
        status = receipt.get('status')
        if status in TERMINAL:
            self.categories.append('clarification-required' if status == 'clarifying' else f'request-{status}')
            self.detail = str(receipt.get('message') or '')[:320]
        elif self.start is not None and session.get('phase') in ('error', 'takeover'):
            self.categories.append(f'engine-{session["phase"]}')
            self.detail = str(session.get('lastError') or session.get('message') or '')[:320]

    def measure_refill(self, session, now, opener_deck):
        if self.refilled_at is not None:
            return
        startup = session.get('startup') or {}
        requested = set(startup.get('requestedIds') or ())
        application = session.get('lastQueueApplication') or {}
        applied_at = application.get('appliedAt')
        if (application.get('startupId') == startup.get('id') and applied_at is not None
                and self.start <= applied_at <= now and set(application.get('trackIds', [])) - requested):
            self.refilled_at = applied_at
            return
        update = session.get('queuedUpdate') or {}
        if not opener_deck or update.get('status') != 'ready':
            return
        tracks = update.get('partialTracks') or update.get('tracks') or []
        if (self.opening_id in update.get('protectedIds', ()) and tracks and tracks[0]['id'] == self.opening_id
                and any(t['id'] not in requested for t in tracks[1:])):
            self.refilled_at = now

    def measure_handoff(self, session, now):
        if self.handoff_at is not None:
            return
        first = next((row for row in session.get('transitions', [])
                      if self.start <= row.get('at', 0) <= now and row.get('from') == self.opening_id), None)
        if (first is None or first.get('verified') is not True or not first.get('to')
                or first['to'] == self.opening_id):
            return
        self.handoff_at = first['at']
        samples = first.get('samples', [])
        self.handoff = {
            'tempoDifferenceBpm': max((abs(s['bpmA'] - s['bpmB']) for s in samples
                                       if 'bpmA' in s and 'bpmB' in s), default=None),
            'phaseDifferenceBeats': max((s['phaseDifference'] for s in samples
                                         if 'phaseDifference' in s), default=None),
            'fadeBeats': (first.get('timing') or {}).get('fadeBeats'),
        }

    def complete(self):
        return bool(self.categories or (self.handoff_at is not None and self.refilled_at is not None))

    def report(self, session, *, opener_target):
        failures = self.categories.copy()
        if self.issued_at is None:
            failures.append('no-matching-talk-request')
        elif self.start is None:
            failures.append('opening-not-confirmed')
        else:
            if not self.curated_opening:
                failures.append('curator-opening-not-confirmed')
            if self.start - self.issued_at > opener_target:
                failures.append('opening-too-slow')
            if self.refilled_at is None:
                failures.append('no-verified-refill-while-playing')
            if self.handoff_at is None:
                failures.append('first-handoff-not-confirmed')
        queued = session.get('queuedUpdate') or {}
        startup = session.get('startup') or {}
        if self.handoff_at is None and self.start is not None:
            if startup.get('status') == 'handoff-held':
                failures.append('handoff-held')
            if queued.get('status') == 'blocked':
                failures.append('queue-blocked')
        checks = self.opener_checks
        if any(value is False for value in checks.values()):
            failures.append('opener-outside-request')
        elif checks and not all(checks.values()):
            failures.append('opener-metadata-incomplete')
        seconds = lambda stamp, after: round(stamp-after, 3) if stamp is not None else None
        return {
            'scenario': self.case['id'], 'category': self.case['category'], 'evidence': 'native-readback',
            'status': 'failed' if failures else ('requires-listening-review' if not checks else 'passed'),
            'requestToConfirmedOpeningSeconds': seconds(self.start, self.issued_at),
            'openingToVerifiedRefillSeconds': seconds(self.refilled_at, self.start),
            'openingToVerifiedFirstHandoffSeconds': seconds(self.handoff_at, self.start),
            'openingTargetSeconds': opener_target, 'curatorFirst': self.curated_opening,
            'transcriptMatchesPrompt': self.transcript_matches_prompt,
            'opener': self.opener, 'openerFit': checks,
            'handoff': self.handoff, 'failures': failures,
            'detail': self.detail,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--observe', metavar='SCENARIO', help='Wait on an idle local booth for this Talk request. Never sends commands.')
    matching = parser.add_mutually_exclusive_group()
    matching.add_argument('--request-id', help='Match a known incoming Talk request ID.')
    matching.add_argument('--next-talk', action='store_true',
                          help='Observe the next new Talk request even if speech transcription differs from the scenario.')
    parser.add_argument('--seconds', type=int, default=120, help='Maximum time to wait for one Talk request and handoff.')
    parser.add_argument('--opener-target', type=int, default=10, help='Confirmed opener latency threshold in seconds.')
    args = parser.parse_args()
    cases = {row['id']: row for row in json.loads(CASES.read_text())}
    if not args.observe:
        if args.request_id or args.next_talk:
            parser.error('Choose a scenario to observe before selecting how to match Talk.')
        print(json.dumps(list(cases.values()), ensure_ascii=False, indent=2))
        return 0
    if args.observe not in cases:
        parser.error('Choose a scenario from the list printed with no arguments.')
    if args.seconds < 15 or args.opener_target < 1:
        parser.error('Use at least 15 seconds of observation and a positive opener target.')
    try:
        session = read_state('/api/set-session')
        if session.get('active') or any(d.get('playing') is True for d in
                                        (session.get('telemetry') or {}).get('decks', [])):
            parser.error('This observer must arm before playback starts.')
        token = read_state('/api/config')['token']
        case = cases[args.observe]
        trace = OpeningTrace(case, time.time(), request_id=args.request_id, accept_next_talk=args.next_talk)
        print(json.dumps({'status': 'armed', 'prompt': case['prompt'], 'scenario': case['id']},
                         ensure_ascii=False), flush=True)
        deadline = time.monotonic() + args.seconds
        while time.monotonic() < deadline:
            actor = read_state('/api/dj-agent', token)
            session = read_state('/api/set-session')
            trace.sample(actor, session, time.time())
            if trace.complete():
                break
            time.sleep(.5)
    except (URLError, OSError, ValueError):
        print(json.dumps({'scenario': args.observe, 'evidence': 'native-readback', 'status': 'failed',
                          'failures': ['observer-read-unavailable']}))
        return 1
    result = trace.report(session, opener_target=args.opener_target)
    print(json.dumps(result, ensure_ascii=False))
    return int(result['status'] == 'failed')


if __name__ == '__main__':
    raise SystemExit(main())
