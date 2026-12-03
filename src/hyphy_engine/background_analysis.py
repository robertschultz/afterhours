"""Cooperative spare-deck preparation; the playback worker is the sole OSC owner.

The analysis thread has NO socket. Each of its bounded calls goes through a
mailbox serviced only with time to spare before a handoff. Provider requests
and audio capture are absent. Cancellation releases blocked calls promptly.
"""
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
import copy
import math
import queue
import re
import threading
import time
import uuid
from hyphy_engine.dj_bridge import BridgeDeadlineReached, BridgeError, as_bool
from hyphy_engine.catalog import locator_digest as identity
from hyphy_engine.catalog import LoadCleanupUnconfirmed, is_digest, recording_id
from hyphy_engine.audio_analysis import (
    AudioAnalysisTimeout, AudioEndMarkerMissing, DecodedDurationMismatch, MAX_SCAN_SECONDS,
    scan_track, restore_effect, PLUGIN, PLUGIN_BUNDLE,
)
from hyphy_engine.waveform_analysis import scan_waveform, verified_waveform
from hyphy_engine.native_analysis import NativeAnalysisUnsettled, PausedMetadataReadTimeout, track_analysis
from hyphy_engine.playback import PlaybackReadTimeout
from hyphy_engine.track_metadata import finite_number
from hyphy_engine.vdj_catalog import AutomaticSpareOccupied, ExactRestoreFolderChanged, dispatch_empty_spare
from hyphy_engine.vdj_mixing import CONTROLS, LEAD_CONTROLS, loop_cleanup_descriptor

class AnalysisCancelled(Exception):pass
class CatalogInterrupted(BridgeError):pass
class SpareStreamRejected(BridgeError):pass


class OptionalCueBudgetReached(Exception):
    """Extra cue work expired while the ordinary verified cues stayed usable."""


DECODE_DURATION_TOLERANCE = .05
DECODE_VERIFICATION = 'two-stable-scans-and-native-sound-end'


def sound_end_marker(evidence):
    return next((point['seconds'] for point in evidence['points'] if point['label']=='realEnd'),None)


@dataclass(frozen=True)
class VerifiedOpeningDecode:
    selection_id: str
    digest: str
    sound_end: float
    duration: float
    verified_at: float
    passes: int

    @classmethod
    def from_scan(cls, selection_id, receipt, evidence):
        duration = finite_number(evidence.get('duration'),.001,MAX_SCAN_SECONDS)
        end = finite_number(receipt.get('soundEndSeconds'),.001,MAX_SCAN_SECONDS)
        at = finite_number(receipt.get('verifiedAt'),0,1e11)
        passes = receipt.get('passes')
        digest = receipt.get('reportDigest')
        if (not is_digest(selection_id) or receipt.get('recordingId')!=selection_id
                or receipt.get('method')!=DECODE_VERIFICATION or not is_digest(digest)
                or duration is None or end is None or end>duration or at is None
                or type(passes) is not int or passes<2):
            return None
        proof = cls(selection_id,digest,end,duration,at,passes)
        return proof if proof.matches(evidence) else None

    def matches(self, evidence):
        energy = evidence.get('energyMap') or {}
        duration = finite_number(evidence.get('duration'),.001,MAX_SCAN_SECONDS)
        end = finite_number(sound_end_marker(evidence),.001,MAX_SCAN_SECONDS)
        return (energy.get('reportDigest')==self.digest and energy.get('verification')==DECODE_VERIFICATION
                and duration is not None and abs(duration-self.duration)<=DECODE_DURATION_TOLERANCE
                and end==self.sound_end)


class OptionalCueReadUnavailable(Exception):
    """A read-only check for an extra cue did not reply."""


class SpareLoadIdentityChanged(BridgeError):
    """The muted spare contains a verified recording other than the owned one."""


class SpareLoadIdentityUnconfirmed(BridgeError):
    """An owned spare reports a load but its exact identity read timed out."""

class SpareLoadPending(BridgeError):
    """The isolated deck is empty, with an owned Load that may still finish."""

PLUGIN_INFO=PLUGIN_BUNDLE / 'Contents/Info.plist'


def _identity_changed_message(deck):
    return f'Analysis deck {deck} recording changed; cleanup ownership needs inspection.'


def four_deck_tools(path=None):
    """Whether the installed analysis plugin can prepare on any isolated deck (0.3.0 or later)."""
    import plistlib
    try:
        with open(path or PLUGIN_INFO,'rb') as handle:version=str(plistlib.load(handle).get('CFBundleShortVersionString',''))
        parts=tuple(int(x) for x in version.split('.')[:3])
    except (OSError,ValueError,plistlib.InvalidFileException):return False
    return len(parts)>=2 and parts>=(0,3)


def _native_number(client, script):
    raw = client.query(script)
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise BridgeError(f'VirtualDJ did not confirm a numeric value for {script}.') from exc
    if isinstance(raw, bool) or not math.isfinite(value):
        raise BridgeError(f'VirtualDJ did not confirm a numeric value for {script}.')
    return value


def guard_deck(client, deck=3):
    # Any of the four decks can be a spare in a four-deck rotation; which ones
    # are spare right now is the preparation pool's decision, never this guard's.
    if type(deck) is int and deck in (1,2,3,4):
        count = _native_number(client, 'get_decks')
        if count.is_integer() and count >= 4 and _native_number(client, f'deck {deck} get_deck') == deck:
            return
    raise BridgeError('Background analysis needs a four-deck VirtualDJ layout; The analysis deck must not alias A/B.')

def guard_isolation(client, deck=3):
    guard_deck(client,deck)
    if (as_bool(client.query(f'deck {deck} play','bool')) or float(client.query(f'deck {deck} volume'))!=0 or
            as_bool(client.query(f'deck {deck} pfl','bool'))):
        raise BridgeError(f'Analysis deck {deck} is no longer paused and isolated. Background preparation stopped.')

def cleanup_descriptor(value):
    """Validate saved ownership as data, never accept recovered engine verbs."""
    if not isinstance(value,dict) or value.get('version')!=1 or type(value.get('deck')) is not int or value['deck'] not in ((1,2,3,4) if value.get('fourDeck') is True else (3,4)):
        raise BridgeError('Analysis cleanup has an invalid spare-deck descriptor.')
    owner=value.get('ownerId');sid=value.get('selectionId');baseline=value.get('baseline')
    if not isinstance(owner,str) or not re.fullmatch(r'[0-9a-f]{32}',owner):
        raise BridgeError('Analysis cleanup ownership is missing.')
    if sid is not None and (not isinstance(sid,str) or not re.fullmatch(r'[0-9a-f]{64}',sid)):
        raise BridgeError('Analysis cleanup recording identity is invalid.')
    if not isinstance(baseline,dict):raise BridgeError('Analysis cleanup baseline is missing.')
    volume=baseline.get('volume');effect=baseline.get('effect')
    if (type(volume) not in (int,float) or not math.isfinite(volume) or not 0<=volume<=1 or
            type(baseline.get('pfl')) is not bool or not isinstance(effect,str) or
            not re.fullmatch(r'[A-Za-z0-9 _.\-]{0,80}',effect)):
        raise BridgeError('Analysis cleanup baseline is invalid.')
    for field in ('loadPending','unloadRequested','restoreRequested','identityChanged','identityUnconfirmed','isolatedPendingLoad'):
        if type(value.get(field,False)) is not bool:raise BridgeError('Analysis cleanup stage is invalid.')
    error = str(value.get('error') or '')[:300]
    # Older Stop retries persisted the exact mismatch error without its flag.
    revoked = value.get('identityChanged') or error == _identity_changed_message(value['deck'])
    # Only a four-deck set can have prepared on A or B, and it says so.
    return {'version':1,'ownerId':owner,'deck':value['deck'],'selectionId':sid,
            'baseline':copy.deepcopy(baseline),'loadPending':value.get('loadPending',False),
            'unloadRequested':value.get('unloadRequested',False),
            'restoreRequested':value.get('restoreRequested',False),'error':error,
            **({'identityChanged': True} if revoked else {}),
            **({'identityUnconfirmed': True} if value.get('identityUnconfirmed') else {}),
            **({'isolatedPendingLoad': True} if value.get('isolatedPendingLoad') else {}),
            **({'fourDeck':True} if value['deck'] in (1,2) else {})}

def merge_cleanup_pending(*sources):
    """Keep known cleanup and any independent unknown latch through recovery."""
    names=[];decks={};loops={};conflicts=set();loop_conflicts=set();unknown=False
    opening_pause_scratch = False
    successor_pitch_scratch = False
    solo_opening = False
    paused_mixer_arm = None
    conflicting_mixer_arm = False
    for source in sources:
        if not isinstance(source,dict):unknown=True;continue
        ramps=source.get('ramps',[])
        if not isinstance(ramps,list) or not all(isinstance(name,str) for name in ramps):unknown=True
        else:names.extend(ramps)
        analysis=source.get('analysis',[])
        if not isinstance(analysis,list):unknown=True;analysis=[]
        for value in analysis:
            try:row=cleanup_descriptor(value)
            except BridgeError:unknown=True;continue
            deck=row['deck'];before=decks.get(deck)
            if before and any(before[k]!=row[k] for k in ('ownerId','selectionId','baseline')):
                conflicts.add(deck);unknown=True
            else:
                if before:
                    for field in ('unloadRequested','restoreRequested'):row[field]=row[field] or before[field]
                    row['loadPending']=row['loadPending'] and before['loadPending']
                    for field in ('identityChanged','identityUnconfirmed','isolatedPendingLoad'):
                        if before.get(field):row[field] = True
                decks[deck]=row
        retained_loops = source.get('loops', [])
        if not isinstance(retained_loops, list):
            unknown = True
            retained_loops = []
        for value in retained_loops:
            try:row = loop_cleanup_descriptor(value)
            except BridgeError:
                unknown = True
                continue
            deck = row['deck']
            if deck in loops and row != loops[deck]:
                loop_conflicts.add(deck)
                unknown = True
            else:
                loops[deck] = row
        opening_pause_scratch |= source.get('openingPauseScratch') is True
        successor_pitch_scratch |= source.get('successorPitchScratch') is True
        solo_opening |= source.get('soloOpening') is True
        if 'pausedMixerArm' in source:
            arm = source['pausedMixerArm']
            controls = arm.get('controls') if isinstance(arm,dict) else None
            if (not isinstance(controls,dict) or set(arm)!={'deck','controls'}
                    or type(arm['deck']) is not int or arm['deck'] not in (1,2)
                    or set(controls) not in (set(CONTROLS),set(CONTROLS+LEAD_CONTROLS))
                    or any(type(value) not in (int,float) or not 0<=value<=1 for value in controls.values())):
                unknown = True
            elif paused_mixer_arm is None:
                paused_mixer_arm = copy.deepcopy(arm)
            elif paused_mixer_arm != arm:
                conflicting_mixer_arm = unknown = True
        unknown=unknown or bool(source.get('unknown'))
    analysis=[row for deck,row in sorted(decks.items()) if deck not in conflicts]
    retained_loops = [row for deck, row in sorted(loops.items()) if deck not in loop_conflicts]
    result={'ramps':sorted(set(names)), 'unknown':unknown or not (
        names or analysis or retained_loops or opening_pause_scratch or successor_pitch_scratch or solo_opening or paused_mixer_arm)}
    if analysis:result['analysis']=analysis
    if retained_loops:result['loops']=retained_loops
    if opening_pause_scratch:result['openingPauseScratch']=True
    if successor_pitch_scratch:result['successorPitchScratch']=True
    if solo_opening:result['soloOpening']=True
    if paused_mixer_arm and not conflicting_mixer_arm:result['pausedMixerArm']=paused_mixer_arm
    return result

def cleanup_analysis_deck(client, descriptor, *, verify_only=False):
    """Recover only the retained exact spare-deck ownership; never start audio."""
    row=cleanup_descriptor(descriptor);deck=row['deck'];baseline=row['baseline']
    expected_effect=baseline['effect'] or PLUGIN
    def effect_is_restored():
        return (client.query(f'deck {deck} get_effect_name 1','text')==expected_effect and
                not as_bool(client.query(f'deck {deck} effect_active 1','bool')))
    if verify_only and row['loadPending']:
        raise BridgeError(f'Analysis deck {deck} still has an unconfirmed load. Stop explicitly before restarting.')
    if row.get('identityChanged') or verify_only:
        # A fresh set can verify a restored spare without dispatching an
        # unload. A different recording revokes further write authority.
        def empty_and_stopped():
            guard_deck(client, deck)
            return (not as_bool(client.query(f'deck {deck} play', 'bool')) and
                    not as_bool(client.query(f'deck {deck} loaded', 'bool')) and
                    not as_bool(client.query(f'deck {deck} deck_has_error', 'bool')))
        if empty_and_stopped() and effect_is_restored():
            volume = _native_number(client, f'deck {deck} volume')
            if (0 <= volume <= 1 and abs(volume - baseline['volume']) < .00001 and
                    as_bool(client.query(f'deck {deck} pfl', 'bool')) == baseline['pfl'] and
                    empty_and_stopped()):
                return
        raise SpareLoadIdentityChanged(
            f'Analysis deck {deck} needs operator cleanup. Empty the deck, restore its original '
            'volume, headphone cue and inactive effect, then retry Stop.')

    def isolated_identity(*, initial=False):
        # A failed owned Load can apply the host's automatic headphone cue
        # even though the deck never loaded audio. Recover only that empty,
        # muted, stopped deck while its original effect is still intact.
        if row['loadPending'] and row['selectionId'] and not baseline['pfl']:
            guard_deck(client,deck)
            if (as_bool(client.query(f'deck {deck} pfl','bool')) and
                    not as_bool(client.query(f'deck {deck} play','bool')) and
                    float(client.query(f'deck {deck} volume'))==0 and
                    not as_bool(client.query(f'deck {deck} loaded','bool')) and
                    as_bool(client.query(f'deck {deck} deck_has_error','bool')) and effect_is_restored()):
                client.send(f'deck {deck} play ? nothing : deck {deck} loaded ? nothing : deck {deck} pfl off')
        guard_isolation(client,deck)
        loaded=as_bool(client.query(f'deck {deck} loaded','bool'))
        if loaded:
            try:locator = client.query(f'deck {deck} get_filepath', 'text')
            except PlaybackReadTimeout as exc:
                if initial and row['selectionId'] and not (row['unloadRequested'] or row['restoreRequested']):
                    raise SpareLoadIdentityUnconfirmed(
                        f'Isolated preparation deck {deck} still has no exact recording readback.'
                    ) from exc
                raise
            if not row['selectionId'] or not isinstance(locator, str) or not locator.strip():
                raise BridgeError(f'Analysis deck {deck} recording identity is unconfirmed; cleanup needs inspection.')
            if identity(locator) != row['selectionId']:
                descriptor['identityChanged'] = True
                raise SpareLoadIdentityChanged(_identity_changed_message(deck))
        if loaded:
            row['loadPending']=False;descriptor['loadPending']=False
        elif row['loadPending']:
            # Empty alone can still mean a download is in flight. A native
            # load error on our stopped, isolated deck settles that attempt.
            if not as_bool(client.query(f'deck {deck} deck_has_error','bool')):
                raise SpareLoadPending(f'Analysis deck {deck} stream load is still unconfirmed; isolation and ownership were retained.')
            guard_isolation(client,deck)
            if as_bool(client.query(f'deck {deck} loaded','bool')):
                raise BridgeError(f'Analysis deck {deck} changed during cleanup; ownership was retained.')
            row['loadPending']=False;descriptor['loadPending']=False
            # VirtualDJ retains its disk-error flag on an empty deck. Clear
            # the failed selection before another Load can inherit that flag.
            row['unloadRequested']=True;descriptor['unloadRequested']=True
            client.send(f'deck {deck} play ? nothing : deck {deck} loaded ? nothing : '
                        f'deck {deck} deck_has_error ? deck {deck} unload : nothing')
        return loaded
    def owned_empty():
        guard_deck(client, deck)
        if as_bool(client.query(f'deck {deck} play','bool')) or as_bool(client.query(f'deck {deck} loaded','bool')):
            return None
        if not effect_is_restored():
            return None
        volume = float(client.query(f'deck {deck} volume'))
        if min(abs(volume), abs(volume-baseline['volume'])) >= .00001:
            raise BridgeError(f'Analysis deck {deck} channel level changed after unload.')
        return volume, as_bool(client.query(f'deck {deck} pfl','bool'))

    # VirtualDJ may toggle auto headphone cue during an owned unload. Once
    # the same deck is empty, stopped, and has its baseline effect, restore
    # its controls without treating a harmless cue toggle as audible playback.
    empty = owned_empty() if row['unloadRequested'] or row['restoreRequested'] else None
    if empty is None:
        loaded = isolated_identity(initial=True)
        current = client.query(f'deck {deck} get_effect_name 1','text')
        if current not in (PLUGIN, baseline['effect']):
            raise BridgeError(f'Analysis deck {deck} effect changed; cleanup will not overwrite it.')
        if current == PLUGIN:
            restore_effect(client, deck, expected_effect)
        if not effect_is_restored():
            raise BridgeError(f'Analysis deck {deck} effect cleanup was not confirmed.')
        loaded = isolated_identity()
        if loaded:
            descriptor['unloadRequested'] = True
            client.send(f'deck {deck} play ? nothing : deck {deck} unload')
        empty = owned_empty()
    if empty is None:
        raise BridgeError(f'Analysis deck {deck} unload was not confirmed; ownership was retained.')
    if descriptor['unloadRequested'] and as_bool(client.query(f'deck {deck} deck_has_error','bool')):
        raise BridgeError(f'Analysis deck {deck} still reports a load error after unload; ownership was retained.')
    if abs(empty[0]-baseline['volume']) < .00001 and empty[1] == baseline['pfl']:
        return
    descriptor['restoreRequested']=True
    cue = 'on' if baseline['pfl'] else 'off'
    client.send(f'deck {deck} play ? nothing : deck {deck} loaded ? nothing : '
                f'deck {deck} volume {baseline["volume"]*100:.6f}% & deck {deck} pfl {cue}')
    guard_deck(client,deck)
    if (as_bool(client.query(f'deck {deck} play','bool')) or as_bool(client.query(f'deck {deck} loaded','bool')) or
            not effect_is_restored() or abs(float(client.query(f'deck {deck} volume'))-baseline['volume'])>=.00001 or
            as_bool(client.query(f'deck {deck} pfl','bool'))!=baseline['pfl']):
        raise BridgeError(f'Analysis deck {deck} baseline restoration was not confirmed; ownership was retained.')

def allowed(script, mutation, deck=3):
    # The analysis facade must never address another deck, a master, or an
    # unscoped audio command. Catalog navigation is shared but carries no audio action.
    if deck not in (1,2,3,4) or re.search(rf'deck\s+(?!{deck}\b)\S+',script):return False
    if script.startswith(f'deck {deck} '):
        paused_seek = rf'deck {deck} play \? nothing : deck {deck} goto (?:100[.]000000000|[0-9]{{1,2}}[.][0-9]{{9}})%'
        if mutation and re.fullmatch(paused_seek,script):
            return True
        verbs=('get_', 'loaded','play','deck_has_error','effect_active','volume','pfl','pitch') if not mutation else (
            'master_tempo on','goto_first_beat','goto ','set_bpm ','effect_select 1 ',
            'effect_active 1 ','effect_button 1 ')
        return script[7:].startswith(verbs) and '&' not in script
    if not mutation:return script.startswith(('get_browsed_','file_count','get_decks','automix'))
    return script.startswith(('search "','browser_scroll ')) or script=="browser_window 'songs' & browser_scroll 'top'"

class MailboxClient:
    def __init__(self,job):
        self.job = job
        self.cue_budget = None

    @property
    def supports_local_first_beat(self):
        return self.job.supports_local_first_beat

    @contextmanager
    def optional_midtrack_cues(self):
        self.cue_budget = self.job.begin_midtrack_cues()
        try:
            yield self.cue_budget is not None
        finally:
            if self.cue_budget is not None:
                self.job.end_midtrack_cues(self.cue_budget)
            self.cue_budget = None

    def midtrack_cue_time_left(self):
        if self.cue_budget is None:
            return 0
        return max(0,self.job.guard_optional_cue(self.cue_budget)-time.monotonic())

    def query(self,script,kind=None):
        return self.job.request('query',script,kind,cue_budget=self.cue_budget)

    def send(self,script):
        return self.job.request('send',script,None,cue_budget=self.cue_budget)

class BackgroundAnalysis:
    def __init__(self,session,revision,tracks,cache=None,deck=3):
        if type(deck) is not int or deck not in (1,2,3,4):raise ValueError("Preparation needs a spare deck.")
        self.deck=deck
        self.session=session;self.revision=revision;self.tracks=copy.deepcopy(tracks)
        with session.lock:
            self.playlist_owner=session.active_playlist_id if session.has_running_playlist() else None
        self.cache=copy.deepcopy(cache or {});self.pending=queue.Queue(maxsize=1)
        self.cancelled=threading.Event();self.done=False;self.error=None;self.analysis_timed_out=False;self.result=[]
        self.catalog_miss=None
        self.analysis_miss=None
        self.end_marker_miss=None
        self.duration_miss=None
        self.exact_track_failure=None
        self.exact_preparation=None
        self.playlist_retry_baseline=None
        self.playlist_retry_preflight=None
        self.playlist_retry_cutoff=None
        self.require_fresh_decode=False
        self.fresh_decode_receipt=None
        self.verified_opening_decode=None
        self.opening_decode_reuse=None
        self.first_successor_cadence=None
        self.solo_opening_cadence=None
        self.reserve_midtrack_outros=False
        self.status='queued';self.message='Upcoming recordings waiting for background analysis.'
        self.thread=None;self.owned=False;self.loaded=None;self.baseline=None
        self.owner_id=uuid.uuid4().hex;self.requested_load=None;self.cleanup_state={}
        self.opening_read_failure = False
        self.supports_local_first_beat = False
        self.authorize=None
        self.load_dispatches=0
        self.started=time.monotonic();self.serviced=0;self.suspended=True;self.last_clock=time.monotonic();self.active_time=0
        self.clock_lock=threading.Lock()
        self.cue_runway_until = 0
        self.optional_cue_window = None
        self.browser_epoch=0
    def invalidate_catalog(self):
        # Foreground deck preparation owns catalog navigation during a handoff.
        # Re-select afterwards; never load whichever row it left selected.
        self.browser_epoch+=1
    def clock(self, *, suspended=None, seconds_available=None):
        with self.clock_lock:
            now=time.monotonic()
            if not self.suspended:self.active_time+=now-self.last_clock
            self.last_clock=now
            if suspended is not None:
                self.suspended=suspended
            if self.suspended:
                self.cue_runway_until = 0
            elif seconds_available is not None:
                self.cue_runway_until = now + seconds_available
            if self.optional_cue_window:
                budget, cutoff = self.optional_cue_window
                self.optional_cue_window = (budget, min(cutoff, self.cue_runway_until - 16))
            return self.active_time

    def begin_midtrack_cues(self):
        now = time.monotonic()
        with self.clock_lock:
            if self.cue_runway_until - now < 20:
                return None
            budget = object()
            self.optional_cue_window = (budget, now + 4)
            return budget

    def end_midtrack_cues(self, budget):
        with self.clock_lock:
            if self.optional_cue_window and self.optional_cue_window[0] is budget:
                self.optional_cue_window = None

    def guard_optional_cue(self, budget):
        with self.clock_lock:
            current, cutoff = self.optional_cue_window or (None, 0)
            if budget is not current or time.monotonic() >= cutoff:
                raise OptionalCueBudgetReached()
            return cutoff

    def check(self):
        if self.cancelled.is_set():raise AnalysisCancelled()
        if time.monotonic()-self.started>900:raise BridgeError('Background preparation exceeded its time limit; the active set was kept.')
        # Only the repeat Load has this short deadline. Once dispatched, the
        # ordinary guarded decoder and cue preparation own their usual budget.
        if self.playlist_retry_cutoff is not None and not self.load_dispatches and time.monotonic()>=self.playlist_retry_cutoff:
            raise BridgeError('The saved playlist stream retry ran out of preparation time. No repeat Load was sent.')
        if self.authorize:self.authorize()

    def send(self,client,script,*,before=None):
        def dispatch():
            if before:before()
            return client.send(script)
        if self.authorize is None:
            self.check()
            return dispatch()
        with self.session.lock:
            self.check()
            return dispatch()
    def wait(self,seconds):
        self.check()
        if self.cancelled.wait(seconds):raise AnalysisCancelled()
    def request(self,kind,script,argument,*,cue_budget=None):
        self.check()
        if cue_budget is not None and kind not in ('send','query'):
            raise BridgeError('Optional cue work may only read or seek its spare deck.')
        if kind not in ('load','isolate-loaded') and not allowed(script,kind=='send',self.deck):
            raise BridgeError('Analysis attempted an unsupported engine operation.')
        response=queue.Queue(maxsize=1)
        if cue_budget is None:
            self.pending.put((kind,script,argument,response))
        else:
            self.guard_optional_cue(cue_budget)
            self.pending.put_nowait((kind,script,argument,response,cue_budget))
        while True:
            self.check()
            if cue_budget is not None:
                self.guard_optional_cue(cue_budget)
            try:value=response.get(timeout=.1)
            except queue.Empty:continue
            if isinstance(value,Exception):raise value
            return value
    def acquire(self,client):
        guard_deck(client,self.deck)
        if as_bool(client.query(f'deck {self.deck} loaded','bool')) or as_bool(client.query(f'deck {self.deck} play','bool')):
            raise BridgeError(f'Deck {self.deck} is in use. Empty it to allow background analysis; A/B playback is unchanged.')
        previous=client.query(f'deck {self.deck} get_effect_name 1','text')
        if (not isinstance(previous,str) or not re.fullmatch(r'[A-Za-z0-9 _.\-]{0,80}',previous) or
                as_bool(client.query(f'deck {self.deck} effect_active 1','bool'))):
            raise BridgeError(f'Deck {self.deck} needs an inactive effect slot for background analysis.')
        self.baseline={'volume':float(client.query(f'deck {self.deck} volume')),'pfl':as_bool(client.query(f'deck {self.deck} pfl','bool')),'effect':previous}
        if expected := self.playlist_retry_baseline:
            if (abs(self.baseline['volume']-expected['volume'])>=.00001 or self.baseline['pfl']!=expected['pfl']
                    or self.baseline['effect']!=(expected['effect'] or PLUGIN)):
                raise BridgeError('The cleared playlist preparation deck controls changed. No repeat Load was sent.')
        def own():self.owned=True
        action = f'deck {self.deck} volume 0% & deck {self.deck} pfl off'
        exact_claim = self.exact_preparation is not None or self.playlist_retry_baseline is not None
        if exact_claim:
            _, claimed = dispatch_empty_spare(client,self.deck,action,
                                               dispatch=lambda script:self.send(client,script,before=own))
            if not claimed:
                self.owned=False
                raise AutomaticSpareOccupied('The automatic preparation deck became occupied before it was claimed.')
        else:
            self.send(client,f'deck {self.deck} play ? nothing : {action}',before=own)
        guard_isolation(client,self.deck)
        if previous=='':
            # A fresh VirtualDJ launch can leave spare slots empty. The host
            # does not restore an empty selection, so initialize only this
            # empty, owned slot with our inactive pass-through analyzer.
            action = f'deck {self.deck} effect_select 1 "{PLUGIN}"'
            if exact_claim:
                _, selected = dispatch_empty_spare(client,self.deck,action,
                                                    dispatch=lambda script:self.send(client,script))
                if not selected:
                    self.owned=False
                    raise AutomaticSpareOccupied('The automatic preparation deck became occupied before effect selection.')
            else:
                self.send(client,action)
            deadline=time.monotonic()+3
            while True:
                guard_isolation(client,self.deck)
                current=client.query(f'deck {self.deck} get_effect_name 1','text')
                if current==PLUGIN:break
                if current!='':raise BridgeError('The preparation effect slot changed during initialization.')
                if time.monotonic()>=deadline:raise BridgeError('The Hyphy Engine Analysis bridge is not available on the spare deck.')
                self.wait(.05)
            if as_bool(client.query(f'deck {self.deck} effect_active 1','bool')):
                raise BridgeError('The preparation effect activated unexpectedly.')
    def start(self,client):
        try:
            for track in self.tracks:self.session.availability.require_track(track)
            if not self.owned:self.acquire(client)
        except (BridgeError,ValueError,OSError) as exc:
            self.error=str(exc);self.done=True;return
        self.supports_local_first_beat = getattr(client,'supports_local_first_beat',False) is True
        self.thread=threading.Thread(target=self.run,daemon=True);self.thread.start()
    def guard_mutation(self, client):
        guard_isolation(client,self.deck)
        if self.loaded and identity(str(client.query(f'deck {self.deck} get_filepath','text')))!=self.loaded:
            raise BridgeError('Analysis recording changed outside the background worker.')

    def service_optional_cue(self, client, kind, script, arg, cue_budget):
        cutoff = self.guard_optional_cue(cue_budget)
        native_deadline = getattr(client, 'native_deadline', None)
        if not callable(native_deadline):
            raise OptionalCueBudgetReached()
        try:
            with native_deadline(cutoff):
                if kind == 'query':
                    return client.query(script,arg)
                try:
                    self.guard_mutation(client)
                except PlaybackReadTimeout as exc:
                    raise OptionalCueReadUnavailable() from exc
                return self.send(client,script)
        except BridgeDeadlineReached:
            raise OptionalCueBudgetReached() from None

    def read_owned_vocal_meter(self, client, position_ms, cue_budget):
        """Expose the probe to the sole native worker during an owned optional read."""
        read=getattr(client,'read_isolated_vocal_meter',None)
        if not callable(read):return None

        def authority():
            self.check()
            owner=self.session.background_job
            if (self.done or self.suspended or not self.owned or not is_digest(self.loaded)
                    or self.session.worker is not threading.current_thread()
                    or self.deck in (self.session.pair_decks or ())
                    or not (owner is self or self in getattr(owner,'jobs',()))):
                raise OptionalCueBudgetReached()
            return self.loaded,self.guard_optional_cue(cue_budget)

        try:
            with self.session.lock:
                selection,cutoff=authority()
            receipt=read(self.deck,expected_recording_id=recording_id('virtualdj',selection),
                         expected_position_ms=position_ms,cutoff=cutoff)
            with self.session.lock:
                return receipt if authority()[0]==selection else None
        except (AnalysisCancelled,OptionalCueBudgetReached,BridgeError,OSError):
            return None

    def step(self,client,seconds_available):
        self.clock(suspended=seconds_available<12,seconds_available=seconds_available)
        if self.suspended or self.done:return
        if not self.tracks:
            self.done=True;self.status='complete';self.message='Reusing already verified recordings.';return
        if not self.thread:self.start(client)
        if self.done:return
        # At most six serialized operations/60 ms per service call. A single
        # timeout may take the client's bounded .45s; twelve seconds is reserved.
        until=time.monotonic()+.06
        for _ in range(6):
            if time.monotonic()>until:break
            try:kind,script,arg,response,*cue_budget=self.pending.get(timeout=.001)
            except queue.Empty:break
            try:
                self.check()
                if kind=='send' and not cue_budget:
                    self.guard_mutation(client)
                if cue_budget:
                    value = self.service_optional_cue(client,kind,script,arg,cue_budget[0])
                elif kind=='isolate-loaded':
                    # VirtualDJ's automatic headphone cue can enable PFL when
                    # our streamed Load finishes. Clear it only at this exact
                    # owned-load boundary, never after later operator changes.
                    guard_deck(client,self.deck)
                    if (not self.owned or self.loaded!=arg or
                            identity(str(client.query(f'deck {self.deck} get_filepath','text')))!=arg or
                            as_bool(client.query(f'deck {self.deck} play','bool')) or
                            float(client.query(f'deck {self.deck} volume'))!=0):
                        raise BridgeError('The preparation deck changed while its recording loaded.')
                    if as_bool(client.query(f'deck {self.deck} pfl','bool')):
                        self.send(client,f'deck {self.deck} play ? nothing : deck {self.deck} pfl off')
                    guard_isolation(client,self.deck)
                    value=None
                elif kind=='load':
                    if arg['browserEpoch']!=self.browser_epoch:raise CatalogInterrupted('Catalog navigation yielded to the playing set.')
                    track=arg['track']
                    playlist_owner=arg.get('playlistOwner')
                    self.session.availability.require_track(track)
                    if playlist_owner is not None and self.playlist_retry_preflight is not None:
                        # The playback-pair check can take time. Recheck the
                        # spare itself after it and before the exact Load gate.
                        self.playlist_retry_preflight(client)
                    self.guard_mutation(client)
                    def latch():
                        self.check()
                        self.session.availability.require_track(track)
                        # Retain ownership even when the native send/readback
                        # is uncertain. The counter prohibits catalog retries
                        # from replaying a dispatched Load.
                        self.requested_load=track['engine']['selection_id']
                        self.loaded=None
                        self.load_dispatches+=1
                    loader = self.session.loader
                    dispatch = {'before_dispatch':latch}
                    if self.authorize is not None or playlist_owner is not None:
                        if getattr(loader,'supports_scoped_load',False) is not True:
                            raise BridgeError('The recording loader cannot guard a provisional timed Load.')
                        dispatch={'before_dispatch':None,'dispatch':lambda command: self.send(client,command,before=latch)}
                    if playlist_owner is not None:
                        def dispatch_prepared(command):
                            with self.session.lock:
                                self.session.playlist_load_handle(track,owner=playlist_owner)
                                if self.playlist_retry_preflight is None:
                                    return self.send(client,command,before=latch)
                                # Exact restoration has staged and verified its
                                # locator and paused target. The effect and
                                # remaining retry time still need a final check.
                                self.check()
                                cutoff = self.playlist_retry_cutoff
                                deadline = getattr(client,'native_deadline',None)
                                if cutoff is None or not callable(deadline):
                                    raise BridgeError('The saved playlist retry time could not be verified. No repeat Load was sent.')
                                with deadline(cutoff):
                                    expected = self.playlist_retry_baseline
                                    if (not expected or client.query(f'deck {self.deck} get_effect_name 1','text')!=(expected['effect'] or PLUGIN)
                                            or as_bool(client.query(f'deck {self.deck} effect_active 1','bool'))):
                                        raise BridgeError('The playlist preparation effect changed. No repeat Load was sent.')
                                    return self.send(client,command,before=latch)

                        dispatch={'before_dispatch':None,'dispatch':dispatch_prepared}
                    recording,target=arg.get('located') or (None,None)
                    if playlist_owner is not None and recording is None:
                        raise BridgeError('The saved playlist lost its exact Load handle.')
                    if recording is not None:
                        if playlist_owner is not None:
                            dispatch['atomic_target']=target
                        elif self.exact_preparation:
                            dispatch['require_empty'] = True
                        try:
                            loader.dispatch_restored(client,self.deck,recording,track['engine']['selection_id'],
                                                     arg['folderId'],target,**dispatch)
                        except AutomaticSpareOccupied:
                            self.owned=False
                            self.requested_load=None
                            raise
                        except ExactRestoreFolderChanged as error:
                            # Event diagnostics must preserve the native folder refusal.
                            with suppress(Exception):
                                self.record_restore_scope(arg, error)
                            raise
                    else:
                        if target is not None and loader.paused_target(client,self.deck)!=target:
                            raise BridgeError('The target recording or controls changed before browser load; no load was sent.')
                        loader.dispatch_selected(client,self.deck,track['engine']['selection_id'],arg['folderId'],**dispatch)
                    value=None
                else:value=client.query(script,arg) if kind=='query' else self.send(client,script)
                self.serviced+=1
            except Exception as exc:value=exc
            response.put(value)
    def record_restore_scope(self, request, error):
        """Record only the relationships between folder witnesses."""
        def matches(first, second):
            return first == second if first and second else None

        requested = request['folderId']
        recording = (request['track'].get('engine') or {}).get('folder_id')
        with self.session.lock:
            committed = (self.session.folder or {}).get('id')
            catalog = self.session.catalog_job
            navigating = bool(catalog and not catalog.done
                              and isinstance(getattr(catalog, 'service_navigation', None), tuple))
            self.session.event(str(error), 'analysis', deck=self.deck, restoreScope={
                'checkpoint': error.checkpoint,
                'requestedFolderMatchesSession': matches(requested, committed),
                'observedFolderMatchesSession': matches(error.observed_folder, committed),
                'recordingFolderMatchesRequest': matches(recording, requested),
                'knownRootNavigationPending': navigating,
                'emptyTargetRequired': self.exact_preparation is not None,
            })

    def load(self,helper,client,track,deck):
        self.session.availability.require_track(track)
        playlist_load=self.session.playlist_load_handle(track,owner=self.playlist_owner)
        for attempt in range(1 if self.exact_preparation or playlist_load else 3):
            epoch=self.browser_epoch
            dispatches=self.load_dispatches
            try:
                if playlist_load:
                    owner,handle=playlist_load
                    target=helper.loader.paused_target(client,deck)
                    if target['loaded'] and target['selectionId']!=self.loaded:
                        raise BridgeError('The paused playlist preparation deck changed. No Load was sent.')
                    located=(handle,target)
                elif self.exact_preparation:
                    try:
                        target=helper.loader.paused_target(client,deck,require_empty=True)
                    except AutomaticSpareOccupied:
                        self.owned=False
                        raise
                    located=(self.exact_preparation,target)
                else:
                    located=helper.locate_for_load(client,track,deck,prefer_restored=True)
                self.request('load','',{'track':track,'browserEpoch':epoch,'folderId':helper.folder['id'],
                                        'located':located, **({'playlistOwner':owner} if playlist_load else {})})
                break
            except BridgeError as exc:
                if (playlist_load or self.exact_preparation or isinstance(exc,LoadCleanupUnconfirmed) or self.load_dispatches!=dispatches
                        or epoch==self.browser_epoch or attempt==2):raise
                self.check()
        deadline=self.clock()+20
        sid = None
        identity_timeouts = 0
        while self.clock()<deadline:
            self.wait(.15)
            try:
                failed=as_bool(client.query(f'deck {self.deck} deck_has_error','bool'))
                loaded=as_bool(client.query(f'deck {self.deck} loaded','bool'))
            except (BridgeError,OSError):
                identity_timeouts = 0
                self.check();continue
            try:
                sid=identity(str(client.query(f'deck {self.deck} get_filepath','text'))) if loaded else None
            except PlaybackReadTimeout:
                identity_timeouts = identity_timeouts + 1 if loaded and not failed else 0
                self.check();continue
            except (BridgeError,OSError):
                # A streamed load can briefly occupy the host decoder. Retry
                # only its bounded readbacks, never the uncertain Load action.
                identity_timeouts = 0
                self.check();continue
            identity_timeouts = 0
            if failed:
                message = 'Stream could not be prepared on the analysis deck.'
                exact = track['engine']['selection_id']
                if self.owned and self.requested_load == exact and sid in (None, exact):
                    raise SpareStreamRejected(message)
                raise BridgeError(message)
            if sid==track['engine']['selection_id']:
                self.loaded=sid
                self.request('isolate-loaded','',sid)
                return
        if sid is not None:
            raise BridgeError('VirtualDJ loaded a different recording identity on the muted analysis deck. '
                              'No repeat load or handoff was sent.')
        if identity_timeouts >= 2 and self.owned and self.requested_load==track['engine']['selection_id']:
            raise SpareLoadIdentityUnconfirmed(
                f'Preparation deck {self.deck} reported a load, but the exact recording did not respond.'
            )
        raise BridgeError('Background stream load was not confirmed; no repeat load was sent.')
    def reuse_opening_decode(self, helper, client, track, evidence):
        reuse = self.opening_decode_reuse
        self.opening_decode_reuse = None
        if (reuse is None or self.loaded!=reuse.proof.selection_id or not reuse.proof.matches(evidence)
                or not reuse.authorized(self.session,self.revision,track)):
            return False
        try:
            guard_isolation(client,self.deck)
            duration = finite_number(helper.read(client,'duration_ms',self.deck),1,MAX_SCAN_SECONDS*1000)
            if duration is None or abs(duration/1000-reuse.proof.duration)>DECODE_DURATION_TOLERANCE:
                return False
            if helper.catalog.folder(client).get('id')!=reuse.folder_id:
                return False
            matches = helper.matches_recording(client,track,self.deck)
        except PlaybackReadTimeout:
            return False
        if not matches:
            raise BridgeError('The exact recording changed before the verified decode could be reused.')
        with self.session.lock:
            self.check()
            if not reuse.authorized(self.session,self.revision,track):
                return False
            self.session.event('Reusing the verified first-successor decode. Checking this deck’s cues now.',
                               'analysis',stage='first-successor-decode-reused',trackId=track['id'],
                               deck=self.deck,sourceDeck=reuse.deck,decodePasses=reuse.proof.passes)
            return True

    def run(self):
        from hyphy_engine.vdj_session import DJSession, RecordingLookupIncomplete, RecordingUnavailable
        from hyphy_engine.cue_planner import LimitedAudio
        helper=DJSession(threading.Lock(),crate=getattr(self.session,'crate',None),
                         catalog=self.session.catalog, loader=self.session.loader,
                         availability=self.session.availability);s=self.session.snapshot()
        helper.state.update(candidates=copy.deepcopy(s['candidates']),maxTempoShift=s.get('maxTempoShift',8))
        helper.positions=copy.deepcopy(self.session.positions);helper.folder=copy.deepcopy(self.session.folder)
        helper.check=self.check;helper.sleep=self.wait
        helper.load=lambda client,track,deck:self.load(helper,client,track,deck)
        client=MailboxClient(self)
        pending = s.get('queuedUpdate') or {}
        recheck = pending.get('metadataRecheckId') if pending.get('id')==self.revision else None
        try:
            for track in self.tracks:
                self.session.availability.require_track(track)
                self.check();self.status='analyzing';self.message='Analyzing upcoming track · '+track['title']
                cached=self.cache.get(track['id'])
                timed = bool(s.get('entryCadence'))
                from hyphy_engine import cue_planner
                if (not self.require_fresh_decode and self.solo_opening_cadence is None
                        and cue_planner.cached_cue_preparation(cached,s['secondsPerTrack'],timed)):
                    try:
                        rows = cue_planner.measured_rows(cached)
                        self.result.append(cue_planner.with_band_evidence(cached,rows))
                        continue
                    except (ValueError,OSError):pass
                checked=helper.analyze_deck(client,track,self.deck,clock=self.clock)
                evidence=track_analysis([checked])['tracks'][0]
                receipt=None
                waveform_ready = timed or bool(evidence.get('energyMap')) and verified_waveform(
                    track['engine']['selection_id'],evidence['duration'],evidence['energyMap']['reportDigest'])
                reused = self.require_fresh_decode and self.reuse_opening_decode(helper,client,checked,evidence)
                if not reused and (self.require_fresh_decode or not evidence.get('energyMap') or not waveform_ready):
                    # Prioritize playable cue evidence over the separate display
                    # waveform pass when preparing against a handoff deadline.
                    receipt=scan_track(client,checked,sound_end_marker(evidence),check=self.check,wait=self.wait,clock=self.clock,
                                       timeout=120,deck=self.deck,isolated=True)
                    evidence=track_analysis([checked],require_duration_match=True)['tracks'][0]
                    if (self.require_fresh_decode
                            and (evidence.get('energyMap') or {}).get('reportDigest') != receipt['reportDigest']):
                        raise AudioAnalysisTimeout('The fresh decoder scan could not be verified for this recording.')
                    if (self.first_successor_cadence is not None and self.require_fresh_decode
                            and (proof := VerifiedOpeningDecode.from_scan(self.loaded,receipt,evidence)) is not None):
                        with self.session.lock:
                            self.check()
                            self.verified_opening_decode = proof
                            self.session.event('The first successor’s muted decode is verified.', 'analysis',
                                               stage='first-successor-decode-verified',trackId=track['id'],
                                               deck=self.deck,decodePasses=proof.passes)
                    if not timed and not (self.require_fresh_decode and recheck==track['id']):
                        self.message='Preparing waveform · '+track['title']
                        scan_waveform(client,checked,evidence,check=self.check,wait=self.wait,clock=self.clock,timeout=120,deck=self.deck,isolated=True)
                if (readback := checked.get('firstBeatReadback')):
                    evidence['firstBeatReadback'] = copy.deepcopy(readback)
                self.message='Verifying mix cues · '+track['title']
                timed_option = {'timed': True} if timed else {}
                if self.first_successor_cadence is not None:
                    timed_option['first_successor_cadence'] = self.first_successor_cadence
                if self.solo_opening_cadence is not None:
                    timed_option['solo_opening_cadence'] = self.solo_opening_cadence
                midtrack = (self.reserve_midtrack_outros and timed and evidence.get('variableTempo') is True
                            and self.first_successor_cadence is None and self.solo_opening_cadence is None)
                if midtrack:
                    timed_option['reserve_midtrack_outros'] = True
                if self.playlist_owner and self.authorize is not None and pending.get('id')==self.revision:
                    from hyphy_engine.playlists import cadence_for_preparation

                    if timing:=cadence_for_preparation(s,pending,checked,self.playlist_owner):
                        timed_option['playlist_cadence'] = timing
                cues=helper.measure_cues(client,checked,evidence,checked['bpm'],s['secondsPerTrack'],
                                          deck=self.deck,isolated=True,**timed_option)
                playlist_exit = None
                if cues and cues[-1].get('playlistCadence'):
                    exit_cue = cues.pop()
                    playlist_exit = {**exit_cue.pop('playlistCadence'),'cue':exit_cue}
                evidence['cueCandidates']=cues
                evidence['preparationSeconds']=s['secondsPerTrack']
                if timed:
                    evidence['timedPreparation'] = True
                    if (not cue_planner.padded_cue_duration(evidence['duration'],evidence.get('energyMap'))
                            or all(cue.get('seekCalibration') for cue in evidence['cueCandidates'])):
                        evidence['cueSeekVersion'] = cue_planner.CUE_SEEK_VERSION
                if self.require_fresh_decode:
                    self.check()
                    self.fresh_decode_receipt=receipt
                if self.first_successor_cadence is not None:
                    evidence['cuePreparationScope']=cue_planner.FIRST_SUCCESSOR_CUE_SCOPE
                elif self.solo_opening_cadence is not None:
                    evidence['cuePreparationScope']=cue_planner.SOLO_OPENING_CUE_SCOPE
                else:
                    self.cache[track['id']]=copy.deepcopy(evidence)
                if playlist_exit:
                    evidence['playlistCadenceExit']=playlist_exit
                self.result.append(evidence)
                self.session.availability.verified(track['id'])
            self.status='complete';self.message='Upcoming recordings analyzed; validating their handoffs.'
        except AnalysisCancelled:
            self.status='cancelled';self.message='Background preparation paused; verified measurements were kept.'
        except (RecordingUnavailable,LimitedAudio) as exc:
            code='recording-unavailable' if isinstance(exc,RecordingUnavailable) else 'limited-decoded-audio'
            if isinstance(exc,RecordingUnavailable):self.catalog_miss=track['id']
            if not recheck:
                self.session.availability.record(track['id'],code,str(exc))
                if isinstance(exc,RecordingUnavailable) or (self.owned and
                        self.loaded==track['engine']['selection_id']):
                    self.exact_track_failure=(track['id'],code)
            elif (isinstance(exc,LimitedAudio) and recheck==track['id'] and self.owned
                    and self.loaded==track['engine']['selection_id']):
                self.analysis_miss=recheck
            self.status='blocked';self.error=str(exc);self.message=str(exc)
        except Exception as exc:
            self.opening_read_failure = (isinstance(exc, SpareLoadIdentityUnconfirmed)
                or (isinstance(exc, PausedMetadataReadTimeout) and self.owned
                    and self.loaded == track['engine']['selection_id']))
            if isinstance(exc,RecordingLookupIncomplete):
                self.catalog_miss=track['id']
                if not self.load_dispatches:
                    self.exact_track_failure=(track['id'],'recording-lookup-incomplete')
            if isinstance(exc,SpareStreamRejected):
                self.exact_track_failure=(track['id'],'native-stream-rejected')
            self.analysis_timed_out=isinstance(exc,AudioAnalysisTimeout)
            exact_analysis_failed = (isinstance(exc,(NativeAnalysisUnsettled,AudioAnalysisTimeout))
                                     and self.owned and self.loaded==track['engine']['selection_id'])
            if isinstance(exc,SpareStreamRejected) or exact_analysis_failed:
                self.analysis_miss=track['id']
            if (isinstance(exc, DecodedDurationMismatch) and self.owned
                    and exc.recording_id == self.loaded == track['engine']['selection_id']):
                self.duration_miss=track['id']
                self.exact_track_failure=(track['id'],'decoded-duration-mismatch')
            if isinstance(exc, AudioEndMarkerMissing) and self.owned and self.loaded==track['engine']['selection_id']:
                self.end_marker_miss=track['id']
            self.status='blocked';self.error=str(exc);self.message=str(exc)
        finally:self.done=True
    def close(self,client):
        self.cancelled.set()
        if self.thread:self.thread.join(.3)
        if not self.owned:return
        if self.cleanup_state.get('error'):
            raise BridgeError(self.cleanup_state['error'])  # Only explicit Stop retries retained cleanup.
        descriptor=self.cleanup_descriptors()[0]
        try:
            cleanup_analysis_deck(client,descriptor)
        except (BridgeError,OSError,ValueError) as exc:
            descriptor['error']=str(exc)[:300]
            if self.opening_read_failure and isinstance(exc, SpareLoadIdentityUnconfirmed):
                descriptor['identityUnconfirmed'] = True
            raise
        else:self.owned=False
        finally:self.cleanup_state=descriptor
    def cleanup_descriptors(self):
        if not self.owned:return []
        return [{'version':1,'ownerId':self.owner_id,'deck':self.deck,
                 'selectionId':self.loaded or self.requested_load,'baseline':copy.deepcopy(self.baseline),
                 'loadPending':self.cleanup_state.get('loadPending',self.loaded is None and self.requested_load is not None),
                 'unloadRequested':self.cleanup_state.get('unloadRequested',False),
                 'restoreRequested':self.cleanup_state.get('restoreRequested',False),
                 'error':self.cleanup_state.get('error',''),
                 **({'identityChanged': True} if self.cleanup_state.get('identityChanged') else {}),
                 **({'identityUnconfirmed': True} if self.cleanup_state.get('identityUnconfirmed') else {}),
                 **({'isolatedPendingLoad': True} if self.cleanup_state.get('isolatedPendingLoad') else {}),
                 **({'fourDeck':True} if self.deck in (1,2) else {})}]
    def snapshot(self):
        return {'revision':self.revision,'status':self.status,'message':self.message,
                'completed':len(self.result),'total':len(self.tracks),'deck':self.deck,'operations':self.serviced,
                'suspendedForMix':self.suspended,'audioSaved':False}
