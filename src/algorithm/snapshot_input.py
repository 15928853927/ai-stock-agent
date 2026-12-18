"""
snapshot_input.py — 算法层统一输入读取
按 asset_type 拆分快照, 并与财务/示例数据合并。
"""
import json
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]
SNAPSHOT_PATH = BASE_DIR / "data" / "output" / "realtime_snapshot.json"
FUNDAMENTALS_PATH = BASE_DIR / "config" / "fundamentals.json"
SAMPLE_BONDS_PATH = BASE_DIR / "data" / "input" / "sample_convertibles.json"


def load_snapshot_quotes() -> list[dict]:
    """返回实时快照中的 quotes; 无快照或为空时返回 []"""
    if not SNAPSHOT_PATH.exists():
        return []
    try:
        with open(SNAPSHOT_PATH, "r", encoding="utf-8") as f:
            snap = json.load(f)
        quotes = snap.get("quotes", [])
        return quotes if isinstance(quotes, list) else []
    except Exception:
        return []


def load_quotes_by_asset_type(asset_type: str) -> list[dict]:
    """从快照中筛选指定 asset_type 的 quotes"""
    return [q for q in load_snapshot_quotes() if q.get("asset_type") == asset_type]


def load_fundamentals() -> dict:
    """读取 config/fundamentals.json, 返回 {code: fundamentals} 映射"""
    if not FUNDAMENTALS_PATH.exists():
        return {}
    with open(FUNDAMENTALS_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    return {s["code"]: s for s in data.get("stocks", [])}


def load_bond_premium_map() -> dict:
    """从 sample_convertibles.json 读取转股溢价率, 返回 {code6: premium_rate}"""
    if not SAMPLE_BONDS_PATH.exists():
        return {}
    with open(SAMPLE_BONDS_PATH, "r", encoding="utf-8") as f:
        bonds = json.load(f)
    return {b["code"]: b.get("premium_rate") for b in bonds}


def merge_stock_with_fundamentals(quotes: list[dict]) -> tuple:
    """股票快照 + fundamentals 按 code 合并。
    返回 (merged_stocks, missing_codes)。missing_codes 为缺财务数据的 code 列表。"""
    fund = load_fundamentals()
    merged = []
    missing = []
    for q in quotes:
        code = q.get("code")
        # code 形如 sz000001, fundamentals 键同为 sz000001
        f = fund.get(code)
        if f is None:
            missing.append(code)
            continue
        merged.append({
            "code": code,
            "name": q.get("name", code),
            "last": q.get("last"),
            "net_profit_ttm": f.get("net_profit_ttm"),
            "pb": f.get("pb"),
            "listed_years": f.get("listed_years"),
            "market_cap": f.get("market_cap"),
        })
    return merged, missing


def merge_bond_with_premium(quotes: list[dict]) -> tuple:
    """转债快照 + sample 溢价率按 code6 合并。
    返回 (merged_bonds, premium_source)。"""
    prem = load_bond_premium_map()
    merged = []
    for q in quotes:
        code = q.get("code", "")
        code6 = code[2:] if len(code) >= 8 else code  # sh113050 -> 113050
        premium = prem.get(code6)
        merged.append({
            "code": code,
            "name": q.get("name", code),
            "price": q.get("last"),
            "premium_rate": premium,
        })
    # 若任一转债溢价率来自 sample, 则标 premium_source="sample"
    premium_source = "sample" if prem else "realtime"
    return merged, premium_source


def fetch_fundamentals_wmshare() -> tuple:
    """尝试用 wmshare 选股接口获取财务字段。
    返回 ({code: fundamentals}, data_source)。
    优先级: 匿名免费通道 -> 凭证通道 -> fundamentals.json 回退。"""
    # 1) 检测模块
    try:
        from wmshare import Client
    except ImportError:
        return load_fundamentals(), "fallback"

    import os
    has_credential = bool(os.environ.get("WMSHARE_API_KEY") or os.environ.get("WMSHARE_TOKEN"))

    # 2) 尝试 wmshare 选股接口 (匿名优先, 有凭证则用凭证)
    try:
        cli = Client.from_env()
        # 匿名/凭证通用: 条件选股 (净利润TTM>=1亿 && PB<=3)
        resp = cli.screener.query(
            where="$ID_NP_TTM > 100000000 && $ID_PB_TTM < 3",
            limit=50,
        )
        rows = resp.get("data", {}).get("rows")
        if rows is None or len(rows) == 0:
            # 匿名档财务指标不可用 (返回空), 回退
            print("[wmshare] 匿名/凭证选股返回空, 回退 fundamentals.json")
            return load_fundamentals(), "fallback"

        result = {}
        for _, row in rows.iterrows():
            code = str(row.get("symbol", ""))
            np_ttm = row.get("$ID_NP_TTM")
            pb = row.get("$ID_PB_TTM")
            # 数据有效性检查: 若关键指标为 0/None, 视为无效
            if not np_ttm or not pb or np_ttm == 0 or pb == 0:
                continue
            result[code] = {
                "code": code,
                "net_profit_ttm": float(np_ttm),
                "pb": float(pb),
                "listed_years": row.get("listed_years", 1),
                "market_cap": row.get("market_cap", 0),
            }
        if not result:
            print("[wmshare] 选股返回但财务字段无效(全为0), 回退 fundamentals.json")
            return load_fundamentals(), "fallback"

        source = "wmshare" if has_credential else "wmshare_free"
        return result, source
    except Exception as e:
        print(f"[wmshare] 调用异常: {e}, 回退 fundamentals.json")
        return load_fundamentals(), "fallback"
