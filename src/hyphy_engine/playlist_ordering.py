"""Choose one bounded, tempo-feasible order from verified playlist recordings."""

from bisect import bisect_left
from itertools import pairwise
from random import Random

from hyphy_engine import cue_planner, tempo_planner
from hyphy_engine.audio_analysis import exceeds_scan_duration
from hyphy_engine.playlists import PLAYLIST_MAX_TEMPO_SHIFT
from hyphy_engine.queue_planning import transition_cost


def smart_order(tracks, *, seconds, timed, cache, seed, check):
    for position, track in enumerate(tracks, 1):
        if exceeds_scan_duration(track):
            raise ValueError(f'Playlist recording {position} is too long for measured preparation.')

    random = Random(seed)
    cues = {}
    for track in tracks:
        track_id = track['id']
        cached = cache.get(track_id)
        if cue_planner.cached_cue_preparation(cached, seconds, timed):
            cue = next((row for row in cached['cueCandidates'] if row.get('replayVerified') is True
                        and row.get('exitReplayVerified') is True), None)
            if cue:
                cues[track_id] = cue

    sorted_tracks = list(tracks)
    random.shuffle(sorted_tracks)
    sorted_tracks.sort(key=lambda track:track['bpm'])

    def fits_opening(bpm):
        low,high = tempo_planner.native_recording_tempo_window(bpm,PLAYLIST_MAX_TEMPO_SHIFT)
        return low<=sorted_tracks[0]['bpm'] and sorted_tracks[-1]['bpm']<=high

    # Measured opening playback freezes the first deck at native tempo. Each
    # one-record append freezes the prepared prefix and leaves the new tail at
    # that tempo. An unconstrained full-list estimate would invent ramps that
    # the rolling worker can never introduce.
    openers = [index for index,track in enumerate(sorted_tracks) if fits_opening(track['bpm'])]

    def walk(start):
        remaining = list(range(len(sorted_tracks)))
        remaining.remove(start)
        route = [start]
        while remaining:
            previous = route[-1]
            near = bisect_left(remaining, previous)
            shortlist = remaining[max(0, near-4):near+4]
            following = min(shortlist, key=lambda index:
                            transition_cost(sorted_tracks[previous],sorted_tracks[index],cues)+random.random()*.35)
            route.append(following)
            remaining.remove(following)
        return [sorted_tracks[index] for index in route]

    routes = [sorted_tracks, list(reversed(sorted_tracks))]
    if len(tracks)>2:
        # If every greedy walk reconstructs the saved route, keep its feasible
        # opener and try a minimal change at the tail.
        routes.append([*tracks[:-2],tracks[-1],tracks[-2]])
    if openers:
        last = len(openers)-1
        for start in sorted({0,last//4,last//2,3*last//4,last}):
            check()
            routes.append(walk(openers[start]))

    saved = tuple(track['id'] for track in tracks)
    seen = {saved}
    best = None
    for route in routes:
        check()
        ids = tuple(track['id'] for track in route)
        if ids in seen or not fits_opening(route[0]['bpm']):
            continue
        seen.add(ids)
        opening_bpm=route[0]['bpm']
        targets=[{'trackId':track['id'],'bpm':opening_bpm} for track in route]
        try:
            tempo_planner.estimate(route,seconds,limit=PLAYLIST_MAX_TEMPO_SHIFT,targets=targets)
        except ValueError:
            continue
        score = sum(transition_cost(a,b,cues) for a,b in pairwise(route))
        if best is None or score<best[0]:
            best = score, route

    if best is None:
        raise ValueError('Smart Shuffle could not find a different order whose opening tempo fits the whole playlist. '
                         'Try saved order or a narrower range of tempos.')
    return tuple(best[1])
