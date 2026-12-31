"""
futures_hist.py — IC/IM 股指期货历史合约行情缓存与基差历史

数据源:
  - 合约日线: akshare futures_zh_daily_sina(symbol="IC2401") 等, 逐合约抓取后落库
  - 现货指数: 本地通达信 daily (sh000905 中证500 / sh000852 中证1000)

缓存库: data/research/futures_hist.db
  contracts(kind, contract, expiry, first_date, last_date)
  daily(kind, contract, trade_date, open, high, low, close, volume, hold)

独立运行(刷新缓存):
  python -m src.backtest.futures_hist
  python -m src.backtest.futures_hist --start-ym 2310 --end-ym 2703 --force
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

BASE_DIR = Path(__file__).resolve().parents[2]
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

HIST_DB = BASE_DIR / "data" / "research" / "futures_hist.db"
TDX_DB = BASE_DIR / "data" / "tdx" / "tdx.db"
SPOT_CODE = {"IC": "sh000905", "IM": "sh000852"}
SUMMARY_PATH = BASE_DIR / "data" / "research" / "futures_basis_history.json"


# ---------------------------------------------------------------- 合约基础
def third_friday(year: int, month: int) -> date:
    """合约到期日: 交割月第三个周五。"""
    d = date(year, month, 1)
    while d.weekday() != 4:
        d += timedelta(days=1)
    return d + timedelta(days=14)


def contract_expiry(contract: str) -> str:
    """'IC2401' -> '2024-01-19'"""
    ym = contract[-4:]
    y = 2000 + int(ym[:2])
    m = int(ym[2:])
    return third_friday(y, m).isoformat()


def month_codes(start_ym: str = "2310", end_ym: str = "2703") -> list[str]:
    """生成 YYMM 序列(含端点)。"""
    sy, sm = 2000 + int(start_ym[:2]), int(start_ym[2:])
    ey, em = 2000 + int(end_ym[:2]), int(end_ym[2:])
    out: list[str] = []
    y, m = sy, sm
    while (y, m) <= (ey, em):
        out.append(f"{y % 100:02d}{m:02d}")
        m += 1
        if m > 12:
            m = 1
            y += 1
    return out


def spot_code(kind: str) -> str:
    return SPOT_CODE[kind.upper()]


# ---------------------------------------------------------------- 抓取与落库
def init_db(db_path: Path | str = HIST_DB) -> sqlite3.Connection:
    p = Path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS contracts ("
        "kind TEXT NOT NULL, contract TEXT NOT NULL, expiry TEXT NOT NULL, "
        "first_date TEXT, last_date TEXT, rows INTEGER, "
        "PRIMARY KEY (kind, contract))"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS daily ("
        "kind TEXT NOT NULL, contract TEXT NOT NULL, trade_date TEXT NOT NULL, "
        "open REAL, high REAL, low REAL, close REAL, volume REAL, hold REAL, "
        "PRIMARY KEY (kind, contract, trade_date))"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)"
    )
    conn.commit()
    return conn


def _fetch_contract(kind: str, ym: str) -> pd.DataFrame | None:
    """抓取单合约日线; 失败/不存在返回 None。"""
    try:
        import akshare as ak
    except ImportError:
        return None
    sym = f"{kind}{ym}"
    for attempt in range(2):
        try:
            df = ak.futures_zh_daily_sina(symbol=sym)
            if df is not None and len(df) > 0 and "date" in df.columns:
                return df
            return None
        except Exception:
            if attempt == 1:
                return None
    return None


def fetch_history(start_ym: str = "2310", end_ym: str = "2703", kinds: tuple[str, ...] = ("IC", "IM"),
                  db_path: Path | str = HIST_DB, force: bool = False, log=print) -> dict:
    """抓取/增量刷新 IC/IM 全部合约历史到本地 sqlite。返回统计摘要。"""
    conn = init_db(db_path)
    stats = {"fetched": 0, "skipped": 0, "failed": [], "rows": 0}
    try:
        existing = {(r[0], r[1]): r[2] for r in conn.execute(
            "SELECT kind, contract, last_date FROM contracts")}
        for kind in kinds:
            for ym in month_codes(start_ym, end_ym):
                contract = f"{kind}{ym}"
                exp = contract_expiry(contract)
                prev_last = existing.get((kind, contract))
                if not force and prev_last and prev_last >= exp:
                    stats["skipped"] += 1
                    continue
                df = _fetch_contract(kind, ym)
                if df is None:
                    continue
                df = df.copy()
                df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
                rows = []
                for _, r in df.iterrows():
                    rows.append((
                        kind, contract, r["date"],
                        float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]),
                        float(r.get("volume", 0) or 0), float(r.get("hold", 0) or 0),
                    ))
                conn.executemany(
                    "INSERT OR REPLACE INTO daily(kind, contract, trade_date, open, high, low, close, volume, hold) "
                    "VALUES (?,?,?,?,?,?,?,?,?)", rows)
                # 实际最后交易日可能因节假日顺延晚于第三个周五 -> 取两者较晚者为有效到期日
                exp_eff = max(exp, str(df["date"].max()))
                conn.execute(
                    "INSERT OR REPLACE INTO contracts(kind, contract, expiry, first_date, last_date, rows) "
                    "VALUES (?,?,?,?,?,?)",
                    (kind, contract, exp_eff, df["date"].min(), df["date"].max(), len(rows)))
                existing[(kind, contract)] = df["date"].max()
                stats["fetched"] += 1
                stats["rows"] += len(rows)
                log(f"[futures_hist] {contract}: {len(rows)} 行, {df['date'].min()} ~ {df['date'].max()}")
        # 已入库合约: 节假日顺延导致实际最后交易日晚于第三个周五时修正有效期
        conn.execute("UPDATE contracts SET expiry = last_date WHERE last_date > expiry")
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
            ("updated_at", datetime.now().isoformat(timespec="seconds")))
        conn.commit()
    finally:
        conn.close()
    return stats


# ---------------------------------------------------------------- 读取
def load_daily(db_path: Path | str = HIST_DB, kinds: tuple[str, ...] = ("IC", "IM")) -> pd.DataFrame:
    """读取合约日线 -> DataFrame[kind, contract, trade_date, close, ...]"""
    p = Path(db_path)
    if not p.exists():
        return pd.DataFrame(columns=["kind", "contract", "trade_date", "close"])
    conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
    try:
        df = pd.read_sql_query(
            "SELECT kind, contract, trade_date, close, open, high, low, volume, hold FROM daily "
            "WHERE kind IN (%s) ORDER BY trade_date" % ",".join("?" * len(kinds)),
            conn, params=list(kinds))
        cdf = pd.read_sql_query("SELECT kind, contract, expiry FROM contracts", conn)
    finally:
        conn.close()
    if df.empty:
        return df
    df = df.merge(cdf, on=["kind", "contract"], how="left")
    return df


def load_spot(tdx_db: Path | str = TDX_DB) -> dict[str, pd.Series]:
    """读取本地通达信指数日线收盘价 -> {'IC': Series(index=trade_date), 'IM': ...}"""
    p = Path(tdx_db)
    if not p.exists():
        return {}
    conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
    out: dict[str, pd.Series] = {}
    try:
        for kind, code in SPOT_CODE.items():
            rows = conn.execute(
                "SELECT trade_date, close FROM daily WHERE code=? ORDER BY trade_date", (code,)
            ).fetchall()
            if rows:
                s = pd.Series([float(r[1]) for r in rows], index=[r[0] for r in rows], name=code)
                out[kind] = s[s > 0]
    finally:
        conn.close()
    return out


def load_calendar(tdx_db: Path | str = TDX_DB, start: str | None = None, end: str | None = None) -> list[str]:
    p = Path(tdx_db)
    if not p.exists():
        return []
    conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
    try:
        sql = "SELECT trade_date FROM trading_calendar"
        cond, params = [], []
        if start:
            cond.append("trade_date >= ?"); params.append(start)
        if end:
            cond.append("trade_date <= ?"); params.append(end)
        if cond:
            sql += " WHERE " + " AND ".join(cond)
        sql += " ORDER BY trade_date"
        return [r[0] for r in conn.execute(sql, params)]
    finally:
        conn.close()


# ---------------------------------------------------------------- 历史基差
def discount_history(daily_df: pd.DataFrame | None = None, spot: dict[str, pd.Series] | None = None,
                     start: str = "2024-01-02", end: str | None = None) -> pd.DataFrame:
    """按交易日计算 IC/IM 近月与远月的年化贴水率(正=贴水)。

    近月 = 当日可交易且未到期合约中到期日最近者; 远月 = 到期日最远者。
    返回 DataFrame[trade_date, kind, near_contract, far_contract, near_ann, far_ann, spot, near_price]
    """
    if daily_df is None:
        daily_df = load_daily()
    if spot is None:
        spot = load_spot()
    if daily_df is None or daily_df.empty or not spot:
        return pd.DataFrame()
    rows = []
    for kind, g in daily_df.groupby("kind"):
        if kind not in spot:
            continue
        sp = spot[kind]
        pivot = g.pivot_table(index="trade_date", columns="contract", values="close", aggfunc="last")
        exp_map = g.drop_duplicates("contract").set_index("contract")["expiry"].to_dict()
        for dt in pivot.index:
            if dt < start or (end and dt > end):
                continue
            if dt not in sp.index:
                continue
            s_val = float(sp.loc[dt])
            prices = pivot.loc[dt].dropna()
            prices = prices[prices > 0]
            avail = [(c, exp_map.get(c, "")) for c in prices.index if exp_map.get(c, "") >= dt]
            if not avail:
                continue
            avail.sort(key=lambda x: x[1])
            near_c, near_exp = avail[0]
            far_c, far_exp = avail[-1]
            d_near = (pd.Timestamp(near_exp) - pd.Timestamp(dt)).days
            d_far = (pd.Timestamp(far_exp) - pd.Timestamp(dt)).days
            near_ann = (s_val - float(prices[near_c])) / s_val * (365.0 / max(d_near, 1))
            far_ann = ((s_val - float(prices[far_c])) / s_val * (365.0 / max(d_far, 1))) \
                if d_far > 0 else near_ann
            rows.append({
                "trade_date": dt, "kind": kind, "spot": s_val,
                "near_contract": near_c, "far_contract": far_c,
                "near_price": float(prices[near_c]), "far_price": float(prices[far_c]),
                "days_to_expiry": int(d_near),
                "near_ann": round(float(near_ann), 6), "far_ann": round(float(far_ann), 6),
            })
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows).sort_values(["trade_date", "kind"]).reset_index(drop=True)


def current_percentile(ic_ann: float, im_ann: float, hist: pd.DataFrame | None = None) -> dict | None:
    """当前 IC/IM 近月年化贴水在历史样本中的分位(0~1)。历史不可得时返回 None。"""
    try:
        if hist is None:
            hist = discount_history()
        if hist is None or hist.empty:
            return None
        out = {}
        for kind, val in (("IC", ic_ann), ("IM", im_ann)):
            gk = hist[hist["kind"] == kind]
            if "days_to_expiry" in gk.columns:
                # 剔除临近到期(<=3天)的年化放大噪声, 与当前实时口径(近月未到期)可比
                gk = gk[gk["days_to_expiry"] >= 4]
            g = gk["near_ann"].dropna()
            if len(g) < 20:
                return None
            pct = float((g <= float(val)).mean())
            out[kind] = {
                "percentile": round(pct, 4),
                "current": round(float(val), 6),
                "hist_median": round(float(g.median()), 6),
                "hist_p80": round(float(g.quantile(0.8)), 6),
                "hist_p90": round(float(g.quantile(0.9)), 6),
                "history_days": int(len(g)),
                "history_start": str(hist["trade_date"].min()),
                "history_end": str(hist["trade_date"].max()),
            }
        return out
    except Exception:
        return None


def write_basis_summary(db_path: Path | str = HIST_DB, out_path: Path | str = SUMMARY_PATH) -> dict:
    """生成基差历史摘要 JSON (供展示/审计)。"""
    hist = discount_history(load_daily(db_path))
    summary = {"generated_at": datetime.now().isoformat(timespec="seconds")}
    if not hist.empty:
        summary["start"] = str(hist["trade_date"].min())
        summary["end"] = str(hist["trade_date"].max())
        summary["days"] = int(hist["trade_date"].nunique())
        for kind in ("IC", "IM"):
            gk = hist[hist["kind"] == kind]
            if "days_to_expiry" in gk.columns:
                gk = gk[gk["days_to_expiry"] >= 4]
            g = gk["near_ann"].dropna()
            if not g.empty:
                summary[kind] = {
                    "median": round(float(g.median()), 6),
                    "p10": round(float(g.quantile(0.1)), 6),
                    "p90": round(float(g.quantile(0.9)), 6),
                    "min": round(float(g.min()), 6),
                    "max": round(float(g.max()), 6),
                }
    p = Path(out_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def main() -> int:
    ap = argparse.ArgumentParser(description="抓取 IC/IM 历史合约行情到本地缓存")
    ap.add_argument("--start-ym", default="2310")
    ap.add_argument("--end-ym", default="2703")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--db", default=str(HIST_DB))
    args = ap.parse_args()
    stats = fetch_history(args.start_ym, args.end_ym, force=args.force, db_path=args.db)
    summary = write_basis_summary(args.db)
    print(f"完成: fetched={stats['fetched']}, skipped={stats['skipped']}, rows={stats['rows']}")
    print(f"基差历史摘要: {json.dumps(summary, ensure_ascii=False)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
