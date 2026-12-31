"""
matcher.py — 账户级自动资金匹配引擎

目标：
  - 以每个账户的「实际可用资金」为核心约束，自动把策略候选匹配为账户级建议委托额度
  - 自动触发：策略生成时 runner 立即匹配；账户资金变化由调度器检测 fingerprint 后自动重匹配
  - 硬约束：不超过账户可用资金、策略预算、总仓上限、单票上限、整手、最大持仓只数
  - 效率：按分数排序 + 首轮分配 + 残差填充（最大化资金利用率、避免不足匹配）
  - 公平：所有账户使用同一套候选顺序、约束和算法；等资金账户得到一致结果；按资金规模等比例缩放
  - 幂等：同一策略同一交易日重跑会替换旧匹配，不重复占用资金
  - 只产出模拟匹配建议，不连接券商、不真实下单
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from src.strategy.schema import (
    BASE_DIR, STRATEGY_IDS, atomic_write_json, iso_now, load_json, load_latest_plan, save_plan,
)

INTRADAY_STRATEGIES = ("auction_momentum", "tail_1430")
DEFAULT_ACCOUNTS_FILE = BASE_DIR / "config" / "accounts.json"
MATCH_STATE_RELPATH = Path("data") / "state" / "auto_match_state.json"


def _num(val, default=None):
    try:
        if val is None or val == "":
            return default
        f = float(val)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


# ---------- 账户加载 ----------

def _normalize_account(row: dict, index: int = 0) -> dict | None:
    if not isinstance(row, dict):
        return None
    aid = str(row.get("account_id") or row.get("id") or f"account_{index + 1}").strip()
    if not aid:
        return None
    cash = _num(row.get("available_cash", row.get("cash", row.get("available_amount"))), None)
    if cash is None or cash < 0:
        return None
    reserved = _num(row.get("reserved_cash"), 0.0) or 0.0
    return {
        "account_id": aid,
        "name": str(row.get("name") or aid),
        "available_cash": round(float(cash), 2),
        "reserved_cash": round(max(0.0, float(reserved)), 2),
        "enabled": bool(row.get("enabled", True)),
    }


def load_accounts(path: str | Path | None = None, rules: dict | None = None) -> list[dict]:
    """读取账户配置；文件缺失时回退到 rules.strategy_budget.account_size 的默认账户。"""
    p = Path(path) if path else DEFAULT_ACCOUNTS_FILE
    raw_accounts = None
    if p.exists():
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(obj, list):
                raw_accounts = obj
            elif isinstance(obj, dict):
                raw_accounts = obj.get("accounts")
        except (OSError, ValueError, json.JSONDecodeError):
            raw_accounts = None
    if raw_accounts is not None:
        out: list[dict] = []
        seen: set[str] = set()
        for i, row in enumerate(raw_accounts or []):
            acct = _normalize_account(row, i)
            if acct and acct["account_id"] not in seen:
                seen.add(acct["account_id"])
                out.append(acct)
        return out
    budget = (rules or {}).get("strategy_budget") or {}
    cash = _num(budget.get("account_size"), 10000.0) or 10000.0
    return [{
        "account_id": "default", "name": "默认账户",
        "available_cash": round(max(0.0, float(cash)), 2),
        "reserved_cash": 0.0, "enabled": True,
    }]


def accounts_fingerprint(accounts: list[dict]) -> str:
    """账户实际可用资金/保留资金等内容指纹，用于自动检测变化并触发重匹配。"""
    norm = [
        {"account_id": a.get("account_id"), "name": a.get("name"),
         "available_cash": round(float(a.get("available_cash") or 0), 2),
         "reserved_cash": round(float(a.get("reserved_cash") or 0), 2),
         "enabled": bool(a.get("enabled", True))}
        for a in (accounts or [])
    ]
    norm.sort(key=lambda x: str(x["account_id"]))
    return hashlib.sha1(json.dumps(norm, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:16]


# ---------- 状态与锁 ----------

def _state_path(base_dir: Path | None = None, state_path: str | Path | None = None) -> Path:
    if state_path:
        return Path(state_path)
    root = Path(base_dir) if base_dir else BASE_DIR
    return root / MATCH_STATE_RELPATH


@contextmanager
def _file_lock(lock_path: Path, timeout: float = 5.0):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    start = time.time()
    fd = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode("ascii", "ignore"))
            os.close(fd)
            fd = None
            break
        except FileExistsError:
            try:
                if time.time() - lock_path.stat().st_mtime > 30:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.time() - start > timeout:
                raise TimeoutError(f"自动匹配状态锁超时: {lock_path}")
            time.sleep(0.02)
    try:
        yield
    finally:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def _load_state(state_path: Path) -> dict:
    st = load_json(state_path) if state_path.exists() else None
    if not isinstance(st, dict):
        st = {}
    st.setdefault("schema_version", "1.0")
    st.setdefault("by_date", {})
    st.setdefault("candidate_pools", {})
    return st


def _prune_state(st: dict, keep_dates: int = 8) -> None:
    for key in ("by_date", "candidate_pools"):
        bucket = st.get(key) or {}
        dates = sorted(bucket.keys())
        for d in dates[:-keep_dates] if len(dates) > keep_dates else []:
            bucket.pop(d, None)


# ---------- 候选池 ----------

def _compact_candidate(c: dict) -> dict | None:
    code = str(c.get("code") or "").strip()
    price = _num(c.get("reference_price", c.get("price")), None)
    score = _num(c.get("score"), 0.0) or 0.0
    if not code or price is None or price <= 0:
        return None
    item = dict(c)
    item.pop("features", None)
    item["code"] = code
    item["reference_price"] = round(float(price), 4)
    item["price"] = round(float(price), 4)
    item["score"] = round(float(score), 6)
    item.setdefault("name", str(c.get("name") or ""))
    item.setdefault("reasons", [])
    item.setdefault("risk_flags", ["paper_only"])
    item.setdefault("suggested_qty", 0)
    item.setdefault("position_weight", 0.0)
    return item


def build_candidate_pool(plan: dict, signal_pool: list[dict] | None = None) -> list[dict]:
    """把引擎信号池补齐为匹配候选池（保留原候选理由/止损等展示字段，去重取最高分）。"""
    templates = {str(c.get("code")): c for c in (plan.get("candidates") or []) if c.get("code")}
    raw = signal_pool if signal_pool else [c for c in (plan.get("candidates") or [])]
    seen: dict[str, dict] = {}
    for src in raw or []:
        if not isinstance(src, dict):
            continue
        code = str(src.get("code") or "").strip()
        if not code:
            continue
        tpl = dict(templates.get(code) or {})
        tpl.update({k: v for k, v in src.items() if k not in ("features",) and v is not None})
        feats = src.get("features") if isinstance(src.get("features"), dict) else {}
        if not tpl.get("name") and feats.get("name"):
            tpl["name"] = feats.get("name")
        if "reference_price" not in tpl and src.get("price") is not None:
            tpl["reference_price"] = src.get("price")
        item = _compact_candidate(tpl)
        if not item:
            continue
        if code not in seen or item["score"] > seen[code]["score"]:
            seen[code] = item
    pool = list(seen.values())
    pool.sort(key=lambda c: (-float(c["score"]), c["code"]))
    return pool


# ---------- 单账户匹配核心 ----------

def _empty_match(acct: dict, reason: str) -> dict:
    avail = float(acct.get("available_cash") or 0.0)
    reserved = float(acct.get("reserved_cash") or 0.0)
    return {
        "account_id": acct.get("account_id"),
        "name": acct.get("name") or acct.get("account_id"),
        "enabled": bool(acct.get("enabled", True)),
        "available_cash": round(avail, 2),
        "reserved_cash": round(reserved, 2),
        "other_occupied_amount": 0.0,
        "usable_cash": round(max(0.0, avail - reserved), 2),
        "base_room_amount": 0.0,
        "market_multiplier": 1.0,
        "strategy_cap_amount": 0.0,
        "matched_amount": 0.0,
        "remaining_usable_cash": round(max(0.0, avail - reserved), 2),
        "position_weight": 0.0,
        "matched_count": 0,
        "orders": [],
        "warnings": [reason] if reason else [],
    }


def _match_account(candidates: list[dict], acct: dict, rules: dict, strategy_id: str,
                   market_multiplier: float, occupied: dict) -> dict:
    b = rules.get("strategy_budget") or {}
    side = b.get(strategy_id) or {}
    avail = max(0.0, float(acct.get("available_cash") or 0.0))
    reserved = max(0.0, float(acct.get("reserved_cash") or 0.0))
    other_total = max(0.0, float((occupied or {}).get("total") or 0.0))
    other_intraday = max(0.0, float((occupied or {}).get("intraday") or 0.0))
    usable = max(0.0, avail - reserved - other_total)
    total_cap_ratio = max(0.0, float(b.get("total_weight_cap", max(float(b.get("intraday_max_weight", 0.70)), 0.80))))
    intraday_ratio = max(0.0, float(b.get("intraday_max_weight", 0.70)))
    side_cap_ratio = max(0.0, float(side.get("max_weight", 0.30)))
    total_room = max(0.0, avail * total_cap_ratio - reserved - other_total)
    if strategy_id in INTRADAY_STRATEGIES:
        intraday_room = max(0.0, avail * intraday_ratio - reserved - other_intraday)
        base_room = min(avail * side_cap_ratio, total_room, intraday_room, usable)
    else:
        base_room = min(avail * side_cap_ratio, total_room, usable)
    mult = max(0.10, min(1.0, float(market_multiplier if market_multiplier is not None else 1.0)))
    room = round(max(0.0, base_room * mult), 2)
    lot = max(1, int(b.get("lot_size", 100)))
    min_amt = max(0.0, float(b.get("min_order_amount", 2000)))
    max_pos = max(1, int(side.get("max_positions", 2)))
    max_concurrent = max(1, int(b.get("max_concurrent_positions", 2)))
    occ_count = max(0, int((occupied or {}).get("count") or 0))
    eff_global = max(0, max_concurrent - occ_count)
    if eff_global <= 0:
        max_pos = 0
    else:
        max_pos = min(max_pos, eff_global)
    single_cap_ratio = max(0.0, float(side.get("single_stock_cap", 0.25)))
    single_cap_amt = min(room, avail * single_cap_ratio) if avail > 0 else 0.0

    warnings: list[str] = []
    orders: list[dict] = []
    remaining = room
    selected: dict[str, dict] = {}

    if avail <= 0:
        warnings.append("账户实际可用资金为 0，无法匹配")
    elif usable <= 0:
        warnings.append("扣除保留资金/其他策略占用后无可用额度")
    elif room <= 0:
        warnings.append("策略额度为 0，无法匹配")
    elif not candidates:
        warnings.append("无可匹配候选")
    skipped_below_min = 0
    if max_pos <= 0 and eff_global <= 0:
        warnings.append(f"已达账户最大同时持仓数 {max_concurrent}，本次不再新增")
    if remaining > 0 and candidates and single_cap_amt > 0 and max_pos > 0:
        if remaining + 1e-9 < min_amt:
            warnings.append(f"剩余额度 {remaining:.2f} 元低于最低单笔 {min_amt:.0f} 元，不交易")
        else:
            # 首轮：集中建仓；每个名额金额必须 ≥ 最低单笔金额，买不起就跳过（不生成碎单）
            for cand in candidates:
                if len(selected) >= max_pos or remaining + 1e-9 < min_amt:
                    break
                price = float(cand.get("reference_price") or 0.0)
                lot_amt = price * lot
                if lot_amt <= 0:
                    continue
                max_lots = int(math.floor(min(single_cap_amt, remaining) / lot_amt + 1e-9))
                min_lots = max(1, int(math.ceil(min_amt / lot_amt - 1e-9)))
                if max_lots < min_lots:
                    skipped_below_min += 1
                    continue
                slots_left = max(1, max_pos - len(selected))
                # 只有剩余额度足以支撑每个名额至少 min_amt 时才均分，否则集中为单仓
                affordable_slots = max(1, min(
                    slots_left, int(math.floor(remaining / max(min_amt, 1e-9)))))
                target = min(single_cap_amt, remaining / affordable_slots)
                lots = int(math.floor(target / lot_amt + 1e-9))
                lots = max(min_lots, min(lots, max_lots))
                amount = lots * lot_amt
                if amount < min_amt - 1e-6 or amount > single_cap_amt + 1e-6 or amount > remaining + 1e-6:
                    skipped_below_min += 1
                    continue
                selected[cand["code"]] = {"cand": cand, "lots": lots, "price": price, "amount": amount}
                remaining -= amount

            # 残差加仓：只给已选中的大仓位补整手，不再新开低于最低单笔的小仓
            def _fill(state: dict, rem: float) -> float:
                guard = 0
                while rem > 1e-6 and guard < max(10, len(candidates) + max_pos + 10):
                    guard += 1
                    progressed = False
                    for code in sorted(state.keys(),
                                       key=lambda k: (-float(state[k]["cand"]["score"]), k)):
                        item = state[code]
                        price = item["price"]
                        lot_amt = price * lot
                        if lot_amt > rem + 1e-9:
                            continue
                        add_by_single = int(math.floor(
                            (single_cap_amt - item["amount"] + 1e-6) / lot_amt + 1e-9))
                        add_by_room = int(math.floor((rem + 1e-6) / lot_amt + 1e-9))
                        add = min(add_by_single, add_by_room)
                        if add > 0:
                            item["lots"] += add
                            item["amount"] += add * lot_amt
                            rem -= add * lot_amt
                            progressed = True
                            break
                    if not progressed:
                        break
                return rem

            remaining = _fill(selected, remaining)
            if skipped_below_min:
                warnings.append(
                    f"{skipped_below_min} 只候选因低于最低单笔 {min_amt:.0f} 元/整手约束未生成匹配")
            if remaining + 1e-9 < min_amt and remaining > 1e-6:
                warnings.append(f"剩余额度 {remaining:.2f} 元不足最低单笔 {min_amt:.0f} 元，留作现金")

    # 输出订单（按分数、代码排序；rank 重新编号）
    ordered = sorted(selected.values(),
                     key=lambda x: (-float(x["cand"]["score"]), x["cand"]["code"]))
    matched_amount = 0.0
    for idx, item in enumerate(ordered, 1):
        cand = item["cand"]
        price = item["price"]
        qty = int(item["lots"] * lot)
        amount = round(qty * price, 2)
        matched_amount += amount
        order = {k: v for k, v in cand.items() if k not in ("features", "price")}
        order.update({
            "account_id": acct.get("account_id"),
            "rank": idx,
            "reference_price": round(price, 3),
            "suggested_qty": qty,
            "suggested_amount": amount,
            "position_weight": round(amount / avail, 4) if avail > 0 else 0.0,
            "market_exposure_multiplier": round(mult, 2),
        })
        if amount < min_amt - 1e-6:
            order["below_min_order_amount"] = True
        orders.append(order)
    if any(o.get("below_min_order_amount") for o in orders):
        warnings.append("存在低于最低下单金额的匹配（整手/资金约束所致，已标注）")

    matched_amount = round(matched_amount, 2)
    return {
        "account_id": acct.get("account_id"),
        "name": acct.get("name") or acct.get("account_id"),
        "enabled": True,
        "available_cash": round(avail, 2),
        "reserved_cash": round(reserved, 2),
        "other_occupied_amount": round(other_total, 2),
        "usable_cash": round(usable, 2),
        "base_room_amount": round(base_room, 2),
        "market_multiplier": round(mult, 2),
        "strategy_cap_amount": round(room, 2),
        "matched_amount": matched_amount,
        "remaining_usable_cash": round(max(0.0, usable - matched_amount), 2),
        "position_weight": round(matched_amount / avail, 4) if avail > 0 else 0.0,
        "matched_count": len(orders),
        "orders": orders,
        "warnings": warnings,
    }


def match_candidates_to_accounts(candidates: list[dict], accounts: list[dict], rules: dict,
                                 strategy_id: str, *, market_multiplier: float = 1.0,
                                 occupied_by_account: dict[str, dict] | None = None) -> list[dict]:
    """纯匹配函数：账户独立使用相同候选/约束按实际可用资金匹配，返回每个账户的匹配结果。"""
    if strategy_id not in STRATEGY_IDS:
        raise ValueError(f"未知策略: {strategy_id}")
    occ = occupied_by_account or {}
    dedup: dict[str, dict] = {}
    for c in candidates or []:
        if not isinstance(c, dict):
            continue
        code = str(c.get("code") or "").strip()
        price = _num(c.get("reference_price", c.get("price")), None)
        if not code or price is None or price <= 0:
            continue
        score = float(_num(c.get("score"), 0.0) or 0.0)
        if code not in dedup or score > float(_num(dedup[code].get("score"), 0.0) or 0.0):
            item = dict(c)
            item["code"] = code
            item["reference_price"] = round(float(price), 4)
            item["score"] = score
            dedup[code] = item
    pool = sorted(dedup.values(), key=lambda c: (-float(_num(c.get("score"), 0.0) or 0.0), c["code"]))
    matches: list[dict] = []
    for acct in accounts or []:
        if not acct.get("enabled", True):
            continue
        matches.append(_match_account(pool, acct, rules, strategy_id,
                                      market_multiplier, occ.get(acct.get("account_id")) or {}))
    return matches


# ---------- 自动匹配：计划级持久化 ----------

def _paper_reserved_for_account(root: Path, trade_date: str) -> dict[str, dict]:
    """纸面账本预占：当前持仓 + 更早信号日尚未执行的 pending 委托。

    - 同交易日 pending 委托由本函数之外的 by_date 匹配状态占用，这里跳过以免重复计算；
    - 预占金额用于限制新匹配的可用现金/总仓与并发持仓数，防止跨日 pending 委托叠加超配。
    """
    p = Path(root) / "data" / "state" / "paper_account.json"
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    aid = str(data.get("account_id") or "main")
    total = 0.0
    intraday = 0.0
    count = 0
    positions = data.get("positions") or {}
    pos_rows = list(positions.values()) if isinstance(positions, dict) else list(positions or [])
    for pos in pos_rows:
        if not isinstance(pos, dict):
            continue
        qty = int(_num(pos.get("qty"), 0) or 0)
        if qty <= 0:
            continue
        cost = _num(pos.get("total_cost"), None)
        if cost is None:
            px = _num(pos.get("entry_price", pos.get("last_price")), 0.0) or 0.0
            cost = qty * px
        cost = max(0.0, float(cost))
        total += cost
        count += 1
        if str(pos.get("strategy_id") or "") in INTRADAY_STRATEGIES:
            intraday += cost
    orders = data.get("orders") or {}
    rows = list(orders.values()) if isinstance(orders, dict) else list(orders or [])
    for o in rows:
        if not isinstance(o, dict) or str(o.get("status") or "") != "pending":
            continue
        sig = str(o.get("signal_date") or "")
        if sig and sig >= str(trade_date):
            continue
        qty = int(_num(o.get("qty"), 0) or 0)
        px = _num(o.get("reference_price"), 0.0) or 0.0
        if qty <= 0 or px <= 0:
            continue
        amt = float(qty) * float(px)
        # 预留 0.2% 滑点 + 买入佣金（最低 5 元）缓冲，避免刚好差几元被拒
        amt = round(amt * 1.002 + 5.0, 2)
        total += amt
        count += 1
        if str(o.get("strategy_id") or "") in INTRADAY_STRATEGIES:
            intraday += amt
    if count <= 0:
        return {}
    return {aid: {"total": round(total, 2), "intraday": round(intraday, 2), "count": count}}


def _occupied_from_state(state: dict, trade_date: str, strategy_id: str) -> dict[str, dict]:
    out: dict[str, dict] = {}
    date_entries = ((state.get("by_date") or {}).get(trade_date) or {})
    for other_sid, per_acct in date_entries.items():
        if other_sid == strategy_id or not isinstance(per_acct, dict):
            continue
        for aid, info in per_acct.items():
            amount = float((info or {}).get("matched_amount") or 0.0)
            if amount <= 0:
                continue
            slot = out.setdefault(aid, {"total": 0.0, "intraday": 0.0, "count": 0})
            slot["total"] += amount
            slot["count"] = int(slot.get("count") or 0) + int((info or {}).get("matched_count") or 0)
            if other_sid in INTRADAY_STRATEGIES:
                slot["intraday"] += amount
    return out


def auto_match_plan(plan: dict, *, rules: dict, base_dir: Path | None = None,
                    accounts_path: str | Path | None = None,
                    state_path: str | Path | None = None,
                    signal_pool: list[dict] | None = None,
                    candidate_pool_override: list[dict] | None = None,
                    trigger: str = "runner_auto_match") -> dict:
    """自动为单个策略产物执行账户级匹配，并原子更新匹配状态（幂等、防超配）。"""
    strategy_id = plan.get("strategy_id")
    trade_date = str(plan.get("trade_date") or "")
    if strategy_id not in STRATEGY_IDS:
        raise ValueError(f"未知策略: {strategy_id}")
    root = Path(base_dir) if base_dir else BASE_DIR
    acct_path = Path(accounts_path) if accounts_path else (root / "config" / "accounts.json")
    st_path = _state_path(root, state_path)
    lock_path = st_path.with_suffix(st_path.suffix + ".lock")
    accounts = load_accounts(acct_path, rules=rules)
    fingerprint = accounts_fingerprint(accounts)

    with _file_lock(lock_path):
        state = _load_state(st_path)
        date_entries = state.setdefault("by_date", {}).setdefault(trade_date, {})
        occupied = _occupied_from_state(state, trade_date, strategy_id)
        # 将纸面账本的既有持仓与更早信号日 pending 委托纳入预占，防止跨日委托叠加超配
        for _aid, _slot in _paper_reserved_for_account(root, trade_date).items():
            _dest = occupied.setdefault(_aid, {"total": 0.0, "intraday": 0.0, "count": 0})
            _dest["total"] = round(float(_dest.get("total") or 0.0) + float(_slot.get("total") or 0.0), 2)
            _dest["intraday"] = round(float(_dest.get("intraday") or 0.0) + float(_slot.get("intraday") or 0.0), 2)
            _dest["count"] = int(_dest.get("count") or 0) + int(_slot.get("count") or 0)
        if plan.get("status") != "ok":
            matches = [_empty_match(a, f"策略状态为 {plan.get('status')}，未生成新匹配") for a in accounts
                       if a.get("enabled", True)]
            date_entries.pop(strategy_id, None)
        else:
            if candidate_pool_override is not None:
                pool = [x for x in (_compact_candidate(c) for c in candidate_pool_override) if x]
                pool.sort(key=lambda c: (-float(c["score"]), c["code"]))
            else:
                pool = build_candidate_pool(plan, signal_pool)
            regime = plan.get("market_regime") or {}
            adapt = (regime.get("adaptation") or {}).get(strategy_id) or {}
            # 旧产物无 adaptation 时按当前规则的市场阶段系数兜底，避免沿用历史 0.60 旧系数
            phase = str(regime.get("phase") or regime.get("label") or "")
            rule_mult = (((rules.get("market_regime") or {}).get("strategy_exposure_multiplier") or {})
                         .get(phase) or {}).get(strategy_id)
            if "exposure_multiplier" in adapt:
                mult = adapt.get("exposure_multiplier")
            elif rule_mult is not None:
                mult = rule_mult
            else:
                mult = regime.get("exposure_multiplier", 1.0)
            matches = match_candidates_to_accounts(
                pool, accounts, rules, strategy_id, market_multiplier=mult,
                occupied_by_account=occupied)
            date_entries[strategy_id] = {
                m["account_id"]: {"matched_amount": m["matched_amount"], "matched_at": iso_now(),
                                  "matched_count": m["matched_count"]}
                for m in matches if m["matched_amount"] > 0
            }
            if not date_entries[strategy_id]:
                date_entries.pop(strategy_id, None)
            state.setdefault("candidate_pools", {}).setdefault(trade_date, {})[strategy_id] = [
                {k: v for k, v in c.items() if k in (
                    "code", "name", "score", "reference_price", "reasons", "risk_flags",
                    "entry_window", "stop_loss_pct", "take_profit_pct", "max_hold_days")}
                for c in pool
            ]
        if not date_entries:
            state["by_date"].pop(trade_date, None)
        state["accounts_fingerprint"] = fingerprint
        state["updated_at"] = iso_now()
        _prune_state(state)
        atomic_write_json(st_path, state)

    # 防超配校验
    over = False
    for m in matches:
        if m["matched_amount"] > m["usable_cash"] + 0.01 or \
           m["matched_amount"] > m["strategy_cap_amount"] + 0.01:
            over = True
    total_matched = round(sum(m["matched_amount"] for m in matches), 2)
    summary = {
        "auto": True,
        "trigger": trigger,
        "matched_at": iso_now(),
        "strategy_id": strategy_id,
        "trade_date": trade_date,
        "accounts_file": str(acct_path),
        "accounts_fingerprint": fingerprint,
        "accounts_considered": len(matches),
        "accounts_matched": sum(1 for m in matches if m["matched_amount"] > 0),
        "total_matched_amount": total_matched,
        "over_match": over,
        "no_overmatch_verified": not over,
        "idempotent": True,
        "state_path": str(st_path),
        "algorithm": "score_priority_first_pass_plus_residual_fill",
        "constraints": "actual_available_cash + total_cap + strategy_cap + intraday_cap + single_stock_cap + lot_size + max_positions",
        "note": "按账户实际可用资金自动匹配，仅生成模拟额度建议，不连接券商、不自动下单。",
    }
    if over:
        summary["warning"] = "检测到超配风险，请检查账户占用/规则配置"
    return {"matching": summary, "account_matches": matches}


def ensure_auto_match(rules: dict | None = None, base_dir: Path | None = None,
                      accounts_path: str | Path | None = None,
                      state_path: str | Path | None = None,
                      force: bool = False) -> dict:
    """自动检测账户资金变化/最新产物缺失匹配，并无需人工干预重匹配最新策略计划。"""
    if rules is None:
        from src.strategy.features import load_rules
        rules = load_rules()
    root = Path(base_dir) if base_dir else BASE_DIR
    acct_path = Path(accounts_path) if accounts_path else (root / "config" / "accounts.json")
    st_path = _state_path(root, state_path)
    accounts = load_accounts(acct_path, rules=rules)
    fingerprint = accounts_fingerprint(accounts)
    state = _load_state(st_path)
    rematched: dict[str, dict] = {}
    for sid in STRATEGY_IDS:
        plan = load_latest_plan(sid, root)
        if not isinstance(plan, dict):
            continue
        cur_fp = (plan.get("matching") or {}).get("accounts_fingerprint")
        need = force or cur_fp != fingerprint or not plan.get("account_matches")
        if not need:
            continue
        td = str(plan.get("trade_date") or "")
        pool = (((state.get("candidate_pools") or {}).get(td) or {}).get(sid))
        res = auto_match_plan(
            plan, rules=rules, base_dir=root, accounts_path=acct_path, state_path=st_path,
            candidate_pool_override=pool if pool else None,
            trigger="daemon_accounts_changed" if cur_fp and cur_fp != fingerprint else "auto_missing_match")
        plan["matching"] = res["matching"]
        plan["account_matches"] = res["account_matches"]
        save_plan(plan, base_dir=root, write_history=True)
        rematched[sid] = {
            "matched_amount": res["matching"]["total_matched_amount"],
            "accounts_matched": res["matching"]["accounts_matched"],
            "trigger": res["matching"]["trigger"],
        }
    return {
        "checked_at": iso_now(),
        "accounts_fingerprint": fingerprint,
        "accounts_count": len([a for a in accounts if a.get("enabled", True)]),
        "rematched": rematched,
        "changed": bool(rematched),
    }


def accounts_api_payload(base_dir: Path | None = None, accounts_path: str | Path | None = None,
                         state_path: str | Path | None = None) -> dict:
    """前端/API 只读展示：当前账户实际可用资金 + 自动匹配状态摘要。"""
    root = Path(base_dir) if base_dir else BASE_DIR
    acct_path = Path(accounts_path) if accounts_path else (root / "config" / "accounts.json")
    st_path = _state_path(root, state_path)
    accounts = load_accounts(acct_path)
    st = _load_state(st_path)
    return {
        "schema_version": "1.0",
        "auto_match": True,
        "accounts": [a for a in accounts if a.get("enabled", True)],
        "accounts_fingerprint": accounts_fingerprint(accounts),
        "updated_at": st.get("updated_at"),
        "by_date": st.get("by_date") or {},
        "source": str(acct_path),
        "note": "账户可用资金来自本地配置；资金变化后调度器自动检测并重匹配，仅生成模拟建议，不下单。",
    }
