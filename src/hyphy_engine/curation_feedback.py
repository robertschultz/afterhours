"""Run and catalog boundaries for playback feedback."""


def playback_feedback_scope(state):
    folder = (state.get('catalogFolder') or {}).get('id')
    return state.get('id'), state.get('startedAt'), folder, state.get('agentDirection')
