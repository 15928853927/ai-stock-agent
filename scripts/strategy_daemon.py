"""
strategy_daemon.py — 竞价/尾盘策略常驻调度器（非阻塞任务调度：采集/选股、自动匹配、纸面交易、自评互不阻塞）

用法:
  python scripts/strategy_daemon.py --duration-hours 72   # 连续 72 小时运行（人工可随时 Ctrl+C）
  python scripts/strategy_daemon.py --once --now 2026-12-29T09:24:50+08:00 --allow-out-of-window

调度模型（解决单线程串行排队阻塞）:
  - 主循环只做轻量调度：收割已完成任务 → 判定到期任务 → 派发到工作线程池 → 写心跳/持久化状态，不阻塞在 I/O 上
  - 优先级：策略槽位（09:25 竞价 / 14:30 尾盘 / 15:05 波段）> 收盘自评（15:00 后）> 维护任务（自动匹配、纸面交易）
  - 单飞 + 幂等键：同一任务键运行中不会并发重入；槽位/自评成功后按交易日持久化，重启不重跑也不漏跑
  - 慢任务隔离：任一策略采集/自评耗时只占用一个工作线程，其他策略、自动匹配、纸面交易与心跳照常推进
  - 超时只告警不重复派发；失败按上限重试并写入错误记录
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.data.intraday_collector import collect_snapshot  # noqa: E402
from src.strategy import matcher, paper_broker, runner, self_eval  # noqa: E402
from src.strategy.schema import CN_TZ, STRATEGY_IDS, atomic_write_json, iso_now, now_cn  # noqa: E402

HEARTBEAT = BASE_DIR / "data" / "state" / "strategy_daemon_heartbeat.json"
STATE_PATH = BASE_DIR / "data" / "state" / "strategy_daemon_state.json"
SCHEDULE = {
    # 9:25:00 集合竞价结束并产生最终竞价量价，9:25:05 采集 + 匹配，避免 9:24:50 取到未成交/指示性数据
    "auction_momentum": (9, 25, 5),
    "tail_1430": (14, 30, 5),
    "swing_selector": (15, 5, 0),
}
TASK_TIMEOUTS = {"strategy": 600.0, "self_eval": 900.0, "auto_match": 180.0, "paper_trading": 180.0}
MAX_ERRORS = 30
MAX_HISTORY = 100


def _parse_now(s: str | None) -> datetime:
    if not s:
        return now_cn()
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=CN_TZ)
    return dt.astimezone(CN_TZ)


def _heartbeat(state: dict, event: str, detail: dict | None = None,
               path: str | Path | None = None) -> None:
    state["last_event"] = event
    state["last_heartbeat"] = iso_now()
    state["detail"] = detail or {}
    atomic_write_json(Path(path) if path else HEARTBEAT, state)


def _due_slot(sid: str, now: datetime) -> bool:
    if now.weekday() >= 5:
        return False
    h, m, s = SCHEDULE[sid]
    target = now.replace(hour=h, minute=m, second=s, microsecond=0)
    return target <= now < target + timedelta(minutes=2)


def _hm_to_minutes(hm: str) -> int:
    h, m = str(hm).split(":")
    return int(h) * 60 + int(m)


def _daily_run_state(trade_date: str, log_path: Path) -> str:
    """读取日终任务日志：返回 'none'（未开始/无日志）/ 'running'（已开始未完成）/ 'done'（完成）。"""
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-500:]
    except OSError:
        return "none"
    prefix = f"[{trade_date}"
    started = False
    for line in reversed(lines):
        if not line.startswith(prefix):
            continue
        if any(m in line for m in ("自动运行完成", "终止本次自动运行", "非交易日, 跳过自动运行")):
            return "done"
        if "开始自动运行" in line:
            started = True
    return "running" if started else "none"


# ---------- 任务执行体（可被测试注入替换） ----------

def collect_and_run_strategy(sid: str, trade_date: str, as_of: str, now: datetime,
                             allow_out_of_window: bool = False) -> dict:
    summary = collect_snapshot(
        sid, trade_date=trade_date, as_of=as_of,
        allow_out_of_window=allow_out_of_window, now=now)
    plan = runner.run_strategy(
        sid, snapshots=summary["rows"], trade_date=trade_date, as_of=as_of,
        requested_count=int(summary.get("requested") or len(summary["rows"])),
        session_phase=summary.get("session_phase", "live_intraday"),
        snapshot_source=summary.get("source", "tencent_qt_batch"))
    return {"status": plan.get("status"),
            "candidates": len(plan.get("candidates") or []),
            "coverage": (plan.get("data_quality") or {}).get("coverage")}


def _run_auto_match() -> dict:
    return matcher.ensure_auto_match()


def _run_paper_trading() -> dict:
    return paper_broker.auto_run()


def _run_self_eval(trade_date: str, now: datetime) -> dict:
    return self_eval.run_daily_self_eval(trade_date, now=now)


def _default_runners() -> dict[str, Callable]:
    return {
        "strategy": collect_and_run_strategy,
        "auto_match": _run_auto_match,
        "paper_trading": _run_paper_trading,
        "self_eval": _run_self_eval,
    }


# ---------- 同步链路（保留给 --once / 演练 / 兼容旧调用） ----------

def run_cycle(state: dict, now: datetime, allow_out_of_window: bool = False) -> dict:
    results = {}
    trade_date = now.strftime("%Y-%m-%d")
    for sid in STRATEGY_IDS:
        key = f"{sid}:{trade_date}"
        if settings_skip(state, key, now):
            continue
        try:
            results[sid] = collect_and_run_strategy(
                sid, trade_date, now.isoformat(timespec="seconds"), now,
                allow_out_of_window=allow_out_of_window)
            state.setdefault("done_slots", {})[key] = iso_now()
        except Exception as e:
            results[sid] = {"error": f"{type(e).__name__}: {e}"}
            state.setdefault("errors", []).append(
                {"ts": iso_now(), "strategy_id": sid, "error": traceback.format_exc(limit=3)})
            state["errors"] = state.get("errors", [])[-MAX_ERRORS:]
    return results


def settings_skip(state: dict, key: str, now: datetime) -> bool:
    """在计划窗口内每个交易日只执行一次；非窗口不执行（--once 且 allow 时放行）。"""
    if state.get("done_slots", {}).get(key):
        return True
    return not _due_slot(key.split(":")[0], now)


# ---------- 调度状态持久化 ----------

def _default_state() -> dict:
    return {"started_at": iso_now(), "cycles": 0, "errors": [], "done_slots": {},
            "eval_done": {}, "task_history": [], "last_results": {}, "attempts": {},
            "pid": None}


def load_state(state_path: str | Path | None = None,
               heartbeat_path: str | Path | None = None) -> dict:
    """启动恢复调度状态；旧版只有心跳文件时从心跳迁移 done_slots/eval_done。"""
    sp = Path(state_path) if state_path else STATE_PATH
    hp = Path(heartbeat_path) if heartbeat_path else HEARTBEAT
    state = _default_state()
    for src in (hp, sp):  # sp 后读覆盖 hp
        try:
            data = json.loads(src.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        for k in ("done_slots", "eval_done", "last_results", "attempts"):
            if isinstance(data.get(k), dict):
                state[k].update(data[k])
        if isinstance(data.get("errors"), list):
            state["errors"] = data["errors"][-MAX_ERRORS:]
        if isinstance(data.get("task_history"), list):
            state["task_history"] = data["task_history"][-MAX_HISTORY:]
    state["started_at"] = iso_now()
    return state


def persist_state(state: dict, state_path: str | Path | None = None) -> None:
    sp = Path(state_path) if state_path else STATE_PATH
    payload = {
        "schema_version": "1.0",
        "saved_at": iso_now(),
        "started_at": state.get("started_at"),
        "cycles": state.get("cycles", 0),
        "done_slots": state.get("done_slots") or {},
        "eval_done": state.get("eval_done") or {},
        "errors": (state.get("errors") or [])[-MAX_ERRORS:],
        "task_history": (state.get("task_history") or [])[-MAX_HISTORY:],
        "last_results": state.get("last_results") or {},
        "attempts": state.get("attempts") or {},
        "pid": state.get("pid"),
    }
    atomic_write_json(sp, payload)


# ---------- 非阻塞调度器 ----------

@dataclass
class _Task:
    key: str
    kind: str
    priority: int
    fn: Callable[[], object]
    timeout: float
    trade_date: str = ""
    sid: str = ""


@dataclass
class _Running:
    task: _Task
    future: Future | None
    started_mono: float
    started_at: str
    timing: dict = field(default_factory=dict)
    timeout_reported: bool = False


class DaemonScheduler:
    """主循环只调度不阻塞：到期任务进线程池，完成后收割结果并持久化幂等键。"""

    def __init__(self, state: dict, *, workers: int = 4, poll_seconds: float = 5.0,
                 maintenance_seconds: float = 5.0, max_attempts: int = 3,
                 heartbeat_path: str | Path | None = None,
                 state_path: str | Path | None = None,
                 runners: dict[str, Callable] | None = None,
                 clock: Callable[[], float] | None = None,
                 timeouts: dict[str, float] | None = None,
                 eval_after: str = "17:00",
                 daily_run_log: str | Path | None = None):
        self.state = state
        self.state.setdefault("errors", [])
        self.state.setdefault("done_slots", {})
        self.state.setdefault("eval_done", {})
        self.state.setdefault("task_history", [])
        self.state.setdefault("last_results", {})
        self.state.setdefault("attempts", {})
        self.workers = max(1, int(workers))
        self.poll_seconds = float(poll_seconds)
        self.maintenance_seconds = max(0.0, float(maintenance_seconds))
        self.max_attempts = max(1, int(max_attempts))
        self.heartbeat_path = Path(heartbeat_path) if heartbeat_path else HEARTBEAT
        self.state_path = Path(state_path) if state_path else STATE_PATH
        self.eval_after_min = _hm_to_minutes(eval_after)
        self.daily_run_log = (Path(daily_run_log) if daily_run_log
                              else BASE_DIR / "logs" / "scheduled_run.log")
        self.clock = clock or time.monotonic
        self.timeouts = dict(TASK_TIMEOUTS)
        if timeouts:
            self.timeouts.update(timeouts)
        self.runners = _default_runners()
        if runners:
            self.runners.update(runners)
        self._executor = ThreadPoolExecutor(max_workers=self.workers,
                                            thread_name_prefix="strategy-task")
        self._inflight: dict[str, _Running] = {}
        self._last_maint_dispatch: dict[str, float] = {}
        self._retry_at: dict[str, float] = {}
        self._closed = False

    def _eval_due(self, now: datetime, trade_date: str) -> bool:
        """收盘自评时机：默认 17:00 之后且当日日终任务已完成（避免用尚未入库的当日行情结算）；
        若到 18:00 日终仍未完成，则按超时兜底照常自评。"""
        mins = now.hour * 60 + now.minute
        if mins < self.eval_after_min:
            return False
        if mins >= 18 * 60:
            return True
        return _daily_run_state(trade_date, self.daily_run_log) == "done"

    # ---- 到期任务判定 ----
    def _build_due_tasks(self, now: datetime, mono: float) -> list[_Task]:
        tasks: list[_Task] = []
        trade_date = now.strftime("%Y-%m-%d")
        state = self.state
        if now.weekday() < 5:
            for sid in STRATEGY_IDS:
                key = f"{sid}:{trade_date}"
                if state["done_slots"].get(key) or key in self._inflight:
                    continue
                if not _due_slot(sid, now):
                    continue
                if int(state["attempts"].get(key, 0)) >= self.max_attempts:
                    continue
                if self._retry_at.get(key, 0.0) > mono:
                    continue
                as_of = now.isoformat(timespec="seconds")
                tasks.append(_Task(
                    key=key, kind="strategy", priority=0,
                    fn=(lambda s=sid, a=as_of, n=now:
                        self.runners["strategy"](s, trade_date, a, n)),
                    timeout=self.timeouts["strategy"], trade_date=trade_date, sid=sid))
            eval_key = f"self_eval:{trade_date}"
            if (self._eval_due(now, trade_date) and not state["eval_done"].get(trade_date)
                    and eval_key not in self._inflight
                    and int(state["attempts"].get(eval_key, 0)) < self.max_attempts
                    and self._retry_at.get(eval_key, 0.0) <= mono):
                tasks.append(_Task(
                    key=eval_key, kind="self_eval", priority=1,
                    fn=(lambda d=trade_date, n=now: self.runners["self_eval"](d, n)),
                    timeout=self.timeouts["self_eval"], trade_date=trade_date))
        # 维护任务：低优先级；本 tick 有高优先级任务待派发时让位，但不被运行中的慢任务阻塞
        if not tasks:
            for kind in ("auto_match", "paper_trading"):
                if kind in self._inflight:
                    continue
                last = self._last_maint_dispatch.get(kind)
                if last is not None and (mono - last) < self.maintenance_seconds:
                    continue
                tasks.append(_Task(
                    key=kind, kind=kind, priority=2, fn=self.runners[kind],
                    timeout=self.timeouts[kind], trade_date=trade_date))
        tasks.sort(key=lambda t: (t.priority, t.key))
        return tasks

    # ---- 派发 / 收割 ----
    def _dispatch(self, task: _Task, mono: float) -> None:
        rt = _Running(task=task, future=None, started_mono=mono, started_at=iso_now())
        timing = rt.timing

        def _run():
            t0 = time.perf_counter()
            try:
                return task.fn()
            finally:
                timing["elapsed"] = time.perf_counter() - t0

        rt.future = self._executor.submit(_run)
        self._inflight[task.key] = rt
        if task.kind in ("strategy", "self_eval"):
            self.state["attempts"][task.key] = int(self.state["attempts"].get(task.key, 0)) + 1
        else:
            self._last_maint_dispatch[task.kind] = mono

    def _record_history(self, task: _Task, status: str, elapsed: float,
                        finished_at: str, error: str | None = None) -> None:
        hist = self.state["task_history"]
        rec = {"key": task.key, "kind": task.kind, "status": status,
               "duration_s": round(elapsed, 3), "finished_at": finished_at}
        if error:
            rec["error"] = error
        hist.append(rec)
        if len(hist) > MAX_HISTORY:
            del hist[:-MAX_HISTORY]

    def _on_success(self, task: _Task, result: object, elapsed: float) -> None:
        state = self.state
        now_iso = iso_now()
        if task.kind == "strategy":
            state["done_slots"][task.key] = now_iso
            state["last_results"][task.sid] = (result if isinstance(result, dict)
                                               else {"result": result})
        elif task.kind == "self_eval":
            state["eval_done"][task.trade_date] = now_iso
            score = result.get("system_score") if isinstance(result, dict) else None
            state["last_results"]["self_eval_score"] = score
            state["last_results"]["self_eval"] = {
                "trade_date": task.trade_date, "system_score": score,
                "report_path": (result.get("report_path") if isinstance(result, dict) else None)}
        else:
            state["last_results"][task.kind] = result
        state["attempts"].pop(task.key, None)
        self._retry_at.pop(task.key, None)
        self._record_history(task, "completed", elapsed, now_iso)

    def _on_failure(self, task: _Task, exc: BaseException, elapsed: float, mono: float) -> None:
        state = self.state
        err = f"{type(exc).__name__}: {exc}"
        state["errors"].append({
            "ts": iso_now(), "task": task.key, "kind": task.kind,
            "error": "".join(traceback.format_exception(type(exc), exc, exc.__traceback__, limit=3)),
        })
        state["errors"] = state["errors"][-MAX_ERRORS:]
        if task.kind in ("strategy", "self_eval"):
            self._retry_at[task.key] = mono + max(1.0, min(self.poll_seconds, 5.0))
        self._record_history(task, "failed", elapsed, iso_now(), error=err)

    def _reap(self, mono: float) -> None:
        for key in list(self._inflight.keys()):
            rt = self._inflight[key]
            if not rt.future.done():
                continue
            self._inflight.pop(key)
            elapsed = round(max(0.0, float(rt.timing.get("elapsed",
                                                         mono - rt.started_mono))), 3)
            try:
                result = rt.future.result()
            except Exception as e:  # noqa: BLE001 — 单个任务失败不影响调度器
                self._on_failure(rt.task, e, elapsed, mono)
                continue
            self._on_success(rt.task, result, elapsed)

    def _check_timeouts(self, mono: float) -> list[str]:
        slow: list[str] = []
        for key, rt in self._inflight.items():
            elapsed = mono - rt.started_mono
            if elapsed > rt.task.timeout and not rt.timeout_reported:
                rt.timeout_reported = True
                self.state["errors"].append({
                    "ts": iso_now(), "task": key,
                    "error": (f"task_timeout: 已运行 {elapsed:.1f}s 超过阈值 {rt.task.timeout:.0f}s"
                              "（任务仍在后台执行，不重复派发）"),
                })
                self.state["errors"] = self.state["errors"][-MAX_ERRORS:]
            if rt.timeout_reported:
                slow.append(key)
        return slow

    # ---- 单次调度 tick（非阻塞） ----
    def tick(self, now: datetime) -> dict:
        tick0 = self.clock()
        mono = self.clock()
        self.state["cycles"] = int(self.state.get("cycles", 0)) + 1
        self._reap(mono)
        slow = self._check_timeouts(mono)
        due = self._build_due_tasks(now, mono)
        dispatched: list[str] = []
        for task in due:
            if len(self._inflight) >= self.workers:
                break
            self._dispatch(task, mono)
            dispatched.append(task.key)
        queued = [t.key for t in due if t.key not in dispatched and t.key not in self._inflight]
        detail = dict(self.state.get("last_results") or {})
        detail["scheduler"] = {
            "workers": self.workers,
            "in_flight": [{"key": k, "kind": rt.task.kind,
                           "elapsed_s": round(max(0.0, mono - rt.started_mono), 1)}
                          for k, rt in self._inflight.items()],
            "dispatched": dispatched,
            "queued": queued,
            "slow_tasks": slow,
            "last_tick_ms": round((self.clock() - tick0) * 1000, 2),
            "maintenance_seconds": self.maintenance_seconds,
            "state_path": str(self.state_path),
        }
        _heartbeat(self.state, "tick", detail, path=self.heartbeat_path)
        persist_state(self.state, self.state_path)
        return detail

    def close(self, wait: bool = False) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._executor.shutdown(wait=wait, cancel_futures=not wait)
        except TypeError:  # 兼容旧 Python
            self._executor.shutdown(wait=wait)


# ---------- 入口 ----------

def main() -> int:
    ap = argparse.ArgumentParser(description="竞价/尾盘策略常驻调度器（非阻塞任务调度）")
    ap.add_argument("--duration-hours", type=float, default=0, help="运行时长久（0=永久）")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--now", default=None, help="仅测试/演练时指定当前时间")
    ap.add_argument("--allow-out-of-window", action="store_true")
    ap.add_argument("--poll-seconds", type=float, default=5.0)
    ap.add_argument("--workers", type=int, default=4, help="工作线程池大小（慢任务互不阻塞）")
    ap.add_argument("--maintenance-seconds", type=float, default=5.0,
                    help="自动匹配/纸面交易维护任务的最小调度间隔（秒）")
    ap.add_argument("--max-attempts", type=int, default=3, help="策略槽位/自评失败后的最大尝试次数")
    ap.add_argument("--eval-after", default="17:00",
                    help="收盘自评最早触发时刻 HH:MM（默认 17:00，待 16:15 日终任务完成后再结算）")
    ap.add_argument("--state-path", default=None,
                    help="调度状态持久化文件（默认 data/state/strategy_daemon_state.json）")
    args = ap.parse_args()
    start = time.monotonic()
    simulated = _parse_now(args.now) if args.now else None

    # 演练/单轮模式保持同步串行语义，使用全新内存状态，避免被历史 done_slots 跳过
    if args.once:
        state = _default_state()
        if args.allow_out_of_window and simulated:
            trade_date = simulated.strftime("%Y-%m-%d")
            for sid in STRATEGY_IDS:
                try:
                    summary = collect_snapshot(
                        sid, trade_date=trade_date, as_of=simulated.isoformat(timespec="seconds"),
                        allow_out_of_window=True, now=simulated)
                    plan = runner.run_strategy(
                        sid, snapshots=summary["rows"], trade_date=trade_date,
                        as_of=simulated.isoformat(timespec="seconds"),
                        requested_count=int(summary.get("requested") or len(summary["rows"])),
                        session_phase=summary.get("session_phase", "offline_simulation"),
                        snapshot_source=summary.get("source", "offline_sim"))
                    state.setdefault("last_results", {})[sid] = {
                        "status": plan.get("status"), "candidates": len(plan.get("candidates") or []),
                        "matched_amount": (plan.get("matching") or {}).get("total_matched_amount")}
                except Exception as e:
                    state.setdefault("errors", []).append({"ts": iso_now(), "error": str(e)})
            try:
                state["auto_match"] = matcher.ensure_auto_match()
            except Exception as e:
                state.setdefault("errors", []).append({"ts": iso_now(), "error": f"auto_match: {e}"})
            try:
                state["paper_trading"] = paper_broker.auto_run()
            except Exception as e:
                state.setdefault("errors", []).append({"ts": iso_now(), "error": f"paper_trading: {e}"})
            rep = self_eval.run_daily_self_eval(trade_date, now=simulated)
            _heartbeat(state, "once_run", {"system_score": rep.get("system_score"),
                                           "results": state.get("last_results")})
            print(json.dumps({"results": state.get("last_results"),
                              "system_score": rep.get("system_score")},
                             ensure_ascii=False, indent=2))
            return 0
        now = simulated if simulated else now_cn()
        state["cycles"] += 1
        res = run_cycle(state, now, allow_out_of_window=False)
        try:
            res["auto_match"] = matcher.ensure_auto_match()
        except Exception as e:
            state.setdefault("errors", []).append({"ts": iso_now(), "error": f"auto_match: {e}"})
            res["auto_match"] = {"error": f"{type(e).__name__}: {e}"}
        try:
            res["paper_trading"] = paper_broker.auto_run()
        except Exception as e:
            state.setdefault("errors", []).append({"ts": iso_now(), "error": f"paper_trading: {e}"})
            res["paper_trading"] = {"error": f"{type(e).__name__}: {e}"}
        if now.weekday() < 5 and now.hour >= 15 and now.strftime("%Y-%m-%d") not in state.get(
                "eval_done", {}):
            try:
                rep = self_eval.run_daily_self_eval(now.strftime("%Y-%m-%d"), now=now)
                state.setdefault("eval_done", {})[now.strftime("%Y-%m-%d")] = iso_now()
                res["self_eval_score"] = rep.get("system_score")
            except Exception as e:
                state.setdefault("errors", []).append({"ts": iso_now(), "error": str(e)})
        _heartbeat(state, "cycle", res)
        print(json.dumps({"cycle": state["cycles"], "results": res}, ensure_ascii=False, indent=2))
        return 0

    state_path = Path(args.state_path) if args.state_path else STATE_PATH
    state = load_state(state_path=state_path)
    state["pid"] = os.getpid()
    sched = DaemonScheduler(
        state, workers=args.workers, poll_seconds=args.poll_seconds,
        maintenance_seconds=args.maintenance_seconds, max_attempts=args.max_attempts,
        heartbeat_path=HEARTBEAT, state_path=state_path, eval_after=args.eval_after)
    try:
        while True:
            now = simulated if simulated else now_cn()
            sched.tick(now)
            if args.duration_hours and (time.monotonic() - start) >= args.duration_hours * 3600:
                break
            time.sleep(max(0.05, args.poll_seconds))
    except KeyboardInterrupt:
        pass
    finally:
        sched.close(wait=True)
    print(json.dumps({"finished_at": iso_now(), "cycles": state.get("cycles"),
                      "errors": len(state.get("errors", []))}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
