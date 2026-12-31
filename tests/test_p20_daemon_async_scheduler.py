"""
test_p20_daemon_async_scheduler.py — 调度器非阻塞改造：
慢任务不阻塞主循环/维护任务、单飞防重入、状态持久化重启不重跑、失败重试上限、超时告警、收盘自评幂等。
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from scripts import strategy_daemon  # noqa: E402

CN = timezone(timedelta(hours=8))
AUCTION_KEY = "auction_momentum:2026-12-29"


def _now(h: int, m: int, s: int, day: int = 29) -> datetime:
    # 2026-12-29 为周二（交易日）
    return datetime(2026, 12, day, h, m, s, tzinfo=CN)


def _wait_until(pred, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


class SchedulerAsyncTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.hb = self.root / "heartbeat.json"
        self.sp = self.root / "state.json"
        self._schedulers = []

    def tearDown(self):
        for s in self._schedulers:
            s.close(wait=True)
        self._tmp.cleanup()

    def _make(self, runners=None, **kwargs):
        state = kwargs.pop("state", None) or strategy_daemon._default_state()
        sched = strategy_daemon.DaemonScheduler(
            state, heartbeat_path=self.hb, state_path=self.sp, runners=runners, **kwargs)
        self._schedulers.append(sched)
        return sched

    def _noop_runners(self, calls=None):
        calls = calls if calls is not None else {}

        def strat(sid, td, as_of, now):
            calls.setdefault("strategy", []).append(sid)
            return {"status": "ok", "candidates": 2, "coverage": 1.0}

        return {
            "strategy": strat,
            "auto_match": lambda: (calls.__setitem__("auto_match", calls.get("auto_match", 0) + 1)
                                   or {"changed": False}),
            "paper_trading": lambda: (calls.__setitem__("paper_trading",
                                                        calls.get("paper_trading", 0) + 1)
                                      or {"changed": False}),
            "self_eval": lambda td, n: {"system_score": 88.5, "report_path": "x.md"},
        }, calls

    # ---- P20-1: 慢策略任务不阻塞主循环，也不阻塞维护任务 ----
    def test_slow_strategy_does_not_block_tick_or_maintenance(self):
        gate = threading.Event()
        calls = {}

        def slow_strat(sid, td, as_of, now):
            calls.setdefault("strategy", []).append(sid)
            gate.wait(3.0)
            return {"status": "ok", "candidates": 2, "coverage": 1.0}

        runners, calls = self._noop_runners(calls)
        runners["strategy"] = slow_strat
        sched = self._make(runners, workers=4, poll_seconds=0.05, maintenance_seconds=5.0)

        t0 = time.monotonic()
        d1 = sched.tick(_now(9, 25, 5))
        self.assertLess(time.monotonic() - t0, 0.5, "tick 不应等待慢任务完成")
        self.assertEqual(d1["scheduler"]["dispatched"], [AUCTION_KEY])
        self.assertNotIn("auto_match", d1["scheduler"]["dispatched"])  # 高优先级任务在场时维护任务让位
        self.assertEqual([x["key"] for x in d1["scheduler"]["in_flight"]], [AUCTION_KEY])

        # 慢任务仍在执行：第二个 tick 依然立即返回，且自动匹配/纸面交易照常派发（不再排队等策略）
        t1 = time.monotonic()
        d2 = sched.tick(_now(9, 25, 8))
        self.assertLess(time.monotonic() - t1, 0.5)
        self.assertIn("auto_match", d2["scheduler"]["dispatched"])
        self.assertIn("paper_trading", d2["scheduler"]["dispatched"])
        self.assertEqual(calls["strategy"], ["auction_momentum"], "运行中不允许重复派发")

        # 下一个 tick 收割维护任务结果
        self.assertTrue(_wait_until(lambda: sched.tick(_now(9, 25, 10)) is not None))
        for _ in range(100):
            if "auto_match" in sched.state["last_results"]:
                break
            time.sleep(0.01)
            sched.tick(_now(9, 25, 11))
        self.assertIn("auto_match", sched.state["last_results"])
        self.assertIn("paper_trading", sched.state["last_results"])
        self.assertEqual(len(calls["strategy"]), 1, "慢任务未结束前不得重复派发")

        # 放行慢任务：收割后记录 done_slots 与结果，后续不再执行
        gate.set()
        ok = _wait_until(lambda: (sched.tick(_now(9, 25, 20)), AUCTION_KEY in
                                  sched.state["done_slots"])[1], timeout=5.0)
        self.assertTrue(ok)
        sched.tick(_now(9, 25, 25))
        self.assertEqual(calls["strategy"], ["auction_momentum"])
        self.assertEqual(sched.state["last_results"]["auction_momentum"]["candidates"], 2)
        hist = sched.state["task_history"]
        rec = [h for h in hist if h["key"] == AUCTION_KEY]
        self.assertTrue(rec and rec[-1]["status"] == "completed")

    # ---- P20-2: 状态持久化 + 重启恢复：同交易日槽位不重跑 ----
    def test_state_persisted_and_restored_prevents_rerun(self):
        runners, calls = self._noop_runners()
        sched = self._make(runners, workers=4, poll_seconds=0.05, maintenance_seconds=5.0)
        sched.tick(_now(9, 25, 5))
        self.assertTrue(_wait_until(
            lambda: (sched.tick(_now(9, 25, 6)), AUCTION_KEY in sched.state["done_slots"])[1]))
        self.assertTrue(self.sp.exists(), "调度状态文件应落盘")
        saved = json.loads(self.sp.read_text(encoding="utf-8"))
        self.assertIn(AUCTION_KEY, saved["done_slots"])
        self.assertEqual(calls["strategy"], ["auction_momentum"])

        # 模拟进程重启：从磁盘恢复状态，同一交易日同一槽位不再执行
        restored = strategy_daemon.load_state(state_path=self.sp, heartbeat_path=self.hb)
        self.assertIn(AUCTION_KEY, restored["done_slots"])
        runners2, calls2 = self._noop_runners()
        sched2 = self._make(runners2, workers=4, poll_seconds=0.05, maintenance_seconds=5.0,
                            state=restored)
        d = sched2.tick(_now(9, 25, 5))
        self.assertEqual(calls2.get("strategy", []), [], "重启后已完成的槽位不得重跑")
        self.assertNotIn(AUCTION_KEY, d["scheduler"]["dispatched"])
        self.assertFalse(any(x["kind"] == "strategy" for x in d["scheduler"]["in_flight"]))

    # ---- P20-3: 旧版只有心跳文件时的状态迁移 ----
    def test_load_state_migrates_from_legacy_heartbeat(self):
        self.hb.write_text(json.dumps({
            "cycles": 110, "errors": [],
            "eval_done": {"2026-12-29": "2026-12-29T22:14:28+08:00"},
            "last_results": {"self_eval_score": 86.3},
        }, ensure_ascii=False), encoding="utf-8")
        restored = strategy_daemon.load_state(state_path=self.sp, heartbeat_path=self.hb)
        self.assertIn("2026-12-29", restored["eval_done"])
        self.assertEqual(restored["last_results"].get("self_eval_score"), 86.3)

    # ---- P20-4: 失败记录错误并按上限重试，不会无限打转 ----
    def test_failure_retries_capped_by_max_attempts(self):
        calls = []
        t = [1000.0]

        def boom(sid, td, as_of, now):
            calls.append(sid)
            raise RuntimeError("采集失败")

        def fast_ok():
            return {"changed": False}

        runners = {"strategy": boom, "auto_match": fast_ok, "paper_trading": fast_ok,
                   "self_eval": lambda td, n: {"system_score": 0.0}}
        sched = self._make(runners, workers=4, poll_seconds=0.05, maintenance_seconds=5.0,
                           max_attempts=3, clock=lambda: t[0])

        for attempt, ts in enumerate((1000.0, 1012.0, 1024.0), start=1):
            t[0] = ts
            sched.tick(_now(9, 25, 5))
            self.assertEqual(len(calls), attempt)
            self.assertTrue(_wait_until(
                lambda: sched._inflight[AUCTION_KEY].future.done() if AUCTION_KEY in sched._inflight
                else True))
            t[0] = ts + 2.0
            sched.tick(_now(9, 25, 6))  # 收割失败，记录错误
        self.assertFalse(sched.state["done_slots"].get(AUCTION_KEY))
        self.assertEqual(len(calls), 3)
        errs = [e for e in sched.state["errors"] if e.get("task") == AUCTION_KEY]
        self.assertEqual(len(errs), 3)
        self.assertIn("采集失败", errs[-1]["error"])
        # 达到上限后不再派发
        t[0] = 1100.0
        d = sched.tick(_now(9, 25, 7))
        self.assertNotIn(AUCTION_KEY, d["scheduler"]["dispatched"])
        self.assertEqual(len(calls), 3)
        hist = [h for h in sched.state["task_history"] if h["key"] == AUCTION_KEY]
        self.assertEqual(len(hist), 3)
        self.assertTrue(all(h["status"] == "failed" for h in hist))

    # ---- P20-5: 收盘自评 15:00 后每天只执行一次 ----
    def test_self_eval_runs_once_after_close(self):
        eval_calls = []
        runners, calls = self._noop_runners()
        runners["self_eval"] = lambda td, n: (eval_calls.append(td)
                                             or {"system_score": 88.5, "report_path": "r.md"})
        sched = self._make(runners, workers=4, poll_seconds=0.05, maintenance_seconds=5.0)

        sched.tick(_now(16, 59, 0))
        self.assertEqual(eval_calls, [], "17:00 前不得触发收盘自评（等待日终行情入库）")

        sched.tick(_now(17, 0, 30))
        self.assertTrue(_wait_until(
            lambda: (sched.tick(_now(17, 0, 35)), "2026-12-29" in sched.state["eval_done"])[1]))
        self.assertEqual(eval_calls, ["2026-12-29"])
        self.assertEqual(sched.state["last_results"].get("self_eval_score"), 88.5)

        sched.tick(_now(17, 1, 0))
        time.sleep(0.05)
        sched.tick(_now(17, 1, 5))
        self.assertEqual(eval_calls, ["2026-12-29"], "当天自评已完成，不得重复执行")

    # ---- P20-6: 超时仅告警，不重复派发 ----
    def test_timeout_reported_without_duplicate_dispatch(self):
        gate = threading.Event()
        calls = []
        t = [500.0]

        def slow(sid, td, as_of, now):
            calls.append(sid)
            gate.wait(3.0)
            return {"status": "ok", "candidates": 1, "coverage": 1.0}

        runners, _ = self._noop_runners()
        runners["strategy"] = slow
        sched = self._make(runners, workers=4, poll_seconds=0.05, maintenance_seconds=5.0,
                           clock=lambda: t[0], timeouts={"strategy": 2.0})
        sched.tick(_now(9, 25, 5))
        self.assertEqual(calls, ["auction_momentum"])

        t[0] = 503.0  # 超过 2s 阈值
        d = sched.tick(_now(9, 25, 8))
        self.assertIn(AUCTION_KEY, d["scheduler"]["slow_tasks"])
        self.assertTrue(any("task_timeout" in e.get("error", "")
                            for e in sched.state["errors"] if e.get("task") == AUCTION_KEY))
        self.assertEqual(calls, ["auction_momentum"], "超时任务仍在后台，不得重复派发")
        self.assertIn(AUCTION_KEY, sched._inflight)

        gate.set()
        self.assertTrue(_wait_until(lambda: sched._inflight[AUCTION_KEY].future.done()
                                    if AUCTION_KEY in sched._inflight else True))
        t[0] = 505.0
        sched.tick(_now(9, 25, 12))
        self.assertIn(AUCTION_KEY, sched.state["done_slots"])
        self.assertEqual(calls, ["auction_momentum"])


if __name__ == "__main__":
    unittest.main()
