# AI 炒股智能体 (ai-stock-agent)

三层增强组合的最小可运行闭环示例：小市值股票层 + 可转债双低层 + 期指基差层。
本项目 **不接入真实券商接口、不执行真实交易、不联网抓取实时行情**，
所有输入均为本地 `data/input` 下的 JSON 示例文件。

## 目录结构

```
D:\AI炒股\ai-stock-agent\
├── README.md
├── requirements.txt
├── config\rules.json
├── src\
│   ├── algorithm\{small_cap,convertible,futures_basis}.py
│   ├── risk\risk_gate.py
│   ├── agent\{prompt.md,knowledge_base.md,reviewer.py}
│   └── main.py
├── data\{input,output}\
└── logs\
```

## 运行

### 手动运行（每交易日触发一次）

```powershell
cd D:\AI炒股\ai-stock-agent
python src\main.py
```

### 自动运行（scheduler 后台常驻）

```powershell
cd D:\AI炒股\ai-stock-agent
python src\scheduler.py
```

scheduler 每 60 秒检查一次，仅在交易日 9:15-15:05 触发完整流程。非交易日（周末+2026年法定节假日列表）自动跳过。运行历史追加到 `logs/run_history.jsonl`（JSON Lines，只追加不覆盖）。

### 周报生成

```powershell
python scripts\weekly_summary.py
```

输出 `data/output/weekly_summary.json`，统计 veto 天数、picks 变化次数、数据源健康度。

### 输出产物

- `data/output/small_cap_result.json`
- `data/output/convertible_result.json`
- `data/output/futures_basis_result.json`
- `data/output/review_result.json`
- `data/output/rebalance_plan.json` 或 `logs/veto_log.json`
- `data/output/RISK_NOTICE.md`（风险提示，每次覆写）
- `data/output/weekly_summary.json`（周报，每次覆写）
- `logs/run_history.jsonl`（运行历史，只追加）

## 5日运行计划

周报需至少 **5 个交易日**的运行记录才能脱离"样本不足"状态。

### 每日操作（每个交易日执行一次）

1. 交易日 9:15 前（或收盘后任一时刻）运行：
   ```powershell
   cd D:\AI炒股\ai-stock-agent
   python src\main.py
   ```
2. 确认 `logs/run_history.jsonl` 新增一行（含 run_time/veto/picks/data_sources 等字段）

### 连续 5 个交易日后

运行周报：
```powershell
python scripts\weekly_summary.py
```

### 周报验收标准

| 指标 | 预期值 |
|---|---|
| total_records | >= 5 |
| sample_note | **消失**（不再标注样本不足） |
| days_until_valid | **消失**（不再计算） |
| 小市值 health | YELLOW（已知持续 fallback，等 wmshare 凭证） |
| 转债 health | GREEN（realtime_akshare 稳定） |
| 期指 health | GREEN（realtime_sina 稳定） |

### 异常情况

- 若某日取数失败（`fetch_failed=true`），记录在案但不影响后续运行，周报会统计回退天数
- 若 veto=true，仍写 run_history，veto_reasons 记录原因

### scheduler 常驻说明

若使用 `python src\scheduler.py` 常驻，**需保持终端运行**。关闭终端则 scheduler 停止。每 60 秒自动检查一次，仅在交易日 9:15-15:05 触发完整流程。

## 前端面板

单页状态面板，零构建依赖，原生 HTML/CSS/JS，离线可用。

**启动方式**：
```powershell
cd D:\AI炒股\ai-stock-agent
python frontend\serve.py
```

访问地址：http://localhost:8000/frontend/index.html

**功能**：
- 顶部状态栏：运行时间 + veto 状态徽章 + 数据源健康度徽章
- 全局风险提示横幅（可折叠）
- 三层配置卡片：权重进度条 + picks 列表 + 点击展开 evaluation 详情
- 权重总览堆叠条：小市值/转债/期指/现金
- 风险提示区：三层 risk_flags 汇总
- 运行历史：最近 10 条 run_history.jsonl 记录
- 周报摘要：总记录数 / 还需交易日 / veto 天数 / 数据源健康度

**说明**：前端只读，不修改任何数据。所有 JSON 通过 fetch 读取 data/output/ 下的文件。

## 智能体审计

`scripts/agent_audit.py` 用于抽样校验 `review_result.json` 与 `algo_summary.json` 的一致性：

- 读取 `data/output/review_result.json` 的 `layer_checks` 与 `data/output/algo_summary.json` 的算法输出
- 逐层比对：small_cap（review.passed vs count>0）、convertible（review.passed vs top_n>0）、futures_basis（review.passed vs 基差数据非空）
- 不一致时写入 `discrepancy` 字段
- 输出到 `logs/agent_audit.jsonl`，**只追加不覆盖**

```powershell
python scripts\agent_audit.py
```

**当前状态**：reviewer 走 `engine="local_rules"`（本地规则引擎），审计脚本按此口径标注。

**后续计划**：等智能体 API 可用后，每周运行一次 agent_audit.py 做抽样人工校验，核对智能体复核结论与算法输出是否一致。

## 日志一致性约定

`logs/` 目录维护本轮唯一的裁决产物，避免同一目录下新旧结论并存造成审计矛盾：

- **veto=True**：写入（覆写）`logs/veto_log.json`，不生成 rebalance_plan。
- **veto=False**：生成 `data/output/rebalance_plan.json` 时，若存在旧的 `logs/veto_log.json`，先将其重命名为 `logs/veto_log_archive_<YYYYMMDD_HHMMSS>.json` 归档，再写新计划。
- 取数失败（实时快照为空）时写 `logs/fetch_fail.json`，跳过本轮复核。

## rebalance_plan 审计口径

`data/output/rebalance_plan.json` 在 veto=False 时生成，字段约定：

- 顶层 `cash = round(1 - sum(三层 target_weight), 4)`，**三层 target_weight 之和 + cash 必须等于 1**（main.py 内有 assert 自检）。
- 每个层对象内带 `layer` 字段，值透传自对应算法输出（`small_cap` / `convertible` / `futures_basis`），不硬编码。
- `picks`、`action`、`suggested_contract` 等字段保持原有语义不变。

## 硬门槛

- 小市值：净利润TTM≥1亿，PB≤3，剔除ST/停牌/上市不足1年，规模升序前5，层≤15%，单只≤8%
- 转债：价格<120，转股溢价率<20%，双低前10，层≤20%，单券≤层权重×30%（当前=6%）
- 期指基差：IC/IM 年化贴水 >8% 选远月，<4% 选近月，层≤30%
- 组合回撤 ≥15% 触发降仓至 50%；连续 3 次再平衡失败暂停调仓

## 配置权重

| 层 | 权重 | 说明 |
|---|---|---|
| 小市值 small_cap | **15%** | 2026-12-14 由 20% 下调：① 外部机构判断小盘相对大盘风格逆风（微盘股指数 2026 年 5-7 月回撤约 22%）；② 当前财务数据源为 fallback 模拟，数据可信度最低的一层暴露最小仓位，双重保守处理 |
| 转债 convertible | 20% | 不变 |
| 期指 futures_basis | 30% | 不变 |
| 现金 cash | **35%** | 1 - 三层权重之和（自动计算），小市值下调的 5% 转入现金 |

## 数据源与边界

各字段来源严格分层，**不混用**：

| 层 | 实时行情字段 | 模拟/示例字段 | 实盘替换路径 |
|---|---|---|---|
| 小市值 small_cap | 现价 last（来自腾讯源，asset_type=stock） | 净利润TTM、PB、上市年限、总市值（来自 `config/fundamentals.json` 模拟财务数据） | 财务数据需接 wmshare 选股接口或财报数据源替换 fundamentals.json |
| 转债 convertible | 转债现价 last（来自腾讯源，asset_type=convertible） | 转股溢价率（来自 `data/input/sample_convertibles.json`，输出标 `premium_source="sample"`） | 溢价率需接转债行情接口实时计算 |
| 期指基差 futures_basis | IC/IM 年化基差率实时计算（`src/algorithm/futures_fetch.py`：腾讯→新浪→akshare 三级降级） | 实时源全部失败时回退 `data/input/sample_basis.json` | 基差率实时接入已完成；期货主源腾讯端点不被识别时自动切新浪 |

**basis_source 取值口径**（`futures_basis` 层输出，写入 `data/output/futures_basis_result.json`）：

| basis_source | 含义 |
|---|---|
| `realtime_tencent` | 实时源命中：腾讯主源 `nf_IC/IM<合约月>` |
| `realtime_sina` | 实时源命中：新浪备用源 `hq.sinajs.cn/list=nf_IC/IM<合约月>` |
| `realtime_akshare` | 实时源命中：akshare 期货实时接口 |
| `fallback_sample` | 实时源全部失败，回退 `data/input/sample_basis.json` |

> 说明：`futures_fetch.source` 仅标注期货行情命中的具体来源（`tencent`/`sina`/`akshare`），`none` 表示全部失败返回 None；`basis_source` 在此基础上加 `realtime_` 前缀，并区分 sample 回退口径，两者语义已统一、不再混用。

## 回测结果

> **⚠️ 重要声明**：当前回测中三层组合数据均为模拟生成，组合指标（年化/回撤/夏普）**不具决策参考价值**。仅沪深300/中证500基准为真实历史数据。实盘前必须完成三层真实历史数据接入。

回测框架位于 `src/backtest/backtest.py`，输出 `data/output/backtest_report.json`。

**当前数据质量说明**：
- 小市值层：`simulated`（模拟随机游走，待 wmshare 凭证接入）
- 转债层：`real_rotation`（双低轮动真实历史回测，全量候选池动态计算）
- 期指层：`simulated`（基于中证500真实年化收益~8% + 基差假设~5% = 模拟年化13%，波动18%。主力合约换月点无法准确还原）
- 基准沪深300/中证500为 `real`（腾讯历史K线接口真实数据，2024-04 ~ 2026-12）

**转债层双低轮动回测（v2）**：

回测口径：每月末按双低值（收盘价+转股溢价率）排序，取前5只等权持有，动态全市场候选池（当前在市905只，均值118只通过 price<135 + premium<35% + 剩余期限>1年 过滤）。回测区间 2024-04 ~ 2026-12（33个月），年均换手75.3只。

**三档成本敏感性分析**（单边成本 = 佣金 + 滑点）：

| 单边成本 | 年化收益 | 最大回撤 | 夏普 | Calmar |
|---|---|---|---|---|
| 0.05% | +5.80% | -16.92% | 0.33 | 0.34 |
| **0.10%** | **+1.90%** | **-19.31%** | **0.19** | **0.10** |
| 0.15% | -1.88% | -25.35% | 0.04 | -0.07 |

> **primary_cost_assumption = 0.10%**（佣金万2.5 + 滑点万7.5，中等流动性转债）。该档位最接近双低池实际持仓特征（中低评级中小盘转债，非大盘高流动性转债）。若实际佣金低于万2，结果介于 0.05% 和 0.10% 之间；若买入评级低于AA的小盘转债，实际成本可能接近 0.15%，年化转负。

**分年度表现**（0.10%成本档）：

| 年份 | 收益 | 回撤 |
|---|---|---|
| 2024(4-12月) | +27.94% | -17.69% |
| 2025 | -4.78% | -5.56% |
| 2026(至12月) | -13.56% | -17.49% |

**转债层结论**：
- 2024年+27.94%与万得双低指数2024年+15.53%方向一致，策略在牛市有效
- 2025-2026连续亏损，当前市场环境下双低策略处于负贡献周期
- 成本敏感度极高：0.05%成本年化+5.8%，0.15%成本年化-1.88%；primary_cost_assumption=0.10%对应年化+1.90%
- 转债层权重维持0.20，基于2024年牛市表现和长期策略有效性，不是基于当前市场环境
- survival_bias='likely'（无法量化，无退市列表接口）；candidate_pool='dynamic_full_market'（905只在市转债，均值118只通过过滤）

**增强双低对比**（在基础过滤上叠加：评级≥AA-、规模>2亿、强赎风险过滤、正股ST剔除）：

| 指标 | 传统双低 | 增强双低 |
|---|---|---|
| 年化收益（0.10%成本） | +6.23% | +6.62% |
| 最大回撤 | -19.86% | **-16.31%** |
| 夏普 | 0.39 | **0.60** |
| Calmar | 0.31 | 0.41 |
| 候选池月均 | 119.7只 | 82.9只 |

**分年度对比**（0.10%成本档）：

| 年份 | 传统收益/回撤 | 增强收益/回撤 |
|---|---|---|
| 2024 | +36.70% / -18.14% | +4.22% / -16.31% |
| 2025 | +5.36% / -7.85% | +0.76% / -7.45% |
| **2026** | **-16.04% / -18.81%** | **+12.99% / -8.54%** |

> ⚠️ **前视偏差警告**：评级/规模为当前快照，存在前视偏差（2024年时部分转债评级可能更高、后被下调），2026年+12.99%可能被高估。被评级剔除的150只中仅5只为2024年上市，定量影响有限，但方向为正（高估增强表现）。
>
> **Tradeoff 定位**：2024年传统+36.70% vs 增强+4.22%，增强过滤用牛市收益换熊市回撤保护。增强双低是**"更稳的双低"**，不是"更赚钱的双低"。即使考虑前视偏差，2026年传统vs增强约29pp的差异方向性明显，过滤在熊市重灾区提供了真实保护。

**基准对比**（年化收益）：

| 基准 | 年化收益 | 数据质量 |
|---|---|---|
| 沪深300 (sh000300) | 4.23% | real |
| 中证500 (sh000905) | 8.03% | real |

> 三层组合替换为真实历史数据后，基准对比才有实际意义。

**边界**：
- 智能体（reviewer.py）只读取 `data/output` 下的结构化 JSON，不接触原始行情文本。
- 算法层（small_cap/convertible/futures_basis）独立可运行，不依赖 reviewer。
- 风控层（risk_gate.py）为最终裁决，veto=true 时只写 `logs/veto_log.json`，不生成 rebalance_plan；veto=false 时生成 rebalance_plan 前会将旧 veto 日志归档为 `veto_log_archive_<时间戳>.json`。
- 不接真实券商、不自动下单、不使用未来函数。

## FAQ

**Q：为什么小市值层 picks 都是大盘蓝筹（万科A/浦发/平安）？**
A：当前 `config/watchlist.json` 的 `small_cap_universe` 为**示例标的**（大盘蓝筹），用于演示流程跑通，非真实小市值策略标的。fundamentals.json 中财务数据为模拟值。更换标的池前，小市值层结果**仅供流程演示**，不具策略参考价值。

**Q：RISK_NOTICE.md 提示"全部标的市值超100亿"怎么办？**
A：这是预期行为。当前示例标的均为千亿市值大盘股，与小市值策略定位不符。需将 `small_cap_universe` 更换为真实小市值标的（市值<100亿）后重新评估。

**Q：小市值层 weight 为什么是 15% 而非 20%？**
A：2026-12-14 下调，原因为：① 外部机构判断小盘相对大盘风格逆风（微盘股指数 2026 年 5-7 月回撤约 22%）；② 当前财务数据源为 fallback 模拟，数据可信度最低的一层暴露最小仓位。
