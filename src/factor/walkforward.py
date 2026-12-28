"""
walkforward.py — 因子复合选股的滚动样本外验证工具函数

窗口定义: 滚动训练 [i, i+train) -> 冻结权重 -> 样本外测试 [i+train, i+train+test)
每一步权重只使用训练期数据（截止训练期最后一日），测试期完全不参与权重估计。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from src.factor.evaluate import _spearman


def build_windows(n_periods: int, train_periods: int = 24, test_periods: int = 6,
                  step: int = 6) -> list[tuple[int, int, int, int]]:
    """返回 [(train_start, train_end_excl, test_start, test_end_excl), ...]。"""
    if train_periods <= 0 or test_periods <= 0 or step <= 0:
        raise ValueError("train/test/step 必须为正整数")
    out: list[tuple[int, int, int, int]] = []
    i = 0
    while i + train_periods + test_periods <= n_periods:
        ts, te = i, i + train_periods
        xs, xe = te, te + test_periods
        out.append((ts, te, xs, xe))
        i += step
    return out


def oriented_percentile(s: pd.Series, prior: int) -> pd.Series:
    """横截面方向化百分位（0~1，越大越优）；不足 2 个有效值返回全 NaN。"""
    v = pd.to_numeric(s, errors="coerce")
    n = int(v.notna().sum())
    if n < 2:
        return pd.Series(np.nan, index=v.index, dtype=float)
    r = v.rank(method="average", ascending=True)
    if prior > 0:
        return ((r - 1.0) / (n - 1.0)).where(v.notna())
    return ((n - r) / (n - 1.0)).where(v.notna())


def compute_period_scores(factor_panels: dict[str, pd.DataFrame], weights: dict[str, float],
                          date: str, pool_codes: list[str], priors: dict[str, int],
                          min_weight_coverage: float = 0.5) -> pd.Series:
    """在给定调仓日/候选池内计算因子复合分（百分位，方向由 prior 决定）。"""
    codes = list(pool_codes)
    if not codes:
        return pd.Series(dtype=float)
    total_w = sum(w for w in weights.values() if w > 0)
    if total_w <= 0:
        return pd.Series(np.nan, index=codes, dtype=float)
    num = pd.Series(0.0, index=codes)
    den = pd.Series(0.0, index=codes)
    for key, w in weights.items():
        if w <= 0:
            continue
        panel = factor_panels.get(key)
        if panel is None or date not in panel.index:
            continue
        s = pd.to_numeric(panel.loc[date], errors="coerce").reindex(codes)
        oriented = oriented_percentile(s, priors.get(key, 1))
        if oriented.notna().sum() < 2:
            continue
        num = num.add((oriented * w).fillna(0.0), fill_value=0.0)
        den = den.add((oriented.notna() * w).astype(float), fill_value=0.0)
    coverage = den / total_w
    comp = (num / den.where(den > 0)).where(coverage >= min_weight_coverage)
    return comp


def select_picks(scores: pd.Series, market_cap: pd.Series, pool_codes: list[str],
                 top_n: int, size_anchor: float = 0.0) -> list[str]:
    """按复合分降序（同分按市值升序）选 top_n；分数缺失的候选用市值升序补足。

    size_anchor ∈ [0,1]: 市值锚定权重。0=纯因子排序；0.5=因子分与小市值分各半；
    1=纯小市值排序。用于在保留小市值暴露的同时引入因子排序。
    """
    anchor = min(1.0, max(0.0, float(size_anchor)))
    if anchor > 0 and pool_codes:
        mc = pd.Series([float(market_cap.get(c, np.nan)) for c in pool_codes], index=pool_codes)
        size_score = 1.0 - mc.rank(pct=True, method="average")
        fscore = scores.reindex(pool_codes) if isinstance(scores, pd.Series) else pd.Series(np.nan, index=pool_codes)
        combined = (1.0 - anchor) * fscore + anchor * size_score
        combined = combined.where(fscore.notna(), size_score) if anchor < 1.0 else size_score
        scores = combined
    valid = [c for c in pool_codes if c in scores.index and pd.notna(scores.get(c))]
    valid.sort(key=lambda c: (-float(scores[c]), float(market_cap.get(c, np.inf))))
    picks = valid[:top_n]
    if len(picks) < top_n:
        rest = [c for c in pool_codes if c not in picks]
        rest.sort(key=lambda c: float(market_cap.get(c, np.inf)))
        picks.extend(rest[: top_n - len(picks)])
    return picks


def compute_train_weights(factor_panels: dict[str, pd.DataFrame], priors: dict[str, int],
                          train_dates: list[str], eligible_mask: pd.DataFrame,
                          fwd_df: pd.DataFrame, min_stocks: int = 30,
                          fallback_equal: bool = True) -> tuple[dict[str, float], dict]:
    """仅用训练期数据估计因子权重：weight_raw = max(0, prior * mean_IC)。"""
    detail: dict[str, dict] = {}
    raw: dict[str, float] = {}
    for key, prior in priors.items():
        panel = factor_panels.get(key)
        if panel is None:
            continue
        ics: list[float] = []
        for dt in train_dates:
            if dt not in panel.index or dt not in fwd_df.index or dt not in eligible_mask.index:
                continue
            f = pd.to_numeric(panel.loc[dt], errors="coerce")
            r = pd.to_numeric(fwd_df.loc[dt], errors="coerce")
            m = eligible_mask.loc[dt].reindex(f.index).fillna(False).astype(bool)
            valid = m & f.notna() & r.notna()
            if int(valid.sum()) < min_stocks:
                continue
            ic = _spearman(f[valid].to_numpy(float), r[valid].to_numpy(float))
            if np.isfinite(ic):
                ics.append(float(ic))
        if not ics:
            detail[key] = {"n_periods": 0, "mean_ic": None, "oriented_ic": None, "weight_raw": 0.0}
            continue
        mean_ic = float(np.mean(ics))
        oriented_ic = mean_ic * prior
        weight_raw = max(0.0, oriented_ic)
        raw[key] = weight_raw
        detail[key] = {
            "n_periods": len(ics),
            "mean_ic": round(mean_ic, 5),
            "oriented_ic": round(oriented_ic, 5),
            "weight_raw": round(weight_raw, 5),
        }
    total = sum(raw.values())
    if total <= 0:
        if fallback_equal:
            keys = list(priors)
            raw = {k: 1.0 for k in keys}
            total = float(len(keys))
        else:
            return {}, detail
    weights = {k: round(v / total, 6) for k, v in raw.items() if v > 0}
    return weights, detail


def summarize_returns(net_returns: list[float], gross_returns: list[float],
                      periods_per_year: float) -> dict:
    """组合期度收益汇总：累计/年化/波动/夏普/最大回撤。"""
    if not net_returns:
        return {"n_periods": 0}
    net = np.asarray(net_returns, dtype=float)
    gross = np.asarray(gross_returns, dtype=float) if gross_returns else net

    def _stats(arr: np.ndarray) -> dict:
        nav = np.cumprod(1.0 + arr)
        cum = float(nav[-1] - 1.0)
        ann = float((1.0 + cum) ** (periods_per_year / len(arr)) - 1.0) if cum > -1 else -1.0
        mean = float(arr.mean())
        std = float(arr.std(ddof=1)) if len(arr) > 1 else np.nan
        sharpe = float(mean / std * np.sqrt(periods_per_year)) if np.isfinite(std) and std > 0 else None
        peak = np.maximum.accumulate(np.concatenate([[1.0], nav]))
        curve = np.concatenate([[1.0], nav])
        max_dd = float(np.min(curve / peak - 1.0))
        return {
            "cumulative_return": round(cum, 6),
            "annualized_return": round(ann, 6),
            "mean_period_return": round(mean, 6),
            "period_volatility": None if not np.isfinite(std) else round(std, 6),
            "sharpe": None if sharpe is None else round(sharpe, 4),
            "max_drawdown": round(max_dd, 6),
        }

    return {"n_periods": len(net), "net": _stats(net), "gross": _stats(gross)}
