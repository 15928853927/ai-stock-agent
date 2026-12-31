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

from src.algorithm import fundamentals_fetch, snapshot_input, universe_fetch
from src.factor import live as factor_live


def load_rules() -> dict:
    with open(BASE_DIR / "config" / "rules.json", "r", encoding="utf-8") as f:
        return json.load(f)


def filter_candidates(stocks: list, rules: dict) -> tuple:
    """返回 (passed, filtered_out)。filtered_out 含 code+reason 列表。"""
    rc = rules["small_cap"]
    liq = rc.get("liquidity_filter") or {}
    liq_enabled = bool(liq.get("enabled"))
    min_liq_days = int(liq.get("min_days", 15))
    min_avg_amount = float(liq.get("min_avg_amount", 0) or 0)
    min_avg_turnover = float(liq.get("min_avg_turnover", 0) or 0)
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
        if liq_enabled:
            liq_days = s.get("liquidity_days")
            avg_amount = s.get("avg_amount_20d")
            avg_turnover = s.get("avg_turnover_20d")
            if liq_days is None or avg_amount is None or int(liq_days) < min_liq_days:
                reasons.append("流动性数据不足")
            else:
                if min_avg_amount > 0 and float(avg_amount) < min_avg_amount:
                    reasons.append("20日日均成交额不足")
                if min_avg_turnover > 0 and (avg_turnover is None
                                             or float(avg_turnover) < min_avg_turnover):
                    reasons.append("20日日均换手率不足")
        if reasons:
            filtered_out.append({"code": s.get("code"), "name": s.get("name"), "reason": reasons})
        else:
            passed.append(s)
    passed.sort(key=lambda x: x.get("market_cap", 0))
    return passed, filtered_out


def merge_stocks(quotes: list[dict]) -> tuple:
    """合并财务字段, 优先级: wmshare(需凭证) -> 腾讯实时估值+本地上市年限 -> fundamentals.json 兜底。
    返回 (stocks, missing_codes, data_source)。"""
    fund_map, data_source = snapshot_input.fetch_fundamentals_wmshare()

    # wmshare 不可用时, 改用真实来源: 腾讯总市值/市净率/市盈率TTM + 本地通达信上市年限
    if data_source == "fallback":
        codes = [q.get("code") for q in quotes if q.get("code")]
        real_map, stats = fundamentals_fetch.fetch_fundamentals(codes)
        if real_map:
            fund_map = real_map
            data_source = "realtime_tencent"
            if stats["missing_count"]:
                print(f"[small_cap] 真实基本面覆盖 {stats['resolved']}/{stats['requested']}, "
                      f"缺失 {stats['missing_count']} 只")
        else:
            print("[small_cap] 腾讯基本面取数失败, 回退 fundamentals.json 模拟数据")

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
            "fund_source": data_source,
        })
    return stocks, missing, data_source


def run(input_path: str = None, output_path: str = None) -> dict:
    rules = load_rules()
    uni_meta = {}
    ref_trade_date = None
    if input_path is None:
        # 候选池 = 全市场 A 股 (本地通达信证券列表 + 腾讯批量快照), 不再使用示例标的池
        stocks, uni_meta = universe_fetch.build_universe()
        if stocks:
            ref_trade_date = uni_meta.get("ref_trade_date")
            data_source = "realtime_tencent"
            missing = []
            actual_source = (
                f"全市场A股{uni_meta.get('total', len(stocks))}只"
                f"(腾讯快照 qt.gtimg.cn, 参考交易日={uni_meta.get('ref_trade_date')}"
                f"{', 缓存' if uni_meta.get('from_cache') else ''}"
                + (f", 已排除{','.join(uni_meta.get('excluded_boards') or [])}"
                   if uni_meta.get("excluded_boards") else "")
                + ") + 通达信上市年限"
            )
        else:
            # 全市场构建失败时退回原示例池, 明确标注
            quotes = snapshot_input.load_quotes_by_asset_type("stock")
            stocks, missing, data_source = merge_stocks(quotes)
            actual_source = str(snapshot_input.SNAPSHOT_PATH) + " + " + (
                "realtime_tencent(腾讯总市值/市净率/市盈率TTM + 通达信上市年限)"
                if data_source == "realtime_tencent"
                else str(snapshot_input.FUNDAMENTALS_PATH) + "(模拟数据)")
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
    # 因子复合打分仅用于候选池内排序（不改硬性筛选条件）；数据不可用时自动回退市值排序
    factor_cfg = rules["small_cap"].get("factor_model") or {}
    if input_path is None:
        selection = factor_live.select_with_factor_model(
            candidates, factor_cfg, top_n, as_of=ref_trade_date)
        passed = selection["picked"]
        factor_model_meta = selection["meta"]
    else:
        passed = candidates[:top_n]
        factor_model_meta = {"enabled": False, "status": "disabled_input_path"}

    # 全市场候选池下 filtered_out 可达数千条, 输出按原因汇总 + 截断明细, 避免产物膨胀
    reason_summary = {}
    for item in filtered_out:
        for r in item.get("reason", []):
            reason_summary[r] = reason_summary.get(r, 0) + 1
    filtered_out_detail = filtered_out[:100]

    target_weight = rules["small_cap"]["layer_weight_cap"]
    try:
        from src import portfolio_tracker
        current_weight = portfolio_tracker.get_current_weights(rules).get("small_cap", target_weight)
    except Exception:
        current_weight = target_weight

    passed_out = []
    for s in passed:
        item = {
            "code": s["code"],
            "name": s["name"],
            "last": s.get("last"),
            "market_cap": s.get("market_cap"),
            "float_mv": s.get("float_mv"),
            "net_profit_ttm": s.get("net_profit_ttm"),
            "pb": s.get("pb"),
            "listed_years": s.get("listed_years"),
            "avg_amount_20d": s.get("avg_amount_20d"),
            "avg_turnover_20d": s.get("avg_turnover_20d"),
            "liquidity_days": s.get("liquidity_days"),
            "fund_source": s.get("fund_source"),
        }
        for k in ("factor_score", "selection_score", "size_score",
                  "factor_as_of", "factor_components"):
            if k in s:
                item[k] = s[k]
        passed_out.append(item)

    result = {
        "layer": "small_cap",
        "passed": passed_out,
        "candidates": len(candidates),
        "count": len(passed),
        "universe_size": len(stocks),
        "universe_ref_trade_date": ref_trade_date,
        "excluded_boards": sorted(uni_meta.get("excluded_boards") or []),
        "filtered_out": filtered_out_detail,
        "filtered_out_total": len(filtered_out),
        "filtered_summary": reason_summary,
        "input_source": actual_source,
        "data_source": data_source,
        "liquidity_filter": rules["small_cap"].get("liquidity_filter") or {"enabled": False},
        "target_weight": target_weight,
        "current_weight": current_weight,
        "factor_model": factor_model_meta,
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
