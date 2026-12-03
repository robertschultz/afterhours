"""Optional local contributor evidence for autonomous catalog ranking."""

from collections import Counter
from dataclasses import dataclass
import json
import os
from pathlib import Path
import stat
from threading import Lock
from types import MappingProxyType

from hyphy_engine.native_sources import exact_native_catalog_reference


MAX_EVIDENCE_BYTES = 524_288


def exact_ref(track):
    return exact_native_catalog_reference(track.get('id'), track.get('catalog'))


@dataclass(frozen=True)
class ContributorCredits:
    by_recording: MappingProxyType
    appearance_penalty: float
    max_penalty: float

    def exposure(self, tracks):
        return Counter(contributor for row in tracks for contributor in self.by_recording.get(exact_ref(row), ()))

    def penalty(self, ref, exposure):
        count = max((exposure[contributor] for contributor in self.by_recording.get(ref, ())), default=0)
        return min(self.max_penalty, self.appearance_penalty * count)

    def for_curator(self, order, references):
        """Map verified history to the Curator's exact public references, if different."""
        sources = {}
        for track, ref in zip(order, references, strict=True):
            sources.setdefault(ref, set()).add(exact_ref(track))
        evidence = {ref: roles for ref, roles in self.by_recording.items() if ref not in sources}
        for ref, native_refs in sources.items():
            if len(native_refs) != 1:
                continue
            native = next(iter(native_refs))
            if native and (ref == native or ref[0] != native[0]) and (roles := self.by_recording.get(native)):
                evidence[ref] = roles
        return evidence


EMPTY_CONTRIBUTORS = ContributorCredits(MappingProxyType({}), 0, 0)


class ContributorCreditCache:
    def __init__(self, path):
        self.path = Path(path) if path else None
        self.current = EMPTY_CONTRIBUTORS
        self._signature = None
        self._lock = Lock()

    def refresh(self):
        """Read a changed evidence file only on a discovery worker."""
        if self.path is None:
            return self.current
        with self._lock:
            try:
                fd = os.open(self.path.expanduser(), os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
                with os.fdopen(fd, 'rb') as stream:
                    info = os.fstat(stream.fileno())
                    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                            or info.st_mode & 0o022 or info.st_size > MAX_EVIDENCE_BYTES):
                        raise ValueError('Unsafe contributor evidence file.')
                    signature = info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size
                    if signature == self._signature:
                        return self.current
                    data = stream.read(MAX_EVIDENCE_BYTES + 1)
                if len(data) > MAX_EVIDENCE_BYTES:
                    raise ValueError('Contributor evidence file is too large.')
                from hyphy_curator.contributor_evidence import read_contributor_evidence
                from hyphy_curator.curation import CONTRIBUTOR_APPEARANCE_PENALTY, CONTRIBUTOR_MAX_PENALTY

                evidence = read_contributor_evidence(json.loads(data))
                self.current = ContributorCredits(MappingProxyType(evidence), CONTRIBUTOR_APPEARANCE_PENALTY,
                                                  CONTRIBUTOR_MAX_PENALTY)
                self._signature = signature
            except (OSError, ImportError, UnicodeError, ValueError, RuntimeError):
                self.current, self._signature = EMPTY_CONTRIBUTORS, None
            return self.current
