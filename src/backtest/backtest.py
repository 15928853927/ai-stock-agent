"""
backtest.py — 三层组合历史回测框架
第二步: 接入沪深300/中证500真实历史数据(腾讯历史K线接口), 三层仍为模拟数据。

三层权重配置:
  small_cap   : 0.20
  convertible : 0.20
  futures     : 0.30
  cash        : 0.30 (现金部分按无风险利率 2% 年化)

输出指标:
  组合净值曲线 / 年化收益 / 最大回撤 / 夏普比率 / Calmar
  三层各自贡献度 / 两两相关性矩阵
  基准对比: 沪深300 / 中证500 (真实历史数据)

数据质量标注:
  data_quality = "real"       : 真实历史数据(腾讯K线接口)
  data_quality = "simulated"  : 模拟数据(三层待替换)

独立运行: python src/backtest/backtest.py
"""
import json
import sys
import urllib.request
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

BASE_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE_DIR))


# ================================================================
# 1. 数据结构定义
# ================================================================
@dataclass
class LayerNav:
    """单层净值序列"""
    layer_name: str
    dates: list[date] = field(default_factory=list)
    nav: list[float] = field(default_factory=list)          # 净值, 起始=1.0
    returns: list[float] = field(default_factory=list)      # 日收益率
    data_quality: str = "simulated"                         # real / simulated
    source: str = ""                                        # 数据来源说明


@dataclass
class BacktestConfig:
    """回测配置"""
    start_date: str = "2024-01-01"
    end_date: str = "2026-12-14"
    rebalance_freq: str = "monthly"          # monthly / quarterly
    weights: dict = field(default_factory=lambda: {
        "small_cap": 0.20,
        "convertible": 0.20,
        "futures": 0.30,
        "cash": 0.30,
    })
    risk_free_rate: float = 0.02             # 年化无风险利率(现金部分)
    benchmark: list = field(default_factory=lambda: ["sh000300", "sh000905"])  # 沪深300 / 中证500


# ================================================================
# 2. 历史数据获取接口 (第一步: 模拟数据填充)
# ================================================================
def _generate_simulated_nav(
    layer_name: str,
    start: str,
    end: str,
    annual_return: float,
    annual_vol: float,
    seed: int,
) -> LayerNav:
    """生成模拟月度净值序列 (随机游走)。"""
    rng = np.random.default_rng(seed)
    dates = pd.date_range(start=start, end=end, freq="ME")  # 月末
    n = len(dates)
    # 月度收益率: 年化收益/12, 年化波动/sqrt(12)
    mu = annual_return / 12
    sigma = annual_vol / np.sqrt(12)
    monthly_returns = rng.normal(mu, sigma, n)
    nav = np.cumprod(1 + monthly_returns)
    nav = np.insert(nav, 0, 1.0)  # 起始净值=1.0
    monthly_returns = np.insert(monthly_returns, 0, 0.0)

    return LayerNav(
        layer_name=layer_name,
        dates=[d.date() for d in dates] + [dates[0].date() - timedelta(days=30)],
        nav=nav.tolist(),
        returns=monthly_returns.tolist(),
        data_quality="simulated",
        source="simulated_random_walk",
    )


class HistoricalDataProvider:
    """三层历史净值数据获取。第一步用模拟数据, 后续替换为 akshare 真实数据。"""

    def __init__(self, config: BacktestConfig):
        self.config = config

    def fetch_small_cap_nav(self) -> LayerNav:
        """小市值层: 模拟年化15%, 波动20%。"""
        return _generate_simulated_nav(
            "small_cap", self.config.start_date, self.config.end_date,
            annual_return=0.15, annual_vol=0.20, seed=42,
        )

    def fetch_convertible_nav(self) -> LayerNav:
        """转债层: 当前5只 watchlist 转债等权历史净值(腾讯K线)。
        注意: 无法还原当时双低候选池, 存在存活偏差 -> data_quality='partial'。"""
        codes = ["sz127061", "sz128142", "sz123107", "sz127040", "sh113042"]
        monthly_navs = {}
        for code in codes:
            url = f"http://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={code},day,{self.config.start_date},{self.config.end_date},640,qfq"
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                data = json.loads(urllib.request.urlopen(req, timeout=10).read().decode("utf-8"))
                rows = data["data"][code]["day"]
            except Exception as e:
                print(f"[backtest] 转债 {code} 取数失败: {e}")
                continue
            df = pd.DataFrame(rows, columns=["date", "open", "close", "high", "low", "volume"])
            df["date"] = pd.to_datetime(df["date"])
            df["close"] = df["close"].astype(float)
            df = df.set_index("date")
            monthly = df["close"].resample("ME").last().dropna()
            monthly_navs[code] = monthly

        if not monthly_navs:
            return _generate_simulated_nav("convertible", self.config.start_date, self.config.end_date, 0.08, 0.10, seed=43)

        # 等权组合: 对齐日期后平均月度收益
        df_all = pd.DataFrame(monthly_navs)
        monthly_returns = df_all.pct_change().dropna()
        equal_weight_returns = monthly_returns.mean(axis=1)
        nav = (1 + equal_weight_returns).cumprod()

        return LayerNav(
            layer_name="convertible",
            dates=[d.date() for d in equal_weight_returns.index],
            nav=nav.tolist(),
            returns=equal_weight_returns.tolist(),
            data_quality="partial",
            source="tencent_kline_equal_weight_current_5_watchlist",
        )

    def fetch_futures_nav(self) -> LayerNav:
        """期指层: 模拟数据(基于中证500收益特征 + 基差假设)。
        换月点无法准确还原 -> data_quality="simulated"。"""
        # 基于中证500真实年化收益(~8%) + 基差假设(年化贴水收敛5%)
        # 模拟年化收益 ≈ 8% + 5% = 13%, 波动18%
        return _generate_simulated_nav(
            "futures", self.config.start_date, self.config.end_date,
            annual_return=0.13, annual_vol=0.18, seed=44,
        )

    def fetch_benchmark_nav(self, code: str) -> LayerNav:
        """基准: 腾讯历史K线接口取沪深300/中证500真实日线, 转月度净值。
        code: sh000300 (沪深300) / sh000905 (中证500)"""
        start = self.config.start_date
        end = self.config.end_date
        url = f"http://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={code},day,{start},{end},640,qfq"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            data = json.loads(urllib.request.urlopen(req, timeout=10).read().decode("utf-8"))
            k = data["data"][code]
            rows = k["day"]
        except Exception as e:
            print(f"[backtest] 基准 {code} 腾讯K线取数失败: {e}")
            return LayerNav(layer_name=code, data_quality="failed", source=f"tencent_kline_failed: {e}")

        # 转月度: 取每月最后一个交易日收盘价
        df = pd.DataFrame(rows, columns=["date", "open", "close", "high", "low", "volume"])
        df["date"] = pd.to_datetime(df["date"])
        df["close"] = df["close"].astype(float)
        df = df.set_index("date")
        monthly = df["close"].resample("ME").last().dropna()

        # 月度收益率
        monthly_returns = monthly.pct_change().dropna()
        nav = (1 + monthly_returns).cumprod()

        return LayerNav(
            layer_name=code,
            dates=[d.date() for d in monthly_returns.index],
            nav=nav.tolist(),
            returns=monthly_returns.tolist(),
            data_quality="real",
            source=f"tencent_kline_{code}",
        )


# ================================================================
# 3. 组合回测引擎
# ================================================================
class PortfolioBacktester:
    """三层组合回测引擎"""

    def __init__(self, config: BacktestConfig):
        self.config = config
        self.layers: dict[str, LayerNav] = {}
        self.benchmarks: dict[str, LayerNav] = {}
        self.portfolio_nav: pd.Series = pd.Series(dtype=float)
        self.portfolio_returns: pd.Series = pd.Series(dtype=float)

    def load_data(self):
        """加载三层 + 基准历史数据"""
        provider = HistoricalDataProvider(self.config)
        self.layers["small_cap"] = provider.fetch_small_cap_nav()
        self.layers["convertible"] = provider.fetch_convertible_nav()
        self.layers["futures"] = provider.fetch_futures_nav()
        for code in self.config.benchmark:
            self.benchmarks[code] = provider.fetch_benchmark_nav(code)

    def run(self):
        """执行回测: 按权重合成组合净值 (月度频率)"""
        # 对齐日期: 取三层交集
        all_dates = set(self.layers["small_cap"].dates)
        for k in ["convertible", "futures"]:
            all_dates &= set(self.layers[k].dates)
        common_dates = sorted(all_dates)

        # 按权重合成月度收益
        w = self.config.weights
        monthly_returns = []
        for i, d in enumerate(common_dates):
            r_sc = self.layers["small_cap"].returns[self.layers["small_cap"].dates.index(d)]
            r_cb = self.layers["convertible"].returns[self.layers["convertible"].dates.index(d)]
            r_fu = self.layers["futures"].returns[self.layers["futures"].dates.index(d)]
            r_cash = self.config.risk_free_rate / 12  # 月度无风险利率
            r_port = w["small_cap"] * r_sc + w["convertible"] * r_cb + w["futures"] * r_fu + w["cash"] * r_cash
            monthly_returns.append(r_port)

        nav = np.cumprod(1 + np.array(monthly_returns))

        self.portfolio_nav = pd.Series(nav, index=common_dates)
        self.portfolio_returns = pd.Series(monthly_returns, index=common_dates)

    def calc_metrics(self) -> dict:
        """计算年化收益/最大回撤/夏普/Calmar/贡献度/相关性矩阵"""
        if len(self.portfolio_returns) < 2:
            return {}

        # 月度 -> 年化
        n_months = len(self.portfolio_returns)
        total_return = self.portfolio_nav.iloc[-1] / self.portfolio_nav.iloc[0] - 1
        annual_return = (1 + total_return) ** (12 / n_months) - 1

        # 最大回撤
        peak = self.portfolio_nav.cummax()
        drawdown = (self.portfolio_nav - peak) / peak
        max_drawdown = drawdown.min()

        # 夏普 (月度)
        monthly_rf = self.config.risk_free_rate / 12
        excess = self.portfolio_returns - monthly_rf
        sharpe = (excess.mean() / excess.std()) * np.sqrt(12) if excess.std() > 0 else 0

        # Calmar
        calmar = annual_return / abs(max_drawdown) if max_drawdown != 0 else 0

        # 三层贡献度
        w = self.config.weights
        contributions = {
            "small_cap": w["small_cap"] * np.mean(self.layers["small_cap"].returns) * 12,
            "convertible": w["convertible"] * np.mean(self.layers["convertible"].returns) * 12,
            "futures": w["futures"] * np.mean(self.layers["futures"].returns) * 12,
            "cash": w["cash"] * self.config.risk_free_rate,
        }

        # 相关性矩阵: 对齐长度(取最短层)
        min_len = min(len(self.layers["small_cap"].returns), len(self.layers["convertible"].returns), len(self.layers["futures"].returns))
        df_returns = pd.DataFrame({
            "small_cap": self.layers["small_cap"].returns[:min_len],
            "convertible": self.layers["convertible"].returns[:min_len],
            "futures": self.layers["futures"].returns[:min_len],
        })
        corr_matrix = df_returns.corr().round(4).to_dict()

        # 基准对比
        benchmark_metrics = {}
        for code, b in self.benchmarks.items():
            b_nav = pd.Series(b.nav)
            b_total = b_nav.iloc[-1] / b_nav.iloc[0] - 1
            b_annual = (1 + b_total) ** (12 / len(b_nav)) - 1
            benchmark_metrics[code] = {
                "annual_return": round(b_annual, 4),
                "data_quality": b.data_quality,
            }

        return {
            "total_return": round(total_return, 4),
            "annual_return": round(annual_return, 4),
            "max_drawdown": round(max_drawdown, 4),
            "sharpe": round(sharpe, 4),
            "calmar": round(calmar, 4),
            "layer_contributions": {k: round(v, 4) for k, v in contributions.items()},
            "correlation_matrix": corr_matrix,
            "benchmark_comparison": benchmark_metrics,
            "portfolio_nav_sample": [round(x, 4) for x in self.portfolio_nav.tolist()[:5]],
        }

    def sensitivity_analysis(self) -> dict:
        """权重敏感性分析: 各层权重 ±0.1 变动"""
        base_w = self.config.weights
        results = {}

        # 对齐长度
        min_len = min(
            len(self.layers["small_cap"].returns),
            len(self.layers["convertible"].returns),
            len(self.layers["futures"].returns),
        )
        sc = np.array(self.layers["small_cap"].returns[:min_len])
        cb = np.array(self.layers["convertible"].returns[:min_len])
        fu = np.array(self.layers["futures"].returns[:min_len])

        # 小市值 0.1-0.3
        for w_sc in [0.10, 0.20, 0.30]:
            w = base_w.copy()
            w["small_cap"] = w_sc
            w["cash"] = 1 - w_sc - w["convertible"] - w["futures"]
            port_r = w["small_cap"] * sc + w["convertible"] * cb + w["futures"] * fu + w["cash"] * self.config.risk_free_rate / 12
            nav = np.cumprod(1 + port_r)
            annual = (nav[-1]) ** (12 / len(nav)) - 1
            peak = np.maximum.accumulate(nav)
            dd = ((nav - peak) / peak).min()
            results[f"small_cap_{w_sc:.1f}"] = {
                "annual_return": round(annual, 4),
                "max_drawdown": round(dd, 4),
                "cash_weight": round(w["cash"], 2),
            }

        # 转债 0.1-0.3
        for w_cb in [0.10, 0.20, 0.30]:
            w = base_w.copy()
            w["convertible"] = w_cb
            w["cash"] = 1 - w["small_cap"] - w_cb - w["futures"]
            port_r = w["small_cap"] * sc + w["convertible"] * cb + w["futures"] * fu + w["cash"] * self.config.risk_free_rate / 12
            nav = np.cumprod(1 + port_r)
            annual = (nav[-1]) ** (12 / len(nav)) - 1
            peak = np.maximum.accumulate(nav)
            dd = ((nav - peak) / peak).min()
            results[f"convertible_{w_cb:.1f}"] = {
                "annual_return": round(annual, 4),
                "max_drawdown": round(dd, 4),
                "cash_weight": round(w["cash"], 2),
            }

        # 期指 0.2-0.4
        for w_fu in [0.20, 0.30, 0.40]:
            w = base_w.copy()
            w["futures"] = w_fu
            w["cash"] = 1 - w["small_cap"] - w["convertible"] - w_fu
            port_r = w["small_cap"] * sc + w["convertible"] * cb + w["futures"] * fu + w["cash"] * self.config.risk_free_rate / 12
            nav = np.cumprod(1 + port_r)
            annual = (nav[-1]) ** (12 / len(nav)) - 1
            peak = np.maximum.accumulate(nav)
            dd = ((nav - peak) / peak).min()
            results[f"futures_{w_fu:.1f}"] = {
                "annual_return": round(annual, 4),
                "max_drawdown": round(dd, 4),
                "cash_weight": round(w["cash"], 2),
            }

        return results


# ================================================================
# 4. 报告输出
# ================================================================
def generate_report(metrics: dict, sensitivity: dict, layers: dict, benchmarks: dict, output_path: Path):
    """生成回测报告 JSON"""
    # 动态生成 conclusion_validity:
    #   valid   - 三层均为 real
    #   partial - 部分层 real/partial, 部分层 simulated
    #   invalid - 三层均为 simulated
    layer_qualities = {name: layer.data_quality for name, layer in layers.items()}
    qualities = list(layer_qualities.values())
    all_simulated = all(q == "simulated" for q in qualities)
    all_real = all(q == "real" for q in qualities)
    if all_simulated:
        validity = "invalid"
        validity_reason = "三层组合数据均为模拟，组合指标不具决策参考价值；仅基准数据为真实，可用于校准模拟区间"
    elif all_real:
        validity = "valid"
        validity_reason = "三层组合数据均为真实历史数据，组合指标具备决策参考价值"
    else:
        validity = "partial"
        real_layers = [k for k, q in layer_qualities.items() if q in ("real", "partial")]
        validity_reason = f"部分层({','.join(real_layers)})已接入真实/部分真实历史数据，其余层仍为模拟，组合指标仅供参考"

    report = {
        "conclusion_validity": validity,
        "validity_reason": validity_reason,
        "config": {
            "start_date": "2024-01-01",
            "end_date": "2026-12-14",
            "weights": {"small_cap": 0.20, "convertible": 0.20, "futures": 0.30, "cash": 0.30},
            "layer_data_quality": layer_qualities,
            "benchmark_data_quality": {code: b.data_quality for code, b in benchmarks.items()},
        },
        "layer_method_notes": {
            "convertible": {
                "backtest_method": "equal_weight_fixed_5",
                "method_note": "等权持有当前watchlist 5只转债，非双低轮动，不代表双低策略历史表现",
                "interpretation": "该数字仅反映5只特定转债过去2.5年的等权价格变化，受存活偏差影响，不可用于评估双低策略有效性",
            },
            "small_cap": {
                "backtest_method": "simulated_random_walk",
                "method_note": "模拟随机游走，非真实小市值策略历史表现",
                "interpretation": "该数字仅用于验证回测框架，不可用于评估小市值策略有效性",
            },
            "futures": {
                "backtest_method": "simulated_basis_assumption",
                "method_note": "基于中证500真实收益+基差假设模拟，非真实期指策略历史表现",
                "interpretation": "该数字仅用于验证回测框架，不可用于评估期指策略有效性",
            },
        },
        "metrics": metrics,
        "sensitivity": sensitivity,
        "timestamp": pd.Timestamp.now().isoformat(),
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2, default=str)
    print(f"回测报告已写入: {output_path}")


# ================================================================
# 主入口
# ================================================================
def run_backtest():
    """执行回测全流程并打印结果"""
    cfg = BacktestConfig()
    bt = PortfolioBacktester(cfg)
    bt.load_data()
    bt.run()
    metrics = bt.calc_metrics()
    sensitivity = bt.sensitivity_analysis()

    output_path = BASE_DIR / "data" / "output" / "backtest_report.json"
    generate_report(metrics, sensitivity, bt.layers, bt.benchmarks, output_path)

    print("\n" + "=" * 70)
    print("回测结果 (模拟数据)")
    print("=" * 70)
    print(f"\n[组合指标]")
    print(f"  总收益:     {metrics['total_return']:.2%}")
    print(f"  年化收益:   {metrics['annual_return']:.2%}")
    print(f"  最大回撤:   {metrics['max_drawdown']:.2%}")
    print(f"  夏普比率:   {metrics['sharpe']:.4f}")
    print(f"  Calmar:    {metrics['calmar']:.4f}")

    print(f"\n[三层贡献度]")
    for k, v in metrics["layer_contributions"].items():
        print(f"  {k:<12}: {v:.2%}")

    print(f"\n[相关性矩阵]")
    print(pd.DataFrame(metrics["correlation_matrix"]).to_string())

    print(f"\n[基准对比]")
    for code, m in metrics["benchmark_comparison"].items():
        print(f"  {code}: 年化={m['annual_return']:.2%}, quality={m['data_quality']}")

    print(f"\n[权重敏感性分析]")
    print(f"  {'场景':<20} {'年化收益':<10} {'最大回撤':<10} {'现金权重':<10}")
    print("  " + "-" * 50)
    for k, v in sensitivity.items():
        print(f"  {k:<20} {v['annual_return']:<10.2%} {v['max_drawdown']:<10.2%} {v['cash_weight']:<10.2f}")

    print(f"\n[数据质量]")
    for name, layer in bt.layers.items():
        print(f"  {name}: {layer.data_quality} ({layer.source})")

    print(f"\n报告文件: {output_path}")
    print("=" * 70)


if __name__ == "__main__":
    run_backtest()
