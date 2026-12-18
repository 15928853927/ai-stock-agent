"""
realtime_fetch.py — 统一实时行情取数入口
主源: 腾讯财经 HTTP API (http://qt.gtimg.cn/q=<code>, GBK, ~分割)
备源: ashareapi (pip install ashareapi, 免费端点无需 Key)

输出标准化快照:
{"source": "tencent|ashareapi|none", "timestamp": "ISO时间",
 "quotes": [{"code","name","last","pre_close","pct_chg","open","high","low"}]}

独立运行: python src/algorithm/realtime_fetch.py
"""
import json
import sys
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE_DIR))

MAX_BATCH = 50
CN_TZ = timezone(timedelta(hours=8))

SNAPSHOT_PATH = BASE_DIR / "data" / "output" / "realtime_snapshot.json"


def _now_iso() -> str:
    return datetime.now(CN_TZ).isoformat(timespec="seconds")


def _f(v):
    """安全转 float, 失败返回 None"""
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- 腾讯主源
def fetch_tencent(codes: list[str], asset_type: str = "stock") -> list[dict]:
    url = "http://qt.gtimg.cn/q=" + ",".join(codes)
    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        raw = resp.read().decode("gbk", errors="replace")

    quotes = []
    for line in raw.strip().split(";"):
        line = line.strip()
        if not line or "=" not in line:
            continue
        head, body = line.split("=", 1)
        body = body.strip().strip('"')
        f = body.split("~")
        # 实际接口索引(已实测): 1=名称, 2=代码, 3=现价, 4=昨收, 5=今开,
        # 31=涨跌额, 32=涨跌幅%, 33=最高, 34=最低
        if len(f) < 35 or not f[3] or _f(f[3]) is None:
            continue
        market = head.strip().split("_")[-1][:2]  # v_sh600519 -> sh
        quotes.append({
            "code": f"{market}{f[2]}",
            "name": f[1],
            "asset_type": asset_type,
            "last": _f(f[3]),
            "pre_close": _f(f[4]),
            "open": _f(f[5]),
            "high": _f(f[33]),
            "low": _f(f[34]),
            "pct_chg": _f(f[32]),
        })
    return quotes


# ---------------------------------------------------------------- ashareapi 备源
def fetch_ashareapi(codes: list[str]) -> list[dict]:
    try:
        from ashareapi import AShareAPI
    except ImportError:
        raise RuntimeError("ashareapi 未安装: pip install ashareapi")

    cli = AShareAPI()
    quotes = []
    for code in codes:
        try:
            df = cli.quote(code)
            if df is None or len(df) == 0:
                continue
            row = df.iloc[0]
            get = lambda k: _f(row[k]) if k in row.index else None
            quotes.append({
                "code": code,
                "name": str(row["name"]) if "name" in row.index else code,
                "last": get("last"),
                "pre_close": get("pre_close"),
                "open": get("open"),
                "high": get("high"),
                "low": get("low"),
                "pct_chg": get("pct_chg"),
            })
        except Exception:
            continue
    return quotes


# ---------------------------------------------------------------- 统一入口
def fetch_realtime(codes: list[str], asset_type: str = "stock") -> dict:
    """asset_type: stock | convertible | index"""
    if not codes:
        return {"source": "none", "timestamp": _now_iso(), "error": "codes 为空", "quotes": []}

    codes = list(dict.fromkeys(codes))[:MAX_BATCH]

    # 1) 腾讯主源
    try:
        quotes = fetch_tencent(codes, asset_type=asset_type)
        if quotes:
            return {"source": "tencent", "asset_type": asset_type, "timestamp": _now_iso(), "quotes": quotes}
        tencent_err = "腾讯源返回空"
    except Exception as e:
        tencent_err = f"腾讯源异常: {e}"

    # 2) ashareapi 备源
    try:
        quotes = fetch_ashareapi(codes)
        for q in quotes:
            q["asset_type"] = asset_type
        if quotes:
            return {"source": "ashareapi", "asset_type": asset_type, "timestamp": _now_iso(), "quotes": quotes}
        backup_err = "ashareapi 备源返回空"
    except Exception as e:
        backup_err = f"ashareapi 备源异常: {e}"

    return {
        "source": "none",
        "asset_type": asset_type,
        "timestamp": _now_iso(),
        "error": f"{tencent_err}; {backup_err}",
        "quotes": [],
    }


def save_snapshot(snapshot: dict, path: Path = SNAPSHOT_PATH) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, indent=2)
    return path


def load_watchlist() -> dict:
    """返回分层 watchlist: {small_cap_universe, convertible_universe, futures_universe}"""
    cfg = BASE_DIR / "config" / "watchlist.json"
    if not cfg.exists():
        return {
            "small_cap_universe": ["sz000001", "sz000002", "sh600000"],
            "convertible_universe": ["sh113050", "sz128136", "sh110053"],
            "futures_universe": ["IC", "IM"],
        }
    with open(cfg, "r", encoding="utf-8") as f:
        return json.load(f)


def fetch_all_layers() -> dict:
    """分层取数: 股票层 + 转债层, 合并到统一快照。期货层不走实时快照。"""
    wl = load_watchlist()
    stock_snap = fetch_realtime(wl.get("small_cap_universe", []), asset_type="stock")
    bond_snap = fetch_realtime(wl.get("convertible_universe", []), asset_type="convertible")

    merged = {
        "source": f"stock:{stock_snap.get('source')};bond:{bond_snap.get('source')}",
        "timestamp": _now_iso(),
        "quotes": stock_snap.get("quotes", []) + bond_snap.get("quotes", []),
    }
    return merged


if __name__ == "__main__":
    snap = fetch_all_layers()
    save_snapshot(snap)
    print(json.dumps(snap, ensure_ascii=False, indent=2))
    print(f"\nquotes 数量: {len(snap['quotes'])}, source={snap['source']}")
