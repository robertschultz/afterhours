"""Fixed decoder feature windows for the semantic playback fixture."""
from math import floor

from hyphy_engine import cue_planner
from seeded_decks import digest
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
        return FixturePreparation(revision, tracks, cache, self)


class FixturePreparation:
    """Replace just the native spare audio decode boundary."""

    def __init__(self, revision, tracks, cache, evidence):
        self.revision = revision
        self.tracks = tracks
        self.cache = dict(cache)
        self.evidence = evidence
        self.result = []
        self.done = False
        self.error = None
        self.analysis_timed_out = False
        self.catalog_miss = None
        self.analysis_miss = None
        self.decode_remaining = evidence.decode_seconds
        self.previous_service_at = None

    def step(self, connection, seconds):
        if seconds < 12 or self.done:
            self.previous_service_at = None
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
        self.done = True
        self.result = [self.evidence.report(track) for track in self.tracks]
        self.cache.update((row['id'], row) for row in self.result)

    def close(self, connection):
        pass

    def navigation_idle(self):
        return True

    def invalidate_catalog(self):
        pass

    def snapshot(self):
        return {'status': 'complete' if self.done else 'analyzing',
                'message': 'Fixture measured readbacks are ready.' if self.done else 'Fixture decode pending.',
                'completed': len(self.result), 'total': len(self.tracks), 'decks': []}
