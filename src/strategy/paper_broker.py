"""
paper_broker.py — 纸面自动交易闭环（模拟成交 + 现金/持仓 + 每日净值）

规则（保守、可审计、无未来函数）：
  - 信号在 trade_date 收盘后/盘后生成 → 统一在「下一交易日开盘价」成交，避免使用当日收盘价前视
  - 买入价 = 开盘价 × (1 + 滑点)；费用 = 佣金 max(5, 成交额×佣金率) + 过户费
  - T+1：买入当日不可卖出，次一交易日起按止损/止盈/最长持有天数退出
  - 卖出价 = 触发价 × (1 - 滑点)；费用 = 佣金（最低5元）+ 过户费 + 印花税
  - 每日收盘按持仓收盘价盯市（停牌用最近有效价），记录 equity / nav / 现金 / 持仓市值
  - 所有动作幂等：同一交易日重复运行不重复成交、不重复写入净值
  - 仅纸面模拟，不连接券商、不自动真实下单
"""
from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime
from pathlib import Path

from src.strategy.schema import (
    BASE_DIR, STRATEGY_IDS, atomic_write_json, iso_now, load_json, now_cn,
)

TDX_DB = BASE_DIR / "data" / "tdx" / "tdx.db"
STATE_RELPATH = Path("data") / "state" / "paper_account.json"
OUTPUT_RELPATH = Path("data") / "output" / "paper_account.json"
REPORT_RELPATH = Path("data") / "research" / "paper_trading_report.md"

DEFAULT_CFG = {
    "enabled": True,
    "account_id": "main",
    "initial_cash": 10000.0,
    "slippage_pct": 0.001,
    "commission_rate": 0.00025,
    "commission_min": 5.0,
    "stamp_duty_rate": 0.0005,
    "transfer_fee_rate": 0.00001,
    "max_hold_days": {"auction_momentum": 1, "tail_1430": 2, "swing_selector": 20},
    "default_stop_loss_pct": -0.05,
    "default_take_profit_pct": 0.10,
}


def _num(v, default=0.0):
    try:
        f = float(v)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _paper_cfg(rules: dict | None) -> dict:
    cfg = dict(DEFAULT_CFG)
    cfg.update((rules or {}).get("paper_trading") or {})
    return cfg


def _paths(base_dir: Path | None = None, state_path: str | Path | None = None):
    root = Path(base_dir) if base_dir else BASE_DIR
    st = Path(state_path) if state_path else (root / STATE_RELPATH)
    out = root / OUTPUT_RELPATH
    rep = root / REPORT_RELPATH
    return root, st, out, rep


def _new_state(cfg: dict) -> dict:
    return {
        "schema_version": "1.0",
        "account_id": cfg.get("account_id", "main"),
        "initial_cash": round(_num(cfg.get("initial_cash"), 10000.0), 2),
        "cash": round(_num(cfg.get("initial_cash"), 10000.0), 2),
        "orders": {},
        "positions": {},
        "fills": [],
        "closed_trades": [],
        "shadow_positions": [],
        "shadow_closed_trades": [],
        "nav_history": [],
        "last_processed_date": None,
        "created_at": iso_now(),
        "updated_at": iso_now(),
    }


def load_state(base_dir: Path | None = None, state_path: str | Path | None = None,
               cfg: dict | None = None) -> dict:
    cfg = cfg or _paper_cfg(None)
    _, st_path, _, _ = _paths(base_dir, state_path)
    st = load_json(st_path) if st_path.exists() else None
    if not isinstance(st, dict):
        return _new_state(cfg)
    for k, v in _new_state(cfg).items():
        st.setdefault(k, v)
    return st


# ---------- 行情读取 ----------

def _load_market_data(tdx_db: Path, codes: list[str], up_to: str | None = None):
    """从 daily（优先未复权）/daily_adj 构建交易日列表和所需标的 OHLC。"""
    conn = sqlite3.connect(f"file:{tdx_db.as_posix()}?mode=ro", uri=True, timeout=10)
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        date_set: set[str] = set()
        for tb in ("daily", "daily_adj"):
            if tb in tables:
                sql = f"SELECT DISTINCT trade_date FROM {tb}"
                params: list = []
                if up_to:
                    sql += " WHERE trade_date <= ?"
                    params.append(up_to)
                date_set.update(r[0] for r in conn.execute(sql, params))
        dates = sorted(date_set)
        bars: dict[str, dict[str, dict]] = {}
        for code in codes:
            by_date: dict[str, dict] = {}
            # daily 优先，daily_adj 补齐缺失日期
            for tb in ("daily", "daily_adj"):
                if tb not in tables:
                    continue
                try:
                    rows = conn.execute(
                        f"SELECT trade_date, open, high, low, close FROM {tb}"
                        " WHERE code=? ORDER BY trade_date", (code,)).fetchall()
                except sqlite3.Error:
                    continue
                for d, o, h, l, c in rows:
                    if up_to and d > up_to:
                        continue
                    if d not in by_date and c is not None and float(c) > 0:
                        by_date[d] = {"open": float(o) if o else float(c),
                                      "high": float(h) if h else float(c),
                                      "low": float(l) if l else float(c),
                                      "close": float(c)}
            bars[code] = by_date
        return dates, bars
    finally:
        conn.close()


def _next_trade_date(signal_date: str, dates: list[str]) -> str | None:
    for d in dates:
        if d > signal_date:
            return d
    return None


# ---------- 订单同步 ----------

def _extract_plan_orders(plan: dict, account_id: str) -> list[dict]:
    sid = plan.get("strategy_id")
    td = str(plan.get("trade_date") or "")
    if sid not in STRATEGY_IDS or not td or plan.get("status") != "ok":
        return []
    matches = plan.get("account_matches") or []
    picked_orders = None
    for m in matches:
        if str(m.get("account_id")) == account_id:
            picked_orders = m.get("orders") or []
            break
    if picked_orders is None:
        picked_orders = plan.get("candidates") or []
    out: list[dict] = []
    seen: set[str] = set()
    proxy = bool(plan.get("proxy_mode"))
    for o in picked_orders:
        code = str(o.get("code") or "")
        qty = int(_num(o.get("suggested_qty"), 0) or 0)
        if not code or qty <= 0 or code in seen:
            continue
        seen.add(code)
        flags = list(o.get("risk_flags") or [])
        is_proxy = proxy or bool(o.get("proxy_mode")) or any("offline_proxy" in str(x) for x in flags)
        out.append({
            "order_id": f"{sid}:{td}:{code}",
            "strategy_id": sid,
            "signal_date": td,
            "as_of": plan.get("as_of"),
            "code": code,
            "name": o.get("name") or "",
            "qty": qty,
            "reference_price": _num(o.get("reference_price"), 0.0),
            "score": _num(o.get("score"), 0.0),
            "risk_flags": flags,
            "proxy_mode": is_proxy,
        })
    return out


def sync_orders_from_plans(root: Path, state: dict, cfg: dict, rules: dict | None = None) -> int:
    """从策略历史/最新产物同步待执行纸面委托（去重、不覆盖已有成交）。"""
    src_dir = root / "data" / "output" / "strategy"
    files: list[Path] = []
    hist = src_dir / "history"
    if hist.exists():
        files.extend(sorted(hist.glob("*/*.json")))
    for sid in STRATEGY_IDS:
        p = src_dir / f"{sid}_latest.json"
        if p.exists():
            files.append(p)
    account_id = str(cfg.get("account_id", "main"))
    budget = (rules or {}).get("strategy_budget") or {}
    enforce_min = bool(cfg.get("enforce_min_order_amount", True))
    min_ticket = max(0.0, _num(budget.get("min_order_amount"), 0.0)) if enforce_min else 0.0
    added = 0
    for f in files:
        try:
            plan = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for order in _extract_plan_orders(plan, account_id):
            oid = order["order_id"]
            if oid in state["orders"]:
                continue
            # 小资金集中化：低于最低单笔金额的碎单不进入纸面账本（避免最低5元佣金吞噬收益）
            ref_amt = _num(order.get("reference_price"), 0.0) * int(order.get("qty") or 0)
            if min_ticket > 0 and ref_amt > 0 and ref_amt < min_ticket - 1e-6:
                continue
            order.update({"exec_date": None, "status": "pending", "reason": "",
                          "created_at": iso_now()})
            state["orders"][oid] = order
            added += 1
    # 若最新策略产物因 pending 资金/仓位预占重匹配不再包含某笔同日 pending，则取消该委托
    for sid in STRATEGY_IDS:
        lp = src_dir / f"{sid}_latest.json"
        if not lp.exists():
            continue
        try:
            plan = json.loads(lp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        td = str(plan.get("trade_date") or "")
        active = {o["order_id"]: o for o in _extract_plan_orders(plan, account_id)}
        for oid, o in list(state["orders"].items()):
            if o.get("status") != "pending" or str(o.get("strategy_id")) != sid:
                continue
            if str(o.get("signal_date")) != td:
                continue
            if oid not in active:
                o["status"] = "cancelled_rebalance"
                o["reason"] = "匹配结果更新（pending 资金/仓位预占重匹配），不再保留该委托"
                added += 1
            else:
                ao = active[oid]
                for k in ("qty", "reference_price", "score", "risk_flags", "proxy_mode"):
                    if ao.get(k) is not None:
                        o[k] = ao[k]
    return added


# ---------- 费用与成交 ----------

def _buy_fees(amount: float, cfg: dict) -> dict:
    comm = max(float(cfg.get("commission_min", 5.0)),
               amount * float(cfg.get("commission_rate", 0.00025)))
    transfer = amount * float(cfg.get("transfer_fee_rate", 0.00001))
    comm = round(comm, 2)
    transfer = round(transfer, 2)
    return {"commission": comm, "transfer": transfer, "stamp": 0.0,
            "total": round(comm + transfer, 2)}


def _sell_fees(amount: float, cfg: dict) -> dict:
    comm = max(float(cfg.get("commission_min", 5.0)),
               amount * float(cfg.get("commission_rate", 0.00025)))
    transfer = amount * float(cfg.get("transfer_fee_rate", 0.00001))
    stamp = amount * float(cfg.get("stamp_duty_rate", 0.0005))
    comm, transfer, stamp = round(comm, 2), round(transfer, 2), round(stamp, 2)
    return {"commission": comm, "transfer": transfer, "stamp": stamp,
            "total": round(comm + transfer + stamp, 2)}


def _exit_params(strategy_id: str, rules: dict, cfg: dict) -> dict:
    scfg = (rules or {}).get(strategy_id) or {}
    stop = _num(scfg.get("stop_loss_pct"), _num(cfg.get("default_stop_loss_pct"), -0.05))
    take = scfg.get("take_profit_pct")
    if take is None:
        take = scfg.get("take_profit_max_pct")
    take = _num(take, _num(cfg.get("default_take_profit_pct"), 0.10))
    hold_map = cfg.get("max_hold_days") or {}
    hold = scfg.get("max_hold_days", hold_map.get(strategy_id, 5))
    return {"stop_loss_pct": float(stop), "take_profit_pct": float(take),
            "max_hold_days": max(1, int(_num(hold, 5)))}


# ---------- 主流程 ----------

def run_paper_trading(trade_date: str | None = None, *, base_dir: Path | None = None,
                      tdx_db: str | Path | None = None, rules: dict | None = None,
                      state_path: str | Path | None = None, now: datetime | None = None,
                      save: bool = True) -> dict:
    """自动处理最新可交易日的纸面委托/退出/盯市，并持久化净值。幂等。"""
    if rules is None:
        from src.strategy.features import load_rules
        rules = load_rules()
    cfg = _paper_cfg(rules)
    root, st_path, out_path, rep_path = _paths(base_dir, state_path)
    if not cfg.get("enabled", True):
        return {"enabled": False, "changed": False, "message": "paper_trading disabled"}
    tdx = Path(tdx_db) if tdx_db else TDX_DB
    if not tdx.exists():
        return {"enabled": True, "changed": False, "error": f"tdx db not found: {tdx}"}
    state = load_state(base_dir, st_path, cfg)
    # 首次/重置初始资金
    if not state["nav_history"] and not state["fills"] and state["last_processed_date"] is None:
        state["initial_cash"] = round(_num(cfg.get("initial_cash"), 10000.0), 2)
        state["cash"] = state["initial_cash"]

    added = sync_orders_from_plans(root, state, cfg, rules)
    changed = added > 0
    codes = sorted({o["code"] for o in state["orders"].values()} |
                   set((state.get("positions") or {}).keys()))
    dates, bars = _load_market_data(tdx, codes, up_to=trade_date)
    date_idx = {d: i for i, d in enumerate(dates)}
    # 分配执行日（信号日后的下一交易日）并清理错过执行的委托
    last_done = state.get("last_processed_date")
    for o in state["orders"].values():
        if o.get("status") != "pending":
            continue
        if not o.get("exec_date"):
            nxt = _next_trade_date(str(o.get("signal_date")), dates)
            if nxt:
                o["exec_date"] = nxt
                changed = True
        ed = o.get("exec_date")
        if ed and last_done and ed <= last_done:
            o["status"] = "cancelled_missed_execution"
            o["reason"] = "执行日已处理完，委托补录过期"
            changed = True

    # 待处理日期：首个待成交执行日或上次处理日的下一交易日
    pending_execs = [o["exec_date"] for o in state["orders"].values()
                     if o.get("status") == "pending" and o.get("exec_date")]
    if last_done is not None:
        start_dates = [d for d in dates if d > last_done]
    elif pending_execs:
        start_dates = [d for d in dates if d >= min(pending_execs)]
    else:
        start_dates = []
    # 若无持仓/待执行，不产生空净值日
    if not state.get("positions") and not [o for o in state["orders"].values() if o.get("status") == "pending"]:
        start_dates = []

    slippage = _num(cfg.get("slippage_pct"), 0.001)
    max_concurrent = int(_num(((rules or {}).get("strategy_budget") or {})
                              .get("max_concurrent_positions"), 0) or 0)

    for D in start_dates:
        day_changed = False
        # 当日行情整体尚未入库（如通达信盘后数据 16:00 后才更新，15:xx 跑 ETL 只到前一日）：
        # 必须先跳过该日，不能把“无行情”当成全市场停牌而提前写入空净值日/推进 last_processed_date。
        if not any(D in (bars.get(c) or {}) for c in codes):
            continue
        # 1) 先处理退出（持仓 entry_date < D，满足 T+1）
        for code in sorted(list((state.get("positions") or {}).keys())):
            pos = state["positions"][code]
            if str(pos.get("entry_date")) >= D:
                continue
            bar = (bars.get(code) or {}).get(D)
            if not bar:
                continue  # 停牌，继续持有并使用最近价格盯市
            entry = float(pos["entry_price"])
            stop_pct = _num(pos.get("stop_loss_pct"), -0.05)
            take_pct = _num(pos.get("take_profit_pct"), 0.10)
            stop_price = entry * (1.0 + stop_pct)
            take_price = entry * (1.0 + take_pct)
            o, h, l, c = bar["open"], bar["high"], bar["low"], bar["close"]
            exit_price = None
            reason = None
            if o <= stop_price:
                exit_price, reason = o, "stop_loss_gap"
            elif o >= take_price:
                exit_price, reason = o, "take_profit_gap"
            elif l <= stop_price:
                exit_price, reason = stop_price, "stop_loss"
            elif h >= take_price:
                exit_price, reason = take_price, "take_profit"
            else:
                held_days = date_idx.get(D, 0) - date_idx.get(str(pos.get("entry_date")), 0)
                max_hold = max(1, int(_num(pos.get("max_hold_days"), 5)))
                if held_days >= max_hold:
                    exit_price, reason = c, "max_hold_days"
            if exit_price is None:
                continue
            fill_px = round(exit_price * (1.0 - slippage), 2)
            if fill_px <= 0:
                continue
            qty = int(pos["qty"])
            amount = round(qty * fill_px, 2)
            fees = _sell_fees(amount, cfg)
            proceeds = round(amount - fees["total"], 2)
            cost_basis = float(pos.get("total_cost") or 0.0)
            realized = round(proceeds - cost_basis, 2)
            state["cash"] = round(_num(state["cash"]) + proceeds, 2)
            state["positions"].pop(code, None)
            state["fills"].append({
                "trade_date": D, "side": "sell", "strategy_id": pos.get("strategy_id"),
                "code": code, "name": pos.get("name"), "qty": qty, "price": fill_px,
                "amount": amount, "fees": fees, "proceeds": proceeds,
                "realized_pnl": realized, "reason": reason,
                "entry_date": pos.get("entry_date"), "entry_price": entry,
                "proxy_mode": bool(pos.get("proxy_mode")),
                "cash_after": state["cash"],
            })
            state["closed_trades"].append({
                "strategy_id": pos.get("strategy_id"), "code": code, "name": pos.get("name"),
                "qty": qty, "entry_date": pos.get("entry_date"), "exit_date": D,
                "entry_price": entry, "exit_price": fill_px,
                "cost_basis": round(cost_basis, 2), "proceeds": proceeds,
                "realized_pnl": realized,
                "return_pct": round(realized / cost_basis, 6) if cost_basis > 0 else 0.0,
                "exit_reason": reason, "proxy_mode": bool(pos.get("proxy_mode")),
            })
            day_changed = True

        # 2b) 尾盘止损规则影子对照（不影响真实持仓/现金/净值）
        for sp in list(state.get("shadow_positions") or []):
            if str(sp.get("entry_date")) >= D:
                continue
            bar = (bars.get(sp.get("code")) or {}).get(D)
            if not bar:
                continue
            entry = float(sp["entry_price"])
            stop_pct = _num(sp.get("stop_loss_pct"), -0.04)
            take_pct = _num(sp.get("take_profit_pct"), 0.08)
            stop_price = entry * (1.0 + stop_pct)
            take_price = entry * (1.0 + take_pct)
            o_, h_, l_, c_ = bar["open"], bar["high"], bar["low"], bar["close"]
            exit_price = None
            reason = None
            if o_ <= stop_price:
                exit_price, reason = o_, "stop_loss_gap"
            elif o_ >= take_price:
                exit_price, reason = o_, "take_profit_gap"
            elif str(sp.get("stop_mode")) == "close":
                # 收盘价止损：仅收盘跌破止损才卖，规避盘中下影线假触发
                if h_ >= take_price:
                    exit_price, reason = take_price, "take_profit"
                elif c_ <= stop_price:
                    exit_price, reason = c_, "stop_loss_close"
            else:
                if l_ <= stop_price:
                    exit_price, reason = stop_price, "stop_loss"
                elif h_ >= take_price:
                    exit_price, reason = take_price, "take_profit"
            if exit_price is None:
                held_days = date_idx.get(D, 0) - date_idx.get(str(sp.get("entry_date")), 0)
                if held_days >= max(1, int(_num(sp.get("max_hold_days"), 2))):
                    exit_price, reason = c_, "max_hold_days"
            if exit_price is None:
                sp["last_price"] = c_
                continue
            fill_px = round(float(exit_price) * (1.0 - slippage), 2)
            if fill_px <= 0:
                continue
            qty = int(sp.get("qty") or 0)
            amount = round(qty * fill_px, 2)
            fees = _sell_fees(amount, cfg)
            proceeds = round(amount - fees["total"], 2)
            cost_basis = float(sp.get("cost_basis") or 0.0)
            realized = round(proceeds - cost_basis, 2)
            state.setdefault("shadow_closed_trades", []).append({
                "variant": sp.get("variant"), "strategy_id": sp.get("strategy_id"),
                "code": sp.get("code"), "name": sp.get("name"), "qty": qty,
                "entry_date": sp.get("entry_date"), "exit_date": D,
                "entry_price": entry, "exit_price": fill_px,
                "cost_basis": round(cost_basis, 2), "proceeds": proceeds,
                "realized_pnl": realized,
                "return_pct": round(realized / cost_basis, 6) if cost_basis > 0 else 0.0,
                "exit_reason": reason, "stop_mode": sp.get("stop_mode"),
                "shadow_id": sp.get("shadow_id"),
            })
            state["shadow_positions"] = [
                x for x in (state.get("shadow_positions") or [])
                if x.get("shadow_id") != sp.get("shadow_id")]
            day_changed = True

        # 2) 处理当日开盘买入委托
        for oid in sorted(list(state["orders"].keys())):
            o = state["orders"][oid]
            if o.get("status") != "pending" or o.get("exec_date") != D:
                continue
            code = o["code"]
            bar = (bars.get(code) or {}).get(D)
            if not bar or not bar.get("open"):
                o["status"] = "cancelled_no_market_data"
                o["reason"] = "执行日无开盘价（停牌/缺数据）"
                day_changed = True
                continue
            if max_concurrent > 0 and len(state.get("positions") or {}) >= max_concurrent \
                    and code not in (state.get("positions") or {}):
                o["status"] = "rejected_max_positions"
                o["reason"] = f"已达账户最大同时持仓数 {max_concurrent}"
                day_changed = True
                continue
            qty = int(o.get("qty") or 0)
            fill_px = round(float(bar["open"]) * (1.0 + slippage), 2)
            amount = round(qty * fill_px, 2)
            fees = _buy_fees(amount, cfg)
            total_cost = round(amount + fees["total"], 2)
            if _num(state["cash"]) + 1e-6 < total_cost:
                o["status"] = "rejected_insufficient_cash"
                o["reason"] = f"可用资金 {state['cash']:.2f} < 需 {total_cost:.2f}"
                day_changed = True
                continue
            state["cash"] = round(_num(state["cash"]) - total_cost, 2)
            ep = _exit_params(str(o.get("strategy_id")), rules or {}, cfg)
            pos = {
                "code": code, "name": o.get("name"), "strategy_id": o.get("strategy_id"),
                "qty": qty, "entry_date": D, "entry_price": fill_px,
                "amount": amount, "buy_fees": fees["total"], "total_cost": total_cost,
                "stop_loss_pct": ep["stop_loss_pct"], "take_profit_pct": ep["take_profit_pct"],
                "max_hold_days": ep["max_hold_days"], "last_price": fill_px,
                "proxy_mode": bool(o.get("proxy_mode")),
                "risk_flags": list(o.get("risk_flags") or []),
                "order_id": oid, "signal_date": o.get("signal_date"),
            }
            state["positions"][code] = pos
            # 尾盘策略影子对照：按变体规则独立模拟退出，不影响真实纸面账本
            if o.get("strategy_id") == "tail_1430":
                for v in (cfg.get("tail_shadow_variants") or []):
                    vname = str(v.get("name") or "").strip()
                    if not vname:
                        continue
                    state.setdefault("shadow_positions", []).append({
                        "variant": vname, "shadow_id": f"{vname}|{oid}",
                        "strategy_id": o.get("strategy_id"), "code": code,
                        "name": o.get("name"), "qty": qty, "entry_date": D,
                        "entry_price": fill_px, "cost_basis": total_cost,
                        "stop_loss_pct": _num(v.get("stop_loss_pct"), ep["stop_loss_pct"]),
                        "take_profit_pct": _num(v.get("take_profit_pct"), ep["take_profit_pct"]),
                        "max_hold_days": max(1, int(_num(v.get("max_hold_days"), ep["max_hold_days"]))),
                        "stop_mode": str(v.get("stop_mode") or "intraday"),
                        "last_price": fill_px,
                    })
            o["status"] = "filled"
            o["fill_date"] = D
            o["fill_price"] = fill_px
            o["filled_qty"] = qty
            o["fill_amount"] = amount
            o["fill_fees"] = fees["total"]
            state["fills"].append({
                "trade_date": D, "side": "buy", "strategy_id": o.get("strategy_id"),
                "code": code, "name": o.get("name"), "qty": qty, "price": fill_px,
                "amount": amount, "fees": fees, "total_cost": total_cost,
                "reason": "next_open_entry", "signal_date": o.get("signal_date"),
                "proxy_mode": bool(o.get("proxy_mode")),
                "risk_flags": list(o.get("risk_flags") or []),
                "cash_after": state["cash"],
            })
            day_changed = True

        # 3) 收盘盯市与净值
        pos_value = 0.0
        unrealized = 0.0
        for code, pos in (state.get("positions") or {}).items():
            bar = (bars.get(code) or {}).get(D)
            if bar and bar.get("close"):
                pos["last_price"] = float(bar["close"])
            last_px = _num(pos.get("last_price"), _num(pos.get("entry_price")))
            mv = round(int(pos["qty"]) * last_px, 2)
            pos["market_value"] = mv
            pos["unrealized_pnl"] = round(mv - float(pos["total_cost"]), 2)
            pos_value += mv
            unrealized += pos["unrealized_pnl"]
        equity = round(_num(state["cash"]) + pos_value, 2)
        initial = max(1e-6, _num(state.get("initial_cash"), cfg.get("initial_cash", 10000.0)))
        nav = round(equity / initial, 6)
        history = state.setdefault("nav_history", [])
        prev_nav = float(history[-1]["nav"]) if history else 1.0
        snap = {
            "trade_date": D, "cash": round(_num(state["cash"]), 2),
            "positions_value": round(pos_value, 2), "equity": equity, "nav": nav,
            "daily_return": round(nav / prev_nav - 1.0, 6) if prev_nav > 0 else 0.0,
            "unrealized_pnl": round(unrealized, 2),
            "positions_count": len(state.get("positions") or {}),
        }
        if history and history[-1]["trade_date"] == D:
            history[-1] = snap
        else:
            history.append(snap)
        state["last_processed_date"] = D
        day_changed = True
        changed = changed or day_changed

    # 同步持仓最新价（停牌沿用最近价）
    summary = summarize_state(state, rules)
    state["summary"] = summary
    state["updated_at"] = iso_now()
    if save and (changed or not out_path.exists() or not rep_path.exists()):
        atomic_write_json(st_path, state)
        payload = paper_api_payload_from_state(state, cfg)
        atomic_write_json(out_path, payload)
        rep_path.parent.mkdir(parents=True, exist_ok=True)
        rep_path.write_text(render_report(payload, rules or {}), encoding="utf-8")
    return {
        "enabled": True, "changed": bool(changed), "orders_added": added,
        "last_processed_date": state.get("last_processed_date"),
        "summary": summary, "state_path": str(st_path), "output_path": str(out_path),
        "fills_total": len(state.get("fills") or []),
        "positions": state.get("positions") or {},
        "nav_history": state.get("nav_history") or [],
    }


def summarize_state(state: dict, rules: dict | None = None) -> dict:
    cfg = _paper_cfg(rules or {})
    history = state.get("nav_history") or []
    initial = _num(state.get("initial_cash"), cfg.get("initial_cash", 10000.0))
    latest_nav = float(history[-1]["nav"]) if history else 1.0
    peak = 0.0
    max_dd = 0.0
    for h in history:
        nav = float(h.get("nav") or 0.0)
        peak = max(peak, nav)
        if peak > 0:
            max_dd = min(max_dd, nav / peak - 1.0)
    closed = state.get("closed_trades") or []
    wins = [t for t in closed if float(t.get("realized_pnl") or 0) > 0]
    losses = [t for t in closed if float(t.get("realized_pnl") or 0) <= 0]
    gross_w = sum(float(t["realized_pnl"]) for t in wins)
    gross_l = abs(sum(float(t["realized_pnl"]) for t in losses))
    pf = round(gross_w / gross_l, 4) if gross_l > 0 else (99.0 if gross_w > 0 else 0.0)
    fills = state.get("fills") or []
    fees_total = 0.0
    for f in fills:
        fees_total += float((f.get("fees") or {}).get("total") or 0.0)
    pos_value = 0.0
    unrealized = 0.0
    for pos in (state.get("positions") or {}).values():
        pos_value += float(pos.get("market_value") or 0.0)
        unrealized += float(pos.get("unrealized_pnl") or 0.0)
    cash = _num(state.get("cash"), initial)
    shadow_closed = state.get("shadow_closed_trades") or []
    variants: dict[str, dict] = {}
    for t in shadow_closed:
        v = str(t.get("variant") or "unknown")
        d = variants.setdefault(v, {"trades": 0, "wins": 0, "realized_pnl": 0.0, "_returns": []})
        d["trades"] += 1
        pnl = float(t.get("realized_pnl") or 0)
        d["realized_pnl"] = round(d["realized_pnl"] + pnl, 2)
        if pnl > 0:
            d["wins"] += 1
        d["_returns"].append(float(t.get("return_pct") or 0))
    for d in variants.values():
        d["win_rate"] = round(d["wins"] / d["trades"], 4) if d["trades"] else 0.0
        d["avg_return"] = round(sum(d["_returns"]) / len(d["_returns"]), 4) if d["_returns"] else 0.0
        d.pop("_returns", None)
    tail_shadow = {
        "variants": variants, "closed": len(shadow_closed),
        "open": len(state.get("shadow_positions") or []),
    }
    return {
        "account_id": state.get("account_id"),
        "initial_cash": round(initial, 2),
        "cash": round(cash, 2),
        "positions_value": round(pos_value, 2),
        "equity": round(cash + pos_value, 2),
        "nav": round(latest_nav, 6),
        "total_return": round(latest_nav - 1.0, 6),
        "max_drawdown": round(abs(max_dd), 6),
        "realized_pnl": round(sum(float(t.get("realized_pnl") or 0) for t in closed), 2),
        "unrealized_pnl": round(unrealized, 2),
        "total_fees": round(fees_total, 2),
        "closed_trades": len(closed),
        "win_rate": round(len(wins) / len(closed), 4) if closed else 0.0,
        "profit_factor": pf,
        "fills_total": len(fills),
        "buys_total": sum(1 for f in fills if f.get("side") == "buy"),
        "sells_total": sum(1 for f in fills if f.get("side") == "sell"),
        "pending_orders": sum(1 for o in (state.get("orders") or {}).values()
                              if o.get("status") == "pending"),
        "cancelled_orders": sum(1 for o in (state.get("orders") or {}).values()
                                if str(o.get("status", "")).startswith("cancelled") or
                                str(o.get("status", "")).startswith("rejected")),
        "open_positions": len(state.get("positions") or {}),
        "nav_days": len(history),
        "first_nav_date": history[0]["trade_date"] if history else None,
        "last_nav_date": history[-1]["trade_date"] if history else None,
        "last_processed_date": state.get("last_processed_date"),
        "updated_at": state.get("updated_at"),
        "paper_only": True,
        "tail_shadow": tail_shadow,
        "note": "纸面自动交易：下一交易日开盘价成交，T+1 可卖；含佣金(最低5元)/过户费/印花税/滑点；不连接券商、不真实下单。",
    }


def paper_api_payload_from_state(state: dict, cfg: dict | None = None) -> dict:
    cfg = cfg or _paper_cfg(None)
    orders = sorted((state.get("orders") or {}).values(),
                    key=lambda o: (str(o.get("exec_date") or ""), str(o.get("order_id"))))
    return {
        "schema_version": "1.0",
        "enabled": bool(cfg.get("enabled", True)),
        "account_id": state.get("account_id"),
        "summary": state.get("summary") or summarize_state(state),
        "positions": list((state.get("positions") or {}).values()),
        "fills": state.get("fills") or [],
        "closed_trades": state.get("closed_trades") or [],
        "shadow_positions": state.get("shadow_positions") or [],
        "shadow_closed_trades": state.get("shadow_closed_trades") or [],
        "nav_history": state.get("nav_history") or [],
        "orders": orders,
        "last_processed_date": state.get("last_processed_date"),
        "updated_at": state.get("updated_at"),
        "paper_only": True,
    }


def paper_api_payload(base_dir: Path | None = None, state_path: str | Path | None = None) -> dict:
    root, st_path, out_path, _ = _paths(base_dir, state_path)
    if out_path.exists():
        data = load_json(out_path)
        if isinstance(data, dict):
            return data
    st = load_state(base_dir, st_path, _paper_cfg(None))
    return paper_api_payload_from_state(st)


def auto_run(base_dir: Path | None = None, tdx_db: str | Path | None = None,
             rules: dict | None = None, trade_date: str | None = None) -> dict:
    """调度器每次轮询调用：无新数据/无新委托时幂等返回，不重复写盘。"""
    try:
        res = run_paper_trading(trade_date=trade_date, base_dir=base_dir, tdx_db=tdx_db,
                                rules=rules, save=True)
        return {
            "changed": res.get("changed"),
            "orders_added": res.get("orders_added"),
            "last_processed_date": res.get("last_processed_date"),
            "equity": (res.get("summary") or {}).get("equity"),
            "nav": (res.get("summary") or {}).get("nav"),
            "fills_total": res.get("fills_total"),
            "error": res.get("error"),
        }
    except Exception as e:
        return {"changed": False, "error": f"{type(e).__name__}: {e}"}


def render_report(payload: dict, rules: dict | None = None) -> str:
    s = payload.get("summary") or {}
    lines = [
        "# 纸面自动交易报告",
        "",
        f"- 更新时间：{s.get('updated_at')}",
        f"- 账户：{payload.get('account_id')}（初始资金 {s.get('initial_cash', 0):.2f} 元）",
        f"- 最新净值日：{s.get('last_nav_date')}，净值 **{s.get('nav', 0):.4f}**，累计收益 **{s.get('total_return', 0):.2%}**，最大回撤 **{s.get('max_drawdown', 0):.2%}**",
        f"- 现金 {s.get('cash', 0):.2f} 元，持仓市值 {s.get('positions_value', 0):.2f} 元，总权益 {s.get('equity', 0):.2f} 元，累计费用 {s.get('total_fees', 0):.2f} 元",
        f"- 成交 {s.get('fills_total', 0)} 笔（买 {s.get('buys_total', 0)} / 卖 {s.get('sells_total', 0)}），已平仓 {s.get('closed_trades', 0)} 笔，胜率 {s.get('win_rate', 0):.1%}，盈亏比 {s.get('profit_factor', 0)}",
        "",
        "## 执行规则",
        "- 信号全部在下一交易日开盘价成交（避免盘后/收盘价前视）；买入价=开盘价×(1+滑点)，卖出价=触发价×(1-滑点)",
        "- 佣金 0.025%（最低 5 元）、过户费 0.001%、卖出印花税 0.05%，均已计入净值",
        "- T+1 可卖；止损/止盈/最长持有天数按策略配置；停牌无法成交的委托会取消并记录原因",
        "- 仅纸面模拟，不连接券商、不自动真实下单；盘后代理信号（offline_proxy）在纸面账本中也会标注",
        "",
        "## 每日净值",
        "| 交易日 | 现金 | 持仓市值 | 总权益 | 净值 | 当日收益 | 持仓数 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for h in payload.get("nav_history") or []:
        lines.append(
            f"| {h.get('trade_date')} | {h.get('cash', 0):.2f} | {h.get('positions_value', 0):.2f} | "
            f"{h.get('equity', 0):.2f} | {h.get('nav', 0):.4f} | {h.get('daily_return', 0):.2%} | {h.get('positions_count', 0)} |")
    lines += ["", "## 当前持仓", "| 代码 | 名称 | 策略 | 数量 | 买入日 | 成本价 | 现价 | 市值 | 浮动盈亏 |",
              "|---|---|---|---:|---|---:|---:|---:|---:|"]
    for p in payload.get("positions") or []:
        lines.append(
            f"| {p.get('code')} | {p.get('name')} | {p.get('strategy_id')} | {p.get('qty')} | {p.get('entry_date')} | "
            f"{p.get('entry_price', 0):.2f} | {p.get('last_price', 0):.2f} | {p.get('market_value', 0):.2f} | {p.get('unrealized_pnl', 0):.2f} |")
    if not payload.get("positions"):
        lines.append("| — | — | — | — | — | — | — | — | — |")
    lines += ["", "## 当前委托/成交状态", "| 信号日 | 策略 | 代码 | 名称 | 数量 | 状态 | 说明 |",
              "|---|---|---|---|---:|---|---|"]
    for o in payload.get("orders") or []:
        lines.append(
            f"| {o.get('signal_date')} | {o.get('strategy_id')} | {o.get('code')} | {o.get('name')} | {o.get('qty')} | "
            f"{o.get('status')} | {o.get('reason') or ('执行日 ' + str(o.get('exec_date') or '待定'))} |")
    ts = s.get("tail_shadow") or {}
    if ts.get("variants") or ts.get("open"):
        lines += ["", "## 尾盘止损规则影子对照（不影响真实纸面账本）",
                  "| 变体 | 已平仓 | 胜率 | 平均收益率 | 已实现盈亏 | 持仓中 |",
                  "|---|---:|---:|---:|---:|---:|"]
        for v_name, d in (ts.get("variants") or {}).items():
            lines.append(
                f"| {v_name} | {d.get('trades', 0)} | {d.get('win_rate', 0):.1%} | "
                f"{d.get('avg_return', 0):.2%} | {d.get('realized_pnl', 0):.2f} | — |")
        if ts.get("open"):
            lines.append(f"| （影子持仓合计） | — | — | — | — | {ts.get('open', 0)} |")
    return "\n".join(lines) + "\n"
