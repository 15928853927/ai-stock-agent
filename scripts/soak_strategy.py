"""
soak_strategy.py — 策略引擎/产物/进化的加速稳定性压测（非真实 72 小时墙钟等待）

用法: python scripts/soak_strategy.py --cycles 500
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.strategy import auction_momentum, evolution, runner, schema, tail_1430  # noqa: E402
from src.strategy import features as feat_mod  # noqa: E402

CN = timezone(timedelta(hours=8))


def _bars():
    return [
        {"trade_date": "2026-12-23", "open": 8.4, "high": 8.6, "low": 8.3, "close": 8.5,
         "pre_close": 8.4, "pct_chg": 1.19, "volume": 80_000_000.0, "amount": 700_000_000.0},
        {"trade_date": "2026-12-24", "open": 8.55, "high": 9.35, "low": 8.5, "close": 9.35,
         "pre_close": 8.5, "pct_chg": 10.0, "volume": 90_000_000.0, "amount": 850_000_000.0},
        {"trade_date": "2026-12-25", "open": 9.4, "high": 10.0, "low": 9.3, "close": 10.0,
         "pre_close": 9.09, "pct_chg": 10.01, "volume": 100_000_000.0, "amount": 1_000_000_000.0},
    ]


def _snap(price, vol, strength=None):
    d = {"code": "sh600001", "name": "压测股份", "price": price, "pre_close": 10.0,
         "open": 10.0, "high": 10.6, "low": 9.9, "volume": vol,
         "amount": 315_000_000.0, "turnover": 0.05, "float_mv": 5_500_000_000.0,
         "change_pct": price / 10.0 - 1.0, "vwap": 10.2, "is_st": False,
         "timestamp": "2026-12-28T09:24:30+08:00"}
    if strength is not None:
        d["strength"] = strength
    return d


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cycles", type=int, default=500)
    args = ap.parse_args()
    rules = feat_mod.load_rules()
    failures = []
    latencies = []
    with tempfile.TemporaryDirectory() as td:
        db = Path(td) / "soak_evo.db"
        root = Path(td)
        for i in range(args.cycles):
            t0 = time.perf_counter()
            try:
                snap = _snap(10.3, 12_000_000.0, strength=0.8) if i % 2 == 0 else _snap(10.5, 300_000_000.0)
                p1 = auction_momentum.run(
                    [snap], trade_date="2026-12-28", as_of="2026-12-28T09:24:30+08:00",
                    rules=rules, daily_bars={"sh600001": _bars()},
                    universe_meta={"sh600001": {"name": "压测股份", "listed_years": 5.0}},
                    symbol_meta={"sh600001": {"board": "sh_main", "first_date": "2020-01-01"}},
                    now=datetime(2026, 12, 28, 9, 24, 40, tzinfo=CN), requested_count=1)
                p2 = tail_1430.run(
                    [_snap(10.5, 300_000_000.0)], trade_date="2026-12-28",
                    as_of="2026-12-28T14:30:00+08:00", rules=rules,
                    daily_bars={"sh600001": _bars()},
                    universe_meta={"sh600001": {"name": "压测股份", "listed_years": 5.0}},
                    symbol_meta={"sh600001": {"board": "sh_main", "first_date": "2020-01-01"}},
                    now=datetime(2026, 12, 28, 14, 30, 5, tzinfo=CN), requested_count=1)
                for p in (p1, p2):
                    errs = schema.validate_plan(p)
                    if errs:
                        failures.append({"cycle": i, "errors": errs[:3]})
                # 每 50 轮验证一次落盘与进化状态读取
                if i % 50 == 0:
                    plan = runner.run_strategy(
                        "auction_momentum", snapshots=[_snap(10.3, 12_000_000.0, strength=0.8)],
                        trade_date=f"2026-12-28", as_of="2026-12-28T09:24:30+08:00",
                        rules=rules, db_path=db, base_dir=root,
                        daily_bars={"sh600001": _bars()},
                        universe_meta={"sh600001": {"name": "压测股份", "listed_years": 5.0}},
                        symbol_meta={"sh600001": {"board": "sh_main", "first_date": "2020-01-01"}},
                        now=datetime(2026, 12, 28, 9, 24, 40, tzinfo=CN),
                        requested_count=1, session_phase="offline_simulation")
                    schema.load_latest_plan("auction_momentum", root)
                    evolution.StrategyEvolution(db_path=db, rules=rules).status("auction_momentum")
            except Exception as e:
                failures.append({"cycle": i, "error": f"{type(e).__name__}: {e}"})
            latencies.append((time.perf_counter() - t0) * 1000)
    latencies.sort()
    out = {
        "cycles": args.cycles,
        "failures": len(failures),
        "failure_samples": failures[:5],
        "latency_ms": {"avg": round(sum(latencies) / max(1, len(latencies)), 3),
                       "p95": round(latencies[int(len(latencies) * 0.95) - 1] if latencies else 0, 3),
                       "max": round(max(latencies) if latencies else 0, 3)},
        "passed": len(failures) == 0,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if out["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
