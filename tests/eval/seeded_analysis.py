"""Fixed decoder feature windows for the semantic playback fixture."""
from hyphy_engine import cue_planner
from seeded_decks import digest


class DecodedEvidence:
    """Deterministic decoded-feature fixtures. No file or plugin is read."""

    def __init__(self, rows):
        self.rows = {t['engine']['selection_id']: t for t in rows}
        self.scans = {}
        self.reports = {}
        self.generated = 0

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
            candidates = []
            for exit_beat in (64, 96, 128, 160, 192, 224, 256):
                blend = 16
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

    def step(self, connection, seconds):
        if seconds < 12 or self.done:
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
