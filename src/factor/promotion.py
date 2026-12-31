"""
promotion.py — 因子权重晋升闸门 (P7)

新候选模型必须同时通过:
  1) 样本外累计净收益不明显低于当前生效模型
  2) 相对基线的超额收益为正且不明显低于当前生效模型
  3) 最大回撤/夏普不明显恶化
  4) 权重集中度: 单因子权重 <= 0.40, 有效因子数 >= 2
  5) 连续 2 个独立检验窗口(oos_start/oos_end/n_periods 不同)通过后才晋升; 任一窗口不通过则 pending 清零

晋升动作: 备份当前模型 -> 写入 candidate -> 更新注册表; 失败不修改 config/factor_model.json。
所有函数为纯逻辑 + 显式路径参数, 便于测试与回滚。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

DEFAULT_GATE = {
    "max_single_weight": 0.40,
    "min_factors": 2,
    "max_cum_degrade": 0.001,
    "max_excess_degrade": 0.001,
    "min_excess_required": 0.0,
    "max_dd_degrade": 0.015,
    "max_sharpe_degrade": 0.05,
    "require_consecutive_passes": 2,
}


def extract_metrics(report: dict, model: dict | None = None) -> dict:
    """从 factor_walkforward 报告 + 模型权重提取晋升评估指标。"""
    oos = report.get("oos") or {}
    wf = oos.get("walkforward") or {}
    st = wf.get("strategy") or {}
    weights = dict((model or report.get("final_model") or {}).get("weights") or {})
    max_w = round(max(weights.values()), 4) if weights else None
    n_factors = sum(1 for v in weights.values() if isinstance(v, (int, float)) and v > 0.01)
    return {
        "oos_cum": st.get("cumulative_return"),
        "oos_annual": st.get("annualized_return"),
        "oos_max_dd": st.get("max_drawdown"),
        "oos_sharpe": st.get("sharpe"),
        "excess_cum": wf.get("excess_cumulative"),
        "win_rate_vs_baseline": wf.get("win_rate_vs_baseline"),
        "n_periods": oos.get("n_periods"),
        "oos_start": oos.get("start"),
        "oos_end": oos.get("end"),
        "baseline_cum": (oos.get("baseline") or {}).get("cumulative_return"),
        "weights": weights,
        "max_weight": max_w,
        "n_factors": n_factors,
        "fitted_on": (report.get("final_model") or {}).get("fitted_on"),
    }


def check_gate(candidate: dict, active: dict, cfg: dict | None = None) -> tuple[bool, list[str]]:
    """ absolutes + relative 闸门检查; 返回 (是否通过, 未通过原因列表)。"""
    c = {**DEFAULT_GATE, **(cfg or {})}
    reasons: list[str] = []
    cum, ex = candidate.get("oos_cum"), candidate.get("excess_cum")
    if cum is None or ex is None:
        return False, ["候选模型 OOS 指标缺失"]
    a_cum, a_ex = active.get("oos_cum"), active.get("excess_cum")
    if a_cum is not None and cum < float(a_cum) - float(c["max_cum_degrade"]):
        reasons.append(f"OOS累计净收益退化: 候选{cum:.4f} < 现有{a_cum:.4f} - {c['max_cum_degrade']}")
    if float(ex) <= float(c["min_excess_required"]):
        reasons.append(f"未跑赢基线: 超额={ex:.4f} <= {c['min_excess_required']}")
    if a_ex is not None and float(ex) < float(a_ex) - float(c["max_excess_degrade"]):
        reasons.append(f"超额收益退化: 候选{ex:.4f} < 现有{a_ex:.4f} - {c['max_excess_degrade']}")
    dd, a_dd = candidate.get("oos_max_dd"), active.get("oos_max_dd")
    if dd is not None and a_dd is not None and float(dd) < float(a_dd) - float(c["max_dd_degrade"]):
        reasons.append(f"最大回撤恶化: 候选{dd:.4f} < 现有{a_dd:.4f} - {c['max_dd_degrade']}")
    sh, a_sh = candidate.get("oos_sharpe"), active.get("oos_sharpe")
    if sh is not None and a_sh is not None and float(sh) < float(a_sh) - float(c["max_sharpe_degrade"]):
        reasons.append(f"夏普恶化: 候选{sh:.4f} < 现有{a_sh:.4f} - {c['max_sharpe_degrade']}")
    mw = candidate.get("max_weight")
    if mw is not None and float(mw) > float(c["max_single_weight"]):
        reasons.append(f"单因子权重超限: {mw:.4f} > {c['max_single_weight']}")
    if int(candidate.get("n_factors") or 0) < int(c["min_factors"]):
        reasons.append(f"有效因子数不足: {candidate.get('n_factors')} < {c['min_factors']}")
    return len(reasons) == 0, reasons


def decide_promotion(candidate: dict, active: dict, pending: dict | None,
                     cfg: dict | None = None, now: str | None = None) -> dict:
    """基于闸门结果与待定候选状态决定 promote / pending / reject。

    pending 结构: {"passed_gate": True, "metrics": {...}, "recorded_at": "..."}
    """
    c = {**DEFAULT_GATE, **(cfg or {})}
    now = now or datetime.now().isoformat(timespec="seconds")
    passed, reasons = check_gate(candidate, active, c)
    if not passed:
        return {"decision": "reject", "reasons": reasons, "pending": None, "metrics": candidate}
    need = max(1, int(c["require_consecutive_passes"]))
    if need <= 1:
        return {"decision": "promote", "reasons": ["闸门通过(单次晋升模式)"], "pending": None,
                "metrics": candidate}
    prev_m = None
    if isinstance(pending, dict) and pending.get("passed_gate"):
        prev_m = pending.get("metrics") or {}
    if prev_m:
        # 检验窗口身份由 OOS 起止与期数决定，而非收益数值：
        # 同一历史窗口上即使候选收益更高，也不能算作第二个独立窗口。
        same_window = (
            prev_m.get("oos_end") == candidate.get("oos_end")
            and prev_m.get("oos_start") == candidate.get("oos_start")
            and prev_m.get("n_periods") == candidate.get("n_periods")
        )
        if not same_window:
            return {"decision": "promote",
                    "reasons": [f"连续 {need} 个独立检验窗口通过晋升闸门"],
                    "pending": None, "metrics": candidate}
        new_pending = {"passed_gate": True, "metrics": candidate, "recorded_at": now}
        return {"decision": "pending",
                "reasons": ["闸门通过, 但与待定候选为同一检验窗口, 更新待定指标并等待下一独立窗口"],
                "pending": new_pending, "metrics": candidate}
    new_pending = {"passed_gate": True, "metrics": candidate, "recorded_at": now}
    return {"decision": "pending",
            "reasons": [f"首次通过闸门, 需连续 {need} 个独立窗口通过方可晋升(当前 1/{need})"],
            "pending": new_pending, "metrics": candidate}


def apply_promotion(decision: dict, registry: dict, *, candidate_model_path, candidate_report_path,
                    active_model_path, active_report_path, history_dir, now: str | None = None) -> dict:
    """按 decision 执行文件层动作(纯文件操作, 便于测试注入路径)。

    返回更新后的 registry。仅在 decision=="promote" 时替换 active model。
    """
    from pathlib import Path
    import json
    import shutil

    now = now or datetime.now().isoformat(timespec="seconds")
    ts = datetime.fromisoformat(now).strftime("%Y%m%d_%H%M%S") if "T" in now else now.replace(":", "").replace("-", "_")
    reg: dict[str, Any] = dict(registry or {})
    history = list(reg.get("history") or [])
    action = decision.get("decision")
    rec = {"time": now, "action": action, "reasons": decision.get("reasons") or [],
           "metrics": decision.get("metrics") or {}}

    if action == "promote":
        hist_dir = Path(history_dir)
        hist_dir.mkdir(parents=True, exist_ok=True)
        active_mp, active_rp = Path(active_model_path), Path(active_report_path)
        if active_mp.exists():
            shutil.copy2(active_mp, hist_dir / f"factor_model_{ts}.json")
        if active_rp.exists():
            shutil.copy2(active_rp, hist_dir / f"factor_report_{ts}.json")
        cm, cr = Path(candidate_model_path), Path(candidate_report_path)
        if cm.exists() and active_mp.parent.exists():
            shutil.copy2(cm, active_mp)
        if cr.exists() and active_rp.parent.exists():
            shutil.copy2(cr, active_rp)
        reg["active"] = {
            "model_path": str(active_mp),
            "report_snapshot": str(active_rp),
            "metrics": decision.get("metrics") or {},
            "promoted_at": now,
            "previous_backup": f"factor_model_{ts}.json",
        }
        reg["pending"] = None
    elif action == "pending":
        reg["pending"] = decision.get("pending")
    elif action == "reject":
        reg["pending"] = None

    history.append(rec)
    reg["history"] = history[-100:]
    return reg
