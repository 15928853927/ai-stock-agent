"""
fetch_financials.py — 拉取季度财务摘要与行业分类, 写入研报库 (data/research/research.db)

数据源: akshare.stock_yjbb_em(date=YYYYMMDD) (东方财富业绩报表, 每季度全市场一次请求)
字段: 每股收益/营业总收入/净利润(累计)/每股净资产/ROE/经营现金流/毛利率/所处行业/最新公告日期/股票简称

特性:
  - 断点续跑: fetch_log 中 status='ok' 的 report_date 默认跳过, --force 强制重抓
  - 每季度失败自动重试, 单季失败不中断其它季度, 明细写入报告
  - 写入 research.db 时带 source + fetched_at, 不插值不补造
  - 同步输出 data/research/financials_report.json 与 logs/fetch_financials.log

用法:
  python scripts/fetch_financials.py                      # 默认 2020-03-31 至今所有已过报告期
  python scripts/fetch_financials.py --since 2023-03-31
  python scripts/fetch_financials.py --quarters 2025-09-30,2025-12-31
  python scripts/fetch_financials.py --dry-run
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date, datetime
from pathlib import Path

import pandas as pd

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.data import research_db  # noqa: E402

LOG_PATH = BASE_DIR / "logs" / "fetch_financials.log"
REPORT_PATH = BASE_DIR / "data" / "research" / "financials_report.json"
SOURCE = "eastmoney.RPT_LICO_FN_CPD"
AKSHARE_FALLBACK_SOURCE = "akshare.stock_yjbb_em"

_EM_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
_EM_COLUMNS = (
    "SECURITY_CODE,SECURITY_NAME_ABBR,NOTICE_DATE,BASIC_EPS,TOTAL_OPERATE_INCOME,"
    "YSTZ,PARENT_NETPROFIT,SJLTZ,BPS,WEIGHTAVG_ROE,MGJYXJJE,XSMLL,PUBLISHNAME"
)
# 东财原始字段 -> 归一化列名 (复用 normalize_yjbb 的数值/空值处理)
_EM_RENAME = {
    "SECURITY_CODE": "股票代码",
    "SECURITY_NAME_ABBR": "股票简称",
    "BASIC_EPS": "每股收益",
    "TOTAL_OPERATE_INCOME": "营业总收入-营业总收入",
    "YSTZ": "营业总收入-同比增长",
    "PARENT_NETPROFIT": "净利润-净利润",
    "SJLTZ": "净利润-同比增长",
    "BPS": "每股净资产",
    "WEIGHTAVG_ROE": "净资产收益率",
    "MGJYXJJE": "每股经营现金流量",
    "XSMLL": "销售毛利率",
    "PUBLISHNAME": "所处行业",
    "NOTICE_DATE": "最新公告日期",
}

QUARTER_ENDS = ("03-31", "06-30", "09-30", "12-31")

# akshare 列名 -> 研报库字段
COLUMN_MAP = {
    "股票代码": "code",
    "股票简称": "name",
    "每股收益": "eps",
    "营业总收入-营业总收入": "revenue",
    "营业总收入-同比增长": "revenue_yoy",
    "净利润-净利润": "net_profit_cum",
    "净利润-同比增长": "net_profit_yoy",
    "每股净资产": "bps",
    "净资产收益率": "roe",
    "每股经营现金流量": "ocfps",
    "销售毛利率": "gross_margin",
    "所处行业": "industry",
    "最新公告日期": "announce_date",
}


def _log(msg: str) -> None:
    line = f"[{datetime.now().isoformat(timespec='seconds')}] {msg}"
    print(line, flush=True)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def _to_float(v) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    if x != x:  # NaN
        return None
    return x


def _to_date_str(v) -> str | None:
    if v is None:
        return None
    s = str(v).strip()
    if not s or s.lower() == "nan":
        return None
    try:
        return pd.to_datetime(s).strftime("%Y-%m-%d")
    except Exception:
        return None


def normalize_yjbb(df: pd.DataFrame, report_date: str, source: str = SOURCE,
                   fetched_at: str | None = None) -> list[dict]:
    """把 akshare 业绩报表 DataFrame 归一化为 research_db.financials 行。纯函数, 便于测试。"""
    if df is None or df.empty:
        return []
    fetched_at = fetched_at or research_db.now_iso()
    rename = {k: v for k, v in COLUMN_MAP.items() if k in df.columns}
    d = df.rename(columns=rename)
    if "code" not in d.columns:
        return []
    rows: list[dict] = []
    for rec in d.to_dict("records"):
        code = research_db.to_prefixed(rec.get("code"))
        if not code or len(code) != 8:
            continue
        vals = {
            "code": code,
            "report_date": report_date,
            "announce_date": _to_date_str(rec.get("announce_date")),
            "name": (str(rec["name"]).strip() if rec.get("name") is not None
                     and str(rec["name"]).strip() and str(rec["name"]).lower() != "nan"
                     else None),
            "eps": _to_float(rec.get("eps")),
            "revenue": _to_float(rec.get("revenue")),
            "revenue_yoy": _to_float(rec.get("revenue_yoy")),
            "net_profit_cum": _to_float(rec.get("net_profit_cum")),
            "net_profit_yoy": _to_float(rec.get("net_profit_yoy")),
            "bps": _to_float(rec.get("bps")),
            "roe": _to_float(rec.get("roe")),
            "ocfps": _to_float(rec.get("ocfps")),
            "gross_margin": _to_float(rec.get("gross_margin")),
            "industry": (str(rec["industry"]).strip() if rec.get("industry") is not None
                         and str(rec["industry"]).strip()
                         and str(rec["industry"]).lower() != "nan" else None),
            "source": source,
            "fetched_at": fetched_at,
        }
        # 至少要有盈利/净资产/营收之一, 否则视为无效行
        if vals["net_profit_cum"] is None and vals["bps"] is None and vals["revenue"] is None:
            continue
        rows.append(vals)
    return rows


def quarter_list(since: str, until: str) -> list[str]:
    """生成 [since, until] 之间所有已结束季报的报告期 (YYYY-MM-DD, 升序)。"""
    start = date.fromisoformat(since)
    end = date.fromisoformat(until)
    out: list[str] = []
    for year in range(start.year, end.year + 1):
        for md in QUARTER_ENDS:
            ds = f"{year}-{md}"
            d = date.fromisoformat(ds)
            if start <= d <= end:
                out.append(ds)
    return out


def latest_quarter_end(today: date | None = None) -> str:
    """today 之前(含)最近一个已结束的自然季末。"""
    today = today or date.today()
    cands = [f"{y}-{md}" for y in range(today.year - 1, today.year + 1)
             for md in QUARTER_ENDS]
    past = [c for c in cands if date.fromisoformat(c) <= today]
    return max(past)


def _http_get_json(session, params: dict, timeout: int = 20, retries: int = 2) -> dict:
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            r = session.get(_EM_URL, params=params, timeout=timeout)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"东财接口请求失败: {type(last_err).__name__}: {last_err}")


def fetch_eastmoney_raw(report_date: str, session=None) -> pd.DataFrame:
    """直接请求东财业绩报表接口, 返回中文列名 DataFrame。

    关键: 公告日期取 NOTICE_DATE (akshare 的 stock_yjbb_em 误把 UPDATE_DATE 标为
    "最新公告日期", 会把公告日系统性后移, 破坏 as-of 语义)。
    """
    import requests

    sess = session or requests.Session()
    base = {
        "sortColumns": "NOTICE_DATE,SECURITY_CODE",
        "sortTypes": "-1,-1",
        "pageSize": "500",
        "pageNumber": "1",
        "reportName": "RPT_LICO_FN_CPD",
        "columns": _EM_COLUMNS,
        "filter": f"(REPORTDATE='{report_date}')",
    }
    first = _http_get_json(sess, base)
    result = first.get("result") or {}
    pages = int(result.get("pages") or 0)
    records = list(result.get("data") or [])
    for page in range(2, pages + 1):
        params = dict(base, pageNumber=str(page))
        d = _http_get_json(sess, params)
        records.extend((d.get("result") or {}).get("data") or [])
    if not records:
        return pd.DataFrame()
    return pd.DataFrame.from_records(records).rename(columns=_EM_RENAME)


def fetch_one_quarter(conn, report_date: str, retries: int = 2,
                      dry_run: bool = False) -> dict:
    """抓取并入库单个报告期。返回 {"report_date","status","rows","message"}。"""
    if dry_run:
        return {"report_date": report_date, "status": "dry_run", "rows": 0, "message": ""}
    last_err = ""
    for attempt in range(retries + 1):
        try:
            df = fetch_eastmoney_raw(report_date)
            rows = normalize_yjbb(df, report_date, source=SOURCE)
            if not rows:
                last_err = "接口返回空数据或列缺失"
                raise ValueError(last_err)
            n = research_db.upsert_financials(conn, rows)
            research_db.log_fetch(conn, "financials", report_date, "ok", n,
                                  f"source={SOURCE}")
            return {"report_date": report_date, "status": "ok", "rows": n, "message": ""}
        except Exception as e:  # 网络/解析错误 -> 重试
            last_err = f"{type(e).__name__}: {str(e)[:200]}"
            _log(f"{report_date} 第 {attempt + 1} 次失败: {last_err}")
            if attempt < retries:
                time.sleep(2 * (attempt + 1))

    # 降级: akshare 封装(其"最新公告日期"实为 UPDATE_DATE, 偏晚但不会前视), 仅在 message 标注
    try:
        import akshare as ak
        df = ak.stock_yjbb_em(date=report_date.replace("-", ""))
        rows = normalize_yjbb(df, report_date, source=AKSHARE_FALLBACK_SOURCE)
        if rows:
            n = research_db.upsert_financials(conn, rows)
            msg = f"degraded source={AKSHARE_FALLBACK_SOURCE}(公告日期为UPDATE_DATE)"
            research_db.log_fetch(conn, "financials", report_date, "ok", n, msg)
            return {"report_date": report_date, "status": "ok", "rows": n, "message": msg}
    except Exception as e:
        last_err = f"{last_err}; akshare fallback: {type(e).__name__}: {str(e)[:150]}"
        _log(f"{report_date} 降级 akshare 亦失败: {e}")

    research_db.log_fetch(conn, "financials", report_date, "failed", 0, last_err)
    return {"report_date": report_date, "status": "failed", "rows": 0, "message": last_err}


def main() -> int:
    ap = argparse.ArgumentParser(description="拉取季度财务摘要到研报库")
    ap.add_argument("--since", default="2020-03-31", help="起始报告期 YYYY-MM-DD")
    ap.add_argument("--until", default=None, help="截止报告期, 默认最近已结束季末")
    ap.add_argument("--quarters", help="逗号分隔的指定报告期 (覆盖 since/until)")
    ap.add_argument("--force", action="store_true", help="忽略 fetch_log 已成功记录, 强制重抓")
    ap.add_argument("--dry-run", action="store_true", help="只打印待抓季度, 不发请求")
    args = ap.parse_args()

    until = args.until or latest_quarter_end()
    if args.quarters:
        quarters = [q.strip() for q in args.quarters.split(",") if q.strip()]
    else:
        quarters = quarter_list(args.since, until)

    conn = research_db.connect()
    t0 = time.time()
    summary = {
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "source": SOURCE,
        "quarters_requested": quarters,
        "ok": 0, "skipped": 0, "failed": 0, "rows": 0,
        "details": [],
    }
    _log(f"开始抓取财务季报: 共 {len(quarters)} 期, dry_run={args.dry_run}")
    for q in quarters:
        if not args.force and research_db.fetch_done(conn, "financials", q):
            summary["skipped"] += 1
            summary["details"].append({"report_date": q, "status": "skipped",
                                       "rows": 0, "message": "已抓取"})
            continue
        r = fetch_one_quarter(conn, q, dry_run=args.dry_run)
        summary["details"].append(r)
        if r["status"] == "ok":
            summary["ok"] += 1
            summary["rows"] += r["rows"]
            _log(f"{q} 入库 {r['rows']} 条")
        elif r["status"] == "failed":
            summary["failed"] += 1
        else:
            summary["ok"] += 1  # dry_run 计为可执行项
    conn.close()

    summary["elapsed_seconds"] = round(time.time() - t0, 1)
    summary["finished_at"] = datetime.now().isoformat(timespec="seconds")
    if not args.dry_run:
        REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
        REPORT_PATH.write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                               encoding="utf-8")
    _log(f"完成: ok={summary['ok']} skipped={summary['skipped']} "
         f"failed={summary['failed']} rows={summary['rows']} "
         f"耗时={summary['elapsed_seconds']}s")
    return 0 if summary["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
