"""
collect_intraday.py — 竞价/尾盘盘中快照采集入口

用法:
  python scripts/collect_intraday.py --strategy auction_momentum
  python scripts/collect_intraday.py --strategy tail_1430
  python scripts/collect_intraday.py --strategy all --allow-out-of-window --trade-date 2026-12-28
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.data.intraday_collector import collect_snapshot  # noqa: E402
from src.strategy.schema import STRATEGY_IDS, iso_now  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="采集竞价/尾盘盘中快照")
    ap.add_argument("--strategy", choices=list(STRATEGY_IDS) + ["all"], default="all")
    ap.add_argument("--trade-date", default=None, help="YYYY-MM-DD，默认今天")
    ap.add_argument("--as-of", default=None, help="ISO 时间，默认当前")
    ap.add_argument("--allow-out-of-window", action="store_true",
                    help="盘后离线模拟显式放行（会标记 offline_simulation）")
    ap.add_argument("--limit", type=int, default=0, help="仅采集前 N 只（调试用）")
    args = ap.parse_args()
    tds = list(STRATEGY_IDS) if args.strategy == "all" else [args.strategy]
    as_of = args.as_of or iso_now()
    trade_date = args.trade_date or as_of[:10]
    out = {}
    for sid in tds:
        summary = collect_snapshot(sid, trade_date=trade_date, as_of=as_of,
                                   allow_out_of_window=args.allow_out_of_window,
                                   codes=None if not args.limit else None)
        out[sid] = {k: v for k, v in summary.items() if k != "rows"}
        print(f"[collect] {sid}: requested={summary['requested']} collected={summary['collected']} "
              f"coverage={summary['coverage']:.1%} phase={summary['session_phase']}")
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
