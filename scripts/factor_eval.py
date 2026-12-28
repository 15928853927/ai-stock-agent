"""
factor_eval.py — P2 因子库评估入口（Rank IC / 分层 / 成本后收益）

数据来源（全部 as-of，无前视）:
  - 复权行情: data/tdx/tdx.db daily_adj（前复权 qfq，2021-01-04 起）
  - 财务数据: data/research/research.db financials（仅 announce_date <= 调仓日）
  - 交易成本: config/trading_cost.json（按调仓日适用印花税档位）

用法:
  python scripts/factor_eval.py                                  # 默认 2022-01-01 起，20日调仓/20日前瞻
  python scripts/factor_eval.py --start 2023-01-01 --horizon 20 --quantiles 5
  python scripts/factor_eval.py --factors bp,roe,mom_20 --rebalance 20
  python scripts/factor_eval.py --list-factors

输出:
  data/research/factor_eval.json  完整指标（含方法论、数据缺口、因子明细）
  data/research/factor_eval.md    可读摘要表
  logs/factor_eval.log            执行日志（只追加）
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.backtest import costs  # noqa: E402
from src.factor import evaluate, library  # noqa: E402
from src.data import research_db  # noqa: E402

TDX_DB = BASE_DIR / "data" / "tdx" / "tdx.db"
RESEARCH_DB = research_db.RESEARCH_DB
OUT_DIR = BASE_DIR / "data" / "research"
LOG_PATH = BASE_DIR / "logs" / "factor_eval.log"


def _log(msg: str) -> None:
    line = f"[{datetime.now().isoformat(timespec='seconds')}] {msg}"
    print(line, flush=True)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def load_price_matrices(db_path: str | Path) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """从 daily_adj 加载复权行情宽表（行=交易日, 列=代码），低内存分块填充。"""
    db_path = Path(db_path)
    if not db_path.exists():
        raise FileNotFoundError(f"未找到行情库 {db_path}，请先运行 scripts/tdx_backfill.py")
    conn = sqlite3.connect(str(db_path))
    dates = [r[0] for r in conn.execute(
        "SELECT DISTINCT trade_date FROM daily_adj ORDER BY trade_date")]
    codes = [r[0] for r in conn.execute(
        "SELECT DISTINCT code FROM daily_adj ORDER BY code")]
    if not dates or not codes:
        conn.close()
        raise RuntimeError("daily_adj 为空，请先运行 scripts/tdx_backfill.py")
    d_idx = {d: i for i, d in enumerate(dates)}
    c_idx = {c: j for j, c in enumerate(codes)}
    shape = (len(dates), len(codes))
    close = np.full(shape, np.nan, dtype=np.float32)
    volume = np.full(shape, np.nan, dtype=np.float32)
    amount = np.full(shape, np.nan, dtype=np.float32)
    sql = "SELECT code, trade_date, close, volume, amount FROM daily_adj"
    for chunk in pd.read_sql_query(sql, conn, chunksize=400_000):
        di = chunk["trade_date"].map(d_idx).to_numpy()
        ci = chunk["code"].map(c_idx).to_numpy()
        close[di, ci] = pd.to_numeric(chunk["close"], errors="coerce").to_numpy(dtype="float32")
        volume[di, ci] = pd.to_numeric(chunk["volume"], errors="coerce").to_numpy(dtype="float32")
        amount[di, ci] = pd.to_numeric(chunk["amount"], errors="coerce").to_numpy(dtype="float32")
    conn.close()
    close[close <= 0] = np.nan
    idx = pd.Index(dates, name="trade_date")
    cols = pd.Index(codes, name="code")
    return (
        pd.DataFrame(close, index=idx, columns=cols),
        pd.DataFrame(volume, index=idx, columns=cols),
        pd.DataFrame(amount, index=idx, columns=cols),
    )


def select_rebalance_positions(dates: list[str], start: str, end: str,
                               horizon: int, rebalance: int) -> list[int]:
    """选取调仓日行位置: [start, end] 内每 rebalance 个交易日一次, 且 t+horizon 存在。"""
    try:
        pos = next(i for i, d in enumerate(dates) if d >= start)
    except StopIteration:
        return []
    out: list[int] = []
    n = len(dates)
    while pos + horizon < n and dates[pos] <= end:
        out.append(pos)
        pos += max(1, rebalance)
    return out


def detect_last_full_date(close: pd.DataFrame, min_ratio: float = 0.5) -> str:
    """最后一个行情覆盖度 >= max覆盖率*min_ratio 的交易日（剔除尾日残缺数据）。"""
    cov = close.notna().sum(axis=1)
    if cov.empty or cov.max() <= 0:
        return ""
    threshold = cov.max() * min_ratio
    good = cov[cov >= threshold]
    return str(good.index[-1]) if not good.empty else str(close.index[-1])


def build_financial_panels(financials: pd.DataFrame, rebalance_dates: list[str],
                           close: pd.DataFrame, codes: list[str]
                           ) -> tuple[dict[str, pd.DataFrame], pd.DataFrame]:
    """逐调仓日生成基本面因子面板与 ST 标记面板。"""
    panels = {
        k: pd.DataFrame(np.nan, index=rebalance_dates, columns=codes, dtype="float64")
        for k in library.FUNDAMENTAL_FACTORS
    }
    st_panel = pd.DataFrame(False, index=rebalance_dates, columns=codes, dtype=bool)
    for dt in rebalance_dates:
        vals, is_st = library.financial_factor_values(financials, dt, close.loc[dt])
        for k in library.FUNDAMENTAL_FACTORS:
            panels[k].loc[dt] = vals[k].reindex(codes).to_numpy(dtype="float64")
        st_panel.loc[dt] = is_st.reindex(codes).fillna(False).to_numpy(dtype=bool)
    return panels, st_panel


def _render_markdown(report: dict) -> str:
    lines = [
        "# 因子库评估摘要（P2）",
        "",
        f"- 生成时间：{report['generated_at']}",
        f"- 评估区间：{report['methodology']['eval_start']} ~ {report['methodology']['eval_end']}"
        f"（{report['universe']['n_periods']} 个调仓期）",
        f"- 调仓间隔：{report['methodology']['rebalance_days']} 交易日；"
        f"前瞻期：{report['methodology']['horizon_days']} 交易日；"
        f"分层：{report['methodology']['quantiles']} 组",
        f"- 股票池：剔除板块 {report['methodology']['exclude_boards']}，"
        f"剔除停牌/涨停/已知ST；平均每期覆盖 {report['universe']['avg_universe_size']} 只",
        "",
        "| 因子 | 类别 | 先验 | 期数 | 平均覆盖 | IC均值 | IC_IR | t值 | IC>0占比 | Q1均值 | Q5均值 | 多空均值为(毛/净) | 单调性 | 先验一致 |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for name, r in report["factors"].items():
        q = r.get("quantile_mean_returns") or {}
        q1 = q.get("Q1")
        q5 = q.get(f"Q{report['methodology']['quantiles']}")
        ls = r.get("long_short_mean")
        lsn = r.get("long_short_mean_net")

        def f(v, pct=False):
            if v is None:
                return "-"
            return f"{v:.2%}" if pct else f"{v}"

        lines.append(
            f"| {name} | {r.get('category')} | {r.get('prior')} | {r.get('n_periods')} | "
            f"{r.get('mean_coverage')} | {f(r.get('ic_mean'))} | {f(r.get('ic_ir'))} | "
            f"{f(r.get('ic_t'))} | {f(r.get('ic_positive_rate'))} | {f(q1, True)} | {f(q5, True)} | "
            f"{f(ls, True)} / {f(lsn, True)} | {f(r.get('monotonicity'))} | {r.get('direction_hit')} |"
        )
    lines += [
        "",
        "> 说明：以上仅为历史统计检验，不构成任何投资建议。Rank IC 为因子值与未来收益的横截面秩相关；",
        "> 多空毛收益 = Q5 - Q1 等权收益（未计成本），净收益按各调仓期双边换手与交易成本模型扣减。",
        "> 样本期数有限且股票池存在幸存者偏差（仅含 2021 年后仍有本地行情的证券），结论需谨慎。",
        "",
        "## 数据缺口",
    ]
    lines += [f"- {g}" for g in report.get("data_gaps", [])]
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="P2 因子库评估 (IC/分层/成本后收益)")
    ap.add_argument("--start", default="2022-01-01", help="评估起始日")
    ap.add_argument("--end", default=None, help="评估截止日, 默认自动取最后一个全市场交易日")
    ap.add_argument("--horizon", type=int, default=20, help="前瞻收益交易日数")
    ap.add_argument("--rebalance", type=int, default=20, help="调仓间隔交易日数")
    ap.add_argument("--quantiles", type=int, default=5, help="分层组数")
    ap.add_argument("--min-stocks", type=int, default=30, help="单期最少有效股票数")
    ap.add_argument("--factors", default="all", help="all 或逗号分隔的因子名")
    ap.add_argument("--exclude-boards", default="bse", help="剔除板块, 逗号分隔; 空串表示不剔除")
    ap.add_argument("--db", default=str(TDX_DB))
    ap.add_argument("--research-db", default=str(RESEARCH_DB))
    ap.add_argument("--output", default=None, help="输出 JSON 路径, 默认 data/research/factor_eval.json")
    ap.add_argument("--list-factors", action="store_true")
    args = ap.parse_args()

    if args.list_factors:
        for k, v in library.FACTOR_META.items():
            print(f"{k:16s} {v['category']:12s} prior={v['prior']:8s} {v['desc']}")
        return 0

    requested = (
        list(library.FACTOR_META) if args.factors == "all"
        else [x.strip() for x in args.factors.split(",") if x.strip()]
    )
    unknown = [x for x in requested if x not in library.FACTOR_META]
    if unknown:
        ap.error(f"未知因子: {unknown}")

    t0 = time.time()
    _log(f"加载复权行情 {args.db}")
    close, volume, amount = load_price_matrices(args.db)
    dates_all = list(close.index)
    end = args.end or detect_last_full_date(close)
    positions = select_rebalance_positions(dates_all, args.start, end, args.horizon, args.rebalance)
    if not positions:
        _log("区间内无可用调仓日")
        return 1
    rebalance_dates = [dates_all[p] for p in positions]
    codes = list(close.columns)
    _log(f"行情矩阵 {len(dates_all)}日 × {len(codes)}只; 调仓期 {len(positions)} 个 ({rebalance_dates[0]} ~ {rebalance_dates[-1]})")

    conn = research_db.connect(args.research_db)
    financials = research_db.load_financials(conn)
    conn.close()
    _log(f"财务数据 {len(financials)} 行")

    # 价格/量价因子（仅保留调仓日截面，避免长期占用内存）
    factor_panels: dict[str, pd.DataFrame] = {}
    for name in requested:
        if library.FACTOR_META[name]["category"] == "price":
            factor_panels[name] = library.compute_price_factor(name, close, volume, amount, positions)
            _log(f"计算价格因子 {name}")

    # 基本面因子
    fin_panels, st_panel = build_financial_panels(financials, rebalance_dates, close, codes)
    for name in requested:
        if name in fin_panels:
            factor_panels[name] = fin_panels[name]
    _log("基本面因子面板完成")

    exclude_boards = tuple(x.strip() for x in args.exclude_boards.split(",") if x.strip())
    universe_mask = library.build_universe_mask(
        close, volume, positions, rebalance_dates, st_panel, exclude_boards=exclude_boards)
    fwd = library.forward_returns(close, positions, args.horizon, rebalance_dates)
    _log(f"股票池构建完成; 平均每期 {float(universe_mask.sum(axis=1).mean()):.0f} 只")

    # 成本率（按调仓日适用档位）
    cfg = costs.load_cost_config()
    cost_rate_by_date = {
        dt: float(costs.round_trip_cost(100000.0, cfg, trade_date=dt)["total_rate"])
        for dt in rebalance_dates
    }

    results: dict[str, dict] = {}
    for name in requested:
        res = evaluate.evaluate_factor(
            name, factor_panels[name], fwd, universe_mask,
            quantiles=args.quantiles, cost_rate_by_date=cost_rate_by_date,
            min_stocks=args.min_stocks,
        )
        results[name] = res
        _log(f"{name:16s} IC均值={res['ic_mean']} IR={res['ic_ir']} t={res['ic_t']} 期数={res['n_periods']}")

    ranking = evaluate.rank_factors(results)
    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "data_sources": {
            "price": f"{Path(args.db).name}:daily_adj (qfq, {dates_all[0]} ~ {dates_all[-1]})",
            "financials": f"{Path(args.research_db).name}:financials (announce_date <= 调仓日)",
            "cost_model": "config/trading_cost.json (按调仓日印花税档位 + 佣金/过户费/滑点)",
        },
        "methodology": {
            "eval_start": rebalance_dates[0],
            "eval_end": rebalance_dates[-1],
            "horizon_days": args.horizon,
            "rebalance_days": args.rebalance,
            "quantiles": args.quantiles,
            "min_stocks": args.min_stocks,
            "exclude_boards": list(exclude_boards),
            "universe_rules": [
                "t 日有收盘价且成交量>0（剔除停牌/无成交）",
                "剔除已知 ST/*ST（来自 as-of 最近一期财报简称）",
                "剔除 t 日涨停（按板块/ST 涨跌幅限制近似判断）",
                "因子值及前瞻收益均为 NaN 的样本剔除",
            ],
            "as_of_rules": [
                "价格/成交量因子仅使用 <= t 的复权行情",
                "基本面因子仅使用 announce_date <= t 的最新报告期",
                "前瞻收益 = close[t+horizon]/close[t]-1，不参与因子构造",
            ],
        },
        "universe": {
            "n_periods": len(rebalance_dates),
            "avg_universe_size": round(float(universe_mask.sum(axis=1).mean()), 1),
            "avg_forward_coverage": round(float(np.isfinite(
                fwd.where(universe_mask)).sum(axis=1).mean()), 1),
        },
        "ranking_by_abs_ic": ranking,
        "factors": results,
        "data_gaps": [
            "缺少股本/自由流通市值历史数据，未构建规模因子与换手率因子",
            "ST 历史仅能覆盖财报披露期简称（季度级），非公告日级别的精确 ST 状态",
            "新股上市首日无涨跌幅限制等特殊规则未覆盖；涨停判定为近似规则",
            "股票池基于本地 2021 年后仍存在行情的证券，存在幸存者偏差",
            "财务字段来自业绩报表口径（累计值），TTM 按累计值推导，缺期不补造",
        ],
        "disclaimer": "本评估仅为历史统计检验，不构成任何证券投资建议；历史表现不代表未来收益。",
        "elapsed_seconds": round(time.time() - t0, 1),
    }

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out_json = Path(args.output) if args.output else OUT_DIR / "factor_eval.json"
    out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path = out_json.with_suffix(".md")
    md_path.write_text(_render_markdown(report), encoding="utf-8")
    _log(f"完成: {len(results)} 个因子, 耗时 {report['elapsed_seconds']}s; 输出 {out_json}")
    print(f"报告: {out_json}")
    print(f"摘要: {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
