"""
execution_skeleton_demo.py — 执行层/风控骨架离线演示

用法:
  python scripts/execution_skeleton_demo.py --mode sample
  python scripts/execution_skeleton_demo.py --mode plans --now 2026-12-29T14:40:00

仅使用模拟适配器（SimBrokerAdapter），不下真实单、不改纸面账本。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.execution.engine import ExecutionEngine  # noqa: E402
from src.execution.fees import FeeSchedule  # noqa: E402
from src.execution.models import OrderIntent, Quote  # noqa: E402
from src.execution.risk import PreTradeRiskEngine  # noqa: E402
from src.execution.sim_broker import SimBrokerAdapter  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["sample", "plans"], default="sample")
    ap.add_argument("--now", default="2026-12-29T09:45:00")
    ap.add_argument("--cash", type=float, default=10000.0)
    args = ap.parse_args()
    rules = json.loads((BASE_DIR / "config" / "rules.json").read_text(encoding="utf-8"))
    now = datetime.fromisoformat(args.now).replace(tzinfo=None)
    broker = SimBrokerAdapter(initial_cash=args.cash, fees=FeeSchedule.from_rules(rules))
    broker.trade_date = now.date().isoformat()
    broker.connect()
    risk = PreTradeRiskEngine(rules)
    eng = ExecutionEngine(broker, risk, clock=lambda: now)

    if args.mode == "sample":
        broker.set_quote(Quote(code="sh600000", last_price=10.0, prev_close=9.8, age_seconds=1))
        intents = [
            OrderIntent(strategy_id="swing_selector", code="sh600000", name="样本股",
                        side="buy", qty=300, price=10.0, client_order_id="demo:swing:600000:buy"),
            OrderIntent(strategy_id="tail_1430", code="sh600000", name="样本股",
                        side="buy", qty=100, price=10.0, client_order_id="demo:tail:small"),
        ]
    else:
        intents = []
        acct_orders = []
        for f in sorted((BASE_DIR / "data" / "output" / "strategy").glob("*_latest.json")):
            p = json.loads(f.read_text(encoding="utf-8"))
            if p.get("status") != "ok":
                continue
            sid = p.get("strategy_id")
            td = p.get("trade_date")
            matches = p.get("account_matches") or []
            orders = next((m.get("orders") for m in matches if m.get("account_id") == "main"), None)
            if orders is None:
                orders = p.get("candidates") or []
            for o in orders:
                code = o.get("code")
                px = float(o.get("reference_price") or 0)
                if not code or px <= 0:
                    continue
                broker.set_quote(Quote(code=code, last_price=px, prev_close=px,
                                       age_seconds=1))
                intents.append(OrderIntent(
                    strategy_id=sid, code=code, name=o.get("name") or "",
                    side="buy", qty=int(o.get("suggested_qty") or 0), price=round(px, 2),
                    client_order_id=f"{sid}:{td}:{code}:buy", signal_date=td,
                    proxy_mode=bool(p.get("proxy_mode")),
                ))

    results = eng.submit_batch(intents)
    out = {
        "mode": args.mode, "now": now.isoformat(timespec="seconds"),
        "adapter": broker.name, "paper_only": True,
        "account_before": {"cash": args.cash, "equity": args.cash},
        "results": [
            {"allowed": r["allowed"], "status": r["status"],
             "client_order_id": r.get("client_order_id"),
             "reasons": r.get("reasons") or [],
             "order": r.get("order")}
            for r in results
        ],
        "account_after": eng.account_snapshot(),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
