#!/usr/bin/env python3
"""Compare synthetic fixture endurance from two saved corpora."""

import argparse
import hashlib
import json
from pathlib import Path

from hyphy_engine.fixture_endurance import compare_fixture_corpora


def corpus_rows(stream, digest):
    for line in stream:
        digest.update(line)
        if line.strip():
            yield json.loads(line)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('cases',type=Path,help='original fixture case contract JSON')
    parser.add_argument('baseline',type=Path,help='baseline fixture result JSONL')
    parser.add_argument('candidate',type=Path,help='candidate fixture result JSONL')
    options = parser.parse_args()
    try:
        contract = options.cases.read_bytes()
        old_hash, new_hash = hashlib.sha256(),hashlib.sha256()
        with options.baseline.open('rb') as before, options.candidate.open('rb') as after:
            result = compare_fixture_corpora(json.loads(contract)['cases'],
                corpus_rows(before,old_hash),corpus_rows(after,new_hash))
        result['inputSHA256'] = {'contract':hashlib.sha256(contract).hexdigest(),
                                 'baseline':old_hash.hexdigest(),'candidate':new_hash.hexdigest()}
    except (AttributeError, KeyError, OSError, OverflowError, TypeError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(result,indent=2,sort_keys=True,allow_nan=False))
    return int(any(row['before']=='pass' and row['after']=='fail'
                   for row in result['changedEnduranceStatuses']))


if __name__=='__main__':
    raise SystemExit(main())
