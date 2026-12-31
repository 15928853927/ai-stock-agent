"""P5 运维自动化测试：日历更新、备份恢复、复权增量、告警与运行配置。"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import date
from pathlib import Path

import pandas as pd

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))
sys.path.insert(0, str(BASE_DIR / "scripts"))

import backup_data  # noqa: E402
import daily_run  # noqa: E402
import tdx_adj_incremental as inc  # noqa: E402
import update_holidays  # noqa: E402
from src import observability  # noqa: E402


def _weekdays(year: int) -> list[str]:
    out, cur = [], date(year, 1, 1)
    end = date(year, 12, 31)
    while cur <= end:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur = date.fromordinal(cur.toordinal() + 1)
    return out


class TestHolidayUpdater(unittest.TestCase):
    def test_derive_weekday_holidays_ignores_weekends(self):
        all_wd = set(_weekdays(2027))
        holidays = {"2027-01-01", "2027-05-03"}
        got = update_holidays.derive_weekday_holidays(all_wd - holidays, 2027)
        self.assertEqual(got, sorted(holidays))
        self.assertFalse(any(date.fromisoformat(d).weekday() >= 5 for d in got))

    def test_update_config_merges_and_skips_incomplete_year(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "market_holidays.json"
            cfg_path.write_text(json.dumps({"holidays": {"2026": ["2026-01-01"]}}), encoding="utf-8")
            trade = set(_weekdays(2026)) | set(_weekdays(2027))
            trade.discard("2027-01-01")
            trade.discard("2027-05-03")
            res = update_holidays.update_config([2027, 2028], cfg_path, trade_dates=trade)
            self.assertEqual(res["updated"], {"2027": 2})
            self.assertEqual(res["skipped_incomplete_years"], [2028])
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(cfg["holidays"]["2027"], ["2027-01-01", "2027-05-03"])
            self.assertEqual(cfg["holidays"]["2026"], ["2026-01-01"])
            self.assertEqual(cfg["source"], "injected")

    def test_real_config_covers_2027_and_weekdays_only(self):
        cfg = json.loads((BASE_DIR / "config" / "market_holidays.json").read_text(encoding="utf-8"))
        self.assertIn("2027", cfg["holidays"])
        self.assertIn("2026", cfg["holidays"])
        for ds in cfg["holidays"]["2027"]:
            self.assertLess(date.fromisoformat(ds).weekday(), 5)


class TestBackup(unittest.TestCase):
    def _make_db(self, path: Path) -> None:
        conn = sqlite3.connect(str(path))
        conn.executescript("""
            CREATE TABLE financials (code TEXT PRIMARY KEY);
            CREATE TABLE fetch_log (id INTEGER PRIMARY KEY);
            INSERT INTO financials VALUES ('sh600000'); INSERT INTO financials VALUES ('sz000001');
            INSERT INTO fetch_log DEFAULT VALUES;
        """)
        conn.commit()
        conn.close()

    def test_backup_and_verify_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "src.db"
            dst = Path(td) / "out" / "research_20260101_000000.db"
            self._make_db(src)
            res = backup_data.backup_sqlite(src, dst, ["financials", "fetch_log"])
            self.assertEqual(res["integrity"], "ok")
            self.assertEqual(res["counts"]["financials"], 2)
            self.assertTrue(dst.exists())
            self.assertFalse(dst.with_suffix(dst.suffix + ".tmp").exists())
            # 损坏/缺表校验必须报错
            bad = Path(td) / "bad.db"
            conn = sqlite3.connect(str(bad)); conn.execute("CREATE TABLE financials(x)"); conn.commit(); conn.close()
            with self.assertRaises(RuntimeError):
                backup_data.verify_sqlite(bad, ["financials", "fetch_log"])

    def test_rotate_and_interval(self):
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td)
            files = []
            for i in range(3):
                p = folder / f"tdx_2026010{i+1}_000000.db"
                p.write_bytes(b"x")
                ts = time.time() - (3 - i) * 86400 * 2
                os.utime(p, (ts, ts))
                files.append(p)
            removed = backup_data.rotate_backups(folder, "tdx", 2)
            self.assertEqual(removed, [files[0].name])
            self.assertTrue(files[2].exists())
            self.assertFalse(backup_data.should_backup(folder, "tdx", 7.0, now_ts=time.time()))
            self.assertTrue(backup_data.should_backup(folder, "tdx", 7.0, now_ts=time.time() + 8 * 86400))

    def test_run_backup_verify_only(self):
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td) / "research"
            folder.mkdir(parents=True)
            db = folder / "research_20260101_000000.db"
            self._make_db(db)
            res = backup_data.run_backup(["research"], backup_dir=Path(td), verify_only=True)
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["results"]["research"]["counts"]["financials"], 2)


class TestAdjustedIncremental(unittest.TestCase):
    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.executescript(inc.ADJ_DDL)
        conn.executescript("""
            CREATE TABLE daily (code TEXT, trade_date TEXT, amount REAL, PRIMARY KEY(code, trade_date));
            CREATE TABLE trading_calendar (trade_date TEXT PRIMARY KEY);
        """)
        return conn

    @staticmethod
    def _recent(rows: list[tuple[str, float]]) -> pd.DataFrame:
        return pd.DataFrame([
            {"code": "sz000001", "market": "sz", "trade_date": d, "open": c, "high": c,
             "low": c, "close": c, "volume": 100, "source": "tencent_incr"}
            for d, c in rows
        ])

    @staticmethod
    def _full(rows: list[tuple[str, float]]) -> pd.DataFrame:
        return pd.DataFrame([
            {"code": "sz000001", "market": "sz", "trade_date": d, "open": c, "high": c,
             "low": c, "close": c, "volume": 100, "source": "sina_factor"}
            for d, c in rows
        ])

    def _seed(self, conn: sqlite3.Connection, with_adj: bool = True) -> None:
        for d, amt in [("2026-12-21", 1000), ("2026-12-22", 1100),
                       ("2026-12-23", 1200), ("2026-12-24", 1300)]:
            conn.execute("INSERT INTO daily VALUES ('sz000001',?,?)", (d, amt))
            conn.execute("INSERT INTO trading_calendar VALUES (?)", (d,))
        if with_adj:
            for d, c in [("2026-12-21", 10.0), ("2026-12-22", 11.0)]:
                conn.execute(
                    "INSERT INTO daily_adj (code,trade_date,open,high,low,close,volume,amount,source,fetched_at,adjust) "
                    "VALUES ('sz000001',?,?,?,?,?,?,?,?,?,?)", (d, c, c, c, c, 100, 0, "sina_factor", "x", "qfq"))
        conn.commit()

    def test_plan_updates(self):
        conn = self._conn(); self._seed(conn)
        self.assertEqual(inc.plan_updates(conn), [("sz000001", "2026-12-22", "2026-12-24")])

    def test_append_scales_and_attaches_amount(self):
        conn = self._conn(); self._seed(conn)
        recent = self._recent([("2026-12-21", 20.0), ("2026-12-22", 22.0),
                               ("2026-12-23", 23.0), ("2026-12-24", 24.0)])
        r = inc.apply_increment(conn, "sz000001", "2026-12-22", recent, dry_run=False)
        self.assertEqual(r["action"], "append")
        self.assertEqual(r["rows"], 2)
        got = conn.execute(
            "SELECT trade_date, close, amount, source FROM daily_adj WHERE code='sz000001' ORDER BY trade_date"
        ).fetchall()
        self.assertEqual(len(got), 4)
        self.assertAlmostEqual(got[2][1], 11.5, places=6)
        self.assertAlmostEqual(got[3][1], 12.0, places=6)
        self.assertEqual(got[2][2], 1200.0)
        self.assertEqual(got[2][3], "tencent_incr")
        self.assertAlmostEqual(got[0][1], 10.0)  # 旧行不被改写

    def test_rebase_on_adjustment_jump(self):
        conn = self._conn(); self._seed(conn)
        # 重叠区间比例 2.0 -> 2.5，判定除权除息，触发全量重取
        recent = self._recent([("2026-12-21", 20.0), ("2026-12-22", 27.5)])
        full = self._full([("2026-12-21", 5.0), ("2026-12-22", 5.5),
                           ("2026-12-23", 6.0), ("2026-12-24", 6.5)])
        r = inc.apply_increment(conn, "sz000001", "2026-12-22", recent,
                                full_fetcher=lambda code: full)
        self.assertEqual(r["action"], "rebase")
        self.assertEqual(r["rows"], 4)
        got = conn.execute(
            "SELECT close, amount, source FROM daily_adj WHERE code='sz000001' ORDER BY trade_date"
        ).fetchall()
        self.assertEqual(len(got), 4)
        self.assertAlmostEqual(got[-1][0], 6.5)
        self.assertEqual(got[-1][1], 1300.0)
        self.assertEqual(got[-1][2], "sina_factor")

    def test_empty_recent_failed(self):
        conn = self._conn(); self._seed(conn)
        r = inc.apply_increment(conn, "sz000001", "2026-12-22", pd.DataFrame())
        self.assertEqual(r["action"], "failed")

    def test_run_incremental_end_to_end(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "tdx.db"
            conn = sqlite3.connect(str(db))
            conn.executescript(inc.ADJ_DDL)
            conn.executescript("""
                CREATE TABLE daily (code TEXT, trade_date TEXT, amount REAL, PRIMARY KEY(code, trade_date));
                CREATE TABLE trading_calendar (trade_date TEXT PRIMARY KEY);
            """)
            for d, amt in [("2026-12-21", 1000), ("2026-12-22", 1100),
                           ("2026-12-23", 1200), ("2026-12-24", 1300)]:
                conn.execute("INSERT INTO daily VALUES ('sz000001',?,?)", (d, amt))
                conn.execute("INSERT INTO trading_calendar VALUES (?)", (d,))
            for d, c in [("2026-12-21", 10.0), ("2026-12-22", 11.0)]:
                conn.execute(
                    "INSERT INTO daily_adj (code,trade_date,open,high,low,close,volume,amount,source,fetched_at,adjust) "
                    "VALUES ('sz000001',?,?,?,?,?,?,?,?,?,?)", (d, c, c, c, c, 100, 0, "sina_factor", "x", "qfq"))
            conn.commit(); conn.close()
            recent = self._recent([("2026-12-21", 20.0), ("2026-12-22", 22.0),
                                   ("2026-12-23", 23.0), ("2026-12-24", 24.0)])
            res = inc.run_incremental(db, workers=2, recent_fetcher=lambda code: recent, log_fn=lambda s: None)
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["ok"], 1)
            self.assertEqual(res["appended_rows"], 2)
            conn = sqlite3.connect(str(db))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM daily_adj").fetchone()[0], 4)
            conn.close()


class TestAlertAndDailyRun(unittest.TestCase):
    def test_recent_quarter_ends(self):
        self.assertEqual(daily_run.recent_quarter_ends(date(2026, 12, 28)), ["2026-06-30", "2026-09-30"])
        self.assertEqual(daily_run.recent_quarter_ends(date(2026, 1, 5)), ["2025-09-30", "2025-12-31"])
        self.assertEqual(daily_run.recent_quarter_ends(date(2026, 12, 28), 1), ["2026-09-30"])

    def test_send_alert_writes_log_without_webhook(self):
        orig = observability.ALERT_LOG
        with tempfile.TemporaryDirectory() as td:
            observability.ALERT_LOG = Path(td) / "alerts.log"
            try:
                sent = observability.send_alert("测试告警", "正文", webhook="")
                self.assertFalse(sent)
                text = observability.ALERT_LOG.read_text(encoding="utf-8")
                self.assertIn("测试告警", text)
                self.assertIn("正文", text)
                # 推送失败不抛异常
                sent2 = observability.send_alert("测试告警", "正文", webhook="http://127.0.0.1:1/hook", timeout=1)
                self.assertFalse(sent2)
            finally:
                observability.ALERT_LOG = orig

    def test_rules_and_model_use_top_n_10(self):
        rules = json.loads((BASE_DIR / "config" / "rules.json").read_text(encoding="utf-8"))
        model = json.loads((BASE_DIR / "config" / "factor_model.json").read_text(encoding="utf-8"))
        self.assertEqual(rules["small_cap"]["top_n"], 10)
        self.assertEqual(model.get("top_n"), 10)
        self.assertEqual(len(model.get("weights") or {}), 9)


if __name__ == "__main__":
    unittest.main()
