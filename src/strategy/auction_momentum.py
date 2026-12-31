"""
auction_momentum.py — 09:15-09:25 集合竞价弱转强选股策略（研究/模拟信号）

边界:
  - 只输出候选与建议仓位，不连接券商、不自动下单
  - 硬风控/硬过滤不参与自我进化，进化只允许调整 evolution.param_bounds 内的阈值与逻辑剖面
"""
from __future__ import annotations

import math
from datetime import datetime

from src.data import market_rules
from src.strategy import budget as budget_mod
from src.strategy import features as feat_mod
from src.strategy import market_regime
from src.strategy.schema import build_plan, parse_iso

STRATEGY_ID = "auction_momentum"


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


def _auction_gap(f: dict, proxy: bool = False):
    """实时竞价用当前价/昨收（9:25 即竞价涨幅）；盘后代理用真实开盘价/昨收。"""
    if proxy:
        gap = feat_mod.safe_float(f.get("open_gap"))
        if gap is None:
            gap = feat_mod.safe_float(f.get("auction_gap"))
        return gap
    return feat_mod.safe_float(f.get("auction_gap"))


def filter_features(f: dict, params: dict, proxy: bool = False) -> list[str]:
    """返回拒绝原因列表；为空表示通过硬过滤。

    proxy=True 为盘后离线模拟代理模式：开盘价/昨收可真实还原竞价高开，但缺少 9:25 竞价成交量，
    因此不校验竞价量比（不伪造竞价量），并在候选/产物中显式标记 offline_proxy。
    """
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
    critical_keys = ["price", "pre_close", "change_pct", "yesterday_amount", "float_mv"]
    if not proxy:
        critical_keys.append("auction_vol_ratio")
    critical = [k for k in critical_keys if k in missing]
    if critical:
        reasons.append("数据缺失:" + ",".join(critical))
    if params.get("yesterday_limit_up_required", True) and not f.get("yesterday_limit_up"):
        reasons.append("昨日未涨停")
    boards = int(f.get("yesterday_boards") or 0)
    if boards < 1 or boards > int(params.get("max_consecutive_boards", 2)):
        reasons.append("连板高度不符")
    y_amt = feat_mod.safe_float(f.get("yesterday_amount"))
    if y_amt is None or y_amt < float(params.get("yesterday_big_amount_min", 300_000_000)):
        reasons.append("昨日成交额不足")
    y_turn = feat_mod.safe_float(f.get("yesterday_turnover"))
    if y_turn is None or not (float(params.get("yesterday_turnover_min", 0.03)) <= y_turn <=
                              float(params.get("yesterday_turnover_max", 0.25))):
        reasons.append("昨日换手率不符")
    fmv = feat_mod.safe_float(f.get("float_mv"))
    if fmv is None or not (float(params.get("float_mv_min", 2e9)) <= fmv <= float(params.get("float_mv_max", 1.5e10))):
        reasons.append("流通市值不符")
    gap = _auction_gap(f, proxy)
    if gap is None or not (float(params.get("auction_gap_min", 0.01)) <= gap <=
                           float(params.get("auction_gap_max", 0.06))):
        reasons.append("竞价涨幅不符")
    if not proxy:
        vr = feat_mod.safe_float(f.get("auction_vol_ratio"))
        if vr is None or not (float(params.get("auction_vol_ratio_min", 0.08)) <= vr <=
                              float(params.get("auction_vol_ratio_max", 0.25))):
            reasons.append("竞价量比不符")
    pct_limit = market_rules.price_limit_pct(f.get("code", ""), bool(f.get("is_st")))
    if pct_limit and gap is not None and gap >= pct_limit - 0.015:
        reasons.append("竞价接近涨停")
    if f.get("yesterday_pct_chg") is not None and f.get("yesterday_limit_up") is False:
        reasons.append("昨日未涨停")
    return reasons


def score_features(f: dict, params: dict, logic_profile: str = "linear_v1",
                   proxy: bool = False) -> float:
    lo_gap = float(params.get("auction_gap_min", 0.01))
    hi_gap = float(params.get("auction_gap_max", 0.06))
    # 适中偏强的高开优于极限高开
    gap = _auction_gap(f, proxy)
    if gap is None:
        gap = lo_gap
    ideal_gap = lo_gap + (hi_gap - lo_gap) * 0.65
    span = max(1e-6, hi_gap - lo_gap)
    gap_score = _clamp(1.0 - abs(gap - ideal_gap) / span)
    vr_lo = float(params.get("auction_vol_ratio_min", 0.08))
    vr_hi = float(params.get("auction_vol_ratio_max", 0.25))
    # 盘后代理无真实竞价量：量比项取中性 0.5，不伪造也不惩罚
    vr_score = 0.5 if proxy else _norm(f.get("auction_vol_ratio"), vr_lo, vr_hi)
    raw_strength = feat_mod.safe_float(f.get("strength"))
    strength = _clamp(raw_strength if raw_strength is not None else 0.5)
    fmv = feat_mod.safe_float(f.get("float_mv"), 4e9) or 4e9
    mv_lo = float(params.get("float_mv_min", 2e9))
    mv_hi = float(params.get("float_mv_max", 1.5e10))
    mid = mv_lo + (mv_hi - mv_lo) * 0.35
    mv_score = _clamp(1.0 - abs(fmv - mid) / max(1e-6, (mv_hi - mv_lo) / 2))
    y_amt = feat_mod.safe_float(f.get("yesterday_amount"), 3e8) or 3e8
    liq_score = _clamp(math.log10(max(y_amt, 1.0) / 3e8) / math.log10(3.5) + 0.35)
    liquidity = 0.5 * mv_score + 0.5 * liq_score
    weights = dict(params.get("weights") or {"gap": 0.35, "vol_ratio": 0.25,
                                             "strength": 0.25, "liquidity": 0.15})
    if logic_profile == "trend_tilt_v2":
        weights["gap"] = float(weights.get("gap", 0.35)) + 0.08
        weights["strength"] = float(weights.get("strength", 0.25)) + 0.06
        weights["vol_ratio"] = max(0.05, float(weights.get("vol_ratio", 0.25)) - 0.04)
        weights["liquidity"] = max(0.05, float(weights.get("liquidity", 0.15)) - 0.10)
        gap_score = gap_score ** 0.85
        strength = strength ** 0.85
    total_w = sum(max(0.0, w) for w in weights.values()) or 1.0
    score = (weights.get("gap", 0.35) * gap_score + weights.get("vol_ratio", 0.25) * vr_score +
             weights.get("strength", 0.25) * strength +
             weights.get("liquidity", 0.15) * liquidity) / total_w
    return round(_clamp(score), 4)


def _reasons_text(f: dict, params: dict, proxy: bool = False) -> list[str]:
    out = []
    gap = _auction_gap(f, proxy)
    if gap is not None:
        if proxy:
            out.append(f"盘后代理:开盘高开{gap * 100:.2f}%")
        else:
            out.append(f"竞价高开{gap * 100:.2f}%")
    if proxy:
        out.append("盘后代理:竞价量比未校验")
    else:
        vr = feat_mod.safe_float(f.get("auction_vol_ratio"))
        if vr is not None:
            out.append(f"竞价量/昨日量{vr * 100:.1f}%")
    b = int(f.get("yesterday_boards") or 0)
    out.append(f"昨日{b}连板" if b > 1 else "昨日首板")
    fmv = feat_mod.safe_float(f.get("float_mv"))
    if fmv:
        out.append(f"流通市值{fmv / 1e8:.1f}亿")
    return out


def screen(features_list: list[dict], params: dict,
           logic_profile: str = "linear_v1", proxy: bool = False) -> tuple[list[dict], dict]:
    passed: list[dict] = []
    rejects = {"filtered": 0, "low_score": 0, "by_reason": {}, "yesterday_by_reason": {},
               "yesterday_limit_up": sum(1 for f in features_list if f.get("yesterday_limit_up")),
               "proxy_mode": bool(proxy)}
    min_score = float(params.get("min_score", 0.55))
    for f in features_list:
        reasons = filter_features(f, params, proxy=proxy)
        if reasons:
            rejects["filtered"] += 1
            for r in reasons:
                keys = rejects["by_reason"]
                keys[r] = keys.get(r, 0) + 1
                if f.get("yesterday_limit_up"):
                    ykeys = rejects["yesterday_by_reason"]
                    ykeys[r] = ykeys.get(r, 0) + 1
            continue
        score = score_features(f, params, logic_profile, proxy=proxy)
        if score < min_score:
            rejects["low_score"] += 1
            continue
        flags = ["T+1无法当日卖出", "paper_only"]
        if proxy:
            flags.append("offline_proxy:盘后开盘价代理/竞价量比未校验")
        passed.append({
            "code": f.get("code"),
            "name": f.get("name") or "",
            "score": score,
            "reference_price": f.get("price"),
            "reasons": _reasons_text(f, params, proxy=proxy),
            "risk_flags": flags,
            "entry_window": params.get("buy_window", "09:30-09:32"),
            "stop_loss_pct": float(params.get("stop_loss_pct", -0.05)),
            "soft_stop_pct": float(params.get("soft_stop_pct", -0.03)),
            "take_profit_first_pct": float(params.get("take_profit_first_pct", 0.07)),
            "take_profit_max_pct": float(params.get("take_profit_max_pct", 0.15)),
            "proxy_mode": bool(proxy),
            "features": {**dict(f), "proxy_mode": bool(proxy)},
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
        f, missing = feat_mod.build_auction_features(
            code, snap, daily_bars.get(code, []), meta_map.get(code),
            sym_map.get(code), trade_date=trade_date)
        f["missing_fields"] = missing
        if missing:
            missing_rows += 1
        rows.append(f)
    quality = {"snapshot_rows": len(rows), "rows_with_missing": missing_rows}
    return rows, quality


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
    proxy_mode = bool(session_phase == "offline_simulation" or "offline" in str(snapshot_source).lower())
    regime = market_regime.evaluate_market_rows(rows, rules)
    adapt = (regime.get("adaptation") or {}).get(STRATEGY_ID) or {}
    run_cfg = dict(cfg)
    sl_scale = float(adapt.get("stop_loss_scale", 1.0))
    tp_scale = float(adapt.get("take_profit_scale", 1.0))
    for _k in ("stop_loss_pct", "soft_stop_pct"):
        if run_cfg.get(_k) is not None:
            run_cfg[_k] = _scale_pct(run_cfg[_k], sl_scale)
    for _k in ("take_profit_first_pct", "take_profit_max_pct"):
        if run_cfg.get(_k) is not None:
            run_cfg[_k] = _scale_pct(run_cfg[_k], tp_scale, 0.30)
    passed, rejects = screen(rows, run_cfg, logic_profile, proxy=proxy_mode)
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
    fresh_limit = float(cfg.get("freshness_seconds", 180))
    freshness_ok = abs(age) <= fresh_limit if session_phase == "live_intraday" else True
    status = "ok"
    warnings: list[str] = []
    if session_phase == "offline_simulation":
        warnings.append("盘后离线模拟口径：使用真实开盘价/昨收还原竞价高开，但缺少 9:25 竞价成交量，不校验竞价量比；候选带 offline_proxy 标记，仅用于链路验证，不应用于实盘决策")
    if not freshness_ok:
        status = "stale"
        warnings.append(f"快照时间差 {age:.0f}s 超过阈值 {fresh_limit:.0f}s")
    elif coverage < float(cfg.get("min_coverage", 0.85)):
        status = "degraded"
        warnings.append(f"快照覆盖率 {coverage:.1%} 低于阈值 {cfg.get('min_coverage', 0.85):.0%}")
    if status != "ok":
        # 过期/数据覆盖严重不足时不出新信号
        allocated = []
        warnings.append("数据质量不达标，已阻断新信号")
    if not rows:
        status = "degraded" if status == "ok" else status
        warnings.append("无有效快照")
    if regime.get("label") == "risk_off" or regime.get("label") == "neutral":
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
        expires_at=None,
        extra={
            "strategy_config_snapshot": {k: cfg.get(k) for k in (
                "min_score", "auction_gap_min", "auction_gap_max",
                "auction_vol_ratio_min", "auction_vol_ratio_max", "max_positions")},
            "proxy_mode": proxy_mode,
            "regime_adaptation": adapt,
            "candidate_pool": {
                "proxy_mode": proxy_mode,
                "yesterday_limit_up": rejects.get("yesterday_limit_up", 0),
                "filtered": rejects.get("filtered", 0),
                "low_score": rejects.get("low_score", 0),
                "passed": len(passed),
                "by_reason": rejects.get("by_reason") or {},
                "yesterday_by_reason": rejects.get("yesterday_by_reason") or {},
            },
        },
    )
