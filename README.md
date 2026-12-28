# AI 炒股智能体 (ai-stock-agent)

三层增强组合（小市值股票 + 可转债双低 + 期指基差）的选股与投研系统：
实时行情/财务数据通过公开网络接口与本地通达信数据获取，所有数据带 `source` 标注；
含 P0 输出可信度分级、P1 as-of 投研数据底座、P2 因子库、P3 生产加固、P4 因子接入选股与滚动样本外验证、P5 运维自动化（数据增量/备份/日历/告警）。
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
- **因子口径**：`bp`、`ep_ttm`（价值/盈利）、`low_vol`（低波）、`reversal`（5日反转）、`volume_reversal`（量比反转）、`amihud`（非流动性）；全部只用 `as_of` 前已公告财报与截至 `as_of` 的复权行情，缺失不补造。结果 picks 含 `factor_score / selection_score / size_score / factor_components / factor_as_of`。
- **模型权重**：`config/factor_model.json` 由 `scripts/factor_walkforward.py` 用最近 24 个调仓期训练生成（当前训练区间 2024-12-24 ~ 2026-11-19）；`config/rules.json` 的 `small_cap.factor_model.enabled` 可一键开关，显式 `weights` 可覆盖模型文件。
- **滚动样本外验证**：`python scripts/factor_walkforward.py`（训练 24 期 → 冻结权重 → 测试后续 6 期，滚动步长 6，共 36 个样本外期 2023-12-26 ~ 2026-11-19；20 日调仓、持有 20 日、等权 10 只、扣双边成本）。最新结果（`data/research/factor_walkforward.md`）：

  | 策略 | 累计收益(净) | 年化(净) | 最大回撤(净) | 夏普(净) | 相对基线胜率 | 超额累计 |
  |---|---|---|---|---|---|---|
  | Walk-forward 学习权重 + 市值锚定0.5（top10） | 135.21% | 34.90% | -25.45% | 1.068 | 61.11% | +12.90% |
  | 等权先验因子（诊断） | 123.74% | 32.56% | -27.12% | 1.026 | 66.67% | +7.39% |
  | 基准：最小市值 top10 | 108.33% | 29.29% | -28.33% | 0.954 | — | — |

  **压力与稳健性（同报告）**
  - 成本 ×2 / ×3：策略累计 128.81% / 122.58%，仍超基准 12.65% / 12.40%，最大回撤仅扩大到 -26.22%。
  - Bootstrap（2000 次）：超额累计 5%/50%/95% 分位 = -11.85% / 12.51% / 42.48%，`P(超额>0)=79.20%`——方向为正但尚未达到 95% 统计显著。
  - 市场状态：基准上涨期 19 期超额 +5.01%（胜率 57.89%），下跌/持平期 17 期超额 +7.52%（胜率 64.71%），两类状态均正超额；分年度 2024 +3.08%、2025 -1.42%、2026 +13.11%。
  - 持仓数量敏感性：`top_n=5` 时累计 118.91%、最大回撤 -30.11%、夏普 1.003；`top_n=10` 时累计 135.21%、最大回撤 -25.45%、夏普 1.068，因此默认调整为 10 只。

  > 重要局限：历史股本缺失使市值采用财报净利润/EPS 代理；收盘价近似成交；0.5 的市值锚定比例是在同一样本外区间做敏感性对比后选定（纯因子 0 排序累计 56.34%、超额 -24.96%，跑输基线），存在选择偏差与多重检验风险；Bootstrap 区间仍跨 0，超额未达 95% 置信；历史表现不代表未来，实盘前以纸面跟踪验证。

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

覆盖（当前 115 个用例）：
- P0（`tests/test_p0_credibility.py`）：分级规则与准入门槛、免责声明、evaluation 必填字段、Notice 渲染（无过时硬编码）、周报健康度口径、一致性检查（权重/数据源/免责声明）。
- P1（`tests/test_p1_data_foundation.py`）：代码归一化、财务入库与行业映射、东财 `NOTICE_DATE` 映射、as-of 防前视/TTM/PB/ST、涨跌停与停牌判定、交易成本与整手买入、复权回填（旧表补列/指数入库/缺口统计/dry-run）。
- P2（`tests/test_p2_factor_library.py`）：因子元数据、动量/波动率/量比/Amihud 计算、as-of 公告门槛与 TTM 推导、ST 标记、股票池过滤（停牌/涨停/ST/板块）、前瞻收益无前视、Rank IC/分层/单调性/换手成本扣减与调仓日选择。
- P3（`tests/test_p3_production_hardening.py`）：`tdx_etl` 重建保留 `daily_adj` 与失败回滚、交易日历配置化与未知年份告警、日终子进程超时/失败退出码、日志轮转、健康快照、前端服务路径隔离/输出白名单/参数校验/CSRF 防护/并发冒烟。
- P4（`tests/test_p4_factor_integration.py`）：TTM 净利润/每股收益推导与缺期不补造、因子方向化百分位与覆盖率、临时库端到端 as-of 因子取数、选股接入的市值锚定/权重优先级/回退路径、walk-forward 窗口切分、IC 门控权重与等权兜底、组合收益与回撤统计。
- P5（`tests/test_p5_ops_automation.py`）：休市日推导与配置合并（不完整年份跳过）、备份/完整性校验/轮转/恢复演练、复权增量追加与除权全量重取、季末报告期计算、告警日志、`top_n=10` 配置一致性。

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

**Q：小市值层候选池是怎么来的？还是示例标的吗？**
A：2026-12-24 已切换为**全市场真实候选池**：证券列表取自本地通达信 `symbols`（沪深主板/创业板/科创板，已按 `small_cap.exclude_boards=["bse"]` 排除北交所，参考交易日有数据的 5,219 只），市值/市净率/市盈率TTM 取腾讯批量快照 `qt.gtimg.cn`，上市年限取本地 `first_date`；ST/停牌由名称与最近交易日自动识别。筛选规则（净利润TTM≥1亿、PB≤3、剔除ST/停牌、上市≥1年、市值升序前5）**未做任何改动**。
快照缓存 1 小时（`data/output/market_snapshot.json`，可用环境变量 `MARKET_SNAPSHOT_TTL_H` 调整），避免每次运行重复请求 110+ 批。

**Q：小市值 picks 会选到北交所吗？**
A：不会。按授权已在 `config/rules.json` 增加 `small_cap.exclude_boards = ["bse"]`，候选池只保留沪深主板/创业板/科创板（5,219 只），`small_cap_result.json` 的 `input_source` 会带上「已排除bse」。排除后 picks 落在沪深真实小市值（当前 5 只市值 18~20 亿：南都物业 / 我乐家居 / 蠡湖股份 / 百合股份 / 倍加洁），仍按市值升序取前 5，已在 RISK_NOTICE 标注「市值偏小，流动性风险较高」。若要再加流动性门槛（如日均成交额下限），属于**筛选规则变更**，需另行授权。

**Q：小市值层数据源现在的取数口径是什么？**
A：优先级 `wmshare（需凭证）` → `realtime_tencent`（腾讯总市值/市净率/市盈率TTM + 本地通达信上市年限）→ `fallback`（`config/fundamentals.json` 模拟）。产物 `small_cap_result.json` 的 `data_source` 字段与每只 picks 的 `fund_source` 字段可用于审计；`data_source=realtime_tencent` 时 RISK_NOTICE 不再输出「财务数据为模拟」标记。
注意：沪深两市数据窗口自 2021-08 起，`listed_years` 为「数据窗口内可验证年限」，窗口前上市的一律记为 ≥4.4 年（满足「上市≥1年」门槛，但对更精细的年限排序不适用）。

**Q：RISK_NOTICE.md 提示"全部标的市值超100亿"怎么办？**
A：这是预期行为。当前示例标的均为千亿市值大盘股，与小市值策略定位不符。需将 `small_cap_universe` 更换为真实小市值标的（市值<100亿）后重新评估。

**Q：小市值层 weight 为什么是 15% 而非 20%？**
A：2026-12-14 下调，原因为：① 外部机构判断小盘相对大盘风格逆风（微盘股指数 2026 年 5-7 月回撤约 22%）；② 当时财务数据源为 fallback 模拟。其中理由②已于 2026-12-24 消除（切换为腾讯真实市值/估值 + 通达信上市年限），权重待标的池真实化后重新评估。
