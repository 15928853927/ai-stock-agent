"""
P0 可信度整改单元测试 (stdlib unittest, 无需联网/无需真实数据源)

覆盖:
  - notice_policy: 免责声明 / 分级规则(含 actionable 门槛) / 报告级结论 / 元信息读取
  - weekly_summary: 健康度按最近窗口判定, 历史 fallback 不再永久钉红 (D10)
  - main: evaluation 必填字段 (data_as_of / data_sources / data_gaps / invalidation / grade)
  - main: RISK_NOTICE / USER_NOTICE 渲染 (含免责声明, 无过时硬编码)
  - consistency: 口径矛盾检测

运行: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR))

from src import consistency, notice_policy  # noqa: E402
from src import main as app_main  # noqa: E402
from scripts import weekly_summary as weekly_mod  # noqa: E402


def _make_record(date_str: str, sc_src: str = "realtime_tencent") -> dict:
    return {
        "run_time": f"{date_str}T15:10:00",
        "trading_day": True,
        "veto": False,
        "data_sources": {
            "small_cap": sc_src,
            "convertible": "realtime_akshare",
            "futures": "realtime_sina",
        },
        "small_cap_picks": ["sh603506"],
        "convertible_picks": ["123107"],
    }


class TestNoticePolicy(unittest.TestCase):
    def test_disclaimer_present(self):
        self.assertIn("不构成任何证券投资建议", notice_policy.DISCLAIMER)
        self.assertIn("免责声明", notice_policy.DISCLAIMER_MD)
        self.assertIn("免责声明", notice_policy.DISCLAIMER_MD)

    def test_small_cap_fallback_is_research_watch(self):
        g, reasons = notice_policy.grade_small_cap_pick(
            "fallback", ["财务数据为模拟，不可用于实盘决策"],
            backtest_quality="simulated", overall_validity="partial", forward_days=8,
        )
        self.assertEqual(g, "research_watch")
        self.assertTrue(reasons)

    def test_small_cap_realtime_capped_at_eligible(self):
        g, reasons = notice_policy.grade_small_cap_pick(
            "realtime_tencent", ["市值偏小，流动性风险较高"],
            backtest_quality="simulated", overall_validity="partial", forward_days=8,
        )
        self.assertEqual(g, "eligible")
        joined = "；".join(reasons)
        self.assertIn("未通过验证", joined)
        self.assertIn("前瞻运行记录 8", joined)

    def test_small_cap_actionable_only_when_all_gates_met(self):
        g, _ = notice_policy.grade_small_cap_pick(
            "realtime_tencent", [], backtest_quality="real",
            overall_validity="full", forward_days=notice_policy.MIN_FORWARD_DAYS,
        )
        self.assertEqual(g, "actionable")
        # 前瞻记录差 1 天就不能 actionable
        g2, _ = notice_policy.grade_small_cap_pick(
            "realtime_tencent", [], backtest_quality="real",
            overall_validity="full", forward_days=notice_policy.MIN_FORWARD_DAYS - 1,
        )
        self.assertEqual(g2, "eligible")

    def test_convertible_grading(self):
        g, _ = notice_policy.grade_convertible_pick(
            "sample", [], backtest_quality="real_rotation", overall_validity="partial", forward_days=8,
        )
        self.assertEqual(g, "research_watch")
        g2, _ = notice_policy.grade_convertible_pick(
            "realtime_akshare", ["信用评级偏低，存在违约或下修风险"],
            backtest_quality="real_rotation", overall_validity="partial", forward_days=8,
        )
        self.assertEqual(g2, "research_watch")
        g3, _ = notice_policy.grade_convertible_pick(
            "realtime_akshare", [], backtest_quality="real_rotation", overall_validity="partial", forward_days=8,
        )
        self.assertEqual(g3, "eligible")

    def test_futures_grading(self):
        g, _ = notice_policy.grade_futures(
            "fallback_sample", backtest_quality="simulated", overall_validity="partial", forward_days=8,
        )
        self.assertEqual(g, "research_watch")
        g2, _ = notice_policy.grade_futures(
            "realtime_sina", backtest_quality="simulated", overall_validity="partial", forward_days=8,
        )
        self.assertEqual(g2, "eligible")

    def test_confidence(self):
        self.assertEqual(notice_policy.confidence_of("actionable", True), "high")
        self.assertEqual(notice_policy.confidence_of("eligible", True), "medium")
        self.assertEqual(notice_policy.confidence_of("eligible", False), "low")
        self.assertEqual(notice_policy.confidence_of("research_watch", True), "low")

    def test_build_conclusion_no_picks(self):
        c = notice_policy.build_conclusion(
            {"small_cap": [], "convertible": [], "futures_basis": []},
            overall_validity="partial", forward_days=8,
        )
        self.assertEqual(c["level"], "no_conclusion")
        self.assertEqual(c["counts"], {"actionable": 0, "eligible": 0, "research_watch": 0})
        self.assertIn("没有标的通过硬门槛", "；".join(c["reasons"]))
        self.assertIn("不构成任何证券投资建议", c["disclaimer"])

    def test_build_conclusion_caps_actionable_by_overall_constraints(self):
        c = notice_policy.build_conclusion(
            {"small_cap": [{"code": "sh600000", "name": "x", "grade": "actionable",
                            "grade_reasons": ["ok"]}]},
            overall_validity="partial", forward_days=8,
        )
        self.assertEqual(c["level"], "eligible")
        joined = "；".join(c["reasons"])
        self.assertIn("conclusion_validity", joined)
        self.assertIn("前瞻运行记录", joined)

    def test_count_forward_days_and_meta(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "h.jsonl"
            p.write_text(
                json.dumps(_make_record("2026-12-24")) + "\n"
                + json.dumps(_make_record("2026-12-25")) + "\n"
                + json.dumps({"run_time": "2026-12-26T10:00:00", "trading_day": True, "fetch_failed": True}) + "\n"
                + "not json\n",
                encoding="utf-8",
            )
            self.assertEqual(notice_policy.count_forward_days(p), 2)
            bt = Path(td) / "bt.json"
            bt.write_text(json.dumps({
                "conclusion_validity": "partial",
                "validity_reason": "x",
                "config": {"layer_data_quality": {"small_cap": "simulated"}, "benchmark_data_quality": {"sh000300": "real"}},
            }), encoding="utf-8")
            meta = notice_policy.load_backtest_meta(bt)
            self.assertEqual(meta["conclusion_validity"], "partial")
            self.assertEqual(meta["layer_data_quality"]["small_cap"], "simulated")
            self.assertEqual(meta["benchmark_data_quality"]["sh000300"], "real")
            # 缺失文件返回 unknown 兜底
            miss = notice_policy.load_backtest_meta(Path(td) / "nope.json")
            self.assertEqual(miss["conclusion_validity"], "unknown")


class TestWeeklySummary(unittest.TestCase):
    def test_trailing_window_turns_green_after_switch(self):
        records = [_make_record(f"2026-12-{d:02d}", "fallback") for d in range(14, 20)]
        records += [_make_record(f"2026-12-{d:02d}", "realtime_tencent") for d in range(21, 26)]
        s = weekly_mod.build_weekly(records)
        self.assertEqual(s["data_source_fallback_days"]["small_cap"], 6)
        self.assertEqual(s["data_source_health"]["small_cap"]["fallback_days"], 0)
        self.assertEqual(s["data_source_health"]["small_cap"]["health"], "GREEN")
        self.assertEqual(s["data_source_health"]["small_cap"]["total_fallback_days"], 6)
        self.assertEqual(s["known_persistent_fallback"], [])

    def test_persistent_fallback_yellow_only_when_trailing_all_fallback(self):
        records = [_make_record(f"2026-12-{d:02d}", "fallback") for d in range(14, 20)]
        s = weekly_mod.build_weekly(records)
        self.assertEqual(s["data_source_health"]["small_cap"]["health"], "YELLOW")
        self.assertEqual(s["data_source_health"]["small_cap"]["fallback_type"], "persistent")
        self.assertIn("small_cap", s["known_persistent_fallback"])

    def test_recent_transient_fallback_is_red(self):
        records = [_make_record("2026-12-14", "realtime_tencent"),
                   _make_record("2026-12-15", "realtime_tencent"),
                   _make_record("2026-12-16", "fallback")]
        s = weekly_mod.build_weekly(records)
        self.assertEqual(s["data_source_health"]["small_cap"]["health"], "RED")
        self.assertEqual(s["data_source_health"]["small_cap"]["fallback_type"], "transient")

    def test_recovered_after_old_fallback_is_green(self):
        # 历史上回退过, 但最近记录已恢复实时: 健康度应为 GREEN, 回退天数保留做展示
        records = [_make_record(f"2026-12-{d:02d}", "fallback") for d in range(14, 20)]
        records += [_make_record("2026-12-21", "realtime_tencent"),
                    _make_record("2026-12-22", "realtime_tencent")]
        s = weekly_mod.build_weekly(records)
        h = s["data_source_health"]["small_cap"]
        self.assertEqual(h["health"], "GREEN")
        self.assertEqual(h["fallback_type"], "none")
        self.assertEqual(h["total_fallback_days"], 6)
        self.assertEqual(h["fallback_days"], 3)  # 最近5日窗口中仍含3天历史回退

    def test_fetch_failed_excluded_from_trading_records(self):
        records = [_make_record("2026-12-14"), _make_record("2026-12-15"),
                   {"run_time": "2026-12-16T10:00:00", "trading_day": True, "fetch_failed": True}]
        s = weekly_mod.build_weekly(records)
        self.assertEqual(s["trading_day_records"], 2)
        self.assertEqual(s["fetch_failed_records"], 1)
        self.assertEqual(s["data_source_health"]["small_cap"]["health"], "GREEN")


class TestEvaluations(unittest.TestCase):
    def test_small_cap_eval_required_fields_realtime(self):
        pick = {"code": "sh603506", "name": "南都物业", "market_cap": 18.29e8,
                "net_profit_ttm": 1.48e8, "pb": 1.35, "listed_years": 5.4}
        ev = app_main._build_small_cap_evaluation(
            pick, "realtime_tencent", data_as_of="2026-12-23",
            backtest_quality="simulated", overall_validity="partial", forward_days=8,
        )
        for key in ("data_as_of", "data_sources", "data_gaps", "invalidation", "confidence",
                    "grade", "grade_reasons", "risk_flags", "action_note"):
            self.assertIn(key, ev, key)
        self.assertEqual(ev["grade"], "eligible")
        self.assertEqual(ev["confidence"], "medium")
        self.assertEqual(ev["data_as_of"], "2026-12-23")
        self.assertTrue(ev["data_sources"])
        self.assertTrue(ev["data_gaps"])
        self.assertTrue(ev["invalidation"])

    def test_small_cap_eval_fallback_is_research_watch(self):
        pick = {"code": "sz000002", "name": "万科A", "market_cap": 334e8,
                "net_profit_ttm": 0.0, "pb": 0.36, "listed_years": 5.4}
        ev = app_main._build_small_cap_evaluation(
            pick, "fallback", data_as_of="2026-12-24",
            backtest_quality="simulated", overall_validity="partial", forward_days=8,
        )
        self.assertEqual(ev["grade"], "research_watch")
        self.assertEqual(ev["confidence"], "low")
        self.assertTrue(any("模拟" in f for f in ev["risk_flags"]))

    def test_convertible_eval_required_fields(self):
        pick = {"code": "123107", "name": "温氏转债", "price": 108.3, "premium_rate": 0.0298,
                "double_low": 111.28, "rating": "AAA", "stock_name": "温氏股份", "stock_code": "300498"}
        ev = app_main._build_convertible_evaluation(
            pick, data_as_of="2026-12-28", premium_source="realtime_akshare",
            backtest_quality="real_rotation", overall_validity="partial", forward_days=8,
        )
        self.assertEqual(ev["grade"], "eligible")
        self.assertTrue(ev["invalidation"])
        self.assertTrue(ev["data_sources"])
        self.assertTrue(ev["data_gaps"])
        self.assertEqual(ev["confidence"], "medium")
        # 非实时源 -> research_watch
        ev2 = app_main._build_convertible_evaluation(
            pick, data_as_of="2026-12-28", premium_source="sample",
            backtest_quality="real_rotation", overall_validity="partial", forward_days=8,
        )
        self.assertEqual(ev2["grade"], "research_watch")

    def test_futures_eval_required_fields(self):
        fb = {"IC_annualized": 0.1114, "IM_annualized": 0.1241, "basis_source": "realtime_sina"}
        ev = app_main._build_futures_evaluation(
            fb, data_as_of="2026-12-28", backtest_quality="simulated",
            overall_validity="partial", forward_days=8,
        )
        self.assertEqual(ev["grade"], "eligible")
        self.assertTrue(ev["invalidation"])
        self.assertTrue(ev["data_as_of"])


class TestNotices(unittest.TestCase):
    def _build_fixture(self):
        sc_pick = {"code": "sh603506", "name": "南都物业", "market_cap": 18.29e8,
                   "net_profit_ttm": 1.48e8, "pb": 1.35, "listed_years": 5.4, "fund_source": "realtime_tencent"}
        sc_pick["evaluation"] = app_main._build_small_cap_evaluation(
            sc_pick, "realtime_tencent", data_as_of="2026-12-23",
            backtest_quality="simulated", overall_validity="partial", forward_days=8,
        )
        cb_pick = {"code": "123107", "name": "温氏转债", "price": 108.3, "premium_rate": 0.0298,
                   "double_low": 111.28, "rating": "AAA", "stock_name": "温氏股份", "stock_code": "300498"}
        cb_pick["evaluation"] = app_main._build_convertible_evaluation(
            cb_pick, data_as_of="2026-12-28", premium_source="realtime_akshare",
            backtest_quality="real_rotation", overall_validity="partial", forward_days=8,
        )
        fb = {"layer": "futures_basis", "IC_annualized": 0.1114, "IM_annualized": 0.1241,
              "basis_source": "realtime_sina", "target_weight": 0.30, "current_weight": 0.10,
              "suggested_contract": {"IC": "远月合约", "IM": "远月合约"},
              "avg_double_low": 115.1}
        fb["evaluation"] = app_main._build_futures_evaluation(
            fb, data_as_of="2026-12-28", backtest_quality="simulated",
            overall_validity="partial", forward_days=8,
        )
        sc = {"layer": "small_cap", "passed": [sc_pick], "count": 1, "candidates": 1642,
              "universe_size": 5219, "universe_ref_trade_date": "2026-12-23",
              "data_source": "realtime_tencent", "target_weight": 0.15, "current_weight": 0.12,
              "excluded_boards": ["bse"],
              "input_source": "全市场A股5219只(腾讯快照 qt.gtimg.cn, 参考交易日=2026-12-23, 已排除bse) + 通达信上市年限"}
        cb = {"layer": "convertible", "passed": [cb_pick], "premium_source": "realtime_akshare",
              "target_weight": 0.20, "current_weight": 0.10, "avg_double_low": 115.1,
              "filter_removal_count": {"rating": 0, "call_risk": 0, "st": 0, "size": 0}}
        conclusion = notice_policy.build_conclusion(
            {"small_cap": [sc_pick["evaluation"]], "convertible": [cb_pick["evaluation"]],
             "futures_basis": [fb["evaluation"]]},
            overall_validity="partial", forward_days=8,
        )
        plan = {"timestamp": "2026-12-28T15:10:30", "veto": False, "cash": 0.35,
                "small_cap": {"picks": [sc_pick]}, "convertible": {"picks": [cb_pick]},
                "futures_basis": {"evaluation": fb["evaluation"]}, "conclusion": conclusion}
        bt_meta = {"conclusion_validity": "partial", "validity_reason": "小市值/期指仍为模拟",
                   "layer_data_quality": {"small_cap": "simulated", "convertible": "real_rotation", "futures": "simulated"},
                   "benchmark_data_quality": {"sh000300": "real", "sh000905": "real"}}
        verdict = {"veto": False, "reasons": []}
        review = {"rebalance_needed": False, "rebalance_reasons": []}
        return sc, cb, fb, plan, bt_meta, verdict, review

    def test_risk_notice_has_disclaimer_grade_and_pick_meta(self):
        sc, cb, fb, plan, bt_meta, *_ = self._build_fixture()
        text, counts = app_main._render_risk_notice(plan, sc, cb, fb, bt_meta, 8)
        self.assertIn("免责声明", text)
        self.assertIn("不构成任何证券投资建议", text)
        self.assertIn("结论分级", text)
        self.assertIn("数据截至：2026-12-23", text)
        self.assertIn("失效条件：", text)
        self.assertIn("数据缺口：", text)
        self.assertIn("partial", text)
        self.assertEqual(counts["sc_notes"], 1)
        self.assertEqual(counts["cb_notes"], 1)
        self.assertEqual(counts["fb_flags"], 1)
        # 所有标的提示行必须以 [标的名称(标的代码)] 开头，归属清晰可追溯
        self.assertIn("- [南都物业(sh603506)]", text)
        self.assertIn("[温氏转债(123107)]", text)
        self.assertIn("[IC/IM期指基差策略(IC/IM)]", text)
        section = text.split("## 二、", 1)[1].split("## 六、", 1)[0]
        for line in section.splitlines():
            s = line.strip()
            if s.startswith("- "):
                self.assertRegex(s, r"^- \[[^\]]+\([^)]+\)\]")

    def test_risk_notice_has_usage_guide_scenarios_faq_and_boundaries(self):
        sc, cb, fb, plan, bt_meta, *_ = self._build_fixture()
        text, _ = app_main._render_risk_notice(plan, sc, cb, fb, bt_meta, 8)
        for key in ("## 使用导航", "## 七、操作指引与执行步骤", "## 八、应用场景与使用示例",
                    "## 九、常见问题与处理方案（FAQ）", "## 十、注意事项与合规边界"):
            self.assertIn(key, text)
        self.assertIn("python src/main.py", text)
        self.assertIn("适用边界", text)
        self.assertIn("Q10", text)
        self.assertIn("rules.json", text)
        self.assertIn("paper_only", text)

    def test_risk_notice_no_stale_hardcode(self):
        sc, cb, fb, plan, bt_meta, *_ = self._build_fixture()
        text, _ = app_main._render_risk_notice(plan, sc, cb, fb, bt_meta, 8)
        self.assertNotIn("更换 small_cap_universe", text)
        self.assertNotIn("万科A", text)

    def test_user_notice_dynamic_and_no_stale_hardcode(self):
        sc, cb, fb, plan, bt_meta, verdict, review = self._build_fixture()
        text = app_main._render_user_notice(plan, sc, cb, fb, verdict, review, bt_meta, 8)
        self.assertIn("免责声明", text)
        self.assertIn("不构成任何证券投资建议", text)
        self.assertIn("结论分级", text)
        self.assertNotIn("万科A", text)
        self.assertNotIn("美锦转债", text)
        self.assertNotIn("样本不足5个交易日", text)
        self.assertNotIn("回测 partial", text)
        self.assertIn("已切换真实源", text)
        self.assertIn("8 个交易日", text)
        self.assertIn("eligible", text)

    def test_user_notice_full_validity_line(self):
        sc, cb, fb, plan, bt_meta, verdict, review = self._build_fixture()
        meta_full = dict(bt_meta, conclusion_validity="full", validity_reason="")
        text = app_main._render_user_notice(plan, sc, cb, fb, verdict, review, meta_full, 60)
        self.assertIn("回测验证通过", text)
        self.assertNotIn("不具决策参考价值", text)


class TestConsistency(unittest.TestCase):
    def _fixture(self):
        ev = {"grade": "eligible", "invalidation": ["x"], "data_as_of": "2026-12-28",
              "data_sources": ["s"], "data_gaps": ["g"], "confidence": "medium"}
        sc = {"data_source": "realtime_tencent",
              "input_source": "全市场A股10只(腾讯快照 qt.gtimg.cn, 已排除bse) + 通达信上市年限",
              "universe_size": 10, "candidates": 5, "count": 1,
              "filtered_out_total": 4, "filtered_summary": {"PB>3": 4}, "filtered_out": [],
              "excluded_boards": [],
              "passed": [{"code": "sh603506", "fund_source": "realtime_tencent"}]}
        cb = {"premium_source": "realtime_akshare", "passed": []}
        fb = {"basis_source": "realtime_sina"}
        plan = {
            "cash": 0.35,
            "small_cap": {"target_weight": 0.15, "picks": [{"code": "sh603506", "evaluation": ev}]},
            "convertible": {"target_weight": 0.20, "picks": []},
            "futures_basis": {"target_weight": 0.30, "evaluation": ev},
            "conclusion": {"level": "eligible", "label": "x", "disclaimer": notice_policy.DISCLAIMER,
                           "disclaimer_version": notice_policy.DISCLAIMER_VERSION},
        }
        notices = {"RISK_NOTICE": notice_policy.DISCLAIMER_MD, "USER_NOTICE": notice_policy.DISCLAIMER_MD}
        rules = {"small_cap": {"top_n": 5}}
        return sc, cb, fb, plan, notices, rules

    def test_consistent_outputs_pass(self):
        sc, cb, fb, plan, notices, rules = self._fixture()
        with tempfile.TemporaryDirectory() as td:
            log_path = Path(td) / "chk.log"
            res = consistency.check_outputs(sc, cb, fb, plan=plan, notices=notices,
                                            rules=rules, log_path=log_path)
            self.assertTrue(res["ok"], res["failed"])
            self.assertTrue(log_path.exists())

    def test_weight_sum_mismatch_detected(self):
        sc, cb, fb, plan, notices, rules = self._fixture()
        plan = json.loads(json.dumps(plan))
        plan["cash"] = 0.30
        with tempfile.TemporaryDirectory() as td:
            res = consistency.check_outputs(sc, cb, fb, plan=plan, notices=notices,
                                            rules=rules, log_path=Path(td) / "c.log")
            self.assertFalse(res["ok"])
            names = [c["name"] for c in res["failed"]]
            self.assertIn("plan_weights_sum_to_one", names)

    def test_data_source_contradiction_detected(self):
        sc, cb, fb, plan, notices, rules = self._fixture()
        sc = dict(sc, input_source="示例标的池 sample")
        with tempfile.TemporaryDirectory() as td:
            res = consistency.check_outputs(sc, cb, fb, plan=plan, notices=notices,
                                            rules=rules, log_path=Path(td) / "c.log")
            self.assertFalse(res["ok"])
            names = [c["name"] for c in res["failed"]]
            self.assertIn("small_cap_data_source_matches_input_source", names)

    def test_missing_disclaimer_detected(self):
        sc, cb, fb, plan, notices, rules = self._fixture()
        notices = {"RISK_NOTICE": "# no disclaimer", "USER_NOTICE": notice_policy.DISCLAIMER_MD}
        with tempfile.TemporaryDirectory() as td:
            res = consistency.check_outputs(sc, cb, fb, plan=plan, notices=notices,
                                            rules=rules, log_path=Path(td) / "c.log")
            self.assertFalse(res["ok"])
            names = [c["name"] for c in res["failed"]]
            self.assertIn("RISK_NOTICE_has_disclaimer", names)

    def test_weekly_check(self):
        records = [_make_record(f"2026-12-{d:02d}", "fallback") for d in range(14, 20)]
        records += [_make_record(f"2026-12-{d:02d}", "realtime_tencent") for d in range(21, 26)]
        summary = weekly_mod.build_weekly(records)
        with tempfile.TemporaryDirectory() as td:
            res = consistency.check_weekly(summary, records, log_path=Path(td) / "c.log")
            self.assertTrue(res["ok"], res["failed"])

        # 人为把 health 改回 RED -> 应被检出
        bad = json.loads(json.dumps(summary))
        bad["data_source_health"]["small_cap"] = {"health": "RED", "fallback_type": "transient"}
        with tempfile.TemporaryDirectory() as td:
            res2 = consistency.check_weekly(bad, records, log_path=Path(td) / "c.log")
            self.assertFalse(res2["ok"])
            names = [c["name"] for c in res2["failed"]]
            self.assertIn("weekly_small_cap_health_matches_latest_record", names)


if __name__ == "__main__":
    unittest.main()
