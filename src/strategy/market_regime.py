"""
market_regime.py — 多维市场环境识别与策略自适应（只做评价、差异化降仓与止损/止盈调节，绝不否决/清空候选）

维度:
  - breadth       : 上涨家数占比
  - sentiment     : 涨停/跌停家数对比
  - momentum      : 全市场平均涨跌幅
  - volatility    : 全市场涨跌幅离散度（越高越不稳定）
阶段:
  - label 保持 risk_on / neutral / risk_off 三态（兼容旧逻辑与前端）
  - phase 额外区分 panic（极端行情：宽度极差 / 跌停潮 / 平均大跌）
  - adaptation 按 (phase, 策略) 输出差异化仓位系数、止损/止盈缩放与策略偏好顺序
  - veto 永远为 False（按既定约束：市场评价只调整仓位/止盈止损，不否决候选）
"""
from __future__ import annotations

import math

from src.data import market_rules
from src.strategy import features as feat_mod

STRATEGY_IDS = ("auction_momentum", "tail_1430", "swing_selector")

DEFAULT_CFG = {
    "enabled": True,
    "breadth_risk_off": 0.35,
    "breadth_risk_on": 0.60,
    "avg_change_risk_off": -0.012,
    "avg_change_risk_on": 0.006,
    "limit_down_risk_off": 50,
    "limit_down_risk_on_max": 20,
    "exposure_multiplier": {"risk_on": 1.0, "neutral": 0.85, "risk_off": 0.60},
    "min_exposure_multiplier": 0.30,
    # 极端行情（panic）判定：任一满足即进入极端防守阶段
    "panic_breadth_max": 0.15,
    "panic_limit_down_min": 80,
    "panic_avg_change_max": -0.025,
    # 不同阶段下各策略的仓位系数相对因子（体现策略自动切换/偏好）
    # 各阶段各策略的绝对仓位系数（直接作用于策略预算；取代旧版统一 ×0.60 粗放降仓）
    # 波段策略经 2024-2026 日线回测证伪：弱市/恐慌减仓与紧止损会显著降低收益与夏普，故保持 1.0；
    # 竞价/尾盘缺少历史盘中快照无法回测，按风险偏好保留弱市/恐慌降仓（待纸面样本继续验证）。
    "strategy_exposure_multiplier": {
        "risk_on": {"auction_momentum": 1.0, "tail_1430": 1.0, "swing_selector": 1.0},
        "neutral": {"auction_momentum": 0.90, "tail_1430": 0.90, "swing_selector": 1.0},
        "risk_off": {"auction_momentum": 0.80, "tail_1430": 0.70, "swing_selector": 1.0},
        "panic": {"auction_momentum": 0.45, "tail_1430": 0.35, "swing_selector": 1.0},
    },
    # 止损/止盈保持原策略参数（回测显示 panic 紧止损被洗出、risk_on 放大止盈均降低收益）
    "stop_loss_scale": {"risk_on": 1.0, "neutral": 1.0, "risk_off": 1.0, "panic": 1.0},
    "take_profit_scale": {"risk_on": 1.0, "neutral": 1.0, "risk_off": 1.0, "panic": 1.0},
    "strategy_preference": {
        "risk_on": ["auction_momentum", "tail_1430", "swing_selector"],
        "neutral": ["auction_momentum", "tail_1430", "swing_selector"],
        "risk_off": ["swing_selector", "auction_momentum", "tail_1430"],
        "panic": ["swing_selector", "auction_momentum", "tail_1430"],
    },
}


def _cfg(rules: dict | None) -> dict:
    cfg = dict(DEFAULT_CFG)
    raw = rules.get("market_regime") if isinstance(rules, dict) else None
    if isinstance(raw, dict):
        for k, v in raw.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                merged = {kk: (dict(vv) if isinstance(vv, dict) else vv) for kk, vv in cfg[k].items()}
                for kk, vv in v.items():
                    if isinstance(vv, dict) and isinstance(merged.get(kk), dict):
                        merged[kk] = {**merged[kk], **vv}
                    else:
                        merged[kk] = vv
                cfg[k] = merged
            else:
                cfg[k] = v
    return cfg


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def classify_stats(stats: dict, rules: dict | None = None) -> dict:
    """由市场横截面统计量统一分类（实盘与历史回测共用）。"""
    cfg = _cfg(rules)
    n = int(stats.get("valid_count") or 0)
    breadth = float(stats.get("breadth") if stats.get("breadth") is not None else 0.5)
    avg_chg = float(stats.get("avg_change_pct") or 0.0)
    median_chg = float(stats.get("median_change_pct") if stats.get("median_change_pct") is not None
                       else avg_chg)
    limit_up = int(stats.get("limit_up_count") or 0)
    limit_down = int(stats.get("limit_down_count") or 0)
    dispersion = float(stats.get("dispersion") if stats.get("dispersion") is not None else 0.015)

    label = "neutral"
    reasons: list[str] = []
    if n == 0:
        reasons.append("无有效涨跌幅数据，按中性处理")
    else:
        risk_off_hits = []
        if breadth < float(cfg.get("breadth_risk_off", 0.35)):
            risk_off_hits.append(f"上涨家数占比 {breadth:.1%} < {cfg.get('breadth_risk_off', 0.35):.0%}")
        if limit_down >= int(cfg.get("limit_down_risk_off", 50)):
            risk_off_hits.append(f"跌停 {limit_down} 家 ≥ {cfg.get('limit_down_risk_off', 50)}")
        if avg_chg <= float(cfg.get("avg_change_risk_off", -0.012)):
            risk_off_hits.append(f"平均涨跌幅 {avg_chg:.2%} ≤ {cfg.get('avg_change_risk_off', -0.012):.1%}")
        risk_on_hits = []
        if breadth >= float(cfg.get("breadth_risk_on", 0.60)):
            risk_on_hits.append(f"上涨家数占比 {breadth:.1%} ≥ {cfg.get('breadth_risk_on', 0.60):.0%}")
        if avg_chg >= float(cfg.get("avg_change_risk_on", 0.006)):
            risk_on_hits.append(f"平均涨跌幅 {avg_chg:.2%} ≥ {cfg.get('avg_change_risk_on', 0.006):.1%}")
        if limit_down <= int(cfg.get("limit_down_risk_on_max", 20)):
            risk_on_hits.append(f"跌停 {limit_down} 家 ≤ {cfg.get('limit_down_risk_on_max', 20)}")
        if risk_off_hits:
            label = "risk_off"
            reasons.extend(risk_off_hits)
        elif len(risk_on_hits) >= 2:
            label = "risk_on"
            reasons.extend(risk_on_hits)
        else:
            reasons.append(
                f"上涨占比 {breadth:.1%}、平均涨跌 {avg_chg:.2%}、跌停 {limit_down} 家，处于中性区间")

    # 极端行情阶段 panic
    panic_hits: list[str] = []
    if n > 0:
        if breadth <= float(cfg.get("panic_breadth_max", 0.15)):
            panic_hits.append(f"上涨家数占比 {breadth:.1%} ≤ {cfg.get('panic_breadth_max', 0.15):.0%}")
        if limit_down >= int(cfg.get("panic_limit_down_min", 80)):
            panic_hits.append(f"跌停 {limit_down} 家 ≥ {cfg.get('panic_limit_down_min', 80)}")
        if avg_chg <= float(cfg.get("panic_avg_change_max", -0.025)):
            panic_hits.append(f"平均涨跌幅 {avg_chg:.2%} ≤ {cfg.get('panic_avg_change_max', -0.025):.1%}")
    phase = "panic" if panic_hits else label

    # 四维评分 0~100（仅展示/解释/回测归因）
    dimensions = {
        "breadth": round(_clamp(breadth * 100.0, 0.0, 100.0), 1),
        "sentiment": round(_clamp(50.0 + limit_up * 1.5 - limit_down * 2.5, 0.0, 100.0), 1),
        "momentum": round(_clamp(50.0 + avg_chg * 2500.0, 0.0, 100.0), 1),
        "volatility": round(_clamp(100.0 - dispersion * 2500.0, 0.0, 100.0), 1),
    }
    raw_score = 50.0 + (breadth - 0.5) * 80.0 + avg_chg * 1500.0 - min(35.0, limit_down * 0.4)
    health = round(max(0.0, min(100.0, raw_score)), 1)

    mult_map = cfg.get("exposure_multiplier") or {}
    base_mult = float(mult_map.get(label, 1.0))
    min_mult = float(cfg.get("min_exposure_multiplier", 0.30))
    base_mult = round(_clamp(base_mult, min_mult, 1.0), 2)

    strat_map = (cfg.get("strategy_exposure_multiplier") or {}).get(phase) or {}
    stop_scale = float((cfg.get("stop_loss_scale") or {}).get(phase, 1.0))
    take_scale = float((cfg.get("take_profit_scale") or {}).get(phase, 1.0))
    pref = list((cfg.get("strategy_preference") or {}).get(phase) or STRATEGY_IDS)
    adaptation = {}
    for sid in STRATEGY_IDS:
        sm = float(strat_map.get(sid, base_mult))
        adapted_mult = round(_clamp(sm, min_mult, 1.0), 2)
        adaptation[sid] = {
            "strategy_id": sid,
            "phase": phase,
            "exposure_multiplier": adapted_mult,
            "strategy_multiplier": round(sm, 2),
            "stop_loss_scale": round(_clamp(stop_scale, 0.3, 1.5), 2),
            "take_profit_scale": round(_clamp(take_scale, 0.3, 2.0), 2),
            "preferred_rank": pref.index(sid) + 1 if sid in pref else len(pref) + 1,
            "veto": False,
            "note": (f"阶段 {phase}: 仓位系数 ×{adapted_mult:.2f}，止损缩放 ×{stop_scale:.2f}，"
                     f"止盈缩放 ×{take_scale:.2f}；仅调整仓位/止盈止损，不否决候选"),
        }

    summary = (f"市场评价: {label}（健康分 {health}，上涨占比 {breadth:.1%}，"
               f"跌停 {limit_down} 家）；建议仓位系数 ×{base_mult:.2f}，不否决候选")
    if phase == "panic":
        summary += "；极端行情阶段 panic，已启用防守参数（不否决候选）"

    return {
        "label": label,
        "phase": phase,
        "extreme": phase == "panic",
        "exposure_multiplier": base_mult,
        "veto": False,
        "applied_to": "建议仓位系数与策略差异化降仓/止损止盈调节（不阻断、不清空候选）",
        "health_score": health,
        "breadth": round(breadth, 4),
        "avg_change_pct": round(avg_chg, 6),
        "median_change_pct": round(median_chg, 6),
        "dispersion": round(dispersion, 6),
        "limit_up_count": limit_up,
        "limit_down_count": limit_down,
        "valid_count": n,
        "dimensions": dimensions,
        "adaptation": adaptation,
        "strategy_preference": pref,
        "panic_hits": panic_hits,
        "reasons": reasons + panic_hits,
        "summary": summary,
    }


def _stats_from_rows(rows: list[dict]) -> dict:
    changes: list[float] = []
    up = down = flat = limit_up = limit_down = 0
    for r in rows or []:
        chg = feat_mod.safe_float(r.get("change_pct"))
        if chg is None:
            continue
        changes.append(chg)
        if chg > 0:
            up += 1
        elif chg < 0:
            down += 1
        else:
            flat += 1
        code = str(r.get("code") or "")
        is_st = bool(r.get("is_st"))
        lp = market_rules.price_limit_pct(code, is_st) if code else 0.10
        lp = lp or 0.10
        if chg >= lp - 0.005:
            limit_up += 1
        elif chg <= -(lp - 0.005):
            limit_down += 1
    n = len(changes)
    breadth = round(up / n, 4) if n else 0.5
    avg_chg = round(sum(changes) / n, 6) if n else 0.0
    sorted_chg = sorted(changes)
    median_chg = round(sorted_chg[n // 2], 6) if n else 0.0
    dispersion = 0.0
    if n:
        mean = sum(changes) / n
        dispersion = round(math.sqrt(sum((c - mean) ** 2 for c in changes) / n), 6)
    return {
        "valid_count": n, "up_count": up, "down_count": down, "flat_count": flat,
        "breadth": breadth, "avg_change_pct": avg_chg, "median_change_pct": median_chg,
        "limit_up_count": limit_up, "limit_down_count": limit_down,
        "dispersion": dispersion,
    }


def evaluate_market_rows(rows: list[dict], rules: dict | None = None) -> dict:
    """从带 change_pct/code/is_st/board 的横截面行评估市场环境（不否决任何候选）。"""
    stats = _stats_from_rows(rows)
    res = classify_stats(stats, rules)
    res.update({
        "up_count": stats["up_count"],
        "down_count": stats["down_count"],
        "flat_count": stats["flat_count"],
    })
    return res


def evaluate_from_summary(summary: dict, rules: dict | None = None) -> dict:
    """用每日自评的 market_summary（含 breadth/limit/avg）生成市场评价，用于无 plan 场景。"""
    s = summary or {}
    up = int(s.get("up_count") or 0)
    down = int(s.get("down_count") or 0)
    total = int(s.get("total_count") or (up + down))
    breadth = float(s.get("breadth")) if s.get("breadth") is not None else (
        round(up / total, 4) if total else 0.5)
    avg = float(s.get("sh_index_pct_chg") or 0.0)
    limit_down = int(s.get("limit_down_count") or 0)
    limit_up = int(s.get("limit_up_count") or 0)
    stats = {
        "valid_count": total, "breadth": breadth, "avg_change_pct": avg,
        "median_change_pct": avg, "limit_up_count": limit_up,
        "limit_down_count": limit_down, "dispersion": 0.015,
    }
    res = classify_stats(stats, rules)
    res.update({"up_count": up, "down_count": down, "source": "market_summary"})
    return res
