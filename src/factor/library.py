"""
library.py — P2 因子库定义与计算（严格 as-of，禁止前视）

数据依赖:
  - 价格/量价因子: data/tdx/tdx.db 的 daily_adj（前复权 qfq），窗口为交易日
  - 基本面因子:   data/research/research.db 的 financials，仅使用
                  announce_date <= as_of 的最近一期报告

因子清单见 FACTOR_META。所有因子缺失值保留 NaN，不做插值/补造。

符号约定:
  prior = "positive": 经济学先验预期因子值越大未来收益越高
  prior = "negative": 经济学先验预期因子值越大未来收益越低
  prior = "unknown":  无明确先验，仅看实证结果
"""
from __future__ import annotations

import re

import numpy as np
import pandas as pd

from src.data import market_rules

_ST_RE = re.compile(r"\*?ST", re.IGNORECASE)

# 因子元数据: category / lookback(交易日, 基本面为报告期) / prior / desc / as_of 规则
FACTOR_META: dict[str, dict] = {
    # 价格/量价因子
    "ret_5": {
        "category": "price", "lookback": 5, "prior": "negative",
        "desc": "近5个交易日收益率（短期反转）",
    },
    "mom_20": {
        "category": "price", "lookback": 20, "prior": "positive",
        "desc": "近20个交易日动量",
    },
    "mom_60": {
        "category": "price", "lookback": 60, "prior": "positive",
        "desc": "近60个交易日动量",
    },
    "mom_120": {
        "category": "price", "lookback": 120, "prior": "positive",
        "desc": "近120个交易日动量",
    },
    "vol_60": {
        "category": "price", "lookback": 60, "prior": "negative",
        "desc": "近60日年化波动率（低波因子）",
    },
    "volume_ratio": {
        "category": "price", "lookback": 20, "prior": "negative",
        "desc": "5日均量 / 20日均量（放量反转）",
    },
    "amihud_60": {
        "category": "price", "lookback": 60, "prior": "positive",
        "desc": "60日 Amihud 非流动性（|日收益|/成交额均值×1e9）",
    },
    # 基本面因子（as-of 公告口径）
    "bp": {
        "category": "fundamental", "lookback": 0, "prior": "positive",
        "desc": "账面市值比 bps / close（价值）",
    },
    "ep_ttm": {
        "category": "fundamental", "lookback": 0, "prior": "positive",
        "desc": "TTM 每股收益 / close（盈利收益率）",
    },
    "roe": {
        "category": "fundamental", "lookback": 0, "prior": "positive",
        "desc": "最新报告期净资产收益率 ROE",
    },
    "revenue_yoy": {
        "category": "fundamental", "lookback": 0, "prior": "positive",
        "desc": "营业总收入同比增速",
    },
    "net_profit_yoy": {
        "category": "fundamental", "lookback": 0, "prior": "positive",
        "desc": "净利润同比增速",
    },
    "gross_margin": {
        "category": "fundamental", "lookback": 0, "prior": "positive",
        "desc": "销售毛利率",
    },
    "ocf_quality": {
        "category": "fundamental", "lookback": 0, "prior": "positive",
        "desc": "每股经营现金流 / 每股净资产（现金流质量）",
    },
}

PRICE_FACTORS = [k for k, v in FACTOR_META.items() if v["category"] == "price"]
FUNDAMENTAL_FACTORS = [k for k, v in FACTOR_META.items() if v["category"] == "fundamental"]


def compute_price_factor(name: str, close: pd.DataFrame, volume: pd.DataFrame,
                         amount: pd.DataFrame, positions: list[int]) -> pd.DataFrame:
    """计算单个价格/量价因子在指定交易日位置上的横截面值。

    输入矩阵: 行=交易日(升序), 列=证券代码; positions 为行位置列表。
    返回: DataFrame(index=close.index[positions], columns=close.columns)。
    """
    if name not in PRICE_FACTORS:
        raise KeyError(f"未知价格因子: {name}")
    if name == "ret_5":
        mat = close / close.shift(5) - 1.0
    elif name == "mom_20":
        mat = close / close.shift(20) - 1.0
    elif name == "mom_60":
        mat = close / close.shift(60) - 1.0
    elif name == "mom_120":
        mat = close / close.shift(120) - 1.0
    elif name == "vol_60":
        ret = close.pct_change(fill_method=None)
        mat = ret.rolling(60, min_periods=40).std() * np.sqrt(252.0)
    elif name == "volume_ratio":
        v5 = volume.rolling(5, min_periods=5).mean()
        v20 = volume.rolling(20, min_periods=20).mean()
        mat = v5 / v20.where(v20 > 0)
    elif name == "amihud_60":
        ret = close.pct_change(fill_method=None).abs()
        amt = amount.where(amount > 0)
        daily = ret / amt
        mat = daily.rolling(60, min_periods=40).mean() * 1e9
    else:  # pragma: no cover
        raise KeyError(name)
    mat = mat.replace([np.inf, -np.inf], np.nan)
    return mat.iloc[positions].copy()


def financial_snapshot_asof(financials: pd.DataFrame, as_of: str) -> pd.DataFrame:
    """as-of 时点每只证券的最新已公告财务快照（含 TTM EPS）。

    financials 需含列: code, report_date, announce_date, name, eps, bps, roe,
    revenue_yoy, net_profit_yoy, gross_margin, ocfps。
    门槛: announce_date IS NOT NULL AND announce_date <= as_of。
    返回: index=code 的 DataFrame；无已公告数据的证券不在其中。
    """
    if financials is None or financials.empty:
        return pd.DataFrame()
    ann = financials[
        financials["announce_date"].notna()
        & (financials["announce_date"] <= as_of)
        & financials["report_date"].notna()
    ]
    if ann.empty:
        return pd.DataFrame()
    latest = (
        ann.sort_values(["code", "report_date"])
        .groupby("code", as_index=False)
        .tail(1)
        .copy()
        .reset_index(drop=True)
    )
    latest["_rid"] = range(len(latest))
    latest["_md"] = latest["report_date"].str.slice(5)
    prev_year = latest["report_date"].str.slice(0, 4).astype(int) - 1
    latest["_prev_dec"] = prev_year.astype(str) + "-12-31"
    latest["_prev_same"] = prev_year.astype(str) + "-" + latest["_md"]
    is_q4 = latest["_md"].eq("12-31").to_numpy()

    def _ttm(col: str) -> pd.Series:
        """累计值推导 TTM: Q4 用全年; 其余 = 本期 + 上年年报 - 上年同期。缺期不补造。"""
        if col not in ann.columns or col not in latest.columns:
            return pd.Series(np.nan, index=latest.index, dtype="float64")
        base = pd.to_numeric(latest[col], errors="coerce").to_numpy(dtype=float)
        m = ann.dropna(subset=[col])[["code", "report_date", col]].copy()
        m[col] = pd.to_numeric(m[col], errors="coerce")
        dec = m.rename(columns={"report_date": "_prev_dec", col: "_dec"})
        same = m.rename(columns={"report_date": "_prev_same", col: "_same"})
        keys = latest[["_rid", "code", "_prev_dec", "_prev_same"]]
        merged = (keys.merge(dec, on=["code", "_prev_dec"], how="left")
                      .merge(same, on=["code", "_prev_same"], how="left")
                      .sort_values("_rid"))
        vals = np.where(is_q4, base, base + merged["_dec"].to_numpy(dtype=float)
                        - merged["_same"].to_numpy(dtype=float))
        return pd.Series(vals, index=latest.index, dtype="float64")

    latest["eps_ttm"] = _ttm("eps")
    latest["net_profit_ttm"] = _ttm("net_profit_cum")
    latest = latest.drop(columns=["_rid", "_md", "_prev_dec", "_prev_same"])
    return latest.set_index("code")


def financial_factor_values(financials: pd.DataFrame, as_of: str,
                            close_row: pd.Series) -> tuple[dict[str, pd.Series], pd.Series]:
    """计算 as_of 当日的基本面因子横截面。

    close_row: index=code 的当日收盘价 Series。
    返回 ({factor_name: Series(index=code)}, is_st Series(bool, 未知按 False))。
    """
    snap = financial_snapshot_asof(financials, as_of)
    codes = close_row.index
    if snap.empty:
        return {k: pd.Series(np.nan, index=codes, dtype="float64") for k in FUNDAMENTAL_FACTORS}, \
            pd.Series(False, index=codes, dtype=bool)
    snap = snap.reindex(codes)
    px = close_row.where(close_row > 0)
    vals: dict[str, pd.Series] = {
        "bp": snap["bps"] / px,
        "ep_ttm": snap["eps_ttm"] / px,
        "roe": pd.to_numeric(snap["roe"], errors="coerce"),
        "revenue_yoy": pd.to_numeric(snap["revenue_yoy"], errors="coerce"),
        "net_profit_yoy": pd.to_numeric(snap["net_profit_yoy"], errors="coerce"),
        "gross_margin": pd.to_numeric(snap["gross_margin"], errors="coerce"),
        "ocf_quality": snap["ocfps"] / snap["bps"].where(snap["bps"] > 0),
    }
    vals = {k: v.replace([np.inf, -np.inf], np.nan).astype("float64") for k, v in vals.items()}
    name = snap["name"].fillna("").astype(str)
    is_st = name.map(lambda s: bool(_ST_RE.search(s)) if s else False).astype(bool)
    return vals, is_st


def build_universe_mask(close: pd.DataFrame, volume: pd.DataFrame,
                        positions: list[int], rebalance_dates: list[str],
                        st_df: pd.DataFrame | None,
                        exclude_boards: tuple[str, ...] = ("bse",),
                        limit_up_tol: float = 0.003) -> pd.DataFrame:
    """构建可交易股票池掩码（行=调仓日, 列=代码, bool）。

    过滤规则:
      1) 当日有收盘价且 >0；成交量 >0（停牌/无成交剔除）
      2) 板块不在 exclude_boards
      3) 已知 ST/*ST（来自 as-of 财报简称）剔除
      4) 当日涨停（按板块/ST 涨跌幅限制近似判定）剔除，避免假设可买入涨停板
    未知 ST 按非 ST 处理（P1 已知数据缺口，报告中注明）。
    """
    codes = list(close.columns)
    boards = [market_rules.board_of(c) for c in codes]
    allowed = np.array([b not in exclude_boards for b in boards], dtype=bool)
    base_limit = np.array([
        market_rules.price_limit_pct(c, is_st=False) or 1.0 for c in codes
    ], dtype=float)
    main_mask = np.array([b in ("sh_main", "sz_main") for b in boards], dtype=bool)

    c_now = close.iloc[positions].to_numpy(dtype=float)
    c_prev = close.shift(1).iloc[positions].to_numpy(dtype=float)
    v_now = volume.iloc[positions].to_numpy(dtype=float)
    valid = (
        np.isfinite(c_now) & (c_now > 0)
        & np.isfinite(v_now) & (v_now > 0)
        & allowed[None, :]
    )
    if st_df is not None and not st_df.empty:
        st = st_df.reindex(index=rebalance_dates, columns=codes).fillna(False).to_numpy(dtype=bool)
    else:
        st = np.zeros_like(valid)
    ret = np.where(np.isfinite(c_prev) & (c_prev > 0), c_now / c_prev - 1.0, np.nan)
    limit = np.where(st & main_mask[None, :], 0.05, base_limit[None, :])
    limit_up = np.isfinite(ret) & (ret >= limit - limit_up_tol)
    mask = valid & ~limit_up
    return pd.DataFrame(mask, index=rebalance_dates, columns=codes)


def forward_returns(close: pd.DataFrame, positions: list[int], horizon: int,
                    rebalance_dates: list[str]) -> pd.DataFrame:
    """前瞻收益: close[t+horizon]/close[t]-1（行=调仓日, 列=代码）。"""
    n_dates = len(close)
    rows = []
    for pos in positions:
        if pos + horizon >= n_dates:
            rows.append(np.full(close.shape[1], np.nan))
            continue
        cur = close.iloc[pos].to_numpy(dtype=float)
        fut = close.iloc[pos + horizon].to_numpy(dtype=float)
        with np.errstate(divide="ignore", invalid="ignore"):
            r = np.where(np.isfinite(cur) & (cur > 0), fut / cur - 1.0, np.nan)
        rows.append(r)
    return pd.DataFrame(rows, index=rebalance_dates, columns=close.columns)
