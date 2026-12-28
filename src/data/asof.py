"""
asof.py — 时点 (as-of) 数据访问层, 防止回测/研究中的前视偏差 (look-ahead)

核心规则:
  1) 财务数据只使用 announce_date(公告日期) <= as_of 的记录 (公告日缺失视为不可用);
  2) 行情数据只使用 trade_date <= as_of 的记录;
  3) 行业分类/ST 判定均取 as_of 当日可得的最新信息;
  4) 任何字段缺失返回 None 并标注状态, 不做插值或补造。

数据源:
  - 研报库 data/research/research.db (financials / name_history)
  - 行情库 data/tdx/tdx.db (daily / daily_adj / symbols)

用法:
  from src.data import asof
  row = asof.get_fundamentals_asof("sz000002", "2024-06-30", price=7.5)
  tr = asof.asof_tradable("sz000002", "2024-06-28")
"""
from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pandas as pd

from src.data import market_rules, research_db
from src.data.tdx_api import DB_PATH as TDX_DB

BASE_DIR = Path(__file__).resolve().parents[2]
RESEARCH_DB = research_db.RESEARCH_DB

_ST_RE = re.compile(r"\*?ST", re.IGNORECASE)

FIN_FIELDS = [
    "code", "report_date", "announce_date", "name", "eps", "revenue",
    "revenue_yoy", "net_profit_cum", "net_profit_yoy", "bps", "roe",
    "ocfps", "gross_margin", "industry",
]


def _research_conn(conn: sqlite3.Connection | None = None,
                   db_path: str | Path | None = None) -> tuple[sqlite3.Connection, bool]:
    if conn is not None:
        return conn, False
    return research_db.connect(db_path or RESEARCH_DB), True


def _tdx_conn(db_path: str | Path | None = None) -> sqlite3.Connection:
    p = Path(db_path) if db_path else TDX_DB
    if not p.exists():
        raise FileNotFoundError(f"未找到行情库 {p}")
    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row
    return conn


def announced_financials(conn: sqlite3.Connection, as_of: str,
                         codes: list[str] | None = None) -> pd.DataFrame:
    """截至 as_of 已公告的季度财务记录 (按 code+report_date 升序, 含历史多期)。"""
    sql = ("SELECT " + ",".join(FIN_FIELDS) + " FROM financials "
           "WHERE announce_date IS NOT NULL AND announce_date <= ?")
    params: list = [as_of]
    if codes:
        sql += " AND code IN (" + ",".join("?" * len(codes)) + ")"
        params.extend(codes)
    sql += " ORDER BY code, report_date"
    return pd.read_sql_query(sql, conn, params=params)


def _ttm_from_map(profit_map: dict[str, float], report_date: str) -> float | None:
    """由累计净利润推导 TTM: Q4 直接用全年; 其余 = 本期 + 上年年报 - 上年同期。"""
    cur = profit_map.get(report_date)
    if cur is None:
        return None
    if report_date.endswith("12-31"):
        return float(cur)
    prev_year = int(report_date[:4]) - 1
    prev_dec = f"{prev_year}-12-31"
    prev_same = f"{prev_year}-{report_date[5:]}"
    if prev_dec not in profit_map or prev_same not in profit_map:
        return None
    return float(cur) + float(profit_map[prev_dec]) - float(profit_map[prev_same])


def ttm_net_profit(conn: sqlite3.Connection, code: str, report_date: str,
                   as_of: str) -> dict:
    """单只证券在 as_of 视角下、指定报告期的 TTM 净利润。

    返回 {"net_profit_ttm": float|None, "status": "ok"|"incomplete"|"no_data"}。
    """
    rows = conn.execute(
        "SELECT report_date, net_profit_cum FROM financials "
        "WHERE code = ? AND announce_date IS NOT NULL AND announce_date <= ? "
        "AND net_profit_cum IS NOT NULL",
        (code, as_of),
    ).fetchall()
    profit_map = {r["report_date"]: float(r["net_profit_cum"]) for r in rows}
    if report_date not in profit_map:
        return {"net_profit_ttm": None, "status": "no_data"}
    val = _ttm_from_map(profit_map, report_date)
    if val is None:
        return {"net_profit_ttm": None, "status": "incomplete"}
    return {"net_profit_ttm": val, "status": "ok"}


def get_fundamentals_asof(conn: sqlite3.Connection | None, code: str, as_of: str,
                          price: float | None = None,
                          db_path: str | Path | None = None) -> dict:
    """单只证券 as_of 时点可得的最新财务指标 (含 TTM 净利润与可选 PB 计算)。

    price 给定时计算 pb = price / bps (bps<=0 时 pb=None)。
    """
    c, close_conn = _research_conn(conn, db_path)
    try:
        row = c.execute(
            "SELECT " + ",".join(FIN_FIELDS) + " FROM financials "
            "WHERE code = ? AND announce_date IS NOT NULL AND announce_date <= ? "
            "ORDER BY report_date DESC LIMIT 1",
            (code, as_of),
        ).fetchone()
        if not row:
            return {"code": code, "as_of": as_of, "status": "no_data",
                    "report_date": None, "announce_date": None,
                    "net_profit_ttm": None, "ttm_status": "no_data",
                    "pb": None}
        out = {k: row[k] for k in FIN_FIELDS}
        out["as_of"] = as_of
        out["status"] = "ok"
        ttm = ttm_net_profit(c, code, row["report_date"], as_of)
        out["net_profit_ttm"] = ttm["net_profit_ttm"]
        out["ttm_status"] = ttm["status"]
        bps = row["bps"]
        out["pb"] = round(price / bps, 4) if (price and bps and bps > 0) else None
        return out
    finally:
        if close_conn:
            c.close()


def get_fundamentals_batch_asof(codes: list[str], as_of: str,
                                prices: dict[str, float] | None = None,
                                conn: sqlite3.Connection | None = None,
                                db_path: str | Path | None = None) -> dict[str, dict]:
    """批量版本, 复用同一连接。返回 {code: 财务指标}。"""
    c, close_conn = _research_conn(conn, db_path)
    try:
        prices = prices or {}
        return {
            code: get_fundamentals_asof(c, code, as_of, prices.get(code))
            for code in codes
        }
    finally:
        if close_conn:
            c.close()


def asof_st(conn: sqlite3.Connection | None, code: str, as_of: str,
            db_path: str | Path | None = None) -> bool | None:
    """as_of 时点该证券是否为 ST/*ST。

    优先级: name_history 带日期区间记录 -> 最近一期已公告财报中的股票简称。
    均无数据返回 None (未知), 由调用方决定保守处理方式。
    """
    c, close_conn = _research_conn(conn, db_path)
    try:
        row = c.execute(
            "SELECT is_st FROM name_history WHERE code = ? AND start_date <= ? "
            "AND (end_date IS NULL OR end_date >= ?) ORDER BY start_date DESC LIMIT 1",
            (code, as_of, as_of),
        ).fetchone()
        if row is not None:
            return bool(row["is_st"])
        fin = c.execute(
            "SELECT name FROM financials WHERE code = ? AND announce_date IS NOT NULL "
            "AND announce_date <= ? AND name IS NOT NULL AND name <> '' "
            "ORDER BY report_date DESC LIMIT 1",
            (code, as_of),
        ).fetchone()
        if fin is not None:
            return bool(_ST_RE.search(str(fin["name"])))
        return None
    finally:
        if close_conn:
            c.close()


def asof_daily(code: str, as_of: str, limit: int | None = None,
               db_path: str | Path | None = None) -> pd.DataFrame:
    """不复权日线 as-of 切片: 仅返回 trade_date <= as_of 的记录 (升序)。"""
    conn = _tdx_conn(db_path)
    try:
        sql = ("SELECT * FROM daily WHERE code = ? AND trade_date <= ? "
               "ORDER BY trade_date DESC")
        params: list = [code, as_of]
        if limit:
            sql += " LIMIT ?"
            params.append(int(limit))
        df = pd.read_sql_query(sql, conn, params=params)
        return df.sort_values("trade_date").reset_index(drop=True)
    finally:
        conn.close()


def asof_adjusted(code: str, as_of: str, adjust: str | None = None,
                  limit: int | None = None,
                  db_path: str | Path | None = None) -> pd.DataFrame:
    """复权日线 as-of 切片 (来自 daily_adj 表, 需先运行 scripts/tdx_backfill.py)。

    adjust 给定时校验入库口径是否一致; 表不存在或未回填返回空 DataFrame。
    """
    conn = _tdx_conn(db_path)
    try:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_adj'"
        ).fetchone()
        if not has_table:
            return pd.DataFrame()
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(daily_adj)")}
        fields = ["code", "trade_date", "open", "high", "low", "close", "volume",
                  "amount", "source"]
        if "adjust" in cols:
            fields.append("adjust")
        sql = (f"SELECT {','.join(fields)} FROM daily_adj "
               "WHERE code = ? AND trade_date <= ?")
        params: list = [code, as_of]
        if adjust and "adjust" in cols:
            sql += " AND adjust = ?"
            params.append(adjust)
        sql += " ORDER BY trade_date DESC"
        if limit:
            sql += " LIMIT ?"
            params.append(int(limit))
        df = pd.read_sql_query(sql, conn, params=params)
        return df.sort_values("trade_date").reset_index(drop=True)
    finally:
        conn.close()


def asof_tradable(code: str, trade_date: str, is_st: bool | None = None,
                  research_conn: sqlite3.Connection | None = None,
                  tdx_db_path: str | Path | None = None,
                  research_db_path: str | Path | None = None) -> dict:
    """判定 trade_date 当日是否可交易 (停牌/涨跌停)。

    is_st 为 None 时尝试从研报库 as-of 取名; 仍未知则按非 ST 处理并在
    st_status 标 unknown (仅影响 ST 股票的主板 5% 涨跌停判定)。
    """
    st_status = "given"
    if is_st is None:
        st = asof_st(research_conn, code, trade_date, db_path=research_db_path)
        if st is None:
            is_st = False
            st_status = "unknown"
        else:
            is_st = bool(st)
            st_status = "asof"

    conn = _tdx_conn(tdx_db_path)
    try:
        row = conn.execute(
            "SELECT trade_date, open, high, low, close, pre_close, volume "
            "FROM daily WHERE code = ? AND trade_date <= ? "
            "ORDER BY trade_date DESC LIMIT 2",
            (code, trade_date),
        ).fetchall()
    finally:
        conn.close()

    cur = row[0] if row and row[0]["trade_date"] == trade_date else None
    if cur is None:
        return {"code": code, "trade_date": trade_date, "has_row": False,
                "suspended": True, "can_buy": False, "can_sell": False,
                "reason": "当日无行情(停牌或未上市)", "is_st": is_st,
                "st_status": st_status}

    suspended = market_rules.is_suspended(cur["volume"], has_row=True)
    pre_close = cur["pre_close"]
    if pre_close is None and len(row) > 1:
        pre_close = row[1]["close"]
    flags = market_rules.detect_limit(
        code, pre_close or 0, cur["high"], cur["low"], cur["close"], is_st=is_st
    ) if pre_close else {"limit_up_price": None, "limit_down_price": None,
                         "is_limit_up": False, "is_limit_down": False}

    reason = []
    if suspended:
        reason.append("停牌/无成交")
    if flags["is_limit_up"]:
        reason.append("涨停(买入受限)")
    if flags["is_limit_down"]:
        reason.append("跌停(卖出受限)")

    return {
        "code": code,
        "trade_date": trade_date,
        "has_row": True,
        "close": cur["close"],
        "pre_close": pre_close,
        "volume": cur["volume"],
        "suspended": suspended,
        "is_st": is_st,
        "st_status": st_status,
        **flags,
        "can_buy": (not suspended) and (not flags["is_limit_up"]),
        "can_sell": (not suspended) and (not flags["is_limit_down"]),
        "reason": "；".join(reason) if reason else "正常交易",
    }
