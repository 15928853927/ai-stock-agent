"""
evaluate.py — 因子有效性评估：Rank IC、分层收益、换手成本后收益

方法:
  - 横截面 Spearman Rank IC: 因子值(截至 t) vs 前瞻 horizon 日收益(t -> t+h)
  - 分层: 每期按因子值等权分 Q 组，统计各组平均前瞻收益与单调性
  - 成本: 依据 src/backtest/costs.py 的买卖双边成本，按调仓换手扣减（先扣成本）
  - 约束: 每期有效股票数 < min_stocks 则跳过该期；样本期数不足会在结果标注

注意: 所有指标仅为历史统计，不构成任何投资建议；IC 显著不代表未来有效。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from src.factor.library import FACTOR_META


def _spearman(a: np.ndarray, b: np.ndarray) -> float:
    """无 scipy 依赖的 Spearman 秩相关；样本不足或常量返回 NaN。"""
    if len(a) < 3:
        return np.nan
    ra = pd.Series(a).rank(method="average").to_numpy(dtype=float)
    rb = pd.Series(b).rank(method="average").to_numpy(dtype=float)
    if ra.std() == 0 or rb.std() == 0:
        return np.nan
    return float(np.corrcoef(ra, rb)[0, 1])


def quantile_groups(values: np.ndarray, quantiles: int) -> np.ndarray:
    """按因子值升序等分位，返回 0..quantiles-1 的组号（近似等人数）。"""
    n = len(values)
    ranks = pd.Series(values).rank(method="first").to_numpy(dtype=float)
    return np.minimum(((ranks - 1) * quantiles / n).astype(int), quantiles - 1)


def _turnover(now: set, prev: set) -> float:
    """等权组合单边换手率（0~1）：1 - 持仓重合比例；首期为 1。"""
    if not prev:
        return 1.0
    if not now:
        return 0.0
    return float(1.0 - len(now & prev) / max(len(now), 1))


def evaluate_factor(name: str, factor_df: pd.DataFrame, fwd_df: pd.DataFrame,
                    mask_df: pd.DataFrame, quantiles: int = 5,
                    cost_rate_by_date: dict[str, float] | float = 0.0,
                    min_stocks: int = 30) -> dict:
    """评估单个因子，返回指标字典（含元数据与样本标记）。"""
    if name not in FACTOR_META:
        raise KeyError(f"未知因子: {name}")
    meta = dict(FACTOR_META[name])
    codes = factor_df.columns.to_numpy()
    dates = [d for d in factor_df.index if d in fwd_df.index and d in mask_df.index]

    def _cost(dt: str) -> float:
        if isinstance(cost_rate_by_date, dict):
            return float(cost_rate_by_date.get(dt, 0.0))
        return float(cost_rate_by_date or 0.0)

    ic_vals: list[float] = []
    coverage: list[int] = []
    q_vals: list[list[float]] = [[] for _ in range(quantiles)]
    top_gross: list[float] = []
    top_net: list[float] = []
    ls_gross: list[float] = []
    ls_net: list[float] = []
    prev_top: set = set()
    prev_bottom: set = set()

    for dt in dates:
        f = factor_df.loc[dt].to_numpy(dtype=float)
        r = fwd_df.loc[dt].to_numpy(dtype=float)
        m = mask_df.loc[dt].to_numpy(dtype=bool)
        valid = m & np.isfinite(f) & np.isfinite(r)
        n = int(valid.sum())
        coverage.append(n)
        if n < min_stocks or n < quantiles:
            continue
        fv, rv = f[valid], r[valid]
        ic = _spearman(fv, rv)
        if np.isfinite(ic):
            ic_vals.append(ic)

        groups = quantile_groups(fv, quantiles)
        q_codes_arr = codes[valid]
        means: list[float] = []
        q_sets: list[set] = []
        for q in range(quantiles):
            sel = groups == q
            if not sel.any():
                means.append(np.nan)
                q_sets.append(set())
                continue
            qm = float(rv[sel].mean())
            means.append(qm)
            q_vals[q].append(qm)
            q_sets.append(set(q_codes_arr[sel].tolist()))
        if not (np.isfinite(means[0]) and np.isfinite(means[-1])):
            continue

        cr = _cost(dt)
        top_to = _turnover(q_sets[-1], prev_top)
        bot_to = _turnover(q_sets[0], prev_bottom)
        tg = means[-1]
        bg = means[0]
        tn = tg - top_to * cr
        bn = bg - bot_to * cr
        # 多空组合各占 50%，成本按两腿换手加权
        ls_g = tg - bg
        ls_n = ls_g - 0.5 * (top_to + bot_to) * cr
        top_gross.append(tg)
        top_net.append(tn)
        ls_gross.append(ls_g)
        ls_net.append(ls_n)
        prev_top, prev_bottom = q_sets[-1], q_sets[0]

    n_ic = len(ic_vals)
    ic_mean = float(np.mean(ic_vals)) if n_ic else np.nan
    ic_std = float(np.std(ic_vals, ddof=1)) if n_ic > 1 else np.nan
    ic_ir = ic_mean / ic_std if (n_ic > 1 and ic_std and ic_std > 0) else np.nan
    ic_t = ic_ir * np.sqrt(n_ic) if np.isfinite(ic_ir) else np.nan
    ic_pos = float(np.mean(np.array(ic_vals) > 0)) if n_ic else np.nan

    def _mean_std(arr: list[float]) -> tuple[float, float, float]:
        if not arr:
            return np.nan, np.nan, np.nan
        m = float(np.mean(arr))
        s = float(np.std(arr, ddof=1)) if len(arr) > 1 else np.nan
        ir = m / s if (np.isfinite(s) and s > 0) else np.nan
        return m, s, ir

    ls_m, ls_s, ls_ir = _mean_std(ls_gross)
    ls_nm, _, _ = _mean_std(ls_net)
    top_m, _, _ = _mean_std(top_gross)
    top_nm, _, _ = _mean_std(top_net)
    q_means = {
        f"Q{i + 1}": (round(float(np.mean(v)), 6) if v else None)
        for i, v in enumerate(q_vals)
    }
    monotonicity = np.nan
    if all(v for v in q_vals):
        q_idx = np.arange(1, quantiles + 1, dtype=float)
        q_arr = np.array([float(np.mean(v)) for v in q_vals])
        monotonicity = _spearman(q_idx, q_arr)

    prior = meta.get("prior", "unknown")
    direction_hit = None
    if n_ic and prior in ("positive", "negative"):
        direction_hit = bool(
            (ic_mean > 0 and prior == "positive") or (ic_mean < 0 and prior == "negative")
        )

    return {
        **meta,
        "name": name,
        "n_periods": n_ic,
        "mean_coverage": round(float(np.mean(coverage)), 1) if coverage else 0.0,
        "ic_mean": None if not np.isfinite(ic_mean) else round(ic_mean, 5),
        "ic_std": None if not np.isfinite(ic_std) else round(ic_std, 5),
        "ic_ir": None if not np.isfinite(ic_ir) else round(ic_ir, 4),
        "ic_t": None if not np.isfinite(ic_t) else round(ic_t, 3),
        "ic_positive_rate": None if not np.isfinite(ic_pos) else round(ic_pos, 4),
        "direction_hit": direction_hit,
        "quantile_mean_returns": q_means,
        "monotonicity": None if not np.isfinite(monotonicity) else round(float(monotonicity), 4),
        "long_short_mean": None if not np.isfinite(ls_m) else round(ls_m, 6),
        "long_short_ir": None if not np.isfinite(ls_ir) else round(ls_ir, 4),
        "long_short_mean_net": None if not np.isfinite(ls_nm) else round(ls_nm, 6),
        "top_quantile_mean": None if not np.isfinite(top_m) else round(top_m, 6),
        "top_quantile_mean_net": None if not np.isfinite(top_nm) else round(top_nm, 6),
        "sample_note": (
            "样本期数不足(<12期)，统计显著性有限" if n_ic < 12 else "ok"
        ),
    }


def rank_factors(results: dict[str, dict]) -> list[dict]:
    """按 |IC均值| 降序输出因子排名（仅作展示排序，不代表推荐）。"""
    rows = []
    for name, r in results.items():
        rows.append({
            "name": name,
            "category": r.get("category"),
            "prior": r.get("prior"),
            "ic_mean": r.get("ic_mean"),
            "ic_ir": r.get("ic_ir"),
            "ic_t": r.get("ic_t"),
            "n_periods": r.get("n_periods"),
        })
    rows.sort(key=lambda x: abs(x["ic_mean"] or 0.0), reverse=True)
    return rows
