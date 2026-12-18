"""
analyze_enhanced_filter_removals.py — 统计增强双低过滤剔除的转债分布

输出:
  1. 被评级过滤剔除的券评级分布
  2. 被规模过滤剔除的券规模分布
  3. 各过滤条件独立剔除数量(在基础过滤候选池上)
  4. 评估前视偏差方向: 2024年时哪些券可能评级更高
"""
import json
import pickle
import sys
from pathlib import Path

import numpy as np
import pandas as pd

BASE_DIR = Path(__file__).resolve().parents[1]
CACHE_PATH = BASE_DIR / "data" / "output" / "_cb_history_cache.pkl"
OUT_PATH = BASE_DIR / "data" / "output" / "enhanced_filter_removal_stats.json"

PRICE_MAX = 135
PREMIUM_MAX = 35
TOP_N = 5


def load_factors():
    import akshare as ak
    df = ak.bond_cb_list_em()
    df["债券代码"] = df["债券代码"].astype(str).str.zfill(6)
    out = pd.DataFrame({
        "code": df["债券代码"],
        "rating": df["信用评级"].astype(str).str.strip(),
        "issue_size_yi": pd.to_numeric(df["发行规模"], errors="coerce"),
        "stock_name": df["正股简称"].astype(str),
        "list_date": df["上市时间"].astype(str),
    })
    return out.set_index("code")


def rating_pass(r: str) -> bool:
    order = {"AAA": 4, "AA+": 3, "AA": 2, "AA-": 1}
    return order.get(r, 0) >= 1


def main():
    print("[1/3] 加载缓存与快照...")
    with open(CACHE_PATH, "rb") as f:
        cache = pickle.load(f)
    factors = load_factors()
    print(f"  缓存券数: {len(cache)}, 快照券数: {len(factors)}")

    # 汇总所有月份的基础过滤候选池
    all_pool = {}  # code -> 出现在候选池的月份数
    for code, df in cache.items():
        if code not in factors.index:
            continue
        m = df[["收盘价", "转股溢价率", "转股价值"]].copy()
        m.index = pd.to_datetime(m.index)
        m = m.resample("ME").last().dropna(subset=["收盘价", "转股溢价率"])
        for dt, row in m.iterrows():
            if row["收盘价"] < PRICE_MAX and row["转股溢价率"] < PREMIUM_MAX:
                all_pool.setdefault(code, []).append(dt.strftime("%Y-%m"))

    print(f"\n[2/3] 基础过滤候选池(任意月份出现过): {len(all_pool)} 只")

    # 对每只券独立应用各过滤条件
    removal = {
        "rating_reject": [],
        "size_reject": [],
        "call_risk_reject": [],
        "st_reject": [],
    }
    for code in all_pool:
        r = factors.loc[code]
        # 1. 评级
        if not rating_pass(r["rating"]):
            removal["rating_reject"].append(code)
        # 2. 规模
        size = r["issue_size_yi"]
        if pd.isna(size) or size <= 2:
            removal["size_reject"].append(code)
        # 3. 强赎风险(用缓存中最近一个月的转股价值近似)
        df = cache[code]
        cv = df["转股价值"].dropna()
        if not cv.empty:
            latest_cv = cv.iloc[-1]
            price_to_call = (latest_cv / 100.0) / 1.30
            # 用当前溢价率
            latest_premium = df["转股溢价率"].dropna().iloc[-1]
            if price_to_call > 0.85 and latest_premium > 15:
                removal["call_risk_reject"].append(code)
        # 4. ST
        if "ST" in str(r["stock_name"]).upper():
            removal["st_reject"].append(code)

    # 评级分布(被剔除的)
    rating_dist = factors.loc[removal["rating_reject"]]["rating"].value_counts().to_dict()
    # 规模分布(被剔除的)
    size_series = factors.loc[removal["size_reject"]]["issue_size_yi"].dropna()
    size_bins = {
        "<1亿": int((size_series < 1).sum()),
        "1-2亿": int(((size_series >= 1) & (size_series < 2)).sum()),
        "2-3亿": int(((size_series >= 2) & (size_series < 3)).sum()),
    }

    print("\n[3/3] 各过滤条件独立剔除数量(在基础候选池上):")
    print(f"  评级过滤剔除: {len(removal['rating_reject'])} 只")
    print(f"    评级分布: {rating_dist}")
    print(f"  规模过滤剔除: {len(removal['size_reject'])} 只")
    print(f"    规模分布: {size_bins}")
    print(f"  强赎风险剔除: {len(removal['call_risk_reject'])} 只")
    print(f"  ST过滤剔除: {len(removal['st_reject'])} 只")

    # 评估前视偏差: 被评级剔除的券中, 2024年上市的有多少
    # 这些券如果2024年评级更高, 当前快照会低估它们当时的可得性
    rated_reject_list = removal["rating_reject"]
    listed_2024 = []
    for code in rated_reject_list:
        ld = factors.loc[code, "list_date"]
        if isinstance(ld, str) and ld.startswith("2024"):
            listed_2024.append(code)
    print(f"\n[前视偏差评估] 被评级剔除的 {len(rated_reject_list)} 只券中, 2024年上市的: {len(listed_2024)} 只")
    print(f"  这些券2024年时可能评级更高(新券通常初始评级较高), 当前快照将其误判为不可投")

    # 输出JSON
    result = {
        "base_pool_size": len(all_pool),
        "removal_counts": {k: len(v) for k, v in removal.items()},
        "rating_reject_distribution": rating_dist,
        "size_reject_distribution": size_bins,
        "lookahead_bias_assessment": {
            "rating_snapshot_bias": "likely_positive",
            "reason": "当前评级快照可能高估增强双低在2026年的表现, 因2024年时部分转债评级可能更高、后被下调",
            "rated_reject_listed_2024_count": len(listed_2024),
            "note": "无法获取历史评级变迁数据, 该偏差方向为定性判断",
        },
    }
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"\n输出: {OUT_PATH}")


if __name__ == "__main__":
    main()
