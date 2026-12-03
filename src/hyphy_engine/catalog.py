"""Catalog and recording-load contracts for cooperating playback adapters.

Catalogs provide metadata, stable scope snapshots, and repeatable result cursors.
A recording loader owns the host-specific load, atomic pause guard, and exact
identity verification. Provider credentials and playback locators stay inside
the adapter. Never use a title or a provider's catalog lead as a load authority.
"""
import hashlib
import re
from typing import Iterable, Protocol

from hyphy_engine.playback import PlaybackError, PlaybackReadTimeout

_DIGEST = re.compile(r"[a-f0-9]{64}")
_NAMESPACE = re.compile(r"[a-z][a-z0-9-]{0,31}")


class CatalogSelectionNotObserved(PlaybackReadTimeout):
    """The first catalog locator read timed out before a row was identified."""


def locator_digest(value: str) -> str:
    """Create an opaque stable ID from a locator. Keep the input private."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def is_digest(value: object) -> bool:
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def recording_id(namespace: str, digest: str) -> str:
    if not isinstance(namespace, str) or not _NAMESPACE.fullmatch(namespace) or not is_digest(digest):
        raise ValueError("A recording ID needs an adapter namespace and an opaque digest.")
    return f"{namespace}:{digest}"


def recording_digest(value: object, *, namespace: str | None = None) -> str | None:
    if isinstance(value, str):
        source, _, digest = value.partition(":")
        if _NAMESPACE.fullmatch(source) and is_digest(digest) and (namespace is None or source == namespace):
            return digest
    return None


def is_recording_id(value: object) -> bool:
    return recording_digest(value) is not None


def search_terms(query: str) -> list[str]:
    if (not isinstance(query, str) or not 1 <= len(query) <= 160
            or any(ord(char) < 32 or ord(char) == 127 for char in query)):
        raise ValueError("Use 1 to 160 characters of catalog search text.")
    terms = list(dict.fromkeys(term.strip() for term in query.split(";") if term.strip()))
    if not 1 <= len(terms) <= 4:
        raise ValueError("Use one to four searches, separated by semicolons.")
    return terms


class CatalogTemporarilyUnavailable(PlaybackError):
    """The adapter confirmed a retryable failure of metadata-only catalog work."""


class CatalogBackend(Protocol):
    """Read-only catalog discovery. A connection is the adapter's worker context.

    Folder snapshots contain an opaque digest `id` and display `name`.
    Selection rows contain exact `id` (selection digest), `artist`, and,
    when requested, a normalized `metadata` recording. A missing row is None.
    Metadata needs id, title, artist, bpm and engine.selection_id/folder_id.
    Include key and camelot when known. The namespaced id must carry the
    same digest as selection_id. Reject a mixed snapshot if scope or identity
    changes, and keep provider credentials and locators private.
    """

    settle_seconds: float

    def validate_query(self, query: str) -> None: ...
    def keywords(self, *values: str) -> str | None: ...
    def folder(self, connection) -> dict: ...
    def selected(self, connection, include_details: bool = False) -> dict | None: ...
    def search(self, connection, query: str, *, send) -> None: ...
    def reset(self, connection, *, send) -> None: ...
    def advance(self, connection, amount: int, *, send) -> None: ...
    def count(self, connection, *, query) -> int: ...
    def linked_reference(self, lead: dict) -> tuple[str, str] | None:
        """Return an independently corroborated provider reference if available."""
        return None


class RecordingLoader(Protocol):
    """Bridge from opaque recording identity to safe transport operations.

    A restoration handle and load-target lease are adapter-private. Guarded
    dispatch sends one load into a paused deck with an exact scope/identity
    check. It must invoke `before_dispatch` only after those checks. An uncertain
    load is never retried. Load methods return sent/verified booleans. For
    verified=True the adapter has confirmed the exact recording on the
    paused target. A loaded recording is not proof of full playable audio.

    Adapters may advertise `supports_scoped_load = True` and accept `dispatch`
    on both load methods. Use it for the final Load operation after
    `before_dispatch`. Keep confirmation waits and private cleanup separate.

    Adapters advertising `supports_guarded_occupant = True` accept
    `expected_occupant` or `require_empty` on `load_restored`. The native
    Load guard requires the exact failed recording or an empty, paused deck.

    Adapters advertising `supports_atomic_target = True` accept a paused
    target from `paused_target` as `atomic_target` on `load_restored`. They
    require the same occupant (or empty deck) and paused state in the native
    Load action, without requiring a stream error.

    Adapters may also advertise `supports_exact_automatic_preparation = True`.
    Their `automatic_preparation_handle(track)` performs a bounded in-memory
    lookup for a verified restoration handle before any spare deck is claimed.
    An absent handle defers the automatic candidate without a browser Load.

    Adapters can expose `atomic_rolling_owner(track, scope)` for verified
    provider recordings. Their `load_restored` accepts `rolling_owner` as the
    outgoing deck and identity. Load requires that pair, route, and scope in
    the same native operation as the paused-target check.
    """

    namespace: str

    def find(self, digest: str): ...
    def paused_target(self, connection, deck: int): ...
    def load_selected(self, connection, deck: int, digest: str, scope: str, *, wait, before_dispatch) -> dict: ...
    def load_restored(self, connection, deck: int, handle, digest: str, scope: str, target, *, wait,
                      before_dispatch) -> dict: ...
    def dispatch_selected(self, connection, deck: int, digest: str, scope: str, *, before_dispatch): ...
    def dispatch_restored(self, connection, deck: int, handle, digest: str, scope: str, target, *, before_dispatch): ...


class LoadCleanupUnconfirmed(PlaybackError):
    """Load-related private state could not be confirmed cleared. Never replay."""


class DiscoveryHints(Protocol):
    """Optional background metadata recommendations. Never grants a load."""

    enabled: bool

    def hints(self, state, order, style, neighbors, *, activity=None, searched=()) -> Iterable[dict]: ...


class NoDiscovery:
    """A quiet default for applications that only search their catalog."""

    enabled = False

    def hints(self, state, order, style, neighbors, *, activity=None, searched=()):
        return ()
