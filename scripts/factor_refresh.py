"""
factor_refresh.py — 因子权重定期刷新 + 晋升闸门 (P7)

流程:
  1) 读取/初始化注册表 data/research/factor_model_registry.json
  2) --if-due 时检查距上次检查是否已满 20 个交易日, 未满则跳过
  3) 以 candidate 路径重跑 scripts/factor_walkforward.py (不直接覆盖生效模型)
  4) 纯逻辑闸门判定 promote / pending / reject; 仅 promote 时备份并替换 config/factor_model.json
  5) 过程日志追加 logs/factor_refresh.log

用法:
  python scripts/factor_refresh.py --if-due     # 供日终任务每日调用, 到期才真正刷新
  python scripts/factor_refresh.py --force      # 立即执行一次候选评估
  python scripts/factor_refresh.py --init-registry
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from src.factor import promotion  # noqa: E402
from src import forward_ledger  # noqa: E402

REGISTRY_PATH = BASE_DIR / "data" / "research" / "factor_model_registry.json"
ACTIVE_MODEL_PATH = BASE_DIR / "config" / "factor_model.json"
ACTIVE_REPORT_PATH = BASE_DIR / "data" / "research" / "factor_walkforward_active.json"
CURRENT_REPORT_PATH = BASE_DIR / "data" / "research" / "factor_walkforward.json"
CANDIDATE_REPORT_PATH = BASE_DIR / "data" / "research" / "factor_walkforward_candidate.json"
CANDIDATE_MODEL_PATH = BASE_DIR / "data" / "research" / "factor_model_candidate.json"
HISTORY_DIR = BASE_DIR / "data" / "research" / "factor_model_history"
LOG_PATH = BASE_DIR / "logs" / "factor_refresh.log"
DUE_TRADING_DAYS = 20


def _log(msg: str) -> None:
    line = f"[{datetime.now().isoformat(timespec='seconds')}] {msg}"
    print(line, flush=True)
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def _load_json(path: Path) -> dict | None:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_json(path: Path, obj: dict) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def init_registry(*, registry_path: Path = REGISTRY_PATH,
                  active_model_path: Path = ACTIVE_MODEL_PATH,
                  active_report_path: Path = ACTIVE_REPORT_PATH,
                  current_report_path: Path = CURRENT_REPORT_PATH,
                  now: str | None = None, force: bool = False) -> dict:
    """以当前生效模型 + 对应 walkforward 报告初始化注册表。"""
    now = now or datetime.now().isoformat(timespec="seconds")
    if registry_path.exists() and not force:
        obj = _load_json(registry_path)
        if isinstance(obj, dict):
            return obj
    model = _load_json(active_model_path) or {}
    report = _load_json(active_report_path) or _load_json(current_report_path) or {}
    if report and not active_report_path.exists() and current_report_path.exists():
        active_report_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(current_report_path, active_report_path)
    metrics = promotion.extract_metrics(report, model)
    reg = {
        "active": {
            "model_path": str(active_model_path),
            "report_snapshot": str(active_report_path),
            "metrics": metrics,
            "promoted_at": now,
            "generated_at": model.get("generated_at"),
        },
        "pending": None,
        "last_check_date": date.today().isoformat(),
        "created_at": now,
        "history": [{"time": now, "action": "init", "reasons": ["初始化注册表"], "metrics": metrics}],
    }
    _write_json(registry_path, reg)
    return reg


def is_due(registry: dict, today: str | None = None, *,
           min_trading_days: int = DUE_TRADING_DAYS,
           calendar: list[str] | None = None) -> tuple[bool, int]:
    """距上次检查是否已满 min_trading_days 个交易日。返回 (是否到期, 已过交易日数)。"""
    today = today or date.today().isoformat()
    last = str(registry.get("last_check_date") or "")
    if not last:
        return True, min_trading_days
    cal = calendar if calendar is not None else forward_ledger.build_calendar()
    elapsed = sum(1 for d in cal if last < d <= today)
    return elapsed >= min_trading_days, elapsed


def run_candidate_walkforward(timeout: int | None = None) -> bool:
    """以 candidate 路径重跑 walkforward (不覆盖生效模型)。"""
    env = dict(os.environ)
    timeout = timeout or int(os.environ.get("AI_STOCK_FACTOR_TIMEOUT", "1800") or "1800")
    cmd = [
        sys.executable, str(BASE_DIR / "scripts" / "factor_walkforward.py"),
        "--output", str(CANDIDATE_REPORT_PATH),
        "--model-path", str(CANDIDATE_MODEL_PATH),
    ]
    try:
        proc = subprocess.run(cmd, cwd=str(BASE_DIR), capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        _log(f"候选 walkforward TIMEOUT ({timeout}s)")
        return False
    except OSError as e:
        _log(f"候选 walkforward 启动失败: {type(e).__name__}: {e}")
        return False
    for line in (proc.stdout or "").strip().splitlines()[-4:]:
        _log(f"candidate | {line}")
    if proc.returncode != 0:
        for line in (proc.stderr or "").strip().splitlines()[-4:]:
            _log(f"candidate stderr | {line}")
        _log(f"候选 walkforward 失败 exit={proc.returncode}")
        return False
    return CANDIDATE_REPORT_PATH.exists() and CANDIDATE_MODEL_PATH.exists()


def refresh(*, force: bool = False, if_due: bool = False, today: str | None = None,
            registry_path: Path = REGISTRY_PATH, active_model_path: Path = ACTIVE_MODEL_PATH,
            active_report_path: Path = ACTIVE_REPORT_PATH, candidate_report_path: Path = CANDIDATE_REPORT_PATH,
            candidate_model_path: Path = CANDIDATE_MODEL_PATH, history_dir: Path = HISTORY_DIR,
            run_walkforward=None, calendar: list[str] | None = None,
            gate_cfg: dict | None = None) -> dict:
    """刷新入口; run_walkforward 可注入(测试用)。返回结果摘要。"""
    now = datetime.now().isoformat(timespec="seconds")
    today = today or now[:10]
    reg = init_registry(registry_path=registry_path, active_model_path=active_model_path,
                        active_report_path=active_report_path, now=now)
    if if_due and not force:
        due, elapsed = is_due(reg, today, calendar=calendar)
        if not due:
            _log(f"未到刷新窗口: 距上次检查 {elapsed} 个交易日 < {DUE_TRADING_DAYS}, 跳过")
            return {"status": "skipped_not_due", "elapsed_trading_days": elapsed, "decision": None}
    ok = run_walkforward() if run_walkforward else run_candidate_walkforward()
    if not ok:
        hist = list(reg.get("history") or [])
        hist.append({"time": now, "action": "error", "reasons": ["候选 walkforward 运行失败"]})
        reg["history"] = hist[-100:]
        _write_json(registry_path, reg)
        fixed = {**reg, "last_check_date": today}
        _write_json(registry_path, fixed)
        return {"status": "walkforward_failed", "decision": None}

    cand_report = _load_json(candidate_report_path) or {}
    cand_model = _load_json(candidate_model_path) or {}
    active_metrics = ((reg.get("active") or {}).get("metrics")) or {}
    cand_metrics = promotion.extract_metrics(cand_report, cand_model)
    decision = promotion.decide_promotion(cand_metrics, active_metrics, reg.get("pending"),
                                          cfg=gate_cfg, now=now)
    reg = promotion.apply_promotion(
        decision, reg, candidate_model_path=candidate_model_path,
        candidate_report_path=candidate_report_path, active_model_path=active_model_path,
        active_report_path=active_report_path, history_dir=history_dir, now=now)
    reg["last_check_date"] = today
    _write_json(registry_path, reg)
    act = decision.get("decision")
    if act == "promote":
        _log(f"候选晋升 ACTIVE: {decision.get('reasons')}; weights={cand_metrics.get('weights')}")
    elif act == "pending":
        _log(f"候选待定 PENDING (需连续2窗口): {decision.get('reasons')}")
    else:
        _log(f"候选被拒 REJECT: {decision.get('reasons')}")
    return {"status": "ok", "decision": act, "reasons": decision.get("reasons"),
            "candidate_metrics": cand_metrics, "active_metrics": active_metrics,
            "pending": reg.get("pending")}


def main() -> int:
    ap = argparse.ArgumentParser(description="因子权重刷新与晋升闸门")
    ap.add_argument("--if-due", action="store_true", help="仅在距上次检查满 20 个交易日时刷新")
    ap.add_argument("--force", action="store_true", help="忽略窗口限制立即刷新")
    ap.add_argument("--init-registry", action="store_true", help="仅初始化注册表后退出")
    args = ap.parse_args()
    if args.init_registry:
        reg = init_registry(force=False)
        _log(f"注册表已就绪: {REGISTRY_PATH}")
        print(json.dumps((reg.get("active") or {}).get("metrics"), ensure_ascii=False, indent=2))
        return 0
    res = refresh(force=args.force, if_due=args.if_due)
    print(json.dumps({k: res.get(k) for k in ("status", "decision", "reasons", "elapsed_trading_days")},
                     ensure_ascii=False, indent=2))
    return 0 if res.get("status") in ("ok", "skipped_not_due") else 1


if __name__ == "__main__":
    raise SystemExit(main())
