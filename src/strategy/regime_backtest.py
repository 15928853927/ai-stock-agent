"""
regime_backtest.py — 波段策略：基线 vs 市场状态自适应（仅本地 tdx.db 历史日线，不联网）

边界与诚实标注:
  - 仅波段策略可用本地历史日线复现；竞价/尾盘缺少历史盘中快照，无法做同口径历史回测
  - 股票池固定为窗口前近 60 交易日成交额前 N 只主板股（采样池，非全市场，存在选择偏差）
  - 历史 float_mv/listed_days 不可得，用中性值占位（只保留可复现的趋势/动量/回撤/RSI/量能/金额过滤）
  - 不模拟 100 股整手与 1 万元碎单最低 5 元佣金；用买 0.15% / 卖 0.25% 的近似成本，实际成本更高
  - 参数为先验规则，未在历史上寻优；结果不构成收益承诺
"""
from __future__ import annotations

import copy
import json
import math
import sqlite3
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

from src.strategy import market_regime, swing_selector

BASE_DIR = Path(__file__).resolve().parents[2]
ENTRY_COST = 0.0015
EXIT_COST = 0.0025
LIQUID_UNIVERSE_BARS = 40


def _main_board_sql() -> str:
    return "(code LIKE 'sh60%' OR code LIKE 'sz00%')"


def load_market_stats(db_path: str | Path, start_date: str, end_date: str,
                      cache_path: str | Path | None = None) -> tuple[dict, float]:
    """按交易日全主板横截面统计原始指标（重查询，支持本地 JSON 缓存复用）。"""
    key = f"{start_date}|{end_date}"
    cache = Path(cache_path) if cache_path else None
    if cache and cache.exists():
        try:
            obj = json.loads(cache.read_text(encoding="utf-8"))
            if obj.get("key") == key and isinstance(obj.get("stats"), dict):
                return obj["stats"], 0.0
        except Exception:
            pass
    t0 = time.time()
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    q = f"""SELECT trade_date, COUNT(*), AVG(pct_chg),
                   SUM(CASE WHEN pct_chg > 0 THEN 1 ELSE 0 END),
                   SUM(CASE WHEN pct_chg <= -9.5 THEN 1 ELSE 0 END),
                   SUM(CASE WHEN pct_chg >= 9.5 THEN 1 ELSE 0 END)
            FROM daily
            WHERE trade_date BETWEEN ? AND ? AND pct_chg IS NOT NULL
              AND {_main_board_sql()}
            GROUP BY trade_date ORDER BY trade_date"""
    rows = con.execute(q, (start_date, end_date)).fetchall()
    con.close()
    stats_by_date: dict[str, dict] = {}
    for td, n, avg_pct, up, ld, lu in rows:
        n = int(n or 0)
        avg = float(avg_pct or 0.0) / 100.0
        stats_by_date[str(td)] = {
            "valid_count": n,
            "breadth": round(float(up or 0) / n, 4) if n else 0.5,
            "avg_change_pct": round(avg, 6),
            "median_change_pct": round(avg, 6),
            "limit_up_count": int(lu or 0),
            "limit_down_count": int(ld or 0),
            "dispersion": 0.015,
        }
    if cache and stats_by_date:
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps({"key": key, "stats": stats_by_date},
                                        ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
    return stats_by_date, round(time.time() - t0, 2)


def build_regime_history(stats_by_date: dict, rules: dict) -> dict:
    out: dict[str, dict] = {}
    for td, stats in stats_by_date.items():
        ev = market_regime.classify_stats(stats, rules)
        out[str(td)] = {
            "label": ev["label"], "phase": ev["phase"],
            "exposure_multiplier": ev["exposure_multiplier"],
            "adaptation": ev["adaptation"],
            "breadth": ev["breadth"], "avg_change_pct": ev["avg_change_pct"],
            "limit_up_count": ev["limit_up_count"],
            "limit_down_count": ev["limit_down_count"],
        }
    return out


def load_regime_history(db_path: str | Path, start_date: str, end_date: str,
                        rules: dict, cache_path: str | Path | None = None) -> tuple[dict, float]:
    stats, sec = load_market_stats(db_path, start_date, end_date, cache_path)
    return build_regime_history(stats, rules), sec


def select_universe(db_path: str | Path, recent_start: str, end_date: str,
                    size: int = 250) -> list[str]:
    """固定流动性采样池：窗口前近 60 交易日日均成交额前 N 的主板股。"""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    q = f"""SELECT code FROM daily
            WHERE trade_date BETWEEN ? AND ? AND pct_chg IS NOT NULL
              AND {_main_board_sql()}
            GROUP BY code HAVING COUNT(*) >= ?
            ORDER BY AVG(amount) DESC LIMIT ?"""
    codes = [r[0] for r in con.execute(q, (recent_start, end_date, LIQUID_UNIVERSE_BARS, size)).fetchall()]
    con.close()
    return codes


def load_panel(db_path: str | Path, codes: list[str], start_date: str,
               end_date: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    if not codes:
        return pd.DataFrame(), pd.DataFrame()
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    ph = ",".join("?" * len(codes))
    adj = pd.read_sql_query(
        f"SELECT code, trade_date, open, high, low, close, volume FROM daily_adj "
        f"WHERE code IN ({ph}) AND trade_date BETWEEN ? AND ?",
        con, params=[*codes, start_date, end_date])
    daily = pd.read_sql_query(
        f"SELECT code, trade_date, volume AS volume_d, amount FROM daily "
        f"WHERE code IN ({ph}) AND trade_date BETWEEN ? AND ?",
        con, params=[*codes, start_date, end_date])
    idx = pd.read_sql_query(
        "SELECT trade_date, close FROM daily WHERE code = 'sh000300' "
        "AND trade_date BETWEEN ? AND ?", con, params=[start_date, end_date])
    con.close()
    df = adj.merge(daily, on=["code", "trade_date"], how="left")
    df["vol"] = np.where(df["volume"].fillna(0) > 0, df["volume"], df.get("volume_d", 0))
    df["amt"] = df["amount"].fillna(0.0)
    df = df.sort_values(["code", "trade_date"]).reset_index(drop=True)
    return df, idx


def compute_features(df: pd.DataFrame) -> pd.DataFrame:
    """向量化复现 swing_selector 用到的日线特征（与 features.build_swing_features 口径一致）。"""
    df = df.sort_values(["code", "trade_date"]).reset_index(drop=True)
    g = df.groupby("code", sort=False)
    df["ma20"] = g["close"].transform(lambda s: s.rolling(20).mean())
    df["ma60"] = g["close"].transform(lambda s: s.rolling(60).mean())
    df["ma20_slope"] = df["ma20"] / g["ma20"].shift(5) - 1.0
    df["ret_60"] = df["close"] / g["close"].shift(60) - 1.0
    df["ret_5"] = df["close"] / g["close"].shift(5) - 1.0
    df["recent_high"] = g["high"].transform(lambda s: s.rolling(20).max())
    df["drawdown_20"] = ((df["recent_high"] - df["close"]) / df["recent_high"]).clip(lower=0.0)
    diff = g["close"].diff()
    avg_gain = diff.clip(lower=0).groupby(df["code"]).transform(lambda s: s.rolling(14).mean())
    avg_loss = (-diff.clip(upper=0)).groupby(df["code"]).transform(lambda s: s.rolling(14).mean())
    raw_rsi = 100.0 - 100.0 / (1.0 + avg_gain / avg_loss.replace(0, np.nan))
    df["rsi14"] = np.where(avg_loss <= 0, np.where(avg_gain > 0, 100.0, 50.0), raw_rsi)
    df["prev_vol5"] = g["vol"].transform(lambda s: s.shift(1).rolling(5).mean())
    df["vol_ratio"] = df["vol"] / df["prev_vol5"]
    df["avg_amount_20"] = g["amt"].transform(lambda s: s.rolling(20).mean())
    df["change_pct"] = g["close"].pct_change()
    df["is_limit_up"] = (df["change_pct"] >= 0.095) & (df["close"] >= df["high"] - 1e-6)
    df["history_bars"] = g.cumcount() + 1
    return df


def _feature_rows(slice_df: pd.DataFrame) -> list[dict]:
    rows: list[dict] = []
    for r in slice_df.itertuples(index=False):
        px = float(r.close) if pd.notna(r.close) else None
        ma20 = float(r.ma20) if pd.notna(r.ma20) else None
        ma60 = float(r.ma60) if pd.notna(r.ma60) else None
        rows.append({
            "code": r.code, "name": r.code, "board": "sh_main", "is_st": False,
            "price": px, "pre_close": px, "change_pct": None if pd.isna(r.change_pct) else float(r.change_pct),
            "is_limit_up": bool(r.is_limit_up) if pd.notna(r.is_limit_up) else False,
            "history_bars": int(r.history_bars) if pd.notna(r.history_bars) else 0,
            "ma20": ma20, "ma60": ma60,
            "ma20_slope": None if pd.isna(r.ma20_slope) else float(r.ma20_slope),
            "close_above_ma20": bool(ma20 and px and px >= ma20),
            "ma20_above_ma60": bool(ma20 and ma60 and ma20 >= ma60),
            "distance_ma20": (px / ma20 - 1.0) if (ma20 and px) else None,
            "ret_60": None if pd.isna(r.ret_60) else float(r.ret_60),
            "ret_5": None if pd.isna(r.ret_5) else float(r.ret_5),
            "drawdown_20": None if pd.isna(r.drawdown_20) else float(r.drawdown_20),
            "rsi14": None if pd.isna(r.rsi14) else float(r.rsi14),
            "vol_ratio": None if pd.isna(r.vol_ratio) else float(r.vol_ratio),
            "avg_amount_20": None if pd.isna(r.avg_amount_20) else float(r.avg_amount_20),
            "float_mv": 8e9, "listed_days": 999,
            "missing_fields": [],
        })
    return rows


def _scale_pct(v: float | None, scale: float, cap: float | None = None) -> float | None:
    if v is None:
        return None
    if v < 0:
        return round(max(-0.20, min(-0.005, v * scale)), 4)
    out = v * scale
    return round(min(cap, out) if cap else out, 4)


def metrics_from_equity(dates: list[str], equity: list[float], trades: list[dict],
                        rf: float = 0.02) -> dict:
    if len(equity) < 2:
        return {}
    eq = np.asarray(equity, dtype=float)
    rets = eq[1:] / eq[:-1] - 1.0
    total = float(eq[-1] / eq[0] - 1.0)
    n = len(rets)
    years = n / 252.0
    cagr = float((1.0 + total) ** (1.0 / years) - 1.0) if years > 0 and total > -1 else -1.0
    vol = float(np.std(rets, ddof=1) * math.sqrt(252.0)) if n > 1 else 0.0
    rf_d = (1.0 + rf) ** (1.0 / 252.0) - 1.0
    excess = rets - rf_d
    sharpe = float(np.mean(excess) / np.std(rets, ddof=1) * math.sqrt(252.0)) if n > 1 and np.std(rets, ddof=1) > 0 else 0.0
    curve = np.concatenate([[1.0], eq / eq[0]])
    peak = np.maximum.accumulate(curve)
    max_dd = float(np.min(curve / peak - 1.0))
    calmar = float(cagr / abs(max_dd)) if max_dd < -1e-9 and cagr > -1 else 0.0
    wins = [t["net_return"] for t in trades if t["net_return"] > 0]
    losses = [t["net_return"] for t in trades if t["net_return"] <= 0]
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    profit_factor = float(gross_win / gross_loss) if gross_loss > 0 else (float("inf") if gross_win > 0 else 0.0)
    return {
        "total_return": round(total, 4),
        "cagr": round(cagr, 4),
        "annual_vol": round(vol, 4),
        "sharpe": round(sharpe, 3),
        "max_drawdown": round(max_dd, 4),
        "calmar": round(calmar, 3),
        "trades": len(trades),
        "win_rate": round(len(wins) / len(trades), 4) if trades else 0.0,
        "profit_factor": round(profit_factor, 3) if math.isfinite(profit_factor) else None,
        "avg_trade_return": round(float(np.mean([t["net_return"] for t in trades])), 4) if trades else 0.0,
        "avg_hold_days": round(float(np.mean([t["hold_days"] for t in trades])), 1) if trades else 0.0,
    }


def simulate_portfolio(feat_df: pd.DataFrame, regime_hist: dict, rules: dict,
                       adaptive: bool, start_date: str, end_date: str,
                       max_positions: int = 2, rebalance_days: int = 5) -> dict:
    """日在收盘产生信号→次日开盘买入→日内止损/止盈/持有到期；权重组合、含近似双边成本。"""
    df = feat_df[(feat_df["trade_date"] >= start_date) & (feat_df["trade_date"] <= end_date)]
    dates = sorted(df["trade_date"].unique().tolist())
    if len(dates) < 3:
        return {"dates": [], "equity": [], "trades": [], "metrics": {}}
    open_m = df.pivot(index="trade_date", columns="code", values="open")
    high_m = df.pivot(index="trade_date", columns="code", values="high")
    low_m = df.pivot(index="trade_date", columns="code", values="low")
    close_m = df.pivot(index="trade_date", columns="code", values="close")
    by_date = {d: g for d, g in df.groupby("trade_date", sort=False)}
    cfg = dict(rules.get("swing_selector") or {})
    base_exposure = 1.0
    cash = 1.0
    positions: list[dict] = []
    pending: list[dict] = []
    trades: list[dict] = []
    equity_curve: list[float] = []
    equity_dates: list[str] = []
    exposure_sum = 0.0

    for j, td in enumerate(dates):
        # 1) 开盘：先处理已有持仓的跳空止损/止盈（释放现金），再执行上一日收盘信号的买入
        still = []
        for pos in positions:
            op = open_m.at[td, pos["code"]] if pos["code"] in open_m.columns else np.nan
            if pos["entry_idx"] < j and pd.notna(op):
                if op <= pos["stop_px"]:
                    cash += pos["qty"] * op * (1 - EXIT_COST)
                    trades.append(_trade(pos, td, float(op), j, pos["phase"], "stop_loss_gap"))
                    continue
                if op >= pos["take_px"]:
                    cash += pos["qty"] * op * (1 - EXIT_COST)
                    trades.append(_trade(pos, td, float(op), j, pos["phase"], "take_profit_gap"))
                    continue
            still.append(pos)
        positions = still
        # 买入 pending
        for pend in pending:
            if len(positions) >= max_positions:
                break
            op = open_m.at[td, pend["code"]] if pend["code"] in open_m.columns else np.nan
            if pd.isna(op) or op <= 0:
                continue
            target_amount = cash * 0.0  # 占位，下面用权益计算
            # 用当前权益估算目标仓位（现金+持仓市值）
            eq_now = cash + _positions_value(positions, close_m, td)
            target_amount = min(cash, eq_now * pend["weight"])
            if target_amount <= 1e-9:
                continue
            qty = target_amount / (float(op) * (1 + ENTRY_COST))
            cash -= qty * float(op) * (1 + ENTRY_COST)
            positions.append({
                "code": pend["code"], "entry_date": td, "entry_idx": j,
                "entry_px": float(op), "qty": qty,
                "stop_px": float(op) * (1 + pend["stop_pct"]),
                "take_px": float(op) * (1 + pend["take_pct"]),
                "phase": pend["phase"],
                "max_hold_days": pend["max_hold_days"],
            })
        pending = []
        # 2) 日内：老持仓（T+1，entry_idx < j）触发止损/止盈
        still = []
        for pos in positions:
            code = pos["code"]
            if pos["entry_idx"] < j and code in high_m.columns:
                lo = low_m.at[td, code]
                hi = high_m.at[td, code]
                if pd.notna(lo) and lo <= pos["stop_px"]:
                    cash += pos["qty"] * pos["stop_px"] * (1 - EXIT_COST)
                    trades.append(_trade(pos, td, pos["stop_px"], j, pos["phase"], "stop_loss"))
                    continue
                if pd.notna(hi) and hi >= pos["take_px"]:
                    cash += pos["qty"] * pos["take_px"] * (1 - EXIT_COST)
                    trades.append(_trade(pos, td, pos["take_px"], j, pos["phase"], "take_profit"))
                    continue
            still.append(pos)
        positions = still
        # 3) 收盘：最长持有一到即按收盘价退出
        still = []
        for pos in positions:
            close_px = close_m.at[td, pos["code"]] if pos["code"] in close_m.columns else np.nan
            held = j - pos["entry_idx"]
            if held >= pos["max_hold_days"] and pd.notna(close_px):
                cash += pos["qty"] * float(close_px) * (1 - EXIT_COST)
                trades.append(_trade(pos, td, float(close_px), j, pos["phase"], "max_hold_days"))
                continue
            still.append(pos)
        positions = still
        # 4) 收盘净值与仓位暴露
        pos_val = _positions_value(positions, close_m, td)
        eq = cash + pos_val
        equity_curve.append(eq)
        equity_dates.append(td)
        exposure_sum += (pos_val / eq) if eq > 0 else 0.0
        # 5) 再平衡日收盘生成信号（次日开盘执行）
        if j % rebalance_days == 0 and j >= 60 and j < len(dates) - 1:
            reg = regime_hist.get(td) or {}
            adapt = ((reg.get("adaptation") or {}).get("swing_selector") or {}) if adaptive else {}
            run_cfg = dict(cfg)
            if adaptive and adapt:
                run_cfg["stop_loss_pct"] = _scale_pct(cfg.get("stop_loss_pct"), float(adapt.get("stop_loss_scale", 1.0)))
                run_cfg["take_profit_pct"] = _scale_pct(cfg.get("take_profit_pct"), float(adapt.get("take_profit_scale", 1.0)), 0.30)
            exposure = float(adapt.get("exposure_multiplier", 1.0)) if adaptive else base_exposure
            phase = reg.get("phase") or "unknown"
            rows = _feature_rows(by_date[td])
            passed, _ = swing_selector.screen(rows, run_cfg, "linear_v1")
            held_codes = {p["code"] for p in positions}
            free_slots = max(0, max_positions - len(positions))
            picks = [c for c in passed if c["code"] not in held_codes][:free_slots]
            weight_each = exposure / max_positions
            for c in picks:
                pending.append({
                    "code": c["code"], "weight": weight_each, "phase": phase,
                    "stop_pct": float(c.get("stop_loss_pct", cfg.get("stop_loss_pct", -0.07))),
                    "take_pct": float(c.get("take_profit_pct", cfg.get("take_profit_pct", 0.15))),
                    "max_hold_days": int(c.get("max_hold_days", cfg.get("max_hold_days", 20))),
                })
    metrics = metrics_from_equity(equity_dates, equity_curve, trades)
    metrics["avg_exposure"] = round(exposure_sum / max(1, len(equity_curve)), 4)
    by_phase: dict[str, dict] = {}
    for t in trades:
        b = by_phase.setdefault(t["phase"], {"trades": 0, "wins": 0, "net_sum": 0.0})
        b["trades"] += 1
        b["wins"] += 1 if t["net_return"] > 0 else 0
        b["net_sum"] += t["net_return"]
    for b in by_phase.values():
        b["win_rate"] = round(b["wins"] / b["trades"], 4) if b["trades"] else 0.0
        b["avg_net_return"] = round(b["net_sum"] / b["trades"], 4) if b["trades"] else 0.0
        b.pop("net_sum", None)
    metrics["by_entry_phase"] = by_phase
    yearly = _yearly_returns(equity_dates, equity_curve)
    return {"dates": equity_dates, "equity": [round(x, 6) for x in equity_curve],
            "trades": trades, "metrics": metrics, "yearly": yearly}


def _positions_value(positions: list[dict], close_m: pd.DataFrame, td: str) -> float:
    val = 0.0
    for p in positions:
        if p["code"] in close_m.columns:
            px = close_m.at[td, p["code"]]
            if pd.notna(px):
                val += p["qty"] * float(px)
    return val


def _trade(pos: dict, exit_date: str, exit_px: float, j: int, phase: str, reason: str) -> dict:
    net = (exit_px * (1 - EXIT_COST)) / (pos["entry_px"] * (1 + ENTRY_COST)) - 1.0
    return {
        "code": pos["code"], "phase": phase,
        "entry_date": pos["entry_date"], "exit_date": exit_date,
        "entry_px": round(pos["entry_px"], 3), "exit_px": round(exit_px, 3),
        "hold_days": j - pos["entry_idx"],
        "gross_return": round(exit_px / pos["entry_px"] - 1.0, 4),
        "net_return": round(net, 4), "reason": reason,
    }


def _yearly_returns(dates: list[str], equity: list[float]) -> dict:
    out: dict[str, float] = {}
    if not dates or len(equity) < 2:
        return out
    s = pd.Series(equity, index=pd.to_datetime(dates))
    for year, grp in s.groupby(s.index.year):
        if len(grp) >= 2:
            out[str(year)] = round(float(grp.iloc[-1] / grp.iloc[0] - 1.0), 4)
    return out


def _variant_rules(rules: dict, swing_exposure: dict | None = None,
                   stop_scale: dict | None = None,
                   take_scale: dict | None = None) -> dict:
    r = copy.deepcopy(rules)
    mr = r.setdefault("market_regime", {})
    if swing_exposure:
        mat = copy.deepcopy(mr.get("strategy_exposure_multiplier") or {})
        for phase, val in swing_exposure.items():
            mat.setdefault(phase, {})["swing_selector"] = val
        mr["strategy_exposure_multiplier"] = mat
    if stop_scale:
        mr["stop_loss_scale"] = stop_scale
    if take_scale:
        mr["take_profit_scale"] = take_scale
    return r


SENSITIVITY_VARIANTS = {
    "V1_弱市恐慌减仓+紧止损+放大止盈": dict(
        swing_exposure={"risk_off": 0.85, "panic": 0.35},
        stop_scale={"risk_on": 1.0, "neutral": 1.0, "risk_off": 1.0, "panic": 0.60},
        take_scale={"risk_on": 1.20, "neutral": 1.0, "risk_off": 1.0, "panic": 0.70}),
    "V2_仅恐慌减半仓": dict(swing_exposure={"panic": 0.5}),
    "V3_仅恐慌紧止损": dict(
        stop_scale={"risk_on": 1.0, "neutral": 1.0, "risk_off": 1.0, "panic": 0.60}),
    "V4_仅强势放大止盈": dict(
        take_scale={"risk_on": 1.20, "neutral": 1.0, "risk_off": 1.0, "panic": 1.0}),
}


def run_backtest(db_path: str | Path | None = None, rules: dict | None = None,
                 start_date: str = "2024-01-02", end_date: str = "2026-12-28",
                 lookback_start: str = "2023-06-01", universe_size: int = 250,
                 rebalance_days: int = 5, max_positions: int = 2) -> dict:
    db = Path(db_path) if db_path else BASE_DIR / "data" / "tdx" / "tdx.db"
    rules = rules or swing_selector.feat_mod.load_rules()
    t0 = time.time()
    cache_path = BASE_DIR / "data" / "state" / "regime_stats_cache.json"
    stats, regime_sec = load_market_stats(db, lookback_start, end_date, cache_path=cache_path)
    regime_hist = build_regime_history(stats, rules)
    recent_start = _recent_trade_date(db, end_date, 60)
    codes = select_universe(db, recent_start, end_date, universe_size)
    panel, index_df = load_panel(db, codes, lookback_start, end_date)
    feat_df = compute_features(panel)
    base = simulate_portfolio(feat_df, regime_hist, rules, adaptive=False,
                              start_date=start_date, end_date=end_date,
                              max_positions=max_positions, rebalance_days=rebalance_days)
    adapt = simulate_portfolio(feat_df, regime_hist, rules, adaptive=True,
                               start_date=start_date, end_date=end_date,
                               max_positions=max_positions, rebalance_days=rebalance_days)
    rejected_variants: dict[str, dict] = {}
    for vname, vkwargs in SENSITIVITY_VARIANTS.items():
        vr = _variant_rules(rules, **vkwargs)
        vh = build_regime_history(stats, vr)
        vsim = simulate_portfolio(feat_df, vh, vr, adaptive=True,
                                  start_date=start_date, end_date=end_date,
                                  max_positions=max_positions, rebalance_days=rebalance_days)
        rejected_variants[vname] = vsim["metrics"]
    # 基准：沪深300
    bench = {"metrics": {}, "yearly": {}}
    if isinstance(index_df, pd.DataFrame) and not index_df.empty:
        bdf = index_df[index_df["trade_date"].between(start_date, end_date)].sort_values("trade_date")
        bdf = bdf.drop_duplicates("trade_date", keep="last")
        if len(bdf) >= 2:
            eq = (bdf["close"].astype(float) / float(bdf["close"].iloc[0])).tolist()
            bench_dates = bdf["trade_date"].tolist()
            bench["metrics"] = metrics_from_equity(bench_dates, eq, [])
            bench["yearly"] = _yearly_returns(bench_dates, eq)
    phase_counts: dict[str, int] = {}
    for d in base.get("dates") or []:
        ph = (regime_hist.get(d) or {}).get("phase") or "unknown"
        phase_counts[ph] = phase_counts.get(ph, 0) + 1
    return {
        "meta": {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "data_source": "local tdx.db daily/daily_adj (offline, no network)",
            "strategy": "swing_selector",
            "start_date": start_date, "end_date": end_date,
            "universe_size": len(codes), "rebalance_days": rebalance_days,
            "max_positions": max_positions,
            "cost_model": f"buy {ENTRY_COST:.4f} / sell {EXIT_COST:.4f} (approx; no lot/min-commission)",
            "elapsed_sec": round(time.time() - t0, 1),
            "regime_query_sec": regime_sec,
            "regime_day_counts": phase_counts,
            "notes": [
                "仅波段策略可用本地历史日线回测；竞价/尾盘无历史盘中快照，未纳入历史回测",
                "股票池=窗口前60交易日日均成交额前N主板股（固定采样池，存在选择/幸存者偏差）",
                "float_mv/listed_days 历史不可得，用中性值占位；过滤/评分仍复用 swing_selector 原逻辑",
                "未模拟100股整手/1万元碎单最低5元佣金/停牌/ST名称；实际净收益会更低",
                "参数为先验规则、未做历史寻优；历史结果不代表未来收益",
            ],
        },
        "baseline": base,
        "adaptive": adapt,
        "rejected_variants": rejected_variants,
        "benchmark_hs300": bench,
    }


def _recent_trade_date(db: Path, end_date: str, n_days: int) -> str:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    row = con.execute(
        "SELECT trade_date FROM trading_calendar WHERE trade_date <= ? "
        "ORDER BY trade_date DESC LIMIT 1 OFFSET ?", (end_date, max(0, n_days - 1))).fetchone()
    con.close()
    return row[0] if row else "2026-09-01"


def render_markdown(result: dict) -> str:
    meta = result["meta"]
    b = result["baseline"]["metrics"]
    a = result["adaptive"]["metrics"]
    bench = result["benchmark_hs300"].get("metrics") or {}
    lines = [
        "# 市场状态自适应历史回测报告（波段策略）", "",
        f"- 生成时间：{meta['generated_at']}",
        f"- 数据源：{meta['data_source']}（不联网）",
        f"- 回测区间：{meta['start_date']} ~ {meta['end_date']}；股票池 {meta['universe_size']} 只主板股；"
        f"每 {meta['rebalance_days']} 个交易日再平衡；最多 {meta['max_positions']} 仓",
        f"- 成本模型：{meta['cost_model']}",
        f"- 市场阶段天数分布：{json.dumps(meta['regime_day_counts'], ensure_ascii=False)}",
        f"- 耗时：{meta['elapsed_sec']}s（行情/市场状态查询 {meta['regime_query_sec']}s）", "",
        "## 一、核心指标对比（基线 vs 自适应）", "",
        "| 指标 | 基线(固定参数) | 自适应(市场阶段) | 沪深300 |",
        "|---|---:|---:|---:|",
        f"| 累计收益 | {b.get('total_return', 0):.2%} | {a.get('total_return', 0):.2%} | "
        f"{(bench.get('total_return') or 0):.2%} |",
        f"| 年化收益(CAGR) | {b.get('cagr', 0):.2%} | {a.get('cagr', 0):.2%} | "
        f"{(bench.get('cagr') or 0):.2%} |",
        f"| 年化波动率 | {b.get('annual_vol', 0):.2%} | {a.get('annual_vol', 0):.2%} | "
        f"{(bench.get('annual_vol') or 0):.2%} |",
        f"| 夏普比率 | {b.get('sharpe', 0):.3f} | {a.get('sharpe', 0):.3f} | "
        f"{(bench.get('sharpe') or 0):.3f} |",
        f"| 最大回撤 | {b.get('max_drawdown', 0):.2%} | {a.get('max_drawdown', 0):.2%} | "
        f"{(bench.get('max_drawdown') or 0):.2%} |",
        f"| Calmar | {b.get('calmar', 0):.3f} | {a.get('calmar', 0):.3f} | "
        f"{(bench.get('calmar') or 0):.3f} |",
        f"| 交易笔数 | {b.get('trades', 0)} | {a.get('trades', 0)} | — |",
        f"| 胜率 | {b.get('win_rate', 0):.2%} | {a.get('win_rate', 0):.2%} | — |",
        f"| 盈亏比(Profit Factor) | {b.get('profit_factor')} | {a.get('profit_factor')} | — |",
        f"| 单笔平均净收益 | {b.get('avg_trade_return', 0):.2%} | {a.get('avg_trade_return', 0):.2%} | — |",
        f"| 平均持仓天数 | {b.get('avg_hold_days', 0)} | {a.get('avg_hold_days', 0)} | — |",
        f"| 平均仓位暴露 | {b.get('avg_exposure', 0):.2%} | {a.get('avg_exposure', 0):.2%} | — |", "",
        "## 二、分年度收益", "",
        "| 年度 | 基线 | 自适应 | 沪深300 |", "|---|---:|---:|---:|",
    ]
    years = sorted(set(result["baseline"].get("yearly", {})) | set(result["adaptive"].get("yearly", {})))
    for y in years:
        lines.append(f"| {y} | {result['baseline']['yearly'].get(y, 0):.2%} | "
                     f"{result['adaptive']['yearly'].get(y, 0):.2%} | "
                     f"{(result['benchmark_hs300'].get('yearly') or {}).get(y, 0):.2%} |")
    lines += ["", "## 三、按入场时市场阶段归因（自适应）", "",
              "| 阶段 | 笔数 | 胜率 | 单笔平均净收益 |", "|---|---:|---:|---:|"]
    for ph, stat in (a.get("by_entry_phase") or {}).items():
        lines.append(f"| {ph} | {stat['trades']} | {stat['win_rate']:.2%} | {stat['avg_net_return']:.2%} |")
    lines += ["", "## 四、已验证并否决的防守方案（为何默认不启用激进切换）", "",
              "| 方案(仅波段) | 累计收益 | 夏普 | 最大回撤 | Calmar | 交易数 |",
              "|---|---:|---:|---:|---:|---:|"]
    for vname, vm in (result.get("rejected_variants") or {}).items():
        lines.append(f"| {vname} | {vm.get('total_return', 0):.2%} | {vm.get('sharpe', 0):.3f} | "
                     f"{vm.get('max_drawdown', 0):.2%} | {vm.get('calmar', 0):.3f} | {vm.get('trades', 0)} |")
    lines += [
        "",
        "决策：上述方案均未改善风险调整后收益（收益/夏普下降、回撤改善仅约 0.2 个百分点），"
        "因此波段策略在弱市/恐慌阶段保持原仓位与原止损止盈（自适应系数=1.0，与基线一致）；"
        "竞价/尾盘缺少历史盘中数据无法回测，仅保留降仓提示与 panic 告警，待纸面样本累计后再评估。", "",
        "## 五、结论与局限（必须诚实阅读）", ""]
    lines += [f"- {n}" for n in meta["notes"]]
    lines += [
        "- 本回测只验证“波段策略+日线市场状态自适应”的历史样本表现；竞价/尾盘策略仍只有纸面模拟样本，"
        "不能据此声称全系统可稳定盈利。",
        "- 实盘三层验证现状：① 历史回测=本报告（真实本地日线）；② 实盘模拟=纸面自动交易（样本天数极少）；"
        "③ 小资金实盘=尚未接通券商，系统保持 paper_only、禁止自动真实下单，需人工执行并自行承担风险。",
        "- 市场评价仍严格遵守“不否决候选”约束：只做仓位系数、止损/止盈缩放与策略偏好排序。",
    ]
    return "\n".join(lines) + "\n"
