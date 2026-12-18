"""
agent_audit.py — 智能体复核结果抽样审计

读取 data/output/review_result.json 和 algo_summary.json，
抽样检查 layer_checks 的 passed/reasons 是否与算法输出一致：
  - small_cap：review.passed 是否与 small_cap.count > 0 一致
  - convertible：review.passed 是否与 convertible.top_n > 0 一致
  - futures_basis：review.passed 是否与基差数据非空一致

每次运行追加 3 行（每层 1 行）到 logs/agent_audit.jsonl，只追加不覆盖。

字段：audit_time / engine / layer / review_passed / algo_passed / consistent / discrepancy

当前 reviewer 走 local_rules，engine 标 "local_rules"。
等智能体 API 可用后，每周运行一次 agent_audit.py 做人工校验。
"""
import json
import sys
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
REVIEW_PATH = BASE_DIR / "data" / "output" / "review_result.json"
ALGO_PATH = BASE_DIR / "data" / "output" / "algo_summary.json"
OUTPUT_PATH = BASE_DIR / "logs" / "agent_audit.jsonl"

ENGINE = "local_rules"


def _load_json(path: Path) -> dict:
    if not path.exists():
        print(f"[错误] 文件不存在: {path}", file=sys.stderr)
        sys.exit(1)
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _algo_passed(layer: str, algo: dict) -> tuple[bool, str]:
    """根据算法输出判定该层是否有有效结果"""
    if layer == "small_cap":
        count = algo.get("small_cap", {}).get("count", 0)
        return count > 0, f"count={count}"
    if layer == "convertible":
        top_n = algo.get("convertible", {}).get("top_n", 0)
        return top_n > 0, f"top_n={top_n}"
    if layer == "futures_basis":
        fb = algo.get("futures_basis", {})
        ic = fb.get("IC_annualized")
        im = fb.get("IM_annualized")
        non_empty = ic is not None and im is not None
        return non_empty, f"IC_annualized={ic}, IM_annualized={im}"
    return False, "unknown_layer"


def main():
    review = _load_json(REVIEW_PATH)
    algo = _load_json(ALGO_PATH)

    layer_checks = review.get("layer_checks", {})
    audit_time = datetime.now().isoformat(timespec="seconds")

    records = []
    for layer in ["small_cap", "convertible", "futures_basis"]:
        chk = layer_checks.get(layer, {})
        review_passed = bool(chk.get("passed"))
        algo_passed, algo_detail = _algo_passed(layer, algo)
        consistent = (review_passed == algo_passed)

        if consistent:
            discrepancy = None
        else:
            discrepancy = (
                f"review.passed={review_passed} 与算法输出判定 algo_passed={algo_passed} 不一致 "
                f"({algo_detail}); review.reasons={chk.get('reasons', [])}"
            )

        records.append({
            "audit_time": audit_time,
            "engine": ENGINE,
            "layer": layer,
            "review_passed": review_passed,
            "algo_passed": algo_passed,
            "algo_detail": algo_detail,
            "consistent": consistent,
            "discrepancy": discrepancy,
        })

    # 追加写入 jsonl
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(OUTPUT_PATH, "a", encoding="utf-8") as f:
        for rec in records:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    # 打印本次审计结果
    print(f"智能体审计完成 @ {audit_time} (engine={ENGINE})")
    print(f"已追加 {len(records)} 条到 {OUTPUT_PATH}")
    print("-" * 60)
    for rec in records:
        flag = "✅" if rec["consistent"] else "⚠️"
        print(f"  {flag} {rec['layer']}: review_passed={rec['review_passed']}, "
              f"algo_passed={rec['algo_passed']} ({rec['algo_detail']}), "
              f"consistent={rec['consistent']}")
        if rec["discrepancy"]:
            print(f"     discrepancy: {rec['discrepancy']}")


if __name__ == "__main__":
    main()
