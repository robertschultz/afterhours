"""Experimental catalog operations through the documented VirtualDJ OSC interface.

The user signs in to the provider in VirtualDJ. General music searches may
use the verified provider roots. This module does not infer a streaming entitlement.
Wire behavior is tested with a simulated peer; live validation is separate.
"""
import math
import secrets
import time
from contextlib import contextmanager, nullcontext
from decimal import Decimal

from hyphy_engine.catalog import LoadCleanupUnconfirmed as ExactRestoreCleanupUnconfirmed
from hyphy_engine.catalog import CatalogSelectionNotObserved, is_digest, locator_digest as identity, recording_digest
from hyphy_engine.dj_bridge import BridgeDeadlineReached, BridgeError, as_bool
from hyphy_engine.track_metadata import vdj_track
from hyphy_engine.native_recording import ExactRecording, RECORDINGS
from hyphy_engine.playback import PlaybackReadTimeout
from hyphy_engine.native_sources import (APPLE_MUSIC, BEATPORT, SOURCES, catalog_reference,
                                         exact_native_catalog_reference, linked_apple_recording)


_SEARCH_ROOTS = (
    ('beatport:', BEATPORT.id, 'Beatport'),
    ('applemusic:', APPLE_MUSIC.id, 'Apple Music'),
)
STALLED_LOAD_SCRATCH = ('$hlg', '$hlo', '$hlr')


def _search_root_descriptor(locator, provider, name):
    return {'id':identity(locator),'provider':provider,'name':name}


def search_root_class(folder_id):
    """Classify a known root without publishing its locator or the folder hash."""
    if not folder_id:
        return 'unknown'
    return next((provider for locator,provider,_ in _SEARCH_ROOTS if identity(locator)==folder_id), 'other')


def text_value(value):
    if not isinstance(value, str):
        raise BridgeError("VirtualDJ did not return text for a catalog property")
    return value


def _reserved_search_character(c):
    return ord(c) < 32 or ord(c) == 127 or c in '\"`/\\*?[]{}#'


def catalog_keywords(*values):
    # Provider credits and titles are metadata. Keep the original display
    # strings and derive a separate bounded query for an exact-ID lookup.
    for value in values:
        if isinstance(value, str):
            clean = ''.join(' ' if _reserved_search_character(c) else c for c in value)
            query = ' '.join(clean.split())[:160].rstrip()
            if query:
                return query
    return None


def search_literal(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 160:
        raise ValueError("Search needs 1 to 160 characters")
    # OSC's documented transport replaces spaces with slashes. Literal slashes
    # cannot round-trip. Quotes/backticks/control chars must not become script.
    # Limit address-pattern characters too; preserve normal Unicode artist names.
    if any(_reserved_search_character(c) for c in value):
        raise ValueError("Use search keywords without quotes, slashes, backticks or wildcard characters")
    value = " ".join(value.split())
    return '"' + value + '"'


def count_value(value):
    if isinstance(value, bool):
        raise BridgeError("Invalid catalog count")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise BridgeError("Invalid catalog count") from exc
    if not math.isfinite(number) or number < 0 or not number.is_integer():
        raise BridgeError("Invalid catalog count")
    return int(number)


def folder_state(client):
    locator = text_value(client.query("get_browsed_folder_path", "text"))
    name = text_value(client.query("get_browsed_folder", "text"))
    if not locator:
        raise BridgeError("Select a catalog or local music folder in VirtualDJ first")
    return {"id": identity(locator), "name": name}


def selection(client, include_details=False, *, opening_genre_only=False):
    folder = folder_state(client)
    try:
        locator = text_value(client.query("get_browsed_filepath", "text"))
    except PlaybackReadTimeout as error:
        raise CatalogSelectionNotObserved(str(error)) from error
    if not locator:
        return None
    source, provider_id = catalog_reference(locator)
    track = {
        "id": identity(locator),
        "catalog": {"provider": source.id, "track_id": provider_id} if source else None,
        "title": text_value(client.query("get_browsed_title", "text")),
        "artist": text_value(client.query("get_browsed_artist", "text")),
        "bpm": client.query("get_browsed_bpm"),
        "key": text_value(client.query("get_browsed_key", "text")),
        "folder": folder,
    }
    if include_details:
        # Read-only, fixed verbs. Keep this enrichment out of load/takeover
        # guards so optional catalog detail never delays an audio mutation.
        detail_queries = (
            ("album", "get_browsed_album"), ("genre", "get_browsed_genre"),
            ("remix", "get_browsed_song 'remix'"),
            ("label", "get_browsed_song 'label'"),
            ("year", "get_browsed_song 'year'"),
            ("duration_ms", "get_browsed_song 'length' 'ms'"),
        )
        if opening_genre_only:
            verbs = dict(detail_queries)
            # An unnamed, undated genre opener still needs its edition to
            # rule out continuous mixes. Album, label, and year cannot prove it.
            detail_queries = tuple((field,verbs[field]) for field in ('genre','duration_ms','remix'))
        unread = []
        for index, (field, script) in enumerate(detail_queries):
            try:
                track[field] = (client.query(script) if field == "duration_ms"
                                else text_value(client.query(script, "text")))
            except BridgeDeadlineReached:
                raise
            except BridgeError:
                # Do not spend every per-query timeout on unsupported details.
                # Preserve basic facts only if the final identity guard succeeds.
                unread = [name for name, _ in detail_queries[index:]]
                break
        # The explicit ms argument avoids guessing a unit from a formatted
        # length string. Empty/invalid values stay unknown during normalization.
        proof = "opening_genre_details_complete" if opening_genre_only else "detail_read_complete"
        track[proof] = not unread
        track["unread_fields"] = ["duration" if name == "duration_ms" else name for name in unread]
    # Do not produce a mixed metadata snapshot if the user changes selection.
    if (text_value(client.query("get_browsed_filepath", "text")) != locator
            or folder_state(client)["id"] != folder["id"]):
        raise BridgeError("Browser selection changed while reading it; inspect it again")
    try:
        bpm = float(track["bpm"]) if not isinstance(track["bpm"], bool) else float("nan")
        track["bpm"] = bpm if math.isfinite(bpm) and bpm > 0 else None
    except (TypeError, ValueError):
        track["bpm"] = None
    if include_details:
        track["metadata"] = vdj_track(track)
        track.pop("duration_ms", None)
        RECORDINGS.remember_observed(locator)
    # Only a digest is returned; provider locators can contain private data.
    return track


def catalog_status(client):
    build = client.query("get_build")
    folder = folder_state(client)
    count = count_value(client.query("file_count"))
    selected = selection(client, include_details=True) if count else None
    if folder_state(client)["id"] != folder["id"]:
        raise BridgeError("Browser folder changed while reading it; inspect it again")
    return {"connected": True, "build": build, "folder": folder,
            "visible_count": count, "selected": selected,
            "playback_verified": False, "snapshot_atomic": False,
            "scope": "selected-track", "complete_catalog": False,
            "note": "These are browser metadata, not confirmation of provider sign-in or playable audio."}


def require_selection(client, expected_id, expected_folder):
    if not expected_id or not expected_folder:
        raise ValueError("Use --selection and --folder IDs from catalog-status")
    selected = selection(client)
    if not selected or selected["id"] != expected_id:
        raise BridgeError("The selected track changed; inspect catalog-status again")
    if selected["folder"]["id"] != expected_folder:
        raise BridgeError("The catalog folder changed; inspect catalog-status again")
    return selected


def preview(script, note):
    return {"mode": "preview", "sent": False, "script": script, "note": note}


def dispatch_only(address, note, **extra):
    return {"mode": "live", "sent": True, "verified": False,
            "address": address, "note": note, **extra}


def catalog_search(client, query, expected_folder=None, execute=False):
    script = "search " + search_literal(query)
    if not execute:
        return preview(script, "Select the provider folder in VirtualDJ, then pass its --folder ID and --execute.")
    if not expected_folder:
        raise ValueError("Use --folder from catalog-status; the provider must be selected in VirtualDJ")
    before = folder_state(client)
    if before["id"] != expected_folder:
        raise BridgeError("The catalog folder changed; search was not sent")
    address = client.send(script)
    return dispatch_only(address, "Search sent once. Wait for results in VirtualDJ, then inspect catalog-status. Results are not yet verified.", folder=before)


def load_selected(client, deck, expected_id=None, expected_folder=None, execute=False, wait=None, before_dispatch=None, *, dispatch=None):
    if type(deck) is not int or deck not in (1, 2, 3, 4):
        raise ValueError("Deck must be 1 to 4")
    # Recheck play state inside the DJ engine as well as before dispatch, so a
    # physical Play press between the read and the action can prevent the load.
    script = f"deck {deck} play ? nothing : deck {deck} load"
    if not execute:
        return preview(script, "Loads a selected track into an idle deck without issuing Play. Pass --selection, --folder and --execute.")
    selected = require_selection(client, expected_id, expected_folder)
    if as_bool(client.query("automix", "bool")):
        raise BridgeError("Disable Automix before loading a deck manually")
    if as_bool(client.query(f"deck {deck} play", "bool")):
        raise BridgeError("The target deck is playing; no load was sent")
    # Re-read identity after the deck checks. A user can still change a browser
    # row after this read: never auto-play, and verify the loaded locator below.
    require_selection(client, expected_id, expected_folder)
    if before_dispatch:
        before_dispatch()
    address = (dispatch or client.send)(script)
    return _confirm_loaded(client, deck, expected_id, address, selected, wait)


class AutomaticSpareOccupied(BridgeError):
    """The native gate proved that it did not touch the now-occupied spare."""


class PausedTargetChanged(BridgeError):
    """A guarded first-successor Load declined an ownership change."""


class ExactRestoreFolderChanged(BridgeError):
    """The saved browser scope did not match a pre-Load native read."""

    def __init__(self, checkpoint, observed_folder):
        super().__init__('The catalog folder changed before exact restoration; no load was sent.')
        self.checkpoint = checkpoint
        self.observed_folder = observed_folder


def paused_load_target(client, deck, *, require_empty=False):
    """Bind an exact restoration to the unchanged, paused target deck."""
    if type(deck) is not int or deck not in (1, 2, 3, 4):
        raise ValueError('Choose a native deck from 1 to 4.')
    if as_bool(client.query(f'deck {deck} play', 'bool')):
        if require_empty:
            raise AutomaticSpareOccupied('The automatic preparation deck is playing; no Load was sent.')
        raise BridgeError('The target deck started manually; no load was sent.')
    loaded = as_bool(client.query(f'deck {deck} loaded', 'bool'))
    if loaded and require_empty:
        raise AutomaticSpareOccupied('The automatic preparation deck is no longer empty; no Load was sent.')
    locator = text_value(client.query(f'deck {deck} get_filepath', 'text')) if loaded else ''
    if loaded and not locator:
        raise BridgeError('The target deck identity is unconfirmed; no load was sent.')
    controls = {}
    for name in ('volume', 'pitch'):
        raw = client.query(f'deck {deck} {name}')
        try:
            value = float(raw) if not isinstance(raw, bool) else float('nan')
        except (TypeError, ValueError):
            value = float('nan')
        if not math.isfinite(value):
            raise BridgeError('The target deck controls are unconfirmed; no load was sent.')
        controls[name] = value
    controls['pfl'] = as_bool(client.query(f'deck {deck} pfl', 'bool'))
    return {'loaded': loaded, 'selectionId': identity(locator) if locator else None, **controls}


def require_paused_target(client, deck, target, *, require_empty=False, atomic=False):
    current = paused_load_target(client,deck,require_empty=require_empty)
    if (not isinstance(target,dict) or target.keys()!=current.keys()
            or any(abs(current[k]-target[k])>.0001 if k in ('volume','pitch') else current[k]!=target[k]
                   for k in current)):
        error = PausedTargetChanged if atomic else BridgeError
        raise error('The target recording or controls changed before exact restoration; no load was sent.')


def valid_stalled_opening_cue(cue, digest):
    if not isinstance(cue,dict) or set(cue)!={'beat','positionMs','crossfader','deckCount','target'}:
        return False
    target = cue['target']
    return (is_digest(digest) and type(cue['deckCount']) is int and cue['deckCount'] in (2,4)
            and type(cue['crossfader']) in (float,int) and cue['crossfader']==0
            and type(cue['beat']) in (float,int) and -10_000<=cue['beat']<=100_000
            and type(cue['positionMs']) in (float,int) and -3_600_000<=cue['positionMs']<=3_600_000
            and isinstance(target,dict) and set(target)=={'loaded','selectionId','volume','pitch','pfl'}
            and target['loaded'] is True and target['selectionId']==digest and type(target['pfl']) is bool
            and all(type(target[name]) in (float,int) and math.isfinite(target[name]) for name in ('volume','pitch')))


def fixed_native_clock(value):
    """Preserve a validated clock result without unsupported scientific notation."""
    return format(Decimal(str(value)), 'f')


def _cleared_native_text(value):
    return type(value) in (int, float) and value == 0 or value in ('0', '0.0')


def _dispatch_paused_gate(client, deck, action, *, required=(), forbidden=(), dispatch, on_skip=None, flat=False,
                          rolling=False):
    """Guard one automatic mutation and prove which native branch ran."""
    marker = f'$hr{deck}' if rolling else f'$hyphy_engine_spare_gate_{deck}'
    query = f"get_var '{marker}'"

    def receipt():
        value = client.query(query,'text')
        try:
            return float(value) if type(value) in (int,float,str) else None
        except ValueError:
            return None

    # VirtualDJ can omit the reply for an unset variable. Seed an operation
    # receipt before sending a deck command and require its fresh readback.
    ready = 3 * (secrets.randbelow(999_999) + 1)
    client.send(f"set_var '{marker}' {ready}")
    try:
        seeded = receipt()
    except PlaybackReadTimeout as exc:
        raise BridgeError(f'The preparation receipt on deck {deck} is unconfirmed. No deck command was sent.') from exc
    if seeded != ready:
        raise BridgeError(f'The preparation receipt on deck {deck} is unconfirmed. No deck command was sent.')
    applied, skipped = ready + 1, ready + 2
    reject = f"set_var '{marker}' {skipped}"
    if on_skip:
        reject = f'{on_skip} & {reject}'
    def group(branch):
        # Parenthesized actions can run in a separate native script thread.
        # An exact Load shares its branch with the cast that feeds it.
        return branch if flat else f'( {branch} )'

    command = group(f"{action} & set_var '{marker}' {applied}")
    for condition in reversed(required):
        command = f'{condition} ? {group(command)} : {group(reject)}'
    for condition in reversed((f'deck {deck} play',*forbidden)):
        command = f'{condition} ? {group(reject)} : {command}'
    if rolling:
        from hyphy_engine.manual_opening import NATIVE_SCRIPT_LIMIT
        if len(command.encode('ascii'))+len('/vdj/') > NATIVE_SCRIPT_LIMIT:
            raise PausedTargetChanged('The exact rolling load guard is too long. No Load was sent.')
    address = dispatch(command)
    try:
        observed = receipt()
    except PlaybackReadTimeout as exc:
        raise BridgeError(f'The preparation command on deck {deck} remains unconfirmed.') from exc
    if observed not in (applied, skipped):
        raise BridgeError(f'The preparation command on deck {deck} remains unconfirmed.')
    return address, observed==applied


def dispatch_empty_spare(client, deck, action, *, dispatch, on_skip=None):
    return _dispatch_paused_gate(client,deck,action,forbidden=(f'deck {deck} loaded',),
                                 dispatch=dispatch,on_skip=on_skip)


def clear_stalled_load_scratch(client):
    """Revoke the one-use guard and verify the two private operands are empty."""
    failed = False
    for slot in STALLED_LOAD_SCRATCH:
        try:
            client.send(f"set_var '{slot}' 0")
        except (BridgeError,OSError):
            failed = True
    try:
        if failed or any(not _cleared_native_text(client.query(f"get_var '{slot}'",'text')) for slot in STALLED_LOAD_SCRATCH):
            raise BridgeError('The stalled replacement guard was not cleared.')
    except (BridgeError,OSError) as exc:
        raise ExactRestoreCleanupUnconfirmed('The stalled replacement guard cleanup is unconfirmed.') from exc


def _dispatch_stalled_replacement(client, action, cue, root, dispatch):
    """Use a flat addressed load with a single fresh default refusal receipt."""
    from hyphy_engine.manual_opening import NATIVE_SCRIPT_LIMIT

    marker,owner_slot,_ = STALLED_LOAD_SCRATCH
    lookup = f"get_var '{marker}'"
    ready = 2*(secrets.randbelow(999_999)+1)
    accepted = ready+1
    target = cue['target']
    command = f"{action} & set_var '{marker}' {accepted}"
    forbidden = ['automix','fake_mixer','crossfader_disable','crossfader_hamster','deck 1 loop']
    forbidden.extend(f'deck {deck} play' for deck in range(1,cue['deckCount']+1))
    required = [f'get_decks {cue["deckCount"]}','mixermode','deck 1 loaded',"deck 1 cross_assign 'left'",
                f'param_equal `get_browsed_folder_path` "{root}"',
                f"param_equal `deck 1 get_filepath` `get_var '{owner_slot}'`",'param_equal `crossfader` 0%',
                f"param_equal `deck 1 get_beatpos` {fixed_native_clock(cue['beat'])}",
                f"param_equal `deck 1 get_time elapsed absolute` {fixed_native_clock(cue['positionMs'])}",
                f"param_equal `deck 1 volume` {target['volume']*100:.8g}%",
                f"param_equal `deck 1 pitch` {target['pitch']*100:.8g}%"]
    (required if target['pfl'] else forbidden).append('deck 1 pfl')
    for condition in reversed(forbidden):
        command = f'{condition} ? nothing : {command}'
    for condition in reversed(required):
        command = f'{condition} ? {command} : nothing'
    command = f'param_equal `{lookup}` {ready} ? {command} : nothing'
    if len(command.encode('ascii'))+len('/vdj/')>NATIVE_SCRIPT_LIMIT:
        raise PausedTargetChanged('The exact stalled opening guard exceeds the native limit. No Load was sent.')
    client.send(f"set_var '{marker}' {ready}")
    if str(client.query(lookup,'text')).removesuffix('.0')!=str(ready):
        raise PausedTargetChanged('The stalled opening load receipt could not be initialized.')
    address = dispatch(command)
    if str(client.query(lookup,'text')).removesuffix('.0')!=str(accepted):
        raise PausedTargetChanged('The guarded stalled opening Load was not confirmed. No Load was repeated.')
    return address,True


@contextmanager
def _atomic_rolling_conditions(client, deck, owner, expected_folder):
    """Keep the live source and routing in the same native branch as the load."""
    root = next((locator for locator,_,_ in _SEARCH_ROOTS if identity(locator)==expected_folder),None)
    if (not root or deck not in (1,2) or not isinstance(owner, tuple) or len(owner)!=2
            or type(owner[0]) is not int or owner[0] != 3-deck or not is_digest(owner[1])):
        raise PausedTargetChanged('The rolling load has no verified outgoing deck or provider root.')
    outgoing, digest = owner
    count = client.query('get_decks')
    if type(count) not in (int,float) or count not in (2,4):
        raise PausedTargetChanged('The physical deck count could not be verified. No Load was sent.')
    locator = client.query(f'deck {outgoing} get_filepath','text')
    if not isinstance(locator,str) or catalog_reference(locator)[0] is None or identity(locator)!=digest:
        raise PausedTargetChanged('The outgoing recording changed. No Load was sent.')
    slot = f'$hro{deck}'
    read = f"get_var '{slot}'"
    try:
        client.send_text(f"set_var '{slot}'",locator)
        if client.query(read,'text')!=locator:
            raise PausedTargetChanged('The outgoing recording could not be fenced. No Load was sent.')
        fader = '0%' if outgoing==1 else '100%'
        required = (f'get_decks {int(count)}', 'mixermode', f'deck {outgoing} play',
                    "deck 1 cross_assign 'left'", "deck 2 cross_assign 'right'",
                    f"param_equal `deck {outgoing} get_filepath` `{read}`",
                    f'param_equal `crossfader` {fader}', f'param_equal `get_browsed_folder_path` "{root}"')
        forbidden = ('automix', 'fake_mixer', 'crossfader_disable', 'crossfader_hamster',
                     *(f'deck {n} play' for n in range(3,int(count)+1)))
        yield required,forbidden
    finally:
        try:
            client.send(f"set_var '{slot}' 0")
            if not _cleared_native_text(client.query(read,'text')):
                raise BridgeError('Outgoing owner slot did not clear.')
        except (BridgeError,OSError,ValueError):
            raise ExactRestoreCleanupUnconfirmed(
                'Private rolling load cleanup remains unconfirmed. No repeat Load or Play was sent.') from None


def _dispatch_unchanged_target(client, deck, action, target, *, dispatch, stalled_cue=None, stalled_root=None,
                               required=(), forbidden=()):
    """Compare the paused recording within the same native action as Load."""
    rolling = bool(required)
    if not target['loaded']:
        return _dispatch_paused_gate(client,deck,action,required=required,
                                     forbidden=(*forbidden,f'deck {deck} loaded'),
                                     dispatch=dispatch,flat=True,rolling=rolling)
    digest = target['selectionId']
    try:
        locator = text_value(client.query(f'deck {deck} get_filepath','text'))
        ExactRecording(digest,locator).value_for(digest)
    except (BridgeError,OSError,ValueError):
        raise PausedTargetChanged('The paused incoming recording could not be confirmed. No Load was sent.') from None
    slot = STALLED_LOAD_SCRATCH[1] if stalled_cue is not None else f'$hri{deck}' if rolling else f'$hyphy_engine_owner_{deck}'
    read = f"get_var '{slot}'"
    try:
        try:
            client.send_text(f"set_var '{slot}'",locator)
            if client.query(read,'text')!=locator:
                raise BridgeError('Paused ownership text did not match.')
        except (BridgeError,OSError,ValueError):
            raise PausedTargetChanged('The paused incoming recording could not be fenced. No Load was sent.') from None
        if stalled_cue is not None:
            return _dispatch_stalled_replacement(client,action,stalled_cue,stalled_root,dispatch)
        required = (*required,f'deck {deck} loaded', f"param_equal `deck {deck} get_filepath` `{read}`")
        return _dispatch_paused_gate(client,deck,action,required=required,forbidden=forbidden,
                                     dispatch=dispatch,flat=True,rolling=rolling)
    finally:
        if stalled_cue is None:
            try:
                client.send(f"set_var '{slot}' 0")
                if not _cleared_native_text(client.query(read,'text')):
                    raise BridgeError('Owner slot did not clear.')
            except (BridgeError,OSError,ValueError):
                raise ExactRestoreCleanupUnconfirmed(
                    'Private paused ownership cleanup remains unconfirmed. No repeat Load or Play was sent.') from None


def _dispatch_failed_occupant(client, deck, action, digest, *, dispatch, on_skip):
    """Permit replacement only while the same conclusively failed row is paused."""
    locator = text_value(client.query(f'deck {deck} get_filepath','text'))
    if catalog_reference(locator)[0] is None or identity(locator) != digest:
        raise BridgeError('The failed incoming recording changed. No replacement was loaded.')
    slot = f'$hyphy_engine_failed_occupant_{deck}'
    try:
        client.send_text(f"set_var '{slot}'",locator)
        if client.query(f"get_var '{slot}'",'text') != locator:
            raise BridgeError('The failed incoming recording could not be fenced. No replacement was loaded.')
        required = (f'deck {deck} loaded', f'deck {deck} deck_has_error',
                    f"param_equal `deck {deck} get_filepath` `get_var '{slot}'`")
        return _dispatch_paused_gate(client,deck,action,required=required,dispatch=dispatch,on_skip=on_skip)
    finally:
        client.send(f"set_var '{slot}' 0")


def dispatch_exact_load(client, deck, recording, expected_id, expected_folder, target, before_dispatch=None, *,
                        dispatch=None, require_empty=False, expected_occupant=None, atomic_target=None, stalled_cue=None,
                        rolling_owner=None):
    """One identity-bound load; the caller owns confirmation and deck cleanup."""
    if type(deck) is not int or deck not in (1, 2, 3, 4):
        raise ValueError('Choose a native deck from 1 to 4.')
    if not isinstance(recording, ExactRecording):
        raise BridgeError('Exact restoration needs a verified private recording locator.')
    if expected_occupant is not None and (require_empty or not is_digest(expected_occupant)
            or not isinstance(target,dict) or not target.get('loaded') or target.get('selectionId') != expected_occupant):
        raise BridgeError('The failed incoming recording changed. No replacement was loaded.')
    if atomic_target is not None and (require_empty or expected_occupant is not None or atomic_target!=target):
        raise PausedTargetChanged('The paused incoming recording changed. No Load was sent.')
    if rolling_owner is not None and (atomic_target is None or stalled_cue is not None
                                      or not callable(dispatch) or not callable(before_dispatch)):
        raise PausedTargetChanged('The rolling load has no scoped paused target. No Load was sent.')
    if stalled_cue is not None and (deck!=1 or not isinstance(atomic_target,dict)
            or not valid_stalled_opening_cue(stalled_cue,atomic_target.get('selectionId'))
            or stalled_cue['target']!=atomic_target):
        raise PausedTargetChanged('The stalled opening mixer or cue could not be fenced. No Load was sent.')
    stalled_root = None
    if stalled_cue is not None:
        stalled_root = next((locator for locator,_,_ in _SEARCH_ROOTS if identity(locator)==expected_folder),None)
        if stalled_root is None:
            raise PausedTargetChanged('The stalled opening service root was not verified. No Load was sent.')
    value = recording.value_for(expected_id)
    # The installed host loses an implicit OSC argument inside a conditional.
    # Stage literal data with set_var instead and pass it through a text cast.
    # Load treats a backtick expression as a literal filename on this host.
    # Four fixed private slots bound native state.
    name = (STALLED_LOAD_SCRATCH[2] if stalled_cue is not None else
            f'$hrr{deck}' if rolling_owner is not None else f'$hyphy_engine_restore_{deck}')
    read = f"get_var '{name}'"
    clear = f"set_var '{name}' 0"
    cleared = False
    try:
        client.send_text(f"set_var '{name}'", value)
        if client.query(read, 'text') != value:
            raise BridgeError('Exact restoration data was not verified; no load was sent.')
        if not expected_folder:
            raise ExactRestoreFolderChanged('missing-scope', None)
        folder = folder_state(client)['id']
        if folder != expected_folder:
            raise ExactRestoreFolderChanged('before-target', folder)
        if as_bool(client.query('automix', 'bool')):
            raise BridgeError('Disable Automix before loading a deck manually')
        require_paused_target(client,deck,target,require_empty=require_empty,atomic=atomic_target is not None)
        folder = folder_state(client)['id']
        if folder != expected_folder:
            raise ExactRestoreFolderChanged('before-dispatch', folder)
        # Ownership is latched only after staging and all host checks. The
        # native Play guard remains atomic with Load. Cast the staged text
        # explicitly because Load treats a backtick expression as a filename.
        native_send = dispatch or client.send
        def send(script):
            if before_dispatch:
                before_dispatch()
            return native_send(script)

        load = f"{read} & param_cast 'text' & deck {deck} load"
        if atomic_target is not None:
            # Keep the private input available through the branch receipt.
            # The finally block clears it after the branch has run or refused.
            conditions = (_atomic_rolling_conditions(client,deck,rolling_owner,expected_folder)
                          if rolling_owner is not None else nullcontext(((),())))
            with conditions as (required,forbidden):
                address, sent = _dispatch_unchanged_target(client,deck,load,atomic_target,dispatch=send,
                    stalled_cue=stalled_cue,stalled_root=stalled_root,required=required,forbidden=forbidden)
            if not sent:
                if rolling_owner is not None:
                    raise PausedTargetChanged('The rolling decks, mixer, or provider root changed. No Load was sent.')
                raise PausedTargetChanged('The paused incoming recording changed. No Load was sent.')
            return address
        literal_load = f"( {load} ) & {clear}"
        if require_empty:
            address, sent = dispatch_empty_spare(client,deck,literal_load,dispatch=send,on_skip=clear)
        elif expected_occupant is not None:
            address, sent = _dispatch_failed_occupant(client,deck,literal_load,expected_occupant,
                                                      dispatch=send,on_skip=clear)
        else:
            address = send(f"deck {deck} play ? {clear} : {literal_load}")
            sent = True
        cleared = _cleared_native_text(client.query(read, 'text'))
        if not cleared:
            raise BridgeError('Exact restoration dispatch remains unconfirmed. No repeat Load or Play was sent.')
        if not sent:
            if expected_occupant is not None:
                raise BridgeError('The failed incoming recording changed. No replacement was loaded.')
            raise AutomaticSpareOccupied('The automatic preparation deck became occupied; no Load was sent.')
        return address
    finally:
        if stalled_cue is not None:
            clear_stalled_load_scratch(client)
        elif not cleared:
            # This is private-data cleanup, never another Load or Play. A
            # failed readback remains explicit rather than claiming cleanup.
            try:
                client.send(clear)
                if not _cleared_native_text(client.query(read, 'text')):
                    raise BridgeError('Private restoration data was not cleared.')
            except (BridgeError, OSError):
                raise ExactRestoreCleanupUnconfirmed(
                    'Private restoration data cleanup remains unconfirmed. No repeat Load or Play was sent.') from None


def load_exact_recording(client, deck, recording, expected_id, expected_folder, target, wait=None,
                         before_dispatch=None, *, dispatch=None, expected_occupant=None, require_empty=False,
                         atomic_target=None, stalled_cue=None, rolling_owner=None):
    # Decks 3 and 4 are loaded here only by a four-deck rotation, never while
    # track preparation holds them: the session releases the deck first.
    if type(deck) is not int or deck not in (1, 2, 3, 4):
        raise ValueError('The foreground loader owns decks 1 to 4 only.')
    address = dispatch_exact_load(client,deck,recording,expected_id,expected_folder,target,before_dispatch,
                                  dispatch=dispatch,expected_occupant=expected_occupant,require_empty=require_empty,
                                  atomic_target=atomic_target,stalled_cue=stalled_cue,rolling_owner=rolling_owner)
    return _confirm_loaded(client, deck, expected_id, address,
                           {'id': expected_id, 'folder': {'id': expected_folder}, 'source': 'native-exact-recording'}, wait)


def _confirm_loaded(client, deck, expected_id, address, selected, wait):
    last_error = None
    deadline = min(time.monotonic() + 4, getattr(client, 'deadline', None) or float('inf'))
    for _ in range(30):
        if time.monotonic() >= deadline:
            break
        try:
            (wait or time.sleep)(.1)
            loaded = as_bool(client.query(f"deck {deck} loaded", "bool"))
            failed = as_bool(client.query(f"deck {deck} deck_has_error", "bool"))
            if failed:
                return dispatch_only(address, "VirtualDJ reported a deck error; check provider sign-in or track availability.", deck=deck)
            # The dedicated deck verb matches get_browsed_filepath. On live
            # build 9729 the generic property getter returns a different value.
            locator = text_value(client.query(f"deck {deck} get_filepath", "text"))
            if loaded and locator and identity(locator) == expected_id:
                return {"mode": "live", "sent": True, "verified": True,
                        "address": address, "deck": deck, "selected": selected,
                        "playback_verified": False,
                        "note": "The expected track is loaded. Audible playback still needs a separate check."}
        except (BridgeError, OSError) as exc:
            # Stream preparation can briefly starve OSC replies. Retry only the
            # read checks inside the original deadline, never Load or Play.
            last_error = str(exc)
    if last_error:
        return dispatch_only(address, "Load may have occurred. No retry or Play was sent; inspect the deck before continuing.", error=last_error, deck=deck)
    return dispatch_only(address, "Expected track load was not confirmed. No retry or Play was sent; inspect the deck before continuing.", deck=deck)


def queue_selected(client, expected_id=None, expected_folder=None, execute=False):
    if not execute:
        return preview("playlist_add", "Append the selected track(s) to Automix. Select one row in VirtualDJ and pass --selection, --folder and --execute.")
    selected = require_selection(client, expected_id, expected_folder)
    before = count_value(client.query("file_count automix"))
    address = client.send("playlist_add")
    # A count change does not prove identity; keep this explicitly unverified.
    after = None
    try:
        after = count_value(client.query("file_count automix"))
    except (BridgeError, OSError):
        pass
    return dispatch_only(address, "Queue append sent once. Verify the Automix list in VirtualDJ; multiple selected rows may be appended.",
                         selected=selected, queue_count_before=before, queue_count_after=after)

class VirtualDJCatalog:
    """Read catalog metadata from the selected VirtualDJ source."""

    settle_seconds = 1.5
    supports_opening_genre_details = True

    def validate_query(self, query):
        search_literal(query)

    def keywords(self, *values):
        return catalog_keywords(*values)

    def ranked_opening_keywords(self, title, artist):
        """Qualify a ranked title at the online catalog's existing search bar."""
        title, artist = catalog_keywords(title), catalog_keywords(artist)
        if not title or not artist or ';' in title or ';' in artist:
            return None
        query = f'{title} {artist}'
        return query if len(query) <= 160 else None

    def folder(self, connection):
        return folder_state(connection)

    def search_roots(self, connection, current_folder):
        """Return opaque service roots for music search; the selected provider goes first."""
        locator = text_value(connection.query('get_browsed_folder_path','text'))
        if not locator or not isinstance(current_folder,dict) or identity(locator)!=current_folder.get('id'):
            raise BridgeError('The browser folder changed before choosing an online catalog.')
        ordered = sorted(_SEARCH_ROOTS, key=lambda root: not
                         (locator == root[0] or locator.startswith(root[0]+'/')))
        return tuple(_search_root_descriptor(*root) for root in ordered)

    def go_to_root(self, connection, root, *, send):
        """Request one allowlisted navigation; the worker must verify the new folder ID."""
        for known in _SEARCH_ROOTS:
            if root == _search_root_descriptor(*known):
                return send(connection,f'browser_gotofolder "{known[0]}"')
        raise ValueError('Unknown online catalog root.')

    def selected(self, connection, include_details=False, *, opening_genre_only=False):
        if opening_genre_only:
            return selection(connection,True,opening_genre_only=True)
        return selection(connection, True) if include_details else selection(connection)

    def search(self, connection, query, *, send):
        send(connection, "search " + search_literal(query))

    def reset(self, connection, *, send):
        send(connection, "browser_window 'songs' & browser_scroll 'top'")

    def advance(self, connection, amount, *, send):
        send(connection, f"browser_scroll +{amount}")

    def count(self, connection, *, query):
        return count_value(query(connection, "file_count"))

    def linked_reference(self, lead):
        return linked_apple_recording(lead.get('public_reference'), lead.get('source_url'))

    def read_playlist(self, connection, path, *, send, wait, limit):
        from hyphy_engine.vdj_playlist import read_playlist
        return read_playlist(connection,path,send=send,wait=wait,limit=limit)


class VirtualDJRecordingLoader:
    """Load guarded selections or private exact VirtualDJ recording handles."""

    namespace = "virtualdj"
    supports_scoped_load = True
    supports_guarded_occupant = True
    supports_exact_automatic_preparation = True
    supports_atomic_target = True

    def __init__(self, recordings=None):
        self.recordings = recordings if recordings is not None else RECORDINGS

    def find(self, digest):
        return self.recordings.find(digest)

    def automatic_preparation_handle(self, track):
        """Return only an exact supported handle, without native or disk reads."""
        engine = track.get('engine') or {}
        selection_id = engine.get('selection_id')
        if not selection_id or selection_id != recording_digest(track.get('id'), namespace=self.namespace):
            return None
        reference = track.get('catalog') or {}
        source = next((item for item in SOURCES.values() if item.id==reference.get('provider')),None)
        track_id = reference.get('track_id')
        if source and isinstance(track_id,str):
            locator = f'netsearch://{source.prefix}{track_id}'
            if catalog_reference(locator) == (source,track_id) and identity(locator)==selection_id:
                return ExactRecording(selection_id,locator)
            return None
        return self.recordings.observed_exact(selection_id)

    def paused_target(self, connection, deck, *, require_empty=False):
        return paused_load_target(connection, deck, require_empty=require_empty)

    def atomic_rolling_owner(self, track, scope):
        if (any(identity(root)==scope for root,_,_ in _SEARCH_ROOTS)
                and exact_native_catalog_reference(track.get('id'),track.get('catalog'))):
            return recording_digest(track['id'],namespace=self.namespace)
        return None

    def load_selected(self, connection, deck, digest, scope, *, wait, before_dispatch, dispatch=None):
        return load_selected(connection, deck, digest, scope, True, wait=wait, before_dispatch=before_dispatch, dispatch=dispatch)

    def load_restored(self, connection, deck, handle, digest, scope, target, *, wait, before_dispatch, dispatch=None,
                      expected_occupant=None, require_empty=False, atomic_target=None, stalled_cue=None,
                      rolling_owner=None):
        return load_exact_recording(connection, deck, handle, digest, scope, target, wait=wait,
                                    before_dispatch=before_dispatch, dispatch=dispatch,expected_occupant=expected_occupant,
                                    require_empty=require_empty,atomic_target=atomic_target,stalled_cue=stalled_cue,
                                    rolling_owner=rolling_owner)

    def dispatch_selected(self, connection, deck, digest, scope, *, before_dispatch, dispatch=None):
        require_selection(connection, digest, scope)
        if before_dispatch:
            before_dispatch()
        return (dispatch or connection.send)(f"deck {deck} play ? nothing : deck {deck} load")

    def dispatch_restored(self, connection, deck, handle, digest, scope, target, *, before_dispatch,
                          dispatch=None, require_empty=False, atomic_target=None):
        return dispatch_exact_load(connection, deck, handle, digest, scope, target,
                                   before_dispatch=before_dispatch, dispatch=dispatch, require_empty=require_empty,
                                   atomic_target=atomic_target)
