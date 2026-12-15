"""python -m committee replay <dataset.jsonl> [--test-start ISO] [--freeze FILE] [--out DIR]
python -m committee freeze <FILE> --test-start ISO

Simulation only: no keys, no wallets, no orders."""
from __future__ import annotations

import argparse
import json
import sys

from committee.config import DEFAULT, freeze
from committee.dashboard import write
from committee.replay import load_rows, replay


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="committee")
    sub = parser.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("replay")
    r.add_argument("dataset")
    r.add_argument("--test-start")
    r.add_argument("--freeze")
    r.add_argument("--capital", type=float, default=10_000.0)
    r.add_argument("--out", default="reports/committee")
    f = sub.add_parser("freeze")
    f.add_argument("file")
    f.add_argument("--test-start", required=True)
    args = parser.parse_args(argv)
    if args.cmd == "freeze":
        print(json.dumps(freeze(DEFAULT, args.file, frozen_before=args.test_start), indent=2))
        return 0
    report = replay(load_rows(args.dataset), capital=args.capital, test_period_start=args.test_start,
                    freeze_file=args.freeze)
    paths = write(report, args.out)
    summary = {p: {k: {m: v for m, v in s.items() if m != "decisions"} if isinstance(s, dict) else None
                   for k, s in e.items() if k != "decisions"} for p, e in report["periods"].items()}
    print(json.dumps({"disclosures": report["disclosures"], "summary": summary,
                      "files": [str(p) for p in paths]}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
