"""
evaluate_outcomes.py — 结算 T+1/T+3 结果并自动触发策略进化（无人工触发调参）

用法: python scripts/evaluate_outcomes.py [--trade-date YYYY-MM-DD]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.strategy.evolution import StrategyEvolution  # noqa: E402
from src.strategy.schema import STRATEGY_IDS  # noqa: E402
from src.strategy.self_eval import settle_pending_outcomes  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="结算策略信号结果并自动进化")
    ap.add_argument("--trade-date", default=None, help="截止日期（默认本地最新日线日期）")
    args = ap.parse_args()
    evo = StrategyEvolution()
    events = []
    for sid in STRATEGY_IDS:
        evo.ensure_strategy(sid)
        events.extend(settle_pending_outcomes(evo, sid, as_of_date=args.trade_date))
    print(json.dumps(events, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
