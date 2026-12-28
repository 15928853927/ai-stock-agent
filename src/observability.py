"""
observability.py — 日志轮转、交易日历配置读取与健康检查快照

生产可观测性支撑:
  - append_log: 追加日志并按大小轮转 (默认 5MB × 3 份), 防止日志无限增长
  - load_holiday_config: 读取 config/market_holidays.json (按年维护 A 股休市日)
  - health_snapshot: 聚合同数据源/输出文件/磁盘/交易日历的状态, 供 /api/health 与运维巡检
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import urllib.request
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
HOLIDAY_CONFIG = BASE_DIR / "config" / "market_holidays.json"
ALERT_LOG = BASE_DIR / "logs" / "alerts.log"
DEFAULT_LOG_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_LOG_BACKUPS = 3


def rotate_log(path: str | Path, max_bytes: int = DEFAULT_LOG_MAX_BYTES,
               backups: int = DEFAULT_LOG_BACKUPS) -> bool:
    """若日志超过 max_bytes 则滚动: path -> .1, .1 -> .2 ...; 返回是否发生轮转。"""
    p = Path(path)
    try:
        if not p.exists() or p.stat().st_size <= max_bytes:
            return False
    except OSError:
        return False
    try:
        if backups > 0:
            oldest = p.with_name(f"{p.name}.{backups}")
            if oldest.exists():
                oldest.unlink()
            for i in range(backups - 1, 0, -1):
                src = p.with_name(f"{p.name}.{i}")
                if src.exists():
                    src.replace(p.with_name(f"{p.name}.{i + 1}"))
            p.replace(p.with_name(f"{p.name}.1"))
        else:
            p.unlink()
        return True
    except OSError:
        return False


def append_log(path: str | Path, line: str, max_bytes: int = DEFAULT_LOG_MAX_BYTES,
               backups: int = DEFAULT_LOG_BACKUPS) -> None:
    """追加一行日志（自动轮转）；写失败不抛异常，避免影响主流程。"""
    rotate_log(path, max_bytes=max_bytes, backups=backups)
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(line.rstrip("\n") + "\n")
    except OSError:
        pass


def send_alert(title: str, message: str, webhook: str | None = None,
               fmt: str | None = None, timeout: int = 5) -> bool:
    """发送运维告警：总是写 logs/alerts.log；配置 AI_STOCK_ALERT_WEBHOOK 时推送。

    fmt: wecom(默认, 企业微信) / feishu / json；网络失败不抛异常，返回 False。
    """
    ts = datetime.now().isoformat(timespec="seconds")
    append_log(ALERT_LOG, f"[{ts}] {title} | {message[:500]}")
    url = webhook if webhook is not None else os.environ.get("AI_STOCK_ALERT_WEBHOOK", "").strip()
    if not url:
        return False
    mode = (fmt or os.environ.get("AI_STOCK_ALERT_FORMAT", "wecom")).strip().lower()
    text = f"[AI炒股] {title}\n{message}"
    if mode == "feishu":
        payload = {"msg_type": "text", "content": {"text": text}}
    elif mode == "json":
        payload = {"title": title, "message": message}
    else:
        payload = {"msgtype": "text", "text": {"content": text}}
    try:
        req = urllib.request.Request(
            url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read(200)
        return True
    except Exception as e:
        append_log(ALERT_LOG, f"[{ts}] 告警推送失败: {type(e).__name__}: {e}")
        return False


def load_holiday_config(path: str | Path | None = None) -> tuple[set[str], set[str]]:
    """读取 A 股休市日配置，返回 (日期集合, 已配置年份集合)。

    配置格式: {"holidays": {"2026": ["2026-01-01", ...], ...}}
    文件缺失/损坏时返回空集（调用方按工作日回退并记录告警）。
    """
    p = Path(path) if path else HOLIDAY_CONFIG
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set(), set()
    holidays: set[str] = set()
    years: set[str] = set()
    raw = obj.get("holidays", {}) if isinstance(obj, dict) else {}
    if isinstance(raw, dict):
        for year, dates in raw.items():
            if not isinstance(dates, list):
                continue
            years.add(str(year))
            for d in dates:
                if isinstance(d, str) and len(d) == 10:
                    holidays.add(d)
    return holidays, years


def _ro_connect(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5.0)


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return bool(row)


def _max_value(conn: sqlite3.Connection, table: str, column: str) -> str | None:
    try:
        if not _table_exists(conn, table):
            return None
        row = conn.execute(f"SELECT MAX({column}) FROM {table}").fetchone()
        return row[0] if row and row[0] else None
    except sqlite3.Error:
        return None


def health_snapshot(base_dir: str | Path | None = None,
                    now: datetime | None = None) -> dict:
    """汇总运行健康状态，返回可直接 JSON 序列化的字典。

    数据源检查使用只读 URI 连接，不会创建/修改数据库。
    """
    base = Path(base_dir) if base_dir else BASE_DIR
    now = now or datetime.now()
    warnings: list[str] = []
    checks: dict = {}

    # 1) 行情库
    tdx_path = base / "data" / "tdx" / "tdx.db"
    tdx: dict = {"exists": tdx_path.exists()}
    if tdx_path.exists():
        tdx["size_mb"] = round(tdx_path.stat().st_size / 1024 / 1024, 1)
        try:
            conn = _ro_connect(tdx_path)
            try:
                tdx["latest_daily"] = _max_value(conn, "daily", "trade_date")
                tdx["latest_adj"] = _max_value(conn, "daily_adj", "trade_date")
                tdx["has_daily_adj"] = _table_exists(conn, "daily_adj")
            finally:
                conn.close()
        except sqlite3.Error as e:
            tdx["error"] = f"{type(e).__name__}: {e}"
            warnings.append("tdx_db_unreadable")
        if not tdx.get("has_daily_adj"):
            warnings.append("daily_adj_missing")
    else:
        warnings.append("tdx_db_missing")
    checks["tdx_db"] = tdx

    # 2) 研报库
    res_path = base / "data" / "research" / "research.db"
    res: dict = {"exists": res_path.exists()}
    if res_path.exists():
        res["size_mb"] = round(res_path.stat().st_size / 1024 / 1024, 1)
        try:
            conn = _ro_connect(res_path)
            try:
                res["latest_report"] = _max_value(conn, "financials", "report_date")
                res["latest_announce"] = _max_value(conn, "financials", "announce_date")
            finally:
                conn.close()
        except sqlite3.Error as e:
            res["error"] = f"{type(e).__name__}: {e}"
            warnings.append("research_db_unreadable")
    else:
        warnings.append("research_db_missing")
    checks["research_db"] = res

    # 3) 最新产物新鲜度
    out_dir = base / "data" / "output"
    outputs: dict = {}
    for name in ("rebalance_plan.json", "weekly_summary.json",
                 "RISK_NOTICE.md", "USER_NOTICE.md"):
        p = out_dir / name
        if not p.exists():
            outputs[name] = {"exists": False}
            continue
        age_h = round((now.timestamp() - p.stat().st_mtime) / 3600.0, 2)
        outputs[name] = {"exists": True, "age_hours": age_h}
        if name == "rebalance_plan.json" and age_h > 96:
            warnings.append("rebalance_plan_stale")
    if not (out_dir / "rebalance_plan.json").exists():
        warnings.append("rebalance_plan_missing")
    checks["outputs"] = outputs

    # 4) 磁盘空间
    try:
        du = shutil.disk_usage(base)
        free_gb = round(du.free / 1024 ** 3, 2)
        total_gb = round(du.total / 1024 ** 3, 2)
        disk = {
            "free_gb": free_gb,
            "total_gb": total_gb,
            "used_pct": round(du.used / du.total * 100, 1) if du.total else 0.0,
        }
        if free_gb < 2.0:
            warnings.append("disk_free_low")
    except OSError as e:
        disk = {"error": f"{type(e).__name__}: {e}"}
        warnings.append("disk_unreadable")
    checks["disk"] = disk

    # 5) 交易日历配置
    holidays, years = load_holiday_config(base / "config" / "market_holidays.json")
    year_now = str(now.year)
    cal = {
        "current_year": year_now,
        "configured_years": sorted(years),
        "current_year_configured": year_now in years,
        "next_year_configured": str(now.year + 1) in years,
        "holiday_count": len(holidays),
    }
    if year_now not in years:
        warnings.append("holiday_year_unconfigured")
    checks["calendar"] = cal

    checks["holidays"] = {"dates": sorted(holidays), "years": sorted(years)}
    return {
        "status": "ok" if not warnings else "degraded",
        "checked_at": now.isoformat(timespec="seconds"),
        "warnings": warnings,
        "checks": checks,
    }
