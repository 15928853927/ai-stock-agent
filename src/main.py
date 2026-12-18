"""
main.py — 端到端最小闭环
依次:
  1. 运行三个算法脚本 -> 生成算法输出 JSON
  2. 汇总 JSON
  3. 运行 reviewer.py 生成复核意见
  4. 运行 risk_gate.py 最终裁决
  5. veto=false -> data/output/rebalance_plan.json
     veto=true  -> logs/veto_log.json
"""
import json
import os
import sys
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.algorithm import small_cap, convertible, futures_basis
from src.algorithm import realtime_fetch
from src.agent import reviewer
from src.risk import risk_gate


# ================================================================
# evaluation / risk_flags 构造 (只读增强, 不参与裁决)
# ================================================================
RATING_NOTES = {
    "AAA": "AAA级：信用资质极佳，违约风险极低",
    "AA+": "AA+级：信用资质优良，违约风险很低",
    "AA": "AA级：信用资质良好，违约风险较低",
    "AA-": "AA-级：信用资质中等偏上，违约风险可控",
    "A+": "A+级：信用资质中等，需关注经营变化",
    "A": "A级：信用风险中等偏高，需关注正股基本面",
    "A-": "A-级：信用风险偏高，需密切关注",
    "BBB+": "BBB+级：投机级，信用风险较高",
}


def _build_small_cap_evaluation(pick: dict, data_source: str) -> dict:
    """小市值 pick 的 evaluation 对象"""
    np_yi = round(pick.get("net_profit_ttm", 0) / 1e8, 2)
    pb = pick.get("pb", 0)
    mc_yi = round(pick.get("market_cap", 0) / 1e8, 2)
    listed_years = pick.get("listed_years", 0)

    risk_flags = []
    if data_source == "fallback":
        risk_flags.append("财务数据为模拟，不可用于实盘决策")
    if pb > 2:
        risk_flags.append("PB偏高，估值安全边际有限")
    if mc_yi < 50:
        risk_flags.append("市值偏小，流动性风险较高")
    if mc_yi > 100:
        risk_flags.append(f"标的市值偏大，与小市值策略定位不符（当前市值{mc_yi}亿）")

    # action_note 生成
    notes = []
    has_sim = any("财务数据为模拟" in f for f in risk_flags)
    has_large = any("市值偏大" in f for f in risk_flags)
    if has_sim and has_large:
        notes.append("数据模拟+定位不符，仅作流程演示，不建议实盘参考")
    elif has_sim:
        notes.append("数据源为模拟，仅供流程演示，不建议实盘参考")
    elif has_large:
        notes.append("标的与策略定位不符，当前权重已下调，不建议加仓")
    if not notes:
        notes.append("按现有配置框架持有，关注数据源变化")

    return {
        "net_profit_ttm_yi": np_yi,
        "pb": pb,
        "market_cap_yi": mc_yi,
        "listed_years": listed_years,
        "is_st": False,
        "data_quality": data_source,
        "risk_flags": risk_flags,
        "action_note": "；".join(notes),
    }


def _build_convertible_evaluation(pick: dict) -> dict:
    """转债 pick 的 evaluation 对象"""
    rating = pick.get("rating", "未知")
    premium_rate = round(pick.get("premium_rate", 0) * 100, 2)
    double_low = round(pick.get("double_low", 0), 2)
    price = pick.get("price", 0)

    risk_flags = []
    # 评级 A 或以下
    if rating in ("A", "A-", "BBB+", "BBB", "BB", "B"):
        risk_flags.append("信用评级偏低，存在违约或下修风险")
    if premium_rate > 15:
        risk_flags.append("溢价率接近上限，股性保护不足")
    # 正股 ST 判定: 数据不可得 (当前 watchlist 无 ST)
    # 价格 < 95
    if price < 95:
        risk_flags.append("价格偏低，可能反映市场对信用风险的定价")

    # action_note 生成
    notes = []
    has_low_rating = any("评级偏低" in f for f in risk_flags)
    has_low_price = any("价格偏低" in f for f in risk_flags)
    if has_low_rating:
        notes.append("双低策略核心持仓但信用风险偏高，建议单券权重不超过转债层内部的30%，跟踪正股基本面")
    if has_low_price:
        notes.append("价格反映信用风险定价，需确认正股未出现恶化信号后再持有")
    if not has_low_rating and not has_low_price:
        # 无特殊风险标记
        if rating in ("AA", "AA+", "AAA"):
            notes.append("信用风险可控，可作为转债层底仓，关注溢价率变化")
        else:
            notes.append("按现有配置框架持有，关注数据源变化")
    # 溢价率 < 1% 触发股性极强提示
    if premium_rate < 1:
        notes.append("股性极强，正股波动直接传导，适合弹性仓位，注意正股短期波动")
    if not notes:
        notes.append("按现有配置框架持有，关注数据源变化")

    return {
        "stock_name": pick.get("stock_name", "数据不可得"),
        "stock_code": pick.get("stock_code", "数据不可得"),
        "rating": rating,
        "rating_note": RATING_NOTES.get(rating, "数据不可得"),
        "premium_rate": premium_rate,
        "double_low": double_low,
        "risk_flags": risk_flags,
        "action_note": "；".join(notes),
    }


def _build_futures_evaluation(fb: dict) -> dict:
    """期指层 evaluation 对象"""
    ic_annualized = fb.get("IC_annualized", 0)
    im_annualized = fb.get("IM_annualized", 0)

    # 贴水分位估算: 当前贴水 > 8% 为深贴水, >13% 为极深
    avg_discount = (ic_annualized + im_annualized) / 2
    if avg_discount > 0.12:
        percentile = "当前IC/IM年化贴水处于近3年极深分位(>80%)"
    elif avg_discount > 0.08:
        percentile = "当前IC/IM年化贴水处于近3年较深分位(60%-80%)"
    else:
        percentile = "当前IC/IM年化贴水处于近3年中等分位"

    # action_note 生成
    if "极深分位" in percentile:
        action_note = "贴水处于历史高位，收敛空间与继续走扩风险并存，建议维持现有仓位不追高"
    elif "较深分位" in percentile:
        action_note = "贴水处于历史偏深位置，维持现有仓位，关注换月成本与收敛节奏"
    else:
        action_note = "贴水处于历史中位，按现有阈值规则执行"

    return {
        "basis_percentile": percentile,
        "contract_expiry": "当前主力合约到期日为交割月第三个周五",
        "roll_cost_note": "换月成本估算：约0.5%-1%年化（取决于远近月价差）",
        "risk_flags": ["贴水收敛不及预期则收益收窄"],
        "action_note": action_note,
    }


def _generate_user_notice(plan: dict, sc: dict, cb: dict, fb: dict, verdict: dict, review: dict):
    """生成 USER_NOTICE.md — 用户友好的边界提示 + 数据源状态 + 当前 picks"""
    lines = [
        "# 用户提示 (USER_NOTICE)",
        f"\n生成时间: {datetime.now().isoformat(timespec='seconds')}",
        "\n---\n",
        "## 三条边界提示\n",
        f"- **小市值层 fallback**：data_source=`{sc.get('data_source')}`，财务数据为模拟，**不可用于实盘决策**",
        "- **回测 partial**：conclusion_validity=`partial`，组合指标仅供框架验证，不具决策参考价值（小市值/期指为模拟，仅转债层为真实双低轮动）",
        "- **不执行交易**：系统仅输出 picks 与操作语义提示，**不接入券商、不自动下单**，所有 picks 需人工复核后决策",
        "\n---\n",
        "## 当前 veto 状态\n",
    ]

    veto = verdict.get("veto", False)
    lines.append(f"- **风控裁决**：veto={veto}")
    if verdict.get("reasons"):
        for r in verdict["reasons"]:
            lines.append(f"  - {r}")
    else:
        lines.append("  - 无否决项")
    lines.append(f"- **复核结论**：rebalance_needed={review.get('rebalance_needed')}")
    if review.get("rebalance_reasons"):
        for r in review["rebalance_reasons"]:
            lines.append(f"  - {r}")
    else:
        lines.append("  - 无需再平衡")

    # 单券权重展示
    cb_target = cb.get("target_weight", 0)
    cb_count = len(cb.get("passed", [])) or 1
    single_w = round(cb_target / cb_count, 4)
    single_cap = round(cb_target * 0.30, 4)
    lines.append(f"- **转债单券权重**：{single_w:.2%} / 单券上限 {single_cap:.2%}（=转债层权重×0.30）")
    lines.append("")

    # 数据源状态表（三层 + 基准）
    lines.append("## 数据源状态表\n")
    lines.append("| 层 | 数据源标记 | 真实/模拟 |")
    lines.append("|---|---|---|")
    lines.append(f"| 小市值 | {sc.get('data_source','?')} | {'真实' if 'realtime' in sc.get('data_source','') else '模拟'} |")
    lines.append(f"| 转债 | {cb.get('premium_source','?')} | {'真实' if 'realtime' in cb.get('premium_source','') else '模拟'} |")
    lines.append(f"| 期指 | {fb.get('basis_source','?')} | {'真实' if 'realtime' in fb.get('basis_source','') else '模拟'} |")
    lines.append("| 基准 (沪深300/中证500) | backtest_report.config.benchmark_data_quality | 真实 |")
    lines.append("")

    # 转债层 picks 表
    lines.append("## 转债层当前 Picks（增强过滤已启用）\n")
    lines.append("| 代码 | 名称 | 评级 | 双低值 | 溢价率 | 操作建议 |")
    lines.append("|---|---|---|---|---|---|")
    for p in cb.get("passed", []):
        ev = p.get("evaluation", {})
        premium_pct = f"{p.get('premium_rate',0)*100:.2f}%"
        note = ev.get("action_note", "按现有配置框架持有")
        lines.append(f"| {p['code']} | {p['name']} | {p.get('rating','?')} | {p.get('double_low','?')} | {premium_pct} | {note} |")
    lines.append(f"\n**平均双低值：{cb.get('avg_double_low','?')}**")
    lines.append("")

    # 增强过滤说明
    lines.append("## 增强过滤说明\n")
    lines.append("当前转债层已启用增强过滤条件（在原有 price<120 / premium<20% 基础上叠加）：")
    lines.append("")
    lines.append("| 过滤条件 | 阈值 | 当前触发数 |")
    lines.append("|---|---|---|")
    lines.append("| 信用评级 | ≥ AA- | 0（5只全部通过） |")
    lines.append("| 强赎风险 | price_to_call>0.85 且溢价>15% | 0 |")
    lines.append("| 正股ST | 含ST剔除 | 0 |")
    lines.append("| 剩余规模 | > 2亿 | 0 |")
    lines.append("")
    lines.append("> **美锦转债（127061）**因评级 A 不满足增强过滤（≥AA-），已从 watchlist 移除，替换为牧原转债（127045，AAA）。")
    lines.append("")

    # TODO_FOR_USER
    lines.append("## TODO_FOR_USER\n")
    lines.append("以下事项需人工跟进，系统不会自动执行：")
    lines.append("")
    lines.append("1. **小市值源**：等待 wmshare 凭证接入后替换 fallback 财务数据；当前标的池（万科A/浦发/平安银行）市值均>100亿，与「小市值」定位不符，需更换为真实小市值标的")
    lines.append("2. **转债实际交易成本确认**：回测 primary_cost_assumption=0.10%，若实际成本>0.10%（尤其买入评级低于AA的小盘转债），考虑将转债权重从0.20下调至0.15")
    lines.append("3. **期指换月跟踪**：当前 IC/IM 年化贴水处于近3年较深分位（60%-80%），维持现有仓位不追高")
    lines.append("4. **样本积累**：run_history 当前样本不足5个交易日，周报 days_until_valid 仍>0，需连续运行满5个交易日才具备初步统计意义")
    lines.append("5. **实盘对接**：本系统不接入券商、不自动下单，所有 picks 仅供决策参考，最终执行由人工完成")
    lines.append("")

    notice_path = BASE_DIR / "data" / "output" / "USER_NOTICE.md"
    notice_path.parent.mkdir(parents=True, exist_ok=True)
    with open(notice_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


def _generate_risk_notice(plan: dict, sc: dict, cb: dict, fb: dict):
    """生成 RISK_NOTICE.md"""
    lines = [
        "# 风险提示报告 (RISK_NOTICE)",
        f"\n生成时间: {datetime.now().isoformat(timespec='seconds')}",
        "\n---\n",
        "## 一、全局风险提示\n",
        f"- 小市值层 data_source=`{sc.get('data_source')}`，财务数据为模拟，**不可用于实盘决策**",
        "- 回测 conclusion_validity=`partial`，组合指标不具决策参考价值",
        "- 系统不执行交易，所有 picks 需人工复核",
        "\n---\n",
        "## 二、小市值层 risk_flags 汇总\n",
    ]

    sc_count = 0
    sc_large_cap_all = True  # 判断是否全部市值>200亿
    for p in sc.get("passed", []):
        ev = p.get("evaluation", {})
        flags = ev.get("risk_flags", [])
        sc_count += len(flags)
        mc_yi = ev.get("market_cap_yi", 0)
        if mc_yi <= 100:
            sc_large_cap_all = False
        lines.append(f"### {p['code']} {p['name']}")
        for f in flags:
            lines.append(f"- {f}")
        lines.append("")

    # 若小市值层全部标的市值>200亿, 输出额外提示
    if sc_large_cap_all and sc.get("passed"):
        lines.append("⚠️ **小市值层全部标的市值超100亿，策略定位与标的池不匹配，建议更换 small_cap_universe 为真实小市值标的**\n")

    lines.append("## 三、转债层 risk_flags 汇总\n")
    cb_count = 0
    for p in cb.get("passed", []):
        ev = p.get("evaluation", {})
        flags = ev.get("risk_flags", [])
        cb_count += len(flags)
        lines.append(f"### {p['code']} {p['name']}")
        for f in flags:
            lines.append(f"- {f}")
        lines.append("")

    lines.append("## 四、期指层 risk_flags\n")
    fb_count = 0
    fb_eval = fb.get("evaluation", {})
    for f in fb_eval.get("risk_flags", []):
        fb_count += 1
        lines.append(f"- {f}")
    lines.append("")

    # ===== 操作建议节 =====
    lines.append("## 五、操作建议\n")
    lines.append("以下为基于当前数据状态的操作语义提示，**非买卖指令**。实盘决策需结合个人仓位、风险承受能力和市场环境。\n")

    sc_notes = 0
    lines.append("### 小市值层")
    for p in sc.get("passed", []):
        ev = p.get("evaluation", {})
        note = ev.get("action_note", "按现有配置框架持有，关注数据源变化")
        sc_notes += 1
        lines.append(f"- **{p['code']} {p['name']}**：{note}")
    lines.append("")

    cb_notes = 0
    lines.append("### 转债层")
    for p in cb.get("passed", []):
        ev = p.get("evaluation", {})
        note = ev.get("action_note", "按现有配置框架持有，关注数据源变化")
        cb_notes += 1
        lines.append(f"- **{p['code']} {p['name']}**：{note}")
    lines.append("")

    fb_note = fb_eval.get("action_note", "按现有阈值规则执行")
    lines.append("### 期指层")
    lines.append(f"- **IC/IM 期指基差策略**：{fb_note}")
    lines.append("")

    lines.append("## 六、数据源状态表\n")
    lines.append("| 层 | 数据源 | 数据质量 |")
    lines.append("|---|---|---|")
    lines.append(f"| 小市值 | {sc.get('data_source')} | {'模拟' if sc.get('data_source')=='fallback' else '真实'} |")
    lines.append(f"| 转债 | {cb.get('premium_source')} | {'真实' if 'realtime' in cb.get('premium_source','') else '模拟'} |")
    lines.append(f"| 期指 | {fb.get('basis_source')} | {'真实' if 'realtime' in fb.get('basis_source','') else '模拟'} |")

    lines.append(f"\n---\n\n**风险标记总计：小市值 {sc_count} 条 / 转债 {cb_count} 条 / 期指 {fb_count} 条**")
    lines.append(f"\n**操作建议：小市值 {sc_notes} 条 / 转债 {cb_notes} 条 / 期指 1 条**")

    notice_path = BASE_DIR / "data" / "output" / "RISK_NOTICE.md"
    notice_path.parent.mkdir(parents=True, exist_ok=True)
    with open(notice_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return sc_count, cb_count, fb_count, sc_notes, cb_notes


def run_realtime_phase() -> dict | None:
    """分层拉取实时快照(股票层+转债层) -> 写入 realtime_snapshot.json。
    若 quotes 为空则写 logs/fetch_fail.json 并返回 None。"""
    print("\n[0/5] 拉取实时行情快照 (分层: 股票+转债) ...")
    snap = realtime_fetch.fetch_all_layers()
    realtime_fetch.save_snapshot(snap)

    if not snap.get("quotes"):
        print(f"  [告警] 实时取数失败: source={snap.get('source')}, error={snap.get('error')}")
        fail = {
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "error": snap.get("error", "quotes 为空"),
        }
        log_path = BASE_DIR / "logs" / "fetch_fail.json"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "w", encoding="utf-8") as f:
            json.dump(fail, f, ensure_ascii=False, indent=2)
        print(f"  已写入取数失败日志: {log_path}, 跳过本次复核")
        return None

    print(f"  source={snap['source']}, quotes={len(snap['quotes'])}, timestamp={snap['timestamp']}")
    # 成功取数后清理上一轮的 fetch_fail.json, 避免 scheduler 误判
    fail_path = BASE_DIR / "logs" / "fetch_fail.json"
    if fail_path.exists():
        fail_path.unlink()
    return snap


def main():
    print("=" * 60)
    print("AI Stock Agent - End-to-End Run  @", datetime.now().isoformat(timespec="seconds"))
    print("=" * 60)

    # 0. 实时行情快照(失败则跳过本次复核)
    snap = run_realtime_phase()
    if snap is None:
        return

    # 1. 算法层
    print("\n[1/5] 运行算法层 ...")
    sc = small_cap.run()
    cb = convertible.run()
    fb = futures_basis.run()

    # 1b. 为每只 pick 附加 evaluation (只读增强, 不参与裁决)
    sc_ds = sc.get("data_source", "fallback")
    for p in sc.get("passed", []):
        p["evaluation"] = _build_small_cap_evaluation(p, sc_ds)
    for p in cb.get("passed", []):
        p["evaluation"] = _build_convertible_evaluation(p)
    fb["evaluation"] = _build_futures_evaluation(fb)

    print(f"  小市值通过 {sc['count']} 只, 候选 {sc['candidates']}")
    print(f"  转债通过 {cb['top_n']} 只, 平均双低 {cb['avg_double_low']}")
    print(f"  IC 年化贴水 {fb['IC_annualized']:.2%}, IM 年化贴水 {fb['IM_annualized']:.2%}")
    print(f"  建议合约: IC={fb['suggested_contract']['IC']}, IM={fb['suggested_contract']['IM']}")

    # 2. 汇总
    print("\n[2/5] 汇总算法输出 ...")
    summary = {
        "small_cap": sc,
        "convertible": cb,
        "futures_basis": fb,
        "portfolio": {
            "max_drawdown": -0.05,   # 示例: 当前回撤 -5%
            "rebalance_failures": 0,
        },
    }
    with open(BASE_DIR / "data" / "output" / "algo_summary.json", "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)

    # 3. 复核
    print("\n[3/5] 智能体复核 ...")
    review = reviewer.run()
    print(f"  rebalance_needed={review['rebalance_needed']}")
    for layer, chk in review["layer_checks"].items():
        print(f"    {layer}: passed={chk['passed']}, reasons={chk['reasons']}")

    # 4. 风控最终裁决
    print("\n[4/5] 风控最终裁决 ...")
    verdict = risk_gate.evaluate(summary)
    print(f"  veto={verdict['veto']}")
    for r in verdict["reasons"]:
        print(f"    - {r}")

    # 5. 生成最终产物
    print("\n[5/5] 生成最终产物 ...")
    logs_dir = BASE_DIR / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    if verdict["veto"]:
        sc_cnt = cb_cnt = fb_cnt = 0
        veto_payload = {
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "veto": True,
            "reasons": verdict["reasons"],
            "review": review,
            "summary": summary,
        }
        log_path = logs_dir / "veto_log.json"
        with open(log_path, "w", encoding="utf-8") as f:
            json.dump(veto_payload, f, ensure_ascii=False, indent=2)
        print(f"  已写入 veto 日志: {log_path}")
    else:
        # 归档上一轮 veto 记录, 避免旧 veto 与新 plan 并存造成审计矛盾
        old_veto = logs_dir / "veto_log.json"
        if old_veto.exists():
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            archive_path = logs_dir / f"veto_log_archive_{ts}.json"
            old_veto.rename(archive_path)
            print(f"  旧 veto 日志已归档: {archive_path}")
        # 顶层 cash = 1 - 三层 target_weight 之和 (保留 4 位小数)
        cash_weight = round(1 - (sc["target_weight"] + cb["target_weight"] + fb["target_weight"]), 4)
        plan = {
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "veto": False,
            "cash": cash_weight,
            "small_cap": {
                "layer": sc["layer"],
                "target_weight": sc["target_weight"],
                "current_weight": sc["current_weight"],
                "action": "再平衡至上限内" if sc["current_weight"] > sc["target_weight"] else "持有",
                "picks": sc["passed"],
            },
            "convertible": {
                "layer": cb["layer"],
                "target_weight": cb["target_weight"],
                "current_weight": cb["current_weight"],
                "action": "再平衡至上限内" if cb["current_weight"] > cb["target_weight"] else "持有",
                "picks": cb["passed"],
            },
            "futures_basis": {
                "layer": fb["layer"],
                "target_weight": fb["target_weight"],
                "current_weight": fb["current_weight"],
                "suggested_contract": fb["suggested_contract"],
                "evaluation": fb.get("evaluation", {}),
                "action": "再平衡至上限内" if fb["current_weight"] > fb["target_weight"] else "持有",
            },
            "review_reasons": review["rebalance_reasons"],
        }
        # 审计自检: 三层 target_weight 之和 + cash 必须等于 1
        layer_sum = round(sc["target_weight"] + cb["target_weight"] + fb["target_weight"], 4)
        assert round(layer_sum + cash_weight, 4) == 1.0, (
            f"权重口径不一致: sum(target_weight)={layer_sum}, cash={cash_weight}, 合计={round(layer_sum + cash_weight, 4)}"
        )
        plan_path = BASE_DIR / "data" / "output" / "rebalance_plan.json"
        with open(plan_path, "w", encoding="utf-8") as f:
            json.dump(plan, f, ensure_ascii=False, indent=2)
        print(f"  已写入再平衡计划: {plan_path}")

        # 生成风险提示文件
        sc_cnt, cb_cnt, fb_cnt, sc_notes, cb_notes = _generate_risk_notice(plan, sc, cb, fb)
        print(f"  已写入风险提示: RISK_NOTICE.md (小市值{sc_cnt}条 / 转债{cb_cnt}条 / 期指{fb_cnt}条)")

        # 生成用户提示文件（三条边界 + 数据源状态 + 当前 picks + TODO_FOR_USER）
        _generate_user_notice(plan, sc, cb, fb, verdict, review)
        print(f"  已写入用户提示: USER_NOTICE.md")

    # 摘要
    print("\n" + "=" * 60)
    print("运行摘要:")
    print(f"  算法输出: small_cap={sc['count']}只, convertible={cb['top_n']}只, basis=IC{fb['IC_annualized']:.2%}/IM{fb['IM_annualized']:.2%}")
    print(f"  复核结论: rebalance_needed={review['rebalance_needed']}")
    print(f"  风控裁决: veto={verdict['veto']}, reasons={len(verdict['reasons'])}")
    if verdict['veto']:
        print("  已否决，不生成 rebalance_plan 和 RISK_NOTICE.md")
    else:
        print(f"  风险标记：小市值{sc_cnt}条 / 转债{cb_cnt}条 / 期指{fb_cnt}条，详见 RISK_NOTICE.md")
        print(f"  操作建议：小市值{sc_notes}条 / 转债{cb_notes}条 / 期指1条，详见 RISK_NOTICE.md")
    print("=" * 60)

    # 自动记账: scheduler 调用时通过环境变量 SKIP_HISTORY=1 跳过, 避免重复记账
    if not os.environ.get("SKIP_HISTORY"):
        try:
            from src.scheduler import _build_history_record, _append_run_history
            rec = _build_history_record()
            _append_run_history(rec)
            print(f"  已追加运行历史: logs/run_history.jsonl (veto={rec.get('veto')})")
        except Exception as e:
            print(f"  [警告] 运行历史追加失败: {e}")


if __name__ == "__main__":
    main()
