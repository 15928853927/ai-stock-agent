"""
tdx_backfill.py — 基于多源复权的数据补全脚本

作用:
  1) 对目标证券拉取复权日线 (腾讯窗口回溯为主源, 新浪因子兜底, 东财末位且带冷却)
  2) 写入 daily_adj 表 (复权行情), 供回测直接使用
  3) 对比通达信原始日线, 找出"市场有交易但本地缺失"的日期, 输出缺口清单
  4) 断点续跑: 7 天内已补全的证券自动跳过

用法:
  python scripts/tdx_backfill.py --board sz_main --limit 50
  python scripts/tdx_backfill.py --codes sz000002,sh600519 --adjust qfq
  python scripts/tdx_backfill.py --board sh_main --dry-run
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.data.tdx_api import get_adjusted, get_universe, load_daily  # noqa: E402

DB_PATH = BASE_DIR / "data" / "tdx" / "tdx.db"
LOG_PATH = BASE_DIR / "logs" / "tdx_backfill.log"
REPORT_PATH = BASE_DIR / "data" / "tdx" / "backfill_report.json"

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
    adjust     TEXT,
    fetched_at TEXT,
    PRIMARY KEY (code, trade_date)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_adj_date ON daily_adj(trade_date);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    """建表并兼容旧库 (旧版 daily_adj 缺少 adjust 列时补列)。"""
    conn.executescript(ADJ_DDL)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(daily_adj)")}
    if "adjust" not in cols:
        conn.execute("ALTER TABLE daily_adj ADD COLUMN adjust TEXT")
        conn.commit()


def _log(msg: str) -> None:
    line = f"[{datetime.now().isoformat(timespec='seconds')}] {msg}"
    print(line, flush=True)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def _recently_done(conn: sqlite3.Connection, code: str, days: int = 7) -> bool:
    row = conn.execute(
        "SELECT MAX(fetched_at) FROM daily_adj WHERE code = ?", (code,)
    ).fetchone()
    if not row or not row[0]:
        return False
    try:
        return datetime.fromisoformat(row[0]) > datetime.now() - timedelta(days=days)
    except ValueError:
        return False


def _is_index(conn: sqlite3.Connection, code: str) -> bool:
    if code.startswith(("sh880", "sh999", "sz3999", "sh000", "sz399")):
        return True
    row = conn.execute("SELECT board FROM symbols WHERE code = ?", (code,)).fetchone()
    return bool(row) and row[0] == "index"


def backfill_one(conn: sqlite3.Connection, code: str, adjust: str,
                 start: str | None, dry_run: bool,
                 db_path: str | Path | None = None) -> dict:
    """补全单只证券: 写复权表 + 统计本地缺口。db_path 可覆盖行情库路径(测试用)。"""
    raw = load_daily(code, db_path=db_path or DB_PATH)
    if raw.empty:
        return {"code": code, "status": "no_raw"}
    first = start or raw["trade_date"].min()

    # 指数无复权概念(复权价=原始价), 直接入库, 不发起外部请求
    if _is_index(conn, code):
        adj = raw.assign(source="index_raw")
    else:
        adj = get_adjusted(code, adjust, db_path=db_path or DB_PATH, start=first)
    if adj.empty:
        return {"code": code, "status": "no_adj"}

    # 本地缺口: 复权序列(市场实际有交易) 中存在, 但通达信原始日线缺失
    raw_dates = set(raw["trade_date"])
    missing = [d for d in adj["trade_date"] if d not in raw_dates]

    if not dry_run:
        now = datetime.now().isoformat(timespec="seconds")
        adj_adjust = "none" if _is_index(conn, code) else adjust
        rows = [
            (code, r.trade_date, r.open, r.high, r.low, r.close,
             int(r.volume), float(getattr(r, "amount", 0) or 0), src,
             adj_adjust, now)
            for r, src in zip(adj.itertuples(index=False), adj["source"].tolist())
        ]
        conn.executemany(
            "INSERT OR REPLACE INTO daily_adj "
            "(code, trade_date, open, high, low, close, volume, amount, source, adjust, fetched_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows,
        )
        conn.commit()

    return {
        "code": code,
        "status": "ok",
        "adj_rows": len(adj),
        "source": adj["source"].iloc[0],
        "missing_days": len(missing),
        "missing_examples": missing[:5],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="复权数据补全")
    ap.add_argument("--codes", help="逗号分隔的代码, 如 sz000002,sh600519")
    ap.add_argument("--board", help="按板块补全: sh_main/star/sz_main/chinext/bse/index/etf")
    ap.add_argument("--limit", type=int, default=0, help="最多处理多少只 (0=不限)")
    ap.add_argument("--adjust", choices=["qfq", "hfq"], default="qfq")
    ap.add_argument("--start", help="起始日期, 默认取本地最早日期")
    ap.add_argument("--dry-run", action="store_true", help="只统计不入库")
    args = ap.parse_args()

    if args.codes:
        codes = [c.strip() for c in args.codes.split(",") if c.strip()]
    elif args.board:
        uni = get_universe(board=args.board, min_records=100)
        # 指定起始日时跳过在起始日之前已停止交易的证券(退市/长期停牌), 避免无数据请求
        if args.start and "last_date" in uni.columns:
            before = len(uni)
            uni = uni[uni["last_date"] >= args.start]
            if before != len(uni):
                _log(f"跳过 {before - len(uni)} 只 last_date<{args.start} 的已停止交易证券")
        codes = uni["code"].tolist()
    else:
        ap.error("需要 --codes 或 --board")

    if args.limit:
        codes = codes[: args.limit]

    conn = sqlite3.connect(str(DB_PATH))
    ensure_schema(conn)

    t0 = time.time()
    summary = {"started_at": datetime.now().isoformat(timespec="seconds"),
               "adjust": args.adjust, "total": len(codes), "ok": 0, "skipped": 0,
               "failed": 0, "rows": 0, "missing_days": 0, "sources": {},
               "failures": [], "codes_with_missing": []}
    _log(f"开始补全: {len(codes)} 只, 口径={args.adjust}, dry_run={args.dry_run}")

    for i, code in enumerate(codes, 1):
        if _recently_done(conn, code):
            summary["skipped"] += 1
            continue
        try:
            r = backfill_one(conn, code, args.adjust, args.start, args.dry_run)
            if r["status"] != "ok":
                summary["failed"] += 1
                summary["failures"].append(r)
            else:
                summary["ok"] += 1
                summary["rows"] += r["adj_rows"]
                summary["missing_days"] += r["missing_days"]
                summary["sources"][r["source"]] = summary["sources"].get(r["source"], 0) + 1
                if r["missing_days"]:
                    summary["codes_with_missing"].append(
                        {"code": code, "days": r["missing_days"], "examples": r["missing_examples"]}
                    )
        except Exception as e:
            summary["failed"] += 1
            summary["failures"].append({"code": code, "error": str(e)[:200]})
        if i % 20 == 0:
            _log(f"进度 {i}/{len(codes)} ok={summary['ok']} skip={summary['skipped']} fail={summary['failed']}")

    conn.close()
    summary["elapsed_seconds"] = round(time.time() - t0, 1)
    summary["finished_at"] = datetime.now().isoformat(timespec="seconds")

    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    _log(f"完成: ok={summary['ok']} skip={summary['skipped']} fail={summary['failed']} "
         f"复权行={summary['rows']} 本地缺口日={summary['missing_days']} "
         f"耗时={summary['elapsed_seconds']}s 来源={summary['sources']}")
    return 0 if summary["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
