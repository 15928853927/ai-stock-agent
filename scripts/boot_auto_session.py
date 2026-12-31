"""
boot_auto_session.py — 交易日开机自动会话脚本（配合 BIOS RTC 定时开机 + Windows 启动任务）

流程:
  1) 开机后判断是否 A 股交易日（周末 + config/market_holidays.json）；非交易日只记日志退出（不自动关机，避免误关手动开机）
  2) 交易日：若早于会话开始时间（默认 09:15）先等待；09:15-15:25 内拉起非阻塞调度器 strategy_daemon.py
     （--duration-hours 自动截止到 15:25），会话期间阻止系统空闲睡眠；子进程异常退出自动重启（默认最多 3 次）
  3) 会话结束后：确认无控制台登录用户、且当日日终任务 daily_run 已在 logs/scheduled_run.log 留下完成标记
     （默认等待至 17:00），再执行自动关机（BIOS 次日 09:1x 定时开机重新拉起）；任一条件不满足则跳过关机并记录原因
  4) 单实例锁 data/state/boot_session.lock；运行日志 logs/boot_session.log

用法:
  python scripts/boot_auto_session.py --dry-run          # 只检查并输出决策，不启动/不关机
  python scripts/boot_auto_session.py --now 2026-12-30T09:20:00+08:00 --dry-run
  python scripts/boot_auto_session.py                    # 正常开机任务入口（SYSTEM）
  python scripts/boot_auto_session.py --auto-off none    # 只跑 daemon，结束后不关机
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.scheduler import is_trading_day  # noqa: E402
from src.strategy.schema import CN_TZ, iso_now, now_cn  # noqa: E402

LOG_PATH = BASE_DIR / "logs" / "boot_session.log"
DAEMON_LOG = BASE_DIR / "logs" / "strategy_daemon.log"
DAILY_RUN_LOG = BASE_DIR / "logs" / "scheduled_run.log"
LOCK_PATH = BASE_DIR / "data" / "state" / "boot_session.lock"
HEARTBEAT_PATH = BASE_DIR / "data" / "state" / "strategy_daemon_heartbeat.json"
DAEMON_SCRIPT = BASE_DIR / "scripts" / "strategy_daemon.py"
DONE_MARKERS = ("自动运行完成", "终止本次自动运行", "非交易日, 跳过自动运行")

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


def _log(msg: str) -> None:
    line = f"[{iso_now()}] {msg}"
    print(line, flush=True)
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def _parse_now(s: str | None) -> datetime:
    if not s:
        return now_cn()
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=CN_TZ)
    return dt.astimezone(CN_TZ)


def _hm_to_minutes(hm: str) -> int:
    h, m = hm.split(":")
    return int(h) * 60 + int(m)


def _at_time(now: datetime, hm: str) -> datetime:
    h, m = (int(x) for x in hm.split(":"))
    return now.replace(hour=h, minute=m, second=0, microsecond=0)


def decide_session(trading_day: bool, now: datetime,
                   session_start: str = "09:15", session_end: str = "18:00") -> str:
    """返回 skip_non_trading / wait_until_start / run / skip_after_session。"""
    if not trading_day:
        return "skip_non_trading"
    cur = now.hour * 60 + now.minute + now.second / 60.0
    if cur >= _hm_to_minutes(session_end):
        return "skip_after_session"
    if cur < _hm_to_minutes(session_start):
        return "wait_until_start"
    return "run"


def daily_run_done(log_path: Path, date_str: str) -> bool:
    """当日日终任务是否已在 scheduled_run.log 留下结束标记（成功/部分失败/终止/非交易日跳过）。"""
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False
    prefix = f"[{date_str}"
    for line in reversed(lines[-400:]):
        if line.startswith(prefix) and any(m in line for m in DONE_MARKERS):
            return True
    return False


def daemon_remaining_hours(now: datetime, session_end: str = "18:00") -> float:
    end = _at_time(now, session_end)
    return max(0.02, (end - now).total_seconds() / 3600.0)


def _pid_alive(pid: int) -> bool:
    """Windows 下检查 PID 是否仍在运行（异常重启后旧心跳文件会残留，必须校验进程）。"""
    try:
        from ctypes import wintypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = wintypes.DWORD(0)
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    except Exception:
        return False


def daemon_heartbeat_fresh(now: datetime, path: Path | str | None = None,
                           max_age_seconds: float = 30.0) -> bool:
    """是否已有存活中的策略调度器：心跳新鲜 +（若有 pid）PID 仍存活，避免异常重启后误判。"""
    p = Path(path) if path else HEARTBEAT_PATH
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        last = data.get("last_heartbeat")
        dt = datetime.fromisoformat(str(last).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=CN_TZ)
        if (now - dt).total_seconds() > max_age_seconds:
            return False
        pid = data.get("pid")
        if pid is not None:
            return _pid_alive(int(pid))
        return True
    except Exception:
        return False


def console_user() -> str:
    """当前控制台登录用户名；处于登录界面/无登录时返回空串。"""
    try:
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        wtsapi32 = ctypes.WinDLL("wtsapi32", use_last_error=True)
        kernel32.WTSGetActiveConsoleSessionId.restype = wintypes.DWORD
        wtsapi32.WTSQuerySessionInformationW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, ctypes.c_int,
            ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.DWORD)]
        wtsapi32.WTSQuerySessionInformationW.restype = wintypes.BOOL
        wtsapi32.WTSFreeMemory.argtypes = [ctypes.c_void_p]
        sid = kernel32.WTSGetActiveConsoleSessionId()
        if sid == 0xFFFFFFFF:
            return ""
        buf = ctypes.c_void_p()
        size = wintypes.DWORD(0)
        ok = wtsapi32.WTSQuerySessionInformationW(
            None, sid, 5, ctypes.byref(buf), ctypes.byref(size))  # 5 = WTSUserName
        if not ok or not buf.value:
            return ""
        try:
            return str(ctypes.wstring_at(buf.value))
        finally:
            wtsapi32.WTSFreeMemory(buf)
    except Exception:
        return ""


def set_keep_awake(enabled: bool) -> None:
    """会话期间阻止系统空闲睡眠（允许息屏）。"""
    try:
        flags = (ES_CONTINUOUS | ES_SYSTEM_REQUIRED) if enabled else ES_CONTINUOUS
        ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_ulong(flags))
    except Exception:
        pass


def perform_auto_off(action: str, delay_seconds: float = 5.0) -> bool:
    """执行收尾动作；sleep/hibernate 由独立子进程延时触发，避免任务进程挂在休眠中阻塞次日触发器。"""
    if action == "shutdown":
        r = subprocess.run(["shutdown", "/s", "/t", "5"], capture_output=True)
        return r.returncode == 0
    if action in ("sleep", "hibernate"):
        hibernate = 1 if action == "hibernate" else 0
        code = (f"import time,ctypes;time.sleep({float(delay_seconds):.1f});"
                f"ctypes.windll.powrprof.SetSuspendState({hibernate},0,0)")
        flags = (getattr(subprocess, "DETACHED_PROCESS", 0)
                 | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                 | getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=flags, close_fds=True)
            return True
        except OSError:
            return False
    return False


class InstanceLock:
    """Windows 文件锁单实例控制，防止开机任务与手动启动重复运行。"""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self._fh = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists() or self.path.stat().st_size == 0:
            try:
                self.path.write_text("1", encoding="utf-8")
            except OSError:
                pass
        self._fh = open(self.path, "r+", encoding="utf-8")
        try:
            import msvcrt
            self._fh.seek(0)
            msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None
            return False

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            import msvcrt
            self._fh.seek(0)
            msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        try:
            self._fh.close()
        except OSError:
            pass
        self._fh = None


def start_daemon(now: datetime, session_end: str = "18:00") -> subprocess.Popen:
    hours = daemon_remaining_hours(now, session_end)
    cmd = [sys.executable, str(DAEMON_SCRIPT),
           "--duration-hours", f"{hours:.4f}", "--poll-seconds", "5", "--workers", "4"]
    DAEMON_LOG.parent.mkdir(parents=True, exist_ok=True)
    log_f = open(DAEMON_LOG, "a", encoding="utf-8", buffering=1)
    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUNBUFFERED", "1")
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(cmd, cwd=str(BASE_DIR), stdout=log_f, stderr=subprocess.STDOUT,
                            env=env, creationflags=creation)
    log_f.close()  # 父进程关闭句柄，子进程仍持有
    return proc


def dry_run_report(now: datetime, session_start: str = "09:15", session_end: str = "18:00",
                   daily_log: Path | None = None, auto_off: str = "shutdown",
                   user_lookup: Callable[[], str] | None = None) -> dict:
    trading = bool(is_trading_day(now.replace(tzinfo=None)))
    plan = decide_session(trading, now, session_start, session_end)
    log_path = Path(daily_log) if daily_log else DAILY_RUN_LOG
    today = now.strftime("%Y-%m-%d")
    user = (user_lookup or console_user)()
    return {
        "now": now.isoformat(timespec="seconds"),
        "trade_date": today,
        "trading_day": trading,
        "plan": plan,
        "session_start": session_start,
        "session_end": session_end,
        "daemon_remaining_hours": (round(daemon_remaining_hours(now, session_end), 4)
                                   if plan == "run" else None),
        "daily_run_done_today": daily_run_done(log_path, today),
        "console_user": user,
        "auto_off": auto_off,
        "would_auto_off": bool(plan == "run" and auto_off != "none" and not user),
    }


def run_session(now: datetime, args) -> int:
    lock = InstanceLock(LOCK_PATH)
    lock_deadline = time.monotonic() + max(0.0, float(getattr(args, "lock_retry_seconds", 30.0)))
    while not lock.acquire():
        if time.monotonic() >= lock_deadline:
            _log("已有开机会话在运行（获取单实例锁失败），本次退出")
            return 0
        time.sleep(1.0)
    try:
        start_min = _hm_to_minutes(args.session_start)
        end_dt = _at_time(now, args.session_end)
        set_keep_awake(True)
        while now < end_dt and (now.hour * 60 + now.minute) < start_min:
            wait_s = max(1.0, min(args.wake_poll_seconds,
                                  (start_min - (now.hour * 60 + now.minute)) * 60.0))
            time.sleep(wait_s)
            now = now_cn()
            end_dt = _at_time(now, args.session_end)
        if now >= end_dt:
            _log(f"已到/超过会话结束时间 {args.session_end}，跳过启动")
            return 0
        if daemon_heartbeat_fresh(now):
            _log("检测到已有运行中的策略调度器（心跳新鲜），不重复启动，仅维持会话到结束")
            proc = None
        else:
            hours = daemon_remaining_hours(now, args.session_end)
            _log(f"交易日会话开始（{args.session_start}-{args.session_end}），"
                 f"启动 strategy_daemon --duration-hours {hours:.4f}")
            proc = start_daemon(now, args.session_end)
        restarts = 0
        while True:
            set_keep_awake(True)
            now = now_cn()
            if now >= end_dt:
                break
            if proc is not None:
                rc = proc.poll()
                if rc is not None:
                    if restarts < args.max_restarts and not daemon_heartbeat_fresh(now):
                        restarts += 1
                        _log(f"strategy_daemon 提前退出 rc={rc}，{args.restart_delay}s 后"
                             f"第 {restarts}/{args.max_restarts} 次重启")
                        time.sleep(args.restart_delay)
                        proc = start_daemon(now_cn(), args.session_end)
                        continue
                    _log(f"strategy_daemon 提前退出 rc={rc}，停止重启，会话继续到 {args.session_end}")
                    proc = None
            else:
                # 接管模式（启动时已有调度器）：若其心跳中断则自愈重启，避免下午窗口因进程死亡被漏掉
                remaining = (end_dt - now).total_seconds()
                if remaining > 90 and restarts < args.max_restarts and not daemon_heartbeat_fresh(now):
                    restarts += 1
                    _log(f"策略调度器心跳中断，接管并重启 strategy_daemon（{restarts}/{args.max_restarts}）")
                    proc = start_daemon(now, args.session_end)
                    if proc is not None:
                        continue
            time.sleep(args.tick_seconds)
        set_keep_awake(False)
        if proc is not None:
            try:
                proc.wait(timeout=90)
                _log(f"strategy_daemon 已退出 rc={proc.returncode}")
            except subprocess.TimeoutExpired:
                _log("strategy_daemon 未在 90s 内退出，发送 terminate")
                proc.terminate()
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()
        # 先等当日日终任务完成（期间保持唤醒），避免任何休眠/关机动作为打断日终
        daily_done = True
        if not args.skip_wait_daily_run:
            set_keep_awake(True)
            today = now_cn().strftime("%Y-%m-%d")
            deadline = _at_time(now_cn(), args.daily_run_deadline)
            while now_cn() < deadline and not daily_run_done(DAILY_RUN_LOG, today):
                time.sleep(args.wait_daily_poll_seconds)
            daily_done = daily_run_done(DAILY_RUN_LOG, today)
            set_keep_awake(False)
            if daily_done:
                _log("当日日终任务已完成")
            else:
                _log(f"截止 {args.daily_run_deadline} 未检测到当日日终任务完成标记")
        if not daily_done:
            _log(f"日终任务未确认完成，跳过自动 {args.auto_off}（不打断日终）")
            return 0
        if args.auto_off == "none":
            _log("auto_off=none，会话结束不休眠/关机")
            return 0
        user = console_user()
        if user:
            _log(f"检测到控制台登录用户 {user}，跳过自动 {args.auto_off}（空闲超时后由系统电源策略休眠）")
            return 0
        _log(f"执行自动 {args.auto_off}")
        ok = perform_auto_off(args.auto_off)
        _log(f"自动 {args.auto_off} 调度结果: {ok}（sleep/hibernate 由独立子进程延时触发，本任务进程随即退出）")
        return 0
    finally:
        set_keep_awake(False)
        lock.release()


def main() -> int:
    ap = argparse.ArgumentParser(description="交易日开机自动会话脚本（BIOS 定时开机 + 启动任务配合）")
    ap.add_argument("--session-start", default="09:15", help="开始拉起 daemon 的时刻 HH:MM")
    ap.add_argument("--session-end", default="18:00", help="会话结束/daemon 截止时刻 HH:MM（默认 18:00，覆盖 15:10 日终 ETL 与 16:00 自评）")
    ap.add_argument("--auto-off", choices=["shutdown", "sleep", "hibernate", "none"],
                    default="shutdown", help="会话收尾动作（默认 shutdown，配合 BIOS 定时开机）")
    ap.add_argument("--skip-wait-daily-run", action="store_true",
                    help="不等待日终任务完成，会话结束即尝试关机")
    ap.add_argument("--daily-run-deadline", default="17:00", help="等待日终任务完成的最晚时刻")
    ap.add_argument("--max-restarts", type=int, default=3)
    ap.add_argument("--restart-delay", type=float, default=10.0)
    ap.add_argument("--tick-seconds", type=float, default=15.0)
    ap.add_argument("--wait-daily-poll-seconds", type=float, default=20.0)
    ap.add_argument("--wake-poll-seconds", type=float, default=30.0)
    ap.add_argument("--lock-retry-seconds", type=float, default=30.0,
                    help="单实例锁被占用时的重试时长（唤醒后旧进程退出需要几秒）")
    ap.add_argument("--now", default=None, help="仅 --dry-run 演练时指定当前时间")
    ap.add_argument("--dry-run", action="store_true",
                    help="只做交易日/时间窗判定并打印 JSON，不启动 daemon、不关机")
    args = ap.parse_args()

    now = _parse_now(args.now) if args.now else now_cn()
    if args.dry_run:
        print(json.dumps(dry_run_report(now, args.session_start, args.session_end,
                                        auto_off=args.auto_off), ensure_ascii=False, indent=2))
        return 0

    trading = bool(is_trading_day(now.replace(tzinfo=None)))
    plan = decide_session(trading, now, args.session_start, args.session_end)
    _log(f"开机检查: now={now.isoformat(timespec='seconds')} trading_day={trading} plan={plan}")
    if plan == "skip_non_trading":
        _log("非交易日，跳过启动（不自动关机，避免影响手动开机）")
        return 0
    if plan == "skip_after_session":
        _log(f"已过会话结束时间 {args.session_end}，跳过启动（可能为手动开机）")
        return 0
    return run_session(now, args)


if __name__ == "__main__":
    raise SystemExit(main())
