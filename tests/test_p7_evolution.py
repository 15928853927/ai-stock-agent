"""
test_p7_evolution.py — P7 自我进化基础设施测试

覆盖:
  - 前瞻预测账本: 构建快照 / 同日去重 / 拒绝回填 / 拒绝非交易日 / T+5、T+20 真实行情结算 / 分级校准 / 摘要文本
  - 因子晋升闸门: 绝对+相对指标检查 / 连续两个独立窗口通过才晋升 / 拒绝后 pending 清零 / 文件级备份与替换 / 到期检查
  - 数据缺口评估: 报告渲染结构
"""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))
sys.path.insert(0, str(BASE_DIR / "scripts"))

from src import forward_ledger  # noqa: E402
from src.factor import promotion  # noqa: E402
import factor_refresh  # noqa: E402


def _fake_algo_outputs():
    sc = {
        "data_source": "realtime_tencent", "target_weight": 0.15,
        "factor_model": {"generated_at": "2026-12-28T22:28:47"},
        "passed": [{"code": "sh600001", "name": "甲股", "last": 10.0,
                    "factor_score": 1.2,
                    "evaluation": {"grade": "eligible", "risk_flags": ["财务正常"]}}],
    }
    cb = {
        "premium_source": "realtime_akshare", "target_weight": 0.20,
        "passed": [{"code": "123107", "name": "甲转债", "price": 105.5, "double_low": 120.1,
                    "evaluation": {"grade": "eligible", "risk_flags": []}}],
    }
    fb = {
        "basis_source": "realtime_sina", "target_weight": 0.30,
        "IC_annualized": 0.095, "IM_annualized": 0.095,
        "suggested_contract": {"IC": "远月合约", "IM": "远月合约"},
        "contract_detail": {"IC": {"contract": "IC2701", "future_price": 6282.4},
                            "IM": {"contract": "IM2701", "future_price": 5870.0}},
    }
    return sc, cb, fb


class TestForwardLedgerAppend(unittest.TestCase):
    def test_build_entry_fields(self):
        sc, cb, fb = _fake_algo_outputs()
        e = forward_ledger.build_daily_entry(sc, cb, fb, "2026-12-28", veto=False,
                                             conclusion_level="eligible")
        self.assertEqual(e["trade_date"], "2026-12-28")
        self.assertEqual(e["weights"], {"small_cap": 0.15, "convertible": 0.20,
                                        "futures": 0.30, "cash": 0.35})
        self.assertEqual(e["layers"]["small_cap"][0]["ref_price"], 10.0)
        self.assertEqual(e["layers"]["convertible"][0]["ref_price"], 105.5)
        self.assertEqual(e["layers"]["futures"]["IC"]["contract"], "IC2701")

    def test_dedupe_and_no_backfill_and_non_trading(self):
        sc, cb, fb = _fake_algo_outputs()
        with tempfile.TemporaryDirectory() as td:
            ledger = Path(td) / "ledger.jsonl"
            r1 = forward_ledger.record_daily_decisions(sc, cb, fb, trade_date="2026-12-28", ledger_path=ledger)
            self.assertTrue(r1["appended"])
            r2 = forward_ledger.record_daily_decisions(sc, cb, fb, trade_date="2026-12-28", ledger_path=ledger)
            self.assertFalse(r2["appended"])
            self.assertEqual(r2["reason"], "duplicate_trade_date")
            r3 = forward_ledger.record_daily_decisions(sc, cb, fb, trade_date="2026-12-25", ledger_path=ledger)
            self.assertFalse(r3["appended"])
            self.assertEqual(r3["reason"], "backfill_forbidden")
            r4 = forward_ledger.record_daily_decisions(sc, cb, fb, trade_date="2026-12-26", ledger_path=ledger)
            self.assertFalse(r4["appended"])
            self.assertEqual(r4["reason"], "non_trading_day")
            self.assertEqual(len(forward_ledger.load_ledger(ledger)), 1)


class TestForwardLedgerSettlement(unittest.TestCase):
    def _make_market(self, td: Path, cal: list[str]):
        conn = sqlite3.connect(str(td / "tdx.db"))
        conn.execute("CREATE TABLE daily (code TEXT, trade_date TEXT, close REAL)")
        conn.execute("CREATE TABLE trading_calendar (trade_date TEXT)")
        conn.executemany("INSERT INTO trading_calendar VALUES (?)", [(d,) for d in cal])
        d0, d5, d20 = cal[0], cal[5], cal[20]
        rows = []
        for code, p0, p5, p20 in (
            ("sh600001", 10.0, 11.0, 12.0),
            ("sh000300", 100.0, 102.0, 105.0),
            ("sh000905", 100.0, 101.0, 106.0),
            ("sh000852", 100.0, 100.5, 104.0),
        ):
            for d, p in ((d0, p0), (d5, p5), (d20, p20)):
                rows.append((code, d, p))
        conn.executemany("INSERT INTO daily VALUES (?,?,?)", rows)
        conn.commit(); conn.close()
        conn = sqlite3.connect(str(td / "cb.db"))
        conn.execute("CREATE TABLE cb_daily (code TEXT, trade_date TEXT, close REAL, PRIMARY KEY(code, trade_date))")
        conn.execute("INSERT INTO cb_daily VALUES ('123107', ?, 100.0)", (d0,))
        conn.execute("INSERT INTO cb_daily VALUES ('123107', ?, 102.0)", (d5,))
        conn.execute("INSERT INTO cb_daily VALUES ('123107', ?, 99.0)", (d20,))
        conn.commit(); conn.close()

    def test_settlement_math_and_calibration(self):
        import datetime as dt
        start = dt.date(2024, 1, 2)
        cal = []
        cur = start
        while len(cal) < 25:
            if cur.weekday() < 5:
                cal.append(cur.isoformat())
            cur += dt.timedelta(days=1)
        d0 = cal[0]
        sc, cb, fb = _fake_algo_outputs()
        entry = forward_ledger.build_daily_entry(sc, cb, fb, d0, veto=False)
        entry["layers"]["small_cap"][0]["ref_price"] = 10.0
        entry["layers"]["convertible"][0]["ref_price"] = 100.0
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            ledger = tdp / "ledger.jsonl"
            ledger.write_text(json.dumps(entry, ensure_ascii=False) + "\n", encoding="utf-8")
            self._make_market(tdp, cal)
            fe = forward_ledger.settle_and_evaluate(
                ledger_path=ledger, eval_path=tdp / "eval.json", horizons=(5, 20),
                tdx_db=tdp / "tdx.db", cb_db=tdp / "cb.db", allow_network=False,
                calendar=cal, write=False)
            sc5 = fe["layers"]["small_cap"]["5"]
            self.assertEqual(sc5["n_settled"], 1)
            self.assertAlmostEqual(sc5["mean_return"], 0.10, places=4)
            self.assertAlmostEqual(sc5["win_rate"], 1.0, places=4)
            self.assertAlmostEqual(sc5["mean_excess_vs_hs300"], 0.08, places=4)
            self.assertFalse(sc5["sample_sufficient"])
            cb5 = fe["layers"]["convertible"]["5"]
            self.assertAlmostEqual(cb5["mean_return"], 0.02, places=4)
            cb20 = fe["layers"]["convertible"]["20"]
            self.assertAlmostEqual(cb20["mean_return"], -0.01, places=4)
            fut5 = fe["layers"]["futures"]["5"]
            self.assertAlmostEqual(fut5["mean_return"], 0.0075, places=4)
            self.assertIn("eligible|T+5", fe["calibration"]["small_cap"])
            self.assertEqual(fe["calibration"]["small_cap"]["eligible|T+5"]["n"], 1)
            # 记录结构
            rec = fe["records"][0]
            self.assertEqual(rec["trade_date"], d0)
            self.assertIn("small_cap", rec["horizons"]["5"])
            txt = "\n".join(forward_ledger.ledger_summary_text(fe))
            self.assertIn("前瞻预测账本", txt)
            self.assertIn("小市值", txt)


class TestPromotionGate(unittest.TestCase):
    def _metrics(self, **kw):
        base = {"oos_cum": 1.35, "excess_cum": 0.13, "oos_max_dd": -0.25, "oos_sharpe": 1.07,
                "max_weight": 0.26, "n_factors": 6, "oos_end": "2026-11-19", "weights": {}}
        base.update(kw)
        return base

    def test_check_gate(self):
        active = self._metrics()
        ok, reasons = promotion.check_gate(self._metrics(oos_cum=1.36, excess_cum=0.14), active)
        self.assertTrue(ok, reasons)
        ok, reasons = promotion.check_gate(self._metrics(oos_cum=1.30), active)
        self.assertFalse(ok); self.assertTrue(any("累计" in r for r in reasons))
        ok, reasons = promotion.check_gate(self._metrics(excess_cum=-0.01), active)
        self.assertFalse(ok); self.assertTrue(any("未跑赢" in r for r in reasons))
        ok, reasons = promotion.check_gate(self._metrics(max_weight=0.55), active)
        self.assertFalse(ok); self.assertTrue(any("权重超限" in r for r in reasons))
        ok, reasons = promotion.check_gate(self._metrics(n_factors=1), active)
        self.assertFalse(ok); self.assertTrue(any("因子数不足" in r for r in reasons))

    def test_two_consecutive_independent_windows(self):
        active = self._metrics()
        cand1 = self._metrics(oos_cum=1.40, excess_cum=0.15, oos_end="2026-11-19")
        r1 = promotion.decide_promotion(cand1, active, None, now="2026-12-28T10:00:00")
        self.assertEqual(r1["decision"], "pending")
        # 同一窗口重复通过不晋升
        r2 = promotion.decide_promotion(cand1, active, r1["pending"], now="2026-12-29T10:00:00")
        self.assertEqual(r2["decision"], "pending")
        # 第二个独立窗口通过 -> promote
        cand2 = self._metrics(oos_cum=1.42, excess_cum=0.16, oos_end="2026-12-25")
        r3 = promotion.decide_promotion(cand2, active, r1["pending"], now="2027-01-20T10:00:00")
        self.assertEqual(r3["decision"], "promote")
        # 失败 -> reject 且 pending 清零
        bad = self._metrics(oos_cum=1.0, excess_cum=0.01)
        r4 = promotion.decide_promotion(bad, active, r1["pending"])
        self.assertEqual(r4["decision"], "reject")
        self.assertIsNone(r4["pending"])

    def test_apply_promotion_files(self):
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            active_mp = tdp / "config" / "factor_model.json"
            active_rp = tdp / "report_active.json"
            cand_mp = tdp / "cand_model.json"
            cand_rp = tdp / "cand_report.json"
            hist = tdp / "history"
            active_mp.parent.mkdir(parents=True)
            active_mp.write_text(json.dumps({"weights": {"bp": 1.0}}), encoding="utf-8")
            active_rp.write_text(json.dumps({"oos": {"n_periods": 1}}), encoding="utf-8")
            cand_mp.write_text(json.dumps({"weights": {"bp": 0.6, "ep_ttm": 0.4}}), encoding="utf-8")
            cand_rp.write_text(json.dumps({"oos": {"n_periods": 36}}), encoding="utf-8")
            reg = {"active": {"metrics": self._metrics()}, "pending": {"passed_gate": True,
                   "metrics": self._metrics(oos_end="2026-11-19")}, "history": []}
            decision = promotion.decide_promotion(
                self._metrics(oos_cum=1.42, excess_cum=0.16, oos_end="2026-12-25"),
                reg["active"]["metrics"], reg["pending"], now="2027-01-20T10:00:00")
            self.assertEqual(decision["decision"], "promote")
            reg2 = promotion.apply_promotion(
                decision, reg, candidate_model_path=cand_mp, candidate_report_path=cand_rp,
                active_model_path=active_mp, active_report_path=active_rp, history_dir=hist,
                now="2027-01-20T10:00:00")
            self.assertEqual(json.loads(active_mp.read_text(encoding="utf-8"))["weights"],
                             {"bp": 0.6, "ep_ttm": 0.4})
            self.assertEqual(json.loads(active_rp.read_text(encoding="utf-8"))["oos"]["n_periods"], 36)
            self.assertIsNone(reg2["pending"])
            self.assertTrue(list(hist.glob("factor_model_*.json")))
            self.assertEqual(reg2["history"][-1]["action"], "promote")
            # reject 不改文件
            decision_rej = promotion.decide_promotion(self._metrics(oos_cum=0.5, excess_cum=0.01),
                                                      reg2["active"]["metrics"], None)
            self.assertEqual(decision_rej["decision"], "reject")
            reg3 = promotion.apply_promotion(
                decision_rej, reg2, candidate_model_path=cand_mp, candidate_report_path=cand_rp,
                active_model_path=active_mp, active_report_path=active_rp, history_dir=hist)
            self.assertEqual(json.loads(active_mp.read_text(encoding="utf-8"))["weights"],
                             {"bp": 0.6, "ep_ttm": 0.4})
            self.assertIsNone(reg3["pending"])

    def test_refresh_end_to_end_injected(self):
        def make_report(cum, excess, end):
            return {"oos": {"n_periods": 36, "start": "2023-12-26", "end": end,
                            "walkforward": {"strategy": {"cumulative_return": cum, "annualized_return": 0.35,
                                                         "max_drawdown": -0.25, "sharpe": 1.07},
                                            "excess_cumulative": excess, "win_rate_vs_baseline": 0.61},
                            "baseline": {"cumulative_return": 1.08}},
                    "final_model": {"weights": {"bp": 0.5, "ep_ttm": 0.5}}}
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            active_mp = tdp / "config" / "factor_model.json"
            active_rp = tdp / "active_report.json"
            cand_rp = tdp / "cand_report.json"
            cand_mp = tdp / "cand_model.json"
            reg_p = tdp / "registry.json"
            hist = tdp / "hist"
            active_mp.parent.mkdir(parents=True)
            active_mp.write_text(json.dumps({"generated_at": "2026-12-28T00:00:00",
                                             "weights": {"bp": 1.0}}), encoding="utf-8")
            active_rp.write_text(json.dumps(make_report(1.35, 0.13, "2026-11-19")), encoding="utf-8")
            state = {"cum": 1.40, "excess": 0.15, "end": "2026-11-19"}

            def fake_run():
                cand_rp.write_text(json.dumps(make_report(state["cum"], state["excess"], state["end"])), encoding="utf-8")
                cand_mp.write_text(json.dumps({"generated_at": "2026-12-28T22:00:00",
                                               "weights": {"bp": 0.35, "ep_ttm": 0.35, "low_vol": 0.30}}),
                                   encoding="utf-8")
                return True

            common = dict(registry_path=reg_p, active_model_path=active_mp, active_report_path=active_rp,
                          candidate_report_path=cand_rp, candidate_model_path=cand_mp, history_dir=hist,
                          run_walkforward=fake_run)
            orig_log = factor_refresh.LOG_PATH
            factor_refresh.LOG_PATH = tdp / "refresh.log"
            try:
                # 第一次通过 -> pending, 不替换生效模型
                r1 = factor_refresh.refresh(force=True, today="2026-12-28", **common)
                self.assertEqual(r1["status"], "ok")
                self.assertEqual(r1["decision"], "pending")
                self.assertEqual(json.loads(active_mp.read_text(encoding="utf-8"))["weights"], {"bp": 1.0})
                # 同一窗口再次通过 -> 仍 pending
                r2 = factor_refresh.refresh(force=True, today="2026-12-29", **common)
                self.assertEqual(r2["decision"], "pending")
                # 第二个独立窗口通过 -> promote, 生效模型替换并备份
                state.update({"cum": 1.42, "excess": 0.16, "end": "2026-12-25"})
                r3 = factor_refresh.refresh(force=True, today="2027-01-20", **common)
                self.assertEqual(r3["decision"], "promote")
                self.assertEqual(json.loads(active_mp.read_text(encoding="utf-8"))["weights"],
                                 {"bp": 0.35, "ep_ttm": 0.35, "low_vol": 0.30})
                self.assertTrue(list(hist.glob("factor_model_*.json")))
                reg = json.loads(reg_p.read_text(encoding="utf-8"))
                self.assertIsNone(reg["pending"])
                self.assertEqual(reg["last_check_date"], "2027-01-20")
            finally:
                factor_refresh.LOG_PATH = orig_log

    def test_is_due_trading_days(self):
        import datetime as dt
        cal = []
        cur = dt.date(2026, 12, 1)
        while len(cal) < 30:
            if cur.weekday() < 5:
                cal.append(cur.isoformat())
            cur += dt.timedelta(days=1)
        reg = {"last_check_date": cal[0]}
        due, elapsed = factor_refresh.is_due(reg, today=cal[10], calendar=cal)
        self.assertFalse(due)
        self.assertGreater(elapsed, 0)
        due2, elapsed2 = factor_refresh.is_due(reg, today=cal[22], calendar=cal)
        self.assertTrue(due2)
        self.assertGreaterEqual(elapsed2, 20)
