"""
futures_fetch.py — 期指基差实时取数与计算
取 IC/IM 当月合约实时价 + 对应现货指数实时价, 计算年化基差率(贴水为正)。

数据源(按优先级):
  主源: 腾讯财经 qt.gtimg.cn/q=nf_IC<合约月> / sh000905 / sh000852
  备源: 新浪财经 hq.sinajs.cn/list=nf_IC<合约月> (期货)
  末源: akshare 期货接口 (未安装则跳过)
全部失败 -> 返回 None, 由上层回退 sample_basis.json。

输出:
  {"IC_annualized": float, "IM_annualized": float,
   "source": "tencent"|"sina"|"akshare", "timestamp": ISO, "detail": {...}}
  其中 source 为最终命中的具体来源; 全部失败返回 None(由上层回退 sample)。

年化基差率(贴水为正) = (现货价 - 期货价) / 现货价 × (365 / 剩余天数)
剩余天数 = 当月合约到期日(合约月第三个周五) - 今天

独立运行: python src/algorithm/futures_fetch.py
"""
import json
import sys
import urllib.request
from datetime import datetime, timezone, timedelta, date
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE_DIR))

CN_TZ = timezone(timedelta(hours=8))
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

# 现货指数映射: IC -> 中证500, IM -> 中证1000
SPOT_CODE = {"IC": "sh000905", "IM": "sh000852"}


def _now_iso() -> str:
    return datetime.now(CN_TZ).isoformat(timespec="seconds")


def _f(v):
    """安全转 float, 失败返回 None"""
    try:
        if v is None:
            return None
        s = str(v).strip()
        if s == "" or s in ("-", "--", "None"):
            return None
        return float(s)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- 合约月
def third_friday(year: int, month: int) -> date:
    """返回 year-month 的第三个周五(中金所股指合约到期日)。"""
    d = date(year, month, 1)
    # 找到第一个周五
    while d.weekday() != 4:  # Monday=0 ... Friday=4
        d += timedelta(days=1)
    return d + timedelta(days=14)  # 第三个周五


def current_contract_month(today: date) -> tuple[int, int]:
    """返回当月合约的 (年, 月): 未到本月第三个周五则为本月, 否则为下月。"""
    exp = third_friday(today.year, today.month)
    if today <= exp:
        return today.year, today.month
    ny, nm = today.year, today.month + 1
    if nm > 12:
        nm = 1
        ny += 1
    return ny, nm


def candidate_months(today: date, n: int = 4) -> list[tuple[int, int]]:
    """生成从当月合约开始的 n 个候选合约月, 用于某合约无数据时顺延。"""
    y, m = current_contract_month(today)
    out = []
    for _ in range(n):
        out.append((y, m))
        m += 1
        if m > 12:
            m = 1
            y += 1
    return out


def ym_suffix(year: int, month: int) -> str:
    """合约月后缀, 如 2026/12 -> '2612'。"""
    return f"{year % 100:02d}{month:02d}"


# ---------------------------------------------------------------- 现货(腾讯)
def fetch_spot() -> dict | None:
    """取中证500/中证1000 现货指数现价, 返回 {'IC': float, 'IM': float} 或 None。"""
    codes = [SPOT_CODE["IC"], SPOT_CODE["IM"]]
    url = "http://qt.gtimg.cn/q=" + ",".join(codes)
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        raw = urllib.request.urlopen(req, timeout=8).read().decode("gbk", errors="replace")
    except Exception:
        return None

    out = {}
    for kind, code in SPOT_CODE.items():
        marker = f'v_{code}="'
        for line in raw.split(";"):
            line = line.strip()
            if marker not in line:
                continue
            body = line.split('="', 1)[1].rstrip('"')
            f = body.split("~")
            # 实测索引: 3=现价
            if len(f) > 3:
                price = _f(f[3])
                if price is not None and price > 0:
                    out[kind] = price
            break
    return out if len(out) == 2 else None


# ---------------------------------------------------------------- 期货主源: 腾讯
def fetch_tencent_future(kind: str, year: int, month: int) -> float | None:
    code = f"nf_{kind}{ym_suffix(year, month)}"
    url = "http://qt.gtimg.cn/q=" + code
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        raw = urllib.request.urlopen(req, timeout=8).read().decode("gbk", errors="replace")
    except Exception:
        return None
    if "none_match" in raw or '=""' in raw:
        return None
    # 腾讯期货字段分隔同股票用 ~, 取现价字段; 不同接口索引可能漂移, 容错扫描。
    body = raw.split('="', 1)[-1].rstrip('";\n')
    f = body.split("~")
    for idx in (3, 4, 5, 6, 7):
        if idx < len(f):
            price = _f(f[idx])
            if price is not None and price > 1000:
                return price
    return None


# ---------------------------------------------------------------- 期货备源: 新浪
def fetch_sina_future(kind: str, year: int, month: int) -> float | None:
    code = f"nf_{kind}{ym_suffix(year, month)}"
    url = "https://hq.sinajs.cn/list=" + code
    req = urllib.request.Request(
        url, headers={**HEADERS, "Referer": "https://finance.sina.com.cn"}
    )
    try:
        raw = urllib.request.urlopen(req, timeout=8).read().decode("gbk", errors="replace")
    except Exception:
        return None
    if f'hq_str_{code}=""' in raw or f'hq_str_{code}=' not in raw:
        return None
    body = raw.split('="', 1)[1].rsplit('"', 1)[0]
    f = body.split(",")
    if len(f) < 9:
        return None
    # 实测新浪 nf_ 期货字段: 3=昨结, 7=买一价, 8=卖一价
    bid = _f(f[7])
    ask = _f(f[8])
    prev_settle = _f(f[3])
    price = None
    if bid and bid > 0 and ask and ask > 0:
        price = (bid + ask) / 2
    elif bid and bid > 0:
        price = bid
    elif ask and ask > 0:
        price = ask
    elif prev_settle and prev_settle > 0:
        price = prev_settle
    return price if (price and price > 1000) else None


# ---------------------------------------------------------------- 期货末源: akshare
def fetch_akshare_future(kind: str, year: int, month: int) -> float | None:
    try:
        import akshare as ak
    except ImportError:
        return None
    sym = f"{kind}{ym_suffix(year, month)}"
    try:
        df = ak.futures_zh_realtime(symbol=kind)
        if df is None or len(df) == 0:
            return None
        row = df[df["symbol"].astype(str).str.upper() == sym.upper()]
        if len(row) == 0:
            row = df[df["代码"].astype(str).str.upper() == sym.upper()] if "代码" in df.columns else row
        if len(row) == 0:
            return None
        for col in ("最新价", "现价", "last", "close"):
            if col in df.columns:
                price = _f(row.iloc[0][col])
                if price is not None and price > 1000:
                    return price
    except Exception:
        return None
    return None


def fetch_future_price(kind: str, year: int, month: int) -> tuple[float | None, str]:
    """按 腾讯 -> 新浪 -> akshare 顺序取某合约价格, 返回 (price, source_label)。"""
    p = fetch_tencent_future(kind, year, month)
    if p is not None:
        return p, "tencent"
    p = fetch_sina_future(kind, year, month)
    if p is not None:
        return p, "sina"
    p = fetch_akshare_future(kind, year, month)
    if p is not None:
        return p, "akshare"
    return None, "none"


# ---------------------------------------------------------------- 主入口
def fetch_basis() -> dict | None:
    """计算 IC/IM 年化基差率(贴水为正), 失败返回 None。"""
    today = datetime.now(CN_TZ).date()
    spot = fetch_spot()
    if not spot:
        print("[futures_fetch] 现货指数取数失败")
        return None

    result_detail = {}
    annualized = {}
    realtime_labels = set()
    for kind in ("IC", "IM"):
        chosen = None
        for (y, m) in candidate_months(today):
            price, label = fetch_future_price(kind, y, m)
            if price is not None:
                chosen = (price, label, y, m)
                break
        if chosen is None:
            print(f"[futures_fetch] {kind} 期货实时价取数失败(所有候选月)")
            return None
        price, label, y, m = chosen
        exp = third_friday(y, m)
        days = (exp - today).days
        if days <= 0:
            days = 1  # 到期当日/之后兜底, 避免除零
        ann = (spot[kind] - price) / spot[kind] * (365.0 / days)
        annualized[kind] = round(ann, 6)
        realtime_labels.add(label)
        result_detail[kind] = {
            "contract": f"{kind}{ym_suffix(y, m)}",
            "future_price": price,
            "spot_price": spot[kind],
            "expiry": exp.isoformat(),
            "days_to_expiry": days,
            "raw_discount": round((spot[kind] - price) / spot[kind], 6),
            "annualized": round(ann, 6),
            "source": label,
        }

    # source: 两个品种最终命中的具体来源(若不一致取腾讯优先, 否则取第一个)
    if "tencent" in realtime_labels:
        source = "tencent"
    elif "sina" in realtime_labels:
        source = "sina"
    elif "akshare" in realtime_labels:
        source = "akshare"
    else:
        source = "none"
    return {
        "IC_annualized": annualized["IC"],
        "IM_annualized": annualized["IM"],
        "source": source,
        "timestamp": _now_iso(),
        "detail": result_detail,
    }


if __name__ == "__main__":
    res = fetch_basis()
    if res is None:
        print("实时基差取数失败, 将回退 sample_basis.json")
    else:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        print(f"\nIC 年化贴水率: {res['IC_annualized']:.2%}")
        print(f"IM 年化贴水率: {res['IM_annualized']:.2%}")
        print(f"source={res['source']}, timestamp={res['timestamp']}")
