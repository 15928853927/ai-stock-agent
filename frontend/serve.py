"""
serve.py — 前端面板本地服务
启动后访问 http://localhost:8000/frontend/index.html

附加 API:
  /api/kline?code=sz000002&type=stock&period=day&adjust=qfq
  /api/kline?code=128142&type=convertible
  /api/kline?code=IC&type=futures
  /api/quote?code=sz000002&type=stock        -> 实时盘口快照
"""
import http.server
import json
import os
import re
import time
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

PORT = 8000
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# 内存缓存: {(code, type, period, adjust): (expire_ts, payload)}
_KLINE_CACHE: dict[tuple, tuple[float, dict]] = {}
_QUOTE_CACHE: dict[tuple, tuple[float, dict]] = {}
_MINUTE_CACHE: dict[tuple, tuple[float, dict]] = {}
KLINE_TTL = 300   # 5 分钟
QUOTE_TTL = 15    # 行情快照 15 秒
MINUTE_TTL = 30   # 分时 30 秒


def _http_get(url: str, timeout: float = 8.0) -> str:
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0",
        "Referer": "https://gu.qq.com/",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="ignore")


def _to_sym(code: str, asset_type: str) -> str:
    """把裸代码转为腾讯接口需要的带前缀代码"""
    if asset_type == "convertible":
        return f"sh{code}" if code.startswith("11") else f"sz{code}"
    return code  # stock 已经带 sz/sh 前缀


def _fetch_kline_tencent(sym: str, period: str, adjust: str) -> list[dict]:
    """腾讯日/周/月 K 线"""
    adj_param = {"qfq": "qfq", "hfq": "hfq", "none": ""}.get(adjust, "qfq")
    # 腾讯接口要求最后一段必须有逗号占位, 即使无复权
    param = f"{sym},{period},,,250,{adj_param}"
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={param}"
    text = _http_get(url)
    data = json.loads(text)
    node = data.get("data", {}).get(sym, {})
    # 复权时字段名带前缀 (qfqday / hfqday), 无复权时直接 day/week/month
    rows = (node.get(f"{adj_param}{period}") or node.get(period) or [])
    out = []
    for r in rows[-250:]:
        out.append({
            "date": r[0],
            "open": float(r[1]),
            "close": float(r[2]),
            "high": float(r[3]),
            "low": float(r[4]),
            "volume": float(r[5]) if len(r) > 5 and r[5] else 0.0,
        })
    return out


def _fetch_futures_kline(symbol: str) -> list[dict]:
    sina_code = f"{symbol.upper()}0"
    url = f"https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_{sina_code}/InnerFuturesNewService.getDailyKLine?symbol={sina_code}"
    text = _http_get(url)
    m = re.search(r"\((\[.*\])\)", text, re.DOTALL)
    if not m:
        return []
    rows = json.loads(m.group(1))
    out = []
    for r in rows[-250:]:
        out.append({
            "date": r.get("d", ""),
            "open": float(r.get("o", 0)),
            "high": float(r.get("h", 0)),
            "low": float(r.get("l", 0)),
            "close": float(r.get("c", 0)),
            "volume": float(r.get("v", 0)),
        })
    return out


def get_kline(code: str, asset_type: str, period: str = "day", adjust: str = "qfq", overlay: int = 0) -> dict:
    cache_key = (code, asset_type, period, adjust, overlay)
    now = time.time()
    if cache_key in _KLINE_CACHE:
        exp, payload = _KLINE_CACHE[cache_key]
        if exp > now:
            return payload

    try:
        if asset_type == "stock":
            klines = _fetch_kline_tencent(code, period, adjust)
        elif asset_type == "convertible":
            bare = re.sub(r"^(sh|sz)", "", code)
            sym = _to_sym(bare, "convertible")
            klines = _fetch_kline_tencent(sym, period, adjust)
        elif asset_type == "futures":
            klines = _fetch_futures_kline(code)
        else:
            return {"error": f"未知 asset_type: {asset_type}", "code": code}
    except Exception as e:
        return {"error": f"数据获取失败: {type(e).__name__}: {e}", "code": code}

    if not klines:
        return {"error": "数据为空", "code": code, "asset_type": asset_type}

    payload = {
        "code": code,
        "asset_type": asset_type,
        "period": period,
        "adjust": adjust,
        "klines": klines,
    }

    # 叠加对比
    if overlay:
        overlay_code, overlay_name = _resolve_overlay(code, asset_type)
        if overlay_code:
            try:
                if asset_type == "futures":
                    ov_klines = _fetch_kline_tencent(overlay_code, period, "qfq")
                else:
                    ov_klines = _fetch_kline_tencent(overlay_code, period, "qfq")
                if ov_klines:
                    payload["overlay"] = {
                        "code": overlay_code,
                        "name": overlay_name,
                        "klines": ov_klines,
                    }
            except Exception as e:
                payload["overlay_error"] = f"叠加数据获取失败: {type(e).__name__}"

    _KLINE_CACHE[cache_key] = (now + KLINE_TTL, payload)
    return payload


def _resolve_overlay(code: str, asset_type: str) -> tuple[str, str]:
    """根据资产类型决定叠加标的"""
    if asset_type == "stock":
        return "sh000300", "沪深300"
    elif asset_type == "futures":
        cu = code.upper()
        if cu == "IC":
            return "sh000905", "中证500"
        elif cu == "IM":
            return "sh000852", "中证1000"
        return "", ""
    elif asset_type == "convertible":
        # 通过 bond_cb_list_em 取正股代码
        try:
            import akshare as ak
            bare = re.sub(r"^(sh|sz)", "", code)
            df = ak.bond_cb_list_em()
            row = df[df["债券代码"] == bare]
            if not row.empty:
                und = str(row.iloc[0].get("正股代码", ""))
                und_name = row.iloc[0].get("正股简称", "")
                if und:
                    und_sym = f"sh{und}" if und.startswith("6") else f"sz{und}"
                    return und_sym, und_name
        except Exception:
            pass
        return "", ""
    return "", ""


# ============ 实时盘口 ============
def _parse_tencent_quote(sym: str) -> dict:
    """腾讯 qt.gtimg.cn 实时快照, 字段索引见 https://github.com/jindosh/tencent-stock-api"""
    url = f"https://qt.gtimg.cn/q={sym}"
    text = _http_get(url)
    # 格式: v_sz000002="51~万科A~000002~3.07~...~";
    m = re.search(r'="([^"]+)"', text)
    if not m:
        return {"error": "quote 解析失败", "sym": sym}
    f = m.group(1).split("~")
    if len(f) < 50:
        return {"error": f"quote 字段不足({len(f)}): {sym}", "sym": sym}

    def _f(idx, cast=float, default=0):
        try:
            v = f[idx]
            return cast(v) if v not in ("", "-") else default
        except (IndexError, ValueError):
            return default

    quote = {
        "name": f[1],
        "code": f[2],
        "price": _f(3),
        "prev_close": _f(4),
        "open": _f(5),
        "volume_lots": _f(6),          # 成交量(手)
        "outer_vol": _f(7),            # 外盘
        "inner_vol": _f(8),            # 内盘
        "bid1_p": _f(9),  "bid1_v": _f(10),
        "bid2_p": _f(11), "bid2_v": _f(12),
        "bid3_p": _f(13), "bid3_v": _f(14),
        "bid4_p": _f(15), "bid4_v": _f(16),
        "bid5_p": _f(17), "bid5_v": _f(18),
        "ask1_p": _f(19), "ask1_v": _f(20),
        "ask2_p": _f(21), "ask2_v": _f(22),
        "ask3_p": _f(23), "ask3_v": _f(24),
        "ask4_p": _f(25), "ask4_v": _f(26),
        "ask5_p": _f(27), "ask5_v": _f(28),
        "datetime": f[30] if len(f) > 30 else "",
        "change": _f(31),
        "change_pct": _f(32),
        "high": _f(33),
        "low": _f(34),
        "amount_wan": _f(37),          # 成交额(万元)
        "turnover": _f(38),           # 换手率%
        "pe_ttm": _f(39),
        "amplitude": _f(43),          # 振幅%
        "circ_mv_yi": _f(44),        # 流通市值(亿)
        "total_mv_yi": _f(45),        # 总市值(亿)
        "pb": _f(46),
        "limit_up": _f(47),
        "limit_down": _f(48),
        "volume_ratio": _f(49) if len(f) > 49 else 0,  # 量比
    }
    return quote


def get_quote(code: str, asset_type: str) -> dict:
    cache_key = (code, asset_type)
    now = time.time()
    if cache_key in _QUOTE_CACHE:
        exp, payload = _QUOTE_CACHE[cache_key]
        if exp > now:
            return payload

    try:
        if asset_type == "futures":
            # 期指: 新浪快照
            sina_code = f"{code.upper()}0"
            url = f"https://hq.sinajs.cn/list={sina_code}"
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0",
                "Referer": "https://finance.sina.com.cn/",
            })
            with urllib.request.urlopen(req, timeout=8) as r:
                text = r.read().decode("gbk", errors="ignore")
            m = re.search(r'="([^"]+)"', text)
            if not m:
                return {"error": "期指快照解析失败", "code": code}
            f = m.group(1).split(",")
            payload = {
                "code": code,
                "asset_type": "futures",
                "name": f[0] if f else code,
                "open": float(f[2]) if len(f) > 2 and f[2] else 0,
                "high": float(f[3]) if len(f) > 3 and f[3] else 0,
                "low": float(f[4]) if len(f) > 4 and f[4] else 0,
                "price": float(f[8]) if len(f) > 8 and f[8] else 0,
                "prev_close": float(f[1]) if len(f) > 1 and f[1] else 0,
                "volume_lots": float(f[12]) if len(f) > 12 and f[12] else 0,
                "amount_wan": float(f[13]) if len(f) > 13 and f[13] else 0,
            }
            if payload.get("prev_close"):
                payload["change"] = round(payload["price"] - payload["prev_close"], 2)
                payload["change_pct"] = round(payload["change"] / payload["prev_close"] * 100, 2)
        else:
            sym = code if asset_type == "stock" else _to_sym(re.sub(r"^(sh|sz)", "", code), "convertible")
            q = _parse_tencent_quote(sym)
            q["asset_type"] = asset_type
            payload = q
    except Exception as e:
        return {"error": f"快照获取失败: {type(e).__name__}: {e}", "code": code}

    _QUOTE_CACHE[cache_key] = (now + QUOTE_TTL, payload)
    return payload


# ============ 分时图 ============
def _parse_minute_rows(rows: list) -> list[dict]:
    """腾讯分时行: "0930 3.07 73429 22542703.00" -> {time, price, volume, amount}"""
    out = []
    for r in rows:
        parts = r.split()
        if len(parts) < 3:
            continue
        try:
            t = parts[0]
            price = float(parts[1])
            vol = float(parts[2])
            out.append({
                "time": f"{t[:2]}:{t[2:]}",
                "price": price,
                "volume": vol,
                "amount": float(parts[3]) if len(parts) > 3 else 0.0,
            })
        except (ValueError, IndexError):
            continue
    return out


def _calc_avg_price(points: list[dict]) -> list[float]:
    """累计成交额 / 累计成交量(手*100股) -> 每分钟均价"""
    avg = []
    cum_amt = 0.0
    cum_vol = 0.0  # 股数 = 手数 * 100
    for p in points:
        cum_amt += p["amount"]
        cum_vol += p["volume"] * 100  # A股 1手=100股
        avg.append(cum_amt / cum_vol if cum_vol > 0 else p["price"])
    return avg


def get_minute(code: str, asset_type: str, days: int = 1) -> dict:
    cache_key = (code, asset_type, days)
    now = time.time()
    if cache_key in _MINUTE_CACHE:
        exp, payload = _MINUTE_CACHE[cache_key]
        if exp > now:
            return payload

    try:
        if asset_type == "futures":
            return {"error": "期指分时暂不可用", "code": code, "asset_type": "futures"}

        sym = code if asset_type == "stock" else _to_sym(re.sub(r"^(sh|sz)", "", code), "convertible")

        if days == 1:
            url = f"https://web.ifzq.gtimg.cn/appstock/app/minute/query?code={sym}"
            text = _http_get(url)
            data = json.loads(text)
            node = data.get("data", {}).get(sym, {})
            inner = node.get("data", {})
            rows = inner.get("data", [])
            date_str = inner.get("date", "")
            points = _parse_minute_rows(rows)
            if not points:
                return {"error": "分时数据为空", "code": code}
            avg = _calc_avg_price(points)
            for i, p in enumerate(points):
                p["avgPrice"] = round(avg[i], 3)
            # preClose 从 quote 接口取
            q = get_quote(code, asset_type)
            pre_close = q.get("prev_close") or points[0]["price"]
            payload = {
                "code": code,
                "asset_type": asset_type,
                "date": f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:]}" if date_str else "",
                "preClose": pre_close,
                "days": 1,
                "points": points,
            }
        elif days == 5:
            url = f"https://web.ifzq.gtimg.cn/appstock/app/day/query?code={sym}"
            text = _http_get(url)
            data = json.loads(text)
            node = data.get("data", {}).get(sym, {})
            day_list = node.get("data", [])
            if not day_list:
                return {"error": "5日分时数据为空", "code": code}
            # 合并 5 日数据: 每天独立一组 points, 前端按日分段显示
            merged_days = []
            for day_item in day_list[:5]:
                d = day_item.get("date", "")
                rows = day_item.get("data", [])
                pts = _parse_minute_rows(rows)
                if not pts:
                    continue
                avg = _calc_avg_price(pts)
                for i, p in enumerate(pts):
                    p["avgPrice"] = round(avg[i], 3)
                merged_days.append({
                    "date": f"{d[:4]}-{d[4:6]}-{d[6:]}" if d else "",
                    "points": pts,
                })
            if not merged_days:
                return {"error": "5日分时合并后为空", "code": code}
            payload = {
                "code": code,
                "asset_type": asset_type,
                "days": 5,
                "day_list": merged_days,
            }
        else:
            return {"error": f"不支持的 days={days}", "code": code}
    except Exception as e:
        return {"error": f"分时获取失败: {type(e).__name__}: {e}", "code": code}

    _MINUTE_CACHE[cache_key] = (now + MINUTE_TTL, payload)
    return payload


# ============ 财务指标 ============
_FINANCE_CACHE: dict[tuple, tuple[float, dict]] = {}
FINANCE_TTL = 1800  # 30 分钟

def _safe_float(v, default=None):
    try:
        if v is None or v == '' or (isinstance(v, float) and v != v):  # NaN
            return default
        return float(v)
    except (ValueError, TypeError):
        return default

def get_finance_stock(code: str, asset_type: str) -> dict:
    """股票类财务看板: 估值快照 + 财务摘要 + 趋势"""
    import akshare as ak
    payload = {
        "code": code,
        "asset_type": asset_type,
        "snapshot": {},
        "financials": [],       # 最近N期
        "trend": {},             # 迷你趋势数据
        "warnings": [],
    }

    # 1. 估值快照 (复用腾讯 quote)
    q = get_quote(code, asset_type)
    if q and not q.get("error"):
        payload["snapshot"] = {
            "pe_ttm": q.get("pe_ttm"),
            "pb": q.get("pb"),
            "total_mv_yi": q.get("total_mv_yi"),
            "circ_mv_yi": q.get("circ_mv_yi"),
            "turnover": q.get("turnover"),
            "volume_ratio": q.get("volume_ratio"),
            "drawdown_52w_pct": None,  # 腾讯 quote 字段需重新取
            "price": q.get("price"),
        }
        # 重新取腾讯原始字段 f[62] = 距52周高点回撤%
        try:
            sym = code
            url = f"https://qt.gtimg.cn/q={sym}"
            text = _http_get(url)
            m = re.search(r'="([^"]+)"', text)
            if m:
                f = m.group(1).split("~")
                if len(f) > 62:
                    payload["snapshot"]["drawdown_52w_pct"] = _safe_float(f[62])
        except Exception:
            pass

    # PE/PB 历史分位: 接口不存在, 标注暂无
    payload["snapshot"]["pe_percentile_3y"] = None
    payload["snapshot"]["pb_percentile_3y"] = None
    payload["warnings"].append("PE/PB历史分位暂无(免费接口缺失)")

    # 2. 财务摘要 (stock_financial_abstract)
    bare = re.sub(r"^(sz|sh)", "", code)
    try:
        df = ak.stock_financial_abstract(symbol=bare)
        # 取最近 4 期列 (20260930, 20260630, 20260331, 20251231)
        period_cols = [c for c in df.columns if c.isdigit() and len(c) == 8][:4]
        # 关注的指标行
        targets = {
            "营业收入": "营业收入",
            "归母净利润": "归母净利润",
            "扣非净利润": "扣非净利润",
            "经营现金流量净额": "经营现金流",
        }
        for period in period_cols:
            row = {"period": f"{period[:4]}-{period[4:6]}-{period[6:]}"}
            for key, label in targets.items():
                match = df[df["指标"] == key]
                if not match.empty:
                    val = match.iloc[0][period]
                    row[label] = _safe_float(val)
                else:
                    row[label] = None
            # 同比增速
            growth_row = df[df["指标"] == "归属母公司净利润增长率"]
            if not growth_row.empty:
                row["归母净利润同比"] = _safe_float(growth_row.iloc[0][period])
            payload["financials"].append(row)

        # 趋势: 营收和归母净利 4 期
        revenue_row = df[df["指标"] == "营业收入"]
        profit_row = df[df["指标"] == "归母净利润"]
        if not revenue_row.empty:
            payload["trend"]["revenue"] = [_safe_float(revenue_row.iloc[0][c]) for c in period_cols]
        if not profit_row.empty:
            payload["trend"]["net_profit"] = [_safe_float(profit_row.iloc[0][c]) for c in period_cols]
        payload["trend"]["periods"] = period_cols
    except Exception as e:
        payload["warnings"].append(f"财务摘要获取失败: {type(e).__name__}")

    # 3. ROE/毛利率/净利率/资产负债率/EPS/BPS (stock_financial_analysis_indicator)
    try:
        df2 = ak.stock_financial_analysis_indicator(symbol=bare, start_year="2024")
        # 取最近 4 期 (df 按日期升序)
        recent = df2.tail(4)
        for _, r in recent.iterrows():
            period_str = str(r.get("日期", ""))[:10]
            # 匹配 financials 里的 period
            for fr in payload["financials"]:
                if fr["period"].startswith(period_str[:7]):
                    fr["ROE"] = _safe_float(r.get("净资产收益率(%)"))
                    fr["毛利率"] = _safe_float(r.get("销售毛利率(%)"))
                    fr["净利率"] = _safe_float(r.get("销售净利率(%)"))
                    fr["资产负债率"] = _safe_float(r.get("资产负债率(%)"))
                    fr["EPS"] = _safe_float(r.get("摊薄每股收益(元)"))
                    fr["BPS"] = _safe_float(r.get("每股净资产_调整前(元)"))
                    break
    except Exception as e:
        payload["warnings"].append(f"财务指标获取失败: {type(e).__name__}")

    return payload


def get_finance_convertible(code: str, asset_type: str) -> dict:
    """转债类财务看板: 转债专属指标 + 正股联动"""
    import akshare as ak
    bare = re.sub(r"^(sh|sz)", "", code)
    payload = {
        "code": code,
        "asset_type": asset_type,
        "snapshot": {},       # 转债专属快照
        "financials": [],     # 正股财务摘要
        "trend": {},          # 正股趋势
        "underlying": None,    # 正股联动信息
        "warnings": [],
    }

    # 1. 转债列表取专属指标
    try:
        df = ak.bond_cb_list_em()
        row = df[df["债券代码"] == bare]
        if not row.empty:
            r = row.iloc[0]
            payload["snapshot"] = {
                "bond_name": r.get("债券简称"),
                "conversion_price": _safe_float(r.get("转股价")),
                "conversion_value": _safe_float(r.get("转股价值")),
                "bond_price": _safe_float(r.get("债现价")),
                "premium_rate": _safe_float(r.get("转股溢价率")),
                "issue_scale_yi": _safe_float(r.get("发行规模")),
                "credit_rating": r.get("信用评级"),
                "underlying_code": str(r.get("正股代码", "")),
                "underlying_name": r.get("正股简称"),
                "underlying_price": _safe_float(r.get("正股价")),
            }
            # 强赎状态: 正股价 / 转股价
            conv_p = payload["snapshot"]["conversion_price"]
            und_p = payload["snapshot"]["underlying_price"]
            if conv_p and und_p:
                ratio = und_p / conv_p
                payload["snapshot"]["force_redeem_ratio"] = round(ratio, 3)
                # 强赎触发价通常为转股价的 130%
                payload["snapshot"]["near_force_redeem"] = ratio >= 1.3
        else:
            payload["warnings"].append(f"转债 {bare} 未在 bond_cb_list_em 中找到")
    except Exception as e:
        payload["warnings"].append(f"转债列表获取失败: {type(e).__name__}")

    # 2. 正股联动: 复用股票财务接口
    und_code = payload["snapshot"].get("underlying_code") or ""
    if und_code:
        # 正股代码加前缀
        if und_code.startswith("6"):
            und_sym = f"sh{und_code}"
        else:
            und_sym = f"sz{und_code}"
        try:
            stock_fin = get_finance_stock(und_sym, "stock")
            payload["financials"] = stock_fin.get("financials", [])
            payload["trend"] = stock_fin.get("trend", {})
            # 正股估值快照
            usnap = stock_fin.get("snapshot", {})
            payload["underlying"] = {
                "code": und_sym,
                "name": payload["snapshot"].get("underlying_name"),
                "price": usnap.get("price"),
                "pe_ttm": usnap.get("pe_ttm"),
                "pb": usnap.get("pb"),
                "total_mv_yi": usnap.get("total_mv_yi"),
                "drawdown_52w_pct": usnap.get("drawdown_52w_pct"),
            }
            # 正股最新一期 ROE
            if stock_fin.get("financials"):
                latest = stock_fin["financials"][0]
                payload["underlying"]["roe"] = latest.get("ROE")
                payload["underlying"]["net_profit_yoy"] = latest.get("归母净利润同比")
        except Exception as e:
            payload["warnings"].append(f"正股财务获取失败: {type(e).__name__}")

    # 纯债价值/YTM/剩余年限: 免费接口缺失, 标注暂无
    payload["snapshot"]["pure_bond_value"] = None
    payload["snapshot"]["ytm"] = None
    payload["snapshot"]["remaining_years"] = None
    payload["snapshot"]["premium_percentile_1y"] = None
    payload["snapshot"]["premium_percentile_3y"] = None
    payload["warnings"].append("纯债价值/YTM/剩余年限/溢价率分位暂无(免费接口缺失)")

    return payload


def get_finance(code: str, asset_type: str) -> dict:
    cache_key = (code, asset_type)
    now = time.time()
    if cache_key in _FINANCE_CACHE:
        exp, payload = _FINANCE_CACHE[cache_key]
        if exp > now:
            return payload

    try:
        if asset_type == "stock":
            payload = get_finance_stock(code, asset_type)
        elif asset_type == "convertible":
            payload = get_finance_convertible(code, asset_type)
        else:
            payload = {
                "code": code, "asset_type": asset_type,
                "snapshot": {}, "financials": [], "trend": {},
                "warnings": ["期指财务指标暂不可用"],
            }
    except Exception as e:
        payload = {"code": code, "asset_type": asset_type, "error": f"财务数据获取失败: {type(e).__name__}: {e}"}

    _FINANCE_CACHE[cache_key] = (now + FINANCE_TTL, payload)
    return payload


# ============ 桌面快捷方式生成 ============
import os
import platform
import subprocess
import tempfile


def _get_desktop_dir() -> Path | None:
    """获取当前操作系统桌面路径"""
    system = platform.system()
    if system == "Windows":
        # 优先用 USERPROFILE\Desktop, 兼容中文系统
        desktop = Path(os.environ.get("USERPROFILE", "")) / "Desktop"
        if desktop.exists():
            return desktop
        # OneDrive 桌面
        onedrive = Path(os.environ.get("USERPROFILE", "")) / "OneDrive" / "Desktop"
        if onedrive.exists():
            return onedrive
        # 服务以 SYSTEM 计划任务启动时 USERPROFILE 指向 systemprofile, 无 Desktop:
        # 回退到公共桌面 (所有用户桌面都会显示) 或扫描 C:\Users\*\Desktop
        public = Path(os.environ.get("PUBLIC", r"C:\Users\Public")) / "Desktop"
        if public.exists():
            return public
        for cand in sorted(Path(r"C:\Users").glob("*/Desktop"), reverse=True):
            if cand.is_dir() and cand.name.lower() != "public":
                return cand
        return None
    elif system == "Darwin":  # macOS
        desktop = Path.home() / "Desktop"
        return desktop if desktop.exists() else None
    elif system == "Linux":
        desktop = Path.home() / "Desktop"
        # XDG 桌面目录
        xdg = os.environ.get("XDG_DESKTOP_DIR", "")
        if xdg:
            p = Path(xdg)
            if p.exists():
                return p
        return desktop if desktop.exists() else None
    return None


def _sanitize_filename(name: str) -> str:
    """安全校验: 移除路径分隔符和非法字符, 防止路径穿越"""
    # 移除所有路径分隔符和特殊字符
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", name)
    name = name.strip().strip(".")
    if not name:
        name = "AI炒股面板"
    # 限制长度
    if len(name) > 80:
        name = name[:80]
    return name


def create_desktop_shortcut(name: str, url: str) -> dict:
    """
    跨平台生成桌面快捷方式。
    返回 {success, platform, file_path, message}
    """
    # 安全校验: URL 必须是 http/localhost
    if not re.match(r"^https?://localhost(:\d+)?/", url):
        return {"success": False, "message": "URL 安全校验失败: 仅允许 localhost http 链接"}

    safe_name = _sanitize_filename(name)
    desktop = _get_desktop_dir()
    if not desktop:
        return {"success": False, "message": "无法找到系统桌面目录，请手动创建"}

    system = platform.system()

    try:
        if system == "Windows":
            return _create_windows_shortcut(desktop, safe_name, url)
        elif system == "Darwin":
            return _create_macos_shortcut(desktop, safe_name, url)
        elif system == "Linux":
            return _create_linux_shortcut(desktop, safe_name, url)
        else:
            return {"success": False, "message": f"不支持的操作系统: {system}"}
    except PermissionError:
        return {"success": False, "message": "权限不足: 无法写入桌面目录，请以管理员身份运行"}
    except Exception as e:
        return {"success": False, "message": f"生成失败: {type(e).__name__}: {e}"}


def _create_windows_shortcut(desktop: Path, name: str, url: str) -> dict:
    """Windows: 直接生成 .url Internet Shortcut 文件 (双击自动调用默认浏览器)"""
    url_path = desktop / f"{name}.url"
    content = (
        "[InternetShortcut]\r\n"
        f"URL={url}\r\n"
        "IconIndex=13\r\n"
        "IconFile=C:\\Windows\\System32\\shell32.dll\r\n"
        "HotKey=0\r\n"
    )
    url_path.write_text(content, encoding="utf-8")
    return {
        "success": True, "platform": "Windows",
        "file_path": str(url_path),
        "message": f"已生成桌面快捷方式: {url_path.name}"
    }


def _create_macos_shortcut(desktop: Path, name: str, url: str) -> dict:
    """macOS: 创建 .webloc 文件 (plist 格式)"""
    webloc_path = desktop / f"{name}.webloc"
    # plist 格式
    content = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0">\n'
        '<dict>\n'
        f'  <key>URL</key>\n'
        f'  <string>{url}</string>\n'
        '</dict>\n'
        '</plist>\n'
    )
    webloc_path.write_text(content, encoding="utf-8")
    return {
        "success": True, "platform": "macOS",
        "file_path": str(webloc_path),
        "message": f"已生成桌面快捷方式: {webloc_path.name}"
    }


def _create_linux_shortcut(desktop: Path, name: str, url: str) -> dict:
    """Linux: 创建 .desktop 文件"""
    desktop_path = desktop / f"{name}.desktop"
    content = (
        "[Desktop Entry]\n"
        f"Type=Link\n"
        f"Name={name}\n"
        f"URL={url}\n"
        f"Icon=text-html\n"
        "Encoding=UTF-8\n"
    )
    desktop_path.write_text(content, encoding="utf-8")
    # 加可执行权限
    desktop_path.chmod(0o755)
    return {
        "success": True, "platform": "Linux",
        "file_path": str(desktop_path),
        "message": f"已生成桌面快捷方式: {desktop_path.name}"
    }


class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(PROJECT_ROOT), **kwargs)

    def end_headers(self):
        self.send_header('Access-Control-Allow-Origin', '*')
        super().end_headers()

    def _send_json(self, obj: dict, status: int = 200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)

        if parsed.path == "/api/kline":
            code = (qs.get("code") or [""])[0]
            asset_type = (qs.get("type") or ["stock"])[0]
            period = (qs.get("period") or ["day"])[0]
            adjust = (qs.get("adjust") or ["qfq"])[0]
            overlay = int((qs.get("overlay") or ["0"])[0])
            if not code:
                self._send_json({"error": "missing code"}, status=400)
                return
            payload = get_kline(code, asset_type, period, adjust, overlay)
            status = 200 if "error" not in payload else 502
            self._send_json(payload, status=status)
            return

        if parsed.path == "/api/quote":
            code = (qs.get("code") or [""])[0]
            asset_type = (qs.get("type") or ["stock"])[0]
            if not code:
                self._send_json({"error": "missing code"}, status=400)
                return
            payload = get_quote(code, asset_type)
            status = 200 if "error" not in payload else 502
            self._send_json(payload, status=status)
            return

        if parsed.path == "/api/minute":
            code = (qs.get("code") or [""])[0]
            asset_type = (qs.get("type") or ["stock"])[0]
            days = int((qs.get("days") or ["1"])[0])
            if not code:
                self._send_json({"error": "missing code"}, status=400)
                return
            payload = get_minute(code, asset_type, days)
            status = 200 if "error" not in payload else 502
            self._send_json(payload, status=status)
            return

        if parsed.path == "/api/finance":
            code = (qs.get("code") or [""])[0]
            asset_type = (qs.get("type") or ["stock"])[0]
            if not code:
                self._send_json({"error": "missing code"}, status=400)
                return
            payload = get_finance(code, asset_type)
            status = 200 if "error" not in payload else 502
            self._send_json(payload, status=status)
            return

        if parsed.path == "/api/desktop_shortcut":
            name = (qs.get("name") or ["AI炒股面板"])[0]
            url = (qs.get("url") or [""])[0]
            if not url:
                self._send_json({"success": False, "message": "缺少 url 参数"}, status=400)
                return
            payload = create_desktop_shortcut(name, url)
            status = 200 if payload.get("success") else 500
            self._send_json(payload, status=status)
            return

        super().do_GET()


if __name__ == '__main__':
    # ThreadingHTTPServer: 每条连接独立线程处理, 避免浏览器 keep-alive 连接阻塞后续请求
    with http.server.ThreadingHTTPServer(("", PORT), Handler) as httpd:
        httpd.daemon_threads = True
        url = f"http://localhost:{PORT}/frontend/index.html"
        print(f"前端面板已启动: {url}")
        print(f"项目根目录: {PROJECT_ROOT}")
        print(f"K线 API: http://localhost:{PORT}/api/kline?code=sz000002&type=stock")
        print(f"盘口 API: http://localhost:{PORT}/api/quote?code=sz000002&type=stock")
        print("按 Ctrl+C 停止服务")
        try:
            # AI_STOCK_NO_BROWSER=1 时静默启动(供开机自启计划任务使用), 不自动打开浏览器
            if os.environ.get("AI_STOCK_NO_BROWSER") != "1":
                webbrowser.open(url)
        except Exception:
            pass
        httpd.serve_forever()
