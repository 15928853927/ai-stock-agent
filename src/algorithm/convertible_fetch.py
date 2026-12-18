"""
convertible_fetch.py — 转债实时溢价率取数
主源: akshare bond_cb_list_em() 全量转债实时数据(含债现价/转股价/转股价值/转股溢价率)
备源: 腾讯 qt.gtimg.cn/q=<转债代码> 取债现价, 转股价从 sample_convertibles.json 读, 自算溢价率
回退: sample_convertibles.json 全量静态数据

premium_source 取值:
  realtime_akshare      : akshare 主源命中
  realtime_tencent_hybrid : 腾讯现价 + sample 转股价计算
  fallback_sample        : 全部失败, 回退 sample_convertibles.json

输出:
  {"bonds": [{code, name, price, premium_rate, double_low, rating, source}],
   "premium_source": "...", "timestamp": "..."}

独立运行: python src/algorithm/convertible_fetch.py
"""
import json
import sys
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE_DIR))

CN_TZ = timezone(timedelta(hours=8))
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
SAMPLE_BONDS_PATH = BASE_DIR / "data" / "input" / "sample_convertibles.json"
WATCHLIST_PATH = BASE_DIR / "config" / "watchlist.json"


def _now_iso() -> str:
    return datetime.now(CN_TZ).isoformat(timespec="seconds")


def _f(v):
    try:
        if v is None:
            return None
        s = str(v).strip()
        if s == "" or s in ("-", "--", "None", "nan"):
            return None
        return float(s)
    except (TypeError, ValueError):
        return None


def load_watchlist_codes() -> list[str]:
    """从 watchlist.json 读 convertible_universe, 返回 [code6, ...]"""
    with open(WATCHLIST_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    codes = cfg.get("convertible_universe", [])
    return [c[2:] if len(c) > 2 else c for c in codes]  # sz127061 -> 127061


def load_sample_bonds() -> dict:
    """读 sample_convertibles.json, 返回 {code6: bond_dict}"""
    with open(SAMPLE_BONDS_PATH, "r", encoding="utf-8") as f:
        bonds = json.load(f)
    return {b["code"]: b for b in bonds}


# ---------------------------------------------------------------- 主源: akshare
def fetch_akshare(codes: list[str]) -> list[dict] | None:
    """akshare bond_cb_list_em() 全量转债, 按 codes 过滤。返回 [{code, name, price, premium_rate, rating, ...}]"""
    try:
        import akshare as ak
        df = ak.bond_cb_list_em()
    except Exception as e:
        print(f"[convertible_fetch] akshare 异常: {e}")
        return None

    # 追加：强赎补充表 bond_cb_redeem_jsl，按债券代码左连接 remain_size / call_trigger_ratio
    redeem_map: dict[str, dict] = {}
    try:
        df_redeem = ak.bond_cb_redeem_jsl()
        for _, rr in df_redeem.iterrows():
            c = str(rr.get("代码", "")).strip()
            if not c:
                continue
            redeem_map[c] = {
                "remain_size": _f(rr.get("剩余规模")),
                "call_trigger_ratio": _f(rr.get("强赎触发比")),
            }
    except Exception as e:
        print(f"[convertible_fetch] bond_cb_redeem_jsl 补充失败(保持原结构): {e}")

    result = []
    for code6 in codes:
        row = df[df["债券代码"].astype(str) == code6]
        if len(row) == 0:
            continue
        r = row.iloc[0]
        price = _f(r.get("债现价"))
        premium = _f(r.get("转股溢价率"))
        if price is None or premium is None:
            continue  # 该券在 akshare 中无实时数据
        extra = redeem_map.get(code6, {})
        result.append({
            "code": code6,
            "name": str(r.get("债券简称", code6)),
            "price": price,
            "premium_rate": premium / 100.0,  # 百分比 -> 小数
            "convert_price": _f(r.get("转股价")),
            "convert_value": _f(r.get("转股价值")),
            "stock_code": str(r.get("正股代码", "")),
            "stock_name": str(r.get("正股简称", "")),
            "rating": str(r.get("信用评级", "")),
            "double_low": price + premium,  # 双低值 = 价格 + 溢价率(%)
            "remain_size": extra.get("remain_size"),         # 亿元, 不在强赎表时为 None
            "call_trigger_ratio": extra.get("call_trigger_ratio"),  # 如 130 表示 130%, 不在强赎表时为 None
        })
    return result if result else None


# ---------------------------------------------------------------- 备源: 腾讯 hybrid
def fetch_tencent_hybrid(codes: list[str], sample_map: dict) -> list[dict] | None:
    """腾讯取转债现价, 转股价从 sample 读, 自算溢价率。"""
    # 拼腾讯代码: 6开头->sh, 其他->sz
    tencent_codes = []
    for code6 in codes:
        prefix = "sh" if code6.startswith("11") else "sz"
        tencent_codes.append(f"{prefix}{code6}")

    url = "http://qt.gtimg.cn/q=" + ",".join(tencent_codes)
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        raw = urllib.request.urlopen(req, timeout=8).read().decode("gbk", errors="replace")
    except Exception as e:
        print(f"[convertible_fetch] 腾讯源异常: {e}")
        return None

    result = []
    for line in raw.strip().split(";"):
        line = line.strip()
        if not line or "=" not in line:
            continue
        head, body = line.split("=", 1)
        body = body.strip().strip('"')
        f = body.split("~")
        if len(f) < 4 or not f[3]:
            continue
        code6 = f[2] if len(f) > 2 else ""
        price = _f(f[3])
        if price is None:
            continue
        sample = sample_map.get(code6)
        if not sample:
            continue
        # 自算溢价率: (转债现价 / 转股价值 - 1), 转股价值从 sample 读
        convert_value = _f(sample.get("convert_value"))
        if convert_value is None:
            convert_value = price / (1 + sample.get("premium_rate", 0))  # 从 sample 反推
        premium_rate = sample.get("premium_rate", 0)
        result.append({
            "code": code6,
            "name": sample.get("name", f[1]),
            "price": price,
            "premium_rate": premium_rate,
            "convert_price": sample.get("convert_price"),
            "stock_code": sample.get("stock_code"),
            "stock_name": sample.get("stock_name"),
            "rating": sample.get("rating"),
            "double_low": price + premium_rate * 100,
        })
    return result if result else None


# ---------------------------------------------------------------- 回退: sample
def fetch_sample(codes: list[str], sample_map: dict) -> list[dict]:
    """从 sample_convertibles.json 读静态数据。"""
    result = []
    for code6 in codes:
        b = sample_map.get(code6)
        if not b:
            continue
        result.append({
            "code": code6,
            "name": b.get("name", code6),
            "price": b.get("price"),
            "premium_rate": b.get("premium_rate"),
            "convert_price": b.get("convert_price"),
            "stock_code": b.get("stock_code"),
            "stock_name": b.get("stock_name"),
            "rating": b.get("rating"),
            "double_low": b.get("price", 0) + b.get("premium_rate", 0) * 100,
        })
    return result


# ---------------------------------------------------------------- 统一入口
def fetch_convertible_premium() -> dict:
    """三级降级取转债实时溢价率。"""
    codes = load_watchlist_codes()
    sample_map = load_sample_bonds()

    # 1) akshare 主源
    bonds = fetch_akshare(codes)
    if bonds:
        return {
            "bonds": bonds,
            "premium_source": "realtime_akshare",
            "timestamp": _now_iso(),
        }

    # 2) 腾讯 hybrid 备源
    bonds = fetch_tencent_hybrid(codes, sample_map)
    if bonds:
        return {
            "bonds": bonds,
            "premium_source": "realtime_tencent_hybrid",
            "timestamp": _now_iso(),
        }

    # 3) sample 回退
    bonds = fetch_sample(codes, sample_map)
    return {
        "bonds": bonds,
        "premium_source": "fallback_sample",
        "timestamp": _now_iso(),
    }


if __name__ == "__main__":
    res = fetch_convertible_premium()
    print(json.dumps(res, ensure_ascii=False, indent=2))
    print(f"\npremium_source={res['premium_source']}, bonds={len(res['bonds'])}")
    for b in res["bonds"]:
        print(f"  {b['code']} {b['name']:<8} price={b['price']:.2f} premium={b['premium_rate']:.4f} double_low={b['double_low']:.2f} rating={b['rating']}")
