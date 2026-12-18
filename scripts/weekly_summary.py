"""
weekly_summary.py — 从 run_history.jsonl 生成首份周报
输出: data/output/weekly_summary.json
"""
import json
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
HISTORY_PATH = BASE_DIR / "logs" / "run_history.jsonl"
OUTPUT_PATH = BASE_DIR / "data" / "output" / "weekly_summary.json"

# 已知持续回退的层 (等 wmshare 凭证接入, 属预期状态, 标黄不标红)
KNOWN_PERSISTENT_FALLBACK = ["small_cap"]


def load_history() -> list:
    if not HISTORY_PATH.exists():
        return []
    records = []
    with open(HISTORY_PATH, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    return records


def build_weekly(records: list) -> dict:
    # 只统计 trading_day=true 的记录
    trading = [r for r in records if r.get("trading_day") is True]
    fetch_failed = [r for r in records if r.get("fetch_failed") is True]

    veto_days = sum(1 for r in trading if r.get("veto") is True)
    veto_reasons_all = []
    for r in trading:
        veto_reasons_all.extend(r.get("veto_reasons", []))

    # picks 变化次数: 对比相邻两天的 small_cap_picks
    picks_changes = 0
    prev_sc = None
    prev_cb = None
    for r in trading:
        sc = r.get("small_cap_picks", [])
        cb = r.get("convertible_picks", [])
        if prev_sc is not None and set(sc) != set(prev_sc):
            picks_changes += 1
        if prev_cb is not None and set(cb) != set(prev_cb):
            picks_changes += 1
        prev_sc, prev_cb = sc, cb

    # 数据源回退天数 + 回退类型判定
    ds_fallback_days = {"small_cap": 0, "convertible": 0, "futures": 0}
    for r in trading:
        ds = r.get("data_sources", {})
        if ds.get("small_cap", "").startswith("fallback"):
            ds_fallback_days["small_cap"] += 1
        if ds.get("convertible", "").startswith("fallback"):
            ds_fallback_days["convertible"] += 1
        if ds.get("futures", "").startswith("fallback") or "fallback" in ds.get("futures", ""):
            ds_fallback_days["futures"] += 1

    # 数据源健康度: 区分持续fallback(黄) vs 临时回退(红) vs 稳定realtime(绿)
    n = max(len(trading), 1)
    ds_health = {}
    for k, v in ds_fallback_days.items():
        ratio = v / n
        is_persistent = k in KNOWN_PERSISTENT_FALLBACK and v == len(trading) and len(trading) > 0
        if v == 0:
            health = "GREEN"
            note = "realtime 稳定"
            fallback_type = "none"
        elif is_persistent:
            health = "YELLOW"
            note = "已知持续状态，等 wmshare 凭证"
            fallback_type = "persistent"
        else:
            health = "RED"
            note = "意外回退，需排查数据源"
            fallback_type = "transient"
        ds_health[k] = {
            "fallback_days": v,
            "fallback_ratio": round(ratio, 2),
            "fallback_type": fallback_type,
            "health": health,
            "note": note,
        }

    summary = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "total_records": len(records),
        "trading_day_records": len(trading),
        "fetch_failed_records": len(fetch_failed),
        "veto_days": veto_days,
        "veto_reasons": list(set(veto_reasons_all)),
        "picks_changes": picks_changes,
        "data_source_fallback_days": ds_fallback_days,
        "data_source_health": ds_health,
        "known_persistent_fallback": KNOWN_PERSISTENT_FALLBACK,
    }

    # 样本不足标注
    if len(trading) < 5:
        summary["sample_note"] = f"样本不足，当前{len(trading)}条记录，需至少5个交易日"
        summary["days_until_valid"] = 5 - len(trading)

    return summary


def main():
    records = load_history()
    summary = build_weekly(records)

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)

    print(f"周报已生成: {OUTPUT_PATH}")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
