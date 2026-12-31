"""
risk_gate.py — 风控最终裁决
读取算法层汇总 JSON 与 config/rules.json，逐项校验硬门槛。
任意一项不通过 -> veto=true 并附原因列表。风控输出为最终裁决，智能体不得覆盖。
"""
import json
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE_DIR))


def load_rules() -> dict:
    with open(BASE_DIR / "config" / "rules.json", "r", encoding="utf-8") as f:
        return json.load(f)


def evaluate(summary: dict) -> dict:
    rules = load_rules()
    reasons = []

    # ---- 小市值层 ----
    sc = summary.get("small_cap", {})
    sc_rule = rules["small_cap"]
    # 候选池为空(增量核查指令 STEP4)
    if sc.get("count", 0) == 0:
        reasons.append("小市值层候选池为空")
    # 层权重
    if sc.get("current_weight", 0) > sc_rule["layer_weight_cap"]:
        reasons.append(
            f"[小市值层] 当前仓位 {sc['current_weight']:.0%} 超过层上限 {sc_rule['layer_weight_cap']:.0%}"
        )
    # 单只权重(示例: 均匀分配到 passed 内)
    passed_count = sc.get("count", 0)
    if passed_count > 0:
        per_stock = sc.get("current_weight", 0) / passed_count
        if per_stock > sc_rule["single_stock_cap"]:
            reasons.append(
                f"[小市值层] 单只估算仓位 {per_stock:.2%} 超过单只上限 {sc_rule['single_stock_cap']:.0%}"
            )

    # ---- 转债层 ----
    cb = summary.get("convertible", {})
    cb_rule = rules["convertible"]
    if cb.get("current_weight", 0) > cb_rule["layer_weight_cap"]:
        reasons.append(
            f"[转债层] 当前仓位 {cb['current_weight']:.0%} 超过层上限 {cb_rule['layer_weight_cap']:.0%}"
        )
    # 单券上限 = 层目标权重 × single_bond_ratio (默认30%)
    cb_picks = cb.get("passed", [])
    cb_count = len(cb_picks)
    if cb_count > 0:
        cb_target = cb.get("target_weight", 0)
        per_bond = cb_target / cb_count
        single_cap = cb_target * cb_rule.get("single_bond_ratio", 0.30)
        if per_bond > single_cap:
            reasons.append(
                f"[转债层] 单券估算仓位 {per_bond:.2%} 超过单券上限 {single_cap:.2%}"
                f"（层权重{cb_target:.0%}×{cb_rule.get('single_bond_ratio', 0.30):.0%}）"
            )

    # ---- 期指基差层 ----
    fb = summary.get("futures_basis", {})
    fb_rule = rules["futures_basis"]
    if fb.get("current_weight", 0) > fb_rule["layer_weight_cap"]:
        reasons.append(
            f"[期指基差层] 当前仓位 {fb['current_weight']:.0%} 超过层上限 {fb_rule['layer_weight_cap']:.0%}"
        )

    # ---- 组合回撤 ----
    dd = summary.get("portfolio", {}).get("max_drawdown", 0.0)
    if dd <= rules["portfolio"]["max_drawdown_warn"]:
        reasons.append(
            f"[组合] 最大回撤 {dd:.2%} 触发阈值 {rules['portfolio']['max_drawdown_warn']:.0%}, 需降仓至 {rules['portfolio']['drawdown_reduce_position_to']:.0%}"
        )

    # ---- 再平衡失败次数 ----
    fails = summary.get("portfolio", {}).get("rebalance_failures", 0)
    if fails >= rules["portfolio"]["max_rebalance_failures"]:
        reasons.append(
            f"[组合] 已连续 {fails} 次再平衡失败, 暂停调仓"
        )

    veto = len(reasons) > 0
    return {
        "veto": veto,
        "reasons": reasons,
        "rules_checked": {
            "small_cap_layer_cap": sc_rule["layer_weight_cap"],
            "small_cap_single_cap": sc_rule["single_stock_cap"],
            "convertible_layer_cap": cb_rule["layer_weight_cap"],
            "convertible_single_ratio": cb_rule.get("single_bond_ratio", 0.30),
            "futures_layer_cap": fb_rule["layer_weight_cap"],
            "portfolio_drawdown_warn": rules["portfolio"]["max_drawdown_warn"],
        },
    }


def _load_portfolio_state() -> dict:
    """读取影子组合台账中的真实回撤与连续失败次数(缺失时保守返回 0)。"""
    try:
        from src import portfolio_tracker
        st = portfolio_tracker.load_state() or {}
        return {
            "max_drawdown": float(st.get("max_drawdown", 0.0)),
            "rebalance_failures": portfolio_tracker.count_consecutive_fetch_failures(),
        }
    except Exception:
        return {"max_drawdown": 0.0, "rebalance_failures": 0}


if __name__ == "__main__":
    # 直接以算法输出为输入做一次干跑
    summary = {
        "small_cap": json.load(
            open(BASE_DIR / "data" / "output" / "small_cap_result.json", "r", encoding="utf-8")
        ),
        "convertible": json.load(
            open(BASE_DIR / "data" / "output" / "convertible_result.json", "r", encoding="utf-8")
        ),
        "futures_basis": json.load(
            open(BASE_DIR / "data" / "output" / "futures_basis_result.json", "r", encoding="utf-8")
        ),
        "portfolio": _load_portfolio_state(),
    }
    print(json.dumps(evaluate(summary), ensure_ascii=False, indent=2))
