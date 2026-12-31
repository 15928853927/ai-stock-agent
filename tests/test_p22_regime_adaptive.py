"""
test_p22_regime_adaptive.py — 多维市场阶段识别、策略自适应与历史回测组件测试
"""
from __future__ import annotations

import copy
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.strategy import budget, market_regime, regime_backtest, swing_selector  # noqa: E402

CN = timezone(timedelta(hours=8))


def _rules() -> dict:
    return json.loads((BASE_DIR / "config" / "rules.json").read_text(encoding="utf-8"))


def _stats(breadth: float, avg: float, ld: int = 5, lu: int = 30, disp: float = 0.015) -> dict:
    return {"valid_count": 3000, "breadth": breadth, "avg_change_pct": avg,
            "median_change_pct": avg, "limit_up_count": lu, "limit_down_count": ld,
            "dispersion": disp}


def _bars() -> list[dict]:
    closes = [8.0 + 0.03 * i for i in range(60)] + [9.8 + 0.08 * i for i in range(7)]
    closes.extend([10.25, 10.15, 9.95, 9.90])
    bars = []
    for i, c in enumerate(closes):
        bars.append({"trade_date": f"2026-{9 + i // 30:02d}-{1 + i % 28:02d}",
                     "open": round(c * 0.995, 2), "high": round(c * 1.015, 2),
                     "low": round(c * 0.985, 2), "close": round(c, 2),
                     "volume": 20_000_000.0, "amount": 200_000_000.0})
    return bars


def _snap(**kw) -> dict:
    row = {"code": "sh600001", "name": "波段股份", "price": 10.05, "pre_close": 10.0,
           "open": 10.0, "high": 10.1, "low": 9.95, "volume": 20_000_000.0,
           "amount": 200_000_000.0, "turnover": 0.025, "float_mv": 8_000_000_000.0,
           "change_pct": 0.005, "vwap": 10.0, "is_st": False,
           "timestamp": "2026-12-28T15:00:00+08:00"}
    row.update(kw)
    return row


def _filler(i: int, chg: float) -> dict:
    return {"code": f"sh60{i:04d}", "name": "弱势股", "price": 10.0, "pre_close": 10.0,
            "change_pct": chg, "is_st": False, "timestamp": "2026-12-28T15:00:00+08:00"}


class TestRegimeClassification(unittest.TestCase):
    def test_dimensions_phase_panic_and_non_veto(self):
        ev = market_regime.classify_stats(_stats(0.10, -0.03, ld=100, lu=5, disp=0.04), _rules())
        self.assertEqual(ev["label"], "risk_off")
        self.assertEqual(ev["phase"], "panic")
        self.assertTrue(ev["extreme"])
        self.assertFalse(ev["veto"])
        self.assertEqual(set(ev["dimensions"]), {"breadth", "sentiment", "momentum", "volatility"})
        self.assertTrue(ev["strategy_preference"])
        for sid, ad in ev["adaptation"].items():
            self.assertFalse(ad["veto"])
            self.assertGreaterEqual(ad["exposure_multiplier"], 0.30)
            self.assertLessEqual(ad["exposure_multiplier"], 1.0)
            self.assertEqual(ad["phase"], "panic")

    def test_validated_swing_keeps_exposure_and_stops(self):
        """历史回测否决了弱市/恐慌减仓与紧止损，波段在任意阶段必须保持系数 1.0 与缩放 1.0。"""
        for stats in (_stats(0.70, 0.02, ld=3, lu=80), _stats(0.45, 0.0),
                      _stats(0.25, -0.015, ld=30), _stats(0.10, -0.03, ld=100)):
            ev = market_regime.classify_stats(stats, _rules())
            ad = ev["adaptation"]["swing_selector"]
            self.assertEqual(ad["exposure_multiplier"], 1.0, msg=ev["phase"])
            self.assertEqual(ad["stop_loss_scale"], 1.0)
            self.assertEqual(ad["take_profit_scale"], 1.0)

    def test_intraday_strategies_derisk_in_panic(self):
        ev = market_regime.classify_stats(_stats(0.10, -0.03, ld=100), _rules())
        self.assertLess(ev["adaptation"]["auction_momentum"]["exposure_multiplier"], 0.6)
        self.assertLess(ev["adaptation"]["tail_1430"]["exposure_multiplier"], 0.5)
        self.assertEqual(ev["adaptation"]["auction_momentum"]["preferred_rank"], 2)
        self.assertEqual(ev["adaptation"]["swing_selector"]["preferred_rank"], 1)


class TestSwingEngineNonVeto(unittest.TestCase):
    def _run(self, snaps):
        rules = _rules()
        rules["swing_selector"]["min_coverage"] = 0.0  # 合成横截面弱市填充行没有历史日线，仅测非否决
        return swing_selector.run(
            snaps, trade_date="2026-12-28", as_of="2026-12-28T15:05:00+08:00",
            rules=rules, adj_bars={"sh600001": _bars()},
            universe_meta={"sh600001": {"name": "波段股份", "listed_years": 5.0}},
            symbol_meta={"sh600001": {"board": "sh_main", "first_date": "2018-01-01"}},
            now=datetime(2026, 12, 28, 15, 5, 5, tzinfo=CN),
            requested_count=len(snaps))

    def test_panic_market_keeps_candidate_and_original_stop(self):
        strong = self._run([_snap()])
        weak = self._run([_snap()] + [_filler(i, -0.05) for i in range(8)])
        self.assertEqual(weak["market_regime"]["phase"], "panic")
        self.assertFalse(weak["market_regime"]["veto"])
        self.assertEqual(len(weak["candidates"]), 1, msg=weak.get("rejected"))
        c = weak["candidates"][0]
        self.assertEqual(c["code"], "sh600001")
        # 历史回测证明紧止损降收益：panic 下波段止损仍保持 -7%
        self.assertAlmostEqual(c["stop_loss_pct"], -0.07)
        self.assertAlmostEqual(c["take_profit_pct"], 0.15)
        self.assertTrue(any("不否决" in w for w in weak["warnings"]))
        self.assertTrue(any("panic" in w for w in weak["warnings"]))
        self.assertEqual(weak["candidates"][0]["suggested_qty"] % 100, 0)
        # 波段仓位系数=1.0，弱市不因市场评价缩小仓位
        self.assertEqual(weak["evolution"]["budget"]["market_multiplier"], 1.0)
        self.assertGreaterEqual(weak["candidates"][0]["suggested_qty"],
                                strong["candidates"][0]["suggested_qty"])


class TestBudgetNonVetoTinyRoom(unittest.TestCase):
    def test_reduced_multiplier_keeps_one_lot(self):
        rules = copy.deepcopy(_rules())
        cands = [{"code": "sh600001", "name": "A", "score": 0.9, "reference_price": 10.5}]
        alloc, info = budget.allocate_positions(cands, rules, "tail_1430",
                                                market_multiplier=0.25)
        self.assertEqual(len(alloc), 1, "极小预算下也不得否决候选")
        self.assertEqual(alloc[0]["suggested_qty"], 100)
        self.assertTrue(alloc[0].get("below_min_order_amount"))
        self.assertFalse(info["veto"])
        self.assertLessEqual(alloc[0]["suggested_amount"],
                             rules["strategy_budget"]["tail_1430"]["single_stock_cap"] * 10000)


class TestBacktestComponents(unittest.TestCase):
    def test_metrics_from_equity(self):
        trades = [
            {"net_return": 0.10, "hold_days": 5},
            {"net_return": -0.05, "hold_days": 3},
        ]
        m = regime_backtest.metrics_from_equity(
            ["2026-01-02", "2026-01-05", "2026-01-06", "2026-01-07"],
            [1.0, 1.1, 1.05, 1.2], trades)
        self.assertAlmostEqual(m["total_return"], 0.2, places=4)
        self.assertAlmostEqual(m["max_drawdown"], round(1.05 / 1.1 - 1.0, 4), places=4)
        self.assertEqual(m["trades"], 2)
        self.assertAlmostEqual(m["win_rate"], 0.5)
        self.assertAlmostEqual(m["profit_factor"], 2.0)
        self.assertAlmostEqual(m["avg_hold_days"], 4.0)

    def test_variant_rules_do_not_mutate_base(self):
        base = _rules()
        snapshot = json.dumps(base, sort_keys=True)
        vr = regime_backtest._variant_rules(
            base, swing_exposure={"panic": 0.5},
            stop_scale={"risk_on": 1.0, "neutral": 1.0, "risk_off": 1.0, "panic": 0.6})
        self.assertEqual(json.dumps(base, sort_keys=True), snapshot)
        self.assertEqual(vr["market_regime"]["strategy_exposure_multiplier"]["panic"]["swing_selector"], 0.5)
        self.assertEqual(vr["market_regime"]["stop_loss_scale"]["panic"], 0.6)

    def test_regime_history_build_matches_classify(self):
        stats = {"2026-12-30": _stats(0.10, -0.03, ld=100)}
        hist = regime_backtest.build_regime_history(stats, _rules())
        self.assertEqual(hist["2026-12-30"]["phase"], "panic")
        self.assertEqual(hist["2026-12-30"]["label"], "risk_off")


if __name__ == "__main__":
    unittest.main()
