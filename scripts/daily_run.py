"""
daily_run.py — 收盘后自动运行入口 (供 Windows 计划任务调用)

交易日执行 src/main.py 生成当日产物, 然后增量重建基础行情表与周报;
非交易日直接跳过。所有子进程带超时保护, 任一步失败返回非 0 退出码。
日志写入 logs/scheduled_run.log（5MB × 3 份自动轮转）。
"""
from __future__ import annotations

import os
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.observability import append_log, send_alert  # noqa: E402
from src.scheduler import is_trading_day  # noqa: E402

LOG_PATH = BASE_DIR / "logs" / "scheduled_run.log"
LOG_PATH.parent.mkdir(parents=True, exist_ok=True)


def _log(msg: str) -> None:
    line = f"[{datetime.now().isoformat(timespec='seconds')}] {msg}"
    print(line, flush=True)
    append_log(LOG_PATH, line)


def _env_timeout(name: str, default: int) -> int:
    try:
        v = int(os.environ.get(name, ""))
        return v if v > 0 else default
    except ValueError:
        return default


def _tail_lines(data, n: int = 6) -> list[str]:
    if not data:
        return []
    if isinstance(data, bytes):
        data = data.decode("utf-8", errors="replace")
    return [l for l in str(data).strip().splitlines()[-n:]]


def _run_cmd(cmd: list[str], tag: str, timeout: int | None = None, log_fn=None) -> bool:
    """执行子进程并带超时/异常保护；失败或超时返回 False。"""
    log_fn = log_fn or _log
    try:
        proc = subprocess.run(
            cmd, cwd=str(BASE_DIR), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
        )
    except subprocess.TimeoutExpired as e:
        log_fn(f"{tag} [TIMEOUT] 执行超过 {timeout}s, 已终止")
        for line in _tail_lines(e.stdout, 3):
            log_fn(f"{tag} | {line}")
        return False
    except OSError as e:
        log_fn(f"{tag} [ERROR] 启动失败: {type(e).__name__}: {e}")
        return False
    for line in _tail_lines(proc.stdout):
        log_fn(f"{tag} | {line}")
    if proc.returncode != 0:
        for line in _tail_lines(proc.stderr, 5):
            log_fn(f"{tag} [STDERR] | {line}")
        log_fn(f"{tag} [FAILED] exit={proc.returncode}")
        return False
    return True


def _run(rel_path: str, tag: str, timeout: int | None = None, log_fn=None) -> bool:
    return _run_cmd([sys.executable, str(BASE_DIR / rel_path)], tag, timeout=timeout, log_fn=log_fn)


def _run_module(module: str, extra_args: list[str], tag: str,
                timeout: int | None = None, log_fn=None) -> bool:
    """以 python -m 方式运行模块 (用于 src.data.tdx_etl 等包内模块)。"""
    return _run_cmd([sys.executable, "-m", module] + extra_args, tag, timeout=timeout, log_fn=log_fn)


def recent_quarter_ends(today: date, n: int = 2) -> list[str]:
    """返回不晚于 today 的最近 n 个季末报告期 (YYYY-MM-DD)。"""
    ends: list[str] = []
    for y in (today.year - 1, today.year):
        for md in ("03-31", "06-30", "09-30", "12-31"):
            d = date.fromisoformat(f"{y}-{md}")
            if d <= today:
                ends.append(d.isoformat())
    return ends[-n:] if n > 0 else []


def _alert(title: str, message: str, log_fn=None) -> None:
    log_fn = log_fn or _log
    try:
        sent = send_alert(title, message)
        if not sent:
            log_fn(f"[ALERT] {title}: {message[:200]}")
    except Exception as e:
        log_fn(f"[ALERT-ERROR] {type(e).__name__}: {e}")


def main() -> int:
    now = datetime.now()
    if not is_trading_day(now):
        _log(f"{now:%Y-%m-%d} 非交易日, 跳过自动运行")
        return 0
    _log(f"开始自动运行 ({now:%Y-%m-%d %H:%M:%S})")
    if not _run("src/main.py", "main", timeout=_env_timeout("AI_STOCK_MAIN_TIMEOUT", 900)):
        _log("main.py 执行失败, 终止本次自动运行")
        _alert("日终任务失败: main.py", f"{now:%Y-%m-%d %H:%M} main.py 执行失败或超时")
        return 1

    failures: list[str] = []
    # 1) 通达信日线增量入库: 源文件有更新才重建基础表, 保留 daily_adj 等扩展表
    if not _run_module("src.data.tdx_etl", ["--if-newer"], "tdx_etl",
                       timeout=_env_timeout("AI_STOCK_ETL_TIMEOUT", 3600)):
        failures.append("tdx_etl")
        # ETL 失败时原始日线未更新, 仍尝试按库内现状做增量（可能为 no-op）
    # 2) 复权行情增量更新 (daily -> daily_adj, 单次最近行情标定 + 除权全量刷新)
    if not _run("scripts/tdx_adj_incremental.py", "adj_incremental",
                timeout=_env_timeout("AI_STOCK_ADJ_TIMEOUT", 3600)):
        failures.append("adj_incremental")
    # 3) 研报库最近两季强制刷新 (捕获业绩快报/更正导致的补披露)
    quarters = ",".join(recent_quarter_ends(now.date(), 2))
    if quarters and not _run_cmd(
            [sys.executable, str(BASE_DIR / "scripts/fetch_financials.py"),
             "--quarters", quarters, "--force"],
            "financials", timeout=_env_timeout("AI_STOCK_FIN_TIMEOUT", 900)):
        failures.append("financials")
    # 4) 交易日历自动更新 (当前年 + 下一年)
    if not _run("scripts/update_holidays.py", "holidays",
                timeout=_env_timeout("AI_STOCK_HOLIDAY_TIMEOUT", 120)):
        failures.append("holidays")
    # 5) 周报与一致性自检
    if not _run("scripts/weekly_summary.py", "weekly",
                timeout=_env_timeout("AI_STOCK_WEEKLY_TIMEOUT", 300)):
        failures.append("weekly")
    # 6) 数据备份 (研报库每日、行情库每 7 天自动判断; 含完整性校验)
    if not _run("scripts/backup_data.py", "backup",
                timeout=_env_timeout("AI_STOCK_BACKUP_TIMEOUT", 1800)):
        failures.append("backup")
    # 7) 因子权重定期刷新 + 晋升闸门 (每 20 个交易日才真正重跑 walkforward 候选, 未到期自动跳过)
    if not _run_cmd(
            [sys.executable, str(BASE_DIR / "scripts" / "factor_refresh.py"), "--if-due"],
            "factor_refresh", timeout=_env_timeout("AI_STOCK_FACTOR_TIMEOUT", 1800)):
        failures.append("factor_refresh")

    if failures:
        _log(f"自动运行完成但存在失败步骤: {','.join(failures)}")
        _alert("日终任务部分失败", f"{now:%Y-%m-%d} 失败步骤: {','.join(failures)}")
        return 1
    _log("自动运行完成")
    return 0


if __name__ == "__main__":
    sys.exit(main())
