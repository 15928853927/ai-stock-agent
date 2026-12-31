"""
features.py — 盘中策略共享特征层（本地历史 as-of + 竞价/尾盘快照特征）

数据来源:
  - 历史日线: data/tdx/tdx.db 的 daily（未复权价，用于涨跌停/连板判定）
  - 静态属性: data/output/market_snapshot.json（可选，含流通市值/上市年限/名称）
  - 盘中快照: 腾讯批量快照规范化结果，或测试注入的 dict 列表

原则:
  - 所有历史特征严格使用 trade_date 之前（< trade_date）的数据，禁止前视
  - 缺失字段保留 None 并记录 missing_fields，由策略层决定降级/拒绝
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
from datetime import date, datetime
from pathlib import Path

from src.data import market_rules
from src.strategy.schema import BASE_DIR

TDX_DB = BASE_DIR / "data" / "tdx" / "tdx.db"
MARKET_SNAPSHOT = BASE_DIR / "data" / "output" / "market_snapshot.json"
_ST_RE = re.compile(r"\*?ST", re.IGNORECASE)


def safe_float(v, default=None):
    try:
        if v is None or v == "":
            return default
        f = float(v)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def is_st_name(name: str | None, flag: bool | None = None) -> bool:
    if flag is not None:
        return bool(flag)
    return bool(_ST_RE.search(str(name or "")))


def load_rules(path: str | Path | None = None) -> dict:
    p = Path(path) if path else BASE_DIR / "config" / "rules.json"
    return json.loads(p.read_text(encoding="utf-8"))


def load_universe_meta(path: str | Path | None = None) -> dict[str, dict]:
    p = Path(path) if path else MARKET_SNAPSHOT
    if not p.exists():
        return {}
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
        stocks = obj.get("stocks") if isinstance(obj, dict) else None
        if isinstance(stocks, list):
            return {str(s.get("code")): s for s in stocks if isinstance(s, dict) and s.get("code")}
        if isinstance(stocks, dict):
            return stocks
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    return {}


def load_symbol_meta(tdx_db: str | Path | None = None) -> dict[str, dict]:
    p = Path(tdx_db) if tdx_db else TDX_DB
    if not p.exists():
        return {}
    try:
        conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=10)
        try:
            rows = conn.execute("SELECT code, board, first_date, last_date FROM symbols").fetchall()
        finally:
            conn.close()
        return {r[0]: {"board": r[1], "first_date": r[2], "last_date": r[3]} for r in rows}
    except sqlite3.Error:
        return {}


def load_daily_bars(codes: list[str], before_date: str, lookback: int = 12,
                    tdx_db: str | Path | None = None) -> dict[str, list[dict]]:
    """读取每只证券在 before_date 之前（严格 <）的最近 lookback 根未复权日线。"""
    p = Path(tdx_db) if tdx_db else TDX_DB
    if not p.exists() or not codes or not before_date:
        return {}
    conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=10)
    try:
        table = "daily"
        cols = {r[1] for r in conn.execute("PRAGMA table_info(daily)")}
        if "pre_close" not in cols:
            table = "daily_adj"
        dates = [r[0] for r in conn.execute(
            f"SELECT DISTINCT trade_date FROM {table} WHERE trade_date < ? "
            "ORDER BY trade_date DESC LIMIT ?", (before_date, int(lookback)))]
        if not dates:
            return {}
        out: dict[str, list[dict]] = {}
        for i in range(0, len(codes), 400):
            chunk = codes[i:i + 400]
            if table == "daily":
                q = (
                    "SELECT code, trade_date, open, high, low, close, pre_close, pct_chg, volume, amount "
                    "FROM daily WHERE trade_date IN (" + ",".join("?" * len(dates)) +
                    ") AND code IN (" + ",".join("?" * len(chunk)) + ") "
                    "ORDER BY code, trade_date"
                )
                rows = conn.execute(q, (*dates, *chunk)).fetchall()
                for r in rows:
                    out.setdefault(r[0], []).append({
                        "trade_date": r[1], "open": safe_float(r[2]), "high": safe_float(r[3]),
                        "low": safe_float(r[4]), "close": safe_float(r[5]),
                        "pre_close": safe_float(r[6]), "pct_chg": safe_float(r[7]),
                        "volume": safe_float(r[8], 0.0), "amount": safe_float(r[9], 0.0),
                    })
            else:
                q = (
                    "SELECT code, trade_date, open, high, low, close, volume, amount FROM daily_adj "
                    "WHERE trade_date IN (" + ",".join("?" * len(dates)) +
                    ") AND code IN (" + ",".join("?" * len(chunk)) + ") "
                    "ORDER BY code, trade_date"
                )
                rows = conn.execute(q, (*dates, *chunk)).fetchall()
                prev_close: dict[str, float] = {}
                for r in rows:
                    code = r[0]
                    close = safe_float(r[5])
                    pc = prev_close.get(code)
                    pct = (close / pc - 1.0) if (pc and close and pc > 0) else None
                    out.setdefault(code, []).append({
                        "trade_date": r[1], "open": safe_float(r[2]), "high": safe_float(r[3]),
                        "low": safe_float(r[4]), "close": close, "pre_close": pc,
                        "pct_chg": pct * 100 if pct is not None else None,
                        "volume": safe_float(r[6], 0.0), "amount": safe_float(r[7], 0.0),
                    })
                    if close:
                        prev_close[code] = close
        return out
    except sqlite3.Error:
        return {}
    finally:
        conn.close()


def _is_limit_up_bar(code: str, bar: dict, is_st: bool) -> bool:
    pre = safe_float(bar.get("pre_close"))
    close = safe_float(bar.get("close"))
    if not pre or pre <= 0 or not close:
        return False
    up, _ = market_rules.limit_prices(code, pre, is_st)
    if up is None:
        return False
    return close >= up - 0.005


def consecutive_limit_ups(code: str, bars: list[dict], is_st: bool) -> int:
    cnt = 0
    for bar in reversed(bars[-12:]):
        if _is_limit_up_bar(code, bar, is_st):
            cnt += 1
        else:
            break
    return cnt


def listed_days(code: str, trade_date: str, meta: dict | None = None,
                symbol_meta: dict | None = None) -> float | None:
    first = None
    if symbol_meta:
        first = symbol_meta.get("first_date")
    if not first and meta:
        ly = safe_float(meta.get("listed_years"))
        if ly is not None:
            return max(0.0, ly * 365.0)
    if not first:
        return None
    try:
        d0 = datetime.strptime(str(first)[:10], "%Y-%m-%d").date()
        d1 = datetime.strptime(str(trade_date)[:10], "%Y-%m-%d").date()
        return float((d1 - d0).days)
    except ValueError:
        return None


def _vwap(snap: dict) -> float | None:
    v = safe_float(snap.get("vwap"))
    if v and v > 0:
        return v
    amt = safe_float(snap.get("amount"))
    vol = safe_float(snap.get("volume"))
    if amt and vol and vol > 0:
        return amt / vol
    return None


def build_auction_features(code: str, snap: dict, bars: list[dict],
                           meta: dict | None = None, symbol_meta: dict | None = None,
                           trade_date: str | None = None) -> tuple[dict, list[str]]:
    """竞价策略特征（仅用 T-1 日线 + T 日 9:15-9:25 快照）。"""
    missing: list[str] = []
    meta = meta or {}
    name = snap.get("name") or meta.get("name") or ""
    is_st = is_st_name(name, snap.get("is_st") if snap.get("is_st") is not None else meta.get("is_st"))
    price = safe_float(snap.get("price") if snap.get("price") is not None else snap.get("last"))
    pre_close = safe_float(snap.get("pre_close"))
    if not pre_close or pre_close <= 0:
        pre_close = safe_float(bars[-1].get("close")) if bars else None
    change_pct = safe_float(snap.get("change_pct"))
    if change_pct is None and price and pre_close and pre_close > 0:
        change_pct = price / pre_close - 1.0
    y = bars[-1] if bars else {}
    y_prev = bars[:-1]
    y_is_limit = _is_limit_up_bar(code, y, is_st) if y else False
    boards = consecutive_limit_ups(code, bars, is_st) if bars else 0
    prev_y = y_prev[-1] if y_prev else {}
    y_turnover = safe_float(snap.get("yesterday_turnover"))
    float_mv = safe_float(snap.get("float_mv")) or safe_float(meta.get("float_mv"))
    y_amount = safe_float(y.get("amount"))
    if y_turnover is None and y_amount and float_mv and float_mv > 0:
        y_turnover = y_amount / float_mv
    # 昨日连板特征：昨日之前是否也是涨停，用于区分首板/二板
    y_prev_limit = _is_limit_up_bar(code, prev_y, is_st) if prev_y else False
    vol = safe_float(snap.get("volume"))
    y_vol = safe_float(y.get("volume"))
    vol_ratio = safe_float(snap.get("auction_vol_ratio"))
    if vol_ratio is None and vol is not None and y_vol and y_vol > 0:
        vol_ratio = vol / y_vol
    high = safe_float(snap.get("high"))
    low = safe_float(snap.get("low"))
    open_px = safe_float(snap.get("open"))
    open_gap = (open_px / pre_close - 1.0) if (open_px and open_px > 0 and pre_close and pre_close > 0) else None
    strength = safe_float(snap.get("strength"))
    if strength is None:
        parts = []
        if open_px and price:
            parts.append(1.0 if price >= open_px else 0.0)
        if high is not None and low is not None and high > low and price is not None:
            parts.append(max(0.0, min(1.0, (price - low) / (high - low))))
        strength = sum(parts) / len(parts) if parts else 0.5
    w = listed_days(code, trade_date or (y.get("trade_date") or ""), meta, symbol_meta)
    turnover_today = safe_float(snap.get("turnover"))
    if turnover_today is None and float_mv and float_mv > 0:
        amt_today = safe_float(snap.get("amount"))
        if amt_today:
            turnover_today = amt_today / float_mv
    feats = {
        "code": code, "name": name,
        "board": market_rules.board_of(code),
        "is_st": bool(is_st),
        "price": price,
        "pre_close": pre_close,
        "change_pct": change_pct,
        "open": open_px,
        "open_gap": open_gap,
        "auction_gap": change_pct,
        "auction_vol_ratio": vol_ratio,
        "strength": safe_float(strength, 0.5),
        "float_mv": float_mv,
        "listed_days": w,
        "yesterday_limit_up": bool(y_is_limit),
        "yesterday_boards": int(boards),
        "yesterday_amount": y_amount,
        "yesterday_turnover": y_turnover,
        "yesterday_pct_chg": safe_float(y.get("pct_chg")),
        "yesterday_volume": y_vol,
        "today_volume": vol,
        "today_amount": safe_float(snap.get("amount")),
        "today_turnover": turnover_today,
        "prev_board_yesterday_up": bool(y_prev_limit),
        "vwap": _vwap(snap),
        "snapshot_ts": snap.get("timestamp"),
    }
    for key in ("price", "pre_close", "change_pct", "auction_vol_ratio",
                "yesterday_amount", "listed_days", "float_mv"):
        if feats.get(key) is None:
            missing.append(key)
    if bars and feats.get("yesterday_turnover") is None:
        missing.append("yesterday_turnover")
    feat_missing = missing + list(snap.get("_missing") or [])
    return feats, sorted(set(feat_missing))


def build_tail_features(code: str, snap: dict, bars: list[dict],
                        meta: dict | None = None, symbol_meta: dict | None = None,
                        trade_date: str | None = None) -> tuple[dict, list[str]]:
    """尾盘 14:30 策略特征（T-1 日线 + T 日 14:30 前快照/分钟聚合）。"""
    missing: list[str] = []
    meta = meta or {}
    name = snap.get("name") or meta.get("name") or ""
    is_st = is_st_name(name, snap.get("is_st") if snap.get("is_st") is not None else meta.get("is_st"))
    price = safe_float(snap.get("price") if snap.get("price") is not None else snap.get("last"))
    pre_close = safe_float(snap.get("pre_close"))
    if not pre_close or pre_close <= 0:
        pre_close = safe_float(bars[-1].get("close")) if bars else None
    change_pct = safe_float(snap.get("change_pct"))
    if change_pct is None and price and pre_close and pre_close > 0:
        change_pct = price / pre_close - 1.0
    open_px = safe_float(snap.get("open"))
    ret_30m = safe_float(snap.get("ret_30m"))
    ret_30m_source = "minute"
    if ret_30m is None:
        ret_30m_source = "open_proxy"
        if price is not None and open_px and open_px > 0:
            ret_30m = price / open_px - 1.0
    high = safe_float(snap.get("high"))
    low = safe_float(snap.get("low"))
    vwap = _vwap(snap)
    above_vwap = None
    vwap_premium = None
    if price is not None and vwap and vwap > 0:
        vwap_premium = price / vwap - 1.0
        above_vwap = price >= vwap
    drawdown = None
    if high and high > 0 and price is not None:
        drawdown = max(0.0, (high - price) / high)
    float_mv = safe_float(snap.get("float_mv")) or safe_float(meta.get("float_mv"))
    volume = safe_float(snap.get("volume"))
    amount = safe_float(snap.get("amount"))
    turnover = safe_float(snap.get("turnover"))
    if turnover is None and float_mv and float_mv > 0 and amount:
        turnover = amount / float_mv
    volume_ratio = safe_float(snap.get("volume_ratio"))
    if volume_ratio is None and volume and bars:
        # 14:30 已交易 210/240 分钟，用时间折算的 5 日均量做近似
        vols = [safe_float(b.get("volume"), 0.0) for b in bars[-5:]]
        vols = [v for v in vols if v and v > 0]
        if vols:
            avg5 = sum(vols) / len(vols)
            if avg5 > 0:
                volume_ratio = (volume / (avg5 * 210.0 / 240.0))
    up_px, _ = market_rules.limit_prices(code, pre_close, is_st) if pre_close else (None, None)
    is_limit_up = bool(up_px and price is not None and price >= up_px - 0.005)
    listed = listed_days(code, trade_date or (bars[-1].get("trade_date") if bars else ""), meta, symbol_meta)
    # 近 5 日日均成交额（用于流动性/活跃度）
    avg5_amt = None
    amts = [safe_float(b.get("amount"), 0.0) for b in bars[-5:]]
    amts = [a for a in amts if a and a > 0]
    if amts:
        avg5_amt = sum(amts) / len(amts)
    feats = {
        "code": code, "name": name,
        "board": market_rules.board_of(code),
        "is_st": bool(is_st),
        "price": price,
        "pre_close": pre_close,
        "open": open_px,
        "high": high,
        "low": low,
        "change_pct": change_pct,
        "pct_chg": change_pct,
        "intraday_ret_30m": ret_30m,
        "ret_30m_source": ret_30m_source,
        "volume_ratio": volume_ratio,
        "vwap": vwap,
        "above_vwap": above_vwap,
        "vwap_premium": vwap_premium,
        "drawdown_from_high": drawdown,
        "float_mv": float_mv,
        "listed_days": listed,
        "amount": amount,
        "today_amount": amount,
        "volume": volume,
        "turnover": turnover,
        "avg5_amount": avg5_amt,
        "is_limit_up": is_limit_up,
        "limit_up_price": up_px,
    }
    for key in ("price", "pre_close", "change_pct", "volume_ratio", "amount",
                "float_mv", "listed_days", "vwap"):
        if feats.get(key) is None:
            missing.append(key)
    feat_missing = missing + list(snap.get("_missing") or [])
    return feats, sorted(set(feat_missing))


def load_adj_bars(codes: list[str], before_date: str, lookback: int = 130,
                  tdx_db: str | Path | None = None) -> dict[str, list[dict]]:
    """读取 before_date 之前（严格 <）最近 lookback 根前复权日线（波段技术指标用）。"""
    p = Path(tdx_db) if tdx_db else TDX_DB
    if not p.exists() or not codes or not before_date:
        return {}
    conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=15)
    try:
        dates = [r[0] for r in conn.execute(
            "SELECT DISTINCT trade_date FROM daily_adj WHERE trade_date < ? "
            "ORDER BY trade_date DESC LIMIT ?", (before_date, int(lookback)))]
        if not dates:
            return {}
        out: dict[str, list[dict]] = {}
        for i in range(0, len(codes), 300):
            chunk = codes[i:i + 300]
            q = (
                "SELECT code, trade_date, open, high, low, close, volume, amount FROM daily_adj "
                "WHERE trade_date IN (" + ",".join("?" * len(dates)) +
                ") AND code IN (" + ",".join("?" * len(chunk)) + ") "
                "ORDER BY code, trade_date"
            )
            for r in conn.execute(q, (*dates, *chunk)):
                out.setdefault(r[0], []).append({
                    "trade_date": r[1], "open": safe_float(r[2]), "high": safe_float(r[3]),
                    "low": safe_float(r[4]), "close": safe_float(r[5]),
                    "volume": safe_float(r[6], 0.0), "amount": safe_float(r[7], 0.0),
                })
        return out
    except sqlite3.Error:
        return {}
    finally:
        conn.close()


def _rsi14(closes: list[float]) -> float | None:
    if len(closes) < 15:
        return None
    diffs = [closes[i] - closes[i - 1] for i in range(len(closes) - 14, len(closes))]
    gains = [d for d in diffs if d > 0]
    losses = [-d for d in diffs if d < 0]
    avg_gain = sum(gains) / 14.0
    avg_loss = sum(losses) / 14.0
    if avg_loss <= 0:
        return 100.0 if avg_gain > 0 else 50.0
    return 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)


def build_swing_features(code: str, snap: dict, adj_bars: list[dict],
                         meta: dict | None = None, symbol_meta: dict | None = None,
                         trade_date: str | None = None) -> tuple[dict, list[str]]:
    """波段选股特征：前复权 T-1 历史（严格 < trade_date）+ 当日快照，计算均线/趋势/回撤/RSI/量能。"""
    meta = meta or {}
    missing: list[str] = []
    name = snap.get("name") or meta.get("name") or ""
    is_st = is_st_name(name, snap.get("is_st") if snap.get("is_st") is not None else meta.get("is_st"))
    price = safe_float(snap.get("price") if snap.get("price") is not None else snap.get("last"))
    bars = list(adj_bars[-140:])
    hist_bars = len(bars)
    if price is not None and price > 0:
        today_bar = {
            "trade_date": trade_date or "today",
            "open": safe_float(snap.get("open")) or price,
            "high": safe_float(snap.get("high")) or price,
            "low": safe_float(snap.get("low")) or price,
            "close": price,
            "volume": safe_float(snap.get("volume"), 0.0) or 0.0,
            "amount": safe_float(snap.get("amount"), 0.0) or 0.0,
        }
        bars.append(today_bar)
    closes = [b["close"] for b in bars if b.get("close") and b["close"] > 0]
    highs = [b["high"] if b.get("high") else b.get("close") for b in bars if b.get("close")]
    vols = [safe_float(b.get("volume"), 0.0) or 0.0 for b in bars]
    amts = [safe_float(b.get("amount"), 0.0) or 0.0 for b in bars]
    pre_close = safe_float(snap.get("pre_close"))
    if not pre_close or pre_close <= 0:
        pre_close = bars[-2]["close"] if len(bars) >= 2 and bars[-2].get("close") else None
    change_pct = safe_float(snap.get("change_pct"))
    if change_pct is None and price and pre_close and pre_close > 0:
        change_pct = price / pre_close - 1.0
    ma20 = ma60 = ma20_slope = ret60 = ret5 = drawdown20 = rsi14 = vol_ratio = avg_amt20 = None
    if len(closes) >= 60:
        ma20 = sum(closes[-20:]) / 20.0
        ma60 = sum(closes[-60:]) / 60.0
        if len(closes) >= 65:
            ma20_prev = sum(closes[-25:-5]) / 20.0
            if ma20_prev > 0:
                ma20_slope = ma20 / ma20_prev - 1.0
        if len(closes) >= 61:
            ret60 = price / closes[-61] - 1.0 if price and closes[-61] else None
        if len(closes) >= 6:
            ret5 = price / closes[-6] - 1.0 if price and closes[-6] else None
        recent_high = max([h for h in highs[-20:] if h] or [price or 0.0])
        if recent_high and recent_high > 0 and price is not None:
            drawdown20 = max(0.0, (recent_high - price) / recent_high)
        rsi14 = _rsi14(closes)
        amts20 = [a for a in amts[-20:] if a and a > 0]
        if amts20:
            avg_amt20 = sum(amts20) / len(amts20)
        if len(vols) >= 6:
            prev5 = [v for v in vols[-6:-1] if v and v > 0]
            if prev5 and vols[-1] and vols[-1] > 0:
                vol_ratio = vols[-1] / (sum(prev5) / len(prev5))
    float_mv = safe_float(snap.get("float_mv")) or safe_float(meta.get("float_mv"))
    listed = listed_days(code, trade_date or "", meta, symbol_meta)
    up_px, _ = market_rules.limit_prices(code, pre_close, is_st) if pre_close else (None, None)
    is_limit_up = bool(up_px and price is not None and price >= up_px - 0.005)
    feats = {
        "code": code, "name": name, "board": market_rules.board_of(code),
        "is_st": bool(is_st), "price": price, "pre_close": pre_close,
        "change_pct": change_pct, "is_limit_up": is_limit_up,
        "history_bars": hist_bars + (1 if price else 0),
        "ma20": ma20, "ma60": ma60, "ma20_slope": ma20_slope,
        "close_above_ma20": bool(ma20 and price and price >= ma20),
        "ma20_above_ma60": bool(ma20 and ma60 and ma20 >= ma60),
        "distance_ma20": (price / ma20 - 1.0) if (ma20 and price) else None,
        "ret_60": ret60, "ret_5": ret5, "drawdown_20": drawdown20,
        "rsi14": rsi14, "vol_ratio": vol_ratio, "avg_amount_20": avg_amt20,
        "float_mv": float_mv, "listed_days": listed,
        "snapshot_ts": snap.get("timestamp"),
    }
    for key in ("price", "ma20", "ma60", "ret_60", "ret_5", "drawdown_20",
                "rsi14", "vol_ratio", "avg_amount_20", "float_mv", "listed_days"):
        if feats.get(key) is None:
            missing.append(key)
    if feats["history_bars"] < 65:
        missing.append("history_bars")
    feat_missing = missing + list(snap.get("_missing") or [])
    return feats, sorted(set(feat_missing))


# ---------- 腾讯快照规范化 ----------

def normalize_tencent_quote(code: str, f: list) -> dict:
    """把 qt.gtimg.cn 字段数组转成统一快照；字段索引见既有 fundamentals_fetch。"""
    price = safe_float(f[3], 0.0)
    pre_close = safe_float(f[4], 0.0)
    open_px = safe_float(f[5], 0.0)
    volume_hand = safe_float(f[6], 0.0)
    high = safe_float(f[33], 0.0)
    low = safe_float(f[34], 0.0)
    amount_wan = safe_float(f[37], 0.0)
    turnover_pct = safe_float(f[38], 0.0)
    float_mv_yi = safe_float(f[44], 0.0)
    total_mv_yi = safe_float(f[45], 0.0)
    ts = str(f[30]) if len(f) > 30 else ""
    volume = (volume_hand or 0.0) * 100.0
    amount = (amount_wan or 0.0) * 10000.0
    float_mv = (float_mv_yi or 0.0) * 1e8
    row = {
        "code": code,
        "name": f[1] if len(f) > 1 else "",
        "price": price,
        "pre_close": pre_close,
        "open": open_px,
        "high": high,
        "low": low,
        "volume": volume,
        "amount": amount,
        "turnover": (turnover_pct / 100.0) if turnover_pct is not None else None,
        "float_mv": float_mv if float_mv > 0 else None,
        "total_mv": (total_mv_yi * 1e8) if total_mv_yi and total_mv_yi > 0 else None,
        "change_pct": (price / pre_close - 1.0) if price and pre_close and pre_close > 0 else None,
        "vwap": (amount / volume) if volume and volume > 0 else None,
        "is_st": is_st_name(f[1] if len(f) > 1 else ""),
        "timestamp": ts,
        "data_source": "tencent_qt_batch",
    }
    return row


def fetch_live_quotes(codes: list[str]) -> dict[str, dict]:
    """实时批量快照（网络，仅由采集脚本/实盘运行调用；单测不调用此函数）。"""
    from src.algorithm import fundamentals_fetch
    raw = fundamentals_fetch._fetch_tencent_raw(list(codes))
    out = {}
    for code in codes:
        f = raw.get(code)
        if f:
            out[code] = normalize_tencent_quote(code, f)
    return out
