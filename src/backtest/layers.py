"""
layers.py — 三层组合的真实历史净值构建 (供 src/backtest/backtest.py 使用)

每层均基于真实历史数据, 不使用随机游走模拟:
  small_cap   : P4 滚动样本外验证结果 (scripts/factor_walkforward.py)
                as-of 财务 + 前复权行情 + 20交易日调仓 + 交易成本, 日频按持仓收盘价盯市
  convertible : 双低轮动真实历史 (akshare bond_cb_value_analysis_em 历史缓存)
                月度调仓, 与实盘规则一致: price<120 / 溢价率<20% / top_n=10 / 增强过滤启用
  futures     : IC/IM 真实合约日线 (data/research/futures_hist.db) + 本地现货指数
                按实盘年化贴水阈值(>8% 远月 / <4% 近月 / 中间近月)月度选合约, 持有到期前自动移仓
  benchmark   : 本地通达信 daily 指数日线 (sh000300 / sh000905)

已知口径限制会写入各层 meta["limitations"], 并在回测报告中如实披露。
"""
from __future__ import annotations

import json
import pickle
import sqlite3
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from src.backtest import costs
from src.backtest import futures_hist

BASE_DIR = Path(__file__).resolve().parents[2]
RULES_PATH = BASE_DIR / "config" / "rules.json"
TDX_DB = BASE_DIR / "data" / "tdx" / "tdx.db"
WF_PATH = BASE_DIR / "data" / "research" / "factor_walkforward.json"
CB_CACHE_PATH = BASE_DIR / "data" / "output" / "_cb_history_cache.pkl"
CB_SNAPSHOT_PATH = BASE_DIR / "data" / "research" / "cb_snapshot.json"

FUTURES_ROUND_TRIP_COST = 0.0002   # 单次移仓/换月双边成本(手续费+滑点), 保守取 2bp
RATING_ORDER = {"AAA": 4, "AA+": 3, "AA": 2, "AA-": 1}
MIN_RATING = "AA-"
MIN_SIZE_YI = 2.0
MAX_CALL_RISK_RATIO = 0.85


@dataclass
class LayerNav:
    """单层日频净值序列"""
    layer_name: str
    dates: list[str] = field(default_factory=list)
    nav: list[float] = field(default_factory=list)
    returns: list[float] = field(default_factory=list)
    data_quality: str = "unavailable"      # real / real_rotation / unavailable
    source: str = ""
    meta: dict = field(default_factory=dict)


def load_rules(path: Path | str = RULES_PATH) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def target_weights_from_rules(rules: dict | None = None) -> dict:
    """按 config/rules.json 的层权重上限计算目标权重与现金权重。"""
    rules = rules or load_rules()
    w = {
        "small_cap": float(rules["small_cap"]["layer_weight_cap"]),
        "convertible": float(rules["convertible"]["layer_weight_cap"]),
        "futures": float(rules["futures_basis"]["layer_weight_cap"]),
    }
    w["cash"] = round(1.0 - sum(w.values()), 4)
    return w


def _finalize(layer_name: str, nav_s: pd.Series, quality: str, source: str, meta: dict,
              start: str | None = None, end: str | None = None) -> LayerNav:
    """切片并归一化到起点=1.0, 计算日收益率。"""
    s = pd.to_numeric(nav_s, errors="coerce").dropna()
    s = s[~s.index.duplicated(keep="last")].sort_index()
    if start:
        s = s[s.index >= start]
    if end:
        s = s[s.index <= end]
    if s.empty:
        return LayerNav(layer_name=layer_name, data_quality="unavailable", source=source, meta=meta)
    s = s / float(s.iloc[0])
    rets = s.pct_change().fillna(0.0)
    return LayerNav(
        layer_name=layer_name,
        dates=[str(d) for d in s.index],
        nav=[round(float(v), 6) for v in s.values],
        returns=[round(float(r), 8) for r in rets.values],
        data_quality=quality,
        source=source,
        meta=meta,
    )


# ================================================================
# 1. 小市值层: P4 滚动样本外验证 (真实 as-of 数据)
# ================================================================
def build_small_cap_nav(start: str | None = None, end: str | None = None, *,
                        wf_path: Path | str = WF_PATH, tdx_db: Path | str = TDX_DB) -> LayerNav:
    """由 factor_walkforward.json 的样本外持仓与净收益构建日频净值。

    每个调仓期: 期初按 picks 等权买入(成交成本已体现在 period 的 strategy_net 中),
    期内按 picks 前复权收盘价盯市, 期末净值精确等于 1 + strategy_net。
    """
    p = Path(wf_path)
    if not p.exists():
        raise FileNotFoundError(f"缺少 {p}, 请先运行 scripts/factor_walkforward.py")
    rep = json.loads(p.read_text(encoding="utf-8"))
    recs = (rep.get("oos") or {}).get("period_records") or []
    if not recs or "strategy_picks" not in recs[0]:
        raise RuntimeError("factor_walkforward.json 缺少 strategy_picks, 请重跑 scripts/factor_walkforward.py")
    horizon = int((rep.get("methodology") or {}).get("horizon_days") or 20)

    conn = sqlite3.connect(f"file:{Path(tdx_db).as_posix()}?mode=ro", uri=True)
    try:
        all_dates = [r[0] for r in conn.execute(
            "SELECT DISTINCT trade_date FROM daily_adj ORDER BY trade_date")]
        pos_of = {d: i for i, d in enumerate(all_dates)}
        periods = []
        for i, r in enumerate(recs):
            d0 = r.get("date")
            if not d0 or d0 not in pos_of:
                continue
            if i + 1 < len(recs) and recs[i + 1].get("date") in pos_of:
                d1 = recs[i + 1]["date"]
            else:
                d1 = all_dates[min(pos_of[d0] + horizon, len(all_dates) - 1)]
            picks = [c for c in (r.get("strategy_picks") or []) if c]
            if not picks or d1 <= d0:
                continue
            periods.append({
                "d0": d0, "d1": d1, "picks": picks,
                "net": float(r.get("strategy_net") or 0.0),
                "gross": float(r.get("strategy_gross") or 0.0),
                "turnover": float(r.get("strategy_turnover") or 0.0),
            })
        if not periods:
            return LayerNav(layer_name="small_cap", data_quality="unavailable",
                            source="factor_walkforward.json 无有效调仓期")
        picks_all = sorted({c for per in periods for c in per["picks"]})
        d_first, d_last = periods[0]["d0"], periods[-1]["d1"]
        marks = ",".join("?" * len(picks_all))
        rows = conn.execute(
            f"SELECT code, trade_date, close FROM daily_adj "
            f"WHERE trade_date >= ? AND trade_date <= ? AND code IN ({marks})",
            (d_first, d_last, *picks_all),
        ).fetchall()
    finally:
        conn.close()

    px = pd.DataFrame(rows, columns=["code", "trade_date", "close"])
    px["close"] = pd.to_numeric(px["close"], errors="coerce")
    close = px.pivot_table(index="trade_date", columns="code", values="close", aggfunc="last")
    close = close.reindex([d for d in all_dates if d_first <= d <= d_last])
    close = close.where(close > 0)

    nav_vals: dict[str, float] = {}
    base = 1.0
    for idx, per in enumerate(periods):
        d0, d1, picks, net = per["d0"], per["d1"], per["picks"], per["net"]
        if d0 not in nav_vals:
            nav_vals[d0] = base
        sub = close.loc[d0:d1, [c for c in picks if c in close.columns]]
        sub = sub.ffill(limit=5)
        if sub.empty or sub.shape[1] == 0:
            # 无行情: 期限收益直接作用在期末
            end_val = base * (1.0 + net)
            nav_vals[d1] = end_val
            base = end_val
            continue
        first = sub.iloc[0].dropna()
        if first.empty:
            end_val = base * (1.0 + net)
            nav_vals[d1] = end_val
            base = end_val
            continue
        rel = sub[first.index].div(first, axis=1).mean(axis=1).clip(lower=0.0)
        rel_end = float(rel.iloc[-1]) if len(rel) else 1.0
        if rel_end <= 0:
            rel_end = 1.0
        # 将期末净值精确对齐到 1 + strategy_net (成本/换手已计入 net)
        k = (1.0 + net) / rel_end
        for d, rv in rel.items():
            if d <= d0:
                continue
            if len(periods) > idx + 1 or d <= d1:
                nav_vals[d] = base * k * float(rv)
        base = base * (1.0 + net)
        nav_vals[d1] = base

    if not nav_vals:
        return LayerNav(layer_name="small_cap", data_quality="unavailable",
                        source="factor_walkforward.json 持仓行情缺失")
    nav_s = pd.Series(nav_vals).sort_index()
    meta = {
        "backtest_method": "walk_forward_factor_rotation",
        "method_note": "P4 滚动样本外验证(OOS, 训练期冻结权重): as-of 财报+前复权行情, 20交易日调仓, top_n=10, 候选池=最小市值前50, 市值锚定0.5, 扣双边交易成本(佣金/过户费/印花税/滑点)",
        "data_sources": [
            "data/tdx/tdx.db daily_adj(前复权日线)",
            "data/research/research.db financials(as-of 公告日财务)",
            "data/research/factor_walkforward.json(逐期样本外持仓与净收益)",
        ],
        "n_periods": len(periods),
        "window": {"start": periods[0]["d0"], "end": periods[-1]["d1"]},
        "return_mode": "net_of_cost",
        "limitations": [
            "缺少历史总股本/流通市值, 历史市值由归母净利润/EPS 推导的股价代理",
            "ST 状态取 as-of 财报简称(季度快照), 非逐日精确区间",
            "行情历史自 2021-01 起, 股票池存在幸存者偏差",
            "因子权重与 0.5 市值锚定比例在同一样本外区间选定, 存在选择偏差",
        ],
    }
    return _finalize("small_cap", nav_s, "real",
                     "walkforward_oos: daily_adj + research.db as-of", meta, start, end)


# ================================================================
# 2. 转债层: 双低轮动真实历史 (与实盘规则一致)
# ================================================================
def load_cb_snapshot(path: Path | str = CB_SNAPSHOT_PATH, max_age_days: int = 7,
                     allow_fetch: bool = True) -> pd.DataFrame | None:
    """读取/刷新转债当前快照(评级/发行规模/正股简称)。失败返回 None。"""
    p = Path(path)
    if p.exists():
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
            rows = obj.get("rows") or []
            if rows:
                fetched_at = pd.Timestamp(obj.get("fetched_at"))
                age_days = (pd.Timestamp.now() - fetched_at).total_seconds() / 86400
                if age_days <= max_age_days or not allow_fetch:
                    df = pd.DataFrame(rows)
                    return df.set_index("code")
        except (OSError, ValueError, TypeError):
            pass
    if not allow_fetch:
        return None
    try:
        import akshare as ak
        df = ak.bond_cb_list_em()
        df["债券代码"] = df["债券代码"].astype(str).str.zfill(6)
        out = pd.DataFrame({
            "code": df["债券代码"],
            "rating": df["信用评级"].astype(str).str.strip(),
            "issue_size_yi": pd.to_numeric(df["发行规模"], errors="coerce"),
            "stock_name": df["正股简称"].astype(str),
        })
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({
            "fetched_at": pd.Timestamp.now().isoformat(timespec="seconds"),
            "source": "akshare.bond_cb_list_em",
            "rows": out.to_dict(orient="records"),
        }, ensure_ascii=False), encoding="utf-8")
        return out.set_index("code")
    except Exception:
        return None


def _rating_pass(rating: str) -> bool:
    return RATING_ORDER.get(str(rating or "").strip(), 0) >= RATING_ORDER[MIN_RATING]


def select_convertible_picks(price: pd.Series, premium_pct: pd.Series, conv_value: pd.Series,
                             snap: pd.DataFrame | None, rc: dict) -> list[str]:
    """按实盘规则筛选并排序 -> 双低前 top_n。premium_pct 为百分点数值。"""
    price_max = float(rc.get("price_max", 120))
    prem_max = float(rc.get("premium_rate_max", 0.20)) * 100.0
    top_n = int(rc.get("top_n", 10))
    valid = price.notna() & premium_pct.notna()
    base = valid & (price < price_max) & (premium_pct < prem_max)
    codes = base[base].index.tolist()
    passed = []
    for code in codes:
        prem = float(premium_pct.loc[code])
        # 增强过滤: 强赎风险(标准 130% 条款近似), 与实盘一致
        cv = conv_value.get(code) if conv_value is not None else None
        try:
            cv = float(cv)
        except (TypeError, ValueError):
            cv = float("nan")
        if cv == cv and cv > 0:
            price_to_call = (cv / 100.0) / 1.30
            if price_to_call > MAX_CALL_RISK_RATIO and prem > 15:
                continue
        if snap is not None and code in snap.index:
            row = snap.loc[code]
            rating = str(row.get("rating", "") or "").strip()
            if rating and not _rating_pass(rating):
                continue
            size = row.get("issue_size_yi")
            try:
                size = float(size)
            except (TypeError, ValueError):
                size = float("nan")
            if size == size and size <= MIN_SIZE_YI:
                continue
            if "ST" in str(row.get("stock_name", "")).upper():
                continue
        dl = float(price.loc[code]) + prem
        passed.append((dl, code))
    passed.sort(key=lambda x: (x[0], x[1]))
    return [c for _, c in passed[:top_n]]


def _month_end_dates(calendar: list[str], start: str, end: str) -> list[str]:
    """交易日历中的每月最后一个交易日(基于完整日历判断, 区间末日非月末时不计入)。"""
    out: list[str] = []
    for i, d in enumerate(calendar):
        if not (start <= d <= end):
            continue
        nxt = calendar[i + 1] if i + 1 < len(calendar) else None
        if nxt is None or nxt[:7] != d[:7]:
            out.append(d)
    return out


def build_convertible_nav(start: str | None = None, end: str | None = None, *,
                          rules: dict | None = None, cache_path: Path | str = CB_CACHE_PATH,
                          snapshot_path: Path | str = CB_SNAPSHOT_PATH,
                          tdx_db: Path | str = TDX_DB, allow_fetch: bool = True) -> LayerNav:
    """转债双低轮动真实历史日频净值(月度调仓)。"""
    rules = rules or load_rules()
    rc = rules["convertible"]
    cache_p = Path(cache_path)
    if not cache_p.exists():
        raise FileNotFoundError(f"缺少转债历史缓存 {cache_p}")
    with open(cache_p, "rb") as f:
        cache = pickle.load(f)
    if not isinstance(cache, dict) or not cache:
        return LayerNav(layer_name="convertible", data_quality="unavailable", source="转债历史缓存为空")

    snap = load_cb_snapshot(snapshot_path, allow_fetch=allow_fetch)
    price_map, prem_map, cv_map = {}, {}, {}
    for code, df in cache.items():
        if df is None or len(df) == 0:
            continue
        idx = pd.to_datetime(df.index).strftime("%Y-%m-%d")
        d = df.copy()
        d.index = idx
        d = d[~d.index.duplicated(keep="last")].sort_index()
        if "收盘价" in d.columns:
            price_map[str(code).zfill(6)] = pd.to_numeric(d["收盘价"], errors="coerce")
        if "转股溢价率" in d.columns:
            prem_map[str(code).zfill(6)] = pd.to_numeric(d["转股溢价率"], errors="coerce")
        if "转股价值" in d.columns:
            cv_map[str(code).zfill(6)] = pd.to_numeric(d["转股价值"], errors="coerce")
    if not price_map:
        return LayerNav(layer_name="convertible", data_quality="unavailable", source="转债缓存无收盘价列")
    price_panel = pd.DataFrame(price_map).sort_index()
    prem_panel = pd.DataFrame(prem_map).reindex(price_panel.index)
    cv_panel = pd.DataFrame(cv_map).reindex(price_panel.index)

    all_dates = list(price_panel.index)
    cal = futures_hist.load_calendar(tdx_db)
    if cal:
        rebal = _month_end_dates(cal, all_dates[0], all_dates[-1])
    else:
        rebal = _month_end_dates(all_dates, all_dates[0], all_dates[-1])
    # 保证首个交易日也作为建仓日
    if rebal and rebal[0] > all_dates[0]:
        if rebal[0][:7] == all_dates[0][:7]:
            rebal[0] = all_dates[0]
        else:
            rebal.insert(0, all_dates[0])
    if not rebal:
        return LayerNav(layer_name="convertible", data_quality="unavailable", source="无可用调仓日")

    # 日收益率矩阵(缺失视为停牌/无报价 -> 0)
    rets_panel = price_panel.pct_change()

    cost_cfg = costs.load_cost_config()
    nav_vals: dict[str, float] = {}
    base = 1.0
    prev_picks: list[str] = []
    nav_vals[rebal[0]] = base
    total_turnover = 0.0
    rebal_counts = 0
    for j, r in enumerate(rebal):
        nxt = rebal[j + 1] if j + 1 < len(rebal) else all_dates[-1]
        # 调仓日快照: 取 <= r 的最近一行(停牌券沿用前值)
        snap_px = price_panel.loc[:r].ffill().iloc[-1] if len(price_panel.loc[:r]) else price_panel.iloc[0]
        snap_prem = prem_panel.loc[:r].ffill().iloc[-1] if len(prem_panel.loc[:r]) else prem_panel.iloc[0]
        snap_cv = cv_panel.loc[:r].ffill().iloc[-1] if len(cv_panel.loc[:r]) else cv_panel.iloc[0]
        picks = select_convertible_picks(snap_px, snap_prem, snap_cv, snap, rc)
        if not picks:
            picks = prev_picks
        # 交易成本: 初始建仓买侧; 后续换仓 = 变动笔数占比 × 双边综合费率
        rt_rate = float(costs.round_trip_cost(100000.0, cost_cfg, trade_date=r)["total_rate"])
        if j == 0:
            cost_frac = 0.5 * rt_rate  # 仅买入侧
        else:
            added = len(set(picks) - set(prev_picks))
            cost_frac = rt_rate * (added / max(len(picks), 1))
            total_turnover += (added / max(len(picks), 1))
        base *= (1.0 - cost_frac)
        nav_vals[r] = base if j == 0 else nav_vals.get(r, base)

        # 期间每日盯市: (r, nxt]
        period_dates = [d for d in all_dates if r < d <= nxt]
        if picks and period_dates:
            r_mat = rets_panel.reindex(index=period_dates, columns=picks).fillna(0.0)
            daily = r_mat.mean(axis=1).clip(lower=-0.5)
            cur = base
            for d, rr in daily.items():
                cur = cur * (1.0 + float(rr))
                nav_vals[d] = cur
            base = cur
        else:
            for d in period_dates:
                nav_vals[d] = base
        prev_picks = picks
        rebal_counts += 1

    nav_s = pd.Series(nav_vals).sort_index()
    meta = {
        "backtest_method": "dual_low_rotation_daily_marked",
        "method_note": "月度调仓双低轮动, 与实盘规则一致: 价格<120、转股溢价率<20%、top_n=10, 增强过滤启用(评级>=AA-、发行规模>2亿、强赎风险、正股ST)",
        "data_sources": [
            "data/output/_cb_history_cache.pkl (akshare bond_cb_value_analysis_em 历史收盘价/转股溢价率, 528只在市券)",
            f"转债评级/规模快照: {'akshare.bond_cb_list_em 当前快照(本地缓存)' if snap is not None else '缺失(未应用评级/规模/ST过滤)'}",
            "config/trading_cost.json(双边佣金/过户费/印花税/滑点)",
        ],
        "n_rebalances": rebal_counts,
        "window": {"start": all_dates[0], "end": all_dates[-1]},
        "avg_monthly_one_way_turnover": round(total_turnover / max(rebal_counts - 1, 1), 4) if rebal_counts > 1 else 0.0,
        "return_mode": "net_of_cost",
        "limitations": [
            "存活偏差 likely: 缓存仅覆盖当前在市 528 只转债, 无退市转债列表",
            "评级/发行规模/正股简称为当前快照, 未还原历史变迁, 存在前视偏差",
            "强赎风险按标准 130% 条款与转股价值近似判定, 非公告原文",
            "历史缓存区间 2024-03-25 ~ 2026-12-14, 样本期有限",
        ],
    }
    return _finalize("convertible", nav_s, "real_rotation",
                     "cb_dual_low_rotation: _cb_history_cache + current snapshot", meta, start, end)


# ================================================================
# 3. 期指层: IC/IM 真实合约基差策略
# ================================================================
def _pick_contract(avail: list[tuple[str, str]], spot: float, close_now: pd.Series,
                   high_th: float, low_th: float, cur_date: str) -> tuple[str | None, str, float]:
    """按实盘规则选择合约: 年化贴水>high -> 远月; <low -> 近月; 中间 -> 近月(主力)。

    avail: [(contract, expiry)] 当日可交易的未到期合约, 已按 expiry 升序。
    返回 (target_contract, mode, near_annualized)
    """
    if not avail:
        return None, "none", 0.0
    near_c, near_exp = avail[0]
    far_c, far_exp = avail[-1]
    d_near = max((pd.Timestamp(near_exp) - pd.Timestamp(cur_date)).days, 1)
    near_px = float(close_now.get(near_c, np.nan))
    if not np.isfinite(near_px) or near_px <= 0 or spot <= 0:
        return near_c, "near", 0.0
    ann = (spot - near_px) / spot * (365.0 / d_near)
    if ann > high_th and far_c != near_c:
        return far_c, "far", ann
    if ann < low_th:
        return near_c, "near", ann
    return near_c, "main", ann


def _simulate_futures_kind(g: pd.DataFrame, spot_series: pd.Series, dates: list[str],
                           high_th: float, low_th: float) -> tuple[pd.Series, dict]:
    """单品种(IC 或 IM)合约多头策略日收益模拟。"""
    pivot = g.pivot_table(index="trade_date", columns="contract", values="close", aggfunc="last")
    pivot = pivot.reindex(dates)
    exp_map = g.drop_duplicates("contract").set_index("contract")["expiry"].to_dict()
    rebal_set = set(_month_end_dates(dates, dates[0], dates[-1]))

    rets = pd.Series(0.0, index=dates, dtype=float)
    mode_counts = {"far": 0, "near": 0, "main": 0, "none": 0}
    rolls = 0
    held: str | None = None
    prev_close: float | None = None

    def _avail(t: str) -> list[tuple[str, str]]:
        row = pivot.loc[t] if t in pivot.index else pd.Series(dtype=float)
        out = []
        for c in pivot.columns:
            px = row.get(c, np.nan)
            exp = exp_map.get(c, "")
            if pd.notna(px) and px > 0 and exp >= t:
                out.append((c, exp))
        out.sort(key=lambda x: (x[1], x[0]))
        return out

    for i, t in enumerate(dates):
        spot = float(spot_series.get(t, np.nan))
        row = pivot.loc[t] if t in pivot.index else pd.Series(dtype=float)
        cost_today = 0.0
        if i == 0:
            avail = _avail(t)
            target, mode, _ = _pick_contract(avail, spot, row, high_th, low_th, t)
            mode_counts[mode] += 1
            held = target
            prev_close = float(row.get(held, np.nan)) if held else None
            # 开仓买侧成本(约一半双边)
            rets.iloc[i] = -(FUTURES_ROUND_TRIP_COST / 2.0)
            continue

        r = 0.0
        px_now = float(row.get(held, np.nan)) if held else np.nan
        if held and np.isfinite(px_now) and px_now > 0 and prev_close and prev_close > 0:
            r = px_now / prev_close - 1.0
        elif held:
            # 持仓合约当日无数据(到期/停牌): 自动移仓到剩余期限最近的可用合约
            avail = _avail(t)
            if avail:
                new_c = avail[0][0]
                new_px = float(row.get(new_c, np.nan))
                if np.isfinite(new_px) and new_px > 0:
                    prev_row = pivot.loc[dates[i - 1]] if dates[i - 1] in pivot.index else pd.Series(dtype=float)
                    new_prev = float(prev_row.get(new_c, np.nan))
                    r = (new_px / new_prev - 1.0) if (np.isfinite(new_prev) and new_prev > 0) else 0.0
                    held, px_now = new_c, new_px
                    cost_today += FUTURES_ROUND_TRIP_COST
                    rolls += 1

        if t in rebal_set:
            avail = _avail(t)
            target, mode, _ = _pick_contract(avail, spot, row, high_th, low_th, t)
            mode_counts[mode] += 1
            if target and target != held:
                tp = float(row.get(target, np.nan))
                if np.isfinite(tp) and tp > 0:
                    if held is not None:
                        cost_today += FUTURES_ROUND_TRIP_COST
                        rolls += 1
                    held, px_now = target, tp

        rets.iloc[i] = r - cost_today
        prev_close = px_now if (held and np.isfinite(px_now) and px_now > 0) else prev_close

    return rets, {"mode_selection_counts": mode_counts, "rolls": rolls}


def build_futures_nav(start: str | None = None, end: str | None = None, *,
                      rules: dict | None = None, hist_db: Path | str = futures_hist.HIST_DB,
                      tdx_db: Path | str = TDX_DB) -> LayerNav:
    """IC/IM 合约多头基差策略真实历史日频净值(两品种各 50%)。"""
    rules = rules or load_rules()
    fr = rules["futures_basis"]
    daily = futures_hist.load_daily(hist_db)
    spot = futures_hist.load_spot(tdx_db)
    if daily is None or daily.empty or not spot:
        return LayerNav(layer_name="futures", data_quality="unavailable",
                        source="期指历史合约缓存缺失, 请先运行 python -m src.backtest.futures_hist")
    contract_dates = set(daily["trade_date"].unique())
    cal = set(futures_hist.load_calendar(tdx_db))
    all_dates = contract_dates & cal if cal else contract_dates
    for s in spot.values():
        all_dates &= set(s.index)
    # 合约阶梯完整期从 2024-01-02 开始(此前仅有部分季月合约, 无法还原当月/远月完整结构)
    min_ladder_date = "2024-01-02"
    eff_start = max(start or min_ladder_date, min_ladder_date)
    dates = sorted(d for d in all_dates
                   if d >= eff_start and (end is None or d <= end))
    if len(dates) < 2:
        return LayerNav(layer_name="futures", data_quality="unavailable", source="期指回测区间无数据")

    kind_rets: dict[str, pd.Series] = {}
    stats: dict[str, dict] = {}
    for kind, high_key, low_key in (
        ("IC", "IC_discount_annualized_threshold_high", "IC_discount_annualized_threshold_low"),
        ("IM", "IM_discount_annualized_threshold_high", "IM_discount_annualized_threshold_low"),
    ):
        if kind not in spot:
            continue
        g = daily[daily["kind"] == kind]
        if g.empty:
            continue
        r_s, st = _simulate_futures_kind(
            g, spot[kind], dates, float(fr[high_key]), float(fr[low_key]))
        kind_rets[kind] = r_s
        stats[kind] = st
    if not kind_rets:
        return LayerNav(layer_name="futures", data_quality="unavailable", source="IC/IM 合约数据缺失")

    df_ret = pd.DataFrame(kind_rets)
    layer_ret = df_ret.mean(axis=1).fillna(0.0)
    nav_s = (1.0 + layer_ret).cumprod()
    nav_s.iloc[0] = 1.0
    meta = {
        "backtest_method": "index_futures_basis_rule_based",
        "method_note": "IC/IM 各 50% 名义本金做多期货合约; 每月末按近月年化贴水选择合约: >8% 选远月, <4% 选近月, 中间选近月(主力); 合约到期前自动移仓; 每次换月/移仓计 2bp 双边成本",
        "data_sources": [
            "data/research/futures_hist.db (akshare futures_zh_daily_sina 逐合约日线, IC/IM)",
            "data/tdx/tdx.db daily sh000905/sh000852(现货指数)",
            "config/rules.json futures_basis 阈值",
        ],
        "params": {
            "IC_high": fr["IC_discount_annualized_threshold_high"],
            "IC_low": fr["IC_discount_annualized_threshold_low"],
            "IM_high": fr["IM_discount_annualized_threshold_high"],
            "IM_low": fr["IM_discount_annualized_threshold_low"],
            "round_trip_cost_per_roll": FUTURES_ROUND_TRIP_COST,
            "sub_weight": {"IC": 0.5, "IM": 0.5},
        },
        "kind_stats": stats,
        "window": {"start": dates[0], "end": dates[-1]},
        "return_mode": "net_of_cost",
        "limitations": [
            "按收盘价换月/移仓, 未模拟盘中滑点与涨跌停流动性限制",
            "期货头寸按 1 倍名义本金计算收益, 未计入保证金占用利息与强平风险",
            "“贴水适中→主力合约”以近月合约近似主力(未使用成交量/持仓量判定主力)",
            "现货指数为本地通达信日线收盘价",
        ],
    }
    return _finalize("futures", nav_s, "real",
                     "futures_hist contract daily + tdx spot index", meta, start, end)


# ================================================================
# 4. 基准
# ================================================================
BENCHMARK_NAMES = {"sh000300": "沪深300", "sh000905": "中证500"}


def build_benchmark_nav(code: str, start: str | None = None, end: str | None = None, *,
                        tdx_db: Path | str = TDX_DB) -> LayerNav:
    """基准指数日频净值(本地通达信 daily 全历史, 避免外部接口640条截断)。"""
    p = Path(tdx_db)
    if not p.exists():
        return LayerNav(layer_name=code, data_quality="unavailable", source="tdx.db 缺失")
    conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT trade_date, close FROM daily WHERE code=? ORDER BY trade_date", (code,)
        ).fetchall()
    finally:
        conn.close()
    if not rows:
        return LayerNav(layer_name=code, data_quality="unavailable", source=f"tdx daily 无 {code}")
    s = pd.Series([float(r[1]) for r in rows], index=[r[0] for r in rows])
    s = s[s > 0]
    meta = {
        "name": BENCHMARK_NAMES.get(code, code),
        "data_sources": ["data/tdx/tdx.db daily(指数日线)"],
        "method_note": "本地指数日线收盘价, 日频净值",
    }
    return _finalize(code, s, "real", f"tdx_daily_{code}", meta, start, end)
