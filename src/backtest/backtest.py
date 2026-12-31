"""
backtest.py — 三层组合真实历史回测框架

三层数据全部来自真实历史数据(见 src/backtest/layers.py):
  small_cap   : P4 滚动样本外验证持仓与净收益(日频按持仓收盘价盯市)
  convertible : 双低轮动真实历史(与实盘规则一致, 月度调仓, 扣交易成本)
  futures     : IC/IM 真实合约日线 + 现货指数, 按贴水阈值规则选择近/远月, 到期移仓
  benchmark   : 本地通达信指数日线 (沪深300 / 中证500)

组合权重直接读取 config/rules.json 的各层权重上限, cash = 1 - 三层之和。
组合按日频对齐(取三层共同交易日), 现金部分按年化无风险利率 2% 计息。

数据质量标注:
  data_quality = "real"          : 真实历史数据
  data_quality = "real_rotation" : 真实历史数据(轮动策略)
  data_quality = "unavailable"   : 数据缺失, 该层不可用
conclusion_validity:
  full    : 三层均为真实历史数据且基准真实
  partial : 部分层真实, 其余层缺失/非真实
  invalid : 没有真实层可用

独立运行: python src/backtest/backtest.py
"""
from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

BASE_DIR = Path(__file__).resolve().parents[2]
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from src import notice_policy  # noqa: E402
from src.backtest import layers  # noqa: E402
from src.backtest.layers import LayerNav, target_weights_from_rules  # noqa: E402,F401

REAL_QUALITIES = ("real", "real_rotation")
LAYER_KEYS = ("small_cap", "convertible", "futures")


@dataclass
class BacktestConfig:
    """回测配置(默认权重读取 config/rules.json)"""
    start_date: str | None = None
    end_date: str | None = None
    weights: dict = field(default_factory=target_weights_from_rules)
    risk_free_rate: float = 0.02
    benchmark: list = field(default_factory=lambda: ["sh000300", "sh000905"])
    trading_days_per_year: int = 252


# ================================================================
# 历史数据获取
# ================================================================
class HistoricalDataProvider:
    """三层历史净值获取(真实数据, 构建失败时标记 unavailable 而非回退模拟)。"""

    def __init__(self, config: BacktestConfig, rules: dict | None = None):
        self.config = config
        self.rules = rules or layers.load_rules()

    def _safe(self, layer_name: str, fn):
        try:
            return fn()
        except Exception as e:  # 单层数据问题不阻塞其它层, 在报告中如实标记
            print(f"[backtest] {layer_name} 历史数据构建失败: {type(e).__name__}: {e}")
            return LayerNav(layer_name=layer_name, data_quality="unavailable",
                            source=f"unavailable: {type(e).__name__}: {e}")

    def fetch_small_cap_nav(self) -> LayerNav:
        return self._safe("small_cap", lambda: layers.build_small_cap_nav(
            self.config.start_date, self.config.end_date))

    def fetch_convertible_nav(self) -> LayerNav:
        return self._safe("convertible", lambda: layers.build_convertible_nav(
            self.config.start_date, self.config.end_date, rules=self.rules))

    def fetch_futures_nav(self) -> LayerNav:
        return self._safe("futures", lambda: layers.build_futures_nav(
            self.config.start_date, self.config.end_date, rules=self.rules))

    def fetch_benchmark_nav(self, code: str) -> LayerNav:
        return self._safe(code, lambda: layers.build_benchmark_nav(
            code, self.config.start_date, self.config.end_date))


# ================================================================
# 组合回测引擎
# ================================================================
class PortfolioBacktester:
    """三层组合回测引擎(日频)。"""

    def __init__(self, config: BacktestConfig):
        self.config = config
        self.layers: dict[str, LayerNav] = {}
        self.benchmarks: dict[str, LayerNav] = {}
        self.portfolio_nav: pd.Series = pd.Series(dtype=float)
        self.portfolio_returns: pd.Series = pd.Series(dtype=float)
        self.layer_returns: pd.DataFrame = pd.DataFrame()
        self.bench_return_series: dict[str, pd.Series] = {}

    def load_data(self):
        provider = HistoricalDataProvider(self.config)
        self.layers["small_cap"] = provider.fetch_small_cap_nav()
        self.layers["convertible"] = provider.fetch_convertible_nav()
        self.layers["futures"] = provider.fetch_futures_nav()
        for code in self.config.benchmark:
            self.benchmarks[code] = provider.fetch_benchmark_nav(code)

    def _rf_daily(self) -> float:
        return (1.0 + self.config.risk_free_rate) ** (1.0 / 252.0) - 1.0

    def run(self):
        """按日频对齐三层收益并合成组合净值; 任一核心层不可用时组合不生成。"""
        rets = {}
        for k in LAYER_KEYS:
            layer = self.layers.get(k)
            if layer is None or layer.data_quality not in REAL_QUALITIES or not layer.dates:
                self.portfolio_nav = pd.Series(dtype=float)
                self.portfolio_returns = pd.Series(dtype=float)
                self.layer_returns = pd.DataFrame()
                return
            rets[k] = pd.Series(layer.returns, index=layer.dates, dtype=float)
        df = pd.DataFrame(rets).dropna()
        if len(df) < 2:
            self.portfolio_nav = pd.Series(dtype=float)
            self.portfolio_returns = pd.Series(dtype=float)
            self.layer_returns = pd.DataFrame()
            return
        self.layer_returns = df
        w = self.config.weights
        rf_d = self._rf_daily()
        port_r = (w["small_cap"] * df["small_cap"] + w["convertible"] * df["convertible"]
                  + w["futures"] * df["futures"] + w["cash"] * rf_d)
        self.portfolio_returns = port_r
        self.portfolio_nav = (1.0 + port_r).cumprod()

        # 基准收益对齐到组合窗口
        for code, b in self.benchmarks.items():
            if b.data_quality == "real" and b.dates:
                s = pd.Series(b.returns, index=b.dates, dtype=float)
                self.bench_return_series[code] = s.reindex(df.index)

    @staticmethod
    def _series_metrics(returns: pd.Series, rf_d: float, ppy: float = 252.0) -> dict:
        r = pd.to_numeric(returns, errors="coerce").dropna()
        if len(r) < 2:
            return {}
        nav = (1.0 + r).cumprod()
        total = float(nav.iloc[-1] - 1.0)
        ann = float((1.0 + total) ** (ppy / len(r)) - 1.0) if total > -1 else -1.0
        peak = np.maximum.accumulate(np.concatenate([[1.0], nav.to_numpy()]))
        curve = np.concatenate([[1.0], nav.to_numpy()])
        max_dd = float(np.min(curve / peak - 1.0))
        vol = float(r.std(ddof=1) * np.sqrt(ppy)) if len(r) > 1 else 0.0
        ex = r - rf_d
        std = float(ex.std(ddof=1))
        sharpe = float(ex.mean() / std * np.sqrt(ppy)) if std > 0 else 0.0
        calmar = float(ann / abs(max_dd)) if max_dd != 0 else 0.0
        cur = 1.0
        worst = 1.0
        for x in r:
            cur *= (1.0 + x)
            worst = min(worst, cur)
        return {
            "total_return": round(total, 4),
            "annual_return": round(ann, 4),
            "volatility": round(vol, 4),
            "max_drawdown": round(max_dd, 4),
            "sharpe": round(sharpe, 4),
            "calmar": round(calmar, 4),
            "trading_days": int(len(r)),
        }

    def calc_metrics(self) -> dict:
        """计算组合/分层/基准指标、贡献度与相关性矩阵。"""
        if len(self.portfolio_returns) < 2:
            return {}
        rf_d = self._rf_daily()
        ppy = float(self.config.trading_days_per_year)
        m = self._series_metrics(self.portfolio_returns, rf_d, ppy)
        m["start_date"] = str(self.portfolio_returns.index[0])
        m["end_date"] = str(self.portfolio_returns.index[-1])

        w = self.config.weights
        contributions = {}
        for k in LAYER_KEYS:
            r_k = self.layer_returns[k]
            cum_k = float((1.0 + r_k).prod() - 1.0)
            contributions[k] = round(w[k] * cum_k, 4)
        contributions["cash"] = round(w["cash"] * ((1.0 + rf_d) ** len(self.portfolio_returns) - 1.0), 4)
        m["layer_contributions"] = contributions

        m["correlation_matrix"] = self.layer_returns.corr().round(4).to_dict()

        bench_out = {}
        for code, b in self.benchmarks.items():
            if code in self.bench_return_series and self.bench_return_series[code].notna().sum() > 1:
                bm = self._series_metrics(self.bench_return_series[code].fillna(0.0), rf_d, ppy)
                bm["data_quality"] = b.data_quality
                bm["source"] = b.source
                bench_out[code] = bm
            else:
                bench_out[code] = {"data_quality": b.data_quality, "source": b.source}
        m["benchmark_comparison"] = bench_out
        m["portfolio_nav_sample"] = [round(x, 4) for x in self.portfolio_nav.iloc[:5].tolist()]
        return m

    def sensitivity_analysis(self) -> dict:
        """权重敏感性: 各层在基准权重基础上 ±0.05(现金自动平衡)。"""
        if len(self.portfolio_returns) < 2:
            return {}
        rf_d = self._rf_daily()
        ppy = float(self.config.trading_days_per_year)
        base_w = self.config.weights
        lr = self.layer_returns
        results = {}

        def _eval(w: dict) -> dict:
            r = (w["small_cap"] * lr["small_cap"] + w["convertible"] * lr["convertible"]
                 + w["futures"] * lr["futures"] + w["cash"] * rf_d)
            sm = self._series_metrics(r, rf_d, ppy)
            return {
                "annual_return": sm.get("annual_return"),
                "max_drawdown": sm.get("max_drawdown"),
                "sharpe": sm.get("sharpe"),
                "cash_weight": round(w["cash"], 2),
            }

        for key in LAYER_KEYS:
            base_v = float(base_w[key])
            for delta in (-0.05, 0.05):
                w = dict(base_w)
                v = round(max(0.0, min(1.0, base_v + delta)), 4)
                w[key] = v
                w["cash"] = round(1.0 - sum(w[k] for k in LAYER_KEYS), 4)
                if w["cash"] < -1e-9:
                    continue
                results[f"{key}_{v:.2f}"] = _eval(w)
        results["baseline"] = _eval(base_w)
        return results


# ================================================================
# 报告输出
# ================================================================
def determine_validity(layer_qualities: dict, benchmark_qualities: dict) -> tuple[str, str]:
    """根据各层/基准数据质量判定 conclusion_validity。"""
    qs = [layer_qualities.get(k, "unavailable") for k in LAYER_KEYS]
    real_layers = [k for k in LAYER_KEYS if layer_qualities.get(k) in REAL_QUALITIES]
    bad_layers = [k for k in LAYER_KEYS if k not in real_layers]
    bench_ok = bool(benchmark_qualities) and all(v == "real" for v in benchmark_qualities.values())
    if len(real_layers) == len(LAYER_KEYS) and bench_ok:
        return "full", "三层组合与基准均为真实历史数据(小市值=P4滚动样本外/转债=双低轮动/期指=合约基差规则), 回测指标具备研究参考价值"
    if not real_layers:
        return "invalid", "三层组合均无可用真实历史数据, 回测指标不具参考价值"
    reason = f"真实层({','.join(real_layers)})已接入真实历史数据, 但层({','.join(bad_layers) or 'none'})缺失或非真实"
    if not bench_ok:
        reason += "; 基准数据不完整"
    return "partial", reason


def generate_report(metrics: dict, sensitivity: dict, layers: dict, benchmarks: dict,
                    output_path: Path, config: BacktestConfig | None = None,
                    provider_meta: dict | None = None):
    """生成回测报告 JSON(含数据质量、方法论、局限性与免责声明)。"""
    layer_qualities = {name: layer.data_quality for name, layer in layers.items()}
    bench_qualities = {code: b.data_quality for code, b in benchmarks.items()}
    validity, validity_reason = determine_validity(layer_qualities, bench_qualities)

    cfg = config or BacktestConfig()
    window = {}
    if metrics:
        window = {"start_date": metrics.get("start_date"), "end_date": metrics.get("end_date"),
                  "trading_days": metrics.get("trading_days")}

    method_notes = {}
    for name in LAYER_KEYS:
        layer = layers.get(name)
        if layer is None:
            continue
        meta = dict(layer.meta or {})
        method_notes[name] = {
            "data_quality": layer.data_quality,
            "source": layer.source,
            **meta,
        }

    data_gaps = []
    for name in LAYER_KEYS:
        mn = method_notes.get(name) or {}
        for lim in mn.get("limitations") or []:
            data_gaps.append(f"[{name}] {lim}")
    data_gaps.append("[组合] 历史回测为日频收盘价近似成交, 未逐笔模拟盘中冲击成本与流动性约束")
    data_gaps.append("[组合] 历史表现不代表未来收益; 系统不接入券商、不执行真实交易")

    report = {
        "conclusion_validity": validity,
        "validity_reason": validity_reason,
        "config": {
            "start_date": window.get("start_date") or cfg.start_date,
            "end_date": window.get("end_date") or cfg.end_date,
            "weights": cfg.weights,
            "risk_free_rate": cfg.risk_free_rate,
            "layer_data_quality": layer_qualities,
            "benchmark_data_quality": bench_qualities,
        },
        "window": window,
        "layer_method_notes": method_notes,
        "data_gaps": data_gaps,
        "disclaimer": notice_policy.DISCLAIMER,
        "disclaimer_version": notice_policy.DISCLAIMER_VERSION,
        "metrics": metrics,
        "sensitivity": sensitivity,
        "timestamp": pd.Timestamp.now().isoformat(),
    }
    if provider_meta:
        report["provider_meta"] = provider_meta
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2, default=str)
    print(f"回测报告已写入: {output_path}")
    return report


# ================================================================
# 主入口
# ================================================================
def run_backtest() -> dict:
    """执行真实历史回测全流程并打印结果。"""
    cfg = BacktestConfig()
    bt = PortfolioBacktester(cfg)
    bt.load_data()
    bt.run()
    metrics = bt.calc_metrics()
    sensitivity = bt.sensitivity_analysis()

    output_path = BASE_DIR / "data" / "output" / "backtest_report.json"
    report = generate_report(metrics, sensitivity, bt.layers, bt.benchmarks, output_path, config=cfg)

    print("\n" + "=" * 70)
    print(f"三层组合真实历史回测  validity={report['conclusion_validity']}")
    print("=" * 70)
    if not metrics:
        print("  组合指标不可用(存在缺失层), 详见报告 layer_method_notes")
    else:
        print(f"\n[组合指标] {metrics['start_date']} ~ {metrics['end_date']} ({metrics['trading_days']} 交易日)")
        print(f"  总收益:     {metrics['total_return']:.2%}")
        print(f"  年化收益:   {metrics['annual_return']:.2%}")
        print(f"  年化波动:   {metrics['volatility']:.2%}")
        print(f"  最大回撤:   {metrics['max_drawdown']:.2%}")
        print(f"  夏普比率:   {metrics['sharpe']:.4f}")
        print(f"  Calmar:     {metrics['calmar']:.4f}")
        print("\n[三层贡献度]")
        for k, v in metrics["layer_contributions"].items():
            print(f"  {k:<12}: {v:.2%}")
        print("\n[相关性矩阵]")
        print(pd.DataFrame(metrics["correlation_matrix"]).to_string())
        print("\n[基准对比]")
        for code, m in metrics["benchmark_comparison"].items():
            if "annual_return" in m:
                print(f"  {code}: 年化={m['annual_return']:.2%}, 最大回撤={m['max_drawdown']:.2%}, "
                      f"夏普={m['sharpe']:.4f}, quality={m['data_quality']}")
            else:
                print(f"  {code}: 不可用 ({m.get('data_quality')})")
    if sensitivity:
        print("\n[权重敏感性分析]")
        print(f"  {'场景':<20} {'年化收益':<10} {'最大回撤':<10} {'现金权重':<10}")
        print("  " + "-" * 50)
        for k, v in sensitivity.items():
            print(f"  {k:<20} {v['annual_return']:<10.2%} {v['max_drawdown']:<10.2%} {v['cash_weight']:<10.2f}")
    print("\n[数据质量]")
    for name, layer in bt.layers.items():
        print(f"  {name}: {layer.data_quality} ({layer.source})")
    print(f"\n报告文件: {output_path}")
    print("=" * 70)
    return report


if __name__ == "__main__":
    run_backtest()
