"""Persistent metadata for every recording considered by the DJ.

The archive never opens audio, talks to a provider, or changes a queue. Its
stable slots back the Catalog shelves; a separate, bounded session pool backs
planning. Exact engine identities remain mandatory when a record is loaded.
"""
import copy
from contextlib import closing, contextmanager
import json
import math
from pathlib import Path
import re
import sqlite3
import threading
import time
from types import MappingProxyType

from hyphy_engine.catalog import is_recording_id


FIELDS = set(('schema id engine catalog title artist album genre remix label year '
              'bpm key camelot duration energy playback_verified provenance '
              'missing_fields engineChecked artworkUrl artwork tags reason').split())
MAX_PAGE_SIZE = 64
MAX_INCLUDED = 64
WORKING_LIMIT = 48
EXACT_RECALL_LIMIT = 3
OPENING_ANALYSIS_AGE = 24 * 60 * 60
RECALLED_FACTS = (
    'schema','id','title','artist','album','genre','remix','label','year',
    'bpm','key','camelot','duration','energy','artworkUrl',
)


def _known_duration(record):
    value = record.get('duration')
    return value if type(value) in (int, float) and math.isfinite(value) and 0 < value <= 604800 else 0


def _sample_art(record):
    result = {key: str(record.get(key) or '')[:300] for key in ('id', 'title', 'artist')}
    artwork = record.get('artworkUrl')
    if isinstance(artwork, str) and 0 < len(artwork) <= 2048:
        result['artworkUrl'] = artwork
    return result


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _metadata(track):
    if (not isinstance(track, dict) or not isinstance(track.get('id'), str)
            or not 1 <= len(track['id']) <= 200):
        raise ValueError('A crate record needs an exact recording identity.')
    result = {k: copy.deepcopy(v) for k, v in track.items() if k in FIELDS}
    if len(_json(result)) > 64_000:
        raise ValueError('Crate metadata is too large.')
    return result


def recalled_metadata_body(track):
    """Project historical facts without any native analysis or playback grants."""
    body = {key: value for key in RECALLED_FACTS if key in track
            and ((value := track[key]) is None or type(value) in (str,int)
                 or type(value) is float and math.isfinite(value))}
    for field, keys in (('engine', ('name','selection_id','folder_id')),
                        ('catalog', ('provider','track_id'))):
        value = track.get(field)
        if isinstance(value, dict):
            body[field] = {key:value[key] for key in keys if isinstance(value.get(key), str)}
    if track.get('playback_verified') is False:
        body['playback_verified'] = False
    return body


def _merge(previous, incoming, *, measured=False):
    result = copy.deepcopy(previous)
    for key, value in incoming.items():
        # Optional unread browser fields do not erase previously known facts.
        if value is not None and value != '' and value != []:
            if isinstance(value, dict) and isinstance(result.get(key), dict):
                result[key] = {**result[key], **value}
            else:
                result[key] = value
        elif key not in result:
            result[key] = value
    # Browser tags can lag a measured grid. A later successful native analysis
    # may refine these values, but another metadata search must not undo it.
    if measured:
        # A fresh native unknown key is also evidence: do not keep an older
        # known key merely because sparse browser metadata preserves blanks.
        for key in ('bpm', 'key', 'camelot'):
            if key in incoming:
                result[key] = copy.deepcopy(incoming[key])
        result['engineChecked'] = True
    elif previous.get('engineChecked'):
        for key in ('bpm', 'key', 'camelot', 'engineChecked'):
            if key in previous:
                result[key] = previous[key]
        if isinstance(previous.get('provenance'), dict):
            result.setdefault('provenance', {})
            for key in ('bpm', 'key', 'camelot'):
                if key in previous['provenance']:
                    result['provenance'][key] = copy.deepcopy(previous['provenance'][key])
    if isinstance(result.get('missing_fields'), list):
        result['missing_fields'] = [k for k in result['missing_fields'] if result.get(k) is None]
    return result


class RecordCrate:
    def __init__(self, path=None, clock=time.time):
        self.lock = threading.RLock()
        self._closed = False
        self.clock = clock
        self.availability = None
        self.path = Path(path) if path is not None else None
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.is_symlink():
                raise ValueError('The local record crate cannot be a symbolic link.')
        self.db = sqlite3.connect(str(self.path) if self.path else ':memory:', check_same_thread=False, timeout=2)
        self.db.row_factory = sqlite3.Row
        if self.path:
            self.path.chmod(0o600)
            self.db.execute('PRAGMA journal_mode=WAL')
            self.db.execute('PRAGMA synchronous=NORMAL')
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS crate_meta (key TEXT PRIMARY KEY, value INTEGER NOT NULL);
            INSERT OR IGNORE INTO crate_meta VALUES ('revision', 0);
            CREATE TABLE IF NOT EXISTS records (
                slot INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
                metadata TEXT NOT NULL, origin TEXT NOT NULL,
                hard_text TEXT NOT NULL, soft_text TEXT NOT NULL,
                first_seen REAL NOT NULL, last_seen REAL NOT NULL,
                analysis_status TEXT NOT NULL, analyzed_at REAL
            );
            CREATE INDEX IF NOT EXISTS records_by_tempo ON records (json_extract(metadata, '$.bpm'));
            CREATE INDEX IF NOT EXISTS records_by_recency ON records (last_seen DESC, slot DESC);
            CREATE TABLE IF NOT EXISTS dig_terms (
                term TEXT PRIMARY KEY, dug_at REAL NOT NULL, examined INTEGER NOT NULL, added INTEGER NOT NULL
            );
        ''')
        self.db.commit()
        summary = self.db.execute("SELECT (SELECT count(*) FROM records) AS count, value AS revision "
                                  "FROM crate_meta WHERE key='revision'").fetchone()
        self._summary = MappingProxyType(dict(summary))
        # One startup pass; subsequent snapshots copy only these aggregates
        # and five real covers. No archive scan on the UI/telemetry lane.
        self._library = {'knownDurationSeconds': 0, 'durationKnownCount': 0, 'sampleArt': []}
        for row in self.db.execute('SELECT metadata FROM records ORDER BY slot'):
            metadata = json.loads(row['metadata'])
            duration = _known_duration(metadata)
            self._library['knownDurationSeconds'] += duration
            self._library['durationKnownCount'] += int(duration > 0)
            if len(self._library['sampleArt']) < 5:
                self._library['sampleArt'].append(_sample_art(metadata))

    # --- Names the digger may follow -------------------------------------
    DIG_AGAIN_SECONDS = 7 * 24 * 3600
    DIG_EMPTY_AGAIN_SECONDS = 3600   # a name that showed nothing is tried again sooner

    @staticmethod
    def _dig_names(metadata):
        """Artists (split out of collaborations), then the label and genre."""
        artists = [part.strip() for part in re.split(r',|&| feat\.? | ft\.? | x ', str(metadata.get('artist') or ''), flags=re.I)]
        for kind, values in (('artist', artists), ('label', [metadata.get('label')]), ('genre', [metadata.get('genre')])):
            for value in values:
                value = ' '.join(str(value or '').split())
                if 2 <= len(value) <= 80 and not any(ord(c) < 32 or ord(c) == 127 or c in '"`/\\*?[]{}#' for c in value):
                    yield kind, value

    def dig_candidates(self, limit=8):
        """Names already in the crate worth searching for, most common first.

        Artists come before labels and genres: an artist search is narrow and
        mostly new, a genre search is broad and mostly known. A name dug
        recently is left alone until it is stale.
        """
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError('Ask for 1 to 200 names.')
        with self.lock:
            now = self.clock()
            recent = {row['term'].casefold() for row in self.db.execute(
                'SELECT term FROM dig_terms WHERE (examined>0 AND dug_at>?) OR (examined=0 AND dug_at>?)',
                (now - self.DIG_AGAIN_SECONDS, now - self.DIG_EMPTY_AGAIN_SECONDS))}
            counts = {}
            for row in self.db.execute('SELECT metadata FROM records ORDER BY slot'):
                for kind, name in self._dig_names(json.loads(row['metadata'])):
                    key = name.casefold()
                    if key in recent:
                        continue
                    entry = counts.setdefault(key, [kind, name, 0])
                    entry[2] += 1
            rank = {'artist': 0, 'label': 1, 'genre': 2}
            ordered = sorted(counts.values(), key=lambda e: (rank[e[0]], -e[2]))
            return [name for _, name, _ in ordered[:limit]]

    def facts(self, limit=20000):
        """The plain facts of every stored recording, newest slot last.

        For the planner's lookups only: one read when an evaluation starts,
        never on the telemetry or UI lane.
        """
        with self.lock:
            return [json.loads(row['metadata']) for row in
                    self.db.execute('SELECT metadata FROM records ORDER BY slot LIMIT ?', (int(limit),))]

    def era_opening_leads(self, start_year):
        """Return a small cache of exact search leads, not playback authority."""
        with self.lock:
            rows = self.db.execute(
                "SELECT metadata FROM records WHERE json_extract(metadata, '$.year') BETWEEN ? AND ? "
                "ORDER BY analysis_status='analyzed' DESC, last_seen DESC LIMIT 12",
                (start_year, start_year+9)).fetchall()
        return [json.loads(row['metadata']) for row in rows]

    def opening_year_evidence(self, start_year, end_year):
        """Bound the warm opening evidence independently of prior queue history."""
        with self.lock:
            rows = self.db.execute(
                "SELECT metadata FROM records WHERE json_extract(metadata, '$.year') BETWEEN ? AND ? "
                "ORDER BY analysis_status='analyzed' DESC, last_seen DESC LIMIT 96",
                (start_year, end_year)).fetchall()
        return [json.loads(row['metadata']) for row in rows]

    @contextmanager
    def _metadata_reader(self, *, separate=False):
        if not separate or self.path is None:
            with self.lock:
                yield None if self._closed else self.db
            return
        if self._closed:
            yield None
            return
        # An archive scan must not hold the lock used by deck snapshots or writes.
        uri = self.path.absolute().as_uri()+'?mode=ro'
        with closing(sqlite3.connect(uri,uri=True,timeout=.25)) as reader:
            reader.row_factory = sqlite3.Row
            yield reader

    def opening_style_evidence(self, genres, *, limit=48, measured_scope=None, native_scope=None, excluded_ids=()):
        """Retrieve style-tag matches separately from titles that contain genre words."""
        from hyphy_engine.genre_trajectory import genre_label
        wanted = frozenset(genre_label(genre) for genre in genres) - {''}
        if not wanted:
            return []
        with self._metadata_reader(separate=native_scope is not None) as reader:
            if reader is None:
                return []
            labels = reader.execute(
                "SELECT DISTINCT json_extract(metadata, '$.genre') FROM records WHERE json_type(metadata, '$.genre') = 'text'"
            ).fetchall()
            matches = [label[0] for label in labels if genre_label(label[0]) in wanted]
            if not matches:
                return []
            controls = ','.join('?' for _ in matches)
            scope_sql, scope_params = '', ()
            if measured_scope is not None:
                folder, provider = measured_scope
                now = self.clock()
                scope_sql = (" AND analysis_status='analyzed' AND analyzed_at BETWEEN ? AND ?"
                             " AND json_extract(metadata, '$.engine.folder_id') = ?"
                             " AND json_extract(metadata, '$.catalog.provider') = ?"
                             " AND EXISTS (SELECT 1 FROM json_each(origin, '$.sources') WHERE value = 'analysis')")
                scope_params = (now - OPENING_ANALYSIS_AGE, now, folder, provider)
            elif native_scope is not None:
                scope_sql = (" AND json_extract(metadata, '$.engine.folder_id') = ?"
                             " AND json_extract(metadata, '$.catalog.provider') = ?")
                scope_params = native_scope
            if excluded_ids:
                scope_sql += ' AND id NOT IN (SELECT value FROM json_each(?))'
                scope_params += (_json(sorted(excluded_ids)),)
            rows = reader.execute(
                f"SELECT metadata FROM records WHERE json_extract(metadata, '$.genre') IN ({controls}) "
                + scope_sql + " ORDER BY analysis_status='analyzed' DESC, last_seen DESC LIMIT ?",
                (*matches, *scope_params, limit)
            ).fetchall()
        return [json.loads(row['metadata']) for row in rows]

    def planner_facts(self, text, anchor, shift):
        # Bound JSON decoding while retrieving named, tempo-fit and recent tracks.
        named = self.search(text[:1600], limit=24) if text.strip() else []
        with self.lock:
            matching = []
            if type(anchor) in (int, float) and math.isfinite(anchor) and 40 <= anchor <= 300:
                adjustment = min(8, max(0, shift)) / 100
                matching = self.db.execute(
                    "SELECT metadata FROM records WHERE json_extract(metadata, '$.bpm') BETWEEN ? AND ? "
                    "ORDER BY analysis_status='analyzed' DESC, ABS(json_extract(metadata, '$.bpm')-?), last_seen DESC LIMIT 128",
                    (anchor / (1 + adjustment), anchor / (1 - adjustment), anchor)).fetchall()
            recent = self.db.execute('SELECT metadata FROM records ORDER BY last_seen DESC, slot DESC LIMIT 64').fetchall()
        return named + [json.loads(row['metadata']) for row in matching + recent]

    def mark_dug(self, term, examined, added):
        with self.lock, self.db:
            self.db.execute('INSERT INTO dig_terms (term,dug_at,examined,added) VALUES (?,?,?,?) '
                            'ON CONFLICT(term) DO UPDATE SET dug_at=excluded.dug_at,examined=excluded.examined,added=dig_terms.added+excluded.added',
                            (str(term)[:160], self.clock(), int(examined), int(added)))

    def dig_summary(self):
        with self.lock:
            row = self.db.execute('SELECT count(*) AS terms, coalesce(sum(added),0) AS added FROM dig_terms WHERE examined>0').fetchone()
            return {'termsDug': row['terms'], 'recordsFound': row['added']}

    def close(self):
        with self.lock:
            self.db.close()
            self._closed = True

    def summary(self):
        return dict(self._summary)

    def library_summary(self):
        with self.lock:
            return {**self._summary, **copy.deepcopy(self._library)}

    def _record(self, row):
        if row is None:
            return None
        origin = json.loads(row['origin'])
        result = {**json.loads(row['metadata']), 'crateSlot': row['slot'] - 1,
                'crate': {'firstSeen': row['first_seen'], 'lastSeen': row['last_seen'],
                          'sources': origin.get('sources', []), 'queries': origin.get('queries', []),
                          'analysisStatus': row['analysis_status'], 'analyzedAt': row['analyzed_at']}}
        if self.availability:
            blocked=self.availability.blocked(result['id'])
            if blocked and blocked['code']=='provider-preview-only':result['playback_verified']=False
        return result

    def get(self, track_id):
        with self.lock:
            return self._record(self.db.execute('SELECT * FROM records WHERE id=?', (track_id,)).fetchone())

    def read_exact_metadata(self, ids):
        """One indexed discovery-worker read, without saved navigation or playback authority."""
        if (not isinstance(ids, (list, tuple)) or len(ids) > EXACT_RECALL_LIMIT
                or any(not is_recording_id(track_id) for track_id in ids)):
            raise ValueError('Recall at most three exact recording identities.')
        ids = tuple(dict.fromkeys(ids))
        if not ids:
            return ()
        controls = ','.join('?' for _ in ids)
        with self._metadata_reader(separate=True) as reader:
            if reader is None:
                return ()
            rows = reader.execute(f'SELECT id, metadata FROM records WHERE id IN ({controls})', ids).fetchall()
        records = {row['id']: recalled_metadata_body(json.loads(row['metadata'])) for row in rows}
        return tuple(records[track_id] for track_id in ids if track_id in records)

    def locator(self, track_id):
        """Only the saved search/cursor, never a raw provider/file locator."""
        with self.lock:
            row = self.db.execute('SELECT origin FROM records WHERE id=?', (track_id,)).fetchone()
            return copy.deepcopy(json.loads(row[0]).get('locator')) if row else None

    def upsert(self, track, *, source='session', query=None, position=None, analysis=None):
        """Return (record, inserted). Re-reading identical metadata is inert."""
        incoming = _metadata(track)
        if self.availability:
            blocked=self.availability.blocked(incoming['id'])
            if blocked and blocked['code']=='provider-preview-only':incoming['playback_verified']=False
        if analysis not in (None, 'attempted', 'analyzed'):
            raise ValueError('Unknown crate analysis status.')
        source = str(source)[:80]
        if query is not None and (not isinstance(query, str) or len(query) > 160):
            raise ValueError('A crate search must have at most 160 characters.')
        if position is not None and (type(position) is not int or not 0 <= position <= 10000):
            raise ValueError('Invalid crate search position.')
        with self.lock:
            old = self.db.execute('SELECT * FROM records WHERE id=?', (incoming['id'],)).fetchone()
            # engineChecked in a saved queue is not a fresh measurement. Only
            # the successful native-analysis path can replace measured facts.
            measured = analysis == 'analyzed' and source == 'analysis'
            previous = json.loads(old['metadata']) if old else {}
            meta = _merge(previous, incoming, measured=measured)
            origin = json.loads(old['origin']) if old else {'sources': [], 'queries': []}
            # A dig passes every known recording again and again. Where a
            # recording was first found is the better way back to it, and
            # seeing it again is not a change to the crate.
            passing = source == 'dig' and old is not None and bool(origin.get('locator'))
            if source and source not in origin['sources'] and not passing:
                origin['sources'] = (origin['sources'] + [source])[-16:]
            if query and not passing:
                if query not in origin['queries']:
                    origin['queries'] = (origin['queries'] + [query])[-16:]
                origin['locator'] = {'query': query, 'position': position or 0}
            status = old['analysis_status'] if old else 'considered'
            if analysis == 'analyzed' or meta.get('engineChecked') is True:
                status = 'analyzed'
            elif analysis == 'attempted' and status != 'analyzed':
                status = 'attempted'
            metadata, provenance = _json(meta), _json(origin)
            if old and old['metadata'] == metadata and old['origin'] == provenance and old['analysis_status'] == status:
                return self._record(old), False
            now = self.clock()
            analyzed_at = now if measured else ((old['analyzed_at'] if old else None) or (now if status == 'analyzed' else None))
            hard = ' '.join(str(meta.get(k) or '') for k in ('title', 'artist')).casefold()
            soft = ' '.join(str(meta.get(k) or '') for k in ('genre', 'tags', 'reason', 'album', 'label', 'remix')).casefold()
            before_duration, duration = _known_duration(previous), _known_duration(meta)
            sample = next((i for i, row in enumerate(self._library['sampleArt']) if row['id'] == incoming['id']), None)
            sample_art = _sample_art(meta)
            with self.db:
                if old:
                    self.db.execute('UPDATE records SET metadata=?,origin=?,hard_text=?,soft_text=?,last_seen=?,analysis_status=?,analyzed_at=? WHERE id=?',
                                    (metadata, provenance, hard, soft, now, status, analyzed_at, incoming['id']))
                else:
                    self.db.execute('INSERT INTO records (id,metadata,origin,hard_text,soft_text,first_seen,last_seen,analysis_status,analyzed_at) VALUES (?,?,?,?,?,?,?,?,?)',
                                    (incoming['id'], metadata, provenance, hard, soft, now, now, status, analyzed_at))
                self.db.execute("UPDATE crate_meta SET value=value+1 WHERE key='revision'")
                result = self._record(self.db.execute('SELECT * FROM records WHERE id=?', (incoming['id'],)).fetchone())
            self._library['knownDurationSeconds'] += duration - before_duration
            self._library['durationKnownCount'] += int(duration > 0) - int(before_duration > 0)
            if sample is not None:
                self._library['sampleArt'][sample] = sample_art
            elif len(self._library['sampleArt']) < 5:
                self._library['sampleArt'].append(sample_art)
            # Publish both values at once after commit. Playback snapshots do not wait on archive reads.
            self._summary = MappingProxyType({
                'count': self._summary['count'] + int(old is None),
                'revision': self._summary['revision'] + 1,
            })
            return result, old is None

    def remember(self, records, *, source='session'):
        return [self.upsert(record, source=source)[0] for record in records]

    def refresh_artwork(self, index):
        """Enrich only already-considered IDs on the artwork worker thread."""
        with self.lock:
            # Fetch IDs only. Neither a provider cache nor this metadata index
            # implicitly imports an entire external catalog into the crate.
            wanted = [r[0] for r in self.db.execute('SELECT id FROM records') if r[0] in index]
        changed = 0
        for track_id in wanted:
            evidence = index[track_id]
            record = self.get(track_id)
            if record.get('artworkUrl') == evidence['url'] and record.get('artwork') == evidence:
                continue
            self.upsert({'id': track_id, 'artworkUrl': evidence['url'], 'artwork': evidence}, source='artwork')
            changed += 1
        return changed

    def page(self, page=0, page_size=28, include=()):
        if type(page) is not int or not 0 <= page <= 1_000_000:
            raise ValueError('Choose a nonnegative Catalog page.')
        if type(page_size) is not int or not 1 <= page_size <= MAX_PAGE_SIZE:
            raise ValueError('Choose 1–64 records per Catalog page.')
        if (not isinstance(include, (list, tuple)) or len(include) > MAX_INCLUDED
                or any(not isinstance(v, str) or not 1 <= len(v) <= 200 for v in include)):
            raise ValueError('Include at most 64 exact Catalog recording identities.')
        include = list(dict.fromkeys(include))
        with self.lock:
            summary = dict(self._summary)
            pages = max(1, math.ceil(summary['count'] / page_size))
            page = min(page, pages - 1)
            rows = self.db.execute('SELECT * FROM records ORDER BY slot LIMIT ? OFFSET ?', (page_size, page * page_size)).fetchall()
            ids = {r['id'] for r in rows}
            missing = [i for i in include if i not in ids]
            if missing:
                extra = self.db.execute('SELECT * FROM records WHERE id IN (' + ','.join('?' for _ in missing) + ') ORDER BY slot', missing).fetchall()
                rows.extend(extra)
            return {**summary, 'page': page, 'pageSize': page_size, 'pages': pages,
                    'records': [self._record(row) for row in rows]}

    def search(self, text, limit=3):
        # Rank in SQLite and materialize only the bounded results. The archive
        # size never becomes a planner prompt or a frequent UI payload.
        from hyphy_engine.catalog_browser import query_words
        if not isinstance(text, str) or len(text) > 1600 or type(limit) is not int or not 1 <= limit <= 32:
            raise ValueError('Invalid Catalog search.')
        terms = list(dict.fromkeys(query_words(text)))[:32]
        if not terms:
            return []
        weights, values = [], []
        for term in terms:
            weights.append('(CASE WHEN instr(hard_text,?)>0 THEN 3 WHEN instr(soft_text,?)>0 THEN 1 ELSE 0 END)')
            values.extend((term, re.sub(r'(er|y|s)$', '', term)))
        with self.lock:
            rows = self.db.execute('SELECT *, (' + '+'.join(weights) + ') AS score FROM records WHERE score>0 ORDER BY score DESC,slot LIMIT ?', values + [limit]).fetchall()
            return [self._record(row) for row in rows]


def page_parameters(query):
    """Parse urllib.parse_qs output with a bounded inclusion list."""
    try:
        page = int(query.get('page', ['0'])[0])
        size = int(query.get('pageSize', ['28'])[0])
    except (ValueError, TypeError, IndexError):
        raise ValueError('Catalog page and pageSize must be integers.') from None
    include = [v for group in query.get('include', []) for v in group.split(',') if v]
    return page, size, include
