"""A saved playlist supplies recordings in order to the measured playback worker."""
from __future__ import annotations

from dataclasses import dataclass, replace
import copy
import math

from hyphy_engine import tempo_planner
from hyphy_engine.dj_bridge import BridgeError


MAX_PLAYLIST_RECORDINGS = 500
PLAYLIST_MAX_TEMPO_SHIFT = 8
PLAYLIST_ORDER_MODES = ('saved','smart-shuffle')


def playlist_context(state):
    return {
        'sessionId':state['id'], 'startedAt':state.get('startedAt'),
        'planId':(state.get('executionPlan') or {}).get('id'), 'queueTotal':len(state['order']),
    }


def loaded_scope(state):
    return (state['id'],state['phase'],state.get('startedAt'),state.get('endedAt'),
            (state.get('executionPlan') or {}).get('id'),
            (state.get('copilot') or {}).get('selectionEpoch'),
            tuple(track['id'] for track in state['order']))


def check_path(path):
    if (not isinstance(path,str) or not 1<=len(path)<=512 or path.strip()!=path
            or any(ord(char)<32 or ord(char)==127 for char in path)):
        raise ValueError('Enter one exact saved playlist path.')
    return path


def cadence_for_preparation(snapshot, pending, track, playlist_id):
    """A future fixed-playlist arrival may inherit only the proven flat tempo."""
    from hyphy_engine.cue_planner import cadence_interval

    order = snapshot['order']
    index = len(order)
    plan = snapshot.get('executionPlan') or {}
    rows = plan.get('tempoSchedule') or ()
    cadence = snapshot.get('entryCadence')
    if (not playlist_id or not snapshot.get('playlistOwnsQueue') or not snapshot['active']
            or (snapshot.get('playlist') or {}).get('id') != playlist_id
            or pending.get('playlistId') != playlist_id or pending.get('playlistDeparture')
            or [row['id'] for row in pending['tracks']] != [row['id'] for row in order]+[track['id']]
            or not plan.get('applied') or not index or len(rows) != index
            or rows[-1]['trackId'] != order[-1]['id'] or rows[-1]['durationBeats']
            or rows[-1]['fromBpm'] != rows[-1]['toBpm'] or not cadence):
        return None
    interval = cadence_interval(cadence,index,snapshot.get('entryCadenceAnchor',0))
    if interval != 60:
        return None
    row = rows[-1]
    bpm = row['toBpm']
    limit = row['maxPitchPercent']/100
    if not track['bpm']*(1-limit) <= bpm <= track['bpm']*(1+limit):
        return None
    timing = {'playlistId':playlist_id,'index':index,'interval':interval,'bpm':bpm,
              'cadenceRevision':snapshot.get('entryCadenceRevision')}
    selections = plan.get('selections') or ()
    transitions = plan.get('transitions') or ()
    if (track['bpm'] < bpm and index>=2 and len(selections)==index and len(transitions)==index-1
            and all(cue.get('replayVerified') is True and cue.get('trackId')==row['id']
                    for cue,row in zip(selections[-2:],order[-2:]))
            and rows[-2]['trackId']==order[-2]['id'] and rows[-2]['toBpm']==bpm):
        # An exact tail arrival can be recompiled after preparation. Preview
        # only a feasible earlier bar, using two already measured arrivals.
        # The preview grants no authority to modify the compiled tempo.
        timing['routePreview'] = {'tracks':[*order[-2:],track], 'cues':selections[-2:],
                                  'transitions':transitions[-1:], 'prefix':rows[-2]}
    return timing


def preview_arrival_bpm(timing, arrival):
    """Reuse the scheduler to project, but never adopt, a different tail finish."""
    preview = timing.get('routePreview')
    if not preview:
        return None
    prefix = preview['prefix']
    try:
        rows = tempo_planner.schedule(preview['tracks'],[*preview['cues'],arrival],
            [*preview['transitions'],{'fadeBeats':16}],opening=prefix['fromBpm'],
            limit=prefix['maxPitchPercent'],frozen=[prefix])
    except ValueError:
        return None
    bpm = rows[-1]['fromBpm']
    return bpm if bpm < timing['bpm'] else None


def usable_departure_exit(recording_id, candidate, selection, blend, goal):
    # VirtualDJ binds raw cues to their parent report; a raw cue has no trackId.
    if (not recording_id or recording_id!=selection.get('trackId') or not isinstance(candidate,dict)
            or candidate.get('trackId',recording_id)!=recording_id or candidate.get('replayVerified') is not True
            or not isinstance(candidate.get('id'),str) or not candidate['id']):
        return False
    exit_beat,exit_seconds,end_beat,end_seconds,capacity = (candidate.get(field) for field in
        ('exitBeat','exitSeconds','endBeat','endSeconds','maxBlendBeats'))
    entry_seconds = selection.get('entrySeconds')
    if (not all(type(value) in (int,float) and math.isfinite(value) for value in
                (exit_beat,exit_seconds,end_beat,end_seconds,capacity,entry_seconds,goal,blend))
            or exit_beat<goal or not entry_seconds<exit_seconds<end_seconds
            or min(capacity,end_beat-exit_beat+1e-4)<blend):
        return False
    return (candidate['id']==selection['id'] or
            (candidate.get('exitReplayVerified') is True and not candidate.get('bassMatchFromTrackId')))


def fit_terminal_departure(snapshot, successor, fade_beats):
    """Keep the exact terminal arrival and fit only the closest legal solo departure."""
    plan = snapshot['executionPlan']
    row = plan['tempoSchedule'][-1]
    tail = snapshot['order'][-1]
    cue = plan['selections'][-1]
    base = row['fromBpm']
    ratio = row['maxPitchPercent']/100
    native = tempo_planner.finite(successor.get('bpm'),40,300)
    if native*(1-ratio)-1e-6<=base<=native*(1+ratio)+1e-6:
        return row,None
    low = max(tail['bpm']*(1-ratio),native*(1-ratio))
    high = min(tail['bpm']*(1+ratio),native*(1+ratio))
    if high-low<2e-6:
        raise ValueError('These exact recordings have no common tempo within the pitch limit.')
    # The native pitch guard compares the ratio strictly. Keep the target
    # inward from either limit rather than rounding to exactly ±8 percent.
    margin = min(.001,(high-low)/2)
    if base>high:
        target = math.floor(min(high-margin,base-.021)*1e6)/1e6
    else:
        target = math.ceil(max(low+margin,base+.021)*1e6)/1e6
    if not low-1e-6<=target<=high+1e-6 or abs(target-base)>tempo_planner.MAX_CHANGE:
        raise ValueError('The required playlist tempo change exceeds the bounded solo ramp.')
    beats = tempo_planner.required_ramp_beats(target-base)
    goal = cue['entryBeat']+row['startOffsetBeats']+beats+row['settleBeats']
    source = next((track for track in (snapshot['analysis'].get('tracks') or ())
                   if isinstance(track,dict) and track.get('id')==tail['id']),{})
    candidates = source.get('cueCandidates') or ()
    primary = next((candidate for candidate in candidates
                    if isinstance(candidate,dict) and candidate.get('id')==cue['id']),None)
    if usable_departure_exit(source.get('id'),primary,cue,fade_beats,goal):
        later = None
    else:
        later = min((c for c in candidates if snapshot.get('entryCadence')
                     and usable_departure_exit(source.get('id'),c,cue,fade_beats,goal)),key=lambda c:c['exitBeat'],default=None)
        if later is None:
            raise ValueError('No verified playlist exit has room for the full solo tempo ramp and blend.')
    return {**row,'toBpm':target,'durationBeats':beats,
            'reason':'Bring the exact next playlist recording into range during this track’s solo passage.'}, (
                later['id'] if later is not None else None)


@dataclass(frozen=True)
class FixedPlaylist:
    id: str
    name: str
    folder: dict
    tracks: tuple
    ids: tuple
    session_id: str
    loaded_scope: tuple
    order_mode: str = 'saved'
    timing: tuple | None = None

    # Playlist rows are already exact native records. There are no related
    # tracks, Curator recommendations, or public-reference lookups to archive.
    feedback_scope = None
    verified_references = {}

    @classmethod
    def create(cls, *, playlist_id, folder, records, session_id, loaded_scope):
        if not isinstance(records,(tuple,list)) or not 2<=len(records)<=MAX_PLAYLIST_RECORDINGS:
            raise ValueError(f'A measured playlist needs 2–{MAX_PLAYLIST_RECORDINGS} visible recordings.')
        if (not isinstance(folder,dict) or not isinstance(folder.get('id'),str)
                or not isinstance(folder.get('name'),str) or not folder['name'].strip()):
            raise ValueError('The playlist folder could not be verified.')
        tracks = tuple(copy.deepcopy(records))
        ids = tuple(track['id'] for track in tracks)
        seen = set()
        for position, track in enumerate(tracks,1):
            if track['id'] in seen:
                raise ValueError(f'Playlist recording {position} repeats an exact recording. Its sequence was kept.')
            seen.add(track['id'])
            bpm = track.get('bpm')
            if type(bpm) not in (float,int) or not 40<=bpm<=300:
                raise ValueError(f'Playlist recording {position} has no supported BPM. Its sequence was kept.')
        return cls(playlist_id,folder['name'],copy.deepcopy(folder),tracks,ids,session_id,loaded_scope)

    def shuffled(self, tracks, timing):
        ids=tuple(track['id'] for track in tracks)
        if len(ids)!=len(self.ids) or set(ids)!=set(self.ids):
            raise ValueError('Smart Shuffle did not preserve every playlist recording.')
        return replace(self,tracks=tracks,ids=ids,order_mode='smart-shuffle',timing=timing)

    def status(self, phase='ready', *, position=0, message=''):
        return {'id':self.id, 'name':self.name, 'count':len(self.tracks),
                'status':phase, 'position':position, 'message':message,'orderMode':self.order_mode}

    def owns(self, state):
        return state['id']==self.session_id and (state.get('playlist') or {}).get('id')==self.id

    def order_matches(self, tracks):
        return tuple(track['id'] for track in tracks)==self.ids[:len(tracks)]

    def tick(self, session, slack, **options):
        with session.lock:
            state = session.state
            if (not self.owns(state) or not state['active'] or state['phase']!='playing'
                    or state.get('resumeBlocked') or session.cancel.is_set() or state['copilot']['held']
                    or state['playlist']['status']=='error'
                    or state['copilot']['mode']=='off'
                    or (state['copilot'].get('command') or {}).get('status')=='pending'):
                return
            order = state['order']
            end = len(order)
            if not self.order_matches(order):
                raise BridgeError('The active queue changed. The saved playlist was held.')
            if end==len(self.tracks):
                session.update(rollingQueue=None)
                return
            pending = state.get('queuedUpdate')
            if pending:
                if pending['status']=='blocked':
                    self.hold(session,end,pending.get('error') or 'The measured cue could not be confirmed.')
                elif pending.get('playlistDeparture') and not session.queue_revision_authorized(pending):
                    self.hold(session,end,'The playlist departure lost its future playback window. Its tempo was kept.')
                return
            if slack<12 or end-state['index']>3:
                return
            next_track = self.tracks[end]
            session.add_playlist_candidates([next_track])
            try:
                session.revise_queue(list(self.ids[:end+1]),reason='Prepare the next recording in the saved playlist.',
                                     preserve_prefix=end,source='operator',_playlist=self)
            except (BridgeError,OSError,ValueError) as exc:
                # Preserve the current measured pair. At the next unverified
                # boundary the existing playback guard yields with music playing.
                self.hold(session,end,str(exc))
                return
            session.update(rollingQueue={'status':'preparing'})

    def hold(self, session, index, detail):
        message = f'Playlist recording {index+1} could not be prepared in order. {detail}'
        session.update(playlist=self.status('error',position=max(0,session.state['index']+1),message=message),
                       rollingQueue={'status':'held','reason':'playlist-preparation'})
        session.event(message,'playlist')
