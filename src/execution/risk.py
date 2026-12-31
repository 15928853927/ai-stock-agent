"""交易前风控骨架：账户/策略/单票限额、T+1、涨跌停、整手/价格档位、行情新鲜度、熔断。"""
from __future__ import annotations

from datetime import datetime

from src.data import market_rules
from src.execution.fees import FeeSchedule
from src.execution.models import (
    AccountSnapshot, OrderIntent, PositionSnapshot, Quote, RiskCheck, RiskDecision,
)
from src.execution.session import in_windows, is_sell_session, is_weekday

DEFAULT_EXECUTION_CFG = {
    "enabled": True,
    "account_id": "main",
    "min_order_amount": 2000.0,
    "max_single_order_amount": 10000.0,
    "max_single_position_pct": 0.35,
    "max_total_exposure_pct": 0.80,
    "max_strategy_pct": {"auction_momentum": 0.40, "tail_1430": 0.30, "swing_selector": 0.30},
    "lot_size": 100,
    "price_tick": 0.01,
    "max_price_deviation_pct": 0.03,
    "max_quote_age_seconds": 10.0,
    "max_daily_loss_pct": 0.03,
    "max_drawdown_pct": 0.10,
    "allow_st": False,
    "forbidden_boards": ["bse"],
    "allowed_windows": {
        "auction_momentum": ["09:30-09:32"],
        "tail_1430": ["14:35-14:50"],
        "swing_selector": ["09:30-10:00"],
    },
    "enforce_session": True,
    "block_buy_on_loss_breach": True,
}


class PreTradeRiskEngine:
    def __init__(self, rules: dict | None = None, cfg: dict | None = None):
        rules = rules or {}
        merged = dict(DEFAULT_EXECUTION_CFG)
        merged.update(rules.get("execution") or {})
        if cfg:
            merged.update(cfg)
        # 若 rules 中策略资金上限存在，用其作为策略上限兜底
        budget = rules.get("strategy_budget") or {}
        if isinstance(budget.get("strategy_max_weights"), dict):
            for k, v in budget["strategy_max_weights"].items():
                merged.setdefault("max_strategy_pct", {})
                merged["max_strategy_pct"].setdefault(k, v)
        self.cfg = merged
        self.fees = FeeSchedule.from_rules(rules if rules.get("paper_trading") else
                                          {"paper_trading": {**self.cfg}})
        self._halted = False
        self.halt_reason = ""

    def halt(self, reason: str = "manual_kill_switch") -> None:
        self._halted = True
        self.halt_reason = reason

    def resume(self) -> None:
        self._halted = False
        self.halt_reason = ""

    @property
    def halted(self) -> bool:
        return self._halted

    def validate(self, intent: OrderIntent, *, account: AccountSnapshot,
                 positions: dict[str, PositionSnapshot] | list[PositionSnapshot],
                 quote: Quote | None, now: datetime | None = None) -> RiskDecision:
        checks: list[RiskCheck] = []
        now = now or datetime.now()
        positions_dict: dict[str, PositionSnapshot] = {}
        if isinstance(positions, dict):
            positions_dict = dict(positions)
        else:
            for p in positions or []:
                positions_dict[p.code] = p
        cfg = self.cfg

        def add(name: str, ok: bool, detail: str = "", code: str = "", value=None):
            checks.append(RiskCheck(name=name, passed=bool(ok), detail=detail,
                                    code=("" if ok else code), value=value))

        # 基础字段
        add("enabled", bool(cfg.get("enabled", True)), "execution enabled", "execution_disabled")
        add("kill_switch", not self._halted, self.halt_reason, "kill_switch_active")
        add("side", intent.side in ("buy", "sell"), f"side={intent.side}", "invalid_side")
        add("qty_positive", int(intent.qty) > 0, f"qty={intent.qty}", "invalid_qty")
        add("price_positive", float(intent.price) > 0, f"price={intent.price}", "invalid_price")

        lot = int(cfg.get("lot_size", 100))
        if intent.side == "buy":
            add("lot_size", int(intent.qty) % lot == 0 and int(intent.qty) >= lot,
                f"qty={intent.qty}, lot={lot}", "invalid_lot_size")
        tick = float(cfg.get("price_tick", 0.01))
        if tick > 0:
            ratio = float(intent.price) / tick
            add("price_tick", abs(ratio - round(ratio)) < 1e-6,
                f"price={intent.price}, tick={tick}", "invalid_price_tick")

        # 行情
        add("quote_available", quote is not None, "quote exists", "quote_missing")
        if quote is not None:
            add("not_suspended", not quote.is_suspended, "停牌/无行情", "instrument_suspended")
            add("quote_fresh", float(quote.age_seconds or 0) <= float(cfg.get("max_quote_age_seconds", 10)),
                f"age={quote.age_seconds}s limit={cfg.get('max_quote_age_seconds')}s",
                "quote_stale")
            if quote.last_price > 0:
                dev = abs(float(intent.price) / float(quote.last_price) - 1.0)
                add("price_deviation", dev <= float(cfg.get("max_price_deviation_pct", 0.03)),
                    f"deviation={dev:.2%}", "price_deviation_exceeded", round(dev, 6))
            # 涨跌停
            prev = quote.prev_close or quote.last_price
            lim_pct = None
            try:
                lim_pct = market_rules.price_limit_pct(intent.code, is_st=bool(quote.is_st))
            except Exception:
                lim_pct = None
            lim_pct = float(lim_pct or 0.10)
            lu = quote.limit_up if quote.limit_up is not None else round(prev * (1 + lim_pct), 2)
            ld = quote.limit_down if quote.limit_down is not None else round(prev * (1 - lim_pct), 2)
            if intent.side == "buy":
                add("not_limit_up_unfillable", not quote.is_limit_up, "涨停板不追买", "limit_up_unfillable")
                add("within_price_limit", float(intent.price) <= lu + 1e-6,
                    f"price={intent.price} limit_up={lu}", "above_limit_up")
            else:
                add("within_price_limit", float(intent.price) >= ld - 1e-6,
                    f"price={intent.price} limit_down={ld}", "below_limit_down")

        # 标的范围
        try:
            board = market_rules.board_of(intent.code)
        except Exception:
            board = "unknown"
        add("board_allowed", board not in set(cfg.get("forbidden_boards") or []),
            f"board={board}", "board_forbidden")
        add("st_not_allowed", bool(cfg.get("allow_st", False)) or not (quote and quote.is_st),
            "ST 标的", "st_forbidden")

        # 交易时段
        if cfg.get("enforce_session", True):
            add("weekday", is_weekday(now), now.strftime("%a"), "market_closed")
            if intent.side == "buy":
                wins = (cfg.get("allowed_windows") or {}).get(intent.strategy_id)
                ok = in_windows(now, wins) if wins else is_sell_session(now)
                add("buy_window", ok, f"now={now.strftime('%H:%M')} windows={wins}",
                    "outside_buy_window")
            else:
                add("sell_session", is_sell_session(now), now.strftime("%H:%M"),
                    "outside_sell_session")

        # 金额与现金
        amount = round(float(intent.price) * max(0, int(intent.qty)), 2)
        fees = self.fees.buy_fees(amount) if intent.side == "buy" else self.fees.sell_fees(amount)
        if intent.side == "buy":
            add("min_order_amount", amount >= float(cfg.get("min_order_amount", 2000.0)),
                f"amount={amount} min={cfg.get('min_order_amount')}", "order_amount_too_small", amount)
            add("max_single_order_amount", amount <= float(cfg.get("max_single_order_amount", 10000.0)),
                f"amount={amount} max={cfg.get('max_single_order_amount')}",
                "order_amount_too_large", amount)
            need_cash = round(amount + fees["total"], 2)
            add("cash_sufficient", account.usable_cash + 1e-6 >= need_cash,
                f"need={need_cash} cash={account.usable_cash:.2f}", "insufficient_cash", need_cash)
        else:
            pos = positions_dict.get(intent.code)
            add("position_exists", pos is not None and pos.qty >= int(intent.qty),
                f"qty={intent.qty}", "position_insufficient")
            if pos is not None:
                add("t1_sellable", pos.sellable_qty >= int(intent.qty),
                    f"sellable={pos.sellable_qty} qty={intent.qty}", "t1_not_sellable")

        # 组合敞口（买入增加敞口，卖出只检查可卖与下限，不检查上限）
        equity = max(1e-6, float(account.equity))
        pos_value = sum(p.market_value for p in positions_dict.values())
        if intent.side == "buy":
            post_total = pos_value + amount
            add("total_exposure", post_total / equity <= float(cfg.get("max_total_exposure_pct", 0.80)),
                f"post={post_total / equity:.2%} limit={cfg.get('max_total_exposure_pct')}",
                "total_exposure_exceeded", round(post_total / equity, 6))
            cur = positions_dict.get(intent.code)
            cur_mv = cur.market_value if cur else 0.0
            post_single = cur_mv + amount
            add("single_position", post_single / equity <= float(cfg.get("max_single_position_pct", 0.35)),
                f"post={post_single / equity:.2%} limit={cfg.get('max_single_position_pct')}",
                "single_position_exceeded", round(post_single / equity, 6))
            strat_existing = sum(p.market_value for p in positions_dict.values()
                                 if p.strategy_id == intent.strategy_id)
            smax = float((cfg.get("max_strategy_pct") or {}).get(intent.strategy_id, 1.0))
            add("strategy_exposure", (strat_existing + amount) / equity <= smax + 1e-9,
                f"post={(strat_existing + amount) / equity:.2%} limit={smax:.2%}",
                "strategy_exposure_exceeded", round((strat_existing + amount) / equity, 6))

        # 账户级熔断：日亏损/回撤只禁止加仓，允许卖出降风险
        breach = (float(account.day_pnl_pct or 0) <= -float(cfg.get("max_daily_loss_pct", 0.03))
                  or float(account.drawdown_pct or 0) >= float(cfg.get("max_drawdown_pct", 0.10)))
        if intent.side == "buy" and cfg.get("block_buy_on_loss_breach", True):
            add("account_loss_breaker", not breach,
                f"day_pnl={account.day_pnl_pct:.2%}, drawdown={account.drawdown_pct:.2%}",
                "daily_loss_or_drawdown_breaker")

        reasons = [f"{c.name}: {c.detail or c.code}" for c in checks if not c.passed]
        return RiskDecision(allowed=all(c.passed for c in checks), reasons=reasons, checks=checks)
