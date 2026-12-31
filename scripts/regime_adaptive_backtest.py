"""
regime_adaptive_backtest.py — 运行市场状态自适应历史回测（本地 tdx.db 离线日线）并输出报告。

用法:
  python scripts/regime_adaptive_backtest.py --start 2024-01-02 --end 2026-12-28 --universe 250
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.strategy import regime_backtest  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="波段策略市场状态自适应历史回测")
    ap.add_argument("--start", default="2024-01-02")
    ap.add_argument("--end", default="2026-12-28")
    ap.add_argument("--universe", type=int, default=250)
    ap.add_argument("--rebalance-days", type=int, default=5)
    ap.add_argument("--max-positions", type=int, default=2)
    ap.add_argument("--out-dir", default=None)
    args = ap.parse_args()
    res = regime_backtest.run_backtest(
        start_date=args.start, end_date=args.end, universe_size=args.universe,
        rebalance_days=args.rebalance_days, max_positions=args.max_positions)
    out_dir = Path(args.out_dir) if args.out_dir else BASE_DIR / "data" / "research"
    out_dir.mkdir(parents=True, exist_ok=True)
    jpath = out_dir / f"regime_adaptive_backtest_{args.end}.json"
    mpath = out_dir / f"regime_adaptive_backtest_{args.end}.md"
    jpath.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    mpath.write_text(regime_backtest.render_markdown(res), encoding="utf-8")
    print(json.dumps({
        "json": str(jpath), "md": str(mpath),
        "baseline": res["baseline"]["metrics"],
        "adaptive": res["adaptive"]["metrics"],
        "benchmark_hs300": res["benchmark_hs300"].get("metrics"),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
