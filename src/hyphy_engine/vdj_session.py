"""Reusable catalog-set execution driven by addressed playback readback.

One worker owns the playback connection while preparing and running. Read-only snapshots feed every
display, including hidden tabs. Cancellation is checked between bounded reads;
no load, start, or transition is automatically replayed after uncertainty.
"""
from contextlib import ExitStack, contextmanager, nullcontext
import copy
from hashlib import sha256
import logging
import os
from hyphy_engine.paths import setting
import math
import re
import threading
from hyphy_engine.planner_policy import track_seconds
from hyphy_engine.program_timeline import set_timeline
import time
import uuid

from hyphy_engine.playback import (
    Action, PlaybackError as BridgeError, PlaybackReadTimeout, Reading, as_bool,
    console_control, console_controls, execute_playback, read_playback, refresh_console_controls,
)
from hyphy_engine.track_metadata import musical_key, remember_work, repeats_work, work_history
from hyphy_engine.catalog import (CatalogTemporarilyUnavailable, is_digest, locator_digest as identity,
                                  recording_digest, search_terms as split_search_terms)
from hyphy_engine.vdj_mixing import (
    BandReleaseInputUnverified, NativeHandoff, TransitionMixer, MixerControlChanged,
    ShortEQControlUnverified, ShortEQEndpointUnverified, ShortEQInputUnverified,
    BAND_FADE_FINAL_BEATS,
    SHORT_EQ_FADE_BEATS, SHORT_EQ_FINAL_BEATS, SHORT_EQ_TEMPO_TOLERANCE_BPM, SHORT_EQ_TREBLE_MAX,
    mixer_control_readback, transition_recipe,
)
from hyphy_engine.native_analysis import NativeAnalysisUnsettled, PausedMetadataReadTimeout, track_analysis
from hyphy_engine.audio_analysis import MAX_SCAN_SECONDS, exceeds_scan_duration, scan_track, verified_energy
from hyphy_engine.waveform_analysis import scan_waveform, verified_waveform
from hyphy_engine.opening_playback import OpeningHandoffHeld, SoloOpeningUnconfirmed, confirm_started, timed_opening_window
from hyphy_engine.bass_swap import loop_swap_for_cues, support_swap_for_cues, swap_for_cues
from hyphy_engine import cue_planner, curated_opening
from hyphy_engine import ai_mix
from hyphy_engine import tempo_planner
from hyphy_engine import copilot_commands
from hyphy_engine import dj_settings
from hyphy_engine import playback_requests
from hyphy_engine import genre_redirect, genre_trajectory
from hyphy_engine import deck_rotation
from hyphy_engine.incoming_loop import find_short_intro, schedule_loop
from hyphy_engine.preparation_pool import PreparationPool as BackgroundAnalysis, fresh_queue_recording_ids
from hyphy_engine.background_analysis import (
    OptionalCueBudgetReached, OptionalCueReadUnavailable, cleanup_analysis_deck, guard_isolation, merge_cleanup_pending,
)
from hyphy_engine.record_crate import EXACT_RECALL_LIMIT, RecordCrate, WORKING_LIMIT, recalled_metadata_body
from hyphy_engine.dj_bridge import BridgeDeadlineReached
from hyphy_engine.dj_discovery import normalized
from hyphy_engine.hyphy_curator_refill import RelatedArtist
from hyphy_engine.vdj_catalog import PausedTargetChanged, valid_stalled_opening_cue
from hyphy_engine.vdj_discovery import (CatalogSearch, RollingCatalogRevoked, RELATED_PREFETCH_YIELD_SECONDS, TIMED_CATALOG_RESERVE_SECONDS,
                                        ordinary_tail_catalog_witness, timed_catalog_scope, timed_refill_allowed, timed_reserve_scope, timed_scope_matches)
from hyphy_engine.recording_availability import RecordingAvailability, ProviderPreviewRestricted, PREVIEW_ONLY
from hyphy_engine.queue_eligibility import (
    automatic_measured_fit_miss, automatic_scan_miss, ordinary_metadata_occupancy, ordinary_tail_draft_authorized,
    ordinary_tail_scope, unprotected_automatic_choice,
    preview_tail, preview_failure,
    QueueEligibilityHeld, require_distinct_artist_additions, skipped_message,
)


_UNSCOPED_STOP = object()
_UNSET_ENTRY_CADENCE = object()
_VOICE_STOP_PLAYBACK_CHANGED = object()
VOICE_STOP_EVIDENCE_SECONDS = .15
MIXER_ARM_DIAGNOSTIC_MAX_AGE = 2
MAX_TIMED_OVERLAP_SAMPLES = 96
CUE_DURATION_MATCH_SECONDS = .05
PAUSED_CUE_WITNESS_SECONDS = .003
PAUSED_CUE_WITNESS_BEATS = .02
CUE_REPLAY_TOLERANCE = .2
TIMED_PLAY_WINDOW_BEATS = 1
MAX_CUE_DURATION_SECONDS = MAX_SCAN_SECONDS + 1
OPENING_FLUID_STEP_MAX_BPM = .75
OPENING_FLUID_TOTAL_MAX_RATIO = .01
OPENING_SUCCESSOR_CORRECTION_SECONDS = 1.5
STREAM_PRELOAD_PROBE_SECONDS = .5
STREAM_PRELOAD_SETTLE_SECONDS = 1.
STREAM_PRELOAD_SETTLE_POLL = .2


SCOPED_DRAFT_CHOICES = ('genreRedirectScope','genreTrajectoryScope','ordinaryTailScope','timedReserveScope')


def scoped_draft_ids(stamp):
    return stamp['trackIds'] if 'trackIds' in stamp else (stamp['trackId'],)


def retain_scoped_draft(stamp, retained):
    ids = [track_id for track_id in scoped_draft_ids(stamp) if track_id in retained]
    if ids:
        return {**stamp,'trackIds':ids} if 'trackIds' in stamp else stamp
    return None


def automatic_queue_revision(pending):
    return any(pending.get(field) for field in ('timedScope','rollingTrackId','rollingTrackIds',*SCOPED_DRAFT_CHOICES))


class TimedRefillRevoked(BridgeError):
    """A provisional automatic continuation lost its selection authority."""


class TimedRampStartDeferred(BridgeError):
    """A timed clock or operator change blocked the unsent ramp."""


class Cancelled(Exception):
    pass


class RecordingUnavailable(BridgeError):
    """Exact recording absent from refreshed results; no load was dispatched."""


class RecordingLookupIncomplete(BridgeError):
    """Bounded provider results did not locate the saved identity; availability is unknown."""


class NativeStreamRejected(BridgeError):
    """The playback adapter confirmed a stream rejection on a paused deck."""

    def __init__(self, message, *, failed_occupant=None):
        super().__init__(message)
        self.failed_occupant = failed_occupant


class RollingContinuationHeld(BridgeError):
    """The playing record has no verified continuation after a late refill."""


class _ForegroundPreparationTiming:
    def __init__(self):
        self.started = time.monotonic()
        self.revision = None
        self.stages = {}
        self.load_spans = {}

    @contextmanager
    def span(self, stage):
        began = time.monotonic()
        try:
            yield
        finally:
            elapsed = time.monotonic()-began
            self.stages[stage] = self.stages.get(stage, 0) + elapsed

    def receipt(self):
        # Load spans are nested inside incomingAnalysis, which is nested inside incomingSetup.
        return {'queueRevision':self.revision, 'totalMs':round((time.monotonic()-self.started)*1000, 1),
                'stagesMs':{key:round(value*1000, 1) for key,value in self.stages.items()},
                'loadSubstagesMs':{key:round(value*1000, 1) for key,value in self.load_spans.items()}}


class TimedHandoffWindowExpired(RollingContinuationHeld):
    """The measured handoff deadline passed before Play was dispatched."""
    def __init__(self, scope, handoff, recipe, tracks, decks):
        self.scope, self.handoff, self.recipe = scope, handoff, recipe
        self.tracks, self.decks = tracks, decks
        self.mixer_arm = None
        super().__init__('The verified Play window ended. The current track keeps playing.')


class PausedMetadataCueChanged(MixerControlChanged):
    """An operator replaced a confirmed paused cue during isolated remeasurement."""


class TrackMetadataChanged(BridgeError):
    def __init__(self, track):
        self.track=track
        super().__init__(f"{track['title']} has updated engine analysis. Rebuild the order from the checked metadata.")


class CueGridOriginChanged(BridgeError):
    """The absolute cue still matches, but its beat number moved by bars."""
    def __init__(self, track, offset):
        self.track = track
        self.offset = offset
        super().__init__('The selected cue moved after analysis. Prepare and plan again; playback was not started.')


class PausedCueMoved(BridgeError):
    """Valid native cue readback differs from the measured paused cue."""
    def __init__(self, track, deck, beat, position, cue):
        self.track, self.deck = track, deck
        self.clock = {'beat':beat, 'position':position}
        self.beat_delta = beat-cue['entryBeat']
        self.seconds_delta = position-cue['entrySeconds']
        super().__init__('The selected cue moved after analysis. Prepare and plan again; playback was not started.')


def paused_cue_clock_matches(beat, position, witness, *, replay=False):
    if any(type(value) not in (int,float) or not math.isfinite(value) for value in (beat,position)):
        return None
    max_beats = CUE_REPLAY_TOLERANCE if replay else PAUSED_CUE_WITNESS_BEATS
    max_seconds = CUE_REPLAY_TOLERANCE if replay else PAUSED_CUE_WITNESS_SECONDS
    return abs(beat-witness['beat']) <= max_beats and abs(position-witness['position']) <= max_seconds


def guarded_incoming_cue(recording_id, deck, beat, position, cue, read_started_at):
    """The exact paused readback accepted by the existing native Play guard."""
    return {'recordingId':recording_id,'deck':deck,'paused':True,
            'observedBeat':beat,'observedPositionSeconds':position,
            'intendedBeat':cue['entryBeat'],'intendedPositionSeconds':cue['entrySeconds'],
            'readStartedAt':read_started_at,'checkedAt':time.time()}


def number(value, low, high):
    if isinstance(value, bool):
        raise BridgeError("Invalid numeric engine reading")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise BridgeError("Missing numeric engine reading") from exc
    if not math.isfinite(result) or not low <= result <= high:
        raise BridgeError("Engine reading outside its expected range")
    return result


class TempoFitError(ValueError):
    """A valid catalog selection with no safe executable tempo route."""
    def __init__(self, target, tracks, limit):
        self.tracks = tracks
        self.reasons = {t['id']: f"{t['title']} is {t['bpm']:g} BPM; at this set's {target:g} BPM it needs "
                       f"{(target / t['bpm'] - 1) * 100:+.1f}% pitch, beyond the {limit:g}% limit. "
                       "Hold it for a different tempo or a new set." for t in tracks}
        super().__init__(' '.join(self.reasons.values()))


def validate_order(ids, candidates, max_tempo_shift=8, seconds=30, tempo_targets=None, frozen=None, opening=None,
                   fixed=False, history_prefix=(), retained_final_resume=False, *, committed_prefix=(),
                   playlist_order=False):
    # Only an engine-owned exact heard prefix may extend the 12-record window.
    if not isinstance(ids,list) or ids[:len(history_prefix)]!=list(history_prefix):
        raise ValueError("Played queue history must stay unchanged.")
    minimum=1 if retained_final_resume is True and history_prefix else 2
    if (not isinstance(ids, list) or len(ids)<2 or not minimum <= len(ids)-len(history_prefix) <= 12
            or any(not isinstance(i, str) for i in ids) or len(set(ids)) != len(ids)):
        raise ValueError("Choose 2–12 distinct tracks from this session's catalog.")
    by_id = {t['id']: t for t in candidates}
    if any(i not in by_id for i in ids):
        raise ValueError("A track is no longer in the analyzed catalog. Discover music again.")
    if committed_prefix and ids[:len(committed_prefix)]!=[track['id'] for track in committed_prefix]:
        raise ValueError('The committed queue prefix changed.')
    tracks = [*committed_prefix, *(by_id[i] for i in ids[len(committed_prefix):])]
    if not fixed and (long_recording:=next((t for t in tracks if exceeds_scan_duration(t)),None)):
        raise ValueError(f'{long_recording["title"]} exceeds the measured-mix scan limit. Choose an individual recording.')
    if not playlist_order and len({song_identity(t)[0] for t in tracks}) != len(tracks):
        raise ValueError('This short set repeats a song title. Choose different songs, including across remasters.')
    if fixed:
        if tempo_targets:raise ValueError('Tempo ramps need a measured mix plan; quick preview holds one tempo.')
        target=opening or tracks[0]['bpm']
        outside=[t for t in tracks if abs(target/t['bpm']-1)>max_tempo_shift/100+1e-6]
        if outside:raise TempoFitError(target,outside,max_tempo_shift)
        return copy.deepcopy(tracks)
    try:
        if 1<len(history_prefix)<=len(committed_prefix) and frozen and len(frozen)>=len(history_prefix):
            tempo_planner.check_extension(tracks,seconds,max_tempo_shift,tempo_targets,opening,frozen,len(history_prefix))
        else:
            tempo_planner.estimate(tracks,seconds,max_tempo_shift,tempo_targets,opening,frozen)
    except tempo_planner.TempoRouteError as exc:
        err=TempoFitError(opening or tracks[0]['bpm'],[exc.track],max_tempo_shift)
        pitch=((opening or tracks[0]['bpm'])/exc.track['bpm']-1)*100
        prefix=(f"{exc.track['title']} at the opening tempo needs {pitch:+.1f}% pitch. " if abs(pitch)>max_tempo_shift else '')
        err.reasons[exc.track['id']]=prefix+str(exc)
        err.args=(err.reasons[exc.track['id']],)
        raise err from exc
    return copy.deepcopy(tracks)


def validate_entry_cadence(value):
    if value is not None and (
            not isinstance(value, list) or not 1 <= len(value) <= 8
            or any(type(seconds) is not int or not 30 <= seconds <= 180 for seconds in value)):
        raise ValueError('Choose one to eight entry intervals between 30 and 180 seconds.')
    return value


def song_identity(track):
    # Catalog releases can credit the same recording to artists in a different
    # order. Conservatively exclude identical title+mix from one short set.
    normalize = lambda value: re.sub(r'\s+', ' ', str(value or '').strip().casefold())
    return normalize(track.get('title')), normalize(track.get('remix') or track.get('metadata', {}).get('remix'))


def search_terms(query, catalog=None):
    if catalog is None:
        from hyphy_engine.vdj_catalog import VirtualDJCatalog
        catalog = VirtualDJCatalog()
    terms = split_search_terms(query)
    for term in terms:
        catalog.validate_query(term)
    return terms


MIX_STYLES = {
    'phrase': {'phraseBeats': 64, 'fadeBeats': 64},
    'quick': {'phraseBeats': 4, 'fadeBeats': 8},
}


def segment_window(entry, current, seconds, bpm, style='phrase', final=False, recipe=None):
    """A beat-grid schedule, not a claim to detect a song's musical sections.

    Track time includes the outgoing blend. Entry is the actual cued beat,
    preserved across handoff/loading; a slow preload defers to the next block.
    """
    if style not in MIX_STYLES:
        raise ValueError('Choose phrase or quick mixing.')
    policy = recipe or MIX_STYLES[style]
    trial = seconds <= 30
    block = policy['phraseBeats']
    fade = 0 if final else policy['fadeBeats']
    if trial:
        block = 4
        cap = max(8, min(32, int(seconds * bpm / 60 / 2 / 8) * 8))
        fade = min(fade, cap)
    entry = round(number(entry, -10000, 100000))
    current = number(current, -10000, 100000)
    requested = seconds * bpm / 60
    if trial:
        # Trial spacing is between incoming starts, not a minimum phrase+fade.
        span = max(fade + block, round(requested / block) * block)
        begin = entry + span
        end = begin + fade
    else:
        span = max(block + fade, math.ceil(requested / block) * block)
        end = math.ceil((entry + span) / block) * block
        begin = end - fade
    # Allow at least a bar to finish preparation before a scheduled handoff.
    if begin < current + 4:
        end += math.ceil((current + 4 - begin) / block) * block
        begin = end - fade
    return {'entryBeat': entry, 'mixAtBeat': begin, 'endBeat': end,
            'segmentBeats': end-entry, 'phraseBeats': block, 'fadeBeats': fade,
            'basis': 'native-beat-grid'}


class DJSession:
    def __init__(self, control_lock, port=7474, client_factory=None, availability=None, crate=None, recordings=None, archive=None, *, catalog=None, loader=None, playback=None, analysis=None, discovery=None):
        self.control_lock = control_lock
        self.native_analysis = playback is None and analysis is None
        self.analysis_backend = analysis
        self.discovery = discovery
        self.port = port
        self.factory = client_factory
        self.playback = playback
        self.archive = archive
        self.lock = threading.RLock()
        self.cancel = threading.Event()
        self._preparation_authority = threading.local()
        self.stop_audio = False
        self._voice_stop = None
        self._voice_stop_request = threading.local()
        self._transport_generation = 0
        self.solo_opening_recovery = None
        self._draft_failure_scope = None
        self._draft_failure_ids = ()
        self._voice_stop_admission = None
        self._voice_stop_confirmation = None
        self._voice_stop_clock = time.monotonic
        self.worker = None
        self.mixer = None
        self.handoff = None
        self.positions = {}
        self.folder = None
        self.observing = False
        self.eq_readings = {}
        self.catalog_job = None
        self.dig_job = None
        self._dig_resume = False
        # The decks this set plays through, in order; the pair in use right now.
        self.decks = deck_rotation.TWO
        # Four-deck rotation is off unless explicitly switched on. Its first
        # independent review found it cannot yet run against real deck
        # readings (issue #96); until that is fixed and checked live, every
        # set stays on A and B.
        self.four_deck_enabled = self.native_analysis and setting('FOUR_DECK') == '1'
        self.active_deck = None
        self.pair_decks = None
        self.failed_opening_spare = None
        self.dig_allowed = False      # the planner says when discovery is on; until then nothing browses on its own
        self._dig_ended = None
        self.dig_clock = time.monotonic
        self.background_job = None
        self._first_successor_decode = None
        self.analysis_cache = {}
        self.tempo_ramp = None
        self.copilot_requests = {}
        self.cadence_requests = {}
        self.pending_cadence = None
        self.standing_mix_cadence = None
        self.mix_cadence_saved = False
        self.availability = availability if availability is not None else RecordingAvailability()
        self.crate = crate if crate is not None else RecordCrate()
        self.crate.availability = self.availability
        if catalog is None or loader is None:
            from hyphy_engine.vdj_catalog import VirtualDJCatalog, VirtualDJRecordingLoader
            catalog = VirtualDJCatalog() if catalog is None else catalog
            loader = VirtualDJRecordingLoader(recordings) if loader is None else loader
        self.catalog = catalog
        self.loader = loader
        self.fixed_playlist = None
        self.active_playlist_id = None
        # Retain the old native database handle for custom native integrations.
        self.recordings = getattr(loader, "recordings", None)
        self.state = {'id': uuid.uuid4().hex, 'phase': 'idle', 'active': False,
                      'message': 'Discover music to build a live set.', 'candidates': [],
                      'order': [], 'events': [], 'transitions': [], 'telemetry': None,
                      'index': -1, 'secondsPerTrack': track_seconds(), 'excerptBars': 16, 'useMixCadence': True,
                      'mixStyle': 'phrase', 'phraseBeats': 64, 'fadeBeats': 64,
                      'analysis': None, 'aiReview': None, 'executionPlan': None, 'preparationSelection': None,
                      'queuedUpdate': None, 'lastQueueApplication': None, 'lastQueueRepair': None, 'catalogSearch': None,
                      'backgroundAnalysis': None, 'tempoControl': None, 'tempoTargets': None, 'rollingQueue': None,
                      'mixerBaselines': None, 'startup': None, 'lastError': None,
                      'copilotTargets': None, 'cadenceControl': None,
                      'copilot': {'mode': 'leading', 'held': False, 'command': None, 'selectionEpoch': 0},
                      'setlist': {'allowReorder': True, 'lockedIds': [], 'sourceById': {}},
                      'updated': time.time()}

    @property
    def active(self):
        with self.lock:
            return self.state['active']

    def reconciliation_snapshot(self):
        """Read control and opening receipts without copying cue or mix history."""
        with self.lock:
            state = self.state
            keys = ('id', 'phase', 'active', 'startedAt', 'message', 'lastError', 'resumeBlocked',
                    'index', 'startup', 'copilot', 'telemetry', 'setPins', 'setPlayedPins',
                    'entryCadence', 'entryCadenceAnchor', 'entryCadenceRevision', 'cadenceControl')
            result = copy.deepcopy({key: state[key] for key in keys if key in state})
            result['fixedPlaylistActive'] = self.has_running_playlist()
            result['playlistOwnsQueue'] = self.active_playlist_id is not None
            result['order'] = [{'id': track['id']} for track in state['order']]
            result['setlist'] = {'allowReorder': (state.get('setlist') or {}).get('allowReorder', True)}
            plan = state.get('executionPlan')
            if plan:
                result['executionPlan'] = {'id': plan.get('id')}
            if state['phase'] == 'error' and not state.get('lastError'):
                last_error = next((event for event in reversed(state['events']) if event.get('kind') == 'error'), None)
                if last_error:
                    result['events'] = [copy.deepcopy(last_error)]
            return result

    def snapshot(self, *, compact=False):
        from hyphy_engine.playlists import PLAYLIST_ORDER_MODES

        with self.lock:
            source = self.state
            if compact:
                excluded = {'analysis', 'aiReview', 'transitions', 'tempoSchedule'}
                source = {key: value for key, value in source.items() if key not in excluded}
                plan = source.get('executionPlan')
                if plan:
                    source['executionPlan'] = {key: plan.get(key) for key in ('id','applied')}
                queued = source.get('queuedUpdate')
                if queued:
                    source['queuedUpdate'] = {key: queued.get(key) for key in ('id','tracks','status','reason')}
            result = copy.deepcopy(source)
            result['playlistAvailable'] = self.native_analysis and callable(getattr(self.catalog, 'read_playlist', None))
            if result['playlistAvailable']:result['playlistOrderModes']=list(PLAYLIST_ORDER_MODES)
            result['playlistOwnsQueue'] = self.active_playlist_id is not None
            playlist = result.get('playlist')
            if playlist:
                playlist['ownsQueue'] = playlist['id']==self.active_playlist_id
            if playlist and playlist['ownsQueue']:
                playlist['position'] = max(0,result['index']+1)
                if playlist['status']!='error':
                    phase = result['phase']
                    status = {'playing':'playing','mixing':'playing','completed':'completed',
                              'stopped':'stopped','takeover':'error','error':'error'}.get(phase,'ready')
                    playlist.update(status=status,message=result['message'])
            if self.standing_mix_cadence is not None:
                result['mixCadence'] = self.standing_mix_cadence
            result['catalogFolder'] = copy.deepcopy(self.folder)
            result['cadenceContext'] = copilot_commands.cadence_context(self.state)
        result['copilotContext'] = copilot_commands.context(result)
        result['copilot']['supportedCommands'] = ['hold', 'go', 'off', 'on', 'mix', 'resume']
        if not result['playlistOwnsQueue']:result['copilot']['supportedCommands'].insert(2,'skip')
        result['copilot']['leadMode'] = {'leading':'all','mix':'mix','off':'off'}[result['copilot']['mode']]
        self._project_recording_availability(result)
        result['crateSummary'] = self.crate.summary()
        return result

    def _project_recording_availability(self, view):
        view['recordingAvailability'] = self.availability.snapshot()
        restricted = {row['trackId'] for row in view['recordingAvailability'] if row['code'] == PREVIEW_ONLY}
        if restricted:
            for row in view['candidates'] + view['order'] + (view.get('queuedUpdate') or {}).get('tracks', []):
                if row['id'] in restricted:
                    row['playback_verified'] = False

    def rolling_queue_snapshot(self):
        """Detach the inputs to refill selection, including exact earlier recordings."""
        fields = ('id', 'startedAt', 'index', 'active', 'phase', 'order', 'candidates', 'entryCadence',
                  'agentDirection', 'genreRedirect', 'rollingQueue', 'resumeBlocked', 'copilot', 'setlist', 'catalogSearch',
                  'setPins', 'timedContinuation', 'mixStyle', 'quickTargetBpm', 'maxTempoShift',
                  'genreTrajectory', 'genreTrajectoryDiscover',
                  'rollingEra', 'curatorOpeningGenres', 'curatorOpeningArtist', 'curatorNamedOpener', 'curatorOpeningStyleHints')
        with self.lock:
            selected = {key: self.state[key] for key in fields if key in self.state}
            selected['catalogFolder'] = self.folder
            selected['playlistOwnsQueue'] = self.active_playlist_id is not None
            selected['draftPreparationMissIds'] = self.draft_preparation_misses()
            plan = self.state.get('executionPlan')
            if plan:
                selected['executionPlan'] = {key: plan.get(key) for key in ('id', 'applied', 'targetBpm')}
                selected['protectedHandoffTempo'] = tempo_planner.protected_handoff_tempo(self.state)
            pending = self.state.get('queuedUpdate')
            if pending:
                selected['queuedUpdate'] = {key: value for key, value in pending.items()
                                            if key not in ('prepared', 'partialPrepared')}
            view = copy.deepcopy(selected)
        self._project_recording_availability(view)
        return view

    def record_provider_preview(self, track_id, provider, seconds, evidence, observed_at=None):
        """Record explicit operator/native evidence. No transport or queue edit."""
        track=self.crate.get(track_id)
        if not track:raise ValueError('Choose the exact recording already retained in the crate.')
        self.availability.record_preview_only(track_id,provider,seconds,evidence,observed_at)
        self.crate.upsert({**track,'playback_verified':False},source='provider-evidence')
        self.event(f'{track.get("title","Recording")}: {provider} preview restriction recorded; automatic loading is held.',
                   'unavailable',trackId=track_id)
        return self.snapshot()

    def _trim_candidates(self, preferred=()):
        """Bound planning memory while retaining all selected/loaded records."""
        self.state['candidates'] = self._bounded_candidates(self.state['candidates'], preferred=preferred)
        kept = {track['id'] for track in self.state['candidates']}
        self.positions = {tid: value for tid, value in self.positions.items() if tid in kept}

    def _bounded_candidates(self, records, *, preferred=(), preserve=()):
        protected = set(preserve)
        protected.update(t['id'] for t in self.state.get('order', []))
        protected.update(t['id'] for t in (self.state.get('queuedUpdate') or {}).get('tracks', []))
        protected.update((self.state.get('setlist') or {}).get('lockedIds', []))
        protected.update(self.state.get('setPins',[]))
        protected.update(t['id'] for t in self.state.get('timedContinuation', []))
        protected.update(t.get('id') for t in (self.state.get('telemetry') or {}).get('decks', []) if t.get('loaded'))
        kept = {t['id'] for t in records if t['id'] in protected}
        listened = {t['id'] for t in self.state.get('order', [])[:max(0, self.state.get('index', -1))]}
        limit = WORKING_LIMIT + len(listened & kept) if self.state.get('rollingQueue') else WORKING_LIMIT
        room = max(0, limit - len(kept))
        available = {t['id'] for t in records}
        preferred = [tid for tid in dict.fromkeys(preferred) if tid in available and tid not in kept]
        kept.update(preferred[:room])
        room = max(0, limit - len(kept))
        extras = [t['id'] for t in records if t['id'] not in kept]
        kept.update(extras[-room:] if room else [])
        return [t for t in records if t['id'] in kept]

    def admit_recalled_metadata(self, records, *, provider, authorize, preserve=()):
        """Admit detached exact metadata only while the caller's discovery lease is current."""
        from hyphy_engine.native_sources import exact_native_catalog_reference

        if (not isinstance(records, (list, tuple)) or len(records) > EXACT_RECALL_LIMIT
                or not isinstance(provider, str) or not callable(authorize)):
            raise ValueError('Recall admission needs an exact provider, a lease check and at most three recordings.')
        with self.lock:
            if self.cancel.is_set() or authorize() is not True:
                return ()
            folder = (self.folder or {}).get('id')
            if not folder:
                return ()
            working = self.state['candidates']
            known = {row['id'] for row in working}
            additions = {}
            for row in records:
                if not isinstance(row, dict) or not isinstance(engine := row.get('engine'), dict):
                    continue
                track_id = row.get('id')
                digest = recording_digest(track_id, namespace=self.loader.namespace)
                if (not digest or track_id in known or track_id in additions
                        or engine.get('selection_id') != digest or engine.get('folder_id') != folder):
                    continue
                reference = exact_native_catalog_reference(track_id,row.get('catalog'))
                if not reference or reference[0] != provider or self.availability.blocked(track_id):
                    continue
                body = recalled_metadata_body(row)
                if not all(isinstance(body.get(key),str) and body[key].strip() for key in ('title','artist')):
                    continue
                additions[track_id] = body
            if not additions:
                return ()
            bounded = self._bounded_candidates([*working,*additions.values()], preferred=additions, preserve=preserve)
            admitted = tuple(row['id'] for row in bounded if row['id'] in additions)
            if admitted:
                if self.cancel.is_set() or authorize() is not True:
                    return ()
                self.state['candidates'] = bounded
            return admitted

    def remember_record(self, track, *, source='discovery', query=None, position=None, analysis=None):
        """Persist first, then keep a bounded selection in the working set."""
        archived, inserted = self.crate.upsert(track, source=source, query=query, position=position, analysis=analysis)
        record = {k: v for k, v in archived.items() if k not in ('crate', 'crateSlot')}
        self.keep_catalog_candidate(record, query, position, replace=True)
        return record, inserted

    def keep_catalog_candidate(self, record, query, position, *, replace=False):
        """Keep a native candidate and its browser locator in the working set."""
        with self.lock:
            known = {t['id'] for t in self.state['candidates']}
            inserted = record['id'] not in known
            if inserted:
                self.state['candidates'].append(copy.deepcopy(record))
            elif replace:
                self.state['candidates'] = [copy.deepcopy(record) if t['id'] == record['id'] else t for t in self.state['candidates']]
            if query:
                self.positions[record['id']] = {'position': position or 0, 'query': query}
            self._trim_candidates()
            return inserted

    def keep_scoped_catalog_candidate(self, record, query, position, *, authorize, replace=False):
        """Commit a speculative candidate and browser position within its admission lease."""
        with self.lock:
            candidates = self.state['candidates']
            track_id = record['id']
            inserted = all(row['id'] != track_id for row in candidates)
            if inserted:
                candidates = [*candidates, copy.deepcopy(record)]
            elif replace:
                candidates = [copy.deepcopy(record) if row['id']==track_id else row for row in candidates]
            bounded = self._bounded_candidates(candidates)
            kept = {row['id'] for row in bounded}
            if track_id not in kept:
                return False, False
            positions = {tid: value for tid, value in self.positions.items() if tid in kept}
            if query:
                positions[track_id] = {'position':position or 0, 'query':query}
            authorize()
            self.state['candidates'], self.positions = bounded, positions
            return True, inserted

    def hydrate_records(self, ids, keep=()):
        """Recall exact archived metadata; this never loads or plays audio.

        `keep` names working recordings the caller still relies on; making
        room for the recalled ones never evicts them.
        """
        if not isinstance(ids, (list, tuple)) or len(ids) > 32:
            raise ValueError('Recall at most 32 crate recordings at a time.')
        found, locators = [], {}
        for track_id in dict.fromkeys(ids):
            record = self.crate.get(track_id)
            if not record:
                continue
            record = {k: v for k, v in record.items() if k not in ('crate', 'crateSlot')}
            locator = self.crate.locator(track_id)
            if not locator:
                # Archived metadata may predate saved browser cursors. Use a
                # safe title/artist search, then revalidate the exact engine ID.
                query = self.catalog.keywords(record.get('artist'), record.get('title'))
                locator = {'query': query, 'position': 0} if query else None
            found.append(record)
            if locator:
                locators[track_id] = locator
        with self.lock:
            # Recall is one operation: adding a later result must not evict a
            # more relevant earlier result that happened to be an old row.
            by_id = {t['id']: t for t in self.state['candidates']}
            by_id.update({t['id']: copy.deepcopy(t) for t in found})
            self.state['candidates'] = list(by_id.values())
            self.positions.update(locators)
            if self.folder is None:
                folder_id = next(((t.get('engine') or {}).get('folder_id') for t in found
                                  if (t.get('engine') or {}).get('folder_id')), None)
                if folder_id:
                    self.folder = {'id': folder_id}
            self._trim_candidates(preferred=[t['id'] for t in found] + [tid for tid in keep if isinstance(tid, str)])
            retained = {t['id'] for t in self.state['candidates']}
        return [t for t in found if t['id'] in retained]

    def set_pins(self, ids, *, restoring=False):
        """Retain exact future-inclusion requests, without changing playback."""
        from hyphy_engine.set_plan import MAX_PINS,exact_id
        if (not isinstance(ids,list) or len(ids)>MAX_PINS or any(not exact_id(tid) for tid in ids)
                or len(set(ids))!=len(ids)):
            raise ValueError(f'Pin at most {MAX_PINS} distinct exact recordings for this set.')
        rows=[self.crate.get(tid) for tid in ids]
        if any(row is None for row in rows):raise ValueError('A pinned recording is missing from the saved crate.')
        old=set(self.snapshot().get('setPins',[]))
        if not restoring:self.require_available([tid for tid in ids if tid not in old])
        with self.lock:
            self.state['setPins']=list(ids)
            self.hydrate_records(ids)
            self._trim_candidates()
        return self.snapshot()

    def recall_records(self, text, limit=12):
        rows = self.crate.search(text, limit=limit)
        return self.hydrate_records([t['id'] for t in rows if not self.availability.blocked(t['id'])])

    def control_state(self, *, include_scope=False):
        """Copy only cached physical readings for the high-frequency UI lane.

        The program/library/analysis has its own slower endpoint. Never rebuild
        that payload or acquire the OSC owner merely to read a fader.
        """
        with self.lock:
            result = {'sessionId': self.state['id'], 'telemetry': copy.deepcopy(self.state.get('telemetry'))}
            if include_scope:
                result.update(startedAt=self.state.get('startedAt'),startRequestId=self.state.get('startRequestId'))
            return result

    def require_available(self, ids):
        for track_id in ids:
            unavailable=self.availability.blocked(track_id)
            if unavailable:
                raise ValueError(unavailable['reason']+' This recording is excluded from automatic selection until it can be checked again.')

    def restore_lead_mode(self, mode):
        """Restore a preference on an idle session, never a transport command."""
        if mode not in ('all', 'mix', 'off'):
            raise ValueError('Unknown lead mode.')
        with self.lock:
            if self.state['active'] or any(d.get('playing') for d in (self.state.get('telemetry') or {}).get('decks', [])):
                raise ValueError('A saved lead mode cannot replace a running session.')
            state = self.state['copilot']
            if (state.get('command') or {}).get('status') == 'pending':
                raise ValueError('A saved lead mode cannot replace a pending control.')
            requested = {'all': 'leading', 'mix': 'mix', 'off': 'off'}[mode]
            if state['mode'] != requested:
                state.update(mode=requested, held=False, selectionEpoch=state.get('selectionEpoch', 0)+1)

    def verify_manual_opening(self, expected, selection_epoch):
        """Read all native deck play flags before taking an idle manual booth."""
        if not self.control_lock.acquire(timeout=.35):
            raise ValueError(f'{self.backend_name} is busy. Try the set again after its current check.')
        try:
            with self.lock:
                state = self.state
                copilot_commands.check_context(state, expected)
                if (dj_settings.lead(state)!='off' or dj_settings.selection_epoch(state)!=selection_epoch
                        or (state['copilot'].get('command') or {}).get('status')=='pending'
                        or not playback_requests.idle_decks(state) or self.worker and self.worker.is_alive()):
                    raise ValueError('The booth changed. Check the decks before starting another set.')
                try:
                    with self.connect(timeout=.5, budget_seconds=2) as client:
                        native_count = number(self.read(client,'deck_count'),2,4) if self.playback is None else len(self.decks)
                        if native_count not in (2,4):
                            raise BridgeError('The deck layout could not be confirmed.')
                        playing = any(as_bool(self.read(client,'playing',deck)) for deck in range(1,int(native_count)+1))
                except (BridgeError,OSError,ValueError) as error:
                    raise ValueError(f'{self.backend_name} could not confirm that all decks are paused. Check the decks and try again.') from error
                if playing:
                    raise ValueError(f'{self.backend_name} is playing under manual control. Pause playback before starting a new set.')
        finally:
            self.control_lock.release()

    def capture_manual_opening(self, expected):
        """Confirm the manual deck and its target before a catalog search."""
        from hyphy_engine.manual_opening import capture

        if not self.control_lock.acquire(timeout=.35):
            raise ValueError(f'{self.backend_name} is busy. Try the set again after its current check.')
        try:
            with self.lock, self.connect(timeout=.45,budget_seconds=3) as client:
                if (self.state['active'] or dj_settings.lead(self.state) not in ('off','all')
                        or self.state.get('resumeBlocked') or self.worker and self.worker.is_alive()):
                    raise ValueError('The booth changed before the manual handoff could be checked.')
                return capture(self,client,expected)
        finally:
            self.control_lock.release()

    def request_cadence(self, intervals, request_id, expected):
        """Schedule a measured cadence change after the current prepared handoff."""
        pattern = validate_entry_cadence(intervals)
        if pattern is None:
            raise ValueError('Choose at least one supported entry interval.')
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 100:
            raise ValueError('A cadence request ID is required.')
        with self.lock:
            previous = self.cadence_requests.get(request_id)
            if previous is not None:
                if previous['expected'] != expected or previous['receipt']['intervals'] != pattern:
                    raise ValueError('This cadence request ID already belongs to a different change.')
                return copy.deepcopy(previous['receipt'])
            state = self.state
            if not isinstance(expected, dict) or expected != copilot_commands.cadence_context(state):
                raise ValueError('The prepared set changed before the cadence request arrived. Ask again.')
            plan = state.get('executionPlan') or {}
            control = state['copilot']
            if (not state['active'] or state['phase'] != 'playing' or not state.get('startedAt')
                    or state['mixStyle'] != 'phrase' or not plan.get('applied') or not state.get('entryCadence')
                    or self.cancel.is_set() or state.get('resumeBlocked')
                    or control['mode'] not in ('leading', 'mix') or control['held']
                    or (control.get('command') or {}).get('status') == 'pending'):
                raise ValueError('A cadence change needs a running timed set outside a blend or hold.')
            index = state['index']
            tracks = state['order'][index:index + 3]
            cues = plan.get('selections', ())[index:index + 3]
            ids = tuple(track['id'] for track in tracks)
            if (len(ids) != 3 or tuple(cue.get('trackId') for cue in cues) != ids
                    or not all(cue.get('id') and cue.get('replayVerified') is True for cue in cues)):
                raise ValueError('The current handoff stays scheduled. Ask again when another recording is prepared.')
            current, cued = copilot_commands.playing_pair(state)
            timing = state.get('timing') or {}
            end_beat, beat, bpm = timing.get('endBeat'), current.get('beatPosition'), current.get('bpm')
            if (not all(type(value) in (int, float) and math.isfinite(value) for value in (end_beat, beat, bpm))
                    or bpm <= 0 or timing.get('basis') != 'cadence-measured-exit'):
                raise ValueError('Wait for the current verified handoff to be scheduled before changing cadence.')
            remaining = max(0, end_beat - beat) * 60 / bpm
            now = time.time()
            receipt = {'id':request_id, 'action':'cadence', 'status':'pending', 'at':now,
                       'intervals':list(pattern), 'effectiveIndex':index+1,
                       'message':'The current handoff stays scheduled. Checking the cadence for the following pair.'}
            self._finish_cadence('superseded', 'A newer cadence request replaced this change.')
            request = {'expected':copy.deepcopy(expected), 'receipt':receipt,
                       'decks':(cued['deck'], deck_rotation.following(cued['deck'], self.decks)),
                       'command':copy.deepcopy(control.get('command')),
                       'expiresAt':time.monotonic()+min(240, max(30, remaining+30))}
            self.pending_cadence = request
            self.cadence_requests[request_id] = request
            if len(self.cadence_requests)>32:
                self.cadence_requests.pop(next(iter(self.cadence_requests)))
            state.update(cadenceControl=receipt, updated=now)
            return copy.deepcopy(receipt)

    def cadence_receipt(self, request_id):
        """Read the exact request even after another cadence supersedes it."""
        if not isinstance(request_id, str):
            return None
        with self.lock:
            request = self.cadence_requests.get(request_id)
            return copy.deepcopy(request['receipt']) if request is not None else None

    def cancel_cadence(self, request_id):
        """Revoke this exact pending change, without touching the mixer."""
        with self.lock:
            if not self.pending_cadence or self.pending_cadence['receipt']['id'] != request_id:
                return False
            self._finish_cadence('cancelled', 'The cadence request ended before it took effect.')
            return True

    def _finish_cadence(self, status, message, **facts):
        """Settle the current cadence mailbox while holding the session lock."""
        if self.pending_cadence is None:
            return
        receipt = self.pending_cadence['receipt']
        receipt.update(status=status, message=message, completedAt=time.time(), **facts)
        self.pending_cadence = None
        self.event(message, 'cadence-control', status=status)

    def service_cadence(self, reading, window, elapsed_loop_seconds):
        """Apply a pending cadence only at the prepared following pair."""
        with self.lock:
            request = self.pending_cadence
            if not request:
                return None
            state = self.state
            receipt = request['receipt']
            context = request['expected']
            index = state['index']
            expected_index = receipt['effectiveIndex']
            first = context['index']
            control = state['copilot']
            selection = state.get('executionPlan') or {}
            current_context = copilot_commands.cadence_context(state, index=first)
            cues = selection['selections'][first:first + 3] if current_context == context else ()
            if (time.monotonic() >= request['expiresAt'] or self.cancel.is_set() or not state['active']
                    or state['phase'] != 'playing' or state.get('resumeBlocked')
                    or control['mode'] not in ('leading', 'mix') or control['held']
                    or control.get('command') != request['command']
                    or index not in (first, expected_index)
                    or current_context != context or not selection.get('id')
                    or [cue.get('trackId') for cue in cues] != context['trackIds']
                    or any(cue.get('replayVerified') is not True for cue in cues)):
                self._finish_cadence('blocked', 'The verified pair or control changed before the new cadence could start. Ask again.')
                return None
            if index == first:
                return None
            try:
                old = (state.get('transitions') or [{}])[-1]
                completed_at = old.get('completedAt')
                if (old.get('verified') is not True or [old.get('from'), old.get('to')] != context['trackIds'][:2]
                        or type(completed_at) not in (int, float) or not math.isfinite(completed_at)
                        or completed_at < receipt['at']):
                    raise ValueError('The preceding handoff was not confirmed.')
                current, cued = copilot_commands.playing_pair({**state, 'telemetry':reading})
                if (current['deck'], cued['deck']) != request['decks']:
                    raise ValueError('The physical decks changed.')
                beat, bpm = current.get('beatPosition'), current.get('bpm')
                if not all(type(value) in (int, float) and math.isfinite(value) for value in (beat, bpm)) or bpm <= 0:
                    raise ValueError('The native beat clock is unavailable.')
                lead = max(copilot_commands.HANDOFF_LEAD_BEATS, bpm * 4 / 60)
                minimum = beat + lead
                if window['mixAtBeat'] <= minimum:
                    raise ValueError('The next prepared handoff is already too close.')
                ramp = self.tempo_ramp
                if ramp and ramp.running:
                    raise ValueError('A tempo ramp is already running for this handoff.')
                reserved = self.reserved_tempo_exit(state, current)
                changed = copilot_commands.retime(state, current, window['fadeBeats'],
                    entry_interval=receipt['intervals'][0], actual_entry=window,
                    elapsed_loop_seconds=elapsed_loop_seconds,
                    minimum_exit_beat=max(minimum, reserved) if reserved is not None else minimum,
                    latest_beat=reserved,cadence_stage='operator-cadence')
                if changed['mixAtBeat'] <= minimum or abs(changed['plannedEntryInterval'] - receipt['intervals'][0]) > 2:
                    raise ValueError('No verified full blend fits the requested interval.')
            except ValueError as error:
                self._finish_cadence('blocked', f'{error} The previous cadence stays in effect.')
                return None
            pattern = list(receipt['intervals'])
            state.update(entryCadence=pattern, entryCadenceAnchor=index, entryCadenceRevision=receipt['id'],
                         timing=dict(changed), targetBeat=changed['mixAtBeat'], fadeBeats=changed['fadeBeats'],
                         segmentBeats=changed['segmentBeats'], updated=time.time())
            label = ', then '.join(str(interval) for interval in pattern)
            self._finish_cadence('confirmed', f'Entry cadence scheduled: {label} seconds.',
                plannedEntryInterval=changed['plannedEntryInterval'], handoffBeat=changed['mixAtBeat'],
                planId=selection['id'])
            return pattern, index, changed

    def copilot_command(self, action, command_id, expected, *, held_recording=None):
        """Accept once against an exact run/plan/pair. Only the OSC owner loads.

        Holding gates future handoffs, not the playing transport. Off uses the
        existing takeover path. On can resume only a coherent, measured pair.
        """
        if action not in ('hold', 'go', 'skip', 'off', 'on', 'mix', 'resume'):
            raise ValueError('Unknown Copilot control.')
        if not isinstance(command_id, str) or not 1 <= len(command_id) <= 100:
            raise ValueError('A command identity is required.')
        with self.lock:
            previous = self.copilot_requests.get(command_id)
            if previous:
                if (previous['action'] != action or previous['context'] != expected
                        or previous.get('heldRecording') != held_recording):
                    raise ValueError('This command identity belongs to a different request.')
                return self.snapshot()
            s = self.snapshot()
            copilot_commands.check_context(s, expected)
            if action=='skip' and s['playlistOwnsQueue']:
                raise ValueError('Skip would change the saved playlist order.')
            if held_recording is not None and (action != 'resume' or held_recording != copilot_commands.held_recording(s)):
                raise ValueError('The held recording changed before Resume arrived. No playback was started.')
            state = self.state['copilot']
            audible = any(d.get('playing') for d in (s.get('telemetry') or {}).get('decks', []))
            resuming = (action in ('go','on','mix','resume') and not s['active']
                        and copilot_commands.resumable(s) and (audible or action == 'resume'))
            if (state.get('command') or {}).get('status') == 'pending' and action != 'off':
                raise ValueError('Wait for the pending Copilot control to finish.')
            if action in ('on','mix','resume') and not s['active'] and s['phase'] == 'error' and not resuming:
                raise ValueError(s.get('lastError') or 'The set stopped after an engine error. Playback has not resumed.')
            if action == 'resume' and not s['active'] and not resuming:
                raise ValueError('There is no interrupted prepared set to resume. Say start the queue to begin.')
            if resuming:
                current, _ = (copilot_commands.resume_pair(s, allow_paused=True) if action == 'resume'
                              else copilot_commands.playing_pair(s))
                final = s['index'] == len(s['order'])-1
                plan = s.get('executionPlan') or {}
                if not plan.get('applied'):
                    raise ValueError('Handback needs the prepared mix plan.')
                copilot_commands.retime(s,current,0 if final else plan['transitions'][s['index']]['fadeBeats'],final)
            if action in ('hold', 'go', 'skip') or action=='resume' and s['active'] and state['held']:
                if not resuming and (not s['active'] or s['phase'] != 'playing' or state['mode'] not in ('leading', 'mix')):
                    raise ValueError('This control needs a running set outside a blend.')
                if action == 'skip' and state['mode'] == 'mix':
                    raise ValueError('Mixing only keeps your chosen order. Pick the replacement in Catalog.')
                current, _ = copilot_commands.playing_pair(s)
                if s['index']+1 >= len(s['order']):
                    raise ValueError('There is no next recording to steer.')
                quick_go=action=='go' and s.get('mixStyle')=='quick' and (s.get('timing') or {}).get('basis')=='native-beat-grid'
                if not (s.get('executionPlan') or {}).get('applied') and not quick_go:
                    raise ValueError('This control needs an applied measured mix plan.')
                if action == 'hold' and not state['held']:
                    reserved_exit=self.reserved_tempo_exit(s,current)
                    copilot_commands.retime(s,current,s.get('fadeBeats',0),minimum_exit_beat=reserved_exit,
                                             allow_bar_shift=reserved_exit is not None)
                if action == 'skip':
                    copilot_commands.skip_plan(s)  # reject before any transport
                if resuming:
                    copilot_commands.retime(s,current,s['executionPlan']['transitions'][s['index']]['fadeBeats'])
            if action in ('on', 'mix') and not s['active'] and audible:
                if not resuming:
                    raise ValueError('Take over and inspect the playing pair before resuming Copilot.')
                copilot_commands.playing_pair(s)
            if action == 'off' and (state.get('command') or {}).get('status') == 'pending':
                self._copilot_result('cancelled', 'The pending control was cancelled by takeover.')
            receipt = {'id': command_id, 'action': action, 'context': copy.deepcopy(expected),
                       'status': 'pending', 'at': time.time(), 'message': 'Control accepted; the engine is checking it.'}
            if held_recording is not None:
                receipt['heldRecording'] = copy.deepcopy(held_recording)
            self.copilot_requests[command_id] = receipt
            state['command'] = receipt
            if action in ('on', 'mix', 'off', 'resume') or resuming:
                state['selectionEpoch'] = state.get('selectionEpoch', 0) + 1
            if action == 'hold':
                timing = s.get('timing') or {}
                state.update(held=True, heldCountdownBeats=max(0, timing.get('mixAtBeat', current['beatPosition'])-current['beatPosition']))
                self._copilot_result('confirmed', 'The next handoff is paused. The current recording keeps playing.')
            elif action == 'off':
                state.update(mode='off', held=False)
                self.stop(pause=False)
                if s['active']:
                    receipt['message']='Handing the decks back. Owned automation is stopping.'
                else:
                    self._copilot_result('confirmed', 'Copilot is off. The decks are yours.')
            elif action=='resume' and s['active'] and state['held']:
                receipt['message']='Resuming the next handoff at a verified cue.'
            elif action in ('on', 'mix', 'resume') or resuming:
                requested_mode = 'mix' if action == 'mix' else 'leading'
                if resuming:
                    try:
                        state['mode'] = requested_mode
                        if action == 'resume':
                            guard = {'held_recording': held_recording} if held_recording is not None else {}
                            self.start(resume=True,adopt_mixer=True,resume_paused=True,**guard)
                        else:
                            self.start(resume=True,adopt_mixer=True)
                    except (ValueError, BridgeError):
                        state['mode'] = s['copilot']['mode']
                        self._copilot_result('failed', 'Copilot could not resume the measured set.')
                        raise
                else:
                    state['mode']=requested_mode
                    if not s['active']:state['held']=False
                    self._copilot_result('confirmed', 'Mixing only. Your chosen tracks stay in order; Copilot times the blends.' if action == 'mix' else
                                         'Copilot is leading this set.' if s['active'] else 'Copilot is on. Music remains paused.')
            self.state['updated'] = time.time()
            return self.snapshot()

    def _copilot_result(self, status, message, command_id=None, *, handoff_schedule=None):
        with self.lock:
            command = self.state['copilot'].get('command')
            if command_id is not None and (not command or command['id'] != command_id):
                return
            if command:
                command.update(status=status, message=message, completedAt=time.time())
                if handoff_schedule is not None:
                    command['handoffSchedule'] = handoff_schedule
            self.state['updated'] = time.time()
            self.event(message, 'copilot-control', status=status)

    def reserved_tempo_exit(self, snapshot, current):
        """The current timed deck can use the later exit confirmed at ramp dispatch."""
        ramp=self.tempo_ramp
        if (ramp is None or ramp.reserved_exit is None or not snapshot.get('entryCadence')
                or not snapshot['active'] or snapshot['phase']!='playing' or current.get('playing') is not True
                or ramp.reserved_owner!=(snapshot['id'],snapshot['startedAt'])
                or (ramp.deck,ramp.track['id'])!=(current.get('deck'),current.get('id'))):
            return None
        plan=snapshot.get('executionPlan') or {}
        rows=plan.get('tempoSchedule') or []
        index=snapshot['index']
        if plan.get('applied') and 0<=index<len(rows) and rows[index]==ramp.row:
            cue=plan['selections'][index]
            if (cue['trackId'],cue['entryBeat'])==(ramp.track['id'],ramp.entry):
                return ramp.reserved_exit
        return None

    def service_copilot(self, client, current, incoming, ready, target, window):
        """Called only by the existing playback worker between timing reads."""
        with self.lock:
            command = self.state['copilot'].get('command') or {}
            if command.get('status') != 'pending' or command.get('action') not in ('go', 'skip', 'resume'):
                return None
            s = self.snapshot()
        command = s['copilot'].get('command') or {}
        try:
            if command['action']=='skip' and s['playlistOwnsQueue']:
                raise ValueError('Skip would change the saved playlist order.')
            copilot_commands.check_context(s, command['context'])
            active, cued = copilot_commands.playing_pair(s)
            if active['deck'] != current['deck'] or cued['deck'] != incoming:
                raise ValueError('The playing pair changed before the control could run.')
            reserved_exit=self.reserved_tempo_exit(s,active)
            timing_options={'minimum_exit_beat':reserved_exit,'allow_bar_shift':reserved_exit is not None}
            if command['action'] in ('go','resume'):
                schedule = None
                if s.get('mixStyle')=='quick' and window.get('basis')=='native-beat-grid':
                    block=window['phraseBeats']
                    next_bar=window['entryBeat']+math.ceil((active['beatPosition']+2-window['entryBeat'])/block)*block
                    begin=min(window['mixAtBeat'],next_bar)
                    end=begin+window['fadeBeats']
                    changed={**window,'mixAtBeat':begin,'endBeat':end,'segmentBeats':end-window['entryBeat']}
                    message='The next recording enters at the next available grid bar.'
                else:
                    self.verify_analysis_receipts(s['analysis'])
                    if command['action']=='go':
                        changed = copilot_commands.go_handoff(s,active,window,reserved_exit)
                        message, schedule = copilot_commands.handoff_schedule(active,window,changed)
                    else:
                        changed = copilot_commands.retime(s,active,window['fadeBeats'],actual_entry=window,**timing_options)
                        message = 'The next recording enters at the next verified cue.'
                with self.lock:
                    self.check()
                    control = self.state['copilot']
                    pending = control.get('command') or {}
                    if pending.get('id') != command['id'] or pending.get('status') != 'pending':
                        return None
                    copilot_commands.check_context(self.state,command['context'])
                    if self.reserved_tempo_exit(self.state,active)!=reserved_exit:
                        raise ValueError('The timed ramp reservation changed. No handoff was started.')
                    self.state['copilot']['held'] = False
                    self._copilot_result('confirmed',message,command['id'],handoff_schedule=schedule)
                return {'window': changed}
            order, prepared = copilot_commands.skip_plan(s)
            plan = prepared['executionPlan']
            plan['applied'] = True
            revised = {**s, **prepared, 'order': order}
            if reserved_exit is not None and self.reserved_tempo_exit(revised,active)!=reserved_exit:
                raise ValueError('The replacement would change the active tempo route.')
            changed = copilot_commands.retime(revised,active,plan['transitions'][s['index']]['fadeBeats'],**timing_options)
            self.verify_analysis_receipts(prepared['analysis'])
        except ValueError as exc:
            self._copilot_result('failed', str(exc), command['id'])
            return None
        # Preparation touches only the observed silent incoming deck. A failed
        # load is not undone, retried, or published as a successful queue change.
        try:
            if self.mixer:
                self.mixer.cancel_ramps(client)
                self.mixer.reset_paused(client, incoming)
            ready(client, order[s['index']+1], incoming, target, s['index']+1, plan)
            reading = self.telemetry(client)
            if reading['decks'][incoming-1]['id'] != order[s['index']+1]['id'] or reading['decks'][incoming-1]['playing']:
                raise BridgeError('The replacement pick was not confirmed. No handoff was started.')
            observed, _ = copilot_commands.playing_pair({**revised, 'telemetry': reading})
            changed = copilot_commands.retime(revised,observed,changed['fadeBeats'],**timing_options)
            with self.lock:
                self.check()
                if reserved_exit is not None:
                    copilot_commands.check_context(self.state,command['context'])
                    if self.reserved_tempo_exit(self.state,observed)!=reserved_exit:
                        raise ValueError('The timed ramp reservation changed. No handoff was started.')
                self.state.update(order=order, **prepared)
                self._copilot_result('confirmed', f"{order[s['index']+1]['title']} is the next prepared pick.", command['id'])
            return {'window': changed, 'order': order, 'plan': plan, 'telemetry': reading}
        except (ValueError, BridgeError, OSError):
            self._copilot_result('unconfirmed', 'The replacement could not be confirmed. Scheduling stopped; no retry was sent.', command['id'])
            raise

    def prepare_fresh_set(self, expected_session_id=None):
        """Retry one owned idle cleanup before admitting a fresh playback scope."""
        with self.lock:
            state = self.state
            if playback_requests.solo_opening_held(state):
                raise playback_requests.FreshSetBlocked(playback_requests.native_start_block(state))
            session_id = state['id']
            scope = session_id,self._transport_generation
            if expected_session_id is not None and session_id != expected_session_id:
                raise playback_requests.FreshSetBlocked('The queue changed. Ask again to start a new set.')
            if not playback_requests.idle_decks(state) or self.worker and self.worker.is_alive():
                raise playback_requests.FreshSetBlocked('Pause playback and finish preparation before starting a fresh set.')
            if not state.get('resumeBlocked'):
                return scope
        if not self.control_lock.acquire(timeout=.35):
            raise playback_requests.FreshSetBlocked(f'{self.backend_name} is busy. Try the new set again after its current check.')
        try:
            with self.lock:
                state = self.state
                if ((state['id'],self._transport_generation)!=scope or not playback_requests.idle_decks(state)
                        or self.worker and self.worker.is_alive()):
                    raise playback_requests.FreshSetBlocked('The decks changed. Ask again to start a fresh set.')
                if not state.get('resumeBlocked'):
                    return scope
                pending = merge_cleanup_pending(state.get('cleanupPending'))
                reason = playback_requests.native_start_block(state)
                if not any(pending.get(key) for key in ('analysis','loops','ramps','openingPauseScratch')):
                    raise playback_requests.FreshSetBlocked(reason)
                addressed_ramps = {int(name[0]) for name in pending.get('ramps',[])
                                   if name[:2] in ('1:','2:','3:','4:')}
                decks = sorted(set(self.decks) | addressed_ramps | {row['deck'] for field in ('analysis','loops')
                                                                    for row in pending.get(field,[])})
                try:
                    with self.connect(timeout=.5, budget_seconds=3) as client:
                        if any(as_bool(read_playback(client, Reading('playing', deck))) for deck in decks):
                            raise playback_requests.FreshSetBlocked('A deck is playing in the DJ app. Pause it before starting a fresh set.')
                        self.retry_paused_cleanup(client, fresh_set_decks=decks)
                except (BridgeError,OSError,ValueError) as error:
                    if isinstance(error, playback_requests.FreshSetBlocked):
                        raise
                    raise playback_requests.FreshSetBlocked(playback_requests.native_start_block(state) or reason) from error
                if state.get('resumeBlocked'):
                    raise playback_requests.FreshSetBlocked(playback_requests.native_start_block(state) or reason)
                return scope
        finally:
            self.control_lock.release()

    def new_set(self, *, verify_cleanup=False):
        expected = self.prepare_fresh_set() if verify_cleanup else None
        with self.lock:
            if playback_requests.solo_opening_held(self.state):
                raise playback_requests.FreshSetBlocked(playback_requests.native_start_block(self.state))
            if (self.state['active'] or self.worker and self.worker.is_alive()
                    or any(d.get('playing') for d in (self.state.get('telemetry') or {}).get('decks',[]))):
                raise ValueError('Pause playback and finish preparation before starting a fresh set.')
            if verify_cleanup and ((self.state['id'],self._transport_generation)!=expected or self.state.get('resumeBlocked')):
                raise playback_requests.FreshSetBlocked(playback_requests.native_start_block(self.state) or
                    'The queue changed. Ask again to start a new set.')
            catalog=copy.deepcopy(self.state['candidates'])
            self.archive_call('boundary')
            cleanup={key:copy.deepcopy(self.state.get(key)) for key in ('resumeBlocked','cleanupPending')}
            self.state = DJSession(
                self.control_lock, self.port, self.factory, availability=self.availability,
                crate=self.crate, playback=self.playback, catalog=self.catalog, loader=self.loader,
                analysis=self.analysis_backend, discovery=self.discovery,
            ).state
            self.fixed_playlist=None
            self.active_playlist_id=None
            # Fresh set clears its order, not the operator's music collection.
            # Exact identities and saved searches still revalidate at load.
            self.state['candidates']=catalog
            self.state.update(cleanup)
            self.state['operatorFresh']=True
            self.eq_readings={}
            self.catalog_job=None
            self.analysis_cache={}
            self.copilot_requests={}
            self.cadence_requests={}
            self.pending_cadence=None
            self.state['message']='Fresh set. Tell the DJ what you want to hear.'
            return self.snapshot()

    def new_set_when_clean(self):
        return self.new_set(verify_cleanup=True)

    def verify_analysis_receipts(self, report):
        if self.analysis_backend is not None:
            return cue_planner.verify_receipts(report, read_features=self.analysis_backend.read_features)
        if not self.native_analysis:
            raise ValueError('This session has no measured analysis adapter.')
        return cue_planner.verify_receipts(report)

    def _analysis_report(self, tracks):
        if self.analysis_backend is not None:
            return self.analysis_backend.track_analysis(tracks)
        return track_analysis(tracks)

    def _waveform(self, track_id, evidence, selection_id=None):
        digest = (evidence.get('energyMap') or {}).get('reportDigest')
        if self.analysis_backend is not None:
            return self.analysis_backend.verified_waveform(track_id, evidence.get('duration'), digest)
        native_id = selection_id or recording_digest(track_id, namespace='virtualdj')
        if self.native_analysis and native_id:
            return verified_waveform(native_id, evidence.get('duration'), digest)
        return None

    def waveform(self,track_id):
        """Read prepared display data for this session's exact recording only."""
        snapshot=self.snapshot()
        evidence=next((t for t in (snapshot.get('analysis') or {}).get('tracks',[]) if t.get('id')==track_id),None)
        return self._waveform(track_id, evidence) if evidence else None

    def _restore_catalog_bindings(self, candidates):
        """Validate exact backend identities before a catalog can be restored."""
        positions, folders, seen_ids = {}, set(), set()
        for track in candidates:
            if not isinstance(track, dict) or not isinstance(track.get('engine'), dict):
                raise ValueError('Saved track metadata is incomplete.')
            engine = track['engine']
            for field in ('selection_id', 'folder_id'):
                if not is_digest(engine.get(field)):
                    raise ValueError('Saved track identity is invalid.')
            if (recording_digest(track.get('id'), namespace=self.loader.namespace) != engine['selection_id']
                    or track['id'] in seen_ids):
                raise ValueError('Saved track identity is duplicated or inconsistent.')
            seen_ids.add(track['id'])
            number(track.get('bpm'), 40, 300)
            if not isinstance(track.get('title'), str) or not track['title'].strip():
                raise ValueError('Saved track has no title.')
            if not isinstance(track.get('artist'), str):
                raise ValueError('Saved track artist is invalid.')
            if query := self.catalog.keywords(track['artist'], track['title']):
                positions[track['id']] = {'position': 0, 'query': query}
            folders.add(engine['folder_id'])
        return positions, folders

    def restore(self, saved):
        """Explicit local recovery of a crate. Never restore active transport."""
        if not isinstance(saved, dict):
            raise ValueError('Saved set must be a session object.')
        saved = saved.get('final', saved)
        candidates = saved.get('candidates') if isinstance(saved, dict) else None
        if not isinstance(candidates, list) or not 1 <= len(candidates) <= 100:
            raise ValueError('Saved set needs 1–100 catalog records.')
        positions, folders = self._restore_catalog_bindings(candidates)
        # A crate can retain recordings found in earlier folders. Their origin
        # is provenance, not the current search scope. Recover that scope
        # explicitly; all later search/load identity and folder guards remain.
        catalog_folder = saved.get('catalogFolder')
        if catalog_folder is not None:
            if (not isinstance(catalog_folder,dict) or
                    not isinstance(catalog_folder.get('id'),str) or
                    not re.fullmatch(r'[a-f0-9]{64}',catalog_folder['id'])):
                raise ValueError('Saved catalog folder binding is invalid.')
            catalog_folder = {'id':catalog_folder['id']}
        elif len(folders) == 1:
            catalog_folder = {'id':next(iter(folders))}
        else:
            raise ValueError('A saved multi-catalog crate needs a current catalog folder binding. Inspect the catalog before restoring.')
        order = saved.get('order')
        if not isinstance(order, list) or any(not isinstance(t, dict) or not isinstance(t.get('id'),str) for t in order):
            raise ValueError('Saved set has no valid order.')
        recovered=saved.get('setlist',{'allowReorder':True,'lockedIds':[],'sourceById':{}})
        order_ids={t.get('id') for t in order}
        if (not isinstance(recovered,dict) or type(recovered.get('allowReorder')) is not bool
                or not isinstance(recovered.get('lockedIds'),list)
                or any(not isinstance(i,str) or i not in order_ids for i in recovered['lockedIds'])
                or len(set(recovered['lockedIds']))!=len(recovered['lockedIds'])
                or not isinstance(recovered.get('sourceById'),dict)
                or any(i not in order_ids or source not in ('planner','operator') for i,source in recovered['sourceById'].items())):
            raise ValueError('Saved setlist preferences are invalid.')
        with self.lock:
            if self.state['active']:
                raise ValueError('Cannot restore an active set.')
            before = copy.deepcopy(self.state)
            try:
                self.state['candidates'] = copy.deepcopy(candidates)
                self.state['setlist']={'allowReorder':True,'lockedIds':[],'sourceById':{}}
                if order:
                    recovered_route=None
                    if isinstance(saved.get('analysis'),dict) and isinstance(saved.get('aiReview'),dict):
                        try:
                            recovered_plan=cue_planner.compile_plan(saved['aiReview'],saved['analysis'],order,
                                saved.get('secondsPerTrack',30),saved.get('mixStyle','quick'))
                            recovered_route=recovered_plan.get('tempoSchedule')
                        except (KeyError,TypeError,IndexError,AttributeError) as exc:
                            raise ValueError('Saved tempo plan is malformed.') from exc
                    self.plan([t.get('id') for t in order], saved.get('secondsPerTrack',30),
                              saved.get('excerptBars',16), saved.get('maxTempoShift',8),
                              saved.get('mixStyle','quick'),source='operator',tempo_targets=saved.get('tempoTargets'),_tempo_route=recovered_route,
                              quick_blend_seconds=saved.get('quickBlendSeconds'),
                              _archive_boundary=False)
                else:
                    # A conversation can finish a catalog search before choosing
                    # an order. Recover those results without inventing a set.
                    if saved.get('analysis') or saved.get('aiReview'):
                        raise ValueError('An empty order cannot carry a prepared mix plan.')
                    self.state.update(order=[],analysis=None,aiReview=None,executionPlan=None)
                self.state['setlist']=copy.deepcopy(recovered)
                # Preserve a paid, validated plan across local server repairs.
                # Restore evidence only after checking its checksum and local
                # receipts. Native cue readbacks must still pass Apply again.
                report=copy.deepcopy(saved.get('analysis'))
                review=copy.deepcopy(saved.get('aiReview'))
                if report is not None:
                    if (not isinstance(report,dict) or report.get('cueVersion')!=cue_planner.VERSION
                            or not isinstance(report.get('tracks'),list)
                            or any(not isinstance(t,dict) for t in report['tracks'])
                            or [t.get('id') for t in report['tracks']]!=[t['id'] for t in order]
                            or report.get('secondsBetweenEntries')!=self.state['secondsPerTrack']
                            or report.get('fingerprint')!=cue_planner.fingerprint(report['tracks'])):
                        raise ValueError('Saved analysis is stale or invalid. Prepare this set again.')
                    self.verify_analysis_receipts(report)
                    self.state['analysis']=report
                if review is not None:
                    if (not report or not isinstance(review,dict)
                            or review.get('analysisFingerprint')!=report['fingerprint']
                            or review.get('secondsBetweenEntries')!=self.state['secondsPerTrack']):
                        raise ValueError('Saved AI plan is stale. Prepare and plan this set again.')
                    checked=ai_mix.validate_plan({k:review.get(k) for k in ai_mix.PLAN_SCHEMA['properties']},report,self.state['secondsPerTrack'])
                    self.state['aiReview']={**review,**checked,'appliedToPlayback':False}
                self.state['executionPlan']=None
            except (ValueError, BridgeError):
                self.state = before
                raise
            self.archive_call('boundary')
            self.positions, self.folder = positions, catalog_folder
            if before.get('resumeBlocked') or saved.get('resumeBlocked'):
                # Cleanup uncertainty survives a restart or fresh-set restore;
                # it is evidence of native ownership, not replayable transport.
                pending=[source.get('cleanupPending') for source in (before,saved) if source.get('resumeBlocked')]
                self.state.update(resumeBlocked=True,cleanupPending=merge_cleanup_pending(*pending))
            self.crate.remember(candidates, source='restored-set')
            self._trim_candidates()
            self.availability.restore(saved.get('recordingAvailability',[]))
            for field in ('query','artistFilter','genreFilter','bpmMin','bpmMax'):
                if field in saved:
                    self.state[field] = copy.deepcopy(saved[field])
            self.update(phase='stopped' if order else 'catalog-ready', active=False, telemetry=None, index=-1,
                        message=('Saved catalog restored. The DJ can choose from these recordings.' if not order else
                                 'Saved AI plan restored. Apply it to verify native cues before starting.' if self.state.get('aiReview') else
                                 'Saved set restored. Prepare decks before the next run; audio was not started.'))
            self.event('Saved catalog and order restored. No engine commands were sent.', 'restored')
        return self.snapshot()

    def update(self, **values):
        # Metadata changes are infrequent. Telemetry updates and snapshots do
        # not touch SQLite or copy the growing archive.
        for field in ('candidates', 'order'):
            if field in values:
                self.crate.remember(values[field], source='session')
        if values.get('queuedUpdate'):
            self.crate.remember(values['queuedUpdate'].get('tracks', []), source='queue')
        with self.lock:
            self.state.update(values, updated=time.time())
            if 'candidates' in values:
                self._trim_candidates()
            observed=None
            if self.archive and set(values)&{'telemetry','phase','active','startedAt','analysis','queuedUpdate'}:
                try:
                    from hyphy_engine.run_archive import observation
                    observed=observation(self.state,time.time())
                except Exception:
                    self.archive.error='Playback observation could not be archived. Music control is unchanged.'
        if observed is not None:self.archive_call('observe',observed)

    def archive_call(self,method,*args):
        """Archival is observational; an archive failure cannot interrupt audio."""
        if self.archive:
            try:return getattr(self.archive,method)(*args)
            except Exception:
                self.archive.error='Playback observation could not be archived. Music control is unchanged.'

    def archive_verified_transition(self, evidence, owner, telemetry, pair, tracks, rolling):
        if not self.archive or evidence.get('verified') is not True:
            return
        sampled = {row.get('deck'): row for row in telemetry.get('decks', ())}
        recording_ids = evidence.get('from'), evidence.get('to')
        for deck, recording in zip(pair, recording_ids):
            readback = sampled.get(deck, {})
            if readback.get('id') != recording or readback.get('loaded') is not True:
                return
        if sampled[pair[1]].get('playing') is not True:
            return
        from hyphy_engine.curation_feedback import playback_feedback_scope
        from hyphy_engine.native_sources import exact_native_catalog_reference

        with self.lock:
            current = self.state
            if (owner != (current['id'], current.get('startedAt')) or not current['active']
                    or tuple(track['id'] for track in tracks) != recording_ids):
                return
            links = {}
            if rolling is not None and rolling.feedback_scope == playback_feedback_scope({
                    **current, 'catalogFolder': self.folder}):
                links = rolling.verified_references
            catalog = {}
            for track in tracks:
                if reference := exact_native_catalog_reference(track['id'], track.get('catalog')):
                    catalog[track['id']] = {'native': reference, 'public': links.get(track['id'])}
        proof = {'sessionId': owner[0], 'startedAt': owner[1], 'outgoingDeck': pair[0],
                 'incomingDeck': pair[1], 'outgoingPhaseClock': sampled[pair[0]].get('phaseClock'),
                 'incomingPhaseClock': sampled[pair[1]].get('phaseClock'), 'catalog': catalog}
        self.archive_call('transition', {**evidence, 'playbackEvidence': proof})

    def event(self, text, kind='info', **facts):
        with self.lock:
            self.state['events'].append({'at': time.time(), 'kind': kind, 'text': text, **facts})
            self.state['events'] = self.state['events'][-100:]

    def check(self):
        if self.cancel.is_set():
            raise Cancelled()

    @contextmanager
    def preparation_authority(self, authorize, *, failed_occupant=None, trace_first_successor=False,
                              first_successor_target=None, confirm_load=None, before_first_seek=None,
                              rolling_load_owner=None):
        """Fence provisional paused-deck writes on the current playback worker."""
        scope = self._preparation_authority
        previous = getattr(scope, 'authorize', None)
        previous_occupant = getattr(scope, 'failed_occupant', None)
        previous_trace = getattr(scope, 'trace_first_successor', False)
        previous_target = getattr(scope, 'first_successor_target', None)
        previous_confirmation = getattr(scope, 'confirm_load', None)
        previous_seek_guard = getattr(scope, 'before_first_seek', None)
        previous_rolling_owner = getattr(scope, 'rolling_load_owner', None)
        scope.authorize = authorize
        scope.failed_occupant = failed_occupant or previous_occupant
        scope.trace_first_successor = trace_first_successor or previous_trace
        scope.first_successor_target = first_successor_target or previous_target
        scope.confirm_load = confirm_load or previous_confirmation
        scope.before_first_seek = before_first_seek or previous_seek_guard
        scope.rolling_load_owner = rolling_load_owner or previous_rolling_owner
        try:
            authorize()
            yield
        finally:
            scope.authorize = previous
            scope.failed_occupant = previous_occupant
            scope.trace_first_successor = previous_trace
            scope.first_successor_target = previous_target
            scope.confirm_load = previous_confirmation
            scope.before_first_seek = previous_seek_guard
            scope.rolling_load_owner = previous_rolling_owner

    @contextmanager
    def first_successor_load_span(self, stage, deck):
        scope = self._preparation_authority
        trace = getattr(scope, 'trace_first_successor', False)
        timing = getattr(scope, 'foreground_timing', None)
        if not trace and timing is None:
            yield
            return
        began = time.monotonic()
        try:
            yield
        finally:
            elapsed = time.monotonic()-began
            if timing is not None and stage!='paused-cue-preparation':
                timing.load_spans[stage] = timing.load_spans.get(stage, 0) + elapsed
            if trace:
                logging.getLogger(__name__).warning('HYPHY_FIRST_SUCCESSOR_REARM %s deck=%d elapsed=%.3f',
                                                   stage, deck, elapsed)

    @contextmanager
    def observed_tempo_preparation(self, enabled):
        scope=self._preparation_authority
        previous=getattr(scope,'observed_tempo',False)
        scope.observed_tempo=enabled or previous
        try:
            yield
        finally:
            scope.observed_tempo=previous

    def sleep(self, seconds):
        if self.cancel.wait(seconds):
            raise Cancelled()

    def service_telemetry(self, client, *, refresh=False):
        """The active worker refreshes the display while holding the OSC lock."""
        with self.lock:
            if self.state['phase'] != 'playing' or self.state['index'] < 0:
                return
            telemetry = self.state.get('telemetry')
            if not refresh and telemetry and time.time() - telemetry['sampledAt'] < .4:
                return
        ramp = self.tempo_ramp
        loop_seconds = (getattr(self._preparation_authority, 'timed_preload_loop_seconds', None)
                        if ramp and ramp.row and not (ramp.running or ramp.done) else None)
        # A new timed ramp needs the playback authority from before native
        # reads. Ordinary telemetry and an existing ramp do not need a set copy.
        scope = self.snapshot() if loop_seconds is not None else None
        if scope is not None and (scope['phase'] != 'playing' or scope['index'] < 0):
            return
        try:
            reading=self.telemetry(client, preloading=True)
        except (BridgeError, OSError):
            return  # Real read failures still expire; never invent a live clock.
        if ramp and ramp is self.tempo_ramp and ramp.row:
            active=ramp.deck
            current=reading['decks'][active-1]
            incoming=reading['decks'][deck_rotation.following(active,self.decks)-1]
            if (current.get('playing') is False and current.get('id') == ramp.track['id']
                    and callable(getattr(client,'guarded_stream_switch',None))
                    and as_bool(self.read(client,'load_error',active))):
                # The playback worker owns the queue and the switch. Let it
                # handle a confirmed stream failure before evaluating tempo.
                return reading
            if scope is not None:
                self.start_timed_ramp(client,scope,reading,ramp,current,incoming,loop_seconds)
            else:
                try:self.update(tempoControl=ramp.tick(client,current,incoming))
                except tempo_planner.FlatTempoChanged:
                    # Background observation owns no transition window. Let
                    # the solo worker check the live pair against its window.
                    self.update(tempoControl={'status':'checking-drift','targetBpm':ramp.row['toBpm'],
                                              'observedBpm':current['bpm']})
        return reading

    def recover_solo_opening_tempo(self, client, ramp, reading, observed_at, *, require_revision=None,
                                   committed_successor=None, prepared_window=None):
        """Keep a verified neutral-pitch opener playing through a small native grid refinement."""
        from hyphy_engine.opening_playback import (
            OPENING_CONFIRM_CLOCK_SLACK_SECONDS, OPENING_CONFIRM_GRID_SLACK_BEATS,
            OPENING_SETTLEMENT_AGREEMENT_BPM, OPENING_SETTLEMENT_MAX_BPM,
            OPENING_SETTLEMENT_MAX_RATIO, require_solo_opening_route,
        )

        failure = tempo_planner.FlatTempoChanged
        deadline = getattr(client, 'native_deadline', None)
        subsequent = ramp.observed_flat
        if (not self.mixer or not ramp.done or ramp.running
                or subsequent and (not committed_successor or not prepared_window
                    or not ramp.opening_successor_committed or ramp.opening_refinements!=1)
                or ramp.deck != 1 or ramp.row['durationBeats'] or not callable(deadline)):
            raise failure()
        pair = (1, 2)
        track_id = ramp.track['id']
        target = ramp.row['toBpm']
        limit = (OPENING_FLUID_STEP_MAX_BPM if subsequent else
                 min(OPENING_SETTLEMENT_MAX_BPM, target * OPENING_SETTLEMENT_MAX_RATIO))
        cutoff = time.monotonic() + 1
        with self.lock:
            scope = self.timed_play_retry_scope(), self._transport_generation
            startup_id = (self.state.get('startup') or {}).get('id')

        def authorize():
            state = self.state
            startup = state.get('startup') or {}
            pending = state.get('queuedUpdate') or {}
            order_ids = [row['id'] for row in state['order']]
            expected_order = order_ids[:2] == [track_id,committed_successor] if committed_successor else order_ids == [track_id]
            if (time.monotonic() >= cutoff or self.tempo_ramp is not ramp
                    or (self.timed_play_retry_scope(),self._transport_generation) != scope
                    or not self.owns_timed_play_window(scope[0][0],pair)
                    or state['index'] != 0 or not startup_id or startup.get('id') != startup_id
                    or startup.get('status') != 'ready' or startup.get('deck') != 1
                    or startup.get('playingAt') != state.get('startedAt') or startup.get('openingId') != track_id
                    or not expected_order
                    or not (state.get('executionPlan') or {}).get('applied')
                    or dj_settings.lead(state) != 'all' or not state['setlist']['allowReorder']
                    or not state.get('rollingQueue') or state.get('resumeBlocked') or state.get('activeHandoff')
                    or state.get('tempoTargets') or pending.get('tempoTargets') or pending.get('mixTransitions')
                    or pending.get('cueChoices') or pending.get('source') == 'operator'
                    or (state.get('cadenceControl') or {}).get('status') == 'pending'):
                raise failure()
            if require_revision is not None:
                require_revision()

        def clocks(frame):
            outgoing, paused = copilot_commands.playing_pair({**self.state,'telemetry':frame})
            if (outgoing['deck'],paused['deck']) != pair or outgoing['id'] != track_id:
                raise failure()
            return (number(outgoing['beatPosition'],-10000,100000),
                    number(outgoing['position'],-3600,3600), number(outgoing['bpm'],40,300),
                    (paused.get('id'),paused.get('loaded')))

        def sample(roster):
            began = time.monotonic()
            frame = self.telemetry(client,clock_only=True)
            ended = time.monotonic()
            clock = clocks(frame)
            require_solo_opening_route(self,client,1,track_id,roster,frame)
            native = number(self.read(client,'original_bpm',1),40,300)
            if (abs(clock[2]-native) > OPENING_SETTLEMENT_AGREEMENT_BPM or abs(clock[2]-target) > limit
                    or abs(number(self.read(client,'pitch_slider',1),0,1)-.5) > .0001
                    or as_bool(self.read(client,'linked_pitch')) or as_bool(self.read(client,'loop_active',1))):
                raise failure()
            if subsequent and (abs(clock[2]/ramp.original_target-1) > OPENING_FLUID_TOTAL_MAX_RATIO
                               or not as_bool(self.read(client,'variable_beat_grid',1))):
                raise failure()
            return frame,clock,began,ended

        def continuous(previous, current, slack, skew):
            beats, elapsed = current[0]-previous[0], current[1]-previous[1]
            minimum = max(0,elapsed-skew)*min(previous[2],current[2])/60-OPENING_CONFIRM_GRID_SLACK_BEATS
            maximum = (elapsed+skew)*max(previous[2],current[2])/60+OPENING_CONFIRM_GRID_SLACK_BEATS
            return previous[3] == current[3] and 0 <= elapsed <= slack and minimum <= beats <= maximum

        try:
            with deadline(cutoff):
                with self.lock:
                    authorize()
                    trigger = clocks(reading)
                trigger_checked = time.monotonic()
                count = number(self.read(client,'deck_count'),2,4)
                if count not in (2,4):
                    raise failure()
                roster = range(1,int(count)+1)
                _,first,began,ended = sample(roster)
                self.sleep(.12)
                fresh,second,next_begin,next_end = sample(roster)
                if (not continuous(trigger,first,ended-observed_at+OPENING_CONFIRM_CLOCK_SLACK_SECONDS,
                                   ended-began+trigger_checked-observed_at)
                        or not continuous(first,second,next_end-began+OPENING_CONFIRM_CLOCK_SLACK_SECONDS,
                                          ended-began+next_end-next_begin)
                        or second[0] <= first[0] or second[1] <= first[1]
                        or abs(first[2]-second[2]) > OPENING_SETTLEMENT_AGREEMENT_BPM):
                    raise failure()
                with self.lock:
                    authorize()
                    current = fresh['decks'][0]
                    if abs(second[2]-target) > OPENING_SETTLEMENT_AGREEMENT_BPM:
                        physical = self.recording_preparation_runway(track_id,current)
                        if subsequent:
                            seconds_per_beat = 60/current['bpm']
                            exit_beats = prepared_window['mixAtBeat']-current['beatPosition']
                            blend_beats = prepared_window['endBeat']-current['beatPosition']
                            correction_runway = (exit_beats-copilot_commands.HANDOFF_LEAD_BEATS)*seconds_per_beat
                            if (correction_runway < OPENING_SUCCESSOR_CORRECTION_SECONDS
                                    or physical < blend_beats*seconds_per_beat):
                                raise failure()
                        elif min(physical,copilot_commands.continuation_runway(self.state['analysis'],current)) < 16:
                            raise failure()
                        ramp.accept_observed_flat(current)
                        ramp.opening_refinements += 1
                        self.update(tempoControl={'status':'complete','targetBpm':second[2],'plannedBpm':ramp.original_target,
                                                  'basis':'verified-solo-opening-tempo'})
                        self.event('The opening settled at its next verified native tempo.' if subsequent else
                                   'The opening settled at its verified native tempo. Preparing the next track.',
                                   'tempo',stage='solo-opening-tempo-settled',previousBpm=target,
                                   observedBpm=second[2],refinement=ramp.opening_refinements)
                    else:
                        self.update(tempoControl={'status':'complete','targetBpm':target})
                return fresh,next_begin
        except TimedRefillRevoked:
            raise
        except (BridgeError,OSError,ValueError) as exc:
            raise failure() from exc

    def realign_solo_opening_successor(self, client, ramp, reading, observed_at, successor, cue,
                                      prepared_cue, authorize, *, prepared_window=None):
        """Prove the opener and preserve the exact paused cue through a guarded pitch correction."""
        from hyphy_engine.opening_playback import OPENING_SETTLEMENT_AGREEMENT_BPM, require_solo_opening_route
        from hyphy_engine.virtualdj_playback import SuccessorPitchCleanupUnconfirmed

        failure = tempo_planner.FlatTempoChanged
        planned_cue = {'beat':cue['entryBeat'], 'position':cue['entrySeconds']}

        def pair(frame):
            return copilot_commands.playing_pair({**self.state,'order':[ramp.track,successor],'telemetry':frame})

        outgoing,cued = pair(reading)
        if (self.pair_decks!=(1,2) or (outgoing['deck'],cued['deck'])!=(1,2)
                or cue.get('replayVerified') is not True or cue.get('trackId') != successor['id']
                or not paused_cue_clock_matches(cued.get('beatPosition'),cued.get('position'),planned_cue,replay=True)
                or not paused_cue_clock_matches(cued.get('beatPosition'),cued.get('position'),prepared_cue)):
            raise PausedMetadataCueChanged('The paused cue changed during tempo verification. Your cue was kept.')
        count = number(self.read(client,'deck_count'),2,4)
        if count not in (2,4):
            raise failure()
        roster = range(1,int(count)+1)

        def require_paused_cue(frame):
            require_solo_opening_route(self,client,1,ramp.track['id'],roster,frame)
            beat = number(self.read(client,'beat_position',2),-10000,100000)
            position_ms = number(self.read(client,'position_ms',2),-3600000,3600000)
            if (not paused_cue_clock_matches(beat,position_ms/1000,prepared_cue)
                    or not as_bool(self.read(client,'loaded',2)) or as_bool(self.read(client,'playing',2))
                    or not self.matches_recording(client,successor,2)):
                raise PausedMetadataCueChanged('The paused cue changed during tempo verification. Your cue was kept.')
            return beat,position_ms

        with self.lock:
            authorize()
        require_paused_cue(reading)
        subsequent = ramp.observed_flat
        fresh,verified_at = self.recover_solo_opening_tempo(client,ramp,reading,observed_at,require_revision=authorize,
            committed_successor=successor['id'] if prepared_window else None,prepared_window=prepared_window)
        outgoing,cued = pair(fresh)
        pitch_after = None
        if abs(outgoing['bpm']-cued['bpm']) > .15:
            guarded_pitch = getattr(client,'guarded_successor_pitch',None)
            pitch = prepared_cue.get('pitch')
            prepared_bpm = prepared_cue.get('bpm')
            if not callable(guarded_pitch) or pitch is None or prepared_bpm is None:
                raise MixerControlChanged('The paused successor pitch guard is unavailable. No correction was sent.')
            if subsequent:
                beats_before_lead = prepared_window['mixAtBeat']-outgoing['beatPosition']-copilot_commands.HANDOFF_LEAD_BEATS
                pitch_cutoff = verified_at + beats_before_lead*60/outgoing['bpm'] - OPENING_SUCCESSOR_CORRECTION_SECONDS/2
            else:
                pitch_cutoff = verified_at + OPENING_SUCCESSOR_CORRECTION_SECONDS
            selections = (ramp.track['engine']['selection_id'],successor['engine']['selection_id'])

            def dispatch_ratio(ratio, original_bpm):
                nonlocal pitch_after
                with self.lock:
                    authorize()
                    beat,position_ms = require_paused_cue(fresh)
                    bpm = number(self.read(client,'bpm',2),40,300)
                    if (abs(bpm-prepared_bpm) > OPENING_SETTLEMENT_AGREEMENT_BPM
                            or abs(number(self.read(client,'pitch_slider',2),0,1)-pitch) > .000001):
                        raise MixerControlChanged('The paused successor tempo changed. Your pitch was kept.')
                    pitch_range = number(self.read(client,'pitch_range',2),.001,1)

                def dispatch(script):
                    with self.lock:
                        authorize()
                        if time.monotonic()>=pitch_cutoff:
                            raise failure()
                        self.send(client,script)

                try:
                    guarded_pitch(selections,int(count),beat=beat,position_ms=position_ms,bpm=bpm,pitch=pitch,
                                  original_bpm=original_bpm,ratio=ratio,cutoff=pitch_cutoff,dispatch=dispatch)
                except SuccessorPitchCleanupUnconfirmed:
                    self.remember_cleanup_failure('successor-pitch-guard',None)
                    raise
                pitch_after = .5+(ratio-1)/(2*pitch_range)

            self.match_tempo(client,successor,2,ramp.row['toBpm'],guarded_pitch=True,
                             dispatch_guarded_ratio=dispatch_ratio)
            fresh = self.telemetry(client,clock_only=True)
            outgoing,cued = pair(fresh)
        require_paused_cue(fresh)
        if (abs(outgoing['bpm']-ramp.row['toBpm']) > OPENING_SETTLEMENT_AGREEMENT_BPM
                or abs(outgoing['bpm']-cued['bpm']) > .15):
            raise failure()
        if pitch_after is not None:
            pitch = number(self.read(client,'pitch_slider',2),0,1)
            if abs(pitch-pitch_after) > .0001:
                raise MixerControlChanged('The paused successor pitch changed after correction. No handoff was sent.')
        with self.lock:
            authorize()
            if pitch_after is not None:
                prepared_cue.update(pitch=pitch,bpm=cued['bpm'])
        return fresh,outgoing,cued

    def recover_flat_tempo_handoff(self,client,ramp,reading,window,entry_interval,elapsed_loop_seconds):
        """Adopt one verified solo drift when the cued deck is already aligned."""
        snapshot=self.snapshot()
        plan=snapshot['executionPlan'] or {}
        index=snapshot['index']
        deadline=getattr(client,'native_deadline',None)
        failure=tempo_planner.FlatTempoChanged
        if (not self.mixer or not ramp.done or ramp.running or ramp.observed_flat
                or not callable(deadline) or index+1>=len(snapshot['order']) or not plan.get('applied')
                or snapshot.get('resumeBlocked') or snapshot.get('activeHandoff') or snapshot.get('tempoTargets')):
            raise failure()
        with self.lock:
            scope=self.timed_play_scope()
            retry_scope=self.timed_play_retry_scope()
            pair=self.pair_decks
            if not pair or (self.mixer.outgoing,self.mixer.incoming)!=pair:raise failure()
        cutoff=time.monotonic()+1

        def authorize():
            if (time.monotonic()>=cutoff or self.tempo_ramp is not ramp
                    or not self.owns_timed_play_window(scope,pair)
                    or self.timed_play_retry_scope()!=retry_scope
                    or self.state.get('resumeBlocked')
                    or (self.state.get('cadenceControl') or {}).get('status')=='pending'):
                raise failure()

        def verified_pair(reading):
            outgoing,cued=copilot_commands.playing_pair({**snapshot,'telemetry':reading})
            if (outgoing['deck'],cued['deck'])!=pair:raise failure()
            actual=number(outgoing['bpm'],40,300)
            incoming=number(cued['bpm'],40,300)
            if abs(actual-incoming)>.15 or abs(actual-ramp.row['toBpm'])>.75:raise failure()
            chosen=plan['selections'][index+1]
            if (abs(number(cued.get('beatPosition'),-10000,100000)-chosen['entryBeat'])>.2
                    or abs(number(cued.get('position'),0,1200)-chosen['entrySeconds'])>.2):
                raise failure()
            return outgoing,cued

        try:
            with deadline(cutoff):
                with self.lock:authorize()
                original,_=verified_pair(reading)
                if as_bool(self.read(client,'linked_pitch')):raise failure()
                self.mixer.validate_armed(client,check_stems=False)
                native_origins={deck:number(self.read(client,'original_bpm',deck),40,300) for deck in pair}
                self.sleep(.06)
                fresh=self.telemetry(client,clock_only=True)
                current,cued=verified_pair(fresh)
                if (as_bool(self.read(client,'linked_pitch')) or current['beatPosition']<=original['beatPosition']
                        or abs(current['bpm']-original['bpm'])>.10
                        or any(abs(deck['bpm']/native_origins[deck['deck']]-1)>ramp.row['maxPitchPercent']/100+1e-6
                               for deck in (current,cued))):
                    raise failure()
                goal=window['mixAtBeat']
                repaired=copilot_commands.retime(snapshot,current,window['fadeBeats'],
                    entry_interval=entry_interval,actual_entry=window,elapsed_loop_seconds=elapsed_loop_seconds,
                    minimum_exit_beat=goal,latest_beat=goal+min(16,current['bpm']*8/60),allow_bar_shift=True,
                    cadence_stage='tempo-realignment')
                with self.lock:
                    authorize()
                    before=ramp.row['toBpm']
                    ramp.accept_observed_flat(current)
                    self.update(tempoControl={'status':'complete','targetBpm':current['bpm'],'plannedBpm':before,
                                              'basis':'verified-flat-recovery'},
                                timing=dict(repaired),targetBeat=repaired['mixAtBeat'],
                                segmentBeats=repaired['segmentBeats'],fadeBeats=repaired['fadeBeats'])
                    self.event('Recovered the next verified handoff at the observed matched deck tempo.', 'timing',
                               previousBpm=before,observedBpm=current['bpm'],nextBeat=repaired['mixAtBeat'])
                return fresh,repaired
        except (BridgeError,OSError,ValueError) as exc:
            raise failure() from exc

    def confirm_fixed_playlist_flat_tempo(self, client, playlist, ramp, reading, observed_at, window, pair, tracks):
        """Confirm a transient BPM sample while retaining the fixed playlist's exact handoff."""
        failure = tempo_planner.FlatTempoChanged
        deadline = getattr(client, 'native_deadline', None)
        mixer = self.mixer
        row = ramp.row
        if (not callable(deadline) or not mixer or not row or ramp.running or not ramp.done or ramp.observed_flat
                or row['durationBeats'] or (mixer.outgoing,mixer.incoming) != pair):
            raise failure()
        active,incoming = pair
        target = row['toBpm']
        goal = window['mixAtBeat']
        with self.lock:
            scope = self.timed_play_scope()
            authority = self.timed_play_retry_scope(), self._transport_generation
            timing = copy.deepcopy(self.state.get('timing'))
            index = self.state['index']+1
            cue = tuple((self.state.get('executionPlan') or {}).get('selections', ())[index:index+1])
            if not cue or cue[0].get('trackId') != tracks[1]['id'] or cue[0].get('replayVerified') is not True:
                raise failure()
            cue = copy.deepcopy(cue)
        pair_state = {'index':0,'order':tracks}
        witness = {'beat':cue[0]['entryBeat'], 'position':cue[0]['entrySeconds']}
        evidence = {'plannedBpm':target}
        cutoff = time.monotonic()+.75
        reason = 'authority'

        def authorize():
            self.check()
            state = self.state
            plan = state.get('executionPlan') or {}
            if (time.monotonic() >= cutoff or self.tempo_ramp is not ramp or self.mixer is not mixer
                    or ramp.running or not ramp.done or ramp.row is not row or row['toBpm'] != target or mixer.ramps
                    or not mixer.armed or (mixer.outgoing,mixer.incoming) != pair
                    or (self.timed_play_retry_scope(),self._transport_generation) != authority
                    or not self.playlist_later_exit_allowed(playlist,scope,pair,tracks)
                    or state.get('activeHandoff') or state.get('tempoTargets')
                    or state.get('loopStrategy','none') != 'none' or not plan.get('applied')
                    or state.get('timing') != timing
                    or tuple(plan.get('selections', ())[index:index+1]) != cue
                    or (state.get('cadenceControl') or {}).get('status') == 'pending'):
                raise failure()

        def clocks(frame):
            out, paused = copilot_commands.playing_pair({**pair_state,'telemetry':frame})
            if ((out['deck'],paused['deck']) != pair or not paused_cue_clock_matches(
                    paused.get('beatPosition'),paused.get('position'),witness,replay=True)):
                raise failure()
            return out, paused

        def validate_route(cued, baseline=None):
            def read(field, deck=None, argument=None):
                return self.read(client,field,deck,argument)

            count = number(read('deck_count'),2,4)
            if (count != 4 or as_bool(read('automix')) or as_bool(read('linked_pitch'))
                    or not as_bool(read('internal_mixer')) or as_bool(read('mixer_bypassed')) or as_bool(read('eq_bypassed'))
                    or any(not self.matches_recording(client,track,deck) or not as_bool(read('loaded',deck))
                           or as_bool(read('load_error',deck))
                           or as_bool(read('loop_active',deck)) for deck,track in zip(pair,tracks,strict=True))
                    or not paused_cue_clock_matches(read('beat_position',incoming),
                        number(read('position_ms',incoming),-3_600_000,3_600_000)/1000,cued)):
                raise failure()
            pitch = tuple(number(read('pitch_slider',deck),0,1) for deck in pair)
            if (baseline and any(abs(a-b)>.000001 for a,b in zip(pitch,baseline))
                    or not self.timed_handoff_route_matches(read,active,incoming,deck_rotation.FOUR)):
                raise failure()
            mixer.validate_armed(client,check_stems=False)
            return pitch

        try:
            with self.lock:authorize()
            reason = 'pair-or-cue'
            trigger, paused = clocks(reading)
            evidence.update(triggerBpm=trigger['bpm'],triggerIncomingBpm=paused['bpm'])
            reason = 'tempo-outlier'
            if abs(trigger['bpm']-target) > .75 or abs(paused['bpm']-target) > .15:
                raise failure()
            reason = 'runway'
            cutoff = min(cutoff,observed_at+(goal-trigger['beatPosition']-copilot_commands.HANDOFF_LEAD_BEATS)*60/target)
            if time.monotonic() >= cutoff:
                raise failure()
            with deadline(cutoff):
                reason = 'native-route-or-controls'
                paused_witness = {'beat':paused['beatPosition'],'position':paused['position']}
                baseline = validate_route(paused_witness)
                for key in ('first','second'):
                    reason = 'authority'
                    with self.lock:authorize()
                    reason = 'pair-or-cue'
                    fresh = self.telemetry(client,clock_only=True)
                    current, cued = clocks(fresh)
                    if not paused_cue_clock_matches(cued['beatPosition'],cued['position'],paused_witness):
                        raise failure()
                    evidence[key+'Bpm'] = current['bpm']
                    evidence[key+'IncomingBpm'] = cued['bpm']
                    reason = 'tempo-unconfirmed'
                    if (abs(current['bpm']-target) > .15 or abs(current['bpm']-cued['bpm']) > .15
                            or abs(cued['bpm']-paused['bpm']) > .10):
                        raise failure()
                    reason = 'clock-unconfirmed'
                    if (current['beatPosition'] <= trigger['beatPosition'] or current['position'] <= trigger['position']
                            or abs((current['position']-trigger['position'])
                                   - (current['phaseClock']-trigger['phaseClock'])) > .20
                            or not self.continuous_band_clock(trigger,current)
                            or key == 'second' and abs(current['bpm']-trigger['bpm']) > .10):
                        raise failure()
                    trigger = current
                    if key == 'first':
                        self.sleep(.06)
                reason = 'authority'
                with self.lock:authorize()
                reason = 'native-route-or-controls'
                validate_route(paused_witness,baseline)
                reason = 'runway'
                runway = self.later_exit_physical_runway(client,pair,current)
                reason = 'clock-unconfirmed'
                last_clock = time.monotonic()
                last_beat = number(self.read(client,'beat_position',active),-10000,100000)
                last_clock = (last_clock+time.monotonic())/2
                last_position = number(self.read(client,'position_ms',active),-3_600_000,3_600_000)/1000
                if (not self.continuous_band_clock(current,{'beatPosition':last_beat,'phaseClock':last_clock})
                        or abs((last_position-current['position'])-(last_clock-current['phaseClock'])) > .20):
                    raise failure()
                reason = 'runway'
                if (last_beat+copilot_commands.HANDOFF_LEAD_BEATS >= goal
                        or runway < (window['endBeat']-last_beat)*60/current['bpm']):
                    raise failure()
                reason = 'authority'
                with self.lock:
                    authorize()
                    self.event('Fresh deck readings confirmed the planned playlist tempo. The next slot was kept.',
                               'tempo',stage='fixed-playlist-flat-tempo-check',outcome='transient',**evidence)
        except (BridgeError,OSError,ValueError) as exc:
            with self.lock:
                if self.fixed_playlist is playlist and playlist.owns(self.state):
                    self.event('Playlist tempo could not be reconfirmed. The next slot was kept.',
                               'tempo',stage='fixed-playlist-flat-tempo-check',outcome='held',reason=reason,**evidence)
            raise failure() from exc

    def restore_fixed_playlist_paused_arm(self, client, playlist, authority, pair, tracks, recipe, cue, armed_deck):
        """Revert only verified writes to the unstarted playlist channel after a tempo hold."""
        from hyphy_engine.virtualdj_playback import PausedMixerRestoreUnconfirmed

        mixer = self.mixer
        if mixer is not None:
            mixer.preserve_paused_arm_on_stop = True
        outgoing,incoming = pair
        native_restore = getattr(client,'guarded_paused_mixer_restore',None)
        deadline = getattr(client,'native_deadline',None)
        cutoff = time.monotonic()+1.25
        dispatched = False
        stage = 'guard-unavailable'
        baseline = None

        def authorized():
            self.check()
            return (time.monotonic()<cutoff and self.mixer is mixer and mixer.recipe is recipe
                    and (mixer.outgoing,mixer.incoming)==pair and mixer.arm_readback is not None
                    and not (mixer.ramps or mixer.done or self.state.get('activeHandoff') or self.state.get('tempoTargets'))
                    and not (self.handoff and (self.handoff.dispatched or self.handoff.ramps or self.handoff.loop))
                    and (self.timed_play_retry_scope(),self._transport_generation)==authority
                    and self.playlist_later_exit_allowed(playlist,authority[0][0],pair,tracks))

        def dispatch(script):
            nonlocal stage,dispatched
            with self.lock:
                if not authorized():
                    stage = 'authority-changed'
                    raise BridgeError('Playlist mixer cleanup lost playback ownership.')
                dispatched = True
                self.send(client,script)

        def observe_cue():
            def read(field, deck=None, argument=None):
                return self.read(client,field,deck,argument)

            if (read('deck_count')!=4 or as_bool(read('automix'))
                    or not all(self.matches_recording(client,track,deck) for track,deck in zip(tracks,pair,strict=True))
                    or not self.timed_handoff_route_matches(read,outgoing,incoming,deck_rotation.FOUR)):
                raise BridgeError('The silent incoming recording or booth route changed.')
            beat = number(read('beat_position',incoming),-10_000,100_000)
            elapsed = number(read('position_ms',incoming),-3_600_000,3_600_000)
            if not paused_cue_clock_matches(beat,elapsed/1000,armed_witness):
                raise BridgeError('The incoming cue changed after mixer preparation.')
            return {'beat':beat,'positionMs':elapsed}

        try:
            if not mixer or not callable(deadline) or not callable(native_restore):
                raise BridgeError('The native mixer restore is unavailable.')
            stage = 'authority-changed'
            with self.lock:
                if not authorized():
                    raise BridgeError('Playlist mixer cleanup lost playback ownership.')
            stage = 'route-or-cue-changed'
            if (armed_deck.get('id')!=tracks[1]['id'] or armed_deck.get('playing') is not False
                    or cue.get('replayVerified') is not True or cue.get('trackId')!=tracks[1]['id']
                    or not paused_cue_clock_matches(armed_deck.get('beatPosition'),armed_deck.get('position'),
                        {'beat':cue['entryBeat'],'position':cue['entrySeconds']},replay=True)):
                raise BridgeError('The paused cue could not be corroborated before mixer cleanup.')
            armed_witness = {'beat':armed_deck['beatPosition'],'position':armed_deck['position']}
            with deadline(cutoff):
                current_cue = observe_cue()
                stage = 'controls-changed'
                changes = mixer.unstarted_arm_readback(client,recipe)
                if not changes:
                    raise BridgeError('The incoming mixer controls no longer match the prepared values.')
                baseline = dict(mixer.arm_readback[0])
                expected = dict(mixer.armed[incoming])
                restore = {name:baseline[name] for name in changes}
                stage = 'native-guard-refused'
                if not native_restore(pair,tuple(track['id'] for track in tracks),cue=current_cue,
                                      observed=expected,restore=restore,cutoff=cutoff,dispatch=dispatch):
                    dispatched = False  # The adapter only returns False before the native command is sent.
                    raise BridgeError('The native guard did not authorize the mixer restore.')
                stage = 'restore-unconfirmed'
                observed = mixer.read(client,incoming)
                after_cue = observe_cue()
                if (any(abs(observed[name]-value)>.001 for name,value in {**expected,**restore}.items())
                        or not paused_cue_clock_matches(after_cue['beat'],after_cue['positionMs']/1000,
                            {'beat':current_cue['beat'],'position':current_cue['positionMs']/1000})
                        or time.monotonic()>=cutoff):
                    raise BridgeError('The restored incoming controls or paused cue could not be confirmed.')
            with self.lock:
                if authorized():
                    mixer.arm_readback = None
                    message = f'Deck {deck_rotation.letter(incoming)}’s paused mixer settings were restored.'
                    self.event(message,'tempo',stage='fixed-playlist-paused-mixer-cleanup',outcome='restored',
                               deck=incoming,controls=sorted(restore))
                    return message
                raise BridgeError('The playlist changed during mixer cleanup.')
        except (BridgeError,OSError,ValueError) as exc:
            unconfirmed = dispatched or isinstance(exc,PausedMixerRestoreUnconfirmed)
            if unconfirmed and stage=='native-guard-refused':stage = 'native-command-unconfirmed'
            letter = deck_rotation.letter(incoming)
            message = (f'Deck {letter} mixer restoration is unconfirmed. Inspect its settings before starting another set.'
                       if unconfirmed else f'Deck {letter} mixer settings were kept. Check its paused channel before restarting.')
            with self.lock:
                if self.fixed_playlist is playlist and playlist.owns(self.state):
                    if unconfirmed:
                        sources = [{'pausedMixerArm':{'deck':incoming,'controls':baseline}}]
                        if self.state.get('resumeBlocked'):
                            sources.append(self.state.get('cleanupPending'))
                        self.update(resumeBlocked=True,cleanupPending=merge_cleanup_pending(*sources))
                    self.event(message,'tempo',stage='fixed-playlist-paused-mixer-cleanup',
                               outcome='unconfirmed' if unconfirmed else 'held',reason=stage,deck=incoming)
            return message

    @contextmanager
    def timed_preload_ramp(self, client, elapsed_loop_seconds):
        scope=self._preparation_authority
        previous=getattr(scope,'timed_preload_loop_seconds',None)
        scope.timed_preload_loop_seconds=elapsed_loop_seconds
        try:
            # After the previous fade completes the audible deck is near its
            # first solo bar. Give it one short opportunity before the next load.
            ramp=self.tempo_ramp
            deadline=time.monotonic()+2.5
            while ramp and ramp.row and not (ramp.running or ramp.done):
                reading=self.service_telemetry(client,refresh=True)
                beat=(reading['decks'][ramp.deck-1].get('beatPosition') if reading else None)
                if beat is None or beat < ramp.entry+ramp.row['startOffsetBeats']-4:
                    break
                remaining=deadline-time.monotonic()
                if ramp.running or remaining<=0:
                    break
                self.sleep(min(.12,remaining))
            yield
        finally:
            scope.timed_preload_loop_seconds=previous

    def start_timed_ramp(self, client, snapshot, reading, ramp, current, incoming, elapsed_loop_seconds, window=None):
        index=snapshot['index']
        plan=snapshot.get('executionPlan') or {}
        cadence=snapshot.get('entryCadence')
        cadence_anchor=snapshot.get('entryCadenceAnchor', 0)
        active=ramp.deck
        start=ramp.entry+ramp.row['startOffsetBeats']
        expected=snapshot['order'][index:index+2]
        route=plan.get('tempoSchedule') or []
        if (not cadence or not plan.get('applied') or len(expected)!=2 or not snapshot['active']
                or len(route)<=index or route[index]!=ramp.row
                or current.get('id')!=ramp.track['id'] or current.get('playing') is not True
                or expected[0]['id']!=current['id']
                or any(row.get('playing') is not False for n,row in enumerate(reading['decks'],1) if n!=active)
                or abs(reading['crossfader']-deck_rotation.crossfader_end(active))>.02
                or current['beatPosition']<start):
            return
        epoch=dj_settings.selection_epoch(snapshot)
        expected_ids=[row['id'] for row in expected]
        fade_beats=plan['transitions'][index]['fadeBeats']
        options={'entry_interval':cue_planner.cadence_interval(cadence,index,cadence_anchor),
                 'elapsed_loop_seconds':elapsed_loop_seconds,'cadence_stage':'tempo-ramp'}
        selected_window=None

        def fit_exit(beat):
            bar=tempo_planner.ramp_start_bar(start,beat)
            finish=max(beat,bar)+ramp.row['durationBeats']+ramp.row['settleBeats']
            if bar!=start:
                finish+=tempo_planner.LATE_START_TOLERANCE_BEATS
            if finish<=window['mixAtBeat']:
                return window
            return copilot_commands.retime(snapshot,{**current,'beatPosition':beat},fade_beats,actual_entry=window,
                minimum_exit_beat=finish,latest_beat=window['mixAtBeat']+tempo_planner.MAX_LATE_EXIT_SHIFT_BEATS,**options)

        def authorize():
            nonlocal selected_window
            try:
                self.check()
            except Cancelled:
                ramp.running=False
                raise
            state=self.state
            control=state['copilot']
            if (self.tempo_ramp is not ramp or state['id']!=snapshot['id'] or state['startedAt']!=snapshot['startedAt']
                    or not state['active'] or state['phase']!='playing' or state['index']!=index
                    or state.get('entryCadence')!=cadence
                    or state.get('entryCadenceAnchor',0)!=cadence_anchor
                    or state.get('entryCadenceRevision')!=snapshot.get('entryCadenceRevision')
                    or [row['id'] for row in state['order'][index:index+2]]!=expected_ids
                    or (state.get('executionPlan') or {}).get('id')!=plan.get('id')
                    or dj_settings.selection_epoch(state)!=epoch or control['mode']=='off' or control['held']
                    or (control.get('command') or {}).get('status')=='pending'):
                raise TimedRampStartDeferred('Tempo ramp deferred because playback authority changed.')
            if ramp.running:
                # Native pitch queries take time. Recheck the full window
                # after them and before committing the ramp to the engine.
                try:
                    beat=self.timed_ramp_solo_beat(client,ramp)
                    selected_window=fit_exit(beat)
                    if beat<ramp.start or beat<tempo_planner.ramp_start_bar(start,beat):
                        raise TimedRampStartDeferred('Tempo ramp deferred because the native clock moved.')
                except (BridgeError,OSError,ValueError,Cancelled):
                    ramp.running=False
                    raise
                ramp.start=beat

        try:
            with self.lock:
                authorize()
            window=window or copilot_commands.retime(snapshot,current,fade_beats,**options)
            selected_window=fit_exit(current['beatPosition'])
            with self.preparation_authority(authorize):
                self.update(tempoControl=ramp.tick(client,current,incoming,handoff_beat=selected_window['mixAtBeat']))
            if ramp.running and selected_window['mixAtBeat']>window['mixAtBeat']:
                with self.lock:
                    ramp.reserved_owner=(snapshot['id'],snapshot['startedAt'])
                    ramp.reserved_exit=selected_window['mixAtBeat']
                self.event('Reserved a later verified exit to fit the full tempo ramp and settle window.', 'tempo',
                           trackId=current['id'], rampStartBeat=ramp.start, reservedExitBeat=ramp.reserved_exit)
                return selected_window
        except TimedRampStartDeferred:
            # An authorization failure happens before the write; only an
            # uncertain transport error keeps ownership for native cleanup.
            ramp.running=False
        except tempo_planner.RampWindowMissed as exc:
            raise RollingContinuationHeld(f'{exc} The current track keeps playing.') from exc
        except copilot_commands.NoVerifiedHandoff as exc:
            raise RollingContinuationHeld(str(exc)) from exc

    def timed_ramp_solo_beat(self, client, ramp):
        """One bounded fresh read group at the actual ramp dispatch boundary."""
        deadline=time.monotonic()+.45
        active=ramp.deck

        def observe(field, deck=None):
            if time.monotonic()>=deadline:
                raise TimedRampStartDeferred('Tempo ramp deferred because the solo readback expired.')
            value=self.read(client,field,deck)
            if time.monotonic()>=deadline:
                raise TimedRampStartDeferred('Tempo ramp deferred because the solo readback expired.')
            return value

        deck_count=number(observe('deck_count'),0,99)
        crossfader=number(observe('crossfader'),0,1)
        if (deck_count not in (2,4) or max(self.decks)>deck_count
                or abs(crossfader-deck_rotation.crossfader_end(active))>.02
                or observe('selection_id',active)!=ramp.track['engine']['selection_id']
                or not as_bool(observe('playing',active))
                or any(as_bool(observe('playing',deck))
                       for deck in range(1,int(deck_count)+1) if deck!=active)):
            raise TimedRampStartDeferred('Tempo ramp deferred because the native solo deck changed.')
        return number(observe('beat_position',active),-10000,100000)

    @contextmanager
    def observe_preload_stream_loss(self, client, pair, tracks, plan, index):
        """Let an owned, already measured successor finish sooner after a positive fault."""
        scoped = self._preparation_authority
        previous = getattr(scoped,'preload_stream_loss',None)
        previous_confirmed = getattr(scoped,'preload_stream_confirmed',False)
        previous_guard = getattr(scoped,'preload_stream_guard',None)
        previous_authorize = getattr(scoped,'authorize',None)
        with self.lock:
            scope = self.timed_play_retry_scope(),self._transport_generation
        outgoing,incoming = pair
        failed,successor = tracks
        ids = (failed['id'],successor['id'])
        cue = plan['selections'][index]
        attempted = False

        def authorize():
            self.check()
            if previous_authorize is not None:
                previous_authorize()
            state = self.state
            current_plan = state.get('executionPlan') or {}
            if ((self.timed_play_retry_scope(),self._transport_generation) != scope
                    or scope[0][0][3] != ids or not self.owns_timed_play_window(scope[0][0],pair)
                    or not current_plan.get('applied') or current_plan.get('id')!=plan['id']
                    or not state.get('rollingQueue') or state.get('activeHandoff') or state.get('resumeBlocked')
                    or dj_settings.lead(state) != 'all' or not state['setlist']['allowReorder']):
                raise MixerControlChanged('The stream recovery lost playback ownership.')

        def physical_witness(cutoff, *, expected_count=None):
            deadline = getattr(client,'native_deadline',None)
            with deadline(cutoff) if callable(deadline) else nullcontext():
                if not as_bool(self.read(client,'load_error',outgoing)):
                    return None
                expected = deck_rotation.crossfader_end(outgoing)
                count = number(self.read(client,'deck_count'),2,4)
                if (count not in (2,4) or max(pair)>count or (expected_count is not None and count!=expected_count)
                        or as_bool(self.read(client,'automix'))
                        or abs(number(self.read(client,'crossfader'),0,1)-expected)>.001
                        or not all(as_bool(self.read(client,'crossfader_side',deck,deck_rotation.side(deck))) for deck in pair)
                        or any(as_bool(self.read(client,'playing',deck)) for deck in range(1,int(count)+1))
                        or not all(self.matches_recording(client,row,deck) for row,deck in zip(tracks,pair))
                        or not as_bool(self.read(client,'loaded',incoming))
                        or as_bool(self.read(client,'load_error',incoming))
                        or time.monotonic()>=cutoff):
                    return None
                return count

        with ExitStack() as authority:
            def observed(reading):
                nonlocal attempted
                if attempted or not reading:
                    return False
                decks = {row['deck']:row for row in reading['decks']}
                source,paused = decks.get(outgoing,{}),decks.get(incoming,{})
                if (source.get('id') != ids[0] or source.get('playing') is not False
                        or paused.get('id') != ids[1] or paused.get('playing') is not False
                        or paused.get('loaded') is not True or not callable(getattr(client,'guarded_stream_switch',None))):
                    return False
                attempted = True
                cutoff = time.monotonic()+STREAM_PRELOAD_PROBE_SECONDS
                try:
                    count = physical_witness(cutoff)
                    if count is None:
                        return False
                    with self.lock:
                        authorize()
                        if time.monotonic()>=cutoff:
                            return False
                        state = self.state
                        report = state.get('analysis') or {}
                        source_report = next((row for row in report.get('tracks',()) if row['id']==ids[1]),{})
                        proof = next((row for row in source_report.get('cueCandidates',()) if row['id']==cue['id']),{})
                        if (cue.get('trackId') != ids[1] or cue.get('replayVerified') is not True
                                or proof.get('replayVerified') is not True
                                or any(proof.get(field)!=cue.get(field) for field in (
                                    'entryBeat','entrySeconds','recordingDuration','seekCalibration'))):
                            return False
                        authority.enter_context(self.preparation_authority(authorize))
                        scoped.preload_stream_confirmed = True

                        def require_physical():
                            self.check_cue_authority()
                            if physical_witness(time.monotonic()+STREAM_PRELOAD_PROBE_SECONDS,
                                                expected_count=count) is None:
                                raise MixerControlChanged('The native decks or route changed during stream recovery.')

                        scoped.preload_stream_guard = require_physical
                except (BridgeError,OSError,ValueError):
                    return False
                return True

            scoped.preload_stream_loss = observed
            try:
                yield
            finally:
                scoped.preload_stream_loss = previous
                scoped.preload_stream_confirmed = previous_confirmed
                scoped.preload_stream_guard = previous_guard

    def wait_observed(self, client, seconds, *, interruption=None):
        with self.lock:
            playing = self.state['phase'] == 'playing'
        if not playing:
            return self.sleep(seconds)
        deadline = time.monotonic() + seconds
        while True:
            self.check()
            reading = self.service_telemetry(client)
            if interruption is not None and interruption(reading):
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self.sleep(min(.4, remaining))

    def q(self, client, script, kind=None):
        self.check()
        return client.read(script) if isinstance(script, Reading) else client.query(script, kind)

    def send(self, client, script):
        def dispatch():
            self.check()
            return client.execute(*script) if isinstance(script, tuple) else client.send(script)

        authorize = getattr(self._preparation_authority, 'authorize', None)
        stream_guard = getattr(self._preparation_authority, 'preload_stream_guard', None)
        if stream_guard is not None:
            stream_guard()
        observed_tempo=(getattr(self.tempo_ramp,'observed_flat',False) is True
                        or getattr(self._preparation_authority,'observed_tempo',False))
        if authorize is None and not observed_tempo:
            return dispatch()
        with self.lock:
            if observed_tempo and self.state.get('resumeBlocked'):
                raise BridgeError('Recovered tempo automation is held for native cleanup. No command was sent.')
            if authorize is not None:authorize()
            return dispatch()

    def read(self, client, field, deck=None, argument=None):
        return read_playback(client, Reading(field, deck, argument), query=self.q)

    def execute(self, client, *actions):
        return execute_playback(client, *actions, send=self.send)

    def connect(self, *, timeout, budget_seconds=None):
        if self.playback is not None:
            return self.playback.connect(timeout=timeout, budget_seconds=budget_seconds)
        from hyphy_engine.virtualdj_playback import VirtualDJPlayback

        options = {'client_factory': self.factory} if self.factory is not None else {}
        return VirtualDJPlayback(self.port, **options).connect(timeout=timeout, budget_seconds=budget_seconds)

    @property
    def backend_name(self):
        return self.playback.name if self.playback is not None else 'VirtualDJ'

    def _launch(self, fn, phase, wait_for_control=False, *, on_read_exit=None):
        with self.lock:
            if self.state['active']:
                raise ValueError("A session operation is already running.")
            if phase!='stopping' and playback_requests.solo_opening_held(self.state):
                raise ValueError(playback_requests.native_start_block(self.state))
            acquired=self.control_lock.acquire(blocking=False)
            if not acquired and not (wait_for_control or self.observing):
                raise ValueError(f"{self.backend_name} is busy. Wait for its current command to finish.")
            self._transport_generation += 1
            self._first_successor_decode = None
            self.cancel.clear()
            self.stop_audio = False
            self._voice_stop = None
            self._voice_stop_confirmation = None
            self.state.pop('voiceStop', None)
            self.state.update(active=True, phase=phase, lastError=None)
            self.worker = threading.Thread(target=self._work if acquired else self._wait_for_control, args=(fn,),
                                           kwargs={'on_read_exit':on_read_exit} if on_read_exit is not None else {},
                                           daemon=True)
            self.worker.start()

    def _wait_for_control(self, fn, *, on_read_exit=None):
        # Reserve the single worker before waiting for a read-only observation.
        # Wait outside the state lock so its telemetry update can finish. This
        # is one dispatch, never a retry of an uncertain engine command.
        if not self.control_lock.acquire(timeout=3):
            message=(f'Stop could not acquire {self.backend_name}. Pause the decks in {self.backend_name}.' if self.stop_audio else
                     f'{self.backend_name} readings did not finish. No command was sent.')
            with self.lock:
                self.update(active=False,phase='error',message=message,lastError=message)
                if on_read_exit is not None:on_read_exit()
                if (self.state['copilot'].get('command') or {}).get('status')=='pending':
                    self._copilot_result('failed',message)
            return
        if on_read_exit is None:self._work(fn)
        else:self._work(fn,on_read_exit=on_read_exit)

    def remember_cleanup_failure(self, kind, owner):
        """Retain bounded owned ramps and exact analysis-deck cleanup evidence."""
        names=[];analysis=[];loops=[]
        if kind in ('mixer','handoff'):
            ramps=getattr(owner,'ramps',None)
            if isinstance(ramps,dict):
                names=[f'{deck}:hyphy_engine_{name}' for name,deck in ramps.items()]
        elif kind=='tempo' and isinstance(getattr(owner,'NAME',None),str):
            names=[f'{owner.deck}:{owner.NAME}']
        elif kind=='loop' and getattr(owner, 'loop', None):
            loops = [copy.deepcopy(owner.loop)]
        elif kind=='background':
            describe=getattr(owner,'cleanup_descriptors',None)
            if callable(describe):analysis=describe()
        with self.lock:
            opening_pause_scratch = kind=='stalled-opener-guard'
            successor_pitch_scratch = kind=='successor-pitch-guard'
            solo_opening = kind=='solo-opening'
            sources=[{'ramps':names,'analysis':analysis,'loops':loops,'openingPauseScratch':opening_pause_scratch,
                      'successorPitchScratch':successor_pitch_scratch,'soloOpening':solo_opening,
                      'unknown':not (names or analysis or loops or opening_pause_scratch
                                     or successor_pitch_scratch or solo_opening)}]
            if self.state.get('resumeBlocked'):sources.insert(0,self.state.get('cleanupPending'))
            self.state.update(resumeBlocked=True,cleanupPending=merge_cleanup_pending(*sources))

    def retry_paused_cleanup(self, client, *, fresh_set_decks=None):
        """Retry retained automation only, without Load, Play or Mix."""
        snapshot=self.snapshot()
        if not snapshot.get('resumeBlocked'):return
        pending=merge_cleanup_pending(snapshot.get('cleanupPending'))
        if pending.get('analysis') and not self.native_analysis:
            raise BridgeError('Spare-deck cleanup belongs to the original playback adapter.')
        names=pending.get('ramps') or []
        allowed={'hyphy_engine_'+name for name in ('in_level','out_low','out_mid','out_vocal','out_instru',
                 'in_low','in_mid','in_vocal','in_instru','in_high','out_high','crossfade')}|{tempo_planner.TempoRamp.NAME}
        stops=[]
        for descriptor in names:
            deck,separator,name=descriptor.partition(':')
            if not separator:  # Old checkpoints only retained the ramp name.
                name=deck
            if name not in allowed or (separator and deck not in ('1','2','3','4')):
                return  # Recovered data can never supply an arbitrary engine verb.
            stops.append(Action('cancel_ramp', int(deck) if separator else None, (name,)))
        if stops and fresh_set_decks is None:execute_playback(client, *stops)
        remaining=[];errors=[]
        opening_pause_scratch = pending.get('openingPauseScratch',False)
        if opening_pause_scratch:
            clear = getattr(client,'clear_stalled_opening_scratch',None)
            try:
                if not callable(clear):
                    raise BridgeError('The stalled opening guard belongs to the original playback adapter.')
                clear()
                opening_pause_scratch = False
            except (BridgeError,OSError) as exc:
                errors.append(str(exc))
        successor_pitch_scratch = pending.get('successorPitchScratch',False)
        if successor_pitch_scratch:
            clear = getattr(client,'clear_successor_pitch_scratch',None)

            def all_paused(count):
                return count in (2,4) and all(not as_bool(read_playback(client, Reading('playing', deck)))
                                               for deck in range(1,int(count)+1))

            try:
                if fresh_set_decks is not None:
                    raise BridgeError('Stop explicitly to verify the retained pitch guard before restarting.')
                if not callable(clear):
                    raise BridgeError('The successor pitch guard belongs to the original playback adapter.')
                count = number(read_playback(client, Reading('deck_count')),2,4)
                if not all_paused(count):
                    raise BridgeError('All physical decks must be paused before clearing the retained pitch guard.')
                clear()
                if number(read_playback(client, Reading('deck_count')),2,4)!=count or not all_paused(count):
                    raise BridgeError('The physical decks changed during pitch guard cleanup. Stop again to verify.')
                successor_pitch_scratch = False
            except (BridgeError,OSError,ValueError) as exc:
                errors.append(str(exc))
        paused_mixer_arm = pending.get('pausedMixerArm')
        if paused_mixer_arm:
            try:
                if fresh_set_decks is not None:
                    raise BridgeError('Stop explicitly to verify the retained playlist mixer guard.')
                self.verify_paused_mixer_cleanup(client,paused_mixer_arm)
                paused_mixer_arm = None
            except (BridgeError,OSError,ValueError) as exc:
                errors.append(str(exc))
        for descriptor in pending.get('analysis',[]):
            try:
                if fresh_set_decks is None:cleanup_analysis_deck(client,descriptor)
                else:cleanup_analysis_deck(client,descriptor,verify_only=True)
            except (BridgeError,OSError,ValueError) as exc:
                descriptor['error']=str(exc)[:300];remaining.append(descriptor);errors.append(str(exc))
        retained_loops = []
        for descriptor in pending.get('loops', []):
            try:
                if fresh_set_decks is None:
                    handoff = NativeHandoff(self.q, self.send, self.sleep)
                    handoff.loop = descriptor
                    handoff.release_loop(client)
                elif as_bool(read_playback(client, Reading('loop_active',descriptor['deck']))):
                    raise BridgeError('A retained loop is still active. Stop explicitly before restarting.')
            except (BridgeError, OSError, ValueError) as exc:
                retained_loops.append(descriptor)
                errors.append(str(exc))
        unknown=bool(pending.get('unknown'))
        result={'ramps':names if fresh_set_decks is not None else [],'unknown':unknown}
        if remaining:result['analysis']=remaining
        if retained_loops:result['loops']=retained_loops
        if opening_pause_scratch:result['openingPauseScratch']=True
        if successor_pitch_scratch:result['successorPitchScratch']=True
        if pending.get('soloOpening'):result['soloOpening']=True
        if paused_mixer_arm:result['pausedMixerArm']=paused_mixer_arm
        # A final read timeout must retain the updated restoration stage, so a
        # later explicit Stop can verify success without overwriting controls.
        self.update(resumeBlocked=True,cleanupPending=pending)
        if any(as_bool(read_playback(client, Reading('playing', deck))) for deck in (fresh_set_decks or self.decks)):
            result['unknown']=True
            self.update(resumeBlocked=True,cleanupPending=result)
            raise BridgeError('A deck started during automation cleanup; recovery remains blocked.')
        blocked=unknown or bool(remaining or retained_loops or result['ramps'] or opening_pause_scratch
                                or successor_pitch_scratch or result.get('soloOpening') or paused_mixer_arm)
        self.update(resumeBlocked=blocked,cleanupPending=result if blocked else None)
        if errors:raise BridgeError('Native automation cleanup remains unconfirmed: '+'; '.join(errors))

    def verify_paused_mixer_cleanup(self, client, arm):
        """Explicit Stop may revoke the guard and verify controls without changing them."""
        revoke = getattr(client,'clear_paused_mixer_restore_scratch',None)
        deadline = getattr(client,'native_deadline',None)
        if not callable(revoke) or not callable(deadline):
            raise BridgeError('The retained playlist mixer guard belongs to the original playback adapter.')

        def require_paused():
            if (read_playback(client,Reading('deck_count'))!=4
                    or any(as_bool(read_playback(client,Reading('playing',deck))) for deck in deck_rotation.FOUR)):
                raise BridgeError('Pause all four decks before verifying playlist mixer cleanup.')

        with deadline(time.monotonic()+1.25):
            require_paused()
            revoke()
            for name,expected in arm['controls'].items():
                actual = number(read_playback(client,Reading('control',arm['deck'],name)),0,1)
                if abs(actual-expected)>.001:
                    raise BridgeError(f"Deck {deck_rotation.letter(arm['deck'])} mixer controls still differ from their captured values.")
            require_paused()

    def timed_play_scope(self):
        state = self.state
        index = state['index']
        return (timed_catalog_scope(state,self.folder),index,(state.get('executionPlan') or {}).get('id'),
                tuple(row['id'] for row in state['order'][index:index+2]),state.get('entryCadenceRevision'))

    def timed_play_retry_scope(self):
        state = self.state
        command = state['copilot'].get('command') or {}
        cadence = state.get('cadenceControl') or {}
        return (self.timed_play_scope(), state['copilot']['mode'], command.get('id'), command.get('status'),
                cadence.get('id'), cadence.get('status'), tuple(state.get('entryCadence') or ()),
                state.get('entryCadenceAnchor'))

    def owns_timed_play_window(self, scope, pair):
        control = self.state['copilot']
        return (not self.cancel.is_set() and self.state['active'] and self.state['phase']=='playing'
                and self.timed_play_scope()==scope and self.pair_decks==pair
                and control['mode']!='off' and not control['held']
                and (control.get('command') or {}).get('status')!='pending')

    def recover_interrupted_stream(self, client, pair, tracks, scope):
        """Cut to the prepared successor after a positive native stream failure."""
        switch = getattr(client, 'guarded_stream_switch', None)
        outgoing, incoming = pair
        failed, successor = tracks
        if not callable(switch) or not as_bool(self.read(client, 'load_error', outgoing)):
            return False
        ids = failed['id'], successor['id']

        def authorize():
            self.check()
            if (not self.owns_timed_play_window(scope[0], pair)
                    or scope[0][3] != ids
                    or self._transport_generation != scope[1] or self.state.get('resumeBlocked')):
                raise MixerControlChanged('The stream recovery lost playback ownership.')

        def dispatch(script):
            with self.lock:
                authorize()
                self.send(client, script)

        with self.lock:
            authorize()
            deck_count = int(number(self.read(client, 'deck_count'), 2, 4))
            if deck_count not in (2, 4) or max(pair) > deck_count:
                raise BridgeError('The physical decks changed during stream recovery.')
            if (any(as_bool(self.read(client, 'playing', deck)) for deck in range(1, deck_count + 1))
                    or not as_bool(self.read(client, 'load_error', outgoing))
                    or any(not self.matches_recording(client, track, deck) for deck, track in zip(pair, tracks))
                    or abs(number(self.read(client, 'crossfader'), 0, 1)-deck_rotation.crossfader_end(outgoing))>.001):
                raise MixerControlChanged('The paused stream and successor could not be verified for recovery.')
            if as_bool(self.read(client, 'load_error', incoming)):
                raise NativeStreamRejected('The paused replacement reports a streamed-track error.',
                                           failed_occupant=(incoming,successor['engine']['selection_id']))
            self.availability.require_track(successor)
            reason = f"{failed['title']} lost its stream. Starting the next prepared track."
            self.availability.record(failed['id'], 'native-stream-rejected', reason)
            self.event(reason, 'stream-recovery', trackId=failed['id'], nextId=successor['id'])
            if self.mixer:
                self.mixer.cancel_ramps(client)
                self.mixer.reset_paused(client, incoming)
            if self.tempo_ramp:
                self.tempo_ramp.cancel(client)
            entry = number(self.read(client, 'position_ms', incoming), -3_600_000, 3_600_000)
            switch(pair, ids, deck_count, dispatch=dispatch)

        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            self.sleep(.08)
            with self.lock:
                authorize()
                loaded = as_bool(self.read(client,'loaded',incoming))
                if loaded and not self.matches_recording(client, successor, incoming):
                    raise MixerControlChanged('The recovery deck changed after Play.')
                if as_bool(self.read(client, 'load_error', incoming)):
                    if as_bool(self.read(client, 'playing', incoming)):
                        raise BridgeError('The failed replacement still reports Play. No further Play was sent.')
                    raise NativeStreamRejected('The prepared replacement also reported a streamed-track error.',
                        failed_occupant=(incoming,successor['engine']['selection_id'] if loaded else None))
                if not loaded:
                    raise MixerControlChanged('The recovery deck changed after Play.')
                if (as_bool(self.read(client, 'playing', incoming))
                        and number(self.read(client, 'position_ms', incoming), -3_600_000, 3_600_000) > entry + 15):
                    switch(pair, ids, deck_count, promote=True, dispatch=dispatch)
                    if abs(number(self.read(client,'crossfader'), 0, 1)-deck_rotation.crossfader_end(incoming))>.001:
                        raise BridgeError('The stream recovery crossfader endpoint was not confirmed.')
                    self.event(f"Playback recovered · {successor['title']}", 'stream-recovered',
                               trackId=successor['id'], failedTrackId=failed['id'])
                    return True
        raise BridgeError('The replacement deck did not advance. Play was not repeated.')

    def recover_short_overlap(self, client, pair, tracks, scope):
        """Restore the still-playing source after a confirmed paused incoming error."""
        handoff, mixer = self.handoff, self.mixer
        stage = handoff.short_fade
        restore_overlap = getattr(client,'guarded_overlap_restore',None)
        if (not callable(restore_overlap) or not stage or stage['phase'] != 'overlap'
                or handoff.short_fade_final_attempted or handoff.play_confirmed_at is None
                or handoff.loop or mixer.lead_mode != 'frequency-eq'
                or (mixer.outgoing,mixer.incoming) != pair):
            return False
        outgoing, incoming = pair
        failed = tracks[1]
        bands = {'eq_low_freq':('out_low',0), 'eq_mid_freq':('out_mid',0), 'eq_high_freq':('out_high',.2)}
        original = mixer.armed[outgoing]
        dispatched = False

        def authorize():
            self.check()
            state = self.state
            control = state['copilot']
            if (not state['active'] or state['phase'] != 'mixing' or state.get('resumeBlocked')
                    or not state.get('rollingQueue') or control['mode'] != 'leading' or control['held']
                    or not state['setlist']['allowReorder'] or (control.get('command') or {}).get('status') == 'pending'
                    or (self.timed_play_retry_scope(),self._transport_generation) != scope
                    or self.pair_decks != pair or self.handoff is not handoff or self.mixer is not mixer):
                raise MixerControlChanged('Overlap recovery lost playback ownership.')

        def dispatch(script):
            nonlocal dispatched
            with self.lock:
                authorize()
                dispatched = True
                self.send(client,script)

        def healthy_pair(count):
            return (self.matches_recording(client,tracks[0],outgoing)
                    and self.matches_recording(client,failed,incoming)
                    and as_bool(self.read(client,'playing',outgoing))
                    and not as_bool(self.read(client,'load_error',outgoing))
                    and as_bool(self.read(client,'load_error',incoming))
                    and not any(as_bool(self.read(client,'playing',deck))
                                for deck in range(1,count+1) if deck != outgoing))

        bound = getattr(client,'native_deadline',None)
        try:
            with self.lock:
                authorize()
            cutoff = time.monotonic()+1.2
            with bound(cutoff) if callable(bound) else nullcontext():
                count = self.read(client,'deck_count')
                if (not isinstance(count,(int,float)) or count not in (2,4) or max(pair) > count
                        or not healthy_pair(int(count))
                        or abs(number(self.read(client,'crossfader'),0,1)-stage['hold'])>.001):
                    return False
                actual = mixer.read(client,outgoing)
                if (actual['level'] < .1 or any(
                        abs(value-original[name])>.001 and (name not in bands or bands[name][0] not in mixer.ramps
                            or abs(value-bands[name][1])>.001) for name,value in actual.items())):
                    return False
                observed = {name:actual[name] for name in (*bands,'level')}
                changes = {name:original[name] for name in bands if abs(actual[name]-original[name])>.001}
                beat = number(self.read(client,'beat_position',outgoing),-10000,100000)
                if time.monotonic() >= cutoff:
                    return False
                restore_overlap(pair,tuple(track['id'] for track in tracks),int(count),hold=stage['hold'],
                    observed=observed,restore=changes,ramps=tuple((*handoff.ramps.items(),*mixer.ramps.items())),
                    dispatch=dispatch)
                if (not healthy_pair(int(count))
                        or abs(number(self.read(client,'crossfader'),0,1)-deck_rotation.crossfader_end(outgoing))>.001
                        or any(abs(value-original[name])>.001 for name,value in mixer.read(client,outgoing).items())
                        or number(self.read(client,'beat_position',outgoing),-10000,100000) <= beat
                        or number(self.read(client,'signal_level',outgoing),0,1)<.01):
                    raise MixerControlChanged('The outgoing overlap audio could not be confirmed after recovery.')
        except (BridgeError,OSError,ValueError):
            if dispatched:
                raise
            return False
        with self.lock:
            authorize()
            handoff.ramps.clear()
            mixer.ramps.clear()
            mixer.resume_controls[outgoing] = original
            self.update(phase='playing',activeHandoff=None,transitionControl=None,copilotTargets=None)
            self.availability.record(failed['id'],'native-stream-rejected','Incoming stream rejected during a short overlap.')
            self.event(f"{failed['title']} lost its stream. Continuing {tracks[0]['title']}.",
                       'stream-recovered',trackId=tracks[0]['id'],failedTrackId=failed['id'],basis='short-overlap-rollback')
        return True

    def observe_expired_mixer_arm(self, client, expired):
        """Read the exact missed handoff's silent channel without changing it."""
        mixer = self.mixer
        deadline = getattr(client,'native_deadline',None)
        if mixer is None or expired.handoff.dispatched or not callable(deadline):
            return None
        outgoing,incoming = mixer.outgoing,mixer.incoming
        if not deck_rotation.pair(outgoing,incoming,self.decks):
            return None

        pair = (outgoing,incoming)
        with self.lock:
            if not self.owns_timed_play_window(expired.scope,pair):
                return None

        def same_silent_pair():
            return (self.matches_recording(client,expired.tracks[0],outgoing)
                    and self.matches_recording(client,expired.tracks[1],incoming)
                    and all(as_bool(self.read(client,'crossfader_side',deck,deck_rotation.side(deck)))
                            for deck in pair)
                    and as_bool(self.read(client,'playing',outgoing))
                    and not any(as_bool(self.read(client,'playing',deck)) for deck in expired.decks if deck!=outgoing)
                    and abs(number(self.read(client,'crossfader'),0,1)-deck_rotation.crossfader_end(outgoing))<=.02)

        cutoff = time.monotonic()+2
        try:
            with deadline(cutoff):
                if not same_silent_pair():
                    return None
                # Mixer controls are read serially. Timestamp the start of the
                # sample and verify the same silent pair on both sides of it.
                sampled_at = time.time()
                sampled_mono = time.monotonic()
                controls = mixer.unstarted_arm_readback(client,expired.recipe)
                if not controls or time.monotonic()>=cutoff or not same_silent_pair() or time.monotonic()>=cutoff:
                    return None
        except (Cancelled,BridgeError,OSError,ValueError):
            return None  # No diagnosis without a fresh, exact native readback.
        with self.lock:
            if self.owns_timed_play_window(expired.scope,pair):
                return sampled_mono,pair,{'deck':incoming,'controls':controls,'sampledAt':sampled_at}

    def _voice_stop_scope(self):
        state = self.state
        started = state.get('startedAt')
        opening = state.get('startup') or {}
        startup_id = opening.get('id')
        valid_opening = (isinstance(startup_id, str) and re.fullmatch(r'[0-9a-f]{32}', startup_id)
                         and opening.get('playingAt') == started and not state.get('startRequestId'))
        return {'sessionId': state['id'], 'startedAt': started,
                'startupId': startup_id if valid_opening else None}

    def _voice_stop_recording(self, client, recordings, before=None):
        """Read optional evidence without extending or blocking the normal Stop budget."""
        try:
            deadline = getattr(client, 'native_deadline', None)
            if not callable(deadline):
                return None
            cutoff = time.monotonic() + VOICE_STOP_EVIDENCE_SECONDS
            with deadline(cutoff):
                expected_playing = before is None
                for deck in (before['deck'],) if before else self.decks:
                    playing = Reading('playing', deck)
                    loaded = Reading('recording_id', deck)
                    if as_bool(read_playback(client, playing)) != expected_playing:
                        if before:
                            return _VOICE_STOP_PLAYBACK_CHANGED
                        continue
                    recording = read_playback(client, loaded)
                    if (not isinstance(recording, str) or recording not in recordings
                            or (before and recording != before['recordingId'])):
                        continue
                    if as_bool(read_playback(client, playing)) != expected_playing:
                        if before:
                            return _VOICE_STOP_PLAYBACK_CHANGED
                        continue
                    if read_playback(client, loaded) != recording:
                        continue
                    if before:
                        if any(as_bool(read_playback(client, Reading('playing', other))) for other in self.decks):
                            return _VOICE_STOP_PLAYBACK_CHANGED
                    elif not as_bool(read_playback(client, playing)):
                        continue
                    if time.monotonic() < cutoff:
                        return {'deck': deck, 'recordingId': recording, 'sampledAt': time.time()}
        except Exception:
            # Adapter extensions may not implement these optional reads. Their
            # failure must never prevent the existing Pause or Stop confirmation.
            return None
        return None

    def _work(self, fn, *, on_read_exit=None):
        client = None
        cleanup_failed = False
        expired_window = None
        try:
            with self.connect(timeout=.45) as client:
                try:
                    fn(client)
                except TimedHandoffWindowExpired as exc:
                    expired_window = exc
                    raise
                finally:
                    if self.tempo_ramp:
                        try:self.tempo_ramp.cancel(client)
                        except (BridgeError,OSError):
                            cleanup_failed=True
                            self.remember_cleanup_failure('tempo',self.tempo_ramp)
                            self.event(f'Tempo cancellation unconfirmed. Inspect {self.backend_name}.','error')
                    if self.handoff:
                        try:self.handoff.cancel_ramps(client)
                        except (BridgeError,OSError):
                            cleanup_failed=True
                            self.remember_cleanup_failure('handoff',self.handoff)
                            self.event('Native crossfade cancellation unconfirmed; inspect the mixer.','error')
                        try:self.handoff.release_loop(client)
                        except (BridgeError,OSError,ValueError):
                            cleanup_failed=True
                            self.remember_cleanup_failure('loop',self.handoff)
                            self.event('Loop cleanup unconfirmed. Inspect the deck.','error')
                    if self.mixer:
                        try:
                            self.mixer.cancel_ramps(client)
                        except (BridgeError, OSError):
                            cleanup_failed=True
                            self.remember_cleanup_failure('mixer',self.mixer)
                            self.event('Native EQ ramp cancellation unconfirmed; inspect the mixer.', 'error')
                    if expired_window is not None and not cleanup_failed:
                        expired_window.mixer_arm = self.observe_expired_mixer_arm(client,expired_window)
                    # Stop audible automation before potentially slow decoder
                    # effect restoration on the isolated preparation decks.
                    if self.background_job:
                        self.analysis_cache.update(self.background_job.cache)
                        try:self.background_job.close(client)
                        except (BridgeError,OSError,ValueError) as exc:
                            cleanup_failed=True
                            self.remember_cleanup_failure('background',self.background_job)
                            self.event('Analysis deck cleanup unconfirmed: '+str(exc),'analysis')
                        self.update(backgroundAnalysis={**self.background_job.snapshot(),'status':'paused'})
                        self.background_job=None
        except Cancelled:
            with self.lock:
                if playback_requests.solo_play_unverified(self.state):
                    self.stop_audio=False
                    self.state['startup']['status']='playback-unconfirmed'
                    self.remember_cleanup_failure('solo-opening',None)
                    self.state['copilot'].update(mode='off',held=False)
                    message='Opening verification was interrupted after Play. Check VirtualDJ; no additional Pause was sent.'
                    self.state.update(phase='takeover',message=message,lastError=None)
                    scoped=self.state.get('scopedStop')
                    if scoped and scoped.get('status')=='pending':
                        scoped['status']='unconfirmed'
                    self.event(message,'opening',status='held')
                else:
                    self.update(phase='stopped' if self.stop_audio else 'takeover',
                                message='Stopping the set.' if self.stop_audio else
                                'You have control. EQ automation stopped at its current values; an active crossfade may finish.')
                    self.event('Operator stopped the set.' if self.stop_audio else 'Operator took control.', 'takeover')
        except MixerControlChanged as exc:
            if cleanup_failed:
                message=(str(exc)+' Automation cancellation is unconfirmed. Inspect the mixer before resuming.'
                         if isinstance(exc,(ShortEQControlUnverified,ShortEQEndpointUnverified)) else
                         'Mixer controls changed and automation cancellation is unconfirmed. Inspect the mixer before resuming.')
                self.update(phase='error',message=message,lastError=message)
                self.event(message,'error')
            else:
                if isinstance(exc,(BandReleaseInputUnverified,ShortEQControlUnverified,ShortEQEndpointUnverified,ShortEQInputUnverified,
                                   PausedMetadataCueChanged)):
                    message = str(exc)+' Automatic mixing is paused.'
                elif str(exc).startswith('Deck tempos moved'):
                    message = 'Deck tempos changed. Automatic mixing is paused; the current track keeps playing.'
                else:
                    message = 'Mixer controls changed. You have control; the current track keeps playing.'
                with self.lock:
                    state=self.state['copilot']
                    state.update(mode='off',held=False,selectionEpoch=state.get('selectionEpoch',0)+1)
                    self.state.update(phase='takeover',message=message,lastError=None)
                self.event(message,'takeover',reason=str(exc))
        except SoloOpeningUnconfirmed as exc:
            message=str(exc)+' No command was repeated.'
            with self.lock:
                self.state['copilot'].update(mode='off',held=False)
                self.state.update(phase='takeover',message=message,lastError=None)
            self.event(message,'opening',status='held',reason=str(exc.__cause__))
        except OpeningHandoffHeld as exc:
            message=('The opening is playing. The next handoff is on hold. '+str(exc)
                     if not cleanup_failed else 'The opening was confirmed playing. Check the preparation deck before mixing.')
            with self.lock:
                self.state['copilot'].update(mode='off',held=False)
                self.state.update(phase='takeover',message=message,lastError=None)
            self.event(message,'analysis',reason=str(exc))
        except RollingContinuationHeld as exc:
            message = (str(exc) if not cleanup_failed else
                       'The rolling handoff is held and native cleanup is unconfirmed. Inspect the mixer.')
            with self.lock:
                arm = None
                if isinstance(exc,TimedHandoffWindowExpired) and exc.mixer_arm and not cleanup_failed:
                    sampled_mono,pair,readback = exc.mixer_arm
                    if (time.monotonic()-sampled_mono <= MIXER_ARM_DIAGNOSTIC_MAX_AGE
                            and self.owns_timed_play_window(exc.scope,pair)):
                        arm = readback
                        readings = {name:values['observed'] for name,values in arm['controls'].items()}
                        message += (f" Deck {deck_rotation.letter(arm['deck'])} was paused with its prepared mixer settings "
                                    f"({mixer_control_readback(readings)}).")
                control = self.state['copilot']
                control.update(mode='off', held=False, selectionEpoch=control.get('selectionEpoch', 0)+1)
                if self.state.get('rollingQueue'):
                    self.state['rollingQueue']={'status': 'held', 'reason': 'verified-exit'}
                self.state.update(phase='error' if cleanup_failed else 'takeover',
                                  message=message, lastError=message if cleanup_failed else None)
                self.event(message, 'queue', reason='verified-exit', **({'mixerArm':arm} if arm else {}))
        except (BridgeError, OSError, ValueError) as exc:
            self.update(phase='error', message=str(exc), lastError=str(exc))
            with self.lock:
                if (self.state.get('startup') or {}).get('status') in ('loading','starting','analyzing'):
                    self.state['startup']['status']='blocked'
            self.event(str(exc), 'error')
        except Exception:
            logging.getLogger(__name__).exception('Unexpected set worker error')
            self.update(phase='error', message=f'Session stopped after an internal error. Inspect {self.backend_name} before restarting.',
                        lastError=f'Session stopped after an internal error. Inspect {self.backend_name} before restarting.')
            self.event('Internal session error; commands were not replayed.', 'error')
        finally:
            voice_pause = None
            # A lost connection never justifies replaying Start/Load/Mix. An
            # explicit Stop sends the idempotent pause command once, separately.
            if self.stop_audio and not (playback_requests.solo_play_unverified(self.state)
                                        or playback_requests.solo_opening_held(self.state)):
                try:
                    stopped_crossfader=None
                    cleanup_error = None
                    with self.connect(timeout=.5, budget_seconds=3) as stop:
                        with self.lock:
                            candidate = self._voice_stop if self.state['phase'] == 'stopped' else None
                        before = self._voice_stop_recording(stop, candidate['recordings']) if candidate else None
                        # Every deck the set plays through, wherever the rotation stood.
                        with self.lock:
                            if not self.stop_audio:
                                raise Cancelled()
                            execute_playback(stop, *(Action('pause', deck) for deck in self.decks))
                            dispatched_at = time.time() if before else None
                        paused = not any(as_bool(read_playback(stop, Reading('playing', deck))) for deck in self.decks)
                        if paused:
                            retained_mixer_arm = (self.state.get('cleanupPending') or {}).get('pausedMixerArm')
                            try:
                                self.retry_paused_cleanup(stop)
                            except (BridgeError, OSError) as exc:
                                cleanup_error = str(exc)
                                paused = not any(as_bool(read_playback(stop, Reading('playing', deck)))
                                                 for deck in self.decks)
                        if paused:
                            if self.handoff:
                                try:stopped_crossfader=number(read_playback(stop, Reading('crossfader')),0,1)
                                except (BridgeError,OSError):pass
                        # Pausing after a terminal pre-Play miss does not
                        # establish ownership of the current mixer controls.
                        if (paused and self.mixer and expired_window is None and not retained_mixer_arm
                                and getattr(self.mixer,'preserve_paused_arm_on_stop',False) is not True):
                            for deck,controls in self.mixer.baselines.items():
                                execute_playback(stop, *(Action('set_control', deck, (name, v)) for name, v in controls.items()))
                        if paused:
                            paused = not any(as_bool(read_playback(stop, Reading('playing', deck)))
                                             for deck in self.decks)
                        if paused and before:
                            after = self._voice_stop_recording(stop, candidate['recordings'], before)
                            if after is _VOICE_STOP_PLAYBACK_CHANGED:
                                paused = False
                            elif after:
                                voice_pause = (candidate, before, dispatched_at, after['sampledAt'])
                    if cleanup_error:
                        self.event(cleanup_error, 'analysis')
                    self.update(message=(f'Both decks are paused. Native cleanup remains unconfirmed; inspect {self.backend_name}.'
                                         if cleanup_error or self.snapshot().get('resumeBlocked') else 'Set stopped. Both decks are paused.') if paused else
                                f'Stop sent; paused state is unconfirmed. Check {self.backend_name}.')
                    with self.lock:
                        telemetry = self.state.get('telemetry')
                        if telemetry and paused:
                            for deck in telemetry['decks']:
                                deck['playing'] = False
                            if stopped_crossfader is not None:
                                telemetry['crossfader']=stopped_crossfader
                            if self.handoff is None or stopped_crossfader is not None:
                                telemetry['sampledAt']=time.time()
                        if paused:
                            self.state.update(activeHandoff=None,transitionControl=None)
                            scoped = self.state.get('scopedStop')
                            if scoped is not None and scoped.get('status')=='pending':
                                scoped.update(status='paused',confirmedAt=time.time(),decks=list(self.decks))
                except Cancelled:
                    self.update(phase='takeover', message='You have control. No pause was sent.')
                except (BridgeError, OSError):
                    self.update(message=f'Stop could not be confirmed. Pause the decks in {self.backend_name}.')
            if on_read_exit is not None:on_read_exit()
            terminal=self.snapshot()
            if ((on_read_exit is None or self.stop_audio) and terminal['phase'] in ('stopped','error')
                    and terminal.get('startedAt')):
                # Stop may be repeated after completion to verify paused decks
                # or retry owned cleanup. That does not extend a finished set.
                if not (self.stop_audio and terminal.get('endedAt') is not None):
                    self.update(endedAt=time.time())
            with self.lock:
                if voice_pause:
                    candidate, before, dispatched_at, confirmed_at = voice_pause
                    ended = self.state.get('endedAt')
                    if (candidate is self._voice_stop and self.stop_audio and self.state['phase'] == 'stopped'
                            and candidate['scope'] == self._voice_stop_scope() and ended is not None
                            and candidate['requestedAt'] <= before['sampledAt'] <= dispatched_at <= confirmed_at <= ended
                            and dispatched_at - before['sampledAt'] <= VOICE_STOP_EVIDENCE_SECONDS):
                        self.state['voiceStop'] = {
                            **candidate['scope'], 'source': 'voice', 'status': 'paused',
                            'requestIdDigest': candidate['requestIdDigest'], 'requestedAt': candidate['requestedAt'],
                            'beforePause': before, 'dispatchedAt': dispatched_at, 'confirmedAt': confirmed_at,
                            'endedAt': ended, 'pausedDecks': list(self.decks),
                        }
                        self._voice_stop_confirmation = (candidate['requestIdDigest'],
                                                         self._transport_generation, self._voice_stop_clock())
                self._voice_stop = None
                self._finish_cadence('cancelled', 'The set ended before the cadence took effect.')
                self.state['copilot']['held'] = False
                command=self.state['copilot'].get('command') or {}
                if command.get('status') == 'pending':
                    if command.get('action') == 'off' and self.state['phase'] == 'takeover' and not cleanup_failed:
                        self._copilot_result('confirmed', 'Copilot is off. The decks are yours.')
                    else:
                        self._copilot_result('unconfirmed', 'Scheduling ended before the control was confirmed. Inspect the mixer; no retry was sent.')
                self.update(active=False,copilotTargets=None)
            if self.catalog_job and not self.catalog_job.done:
                if getattr(self.catalog_job, 'provisional_opening', False):
                    self.catalog_job.done = True
                    self.catalog_job.publish('error', 'The pending artist correction was interrupted.')
                else:
                    self.catalog_job.finish('Crate search paused with the session. Recordings already found were kept.')
            self.mixer = None
            self.handoff = None
            self.tempo_ramp = None
            self.control_lock.release()

    def stop_voice(self, message_id):
        """Request normal Stop and keep proof only for an owned live opening."""
        if not isinstance(message_id, str) or not 1 <= len(message_id) <= 100:
            raise ValueError('A message ID is required.')
        digest = sha256(message_id.encode('utf-8', errors='surrogatepass')).hexdigest()
        with self.lock:
            scope = self._voice_stop_scope()
            generation = self._transport_generation
        request = self._voice_stop_request
        previous = getattr(request, 'intent', None)
        request.intent = (digest, scope, generation)
        try:
            return self.stop(pause=True)
        finally:
            request.intent = previous

    def voice_stop_progress(self):
        """Copy the worker outcome and its monotonic authority for the local actor."""
        with self.lock:
            state = self.state
            return {**{key: copy.deepcopy(state.get(key)) for key in (
                'id', 'startedAt', 'startup', 'startRequestId', 'active', 'phase', 'endedAt', 'voiceStop')},
                'transportGeneration': self._transport_generation,
                'admission': self._voice_stop_admission, 'confirmation': self._voice_stop_confirmation}

    def stop(self, pause=True, *, expected=_UNSCOPED_STOP):
        with self.lock:
            state = self.state
            if expected is not _UNSCOPED_STOP:
                if self._voice_stop is not None and self.cancel.is_set():
                    raise ValueError('A spoken Stop is already pending for this run.')
                if (not pause or not isinstance(expected, dict) or set(expected) not in (
                        {'sessionId','startedAt'}, {'sessionId','startedAt','startRequestId'})):
                    raise ValueError('Stop needs the exact active rehearsal owner. No control was sent.')
                started, request_id = expected['startedAt'], expected.get('startRequestId')
                exact_started = (type(started) in (int, float) and math.isfinite(started) and started > 0
                                 and started == state.get('startedAt') and state['phase'] in ('playing','mixing'))
                exact_request = (isinstance(request_id, str) and re.fullmatch(r'[0-9a-f]{32}', request_id)
                                 and request_id == state.get('startRequestId'))
                pending_start = (started is None and state.get('startedAt') is None
                                 and state['phase'] == 'loading' and exact_request)
                if (not state['active'] or expected['sessionId'] != state['id']
                        or state['phase'] not in ('loading','playing','mixing')
                        or ('startRequestId' in expected and not exact_request)
                        or not (exact_started or pending_start)):
                    raise ValueError('The rehearsal owner changed before Stop. No control was sent.')
                state['scopedStop'] = {**expected,'status':'pending'}
            elif not pause or not self.state['active'] or not self.cancel.is_set():
                self.state.pop('scopedStop',None)
            if pause and playback_requests.solo_play_unverified(state):
                self.stop_audio=False
                self.cancel.set()
                state['message']='Checking the interrupted opening before changing any deck.'
                return self.snapshot()
            if pause and playback_requests.solo_opening_held(state) and state['active']:
                return self.snapshot()  # A hold check never escalates to an all-deck Pause.
            voice = (getattr(self._voice_stop_request, 'intent', None)
                     if pause and expected is _UNSCOPED_STOP else None)
            previous_generation = self._transport_generation
            if voice and voice[2] != previous_generation:
                voice = None
            if (voice and state['active'] and not self.cancel.is_set()
                    and state['phase'] in ('playing', 'mixing') and state.get('endedAt') is None):
                digest, expected_scope, _ = voice
                scope = self._voice_stop_scope()
                index = state['index']
                if scope == expected_scope and scope['startedAt'] and scope['startupId'] and index >= 0:
                    self._voice_stop = {'scope': scope, 'requestedAt': time.time(), 'requestIdDigest': digest,
                                        'recordings': {track['id'] for track in state['order'][index:index + 2]}}
            self._finish_cadence('cancelled', 'Playback control changed before the cadence took effect.')
            self.state['copilot']['held'] = False
            if not pause:
                self._transport_generation += 1
                self._voice_stop = None
                self._voice_stop_confirmation = None
                if self.state['copilot']['mode']!='off':
                    self.state['copilot']['selectionEpoch']=self.state['copilot'].get('selectionEpoch',0)+1
                self.state['copilot']['mode'] = 'off'
            command = self.state['copilot'].get('command') or {}
            if command.get('status') == 'pending' and command.get('action') not in ('off', 'on', 'mix'):
                self._copilot_result('cancelled', 'The pending control was cancelled by the operator.')
            if not self.state['active']:
                if not pause:
                    self.state.update(phase='takeover', message='You have control. Individual deck transport is available; audio is unchanged.', updated=time.time())
                    return self.snapshot()
                if playback_requests.solo_opening_held(state):
                    self._launch(self.verify_held_solo_opening, 'stopping', wait_for_control=True)
                    self.state['message'] = 'Checking whether every physical deck is paused…'
                    return self.snapshot()
                def stop_idle(client):
                    self.stop_audio = True
                    raise Cancelled()
                self._launch(stop_idle, 'stopping', wait_for_control=True)
            self.stop_audio = pause
            self.cancel.set()
            if voice:
                self._voice_stop_admission = (voice[0], previous_generation, self._transport_generation,
                                              self._voice_stop_clock())
            self.state['message'] = 'Stopping…' if pause else 'Handing control back…'
        return self.snapshot()

    def verify_held_solo_opening(self, client):
        """Release a solo Play hold only after Stop proves every physical deck paused."""
        try:
            count=number(self.read(client,'deck_count'),2,4)
            snapshot=self.snapshot()
            cleanup=merge_cleanup_pending(snapshot.get('cleanupPending'))

            def paused():
                return (count in (2,4) and self.read(client,'deck_count')==count
                        and self.read(client,'automix') in (False,0)
                        and all(self.read(client,'playing',deck) in (False,0) for deck in range(1,int(count)+1)))

            clear=getattr(client,'clear_service_opening_scratch',None)
            if not paused() or not callable(clear):
                raise BridgeError('The physical decks or opening guard could not be verified.')
            clear()
            if cleanup.get('openingPauseScratch'):
                clear_stalled=getattr(client,'clear_stalled_opening_scratch',None)
                if not callable(clear_stalled) or not paused():
                    raise BridgeError('The paused opening guard could not be verified.')
                clear_stalled()
            frame=self.telemetry(client)
            if any(row.get('playing') is not False for row in frame['decks']) or not paused():
                raise BridgeError('The physical decks changed during the Stop check.')
            with self.lock:
                self.check()
                pending=merge_cleanup_pending(self.state['cleanupPending'])
                if self.solo_opening_recovery:
                    self.solo_opening_recovery.clear_solo_opening()
                pending.pop('soloOpening')
                if cleanup.get('openingPauseScratch'):
                    pending.pop('openingPauseScratch',None)
                remaining = pending['unknown'] or any(value for key,value in pending.items() if key!='unknown')
                startup=self.state.get('startup')
                if startup:
                    startup.update(status='playback-paused',pauseVerified=True)
                self.state.update(phase='stopped',endedAt=time.time(),resumeBlocked=bool(remaining),
                                  cleanupPending=pending if remaining else None,
                                  message='VirtualDJ confirmed every physical deck is paused.')
        except (BridgeError,OSError,ValueError):
            self.update(phase='takeover', message='Stop could not verify the opener is paused. Pause any playing decks in VirtualDJ and try again.')

    def discover(self, query, artist='', genre='', bpm_min=40, bpm_max=300):
        terms = search_terms(query, self.catalog)
        if not isinstance(artist, str) or len(artist) > 120:
            raise ValueError('Artist filter must be under 120 characters.')
        if not isinstance(genre,str) or len(genre)>80:
            raise ValueError('Genre filter must be under 80 characters.')
        if any(type(v) not in (int,float) or not math.isfinite(v) for v in (bpm_min,bpm_max)) or not 40<=bpm_min<=bpm_max<=300:
            raise ValueError('Choose a catalog tempo range from 40 to 300 BPM.')
        normalized_genre = re.sub(r'[^a-z0-9]', '', genre.casefold())
        def work(client):
            before = client.status()
            if before['automix'] or any(d['playing'] for d in before['decks']):
                raise BridgeError('Pause both decks and turn Automix off before catalog preparation.')
            folder = self.catalog.folder(client)
            self.folder = folder
            self.positions = {}
            self.archive_call('boundary')
            self.update(candidates=[], order=[], index=-1, transitions=[], telemetry=None,
                        setlist={'allowReorder':True,'lockedIds':[],'sourceById':{}},
                        query=query, artistFilter=artist, genreFilter=genre, bpmMin=bpm_min, bpmMax=bpm_max,
                        message='Searching the selected catalog…')
            records, seen = [], set()
            filters = [item.strip().casefold() for item in artist.split(';') if item.strip()]
            quota = 12 // len(terms)
            for term in terms:
                self.update(message=f'Searching {term}…')
                self.catalog.search(client, term, send=self.send)
                self.sleep(self.catalog.settle_seconds)
                self.catalog.reset(client, send=self.send)
                self.sleep(.15)
                added, last_id, repeated = 0, None, 0
                # Fair per-search allocation keeps one artist from filling the
                # crate. No streams are opened to read this metadata.
                for position in range(101):
                    self.check()
                    if self.catalog.folder(client)['id'] != folder['id']:
                        raise BridgeError('The catalog folder changed during discovery. Nothing was started.')
                    try:
                        selected = self.catalog.selected(client, True)
                    except BridgeError:
                        selected = None
                    if selected:
                        repeated = repeated + 1 if selected['id'] == last_id else 0
                        last_id = selected['id']
                        if repeated >= 2:
                            break
                        signature = song_identity(selected['metadata'])[0]
                        matches = not filters or any(f in selected['artist'].casefold() for f in filters)
                        metadata = selected['metadata']
                        self.require_recording_identity(metadata)
                        matches = matches and (not normalized_genre or normalized_genre in re.sub(r'[^a-z0-9]', '', str(metadata.get('genre') or '').casefold()))
                        matches = matches and isinstance(metadata.get('bpm'),(int,float)) and bpm_min<=metadata['bpm']<=bpm_max
                        if matches:
                            # Exact recordings, including alternate releases
                            # omitted by this short set, remain in the crate.
                            self.crate.upsert(metadata,source='discovery',query=term,position=position)
                        if matches and signature not in seen and not self.availability.blocked(selected['metadata']['id']):
                            seen.add(signature)
                            records.append(selected['metadata'])
                            self.positions[selected['metadata']['id']] = {'position': position, 'query': term}
                            added += 1
                            self.update(candidates=copy.deepcopy(records), message=f"{term} · {len(records)} songs found across the catalog.")
                            if added >= quota:
                                break
                    self.catalog.advance(client, 1, send=self.send)
                    self.sleep(.04)
                self.event(f'{term}: {added} distinct songs added.', 'catalog')
            if len(records) < 2:
                raise BridgeError('Fewer than two matching songs were found. Widen the search or artist filter.')
            self.event(f"Discovered {len(records)} distinct songs in {folder['name']}.", 'catalog')
            self.update(phase='catalog-ready', candidates=records,
                        message=f'{len(records)} catalog songs read. Build an order to compare tempo and key.')
        self._launch(work, 'discovering')
        return self.snapshot()

    def plan(self, ids, seconds=30, excerpt_bars=16, max_tempo_shift=8, mix_style='phrase',
             source='planner', tempo_targets=None, _tempo_route=None, _archive_boundary=True, quick_blend_seconds=None,
             *, _single_rolling_opener=False, use_mix_cadence=False, _playlist=None):
        with self.lock:
            if self.state['active']:
                raise ValueError('Wait for the current session operation to finish.')
            if self.active_playlist_id is not None or _playlist is not None:
                if (_playlist is None or _playlist is not self.fixed_playlist or not _playlist.owns(self.state)
                        or ids != list(_playlist.ids[:2])):
                    raise ValueError('Start a fresh set before replacing the saved playlist with another queue.')
            if use_mix_cadence:
                if mix_style != 'phrase':raise ValueError('Mix cadence needs measured phrase mixing.')
                seconds=dj_settings.MIX_CADENCE_SECONDS.get(self.standing_mix_cadence,seconds)
            if type(seconds) not in (int, float) or not math.isfinite(seconds) or not 15 <= seconds <= 300:
                raise ValueError('Choose 15–300 seconds per track.')
            if type(excerpt_bars) is not int or not 0 <= excerpt_bars <= 32:
                raise ValueError('The excerpt can begin 0–32 bars after the first beat.')
            if type(max_tempo_shift) not in (int,float) or not math.isfinite(max_tempo_shift) or not 0 <= max_tempo_shift <= 8:
                raise ValueError('Choose a tempo adjustment limit from 0 to 8%.')
            if not isinstance(mix_style, str) or mix_style not in MIX_STYLES:
                raise ValueError('Choose phrase or quick mixing.')
            if quick_blend_seconds is not None:
                if (mix_style!='quick' or type(quick_blend_seconds) is not int or quick_blend_seconds not in (15,20,30)
                        or seconds<quick_blend_seconds+16):
                    raise ValueError('Choose a 15, 20 or 30 second quick blend with time to prepare the next deck.')
            if mix_style == 'phrase' and excerpt_bars % 16:
                raise ValueError('Phrase mixing needs an excerpt at 0, 16 or 32 bars.')
            if _single_rolling_opener:
                candidate=next((row for row in self.state['candidates'] if [row['id']]==ids),None)
                if (candidate is None or self.state['order'] or source!='planner' or mix_style!='phrase'
                        or tempo_targets or _tempo_route or exceeds_scan_duration(candidate)
                        or not recording_digest(candidate['id'],namespace=self.loader.namespace)):
                    raise ValueError('A rolling opening needs one available exact recording.')
                number(candidate.get('bpm'),40,300)
                self.require_recording_identity(candidate)
                order=[copy.deepcopy(candidate)]
            else:
                order = validate_order(ids, self.state['candidates'], max_tempo_shift, seconds, tempo_targets,
                                       frozen=_tempo_route,opening=_tempo_route[0]['fromBpm'] if _tempo_route else None,
                                       fixed=mix_style=='quick',playlist_order=_playlist is not None)
            if source=='planner':self.require_available(ids)
            policy=self.state.get('setlist',{'allowReorder':True,'lockedIds':[],'sourceById':{}})
            previous=[t['id'] for t in self.state['order']]
            if source not in ('planner','operator'):
                raise ValueError('Unknown setlist source.')
            if source=='planner' and not policy['allowReorder'] and previous and ids!=previous:
                raise ValueError('Planner reordering is off. Enable it in Setlist or move tracks manually.')
            if any(i>=len(ids) or ids[i]!=track for i,track in enumerate(previous) if track in policy['lockedIds']):
                raise ValueError('A locked track must keep its setlist position. Unlock it before changing the order.')
            sources={t['id']:policy['sourceById'].get(t['id'],'planner') for t in order}
            if source=='operator':
                sources.update({track:'operator' for i,track in enumerate(ids) if i>=len(previous) or previous[i]!=track})
            if _archive_boundary:self.archive_call('boundary')
            self._finish_cadence('cancelled', 'The set was replanned before the cadence took effect.')
            self.state.update(order=order, recoveryRemainder=[], secondsPerTrack=seconds, excerptBars=excerpt_bars,
                              useMixCadence=use_mix_cadence,
                              entryCadence=None, entryCadenceAnchor=0, entryCadenceRevision=None,
                              setlist={**policy,'sourceById':sources},
                              maxTempoShift=max_tempo_shift, mixStyle=mix_style, quickBlendSeconds=quick_blend_seconds, quickTargetBpm=None,
                              **MIX_STYLES[mix_style],
                              phase='ready', index=-1, segmentProgress=0,
                              message=('Order ready. Analyze the set and apply a measured mix plan before starting.' if mix_style=='phrase' else 'Quick preview ready. Start when you want to listen.'), transitions=[], transitionControl=None,
                              analysis=None, aiReview=None, executionPlan=None, preparationSelection=None, queuedUpdate=None, lastQueueApplication=None, lastQueueRepair=None, startedAt=None, endedAt=None, startup=None,lastError=None,
                              tempoTargets=copy.deepcopy(tempo_targets),tempoControl=None,backgroundAnalysis=None,rollingQueue=None,
                              mixPlans=[transition_recipe(a,b,mix_style,seconds,order[0]['bpm']) for a,b in zip(order,order[1:])])
            if _playlist is None:
                self.state.pop('playlist',None)
                self.fixed_playlist=None
                self.active_playlist_id=None
            self.event(f'{"Operator reordered" if source=="operator" else "Planner ordered"} {len(order)} tracks. Prepare audio to choose measured cues.', 'plan')
            return self.snapshot()

    def has_running_playlist(self):
        state=self.state
        return bool(state['active'] and self.active_playlist_id and
                    (state.get('playlist') or {}).get('id')==self.active_playlist_id)

    def require_paused_playlist_decks(self,client,*,prepare=False,playing_deck=None):
        if playing_deck not in (None,1,2):
            raise BridgeError('The current playlist recording must be on deck A or B.')
        count = number(self.read(client,'deck_count'),2,4)
        if prepare and count!=4:
            raise BridgeError('Playlist playback needs four VirtualDJ decks. Decks C and D are for silent cue analysis.')
        if (count not in (2,4) or as_bool(self.read(client,'automix'))
                or any(number(self.read(client,'deck_number',deck),1,4)!=deck
                       or as_bool(self.read(client,'playing',deck))!=(deck==playing_deck)
                       for deck in range(1,int(count)+1))):
            if playing_deck is not None:
                raise BridgeError('Keep only the current playlist deck playing and turn off Automix before resuming.')
            raise BridgeError('Pause all VirtualDJ decks and turn off Automix before using a saved playlist.')

    def playlist_timing(self):
        seconds,cadence=dj_settings.mix_entry_timing({**self.state,'mixCadence':self.standing_mix_cadence,'useMixCadence':True})
        return seconds,tuple(cadence or ())

    def load_playlist(self,path,expected,*,order_mode='saved'):
        from hyphy_engine.playlists import FixedPlaylist, MAX_PLAYLIST_RECORDINGS, PLAYLIST_ORDER_MODES, check_path, loaded_scope, playlist_context

        path = check_path(path)
        if order_mode not in PLAYLIST_ORDER_MODES:
            raise ValueError('Choose saved order or Smart Shuffle.')
        reader=getattr(self.catalog,'read_playlist',None)
        if not self.native_analysis or not callable(reader):
            raise ValueError('The connected playback catalog cannot read saved playlists.')
        with self.lock:
            state=self.state
            if (expected!=playlist_context(state) or not playback_requests.idle_decks(state)
                    or state.get('resumeBlocked') or self.worker and self.worker.is_alive()):
                raise ValueError('The booth changed or is busy. Stop playback before loading the playlist.')
            phase=state['phase']
            scope=loaded_scope(state)
            timing=self.playlist_timing() if order_mode=='smart-shuffle' else None
            request_id=uuid.uuid4().hex
            previous=state.get('playlist')
            prior_message=state['message']
            prior_error=state.get('lastError')
            self.update(playlist={'id':request_id,'name':'','count':0,'status':'loading','position':0,
                                  'orderMode':order_mode,'message':'Reading the saved playlist in its original order.'})

            def reading_receipt():
                receipt=state.get('playlist') or {}
                return receipt if (self.state is state and receipt.get('id')==request_id
                                   and receipt.get('status')=='loading') else None

            def record_failure(status,message):
                with self.lock:
                    if receipt:=reading_receipt():
                        unchanged=loaded_scope({**state,'phase':phase})==scope
                        prior=({'phase':phase,'message':prior_message,'lastError':prior_error}
                               if unchanged and not self.stop_audio else {})
                        self.update(playlist={**receipt,'status':status,'message':message},**prior)

            def finish_read():
                record_failure('error','Playlist verification did not finish. Check the VirtualDJ connection and try again.')

            def work(client):
                try:
                    self.check()
                    self.require_paused_playlist_decks(client)
                    folder,records=reader(client,path,send=self.send,wait=self.sleep,limit=MAX_PLAYLIST_RECORDINGS)
                    self.check()
                    self.require_paused_playlist_decks(client)
                    playlist=FixedPlaylist.create(playlist_id=request_id,folder=folder,records=records,
                                                  session_id=state['id'],loaded_scope=scope)
                    for track in playlist.tracks:self.require_recording_identity(track)
                    if timing is not None:
                        from hyphy_engine.playlist_ordering import smart_order

                        seconds,cadence=timing
                        shuffled=smart_order(playlist.tracks,seconds=seconds,timed=bool(cadence),
                                             cache=self.analysis_cache,seed=request_id,check=self.check)
                        playlist=playlist.shuffled(shuffled,timing)
                    with self.lock:
                        self.check()
                        if not reading_receipt() or loaded_scope({**state,'phase':phase})!=scope:
                            raise BridgeError('The booth changed while the playlist was read.')
                        if timing is not None and timing!=self.playlist_timing():
                            raise BridgeError('Mix timing changed. Load the playlist again to refresh Smart Shuffle.')
                        self.fixed_playlist=playlist
                        message=('Smart Shuffle is ready. Every playlist recording was kept.' if timing is not None
                                 else 'Ready to mix the saved playlist in order.')
                        self.update(phase=phase,playlist=playlist.status(message=message))
                        self.event(f'Saved playlist verified · {len(records)} recordings in order.','playlist')
                except Cancelled:
                    record_failure('stopped','The playlist read was stopped.')
                    raise
                except (BridgeError,OSError,ValueError) as exc:
                    record_failure('error',str(exc))

            try:
                self._launch(work,'discovering',on_read_exit=finish_read)
            except (BridgeError,OSError,ValueError):
                self.state['playlist']=previous
                raise
            return self.snapshot()

    def add_playlist_candidates(self, tracks):
        rows={row['id']:row for row in self.state['candidates']}
        rows.update({track['id']:copy.deepcopy(track) for track in tracks})
        self.state['candidates']=list(rows.values())
        self.crate.remember(tracks,source='playlist')

    def require_playlist_handle(self, playlist, track):
        self.require_recording_identity(track)
        locator=getattr(self.loader,'automatic_preparation_handle',None)
        provider=playlist.folder.get('provider')
        track_provider=(track.get('catalog') or {}).get('provider')
        if ((track.get('engine') or {}).get('folder_id')!=playlist.folder['id']
                or provider and track_provider and provider!=track_provider
                or getattr(self.loader,'supports_scoped_load',False) is not True
                or getattr(self.loader,'supports_atomic_target',False) is not True
                or not callable(locator) or (handle:=locator(track)) is None):
            raise RecordingLookupIncomplete('The saved playlist recording has no verified exact load handle.')
        return handle

    def playlist_load_handle(self, track, *, owner=None):
        """Admit only an exact recording in the owned, committed or staged playlist prefix."""
        with self.lock:
            playlist=self.fixed_playlist
            if owner is None and not self.has_running_playlist():
                return None
            if (not self.has_running_playlist() or playlist is None or not playlist.owns(self.state)
                    or owner is not None and owner!=playlist.id or self.cancel.is_set()
                    or (self.folder or {}).get('id')!=playlist.folder['id']
                    or not playlist.order_matches(self.state['order'])):
                raise RecordingLookupIncomplete('The saved playlist changed before exact loading.')
            order=self.state['order']
            pending=self.state.get('queuedUpdate') or {}
            if (pending.get('playlistId')==playlist.id and pending.get('status') in ('needs-analysis','analyzing','ready')
                    and self.queue_revision_authorized(pending)):
                order=pending['tracks']
            if not any(row['id']==track['id'] for row in order):
                raise RecordingLookupIncomplete('The recording is outside the prepared saved playlist order.')
            return playlist.id,self.require_playlist_handle(playlist,track)

    def start_playlist(self,expected):
        from hyphy_engine.playlists import PLAYLIST_MAX_TEMPO_SHIFT, loaded_scope

        with self.lock:
            state=self.state
            playlist=self.fixed_playlist
            if (playlist is None or not playlist.owns(state)
                    or expected!={'sessionId':state['id'],'playlistId':playlist.id}
                    or state['playlist']['status']!='ready' or self.active_playlist_id==playlist.id
                    or loaded_scope(state)!=playlist.loaded_scope or not playback_requests.idle_decks(state)
                    or state.get('resumeBlocked') or self.worker and self.worker.is_alive()):
                raise ValueError('The matching paused playlist is unavailable. Load it again before starting.')
            if dj_settings.lead(state)!='all':
                raise ValueError('Enable automatic mixing before starting the saved playlist.')
            if playlist.timing is not None and playlist.timing!=self.playlist_timing():
                raise ValueError('Mix timing changed. Load the playlist again to refresh Smart Shuffle.')
            for position,track in enumerate(playlist.tracks,1):
                try:self.require_playlist_handle(playlist,track)
                except RecordingLookupIncomplete as error:
                    raise ValueError(f'Playlist recording {position} has no verified exact load handle.') from error
            before={**state,'events':state['events'].copy()}
            previous_assets=self.catalog_job,self.dig_job,self.folder
            previous_playlist_id=self.active_playlist_id
            try:
                self.add_playlist_candidates(playlist.tracks[:2])
                self.require_available(playlist.ids[:2])
                self.state['setlist']={'allowReorder':False,'lockedIds':[],'sourceById':{}}
                seconds=playlist.timing[0] if playlist.timing is not None else state['secondsPerTrack']
                self.plan(list(playlist.ids[:2]),seconds=seconds,excerpt_bars=0,max_tempo_shift=PLAYLIST_MAX_TEMPO_SHIFT,
                          mix_style='phrase',source='operator',use_mix_cadence=True,_playlist=playlist)
                self.catalog_job=None
                self.dig_job=None
                self.folder=playlist.folder
                self.active_playlist_id=playlist.id
                return self.start(immediate=True,initialize_mixer=True,opening_variety=False,_fixed_playlist=playlist)
            except (BridgeError,OSError,ValueError):
                self.catalog_job,self.dig_job,self.folder=previous_assets
                self.active_playlist_id=previous_playlist_id
                self.state.clear()
                self.state.update(before)
                raise

    def discover_more(self, query, artist='', genre='', bpm_min=40, bpm_max=300, recheck_missing=False,
                      external_request_id=None,authorize=None,finish=None,opening_nonce=None,required_folder=None,
                      opening_ready=None, search_services=False, opening_match=False, opening_pick=None,
                      opening_shortlist=(), opening_recovery=None, manual_playing=None, *, exact_native_opening=False,
                      native_genre_opening=False, _replace_catalog=None):
        # Curator may suggest exact search leads but never supplies a recording
        # handle. Keep these ordered separately from ordinary catalog requests.
        if opening_recovery is not None and (not opening_shortlist
                or not isinstance(opening_recovery,curated_opening.NativeGenreRecovery)):
            raise ValueError('Genre recovery requires a guarded curated shortlist.')
        if exact_native_opening and (not opening_shortlist or len(opening_shortlist)!=1 or opening_recovery):
            raise ValueError('An exact native opening requires a single guarded recording search.')
        if native_genre_opening and (not opening_shortlist or exact_native_opening or opening_recovery):
            raise ValueError('A native genre opening requires a guarded genre shortlist.')
        if opening_shortlist:
            if (query is not None or not isinstance(opening_shortlist, tuple)
                    or not 1 <= len(opening_shortlist) <= 3 or not search_services or required_folder is not None
                    or opening_ready or opening_match or opening_pick or recheck_missing
                    or not callable(authorize) or not isinstance(opening_nonce, str)
                    or not re.fullmatch(r'[0-9a-f]{32}', opening_nonce)
                    or any(not isinstance(lead, tuple) or len(lead) != 2
                           or not isinstance(lead[0], str) or ';' in lead[0] or not callable(lead[1])
                           for lead in opening_shortlist)):
                raise ValueError('An opening shortlist needs one to three guarded exact catalog searches.')
            terms = [search_terms(term, self.catalog)[0] for term, _ in opening_shortlist]
        else:
            terms = search_terms(query, self.catalog)
        if not isinstance(artist,str) or len(artist)>120 or not isinstance(genre,str) or len(genre)>80:
            raise ValueError('Invalid catalog filters.')
        if any(type(v) not in (int,float) or not math.isfinite(v) for v in (bpm_min,bpm_max)) or not 40<=bpm_min<=bpm_max<=300:
            raise ValueError('Choose a tempo range from 40 to 300 BPM.')
        with self.lock:
            if self.has_running_playlist():
                raise ValueError('The saved playlist owns the running queue in its original order.')
            if manual_playing and (not opening_shortlist or dj_settings.lead(self.state) not in ('off','all')
                    or self.state['active'] or self.state.get('resumeBlocked')
                    or playback_requests.manual_playing_scope(self.state)!=manual_playing):
                raise ValueError('The manual deck changed before the opening search. No playback was changed.')
            if opening_shortlist and (self.state['active'] or (self.state['order'] and not manual_playing)):
                raise ValueError('An opening shortlist needs an idle booth with no selected queue.')
            job = self.catalog_job
            if _replace_catalog is not None:
                previous, message = _replace_catalog
                if (job is None or job is not previous or previous.done or not previous.rolling
                        or previous.external_request_id is not None or previous.related_prefetch_running
                        or self.cancel.is_set() or not self.state['active'] or self.state['phase'] != 'playing'):
                    raise ValueError('The automatic catalog search changed before replacement.')
            else:
                if (isinstance(getattr(job,'related_prefetch',None),RelatedArtist) and not job.done
                        and not job.related_prefetch_running):
                    job.finish('Related-artist search yielded the catalog.')
                if job and not job.done:
                    raise ValueError('A crate search is already in progress.')
            job=CatalogSearch(self,terms,artist,genre,bpm_min,bpm_max,recheck_missing=recheck_missing,
                              external_request_id=external_request_id,authorize=authorize,finish=finish,
                              opening_nonce=opening_nonce,required_folder=required_folder,opening_ready=opening_ready,
                              search_services=(search_services and required_folder is None
                                               and not self.state['active'] and (manual_playing or not self.state['order'])),
                              opening_match=opening_match,opening_pick=opening_pick,
                              opening_picks=tuple(pick for _, pick in opening_shortlist),
                              **({'exact_native_opening':True} if exact_native_opening or native_genre_opening else {}),
                              **({'opening_exclude_id':manual_playing['id'],
                                  'opening_previous_order':tuple(row['id'] for row in self.state['order'])}
                                 if manual_playing else {}),
                              **({'opening_recovery':opening_recovery} if opening_recovery else {}))
            if self.state['active']:
                if self.state['phase'] not in ('playing','mixing','loading'):
                    raise ValueError('Wait for current preparation to finish.')
                if _replace_catalog is not None:
                    previous.finish(message)
                self.catalog_job=job;job.publish('queued','Crate search queued for a safe gap between transitions.')
                return self.snapshot()
            previous_phase=self.state['phase']
            if external_request_id:job.publish('queued','Crate search is awaiting the native worker.')
            def work(client):
                self.catalog_job=job
                try:
                    while not job.done:
                        job.step(client)
                        # This worker owns the bridge during a paused search.
                        # Keep real deck readings fresh so Catalog never moves
                        # the current record back into the queue mid-search.
                        reading=self.snapshot().get('telemetry')
                        if not reading or time.time()-reading.get('sampledAt',0) >= .1:
                            self.telemetry(client)
                        if not job.done:self.wait_observed(client,.1)
                except (BridgeError,ValueError,OSError) as exc:
                    job.done=True
                    job.publish('error',str(exc),opening_outcome=job.opening_error_code(exc))
                    self.event(str(exc),'catalog')
                self.update(phase=previous_phase if manual_playing or self.snapshot()['order'] else 'catalog-ready',
                            message=self.snapshot()['catalogSearch']['message'])
            self._launch(work,'discovering')
            return self.snapshot()

    def dig_interrupted(self):
        """Another job changed the browser's search; the dig must search again."""
        self._dig_resume=True

    def service_dig(self,client,seconds_available):
        """Autonomous crate digging, one browser step, only when nothing else needs the browser.

        The planner's own search, spare-deck analysis and the approach to a
        handoff all come first. Digging is metadata only and never changes the
        working set, the queue or playback.
        """
        job=self.dig_job
        try:
            # The operator's switch: discovery off, Mixing only or Copilot off
            # all mean the engine does not browse the catalog on its own.
            if not self.dig_allowed or dj_settings.lead(self.state)!='all':
                if job and not job.done:job.stop('off','Digging is off.')
                return
        except Exception:return
        if seconds_available<16 or self.background_job or (self.catalog_job and not self.catalog_job.done):
            if self.catalog_job and not self.catalog_job.done:self._dig_resume=True
            return
        if job is None or job.done:
            # A finished dig starts again once the crate has new names to follow.
            if self._dig_ended is not None and self.dig_clock()-self._dig_ended<60:return
            from hyphy_engine.vdj_discovery import CrateDig
            job=self.dig_job=CrateDig(self,clock=self.dig_clock)
        try:
            if self._dig_resume:
                job.resume_search();self._dig_resume=False
            job.step(client)
        except Exception:
            # step() contains its own faults; this is the last line of defence.
            job.done=True
        if job.done:self._dig_ended=self.dig_clock()

    def preparation_decks(self):
        """Decks track preparation may use now: never the playing or cued one.

        A two-deck set keeps C and D. A four-deck set uses the decks outside
        the playing pair, the one needed last first.
        """
        if len(self.decks)==2 or not self.pair_decks:
            excluded = self.quarantined_preparation_decks()
            return tuple(deck for deck in (3, 4) if deck not in excluded and deck != self.failed_opening_spare)
        return tuple(reversed(deck_rotation.spares(*self.pair_decks,self.decks)))

    def quarantined_preparation_decks(self):
        """Known isolated identity faults may hold spare cleanup without stopping A/B."""
        with self.lock:
            pending = self.state.get('cleanupPending') or {}
            analysis = pending.get('analysis') or []
            if (self.decks != deck_rotation.TWO or not self.state.get('resumeBlocked')
                    or any(pending.get(key) for key in ('unknown','ramps','loops','openingPauseScratch','successorPitchScratch'))
                    or not all(row.get('deck') in (3, 4) and (row.get('identityChanged') or
                               ((row.get('identityUnconfirmed')
                                 or (row.get('isolatedPendingLoad') and row.get('loadPending')))
                                and row.get('selectionId') and not row.get('unloadRequested')
                                and not row.get('restoreRequested')))
                               for row in analysis)):
                return ()
            return tuple(row['deck'] for row in analysis)

    def verify_preparation_quarantine(self, client):
        decks = self.quarantined_preparation_decks()
        for deck in decks:
            guard_isolation(client, deck)
        return decks

    def release_preparation(self, client, deck):
        """The set needs this deck: end any preparation on it and put its record back in line."""
        job=self.background_job
        if job is not None and hasattr(job,'release'):job.release(client,deck)

    def choose_rotation(self, client):
        """Four decks in rotation when the layout and the tools allow it; otherwise A and B.

        Needs a real four-deck layout, decks C and D on their usual sides of
        the crossfader, and the analysis plugin that can prepare on any
        isolated deck. Any doubt keeps the two-deck set that always worked.
        """
        if not self.four_deck_enabled:return deck_rotation.TWO
        try:
            from hyphy_engine.background_analysis import four_deck_tools
            if not four_deck_tools():return deck_rotation.TWO
            if number(self.read(client,'deck_count'),0,99)<4:return deck_rotation.TWO
            for deck in deck_rotation.FOUR:
                if number(self.read(client,'deck_number', deck),0,99)!=deck:return deck_rotation.TWO
                if not as_bool(self.read(client, 'crossfader_side', deck, deck_rotation.side(deck))):return deck_rotation.TWO
            return deck_rotation.FOUR
        except (BridgeError,OSError,ValueError):
            return deck_rotation.TWO

    def dig_restart(self):
        """A new playing loop: the browser may show anything, so the dig searches its name again."""
        self._dig_resume=True

    def service_catalog(self,client,seconds_available,*,lookahead_seconds=0,explicit_retry_deadline=None):
        job=self.catalog_job
        # Audio timing has priority. Metadata work never loads a deck and stops
        # well before the beat-critical handoff. It resumes after that handoff.
        if not job or job.done:return
        if isinstance(getattr(job,'timed_tail_retry_scope',None),tuple):
            remaining = (max(0,explicit_retry_deadline-time.monotonic())
                         if explicit_retry_deadline is not None else 0)
            seconds_available = min(seconds_available,remaining)
        rolling=getattr(job,'rolling',False)
        if (rolling is True or isinstance(getattr(job,'timed_scope',None),tuple)) and not self.state.get('rollingQueue'):
            job.finish(str(RollingCatalogRevoked()))
            return
        early_native = isinstance(getattr(job,'early_native_authority',None),tuple)
        genre_search = isinstance(getattr(job,'genre_redirect',None),str)
        opening_genre_page = (getattr(job,'opening_genre_catalog',False) is True
                              and isinstance(getattr(job,'genre_page',None),tuple))
        trajectory_search = (getattr(job,'trajectory_probe',False) is True
                                 or isinstance(getattr(job,'genre_page',None),tuple))
        tail_retry = getattr(job,'ordinary_tail_retry',False) is True
        exact_peer = getattr(job,'ordinary_curator_peer',False) is True
        artist_rotation = getattr(job,'timed_artist_rotation',False) is True
        if (early_native or tail_retry or genre_search or trajectory_search or exact_peer or artist_rotation
                or isinstance(getattr(job,'related_prefetch',None),RelatedArtist)):
            if ((early_native or opening_genre_page and isinstance(getattr(job,'timed_scope',None),tuple))
                    and (self.state.get('queuedUpdate') or {}).get('status') == 'needs-analysis'):
                job.finish('Preparation takes priority over the early catalog search.')
                return
            if tail_retry or (opening_genre_page and not early_native and self.background_job is None):
                lookahead_seconds = seconds_available
            if artist_rotation:
                tail = self.state['index'] == len(self.state['order'])-1
                lookahead_seconds = seconds_available if tail else min(seconds_available,lookahead_seconds)
            self.service_related_artist(client,job,lookahead_seconds)
            return
        if isinstance(getattr(job,'timed_scope',None),tuple):
            try:job.authorize()
            except BridgeError as exc:
                job.finish(str(exc));return
            if job.deadline is not None and job.clock()>=job.deadline:
                job.finish('Search window ended. Keeping the recordings already found.');return
            with self.lock:
                pending = self.state.get('queuedUpdate') or {}
                if (pending.get('status')=='needs-analysis' or seconds_available<TIMED_CATALOG_RESERVE_SECONDS):
                    if pending.get('status')=='needs-analysis':job.resume_search()
                    return
        if self.background_job:
            if not (rolling and self.state.get('entryCadence') and seconds_available>=18):return
            navigation_idle = self.background_job.navigation_idle()
            if isinstance(getattr(job,'timed_scope',None),tuple) and not navigation_idle:
                job.resume_search()
            if not navigation_idle:return
        elif seconds_available<(9 if rolling else 16):
            return
        try:job.step(client)
        except RollingCatalogRevoked as exc:job.finish(str(exc))
        except CatalogTemporarilyUnavailable:
            if rolling:
                job.retry_catalog()
            else:
                job.catalog_unavailable()
        except (BridgeError,ValueError,OSError) as exc:
            job.done=True;job.publish('error',str(exc));self.event(str(exc),'catalog')

    def service_related_artist(self, client, job, seconds_available):
        limit = getattr(client,'catalog_step_budget',None)
        with self.lock:
            if self.catalog_job is not job or job.done:
                return
            try:job.authorize()
            except BridgeError as error:
                job.finish(str(error));return
            genre_search = isinstance(getattr(job,'genre_redirect',None),str)
            early_native = isinstance(getattr(job,'early_native_authority',None),tuple)
            trajectory_search = (not early_native and (getattr(job,'trajectory_probe',False) is True
                                 or isinstance(getattr(job,'genre_page',None),tuple)))
            artist_rotation = getattr(job,'timed_artist_rotation',False) is True
            exact_peer = (getattr(job,'ordinary_curator_peer',False) is True
                          or getattr(job,'ordinary_tail_retry',False) is True
                          or artist_rotation)
            reserve = (RELATED_PREFETCH_YIELD_SECONDS if artist_rotation else
                       TIMED_CATALOG_RESERVE_SECONDS if trajectory_search or exact_peer else
                       genre_redirect.CATALOG_RESERVE_SECONDS if genre_search else RELATED_PREFETCH_YIELD_SECONDS)
            margin = seconds_available - reserve
            remaining = job.deadline - job.clock()
            if (not callable(limit) or not math.isfinite(margin) or margin <= 0
                    or (self.background_job is not None and not self.background_job.navigation_idle()) or remaining <= 0):
                purpose = ('Genre trajectory' if trajectory_search else 'Genre' if genre_search else 'Early catalog' if early_native else
                           'Exact peer' if exact_peer else 'Related-artist')
                job.finish(f'{purpose} search yielded to the next measured handoff.')
                return
            job.related_prefetch_running=True
        try:
            with limit(min(1, margin, remaining)):
                job.step(client)
        except (BridgeError,ValueError,OSError) as error:
            if isinstance(error,CatalogTemporarilyUnavailable):
                # A speculative lookup yields its short window to the
                # prepared handoff, even during a confirmed metadata outage.
                message = 'The catalog is temporarily unavailable. Keeping the prepared queue.'
            elif isinstance(error,BridgeDeadlineReached):
                message = ('The exact recording catalog step reached its timing limit.' if exact_peer else
                           'The related-artist catalog step reached its timing limit.')
            else:
                message = str(error)
            with self.lock:
                if self.catalog_job is job and not job.done:
                    if job.timed_opening_genre_page() is True and isinstance(error, (
                            BridgeDeadlineReached, CatalogTemporarilyUnavailable, PlaybackReadTimeout)):
                        job.finish_unavailable_genre_page(timed_out=not isinstance(error,CatalogTemporarilyUnavailable))
                    else:
                        job.finish(message)
        finally:
            with self.lock:
                job.related_prefetch_running=False

    def playlist_departure_scope(self, tracks, *, solo=False):
        """The old terminal arrival is protected until this future-only revision adopts."""
        state = self.state
        playlist = self.fixed_playlist
        order = state['order']
        plan = state.get('executionPlan') or {}
        analysis = state.get('analysis') or {}
        rows = plan.get('tempoSchedule') or ()
        control = state['copilot']
        command = control.get('command') or {}
        scope = self.draft_playback_scope()
        if (playlist is None or not self.has_running_playlist() or not scope or self.cancel.is_set()
                or state['phase'] not in ('playing','mixing') or (solo and state['phase']!='playing')
                or state.get('resumeBlocked') or state.get('cleanupPending')
                or control['held'] or control['mode']=='off' or command.get('status')=='pending'
                or (state.get('cadenceControl') or {}).get('status')=='pending'
                or not 0<=state['index']<len(order)-1 or len(tracks)!=len(order)+1
                or not playlist.order_matches(tracks) or not plan.get('applied') or not analysis.get('fingerprint')
                or plan.get('orderIds')!=[row['id'] for row in order]
                or len(rows)!=len(order) or rows[-1]['trackId']!=order[-1]['id']
                or rows[-1]['durationBeats'] or rows[-1]['fromBpm']!=rows[-1]['toBpm']):
            return None
        tail, successor = order[-1],tracks[-1]
        frames = (state.get('telemetry') or {}).get('decks') or ()
        playing = {d.get('id') for d in frames if d.get('playing') is True}
        if state['phase']=='playing':
            correct_pair = playing=={order[state['index']]['id']}
        else:
            correct_pair = bool(playing) and playing.issubset(row['id'] for row in order[state['index']:state['index']+2])
        if not correct_pair or any(d.get('playing') is not False for d in frames if d.get('id')==tail['id']):
            return None
        exact = playlist.tracks[len(order)]
        handles = tuple((track.get('engine') or {}).get('selection_id') for track in (tail,successor,exact))
        if not all(is_digest(value) for value in handles) or handles[1]!=handles[2]:
            return None
        return (scope,playlist.id,plan['id'],analysis['fingerprint'],dj_settings.selection_epoch(state),
                control['mode'],command.get('id'),command.get('status'),tuple(state.get('entryCadence') or ()),
                state.get('entryCadenceRevision'),state.get('entryCadenceAnchor',0),tail['id'],successor['id'],handles)

    def revise_queue(self,ids,reason='',mix_transitions=None,tempo_targets=None,preserve_prefix=0,cue_choices=None, *,
                     source=None, announce=True, authorize_stage=None, _playlist=None):
        """Stage a future revision without touching the playing/cued prefix."""
        with self.lock:
            s=self.state
            if self.active_playlist_id is not None:
                if (_playlist is None or _playlist is not self.fixed_playlist or not self.has_running_playlist()
                        or not isinstance(ids,list)
                        or tuple(ids)!=_playlist.ids[:len(ids)] or len(ids)!=len(s['order'])+1
                        or preserve_prefix!=len(s['order']) or source!='operator'
                        or mix_transitions or tempo_targets or cue_choices):
                    raise ValueError('The saved playlist owns the running queue in its original order.')
            elif _playlist is not None:
                raise ValueError('The saved playlist no longer owns playback.')
            if source not in (None,'operator','planner'):
                raise ValueError('Unknown setlist source.')
            if type(preserve_prefix) is not int or not 0<=preserve_prefix<=len(s['order']):
                raise ValueError('Invalid protected queue prefix.')
            audible=s['active'] or any(d.get('playing') for d in (s.get('telemetry') or {}).get('decks',[]))
            protected=max(preserve_prefix,min(len(s['order']),max(0,s['index'])+2) if audible else 0)
            if isinstance(ids,list) and ids[:protected]!=[t['id'] for t in s['order'][:protected]]:
                raise ValueError('The current and cued tracks are protected.')
            if isinstance(ids,list):self.require_available(ids[protected:])
            old_plan=s.get('executionPlan') or {}
            frozen=(old_plan.get('tempoSchedule') or [])[:protected]
            quick=s['mixStyle']=='quick'
            opening=old_plan.get('targetBpm')
            if quick and s['order']:opening=s.get('quickTargetBpm') or s['order'][0]['bpm']
            def validate(rows):
                return validate_order(ids,s['candidates'],s.get('maxTempoShift',8),s['secondsPerTrack'],tempo_targets,
                                      rows or None,opening if audible else None,fixed=quick,
                                      history_prefix=[t['id'] for t in s['order'][:max(0,s['index'])]] if audible else [],
                                      committed_prefix=s['order'][:protected] if audible else (),
                                      playlist_order=_playlist is not None)

            departure = None
            try:
                order = validate(frozen)
            except TempoFitError as exc:
                if _playlist is None or not frozen or [track['id'] for track in exc.tracks]!=ids[-1:]:
                    raise
                successor = exc.tracks[0]
                departure = self.playlist_departure_scope([*s['order'],successor],solo=True)
                if departure is None:
                    raise
                from hyphy_engine.playlists import fit_terminal_departure

                row,_ = fit_terminal_departure(s,successor,8)
                if row==frozen[-1]:
                    raise
                order = validate([*frozen[:-1],row])
            keep_prepared=preserve_prefix>0 and old_plan.get('applied')
            if not audible and not keep_prepared:
                return self.plan(ids,s['secondsPerTrack'],s['excerptBars'],s.get('maxTempoShift',8),s['mixStyle'],source=source or 'planner',tempo_targets=tempo_targets,quick_blend_seconds=s.get('quickBlendSeconds'),use_mix_cadence=s.get('useMixCadence',False))
            if audible and s['phase'] not in ('playing','mixing','loading'):
                raise ValueError('Manual playback keeps control. Stop or return to the scheduled set before applying a new queue.')
            if not quick and not old_plan.get('applied'):
                raise ValueError('Live queue expansion needs a measured mix plan. Prepare the set before starting an autonomous run.')
            old=[t['id'] for t in s['order']]
            policy=s.get('setlist',{})
            if source!='operator' and not policy.get('allowReorder',True) and ids!=old:
                raise ValueError('Planner reordering is off.')
            locked = set(policy.get('lockedIds', ()))
            if any(i>=len(ids) or ids[i]!=tid for i,tid in enumerate(old) if tid in locked):
                raise ValueError('A locked track must keep its position.')
            committed_ids = set(old)
            if source == 'planner':
                if set(ids[protected:]).intersection(self.draft_preparation_misses()):
                    raise ValueError('An exact upcoming recording already failed preparation for this run.')
                retained = committed_ids | set(s.get('setPins', ()))
                history = work_history(row for row in order if row['id'] in retained)
                for row in order:
                    if row['id'] in retained:
                        continue
                    if repeats_work(row, history):
                        raise ValueError(f"{row['title']} is another version of a work already in the queue.")
                    remember_work(history, row)
            previous_draft = s.get('queuedUpdate') or {}
            uncommitted = set(ids) - committed_ids
            scoped_choices = {field:retained for field in SCOPED_DRAFT_CHOICES if (scope:=previous_draft.get(field))
                              and (retained:=retain_scoped_draft(scope,uncommitted))}
            provenance = {}
            if source:
                inherited = {}
                if (previous_draft.get('status') in ('needs-analysis', 'analyzing', 'ready')
                        and self.queue_revision_authorized(previous_draft)):
                    previous_sources = previous_draft.get('sourceById', {})
                    previous_tail = previous_draft.get('tracks', ())[len(previous_draft.get('protectedIds', ())):]
                    inherited = {row['id']: previous_sources.get(row['id'], 'planner')
                                 for row in previous_tail}
                inherited.update({track_id:'planner' for scope in scoped_choices.values()
                                  for track_id in scoped_draft_ids(scope)})
                provenance = {'source': source,
                              'sourceById': {tid: inherited.get(tid, source) for tid in ids if tid not in committed_ids}}
            if source == 'planner':
                require_distinct_artist_additions(s, order, provenance['sourceById'])
            prepared=cue_planner.revise_prepared_queue(s,order,mix_transitions,reason,protected,tempo_targets,cue_choices=cue_choices) if mix_transitions and not quick else None
            pending={'id':uuid.uuid4().hex,'tracks':order,'protectedIds':old[:protected],
                'status':'ready' if prepared or quick else 'needs-analysis','reason':reason,'prepared':prepared,
                **({'quick':True} if quick else {}),
                **scoped_choices,
                **provenance,
                'mixTransitions':copy.deepcopy(mix_transitions),'tempoTargets':copy.deepcopy(tempo_targets),
                'cueChoices':copy.deepcopy(cue_choices) if cue_choices else None,
                'standingStyle':copy.deepcopy(getattr(self,'standing_style',None))}
            if _playlist is not None:
                pending['playlistId']=_playlist.id
            if departure is not None:
                pending['playlistDeparture']=departure
            if authorize_stage is not None and authorize_stage() is not True:
                raise TimedRefillRevoked('The archive preparation window closed. The playing queue was kept.')
            self.state['queuedUpdate']=pending
            if authorize_stage is not None and not announce:
                return None  # The scoped caller finishes publication under this lock.
            if not announce:
                return self.snapshot()
            entries=len(((prepared or {}).get('cueChoices') or {}).get('applied',[]))
            self.state['message']=('Upcoming queue updated. The prepared change will join after the current handoff.'+
                (f" The DJ chose where {entries} record{'s' if entries!=1 else ''} come{'s' if entries==1 else ''} in." if entries else '') if prepared else
                'Upcoming tracks queued for background analysis. The playing and cued tracks are unchanged.')
            if quick:
                self.state['message']='Upcoming tracks queued at the set tempo. The playing and cued tracks are unchanged.'
            self.event(self.state['message'],'queue')
            return self.snapshot()

    def fit_background_tracks(self, state, queued, tracks, measured, protected):
        tracks = copy.deepcopy(tracks)
        observed = {t['id']: t for t in measured}
        for track in tracks[protected:]:
            reading = observed.get(track['id'])
            if reading is None:
                continue
            key, camelot = musical_key(reading.get('camelot'))
            track.update(bpm=reading['bpm'], key=key, camelot=camelot, engineChecked=True)
            if reading.get('duration') is not None:
                track['duration'] = reading['duration']
        fit_provisional_tail = bool(state.get('active') and queued.get('timedScope') and queued.get('rollingTrackId'))
        playlist_departure = bool(queued.get('playlistDeparture'))
        if playlist_departure and (self.playlist_departure_scope(tracks,solo=True)!=queued['playlistDeparture']
                                   or protected!=len(tracks)-1):
            raise BridgeError('The future playlist departure is no longer available for preparation.')
        prepared = cue_planner.complete_background_queue(state, tracks, measured, queued['reason'], protected,
            queued.get('mixTransitions'), queued.get('tempoTargets'), standing_style=queued.get('standingStyle'),
            cue_choices=queued.get('cueChoices'), fit_provisional_tail=fit_provisional_tail,
            **({'playlist_departure':True} if playlist_departure else {}))
        return tracks, prepared

    def publish_prepared_prefix(self, job):
        with self.lock:
            state = self.snapshot()
            queued = state.get('queuedUpdate') or {}
            if (queued.get('id') != job.revision or queued.get('status') != 'analyzing'
                    or len(queued.get('rollingTrackIds', [])) < 2 or not self.queue_revision_authorized(queued)):
                return
            self.fit_prepared_prefix(state, queued, {t['id']: t for t in job.result})

    def fit_prepared_prefix(self, state, queued, measured, *, complete=False, accept=None):
        order = state['order']
        ids = [t['id'] for t in order]
        tracks = queued['tracks']
        if [t['id'] for t in tracks[:len(ids)]] != ids:
            return False
        end = len(ids)
        while end < len(tracks) and tracks[end]['id'] in measured:
            end += 1
        if end <= len(ids) or (end == len(tracks) and not complete):
            return False
        protected = min(len(order), max(len(queued['protectedIds']), max(0, state['index'])+2))
        try:
            prefix = queued
            if complete and end < len(tracks):
                prefix_ids = {t['id'] for t in tracks[:end]}
                prefix = {**queued, 'mixTransitions': (queued.get('mixTransitions') or [])[:end-1],
                          'tempoTargets': [r for r in queued.get('tempoTargets') or ()
                                           if r['trackId'] in prefix_ids] or None,
                          'cueChoices': [r for r in queued.get('cueChoices') or ()
                                         if r['trackId'] in prefix_ids] or None}
            selected, prepared = self.fit_background_tracks(state, prefix, tracks[:end],
                [measured[t['id']] for t in tracks[len(ids):end]], protected)
            self.verify_analysis_receipts(prepared['analysis'])
            if accept is not None and not accept(prepared):
                return False
        except (BridgeError, ValueError, OSError):
            return False  # The remaining queue can still use ordinary preparation.
        current = self.state['queuedUpdate']
        if end == len(tracks):
            current.update(status='ready', tracks=selected, prepared=prepared)
        else:
            current.update(status='ready', partialTracks=selected, partialPrepared=prepared)
        self.event('The immediate next track is verified. Preparing the rest of the queue continues.', 'queue-ready')
        return True

    def timed_cue_recheck_occupancy(self, pending):
        stamp = pending.get('pausedCueRecheck')
        if not stamp:
            return None
        if (self.timed_play_retry_scope(),self._transport_generation) != stamp['scope']:
            return 'revoked'
        state = self.state
        try:
            outgoing, incoming = copilot_commands.playing_pair(state)
        except ValueError:
            return 'unverified'
        if ((outgoing['deck'],incoming['deck']) != stamp['decks']
                or incoming.get('loaded') is not True or not incoming.get('id')):
            return 'unverified'
        if incoming['id'] != pending.get('metadataRecheckId'):
            return 'foreign'
        if pending.get('status') != 'ready':
            same_clock = paused_cue_clock_matches(incoming.get('beatPosition'),incoming.get('position'),stamp['clock'])
            if same_clock is None:
                return 'unverified'
            if not same_clock:
                return 'foreign'
        return 'original'

    def queue_revision_authorized(self, pending):
        if pending and self.has_running_playlist() and pending.get('playlistId')!=self.active_playlist_id:
            return False
        if playlist_id:=pending.get('playlistId'):
            playlist=self.fixed_playlist
            if (playlist is None or playlist_id!=self.active_playlist_id or playlist.id!=playlist_id
                    or not self.has_running_playlist() or self.cancel.is_set()
                    or dj_settings.lead(self.state)=='off' or self.state['copilot']['held']
                    or not playlist.order_matches(pending['tracks'])):
                return False
            if (departure:=pending.get('playlistDeparture')) and self.playlist_departure_scope(pending['tracks'])!=departure:
                return False
        if automatic_queue_revision(pending) and not self.state.get('rollingQueue'):
            return False
        recheck = pending.get('metadataRecheckId')
        if pending.get('pausedCueRecheck') and (pending.get('metadataOperatorCue')
                or self.state.get('resumeBlocked') or self.cancel.is_set()
                or self.timed_cue_recheck_occupancy(pending) != 'original'):
            return False
        if recheck and not unprotected_automatic_choice(self.state, pending, recheck, keep_siblings=True):
            return False
        redirect = pending.get('genreRedirectScope')
        if redirect and not genre_redirect.draft_authorized(redirect,self.state,self.folder):
            return False
        phase_scope = pending.get('genreTrajectoryScope')
        if phase_scope and not genre_trajectory.draft_authorized(phase_scope,self.state,self.folder):
            return False
        if not ordinary_tail_draft_authorized(pending,self.state,self.folder):
            return False
        reserve = pending.get('timedReserveScope')
        if reserve and (self.cancel.is_set()
                        or reserve['scope'] != timed_reserve_scope(self.state,self.folder)
                        or not timed_refill_allowed(self.state)):
            return False
        stamp = pending.get('timedScope')
        return stamp is None or (timed_scope_matches(stamp,self.state,self.folder) and timed_refill_allowed(self.state))

    def require_queue_revision(self, revision):
        with self.lock:
            self.check()
            pending = self.state.get('queuedUpdate') or {}
            if pending.get('id') != revision or not self.queue_revision_authorized(pending):
                raise TimedRefillRevoked('The automatic queue request changed. Current playback and prepared cues were kept.')

    def retire_stale_queue_revision(self):
        with self.lock:
            pending = self.state.get('queuedUpdate') or {}
            rolling = self.state.get('rollingQueue')
            if not automatic_queue_revision(pending):
                return
            cue_occupancy = self.timed_cue_recheck_occupancy(pending)
            occupancy = None if self.cancel.is_set() else (
                cue_occupancy or ordinary_metadata_occupancy(pending,self.state,self.folder))
            if occupancy is not None:
                if pending.get('metadataOperatorCue'):
                    return pending['error']
                if occupancy == 'foreign':
                    message = 'The paused cue changed during remeasurement. Your recording was kept.'
                    pending.update(status='blocked',error=message,metadataOperatorCue=True)
                    self.update(rollingQueue={'status':'held','reason':'paused-cue-changed'})
                    return message
                if occupancy == 'unverified':
                    return  # A missing deck read does not release this draft or admit another Load.
            redirect = pending.get('genreRedirectScope')
            stale_redirect = redirect and not genre_redirect.draft_authorized(redirect,self.state,self.folder)
            phase_scope = pending.get('genreTrajectoryScope')
            phase_current = not phase_scope or genre_trajectory.draft_authorized(phase_scope,self.state,self.folder)
            tail_current = ordinary_tail_draft_authorized(pending,self.state,self.folder)
            reserve = pending.get('timedReserveScope')
            reserve_current = not reserve or reserve['scope'] == timed_reserve_scope(self.state,self.folder)
            if (rolling and phase_current and tail_current and reserve_current and not stale_redirect
                    and cue_occupancy != 'revoked'
                    and timed_scope_matches(pending.get('timedScope'),self.state,self.folder)):
                recheck = pending.get('metadataRecheckId')
                if recheck and not unprotected_automatic_choice(self.state, pending, recheck, keep_siblings=True):
                    job = self.background_job
                    if job and job.revision == pending['id']:
                        job.timed_scope_revoked = True
                    if pending['status'] != 'blocked':
                        message = 'An operator choice changed during cue remeasurement. The queued choices were kept.'
                        pending.update(status='blocked',error=message)
                        self.event(message,'analysis',trackId=recheck)
                return
            # This draft contains only uncommitted automatic additions. The
            # already adopted prefix, exact pins, and operator revisions live
            # independently. The existing worker still owns any spare cleanup.
            replacement = None
            if stale_redirect:
                message = 'The genre direction changed before its draft was verified. The playing queue was kept.'
                receipt = self.state.get('genreRedirect') or {}
                committed = {row['id'] for row in self.state['order']}
                if (receipt.get('status')=='preparing' and receipt.get('requestId')==redirect['requestId']
                        and redirect['trackId'] not in committed):
                    self.state['genreRedirect'] = {**receipt, 'status':'cancelled'}
                replacement = self.remove_stale_scoped_choice(pending,'genreRedirectScope',message)
            elif not phase_current:
                message = ('The genre choices lost their current playback authority. The playing and cued recordings were kept.'
                           if rolling else 'Automatic queueing ended. The playing queue was kept.')
                replacement = self.remove_stale_scoped_choice(pending,'genreTrajectoryScope',message)
            elif not tail_current:
                message = 'The final-record lookup lost playback authority. The playing queue was kept.'
                replacement = self.remove_stale_scoped_choice(pending,'ordinaryTailScope',message)
            elif not reserve_current:
                message = 'The timed reserve request changed before verification. The playing queue was kept.'
                replacement = self.remove_stale_scoped_choice(pending,'timedReserveScope',message)
            elif cue_occupancy == 'revoked':
                message = 'The timed cue remeasurement lost playback authority. The playing queue was kept.'
                replacement = self.remove_stale_scoped_choice(pending,'pausedCueRecheck',message)
            elif not rolling:
                message = 'Automatic queueing ended. The playing queue was kept.'
            else:
                message = 'The timed queue direction or catalog changed. The playing queue was kept.'
            self.update(queuedUpdate=replacement,rollingQueue={'status':'ready'} if rolling else None,
                        backgroundAnalysis={'revision':pending['id'],'status':'cancelled','message':message})
            self.event(message,'queue')

    def remove_stale_scoped_choice(self, pending, field, message):
        # An operator can edit a queue that already contains a planner draft.
        # Refit the surviving picks from the committed route without the revoked picks.
        state = self.state
        targets = set(scoped_draft_ids(pending[field]))
        committed = [row['id'] for row in state['order']]
        pinned = targets & (set(state.get('setPins', ())) | set(state['setlist'].get('lockedIds', ())))
        if pending.get('source') != 'operator' and not pinned:
            return None
        prefix_count = max(len(pending['protectedIds']),state['index']+2)
        prefix = state['order'][:prefix_count]
        protected = [row['id'] for row in prefix]
        fixed_ids = set(protected) | set(pending['protectedIds'])
        removed = fixed_ids | (targets - set(committed) - pinned)
        tracks = [*prefix, *(row for row in pending['tracks'] if row['id'] not in removed)]
        ids = [row['id'] for row in tracks]
        tail_ids = set(ids[len(prefix):])
        sources = {tid: source for tid, source in pending.get('sourceById', {}).items()
                   if tid in tail_ids and tid not in targets}
        sources.update({track_id:'operator' for track_id in pinned & tail_ids if track_id not in committed})
        tempo_targets = [row for row in pending.get('tempoTargets') or () if row['trackId'] in ids] or None
        cue_choices = [row for row in pending.get('cueChoices') or () if row['trackId'] in ids] or None
        if ids == committed:
            return None
        transitions = pending.get('mixTransitions')
        if transitions:
            previous_edges = {(row.get('fromId'),row.get('toId')):row for row in transitions if isinstance(row,dict)}
            # Keep the accepted explicit edges. Background fitting chooses
            # a measured transition only for newly adjacent recordings.
            transitions = [previous_edges.get(pair) for pair in zip(ids,ids[1:])]
        try:
            if not state['active']:
                raise ValueError('The current run ended before the edited queue could be checked.')
            self.revise_queue(ids, pending['reason'], tempo_targets=tempo_targets, cue_choices=cue_choices,
                              preserve_prefix=len(prefix), source='operator')
            replacement = self.state['queuedUpdate']
            replacement.pop(field, None)
        except (BridgeError, ValueError):
            replacement = {'id':uuid.uuid4().hex, 'tracks':tracks, 'protectedIds':protected,
                           'status':'blocked', 'prepared':None, 'reason':pending['reason'], 'error':message,
                           'source':'operator', 'tempoTargets':tempo_targets, 'cueChoices':cue_choices}
        replacement.update(sourceById=sources, mixTransitions=transitions, standingStyle=pending.get('standingStyle'))
        return replacement

    def draft_playback_scope(self):
        state = self.state
        folder = (self.folder or {}).get('id')
        if (not state['active'] or not state.get('startedAt') or not folder
                or state['phase'] not in ('playing','mixing','loading')):
            return None
        return (state['id'], state['startedAt'], self._transport_generation, folder)

    def draft_failure_scope(self):
        playback = self.draft_playback_scope()
        state = self.state
        control = state['copilot']
        command = control.get('command') or {}
        if (not playback or self.cancel.is_set() or state['phase'] != 'playing'
                or not state.get('rollingQueue') or state.get('resumeBlocked')
                or control.get('mode') != 'leading' or control.get('held') or command.get('status') == 'pending'):
            return None
        return (*playback, state.get('agentDirection'), control.get('selectionEpoch'),
                command.get('id'), command.get('status'))

    def draft_preparation_misses(self):
        return self._draft_failure_ids if self._draft_failure_scope == self.draft_playback_scope() else ()

    def repair_failed_draft_track(self, pending, job, reason, progress):
        """Omit one conclusively failed, uncommitted planner pick from its live draft."""
        evidence = getattr(job,'exact_track_failure',None)
        scope = self.draft_failure_scope()
        state = self.state
        policy = state['setlist']
        if (not isinstance(evidence,tuple) or not scope or scope != getattr(job,'draft_failure_scope',None)
                or pending.get('metadataRecheckId') or pending.get('timedScope')
                or any(pending.get(field) for field in SCOPED_DRAFT_CHOICES)
                or not policy['allowReorder']):
            return False
        track_id, code = evidence
        committed = [row['id'] for row in state['order']]
        if (pending.get('sourceById',{}).get(track_id) != 'planner'
                or track_id in {*committed, *pending['protectedIds'], *state.get('setPins', ()), *policy['lockedIds']}):
            return False
        ids = [row['id'] for row in pending['tracks']]
        protected = min(len(committed),max(len(pending['protectedIds']),max(0,state['index'])+2))
        if (track_id not in ids or ids[:protected] != committed[:protected]
                or pending['protectedIds'] != committed[:len(pending['protectedIds'])]):
            return False
        rejected = pending['tracks'][ids.index(track_id)]
        observed = next((row for row in job.tracks if row['id'] == track_id),None)
        selection = rejected.get('engine',{}).get('selection_id')
        if not is_digest(selection) or not observed or observed.get('engine',{}).get('selection_id') != selection:
            return False
        kept = [tid for tid in ids if tid != track_id]
        if any(i>=len(kept) or kept[i]!=tid for i,tid in enumerate(ids) if tid in policy['lockedIds']):
            return False
        if code in ('limited-decoded-audio','recording-unavailable'):
            checked = self.availability.blocked(track_id)
            if not checked or checked['code'] != code or checked['reason'] != reason:
                return False
        failure = {'trackId':track_id,'title':rejected['title'],'code':code,'reason':reason}
        message = f"Skipping {rejected['title']}. Preparing the remaining queue."
        if kept == committed:
            self.update(queuedUpdate=None,rollingQueue={'status':'ready'},
                        backgroundAnalysis={**progress,'status':'cancelled','message':message})
        else:
            targets = [row for row in pending.get('tempoTargets') or () if row['trackId'] != track_id] or None
            choices = [row for row in pending.get('cueChoices') or () if row['trackId'] != track_id] or None
            try:
                self.revise_queue(kept,pending['reason'],tempo_targets=targets,cue_choices=choices,
                                  preserve_prefix=protected)
            except (BridgeError,ValueError,OSError):
                return False
            revised = state['queuedUpdate']
            revised.update(source=pending.get('source'),standingStyle=pending.get('standingStyle'),
                           sourceById={tid:source for tid,source in pending.get('sourceById',{}).items() if tid in kept},
                           skipped=[*pending.get('skipped',[]),failure])
            if pending.get('startId'):
                revised['startId'] = pending['startId']
            if pending.get('mixTransitions'):
                edges = {(row['fromId'],row['toId']):row for row in pending['mixTransitions'] if isinstance(row,dict)}
                revised['mixTransitions'] = [edges.get(edge) for edge in zip(kept,kept[1:])]
            staged = [tid for tid in pending.get('rollingTrackIds') or [pending.get('rollingTrackId')] if tid in kept]
            if staged:
                revised.update(rollingTrackId=staged[0],rollingTrackIds=staged)
            measured = {tid:row for tid,row in job.cache.items() if tid in kept}
            ready = self.fit_prepared_prefix(state,revised,measured,complete=True)
            self.update(rollingQueue={'status':'preparing'},
                        backgroundAnalysis={**progress,'revision':revised['id'],'status':'ready' if ready else 'queued',
                                            'message':message})
        self.analysis_cache.update(job.cache)
        self.analysis_cache.pop(track_id,None)
        self._draft_failure_ids = (*self.draft_preparation_misses(),track_id)[-32:]
        self._draft_failure_scope = self.draft_playback_scope()
        state['lastQueueRepair'] = {'id':uuid.uuid4().hex,'queueRevision':(state.get('queuedUpdate') or {}).get('id'),
            'previousRevision':pending['id'],'requestedIds':ids,'retainedIds':kept,'skipped':[failure],
            'at':time.time(),'basis':'exact-background-preparation-failure'}
        self.event(message,'queue-skipped',skipped=[failure])
        return True

    def suspend_background_preparation(self):
        suspend = getattr(self.background_job,'suspend',None)
        if callable(suspend):
            suspend()

    def playlist_spare_retry_guard(self, pending, todo):
        """Bind one possible decoder retry to this exact saved slot and live pair."""
        state = self.state
        playlist = self.fixed_playlist
        order = tuple(row['id'] for row in state['order'])
        pair = self.pair_decks
        if (not pending.get('playlistId') or pending.get('playlistStreamRetried') or len(todo)!=1
                or playlist is None or not playlist.owns(state) or not self.native_analysis
                or pair not in ((1,2),(2,1)) or not 0<=state['index']<len(order)
                or len(order)>=len(playlist.tracks) or pending['protectedIds']!=list(order)
                or tuple(row['id'] for row in pending['tracks'])!=playlist.ids[:len(order)+1]
                or not playlist.order_matches(state['order']) or not (state.get('executionPlan') or {}).get('applied')
                or not (state.get('analysis') or {}).get('fingerprint')):
            return None
        track = todo[0]
        saved = playlist.tracks[len(order)]
        selection = (saved.get('engine') or {}).get('selection_id')
        if (saved['id']!=track['id'] or not is_digest(selection)
                or (track.get('engine') or {}).get('selection_id')!=selection):
            return None
        active,incoming = pair
        reading = state.get('telemetry') or {}
        frames = {row['deck']:row for row in reading.get('decks',())}
        original = frames.get(incoming,{})
        if (frames.get(active,{}).get('id')!=order[state['index']] or frames[active].get('playing') is not True
                or original.get('playing') is not False or type(original.get('loaded')) is not bool):
            return None
        paused_clock = {'beat':original.get('beatPosition'),'position':original.get('position')}
        if original['loaded'] and not paused_cue_clock_matches(paused_clock['beat'],paused_clock['position'],paused_clock):
            return None
        track_id = track['id']

        def fingerprint():
            return (self.timed_play_retry_scope(),self._transport_generation,
                    (state.get('analysis') or {}).get('fingerprint'))

        scope = fingerprint()
        outgoing_id = order[state['index']]

        def authorize(*, reserve):
            current = state.get('queuedUpdate') or {}
            tracks = current.get('tracks') or ()
            retry_consumed = current.get('playlistStreamRetried') is True
            if (self.fixed_playlist is not playlist or not self.owns_timed_play_window(scope[0][0],pair)
                    or fingerprint()!=scope or current.get('id')!=pending['id']
                    or not self.queue_revision_authorized(current)
                    or not state.get('rollingQueue') or state.get('resumeBlocked') or state.get('cleanupPending')
                    or (state.get('cadenceControl') or {}).get('status')=='pending'
                    or (retry_consumed if reserve else not retry_consumed)
                    or tuple(row['id'] for row in state['order'])!=order
                    or current.get('protectedIds')!=list(order) or len(tracks)!=len(order)+1
                    or tracks[-1]['id']!=track_id or (tracks[-1].get('engine') or {}).get('selection_id')!=selection
                    or self.availability.blocked(track_id)):
                raise BridgeError('The saved playlist stream retry lost its exact playback authority. No repeat Load was sent.')

        def check(client=None, *, reserve=False, cutoff=None):
            with self.lock:authorize(reserve=reserve)
            if cutoff is not None and time.monotonic()>=cutoff:
                raise BridgeError('The saved playlist stream retry ran out of preparation time. No repeat Load was sent.')
            if client is None:
                return
            deadline = getattr(client,'native_deadline',None)
            if not callable(deadline) or cutoff is None:
                raise BridgeError('The saved playlist stream retry ran out of preparation time. No repeat Load was sent.')
            with deadline(min(cutoff,time.monotonic()+1.5)):
                self.require_paused_playlist_decks(client,prepare=True,playing_deck=active)
                if self.catalog.folder(client).get('id')!=playlist.folder['id']:
                    raise BridgeError('The saved playlist browser folder changed. No repeat Load was sent.')
                fresh = self.telemetry(client,clock_only=True)
                outgoing,cued = fresh['decks'][active-1],fresh['decks'][incoming-1]
                if (outgoing.get('id')!=outgoing_id or outgoing.get('playing') is not True
                        or cued.get('playing') is not False or cued.get('loaded') is not original['loaded']
                        or cued.get('id')!=original.get('id')
                        or original['loaded'] and not paused_cue_clock_matches(cued.get('beatPosition'),cued.get('position'),paused_clock)
                        or abs(number(fresh.get('crossfader'),0,1)-deck_rotation.crossfader_end(active))>.02):
                    raise BridgeError('The playlist playback decks or cue changed. No repeat Load was sent.')
                if self.recording_preparation_runway(outgoing['id'],outgoing)<16 or time.monotonic()>=cutoff:
                    raise BridgeError('The saved playlist stream retry ran out of preparation time. No repeat Load was sent.')
            with self.lock:
                authorize(reserve=reserve)
                if reserve:
                    state['queuedUpdate']['playlistStreamRetried']=True
                    self.analysis_cache.pop(track_id,None)
                    self.event('Retrying the same saved playlist recording after the isolated deck cleared.','analysis',
                               stage='playlist-stream-retry',trackId=track_id,playlistPosition=len(order)+1)
        return check

    def service_background(self,client,seconds_available):
        """One bounded analysis slice between clock reads, never during a mix."""
        if message := self.retire_stale_queue_revision():
            raise PausedMetadataCueChanged(message)
        with self.lock:
            queued = self.state.get('queuedUpdate')
            q = copy.deepcopy({key: value for key, value in queued.items()
                               if key not in ('prepared', 'partialPrepared')}) if queued else None
        job=self.background_job
        if seconds_available<12:
            self.suspend_background_preparation()
        revoked = job and getattr(job,'timed_scope_revoked',False) is True
        if job and (revoked or not q or job.revision!=q['id']):
            if seconds_available<12:return
            self.analysis_cache.update(job.cache)
            try:job.close(client)
            except (BridgeError,OSError,ValueError):
                self.remember_cleanup_failure('background',job)
                raise
            self.background_job=None
            if revoked and q and q['id']==job.revision:
                with self.lock:
                    current = self.state.get('queuedUpdate') or {}
                    if current.get('id')==job.revision and current['status']=='analyzing':
                        current['status']=q['status']='needs-analysis'
            job=None
        if not q or q.get('quick') or q['status'] not in ('needs-analysis','analyzing','ready'):return
        with self.lock:
            if (self.state.get('queuedUpdate') or {}).get('id') != q['id'] or not self.queue_revision_authorized(q):return
        restriction=preview_failure(self.availability,q['tracks'])
        if (restriction and job and job.error
                and preview_failure(self.availability,q['tracks'],job.error) is None):
            # A separately known preview cannot turn an uncertain Load/decode
            # failure into permission to replay the other pending operations.
            restriction=None
        if restriction:
            # Only the sole worker can retire an existing analysis owner. A
            # failed cleanup still latches and stops scheduling before repair.
            if job:
                if seconds_available<12:return
                self.analysis_cache.update(job.cache)
                try:job.close(client)
                except (BridgeError,OSError,ValueError):
                    self.remember_cleanup_failure('background',job);raise
                self.background_job=None;job=None
            failure=restriction
            try:
                with self.lock:
                    self.check()
                    s=self.snapshot();latest=s.get('queuedUpdate')
                    if not latest or latest['id']!=q['id'] or not self.queue_revision_authorized(latest):return
                    # A continuation belongs to the explicit running set.
                    # Stopped/manual/off states cannot acquire this authority.
                    if (not s.get('active') or s.get('phase')!='playing' or s.get('resumeBlocked')
                            or s.get('copilot',{}).get('mode')=='off'):
                        raise QueueEligibilityHeld(failure)
                    protected=min(len(s['order']),max(len(q.get('protectedIds',[])),max(0,s['index'])+2))
                    if [t['id'] for t in q['tracks'][:protected]]!=[t['id'] for t in s['order'][:protected]]:
                        raise QueueEligibilityHeld({**failure,'reason':failure['reason']+' The prepared queue prefix changed; no repair was applied.'})
                    omission=preview_tail(self.availability,{**s,'tempoTargets':q.get('tempoTargets')},q['tracks'],protected)
                    if omission is None:return
                    self.revise_queue(omission['retainedIds'],reason=skipped_message(omission['skipped']),
                                      tempo_targets=omission['tempoTargets'],preserve_prefix=protected)
                    revised=self.state['queuedUpdate']
                    revised.update(sourceById={tid:source for tid,source in q.get('sourceById',{}).items() if tid in omission['retainedIds']},
                        skipped=copy.deepcopy(q.get('skipped',[]))+copy.deepcopy(omission['skipped']),
                        standingStyle=copy.deepcopy(q.get('standingStyle',getattr(self,'standing_style',None))))
                    if q.get('startId'):revised['startId']=q['startId']
                    if q.get('timedScope'):
                        revised['timedScope']=q['timedScope']
                    retained=[tid for tid in q.get('rollingTrackIds', [q.get('rollingTrackId')])
                              if tid in omission['retainedIds']]
                    if retained:revised.update(rollingTrackId=retained[0],rollingTrackIds=retained)
                    if q.get('metadataRecheckId') in retained:
                        revised['metadataRecheckId'] = q['metadataRecheckId']
                        if q.get('pausedCueRecheck'):
                            revised['pausedCueRecheck'] = q['pausedCueRecheck']
                    receipt={'id':uuid.uuid4().hex,'queueRevision':revised['id'],'previousRevision':q['id'],
                        'requestedIds':[t['id'] for t in q['tracks']],'retainedIds':omission['retainedIds'],
                        'skipped':copy.deepcopy(omission['skipped']),'at':time.time(),'basis':'known-provider-preview-only'}
                    self.state['lastQueueRepair']=receipt
                    self.update(backgroundAnalysis={'revision':revised['id'],'status':'queued',
                        'message':skipped_message(omission['skipped']),'completed':0,'total':len(revised['tracks'])-protected,
                        'decks':[],'operations':0,'audioSaved':False})
                    self.event(skipped_message(omission['skipped']),'queue-skipped',skipped=omission['skipped'])
                    return  # Preparation resumes in the next bounded slice.
            except QueueEligibilityHeld as exc:failure=exc.failure
            except (BridgeError,ValueError,OSError) as exc:
                failure={**restriction,'reason':restriction['reason']+' The remaining queue could not be fitted: '+str(exc)}
            with self.lock:
                if (self.state.get('queuedUpdate') or {}).get('id')==q['id']:
                    self.state['queuedUpdate'].update(status='blocked',error=failure['reason'],failure=copy.deepcopy(failure))
            self.update(backgroundAnalysis={'revision':q['id'],'status':'blocked','message':failure['reason'],
                        'failure':copy.deepcopy(failure),'completed':0,'total':0,'decks':[],'operations':0,'audioSaved':False})
            return
        if q['status']=='ready':
            self.suspend_background_preparation()
            return
        if not self.native_analysis:
            message = 'Automatic spare-deck preparation is unavailable on this backend.'
            with self.lock:
                current = self.state.get('queuedUpdate')
                if current and current['id'] == q['id']:
                    current.update(status='blocked', error=message)
                    self.update(backgroundAnalysis={'revision': q['id'], 'status': 'blocked', 'message': message})
            return
        if not job:
            if seconds_available<12:return
            self.verify_preparation_quarantine(client)
            with self.lock:
                if (self.state.get('queuedUpdate') or {}).get('id') != q['id'] or not self.queue_revision_authorized(q):return
                existing = {track['id'] for track in (self.state.get('analysis') or {}).get('tracks', [])}
                fresh_ids = fresh_queue_recording_ids(q)
                todo = [track for track in q['tracks'] if track['id'] not in existing or track['id'] in fresh_ids]
                opening_decode = self._first_successor_decode
                self._first_successor_decode = None
                self.background_job=job=BackgroundAnalysis(self,q['id'],todo,self.analysis_cache)
                if q.get('playlistId'):
                    job.playlist_retry_guard=self.playlist_spare_retry_guard(q,todo)
                if (opening_decode is not None and len(todo)==1 and todo[0]['id'] in fresh_ids
                        and opening_decode.authorized(self,q['id'],todo[0])):
                    job.opening_decode_reuse = opening_decode
                job.draft_failure_scope=self.draft_failure_scope()
                if automatic_queue_revision(q) or q.get('playlistId'):
                    def authorize():
                        try:self.require_queue_revision(job.revision)
                        except TimedRefillRevoked:
                            job.timed_scope_revoked=True
                            raise
                    job.authorize=authorize
                self.state['queuedUpdate']['status']='analyzing'
            self.event(f'Preparing {len(todo)} upcoming recordings on isolated decks C/D.','analysis')
        with self.lock:
            previous = (self.state.get('backgroundAnalysis') or {}).get('message')
        try:
            if automatic_queue_revision(q) or q.get('playlistId'):self.require_queue_revision(job.revision)
            catalog=self.catalog_job
            if (catalog and not catalog.done
                    and (isinstance(getattr(catalog,'timed_scope',None),tuple)
                         or isinstance(getattr(catalog,'trajectory_scope',None),tuple))
                    and not job.navigation_idle()):
                catalog.resume_search()
            job.step(client,seconds_available)
            if automatic_queue_revision(q) or q.get('playlistId'):self.require_queue_revision(job.revision)
        except TimedRefillRevoked:
            job.timed_scope_revoked=True
            if message := self.retire_stale_queue_revision():
                raise PausedMetadataCueChanged(message)
            return  # The next slice drains this exact owned spare job before new work.
        except (BridgeError,ValueError,OSError) as exc:job.error=str(exc);job.done=True
        if getattr(job,'timed_scope_revoked',False) is True:return
        progress=job.snapshot();self.update(backgroundAnalysis=progress)
        if progress['message']!=previous:self.event(progress['message'],'analysis')
        if not job.done:
            if seconds_available >= 16 and job.result:
                self.publish_prepared_prefix(job)
            return
        if seconds_available < 12:
            return
        self.analysis_cache.update(job.cache)
        cleanup_failed=False
        fitting=False
        try:
            try:job.close(client)
            except (BridgeError,OSError,ValueError):
                cleanup_failed=True
                self.remember_cleanup_failure('background',job)
                raise
            finally:
                # The deck ownership displayed before cleanup is stale after
                # a successful unload, including when the queue itself failed.
                progress=job.snapshot()
            if job.error:raise BridgeError(job.error)
            with self.lock:
                s=self.snapshot();q=s.get('queuedUpdate')
                if not q or q['id']!=job.revision or not self.queue_revision_authorized(q):return
                protected=min(len(s['order']),max(len(q['protectedIds']),max(0,s['index'])+2))
                fitting=True
                checked_tracks, prepared = self.fit_background_tracks(s, q, q['tracks'], job.result, protected)
                fitting=False
                self.verify_analysis_receipts(prepared['analysis'])
                # snapshot() owns a deep copy. Publish its checked recording
                # facts with the verified plan, or adoption keeps stale catalog
                # tempo/key and the incoming-deck guard correctly stops playback.
                self.state['queuedUpdate'].update(status='ready',prepared=prepared,tracks=checked_tracks)
                self.state['queuedUpdate'].pop('error',None);self.state['queuedUpdate'].pop('failure',None)
                self.state['queuedUpdate'].pop('endMarkerMissId',None)
                checked={t['id']:t for t in checked_tracks}
                self.state['candidates']=[copy.deepcopy(checked.get(t['id'],t)) for t in self.state['candidates']]
                self.event('Upcoming tracks verified. Local measured cue fitting is ready for the next safe handoff; no extra AI request.','queue-ready')
                self.update(backgroundAnalysis={**progress,'status':'ready','message':'Upcoming tracks ready for a safe handoff.'})
        except (BridgeError,ValueError,OSError) as exc:
            quarantined = self.verify_preparation_quarantine(client) if cleanup_failed else ()
            with self.lock:
                if (self.state.get('queuedUpdate') and self.state['queuedUpdate']['id']==job.revision
                        and self.queue_revision_authorized(self.state['queuedUpdate'])):
                    pending=self.state['queuedUpdate']
                    if not cleanup_failed and self.repair_failed_draft_track(pending,job,str(exc),progress):
                        return
                    failure=preview_failure(self.availability,pending['tracks'],str(exc))
                    pending.update(status='blocked',error=str(exc))
                    self.state['queuedUpdate'].pop('failure',None)
                    miss=getattr(job,'catalog_miss',None)
                    scan_miss=getattr(job,'analysis_miss',None)
                    end_marker_miss=getattr(job,'end_marker_miss',None)
                    duration_miss=getattr(job,'duration_miss',None)
                    exact_load_miss=getattr(job,'exact_load_miss',None)
                    pending = self.state['queuedUpdate']
                    pending.pop('endMarkerMissId', None)
                    pending.pop('durationMissId', None)
                    pending.pop('exactLoadMissId', None)
                    pending.pop('measuredFitMissId', None)
                    pending.pop('measuredFitBasis', None)
                    staged_ids = pending.get('rollingTrackIds') or [pending.get('rollingTrackId')]
                    fit_miss = None
                    if fitting and isinstance(exc,tempo_planner.TempoRouteError):
                        rejected = exc.track['id']
                        if any(row['id'] == rejected for row in job.result):
                            fit_miss = rejected
                    elif (fitting and not self.state.get('entryCadence') and isinstance(exc,ValueError)
                          and len(staged_ids)==1):
                        fit_miss = staged_ids[0]
                    if not unprotected_automatic_choice(self.state,pending,fit_miss,keep_siblings=True):
                        fit_miss = None
                    recheck = pending.get('metadataRecheckId')
                    if recheck:
                        for field in ('catalogMissId','analysisMissId','measuredFitMissId','metadataMissId'):
                            pending.pop(field,None)
                        if not cleanup_failed and recheck in (miss,scan_miss,end_marker_miss,duration_miss,fit_miss,exact_load_miss):
                            pending['metadataMissId'] = recheck
                    else:
                        if not cleanup_failed and miss and miss in staged_ids:
                            pending['catalogMissId']=miss
                        if quarantined:
                            parked = {row.get('selectionId') for row in self.state['cleanupPending']['analysis']
                                      if row.get('identityChanged')}
                            rejected = [track['id'] for track in pending['tracks']
                                        if track['id'] in staged_ids
                                        and (track.get('engine') or {}).get('selection_id') in parked]
                            if len(rejected) == 1:
                                pending['analysisMissId'] = rejected[0]
                        elif not cleanup_failed and scan_miss and scan_miss in staged_ids:
                            pending['analysisMissId']=scan_miss
                        elif (not cleanup_failed and isinstance(end_marker_miss,str) and end_marker_miss in staged_ids
                                and pending.get('sourceById', {}).get(end_marker_miss)=='planner'):
                            pending['endMarkerMissId']=end_marker_miss
                        if (not cleanup_failed and isinstance(duration_miss,str) and duration_miss in staged_ids
                                and pending.get('sourceById',{}).get(duration_miss)=='planner'):
                            pending['durationMissId']=duration_miss
                        if not cleanup_failed and isinstance(exact_load_miss,str) and exact_load_miss in staged_ids:
                            pending['exactLoadMissId']=exact_load_miss
                        if not cleanup_failed and fit_miss:
                            pending['measuredFitMissId'] = fit_miss
                    if failure:self.state['queuedUpdate']['failure']=failure
            self.update(backgroundAnalysis={**progress,'status':'blocked','message':str(exc)})
            self.event('Background preparation held: '+str(exc),'analysis')
            if quarantined:
                self.event('The paused preparation deck is isolated for inspection. Playback continues on the verified A/B pair.', 'analysis')
            elif cleanup_failed:
                raise  # Unconfirmed isolation still stops scheduling.
        finally:self.background_job=None

    def retry_background(self):
        with self.lock:
            q=self.state.get('queuedUpdate')
            if not q or q['status']!='blocked' or not self.state['active']:
                raise ValueError('There is no blocked background job in the running set. Use Prepare set while paused.')
            q.update(id=uuid.uuid4().hex,status='needs-analysis');q.pop('error',None);q.pop('failure',None)
            q.pop('endMarkerMissId', None)
            q.pop('durationMissId', None)
            q.pop('exactLoadMissId', None)
            q.pop('measuredFitMissId', None)
            q.pop('measuredFitBasis', None)
            q.pop('metadataMissId', None)
            self.event('Background analysis retry requested. Playback keeps priority.','analysis')
            return self.snapshot()

    def adopt_queue(self,index, *, expected_revision=None):
        """Commit a ready revision at the worker's safe boundary."""
        with self.lock:
            q=self.state.get('queuedUpdate')
            if not q or q['status']!='ready' or not self.queue_revision_authorized(q):return None
            if expected_revision is not None and q['id'] != expected_revision:
                return None
            old=self.state['order'];order=q.get('partialTracks') or q['tracks'];protected=max(index+1,len(q['protectedIds']))
            try:
                for track in order[protected:]:self.availability.require_track(track)
            except ProviderPreviewRestricted as exc:
                q.update(status='blocked',error=str(exc));q.pop('failure',None)
                failure=preview_failure(self.availability,order[protected:],str(exc))
                if failure:q['failure']=failure
                return None
            if [t['id'] for t in order[:protected]]!=[t['id'] for t in old[:protected]]:
                q['status']='needs-review';return None
            track_ids=[t['id'] for t in order]
            startup=self.state.get('startup') or {}
            appended=len(order)>len(old) and track_ids[:len(old)]==[t['id'] for t in old]
            provenance=({'startupId':startup['id']} if appended and startup.get('id') and startup.get('status')=='ready'
                        and startup.get('playingAt') and startup['playingAt']==self.state.get('startedAt') else {})
            if q.get('quick'):
                if self.state['mixStyle']!='quick':
                    q['status']='needs-review';return None
                if q.get('timedReserveScope') and not self.queue_revision_authorized(q):
                    return None
                sources={**self.state['setlist'].get('sourceById',{}),**q.get('sourceById',{})}
                self.state['setlist']['sourceById']={tid:sources.get(tid,'operator') for tid in track_ids}
                self.update(order=copy.deepcopy(order),queuedUpdate=None,
                            lastQueueApplication={'queueRevision':q['id'],'planId':None,
                                                  'trackIds':track_ids,'appliedAt':time.time(),**provenance})
                self.event('Quick queue revision adopted. Playing cue preserved.','queue-applied')
                return copy.deepcopy(order),None
            prepared=copy.deepcopy(q.get('partialPrepared') or q['prepared']);self.verify_analysis_receipts(prepared['analysis'])
            if q.get('playlistDeparture'):
                current_plan = self.state['executionPlan']
                fitted = prepared['executionPlan']
                boundary = len(old)-1
                if (index>=boundary or self.playlist_departure_scope(order,solo=True)!=q['playlistDeparture']
                        or fitted['orderIds']!=track_ids or fitted['selections'][:len(old)]!=current_plan['selections']
                        or fitted['transitions'][:boundary]!=current_plan['transitions']
                        or fitted['tempoSchedule'][:boundary]!=current_plan['tempoSchedule'][:boundary]
                        or fitted['tempoSchedule'][boundary]['trackId']!=current_plan['tempoSchedule'][boundary]['trackId']
                        or fitted['tempoSchedule'][boundary]['fromBpm']!=current_plan['tempoSchedule'][boundary]['fromBpm']):
                    q.update(status='blocked',error='The protected playlist arrival or earlier mix changed. Its tempo was kept.')
                    return None
            if q.get('timedReserveScope') and not self.queue_revision_authorized(q):
                return None
            remaining = None
            if q.get('partialTracks'):
                committed_ids = [t['id'] for t in order]
                remaining = {**q, 'status': 'analyzing', 'protectedIds': committed_ids}
                remaining.pop('partialTracks', None)
                remaining.pop('partialPrepared', None)
                staged_ids = q.get('rollingTrackIds') or [q.get('rollingTrackId')]
                outstanding = [track_id for track_id in staged_ids if track_id and track_id not in committed_ids]
                remaining.pop('rollingTrackIds', None)
                remaining.pop('rollingTrackId', None)
                if outstanding:
                    remaining['rollingTrackId'] = outstanding[0]
                    if len(outstanding) > 1:
                        remaining['rollingTrackIds'] = outstanding
                outstanding_ids = {row['id'] for row in q['tracks']} - set(committed_ids)
                for field in SCOPED_DRAFT_CHOICES:
                    scope = remaining.get(field)
                    if scope:
                        kept_scope = retain_scoped_draft(scope,outstanding_ids)
                        if kept_scope:
                            remaining[field] = kept_scope
                        else:
                            remaining.pop(field,None)
                if remaining.get('metadataRecheckId') not in outstanding:
                    remaining.pop('metadataRecheckId',None)
                    remaining.pop('pausedCueRecheck',None)
            # Which of the planner's window choices were used is a receipt, not set state.
            windows=prepared.pop('cueChoices',None)
            plan=prepared['executionPlan'];plan['applied']=True
            sources={**self.state['setlist'].get('sourceById',{}),**q.get('sourceById',{})}
            self.state['setlist']['sourceById']={t['id']:sources.get(t['id'],'planner') for t in order}
            self.state.update(order=copy.deepcopy(order),**prepared,mixPlans=plan['transitions'],queuedUpdate=remaining,
                              lastQueueApplication={'queueRevision':q['id'],'planId':plan.get('id'),
                                                    'trackIds':track_ids,'appliedAt':time.time(),**provenance,
                                                    **({'cueChoices':windows} if windows else {})},
                              tempoTargets=copy.deepcopy(prepared['analysis'].get('tempoTargets')))
            self.event('Prepared queue revision adopted at the handoff. Playing cue preserved.','queue-applied')
            return copy.deepcopy(order),copy.deepcopy(plan)

    def final_preparation_runway(self, track, index, current):
        """Time to prepare a staged continuation on the existing recording."""
        with self.lock:
            if self.state['copilot']['mode']=='off':return 0
            queued=self.state.get('queuedUpdate') or {}
            tracks=queued.get('tracks',[])
            staged=(queued.get('status') in ('needs-analysis','analyzing','ready')
                    and len(tracks)>index+1 and tracks[index]['id']==track['id']
                    and self.queue_revision_authorized(queued))
            fit_miss = automatic_measured_fit_miss(self.state) if self.queue_revision_authorized(queued) else None
            rolling_status = (self.state.get('rollingQueue') or {}).get('status')
            rolling=(dj_settings.lead(self.state)=='all' and (self.state['setlist']['allowReorder'] or self.active_playlist_id)
                     and (rolling_status in ('ready','preparing','searching')
                          or (rolling_status=='held' and fit_miss is not None)))
            quarantined = self.quarantined_preparation_decks()
            if self.state.get('resumeBlocked') and not quarantined:
                return 0
            replaceable = (queued.get('catalogMissId') or automatic_scan_miss(self.state) or fit_miss
                           or (self.state.get('entryCadence') and queued.get('analysisMissId')))
            if recheck := queued.get('metadataRecheckId'):
                replaceable = recheck == queued.get('metadataMissId') == automatic_scan_miss(self.state)
            elif quarantined:
                replaceable = len(quarantined) == 1 and (replaceable or queued.get('analysisMissId'))
            if not staged and not (rolling and (not queued or replaceable)):
                return 0
            return self.recording_preparation_runway(track['id'],current)

    def recording_preparation_runway(self, track_id, current):
        """Physical playback runway independent of the queue status."""
        with self.lock:
            # Native console controls can temporarily omit duration during
            # background waveform work. Replay-verified analysis for this
            # exact recording remains valid when that optional read drops.
            measured=next((row.get('duration') for row in (self.state.get('analysis') or {}).get('tracks',[])
                           if row['id']==track_id),None)
        position=current.get('position')
        if type(position) not in (int,float) or not math.isfinite(position) or position<0:
            return 0
        native_ms=(current.get('controls') or {}).get('durationMs')
        native=native_ms/1000 if type(native_ms) in (int,float) else None
        durations=[value for value in (native,measured)
                   if type(value) in (int,float) and math.isfinite(value) and value>0]
        if not durations:
            return 0
        # Leave a margin for tempo adjustment and the last native readbacks.
        return max(0,(min(durations)-position)/1.08-4)

    def remove_from_setlist(self, track_id):
        # Apply through the same handoff boundary as other queue revisions. The
        # current and silent cued decks remain with the audio worker.
        with self.lock:
            s=self.snapshot()
            queued=s.get('queuedUpdate') or {}
            current=s['order']
            planned=queued.get('tracks') or current
            if not isinstance(track_id,str) or not any(t['id']==track_id for t in planned):
                raise ValueError('Choose an existing recording in the queue.')
            if track_id in s['setlist'].get('lockedIds',[]):
                raise ValueError('Unlock the recording before removing it.')
            audible=s['active'] or any(d.get('playing') for d in (s.get('telemetry') or {}).get('decks',[]))
            if audible:
                protected=current[:max(0,s['index'])+2]
                if track_id in {t['id'] for t in protected}:
                    raise ValueError('The current and cued tracks are protected.')
                if not s['active'] or s['phase'] not in ('playing','mixing','loading'):
                    raise ValueError('Return to the scheduled set before changing its upcoming tracks.')
            retained=[t['id'] for t in planned if t['id']!=track_id]
            if len(retained)<2:
                raise ValueError('Keep at least two tracks in the set.')
            reason='Operator removed a future recording from the set.'
            self.revise_queue(retained,reason=reason,source='operator')
            if audible:
                revision=self.state['queuedUpdate']
                revision.setdefault('sourceById',{}).update({tid:src for tid,src in queued.get('sourceById',{}).items() if tid in retained})
                if queued.get('startId') in retained:
                    revision['startId']=queued['startId']
            self.event(reason,'setlist')
            return self.snapshot()

    def edit_setlist(self, operation, track_id=None, value=None, ids=None):
        """Edit the queue without issuing audio commands."""
        if operation=='remove':
            return self.remove_from_setlist(track_id)
        with self.lock:
            if self.state['active'] or any(d.get('playing') for d in (self.state.get('telemetry') or {}).get('decks',[])):
                raise ValueError('Stop the set before editing its order or locks.')
            if self.active_playlist_id is not None:
                raise ValueError('Start a fresh set to edit the saved playlist order or locks.')
            policy=copy.deepcopy(self.state.get('setlist',{'allowReorder':True,'lockedIds':[],'sourceById':{}}))
            current=[t['id'] for t in self.state['order']]
            if operation=='allow-reorder':
                if type(value) is not bool:raise ValueError('Reorder preference must be on or off.')
                policy['allowReorder']=value
                message='Planner reordering is on.' if value else 'Planner reordering is off. Manual moves are still available.'
            elif operation=='lock':
                if track_id not in current or type(value) is not bool:raise ValueError('Choose an existing track and a lock state.')
                locked=set(policy['lockedIds']);locked.add(track_id) if value else locked.discard(track_id)
                policy['lockedIds']=[i for i in current if i in locked]
                message='Track position locked.' if value else 'Track position unlocked.'
            elif operation=='reorder':
                if not isinstance(ids,list) or len(ids)!=len(current) or any(not isinstance(i,str) for i in ids) or set(ids)!=set(current):
                    raise ValueError('Manual reordering must preserve every track exactly once.')
                result=self.plan(ids,self.state['secondsPerTrack'],self.state['excerptBars'],self.state.get('maxTempoShift',8),self.state['mixStyle'],source='operator',quick_blend_seconds=self.state.get('quickBlendSeconds'),use_mix_cadence=self.state.get('useMixCadence',False))
                self.update(message='Setlist reordered. Analyze this order again before planning the mix.')
                return self.snapshot()
            else:raise ValueError('Unknown setlist edit.')
            self.update(setlist=policy,message=message)
            self.event(message,'setlist')
            return self.snapshot()

    def set_reorder_preference(self, value):
        """Future planner policy only. Never rewrite an accepted audio plan."""
        if type(value) is not bool:raise ValueError('Reorder preference must be on or off.')
        with self.lock:
            if self.active_playlist_id is not None:return self.snapshot()
            policy=copy.deepcopy(self.state.get('setlist',{'allowReorder':True,'lockedIds':[],'sourceById':{}}))
            policy['allowReorder']=value
            self.update(setlist=policy)
            return self.snapshot()

    def prepare_analysis(self, entry_cadence=_UNSET_ENTRY_CADENCE):
        """Preload and verify full-track numerical features while paused."""
        if self.analysis_backend is None and not self.native_analysis:
            raise ValueError('This session has no measured analysis adapter.')
        snapshot=self.snapshot()
        if entry_cadence is _UNSET_ENTRY_CADENCE:
            snapshot['secondsPerTrack'],entry_cadence=dj_settings.mix_entry_timing(snapshot)
        entry_cadence = validate_entry_cadence(entry_cadence)
        if snapshot['mixStyle']!='phrase':
            raise ValueError('Choose genre-aware EQ mixing to prepare measured cue candidates.')
        order=validate_order([t['id'] for t in snapshot['order']],snapshot['candidates'],snapshot.get('maxTempoShift',8),snapshot['secondsPerTrack'],snapshot.get('tempoTargets'))
        def work(client):
            before=client.status()
            if before['automix'] or any(d['playing'] for d in before['decks']):
                raise BridgeError('Pause both decks and turn Automix off before preparing analysis.')
            self.update(analysis=None, aiReview=None, executionPlan=None, preparationSelection=None,
                        secondsPerTrack=snapshot['secondsPerTrack'],
                        entryCadence=None, entryCadenceAnchor=0, entryCadenceRevision=None)
            checked=[];candidates={};skipped=[];bass_alternatives={}
            def omit(track,exc,code):
                if code!=PREVIEW_ONLY:self.availability.record(track['id'],code,str(exc))
                if not snapshot.get('setlist',{}).get('allowReorder',True) or snapshot.get('setlist',{}).get('lockedIds'):
                    raise BridgeError(str(exc)+' The locked order is unchanged.')
                skipped.append({'trackId':track['id'],'reason':str(exc),'code':code})
                self.event(f'Skipped {track["title"]}: '+str(exc),'unavailable',trackId=track['id'])
            for i,track in enumerate(order):
                self.update(message=f'Analyzing {i+1} of {len(order)} · {track["title"]}. Audio stays paused.')
                try:checked_track = self.analyze_deck(client,track,1)
                except ProviderPreviewRestricted as exc:
                    omit(track,exc,PREVIEW_ONLY);continue
                except RecordingUnavailable as exc:
                    omit(track,exc,'recording-unavailable');continue
                except NativeStreamRejected as exc:
                    if not entry_cadence:
                        raise
                    omit(track,exc,'native-stream-rejected');continue
                evidence = self._analysis_report([checked_track])['tracks'][0]
                waveform_ready = bool(evidence.get('energyMap')) and self._waveform(checked_track['id'], evidence, checked_track['engine']['selection_id'])
                if not waveform_ready:
                    # A new decode can differ from a previously verified buffer.
                    # Refresh both maps together rather than comparing a new
                    # waveform against stale features for the entire timeout.
                    self.update(message=f'Scanning audio {i+1} of {len(order)} · {track["title"]}. Checking complete decoding.')
                    sound_end = next((p['seconds'] for p in evidence['points'] if p['label']=='realEnd'), None)
                    scan_features = self.analysis_backend.scan_track if self.analysis_backend is not None else scan_track
                    scan_features(client, checked_track, sound_end, check=self.check, wait=self.sleep)
                    evidence=self._analysis_report([checked_track])['tracks'][0]
                    self.update(message=f'Preparing detailed waveform · {track["title"]}. Audio stays paused.')
                    self._scan_waveform(client, checked_track, evidence)
                self.update(message=f'Mapping musical entry and exit candidates · {track["title"]}. Audio stays paused.')
                options = {'timed':True} if entry_cadence else {}
                if not entry_cadence and snapshot['secondsPerTrack']>=dj_settings.MIX_CADENCE_SECONDS['measured'] and checked:
                    prior_id = checked[-1]['id']
                    options['bass_predecessor'] = (prior_id, candidates[prior_id])
                try:
                    candidates[track['id']]=self.measure_cues(client,checked_track,evidence,
                        checked[0]['bpm'] if checked else checked_track['bpm'],snapshot['secondsPerTrack'],
                        **options)
                except cue_planner.LimitedAudio as exc:
                    omit(track,exc,'limited-decoded-audio');continue
                measured = candidates[track['id']]
                if measured and measured[-1].get('bassMatchFromTrackId'):
                    bass_alternatives[track['id']] = measured.pop()
                checked.append(checked_track)
                self.availability.verified(track['id'])
            if len(checked)<2:
                raise BridgeError('Fewer than two full recordings are available for this mix. '+ ' '.join(t['reason'] for t in skipped))
            targets=snapshot.get('tempoTargets')
            if skipped and targets:
                targets=[r for r in targets if r['trackId'] in {t['id'] for t in checked}]
            validate_order([t['id'] for t in checked],checked,snapshot.get('maxTempoShift',8),snapshot['secondsPerTrack'],targets)
            report=self._analysis_report(checked)
            for row in report['tracks']:
                if row['id'] in bass_alternatives:
                    row['bassCueAlternative']=bass_alternatives[row['id']]
            original={t['id']:t for t in order}
            if any(abs(a['bpm']/original[a['id']]['bpm']-1)>.02 or a.get('camelot')!=original[a['id']].get('camelot') for a in checked):
                # Every cue above already uses this measured metadata. The
                # filtered order has just passed the tempo-route validator, so
                # restarting the whole analysis would repeat identical work.
                self.event('Native tempo or key refined the selection. The measured order remains within its mixing limits.','analysis-metadata')
            report=cue_planner.attach_candidates(report,candidates,snapshot['secondsPerTrack'],checked[0]['bpm'],targets,snapshot.get('maxTempoShift',8))
            prepared = {}
            if entry_cadence:
                source = 'Local measured timed-set preparation'
                seed = {**snapshot, 'entryCadence':entry_cadence, 'entryCadenceAnchor':0,
                        'entryCadenceRevision':None, 'rollingQueue':True, 'analysis':report,
                        'executionPlan':{'orderIds':[], 'targetBpm':report['targetBpm']},
                        'aiReview':{'decision':'propose', 'secondsBetweenEntries':snapshot['secondsPerTrack'],
                                    'selections':[], 'transitions':[]}}
                prepared = cue_planner.complete_background_queue(seed, checked, [],
                            'Verified opening buffer; select later recordings during playback.', 0, tempo_targets=targets)
                report = prepared.pop('analysis')
                self.verify_analysis_receipts(report)
                prepared['aiReview']['source'] = source
                plan = cue_planner.compile_plan(prepared['aiReview'], report, checked, snapshot['secondsPerTrack'], snapshot['mixStyle'])
                for i in range(2):
                    try:
                        self.prepare_deck(client,checked[i],i+1,plan['tempoSchedule'][i]['fromBpm'],cue=plan['selections'][i])
                    except TrackMetadataChanged as exc:
                        measured = {**seed, 'order':checked, 'analysis':report, 'aiReview':prepared['aiReview'],
                                    'executionPlan':{**plan, 'applied':True}, 'tempoTargets':targets}
                        checked, prepared = self.refresh_key_plan(measured, exc.track, i)
                        report = prepared.pop('analysis')
                        prepared['aiReview']['source'] = source
                        plan = cue_planner.compile_plan(prepared['aiReview'], report, checked,
                                                        snapshot['secondsPerTrack'], snapshot['mixStyle'])
                        self.prepare_deck(client,checked[i],i+1,plan['tempoSchedule'][i]['fromBpm'],
                                          cue=plan['selections'][i],checked=exc.track)
                plan['applied'] = True
                prepared.update(executionPlan=plan, mixPlans=plan['transitions'], entryCadence=entry_cadence,
                                entryCadenceAnchor=0,entryCadenceRevision=None)
            else:
                estimate=tempo_planner.estimate(checked,snapshot['secondsPerTrack'],snapshot.get('maxTempoShift',8),targets)
                for i in range(2):self.prepare_deck(client,checked[i],i+1,estimate[i]['fromBpm'])
            self.execute(client, Action('set_crossfader', args=(0,)))
            self.telemetry(client)
            count=sum(len(t['cueCandidates']) for t in report['tracks'])
            selection={'fromIds':[t['id'] for t in order],'orderIds':[t['id'] for t in checked],'skipped':skipped} if skipped else None
            policy=snapshot.get('setlist',{'allowReorder':True,'lockedIds':[],'sourceById':{}})
            policy={**policy,'sourceById':{tid:source for tid,source in policy.get('sourceById',{}).items() if tid in {t['id'] for t in checked}}}
            message = ('Measured timed opening is ready. Audio remains paused.' if entry_cadence else
                       f'{count} measured cue candidates prepared. Plan the transitions before starting.')
            self.update(order=checked,setlist=policy,tempoTargets=targets,preparationSelection=selection,analysis=report,phase='ready',
                        message=message, **prepared)
            self.event(f'Prepared {count} audio-derived cue candidates with native position readbacks. Musical phrases remain estimates.','analysis')
        self._launch(work,'analyzing')
        return self.snapshot()

    def _scan_waveform(self, client, track, evidence):
        scan = self.analysis_backend.scan_waveform if self.analysis_backend is not None else scan_waveform
        return scan(client, track, evidence, check=self.check, wait=self.sleep)

    def prepare_waveforms(self):
        """Refresh display envelopes without replacing paid analysis or its cues."""
        if self.analysis_backend is None and not self.native_analysis:
            raise ValueError('This session has no measured analysis adapter.')
        snapshot=self.snapshot();report=snapshot.get('analysis')
        if not report or [t['id'] for t in report['tracks']]!=[t['id'] for t in snapshot['order']]:
            raise ValueError('Analyze this exact set before preparing detailed waveforms.')
        self.verify_analysis_receipts(report)
        plan=(cue_planner.compile_plan(snapshot['aiReview'],report,snapshot['order'],snapshot['secondsPerTrack'],snapshot['mixStyle'])
              if snapshot.get('aiReview') else None)
        def work(client):
            before=client.status()
            if before['automix'] or any(d['playing'] for d in before['decks']):
                raise BridgeError('Pause both decks and turn Automix off before preparing waveforms.')
            self.update(executionPlan=None)
            for i,(track,evidence) in enumerate(zip(snapshot['order'],report['tracks'])):
                self.check()
                if self.waveform(track['id']):continue
                self.update(message=f'Preparing waveform {i+1} of {len(snapshot["order"])} · {track["title"]}. Audio stays paused.')
                checked=self.analyze_deck(client,track,1)
                self._scan_waveform(client, checked, evidence)
            self.verify_analysis_receipts(report)
            target=plan['targetBpm'] if plan else snapshot['order'][0]['bpm']
            for i in range(2):
                bpm=plan['tempoSchedule'][i]['fromBpm'] if plan and plan.get('tempoSchedule') else target
                self.prepare_deck(client,snapshot['order'][i],i+1,bpm,cue=plan['selections'][i] if plan else None)
            self.execute(client, Action('set_crossfader', args=(0,)));self.telemetry(client)
            if plan:plan['applied']=True
            self.update(executionPlan=plan,phase='ready',index=-1,startedAt=None,endedAt=None,transitions=[],
                        activeHandoff=None,transitionControl=None,segmentProgress=0,
                        message='Detailed waveforms prepared. Opening decks are paused; the existing mix plan is preserved.')
            if plan:self.update(mixPlans=plan['transitions'],aiReview={**snapshot['aiReview'],'appliedToPlayback':True})
            self.event('Prepared verified 20 ms waveforms for the set. No new AI request or audio playback.','waveforms')
        self._launch(work,'analyzing')
        return self.snapshot()

    def review_mix(self,approved=False,authorize=None,confirm_authorization=None):
        if approved is not True:raise ValueError('Approve one bounded AI request before reviewing this set.')
        with self.lock:
            snapshot=self.snapshot();report=snapshot.get('analysis')
            standing_style=copy.deepcopy(getattr(self,'standing_style',None))
        if not report or [t['id'] for t in report['tracks']] != [t['id'] for t in snapshot['order']]:
            raise ValueError('Prepare native analysis for this exact set before requesting AI review.')
        def work(client):
            before=client.status()
            if before['automix'] or any(d['playing'] for d in before['decks']):
                raise BridgeError('Pause both decks before AI review; no request was sent.')
            self.update(aiReview=None,message='AI is reviewing the observed mix points and musical risks. Audio stays paused.')
            if report.get('cueVersion'):self.verify_analysis_receipts(report)
            if authorize:authorize()
            result=(ai_mix.plan(report,snapshot['secondsPerTrack'],approved=True,direction=snapshot.get('agentDirection'),standing_style=standing_style)
                    if report.get('cueVersion') else ai_mix.review(report,snapshot['secondsPerTrack'],approved=True))
            revised_report=report
            if any(row.get('bassCueAlternative') for row in report['tracks']):
                revised_report,result=cue_planner.prefer_supported_bass_cues(
                    result,report,snapshot['order'],snapshot['secondsPerTrack'],snapshot['mixStyle'])
            self.check()
            if confirm_authorization:confirm_authorization()
            self.update(analysis=revised_report,aiReview=result,executionPlan=None,phase='ready',
                        message='AI plan ready to inspect and apply.' if result.get('decision')=='propose' else 'AI review complete. Check its findings before another trial.')
            self.event('AI plan saved. Apply it to prepare the selected cues; audio remains paused.','ai-review')
        self._launch(work,'reviewing')
        return self.snapshot()

    def check_cue_authority(self):
        self.check()
        authorize = getattr(self._preparation_authority,'authorize',None)
        if authorize is not None:
            with self.lock:
                authorize()

    def guard_paused_cue(self, client, track, deck):
        self.check_cue_authority()
        if as_bool(self.read(client,'playing',deck)) or not self.matches_recording(client,track,deck):
            raise BridgeError('The paused recording changed during cue verification.')

    def cue_padding_receipt(self, track, saved, digest):
        identity = recording_digest(track.get('id'),namespace='virtualdj')
        if self.analysis_backend is not None or not digest or not identity:
            return None
        verified = verified_energy(identity,saved)
        if verified and verified['reportDigest'] == digest:
            return cue_planner.padded_cue_duration(saved,verified)
        return None

    def observed_cue_duration(self, client, deck, guard):
        guard()
        try:
            first = number(self.read(client,'duration_ms',deck),1,MAX_CUE_DURATION_SECONDS*1000)
            second = number(self.read(client,'duration_ms',deck),1,MAX_CUE_DURATION_SECONDS*1000)
        except TimedRefillRevoked:
            raise
        except (BridgeError,OSError):
            first = second = None
        guard()
        return second/1000 if second is not None and abs(second-first)<=1 else None

    def cue_seek_duration(self, client, track, deck, cue, guard):
        saved = cue['recordingDuration']
        calibration = cue.get('seekCalibration')
        if calibration is None:
            return saved
        if not isinstance(calibration,dict):
            raise BridgeError('The cue duration proof is invalid. Prepare the recording again.')
        expected = number(calibration.get('duration'),.001,MAX_CUE_DURATION_SECONDS)
        decoded = self.cue_padding_receipt(track,saved,calibration.get('reportDigest'))
        if decoded is None or min(abs(expected-saved),abs(expected-decoded))>CUE_DURATION_MATCH_SECONDS:
            raise BridgeError('The cue duration proof changed. Prepare the recording again.')
        observed = self.observed_cue_duration(client,deck,guard)
        if observed is None or min(abs(observed-saved),abs(observed-decoded))>CUE_DURATION_MATCH_SECONDS:
            raise BridgeError('The paused deck cue duration could not be confirmed. Prepare the recording again.')
        return observed

    def measure_cues(self,client,track,evidence,target_bpm,seconds,deck=1,isolated=None, *, timed=False,
                     first_successor_cadence=None,solo_opening_cadence=None,reserve_midtrack_outros=False,
                     bass_predecessor=None,playlist_cadence=None):
        isolated=deck in (3,4) if isolated is None else isolated is True
        if deck not in ((1,2,3,4) if isolated else (1,)):raise ValueError('Cue analysis uses paused deck A or an isolated spare deck.')
        if solo_opening_cadence is not None and (not isolated or not timed or first_successor_cadence is not None):
            raise ValueError('The live opening cadence needs its own timed analysis on a muted spare.')
        optional_budget = getattr(client,'optional_midtrack_cues',None)
        playlist_probe = (playlist_cadence is not None and timed and isolated and deck in (3,4)
                          and evidence.get('variableTempo') is False and callable(optional_budget)
                          and first_successor_cadence is None and solo_opening_cadence is None)
        bridge = (reserve_midtrack_outros and timed and isolated and evidence.get('variableTempo') is True
                  and first_successor_cadence is None and solo_opening_cadence is None
                  and callable(optional_budget))

        def guard(*, optional=False):
            self.check_cue_authority()
            try:
                if isolated:
                    guard_isolation(client,deck)
                elif any(as_bool(self.read(client,'playing', d)) for d in (1,2)):
                    raise BridgeError('A deck started manually. Cue analysis stopped without changing playback.')
                if not self.matches_recording(client, track, deck):
                    raise BridgeError('The recording changed during cue analysis.')
            except PlaybackReadTimeout as exc:
                if not (optional and (bridge or playlist_probe)):
                    raise
                raise OptionalCueReadUnavailable() from exc
        if self.analysis_backend is not None:
            rows = cue_planner.measured_rows(evidence, read_features=self.analysis_backend.read_features)
        else:
            rows = cue_planner.measured_rows(evidence)
        unavailable=cue_planner.limited_audio(evidence,rows)
        if unavailable:raise cue_planner.LimitedAudio(unavailable)
        saved = evidence['duration']
        energy = evidence.get('energyMap') or {}
        calibration = None
        if cue_planner.padded_cue_duration(saved,energy):
            digest = energy.get('reportDigest')
            decoded = self.cue_padding_receipt(track,saved,digest)
            if decoded is not None:
                observed = self.observed_cue_duration(client,deck,guard)
                if (observed is not None
                        and min(abs(observed-saved),abs(observed-decoded))<=CUE_DURATION_MATCH_SECONDS):
                    calibration = {'duration':observed,'reportDigest':digest}
        seek_kind = 'seek_fraction_if_paused' if calibration else 'seek_fraction'
        seek_duration = calibration['duration'] if calibration else saved
        settle_seconds = .12

        def read_cue(*, grid_anchor=False, optional=False):
            try:
                return (number(self.read(client,'beat_position',deck),-10000,100000),
                        number(self.read(client,'position_ms',deck),
                               -6000 if grid_anchor else 0,1200000)/1000)
            except PlaybackReadTimeout as exc:
                if not optional:
                    raise
                raise OptionalCueReadUnavailable() from exc

        def at(offset, *, grid_anchor=False, optional=False):
            guard(optional=optional)
            self.execute(client, Action('seek_first_beat', deck))
            self.sleep(settle_seconds)
            if offset:
                self.execute(client, Action('seek_beats', deck, (offset,)))
                self.sleep(settle_seconds)
            # VirtualDJ may place its grid origin just before the first audio
            # sample (Free Your Mind reads -2 ms). Preserve that measured
            # origin for offset selection, using the same bounded allowance
            # as native first-beat analysis. Every playable cue and its replay
            # must still read within the recording; do not clamp the grid.
            return read_cue(grid_anchor=grid_anchor,optional=optional)

        def replays(beat, seconds, seek_seconds, *, optional=False):
            guard(optional=optional)
            self.execute(client,Action(seek_kind,deck,(seek_seconds/seek_duration,)))
            self.sleep(settle_seconds)
            if calibration:
                guard(optional=optional)
            replay_beat,replay_time=read_cue(optional=optional)
            return abs(replay_beat-beat)<=.2 and abs(replay_time-seconds)<=.2

        def measure_candidate(offset, policy, *, replay_exit=False, optional=False, readbacks=None, later=False):
            optional = optional or replay_exit
            intro_offset = offset+policy['blendBeats']
            exit_offset = offset+policy['spanBeats']
            end_offset = exit_offset+policy['blendBeats']
            if later:
                # Only entry-side positions from completed proofs in this same
                # spare lease may be reused. Both are replayed again below.
                guard(optional=True)
            entry,entry_time = readbacks[offset] if later and offset in readbacks else at(offset,optional=optional)
            intro,intro_time = (readbacks[intro_offset] if later and intro_offset in readbacks
                                else at(intro_offset,optional=optional))
            exit_beat,exit_time = at(exit_offset,optional=optional)
            end,end_time = at(end_offset,optional=optional)
            # A fluid grid's absolute beat numbering can shift across tempo
            # regions. Validate the measured span, not a global offset guess.
            if (abs((intro-entry)-policy['blendBeats'])>.2 or
                    abs((exit_beat-entry)-policy['spanBeats'])>.2 or
                    abs((end-exit_beat)-policy['blendBeats'])>.2):
                self.event('Candidate crosses a changing native beat span; skipped.', 'analysis',
                           trackId=track['id'], observedBeats=[entry,intro,exit_beat,end])
                return None
            native={'anchorBeat':anchor,'offsetBeats':offset,'entryBeat':entry,'entrySeconds':entry_time,
                    'introEndSeconds':intro_time,'exitBeat':exit_beat,'exitSeconds':exit_time,
                    'endBeat':end,'endSeconds':end_time}
            try:cue=cue_planner.candidate(evidence,rows,native,policy)
            except ValueError:return None  # Native readback may invalidate an estimated window.
            # Confirm the absolute cue on the paused analysis deck. The
            # optional live opener window also replays its earlier exit.
            if (not replays(entry,entry_time,cue['entrySeconds'],optional=optional)
                    or replay_exit and not replays(exit_beat,exit_time,cue['exitSeconds'],optional=True)
                    or later and not (replays(intro,intro_time,intro_time,optional=True)
                                      and replays(end,end_time,cue['endSeconds'],optional=True))):
                self.event('Absolute cue could not be reproduced; skipped.','analysis',trackId=track['id'])
                return None
            if replay_exit:
                guard(optional=optional)
                cue['exitReplayVerified'] = True
            cue['replayVerified']=True
            if calibration:
                cue['seekCalibration'] = calibration.copy()
            if readbacks is not None and not later:
                readbacks.update({offset:(entry,entry_time),intro_offset:(intro,intro_time),
                                  exit_offset:(exit_beat,exit_time),end_offset:(end,end_time)})
            return cue

        anchor,anchor_time=at(0,grid_anchor=True)
        span=cue_planner.excerpt_beats(seconds,target_bpm)
        if first_successor_cadence is not None:
            following_seconds, following_tempo = first_successor_cadence
            if following_seconds < seconds:
                # A long base excerpt can exclude every usable 30-second
                # outro. Only the isolated first successor changes its span.
                span = min(span,cue_planner.excerpt_beats(following_seconds,following_tempo))
        preferred_span=span
        if not timed and seconds>=dj_settings.MIX_CADENCE_SECONDS['measured']:
            # Keep room for the outgoing blend near the measured sound end.
            # A full 256-beat body may miss by a few bars, so establish the
            # longest feasible four-bar span before trying the short fallback.
            sound_end=next((row['seconds'] for row in evidence['points'] if row['label']=='realEnd'),saved)
            available=math.floor((sound_end-anchor_time-.5)*track['bpm']/60)
            body=available-64 if available>=192 else available*2//3
            span=min(span,max(32,body//16*16))
        probe_budget = cue_planner.FIRST_SUCCESSOR_PROBE_LIMIT if first_successor_cadence is not None else None
        early = None
        # Requested pacing can exceed a short recording's verified audio.
        # Work down through shorter complete phrases without lowering the
        # signal, grid, or replay requirements for any proposed transition.
        while span>=32:
            if probe_budget == 0:
                break
            policy=cue_planner.propose_offsets(evidence,rows,anchor_time,track['bpm'],target_bpm,seconds,
                                              limit=10 if timed else 8,timed=timed,span_beats=span,
                                              reserve_midtrack_outros=bridge)
            result=[]
            if (solo_opening_cadence is not None and span==preferred_span
                    and evidence.get('variableTempo') is False):
                for offset, short_span in cue_planner.solo_opening_windows(
                        solo_opening_cadence,anchor,policy,track['bpm']):
                    # Keep both the measured body and the fade on whole bars.
                    short_policy = {**policy,'spanBeats':short_span,
                                    'blendBeats':min(policy['blendBeats'],short_span//8*4)}
                    try:
                        early=measure_candidate(offset,short_policy,replay_exit=True)
                    except OptionalCueReadUnavailable:
                        # The seek already returned. Only continue if this is
                        # still our exact paused and isolated analysis deck.
                        guard()
                        self.event('The earlier opening cue did not return a clock reading. Checking ordinary exits.',
                                   'analysis',trackId=track['id'],stage='optional-opening-cue-read-missed')
                        break
                    if early is not None:
                        break
            offsets = policy['offsets']
            playlist_readbacks = {} if playlist_probe else None
            if first_successor_cadence is not None:
                offsets = cue_planner.first_successor_offsets(
                    offsets,span,policy['blendBeats'],*first_successor_cadence)[:probe_budget]
            for offset in offsets:
                if probe_budget is not None:
                    probe_budget -= 1
                cue = measure_candidate(offset, policy,readbacks=playlist_readbacks)
                if cue is None:
                    continue
                result.append(cue)
                if first_successor_cadence is not None and len(result)==cue_planner.FIRST_SUCCESSOR_CUE_LIMIT:
                    break
            if result:
                if playlist_probe and (probe:=cue_planner.fixed_playlist_exit_probe(result,playlist_cadence,policy)):
                    primary, alternative, program_bpm = probe
                    offset = int(primary['offsetBeats'])
                    with optional_budget() as allowed:
                        if allowed:
                            try:
                                cue = measure_candidate(offset,alternative,replay_exit=True,optional=True,
                                                        readbacks=playlist_readbacks,later=True)
                            except OptionalCueReadUnavailable:
                                try:guard(optional=True)
                                except (OptionalCueReadUnavailable,OptionalCueBudgetReached):pass
                                cue = None
                            except OptionalCueBudgetReached:
                                cue = None
                            if (cue is not None and all(cue['bassBars'].values()) and all(cue['highBars'].values())
                                    and cue['entryBeat']==primary['entryBeat'] and cue['entrySeconds']==primary['entrySeconds']):
                                scope = {key:value for key,value in playlist_cadence.items() if key!='routePreview'}
                                result.append({**cue,'playlistCadence':{**scope,'bpm':program_bpm,
                                                                         'entryCandidateId':primary['id']}})
                if bass_predecessor and not isolated and not timed and evidence.get('variableTempo') is False:
                    prior_id, previous = bass_predecessor
                    probe = cue_planner.bass_entry_probe(evidence,rows,anchor,anchor_time,track['bpm'],
                                                        target_bpm,seconds,span,previous,result)
                    if probe:
                        offset, alternative, baseline = probe
                        try:cue = measure_candidate(offset,alternative,replay_exit=True)
                        except OptionalCueReadUnavailable:
                            guard()
                            cue = None
                        if cue is not None:
                            gap=min(cue_planner.supported_bass_gap(old,cue) for old in previous)
                            if gap+cue_planner.BASS_CUE_IMPROVEMENT_DB <= baseline:
                                cue['bassMatchFromTrackId']=prior_id
                                result.append(cue)
                if midtrack_offsets := policy.get('midtrackOffsets'):
                    with optional_budget() as allowed:
                        if allowed:
                            try:
                                readbacks = {}
                                original_count = len(result)
                                for offset in midtrack_offsets:
                                    if cue := measure_candidate(offset, policy, optional=True,readbacks=readbacks):
                                        result.append(cue)
                                later = policy.get('laterMidtrackOffset')
                                remaining = getattr(client,'midtrack_cue_time_left',None)
                                if (later is not None and len(result)==original_count+len(midtrack_offsets)
                                        and callable(remaining)):
                                    # Four absolute replays and two seeks for
                                    # each boundary not already observed.
                                    saved = sum(offset in readbacks for offset in (later,later+policy['blendBeats']))
                                    if remaining()>(12-2*saved)*settle_seconds:
                                        if cue := measure_candidate(later,policy,replay_exit=True,optional=True,
                                                                    readbacks=readbacks,later=True):
                                            result.append(cue)
                            except OptionalCueReadUnavailable:
                                # Reconfirm the isolated recording while spare time remains.
                                # If it still cannot respond, leave ownership verification to
                                # the ordinary spare cleanup before the verified cues are adopted.
                                try:
                                    guard(optional=True)
                                except (OptionalCueReadUnavailable, OptionalCueBudgetReached):
                                    pass
                            except OptionalCueBudgetReached:
                                pass
                if span!=preferred_span:
                    self.event(f'{track["title"]}: verified a shorter {span//4}-bar excerpt for this handoff.',
                               'analysis',trackId=track['id'])
                return [early,*result] if early is not None else result
            span//=2
        raise BridgeError(f'No usable measured excerpt was found for {track["title"]}. Try another recording.')

    def apply_plan(self):
        snapshot=self.snapshot();report=snapshot.get('analysis');review=snapshot.get('aiReview')
        if not report or not review:raise ValueError('Prepare audio and request an AI plan first.')
        plan=cue_planner.compile_plan(review,report,snapshot['order'],snapshot['secondsPerTrack'],snapshot['mixStyle'])
        def work(client):
            before=client.status()
            if before['automix'] or any(d['playing'] for d in before['decks']):
                raise BridgeError('Pause both decks before applying the mix plan.')
            self.verify_analysis_receipts(report)
            self.update(executionPlan=None,message='Preparing the AI-selected opening cues. Audio stays paused.')
            for i in range(2):
                target=plan['tempoSchedule'][i]['fromBpm'] if plan.get('tempoSchedule') else plan['targetBpm']
                self.prepare_deck(client,snapshot['order'][i],i+1,target,cue=plan['selections'][i])
            self.execute(client, Action('set_crossfader', args=(0,)));self.telemetry(client)
            plan['applied']=True
            self.update(executionPlan=plan,mixPlans=plan['transitions'],
                        aiReview={**review,'appliedToPlayback':True},phase='ready',
                        message='Analyzed mix plan applied. Selected opening cues are paused and ready.')
            self.event('AI-selected cues and transition recipes applied to the reusable mixer. Playback has not started.','plan-applied')
        self._launch(work,'preparing')
        return self.snapshot()

    def select(self, client, track, *, reuse_selected=False):
        if self.background_job:self.background_job.invalidate_catalog()
        if self.catalog.folder(client)['id'] != self.folder['id']:
            raise BridgeError('Catalog folder changed. Discover music again before starting.')
        context = self.positions.get(track['id'])
        if not context:
            raise RecordingLookupIncomplete('No searchable metadata is available for this exact recording.')
        if reuse_selected:
            try:
                selected = self.catalog.selected(client)
            except BridgeError:
                selected = None
            if self.catalog.folder(client)['id'] != self.folder['id']:
                raise BridgeError('Catalog folder changed during recording lookup. No replacement was loaded.')
            if selected and selected['id'] == track['engine']['selection_id']:
                # The loader still checks the exact selection and idle deck before dispatch.
                return
        if self.catalog_job:self.catalog_job.resume_search()
        self._dig_resume=True
        # Re-run the saved search; another view/operator may have changed it.
        # Exact identity is still required before the guarded load command.
        self.catalog.search(client, context['query'], send=self.send)
        self.wait_observed(client, self.catalog.settle_seconds)
        position = context['position']
        self.catalog.reset(client, send=self.send)
        if position:
            self.catalog.advance(client, position, send=self.send)
        self.sleep(.1)
        try:
            selected = self.catalog.selected(client)
        except BridgeError:
            selected = None
        if selected and selected['id'] == track['engine']['selection_id']:
            return

        def scan(query, limit):
            # Some sources cap result pages. A visible count does not prove
            # the complete catalog lacks this recording.
            if self.catalog.folder(client)['id']!=self.folder['id']:
                raise BridgeError('Catalog folder changed during recording lookup. No replacement was loaded.')
            try:visible=self.catalog.count(client, query=self.q)
            except BridgeError:visible=None
            self.catalog.reset(client, send=self.send)
            self.sleep(.04)
            for position in range(min(limit,visible) if visible is not None else limit):
                self.check()
                self.service_telemetry(client)
                if self.catalog.folder(client)['id'] != self.folder['id']:
                    raise BridgeError('Catalog folder changed during recording lookup. No replacement was loaded.')
                try:
                    selected = self.catalog.selected(client)
                except BridgeError:
                    selected = None
                if selected and selected['id'] == track['engine']['selection_id']:
                    context.update(query=query,position=position)
                    return True
                self.catalog.advance(client, 1, send=self.send)
                # Browser scrolling is dispatched asynchronously. Give the
                # native result selection a render tick before reading its ID.
                self.sleep(.04)
            return False

        original=context['query']
        title = self.catalog.keywords(track.get('title'))
        # Keep the saved cursor's fast path, then narrow by title before a
        # costly artist walk. Versions with the same title are never substitutes:
        # only the original opaque recording identity can authorize Load.
        if title and title.casefold()!=original.casefold():
            if self.catalog.folder(client)['id']!=self.folder['id']:
                raise BridgeError('Catalog folder changed during recording lookup. No replacement was loaded.')
            self.catalog.search(client, title, send=self.send)
            self.wait_observed(client,self.catalog.settle_seconds)
            if scan(title,32):return
            if self.catalog.folder(client)['id']!=self.folder['id']:
                raise BridgeError('Catalog folder changed during recording lookup. No replacement was loaded.')
            self.catalog.search(client, original, send=self.send)
            self.wait_observed(client,self.catalog.settle_seconds)
        if scan(original,101):return
        label=' — '.join(str(track.get(key) or '').strip() for key in ('title','artist') if track.get(key)) or 'The saved recording'
        raise RecordingLookupIncomplete(f'{label} was not found in the current catalog search. Its availability is unconfirmed; no replacement was loaded.')

    def require_recording_identity(self, track):
        track_id = track.get('id')
        digest = (track.get('engine') or {}).get('selection_id')
        if ((self.playback is not None or recording_digest(track_id) is not None)
                and (not is_digest(digest)
                     or recording_digest(track_id, namespace=self.loader.namespace) != digest)):
            raise BridgeError('Recording identity does not belong to the configured loader.')

    def matches_recording(self, client, track, deck):
        if self.playback is not None:
            return self.read(client, 'recording_id', deck) == track['id']
        return self.read(client, 'selection_id', deck) == track['engine']['selection_id']

    def locate_for_load(self, client, track, deck, *, reuse_selected=False, prefer_restored=False):
        """Return a private exact locator, or leave the exact browser row selected.

        An origin folder is provenance, not an assertion about provider identity.
        A retained recording can have a different opaque namespace from search
        results even when both were observed under the same provider folder.
        A spare-deck browser fallback retains its original paused target.
        """
        self.availability.require_track(track)
        self.check()
        self.require_recording_identity(track)
        sid = track['engine']['selection_id']
        attempted = False
        origin = track['engine'].get('folder_id')
        # A native browser row can read back the right digest and still load
        # a different streaming provider when Load has no explicit locator.
        if prefer_restored or (is_digest(origin) and origin != self.folder['id']):
            target = self.loader.paused_target(client, deck)
            recording = self.loader.find(sid)
            attempted = True
            self.check()
            if recording:
                return recording, target
        try:
            self.select(client, track, reuse_selected=reuse_selected)
        except RecordingLookupIncomplete:
            if not attempted:
                target = self.loader.paused_target(client, deck)
                recording = self.loader.find(sid)
                self.check()
                if recording:
                    return recording, target
            raise
        return (None, target) if prefer_restored else None

    def first_successor_rearm(self, queued, track, index):
        """Prefer exact restoration only for the verified first rolling successor."""
        from hyphy_engine.native_sources import exact_native_catalog_reference

        if (index!=0 or self.decks!=deck_rotation.TWO or not self.native_analysis
                or getattr(self.loader,'supports_exact_automatic_preparation',False) is not True
                or getattr(self.loader,'supports_scoped_load',False) is not True
                or getattr(self.loader,'supports_atomic_target',False) is not True):
            return False
        track_id = track['id']
        reserve = queued.get('timedReserveScope') or {}
        sources = queued.get('sourceById') or {}
        policy = self.state['setlist']
        if (not queued.get('timedScope') or queued.get('source')!='planner' or sources.get(track_id)!='planner'
                or queued.get('rollingTrackId')!=track_id
                or reserve.get('source')!='curator-reference' or reserve.get('trackIds')!=[track_id]
                or not isinstance(reserve.get('openingPair'),list)
                or track_id in self.state.get('setPins',()) or track_id in policy.get('lockedIds',())
                or policy.get('sourceById',{}).get(track_id)=='operator'):
            return False
        prepared = queued.get('partialPrepared') or queued.get('prepared') or {}
        tracks = queued.get('partialTracks') or queued.get('tracks') or ()
        evidence = (prepared.get('analysis') or {}).get('tracks') or ()
        cues = (prepared.get('executionPlan') or {}).get('selections') or ()
        if (len(tracks)!=2 or len(evidence)!=2 or len(cues)!=2
                or tracks[1].get('id')!=track_id or evidence[1].get('id')!=track_id or cues[1].get('trackId')!=track_id
                or evidence[1].get('cuePreparationScope')!=cue_planner.FIRST_SUCCESSOR_CUE_SCOPE):
            return False
        engine = track.get('engine') or {}
        target = tracks[1].get('engine') or {}
        folder = (self.folder or {}).get('id')
        reference = exact_native_catalog_reference(track_id,track.get('catalog'))
        return (bool(folder and reference) and engine.get('folder_id')==target.get('folder_id')==folder
                and engine.get('selection_id')==target.get('selection_id')==recording_digest(track_id,namespace='virtualdj')
                and exact_native_catalog_reference(track_id,tracks[1].get('catalog'))==reference)

    @staticmethod
    def require_first_successor_pair(state, witness):
        try:
            playing, paused = copilot_commands.playing_pair(state)
        except ValueError:
            raise PausedTargetChanged('The published opening pair is no longer confirmed. No Load was sent.') from None
        loaded = paused.get('loaded')
        if (type(loaded) is not bool or loaded != bool(paused.get('id'))
                or witness != [playing['deck'],paused['deck'],paused.get('id'),loaded]):
            raise PausedTargetChanged('The paused incoming recording changed after cue preparation. No Load was sent.')
        return playing, paused

    def load(self, client, track, deck, *, reuse_selected=False, measured_rearm=False, stalled_occupant=None,
             stalled_cue=None):
        self.availability.require_track(track)
        playlist_load=self.playlist_load_handle(track)
        authorize = getattr(self._preparation_authority, 'authorize', None)
        failed_occupant = getattr(self._preparation_authority, 'failed_occupant', None)
        first_successor_target = getattr(self._preparation_authority, 'first_successor_target', None)
        rolling_load_owner = getattr(self._preparation_authority, 'rolling_load_owner', None)
        dispatch = {}
        if authorize is not None or getattr(self._preparation_authority,'observed_tempo',False):
            if getattr(self.loader, 'supports_scoped_load', False) is not True:
                raise OpeningHandoffHeld('The recording loader cannot fence that provisional handoff.')
            dispatch['dispatch'] = lambda script: self.send(client, script)
        if failed_occupant:
            if (not measured_rearm or failed_occupant[0] != deck
                    or getattr(self.loader,'supports_guarded_occupant',False) is not True):
                raise BridgeError('The failed incoming target cannot be bound. No replacement was loaded.')
            if failed_occupant[1] is None:
                dispatch['require_empty'] = True
            else:
                dispatch['expected_occupant'] = failed_occupant[1]
        restored = None
        folder = self.folder['id']
        if playlist_load is not None:
            owner,handle=playlist_load
            if (failed_occupant or first_successor_target is not None
                    or stalled_occupant is not None or stalled_cue is not None):
                raise PausedTargetChanged('A replacement attempt cannot change the saved playlist order.')
            target=self.loader.paused_target(client,deck)
            restored=(handle,target)
            dispatch['atomic_target']=target

            def dispatch_playlist(script):
                with self.lock:
                    self.playlist_load_handle(track,owner=owner)
                    return self.send(client,script)

            dispatch['dispatch']=dispatch_playlist
        if stalled_occupant is not None or stalled_cue is not None:
            restore_handle = getattr(self.loader,'automatic_preparation_handle',None)
            if (deck!=1 or authorize is None or measured_rearm or failed_occupant or first_successor_target is not None
                    or getattr(self.loader,'supports_atomic_target',False) is not True
                    or not valid_stalled_opening_cue(stalled_cue,stalled_occupant)
                    or stalled_occupant==track['engine']['selection_id']
                    or not callable(restore_handle)):
                raise PausedTargetChanged('The stalled opening cannot fence the exact paused deck. No Load was sent.')
            target = self.loader.paused_target(client,deck)
            if target!=stalled_cue['target']:
                raise PausedTargetChanged('The paused stalled opening changed. No Load was sent.')
            handle = restore_handle(track)
            if handle is None:
                raise PausedTargetChanged('The alternate opening has no exact recording handle. No Load was sent.')
            dispatch['atomic_target'] = target
            dispatch['stalled_cue'] = stalled_cue
            restored = (handle,target)
        if first_successor_target is not None:
            if (not measured_rearm or failed_occupant or authorize is None
                    or getattr(self.loader,'supports_atomic_target',False) is not True):
                raise PausedTargetChanged('The first successor cannot confirm the paused incoming deck. No Load was sent.')
            with self.lock:
                _, expected = self.require_first_successor_pair(self.state,first_successor_target)
            paused = self.loader.paused_target(client,deck)
            expected_loaded = expected['loaded']
            expected_id = recording_digest(expected.get('id'),namespace=self.loader.namespace)
            if (expected['deck']!=deck or paused['loaded']!=expected_loaded
                    or expected_loaded and (not expected_id or paused['selectionId']!=expected_id)):
                raise PausedTargetChanged('The paused incoming recording changed. No Load was sent.')
            dispatch['atomic_target'] = paused
            if rolling_load_owner is not None:
                dispatch['rolling_owner'] = rolling_load_owner

            def dispatch_first_successor(script):
                with self.lock:
                    self.require_first_successor_pair(self.state,first_successor_target)
                    return self.send(client,script)

            dispatch['dispatch'] = dispatch_first_successor
        if measured_rearm and restored is None:
            self.check()
            self.require_recording_identity(track)
            # A retained, measured route can use its existing exact locator.
            # VirtualDJ verifies both the provider edition and the digest here
            # without asking its live catalog or parsing the native library.
            if getattr(self.loader,'supports_exact_automatic_preparation',False) is True:
                retained = self.loader.automatic_preparation_handle(track)
            else:
                retained = self.loader.find(track['engine']['selection_id'])
            if retained is not None:
                target_options = {'require_empty':True} if dispatch.get('require_empty') else {}
                target = dispatch.get('atomic_target') or self.loader.paused_target(client,deck,**target_options)
                restored = (retained,target)
        if restored is None:
            if failed_occupant:
                raise BridgeError('No exact measured replacement is available. No catalog Load was sent.')
            if first_successor_target is not None:
                raise PausedTargetChanged('The verified first successor lost its exact recording handle. No Load was sent.')
            with self.first_successor_load_span('browser-lookup',deck):
                restored = self.locate_for_load(client, track, deck, reuse_selected=reuse_selected)
        # Both paths keep their one-dispatch confirmation contract. A private
        # locator never falls back to a second Load after a lost/wrong readback.
        def before_dispatch():
            self.check()
            if measured_rearm and (self.folder or {}).get('id')!=folder:
                raise BridgeError('The catalog folder changed before rearming the measured recording.')
            if authorize is not None:
                authorize()
            self.availability.require_track(track)

        with self.first_successor_load_span('exact-load-readback' if restored else 'selected-load-readback',deck):
            if restored:
                recording, target = restored
                result = self.loader.load_restored(client, deck, recording, track['engine']['selection_id'],
                                              folder, target, before_dispatch=before_dispatch,
                                              wait=lambda seconds: self.wait_observed(client, seconds), **dispatch)
            else:
                result = self.loader.load_selected(client, deck, track['engine']['selection_id'], folder,
                                       before_dispatch=before_dispatch, wait=lambda seconds: self.wait_observed(client, seconds), **dispatch)
        if result.get('verified'):
            return
        # Downloads may outlast the immediate command budget. Read the same
        # deck for up to 12 additional seconds; never re-send Load.
        with self.first_successor_load_span('extended-load-readback',deck):
            until = time.monotonic() + 12
            while time.monotonic() < until:
                self.wait_observed(client, .25)
                try:
                    failed = as_bool(self.read(client, 'load_error', deck))
                    loaded = as_bool(self.read(client, 'loaded', deck))
                    exact = loaded and self.matches_recording(client, track, deck)
                    paused = not failed or not as_bool(self.read(client, 'playing', deck))
                except BridgeError:
                    continue
                if failed:
                    message = 'The playback software reports a streamed-track error.'
                    if result.get('sent') is True and paused and (not loaded or exact):
                        raise NativeStreamRejected(message,
                            failed_occupant=(deck,track['engine']['selection_id'] if loaded else None))
                    raise BridgeError(message)
                if exact:
                    return
        raise BridgeError('Track load remains unconfirmed. No repeat load or Play was sent.')

    @staticmethod
    def observed_track_id(client, deck):
        if not as_bool(read_playback(client, Reading('loaded', deck))):
            return None
        return read_playback(client, Reading('recording_id', deck))

    def telemetry(self, client, observing=False, preloading=False, *, clock_only=False):
        def q(client, field, deck=None, argument=None):
            return read_playback(client, Reading(field, deck, argument)) if observing else self.read(client, field, deck, argument)
        def read_deck(deck):
            loaded = as_bool(q(client, 'loaded', deck))
            if not loaded:
                return {'deck': deck, 'loaded': False, 'playing': False}
            beat_position = number(q(client, 'beat_position', deck), -10000, 100000)
            phase_start = time.monotonic()
            phase = number(q(client, 'bar_phase', deck), 0, 1)
            phase_clock = (phase_start + time.monotonic()) / 2
            reading = {'deck': deck, 'loaded': True,
                          'id': q(client, 'recording_id', deck),
                          'title': q(client, 'title', deck),
                          'artist': q(client, 'artist', deck),
                          'playing': as_bool(q(client, 'playing', deck)),
                          'bpm': number(q(client, 'bpm', deck), 40, 300),
                          # Native cue/pre-roll can precede zero (e.g. -35 ms).
                          # Preserve that signed reading within the same one-hour
                          # bound in either direction; do not invent zero or drop
                          # the entire observer snapshot for a valid cue position.
                          'position': number(q(client, 'position_ms', deck), -3_600_000, 3_600_000) / 1000,
                          'beatPosition': beat_position,
                          'barPhase': phase,
                          'phase': (phase * 4) % 1,
                          'phaseClock': phase_clock,
                          'level': number(q(client, 'signal_level', deck), 0, 1),
                          'sync': as_bool(q(client, 'synced', deck)),
                          'sampledAt': time.time()}
            return reading
        def read_standby(deck):
            # A deck outside the playing pair: what is on it and whether it
            # moves. Its clock, EQ and console are not on the timing path.
            loaded = as_bool(q(client, 'loaded', deck))
            if not loaded:
                return {'deck': deck, 'loaded': False, 'playing': False, 'standby': True}
            return {'deck': deck, 'loaded': True, 'standby': True,
                    'id': q(client, 'recording_id', deck),
                    'title': q(client, 'title', deck),
                    'playing': as_bool(q(client, 'playing', deck)),
                    'bpm': number(q(client, 'bpm', deck), 40, 300), 'sampledAt': time.time()}
        pair = self.pair_decks if self.pair_decks and len(self.decks) > 2 else None
        decks = []
        for deck in self.decks:
            try:
                decks.append(read_standby(deck) if pair and deck not in pair else read_deck(deck))
            except BridgeError:
                if not preloading:
                    raise
                decks.append({'deck': deck, 'loaded': None, 'playing': None, 'unavailable': True})
        crossfader = number(q(client, 'crossfader'), 0, 1)
        heard = [d for d in decks if deck_rotation.crossfader_end(d['deck']) == (0.0 if crossfader < .5 else 1.0)]
        known = [d for d in heard if d['deck'] == self.active_deck]
        if all(d.get('unavailable') for d in (known or heard)):
            raise BridgeError('The audible deck clock is unavailable.')
        # The mixer already reads EQ on its timing loop. Check the phase
        # without copying the entire set and its growing transition history.
        with self.lock:
            mixing = self.state['phase'] == 'mixing'
        for d in decks:
            deck = d['deck']
            cached = self.eq_readings.get(deck)
            if cached and cached['trackId'] != d.get('id'):
                cached = None
            if not mixing and not clock_only and not preloading and not d.get('unavailable') and not d.get('standby') and (
                    not cached or time.time() - cached['sampledAt'] >= .75):
                try:
                    values = {name: number(q(client, 'control', deck, name), 0, 1)
                              for name in ('eq_high_freq', 'eq_mid_freq', 'eq_low_freq')}
                    cached = {'values': values, 'sampledAt': time.time(), 'trackId': d.get('id')}
                    self.eq_readings[deck] = cached
                except BridgeError:
                    cached = None
                    self.eq_readings.pop(deck, None)
            if cached and time.time() - cached['sampledAt'] < 3:
                d.update(eq=cached['values'], eqSampledAt=cached['sampledAt'])
        # The additional console controls are observed outside the beat-critical
        # transition loop. Each recording owns its cache, including empty decks.
        if not hasattr(self, 'console_readings'): self.console_readings = {}
        for d in decks:
            cached = self.console_readings.get(d['deck'])
            if cached and cached['trackId'] != d.get('id'): cached = None
            if d.get('standby'): continue
            if not mixing and not clock_only and not preloading and not d.get('unavailable') and (
                    not cached or time.time()-cached['values']['sampledAt'] >= .5):
                values = console_controls(client, d['deck'], d.get('loaded') is True)
                # A load from hardware while reading cannot attach old metadata
                # or cue positions to the new recording.
                if self.observed_track_id(client, d['deck']) != d.get('id'):
                    self.console_readings.pop(d['deck'],None)
                    number_ = d['deck']
                    d.clear();d.update(deck=number_,unavailable=True,loaded=None,playing=None)
                    continue
                cached={'trackId':d.get('id'),'values':values}
                self.console_readings[d['deck']]=cached
            if cached:
                d['controls'] = (cached['values'] if mixing or clock_only or preloading
                                 else refresh_console_controls(client,d['deck'],cached['values']))
        result = {'decks': decks, 'crossfader': crossfader, 'sampledAt': time.time()}
        self.update(telemetry=result)
        return result

    def analyze_deck(self, client, track, deck, clock=None, *, measured_rearm=False, keep_loaded=False):
        self.require_recording_identity(track)
        self.availability.require_track(track)
        self.crate.upsert(track,source='analysis',analysis='attempted')
        clock=clock or time.monotonic
        already_loaded = as_bool(self.read(client,'loaded', deck))
        same = already_loaded and self.matches_recording(client, track, deck)
        confirm_load = getattr(self._preparation_authority, 'confirm_load', None)
        if same and confirm_load is not None:
            raise PausedTargetChanged('The paused recording changed before guarded recovery. No Load was sent.')
        if keep_loaded and (not same or as_bool(self.read(client,'playing',deck))):
            raise PausedTargetChanged('The paused recording changed during metadata recovery. No Load was sent.')
        if not same:
            options = {'measured_rearm':True} if measured_rearm else {}
            self.load(client, track, deck, **options)
            if confirm_load is not None:
                confirm_load()
        self.execute(client, Action('key_lock', deck))
        # New streaming loads can initially expose catalog values before native
        # analysis replaces them. Require a bounded stable window, not one read.
        self.wait_observed(client, .2 if track.get('engineChecked') else 5)
        if as_bool(self.read(client,'playing', deck)):
            raise BridgeError('A deck started manually. Analysis stopped without seeking.')
        if keep_loaded and not self.matches_recording(client,track,deck):
            raise PausedTargetChanged('The paused recording changed during metadata recovery. No seek was sent.')
        # Compare recordings at the same grid anchor on every preparation, not
        # at a previous playback position elsewhere in a variable-tempo song.
        seek_guard = getattr(self._preparation_authority,'before_first_seek',None) if keep_loaded else None
        if seek_guard is None:
            self.execute(client, Action('seek_first_beat', deck))
        else:
            with self.lock:
                seek_guard()
                self.execute(client, Action('seek_first_beat', deck))
        self.sleep(.15)
        deadline = clock() + 15
        previous = None
        stable = 0
        read_timeout = None
        consecutive_missing = 0
        direct_first_beat_misses = 0
        direct_first_beat_timeout = None
        use_local = False
        observe_loss = None if same else getattr(self._preparation_authority,'preload_stream_loss',None)
        accelerated_until = 0
        # VirtualDJ reports the absolute elapsed playhead in integer ms.
        # At the native first-beat seek, allow only a few ms of rounding.
        anchor_tolerance_ms = 3.0

        def require_same_paused_recording(*, require_loaded=False):
            if require_loaded:
                if clock()>=deadline:raise direct_first_beat_timeout
                if not as_bool(self.read(client,'loaded',deck)):
                    raise BridgeError('The paused recording was unloaded while checking the first beat.')
                if clock()>=deadline:raise direct_first_beat_timeout
            playing = as_bool(self.read(client, 'playing', deck))
            if not playing and clock() >= deadline:
                return
            if playing or not self.matches_recording(client, track, deck):
                raise BridgeError('The paused deck or recording changed while analysis metadata was unavailable.')

        def unsettled_metadata():
            self.check()
            if read_timeout is not None:
                timeout_kind = PausedMetadataReadTimeout if consecutive_missing >= 2 else PlaybackReadTimeout
                raise timeout_kind(
                    f'Deck {deck} did not return stable BPM, key, and first-beat metadata within 15 seconds.'
                ) from read_timeout
            raise NativeAnalysisUnsettled('Track analysis did not settle. No playback was started.')

        def local_anchor_field(field, low, high):
            if clock() >= deadline:
                raise direct_first_beat_timeout
            value = number(self.read(client,field,deck),low,high)
            self.check()
            if clock() >= deadline:
                raise direct_first_beat_timeout
            return value

        def read_local_anchor(bpm):
            require_same_paused_recording(require_loaded=True)
            beat = local_anchor_field('beat_position',-10_000,100_000)
            beat_ms = beat * 60_000 / bpm
            if abs(beat_ms) > anchor_tolerance_ms:
                return None
            position = local_anchor_field('position_ms',-6000,3_600_000)
            first = local_anchor_field('local_first_beat_ms',-6000,3_600_000)
            if max(abs(position-first),abs(position-first-beat_ms)) > anchor_tolerance_ms:
                return None
            require_same_paused_recording(require_loaded=True)
            return first,position,beat

        while clock() < deadline:
            missed_direct = False
            try:
                if read_timeout is not None and previous is None and not use_local:
                    require_same_paused_recording()
                    if clock() >= deadline:
                        continue
                bpm = number(self.read(client, 'original_bpm', deck), 40, 300)
                if clock() >= deadline:
                    continue
                key, camelot = musical_key(self.read(client, 'key', deck))
                if clock() >= deadline:
                    continue
                # This native grid anchor can be slightly before sample zero.
                if not use_local:
                    try:
                        first = number(self.read(client,'first_beat_ms',deck),-6000,3_600_000)
                        direct_first_beat_misses = 0
                    except PlaybackReadTimeout as exc:
                        missed_direct = True
                        direct_first_beat_misses += 1
                        direct_first_beat_timeout = exc
                        use_local = (direct_first_beat_misses>=2
                                     and getattr(client,'supports_local_first_beat',False) is True)
                        raise
                    reading = (round(bpm,3),camelot,round(first))
                else:
                    local = read_local_anchor(bpm)
                    if local is None:
                        # At any other phrase this is not a global anchor.
                        # A later direct read can still settle the metadata.
                        use_local = False
                        direct_first_beat_misses = 0
                        raise direct_first_beat_timeout
                    first,position,beat = local
                    reading = (round(bpm,3),camelot,round(first,3),position,round(beat,6))
                if clock() >= deadline:
                    continue
                consecutive_missing = 0
                stable = stable + 1 if reading == previous else 0
                previous = reading
                if stable >= 3:
                    if read_timeout is not None:
                        require_same_paused_recording(require_loaded=use_local)
                    self.check()
                    if clock() < deadline:
                        break
            except PlaybackReadTimeout as exc:
                if not missed_direct:
                    use_local = False
                    direct_first_beat_misses = 0
                read_timeout = exc
                consecutive_missing += 1
                previous = None
                stable = 0
            remaining = deadline - clock()
            if remaining > 0:
                if time.monotonic()<accelerated_until:
                    # Keep the same four matching reads. Only shorten the wait
                    # between them for this already measured exact successor.
                    self.wait_observed(client,min(STREAM_PRELOAD_SETTLE_POLL,remaining))
                elif observe_loss is not None:
                    if self.wait_observed(client,min(.6,remaining),interruption=observe_loss):
                        observe_loss = None
                        accelerated_until = time.monotonic()+STREAM_PRELOAD_SETTLE_SECONDS
                        # The wake can happen before any sleep. Never count
                        # two observations of the same metadata instant.
                        remaining = deadline - clock()
                        if remaining > 0:
                            self.wait_observed(client,min(STREAM_PRELOAD_SETTLE_POLL,remaining))
                else:
                    self.wait_observed(client,min(.6,remaining))
        else:
            unsettled_metadata()
        if 150<=track['bpm']<=190 and 75<=bpm<=95 and abs(bpm*2/track['bpm']-1)<=.08:
            if clock() >= deadline:
                unsettled_metadata()
            # Correct a half-time grid, not the audio playback speed. This is a
            # reversible native analysis edit; the original media is untouched.
            if getattr(self._preparation_authority,'preload_stream_confirmed',False):
                self.guard_paused_cue(client,track,deck)
            original=bpm
            self.execute(client, Action('set_bpm', deck, (bpm*2,)))
            self.sleep(.2)
            bpm=number(self.read(client,'original_bpm', deck),40,300)
            if abs(bpm-original*2)>.05:raise BridgeError('Half-time grid correction was not confirmed.')
            self.check()
            self.event(f'{track["title"]}: half-time grid normalized from {original:.2f} to {bpm:.2f} BPM.','analysis')
        updated={**track,'bpm':bpm,'key':key,'camelot':camelot,'engineChecked':True}
        if use_local:
            updated['firstBeatReadback'] = {'source':'native-first-phrase-at-beat-zero',
                'milliseconds':round(first,6),'positionMilliseconds':position,'beatPosition':round(beat,6)}
        else:
            updated.pop('firstBeatReadback',None)
        self.remember_record(updated,source='analysis',analysis='analyzed')
        return updated

    def tempo_shift_limit(self):
        with self.lock:
            return self.state.get('maxTempoShift', 8) / 100

    def prepare_deck(self, client, track, deck, target_bpm, cue=None, checked=None, *, measured_rearm=False,
                     guarded_pitch=False, keep_loaded=False):
        timing = getattr(self._preparation_authority,'foreground_timing',None)
        if guarded_pitch and (self.state.get('resumeBlocked') or getattr(client,'supports_guarded_pitch',False) is not True
                              or as_bool(self.read(client,'linked_pitch'))):
            raise BridgeError('Safe unlinked pitch control is unconfirmed. No transition was sent.')
        self.require_recording_identity(track)
        self.availability.require_track(track)
        if checked is not None:
            if as_bool(self.read(client,'playing', deck)) or not self.matches_recording(client, track, deck):
                raise BridgeError('The checked incoming recording changed. No playback was started.')
        options = {'measured_rearm':True} if measured_rearm else {}
        if keep_loaded:
            options['keep_loaded'] = True
        if checked is not None:
            actual = checked
        else:
            with timing.span('incomingAnalysis') if timing is not None else nullcontext():
                actual = self.analyze_deck(client,track,deck,**options)
        # A variable beat grid can refine the reported tempo as its playhead
        # moves. Small refinements do not invalidate the musical selection;
        # changed key, large revisions and the pitch bound still require a plan.
        if actual['camelot']!=track.get('camelot') or abs(actual['bpm']/track['bpm']-1)>.02:
            raise TrackMetadataChanged(actual)
        if abs(target_bpm/actual['bpm']-1)>self.tempo_shift_limit():
            raise BridgeError('The analyzed tempo exceeds the pitch limit. Rebuild the order.')
        if abs(actual['bpm']-track['bpm'])>.15:
            self.event(f'{track["title"]}: native tempo refined to {actual["bpm"]:.2f} BPM; key and pitch limits still fit.', 'analysis')
            with self.lock:
                self.state['order']=[actual if t['id']==track['id'] else t for t in self.state['order']]
        calibrated = cue is not None and cue.get('seekCalibration') is not None
        failed_outgoing = getattr(self._preparation_authority,'preload_stream_confirmed',False)
        def guard():self.guard_paused_cue(client,track,deck)

        with timing.span('cuePitch') if timing is not None else nullcontext():
            if failed_outgoing:
                guard()
            if calibrated:
                duration = self.cue_seek_duration(client,track,deck,cue,guard)
                self.execute(client, Action('key_lock',deck))
                guard()
                self.execute(client, Action('seek_fraction_if_paused',deck,(cue['entrySeconds']/duration,)))
            else:
                self.execute(client, Action('key_lock',deck), Action('seek_first_beat',deck))
            if cue and not calibrated:
                # Replay the measured absolute position, not a relative seek whose
                # result can depend on the local region of a fluid grid.
                if failed_outgoing:
                    guard()
                self.execute(client, Action('seek_fraction', deck, (cue['entrySeconds'] / cue['recordingDuration'],)))
            elif not cue:
                with self.lock:
                    offset = self.state['excerptBars'] * 4
                if offset:self.execute(client, Action('seek_beats', deck, (offset,)))
            # Set pitch at the excerpt, not at the track's previous playhead: a
            # variable grid can have a different local BPM after seeking.
            self.sleep(.15)
            if cue:
                if calibrated or failed_outgoing:
                    guard()
                beat=number(self.read(client,'beat_position', deck),-10000,100000)
                position=number(self.read(client,'position_ms', deck),0,1200000)/1000
                delta = beat - cue['entryBeat']
                offset = round(delta/4)*4
                if abs(position-cue['entrySeconds'])<=CUE_REPLAY_TOLERANCE and offset and abs(delta-offset)<=CUE_REPLAY_TOLERANCE:
                    raise CueGridOriginChanged(actual, offset)
                if abs(delta)>CUE_REPLAY_TOLERANCE or abs(position-cue['entrySeconds'])>CUE_REPLAY_TOLERANCE:
                    guard()
                    raise PausedCueMoved(actual, deck, beat, position, cue)
            self.match_tempo(client,track,deck,target_bpm,**({'guarded_pitch':True} if guarded_pitch else {}))
        self.event(f"Deck {deck_rotation.letter(deck)} ready · {track['title']} at {target_bpm:.1f} BPM", 'loaded')

    def match_tempo(self, client, track, deck, target_bpm, *, guarded_pitch=False, dispatch_guarded_ratio=None):
        def require_unlinked_pitch():
            self.check()
            if (self.state.get('resumeBlocked') or getattr(client,'supports_guarded_pitch',False) is not True
                    or as_bool(self.read(client,'linked_pitch'))):
                raise BridgeError('Safe unlinked pitch control is unconfirmed. No transition was sent.')

        def set_ratio(ratio):
            if dispatch_guarded_ratio is not None:
                require_unlinked_pitch()
                dispatch_guarded_ratio(ratio,original)
            elif guarded_pitch:
                with self.lock:
                    require_unlinked_pitch()
                    self.execute(client,Action('set_pitch_ratio_if_unlinked_paused',deck,(ratio,)))
            else:
                self.execute(client,Action('set_pitch_ratio',deck,(ratio,)))

        if guarded_pitch:require_unlinked_pitch()
        if as_bool(self.read(client,'playing', deck)):
            raise BridgeError('Incoming deck started manually. Tempo was not changed.')
        if not self.matches_recording(client, track, deck):
            raise BridgeError('Incoming deck changed. Tempo was not changed.')
        original=number(self.read(client,'original_bpm', deck),40,300)
        if abs(target_bpm/original-1)>self.tempo_shift_limit():
            raise BridgeError('The local beat-grid tempo exceeds the pitch limit. No transition was started.')
        # VirtualDJ fluid grids need its native stabilizer to hold a set tempo.
        # Setting a pitch percentage alone follows the recording's tempo drift.
        if as_bool(self.read(client,'variable_beat_grid', deck)):
            if not as_bool(self.read(client,'tempo_stabilizer', deck)):
                if guarded_pitch:
                    raise BridgeError('The paused grid is not stabilized for the recovered tempo. No transition was sent.')
                self.execute(client, Action('stabilize_tempo', deck))
                self.sleep(.15)
                if not as_bool(self.read(client,'tempo_stabilizer', deck)):
                    raise BridgeError('Native tempo stabilization was not confirmed. No transition was started.')
                self.event(f'Deck {deck_rotation.letter(deck)}: native variable-tempo stabilization enabled.','analysis')
        # The "pitch N bpm" verb uses the catalog/global tempo on fluid grids.
        # Its result can differ from the measured local grid. Set the absolute
        # speed ratio from that measured tempo, then verify the actual result.
        original=number(self.read(client,'original_bpm', deck),40,300)
        ratio=target_bpm/original
        if abs(ratio-1)>self.tempo_shift_limit():
            raise BridgeError('The stabilized grid exceeds the pitch limit. No transition was started.')
        set_ratio(ratio)
        # A load can briefly report the previous native BPM even after the
        # playhead/identity settles. One matching sample is insufficient. A
        # confirmed small grid refinement permits one newly calculated pitch
        # on this same paused recording; never retry Play/Load/Mix or fight a
        # changed pitch with an unchanged source grid.
        deadline=time.monotonic()+3
        stable=0;refined=False
        while time.monotonic()<deadline:
            self.sleep(.15)
            if guarded_pitch:require_unlinked_pitch()
            if as_bool(self.read(client,'playing', deck)) or not self.matches_recording(client, track, deck):
                raise BridgeError('Incoming deck changed during tempo confirmation. No transition was started.')
            bpm=number(self.read(client,'bpm', deck),40,300)
            native=number(self.read(client,'original_bpm', deck),40,300)
            if abs(native-original)>.03:
                if (dispatch_guarded_ratio is not None or refined or abs(native/original-1)>.02
                        or abs(target_bpm/native-1)>self.tempo_shift_limit()):
                    raise BridgeError('The native tempo did not settle within the prepared range. No transition was started.')
                original=native;refined=True;stable=0
                set_ratio(target_bpm/native)
                continue
            stable=stable+1 if abs(bpm-target_bpm)<=.03 else 0
            if stable>=4:
                self.event(f'Deck {deck_rotation.letter(deck)} tempo confirmed at {bpm:.2f} BPM.', 'tempo-aligned',
                           deck=deck,targetBpm=target_bpm,observedBpm=bpm,nativeBpm=native,gridRefined=refined)
                return
        raise BridgeError('Requested tempo was not confirmed. No transition was started.')

    def prepare(self):
        snapshot=self.snapshot()
        if snapshot.get('executionPlan'):
            return self.apply_plan()
        order=validate_order([t['id'] for t in snapshot['order']],snapshot['candidates'],snapshot.get('maxTempoShift',8),
                             snapshot['secondsPerTrack'],snapshot.get('tempoTargets'),fixed=snapshot['mixStyle']=='quick')
        def work(client):
            before=client.status()
            if before['automix'] or any(d['playing'] for d in before['decks']):
                raise BridgeError('Pause both decks and turn Automix off before preparing the set.')
            changed=False
            for i,track in enumerate(order):
                if track.get('engineChecked'):continue
                self.update(message=f'Checking {i+1} of {len(order)} · {track["title"]}. Audio remains paused.')
                actual=self.analyze_deck(client,track,1)
                changed=changed or actual['camelot']!=track.get('camelot') or abs(actual['bpm']-track['bpm'])>.15
                if as_bool(self.read(client,'playing', 1)):raise BridgeError('A deck started manually. Preparation stopped.')
                self.execute(client, Action('unload', 1))
                self.sleep(.2)
            if changed:
                self.update(phase='catalog-ready',message='Selected tracks checked. Tempo or key changed after analysis; rebuild the order using the checked recordings.')
                self.event('Analysis updated. Rebuild required; no playback was started.','analysis')
                return
            checked={t['id']:t for t in self.snapshot()['candidates']}
            for i in range(2):
                self.prepare_deck(client,checked[order[i]['id']],i+1,order[0]['bpm'])
            self.execute(client, Action('set_crossfader', args=(0,)))
            self.telemetry(client)
            self.update(phase='ready',message='Opening decks prepared and paused. Start set when you are ready.')
            self.event('Opening decks prepared. No playback was started.','prepared')
        self._launch(work,'preparing')
        return self.snapshot()

    def refresh_key_plan(self, snapshot, track, index):
        """Re-fit only a native key revision; retain measured cues and tempo."""
        old=snapshot['order'][index]
        previous=snapshot.get('executionPlan') or {}
        if (old['id']!=track['id'] or abs(track['bpm']-old['bpm'])>.15
                or track.get('camelot')==old.get('camelot') or not track.get('camelot')
                or not previous.get('applied')):
            raise TrackMetadataChanged(track)
        order=copy.deepcopy(snapshot['order']);order[index]=copy.deepcopy(track)
        source=next(copy.deepcopy(r) for r in snapshot['analysis']['tracks'] if r['id']==track['id'])
        source.update(key=track.get('key'),camelot=track['camelot'],bpm=track['bpm'])
        prepared=cue_planner.complete_background_queue(snapshot,order,[source],
            'Native key refined on the paused incoming deck; measured cues and the playing route are preserved.',index,
            tempo_targets=snapshot.get('tempoTargets'))
        report=snapshot['analysis']
        fitted_prefix=report.get('frozenTempo') or []
        refreshed=prepared['executionPlan']
        if (snapshot.get('active') and snapshot.get('rollingQueue') and not snapshot.get('playlistOwnsQueue')
                and report.get('entryCadence') and report['entryCadence']==snapshot.get('entryCadence')
                and not snapshot.get('tempoTargets') and not report.get('tempoTargets')
                and old['bpm']==track['bpm'] and index<len(fitted_prefix)
                and fitted_prefix==(previous.get('tempoSchedule') or [])[:len(fitted_prefix)]
                and refreshed['selections']==previous['selections']
                and [row['fadeBeats'] for row in refreshed['transitions']]==
                    [row['fadeBeats'] for row in previous['transitions']]):
            policy=snapshot.get('setlist') or {}
            staged=(snapshot.get('queuedUpdate') or {}).get('sourceById',{})
            sources=policy.get('sourceById',{})
            locked=set(policy.get('lockedIds',())) | set(snapshot.get('setPins',()))
            affected={row['id'] for row in order[index:len(fitted_prefix)+1]}
            if not affected & locked and all('operator' not in (sources.get(t),staged.get(t))
                                             and 'planner' in (sources.get(t),staged.get(t)) for t in affected):
                # Key changes still rebuild every recipe. Revalidate already
                # fitted tempo rows only when the measured timing stays the same.
                candidate={**prepared['analysis'],'frozenTempo':copy.deepcopy(fitted_prefix)}
                try:
                    fitted=cue_planner.compile_plan(prepared['aiReview'],candidate,order,
                                                    snapshot['secondsPerTrack'],snapshot['mixStyle'])
                except ValueError:
                    pass
                else:
                    if fitted['tempoSchedule']==previous['tempoSchedule']:
                        prepared.update(analysis=candidate,executionPlan=fitted)
        self.verify_analysis_receipts(prepared['analysis'])
        return order,prepared

    def substitute_rejected_preload(self, index, *, metadata_change=None, interrupted=None, failed_occupant=None):
        """Remove a rejected planner pick and refit the existing measured tail."""
        with self.lock:
            state = self.snapshot()
            order = state['order']
            rejected = order[index]
            policy = state['setlist']
            queued = state.get('queuedUpdate')
            track_id = rejected['id']
            timed = bool(state.get('entryCadence'))
            source = policy.get('sourceById', {}).get(track_id)
            pinned = set(state.get('setPins', ()))
            if (state['phase'] != 'playing' or index != state['index']+1
                    or not state.get('rollingQueue') or not policy['allowReorder'] or dj_settings.lead(state) != 'all'
                    or state.get('resumeBlocked') or state['copilot'].get('held')
                    or (state['copilot'].get('command') or {}).get('status') == 'pending'
                    or source == 'operator' or (not timed and (metadata_change is not None or source != 'planner'))
                    or any(track['id'] in policy['lockedIds'] or track['id'] in pinned for track in order[index:])
                    or (queued and (not queued.get('rollingTrackId')
                                    or any(value != 'planner' for value in queued.get('sourceById', {}).values())))):
                if metadata_change is not None:
                    raise metadata_change
                raise NativeStreamRejected('The playback software reports a streamed-track error.')
            retained = order[:index] + order[index+1:]
            targets = state.get('tempoTargets')
            if targets:
                targets = [row for row in targets if row['trackId'] != track_id]
            pending = None
            if metadata_change is None:
                self.check()
                if interrupted is not None:
                    outgoing, receiving = interrupted
                    telemetry = state['telemetry']
                    current = deck_rotation.row(telemetry, outgoing)
                    incoming = deck_rotation.row(telemetry, receiving)
                    target = (receiving,None) if incoming.get('loaded') is False else (
                        (receiving,rejected['engine']['selection_id']) if incoming.get('id') == track_id else None)
                    if (self.pair_decks != interrupted or current.get('id') != order[index-1]['id']
                            or any(deck.get('playing') is not False for deck in telemetry['decks'])
                            or target is None or target != failed_occupant
                            or abs(telemetry['crossfader']-deck_rotation.crossfader_end(outgoing)) > .001):
                        raise NativeStreamRejected('The paused pair changed while replacing the rejected stream.')
                elif not timed:
                    try:
                        _, incoming = copilot_commands.playing_pair({**state,'order':order[:index]})
                    except ValueError as exc:
                        raise NativeStreamRejected('The playing deck changed while the next stream was rejected.') from exc
                    if not (incoming.get('loaded') is False and not incoming.get('id')
                            or incoming.get('loaded') is True and incoming.get('id') == track_id):
                        raise NativeStreamRejected('The incoming deck changed while its stream was rejected.')
                reason = (f"{rejected['title']} was rejected by the playback software. "
                          "Trying the next track in the queue.")
            else:
                self.check()
                actual = metadata_change.track
                if (actual['id'] != track_id or actual.get('engineChecked') is not True
                        or not timed_refill_allowed(state) or state.get('resumeBlocked')
                        or policy.get('sourceById', {}).get(track_id) != 'planner'
                        or any(track['id'] in state.get('setPins', ()) for track in order[index:])):
                    raise metadata_change
                # A new recording or an audible deck invalidates the failed-cue proof.
                copilot_commands.playing_pair(state)
                if self.background_job and any(row['id']==track_id for row in self.background_job.tracks):
                    raise metadata_change
                if queued:
                    pending = self.rebase_preload_draft(queued, order, metadata_change)
                self.analysis_cache.pop(track_id,None)
                if self.background_job:
                    self.background_job.invalidate_cached_recording(track_id)
                reason = (f"{rejected['title']} changed on the playback deck. Keeping the playing track "
                          "and fitting the remaining verified cues.")
            prepared = cue_planner.complete_background_queue(state,retained,[],reason,index,tempo_targets=targets)
            self.verify_analysis_receipts(prepared['analysis'])
            plan = prepared['executionPlan']
            plan['applied'] = True
            with self.availability.lock if metadata_change is not None else nullcontext():
                facts = {}
                if metadata_change is None:
                    self.availability.record(track_id,'native-stream-rejected',reason)
                else:
                    if index < len(retained):
                        successor=retained[index]
                        self.require_available([successor['id']])
                        self.availability.require_track(successor)
                    facts = {'basis': 'native-metadata-changed', 'previousBpm': rejected['bpm'],
                             'checkedBpm': actual['bpm'], 'previousKey': rejected.get('camelot'),
                             'checkedKey': actual.get('camelot')}
                policy['sourceById'].pop(track_id, None)
                self.update(order=retained,setlist=policy,queuedUpdate=pending,tempoTargets=targets,
                            rollingQueue=state['rollingQueue'] if pending else {'status':'ready'},
                            mixPlans=plan['transitions'],**prepared)
            self.event(reason,'queue-skipped',trackId=track_id,**facts)
            return retained,plan

    def stage_committed_cue_recheck(self, client, index, change, owner):
        """Remeasure the last automatic successor while the verified current deck stays live."""
        with self.lock:
            state = self.snapshot()
            order = state['order']
            policy = state['setlist']
            if (index != len(order)-1 or index != state['index']+1 or index < 1
                    or not self.native_analysis or self.decks != deck_rotation.TWO or self.active_playlist_id is not None
                    or state.get('queuedUpdate') or self.background_job or state.get('resumeBlocked')
                    or state.get('tempoTargets') or not timed_refill_allowed(state)
                    or (self.timed_play_retry_scope(),self._transport_generation) != owner
                    or not self.pair_decks or not self.owns_timed_play_window(owner[0][0],self.pair_decks)):
                return None
            rejected = order[index]
            checked = change.track
            track_id = rejected['id']
            old_plan = state.get('executionPlan') or {}
            cues = old_plan.get('selections') or ()
            old_tempo = (old_plan.get('tempoSchedule') or [])[:index]
            selection = (rejected.get('engine') or {}).get('selection_id')
            if (policy['sourceById'].get(track_id) != 'planner' or track_id in policy['lockedIds']
                    or track_id in state.get('setPins',()) or self.pair_decks[1] != change.deck
                    or not old_plan.get('applied') or index >= len(cues) or cues[index].get('replayVerified') is not True
                    or cues[index].get('trackId') != track_id or checked.get('engineChecked') is not True
                    or checked.get('id') != track_id or not selection
                    or (checked.get('engine') or {}).get('selection_id') != selection
                    or ordinary_tail_catalog_witness(checked) != ordinary_tail_catalog_witness(rejected)):
                return None
            try:
                outgoing, incoming = copilot_commands.playing_pair(state)
            except ValueError as error:
                raise PausedMetadataCueChanged('The playback pair changed after the cue moved. Your deck was kept.') from error
            count = number(self.read(client,'deck_count'),2,4)
            if count == 2:
                return None  # Isolated remeasurement needs a dedicated native spare.
            if (count != 4 or as_bool(self.read(client,'automix'))
                    or any(as_bool(self.read(client,'playing',deck)) for deck in (3,4))
                    or (outgoing['deck'],incoming['deck']) != self.pair_decks or incoming.get('loaded') is not True
                    or not self.matches_recording(client,order[index-1],outgoing['deck'])
                    or not as_bool(self.read(client,'playing',outgoing['deck']))
                    or abs(number(self.read(client,'crossfader'),0,1)-deck_rotation.crossfader_end(outgoing['deck'])) > .02):
                raise PausedMetadataCueChanged('The playback pair changed after the cue moved. Your deck was kept.')
            self.guard_paused_cue(client,rejected,change.deck)
            if not as_bool(self.read(client,'loaded',change.deck)):
                raise PausedMetadataCueChanged('The paused deck unloaded during verification. Your deck was kept.')
            beat = number(self.read(client,'beat_position',change.deck),-10000,100000)
            position = number(self.read(client,'position_ms',change.deck),-1200000,1200000)/1000
            if not paused_cue_clock_matches(beat,position,change.clock):
                raise PausedMetadataCueChanged('The paused cue changed during verification. Your cue was kept.')
            if (self.recording_preparation_runway(outgoing['id'],outgoing) < 16
                    or copilot_commands.continuation_runway(state['analysis'],outgoing) < 16):
                return None
            retained = order[:index]
            reason = f"{rejected['title']}'s cue moved on the paused deck. The current track keeps playing while its cue is verified again."
            prepared = cue_planner.complete_background_queue(state,retained,[],reason,index)
            self.verify_analysis_receipts(prepared['analysis'])
            plan = prepared['executionPlan']
            if (plan['selections'] != cues[:index] or (plan.get('tempoSchedule') or []) != old_tempo
                    or plan['transitions'] != old_plan['transitions'][:index-1]):
                return None
            plan['applied'] = True
            before = self.state.copy()
            try:
                policy['sourceById'].pop(track_id,None)
                self.state.update(order=retained,setlist=policy,**prepared,mixPlans=plan['transitions'],
                                  candidates=[checked if row['id']==track_id else row for row in state['candidates']])
                self.revise_queue([row['id'] for row in order],reason=reason,source='planner',announce=False)
                self.state['queuedUpdate'].update(rollingTrackId=track_id,timedScope=timed_catalog_scope(self.state,self.folder),
                    metadataRecheckId=track_id, pausedCueRecheck={'scope':(self.timed_play_retry_scope(),self._transport_generation),
                        'decks':self.pair_decks,'clock':change.clock,'deckCount':int(count),'trackId':track_id})
                if not self.queue_revision_authorized(self.state['queuedUpdate']):
                    raise PausedMetadataCueChanged('The paused cue could not be fenced. Your cue was kept.')
            except (BridgeError,OSError,ValueError):
                self.state.clear()
                self.state.update(before)
                raise
            self.analysis_cache.pop(track_id,None)
            self.event(reason,'analysis',trackId=track_id,basis='native-committed-paused-cue-moved',
                       beatDelta=round(change.beat_delta,6),secondsDelta=round(change.seconds_delta,6))
            return retained,plan

    def rebase_preload_draft(self, queued, order, metadata_change):
        """Keep an independent timed scan while dropping its stale protected cue."""
        track_id = metadata_change.track['id']
        ids = [row['id'] for row in order]
        protected = queued.get('protectedIds', [])
        staged = queued.get('rollingTrackIds') or [queued.get('rollingTrackId')]
        job = self.background_job
        if (not queued.get('timedScope') or not self.queue_revision_authorized(queued)
                or queued['status'] not in ('analyzing', 'needs-analysis', 'ready')
                or protected != ids[:len(protected)]
                or [row['id'] for row in queued['tracks'][:len(ids)]] != ids
                or track_id in staged
                or any(source != 'planner' for source in queued.get('sourceById', {}).values())
                or (job and (job.revision != queued['id'] or any(row['id'] == track_id for row in job.tracks)))):
            raise metadata_change
        rebased = {**queued, 'status': 'analyzing' if job else 'needs-analysis', 'prepared': None,
                   'tracks': [row for row in queued['tracks'] if row['id'] != track_id],
                   'protectedIds': [tid for tid in protected if tid != track_id],
                   'sourceById': {tid: source for tid, source in queued.get('sourceById', {}).items() if tid != track_id}}
        if queued.get('tempoTargets'):
            rebased['tempoTargets'] = [row for row in queued['tempoTargets'] if row['trackId'] != track_id]
        if queued.get('cueChoices'):
            rebased['cueChoices'] = [row for row in queued['cueChoices'] if row['trackId'] != track_id]
        for key in ('partialTracks', 'partialPrepared', 'mixTransitions', 'error', 'failure'):
            rebased.pop(key, None)
        return rebased

    def refresh_preparing_queue(self, order):
        """Refit cues after a native key update without rescanning unchanged candidates."""
        with self.lock:
            queued = self.state.get('queuedUpdate')
            if not queued:
                return
            checked = {track['id']: track for track in order}
            queued['tracks'] = [copy.deepcopy(checked.get(track['id'], track)) for track in queued['tracks']]
            job = self.background_job
            owned = job is not None and job.revision == queued['id'] and (
                queued['status'] == 'analyzing' or bool(queued.get('partialPrepared')))
            if owned:
                queued.update(status='analyzing', prepared=None)
            else:
                queued.update(id=uuid.uuid4().hex, status='needs-analysis', prepared=None)
            # The eventual fit uses the refreshed protected prefix. No plan
            # compiled using the previous key survives, even a partial plan.
            for key in ('partialTracks', 'partialPrepared', 'error', 'failure'):
                queued.pop(key, None)

    def recheck_cue_grid(self, client, deck, track, source, offset):
        """Read the measured cue timestamps again on the exact paused deck."""
        readings = {}
        verified = []
        self.require_recording_identity(track)
        previous_basis = None
        def guard():self.guard_paused_cue(client,track,deck)

        for cue in source['cueCandidates']:
            if cue.get('replayVerified') is not True:
                continue
            basis = cue['recordingDuration'], cue.get('seekCalibration')
            if basis != previous_basis:
                duration = self.cue_seek_duration(client,track,deck,cue,guard)
                previous_basis = basis
            seek_kind = 'seek_fraction_if_paused' if basis[1] is not None else 'seek_fraction'
            replay = seek_kind, duration
            points = (
                (cue['entrySeconds'], cue['entryBeat']),
                (cue['introEndSeconds'], cue['entryBeat'] + cue['maxBlendBeats']),
                (cue['exitSeconds'], cue['exitBeat']),
                (cue['endSeconds'], cue['endBeat']),
            )
            for seconds, _ in points:
                if (seconds,replay) in readings:
                    continue
                guard()
                self.execute(client, Action(seek_kind,deck,(seconds/duration,)))
                self.wait_observed(client, .12)
                if basis[1] is not None:
                    guard()
                readings[seconds,replay] = (
                    number(self.read(client,'position_ms', deck),0,1200000)/1000,
                    number(self.read(client,'beat_position', deck),-10000,100000),
                )
            if all(abs(readings[s,replay][0]-s)<=.2 and abs(readings[s,replay][1]-beat-offset)<=.2
                   for s,beat in points):
                verified.append({**cue, **{key:cue[key]+offset
                    for key in ('anchorBeat','entryBeat','exitBeat','endBeat')},
                    'gridSource':f'{self.backend_name} playback deck replay at measured timestamps'})
        return verified

    def _handoff_cues(self, planned, index, window):
        out_cue, in_cue = planned['selections'][index:index + 2]
        if out_cue['id'] != window.get('candidateId'):
            with self.lock:
                report = self.state.get('analysis') or {}
                record = next((item for item in report.get('tracks', []) if item['id'] == out_cue['trackId']), {})
                out_cue = next((cue for cue in cue_planner.measured_outros(record)
                                if cue['id'] == window.get('candidateId')), None)
        return out_cue, in_cue

    def _measured_loop_bass(self, planned, index, window, incoming_beat, loop_plan):
        out_cue, in_cue = self._handoff_cues(planned, index, window)
        landing = loop_plan.landing_master_beat - window['mixAtBeat']
        landmark = loop_plan.landmark_beat - loop_plan.start_beat
        if any(abs(beat - round(beat)) > .03 for beat in (landing, landmark)):
            return None
        return loop_swap_for_cues(
            out_cue, in_cue, window['mixAtBeat'], incoming_beat, window['fadeBeats'],
            landing_offset=round(landing), landmark_offset=round(landmark),
        )

    def _pause_unheard_incoming(self, client, outgoing, incoming, expected_ids):
        # One bounded, addressed cleanup. An unexpected identity, crossfader,
        # or assignment is manual ownership; do not pause that deck.
        safe_end = deck_rotation.crossfader_end(outgoing)
        try:
            if (not as_bool(self.read(client, 'internal_mixer')) or as_bool(self.read(client, 'mixer_bypassed'))
                    or abs(number(self.read(client, 'crossfader'), 0, 1) - safe_end) > .001
                    or not all(as_bool(self.read(client, 'crossfader_side', deck, deck_rotation.side(deck)))
                               for deck in (outgoing, incoming))
                    or not as_bool(self.read(client, 'playing', outgoing))
                    or self.read(client, 'recording_id', outgoing) != expected_ids[0]
                    or self.read(client, 'recording_id', incoming) != expected_ids[1]):
                return False
            if as_bool(self.read(client, 'playing', incoming)):
                if (abs(number(self.read(client, 'crossfader'), 0, 1) - safe_end) > .001
                        or self.read(client, 'recording_id', incoming) != expected_ids[1]):
                    return False
                self.execute(client, Action('pause', incoming))
            return (self.read(client, 'recording_id', incoming) == expected_ids[1]
                    and not as_bool(self.read(client, 'playing', incoming)))
        except (BridgeError, OSError, ValueError):
            return False

    def _arm_measured_bass(self, client, *, recipe, planned, index, window, incoming_beat, outgoing, incoming,
                           loop_swap=None, band_meter=None):
        """Bind mix timing to the selected measured window before any transport."""
        measured_bass = getattr(client, 'supports_source_signal', False) is True
        if not measured_bass and band_meter is None:
            return None
        out_cue, in_cue = self._handoff_cues(planned, index, window)
        swap = None
        if measured_bass or band_meter is not None:
            bass_cues = (out_cue, in_cue, window['mixAtBeat'], incoming_beat, window['fadeBeats'])
            swap = swap_for_cues(*bass_cues)
            if swap is None and band_meter is not None:
                swap = support_swap_for_cues(*bass_cues)
        if swap is None and loop_swap is None and band_meter is None:
            return None
        if swap is not None:
            recipe['bassSwap'] = swap
        expected_ids = (planned['orderIds'][index], in_cue['trackId'])

        def before_crossfade():
            if loop_swap is not None and self.handoff.incoming_plan is not None:
                recipe['bassSwap'] = loop_swap
            elif swap is None and band_meter is None:
                # The native loop was skipped. Preserve the conventional mix.
                return
            try:
                # The native transport can report Play before it emits the first audio buffer.
                deadline = time.monotonic() + .140
                for attempt in range(5):
                    observed = self.telemetry(client, clock_only=True)
                    if abs(observed['crossfader'] - deck_rotation.crossfader_end(outgoing)) > .001:
                        raise MixerControlChanged('Crossfader moved while checking incoming signal. No crossfade was sent.')
                    pair = observed['decks']
                    outgoing_state, incoming_state = pair[outgoing - 1], pair[incoming - 1]
                    if ((outgoing_state.get('id'), incoming_state.get('id')) != expected_ids
                            or not all(deck.get('playing') for deck in (outgoing_state, incoming_state))):
                        raise MixerControlChanged('The playing pair changed while checking incoming signal. No crossfade was sent.')
                    if not all(as_bool(self.read(client, 'crossfader_side', deck, deck_rotation.side(deck)))
                               for deck in (outgoing, incoming)):
                        raise MixerControlChanged('Deck crossfader assignments changed while checking incoming signal. No crossfade was sent.')
                    level = number(self.read(client, band_meter or 'source_signal_level', incoming), 0, 1)
                    incoming_state = {**incoming_state, 'level': level}
                    remaining = deadline - time.monotonic()
                    signal = (self.mixer.band_signal_proof if band_meter is not None else self.mixer.signal_proof)
                    if remaining >= 0 and (proof := signal(incoming_state, outgoing_state)) is not None:
                        self.mixer.confirm_incoming(
                            incoming_state, outgoing_state, expected_ids=expected_ids,
                        )
                        if 'bassSwap' in recipe:
                            recipe['bassSwapInitialProof'] = proof
                        if band_meter is not None:
                            recipe.update(bandProfileStatus='signal-verified', bandProfileInitialProof=proof)
                        return
                    if attempt == 4 or remaining <= 0:
                        break
                    self.sleep(min(.030, remaining))
                bpm_error = abs(outgoing_state['bpm'] - incoming_state['bpm'])
                elapsed = incoming_state['phaseClock'] - outgoing_state['phaseClock']
                delta = (outgoing_state['phase'] + elapsed * outgoing_state['bpm'] / 60 - incoming_state['phase']) % 1
                phase_error = min(delta, 1 - delta)
                raise MixerControlChanged(
                    'Incoming signal and synchronized phase could not be confirmed. '
                    f'Last readback: source peak {level:.4f}, tempo difference {bpm_error:.3f} BPM, '
                    f'phase difference {phase_error:.3f} beats. The crossfader stays on the outgoing track.'
                )
            except (BridgeError, OSError, ValueError) as exc:
                paused = self._pause_unheard_incoming(client, outgoing, incoming, expected_ids)
                cleanup = ' The incoming deck is paused.' if paused else ' Inspect the incoming deck before resuming.'
                raise MixerControlChanged(str(exc) + cleanup) from exc

        return before_crossfade

    @staticmethod
    def continuous_band_clock(previous, current):
        expected = (current['phaseClock']-previous['phaseClock'])*previous['bpm']/60
        advanced = current['beatPosition']-previous['beatPosition']
        return expected >= 0 and advanced >= -.05 and abs(advanced-expected)<=.30

    def require_band_spares_paused(self, client, pair, decks):
        if not self.native_analysis:
            return
        if self.read(client, 'deck_count') != len(decks):
            raise MixerControlChanged('The physical deck layout changed during the measured handoff.')
        if any(as_bool(self.read(client, 'playing', deck)) for deck in decks if deck not in pair):
            raise MixerControlChanged('Another physical deck started during the measured handoff.')

    def require_band_mix_route(self, client, pair, *, require_outgoing_master):
        outgoing, _ = pair
        if (not as_bool(self.read(client, 'internal_mixer'))
                or as_bool(self.read(client, 'mixer_bypassed')) or as_bool(self.read(client, 'eq_bypassed'))
                or (require_outgoing_master and not as_bool(self.read(client, 'master_deck', outgoing)))
                or any(as_bool(self.read(client, 'load_error', deck)) for deck in pair)
                or not all(as_bool(self.read(client, 'crossfader_side', deck, deck_rotation.side(deck))) for deck in pair)):
            raise MixerControlChanged('The measured overlap routing changed. No final fade or outgoing Pause was sent.')

    def prove_band_fade_route(self, client, pair, ids, decks, fader, *, endpoint=False, previous=None):
        """Read the addressed pair's routed meter, internal mixer, and native bar clocks."""
        self.require_band_mix_route(client, pair, require_outgoing_master=not endpoint)
        observed = self.telemetry(client, clock_only=True)
        out, inc = (observed['decks'][deck-1] for deck in pair)
        if ((out.get('id'), inc.get('id')) != ids or not all(d.get('playing') for d in (out, inc))
                or any(d.get('playing') for d in observed['decks'] if d.get('deck') not in pair)
                or abs(observed['crossfader']-fader) > (.001 if endpoint else .005)):
            raise MixerControlChanged('The measured overlap playing pair or crossfader changed.')
        proof = self.mixer.band_signal_proof(inc, out)
        if (proof is None or (not endpoint and out['level'] < .01)
                or (previous is not None and not all(self.continuous_band_clock(old,new)
                                                     for old,new in zip(previous,(out,inc),strict=True)))):
            raise MixerControlChanged('Routed playback or bar alignment was not confirmed. No final fade or outgoing Pause was sent.')
        if not endpoint:
            self.require_band_spares_paused(client,pair,decks)
        return {**proof, 'meter':'signal_level', 'outgoingLevel':out['level'], 'crossfader':observed['crossfader']}, out

    @staticmethod
    def timed_handoff_route_matches(read, active, incoming, physical_decks):
        """Verify native ownership with the crossfader sampled last."""
        return (as_bool(read('master_deck',active)) and as_bool(read('playing',active))
                and not any(as_bool(read('playing',deck)) for deck in physical_decks if deck!=active)
                and all(as_bool(read('crossfader_side',deck,deck_rotation.side(deck))) for deck in (active,incoming))
                and abs(number(read('crossfader'),0,1)-deck_rotation.crossfader_end(active))<=.02)

    def observe_timed_mixer_exit(self, client, active, incoming, current, expected_id, goal,
                                 prepared_handoff=None, cue=None, tracks=(), physical_decks=()):
        """Finish a fresh mixer readback on the bar instead of starting it there."""
        beat = current['beatPosition']
        beat_seconds = 60/max(40,current['bpm'])
        for attempt in range(3):
            self.check()
            with self.lock:
                control = self.state['copilot']
                if control['held'] or (control.get('command') or {}).get('status') == 'pending':
                    return None
            began = time.monotonic()
            read_started_at = time.time() if prepared_handoff is not None else None
            reading = self.telemetry(client, clock_only=True)
            outgoing, cued = reading['decks'][active-1], reading['decks'][incoming-1]
            if (outgoing['id'] != current['id'] or outgoing['playing'] is not True
                    or cued.get('id') != expected_id or cued['playing'] is not False
                    or abs(reading['crossfader']-deck_rotation.crossfader_end(active))>.02):
                raise MixerControlChanged('The playing pair changed before the handoff. No transition was sent.')
            self.mixer.validate_armed(client)
            if prepared_handoff is not None:
                def read_launch(field, deck=None, argument=None):
                    return prepared_handoff.read_field(client,field,deck,argument)

                position = cued.get('position')
                native_tempo = number(read_launch('bpm',active),40,300)
                cued_tempo = number(read_launch('bpm',incoming),40,300)
                if (not self.matches_recording(client,tracks[0],active)
                        or not self.matches_recording(client,tracks[1],incoming)
                        or abs((paused_beat:=number(read_launch('beat_position',incoming),-10000,100000))-cue['entryBeat'])>.2
                        or (position is not None and abs(position-cue['entrySeconds'])>.2)
                        or abs(native_tempo-cued_tempo)>.15
                        or not self.timed_handoff_route_matches(read_launch,active,incoming,physical_decks)):
                    raise MixerControlChanged('The cue, tempo or sync reference changed before the handoff. No Play was sent.')
                reading = {**reading,'decks':list(reading['decks'])}
                reading['decks'][active-1] = {**outgoing,'bpm':native_tempo}
                reading['decks'][incoming-1] = {**cued,'bpm':cued_tempo}
                beat_seconds = 60/native_tempo
            sampled_at = time.monotonic()
            observed = number(prepared_handoff.read_field(client,'beat_position',active) if prepared_handoff is not None
                              else self.read(client,'beat_position',active),-10000,100000)
            duration = time.monotonic()-began
            if observed < beat-.2:
                raise MixerControlChanged('The outgoing beat clock moved before the handoff. No transition was sent.')
            if observed >= goal or attempt == 2:
                if prepared_handoff is not None and type(position) in (int,float) and math.isfinite(position):
                    reading['incomingCueProof'] = guarded_incoming_cue(expected_id,incoming,paused_beat,position,cue,read_started_at)
                return observed, duration, reading, sampled_at
            # Aim just inside the one-beat window using the cost of this
            # connection's last read group. The next group is fully re-read.
            delay = (goal-observed+.125)*beat_seconds-duration
            if delay > 0:
                if prepared_handoff is not None and not self.state.get('entryCadence'):
                    self.wait_observed(client,delay)
                else:
                    self.sleep(delay)
            beat = observed

    def require_playlist_opening_exit(self, window, outgoing, readback_duration):
        """Cross-check the first handoff against the exact startup media receipt."""
        startup = self.state.get('startup') or {}
        native_bpm = startup.get('playlistOpeningNativeBpm')
        if (native_bpm is None or window.get('playlistOpeningNativeBpm') != native_bpm
                or window.get('entrySeconds') != startup.get('entrySeconds')
                or startup.get('openingId') != outgoing.get('id')):
            raise MixerControlChanged('The playlist opening clock was lost before the handoff. No Play was sent.')
        # The elapsed read precedes the final beat read in this group. Verify
        # the same measured region without another native query on the beat.
        position = number(outgoing.get('position'),-3600,86_400)
        exit_seconds = window['exitSeconds']
        if (abs(outgoing['bpm']-native_bpm)>.15
                or position < exit_seconds-readback_duration-CUE_REPLAY_TOLERANCE
                or position > exit_seconds+60/native_bpm+CUE_REPLAY_TOLERANCE):
            raise MixerControlChanged('The playlist opening position changed before the handoff. No Play was sent.')

    def retime_after_stems_loss(self, current, window, fade_beats, interval, elapsed_loop_seconds):
        state = self.snapshot()
        if 'playlistOpeningNativeBpm' in window:
            return copilot_commands.retime(state,current,fade_beats,actual_entry=window,entry_interval=interval,
                                          elapsed_loop_seconds=elapsed_loop_seconds,cadence_stage='opening-stems-fallback')
        changed = copilot_commands.retime(state,current,fade_beats)
        changed['basis']='measured-continuation-exit'
        return changed

    def later_exit_physical_runway(self, client, pair, outgoing):
        """Use current native duration and elapsed playhead for a late handoff."""
        active = pair[0]
        duration = number(self.read(client,'duration_ms',active),1,86_400_000)
        position = number(self.read(client,'position_ms',active),-3_600_000,86_400_000)/1000
        if any(as_bool(self.read(client,'loop_active',deck)) for deck in pair):
            return 0
        return self.recording_preparation_runway(outgoing['id'],{
            **outgoing,'position':position,'controls':{'durationMs':duration}})

    def later_exit_allowed(self):
        state = self.state
        return timed_refill_allowed(state) and not (state.get('resumeBlocked') or state.get('cleanupPending'))

    def playlist_later_exit_allowed(self, playlist, scope, pair, tracks):
        """A fixed playlist can retime its exact pair without giving it queue edit authority."""
        state = self.state
        receipt = state.get('playlist') or {}
        index = state['index']
        if (index < 0 or playlist is not self.fixed_playlist or playlist.id != self.active_playlist_id or not playlist.owns(state)
                or receipt.get('status') not in ('ready','playing') or receipt.get('orderMode') != playlist.order_mode
                or not self.native_analysis or self.decks != deck_rotation.TWO or not state.get('entryCadence')
                or state.get('resumeBlocked') or state.get('cleanupPending') or state['setlist']['allowReorder']
                or dj_settings.lead(state) != 'all' or not self.owns_timed_play_window(scope,pair)
                or (self.folder or {}).get('id') != playlist.folder['id'] or not playlist.order_matches(state['order'])):
            return False
        selected = state['order'][index:index+2]
        originals = playlist.tracks[index:index+2]
        if not (len(selected) == len(originals) == len(tracks) == 2):
            return False
        for planned, current, original in zip(tracks,selected,originals,strict=True):
            selection = (original.get('engine') or {}).get('selection_id')
            if (not is_digest(selection) or planned['id'] != current['id'] or current['id'] != original['id']
                    or any((row.get('engine') or {}).get('selection_id') != selection for row in (planned,current))):
                return False
        return True

    def retry_timed_exit(self, client, expired, pair, authority, current, window, cue, interval, elapsed_loop,
                         *, fixed_later_playlist=None):
        """Find one new verified exit after a measured deadline with no Play sent."""
        missed = expired.handoff
        deadline = getattr(client, 'native_deadline', None)
        if (not callable(deadline) or missed is None or missed.dispatched or missed.play_receipt is not None
                or missed.loop or missed.ramps or (fixed_later_playlist is not None and expired.decks != deck_rotation.FOUR)):
            return None

        def owns_retry():
            return (self.owns_timed_play_window(expired.scope,pair) and not self.state.get('resumeBlocked')
                    and (self.state.get('cadenceControl') or {}).get('status')!='pending'
                    and self.timed_play_retry_scope()==authority)

        def allows_later_exit():
            if fixed_later_playlist is None:
                return self.later_exit_allowed()
            return self.playlist_later_exit_allowed(fixed_later_playlist,expired.scope,pair,expired.tracks)

        with self.lock:
            if not owns_retry() or (fixed_later_playlist is not None and not allows_later_exit()):
                return None
        active,incoming = pair
        goal = window['mixAtBeat']
        cutoff = time.monotonic()+2
        proof = NativeHandoff(self.q,self.send,self.sleep)
        try:
            with deadline(cutoff):
                if self.native_analysis and self.read(client,'deck_count') != len(expired.decks):
                    return None
                checked = self.observe_timed_mixer_exit(client,active,incoming,current,expired.tracks[1]['id'],
                                                       current['beatPosition'],proof,cue,expired.tracks,expired.decks)
            if checked is None or time.monotonic()>=cutoff or checked[0] <= goal+TIMED_PLAY_WINDOW_BEATS:
                return None
            observed,duration,reading,sampled_at = checked
            outgoing = {**reading['decks'][active-1], 'beatPosition':observed}
            if abs(outgoing['bpm']-current['bpm'])>.15:
                return None
            options = {'entry_interval':interval, 'actual_entry':window, 'elapsed_loop_seconds':elapsed_loop}
            with self.lock:
                if not owns_retry():
                    return None
                replacement = None
                if fixed_later_playlist is None:
                    try:
                        replacement = copilot_commands.retime(self.snapshot(),outgoing,window['fadeBeats'],
                            latest_beat=goal+min(16,outgoing['bpm']*8/60),cadence_stage='play-window-retry',**options)
                    except copilot_commands.NoVerifiedHandoff:
                        pass
            later = replacement is None
            if later:
                with self.lock:
                    if interval is None or not allows_later_exit():
                        return None
                # The timing target already failed. Keep the exact prepared
                # pair and look for one later replayed window before the record ends.
                with deadline(cutoff):
                    runway = self.later_exit_physical_runway(client,pair,outgoing)
                with self.lock:
                    if not owns_retry() or not allows_later_exit():
                        return None
                    age = max(0,time.monotonic()-sampled_at)
                    physical = runway-age
                    if physical<=0:
                        return None
                    rate = outgoing['bpm']/60
                    fade = window['fadeBeats']
                    replacement = copilot_commands.retime(self.snapshot(),outgoing,fade,
                        latest_beat=observed+physical*rate-fade-TIMED_PLAY_WINDOW_BEATS,
                        dispatch_slack_beats=TIMED_PLAY_WINDOW_BEATS,
                        minimum_exit_beat=observed+age*rate+copilot_commands.HANDOFF_LEAD_BEATS,
                        cadence_stage='later-play-window-retry',**options)
            with self.lock:
                if not owns_retry() or (later and not allows_later_exit()):
                    return None
                if time.monotonic()>=cutoff:
                    return None
                replacement['rescheduledFromBeat'] = goal
                self.event(('The Play window expired before dispatch. Waiting for a later verified handoff.' if later else
                            'The Play window expired before dispatch. Waiting for a nearby measured handoff.'),
                           'timing', missedBeat=goal, observedBeat=observed, nextBeat=replacement['mixAtBeat'],
                           readbackSeconds=duration, **({'stage':'rolling-later-verified-exit'} if later else {}))
                reading['decks'][active-1] = outgoing
                return reading,replacement,later
        except (BridgeError,OSError,ValueError):
            return None  # Keep the original release/hold path on ambiguous readback.

    def incoming_loop_intro(self, track, cue):
        """Find a candidate while there is runway to read verified analysis."""
        evidence = next((item for item in (self.snapshot().get('analysis') or {}).get('tracks', [])
                         if item['id'] == track['id']), None)
        if evidence is None:
            return None
        try:
            options = {'read_features': self.analysis_backend.read_features} if self.analysis_backend else {}
            rows = cue_planner.measured_rows(evidence, **options)
            return find_short_intro(cue, evidence, rows, track['bpm'], cue_planner.window_stats)
        except (ValueError, KeyError):
            return None

    def confirm_scoped_opening(self, client, track, entry_beat, owner):
        """Recover on the original worker if an exact scoped Play is unconfirmed."""
        def authorize():
            self.check()
            state = self.state
            if (not state['active'] or state['phase'] != 'loading' or state['startedAt'] is not None
                    or (state['id'],state.get('startRequestId')) != (owner['sessionId'],owner['startRequestId'])
                    or not state['order'] or state['order'][0]['id'] != track['id']):
                raise BridgeError('The scoped opening owner changed.')

        dispatched = False
        try:
            with self.preparation_authority(authorize):
                self.execute(client, Action('start', 1))
            dispatched = True
            return confirm_started(self, client, 1, track['id'], entry_beat)
        except (BridgeError, OSError, ValueError):
            self.check()
            receipt = {**owner, 'recordingId':track['id'], 'deck':1, 'status':'manual-attention'}

            if dispatched:
                try:
                    with self.connect(timeout=.4, budget_seconds=3) as recovery:
                        if self.playback is None:
                            native_count = number(self.read(recovery, 'deck_count'), 2, 4)
                            if native_count not in (2, 4):
                                raise BridgeError('The native deck layout could not be confirmed.')
                            decks = range(1, int(native_count) + 1)
                        else:
                            decks = self.decks
                        if (any(as_bool(self.read(recovery, 'playing', deck)) for deck in decks if deck != 1)
                                or not self.matches_recording(recovery, track, 1)):
                            raise BridgeError('The exact opening no longer owns native playback.')
                        if as_bool(self.read(recovery, 'playing', 1)):
                            if not self.matches_recording(recovery, track, 1):
                                raise BridgeError('The opening recording changed before Pause.')
                            with self.preparation_authority(authorize):
                                self.execute(recovery, Action('pause', 1))
                        if (as_bool(self.read(recovery, 'playing', 1))
                                or not self.matches_recording(recovery, track, 1)):
                            raise BridgeError('Pause of the exact opening was not confirmed.')
                    receipt.update(status='paused', confirmedAt=time.time())
                except (BridgeError, OSError, ValueError):
                    pass
            with self.lock:
                authorize()
                self.state['scopedStartCleanup'] = receipt
            raise

    def start_rolling_opening(self, recording_id, *, startup_id, expected_session_id, expected_folder,
                              first_release=None, replaces_rejected=None, replaces_stalled=None, manual_playing=None, authorize_request=None,
                              curator_artist=None):
        """Admit one exact recording for a fresh already-authorized rolling start."""
        from hyphy_engine.hyphy_curator_refill import curated_artist_name
        from hyphy_engine.native_sources import exact_native_catalog_reference
        from hyphy_engine.vdj_catalog import VirtualDJCatalog

        anchor = curated_artist_name(curator_artist)
        if curator_artist is not None and anchor is None:
            raise ValueError('The requested artist needs a bounded catalog name.')
        with self.lock:
            state=self.state
            cadence_setting = '' if self.mix_cadence_saved else setting('ROLLING_ENTRY_CADENCE', '').strip()
            try:
                entry_cadence = validate_entry_cadence([int(item) for item in cadence_setting.split(',')]) if cadence_setting else None
            except ValueError as error:
                raise ValueError('Set ROLLING_ENTRY_CADENCE to one to eight comma-separated intervals between 30 and 180 seconds.') from error
            if manual_playing and (not callable(authorize_request) or replaces_rejected is not None
                    or not (scope:=playback_requests.manual_playing_scope(state))
                    or any(manual_playing.get(key)!=value for key,value in scope.items())
                    or manual_playing['id']==recording_id):
                raise ValueError('The playing manual recording cannot be replaced by this opener.')
            if (not self.native_analysis or not is_digest(expected_folder)
                    or (replaces_rejected is not None and not is_digest(replaces_rejected))
                    or (replaces_stalled is not None and not valid_stalled_opening_cue(replaces_stalled,replaces_rejected))
                    or (self.folder or {}).get('id')!=expected_folder or state['id']!=expected_session_id
                    or not isinstance(startup_id,str) or not re.fullmatch(r'[0-9a-f]{32}',startup_id)
                    or state['active'] or (state['order'] and not manual_playing) or state.get('queuedUpdate') or state.get('resumeBlocked')
                    or state.get('setPins') or not state['setlist']['allowReorder'] or state['setlist']['lockedIds']
                    or dj_settings.lead(state) not in (('off','all') if manual_playing else ('all',))
                    or state['copilot'].get('held')
                    or (state['copilot'].get('command') or {}).get('status')=='pending'
                    or (not manual_playing and any(d.get('playing') for d in (state.get('telemetry') or {}).get('decks',[])))):
                raise ValueError('The current booth cannot start this exact rolling opening.')
            if isinstance(self.catalog,VirtualDJCatalog):
                candidate=next((row for row in state['candidates'] if row['id']==recording_id),{})
                if not exact_native_catalog_reference(recording_id,candidate.get('catalog')):
                    raise ValueError('This recording cannot use the guarded service opening.')
            before={**state,'events':state['events'].copy()}
            try:
                if manual_playing:
                    authorize_request()
                    state['order']=[]
                self.plan([recording_id],state['secondsPerTrack'],0,state.get('maxTempoShift',8),'phrase',
                          _single_rolling_opener=True,_archive_boundary=False,use_mix_cadence=entry_cadence is None)
                if first_release:
                    state['order'][0]['firstRelease'] = copy.deepcopy(first_release)
                state['curatorOpeningArtist'] = anchor
                state.pop('curatorNamedOpener',None)
                state.pop('curatorOpeningStyleHints',None)
                return self.start(immediate=True,initialize_mixer=True,rolling_queue=True,startup_id=startup_id,
                                  _single_rolling_opener=True,
                                  **({'entry_cadence':entry_cadence} if entry_cadence else {}),
                                  **({'_manual_playing':manual_playing,'_authorize_request':authorize_request}
                                     if manual_playing else {}),
                                  **({'_replaces_rejected':replaces_rejected} if replaces_rejected else {}),
                                  **({'_replaces_stalled':replaces_stalled} if replaces_stalled is not None else {}))
            except (BridgeError,ValueError,OSError):
                self.state.clear()
                self.state.update(before)
                raise

    def start(self, resume=False, initialize_mixer=False, immediate=False, adopt_mixer=False, resume_paused=False,
              held_recording=None, rolling_queue=False, entry_cadence=_UNSET_ENTRY_CADENCE, loop_handoffs=False, loop_strategy=None,
              request_id=None, expected=None, *, startup_id=None, trajectory=None, opening_variety=True,
              _single_rolling_opener=False, _replaces_rejected=None, _replaces_stalled=None,
              _manual_playing=None, _authorize_request=None, _fixed_playlist=None):
        from hyphy_engine.rolling_queue import RollingQueue

        if ((request_id is not None or expected is not None)
                and (not isinstance(request_id, str) or not re.fullmatch(r'[0-9a-f]{32}', request_id)
                     or not isinstance(expected, dict) or set(expected) != {'sessionId','planId','trackIds'}
                     or resume or immediate)):
            raise ValueError('Guarded Start needs one exact prepared plan and a request ID. No control was sent.')
        if startup_id is not None and (not immediate or resume or not isinstance(startup_id, str)
                                       or not re.fullmatch(r'[0-9a-f]{32}', startup_id)):
            raise ValueError('An opening receipt requires one immediate start. No control was sent.')
        snapshot = self.snapshot()
        if snapshot['playlistOwnsQueue']:
            owned=self.fixed_playlist
            if (owned is None or owned.id!=self.active_playlist_id or not owned.owns(snapshot)
                    or not resume and _fixed_playlist is not owned):
                raise ValueError('Use the saved playlist play control for this ordered set.')
            _fixed_playlist=owned
        for track in snapshot['order']:
            self.require_recording_identity(track)
        self.dig_restart()
        planned=snapshot.get('executionPlan')
        if entry_cadence is _UNSET_ENTRY_CADENCE:
            entry_cadence=snapshot.get('entryCadence') if resume or (planned or {}).get('applied') else None
            if not resume and not (planned or {}).get('applied'):
                # An explicit genre trajectory owns its entry sequence. Other new
                # sets take the current preference before any native load.
                snapshot['secondsPerTrack'],entry_cadence=dj_settings.mix_entry_timing(snapshot,allow_timed=not trajectory)
        entry_cadence = validate_entry_cadence(entry_cadence)
        if trajectory is not None:
            trajectory = genre_trajectory.validate(trajectory)
            if resume or not rolling_queue or entry_cadence or snapshot['mixStyle']!='phrase':
                raise ValueError('A new genre trajectory needs an ordinary rolling phrase set.')
        cadence_anchor = snapshot.get('entryCadenceAnchor',0) if resume else 0
        if loop_strategy is None:
            loop_strategy = 'outgoing' if loop_handoffs else snapshot.get('loopStrategy', 'none') if resume else 'none'
        if loop_strategy not in ('none', 'outgoing', 'incoming'):
            raise ValueError('Choose none, outgoing or incoming for the handoff loop strategy.')
        if loop_handoffs and loop_strategy != 'outgoing':
            raise ValueError('Specify either the legacy outgoing loop or one loop strategy.')
        if (entry_cadence or loop_strategy != 'none') and snapshot['mixStyle'] != 'phrase':
            raise ValueError('Timed entries and loop handoffs require a measured phrase-mixing set.')
        rolling = _fixed_playlist or (RollingQueue(self.discovery) if rolling_queue else None)
        if snapshot.get('resumeBlocked'):
            raise ValueError('Native automation cleanup is unconfirmed. Stop playback and verify cleanup before starting another set.')
        immediate=bool(immediate and not resume and not (planned or {}).get('applied'))
        if startup_id is not None and not immediate:
            raise ValueError('The opening preparation changed before Start. No control was sent.')
        if immediate and not self.native_analysis:
            raise ValueError('This backend needs a prepared set before starting playback.')
        single = (_single_rolling_opener and immediate and rolling is not None and startup_id
                  and trajectory is None and loop_strategy=='none' and not snapshot.get('tempoTargets')
                  and snapshot['mixStyle']=='phrase' and len(snapshot['order'])==1)
        if (_replaces_rejected is not None and (not single or not is_digest(_replaces_rejected))
                or _replaces_stalled is not None and not valid_stalled_opening_cue(_replaces_stalled,_replaces_rejected)):
            raise ValueError('A replacement needs one conclusively rejected opening load.')
        if _manual_playing and (not single or not callable(_authorize_request)):
            raise ValueError('A manual handoff needs one guarded opening recording.')
        if ((snapshot['phase'] not in (('ready', 'completed', 'stopped', 'takeover', 'error') if immediate else ('ready', 'completed', 'stopped', 'takeover'))
             and not (resume and copilot_commands.resumable(snapshot))) or not single and len(snapshot['order']) < 2):
            raise ValueError('Build a set before starting playback.')
        if immediate:planned=None
        if single:
            order=snapshot['order']
        else:
            order = validate_order([t['id'] for t in snapshot['order']], snapshot['candidates'], snapshot.get('maxTempoShift',8),
                                   snapshot['secondsPerTrack'],snapshot.get('tempoTargets'),
                                   frozen=(planned or {}).get('tempoSchedule'),opening=(planned or {}).get('targetBpm'),
                                   fixed=snapshot['mixStyle']=='quick',
                                   history_prefix=[t['id'] for t in snapshot['order'][:max(0,snapshot['index'])]] if resume else [],
                                   retained_final_resume=bool(resume and snapshot['index']==len(snapshot['order'])-1 and
                                       (planned or {}).get('applied') and (planned or {}).get('orderIds')==[t['id'] for t in snapshot['order']]),
                                   playlist_order=_fixed_playlist is not None)
        if not immediate and snapshot['mixStyle']=='phrase' and not (snapshot.get('analysis') or {}).get('cueVersion'):
            raise ValueError('Analyze this set and apply a measured mix plan before starting.')
        if not immediate and (planned or (snapshot.get('analysis') and snapshot['analysis'].get('cueVersion'))):
            if not snapshot.get('analysis') or not snapshot.get('aiReview'):
                raise ValueError('The analyzed mix plan lost its source evidence. Prepare and plan again.')
            if not planned or not planned.get('applied'):
                raise ValueError('Apply the analyzed mix plan before starting this set.')
            checked_plan=cue_planner.compile_plan(snapshot['aiReview'],snapshot['analysis'],order,
                                                  snapshot['secondsPerTrack'],snapshot['mixStyle'])
            if checked_plan['id']!=planned['id']:
                raise ValueError('The analyzed mix plan changed. Apply it again before starting.')
            self.verify_analysis_receipts(snapshot['analysis'])
        def ready(client,track,deck,target,index,override=None,*,measured_rearm=False,effective_tempo=None,keep_loaded=False):
            nonlocal order,planned
            guarded_pitch={'guarded_pitch':True} if effective_tempo is not None else {}
            # A measured rearm can leave the browser untouched. If its exact
            # locator is absent, select() resets an active search before browsing.
            if not (measured_rearm or keep_loaded) and self.catalog_job and getattr(self.catalog_job,'rolling',False):
                self.catalog_job.resume_search()
            selected = override or planned
            if len(self.decks)>2:self.release_preparation(client,deck)
            if effective_tempo is not None:target=effective_tempo
            elif selected and selected.get('tempoSchedule'):target=selected['tempoSchedule'][index]['fromBpm']
            try:
                if selected:
                    options = {'measured_rearm':True} if measured_rearm else {}
                    if keep_loaded:
                        options['keep_loaded'] = True
                    self.prepare_deck(client,track,deck,target,cue=selected['selections'][index],**options,**guarded_pitch)
                else:self.prepare_deck(client,track,deck,target)
            except CueGridOriginChanged as exc:
                if override or not selected:
                    raise
                live = self.snapshot()
                analysis = live['analysis']
                review = live['aiReview']
                source = next(row for row in analysis['tracks'] if row['id']==track['id'])
                source['cueCandidates'] = self.recheck_cue_grid(client,deck,track,source,exc.offset)
                if not any(row['id']==selected['selections'][index]['id'] for row in source['cueCandidates']):
                    raise BridgeError('The prepared cue grid could not be confirmed on the playback deck. No playback was started.')
                analysis['fingerprint'] = cue_planner.fingerprint(analysis['tracks'])
                review['analysisFingerprint'] = analysis['fingerprint']
                refreshed = cue_planner.compile_plan(review,analysis,order,snapshot['secondsPerTrack'],snapshot['mixStyle'])
                self.verify_analysis_receipts(analysis)
                self.prepare_deck(client,track,deck,target,cue=refreshed['selections'][index],checked=exc.track,**guarded_pitch)
                refreshed['applied'] = True
                self.update(analysis=analysis,aiReview=review,executionPlan=refreshed,mixPlans=refreshed['transitions'])
                self.refresh_preparing_queue(order)
                planned = refreshed
                self.event(f"{track['title']}: cue timestamps verified on the playback deck after a beat-grid origin change.",'analysis')
            except TrackMetadataChanged as exc:
                if not override and not selected and snapshot['mixStyle']=='quick':
                    checked=exc.track
                    if checked['id']!=track['id']:raise
                    self.prepare_deck(client,checked,deck,target,checked=checked)
                    with self.lock:
                        order[index]=checked
                        candidates=[checked if t['id']==checked['id'] else t for t in self.state['candidates']]
                        self.update(order=copy.deepcopy(order),candidates=candidates)
                        queued=self.state.get('queuedUpdate')
                        if queued:
                            queued['tracks']=[copy.deepcopy(checked) if t['id']==checked['id'] else t for t in queued['tracks']]
                    self.event(f"{track['title']}: native metadata refreshed at the set tempo.",'analysis')
                    return
                if override or not selected:raise
                revised,prepared=self.refresh_key_plan({**self.snapshot(),'order':order,'executionPlan':planned},exc.track,index)
                newplan=prepared['executionPlan']
                if effective_tempo is None and newplan.get('tempoSchedule'):target=newplan['tempoSchedule'][index]['fromBpm']
                self.prepare_deck(client,revised[index],deck,target,cue=newplan['selections'][index],checked=exc.track,
                                  **guarded_pitch)
                newplan['applied']=True
                self.update(order=revised,**prepared,mixPlans=newplan['transitions'])
                self.refresh_preparing_queue(revised)
                order,planned=revised,newplan
                self.event(f"{track['title']}: native key refined; upcoming handoff recalculated locally.",'analysis')
        def preload_following(client,deck,target,index,*,effective_tempo=None,interrupted=None,failed_occupant=None):
            nonlocal order,planned
            prefer_exact = (rolling is not None and bool(planned and planned.get('applied'))
                            and recording_digest(order[index]['id'],namespace=self.loader.namespace) is not None)
            with self.observed_tempo_preparation(effective_tempo is not None):
                metadata_recovered = False
                while index < len(order):
                    self.check()
                    with self.lock:
                        preload_owner = (self.timed_play_retry_scope(),self._transport_generation) if entry_cadence else None
                    try:
                        authority = nullcontext()
                        if failed_occupant is not None:
                            scope = self.timed_play_retry_scope(),self._transport_generation

                            def authorize_replacement():
                                self.check()
                                if (not self.owns_timed_play_window(scope[0][0],interrupted)
                                        or (self.timed_play_retry_scope(),self._transport_generation) != scope
                                        or not self.state.get('rollingQueue') or self.state.get('resumeBlocked')
                                        or dj_settings.lead(self.state) != 'all' or not self.state['setlist']['allowReorder']):
                                    raise MixerControlChanged('Stream replacement lost playback ownership.')

                            authority = self.preparation_authority(authorize_replacement,failed_occupant=failed_occupant)
                        stream_watch = (self.observe_preload_stream_loss(
                            client,self.pair_decks,order[index-1:index+1],planned,index)
                            if prefer_exact and not interrupted and index>0 and self.pair_decks and
                            self.pair_decks[1]==deck and self.state['index']==index-1 else nullcontext())
                        with authority, stream_watch:
                            ready(client,order[index],deck,target,index,measured_rearm=prefer_exact or failed_occupant is not None,
                                  effective_tempo=effective_tempo)
                    except PausedCueMoved as exc:
                        if interrupted or not rolling or not preload_owner:
                            raise
                        self.telemetry(client,clock_only=True)
                        recovery = self.stage_committed_cue_recheck(client,index,exc,preload_owner)
                        if recovery is None:
                            raise
                        order,planned = recovery
                        return
                    except NativeStreamRejected as exc:
                        if not entry_cadence or interrupted:
                            self.telemetry(client,clock_only=True)
                        failed_occupant = exc.failed_occupant if interrupted else None
                        order,planned = self.substitute_rejected_preload(index,interrupted=interrupted,
                                                                        failed_occupant=failed_occupant)
                    except TrackMetadataChanged as exc:
                        if interrupted or metadata_recovered or not rolling or not entry_cadence:
                            raise
                        self.telemetry(client,clock_only=True)
                        order,planned = self.substitute_rejected_preload(index,metadata_change=exc)
                        rolling.missed.add(exc.track['id'])
                        metadata_recovered = True
                    else:
                        return
        def work(client):
            nonlocal order,planned,entry_cadence,cadence_anchor
            if _fixed_playlist is not None and not resume:
                self.require_paused_playlist_decks(client,prepare=True)
            self.update(rollingQueue={'status': 'ready'} if rolling else None,
                        secondsPerTrack=snapshot['secondsPerTrack'],entryCadence=entry_cadence,
                        entryCadenceAnchor=cadence_anchor,entryCadenceRevision=snapshot.get('entryCadenceRevision') if resume else None,
                        genreTrajectory=snapshot.get('genreTrajectory') if resume else genre_trajectory.begin(trajectory) if trajectory else None,
                        loopHandoffs=loop_strategy == 'outgoing',
                        loopStrategy=loop_strategy, timedContinuation=[])
            if not immediate and not resume:self.update(startup=None)
            before = client.status()
            if before['automix'] or (not resume and not _manual_playing and any(d['playing'] for d in before['decks'])):
                raise BridgeError('Pause both decks and turn Automix off before starting this set.')
            if planned and any(r['durationBeats'] for r in planned.get('tempoSchedule',[])) and as_bool(self.read(client,'linked_pitch')):
                raise BridgeError('Turn off linked pitch before starting a set with tempo ramps. Playback was not started.')
            # The decks this set plays through. A resumed set keeps the
            # rotation it started with; a new one takes what the layout allows.
            saved=tuple(snapshot.get('deckRotation') or deck_rotation.TWO)
            if _fixed_playlist is not None:self.decks=deck_rotation.TWO
            elif resume:self.decks=saved if saved in (deck_rotation.TWO,deck_rotation.FOUR) else deck_rotation.TWO
            else:self.decks=self.choose_rotation(client)
            self.active_deck=None;self.pair_decks=None
            if not resume:self.failed_opening_spare=None
            self.update(deckRotation=list(self.decks))
            nxt=lambda deck:deck_rotation.following(deck,self.decks)
            if not resume and any(as_bool(self.read(client,'playing', deck)) for deck in self.decks[2:]):
                raise BridgeError('Pause every deck before starting this set.')
            target = planned['targetBpm'] if planned else order[0]['bpm']
            if snapshot['mixStyle']=='quick':self.update(quickTargetBpm=target)
            resume_window = None
            paused_current = False
            if immediate:
                from hyphy_engine.opening_playback import start_and_prepare
                order,planned,t,resume_window=start_and_prepare(self,client,order,startup_id=startup_id,
                    opening_variety=opening_variety,**({'playlist':True} if _fixed_playlist is not None else {}),
                    **({'single':True,'rolling':rolling} if single else {}),
                    **({'manual_playing':_manual_playing,'authorize_request':_authorize_request}
                       if _manual_playing else {}),
                    **({'replaces_rejected':_replaces_rejected} if _replaces_rejected else {}),
                    **({'replaces_stalled':_replaces_stalled} if _replaces_stalled is not None else {}))
                target=planned['targetBpm'];active,index=(3-_manual_playing['deck'] if _manual_playing else 1),0
            elif resume:
                if not planned or not copilot_commands.resumable(snapshot):
                    raise BridgeError('Resume needs a measured set in manual takeover.')
                t = self.telemetry(client)
                current, _ = (copilot_commands.resume_pair({**snapshot, 'telemetry': t},allow_paused=True) if resume_paused
                              else copilot_commands.playing_pair({**snapshot, 'telemetry': t}))
                paused_current = current['playing'] is False
                if held_recording is not None and (not paused_current or [current['deck'], current['id']] != held_recording[1:]):
                    raise BridgeError('The held recording changed before handback. No playback was started.')
                active, index = current['deck'], snapshot['index']
                if _fixed_playlist is not None:
                    self.require_paused_playlist_decks(client,prepare=True,playing_deck=active if not paused_current else None)
                final = index == len(order)-1
                resume_window = copilot_commands.retime(snapshot, current, 0 if final else planned['transitions'][index]['fadeBeats'], final)
                # A changing tempo route was cancelled on takeover. Resuming it
                # halfway would replay a ramp: require its settled target.
                rows = planned.get('tempoSchedule') or []
                target = rows[index]['toBpm'] if rows else target
                if abs(current['bpm']-target) > .15:
                    raise BridgeError('The playing tempo has not reached the prepared handoff target. Resume is held.')
                if resume_paused:
                    # An explicit handback owns the silent channel. Close it
                    # before restoring its measured cue; never seek the current
                    # recording or start an overlapping manually playing deck.
                    if abs(t['crossfader']-deck_rotation.crossfader_end(active)) > .02:
                        self.execute(client, Action('set_crossfader', args=(deck_rotation.crossfader_end(active),)))
                    t=self.telemetry(client)
                    checked,_=copilot_commands.resume_pair({**snapshot,'telemetry':t},allow_paused=True)
                    if checked['deck'] != active or checked['playing'] != current['playing']:
                        raise BridgeError('The deck transport changed during handback. No playback was started.')
                    if not final:
                        ready(client,order[index+1],nxt(active),target,index+1)
                        t=self.telemetry(client)
            else:
                self.update(index=0, transitions=[], activeHandoff=None, phase='loading', message='Loading the first two tracks…')
                for i in range(2):
                    ready(client, order[i], i+1, target,i)
                self.execute(client, Action('set_crossfader', args=(0,)))
                t = self.telemetry(client)
                if t['crossfader'] > .02 or [d['id'] for d in t['decks'][:2]] != [order[0]['id'], order[1]['id']]:
                    raise BridgeError('Opening deck and mixer state were not confirmed; playback was not started.')
                active, index = 1, 0
            entries = {d['deck']: round(d['beatPosition']) for d in t['decks'] if 'beatPosition' in d}
            if snapshot['mixStyle']=='phrase' and not immediate:
                if _fixed_playlist is not None:
                    self.require_paused_playlist_decks(client,prepare=True,
                        playing_deck=active if resume and not paused_current else None)
                self.mixer = TransitionMixer(self.q,self.send)
                if resume:
                    self.mixer.resume_preflight(client,active,snapshot.get('mixerBaselines'),adopt_playing=adopt_mixer,
                                                **({'paused_current':True} if paused_current else {}),
                                                **({'decks':self.decks} if len(self.decks)>2 else {}))
                elif initialize_mixer:self.mixer.initialize_opening(client)
                else:self.mixer.preflight(client)
                self.update(mixerBaselines=copy.deepcopy(self.mixer.baselines))
            if planned and planned.get('tempoSchedule'):
                self.tempo_ramp=tempo_planner.TempoRamp(self.q,self.send,self.event)
            if paused_current:
                fresh=self.telemetry(client)
                checked,_=copilot_commands.resume_pair({**snapshot,'telemetry':fresh},allow_paused=True)
                if checked['playing'] or checked['deck'] != active:
                    raise BridgeError('A deck started during handback. No second Play was sent.')
                # Preparing the incoming recording can refine the plan or take
                # time. Confirm the current paused position still has a real
                # exit before granting this explicit resume its one Play.
                copilot_commands.retime({**self.snapshot(),'order':order,'executionPlan':planned,'index':index},checked,
                                        0 if final else planned['transitions'][index]['fadeBeats'],final)
                self.availability.require_track(order[index])
                if _fixed_playlist is not None:self.require_paused_playlist_decks(client,prepare=True)
                self.execute(client, Action('start', active))
                t=confirm_started(self,client,active,order[index]['id'],checked['beatPosition'])
                copilot_commands.playing_pair({**snapshot,'telemetry':t})
            if not resume and not immediate:
                self.availability.require_track(order[0])
                entry = t['decks'][0]['beatPosition']
                if _fixed_playlist is not None:self.require_paused_playlist_decks(client,prepare=True)
                if request_id is None:
                    self.execute(client, Action('start', 1))
                    t=confirm_started(self,client,1,order[0]['id'],entry)
                else:
                    owner = {'sessionId':snapshot['id'], 'startRequestId':request_id, 'startedAt':None}
                    t=self.confirm_scoped_opening(client,order[0],entry,owner)
            with self.lock:
                if request_id is not None:
                    self.check()
                self.update(phase='playing', startedAt=self.state.get('startedAt') if immediate or resume else time.time(),
                            endedAt=None, message=f"Playing {order[index]['title']}")
                archive_owner = self.state['id'], self.state['startedAt']
                if not resume:
                    self.observe_trajectory_entry(index,order[index])
                self.state['copilot'].update(mode='mix' if self.state['copilot']['mode']=='mix' else 'leading', held=False)
            self.event(f"Set {'resumed' if resume else 'started'} · {order[index]['title']}", 'playing')
            resumed_index = index if resume else None
            return_to_verified_exit=False
            elapsed_loop_seconds = 0
            rolling_continuation = None
            opening_successor_owner = None
            retimed_play_index = None
            retimed_play_authority = None
            retimed_play_later = False
            last_interrupted_foreground_revision = None

            def opening_successor_eligible(draft, track_id):
                state = self.state
                policy = state['setlist']
                return (single and not _manual_playing and index==0 and self.pair_decks==(1,2)
                        and self.native_analysis and state.get('rollingQueue') and not state.get('resumeBlocked')
                        and dj_settings.lead(state)=='all' and policy['allowReorder']
                        and not state.get('tempoTargets') and draft.get('source')!='operator'
                        and draft.get('sourceById',{}).get(track_id)!='operator'
                        and policy['sourceById'].get(track_id)!='operator' and track_id not in policy['lockedIds']
                        and track_id not in state.get('setPins',())
                        and not any(draft.get(key) for key in ('cueChoices','mixTransitions','tempoTargets')))

            def opening_successor_scope():
                state = self.state
                plan = state.get('executionPlan') or {}
                startup = state.get('startup') or {}
                control = state['copilot']
                command = control.get('command') or {}
                cadence = state.get('cadenceControl') or {}
                cues = tuple(tuple(cue.get(key) for key in ('id','trackId','entryBeat','entrySeconds','exitBeat',
                                                           'exitSeconds','endBeat','endSeconds','replayVerified'))
                             for cue in plan.get('selections',())[:2])
                tempos = tuple(tuple(row.get(key) for key in ('trackId','fromBpm','toBpm','durationBeats',
                                                             'startOffsetBeats','settleBeats','maxPitchPercent'))
                               for row in plan.get('tempoSchedule',())[:2])
                # Appending a tail can change the plan ID while keeping the
                # previously verified two-deck route and controls in place.
                return (timed_catalog_scope(state,self.folder),state.get('startRequestId'),startup.get('id'),
                        self._transport_generation,state['index'],bool(plan.get('applied')),
                        tuple(row['id'] for row in state['order'][:2]),cues,tempos,control['mode'],
                        command.get('id'),command.get('status'),state.get('entryCadenceRevision'),
                        cadence.get('id'),cadence.get('status'))

            def arm_session_mixer(mixer_client, outgoing, incoming, recipe, *, analyzed):
                if (self.native_analysis and analyzed and rolling is not None
                        and _fixed_playlist is None and entry_cadence and loop_strategy == 'none'
                        and callable(getattr(mixer_client,'native_deadline',None))
                        and recipe['fadeBeats'] == SHORT_EQ_FADE_BEATS
                        and self.mixer.band_meter(mixer_client) == 'pre_fader_signal_level'):
                    return self.mixer.arm(mixer_client,outgoing,incoming,recipe,guarded_short=True)
                return self.mixer.arm(mixer_client,outgoing,incoming,recipe)

            def prepare_rolling_continuation(reading, actual_entry, timing):
                nonlocal opening_successor_owner
                with self.lock:
                    pending = self.snapshot()
                    queued = pending.get('queuedUpdate') or {}
                    if queued.get('status') != 'ready' or not self.queue_revision_authorized(queued):
                        return None
                    cadence_scope = timed_reserve_scope(self.state, self.folder)
                    ordinary_scope = None if pending.get('entryCadence') else ordinary_tail_scope(self.state,self.folder)
                    continuation_scope = self.timed_play_retry_scope(), self._transport_generation
                tracks = queued.get('partialTracks') or queued['tracks']
                prepared = queued.get('partialPrepared') or queued['prepared']
                protected = max(index+1, len(queued['protectedIds']))
                if (len(tracks) <= index+1 or not prepared or
                        [row['id'] for row in tracks[:protected]] != [row['id'] for row in order[:protected]]):
                    return None
                timing.revision = queued['id']
                candidate_plan = {**prepared['executionPlan'], 'applied': True}
                candidate = {**pending, 'analysis': prepared['analysis'], 'executionPlan': candidate_plan}
                rows=candidate_plan.get('tempoSchedule')
                current_flat_tempo=(self.tempo_ramp.observed_tempo_for_flat_row(rows[index])
                    if rows and getattr(self.tempo_ramp,'observed_flat',False) is True
                    and not prepared['analysis'].get('tempoTargets') else None)
                guarded_pitch={'guarded_pitch':True} if current_flat_tempo is not None else {}
                next_track = tracks[index+1]
                next_recipe = copy.deepcopy(candidate_plan['transitions'][index])
                reserve_scope = queued.get('timedReserveScope') or {}
                cue_witness = queued.get('pausedCueRecheck')
                opening_pair = reserve_scope.get('openingPair')
                source = prepared['analysis']['tracks'][index+1]
                keep_loaded = bool((queued.get('ordinaryTailScope') or queued.get('pausedCueRecheck'))
                                   and queued.get('metadataRecheckId')==next_track['id'])
                early_successor = (index==0 and ('openingPair' in reserve_scope
                    or source.get('cuePreparationScope')==cue_planner.FIRST_SUCCESSOR_CUE_SCOPE))
                refined = False
                short_exit_target = None
                later_rearm_target = None
                later_rearm_owner = None

                def choose_exit(outgoing):
                    fade = next_recipe['fadeBeats']
                    latest = None
                    if short_exit_target is not None:
                        runway = self.recording_preparation_runway(outgoing['id'],outgoing)
                        latest = outgoing['beatPosition'] + runway*outgoing['bpm']/60 - fade
                    with timing.span('retime'):
                        return copilot_commands.retime(candidate, outgoing, fade,
                            entry_interval=cue_planner.cadence_interval(entry_cadence,index,cadence_anchor) if entry_cadence else None,
                            actual_entry=actual_entry, elapsed_loop_seconds=elapsed_loop_seconds, continuation=True,
                            minimum_exit_beat=self.tempo_ramp.reserved_exit if self.tempo_ramp else None,latest_beat=latest,
                            cadence_stage='rolling-continuation')

                def read_deck_clocks():
                    with timing.span('deckClockReadback'):
                        return self.telemetry(client, clock_only=True)

                def revision_is_current():
                    self.check()
                    control = self.state['copilot']
                    current = self.state.get('queuedUpdate') or {}
                    return (current.get('id') == queued['id'] and self.queue_revision_authorized(current)
                            and not control['held'] and (control.get('command') or {}).get('status') != 'pending'
                            and (short_exit_target is None and later_rearm_target is None
                                 or exact_exit_authorized(current)))

                def exact_exit_authorized(current):
                    state = self.state
                    track_id = next_track['id']
                    return ((self.timed_play_retry_scope(),self._transport_generation)==continuation_scope
                            and self.owns_timed_play_window(continuation_scope[0][0],(active,incoming))
                            and current.get('status')=='ready'
                            and state.get('rollingQueue') and not state.get('resumeBlocked')
                            and dj_settings.lead(state)=='all' and state['setlist']['allowReorder']
                            and not (state.get('tempoTargets') or current.get('tempoTargets')
                                     or current.get('mixTransitions') or current.get('cueChoices'))
                            and state['setlist']['sourceById'].get(track_id)!='operator'
                            and unprotected_automatic_choice(state,current,track_id,keep_siblings=True))

                def owns_paused_continuation(outgoing, paused):
                    previous = self.state['transitions'][-1] if self.state['transitions'] else {}
                    return (paused.get('loaded') is False and not paused.get('id')
                            or index > 0 and paused.get('loaded') is True and previous.get('verified') is True
                            and paused.get('id')==order[index-1]['id']==previous.get('from')
                            and outgoing['id']==previous.get('to'))

                def defer_unfittable_exit():
                    if (_fixed_playlist is not None or not ordinary_scope or not self.native_analysis
                            or early_successor or keep_loaded or cue_witness or next_recipe['fadeBeats']!=8):
                        return False
                    with self.lock:
                        if (not exact_exit_authorized(self.state.get('queuedUpdate') or {})
                                or self.background_job is not None):
                            return False
                    cutoff = time.monotonic()+1.25
                    native_deadline = getattr(client,'native_deadline',None)
                    try:
                        with native_deadline(cutoff) if callable(native_deadline) else nullcontext():
                            count = number(self.read(client,'deck_count'),2,4)
                            if (count not in (2,4) or max(active,incoming)>count or as_bool(self.read(client,'automix'))
                                    or any(as_bool(self.read(client,'playing',deck))
                                           for deck in range(1,int(count)+1) if deck not in (active,incoming))):
                                return False
                            measured_at = time.monotonic()
                            fresh = read_deck_clocks()
                        with self.lock:
                            live = self.state.get('queuedUpdate') or {}
                            if (time.monotonic()>=cutoff or not revision_is_current() or not exact_exit_authorized(live)
                                    or ordinary_tail_scope(self.state,self.folder)!=ordinary_scope
                                    or self.background_job is not None):
                                return False
                            outgoing, paused = copilot_commands.playing_pair({**self.state,'telemetry':fresh})
                            runway = min(self.recording_preparation_runway(outgoing['id'],outgoing),
                                         copilot_commands.continuation_runway(self.state['analysis'],outgoing))
                            if (outgoing['deck']!=active or paused['deck']!=incoming
                                    or not owns_paused_continuation(outgoing,paused)
                                    or runway-(time.monotonic()-measured_at)<16):
                                return False
                            message = f"{next_track['title']} did not fit the verified exit. The current track keeps playing."
                            live.update(status='blocked',error=message,measuredFitMissId=next_track['id'],
                                        measuredFitBasis='preload-exit')
                            self.event(message,'queue',trackId=next_track['id'],stage='rolling-verified-exit-miss')
                            return True
                    except (BridgeError,OSError,ValueError):
                        return False

                def require_exact_exit_recording():
                    if (as_bool(self.read(client,'playing',incoming))
                            or not as_bool(self.read(client,'loaded',incoming))
                            or not self.matches_recording(client,next_track,incoming)):
                        raise PausedTargetChanged('The paused recording changed during handoff preparation.')

                def require_timed_cue_pair(clock=None, *, replay=False):
                    count = number(self.read(client,'deck_count'),2,4)
                    if (count not in (2,4) or (cue_witness and count != cue_witness['deckCount'])
                            or as_bool(self.read(client,'automix'))
                            or any(as_bool(self.read(client,'playing',deck)) for deck in range(3,int(count)+1))
                            or not as_bool(self.read(client,'playing',active))
                            or abs(number(self.read(client,'crossfader'),0,1)-deck_rotation.crossfader_end(active)) > .02
                            or not self.matches_recording(client,tracks[index],active)
                            or not as_bool(self.read(client,'loaded',incoming))):
                        raise PausedMetadataCueChanged('The native playback pair changed during cue verification.')
                    if clock is not None:
                        beat = number(self.read(client,'beat_position',incoming),-10000,100000)
                        position = number(self.read(client,'position_ms',incoming),-1200000,1200000)/1000
                        if not paused_cue_clock_matches(beat,position,clock,replay=replay):
                            raise PausedMetadataCueChanged('The paused cue changed during verification. Your cue was kept.')
                    self.guard_paused_cue(client,next_track,incoming)
                    return int(count)

                def require_recovered_cue(cued):
                    selection = candidate_plan['selections'][index+1]
                    clock = {'beat':selection['entryBeat'], 'position':selection['entrySeconds']}
                    if (selection.get('replayVerified') is not True or selection.get('trackId') != next_track['id']
                            or not paused_cue_clock_matches(cued.get('beatPosition'),cued.get('position'),clock,replay=True)):
                        raise PausedMetadataCueChanged('The recovered cue did not match the verified handoff. Your cue was kept.')
                    require_timed_cue_pair(clock,replay=True)

                def require_successor_revision():
                    current = self.state.get('queuedUpdate') or {}
                    if (not revision_is_current() or current.get('status')!='ready'
                            or (self.timed_play_retry_scope(),self._transport_generation)!=continuation_scope
                            or not self.owns_timed_play_window(continuation_scope[0][0],(active,incoming))
                            or not opening_successor_eligible(current,next_track['id'])):
                        raise TimedRefillRevoked('The successor lost its tempo preparation authority.')

                def recovery_is_current(grid_change):
                    return (revision_is_current()
                            and (not grid_change or timed_reserve_scope(self.state, self.folder) == cadence_scope)
                            and (not ordinary_scope or ordinary_scope == ordinary_tail_scope(self.state,self.folder)))

                def prepare_current(operation,*args,first_successor=False,target_witness=None,
                                    before_first_seek=None,rolling_load_owner=None,**kwargs):
                    scoped = (target_witness is not None or queued.get('timedScope') or
                              automatic_queue_revision(queued) and getattr(self.loader,'supports_scoped_load',False) is True)
                    if not scoped:
                        return operation(*args,**kwargs)
                    loaded = False

                    def require_continuation_revision():
                        with self.lock:
                            if not revision_is_current():
                                raise TimedRefillRevoked('The automatic queue request changed. The playing track was kept.')
                            current = self.state['queuedUpdate']
                            if first_successor and (not self.first_successor_rearm(current,next_track,index)
                                    or current['timedReserveScope']['openingPair']!=opening_pair):
                                raise TimedRefillRevoked('The first successor no longer owns automatic cue preparation.')
                            if ((short_exit_target is not None or later_rearm_target is not None)
                                    and (target_witness is None or loaded)):
                                require_exact_exit_recording()
                            elif keep_loaded and (as_bool(self.read(client,'playing',incoming))
                                                  or not self.matches_recording(client,next_track,incoming)):
                                raise PausedTargetChanged('The paused recording changed during handoff preparation.')

                    def confirm_continuation_load():
                        nonlocal loaded
                        loaded = True
                        require_continuation_revision()

                    trace = first_successor and os.getenv('HYPHY_FIRST_SUCCESSOR_TRACE')=='1'
                    with self.preparation_authority(require_continuation_revision,trace_first_successor=trace,
                                                    first_successor_target=opening_pair if first_successor else target_witness,
                                                    confirm_load=confirm_continuation_load if target_witness is not None else None,
                                                    before_first_seek=before_first_seek,
                                                    rolling_load_owner=rolling_load_owner):
                        if not trace:
                            return operation(*args,**kwargs)
                        with self.first_successor_load_span('paused-cue-preparation',incoming):
                            return operation(*args,**kwargs)

                def confirm_tail_body(cued):
                    if not queued.get('ordinaryTailScope') or all(
                            normalized(cued.get(field))==normalized(next_track.get(field)) for field in ('artist','title')):
                        return True
                    with self.lock:
                        if revision_is_current():
                            self.state['queuedUpdate']['ordinaryTailScope']['recordingChanged'] = True
                    self.retire_stale_queue_revision()
                    return False

                try:
                    current_pair = {**pending,'telemetry':reading}
                    if early_successor:
                        outgoing, paused = self.require_first_successor_pair(current_pair,opening_pair)
                    else:
                        outgoing, paused = copilot_commands.playing_pair(current_pair)
                    try:
                        choose_exit(outgoing)
                    except copilot_commands.NoVerifiedHandoff:
                        if defer_unfittable_exit():
                            return None
                        # Try the same measured recording before any Load or arm.
                        with self.lock:
                            if not revision_is_current():
                                return None
                            live = self.state['queuedUpdate']
                            if (early_successor or keep_loaded or not rows or next_recipe['fadeBeats']!=16
                                    or self.decks!=deck_rotation.TWO or not self.native_analysis or not (self.folder or {}).get('id')
                                    or next_recipe['technique']!='restrained-bass-swap'
                                    or len(tracks)!=index+2 or len(live['tracks'])!=len(tracks)
                                    or not owns_paused_continuation(outgoing,paused) or not exact_exit_authorized(live)
                                    or getattr(self.loader,'supports_exact_automatic_preparation',False) is not True
                                    or getattr(self.loader,'supports_scoped_load',False) is not True
                                    or getattr(self.loader,'supports_atomic_target',False) is not True
                                    or self.loader.automatic_preparation_handle(next_track) is None):
                                raise
                        short_exit_target = [active,incoming,paused.get('id'),paused['loaded']]
                        prepared['aiReview']['transitions'][index].update(blendBeats=8,
                            reason='The later measured exit supports an eight-beat blend.')
                        prepared['analysis']['frozenTempo'] = copy.deepcopy(rows)
                        short_plan = cue_planner.compile_plan(prepared['aiReview'],prepared['analysis'],tracks,
                            pending['secondsPerTrack'],pending['mixStyle'])
                        if (short_plan.get('tempoSchedule') != rows
                                or short_plan['selections'] != candidate_plan['selections']):
                            raise
                        prepared['executionPlan'] = short_plan
                        candidate_plan = {**short_plan,'applied':True}
                        candidate['executionPlan'] = candidate_plan
                        next_recipe = copy.deepcopy(short_plan['transitions'][index])
                        try:
                            choose_exit(outgoing)
                        except copilot_commands.NoVerifiedHandoff:
                            if defer_unfittable_exit():
                                return None
                            raise
                        refined = True
                    self.verify_analysis_receipts({'tracks': prepared['analysis']['tracks'][index:index+2]})
                    with self.lock:
                        if not revision_is_current():
                            return None
                        if early_successor and (not self.first_successor_rearm(self.state['queuedUpdate'],next_track,index)
                                or self.loader.automatic_preparation_handle(next_track) is None):
                            raise PausedTargetChanged('The verified first successor lost its exact preparation. No Load was sent.')
                        if (entry_cadence and index>0 and _fixed_playlist is None and queued.get('timedScope')
                                and short_exit_target is None and not keep_loaded and not cue_witness
                                and self.native_analysis and self.decks==deck_rotation.TWO
                                and (self.folder or {}).get('id')
                                and getattr(self.loader,'supports_exact_automatic_preparation',False) is True
                                and getattr(self.loader,'supports_scoped_load',False) is True
                                and getattr(self.loader,'supports_atomic_target',False) is True):
                            # Keep the verified load off the browser when the
                            # previous handoff still owns the paused deck.
                            previous = self.state['transitions'][-1] if self.state['transitions'] else {}
                            pair = previous.get('samplePair') or {}
                            cue = candidate_plan['selections'][index+1]
                            owner_for = getattr(self.loader,'atomic_rolling_owner',None)
                            if (previous.get('verified') is True and previous.get('to')==outgoing['id']
                                    and previous.get('from')==order[index-1]['id']
                                    and (pair.get('outgoingDeck'),pair.get('incomingDeck'))==(incoming,active)
                                    and (paused.get('loaded') is False and not paused.get('id')
                                         or paused.get('loaded') is True and paused.get('id')==previous['from'])
                                    and source.get('id')==cue.get('trackId')==next_track['id']
                                    and cue.get('replayVerified') is True
                                    and exact_exit_authorized(self.state['queuedUpdate'])
                                    and callable(owner_for)
                                    and (owner:=owner_for(tracks[index],self.folder['id'])) is not None
                                    and self.loader.automatic_preparation_handle(next_track) is not None):
                                later_rearm_target = [active,incoming,paused.get('id'),paused['loaded']]
                                later_rearm_owner = active,owner
                    if cue_witness:
                        require_timed_cue_pair(cue_witness['clock'])
                    seek_guard = (lambda: require_timed_cue_pair(cue_witness['clock'])) if cue_witness and keep_loaded else None
                    exact_target = short_exit_target or later_rearm_target
                    try:
                        with timing.span('incomingSetup'):
                            prepare_current(ready,client,next_track,incoming,target,index+1,override=candidate_plan,
                                            effective_tempo=current_flat_tempo,first_successor=early_successor,
                                            measured_rearm=early_successor or exact_target is not None,
                                            keep_loaded=keep_loaded,target_witness=exact_target,
                                            before_first_seek=seek_guard,rolling_load_owner=later_rearm_owner)
                    except (CueGridOriginChanged, TrackMetadataChanged) as correction:
                        with self.lock:
                            if not revision_is_current():
                                return None
                        fresh = read_deck_clocks()
                        outgoing, _ = copilot_commands.playing_pair({**candidate, 'order': tracks, 'telemetry': fresh})
                        choose_exit(outgoing)
                        if isinstance(correction, CueGridOriginChanged):
                            if cue_witness:
                                require_timed_cue_pair()
                            analysis, review = prepared['analysis'], prepared['aiReview']
                            source = analysis['tracks'][index+1]
                            with timing.span('cueGridRecheck'):
                                source['cueCandidates'] = prepare_current(self.recheck_cue_grid,client,incoming,next_track,source,correction.offset)
                            if not any(cue['id'] == candidate_plan['selections'][index+1]['id'] for cue in source['cueCandidates']):
                                raise correction
                            analysis['fingerprint'] = cue_planner.fingerprint(analysis['tracks'])
                            review['analysisFingerprint'] = analysis['fingerprint']
                            prepared['executionPlan'] = cue_planner.compile_plan(review,analysis,tracks,
                                pending['secondsPerTrack'],pending['mixStyle'])
                        else:
                            tracks, prepared = self.refresh_key_plan({**candidate, 'order': tracks,
                                'aiReview': prepared['aiReview'], 'tempoTargets': prepared['analysis'].get('tempoTargets')},
                                correction.track,index+1)
                            next_track = tracks[index+1]
                        candidate_plan = {**prepared['executionPlan'], 'applied': True}
                        candidate.update(analysis=prepared['analysis'], executionPlan=candidate_plan)
                        next_recipe = copy.deepcopy(candidate_plan['transitions'][index])
                        rows = candidate_plan.get('tempoSchedule')
                        with self.lock:
                            if not revision_is_current():
                                return None
                        incoming_target=current_flat_tempo if current_flat_tempo is not None else rows[index+1]['fromBpm'] if rows else target
                        if cue_witness:
                            require_timed_cue_pair()
                        with timing.span('incomingSetup'):
                            prepare_current(self.prepare_deck,client,next_track,incoming,incoming_target,
                                            cue=candidate_plan['selections'][index+1],checked=correction.track,**guarded_pitch)
                        refined = True
                    fresh = read_deck_clocks()
                    outgoing, cued = copilot_commands.playing_pair({**candidate, 'order': tracks, 'telemetry': fresh})
                    if not confirm_tail_body(cued):
                        return None
                    prepared_cue = {'beat':cued.get('beatPosition'), 'position':cued.get('position')}
                    choose_exit(outgoing)
                    with self.lock:
                        if not revision_is_current():
                            return None
                    rows = candidate_plan.get('tempoSchedule')
                    incoming_target=(current_flat_tempo if current_flat_tempo is not None else
                                     rows[index]['toBpm'] if rows else outgoing['bpm'])
                    if abs(cued['bpm']-incoming_target) > .15:
                        if cue_witness:
                            require_recovered_cue(cued)
                        with timing.span('tempoRealign'):
                            prepare_current(self.match_tempo,client,next_track,incoming,incoming_target,**guarded_pitch)
                    if self.mixer:
                        if cue_witness:
                            require_recovered_cue(cued)
                        with timing.span('mixerArm'):
                            prepare_current(arm_session_mixer,client,active,incoming,next_recipe,analyzed=True)
                    observed_at = time.monotonic()
                    fresh = read_deck_clocks()
                    outgoing, cued = copilot_commands.playing_pair({**candidate, 'order': tracks, 'telemetry': fresh})
                    if not confirm_tail_body(cued):
                        return None
                    ramp = self.tempo_ramp
                    eligible_opening_successor = opening_successor_eligible(queued,next_track['id'])
                    if eligible_opening_successor and callable(getattr(client,'guarded_successor_pitch',None)):
                        try:
                            prepared_cue.update(pitch=number(self.read(client,'pitch_slider',incoming),0,1),
                                                bpm=incoming_target)
                        except (BridgeError,OSError):
                            pass  # Playback keeps its prepared tempo; correction requires this witness.
                    if (eligible_opening_successor
                            and ramp and ramp.row and ramp.done and not ramp.observed_flat
                            and not ramp.row['durationBeats'] and not prepared['analysis'].get('tempoTargets')
                            and abs(outgoing['bpm']-ramp.row['toBpm']) > .2):
                        # The opener can refine its native grid during a slow
                        # successor load. Settle it while the solo owner still
                        # holds, then match only the exact paused successor.
                        with timing.span('tempoRealign'):
                            fresh,outgoing,cued = self.realign_solo_opening_successor(client,ramp,fresh,observed_at,
                                next_track,candidate_plan['selections'][index+1],prepared_cue,
                                require_successor_revision)
                    next_window = choose_exit(outgoing)
                    if cue_witness:
                        require_recovered_cue(cued)
                except TimedRefillRevoked:
                    self.retire_stale_queue_revision()
                    return None
                except PausedTargetChanged as exc:
                    raise MixerControlChanged(str(exc)) from exc
                except NativeStreamRejected as exc:
                    attempted = queued.get('rollingTrackIds') or [queued.get('rollingTrackId')]
                    if next_track['id'] not in attempted:
                        raise
                    with self.lock:
                        if revision_is_current():
                            live = self.state['queuedUpdate']
                            if live.get('metadataRecheckId') == next_track['id']:
                                live.update(status='blocked', metadataMissId=next_track['id'], error=str(exc))
                            else:
                                self.availability.record(next_track['id'], 'native-stream-rejected', str(exc))
                                live.update(status='blocked', catalogMissId=next_track['id'], error=str(exc))
                    return None
                except (TrackMetadataChanged, CueGridOriginChanged, PausedCueMoved) as exc:
                    moved_cue = isinstance(exc, PausedCueMoved)
                    grid_change = isinstance(exc, CueGridOriginChanged)
                    timed_cue = moved_cue or bool(queued.get('pausedCueRecheck'))
                    if moved_cue and (not queued.get('timedScope') or self.decks!=deck_rotation.TWO
                            or early_successor or short_exit_target is not None or later_rearm_target is not None
                            or queued.get('cueChoices') or queued.get('mixTransitions') or queued.get('tempoTargets')
                            or source.get('id') != next_track['id']
                            or candidate_plan['selections'][index+1].get('replayVerified') is not True
                            or exc.deck != incoming):
                        raise
                    with self.lock:
                        if not recovery_is_current(grid_change or timed_cue):
                            return None
                        if grid_change and not queued.get('timedScope'):
                            self.state['queuedUpdate'].update(status='blocked', error=str(exc))
                            raise RollingContinuationHeld(str(exc)) from exc
                    observed = read_deck_clocks()
                    count = require_timed_cue_pair(exc.clock if moved_cue else None) if timed_cue else None
                    with self.lock:
                        if (not recovery_is_current(grid_change or timed_cue)
                                or (timed_cue and (self.timed_play_retry_scope(),self._transport_generation)!=continuation_scope)):
                            return None
                        try:
                            outgoing, cued = copilot_commands.playing_pair({**candidate, 'order': tracks, 'telemetry': observed})
                        except ValueError as error:
                            phase = 'cue' if moved_cue else 'cue grid' if grid_change else 'metadata'
                            raise MixerControlChanged(f'The playing or incoming deck changed during {phase} verification.') from error
                        live = self.state['queuedUpdate']
                        failed = {**live, 'status':'blocked', 'metadataMissId':next_track['id'], 'error':str(exc)}
                        checked = exc.track
                        checked_id = (checked.get('engine') or {}).get('selection_id')
                        if moved_cue and not paused_cue_clock_matches(cued.get('beatPosition'),cued.get('position'),exc.clock):
                            raise PausedMetadataCueChanged('The paused cue changed during verification. Your cue was kept.')
                        ordinary = None
                        if not grid_change and ordinary_scope:
                            body = ordinary_tail_catalog_witness(next_track)
                            stamp = {'scope':ordinary_scope,'trackId':next_track['id'],'body':body}
                            if (ordinary_tail_catalog_witness(checked) == body
                                    and ordinary_tail_draft_authorized({**live,'ordinaryTailScope':stamp},self.state,self.folder)):
                                ordinary = stamp
                        eligible = ((live.get('timedScope') or ordinary) and self.background_job is None
                                    and automatic_scan_miss({**self.state, 'queuedUpdate':failed}) == next_track['id']
                                    and checked.get('engineChecked') is True and checked.get('id') == next_track['id']
                                    and checked_id and checked_id == (next_track.get('engine') or {}).get('selection_id')
                                    and cued['deck'] == incoming and outgoing['deck'] == active
                                    and (not timed_cue or (cued.get('loaded') is True
                                         and not self.state.get('resumeBlocked')
                                         and self.recording_preparation_runway(outgoing['id'],outgoing) >= 16))
                                    and copilot_commands.continuation_runway(self.state['analysis'],outgoing) >= 16)
                        if not eligible:
                            live.update(status='blocked', error=str(exc))
                            raise RollingContinuationHeld(str(exc)) from exc
                        limit = self.state.get('maxTempoShift',8)/100
                        rates = sorted((checked['bpm'], outgoing['bpm']))
                        disjoint = rates[0]*(1+limit) < rates[1]*(1-limit)
                        if moved_cue:
                            live['pausedCueRecheck'] = {'scope':continuation_scope, 'decks':(active,incoming),
                                                       'clock':exc.clock,'deckCount':count,'trackId':next_track['id']}
                        if disjoint or live.get('metadataRecheckId') == next_track['id']:
                            reason = ('no longer fits the verified tempo range' if disjoint else
                                      'has a cue that changed again after remeasurement' if moved_cue else
                                      'has a cue grid that changed again after remeasurement' if grid_change else
                                      'changed again after remeasurement')
                            message = f"{next_track['title']} {reason}. Looking for another verified handoff."
                            live.update(status='blocked', metadataMissId=next_track['id'], error=message)
                        else:
                            self.availability.require_track(checked)
                            self.analysis_cache.pop(next_track['id'],None)
                            subject = (f"{next_track['title']}'s cue" if moved_cue else
                                       f"{next_track['title']}'s cue grid" if grid_change else next_track['title'])
                            message = f"{subject} changed on the paused incoming deck. Verifying its cues again."
                            live.update(id=uuid.uuid4().hex, status='needs-analysis', prepared=None,
                                        metadataRecheckId=next_track['id'],
                                        tracks=[checked if row['id']==next_track['id'] else row for row in live['tracks']])
                            if ordinary:
                                live['ordinaryTailScope'] = ordinary
                            for key in ('partialTracks','partialPrepared','error','failure'):
                                live.pop(key,None)
                        if moved_cue:
                            self.event(message,'analysis',trackId=next_track['id'],basis='native-paused-cue-moved',
                                       beatDelta=round(exc.beat_delta,6), secondsDelta=round(exc.seconds_delta,6))
                        elif grid_change:
                            self.event(message,'analysis',trackId=next_track['id'],basis='native-cue-grid-changed',
                                       gridOffsetBeats=exc.offset)
                        else:
                            self.event(message,'analysis',trackId=next_track['id'],basis='native-metadata-changed',
                                       previousBpm=next_track['bpm'],checkedBpm=checked['bpm'],
                                       previousKey=next_track.get('camelot'),checkedKey=checked.get('camelot'))
                    return None
                except copilot_commands.NoVerifiedHandoff as exc:
                    with self.lock:
                        if not revision_is_current():
                            return None
                        self.state['queuedUpdate'].update(status='blocked', error=str(exc))
                    raise RollingContinuationHeld(str(exc)) from exc

                with self.lock:
                    if not revision_is_current():
                        return None
                    if short_exit_target is not None or later_rearm_target is not None:
                        try:
                            require_exact_exit_recording()
                        except PausedTargetChanged as exc:
                            raise MixerControlChanged(str(exc)) from exc
                    if refined:
                        live = self.state['queuedUpdate']
                        if live.get('partialTracks'):
                            live.update(partialTracks=tracks, partialPrepared=prepared,
                                tracks=[next_track if row['id']==next_track['id'] else row for row in live['tracks']])
                        else:
                            live.update(tracks=tracks, prepared=prepared)
                    record_opening_successor = (len(self.state['order'])==1 and
                        opening_successor_eligible(self.state['queuedUpdate'],next_track['id']))
                    with timing.span('queueAdoption'):
                        revised = self.adopt_queue(index, expected_revision=queued['id'])
                    if revised and record_opening_successor:
                        opening_successor_owner = opening_successor_scope(),prepared_cue
                        if self.tempo_ramp is not None:
                            self.tempo_ramp.opening_successor_committed = True
                if not revised:
                    return None
                if self.mixer:
                    self.update(copilotTargets=self.mixer.targets())
                    self.event(f"{next_recipe['label']} prepared · {next_recipe['reason']}", 'technique')
                    self.event(next_recipe['leadControlNote'], 'technique')
                foreground_timing = timing.receipt()
                if short_exit_target is not None:
                    self.event('Using a later verified exit with an eight-beat blend.', 'timing',
                               stage='shorter-rolling-handoff',mixAtBeat=next_window['mixAtBeat'],
                               observedBeat=outgoing['beatPosition'],
                               requestedEntryInterval=next_window.get('requestedEntryInterval'),foregroundPreparation=foreground_timing)
                else:
                    self.event('Upcoming tracks are ready. Using the verified exit on the playing recording.', 'timing',
                               stage='rolling-exit-selected',mixAtBeat=next_window['mixAtBeat'],
                               observedBeat=outgoing['beatPosition'],
                               requestedEntryInterval=next_window.get('requestedEntryInterval'),foregroundPreparation=foreground_timing)
                return revised, fresh, next_recipe, next_window

            def advance_verified_track(incoming, expected):
                nonlocal active, index, order, planned, t
                if len(self.decks)>2:
                    # Its record is finished. Empty, the deck can prepare an
                    # upcoming one until its own turn comes round again.
                    self.execute(client, Action('unload_if_paused', active))
                active = incoming
                self.active_deck=active;self.pair_decks=(active,nxt(active))
                with self.lock:
                    self.update(phase='playing', index=index+1, transitionControl=None, activeHandoff=None, copilotTargets=None,
                                message=f"Playing {expected['title']}")
                    self.observe_trajectory_entry(index+1,expected)
                revised=self.adopt_queue(index+1)
                if revised:order,planned=revised
                effective_tempo=None
                if planned and planned.get('tempoSchedule'):
                    if not self.tempo_ramp:self.tempo_ramp=tempo_planner.TempoRamp(self.q,self.send,self.event)
                    next_row=planned['tempoSchedule'][index+1]
                    ramp=self.tempo_ramp
                    # A confirmed incoming deck carries the actual sync
                    # tempo into its next flat interval. The compiled route
                    # and previously measured cue both keep their identity.
                    if not self.state.get('tempoTargets') and getattr(ramp,'observed_flat',False) is True:
                        effective_tempo=ramp.observed_tempo_for_flat_row(next_row)
                    ramp.arm(order[index+1],active,next_row,planned['selections'][index+1]['entryBeat'])
                if index+2 < len(order):
                    if entry_cadence:
                        with self.timed_preload_ramp(client,elapsed_loop_seconds):
                            preload_following(client,nxt(active),target,index+2,effective_tempo=effective_tempo)
                    else:
                        preload_following(client,nxt(active),target,index+2,effective_tempo=effective_tempo)
                t = self.telemetry(client)
                if effective_tempo is not None:
                    continued,cued=copilot_commands.playing_pair({**self.snapshot(),'telemetry':t})
                    aligned=(index+2>=len(order) or abs(cued['bpm']-continued['bpm'])<=.15)
                    if aligned and abs(continued['bpm']-effective_tempo)<=.10:
                        self.tempo_ramp.accept_observed_flat(continued)
                if index+2 < len(order):
                    entries[nxt(active)] = round(t['decks'][nxt(active)-1]['beatPosition'])
                index+=1

            while index<len(order):
                track=order[index]
                self.update(index=index)
                final = index == len(order)-1
                incoming = nxt(active)
                # Telemetry reads these two in full and the others lightly.
                self.active_deck=active;self.pair_decks=(active,incoming)
                recipe = None
                intro = intro_cue = intro_recording = None
                source_signal = getattr(client, 'supports_source_signal', False) is True
                continuous_loops = getattr(client, 'supports_continuous_loops', False) is True
                can_plan_loop = (loop_strategy == 'incoming' and source_signal and continuous_loops and self.mixer
                                 and retimed_play_index != index)
                already_armed = rolling_continuation is not None
                tempo_row=planned['tempoSchedule'][index] if planned and planned.get('tempoSchedule') and index != resumed_index else None
                if tempo_row:
                    if not self.tempo_ramp:self.tempo_ramp=tempo_planner.TempoRamp(self.q,self.send,self.event)
                    if not self.tempo_ramp.row or self.tempo_ramp.track['id']!=track['id']:
                        self.tempo_ramp.arm(track,active,tempo_row,planned['selections'][index]['entryBeat'])
                    if getattr(self.tempo_ramp,'observed_flat',False) is True:tempo_row=self.tempo_ramp.row
                    target=tempo_row['toBpm']
                if not final:
                    expected = order[index+1]
                    if can_plan_loop and planned:
                        intro_cue = copy.deepcopy(planned['selections'][index+1])
                        intro_recording = expected['id'], expected['bpm']
                        intro = self.incoming_loop_intro(expected, intro_cue)
                    if already_armed:
                        recipe, resume_window = rolling_continuation
                        rolling_continuation = None
                    else:
                        recipe = copy.deepcopy(planned['transitions'][index]) if planned else transition_recipe(track,expected,snapshot['mixStyle'],snapshot['secondsPerTrack'],target,
                            quick_blend_seconds=snapshot.get('quickBlendSeconds'))
                    if t['decks'][incoming-1].get('id') != expected['id'] or t['decks'][incoming-1]['playing']:
                        raise BridgeError('Incoming deck changed. No transition was sent.')
                    incoming_target=target if tempo_row else t['decks'][active-1]['bpm']
                    if not already_armed and abs(t['decks'][incoming-1]['bpm']-incoming_target) > .15:
                        if not tempo_row and abs(incoming_target/target-1)>.02:
                            raise BridgeError('Playing deck tempo moved outside the set range. No transition was sent.')
                        guarded_pitch=bool(tempo_row and getattr(self.tempo_ramp,'observed_flat',False) is True)
                        self.match_tempo(client,expected,incoming,incoming_target,
                                         **({'guarded_pitch':True} if guarded_pitch else {}))
                        t=self.telemetry(client)
                    if self.mixer and not already_armed:
                        arm_session_mixer(client,active,incoming,recipe,analyzed=bool(planned))
                        self.update(copilotTargets=self.mixer.targets())
                        self.event(f"{recipe['label']} prepared · {recipe['reason']}", 'technique')
                        self.event(recipe['leadControlNote'], 'technique')
                if resume and index == resumed_index and not already_armed:
                    # The outgoing audio keeps advancing during silent-deck
                    # preparation and mixer arming. Choose a verified future
                    # exit from a new read, not the pre-preparation position.
                    t=self.telemetry(client)
                    current,following=copilot_commands.playing_pair({**self.snapshot(),'order':order,'index':index,'telemetry':t})
                    if abs(current['bpm']-target)>.15 or (not final and abs(following['bpm']-target)>.15):
                        raise MixerControlChanged('Deck tempos moved after alignment. No transition was sent.')
                    resume_window=copilot_commands.retime({**self.snapshot(),'order':order,'executionPlan':planned,'index':index},current,
                                                         0 if final else recipe['fadeBeats'],final)
                current=t['decks'][active-1]
                if return_to_verified_exit and not entry_cadence and current['beatPosition']>planned['selections'][index]['exitBeat']-8:
                    resume_window=copilot_commands.retime(self.snapshot(),current,recipe['fadeBeats'])
                    resume_window['basis']='measured-continuation-exit'
                    self.event('Upcoming tracks are ready. Using the next verified exit on the playing recording.', 'timing')
                if entry_cadence and planned and not final and not resume and not already_armed:
                    if immediate and index == 0:
                        # The playing clock advances during the paused-deck
                        # load, readbacks, tempo checks and mixer arming.
                        # An earlier opening window cannot authorize this pair.
                        t=self.telemetry(client,clock_only=True)
                        opening=self.snapshot()
                        current,cued=copilot_commands.playing_pair({**opening,'telemetry':t})
                        if abs(current['bpm']-target)>.15 or abs(cued['bpm']-target)>.15:
                            raise MixerControlChanged('Deck tempos moved after alignment. No transition was sent.')
                        try:
                            resume_window=timed_opening_window(opening,current,resume_window,entry_cadence[0],recipe['fadeBeats'],
                                                               pair_ready=True)
                        except OpeningHandoffHeld:
                            self.update(startup={**opening['startup'],'status':'handoff-held'})
                            raise
                    else:
                        reserved_exit=self.tempo_ramp.reserved_exit if tempo_row else None
                        try:
                            resume_window = copilot_commands.retime(self.snapshot(), current, recipe['fadeBeats'],
                                entry_interval=cue_planner.cadence_interval(entry_cadence,index,cadence_anchor),
                                elapsed_loop_seconds=elapsed_loop_seconds,
                                minimum_exit_beat=reserved_exit,latest_beat=reserved_exit,
                                cadence_stage='prepared-pair')
                        except ValueError as exc:
                            if reserved_exit is not None and isinstance(exc,copilot_commands.NoVerifiedHandoff):
                                raise RollingContinuationHeld(str(exc)) from exc
                            if resume_window is None:
                                raise BridgeError(str(exc)) from exc
                return_to_verified_exit=False
                if (resume_window is None and planned and track['id'] in (planned.get('playlistDepartureExits') or {})):
                    resume_window = copilot_commands.retime(self.snapshot(),current,0 if final else recipe['fadeBeats'],final)
                window = resume_window or (cue_planner.execution_window(planned['selections'][index],current['beatPosition'],0 if final else recipe['fadeBeats'],final)
                          if planned else segment_window(entries[active], t['decks'][active-1]['beatPosition'],
                                        snapshot['secondsPerTrack'], target, snapshot['mixStyle'], final, recipe))
                resume_window = None

                def band_meter_for_window():
                    if self.mixer and self.mixer.band_profile and planned and not final:
                        return self.mixer.restrict_band_profile(
                            client, window=window, incoming_cue=planned['selections'][index+1],
                            incoming_beat=entries[incoming], looping=loop_strategy != 'none',
                        )
                    return None

                band_meter_for_window()
                armed_deck = t['decks'][incoming-1] if _fixed_playlist is not None and not final else None
                start_beat, goal = window['entryBeat'], window['mixAtBeat']
                self.update(segmentBeats=window['segmentBeats'], targetBeat=goal, fadeBeats=window['fadeBeats'],
                            timing=dict(window), message=f"Playing {track['title']}")
                if resume and index == resumed_index:
                    self._copilot_result('confirmed', 'Copilot resumed from the playing recording at a verified future cue.')
                revised_final=False
                waiting_for_continuation=False
                waiting_for_rolling_tail=False
                stems_check_at=0
                retried_mixer_window=False
                prepared_handoff = None
                play_scope = None
                play_deadline = None
                launch_authority = None
                retry_timed_play = False
                physical_decks = self.decks
                loop_window = None
                loop_plan = loop_swap = None

                def assess_incoming_loop():
                    nonlocal loop_window, loop_plan, loop_swap
                    if (intro is None or not planned
                            or (expected['id'], expected['bpm']) != intro_recording
                            or planned['selections'][index+1] != intro_cue):
                        loop_plan = loop_swap = loop_window = None
                        return
                    key = (planned['id'], window.get('candidateId'), goal, window['fadeBeats'], entries[incoming])
                    if key == loop_window:
                        return
                    loop_window = key
                    loop_plan = schedule_loop(intro, goal, window['fadeBeats'])
                    loop_swap = (self._measured_loop_bass(planned, index, window, entries[incoming], loop_plan)
                                 if loop_plan is not None else None)

                def expired_window():
                    return TimedHandoffWindowExpired(play_scope,prepared_handoff,recipe,(track,expected),physical_decks)

                def reserve_timed_retry(expired):
                    nonlocal t, rolling_continuation, retimed_play_index, retimed_play_authority, retimed_play_later, retry_timed_play
                    after_nearby_retry = retimed_play_index == index
                    if (retried_mixer_window or (after_nearby_retry and (_fixed_playlist is None or retimed_play_later
                            or launch_authority != retimed_play_authority))):
                        return False
                    interval = cue_planner.cadence_interval(entry_cadence,index,cadence_anchor)
                    recovered = self.retry_timed_exit(client,expired,(active,incoming),launch_authority,current,
                        window,planned['selections'][index+1],interval,elapsed_loop_seconds,
                        **({'fixed_later_playlist':_fixed_playlist} if after_nearby_retry else {}))
                    if recovered is None:
                        return False
                    t,new_window,retimed_play_later = recovered
                    # The mixer retains this recipe by reference. Arrangement
                    # evidence is derived again for the replacement exit.
                    recipe.pop('bassSwap',None)
                    recipe.pop('bassSwapInitialProof',None)
                    recipe.pop('bandProfileInitialProof',None)
                    rolling_continuation = recipe,new_window
                    retimed_play_index,retimed_play_authority = index,launch_authority
                    retry_timed_play = True
                    return True

                def require_retimed_play_authority():
                    if retimed_play_index == index:
                        with self.lock:
                            same_authority = self.timed_play_retry_scope() == retimed_play_authority
                            if same_authority and retimed_play_later:
                                same_authority = (self.later_exit_allowed() if _fixed_playlist is None else
                                    self.playlist_later_exit_allowed(_fixed_playlist,retimed_play_authority[0],
                                                                    (active,incoming),(track,expected)))
                            if not same_authority:
                                raise MixerControlChanged('Control changed before the rescheduled handoff. No Play was sent.')

                def require_launch_scope(scope, phase):
                    self.check()
                    require_retimed_play_authority()
                    if play_deadline is not None and time.monotonic()>=play_deadline:
                        raise expired_window()
                    control = self.state['copilot']
                    if (not self.state['active'] or self.state['phase'] != phase or self.timed_play_scope() != scope
                            or control['mode']=='off' or control['held']
                            or (control.get('command') or {}).get('status')=='pending'):
                        raise MixerControlChanged('The handoff lost its playback authority. No Play was sent.')

                can_budget_catalog = bool(planned and callable(getattr(client,'catalog_step_budget',None)))
                final_rolling = bool(final and planned and rolling)
                timed_rolling = bool(entry_cadence and final_rolling)
                guarded_rolling_handoff = bool(rolling and planned and loop_strategy == 'none'
                                               and callable(getattr(client, 'native_deadline', None)))
                with self.lock:
                    had_rolling_lease = bool(final_rolling and self.state.get('rollingQueue'))

                def ready_timed_continuation():
                    with self.lock:
                        queued = self.state.get('queuedUpdate') or {}
                        if (queued.get('status') == 'ready' and queued.get('timedScope')
                                and self.queue_revision_authorized(queued)):
                            return queued['id']
                    return None

                recovered_stream = False
                read_timeouts = 0
                confirmed_playlist_tempo = False
                while True:
                    observed_at = time.monotonic()
                    timed_ready = ready_timed_continuation() if timed_rolling else None
                    # A near-boundary sample still reads identity, transport,
                    # tempo, meter and phase. Defer only console UI readbacks.
                    clock_only = bool(timed_ready or (not final and current['beatPosition'] >= goal-12))
                    try:
                        t = self.telemetry(client, clock_only=True) if clock_only else self.telemetry(client)
                    except PlaybackReadTimeout:
                        # An isolated missing clock response does not stop native playback.
                        # Wait for a fresh sample before deciding or writing any controls.
                        read_timeouts += 1
                        if read_timeouts > 2:
                            raise
                        self.sleep(.08)
                        continue
                    read_timeouts = 0
                    self.check()
                    require_retimed_play_authority()
                    current = t['decks'][active-1]
                    if not current.get('playing') or current.get('id') != track['id']:
                        if (current.get('id') == track['id']
                                and callable(getattr(client,'guarded_stream_switch',None))
                                and as_bool(self.read(client,'load_error',active))):
                            self.suspend_background_preparation()
                            pair = active,incoming
                            if final:
                                with self.lock:
                                    if self.owns_timed_play_window(self.timed_play_scope(), pair):
                                        revised = self.adopt_queue(index)
                                    else:
                                        revised = None
                                if revised:
                                    order,planned = revised
                                    if index+1 < len(order):
                                        preload_following(client,incoming,target,index+1,interrupted=pair)
                            while index+1 < len(order):
                                expected = order[index+1]
                                scope = self.timed_play_scope(), self._transport_generation
                                try:
                                    recovered_stream = self.recover_interrupted_stream(client,pair,(track,expected),scope)
                                    break
                                except NativeStreamRejected as exc:
                                    self.telemetry(client,clock_only=True)
                                    order,planned = self.substitute_rejected_preload(index+1,interrupted=pair,
                                                                                    failed_occupant=exc.failed_occupant)
                                    if index+1 < len(order):
                                        preload_following(client,incoming,target,index+1,interrupted=pair,
                                                          failed_occupant=exc.failed_occupant)
                            if recovered_stream:
                                break
                            raise NativeStreamRejected('The playing stream failed and no prepared replacement was available.')
                        raise BridgeError('A deck changed or was paused. Scheduling stopped for manual control.')
                    cadence_change = self.service_cadence(t, window, elapsed_loop_seconds)
                    if cadence_change:
                        entry_cadence,cadence_anchor,window = cadence_change
                        start_beat,goal = window['entryBeat'],window['mixAtBeat']
                        continue  # Re-observe clocks before any timed native preparation.
                    if tempo_row:
                        ramp=self.tempo_ramp
                        next_deck=t['decks'][incoming-1]
                        if (entry_cadence and not final and not (ramp.running or ramp.done)
                                and current['beatPosition']>=ramp.entry+tempo_row['startOffsetBeats']):
                            adjusted=self.start_timed_ramp(client,self.snapshot(),t,ramp,current,next_deck,
                                elapsed_loop_seconds,window)
                            if adjusted:
                                window=adjusted
                                start_beat,goal=window['entryBeat'],window['mixAtBeat']
                                self.update(targetBeat=goal,timing=dict(window),segmentBeats=window['segmentBeats'])
                        else:
                            try:
                                self.update(tempoControl=ramp.tick(client,current,next_deck,
                                    handoff_beat=goal if entry_cadence and not final else None))
                            except tempo_planner.FlatTempoChanged:
                                cued_bpm = next_deck.get('bpm')
                                if (_fixed_playlist is not None and not final and loop_strategy == 'none'
                                        and not confirmed_playlist_tempo and type(cued_bpm) in (int,float)
                                        and abs(current['bpm']-cued_bpm) > .15):
                                    with self.lock:
                                        arm_authority = self.timed_play_retry_scope(),self._transport_generation
                                    try:
                                        self.confirm_fixed_playlist_flat_tempo(client,_fixed_playlist,ramp,t,observed_at,
                                                                               window,(active,incoming),(track,expected))
                                    except tempo_planner.FlatTempoChanged as exc:
                                        if prepared_handoff is not None or not armed_deck:
                                            raise
                                        cleanup = self.restore_fixed_playlist_paused_arm(client,_fixed_playlist,arm_authority,
                                            (active,incoming),(track,expected),recipe,planned['selections'][index+1],armed_deck)
                                        raise BridgeError(f'{exc} {cleanup}') from exc
                                    confirmed_playlist_tempo = True
                                    continue  # Keep the original exit and require the normal Play readbacks.
                                if single and not _manual_playing and index == 0 and final:
                                    # Continue this queue slice with the verified read.
                                    # Restarting the loop can hit the same jitter indefinitely.
                                    t,observed_at=self.recover_solo_opening_tempo(client,ramp,t,observed_at)
                                    self.check()
                                    current=t['decks'][active-1]
                                    tempo_row=ramp.row
                                    target=tempo_row['toBpm']
                                else:
                                    interval=cue_planner.cadence_interval(entry_cadence,index,cadence_anchor) if entry_cadence else None
                                    if (opening_successor_owner is not None and not final and index==0
                                            and abs(current['bpm']-next_deck['bpm']) > .15):
                                        def require_committed_successor():
                                            if (opening_successor_scope()!=opening_successor_owner[0]
                                                    or not self.owns_timed_play_window(self.timed_play_scope(),(active,incoming))
                                                    or self.tempo_ramp is not ramp
                                                    or not opening_successor_eligible(self.state.get('queuedUpdate') or {},expected['id'])):
                                                raise tempo_planner.FlatTempoChanged()

                                        self.mixer.validate_armed(client,check_stems=False)
                                        t,current,_ = self.realign_solo_opening_successor(client,ramp,t,observed_at,
                                            expected,planned['selections'][index+1],opening_successor_owner[1],
                                            require_committed_successor,prepared_window=window)
                                        window = copilot_commands.retime(self.snapshot(),current,window['fadeBeats'],
                                            entry_interval=interval,actual_entry=window,elapsed_loop_seconds=elapsed_loop_seconds,
                                            minimum_exit_beat=goal,latest_beat=goal+min(16,current['bpm']*8/60),allow_bar_shift=True,
                                            cadence_stage='opening-tempo-realignment')
                                        with self.lock:
                                            require_committed_successor()
                                            self.update(timing=dict(window),targetBeat=window['mixAtBeat'],
                                                        segmentBeats=window['segmentBeats'],fadeBeats=window['fadeBeats'])
                                    else:
                                        t,window=self.recover_flat_tempo_handoff(client,ramp,t,window,interval,elapsed_loop_seconds)
                                    tempo_row=ramp.row
                                    target=tempo_row['toBpm']
                                    start_beat,goal=window['entryBeat'],window['mixAtBeat']
                                    loop_window=loop_plan=loop_swap=None
                                    continue
                    change = self.service_copilot(client, current, incoming, ready, target, window)
                    if change:
                        window = change['window']
                        start_beat, goal = window['entryBeat'], window['mixAtBeat']
                        if 'plan' in change:
                            order, planned, t = change['order'], change['plan'], change['telemetry']
                            expected = order[index+1]
                            recipe = copy.deepcopy(planned['transitions'][index])
                            entries[incoming] = round(t['decks'][incoming-1]['beatPosition'])
                            if self.mixer:
                                arm_session_mixer(client,active,incoming,recipe,analyzed=True)
                                self.update(copilotTargets=self.mixer.targets())
                        self.update(targetBeat=goal, timing=dict(window), segmentBeats=window['segmentBeats'], fadeBeats=window['fadeBeats'])
                        continue  # fresh observation after preparation or retiming
                    if final and snapshot['mixStyle']=='quick':
                        revised=self.adopt_queue(index)
                        if revised:
                            order,planned=revised
                            if index+1<len(order):
                                ready(client,order[index+1],incoming,target,index+1)
                                t=self.telemetry(client);entries[incoming]=round(t['decks'][incoming-1]['beatPosition'])
                                revised_final=True;break
                    with self.lock:
                        held=self.state['copilot']['held']
                    if held:
                        # Current music continues. Do not invent a loop, seek,
                        # substitute cue, or implicit handoff when Hold expires.
                        self.suspend_background_preparation()
                        self.sleep(.12)
                        continue
                    if (self.mixer and not final and self.mixer.lead_mode=='stems'
                            and current['beatPosition']>=goal-12
                            and (time.monotonic()>=stems_check_at or current['beatPosition']>=goal)):
                        stems_check_at=time.monotonic()+.7
                        if self.mixer.fallback_from_unready_stems(client):
                            self.event(recipe['leadControlNote'],'technique')
                            current=self.telemetry(client)['decks'][active-1]
                            if current['beatPosition']>=goal-4:
                                interval=cue_planner.cadence_interval(entry_cadence,index,cadence_anchor)
                                window=self.retime_after_stems_loss(current,window,recipe['fadeBeats'],interval,elapsed_loop_seconds)
                                start_beat,goal=window['entryBeat'],window['mixAtBeat']
                                self.update(targetBeat=goal,timing=dict(window),segmentBeats=window['segmentBeats'])
                            continue
                    self.update(segmentProgress=max(0, min(1, (current['beatPosition'] - start_beat) / (window['endBeat']-start_beat))))
                    slack=(goal-current['beatPosition'])*60/max(40,current['bpm'])
                    runway=self.final_preparation_runway(track,index,current) if final and planned else 0
                    attempted_revision = None
                    keep_rolling_tail = False
                    if final_rolling:
                        with self.lock:
                            queued = self.state.get('queuedUpdate') or {}
                            has_rolling_lease = bool(self.state.get('rollingQueue'))
                            draft_authorized = self.queue_revision_authorized(queued)
                            if queued.get('status') == 'ready' and draft_authorized:
                                attempted_revision = queued['id']
                            exit_runway = copilot_commands.continuation_runway(self.state['analysis'], current)
                            keep_rolling_tail = (has_rolling_lease and current['beatPosition'] >= goal
                                                 and dj_settings.lead(self.state) == 'all'
                                                 and (self.state['setlist']['allowReorder'] or _fixed_playlist is not None))
                        if not has_rolling_lease:
                            if not draft_authorized:
                                runway = 0
                            if had_rolling_lease and (waiting_for_rolling_tail or current['beatPosition'] > goal + 1):
                                self.check()
                                window = copilot_commands.retime(self.snapshot(),current,0,final=True,actual_entry=window)
                                start_beat,goal=window['entryBeat'],window['mixAtBeat']
                                self.update(targetBeat=goal,timing=dict(window),segmentBeats=window['segmentBeats'],
                                            message='Finishing the requested set at the next verified exit.')
                                self.event('Finishing the requested set at the next verified exit.','timing')
                                slack=(goal-current['beatPosition'])*60/max(40,current['bpm'])
                            waiting_for_rolling_tail = False
                        had_rolling_lease = has_rolling_lease
                        if attempted_revision:
                            foreground = _ForegroundPreparationTiming()
                            scope = self._preparation_authority
                            previous_timing = getattr(scope,'foreground_timing',None)
                            scope.foreground_timing = foreground
                            continuation = None
                            try:
                                continuation = prepare_rolling_continuation(t, window, foreground)
                            finally:
                                scope.foreground_timing = previous_timing
                                if (continuation is None and foreground.stages
                                        and foreground.revision!=last_interrupted_foreground_revision):
                                    last_interrupted_foreground_revision = foreground.revision
                                    self.event('Foreground preparation did not adopt the upcoming queue revision.', 'timing',
                                               stage='rolling-foreground-not-adopted',foregroundPreparation=foreground.receipt())
                            if continuation:
                                (order, planned), t, next_recipe, next_window = continuation
                                entries[incoming] = round(t['decks'][incoming-1]['beatPosition'])
                                rolling_continuation = next_recipe, next_window
                                revised_final = True
                                break
                        if keep_rolling_tail:
                            # A draft failure can remove preparation budget. It
                            # cannot turn this provisional exit into a set end.
                            self.check()
                            if not exit_runway:
                                raise RollingContinuationHeld('No verified handoff remains ahead. The current track keeps playing; take over or prepare another exit.')
                            if not waiting_for_rolling_tail:
                                message = 'The next handoff is unverified. The current track keeps playing.'
                                self.update(message=message)
                                self.event(message,'queue')
                                waiting_for_rolling_tail = True
                        elif current['beatPosition'] >= goal and (runway or waiting_for_continuation):
                            if not exit_runway or runway < 16:
                                raise RollingContinuationHeld('No verified handoff remains ahead. The current track keeps playing; take over or prepare another exit.')
                    if not keep_rolling_tail and current['beatPosition']>=goal and runway>=16 and not waiting_for_continuation:
                        waiting_for_continuation=True
                        self.event('Keeping the current track playing while the upcoming handoff is verified.', 'queue')
                    plain_lead = max(8,current['bpm']*4/60)
                    if (can_plan_loop and not final and entry_cadence
                            and current['beatPosition'] >= goal-plain_lead):
                        # Use the same measured loop decision at preflight and
                        # dispatch. A normal handoff needs time for sync checks.
                        assess_incoming_loop()
                    guard_plain_play = bool(planned and loop_strategy != 'outgoing' and loop_swap is None)
                    mixer_lead = plain_lead if guard_plain_play else max(4,current['bpm']*1.5/60)
                    if self.mixer and not final and (entry_cadence or guarded_rolling_handoff) and (
                            current['beatPosition']>=goal or
                            ((not tempo_row or self.tempo_ramp.done)
                             and current['beatPosition']>=goal-mixer_lead)):
                        if guard_plain_play:
                            with self.lock:
                                play_scope = self.timed_play_scope()
                                launch_authority = self.timed_play_retry_scope()
                            play_deadline = observed_at+(goal+TIMED_PLAY_WINDOW_BEATS-current['beatPosition'])*60/max(40,current['bpm'])
                            if self.native_analysis:
                                count = number(self.read(client,'deck_count'),2,4)
                                if (count not in (2,4) or max(self.decks)>count
                                        or retimed_play_index == index and retimed_play_later
                                        and _fixed_playlist is not None and count != 4):
                                    raise MixerControlChanged('The native deck layout changed. No Play was sent.')
                                physical_decks = tuple(range(1,int(count)+1))
                            prepared_handoff = NativeHandoff(self.q,self.send,self.sleep)
                            native_deadline = getattr(client,'native_deadline',None)
                            budget = native_deadline(play_deadline) if callable(native_deadline) else nullcontext()
                            try:
                                with budget, self.preparation_authority(lambda:require_launch_scope(play_scope,'playing')):
                                    if retimed_play_index == index:
                                        prepared_handoff.prepare_transport(client,active,incoming,window['fadeBeats'],
                                                                           self.decks,keep_master=True)
                                    else:
                                        prepared_handoff.prepare_transport(client,active,incoming,window['fadeBeats'],self.decks)
                            except TimedHandoffWindowExpired as exc:
                                if not reserve_timed_retry(exc):
                                    raise
                            except BridgeDeadlineReached as exc:
                                missed = expired_window()
                                if not reserve_timed_retry(missed):
                                    raise missed from exc
                            break
                        checked = self.observe_timed_mixer_exit(client,active,incoming,current,expected['id'],goal)
                        if checked is None or checked[0] < goal:
                            self.sleep(.04)
                            continue
                        observed, duration, t, sampled_at = checked
                        current={**t['decks'][active-1],'beatPosition':observed}
                        if tempo_row and self.tempo_ramp.done and abs(current['bpm']-tempo_row['toBpm'])>.2:
                            raise MixerControlChanged('Deck tempos moved after alignment. No transition was sent.')
                        if observed-goal>1:
                            if retried_mixer_window:
                                raise BridgeError('Mixer checks missed the transition window. No late transition was started.')
                            missed_goal = goal
                            try:
                                window=copilot_commands.retime(self.snapshot(),current,recipe['fadeBeats'],
                                    entry_interval=cue_planner.cadence_interval(entry_cadence,index,cadence_anchor),actual_entry=window,
                                    latest_beat=goal+min(16,current['bpm']*8/60),
                                    elapsed_loop_seconds=elapsed_loop_seconds,cadence_stage='mixer-readback-retry')
                            except ValueError as exc:
                                raise BridgeError('Mixer checks missed the transition window. '+str(exc)) from exc
                            retried_mixer_window=True
                            start_beat,goal=window['entryBeat'],window['mixAtBeat']
                            self.update(targetBeat=goal,timing=dict(window),segmentBeats=window['segmentBeats'])
                            self.event('Mixer readback arrived late. Waiting for a nearby verified bar.', 'timing',
                                missedBeat=missed_goal, observedBeat=observed, readbackSeconds=duration)
                            continue
                    if current['beatPosition'] >= goal and runway<16 and not keep_rolling_tail:
                        if current['beatPosition'] - goal > 1 and not waiting_for_continuation:
                            if planned:
                                raise BridgeError('The analyzed transition window was missed. Scheduling stopped; no substitute cue was used.')
                            # A delayed native read must not turn a missed block
                            # into an immediate mid-phrase cut.
                            extra = math.ceil((current['beatPosition']+4-goal)/window['phraseBeats']) * window['phraseBeats']
                            goal += extra
                            window.update(mixAtBeat=goal, endBeat=window['endBeat']+extra,
                                          segmentBeats=window['segmentBeats']+extra)
                            self.update(targetBeat=goal, timing=dict(window), segmentBeats=window['segmentBeats'])
                            self.event('Timing read arrived late; waiting for the next grid block.', 'timing')
                            continue
                        with self.lock:
                            control = self.state['copilot']
                            if control['held'] or (control.get('command') or {}).get('status') == 'pending':
                                continue
                            if not final:self.state['phase'] = 'mixing'
                            elif snapshot['mixStyle']=='quick':
                                if (self.state.get('queuedUpdate') or {}).get('status')=='ready':
                                    continue  # adopt an insertion received as the last window ended
                                self.state['phase']='stopping'
                        break
                    if retimed_play_index == index:
                        # This reserved retry owns the next measured bar.
                        # Do not spend its short runway on spare or catalog work.
                        self.suspend_background_preparation()
                        self.sleep(.12)
                        continue
                    lookahead_slack = 0
                    if can_budget_catalog and not final:
                        cued = t['decks'][incoming-1]
                        if entry_cadence or (self.mixer and cued.get('loaded') is True and
                                             cued.get('playing') is False and cued.get('id') == expected['id']):
                            lookahead_slack = slack
                    if can_budget_catalog and timed_rolling and runway>=16:
                        # A scoped draft keeps this recording playing. Bound
                        # discovery by its requested time and a verified exit.
                        with self.lock:
                            queued = self.state.get('queuedUpdate') or {}
                            if (queued.get('status') == 'analyzing' and queued.get('timedScope')
                                    and self.queue_revision_authorized(queued)):
                                lookahead_slack = min(runway,exit_runway,copilot_commands.continuation_lookup_margin(
                                    self.state,current,window,cue_planner.cadence_interval(entry_cadence,index,cadence_anchor),elapsed_loop_seconds))
                    slack=max(slack,runway)
                    if final_rolling:
                        queued = self.state.get('queuedUpdate') or {}
                        if queued.get('ordinaryTailScope'):
                            slack = min(slack,max(0,exit_runway-(time.monotonic()-observed_at)))
                        elif queued.get('metadataRecheckId'):
                            slack = min(slack,exit_runway)
                    self.service_background(client,slack)
                    if timed_rolling:
                        verified = ready_timed_continuation()
                        if verified and verified != attempted_revision:
                            # Give the verified successor the next fresh deck
                            # read before spending this slice on more discovery.
                            continue
                    with self.lock:
                        ready_to_adopt=(self.state.get('queuedUpdate') or {}).get('status')=='ready'
                    if not final_rolling and slack>=16 and ready_to_adopt:
                        revised=self.adopt_queue(index)
                        if revised:
                            order,planned=revised
                            if final and index+1<len(order):
                                effective_tempo=(self.tempo_ramp.observed_tempo_for_flat_row(planned['tempoSchedule'][index])
                                    if not self.state.get('tempoTargets') and getattr(self.tempo_ramp,'observed_flat',False) is True
                                    and planned and planned.get('tempoSchedule') else None)
                                preload_following(client,incoming,target,index+1,effective_tempo=effective_tempo)
                                t=self.telemetry(client)
                                if index+1<len(order):
                                    entries[incoming]=round(t['decks'][incoming-1]['beatPosition'])
                                return_to_verified_exit=bool(planned)
                                revised_final=True;break
                    discovery_slack = min(slack, exit_runway) if final_rolling else slack
                    explicit_retry_deadline = None
                    if rolling:
                        now = time.monotonic()
                        clock_elapsed = now-observed_at
                        options = {'lookahead_seconds':lookahead_slack-clock_elapsed}
                        if (can_budget_catalog and final_rolling and has_rolling_lease
                                and (not timed_rolling or self.state.get('curatorOpeningGenres'))):
                            # A tail lookup is bounded by the measured exit, whether
                            # it outlives a pending Curator request or an empty native page.
                            options['tail_runway'] = max(0,exit_runway-clock_elapsed)
                            if timed_rolling:
                                physical = self.recording_preparation_runway(track['id'],current)
                                explicit_retry_deadline = observed_at + min(exit_runway,physical)
                                options['tail_runway'] = max(0,explicit_retry_deadline-now)
                        if explicit_retry_deadline is not None and _fixed_playlist is None:
                            rolling.tick_explicit_genre_tail(self,current,discovery_slack,**options)
                        else:
                            rolling.tick(self,discovery_slack,**options)
                    catalog_options = {'lookahead_seconds':lookahead_slack-(time.monotonic()-observed_at)}
                    if isinstance(getattr(self.catalog_job,'timed_tail_retry_scope',None),tuple):
                        catalog_options['explicit_retry_deadline'] = explicit_retry_deadline
                    if _fixed_playlist is None:
                        self.service_catalog(client,discovery_slack,**catalog_options)
                        self.service_dig(client,discovery_slack)
                    job = self.background_job
                    if entry_cadence and job and not job.done and slack >= 14:
                        # With runway to spare, use the gap between deck
                        # samples for queued decoder/seek readbacks. Avoid
                        # making every isolated read wait for the next full
                        # transport sample.
                        until = time.monotonic() + .12
                        while not job.done and time.monotonic() < until:
                            with self.lock:
                                pending = self.state.get('queuedUpdate') or {}
                                may_step = pending.get('id')==job.revision and self.queue_revision_authorized(pending)
                            if not may_step:
                                self.sleep(.12)
                                break
                            try:job.step(client, slack)
                            except TimedRefillRevoked:
                                job.timed_scope_revoked=True
                                break
                            except (BridgeError, ValueError, OSError) as exc:
                                job.error = str(exc)
                                job.done = True
                                break
                            remaining = until-time.monotonic()
                            if remaining > 0:
                                self.sleep(min(.012, remaining))
                    else:
                        self.sleep(.12)
                # A verified transport boundary can bypass the normal
                # low-slack service call. Neither spare clock runs in the blend.
                self.suspend_background_preparation()
                if recovered_stream:
                    elapsed_loop_seconds = 0
                    self.handoff = None
                    advance_verified_track(incoming, expected)
                    continue
                if revised_final or retry_timed_play:continue
                if final:
                    self.execute(client, Action('pause', active))
                    self.sleep(.15)
                    t = self.telemetry(client)
                    if any(d.get('playing') for d in t['decks']):
                        raise BridgeError(f'Set finished; paused state is not confirmed. Inspect {self.backend_name}.')
                    mixes = sum(row.get('verified') is True for row in self.state['transitions'])
                    self.update(phase='completed', endedAt=time.time(),
                                message=f"Set complete · {len(order)} tracks, {mixes} verified mixes", segmentProgress=1)
                    self.event('Set complete. Both decks are paused.', 'completed')
                    return
                if t['decks'][incoming-1]['id'] != expected['id'] or t['decks'][incoming-1]['playing']:
                    raise BridgeError('Incoming deck changed. No transition was sent.')
                if abs(t['decks'][active-1]['bpm']-t['decks'][incoming-1]['bpm']) > .15:
                    raise MixerControlChanged('Deck tempos moved after alignment. No transition was sent.')
                if tempo_row and not self.tempo_ramp.done:
                    raise BridgeError('Tempo ramp was not confirmed before the handoff. No transition was started.')
                self.verify_preparation_quarantine(client)
                fade_beats = window['fadeBeats']
                band_meter = band_meter_for_window()
                guarded_band_start = band_meter is not None and self.native_analysis and prepared_handoff is None
                if self.mixer and (not entry_cadence or guarded_band_start) and prepared_handoff is None:
                    self.mixer.validate_armed(client)
                    beat_sampled_at = time.monotonic()
                    observed=number(self.read(client,'beat_position', active),-10000,100000)
                    if observed-goal>1:
                        raise BridgeError('Mixer checks missed the transition window. No late transition was started.')
                    current={**current,'beatPosition':observed}
                self.availability.require_track(expected)
                dispatch_at = time.time()
                observed_start_beat = current['beatPosition']
                self.handoff=prepared_handoff or NativeHandoff(self.q,self.send,self.sleep)
                handoff_options = {'decks': self.decks} if len(self.decks)>2 else {}
                if prepared_handoff is not None:
                    @contextmanager
                    def play_guard():
                        native_deadline = getattr(client,'native_deadline',None)
                        if play_deadline is None or time.monotonic()>=play_deadline:
                            raise expired_window()
                        budget = native_deadline(play_deadline) if callable(native_deadline) else nullcontext()
                        with budget:
                            cue = planned['selections'][index+1]
                            checked = self.observe_timed_mixer_exit(client,active,incoming,current,expected['id'],goal,
                                                                   prepared_handoff,cue,
                                                                   (track,expected),physical_decks)
                            if checked is None:
                                raise MixerControlChanged('The handoff lost its playback authority. No Play was sent.')
                            last, readback_duration, reading, sampled_at = checked
                            outgoing = reading['decks'][active-1]
                            if tempo_row and abs(outgoing['bpm']-tempo_row['toBpm'])>.2:
                                raise MixerControlChanged('Deck tempos moved after alignment. No transition was sent.')
                            deadline = min(play_deadline,sampled_at+(goal+TIMED_PLAY_WINDOW_BEATS-last)*60/max(40,outgoing['bpm']))
                            if not goal<=last<=goal+TIMED_PLAY_WINDOW_BEATS or time.monotonic()>=deadline:
                                raise expired_window()
                            final_budget = native_deadline(deadline) if callable(native_deadline) else nullcontext()
                            with self.lock, self.availability.lock, final_budget, ExitStack() as refreshed_budget:
                                require_launch_scope(play_scope,'playing')
                                incoming_cue = reading.get('incomingCueProof')
                                if _fixed_playlist is not None and index == 0 and (
                                        immediate and entry_cadence or 'playlistOpeningNativeBpm' in (self.state.get('startup') or {})):
                                    self.require_playlist_opening_exit(window,outgoing,readback_duration)
                                if retimed_play_index == index and retimed_play_later:
                                    runway_sampled_at = time.monotonic()
                                    runway = self.later_exit_physical_runway(client,(active,incoming),outgoing)
                                    read_started_at = time.time()
                                    incoming_beat = number(self.read(client,'beat_position',incoming),-10_000,100_000)
                                    incoming_position = number(self.read(client,'position_ms',incoming),-3_600_000,86_400_000)/1000
                                    clock = {'beat':cue['entryBeat'], 'position':cue['entrySeconds']}
                                    if not paused_cue_clock_matches(incoming_beat,incoming_position,clock,replay=True):
                                        raise MixerControlChanged('The paused cue moved before the later handoff. No Play was sent.')
                                    active_position = number(self.read(client,'position_ms',active),-3_600_000,86_400_000)/1000
                                    active_sampled_at = time.monotonic()
                                    active_beat = number(self.read(client,'beat_position',active),-10_000,100_000)
                                    if not goal<=active_beat<=goal+TIMED_PLAY_WINDOW_BEATS:
                                        raise expired_window()
                                    age = time.monotonic()-sampled_at
                                    rate = outgoing['bpm']/60
                                    beat_advance = active_beat-last
                                    position_advance = active_position-number(outgoing.get('position'),-3600,86_400)
                                    # The earlier elapsed sample can predate its beat read by the readback group.
                                    if (not -CUE_REPLAY_TOLERANCE<=beat_advance<=age*rate+CUE_REPLAY_TOLERANCE
                                            or not -CUE_REPLAY_TOLERANCE<=position_advance<=(age+readback_duration)*1.08+CUE_REPLAY_TOLERANCE):
                                        raise MixerControlChanged('The outgoing clock moved before the later handoff. No Play was sent.')
                                    last = active_beat
                                    deadline = min(deadline,active_sampled_at+(goal+TIMED_PLAY_WINDOW_BEATS-last)/rate)
                                    if time.monotonic()>=deadline:
                                        raise expired_window()
                                    if callable(native_deadline):
                                        refreshed_budget.enter_context(native_deadline(deadline))

                                    def read_route(field, deck=None, argument=None):
                                        return self.read(client,field,deck,argument)

                                    # A route change during the runway or clock reads must still block Play.
                                    if ((self.native_analysis and self.read(client,'deck_count') != len(physical_decks))
                                            or not self.matches_recording(client,track,active)
                                            or not self.matches_recording(client,expected,incoming)
                                            or not self.timed_handoff_route_matches(read_route,active,incoming,physical_decks)):
                                        raise MixerControlChanged('The native route changed before the later handoff. No Play was sent.')
                                    if runway < fade_beats*60/outgoing['bpm']+time.monotonic()-runway_sampled_at:
                                        raise MixerControlChanged('The later handoff lost verified physical runway. No Play was sent.')
                                    require_launch_scope(play_scope,'playing')
                                    incoming_cue = guarded_incoming_cue(expected['id'],incoming,incoming_beat,incoming_position,
                                                                        cue,read_started_at)
                                self.availability.require_track(expected)
                                if time.monotonic()>=deadline:
                                    raise expired_window()
                                self.state['phase']='mixing'
                                receipt = {'at':time.time(), 'beat':last}
                                if incoming_cue is not None:
                                    receipt['incomingCueProof'] = incoming_cue
                                yield receipt

                    handoff_options['play_guard'] = play_guard
                elif not guarded_band_start:
                    self.update(phase='mixing', message=f"Mixing {track['title']} → {expected['title']}")
                    self.event(f"{fade_beats//4}-bar blend · {track['title']} → {expected['title']}", 'mix')
                gate = None
                if loop_strategy == 'outgoing':
                    handoff_options['loop_recording'] = track['engine']['selection_id']
                elif loop_strategy == 'incoming':
                    if not entry_cadence:
                        assess_incoming_loop()
                    if loop_swap is not None:
                        handoff_options.update(incoming_loop=loop_plan,
                                               incoming_recording=expected['engine']['selection_id'],
                                               incoming_track_id=expected['id'])
                if self.mixer and planned and loop_strategy != 'outgoing':
                    gate = self._arm_measured_bass(client, recipe=recipe, planned=planned, index=index, window=window,
                                                   incoming_beat=entries[incoming], outgoing=active, incoming=incoming,
                                                   loop_swap=loop_swap, band_meter=band_meter)
                    if gate is not None:
                        handoff_options['before_crossfade'] = gate
                staged_band = band_meter is not None
                if staged_band:
                    band_ids = (track['id'], expected['id'])
                    band_scope = (self.timed_play_retry_scope(),self._transport_generation)
                    band_pair = (active,incoming)
                    band_end = window['endBeat']
                    native_budget = getattr(client, 'native_deadline', None)
                    band_previous = None
                    band_release_cutoff = None

                    def band_budget(cutoff):
                        return native_budget(cutoff) if callable(native_budget) else nullcontext()

                    def require_band_mix():
                        self.check()
                        if (not self.state['active'] or self.state['phase'] != 'mixing'
                                or (self.timed_play_retry_scope(),self._transport_generation) != band_scope
                                or self.pair_decks != band_pair or self.state.get('resumeBlocked')):
                            raise MixerControlChanged('The measured crossfade lost its playback authority.')

                    if guarded_band_start:
                        play_cutoff = beat_sampled_at+(goal+1-current['beatPosition'])*60/current['bpm']

                        def require_band_play_window():
                            if time.monotonic()>=play_cutoff:
                                raise MixerControlChanged('The measured Play window expired. No Play was sent.')

                        @contextmanager
                        def band_play_guard():
                            with self.lock, self.availability.lock, band_budget(play_cutoff):
                                require_band_mix()
                                if (not self.matches_recording(client,track,active)
                                        or not self.matches_recording(client,expected,incoming)
                                        or not as_bool(self.read(client,'master_deck',active))
                                        or not as_bool(self.read(client,'playing',active))
                                        or as_bool(self.read(client,'playing',incoming))
                                        or abs(number(self.read(client,'crossfader'),0,1)
                                               -deck_rotation.crossfader_end(active))>.02):
                                    raise MixerControlChanged('The measured playing pair changed. No Play was sent.')
                                self.require_band_spares_paused(client,band_pair,physical_decks)
                                sampled_at = time.monotonic()
                                beat = number(self.read(client,'beat_position',active),-10000,100000)
                                if not goal-.1<=beat<=goal+1:
                                    raise MixerControlChanged('The measured Play window expired. No Play was sent.')
                                cutoff = min(play_cutoff,sampled_at+(goal+1-beat)*60/current['bpm'])
                                with band_budget(cutoff):
                                    if not self.matches_recording(client,expected,incoming):
                                        raise MixerControlChanged('The incoming recording changed. No measured handoff Play was sent.')
                                    require_band_mix()
                                    self.availability.require_track(expected)
                                    if time.monotonic()>=cutoff:
                                        raise MixerControlChanged('The measured Play window expired. No Play was sent.')
                                    yield {'at':time.time(), 'beat':beat}

                        handoff_options['play_guard'] = band_play_guard

                    @contextmanager
                    def band_fade_guard(fader, duration, leg):
                        cutoff = time.monotonic()+.30
                        with band_budget(cutoff):
                            beat_at = time.monotonic()
                            if leg == 'final':
                                self.mixer.verify_handoff(client)
                                proof, witnessed = self.prove_band_fade_route(client,band_pair,band_ids,physical_decks,fader,
                                                                             previous=band_previous)
                                beat = witnessed['beatPosition']
                                last_start = band_end-duration
                            else:
                                beat = number(self.read(client,'beat_position',active),-10000,100000)
                                last_start = goal+1.25
                            cutoff = min(cutoff,beat_at+(last_start-beat)*60/current['bpm'])
                            with self.lock, band_budget(cutoff):
                                require_band_mix()
                                if beat < goal-.1 or time.monotonic() >= cutoff:
                                    raise MixerControlChanged('The measured crossfade window expired. No late fade was sent.')
                                yield beat
                            if leg == 'final':
                                self.handoff.band_fade['routedReleaseProof'] = proof

                    def record_band_hold(exc):
                        stage = self.handoff.band_fade or {}
                        handoff = self.state.get('activeHandoff') or {'from':track['id'],'to':expected['id'],'timing':window}
                        self.update(activeHandoff={**handoff,'bandFade':{**stage,'status':'held','reason':str(exc)}})

                    handoff_options['band_fade_guard'] = band_fade_guard
                staged_eq = (prepared_handoff is not None and fade_beats == SHORT_EQ_FADE_BEATS
                             and self.mixer.lead_mode == 'frequency-eq' and gate is None)
                if staged_eq:
                    first_cutoff = None
                    final_clocks = None
                    final_dispatch_clock = None
                    final_start_beat_clock = None
                    incoming_overlap = planned['selections'][index+1]['maxBlendBeats']
                    extra_beats = min(1,max(0,incoming_overlap-fade_beats))
                    verified_fade_end = cue_planner.verified_overlap_end(
                        self.state['analysis'], track['id'], window, extra_beats=extra_beats)
                    early_meter = ('source_signal_level' if source_signal else 'pre_fader_signal_level'
                                   if getattr(client,'supports_pre_fader_signal',False) is True else 'signal_level')
                    def mix_scope():
                        state = self.state
                        return (state['id'],state.get('startedAt'),dj_settings.selection_epoch(state),
                                state['index'],tuple(row['id'] for row in state['order'][index:index+2]))

                    with self.lock:
                        owned_mix = mix_scope()
                        overlap_scope = self.timed_play_retry_scope(),self._transport_generation

                    def require_short_mix():
                        self.check()
                        if not self.state['active'] or self.state['phase'] != 'mixing' or mix_scope()!=owned_mix:
                            raise MixerControlChanged('Short EQ handoff lost its playback authority.')

                    native_budget = getattr(client,'native_deadline',None)
                    def short_budget(cutoff):
                        return native_budget(cutoff) if callable(native_budget) else nullcontext()

                    def prove_pair(fader, *, require_master=True, endpoint_retry=False, check_roster=False):
                        if (((self.native_analysis or endpoint_retry or check_roster)
                             and self.read(client,'deck_count') != len(physical_decks))
                                or not self.matches_recording(client,track,active)
                                or not self.matches_recording(client,expected,incoming)
                                or (require_master and not as_bool(self.read(client,'master_deck',active)))
                                or not all(as_bool(self.read(client,'playing',deck)) for deck in (active,incoming))
                                or any(as_bool(self.read(client,'playing',deck))
                                       for deck in physical_decks if deck not in (active,incoming))
                                or not all(as_bool(self.read(client,'crossfader_side',deck,deck_rotation.side(deck)))
                                           for deck in (active,incoming))
                                or (fader is not None and abs(number(self.read(client,'crossfader'),0,1)-fader)
                                    > (.001 if endpoint_retry else .005))):
                            raise MixerControlChanged('The playing pair or crossfader changed during the short EQ handoff.')

                    def read_short_phase(deck):
                        started = time.monotonic()
                        phase = number(self.read(client,'bar_phase',deck),0,1)
                        return (phase*4)%1,(started+time.monotonic())/2

                    def sample_short_clock(deck, previous, location, *, endpoint=False):
                        beat_at = time.monotonic()
                        beat = number(self.read(client,'beat_position',deck),-10000,100000)
                        phase,phase_at = read_short_phase(deck)
                        bpm = number(self.read(client,'bpm',deck),40,300)
                        advanced = beat-previous['beatPosition']
                        expected_advance = (beat_at-previous['phaseClock'])*previous['bpm']/60
                        tempo_changed = abs(bpm-previous['bpm'])>SHORT_EQ_TEMPO_TOLERANCE_BPM
                        if (advanced<-.05 or abs(advanced-expected_advance)>.30 or tempo_changed):
                            if endpoint:
                                raise ShortEQEndpointUnverified({
                                    'status': 'tempo-unverified' if tempo_changed else 'playhead-unverified',
                                    'clock': {'deck':deck,'previousBpm':previous['bpm'],'observedBpm':bpm,
                                              'expectedAdvanceBeats':expected_advance,'observedAdvanceBeats':advanced},
                                })
                            raise MixerControlChanged(f'The playhead or tempo moved {location}.')
                        return {**previous,'beatPosition':beat,'bpm':bpm,'phase':phase,'phaseClock':phase_at}

                    def prove_short_signal(previous, location, *, endpoint=False):
                        out_now = sample_short_clock(active,previous[0],location,endpoint=endpoint)
                        in_now = sample_short_clock(incoming,previous[1],location,endpoint=endpoint)
                        level_field = 'source_signal_level' if source_signal else 'signal_level'
                        in_now['level'] = number(self.read(client,level_field,incoming),0,1)
                        observed = self.mixer.signal_observation(in_now,out_now)
                        if observed['status']!='verified':
                            if endpoint:
                                status = observed['status']
                                if (status=='phase-unverified'
                                        and abs(in_now['bpm']-out_now['bpm'])>SHORT_EQ_TEMPO_TOLERANCE_BPM):
                                    status = 'tempo-unverified'
                                raise ShortEQEndpointUnverified({**observed,'status':status,'meter':level_field})
                            raise MixerControlChanged(f'Incoming signal or phase changed {location}.')
                        return {'level':observed['level'],'phaseErrorBeats':observed['phaseErrorBeats'],
                                'meter':level_field}, (out_now,in_now)

                    def require_treble_scope():
                        require_short_mix()
                        if ((self.timed_play_retry_scope(),self._transport_generation)!=overlap_scope
                                or self.pair_decks!=(active,incoming) or self.state.get('resumeBlocked')):
                            raise MixerControlChanged('The routed treble signal recheck lost its playback authority.')

                    def require_short_retry_scope(name):
                        require_short_mix()
                        control = self.state['copilot']
                        if ((self.timed_play_retry_scope(),self._transport_generation)!=overlap_scope
                                or self.pair_decks!=(active,incoming) or self.state.get('resumeBlocked')
                                or control['held'] or control['mode']=='off'
                                or (control.get('command') or {}).get('status')=='pending'):
                            raise MixerControlChanged(f'The {name} recheck lost its playback authority.')

                    def endpoint_master():
                        masters = [deck for deck in (active,incoming)
                                   if as_bool(self.read(client,'master_deck',deck))]
                        if len(masters)!=1:
                            raise MixerControlChanged('The master deck could not be confirmed at the short crossfade endpoint.')
                        return masters[0]

                    def recheck_incoming_lead(first, cutoff, last_beat):
                        stage = self.handoff.short_fade
                        delay = min(.08, .25*60/incoming_reading['bpm'])
                        if (first['status']!='signal-quiet' or not first['level']
                                or first['clockBasis']!='native-after-meter'
                                or stage['phase']!='overlap' or abs(t['crossfader']-stage['hold'])>.005
                                or 'incomingLeadSignalRetry' in stage or cutoff-time.monotonic()<=delay+.08):
                            return first
                        stage['incomingLeadSignalRetry'] = retry = {'first':first,'scheduledWaitSeconds':delay}
                        self.sleep(delay)
                        with self.lock:
                            require_short_retry_scope('incoming lead signal')
                        with short_budget(cutoff):
                            if time.monotonic()>=cutoff:
                                raise BridgeError('The short EQ step in_lead missed its timing window. No late EQ was sent.')
                            try:
                                level = number(self.read(client,first['meter'],incoming),0,1)
                            except PlaybackReadTimeout:
                                level = None
                            location = 'during the incoming lead signal recheck'
                            out_now = sample_short_clock(active,outgoing_reading,location)
                            in_now = sample_short_clock(incoming,incoming_reading,location)
                            beat = in_now['beatPosition']-entries[incoming]
                            if (beat>=last_beat or out_now['beatPosition']>=goal+last_beat
                                    or time.monotonic()>=cutoff):
                                raise BridgeError('The short EQ step in_lead missed its timing window. No late EQ was sent.')
                            proof = self.mixer.signal_observation({**in_now,'level':level},out_now)
                            retry['retry'] = {**first,**proof,'beat':beat,
                                              'routedLevel':number(self.read(client,'signal_level',incoming),0,1)}
                            if proof['status']=='verified':
                                if (not as_bool(self.read(client,'internal_mixer'))
                                        or any(as_bool(self.read(client,field)) for field in ('automix','eq_bypassed','mixer_bypassed'))
                                        or any(as_bool(self.read(client,'load_error',deck)) for deck in (active,incoming))
                                        or number(self.read(client,'signal_level',active),0,1)<.01
                                        or any(number(self.read(client,'control',deck,'eq_mid_freq'),0,1)>.03
                                               for deck in (active,incoming))):
                                    raise MixerControlChanged('Signal or lead controls changed during the incoming lead recheck.')
                                prove_pair(stage['hold'],check_roster=True)
                            return retry['retry']

                    def lead_dispatch_cutoff(cutoff, last_beat):
                        pair = ((active,outgoing_reading,goal), (incoming,incoming_reading,entries[incoming]))
                        tempos = [number(self.read(client,'bpm',deck),40,300) for deck,_,_ in pair]
                        if (abs(tempos[0]-tempos[1])>SHORT_EQ_TEMPO_TOLERANCE_BPM
                                or any(abs(bpm-row['bpm'])>SHORT_EQ_TEMPO_TOLERANCE_BPM
                                       for bpm,(_,row,_) in zip(tempos,pair,strict=True))):
                            raise MixerControlChanged('The tempo changed before the incoming lead ramp.')
                        for bpm,(deck,row,origin) in zip(tempos,pair,strict=True):
                            sampled_at = time.monotonic()
                            beat = number(self.read(client,'beat_position',deck),-10000,100000)
                            projected = row['beatPosition']+(sampled_at-row['phaseClock'])*row['bpm']/60
                            if beat<row['beatPosition']-.05 or abs(beat-projected)>.30:
                                raise MixerControlChanged('The playhead moved before the incoming lead ramp.')
                            cutoff = min(cutoff,sampled_at+(origin+last_beat-beat)*60/bpm)
                        return cutoff

                    def recheck_routed_treble(first, cutoff, last_beat):
                        # A quiet routed reading can be brief while the incoming
                        # bands finish their ramps. Never substitute a source meter.
                        stage = self.handoff.short_fade
                        now = time.monotonic()
                        beat_seconds = 60/incoming_reading['bpm']
                        delay = min(.12,.25*beat_seconds)
                        dispatch = self.mixer.short_midrange_dispatch
                        if dispatch and self.mixer.ramps.get('in_mid')==incoming:
                            sent_at,beats = dispatch
                            # Use the exact sent duration to choose when to read.
                            # Only actual readback can establish a settled band.
                            delay = max(delay,sent_at+beats*beat_seconds-now)
                        if (first['status']!='signal-quiet' or not first['level']
                                or stage['phase']!='overlap' or abs(t['crossfader']-stage['hold'])>.005
                                or 'outgoingTrebleSignalRetry' in stage or cutoff-now<=delay+.08):
                            return first
                        readback = {}
                        stage['outgoingTrebleSignalRetry'] = retry = {
                            'first':first,'scheduledWaitSeconds':delay,'controlReadback':readback,
                        }
                        self.sleep(delay)
                        with self.lock:
                            require_treble_scope()
                        # Keep Stop responsive while this read-only evidence is
                        # gathered. The dispatch below reacquires the state lock
                        # and rechecks the same lease before the existing ramp.
                        with short_budget(cutoff):
                            if time.monotonic()>=cutoff:
                                raise BridgeError('The short EQ step out_high missed its timing window. No late EQ was sent.')
                            prove_pair(stage['hold'])
                            if any(as_bool(self.read(client,'load_error',deck)) for deck in (active,incoming)):
                                raise MixerControlChanged('A playing deck reported an error during the short EQ recheck.')
                            if number(self.read(client,'signal_level',active),0,1)<.01:
                                raise MixerControlChanged('Outgoing signal could not be confirmed during the short EQ recheck.')
                            level = number(self.read(client,'signal_level',incoming),0,1)
                            if time.monotonic()>=cutoff:
                                raise BridgeError('The short EQ step out_high missed its timing window. No late EQ was sent.')
                            try:
                                self.mixer.verify_short_fade_controls(client,before_treble=True,readback=readback)
                            except ShortEQControlUnverified as exc:
                                if time.monotonic()>=cutoff:
                                    raise BridgeError('The short EQ step out_high missed its timing window. No late EQ was sent.') from exc
                                raise
                            finally:
                                if readback:
                                    retry['controlReadbackWithinWindow'] = time.monotonic()<cutoff
                            location = 'during the short EQ treble recheck'
                            out_now = sample_short_clock(active,outgoing_reading,location)
                            in_now = sample_short_clock(incoming,incoming_reading,location)
                            # A recovered metered level is useful only if the
                            # same two decks still own both program roles.
                            prove_pair(stage['hold'])
                            beat = in_now['beatPosition']-entries[incoming]
                            if (beat>=last_beat or out_now['beatPosition']>=goal+last_beat
                                    or time.monotonic()>=cutoff):
                                raise BridgeError('The short EQ step out_high missed its timing window. No late EQ was sent.')
                            proof = self.mixer.signal_observation({**in_now,'level':level},out_now)
                            retry['retry'] = {**first,**proof,'clockBasis':'native-after-meter',
                                              'beat':beat,'routedLevel':level}
                            return retry['retry']

                    @contextmanager
                    def short_fade_guard(fader, duration, leg):
                        nonlocal first_cutoff, final_clocks, final_dispatch_clock, final_start_beat_clock
                        # The last native beat read bounds the full requested leg.
                        # The first leg must end with enough room for the EQ gates.
                        end_beat = goal+4 if leg=='first' else verified_fade_end
                        last_start = end_beat-duration
                        group_cutoff = time.monotonic()+.25
                        beat_seconds = 60/current['bpm']
                        if leg=='final':
                            group_cutoff = min(read_started+.25,read_started+(last_start-outgoing_reading['beatPosition'])*beat_seconds)
                            if time.monotonic()>=group_cutoff:
                                raise BridgeError('The final short fade no longer fits the verified overlap. No final fade was sent.')
                        with short_budget(group_cutoff):
                            if leg=='final':
                                self.mixer.verify_short_fade_controls(client)
                            prove_pair(fader)
                            if leg=='final':
                                signal_proof, clocks = prove_short_signal((outgoing_reading,incoming_reading),
                                                                         'before the final short crossfade')
                                if (not self.matches_recording(client,expected,incoming)
                                        or abs(number(self.read(client,'crossfader'),0,1)-fader)>.005):
                                    raise MixerControlChanged('The incoming recording or crossfader moved before the final short crossfade.')
                            beat_at = time.monotonic()
                            beat = number(self.read(client,'beat_position',active),-10000,100000)
                            cutoff = min(group_cutoff,beat_at+(last_start-beat)*beat_seconds)
                            with self.lock, short_budget(cutoff):
                                require_short_mix()
                                if beat<goal or time.monotonic()>=cutoff:
                                    raise BridgeError('The short EQ crossfade window expired. No late fade was sent.')
                                yield beat
                                if leg=='first':
                                    first_cutoff = cutoff
                                else:
                                    self.handoff.short_fade['incomingSignalProof'] = signal_proof
                                    self.handoff.short_fade['plannedEndBeat'] = window['endBeat']
                                    self.handoff.short_fade['verifiedEndBeat'] = verified_fade_end
                                    final_clocks = clocks
                                    final_dispatch_clock = time.monotonic()
                                    final_start_beat_clock = beat_at

                    def healthy_overlap_route():
                        return (as_bool(self.read(client,'internal_mixer'))
                                and not any(as_bool(self.read(client,field))
                                            for field in ('automix','eq_bypassed','mixer_bypassed'))
                                and not any(as_bool(self.read(client,'load_error',deck)) for deck in (active,incoming)))

                    def observe_final_overlap(stage, fader, cutoff):
                        """Read two routed levels inside the time already reserved for the next poll."""
                        with short_budget(cutoff):
                            if not (self.matches_recording(client,track,active)
                                    and self.matches_recording(client,expected,incoming)
                                    and healthy_overlap_route()):
                                return 'route-unverified', None
                            sampled_at = time.time()
                            outgoing_level = number(self.read(client,'signal_level',active),0,1)
                            incoming_level = number(self.read(client,'signal_level',incoming),0,1)
                            if not healthy_overlap_route():
                                return 'route-unverified', None
                            beat_at = time.monotonic()
                            beat = number(self.read(client,'beat_position',active),-10000,100000)
                            prove_pair(None,require_master=False,check_roster=True)
                            after_fader = number(self.read(client,'crossfader'),0,1)
                        if not self.lock.acquire(blocking=False):
                            return 'authority-unverified', None
                        try:
                            require_short_retry_scope('final routed overlap')
                            if time.monotonic()>=cutoff:
                                return 'read-deadline', None
                        finally:
                            self.lock.release()
                        direction = stage['end']-stage['hold']
                        start_beat = stage['finalStartBeat']
                        projected = start_beat+(beat_at-final_start_beat_clock)*final_clocks[0]['bpm']/60
                        previous = stage['finalOverlapSamples']
                        if (not .05<after_fader<.95 or (after_fader-fader)*direction<0
                                or not start_beat<beat<start_beat+SHORT_EQ_FINAL_BEATS or abs(beat-projected)>.30
                                or (previous and beat<=previous[-1]['outgoingBeat'])):
                            return 'position-unverified', None
                        return 'sampled', {'outgoingDeck':active,'incomingDeck':incoming,'outgoingId':track['id'],
                                'incomingId':expected['id'],'meter':'signal_level','outgoingLevel':outgoing_level,
                                'incomingLevel':incoming_level,'faderBefore':fader,'crossfader':after_fader,
                                'outgoingBeat':beat,'sampledAt':sampled_at,'readCompletedAt':time.time()}

                    def await_short_endpoint():
                        """Observe the issued tail without replaying or changing any control."""
                        stage = self.handoff.short_fade
                        endpoint = stage['end']
                        arrival = final_dispatch_clock+SHORT_EQ_FINAL_BEATS*60/final_clocks[0]['bpm']
                        settle_by = min(deadline,arrival+.20)
                        finish_by = min(deadline,settle_by+.5)
                        stage['endpointReadRetries'] = 0
                        stage['outgoingTreble'] = {'status':'unverified'}
                        stage['finalOverlapSamples'] = []
                        overlap_windows = stage['finalOverlapWindows'] = ['not-observed', 'not-observed']
                        overlap_attempted = set()
                        treble_attempted = False
                        retry_master = None
                        while time.monotonic()<finish_by:
                            with self.lock:
                                require_short_mix()
                            cutoff = min(finish_by,time.monotonic()+.25)
                            try:
                                with short_budget(cutoff):
                                    fader = number(self.read(client,'crossfader'),0,1)
                                    at_endpoint = abs(fader-endpoint)<=.001
                                    if retry_master is not None and not at_endpoint:
                                        raise MixerControlChanged('The crossfader moved during the short crossfade endpoint recheck.')
                                    if at_endpoint:
                                        beat = number(self.read(client,'beat_position',active),-10000,100000)
                                        if beat<stage['finalStartBeat']+SHORT_EQ_FINAL_BEATS-.25:
                                            raise MixerControlChanged('Crossfader reached the endpoint before the verified short fade finished.')
                                        self.mixer.verify_handoff(client)
                                        prove_pair(endpoint,require_master=False)
                                        proof, _ = prove_short_signal(final_clocks,'at the short crossfade endpoint',endpoint=True)
                                        if (not self.matches_recording(client,expected,incoming)
                                                or not as_bool(self.read(client,'playing',incoming))
                                                or abs(number(self.read(client,'crossfader'),0,1)-endpoint)>.001):
                                            raise MixerControlChanged('The incoming recording or crossfader moved at the short crossfade endpoint.')
                                if time.monotonic()>=cutoff:
                                    raise BridgeDeadlineReached('Short crossfade endpoint read deadline reached.')
                            except ShortEQEndpointUnverified as exc:
                                if time.monotonic()>=cutoff:
                                    raise ShortEQEndpointUnverified({
                                        'status':'timing-unverified','lateObservation':exc.proof,
                                    }) from exc
                                diagnostic = exc.proof
                                delay = min(.08,.25*60/final_clocks[1]['bpm'])
                                if (stage['endpointReadRetries'] or diagnostic['status']!='signal-quiet'
                                        or diagnostic['meter']!='signal_level' or diagnostic['level']<=0
                                        or finish_by-time.monotonic()<=delay+.08):
                                    raise
                                try:
                                    with short_budget(cutoff):
                                        prove_pair(endpoint,require_master=False,endpoint_retry=True)
                                        retry_master = endpoint_master()
                                except (PlaybackReadTimeout,BridgeDeadlineReached):
                                    raise exc from None
                                if time.monotonic()>=cutoff or finish_by-time.monotonic()<=delay+.08:
                                    raise
                                with self.lock:
                                    require_short_retry_scope('short crossfade endpoint')
                                stage['endpointReadRetries'] = 1
                                stage['endpointSignalRetry'] = {'first':diagnostic}
                                self.sleep(delay)
                                self.check()
                                continue
                            except (PlaybackReadTimeout,BridgeDeadlineReached):
                                if stage['endpointReadRetries'] or time.monotonic()>=finish_by:
                                    break
                                stage['endpointReadRetries'] = 1
                                continue  # Restart the complete read-only proof on fresh clocks.
                            if at_endpoint:
                                return proof, cutoff, retry_master
                            next_poll = min(settle_by,time.monotonic()+.08)
                            sampled_overlap = False
                            # One read within the still-audible fade, bracketed by
                            # actual fader readback in the intended direction.
                            travel = (fader-stage['hold'])/(endpoint-stage['hold'])
                            if not treble_attempted and .67<=travel<=.85 and .05<fader<.95:
                                treble_cutoff = min(time.monotonic()+.055,arrival)
                                if time.monotonic()<treble_cutoff:
                                    treble_attempted = True
                                    try:
                                        with short_budget(treble_cutoff):
                                            treble = number(self.read(client,'control',active,'eq_high_freq'),0,1)
                                            after_fader = number(self.read(client,'crossfader'),0,1)
                                    except (BridgeError,OSError,ValueError):
                                        pass  # An optional measurement does not control either deck.
                                    else:
                                        after_travel = (after_fader-stage['hold'])/(endpoint-stage['hold'])
                                        if time.monotonic()<treble_cutoff and travel<=after_travel<1 and .05<after_fader<.95:
                                            stage['outgoingTreble'] = {
                                                'status':'verified' if treble <= SHORT_EQ_TREBLE_MAX else 'above-target',
                                                'deck':active,'value':treble,'crossfader':after_fader,'sampledAt':time.time(),
                                            }
                            if callable(native_budget) and .05<fader<.95:
                                overlap_cutoff = min(next_poll-.005,time.monotonic()+.055,arrival-.08)
                                for point, (low,high) in enumerate(((.18,.36),(.40,.64))):
                                    if point in overlap_attempted or not low<=travel<=high:
                                        continue
                                    if time.monotonic()>=overlap_cutoff:
                                        overlap_windows[point] = 'budget-unavailable'
                                        continue
                                    overlap_attempted.add(point)
                                    sampled_overlap = True
                                    try:
                                        status, sample = observe_final_overlap(stage,fader,overlap_cutoff)
                                    except (PlaybackReadTimeout,BridgeDeadlineReached):
                                        overlap_windows[point] = 'read-deadline'
                                        continue
                                    except MixerControlChanged:
                                        overlap_windows[point] = 'route-or-authority-unverified'
                                        continue
                                    except (BridgeError,OSError,ValueError):
                                        overlap_windows[point] = 'read-unverified'
                                        continue  # Keep incomplete evidence out of the verified receipt.
                                    overlap_windows[point] = status
                                    if sample is not None:
                                        stage['finalOverlapSamples'].append(sample)
                            remaining = settle_by-time.monotonic()
                            if remaining<=0:
                                raise MixerControlChanged('The short crossfade did not reach its verified endpoint. No outgoing Pause was sent.')
                            sleep_for = max(0,next_poll-time.monotonic()) if sampled_overlap else .08
                            self.sleep(min(sleep_for,remaining))
                        raise BridgeError('Short crossfade endpoint readback timed out during playback. No outgoing Pause was sent.')

                    def record_short_hold(exc, samples=()):
                        previous = samples[-1] if samples else {}
                        latest = {'from':track['id'],'to':expected['id'],'timing':dict(window),
                                  'observedStartBeat':self.handoff.play_receipt['beat'],
                                  'incomingCueBeat':entries[incoming], 'status':'held',
                                  'shortFade':dict(self.handoff.short_fade or {}), 'failedAt':time.time(),
                                  'reason':str(exc), 'lastEQBeat':previous.get('beat'),
                                  'lastEQReadCompletedAt':previous.get('readCompletedAt'),
                                  'steps':sorted(self.mixer.done)}
                        if isinstance(exc,ShortEQInputUnverified):
                            latest['shortFade']['inputProof'] = dict(exc.proof)
                        elif isinstance(exc,ShortEQEndpointUnverified):
                            latest['shortFade']['endpointFailureProof'] = dict(exc.proof)
                        self.update(activeHandoff=latest)

                    handoff_options['short_fade_guard'] = short_fade_guard
                try:
                    if guarded_band_start:
                        # Keep logical A/B rotation on a four-deck skin. Count
                        # and read all physical spares inside the Play deadline.
                        with band_budget(play_cutoff):
                            require_band_play_window()
                            count = number(self.read(client,'deck_count'),2,4)
                            require_band_play_window()
                            if count not in (2,4) or max(self.decks)>count:
                                raise MixerControlChanged('The native deck layout changed. No Play was sent.')
                            physical_decks = tuple(range(1,int(count)+1))
                            if any(as_bool(self.read(client,'playing',deck)) for deck in physical_decks if deck not in band_pair):
                                raise MixerControlChanged('Another physical deck is playing. No measured handoff Play was sent.')
                            require_band_play_window()
                            with self.lock:
                                require_band_mix()
                                self.handoff.prepare_transport(client,active,incoming,fade_beats,self.decks)
                    loop_state = self.handoff.dispatch(client,active,incoming,fade_beats,**handoff_options)
                except (BridgeError,OSError,ValueError) as exc:
                    if guarded_band_start and isinstance(exc,BridgeDeadlineReached) and not self.handoff.dispatched:
                        missed = MixerControlChanged('The measured Play window expired. No Play was sent.')
                        record_band_hold(missed)
                        raise missed from exc
                    if isinstance(exc,TimedHandoffWindowExpired) and reserve_timed_retry(exc):
                        continue
                    if isinstance(exc,BridgeDeadlineReached) and prepared_handoff is not None and not prepared_handoff.dispatched:
                        missed = expired_window()
                        if reserve_timed_retry(missed):
                            continue
                        raise missed from exc
                    if staged_eq and self.handoff.play_receipt is not None:
                        record_short_hold(exc)
                    if staged_band:
                        record_band_hold(exc)
                    raise
                if staged_eq:
                    try:
                        with self.lock,short_budget(first_cutoff):
                            require_short_mix()
                            if time.monotonic()>=first_cutoff:
                                raise BridgeError('The short EQ crossfade window expired. No late level ramp was sent.')
                            self.mixer.begin(client)
                    except (BridgeError,OSError,ValueError) as exc:
                        record_short_hold(exc)
                        raise
                if self.handoff.play_receipt is not None:
                    dispatch_at = self.handoff.play_receipt['at']
                    observed_start_beat = self.handoff.play_receipt['beat']
                    self.update(phase='mixing', message=f"Mixing {track['title']} → {expected['title']}")
                    self.event(f"{fade_beats//4}-bar blend · {track['title']} → {expected['title']}", 'mix',
                               playDispatchedAt=dispatch_at, observedStartBeat=observed_start_beat)
                if self.mixer and not staged_eq:
                    self.mixer.begin(client)
                deadline = time.monotonic() + fade_beats*60/target + 8
                evidence = {'from': track['id'], 'to': expected['id'], 'at': dispatch_at, 'samples': [],
                            'timing': copy.deepcopy(window), 'observedStartBeat':observed_start_beat,
                            'incomingCueBeat':entries[incoming], 'recipe':recipe, 'mixerSamples':[]}
                if self.native_analysis:
                    evidence['samplePair'] = {'outgoingDeck':active,'incomingDeck':incoming,'meter':'signal_level'}
                if self.handoff.play_receipt is not None:
                    evidence['playConfirmedAt'] = self.handoff.play_confirmed_at
                if loop_strategy == 'incoming':
                    if loop_state is None:
                        reason = ('Measured incoming-signal verification is disabled or unavailable.' if not source_signal
                                  else 'Playback adapter does not verify continuous loops.' if not continuous_loops
                                  else 'No measured loop and bass swap fit the transition.' if loop_plan
                                  else 'No measured short intro fits the transition.')
                        loop_state = {'kind': 'incoming', 'status': 'skipped', 'reason': reason}
                    evidence['incomingLoop'] = loop_state
                    if loop_state['status'] == 'skipped':
                        self.event(loop_state['reason'], 'technique', technique='incoming-loop')
                elif self.handoff.loop:
                    evidence['loop'] = {'deck': active, 'beats': self.handoff.loop['beats'],
                                        'startMs': self.handoff.loop['startMs'], 'wraps': 0}
                last_outgoing_beat = None
                short_eq_progress = 0
                overlap_recovered = False
                bass_retry = None
                bass_cutoff = None
                if tempo_row:evidence.update(tempoPlan=copy.deepcopy(tempo_row),tempoSamples=copy.deepcopy(self.tempo_ramp.samples))
                self.update(activeHandoff={k:evidence[k] for k in ('from','to','observedStartBeat','incomingCueBeat','timing')})
                while time.monotonic() < deadline:
                    if staged_eq and self.handoff.short_fade['phase']=='finishing':
                        break  # The tail has all EQ actions. Only bounded endpoint observations remain.
                    incoming_loop = self.handoff.incoming_plan
                    interval = .035 if incoming_loop else .16
                    if staged_eq and short_eq_progress>=4.5:
                        interval = .045
                    retrying_bass = bass_retry is not None and 'in_low' not in self.mixer.done
                    retrying_band_release = staged_band and band_release_cutoff is not None
                    self.sleep(bass_retry[0] if retrying_bass else .05 if retrying_band_release else interval)
                    read_started = time.monotonic()
                    try:
                        if retrying_bass:
                            if read_started>=bass_cutoff:
                                raise BridgeError('The short EQ step in_low missed its timing window. No late EQ was sent.')
                            with short_budget(bass_cutoff):
                                t = self.telemetry(client,clock_only=True)
                        elif retrying_band_release:
                            with band_budget(band_release_cutoff):
                                require_band_mix()
                                self.require_band_mix_route(client, band_pair, require_outgoing_master=False)
                                t = self.telemetry(client,clock_only=True)
                                self.require_band_spares_paused(client, band_pair, physical_decks)
                                require_band_mix()
                        else:
                            t = self.telemetry(client, clock_only=True) if incoming_loop or staged_eq or staged_band else self.telemetry(client)
                        incoming_reading, outgoing_reading = t['decks'][incoming-1], t['decks'][active-1]
                        loop_readback = self.handoff.advance_incoming_loop(client, outgoing_reading, incoming_reading)
                        progress = incoming_reading['beatPosition'] - entries[incoming]
                        if incoming_loop:
                            progress = outgoing_reading['beatPosition'] - goal
                            incoming_reading = {**incoming_reading, 'loopLanded': loop_readback['status'] == 'landed'}
                        if staged_band:
                            stage = self.handoff.band_fade
                            travel = (t['crossfader']-stage['start']) / (stage['end']-stage['start'])
                            hold_travel = (stage['hold']-stage['start']) / (stage['end']-stage['start'])
                            if ((outgoing_reading.get('id'),incoming_reading.get('id')) != band_ids
                                    or not all(d.get('playing') for d in (outgoing_reading,incoming_reading))
                                    or (stage['phase'] == 'overlap' and not -.01 <= travel <= hold_travel+.01)):
                                raise MixerControlChanged('The playing pair or crossfader changed during the measured blend.')
                            clocks = (outgoing_reading,incoming_reading)
                            if band_previous is not None and not all(self.continuous_band_clock(old,new)
                                                                    for old,new in zip(band_previous,clocks,strict=True)):
                                raise MixerControlChanged('The native playhead moved outside the measured blend.')
                            band_previous = clocks
                            if stage['phase'] == 'finishing':
                                observed = self.mixer.band_signal_observation(incoming_reading,outgoing_reading)
                                observation = {**observed, 'crossfader':t['crossfader'],
                                               'outgoingBeat':outgoing_reading['beatPosition']}
                                if retrying_band_release:
                                    recheck = stage['releaseSignalRecheck']
                                    recheck['retry'] = observation
                                    first = recheck['first']
                                    span = stage['end']-stage['hold']
                                    travel_since_first = (t['crossfader']-first['crossfader'])/span
                                    elapsed_beats = outgoing_reading['beatPosition']-first['outgoingBeat']
                                    if (time.monotonic()>=band_release_cutoff
                                            or not -.015 <= travel_since_first <= elapsed_beats/BAND_FADE_FINAL_BEATS+.12
                                            or not -.01 <= (t['crossfader']-stage['hold'])/span <= 1.01):
                                        raise MixerControlChanged('The measured crossfade changed during the release signal recheck.')
                                    band_release_cutoff = None
                                if observed['status'] != 'verified':
                                    if (observed['status']=='signal-quiet' and outgoing_reading['level']>=.01
                                            and 'releaseSignalRecheck' not in stage):
                                        require_band_mix()
                                        # Recheck early enough to leave meaningful outgoing
                                        # fader travel if the signal still cannot be confirmed.
                                        now = time.monotonic()
                                        release_travel = (t['crossfader']-stage['hold'])/(stage['end']-stage['hold'])
                                        last_safe = BAND_FADE_FINAL_BEATS*.55
                                        beats_left = min(stage['finalStartBeat']+last_safe-outgoing_reading['beatPosition'],
                                                         last_safe-BAND_FADE_FINAL_BEATS*release_travel)
                                        cutoff = min(deadline, now+.22, read_started+beats_left*60/outgoing_reading['bpm'])
                                        if now+.05<cutoff:
                                            stage['releaseSignalRecheck'] = {'first':observation}
                                            band_release_cutoff = cutoff
                                            continue
                                    stage['releaseSignalHold'] = observation
                                    raise BandReleaseInputUnverified(observed)
                                aligned_signal = True
                            else:
                                aligned_signal = self.mixer.band_signal_proof(incoming_reading,outgoing_reading) is not None
                            routed_input = aligned_signal and travel >= .08 and outgoing_reading['level'] >= .01

                            @contextmanager
                            def band_step_guard(name, last_beat):
                                cutoff = read_started+(last_beat-progress)*60/incoming_reading['bpm']
                                with band_budget(cutoff):
                                    if name.startswith('out_') and (
                                            number(self.read(client,'signal_level',incoming),0,1)<.01
                                            or number(self.read(client,'signal_level',active),0,1)<.01
                                            or not all(as_bool(self.read(client,'crossfader_side',deck,deck_rotation.side(deck)))
                                                       for deck in band_pair)):
                                        raise MixerControlChanged('Routed playback changed before a measured EQ move.')
                                    with self.lock:
                                        require_band_mix()
                                        if time.monotonic() >= cutoff:
                                            raise MixerControlChanged('The measured EQ window expired. No late change was sent.')
                                        yield
                        if staged_eq:
                            short_eq_progress = outgoing_reading['beatPosition']-goal
                            short_fade = self.handoff.short_fade
                            if ((outgoing_reading.get('id'),incoming_reading.get('id')) != (track['id'],expected['id'])
                                    or not all(deck.get('playing') for deck in (outgoing_reading,incoming_reading))
                                    or (short_fade['phase']=='overlap' and
                                        (t['crossfader']-short_fade['hold'])*(short_fade['end']-short_fade['hold'])>.015)):
                                raise MixerControlChanged('The playing pair or crossfader changed during the short EQ handoff.')
                            if retrying_bass:
                                with self.lock:
                                    require_short_mix()
                                    if ((self.timed_play_retry_scope(),self._transport_generation)!=overlap_scope
                                            or self.pair_decks!=(active,incoming)):
                                        raise MixerControlChanged('The bass signal recheck lost its playback authority.')
                                with short_budget(bass_cutoff):
                                    if any(as_bool(self.read(client,'load_error',deck)) for deck in (active,incoming)):
                                        raise MixerControlChanged('A playing deck reported an error during the bass signal recheck.')
                                fresh_pair = (outgoing_reading,incoming_reading)
                                if abs(t['crossfader']-short_fade['hold'])>.005 or any(
                                        abs(now['bpm']-bpm)>.15
                                        or abs(now['beatPosition']-beat-(now['phaseClock']-at)*bpm/60)>.30
                                        for now,(beat,at,bpm) in zip(fresh_pair,bass_retry[1],strict=True)):
                                    raise MixerControlChanged('The playhead, tempo or crossfader moved during the bass signal recheck.')

                            @contextmanager
                            def step_guard(name, last_beat):
                                nonlocal bass_cutoff
                                cutoff = read_started+(last_beat-progress)*60/incoming_reading['bpm']
                                if name=='in_low':
                                    bass_cutoff = cutoff if bass_cutoff is None else min(bass_cutoff,cutoff)
                                    cutoff = bass_cutoff
                                elif retrying_bass and 'in_low' not in self.mixer.done:
                                    raise MixerControlChanged('Outgoing bass was not confirmed down during the bass signal recheck.')
                                if time.monotonic()>=cutoff:
                                    raise BridgeError(f'The short EQ step {name} missed its timing window. No late EQ was sent.')
                                # Low and mid are deliberately cut during the bass
                                # and lead transfer. A routed meter can underread
                                # here without disproving deck playback.
                                meter = early_meter if name in ('out_low','out_lead','in_low','in_lead') else 'signal_level'
                                level = incoming_reading.get('level')
                                clock_basis = 'telemetry'
                                in_clock,out_clock = incoming_reading,outgoing_reading
                                with short_budget(cutoff):
                                    if meter!='signal_level':
                                        try:
                                            level = number(self.read(client,meter,incoming),0,1)
                                        except (BridgeError,OSError,ValueError):
                                            level = None
                                    if level is not None or meter=='signal_level':
                                        if (not self.matches_recording(client,track,active)
                                                or not self.matches_recording(client,expected,incoming)):
                                            raise MixerControlChanged('The playing pair changed before the short EQ step.')
                                    if meter!='signal_level' and level is not None:
                                        # A new source read cannot authorize an EQ move using
                                        # beat phases that predate that potentially slow call.
                                        try:
                                            out_bpm = number(self.read(client,'bpm',active),40,300)
                                            in_bpm = number(self.read(client,'bpm',incoming),40,300)
                                            out_playing = as_bool(self.read(client,'playing',active))
                                            in_playing = as_bool(self.read(client,'playing',incoming))
                                            out_phase,out_at = read_short_phase(active)
                                            in_phase,in_at = read_short_phase(incoming)
                                            out_clock = {'bpm':out_bpm,'playing':out_playing,'phase':out_phase,'phaseClock':out_at}
                                            in_clock = {'bpm':in_bpm,'playing':in_playing,'phase':in_phase,'phaseClock':in_at}
                                            clock_basis = 'native-after-meter'
                                        except (BridgeError,OSError,ValueError):
                                            in_clock,out_clock = {},{}
                                            clock_basis = 'unavailable'
                                input_proof = self.mixer.signal_observation({**in_clock,'level':level},out_clock)
                                receipt = {**input_proof,'meter':meter,'clockBasis':clock_basis,'step':name,
                                           'beat':progress,'routedLevel':incoming_reading.get('level')}
                                if name=='out_high' and receipt['status']=='signal-quiet':
                                    cutoff = min(cutoff, read_started+(goal+last_beat-outgoing_reading['beatPosition'])*60/outgoing_reading['bpm'])
                                    receipt = recheck_routed_treble(receipt,cutoff,last_beat)
                                lead_rechecked = False
                                if name=='in_lead' and receipt['status']=='signal-quiet':
                                    # Keep the full one-beat lead ramp and two-beat final crossfade inside the original window.
                                    lead_last = min(last_beat, min(verified_fade_end,window['endBeat'])-goal
                                                    -SHORT_EQ_FINAL_BEATS-SHORT_EQ_FADE_BEATS//8)
                                    lead_cutoff = min(cutoff,read_started+(lead_last-progress)*60/incoming_reading['bpm'],
                                                      read_started+(goal+lead_last-outgoing_reading['beatPosition'])*60/outgoing_reading['bpm'])
                                    first = receipt
                                    receipt = recheck_incoming_lead(first,lead_cutoff,lead_last)
                                    lead_rechecked = receipt is not first
                                    if lead_rechecked:
                                        cutoff = lead_cutoff
                                with self.lock,short_budget(cutoff):
                                    require_short_mix()
                                    if name=='out_high' and receipt['clockBasis']=='native-after-meter':
                                        require_treble_scope()
                                    if lead_rechecked:
                                        require_short_retry_scope('incoming lead signal')
                                        if receipt['status']=='verified':
                                            if not (self.matches_recording(client,track,active)
                                                    and self.matches_recording(client,expected,incoming)):
                                                raise MixerControlChanged('The recording changed before the incoming lead ramp.')
                                            cutoff = lead_dispatch_cutoff(cutoff,lead_last)
                                            require_short_retry_scope('incoming lead signal')
                                    if retrying_bass and name=='in_low':
                                        short_fade['incomingBassRetry']['retry'] = receipt
                                    if receipt['status']!='verified':
                                        raise ShortEQInputUnverified(receipt)
                                    if retrying_bass and name=='in_low':
                                        if ((self.timed_play_retry_scope(),self._transport_generation)!=overlap_scope
                                                or self.pair_decks!=(active,incoming)):
                                            raise MixerControlChanged('The bass signal recheck lost its playback authority.')
                                        prove_pair(short_fade['hold'])
                                        if (any(number(self.read(client,'control',deck,'eq_low_freq'),0,1)>.03
                                                for deck in (active,incoming))
                                                or abs(in_clock['bpm']-incoming_reading['bpm'])>.15
                                                or abs(out_clock['bpm']-outgoing_reading['bpm'])>.15):
                                            raise MixerControlChanged('Mixer controls changed during the bass signal recheck.')
                                        for deck,reading in zip((active,incoming),fresh_pair,strict=True):
                                            at = time.monotonic()
                                            beat = number(self.read(client,'beat_position',deck),-10000,100000)
                                            projected = reading['beatPosition']+(at-reading['phaseClock'])*reading['bpm']/60
                                            if abs(beat-projected)>.30:
                                                raise MixerControlChanged('The playhead moved during the bass signal recheck.')
                                    if time.monotonic()>=cutoff:
                                        raise BridgeError(f'The short EQ step {name} missed its timing window. No late EQ was sent.')
                                    with short_budget(cutoff) if lead_rechecked else nullcontext():
                                        yield
                                    if name=='out_low':
                                        short_fade['earlyInputProof'] = receipt

                        if self.mixer:
                            # Tick reads the outgoing bass prerequisite before step_guard runs.
                            with short_budget(bass_cutoff) if retrying_bass else nullcontext():
                                if self.mixer.signal_pair and (band_meter or self.mixer.recipe.get('bassSwap')):
                                    incoming_reading = {**incoming_reading,
                                                        'level': self.read(client, band_meter or 'source_signal_level', incoming)}
                                options = {'step_guard': step_guard} if staged_eq else {}
                                if staged_band:
                                    options = {'routed_input':routed_input, 'step_guard':band_step_guard}
                                controls = self.mixer.tick(client, progress, incoming_state=incoming_reading,
                                                           outgoing_state=outgoing_reading, **options)
                            if retrying_bass and 'in_low' not in self.mixer.done:
                                raise MixerControlChanged('Outgoing bass was not confirmed down during the bass signal recheck.')
                            self.update(transitionControl=controls)
                            evidence['mixerSamples'].append(controls)
                            if staged_band and stage['phase'] == 'overlap':
                                if (routed_input and abs(t['crossfader']-stage['hold'])<=.005
                                        and self.mixer.band_fade_ready(controls)):
                                    self.handoff.finish_band_fade(client, band_fade_guard)
                                elif outgoing_reading['beatPosition'] >= band_end-BAND_FADE_FINAL_BEATS:
                                    raise MixerControlChanged('Routed takeover was not confirmed in time. The crossfade stayed at the overlap hold.')
                            if staged_eq and short_fade['phase']=='overlap':
                                release_by = verified_fade_end-SHORT_EQ_FINAL_BEATS
                                if (self.mixer.short_fade_ready(controls)
                                        and self.mixer.signal_proof(incoming_reading,outgoing_reading) is not None):
                                    self.handoff.finish_short_fade(client,short_fade_guard)
                                elif outgoing_reading['beatPosition']>=release_by:
                                    raise BridgeError('The short EQ and incoming signal were not confirmed in time. No final fade was sent.')
                    except (BridgeError,OSError,ValueError) as exc:
                        if staged_band:
                            record_band_hold(exc)
                        if staged_eq:
                            if (bass_retry is None and isinstance(exc,ShortEQInputUnverified)
                                    and exc.proof['step']=='in_low' and exc.proof['status']=='signal-quiet'
                                    and exc.proof['level']>0
                                    and exc.proof['clockBasis']=='native-after-meter'
                                    and short_fade['phase']=='overlap'
                                    and abs(t['crossfader']-short_fade['hold'])<=.005):
                                delay = min(.08,.25*60/incoming_reading['bpm'])
                                if bass_cutoff-time.monotonic() > delay+.08:
                                    # Re-enter the same mixer step so outgoing low readback is required again.
                                    pair = (outgoing_reading,incoming_reading)
                                    bass_retry = delay,tuple((row['beatPosition'],row['phaseClock'],row['bpm']) for row in pair)
                                    short_fade['incomingBassRetry'] = {'first':exc.proof}
                                    continue
                            if self.recover_short_overlap(client,(active,incoming),(track,expected),overlap_scope):
                                overlap_recovered = True
                                break
                            record_short_hold(exc, evidence['mixerSamples'])
                        raise
                    # The pair in deck order, so A/B samples read as before.
                    a,b = (t['decks'][deck-1] for deck in sorted((active,incoming)))
                    if a.get('playing') and b.get('playing'):
                        raw_delta = abs(a['phase']-b['phase'])
                        phase_elapsed = b.get('phaseClock', 0) - a.get('phaseClock', 0)
                        delta = (a['phase'] + phase_elapsed*a['bpm']/60 - b['phase']) % 1
                        sample = {'bpmA': a['bpm'], 'bpmB': b['bpm'],
                            'phaseDifference': min(delta,1-delta), 'rawPhaseDifference': min(raw_delta,1-raw_delta),
                            'phaseReadOffsetSeconds': phase_elapsed, 'syncA':a['sync'],'syncB':b['sync'],
                            'crossfader':t['crossfader'], 'levelA':a['level'],'levelB':b['level']}
                        if self.native_analysis and len(evidence['samples'])<MAX_TIMED_OVERLAP_SAMPLES:
                            sample['sampledAt'] = t.get('sampledAt')
                            sample['outgoingBeat'] = t['decks'][active-1]['beatPosition']
                        evidence['samples'].append(sample)
                    if 'loop' in evidence:
                        outgoing_beat = t['decks'][active-1]['beatPosition']
                        if last_outgoing_beat is not None and outgoing_beat < last_outgoing_beat - 1:
                            evidence['loop']['wraps'] += 1
                        last_outgoing_beat = outgoing_beat
                    self.update(segmentProgress=max(0, min(1, (goal-start_beat+max(0, progress))/(window['endBeat']-start_beat))))
                    endpoint = abs(t['crossfader']-deck_rotation.crossfader_end(incoming)) <= .001
                    if staged_eq and endpoint:
                        exc = MixerControlChanged('Crossfader reached the endpoint before the verified short fade finished.')
                        record_short_hold(exc,evidence['mixerSamples'])
                        raise exc
                    if staged_band and endpoint and (stage['phase'] != 'finishing'
                            or outgoing_reading['beatPosition'] < stage['finalStartBeat']+BAND_FADE_FINAL_BEATS-.25):
                        failure = MixerControlChanged('The measured crossfade reached its endpoint outside the authorized release.')
                        record_band_hold(failure)
                        raise failure
                    if endpoint and incoming_reading['playing'] and (not incoming_loop or loop_readback['status'] == 'landed'):
                        break
                else:
                    exc = BridgeError('Transition completion was not confirmed. Scheduling stopped; no repeat mix was sent.')
                    if staged_eq:
                        record_short_hold(exc,evidence['mixerSamples'])
                    if staged_band:
                        record_band_hold(exc)
                    raise exc
                if overlap_recovered:
                    try:
                        with self.lock:
                            if (self.timed_play_retry_scope(),self._transport_generation) != overlap_scope:
                                raise MixerControlChanged('Control changed after restoring the outgoing deck.')
                            order,planned = self.substitute_rejected_preload(index+1)
                            recovery_scope = self.timed_play_retry_scope(),self._transport_generation

                        def authorize_replacement():
                            self.check()
                            if (not self.owns_timed_play_window(recovery_scope[0][0],(active,incoming))
                                    or (self.timed_play_retry_scope(),self._transport_generation) != recovery_scope
                                    or self.state['copilot']['mode'] != 'leading' or not self.state.get('rollingQueue')
                                    or self.state.get('resumeBlocked') or not self.state['setlist']['allowReorder']):
                                raise MixerControlChanged('The replacement lost playback ownership.')

                        def next_exit(reading, fade, *, final=False):
                            return copilot_commands.retime(self.snapshot(),reading,fade,final,
                                entry_interval=cue_planner.cadence_interval(entry_cadence,index,cadence_anchor),
                                actual_entry=window,elapsed_loop_seconds=elapsed_loop_seconds,continuation=True,
                                cadence_stage='stream-recovery')

                        t = self.telemetry(client,clock_only=True)
                        current = t['decks'][active-1]
                        row = planned['tempoSchedule'][index]
                        if (not current.get('playing') or current['id'] != track['id'] or row['durationBeats']
                                or abs(current['bpm']-row['toBpm']) > .15):
                            raise BridgeError('The restored track could not keep the replacement tempo.')
                        if self.tempo_ramp:
                            self.tempo_ramp.reserved_exit = self.tempo_ramp.reserved_owner = None
                        if index+1 < len(order):
                            next_track = order[index+1]
                            next_recipe = copy.deepcopy(planned['transitions'][index])
                            next_exit(current,next_recipe['fadeBeats'])
                            failed_cue = deck_rotation.row(t,incoming)
                            if failed_cue.get('id') != expected['id'] or failed_cue.get('playing') is not False:
                                raise BridgeError('The failed incoming recording changed. No replacement was loaded.')
                            target = incoming,expected['engine']['selection_id']
                            with self.preparation_authority(authorize_replacement,failed_occupant=target):
                                ready(client,next_track,incoming,current['bpm'],index+1,measured_rearm=True)
                            with self.preparation_authority(authorize_replacement):
                                arm_session_mixer(client,active,incoming,next_recipe,analyzed=True)
                            t = self.telemetry(client,clock_only=True)
                            current,cued = copilot_commands.playing_pair({**self.snapshot(),'telemetry':t})
                            entries[incoming] = round(cued['beatPosition'])
                            rolling_continuation = next_recipe,next_exit(current,next_recipe['fadeBeats'])
                        else:
                            resume_window = next_exit(current,0,final=True)
                        self.handoff = None
                    except (BridgeError,OSError,ValueError) as exc:
                        raise RollingContinuationHeld(f'The outgoing stream is restored. Replacement held: {exc}') from exc
                    continue
                try:
                    if staged_eq:
                        signal_proof, cutoff, retry_master = await_short_endpoint()
                        evidence['completedAt'] = time.time()
                        if retry_master is not None:
                            # Recheck both program roles after the new meter. Keep
                            # the native reads outside the lock so Stop can cancel.
                            try:
                                with short_budget(cutoff):
                                    self.mixer.verify_handoff(client)
                                    prove_pair(self.handoff.short_fade['end'],require_master=False,endpoint_retry=True)
                                    if endpoint_master()!=retry_master:
                                        raise MixerControlChanged('The master deck changed during the short crossfade endpoint recheck.')
                            except (PlaybackReadTimeout,BridgeDeadlineReached,OSError) as exc:
                                raise BridgeError('The short crossfade endpoint recheck expired. No outgoing Pause was sent.') from exc
                        # Pause is outside the read-only retry. Uncertain sends are never replayed.
                        try:
                            with self.lock,short_budget(cutoff):
                                require_short_mix()
                                if not self.matches_recording(client,track,active):
                                    raise MixerControlChanged('The outgoing recording changed. No Pause was sent.')
                                if retry_master is not None:
                                    require_short_retry_scope('short crossfade endpoint')
                                if time.monotonic()>=cutoff:
                                    raise BridgeError('The short crossfade endpoint proof expired. No outgoing Pause was sent.')
                                self.execute(client, Action('pause', active))
                        except (PlaybackReadTimeout,BridgeDeadlineReached,OSError) as exc:
                            raise BridgeError('Outgoing Pause could not be confirmed during playback. No repeat Pause was sent.') from exc
                        evidence['shortFade'] = {**self.handoff.short_fade,'endpointSignalProof':signal_proof}
                    elif staged_band:
                        cutoff = time.monotonic()+.30
                        with band_budget(cutoff):
                            self.mixer.verify_handoff(client)
                            proof, _ = self.prove_band_fade_route(client,band_pair,band_ids,physical_decks,stage['end'],
                                                                 endpoint=True,previous=band_previous)
                            with self.lock:
                                require_band_mix()
                                if (not self.matches_recording(client,track,active)
                                        or not self.matches_recording(client,expected,incoming)
                                        or abs(number(self.read(client,'crossfader'),0,1)-stage['end'])>.001):
                                    raise MixerControlChanged('The measured endpoint proof changed. No outgoing Pause was sent.')
                                self.require_band_spares_paused(client,band_pair,physical_decks)
                                require_band_mix()
                                if time.monotonic()>=cutoff:
                                    raise MixerControlChanged('The measured endpoint proof expired. No outgoing Pause was sent.')
                                evidence['completedAt'] = time.time()
                                self.execute(client, Action('pause', active))
                            evidence['bandFade'] = {**stage, 'endpointSignalProof':proof}
                    else:
                        if self.mixer:
                            self.mixer.verify_handoff(client)
                        evidence['completedAt'] = time.time()
                        self.execute(client, Action('pause', active))
                except (BridgeError,OSError,ValueError) as exc:
                    if staged_eq:
                        record_short_hold(exc,evidence['mixerSamples'])
                    if staged_band:
                        record_band_hold(exc)
                    raise
                self.sleep(.15)
                try:
                    if staged_eq:
                        pause_read_cutoff = time.monotonic()+.25
                        with short_budget(pause_read_cutoff):
                            outgoing_still_playing = as_bool(self.read(client, 'playing', active))
                            if not self.matches_recording(client,track,active):
                                raise MixerControlChanged('The outgoing recording changed before Pause readback.')
                            if time.monotonic()>=pause_read_cutoff:
                                raise BridgeDeadlineReached('The outgoing Pause readback expired.')
                    else:
                        outgoing_still_playing = as_bool(self.read(client, 'playing', active))
                except (PlaybackReadTimeout,BridgeDeadlineReached) as exc:
                    if not staged_eq:
                        raise
                    failure = BridgeError('Outgoing Pause readback timed out during playback. No repeat Pause was sent.')
                    record_short_hold(failure,evidence['mixerSamples'])
                    raise failure from exc
                except MixerControlChanged as exc:
                    if staged_eq:
                        record_short_hold(exc,evidence['mixerSamples'])
                    raise
                if outgoing_still_playing:
                    failure = BridgeError('Outgoing deck did not pause. Scheduling stopped.')
                    if staged_eq:
                        record_short_hold(failure,evidence['mixerSamples'])
                    raise failure
                if staged_eq:
                    evidence['shortFade']['outgoingPauseConfirmedAt'] = time.time()
                evidence['syncObserved'] = any(s['syncA'] or s['syncB'] for s in evidence['samples'])
                if not staged_eq:
                    self.handoff.cancel_ramps(client)
                    loop_release = self.handoff.release_loop(client)
                elapsed_loop_seconds = 0
                if loop_strategy == 'incoming' and loop_state['status'] == 'landed':
                    loop_bpm = number(t['decks'][incoming-1]['bpm'],40,300)
                    elapsed_loop_seconds = loop_state['wraps'] * loop_state['beats'] * 60 / loop_bpm
                    loop_state['estimatedRepeatSeconds'] = elapsed_loop_seconds
                if 'loop' in evidence:
                    evidence['loop']['releaseStatus'] = loop_release
                    evidence['loop']['released'] = loop_release == 'released'
                with self.lock:
                    if staged_eq:
                        require_short_mix()
                        if time.monotonic()>=pause_read_cutoff:
                            failure = BridgeError('Outgoing Pause readback expired before handoff confirmation.')
                            record_short_hold(failure,evidence['mixerSamples'])
                            raise failure
                    if staged_band and self.native_analysis:
                        publish_cutoff = time.monotonic()+.25
                        try:
                            with band_budget(publish_cutoff):
                                require_band_mix()
                                if as_bool(self.read(client,'playing',active)):
                                    raise MixerControlChanged('The outgoing Pause is no longer confirmed.')
                                paused_at = time.time()
                                level = number(self.read(client,'signal_level',incoming),0,1)
                                meter_at = time.time()
                                if as_bool(self.read(client,'load_error',incoming)):
                                    raise MixerControlChanged('An incoming stream fault was reported after outgoing Pause.')
                                if level<.01:
                                    raise MixerControlChanged('The incoming deck was not audible after outgoing Pause.')
                                beat_started = time.monotonic()
                                beat = number(self.read(client,'beat_position',incoming),-10000,100000)
                                phase_clock = (beat_started+time.monotonic())/2
                                position = number(self.read(client,'position_ms',incoming),-3_600_000,3_600_000)/1000
                                prior = band_previous[1]
                                elapsed = time.monotonic()-prior['phaseClock']
                                sampled_at = time.time()
                                max_advance = elapsed*(1+self.state.get('maxTempoShift',8)/100)+CUE_REPLAY_TOLERANCE
                                if (beat<=prior['beatPosition'] or not 0<position-prior['position']<=max_advance
                                        or not self.continuous_band_clock(prior,
                                            {'beatPosition':beat,'phaseClock':phase_clock})):
                                    raise MixerControlChanged('The incoming native clock did not advance continuously after outgoing Pause.')
                                if (as_bool(self.read(client,'playing',active))
                                        or not as_bool(self.read(client,'playing',incoming))
                                        or not self.matches_recording(client,track,active)
                                        or not self.matches_recording(client,expected,incoming)
                                        or abs(number(self.read(client,'crossfader'),0,1)-stage['end'])>.001):
                                    raise MixerControlChanged('The measured playing pair changed after outgoing Pause.')
                                self.require_band_spares_paused(client,band_pair,physical_decks)
                                require_band_mix()
                                if time.monotonic()>=publish_cutoff:
                                    raise MixerControlChanged('The measured handoff proof expired before confirmation.')
                                evidence['bandFade'].update(outgoingPauseConfirmedAt=paused_at,
                                    incomingSoloProof={'deck':incoming,'level':level,'meter':'signal_level',
                                        'beatPosition':beat,'positionSeconds':position,'meterSampledAt':meter_at,
                                        'sampledAt':sampled_at})
                        except (BridgeError,OSError,ValueError) as exc:
                            record_band_hold(exc)
                            raise
                    if self.handoff.play_receipt and (cue_proof:=self.handoff.play_receipt.get('incomingCueProof')):
                        evidence['incomingCueProof'] = cue_proof
                    if self.native_analysis and rolling and _fixed_playlist is None and fade_beats == SHORT_EQ_FADE_BEATS:
                        # Retain the actual route behind these already-sampled deck
                        # meters. A standard fade can succeed with native stems,
                        # a first-signal gate, or without guarded preparation.
                        evidence['shortBlend'] = {
                            'mode': 'short-eq' if staged_eq else 'measured-bands' if staged_band else 'standard',
                            'preparedPlay': prepared_handoff is not None,
                            'leadControl': self.mixer.lead_mode if self.mixer else None,
                            'preFadeSignalGate': (band_meter or 'source_signal_level') if gate is not None else None,
                        }
                        if staged_eq:
                            evidence['shortBlend']['earlyInputMeter'] = early_meter
                    evidence['verified'] = True
                    self.state['transitions'].append(evidence)
                self.event(f"Handoff confirmed · {expected['title']}", 'transition', syncObserved=evidence['syncObserved'])
                self.archive_verified_transition(evidence, archive_owner, t, (active, incoming), (track, expected), rolling)
                if staged_eq:
                    self.handoff.cancel_ramps(client)
                if self.mixer:
                    self.mixer.cancel_ramps(client)
                    if staged_eq:
                        reset_cutoff = time.monotonic()+.25
                        with self.lock, short_budget(reset_cutoff):
                            require_short_mix()
                            if not self.matches_recording(client,track,active):
                                raise MixerControlChanged('The outgoing recording changed. No paused mixer reset was sent.')
                            if time.monotonic()>=reset_cutoff:
                                raise BridgeDeadlineReached('Paused mixer reset proof expired. No reset was sent.')
                            self.mixer.reset_paused(client,active)
                    else:
                        self.mixer.reset_paused(client,active)
                advance_verified_track(incoming, expected)
        with self.lock:
            if request_id is not None:
                current = self.state
                plan = current.get('executionPlan') or {}
                context = {'sessionId':current['id'], 'planId':plan.get('id'),
                           'trackIds':[row['id'] for row in current['order']]}
                if (current['active'] or current['phase'] != 'ready' or not plan.get('applied')
                        or context != expected or request_id == current.get('startRequestId')
                        or snapshot['id'] != context['sessionId'] or (planned or {}).get('id') != context['planId']
                        or [row['id'] for row in order] != context['trackIds']):
                    raise ValueError('The prepared set changed before Start. No control was sent.')
            self._launch(work, 'loading')
            if not resume and not _single_rolling_opener:
                self.state.pop('curatorOpeningArtist',None)
                self.state.pop('curatorNamedOpener',None)
                self.state.pop('curatorOpeningStyleHints',None)
            self.state.pop('scopedStop',None)
            self.state.pop('scopedStartCleanup',None)
            # The worker cannot update or execute while admission owns this lock.
            if request_id is not None:
                self.state.update(startRequestId=request_id, startedAt=None, endedAt=None)
            else:
                self.state.pop('startRequestId',None)
        return self.snapshot()

    def observe_trajectory_entry(self, index, track):
        before = self.state.get('genreTrajectory')
        after = genre_trajectory.observe(before,self.state.get('startedAt'),index,track)
        if after is before:
            return
        self.update(genreTrajectory=after)
        if after['phaseStarts']!=before['phaseStarts']:
            phase = after['phases'][after['phaseIndex']]
            self.event(f"{track['title']} confirmed the next genre phase.",'genre-phase',
                       phaseIndex=after['phaseIndex'],trackId=track['id'],genres=phase['genres'],basis=phase['basis'])

    def console_control(self, data):
        from hyphy_engine.vdj_controls import validate_control
        validate_control(data)
        if not self.control_lock.acquire(timeout=.35):
            raise ValueError(f'{self.backend_name} is busy. No control was queued; try again after readings refresh.')
        try:
            s=self.snapshot()
            if s['active'] or s['phase']!='takeover':
                raise ValueError('Take over the set before using manual console controls.')
            with self.connect(timeout=.3,budget_seconds=4) as client:
                result=console_control(client,data)
                self.console_readings={};self.eq_readings={}
                try:self.telemetry(client,observing=True)
                except (BridgeError,OSError):pass
            self.event(result['message'],kind='control',control=result['control'],verified=result['verified'])
            return dict(result,session=self.snapshot())
        finally:
            self.control_lock.release()

    def observe_once(self):
        """Native loads are visible even before the agent has built a queue."""
        with self.lock:
            if self.state['active'] or not self.control_lock.acquire(blocking=False):return False
            self.observing=True
        try:
            with self.connect(timeout=.2,budget_seconds=2) as client:
                self.telemetry(client,observing=True)
            return True
        except (BridgeError,OSError):
            return False
        finally:
            with self.lock:
                self.observing=False
                self.control_lock.release()

    def observe(self):
        """Keep visuals truthful after takeover without issuing transport."""
        while True:
            began=time.monotonic()
            self.observe_once()
            # Fast physical readback is independent of slower catalog/AI polls.
            # The nonblocking ownership guard still yields to every mix/load.
            time.sleep(max(.01,.05-(time.monotonic()-began)))

    def program_summary_snapshot(self):
        """Copy the booth clock, loaded records and library without past mix samples."""
        with self.lock:
            state = self.state
            fields = ('id', 'operatorFresh', 'phase', 'active', 'index', 'order', 'telemetry',
                      'timing', 'mixStyle', 'startedAt', 'endedAt')
            readout = {key: state[key] for key in fields if key in state}
            loaded = {deck.get('id') for deck in (state.get('telemetry') or {}).get('decks', [])}
            analysis = (state.get('analysis') or {}).get('tracks', [])
            plan = state.get('executionPlan') or {}
            readout['analysis'] = {'tracks': [
                {key: row[key] for key in ('id', 'duration', 'energyMap') if key in row}
                for row in analysis if row.get('id') in loaded]}
            readout['executionPlan'] = {'applied': plan.get('applied'), 'selections': [
                {key: cue[key] for key in ('trackId', 'exitBeat') if key in cue}
                for cue in plan.get('selections', []) if cue.get('trackId') in loaded]}
            readout = copy.deepcopy(readout)
        restricted = {row['trackId'] for row in self.availability.snapshot() if row['code'] == PREVIEW_ONLY}
        for row in readout['order']:
            if row['id'] in restricted:
                row['playback_verified'] = False
        return readout

    def program(self, *, summary=False):
        s = self.program_summary_snapshot() if summary else self.snapshot()
        t = s.get('telemetry')
        fresh = bool(t and -2 <= time.time()-t['sampledAt'] < 3)
        if not t:
            if s.get('operatorFresh'):
                now=time.time()
                return {'app':'Hyphy Engine','backend':'Hyphy Engine','connected':True,'playing':False,'paused':True,
                        'current':None,'library':[],'session':s['id'],'sessionPhase':s['phase'],
                        'clock':{'bpm':None,'playing':False,'sampledAtUnixMs':now*1000},'updated':now}
            return None
        deck = t['decks'][0 if t['crossfader'] < .5 else 1]
        available=[d for d in t['decks'] if d.get('loaded') is not False and not d.get('unavailable')]
        # A paused, completed set keeps its last recording as the program.
        # Moving the hardware crossfader alone cannot resurrect an older track
        # or a next-track countdown. New manual loads still use observed decks.
        index=s.get('index',-1)
        if (s['phase']=='completed' and available and all(d.get('playing') is False for d in available)
                and 0<=index<len(s['order']) and all(d.get('id') in {v['id'] for v in s['order']} for d in available)):
            deck=next((d for d in available if d.get('id')==s['order'][index]['id']),deck)
        if not deck.get('playing'):
            deck=next((d for d in available if d.get('playing')),deck)
        if deck.get('loaded') is False:
            deck=next(iter(available),deck)
        playing = fresh and deck.get('playing', False)
        controls=deck.get('controls') or {}
        native_fresh=fresh and -2<=time.time()-controls.get('sampledAt',0)<3
        track=next((v for v in s['order'] if v['id']==deck.get('id')),None)
        library=list(s['order'])
        if deck.get('id') and track is None:
            track={'id':deck['id'],'title':deck.get('title',''),'artist':deck.get('artist',''),
                   'bpm':controls.get('originalBpm') or deck.get('bpm'),
                   'camelot':controls.get('key') if native_fresh else None,
                   'duration':controls.get('durationMs',0)/1000 or None,'source':self.backend_name}
            library.append(track)
        evidence=next((v for v in (s.get('analysis') or {}).get('tracks',[]) if v['id']==deck.get('id')),None)
        current_index=next((i for i,v in enumerate(s['order']) if v['id']==deck.get('id')),-1)
        next_track=s['order'][current_index+1] if 0<=current_index<len(s['order'])-1 else None
        cue=next((v for v in (s.get('executionPlan') or {}).get('selections',[]) if v['trackId']==deck.get('id')),None)
        exit_beat=cue['exitBeat'] if cue else None
        scheduled=(s.get('timing') or {}).get('mixAtBeat')
        if (s.get('active') and s['phase'] in ('playing','mixing') and current_index==index and
                ((s.get('executionPlan') or {}).get('applied') or
                 (s.get('mixStyle')=='quick' and (s.get('timing') or {}).get('basis')=='native-beat-grid')) and
                type(scheduled) in (int,float) and math.isfinite(scheduled)):
            exit_beat=scheduled  # Go can advance the verified exit independently of the saved plan.
        remaining=(exit_beat-deck['beatPosition'])*60/deck['bpm'] if exit_beat is not None and deck.get('bpm') and deck.get('beatPosition') is not None else None
        elapsed=max(0,(s.get('endedAt') or (time.time() if fresh else t['sampledAt']))-s['startedAt']) if s.get('startedAt') else 0
        return {'app': 'Hyphy Engine', 'backend': self.backend_name, 'connected': fresh,
                'playing': playing, 'paused': not playing, 'current': deck.get('id'),
                'library': library, 'session': s['id'], 'sessionPhase': s['phase'],
                'positionSeconds':deck.get('position'), 'durationSeconds':controls.get('durationMs',0)/1000 or (evidence or {}).get('duration'),
                'key':controls.get('key') if native_fresh else (track or {}).get('camelot'), 'energyMap':(evidence or {}).get('energyMap'),
                'nextTrack':next_track, 'transitionInSeconds':max(0,remaining) if remaining is not None and next_track else None,
                'setElapsedSeconds':elapsed, 'room':None, 'setTimeline':None if summary else set_timeline(s,deck),
                'clock': {'bpm':deck.get('bpm'), 'beatPosition':deck.get('beatPosition'),
                          'playing':playing, 'sampledAtUnixMs':t['sampledAt']*1000,
                          'trackId':deck.get('id'), 'estimatedGrid':True,
                          'outputLatencySeconds':0}, 'updated':t['sampledAt']}
