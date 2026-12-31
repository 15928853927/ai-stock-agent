"""
forward_ledger.py — 前瞻预测账本 (P7)

职责:
  1) 每个真实运行交易日追加一条决策快照 (picks + 参考价 + 分级 + 权重 + 数据源), 只增不改;
     严格禁止历史回填: 交易日必须早于账本中任何记录将被拒绝, 同日重复追加去重。
  2) 对已记录决策做前瞻收益结算: 以决策日参考价为基准, 按交易日历 T+5 / T+20 真实收盘价计算
     分层等权收益、胜率、相对沪深300超额, 并按分级(grade)聚合校准样本。
  3) 输出 data/output/forward_eval.json; 样本不足 20 条时明确标注 sample_sufficient=false。

口径说明:
  - 本账本只记录真实运行时点产生的决策, 结算使用其后真实行情, 属于"结算已有决策",
    不是"用历史数据回填决策"; 与回测/研究域严格隔离。
  - 小市值/转债收益用决策日快照参考价 -> T+h 收盘价; 期指层以中证500/中证1000现货等权
    收益为代理(非实际合约持有收益), 已在 data_gaps 标注。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

from src import notice_policy

BASE_DIR = Path(__file__).resolve().parents[1]
LEDGER_PATH = BASE_DIR / "data" / "state" / "picks_ledger.jsonl"
EVAL_PATH = BASE_DIR / "data" / "output" / "forward_eval.json"
CB_PRICE_DB = BASE_DIR / "data" / "research" / "cb_price_cache.db"
TDX_DB = BASE_DIR / "data" / "tdx" / "tdx.db"
HOLIDAY_CONFIG = BASE_DIR / "config" / "market_holidays.json"
HORIZONS = (5, 20)
MIN_SAMPLE = 20


# ---------------------------------------------------------------- 交易日历
def _holidays() -> set[str]:
    try:
        obj = json.loads(HOLIDAY_CONFIG.read_text(encoding="utf-8"))
        out: set[str] = set()
        for year_dates in (obj.get("holidays") or {}).values():
            if isinstance(year_dates, list):
                out.update(str(d) for d in year_dates)
        return out
    except (OSError, ValueError, TypeError):
        return set()


def is_trading_day(date_str: str) -> bool:
    try:
        d = date.fromisoformat(date_str)
    except ValueError:
        return False
    if d.weekday() >= 5:
        return False
    return date_str not in _holidays()


def build_calendar(tdx_db: Path | str = TDX_DB, extend_days: int = 45) -> list[str]:
    """通达信交易日历 + 按工作日/休市日配置向后延伸(用于定位未来 T+h 目标日期)。"""
    dates: set[str] = set()
    try:
        p = Path(tdx_db)
        if p.exists():
            conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
            try:
                dates.update(r[0] for r in conn.execute("SELECT trade_date FROM trading_calendar"))
            finally:
                conn.close()
    except sqlite3.Error:
        pass
    holidays = _holidays()
    today = date.today()
    start = max([date.fromisoformat(x) for x in dates], default=today)
    end = today + timedelta(days=extend_days)
    cur = start + timedelta(days=1)
    while cur <= end:
        ds = cur.isoformat()
        if cur.weekday() < 5 and ds not in holidays:
            dates.add(ds)
        cur += timedelta(days=1)
    return sorted(dates)


# ---------------------------------------------------------------- 账本追加
def load_ledger(ledger_path: Path | str = LEDGER_PATH) -> list[dict]:
    p = Path(ledger_path)
    if not p.exists():
        return []
    out = []
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict) and obj.get("trade_date"):
                    out.append(obj)
            except ValueError:
                continue
    except OSError:
        return []
    return out


def _tdx_close(code: str, trade_date: str, tdx_db: Path | str = TDX_DB) -> float | None:
    try:
        p = Path(tdx_db)
        if not p.exists():
            return None
        conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT close FROM daily WHERE code=? AND trade_date=? LIMIT 1",
                (code, trade_date)).fetchone()
        finally:
            conn.close()
        if row and row[0] and float(row[0]) > 0:
            return float(row[0])
    except (sqlite3.Error, TypeError, ValueError):
        pass
    return None


def _f(v):
    try:
        x = float(v)
        return x if x > 0 else None
    except (TypeError, ValueError):
        return None


def build_daily_entry(sc: dict, cb: dict, fb: dict, trade_date: str, *,
                      veto: bool | None = None, conclusion_level: str | None = None,
                      run_time: str | None = None) -> dict:
    """从算法输出构建当日决策快照 (纯函数)。"""
    sc_picks = []
    for p in sc.get("passed", []) or []:
        ev = p.get("evaluation") or {}
        px = _f(p.get("last"))
        src = "realtime_last" if px else None
        if px is None:
            px = _tdx_close(p.get("code", ""), trade_date)
            src = "tdx_close" if px else None
        sc_picks.append({
            "code": p.get("code"), "name": p.get("name"),
            "ref_price": round(px, 4) if px else None, "price_source": src,
            "grade": ev.get("grade"), "risk_flags": ev.get("risk_flags", []),
            "factor_score": p.get("factor_score"),
        })
    cb_picks = []
    for p in cb.get("passed", []) or []:
        ev = p.get("evaluation") or {}
        px = _f(p.get("price"))
        cb_picks.append({
            "code": str(p.get("code") or "").zfill(6), "name": p.get("name"),
            "ref_price": round(px, 4) if px else None,
            "price_source": "realtime_price" if px else None,
            "grade": ev.get("grade"), "risk_flags": ev.get("risk_flags", []),
            "double_low": p.get("double_low"),
        })
    detail = fb.get("contract_detail") or {}
    fut = {}
    for kind, ann_key in (("IC", "IC_annualized"), ("IM", "IM_annualized")):
        row = detail.get(kind) or {}
        fut[kind] = {
            "suggested": (fb.get("suggested_contract") or {}).get(kind),
            "annualized_discount": fb.get(ann_key),
            "contract": row.get("contract"),
            "ref_price": _f(row.get("future_price")),
            "basis_source": fb.get("basis_source"),
        }
    tw = {
        "small_cap": sc.get("target_weight"),
        "convertible": cb.get("target_weight"),
        "futures": fb.get("target_weight"),
    }
    try:
        tw["cash"] = round(1.0 - sum(float(tw[k] or 0) for k in ("small_cap", "convertible", "futures")), 4)
    except (TypeError, ValueError):
        tw["cash"] = None
    fm = sc.get("factor_model") if isinstance(sc.get("factor_model"), dict) else {}
    model_generated_at = fm.get("generated_at")
    if not model_generated_at:
        try:
            model_generated_at = json.loads(
                (BASE_DIR / "config" / "factor_model.json").read_text(encoding="utf-8")).get("generated_at")
        except (OSError, ValueError):
            model_generated_at = None
    return {
        "trade_date": trade_date,
        "run_time": run_time or datetime.now().isoformat(timespec="seconds"),
        "origin": "live",
        "veto": veto,
        "conclusion_level": conclusion_level,
        "model_generated_at": model_generated_at,
        "weights": tw,
        "data_sources": {
            "small_cap": sc.get("data_source"),
            "convertible": cb.get("premium_source"),
            "futures": fb.get("basis_source"),
        },
        "layers": {
            "small_cap": sc_picks,
            "convertible": cb_picks,
            "futures": fut,
        },
    }


def append_daily_record(entry: dict, ledger_path: Path | str = LEDGER_PATH, *,
                        allow_non_trading: bool = False) -> dict:
    """追加账本: 同日去重, 拒绝早于最新记录的日期(禁止回填), 非交易日默认拒绝。"""
    td = str(entry.get("trade_date") or "")
    try:
        date.fromisoformat(td)
    except ValueError:
        return {"appended": False, "reason": "invalid_trade_date"}
    if not allow_non_trading and not is_trading_day(td):
        return {"appended": False, "reason": "non_trading_day"}
    entries = load_ledger(ledger_path)
    if any(e.get("trade_date") == td for e in entries):
        return {"appended": False, "reason": "duplicate_trade_date"}
    last_td = max((str(e.get("trade_date")) for e in entries), default="")
    if last_td and td < last_td:
        return {"appended": False, "reason": "backfill_forbidden"}
    entry = {**entry, "origin": entry.get("origin") or "live"}
    p = Path(ledger_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return {"appended": True, "reason": "ok", "trade_date": td, "entries": len(entries) + 1}


def record_daily_decisions(sc: dict, cb: dict, fb: dict, *, trade_date: str,
                           veto: bool | None = None, conclusion_level: str | None = None,
                           run_time: str | None = None,
                           ledger_path: Path | str = LEDGER_PATH) -> dict:
    entry = build_daily_entry(sc, cb, fb, trade_date, veto=veto,
                              conclusion_level=conclusion_level, run_time=run_time)
    return append_daily_record(entry, ledger_path)


# ---------------------------------------------------------------- 价格读取
def _stock_closes(codes: set[str], start: str, end: str, tdx_db: Path | str = TDX_DB) -> dict:
    out: dict[str, dict[str, float]] = {}
    if not codes:
        return out
    p = Path(tdx_db)
    if not p.exists():
        return out
    conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
    try:
        marks = ",".join("?" * len(codes))
        rows = conn.execute(
            f"SELECT code, trade_date, close FROM daily WHERE code IN ({marks}) "
            f"AND trade_date >= ? AND trade_date <= ?", (*sorted(codes), start, end)).fetchall()
    finally:
        conn.close()
    for code, d, c in rows:
        try:
            c = float(c)
        except (TypeError, ValueError):
            continue
        if c > 0:
            out.setdefault(code, {})[d] = c
    return out


def _cb_closes(codes: set[str], start: str, end: str, *,
               cb_db: Path | str = CB_PRICE_DB, allow_fetch: bool = True) -> dict:
    """转债收盘价: 本地缓存优先, 缺失时用 akshare 历史接口补抓并入库。"""
    out: dict[str, dict[str, float]] = {}
    if not codes:
        return out
    db = Path(cb_db)
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db))
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS cb_daily (code TEXT NOT NULL, trade_date TEXT NOT NULL, "
            "close REAL, PRIMARY KEY (code, trade_date))")
        conn.commit()
        cached_max: dict[str, str] = {}
        for code, md in conn.execute("SELECT code, MAX(trade_date) FROM cb_daily GROUP BY code"):
            cached_max[str(code)] = md or ""
        if allow_fetch:
            need_upto = min(end, date.today().isoformat())
            for code in sorted(codes):
                if cached_max.get(code, "") >= need_upto:
                    continue
                try:
                    import akshare as ak
                    df = ak.bond_cb_value_analysis_em(symbol=code)
                    if df is None or df.empty or "日期" not in df.columns or "收盘价" not in df.columns:
                        continue
                    rows = []
                    for _, r in df.iterrows():
                        d = str(r["日期"])[:10]
                        try:
                            c = float(r["收盘价"])
                        except (TypeError, ValueError):
                            continue
                        if d and c > 0:
                            rows.append((code, d, c))
                    if rows:
                        conn.executemany(
                            "INSERT OR REPLACE INTO cb_daily(code, trade_date, close) VALUES (?,?,?)",
                            rows)
                        conn.commit()
                except Exception:
                    continue
        marks = ",".join("?" * len(codes))
        rows = conn.execute(
            f"SELECT code, trade_date, close FROM cb_daily WHERE code IN ({marks}) "
            f"AND trade_date >= ? AND trade_date <= ?", (*sorted(codes), start, end)).fetchall()
        for code, d, c in rows:
            if c and float(c) > 0:
                out.setdefault(str(code), {})[d] = float(c)
    finally:
        conn.close()
    return out


def _index_closes(codes: tuple[str, ...], start: str, end: str,
                  tdx_db: Path | str = TDX_DB) -> dict:
    return _stock_closes(set(codes), start, end, tdx_db)


# ---------------------------------------------------------------- 结算与评估
def _agg(vals: list[float], excess: list[float]) -> dict:
    n = len(vals)
    if n == 0:
        return {"n_settled": 0, "mean_return": None, "median_return": None,
                "win_rate": None, "mean_excess_vs_hs300": None,
                "sample_sufficient": False, "note": "暂无已结算样本"}
    sv = sorted(vals)
    med = sv[n // 2] if n % 2 == 1 else (sv[n // 2 - 1] + sv[n // 2]) / 2.0
    return {
        "n_settled": n,
        "mean_return": round(sum(vals) / n, 6),
        "median_return": round(med, 6),
        "win_rate": round(sum(1 for v in vals if v > 0) / n, 4),
        "mean_excess_vs_hs300": round(sum(excess) / len(excess), 6) if excess else None,
        "sample_sufficient": n >= MIN_SAMPLE,
        "note": "样本充足" if n >= MIN_SAMPLE else f"样本不足(<{MIN_SAMPLE}), 不具统计意义, 仅记录",
    }


def settle_and_evaluate(ledger_path: Path | str = LEDGER_PATH,
                        eval_path: Path | str = EVAL_PATH,
                        horizons: tuple[int, ...] = HORIZONS, *,
                        tdx_db: Path | str = TDX_DB, cb_db: Path | str = CB_PRICE_DB,
                        allow_network: bool = True, calendar: list[str] | None = None,
                        write: bool = True) -> dict:
    """结算账本中已到期决策并聚合评估指标。"""
    entries = load_ledger(ledger_path)
    if not entries:
        result = {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "ledger": {"entries": 0, "first_trade_date": None, "last_trade_date": None,
                       "horizons_trading_days": list(horizons)},
            "layers": {}, "calibration": {}, "records": [],
            "data_gaps": ["前瞻账本尚无记录"],
            "disclaimer": notice_policy.DISCLAIMER,
        }
        if write:
            p = Path(eval_path); p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        return result

    cal = calendar if calendar is not None else build_calendar(tdx_db)
    pos = {d: i for i, d in enumerate(cal)}
    start = min(e["trade_date"] for e in entries)
    end = cal[-1] if cal else max(e["trade_date"] for e in entries)
    stock_codes = {p.get("code") for e in entries for p in e["layers"].get("small_cap", [])
                   if p.get("code")}
    cb_codes = {str(p.get("code")).zfill(6) for e in entries
                for p in e["layers"].get("convertible", []) if p.get("code")}
    stock_px = _stock_closes(stock_codes, start, end, tdx_db)
    cb_px = _cb_closes(cb_codes, start, end, cb_db=cb_db, allow_fetch=allow_network) if cb_codes else {}
    idx_px = _index_closes(("sh000300", "sh000905", "sh000852"), start, end, tdx_db)

    def _close(pxmap, code, d):
        return (pxmap.get(code) or {}).get(d)

    records = []
    # 分级校准样本: layer -> grade -> horizon -> [returns]
    cal_samples: dict[str, dict[str, dict[int, list[float]]]] = {}
    for e in entries:
        td = e["trade_date"]
        p0 = pos.get(td)
        tracked_objects = {
            "small_cap": [
                {"code": p.get("code"), "name": p.get("name"), "ref_price": p.get("ref_price"),
                 "price_source": p.get("price_source"), "grade": p.get("grade"),
                 "risk_flags": p.get("risk_flags") or [],
                 "factor_score": p.get("factor_score")}
                for p in e["layers"].get("small_cap", [])
            ],
            "convertible": [
                {"code": str(p.get("code") or "").zfill(6), "name": p.get("name"),
                 "ref_price": p.get("ref_price"), "price_source": p.get("price_source"),
                 "grade": p.get("grade"), "risk_flags": p.get("risk_flags") or [],
                 "double_low": p.get("double_low")}
                for p in e["layers"].get("convertible", [])
            ],
            "futures": {
                k: {"suggested": v.get("suggested"), "contract": v.get("contract"),
                    "ref_price": v.get("ref_price"), "basis_source": v.get("basis_source"),
                    "annualized_discount": v.get("annualized_discount")}
                for k, v in (e["layers"].get("futures") or {}).items()
            },
        }
        rec = {
            "trade_date": td,
            "run_time": e.get("run_time"),
            "origin": e.get("origin") or "live",
            "veto": e.get("veto"),
            "conclusion_level": e.get("conclusion_level"),
            "model_generated_at": e.get("model_generated_at"),
            "data_sources": e.get("data_sources") or {},
            "tracked_objects": tracked_objects,
            "tracked_object_counts": {k: len(v) for k, v in tracked_objects.items()},
            "status": "tracking_pending",
            "status_label": "跟踪中（等待 T+5/T+20 到期结算）",
            "action": "每日真实运行追加决策快照；到期后按 T+5/T+20 收盘价结算",
            "owner": "forward_ledger.settle_and_evaluate",
            "related_items": {
                "ledger_origin": e.get("origin") or "live",
                "ledger_run_time": e.get("run_time"),
                "weights": e.get("weights") or {},
            },
            "horizons": {},
        }
        if p0 is not None:
            for h in horizons:
                p1 = p0 + h
                if p1 >= len(cal):
                    continue
                d1 = cal[p1]
                out: dict[str, float] = {}
                for layer, pxmap in (("small_cap", stock_px), ("convertible", cb_px)):
                    rs = []
                    for pick in e["layers"].get(layer, []):
                        rp = _f(pick.get("ref_price"))
                        px1 = _close(pxmap, pick.get("code"), d1)
                        if rp and px1:
                            rs.append(px1 / rp - 1.0)
                            g = str(pick.get("grade") or "unknown")
                            cal_samples.setdefault(layer, {}).setdefault(g, {}).setdefault(h, []).append(rs[-1])
                    if rs:
                        out[layer] = round(sum(rs) / len(rs), 6)
                        out[f"{layer}_n"] = len(rs)
                # 期指层代理: 中证500 / 中证1000 现货等权收益
                r_ic = _close(idx_px, "sh000905", d1)
                r_im = _close(idx_px, "sh000852", d1)
                b_ic = _close(idx_px, "sh000905", td)
                b_im = _close(idx_px, "sh000852", td)
                if r_ic and r_im and b_ic and b_im:
                    fut_r = ((r_ic / b_ic - 1.0) + (r_im / b_im - 1.0)) / 2.0
                    out["futures"] = round(fut_r, 6)
                # 基准沪深300
                b0 = _close(idx_px, "sh000300", td)
                b1 = _close(idx_px, "sh000300", d1)
                bench = (b1 / b0 - 1.0) if (b0 and b1) else None
                if bench is not None:
                    out["benchmark_hs300"] = round(bench, 6)
                    for layer in ("small_cap", "convertible", "futures"):
                        if layer in out:
                            out[f"{layer}_excess"] = round(out[layer] - bench, 6)
                if out:
                    rec["horizons"][str(h)] = out
        if rec["horizons"]:
            settled_h = {int(k) for k in rec["horizons"].keys()}
            expected_h = set(horizons)
            if expected_h <= settled_h:
                rec["status"] = "settled"
                rec["status_label"] = "已按全部观察期结算"
            else:
                rec["status"] = "partially_settled"
                rec["status_label"] = f"部分到期结算（已结算 {sorted(settled_h)} 日，其余观察期未到期）"
            rec["action"] = "已完成到期观察期结算；继续等待剩余观察期"
        records.append(rec)

    layers_agg: dict[str, dict[str, dict]] = {}
    for layer in ("small_cap", "convertible", "futures"):
        layers_agg[layer] = {}
        for h in horizons:
            vals, excess = [], []
            for rec in records:
                ho = rec["horizons"].get(str(h)) or {}
                if layer in ho:
                    vals.append(ho[layer])
                if f"{layer}_excess" in ho:
                    excess.append(ho[f"{layer}_excess"])
            layers_agg[layer][str(h)] = _agg(vals, excess)

    calibration: dict[str, dict] = {}
    for layer, by_grade in cal_samples.items():
        calibration[layer] = {}
        for grade, by_h in by_grade.items():
            for h, vals in by_h.items():
                calibration[layer][f"{grade}|T+{h}"] = {
                    "grade": grade, "horizon": h, "n": len(vals),
                    "mean_return": round(sum(vals) / len(vals), 6) if vals else None,
                    "win_rate": round(sum(1 for v in vals if v > 0) / len(vals), 4) if vals else None,
                    "sample_sufficient": len(vals) >= MIN_SAMPLE,
                }

    result = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "ledger": {
            "entries": len(entries),
            "first_trade_date": entries[0]["trade_date"],
            "last_trade_date": entries[-1]["trade_date"],
            "horizons_trading_days": list(horizons),
        },
        "layers": layers_agg,
        "calibration": calibration,
        "records": records,
        "data_gaps": [
            "小市值/转债收益以决策日快照参考价为基准、T+h 交易日通达信原始收盘价结算(未复权, 除权除息日存在偏差)",
            "转债历史收盘价由 akshare bond_cb_value_analysis_em 补抓并缓存于 data/research/cb_price_cache.db",
            "期指层前瞻收益以中证500/中证1000现货指数等权收益为代理, 非实际合约持有收益",
            "样本数不足 20 条时不具统计意义, 仅作记录与预警",
            "账本只接受真实运行日追加, 禁止历史回填; 前瞻记录不可替代回测",
        ],
        "disclaimer": notice_policy.DISCLAIMER,
    }
    if write:
        p = Path(eval_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def ledger_summary_text(fe: dict | None) -> list[str]:
    """生成 USER_NOTICE 用的前瞻账本摘要行。"""
    if not fe:
        return []
    fl = fe.get("ledger") or {}
    lines = [
        "## 前瞻预测账本\n",
        f"- 已记录真实运行日：{fl.get('entries', 0)} 个"
        f"（{fl.get('first_trade_date') or '-'} ~ {fl.get('last_trade_date') or '-'}）；"
        f"前瞻结算周期：{', '.join('T+' + str(h) for h in (fl.get('horizons_trading_days') or []))} 交易日",
    ]
    labels = {"small_cap": "小市值", "convertible": "转债", "futures": "期指(现货等权代理)"}
    for layer, label in labels.items():
        agg = (fe.get("layers") or {}).get(layer) or {}
        parts = []
        for hkey in ("5", "20"):
            a = agg.get(hkey) or {}
            if a.get("n_settled"):
                ex = a.get("mean_excess_vs_hs300")
                ex_txt = f" 超额={ex:+.2%}" if ex is not None else ""
                tag = "" if a.get("sample_sufficient") else "（样本不足，不具统计意义）"
                parts.append(
                    f"T+{hkey}: n={a['n_settled']} 均值={a['mean_return']:+.2%} "
                    f"胜率={a['win_rate']:.0%}{ex_txt}{tag}"
                )
            else:
                parts.append(f"T+{hkey}: 暂无已结算样本")
        lines.append(f"- **{label}**：" + "；".join(parts))
    lines.append("- 前瞻账本为真实运行时点记录 + 事后真实行情结算，不使用历史数据回填决策；样本累积不替代 60 交易日前瞻门槛。")
    lines.append("")
    return lines
