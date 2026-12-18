"""
enhanced_rotation_backtest.py — 增强双低轮动回测: 传统双低 vs 增强双低对比

增强过滤条件(在 price<135 / premium<35% 基础上叠加):
  1. 信用评级 >= AA- (剔除 A+ 及以下)
  2. 剩余规模 > 2 亿元 (用发行规模近似)
  3. 强赎风险过滤: 股价/强赎触发价 > 85% 且 溢价率 > 15% 则剔除
     (强赎触发价 = 转股价 * 130%, 标准条款; 股价/转股价 = 转股价值/100)
  4. 正股 ST 过滤: 正股简称含 "ST" 剔除 (净利润数据不可得, 未实现)

数据来源:
  - 历史价/溢价率: data/output/_cb_history_cache.pkl (528只已缓存)
  - 评级/规模/正股信息: akshare bond_cb_list_em() 一次性当前快照

输出: data/output/enhanced_rotation_backtest.json
"""
import json
import pickle
import sys
from pathlib import Path

import numpy as np
import pandas as pd

BASE_DIR = Path(__file__).resolve().parents[1]
CACHE_PATH = BASE_DIR / "data" / "output" / "_cb_history_cache.pkl"
OUTPUT_PATH = BASE_DIR / "data" / "output" / "enhanced_rotation_backtest.json"

TOP_N = 5
COSTS = [0.0005, 0.001, 0.0015]
PRICE_MAX = 135
PREMIUM_MAX = 35  # 百分点


def load_enhance_factors() -> pd.DataFrame:
    """从 akshare 取当前快照: 评级/规模/正股简称/正股价/转股价"""
    import akshare as ak
    df = ak.bond_cb_list_em()
    df["债券代码"] = df["债券代码"].astype(str).str.zfill(6)
    out = pd.DataFrame({
        "code": df["债券代码"],
        "rating": df["信用评级"].astype(str).str.strip(),
        "issue_size_yi": pd.to_numeric(df["发行规模"], errors="coerce"),  # 亿元
        "stock_name": df["正股简称"].astype(str),
    })
    return out.set_index("code")


def rating_pass(rating: str) -> bool:
    """仅保留 AA- 及以上。评级排序: AAA>AA+>AA>AA-, A+ 及以下剔除"""
    order = {"AAA": 4, "AA+": 3, "AA": 2, "AA-": 1}
    return order.get(rating, 0) >= 1


def make_monthly_pool(cache: dict, factors: pd.DataFrame) -> dict:
    """
    对每只券构建月末面板: price, premium_pct, conv_value
    返回 {month_str: DataFrame(index=code, cols=[price,premium_pct,conv_value,rating,size_yi,stock_name])}
    """
    monthly = {}
    for code, df in cache.items():
        if df.empty:
            continue
        f_row = factors.loc[code] if code in factors.index else None
        # 月末重采样
        m = df[["收盘价", "转股溢价率", "转股价值"]].copy()
        m.index = pd.to_datetime(m.index)
        m = m.resample("ME").last().dropna(subset=["收盘价", "转股溢价率"])
        for dt, row in m.iterrows():
            key = dt.strftime("%Y-%m")
            monthly.setdefault(key, {})[code] = {
                "price": float(row["收盘价"]),
                "premium_pct": float(row["转股溢价率"]),
                "conv_value": float(row["转股价值"]) if not pd.isna(row["转股价值"]) else np.nan,
            }
    # 合并 factors
    for key in monthly:
        for code in monthly[key]:
            if code in factors.index:
                r = factors.loc[code]
                monthly[key][code]["rating"] = r["rating"]
                monthly[key][code]["size_yi"] = r["issue_size_yi"]
                monthly[key][code]["stock_name"] = r["stock_name"]
            else:
                monthly[key][code]["rating"] = ""
                monthly[key][code]["size_yi"] = np.nan
                monthly[key][code]["stock_name"] = ""
    return monthly


def filter_pool(bonds: dict, enhanced: bool) -> list[str]:
    """返回通过过滤的 code 列表。enhanced=False 仅基础过滤。"""
    passed = []
    for code, b in bonds.items():
        price = b["price"]
        prem = b["premium_pct"]
        if not (price < PRICE_MAX and prem < PREMIUM_MAX):
            continue
        if enhanced:
            # 1. 评级
            if not rating_pass(b.get("rating", "")):
                continue
            # 2. 规模 > 2 亿
            size = b.get("size_yi", np.nan)
            if pd.isna(size) or size <= 2:
                continue
            # 3. 强赎风险: 股价/强赎触发价 > 85% 且 溢价率 > 15%
            #    股价/强赎触发价 = 转股价值/100 / 1.30
            cv = b.get("conv_value", np.nan)
            if not pd.isna(cv):
                price_to_call = (cv / 100.0) / 1.30
                if price_to_call > 0.85 and prem > 15:
                    continue
            # 4. 正股 ST
            if "ST" in str(b.get("stock_name", "")).upper():
                continue
        passed.append(code)
    return passed


def run_backtest(monthly: dict, enhanced: bool, cost: float) -> dict:
    """月度轮动回测。返回 nav_curve, yearly, metrics, turnover"""
    months = sorted(monthly.keys())
    # 跳过首个月(无上月收益基准)
    holdings = []  # list[code]
    nav = 1.0
    nav_curve = []
    holdings_prev = []
    total_trades = 0

    for i, mkey in enumerate(months):
        pool = filter_pool(monthly[mkey], enhanced)
        # 双低排序
        scored = sorted(
            pool,
            key=lambda c: monthly[mkey][c]["price"] + monthly[mkey][c]["premium_pct"],
        )
        target = scored[:TOP_N]

        # 计算当月收益(基于上月持仓)
        if i > 0 and holdings_prev:
            m_prev = months[i - 1]
            rets = []
            for c in holdings_prev:
                if c in monthly[mkey] and c in monthly[m_prev]:
                    p0 = monthly[m_prev][c]["price"]
                    p1 = monthly[mkey][c]["price"]
                    if p0 > 0:
                        rets.append(p1 / p0 - 1)
            if rets:
                month_ret = float(np.mean(rets))
            else:
                month_ret = 0.0
            # 换手成本: 进出换手 = 单边
            turnover = len(set(target) ^ set(holdings_prev))
            cost_drag = (turnover / TOP_N) * cost
            nav *= (1 + month_ret - cost_drag)
            total_trades += turnover
        else:
            month_ret = 0.0
            turnover = 0

        nav_curve.append({"month": mkey, "nav": nav, "ret": month_ret, "turnover": turnover})
        holdings_prev = target

    # 指标
    n = len(nav_curve)
    if n < 2:
        return {}
    navs = np.array([x["nav"] for x in nav_curve])
    total_return = navs[-1] / navs[0] - 1
    years = n / 12.0
    annual = (1 + total_return) ** (1 / years) - 1 if years > 0 else 0

    peak = np.maximum.accumulate(navs)
    dd = (navs - peak) / peak
    max_dd = float(dd.min())

    rets = np.array([x["ret"] for x in nav_curve[1:]])
    sharpe = float((rets.mean() / rets.std()) * np.sqrt(12)) if rets.std() > 0 else 0
    calmar = float(annual / abs(max_dd)) if max_dd != 0 else 0

    # 分年度
    yearly = {}
    for x in nav_curve:
        y = x["month"][:4]
        yearly.setdefault(y, []).append(x)
    yearly_out = {}
    for y, items in yearly.items():
        ys = np.array([it["nav"] for it in items])
        yr_ret = ys[-1] / ys[0] - 1 if len(ys) > 1 else 0.0
        ypeak = np.maximum.accumulate(ys)
        ydd = ((ys - ypeak) / ypeak).min() if len(ys) > 1 else 0.0
        yearly_out[y] = {"return": round(float(yr_ret), 4), "drawdown": round(float(ydd), 4)}

    return {
        "final_nav": round(float(navs[-1]), 4),
        "total_return": round(float(total_return), 4),
        "annual_return": round(float(annual), 4),
        "max_drawdown": round(max_dd, 4),
        "sharpe": round(sharpe, 4),
        "calmar": round(calmar, 4),
        "annual_turnover": round(total_trades / years, 1) if years > 0 else 0,
        "yearly": yearly_out,
        "nav_curve": nav_curve,
    }


def main():
    print("[1/4] 加载历史缓存...")
    with open(CACHE_PATH, "rb") as f:
        cache = pickle.load(f)
    print(f"  缓存券数: {len(cache)}")

    print("[2/4] 拉取 akshare 当前快照(评级/规模/正股)...")
    factors = load_enhance_factors()
    print(f"  快照券数: {len(factors)}")
    print(f"  评级分布: {factors['rating'].value_counts().to_dict()}")

    print("[3/4] 构建月度面板...")
    monthly = make_monthly_pool(cache, factors)
    print(f"  月份数: {len(monthly)}")
    sample_m = sorted(monthly.keys())[-1]
    print(f"  最新月 {sample_m} 候选券: {len(monthly[sample_m])}")

    # 统计过滤后候选池规模
    trad_pool = []
    enh_pool = []
    for mkey in sorted(monthly.keys()):
        trad_pool.append(len(filter_pool(monthly[mkey], False)))
        enh_pool.append(len(filter_pool(monthly[mkey], True)))
    pool_stats = {
        "traditional": {"mean": round(float(np.mean(trad_pool)), 1), "min": int(np.min(trad_pool)), "max": int(np.max(trad_pool))},
        "enhanced": {"mean": round(float(np.mean(enh_pool)), 1), "min": int(np.min(enh_pool)), "max": int(np.max(enh_pool))},
    }
    print(f"  传统候选池月均: {pool_stats['traditional']['mean']}, 增强候选池月均: {pool_stats['enhanced']['mean']}")

    print("[4/4] 跑传统 vs 增强 x 三档成本...")
    results = {"traditional": {}, "enhanced": {}}
    for cost in COSTS:
        key = f"cost_{cost*100:.2f}%"
        results["traditional"][key] = run_backtest(monthly, enhanced=False, cost=cost)
        results["enhanced"][key] = run_backtest(monthly, enhanced=True, cost=cost)
        t = results["traditional"][key]
        e = results["enhanced"][key]
        print(f"  {key}: 传统 年化{t['annual_return']:.2%} 回撤{t['max_drawdown']:.2%} | "
              f"增强 年化{e['annual_return']:.2%} 回撤{e['max_drawdown']:.2%}")

    output = {
        "method": "traditional_vs_enhanced_dual_low",
        "enhanced_filters": {
            "rating_min": "AA-",
            "size_min_yi": 2.0,
            "call_risk_filter": "price_to_call>0.85 AND premium>15% (强赎触发价=转股价*130%)",
            "stock_st_filter": "正股简称含ST",
            "net_profit_filter": "NOT_IMPLEMENTED (需逐只正股财务接口, 限流风险)",
        },
        "data_note": "评级/规模为当前快照, 历史变迁未还原; 强赎触发价按标准130%条款近似",
        "pool_size_stats": pool_stats,
        "results": results,
    }
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2, default=str)
    print(f"\n输出: {OUTPUT_PATH}")

    # 打印对比汇总
    print("\n" + "=" * 80)
    print("对比汇总 (0.10% 成本档)")
    print("=" * 80)
    for label, path in [("传统双低", "traditional"), ("增强双低", "enhanced")]:
        r = results[path]["cost_0.10%"]
        print(f"\n[{label}]")
        print(f"  年化: {r['annual_return']:.2%}  最大回撤: {r['max_drawdown']:.2%}  "
              f"夏普: {r['sharpe']:.2f}  Calmar: {r['calmar']:.2f}  年换手: {r['annual_turnover']:.0f}只")
        for y in sorted(r["yearly"].keys()):
            yy = r["yearly"][y]
            print(f"    {y}: 收益{yy['return']:.2%}  回撤{yy['drawdown']:.2%}")


if __name__ == "__main__":
    main()
