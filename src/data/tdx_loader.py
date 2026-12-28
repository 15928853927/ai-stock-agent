"""
tdx_loader.py — 通达信本地行情文件解析 (只读)

支持的二进制格式:
  *.day  日线: 32 字节/条, 小端
         uint32 date(YYYYMMDD), uint32 open, high, low, close (价格×100),
         float32 amount(元), uint32 volume(股), uint32 reserved
  *.lc1  1分钟: 32 字节/条
         uint16 date((year-2004)*2048+month*100+day), uint16 minutes,
         float32 open, high, low, close (已是元), float32 amount,
         uint32 volume, uint32 reserved

通达信目录约定:
  <vipdoc>/<market>/lday/<code>.day
  <vipdoc>/<market>/minline/<code>.lc1
"""
from __future__ import annotations

from pathlib import Path
from typing import Iterator

import numpy as np
import pandas as pd

DAY_DTYPE = np.dtype([
    ("date", "<u4"),
    ("open", "<u4"),
    ("high", "<u4"),
    ("low", "<u4"),
    ("close", "<u4"),
    ("amount", "<f4"),
    ("volume", "<u4"),
    ("reserved", "<u4"),
])

LC1_DTYPE = np.dtype([
    ("date", "<u2"),
    ("minute", "<u2"),
    ("open", "<f4"),
    ("high", "<f4"),
    ("low", "<f4"),
    ("close", "<f4"),
    ("amount", "<f4"),
    ("volume", "<u4"),
    ("reserved", "<u4"),
])

DAY_COLUMNS = ["trade_date", "open", "high", "low", "close", "amount", "volume"]
PRICE_DIVISOR = 100.0

MARKETS = ("sh", "sz", "bj")


def parse_day_file(path: str | Path, code: str | None = None) -> pd.DataFrame:
    """解析单个 .day 文件, 返回按日期升序的 DataFrame。

    字段: code(可选), trade_date(str YYYY-MM-DD), open/high/low/close(float 元),
          volume(int 股), amount(float 元)
    文件长度非 32 整数倍时截断尾部残缺记录。
    """
    path = Path(path)
    raw = path.read_bytes()
    usable = len(raw) - (len(raw) % 32)
    if usable <= 0:
        return pd.DataFrame(columns=["code"] + DAY_COLUMNS if code else DAY_COLUMNS)

    arr = np.frombuffer(raw[:usable], dtype=DAY_DTYPE)
    df = pd.DataFrame({
        "trade_date": arr["date"].astype("int64"),
        "open": arr["open"] / PRICE_DIVISOR,
        "high": arr["high"] / PRICE_DIVISOR,
        "low": arr["low"] / PRICE_DIVISOR,
        "close": arr["close"] / PRICE_DIVISOR,
        "amount": arr["amount"].astype("float64"),
        "volume": arr["volume"].astype("int64"),
    })
    if code:
        df.insert(0, "code", code)
    return df


def day_value_to_date_str(v: int) -> str:
    """YYYYMMDD 整数 -> 'YYYY-MM-DD'。非法值原样返回字符串。"""
    s = str(int(v))
    if len(s) != 8:
        return s
    return f"{s[0:4]}-{s[4:6]}-{s[6:8]}"


def _lc1_date(v: int) -> str:
    year = v // 2048 + 2004
    month = (v % 2048) // 100
    day = v % 100
    return f"{year:04d}-{month:02d}-{day:02d}"


def parse_lc1_file(path: str | Path, code: str | None = None) -> pd.DataFrame:
    """解析单个 .lc1 (1分钟) 文件。无文件或为空返回空 DataFrame。"""
    path = Path(path)
    if not path.exists():
        return pd.DataFrame()
    raw = path.read_bytes()
    usable = len(raw) - (len(raw) % 32)
    if usable <= 0:
        return pd.DataFrame()
    arr = np.frombuffer(raw[:usable], dtype=LC1_DTYPE)
    df = pd.DataFrame({
        "trade_date": [_lc1_date(v) for v in arr["date"]],
        "minute": arr["minute"].astype("int64"),
        "open": arr["open"].astype("float64"),
        "high": arr["high"].astype("float64"),
        "low": arr["low"].astype("float64"),
        "close": arr["close"].astype("float64"),
        "amount": arr["amount"].astype("float64"),
        "volume": arr["volume"].astype("int64"),
    })
    df["hhmm"] = df["minute"].map(lambda m: f"{m // 60:02d}:{m % 60:02d}")
    if code:
        df.insert(0, "code", code)
    return df


def iter_day_files(vipdoc: str | Path, markets: tuple[str, ...] = MARKETS) -> Iterator[tuple[str, str, Path]]:
    """遍历 vipdoc 下的日线文件, 产出 (market, code, path)。

    code 为带市场前缀的完整代码 (如 sh000001 / sz000001), 避免沪深同号冲突。
    """
    root = Path(vipdoc)
    for market in markets:
        lday = root / market / "lday"
        if not lday.is_dir():
            continue
        for f in sorted(lday.glob("*.day")):
            stem = f.stem  # 如 sh000001
            code = stem if stem[:2] == market else f"{market}{stem}"
            yield market, code, f


def classify_board(market: str, code: str) -> str:
    """按代码前缀归类板块, 供智能体按品种筛选。"""
    c = code
    if market == "sh":
        if c.startswith(("000", "880", "999")):
            return "index"
        if c.startswith("60"):
            return "sh_main"
        if c.startswith("68"):
            return "star"
        if c.startswith(("51", "56", "58")):
            return "etf"
        if c.startswith(("11", "12")):
            return "convertible"
        if c.startswith("50"):
            return "fund"
        if c.startswith("9"):
            return "b_share"
    elif market == "sz":
        if c.startswith("39"):
            return "index"
        if c.startswith("00"):
            return "sz_main"
        if c.startswith("30"):
            return "chinext"
        if c.startswith(("15", "16", "18")):
            return "fund"
        if c.startswith("12"):
            return "convertible"
        if c.startswith("20"):
            return "b_share"
    elif market == "bj":
        return "bse"
    return "other"
