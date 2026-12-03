"""Fixed decoder feature windows for the semantic playback fixture."""
from dataclasses import dataclass
from math import floor

from hyphy_engine import cue_planner
from hyphy_engine.playback import PlaybackError
from seeded_decks import SpareClaim, digest
from seeded_work import DECODE_POLL_SLICE, DECODE_SECONDS


class DecodedEvidence:
    """Deterministic decoded-feature fixtures. No file or plugin is read."""

    def __init__(self, rows, *, cadence=(), scheduled=False):
        self.rows = {t['engine']['selection_id']: t for t in rows}
        self.cadence = cadence
        self.scans = {}
        self.reports = {}
        self.generated = 0
        self.decode_seconds = DECODE_SECONDS if scheduled else 0

    def read_scan(self, selection_digest):
        selection_digest = selection_digest.removeprefix('fixture:')
        if selection_digest in self.rows:
            self.report(self.rows[selection_digest])
        return self.scans.get(selection_digest)

    def report(self, track):
        key = track['engine']['selection_id']
        if key not in self.reports:
            self.generated += 1
            beat = 60 / track['bpm']
            quarter = beat / 4
            duration = track['duration']
            rows = [{'seconds': i * quarter, 'duration': quarter, 'rmsDb': -17.,
                     'lowDb': -23., 'highDb': -30., 'crestDb': 8.}
                    for i in range(int(duration / quarter))]
            report_digest = digest('features:' + key)
            self.scans[key] = ({'features': rows}, report_digest)
            report = {'id': track['id'], 'title': track['title'], 'artist': track['artist'],
                      'genre': track['genre'], 'bpm': track['bpm'], 'camelot': track['camelot'],
                      'duration': duration, 'variableTempo': False, 'energyMap': {
                          'reportDigest': report_digest, 'coverage': 1},
                      'points': [{'label': 'realEnd', 'seconds': duration}]}
            blend = 16
            exits = {64, 96, 128, 160, 192, 224, 256}
            if self.cadence:
                # A continuous synthetic recording has steady measured signal
                # around the demand interval and a usable tail. Keep the sparse
                # windows in default fixtures to exercise a genuine cue miss.
                last_exit = 4 * floor(((duration - .5) / beat - blend) / 4)
                exits.add(last_exit)
                for interval in set(self.cadence):
                    desired_bar = 4 * round(interval / beat / 4)
                    exits.update(range(desired_bar - 8, desired_bar + 17, 4))
                exits = {exit_beat for exit_beat in exits if 32 <= exit_beat <= last_exit}
            candidates = []
            for exit_beat in sorted(exits):
                native = {'anchorBeat': 0, 'offsetBeats': 0, 'entryBeat': 0, 'entrySeconds': 0,
                          'introEndSeconds': blend * beat, 'exitBeat': exit_beat,
                          'exitSeconds': exit_beat * beat, 'endBeat': exit_beat + blend,
                          'endSeconds': (exit_beat + blend) * beat}
                row = cue_planner.candidate(report, rows, native,
                    {'medianRmsDb': -17, 'blendBeats': blend, 'spanBeats': exit_beat})
                row.update(replayVerified=True, gridSource='fixture grid and decoded features')
                candidates.append(row)
            self.reports[key] = {**report, 'cueCandidates': candidates}
        return self.reports[key]

    def pool(self, session, revision, tracks, cache):
        return FixturePreparation(session, revision, tracks, cache, self)


@dataclass
class FixturePreparationJob:
    track: dict
    deck: int
    claim: SpareClaim
    done: bool = False

    @property
    def loaded(self):
        return self.claim.selection_id


class FixturePreparation:
    """Replace just the native spare audio decode boundary."""

    def __init__(self, session, revision, tracks, cache, evidence):
        self.session = session
        self.revision = revision
        self.tracks = tracks
        self.pending = list(tracks)
        self.jobs = []
        self.cache = dict(cache)
        self.evidence = evidence
        self.result = []
        self.done = False
        self.closed = False
        self.error = None
        self.authorize = None
        self.analysis_timed_out = False
        self.catalog_miss = None
        self.analysis_miss = None
        self.decode_remaining = evidence.decode_seconds
        self.previous_service_at = None

    def step(self, connection, seconds):
        if seconds < 12:
            self.suspend()
            return
        if self.done or self.closed:
            return
        if self.authorize:
            self.authorize()
        held = [job for job in self.jobs if not job.done]
        spare_decks = self.session.preparation_decks()
        for job in held:
            if job.deck not in spare_decks:
                self.release(connection, job.deck)
        held = [job for job in self.jobs if not job.done]
        # Fixture loads settle immediately. Claim at most one per service slice
        # so another consumer can only see a child after its exact Load.
        if self.pending and len(held) < 2:
            for deck in spare_decks:
                if claim := connection.claim_preparation(deck, self.pending[0]):
                    child = FixturePreparationJob(self.pending.pop(0), deck, claim)
                    self.jobs.append(child)
                    held.append(child)
                    break
            if not held:
                self.error = 'Both fixture preparation decks are occupied.'
                self.done = True
                return
        if self.decode_remaining > 1e-9:
            at = connection.monotonic()
            if self.previous_service_at is not None:
                elapsed = at-self.previous_service_at
                # A gap while the scheduler owns playback earns no scan work.
                if 0 < elapsed <= DECODE_POLL_SLICE+1e-9:
                    self.decode_remaining -= elapsed
            self.previous_service_at = at
            if self.decode_remaining > 1e-9:
                return
        for job in held:
            self._finish(connection, job)
            row = self.evidence.report(job.track)
            self.result.append(row)
            self.cache[row['id']] = row
        self.done = not self.pending
        if not self.done:
            self.decode_remaining = self.evidence.decode_seconds
            self.suspend()

    def suspend(self):
        self.previous_service_at = None

    def _finish(self, connection, job):
        connection.release_preparation(job.deck, job.claim)
        job.done = True

    def release(self, connection, deck):
        for job in self.jobs:
            if job.deck == deck and not job.done:
                self._finish(connection, job)
                self.pending.insert(0, job.track)
                self.decode_remaining = self.evidence.decode_seconds
                self.suspend()
                return

    def close(self, connection):
        self.closed = True
        errors = []
        for job in self.jobs:
            if not job.done:
                try:
                    self._finish(connection, job)
                except PlaybackError as error:
                    errors.append(str(error))
        if errors:
            raise PlaybackError('; '.join(errors))

    def navigation_idle(self):
        return not self.pending

    def invalidate_catalog(self):
        # All fixture claims use an exact scoped identity and no browser cursor.
        pass

    def invalidate_cached_recording(self, track_id):
        self.cache.pop(track_id, None)

    def snapshot(self):
        return {'status': 'blocked' if self.error else 'complete' if self.done else 'analyzing',
                'message': self.error or ('Fixture measured readbacks are ready.' if self.done
                                          else 'Fixture decode pending.'),
                'completed': len(self.result), 'total': len(self.tracks),
                'decks': [{'deck': job.deck, 'trackId': job.track['id'], 'loaded': True, 'owned': True}
                          for job in self.jobs if not job.done]}
