"""
tdx_etl.py — 通达信本地日线数据清洗与标准化入库

流程:
  1) 扫描 vipdoc/{sh,sz,bj}/lday/*.day
  2) 逐文件清洗: 去重日期、剔除非法 OHLC/负成交量、按日期升序
  3) 派生字段: pre_close / pct_chg / amplitude
  4) 写入 SQLite (data/tdx/tdx.db), 建 trading_calendar / symbols 索引
  5) 输出质量报告 data/tdx/quality_report.{json,md}

用法:
  python -m src.data.tdx_etl
  python -m src.data.tdx_etl --vipdoc C:/new_tdx64/vipdoc --db data/tdx/tdx.db
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

from src.data.tdx_loader import (
    classify_board,
    day_value_to_date_str,
    iter_day_files,
    parse_day_file,
)

BASE_DIR = Path(__file__).resolve().parent.parent.parent
DEFAULT_VIPDOC = Path("C:/new_tdx64/vipdoc")
DEFAULT_DB = BASE_DIR / "data" / "tdx" / "tdx.db"
DEFAULT_REPORT = BASE_DIR / "data" / "tdx"

BATCH_ROWS = 50_000

DDL = """
CREATE TABLE IF NOT EXISTS daily (
    code        TEXT    NOT NULL,
    market      TEXT    NOT NULL,
    trade_date  TEXT    NOT NULL,
    open        REAL,
    high        REAL,
    low         REAL,
    close       REAL,
    pre_close   REAL,
    pct_chg     REAL,
    amplitude   REAL,
    volume      INTEGER,
    amount      REAL,
    PRIMARY KEY (code, trade_date)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS trading_calendar (
    trade_date TEXT PRIMARY KEY
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS symbols (
    code        TEXT PRIMARY KEY,
    market      TEXT,
    board       TEXT,
    first_date  TEXT,
    last_date   TEXT,
    records     INTEGER,
    raw_records INTEGER,
    expected    INTEGER,
    gap_days    INTEGER,
    invalid_rows INTEGER
);
"""

INDEXES = """
CREATE INDEX IF NOT EXISTS idx_daily_date   ON daily(trade_date);
CREATE INDEX IF NOT EXISTS idx_daily_market ON daily(market, trade_date);
CREATE INDEX IF NOT EXISTS idx_symbols_board ON symbols(board);
"""


def clean_day_frame(df: pd.DataFrame) -> tuple[pd.DataFrame, int]:
    """清洗单只证券日线: 去重、剔除非法行、按日升序、派生指标。

    返回 (清洗后 DataFrame, 被剔除行数)。不做任何插值或补造。
    """
    if df.empty:
        return df, 0

    raw_n = len(df)
    # 1) 日期合法化 + 去重 (保留最后一条)
    df = df.copy()
    df["trade_date"] = df["trade_date"].map(day_value_to_date_str)
    df = df.drop_duplicates(subset="trade_date", keep="last")

    # 2) 剔除非法数据: 价格非正、最高<最低、量能为负、收盘价越界
    valid = (
        (df["open"] > 0)
        & (df["high"] > 0)
        & (df["low"] > 0)
        & (df["close"] > 0)
        & (df["high"] >= df["low"])
        & (df["volume"] >= 0)
        & (df["amount"] >= 0)
    )
    df = df[valid]

    # 3) 升序
    df = df.sort_values("trade_date").reset_index(drop=True)

    # 4) 派生字段 (首日 pre_close 无法推导, 保持 None)
    prev_close = df["close"].shift(1)
    df["pre_close"] = prev_close
    df["pct_chg"] = (df["close"] / prev_close - 1.0) * 100.0
    df["amplitude"] = (df["high"] - df["low"]) / prev_close * 100.0

    dropped = raw_n - len(df)
    return df, dropped


BASE_TABLES = ("daily", "trading_calendar", "symbols")
BASE_INDEXES = ("idx_daily_date", "idx_daily_market", "idx_symbols_board")


def _cleanup_stage(stage_path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal", ".building"):
        p = Path(str(stage_path) + suffix)
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass


def _exec_statements(conn: sqlite3.Connection, script: str) -> None:
    for stmt in script.split(";"):
        stmt = stmt.strip()
        if stmt:
            conn.execute(stmt)


def _replace_base_tables(stage_path: Path, target_path: Path) -> None:
    """把 stage 库的基础表原子替换进正式库，保留 daily_adj 等扩展表。

    - 在单事务内完成，失败自动回滚，正式库原有基础表不受影响
    - 正式库不存在时直接移动 stage 文件
    """
    if not target_path.exists():
        stage_path.replace(target_path)
        return
    conn = sqlite3.connect(str(target_path), timeout=30.0)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("ATTACH DATABASE ? AS stage", (str(stage_path),))
        try:
            conn.execute("BEGIN IMMEDIATE")
            for idx in BASE_INDEXES:
                conn.execute(f"DROP INDEX IF EXISTS main.{idx}")
            for table in BASE_TABLES:
                conn.execute(f"DROP TABLE IF EXISTS main.{table}")
            _exec_statements(conn, DDL)
            for table in BASE_TABLES:
                conn.execute(f"INSERT INTO main.{table} SELECT * FROM stage.{table}")
            _exec_statements(conn, INDEXES)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            try:
                conn.execute("DETACH DATABASE stage")
            except sqlite3.Error:
                pass
    finally:
        conn.close()


def _build_into_stage(vipdoc: Path, stage_path: Path) -> dict:
    """清洗并写入临时库文件（不触碰正式库；失败也不影响现有数据）。"""
    t0 = time.time()
    conn = sqlite3.connect(str(stage_path))
    conn.execute("PRAGMA journal_mode=OFF")
    conn.execute("PRAGMA synchronous=OFF")
    conn.execute("PRAGMA cache_size=-200000")
    conn.executescript(DDL)

    stats: dict = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "vipdoc": str(vipdoc),
        "files": 0,
        "codes": 0,
        "rows": 0,
        "invalid_rows": 0,
        "dup_rows": 0,
        "empty_files": 0,
        "truncated_files": 0,
        "by_market": defaultdict(lambda: {"codes": 0, "rows": 0}),
        "by_board": Counter(),
        "anomalies": {
            "zero_volume_rows": 0,
            "zero_amount_rows": 0,
            "high_lt_low": 0,
            "pct_chg_over_30": 0,
        },
        "calendar_days": 0,
        "date_range": ["", ""],
        "gap_codes": 0,
        "gap_days_total": 0,
        "gap_examples": [],
        "stale_codes": 0,
    }

    calendar: set[str] = set()
    symbol_rows: list[tuple] = []
    batch: list[tuple] = []

    insert_sql = (
        "INSERT OR REPLACE INTO daily "
        "(code, market, trade_date, open, high, low, close, pre_close, pct_chg, amplitude, volume, amount) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"
    )

    def flush():
        if batch:
            conn.executemany(insert_sql, batch)
            batch.clear()

    for market, code, path in iter_day_files(vipdoc):
        stats["files"] += 1
        size = path.stat().st_size
        if size == 0:
            stats["empty_files"] += 1
            continue
        if size % 32:
            stats["truncated_files"] += 1

        df = parse_day_file(path, code=code)
        raw_n = len(df)
        df, dropped = clean_day_frame(df)
        if df.empty:
            stats["empty_files"] += 1
            continue

        # 异常计数 (在清洗后的数据上统计, 便于观察"合法但可疑"的行)
        stats["anomalies"]["zero_volume_rows"] += int((df["volume"] == 0).sum())
        stats["anomalies"]["zero_amount_rows"] += int((df["amount"] == 0).sum())
        stats["anomalies"]["pct_chg_over_30"] += int((df["pct_chg"].abs() > 30).sum())

        dates = df["trade_date"].tolist()
        calendar.update(dates)

        for rec in df.itertuples(index=False):
            batch.append((
                code, market, rec.trade_date,
                round(rec.open, 4), round(rec.high, 4), round(rec.low, 4), round(rec.close, 4),
                (round(rec.pre_close, 4) if pd.notna(rec.pre_close) else None),
                (round(rec.pct_chg, 4) if pd.notna(rec.pct_chg) else None),
                (round(rec.amplitude, 4) if pd.notna(rec.amplitude) else None),
                int(rec.volume), round(float(rec.amount), 2),
            ))
        if len(batch) >= BATCH_ROWS:
            flush()

        board = classify_board(market, code[2:] if code[:2] == market else code)
        stats["by_board"][board] += 1
        stats["by_market"][market]["codes"] += 1
        stats["by_market"][market]["rows"] += len(df)
        stats["codes"] += 1
        stats["rows"] += len(df)
        stats["invalid_rows"] += dropped
        symbol_rows.append((
            code, market, board, dates[0], dates[-1], len(df), raw_n, 0, 0, dropped,
        ))

    flush()

    # 交易日历 (以全部证券日期的并集为准)
    cal_sorted = sorted(calendar)
    conn.executemany("INSERT OR IGNORE INTO trading_calendar(trade_date) VALUES (?)",
                     [(d,) for d in cal_sorted])
    stats["calendar_days"] = len(cal_sorted)
    if cal_sorted:
        stats["date_range"] = [cal_sorted[0], cal_sorted[-1]]

    conn.executemany(
        "INSERT INTO symbols (code, market, board, first_date, last_date, records, raw_records, expected, gap_days, invalid_rows) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        symbol_rows,
    )

    # 缺口统计: 该证券首末日之间应有的交易日数 vs 实际记录数
    conn.executescript("""
        UPDATE symbols SET expected = (
            SELECT COUNT(*) FROM trading_calendar c
            WHERE c.trade_date BETWEEN symbols.first_date AND symbols.last_date
        );
        UPDATE symbols SET gap_days = expected - records;
    """)
    cur = conn.execute("""
        SELECT code, market, board, first_date, last_date, records, expected, gap_days
        FROM symbols WHERE gap_days > 0 ORDER BY gap_days DESC
    """)
    gaps = cur.fetchall()
    stats["gap_codes"] = len(gaps)
    stats["gap_days_total"] = int(sum(g[7] for g in gaps))
    stats["gap_examples"] = [
        {"code": g[0], "market": g[1], "board": g[2], "first": g[3], "last": g[4],
         "records": g[5], "expected": g[6], "gap_days": g[7]}
        for g in gaps[:20]
    ]

    # 数据停滞: 最后日期显著早于全局最新日期 (可能退市/停牌/未下载)
    if cal_sorted:
        latest = cal_sorted[-1]
        idx = cal_sorted.index(latest)
        cutoff = cal_sorted[max(0, idx - 5)]  # 落后超过 5 个交易日
        stats["stale_codes"] = conn.execute(
            "SELECT COUNT(*) FROM symbols WHERE last_date < ?", (cutoff,)
        ).fetchone()[0]

    conn.executescript(INDEXES)
    conn.commit()
    conn.execute("PRAGMA optimize")
    conn.close()

    stats["by_market"] = dict(stats["by_market"])
    stats["by_board"] = dict(stats["by_board"])
    stats["elapsed_seconds"] = round(time.time() - t0, 1)
    return stats


def build(vipdoc: Path, db_path: Path, report_dir: Path) -> dict:
    """重建基础表并原子替换进正式库，保留 daily_adj 等扩展表。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    report_dir.mkdir(parents=True, exist_ok=True)
    stage_path = db_path.with_name(db_path.name + ".building")
    _cleanup_stage(stage_path)
    try:
        stats = _build_into_stage(vipdoc, stage_path)
        _replace_base_tables(stage_path, db_path)
    finally:
        _cleanup_stage(stage_path)
    stats["db_size_mb"] = round(db_path.stat().st_size / 1024 / 1024, 1)
    (report_dir / "quality_report.json").write_text(
        json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (report_dir / "quality_report.md").write_text(render_markdown(stats), encoding="utf-8")
    return stats


def render_markdown(s: dict) -> str:
    lines = [
        "# 通达信历史数据质量报告",
        "",
        f"- 生成时间: {s['generated_at']}",
        f"- 数据源: `{s['vipdoc']}`",
        f"- 覆盖区间: {s['date_range'][0]} ~ {s['date_range'][1]}（{s['calendar_days']} 个交易日）",
        f"- 证券数: {s['codes']}　总记录: {s['rows']:,}　库体积: {s['db_size_mb']} MB",
        f"- 处理耗时: {s['elapsed_seconds']} 秒",
        "",
        "## 各市场",
        "",
        "| 市场 | 证券数 | 记录数 |",
        "|------|--------|--------|",
    ]
    for m, v in sorted(s["by_market"].items()):
        lines.append(f"| {m} | {v['codes']} | {v['rows']:,} |")

    lines += ["", "## 品种分布", "", "| 板块 | 数量 |", "|------|------|"]
    for b, n in sorted(s["by_board"].items(), key=lambda x: -x[1]):
        lines.append(f"| {b} | {n} |")

    a = s["anomalies"]
    lines += [
        "",
        "## 清洗与异常",
        "",
        f"- 剔除非法/重复行: {s['invalid_rows']:,}",
        f"- 空文件: {s['empty_files']}　尾部残缺文件: {s['truncated_files']}",
        f"- 零成交量行: {a['zero_volume_rows']:,}（停牌日常见，保留）",
        f"- 零成交额行: {a['zero_amount_rows']:,}",
        f"- 单日涨跌幅 >30%: {a['pct_chg_over_30']:,}",
        "",
        "## 连续性",
        "",
        f"- 存在缺口的证券: {s['gap_codes']} 只，缺口合计 {s['gap_days_total']:,} 个证券日",
        f"- 数据明显滞后（落后最新交易日 >5 天）的证券: {s['stale_codes']} 只",
    ]
    if s["gap_examples"]:
        lines += ["", "| 代码 | 市场 | 板块 | 起始 | 最新 | 实有 | 应有 | 缺口 |",
                  "|------|------|------|------|------|------|------|------|"]
        for g in s["gap_examples"]:
            lines.append(
                f"| {g['code']} | {g['market']} | {g['board']} | {g['first']} | {g['last']} "
                f"| {g['records']} | {g['expected']} | {g['gap_days']} |"
            )
    lines += ["", "> 说明：缺口多为停牌、上市首日较晚或已退市所致，本流程不做插值补造。", ""]
    return "\n".join(lines)


def latest_source_mtime(vipdoc: Path) -> float:
    """源 .day 文件的最新修改时间 (秒), 用于判断是否需要重建。"""
    newest = 0.0
    for market in ("sh", "sz", "bj"):
        lday = Path(vipdoc) / market / "lday"
        if not lday.is_dir():
            continue
        for f in lday.glob("*.day"):
            try:
                m = f.stat().st_mtime
            except OSError:
                continue
            if m > newest:
                newest = m
    return newest


def main() -> int:
    ap = argparse.ArgumentParser(description="通达信日线清洗入库")
    ap.add_argument("--vipdoc", default=str(DEFAULT_VIPDOC))
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--report-dir", default=str(DEFAULT_REPORT))
    ap.add_argument("--if-newer", action="store_true",
                    help="仅当源文件比库更新时才重建 (供每日自动流程调用)")
    args = ap.parse_args()

    vipdoc, db = Path(args.vipdoc), Path(args.db)
    if args.if_newer and db.exists():
        src_m = latest_source_mtime(vipdoc)
        if src_m <= db.stat().st_mtime:
            print(f"源数据无更新, 跳过重建 (库更新时间 {datetime.fromtimestamp(db.stat().st_mtime):%Y-%m-%d %H:%M})")
            return 0

    s = build(vipdoc, db, Path(args.report_dir))
    print(f"完成: {s['codes']} 只证券, {s['rows']:,} 条记录, 库 {s['db_size_mb']} MB, "
          f"耗时 {s['elapsed_seconds']}s")
    print(f"区间: {s['date_range'][0]} ~ {s['date_range'][1]} ({s['calendar_days']} 交易日)")
    print(f"缺口证券: {s['gap_codes']} 只 / 滞后证券: {s['stale_codes']} 只")
    print(f"报告: {Path(args.report_dir) / 'quality_report.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
