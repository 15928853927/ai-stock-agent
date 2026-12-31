"""
daily_self_evaluate.py — 每日行情分析 + 系统自我评价 + 自动改进动作报告

用法: python scripts/daily_self_evaluate.py [--trade-date YYYY-MM-DD] [--no-settle]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.strategy.self_eval import run_daily_self_eval  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="每日自我评价与进化报告")
    ap.add_argument("--trade-date", default=None)
    ap.add_argument("--no-settle", action="store_true")
    args = ap.parse_args()
    rep = run_daily_self_eval(args.trade_date, settle=not args.no_settle)
    print(f"system_score={rep['system_score']} trade_date={rep['trade_date']} "
          f"gaps={len(rep['gaps'])} actions={len(rep['improvement_actions'])}")
    print(json.dumps(rep.get("_paths") or {}, ensure_ascii=False))
    print(json.dumps({sid: {k: r.get(k) for k in ("plan_status", "candidate_count", "score")}
                      for sid, r in rep["strategy_results"].items()}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
