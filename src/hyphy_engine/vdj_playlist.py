"""Read an exact saved VirtualDJ playlist without touching deck transport."""

import time

from hyphy_engine.catalog import locator_digest
from hyphy_engine.dj_bridge import BridgeError
from hyphy_engine.native_sources import BEATPORT
from hyphy_engine.vdj_catalog import count_value, folder_state, selection, text_value


_TARGET = '$hyphy_playlist_target'
_PREVIOUS = '$hyphy_playlist_previous'
_PROVIDERS = {'beatport': BEATPORT}
_SCOPE = 'get_browsed_folder_path'
_ORDER = "get_browsed_song 'order'"
_MAX_TRACKS = 500


def _playlist_path(request):
    if not isinstance(request, str) or len(request) > 512:
        raise ValueError('Enter the full saved playlist path from VirtualDJ.')
    scheme, separator, path = request.strip().partition(':/')
    source = _PROVIDERS.get(scheme.lower())
    if (not source or not separator or not path or any(not char.isprintable() for char in path)
            or '\\' in path or any(part in ('', '.', '..') for part in path.split('/'))):
        raise ValueError('Enter a saved Beatport playlist path, including its name.')
    return source, f'{source.id}:/{path}'


def _idle_roster(connection):
    status = connection.transport_status()
    count = status.get('deckCount')
    decks = status.get('decks', ())
    if (status.get('connected') is not True or status.get('automix') is not False
            or type(count) is not int or count not in (2, 4)
            or [deck.get('deck') for deck in decks] != list(range(1, count+1))
            or any(deck.get('playing') is not False for deck in decks)):
        raise BridgeError('Pause all VirtualDJ decks and turn off Automix before reading the playlist.')
    return count


def _scope(connection):
    return text_value(connection.query(_SCOPE, 'text'))


def _send_browse(connection, send, roster, expected, action):
    # All operands below are fixed commands, validated deck counts, or OSC
    # scratch variables. A user's literal path is never part of the script.
    for deck in reversed(range(1, roster+1)):
        action = f'deck {deck} play ? nothing : ( {action} )'
    guarded = (f"param_equal `get_decks` {roster} ? "
               f"( automix ? nothing : ( param_equal `{_SCOPE}` `get_var '{expected}'` ? "
               f"( {action} ) : nothing ) ) : nothing")
    send(connection, guarded)


def _wait_for_playlist(connection, wait, previous, target):
    for _ in range(45):
        current = _scope(connection)
        if current == target:
            return
        if current != previous:
            break
        wait(.1)
    raise BridgeError('VirtualDJ did not confirm that exact saved playlist. No tracks were prepared.')


def _wait_for_rows(connection, wait, path):
    # An online list can publish its folder before it has populated the rows.
    last_count = 0
    stable = 0
    for _ in range(55):
        if _scope(connection) != path:
            raise BridgeError('The VirtualDJ browser folder changed while the playlist opened.')
        count = count_value(connection.query('file_count'))
        if count and count == last_count:
            stable += 1
            if stable == 3:
                return count
        else:
            stable = 0
        last_count = count
        wait(.12)
    raise BridgeError('VirtualDJ did not report a stable, nonempty playlist.')


def _require_row(connection, wait, path, expected):
    if _scope(connection) != path:
        raise BridgeError('The VirtualDJ browser moved away from the saved playlist.')
    for pause in (0, .025, .05):
        wait(pause)
        try:
            order = count_value(connection.query(_ORDER))
        except BridgeError:
            if pause == .05:
                break
            continue
        if order == expected:
            return
    raise BridgeError(f'VirtualDJ did not verify saved playlist position {expected}. No partial list was accepted.')


def _require_total(connection, path, total, roster):
    if (_scope(connection) != path or count_value(connection.query('file_count')) != total
            or _idle_roster(connection) != roster):
        raise BridgeError('The playlist or native deck roster changed during the read.')


def _clear_paths(connection, staged):
    try:
        with connection.native_deadline(time.monotonic()+1):
            for slot in staged:
                connection.send(f"set_var '{slot}' 0")
                if count_value(connection.query(f"get_var '{slot}'", 'text')) != 0:
                    raise BridgeError('The native playlist scratch field did not clear.')
    except (BridgeError, OSError):
        raise BridgeError('VirtualDJ did not confirm playlist navigation cleanup. No tracks were prepared.') from None


def read_playlist(connection, request, *, send, wait, limit):
    """Read and recheck the exposed source list. Occurrences keep their order."""
    source, path = _playlist_path(request)
    if type(limit) is not int or not 1 <= limit <= _MAX_TRACKS:
        raise ValueError('Choose a saved playlist with at most 500 tracks.')
    staged = []
    try:
        with connection.native_deadline(time.monotonic()+45):
            roster = _idle_roster(connection)
            previous = _scope(connection)
            if not previous:
                raise BridgeError('Select a folder in VirtualDJ before reading a saved playlist.')
            for slot, value in ((_TARGET, path), (_PREVIOUS, previous)):
                wait(0)
                staged.append(slot)
                connection.send_text(f"set_var '{slot}'", value)
                if connection.query(f"get_var '{slot}'", 'text') != value:
                    raise BridgeError('VirtualDJ did not verify the playlist navigation scope.')
            if previous != path:
                _send_browse(connection, send, roster, _PREVIOUS,
                             f"get_var '{_TARGET}' & param_cast 'text' & browser_gotofolder")
                _wait_for_playlist(connection, wait, previous, path)
            _send_browse(connection, send, roster, _TARGET,
                         "clear_search & browser_window 'songs' & browser_sort 'Original Sort Order'")
            wait(1.5)
            total = _wait_for_rows(connection, wait, path)
            if total > limit:
                raise BridgeError(f'This playlist has {total} visible tracks. Choose a playlist with at most {limit}.')
            folder = folder_state(connection)
            if folder['id'] != locator_digest(path):
                raise BridgeError('The saved playlist changed before its first row.')
            _send_browse(connection, send, roster, _TARGET, "browser_scroll 'top'")
            rows = []
            for ordinal in range(1, total+1):
                _require_row(connection, wait, path, ordinal)
                row = selection(connection, include_details=True)
                if row is None or row['metadata']['engine']['folder_id'] != folder['id']:
                    raise BridgeError(f'Could not verify the recording at saved playlist position {ordinal}.')
                _require_row(connection, wait, path, ordinal)
                rows.append(row['metadata'])
                if ordinal < total:
                    _send_browse(connection, send, roster, _TARGET, 'browser_scroll +1')
            _require_total(connection, path, total, roster)
            # Check identities again before committing. Count alone misses an
            # edit or reorder that does not change the number of rows.
            for ordinal in range(total, 0, -1):
                _require_row(connection, wait, path, ordinal)
                locator = text_value(connection.query('get_browsed_filepath', 'text'))
                if not locator or locator_digest(locator) != rows[ordinal-1]['engine']['selection_id']:
                    raise BridgeError(f'The recording at saved playlist position {ordinal} changed.')
                if ordinal > 1:
                    _send_browse(connection, send, roster, _TARGET, 'browser_scroll -1')
            _require_total(connection, path, total, roster)
            return {**folder, 'provider':source.id}, rows
    finally:
        if staged:
            _clear_paths(connection, staged)
