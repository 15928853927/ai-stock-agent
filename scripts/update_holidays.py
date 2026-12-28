"""
update_holidays.py — 从交易日历数据源自动生成/更新 A 股休市日配置

数据源: akshare 新浪交易日历 calendar_trade_date_hist_sina（旧版接口自动降级）
口径: 目标年份内的工作日（周一至周五）中，不在交易日历里的日期即为休市日。
默认更新「当前年份 + 下一年」，只写入数据源已完整覆盖到 12-31 的年份。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from src.observability import HOLIDAY_CONFIG, append_log  # noqa: E402

LOG_PATH = BASE_DIR / "logs" / "update_holidays.log"


def _log(msg: str) -> None:
    line = f"[{datetime.now().isoformat(timespec='seconds')}] {msg}"
    print(line, flush=True)
    append_log(LOG_PATH, line)


def derive_weekday_holidays(trade_dates: set[str], year: int) -> list[str]:
    """由交易日集合推导某年工作日中的休市日（升序）。"""
    out = []
    cur = date(year, 1, 1)
    end = date(year, 12, 31)
    while cur <= end:
        if cur.weekday() < 5:
            ds = cur.isoformat()
            if ds not in trade_dates:
                out.append(ds)
        cur = date.fromordinal(cur.toordinal() + 1)
    return out


def fetch_trade_dates() -> tuple[set[str], str]:
    """获取全量交易日字符串集合。返回 (日期集合, 数据源名称)。失败抛异常。"""
    import akshare as ak

    fn = getattr(ak, "calendar_trade_date_hist_sina", None) \
        or getattr(ak, "tool_trade_date_hist_sina", None)
    if fn is None:
        raise RuntimeError("akshare 无可用交易日历接口")
    df = fn()
    if df is None or len(df) == 0:
        raise RuntimeError("交易日历返回为空")
    col = "trade_date" if "trade_date" in df.columns else df.columns[0]
    dates = {str(x)[:10] for x in df[col].tolist() if x is not None}
    return dates, getattr(fn, "__name__", "calendar")


def update_config(years: list[int], config_path: Path = HOLIDAY_CONFIG,
                  trade_dates: set[str] | None = None, dry_run: bool = False) -> dict:
    """更新配置中指定年份的休市日；数据源未覆盖完整年份则跳过。"""
    if trade_dates is None:
        trade_dates, source = fetch_trade_dates()
    else:
        source = "injected"
    max_trade = max(trade_dates) if trade_dates else ""
    try:
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cfg = {"_note": "A股休市日配置（不含周末）；由 scripts/update_holidays.py 自动更新。"}
    holidays = cfg.get("holidays") if isinstance(cfg.get("holidays"), dict) else {}
    updated, skipped = {}, []
    for y in years:
        year_end = f"{y}-12-31"
        if max_trade < year_end:
            skipped.append(y)
            continue
        days = derive_weekday_holidays(trade_dates, y)
        holidays[str(y)] = days
        updated[str(y)] = len(days)
    cfg["holidays"] = dict(sorted(holidays.items()))
    cfg.setdefault("_note", "A股休市日配置（不含周末）；由 scripts/update_holidays.py 自动更新。")
    cfg["generated_at"] = datetime.now().isoformat(timespec="seconds")
    cfg["source"] = source
    if updated and not dry_run:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = config_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(config_path)
    return {"updated": updated, "skipped_incomplete_years": skipped,
            "source": source, "max_trade_date": max_trade, "dry_run": dry_run}


def main() -> int:
    ap = argparse.ArgumentParser(description="自动更新 A 股休市日配置")
    ap.add_argument("--years", default=None, help="逗号分隔年份, 默认当前年与下一年")
    ap.add_argument("--config", default=str(HOLIDAY_CONFIG))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    today = date.today()
    years = ([int(x.strip()) for x in args.years.split(",") if x.strip()]
             if args.years else [today.year, today.year + 1])
    try:
        res = update_config(years, Path(args.config), dry_run=args.dry_run)
    except Exception as e:
        _log(f"[FAILED] 更新休市日失败: {type(e).__name__}: {e}")
        return 1
    _log(f"休市日更新完成: {res}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
