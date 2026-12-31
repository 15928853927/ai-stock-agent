"""
intraday_collector.py — 竞价/尾盘盘中快照采集与持久化

- 生产运行：按策略时间窗调用腾讯批量快照（网络），落盘 JSONL + 采集摘要
- 离线/测试：支持注入 provider 或从已有文件加载，严禁把盘后数据伪装成盘中实时数据
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

from src.data import market_rules
from src.strategy import features as feat_mod
from src.strategy.schema import BASE_DIR, CN_TZ, STRATEGY_IDS, atomic_write_json, atomic_write_text, iso_now, now_cn

SNAPSHOT_DIR = BASE_DIR / "data" / "state" / "intraday"
WINDOWS = {
    "auction_momentum": ("09:15", "09:35"),
    "tail_1430": ("14:25", "14:55"),
    "swing_selector": ("15:00", "15:30"),
}
_CODE_RE = re.compile(r"^(sh|sz|bj)\d{6}$")


def _in_window(strategy_id: str, dt: datetime) -> bool:
    start, end = WINDOWS[strategy_id]
    hm = dt.strftime("%H:%M")
    return start <= hm <= end


def _symbol_is_current(meta: dict, trade_date: str | None, max_stale_days: int = 30) -> bool:
    """过滤本地 symbols 中已退市/长期无行情的陈旧代码，避免污染采集覆盖率分母。"""
    if not trade_date:
        return True
    last = meta.get("last_date")
    if not last:
        return True
    try:
        ref = datetime.strptime(str(trade_date)[:10], "%Y-%m-%d").date()
        ld = datetime.strptime(str(last)[:10], "%Y-%m-%d").date()
        return (ref - ld).days <= max_stale_days
    except ValueError:
        return True


def candidate_codes(rules: dict, strategy_id: str, trade_date: str | None = None) -> list[str]:
    cfg = rules.get(strategy_id) or {}
    allowed = set(cfg.get("allowed_boards") or ["sh_main", "sz_main"])
    sym = feat_mod.load_symbol_meta()
    codes = [c for c, m in sym.items()
             if m.get("board") in allowed and _CODE_RE.match(c or "")
             and _symbol_is_current(m, trade_date)]
    codes.sort()
    return codes


def snapshot_file(strategy_id: str, trade_date: str, root: Path | None = None) -> Path:
    base = Path(root) if root else SNAPSHOT_DIR
    return base / f"{trade_date}_{strategy_id}.jsonl"


def collect_snapshot(strategy_id: str, *, trade_date: str, as_of: str | None = None,
                     codes: list[str] | None = None, rules: dict | None = None,
                     provider=None, now: datetime | None = None,
                     allow_out_of_window: bool = False, root: Path | None = None,
                     retries: int = 1) -> dict:
    if strategy_id not in STRATEGY_IDS:
        raise ValueError(f"未知策略: {strategy_id}")
    rules = rules or feat_mod.load_rules()
    cfg = rules.get(strategy_id) or {}
    if not cfg.get("enabled", True):
        return {"strategy_id": strategy_id, "trade_date": trade_date, "rows": [], "requested": 0,
                "collected": 0, "coverage": 0.0, "status": "disabled"}
    as_of = as_of or iso_now()
    now_dt = now or now_cn()
    in_win = _in_window(strategy_id, now_dt)
    if not in_win and not allow_out_of_window:
        raise ValueError(f"{strategy_id} 当前不在采集时间窗 {WINDOWS[strategy_id]}，"
                         "如需盘后离线模拟请显式 allow_out_of_window=True")
    codes = list(codes) if codes is not None else candidate_codes(rules, strategy_id, trade_date)
    codes = [c for c in codes if _CODE_RE.match(str(c))]
    requested = len(codes)
    if provider is None:
        def provider(cs):
            return feat_mod.fetch_live_quotes(cs)
    collected: dict[str, dict] = {}
    if requested:
        got = provider(codes) or {}
        for code in codes:
            row = got.get(code)
            if isinstance(row, dict) and row.get("price") is not None:
                d = dict(row)
                d["code"] = code
                d.setdefault("timestamp", as_of)
                collected[code] = d
        # 缺失重试（只重试缺失，不夸大覆盖率）
        for _ in range(max(0, int(retries))):
            missing = [c for c in codes if c not in collected]
            if not missing:
                break
            more = provider(missing) or {}
            for code in missing:
                row = more.get(code)
                if isinstance(row, dict) and row.get("price") is not None:
                    d = dict(row)
                    d["code"] = code
                    d.setdefault("timestamp", as_of)
                    collected[code] = d
    rows = [collected[c] for c in codes if c in collected]
    coverage = round(len(rows) / requested, 4) if requested else 0.0
    phase = "live_intraday" if in_win else "offline_simulation"
    source = "tencent_qt_batch" if in_win else "tencent_qt_batch_offline_sim"
    if not in_win:
        for r in rows:
            r.setdefault("data_source", source)
            r["session_phase"] = "offline_simulation"
    path = snapshot_file(strategy_id, trade_date, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + ("\n" if rows else "")
    atomic_write_text(path, text)
    summary = {
        "strategy_id": strategy_id,
        "trade_date": trade_date,
        "as_of": as_of,
        "collected_at": now_dt.isoformat(timespec="seconds"),
        "requested": requested,
        "collected": len(rows),
        "coverage": coverage,
        "missing_codes": [c for c in codes if c not in collected][:50],
        "missing_count": requested - len(rows),
        "in_window": in_win,
        "session_phase": phase,
        "source": source,
        "snapshot_path": str(path),
        "rows": rows,
    }
    atomic_write_json(path.with_suffix(".summary.json"),
                      {k: v for k, v in summary.items() if k != "rows"})
    return summary


def load_snapshot_meta(strategy_id: str, trade_date: str, root: Path | None = None) -> dict:
    p = snapshot_file(strategy_id, trade_date, root).with_suffix(".summary.json")
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return {}


def load_snapshot(strategy_id: str, trade_date: str, root: Path | None = None) -> list[dict]:
    p = snapshot_file(strategy_id, trade_date, root)
    if not p.exists():
        return []
    rows = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows
