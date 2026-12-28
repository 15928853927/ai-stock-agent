"""
scheduler.py — 定时运行入口
每 60 秒调用一次 fetch_realtime + 完整复核流程,
仅在交易日 9:15-15:05 运行。日志写入 logs/scheduler.log。

运行历史追加到 logs/run_history.jsonl (JSON Lines, 只追加不覆盖)。

独立运行: python src/scheduler.py
"""
import json
import sys
import time
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.observability import HOLIDAY_CONFIG, append_log, load_holiday_config  # noqa: E402

LOG_PATH = BASE_DIR / "logs" / "scheduler.log"
HISTORY_PATH = BASE_DIR / "logs" / "run_history.jsonl"
LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)

REFRESH_SECONDS = 60  # 与 config/watchlist.json 保持一致
MAX_RETRY = 3  # 取数失败最大重试次数

# 休市日配置缓存: 配置更新后按 mtime 自动热加载
_holiday_cache: dict = {"mtime": None, "dates": set(), "years": set()}
_unknown_year_warned: set[str] = set()


def _holiday_data() -> tuple[set[str], set[str]]:
    global _holiday_cache
    path = Path(HOLIDAY_CONFIG)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = None
    if _holiday_cache["mtime"] != mtime:
        dates, years = load_holiday_config(path)
        _holiday_cache = {"mtime": mtime, "dates": dates, "years": years}
    return _holiday_cache["dates"], _holiday_cache["years"]


def configured_holiday_years() -> set[str]:
    """返回 config/market_holidays.json 已配置的年份集合。"""
    return set(_holiday_data()[1])


def _log(msg: str):
    line = f"[{datetime.now().isoformat(timespec='seconds')}] {msg}"
    print(line, flush=True)
    append_log(LOG_PATH, line)


def is_trading_day(now: datetime = None) -> bool:
    """判断是否为 A 股交易日 (周末 + 配置的休市日排除)。

    若当前年份未在 config/market_holidays.json 中配置，会记录一次告警并按工作日
    回退（避免系统在配置更新前停摆）。
    """
    now = now or datetime.now()
    if now.weekday() >= 5:  # 周六周日
        return False
    date_str = now.strftime("%Y-%m-%d")
    holidays, years = _holiday_data()
    if date_str in holidays:
        return False
    year = str(now.year)
    if year not in years and year not in _unknown_year_warned:
        _unknown_year_warned.add(year)
        _log(f"[告警] 交易日历未配置 {year} 年休市日, 暂按工作日判断; 请更新 {HOLIDAY_CONFIG.name}")
    return True


def is_trading_time(now: datetime = None) -> bool:
    """交易日 9:15-15:05"""
    now = now or datetime.now()
    if not is_trading_day(now):
        return False
    hm = now.hour * 100 + now.minute
    return 915 <= hm <= 1505


def _append_run_history(record: dict):
    """追加一条运行历史到 run_history.jsonl（同日去重：最后一条同日期则跳过）"""
    # 同日去重：读取最后一条记录，若日期相同则跳过
    new_date = record.get("run_time", "")[:10]
    if HISTORY_PATH.exists():
        try:
            with open(HISTORY_PATH, "r", encoding="utf-8") as f:
                lines = [l.strip() for l in f if l.strip()]
            if lines:
                last_obj = json.loads(lines[-1])
                last_date = last_obj.get("run_time", "")[:10]
                if last_date == new_date:
                    print(f"  同日已有记录，跳过追加: {new_date}")
                    return False
        except Exception:
            pass  # 解析失败时按原逻辑追加
    with open(HISTORY_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return True


def _build_history_record() -> dict:
    """读取最新产物构造运行历史记录"""
    now_iso = datetime.now().isoformat(timespec="seconds")
    record = {
        "run_time": now_iso,
        "trading_day": True,
    }

    # 检查取数失败
    fetch_fail = BASE_DIR / "logs" / "fetch_fail.json"
    if fetch_fail.exists():
        record["fetch_failed"] = True
        record["error"] = "realtime_snapshot 为空"
        return record

    # 读取 rebalance_plan.json
    plan_path = BASE_DIR / "data" / "output" / "rebalance_plan.json"
    veto_path = BASE_DIR / "logs" / "veto_log.json"

    if plan_path.exists():
        with open(plan_path, "r", encoding="utf-8") as f:
            plan = json.load(f)
        record["veto"] = plan.get("veto", False)
        record["veto_reasons"] = []
        # picks 现在含 evaluation dict, 只提取 code 字段
        sc_picks = plan.get("small_cap", {}).get("picks", [])
        cb_picks = plan.get("convertible", {}).get("picks", [])
        record["small_cap_picks"] = [p.get("code") if isinstance(p, dict) else p for p in sc_picks]
        record["convertible_picks"] = [p.get("code") if isinstance(p, dict) else p for p in cb_picks]
        record["futures_suggested"] = plan.get("futures_basis", {}).get("suggested_contract", {})
        record["cash"] = plan.get("cash", 0)
    elif veto_path.exists():
        with open(veto_path, "r", encoding="utf-8") as f:
            veto = json.load(f)
        record["veto"] = True
        record["veto_reasons"] = veto.get("reasons", [])
        record["small_cap_picks"] = []
        record["convertible_picks"] = []
        record["futures_suggested"] = {}
        record["cash"] = 0
    else:
        record["veto"] = None
        record["veto_reasons"] = []

    # 读取 data_sources
    sc_path = BASE_DIR / "data" / "output" / "small_cap_result.json"
    cb_path = BASE_DIR / "data" / "output" / "convertible_result.json"
    fb_path = BASE_DIR / "data" / "output" / "futures_basis_result.json"
    data_sources = {}
    if sc_path.exists():
        with open(sc_path, "r", encoding="utf-8") as f:
            data_sources["small_cap"] = json.load(f).get("data_source", "unknown")
    if cb_path.exists():
        with open(cb_path, "r", encoding="utf-8") as f:
            data_sources["convertible"] = json.load(f).get("premium_source", "unknown")
    if fb_path.exists():
        with open(fb_path, "r", encoding="utf-8") as f:
            data_sources["futures"] = json.load(f).get("basis_source", "unknown")
    record["data_sources"] = data_sources

    return record


def run_once():
    """单次完整流程: 复用 main 模块的主函数, 并记录运行历史"""
    import os
    retry = 0
    while retry < MAX_RETRY:
        try:
            from src.main import main as flow_main
            # 通知 main.py 不要自动记账, 由 scheduler 统一记账
            os.environ["SKIP_HISTORY"] = "1"
            flow_main()
            # 读取产物构造历史记录 (成功时)
            record = _build_history_record()
            _append_run_history(record)
            _log(f"单次流程执行完成, 历史已追加: veto={record.get('veto')}")
            return
        except Exception as e:
            retry += 1
            _log(f"[错误] 流程执行异常 (重试 {retry}/{MAX_RETRY}): {e}")
            if retry >= MAX_RETRY:
                # 最终失败也写一条历史记录
                record = {
                    "run_time": datetime.now().isoformat(timespec="seconds"),
                    "trading_day": True,
                    "fetch_failed": True,
                    "error": str(e),
                }
                _append_run_history(record)
                _log(f"[错误] 达到最大重试次数 {MAX_RETRY}, 放弃本轮")
        finally:
            # 无论成功失败都清理环境变量, 避免残留
            os.environ.pop("SKIP_HISTORY", None)


def has_record_for_today(date_str: str) -> bool:
    """检查 run_history.jsonl 中是否已有指定日期的记录"""
    if not HISTORY_PATH.exists():
        return False
    try:
        with open(HISTORY_PATH, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    if obj.get("run_time", "")[:10] == date_str:
                        return True
                except json.JSONDecodeError:
                    continue
    except Exception:
        pass
    return False


def is_post_market_window(now: datetime = None) -> bool:
    """收盘后补跑窗口: 交易日 15:05 至当日 23:59"""
    now = now or datetime.now()
    if not is_trading_day(now):
        return False
    hm = now.hour * 100 + now.minute
    return 1505 <= hm <= 2359


# 记录当日补跑是否已执行, 避免窗口内重复触发
_backfill_done_today: str = ""


def loop():
    global _backfill_done_today
    _log(f"scheduler 启动, 每 {REFRESH_SECONDS}s 调度一次, 窗口=交易日9:15-15:05 + 收盘补跑15:05-23:59")
    while True:
        now = datetime.now()
        date_str = now.strftime("%Y-%m-%d")

        if is_trading_time(now):
            run_once()
            _backfill_done_today = date_str  # 盘中已执行, 标记当日已完成
        elif is_post_market_window(now):
            # 收盘补跑窗口: 若当日无记录, 自动补跑一次
            if _backfill_done_today != date_str and not has_record_for_today(date_str):
                _log(f"收盘补跑窗口触发: 当日({date_str})无记录, 执行补跑")
                run_once()
                _backfill_done_today = date_str
            elif _backfill_done_today == date_str:
                _log("收盘补跑窗口: 当日已执行过, 跳过")
            else:
                _log("收盘补跑窗口: 当日已有记录, 跳过")
        else:
            # 非交易日/非交易时段: 每小时写一条 trading_day=false 记录 (避免刷屏)
            if now.hour == 9 and now.minute < 5:  # 每天 9:00 写一条
                record = {
                    "run_time": now.isoformat(timespec="seconds"),
                    "trading_day": is_trading_day(now),
                    "note": "非交易时段或非交易日",
                }
                _append_run_history(record)
                _log("非交易日, 已写 trading_day=false 记录")
            else:
                _log("非交易时段, 跳过")
        time.sleep(REFRESH_SECONDS)


if __name__ == "__main__":
    loop()
