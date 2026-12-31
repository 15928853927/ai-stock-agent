"""
convertible.py — 可转债双低层筛选
优先调用 convertible_fetch 取实时溢价率(akshare主源/腾讯hybrid备源/sample回退);
失败时回退原有 snapshot_input 合并逻辑。
双低排序逻辑不变: double_low = price + premium_rate × 100。
增强过滤(在双低排序前): 评级≥AA- / 强赎风险 / 正股ST / 规模>2亿。
独立运行: python src/algorithm/convertible.py
"""
import json
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE_DIR))

from src.algorithm import snapshot_input
from src.algorithm import convertible_fetch


RATING_ORDER = {"AAA": 4, "AA+": 3, "AA": 2, "AA-": 1}
MIN_RATING = "AA-"
MIN_SIZE_YI = 2.0
MAX_CALL_RISK_RATIO = 0.85


def load_rules() -> dict:
    with open(BASE_DIR / "config" / "rules.json", "r", encoding="utf-8") as f:
        return json.load(f)


def rating_pass(rating: str) -> bool:
    return RATING_ORDER.get(rating.strip(), 0) >= RATING_ORDER[MIN_RATING]


def supplement_issue_size(bonds: list) -> None:
    """从 akshare 补充发行规模字段(就地修改 bonds)。失败则跳过(不影响主流程)。"""
    try:
        import akshare as ak
        df = ak.bond_cb_list_em()
        df["债券代码"] = df["债券代码"].astype(str).str.zfill(6)
        for b in bonds:
            code6 = b.get("code", "")
            row = df[df["债券代码"] == code6]
            if len(row) > 0:
                b["issue_size_yi"] = float(row.iloc[0].get("发行规模", 0) or 0)
            else:
                b["issue_size_yi"] = None  # 未命中 -> None, 跳过规模过滤, 不填 0.0 避免误拦截
                print(f"[convertible] 警告: 债券 {code6} 未命中发行规模数据, issue_size_yi=None(将跳过规模过滤)")
    except Exception as e:
        print(f"[convertible] 补充发行规模失败(跳过规模过滤): {e}")
        for b in bonds:
            b["issue_size_yi"] = None  # None=不可得, 跳过过滤


def filter_bonds(bonds: list, rules: dict) -> tuple:
    """返回 (passed, filtered_out, removal_stats)。
    filtered_out 含 code+reason 列表。
    removal_stats: {rating: N, call_risk: N, st: N, size: N}
    """
    rc = rules["convertible"]
    passed = []
    filtered_out = []
    removal_stats = {"rating": 0, "call_risk": 0, "st": 0, "size": 0}

    for b in bonds:
        reasons = []
        # 基础过滤
        if b.get("price", 999) >= rc["price_max"]:
            reasons.append(f"价格 {b.get('price')} >= 上限 {rc['price_max']}")
        if b.get("premium_rate", 1) is None:
            reasons.append("缺转股溢价率")
        elif b.get("premium_rate", 1) >= rc["premium_rate_max"]:
            reasons.append(f"溢价率 {b.get('premium_rate')} >= 上限 {rc['premium_rate_max']}")

        # 增强过滤: 评级
        rating = b.get("rating", "").strip()
        rating_ok = rating_pass(rating) if rating else True  # 无评级则跳过
        if not rating_ok:
            reasons.append(f"评级 {rating} < {MIN_RATING}")
            removal_stats["rating"] += 1

        # 增强过滤: 强赎风险 (股价/强赎触发价 = 转股价值/100/1.3)
        cv = b.get("convert_value")
        premium_pct = b.get("premium_rate", 0) * 100  # 小数->百分点
        call_risk = False
        if cv and cv > 0:
            price_to_call = (cv / 100.0) / 1.30
            if price_to_call > MAX_CALL_RISK_RATIO and premium_pct > 15:
                reasons.append(f"强赎风险 price_to_call={price_to_call:.3f}>0.85 且溢价={premium_pct:.1f}%>15%")
                removal_stats["call_risk"] += 1
                call_risk = True
        b["call_risk_flag"] = call_risk

        # 增强过滤: 正股 ST
        stock_name = str(b.get("stock_name", "")).upper()
        if "ST" in stock_name:
            reasons.append(f"正股ST: {b.get('stock_name')}")
            removal_stats["st"] += 1

        # 增强过滤: 规模 > 2亿
        size = b.get("issue_size_yi")
        if size is not None and size <= MIN_SIZE_YI:
            reasons.append(f"规模 {size:.2f}亿 <= {MIN_SIZE_YI}亿")
            removal_stats["size"] += 1

        if reasons:
            filtered_out.append({"code": b.get("code"), "name": b.get("name"), "reason": reasons})
            continue
        b["double_low"] = b.get("price", 0) + b.get("premium_rate", 0) * 100
        b["rating_filter"] = "passed"
        passed.append(b)
    passed.sort(key=lambda x: x["double_low"])
    return passed, filtered_out, removal_stats


def run(input_path: str = None, output_path: str = None) -> dict:
    rules = load_rules()
    if input_path is None:
        # 优先走 convertible_fetch 三级降级取实时溢价率
        try:
            fetch_res = convertible_fetch.fetch_convertible_premium()
            bonds = fetch_res["bonds"]
            premium_source = fetch_res["premium_source"]
            actual_source = f"convertible_fetch ({premium_source})"
            mixed_out = []
        except Exception as e:
            print(f"[convertible] convertible_fetch 异常, 回退 snapshot_input: {e}")
            # 回退原有逻辑
            quotes = snapshot_input.load_quotes_by_asset_type("convertible")
            stocks_mixed = [q for q in snapshot_input.load_snapshot_quotes() if q.get("asset_type") != "convertible"]
            bonds, premium_source = snapshot_input.merge_bond_with_premium(quotes)
            actual_source = str(snapshot_input.SNAPSHOT_PATH) + " (asset_type=convertible) + " + str(snapshot_input.SAMPLE_BONDS_PATH)
            mixed_out = [{"code": q.get("code"), "name": q.get("name"), "reason": ["非转债标的"]} for q in stocks_mixed]
    else:
        input_path = Path(input_path)
        with open(input_path, "r", encoding="utf-8") as f:
            bonds = json.load(f)
        actual_source = str(input_path)
        mixed_out = []
        premium_source = "sample"

    # 增强过滤前先补充发行规模
    supplement_issue_size(bonds)

    candidates, filtered_out, removal_stats = filter_bonds(bonds, rules)
    filtered_out = filtered_out + mixed_out
    top_n = rules["convertible"]["top_n"]
    passed = candidates[:top_n]

    avg_double_low = (
        round(sum(b["double_low"] for b in passed) / len(passed), 2)
        if passed
        else 0
    )
    target_weight = rules["convertible"]["layer_weight_cap"]
    try:
        from src import portfolio_tracker
        current_weight = portfolio_tracker.get_current_weights(rules).get("convertible", target_weight)
    except Exception:
        current_weight = target_weight

    result = {
        "layer": "convertible",
        "passed": [
            {
                "code": b["code"],
                "name": b["name"],
                "price": b["price"],
                "premium_rate": b["premium_rate"],
                "double_low": round(b["double_low"], 2),
                "rating": b.get("rating", ""),
                "stock_name": b.get("stock_name", ""),
                "remain_size": b.get("remain_size"),
                "call_trigger_ratio": b.get("call_trigger_ratio"),
                "convert_price": b.get("convert_price"),
                "convert_value": b.get("convert_value"),
                "stock_code": b.get("stock_code"),
                "evaluation": {
                    "rating_filter": b.get("rating_filter", "unknown"),
                    "call_risk_flag": b.get("call_risk_flag", False),
                },
            }
            for b in passed
        ],
        "top_n": len(passed),
        "avg_double_low": avg_double_low,
        "filtered_out": filtered_out,
        "premium_source": premium_source,
        "input_source": actual_source,
        "target_weight": target_weight,
        "current_weight": current_weight,
        "enhanced_filter_applied": True,
        "filter_removal_count": removal_stats,
    }

    if output_path is None:
        output_path = BASE_DIR / "data" / "output" / "convertible_result.json"
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    return result


if __name__ == "__main__":
    res = run()
    print(json.dumps(res, ensure_ascii=False, indent=2))
