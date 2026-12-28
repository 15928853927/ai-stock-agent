"""
P1 数据底座单元测试 (stdlib unittest, 无需联网)

覆盖:
  - research_db: 代码归一化 / 财务入库 / 行业映射 / 抓取日志断点
  - fetch_financials: yjbb 列名归一化 / 报告期列表 / 最新季末
  - asof: 财务 as-of 防前视(announce_date 门槛) / TTM 推导 / PB / ST 判定 / 涨跌停与停牌 / 复权切片
  - market_rules: 板块涨跌幅(主板10%/ST 5%/创业板科创板20%/北交所30%) / 限价四舍五入 / 停牌
  - costs: 佣金(含最低5元)/过户费/印花税档位/滑点/整手买入上限
  - tdx_backfill: 旧表补列 / 指数入库 / 复权缺口统计 / 断点跳过

运行: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import pandas as pd

BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR))

from src.data import asof, market_rules, research_db  # noqa: E402
from src.backtest import costs  # noqa: E402
from scripts import fetch_financials as ff  # noqa: E402
from scripts import tdx_backfill as tb  # noqa: E402


def _fin(code: str, report: str, announce: str, net: float | None, bps: float | None = None,
         name: str = "测试股", industry: str = "软件") -> dict:
    return {
        "code": code, "report_date": report, "announce_date": announce, "name": name,
        "eps": None, "revenue": None, "revenue_yoy": None, "net_profit_cum": net,
        "net_profit_yoy": None, "bps": bps, "roe": None, "ocfps": None,
        "gross_margin": None, "industry": industry,
        "source": "test", "fetched_at": "2026-01-01T00:00:00",
    }


def _make_tdx_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    conn.executescript("""
        CREATE TABLE daily (
            code TEXT, market TEXT, trade_date TEXT, open REAL, high REAL, low REAL,
            close REAL, pre_close REAL, pct_chg REAL, amplitude REAL,
            volume INTEGER, amount REAL, PRIMARY KEY (code, trade_date));
        CREATE TABLE symbols (
            code TEXT PRIMARY KEY, market TEXT, board TEXT, first_date TEXT, last_date TEXT,
            records INTEGER, raw_records INTEGER, expected INTEGER, gap_days INTEGER,
            invalid_rows INTEGER);
    """)
    conn.executemany(
        "INSERT INTO symbols VALUES (?,?,?,?,?,?,?,?,?,?)",
        [("sz000001", "sz", "sz_main", "2024-06-27", "2024-06-28", 2, 2, 2, 0, 0),
         ("sz000002", "sz", "sz_main", "2024-06-27", "2024-06-28", 2, 2, 2, 0, 0),
         ("sz300750", "sz", "chinext", "2024-06-27", "2024-06-28", 2, 2, 2, 0, 0),
         ("bj830799", "bj", "bse", "2024-06-27", "2024-06-28", 2, 2, 2, 0, 0),
         ("sh000001", "sh", "index", "2024-06-27", "2024-06-28", 2, 2, 2, 0, 0)],
    )
    rows = [
        # 2024-06-27 基准
        ("sz000001", "sz", "2024-06-27", 10.0, 10.0, 10.0, 10.0, 10.0, 0, 0, 1000, 10000),
        ("sz000001", "sz", "2024-06-28", 10.1, 11.0, 10.1, 11.0, 10.0, 10, 9, 2000, 22000),
        ("sz000002", "sz", "2024-06-27", 10.0, 10.0, 10.0, 10.0, 10.0, 0, 0, 1000, 10000),
        ("sz000002", "sz", "2024-06-28", 10.0, 10.5, 10.0, 10.5, 10.0, 5, 5, 1000, 10500),
        ("sz300750", "sz", "2024-06-27", 10.0, 10.0, 10.0, 10.0, 10.0, 0, 0, 1000, 10000),
        ("sz300750", "sz", "2024-06-28", 10.0, 12.0, 10.0, 12.0, 10.0, 20, 20, 1000, 12000),
        ("bj830799", "bj", "2024-06-27", 10.0, 10.0, 10.0, 10.0, 10.0, 0, 0, 1000, 10000),
        ("bj830799", "bj", "2024-06-28", 10.0, 13.0, 10.0, 13.0, 10.0, 30, 30, 1000, 13000),
        ("sh000001", "sh", "2024-06-27", 3000, 3010, 2990, 3000, 3000, 0, 0, 100, 100),
        ("sh000001", "sh", "2024-06-28", 3000, 3020, 2990, 3010, 3000, 0.33, 1, 120, 120),
    ]
    conn.executemany("INSERT INTO daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()


class TestResearchDb(unittest.TestCase):
    def test_to_prefixed(self):
        cases = {
            "000001": "sz000001", "600519": "sh600519", "688001": "sh688001",
            "300750": "sz300750", "920964": "bj920964", "875238": "bj875238",
            "830799": "bj830799", "sz000002": "sz000002", "SH600000": "sh600000",
            "abc": "abc",
        }
        for src, want in cases.items():
            self.assertEqual(research_db.to_prefixed(src), want, src)

    def test_upsert_and_fetch_done(self):
        with tempfile.TemporaryDirectory() as td:
            conn = research_db.connect(Path(td) / "r.db")
            n = research_db.upsert_financials(conn, [_fin("sz000002", "2024-03-31", "2024-04-29", 30, 20)])
            self.assertEqual(n, 1)
            # 同主键覆盖
            research_db.upsert_financials(conn, [_fin("sz000002", "2024-03-31", "2024-04-30", 31, 20)])
            df = research_db.load_financials(conn, code="sz000002")
            self.assertEqual(len(df), 1)
            self.assertAlmostEqual(float(df.iloc[0]["net_profit_cum"]), 31)
            self.assertEqual(df.iloc[0]["announce_date"], "2024-04-30")
            self.assertFalse(research_db.fetch_done(conn, "financials", "2024-03-31"))
            research_db.log_fetch(conn, "financials", "2024-03-31", "ok", 1, "")
            self.assertTrue(research_db.fetch_done(conn, "financials", "2024-03-31"))
            conn.close()

    def test_industry_map_asof(self):
        with tempfile.TemporaryDirectory() as td:
            conn = research_db.connect(Path(td) / "r.db")
            research_db.upsert_financials(conn, [
                _fin("sz000002", "2023-12-31", "2024-04-20", 100, industry="房地产开发"),
                _fin("sz000002", "2024-06-30", "2024-08-30", 60, industry="综合"),
            ])
            self.assertEqual(research_db.latest_industry_map(conn), {"sz000002": "综合"})
            # 2024-05-01 时新行业尚未公告, 只能看到 2023 年报行业
            self.assertEqual(research_db.latest_industry_map(conn, as_of="2024-05-01"),
                             {"sz000002": "房地产开发"})
            conn.close()


class TestFetchFinancials(unittest.TestCase):
    def test_normalize_yjbb(self):
        raw = pd.DataFrame([
            {"股票代码": "000002", "股票简称": "万科A", "每股收益": 0.5,
             "营业总收入-营业总收入": 1e10, "营业总收入-同比增长": 2.5,
             "净利润-净利润": 3e8, "净利润-同比增长": -10.0, "每股净资产": 20.0,
             "净资产收益率": 1.2, "每股经营现金流量": 0.3, "销售毛利率": 15.5,
             "所处行业": "房地产开发", "最新公告日期": "2024-04-29"},
            {"股票代码": "600519", "股票简称": "*ST测试", "每股收益": float("nan"),
             "营业总收入-营业总收入": 1e9, "营业总收入-同比增长": float("nan"),
             "净利润-净利润": float("nan"), "净利润-同比增长": float("nan"),
             "每股净资产": float("nan"), "净资产收益率": float("nan"),
             "每股经营现金流量": float("nan"), "销售毛利率": float("nan"),
             "所处行业": "nan", "最新公告日期": "2024-04-30 00:00:00"},
            {"股票代码": "300001", "股票简称": "无效行", "每股收益": float("nan"),
             "营业总收入-营业总收入": float("nan"), "净利润-净利润": float("nan"),
             "每股净资产": float("nan"), "所处行业": None, "最新公告日期": None},
        ])
        rows = ff.normalize_yjbb(raw, "2024-03-31")
        # 第三行三项核心字段全空 -> 丢弃
        self.assertEqual(len(rows), 2)
        a, b = rows
        self.assertEqual(a["code"], "sz000002")
        self.assertEqual(a["report_date"], "2024-03-31")
        self.assertEqual(a["announce_date"], "2024-04-29")
        self.assertAlmostEqual(a["net_profit_cum"], 3e8)
        self.assertAlmostEqual(a["bps"], 20.0)
        self.assertEqual(a["industry"], "房地产开发")
        self.assertEqual(a["source"], ff.SOURCE)
        self.assertEqual(b["code"], "sh600519")
        self.assertIsNone(b["net_profit_cum"])
        self.assertIsNone(b["industry"])
        self.assertEqual(b["announce_date"], "2024-04-30")

    def test_fetch_eastmoney_uses_notice_date_not_update_date(self):
        class _Resp:
            def __init__(self, payload):
                self._payload = payload

            def raise_for_status(self):
                pass

            def json(self):
                return self._payload

        class _Session:
            def __init__(self):
                self.calls = 0

            def get(self, url, params=None, timeout=None):
                self.calls += 1
                rec = {
                    "SECURITY_CODE": "000002" if params["pageNumber"] == "1" else "600519",
                    "SECURITY_NAME_ABBR": "万科A" if params["pageNumber"] == "1" else "贵州茅台",
                    "NOTICE_DATE": "2024-08-31 00:00:00",
                    "UPDATE_DATE": "2025-08-23 00:00:00",
                    "BASIC_EPS": -0.83, "TOTAL_OPERATE_INCOME": 1e11, "YSTZ": -28.9,
                    "PARENT_NETPROFIT": -9.85e9, "SJLTZ": -199.8, "BPS": 20.26,
                    "WEIGHTAVG_ROE": -4.0, "MGJYXJJE": -1.0, "XSMLL": 10.5,
                    "PUBLISHNAME": "房地产开发",
                }
                return _Resp({"result": {"pages": 2, "data": [rec]}})

        sess = _Session()
        df = ff.fetch_eastmoney_raw("2024-06-30", session=sess)
        self.assertEqual(sess.calls, 2)
        rows = ff.normalize_yjbb(df, "2024-06-30")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["code"], "sz000002")
        self.assertEqual(rows[0]["announce_date"], "2024-08-31")  # NOTICE_DATE 而非 UPDATE_DATE
        self.assertEqual(rows[1]["code"], "sh600519")
        self.assertAlmostEqual(rows[0]["net_profit_cum"], -9.85e9)

    def test_quarter_list_and_latest(self):
        qs = ff.quarter_list("2023-06-30", "2024-03-31")
        self.assertEqual(qs, ["2023-06-30", "2023-09-30", "2023-12-31", "2024-03-31"])
        self.assertEqual(ff.latest_quarter_end(date(2026, 12, 28)), "2026-09-30")
        self.assertEqual(ff.latest_quarter_end(date(2026, 1, 5)), "2025-12-31")


class TestAsofFinancials(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.db = Path(self.td.name) / "research.db"
        self.conn = research_db.connect(self.db)
        research_db.upsert_financials(self.conn, [
            _fin("sz000002", "2023-03-31", "2023-04-28", 25),
            _fin("sz000002", "2023-09-30", "2023-10-28", 70),
            _fin("sz000002", "2023-12-31", "2024-04-20", 100, 20.0),
            _fin("sz000002", "2024-03-31", "2024-04-29", 30, 19.0),
            _fin("sz000002", "2024-06-30", "2024-08-30", 60, 19.5),
            _fin("sz000002", "2024-09-30", "2024-10-30", 90, 19.5),
        ])

    def tearDown(self):
        self.conn.close()
        self.td.cleanup()

    def test_no_lookahead_gate_by_announce_date(self):
        # 2024-04-25: 2024Q1 尚未公告 (4-29), 只能看到 2023 年报
        r = asof.get_fundamentals_asof(self.conn, "sz000002", "2024-04-25", price=10.0)
        self.assertEqual(r["report_date"], "2023-12-31")
        self.assertEqual(r["announce_date"], "2024-04-20")
        self.assertAlmostEqual(r["net_profit_ttm"], 100.0)
        self.assertEqual(r["ttm_status"], "ok")
        self.assertAlmostEqual(r["pb"], 0.5)

        # 2024-04-29 当天公告即可见 (<= 门槛)
        r2 = asof.get_fundamentals_asof(self.conn, "sz000002", "2024-04-29")
        self.assertEqual(r2["report_date"], "2024-03-31")
        self.assertAlmostEqual(r2["net_profit_ttm"], 30 + 100 - 25)
        self.assertEqual(r2["ttm_status"], "ok")
        self.assertIsNone(r2["pb"])  # 未给 price

    def test_ttm_incomplete_when_missing_quarters(self):
        r = asof.get_fundamentals_asof(self.conn, "sz000002", "2024-09-01")
        self.assertEqual(r["report_date"], "2024-06-30")
        # 缺 2023-06-30 -> incomplete, 不猜
        self.assertIsNone(r["net_profit_ttm"])
        self.assertEqual(r["ttm_status"], "incomplete")

        r3 = asof.get_fundamentals_asof(self.conn, "sz000002", "2024-12-31")
        self.assertEqual(r3["report_date"], "2024-09-30")
        self.assertAlmostEqual(r3["net_profit_ttm"], 90 + 100 - 70)

    def test_no_data_code(self):
        r = asof.get_fundamentals_asof(self.conn, "sh600000", "2024-12-31")
        self.assertEqual(r["status"], "no_data")
        self.assertIsNone(r["net_profit_ttm"])
        self.assertIsNone(r["report_date"])

    def test_batch(self):
        out = asof.get_fundamentals_batch_asof(
            ["sz000002", "sh600000"], "2024-05-01", prices={"sz000002": 12.0}, conn=self.conn)
        self.assertAlmostEqual(out["sz000002"]["pb"], 12.0 / 19.0, places=4)
        self.assertEqual(out["sh600000"]["status"], "no_data")

    def test_asof_st_from_name_and_history(self):
        research_db.upsert_financials(self.conn, [
            _fin("sz000002", "2023-12-31", "2024-04-20", 100, name="ST万科"),
            _fin("sz000002", "2024-12-31", "2025-04-20", 100, name="万科A"),
        ])
        # 2024-04-25: 2024Q1(4-29 公告)尚未可见, 取 2023 年报简称 ST万科
        self.assertTrue(asof.asof_st(self.conn, "sz000002", "2024-04-25"))
        self.assertFalse(asof.asof_st(self.conn, "sz000002", "2025-05-01"))
        # 带区间的 name_history 优先于财报简称
        self.conn.execute(
            "INSERT INTO name_history VALUES (?,?,?,?,?,?,?)",
            ("sz000002", "ST万科", "2024-05-06", "2025-04-30", 1, "test", "2026-01-01"))
        self.conn.commit()
        self.assertTrue(asof.asof_st(self.conn, "sz000002", "2024-09-01"))
        self.assertIsNone(asof.asof_st(self.conn, "sh600000", "2024-09-01"))


class TestMarketRules(unittest.TestCase):
    def test_board_and_limit_pct(self):
        self.assertEqual(market_rules.board_of("sh600000"), "sh_main")
        self.assertEqual(market_rules.board_of("sz300750"), "chinext")
        self.assertEqual(market_rules.board_of("sh688001"), "star")
        self.assertEqual(market_rules.board_of("bj830799"), "bse")
        self.assertEqual(market_rules.price_limit_pct("sh600000"), 0.10)
        self.assertEqual(market_rules.price_limit_pct("sh600000", is_st=True), 0.05)
        self.assertEqual(market_rules.price_limit_pct("sz300750", is_st=True), 0.20)
        self.assertEqual(market_rules.price_limit_pct("sh688001"), 0.20)
        self.assertEqual(market_rules.price_limit_pct("bj830799"), 0.30)
        self.assertIsNone(market_rules.price_limit_pct("sh510300"))

    def test_limit_prices_rounding(self):
        up, down = market_rules.limit_prices("sh600000", 10.05)
        self.assertEqual(up, 11.06)   # 11.055 -> 四舍五入 11.06
        self.assertEqual(down, 9.05)  # 9.045 -> 9.05
        self.assertEqual(market_rules.limit_prices("sh600000", 0), (None, None))

    def test_detect_limit(self):
        f = market_rules.detect_limit("sh600000", 10.0, 11.0, 10.1, 11.0)
        self.assertTrue(f["is_limit_up"])
        self.assertFalse(f["is_limit_down"])
        f2 = market_rules.detect_limit("sh600000", 10.0, 10.5, 10.5, 10.5, is_st=True)
        self.assertTrue(f2["is_limit_up"])
        f3 = market_rules.detect_limit("sz300750", 10.0, 10.5, 9.9, 10.4)
        self.assertFalse(f3["is_limit_up"])
        f4 = market_rules.detect_limit("bj830799", 10.0, 10.5, 7.0, 7.0)
        self.assertTrue(f4["is_limit_down"])

    def test_is_suspended(self):
        self.assertTrue(market_rules.is_suspended(0))
        self.assertTrue(market_rules.is_suspended(None))
        self.assertTrue(market_rules.is_suspended(100, has_row=False))
        self.assertFalse(market_rules.is_suspended(100))


class TestCosts(unittest.TestCase):
    def test_buy_and_sell_cost(self):
        cfg = costs.load_cost_config()
        b = costs.buy_cost(100000, cfg, "2026-12-28")
        self.assertAlmostEqual(b["commission"], 25.0)
        self.assertAlmostEqual(b["transfer_fee"], 1.0)
        self.assertAlmostEqual(b["stamp_duty"], 0.0)
        self.assertAlmostEqual(b["slippage"], 50.0)
        self.assertAlmostEqual(b["total"], 76.0)
        s = costs.sell_cost(100000, cfg, "2026-12-28")
        self.assertAlmostEqual(s["stamp_duty"], 50.0)
        self.assertAlmostEqual(s["total"], 126.0)
        # 2023-01-01 适用旧档 0.1%
        s_old = costs.sell_cost(100000, cfg, "2023-01-01")
        self.assertAlmostEqual(s_old["stamp_duty"], 100.0)

    def test_min_commission(self):
        cfg = costs.load_cost_config()
        b = costs.buy_cost(10000, cfg, "2026-12-28")
        self.assertAlmostEqual(b["commission"], 5.0)
        self.assertAlmostEqual(b["total"], 5.0 + 0.1 + 5.0)

    def test_round_trip_and_affordable(self):
        cfg = costs.load_cost_config()
        rt = costs.round_trip_cost(100000, cfg, "2026-12-28")
        self.assertAlmostEqual(rt["total"], 202.0)
        qty = costs.max_affordable(10.0, 10000.0, cfg, "2026-12-28")
        self.assertEqual(qty % 100, 0)
        amt = qty * 10.0
        self.assertLessEqual(amt + costs.buy_cost(amt, cfg, "2026-12-28")["total"], 10000.0)
        self.assertGreater(qty, 0)
        self.assertEqual(costs.max_affordable(0, 10000), 0)
        self.assertEqual(costs.max_affordable(10, 0), 0)


class TestAsofMarket(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.tdx = Path(self.td.name) / "tdx.db"
        _make_tdx_db(self.tdx)

    def tearDown(self):
        self.td.cleanup()

    def test_asof_daily_and_adjusted(self):
        df = asof.asof_daily("sz000001", "2024-06-27", db_path=self.tdx)
        self.assertEqual(len(df), 1)
        self.assertEqual(df.iloc[-1]["trade_date"], "2024-06-27")

        conn = sqlite3.connect(str(self.tdx))
        tb.ensure_schema(conn)
        conn.execute(
            "INSERT INTO daily_adj VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("sz000001", "2024-06-27", 9.5, 9.6, 9.4, 9.5, 1000, 9500.0, "tencent", "qfq",
             "2026-01-01T00:00:00"))
        conn.commit()
        conn.close()
        adj = asof.asof_adjusted("sz000001", "2024-06-27", db_path=self.tdx)
        self.assertEqual(len(adj), 1)
        self.assertEqual(adj.iloc[0]["adjust"], "qfq")
        self.assertTrue(asof.asof_adjusted("sz999999", "2024-06-27", db_path=self.tdx).empty)

    def test_tradable_limit_up(self):
        r = asof.asof_tradable("sz000001", "2024-06-28", is_st=False, tdx_db_path=self.tdx)
        self.assertTrue(r["is_limit_up"])
        self.assertFalse(r["can_buy"])
        self.assertTrue(r["can_sell"])

    def test_tradable_st_and_boards(self):
        # sz000002 主板 5%: 10.50 涨停
        r_st = asof.asof_tradable("sz000002", "2024-06-28", is_st=True, tdx_db_path=self.tdx)
        self.assertTrue(r_st["is_limit_up"])
        r_nost = asof.asof_tradable("sz000002", "2024-06-28", is_st=False, tdx_db_path=self.tdx)
        self.assertFalse(r_nost["is_limit_up"])
        # 创业板 20%: 12.00 涨停
        r_cy = asof.asof_tradable("sz300750", "2024-06-28", is_st=False, tdx_db_path=self.tdx)
        self.assertTrue(r_cy["is_limit_up"])
        self.assertEqual(r_cy["limit_up_price"], 12.0)
        # 北交所 30%: 13.00 涨停
        r_bj = asof.asof_tradable("bj830799", "2024-06-28", is_st=False, tdx_db_path=self.tdx)
        self.assertTrue(r_bj["is_limit_up"])
        self.assertEqual(r_bj["limit_up_price"], 13.0)

    def test_tradable_suspended_and_unknown_st(self):
        # 2024-07-01 无记录 -> 停牌
        r = asof.asof_tradable("sz000001", "2024-07-01", is_st=False, tdx_db_path=self.tdx)
        self.assertFalse(r["has_row"])
        self.assertTrue(r["suspended"])
        self.assertFalse(r["can_buy"])
        self.assertFalse(r["can_sell"])
        # 零成交 -> 停牌
        conn = sqlite3.connect(str(self.tdx))
        conn.execute("INSERT INTO daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                     ("sz000001", "sz", "2024-07-02", 11, 11, 11, 11, 11, 0, 0, 0, 0))
        conn.commit()
        conn.close()
        r2 = asof.asof_tradable("sz000001", "2024-07-02", is_st=False, tdx_db_path=self.tdx)
        self.assertTrue(r2["suspended"])
        # is_st 未知且研报库无记录 -> st_status=unknown, 按非 ST 判定
        r3 = asof.asof_tradable("sz000002", "2024-06-28", is_st=None,
                                tdx_db_path=self.tdx, research_db_path=Path(self.td.name) / "none.db")
        self.assertEqual(r3["st_status"], "unknown")


class TestBackfill(unittest.TestCase):
    def test_ensure_schema_migrates_old_table(self):
        conn = sqlite3.connect(":memory:")
        conn.executescript("""
            CREATE TABLE daily_adj (code TEXT, trade_date TEXT, open REAL, high REAL, low REAL,
                close REAL, volume INTEGER, amount REAL, source TEXT, fetched_at TEXT,
                PRIMARY KEY (code, trade_date)) WITHOUT ROWID;
        """)
        tb.ensure_schema(conn)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(daily_adj)")}
        self.assertIn("adjust", cols)

    def test_backfill_index_no_network(self):
        with tempfile.TemporaryDirectory() as td:
            tdx = Path(td) / "tdx.db"
            _make_tdx_db(tdx)
            conn = sqlite3.connect(str(tdx))
            tb.ensure_schema(conn)
            r = tb.backfill_one(conn, "sh000001", "qfq", None, False, db_path=tdx)
            self.assertEqual(r["status"], "ok")
            self.assertEqual(r["source"], "index_raw")
            self.assertEqual(r["missing_days"], 0)
            row = conn.execute(
                "SELECT source, adjust FROM daily_adj WHERE code='sh000001'").fetchone()
            self.assertEqual(row, ("index_raw", "none"))
            self.assertTrue(tb._recently_done(conn, "sh000001"))
            self.assertFalse(tb._recently_done(conn, "sh600000"))
            conn.close()

    def test_backfill_gap_detection_with_fake_adjusted(self):
        fake = pd.DataFrame([
            {"code": "sz000001", "market": "sz", "trade_date": "2024-06-27", "open": 9.8,
             "high": 9.9, "low": 9.7, "close": 9.8, "volume": 1000,
             "source": "tencent"},
            {"code": "sz000001", "market": "sz", "trade_date": "2024-06-28", "open": 9.9,
             "high": 10.8, "low": 9.9, "close": 10.8, "volume": 2000,
             "source": "tencent"},
            {"code": "sz000001", "market": "sz", "trade_date": "2024-07-01", "open": 10.8,
             "high": 11.0, "low": 10.5, "close": 10.9, "volume": 1500,
             "source": "tencent"},
        ])
        with tempfile.TemporaryDirectory() as td:
            tdx = Path(td) / "tdx.db"
            _make_tdx_db(tdx)
            conn = sqlite3.connect(str(tdx))
            tb.ensure_schema(conn)
            with mock.patch.object(tb, "get_adjusted", return_value=fake):
                r = tb.backfill_one(conn, "sz000001", "qfq", "2024-06-27", False, db_path=tdx)
            self.assertEqual(r["status"], "ok")
            self.assertEqual(r["adj_rows"], 3)
            self.assertEqual(r["missing_days"], 1)  # 本地 raw 缺 2024-07-01
            self.assertEqual(r["missing_examples"], ["2024-07-01"])
            n = conn.execute("SELECT COUNT(*) FROM daily_adj WHERE code='sz000001'").fetchone()[0]
            self.assertEqual(n, 3)
            adj = conn.execute(
                "SELECT adjust FROM daily_adj WHERE code='sz000001' LIMIT 1").fetchone()[0]
            self.assertEqual(adj, "qfq")
            # dry_run 不写入
            with mock.patch.object(tb, "get_adjusted", return_value=fake):
                r2 = tb.backfill_one(conn, "sz000002", "qfq", "2024-06-27", True, db_path=tdx)
            self.assertEqual(r2["status"], "ok")
            n2 = conn.execute("SELECT COUNT(*) FROM daily_adj WHERE code='sz000002'").fetchone()[0]
            self.assertEqual(n2, 0)
            conn.close()


if __name__ == "__main__":
    unittest.main()
