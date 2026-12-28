"""
consistency.py — 产物一致性自检（P0 可信度整改）

扫描算法输出 / 再平衡计划 / 提示文件 / 周报之间可能存在的口径矛盾,
把结果追加到 logs/consistency_check.log（JSON Lines）并返回结构化结果。
只做检测与告警, 不修改任何产物, 不参与 risk_gate / reviewer 的裁决逻辑。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]
LOG_PATH = BASE_DIR / "logs" / "consistency_check.log"
TDX_DB = BASE_DIR / "data" / "tdx" / "tdx.db"


def _ck(name: str, ok: bool, detail: str = "") -> dict:
    return {"name": name, "ok": bool(ok), "detail": detail}


def _append_log(result: dict, log_path: Path | None = None) -> None:
    """追加一行 JSON 到一致性日志; 日志写失败不影响主流程。"""
    p = log_path or LOG_PATH
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(result, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _codes_in_boards(boards: set[str]) -> set[str] | None:
    """查询本地通达信 symbols 表中属于指定板块的代码; 库缺失/异常时返回 None 表示跳过该检查。"""
    if not TDX_DB.exists() or not boards:
        return None
    try:
        conn = sqlite3.connect(str(TDX_DB))
        try:
            rows = conn.execute(
                "SELECT code FROM symbols WHERE board IN (%s)" % ",".join("?" * len(boards)),
                tuple(sorted(boards)),
            ).fetchall()
        finally:
            conn.close()
        return {r[0] for r in rows}
    except sqlite3.Error:
        return None


def check_outputs(sc: dict, cb: dict, fb: dict, *, plan: dict | None = None,
                  notices: dict[str, str] | None = None, rules: dict | None = None,
                  log_path: Path | None = None) -> dict:
    """主流程产物自检。返回 {checked_at, ok, failed, checks}, 并追加日志。"""
    checks: list[dict] = []
    ds = sc.get("data_source", "")
    src_text = sc.get("input_source", "") or ""

    # 1. 小市值数据源与 input_source 描述一致
    if ds == "realtime_tencent":
        ok = ("腾讯" in src_text) and ("示例" not in src_text) and ("sample" not in src_text.lower())
        checks.append(_ck("small_cap_data_source_matches_input_source", ok,
                          f"data_source={ds}, input_source={src_text[:100]}"))
    elif ds == "fallback":
        ok = ("fundamentals.json" in src_text) or ("模拟" in src_text) or ("示例" in src_text)
        checks.append(_ck("small_cap_data_source_matches_input_source", ok,
                          f"data_source={ds}, input_source={src_text[:100]}"))
    else:
        checks.append(_ck("small_cap_data_source_matches_input_source", True,
                          f"未覆盖的 data_source={ds}，跳过内容比对"))

    # 2. 全市场候选池计数口径: universe >= candidates >= count
    picks = sc.get("passed", []) or []
    uni = sc.get("universe_size")
    cand = sc.get("candidates", 0)
    cnt = sc.get("count", 0)
    if uni is not None:
        checks.append(_ck("small_cap_counts_ordered", uni >= cand >= cnt,
                          f"universe={uni}, candidates={cand}, count={cnt}"))
    checks.append(_ck("small_cap_count_matches_passed", cnt == len(picks),
                      f"count={cnt}, len(passed)={len(picks)}"))

    # 3. filtered_summary 与 filtered_out_total 口径一致 (一只可命中多个原因, 故求和 >= 总数)
    ftotal = sc.get("filtered_out_total")
    if ftotal is not None:
        fsum = sum((sc.get("filtered_summary") or {}).values())
        checks.append(_ck("small_cap_filtered_summary_consistent", fsum >= ftotal,
                          f"sum(filtered_summary)={fsum}, filtered_out_total={ftotal}"))
        checks.append(_ck("small_cap_filtered_out_truncated", len(sc.get("filtered_out", [])) <= 100,
                          f"len(filtered_out)={len(sc.get('filtered_out', []))}"))

    # 4. picks 数量不超过 top_n, 且 fund_source 与层 data_source 一致
    top_n = ((rules or {}).get("small_cap") or {}).get("top_n", 5)
    checks.append(_ck("small_cap_pick_count_within_top_n", len(picks) <= top_n,
                      f"count={len(picks)}, top_n={top_n}"))
    if ds and picks:
        mismatched = [p.get("code") for p in picks if p.get("fund_source") not in (None, ds)]
        checks.append(_ck("small_cap_pick_fund_source_consistent", not mismatched,
                          f"data_source={ds}, mismatched={mismatched}"))

    # 5. 排除板块未泄漏进 picks
    excluded = set(sc.get("excluded_boards") or [])
    if excluded and picks:
        board_codes = _codes_in_boards(excluded)
        if board_codes is not None:
            leaked = [p.get("code") for p in picks if p.get("code") in board_codes]
            checks.append(_ck("small_cap_no_excluded_board_pick", not leaked,
                              f"excluded={sorted(excluded)}, leaked={leaked}"))

    # 6. 转债层数据源标记存在
    checks.append(_ck("convertible_has_premium_source", bool(cb.get("premium_source")),
                      f"premium_source={cb.get('premium_source')}"))
    checks.append(_ck("futures_has_basis_source", bool(fb.get("basis_source")),
                      f"basis_source={fb.get('basis_source')}"))

    # 7. 再平衡计划口径
    if plan:
        s = round(
            plan.get("small_cap", {}).get("target_weight", 0)
            + plan.get("convertible", {}).get("target_weight", 0)
            + plan.get("futures_basis", {}).get("target_weight", 0)
            + plan.get("cash", 0),
            4,
        )
        checks.append(_ck("plan_weights_sum_to_one", s == 1.0, f"sum={s}"))

        conc = plan.get("conclusion") or {}
        checks.append(_ck(
            "plan_has_conclusion",
            bool(conc.get("level")) and bool(conc.get("disclaimer")) and bool(conc.get("label")),
            f"level={conc.get('level')}, disclaimer_version={conc.get('disclaimer_version')}",
        ))

        missing_meta = []
        for layer in ("small_cap", "convertible"):
            for p in (plan.get(layer) or {}).get("picks", []):
                ev = p.get("evaluation") or {}
                if not ev.get("grade") or not ev.get("invalidation") or not ev.get("data_as_of"):
                    missing_meta.append(f"{layer}:{p.get('code')}")
        fb_data = plan.get("futures_basis")
        if fb_data:
            ev = fb_data.get("evaluation") or {}
            if not ev.get("grade") or not ev.get("invalidation") or not ev.get("data_as_of"):
                missing_meta.append("futures_basis")
        checks.append(_ck("evaluations_have_required_metadata", not missing_meta,
                          f"missing={missing_meta}"))

    # 8. 提示文件必须带免责声明
    if notices:
        for name, text in notices.items():
            body = text or ""
            ok = ("免责声明" in body) and ("不构成任何证券投资建议" in body)
            checks.append(_ck(f"{name}_has_disclaimer", ok, f"len={len(body)}"))

    result = {
        "checked_at": datetime.now().isoformat(timespec="seconds"),
        "scope": "outputs",
        "ok": all(c["ok"] for c in checks),
        "failed": [c for c in checks if not c["ok"]],
        "checks": checks,
    }
    _append_log(result, log_path)
    return result


def check_weekly(summary: dict, records: list[dict], *, log_path: Path | None = None) -> dict:
    """周报健康度与最新运行记录一致性检查。返回同结构结果并追加日志。"""
    checks: list[dict] = []
    trading = [r for r in records if r.get("trading_day") is True and not r.get("fetch_failed")]
    health = summary.get("data_source_health") or {}
    latest = trading[-1] if trading else None

    for key in ("small_cap", "convertible", "futures"):
        h = health.get(key) or {}
        if latest is None:
            checks.append(_ck(f"weekly_{key}_health_matches_latest_record", True, "无交易记录，跳过"))
            continue
        src = str((latest.get("data_sources") or {}).get(key, ""))
        fallback_now = "fallback" in src
        ok = True
        detail = f"latest_source={src}, health={h.get('health')}"
        if not fallback_now and h.get("fallback_type") != "none":
            ok = False
            detail = f"最新记录 {src} 非回退, 但周报 health={h.get('health')}/{h.get('fallback_type')}"
        elif fallback_now and h.get("health") == "GREEN":
            ok = False
            detail = f"最新记录 {src} 为回退, 但周报 health=GREEN"
        checks.append(_ck(f"weekly_{key}_health_matches_latest_record", ok, detail))

    persistent = list(summary.get("known_persistent_fallback") or [])
    if latest is not None:
        expected = [
            k for k in persistent
            if "fallback" in str((latest.get("data_sources") or {}).get(k, ""))
        ]
        checks.append(_ck("weekly_persistent_fallback_dynamic", persistent == expected,
                          f"persistent={persistent}, expected={expected}"))

    result = {
        "checked_at": datetime.now().isoformat(timespec="seconds"),
        "scope": "weekly",
        "ok": all(c["ok"] for c in checks),
        "failed": [c for c in checks if not c["ok"]],
        "checks": checks,
    }
    _append_log(result, log_path)
    return result
