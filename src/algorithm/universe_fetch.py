"""
universe_fetch.py — 全市场小市值候选池构建

替代示例标的池(config/watchlist.json 的 small_cap_universe), 用真实数据构造候选池:
  代码池   -> 本地通达信 symbols 表 (沪深主板/创业板/科创板/北交所, 最新交易日有数据)
  行情/估值 -> 腾讯批量快照 qt.gtimg.cn (名称/现价/总市值/市净率/市盈率TTM)
  上市年限  -> 本地 tdx.db symbols.first_date
  ST/停牌   -> 名称含 ST / *ST; 现价为 0 或缺失视为停牌

筛选规则(净利润/PB/上市年限/市值升序)仍由 small_cap.filter_candidates 执行, 本模块只提供候选池。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import date, datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE_DIR))

from src.algorithm import fundamentals_fetch  # noqa: E402

TDX_DB = BASE_DIR / "data" / "tdx" / "tdx.db"
CACHE_PATH = BASE_DIR / "data" / "output" / "market_snapshot.json"
CACHE_HOURS = float(os.environ.get("MARKET_SNAPSHOT_TTL_H", "1"))

BOARDS = ("sh_main", "sz_main", "chinext", "star", "bse")


def _excluded_boards() -> set[str]:
    """读取 rules.json 中 small_cap.exclude_boards (默认排除北交所)。"""
    try:
        cfg = json.loads((BASE_DIR / "config" / "rules.json").read_text(encoding="utf-8"))
        return set(cfg.get("small_cap", {}).get("exclude_boards", []))
    except (OSError, json.JSONDecodeError):
        return set()


def _active_boards() -> tuple[str, ...]:
    excluded = _excluded_boards()
    return tuple(b for b in BOARDS if b not in excluded)


def _load_codes() -> tuple[list[tuple], str]:
    """返回 ([(code, first_date, last_date)], 参考交易日)。

    参考日取 symbols 中"最新数据证券数最多"的日期, 避免盘中当日仅少数证券有数据时
    把全市场判为停牌。
    """
    if not TDX_DB.exists():
        return [], ""
    conn = sqlite3.connect(str(TDX_DB))
    boards = _active_boards()
    if not boards:
        conn.close()
        return [], ""
    try:
        ref = conn.execute(
            "SELECT last_date FROM symbols GROUP BY last_date ORDER BY COUNT(*) DESC LIMIT 1"
        ).fetchone()
        if not ref:
            return [], ""
        ref_date = ref[0]
        rows = conn.execute(
            "SELECT code, first_date, last_date FROM symbols "
            "WHERE board IN (%s) AND last_date <= ? AND last_date >= "
            "(SELECT trade_date FROM trading_calendar ORDER BY trade_date DESC LIMIT 1 OFFSET 5)"
            % ",".join("?" * len(boards)),
            (*boards, ref_date),
        ).fetchall()
    except sqlite3.Error:
        return [], ""
    finally:
        conn.close()
    return rows, ref_date


def _is_st(name: str) -> bool:
    n = (name or "").upper().replace(" ", "")
    return "ST" in n


def _liquidity_configured() -> bool:
    try:
        cfg = json.loads((BASE_DIR / "config" / "rules.json").read_text(encoding="utf-8"))
        liq = (cfg.get("small_cap") or {}).get("liquidity_filter") or {}
        return bool(liq.get("enabled"))
    except (OSError, json.JSONDecodeError):
        return False


def _load_liquidity_metrics(codes: list[str], ref_date: str, window_days: int = 20,
                            tdx_db: str | Path | None = None) -> dict[str, dict]:
    """从本地 daily_adj 读取截至 ref_date 的近 N 个交易日日均成交额（元）。"""
    p = Path(tdx_db) if tdx_db else TDX_DB
    if not p.exists() or not codes or not ref_date:
        return {}
    try:
        conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=10)
    except sqlite3.Error:
        return {}
    try:
        dates = [r[0] for r in conn.execute(
            "SELECT DISTINCT trade_date FROM daily_adj WHERE trade_date <= ? "
            "ORDER BY trade_date DESC LIMIT ?", (ref_date, int(window_days)))]
        if not dates:
            return {}
        out: dict[str, dict] = {}
        for i in range(0, len(codes), 400):
            chunk = codes[i:i + 400]
            q = (
                "SELECT code, AVG(amount), COUNT(amount) FROM daily_adj "
                f"WHERE trade_date IN ({','.join('?' * len(dates))}) "
                f"AND code IN ({','.join('?' * len(chunk))}) GROUP BY code"
            )
            for code, avg_amt, n in conn.execute(q, (*dates, *chunk)):
                if avg_amt is not None and n:
                    out[code] = {"avg_amount": float(avg_amt), "days": int(n)}
        return out
    except sqlite3.Error:
        return {}
    finally:
        conn.close()


def _build_from_tencent(codes_with_first: list[tuple], ref_date: str) -> list[dict]:
    codes = [c for c, _, _ in codes_with_first]
    info = {c: (f, l) for c, f, l in codes_with_first}
    raw = fundamentals_fetch._fetch_tencent_raw(codes)
    try:
        liq_cfg = (json.loads((BASE_DIR / "config" / "rules.json").read_text(encoding="utf-8"))
                   .get("small_cap") or {}).get("liquidity_filter") or {}
    except (OSError, json.JSONDecodeError):
        liq_cfg = {}
    liq_window = int(liq_cfg.get("window_days", 20))
    liq_metrics = _load_liquidity_metrics(codes, ref_date, window_days=liq_window)

    today = date.today()
    stocks = []
    for code in codes:
        f = raw.get(code)
        if not f:
            continue
        first_date, last_date = info[code]
        name = f[1]
        price = fundamentals_fetch._f(f[3]) or 0.0
        pe = fundamentals_fetch._f(f[39])
        pb = fundamentals_fetch._f(f[46])
        total_mv_yi = fundamentals_fetch._f(f[45])
        float_mv_yi = fundamentals_fetch._f(f[44])
        if pb is None or not total_mv_yi:
            continue
        market_cap = total_mv_yi * 1e8
        float_mv = (float_mv_yi * 1e8) if float_mv_yi else None
        liq = liq_metrics.get(code) or {}
        avg_amount = liq.get("avg_amount")
        avg_turnover = (
            (avg_amount / float_mv)
            if (avg_amount is not None and float_mv and float_mv > 0) else None
        )
        try:
            listed_years = round((today - date.fromisoformat(first_date)).days / 365.0, 1)
        except (TypeError, ValueError):
            listed_years = 0.0
        stocks.append({
            "code": code,
            "name": name,
            "last": price,
            "net_profit_ttm": (market_cap / pe) if (pe and pe > 0) else 0.0,
            "pb": pb,
            "listed_years": listed_years,
            "market_cap": market_cap,
            "float_mv": float_mv,
            "avg_amount_20d": avg_amount,
            "avg_turnover_20d": avg_turnover,
            "liquidity_days": liq.get("days", 0),
            "is_st": _is_st(name),
            "is_suspended": price <= 0 or last_date < ref_date,
            "fund_source": "realtime_tencent",
        })
    return stocks


def _read_cache() -> tuple[list[dict], dict] | tuple[None, None]:
    if not CACHE_PATH.exists():
        return None, None
    try:
        obj = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        ts = datetime.fromisoformat(obj["fetched_at"])
        if (datetime.now() - ts).total_seconds() / 3600 <= CACHE_HOURS:
            cached_stocks = obj["stocks"]
            # 旧版缓存无流动性字段时强制重建，避免带病复用旧快照
            if cached_stocks and _liquidity_configured() and "avg_amount_20d" not in cached_stocks[0]:
                return None, None
            return cached_stocks, {"fetched_at": obj["fetched_at"], "from_cache": True,
                                   "total": obj.get("total", len(cached_stocks)),
                                   "ref_trade_date": obj.get("ref_trade_date"),
                                   "excluded_boards": obj.get("excluded_boards") or []}
    except (KeyError, ValueError, json.JSONDecodeError):
        pass
    return None, None


def build_universe(force: bool = False) -> tuple[list[dict], dict]:
    """构建全市场候选池。返回 (stocks, meta)。stocks 与小市值筛选所需字段一致。"""
    if not force:
        cached, meta = _read_cache()
        if cached:
            return cached, meta

    pairs, ref_date = _load_codes()
    if not pairs:
        return [], {"error": "本地通达信库无证券列表", "total": 0}

    stocks = _build_from_tencent(pairs, ref_date)
    meta = {
        "total": len(stocks),
        "requested": len(pairs),
        "ref_trade_date": ref_date,
        "fetched_at": datetime.now().isoformat(timespec="seconds"),
        "from_cache": False,
        "excluded_boards": sorted(_excluded_boards()),
        "source": "tencent_qt_batch + tdx_symbols",
    }
    if stocks:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        CACHE_PATH.write_text(
            json.dumps({"fetched_at": meta["fetched_at"], "ref_trade_date": meta["ref_trade_date"],
                        "excluded_boards": meta["excluded_boards"],
                        "total": len(stocks), "stocks": stocks},
                       ensure_ascii=False),
            encoding="utf-8",
        )
    return stocks, meta


if __name__ == "__main__":
    data, m = build_universe()
    print(json.dumps(m, ensure_ascii=False, indent=2))
    data.sort(key=lambda x: x.get("market_cap", 0))
    print(f"\n{'代码':10} {'名称':10} {'市值(亿)':>10} {'PB':>6}  {'净利TTM(亿)':>12} ST 停牌")
    for s in data[:15]:
        print(f"{s['code']:10} {s['name']:10} {s['market_cap'] / 1e8:10.1f} {s['pb']:6.2f} "
              f"{s['net_profit_ttm'] / 1e8:12.2f} {'Y' if s['is_st'] else 'N':>2} "
              f"{'Y' if s['is_suspended'] else 'N':>2}")
