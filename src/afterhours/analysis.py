"""Contracts for paused-deck analysis and waveform evidence."""
from typing import Any, Callable, Protocol


class AnalysisBackend(Protocol):
    """Supply the evidence consumed by the measured cue planner.

    Implementations must verify exact recording identity and paused deck
    isolation before scanning. Feature and waveform reports belong to the same
    verified decode. Missing evidence must be reported as unavailable.
    """

    def track_analysis(self, tracks: list[dict[str, Any]]) -> dict[str, Any]: ...

    def read_features(self, track_id: str) -> tuple[dict[str, Any], str] | None:
        """Return validated features and their digest for this exact recording."""

    def verified_waveform(self, track_id: str, duration: float | None,
                          report_digest: str | None) -> dict[str, Any] | None: ...

    def scan_track(self, connection: Any, track: dict[str, Any],
                   sound_end: float | None, *, check: Callable[[], None],
                   wait: Callable[[float], None]) -> Any: ...

    def scan_waveform(self, connection: Any, track: dict[str, Any],
                      evidence: dict[str, Any], *, check: Callable[[], None],
                      wait: Callable[[float], None]) -> Any: ...
