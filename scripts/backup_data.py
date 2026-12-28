"""
backup_data.py — 研报库/行情库的在线备份、完整性校验与轮转

策略:
  - research.db（约 60MB）默认每次运行备份，保留最近 14 份
  - tdx.db（约 10GB）默认每 7 天备份一次（--force 可立即备份），保留最近 2 份
  - 使用 SQLite 在线备份 API 生成一致性快照，写入 .tmp 后原子替换
  - 备份完成后执行 PRAGMA quick_check 并校验核心表存在；--verify-only 用于恢复演练
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from src.observability import append_log  # noqa: E402

LOG_PATH = BASE_DIR / "logs" / "backup.log"
DEFAULT_BACKUP_DIR = BASE_DIR / "backups"
TARGETS = {
    "research": {
        "src": BASE_DIR / "data" / "research" / "research.db",
        "prefix": "research",
        "keep": 14,
        "interval_days": 0.0,  # 每次
        "tables": ["financials", "fetch_log"],
    },
    "tdx": {
        "src": BASE_DIR / "data" / "tdx" / "tdx.db",
        "prefix": "tdx",
        "keep": 2,
        "interval_days": 7.0,
        "tables": ["daily", "daily_adj", "symbols", "trading_calendar"],
    },
}


def _log(msg: str) -> None:
    line = f"[{datetime.now().isoformat(timespec='seconds')}] {msg}"
    print(line, flush=True)
    append_log(LOG_PATH, line)


def verify_sqlite(path: Path, required_tables: list[str]) -> dict:
    """校验 SQLite 文件完整性与核心表存在，返回表行数统计。"""
    if not path.exists() or path.stat().st_size == 0:
        raise FileNotFoundError(f"备份文件不存在或为空: {path}")
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        qc = conn.execute("PRAGMA quick_check(1)").fetchone()
        status = qc[0] if qc else "unknown"
        if status != "ok":
            raise RuntimeError(f"{path} 完整性检查失败: {status}")
        counts = {}
        for t in required_tables:
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (t,)
            ).fetchone()
            if not row:
                raise RuntimeError(f"{path} 缺少核心表: {t}")
            counts[t] = int(conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0])
        return {"integrity": status, "counts": counts}
    finally:
        conn.close()


def backup_sqlite(src: Path, dst: Path, required_tables: list[str]) -> dict:
    """在线备份单个数据库到 dst（原子写 + 完整性校验）。"""
    if not src.exists():
        raise FileNotFoundError(f"源数据库不存在: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".tmp")
    if tmp.exists():
        tmp.unlink()
    t0 = time.time()
    src_conn = sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True)
    dst_conn = sqlite3.connect(str(tmp))
    try:
        src_conn.backup(dst_conn)
        dst_conn.commit()
    finally:
        dst_conn.close()
        src_conn.close()
    check = verify_sqlite(tmp, required_tables)
    tmp.replace(dst)
    return {"backup": str(dst), "size_mb": round(dst.stat().st_size / 1024 / 1024, 1),
            "elapsed_seconds": round(time.time() - t0, 1), **check}


def rotate_backups(folder: Path, prefix: str, keep: int) -> list[str]:
    """仅保留最近 keep 份备份，返回被删除的文件名。"""
    if keep <= 0:
        return []
    files = sorted(folder.glob(f"{prefix}_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    removed = []
    for old in files[keep:]:
        try:
            old.unlink()
            removed.append(old.name)
        except OSError:
            pass
    return removed


def latest_backup(folder: Path, prefix: str) -> Path | None:
    files = sorted(folder.glob(f"{prefix}_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    return files[0] if files else None


def should_backup(folder: Path, prefix: str, interval_days: float, now_ts: float | None = None) -> bool:
    if interval_days <= 0:
        return True
    latest = latest_backup(folder, prefix)
    if not latest:
        return True
    now = time.time() if now_ts is None else now_ts
    return (now - latest.stat().st_mtime) >= interval_days * 86400


def run_backup(targets: list[str], backup_dir: Path = DEFAULT_BACKUP_DIR,
               force: bool = False, verify_only: bool = False) -> dict:
    backup_dir.mkdir(parents=True, exist_ok=True)
    summary = {"started_at": datetime.now().isoformat(timespec="seconds"),
               "verify_only": verify_only, "results": {}}
    ok = True
    for name in targets:
        spec = TARGETS.get(name)
        if not spec:
            summary["results"][name] = {"status": "failed", "error": "未知目标"}
            ok = False
            continue
        folder = backup_dir / name
        prefix, keep = spec["prefix"], spec["keep"]
        if verify_only:
            latest = latest_backup(folder, prefix)
            if not latest:
                summary["results"][name] = {"status": "failed", "error": "无可用备份"}
                ok = False
                continue
            try:
                chk = verify_sqlite(latest, spec["tables"])
                summary["results"][name] = {"status": "ok", "backup": str(latest), **chk}
            except Exception as e:
                summary["results"][name] = {"status": "failed", "backup": str(latest), "error": str(e)[:200]}
                ok = False
            continue
        if not force and not should_backup(folder, prefix, spec["interval_days"]):
            latest = latest_backup(folder, prefix)
            summary["results"][name] = {"status": "skipped_recent", "backup": str(latest)}
            continue
        dst = folder / f"{prefix}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db"
        try:
            res = backup_sqlite(spec["src"], dst, spec["tables"])
            res["status"] = "ok"
            res["removed"] = rotate_backups(folder, prefix, keep)
            summary["results"][name] = res
        except Exception as e:
            summary["results"][name] = {"status": "failed", "error": str(e)[:300]}
            ok = False
    summary["status"] = "ok" if ok else "failed"
    summary["finished_at"] = datetime.now().isoformat(timespec="seconds")
    report = backup_dir / "backup_report.json"
    report.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def main() -> int:
    ap = argparse.ArgumentParser(description="数据库备份与恢复校验")
    ap.add_argument("--targets", default="research,tdx", help="research,tdx")
    ap.add_argument("--backup-dir", default=str(DEFAULT_BACKUP_DIR))
    ap.add_argument("--force", action="store_true", help="忽略周期限制立即备份")
    ap.add_argument("--verify-only", action="store_true", help="不新建备份，仅校验最新备份（恢复演练）")
    args = ap.parse_args()
    targets = [x.strip() for x in args.targets.split(",") if x.strip()]
    summary = run_backup(targets, Path(args.backup_dir), force=args.force,
                         verify_only=args.verify_only)
    _log(f"备份结果: status={summary['status']} results="
         + json.dumps({k: {kk: vv for kk, vv in v.items() if kk in ('status', 'size_mb', 'integrity', 'removed')}
                       for k, v in summary['results'].items()}, ensure_ascii=False))
    return 0 if summary["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
