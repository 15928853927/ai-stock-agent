# AI 炒股智能体 (ai-stock-agent)

三层增强组合（小市值股票 + 可转债双低 + 期指基差）的选股与投研系统：
实时行情/财务数据通过公开网络接口与本地通达信数据获取，所有数据带 `source` 标注；
含 P0 输出可信度分级、P1 as-of 投研数据底座、P2 因子库、P3 生产加固、P4 因子接入选股与滚动样本外验证、P5 运维自动化（数据增量/备份/日历/告警）、P6 完整真实历史回测与影子组合台账、P7 自我进化基础设施（前瞻账本/因子晋升闸门）、P8 因子模型离线优化（仅用本地历史数据）。
本项目**不接入券商接口、不执行真实交易**，输出仅用于研究参考，不构成投资建议。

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

**健康度口径（D10 修复）**：以最近一条有效交易日记录的数据源为准——
GREEN = 最近记录非回退；若最近记录回退：最近 5 个交易日全部回退且属于已知持续层 → YELLOW，
否则 RED。历史回退天数保留在 `data_source_fallback_days` / `total_fallback_days` 做透明展示，
不再把已切真实源的层永久钉在 RED/YELLOW。周报生成后会自动跑一致性自检（`logs/consistency_check.log`）。

### 输出产物

- `data/output/small_cap_result.json`
- `data/output/convertible_result.json`
- `data/output/futures_basis_result.json`
- `data/output/review_result.json`
- `data/output/rebalance_plan.json` 或 `logs/veto_log.json`
- `data/output/RISK_NOTICE.md`（风险提示，每次覆写）
- `data/output/USER_NOTICE.md`（用户提示，每次覆写）
- `data/output/weekly_summary.json`（周报，每次覆写）
- `logs/run_history.jsonl`（运行历史，只追加）
- `logs/consistency_check.log`（一致性自检，JSON Lines 只追加）

### 输出可信度约束（P0）

- **免责声明**：`src/notice_policy.py` 为唯一来源，`RISK_NOTICE.md` / `USER_NOTICE.md` / 前端页面 / `rebalance_plan.json.conclusion` 全部带出。
- **结论分级**（`rebalance_plan.json.conclusion.level`，同时写入两份 Notice）：
  - `actionable`：数据真实、该层回测验证通过、组合回测 `conclusion_validity=full`、前瞻记录 ≥60 交易日、无严重风险标记；
  - `eligible`：数据真实且满足硬门槛，但回测验证/前瞻记录尚不充分（当前状态）；
  - `research_watch`：数据源回退、模拟数据、定位不符或存在严重风险标记，不构成参考；
  - `no_conclusion`：没有标的通过硬门槛。
- **每条研究提示必带**：`data_as_of`（数据截至）、`data_sources`（来源）、`data_gaps`（数据缺口）、`invalidation`（失效条件）、`confidence`（置信度）、`grade` + `grade_reasons`。
- **一致性自检**（`src/consistency.py`）：检查数据源与 `input_source` 是否矛盾、候选池计数、过滤汇总、排除板块未泄漏、权重合计=1、评估字段完整、Notice 含免责声明、周报健康度与最新记录一致；只告警不改产物，写 `logs/consistency_check.log`。
- **动态文案**：`USER_NOTICE.md` 的 TODO、回测有效性、增强过滤触发数、期指分位均由当前产物生成，不再写死历史示例（如旧示例标的/美锦转债）。

### 投研数据底座（P1）

P1 为回测/研究提供**无前视偏差**的投研基础数据，独立于交易信号逻辑，不改变 `small_cap` / `convertible` / `futures_basis` 的筛选规则与 `risk_gate` 裁决。

**1. 季度财务 + 行业分类（研报库 `data/research/research.db`）**

```powershell
python scripts\fetch_financials.py                 # 默认抓取 2020-03-31 至今全部已结束季报（断点续跑）
python scripts\fetch_financials.py --quarters 2025-09-30 --force
python scripts\fetch_financials.py --dry-run
```

- 数据源：东财业绩报表接口 `RPT_LICO_FN_CPD`（`source=eastmoney.RPT_LICO_FN_CPD`），每季度全市场一次。
- **公告日期取 `NOTICE_DATE`**（akshare `stock_yjbb_em` 把 `UPDATE_DATE` 误标为「最新公告日期」，会把公告日系统性后移；仅在主源失败时降级 akshare 并在 `fetch_log.message` 标注）。
- 表 `financials`：`code, report_date, announce_date, name, eps, revenue, revenue_yoy, net_profit_cum(累计), net_profit_yoy, bps, roe, ocfps, gross_margin, industry, source, fetched_at`，主键 `(code, report_date)`；`fetch_log` 记录每期抓取审计。
- 行业分类取每只证券最近一期非空 `industry`（`research_db.latest_industry_map`，支持 as-of）。
- 已落库实测：27 个报告期（2020-03-31 ~ 2026-09-30），223,686 行，覆盖 11,600 个代码（含北交所/新三板），`announce_date < report_date` 为 0 条。

**2. as-of 时点访问层（`src/data/asof.py`）**

```python
from src.data import asof
asof.get_fundamentals_asof(conn, "sz000002", "2024-06-28", price=7.0)  # 最新已公告报告 + TTM 净利润 + PB
asof.get_fundamentals_batch_asof(["sz000002"], "2024-06-28", prices={"sz000002": 7.0})
asof.asof_st(conn, "sz000002", "2024-06-28")          # True/False/None(未知)
asof.asof_daily("sz000002", "2024-06-28", limit=60)   # 不复权日线切片
asof.asof_adjusted("sz000002", "2024-06-28", adjust="qfq")  # 复权日线切片（来自 daily_adj）
asof.asof_tradable("sz000002", "2024-06-28")          # 停牌/涨跌停/可买可卖判定
```

- 防前视门槛：财务只取 `announce_date IS NOT NULL AND announce_date <= as_of`；行情只取 `trade_date <= as_of`。
- TTM 净利润：Q4 用全年累计；其余 = 本期累计 + 上年年报累计 − 上年同期累计；缺期返回 `None` 且 `ttm_status=incomplete`（不猜测）。
- ST 判定：优先 `name_history` 带区间记录；否则取 as-of 可得最近财报的股票简称是否含 `ST/*ST`；都没有返回 `None`（未知）。

**3. 交易规则与成本（`src/data/market_rules.py`、`src/backtest/costs.py`、`config/trading_cost.json`）**

- 涨跌幅限制：主板 10%（ST/*ST 5%）、创业板/科创板 20%、北交所 30%；涨跌停价按昨收四舍五入到 0.01 元；停牌 = 当日无记录或成交量 0。
- 已知边界：新股首日无涨跌幅、科创板/创业板 ST 仍 20%、退市整理期等特殊规则未覆盖；ST 历史仅覆盖研报期与可选 `name_history`。
- 交易成本：佣金（默认万 2.5、最低 5 元，双边）+ 过户费 0.001%（双边）+ 印花税（卖出单边，2023-08-28 起 0.05%，之前 0.1%，按成交日切换档位）+ 滑点 5bp；`max_affordable` 按 100 股整手含费计算可买股数。

**4. 复权行情回填（`daily_adj` 表，D07）**

```powershell
python scripts\tdx_backfill.py --codes sz000002,sh600519 --start 2021-01-01
python scripts\tdx_backfill.py --board sh_main --start 2021-01-01 --limit 50
python scripts\tdx_backfill.py --board sz_main --start 2021-01-01 --dry-run
```

- 多源降级：腾讯前复权（主）→ 新浪因子 + 本地通达信原始价（长历史兜底）→ 东财（末位）；每行带 `source`、`adjust`、`fetched_at`。
- 断点续跑：7 天内已写入的证券自动跳过；`--start` 会跳过 `last_date < start` 的已停止交易证券；每次输出 `data/tdx/backfill_report.json`（缺口清单/失败明细/耗时）。
- 全量约 5,000+ 只 A 股，单只约 1 秒（腾讯 2 窗口），建议按板块分批后台运行，中断后重跑同命令自动续跑：
  `for b in sh_main sz_main chinext star bse; do python scripts\tdx_backfill.py --board $b --start 2021-01-01; done`

### 因子库与评估（P2）

P2 在 P1 数据底座上构建可回测的横截面因子库，严格 as-of、无前视，独立于实时选股链路（不改变现有筛选规则与风控裁决）。

```powershell
python scripts\factor_eval.py --list-factors
python scripts\factor_eval.py --start 2022-01-01 --horizon 20 --rebalance 20 --quantiles 5
python scripts\factor_eval.py --factors bp,roe,vol_60 --start 2023-01-01
```

- 因子定义（`src/factor/library.py` 的 `FACTOR_META`）：
  - 价格/量价 7 个：`ret_5`、`mom_20`、`mom_60`、`mom_120`、`vol_60`、`volume_ratio`、`amihud_60`（来自 `daily_adj` 前复权行情，窗口为交易日）。
  - 基本面 7 个：`bp`、`ep_ttm`、`roe`、`revenue_yoy`、`net_profit_yoy`、`gross_margin`、`ocf_quality`（仅使用 `announce_date <= 调仓日` 的最新已公告报告；TTM 由累计值推导，缺期保留 NaN 不补造）。
- 评估口径（`src/factor/evaluate.py`）：每 `rebalance`（默认 20）交易日调仓，前瞻 `horizon`（默认 20）交易日收益；输出横截面 Spearman Rank IC（均值/IR/t/正率）、5 分位等权组合收益、单调性、多空毛收益与扣换手成本后的净收益（成本按调仓日适用印花税档位，复用 `src/backtest/costs.py`）。
- 股票池：剔除停牌（成交量 0）、当日涨停（按板块/ST 限制近似判定）、已知 ST/*ST（as-of 财报简称）及北交所；每期有效股票数 < `--min-stocks` 则跳过。
- 输出：`data/research/factor_eval.json`、`data/research/factor_eval.md`，日志 `logs/factor_eval.log`。
- 2026-12-28 真实数据实测（2022-01-04 ~ 2026-11-19，60 期，平均每期约 4,960 只）：`bp` IC +0.0806（t=3.66）、`vol_60` IC −0.0950（t=−3.32）、`amihud_60` IC +0.0681（t=3.53）与先验方向一致；`mom_20/60/120` IC 为负（该样本期呈反转特征）与动量先验相反；`roe`、`revenue_yoy`、`net_profit_yoy` 的 IC 接近 0。仅历史统计，不构成投资建议。
- 已知缺口：缺少股本/自由流通市值历史数据，未构建规模与换手率因子；ST 历史仅覆盖财报披露期（季度级）；涨停为近似判定；股票池仅含 2021 年后本地有行情的证券，存在幸存者偏差。

### 生产加固与部署（P3）

**1. 数据安全**
- `src.data.tdx_etl` 改为"临时库 `.building` 构建 + 单事务原子替换基础表"：重建 `daily/symbols/trading_calendar` 时**保留 `daily_adj` 等扩展表**，失败自动回滚，不会清空复权回填数据（[tdx_etl.py](src/data/tdx_etl.py)）。
- 首次部署/换机数据初始化顺序：
  ```powershell
  python -m src.data.tdx_etl --vipdoc C:/new_tdx64/vipdoc
  python scripts\tdx_backfill.py --board sh_main --start 2021-01-01   # 五个板块依次执行
  python scripts\fetch_financials.py
  python scripts\factor_eval.py
  ```
- 需预留至少 35GB 磁盘（`data/tdx/tdx.db` 约 10GB + 行情库 2 份备份约 20GB）；`scripts/backup_data.py` 已提供在线备份、完整性与恢复演练，详见下文 P5。

**2. 前端服务安全默认**
- 默认仅监听 `127.0.0.1:8000`，可用 `AI_STOCK_HOST` / `AI_STOCK_PORT` 覆盖（不建议对外网暴露）。
- 静态文件仅服务 `frontend/` 目录；`data/output/` 仅开放白名单文件（`rebalance_plan.json`、`weekly_summary.json`、`RISK_NOTICE.md`、`USER_NOTICE.md`）；`config/`、`logs/`、`data/tdx`、`data/research` 一律 404。
- 移除通配 CORS，仅同源回显；为响应增加 `X-Content-Type-Options`、`X-Frame-Options`、`Referrer-Policy`、`CSP`、`Cache-Control: no-store`。
- 桌面快捷方式改为 `POST /api/desktop_shortcut`（JSON 请求体 + `X-Requested-With: ai-stock-panel` + 同源校验 + 本机 URL 校验），避免 GET/CSRF 触发本地写文件。
- API 参数统一校验（`code/type/period/adjust/overlay/days`），异常返回 JSON 400/500，不再出现空响应；服务并发上限 64 线程，超限返回 503。

**3. 交易日历与监控可观测性**
- 休市日外置到 `config/market_holidays.json`（已配置 2026、2027 年），`src/scheduler.py` 按 mtime 热加载；`scripts/update_holidays.py` 从 akshare 交易日历自动生成当前年+下一年（已接入 `daily_run`），数据源未完整覆盖的年份自动跳过并保留已有配置；未配置年份会按工作日回退并在日志与 `/api/health` 告警（`holiday_year_unconfigured`）。
- 健康检查：`GET /api/health`，返回数据源（`daily_adj`/研报库最新日期）、产物新鲜度、磁盘剩余、交易日历配置与 `status/warnings`；异常时 HTTP 503。
  ```powershell
  curl http://127.0.0.1:8000/api/health
  ```
- 日志轮转：`src/observability.py` 提供 5MB × 3 份自动轮转，已接入 `scheduler`、`daily_run`、`tdx_backfill`、`fetch_financials`、`factor_eval`。
- `scripts/daily_run.py` 子进程均带超时保护（`AI_STOCK_MAIN_TIMEOUT=900`、`AI_STOCK_ETL_TIMEOUT=3600`、`AI_STOCK_ADJ_TIMEOUT=3600`、`AI_STOCK_FIN_TIMEOUT=900`、`AI_STOCK_HOLIDAY_TIMEOUT=120`、`AI_STOCK_WEEKLY_TIMEOUT=300`、`AI_STOCK_BACKUP_TIMEOUT=1800`），任一步失败或超时返回非 0 退出码，并写入 `logs/alerts.log`（见 P5 告警）。

**4. 依赖与上线检查清单**
- 依赖见 `requirements.txt`（Python 3.12，已固定实测版本）：`numpy/pandas/requests/akshare/wmshare`；`ashareapi/schedule` 为可选备源。
- 上线前检查：`python -m unittest discover -s tests` 全绿；`GET /api/health` 无警告；`config/market_holidays.json` 覆盖当前与下一年份；`scripts/backup_data.py --verify-only` 通过；磁盘剩余 > 2GB（建议 > 35GB）；前端仅本机访问。
- 常驻运行建议：Windows 计划任务分别调用 `scripts/daily_run.py`（收盘后）与 `src/scheduler.py`（盘中）；前端用 `scripts/frontend_server.py` 静默启动（日志 `logs/frontend_server.log`）。

### 因子接入选股与样本外验证（P4）

- **选股接入**（`src/factor/live.py` + `src/algorithm/small_cap.py`）：在 `small_cap` 硬性筛选通过后的候选中，取最小市值 `top_n × pool_multiplier`（默认 `top_n=10`、候选池 50 只）构成候选池，用 as-of 因子复合分与市值分按 `size_anchor`（默认 0.5，即各占 50%）合成排序选 `top_n`。**硬性筛选条件与风控/复核裁决均未改动**；数据缺失或覆盖率 < `min_coverage_ratio` 时自动回退原小市值排序，并在结果 `factor_model.status` 标注。
- **因子口径**：`bp`、`ep_ttm`（价值/盈利）、`low_vol`（低波）、`reversal`（5日反转）、`volume_reversal`（量比反转）、`amihud`（非流动性），以及 P8 新增的 `roe`、`gross_margin`、`ocf_quality`（现金流质量，每股经营现金流/每股净资产）；全部只用 `as_of` 前已公告财报与截至 `as_of` 的复权行情，缺失不补造。结果 picks 含 `factor_score / selection_score / size_score / factor_components / factor_as_of`。
- **模型权重**：`scripts/factor_walkforward.py` 默认 `--weight-mode equal`（9 因子等权先验 1/N，无训练参数），也可用 `--weight-mode learned` 生成训练期 Rank IC 门控权重（保留为诊断/对照）。当前**生效**的 `config/factor_model.json` 已切换为 9 因子等权先验权重（9 项各 0.111111；2026-12-28 按用户明确指令正式部署，旧 6 因子模型与报告已备份至 `data/research/factor_model_history/factor_model_20261228_230657.json` 与 `factor_report_20261228_230657.json`）；`data/research/factor_model_candidate.json` 与 `data/research/factor_walkforward_candidate.json/.md` 保留为同内容候选快照，`data/research/factor_walkforward.json/.md`、`factor_walkforward_active.json` 已同步为生效报告。`config/rules.json` 的 `small_cap.factor_model.enabled` 可一键开关，显式 `weights` 可覆盖模型文件。
- **滚动样本外验证**：`python scripts/factor_walkforward.py`（24/6/6 窗口对齐评估，共 36 个样本外期 2023-12-26 ~ 2026-11-19；20 日调仓、持有 20 日、等权 10 只、市值锚定 0.5、扣双边成本；默认 `--weight-mode equal` 为等权先验无训练参数，`--weight-mode learned` 为训练 24 期冻结权重）。结果对比（`data/research/factor_walkforward.md` 为当前生效模型报告）：

  | 策略 | 累计收益(净) | 年化(净) | 最大回撤(净) | 夏普(净) | 相对基线胜率 | 超额累计 | 超额IR |
  |---|---|---|---|---|---|---|---|
  | 生效：9 因子等权先验（1/N）+ 锚定0.5（top10） | 194.31% | 45.91% | -24.39% | 1.328 | 72.22% | +41.27% | 1.579 |
  | 对照：9 因子 IC 学习权重（诊断） | 143.31% | 36.51% | -26.25% | 1.094 | 58.33% | +16.79% | 0.612 |
  | 历史对照：6 因子 IC 学习权重 + 锚定0.5（top10） | 135.21% | 34.90% | -25.45% | 1.068 | 61.11% | +12.90% | 0.459 |
  | 基准：最小市值 top10 | 108.33% | 29.29% | -28.33% | 0.954 | — | — | — |

  **生效模型压力与稳健性（同报告）**
  - 成本 ×2 / ×3：生效模型累计 185.48% / 176.91%，超额 40.56% / 39.84%，最大回撤 -24.73% / -25.07%，成本压力下优势保持。
  - Bootstrap（2000 次）：生效模型超额累计 5%/50%/95% 分位 = +18.63% / +39.72% / +74.59%，`P(超额>0)=100%`（同一 OOS 区间选择后的乐观上界，见下方局限）。
  - 市场状态：基准上涨期 19 期超额 +12.53%（胜率 68.42%），下跌/持平期 17 期超额 +25.54%（胜率 76.47%）；分年度 2023 +0.32%、2024 +13.77%、2025 +8.96%、2026 +13.58%，全部年度正超额。
  - 持仓数量敏感性：`top_n=5` 累计 163.93%、超额 +30.38%；`top_n=10` 累计 194.31%、超额 +41.27%。
  - 市值锚定敏感性：`0.25` 超额 +32.40%、`0.5` 超额 +41.27%、`0.75` 超额 +5.14%、纯因子排序 `0` 超额 +2.17%；锚定 0.5 仍为折中最优。
  - **离线优化实验**（`scripts/factor_optimize.py`，仅读本地 `tdx.db` / `research.db`，输出 `data/research/factor_optimization.json/.md`）：共 17 组对照——加入 `roe/gross_margin/ocf_quality` 的 learned 版本 OOS 143.31%（超额 16.79%），但等权 1/N 版本进一步降到 194.31%；训练域改为候选池（123.21%）、ICIR 加权（128.68%）、t 值门控（114.91%）、胜率门控（118.37%）、近期衰减（104.11%）、单因子上限 0.35（130.37%）、加入动量/长周期反转（118~140%）等均未优于等权 9 因子，未采纳。

  > 重要局限：历史股本缺失使市值采用财报净利润/EPS 代理；收盘价近似成交；9 因子集合、等权 1/N 权重口径、锚定比例 0.5 与 top_n=10 均是在同一 36 期历史 OOS 上比较后选定，17 组实验存在多重检验与选择偏差，Bootstrap 区间偏乐观；9 因子等权模型已按用户明确指令正式部署为生效模型（同窗口晋升属人工授权，绕过“连续两个独立窗口”的自动闸门要求并已在注册表 history 留痕），后续仍应通过纸面跟踪与新数据窗口持续验证；历史表现不代表未来。

### 运维自动化与备份（P5）

`scripts/daily_run.py` 每个交易日收盘后按顺序执行：`main.py` → `tdx_etl --if-newer` → 复权行情增量 → 研报最近两季强制刷新 → 交易日历更新 → 周报 → 备份；任一步失败/超时返回非 0 并触发告警。

- **复权行情增量**（`scripts/tdx_adj_incremental.py`）：仅当 `daily` 最新日期 > `daily_adj` 时处理；抓取腾讯最近 40 根复权价，与库内最近 20 行做重叠标定，比例稳定（≤0.2% 波动）仅追加新交易日并回填 `daily.amount`；出现除权除息跳变则回源全历史重取；只写 `daily_adj`，不改选股过滤规则。
- **研报增量**：`fetch_financials.py --quarters <最近两季> --force` 每日刷新最近两个已结束季末，捕获补披露/更正；其余季度仍按 `fetch_log` 幂等跳过。
- **交易日历**：`scripts/update_holidays.py` 从 akshare `calendar_trade_date_hist_sina` 自动生成当前年与下一年工作日休市日（当前已写入 2026、2027），文件记录 `source/generated_at`。
- **备份与恢复演练**（`scripts/backup_data.py`）：使用 SQLite 在线备份 API；研报库每日备份保留 14 份（约 63MB，<1s），行情库每 7 天备份保留 2 份（约 10GB，首次约 5 分钟，之后一周复用）；备份写入 `.tmp` 后原子替换并做 `PRAGMA quick_check` 与核心表校验。手动校验最新备份：`python scripts/backup_data.py --verify-only`。
- **告警**：`src/observability.py::send_alert` 总是写 `logs/alerts.log`；设置环境变量 `AI_STOCK_ALERT_WEBHOOK`（可选 `AI_STOCK_ALERT_FORMAT=wecom|feishu|json`，默认企业微信文本消息）后，日终任务失败或超时会自动推送；未配置时仅本地告警日志，不阻塞主流程。
- **端到端实测**：`daily_run.py` 全流程通过——最近两季研报刷新入库 17,270 条、2026/2027 休市日更新、周报 GREEN、研报备份 62.5MB 与行情备份 10,095.2MB 完整性校验 `ok`。

### 单元测试

```powershell
python -m unittest discover -s tests -v
```

覆盖（当前 245 个用例）：
- P0（`tests/test_p0_credibility.py`）：分级规则与准入门槛、免责声明、evaluation 必填字段、Notice 渲染（无过时硬编码）、周报健康度口径、一致性检查（权重/数据源/免责声明）。
- P1（`tests/test_p1_data_foundation.py`）：代码归一化、财务入库与行业映射、东财 `NOTICE_DATE` 映射、as-of 防前视/TTM/PB/ST、涨跌停与停牌判定、交易成本与整手买入、复权回填（旧表补列/指数入库/缺口统计/dry-run）。
- P2（`tests/test_p2_factor_library.py`）：因子元数据、动量/波动率/量比/Amihud 计算、as-of 公告门槛与 TTM 推导、ST 标记、股票池过滤（停牌/涨停/ST/板块）、前瞻收益无前视、Rank IC/分层/单调性/换手成本扣减与调仓日选择。
- P3（`tests/test_p3_production_hardening.py`）：`tdx_etl` 重建保留 `daily_adj` 与失败回滚、交易日历配置化与未知年份告警、日终子进程超时/失败退出码、日志轮转、健康快照、前端服务路径隔离/输出白名单/参数校验/CSRF 防护/并发冒烟。
- P4（`tests/test_p4_factor_integration.py`）：TTM 净利润/每股收益推导与缺期不补造、因子方向化百分位与覆盖率、临时库端到端 as-of 因子取数、选股接入的市值锚定/权重优先级/回退路径、walk-forward 窗口切分、IC 门控权重与等权兜底、组合收益与回撤统计。
- P5（`tests/test_p5_ops_automation.py`）：休市日推导与配置合并（不完整年份跳过）、备份/完整性校验/轮转/恢复演练、复权增量追加与除权全量重取、季末报告期计算、告警日志、`top_n=10` 配置一致性。
- P6（`tests/test_p6_full_backtest.py`）：回测权重读自 `rules.json` 且合计=1、`conclusion_validity` 判定（full/partial/invalid）、报告字段与免责声明、期指合约选择规则/到期日/历史基差分位、转债增强过滤与双低排序、小市值层日频净值与 walk-forward 收益对齐、组合指标/敏感性、影子组合台账（净值/回撤/连续失败/人工仓位覆盖）、期指 evaluation 真实历史分位与动态 `data_gaps`。
- P7（`tests/test_p7_evolution.py`，8 个用例）：前瞻账本快照构建、同日去重/拒绝回填/拒绝非交易日、T+5/T+20 结算与超额/胜率/分级校准、摘要文本；因子晋升闸门（绝对+相对阈值、连续两个独立窗口才晋升、拒绝清零 pending、文件级备份替换、交易日期到期判断、注入候选的 refresh 端到端 pending→promote 流程）。
- P8（`tests/test_p8_factor_optimization.py`，7 个用例）：`live.FACTOR_SPECS` 9 因子扩展与 walk-forward 面板自动接线、含新因子的模型权重归一化、临时库 as-of 端到端取数包含 `roe`/`ocf_quality` 且公告日前不可见、晋升闸门同窗口高收益仍 pending 并刷新待定指标、离线实验辅助函数（单因子上限水填充、t 值门控/等权兜底、候选池掩码）。
- P9（`tests/test_p9_liquidity_filter.py`，5 个用例）：流动性约束配置（20 日/≥15 日/≥5000 万/≥1%）、`filter_candidates` 对低成交额/低换手/数据不足的过滤与原因标注、关闭开关保持原行为、`daily_adj` as-of 20 日均额取数、旧版缓存缺流动性字段时强制重建。
- P10（`tests/test_p10_strategy_platform.py`，16 个用例）：竞价/尾盘策略产物 schema 与原子写入、1 万元预算跨策略总仓上限与 100 股整数手、竞价/尾盘硬过滤与数据过期/覆盖不足阻断、采集器窗口守卫/缺失重试/退市代码剔除、runner 独立落盘与经验记录、独立前端静态页与 `/api/strategy/*` 只读路由安全。
- P11（`tests/test_p11_evolution.py`，3 个用例）：自动逻辑剖面晋升（linear_v1→trend_tilt_v2）与基线指标提升、实盘样本恶化自动回滚父版本、边界内参数 `min_score` 自动调优、自动结算 T+1 结果与响应延迟 ≤5 分钟、每日自我评价标准化 JSON/MD 与 24h 改进动作时限。
- P12（`tests/test_p12_swing.py`，8 个用例）：波段策略注册与配置、总仓 0.80 与时段子预算联动、多头排列/回撤/RSI 硬过滤、下行趋势/ST/非主板拒绝、历史不足与数据过期/覆盖不足阻断、runner 独立落盘与经验信号、进化 replay 兼容、前端波段页签存在性。
- P13（`tests/test_p13_market_regime.py`，6 个用例）：市场评价指标（breadth/涨跌停/平均涨跌幅/健康分）、弱市 risk_off 与强市 risk_on 判定、`veto=False` 永不否决、降仓系数下仍保留候选且建议数量减少、预算降仓不产生碎单（允许低于最低下单金额但保留 1 手/整手并标注）、前端市场评价面板存在性。
- P14（`tests/test_p14_auto_match.py`，10 个用例）：账户级自动资金匹配——0/500/1000/3000/10000/20000/100000/1000000 多资金量级不超配且残差不足匹配校验、小账户边界、多账户等资金公平与按比例缩放/保留资金/禁用账户、非法与重复候选清洗、200 候选×10 账户性能(<1s)与确定性、跨策略总仓防超配与同策略幂等、stale 清除占用、账户资金变化自动检测重匹配、runner 信号生成即自动触发、前端与 `/api/accounts` 展示。
- P15（`tests/test_p15_auction_proxy.py`，6 个用例）：竞价候选池诊断——开盘高开特征 `open/pre_close-1` 还原、实时模式仍严格拒绝全日成交量冒充竞价量比、盘后离线代理使用真实开盘高开且跳过竞价量比并显式 `offline_proxy` 标记、代理不放宽竞价涨幅/接近涨停硬过滤、代理计划自动匹配落盘、调度采集时点 09:25:05 晚于集合竞价结束（09:24:50 不再触发）。
- P16（`tests/test_p16_settlement_daily_adj.py`，2 个用例）：结算行情源回退——`daily` 未更新到最新交易日但 `daily_adj` 已有时用前复权收盘自动结算 T+1；`status.observation_metrics` 给出当日选出交易的扣费后观察期望；仅 1 日/2 笔样本时 `evolve` 明确判定 `insufficient_samples`、只记录观察不改参数。
- P17（`tests/test_p17_paper_broker.py`，4 个用例）：纸面自动交易闭环——信号后下一交易日开盘成交（避前视）、佣金最低 5 元+过户费、T+1 当日不可卖、止损/止盈/最长持有退出、印花税、停牌无行情/资金不足委托处理、每日收盘盯市净值、重复运行幂等、`/api/paper` 输出。
- P18（`tests/test_p18_execution_skeleton.py`，5 个用例）：执行层/风控骨架——模拟适配器成交与费用、T+1 解禁后才能卖、非整手/价格档位/行情过期/价格偏离/非窗口/ST/禁买板块/涨停与超涨停价拒绝、现金/单票/总敞口/策略敞口限制、日亏损回撤熔断只禁买允许卖出、`client_order_id` 幂等、人工急停与恢复、挂单撤单、审计日志、模拟券商第二道 T+1 防线。
- P19（`tests/test_p19_sim_broker_enhanced.py`，6 个用例）：模拟适配器增强——挂单冻结/撤单释放资金并纳入风控可用资金、可成交/挂单部分成交与 `max_fill_qty` 分批撮合及剩余资金冻结、卖出已实现盈亏与持仓成本、日终净值快照、状态 JSON 原子持久化与重启恢复、断线拒单、模拟券商基础安全校验（整手/价格档位/无行情/停牌/涨停/超涨停价/资金不足）与委托成交过滤查询、盯市权益/日内盈亏/回撤/新交易日基准重置。
- P20（`tests/test_p20_daemon_async_scheduler.py`，6 个用例）：调度器非阻塞改造——慢策略任务只占用工作线程、主循环 tick 与心跳/自动匹配/纸面交易不被阻塞、同任务键单飞防重入、调度状态（`done_slots`/`eval_done`）持久化与重启恢复不重跑、旧版心跳迁移、失败错误记录与按 `max_attempts` 上限重试、收盘自评 15:00 后每天一次、超时仅告警不重复派发。
- P21（`tests/test_p21_boot_session.py`，7 个用例）：开机自动会话脚本——交易日/会话时间窗判定（非交易日/等待开始/运行/过点跳过边界）、日终任务完成标记识别（成功/部分失败/终止/非交易日跳过/仅开始未完成/昨日完成不误判）、daemon 剩余时长计算、单实例文件锁防重复启动、dry-run 报告（控制台登录用户保护不得自动关机、`auto_off=none` 不关机、周末与元旦休市不启动不关机）、调度器心跳新鲜度判定（防重复启动、休眠后旧心跳不算存活、心跳新鲜但 PID 已不存在时也不误判为存活）。
- P22（`tests/test_p22_regime_adaptive.py`，8 个用例）：多维市场阶段与策略自适应——四维评分(breadth/sentiment/momentum/volatility)与 phase(risk_on/neutral/risk_off/panic)分类、adaptation 各策略仓位/止损止盈缩放与策略偏好、非否决约束（panic 下候选保留、极小预算保留 1 手并标记 below_min_order_amount）、波段策略经历史回测否决降仓/紧止损后在全阶段保持系数 1.0 与原止损止盈、回测指标函数与变体规则不污染基线。配套脚本 `scripts/regime_adaptive_backtest.py` 与离线报告 `data/research/regime_adaptive_backtest_2026-12-28.md`（仅本地日线、250 只采样池，诚实标注样本偏差与成本简化；报告含 4 个被否决防守方案对比，并以“波段自适应=基线”作为证据优先的默认决策；竞价/尾盘仅保留未经验证的弱市/恐慌降仓与告警）。
- P23（`tests/test_p23_small_capital_concentration.py`，5 个用例）：小资金集中化新规——单策略每日仅保留最高分 1 只、最低单笔 3000 元（单票上限 40%、全局最多 2 仓）、低于下限不生成碎单、跨策略第 3 仓被全局并发上限拦截、纸面账本同步委托时过滤低于最低单笔的计划单、尾盘止损影子对照（收盘止损 -4% / 盘中止损 -6% / 收盘止损 -6%，不影响真实纸面账本）。
- P24（`tests/test_p24_pending_reservation.py`，5 个用例）：pending 委托资金/仓位预占与冲突修复——匹配前读取纸面账本，把既有持仓与更早信号日尚未执行的 pending 委托计入占用金额/并发仓位数，跨日 pending 叠加时不再生成超配新委托；同交易日 pending 委托不重复预占；最新策略产物因预占重匹配不再包含同日 pending 时纸面同步自动取消该委托并保留更早信号日待执行委托；纸面账本新增全局最大同时持仓数执行校验。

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
| 小市值 health | GREEN（已切 realtime_tencent；仅当最近记录回退时才按 YELLOW/RED） |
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
| 小市值 small_cap | **15%** | 2026-12-14 由 20% 下调：① 外部机构判断小盘相对大盘风格逆风（微盘股指数 2026 年 5-7 月回撤约 22%）；② 当时财务数据源为 fallback 模拟，暴露最小仓位。**2026-12-24 财务数据已切换真实源（`data_source=realtime_tencent`），理由②已消除**，权重是否恢复待标的池替换为真实小市值标的后重新评估 |
| 转债 convertible | 20% | 不变 |
| 期指 futures_basis | 30% | 不变 |
| 现金 cash | **35%** | 1 - 三层权重之和（自动计算），小市值下调的 5% 转入现金 |

## 数据源与边界

各字段来源严格分层，**不混用**：

| 层 | 实时行情字段 | 模拟/示例字段 | 实盘替换路径 |
|---|---|---|---|
| 小市值 small_cap | 现价 last（来自腾讯源，asset_type=stock） | 无（已切换真实源） | 财务字段已由 `src/algorithm/fundamentals_fetch.py` 提供：总市值/市净率/市盈率TTM 取自腾讯 `qt.gtimg.cn`（字段 39/45/46），上市年限取自本地通达信 `data/tdx/tdx.db`；仅当腾讯取数失败时回退 `config/fundamentals.json`（输出标注 `data_source=fallback`） |
| 转债 convertible | 实时转债现价 + 转股溢价率（`src/algorithm/convertible_fetch.py`：akshare 主源→腾讯 hybrid 备源→sample 回退），输出标注 `premium_source` | 仅实时源全部失败时回退 `data/input/sample_convertibles.json`（标 `sample`） | 已接入实时源；三级降级口径见 `convertible_fetch.py` |
| 期指基差 futures_basis | IC/IM 年化基差率实时计算（`src/algorithm/futures_fetch.py`：腾讯→新浪→akshare 三级降级） | 实时源全部失败时回退 `data/input/sample_basis.json` | 基差率实时接入已完成；期货主源腾讯端点不被识别时自动切新浪 |

**basis_source 取值口径**（`futures_basis` 层输出，写入 `data/output/futures_basis_result.json`）：

| basis_source | 含义 |
|---|---|
| `realtime_tencent` | 实时源命中：腾讯主源 `nf_IC/IM<合约月>` |
| `realtime_sina` | 实时源命中：新浪备用源 `hq.sinajs.cn/list=nf_IC/IM<合约月>` |
| `realtime_akshare` | 实时源命中：akshare 期货实时接口 |
| `fallback_sample` | 实时源全部失败，回退 `data/input/sample_basis.json` |

> 说明：`futures_fetch.source` 仅标注期货行情命中的具体来源（`tencent`/`sina`/`akshare`），`none` 表示全部失败返回 None；`basis_source` 在此基础上加 `realtime_` 前缀，并区分 sample 回退口径，两者语义已统一、不再混用。

## 完整真实历史回测（P6）

三层均已接入真实历史数据，`data/output/backtest_report.json` 的 `conclusion_validity=full`（三层 + 基准均为真实数据）。

**刷新顺序**：

```powershell
python -m src.backtest.futures_hist        # 首次/按需刷新 IC/IM 逐合约日线缓存 data/research/futures_hist.db
python scripts\factor_walkforward.py       # 刷新小市值层滚动样本外持仓(含 strategy_picks, 约2分钟)
python src\backtest\backtest.py            # 生成 data/output/backtest_report.json
```

**分层口径**：

| 层 | data_quality | 方法 | 数据源 | 已知局限 |
|---|---|---|---|---|
| 小市值 small_cap | `real` | P4 滚动样本外（训练24期冻结权重→测试6期，20交易日调仓，top_n=10，候选池=最小市值前50，市值锚定0.5，扣双边成本）；日频按持仓前复权收盘价盯市，期末精确对齐各期 `strategy_net` | `daily_adj` + `research.db` as-of 财务 + `factor_walkforward.json` | 市值由净利润/EPS 推导代理（缺历史股本）；ST 为季度快照；幸存者偏差；权重/锚定比例同一 OOS 区间选定（选择偏差） |
| 转债 convertible | `real_rotation` | 月度双低轮动，与实盘规则一致：价格<120、溢价率<20%、top_n=10、增强过滤（评级≥AA-、规模>2亿、强赎风险、正股ST）；日频盯市，成本按 `config/trading_cost.json` | `data/output/_cb_history_cache.pkl`（akshare 历史收盘价/溢价率，528 只在市券，2024-03-25~2026-12-14）+ 评级/规模当前快照 | 存活偏差 likely；评级/规模/正股简称为当前快照（前视偏差）；强赎按标准 130% 条款近似 |
| 期指 futures | `real` | IC/IM 各 50% 名义本金做多期货；每月末按近月年化贴水选合约（>8% 远月 / <4% 近月 / 中间近月主力）；到期自动移仓；每次换月/移仓计 2bp 成本 | `data/research/futures_hist.db`（akshare `futures_zh_daily_sina` 逐合约日线）+ 通达信 `sh000905/sh000852` | 收盘价换月近似；1 倍名义本金不计保证金利息；主力以近月近似 |
| 基准 | `real` | 本地通达信指数日线（避免外网接口 640 条截断） | `tdx.db daily` sh000300 / sh000905 | — |

**组合权重**：直接读取 `config/rules.json` 各层权重上限（0.15 / 0.20 / 0.30），`cash = 1 - 三层之和 = 0.35`，现金按年化 2% 计息；组合按三层共同交易日日频对齐。

**当前结果**（回测窗口 2024-03-25 ~ 2026-12-14，661 交易日）：

| 指标 | 数值 |
|---|---|
| 总收益 | +36.05% |
| 年化收益 | +12.45% |
| 年化波动 | 12.56% |
| 最大回撤 | -13.33% |
| 夏普 | 0.84 |
| Calmar | 0.93 |
| 基准沪深300 年化 / 回撤 | +4.69% / -22.95% |
| 基准中证500 年化 / 回撤 | +7.58% / -35.08% |

三层贡献度（权重×区间累计）：小市值 +22.39%、转债 +0.42%、期指 +14.69%、现金 +1.87%；相关性矩阵与权重 ±0.05 敏感性分析见 `backtest_report.json` 的 `metrics` / `sensitivity`。

> 旧脚本 `scripts/enhanced_rotation_backtest.py`（price<135 / premium<35% / top5 宽口径，含三档成本与增强对比）保留为独立研究参考（`data/output/enhanced_rotation_backtest.json`）；组合回测以与实盘一致的 `src/backtest/layers.py` 口径为准。
> 以上均为历史统计，不构成投资建议；`conclusion_validity=full` 只表示回测数据真实，结论分级仍需 60 个交易日前瞻记录才能从 `eligible` 升为 `actionable`。

**影子组合台账**（`src/portfolio_tracker.py`，`data/state/portfolio_state.json`）：
- 每次 `main.py` 运行按最新 picks 价格前向更新影子组合净值与真实最大回撤，供 `risk_gate` 回撤规则输入（不再写死示例值 `-0.05`）；
- 各层 `current_weight` 由台账提供（默认按目标权重再平衡，可在 state 的 `manual_current_weights` 人工覆盖实际仓位）；
- `rebalance_failures` 取 `run_history.jsonl` 末尾连续取数失败次数；
- 仅在首个交易日初始化并前向跟踪，不做历史回填；期指基差历史分位由 `src/backtest/futures_hist.py::current_percentile` 基于 2024-01 以来 723 个交易日近月贴水样本计算（剔除到期前 3 日年化噪声）。

**边界**：
- 智能体（reviewer.py）只读取 `data/output` 下的结构化 JSON，不接触原始行情文本。
- 算法层（small_cap/convertible/futures_basis）独立可运行，不依赖 reviewer。
- 风控层（risk_gate.py）为最终裁决，veto=true 时只写 `logs/veto_log.json`，不生成 rebalance_plan；veto=false 时生成 rebalance_plan 前会将旧 veto 日志归档为 `veto_log_archive_<时间戳>.json`。
- 不接真实券商、不自动下单、不使用未来函数。

## 自我进化基础设施（P7）

### 1. 前瞻预测账本（`src/forward_ledger.py`）

- **记录**：每次 `main.py` 真实运行在 shadow 台账更新后追加 `data/state/picks_ledger.jsonl` 一条决策快照（日期、picks、决策日参考价、分级、risk_flags、权重、数据源、模型生成时间、veto/分级）。同日去重、拒绝早于最新记录的日期（禁止回填）、非交易日默认拒绝。
- **结算**：按交易日历对已记录决策做 T+5 / T+20 结算：小市值用通达信原始收盘价，转债用 `akshare.bond_cb_value_analysis_em` 历史收盘价（本地缓存 `data/research/cb_price_cache.db`），期指以中证500/中证1000 现货等权收益为代理；计算分层等权收益、中位数、胜率、相对沪深300超额，以及按 grade 的分级校准样本（`calibration`）。
- **输出**：`data/output/forward_eval.json`，并在 `USER_NOTICE.md` 固定展示「前瞻预测账本」一节；样本 `< 20` 条标注 `sample_sufficient=false`，不具统计意义。
- **边界**：账本只记录真实运行日并事后结算真实行情，不用历史数据回填决策；与 P6 回测域隔离。

### 2. 因子权重定期刷新 + 晋升闸门（`scripts/factor_refresh.py`、`src/factor/promotion.py`）

- 日终任务新增第 7 步 `factor_refresh --if-due`：距上次检查满 20 个交易日才重跑 walkforward 候选（candidate 输出到 `data/research/factor_walkforward_candidate.json` / `factor_model_candidate.json`，不直接覆盖生效模型）。
- 闸门（纯逻辑 `check_gate`/`decide_promotion`）：OOS 累计净收益/超额不明显退化、超额必须 >0、最大回撤/夏普不明显恶化、单因子权重 ≤0.40、有效因子数 ≥2；**连续 2 个独立检验窗口（由 `oos_start`/`oos_end`/`n_periods` 判定，而非收益数值）通过后才晋升**；同一历史窗口上收益更高仍只记 `pending` 并刷新待定候选指标，避免把同一 OOS 区间重复计为两个独立窗口。
- P8 晋升记录：9 因子等权先验候选已通过闸门（OOS 累计 194.31%、超额 41.27%、最大回撤 -24.39%、夏普 1.328、单因子 0.111≤0.40、有效因子 9≥2）；因与旧生效模型共享 2023-12-26 ~ 2026-11-19 窗口，闸门流程先登记 `pending`，随后于 2026-12-28T23:06:57 按用户明确指令正式部署：备份旧模型/报告至 `data/research/factor_model_history/`，`config/factor_model.json` 替换为 9 因子等权权重，`data/research/factor_walkforward_active.json` 与 `factor_walkforward.json/.md` 同步为生效报告，注册表 `pending=None`、`active.metrics` 更新并在 `history` 追加人工授权 `promote` 记录（`data/research/factor_model_registry.json`）。
- 晋升动作：备份当前模型与报告到 `data/research/factor_model_history/`，再替换 `config/factor_model.json` 与 `data/research/factor_walkforward_active.json`；状态记录在 `data/research/factor_model_registry.json`，失败/待定不改生效模型；日志 `logs/factor_refresh.log`。
- 手动命令：`python scripts\factor_refresh.py --init-registry`（初始化，已执行）/ `--if-due` / `--force`。
- 注意：直接运行 `scripts\factor_walkforward.py` 不带 `--output/--model-path` 时仍会写默认的 `factor_walkforward.json` / `config/factor_model.json`（旧手动入口，写入默认模型即视为人工启用）；需要遵守晋升闸门时请用 `factor_refresh.py --force` 或显式把输出指向 candidate 路径。

### 3. 历史总股本与 ST 数据补充评估（`scripts/assess_data_gaps.py`）

- 输出：`data/research/data_gap_assessment.json` / `.md`（真实接口小样本探测结果）。
- 结论：`akshare.stock_share_change_cninfo` 可取 `总股本/变动日期/公告日期`，样本平均 1.54s/只，全市场串行估算约 5.31 小时，**技术上可行但需离线分批断点续跑**；建议 schema 与 as-of 使用规则见评估报告。`stock_info_change_name` 等曾用名接口不返回起止日期字段，**无法直接构造逐日 ST 区间**，维持季度快照口径并如实披露。

## 竞价/尾盘独立策略与自我进化（P10）

### 1. 三个策略域（独立于现有三层组合）

- **竞价弱转强 `auction_momentum`（采集与匹配 09:25:05，避开 9:24:50 未结束竞价）**：T-1 涨停/连板/成交额/换手/流通市值硬过滤 + 9:25 竞价涨幅 1%~6%、竞价量/昨日量 8%~25%、强度/流动性打分；输出 100 股整数手建议仓位，默认 `paper_only=true`，只做主板块（1 万元账户权限约束）。盘后离线模拟时可用真实 `open/pre_close` 还原开盘高开，但缺少 9:25 竞价成交量：不校验量比（量比项中性 0.5）、候选/匹配带 `offline_proxy:盘后开盘价代理/竞价量比未校验` 标记与警示，仅用于链路验证，不用于实盘；产物 `candidate_pool` 输出昨日涨停数、硬过滤/低分拒绝数、 `by_reason` 与 `yesterday_by_reason` 便于定位候选为空的原因。
- **尾盘 14:30 `tail_1430`（14:25-14:55）**：当日涨幅 2%~7%、站稳分时均价、量比≥1.2、成交额≥1 亿、日内回撤≤3%、不追涨停；`ret_30m` 缺失时使用开盘代理并显式标注 `ret_30m_source=open_proxy`，隔夜 T+1 风险写入 `risk_flags`。
- **波段选股 `swing_selector`（收盘后 15:05，持有 5-20 个交易日）**：基于本地前复权日线（`daily_adj`，严格 `< trade_date`）+ 当日快照计算 MA20/MA60、MA20 斜率、60日/5日涨幅、20日高点回撤、RSI14、量能比与20日均成交额；硬条件为多头排列（收盘>MA20>MA60）、MA20向上、60日涨幅 5%~45%、20日回撤 1.5%~14%、RSI14 40~72、20日均额≥5000万、流通市值 20~300亿、偏离 MA20≤12%、不追涨停；默认止损 -7%、止盈 +15%、最长持有 20 日、买入窗口次日 09:30-10:00，`paper_only=true`。与前两个模块共享总仓 0.80 上限（波段子预算 0.30，竞价 0.40、尾盘 0.30，禁止重复超配）。
- **市场环境评价（只评价/降仓，不否决）**：`src/strategy/market_regime.py` 基于全市场快照计算平均/中位涨跌幅、上涨家数占比 breadth、涨停/跌停家数，输出 `risk_on / neutral / risk_off`、健康分、`exposure_multiplier`（默认 1.0 / 0.85 / 0.60，下限 0.30）和原因说明；写入各策略产物 `market_regime` 并在前端展示。弱市仅降低建议仓位系数（候选仍保留，必要时允许低于最低下单金额的 1 手并标记 `below_min_order_amount`），**绝不清空/否决候选**；数据质量不达标（stale/degraded）阻断逻辑保持不变。每日自评报告新增“市场环境评价”章节。
- **共享底座**：
  - `src/strategy/schema.py`：版本化 JSON 契约（`schema_version=1.0`）、校验、同目录临时文件+fsync+`os.replace` 原子写入；独立产物 `data/output/strategy/{strategy_id}_latest.json` 与 `history/<id>/<YYYY-MM-DD>.json`，**不覆盖**现有 `rebalance_plan.json`。
  - `src/strategy/budget.py`：1 万元账户级预算，两策略共享 `intraday_max_weight=0.70`（竞价上限 0.40、尾盘上限 0.30），100 股整数手、单票上限、单笔最低金额 2,000 元，防止两策略各自满仓重复超配。
  - `src/data/intraday_collector.py`：腾讯批量快照规范化；按策略时间窗采集；剔除退市/长期无行情代码；支持缺失重试；盘后采集必须显式 `allow_out_of_window` 并标记 `offline_simulation`，不冒充实时盘中数据。
  - `src/strategy/features.py`：本地 `tdx.db daily` 严格 `< trade_date` 的 T-1 日线/涨停/连板特征 + 盘中快照特征，缺失字段显式记录，不补造。

### 2. 自我进化内核（`src/strategy/evolution.py`）

- **经验库**：`data/state/strategy_evolution.db`（SQLite）记录 `strategy_versions` / `strategy_signals`（完整特征快照+T+1/T+3 结果）/ `evolution_log` / `collection_runs`，每次信号与调参/晋升/回滚均可审计。
- **自动调参**：`evolve()` 仅允许在 `config/rules.json → evolution.param_bounds` 内按 `max_param_step_pct` 探索候选值，并用已结算特征重放计算扣费后目标值；达到 `min_samples_for_update/min_days_for_update` 且提升超过 `min_improvement` 才自动晋升；硬风控/硬过滤不在可调范围内。
- **算法逻辑迭代**：在 `linear_v1` 与 `trend_tilt_v2` 逻辑剖面间用同一批经验重放比较，自动晋升更优者，无需人工触发。
- **自动回滚**：新版本实盘样本达到 `rollback_min_samples` 且扣费后平均收益低于 `rollback_net_return_threshold` 时，自动回退父版本。
- **响应延迟**：`ingest_outcomes()` 写入 T+1 结果后立即调用 `evolve()`；`latency_ms` 与 `latency_ok` 写入日志/返回值，上限 300,000 ms。每日变更次数受 `max_changes_per_day` 限制，避免抖动。
- **可验证演练**：`python scripts/verify_evolution.py` 在独立临时库验证“逻辑晋升+参数调优+回滚+延迟”，报告 `data/research/evolution_verification.json/.md`；最近一次结果 PASS（v1→v2 自动晋升、恶化后自动回滚 v1、min_score 0.55→0.66 自动调优）。
- **每日自我评价**：`python scripts/daily_self_evaluate.py` 自动结算待定信号、输出 `data/research/daily_self_eval_<日期>.json/.md`，列出数据覆盖率/新鲜度/schema/结算覆盖/策略期望/进化验证等不足项与 24 小时内改进动作；最近一次（2026-12-28，最新真实快照为盘后离线口径）系统分 79.3（其中机制验证分 100），主要短板是真实盘中样本尚未结算（0 条），改进动作已登记下一交易日自动结算并触发进化。

### 3. 独立前端与只读 API

- 页面：`http://localhost:8000/frontend/strategy.html`（主面板顶部“竞价/尾盘策略”入口），三个独立页签（竞价/尾盘/波段）、仅当前页签轮询（交易时段 5s/非交易时段 60s），展示状态/覆盖率/新鲜度/候选/建议仓位/止损止盈/持有上限/进化版本与参数。
- 只读 API：`GET /api/strategy/list`、`GET /api/strategy/<id>/latest`、`GET /api/strategy/<id>/history?date=YYYY-MM-DD`；不新增任何下单写接口，现有前端 `render()`、白名单与 K 线/财务 API 不改动。

### 4. 运行与验证命令

```powershell
python scripts\collect_intraday.py --strategy all --trade-date 2026-12-28 --as-of 2026-12-28T09:25:05+08:00 --allow-out-of-window
python scripts\run_strategy.py --strategy all --trade-date 2026-12-28 --as-of 2026-12-28T09:25:05+08:00 --offline-simulation
python scripts\evaluate_outcomes.py
python scripts\daily_self_evaluate.py
python scripts\verify_evolution.py
python scripts\soak_strategy.py --cycles 500
python scripts\strategy_daemon.py --duration-hours 72   # 实际 72 小时墙钟常驻需自行启动并观察心跳
```

- **开机自动会话（系统内定时唤醒，无需改 BIOS）**：`scripts/boot_auto_session.py` 由计划任务 `AIStockAgent_BootSession`（SYSTEM）调用，触发器 = BootTrigger 延迟 15s + **周一至周五 09:05 时间触发（WakeToRun=true）**，收尾参数 `--auto-off sleep`。电源配置：启用休眠、AC/DC 允许唤醒定时器（RTCWAKE=1）、空闲 15 分钟自动睡眠。流程：判断交易日（非交易日只记日志退出，不做休眠/关机，空闲后由系统电源策略自动睡眠）→ 09:15 前等待（保持唤醒）→ 检测存活调度器（心跳 30s 内且 PID 仍存活才不重复启动）→ 09:15–15:25 拉起 `strategy_daemon.py --duration-hours` 并阻止空闲睡眠、异常退出自动重启最多 3 次（单实例锁 `data/state/boot_session.lock`，锁被占用重试 30s）→ 15:25 后先保持唤醒等待当日 `logs/scheduled_run.log` 日终完成标记（最多到 17:00，防止打断日终）→ 仅当无控制台登录用户时执行 `--auto-off sleep`；`sleep`/`hibernate` 由独立子进程延时 5 秒触发 `SetSuspendState`，任务进程立即退出不阻塞次日触发（可选 `shutdown`/`none`）。日志 `logs/boot_session.log`、daemon 日志 `logs/strategy_daemon.log`。演练：`python scripts/boot_auto_session.py --dry-run --now 2026-12-30T09:20:00+08:00`。现有 `AIStockAgent_FrontendServer`（SYSTEM，开机启动 8000 端口前端）已覆盖前端自启；`AIStockAgent_DailyRun` 已改为 SYSTEM 以便无人登录时 15:10 仍执行日终任务（原交互式 XML 备份在 `data/state/backups/`）。若要完全关机(S5)而不是睡眠，再走 BIOS RTC 定时开机（任务同时保留 BootTrigger）。
- **常驻调度器（非阻塞任务调度）**：`scripts/strategy_daemon.py` 主循环只做轻量调度（收割完成 → 判定到期 → 派发 → 写心跳/持久化状态），慢任务进入 `ThreadPoolExecutor`（默认 4 工作线程）：优先级 策略槽位（09:25:05 竞价 / 14:30:05 尾盘 / 15:05:00 波段）> 收盘自评（15:00 后）> 维护任务（自动匹配、纸面交易，`--maintenance-seconds` 节流且高优先级任务在场时让位）；同一任务键单飞防并发重入，失败按 `--max-attempts`（默认 3）重试并记录错误，超时（策略 600s/自评 900s/维护 180s）只告警不重复派发；`done_slots`/`eval_done`/`attempts`/任务历史持久化到 `data/state/strategy_daemon_state.json`，重启恢复不重跑、不漏跑（旧版心跳文件自动迁移）。心跳 `data/state/strategy_daemon_heartbeat.json` 的 `detail.scheduler` 给出 `in_flight`/`dispatched`/`queued`/`slow_tasks`/`last_tick_ms`。参数：`--workers 4 --maintenance-seconds 5 --max-attempts 3 --poll-seconds 5`。

- 最近一次离线演练：因子/策略全量 **234 个单测通过**；`soak_strategy.py --cycles 300` 失败 0、单次平均 0.8ms / p95 0.8ms；最新真实快照（2026-12-28，盘后离线模拟口径）尾盘候选 2 只（sz002448 中原内配 100 股/1056 元、sh603956 威派格 100 股/716 元），波段候选 1 只（sh603883 老百姓 100 股/1616 元），竞价（盘后代理口径，`offline_proxy`，不用于实盘）候选 2 只（sh603906 龙蟠科技 100 股/1594 元、sz002235 安妮股份 100 股/799 元；昨日涨停 29 只 → 硬过滤后 3 只、低分 1 只；开盘高开分别 4.09%/2.07%）；自动匹配按主账户实际可用资金 10000 元与弱市系数 ×0.60 匹配：尾盘 1772 元、波段 1616 元、竞价 2393 元，合计 5781 元，超配校验 `over_match=false`。
- 2026-12-29 首次真实反馈：修复结算数据源（`daily` 缺失最新日时回退 `daily_adj`），已用 12-29 行情结算 12-28 信号 89 条（竞价 3/3、尾盘 35/35、波段 51/53，波段 2 只因停牌待后续），结算覆盖率 97.8%；扣费后选出交易观察期望：竞价 -1.47%（2 笔/1 日）、尾盘 -2.46%（2 笔/1 日）、波段 +0.30%（2 笔/1 日）。自动进化已评估并写入经验库，但当前仅 1 个结算日/2 笔，未达到 12 笔且 4 日门槛，按规则只记录观察、不盲目改参；2026-12-29 自评报告已更新（系统评分 86.3）。
- **账户级自动资金匹配**：`config/accounts.json` 配置每个账户 `available_cash`（实际可用资金）/`reserved_cash`/`enabled`；`src/strategy/matcher.py` 自动触发：策略生成时 runner 立即匹配，账户资金变化由调度器 5 秒轮询 fingerprint 自动检测并重匹配最新产物，无需人工操作。算法按分数排序 + 首轮分配 + 残差/局部再平衡，硬约束账户可用资金、总仓 0.80、策略子预算、单票上限、100 股整手、最大持仓只数；同策略同交易日幂等替换，跨策略共享占用额度防止超配；多账户使用同一候选顺序/规则，等资金账户结果一致、按资金规模等比例缩放。只生成模拟建议，不连接券商、不自动下单；前端策略页新增“自动资金匹配”区块，只读接口 `/api/accounts`。
- **纸面自动交易闭环**：`src/strategy/paper_broker.py` 自动同步历史/最新策略计划中的匹配委托，在下一交易日开盘价模拟成交（避免盘后/收盘价前视），按 T+1 规则从次一交易日起执行止损/止盈/最长持有退出；完整计入滑点、佣金（最低 5 元）、过户费、卖出印花税，每日收盘按持仓收盘价盯市记录 `data/state/paper_account.json` 与 `data/output/paper_account.json`，并生成 `data/research/paper_trading_report.md`；调度器每 5 秒轮询幂等处理，新交易日数据到位自动结算；只读接口 `/api/paper`，策略页新增“纸面自动交易（模拟成交 + 每日净值）”panel。2026-12-29 首次执行：导入 5 笔委托，按 12-29 开盘成交 4 笔（龙蟠科技 100 股@15.77、安妮股份 100 股@7.65、威派格 100 股@7.14、中原内配 100 股@10.25），老百姓停牌无行情取消；收盘现金 5898.95 元、持仓市值 4081.00 元、总权益 9979.95 元、净值 0.997995，费用合计 20.05 元；重复运行 `changed=false` 不重复成交。
- **执行层/交易前风控骨架（模拟适配器）**：`src/execution/` 新增 `models.py`（Quote/Account/Position/OrderIntent/Order/Fill/RiskDecision）、`broker_base.py`（`BrokerAdapter` 抽象，后续 QMT/PTrade 实现同一接口）、`sim_broker.py`（`SimBrokerAdapter`：模拟成交/费用/T+1 可卖/幂等/挂单撤单，并增强挂单冻结资金、部分成交与 `match_working_orders` 撮合、卖出已实现盈亏、日内盈亏/回撤盯市、周净值快照、JSON 原子持久化与重启恢复）、`fees.py`、`session.py`（A 股时段与策略买入窗口）、`risk.py`（`PreTradeRiskEngine`：整手、价格档位、行情新鲜度、价格偏离、涨跌停/ST/禁买板块、单笔经济下限与上限、现金、单票/总/策略敞口、T+1 可卖、日亏损/回撤熔断只禁买允许卖出、人工急停）、`engine.py`（`ExecutionEngine`：`client_order_id` 幂等、风控前置、模拟下单、审计 JSONL）。配置见 `rules.json.execution`。离线演示：`python scripts/execution_skeleton_demo.py --mode sample --now 2026-12-29T09:45:00`（300 股 10 元 swing 单通过并成交，100 股小单被风控拒绝）；`--mode plans` 对当前 5 笔计划委托检查全部因单笔金额 <2000 元被 `order_amount_too_small` 拒绝，直观暴露 1 万元下小碎单的佣金经济性缺陷。当前仅模拟适配器，未接入券商、未自动实盘。
- **边界**：以上均为研究/模拟信号，不接券商、不自动下单、不保证收益；真实 72 小时连续运行、真实盘中采集与多日 T+1 结算需要实际时间积累，系统已提供常驻调度器与每日自评/自动进化闭环，但离线报告不冒充已完成 72 小时墙钟测试。

## FAQ

**Q：小市值层候选池是怎么来的？还是示例标的吗？**
A：2026-12-24 已切换为**全市场真实候选池**：证券列表取自本地通达信 `symbols`（沪深主板/创业板/科创板，已按 `small_cap.exclude_boards=["bse"]` 排除北交所，参考交易日有数据的 5,219 只），市值/市净率/市盈率TTM 取腾讯批量快照 `qt.gtimg.cn`，上市年限取本地 `first_date`；ST/停牌由名称与最近交易日自动识别。筛选规则（净利润TTM≥1亿、PB≤3、剔除ST/停牌、上市≥1年、市值升序前5）**未做任何改动**。
快照缓存 1 小时（`data/output/market_snapshot.json`，可用环境变量 `MARKET_SNAPSHOT_TTL_H` 调整），避免每次运行重复请求 110+ 批。

**Q：小市值 picks 会选到北交所吗？**
A：不会。按授权已在 `config/rules.json` 增加 `small_cap.exclude_boards = ["bse"]`，候选池只保留沪深主板/创业板/科创板（5,221 只），`small_cap_result.json` 的 `input_source` 会带上「已排除bse」。2026-12-28 按用户授权新增流动性约束（`small_cap.liquidity_filter`）：近 20 个交易日（至少 15 日数据）在本地 `daily_adj` 上的日均成交额 ≥ 5,000 万元、日均换手率（日均成交额/流通市值）≥ 1%，缺失/数据不足者剔除；重筛后合格候选 861 只（原 1,677 只），10 只 picks 市值 20.4~26.7 亿、20 日均成交额 5,269~11,073 万元、日均换手率 2.89%~5.91%，全部满足约束。历史回测口径暂未纳入该流动性约束。

**Q：小市值层数据源现在的取数口径是什么？**
A：优先级 `wmshare（需凭证）` → `realtime_tencent`（腾讯总市值/市净率/市盈率TTM + 本地通达信上市年限）→ `fallback`（`config/fundamentals.json` 模拟）。产物 `small_cap_result.json` 的 `data_source` 字段与每只 picks 的 `fund_source` 字段可用于审计；`data_source=realtime_tencent` 时 RISK_NOTICE 不再输出「财务数据为模拟」标记。
注意：沪深两市数据窗口自 2021-08 起，`listed_years` 为「数据窗口内可验证年限」，窗口前上市的一律记为 ≥4.4 年（满足「上市≥1年」门槛，但对更精细的年限排序不适用）。

**Q：RISK_NOTICE.md 提示"全部标的市值超100亿"怎么办？**
A：这是预期行为。当前示例标的均为千亿市值大盘股，与小市值策略定位不符。需将 `small_cap_universe` 更换为真实小市值标的（市值<100亿）后重新评估。

**Q：小市值层 weight 为什么是 15% 而非 20%？**
A：2026-12-14 下调，原因为：① 外部机构判断小盘相对大盘风格逆风（微盘股指数 2026 年 5-7 月回撤约 22%）；② 当时财务数据源为 fallback 模拟。其中理由②已于 2026-12-24 消除（切换为腾讯真实市值/估值 + 通达信上市年限），权重待标的池真实化后重新评估。
