"""
factor_walkforward.py — 因子复合选股的滚动样本外验证（walk-forward OOS）

策略定义（与 src/factor/live.py 实盘接入保持同一口径）:
  1) 历史股票池：剔除北交所/停牌/涨停/ST，并要求 as-of 财报满足
     PB<=3、TTM 净利润>=1亿、上市满1年（使用 symbols.first_date）
  2) 小市值候选池 = 满足条件的股票中按市值代理最小 top_n*pool_multiplier 只
  3) 因子复合分 = 横截面百分位（按先验方向取反）加权
     - --weight-mode equal（默认）：9 因子等权先验 1/N，无训练参数（P8 候选口径）
     - --weight-mode learned：权重仅用训练窗口 [i, i+train) 的 Rank IC 门控估计
  4) 每期持有 top_n 等权，持有 horizon 个交易日后调仓（扣双边成本与换手）

严格样本外:
  - learned 模式权重仅用训练窗口，冻结后只用于紧随其后的测试窗口
  - equal 模式权重固定为先验等权，所有 OOS 期不参与任何参数估计
  - 对比基线 = 候选池内最小市值 top_n（不使用任何因子）

用法:
  python scripts/factor_walkforward.py
  python scripts/factor_walkforward.py --weight-mode learned --train-periods 24 --test-periods 6 --top-n 10 --no-write-model
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))
sys.path.insert(0, str(BASE_DIR / "scripts"))

import factor_eval  # noqa: E402
from src.backtest import costs  # noqa: E402
from src.data import research_db  # noqa: E402
from src.factor import library, live  # noqa: E402
from src.factor import walkforward as wf  # noqa: E402
from src.observability import append_log  # noqa: E402

TDX_DB = BASE_DIR / "data" / "tdx" / "tdx.db"
OUT_DIR = BASE_DIR / "data" / "research"
MODEL_PATH = BASE_DIR / "config" / "factor_model.json"
LOG_PATH = BASE_DIR / "logs" / "factor_walkforward.log"

PRIORS = {k: v["prior"] for k, v in live.FACTOR_SPECS.items()}
# 按 library 因子类别自动映射，避免 live.FACTOR_SPECS 扩展后遗漏面板
PRICE_RAW = {k: v["library_factor"] for k, v in live.FACTOR_SPECS.items()
             if v["library_factor"] in library.PRICE_FACTORS}
FUND_RAW = {k: v["library_factor"] for k, v in live.FACTOR_SPECS.items()
            if v["library_factor"] in library.FUNDAMENTAL_FACTORS}


def _log(msg: str) -> None:
    line = f"[{datetime.now().isoformat(timespec='seconds')}] {msg}"
    print(line, flush=True)
    append_log(LOG_PATH, line)


def _load_first_dates(db_path: str | Path) -> dict[str, str]:
    conn = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)
    try:
        return {code: fd for code, fd in conn.execute("SELECT code, first_date FROM symbols")}
    finally:
        conn.close()


def build_eligibility(financials: pd.DataFrame, rebalance_dates: list[str],
                      close: pd.DataFrame, codes: list[str],
                      first_dates: dict[str, str]) -> tuple[pd.DataFrame, pd.DataFrame]:
    """构建历史可投池掩码与市值代理面板（用于小市值候选池构建）。"""
    elig = pd.DataFrame(False, index=rebalance_dates, columns=codes, dtype=bool)
    mcap = pd.DataFrame(np.nan, index=rebalance_dates, columns=codes, dtype="float64")
    fd = pd.to_datetime(pd.Series({c: first_dates.get(c) for c in codes}), errors="coerce")
    for dt in rebalance_dates:
        snap = library.financial_snapshot_asof(financials, dt).reindex(codes)
        px = pd.to_numeric(close.loc[dt], errors="coerce")
        bps = pd.to_numeric(snap.get("bps"), errors="coerce")
        pb = px / bps.where(bps > 0)
        np_ttm = pd.to_numeric(snap.get("net_profit_ttm"), errors="coerce")
        cum = pd.to_numeric(snap.get("net_profit_cum"), errors="coerce")
        eps = snap.get("eps")
        eps_ttm = snap.get("eps_ttm")
        eps = pd.to_numeric(eps, errors="coerce") if eps is not None else pd.Series(np.nan, index=codes)
        eps_ttm = pd.to_numeric(eps_ttm, errors="coerce") if eps_ttm is not None else pd.Series(np.nan, index=codes)
        # 市值代理: 总股本 ≈ 归母净利润/每股收益; 缺失不补造
        s1 = (cum / eps).where((eps > 0) & (cum > 0))
        s2 = (np_ttm / eps_ttm).where((eps_ttm > 0) & (np_ttm > 0))
        shares = s1.where(s1.notna(), s2)
        mcap.loc[dt] = px * shares
        threshold = pd.Timestamp(dt) - pd.Timedelta(days=365)
        listed_ok = fd.notna() & (fd <= threshold)
        fin_ok = (np_ttm >= 1e8) & pb.notna() & (pb <= 3) & (bps > 0)
        elig.loc[dt] = (fin_ok & listed_ok & px.notna() & mcap.loc[dt].notna()).fillna(False)
    return elig, mcap


def _run_strategy(dates: list[str], weights_by_date: dict[str, dict[str, float]],
                  factor_panels: dict[str, pd.DataFrame], elig_mask: pd.DataFrame,
                  fwd: pd.DataFrame, mcap: pd.DataFrame, top_n: int,
                  pool_multiplier: int, cost_rate: dict[str, float],
                  min_weight_coverage: float = 0.5,
                  size_anchor: float = 0.5) -> list[dict]:
    """按日期顺序执行策略（策略/基线各维护自己的持仓以计算真实换手）。"""
    records = []
    prev_s: list[str] = []
    prev_b: list[str] = []
    for dt in dates:
        if dt not in elig_mask.index or dt not in fwd.index:
            continue
        eligible = elig_mask.loc[dt].fillna(False).astype(bool)
        ok = eligible & fwd.loc[dt].notna() & mcap.loc[dt].notna()
        codes_t = ok[ok].index.tolist()
        if not codes_t:
            continue
        codes_t.sort(key=lambda c: float(mcap.at[dt, c]))
        pool_size = min(len(codes_t), max(top_n, top_n * max(1, pool_multiplier)))
        pool = codes_t[:pool_size]
        weights = weights_by_date.get(dt) or {}
        if weights:
            scores = wf.compute_period_scores(
                factor_panels, weights, dt, pool, PRIORS, min_weight_coverage=min_weight_coverage)
            picks = wf.select_picks(scores, mcap.loc[dt], pool, top_n, size_anchor=size_anchor)
        else:
            picks = pool[:top_n]
        base_picks = pool[:top_n]
        rate = cost_rate.get(dt, 0.0)

        def _leg(picks_now: list[str], prev: list[str]) -> tuple[list[str], dict]:
            r = float(pd.to_numeric(fwd.loc[dt, picks_now], errors="coerce").mean())
            turn = 1.0 if not prev else 1.0 - len(set(picks_now) & set(prev)) / max(len(picks_now), 1)
            cost = turn * rate
            return picks_now, {"gross": r, "turnover": turn, "cost": cost, "net": r - cost,
                               "picks": picks_now}

        prev_s, s = _leg(picks, prev_s)
        prev_b, b = _leg(base_picks, prev_b)
        records.append({"date": dt, "strategy": s, "baseline": b})
    return records


def _excess_stats(records: list[dict], strategy_key: str, ppy: float) -> dict:
    if not records:
        return {"n_periods": 0}
    s_net = np.array([r[strategy_key]["net"] for r in records], dtype=float)
    b_net = np.array([r["baseline"]["net"] for r in records], dtype=float)
    excess = s_net - b_net
    std = float(excess.std(ddof=1)) if len(excess) > 1 else np.nan
    mean = float(excess.mean())
    ir = float(mean / std * math.sqrt(ppy)) if np.isfinite(std) and std > 0 else None
    win_rate = float((excess > 0).mean())
    s_sum = wf.summarize_returns(s_net.tolist(), [r[strategy_key]["gross"] for r in records], ppy)
    b_sum = wf.summarize_returns(b_net.tolist(), [r["baseline"]["gross"] for r in records], ppy)
    cum_s = s_sum.get("net", {}).get("cumulative_return", 0.0)
    cum_b = b_sum.get("net", {}).get("cumulative_return", 0.0)
    return {
        "n_periods": len(records),
        "strategy": s_sum["net"], "baseline": b_sum["net"],
        "excess_mean_period": round(mean, 6),
        "excess_ir": None if ir is None else round(ir, 4),
        "win_rate_vs_baseline": round(win_rate, 4),
        "excess_cumulative": round((1.0 + cum_s) / (1.0 + cum_b) - 1.0, 6) if cum_b > -1 else None,
        "avg_turnover": round(float(np.mean([r[strategy_key]["turnover"] for r in records])), 4),
    }


def _render_md(report: dict) -> str:
    o = report["oos"]
    mode = report["methodology"].get("weight_mode", "learned")
    primary_label = "等权先验 9 因子（1/N，无训练参数）" if mode == "equal" else "Walk-forward 学习权重"
    alt_label = "IC 学习权重（诊断）" if mode == "equal" else "等权先验（诊断）"
    alt_key = "learned_ic" if mode == "equal" else "equal_prior"
    lines = [
        "# 因子选股滚动样本外验证（Walk-Forward OOS）",
        "",
        f"- 生成时间：{report['generated_at']}",
        f"- 数据区间：{report['data']['start']} ~ {report['data']['end']}（共 {report['data']['n_periods']} 个调仓期）",
        f"- OOS 期数：{o['n_periods']}（{o['start']} ~ {o['end']}）",
        f"- 模型权重口径：{mode}（equal=等权先验 1/N；learned=训练期 Rank IC 门控学习）",
        f"- 规则：每 {report['methodology']['rebalance_days']} 交易日调仓，持有 {report['methodology']['horizon_days']} 日，"
        f"top_n={report['methodology']['top_n']}，小市值候选池倍数={report['methodology']['pool_multiplier']}，"
        f"训练窗口={report['methodology']['train_periods']} 期，测试窗口={report['methodology']['test_periods']} 期",
        "",
        "## 样本外汇总（扣交易成本）",
        "",
        "| 策略 | 期数 | 累计收益(净) | 年化(净) | 最大回撤(净) | 夏普(净) | 平均换手 | 相对基线胜率 | 超额IR | 超额累计 |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]

    def pct(v):
        return "-" if v is None else f"{v:.2%}"

    def num(v):
        return "-" if v is None else f"{v}"

    for key, label in (("walkforward", primary_label), (alt_key, alt_label)):
        m = o.get(key)
        if not m:
            continue
        lines.append(
            f"| {label} | {m['n_periods']} | {pct(m['strategy'].get('cumulative_return'))} | "
            f"{pct(m['strategy'].get('annualized_return'))} | {pct(m['strategy'].get('max_drawdown'))} | "
            f"{num(m['strategy'].get('sharpe'))} | {m['avg_turnover']} | {pct(m['win_rate_vs_baseline'])} | "
            f"{num(m['excess_ir'])} | {pct(m['excess_cumulative'])} |"
        )
    b = o["baseline"]
    lines.append(
        f"| 基准：最小市值 top_n | {o['n_periods']} | {pct(b.get('cumulative_return'))} | "
        f"{pct(b.get('annualized_return'))} | {pct(b.get('max_drawdown'))} | {num(b.get('sharpe'))} | - | - | - | - |"
    )
    if mode == "equal":
        lines += ["", "## 各窗口样本外表现（等权先验 + IC 学习权重诊断）", "",
                  "| 测试区间 | 应用权重 | 学习权重（诊断） | 策略累计(净) | 基准累计(净) | 策略最大回撤 | 相对胜率 |",
                  "|---|---|---|---|---|---|---|"]
        for w in report["windows"]:
            wtxt = ", ".join(f"{k}={v:.2f}" for k, v in w["weights"].items())
            ltxt = ", ".join(f"{k}={v:.2f}" for k, v in (w.get("learned_weights") or {}).items())
            met = w["test_metrics"]
            lines.append(
                f"| {w['test_start']}~{w['test_end']} | {wtxt} | {ltxt} | "
                f"{pct(met['walkforward']['strategy'].get('cumulative_return'))} | "
                f"{pct(met['walkforward']['baseline'].get('cumulative_return'))} | "
                f"{pct(met['walkforward']['strategy'].get('max_drawdown'))} | "
                f"{pct(met['walkforward']['win_rate_vs_baseline'])} |"
            )
    else:
        lines += ["", "## 各窗口训练权重与样本外表现（Walk-forward）", "",
                  "| 训练区间 | 测试区间 | 权重（归一化） | 策略累计(净) | 基准累计(净) | 策略最大回撤 | 相对胜率 |",
                  "|---|---|---|---|---|---|---|"]
        for w in report["windows"]:
            wtxt = ", ".join(f"{k}={v:.2f}" for k, v in w["weights"].items())
            met = w["test_metrics"]
            lines.append(
                f"| {w['train_start']}~{w['train_end']} | {w['test_start']}~{w['test_end']} | {wtxt} | "
                f"{pct(met['walkforward']['strategy'].get('cumulative_return'))} | "
                f"{pct(met['walkforward']['baseline'].get('cumulative_return'))} | "
                f"{pct(met['walkforward']['strategy'].get('max_drawdown'))} | "
                f"{pct(met['walkforward']['win_rate_vs_baseline'])} |"
            )
    sens = o.get("size_anchor_sensitivity") or []
    if sens:
        lines += ["", "## 市值锚定比例敏感性（同一 OOS 区间与模型权重）", "",
                  "| size_anchor | 累计收益(净) | 年化(净) | 最大回撤(净) | 夏普(净) | 超额累计 | 相对胜率 | 平均换手 |",
                  "|---|---|---|---|---|---|---|---|"]
        for s in sens:
            lines.append(
                f"| {s['size_anchor']} | {pct(s['cumulative_return_net'])} | {pct(s['annualized_return_net'])} | "
                f"{pct(s['max_drawdown_net'])} | {num(s['sharpe_net'])} | {pct(s['excess_cumulative'])} | "
                f"{pct(s['win_rate_vs_baseline'])} | {s['avg_turnover']} |"
            )
        lines += ["", "> 注：0=纯因子排序；1≈纯小市值基线。0.5 为保留小市值暴露的折中方案，"
                      "但锚定比例是在同一 OOS 区间敏感性对比后选定，存在选择偏差风险，需以纸面跟踪与未来数据继续验证。"]
    cs = o.get("cost_stress") or []
    if cs:
        lines += ["", "## 成本压力与稳健性", "",
                  "| 成本倍数 | 策略累计(净) | 策略年化(净) | 最大回撤 | 夏普 | 基准累计(净) | 超额累计 |",
                  "|---|---|---|---|---|---|---|"]
        for s in cs:
            lines.append(
                f"| ×{s['cost_multiplier']:g} | {pct(s['strategy_cumulative_net'])} | "
                f"{pct(s['strategy_annualized_net'])} | {pct(s['strategy_max_drawdown'])} | "
                f"{num(s['strategy_sharpe'])} | {pct(s['baseline_cumulative_net'])} | "
                f"{pct(s['excess_cumulative'])} |")
    bs = o.get("bootstrap") or {}
    if bs:
        lines += ["", f"Bootstrap（{bs.get('n_resamples')} 次有放回抽样，seed={bs.get('seed')}）："
                      f"超额累计 5%/50%/95% 分位 = {pct(bs.get('excess_cumulative_p5'))} / "
                      f"{pct(bs.get('excess_cumulative_p50'))} / {pct(bs.get('excess_cumulative_p95'))}；"
                      f"P(超额累计>0)={pct(bs.get('prob_excess_cumulative_gt0'))}；"
                      f"P(期均超额>0)={pct(bs.get('prob_excess_mean_gt0'))}"]
    rg = o.get("regime") or {}
    if rg:
        lines += ["", "## 市场状态分组", "", "| 分组 | 期数 | 策略累计(净) | 基准累计(净) | 超额累计 | 胜率 |",
                  "|---|---|---|---|---|---|"]
        rows = [rg.get("baseline_up"), rg.get("baseline_down")] + list(rg.get("by_year") or [])
        for s in rows:
            if not s or not s.get("n_periods"):
                continue
            lines.append(
                f"| {s.get('label')} | {s['n_periods']} | {pct(s.get('strategy_cumulative_net'))} | "
                f"{pct(s.get('baseline_cumulative_net'))} | {pct(s.get('excess_cumulative'))} | "
                f"{pct(s.get('win_rate_vs_baseline'))} |")
    ts = o.get("top_n_sensitivity") or []
    if ts:
        lines += ["", "## 持仓数量敏感性", "", "| top_n | 累计(净) | 年化(净) | 最大回撤 | 夏普 | 超额累计 | 平均换手 |",
                  "|---|---|---|---|---|---|---|"]
        for s in ts:
            lines.append(
                f"| {s['top_n']} | {pct(s['cumulative_return_net'])} | {pct(s['annualized_return_net'])} | "
                f"{pct(s['max_drawdown_net'])} | {num(s['sharpe_net'])} | {pct(s['excess_cumulative'])} | "
                f"{s['avg_turnover']} |")
    fm = report.get("final_model") or {}
    fm_title = ("## 当前候选模型（等权先验 1/N，固定权重）" if mode == "equal"
                else "## 当前实盘模型（仅用最新训练窗口生成）")
    lines += ["", fm_title, "",
              f"- 训练区间（诊断参考）：{(fm.get('fitted_on') or {}).get('train_start')} ~ {(fm.get('fitted_on') or {}).get('train_end')}"
              f"（{(fm.get('fitted_on') or {}).get('n_periods')} 期）",
              f"- 权重：{json.dumps(fm.get('weights', {}), ensure_ascii=False)}",
              "", "## 方法学与已知局限（重要）", ""]
    for x in report.get("data_gaps", []):
        lines.append(f"- {x}")
    lines += ["", report.get("disclaimer", "")]
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="因子复合选股滚动样本外验证")
    ap.add_argument("--start", default="2022-01-01")
    ap.add_argument("--end", default=None)
    ap.add_argument("--horizon", type=int, default=20)
    ap.add_argument("--rebalance", type=int, default=20)
    ap.add_argument("--train-periods", type=int, default=24, help="训练窗口调仓期数")
    ap.add_argument("--test-periods", type=int, default=6, help="测试窗口调仓期数")
    ap.add_argument("--step", type=int, default=6, help="滚动步长（建议等于 test-periods 保证样本外不重叠）")
    ap.add_argument("--top-n", type=int, default=10)
    ap.add_argument("--pool-multiplier", type=int, default=5)
    ap.add_argument("--size-anchor", type=float, default=0.5,
                    help="市值锚定权重 0~1（0=纯因子排序, 0.5=因子与小市值各半, 1=纯小市值）")
    ap.add_argument("--weight-mode", choices=("equal", "learned"), default="equal",
                    help="equal=9因子等权先验 1/N（默认，无训练参数）；learned=训练期 Rank IC 门控学习权重")
    ap.add_argument("--db", default=str(TDX_DB))
    ap.add_argument("--research-db", default=str(research_db.RESEARCH_DB))
    ap.add_argument("--output", default=str(OUT_DIR / "factor_walkforward.json"))
    ap.add_argument("--model-path", default=str(MODEL_PATH))
    ap.add_argument("--no-write-model", action="store_true")
    args = ap.parse_args()

    t0 = time.time()
    _log(f"加载复权行情 {args.db}")
    close, volume, amount = factor_eval.load_price_matrices(args.db)
    dates_all = list(close.index)
    end = args.end or factor_eval.detect_last_full_date(close)
    positions = factor_eval.select_rebalance_positions(
        dates_all, args.start, end, args.horizon, args.rebalance)
    if not positions:
        _log("区间内无可用调仓日")
        return 1
    rebalance_dates = [dates_all[p] for p in positions]
    codes = list(close.columns)
    _log(f"调仓期 {len(positions)} 个 ({rebalance_dates[0]} ~ {rebalance_dates[-1]})，行情 {len(dates_all)}日 × {len(codes)}只")

    _conn = research_db.connect(args.research_db)
    try:
        financials = research_db.load_financials(_conn)
    finally:
        _conn.close()
    first_dates = _load_first_dates(args.db)
    _log(f"财务数据 {len(financials)} 行; 证券首日 {len(first_dates)} 条")

    # 因子面板（复合 key 命名，与实盘一致）
    _log("计算价格因子面板")
    factor_panels: dict[str, pd.DataFrame] = {}
    for key, raw in PRICE_RAW.items():
        factor_panels[key] = library.compute_price_factor(raw, close, volume, amount, positions)
        _log(f"  完成 {key} <- {raw}")
    _log("计算基本面因子与可交易掩码")
    fin_panels, st_panel = factor_eval.build_financial_panels(financials, rebalance_dates, close, codes)
    for key, raw in FUND_RAW.items():
        factor_panels[key] = fin_panels[raw]
    base_mask = library.build_universe_mask(
        close, volume, positions, rebalance_dates, st_panel, exclude_boards=("bse",))
    elig_fin, mcap = build_eligibility(financials, rebalance_dates, close, codes, first_dates)
    elig_mask = base_mask & elig_fin
    fwd = library.forward_returns(close, positions, args.horizon, rebalance_dates)
    avg_elig = float(elig_mask.sum(axis=1).mean())
    if avg_elig < args.top_n * args.pool_multiplier:
        _log(f"警告: 历史可投池平均仅 {avg_elig:.0f} 只，可能不足以构造候选池")

    cfg = costs.load_cost_config()
    cost_rate = {
        dt: float(costs.round_trip_cost(100000.0, cfg, trade_date=dt)["total_rate"])
        for dt in rebalance_dates
    }
    ppy = 252.0 / args.horizon

    windows_spec = wf.build_windows(len(rebalance_dates), args.train_periods,
                                    args.test_periods, args.step)
    if not windows_spec:
        _log("调仓期数不足以构造 walk-forward 窗口")
        return 1

    # 构建样本外执行计划: (日期, 所属窗口权重)，按日期升序去重
    equal_weights = {k: round(1.0 / len(PRIORS), 6) for k in PRIORS}
    plan: dict[str, dict[str, float]] = {}
    plan_learned: dict[str, dict[str, float]] = {}
    windows_out = []
    details_by_win = []
    for ts, te, xs, xe in windows_spec:
        train_dates = rebalance_dates[ts:te]
        test_dates = rebalance_dates[xs:xe]
        learned_weights, detail = wf.compute_train_weights(
            factor_panels, PRIORS, train_dates, elig_mask, fwd)
        weights = equal_weights if args.weight_mode == "equal" else learned_weights
        if not weights:
            _log(f"窗口 {train_dates[0]}~{train_dates[-1]} 无有效权重，跳过")
            continue
        for dt in test_dates:
            plan[dt] = weights
            plan_learned[dt] = learned_weights
        windows_out.append({
            "train_start": train_dates[0], "train_end": train_dates[-1],
            "test_start": test_dates[0], "test_end": test_dates[-1],
            "weights": weights, "learned_weights": learned_weights,
            "train_ic_detail": detail,
        })
        details_by_win.append((weights, test_dates, train_dates))
        if args.weight_mode == "equal":
            _log(f"窗口 {train_dates[0]}~{train_dates[-1]} -> 测试 {test_dates[0]}~{test_dates[-1]} "
                 f"等权权重={weights}；学习权重(诊断)={learned_weights}")
        else:
            _log(f"窗口训练 {train_dates[0]}~{train_dates[-1]} -> 测试 {test_dates[0]}~{test_dates[-1]} 权重={weights}")

    oos_dates = sorted(plan)
    if not oos_dates:
        _log("没有可评估的样本外区间")
        return 1
    records_wf = _run_strategy(
        oos_dates, plan, factor_panels, elig_mask, fwd, mcap,
        args.top_n, args.pool_multiplier, cost_rate, size_anchor=args.size_anchor)
    equal_w = {dt: equal_weights for dt in oos_dates}
    if args.weight_mode == "equal":
        records_eq = records_wf
        records_learned = _run_strategy(
            oos_dates, plan_learned, factor_panels, elig_mask, fwd, mcap,
            args.top_n, args.pool_multiplier, cost_rate, size_anchor=args.size_anchor)
    else:
        records_eq = _run_strategy(
            oos_dates, equal_w, factor_panels, elig_mask, fwd, mcap,
            args.top_n, args.pool_multiplier, cost_rate, size_anchor=args.size_anchor)
        records_learned = records_wf
    # 市值锚定比例敏感性（同一 OOS 区间与 walk-forward 权重，仅改混合比例）
    sensitivity = []
    for anchor in (0.0, 0.25, 0.5, 0.75, 1.0):
        rec = records_wf if abs(anchor - args.size_anchor) < 1e-9 else _run_strategy(
            oos_dates, plan, factor_panels, elig_mask, fwd, mcap,
            args.top_n, args.pool_multiplier, cost_rate, size_anchor=anchor)
        st = _excess_stats(rec, "strategy", ppy)
        sensitivity.append({
            "size_anchor": anchor,
            "cumulative_return_net": st["strategy"].get("cumulative_return"),
            "annualized_return_net": st["strategy"].get("annualized_return"),
            "max_drawdown_net": st["strategy"].get("max_drawdown"),
            "sharpe_net": st["strategy"].get("sharpe"),
            "excess_cumulative": st.get("excess_cumulative"),
            "win_rate_vs_baseline": st.get("win_rate_vs_baseline"),
            "avg_turnover": st.get("avg_turnover"),
        })

    # 成本压力: 交易成本 ×1/x2/x3（同一批持仓，不改变选股）
    def _scale_cost(records: list[dict], mult: float) -> list[dict]:
        out = []
        for r in records:
            s = dict(r["strategy"]); b = dict(r["baseline"])
            s["net"] = s["gross"] - s["cost"] * mult
            b["net"] = b["gross"] - b["cost"] * mult
            out.append({"date": r["date"], "strategy": s, "baseline": b})
        return out

    cost_stress = []
    for mult in (1.0, 2.0, 3.0):
        st = _excess_stats(_scale_cost(records_wf, mult), "strategy", ppy)
        cost_stress.append({
            "cost_multiplier": mult,
            "strategy_cumulative_net": st["strategy"].get("cumulative_return"),
            "strategy_annualized_net": st["strategy"].get("annualized_return"),
            "strategy_max_drawdown": st["strategy"].get("max_drawdown"),
            "strategy_sharpe": st["strategy"].get("sharpe"),
            "baseline_cumulative_net": st["baseline"].get("cumulative_return"),
            "excess_cumulative": st.get("excess_cumulative"),
        })

    # Bootstrap（按调仓期有放回抽样 2000 次）：超额收益置信区间与胜出概率
    s_net = np.array([r["strategy"]["net"] for r in records_wf], dtype=float)
    b_net = np.array([r["baseline"]["net"] for r in records_wf], dtype=float)
    rng = np.random.default_rng(20261228)
    n_s = len(s_net)
    boot_idx = rng.integers(0, n_s, size=(2000, n_s))
    boot_s = np.prod(1.0 + s_net[boot_idx], axis=1) - 1.0
    boot_b = np.prod(1.0 + b_net[boot_idx], axis=1) - 1.0
    boot_exc = (1.0 + boot_s) / (1.0 + boot_b) - 1.0
    boot_mean_exc = (s_net[boot_idx] - b_net[boot_idx]).mean(axis=1)
    bootstrap = {
        "n_resamples": 2000, "seed": 20261228,
        "excess_cumulative_p5": round(float(np.percentile(boot_exc, 5)), 6),
        "excess_cumulative_p50": round(float(np.percentile(boot_exc, 50)), 6),
        "excess_cumulative_p95": round(float(np.percentile(boot_exc, 95)), 6),
        "prob_excess_cumulative_gt0": round(float((boot_exc > 0).mean()), 4),
        "excess_mean_period_p5": round(float(np.percentile(boot_mean_exc, 5)), 6),
        "excess_mean_period_p95": round(float(np.percentile(boot_mean_exc, 95)), 6),
        "prob_excess_mean_gt0": round(float((boot_mean_exc > 0).mean()), 4),
    }

    # 市场状态分组：按基准期收益正负、按自然年
    def _regime(label: str, recs: list[dict]) -> dict:
        if not recs:
            return {"label": label, "n_periods": 0}
        st = _excess_stats(recs, "strategy", ppy)
        return {
            "label": label, "n_periods": len(recs),
            "strategy_cumulative_net": st["strategy"].get("cumulative_return"),
            "baseline_cumulative_net": st["baseline"].get("cumulative_return"),
            "excess_cumulative": st.get("excess_cumulative"),
            "win_rate_vs_baseline": st.get("win_rate_vs_baseline"),
        }

    up_recs = [r for r in records_wf if r["baseline"]["net"] > 0]
    down_recs = [r for r in records_wf if r["baseline"]["net"] <= 0]
    by_year: dict[str, list[dict]] = {}
    for r in records_wf:
        by_year.setdefault(r["date"][:4], []).append(r)
    regime = {
        "baseline_up": _regime("基准上涨期", up_recs),
        "baseline_down": _regime("基准下跌/持平期", down_recs),
        "by_year": [dict(_regime(y, by_year[y]), year=y) for y in sorted(by_year)],
    }

    # 持仓数量/分散度敏感性（同一权重与候选池倍数）
    topn_sensitivity = []
    for tn in (5, 10):
        rec = records_wf if tn == args.top_n else _run_strategy(
            oos_dates, plan, factor_panels, elig_mask, fwd, mcap,
            tn, args.pool_multiplier, cost_rate, size_anchor=args.size_anchor)
        st = _excess_stats(rec, "strategy", ppy)
        topn_sensitivity.append({
            "top_n": tn,
            "cumulative_return_net": st["strategy"].get("cumulative_return"),
            "annualized_return_net": st["strategy"].get("annualized_return"),
            "max_drawdown_net": st["strategy"].get("max_drawdown"),
            "sharpe_net": st["strategy"].get("sharpe"),
            "excess_cumulative": st.get("excess_cumulative"),
            "win_rate_vs_baseline": st.get("win_rate_vs_baseline"),
            "avg_turnover": st.get("avg_turnover"),
        })

    # 各窗口独立统计
    for i, (weights, test_dates, _train_dates) in enumerate(details_by_win):
        w_dates = set(test_dates)
        sub_rec = [r for r in records_wf if r["date"] in w_dates]
        if not sub_rec:
            windows_out[i]["test_metrics"] = {"n_periods": 0}
            continue
        windows_out[i]["test_metrics"] = {
            "n_periods": len(sub_rec),
            "walkforward": _excess_stats(sub_rec, "strategy", ppy),
            "equal_prior": _excess_stats(
                [r for r in records_eq if r["date"] in w_dates], "strategy", ppy),
            "learned_ic": _excess_stats(
                [r for r in records_learned if r["date"] in w_dates], "strategy", ppy),
        }

    oos_summary = {
        "n_periods": len(records_wf),
        "start": records_wf[0]["date"], "end": records_wf[-1]["date"],
        "model_mode": args.weight_mode,
        "walkforward": _excess_stats(records_wf, "strategy", ppy),
        "equal_prior": _excess_stats(records_eq, "strategy", ppy),
        "learned_ic": _excess_stats(records_learned, "strategy", ppy),
        "baseline": wf.summarize_returns(
            [r["baseline"]["net"] for r in records_wf],
            [r["baseline"]["gross"] for r in records_wf], ppy)["net"],
        "size_anchor_sensitivity": sensitivity,
        "cost_stress": cost_stress,
        "bootstrap": bootstrap,
        "regime": regime,
        "top_n_sensitivity": topn_sensitivity,
        "period_records": [
            {"date": r["date"],
             "strategy_net": round(r["strategy"]["net"], 6),
             "strategy_gross": round(r["strategy"]["gross"], 6),
             "strategy_turnover": round(r["strategy"]["turnover"], 4),
             "strategy_picks": r["strategy"]["picks"],
             "baseline_net": round(r["baseline"]["net"], 6),
             "baseline_gross": round(r["baseline"]["gross"], 6),
             "baseline_picks": r["baseline"]["picks"]}
            for r in records_wf
        ],
    }

    # 最新训练窗口权重（始终计算作为诊断参考；equal 模式下仅用于记录，不进入模型权重）
    n = len(rebalance_dates)
    latest_train = rebalance_dates[max(0, n - args.train_periods):n]
    learned_final, final_detail = wf.compute_train_weights(
        factor_panels, PRIORS, latest_train, elig_mask, fwd)
    if args.weight_mode == "equal":
        final_weights = dict(equal_weights)
        model_type = "equal_prior"
    else:
        final_weights = learned_final
        model_type = "walkforward_ic_gated"
    final_model = {
        "model_type": model_type,
        "weight_mode": args.weight_mode,
        "fitted_on": {
            "train_start": latest_train[0] if latest_train else None,
            "train_end": latest_train[-1] if latest_train else None,
            "n_periods": len(latest_train),
        },
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "priors": PRIORS,
        "weights": final_weights,
        "learned_weights_latest_train": learned_final,
        "train_ic_detail": final_detail,
        "top_n": args.top_n,
        "pool_multiplier": args.pool_multiplier,
        "size_anchor": args.size_anchor,
        "min_weight_coverage": 0.5,
    }

    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "elapsed_seconds": round(time.time() - t0, 1),
        "methodology": {
            "eval_start": args.start, "eval_end": end,
            "horizon_days": args.horizon, "rebalance_days": args.rebalance,
            "train_periods": args.train_periods, "test_periods": args.test_periods,
            "step": args.step, "top_n": args.top_n, "pool_multiplier": args.pool_multiplier,
            "size_anchor": args.size_anchor,
            "weight_mode": args.weight_mode,
            "factor_keys": list(PRIORS),
            "factor_priors": PRIORS,
            "cost_model": "config/trading_cost.json（佣金/过户费/印花税按日档/滑点）",
            "eligibility": "剔除北交所/停牌/涨停/已知ST; as-of PB<=3; TTM归母净利润>=1亿; 上市>=1年",
            "market_cap_proxy": "总股本≈最近报告期归母净利润/每股收益（或 TTM 口径），乘以 as-of 收盘价",
        },
        "data": {
            "start": rebalance_dates[0], "end": rebalance_dates[-1],
            "n_periods": len(rebalance_dates), "avg_eligible_universe": round(avg_elig, 1),
        },
        "windows": windows_out,
        "oos": oos_summary,
        "final_model": final_model,
        "data_gaps": [
            "缺少历史股本/流通市值，市值采用财报净利润与 EPS 推导的代理值，存在误差",
            "以收盘价调仓成交并近似涨跌停/停牌限制，未模拟盘中滑点与冲击成本",
            "上市满 1 年使用本地通达信 symbols.first_date；ST 使用 as-of 财报简称（季度快照）",
            "行情历史自 2021-01 起，样本期 2022-01~2026-11，跨市场周期有限，不保证未来有效",
            f"模型权重口径（{args.weight_mode}）、市值锚定比例 0.5 与 9 因子集合（加入 roe/gross_margin/ocf_quality）"
            "均是在同一历史样本外区间比较后选定，存在选择偏差，未做多重检验校正；"
            "详见 data/research/factor_optimization.md",
        ],
        "disclaimer": "本报告仅用于历史统计验证，不构成任何投资建议；历史表现不代表未来收益。",
    }

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path = out_path.with_suffix(".md")
    md_path.write_text(_render_md(report), encoding="utf-8")
    _log(f"完成({args.weight_mode}): OOS {oos_summary['n_periods']} 期; "
         f"模型累计净={oos_summary['walkforward']['strategy'].get('cumulative_return')}, "
         f"基线累计净={oos_summary['baseline'].get('cumulative_return')}, "
         f"模型超额={oos_summary['walkforward'].get('excess_cumulative')}, "
         f"胜率={oos_summary['walkforward'].get('win_rate_vs_baseline')}, 耗时={report['elapsed_seconds']}s")

    if not args.no_write_model:
        mp = Path(args.model_path)
        mp.parent.mkdir(parents=True, exist_ok=True)
        model_doc = {
            "_note": "由 scripts/factor_walkforward.py 基于历史数据/先验自动生成；请重跑脚本更新权重，不要手工篡改。",
            **final_model,
        }
        mp.write_text(json.dumps(model_doc, ensure_ascii=False, indent=2), encoding="utf-8")
        _log(f"已写入模型权重 {mp}: {final_weights}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
