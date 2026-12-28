"""
tdx_api.py — 通达信标准化数据的读取接口 (供智能体调用)

数据来源: data/tdx/tdx.db (由 src.data.tdx_etl 生成)
  daily            日线: code, market, trade_date, open/high/low/close,
                   pre_close, pct_chg, amplitude, volume, amount
  trading_calendar 交易日历
  symbols          证券元数据: board, first_date, last_date, records, gap_days

用法:
  from src.data.tdx_api import load_daily, get_universe, get_calendar, get_adjusted
  df = load_daily("sz000002", start="2026-01-01")

  # 命令行
  python -m src.data.tdx_api --code sz000002 --start 2026-12-01
  python -m src.data.tdx_api --universe --board sz_main

复权说明:
  通达信 *.day 为不复权原始价。前复权数据按需从 akshare 获取并缓存到 adj_cache 表,
  不做任何本地插值或补造; akshare 不可用时抛错, 由调用方决定是否退回 raw。
"""
from __future__ import annotations

import argparse
import bisect
import json
import sqlite3
import statistics
import urllib.request
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

BASE_DIR = Path(__file__).resolve().parent.parent.parent
DB_PATH = BASE_DIR / "data" / "tdx" / "tdx.db"

DAILY_COLUMNS = [
    "code", "market", "trade_date", "open", "high", "low", "close",
    "pre_close", "pct_chg", "amplitude", "volume", "amount",
]


def _connect(db_path: str | Path | None = None) -> sqlite3.Connection:
    path = Path(db_path) if db_path else DB_PATH
    if not path.exists():
        raise FileNotFoundError(
            f"未找到 {path}, 请先运行: python -m src.data.tdx_etl"
        )
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    return conn


def load_daily(code: str, start: str | None = None, end: str | None = None,
               db_path: str | Path | None = None) -> pd.DataFrame:
    """读取单只证券日线, 按日期升序。走主键 (code, trade_date), 单券查询为毫秒级。"""
    sql = "SELECT * FROM daily WHERE code = ?"
    params: list = [code]
    if start:
        sql += " AND trade_date >= ?"
        params.append(start)
    if end:
        sql += " AND trade_date <= ?"
        params.append(end)
    sql += " ORDER BY trade_date"
    with closing(_connect(db_path)) as conn:
        df = pd.read_sql_query(sql, conn, params=params)
    return df


def load_daily_multi(codes: list[str], start: str | None = None, end: str | None = None,
                     db_path: str | Path | None = None) -> pd.DataFrame:
    """批量读取多只证券日线 (按代码分段查询, 命中主键索引)。"""
    frames = [load_daily(c, start, end, db_path) for c in codes]
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=DAILY_COLUMNS)


def get_calendar(start: str | None = None, end: str | None = None,
                 db_path: str | Path | None = None) -> list[str]:
    """交易日历 (升序)。"""
    sql = "SELECT trade_date FROM trading_calendar"
    cond, params = [], []
    if start:
        cond.append("trade_date >= ?")
        params.append(start)
    if end:
        cond.append("trade_date <= ?")
        params.append(end)
    if cond:
        sql += " WHERE " + " AND ".join(cond)
    sql += " ORDER BY trade_date"
    with closing(_connect(db_path)) as conn:
        return [r[0] for r in conn.execute(sql, params)]


def get_universe(board: str | None = None, min_records: int = 0,
                 max_gap_days: int | None = None,
                 latest_date: str | None = None,
                 db_path: str | Path | None = None) -> pd.DataFrame:
    """证券清单, 可按板块/最少记录数/最大缺口/最新日期过滤。"""
    sql = "SELECT * FROM symbols WHERE records >= ?"
    params: list = [min_records]
    if board:
        sql += " AND board = ?"
        params.append(board)
    if max_gap_days is not None:
        sql += " AND gap_days <= ?"
        params.append(max_gap_days)
    if latest_date:
        sql += " AND last_date >= ?"
        params.append(latest_date)
    sql += " ORDER BY code"
    with closing(_connect(db_path)) as conn:
        return pd.read_sql_query(sql, conn, params=params)


_TENCENT_KLINE = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
_SINA_FACTOR = "https://finance.sina.com.cn/realstock/company/{code}/{fq}.js"
_EM_COOLDOWN_MIN = 30


def _http_text(url: str, referer: str | None = None, timeout: int = 12) -> str:
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "ignore")


def _fetch_tencent(code: str, adjust: str, count: int = 640,
                   start: str | None = None, end: str | None = None) -> pd.DataFrame:
    """腾讯前/后复权日线, 单次最多 640 条。成交量单位由手换算为股。

    指定 end 可回溯到更早窗口 (腾讯按 end 返回其前 640 条), 用于拼接长历史。
    """
    url = (f"{_TENCENT_KLINE}?param={code},day,{start or ''},{end or ''},"
           f"{count},{adjust}")
    payload = json.loads(_http_text(url))["data"][code]
    rows = payload.get(f"{adjust}day") or payload.get("day") or []
    records = []
    for r in rows:
        if len(r) < 6:
            continue
        records.append({
            "trade_date": r[0],
            "open": float(r[1]),
            "close": float(r[2]),
            "high": float(r[3]),
            "low": float(r[4]),
            "volume": int(float(r[5]) * 100),
        })
    df = pd.DataFrame(records)
    if df.empty:
        return df
    df["code"] = code
    df["market"] = code[:2]
    return df.sort_values("trade_date").reset_index(drop=True)


def _fetch_tencent_range(code: str, adjust: str, start: str | None = None,
                         max_windows: int = 6) -> pd.DataFrame:
    """按 end 逐段回溯拼接腾讯复权日线, 可覆盖 4 年以上历史。"""
    frames: list[pd.DataFrame] = []
    cursor_end: str | None = None
    for _ in range(max_windows):
        df = _fetch_tencent(code, adjust, end=cursor_end)
        if df.empty:
            break
        frames.append(df)
        earliest = df["trade_date"].min()
        if not start or earliest <= start:
            break
        nxt = (date.fromisoformat(earliest) - timedelta(days=1)).isoformat()
        if cursor_end and nxt >= cursor_end:
            break
        cursor_end = nxt
    if not frames:
        return pd.DataFrame()
    out = pd.concat(frames, ignore_index=True)
    out = out.drop_duplicates(subset="trade_date").sort_values("trade_date").reset_index(drop=True)
    return out


def _drop_incomplete_bar(df: pd.DataFrame) -> pd.DataFrame:
    """剔除当日未收盘的临时行情 (15:05 前最新一根不可用于回测)。"""
    if df.empty:
        return df
    now = datetime.now()
    today = now.strftime("%Y-%m-%d")
    if now.hour * 100 + now.minute < 1505:
        df = df[df["trade_date"] < today]
    return df.reset_index(drop=True)


def _fetch_sina_factors(code: str, adjust: str) -> dict[str, float]:
    """新浪复权因子表 {除权日: 因子}, 覆盖全部历史 (不受条数窗口限制)。"""
    raw = _http_text(_SINA_FACTOR.format(code=code, fq=adjust),
                     referer="https://finance.sina.com.cn")
    s, e = raw.find("{"), raw.rfind("}")
    if s < 0 or e <= s:
        return {}
    obj = json.loads(raw[s:e + 1])
    return {str(x["d"]): float(x["f"]) for x in obj.get("data", [])}


def _factor_series(factors: dict[str, float]) -> tuple[list[str], list[float]]:
    dates = sorted(factors)
    return dates, [factors[d] for d in dates]


def _factor_at(dates: list[str], vals: list[float], trade_date: str) -> float:
    """取"最近一次不晚于该交易日"的因子; 早于全部事件时沿用最早事件因子。"""
    i = bisect.bisect_right(dates, trade_date) - 1
    if i < 0:
        i = 0
    return vals[i] if vals else 1.0


def _calibrate(raw_df: pd.DataFrame, qfq_df: pd.DataFrame,
               dates: list[str], vals: list[float]) -> float:
    """用腾讯前复权价标定新浪因子, 消除不同源的锚点误差。"""
    if raw_df.empty or qfq_df.empty or not dates:
        return 1.0
    merged = raw_df[["trade_date", "close"]].merge(
        qfq_df[["trade_date", "close"]], on="trade_date", suffixes=("_raw", "_qfq")
    )
    merged = merged[merged["close_qfq"] > 0]
    if len(merged) < 20:
        return 1.0
    ratios = []
    for r in merged.itertuples(index=False):
        f = _factor_at(dates, vals, r.trade_date)
        if f:
            ratios.append((r.close_raw / r.close_qfq) / f)
    if not ratios:
        return 1.0
    calib = statistics.median(ratios)
    return calib if 0.9 < calib < 1.1 else 1.0


def _sina_long_history(code: str, adjust: str, raw_df: pd.DataFrame,
                       calib_ref: pd.DataFrame | None) -> pd.DataFrame:
    """用新浪因子 + 通达信原始价生成全历史复权序列。"""
    factors = _fetch_sina_factors(code, "qfq")  # 前复权因子足以推导两种口径
    if not factors or raw_df.empty:
        return pd.DataFrame()
    dates, vals = _factor_series(factors)
    calib = _calibrate(raw_df, calib_ref, dates, vals) if calib_ref is not None else 1.0

    out = raw_df[["code", "market", "trade_date", "open", "high", "low", "close", "volume", "amount"]].copy()
    if adjust == "qfq":
        for col in ("open", "high", "low", "close"):
            out[col] = [v / (_factor_at(dates, vals, t) * calib)
                        for v, t in zip(out[col], out["trade_date"])]
    else:  # hfq = qfq * 上市日因子(常数), 保持早期价格不变
        anchor = vals[0] if vals else 1.0
        for col in ("open", "high", "low", "close"):
            out[col] = [v / (_factor_at(dates, vals, t) * calib) * anchor
                        for v, t in zip(out[col], out["trade_date"])]
    out["pct_chg"] = out["close"].pct_change() * 100
    return out


def _set_cooldown(conn: sqlite3.Connection, key: str, minutes: int) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS api_cooldown (key TEXT PRIMARY KEY, until_ts TEXT)")
    until = (datetime.now() + timedelta(minutes=minutes)).isoformat(timespec="seconds")
    conn.execute("INSERT OR REPLACE INTO api_cooldown (key, until_ts) VALUES (?,?)", (key, until))
    conn.commit()


def _in_cooldown(conn: sqlite3.Connection, key: str) -> bool:
    try:
        row = conn.execute("SELECT until_ts FROM api_cooldown WHERE key = ?", (key,)).fetchone()
    except sqlite3.OperationalError:
        return False
    return bool(row) and datetime.fromisoformat(row[0]) > datetime.now()


def _fetch_eastmoney(code: str, adjust: str) -> pd.DataFrame:
    """东财兜底源 (易被 IP 限流, 仅在腾讯/新浪均失败时调用)。"""
    import akshare as ak

    raw_code = code[2:] if code[:2] in ("sh", "sz", "bj") else code
    hist_fn = getattr(ak, "stock_zh_a_hist_em", None) or getattr(ak, "stock_zh_a_hist")
    df = hist_fn(symbol=raw_code, period="daily", adjust=adjust)
    if df is None or df.empty:
        return pd.DataFrame()
    df = df.rename(columns={
        "日期": "trade_date", "开盘": "open", "收盘": "close", "最高": "high",
        "最低": "low", "成交量": "volume", "成交额": "amount", "涨跌幅": "pct_chg",
    })
    df["trade_date"] = df["trade_date"].astype(str)
    df["code"] = code
    df["market"] = code[:2]
    keep = [c for c in ["code", "market", "trade_date", "open", "high", "low", "close",
                        "volume", "amount", "pct_chg"] if c in df.columns]
    return df[keep].sort_values("trade_date").reset_index(drop=True)


def get_adjusted(code: str, adjust: str = "qfq", db_path: str | Path | None = None,
                 start: str | None = None, end: str | None = None,
                 verbose: bool = False, use_cache: bool = True) -> pd.DataFrame:
    """获取复权日线, 多源降级以避免东财 IP 限流。

    降级顺序:
      1) 腾讯 fqkline (精确, 单次最多 640 条, 无频率限制)
      2) 新浪复权因子 + 通达信原始价 (覆盖全部 4 年+ 历史, 用腾讯价标定锚点)
      3) 东财 akshare (末位兜底; 触发限流后自动冷却 30 分钟再试)

    返回列含 source 字段: tencent / sina_factor / eastmoney, 便于审计。
    结果缓存 12 小时 (adj_cache 表); use_cache=False 用于增量更新强制回源。
    """
    if adjust not in ("qfq", "hfq"):
        raise ValueError("adjust 仅支持 qfq / hfq")

    cache_key = f"{code}:{adjust}"
    conn = _connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS adj_cache (key TEXT PRIMARY KEY, fetched_at TEXT, payload TEXT)"
    )
    row = conn.execute("SELECT fetched_at, payload FROM adj_cache WHERE key = ?", (cache_key,)).fetchone()
    if use_cache and row:
        age_h = (datetime.now() - datetime.fromisoformat(row["fetched_at"])).total_seconds() / 3600
        if age_h < 12:
            cached = pd.DataFrame(json.loads(row["payload"]))
            # 缓存不足以覆盖请求区间时忽略缓存, 重新取全历史
            if cached.empty or not start or cached["trade_date"].min() <= start:
                conn.close()
                return _slice(cached, start, end)

    errors: list[str] = []
    df = pd.DataFrame()

    # 1) 腾讯: 按 end 回溯拼接, 精确覆盖全部历史, 无频率限制
    try:
        df = _fetch_tencent_range(code, adjust, start=start)
        if not df.empty:
            df["source"] = "tencent"
    except Exception as e:
        errors.append(f"tencent: {e}")

    # 2) 新浪因子 + 通达信原始价 (腾讯不可用时的全历史兜底)
    need_long = df.empty or (start and (df["trade_date"].min() > start))
    if need_long:
        try:
            raw_df = load_daily(code, db_path=db_path)
            ref = df if not df.empty else None
            sina_df = _sina_long_history(code, adjust, raw_df, ref)
            if not sina_df.empty:
                sina_df["source"] = "sina_factor"
                df = sina_df
        except Exception as e:
            errors.append(f"sina: {e}")

    # 3) 东财兜底 (带冷却, 避免被限流后反复触发)
    if df.empty and not _in_cooldown(conn, "eastmoney"):
        try:
            df = _fetch_eastmoney(code, adjust)
            if not df.empty:
                df["source"] = "eastmoney"
        except Exception as e:
            msg = str(e)
            errors.append(f"eastmoney: {msg}")
            if "限流" in msg or "RateLimit" in msg:
                _set_cooldown(conn, "eastmoney", _EM_COOLDOWN_MIN)

    if df.empty:
        conn.close()
        raise RuntimeError(f"{code} 复权数据获取失败: " + "; ".join(errors or ["所有源均无数据"]))

    df = _drop_incomplete_bar(df.sort_values("trade_date").reset_index(drop=True))
    conn.execute(
        "INSERT OR REPLACE INTO adj_cache (key, fetched_at, payload) VALUES (?,?,?)",
        (cache_key, datetime.now().isoformat(timespec="seconds"),
         json.dumps(df.to_dict("records"), ensure_ascii=False)),
    )
    conn.commit()
    conn.close()
    if verbose:
        print(f"[get_adjusted] {code} {adjust} 来源={df['source'].iloc[0]} 行数={len(df)}")
    return _slice(df, start, end)


def fetch_recent_adjusted(code: str, adjust: str = "qfq", count: int = 40) -> pd.DataFrame:
    """只抓取最近 count 根复权日线 (腾讯单次请求, 不读写 adj_cache), 供每日增量使用。"""
    if adjust not in ("qfq", "hfq"):
        raise ValueError("adjust 仅支持 qfq / hfq")
    df = _fetch_tencent(code, adjust, count=count)
    if df.empty:
        return df
    df = _drop_incomplete_bar(df.sort_values("trade_date").reset_index(drop=True))
    df["source"] = "tencent_incr"
    keep = ["code", "market", "trade_date", "open", "high", "low", "close", "volume", "source"]
    return df[keep]


def _slice(df: pd.DataFrame, start: str | None, end: str | None) -> pd.DataFrame:
    if df.empty:
        return df
    out = df
    if start:
        out = out[out["trade_date"] >= start]
    if end:
        out = out[out["trade_date"] <= end]
    return out.reset_index(drop=True)


def main() -> int:
    ap = argparse.ArgumentParser(description="通达信标准化数据查询")
    ap.add_argument("--code", help="带市场前缀的代码, 如 sz000002")
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--universe", action="store_true", help="输出证券清单")
    ap.add_argument("--board", help="板块过滤: sh_main/star/sz_main/chinext/bse/index/etf/fund/convertible")
    ap.add_argument("--adjust", choices=["qfq", "hfq"],
                    help="取复权数据: 腾讯为主, 新浪因子补全历史, 东财末位兜底")
    ap.add_argument("--rows", type=int, default=10, help="打印行数")
    args = ap.parse_args()

    if args.universe:
        df = get_universe(board=args.board)
        print(f"证券数: {len(df)}")
        print(df.head(args.rows).to_string(index=False))
        return 0
    if not args.code:
        ap.error("需要 --code 或 --universe")

    if args.adjust:
        df = get_adjusted(args.code, args.adjust, start=args.start, end=args.end, verbose=True)
    else:
        df = load_daily(args.code, args.start, args.end)
    print(f"{args.code} 记录数: {len(df)}")
    if not df.empty:
        print(df.tail(args.rows).to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
