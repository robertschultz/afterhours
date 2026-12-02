#!/usr/bin/env python3
"""Replay spoken requests through Curator and Engine against a semantic booth."""
from contextlib import ExitStack
from datetime import date, datetime, timezone
from functools import partial
import argparse
import json
from pathlib import Path
from random import Random
from statistics import median
import sys
from threading import Lock
from time import perf_counter, sleep
from unittest.mock import patch
from uuid import NAMESPACE_OID, uuid5

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'tests/eval')]

from test_isolation import test_environment

PROMPTS = ROOT / 'tests/fixtures/curator-opening-prompts.json'
DEFAULT_CASES = ('artist-daft-punk', 'artist-forrest-frank', 'title-one-more-time',
                 'genre-disco', 'mood-late-vinyl', 'era-eighties-house')
MOODS = {'mood-warmup':'House', 'mood-late-vinyl':'Deep House', 'mood-feel-good':'Disco',
         'mood-slow-morning':'Jazz', 'mood-surprise':'House'}
ARTIST_GENRES = {'Forrest Frank':'Contemporary Christian', 'Daft Punk':'French House',
                 'Dom Dolla':'Tech House', 'Nina Simone':'Jazz', 'The Orb':'Ambient House',
                 'Avicii':'Progressive House', 'Stardust':'French House'}


def sources(case):
    from seeded_decks import fixture_recording

    opener = case['opener']
    artist = opener.get('artist') or 'Fixture opener artist'
    genre = (opener.get('genres') or [MOODS.get(case['id'], ARTIST_GENRES.get(artist, 'House'))])[0]
    artist_pool = tuple(f'Fixture related artist {i}' for i in range(5))
    title = opener.get('title') or 'Fixture opening track'
    year = opener.get('startYear')
    tail_providers = ('beatport', 'apple-music') if artist == 'Forrest Frank' else ('beatport',)
    rows = [fixture_recording(0, title, artist, genre, 124, 'beatport', year + 5 if year else None)]
    rows.extend(fixture_recording(index, f'Fixture cut {index:02d}',
                                  artist_pool[(index-1) % len(artist_pool)], genre, 124,
                                  tail_providers[index % len(tail_providers)], year + 5 if year else None)
                for index in range(1, 67))
    return rows, artist_pool


class Catalog:
    """Authored public results with exact relative popularity and release provenance."""

    observed_at = datetime(2026, 12, 1, tzinfo=timezone.utc)

    def __init__(self, rows):
        self.rows = rows
        self.recordings = tuple(self.recording(row) for row in rows)
        self.dated = tuple(self.dated_recording(row) for row in rows if 'year' in row)
        self.page_offsets = []

    def recording(self, row):
        from hyphy_curator.catalog import Recording

        provider = row['catalog']
        return Recording(provider['provider'], provider['track_id'], row['title'], (row['artist'],),
                         '', (row['genre'],), row['bpm'], camelot=row['camelot'], duration_seconds=row['duration'],
                         popularity_percentile=99 if row is self.rows[0] else 60,
                         popularity_observed_at=self.observed_at.isoformat())

    @staticmethod
    def dated_recording(row):
        from hyphy_curator.opening import DatedRecording, ReleaseEvidence

        provider = row['catalog']
        identifier = '10000000-0000-0000-0000-' + provider['track_id'].zfill(12)
        reference = ('musicbrainz', identifier)
        url = 'https://musicbrainz.org/recording/' + identifier
        release = date(row['year'], 1, 1)
        return DatedRecording(*reference, row['title'], (row['artist'],), url, (row['genre'],), row['bpm'],
                              released_on=release, duration_seconds=row['duration'], camelot=row['camelot'],
                              release_evidence=ReleaseEvidence(reference, release, url, 'year'))

    def historical_page(self, brief, *, hints=(), offset=0):
        from hyphy_curator.opening import MAX_CATALOG_RESULTS

        self.page_offsets.append(offset)
        return self.dated[offset:offset+MAX_CATALOG_RESULTS]

    def search_artist(self, name, *, limit):
        from hyphy_engine.dj_discovery import normalized

        return [row for row in self.recordings if normalized(row.artists[0]) == normalized(name)][:limit]

    def search_genre(self, genre, *, limit, page):
        from hyphy_engine.dj_discovery import normalized

        matches = [row for row in self.recordings if normalized(row.genres[0]) == normalized(genre)]
        return matches[page*limit:(page+1)*limit]


class SeededSet:
    def __init__(self, case, handoffs, drop_after):
        from hyphy_curator.artist_relations import ArtistRelationCache
        from hyphy_engine.dj_agent import DJAgent
        from hyphy_engine.hyphy_curator_refill import HyphyCuratorRefill
        from hyphy_engine.vdj_session import DJSession
        from seeded_analysis import DecodedEvidence
        from seeded_decks import FixtureTransport

        self.case, self.handoffs, self.drop_after = case, handoffs, drop_after
        self.rows, self.related = sources(case)
        self.catalog = Catalog(self.rows)
        self.decks = FixtureTransport(self.rows)
        self.decoded = DecodedEvidence(self.rows)
        self.curator = HyphyCuratorRefill(enabled=True, clock=self.decks.monotonic,
                                         artist_relations=ArtistRelationCache(lookup=self.artist_radio))
        self.session = DJSession(Lock(), playback=self.decks, catalog=self.decks, loader=self.decks,
                                 discovery=self.curator)
        self.session.native_analysis = True
        self.session.sleep = self.advance
        self.opening_decisions = 0
        self.agent = DJAgent(self.session, evaluator=self.empty_planner,
                             clock=self.decks.time, opening_resolver=self.opening)
        self.failure_at = None
        self.stop_reason = None

    def opening(self, text, candidates, crate):
        from hyphy_curator.opening import recommend_opening
        from hyphy_engine import curated_opening

        opener = self.case['opener']
        year = opener.get('startYear')
        genre = self.rows[0]['genre']
        decision = {'mode':'open', 'artist':opener.get('artist'), 'title':opener.get('title'),
                    'genres':[genre] if self.case['category'] in ('mood', 'genre', 'era') else [],
                    'start_year':year, 'end_year':year+9 if year else None}

        def rank(brief, **options):
            self.opening_decisions += 1
            if self.catalog.dated:
                return recommend_opening(brief, as_of=self.catalog.observed_at, **options)
            return recommend_opening(brief, discover=lambda _, **__: self.catalog.recordings,
                                     as_of=self.catalog.observed_at, **options)

        return curated_opening.resolve(text, candidates, crate, interpreter=lambda _: decision, recommender=rank)

    def artist_radio(self, artist, artist_id, observed_at):
        from hyphy_curator.catalog import ArtistRadio
        from hyphy_engine.dj_discovery import normalized

        def public_id(name):
            return str(uuid5(NAMESPACE_OID, normalized(name)))

        identity = public_id(artist)
        if artist_id and artist_id != identity:
            raise ValueError('Fixture artist binding changed.')
        names = tuple((public_id(name), name) for name in self.related if normalized(name) != normalized(artist))
        return ArtistRadio(identity, artist, observed_at,
                           'https://api.listenbrainz.org/1/lb-radio/artist/' + identity, (), names)

    @staticmethod
    def empty_planner(packet):
        # Only the real Curator can propose music in this run.
        return {'reply':'', 'direction':'', 'reason':'No fixture planner changes.',
                'trackIds':[], 'search':None, 'mixTransitions':None}, {'responseId':'seeded-fixture'}

    def advance(self, seconds):
        self.session.check()
        self.decks.sleep(seconds)
        # A scoped lookup can read SQLite on a separate worker. Give the
        # worker CPU time before advancing a synthetic deadline.
        if (self.catalog.dated or self.session.state.get('curatorOpeningGenres')) and (
                self.curator.future and not self.curator.future.done()):
            sleep(.002)
        with self.session.lock:
            state = self.session.state
            confirmed = sum(link.get('verified') is True for link in state['transitions'])
            if confirmed >= self.handoffs:
                self.stop_reason = 'coverage reached'
                self.session.stop()
            elif self.decks.seconds >= self.handoffs*30+300:
                self.stop_reason = 'simulated time limit'
                self.session.stop()
            elif self.drop_after and self.failure_at is None and state['phase'] == 'playing':
                self.drop_stream(state)

    def drop_stream(self, state):
        index = self.drop_after
        if state['index'] != index or not self.session.pair_decks or len(state['order']) <= index+1:
            return
        outgoing, incoming = self.session.pair_decks
        with self.decks.lock:
            current, successor = (self.decks.decks[number] for number in (outgoing, incoming))
            if (not current.playing or current.clock < 20 or not successor.track or successor.playing
                    or current.track['id'] != state['order'][index]['id']
                    or successor.track['id'] != state['order'][index+1]['id']):
                return
            current.playing = False
            self.failure_at = self.decks.seconds
            self.decks.dropped_recording = current.track['id']

    def run(self, timeout):
        from hyphy_curator import opening, sources as public_sources
        from hyphy_engine import copilot_commands, cue_planner, opening_playback, vdj_discovery, vdj_session

        with ExitStack() as stack:
            for module in (vdj_session, opening_playback, vdj_discovery, copilot_commands):
                stack.enter_context(patch.object(module, 'time', self.decks))
            stack.enter_context(patch.object(vdj_session, 'CatalogSearch',
                partial(vdj_discovery.CatalogSearch, clock=self.decks.monotonic)))
            for module in (vdj_session, opening_playback):
                stack.enter_context(patch.object(module, 'BackgroundAnalysis', self.decoded.pool))
            stack.enter_context(patch.object(cue_planner, 'read_scan', self.decoded.read_scan))
            stack.enter_context(patch.object(public_sources, 'public_catalog_search', lambda: self.catalog))
            stack.enter_context(patch.object(opening, '_musicbrainz_recordings', self.catalog.historical_page))
            stack.enter_context(patch.object(opening, '_HISTORICAL_CATALOG', opening._HistoricalCatalog()))
            return self.drive(timeout)

    def drive(self, timeout):
        self.agent.enable(True, seconds=240, requests=6)
        self.agent.message(self.case['prompt'], source='voice', message_id=self.case['id'],
                           approved=True, approve_preparation=True)
        deadline = perf_counter()+timeout
        while perf_counter() < deadline:
            self.agent.tick()
            workers = (self.session.worker, self.agent.worker)
            if not any(worker and worker.is_alive() for worker in workers):
                if not (self.agent.curated_job or self.agent.awaiting_catalog or self.agent.playback_pending()):
                    break
            sleep(.002)
        else:
            self.stop_reason = 'worker deadline exceeded'
            self.session.stop()
        if self.session.worker:
            self.session.worker.join(timeout=1)
        return self.result()

    def result(self):
        from hyphy_engine.dj_discovery import credit, normalized

        state = self.session.snapshot()
        started = [entry for entry in self.decks.audit if entry['kind'] in ('start', 'start_synced')]
        recovering = [entry for entry in self.decks.audit if entry['kind']=='fixture-stream-promoted']
        landed = [(a['recordingId'], b['recordingId']) for a,b in zip(started, started[1:])]
        confirmed = [(link['from'],link['to']) for link in state['transitions'] if link.get('verified') is True]
        emergency = (self.decks.dropped_recording, recovering[0]['recordingId']) if len(recovering)==1 else None
        expected = [pair for pair in landed if pair != emergency]
        intervals = [round(b['at']-a['at'],4) for a,b in zip(started, started[1:])
                     if (a['recordingId'],b['recordingId'])!=emergency]
        errors = [abs(value-30) for value in intervals]
        ids = [entry['recordingId'] for entry in started]
        rows = {row['id']: row for row in self.rows}
        played = [rows[recording] for recording in ids]
        adjacent = sum(bool(credit(a['artist']) & credit(b['artist'])) for a,b in zip(played, played[1:]))
        gaps = [at for at,audible in self.decks.timeline[self.decks.first_on_air_sample:]
                if started and at < started[-1]['at'] and not audible]
        paused = not any(deck.playing for deck in self.decks.decks.values())
        opener = self.case['opener']
        first = played[0] if played else {}
        opened = (self.opening_decisions==1 and bool(started) and
                  (not opener.get('artist') or normalized(opener['artist']) in credit(first.get('artist'))) and
                  (not opener.get('title') or normalized(first.get('title'))==normalized(opener['title'])) and
                  any(event['kind']=='curated-opening' and event['recordingId']==ids[0]
                      for event in self.decks.audit))
        stayed_in_genre = bool(played) and all(row['genre']==played[0]['genre'] for row in played)
        scope_checks = {'guardedOpener':opened, 'linkedOccurrences':confirmed==expected,
                        'handoffHorizon':len(confirmed)>=self.handoffs, 'adjacentArtistRotation':adjacent==0,
                        'uniqueRecordings':len(set(ids))==len(ids), 'genreContinued':stayed_in_genre,
                        'pausedAtStop':paused and state['phase']=='stopped' and self.stop_reason=='coverage reached',
                        'cadenceWithinTwoSeconds':bool(errors and max(errors)<=2)}
        if year := opener.get('startYear'):
            scope_checks['eraContinued'] = bool(played) and all(year <= row['year'] < year+10 for row in played)
        if self.drop_after is None:
            scope_checks['semanticMixerSignal']=not gaps
        else:
            scope_checks['recoveredExactSuccessor']=bool(emergency and emergency in landed and self.failure_at is not None)
        return {
            'case':self.case['id'], 'request':self.case['prompt'], 'status':'pass' if all(scope_checks.values()) else 'fail',
            'targetHandoffs':self.handoffs, 'verifiedHandoffs':len(confirmed), 'fixtureStarts':len(started),
            'fixtureActiveSeconds':round(self.decks.playback_seconds,4), 'medianTimingErrorSeconds':round(median(errors),4) if errors else None,
            'worstTimingErrorSeconds':round(max(errors),4) if errors else None, 'entryIntervalsSeconds':intervals,
            'fixtureProviders':sorted({row['catalog']['provider'] for row in played}),
            'historicalPageOffsets':sorted(set(self.catalog.page_offsets)), 'adjacentSharedArtistCount':adjacent,
            'fixtureGapSamples':gaps, 'fixtureEmergencyCut':emergency,
            'fixtureRecoverySeconds':round(recovering[0]['at']-self.failure_at,4) if emergency else None,
            'statusMessage':state['message'], 'finishReason':self.stop_reason or 'engine settled',
            'checks':scope_checks,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--case',action='append',help='Select a spoken prompt ID. Repeat to run several.')
    parser.add_argument('--seed',type=int,help='Draw one prompt per artist, title, genre, era, and mood category.')
    parser.add_argument('--handoffs',type=int,choices=(30,40),default=40)
    parser.add_argument('--drop-after',type=int,help='Drop the active stream once after this many handoffs.')
    parser.add_argument('--timeout',type=float,default=90)
    options = parser.parse_args()
    if options.case and options.seed is not None:
        parser.error('Choose explicit cases or a random seed.')
    if options.drop_after is not None and not 0 < options.drop_after < options.handoffs:
        parser.error('Choose a stream drop after one handoff and before the final handoff.')
    if not 0 < options.timeout < float('inf'):
        parser.error('Use a positive, finite worker timeout.')
    corpus = {row['id']:row for row in json.loads(PROMPTS.read_text())}
    selection = options.case or DEFAULT_CASES
    if options.seed is not None:
        rng = Random(options.seed)
        selection = [rng.choice([key for key in corpus if key.startswith(prefix + '-')])
                     for prefix in ('artist','title','genre','era','mood')]
    if missing := set(selection) - corpus.keys():
        parser.error('Unknown prompt IDs: ' + ', '.join(sorted(missing)))
    rows = []
    for key in selection:
        with test_environment():
            try:
                run = SeededSet(corpus[key], options.handoffs, options.drop_after)
            except ModuleNotFoundError as exc:
                if exc.name != 'hyphy_curator':
                    raise
                parser.error('Install the Engine Curator dependency before running this suite.')
            try:
                rows.append(run.run(options.timeout))
            finally:
                run.session.crate.close()
    print(json.dumps({'scope':'semantic deck, decoded features, and catalog fixtures',
                      'unverified':['live speech', 'real providers', 'native audio', 'mix sound quality'],
                      'cases':rows}, indent=2, allow_nan=False))
    return int(not all(row['status']=='pass' for row in rows))


if __name__ == '__main__':
    raise SystemExit(main())
