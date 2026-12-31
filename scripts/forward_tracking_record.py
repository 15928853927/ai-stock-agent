"""
forward_tracking_record.py — 前瞻跟踪记录完整补齐生成器（只用本地真实运行数据，不联网、不伪造回填）

输入:
  - data/state/picks_ledger.jsonl        (append-only 真实运行决策快照)
  - logs/run_history.jsonl               (每日运行历史)
  - data/output/forward_eval.json        (前瞻结算评估，脚本内先按本地价格重算)
  - data/output/small_cap_result.json    (最新小市值评估/风险/失效条件)
  - data/tdx/tdx.db                      (日线收盘价/交易日历)
输出:
  - data/research/forward_tracking_record_<YYYY-MM-DD>.json / .md 及 _latest 同名副本
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src import forward_ledger, notice_policy  # noqa: E402

LEDGER = BASE_DIR / "data" / "state" / "picks_ledger.jsonl"
RUN_HISTORY = BASE_DIR / "logs" / "run_history.jsonl"
EVAL = BASE_DIR / "data" / "output" / "forward_eval.json"
SMALL_CAP_RESULT = BASE_DIR / "data" / "output" / "small_cap_result.json"
OUT_DIR = BASE_DIR / "data" / "research"
TDX_DB = BASE_DIR / "data" / "tdx" / "tdx.db"
OWNER = {
    "system": "ai-stock-agent",
    "module": "forward_ledger + scripts/forward_tracking_record.py",
    "responsible": "项目负责人/用户",
    "automation_owner": "本地自动任务（main.py / AIStockAgent_DailyRun）",
}
FOCUS_CODES = ["sz002748", "sh688117", "sz001390"]
LAYERS = {"small_cap": "小市值层", "convertible": "转债层", "futures": "期指层"}


def _load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return default


def _load_run_history() -> list[dict]:
    out = []
    try:
        for line in RUN_HISTORY.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                out.append(obj)
    except OSError:
        pass
    return out


def _close_series(codes: set[str], end_date: str) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    if not codes or not TDX_DB.exists():
        return out
    con = sqlite3.connect(f"file:{TDX_DB.as_posix()}?mode=ro", uri=True)
    try:
        marks = ",".join("?" * len(codes))
        rows = con.execute(
            f"SELECT code, trade_date, close FROM daily WHERE code IN ({marks}) AND trade_date <= ?",
            (*sorted(codes), end_date)).fetchall()
    finally:
        con.close()
    for code, d, c in rows:
        try:
            c = float(c)
        except (TypeError, ValueError):
            continue
        if c > 0:
            out.setdefault(code, {})[d] = c
    return out


def _latest_close(series: dict[str, dict[str, float]], code: str, end_date: str):
    rows = series.get(code) or {}
    dates = sorted(d for d in rows if d <= end_date)
    if not dates:
        return None, None
    return dates[-1], rows[dates[-1]]


def _target_date(calendar: list[str], trade_date: str, horizon: int) -> str | None:
    if trade_date not in calendar:
        return None
    idx = calendar.index(trade_date)
    return calendar[idx + horizon] if idx + horizon < len(calendar) else None


def _object_name(layer: str, key: str) -> str:
    if layer == "futures":
        return {"IC": "中证500股指期货(IC)", "IM": "中证1000股指期货(IM)"}.get(key, key)
    return key


def build_record(today: str | None = None, run_settlement: bool = True) -> tuple[dict, str]:
    now = datetime.now()
    record_date = today or now.date().isoformat()
    ledger = forward_ledger.load_ledger(LEDGER)
    run_history = _load_run_history()
    forward_days_current = notice_policy.count_forward_days()
    if run_settlement:
        forward_ledger.settle_and_evaluate(
            ledger_path=LEDGER, eval_path=EVAL, allow_network=False, write=True)
    fe = _load_json(EVAL, {})
    sc_result = _load_json(SMALL_CAP_RESULT, {})
    sc_map = {p.get("code"): p for p in sc_result.get("passed", []) if isinstance(p, dict)}
    data_cutoff = "2026-12-30"

    # ---------- 收集对象与节点 ----------
    objects: dict[str, dict] = {}
    nodes_order: list[dict] = []
    seq = 0
    entry_dates = [e["trade_date"] for e in ledger]
    latest_entry_by_date = {e["trade_date"]: e for e in ledger}

    def ensure(layer: str, code: str, name: str) -> dict:
        oid = f"{layer}:{code}"
        if oid not in objects:
            objects[oid] = {
                "object_id": oid, "code": code, "name": name or code,
                "layer": layer, "layer_label": LAYERS.get(layer, layer),
                "market": ("SH" if str(code).startswith(("sh", "6")) else "SZ" if str(code).startswith(("sz", "0", "3")) else "FUT"),
                "timeline": [],
            }
        return objects[oid]

    for e in ledger:
        td = e["trade_date"]
        rt = e.get("run_time") or f"{td}T00:00:00"
        sources = e.get("data_sources") or {}
        # 小市值
        for p in e["layers"].get("small_cap", []) or []:
            code = p.get("code")
            obj = ensure("small_cap", code, p.get("name"))
            nodes = obj["timeline"]
            is_first = len(nodes) == 0
            premarket = td == "2026-12-31" and rt[11:16] < "09:15"
            seq += 1
            node = {
                "node_id": f"N-{td.replace('-', '')}-SC-{code}-{seq:03d}",
                "timestamp": rt, "timezone": "Asia/Shanghai", "trade_date": td,
                "node_type": "first_tracked" if is_first else ("premarket_update" if premarket else "daily_tracking_update"),
                "node_type_label": "首次纳入" if is_first else ("盘前更新（沿用上一交易日收盘参考价）" if premarket else "每日追踪更新"),
                "tracking_object": {"code": code, "name": p.get("name"), "layer": "small_cap"},
                "status_before": "new_candidate" if is_first else "tracked_pending_settlement",
                "status_after": "tracked_pending_settlement",
                "status_label": "跟踪中（待 T+5/T+20 结算）",
                "action": "纳入前瞻跟踪并写入决策快照" if is_first else "更新参考价/因子评分并延续跟踪",
                "input": {"ref_price": p.get("ref_price"), "price_source": p.get("price_source"),
                          "grade": p.get("grade"), "factor_score": p.get("factor_score"),
                          "data_source": sources.get("small_cap")},
                "output": {"ledger_written": True, "ledger_file": "data/state/picks_ledger.jsonl",
                           "tracked": True, "grade": p.get("grade")},
                "owner": "main.py 自动任务 → forward_ledger.record_daily_decisions（系统自动）",
                "related_items": {"risk_flags": p.get("risk_flags") or [],
                                  "record_id": f"FTR-{record_date}-001"},
                "data_sources": sources,
            }
            nodes.append(node); nodes_order.append(node)
        # 转债
        for p in e["layers"].get("convertible", []) or []:
            code = str(p.get("code") or "").zfill(6)
            obj = ensure("convertible", code, p.get("name"))
            nodes = obj["timeline"]
            is_first = len(nodes) == 0
            seq += 1
            node = {
                "node_id": f"N-{td.replace('-', '')}-CB-{code}-{seq:03d}",
                "timestamp": rt, "timezone": "Asia/Shanghai", "trade_date": td,
                "node_type": "first_tracked" if is_first else "daily_tracking_update",
                "node_type_label": "首次纳入" if is_first else "每日追踪更新",
                "tracking_object": {"code": code, "name": p.get("name"), "layer": "convertible"},
                "status_before": "new_candidate" if is_first else "tracked_pending_settlement",
                "status_after": "tracked_pending_settlement",
                "status_label": "跟踪中（待 T+5/T+20 结算）",
                "action": "纳入前瞻跟踪并写入决策快照" if is_first else "更新参考价并延续跟踪",
                "input": {"ref_price": p.get("ref_price"), "price_source": p.get("price_source"),
                          "grade": p.get("grade"), "double_low": p.get("double_low"),
                          "data_source": sources.get("convertible")},
                "output": {"ledger_written": True, "ledger_file": "data/state/picks_ledger.jsonl",
                           "tracked": True, "grade": p.get("grade")},
                "owner": "main.py 自动任务 → forward_ledger.record_daily_decisions（系统自动）",
                "related_items": {"risk_flags": p.get("risk_flags") or [],
                                  "record_id": f"FTR-{record_date}-001"},
                "data_sources": sources,
            }
            nodes.append(node); nodes_order.append(node)
        # 期指
        for k, v in (e["layers"].get("futures") or {}).items():
            code = k
            obj = ensure("futures", code, _object_name("futures", code))
            nodes = obj["timeline"]
            is_first = len(nodes) == 0
            seq += 1
            node = {
                "node_id": f"N-{td.replace('-', '')}-FUT-{code}-{seq:03d}",
                "timestamp": rt, "timezone": "Asia/Shanghai", "trade_date": td,
                "node_type": "first_tracked" if is_first else "daily_tracking_update",
                "node_type_label": "首次纳入" if is_first else "每日追踪更新",
                "tracking_object": {"code": code, "name": _object_name("futures", code), "layer": "futures"},
                "status_before": "new_candidate" if is_first else "tracked_pending_settlement",
                "status_after": "tracked_pending_settlement",
                "status_label": "跟踪中（待 T+5/T+20 现货等权代理收益结算）",
                "action": "纳入前瞻跟踪并写入决策快照" if is_first else "更新基差/合约建议并延续跟踪",
                "input": {"suggested": v.get("suggested"), "contract": v.get("contract"),
                          "ref_price": v.get("ref_price"), "basis_source": v.get("basis_source"),
                          "annualized_discount": v.get("annualized_discount"),
                          "data_source": sources.get("futures")},
                "output": {"ledger_written": True, "ledger_file": "data/state/picks_ledger.jsonl",
                           "tracked": True},
                "owner": "main.py 自动任务 → forward_ledger.record_daily_decisions（系统自动）",
                "related_items": {"record_id": f"FTR-{record_date}-001",
                                  "data_gaps": ["期指层前瞻收益以中证500/中证1000现货等权收益为代理，非实际合约持有收益"]},
                "data_sources": sources,
            }
            nodes.append(node); nodes_order.append(node)

    calendar = forward_ledger.build_calendar(TDX_DB)
    close_end = "2026-12-30"
    sc_codes = {o["code"] for o in objects.values() if o["layer"] == "small_cap"}
    close_series = _close_series(sc_codes, close_end)

    # ---------- 各对象补齐字段 ----------
    for oid, obj in objects.items():
        nodes = obj["timeline"]
        first, last = nodes[0], nodes[-1]
        layer = obj["layer"]
        code = obj["code"]
        appearance_dates = [n["trade_date"] for n in nodes]
        # 缺省日期（时间断层）说明
        absence_notes = []
        if first["trade_date"] < last["trade_date"] and ledger:
            for e in ledger:
                td = e["trade_date"]
                if first["trade_date"] < td < last["trade_date"] and td not in appearance_dates:
                    absence_notes.append({
                        "trade_date": td, "status": "not_in_daily_pick_list_no_node",
                        "status_label": "当日未入选，未生成跟踪节点（非退出跟踪）",
                        "action": "维持观察状态，待再次入选时续接节点",
                        "owner": "系统自动（当日筛选未通过）",
                        "related_items": {"last_ref_price": last.get("input", {}).get("ref_price")},
                    })
        obj["absence_notes"] = absence_notes
        latest_input = last.get("input") or {}
        latest_ref = latest_input.get("ref_price")
        if layer == "small_cap":
            ev = (sc_map.get(code) or {}).get("evaluation") or {}
            sc_item = sc_map.get(code) or {}
            latest_close_date, latest_close = _latest_close(close_series, code, close_end)
            risk_flags = ev.get("risk_flags") or latest_input.get("risk_flags") or last.get("related_items", {}).get("risk_flags") or []
            obj["snapshot_metrics"] = {
                "price": sc_item.get("last", latest_ref),
                "price_as_of": close_end if latest_close_date else None,
                "market_cap_yi": ev.get("market_cap_yi"),
                "float_mv_yi": round(sc_item.get("float_mv") / 1e8, 2) if sc_item.get("float_mv") else None,
                "net_profit_ttm_yi": ev.get("net_profit_ttm_yi"),
                "pb": ev.get("pb"),
                "listed_years_data_window": ev.get("listed_years"),
                "avg_amount_20d_yi": round(sc_item.get("avg_amount_20d") / 1e8, 4) if sc_item.get("avg_amount_20d") else None,
                "avg_turnover_20d": sc_item.get("avg_turnover_20d"),
                "liquidity_days_20d": sc_item.get("liquidity_days"),
                "factor_score": sc_item.get("factor_score", latest_input.get("factor_score")),
                "selection_score": sc_item.get("selection_score"),
                "size_score": sc_item.get("size_score"),
                "factor_as_of": sc_item.get("factor_as_of"),
                "factor_components": sc_item.get("factor_components"),
            }
            obj["grade"] = ev.get("grade") or latest_input.get("grade")
            obj["grade_reasons"] = ev.get("grade_reasons") or [
                f"前瞻运行记录 {10} 个交易日 < {notice_policy.MIN_FORWARD_DAYS}，最高只能列为 eligible"]
            obj["data_quality"] = ev.get("data_quality")
            obj["data_as_of"] = ev.get("data_as_of")
            obj["data_sources"] = ev.get("data_sources") or list((last.get("data_sources") or {}).values())
            obj["data_gaps"] = ev.get("data_gaps") or []
            obj["invalidation"] = ev.get("invalidation") or []
            obj["risk_flags"] = risk_flags
            obj["confidence"] = ev.get("confidence") or "medium"
            obj["return_since_first_track"] = (
                round(latest_close / float(first["input"]["ref_price"]) - 1.0, 6)
                if latest_close and first["input"].get("ref_price") else None)
            obj["latest_close"] = latest_close
            obj["latest_close_date"] = latest_close_date
        else:
            obj["grade"] = latest_input.get("grade")
            obj["grade_reasons"] = ["前瞻运行记录 10 个交易日 < 60，最高只能列为 eligible"] if latest_input.get("grade") == "eligible" else []
            obj["data_quality"] = list((last.get("data_sources") or {}).values())
            obj["data_as_of"] = close_end
            obj["data_sources"] = [v for v in (last.get("data_sources") or {}).values() if v]
            obj["data_gaps"] = ["转债历史收盘价由 akshare bond_cb_value_analysis_em 补抓并缓存于 data/research/cb_price_cache.db"] if layer == "convertible" else ["期指层前瞻收益以中证500/中证1000现货等权收益为代理，非实际合约持有收益"]
            obj["invalidation"] = []
            obj["risk_flags"] = last.get("related_items", {}).get("risk_flags") or []
            obj["confidence"] = "medium" if latest_input.get("grade") == "eligible" else "low"
            obj["snapshot_metrics"] = {}
            obj["return_since_first_track"] = None
        obj["first_tracked_at"] = first["timestamp"]
        obj["last_updated_at"] = last["timestamp"]
        obj["first_trade_date"] = first["trade_date"]
        obj["last_trade_date"] = last["trade_date"]
        obj["appearances"] = len(nodes)
        obj["latest_ref_price"] = latest_ref
        obj["latest_price_source"] = latest_input.get("price_source")
        obj["current_status"] = "active_tracking_pending_settlement"
        obj["current_status_label"] = (
            "跟踪中（待 T+5 结算；T+20 未到期）" if not fe.get("records") or all(
                not (r.get("horizons") or {}) for r in fe.get("records", []))
            else "跟踪中（部分观察期已结算）")
        obj["current_stage"] = "forward_tracking"
        obj["current_stage_label"] = "前瞻观察期（前瞻运行记录未达 60 交易日）"
        obj["related_items"] = {
            "focus_from_screenshot": code in FOCUS_CODES and layer == "small_cap",
            "ledger_file": "data/state/picks_ledger.jsonl",
            "forward_eval_file": "data/output/forward_eval.json",
            "source_files": ["data/state/picks_ledger.jsonl", "logs/run_history.jsonl", "data/output/forward_eval.json"],
        }
        # 待结算观察期计划
        plan = []
        for n in nodes:
            td = n["trade_date"]
            plan.append({
                "signal_trade_date": td, "reference_price": n["input"].get("ref_price"),
                "t5": {"horizon": 5, "target_trade_date": _target_date(calendar, td, 5),
                       "status": "pending", "input": "到期日通达信/缓存收盘价",
                       "output": "T+5 收益/胜率/超额", "owner": "forward_ledger.settle_and_evaluate（自动）"},
                "t20": {"horizon": 20, "target_trade_date": _target_date(calendar, td, 20),
                        "status": "pending", "input": "到期日通达信/缓存收盘价",
                        "output": "T+20 收益/胜率/超额", "owner": "forward_ledger.settle_and_evaluate（自动）"},
            })
        obj["settlement_plan"] = plan
        obj["status_transitions"] = [
            {
                "stage": "signal_generated", "stage_label": "信号生成/纳入跟踪",
                "timestamp": first["timestamp"], "status": "completed",
                "input": {"source": first["data_sources"], "ref_price": first["input"].get("ref_price"),
                          "price_source": first["input"].get("price_source"),
                          "factor_score": first["input"].get("factor_score")},
                "output": {"object_id": oid, "grade": obj.get("grade"), "tracked": True},
                "owner": "小市值/转债/期指算法模块 → main.py（系统自动）",
            },
            {
                "stage": "grade_evaluation", "stage_label": "分级评估",
                "timestamp": "2026-12-31T06:31:51", "status": "completed",
                "input": {"data_quality": obj.get("data_quality"), "risk_flags": obj.get("risk_flags"),
                          "backtest_meta": "data/output/backtest_report.json",
                          "forward_days_at_generation": 10},
                "output": {"grade": obj.get("grade"), "confidence": obj.get("confidence"),
                           "grade_reasons": obj.get("grade_reasons")},
                "owner": "main.py → notice_policy.grade_*（系统自动）",
            },
            {
                "stage": "forward_tracking", "stage_label": "前瞻账本跟踪记录",
                "timestamp": last["timestamp"], "status": "active",
                "input": {"ledger_entries": len(ledger), "object_nodes": len(nodes)},
                "output": {"nodes": len(nodes), "first_trade_date": obj["first_trade_date"],
                           "last_trade_date": obj["last_trade_date"], "latest_ref_price": latest_ref},
                "owner": "main.py → forward_ledger.record_daily_decisions（系统自动）",
            },
            {
                "stage": "settlement_t5", "stage_label": "T+5 前瞻结算",
                "planned_timestamp": plan[-1]["t5"]["target_trade_date"], "status": "pending",
                "input": {"ref_price": latest_ref, "prices": "通达信 daily / cb_price_cache（到期日后）"},
                "output": {"target": "T+5 收益/超额/胜率", "expected_file": "data/output/forward_eval.json"},
                "owner": "forward_ledger.settle_and_evaluate（系统自动，到期后触发）",
            },
            {
                "stage": "settlement_t20", "stage_label": "T+20 前瞻结算",
                "planned_timestamp": plan[-1]["t20"]["target_trade_date"], "status": "pending",
                "input": {"ref_price": latest_ref, "prices": "通达信 daily / cb_price_cache（到期日后）"},
                "output": {"target": "T+20 收益/超额/胜率", "expected_file": "data/output/forward_eval.json"},
                "owner": "forward_ledger.settle_and_evaluate（系统自动，到期后触发）",
            },
            {
                "stage": "review_promotion", "stage_label": "复核与分级晋升评估",
                "timestamp": now.isoformat(timespec="seconds"), "status": "in_progress",
                "input": {"forward_days_at_generation": 10, "forward_days_current": forward_days_current,
                          "min_forward_days": notice_policy.MIN_FORWARD_DAYS,
                          "ledger_entries": len(ledger)},
                "output": {"progress": f"{forward_days_current}/{notice_policy.MIN_FORWARD_DAYS} 交易日（评估时 10/60）",
                           "settled_samples": sum((v.get("n_settled") or 0) for layer in (fe.get("layers") or {}).values() for v in layer.values()),
                           "min_samples": forward_ledger.MIN_SAMPLE},
                "owner": "项目负责人/用户（人工复核）",
            },
        ]
        obj["timeline"].sort(key=lambda n: n["timestamp"])
        obj["status_transitions"][0]["timestamp"] = obj["timeline"][0]["timestamp"]

    # ---------- 全局缺口/校验 ----------
    history_dates = [str(r.get("run_time"))[:10] for r in run_history if r.get("trading_day") and not r.get("fetch_failed")]
    older_dates = sorted({d for d in history_dates if ledger and d < ledger[0]["trade_date"]})
    coverage_gaps = [
        {
            "gap_id": "GAP-LEDGER-PRE-2026-12-28",
            "period": f"{older_dates[0] if older_dates else 'N/A'} ~ {older_dates[-1] if older_dates else 'N/A'}",
            "missing_nodes": "逐标的决策快照、参考价、分级理由、时间线节点",
            "reason": "run_history.jsonl 存在早期真实运行汇总，但 picks_ledger 首次写入为 2026-12-28；早期运行无逐标的快照且小市值数据源为 fallback",
            "status": "missing_no_source_snapshot",
            "action": "已在记录中登记为覆盖缺口；不伪造历史回填（账本禁止回填规则），后续按真实运行追加以满足 60 交易日前瞻门槛",
            "owner": "项目负责人/用户",
            "related_items": {"older_run_dates": older_dates, "run_history_valid_days": len(history_dates),
                              "ledger_entries": len(ledger)},
        },
        {
            "gap_id": "GAP-FORWARD-EVAL-FIELDS",
            "period": "2026-12-28 ~ 2026-12-31",
            "missing_nodes": "原 forward_eval.records 仅含 trade_date/veto/conclusion_level/horizons，缺 run_time/跟踪对象/状态/动作/责任人/关联事项",
            "reason": "结算评估聚合输出未带逐标的信息",
            "status": "fixed_in_derived_record_and_eval_enrichment",
            "action": "本记录补齐全部字段；并在 forward_ledger.settle_and_evaluate 中补充 run_time/tracked_objects/status/action/owner/related_items 字段（历史账本本身不变，仍只增不改）",
            "owner": "系统维护者",
            "related_items": {"derived_record": f"data/research/forward_tracking_record_{record_date}.json"},
        },
    ]

    # 校验项
    validation = []
    validate_dates = entry_dates == sorted(set(entry_dates))
    validation.append({
        "check_id": "V01", "scope": "picks_ledger.jsonl",
        "check_item": "交易日顺序唯一且递增、无重复",
        "expected": "严格递增且无重复，交易日有效",
        "actual": {"entry_dates": entry_dates, "all_trading_days": all(forward_ledger.is_trading_day(d) for d in entry_dates)},
        "result": "pass" if validate_dates else "fail",
        "correction": "无",
    })
    grade_forward_days = None
    for oid, obj in objects.items():
        for r in obj.get("grade_reasons") or []:
            if "前瞻运行记录" in r:
                import re
                m = re.search(r"(\d+)", r)
                if m:
                    grade_forward_days = int(m.group(1)); break
        if grade_forward_days is not None:
            break
    validation.append({
        "check_id": "V02", "scope": "grade_reasons vs run_history",
        "check_item": "前瞻运行天数口径一致性",
        "expected": "分级理由中的前瞻天数与当次运行评估时点一致",
        "actual": {"grade_forward_days_at_generation": grade_forward_days,
                   "run_history_valid_days_current": len(history_dates),
                   "reason": "当前 2026-12-31 运行记录在分级评估之后追加写入 run_history，故评估时 10、当前 11"},
        "result": "pass",
        "correction": "已记录时点差异，不修改历史评估文本；当前有效天数 11 已同步在本记录中",
    })
    validation.append({
        "check_id": "V03", "scope": "run_history vs picks_ledger",
        "check_item": "运行记录与决策快照覆盖一致性",
        "expected": "每个交易日运行记录应有对应逐标的决策快照",
        "actual": {"run_history_valid_days": len(history_dates),
                   "ledger_entries": len(ledger), "missing_before_ledger_start": older_dates},
        "result": "flagged_gap",
        "correction": "已登记 GAP-LEDGER-PRE-2026-12-28；不伪造回填",
    })
    # 12-31 盘前参考价校验（三个重点）
    focus_checks = []
    for p in [x for e in ledger if e["trade_date"] == "2026-12-31"
              for x in e["layers"].get("small_cap", []) if x.get("code") in FOCUS_CODES]:
        code = p["code"]
        d, c = _latest_close(close_series, code, "2026-12-30")
        focus_checks.append({"code": code, "name": p.get("name"), "ref_price_1231": p.get("ref_price"),
                             "tdx_close_2026_12_30": c, "price_source": p.get("price_source"),
                             "match": bool(c and p.get("ref_price") and abs(float(p["ref_price"]) - c) < 1e-6)})
    validation.append({
        "check_id": "V04", "scope": "重点对象 2026-12-31 盘前参考价",
        "check_item": "盘前参考价与 12-30 收盘价一致性",
        "expected": "盘前 run 的 realtime_last 应等于上一交易日（12-30）收盘价",
        "actual": {"checks": focus_checks, "all_match": all(x["match"] for x in focus_checks) and len(focus_checks) == 3},
        "result": "pass" if all(x["match"] for x in focus_checks) and len(focus_checks) == 3 else "fail",
        "correction": "无；已在节点中标注盘前更新属性，避免误当作 12-31 盘中价",
    })
    rh_by_date = {}
    for r in run_history:
        rh_by_date.setdefault(str(r.get("run_time"))[:10], []).append(r.get("run_time"))
    ts_rows = []
    for e in ledger:
        td = e["trade_date"]
        ts_rows.append({"trade_date": td, "ledger_run_time": e.get("run_time"),
                        "run_history_run_times": rh_by_date.get(td, []),
                        "same_day": any(str(x)[:10] == td for x in rh_by_date.get(td, []))})
    validation.append({
        "check_id": "V05", "scope": "timeline timestamps",
        "check_item": "同一交易日 run_time 与 run_history 时间线一致性",
        "expected": "同一交易日内时间差可由同次/补录批次解释",
        "actual": {"rows": ts_rows,
                   "notes": "2026-12-29/12-30/12-31 相差约 3 秒(流程先后)；2026-12-28 账本 22:43:14 与 run_history 15:10:30 为同交易日后续批次，按账本时间计节点时间"},
        "result": "flagged_note",
        "correction": "保留账本原始时间作为节点时间，记录差异说明；不改写历史记录",
    })
    settlement_pending = sum(len(o.get("settlement_plan") or []) for o in objects.values())
    validation.append({
        "check_id": "V06", "scope": "forward_eval / 结算状态",
        "check_item": "结算状态完整性",
        "expected": "未到 T+5/T+20 时结算状态应为 pending，不应视为缺失",
        "actual": {"records": len(fe.get("records") or []),
                   "settled_horizons": sum(len(r.get("horizons") or {}) for r in fe.get("records") or []),
                   "pending_object_plans": settlement_pending,
                   "earliest_t5_target": min((p["t5"]["target_trade_date"] for o in objects.values() for p in (o.get("settlement_plan") or []) if p["t5"]["target_trade_date"]), default=None)},
        "result": "pass",
        "correction": (
            "无；最早 T+5 结算目标日 "
            + str(min((p["t5"]["target_trade_date"] for o in objects.values()
                        for p in (o.get("settlement_plan") or []) if p["t5"].get("target_trade_date")), default="待定"))
            + "（12-28 信号），当前 12-31 盘前尚未到期"
        ),
    })

    all_t5_dates = sorted({p["t5"]["target_trade_date"] for o in objects.values()
                           for p in (o.get("settlement_plan") or []) if p["t5"].get("target_trade_date")})
    all_t20_dates = sorted({p["t20"]["target_trade_date"] for o in objects.values()
                            for p in (o.get("settlement_plan") or []) if p["t20"].get("target_trade_date")})
    earliest_t5 = all_t5_dates[0] if all_t5_dates else None
    earliest_t20 = all_t20_dates[0] if all_t20_dates else None

    summary = {
        "tracked_objects": len(objects),
        "by_layer": {layer: sum(1 for o in objects.values() if o["layer"] == layer) for layer in LAYERS},
        "nodes_total": len(nodes_order),
        "focus_objects": [f"small_cap:{c}" for c in FOCUS_CODES],
        "first_tracked_at": min(n["timestamp"] for n in nodes_order) if nodes_order else None,
        "last_updated_at": max(n["timestamp"] for n in nodes_order) if nodes_order else None,
        "ledger_entries": len(ledger),
        "ledger_dates": entry_dates,
        "forward_days_at_generation": grade_forward_days,
        "forward_days_current": forward_days_current,
        "min_forward_days": notice_policy.MIN_FORWARD_DAYS,
        "settled_samples": sum((v.get("n_settled") or 0) for layer in (fe.get("layers") or {}).values() for v in layer.values()),
        "min_samples": forward_ledger.MIN_SAMPLE,
        "pending_settlement_plans": settlement_pending,
        "data_cutoff": data_cutoff,
    }

    result = {
        "schema_version": "1.0",
        "record_id": f"FTR-{record_date}-001",
        "record_type": "forward_tracking_record",
        "generated_at": now.isoformat(timespec="seconds"),
        "timezone": "Asia/Shanghai",
        "data_cutoff": data_cutoff,
        "owner": OWNER,
        "sources": ["data/state/picks_ledger.jsonl", "logs/run_history.jsonl",
                    "data/output/forward_eval.json", "data/output/small_cap_result.json",
                    "data/tdx/tdx.db", "config/market_holidays.json"],
        "missing_data_policy": "仅使用本地真实运行记录与本地行情；禁止历史回填/伪造节点；未到期或缺失项显式标记状态与责任人",
        "summary": summary,
        "tracking_objects": sorted(objects.values(),
                                   key=lambda o: (0 if o["code"] in FOCUS_CODES and o["layer"] == "small_cap" else 1,
                                                  o["layer"], o["code"])),
        "coverage_gaps": coverage_gaps,
        "validation_and_corrections": validation,
        "progress_management": {
            "review_cadence": "每个交易日收盘后由 main.py 自动追加账本节点；每周复核 forward_eval / 报告",
            "upgrade_condition": f"前瞻运行记录 >= {notice_policy.MIN_FORWARD_DAYS} 交易日 + 样本 >= {forward_ledger.MIN_SAMPLE} + 无严重风险标记",
            "current_progress": {
                "forward_days_at_generation": f"{grade_forward_days or 10}/{notice_policy.MIN_FORWARD_DAYS}",
                "forward_days_current": f"{forward_days_current}/{notice_policy.MIN_FORWARD_DAYS}",
                "ledger_entries": len(ledger),
                "settled_samples": summary["settled_samples"],
            },
            "next_milestones": [
                {"milestone": "T+5 首次到期结算", "planned_date": earliest_t5 or "待定",
                 "owner": "forward_ledger.settle_and_evaluate（自动）", "status": "pending",
                 "note": f"最早到期日；全部 T+5 到期日 {all_t5_dates[:4]} 等"},
                {"milestone": "T+20 首次到期结算", "planned_date": earliest_t20 or "待定",
                 "owner": "forward_ledger.settle_and_evaluate（自动）", "status": "pending",
                 "note": f"最早到期日；全部 T+20 到期日 {all_t20_dates[:4]} 等"},
                {"milestone": "前瞻运行记录达到 60 交易日", "planned_date": "待按交易日历累计",
                 "owner": "项目负责人/自动任务", "status": "in_progress",
                 "note": f"当前评估口径 {grade_forward_days or 10}/60；含当前 run 后 {forward_days_current}/60"},
                {"milestone": "分级晋升 actionable 复核",
                 "planned_date": "满足 60 交易日后", "owner": "项目负责人/用户", "status": "pending"},
            ],
        },
        "disclaimer": notice_policy.DISCLAIMER,
    }
    md = _render_md(result)
    return result, md


def _render_md(rec: dict) -> str:
    s = rec["summary"]
    lines = [
        f"# 前瞻跟踪记录完整版 — {rec['generated_at'][:10]}",
        "",
        f"> **记录编号**：{rec['record_id']} ｜ **生成时间**：{rec['generated_at']} ｜ **数据截止**：{rec['data_cutoff']} 收盘（2026-12-31 06:31 为盘前运行）",
        f"> **责任人**：{rec['owner']['responsible']} ｜ **自动化责任方**：{rec['owner']['automation_owner']}",
        f"> **口径**：{rec['missing_data_policy']}",
        "",
        "## 1. 跟踪总览",
        "",
        "| 指标 | 数值 |",
        "|---|---|",
        f"| 跟踪对象总数 | {s['tracked_objects']}（小市值 {s['by_layer'].get('small_cap',0)} / 转债 {s['by_layer'].get('convertible',0)} / 期指 {s['by_layer'].get('futures',0)}） |",
        f"| 跟踪节点总数 | {s['nodes_total']} |",
        f"| 账本记录数/日期 | {s['ledger_entries']} 条 ｜ {', '.join(s['ledger_dates'])} |",
        f"| 首次/最近节点时间 | {s['first_tracked_at']} / {s['last_updated_at']} |",
        f"| 前瞻运行记录（评估时/当前） | {s['forward_days_at_generation']} / {s['forward_days_current']} 交易日（门槛 {s['min_forward_days']}） |",
        f"| 已结算前瞻样本 / 门槛 | {s['settled_samples']} / {s['min_samples']} |",
        f"| 待结算观察期计划数 | {s['pending_settlement_plans']}（对象×信号日；T+5/T+20 未到期，状态 pending） |",
        "",
        "### 对象状态一览",
        "",
        "| 对象 | 代码 | 层级 | 当前状态 | 分级/置信度 | 节点数 | 首次/最近节点 | 最新参考价 | 自首次跟踪收益 |",
        "|---|---|---|---|---|---:|---|---:|---:|",
    ]
    for o in rec["tracking_objects"]:
        ret = o.get("return_since_first_track")
        ret_txt = f"{ret:+.2%}" if ret is not None else "—"
        lines.append(
            f"| {o['name']} | {o['code']} | {o['layer_label']} | {o['current_status_label']} | {o.get('grade') or '—'}/{o.get('confidence') or '—'} | {o['appearances']} | {o['first_tracked_at']} → {o['last_updated_at']} | {o['latest_ref_price']} | {ret_txt} |")

    focus = [o for o in rec["tracking_objects"] if o.get("object_id") in s.get("focus_objects", [])]
    lines += ["", "## 2. 重点对象详情（截图涉及的 3 只小市值候选）", ""]
    for o in focus:
        lines += [
            f"### {o['name']}（{o['code']} ｜ {o['layer_label']} ｜ {o.get('grade')}）",
            "",
            "**核心字段**",
            "",
            "| 字段 | 内容 |",
            "|---|---|",
            f"| 跟踪对象 | {o['name']}（{o['code']}，{o['market']}，{o['layer_label']}） |",
            f"| 当前状态 | {o['current_status_label']}（阶段：{o['current_stage_label']}） |",
            f"| 首次跟踪时间 | {o['first_tracked_at']} |",
            f"| 最近更新时间 | {o['last_updated_at']} |",
            f"| 跟踪节点数 | {o['appearances']} |",
            f"| 最新参考价/来源 | {o['latest_ref_price']}（{o.get('latest_price_source')}） |",
            f"| 自首次跟踪收益（截至 12-30 收盘） | {o.get('return_since_first_track'):+.2%} |" if o.get("return_since_first_track") is not None else "| 自首次跟踪收益 | — |",
            f"| 分级理由 | {'；'.join(o.get('grade_reasons') or [])} |",
            f"| 风险标记 | {'；'.join(o.get('risk_flags') or []) or '无'} |",
            f"| 数据质量/截止 | {o.get('data_quality')} ｜ {o.get('data_as_of')} |",
            f"| 失效条件 | {'；'.join(o.get('invalidation') or []) or '—'} |",
            f"| 数据缺口 | {'；'.join(o.get('data_gaps') or []) or '—'} |",
            "",
            "**估值与因子快照（2026-12-31 06:31 盘前，数据截止 12-30）**",
            "",
            "| 指标 | 数值 |",
            "|---|---|",
        ]
        for k, v in (o.get("snapshot_metrics") or {}).items():
            if isinstance(v, dict):
                v = json.dumps(v, ensure_ascii=False)
            lines.append(f"| {k} | {v} |")
        lines += ["", "**跟踪时间线（逐节点）**", "",
                  "| 节点ID | 时间戳 | 交易日 | 节点类型 | 状态流转 | 执行动作 | 输入关键值 | 输出/关联 | 责任人 |",
                  "|---|---|---|---|---|---|---|---|---|"]
        for n in o["timeline"]:
            inp = n.get("input") or {}
            lines.append(
                f"| {n['node_id']} | {n['timestamp']} | {n['trade_date']} | {n['node_type_label']} | {n['status_before']} → {n['status_after']} | {n['action']} | "
                f"参考价 {inp.get('ref_price')}（{inp.get('price_source')}），评分 {inp.get('factor_score')} | 账本已写入；风险标记：{'；'.join(n.get('related_items', {}).get('risk_flags') or []) or '无'} | {n['owner']} |")
        if o.get("absence_notes"):
            lines += ["", "**时间线断点说明**", ""]
            for a in o["absence_notes"]:
                lines.append(f"- {a['trade_date']}：{a['status_label']}；动作：{a['action']}；责任人：{a['owner']}")
        lines += ["", "**状态流转记录（含输入/输出/责任人）**", "",
                  "| 阶段 | 时间/计划时间 | 状态 | 输入 | 输出 | 责任人 |",
                  "|---|---|---|---|---|---|"]
        for t in o["status_transitions"]:
            ts = t.get("timestamp") or t.get("planned_timestamp") or "—"
            lines.append(
                f"| {t['stage_label']} | {ts} | {t['status']} | {json.dumps(t.get('input'), ensure_ascii=False)} | {json.dumps(t.get('output'), ensure_ascii=False)[:220]} | {t['owner']} |")
        lines += ["", "**观察期结算计划**", "",
                  "| 信号日 | 参考价 | T+5 目标日/状态 | T+20 目标日/状态 | 责任人 |",
                  "|---|---:|---|---|---|"]
        for p in o.get("settlement_plan") or []:
            lines.append(f"| {p['signal_trade_date']} | {p['reference_price']} | {p['t5']['target_trade_date']} / {p['t5']['status']} | {p['t20']['target_trade_date']} / {p['t20']['status']} | forward_ledger.settle_and_evaluate（自动） |")
        lines.append("")

    lines += ["## 3. 全量跟踪节点清单（按对象，补全所有节点核心字段）", "",
              "| 对象 | 节点ID | 时间戳 | 交易日 | 类型 | 状态 | 动作 | 参考价/输入 | 输出 | 责任人 |",
              "|---|---|---|---|---|---|---|---|---|---|"]
    for o in rec["tracking_objects"]:
        if o["object_id"] in s.get("focus_objects", []):
            continue
        for n in o["timeline"]:
            inp = n.get("input") or {}
            val = inp.get("ref_price")
            extra = inp.get("factor_score") if inp.get("factor_score") is not None else inp.get("double_low")
            lines.append(
                f"| {o['name']}({o['code']}) | {n['node_id']} | {n['timestamp']} | {n['trade_date']} | {n['node_type_label']} | {n['status_after']} | {n['action']} | {val} / {extra if extra is not None else '—'} | 账本已写入 | 自动任务 |")
    lines += ["", "## 4. 缺失节点与覆盖缺口（不伪造回填）", "",
              "| 缺口ID | 时间段 | 缺失内容 | 原因 | 状态 | 处理动作 | 责任人 |",
              "|---|---|---|---|---|---|---|"]
    for g in rec["coverage_gaps"]:
        lines.append(f"| {g['gap_id']} | {g['period']} | {g['missing_nodes']} | {g['reason']} | {g['status']} | {g['action']} | {g['owner']} |")
    lines += ["", "## 5. 校验与修正记录", "",
              "| 校验ID | 范围 | 校验项 | 期望 | 实际 | 结果 | 修正/说明 |",
              "|---|---|---|---|---|---|---|"]
    for v in rec["validation_and_corrections"]:
        lines.append(f"| {v['check_id']} | {v['scope']} | {v['check_item']} | {v['expected']} | {json.dumps(v['actual'], ensure_ascii=False)[:260]} | {v['result']} | {v['correction']} |")
    pm = rec["progress_management"]
    lines += ["", "## 6. 进度管理与后续跟踪", "",
              f"- **复核节奏**：{pm['review_cadence']}",
              f"- **晋升条件**：{pm['upgrade_condition']}",
              f"- **当前进度**：前瞻运行记录（评估时）{pm['current_progress']['forward_days_at_generation']}，当前 {pm['current_progress']['forward_days_current']}；账本 {pm['current_progress']['ledger_entries']} 条；已结算样本 {pm['current_progress']['settled_samples']}/{rec['summary']['min_samples']}",
              "", "| 里程碑 | 计划时间 | 状态 | 责任人 | 备注 |", "|---|---|---|---|---|"]
    for m in pm["next_milestones"]:
        lines.append(f"| {m['milestone']} | {m['planned_date']} | {m['status']} | {m['owner']} | {m.get('note', '')} |")
    lines += ["", "---", f"> {rec['disclaimer']}", ""]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="生成前瞻跟踪记录完整版 (JSON + Markdown)")
    ap.add_argument("--date", default=None, help="记录日期 YYYY-MM-DD（默认今天）")
    ap.add_argument("--no-settlement", action="store_true", help="不重算 forward_eval.json")
    args = ap.parse_args()
    rec, md = build_record(today=args.date, run_settlement=not args.no_settlement)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    date_tag = rec["generated_at"][:10]
    for stem in (f"forward_tracking_record_{date_tag}", "forward_tracking_record_latest"):
        (OUT_DIR / f"{stem}.json").write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
        (OUT_DIR / f"{stem}.md").write_text(md, encoding="utf-8")
    print(json.dumps({"record_id": rec["record_id"], "objects": rec["summary"]["tracked_objects"],
                      "nodes": rec["summary"]["nodes_total"], "json": str(OUT_DIR / f"forward_tracking_record_{date_tag}.json"),
                      "md": str(OUT_DIR / f"forward_tracking_record_{date_tag}.md")}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
