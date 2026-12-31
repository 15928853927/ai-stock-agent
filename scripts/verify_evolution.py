"""
verify_evolution.py — 可验证的自主进化演练（独立临时库，不污染生产经验库）

验证两件事并输出标准化报告 data/research/evolution_verification.json/.md：
  1) 自动逻辑迭代：linear_v1 → trend_tilt_v2 自动晋升，指标改善可量化
  2) 自动参数调参：min_score 在边界内自动调整
  3) 自动回滚：新版本实盘样本恶化后自动回退父版本
  4) 响应延迟 <= 5 分钟
"""
from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.strategy import auction_momentum, evolution, schema  # noqa: E402

CN = timezone(timedelta(hours=8))


def _rules() -> dict:
    return json.loads((BASE_DIR / "config" / "rules.json").read_text(encoding="utf-8"))


def _feature(kind, code):
    if kind == "A":
        vol, strength, fmv, yamt = 0.25, 0.0, 5.5e9, 1.0e9
    else:
        vol, strength, fmv, yamt = 0.08, 1.0, 15.0e9, 4.5e8
    return {"code": code, "name": f"{kind}-{code}", "board": "sh_main", "is_st": False,
            "price": 10.3, "pre_close": 10.0, "change_pct": 0.0425, "auction_gap": 0.0425,
            "auction_vol_ratio": vol, "strength": strength, "float_mv": fmv,
            "listed_days": 1000.0, "yesterday_limit_up": True, "yesterday_boards": 1,
            "yesterday_amount": yamt, "yesterday_turnover": yamt / fmv,
            "yesterday_pct_chg": 10.0, "missing_fields": []}


def verify_logic_and_rollback() -> dict:
    rules = _rules()
    rules["auction_momentum"]["max_positions"] = 1
    rules["evolution"].update({
        "min_samples_for_update": 6, "min_days_for_update": 4,
        "min_improvement": 0.002, "max_changes_per_day": 1,
        "max_response_latency_seconds": 300, "rollback_min_samples": 4,
        "rollback_net_return_threshold": -0.005, "param_bounds": {},
        "logic_profiles": ["linear_v1", "trend_tilt_v2"]})
    with tempfile.TemporaryDirectory() as td:
        evo = evolution.StrategyEvolution(db_path=Path(td) / "evo.db", rules=rules)
        active = evo.ensure_strategy("auction_momentum", rules["auction_momentum"])
        dates = [f"2026-11-{d:02d}" for d in range(2, 8)]
        for d in dates:
            evo.record_signals("auction_momentum", d, f"{d}T09:24:30+08:00", [
                {"code": "sh600001", "score": 0.75, "price": 10.3,
                 "features": _feature("A", "sh600001")},
                {"code": "sh600002", "score": 0.70, "price": 10.3,
                 "features": _feature("B", "sh600002")}], version="v1")
        now = datetime(2026, 11, 8, 15, 5, tzinfo=CN)
        last = None
        for d in dates:
            last = evo.ingest_outcomes("auction_momentum", d,
                                       {"sh600001": {"return_1d": -0.05},
                                        "sh600002": {"return_1d": 0.10}}, at=now)
        after = evo.status("auction_momentum")
        neg_dates = [f"2026-11-{d:02d}" for d in range(9, 13)]
        for d in neg_dates:
            evo.record_signals("auction_momentum", d, f"{d}T09:24:30+08:00", [
                {"code": "sh600009", "score": 0.7, "price": 10.3,
                 "features": _feature("A", "sh600009")}], version="v2")
        rb = None
        for d in neg_dates:
            rb = evo.ingest_outcomes("auction_momentum", d,
                                     {"sh600009": {"return_1d": -0.08}}, at=now)
        return {
            "initial_version": active["version"],
            "promotion": last["evolution"],
            "latency_ms": last["latency_ms"],
            "latency_ok": last["latency_ok"],
            "objective_improvement": after.get("objective_improvement_vs_baseline"),
            "after_metrics": after.get("metrics"),
            "baseline_metrics": after.get("baseline_metrics"),
            "rollback": rb["evolution"],
            "final_version": evo.get_active("auction_momentum")["version"],
            "version_count": len(evo.list_versions("auction_momentum")),
        }


def verify_param_tuning() -> dict:
    rules = _rules()
    rules["auction_momentum"]["max_positions"] = 2
    rules["evolution"].update({
        "min_samples_for_update": 10, "min_days_for_update": 4,
        "min_improvement": 0.0005, "max_param_step_pct": 0.20,
        "max_changes_per_day": 1,
        "param_bounds": {"auction_momentum": {"min_score": [0.45, 0.70]}},
        "logic_profiles": ["linear_v1"]})

    def fake_filter(f, params):
        return ["low_score"] if f.get("x", 0) < float(params.get("min_score", 0.55)) else []

    def fake_score(f, params, profile="linear_v1"):
        return float(f.get("x", 0))

    with tempfile.TemporaryDirectory() as td:
        evo = evolution.StrategyEvolution(db_path=Path(td) / "evo.db", rules=rules)
        active = evo.ensure_strategy("auction_momentum", rules["auction_momentum"])
        dates = [f"2026-10-{d:02d}" for d in range(8, 14)]
        for i, d in enumerate(dates):
            bad_x = 0.64 if i == 0 else 0.68
            evo.record_signals("auction_momentum", d, f"{d}T09:24:30+08:00", [
                {"code": "sh600001", "score": 0.75, "price": 10.0,
                 "features": {"x": 0.75, "code": "sh600001"}},
                {"code": "sh600002", "score": bad_x, "price": 10.0,
                 "features": {"x": bad_x, "code": "sh600002"}}], version="v1")
        now = datetime(2026, 10, 15, 15, 5, tzinfo=CN)
        last = None
        with mock.patch.object(auction_momentum, "filter_features", side_effect=fake_filter), \
             mock.patch.object(auction_momentum, "score_features", side_effect=fake_score):
            for d in dates:
                last = evo.ingest_outcomes(
                    "auction_momentum", d,
                    {"sh600001": {"return_1d": 0.10}, "sh600002": {"return_1d": -0.15}}, at=now)
            status = evo.status("auction_momentum")
        return {
            "before_min_score": active["params"].get("min_score"),
            "after_min_score": status["params"].get("min_score"),
            "evolution": last["evolution"],
            "latency_ms": last["latency_ms"],
            "latency_ok": last["latency_ok"],
            "objective_improvement": status.get("objective_improvement_vs_baseline"),
        }


def main() -> int:
    logic = verify_logic_and_rollback()
    param = verify_param_tuning()
    passed = (
        logic["promotion"].get("action") == "promote"
        and logic["promotion"].get("logic_profile") == "trend_tilt_v2"
        and logic["rollback"].get("action") == "rollback"
        and logic["final_version"] == "v1"
        and param["evolution"].get("action") == "promote"
        and param["after_min_score"] > param["before_min_score"]
        and logic["latency_ok"] and param["latency_ok"]
    )
    rep = {
        "report_type": "evolution_verification",
        "generated_at": schema.iso_now(),
        "passed": passed,
        "logic_iteration_and_rollback": logic,
        "parameter_adaptation": param,
        "limitations": [
            "本演练使用独立临时经验库与受控样本，验证进化链路与边界，不代表真实盘面收益",
            "真实盘中数据需由 strategy_daemon 连续采集并由 daily_self_evaluate 每日自评",
        ],
    }
    out_dir = BASE_DIR / "data" / "research"
    schema.atomic_write_json(out_dir / "evolution_verification.json", rep)
    md = [
        "# 自主进化能力验证报告", "",
        f"- 生成时间：{rep['generated_at']}",
        f"- 验证结论：**{'PASS' if passed else 'FAIL'}**", "",
        "## 1. 自动逻辑迭代与回滚",
        f"- 初始版本：{logic['initial_version']}",
        f"- 自动晋升：{logic['promotion'].get('from')} → {logic['promotion'].get('to')}，"
        f"逻辑剖面={logic['promotion'].get('logic_profile')}",
        f"- 参数/逻辑变化：{logic['promotion'].get('change')}",
        f"- 基线目标值：{logic['baseline_metrics'].get('objective')} → "
        f"晋升后目标值：{logic['after_metrics'].get('objective')} "
        f"(提升 {logic['objective_improvement']})",
        f"- 响应延迟：{logic['latency_ms']} ms（≤300000 ms：{logic['latency_ok']}）",
        f"- 实盘样本恶化后自动回滚：{logic['rollback'].get('action')} "
        f"{logic['rollback'].get('from')} → {logic['rollback'].get('to')}，最终版本={logic['final_version']}",
        "", "## 2. 自动参数调参",
        f"- min_score：{param['before_min_score']} → {param['after_min_score']}",
        f"- 晋升记录：{param['evolution'].get('action')} "
        f"{param['evolution'].get('from')} → {param['evolution'].get('to')}",
        f"- 目标值提升：{param['objective_improvement']}",
        f"- 响应延迟：{param['latency_ms']} ms（≤300000 ms：{param['latency_ok']}）",
        "", "## 3. 局限", "",
    ] + [f"- {x}" for x in rep["limitations"]] + [""]
    schema.atomic_write_text(out_dir / "evolution_verification.md", "\n".join(md))
    print(json.dumps({"passed": passed, "logic": logic["promotion"].get("action"),
                      "rollback": logic["rollback"].get("action"),
                      "param": param["evolution"].get("action")}, ensure_ascii=False))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
