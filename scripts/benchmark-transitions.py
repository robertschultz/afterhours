#!/usr/bin/env python3
"""Render an offline, matched Hyphy Engine handoff benchmark."""
import argparse
from pathlib import Path

from hyphy_engine.transition_benchmark import ARMS, run


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path, help='A new directory for WAVs and comparison.json')
    parser.add_argument('--arm', action='append', choices=ARMS,
                        help='Repeat for individual benchmark arms. All run by default.')
    args = parser.parse_args()
    options = {'arms': tuple(dict.fromkeys(args.arm))} if args.arm else {}
    run(args.output, **options)
    print(args.output / 'comparison.json')


if __name__ == '__main__':
    main()
