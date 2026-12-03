"""Choose one bounded, tempo-feasible order from verified playlist recordings."""

from bisect import bisect_left
from itertools import pairwise
from random import Random

from hyphy_engine import cue_planner, tempo_planner
from hyphy_engine.audio_analysis import exceeds_scan_duration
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

    # Preserve a reliable route through tempo changes while exploring nearby
    # alternatives. The work remains bounded even for a 500-record playlist.
    sorted_tracks = list(tracks)
    random.shuffle(sorted_tracks)
    sorted_tracks.sort(key=lambda track:track['bpm'])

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

    last = len(tracks)-1
    routes = [sorted_tracks, list(reversed(sorted_tracks))]
    for start in sorted({0,last//4,last//2,3*last//4,last}):
        check()
        routes.append(walk(start))

    saved = tuple(track['id'] for track in tracks)
    seen = {saved}
    best = None
    for route in routes:
        check()
        ids = tuple(track['id'] for track in route)
        if ids in seen:
            continue
        seen.add(ids)
        try:
            tempo_planner.estimate(route, seconds)
        except ValueError:
            continue
        score = sum(transition_cost(a,b,cues) for a,b in pairwise(route))
        if best is None or score<best[0]:
            best = score, route

    if best is None:
        raise ValueError('Smart Shuffle could not find a different order that fits the whole playlist. '
                         'Try saved order or different mix timing.')
    return tuple(best[1])
