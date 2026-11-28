"""Locations for packaged assets and local Afterhours state."""

import os
import stat
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent
SHARED_WEB = PACKAGE_ROOT / "web"


def data_root():
    configured = os.environ.get("AFTERHOURS_DATA_ROOT")
    if configured:
        return Path(configured).expanduser().resolve()
    xdg_data = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share"
    return (Path(xdg_data).expanduser() / "afterhours").resolve()


def analysis_reports():
    configured = os.environ.get("AFTERHOURS_ANALYSIS_REPORTS_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    return data_root() / ".runtime/audio-analysis"


def provider_config_lines(root):
    """Read the optional per-user settings through one bounded file descriptor."""
    limit = 65536
    try:
        fd = os.open(Path(root) / ".env.local", os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o022 or info.st_size > limit):
                return []
            data = stream.read(limit + 1)
        return data.decode("utf-8").splitlines() if len(data) <= limit else []
    except (OSError, UnicodeError):
        return []
