"""A saved playlist supplies recordings in order to the measured playback worker."""
from __future__ import annotations

from dataclasses import dataclass, replace
import copy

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
