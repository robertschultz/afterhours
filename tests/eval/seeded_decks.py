"""An isolated semantic booth for the seeded set evaluation."""
from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from threading import RLock, local
from time import sleep as yield_thread

from hyphy_engine import deck_rotation
from hyphy_engine.catalog import locator_digest, recording_id
from hyphy_engine.dj_bridge import BridgeDeadlineReached
from hyphy_engine.dj_discovery import normalized
from hyphy_engine.playback import Action, PlaybackError


def fixture_genre_lookup_key(label):
    """Apply fixed query aliases without changing authored row metadata."""
    if normalized(label.replace('&', ' and ')) in ('christian and gospel', 'contemporary christian'):
        return 'christian and gospel'
    return normalized(label)


def digest(value):
    return sha256(value.encode()).hexdigest()


@dataclass
class Deck:
    track: dict | None = None
    position: float = 0.0
    clock: float = 0.0
    ratio: float = 1.0
    playing: bool = False
    synced: bool = False
    start_observation: dict | None = None
    loop_start: float | None = None
    loop_beats: int = 0
    controls: dict = field(default_factory=lambda: {
        'eq_high_freq': .5, 'eq_mid_freq': .5, 'eq_low_freq': .5, 'filter': .5,
        'level': .8, 'stem Vocal': .5, 'stem Instru': .5,
    })


@dataclass(frozen=True)
class SpareClaim:
    previous: Deck
    loaded: Deck
    selection_id: str


class FixtureTransport:
    supports_scoped_load = True
    namespace = 'virtualdj'
    name = 'Fixture playback'
    settle_seconds = 0
    supports_stems = False
    supports_continuous_loops = True

    def __init__(self, rows, *, audio_frames=None):
        self.rows = rows
        self.scope = digest('fixture-catalog')
        self.by_digest = {t['engine']['selection_id']: t for t in rows}
        self.visible = []
        self.cursor = 0
        self.lock = RLock()
        self.decks = {number: Deck() for number in (1, 2, 3, 4)}
        self.crossfader = .5
        self.master = None
        self.ramps = {}
        self.timeline = []
        self.seconds = 0.0
        self.playback_seconds = 0.0
        self.audit = []
        self.advancing_starts = []
        self.dropped_recording = None
        self.first_on_air_sample = 0
        self.catalog_budget = local()
        self.audio_frames = audio_frames
        self.work_schedule = None

    def time(self):
        return 1_795_970_000 + self.seconds

    def monotonic(self):
        return self.seconds

    def audio_frame(self):
        decks = tuple((deck.track['id'], deck.track['bpm'], deck.position, deck.ratio, deck.loop_start, deck.loop_beats,
                       tuple(deck.controls[key] for key in ('eq_low_freq','eq_mid_freq','eq_high_freq','level')))
                      if deck.playing and deck.track else None for deck in (self.decks[1],self.decks[2]))
        return self.seconds, self.crossfader, decks

    def sleep(self, duration):
        if duration < 0:
            raise ValueError('Cannot advance a negative duration.')
        with self.lock:
            capture = self.audio_frames is not None and duration > 0
            if capture:
                before = self.audio_frame()
            self.seconds += duration
            if any(self.decks[number].playing for number in (1, 2)):
                self.playback_seconds += duration
            for deck in self.decks.values():
                if not deck.playing:
                    continue
                advance = duration * deck.track['bpm'] * deck.ratio / 60
                deck.position += advance
                deck.clock += advance
                if deck.loop_start is not None:
                    deck.position = deck.loop_start + (deck.position - deck.loop_start) % deck.loop_beats
            for name, (control, target, clock_deck, started, start, end, beats) in tuple(self.ramps.items()):
                amount = min(1, (self.decks[clock_deck].clock - started) / beats)
                self._control(control, target, start + (end - start) * amount)
                if amount >= 1:
                    self.ramps.pop(name)
            active = [n for n in (1, 2) if self.decks[n].playing]
            signal = any((1 - self.crossfader if n == 1 else self.crossfader) *
                         self.decks[n].controls['level'] > .02 for n in active)
            self.timeline.append((round(self.seconds, 3), signal))
            if capture:
                self.audio_frames.append((before,self.audio_frame()))
        if self.work_schedule is None:
            yield_thread(0)
        else:
            self.work_schedule.complete_ready()

    @contextmanager
    def connect(self, *, timeout, budget_seconds=None):
        yield self

    @contextmanager
    def catalog_step_budget(self, seconds):
        prior = getattr(self.catalog_budget, 'deadline', None)
        deadline = self.monotonic() + seconds
        self.catalog_budget.deadline = deadline if prior is None else min(prior, deadline)
        try:
            yield
        finally:
            self.catalog_budget.deadline = prior

    def check_budget(self):
        deadline = getattr(self.catalog_budget, 'deadline', None)
        if deadline is not None and self.monotonic() >= deadline:
            raise BridgeDeadlineReached('The fixture catalog budget expired.')

    def status(self):
        return {'automix': False, 'decks': [{'playing': self.decks[n].playing} for n in (1, 2)]}

    def claim_preparation(self, number, track):
        """Stage an exact fixture recording on an unoccupied, muted spare."""
        with self.lock:
            previous = self.decks[number]
            if previous.playing or previous.track is not None:
                return None
            engine = track['engine']
            selection_id = engine['selection_id']
            exact = self.by_digest.get(selection_id)
            if exact is None or exact['id'] != track['id'] or engine['folder_id'] != self.scope:
                raise PlaybackError('Fixture preparation lost its recording or catalog scope.')
            loaded = Deck(track=exact, controls={**previous.controls, 'level': 0.})
            self.decks[number] = loaded
            return SpareClaim(previous, loaded, selection_id)

    def release_preparation(self, number, claim):
        """Restore only the paused deck still owned by this preparation."""
        with self.lock:
            current = self.decks[number]
            engine = (current.track or {}).get('engine') or {}
            if (current is not claim.loaded or current.playing or current.controls['level'] != 0
                    or engine.get('selection_id') != claim.selection_id):
                raise PlaybackError('Fixture preparation no longer owns the paused spare.')
            self.decks[number] = claim.previous

    def read(self, reading):
        with self.lock:
            field, number, argument = reading.field, reading.deck, reading.argument
            if field == 'automix':
                return False
            if field == 'crossfader':
                return self.crossfader
            if field == 'deck_count':
                return len(self.decks)
            if field == 'deck_number':
                return number
            if field == 'internal_mixer':
                return True
            if field in ('eq_bypassed', 'mixer_bypassed', 'linked_pitch'):
                return False
            if number not in self.decks:
                raise PlaybackError(f'Fixture has no reading for {reading}.')
            deck = self.decks[number]
            track = deck.track or {}
            bpm = track.get('bpm', 124)
            values = {
                'loaded': deck.track is not None, 'playing': deck.playing, 'key_lock': True,
                'load_error': self.dropped_recording is not None and track.get('id') == self.dropped_recording,
                'selection_id': (track.get('engine') or {}).get('selection_id'),
                'recording_id': track.get('id'), 'title': track.get('title'), 'artist': track.get('artist'),
                'bpm': bpm * deck.ratio, 'original_bpm': bpm, 'key': track.get('key'),
                'first_beat_ms': 0, 'beat_position': deck.position, 'bar_phase': (deck.position % 4) / 4,
                'position_ms': deck.position * 60_000 / bpm, 'signal_level': .65 if deck.playing else 0,
                'duration_ms': track.get('duration', 240) * 1_000, 'synced': deck.synced,
                'variable_beat_grid': False, 'tempo_stabilizer': True, 'pitch_range': .08,
                'pitch_slider': .5 + (deck.ratio - 1) / .16,
                'crossfader_side': argument == ('left' if number % 2 else 'right'),
                'master_deck': self.master == number, 'control': deck.controls.get(argument),
                'loop_active': deck.loop_start is not None, 'loop_beats': deck.loop_beats,
                'loop_start_ms': (deck.loop_start or 0) * 60_000 / bpm,
                'loop_end_ms': ((deck.loop_start or 0) + deck.loop_beats) * 60_000 / bpm,
                'loop_roll_mode': False, 'loop_back': False, 'loop_quantized': True,
                'stem_quality': self.supports_stems, 'stems_ready': self.supports_stems,
            }
            if field not in values:
                raise PlaybackError(f'Fixture has no reading for {reading}.')
            pending = deck.start_observation
            if (field in ('beat_position', 'position_ms') and deck.playing and pending
                    and deck.track['id'] == pending['recordingId'] and deck.clock > pending['clock'] + .001):
                self.advancing_starts.append({
                    'commandAt': pending['commandAt'], 'firstAdvancingReadAt': round(self.seconds, 4),
                    **({'fixturePlaySeconds': pending['fixturePlaySeconds']} if self.audio_frames is not None else {}),
                    'recordingId': pending['recordingId'], 'deck': number,
                    'activePlaybackAt': round(self.playback_seconds, 4),
                    'advanceBeats': round(deck.clock - pending['clock'], 4),
                })
                deck.start_observation = None
            return values[field]

    def _control(self, control, deck, value):
        if control == 'crossfader':
            self.crossfader = value
        elif control == 'pitch_slider':
            self.decks[deck].ratio = 1 + (value - .5) * .16
        else:
            self.decks[deck].controls[control] = value

    def execute(self, *actions):
        with self.lock:
            for action in actions:
                kind, number, args = action.kind, action.deck, action.args
                deck = self.decks.get(number)
                if kind == 'fixture_load_paused':
                    selection, scope, prior, from_browser = args
                    track = self.by_digest[selection]
                    if (deck.playing or (deck.track or {}).get('id') != prior or scope != self.scope
                            or from_browser and
                            (not 0 <= self.cursor < len(self.visible) or self.visible[self.cursor]['id'] != track['id'])):
                        raise PlaybackError('Fixture Load lost its recording identity, scope, or paused target.')
                    self.decks[number] = Deck(track=track, controls=deck.controls)
                    self.audit.append({'kind':'load','deck':number,'recordingId':track['id'],'at':round(self.seconds,4)})
                    continue
                self.audit.append({'kind': kind, 'deck': number, 'args': list(args),
                                   'at': round(self.seconds, 4),
                                   'recordingId': deck.track['id'] if deck and deck.track else None})
                if kind in ('start', 'start_synced'):
                    if deck.track is None or deck.playing:
                        raise PlaybackError('Invalid fixture Play.')
                    if kind == 'start_synced':
                        if self.master is None or not self.decks[self.master].playing:
                            raise PlaybackError('Fixture sync has no playing reference deck.')
                        master = self.decks[self.master]
                        deck.position = int(deck.position) + master.position % 1
                        deck.synced = True
                    deck.playing = True
                    deck.start_observation = {'commandAt': round(self.seconds, 4), 'clock': deck.clock,
                                              'recordingId': deck.track['id'], 'fixturePlaySeconds': self.seconds}
                elif kind == 'pause':
                    deck.playing = False
                elif kind in ('unload', 'unload_if_paused'):
                    if not deck.playing:
                        self.decks[number] = Deck()
                elif kind == 'set_crossfader':
                    self.crossfader = args[0]
                elif kind == 'set_master_deck':
                    self.master = number
                elif kind == 'set_control':
                    self._control(args[0], number, args[1])
                elif kind == 'ramp':
                    name, control, target, start, end, length = args
                    self.ramps[name] = (control, target, number, deck.clock, start, end, length)
                    self._control(control, target, start)
                elif kind == 'cancel_ramp':
                    self.ramps.pop(args[0], None)
                elif kind == 'seek_first_beat':
                    deck.position = 0.
                elif kind == 'seek_beats':
                    deck.position += args[0]
                elif kind == 'seek_fraction':
                    deck.position = args[0] * deck.track['duration'] * deck.track['bpm'] / 60
                elif kind == 'set_pitch_ratio':
                    deck.ratio = args[0]
                elif kind == 'reset_pitch':
                    deck.ratio = 1.
                elif kind in ('enter_loop', 'enter_continuous_loop_if_paused'):
                    if kind == 'enter_continuous_loop_if_paused' and deck.playing:
                        raise PlaybackError('Fixture pause guard declined the loop.')
                    deck.loop_start = deck.position
                    deck.loop_beats = args[0]
                elif kind == 'exit_loop':
                    deck.loop_start, deck.loop_beats = None, 0
                elif kind not in ('key_lock', 'stabilize_tempo'):
                    raise PlaybackError(f'Fixture has no action {kind}.')

    def console_controls(self, deck, loaded):
        control = {'sampledAt': self.time(), 'unavailable': []}
        if loaded:
            control['durationMs'] = self.decks[deck].track['duration'] * 1_000
        return control

    def refresh_console_controls(self, deck, cached):
        return self.console_controls(deck, self.decks[deck].track is not None)

    def validate_query(self, query):
        if not isinstance(query, str) or not query.strip():
            raise PlaybackError('Fixture catalog requires query text.')

    def keywords(self, *values):
        return ' '.join(s for s in values if s).strip()

    def folder(self, connection):
        self.check_budget()
        return {'id': self.scope, 'name': 'Fixture catalog'}

    def selected(self, connection, include_details=False):
        self.check_budget()
        if self.cursor >= len(self.visible):
            return None
        track = self.visible[self.cursor]
        row = {'id': track['engine']['selection_id'], 'artist': track['artist'],
               'folder': self.folder(connection)}
        if include_details:
            row['metadata'] = track
        return row

    def search(self, connection, query, *, send):
        self.check_budget()
        self.audit.append({'kind': 'catalog-search', 'query': query, 'at': round(self.seconds, 4)})
        words = set(normalized(query).split())
        genre_key = fixture_genre_lookup_key(query)

        def match_score(row):
            if genre_key == 'christian and gospel' and fixture_genre_lookup_key(row['genre']) == genre_key:
                return len(words)
            metadata = ' '.join((row['title'], row['artist'], row['genre']))
            return len(words & set(normalized(metadata).split()))

        matched = [(match_score(row), row) for row in self.rows]
        self.visible = [row for score, row in sorted(matched, key=lambda entry: -entry[0])
                        if score and score >= min(len(words), 2)]
        self.cursor = 0

    def reset(self, connection, *, send):
        self.check_budget()
        self.cursor = 0

    def advance(self, connection, amount, *, send):
        self.check_budget()
        self.cursor = max(0, min(len(self.visible), self.cursor + amount))

    def count(self, connection, *, query):
        self.check_budget()
        return len(self.visible)

    def linked_reference(self, lead):
        return None

    def find(self, selection_digest):
        return self.by_digest.get(selection_digest)

    def search_roots(self, connection, current):
        return ({'id': self.scope, 'name': 'Fixture catalog',
                 'provider': self.rows[0]['catalog']['provider']},)

    def paused_target(self, connection, deck):
        if self.decks[deck].playing:
            raise PlaybackError('Fixture deck is playing.')
        return self.decks[deck].track

    def _load(self, deck, track, scope, before_dispatch, dispatch, from_browser):
        if self.decks[deck].playing or scope != self.scope:
            raise PlaybackError('Fixture scope or pause guard declined Load.')
        prior = (self.decks[deck].track or {}).get('id')
        before_dispatch()
        if dispatch is not None:
            dispatch((Action('fixture_load_paused', deck, (track['engine']['selection_id'],scope,prior,from_browser)),))
            return {'sent':True,'verified':not self.decks[deck].playing and self.decks[deck].track['id']==track['id']}
        controls = self.decks[deck].controls
        self.decks[deck] = Deck(track=track, controls=controls)
        self.audit.append({'kind': 'load', 'deck': deck, 'recordingId': track['id'],
                           'at': round(self.seconds, 4)})
        return {'sent': True, 'verified': True}

    def load_selected(self, connection, deck, selection_digest, scope, *, wait, before_dispatch, dispatch=None):
        if not 0 <= self.cursor < len(self.visible):
            raise PlaybackError('Fixture selection disappeared.')
        track = self.visible[self.cursor]
        if track['engine']['selection_id'] != selection_digest:
            raise PlaybackError('Fixture selection changed.')
        return self._load(deck, track, scope, before_dispatch, dispatch, True)

    def load_restored(self, connection, deck, handle, selection_digest, scope, target, *, wait,
                      before_dispatch, dispatch=None):
        if handle['engine']['selection_id'] != selection_digest or self.decks[deck].track != target:
            raise PlaybackError('Fixture target or restore identity changed.')
        return self._load(deck, handle, scope, before_dispatch, dispatch, False)

    def guarded_service_opening(self, *, selection_id, folder_id, deck_count,
                                level, dispatch, actions=None, expected_fader=0):
        with self.lock:
            opener = self.decks[1]
            selected = ((opener.track or {}).get('engine') or {}).get('selection_id')
            if (selected != selection_id or folder_id != self.scope or deck_count != len(self.decks)
                    or any(deck.playing for deck in self.decks.values())
                    or abs(self.crossfader - expected_fader) > .02
                    or level is not None and abs(opener.controls['level'] - level) > .02):
                raise PlaybackError('Fixture guarded opening lost recording, mixer or paused ownership.')
            dispatch(tuple(actions) if actions is not None else (Action('start', 1),))
            if actions is None:
                self.first_on_air_sample = len(self.timeline)
                self.audit.append({'kind': 'curated-opening', 'recordingId': opener.track['id'],
                                   'at': round(self.seconds, 4)})

    def guarded_stream_switch(self, pair, ids, deck_count, *, dispatch, promote=False):
        with self.lock:
            outgoing, incoming = pair
            expected = tuple((self.decks[n].track or {}).get('id') for n in pair)
            if (expected != tuple(ids) or deck_count != len(self.decks)
                    or ids[0] != self.dropped_recording or self.decks[outgoing].playing
                    or self.decks[incoming].playing is not promote
                    or any(deck.playing for n, deck in self.decks.items() if n != incoming)
                    or abs(self.crossfader - deck_rotation.crossfader_end(outgoing)) > .001):
                raise PlaybackError('Fixture stream recovery lost exact deck or mixer ownership.')
            if promote:
                dispatch((Action('set_crossfader', args=(deck_rotation.crossfader_end(incoming),)),))
            else:
                dispatch((Action('start', incoming),))
            self.audit.append({'kind': 'fixture-stream-promoted' if promote else 'fixture-stream-start',
                               'at': round(self.seconds, 4), 'recordingId': ids[1]})


def fixture_recording(index, title, artist, genre, bpm, provider, year=None):
    provider_id = str(index + 1)
    prefix = 'ap' if provider == 'apple-music' else 'bp'
    identity = locator_digest(f'netsearch://{prefix}{provider_id}')
    return {
        'id': recording_id('virtualdj', identity), 'title': title, 'artist': artist,
        'genre': genre, 'bpm': bpm, 'duration': 240, 'key': 'Am', 'camelot': '8A',
        'engineChecked': True, 'catalog': {'provider': provider, 'track_id': provider_id},
        'engine': {'name': 'virtualdj', 'selection_id': identity, 'folder_id': digest('fixture-catalog')},
        **({'year': year} if year else {}),
    }
