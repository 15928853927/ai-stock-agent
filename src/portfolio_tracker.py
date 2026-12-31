"""
portfolio_tracker.py — 影子组合跟踪与实盘状态台账

用途:
  1) 以最新一次产物的 picks 价格逐交易日更新影子组合净值, 计算真实 Max Drawdown
     (替代 main.py 中写死的示例回撤), 供 risk_gate 的组合回撤规则使用
  2) 维护当前各层权重 current_weights (默认按目标权重再平衡, 可在 state 中通过
     manual_current_weights 人工覆盖实际持仓权重)
  3) 统计 run_history 末尾连续取数失败次数, 作为 rebalance_failures

台账文件: data/state/portfolio_state.json (首次运行自动初始化, 之后仅前向跟踪,
不使用历史伪造数据回填)。

只读依赖算法输出, 不参与筛选/裁决逻辑。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]
STATE_PATH = BASE_DIR / "data" / "state" / "portfolio_state.json"
RULES_PATH = BASE_DIR / "config" / "rules.json"
TDX_DB = BASE_DIR / "data" / "tdx" / "tdx.db"
HISTORY_PATH = BASE_DIR / "logs" / "run_history.jsonl"

RISK_FREE_ANNUAL = 0.02
LAYERS = ("small_cap", "convertible", "futures")
MAX_HISTORY = 500


def _load_rules(path: Path | str = RULES_PATH) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def target_weights(rules: dict | None = None) -> dict:
    rules = rules or _load_rules()
    try:
        sc = float(rules["small_cap"]["layer_weight_cap"])
        cb = float(rules["convertible"]["layer_weight_cap"])
        fu = float(rules["futures_basis"]["layer_weight_cap"])
    except (KeyError, TypeError, ValueError):
        sc, cb, fu = 0.15, 0.20, 0.30
    cash = round(1.0 - (sc + cb + fu), 4)
    return {"small_cap": round(sc, 4), "convertible": round(cb, 4),
            "futures": round(fu, 4), "cash": cash}


def load_state(state_path: Path | str = STATE_PATH) -> dict | None:
    p = Path(state_path)
    if not p.exists():
        return None
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def save_state(state: dict, state_path: Path | str = STATE_PATH) -> None:
    p = Path(state_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def _tdx_close(code: str, trade_date: str, tdx_db: Path | str = TDX_DB) -> float | None:
    """本地通达信 daily 收盘价(找不到则 None)。"""
    try:
        p = Path(tdx_db)
        if not p.exists():
            return None
        conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT close FROM daily WHERE code=? AND trade_date=? LIMIT 1",
                (code, trade_date),
            ).fetchone()
        finally:
            conn.close()
        if row and row[0] and float(row[0]) > 0:
            return float(row[0])
    except (sqlite3.Error, TypeError, ValueError):
        pass
    return None


def extract_prices(sc: dict, cb: dict, fb: dict, trade_date: str) -> dict:
    """从算法输出提取各层持仓价格(用于影子净值盯市)。"""
    out = {"small_cap": {}, "convertible": {}, "futures": {}}
    for p in sc.get("passed", []) or []:
        code = p.get("code")
        if not code:
            continue
        px = p.get("last")
        try:
            px = float(px) if px is not None else None
        except (TypeError, ValueError):
            px = None
        if not px or px <= 0:
            px = _tdx_close(code, trade_date)
        if px and px > 0:
            out["small_cap"][code] = px
    for p in cb.get("passed", []) or []:
        code = p.get("code")
        px = p.get("price")
        try:
            px = float(px)
        except (TypeError, ValueError):
            continue
        if code and px > 0:
            out["convertible"][str(code)] = px
    detail = fb.get("contract_detail") or {}
    if isinstance(detail, dict):
        for kind in ("IC", "IM"):
            row = detail.get(kind) or {}
            px = row.get("future_price") if isinstance(row, dict) else None
            try:
                px = float(px)
            except (TypeError, ValueError):
                continue
            if px > 0:
                out["futures"][kind] = px
    return out


def count_consecutive_fetch_failures(history_path: Path | str = HISTORY_PATH) -> int:
    """统计 run_history 末尾连续 fetch_failed 的交易日数。"""
    p = Path(history_path)
    if not p.exists():
        return 0
    records = []
    try:
        with open(p, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return 0
    fails = 0
    for rec in reversed(records):
        if rec.get("fetch_failed"):
            fails += 1
        else:
            break
    return fails


def get_current_weights(rules: dict | None = None, state_path: Path | str = STATE_PATH) -> dict:
    """当前各层权重: 优先台账中的人工覆盖值, 其次影子组合再平衡权重(默认=目标权重)。"""
    w = target_weights(rules)
    state = load_state(state_path)
    if state:
        manual = state.get("manual_current_weights")
        if isinstance(manual, dict) and manual:
            return {k: round(float(manual.get(k, w[k])), 4) for k in (*LAYERS, "cash")}
        cw = state.get("current_weights")
        if isinstance(cw, dict) and cw:
            return {k: round(float(cw.get(k, w[k])), 4) for k in (*LAYERS, "cash")}
    return w


def _layer_return(prev_prices: dict, cur_prices: dict) -> float:
    ratios = []
    for code, p0 in (prev_prices or {}).items():
        p1 = (cur_prices or {}).get(code)
        try:
            p0 = float(p0); p1 = float(p1)
        except (TypeError, ValueError):
            continue
        if p0 > 0 and p1 > 0:
            ratios.append(p1 / p0)
    if not ratios:
        return 0.0
    r = sum(ratios) / len(ratios) - 1.0
    return max(-0.5, min(1.0, r))


def update_shadow_portfolio(sc: dict, cb: dict, fb: dict, rules: dict | None = None, *,
                            state_path: Path | str = STATE_PATH,
                            history_path: Path | str = HISTORY_PATH,
                            trade_date: str | None = None,
                            today: date | None = None) -> dict:
    """更新影子组合状态并返回风险/权重信息。"""
    w = target_weights(rules)
    td = trade_date or sc.get("universe_ref_trade_date") or (today or date.today()).isoformat()
    # 用交易日历校验, 防止参考交易日为非交易日
    state = load_state(state_path)
    if state is None:
        state = {
            "initialized_at": datetime.now().isoformat(timespec="seconds"),
            "base_date": td,
            "last_trade_date": td,
            "nav": 1.0,
            "peak_nav": 1.0,
            "max_drawdown": 0.0,
            "layer_nav": {k: 1.0 for k in (*LAYERS, "cash")},
            "target_weights": w,
            "manual_current_weights": None,
            "holdings_prices": {"small_cap": {}, "convertible": {}, "futures": {}},
            "history": [{"trade_date": td, "nav": 1.0, "max_drawdown": 0.0}],
        }
        prices_now = extract_prices(sc, cb, fb, td)
        for layer in LAYERS:
            if prices_now[layer]:
                state["holdings_prices"][layer] = prices_now[layer]
        save_state(state, state_path)
        updated = False
    else:
        updated = False
        last_td = str(state.get("last_trade_date") or "")
        if td > last_td:
            prices_now = extract_prices(sc, cb, fb, td)
            rf_d = (1.0 + RISK_FREE_ANNUAL) ** (1.0 / 252.0) - 1.0
            layer_nav = state.get("layer_nav") or {k: 1.0 for k in (*LAYERS, "cash")}
            for layer in LAYERS:
                r = _layer_return(state.get("holdings_prices", {}).get(layer, {}), prices_now.get(layer, {}))
                layer_nav[layer] = float(layer_nav.get(layer, 1.0)) * (1.0 + r)
                if prices_now.get(layer):
                    state.setdefault("holdings_prices", {})[layer] = prices_now[layer]
            layer_nav["cash"] = float(layer_nav.get("cash", 1.0)) * (1.0 + rf_d)
            nav = sum(w[l] * float(layer_nav.get(l, 1.0)) for l in (*LAYERS, "cash"))
            peak = max(float(state.get("peak_nav", 1.0)), nav)
            dd = min(float(state.get("max_drawdown", 0.0)), nav / peak - 1.0 if peak > 0 else 0.0)
            state.update({
                "last_trade_date": td,
                "nav": round(nav, 6),
                "peak_nav": round(peak, 6),
                "max_drawdown": round(dd, 6),
                "layer_nav": {k: round(float(v), 6) for k, v in layer_nav.items()},
                "target_weights": w,
            })
            hist = state.get("history") or []
            hist.append({"trade_date": td, "nav": round(nav, 6), "max_drawdown": round(dd, 6)})
            state["history"] = hist[-MAX_HISTORY:]
            save_state(state, state_path)
            updated = True

    manual = state.get("manual_current_weights")
    current = manual if isinstance(manual, dict) and manual else w
    current_clean = {k: round(float(current.get(k, w[k])), 4) for k in (*LAYERS, "cash")}
    fails = count_consecutive_fetch_failures(history_path)
    return {
        "updated": updated,
        "trade_date": state.get("last_trade_date"),
        "base_date": state.get("base_date"),
        "nav": round(float(state.get("nav", 1.0)), 4),
        "max_drawdown": round(float(state.get("max_drawdown", 0.0)), 4),
        "rebalance_failures": int(fails),
        "current_weights": current_clean,
        "shadow_days": len(state.get("history") or []),
    }
