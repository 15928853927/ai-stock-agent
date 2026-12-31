"""
budget.py — 1 万元账户级策略资金预算/仓位分配

约束:
  - 两个盘中策略共享 intraday_max_weight，不允许各自独立满仓造成重复超配
  - 100 股整数手、单笔金额下限（覆盖最低 5 元佣金）、单票上限
  - 只输出建议数量，不连接任何真实券商下单接口
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from src.strategy.schema import STRATEGY_IDS


@dataclass
class Allocation:
    candidate: dict
    qty: int
    amount: float
    weight: float


def _lot_size(cfg: dict) -> int:
    return max(1, int(cfg.get("lot_size", 100)))


def compute_budget(rules: dict, strategy_id: str, num_candidates: int,
                   occupied_weight: dict[str, float] | None = None) -> dict:
    """返回该策略本次可用权重/单票上限/最大只数等。"""
    if strategy_id not in STRATEGY_IDS:
        raise ValueError(f"未知策略: {strategy_id}")
    budget = rules.get("strategy_budget") or {}
    side = budget.get(strategy_id) or {}
    account = float(budget.get("account_size", 10000))
    intraday_cap = float(budget.get("intraday_max_weight", 0.70))
    total_cap = float(budget.get("total_weight_cap", max(intraday_cap, 0.80)))
    occupied = sum(float(v) for v in (occupied_weight or {}).values() if v and v > 0)
    other_occupied = occupied
    if occupied_weight and strategy_id in occupied_weight:
        other_occupied -= float(occupied_weight.get(strategy_id) or 0.0)
    other_occupied = max(0.0, other_occupied)
    total_room = max(0.0, total_cap - other_occupied)
    if strategy_id in ("auction_momentum", "tail_1430"):
        other_intraday = sum(
            float(v or 0.0) for k, v in (occupied_weight or {}).items()
            if k in ("auction_momentum", "tail_1430") and k != strategy_id)
        intraday_room = max(0.0, intraday_cap - max(0.0, other_intraday))
        total_room = min(total_room, intraday_room)
    side_cap = float(side.get("max_weight", 0.30))
    strategy_room = min(side_cap, total_room)
    max_positions = max(1, int(side.get("max_positions", 2)))
    slots = max(1, min(int(num_candidates or 0) or 1, max_positions))
    per_slot_weight = strategy_room / slots if slots else 0.0
    single_cap = float(side.get("single_stock_cap", 0.25))
    return {
        "strategy_id": strategy_id,
        "account_size": account,
        "intraday_max_weight": intraday_cap,
        "total_weight_cap": total_cap,
        "strategy_cap": side_cap,
        "strategy_room": round(strategy_room, 6),
        "other_occupied_weight": round(max(0.0, other_occupied), 6),
        "single_stock_cap": single_cap,
        "max_positions": max_positions,
        "per_slot_weight": round(per_slot_weight, 6),
        "lot_size": _lot_size(budget),
        "min_order_amount": float(budget.get("min_order_amount", 2000)),
        "slippage_bps": float(budget.get("slippage_bps", 30)),
        "round_trip_cost": float(budget.get("round_trip_cost", 0.004)),
    }


def allocate_positions(candidates: list[dict], rules: dict, strategy_id: str,
                       occupied_weight: dict[str, float] | None = None,
                       price_key: str = "reference_price",
                       market_multiplier: float = 1.0) -> tuple[list[dict], dict]:
    """按分数降序为候选分配 100 股整数手仓位，返回 (已附加仓位的候选, 预算信息)。

    market_multiplier: 市场评价给出的建议仓位系数（risk_off < 1 时降仓，但不否决候选：
    必要时允许低于最低下单金额的 1 手仓位，仅作减仓提示，不清空名单）。
    """
    budget = compute_budget(rules, strategy_id, len(candidates), occupied_weight)
    account = budget["account_size"]
    lot = budget["lot_size"]
    min_amt = budget["min_order_amount"]
    base_room = budget["strategy_room"]
    mult = max(0.10, min(1.0, float(market_multiplier if market_multiplier is not None else 1.0)))
    reduced = mult < 1.0 - 1e-9
    remaining_w = base_room * mult
    budget["base_strategy_room"] = round(base_room, 6)
    budget["market_multiplier"] = round(mult, 4)
    budget["effective_room"] = round(remaining_w, 6)
    budget["veto"] = False
    max_pos = budget["max_positions"]
    single_cap = budget["single_stock_cap"]
    allocated: list[dict] = []
    used_weight = 0.0
    if not candidates:
        budget["allocated_weight"] = 0.0
        budget["remaining_weight"] = round(remaining_w, 6)
        return [], budget

    slots_left = min(max_pos, len(candidates))
    for cand in candidates:
        if len(allocated) >= max_pos or remaining_w <= 1e-9:
            break
        try:
            price = float(cand.get(price_key) or 0)
        except (TypeError, ValueError):
            price = 0.0
        if price <= 0:
            continue
        below_min = False
        # 动态平均剩余名额，避免第一只吃掉过多预算
        target_w = min(single_cap, remaining_w / max(1, slots_left))
        target_amt = target_w * account
        lots = int(math.floor(target_amt / (price * lot)))
        qty = lots * lot
        amount = qty * price
        if qty <= 0 or amount < min_amt:
            cap_amt = min(single_cap * account, remaining_w * account)
            min_lots = int(math.ceil(min_amt / (price * lot)))
            min_amount = min_lots * lot * price if min_lots > 0 else float("inf")
            if min_lots > 0 and min_amount <= cap_amt + 1e-6:
                lots = min_lots
                qty = lots * lot
                amount = qty * price
            elif reduced:
                # 市场降仓导致预算变小：保留可选候选，退化为 1 手（仅作减仓提示），不清空名单；
                # 仅当 1 手金额超过该策略单票上限时才放弃（不突破单票硬约束）
                if qty <= 0:
                    lots = 1
                    qty = lots * lot
                    amount = qty * price
                    if amount > single_cap * account + 1e-6:
                        slots_left = max(1, slots_left - 1)
                        continue
                below_min = True
            else:
                slots_left = max(1, slots_left - 1)
                continue
        weight = amount / account
        if weight > single_cap + 1e-6 or (weight > remaining_w + 1e-6 and not reduced):
            max_amt = min(single_cap, remaining_w) * account
            lots = int(math.floor(max_amt / (price * lot)))
            qty = lots * lot
            amount = qty * price
            if qty <= 0 and reduced:
                lots = 1
                qty = lots * lot
                amount = qty * price
                if amount > single_cap * account + 1e-6:
                    slots_left = max(1, slots_left - 1)
                    continue
            if qty <= 0 or (amount < min_amt and not reduced):
                slots_left = max(1, slots_left - 1)
                continue
            if amount < min_amt:
                below_min = True
            weight = amount / account
        item = dict(cand)
        item["reference_price"] = round(price, 3)
        item["suggested_qty"] = int(qty)
        item["suggested_amount"] = round(amount, 2)
        item["position_weight"] = round(weight, 4)
        item["market_exposure_multiplier"] = round(mult, 2)
        if below_min:
            item["below_min_order_amount"] = True
        allocated.append(item)
        used_weight += weight
        remaining_w -= weight
        slots_left = max(1, slots_left - 1)

    for i, item in enumerate(allocated, 1):
        item["rank"] = i
    budget["allocated_weight"] = round(used_weight, 4)
    budget["remaining_weight"] = round(max(0.0, remaining_w), 6)
    budget["allocated_amount"] = round(sum(x["suggested_amount"] for x in allocated), 2)
    return allocated, budget


def occupied_from_latest_plans(rules: dict, trade_date: str, loaders: dict,
                               exclude_strategy: str | None = None) -> dict[str, float]:
    """从两策略最新产物估计已占用权重，用于跨策略预算约束。"""
    occ: dict[str, float] = {}
    for sid in STRATEGY_IDS:
        if exclude_strategy and sid == exclude_strategy:
            continue
        plan = loaders.get(sid)
        if not isinstance(plan, dict):
            continue
        if trade_date and plan.get("trade_date") != trade_date:
            continue
        if plan.get("status") not in ("ok", "degraded"):
            continue
        w = sum(float(c.get("position_weight") or 0) for c in (plan.get("candidates") or []))
        if w > 0:
            occ[sid] = round(w, 4)
    return occ
