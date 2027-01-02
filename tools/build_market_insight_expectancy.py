"""Build forward-return expectancy for Fire Eye (火眼金睛) events.

For every deduplicated event episode this computes the next-trading-day open
to 1/3/5-day close return, relative to the cross-sectional mean of same-level
Shenwan indices, and aggregates the results into
``market_insight_expectancy``.

Usage (from the quantFinance project root):

  python tools/build_market_insight_expectancy.py --dry-run
  python tools/build_market_insight_expectancy.py --apply
  python tools/build_market_insight_expectancy.py --apply --start-date 20261201
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from services.market_insight_expectancy import build_market_insight_expectancy  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Build Fire Eye event forward-return expectancy.")
    parser.add_argument("--start-date", help="Inclusive event start date, YYYYMMDD or YYYY-MM-DD.")
    parser.add_argument("--end-date", help="Inclusive event end date, YYYYMMDD or YYYY-MM-DD.")
    parser.add_argument("--dry-run", action="store_true", help="Compute in memory without writing.")
    parser.add_argument("--apply", action="store_true", help="Write returns and expectancy collections.")
    args = parser.parse_args()

    if args.dry_run and args.apply:
        parser.error("--dry-run and --apply cannot be used together")
    if not args.dry_run and not args.apply:
        parser.error("choose either --dry-run or --apply")

    result = build_market_insight_expectancy(
        start_date=args.start_date,
        end_date=args.end_date,
        apply=bool(args.apply),
    )
    expectancy = result.pop("expectancy", [])
    summary = {
        **result,
        "top_expectancy": expectancy[:20],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
