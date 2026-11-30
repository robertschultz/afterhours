#!/usr/bin/env python3
"""Measure PCM around an already recorded, verified native handoff."""

import argparse
import json
from pathlib import Path
import wave

from hyphy_engine.native_mix_evidence import measure_native_handoff


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('evidence_dir', type=Path,
                        help='Run directory with the owned handoff WAV, capture manifest and transition evidence')
    options = parser.parse_args()
    root = options.evidence_dir
    try:
        manifest = json.loads((root / 'owned-handoff-private.json').read_text())
        with (root / 'transition-evidence.jsonl').open() as source:
            capture = measure_native_handoff(manifest, root / 'owned-handoff-private.wav',
                                             (json.loads(line) for line in source if line.strip()))
    except (EOFError, KeyError, OSError, TypeError, ValueError, wave.Error) as error:
        parser.error(str(error))
    print(json.dumps(capture, indent=2, allow_nan=False))


if __name__ == '__main__':
    main()
