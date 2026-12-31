"""
tail_1430.py — 14:25-14:55 尾盘选股策略（研究/模拟信号）

业务边界:
  - 捕捉 14:30 前仍站稳分时均价、尾盘量能确认的强势股，用于次日冲高/隔夜溢价研究
  - 隔夜 T+1 风险高，硬性市场环境/数据新鲜度/仓位预算约束不可被自我进化关闭
"""
from __future__ import annotations

import math
from datetime import datetime

from src.data import market_rules
from src.strategy import budget as budget_mod
from src.strategy import features as feat_mod
from src.strategy import market_regime
from src.strategy.schema import build_plan, parse_iso

STRATEGY_ID = "tail_1430"


def _clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, v))


def _norm(val, lo, hi) -> float:
    val = feat_mod.safe_float(val)
    if val is None or hi <= lo:
        return 0.0
    return _clamp((val - lo) / (hi - lo))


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
    if ld is None or ld < float(params.get("min_listed_days", 60)):
        reasons.append("上市不足60交易日")
    missing = f.get("missing_fields") or []
    critical = [k for k in ("price", "pre_close", "change_pct", "volume_ratio", "amount",
                            "float_mv", "vwap", "listed_days") if k in missing]
    if critical:
        reasons.append("数据缺失:" + ",".join(critical))
    pct = feat_mod.safe_float(f.get("pct_chg"))
    if pct is None or not (float(params.get("pct_chg_min", 0.02)) <= pct <=
                           float(params.get("pct_chg_max", 0.07))):
        reasons.append("当日涨幅不符")
    ret30 = feat_mod.safe_float(f.get("intraday_ret_30m"))
    if ret30 is None or ret30 < float(params.get("intraday_ret_30m_min", 0.005)):
        reasons.append("尾盘/日内动能不足")
    vr = feat_mod.safe_float(f.get("volume_ratio"))
    if vr is None or vr < float(params.get("volume_ratio_min", 1.2)):
        reasons.append("量比不足")
    amt = feat_mod.safe_float(f.get("amount"))
    if amt is None or amt < float(params.get("min_amount", 100_000_000)):
        reasons.append("成交额不足")
    fmv = feat_mod.safe_float(f.get("float_mv"))
    if fmv is None or not (float(params.get("min_float_mv", 2e9)) <= fmv <=
                           float(params.get("max_float_mv", 2e10))):
        reasons.append("流通市值不符")
    dd = feat_mod.safe_float(f.get("drawdown_from_high"))
    if dd is None or dd > float(params.get("max_drawdown_from_high", 0.03)):
        reasons.append("日内回撤过大")
    if params.get("require_above_vwap", True) and not f.get("above_vwap"):
        reasons.append("跌破分时均价")
    if params.get("avoid_limit_up", True) and f.get("is_limit_up"):
        reasons.append("已涨停无法买入")
    pct_limit = market_rules.price_limit_pct(f.get("code", ""), bool(f.get("is_st")))
    if pct_limit and pct is not None and pct >= pct_limit - 0.015:
        reasons.append("接近涨停")
    return reasons


def score_features(f: dict, params: dict, logic_profile: str = "linear_v1") -> float:
    p_lo = float(params.get("pct_chg_min", 0.02))
    p_hi = float(params.get("pct_chg_max", 0.07))
    pct_score = _norm(f.get("pct_chg"), p_lo, p_hi)
    r_lo = float(params.get("intraday_ret_30m_min", 0.005))
    ret_score = _norm(f.get("intraday_ret_30m"), r_lo, max(r_lo + 0.03, 0.04))
    momentum = 0.55 * pct_score + 0.45 * ret_score
    above = 1.0 if f.get("above_vwap") else 0.0
    prem = feat_mod.safe_float(f.get("vwap_premium"), 0.0) or 0.0
    vwap_score = 0.6 * above + 0.4 * _clamp(prem / 0.02)
    vr = feat_mod.safe_float(f.get("volume_ratio"), 1.2) or 1.2
    vr_min = max(0.5, float(params.get("volume_ratio_min", 1.2)))
    vol_score = _clamp(math.log(max(vr, 0.1) / vr_min + 1.0) / math.log(3.0))
    amt = feat_mod.safe_float(f.get("amount"), 1e8) or 1e8
    amt_score = _clamp(math.log10(max(amt, 1.0) / 1e8) / math.log10(8.0) + 0.25)
    fmv = feat_mod.safe_float(f.get("float_mv"), 5e9) or 5e9
    f_lo = float(params.get("min_float_mv", 2e9))
    f_hi = float(params.get("max_float_mv", 2e10))
    mid = f_lo + (f_hi - f_lo) * 0.30
    mv_score = _clamp(1.0 - abs(fmv - mid) / max(1e-6, (f_hi - f_lo) / 2))
    liquidity = 0.55 * amt_score + 0.45 * mv_score
    weights = dict(params.get("weights") or {
        "momentum": 0.35, "vwap": 0.25, "volume": 0.20, "liquidity": 0.20})
    if logic_profile == "trend_tilt_v2":
        weights["momentum"] = float(weights.get("momentum", 0.35)) + 0.08
        weights["vwap"] = float(weights.get("vwap", 0.25)) + 0.05
        weights["volume"] = max(0.05, float(weights.get("volume", 0.20)) - 0.03)
        weights["liquidity"] = max(0.05, float(weights.get("liquidity", 0.20)) - 0.10)
        momentum = momentum ** 0.85
    total_w = sum(max(0.0, w) for w in weights.values()) or 1.0
    score = (weights.get("momentum", 0.35) * momentum +
             weights.get("vwap", 0.25) * vwap_score +
             weights.get("volume", 0.20) * vol_score +
             weights.get("liquidity", 0.20) * liquidity) / total_w
    return round(_clamp(score), 4)


def _reasons_text(f: dict, params: dict) -> list[str]:
    out = []
    pct = feat_mod.safe_float(f.get("pct_chg"))
    if pct is not None:
        out.append(f"当日涨幅{pct * 100:.2f}%")
    ret = feat_mod.safe_float(f.get("intraday_ret_30m"))
    if ret is not None:
        src = "分钟" if f.get("ret_30m_source") == "minute" else "开盘代理"
        out.append(f"30分钟动能({src}){ret * 100:.2f}%")
    vr = feat_mod.safe_float(f.get("volume_ratio"))
    if vr is not None:
        out.append(f"量比{vr:.2f}")
    if f.get("above_vwap"):
        out.append("站稳分时均价")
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
            "risk_flags": ["隔夜T+1风险", "14:57后不可撤单", "paper_only"],
            "entry_window": params.get("buy_window", "14:35-14:50"),
            "stop_loss_pct": float(params.get("stop_loss_pct", -0.04)),
            "take_profit_pct": float(params.get("take_profit_pct", 0.08)),
            "features": dict(f),
        })
    passed.sort(key=lambda x: (-float(x["score"]), str(x["code"])))
    return passed, rejects


def build_features(snapshots: list[dict], *, trade_date: str,
                   daily_bars: dict[str, list[dict]] | None = None,
                   universe_meta: dict | None = None,
                   symbol_meta: dict | None = None,
                   bars_loader=None) -> tuple[list[dict], dict]:
    codes = [str(s.get("code")) for s in snapshots if s.get("code")]
    if daily_bars is None:
        loader = bars_loader or feat_mod.load_daily_bars
        try:
            daily_bars = loader(codes, trade_date, lookback=12)
        except TypeError:
            daily_bars = {}
    meta_map = universe_meta if universe_meta is not None else feat_mod.load_universe_meta()
    sym_map = symbol_meta if symbol_meta is not None else feat_mod.load_symbol_meta()
    rows: list[dict] = []
    missing_rows = 0
    for snap in snapshots:
        code = snap.get("code")
        if not code:
            continue
        f, missing = feat_mod.build_tail_features(
            code, snap, daily_bars.get(code, []), meta_map.get(code),
            sym_map.get(code), trade_date=trade_date)
        f["missing_fields"] = missing
        if missing:
            missing_rows += 1
        rows.append(f)
    return rows, {"snapshot_rows": len(rows), "rows_with_missing": missing_rows}


def run(snapshots: list[dict], *, trade_date: str, as_of: str, params: dict | None = None,
        rules: dict | None = None, logic_profile: str = "linear_v1",
        daily_bars: dict | None = None, universe_meta: dict | None = None,
        symbol_meta: dict | None = None, occupied_weight: dict | None = None,
        now: datetime | None = None, requested_count: int | None = None,
        session_phase: str = "live_intraday", bars_loader=None,
        snapshot_source: str = "snapshot") -> dict:
    rules = rules or feat_mod.load_rules()
    cfg = dict(rules.get(STRATEGY_ID) or {})
    if params:
        cfg.update(params)
    if not cfg.get("enabled", True):
        return build_plan(strategy_id=STRATEGY_ID, trade_date=trade_date, as_of=as_of,
                          status="disabled", warnings=["策略已禁用"],
                          data_quality={"coverage": 0.0}, session_phase=session_phase)
    rows, feat_quality = build_features(
        snapshots, trade_date=trade_date, daily_bars=daily_bars,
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
    valid_rows = sum(1 for r in rows if r.get("price") and r.get("pre_close"))
    coverage = round(valid_rows / req, 4) if req else 0.0
    as_of_dt = parse_iso(as_of)
    now_dt = now or as_of_dt
    age = (now_dt - as_of_dt).total_seconds() if (now_dt and as_of_dt) else 0.0
    fresh_limit = float(cfg.get("freshness_seconds", 300))
    freshness_ok = abs(age) <= fresh_limit if session_phase == "live_intraday" else True
    status = "ok"
    warnings: list[str] = []
    if session_phase == "offline_simulation":
        warnings.append("盘后离线模拟口径：快照非 14:25-14:55 实时切片，仅用于链路验证，不应用于实盘决策")
    if not freshness_ok:
        status = "stale"
        warnings.append(f"快照时间差 {age:.0f}s 超过阈值 {fresh_limit:.0f}s")
    elif coverage < float(cfg.get("min_coverage", 0.85)):
        status = "degraded"
        warnings.append(f"快照覆盖率 {coverage:.1%} 低于阈值 {cfg.get('min_coverage', 0.85):.0%}")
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
            "min_score", "pct_chg_min", "pct_chg_max",
            "volume_ratio_min", "max_positions")},
            "regime_adaptation": adapt},
    )
