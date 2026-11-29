"""Run and catalog boundaries for playback feedback."""


def playback_feedback_scope(state):
    folder = (state.get('catalogFolder') or {}).get('id')
    return state.get('id'), state.get('startedAt'), folder, state.get('agentDirection')


def queue_route_scope(state, order):
    """Bind staging feedback to the exact committed native route and tempo."""
    plan = state.get('executionPlan') or {}
    return (*playback_feedback_scope(state), state.get('index'), state.get('mixStyle'),
            state.get('secondsPerTrack'), state.get('maxTempoShift'), state.get('quickTargetBpm'),
            tuple(state.get('entryCadence') or ()), plan.get('id'), plan.get('targetBpm'),
            (state.get('queuedUpdate') or {}).get('id'),
            (state.get('lastQueueApplication') or {}).get('queueRevision'),
            (state.get('lastQueueRepair') or {}).get('id'),
            (state.get('copilot') or {}).get('selectionEpoch'),
            tuple((row['id'], row.get('bpm'), row.get('camelot')) for row in order))
