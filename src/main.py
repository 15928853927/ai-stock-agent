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
from src import notice_policy, consistency, portfolio_tracker, forward_ledger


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


def _load_rules() -> dict:
    """读取 config/rules.json; 失败返回空 dict (一致性检查仅用到 top_n, 可缺省)。"""
    try:
        with open(BASE_DIR / "config" / "rules.json", "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def _build_small_cap_evaluation(pick: dict, data_source: str, *, data_as_of: str | None = None,
                                backtest_quality: str = "unknown", overall_validity: str = "unknown",
                                forward_days: int = 0) -> dict:
    """小市值 pick 的 evaluation 对象 (附加数据口径/失效条件/结论分级, 只读增强)"""
    np_yi = round(pick.get("net_profit_ttm", 0) / 1e8, 2)
    pb = pick.get("pb", 0)
    mc_yi = round(pick.get("market_cap", 0) / 1e8, 2)
    listed_years = pick.get("listed_years", 0)
    data_as_of = data_as_of or datetime.now().strftime("%Y-%m-%d")
    data_real = data_source in notice_policy.REAL_SMALL_CAP_SOURCES

    risk_flags = []
    if data_source == "fallback":
        risk_flags.append("财务数据为模拟，不可用于实盘决策")
    if pb > 2:
        risk_flags.append("PB偏高，估值安全边际有限")
    if mc_yi < 50:
        risk_flags.append("市值偏小，流动性风险较高")
    if mc_yi > 100:
        risk_flags.append(f"标的市值偏大，与小市值策略定位不符（当前市值{mc_yi}亿）")

    if data_real:
        data_sources = [
            "腾讯行情快照 qt.gtimg.cn（总市值/PB/PE-TTM）",
            "通达信 symbols/daily（上市年限/停牌判定）",
        ]
        backtest_ok = backtest_quality in ("real", "real_rotation")
        data_gaps = [
            "上市年限为通达信数据窗口内可验证年限，非真实上市日（D06）",
            "实时选股未做财报二次校验；未接入公告新闻",
            ("历史回测基于滚动样本外验证（as-of 财务+复权行情），市值采用净利润/EPS 推导代理、ST 为季度快照，存在幸存者偏差（详见 backtest_report.json）"
             if backtest_ok else
             f"小市值层历史回测数据质量为 {backtest_quality or 'unknown'}，尚未通过回测验证"),
        ]
    else:
        data_sources = ["config/fundamentals.json（模拟财务）", "实时快照（现价/停牌）"]
        data_gaps = ["财务数据为模拟，不具备研究参考价值", "未接入历史财务报表与公告新闻"]

    invalidation = [
        f"总市值升破100亿（当前{mc_yi}亿，小市值定位失效）",
        "净利润TTM跌破1亿元",
        "PB > 3",
        "被实施ST/*ST 或连续停牌",
    ]

    grade, grade_reasons = notice_policy.grade_small_cap_pick(
        data_source, risk_flags, backtest_quality=backtest_quality,
        overall_validity=overall_validity, forward_days=forward_days,
    )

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
    elif grade == "research_watch":
        notes.append("存在严重风险标记，仅作观察，不构成研究参考")
    elif grade == "eligible":
        cap_by = "前瞻跟踪记录尚不足" if any("前瞻" in r for r in grade_reasons) else "尚未通过完整回测验证"
        notes.append(f"满足小市值硬门槛，属合格候选；{cap_by}，仅作研究参考")
    else:
        notes.append("数据真实、回测验证通过且前瞻记录充足，可按研究结论跟踪")

    return {
        "net_profit_ttm_yi": np_yi,
        "pb": pb,
        "market_cap_yi": mc_yi,
        "listed_years": listed_years,
        "is_st": "ST" in (pick.get("name") or "").upper(),
        "data_quality": data_source,
        "risk_flags": risk_flags,
        "action_note": "；".join(notes),
        "data_as_of": data_as_of,
        "data_sources": data_sources,
        "data_gaps": data_gaps,
        "invalidation": invalidation,
        "confidence": notice_policy.confidence_of(grade, data_real),
        "grade": grade,
        "grade_reasons": grade_reasons,
    }


def _build_convertible_evaluation(pick: dict, *, data_as_of: str | None = None,
                                  premium_source: str = "", backtest_quality: str = "unknown",
                                  overall_validity: str = "unknown", forward_days: int = 0) -> dict:
    """转债 pick 的 evaluation 对象 (附加数据口径/失效条件/结论分级, 只读增强)"""
    rating = pick.get("rating", "未知")
    premium_rate = round(pick.get("premium_rate", 0) * 100, 2)
    double_low = round(pick.get("double_low", 0), 2)
    price = pick.get("price", 0)
    data_as_of = data_as_of or datetime.now().strftime("%Y-%m-%d")
    data_real = str(premium_source or "").startswith("realtime")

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

    if data_real:
        data_sources = [
            f"akshare 实时转债指标（premium_source={premium_source}）",
            "实时行情（转债现价）",
        ]
        data_gaps = [
            "未接入公告核验：正股 ST/退市风险依赖数据源字段",
            "强赎风险为价格/溢价率近似判定，非公告原文",
            "转债层回测存在存活偏差（survival_bias=likely）",
        ]
    else:
        data_sources = ["data/input/sample_convertibles.json（示例溢价率）"]
        data_gaps = ["溢价率/评级为示例数据，不具备研究参考价值", "未接入公告核验"]

    invalidation = [
        "信用评级下调至 AA- 以下",
        "转股溢价率 > 20%",
        "价格 ≥ 120 元",
        "公告强赎或正股被实施 ST",
        "剩余规模 < 2 亿",
    ]

    grade, grade_reasons = notice_policy.grade_convertible_pick(
        premium_source, risk_flags, backtest_quality=backtest_quality,
        overall_validity=overall_validity, forward_days=forward_days,
    )

    # action_note 生成
    notes = []
    has_low_rating = any("评级偏低" in f for f in risk_flags)
    has_low_price = any("价格偏低" in f for f in risk_flags)
    if has_low_rating:
        notes.append("双低规则入选但信用风险偏高，单券权重不超过转债层内部30%，需跟踪正股基本面")
    if has_low_price:
        notes.append("价格反映信用风险定价，需确认正股未出现恶化信号后再持有")
    if not has_low_rating and not has_low_price:
        # 无特殊风险标记
        if rating in ("AA", "AA+", "AAA"):
            notes.append("信用评级较高，按双低规则纳入候选，关注溢价率变化")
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
        "data_as_of": data_as_of,
        "data_sources": data_sources,
        "data_gaps": data_gaps,
        "invalidation": invalidation,
        "confidence": notice_policy.confidence_of(grade, data_real),
        "grade": grade,
        "grade_reasons": grade_reasons,
    }


def _build_futures_evaluation(fb: dict, *, data_as_of: str | None = None,
                              backtest_quality: str = "unknown", overall_validity: str = "unknown",
                              forward_days: int = 0, percentile_info: dict | None = None) -> dict:
    """期指层 evaluation 对象 (附加数据口径/失效条件/结论分级, 只读增强)"""
    ic_annualized = fb.get("IC_annualized", 0)
    im_annualized = fb.get("IM_annualized", 0)
    data_as_of = data_as_of or datetime.now().strftime("%Y-%m-%d")
    basis_source = fb.get("basis_source", "")
    data_real = str(basis_source or "").startswith("realtime")

    # 贴水分位: 优先使用历史合约+现货计算的真实历史分位; 历史数据不可得时才退回阈值近似
    avg_discount = (ic_annualized + im_annualized) / 2
    hist_note = None
    if (isinstance(percentile_info, dict) and percentile_info.get("IC")
            and percentile_info.get("IM")):
        icp, imp = percentile_info["IC"], percentile_info["IM"]
        pct = (float(icp.get("percentile", 0)) + float(imp.get("percentile", 0))) / 2
        hist_note = (
            f"基差历史分位基于 {icp.get('history_start')}~{icp.get('history_end')} 共 "
            f"{icp.get('history_days')} 个交易日近月年化贴水样本（IC 分位 {icp.get('percentile',0):.0%}、"
            f"IM 分位 {imp.get('percentile',0):.0%}）"
        )
        med = float(icp.get("hist_median", 0) or 0)
        if pct >= 0.8:
            percentile = f"当前IC/IM年化贴水处于近3年历史极深分位（平均分位 {pct:.0%}，IC历史中位 {med:.1%}）"
        elif pct >= 0.6:
            percentile = f"当前IC/IM年化贴水处于近3年历史较深分位（平均分位 {pct:.0%}，IC历史中位 {med:.1%}）"
        else:
            percentile = f"当前IC/IM年化贴水处于近3年历史中等或偏低分位（平均分位 {pct:.0%}，IC历史中位 {med:.1%}）"
    elif avg_discount > 0.12:
        percentile = "当前IC/IM年化贴水处于历史偏深区间(阈值近似>12%, 历史样本不可得)"
    elif avg_discount > 0.08:
        percentile = "当前IC/IM年化贴水处于历史较深区间(阈值近似8%-12%, 历史样本不可得)"
    else:
        percentile = "当前IC/IM年化贴水处于历史中等区间(阈值近似<8%, 历史样本不可得)"

    # action_note 生成
    if "极深分位" in percentile or "偏深区间" in percentile:
        action_note = "贴水处于历史高位，收敛空间与继续走扩风险并存，建议维持现有仓位不追高"
    elif "较深分位" in percentile or "较深区间" in percentile:
        action_note = "贴水处于历史偏深位置，维持现有仓位，关注换月成本与收敛节奏"
    else:
        action_note = "贴水处于历史中位，按现有阈值规则执行"

    grade, grade_reasons = notice_policy.grade_futures(
        basis_source, backtest_quality=backtest_quality,
        overall_validity=overall_validity, forward_days=forward_days,
    )

    return {
        "basis_percentile": percentile,
        "contract_expiry": "当前主力合约到期日为交割月第三个周五",
        "roll_cost_note": "换月成本估算：约0.5%-1%年化（取决于远近月价差）",
        "risk_flags": ["贴水收敛不及预期则收益收窄"],
        "action_note": action_note,
        "data_as_of": data_as_of,
        "data_sources": [f"基差实时源（basis_source={basis_source or 'unknown'}）", "IC/IM 合约行情"],
        "data_gaps": (
            [
                "期指历史回测基于 IC/IM 合约日线与现货指数，按阈值规则月度选近/远月并到期移仓，收盘价近似成交",
                hist_note or "基差历史分位数据不可得",
            ]
            if backtest_quality in ("real", "real_rotation") else
            [
                f"期指层历史回测数据质量为 {backtest_quality or 'unknown'}，尚未通过回测验证",
                hist_note or "基差历史分位为近似估算",
            ]
        ),
        "invalidation": [
            "IC/IM 年化贴水收敛至 4% 以下（阈值规则切至近月）",
            "基差转为升水",
            "换月/展期成本高于预期",
        ],
        "confidence": notice_policy.confidence_of(grade, data_real),
        "grade": grade,
        "grade_reasons": grade_reasons,
    }


def _write_notice(name: str, text: str) -> Path:
    """把提示文件写入 data/output/<name>, 返回路径。"""
    p = BASE_DIR / "data" / "output" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def _backtest_notice_line(bt_meta: dict) -> str:
    """回测有效性提示行, 供 RISK_NOTICE / USER_NOTICE 共用。"""
    validity = bt_meta.get("conclusion_validity", "unknown")
    reason = bt_meta.get("validity_reason") or ""
    if validity == "full":
        return f"- **回测有效性**：conclusion_validity=`{validity}`，回测验证通过"
    tail = f"（{reason}）" if reason else "，组合指标仅供框架验证"
    return f"- **回测有效性**：conclusion_validity=`{validity}`{tail}，不具决策参考价值"


def _grade_label(conclusion: dict) -> str:
    """分级文案: eligible 时按实际受限原因动态说明(回测已通过 vs 尚未通过)。"""
    label = conclusion.get("label", "")
    if conclusion.get("level") != "eligible":
        return label
    reasons = conclusion.get("reasons") or []
    reasons_txt = " ".join(str(r) for r in reasons)
    if "前瞻" in reasons_txt and "回测" not in reasons_txt:
        return "合格候选（回测已通过，前瞻跟踪记录尚未达标，仅作研究参考）"
    if "回测" in reasons_txt and "前瞻" not in reasons_txt:
        return "合格候选（前瞻记录已达标，回测验证尚未通过，仅作研究参考）"
    return label


def _render_user_notice(plan: dict, sc: dict, cb: dict, fb: dict, verdict: dict, review: dict,
                        bt_meta: dict, forward_days: int, portfolio: dict | None = None,
                        forward_eval: dict | None = None) -> str:
    """渲染 USER_NOTICE.md 文本 (纯函数, 便于测试)"""
    conclusion = plan.get("conclusion") or {}
    sc_real = sc.get("data_source") in notice_policy.REAL_SMALL_CAP_SOURCES
    backtest_line = _backtest_notice_line(bt_meta)
    lines = [
        "# 用户提示 (USER_NOTICE)",
        f"\n生成时间: {datetime.now().isoformat(timespec='seconds')}",
        "",
        notice_policy.DISCLAIMER_MD,
        "\n---\n",
        "## 三条边界提示\n",
        (f"- **小市值层数据源**：data_source=`{sc.get('data_source')}`，"
         + ("财务数据为真实来源（腾讯市值/估值 + 通达信上市年限）"
            if sc_real else "财务数据为模拟，**不可用于实盘决策**")),
        backtest_line,
        "- **不执行交易**：系统仅输出 picks 与操作语义提示，**不接入券商、不自动下单**，所有 picks 需人工复核后决策",
        "\n---\n",
        "## 结论分级\n",
        f"- **当前分级**：`{conclusion.get('level', 'unknown')}` — {_grade_label(conclusion)}",
    ]
    for r in conclusion.get("reasons", [])[:8]:
        lines.append(f"  - {r}")
    lines.append(f"- **前瞻记录**：{forward_days} 个交易日 / 门槛 {notice_policy.MIN_FORWARD_DAYS} 个交易日")
    lines.append(f"- **下次复核**：{conclusion.get('next_review_date', '下一交易日')}（下一交易日 15:10 自动运行）")
    lines.append("\n---\n")
    lines.append("## 当前 veto 状态\n")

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
    if portfolio:
        lines.append(
            f"- **影子组合台账**：净值 {float(portfolio.get('nav', 1.0)):.4f} / "
            f"最大回撤 {float(portfolio.get('max_drawdown', 0.0)):.2%} / "
            f"连续取数失败 {int(portfolio.get('rebalance_failures', 0))} 次"
            f"（起始 {portfolio.get('base_date', '-')}，{int(portfolio.get('shadow_days', 0))} 个交易日）"
        )
    lines.append("")

    # 数据源状态表（三层 + 基准）
    premium_source = str(cb.get("premium_source", ""))
    basis_source = str(fb.get("basis_source", ""))
    bench = bt_meta.get("benchmark_data_quality") or {}
    if not bench:
        bench_txt = "未知"
    elif all(v == "real" for v in bench.values()):
        bench_txt = "真实"
    else:
        bench_txt = "部分真实"
    lines.append("## 数据源状态表\n")
    lines.append("| 层 | 数据源标记 | 真实/模拟 |")
    lines.append("|---|---|---|")
    lines.append(f"| 小市值 | {sc.get('data_source','?')} | {'真实' if sc_real else '模拟'} |")
    lines.append(f"| 转债 | {cb.get('premium_source','?')} | {'真实' if premium_source.startswith('realtime') else '模拟'} |")
    lines.append(f"| 期指 | {fb.get('basis_source','?')} | {'真实' if basis_source.startswith('realtime') else '模拟'} |")
    lines.append(f"| 基准 (沪深300/中证500) | backtest_report.config.benchmark_data_quality | {bench_txt} |")
    lines.append("")

    # 转债层 picks 表
    lines.append("## 转债层当前 Picks（增强过滤已启用）\n")
    lines.append("| 代码 | 名称 | 评级 | 双低值 | 溢价率 | 分级 | 操作建议 |")
    lines.append("|---|---|---|---|---|---|---|")
    for p in cb.get("passed", []):
        ev = p.get("evaluation", {})
        premium_pct = f"{p.get('premium_rate',0)*100:.2f}%"
        note = ev.get("action_note", "按现有配置框架持有")
        lines.append(
            f"| {p['code']} | {p['name']} | {p.get('rating','?')} | {p.get('double_low','?')} | "
            f"{premium_pct} | {ev.get('grade','unknown')} | {note} |"
        )
    lines.append(f"\n**平均双低值：{cb.get('avg_double_low','?')}**")
    lines.append("")

    # 增强过滤说明 (阈值固定, 触发数取自算法层实际统计, 不再硬编码)
    removal = cb.get("filter_removal_count") or {}
    lines.append("## 增强过滤说明\n")
    lines.append("当前转债层已启用增强过滤条件（在原有 price<120 / premium<20% 基础上叠加）：")
    lines.append("")
    lines.append("| 过滤条件 | 阈值 | 当前触发数 |")
    lines.append("|---|---|---|")
    lines.append(f"| 信用评级 | ≥ AA- | {removal.get('rating', 0)} |")
    lines.append(f"| 强赎风险 | price_to_call>0.85 且溢价>15% | {removal.get('call_risk', 0)} |")
    lines.append(f"| 正股ST | 含ST剔除 | {removal.get('st', 0)} |")
    lines.append(f"| 剩余规模 | > 2亿 | {removal.get('size', 0)} |")
    lines.append("")
    removed_total = sum(int(v or 0) for v in removal.values()) if removal else 0
    if removed_total:
        lines.append(f"本轮增强过滤共剔除 {removed_total} 只标的（明细见 `convertible_result.json.filtered_out`）。")
    else:
        lines.append("本轮增强过滤未剔除标的（候选池全部满足增强条件）。")
    lines.append("")

    # 前瞻预测账本摘要(真实运行记录 + 事后真实行情结算)
    if forward_eval:
        lines.extend(forward_ledger.ledger_summary_text(forward_eval))

    # TODO_FOR_USER (全部按当前产物动态生成, 不再写死历史示例或旧标的)
    lines.append("## TODO_FOR_USER\n")
    lines.append("以下事项需人工跟进，系统不会自动执行：")
    lines.append("")
    todo = []
    if sc_real:
        todo.append(
            f"**小市值源**：已切换真实源（data_source=`{sc.get('data_source')}`，候选池 "
            f"{sc.get('universe_size', '?')} 只，参考交易日={sc.get('universe_ref_trade_date') or '未知'}）；"
            "如需补全历史财务/真实上市日或调整筛选条件（如流动性门槛），需另行确认后才会修改"
        )
    else:
        todo.append("**小市值源**：当前为 fallback 模拟数据，等待真实源修复/凭证接入后替换")
    todo.append(
        "**转债实际交易成本确认**：回测 primary_cost_assumption=0.10%，若实际成本>0.10%"
        "（尤其买入评级低于AA的小盘转债），考虑将转债权重从0.20下调至0.15"
    )
    fb_ev = fb.get("evaluation", {})
    todo.append(
        f"**期指换月跟踪**：{fb_ev.get('basis_percentile', '基差处于常规区间')}，维持现有仓位不追高"
    )
    if forward_days < 5:
        todo.append(f"**样本积累**：run_history 当前 {forward_days} 条有效交易日记录，需至少 5 个交易日才具初步统计意义")
    else:
        todo.append(
            f"**前瞻验证**：已积累 {forward_days} 个交易日记录，距前瞻验证门槛"
            f"（{notice_policy.MIN_FORWARD_DAYS} 个交易日）还差 "
            f"{max(0, notice_policy.MIN_FORWARD_DAYS - forward_days)} 个交易日；"
            "在此之前结论最高只能列为 eligible"
        )
    todo.append("**实盘对接**：本系统不接入券商、不自动下单，所有 picks 仅供研究参考，最终执行由人工完成")
    for i, item in enumerate(todo, 1):
        lines.append(f"{i}. {item}")
    lines.append("")
    lines.append("---\n")
    lines.append(notice_policy.DISCLAIMER_MD)
    return "\n".join(lines)


def _target_tag(name: str | None, code: str | None) -> str:
    """统一提示行前缀: [标的名称(标的代码)]。"""
    return f"[{name or '未知标的'}({code or '未知代码'})]"


def _append_pick_meta(lines: list, ev: dict, name: str | None = None,
                      code: str | None = None) -> None:
    """操作建议下方附加: 数据截止/来源/置信度/数据缺口/失效条件（每行带标的标识）。"""
    tag = _target_tag(name, code)
    src = "；".join(ev.get("data_sources", []) or []) or "未知"
    lines.append(
        f"  - {tag} 数据截至：{ev.get('data_as_of', '未知')} ｜ 来源：{src} ｜ 置信度：{ev.get('confidence', '未知')}"
    )
    if ev.get("data_gaps"):
        lines.append(f"  - {tag} 数据缺口：{'；'.join(ev['data_gaps'])}")
    if ev.get("invalidation"):
        lines.append(f"  - {tag} 失效条件：{'；'.join(ev['invalidation'])}")


def _render_risk_notice(plan: dict, sc: dict, cb: dict, fb: dict, bt_meta: dict,
                        forward_days: int) -> tuple[str, dict]:
    """渲染 RISK_NOTICE.md 文本 (纯函数, 便于测试)。返回 (text, counts)"""
    conclusion = plan.get("conclusion") or {}
    sc_real = sc.get("data_source") in notice_policy.REAL_SMALL_CAP_SOURCES

    lines = [
        "# 风险提示报告 (RISK_NOTICE)",
        f"\n生成时间: {datetime.now().isoformat(timespec='seconds')}",
        "",
        notice_policy.DISCLAIMER_MD,
        "\n---\n",
        "## 使用导航\n",
        "- 第一至四节：全局风险提示、各层风险标记（按 [标的名称(标的代码)] 前缀检索）；第五节：逐标的研究提示；第六节：数据源状态表；",
        "- 第七节：操作指引与执行步骤；第八节：应用场景与使用示例；第九节：常见问题与处理方案（FAQ）；第十节：注意事项与合规边界。",
        "- 本报告不构成买卖指令，系统不自动下单；请按第七节流程人工复核并留痕。",
        "\n---\n",
        "## 一、全局风险提示\n",
        (f"- 小市值层 data_source=`{sc.get('data_source')}`，"
         + ("财务数据为真实来源（腾讯市值/估值 + 通达信上市年限）" if sc_real else "财务数据为模拟，**不可用于实盘决策**")),
        _backtest_notice_line(bt_meta),
        (f"- **结论分级**：`{conclusion.get('level', 'unknown')}` — {conclusion.get('label', '')}"
         f"（前瞻记录 {forward_days} 个交易日 / 门槛 {notice_policy.MIN_FORWARD_DAYS}）"),
        "- 系统不执行交易，所有 picks 需人工复核；本报告不构成投资建议",
        "\n---\n",
        "## 二、小市值层 risk_flags 汇总\n",
    ]

    sc_count = 0
    sc_large_cap_all = True  # 判断是否全部市值>100亿
    for p in sc.get("passed", []):
        ev = p.get("evaluation", {})
        flags = ev.get("risk_flags", [])
        sc_count += len(flags)
        mc_yi = ev.get("market_cap_yi", 0)
        if mc_yi <= 100:
            sc_large_cap_all = False
        tag = _target_tag(p.get("name"), p.get("code"))
        lines.append(f"### {tag}")
        for f in flags:
            lines.append(f"- {tag} {f}")
        if not flags:
            lines.append(f"- {tag} 无额外风险标记")
        lines.append("")
    if not sc.get("passed"):
        lines.append("- 本轮无标的通过小市值层硬门槛\n")

    # 若小市值层全部标的市值>100亿, 输出额外提示
    if sc_large_cap_all and sc.get("passed"):
        lines.append("⚠️ **小市值层全部标的市值超100亿，策略定位与标的池不匹配，请核对候选池配置（small_cap.exclude_boards / universe_fetch）**\n")

    lines.append("## 三、转债层 risk_flags 汇总\n")
    cb_count = 0
    for p in cb.get("passed", []):
        ev = p.get("evaluation", {})
        flags = ev.get("risk_flags", [])
        cb_count += len(flags)
        tag = _target_tag(p.get("name"), p.get("code"))
        lines.append(f"### {tag}")
        for f in flags:
            lines.append(f"- {tag} {f}")
        if not flags:
            lines.append(f"- {tag} 无额外风险标记")
        lines.append("")
    if not cb.get("passed"):
        lines.append("- 本轮无标的通过转债层硬门槛\n")

    lines.append("## 四、期指层 risk_flags\n")
    fb_count = 0
    fb_eval = fb.get("evaluation", {})
    fb_tag = _target_tag("IC/IM期指基差策略", "IC/IM")
    for f in fb_eval.get("risk_flags", []) or ["无额外风险标记"]:
        fb_count += 1
        lines.append(f"- {fb_tag} {f}")
    lines.append("")

    # ===== 操作建议节 =====
    lines.append("## 五、操作建议\n")
    lines.append("以下为基于当前数据状态的研究提示，**非买卖指令**。实盘决策需结合个人仓位、风险承受能力和市场环境。\n")

    sc_notes = 0
    lines.append("### 小市值层")
    if not sc.get("passed"):
        lines.append("- 本轮无标的满足小市值层硬门槛，不输出建议")
    for p in sc.get("passed", []):
        ev = p.get("evaluation", {})
        note = ev.get("action_note", "按现有配置框架持有，关注数据源变化")
        sc_notes += 1
        tag = _target_tag(p.get("name"), p.get("code"))
        lines.append(f"- {tag} [分级 `{ev.get('grade', 'unknown')}`]：{note}")
        _append_pick_meta(lines, ev, p.get("name"), p.get("code"))
    lines.append("")

    cb_notes = 0
    lines.append("### 转债层")
    if not cb.get("passed"):
        lines.append("- 本轮无标的满足转债层硬门槛，不输出建议")
    for p in cb.get("passed", []):
        ev = p.get("evaluation", {})
        note = ev.get("action_note", "按现有配置框架持有，关注数据源变化")
        cb_notes += 1
        tag = _target_tag(p.get("name"), p.get("code"))
        lines.append(f"- {tag} [分级 `{ev.get('grade', 'unknown')}`]：{note}")
        _append_pick_meta(lines, ev, p.get("name"), p.get("code"))
    lines.append("")

    fb_note = fb_eval.get("action_note", "按现有阈值规则执行")
    lines.append("### 期指层")
    lines.append(f"- {fb_tag} [分级 `{fb_eval.get('grade', 'unknown')}`]：{fb_note}")
    _append_pick_meta(lines, fb_eval, "IC/IM期指基差策略", "IC/IM")
    lines.append("")

    lines.append("## 六、数据源状态表\n")
    lines.append("| 层 | 数据源 | 数据质量 |")
    lines.append("|---|---|---|")
    lines.append(f"| 小市值 | {sc.get('data_source')} | {'模拟' if sc.get('data_source') == 'fallback' else '真实'} |")
    lines.append(f"| 转债 | {cb.get('premium_source')} | {'真实' if str(cb.get('premium_source', '')).startswith('realtime') else '模拟'} |")
    lines.append(f"| 期指 | {fb.get('basis_source')} | {'真实' if str(fb.get('basis_source', '')).startswith('realtime') else '模拟'} |")

    lines.append(f"\n---\n\n**风险标记总计：小市值 {sc_count} 条 / 转债 {cb_count} 条 / 期指 {fb_count} 条**")
    lines.append(f"\n**操作建议：小市值 {sc_notes} 条 / 转债 {cb_notes} 条 / 期指 1 条**")
    lines.append("\n---\n")
    from src.risk_notice_guide import render_risk_usage_sections
    lines.extend(render_risk_usage_sections(plan, sc, cb, fb, bt_meta, forward_days))
    lines.append("\n---\n")
    lines.append(notice_policy.DISCLAIMER_MD)

    counts = {
        "sc_flags": sc_count,
        "cb_flags": cb_count,
        "fb_flags": fb_count,
        "sc_notes": sc_notes,
        "cb_notes": cb_notes,
    }
    return "\n".join(lines), counts


def _generate_risk_notice(plan: dict, sc: dict, cb: dict, fb: dict, bt_meta: dict,
                          forward_days: int) -> dict:
    """生成 RISK_NOTICE.md 并返回计数。"""
    text, counts = _render_risk_notice(plan, sc, cb, fb, bt_meta, forward_days)
    _write_notice("RISK_NOTICE.md", text)
    counts["text"] = text
    return counts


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
    #     分级依据: 回测元信息(backtest_report.json) + 前瞻运行天数(run_history.jsonl)
    bt_meta = notice_policy.load_backtest_meta()
    forward_days = notice_policy.count_forward_days()
    overall_validity = bt_meta.get("conclusion_validity", "unknown")
    layer_quality = bt_meta.get("layer_data_quality") or {}
    today_str = datetime.now().strftime("%Y-%m-%d")

    sc_ds = sc.get("data_source", "fallback")
    sc_as_of = sc.get("universe_ref_trade_date") or today_str
    for p in sc.get("passed", []):
        p["evaluation"] = _build_small_cap_evaluation(
            p, sc_ds, data_as_of=sc_as_of,
            backtest_quality=layer_quality.get("small_cap", "unknown"),
            overall_validity=overall_validity, forward_days=forward_days,
        )
    for p in cb.get("passed", []):
        p["evaluation"] = _build_convertible_evaluation(
            p, data_as_of=today_str, premium_source=cb.get("premium_source", ""),
            backtest_quality=layer_quality.get("convertible", "unknown"),
            overall_validity=overall_validity, forward_days=forward_days,
        )
    # 期指基差历史分位: 由本地 IC/IM 合约历史 + 现货指数计算真实历史分位(失败则退回阈值近似)
    pct_info = None
    try:
        from src.backtest import futures_hist
        pct_info = futures_hist.current_percentile(fb.get("IC_annualized"), fb.get("IM_annualized"))
    except Exception as e:
        print(f"  [提示] 期指基差历史分位计算不可用: {type(e).__name__}: {e}")
    fb["evaluation"] = _build_futures_evaluation(
        fb, data_as_of=today_str,
        backtest_quality=layer_quality.get("futures", "unknown"),
        overall_validity=overall_validity, forward_days=forward_days,
        percentile_info=pct_info,
    )

    # 影子组合台账: 更新真实回撤/当前权重/连续失败次数(替代写死的示例值)
    rules = _load_rules()
    pt = {"nav": 1.0, "max_drawdown": 0.0, "rebalance_failures": 0,
          "current_weights": {}, "shadow_days": 0, "base_date": sc_as_of}
    try:
        pt = portfolio_tracker.update_shadow_portfolio(sc, cb, fb, rules, trade_date=sc_as_of)
        cw = pt.get("current_weights") or {}
        for key, obj in (("small_cap", sc), ("convertible", cb), ("futures", fb)):
            if cw.get(key) is not None:
                obj["current_weight"] = cw[key]
        # 同步回算法产物文件, 保证 reviewer / 审计读取到的 current_weight 与台账一致
        for fname, obj in (("small_cap_result.json", sc), ("convertible_result.json", cb),
                           ("futures_basis_result.json", fb)):
            with open(BASE_DIR / "data" / "output" / fname, "w", encoding="utf-8") as f:
                json.dump(obj, f, ensure_ascii=False, indent=2)
        print(f"  影子组合: 净值 {pt.get('nav', 1.0):.4f} / 最大回撤 {pt.get('max_drawdown', 0.0):.2%} "
              f"/ 连续失败 {pt.get('rebalance_failures', 0)} 次（{pt.get('shadow_days', 0)} 个交易日）")
    except Exception as e:
        print(f"  [警告] 影子组合台账更新失败(使用保守默认值): {type(e).__name__}: {e}")

    # 报告级结论分级: 汇总三层 picks 的 grade, 受整体回测/前瞻门槛约束
    conclusion = notice_policy.build_conclusion(
        {
            "small_cap": [
                {"code": p["code"], "name": p.get("name"), "grade": p["evaluation"]["grade"],
                 "grade_reasons": p["evaluation"].get("grade_reasons", [])}
                for p in sc.get("passed", [])
            ],
            "convertible": [
                {"code": p["code"], "name": p.get("name"), "grade": p["evaluation"]["grade"],
                 "grade_reasons": p["evaluation"].get("grade_reasons", [])}
                for p in cb.get("passed", [])
            ],
            "futures_basis": [
                {"code": "IC/IM", "name": "期指基差策略", "grade": fb["evaluation"]["grade"],
                 "grade_reasons": fb["evaluation"].get("grade_reasons", [])}
            ],
        },
        overall_validity=overall_validity,
        forward_days=forward_days,
    )

    print(f"  小市值通过 {sc['count']} 只, 候选 {sc['candidates']}")
    print(f"  转债通过 {cb['top_n']} 只, 平均双低 {cb['avg_double_low']}")
    print(f"  IC 年化贴水 {fb['IC_annualized']:.2%}, IM 年化贴水 {fb['IM_annualized']:.2%}")
    print(f"  建议合约: IC={fb['suggested_contract']['IC']}, IM={fb['suggested_contract']['IM']}")
    print(f"  结论分级: {conclusion['level']}（前瞻记录 {forward_days}/{notice_policy.MIN_FORWARD_DAYS} 交易日）")

    # 2. 汇总
    print("\n[2/5] 汇总算法输出 ...")
    summary = {
        "small_cap": sc,
        "convertible": cb,
        "futures_basis": fb,
        "portfolio": {
            # 来自影子组合台账(前向跟踪真实净值回撤, 不再使用写死的示例值)
            "max_drawdown": float(pt.get("max_drawdown", 0.0)),
            "rebalance_failures": int(pt.get("rebalance_failures", 0)),
            "shadow_nav": float(pt.get("nav", 1.0)),
            "shadow_days": int(pt.get("shadow_days", 0)),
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

    # 前瞻预测账本: 追加当日真实决策快照(同日去重/禁止回填), 并结算已到期样本
    fe = None
    try:
        rec_res = forward_ledger.record_daily_decisions(
            sc, cb, fb, trade_date=today_str, veto=bool(verdict["veto"]),
            conclusion_level=conclusion.get("level"),
        )
        fe = forward_ledger.settle_and_evaluate()
        fl = fe.get("ledger") or {}
        print(f"  前瞻账本: {'已追加 ' + today_str if rec_res.get('appended') else '跳过(' + str(rec_res.get('reason')) + ')'}"
              f"；累计 {fl.get('entries', 0)} 个运行日")
    except Exception as e:
        print(f"  [警告] 前瞻预测账本更新失败: {type(e).__name__}: {e}")

    # 5. 生成最终产物
    print("\n[5/5] 生成最终产物 ...")
    logs_dir = BASE_DIR / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    counts = {"sc_flags": 0, "cb_flags": 0, "fb_flags": 0, "sc_notes": 0, "cb_notes": 0}
    if verdict["veto"]:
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
            # 结论分级 + 免责声明 (P0): 供前端/审计读取, 不参与 veto 裁决
            "conclusion": conclusion,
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
        generated = _generate_risk_notice(plan, sc, cb, fb, bt_meta, forward_days)
        risk_text = generated.pop("text", "")
        counts = generated
        print(f"  已写入风险提示: RISK_NOTICE.md (小市值{counts['sc_flags']}条 / 转债{counts['cb_flags']}条 / 期指{counts['fb_flags']}条)")

        # 生成用户提示文件（三条边界 + 结论分级 + 数据源状态 + 当前 picks + 动态 TODO）
        user_text = _render_user_notice(plan, sc, cb, fb, verdict, review, bt_meta, forward_days,
                                        portfolio=pt, forward_eval=fe)
        _write_notice("USER_NOTICE.md", user_text)
        print("  已写入用户提示: USER_NOTICE.md")

        # 一致性自检: 检查产物间口径矛盾, 告警并写 logs/consistency_check.log (不阻塞主流程)
        try:
            chk = consistency.check_outputs(
                sc, cb, fb, plan=plan, rules=_load_rules(),
                notices={"RISK_NOTICE": risk_text, "USER_NOTICE": user_text},
            )
            if chk["ok"]:
                print("  一致性自检: 通过")
            else:
                for item in chk["failed"]:
                    print(f"  [告警] 一致性自检失败: {item['name']} — {item['detail']}")
        except Exception as e:  # 自检异常不影响产物生成
            print(f"  [告警] 一致性自检异常: {type(e).__name__}: {e}")

    # 摘要
    print("\n" + "=" * 60)
    print("运行摘要:")
    print(f"  算法输出: small_cap={sc['count']}只, convertible={cb['top_n']}只, basis=IC{fb['IC_annualized']:.2%}/IM{fb['IM_annualized']:.2%}")
    print(f"  复核结论: rebalance_needed={review['rebalance_needed']}")
    print(f"  风控裁决: veto={verdict['veto']}, reasons={len(verdict['reasons'])}")
    if verdict['veto']:
        print("  已否决，不生成 rebalance_plan 和 RISK_NOTICE.md")
    else:
        print(f"  风险标记：小市值{counts['sc_flags']}条 / 转债{counts['cb_flags']}条 / 期指{counts['fb_flags']}条，详见 RISK_NOTICE.md")
        print(f"  操作建议：小市值{counts['sc_notes']}条 / 转债{counts['cb_notes']}条 / 期指1条，详见 RISK_NOTICE.md")
        print(f"  结论分级：{conclusion['level']} — {_grade_label(conclusion)}，详见 rebalance_plan.json.conclusion")
    print("=" * 60)

    # 自动记账: scheduler 调用时通过环境变量 SKIP_HISTORY=1 跳过, 避免重复记账
    if not os.environ.get("SKIP_HISTORY"):
        try:
            from src.scheduler import _build_history_record, _append_run_history
            rec = _build_history_record()
            if _append_run_history(rec) is not False:
                print(f"  已追加运行历史: logs/run_history.jsonl (veto={rec.get('veto')})")
        except Exception as e:
            print(f"  [警告] 运行历史追加失败: {e}")


if __name__ == "__main__":
    main()
