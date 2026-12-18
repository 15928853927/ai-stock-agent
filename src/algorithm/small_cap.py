"""
small_cap.py — 小市值层筛选
输入 = 实时快照(asset_type=stock) 的股票部分 + config/fundamentals.json 的财务字段,
按 code 合并; 缺财务数据的 code 记入 filtered_out, reason="缺财务数据"。
独立运行: python src/algorithm/small_cap.py
"""
import json
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE_DIR))

from src.algorithm import snapshot_input


def load_rules() -> dict:
    with open(BASE_DIR / "config" / "rules.json", "r", encoding="utf-8") as f:
        return json.load(f)


def filter_candidates(stocks: list, rules: dict) -> tuple:
    """返回 (passed, filtered_out)。filtered_out 含 code+reason 列表。"""
    rc = rules["small_cap"]
    passed = []
    filtered_out = []
    for s in stocks:
        reasons = []
        if s.get("is_st") and rc["exclude_st"]:
            reasons.append("ST")
        if s.get("is_suspended") and rc["exclude_suspended"]:
            reasons.append("停牌")
        if s.get("listed_years", 0) < rc["min_listed_years"]:
            reasons.append("上市不足1年")
        if s.get("net_profit_ttm", 0) < rc["net_profit_ttm_min"]:
            reasons.append("净利润TTM<1亿")
        if s.get("pb", 999) > rc["pb_max"]:
            reasons.append("PB>3")
        if reasons:
            filtered_out.append({"code": s.get("code"), "name": s.get("name"), "reason": reasons})
        else:
            passed.append(s)
    passed.sort(key=lambda x: x.get("market_cap", 0))
    return passed, filtered_out


def merge_stocks(quotes: list[dict]) -> tuple:
    """用 wmshare(若有凭证) 或 fundamentals.json 获取财务字段, 与快照合并。
    返回 (stocks, missing_codes, data_source)。"""
    fund_map, data_source = snapshot_input.fetch_fundamentals_wmshare()
    stocks = []
    missing = []
    for q in quotes:
        code = q.get("code")
        f = fund_map.get(code)
        if f is None:
            missing.append(code)
            continue
        stocks.append({
            "code": code,
            "name": q.get("name", code),
            "last": q.get("last"),
            "net_profit_ttm": f.get("net_profit_ttm"),
            "pb": f.get("pb"),
            "listed_years": f.get("listed_years"),
            "market_cap": f.get("market_cap"),
        })
    return stocks, missing, data_source


def run(input_path: str = None, output_path: str = None) -> dict:
    rules = load_rules()
    if input_path is None:
        # 实时快照(股票部分) + wmshare/fundamentals 合并
        quotes = snapshot_input.load_quotes_by_asset_type("stock")
        stocks, missing, data_source = merge_stocks(quotes)
        actual_source = str(snapshot_input.SNAPSHOT_PATH) + " + " + (
            "wmshare.screener.query()" if data_source == "wmshare" else str(snapshot_input.FUNDAMENTALS_PATH)
        )
        # 缺财务数据的 code 记入 filtered_out
        missing_out = [{"code": c, "name": c, "reason": ["缺财务数据"]} for c in missing]
    else:
        input_path = Path(input_path)
        with open(input_path, "r", encoding="utf-8") as f:
            stocks = json.load(f)
        actual_source = str(input_path)
        missing_out = []
        data_source = "input_path"

    candidates, filtered_out = filter_candidates(stocks, rules)
    filtered_out = filtered_out + missing_out  # 合并缺财务数据记录
    top_n = rules["small_cap"]["top_n"]
    passed = candidates[:top_n]

    target_weight = rules["small_cap"]["layer_weight_cap"]
    current_weight = 0.12

    result = {
        "layer": "small_cap",
        "passed": [
            {
                "code": s["code"],
                "name": s["name"],
                "market_cap": s.get("market_cap"),
                "net_profit_ttm": s.get("net_profit_ttm"),
                "pb": s.get("pb"),
            }
            for s in passed
        ],
        "candidates": len(candidates),
        "count": len(passed),
        "filtered_out": filtered_out,
        "input_source": actual_source,
        "data_source": data_source,
        "target_weight": target_weight,
        "current_weight": current_weight,
    }

    if output_path is None:
        output_path = BASE_DIR / "data" / "output" / "small_cap_result.json"
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    return result


if __name__ == "__main__":
    res = run()
    print(json.dumps(res, ensure_ascii=False, indent=2))
