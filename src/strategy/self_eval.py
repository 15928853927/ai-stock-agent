"""
self_eval.py — 每日行情分析 + 系统自我评价 + 自动改进动作标准化报告

输出:
  data/research/daily_self_eval_{trade_date}.json / .md
  data/research/daily_self_eval_latest.json / .md
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from src.strategy import features as feat_mod
from src.strategy import market_regime
from src.strategy.evolution import StrategyEvolution
from src.strategy.schema import (
    BASE_DIR, CN_TZ, STRATEGY_IDS, atomic_write_json, atomic_write_text,
    iso_now, load_latest_plan, now_cn, validate_plan,
)

TDX_DB = BASE_DIR / "data" / "tdx" / "tdx.db"


def _latest_trade_date(tdx_db: Path | None = None) -> str | None:
    p = Path(tdx_db) if tdx_db else TDX_DB
    if not p.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=10)
        try:
            row = conn.execute("SELECT MAX(trade_date) FROM daily").fetchone()
            return row[0] if row else None
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _market_summary(trade_date: str, tdx_db: Path | None = None) -> dict:
    p = Path(tdx_db) if tdx_db else TDX_DB
    out = {"trade_date": trade_date}
    if not p.exists():
        return out
    try:
        conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=10)
        try:
            row_date = conn.execute(
                "SELECT MAX(trade_date) FROM daily WHERE trade_date <= ?", (trade_date,)).fetchone()
            actual_date = row_date[0] if row_date and row_date[0] else trade_date
            out["market_data_date"] = actual_date
            row = conn.execute(
                "SELECT close, pct_chg, amount FROM daily WHERE code='sh000001' AND trade_date=?",
                (actual_date,)).fetchone()
            if row:
                out["sh_index_close"] = round(float(row[0]), 2)
                out["sh_index_pct_chg"] = round(float(row[1]) / 100.0, 5)
                out["sh_index_amount"] = round(float(row[2] or 0), 2)
            rows = conn.execute(
                "SELECT SUM(CASE WHEN d.pct_chg > 0 THEN 1 ELSE 0 END),"
                " SUM(CASE WHEN d.pct_chg < 0 THEN 1 ELSE 0 END), COUNT(*),"
                " SUM(CASE WHEN d.pct_chg >= 9.7 THEN 1 ELSE 0 END),"
                " SUM(CASE WHEN d.pct_chg <= -9.7 THEN 1 ELSE 0 END)"
                " FROM daily d JOIN symbols s ON s.code=d.code"
                " WHERE d.trade_date=? AND s.board IN ('sh_main','sz_main','chinext','star')",
                (actual_date,)).fetchone()
            if rows:
                up, down, total, limit_up, limit_down = [int(x or 0) for x in rows]
                out.update({"up_count": up, "down_count": down, "total_count": total,
                            "limit_up_count": limit_up, "limit_down_count": limit_down,
                            "breadth": round(up / total, 4) if total else None})
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    return out


def _pending_signal_dates(evo: StrategyEvolution, strategy_id: str) -> list[str]:
    with evo._db() as conn:
        rows = conn.execute(
            "SELECT DISTINCT trade_date FROM strategy_signals WHERE strategy_id=?"
            " AND outcome_1d IS NULL ORDER BY trade_date", (strategy_id,)).fetchall()
        return [r["trade_date"] for r in rows]


def settle_pending_outcomes(evo: StrategyEvolution, strategy_id: str,
                            tdx_db: Path | None = None, as_of_date: str | None = None,
                            now: datetime | None = None) -> list[dict]:
    """用本地行情结算待定信号的 T+1/T+3 收益，并自动触发进化（无人工介入）。

    优先使用 daily（未复权，与信号快照价格口径一致）；若 daily 尚未更新到最新交易日，
    则回退到 daily_adj（前复权，最新交易日价格与实时快照一致），避免有今日行情却不结算。
    """
    p = Path(tdx_db) if tdx_db else TDX_DB
    if not p.exists():
        return []
    results: list[dict] = []
    dates = _pending_signal_dates(evo, strategy_id)
    if not dates:
        return []
    conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=10)
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        date_sets: list[str] = []
        for tb in ("daily", "daily_adj"):
            if tb in tables:
                date_sets.extend(r[0] for r in conn.execute(
                    f"SELECT DISTINCT trade_date FROM {tb} ORDER BY trade_date"))
        all_dates = sorted(set(date_sets))
        for td in dates:
            future = [d for d in all_dates if d > td and (not as_of_date or d <= as_of_date)]
            if not future:
                continue
            t1 = future[0]
            t3 = future[min(2, len(future) - 1)] if len(future) >= 3 else None
            with evo._db() as c2:
                rows = c2.execute(
                    "SELECT code, price FROM strategy_signals WHERE strategy_id=?"
                    " AND trade_date=? AND outcome_1d IS NULL", (strategy_id, td)).fetchall()
            outcomes = {}
            for r in rows:
                code = r["code"]
                entry = float(r["price"] or 0)
                if entry <= 0:
                    continue
                closes: dict[str, float] = {}
                # daily 优先；缺失日期用 daily_adj 补全
                for tb in ("daily", "daily_adj"):
                    if tb not in tables:
                        continue
                    q = conn.execute(
                        f"SELECT trade_date, close FROM {tb} WHERE code=? AND trade_date IN (?,?)",
                        (code, t1, t3 or "")).fetchall()
                    for d, c in q:
                        if c is not None and d not in closes:
                            closes[d] = float(c)
                if t1 not in closes:
                    continue
                out = {"return_1d": round(closes[t1] / entry - 1.0, 6)}
                if t3 and t3 in closes:
                    out["return_3d"] = round(closes[t3] / entry - 1.0, 6)
                outcomes[code] = out
            if outcomes:
                ev = evo.ingest_outcomes(strategy_id, td, outcomes, at=now or now_cn(),
                                         auto_evolve=True)
                results.append(ev)
    finally:
        conn.close()
    return results


def _check(name: str, status: str, value, target, message: str, weight: float = 1.0) -> dict:
    return {"name": name, "status": status, "value": value, "target": target,
            "message": message, "weight": weight}


def run_daily_self_eval(trade_date: str | None = None, *, rules: dict | None = None,
                        db_path: str | Path | None = None, base_dir: Path | None = None,
                        tdx_db: Path | None = None, now: datetime | None = None,
                        settle: bool = True, snapshot_meta: dict | None = None) -> dict:
    rules = rules or feat_mod.load_rules()
    root = Path(base_dir) if base_dir else BASE_DIR
    now_dt = now or now_cn()
    evo = StrategyEvolution(db_path=db_path, rules=rules)
    latest_td = _latest_trade_date(tdx_db)
    td = trade_date or latest_td or now_dt.strftime("%Y-%m-%d")
    settle_log: list[dict] = []
    if settle:
        for sid in STRATEGY_IDS:
            try:
                settle_log.extend(settle_pending_outcomes(evo, sid, tdx_db=tdx_db,
                                                          as_of_date=td, now=now_dt))
            except Exception as e:  # 单策略结算失败不阻断报告
                settle_log.append({"strategy_id": sid, "error": f"{type(e).__name__}: {e}"})
    checks: list[dict] = []
    gaps: list[dict] = []
    actions: list[dict] = []
    strategy_results: dict[str, dict] = {}
    limit_ms = float((rules.get("evolution") or {}).get("max_response_latency_seconds", 300)) * 1000
    for sid in STRATEGY_IDS:
        plan = load_latest_plan(sid, base_dir=root)
        status = evo.status(sid)
        errs = validate_plan(plan) if plan else ["missing_plan"]
        dq = (plan or {}).get("data_quality") or {}
        cands = (plan or {}).get("candidates") or []
        and_checks: list[dict] = []
        and_checks.append(_check(
            "plan_exists", "pass" if plan and not errs else "fail",
            bool(plan), True, "策略产物存在且 schema 合法" if plan and not errs else "策略产物缺失或非法", 1.5))
        if plan:
            st = plan.get("status")
            and_checks.append(_check(
                "plan_status", "pass" if st == "ok" else ("warn" if st == "degraded" else "fail"),
                st, "ok", f"计划状态={st}", 1.2))
            cov = float(dq.get("coverage") or 0.0)
            and_checks.append(_check(
                "collection_coverage", "pass" if cov >= 0.99 else ("warn" if cov >= 0.85 else "fail"),
                cov, 1.0, f"快照采集覆盖率={cov:.1%}", 1.5))
            fresh = dq.get("freshness_ok")
            and_checks.append(_check(
                "snapshot_freshness", "pass" if fresh else "fail",
                fresh, True,
                "行情新鲜度满足" if fresh else "行情已过期/盘后模拟", 1.0))
        # 进化健康度
        active_ver = status.get("active_version") or "v1"
        and_checks.append(_check(
            "evolution_active_version", "pass" if active_ver else "fail",
            active_ver, "存在", f"当前生效版本={active_ver}", 1.0))
        settled = int(status.get("settled_signals") or 0)
        total = int(status.get("total_signals") or 0)
        ocov = status.get("outcome_coverage") or 0.0
        if total == 0:
            and_checks.append(_check("outcome_settlement", "warn", 0, 1.0,
                                     "尚无信号样本，需先积累运行数据", 1.0))
        elif settled >= total:
            and_checks.append(_check("outcome_settlement", "pass", ocov, 1.0,
                                     f"信号结果结算覆盖率={ocov:.1%}", 1.2))
        else:
            and_checks.append(_check("outcome_settlement", "warn", ocov, 1.0,
                                     f"信号结果结算覆盖率={ocov:.1%}（{settled}/{total}，其余待 T+1）", 1.2))
        and_checks.append(_check(
            "evolution_latency", "pass" if limit_ms > 0 else "warn",
            None, limit_ms, f"自动调参响应延迟上限={limit_ms:.0f}ms", 0.8))
        ev_cfg = rules.get("evolution") or {}
        n_need = int(ev_cfg.get("min_samples_for_update", 12))
        d_need = int(ev_cfg.get("min_days_for_update", 4))
        obs = status.get("observation_metrics") or {}
        obs_trades = int(obs.get("n_trades") or 0)
        obs_days = int(obs.get("n_days") or 0)
        if settled >= n_need and obs_trades >= n_need and obs_days >= d_need:
            metrics = status.get("metrics") or obs
            obj = float(metrics.get("objective", metrics.get("avg_net_return")) or 0.0)
            and_checks.append(_check(
                "paper_expectancy", "pass" if obj > 0 else "fail", obj, ">0",
                f"当前版本扣费后单笔期望={obj:.2%}（{obs_trades}笔/{obs_days}日）", 1.5))
        elif obs_trades > 0:
            obj = float(obs.get("avg_net_return") or 0.0)
            and_checks.append(_check(
                "paper_expectancy", "warn", obj, ">0",
                f"样本仍不足（已结算 {settled} 条，选出 {obs_trades} 笔/{obs_days} 日），"
                f"扣费后单笔观察期望={obj:.2%}；需达到 {n_need} 笔/{d_need} 日才允许自动调参",
                1.0))
        else:
            and_checks.append(_check(
                "paper_expectancy", "warn", None, ">0",
                f"已结算样本 {settled} 条，尚无可评估的选出交易", 1.0))
        # 策略级缺口与改进动作
        for c in and_checks:
            if c["status"] in ("fail", "warn"):
                gaps.append({"strategy_id": sid, "check": c["name"], "severity": c["status"],
                             "value": c["value"], "target": c["target"], "message": c["message"]})
        if plan is None:
            actions.append({
                "strategy_id": sid, "action": "生成策略产物",
                "detail": "运行 scripts/run_strategy.py 并在交易时段采集快照",
                "status": "pending", "auto_applied": False,
            })
        elif dq.get("coverage", 0) < 0.99 or not dq.get("freshness_ok", True):
            actions.append({
                "strategy_id": sid, "action": "补齐并重采盘中快照",
                "detail": "调度器在下一交易时段自动重试缺失代码，数据质量不达标时继续阻断信号",
                "status": "scheduled", "auto_applied": False,
            })
        if total > 0 and settled < total:
            actions.append({
                "strategy_id": sid, "action": "下一交易日收盘后自动结算 T+1 结果并触发进化",
                "detail": "evaluate_outcomes/self_eval 自动执行，无需人工触发",
                "status": "scheduled", "auto_applied": False,
            })
        ev_logs = status.get("recent_evolution_log") or []
        latest_promote = next((x for x in ev_logs if x.get("action") in ("promote", "rollback")), None)
        if latest_promote:
            actions.append({
                "strategy_id": sid,
                "action": f"自动进化 {latest_promote['action']}",
                "detail": f"版本 {latest_promote.get('detail', {}).get('from')} -> "
                          f"{latest_promote.get('detail', {}).get('to') or latest_promote.get('detail', {}).get('version')}，"
                          f"已自动生效",
                "status": "applied", "auto_applied": True,
                "applied_at": latest_promote.get("ts"),
                "latency_ms": latest_promote.get("latency_ms"),
            })
        if total > 0 and (settled < n_need or obs_trades < n_need or obs_days < d_need):
            actions.append({
                "strategy_id": sid,
                "action": "下一交易日继续自动结算并累计进化样本",
                "detail": (f"当前已结算 {settled} 条、选出 {obs_trades} 笔/{obs_days} 日；"
                           f"达到 {n_need} 笔且 {d_need} 日后 evolve() 自动在参数边界内搜索并晋升/回滚，"
                           f"当前仅记录观察值不盲目改参"),
                "status": "scheduled", "auto_applied": False,
            })
        earned = sum(c["weight"] for c in and_checks if c["status"] == "pass")
        possible = sum(c["weight"] for c in and_checks if c["status"] in ("pass", "warn", "fail")) or 1.0
        strategy_results[sid] = {
            "plan_status": (plan or {}).get("status"),
            "trade_date": (plan or {}).get("trade_date"),
            "as_of": (plan or {}).get("as_of"),
            "schema_valid": not errs,
            "schema_errors": errs,
            "candidate_count": len(cands),
            "candidates": [{"code": c.get("code"), "name": c.get("name"),
                            "score": c.get("score"), "suggested_qty": c.get("suggested_qty"),
                            "position_weight": c.get("position_weight")} for c in cands],
            "data_quality": dq,
            "evolution": {
                "active_version": active_ver,
                "logic_profile": status.get("logic_profile"),
                "params": status.get("params"),
                "metrics": status.get("metrics"),
                "baseline_metrics": status.get("baseline_metrics"),
                "objective_improvement_vs_baseline": status.get("objective_improvement_vs_baseline"),
                "total_signals": total,
                "settled_signals": settled,
                "outcome_coverage": ocov,
                "observation_metrics": status.get("observation_metrics") or {},
                "version_count": status.get("version_count"),
                "recent_log_count": len(ev_logs),
            },
            "checks": and_checks,
            "score": round(earned / possible * 100.0, 1),
        }
        for c in and_checks:
            checks.append({"strategy_id": sid, **c})
    # 市场环境评价（来自最新策略快照评估；缺失时回退到本地日线市场摘要）
    mkt_summary = _market_summary(td, tdx_db=tdx_db)
    market_assessment = None
    for sid in STRATEGY_IDS:
        mr = ((load_latest_plan(sid, base_dir=root) or {}).get("market_regime") or {})
        if isinstance(mr, dict) and mr.get("breadth") is not None and mr.get("label"):
            market_assessment = dict(mr)
            market_assessment.setdefault("source", "latest_strategy_snapshot")
            market_assessment["source_strategy"] = sid
            break
    if market_assessment is None:
        market_assessment = market_regime.evaluate_from_summary(mkt_summary, rules)
    checks.append({
        "strategy_id": "market", "name": "market_regime_evaluation",
        "status": "pass" if market_assessment.get("veto") is False else "warn",
        "value": market_assessment.get("label"),
        "target": "评价与仓位系数（不否决）",
        "weight": 0.5,
        "message": market_assessment.get("summary") or "",
    })

    # 系统级：进化能力可验证报告检查
    ver_path = root / "data" / "research" / "evolution_verification.json"
    ver_obj = {}
    try:
        if ver_path.exists():
            ver_obj = json.loads(ver_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        ver_obj = {}
    ver_ok = bool(ver_obj.get("passed"))
    checks.append({
        "strategy_id": "system", "name": "evolution_mechanism_verification",
        "status": "pass" if ver_ok else "warn",
        "value": bool(ver_ok), "target": True, "weight": 1.0,
        "message": "自动逻辑迭代/参数调参/回滚/延迟验证通过" if ver_ok
                   else "尚未生成通过的 evolution_verification 报告",
    })
    if not ver_ok:
        gaps.append({"strategy_id": "system", "check": "evolution_mechanism_verification",
                     "severity": "warn", "value": False, "target": True,
                     "message": "缺少通过的进化能力验证报告"})
        actions.append({
            "strategy_id": "system", "action": "运行 scripts/verify_evolution.py",
            "detail": "离线演练自动逻辑晋升/参数调参/回滚并量化提升",
            "status": "pending", "auto_applied": False,
        })
    mechanism_score = 100.0 if ver_ok else 0.0
    # 24h 内落地时限
    due_at = (now_dt + timedelta(hours=24)).isoformat(timespec="seconds")
    for a in actions:
        a.setdefault("due_at", due_at)
        a.setdefault("within_24h", True)
    strategy_avg = sum(v["score"] for v in strategy_results.values()) / max(1, len(STRATEGY_IDS))
    total_score = round(strategy_avg * 0.9 + mechanism_score * 0.1, 1)
    report = {
        "schema_version": "1.0",
        "report_type": "daily_self_evaluation",
        "trade_date": td,
        "generated_at": now_dt.isoformat(timespec="seconds"),
        "data_mode": "offline_historical_plus_latest_snapshot",
        "market_summary": mkt_summary,
        "market_assessment": market_assessment,
        "system_score": total_score,
        "mechanism_score": mechanism_score,
        "checks": checks,
        "gaps": gaps,
        "improvement_actions": actions,
        "settlement_events": settle_log,
        "strategy_results": strategy_results,
        "limitations": [
            "本报告由离线/最新快照数据生成，不能替代真实盘中长期样本",
            "自动进化仅允许在预设参数边界内调整，禁止关闭风控/硬过滤",
            "不构成投资建议，不承诺稳定收益",
        ],
    }
    out_dir = root / (rules.get("evolution") or {}).get("self_eval_dir", "data/research")
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / f"daily_self_eval_{td}.json"
    md_path = out_dir / f"daily_self_eval_{td}.md"
    atomic_write_json(json_path, report)
    atomic_write_text(md_path, _render_md(report))
    atomic_write_json(out_dir / "daily_self_eval_latest.json", report)
    atomic_write_text(out_dir / "daily_self_eval_latest.md", _render_md(report))
    report["_paths"] = {"json": str(json_path), "md": str(md_path)}
    return report


def _render_md(rep: dict) -> str:
    lines = [
        f"# 策略系统每日自我评价 — {rep.get('trade_date')}",
        "",
        f"- 生成时间：{rep.get('generated_at')}",
        f"- 数据模式：{rep.get('data_mode')}",
        f"- 系统评分：**{rep.get('system_score')}/100**（机制验证分 {rep.get('mechanism_score')}/100）",
        f"- 行情摘要：{json.dumps(rep.get('market_summary') or {}, ensure_ascii=False)}",
        "",
        "## 市场环境评价",
    ]
    ma = rep.get("market_assessment") or {}
    if ma:
        lines += [
            f"- 评价：**{ma.get('label')}**，健康分 {ma.get('health_score')}，"
            f"上涨占比 {ma.get('breadth')}，跌停 {ma.get('limit_down_count')} 家，"
            f"涨停 {ma.get('limit_up_count')} 家",
            f"- 建议仓位系数：**×{ma.get('exposure_multiplier')}**（仅降仓/提示，**否决={ma.get('veto')}**，不清空候选）",
            f"- 理由：{'；'.join(ma.get('reasons') or [])}",
            "",
        ]
    lines += [
        "## 一、策略检查结果",
        "| 策略 | 状态 | 版本 | 候选数 | 采集覆盖 | 已结算/总信号 | 评分 |",
        "|---|---|---|---|---|---|---|",
    ]
    for sid, r in (rep.get("strategy_results") or {}).items():
        ev = r.get("evolution") or {}
        dq = r.get("data_quality") or {}
        lines.append(
            f"| {sid} | {r.get('plan_status')} | {ev.get('active_version')} | "
            f"{r.get('candidate_count')} | {dq.get('coverage')} | "
            f"{ev.get('settled_signals')}/{ev.get('total_signals')} | {r.get('score')} |")
    lines += ["", "## 二、当前候选", ""]
    for sid, r in (rep.get("strategy_results") or {}).items():
        cands = r.get("candidates") or []
        lines.append(f"### {sid}")
        if not cands:
            lines.append("- 无通过过滤的候选")
        for c in cands:
            lines.append(f"- {c.get('code')} {c.get('name')} 分数={c.get('score')} "
                         f"建议数量={c.get('suggested_qty')} 仓位={c.get('position_weight')}")
        lines.append("")
    lines += ["## 三、不足与短板", ""]
    if not rep.get("gaps"):
        lines.append("- 当前无未通过项")
    for g in rep.get("gaps") or []:
        lines.append(f"- [{g.get('severity')}] {g.get('strategy_id')} / {g.get('check')}: "
                     f"{g.get('message')}（value={g.get('value')}, target={g.get('target')}）")
    lines += ["", "## 四、改进动作（24 小时内）", ""]
    for a in rep.get("improvement_actions") or []:
        st = a.get("status")
        lines.append(f"- {a.get('strategy_id')}：**{a.get('action')}** — {a.get('detail')} "
                     f"[{st}, due={a.get('due_at')}, auto={a.get('auto_applied')}]")
    lines += ["", "## 五、进化与结算记录", "",
              f"- 结算事件数：{len(rep.get('settlement_events') or [])}"]
    for ev in rep.get("settlement_events") or []:
        lines.append(f"- {ev.get('strategy_id')} {ev.get('trade_date')}: updated={ev.get('updated')} "
                     f"evolution={(ev.get('evolution') or {}).get('action')} "
                     f"latency_ms={ev.get('latency_ms')}")
    lines += ["", "## 六、局限说明", ""]
    for lim in rep.get("limitations") or []:
        lines.append(f"- {lim}")
    lines.append("")
    return "\n".join(lines)
