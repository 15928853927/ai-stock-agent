"""
evolution.py — 两个盘中策略的自主进化内核（经验库 + 自动调参 + 逻辑迭代 + 回滚）

设计边界:
  - 只允许在 config/rules.json → evolution.param_bounds 内调整参数，不允许关闭硬风控/硬过滤
  - 使用历史信号特征快照 + 已结算 T+1 收益做离线重放比较（champion/challenger）
  - 自动晋升/回滚全程写入 evolution_log，可审计、可复现；无人工触发入口依赖
  - 即使没有新样本，也会记录 insufficient_samples，不会盲目改变参数
"""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime
from pathlib import Path

from src.strategy.schema import BASE_DIR, STRATEGY_IDS, iso_now, now_cn, parse_iso


def _load_rules() -> dict:
    return json.loads((BASE_DIR / "config" / "rules.json").read_text(encoding="utf-8"))


class StrategyEvolution:
    def __init__(self, db_path: str | Path | None = None, config: dict | None = None,
                 rules: dict | None = None):
        self.rules = rules or _load_rules()
        self.config = dict((self.rules.get("evolution") or {}) if config is None else config)
        p = db_path or self.config.get("experience_db") or "data/state/strategy_evolution.db"
        p = Path(p)
        if not p.is_absolute():
            p = BASE_DIR / p
        self.db_path = p
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.row_factory = sqlite3.Row
        return conn

    def _db(self):
        from contextlib import contextmanager

        @contextmanager
        def cm():
            conn = self._connect()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return cm()

    def _ensure_schema(self) -> None:
        with self._db() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS strategy_versions (
                  strategy_id TEXT NOT NULL,
                  version TEXT NOT NULL,
                  params_json TEXT NOT NULL,
                  logic_profile TEXT NOT NULL,
                  parent_version TEXT,
                  created_at TEXT NOT NULL,
                  active INTEGER NOT NULL DEFAULT 0,
                  metrics_json TEXT,
                  reason TEXT,
                  PRIMARY KEY (strategy_id, version)
                );
                CREATE TABLE IF NOT EXISTS strategy_signals (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  strategy_id TEXT NOT NULL,
                  trade_date TEXT NOT NULL,
                  as_of TEXT NOT NULL,
                  code TEXT NOT NULL,
                  score REAL,
                  price REAL,
                  version TEXT,
                  features_json TEXT NOT NULL,
                  outcome_1d REAL,
                  outcome_3d REAL,
                  outcome_at TEXT,
                  created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_signals_strategy_date
                  ON strategy_signals(strategy_id, trade_date);
                CREATE TABLE IF NOT EXISTS evolution_log (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  ts TEXT NOT NULL,
                  strategy_id TEXT NOT NULL,
                  action TEXT NOT NULL,
                  detail_json TEXT,
                  metrics_json TEXT,
                  latency_ms REAL
                );
                CREATE TABLE IF NOT EXISTS collection_runs (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  ts TEXT NOT NULL,
                  strategy_id TEXT NOT NULL,
                  trade_date TEXT NOT NULL,
                  requested INTEGER,
                  collected INTEGER,
                  coverage REAL,
                  source TEXT
                );
                """
            )

    # ---------- 版本管理 ----------
    def ensure_strategy(self, strategy_id: str, base_params: dict | None = None) -> dict:
        if strategy_id not in STRATEGY_IDS:
            raise ValueError(f"未知策略: {strategy_id}")
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM strategy_versions WHERE strategy_id=? AND active=1 LIMIT 1",
                (strategy_id,)).fetchone()
            if row:
                return self._row_to_version(row)
            base = dict(base_params if base_params is not None else (self.rules.get(strategy_id) or {}))
            profiles = self.config.get("logic_profiles") or ["linear_v1", "trend_tilt_v2"]
            profile = profiles[0]
            ts = iso_now()
            conn.execute(
                "INSERT INTO strategy_versions(strategy_id, version, params_json, logic_profile,"
                " parent_version, created_at, active, metrics_json, reason) VALUES (?,?,?,?,?,?,?,?,?)",
                (strategy_id, "v1", json.dumps(base, ensure_ascii=False), profile, None,
                 ts, 1, "{}", "initial"))
            self._log_conn(conn, strategy_id, "init", {"version": "v1", "logic_profile": profile})
            conn.commit()
        return self.get_active(strategy_id)

    @staticmethod
    def _row_to_version(row: sqlite3.Row | dict) -> dict:
        d = dict(row)
        try:
            params = json.loads(d.get("params_json") or "{}")
        except ValueError:
            params = {}
        try:
            metrics = json.loads(d.get("metrics_json") or "{}")
        except ValueError:
            metrics = {}
        return {
            "strategy_id": d["strategy_id"],
            "version": d["version"],
            "params": params,
            "logic_profile": d.get("logic_profile") or "linear_v1",
            "parent_version": d.get("parent_version"),
            "created_at": d.get("created_at"),
            "active": bool(d.get("active")),
            "metrics": metrics,
            "reason": d.get("reason"),
        }

    def get_active(self, strategy_id: str) -> dict | None:
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM strategy_versions WHERE strategy_id=? AND active=1 LIMIT 1",
                (strategy_id,)).fetchone()
            return self._row_to_version(row) if row else None

    def list_versions(self, strategy_id: str) -> list[dict]:
        with self._db() as conn:
            rows = conn.execute(
                "SELECT * FROM strategy_versions WHERE strategy_id=? ORDER BY rowid",
                (strategy_id,)).fetchall()
            return [self._row_to_version(r) for r in rows]

    def activate_version(self, strategy_id: str, version: str, reason: str = "manual_restore") -> dict:
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM strategy_versions WHERE strategy_id=? AND version=?",
                (strategy_id, version)).fetchone()
            if not row:
                raise ValueError(f"版本不存在: {strategy_id}/{version}")
            conn.execute("UPDATE strategy_versions SET active=0 WHERE strategy_id=?", (strategy_id,))
            conn.execute("UPDATE strategy_versions SET active=1 WHERE strategy_id=? AND version=?",
                         (strategy_id, version))
            self._log_conn(conn, strategy_id, "activate", {"version": version, "reason": reason})
        return self.get_active(strategy_id)

    # ---------- 经验数据 ----------
    def _log_conn(self, conn: sqlite3.Connection, strategy_id: str, action: str,
                  detail: dict | None = None, metrics: dict | None = None,
                  latency_ms: float | None = None, ts: str | None = None) -> None:
        conn.execute(
            "INSERT INTO evolution_log(ts, strategy_id, action, detail_json, metrics_json, latency_ms)"
            " VALUES (?,?,?,?,?,?)",
            (ts or iso_now(), strategy_id, action,
             json.dumps(detail or {}, ensure_ascii=False, default=str),
             json.dumps(metrics or {}, ensure_ascii=False, default=str), latency_ms))

    def log(self, strategy_id: str, action: str, detail: dict | None = None,
            metrics: dict | None = None, latency_ms: float | None = None,
            ts: str | None = None) -> None:
        with self._db() as conn:
            self._log_conn(conn, strategy_id, action, detail, metrics, latency_ms, ts)

    def record_collection(self, strategy_id: str, trade_date: str, requested: int,
                          collected: int, coverage: float, source: str = "",
                          ts: str | None = None) -> None:
        with self._db() as conn:
            conn.execute(
                "INSERT INTO collection_runs(ts, strategy_id, trade_date, requested, collected,"
                " coverage, source) VALUES (?,?,?,?,?,?,?)",
                (ts or iso_now(), strategy_id, trade_date, int(requested), int(collected),
                 float(coverage), source))

    def latest_collection(self, strategy_id: str) -> dict | None:
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM collection_runs WHERE strategy_id=? ORDER BY id DESC LIMIT 1",
                (strategy_id,)).fetchone()
            return dict(row) if row else None

    def record_signals(self, strategy_id: str, trade_date: str, as_of: str,
                       signals: list[dict], version: str | None = None,
                       ts: str | None = None) -> int:
        if strategy_id not in STRATEGY_IDS:
            raise ValueError(f"未知策略: {strategy_id}")
        active = None
        if not version:
            active = self.get_active(strategy_id)
            version = (active or {}).get("version") or "v1"
        now_ts = ts or iso_now()
        n = 0
        existing = set()
        with self._db() as conn:
            rows = conn.execute(
                "SELECT code FROM strategy_signals WHERE strategy_id=? AND trade_date=?",
                (strategy_id, trade_date)).fetchall()
            existing = {r["code"] for r in rows}
            for sig in signals:
                code = str(sig.get("code") or "")
                if not code or code in existing:
                    continue
                features = sig.get("features") if isinstance(sig.get("features"), dict) else {}
                conn.execute(
                    "INSERT INTO strategy_signals(strategy_id, trade_date, as_of, code, score,"
                    " price, version, features_json, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (strategy_id, trade_date, as_of, code,
                     float(sig.get("score") or 0), float(sig.get("price") or sig.get("reference_price") or 0),
                     version, json.dumps(features, ensure_ascii=False, default=str), now_ts))
                existing.add(code)
                n += 1
        return n

    def ingest_outcomes(self, strategy_id: str, trade_date: str,
                        outcomes: dict[str, dict], at: datetime | None = None,
                        auto_evolve: bool = True) -> dict:
        """写入已结算的 T+1/T+3 收益，并自动触发参数/逻辑进化（测量响应延迟）。"""
        t0 = time.perf_counter()
        start_dt = at or now_cn()
        updated = 0
        with self._db() as conn:
            rows = conn.execute(
                "SELECT id, code FROM strategy_signals WHERE strategy_id=? AND trade_date=?"
                " AND outcome_1d IS NULL", (strategy_id, trade_date)).fetchall()
            for r in rows:
                out = outcomes.get(r["code"]) or {}
                r1 = out.get("return_1d", out.get("outcome_1d"))
                r3 = out.get("return_3d", out.get("outcome_3d"))
                if r1 is None and r3 is None:
                    continue
                conn.execute(
                    "UPDATE strategy_signals SET outcome_1d=?, outcome_3d=?, outcome_at=?"
                    " WHERE id=?",
                    (r1, r3, start_dt.isoformat(timespec="seconds"), r["id"]))
                updated += 1
        result = {"strategy_id": strategy_id, "trade_date": trade_date, "updated": updated}
        if auto_evolve:
            evo = self.evolve(strategy_id, now=start_dt, trigger="auto_outcome")
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            result["evolution"] = evo
            result["latency_ms"] = round(elapsed_ms, 3)
            max_ms = float(self.config.get("max_response_latency_seconds", 300)) * 1000.0
            if elapsed_ms > max_ms:
                self.log(strategy_id, "latency_violation",
                         {"elapsed_ms": elapsed_ms, "limit_ms": max_ms})
                result["latency_ok"] = False
            else:
                result["latency_ok"] = True
        else:
            result["latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
            result["latency_ok"] = True
        return result

    # ---------- 指标与离线重放 ----------
    def _settled_signals(self, strategy_id: str) -> list[dict]:
        with self._db() as conn:
            rows = conn.execute(
                "SELECT * FROM strategy_signals WHERE strategy_id=? AND outcome_1d IS NOT NULL"
                " ORDER BY trade_date, id", (strategy_id,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["features"] = json.loads(d.get("features_json") or "{}")
            except ValueError:
                d["features"] = {}
            out.append(d)
        return out

    def _engine_module(self, strategy_id: str):
        if strategy_id == "auction_momentum":
            from src.strategy import auction_momentum as mod
            return mod
        if strategy_id == "tail_1430":
            from src.strategy import tail_1430 as mod
            return mod
        if strategy_id == "swing_selector":
            from src.strategy import swing_selector as mod
            return mod
        raise ValueError(f"未知策略: {strategy_id}")

    @staticmethod
    def _metrics_from_returns(returns: list[float]) -> dict:
        if not returns:
            return {"n_trades": 0, "win_rate": 0.0, "avg_return": 0.0,
                    "profit_factor": 0.0, "max_drawdown": 0.0}
        wins = [r for r in returns if r > 0]
        losses = [r for r in returns if r <= 0]
        gross_win = sum(wins)
        gross_loss = abs(sum(losses))
        pf = (gross_win / gross_loss) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)
        cum = 0.0
        peak = 0.0
        max_dd = 0.0
        for r in returns:
            cum += r
            peak = max(peak, cum)
            max_dd = min(max_dd, cum - peak)
        return {
            "n_trades": len(returns),
            "win_rate": round(len(wins) / len(returns), 4),
            "avg_return": round(sum(returns) / len(returns), 6),
            "profit_factor": round(pf, 4),
            "max_drawdown": round(abs(max_dd), 6),
        }

    def replay(self, strategy_id: str, params: dict, logic_profile: str,
               signals: list[dict] | None = None) -> dict:
        """在已记录特征上按候选参数/逻辑剖面重放，返回扣成本后的组合指标。"""
        rows = signals if signals is not None else self._settled_signals(strategy_id)
        if not rows:
            return {"n_trades": 0, "n_days": 0, "win_rate": 0.0, "avg_net_return": 0.0,
                    "avg_gross_return": 0.0, "profit_factor": 0.0, "max_drawdown": 0.0,
                    "objective": 0.0, "eligible": False}
        mod = self._engine_module(strategy_id)
        cost = float((self.rules.get("strategy_budget") or {}).get("round_trip_cost", 0.004))
        max_pos = max(1, int(params.get("max_positions", 2)))
        by_date: dict[str, list[dict]] = {}
        for r in rows:
            if r.get("outcome_1d") is None:
                continue
            by_date.setdefault(r["trade_date"], []).append(r)
        selected_returns: list[float] = []
        n_days = 0
        for dt in sorted(by_date):
            day = by_date[dt]
            scored = []
            for r in day:
                f = dict(r.get("features") or {})
                f.setdefault("code", r.get("code"))
                is_proxy = bool(f.get("proxy_mode"))
                if strategy_id == "auction_momentum" and "proxy_mode" not in f:
                    # 兼容此前记录的盘后代理信号：真实 9:25 竞价量比必在 [0.08, 0.25]，超出即非实时竞价口径
                    vr = f.get("auction_vol_ratio")
                    is_proxy = vr is None or vr < 0.08 or vr > 0.25
                if strategy_id == "auction_momentum":
                    try:
                        reasons = mod.filter_features(f, params, proxy=is_proxy)
                    except TypeError:
                        reasons = mod.filter_features(f, params)
                else:
                    reasons = mod.filter_features(f, params)
                if reasons:
                    continue
                if strategy_id == "auction_momentum":
                    try:
                        score = mod.score_features(f, params, logic_profile, proxy=is_proxy)
                    except TypeError:
                        score = mod.score_features(f, params, logic_profile)
                else:
                    score = mod.score_features(f, params, logic_profile)
                scored.append((score, float(r.get("outcome_1d") or 0.0), r.get("code")))
            if not scored:
                continue
            n_days += 1
            scored.sort(key=lambda x: (-x[0], str(x[2])))
            for _, ret, _code in scored[:max_pos]:
                selected_returns.append(ret - cost)
        base = self._metrics_from_returns(selected_returns)
        gross = self._metrics_from_returns(
            [r + cost for r in selected_returns]) if selected_returns else self._metrics_from_returns([])
        n_need = int(self.config.get("min_samples_for_update", 12))
        d_need = int(self.config.get("min_days_for_update", 4))
        eligible = base["n_trades"] >= n_need and n_days >= d_need
        out = {
            "n_trades": base["n_trades"],
            "n_days": n_days,
            "win_rate": base["win_rate"],
            "avg_net_return": base["avg_return"],
            "avg_gross_return": gross["avg_return"],
            "profit_factor": base["profit_factor"],
            "max_drawdown": base["max_drawdown"],
            "eligible": eligible,
            "objective": round(base["avg_return"], 6),
        }
        return out

    def live_version_metrics(self, strategy_id: str, version: str) -> dict:
        rows = [r for r in self._settled_signals(strategy_id) if r.get("version") == version]
        rets = [float(r["outcome_1d"]) - float((self.rules.get("strategy_budget") or {}).get("round_trip_cost", 0.004))
                for r in rows if r.get("outcome_1d") is not None]
        m = self._metrics_from_returns(rets)
        m["avg_net_return"] = m.pop("avg_return", 0.0)
        return m

    def _mutable_candidates(self, strategy_id: str, active: dict) -> list[tuple[dict, str, str]]:
        bounds = ((self.config.get("param_bounds") or {}).get(strategy_id) or {})
        cur = dict(active["params"])
        step_pct = float(self.config.get("max_param_step_pct", 0.20))
        prof = active.get("logic_profile") or "linear_v1"
        out: list[tuple[dict, str, str]] = []
        for name, bnd in bounds.items():
            if not isinstance(bnd, (list, tuple)) or len(bnd) != 2:
                continue
            lo, hi = float(bnd[0]), float(bnd[1])
            base_val = cur.get(name)
            try:
                base_val = float(base_val)
            except (TypeError, ValueError):
                continue
            for mult in (1.0 - step_pct, 1.0 + step_pct):
                nv = base_val * mult
                nv = max(lo, min(hi, nv))
                if abs(nv - base_val) < 1e-9:
                    continue
                cand = dict(cur)
                cand[name] = round(nv, 6)
                # 保持区间合法性
                if strategy_id == "auction_momentum":
                    if cand.get("auction_gap_min", 0) >= cand.get("auction_gap_max", 1):
                        continue
                if strategy_id == "tail_1430":
                    if cand.get("pct_chg_min", 0) >= cand.get("pct_chg_max", 1):
                        continue
                if strategy_id == "swing_selector":
                    if cand.get("ret_60_min", 0) >= cand.get("ret_60_max", 1):
                        continue
                out.append((cand, prof, f"{name}:{base_val:.4g}->{nv:.4g}"))
        for lp in (self.config.get("logic_profiles") or []):
            if lp and lp != prof:
                out.append((dict(cur), lp, f"logic_profile:{prof}->{lp}"))
        return out

    def _changes_today(self, strategy_id: str, day_s: str) -> int:
        with self._db() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM evolution_log WHERE strategy_id=? AND action='promote'"
                " AND ts LIKE ?", (strategy_id, f"{day_s}%")).fetchone()
            return int(row["c"] if row else 0)

    def evolve(self, strategy_id: str, now: datetime | None = None,
               trigger: str = "auto") -> dict:
        if strategy_id not in STRATEGY_IDS:
            raise ValueError(f"未知策略: {strategy_id}")
        if not self.config.get("enabled", True):
            return {"changed": False, "action": "disabled", "strategy_id": strategy_id}
        now_dt = now or now_cn()
        active = self.get_active(strategy_id)
        if not active:
            active = self.ensure_strategy(strategy_id)
        signals = self._settled_signals(strategy_id)
        n_need = int(self.config.get("min_samples_for_update", 12))
        d_need = int(self.config.get("min_days_for_update", 4))
        elapsed = time.perf_counter()

        # 1) 自动回滚：当前版本实盘样本显著恶化
        rollback_n = int(self.config.get("rollback_min_samples", 8))
        rb_thr = float(self.config.get("rollback_net_return_threshold", -0.005))
        live_m = self.live_version_metrics(strategy_id, active["version"])
        if (active.get("parent_version") and live_m.get("n_trades", 0) >= rollback_n
                and float(live_m.get("avg_net_return", 0.0)) < rb_thr):
            prev = active["parent_version"]
            if any(v["version"] == prev for v in self.list_versions(strategy_id)):
                self.activate_version(strategy_id, prev, reason=f"auto_rollback:{trigger}")
                self.log(strategy_id, "rollback",
                         {"from": active["version"], "to": prev, "trigger": trigger,
                          "live_metrics": live_m}, live_m,
                         latency_ms=round((time.perf_counter() - elapsed) * 1000, 3),
                         ts=now_dt.isoformat(timespec="seconds"))
                return {"changed": True, "action": "rollback", "from": active["version"],
                        "to": prev, "metrics": live_m, "strategy_id": strategy_id,
                        "version": prev}

        if len(signals) < n_need or len({r["trade_date"] for r in signals}) < d_need:
            obs = self.replay(strategy_id, active["params"], active["logic_profile"], signals)
            m = {"n_signal_rows": len(signals),
                 "n_days": len({r["trade_date"] for r in signals}),
                 "selected_trades": obs.get("n_trades", 0),
                 "selected_n_days": obs.get("n_days", 0),
                 "avg_net_return": obs.get("avg_net_return", 0.0),
                 "win_rate": obs.get("win_rate", 0.0),
                 "observation_objective": obs.get("objective", 0.0)}
            self.log(strategy_id, "insufficient_samples",
                     {"need_samples": n_need, "need_days": d_need, "trigger": trigger,
                      "observation_only": True, "promotion_blocked": True}, m,
                     latency_ms=round((time.perf_counter() - elapsed) * 1000, 3),
                     ts=now_dt.isoformat(timespec="seconds"))
            return {"changed": False, "action": "insufficient_samples", "strategy_id": strategy_id,
                    "metrics": m, "observation": obs, "version": active["version"]}

        if trigger != "force" and self._changes_today(strategy_id, now_dt.strftime("%Y-%m-%d")) >= int(
                self.config.get("max_changes_per_day", 1)):
            self.log(strategy_id, "daily_cap_reached",
                     {"trigger": trigger, "active_version": active["version"]},
                     ts=now_dt.isoformat(timespec="seconds"))
            return {"changed": False, "action": "daily_cap_reached",
                    "strategy_id": strategy_id, "version": active["version"]}

        champion = self.replay(strategy_id, active["params"], active["logic_profile"], signals)
        if not champion.get("eligible"):
            self.log(strategy_id, "champion_not_eligible", {"trigger": trigger}, champion,
                     latency_ms=round((time.perf_counter() - elapsed) * 1000, 3),
                     ts=now_dt.isoformat(timespec="seconds"))
            return {"changed": False, "action": "not_eligible", "strategy_id": strategy_id,
                    "metrics": champion, "version": active["version"]}

        best = None
        evaluated = 0
        for cand_params, cand_profile, desc in self._mutable_candidates(strategy_id, active):
            m = self.replay(strategy_id, cand_params, cand_profile, signals)
            evaluated += 1
            if not m.get("eligible"):
                continue
            if m["n_trades"] < max(n_need, int(champion["n_trades"] * 0.8)):
                continue
            if m.get("max_drawdown", 1.0) > max(0.25, champion.get("max_drawdown", 0.0) * 1.5):
                continue
            if m["objective"] > champion["objective"] + float(self.config.get("min_improvement", 0.002)):
                if best is None or m["objective"] > best[1]["objective"]:
                    best = ((cand_params, cand_profile, desc), m)

        if best is None:
            self.log(strategy_id, "no_change",
                     {"trigger": trigger, "evaluated": evaluated, "champion_version": active["version"]},
                     champion, latency_ms=round((time.perf_counter() - elapsed) * 1000, 3),
                     ts=now_dt.isoformat(timespec="seconds"))
            return {"changed": False, "action": "no_change", "strategy_id": strategy_id,
                    "metrics": champion, "version": active["version"],
                    "evaluated": evaluated}

        (cand_params, cand_profile, desc), metrics = best
        versions = self.list_versions(strategy_id)
        nums = []
        for v in versions:
            try:
                nums.append(int(str(v["version"]).lstrip("v")))
            except ValueError:
                pass
        new_ver = f"v{max(nums or [1]) + 1}"
        with self._db() as conn:
            conn.execute(
                "UPDATE strategy_versions SET active=0, metrics_json=? WHERE strategy_id=? AND version=?",
                (json.dumps(champion, ensure_ascii=False), strategy_id, active["version"]))
            conn.execute(
                "UPDATE strategy_versions SET active=0 WHERE strategy_id=?", (strategy_id,))
            conn.execute(
                "INSERT INTO strategy_versions(strategy_id, version, params_json, logic_profile,"
                " parent_version, created_at, active, metrics_json, reason)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (strategy_id, new_ver, json.dumps(cand_params, ensure_ascii=False), cand_profile,
                 active["version"], now_dt.isoformat(timespec="seconds"), 1,
                 json.dumps(metrics, ensure_ascii=False), f"auto_promote:{trigger}:{desc}"))
            latency_ms = round((time.perf_counter() - elapsed) * 1000, 3)
            self._log_conn(conn, strategy_id, "promote",
                           {"from": active["version"], "to": new_ver, "trigger": trigger,
                            "change": desc, "logic_profile": cand_profile,
                            "changed_params": {k: cand_params.get(k) for k in (
                                (self.config.get("param_bounds") or {}).get(strategy_id) or {})}},
                           {"before": champion, "after": metrics},
                           latency_ms=latency_ms,
                           ts=now_dt.isoformat(timespec="seconds"))
        return {"changed": True, "action": "promote", "strategy_id": strategy_id,
                "from": active["version"], "to": new_ver, "change": desc,
                "logic_profile": cand_profile, "before": champion, "after": metrics,
                "latency_ms": latency_ms, "version": new_ver}

    def status(self, strategy_id: str) -> dict:
        active = self.get_active(strategy_id) or {}
        versions = self.list_versions(strategy_id)
        with self._db() as conn:
            total = conn.execute("SELECT COUNT(*) c FROM strategy_signals WHERE strategy_id=?",
                                 (strategy_id,)).fetchone()["c"]
            settled = conn.execute(
                "SELECT COUNT(*) c FROM strategy_signals WHERE strategy_id=? AND outcome_1d IS NOT NULL",
                (strategy_id,)).fetchone()["c"]
            logs = conn.execute(
                "SELECT ts, action, detail_json, metrics_json, latency_ms FROM evolution_log"
                " WHERE strategy_id=? ORDER BY id DESC LIMIT 20", (strategy_id,)).fetchall()
            last_coll = conn.execute(
                "SELECT * FROM collection_runs WHERE strategy_id=? ORDER BY id DESC LIMIT 1",
                (strategy_id,)).fetchone()
        recent_logs = []
        for r in logs:
            try:
                detail = json.loads(r["detail_json"] or "{}")
                metrics = json.loads(r["metrics_json"] or "{}")
            except ValueError:
                detail, metrics = {}, {}
            recent_logs.append({"ts": r["ts"], "action": r["action"], "detail": detail,
                                "metrics": metrics, "latency_ms": r["latency_ms"]})
        baseline = versions[0]["metrics"] if versions else {}
        active_metrics = active.get("metrics") or {}
        observation_metrics = {}
        try:
            if active and settled > 0:
                observation_metrics = self.replay(
                    strategy_id, active.get("params") or {},
                    active.get("logic_profile") or "linear_v1")
        except Exception:
            observation_metrics = {}
        improvement = None
        try:
            if baseline and active_metrics and "objective" in baseline and "objective" in active_metrics:
                improvement = round(active_metrics["objective"] - baseline["objective"], 6)
        except (TypeError, ValueError):
            improvement = None
        return {
            "strategy_id": strategy_id,
            "active_version": active.get("version"),
            "logic_profile": active.get("logic_profile"),
            "params": active.get("params") or {},
            "metrics": active_metrics,
            "baseline_metrics": baseline,
            "objective_improvement_vs_baseline": improvement,
            "version_count": len(versions),
            "total_signals": total,
            "settled_signals": settled,
            "outcome_coverage": round(settled / total, 4) if total else 0.0,
            "observation_metrics": observation_metrics,
            "latest_collection": dict(last_coll) if last_coll else None,
            "recent_evolution_log": recent_logs,
        }
