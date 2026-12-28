"""P3 生产加固测试：数据安全、交易日历、日终超时、日志轮转、健康检查、前端服务安全与并发。"""
from __future__ import annotations

import http.client
import importlib.util
import json
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))
sys.path.insert(0, str(BASE_DIR / "scripts"))

from src import observability  # noqa: E402
from src.data import tdx_etl  # noqa: E402
import daily_run  # noqa: E402


def _load_serve_module():
    path = BASE_DIR / "frontend" / "serve.py"
    spec = importlib.util.spec_from_file_location("frontend_serve_test", str(path))
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _make_day(path: Path, rows: list[tuple]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    buf = b"".join(
        struct.pack("<IIIIIfII", date, int(o * 100), int(h * 100), int(l * 100),
                    int(c * 100), amt, vol, 0)
        for date, o, h, l, c, amt, vol in rows
    )
    path.write_bytes(buf)


class TestTdxEtlDataSafety(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_rebuild_preserves_daily_adj(self):
        vip = self.tmp / "vipdoc"
        _make_day(vip / "sh" / "lday" / "sh600001.day",
                  [(20240102, 10.0, 10.5, 9.9, 10.2, 1e8, 100000),
                   (20240103, 10.2, 10.6, 10.1, 10.4, 1.1e8, 110000)])
        db = self.tmp / "tdx.db"
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE daily_adj (code TEXT, trade_date TEXT, close REAL, source TEXT)")
        conn.execute("INSERT INTO daily_adj VALUES ('sh600001','2024-01-02',10.25,'test')")
        conn.execute("CREATE TABLE daily (old_col TEXT)")
        conn.execute("INSERT INTO daily VALUES ('legacy')")
        conn.commit()
        conn.close()

        stats = tdx_etl.build(vip, db, self.tmp)
        conn = sqlite3.connect(db)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertEqual(conn.execute("SELECT * FROM daily_adj").fetchall(),
                         [("sh600001", "2024-01-02", 10.25, "test")])
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM daily").fetchone()[0], 2)
        self.assertNotIn("old_col", [r[1] for r in conn.execute("PRAGMA table_info(daily)")])
        self.assertTrue({"daily", "symbols", "trading_calendar", "daily_adj"} <= tables)
        conn.close()
        self.assertEqual(stats["rows"], 2)
        self.assertFalse(list(self.tmp.glob("*.building*")))
        self.assertTrue((self.tmp / "quality_report.json").exists())

    def test_replace_rollback_keeps_old_tables(self):
        target = self.tmp / "tdx.db"
        conn = sqlite3.connect(target)
        conn.execute("CREATE TABLE daily (v TEXT)")
        conn.execute("INSERT INTO daily VALUES ('old')")
        conn.execute("CREATE TABLE daily_adj (v TEXT)")
        conn.execute("INSERT INTO daily_adj VALUES ('keep')")
        conn.commit()
        conn.close()
        # stage 表结构与 main 不兼容 -> 复制阶段失败应回滚
        stage = self.tmp / "stage.db"
        conn = sqlite3.connect(stage)
        conn.execute("CREATE TABLE daily (only_one_col TEXT)")
        conn.execute("INSERT INTO daily VALUES ('x')")
        conn.execute("CREATE TABLE trading_calendar (trade_date TEXT PRIMARY KEY)")
        conn.execute("CREATE TABLE symbols (code TEXT PRIMARY KEY)")
        conn.commit()
        conn.close()
        with self.assertRaises(sqlite3.Error):
            tdx_etl._replace_base_tables(stage, target)
        conn = sqlite3.connect(target)
        self.assertEqual(conn.execute("SELECT v FROM daily").fetchall(), [("old",)])
        self.assertEqual(conn.execute("SELECT v FROM daily_adj").fetchall(), [("keep",)])
        conn.close()


class TestSchedulerCalendar(unittest.TestCase):
    def setUp(self):
        from src import scheduler
        self.scheduler = scheduler
        self.tmp = Path(tempfile.mkdtemp())
        self.orig_cfg = scheduler.HOLIDAY_CONFIG
        self.orig_cache = dict(scheduler._holiday_cache)
        self.orig_warned = set(scheduler._unknown_year_warned)

    def tearDown(self):
        self.scheduler.HOLIDAY_CONFIG = self.orig_cfg
        self.scheduler._holiday_cache = self.orig_cache
        self.scheduler._unknown_year_warned = self.orig_warned
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_config_driven_holidays(self):
        cfg = self.tmp / "holidays.json"
        cfg.write_text(json.dumps({"holidays": {
            "2027": ["2027-01-01", "2027-02-08"]}}), encoding="utf-8")
        self.scheduler.HOLIDAY_CONFIG = cfg
        self.scheduler._holiday_cache["mtime"] = None
        self.assertEqual(self.scheduler.configured_holiday_years(), {"2027"})
        self.assertFalse(self.scheduler.is_trading_day(datetime(2027, 1, 1)))
        self.assertFalse(self.scheduler.is_trading_day(datetime(2027, 2, 8)))
        self.assertTrue(self.scheduler.is_trading_day(datetime(2027, 2, 9)))  # 周二
        self.assertFalse(self.scheduler.is_trading_day(datetime(2027, 2, 13)))  # 周六

    def test_unknown_year_warns_once(self):
        cfg = self.tmp / "holidays.json"
        cfg.write_text(json.dumps({"holidays": {"2026": ["2026-01-01"]}}), encoding="utf-8")
        self.scheduler.HOLIDAY_CONFIG = cfg
        self.scheduler._holiday_cache["mtime"] = None
        msgs: list[str] = []
        orig_log = self.scheduler._log
        self.scheduler._log = msgs.append
        try:
            self.assertTrue(self.scheduler.is_trading_day(datetime(2031, 3, 3)))
            self.assertTrue(self.scheduler.is_trading_day(datetime(2031, 3, 4)))
        finally:
            self.scheduler._log = orig_log
        self.assertEqual(len([m for m in msgs if "未配置 2031" in m]), 1)

    def test_repo_config_covers_2026(self):
        self.assertIn("2026", self.scheduler.configured_holiday_years())
        self.assertFalse(self.scheduler.is_trading_day(datetime(2026, 10, 1)))


class TestDailyRunResilience(unittest.TestCase):
    def test_timeout_and_failure(self):
        logs: list[str] = []
        t0 = time.time()
        ok = daily_run._run_cmd(
            [sys.executable, "-c", "import time; time.sleep(5)"],
            "slow", timeout=0.5, log_fn=logs.append)
        self.assertFalse(ok)
        self.assertLess(time.time() - t0, 4.0)
        self.assertTrue(any("TIMEOUT" in m for m in logs))

    def test_success_and_nonzero_exit(self):
        logs: list[str] = []
        ok = daily_run._run_cmd([sys.executable, "-c", "print('hello')"],
                                "ok", timeout=10, log_fn=logs.append)
        self.assertTrue(ok)
        self.assertTrue(any("hello" in m for m in logs))
        bad = daily_run._run_cmd([sys.executable, "-c", "import sys; print('err', file=sys.stderr); sys.exit(3)"],
                                 "bad", timeout=10, log_fn=logs.append)
        self.assertFalse(bad)
        self.assertTrue(any("FAILED" in m and "exit=3" in m for m in logs))
        missing = daily_run._run_cmd([str(Path(tempfile.gettempdir()) / "no_such_exe_xyz.exe")],
                                     "missing", timeout=5, log_fn=logs.append)
        self.assertFalse(missing)
        self.assertTrue(any("ERROR" in m for m in logs))


class TestObservability(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_log_rotation(self):
        p = self.tmp / "test.log"
        observability.append_log(p, "a" * 100, max_bytes=50, backups=2)
        self.assertTrue(p.exists())
        observability.append_log(p, "b" * 100, max_bytes=50, backups=2)
        self.assertTrue((self.tmp / "test.log.1").exists())
        observability.append_log(p, "c" * 100, max_bytes=50, backups=1)
        self.assertFalse((self.tmp / "test.log.2").exists())
        self.assertIn("c" * 20, p.read_text(encoding="utf-8"))

    def test_load_holiday_config(self):
        cfg = self.tmp / "h.json"
        cfg.write_text(json.dumps({"holidays": {"2027": ["2027-01-01"]}}), encoding="utf-8")
        dates, years = observability.load_holiday_config(cfg)
        self.assertEqual(dates, {"2027-01-01"})
        self.assertEqual(years, {"2027"})
        dates2, years2 = observability.load_holiday_config(self.tmp / "missing.json")
        self.assertEqual((dates2, years2), (set(), set()))

    def _make_dbs(self, base: Path) -> None:
        (base / "data" / "tdx").mkdir(parents=True, exist_ok=True)
        (base / "data" / "research").mkdir(parents=True, exist_ok=True)
        (base / "data" / "output").mkdir(parents=True, exist_ok=True)
        (base / "config").mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(base / "data" / "tdx" / "tdx.db")
        conn.executescript("""
            CREATE TABLE daily (code TEXT, trade_date TEXT);
            CREATE TABLE daily_adj (code TEXT, trade_date TEXT);
            INSERT INTO daily VALUES ('sh600001','2026-12-25');
            INSERT INTO daily_adj VALUES ('sh600001','2026-12-25');
        """)
        conn.commit(); conn.close()
        conn = sqlite3.connect(base / "data" / "research" / "research.db")
        conn.execute("CREATE TABLE financials (code TEXT, report_date TEXT, announce_date TEXT)")
        conn.execute("INSERT INTO financials VALUES ('sh600001','2026-09-30','2026-10-28')")
        conn.commit(); conn.close()
        (base / "data" / "output" / "rebalance_plan.json").write_text("{}", encoding="utf-8")
        (base / "config" / "market_holidays.json").write_text(
            json.dumps({"holidays": {"2026": ["2026-10-01"]}}), encoding="utf-8")

    def test_health_snapshot_ok_and_degraded(self):
        self._make_dbs(self.tmp)
        snap = observability.health_snapshot(self.tmp, now=datetime(2026, 12, 28, 15, 0))
        self.assertIn(snap["status"], ("ok", "degraded"))
        self.assertEqual(snap["checks"]["tdx_db"]["latest_adj"], "2026-12-25")
        self.assertEqual(snap["checks"]["research_db"]["latest_announce"], "2026-10-28")
        self.assertTrue(snap["checks"]["calendar"]["current_year_configured"])
        for w in ("tdx_db_missing", "research_db_missing", "holiday_year_unconfigured"):
            self.assertNotIn(w, snap["warnings"])
        # 缺失研报库 + 陈旧产物 -> degraded 且给出明确告警
        (self.tmp / "data" / "research" / "research.db").unlink()
        snap2 = observability.health_snapshot(self.tmp, now=datetime(2027, 1, 10, 15, 0))
        self.assertEqual(snap2["status"], "degraded")
        self.assertIn("research_db_missing", snap2["warnings"])
        self.assertIn("holiday_year_unconfigured", snap2["warnings"])
        self.assertIn("rebalance_plan_stale", snap2["warnings"])


class TestFrontendServerSecurity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_serve_module()
        cls.orig_output_dir = cls.mod.OUTPUT_DIR
        cls.orig_health = cls.mod.health_snapshot
        cls.server = cls.mod.create_server(host="127.0.0.1", port=0, max_workers=8)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.tmp_out = Path(tempfile.mkdtemp())
        (cls.tmp_out / "rebalance_plan.json").write_text('{"ok": true}', encoding="utf-8")
        (cls.tmp_out / "secret.json").write_text('{"secret": 1}', encoding="utf-8")
        cls.mod.OUTPUT_DIR = cls.tmp_out

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        cls.mod.OUTPUT_DIR = cls.orig_output_dir
        cls.mod.health_snapshot = cls.orig_health
        shutil.rmtree(cls.tmp_out, ignore_errors=True)

    def _req(self, method: str, path: str, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=8)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            data = resp.read()
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, hdrs, data
        finally:
            conn.close()

    def test_frontend_and_security_headers(self):
        status, hdrs, body = self._req("GET", "/frontend/index.html")
        self.assertEqual(status, 200)
        self.assertIn(b"<!DOCTYPE html>", body[:200] or b"<!doctype html>")
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertEqual(hdrs.get("x-frame-options"), "DENY")
        self.assertNotIn("access-control-allow-origin", hdrs)
        self.assertIn("content-security-policy", hdrs)

    def test_root_redirects(self):
        status, hdrs, _ = self._req("GET", "/")
        self.assertEqual(status, 302)
        self.assertEqual(hdrs.get("location"), "/frontend/index.html")

    def test_sensitive_paths_blocked(self):
        blocked = [
            "/config/rules.json",
            "/data/tdx/tdx.db",
            "/data/research/factor_eval.json",
            "/logs/run_history.jsonl",
            "/frontend/../config/rules.json",
            "/frontend/%2e%2e/config/rules.json",
            "/frontend/",
        ]
        for p in blocked:
            status, _, body = self._req("GET", p)
            self.assertIn(status, (400, 403, 404), f"{p} -> {status}")
            self.assertNotIn(b"small_cap", body)

    def test_output_whitelist(self):
        status, hdrs, body = self._req("GET", "/data/output/rebalance_plan.json")
        self.assertEqual(status, 200)
        self.assertIn("application/json", hdrs.get("content-type", ""))
        self.assertEqual(json.loads(body)["ok"], True)
        status2, _, _ = self._req("GET", "/data/output/secret.json")
        self.assertEqual(status2, 404)

    def test_api_param_validation(self):
        cases = [
            "/api/kline?code=sz000002&overlay=abc",
            "/api/kline?code=sz000002&type=bad",
            "/api/kline?code=bad%20code&type=stock",
            "/api/kline?code=sz000002&period=year",
            "/api/kline",
            "/api/minute?code=sz000002&days=999",
            "/api/quote?code=sz000002&type=unknown",
        ]
        for p in cases:
            status, _, body = self._req("GET", p)
            self.assertEqual(status, 400, f"{p} -> {status} {body[:100]}")
            self.assertIn("error", json.loads(body))

    def test_desktop_shortcut_post_only_and_csrf(self):
        status, _, _ = self._req("GET", "/api/desktop_shortcut?url=http://localhost:8000/frontend/index.html")
        self.assertEqual(status, 405)
        body = json.dumps({"name": "x", "url": "http://localhost:8000/frontend/index.html"}).encode()
        status, _, _ = self._req("POST", "/api/desktop_shortcut", body=body,
                                 headers={"Content-Type": "application/json"})
        self.assertEqual(status, 403)
        status, _, _ = self._req("POST", "/api/desktop_shortcut", body=body,
                                 headers={"Content-Type": "application/json",
                                          "X-Requested-With": "ai-stock-panel",
                                          "Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        bad = json.dumps({"name": "x", "url": "https://evil.example/x"}).encode()
        status, _, data = self._req("POST", "/api/desktop_shortcut", body=bad,
                                    headers={"Content-Type": "application/json",
                                             "X-Requested-With": "ai-stock-panel"})
        self.assertEqual(status, 400)
        self.assertIn("安全校验", json.loads(data)["message"])
        status, _, _ = self._req("POST", "/api/desktop_shortcut", body=b"{}",
                                 headers={"Content-Type": "application/json",
                                          "X-Requested-With": "ai-stock-panel",
                                          "Origin": "http://evil.example"})
        self.assertEqual(status, 403)

    def test_options_no_wildcard_cors(self):
        status, hdrs, _ = self._req("OPTIONS", "/api/kline")
        self.assertEqual(status, 204)
        self.assertNotIn("access-control-allow-origin", hdrs)

    def test_health_endpoint(self):
        self.mod.health_snapshot = lambda: {
            "status": "ok", "checked_at": "2026-12-28T15:00:00", "warnings": [], "checks": {}}
        status, hdrs, body = self._req("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertIn("application/json", hdrs.get("content-type", ""))
        self.assertEqual(json.loads(body)["status"], "ok")

    def test_concurrent_requests_smoke(self):
        paths = ["/frontend/index.html", "/config/rules.json", "/", "/data/tdx/tdx.db"] * 8

        def one(p):
            status, _, _ = self._req("GET", p)
            return p, status

        with ThreadPoolExecutor(max_workers=12) as ex:
            res = list(ex.map(one, paths))
        for p, status in res:
            if p == "/frontend/index.html":
                self.assertIn(status, (200, 503))
            elif p == "/":
                self.assertIn(status, (302, 503))
            else:
                self.assertIn(status, (404, 503))


if __name__ == "__main__":
    unittest.main()
