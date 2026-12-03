#!/usr/bin/env python3
"""Replay spoken requests through Curator and Engine against a semantic booth."""
from contextlib import ExitStack
from datetime import date, datetime, timezone
from functools import partial
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
from random import Random
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
import traceback
from threading import Event, Lock, RLock, local
from time import perf_counter, sleep
from types import SimpleNamespace
from unittest.mock import patch
from uuid import NAMESPACE_OID, uuid5

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'tests/eval')]

from test_isolation import test_environment

PROMPTS = ROOT / 'tests/fixtures/curator-opening-prompts.json'
EVIDENCE_SCOPE = 'Curator and Engine with authored interpretations, catalog, decoded features, and semantic decks'
UNVERIFIED = ['language model interpretation', 'live speech', 'real providers', 'native audio', 'mix sound quality']
DEFAULT_CASES = ('artist-daft-punk', 'artist-forrest-frank', 'title-one-more-time',
                 'genre-disco', 'mood-late-vinyl', 'era-eighties-house')
MOODS = {'mood-warmup':'House', 'mood-late-vinyl':'Deep House', 'mood-feel-good':'Disco',
         'mood-slow-morning':'Jazz', 'mood-surprise':'House'}
ARTIST_GENRES = {'Forrest Frank':'Contemporary Christian', 'Daft Punk':'French House',
                 'Dom Dolla':'Tech House', 'Nina Simone':'Jazz', 'The Orb':'Ambient House',
                 'Avicii':'Progressive House', 'Stardust':'French House'}
TEMPO_RANGES = {
    'ambient house': (100, 117), 'disco': (107, 124), 'drum & bass': (168, 176),
    'funk': (95, 116), 'hip hop': (88, 104), 'jazz': (88, 122),
    'soul': (92, 117), 'techno': (124, 137), 'trance': (129, 142),
    'uk garage': (125, 134), 'contemporary christian': (98, 120),
}


def seeded_selection(corpus, seed):
    rng = Random(seed)
    selection = []
    for category in ('artist', 'title', 'genre', 'era', 'mood'):
        matches = [key for key, row in corpus.items()
                   if row.get('category', key.partition('-')[0]) == category]
        if not matches:
            raise ValueError(f'The fixture corpus has no {category} prompts for the seeded draw.')
        selection.append(rng.choice(matches))
    return selection


def sources(case):
    from seeded_decks import fixture_recording

    opener = case['opener']
    artist = opener.get('artist') or 'Fixture opener artist'
    genre = (opener.get('genres') or [opener.get('fixtureGenre') or
                                     MOODS.get(case['id'], ARTIST_GENRES.get(artist, 'House'))])[0]
    profile = case.get('fixtureProfile')
    rng = Random(profile) if profile is not None else None
    center_bpm = rng.randint(*TEMPO_RANGES.get(genre.casefold(), (116, 129))) if rng else 124
    artist_pool = tuple(f'Fixture related artist {i}' for i in range(rng.randint(9, 19) if rng else 5))
    title = opener.get('title') or 'Fixture opening track'
    year = opener.get('startYear')
    tail_providers = ('beatport', 'apple-music') if artist == 'Forrest Frank' else ('beatport',)
    rows = [fixture_recording(0, title, artist, genre, center_bpm, 'beatport', year + 5 if year else None)]
    credits = list(artist_pool)
    for index in range(1, 67):
        if rng and (index-1) % len(credits) == 0:
            rng.shuffle(credits)
        tempo = center_bpm + (rng.choice((-2,-1,0,1,2)) if rng else 0)
        rows.append(fixture_recording(index, f'Fixture cut {index:02d}',
                    credits[(index-1) % len(credits)], genre, tempo,
                    tail_providers[index % len(tail_providers)], year + 5 if year else None))
    if case['category'] in ('genre', 'mood', 'era'):
        wrong_genre = fixture_recording(70, f'{genre} guest cut', artist_pool[1], 'Gospel',
                                        center_bpm, 'beatport', year+5 if year else None)
        rows.insert(1, {**wrong_genre, 'fixtureDecoy':'genre'})
    if year:
        wrong_era = fixture_recording(71, f'{genre} anniversary single', artist_pool[2],
                                      genre, center_bpm, 'beatport', year+5)
        rows.insert(2, {**wrong_era, 'fixtureDecoy':'era', 'fixtureReleaseYear':year+15})
    base = rows[0]
    alternate = fixture_recording(72, base['title']+' (Extended Mix)', base['artist'],
                                  genre, center_bpm, 'beatport', year+5 if year else None)
    return [*rows, {**alternate, 'remix':'Extended Mix', 'fixtureDecoy':'edition'}], artist_pool


class Catalog:
    """Authored public results with exact relative popularity and release provenance."""

    observed_at = datetime(2026, 12, 1, tzinfo=timezone.utc)

    def __init__(self, rows):
        self.rows = rows
        self.recordings = tuple(self.recording(row) for row in rows)
        self.dated_by_catalog = {row['catalog']['track_id']:self.dated_recording(row)
                                 for row in rows if 'year' in row}
        self.dated = tuple(self.dated_by_catalog.values())
        self.page_offsets = []

    def recording(self, row):
        from hyphy_curator.catalog import Recording

        provider = row['catalog']
        return Recording(provider['provider'], provider['track_id'], row['title'], (row['artist'],),
                         '', (row['genre'],), row['bpm'], camelot=row['camelot'], duration_seconds=row['duration'],
                         version=row.get('remix'),
                         popularity_percentile=99 if row is self.rows[0] or row.get('fixtureDecoy') in ('era','genre') else 60,
                         popularity_observed_at=self.observed_at.isoformat())

    @staticmethod
    def dated_recording(row):
        from hyphy_curator.opening import DatedRecording, ReleaseEvidence

        provider = row['catalog']
        identifier = '10000000-0000-0000-0000-' + provider['track_id'].zfill(12)
        reference = ('musicbrainz', identifier)
        url = 'https://musicbrainz.org/recording/' + identifier
        release = date(row.get('fixtureReleaseYear', row['year']), 1, 1)
        return DatedRecording(*reference, row['title'], (row['artist'],), url, (row['genre'],), row['bpm'],
                              released_on=release, duration_seconds=row['duration'], camelot=row['camelot'],
                              version=row.get('remix'),
                              release_evidence=ReleaseEvidence(reference, release, url, 'year', row.get('remix')))

    def historical_page(self, brief, *, hints=(), offset=0):
        from hyphy_curator.opening import MAX_CATALOG_RESULTS

        self.page_offsets.append(offset)
        return self.dated[offset:offset+MAX_CATALOG_RESULTS]

    def search_artist(self, name, *, limit):
        from hyphy_engine.dj_discovery import normalized

        return [row for row in self.recordings if normalized(row.artists[0]) == normalized(name)][:limit]

    def search_genre(self, genre, *, limit, page):
        from seeded_decks import fixture_genre_lookup_key

        key = fixture_genre_lookup_key(genre)
        matches = [row for row in self.recordings if fixture_genre_lookup_key(row.genres[0]) == key]
        return matches[page*limit:(page+1)*limit]


class SeededSet:
    def __init__(self, case, handoffs, drop_after, *, audio_mode='semantic', scheduled=False):
        from hyphy_curator.artist_relations import ArtistRelationCache
        from hyphy_engine.dj_agent import DJAgent
        from hyphy_engine.hyphy_curator_refill import HyphyCuratorRefill
        from hyphy_engine.vdj_session import DJSession
        from seeded_analysis import DecodedEvidence
        from seeded_decks import FixtureTransport
        from seeded_work import FixtureWorkSchedule

        self.case, self.handoffs, self.drop_after = case, handoffs, drop_after
        self.entry_seconds = case.get('entrySeconds', 30)
        self.cadence = tuple(case.get('fixtureCadence') or (self.entry_seconds,))
        self.runway_seconds = 300 + sum(self.cadence[i % len(self.cadence)] for i in range(handoffs))
        self.request_source = case.get('source', 'voice')
        self.rows, self.related = sources(case)
        self.catalog = Catalog(self.rows)
        self.audio_frames = [] if audio_mode == 'synthesized-pcm' else None
        self.decks = FixtureTransport(self.rows,audio_frames=self.audio_frames)
        self.work_schedule = FixtureWorkSchedule(self.decks.monotonic) if scheduled else None
        self.decks.work_schedule = self.work_schedule
        self.decoded = DecodedEvidence(self.rows, cadence=self.cadence if case.get('fixtureCadenceCoverage') else (),
                                       scheduled=scheduled)
        self.curator = HyphyCuratorRefill(enabled=True, clock=self.decks.monotonic,
            wall_clock=self.fixture_wall_clock if scheduled else None,
            artist_relations=ArtistRelationCache(lookup=self.artist_radio,**(
                {'clock':self.fixture_wall_clock} if scheduled else {})))
        self.session = DJSession(Lock(), playback=self.decks, catalog=self.decks, loader=self.decks,
                                 discovery=self.curator)
        self.session.native_analysis = True
        self.session.sleep = self.advance
        self.opening_decisions = 0
        self.opening_inputs = []
        self.opening_timing = None
        self.opening_timing_reply = None
        self.agent = DJAgent(self.session, evaluator=self.empty_planner,
                             clock=self.decks.time, opening_resolver=self.opening)
        self.failure_at = None
        self.stop_reason = None
        self.reserve_at_entries = {}
        self.offered_decoys = set()
        self.covered_at = None
        self.timed_policy_samples = set()

    def fixture_wall_clock(self):
        return datetime.fromtimestamp(self.decks.time(),timezone.utc)

    def opening(self, text, candidates, crate):
        from hyphy_curator.opening import recommend_opening
        from hyphy_engine import curated_opening

        self.opening_inputs.append(text)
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
        if self.work_schedule is None and (self.catalog.dated or self.session.state.get('curatorOpeningGenres')) and (
                self.curator.future and not self.curator.future.done()):
            sleep(.002)
        if self.work_schedule is not None and self.agent.playback_pending():
            # Reconcile the opening at a transport checkpoint before the
            # worker can reach the end of the synthetic set.
            with self.agent.lock:
                self.agent.advance_playback()
        with self.session.lock:
            state = self.session.state
            if (self.case.get('timedOpening') and state['phase'] in ('playing','mixing')
                    and (state.get('startup') or {}).get('id') and state.get('startedAt')):
                self.timed_policy_samples.add((tuple(state.get('entryCadence') or ()),
                                               state.get('entryCadenceAnchor')))
            if state['phase']=='playing' and state['index']>=0:
                self.reserve_at_entries.setdefault(state['index'], len(state['order'])-state['index']-1)
                if not self.offered_decoys:
                    # Include tempting native cache candidates in addition to
                    # the authored public catalog pages and exact lookups.
                    for row in self.rows:
                        if row.get('fixtureDecoy'):
                            self.session.remember_record(row, source='seeded evaluation catalog', query=row['title'])
                            self.offered_decoys.add(row['id'])
            advanced = {row['recordingId'] for row in self.decks.advancing_starts}
            confirmed = sum(link.get('verified') is True and link['from'] in advanced and link['to'] in advanced
                            for link in state['transitions'])
            if confirmed >= self.handoffs:
                self.covered_at = self.decks.seconds
                self.stop_reason = 'coverage reached'
                self.session.stop()
            elif self.decks.seconds >= self.runway_seconds:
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
            stack.enter_context(patch.object(vdj_session, 'track_seconds', lambda: self.entry_seconds))
            if self.work_schedule is not None:
                self.schedule_workers(stack)
            if self.case.get('timedOpening'):
                stack.enter_context(patch.dict(os.environ,
                    {'HYPHY_ENGINE_ROLLING_ENTRY_CADENCE':','.join(map(str, self.cadence))}))
            self.session.state['secondsPerTrack'] = self.entry_seconds
            return self.drive(timeout)

    def schedule_workers(self, stack):
        from hyphy_engine import (curated_opening, dj_agent, hyphy_curator_refill, opening_playback,
                                  opening_recovery, opening_successor, rolling_queue, vdj_mixing, vdj_session)

        schedule = self.work_schedule
        for module in (curated_opening,hyphy_curator_refill):
            stack.enter_context(patch.object(module,'Thread',schedule.thread))
        threading = SimpleNamespace(Thread=schedule.thread,Event=Event,RLock=RLock,local=local)
        for module in (dj_agent,vdj_session):
            stack.enter_context(patch.object(module,'threading',threading))
        stack.enter_context(patch.object(opening_playback,'threading',
                                         SimpleNamespace(Thread=schedule.cache_comparison_thread)))
        for module in (opening_recovery,opening_successor,vdj_mixing):
            stack.enter_context(patch.object(module,'time',self.decks))
        stack.enter_context(patch.object(rolling_queue,'monotonic',self.decks.monotonic))
        wall_clock = self.fixture_wall_clock

        class FixtureDatetime(datetime):
            @classmethod
            def now(cls,tz=None):
                return wall_clock().astimezone(tz) if tz is not None else wall_clock().replace(tzinfo=None)

        stack.enter_context(patch.object(hyphy_curator_refill,'datetime',FixtureDatetime))

    def drive(self, timeout):
        if self.request_source == 'voice':
            self.agent.enable(True, seconds=240, requests=6, talk=True)
        self.request_set()
        if self.work_schedule is not None:
            return self.drive_scheduled(timeout)
        deadline = perf_counter()+timeout
        quiet_since = None
        while perf_counter() < deadline:
            self.agent.tick()
            workers = (self.session.worker, self.agent.worker)
            work_in_progress = any(worker and worker.is_alive() for worker in workers)
            work_in_progress |= bool(self.agent.curated_job or self.agent.awaiting_catalog or self.agent.playback_pending())
            if work_in_progress:
                quiet_since = None
            elif quiet_since is None:
                quiet_since = perf_counter()
            elif perf_counter() - quiet_since >= .08:
                break
            sleep(.002)
        else:
            self.stop_reason = 'worker deadline exceeded'
            self.session.stop()
        if self.session.worker:
            self.session.worker.join(timeout=1)
        return self.result()

    def request_set(self):
        options = {'source':self.request_source, 'approved':True, 'approve_preparation':True}
        case_id = self.case['id']
        first = self.agent.message(self.case['prompt'], message_id=case_id, **options)
        question = first.get('clarification') or {}
        has_question = question.get('kind')=='opening-timing' and question.get('requestId')==case_id
        answer = self.case.get('openingTimingAnswer')
        if not has_question and answer is None:
            return
        no_work = not (first.get('playbackRequest') or self.opening_inputs or self.agent.curated_job
                       or self.agent.awaiting_catalog or self.session.active or self.decks.audit)
        self.opening_timing = {'question':question['question'] if has_question else None,
                               'heldBeforeAnswer':has_question and no_work, 'answer':None, 'confirmed':False,
                               'resolverCallsBeforeAnswer':len(self.opening_inputs)}
        if not (has_question and no_work and answer is not None):
            return
        self.opening_timing_reply = uuid5(NAMESPACE_OID, f'{case_id}/opening-timing-answer').hex
        self.agent.message(answer, message_id=self.opening_timing_reply, **options)
        self.opening_timing['answer'] = answer

    def drive_scheduled(self, timeout):
        schedule = self.work_schedule
        deadline = perf_counter()+timeout  # Host watchdog, never an outcome clock.
        for _ in range(128):
            if perf_counter()>=deadline:
                break
            self.agent.tick()
            if schedule.next_ready_at is not None:
                self.decks.sleep(max(0,schedule.next_ready_at-self.decks.monotonic()))
            elif not (self.agent.curated_job or self.agent.awaiting_catalog or self.agent.playback_pending()):
                return self.result()
        raise RuntimeError('The scheduled fixture did not settle within its control budget.')

    def result(self):
        from hyphy_engine.dj_discovery import credit, normalized
        from hyphy_engine.track_metadata import remember_work, repeats_work

        state = self.session.snapshot()
        request = self.agent.playback_request or {}
        if self.opening_timing is not None:
            from seeded_journal import retains_opening_brief

            brief = self.opening_inputs[0] if len(self.opening_inputs)==1 else None
            self.opening_timing.update(resolverCalls=len(self.opening_inputs), resolvedBrief=brief)
            self.opening_timing['confirmed'] = (self.opening_timing_reply is not None
                                               and request.get('id')==self.opening_timing_reply
                                               and request.get('curatedOpening') is True
                                               and retains_opening_brief(self.case['prompt'],brief))
        commands = [entry for entry in self.decks.audit if entry['kind'] in ('start', 'start_synced')]
        started = self.decks.advancing_starts
        recovering = [entry for entry in self.decks.audit if entry['kind']=='fixture-stream-promoted']
        landed = [(a['recordingId'], b['recordingId']) for a,b in zip(started, started[1:])]
        confirmed = [(link['from'],link['to']) for link in state['transitions'] if link.get('verified') is True]
        emergency = (self.decks.dropped_recording, recovering[0]['recordingId']) if len(recovering)==1 else None
        expected = [pair for pair in landed if pair != emergency]
        def intervals(timestamp):
            return [round(b[timestamp]-a[timestamp],4) for a,b in zip(started,started[1:])
                    if (a['recordingId'],b['recordingId'])!=emergency]

        observed_intervals = intervals('firstAdvancingReadAt')
        command_intervals = intervals('commandAt')
        requested_intervals = [self.cadence[i % len(self.cadence)] for i, pair in enumerate(landed)
                               if pair != emergency]
        errors = [abs(value-target) for value,target in zip(observed_intervals,requested_intervals,strict=True)]
        ids = [entry['recordingId'] for entry in started]
        rows = {row['id']: row for row in self.rows}
        played = [rows[recording] for recording in ids]
        adjacent = sum(bool(credit(a['artist']) & credit(b['artist'])) for a,b in zip(played, played[1:]))
        played_works = (set(), set())
        duplicate_works = 0
        for row in played:
            duplicate_works += repeats_work(row, played_works)
            remember_work(played_works, row)
        coverage_end = round(self.covered_at if self.covered_at is not None else self.decks.seconds, 3)
        gaps = [at for at,audible in self.decks.timeline[self.decks.first_on_air_sample:]
                if not audible and started and at <= coverage_end]
        outside_gap = gaps
        recovery_seconds = None
        if emergency and self.failure_at is not None:
            endpoint = recovering[0]['at']
            outside_gap = [at for at in gaps if not round(self.failure_at,3) < at <= round(endpoint,3)]
            recovery_seconds = round(endpoint-self.failure_at,4)
        paused = not any(deck.playing for deck in self.decks.decks.values())
        opener = self.case['opener']
        first = played[0] if played else {}
        observed_artist = first.get('artist')
        opening_credits = credit(observed_artist) | {normalized(observed_artist)}
        opened = (self.opening_decisions==1 and bool(started) and
                  (not opener.get('artist') or normalized(opener['artist']) in opening_credits) and
                  (not opener.get('title') or normalized(first.get('title'))==normalized(opener['title'])) and
                  any(event['kind']=='curated-opening' and event['recordingId']==ids[0]
                      for event in self.decks.audit))
        stayed_in_genre = bool(played) and all(row['genre']==played[0]['genre'] for row in played)
        command_order = [(row['deck'],row['recordingId'],row['at']) for row in commands]
        advances = [(row['deck'],row['recordingId'],row['commandAt']) for row in started]
        decoys = {row['id']:row['fixtureDecoy'] for row in self.rows if 'fixtureDecoy' in row}
        invalid_decoys = [decoys[record] for record in ids if decoys.get(record) in ('genre','era')]
        scope_checks = {'guardedOpener':opened, 'linkedOccurrences':confirmed==expected,
                        'commandsHaveAdvancingReadback':command_order==advances,
                        'decoysWereOffered':self.offered_decoys==decoys.keys(),
                        'genreAndEraDecoysRejected':not invalid_decoys,
                        'openerEditionNotReplayed':not any(decoys.get(record)=='edition' for record in ids),
                        'uniqueWorks':duplicate_works==0,
                        'handoffHorizon':len(confirmed)>=self.handoffs, 'adjacentArtistRotation':adjacent==0,
                        'uniqueRecordings':len(set(ids))==len(ids), 'genreContinued':stayed_in_genre,
                        'pausedAtStop':paused and state['phase']=='stopped' and self.stop_reason=='coverage reached',
                        'cadenceWithinTwoSeconds':bool(errors and max(errors)<=2)}
        if self.case.get('timedOpening'):
            scope_checks['declaredTimingPolicy'] = self.timed_policy_samples == {(self.cadence,0)}
        era_identities = {}
        if year := opener.get('startYear'):
            def expected_release(row):
                recording = self.catalog.dated_by_catalog.get(row['catalog']['track_id'])
                if not recording or not recording.release_evidence:
                    return None
                proof = recording.release_evidence
                return {'year':proof.first_released_on.year, 'sourceUrl':proof.source_url,
                        'recordingReference':list(proof.recording_reference), 'precision':proof.precision}

            committed = {row['id']:row.get('firstRelease') for row in state['order']}
            era_identities = {row['id']:committed.get(row['id']) for row in played}
            scope_checks['eraContinued'] = bool(played) and all(
                (proof := expected_release(row)) and year <= proof['year'] < year+10
                and proof==era_identities[row['id']] for row in played)
        scope_checks['semanticMixerSignalOutsideFault']=not outside_gap
        if self.drop_after is not None:
            scope_checks['recoveredExactSuccessor']=bool(emergency and emergency in landed and
                                                        recovery_seconds is not None and 0 < recovery_seconds <= 2)
        if self.case.get('openingTimingAnswer') is not None:
            scope_checks['openingTimingConfirmed'] = self.opening_timing['confirmed']
        reserve = list(self.reserve_at_entries.values())
        rolling_reserve = [remaining for position, remaining in self.reserve_at_entries.items() if position>0]
        active_since_readback = (self.decks.playback_seconds - started[0]['activePlaybackAt']) if started else 0
        score_groups = {
            'openingFit': ('guardedOpener', 'genreContinued', 'eraContinued', 'openingTimingConfirmed'),
            'queueContinuity': ('handoffHorizon', 'uniqueWorks', 'uniqueRecordings', 'adjacentArtistRotation'),
            'mixTiming': ('cadenceWithinTwoSeconds', 'commandsHaveAdvancingReadback', 'linkedOccurrences', 'declaredTimingPolicy'),
            'mixerContinuity': ('semanticMixerSignalOutsideFault', 'recoveredExactSuccessor', 'pausedAtStop'),
        }
        scores = {}
        for group, names in score_groups.items():
            observed_checks = [scope_checks[name] for name in names if name in scope_checks]
            scores[group] = round(10 * sum(bool(check) for check in observed_checks) / len(observed_checks), 2)
        score = round(sum(scores.values()) / len(scores), 2)
        result = {
            'case':self.case['id'], 'request':self.case['prompt'], 'status':'pass' if all(scope_checks.values()) else 'fail',
            'source': self.request_source, 'entrySeconds': self.entry_seconds,
            'entryCadence': list(self.cadence), 'requestedIntervalsSeconds': requested_intervals,
            'fixtureProfile': self.case.get('fixtureProfile'),
            'fixtureCadenceCoverage': self.case.get('fixtureCadenceCoverage', False),
            'fixturePlayed': [{key: row[key] for key in ('id','title','artist','genre','bpm','camelot')} for row in played],
            'timedOpening': self.case.get('timedOpening', False),
            'observedTimedPolicies': sorted(self.timed_policy_samples),
            'receiptStatus': request.get('status'),
            'receiptDetail': request.get('message'),
            'score': score, 'scoreBreakdown': scores, 'scoreScope': EVIDENCE_SCOPE,
            'targetHandoffs':self.handoffs, 'verifiedHandoffs':len(confirmed), 'fixtureStarts':len(started),
            'fixtureStartCommands':len(commands),
            'fixtureActiveSecondsAfterAdvancingRead':round(active_since_readback,4),
            'medianTimingErrorSeconds':round(median(errors),4) if errors else None,
            'worstTimingErrorSeconds':round(max(errors),4) if errors else None,
            'advancingDeckIntervalsSeconds':observed_intervals, 'commandIntervalsSeconds':command_intervals,
            'advancingDeckReceipts':started,
            'fixtureProviders':sorted({row['catalog']['provider'] for row in played}),
            'historicalPageOffsets':sorted(set(self.catalog.page_offsets)), 'adjacentSharedArtistCount':adjacent,
            'fixtureGapSamples':gaps, 'fixtureGapSamplesOutsideFault':outside_gap,
            'fixtureEmergencyCut':emergency, 'fixtureRecoverySeconds':recovery_seconds,
            'releaseReceipts':era_identities,
            'offeredDecoys':sorted(decoys[record] for record in self.offered_decoys),
            'rejectedGenreAndEraDecoys':sorted(set(decoys.values())-{'edition'}-set(invalid_decoys)),
            'duplicateWorkCount':duplicate_works,
            'queueReserveAtEntries':{'observations':len(reserve), 'minimum':min(reserve,default=None),
                                     'median':median(reserve) if reserve else None,
                                     'minimumAfterOpener':min(rolling_reserve,default=None)},
            'statusMessage':state['message'], 'finishReason':self.stop_reason or 'engine settled',
            'checks':scope_checks,
        }
        if self.opening_timing is not None:
            result['openingTiming'] = self.opening_timing
            if self.opening_timing['question'] and self.opening_timing['answer'] is None:
                result.update(receiptStatus='awaiting-opening-timing-confirmation',
                              receiptDetail=self.opening_timing['question'],
                              finishReason='waiting for explicit playback confirmation')
        if self.work_schedule is not None:
            from seeded_work import policy
            result['fixtureWorkClock'] = policy()
        if self.audio_frames is not None:
            from hyphy_engine.fixture_pcm import review

            pcm = review(self.case,state['id'],self.handoffs,self.drop_after,self.audio_frames,started,
                         state['transitions'],self.decks.time()-self.decks.seconds)
            result.update(semanticStatus=result['status'],synthesizedPcm=pcm)
            if pcm['status'] != 'pass':
                result['status'] = 'fail'
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--case',action='append',help='Select a spoken prompt ID. Repeat to run several.')
    parser.add_argument('--seed',type=int,help='Draw one prompt per artist, title, genre, era, and mood category.')
    parser.add_argument('--handoffs',type=int,choices=(15,30,40),default=40)
    parser.add_argument('--fixtures', type=Path, default=PROMPTS, help='A generated or authored prompt corpus.')
    parser.add_argument('--all', action='store_true', help='Run every prompt in the selected corpus.')
    parser.add_argument('--timed-opening', action='store_true', help='Exercise supported timed rolling openers.')
    parser.add_argument('--entry-seconds', type=int, choices=(30,60),
                        help='Use the same entry interval for every selected fixture.')
    parser.add_argument('--workers', type=int, default=1, help='Process fixtures independently in parallel, up to eight.')
    parser.add_argument('--jsonl', type=Path, help='Save completed receipts and a private run manifest beside the file.')
    parser.add_argument('--resume', action='store_true', help='Continue the matching JSONL run without repeating completed cases.')
    parser.add_argument('--drop-after',type=int,help='Drop the active stream once after this many handoffs.')
    parser.add_argument('--scheduled-fixture-work',action='store_true',
                        help='Use simulated completion times for fixture discovery and decode.')
    parser.add_argument('--audio-metrics',dest='audio_mode',action='store_const',const='synthesized-pcm',default='semantic',
                        help='Measure rendered synthetic PCM from the executed fixture handoffs.')
    parser.add_argument('--timeout',type=float,default=90)
    parser.add_argument('--worker', action='store_true', help=argparse.SUPPRESS)
    options = parser.parse_args()
    if options.resume and (not options.jsonl or options.worker):
        parser.error('--resume needs a supervisor --jsonl file.')
    if sum((bool(options.case), options.seed is not None, options.all)) > 1:
        parser.error('Choose explicit cases, all cases or a random sample.')
    if not 1 <= options.workers <= 8:
        parser.error('Choose one to eight workers.')
    if options.drop_after is not None and not 0 < options.drop_after < options.handoffs:
        parser.error('Choose a stream drop after one handoff and before the final handoff.')
    if not 0 < options.timeout < float('inf'):
        parser.error('Use a positive, finite worker timeout.')
    fixtures = options.fixtures.resolve()
    fixture_bytes = fixtures.read_bytes()
    records = json.loads(fixture_bytes)
    corpus = {row['id']:row for row in records}
    if len(corpus) != len(records) or any(
        row.get('source', 'voice') not in ('voice', 'typed') or row.get('entrySeconds', 30) not in (30, 60)
        for row in records
    ):
        parser.error('Prompt IDs must be distinct and playback settings valid.')
    for row in records:
        if 'openingTimingAnswer' in row:
            answer = row['openingTimingAnswer']
            if not isinstance(answer,str) or not answer.strip() or len(answer)>240:
                parser.error('An opening timing answer must contain 1–240 characters.')
        profile = row.get('fixtureProfile')
        if profile is not None and (type(profile) is not int or not 0 <= profile < 2**32):
            parser.error('A fixture profile must be a 32-bit unsigned integer.')
        cadence = row.get('fixtureCadence')
        if cadence is not None and cadence not in ([30,60],[60,30]):
            parser.error('A mixed fixture cadence must alternate 30 and 60 seconds.')
        if type(row.get('fixtureCadenceCoverage', False)) is not bool:
            parser.error('Fixture cadence coverage must be a boolean.')
        if options.entry_seconds is not None:
            row['entrySeconds'] = options.entry_seconds
            row.pop('fixtureCadence',None)
        if options.timed_opening:
            row['timedOpening'] = True
        if row.get('fixtureCadence') and not row.get('timedOpening'):
            parser.error('Mixed cadence requires timed opening.')
    selection = options.case or (list(corpus) if options.all else DEFAULT_CASES)
    if options.seed is not None:
        try:
            selection = seeded_selection(corpus, options.seed)
        except ValueError as error:
            parser.error(str(error))
    if missing := set(selection) - corpus.keys():
        parser.error('Unknown prompt IDs: ' + ', '.join(sorted(missing)))
    if options.worker:
        if len(selection)!=1:
            parser.error('A worker runs exactly one case.')
        with test_environment():
            try:
                run = SeededSet(corpus[selection[0]],options.handoffs,options.drop_after,audio_mode=options.audio_mode,
                                scheduled=options.scheduled_fixture_work)
                score = run.run(options.timeout)
                print(json.dumps(score, allow_nan=False), flush=True)
            except BaseException:
                traceback.print_exc()
                sys.stderr.flush()
                os._exit(2)
            # The parent owns cleanup. Exit without restoring sockets while a
            # fixture worker might still be finishing a queued operation.
            os._exit(0)

    def exercise(key):
        command = [sys.executable, '-B', str(Path(__file__).resolve()), '--worker', '--case', key,
                   '--handoffs', str(options.handoffs), '--timeout', str(options.timeout),
                   '--fixtures', str(fixtures)]
        if options.entry_seconds is not None:
            command += ['--entry-seconds', str(options.entry_seconds)]
        if options.timed_opening:
            command += ['--timed-opening']
        if options.drop_after is not None:
            command += ['--drop-after', str(options.drop_after)]
        if options.scheduled_fixture_work:
            command += ['--scheduled-fixture-work']
        if options.audio_mode == 'synthesized-pcm':
            command += ['--audio-metrics']
        try:
            with TemporaryDirectory(prefix='hyphy-seeded-set-') as directory:
                completed = subprocess.run(command, capture_output=True, text=True, timeout=options.timeout+5,
                                           env={**os.environ,'TMPDIR':directory})
            if completed.returncode:
                return {'case':key, 'status':'runner-error',
                        'message':completed.stderr.strip() or f'Worker exited with code {completed.returncode}.'}
            try:
                result = json.loads(completed.stdout)
            except ValueError:
                return {'case':key, 'status':'runner-error', 'message':'Worker returned invalid JSON.'}
            if not isinstance(result,dict) or result.get('case') != key or result.get('status') not in ('pass','fail'):
                return {'case':key, 'status':'runner-error', 'message':'Worker returned an invalid case receipt.'}
            return result
        except subprocess.TimeoutExpired:
            return {'case':key, 'status':'runner-error', 'message':'Fixture subprocess exceeded its deadline.'}

    with ExitStack() as stack:
        journal, results = None, {}
        if options.jsonl:
            from seeded_journal import open_journal, run_manifest

            cases = [corpus[key] for key in selection]
            try:
                manifest = run_manifest(ROOT,fixture_bytes,cases,options)
                journal, results = stack.enter_context(open_journal(options.jsonl,manifest,cases,resume=options.resume))
            except (ValueError,OSError) as exc:
                parser.error(str(exc))
            directory = stack.enter_context(TemporaryDirectory(prefix='hyphy-seeded-manifest-'))
            fixtures = Path(directory)/'fixtures.json'
            fixtures.write_bytes(fixture_bytes)
        if any(index not in results for index in range(len(selection))):
            workers = stack.enter_context(ThreadPoolExecutor(max_workers=options.workers))
            futures = {workers.submit(exercise,key):index for index,key in enumerate(selection) if index not in results}
            try:
                for future in as_completed(futures):
                    index = futures[future]
                    result = future.result()
                    if journal:
                        try:
                            journal.validate(result,index)
                        except ValueError as exc:
                            result = {'case':selection[index], 'status':'runner-error',
                                      'message':f'Worker receipt rejected: {exc}'}
                        journal.append(index,result)
                    results[index] = result
            except KeyboardInterrupt:
                for future in futures:
                    future.cancel()
                if journal:
                    print('Evaluation interrupted. Completed receipts remain in the journal.',file=sys.stderr)
                return 130
    rows = [results[index] for index in range(len(selection))]
    print(json.dumps({'scope':EVIDENCE_SCOPE, 'unverified':UNVERIFIED, 'cases':rows}, indent=2, allow_nan=False))
    return int(not all(row['status']=='pass' for row in rows))


if __name__ == '__main__':
    raise SystemExit(main())
