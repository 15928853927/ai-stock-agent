"""
market_rules.py — A股交易规则常量与涨跌停价计算

覆盖:
  - 涨跌幅限制: 主板 10% (ST/*ST 5%), 创业板/科创板 20%, 北交所 30%
  - 涨跌停价: 以昨收为基准, 按交易所口径四舍五入到 0.01 元
  - 停牌/无成交判定: 当日无记录或成交量为 0

已知边界 (不在此处臆造):
  - 新股上市首日/注册制前几日无涨跌幅限制, 需外部上市日期标记;
  - 科创板/创业板 ST 仍为 20% (不适用 5%);
  - 退市整理期、风险警示板其他特殊规则未覆盖。
"""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP

# 板块 -> 常规涨跌幅限制
BOARD_LIMIT = {
    "sh_main": 0.10,
    "sz_main": 0.10,
    "chinext": 0.20,
    "star": 0.20,
    "bse": 0.30,
}


def board_of(code: str) -> str:
    """带市场前缀代码 -> 板块 (与 tdx.db symbols.board 口径一致; 非股票返回 other)。"""
    s = str(code).strip().lower()
    market, digits = (s[:2], s[2:]) if len(s) == 8 and s[:2] in ("sh", "sz", "bj") else ("", s)
    if market == "bj" or digits.startswith(("43", "83", "87", "88", "92", "82", "81", "40")):
        return "bse"
    if market == "sh" or digits.startswith(("60", "68")):
        if digits.startswith("68"):
            return "star"
        return "sh_main" if digits.startswith("60") else "other"
    if market == "sz" or digits.startswith(("00", "30")):
        if digits.startswith("30"):
            return "chinext"
        return "sz_main" if digits.startswith("00") else "other"
    return "other"


def price_limit_pct(code: str, is_st: bool = False) -> float | None:
    """给定证券的涨跌幅限制比例; 非股票/未知板块返回 None (不限制)。"""
    board = board_of(code)
    base = BOARD_LIMIT.get(board)
    if base is None:
        return None
    if is_st and board in ("sh_main", "sz_main"):
        return 0.05
    return base


def _round_price(v: float) -> float:
    return float(Decimal(str(v)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def limit_prices(code: str, pre_close: float, is_st: bool = False) -> tuple[float | None, float | None]:
    """返回 (涨停价, 跌停价)。pre_close<=0 或板块不限制时返回 (None, None)。"""
    pct = price_limit_pct(code, is_st)
    if pct is None or not pre_close or pre_close <= 0:
        return None, None
    up = _round_price(pre_close * (1.0 + pct))
    down = _round_price(pre_close * (1.0 - pct))
    return up, down


def detect_limit(code: str, pre_close: float, high: float, low: float,
                 close: float | None = None, is_st: bool = False,
                 tol: float = 0.005) -> dict:
    """根据当日 OHLC 判定是否触及涨跌停。

    返回 {"limit_up_price", "limit_down_price", "is_limit_up", "is_limit_down"}。
    只要最高价触及涨停价即视为涨停(触板), 最低价触及跌停价即视为跌停。
    """
    up, down = limit_prices(code, pre_close, is_st)
    res = {"limit_up_price": up, "limit_down_price": down,
           "is_limit_up": False, "is_limit_down": False}
    if up is None or down is None:
        return res
    if high is not None and high >= up - tol:
        res["is_limit_up"] = True
    if low is not None and low <= down + tol:
        res["is_limit_down"] = True
    return res


def is_suspended(volume: int | float | None, has_row: bool = True) -> bool:
    """停牌/无成交判定: 当日无行情记录或成交量为 0。"""
    if not has_row:
        return True
    try:
        return float(volume or 0) <= 0
    except (TypeError, ValueError):
        return True
