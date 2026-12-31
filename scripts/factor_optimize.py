"""
factor_optimize.py — 因子模型离线优化实验（仅使用本地历史数据，严格离线）

约束:
  - 仅读取 data/tdx/tdx.db 与 data/research/research.db（mode=ro），不发起任何网络请求
  - 不写入 config/factor_model.json；仅输出实验对比报告到 data/research/
  - 所有权重仍只使用训练窗口内数据估计，测试窗口仅用于评估
  - 同一套 walk-forward 窗口（train=24/test=6/step=6）与同一 OOS 区间，便于公平对比

实验维度:
  A. 因子集合: 现有 6 因子 / 加入长周期反转(mom_60, mom_120) / 加入质量因子(ocf_quality) 等
  B. 训练样本域: 全可投池(eligible) vs 与实盘一致的小市值候选池(pool)
  C. 权重估计: mean Rank IC / ICIR 加权 / t 值门控 / 胜率门控 / 近期衰减 / 收缩
  D. 权重集中度控制（单因子上限）与稳健性（分年度、涨跌期、成本压力、Bootstrap）

用法:
  python scripts/factor_optimize.py
  python scripts/factor_optimize.py --output data/research/factor_optimization.json
"""
from __future__ import annotations

import argparse
import json
import math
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
import factor_walkforward as fw_script  # noqa: E402
from src.backtest import costs  # noqa: E402
from src.data import research_db  # noqa: E402
from src.factor import library, walkforward as wf  # noqa: E402
from src.factor.evaluate import _spearman  # noqa: E402

TDX_DB = BASE_DIR / "data" / "tdx" / "tdx.db"
RESEARCH_DB = BASE_DIR / "data" / "research" / "research.db"
OUT_PATH = BASE_DIR / "data" / "research" / "factor_optimization.json"

# 复合因子 key -> (library 原始因子, 先验方向, 说明)
PRICE_KEYS: dict[str, tuple[str, int, str]] = {
    "low_vol": ("vol_60", -1, "低波动"),
    "reversal": ("ret_5", -1, "短期反转"),
    "volume_reversal": ("volume_ratio", -1, "放量反转"),
    "amihud": ("amihud_60", 1, "非流动性"),
    "mom_20": ("mom_20", -1, "20日反转"),
    "mom_60": ("mom_60", -1, "60日反转"),
    "mom_120": ("mom_120", -1, "120日反转"),
}
FUND_KEYS: dict[str, tuple[str, int, str]] = {
    "bp": ("bp", 1, "账面市值比"),
    "ep_ttm": ("ep_ttm", 1, "TTM 盈利收益率"),
    "roe": ("roe", 1, "ROE"),
    "revenue_yoy": ("revenue_yoy", 1, "营收同比"),
    "net_profit_yoy": ("net_profit_yoy", 1, "净利润同比"),
    "gross_margin": ("gross_margin", 1, "毛利率"),
    "ocf_quality": ("ocf_quality", 1, "现金流质量"),
}
BASE_KEYS = ["bp", "ep_ttm", "low_vol", "reversal", "volume_reversal", "amihud"]


def _build_pool_mask(elig_mask: pd.DataFrame, fwd: pd.DataFrame, mcap: pd.DataFrame,
                     top_n: int, pool_multiplier: int) -> pd.DataFrame:
    """与 factor_walkforward._run_strategy 完全一致的候选池掩码（每期最小市值前 N）。"""
    out = pd.DataFrame(False, index=elig_mask.index, columns=elig_mask.columns, dtype=bool)
    cap = min(top_n * max(1, pool_multiplier), 10 ** 9)
    for dt in elig_mask.index:
        eligible = elig_mask.loc[dt].fillna(False).astype(bool)
        ok = eligible & fwd.loc[dt].notna() & mcap.loc[dt].notna()
        codes_t = ok[ok].index.tolist()
        if not codes_t:
            continue
        codes_t.sort(key=lambda c: float(mcap.at[dt, c]))
        out.loc[dt, codes_t[: min(len(codes_t), cap)]] = True
    return out


def _estimate_weights(panels: dict[str, pd.DataFrame], priors: dict[str, int],
                      train_dates: list[str], mask: pd.DataFrame, fwd: pd.DataFrame,
                      params: dict) -> tuple[dict[str, float], dict]:
    """按实验配置用训练期 IC 序列估计权重（只用训练期数据）。"""
    min_stocks = int(params.get("min_stocks", 30))
    half_life = params.get("decay_half_life")
    tstat_min = params.get("tstat_min")
    pos_rate_min = params.get("pos_rate_min")
    shrink_k = params.get("shrink_k")
    scheme = params.get("scheme", "ic_mean")
    detail: dict[str, dict] = {}
    raw: dict[str, float] = {}
    for key, prior in priors.items():
        panel = panels.get(key)
        if panel is None:
            continue
        ics: list[float] = []
        for dt in train_dates:
            if dt not in panel.index or dt not in fwd.index or dt not in mask.index:
                continue
            f = pd.to_numeric(panel.loc[dt], errors="coerce")
            r = pd.to_numeric(fwd.loc[dt], errors="coerce")
            m = mask.loc[dt].reindex(f.index).fillna(False).astype(bool)
            valid = m & f.notna() & r.notna()
            if int(valid.sum()) < min_stocks:
                continue
            ic = _spearman(f[valid].to_numpy(float), r[valid].to_numpy(float))
            if np.isfinite(ic):
                ics.append(float(ic))
        if not ics:
            detail[key] = {"n_periods": 0, "mean_ic": None, "oriented_ic": None, "weight_raw": 0.0}
            continue
        arr = np.asarray(ics, dtype=float)
        if half_life:
            wts = np.power(0.5, np.arange(len(arr) - 1, -1, -1) / float(half_life))
            wts = wts / wts.sum()
            mean_ic = float(np.sum(arr * wts))
        else:
            mean_ic = float(np.mean(arr))
        std_ic = float(arr.std(ddof=1)) if len(arr) > 1 else 0.0
        oriented = mean_ic * prior
        n = len(arr)
        weight_raw = max(0.0, oriented)
        gated = False
        if tstat_min is not None:
            if std_ic > 0:
                tstat = oriented / std_ic * math.sqrt(n)
            else:
                tstat = float("inf") if oriented > 0 else 0.0
            if tstat < float(tstat_min):
                weight_raw, gated = 0.0, True
        if pos_rate_min is not None:
            hit = float(np.mean(arr * prior > 0))
            if hit < float(pos_rate_min):
                weight_raw, gated = 0.0, True
        if scheme == "icir" and std_ic > 0:
            weight_raw = weight_raw / std_ic
        if shrink_k:
            weight_raw = weight_raw * n / (n + float(shrink_k))
        if weight_raw > 0:
            raw[key] = weight_raw
        detail[key] = {
            "n_periods": n,
            "mean_ic": round(mean_ic, 5),
            "ic_std": round(std_ic, 5),
            "oriented_ic": round(oriented, 5),
            "hit_rate": round(float(np.mean(arr * prior > 0)), 4),
            "gated_out": gated,
            "weight_raw": round(weight_raw, 5),
        }
    total = sum(raw.values())
    if total <= 0:
        if params.get("fallback_equal", True):
            raw = {k: 1.0 for k in priors}
            total = float(len(priors))
        else:
            return {}, detail
    weights = {k: round(v / total, 6) for k, v in raw.items() if v > 0}
    mw = params.get("max_weight")
    if mw and weights:
        weights = _cap_weights(weights, float(mw))
    return weights, detail


def _cap_weights(weights: dict[str, float], cap: float) -> dict[str, float]:
    """迭代水填充：单因子权重不超过 cap，多余按比例分配给未触顶因子。"""
    if cap <= 0 or not weights:
        return weights
    keys = list(weights)
    raw = {k: float(weights[k]) for k in keys}
    total = sum(raw.values())
    if total <= 0:
        return weights
    norm = {k: v / total for k, v in raw.items()}
    for _ in range(20):
        over = {k: v for k, v in norm.items() if v > cap + 1e-12}
        if not over:
            break
        fixed = {k: min(v, cap) for k, v in norm.items()}
        free = [k for k in keys if k not in over]
        rest = 1.0 - sum(fixed[k] for k in over)
        free_total = sum(norm[k] for k in free)
        if not free or free_total <= 0:
            norm = fixed
            break
        for k in free:
            fixed[k] = rest * norm[k] / free_total
        norm = fixed
    return {k: round(v, 6) for k, v in norm.items() if v > 0}


def _factor_ic_diagnostics(panels: dict[str, pd.DataFrame], priors: dict[str, int],
                           dates: list[str], masks: dict[str, pd.DataFrame],
                           fwd: pd.DataFrame, min_stocks: int = 30) -> dict:
    """全区间因子 Rank IC 诊断（仅作解释用，不参与权重估计）。"""
    out: dict[str, dict] = {}
    for mask_name, mask in masks.items():
        rows: dict[str, dict] = {}
        for key, prior in priors.items():
            panel = panels.get(key)
            if panel is None:
                continue
            ics: list[float] = []
            for dt in dates:
                if dt not in panel.index or dt not in fwd.index or dt not in mask.index:
                    continue
                f = pd.to_numeric(panel.loc[dt], errors="coerce")
                r = pd.to_numeric(fwd.loc[dt], errors="coerce")
                m = mask.loc[dt].reindex(f.index).fillna(False).astype(bool)
                valid = m & f.notna() & r.notna()
                if int(valid.sum()) < min_stocks:
                    continue
                ic = _spearman(f[valid].to_numpy(float), r[valid].to_numpy(float))
                if np.isfinite(ic):
                    ics.append(float(ic))
            if not ics:
                rows[key] = {"n_periods": 0}
                continue
            arr = np.asarray(ics, dtype=float)
            mean_ic = float(arr.mean())
            std_ic = float(arr.std(ddof=1)) if len(arr) > 1 else np.nan
            rows[key] = {
                "n_periods": len(arr),
                "mean_ic": round(mean_ic, 5),
                "oriented_mean_ic": round(mean_ic * prior, 5),
                "ic_ir": round(mean_ic / std_ic, 4) if np.isfinite(std_ic) and std_ic > 0 else None,
                "hit_rate": round(float(np.mean(arr * prior > 0)), 4),
            }
        out[mask_name] = rows
    return out


def _bootstrap(records: list[dict], seed: int = 20261228, n_resamples: int = 2000) -> dict:
    s_net = np.array([r["strategy"]["net"] for r in records], dtype=float)
    b_net = np.array([r["baseline"]["net"] for r in records], dtype=float)
    if len(s_net) < 2:
        return {}
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(s_net), size=(n_resamples, len(s_net)))
    boot_s = np.prod(1.0 + s_net[idx], axis=1) - 1.0
    boot_b = np.prod(1.0 + b_net[idx], axis=1) - 1.0
    boot_exc = (1.0 + boot_s) / (1.0 + boot_b) - 1.0
    return {
        "prob_excess_cumulative_gt0": round(float((boot_exc > 0).mean()), 4),
        "excess_cumulative_p5": round(float(np.percentile(boot_exc, 5)), 6),
        "excess_cumulative_p50": round(float(np.percentile(boot_exc, 50)), 6),
        "excess_cumulative_p95": round(float(np.percentile(boot_exc, 95)), 6),
    }


def _run_variant(cfg: dict, *, factor_panels_all: dict[str, pd.DataFrame],
                 priors_all: dict[str, int], elig_mask: pd.DataFrame, pool_mask: pd.DataFrame,
                 fwd: pd.DataFrame, mcap: pd.DataFrame, cost_rate: dict[str, float],
                 rebalance_dates: list[str], windows_spec, args, ppy: float) -> dict:
    keys = cfg["factor_keys"]
    priors = {k: priors_all[k] for k in keys}
    panels = {k: factor_panels_all[k] for k in keys if k in factor_panels_all}
    train_mask = pool_mask if cfg["train_universe"] == "pool" else elig_mask
    params = dict(cfg.get("train_params") or {})
    fixed_equal = bool(cfg.get("fixed_equal"))

    plan: dict[str, dict[str, float]] = {}
    windows_out = []
    for ts, te, xs, xe in windows_spec:
        train_dates = rebalance_dates[ts:te]
        test_dates = rebalance_dates[xs:xe]
        if fixed_equal:
            weights = {k: round(1.0 / len(keys), 6) for k in keys}
            detail: dict = {}
        else:
            weights, detail = _estimate_weights(panels, priors, train_dates, train_mask, fwd, params)
        if not weights:
            continue
        for dt in test_dates:
            plan[dt] = weights
        windows_out.append({
            "train_start": train_dates[0], "train_end": train_dates[-1],
            "test_start": test_dates[0], "test_end": test_dates[-1],
            "weights": weights, "max_weight": round(max(weights.values()), 4),
            "n_factors": len(weights), "detail": detail,
        })
    oos_dates = sorted(plan)
    if not oos_dates:
        return {"name": cfg["name"], "error": "no_oos_dates"}
    records = fw_script._run_strategy(
        oos_dates, plan, panels, elig_mask, fwd, mcap,
        args.top_n, args.pool_multiplier, cost_rate, size_anchor=args.size_anchor)
    st = fw_script._excess_stats(records, "strategy", ppy)

    # 稳健性: 分年度 / 涨跌期 / 成本 x2 / Bootstrap
    def _sub(recs: list[dict], label: str) -> dict:
        if not recs:
            return {"label": label, "n_periods": 0}
        x = fw_script._excess_stats(recs, "strategy", ppy)
        return {"label": label, "n_periods": len(recs),
                "strategy_cumulative_net": x["strategy"].get("cumulative_return"),
                "excess_cumulative": x.get("excess_cumulative"),
                "win_rate_vs_baseline": x.get("win_rate_vs_baseline")}

    by_year: dict[str, list[dict]] = {}
    for r in records:
        by_year.setdefault(r["date"][:4], []).append(r)
    regime = {
        "baseline_up": _sub([r for r in records if r["baseline"]["net"] > 0], "基准上涨期"),
        "baseline_down": _sub([r for r in records if r["baseline"]["net"] <= 0], "基准下跌/持平期"),
        "by_year": [dict(_sub(by_year[y], y), year=y) for y in sorted(by_year)],
    }
    scaled = []
    for r in records:
        s = dict(r["strategy"]); b = dict(r["baseline"])
        s["net"] = s["gross"] - s["cost"] * 2.0
        b["net"] = b["gross"] - b["cost"] * 2.0
        scaled.append({"date": r["date"], "strategy": s, "baseline": b})
    st_cost2 = fw_script._excess_stats(scaled, "strategy", ppy)

    # 最新训练窗口权重（用于候选模型）
    n = len(rebalance_dates)
    latest_train = rebalance_dates[max(0, n - args.train_periods):n]
    if fixed_equal:
        final_weights = {k: round(1.0 / len(keys), 6) for k in keys}
        final_detail = {}
    else:
        final_weights, final_detail = _estimate_weights(panels, priors, latest_train, train_mask, fwd, params)

    max_weights = [w["max_weight"] for w in windows_out]
    n_factors = [w["n_factors"] for w in windows_out]
    return {
        "name": cfg["name"],
        "description": cfg.get("description", ""),
        "factor_keys": keys,
        "priors": priors,
        "train_universe": cfg["train_universe"],
        "train_params": params,
        "oos": {
            "n_periods": st.get("n_periods"),
            "start": records[0]["date"], "end": records[-1]["date"],
            "strategy": st.get("strategy"), "baseline": st.get("baseline"),
            "excess_cumulative": st.get("excess_cumulative"),
            "excess_ir": st.get("excess_ir"),
            "win_rate_vs_baseline": st.get("win_rate_vs_baseline"),
            "avg_turnover": st.get("avg_turnover"),
            "cost_x2_excess_cumulative": st_cost2.get("excess_cumulative"),
            "cost_x2_strategy_cum": st_cost2["strategy"].get("cumulative_return"),
            "bootstrap": _bootstrap(records),
            "regime": regime,
        },
        "weight_stats": {
            "avg_max_weight": round(float(np.mean(max_weights)), 4) if max_weights else None,
            "avg_n_factors": round(float(np.mean(n_factors)), 2) if n_factors else None,
            "final_weights": final_weights,
        },
        "windows": [{k: v for k, v in w.items() if k != "detail"} for w in windows_out],
        "final_detail": final_detail,
    }


def _render_md(report: dict) -> str:
    def pct(v):
        return "-" if v is None else f"{v:.2%}"

    def num(v):
        return "-" if v is None else f"{v}"

    lines = [
        "# 因子模型离线优化实验对比",
        "",
        f"- 生成时间：{report['generated_at']}",
        f"- 数据区间：{report['data']['start']} ~ {report['data']['end']}（{report['data']['n_periods']} 个调仓期）",
        f"- OOS 区间：{report['oos_range']['start']} ~ {report['oos_range']['end']}（{report['oos_range']['n_periods']} 期）",
        "- 全部实验严格离线（仅本地 tdx.db / research.db），仅使用训练窗口估计权重，测试窗口不参与训练",
        "- 训练/测试/步长：24 / 6 / 6 期；top_n=10，候选池倍数=5，size_anchor=0.5，扣双边交易成本",
        "",
        "## 实验对比（同一 OOS 区间）",
        "",
        "| 实验 | 因子数 | 训练域 | 累计(净) | 年化(净) | 最大回撤 | 夏普 | 超额累计 | 超额IR | 胜率 | 换手 | 成本×2超额 | P(超额>0) | 平均最大权重 |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in report["variants"]:
        if r.get("error"):
            lines.append(f"| {r['name']} | - | - | {r['error']} | - | - | - | - | - | - | - | - | - | - |")
            continue
        o = r["oos"]
        s = o["strategy"]
        lines.append(
            f"| {r['name']} | {len(r['factor_keys'])} | {r['train_universe']} | "
            f"{pct(s.get('cumulative_return'))} | {pct(s.get('annualized_return'))} | "
            f"{pct(s.get('max_drawdown'))} | {num(s.get('sharpe'))} | "
            f"{pct(o.get('excess_cumulative'))} | {num(o.get('excess_ir'))} | "
            f"{pct(o.get('win_rate_vs_baseline'))} | {o.get('avg_turnover')} | "
            f"{pct(o.get('cost_x2_excess_cumulative'))} | "
            f"{pct((o.get('bootstrap') or {}).get('prob_excess_cumulative_gt0'))} | "
            f"{num(r['weight_stats'].get('avg_max_weight'))} |"
        )
    lines += ["", "## 各实验分年度超额与描述", ""]
    for r in report["variants"]:
        if r.get("error"):
            continue
        by_year = {x.get("year"): x.get("excess_cumulative")
                   for x in (r["oos"].get("regime") or {}).get("by_year", [])}
        ytxt = ", ".join(f"{k}:{pct(v)}" for k, v in by_year.items())
        lines.append(f"- **{r['name']}**：{r.get('description', '')}")
        lines.append(f"  - 分年度超额：{ytxt}")
        lines.append(f"  - 最新训练窗口权重：{json.dumps(r['weight_stats'].get('final_weights') or {}, ensure_ascii=False)}")
    diag = report.get("factor_ic_diagnostics") or {}
    if diag:
        lines += ["", "## 全区间因子 Rank IC 诊断（仅解释用，不参与权重估计）", "",
                  "| 因子 | 先验 | 全可投池IC | 候选池IC | 候选池方向IC | 候选池ICIR | 候选池方向胜率 |",
                  "|---|---|---|---|---|---|---|"]
        priors_map = {k: v["prior"] for k, v in report["methodology"]["factor_defs"].items()}
        elig_d = diag.get("eligible") or {}
        pool_d = diag.get("pool") or {}
        for key in priors_map:
            e, p = elig_d.get(key) or {}, pool_d.get(key) or {}
            lines.append(
                f"| {key} | {priors_map[key]} | {num(e.get('mean_ic'))} | {num(p.get('mean_ic'))} | "
                f"{num(p.get('oriented_mean_ic'))} | {num(p.get('ic_ir'))} | {pct(p.get('hit_rate'))} |")
    lines += ["", "## 方法学与局限", ""]
    for x in report.get("caveats", []):
        lines.append(f"- {x}")
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="因子模型离线优化实验")
    ap.add_argument("--start", default="2022-01-01")
    ap.add_argument("--end", default=None)
    ap.add_argument("--horizon", type=int, default=20)
    ap.add_argument("--rebalance", type=int, default=20)
    ap.add_argument("--train-periods", type=int, default=24)
    ap.add_argument("--test-periods", type=int, default=6)
    ap.add_argument("--step", type=int, default=6)
    ap.add_argument("--top-n", type=int, default=10)
    ap.add_argument("--pool-multiplier", type=int, default=5)
    ap.add_argument("--size-anchor", type=float, default=0.5)
    ap.add_argument("--db", default=str(TDX_DB))
    ap.add_argument("--research-db", default=str(RESEARCH_DB))
    ap.add_argument("--output", default=str(OUT_PATH))
    args = ap.parse_args()

    t0 = time.time()
    print(f"[{datetime.now().isoformat(timespec='seconds')}] 加载本地行情 {args.db}", flush=True)
    close, volume, amount = factor_eval.load_price_matrices(args.db)
    dates_all = list(close.index)
    end = args.end or factor_eval.detect_last_full_date(close)
    positions = factor_eval.select_rebalance_positions(
        dates_all, args.start, end, args.horizon, args.rebalance)
    rebalance_dates = [dates_all[p] for p in positions]
    codes = list(close.columns)
    print(f"调仓期 {len(positions)} 个 ({rebalance_dates[0]} ~ {rebalance_dates[-1]})", flush=True)

    conn = research_db.connect(args.research_db)
    try:
        financials = research_db.load_financials(conn)
    finally:
        conn.close()
    first_dates = fw_script._load_first_dates(args.db)

    print("计算因子面板（全部 14 个原始因子）", flush=True)
    factor_panels: dict[str, pd.DataFrame] = {}
    for key, (raw, _prior, _desc) in PRICE_KEYS.items():
        factor_panels[key] = library.compute_price_factor(raw, close, volume, amount, positions)
    fin_panels, st_panel = factor_eval.build_financial_panels(financials, rebalance_dates, close, codes)
    for key, (raw, _prior, _desc) in FUND_KEYS.items():
        factor_panels[key] = fin_panels[raw]
    priors_all = {k: v[1] for k, v in {**PRICE_KEYS, **FUND_KEYS}.items()}

    base_mask = library.build_universe_mask(
        close, volume, positions, rebalance_dates, st_panel, exclude_boards=("bse",))
    elig_fin, mcap = fw_script.build_eligibility(financials, rebalance_dates, close, codes, first_dates)
    elig_mask = base_mask & elig_fin
    fwd = library.forward_returns(close, positions, args.horizon, rebalance_dates)
    pool_mask = _build_pool_mask(elig_mask, fwd, mcap, args.top_n, args.pool_multiplier)
    cfg_cost = costs.load_cost_config()
    cost_rate = {
        dt: float(costs.round_trip_cost(100000.0, cfg_cost, trade_date=dt)["total_rate"])
        for dt in rebalance_dates
    }
    ppy = 252.0 / args.horizon
    windows_spec = wf.build_windows(len(rebalance_dates), args.train_periods,
                                    args.test_periods, args.step)
    print(f"面板就绪 ({time.time() - t0:.1f}s)，开始运行 {len(windows_spec)} 个 walk-forward 窗口的实验", flush=True)

    all_keys = BASE_KEYS + ["mom_20", "mom_60", "mom_120", "roe", "revenue_yoy",
                            "net_profit_yoy", "gross_margin", "ocf_quality"]
    variants_cfg = [
        {"name": "V0_baseline", "description": "现有生效口径（6因子/全可投池/mean IC）",
         "factor_keys": BASE_KEYS, "train_universe": "eligible", "train_params": {}},
        {"name": "V1_add_long_reversal", "description": "加入长周期反转 mom_120（先验负向）",
         "factor_keys": BASE_KEYS + ["mom_120"], "train_universe": "eligible", "train_params": {}},
        {"name": "V2_add_mid_long_reversal", "description": "加入 mom_60/mom_120 反转",
         "factor_keys": BASE_KEYS + ["mom_60", "mom_120"], "train_universe": "eligible", "train_params": {}},
        {"name": "V3_add_all_mom_reversal", "description": "加入 mom_20/mom_60/mom_120 反转",
         "factor_keys": BASE_KEYS + ["mom_20", "mom_60", "mom_120"], "train_universe": "eligible", "train_params": {}},
        {"name": "V4_add_ocf_quality", "description": "加入现金流质量 ocf_quality",
         "factor_keys": BASE_KEYS + ["ocf_quality"], "train_universe": "eligible", "train_params": {}},
        {"name": "V5_add_quality_all", "description": "加入 roe/毛利率/现金流质量",
         "factor_keys": BASE_KEYS + ["roe", "gross_margin", "ocf_quality"], "train_universe": "eligible", "train_params": {}},
        {"name": "V6_all_factors", "description": "全部 13 因子（含质量与反转）",
         "factor_keys": all_keys, "train_universe": "eligible", "train_params": {}},
        {"name": "V7_train_on_pool", "description": "6因子 + 在与实盘一致的小市值候选池上训练 IC",
         "factor_keys": BASE_KEYS, "train_universe": "pool", "train_params": {}},
        {"name": "V8_icir_weighting", "description": "6因子 + ICIR 加权（mean_ic/std_ic）",
         "factor_keys": BASE_KEYS, "train_universe": "eligible", "train_params": {"scheme": "icir"}},
        {"name": "V9_tstat_gate_1", "description": "6因子 + t 值 >= 1.0 门控",
         "factor_keys": BASE_KEYS, "train_universe": "eligible", "train_params": {"tstat_min": 1.0}},
        {"name": "V10_posrate_gate_055", "description": "6因子 + 方向胜率 >= 0.55 门控",
         "factor_keys": BASE_KEYS, "train_universe": "eligible", "train_params": {"pos_rate_min": 0.55}},
        {"name": "V11_decay_hl12", "description": "6因子 + 近期衰减（半衰期 12 期）",
         "factor_keys": BASE_KEYS, "train_universe": "eligible", "train_params": {"decay_half_life": 12}},
        {"name": "V12_shrink_k6", "description": "6因子 + IC 收缩 n/(n+6)",
         "factor_keys": BASE_KEYS, "train_universe": "eligible", "train_params": {"shrink_k": 6}},
        {"name": "V13_cap_0.35", "description": "6因子 + 单因子权重上限 0.35",
         "factor_keys": BASE_KEYS, "train_universe": "eligible", "train_params": {"max_weight": 0.35}},
        {"name": "V14_momentum_prior_pos", "description": "6因子 + mom_60/mom_120 按 library 默认正先验（检验门控是否自动归零）",
         "factor_keys": BASE_KEYS + ["mom_60", "mom_120"], "train_universe": "eligible",
         "train_params": {}, "prior_override": {"mom_60": 1, "mom_120": 1}},
        {"name": "V15_equal_prior_6", "description": "现有 6 因子等权先验（1/N，无训练参数）",
         "factor_keys": BASE_KEYS, "train_universe": "eligible", "fixed_equal": True},
        {"name": "V16_equal_prior_9", "description": "9 因子（6+roe/gross_margin/ocf_quality）等权先验（1/N，无训练参数）",
         "factor_keys": BASE_KEYS + ["roe", "gross_margin", "ocf_quality"],
         "train_universe": "eligible", "fixed_equal": True},
    ]

    variants_out = []
    for cfg in variants_cfg:
        priors_backup = dict(priors_all)
        if cfg.get("prior_override"):
            priors_all.update(cfg["prior_override"])
        res = _run_variant(cfg, factor_panels_all=factor_panels, priors_all=priors_all,
                           elig_mask=elig_mask, pool_mask=pool_mask, fwd=fwd, mcap=mcap,
                           cost_rate=cost_rate, rebalance_dates=rebalance_dates,
                           windows_spec=windows_spec, args=args, ppy=ppy)
        priors_all = priors_backup
        variants_out.append(res)
        if res.get("error"):
            print(f"  {cfg['name']}: ERROR {res['error']}", flush=True)
        else:
            s = res["oos"]["strategy"]
            print(f"  {cfg['name']}: cum={s.get('cumulative_return')} "
                  f"dd={s.get('max_drawdown')} sharpe={s.get('sharpe')} "
                  f"excess={res['oos'].get('excess_cumulative')} "
                  f"win={res['oos'].get('win_rate_vs_baseline')}", flush=True)

    baseline = variants_out[0]
    diagnostics = _factor_ic_diagnostics(
        factor_panels, priors_all, rebalance_dates,
        {"eligible": elig_mask, "pool": pool_mask}, fwd)
    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "elapsed_seconds": round(time.time() - t0, 1),
        "data": {"start": rebalance_dates[0], "end": rebalance_dates[-1],
                 "n_periods": len(rebalance_dates)},
        "oos_range": {"start": baseline["oos"]["start"], "end": baseline["oos"]["end"],
                      "n_periods": baseline["oos"]["n_periods"]},
        "factor_ic_diagnostics": diagnostics,
        "methodology": {
            "offline": True, "data_sources": ["data/tdx/tdx.db: daily_adj (qfq)",
                                              "data/research/research.db: financials (as-of announce_date)"],
            "horizon_days": args.horizon, "rebalance_days": args.rebalance,
            "train_periods": args.train_periods, "test_periods": args.test_periods,
            "step": args.step, "top_n": args.top_n, "pool_multiplier": args.pool_multiplier,
            "size_anchor": args.size_anchor,
            "factor_defs": {k: {"raw": v[0], "prior": v[1], "desc": v[2],
                                "category": "price" if k in PRICE_KEYS else "fundamental"}
                            for k, v in {**PRICE_KEYS, **FUND_KEYS}.items()},
        },
        "variants": variants_out,
        "caveats": [
            "所有实验共享同一 OOS 区间（2023-12-26~2026-11-19，36 期），实验数量较多存在多重检验与选择偏差；"
            "任何变体在同一 OOS 上的优势都必须视为候选假设，需后续独立窗口（前瞻账本/新数据）确认。",
            "因子先验方向来自经济学假设与因子库元数据；mom_* 使用负先验代表 A 股中长期反转假设，属预先声明的假设而非从测试期调参。",
            "训练 IC 在可投池/候选池上计算，均只使用训练窗口；测试窗口收益仅用于评估。",
            "历史股本缺失，市值仍为财报推导代理值；交易按收盘价与近似涨跌停/停牌处理。",
            "Bootstrap P(超额>0) 基于 36 期有放回抽样，未校正多重比较。",
        ],
    }
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    out_path.with_suffix(".md").write_text(_render_md(report), encoding="utf-8")
    print(f"完成: {out_path} ({report['elapsed_seconds']}s)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
