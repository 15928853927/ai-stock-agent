"""
fundamentals_fetch.py — 小市值层真实财务字段取数

替代 config/fundamentals.json 的模拟数据, 用真实来源拼装:
  市值/流通市值/市净率/市盈率TTM  -> 腾讯实时行情 (qt.gtimg.cn, 无频率限制)
  上市年限                        -> 本地通达信 symbols.first_date (data/tdx/tdx.db)
  净利润TTM                       -> 总市值 / 市盈率TTM (市盈率为负或缺失时视为不满足)

腾讯字段索引(已实测): 39=市盈率TTM, 44=流通市值(亿), 45=总市值(亿), 46=市净率
"""
from __future__ import annotations

import sqlite3
import urllib.request
from datetime import date, datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]
TDX_DB = BASE_DIR / "data" / "tdx" / "tdx.db"

BATCH_SIZE = 50
_EPS = 1e-9


def _f(v) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x


def _fetch_tencent_raw(codes: list[str]) -> dict[str, list[str]]:
    """批量取腾讯原始字段, 返回 {code: 字段数组}。每批 50 只。"""
    out: dict[str, list[str]] = {}
    for i in range(0, len(codes), BATCH_SIZE):
        batch = codes[i:i + BATCH_SIZE]
        url = "http://qt.gtimg.cn/q=" + ",".join(batch)
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("gbk", errors="replace")
        for line in raw.strip().split(";"):
            line = line.strip()
            if "=" not in line:
                continue
            head, body = line.split("=", 1)
            f = body.strip().strip('"').split("~")
            if len(f) < 47 or not f[2]:
                continue
            market = head.strip().split("_")[-1][:2]
            out[f"{market}{f[2]}"] = f
    return out


def _listed_years_map(codes: list[str]) -> dict[str, float]:
    """从本地通达信库取首个交易日, 估算上市年限 (数据起点 2021-08 之前上市的一律记为 ≥4.4 年)。"""
    if not TDX_DB.exists():
        return {}
    try:
        conn = sqlite3.connect(str(TDX_DB))
        rows = conn.execute(
            "SELECT code, first_date FROM symbols WHERE code IN (%s)"
            % ",".join("?" * len(codes)), codes
        ).fetchall()
        conn.close()
    except sqlite3.Error:
        return {}
    today = date.today()
    out = {}
    for code, first in rows:
        try:
            d = date.fromisoformat(first)
        except (TypeError, ValueError):
            continue
        out[code] = round((today - d).days / 365.0, 1)
    return out


def fetch_fundamentals(codes: list[str]) -> tuple[dict, dict]:
    """返回 ({code: 财务字段}, 统计信息)。

    财务字段: net_profit_ttm(元), pb, listed_years, market_cap(元), pe_ttm, float_mv(元)
    无法从真实源取得的字段不猜测, 记入 stats['missing'] 交由上层标注。
    """
    raw = _fetch_tencent_raw(codes)
    years = _listed_years_map(list(raw.keys()))

    result: dict[str, dict] = {}
    missing: list[str] = []
    for code in codes:
        f = raw.get(code)
        if not f:
            missing.append(code)
            continue
        pb = _f(f[46])
        total_mv_yi = _f(f[45])
        float_mv_yi = _f(f[44])
        pe = _f(f[39])
        if pb is None or total_mv_yi is None or total_mv_yi <= _EPS:
            missing.append(code)
            continue
        market_cap = total_mv_yi * 1e8
        # 净利润TTM = 总市值 / 市盈率TTM; 市盈率为负(亏损)或缺数据 -> 记为 0(不满足门槛)
        net_profit_ttm = market_cap / pe if (pe and pe > 0) else 0.0
        result[code] = {
            "code": code,
            "pb": pb,
            "market_cap": market_cap,
            "float_mv": (float_mv_yi * 1e8) if float_mv_yi else None,
            "pe_ttm": pe,
            "net_profit_ttm": net_profit_ttm,
            "listed_years": years.get(code, 0.0),
        }

    stats = {
        "requested": len(codes),
        "resolved": len(result),
        "missing": missing,
        "missing_count": len(missing),
        "fetched_at": datetime.now().isoformat(timespec="seconds"),
    }
    return result, stats


if __name__ == "__main__":
    import json
    import sys

    codes = sys.argv[1:] or ["sz000002", "sh600000", "sz000001"]
    data, st = fetch_fundamentals(codes)
    print(json.dumps(st, ensure_ascii=False, indent=2))
    for c, d in data.items():
        print(f"{c}: PB={d['pb']:.2f} 总市值={d['market_cap'] / 1e8:.1f}亿 "
              f"PE={d['pe_ttm']} 净利TTM={d['net_profit_ttm'] / 1e8:.1f}亿 上市={d['listed_years']}年")
