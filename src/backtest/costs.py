"""
costs.py — A股交易成本模型 (回测/组合模拟共用)

从 config/trading_cost.json 读取参数, 支持按成交日选择历史印花税档位。
成本项:
  佣金   = max(成交额 * commission_rate, commission_min)   (买卖双边)
  过户费 = 成交额 * transfer_fee_rate                      (买卖双边)
  印花税 = 成交额 * stamp_duty_rate_sell                   (仅卖出)
  滑点   = 成交额 * slippage_bps / 10000                   (买卖双边, 方向不利)
"""
from __future__ import annotations

import json
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]
COST_CONFIG = BASE_DIR / "config" / "trading_cost.json"

_DEFAULT = {
    "commission_rate": 0.00025,
    "commission_min": 5.0,
    "stamp_duty_rate_sell": 0.0005,
    "transfer_fee_rate": 0.00001,
    "slippage_bps": 5.0,
    "regimes": [],
}


def load_cost_config(path: str | Path | None = None) -> dict:
    p = Path(path) if path else COST_CONFIG
    cfg = dict(_DEFAULT)
    if p.exists():
        with open(p, "r", encoding="utf-8") as f:
            cfg.update(json.load(f))
    return cfg


def stamp_duty_rate(cfg: dict, trade_date: str | None = None) -> float:
    """按成交日取适用的卖出印花税率; 未给日期取默认值。"""
    if not trade_date:
        return float(cfg["stamp_duty_rate_sell"])
    regimes = sorted(cfg.get("regimes") or [],
                     key=lambda r: str(r.get("effective_from", "")))
    rate = float(cfg["stamp_duty_rate_sell"])
    for r in regimes:
        if str(r.get("effective_from", "")) <= trade_date and "stamp_duty_rate_sell" in r:
            rate = float(r["stamp_duty_rate_sell"])
    return rate


def trade_cost(amount: float, side: str, cfg: dict | None = None,
               trade_date: str | None = None) -> dict:
    """单边成交成本明细。side: 'buy' | 'sell'。amount 为不含费用的成交额。"""
    if side not in ("buy", "sell"):
        raise ValueError("side 仅支持 buy / sell")
    if amount <= 0:
        return {"amount": 0.0, "commission": 0.0, "transfer_fee": 0.0,
                "stamp_duty": 0.0, "slippage": 0.0, "total": 0.0, "total_rate": 0.0}
    cfg = cfg or load_cost_config()
    commission = max(amount * float(cfg["commission_rate"]), float(cfg["commission_min"]))
    transfer_fee = amount * float(cfg["transfer_fee_rate"])
    stamp = amount * stamp_duty_rate(cfg, trade_date) if side == "sell" else 0.0
    slippage = amount * float(cfg["slippage_bps"]) / 10000.0
    total = commission + transfer_fee + stamp + slippage
    return {
        "amount": round(amount, 2),
        "commission": round(commission, 2),
        "transfer_fee": round(transfer_fee, 2),
        "stamp_duty": round(stamp, 2),
        "slippage": round(slippage, 2),
        "total": round(total, 2),
        "total_rate": round(total / amount, 6),
    }


def buy_cost(amount: float, cfg: dict | None = None, trade_date: str | None = None) -> dict:
    return trade_cost(amount, "buy", cfg, trade_date)


def sell_cost(amount: float, cfg: dict | None = None, trade_date: str | None = None) -> dict:
    return trade_cost(amount, "sell", cfg, trade_date)


def round_trip_cost(amount: float, cfg: dict | None = None,
                    trade_date: str | None = None) -> dict:
    """同一成交额买卖一轮的总成本。"""
    b = buy_cost(amount, cfg, trade_date)
    s = sell_cost(amount, cfg, trade_date)
    total = b["total"] + s["total"]
    return {"buy": b, "sell": s, "total": round(total, 2),
            "total_rate": round(total / amount, 6) if amount > 0 else 0.0}


def max_affordable(price: float, cash: float, cfg: dict | None = None,
                   trade_date: str | None = None) -> int:
    """给定价格与现金, 返回可买入的最大股数 (按 100 股整手, 含买入费用)。"""
    if price <= 0 or cash <= 0:
        return 0
    cfg = cfg or load_cost_config()
    lot = int(cfg.get("lot_size", 100))
    # 用不含最低佣金的费率快速估算再向下修正
    rate = float(cfg["commission_rate"]) + float(cfg["transfer_fee_rate"]) + \
        float(cfg["slippage_bps"]) / 10000.0
    approx = int(cash / (price * (1 + rate)) // lot) * lot
    while approx > 0:
        amt = approx * price
        if amt + buy_cost(amt, cfg, trade_date)["total"] <= cash:
            return approx
        approx -= lot
    return 0
