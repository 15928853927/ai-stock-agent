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
sys.path.insert(0, str(BASE_DIR))
HISTORY_PATH = BASE_DIR / "logs" / "run_history.jsonl"
OUTPUT_PATH = BASE_DIR / "data" / "output" / "weekly_summary.json"

# 已知可能持续回退的层(等外部凭证/数据源修复)。是否仍属"持续"由最近窗口动态判定,
# 不再无条件挂在 known_persistent_fallback 上 (D10)。
KNOWN_PERSISTENT_FALLBACK = ["small_cap"]
# 健康度判定只看最近 N 个交易日, 避免历史回退记录永久把健康度钉在 RED
TRAILING_WINDOW = 5


def _is_fallback(value) -> bool:
    """数据源标记是否属于回退(sample/fallback 兜底)。"""
    return "fallback" in str(value or "").lower()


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
    # 只统计有效交易日记录(trading_day=true 且未取数失败)
    trading = [r for r in records if r.get("trading_day") is True and not r.get("fetch_failed")]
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

    # 数据源回退天数: 全历史 + 最近窗口(健康度只看最近窗口, 避免历史回退永久钉在 RED)
    layers = ("small_cap", "convertible", "futures")
    ds_fallback_days = {k: 0 for k in layers}
    for r in trading:
        ds = r.get("data_sources", {}) or {}
        for k in layers:
            if _is_fallback(ds.get(k, "")):
                ds_fallback_days[k] += 1

    trailing = trading[-TRAILING_WINDOW:]
    trailing_fallback_days = {k: 0 for k in layers}
    for r in trailing:
        ds = r.get("data_sources", {}) or {}
        for k in layers:
            if _is_fallback(ds.get(k, "")):
                trailing_fallback_days[k] += 1

    # 数据源健康度: 以最近一条有效记录为准(反映"当前是否正常"), 回退时再看最近窗口是否持续
    #   GREEN  = 最近记录非回退
    #   YELLOW = 最近记录回退, 且最近窗口全部回退, 且属于已知持续层
    #   RED    = 最近记录回退, 其他情况(意外回退)
    tn = max(len(trailing), 1)
    latest_src_map = (trading[-1].get("data_sources") or {}) if trading else {}
    ds_health = {}
    for k, v in trailing_fallback_days.items():
        latest_fallback = _is_fallback(latest_src_map.get(k, ""))
        is_persistent = (
            k in KNOWN_PERSISTENT_FALLBACK
            and len(trailing) > 0
            and v == len(trailing)
            and latest_fallback
        )
        if not trading:
            health = "GREEN"
            note = "暂无运行记录"
            fallback_type = "none"
        elif not latest_fallback:
            health = "GREEN"
            note = "realtime 稳定（最近记录非回退）"
            fallback_type = "none"
        elif is_persistent:
            health = "YELLOW"
            note = "已知持续状态，等外部凭证/数据源修复"
            fallback_type = "persistent"
        else:
            health = "RED"
            note = "最近记录出现意外回退，需排查数据源"
            fallback_type = "transient"
        ds_health[k] = {
            "window": len(trailing),
            "latest_source": str(latest_src_map.get(k, "")),
            "fallback_days": v,
            "total_fallback_days": ds_fallback_days[k],
            "fallback_ratio": round(v / tn, 2),
            "fallback_type": fallback_type,
            "health": health,
            "note": note,
        }

    # 已知持续回退列表动态化: 只有最近窗口全部回退时才保留 (D10)
    persistent_now = [
        k for k in KNOWN_PERSISTENT_FALLBACK
        if len(trailing) > 0 and trailing_fallback_days[k] == len(trailing)
    ]

    summary = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "total_records": len(records),
        "trading_day_records": len(trading),
        "fetch_failed_records": len(fetch_failed),
        "veto_days": veto_days,
        "veto_reasons": list(set(veto_reasons_all)),
        "picks_changes": picks_changes,
        "health_window": TRAILING_WINDOW,
        "data_source_fallback_days": ds_fallback_days,
        "data_source_health": ds_health,
        "known_persistent_fallback": persistent_now,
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

    # 一致性自检: 周报健康度必须与最新运行记录的数据源一致 (写 logs/consistency_check.log)
    try:
        from src.consistency import check_weekly
        chk = check_weekly(summary, records)
        if chk["ok"]:
            print("周报一致性自检: 通过")
        else:
            for f_item in chk["failed"]:
                print(f"[告警] 周报一致性自检失败: {f_item['name']} — {f_item['detail']}")
    except Exception as e:  # 自检失败不阻塞周报生成
        print(f"[告警] 周报一致性自检异常: {type(e).__name__}: {e}")

    print(f"周报已生成: {OUTPUT_PATH}")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
