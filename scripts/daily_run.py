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
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.observability import append_log  # noqa: E402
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


def main() -> int:
    now = datetime.now()
    if not is_trading_day(now):
        _log(f"{now:%Y-%m-%d} 非交易日, 跳过自动运行")
        return 0
    _log(f"开始自动运行 ({now:%Y-%m-%d %H:%M:%S})")
    if not _run("src/main.py", "main", timeout=_env_timeout("AI_STOCK_MAIN_TIMEOUT", 900)):
        _log("main.py 执行失败, 终止本次自动运行")
        return 1

    failures: list[str] = []
    # 通达信日线增量入库: 源文件有更新才重建基础表, 保留 daily_adj 等扩展表
    if not _run_module("src.data.tdx_etl", ["--if-newer"], "tdx_etl",
                       timeout=_env_timeout("AI_STOCK_ETL_TIMEOUT", 3600)):
        failures.append("tdx_etl")
    if not _run("scripts/weekly_summary.py", "weekly",
                timeout=_env_timeout("AI_STOCK_WEEKLY_TIMEOUT", 300)):
        failures.append("weekly")

    if failures:
        _log(f"自动运行完成但存在失败步骤: {','.join(failures)}")
        return 1
    _log("自动运行完成")
    return 0


if __name__ == "__main__":
    sys.exit(main())
