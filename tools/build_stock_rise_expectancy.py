"""Build conditional forward-return expectancy for stocks that have risen.

See ``services/stock_rise_expectancy.py``. Run from the quantFinance root:

  python tools/build_stock_rise_expectancy.py --dry-run
  python tools/build_stock_rise_expectancy.py --apply
  python tools/build_stock_rise_expectancy.py --apply --start-date 20261201
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from services.stock_rise_expectancy import build_stock_rise_expectancy  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Build stock rise conditional expectancy.")
    parser.add_argument("--start-date", help="Inclusive start, YYYYMMDD or YYYY-MM-DD.")
    parser.add_argument("--end-date", help="Inclusive end, YYYYMMDD or YYYY-MM-DD.")
    parser.add_argument("--dry-run", action="store_true", help="Compute without writing.")
    parser.add_argument("--apply", action="store_true", help="Write the expectancy collection.")
    args = parser.parse_args()

    if args.dry_run and args.apply:
        parser.error("--dry-run and --apply cannot be used together")
    if not args.dry_run and not args.apply:
        parser.error("choose either --dry-run or --apply")

    result = build_stock_rise_expectancy(
        start_date=args.start_date,
        end_date=args.end_date,
        apply=bool(args.apply),
    )
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
