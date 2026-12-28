"""
tdx_adj_incremental.py — 复权行情每日增量更新

触发条件: 通达信原始日线 `daily` 的最新日期 > `daily_adj` 的最新日期。
处理逻辑:
  1) 仅抓取该证券最近 40 根腾讯前复权日线（单次请求）
  2) 与库内最近 20 行做重叠标定:
     - 重叠区间前复权比例稳定（波动 ≤0.2%）: 按比例缩放后仅追加新交易日
     - 重叠区间比例跳变（除权除息）或无重叠: 回源抓取全历史并整券覆盖
  3) 成交额从本地原始日线 `daily` 回填，避免量价因子因缺成交额失效
  4) 仅写 `daily_adj`，不动 `daily` / 交易规则 / 选股过滤条件
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

import pandas as pd

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from src.data.tdx_api import fetch_recent_adjusted, get_adjusted  # noqa: E402
from src.observability import append_log  # noqa: E402

DB_PATH = BASE_DIR / "data" / "tdx" / "tdx.db"
LOG_PATH = BASE_DIR / "logs" / "tdx_adj_incremental.log"
REPORT_PATH = BASE_DIR / "data" / "tdx" / "adj_incremental_report.json"
REBASE_SPREAD = 0.002

ADJ_DDL = """
CREATE TABLE IF NOT EXISTS daily_adj (
    code       TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    open       REAL,
    high       REAL,
    low        REAL,
    close      REAL,
    volume     INTEGER,
    amount     REAL,
    source     TEXT,
    fetched_at TEXT,
    adjust     TEXT,
    PRIMARY KEY (code, trade_date)
) WITHOUT ROWID;
"""


def _log(msg: str) -> None:
    line = f"[{datetime.now().isoformat(timespec='seconds')}] {msg}"
    print(line, flush=True)
    append_log(LOG_PATH, line)


def plan_updates(conn: sqlite3.Connection) -> list[tuple[str, str, str]]:
    """返回需要更新的 (code, daily_adj最新日, daily原始最新日)。

    走交易日历+主键索引：只看最近 15 个交易日出现过的代码，避免对 1000 万行
    原始日线和 700 万行复权表做全量 GROUP BY（原实现约 28 秒）。
    """
    latest_raw = conn.execute("SELECT MAX(trade_date) FROM daily").fetchone()
    latest_raw = latest_raw[0] if latest_raw else None
    if not latest_raw:
        return []
    try:
        recent_dates = [r[0] for r in conn.execute(
            "SELECT trade_date FROM trading_calendar WHERE trade_date <= ? "
            "ORDER BY trade_date DESC LIMIT 15", (latest_raw,)).fetchall()]
    except sqlite3.OperationalError:
        recent_dates = []
    if not recent_dates:
        sql = """
            WITH a AS (SELECT code, MAX(trade_date) AS ma FROM daily_adj GROUP BY code),
                 d AS (SELECT code, MAX(trade_date) AS md FROM daily GROUP BY code)
            SELECT a.code, a.ma, d.md
            FROM a JOIN d ON a.code = d.code
            WHERE d.md > a.ma
            ORDER BY a.code
        """
        return [(r[0], r[1], r[2]) for r in conn.execute(sql).fetchall()]
    marks = ",".join("?" * len(recent_dates))
    codes = [r[0] for r in conn.execute(
        f"SELECT DISTINCT code FROM daily WHERE trade_date IN ({marks}) ORDER BY code",
        recent_dates).fetchall()]
    out: list[tuple[str, str, str]] = []
    for code in codes:
        ma = conn.execute(
            "SELECT MAX(trade_date) FROM daily_adj WHERE code = ?", (code,)).fetchone()[0]
        if not ma:
            continue
        md = conn.execute(
            "SELECT MAX(trade_date) FROM daily WHERE code = ?", (code,)).fetchone()[0]
        if md and md > ma:
            out.append((code, ma, md))
    return out


def _raw_amounts(conn: sqlite3.Connection, code: str, start: str | None = None) -> dict[str, float]:
    sql = "SELECT trade_date, amount FROM daily WHERE code = ?"
    params: list = [code]
    if start:
        sql += " AND trade_date >= ?"
        params.append(start)
    return {r[0]: float(r[1] or 0.0) for r in conn.execute(sql, params).fetchall()}


def _rows_from_df(code: str, df: pd.DataFrame, amounts: dict[str, float],
                  source_override: str | None, now: str, adjust: str) -> list[tuple]:
    rows = []
    for r in df.itertuples(index=False):
        rows.append((
            code, r.trade_date, float(r.open), float(r.high), float(r.low), float(r.close),
            int(r.volume), float(amounts.get(r.trade_date, 0.0)),
            source_override or str(getattr(r, "source", "tencent_incr")), now, adjust,
        ))
    return rows


def apply_increment(conn: sqlite3.Connection, code: str, adj_max: str,
                    recent: pd.DataFrame, adjust: str = "qfq",
                    db_path: str | Path | None = None, dry_run: bool = False,
                    full_fetcher=None) -> dict:
    """根据最近行情决定追加还是全量重取，并写入 daily_adj。返回处理结果。"""
    if recent is None or recent.empty:
        return {"code": code, "action": "failed", "error": "recent_empty"}
    stored = pd.read_sql_query(
        "SELECT trade_date, close FROM daily_adj WHERE code = ? ORDER BY trade_date DESC LIMIT 20",
        conn, params=[code],
    )
    now = datetime.now().isoformat(timespec="seconds")
    action, rows = "append", []
    rebase = False
    if stored.empty:
        rebase = True
    else:
        r = recent[["trade_date", "close"]].copy()
        s = stored.copy()
        merged = r.merge(s, on="trade_date", suffixes=("_new", "_old"))
        merged = merged[(merged["close_new"] > 0) & (merged["close_old"] > 0)]
        if len(merged) == 0:
            rebase = True
        else:
            ratios = merged["close_new"] / merged["close_old"]
            med = float(ratios.median())
            spread = float(ratios.max() / ratios.min() - 1.0) if len(ratios) >= 2 else 0.0
            if med <= 0 or spread > REBASE_SPREAD:
                rebase = True

    if rebase:
        fetch_fn = full_fetcher or (lambda c: get_adjusted(
            c, adjust, db_path=db_path, start=None, use_cache=False))
        if stored.empty:
            start = None
        else:
            start_row = conn.execute(
                "SELECT MIN(trade_date) FROM daily_adj WHERE code = ?", (code,)
            ).fetchone()
            start = start_row[0] if start_row else None
        if full_fetcher is None:
            full = get_adjusted(code, adjust, db_path=db_path, start=start, use_cache=False)
        else:
            full = fetch_fn(code)
        if full is None or full.empty:
            return {"code": code, "action": "failed", "error": "full_refresh_empty"}
        amounts = _raw_amounts(conn, code)
        rows = _rows_from_df(code, full, amounts, None, now, adjust)
        action = "rebase"
    else:
        scale = 1.0 / med
        new = recent[recent["trade_date"] > adj_max].copy()
        if new.empty:
            return {"code": code, "action": "noop", "rows": 0}
        for col in ("open", "high", "low", "close"):
            new[col] = new[col].astype(float) * scale
        amounts = _raw_amounts(conn, code, start=str(new["trade_date"].min()))
        rows = _rows_from_df(code, new, amounts, None, now, adjust)
        action = "append"

    if rows and not dry_run:
        conn.executemany(
            "INSERT OR REPLACE INTO daily_adj "
            "(code, trade_date, open, high, low, close, volume, amount, source, fetched_at, adjust) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows,
        )
        conn.commit()
    return {"code": code, "action": action, "rows": len(rows)}


def run_incremental(db_path: Path | str | None = None, adjust: str = "qfq",
                    workers: int = 6, limit: int = 0, dry_run: bool = False,
                    recent_fetcher=None, log_fn=None) -> dict:
    log_fn = log_fn or _log
    db = Path(db_path) if db_path else DB_PATH
    conn = sqlite3.connect(str(db))
    conn.executescript(ADJ_DDL)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_adj_date ON daily_adj(trade_date)")
    conn.commit()
    t0 = time.time()
    candidates = plan_updates(conn)
    if limit:
        candidates = candidates[:limit]
    summary = {"started_at": datetime.now().isoformat(timespec="seconds"),
               "candidates": len(candidates), "ok": 0, "noop": 0,
               "appended_rows": 0, "rebased": 0, "failed": 0,
               "failures": [], "dry_run": dry_run}
    if not candidates:
        summary.update(status="ok", elapsed_seconds=round(time.time() - t0, 1),
                       finished_at=datetime.now().isoformat(timespec="seconds"))
        return summary

    fetch = recent_fetcher or (lambda c: fetch_recent_adjusted(c, adjust))
    results: dict[str, pd.DataFrame | Exception] = {}
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futs = {pool.submit(fetch, code): code for code, _, _ in candidates}
        for fut in as_completed(futs):
            code = futs[fut]
            try:
                results[code] = fut.result()
            except Exception as e:
                results[code] = e

    # 主线程串行写库，避免 SQLite 并发写锁
    for code, adj_max, raw_max in candidates:
        obj = results.get(code)
        try:
            if isinstance(obj, Exception):
                # 重试一次（网络抖动）
                try:
                    obj = fetch(code)
                except Exception as e2:
                    raise RuntimeError(f"{type(e2).__name__}: {e2}")
            r = apply_increment(conn, code, adj_max, obj, adjust=adjust,
                                db_path=db, dry_run=dry_run)
            if r["action"] == "failed":
                summary["failed"] += 1
                summary["failures"].append(r)
            elif r["action"] == "rebase":
                summary["rebased"] += 1
                summary["appended_rows"] += r["rows"]
                summary["ok"] += 1
            elif r["action"] == "append":
                summary["ok"] += 1
                summary["appended_rows"] += r["rows"]
            elif r["action"] == "noop":
                summary["noop"] += 1
        except Exception as e:
            summary["failed"] += 1
            summary["failures"].append({"code": code, "error": f"{type(e).__name__}: {e}"[:200]})

    conn.close()
    summary["elapsed_seconds"] = round(time.time() - t0, 1)
    summary["finished_at"] = datetime.now().isoformat(timespec="seconds")
    summary["status"] = "ok" if summary["failed"] == 0 else "partial"
    log_fn(f"复权增量完成: 候选={summary['candidates']} 成功={summary['ok']} "
           f"重取={summary['rebased']} 追加行={summary['appended_rows']} "
           f"失败={summary['failed']} 耗时={summary['elapsed_seconds']}s")
    return summary


def main() -> int:
    ap = argparse.ArgumentParser(description="复权行情每日增量更新")
    ap.add_argument("--db", default=str(DB_PATH))
    ap.add_argument("--adjust", choices=["qfq", "hfq"], default="qfq")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    try:
        summary = run_incremental(args.db, args.adjust, args.workers, args.limit, args.dry_run)
    except Exception as e:
        _log(f"[FAILED] 复权增量异常终止: {type(e).__name__}: {e}")
        return 1
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if summary["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
