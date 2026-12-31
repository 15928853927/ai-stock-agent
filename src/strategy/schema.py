"""
schema.py — 盘中策略产物统一契约（版本化、原子写入、只读校验）

策略：auction_momentum（09:15-09:25 竞价选股）、tail_1430（14:25-14:55 尾盘选股）
所有策略结果只写 data/output/strategy/ 下的独立 JSON，不覆盖现有 rebalance_plan.json。
"""
from __future__ import annotations

import json
import math
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent.parent
STRATEGY_IDS = ("auction_momentum", "tail_1430", "swing_selector")
STRATEGY_OUTPUT_DIR = BASE_DIR / "data" / "output" / "strategy"
STRATEGY_HISTORY_DIR = STRATEGY_OUTPUT_DIR / "history"
SCHEMA_VERSION = "1.0"
PLAN_STATUSES = {"ok", "degraded", "stale", "disabled", "error"}
CN_TZ = timezone(timedelta(hours=8))


def now_cn() -> datetime:
    return datetime.now(CN_TZ)


def iso_now() -> str:
    return now_cn().isoformat(timespec="seconds")


def parse_iso(value: str) -> datetime | None:
    if not value:
        return None
    try:
        s = str(value).replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=CN_TZ)
        return dt.astimezone(CN_TZ)
    except (ValueError, TypeError):
        return None


def latest_plan_path(strategy_id: str, base_dir: Path | None = None) -> Path:
    if strategy_id not in STRATEGY_IDS:
        raise ValueError(f"未知策略: {strategy_id}")
    root = Path(base_dir) if base_dir else BASE_DIR
    return root / "data" / "output" / "strategy" / f"{strategy_id}_latest.json"


def history_plan_path(strategy_id: str, trade_date: str, base_dir: Path | None = None) -> Path:
    if strategy_id not in STRATEGY_IDS:
        raise ValueError(f"未知策略: {strategy_id}")
    if not _valid_date(trade_date):
        raise ValueError("trade_date 需为 YYYY-MM-DD")
    root = Path(base_dir) if base_dir else BASE_DIR
    return root / "data" / "output" / "strategy" / "history" / strategy_id / f"{trade_date}.json"


def _valid_date(s: str) -> bool:
    try:
        datetime.strptime(str(s), "%Y-%m-%d")
        return True
    except (ValueError, TypeError):
        return False


def atomic_write_json(path: Path, obj: dict) -> None:
    """同目录临时文件 + fsync + os.replace，保证读者不会读到半截 JSON。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_text(path: Path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".md", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def build_plan(*, strategy_id: str, trade_date: str, as_of: str, generated_at: str | None = None,
               expires_at: str | None = None, status: str = "ok",
               data_quality: dict | None = None, market_regime: dict | None = None,
               candidates: list[dict] | None = None, warnings: list[str] | None = None,
               evolution: dict | None = None, session_phase: str = "live_intraday",
               extra: dict | None = None) -> dict:
    if strategy_id not in STRATEGY_IDS:
        raise ValueError(f"未知策略: {strategy_id}")
    if status not in PLAN_STATUSES:
        raise ValueError(f"非法 status: {status}")
    plan = {
        "schema_version": SCHEMA_VERSION,
        "strategy_id": strategy_id,
        "trade_date": trade_date,
        "as_of": as_of,
        "generated_at": generated_at or iso_now(),
        "expires_at": expires_at,
        "status": status,
        "paper_only": True,
        "session_phase": session_phase,
        "data_quality": data_quality or {},
        "market_regime": market_regime or {},
        "candidates": candidates or [],
        "warnings": warnings or [],
        "evolution": evolution or {},
        "disclaimer": "仅为量化研究/模拟参考，不构成投资建议或收益承诺；实盘需人工确认并自行承担风险。",
    }
    if extra:
        for k, v in extra.items():
            if k not in plan:
                plan[k] = v
    return plan


def validate_plan(plan: dict) -> list[str]:
    errors: list[str] = []
    if not isinstance(plan, dict):
        return ["plan 不是 JSON 对象"]
    required = ("schema_version", "strategy_id", "trade_date", "as_of", "generated_at",
                "status", "candidates", "data_quality", "disclaimer")
    for k in required:
        if k not in plan:
            errors.append(f"缺少字段: {k}")
    if plan.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version 不匹配: {plan.get('schema_version')}")
    if plan.get("strategy_id") not in STRATEGY_IDS:
        errors.append("strategy_id 非法")
    if plan.get("status") not in PLAN_STATUSES:
        errors.append("status 非法")
    if not _valid_date(plan.get("trade_date", "")):
        errors.append("trade_date 非法")
    if parse_iso(plan.get("as_of", "")) is None:
        errors.append("as_of 非法")
    if parse_iso(plan.get("generated_at", "")) is None:
        errors.append("generated_at 非法")
    cands = plan.get("candidates")
    if not isinstance(cands, list):
        errors.append("candidates 需为数组")
        return errors
    seen_codes: set[str] = set()
    for idx, c in enumerate(cands):
        if not isinstance(c, dict):
            errors.append(f"candidates[{idx}] 不是对象")
            continue
        for key in ("code", "name", "rank", "score", "reference_price", "suggested_qty",
                    "position_weight", "reasons", "risk_flags"):
            if key not in c:
                errors.append(f"candidates[{idx}] 缺少 {key}")
        code = str(c.get("code", ""))
        if not code:
            errors.append(f"candidates[{idx}] code 为空")
        elif code in seen_codes:
            errors.append(f"candidates[{idx}] code 重复: {code}")
        seen_codes.add(code)
        for num_key in ("score", "reference_price", "position_weight"):
            v = c.get(num_key)
            if v is not None and (not isinstance(v, (int, float)) or not math.isfinite(float(v))):
                errors.append(f"candidates[{idx}].{num_key} 非有限数值")
        qty = c.get("suggested_qty")
        if qty is not None and (not isinstance(qty, int) or qty < 0 or qty % 100 != 0):
            errors.append(f"candidates[{idx}].suggested_qty 需为非负 100 整数倍")
    return errors


def load_json(path: Path) -> dict | None:
    try:
        obj = json.loads(Path(path).read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else None
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def save_plan(plan: dict, base_dir: Path | None = None, write_history: bool = True) -> tuple[Path, Path | None]:
    errors = validate_plan(plan)
    if errors:
        raise ValueError("策略产物校验失败: " + "; ".join(errors[:5]))
    lp = latest_plan_path(plan["strategy_id"], base_dir)
    atomic_write_json(lp, plan)
    hp = None
    if write_history and _valid_date(plan.get("trade_date", "")):
        hp = history_plan_path(plan["strategy_id"], plan["trade_date"], base_dir)
        atomic_write_json(hp, plan)
    return lp, hp


def load_latest_plan(strategy_id: str, base_dir: Path | None = None) -> dict | None:
    return load_json(latest_plan_path(strategy_id, base_dir))


def load_history_plan(strategy_id: str, trade_date: str, base_dir: Path | None = None) -> dict | None:
    try:
        return load_json(history_plan_path(strategy_id, trade_date, base_dir))
    except ValueError:
        return None


def list_plans(base_dir: Path | None = None) -> list[dict]:
    out = []
    for sid in STRATEGY_IDS:
        plan = load_latest_plan(sid, base_dir)
        if plan is None:
            out.append({"strategy_id": sid, "exists": False, "status": "missing"})
        else:
            out.append({
                "strategy_id": sid,
                "exists": True,
                "status": plan.get("status"),
                "trade_date": plan.get("trade_date"),
                "as_of": plan.get("as_of"),
                "generated_at": plan.get("generated_at"),
                "expires_at": plan.get("expires_at"),
                "candidate_count": len(plan.get("candidates") or []),
                "evolution_version": (plan.get("evolution") or {}).get("version"),
            })
    return out
