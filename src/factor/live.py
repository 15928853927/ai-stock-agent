"""
live.py — 将 P2 因子复合打分接入选股排序（只影响候选池内排序，不改硬性筛选）

流程:
  1) 硬性筛选(small_cap.filter_candidates)后得到按市值升序的候选
  2) 取最小市值的 top_n * pool_multiplier 只作为小市值候选池
  3) 用 as-of 因子复合分（百分位排名 + 方向 + 历史训练权重）在池内排序选 top_n
  4) 若行情/财务数据不可用或覆盖率不足 -> 回退原始小市值排序并标注状态

权重来源优先级: rules.json 的 factor_model.weights（显式覆盖）
              -> config/factor_model.json（由 scripts/factor_walkforward.py 训练生成）
              -> DEFAULT_PRIOR_WEIGHTS（兜底）
所有因子值仅使用 <= as_of 的复权行情 / <= as_of 已公告财报，缺失不补造。
"""
from __future__ import annotations

import json
import math
import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd

from src.data import research_db
from src.factor import library
from src.factor.walkforward import oriented_percentile

BASE_DIR = Path(__file__).resolve().parent.parent.parent
TDX_DB = BASE_DIR / "data" / "tdx" / "tdx.db"
RESEARCH_DB = research_db.RESEARCH_DB
MODEL_PATH = BASE_DIR / "config" / "factor_model.json"

# 复合因子定义: key -> (library 因子名, 先验方向 +1 越大越好 / -1 越小越好)
FACTOR_SPECS: dict[str, dict] = {
    "bp": {"library_factor": "bp", "prior": 1, "desc": "账面市值比（价值）"},
    "ep_ttm": {"library_factor": "ep_ttm", "prior": 1, "desc": "TTM 盈利收益率"},
    "low_vol": {"library_factor": "vol_60", "prior": -1, "desc": "低波动（60日波动率取反）"},
    "reversal": {"library_factor": "ret_5", "prior": -1, "desc": "短期反转（5日收益取反）"},
    "volume_reversal": {"library_factor": "volume_ratio", "prior": -1, "desc": "放量反转（量比取反）"},
    "amihud": {"library_factor": "amihud_60", "prior": 1, "desc": "Amihud 非流动性"},
    "roe": {"library_factor": "roe", "prior": 1, "desc": "最新报告期净资产收益率 ROE"},
    "gross_margin": {"library_factor": "gross_margin", "prior": 1, "desc": "销售毛利率"},
    "ocf_quality": {"library_factor": "ocf_quality", "prior": 1, "desc": "现金流质量（每股经营现金流/每股净资产）"},
}
DEFAULT_PRIOR_WEIGHTS = {
    "bp": 1.0, "ep_ttm": 0.5, "low_vol": 1.0,
    "reversal": 0.5, "volume_reversal": 0.5, "amihud": 0.5,
    "roe": 0.5, "gross_margin": 0.5, "ocf_quality": 0.5,
}
PRICE_RAW = {"vol_60", "ret_5", "volume_ratio", "amihud_60"}
FUND_RAW = {"bp", "ep_ttm", "roe", "gross_margin", "ocf_quality"}


def _sanitize_weights(raw: dict | None, metrics: dict | None = None) -> tuple[dict[str, float], dict]:
    weights: dict[str, float] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k not in FACTOR_SPECS:
                continue
            try:
                fv = float(v)
            except (TypeError, ValueError):
                continue
            if math.isfinite(fv) and fv > 0:
                weights[k] = fv
    meta = dict(metrics or {})
    total = sum(weights.values())
    if total > 0:
        weights = {k: round(v / total, 6) for k, v in weights.items() if v > 0}
        meta["weight_sum"] = 1.0
    return weights, meta


def load_model_weights(path: str | Path | None = None) -> tuple[dict[str, float], dict]:
    """读取 walk-forward 训练产出的因子权重文件。"""
    p = Path(path) if path else MODEL_PATH
    meta: dict = {"source": "default_prior"}
    if p.exists():
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            obj = {}
        if isinstance(obj, dict):
            weights, _ = _sanitize_weights(obj.get("weights"))
            if weights:
                return weights, {
                    "source": p.name,
                    "model_type": obj.get("model_type"),
                    "fitted_on": obj.get("fitted_on"),
                    "generated_at": obj.get("generated_at"),
                }
    weights, _ = _sanitize_weights(DEFAULT_PRIOR_WEIGHTS)
    return weights, meta


def resolve_weights(factor_cfg: dict | None, model_path: str | Path | None = None) -> tuple[dict[str, float], dict]:
    cfg = factor_cfg or {}
    if cfg.get("weights"):
        weights, meta = _sanitize_weights(cfg["weights"])
        if weights:
            meta["source"] = "rules"
            return weights, meta
    return load_model_weights(model_path)


def _load_price_panel(codes: list[str], as_of: str | None, db_path: str | Path | None,
                      lookback_days: int = 160) -> tuple[pd.DataFrame | None, pd.DataFrame | None,
                                                           pd.DataFrame | None, str | None]:
    """读取候选代码截至 as_of 的最近 lookback_days 个交易日复权行情宽表。"""
    p = Path(db_path) if db_path else TDX_DB
    if not p.exists() or not codes:
        return None, None, None, None
    conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=10)
    try:
        if as_of:
            row = conn.execute(
                "SELECT MAX(trade_date) FROM daily_adj WHERE trade_date <= ?", (as_of,)
            ).fetchone()
        else:
            row = conn.execute("SELECT MAX(trade_date) FROM daily_adj").fetchone()
        eff_date = row[0] if row else None
        if not eff_date:
            return None, None, None, None
        date_rows = conn.execute(
            "SELECT DISTINCT trade_date FROM daily_adj WHERE trade_date <= ? "
            "ORDER BY trade_date DESC LIMIT ?", (eff_date, lookback_days)
        ).fetchall()
        dates = sorted(r[0] for r in date_rows)
        if len(dates) < 2:
            return None, None, None, None
        frames = []
        for i in range(0, len(codes), 400):
            chunk = codes[i:i + 400]
            ph = ",".join("?" * len(chunk))
            df = pd.read_sql_query(
                "SELECT code, trade_date, close, volume, amount FROM daily_adj "
                f"WHERE trade_date >= ? AND trade_date <= ? AND code IN ({ph})",
                conn, params=[dates[0], eff_date] + chunk,
            )
            if not df.empty:
                frames.append(df)
    except sqlite3.Error:
        return None, None, None, None
    finally:
        conn.close()
    if not frames:
        return None, None, None, None
    raw = pd.concat(frames, ignore_index=True)
    raw["close"] = pd.to_numeric(raw["close"], errors="coerce")
    raw = raw[raw["close"] > 0]

    def _pivot(col: str) -> pd.DataFrame:
        mat = raw.pivot_table(index="trade_date", columns="code", values=col, aggfunc="last")
        return mat.reindex(index=dates, columns=codes)

    return _pivot("close"), _pivot("volume"), _pivot("amount"), eff_date


def _load_financials(db_path: str | Path | None) -> pd.DataFrame:
    p = Path(db_path) if db_path else RESEARCH_DB
    if not p.exists():
        return pd.DataFrame()
    try:
        conn = research_db.connect(p)
        try:
            return research_db.load_financials(conn)
        finally:
            conn.close()
    except Exception:
        return pd.DataFrame()


def compute_composite_scores(factor_values: dict[str, pd.Series], codes: list[str],
                             weights: dict[str, float],
                             min_weight_coverage: float = 0.5) -> pd.DataFrame:
    """横截面百分位打分：先按先验方向取反，再加权平均（容忍部分因子缺失）。"""
    if not codes:
        return pd.DataFrame(columns=["composite", "weight_coverage"])
    out = pd.DataFrame(index=pd.Index(codes, name="code"))
    total_w = sum(w for k, w in weights.items() if w > 0)
    if total_w <= 0:
        out["composite"] = np.nan
        out["weight_coverage"] = 0.0
        return out
    num = pd.Series(0.0, index=codes)
    den = pd.Series(0.0, index=codes)
    for key, w in weights.items():
        spec = FACTOR_SPECS.get(key)
        raw = factor_values.get(key)
        if not spec or raw is None or w <= 0:
            continue
        s = pd.to_numeric(raw, errors="coerce").reindex(codes)
        oriented = oriented_percentile(s, spec["prior"])
        if oriented.notna().sum() < 2:
            continue
        out[key] = oriented
        num = num.add((oriented * w).fillna(0.0), fill_value=0.0)
        den = den.add((oriented.notna() * w).astype(float), fill_value=0.0)
    out["weight_coverage"] = (den / total_w).round(4)
    comp = num / den.where(den > 0)
    comp = comp.where(out["weight_coverage"] >= min_weight_coverage)
    out["composite"] = comp
    return out


def score_candidates(codes: list[str], as_of: str | None = None,
                     weights: dict[str, float] | None = None,
                     min_weight_coverage: float = 0.5,
                     tdx_db: str | Path | None = None,
                     research_db_path: str | Path | None = None,
                     lookback_days: int = 160) -> dict:
    """计算候选股票 as-of 因子复合分。返回结构化结果（含状态/覆盖率/明细）。"""
    if not codes:
        return {"status": "empty", "as_of": None, "scores": {}, "warnings": ["no_codes"]}
    weights = weights or _sanitize_weights(DEFAULT_PRIOR_WEIGHTS)[0]
    warnings: list[str] = []
    close, volume, amount, eff_date = _load_price_panel(codes, as_of, tdx_db, lookback_days)
    factor_values: dict[str, pd.Series] = {}
    if close is not None and not close.empty:
        pos = [len(close) - 1]
        needed_price = {FACTOR_SPECS[k]["library_factor"] for k in weights if k in FACTOR_SPECS}
        for raw_name in sorted(needed_price & PRICE_RAW):
            try:
                mat = library.compute_price_factor(raw_name, close, volume, amount, pos)
                factor_values[raw_name] = pd.to_numeric(mat.iloc[0], errors="coerce")
            except Exception as e:  # 单因子失败不影响其他因子
                warnings.append(f"price_factor_failed:{raw_name}:{type(e).__name__}")
    else:
        warnings.append("price_data_unavailable")

    fundamental = _load_financials(research_db_path)
    if not fundamental.empty and close is not None and eff_date:
        try:
            last_close = pd.to_numeric(close.iloc[-1], errors="coerce").reindex(codes)
            vals, _ = library.financial_factor_values(fundamental, eff_date, last_close)
            for raw_name in sorted({FACTOR_SPECS[k]["library_factor"] for k in weights if k in FACTOR_SPECS} & FUND_RAW):
                factor_values[raw_name] = pd.to_numeric(vals.get(raw_name), errors="coerce")
        except Exception as e:
            warnings.append(f"fundamental_factor_failed:{type(e).__name__}")
    else:
        warnings.append("research_data_unavailable")

    # 将 library 原始因子名映射回复合 key
    mapped: dict[str, pd.Series] = {}
    for key, spec in FACTOR_SPECS.items():
        if key in weights and spec["library_factor"] in factor_values:
            mapped[key] = factor_values[spec["library_factor"]]
    if not mapped:
        return {"status": "no_factors", "as_of": eff_date, "scores": {},
                "weights": weights, "warnings": warnings}
    df = compute_composite_scores(mapped, codes, weights, min_weight_coverage)
    scored = {}
    for code, row in df.iterrows():
        if pd.notna(row["composite"]):
            scored[code] = {
                "composite": float(row["composite"]),
                "weight_coverage": float(row["weight_coverage"]),
                "components": {k: float(row[k]) for k in mapped if pd.notna(row.get(k))},
            }
    return {
        "status": "ok" if scored else "no_scores",
        "as_of": eff_date,
        "scores": scored,
        "scored_count": len(scored),
        "requested_count": len(codes),
        "coverage": round(len(scored) / len(codes), 4) if codes else 0.0,
        "weights": weights,
        "warnings": warnings,
    }


def select_with_factor_model(candidates: list[dict], factor_cfg: dict | None, top_n: int,
                             as_of: str | None = None,
                             model_path: str | Path | None = None,
                             tdx_db: str | Path | None = None,
                             research_db_path: str | Path | None = None) -> dict:
    """在硬性筛选后按因子复合分重排小市值候选池；失败自动回退基线排序。"""
    cfg = factor_cfg or {}
    baseline = list(candidates[:top_n])
    baseline_codes = [c.get("code") for c in baseline]
    meta: dict = {
        "enabled": bool(cfg.get("enabled")),
        "status": "disabled",
        "baseline_codes": baseline_codes,
        "pool_multiplier": int(cfg.get("pool_multiplier", 5)),
        "min_coverage_ratio": float(cfg.get("min_coverage_ratio", 0.6)),
        "size_anchor": min(1.0, max(0.0, float(cfg.get("size_anchor", 0.5)))),
    }
    if not cfg.get("enabled"):
        return {"picked": baseline, "meta": meta}
    if len(candidates) <= top_n:
        meta["status"] = "insufficient_candidates"
        return {"picked": baseline, "meta": meta}

    pool_size = min(len(candidates), max(top_n, top_n * max(1, meta["pool_multiplier"])))
    pool = candidates[:pool_size]
    weights, model_meta = resolve_weights(cfg, model_path)
    meta["weights"] = weights
    meta["model"] = model_meta
    if not weights:
        meta["status"] = "fallback_no_weights"
        return {"picked": baseline, "meta": meta}

    res = score_candidates(
        [c["code"] for c in pool], as_of=as_of, weights=weights,
        min_weight_coverage=float(cfg.get("min_weight_coverage", 0.5)),
        tdx_db=tdx_db, research_db_path=research_db_path,
    )
    meta.update({
        "as_of": res.get("as_of"),
        "pool_size": pool_size,
        "scored_count": res.get("scored_count", 0),
        "coverage": res.get("coverage", 0.0),
        "warnings": res.get("warnings", []),
    })
    scored_map = res.get("scores", {})
    if res.get("status") != "ok" or not scored_map:
        meta["status"] = "fallback_no_factor_data"
        return {"picked": baseline, "meta": meta}
    if res.get("coverage", 0.0) < meta["min_coverage_ratio"] or len(scored_map) < top_n:
        meta["status"] = "fallback_low_coverage"
        return {"picked": baseline, "meta": meta}

    # 市值锚定混合: 保留小市值暴露，按 size_anchor 与因子分线性合成（与 walk-forward 验证一致）
    anchor = meta["size_anchor"]
    mc = pd.Series([float(c.get("market_cap") or np.nan) for c in pool],
                   index=[c["code"] for c in pool], dtype=float)
    size_score = 1.0 - mc.rank(pct=True, method="average")
    scored_pool = [c for c in pool if c.get("code") in scored_map]
    for c in scored_pool:
        code = c["code"]
        fscore = scored_map[code]["composite"]
        sscore = size_score.get(code, np.nan)
        if pd.isna(sscore):
            sscore = 0.5
        c["_selection_score"] = (1.0 - anchor) * fscore + anchor * float(sscore)
        c["_size_score"] = float(sscore)
    ranked = sorted(
        scored_pool,
        key=lambda c: (-c["_selection_score"], c.get("market_cap", 0) or 0),
    )
    picked = []
    for c in ranked[:top_n]:
        item = {k: v for k, v in c.items() if not k.startswith("_")}
        sc = scored_map[c["code"]]
        item["factor_score"] = round(sc["composite"], 4)
        item["selection_score"] = round(float(c["_selection_score"]), 4)
        item["size_score"] = round(float(c["_size_score"]), 4)
        item["factor_as_of"] = res.get("as_of")
        item["factor_components"] = {k: round(v, 4) for k, v in sc["components"].items()}
        picked.append(item)
    meta["status"] = "applied"
    meta["picked_codes"] = [p["code"] for p in picked]
    meta["changed_vs_baseline"] = sum(1 for c in meta["picked_codes"] if c not in baseline_codes)
    meta["reordered_vs_baseline"] = sum(
        1 for i, c in enumerate(meta["picked_codes"])
        if i < len(baseline_codes) and c != baseline_codes[i]
    )
    return {"picked": picked, "meta": meta}
