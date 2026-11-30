"""Bind an explicit genre direction to the currently prepared ordinary run."""

from hyphy_engine import dj_settings
from hyphy_engine.dj_discovery import normalized

INSTRUCTIONS = """
genreRedirect is available for the current operatorRequest only. Return its requestId and a single specific
catalog genre when the operator explicitly asks to steer this playing set there now, such as moving into
soulful house after the prepared handoff. Let the Engine find, verify, and place the recording. For questions,
preferences, future or conditional requests, and multi-stage sets, return null. If using genreRedirect leave
all other actions null or empty. Do not claim that the destination has been played or queued.
"""

NON_GENRES = frozenset(('dance', 'electronic', 'dance electronic', 'music', 'unknown', 'other', 'various'))
CATALOG_RESERVE_SECONDS = 18


def style(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 48:
        return ''
    label = normalized(value)
    if (not label or len(label.split()) > 5 or label in NON_GENRES
            or not any(char.isalpha() for char in label)):
        return ''
    return label


def parse(value):
    if value is None:
        return None
    if (not isinstance(value, dict) or set(value) != {'requestId', 'genre'}
            or not isinstance(value['requestId'], str) or not 1 <= len(value['requestId']) <= 100
            or not style(value['genre'])):
        raise ValueError('A genre change needs one approved request and one specific destination genre.')
    return {'requestId': value['requestId'], 'genre': style(value['genre'])}


def context(state, *, index=None, folder=None, allow_mixing=False, allow_solo=False):
    control = state.get('copilot') or {}
    command = control.get('command') or {}
    phases = ('playing', 'mixing') if allow_mixing else ('playing',)
    if (not state.get('active') or state.get('phase') not in phases or state.get('entryCadence')
            or state.get('mixStyle') != 'phrase' or not state.get('startedAt') or not state.get('rollingQueue')
            or not (state.get('executionPlan') or {}).get('applied') or state.get('resumeBlocked')
            or dj_settings.lead(state) != 'all' or control.get('held') or command.get('status') == 'pending'
            or not (state.get('setlist') or {}).get('allowReorder', True)):
        return None
    index = state.get('index', -1) if index is None else index
    pair = (state.get('order') or ())[index:index+2]
    folder = folder if folder is not None else state.get('catalogFolder')
    if index < 0 or len(pair) < (1 if allow_solo else 2) or not (folder or {}).get('id'):
        return None
    return {'sessionId': state.get('id'), 'startedAt': state['startedAt'], 'index': index,
            'trackIds': [row['id'] for row in pair], 'folderId': folder['id'],
            'selectionEpoch': dj_settings.selection_epoch(state), 'commandId': command.get('id')}


def active(state):
    receipt = state.get('genreRedirect') or {}
    expected = receipt.get('context')
    if (receipt.get('status') not in ('pending', 'queued') or not expected
            or context(state, index=expected['index']) != expected
            or state['index'] < expected['index']
            or (receipt['status'] == 'pending' and state['index'] > expected['index'] + 1)
            or state.get('agentDirection') != f"Move to {receipt['genre']}"):
        return None
    return receipt


def draft_authorized(stamp, state, folder):
    """Keep a staged recording bound to its approved direction and measured pair."""
    receipt = state.get('genreRedirect') or {}
    expected = stamp['context']
    approved = receipt.get('context')
    return bool(approved
        and receipt.get('status') == 'preparing'
        and all(receipt.get(key) == stamp[key] for key in ('requestId', 'genre', 'trackId'))
        and state.get('agentDirection') == f"Move to {stamp['genre']}"
        and 0 <= state['index'] - expected['index'] <= 1
        and context(state, index=expected['index'], folder=folder, allow_mixing=True) == expected
        and context(state, index=approved['index'], folder=folder, allow_mixing=True) == approved)


def crate_only(state):
    """The accepted discovery preference survives fallback for this run."""
    receipt = state.get('genreRedirect') or {}
    approved = receipt.get('context') or {}
    return (state.get('active') is True and receipt.get('canDiscover') is False
            and (state.get('id'), state.get('startedAt')) == (approved.get('sessionId'), approved.get('startedAt')))
