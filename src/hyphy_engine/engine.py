"""Compose an embedded Hyphy Engine session with application-supplied adapters."""
from threading import Lock

from hyphy_engine.analysis import AnalysisBackend
from hyphy_engine.catalog import CatalogBackend, DiscoveryHints, RecordingLoader
from hyphy_engine.playback import PlaybackBackend
from hyphy_engine.vdj_session import DJSession


def create_session(
    *,
    playback: PlaybackBackend,
    catalog: CatalogBackend,
    loader: RecordingLoader,
    analysis: AnalysisBackend | None = None,
    discovery: DiscoveryHints | None = None,
    control_lock=None,
    availability=None,
    crate=None,
    archive=None,
) -> DJSession:
    """Create an idle session without opening a connection or starting a worker.

    By default the crate and availability state live in memory. Reuse a
    control lock across sessions that share the same playback software.
    The application owns the adapters and any stores it supplies.
    """
    if playback is None or catalog is None or loader is None:
        raise ValueError("Supply playback, catalog, and recording loader adapters.")
    return DJSession(
        control_lock if control_lock is not None else Lock(),
        playback=playback,
        catalog=catalog,
        loader=loader,
        analysis=analysis,
        discovery=discovery,
        availability=availability,
        crate=crate,
        archive=archive,
    )
