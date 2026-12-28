"""
daily_run.py — 收盘后自动运行入口 (供 Windows 计划任务调用)

交易日执行 src/main.py 生成当日产物, 随后刷新 weekly_summary.json;
非交易日直接跳过, 不写运行历史。日志追加到 logs/scheduled_run.log。
"""
import subprocess
import sys
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.scheduler import is_trading_day  # noqa: E402

LOG_PATH = BASE_DIR / "logs" / "scheduled_run.log"
LOG_PATH.parent.mkdir(parents=True, exist_ok=True)


def _log(msg: str) -> None:
    line = f"[{datetime.now().isoformat(timespec='seconds')}] {msg}"
    print(line, flush=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def _run(rel_path: str, tag: str) -> bool:
    proc = subprocess.run(
        [sys.executable, str(BASE_DIR / rel_path)],
        cwd=str(BASE_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    for line in (proc.stdout or "").strip().splitlines()[-6:]:
        _log(f"{tag} | {line}")
    if proc.returncode != 0:
        for line in (proc.stderr or "").strip().splitlines()[-5:]:
            _log(f"{tag} [STDERR] | {line}")
        return False
    return True


def _run_module(module: str, extra_args: list[str], tag: str) -> bool:
    """以 python -m 方式运行模块 (用于 src.data.tdx_etl 等包内模块)。"""
    proc = subprocess.run(
        [sys.executable, "-m", module] + extra_args,
        cwd=str(BASE_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    for line in (proc.stdout or "").strip().splitlines()[-6:]:
        _log(f"{tag} | {line}")
    if proc.returncode != 0:
        for line in (proc.stderr or "").strip().splitlines()[-5:]:
            _log(f"{tag} [STDERR] | {line}")
        return False
    return True


def main() -> int:
    now = datetime.now()
    if not is_trading_day(now):
        _log(f"{now:%Y-%m-%d} 非交易日, 跳过自动运行")
        return 0
    _log(f"开始自动运行 ({now:%Y-%m-%d %H:%M:%S})")
    if not _run("src/main.py", "main"):
        _log("main.py 执行失败, 终止本次自动运行")
        return 1
    # 通达信日线增量入库: 源文件有更新才重建 (无更新自动跳过, 不阻塞)
    _run_module("src.data.tdx_etl", ["--if-newer"], "tdx_etl")
    _run("scripts/weekly_summary.py", "weekly")
    _log("自动运行完成")
    return 0


if __name__ == "__main__":
    sys.exit(main())
