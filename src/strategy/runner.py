"""
runner.py — 盘中策略统一编排：加载当前进化版本 → 计算信号 → 预算分配 → 记录经验 → 原子落盘
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

from src.strategy import auction_momentum, swing_selector, tail_1430
from src.strategy import budget as budget_mod
from src.strategy import features as feat_mod
from src.strategy import matcher as matcher_mod
from src.strategy.evolution import StrategyEvolution
from src.strategy.schema import (
    BASE_DIR, CN_TZ, STRATEGY_IDS, load_latest_plan, save_plan, validate_plan,
)

ENGINES = {"auction_momentum": auction_momentum, "tail_1430": tail_1430,
           "swing_selector": swing_selector}


def _trade_datetime(trade_date: str, hhmm: str) -> str:
    dt = datetime.strptime(f"{trade_date} {hhmm}", "%Y-%m-%d %H:%M").replace(tzinfo=CN_TZ)
    return dt.isoformat(timespec="seconds")


def run_strategy(strategy_id: str, *, snapshots: list[dict], trade_date: str, as_of: str,
                 rules: dict | None = None, db_path: str | Path | None = None,
                 now: datetime | None = None, requested_count: int | None = None,
                 session_phase: str = "live_intraday", snapshot_source: str = "snapshot",
                 daily_bars: dict | None = None, adj_bars: dict | None = None,
                 universe_meta: dict | None = None,
                 symbol_meta: dict | None = None, base_dir: Path | None = None,
                 persist: bool = True, record_experience: bool = True,
                 auto_match: bool = True, accounts_path: str | Path | None = None,
                 match_state_path: str | Path | None = None) -> dict:
    if strategy_id not in STRATEGY_IDS:
        raise ValueError(f"未知策略: {strategy_id}")
    rules = rules or feat_mod.load_rules()
    engine = ENGINES[strategy_id]
    evo = StrategyEvolution(db_path=db_path, rules=rules)
    active = evo.ensure_strategy(strategy_id, rules.get(strategy_id) or {})
    params = active["params"] or dict(rules.get(strategy_id) or {})
    logic_profile = active.get("logic_profile") or "linear_v1"
    latest_plans = {sid: load_latest_plan(sid, base_dir) for sid in STRATEGY_IDS if sid != strategy_id}
    occupied = budget_mod.occupied_from_latest_plans(rules, trade_date, latest_plans)
    extra_engine_kw = {"adj_bars": adj_bars} if strategy_id == "swing_selector" else {}
    plan = engine.run(
        snapshots, trade_date=trade_date, as_of=as_of, params=params, rules=rules,
        logic_profile=logic_profile, daily_bars=daily_bars, universe_meta=universe_meta,
        symbol_meta=symbol_meta, occupied_weight=occupied, now=now,
        requested_count=requested_count, session_phase=session_phase,
        snapshot_source=snapshot_source, **extra_engine_kw)
    cfg = dict(rules.get(strategy_id) or {})
    valid_until = cfg.get("valid_until", "09:35" if strategy_id == "auction_momentum" else "14:55")
    if strategy_id == "swing_selector":
        # 波段信号收盘后生成，有效期覆盖下一交易日买入窗口
        nxt = (datetime.strptime(trade_date, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
        plan["expires_at"] = _trade_datetime(nxt, valid_until)
    else:
        plan["expires_at"] = _trade_datetime(trade_date, valid_until)
    # 预算/版本元信息
    ev = plan.setdefault("evolution", {})
    ev["version"] = active["version"]
    ev["logic_profile"] = logic_profile
    ev["params_snapshot"] = {k: params.get(k) for k in (
        (rules.get("evolution", {}).get("param_bounds") or {}).get(strategy_id) or {})}
    evo_summary = evo.status(strategy_id)
    ev["summary"] = {
        "active_version": evo_summary.get("active_version"),
        "objective_improvement_vs_baseline": evo_summary.get("objective_improvement_vs_baseline"),
        "settled_signals": evo_summary.get("settled_signals"),
        "total_signals": evo_summary.get("total_signals"),
        "metrics": evo_summary.get("metrics") or {},
    }
    signal_pool = ev.pop("signal_pool", []) or []
    # 自动匹配候选：优先使用预算分配后的正式候选（与计划展示/纸面执行一致，避免选股与账本错位），
    # 仅当正式候选为空时才回退原始信号池。
    match_pool = plan.get("candidates") or signal_pool
    # 自动匹配：策略一生成即按各账户实际可用资金匹配，无需人工触发
    if auto_match:
        try:
            mres = matcher_mod.auto_match_plan(
                plan, rules=rules, base_dir=base_dir, accounts_path=accounts_path,
                state_path=match_state_path, signal_pool=match_pool,
                trigger="runner_auto_match")
            plan["matching"] = mres["matching"]
            plan["account_matches"] = mres["account_matches"]
        except Exception as e:
            plan["matching"] = {"auto": False, "error": f"{type(e).__name__}: {e}"}
            plan["account_matches"] = []
            plan.setdefault("warnings", []).append(f"自动匹配失败: {type(e).__name__}")
    else:
        plan["matching"] = {"auto": True, "enabled": False, "trigger": "disabled"}
        plan["account_matches"] = []
    # 经验采集：数据质量不达标（stale/degraded）时不写入信号，避免污染样本
    if record_experience and plan.get("status") == "ok":
        pool = signal_pool or [{
            "code": c.get("code"), "score": c.get("score"),
            "price": c.get("reference_price"), "features": c.get("features") or {},
        } for c in (plan.get("candidates") or [])]
        evo.record_signals(strategy_id, trade_date, as_of, pool, version=active["version"])
    dq = plan.get("data_quality") or {}
    if record_experience:
        evo.record_collection(
            strategy_id, trade_date, int(dq.get("requested") or 0),
            int(dq.get("valid_rows") or 0), float(dq.get("coverage") or 0.0),
            snapshot_source)
    errors = validate_plan(plan)
    if errors:
        raise ValueError("策略产物校验失败: " + "; ".join(errors[:5]))
    if persist:
        save_plan(plan, base_dir=base_dir, write_history=True)
    return plan


def load_snapshot_file(path: str | Path) -> list[dict]:
    p = Path(path)
    raw = p.read_text(encoding="utf-8")
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            return list(obj.get("rows") or obj.get("stocks") or [])
        if isinstance(obj, list):
            return obj
    except ValueError:
        pass
    rows = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        rows.append(json.loads(line))
    return rows


def build_snapshot_from_quotes(quotes: dict[str, dict], trade_date: str,
                               names: dict | None = None) -> list[dict]:
    names = names or {}
    rows = []
    for code, q in quotes.items():
        d = dict(q)
        d.setdefault("code", code)
        if names.get(code) and not d.get("name"):
            d["name"] = names[code]
        rows.append(d)
    return rows
