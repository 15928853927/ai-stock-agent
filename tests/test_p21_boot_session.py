"""
test_p21_boot_session.py — 开机自动会话脚本：
交易日/时间窗判定、日终任务完成标记识别、daemon 剩余运行时长、单实例锁、dry-run 报告（非交易日/登录用户保护）。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from scripts import boot_auto_session as boot  # noqa: E402

CN = timezone(timedelta(hours=8))


def _dt(s: str) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=CN)


class BootSessionTest(unittest.TestCase):
    def test_decide_session_boundaries(self):
        start, end = "09:15", "15:25"
        self.assertEqual(boot.decide_session(False, _dt("2026-12-30T10:00:00"), start, end),
                         "skip_non_trading")
        self.assertEqual(boot.decide_session(True, _dt("2026-12-30T09:14:59"), start, end),
                         "wait_until_start")
        self.assertEqual(boot.decide_session(True, _dt("2026-12-30T09:15:00"), start, end),
                         "run")
        self.assertEqual(boot.decide_session(True, _dt("2026-12-30T15:24:59"), start, end),
                         "run")
        self.assertEqual(boot.decide_session(True, _dt("2026-12-30T15:25:00"), start, end),
                         "skip_after_session")
        self.assertEqual(boot.decide_session(True, _dt("2026-12-30T15:30:00"), start, end),
                         "skip_after_session")

    def test_daily_run_done_markers(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "scheduled_run.log"
            self.assertFalse(boot.daily_run_done(log, "2026-12-30"))  # 文件不存在
            log.write_text(
                "[2026-12-29T15:45:57] 自动运行完成\n"
                "[2026-12-30T15:10:01] 开始自动运行 (2026-12-30 15:10:01)\n"
                "[2026-12-30T15:40:00] 自动运行完成\n",
                encoding="utf-8")
            self.assertTrue(boot.daily_run_done(log, "2026-12-30"))
            self.assertTrue(boot.daily_run_done(log, "2026-12-29"))
            self.assertFalse(boot.daily_run_done(log, "2026-12-31"))

            log.write_text("[2026-12-30T15:10:01] 开始自动运行\n", encoding="utf-8")
            self.assertFalse(boot.daily_run_done(log, "2026-12-30"))
            log.write_text("[2026-12-30T15:12:00] main.py 执行失败, 终止本次自动运行\n",
                           encoding="utf-8")
            self.assertTrue(boot.daily_run_done(log, "2026-12-30"))
            log.write_text("[2026-12-30T15:10:00] 2026-12-30 非交易日, 跳过自动运行\n",
                           encoding="utf-8")
            self.assertTrue(boot.daily_run_done(log, "2026-12-30"))
            log.write_text("[2026-12-30T15:50:00] 自动运行完成但存在失败步骤: tdx_etl\n",
                           encoding="utf-8")
            self.assertTrue(boot.daily_run_done(log, "2026-12-30"))

    def test_daemon_remaining_hours(self):
        self.assertAlmostEqual(
            boot.daemon_remaining_hours(_dt("2026-12-30T14:25:00"), "15:25"), 1.0, places=3)
        self.assertAlmostEqual(
            boot.daemon_remaining_hours(_dt("2026-12-30T09:15:00"), "15:25"), 6 + 10 / 60, places=3)
        self.assertGreaterEqual(
            boot.daemon_remaining_hours(_dt("2026-12-30T15:24:59"), "15:25"), 0.02)

    def test_instance_lock_blocks_second_instance(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "boot_session.lock"
            a = boot.InstanceLock(p)
            b = boot.InstanceLock(p)
            self.assertTrue(a.acquire())
            try:
                self.assertFalse(b.acquire(), "同一锁文件不允许第二个实例获取")
            finally:
                a.release()
            self.assertTrue(b.acquire())
            b.release()

    def test_dry_run_report_trading_day_and_user_guard(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "scheduled_run.log"
            log.write_text("[2026-12-30T15:40:00] 自动运行完成\n", encoding="utf-8")
            now = _dt("2026-12-30T09:20:00")
            rep = boot.dry_run_report(now, daily_log=log, auto_off="shutdown",
                                      user_lookup=lambda: "")
            self.assertTrue(rep["trading_day"])
            self.assertEqual(rep["plan"], "run")
            self.assertTrue(rep["daily_run_done_today"])
            self.assertTrue(rep["would_auto_off"])
            self.assertGreater(rep["daemon_remaining_hours"], 6.0)

            rep_user = boot.dry_run_report(now, daily_log=log, auto_off="shutdown",
                                           user_lookup=lambda: "Administrator")
            self.assertFalse(rep_user["would_auto_off"], "有控制台登录用户时不得自动关机")

            rep_none = boot.dry_run_report(now, daily_log=log, auto_off="none",
                                           user_lookup=lambda: "")
            self.assertFalse(rep_none["would_auto_off"])

            # 08:00 开机 → 先等待 09:15
            rep_wait = boot.dry_run_report(_dt("2026-12-30T08:00:00"), daily_log=log,
                                           user_lookup=lambda: "")
            self.assertEqual(rep_wait["plan"], "wait_until_start")
            self.assertFalse(rep_wait["would_auto_off"])

            # 18:30 开机（手动开机/已过 18:00 会话截止）→ 跳过
            rep_late = boot.dry_run_report(_dt("2026-12-30T18:30:00"), daily_log=log,
                                           user_lookup=lambda: "")
            self.assertEqual(rep_late["plan"], "skip_after_session")
            self.assertFalse(rep_late["would_auto_off"])

    def test_dry_run_report_non_trading_day(self):
        # 2026-12-27 周日、2027-01-01 元旦休市
        for s in ("2026-12-27T10:00:00", "2027-01-01T10:00:00"):
            rep = boot.dry_run_report(_dt(s), user_lookup=lambda: "")
            self.assertFalse(rep["trading_day"])
            self.assertEqual(rep["plan"], "skip_non_trading")
            self.assertFalse(rep["would_auto_off"], "非交易日不得启动也不得自动关机")

    def test_daemon_heartbeat_fresh(self):
        with tempfile.TemporaryDirectory() as d:
            hb = Path(d) / "hb.json"
            now = _dt("2026-12-30T09:20:00")
            self.assertFalse(boot.daemon_heartbeat_fresh(now, hb), "无心跳文件视为无存活调度器")
            hb.write_text(json.dumps({"last_heartbeat": "2026-12-30T09:19:50+08:00"}),
                          encoding="utf-8")
            self.assertTrue(boot.daemon_heartbeat_fresh(now, hb, max_age_seconds=30))
            self.assertFalse(boot.daemon_heartbeat_fresh(now, hb, max_age_seconds=5))
            hb.write_text(json.dumps({"last_heartbeat": "2026-12-30T05:00:00+08:00"}),
                          encoding="utf-8")
            self.assertFalse(boot.daemon_heartbeat_fresh(now, hb), "休眠/停机后的旧心跳不算存活")
            # 心跳新鲜但 PID 已不存在（异常重启/进程崩溃残留）→ 不得误判为存活
            hb.write_text(json.dumps({"last_heartbeat": "2026-12-30T09:19:50+08:00",
                                      "pid": os.getpid()}), encoding="utf-8")
            self.assertTrue(boot.daemon_heartbeat_fresh(now, hb))
            hb.write_text(json.dumps({"last_heartbeat": "2026-12-30T09:19:50+08:00",
                                      "pid": 2147480000}), encoding="utf-8")
            self.assertFalse(boot.daemon_heartbeat_fresh(now, hb), "心跳新鲜但 PID 不存在不算存活")


if __name__ == "__main__":
    unittest.main()
