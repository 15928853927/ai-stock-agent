"""
run_strategy.py — 运行竞价/尾盘策略并落盘（独立产物，不覆盖 rebalance_plan.json）

用法:
  python scripts/run_strategy.py --strategy all --trade-date 2026-12-28 --as-of ... --offline-simulation
  python scripts/run_strategy.py --strategy auction_momentum --snapshot-file data/state/intraday/....jsonl
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.data.intraday_collector import load_snapshot, load_snapshot_meta  # noqa: E402
from src.strategy.runner import load_snapshot_file, run_strategy  # noqa: E402
from src.strategy.schema import STRATEGY_IDS, iso_now, load_latest_plan  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="运行竞价/尾盘选股策略")
    ap.add_argument("--strategy", choices=list(STRATEGY_IDS) + ["all"], default="all")
    ap.add_argument("--trade-date", required=True)
    ap.add_argument("--as-of", default=None)
    ap.add_argument("--snapshot-file", default=None)
    ap.add_argument("--offline-simulation", action="store_true")
    ap.add_argument("--no-persist", action="store_true")
    args = ap.parse_args()
    tds = list(STRATEGY_IDS) if args.strategy == "all" else [args.strategy]
    as_of = args.as_of or iso_now()
    summary = {}
    for sid in tds:
        if args.snapshot_file:
            snaps = load_snapshot_file(args.snapshot_file)
            requested = len(snaps)
        else:
            snaps = load_snapshot(sid, args.trade_date)
            meta = load_snapshot_meta(sid, args.trade_date)
            requested = int(meta.get("requested") or len(snaps))
        plan = run_strategy(
            sid, snapshots=snaps, trade_date=args.trade_date, as_of=as_of,
            requested_count=requested, persist=not args.no_persist,
            session_phase="offline_simulation" if args.offline_simulation else "live_intraday",
            snapshot_source="file_offline_sim" if args.offline_simulation else "live_collector")
        summary[sid] = {
            "status": plan.get("status"), "candidates": len(plan.get("candidates") or []),
            "coverage": (plan.get("data_quality") or {}).get("coverage"),
            "version": (plan.get("evolution") or {}).get("version"),
            "warnings": plan.get("warnings"),
        }
        print(f"[run] {sid}: status={plan.get('status')} candidates={len(plan.get('candidates') or [])} "
              f"coverage={(plan.get('data_quality') or {}).get('coverage')} "
              f"version={(plan.get('evolution') or {}).get('version')}")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
