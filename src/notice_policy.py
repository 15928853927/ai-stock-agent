"""
notice_policy.py — 输出分级、免责声明与合规提示策略（P0 可信度整改）

统一口径, 供 main.py / weekly_summary.py / consistency.py / 测试共用:
  - 免责声明唯一来源 (DISCLAIMER / DISCLAIMER_MD), 所有产物与前端必须展示
  - 结论分级: actionable > eligible > research_watch > no_conclusion
  - 升级到 actionable 的前置条件:
      数据源真实 + 该层回测验证通过 + 组合回测 validity=full
      + 前瞻运行记录 >= MIN_FORWARD_DAYS + 无严重风险标记
  - 读取 backtest_report.json 的 validity 元信息与 run_history.jsonl 的前瞻天数

本模块只做只读策略计算, 不参与 risk_gate / reviewer 的裁决逻辑。
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

DISCLAIMER_VERSION = "2026-12-28"
DISCLAIMER = (
    "本报告由程序依据公开数据与预设规则自动生成，仅用于研究与学习，"
    "不构成任何证券投资建议、买卖要约或收益承诺。数据可能存在延迟、缺失或错误，"
    "历史回测与过往表现不代表未来收益。投资有风险，决策与盈亏由使用者自行承担。"
)
DISCLAIMER_MD = f"> **免责声明（v{DISCLAIMER_VERSION}）**：{DISCLAIMER}"

GRADE_RANK = {"no_conclusion": 0, "research_watch": 1, "eligible": 2, "actionable": 3}
GRADE_LABELS = {
    "actionable": "可执行研究结论（数据真实完整、回测验证通过、前瞻记录充足且无严重风险标记）",
    "eligible": "合格候选（满足全部硬门槛，但回测验证/前瞻记录尚不充分，仅作研究参考）",
    "research_watch": "研究观察（数据不完整、回退或存在定位/风险问题，不构成参考）",
    "no_conclusion": "无结论（没有标的达到硬门槛，或数据源异常）",
}
LAYER_LABELS = {
    "small_cap": "小市值层",
    "convertible": "转债层",
    "futures_basis": "期指层",
}
# 前瞻运行记录门槛 (交易日), 与验收标准一致
MIN_FORWARD_DAYS = 60
# 小市值层视为"真实数据源"的取值
REAL_SMALL_CAP_SOURCES = ("realtime_tencent", "wmshare", "wmshare_free")
# 命中即把分级降到 research_watch 的严重风险关键字 (只影响分级, 不改 risk_flags)
SEVERE_FLAG_KEYWORDS = ("模拟", "定位不符", "数据不可得", "评级偏低", "价格偏低")


def load_backtest_meta(path: Path | str | None = None) -> dict:
    """读取 backtest_report.json 的回测有效性元信息; 文件缺失/损坏时返回 unknown 兜底。"""
    p = Path(path) if path else BASE_DIR / "data" / "output" / "backtest_report.json"
    meta = {
        "conclusion_validity": "unknown",
        "validity_reason": "",
        "layer_data_quality": {},
        "benchmark_data_quality": {},
    }
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
        meta["conclusion_validity"] = obj.get("conclusion_validity") or "unknown"
        meta["validity_reason"] = obj.get("validity_reason") or ""
        cfg = obj.get("config") or {}
        meta["layer_data_quality"] = cfg.get("layer_data_quality") or {}
        meta["benchmark_data_quality"] = cfg.get("benchmark_data_quality") or {}
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return meta


def count_forward_days(path: Path | str | None = None) -> int:
    """统计 run_history.jsonl 中有效交易日记录数(排除取数失败记录)。"""
    p = Path(path) if path else BASE_DIR / "logs" / "run_history.jsonl"
    n = 0
    try:
        with open(p, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if obj.get("trading_day") is True and not obj.get("fetch_failed"):
                    n += 1
    except OSError:
        pass
    return n


def next_review_date(today: date | None = None) -> str:
    """返回下一个复核日(仅跳过周末; 法定节假日由 scheduler 交易日守卫处理)。"""
    d = (today or date.today()) + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d.isoformat()


def _cap_reasons(backtest_quality: str, overall_validity: str, forward_days: int, layer_label: str) -> list[str]:
    """列出把结论限制在 eligible 的原因(空列表表示验证/前瞻条件均已满足)。"""
    reasons = []
    if backtest_quality not in ("real", "real_rotation"):
        reasons.append(f"{layer_label}回测数据质量为 {backtest_quality or 'unknown'}，未通过验证，最高只能列为 eligible")
    if overall_validity != "full":
        reasons.append(f"组合回测 conclusion_validity={overall_validity}（非 full），最高只能列为 eligible")
    if forward_days < MIN_FORWARD_DAYS:
        reasons.append(f"前瞻运行记录 {forward_days} 个交易日 < {MIN_FORWARD_DAYS}，最高只能列为 eligible")
    return reasons


def _severe_flags(risk_flags: list[str] | None) -> list[str]:
    flags = risk_flags or []
    return [f for f in flags if any(k in f for k in SEVERE_FLAG_KEYWORDS)]


def grade_small_cap_pick(data_source: str, risk_flags: list[str] | None, *,
                         backtest_quality: str = "unknown", overall_validity: str = "unknown",
                         forward_days: int = 0) -> tuple[str, list[str]]:
    """小市值 pick 分级 -> (grade, reasons)。"""
    if data_source not in REAL_SMALL_CAP_SOURCES:
        return "research_watch", [f"小市值层数据源为 {data_source or 'unknown'}（非真实源），不可作为研究参考"]
    severe = _severe_flags(risk_flags)
    if severe:
        return "research_watch", ["存在严重风险标记：" + "；".join(severe)]
    cap = _cap_reasons(backtest_quality, overall_validity, forward_days, "小市值层")
    if cap:
        return "eligible", cap
    return "actionable", ["数据真实、回测验证通过、前瞻记录充足且无严重风险标记"]


def grade_convertible_pick(premium_source: str, risk_flags: list[str] | None, *,
                           backtest_quality: str = "unknown", overall_validity: str = "unknown",
                           forward_days: int = 0) -> tuple[str, list[str]]:
    """转债 pick 分级 -> (grade, reasons)。"""
    src = premium_source or ""
    if not src.startswith("realtime"):
        return "research_watch", [f"转债层溢价率/行情数据源为 {src or 'unknown'}（非实时），不可作为研究参考"]
    severe = _severe_flags(risk_flags)
    if severe:
        return "research_watch", ["存在严重风险标记：" + "；".join(severe)]
    cap = _cap_reasons(backtest_quality, overall_validity, forward_days, "转债层")
    if cap:
        return "eligible", cap
    return "actionable", ["数据真实、回测验证通过、前瞻记录充足且无严重风险标记"]


def grade_futures(basis_source: str, *, backtest_quality: str = "unknown",
                  overall_validity: str = "unknown", forward_days: int = 0) -> tuple[str, list[str]]:
    """期指层分级 -> (grade, reasons)。"""
    src = basis_source or ""
    if not src.startswith("realtime"):
        return "research_watch", [f"期指层基差数据源为 {src or 'unknown'}（非实时），不可作为研究参考"]
    cap = _cap_reasons(backtest_quality, overall_validity, forward_days, "期指层")
    if cap:
        return "eligible", cap
    return "actionable", ["基差数据实时、回测验证通过、前瞻记录充足"]


def confidence_of(grade: str, data_real: bool) -> str:
    """置信度标签: 只有可执行结论才给 high; 合格候选给 medium; 其余 low。"""
    if grade == "actionable":
        return "high"
    if grade == "eligible" and data_real:
        return "medium"
    return "low"


def build_conclusion(layer_picks: dict[str, list[dict]], *,
                     layer_no_pick_reasons: dict[str, str] | None = None,
                     overall_validity: str = "unknown", forward_days: int = 0) -> dict:
    """汇总三层分级结果 -> 报告级结论对象。

    layer_picks: {"small_cap": [{"code","name","grade","grade_reasons"}], ...}
    layer_no_pick_reasons: 可选, 覆盖空层的默认说明
    """
    counts = {"actionable": 0, "eligible": 0, "research_watch": 0}
    all_grades: list[str] = []
    reasons: list[str] = []

    def _add_reason(text: str) -> None:
        if text and text not in reasons:
            reasons.append(text)

    for layer, picks in layer_picks.items():
        if not picks:
            default = f"{LAYER_LABELS.get(layer, layer)}当前没有标的通过硬门槛，不输出建议"
            _add_reason((layer_no_pick_reasons or {}).get(layer) or default)
            continue
        for p in picks:
            g = p.get("grade", "research_watch")
            all_grades.append(g)
            if g in counts:
                counts[g] += 1
            for r in p.get("grade_reasons", []):
                _add_reason(r)

    if all_grades:
        level = max(all_grades, key=lambda g: GRADE_RANK.get(g, 0))
    else:
        level = "no_conclusion"

    if overall_validity != "full" and not any("conclusion_validity=" in r for r in reasons):
        _add_reason(f"组合回测 conclusion_validity={overall_validity}（非 full），整体最高只能列为 eligible")
    if forward_days < MIN_FORWARD_DAYS and not any("前瞻运行记录" in r for r in reasons):
        _add_reason(f"前瞻运行记录 {forward_days} 个交易日 < {MIN_FORWARD_DAYS}，整体最高只能列为 eligible")
    # 防御: 即使调用方传入的单个 grade 偏高, 整体约束不满足时也压回 eligible
    if level == "actionable" and (overall_validity != "full" or forward_days < MIN_FORWARD_DAYS):
        level = "eligible"

    return {
        "level": level,
        "label": GRADE_LABELS.get(level, level),
        "counts": counts,
        "reasons": reasons,
        "disclaimer": DISCLAIMER,
        "disclaimer_version": DISCLAIMER_VERSION,
        "next_review_date": next_review_date(),
        "forward_days": forward_days,
        "min_forward_days": MIN_FORWARD_DAYS,
        "overall_backtest_validity": overall_validity,
    }
