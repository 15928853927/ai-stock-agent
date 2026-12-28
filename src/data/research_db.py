"""
research_db.py — 投研基础数据库 (独立于 tdx.db, 默认 data/research/research.db)

表结构:
  financials    季度业绩快报/财报摘要 (来源 akshare.stock_yjbb_em)
                code, report_date(报告期), announce_date(最新公告日期, as-of 门槛),
                name, eps, revenue, revenue_yoy, net_profit_cum(累计净利润), net_profit_yoy,
                bps(每股净资产), roe, ocfps, gross_margin, industry, source, fetched_at
  name_history  带生效区间的证券曾用名 (用于历史 ST 判定; 无区间数据时不写入)
  fetch_log     抓取审计日志 (dataset, key, status, rows, message, fetched_at)

设计约束:
  - 只存外部真实来源数据, 不插值/不补造; 缺失字段存 NULL。
  - 所有表带 source + fetched_at, 便于在报告中标注数据口径。
  - as-of 查询统一以 announce_date <= as_of 为门槛 (见 src/data/asof.py)。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

import pandas as pd

BASE_DIR = Path(__file__).resolve().parents[2]
RESEARCH_DB = BASE_DIR / "data" / "research" / "research.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS financials (
    code           TEXT NOT NULL,
    report_date    TEXT NOT NULL,
    announce_date  TEXT,
    name           TEXT,
    eps            REAL,
    revenue        REAL,
    revenue_yoy    REAL,
    net_profit_cum REAL,
    net_profit_yoy REAL,
    bps            REAL,
    roe            REAL,
    ocfps          REAL,
    gross_margin   REAL,
    industry       TEXT,
    source         TEXT NOT NULL,
    fetched_at     TEXT NOT NULL,
    PRIMARY KEY (code, report_date)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_fin_announce ON financials(announce_date);
CREATE INDEX IF NOT EXISTS idx_fin_report   ON financials(report_date);

CREATE TABLE IF NOT EXISTS name_history (
    code       TEXT NOT NULL,
    name       TEXT NOT NULL,
    start_date TEXT NOT NULL,
    end_date   TEXT,
    is_st      INTEGER NOT NULL DEFAULT 0,
    source     TEXT,
    fetched_at TEXT,
    PRIMARY KEY (code, name, start_date)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS fetch_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    dataset    TEXT NOT NULL,
    key        TEXT NOT NULL,
    status     TEXT NOT NULL,
    rows       INTEGER DEFAULT 0,
    message    TEXT,
    fetched_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fetch_log_ds ON fetch_log(dataset, key);
"""

FIN_COLUMNS = [
    "code", "report_date", "announce_date", "name", "eps", "revenue",
    "revenue_yoy", "net_profit_cum", "net_profit_yoy", "bps", "roe",
    "ocfps", "gross_margin", "industry", "source", "fetched_at",
]


def connect(db_path: str | Path | None = None) -> sqlite3.Connection:
    """打开研报库 (不存在时自动创建表结构)。"""
    path = Path(db_path) if db_path else RESEARCH_DB
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def to_prefixed(code: str) -> str:
    """6 位代码 -> 带市场前缀代码 (与 tdx.db symbols.code 口径一致)。

    规则: 60/68/90 -> sh; 00/30/20 -> sz; 43/8x/92 -> bj; 无法识别返回原串。
    """
    s = str(code).strip().lower()
    if len(s) == 8 and s[:2] in ("sh", "sz", "bj") and s[2:].isdigit():
        return s
    digits = "".join(ch for ch in s if ch.isdigit())
    if len(digits) > 6:
        digits = digits[-6:]
    if len(digits) != 6:
        return s
    if digits.startswith(("60", "68", "90")):
        return "sh" + digits
    if digits.startswith(("00", "30", "20")):
        return "sz" + digits
    if digits.startswith(("43", "83", "87", "88", "92", "82", "81", "40")):
        return "bj" + digits
    return s


def fetch_done(conn: sqlite3.Connection, dataset: str, key: str) -> bool:
    """该 dataset/key 是否已有成功抓取记录 (用于断点续跑)。"""
    row = conn.execute(
        "SELECT 1 FROM fetch_log WHERE dataset = ? AND key = ? AND status = 'ok' LIMIT 1",
        (dataset, key),
    ).fetchone()
    return row is not None


def log_fetch(conn: sqlite3.Connection, dataset: str, key: str, status: str,
              rows: int = 0, message: str = "") -> None:
    conn.execute(
        "INSERT INTO fetch_log (dataset, key, status, rows, message, fetched_at) "
        "VALUES (?,?,?,?,?,?)",
        (dataset, key, status, int(rows), message[:500], now_iso()),
    )
    conn.commit()


def upsert_financials(conn: sqlite3.Connection, rows: list[dict]) -> int:
    """批量写入季度财务数据 (同一 code+report_date 覆盖更新)。返回写入条数。"""
    if not rows:
        return 0
    payload = []
    for r in rows:
        payload.append(tuple(r.get(c) for c in FIN_COLUMNS))
    conn.executemany(
        "INSERT OR REPLACE INTO financials (" + ",".join(FIN_COLUMNS) + ") "
        "VALUES (" + ",".join("?" * len(FIN_COLUMNS)) + ")",
        payload,
    )
    conn.commit()
    return len(payload)


def load_financials(conn: sqlite3.Connection, code: str | None = None,
                    report_date: str | None = None) -> pd.DataFrame:
    """读取季度财务数据 (可按代码/报告期过滤), 按代码+报告期升序。"""
    sql = "SELECT " + ",".join(FIN_COLUMNS) + " FROM financials"
    cond, params = [], []
    if code:
        cond.append("code = ?")
        params.append(code)
    if report_date:
        cond.append("report_date = ?")
        params.append(report_date)
    if cond:
        sql += " WHERE " + " AND ".join(cond)
    sql += " ORDER BY code, report_date"
    return pd.read_sql_query(sql, conn, params=params)


def latest_industry_map(conn: sqlite3.Connection, as_of: str | None = None) -> dict[str, str]:
    """每只证券最近一期非空行业分类 {code: industry}。

    as_of 给定时只取 announce_date <= as_of 的报告期 (避免用到未来报告)。
    """
    extra = ""
    params: list = []
    if as_of:
        extra = "AND f2.announce_date IS NOT NULL AND f2.announce_date <= ?"
        params = [as_of]
    sql = f"""
        SELECT code, industry FROM financials f
        WHERE industry IS NOT NULL AND industry <> ''
          AND report_date = (
              SELECT MAX(report_date) FROM financials f2
              WHERE f2.code = f.code AND f2.industry IS NOT NULL AND f2.industry <> ''
                {extra}
          )
    """
    rows = conn.execute(sql, params).fetchall()
    return {r["code"]: r["industry"] for r in rows}
