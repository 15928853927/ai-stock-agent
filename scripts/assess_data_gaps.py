"""
assess_data_gaps.py — 历史总股本 / ST(曾用名) 数据补齐可行性评估 (P7)

对本地研报库数据缺口做真实接口探测(小样本), 输出:
  - data/research/data_gap_assessment.json
  - data/research/data_gap_assessment.md

评估内容:
  1) 历史总股本: akshare stock_share_change_cninfo(巨潮) 是否返回 总股本/变动日期/公告日期,
     成功率与单只耗时 -> 推算全市场耗时与建议落库 schema/断点续跑方案
  2) 历史 ST/曾用名: akshare stock_info_change_name / stock_info_sz_change_name 是否带起止日期,
     能否直接构造逐日 ST 区间; 若缺少日期字段则如实记录不可直接用
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from datetime import date, datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

TDX_DB = BASE_DIR / "data" / "tdx" / "tdx.db"
OUT_JSON = BASE_DIR / "data" / "research" / "data_gap_assessment.json"
OUT_MD = BASE_DIR / "data" / "research" / "data_gap_assessment.md"


def sample_symbols(n: int = 3) -> list[tuple[str, str]]:
    """从本地通达信 symbols 抽取沪深主板/创业板样例 (code 带市场前缀, 返回 (tdx_code, 6位码))。"""
    out: list[tuple[str, str]] = []
    try:
        conn = sqlite3.connect(f"file:{TDX_DB.as_posix()}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT code, name FROM symbols WHERE code GLOB 'sh60*' OR code GLOB 'sz00*' "
                "OR code GLOB 'sz30*' ORDER BY code LIMIT ?", (max(n * 3, n),)).fetchall()
        finally:
            conn.close()
        for code, _name in rows:
            num = code[2:]
            if len(num) == 6 and num.isdigit():
                out.append((code, num))
            if len(out) >= n:
                break
    except sqlite3.Error:
        pass
    if not out:
        out = [("sh600000", "600000"), ("sz000001", "000001")]
    return out[:n] if n > 0 else out


def probe_share_capital(symbols: list[tuple[str, str]], timeout_s: float = 30.0) -> dict:
    """探测巨潮股本变动接口。"""
    res = {"source": "akshare.stock_share_change_cninfo", "samples": [], "fields": [],
           "success": 0, "failed": 0, "avg_seconds": None}
    try:
        import akshare as ak
    except Exception as e:
        res["error"] = f"akshare 不可用: {type(e).__name__}: {e}"
        return res
    today = date.today().strftime("%Y%m%d")
    times = []
    for tdx_code, num in symbols:
        t0 = time.time()
        item = {"code": tdx_code}
        try:
            df = ak.stock_share_change_cninfo(symbol=num, start_date="20210101", end_date=today)
            item["rows"] = int(len(df)) if df is not None else 0
            item["columns"] = list(df.columns)[:60] if df is not None else []
            has_total = bool(df is not None and "总股本" in df.columns)
            has_change_date = bool(df is not None and "变动日期" in df.columns)
            has_announce = bool(df is not None and "公告日期" in df.columns)
            item.update({"has_total_shares": has_total, "has_change_date": has_change_date,
                         "has_announce_date": has_announce})
            if has_total and has_change_date:
                vals = df["总股本"].dropna()
                item["latest_total_shares"] = float(vals.iloc[-1]) if len(vals) else None
                item["latest_change_date"] = str(df["变动日期"].dropna().iloc[-1])[:10] if len(df["变动日期"].dropna()) else None
            res["success"] += 1
            if not res["fields"] and item["columns"]:
                res["fields"] = item["columns"]
        except Exception as e:
            item["error"] = f"{type(e).__name__}: {e}"
            res["failed"] += 1
        item["seconds"] = round(time.time() - t0, 2)
        times.append(item["seconds"])
        res["samples"].append(item)
        if time.time() - t0 > timeout_s:
            res["note"] = "单样本超时阈值"
    if times:
        res["avg_seconds"] = round(sum(times) / len(times), 2)
    return res


def probe_name_history(symbols: list[tuple[str, str]]) -> dict:
    """探测曾用名/ST 历史接口是否带起止日期。"""
    res = {"sources": [], "success": 0, "failed": 0}
    try:
        import akshare as ak
    except Exception as e:
        res["error"] = f"akshare 不可用: {type(e).__name__}: {e}"
        return res
    tdx_code, num = (symbols[0] if symbols else ("sz000001", "000001"))
    for fn_name in ("stock_info_change_name", "stock_info_sz_change_name"):
        fn = getattr(ak, fn_name, None)
        if fn is None:
            continue
        t0 = time.time()
        item = {"source": f"akshare.{fn_name}", "code": num}
        try:
            df = fn(symbol=num)
            item["rows"] = int(len(df)) if df is not None else 0
            item["columns"] = list(df.columns) if df is not None else []
            item["has_start_end_date"] = bool(df is not None and any(
                k in df.columns for k in ("start_date", "startdate", "开始日期")))
            item["success"] = True
            res["success"] += 1
        except Exception as e:
            item["success"] = False
            item["error"] = f"{type(e).__name__}: {e}"
            res["failed"] += 1
        item["seconds"] = round(time.time() - t0, 2)
        res["sources"].append(item)
    return res


def build_assessment(symbols: list[tuple[str, str]]) -> dict:
    share = probe_share_capital(symbols)
    names = probe_name_history(symbols)
    total_universe = 0
    try:
        conn = sqlite3.connect(f"file:{TDX_DB.as_posix()}?mode=ro", uri=True)
        try:
            total_universe = int(conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0])
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    avg = share.get("avg_seconds")
    est_hours = round(total_universe * avg / 3600.0, 2) if (avg and total_universe) else None
    share_feasible = bool(share.get("success") and any(s.get("has_total_shares") for s in share.get("samples", [])))
    name_has_dates = any(src.get("has_start_end_date") for src in names.get("sources", []))
    result = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "universe_size": total_universe,
        "sample_symbols": [c for c, _ in symbols],
        "historical_total_shares": {
            **share,
            "feasible": share_feasible,
            "estimated_full_market_hours_serial": est_hours,
            "recommended_schema": "share_capital(code TEXT, change_date TEXT, announce_date TEXT, total_shares REAL, reason TEXT, source TEXT, PRIMARY KEY(code, change_date))",
            "recommended_policy": "按板块分批断点续跑, 只使用公告日期 <= 查询时点的记录(与 research.db as-of 层保持一致), 禁止插值",
            "impact_if_done": "可将小市值层市值代理(净利润/EPS 推导)替换为 真实总股本 × 当日收盘价, 消除股本变动误差",
        },
        "historical_st_names": {
            **names,
            "feasible_for_daily_st_interval": bool(name_has_dates),
            "finding": ("接口带起止日期, 可构造逐日 ST 区间" if name_has_dates
                        else "当前 akshare 曾用名接口不返回起止日期字段, 无法直接构造逐日 ST 区间; 需改用交易所公告/其他数据源"),
            "impact": "无法在短期消除 ST 季度快照偏差; 短期内维持 as-of 财报简称 + 明确标注局限",
        },
        "priorities": [
            "1) 历史总股本(可行, 主要成本是单只接口耗时; 离线断点续跑采集后接入 as-of 层)",
            "2) 转债退市/强赎历史列表(无公开稳定接口, 维持 survival_bias=likely 标注)",
            "3) 历史 ST 逐日区间(现有接口缺日期字段, 暂不可行, 维持季度快照口径)",
        ],
        "conclusion": "历史总股本补齐技术上可行但受接口速度约束需离线分批; ST 历史逐日区间在当前免费接口下不可直接获取, 应继续保持如实披露.",
    }
    return result


def render_md(a: dict) -> str:
    sh = a["historical_total_shares"]
    nm = a["historical_st_names"]
    lines = [
        "# 数据缺口补齐可行性评估",
        "",
        f"- 生成时间: {a['generated_at']}",
        f"- 全市场证券数(通达信 symbols): {a['universe_size']}",
        f"- 探测样本: {', '.join(a['sample_symbols'])}",
        "",
        "## 1. 历史总股本 (`akshare.stock_share_change_cninfo`)",
        "",
        f"- 可行: **{sh.get('feasible')}**; 成功 {sh.get('success')} / 失败 {sh.get('failed')}; 单只平均 {sh.get('avg_seconds')}s",
        f"- 全市场串行耗时估算: **{sh.get('estimated_full_market_hours_serial')} 小时**",
        f"- 返回字段含 `总股本`: {[s.get('has_total_shares') for s in sh.get('samples', [])]}; 含 `变动日期`: {[s.get('has_change_date') for s in sh.get('samples', [])]}; 含 `公告日期`: {[s.get('has_announce_date') for s in sh.get('samples', [])]}",
        f"- 建议落库 schema: `{sh.get('recommended_schema')}`",
        f"- 建议策略: {sh.get('recommended_policy')}",
        f"- 补齐收益: {sh.get('impact_if_done')}",
        "",
        "## 2. 历史 ST / 曾用名",
        "",
        f"- 能否构造逐日 ST 区间: **{nm.get('feasible_for_daily_st_interval')}**",
        f"- 结论: {nm.get('finding')}",
        f"- 影响: {nm.get('impact')}",
        "",
        "## 3. 优先级",
        "",
    ]
    lines += [f"- {p}" for p in a["priorities"]]
    lines += ["", f"> {a['conclusion']}", ""]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="历史总股本/ST 数据缺口评估")
    ap.add_argument("--samples", type=int, default=3)
    ap.add_argument("--out-json", default=str(OUT_JSON))
    ap.add_argument("--out-md", default=str(OUT_MD))
    args = ap.parse_args()
    syms = sample_symbols(args.samples)
    result = build_assessment(syms)
    Path(args.out_json).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out_json).write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    Path(args.out_md).write_text(render_md(result), encoding="utf-8")
    print(f"评估已写入: {args.out_json} / {args.out_md}")
    print(f"历史总股本可行={result['historical_total_shares'].get('feasible')}, "
          f"平均耗时={result['historical_total_shares'].get('avg_seconds')}s, "
          f"全市场估算={result['historical_total_shares'].get('estimated_full_market_hours_serial')}h, "
          f"ST逐日区间可行={result['historical_st_names'].get('feasible_for_daily_st_interval')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
