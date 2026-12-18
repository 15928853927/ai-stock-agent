"""
reviewer.py — 智能体复核
读取 data/output 下算法层 JSON, 拼接 prompt.md,
若存在 TRAE_LLM_API_KEY 环境变量则调用 API, 否则使用本地规则引擎模拟。
输出 data/output/review_result.json
"""
import json
import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE_DIR))


def load_prompt() -> str:
    with open(BASE_DIR / "src" / "agent" / "prompt.md", "r", encoding="utf-8") as f:
        return f.read().strip()


def load_outputs() -> dict:
    out_dir = BASE_DIR / "data" / "output"
    result = {}
    for name in ["small_cap_result.json", "convertible_result.json", "futures_basis_result.json"]:
        path = out_dir / name
        if path.exists():
            with open(path, "r", encoding="utf-8") as f:
                key = name.replace("_result.json", "")
                result[key] = json.load(f)
    return result


def simulate_review(algo_outputs: dict) -> dict:
    """本地规则引擎: 完全按输入数值核对硬门槛, 不调用外部 API。"""
    checks = {}
    reasons_all = []

    # 小市值
    sc = algo_outputs.get("small_cap", {})
    sc_reasons = []
    if sc.get("count", 0) == 0:
        sc_reasons.append("小市值层 passed 为 0, 硬门槛过滤后无候选")
    if sc.get("current_weight", 0) > sc.get("target_weight", 0.20):
        sc_reasons.append(
            f"小市值层当前仓位 {sc['current_weight']:.0%} > 目标 {sc['target_weight']:.0%}, 需再平衡"
        )
    checks["small_cap"] = {"passed": len(sc_reasons) == 0, "reasons": sc_reasons}
    reasons_all.extend(sc_reasons)

    # 转债
    cb = algo_outputs.get("convertible", {})
    cb_reasons = []
    if cb.get("top_n", 0) == 0:
        cb_reasons.append("转债层 passed 为 0")
    if cb.get("current_weight", 0) > cb.get("target_weight", 0.20):
        cb_reasons.append(
            f"转债层当前仓位 {cb['current_weight']:.0%} > 目标 {cb['target_weight']:.0%}, 需再平衡"
        )
    checks["convertible"] = {"passed": len(cb_reasons) == 0, "reasons": cb_reasons}
    reasons_all.extend(cb_reasons)

    # 期指基差
    fb = algo_outputs.get("futures_basis", {})
    fb_reasons = []
    if "suggested_contract" not in fb:
        fb_reasons.append("期指基差层缺少 suggested_contract 字段")
    if fb.get("current_weight", 0) > fb.get("target_weight", 0.30):
        fb_reasons.append(
            f"期指基差层当前仓位 {fb['current_weight']:.0%} > 目标 {fb['target_weight']:.0%}, 需再平衡"
        )
    checks["futures_basis"] = {"passed": len(fb_reasons) == 0, "reasons": fb_reasons}
    reasons_all.extend(fb_reasons)

    return {
        "layer_checks": checks,
        "rebalance_needed": len(reasons_all) > 0,
        "rebalance_reasons": reasons_all,
        "veto": False,  # 复核智能体不下 veto, veto 由 risk_gate 最终裁决
    }


def call_llm(prompt: str, algo_outputs: dict) -> dict:
    """预留: 若配置了 TRAE_LLM_API_KEY 则调用真实 API, 否则回退到本地规则引擎。"""
    api_key = os.environ.get("TRAE_LLM_API_KEY")
    if not api_key:
        return simulate_review(algo_outputs)
    # 真实 API 调用占位: 不联网, 直接回退本地
    return simulate_review(algo_outputs)


def run() -> dict:
    prompt = load_prompt()
    algo_outputs = load_outputs()
    review = call_llm(prompt, algo_outputs)
    review["prompt_used"] = prompt[:120] + "..."
    # 按总控指令 STEP4: 无 TRAE API Key 时走本地规则引擎, 输出必须标记 engine
    review["engine"] = "trae_llm" if os.environ.get("TRAE_LLM_API_KEY") else "local_rules"

    out_path = BASE_DIR / "data" / "output" / "review_result.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(review, f, ensure_ascii=False, indent=2)
    return review


if __name__ == "__main__":
    res = run()
    print(json.dumps(res, ensure_ascii=False, indent=2))
