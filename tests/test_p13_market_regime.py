"""
test_p13_market_regime.py — 市场环境评价：只降仓提示、不否决候选
"""
from __future__ import annotations

import json
import sys
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.strategy import budget, market_regime, tail_1430  # noqa: E402

CN = timezone(timedelta(hours=8))


def _rules() -> dict:
    return json.loads((BASE_DIR / "config" / "rules.json").read_text(encoding="utf-8"))


def _bars():
    return {"sh600001": [
        {"trade_date": "2026-12-23", "open": 9.0, "high": 9.4, "low": 8.9, "close": 9.2,
         "pre_close": 9.0, "pct_chg": 2.2, "volume": 150_000_000.0, "amount": 150_000_000.0},
        {"trade_date": "2026-12-24", "open": 9.25, "high": 9.6, "low": 9.1, "close": 9.4,
         "pre_close": 9.2, "pct_chg": 2.2, "volume": 160_000_000.0, "amount": 160_000_000.0},
        {"trade_date": "2026-12-25", "open": 9.45, "high": 9.8, "low": 9.4, "close": 9.75,
         "pre_close": 9.4, "pct_chg": 3.7, "volume": 170_000_000.0, "amount": 170_000_000.0},
    ]}


def _good_snap(**kw):
    row = {"code": "sh600001", "name": "尾盘股份", "price": 10.5, "pre_close": 10.0,
           "open": 10.0, "high": 10.6, "low": 9.9, "volume": 300_000_000.0,
           "amount": 315_000_000.0, "turnover": 0.05, "float_mv": 5_500_000_000.0,
           "change_pct": 0.05, "vwap": 10.2, "volume_ratio": 1.8, "is_st": False,
           "timestamp": "2026-12-28T14:30:00+08:00"}
    row.update(kw)
    return row


def _filler(code: str, chg: float) -> dict:
    # 仅用于市场宽度统计；其他字段缺失会被策略硬过滤，不影响候选非否决测试
    return {"code": code, "name": "弱势股", "price": round(10.0 * (1 + chg), 2),
            "pre_close": 10.0, "change_pct": chg, "is_st": False,
            "timestamp": "2026-12-28T14:30:00+08:00"}


class TestMarketRegimeEvaluation(unittest.TestCase):
    def test_weak_market_is_risk_off_but_never_veto(self):
        rows = [_filler(f"sh60{i:04d}", -0.06) for i in range(8)]
        rows.append(_good_snap())
        ev = market_regime.evaluate_market_rows(rows, _rules())
        self.assertEqual(ev["label"], "risk_off")
        self.assertFalse(ev["veto"])
        self.assertLess(ev["exposure_multiplier"], 1.0)
        self.assertGreaterEqual(ev["exposure_multiplier"], 0.30)
        self.assertLess(ev["breadth"], 0.35)
        self.assertTrue(ev["reasons"])

    def test_strong_market_is_risk_on(self):
        rows = [_filler(f"sh60{i:04d}", 0.04) for i in range(8)]
        rows.append(_good_snap())
        ev = market_regime.evaluate_market_rows(rows, _rules())
        self.assertEqual(ev["label"], "risk_on")
        self.assertEqual(ev["exposure_multiplier"], 1.0)
        self.assertFalse(ev["veto"])

    def test_evaluate_from_summary_weak(self):
        ev = market_regime.evaluate_from_summary(
            {"breadth": 0.1361, "up_count": 710, "down_count": 4450, "total_count": 5217,
             "limit_up_count": 34, "limit_down_count": 133, "sh_index_pct_chg": -0.00725},
            _rules())
        self.assertEqual(ev["label"], "risk_off")
        self.assertFalse(ev["veto"])
        self.assertEqual(ev["exposure_multiplier"], 0.60)


class TestNonVetoPositionSizing(unittest.TestCase):
    def test_budget_reduces_qty_but_keeps_candidate(self):
        rules = _rules()
        cands = [{"code": "sh600001", "name": "A", "score": 0.9, "reference_price": 10.5}]
        full, info_full = budget.allocate_positions(cands, rules, "tail_1430")
        low, info_low = budget.allocate_positions(cands, rules, "tail_1430",
                                                  market_multiplier=0.60)
        self.assertEqual(len(full), 1)
        self.assertEqual(len(low), 1)
        self.assertLess(low[0]["suggested_qty"], full[0]["suggested_qty"])
        self.assertLess(low[0]["position_weight"], full[0]["position_weight"])
        self.assertTrue(low[0].get("below_min_order_amount"))
        self.assertGreaterEqual(low[0]["suggested_qty"], 100)
        self.assertEqual(low[0]["suggested_qty"] % 100, 0)
        self.assertFalse(info_low.get("veto", False))
        self.assertAlmostEqual(info_low["effective_room"], info_low["base_strategy_room"] * 0.6, places=5)

    def test_engine_keeps_candidate_in_risk_off_market(self):
        rules = _rules()
        def run(market_rows):
            return tail_1430.run(
                market_rows, trade_date="2026-12-28", as_of="2026-12-28T14:30:00+08:00",
                rules=rules, daily_bars=_bars(),
                universe_meta={"sh600001": {"name": "尾盘股份", "listed_years": 5.0}},
                symbol_meta={"sh600001": {"board": "sh_main", "first_date": "2018-01-01"}},
                now=datetime(2026, 12, 28, 14, 30, 5, tzinfo=CN),
                requested_count=len(market_rows))
        weak = [_good_snap()] + [_filler(f"sh60{i:04d}", -0.06) for i in range(8)]
        strong = [_good_snap()] + [_filler(f"sh60{i:04d}", 0.04) for i in range(8)]
        p_weak, p_strong = run(weak), run(strong)
        self.assertEqual(p_weak["status"], "ok")
        self.assertEqual(p_weak["market_regime"]["label"], "risk_off")
        self.assertFalse(p_weak["market_regime"]["veto"])
        self.assertEqual(p_strong["market_regime"]["label"], "risk_on")
        # 关键：弱市不否决候选，只降低建议仓位
        self.assertEqual(len(p_weak["candidates"]), 1)
        self.assertEqual(p_weak["candidates"][0]["code"], "sh600001")
        self.assertLess(p_weak["candidates"][0]["suggested_qty"],
                        p_strong["candidates"][0]["suggested_qty"])
        self.assertTrue(any("不否决" in w or "risk_off" in w for w in p_weak["warnings"]))

    def test_frontend_shows_market_evaluation_non_veto(self):
        js = (BASE_DIR / "frontend" / "js" / "strategy_panel.js").read_text(encoding="utf-8")
        self.assertIn("市场环境评价", js)
        self.assertIn("不否决", js)
        self.assertIn("exposure_multiplier", js)


if __name__ == "__main__":
    unittest.main()
