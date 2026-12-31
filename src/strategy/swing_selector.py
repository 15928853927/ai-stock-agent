"""
swing_selector.py — 波段选股策略（日线/收盘后，持有 5-20 个交易日）

逻辑：上升趋势（收盘 > MA20 > MA60、MA20 斜率向上）+ 健康回撤/温和动量 + RSI 未超买
      + 流动性/市值约束，输出 100 股整数手建议仓位（paper_only 研究/模拟信号）。
"""
from __future__ import annotations

import math
from datetime import datetime

from src.data import market_rules
from src.strategy import budget as budget_mod
from src.strategy import features as feat_mod
from src.strategy import market_regime
from src.strategy.schema import build_plan, parse_iso

STRATEGY_ID = "swing_selector"


def _clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, v))


def _norm(val, lo, hi) -> float:
    val = feat_mod.safe_float(val)
    if val is None or hi <= lo:
        return 0.0
    return _clamp((val - lo) / (hi - lo))


def _band_score(val, lo, hi, ideal_ratio: float = 0.5) -> float:
    val = feat_mod.safe_float(val)
    if val is None or hi <= lo:
        return 0.0
    ideal = lo + (hi - lo) * ideal_ratio
    half = max(1e-9, (hi - lo) / 2.0)
    return _clamp(1.0 - abs(val - ideal) / half)


def _scale_pct(v, scale: float, positive_cap: float | None = None) -> float:
    val = feat_mod.safe_float(v)
    if val is None:
        return float(v)
    if val < 0:
        return round(max(-0.20, min(-0.005, val * scale)), 4)
    out = val * scale
    return round(min(positive_cap, out) if positive_cap else out, 4)


def filter_features(f: dict, params: dict) -> list[str]:
    reasons: list[str] = []
    if f.get("board") not in set(params.get("allowed_boards") or ["sh_main", "sz_main"]):
        reasons.append("非允许板块")
    if params.get("exclude_st", True) and f.get("is_st"):
        reasons.append("ST")
    price = feat_mod.safe_float(f.get("price"))
    if price is None or price < float(params.get("min_price", 3.0)) or price > float(params.get("max_price", 35.0)):
        reasons.append("股价超出范围")
    ld = feat_mod.safe_float(f.get("listed_days"))
    if ld is None or ld < float(params.get("min_listed_days", 240)):
        reasons.append("上市不足240交易日")
    hb = int(f.get("history_bars") or 0)
    if hb < int(params.get("min_history_bars", 65)):
        reasons.append("历史数据不足")
    missing = f.get("missing_fields") or []
    critical = [k for k in ("price", "ma20", "ma60", "ret_60", "ret_5", "drawdown_20",
                            "rsi14", "vol_ratio", "avg_amount_20", "float_mv",
                            "listed_days") if k in missing]
    if critical:
        reasons.append("数据缺失:" + ",".join(critical))
    if params.get("close_above_ma20", True) and not f.get("close_above_ma20"):
        reasons.append("收盘未站上MA20")
    if params.get("ma20_above_ma60", True) and not f.get("ma20_above_ma60"):
        reasons.append("MA20未站上MA60")
    slope = feat_mod.safe_float(f.get("ma20_slope"))
    if slope is None or slope < float(params.get("ma20_slope_min", 0.0)):
        reasons.append("MA20斜率不足")
    r60 = feat_mod.safe_float(f.get("ret_60"))
    if r60 is None or not (float(params.get("ret_60_min", 0.05)) <= r60 <=
                           float(params.get("ret_60_max", 0.45))):
        reasons.append("60日涨幅不符")
    r5 = feat_mod.safe_float(f.get("ret_5"))
    if r5 is None or not (float(params.get("ret_5_min", -0.05)) <= r5 <=
                          float(params.get("ret_5_max", 0.06))):
        reasons.append("5日涨幅不符")
    dd = feat_mod.safe_float(f.get("drawdown_20"))
    if dd is None or not (float(params.get("drawdown_20_min", 0.015)) <= dd <=
                          float(params.get("drawdown_20_max", 0.14))):
        reasons.append("20日回撤不符")
    rsi = feat_mod.safe_float(f.get("rsi14"))
    if rsi is None or not (float(params.get("rsi14_min", 40.0)) <= rsi <=
                           float(params.get("rsi14_max", 72.0))):
        reasons.append("RSI14不符")
    vr = feat_mod.safe_float(f.get("vol_ratio"))
    if vr is None or not (float(params.get("vol_ratio_min", 0.5)) <= vr <=
                          float(params.get("vol_ratio_max", 2.0))):
        reasons.append("量能比不符")
    avg_amt = feat_mod.safe_float(f.get("avg_amount_20"))
    if avg_amt is None or avg_amt < float(params.get("min_avg_amount_20", 50_000_000)):
        reasons.append("20日均成交额不足")
    fmv = feat_mod.safe_float(f.get("float_mv"))
    if fmv is None or not (float(params.get("min_float_mv", 2e9)) <= fmv <=
                           float(params.get("max_float_mv", 3e10))):
        reasons.append("流通市值不符")
    dist = feat_mod.safe_float(f.get("distance_ma20"))
    max_dist = float(params.get("max_distance_ma20", 0.12))
    if dist is not None and dist > max_dist:
        reasons.append("偏离MA20过大")
    if f.get("is_limit_up"):
        reasons.append("已涨停无法买入")
    pct_limit = market_rules.price_limit_pct(f.get("code", ""), bool(f.get("is_st")))
    chg = feat_mod.safe_float(f.get("change_pct"))
    if pct_limit and chg is not None and chg >= pct_limit - 0.015:
        reasons.append("接近涨停")
    return reasons


def score_features(f: dict, params: dict, logic_profile: str = "linear_v1") -> float:
    close_above = 1.0 if f.get("close_above_ma20") else 0.0
    ma_above = 1.0 if f.get("ma20_above_ma60") else 0.0
    slope_min = float(params.get("ma20_slope_min", 0.0))
    slope_score = _norm(f.get("ma20_slope"), slope_min, slope_min + 0.04)
    trend = 0.35 * close_above + 0.25 * ma_above + 0.40 * slope_score

    r60_lo = float(params.get("ret_60_min", 0.05))
    r60_hi = float(params.get("ret_60_max", 0.45))
    r60_score = _band_score(f.get("ret_60"), r60_lo, r60_hi, 0.40)
    r5_lo = float(params.get("ret_5_min", -0.05))
    r5_hi = float(params.get("ret_5_max", 0.06))
    r5_score = _band_score(f.get("ret_5"), r5_lo, r5_hi, 0.50)
    momentum = 0.70 * r60_score + 0.30 * r5_score

    dd_lo = float(params.get("drawdown_20_min", 0.015))
    dd_hi = float(params.get("drawdown_20_max", 0.14))
    pullback = _band_score(f.get("drawdown_20"), dd_lo, dd_hi, 0.50)

    rsi_lo = float(params.get("rsi14_min", 40.0))
    rsi_hi = float(params.get("rsi14_max", 72.0))
    rsi_score = _band_score(f.get("rsi14"), rsi_lo, rsi_hi, 0.50)

    avg_amt = feat_mod.safe_float(f.get("avg_amount_20"), 5e7) or 5e7
    amt_score = _clamp(math.log10(max(avg_amt, 1.0) / 5e7) / math.log10(8.0) + 0.25)
    fmv = feat_mod.safe_float(f.get("float_mv"), 8e9) or 8e9
    f_lo = float(params.get("min_float_mv", 2e9))
    f_hi = float(params.get("max_float_mv", 3e10))
    mv_score = _band_score(fmv, f_lo, f_hi, 0.25) if f_hi > f_lo else 0.5
    liquidity = 0.55 * amt_score + 0.45 * mv_score

    weights = dict(params.get("weights") or {
        "trend": 0.30, "momentum": 0.20, "pullback": 0.25, "rsi": 0.15, "liquidity": 0.10})
    if logic_profile == "trend_tilt_v2":
        weights["trend"] = float(weights.get("trend", 0.30)) + 0.10
        weights["momentum"] = float(weights.get("momentum", 0.20)) + 0.06
        weights["pullback"] = max(0.05, float(weights.get("pullback", 0.25)) - 0.07)
        weights["rsi"] = max(0.05, float(weights.get("rsi", 0.15)) - 0.04)
        weights["liquidity"] = max(0.03, float(weights.get("liquidity", 0.10)) - 0.05)
        momentum = momentum ** 0.85
        trend = trend ** 0.90
    total_w = sum(max(0.0, w) for w in weights.values()) or 1.0
    score = (weights.get("trend", 0.30) * trend +
             weights.get("momentum", 0.20) * momentum +
             weights.get("pullback", 0.25) * pullback +
             weights.get("rsi", 0.15) * rsi_score +
             weights.get("liquidity", 0.10) * liquidity) / total_w
    return round(_clamp(score), 4)


def _reasons_text(f: dict, params: dict) -> list[str]:
    out = []
    if f.get("close_above_ma20") and f.get("ma20_above_ma60"):
        out.append("多头排列(收盘>MA20>MA60)")
    r60 = feat_mod.safe_float(f.get("ret_60"))
    if r60 is not None:
        out.append(f"60日涨幅{r60 * 100:.1f}%")
    dd = feat_mod.safe_float(f.get("drawdown_20"))
    if dd is not None:
        out.append(f"20日回撤{dd * 100:.1f}%")
    rsi = feat_mod.safe_float(f.get("rsi14"))
    if rsi is not None:
        out.append(f"RSI14={rsi:.1f}")
    amt = feat_mod.safe_float(f.get("avg_amount_20"))
    if amt:
        out.append(f"20日均额{amt / 1e8:.1f}亿")
    return out


def screen(features_list: list[dict], params: dict,
           logic_profile: str = "linear_v1") -> tuple[list[dict], dict]:
    passed: list[dict] = []
    rejects = {"filtered": 0, "low_score": 0}
    min_score = float(params.get("min_score", 0.55))
    for f in features_list:
        if filter_features(f, params):
            rejects["filtered"] += 1
            continue
        score = score_features(f, params, logic_profile)
        if score < min_score:
            rejects["low_score"] += 1
            continue
        passed.append({
            "code": f.get("code"),
            "name": f.get("name") or "",
            "score": score,
            "reference_price": f.get("price"),
            "reasons": _reasons_text(f, params),
            "risk_flags": ["波段持有5-20交易日", "T+1", "paper_only"],
            "entry_window": params.get("buy_window", "次日09:30-10:00"),
            "stop_loss_pct": float(params.get("stop_loss_pct", -0.07)),
            "take_profit_pct": float(params.get("take_profit_pct", 0.15)),
            "max_hold_days": int(params.get("max_hold_days", 20)),
            "features": dict(f),
        })
    passed.sort(key=lambda x: (-float(x["score"]), str(x["code"])))
    return passed, rejects


def build_features(snapshots: list[dict], *, trade_date: str,
                   adj_bars: dict[str, list[dict]] | None = None,
                   universe_meta: dict | None = None,
                   symbol_meta: dict | None = None,
                   bars_loader=None) -> tuple[list[dict], dict]:
    codes = [str(s.get("code")) for s in snapshots if s.get("code")]
    if adj_bars is None:
        loader = bars_loader or feat_mod.load_adj_bars
        try:
            adj_bars = loader(codes, trade_date, lookback=130)
        except TypeError:
            adj_bars = {}
    meta_map = universe_meta if universe_meta is not None else feat_mod.load_universe_meta()
    sym_map = symbol_meta if symbol_meta is not None else feat_mod.load_symbol_meta()
    rows: list[dict] = []
    missing_rows = 0
    for snap in snapshots:
        code = snap.get("code")
        if not code:
            continue
        f, missing = feat_mod.build_swing_features(
            code, snap, adj_bars.get(code, []), meta_map.get(code),
            sym_map.get(code), trade_date=trade_date)
        f["missing_fields"] = missing
        if missing:
            missing_rows += 1
        rows.append(f)
    hist_ok = sum(1 for f in rows if int(f.get("history_bars") or 0) >= 65)
    return rows, {"snapshot_rows": len(rows), "rows_with_missing": missing_rows,
                  "history_ok_rows": hist_ok,
                  "history_coverage": round(hist_ok / len(rows), 4) if rows else 0.0}


def run(snapshots: list[dict], *, trade_date: str, as_of: str, params: dict | None = None,
        rules: dict | None = None, logic_profile: str = "linear_v1",
        daily_bars: dict | None = None, adj_bars: dict | None = None,
        universe_meta: dict | None = None, symbol_meta: dict | None = None,
        occupied_weight: dict | None = None, now: datetime | None = None,
        requested_count: int | None = None, session_phase: str = "live_intraday",
        bars_loader=None, snapshot_source: str = "snapshot") -> dict:
    rules = rules or feat_mod.load_rules()
    cfg = dict(rules.get(STRATEGY_ID) or {})
    if params:
        cfg.update(params)
    if not cfg.get("enabled", True):
        return build_plan(strategy_id=STRATEGY_ID, trade_date=trade_date, as_of=as_of,
                          status="disabled", warnings=["策略已禁用"],
                          data_quality={"coverage": 0.0}, session_phase=session_phase)
    rows, feat_quality = build_features(
        snapshots, trade_date=trade_date, adj_bars=adj_bars,
        universe_meta=universe_meta, symbol_meta=symbol_meta, bars_loader=bars_loader)
    regime = market_regime.evaluate_market_rows(rows, rules)
    adapt = (regime.get("adaptation") or {}).get(STRATEGY_ID) or {}
    run_cfg = dict(cfg)
    sl_scale = float(adapt.get("stop_loss_scale", 1.0))
    tp_scale = float(adapt.get("take_profit_scale", 1.0))
    for _k in ("stop_loss_pct",):
        if run_cfg.get(_k) is not None:
            run_cfg[_k] = _scale_pct(run_cfg[_k], sl_scale)
    for _k in ("take_profit_pct",):
        if run_cfg.get(_k) is not None:
            run_cfg[_k] = _scale_pct(run_cfg[_k], tp_scale, 0.30)
    passed, rejects = screen(rows, run_cfg, logic_profile)
    signal_pool = [{"code": p["code"], "score": p["score"],
                    "price": p["reference_price"], "features": p["features"]} for p in passed]
    allocated, budget_info = budget_mod.allocate_positions(
        passed, rules, STRATEGY_ID, occupied_weight=occupied_weight,
        market_multiplier=adapt.get("exposure_multiplier", regime.get("exposure_multiplier", 1.0)))
    req = int(requested_count if requested_count is not None else max(1, len(rows)))
    min_hist = int(cfg.get("min_history_bars", 65))
    valid_rows = sum(1 for r in rows if r.get("price") and r.get("pre_close")
                     and int(r.get("history_bars") or 0) >= min_hist)
    coverage = round(valid_rows / req, 4) if req else 0.0
    as_of_dt = parse_iso(as_of)
    now_dt = now or as_of_dt
    age = (now_dt - as_of_dt).total_seconds() if (now_dt and as_of_dt) else 0.0
    fresh_limit = float(cfg.get("freshness_seconds", 3600))
    freshness_ok = abs(age) <= fresh_limit if session_phase == "live_intraday" else True
    status = "ok"
    warnings: list[str] = []
    if session_phase == "offline_simulation":
        warnings.append("盘后离线模拟口径：使用最新快照+历史前复权日线，仅用于链路验证，不应用于实盘决策")
    if not freshness_ok:
        status = "stale"
        warnings.append(f"快照时间差 {age:.0f}s 超过阈值 {fresh_limit:.0f}s")
    elif coverage < float(cfg.get("min_coverage", 0.80)):
        status = "degraded"
        warnings.append(f"有效历史/行情覆盖率 {coverage:.1%} 低于阈值 {cfg.get('min_coverage', 0.80):.0%}")
    if status != "ok":
        allocated = []
        warnings.append("数据质量不达标，已阻断新信号")
    if not rows:
        status = "degraded" if status == "ok" else status
        warnings.append("无有效快照")
    if regime.get("label") in ("risk_off", "neutral"):
        warnings.append(regime.get("summary") or "市场环境偏弱，建议降低仓位（不否决候选）")
    if regime.get("phase") == "panic":
        warnings.append("极端行情阶段(panic)：已按防守矩阵调整仓位/风控参数（不否决候选）")
    data_quality = {
        "coverage": coverage,
        "requested": req,
        "valid_rows": valid_rows,
        "rows_with_missing": feat_quality.get("rows_with_missing", 0),
        "history_coverage": feat_quality.get("history_coverage", 0.0),
        "quote_age_ms": int(max(0.0, age) * 1000),
        "freshness_ok": freshness_ok,
        "snapshot_source": snapshot_source,
        "snapshot_count": len(rows),
    }
    return build_plan(
        strategy_id=STRATEGY_ID, trade_date=trade_date, as_of=as_of,
        status=status, data_quality=data_quality,
        market_regime=regime,
        candidates=allocated, warnings=warnings,
        evolution={"logic_profile": logic_profile, "budget": budget_info,
                   "rejected": rejects, "signal_pool": signal_pool},
        session_phase=session_phase,
        extra={"strategy_config_snapshot": {k: cfg.get(k) for k in (
            "min_score", "ret_60_min", "ret_60_max", "drawdown_20_max",
            "max_hold_days", "max_positions")},
            "regime_adaptation": adapt},
    )
