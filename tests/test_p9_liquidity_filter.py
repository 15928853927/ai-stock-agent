"""
test_p9_liquidity_filter.py — 小市值层成交额/流动性过滤单测（离线）
"""
from __future__ import annotations

import copy
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.algorithm import small_cap, universe_fetch  # noqa: E402


def _base_rules() -> dict:
    return json.loads((BASE_DIR / "config" / "rules.json").read_text(encoding="utf-8"))


def _stock(code: str, **kw) -> dict:
    s = {
        "code": code, "name": f"N-{code}", "last": 10.0, "market_cap": 2_000_000_000.0,
        "net_profit_ttm": 150_000_000.0, "pb": 1.5, "listed_years": 5.0,
        "is_st": False, "is_suspended": False,
        "avg_amount_20d": 80_000_000.0, "avg_turnover_20d": 0.02, "liquidity_days": 20,
    }
    s.update(kw)
    return s


class TestLiquidityFilterConfig(unittest.TestCase):
    def test_rules_have_liquidity_thresholds(self):
        rc = _base_rules()["small_cap"]
        liq = rc.get("liquidity_filter") or {}
        self.assertTrue(liq.get("enabled"))
        self.assertEqual(liq.get("window_days"), 20)
        self.assertEqual(liq.get("min_days"), 15)
        self.assertEqual(liq.get("min_avg_amount"), 50_000_000)
        self.assertEqual(liq.get("min_avg_turnover"), 0.01)


class TestFilterCandidatesLiquidity(unittest.TestCase):
    def test_filters_low_amount_low_turnover_and_missing(self):
        rules = _base_rules()
        stocks = [
            _stock("ok"),
            _stock("low_amt", avg_amount_20d=20_000_000.0),
            _stock("low_turn", avg_turnover_20d=0.005),
            _stock("few_days", liquidity_days=10),
            _stock("no_liq", avg_amount_20d=None),
        ]
        passed, filtered = small_cap.filter_candidates(stocks, rules)
        self.assertEqual([s["code"] for s in passed], ["ok"])
        reasons = {x["code"]: x["reason"] for x in filtered}
        self.assertIn("20日日均成交额不足", reasons["low_amt"])
        self.assertIn("20日日均换手率不足", reasons["low_turn"])
        self.assertIn("流动性数据不足", reasons["few_days"])
        self.assertIn("流动性数据不足", reasons["no_liq"])

    def test_disabled_liquidity_keeps_old_behavior(self):
        rules = copy.deepcopy(_base_rules())
        rules["small_cap"]["liquidity_filter"]["enabled"] = False
        stocks = [_stock("low_amt", avg_amount_20d=20_000_000.0)]
        passed, filtered = small_cap.filter_candidates(stocks, rules)
        self.assertEqual([s["code"] for s in passed], ["low_amt"])
        self.assertEqual(filtered, [])


class TestLiquidityMetricsLoader(unittest.TestCase):
    def test_load_avg_amount_and_days_asof(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "tdx.db"
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE daily_adj (code TEXT, trade_date TEXT, amount REAL)")
            rows = []
            for d, amt in (("2026-12-23", 10e6), ("2026-12-24", 20e6), ("2026-12-25", 30e6)):
                rows.append(("sh600001", d, amt))
                rows.append(("sh600002", d, 5e6))
            conn.executemany("INSERT INTO daily_adj VALUES (?,?,?)", rows)
            conn.commit()
            conn.close()
            m = universe_fetch._load_liquidity_metrics(
                ["sh600001", "sh600002"], "2026-12-24", window_days=2, tdx_db=db)
            self.assertEqual(m["sh600001"]["days"], 2)
            self.assertAlmostEqual(m["sh600001"]["avg_amount"], 15e6, places=2)
            self.assertEqual(m["sh600002"]["days"], 2)
            self.assertNotIn("sh600003", m)

    def test_old_cache_without_liquidity_is_rebuilt(self):
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td) / "market_snapshot.json"
            from datetime import datetime
            cache.write_text(json.dumps({
                "fetched_at": datetime.now().isoformat(timespec="seconds"),
                "ref_trade_date": "2026-12-25",
                "stocks": [{"code": "sh600001", "name": "旧缓存"}],
            }, ensure_ascii=False), encoding="utf-8")
            orig = universe_fetch.CACHE_PATH
            universe_fetch.CACHE_PATH = cache
            try:
                stocks, meta = universe_fetch._read_cache()
                if universe_fetch._liquidity_configured():
                    self.assertIsNone(stocks)
                    self.assertIsNone(meta)
            finally:
                universe_fetch.CACHE_PATH = orig


if __name__ == "__main__":
    unittest.main()
