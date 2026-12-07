# AiTrader Agent 服务

Python 版 **AiTrader Agent** 负责承接 Rust 后端转发的 AI 对话请求、调用 DeepSeek 大模型，并通过 FastMCP 工具直接操作 OKX API。Agent 与 Rust 服务解耦，自行管理配置、日志以及对外 HTTP 能力，便于独立部署和扩缩容。

- FastAPI 提供健康检查、对话与分析 API。
- DeepSeek 客户端集成 FastMCP，实现自动工具编排。
- OKX REST 封装暴露为工具，支持行情、账户与交易操作。
- `core/` 目录集中存放配置、日志、HTTP 适配器等基础能力。

## 架构概览

```
┌──────────────────────────────────────────────────────────────────┐
│                    前端 (React + TypeScript)                      │
│              - 实时数据展示、交易界面、策略对话                     │
└──────────────────────────────────────────────────────────────────┘
                              ↑ HTTP
                              │
┌──────────────────────────────────────────────────────────────────┐
│                   Rust Backend (api-server)                       │
│  - 数据存储 (PostgreSQL/Redis)                                    │
│  - OKX API 交互                                                   │
│  - 账户管理、订单管理、市场数据查询                                │
│  - 直接响应前端查询请求                                            │
│  - AI 请求代理 (转发到 Agent)                                     │
└──────────────────────────────────────────────────────────────────┘
                              ↓ HTTP (AI对话)
                              │
                 ┌────────────────────────────────┐
                 │   Python Agent 服务 (8001)     │
                 │  ┌──────────────────────────┐  │
                 │  │  LLM Module              │  │
                 │  │ - DeepSeek API           │  │
                 │  │ - 对话管理               │  │
                 │  │ - FastMCP Tools          │  │
                 │  │ - Prompt 管理            │  │
                 │  └──────────────────────────┘  │
                 │       ↓              ↓          │
                 │  DeepSeek API    OKX API       │
                 │  (LLM调用)      (直接调用)      │
                 └────────────────────────────────┘
```

**职责拆分**
- 前端只与 Rust 交互，AI 请求由 Rust 转发到 Agent。
- Agent 独立管理 OKX Key，通过 FastMCP 定义并调用工具。
- 与 Rust 解耦，可单独扩缩容或灰度升级。

## 目录结构

```
agent/
├── README.md                          # 本文档
├── requirements.txt                   # 运行+开发依赖
├── core/                              # 公共基础组件
├── llm/                               # FastAPI 与 LLM 业务
├── mcp/                               # FastMCP Server 与工具
├── scripts/                           # 运维脚本
└── tests/                             # 单元测试
```

- `core/`: 配置、日志、HTTP 客户端、OKX 封装与通用类型。  
- `llm/`: FastAPI 入口、路由、业务服务、Prompt 管理。  
- `mcp/`: FastMCP Server 与工具注册，复用 `core.okx_client`。  
- `scripts/`: 启动与健康检查辅助脚本。  
- `tests/`: 核心功能回归测试，覆盖策略分析流程与工具调用。

## ICT 历史回测

从仓库根目录使用已安装 Agent 依赖的 Python 3.11+ 环境和 `psql` 运行。
策略使用 BTC-USDT-SWAP 的 4 小时摆动结构、5 分钟扫荡及 FVG，并在 1 分钟线上模拟成交。
导出器只读系统维护的 `aitrader.klines`，补齐 14 天预热及窗口内缺失的分钟线，
并向 OKX 读取资金费和合约规格。所有日期参数均按 UTC，`--end` 为不含当天的结束日。

```bash
python -m agent.backtest.postgres --database aitrader \
  --start 2023-11-28 --end 2026-11-27 \
  --data log/ict-backtest-3y-2026-11-27/data

python -m agent.backtest \
  --data log/ict-backtest-3y-2026-11-27/data --split 2026-01-02 \
  --out log/ict-backtest-3y-2026-11-27/results

python -m unittest discover -s agent/backtest -t .
```

快照完成后可直接重复执行第二条命令。`report.md` 汇总全区间、前段、样本外和成本对照结果，
`summary.json` 保留统计与成本参数。
逐笔信号、过滤、成交与平仓记录保存在对应的 JSONL 文件中。

使用同一行情快照运行流动性 2×2 对照，比较前日高低与 15 分钟摆动位作为扫荡和挂单目标时的效果。

```bash
python -m agent.backtest --liquidity-matrix \
  --data log/ict-backtest-3y-2026-11-27/data --split 2026-01-02 \
  --out log/ict-backtest-sizing-2026-11-30/matrix
```

2022 Mentorship 课程对照使用纽约本地时间 08:30–11:00 的工作日入场窗口和 2 分钟信号。
扫荡位来自前日、前周、已结束时段的高低点、相对等高低及已确认的 15 分钟摆动。
默认 `daily-draw` 使用已收盘纽约日线判断方向，选同方向尚未触及的前日或前周流动性作为止盈目标。
在扫荡至位移的价格区间里寻找入场 FVG，止损保护该区间的极值。最晚于纽约 16:00 平仓。
目标被触及或出现反向扫荡回收时，在 2 分钟确认线上撤销失效挂单。目标到期时，先撤单再处理该分钟可能的成交。
用 `--mentorship-profile daily-partial` 比较分批止盈。若日线目标前有未触及且至少 1R 的流动性，
最近的合格价位作为首目标，可拆分时先减约半仓，仍持有的仓位保留原止损和日线目标。1R 使用价差和止损距离计算。
用 `--mentorship-profile daily-midpoint` 比较 FVG 中点限价。价格不落在报价步进上时，多单向下、空单向上取整。
用 `--mentorship-profile daily-swing` 测试 15 分钟摆动扫荡过滤。只有扫荡发生前已确认的 15 分钟摆动位
才可触发入场形态。沿用 `daily-draw` 的方向、FVG 近缘挂单和日线流动性目标。
15 分钟摆动若在 2 分钟信号线中途确认，仅用确认后的一分钟检查触及，最早可在下一根信号线上触发扫荡。
用 `--mentorship-profile daily-displacement` 测试严格位移规则。MSS 须来自扫荡后的新收盘突破，
该突破 K 线须是同向 FVG 的中间一根，FVG 确认收盘还须守住突破结构。该规则以第 6 集的 MSS 和 FVG
示例为依据，2 分钟周期及日线目标沿用 BTC 回放设定。[ICT 2022 Mentorship 第 6 集](https://www.youtube.com/watch?v=Bkt8B3kLATQ)
用 `--mentorship-min-net-r 2` 测试挂单过滤。目标的估算净收益须达到计划净风险的两倍，
估算计入手续费、止损滑点和资金费预算。分批止盈时使用首目标计算门槛。
用 `--mentorship-protect-r 1` 比较移动保护止损。1 分钟收盘达到原始止损距离的 1 倍后，从下一分钟起上移多单止损或下移空单止损。
保护价格预估双边手续费和止损滑点。资金费和跳空后实际成交价仍按回放记账。
加上 `--mentorship-profile structure` 可复跑上一版的日周中点方向、FVG 止损和分批止盈规则。
仓位受风险预算和含入场手续费的现金上限约束。现金成为约束时按合约步进缩量。
报告包含全区间、前段、后段及费用压力统计，并按完整 UTC 月统计开仓至少 30 次、净收益至少 30%、不低于 15% 下限和同时达标的月份，另给出平均月收益；验收以平均收益与逐月下限为准，开仓次数单独统计。
逐月权益及收益率保存在 `summary.json` 的 `monthly_equity` 中。

```bash
python -m agent.backtest --mentorship-2022 \
  --data log/ict-backtest-research-2026-12-01/exact-three-year-input \
  --split 2026-01-02 \
  --out log/ict-backtest-research-2026-12-01/exact-three-year
```

ICT Silver Bullet 以纽约时间 03:00–04:00、10:00–11:00 和 14:00–15:00 为入场窗口。
默认 `liquidity-draw` 用窗口内 5 分钟 FVG 的位移确认结构突破，以尚未触及的流动性作为目标。
`structural-stop` 用最近已结束的 60 分钟定方向，以 5 分钟位移和 FVG 入场，并要求目标方向
有至少 95 个基点的流动性空间。基准止损使用 60 分钟结构极值与 110 个基点的最低距离。
若基准止损距离达到 180 个基点，则用 FVG 前两根 K 线的保护极值，额外留一跳和 10 个基点，
且止损距入场至少 90 个基点。止盈目标沿用基准距离，仓位按实际止损距离计算。
用 `--silver-bullet-fvg-stop-switch-bps` 可修改从 60 分钟基准止损切换到 FVG 结构止损的距离。
设为 `0` 时每笔均采用 FVG 结构止损。用 `--silver-bullet-fvg-stop-min-bps` 可调整该止损距入场的下限。
`--silver-bullet-fvg-stop-hour-range PCT CAP_BPS` 可将位移前 60 分钟已收盘 K 线的高低差乘以指定比例，
用固定下限和所设上限夹住结果，再作为浮动下限。较远的结构止损仍使用其结构距离。
配置扫荡回看后，可用 `--silver-bullet-fvg-stop-include-sweep` 把已确认扫荡至位移的极值纳入初始止损。
采用 FVG 原始极值与扫荡段极值中较外侧的价位。无有效扫荡时使用 FVG 原始极值。
当月平仓权益较月初盈利达到 0.05% 后，以当月盈利峰值的 70% 为利润保留线。
后续单笔风险预算最多使用平仓权益超出保留线部分的 20%。
每个 UTC 日增加一次开仓额度，按成交扣减，每日最多开仓两次，每个窗口最多成交一次。
用 `--silver-bullet-disable-calendar-quota` 可仅使用每日和每窗口的成交限制。
用 `--silver-bullet-lock-monthly-targets` 可在当月开仓至少 30 次、完全平仓后净收益达到 30% 时，
暂停新挂单至下一 UTC 月。持仓期间仍按配置的结构规则管理止盈止损。
`--silver-bullet-daily-cap 3` 将 UTC 日内开仓上限设为三笔。每个窗口仍受单独限制，同时最多持有一笔仓位。
用 `--silver-bullet-entry-windows` 可在 `london`、`new_york_am`、`new_york_pm` 中选择启用的纽约时间入场窗口。
用 `--silver-bullet-ny-pm-morning-range opposed` 可仅在下午 FVG 与当天 08:30–11:00 的区间扩张反向时开仓。
设为 `reclaimed` 时，价格须在位移前穿越该区间的对侧边界，且 FVG 确认收盘已回到边界的交易方向一侧。
两种设置只过滤纽约下午的入场，并要求当天的上午区间完整。
`--silver-bullet-weekdays-only` 仅在纽约周一至周五启用入场。期间照常更新流动性和管理持仓。
`--silver-bullet-max-entries-per-window 2` 允许常规 FVG 策略在同一窗口成交两次，仍受单日上限约束。
第二次入场要求上一笔完全平仓，且新 FVG 的三根 K 线均在平仓后开始。
用 `--silver-bullet-expansion-bias daily` 可用上一根完整纽约日线定方向，
收涨且收在日内区间上半部才看多，收跌且收在下半部才看空。
`--silver-bullet-expansion-bias hour-and-daily` 同时要求最近 60 分钟与日线方向一致。
在 `daily` 模式下，可用 `--silver-bullet-neutral-day-draw external` 实验性补充前一根完整日线没有明确扩张的交易日。
入场窗口开盘时，按方向和距离锁定最近的合格外部流动性价位。窗口内须出现指向该价位的位移与 FVG，确认时该价位仍须可用。
`external-sweep` 还要求位移前穿越对侧已确认的流动性，并在规定时限内收回。两种模式均沿用配置中的结构止盈止损规则。
`--silver-bullet-neutral-day-min-gap-bps 2` 可要求这类入场的 FVG 宽度至少为计划限价的 2 bps。
日线方向模式可用 `--silver-bullet-signal-minutes` 对照 1、3 或 5 分钟位移和 FVG。
日线方向模式也支持 `--silver-bullet-min-impulse-body-pct`，用位移开始前一小时的实体中位数作为门槛。
`--silver-bullet-ny-am-max-impulse-body-pct` 可按同一个中位数限制纽约上午位移实体的上限。
可与各窗口共用的实体下限一起使用，恰好等于上限时仍允许确认信号。
小时方向继续用信号确认时最近 60 分钟的开收盘价。
用 `--silver-bullet-sweep-lookback-bars` 可要求位移前先扫荡已确认的反向流动性。
`--silver-bullet-sweep-reclaim-bars` 设定最晚收回的信号周期 K 线数，计入刺穿当根。
日线方向模式中，`--silver-bullet-sweep-entry sweep-near` 按扫荡是否确认选择挂单价格。
有有效扫荡用 FVG 近缘，无有效扫荡用中点。`sweep-midpoint` 对调这两个价位。
`sweep-ote` 在有效扫荡至 FVG 确认的已收盘区间内，将 OTE 的 62%–79% 回撤带与 FVG 取交集，
优先挂 70.5% 向更深回撤侧取整并限制在交集内的价位。无重合用中点，无有效扫荡用近缘。
OTE 与 Silver Bullet 的结合方式是 BTC 回测设定。
须同时指定扫荡回看长度。信号事件记录实际使用的 FVG 挂单方式。
信号事件记录方向参考的日线收盘时间和开高低收。
用 `--silver-bullet-fvg-entry midpoint` 可在 FVG 中点挂单，多单半跳向下取整，空单向上取整。
用 `--silver-bullet-order-ttl-minutes` 可从信号确认起限制未成交挂单的有效分钟数。
若入场窗口或所选流动性目标更早到期，按较早的期限撤单。到期分钟的开盘先撤单。
采用流动性位分批止盈时，首个止盈位也约束入场挂单的期限。已成交的仓位继续按结构规则管理。
`--silver-bullet-min-net-r 1` 要求计划净收益至少等于初始计划净风险。
可分批的仓位按实际合约张数加权两个目标的净收益，达到最小张数却无法拆分的仓位按首个目标全仓平仓估算。
该门槛计入计划手续费、止损滑点与资金费预算，可与结构动态止盈止损一起使用。
`--silver-bullet-adaptive-first-take` 可按合约步进减少首批止盈张数，使分批方案满足净收益风险比门槛和最小下单量。
保留满足门槛的最大首批张数。两批都须达到最小下单量，入场仓位、初始止盈价与动态退出规则按原设定执行。
用 `--silver-bullet-liquidity-ladder` 可按两个已知流动性位分批止盈。
两个价位均须在位移前确认且到 FVG 确认时仍未触及。首个目标取最近合格位，
余仓取达到基准止损距离乘目标 R 倍数的最近合格位。首个目标已经达到该距离或缺少合格的第二个目标时，
仓位在首个目标全仓退出。挂单随任一选定流动性位到期或纽约入场窗口结束而撤销。
`--silver-bullet-final-draw-extension-bps BPS` 可在固定距离目标外侧查找合格流动性，范围以入场价的基点计。
该流动性须在位移开始前已确认，到 FVG 完成时仍未触及，找到时作为全仓或余仓的最终止盈。
找不到时沿用原先的固定距离目标。此选项适用于使用固定距离目标的 Silver Bullet 策略。
`--silver-bullet-first-take-pct PCT` 可指定两个止盈目标中首批平仓比例，范围为 1–99，默认 50。
首批张数按合约步进向下取整，两批都须达到最小下单量，无法拆分时在首目标全仓退出。
用 `--silver-bullet-unsplit-second-target` 可对照无法拆分时以第二目标作为整笔仓位的初始止盈。
开仓挂单仍由首个目标触发失效。成交后照常管理动态止盈止损。
报告用连续回放的月初、月末权益统计 UTC 月度净收益，并输出基线费率和费用压力结果。
`--silver-bullet-profile retention` 全程使用基准止损与 70% 的利润保留比例。
`--silver-bullet-profile growth` 使用基准止损和 50% 的利润保留比例。
`--silver-bullet-profile monthly` 使用日线方向及该版的月度利润保护规则。
`--silver-bullet-profile baseline` 对应最早的 Silver Bullet 回测规则。

```bash
python -m agent.backtest --silver-bullet \
  --data log/ict-silver-bullet-monthly-2026-12-01/calendar-input \
  --split 2026-01-02 \
  --out log/ict-silver-bullet-structural-stop-2026-12-01/structural-stop
```

用全仓回测时，将 OKX BTC-USDT 永续合约的全仓档位响应保存为 JSON，
并显式传入杠杆及该快照。每笔按当前全部可用权益计算合约张数，预留开仓和退出手续费。
仓位按合约步进向下取整，超过杠杆档位上限时拒单。
全仓下单量不足时，拒单事件记录可用权益、可下合约张数、最小合约张数及当前报价下所需的最低权益。
`summary.json` 的 `monthly_targets` 记录完整 UTC 月的两项达标次数及同时达标次数。
全仓回放的 `all_full_months_verified` 需要逐月双达标并通过标记价保证金核验。
开仓按实际成交计数，净收益按连续回放的月末权益计算，计入手续费、滑点和资金费。
`--cross-risk-fraction` 会在全仓金额之外限制仓位，复跑全仓 10X 验收时省略该参数。
从月初起算的 Silver Bullet 全仓回测另输出 `monthly_capacity`。
该表以当前档位、每月至少一笔新仓和连续复利为条件，比较逐月目标所需权益与乐观容量上界。
价格收益上界使用每个可能入场分钟到最迟退出之间的顺向价差，并记录使约束最紧的月份及对应起始权益上界。
当策略每月从空仓开始时，同表还按当月最高价、仓位档位和手续费预留计算首笔全仓挂单的权益上限。
若达标所需的月初权益已达到该上限，该月的首笔全仓挂单必然超出档位。
全仓回测加 `--fixed-equity-months` 可另做独立本金诊断。每个完整 UTC 月从同一笔 `--initial-equity` 起算，
此前所有行情只用于预热，使用基线费用。结果在 `summary.json` 的 `fixed_equity_months`，主验收仍按连续复利。
同时指定 `--fixed-equity-months-higher-fees`，以 4／8 bps 挂单／吃单费另做逐月独立回放。
结果在 `fixed_equity_months_higher_fees`。两个诊断均记录逐月最小下单量和仓位档位拒单次数。

```bash
curl -fsS 'https://www.okx.com/api/v5/public/position-tiers?instType=SWAP&tdMode=cross&instFamily=BTC-USDT' \
  -o /tmp/ict-okx-cross-tiers.json

python -m agent.backtest --silver-bullet --silver-bullet-profile session-fvg-1m \
  --data log/ict-silver-bullet-monthly-2026-12-01/calendar-input \
  --split 2026-01-01 --cross-leverage 10 --position-tiers /tmp/ict-okx-cross-tiers.json \
  --mark-4h log/ict-cross10-sweep-2026-12-01/okx-mark-4h.json \
  --out log/ict-cross10
```

实验规则 `liquidity-draw` 要求窗口内的 FVG 位移收盘越过事前已确认的结构，
并用合格的未触及流动性作为固定止盈。5 分钟信号、15 分钟摆动、净 1R 门槛和纽约当天收盘前平仓为 BTC 回放设定。
`sweep-draw` 加入位移前 60 分钟内刺穿并收回事前流动性价位的条件，同时要求 FVG 确认收盘守住结构突破，
止损放在扫荡至位移段的极值之外。两种规则均可使用同一行情和费用参数复跑。

`session-fvg-1m`、`session-fvg-3m` 和 `session-fvg-5m` 对照 [ICT Silver Bullet 原课](https://www.youtube.com/watch?v=tRq1hyGGtl4) 的纽约三时段、FVG 与流动性目标。
中间位移 K 线须在窗口内启动，目标流动性须在位移前确认，并在 FVG 确认时仍未触及。
使用形态结构止损，按预计费用选最近满足净 1R 的流动性价位，每个窗口最多一次开仓。
`session-sweep-1m` 加入位移前 15 分钟内刺穿并收回事前流动性的条件。
`session-reclaim-1m` 允许刺穿后至多用五根 1 分钟 K 线收回，计入刺穿 K 线。
收回须在 FVG 位移 K 线收盘时完成，第三根确认 K 线也须收在收回价的有利一侧。
止损保护首次刺穿至位移之间的全部极值，事件记录刺穿和收回时间。
`session-mss-1m` 和 `session-mss-3m` 用信号周期内左右各两根 K 线确认结构枢轴。
FVG 中间 K 线须首次收盘穿过已确认枢轴，第三根收盘须守住该价位。
`session-reclaim-mss-1m` 同时要求流动性扫荡收回，且扫荡发生前结构枢轴须已确认。
本地结构判定为 [ICT 2022 Mentorship 第 6 集](https://www.youtube.com/watch?v=Bkt8B3kLATQ) 的 BTC 量化对照。
`session-dealing-range-1m` 要求入场限价位于上一完整纽约日线内，多单低于中点，空单高于中点。
`session-mss-dealing-range-1m` 同时要求本地结构突破。用上一日高低作为交易区间是 BTC 回放设定。
`session-external-1m` 和 `session-mss-external-3m` 的初始止盈只使用已确认的日线、周线及已结束时段高低点。
`session-window-draw-1m` 在窗口开盘锁定最近、且距开盘满足最小空间要求的外部流动性。
方向由锁定目标决定。等距时等待下个窗口。目标被触及或到期后，本窗口停止新入场。
信号周期、最小价格空间与净 1R 门槛是 BTC 回放设定。

[ICT Smart Money Technique 原课](https://www.youtube.com/watch?v=isXicdayBwA) 使用市场间背离观察相邻市场。
BTC 回放用 OKX 的 ETH-USDT-SWAP 作为参照。BTC 刺穿并收回已确认的 15 分钟摆动时，
ETH 须始终未刺穿同时间枢轴 K 线的对应极值。仅使用已收盘的 K 线，背离在确认后 30 分钟内可供新位移使用。
`session-smt-1m` 和 `session-mss-smt-3m` 要求同向背离。
`session-smt-veto-1m` 和 `session-mss-smt-veto-3m` 只跳过位移前已确认的反向背离。
在全仓 1X 回放命令中选择相应方案并增加 `--smt-reference log/ict-smt/eth-15m.json`。
ETH 只提供信号参照，仓位、费用和资金费继续按 BTC 计算。

```bash
python -m agent.backtest.smt --start 2023-11-14 --end 2026-12-01 --out log/ict-smt/eth-15m.json
```

`session-midpoint-1m` 和 `session-midpoint-5m` 把入场限价放在 FVG 中点，半跳时多单向下、空单向上取整。
对其他流动性目标方案，用 `--silver-bullet-fvg-entry midpoint` 复用中点挂单规则。
`--silver-bullet-min-gap-bps 3` 要求缺口高低差至少为计划入场价的 3 bps，可与中点、区间过滤和动态退出组合。
`--silver-bullet-min-impulse-body-pct 100` 要求位移 K 线实体至少等于其开盘前一小时同周期实体的中位数。
实体用开盘与收盘价差的绝对值计算，位移和确认两根 K 线都不计入中位数。阈值是 BTC 回放设定。
用 `--silver-bullet-equal-draw prefer` 优先选择相对等高／等低作为初始止盈，普通流动性价位可作备选。
用 `--silver-bullet-equal-draw only` 仅回放相对等高／等低。两处摆动均需确认，同为 15 分钟摆动高点或低点。
第二处枢轴距首处极值最多 3 bps，并且不得刺穿该极值。首处极值为目标，距首处枢轴 24 小时后到期。
价格簇须在位移或反转回踩开盘时已经确认，挂单时须仍未触及。周期、价差和有效期是 BTC 回放设定。
[ICT Mentorship · Liquidity Runs](https://www.youtube.com/watch?v=22XkhpJR5eA)
`session-daily-bias-1m` 用上一根完整纽约日线定方向，收涨且收在上半区只看多，收跌且收在下半区只看空。
`session-daily-midpoint-1m` 同时使用日线方向和 FVG 中点。

`session-ny-open-breakout-5m` 在纽约上午窗口使用 09:30–10:00 的完整区间。
位移与 FVG 确认均须收在同向边界之外，且 10:00 后至确认期间未刺穿反向边界。
`session-single-sided-range-5m` 使用各窗口前 30 分钟的完整区间，跳过同向收破且已刺穿反向边界的形态。
区间长度和过滤条件是 BTC 回放设定。 [ICT Opening Range Theory](https://www.youtube.com/watch?v=Zm9Q0NDRxoY)

`session-ifvg-1m`、`session-ifvg-3m` 和 `session-ifvg-5m` 回放反转 FVG。由原缺口形成，到收盘穿过远端，
再到反向回踩确认，都须发生在同一纽约入场窗口。首次触及反转近缘的回踩须守住远缘并收回近缘之外。
确认后在近缘挂限价等下一次回踩，止损在远缘外一跳，止盈使用回踩前已确认且未被触及的流动性。
`session-fvg-ifvg-5m` 同时回放常规和反转 FVG，同一根信号柱优先反转，每个窗口仍最多成交一次。
反转条件、周期和挂单方式是 BTC 回放设定。 [ICT IFVG 交易示例](https://www.youtube.com/watch?v=-tuXoqSjO78)

在上述全仓 10X 命令中加入 `--silver-bullet-structural-exits`，可对照结构动态止盈止损。
结构确认默认使用 3 分钟 K 线。用 `--silver-bullet-exit-structure-minutes` 可选 1、3、5 或 15 分钟。
持仓后的枢轴左右各需两根 K 线确认。止损只沿有利摆动收紧至极值外一跳。
止盈可移到较近的对侧枢轴价位，该价位至确认时须仍未回踩，而且扣费后预计收益须至少等于初始计划风险。
`structural-stop` 等分批方案在首个流动性位成交后，才按新形成的摆动更新余仓止盈。
余仓的新目标须在首个止盈位之外。结构止损从开仓后即可收紧。
对原本允许持仓至次日的方案，可用 `--silver-bullet-overnight flat` 在纽约当日 16:00 平仓，
或用 `--silver-bullet-overnight protected` 仅在按当前止损估算整笔净损益达到零时继续持仓。
用 `--silver-bullet-next-window-exit flat` 可在下一启用的 Silver Bullet 入场窗口开盘平仓。
选择 `protected` 时仅在按当前止损估算的整笔净损益低于零时平仓。该分钟开盘已触发的止盈止损优先。
估算计入首批已实现收益、已结算资金费、开平仓手续费和止损滑点。
所有更新从确认后的下一分钟生效，保留原来的费用和成交规则。
`*.events.jsonl` 记录更新时刻、枢轴和新旧价位。
同时加入 `--silver-bullet-confirmed-structure-stop`，止损收紧前还须等待同一结构周期收盘突破前一对侧枢轴。
多单等待收破前一摆动高点，空单等待收破前一摆动低点。默认两处枢轴均须形成于入场后。
候选止损价先被触及则取消该次收紧。回放事件记录确认时刻和突破价位。
用 `--silver-bullet-seed-stop-reference` 可将开仓前一小时内确认且尚未被收盘突破的对侧枢轴作为首次突破的参考。
多单参考高于入场的高点，空单参考低于入场的低点。实际止损枢轴仍须形成于开仓后。
可用 `--silver-bullet-stop-break-during-confirmation` 将枢轴右侧第一根 K 线的收盘突破纳入判断。
第二根须收在相同突破一侧。止损等两根收盘确认后才生效。
指定 `protected` 时，这类突破只在新止损预计能保护整笔净损益的情况下收紧止损。
用 `--silver-bullet-protect-stop-before-target-move` 可在当前止损预计能保护整笔净损益后，
再将止盈移向较近的结构。估算计入首批已实现收益、已结算资金费、开平仓手续费及止损滑点。
用 `--silver-bullet-target-current-risk` 可按当前止损重算动态止盈的收益要求。
候选止盈的整笔预计净收益须为正，且覆盖当前止损对应的整笔预计净亏损。
两种退出情景均计入首批已实现收益、已结算资金费和手续费，止损情景也计入滑点。
同时指定 `--silver-bullet-target-min-initial-r 0.5`，仅在整笔预计净收益还达到计划初始风险的 0.5 倍时缩近止盈。
这项门槛只用于移动动态止盈，分批后仍按整笔仓位的计划初始风险计算。
可用 `--silver-bullet-fvg-failure-closes 1` 或 `2` 对照入场 FVG 失效后的提前退出。
加上 `--silver-bullet-fvg-failure-on-signal` 时改用信号周期，且只计完整处于成交后的 K 线。
结构止损方案可用 `--silver-bullet-fvg-failure-at-origin`，将失效价设为 FVG 前两根 K 线的保护极值。
`--silver-bullet-fvg-origin-structure-exit` 在首批止盈前检查信号周期的反向结构失效。先在 FVG 远缘的有利一侧确认开仓后的支撑或阻力枢轴。
反向 K 线收盘同时穿过该枢轴与 FVG 前两根 K 线的保护极值时，下一分钟开盘平仓。适用于启用动态结构退出的常规 FVG 回放。
持仓时连续 1 或 2 根 1 分钟 K 线严格收在 FVG 远端之外，下一根的开盘按市价、吃单费和市价退出滑点结算。
影线和收在远端价位均不触发。下一根开盘已触发的止盈止损仍优先。
用 `--entry-through-ticks 0` 可单独测试限价开仓触价即成交的假设。止盈仍要求穿过限价一跳。
`structural-stop-10x` 的开仓限价按 Post Only 模拟。分钟线首笔成交价若在新挂单生效时已经严格越过限价，
回放以 `post_only_cross` 撤单。已挂出的订单继续按原有穿透条件成交。分钟线首笔成交价是模拟所用代理，交易所按盘口撮合。 [OKX Post Only 订单](https://www.okx.com/docs-v5/en/#order-book-trading-trade-post-place-order)

`--mark-4h` 读取已收线的 OKX BTC-USDT-SWAP 4 小时标记价 JSON，每行为时间戳、开盘、最高、最低、收盘。
回测在报告中用所有覆盖持仓的标记价高低点验证权益能否覆盖该仓位档位的维持保证金及强平吃单费。
如果缺少标记价、成交无法结算或区间触及保证金门槛，报告将该窗口标为未能确认。
复跑已生成的报告时沿用对应的仓位档位和标记价快照。所有费用基于回放假设。

## Neon Star（新星）· 最新封装策略（2026-12-04）

`neon-star` 在 `ict-tide` 基础上新增**月内峰值回撤降档**、**账户级回撤降档**，
并把 win 档杠杆提升到 30X，是「平均月盈利 ≥80% / 最差月 ≥−50% / 最大回撤 ≤60%」
目标研究的最终交付配置（完整搜索与证伪记录见 `doc/neon-star-monthly-target-research.md`）。

### 与 ICT Tide 的差异

| 层 | ict-tide（熔断新规格） | 潮闸（neon-star） |
| --- | --- | --- |
| 杠杆调度 | −10%→1X+熔断，+20%→**20X** | −10%→1X+熔断，**+15%→30X** |
| 月内峰值回撤降档 | 无 | 月 PnL 峰值破 +15% 后，自峰值**回吐 50%→1X**，PnL 创当月新高前保持 1X |
| 账户级回撤降档 | 无 | 平仓权益较全区间峰值**回撤 45%→1X**，回升到峰值 75% 以上恢复（跨月持续） |
| 月度熔断 | 有（loss_cut 后当月停开新仓） | 有（同一机制） |
| 月度锁定 | 硬编码 30% | 可配置（`--silver-bullet-monthly-lock-trigger`），默认仍 30% |

### 验收结果（OKX BTC-USDT-SWAP，2023-11-28→2026-12-04，连续复利，2/5bps）

与已并入月度亏损熔断（`monthly_halt_after_loss_cut`）的最新 ict-tide 规格对比：

| 指标 | ict-tide（熔断新规格） | **潮闸（neon-star）** |
| --- | ---: | ---: |
| 三年复利（10k 起） | +1,401%（→150,053） | **+2,222%（→232,202）** |
| 平均月收益（算术） | +38.7% | **+68.1%** |
| 几何月均 | — | **+9.4%** |
| 月收益中位数 | −12.3% | **+0.6%** |
| 最差月 | −25.4% | **−16.3%** |
| 最大回撤（分钟收盘） | 94.5% | **54.8%** |
| 高费（4/8bps）复利 | −93% | **+976%** |
| 平均月开仓 | 13.5（熔断月停止） | 38.3 |
| 强平核验 | 1 分钟复核安全（+3.35%） | 1 分钟复核安全（+2.29%） |

### 为什么 win 档杠杆停在 30X

1 分钟标记价逐笔核验：30x 全部安全（最差盈余 +2.29%）；35x 出现 1 笔强平（−0.70%）、
40x 出现 2 笔（−0.81%）——名义平均 +98% 的 35x/40x 配置在真实环境中会被强平，且
40x 的最大回撤 66.4% 已超出 60% 约束。**算术平均月收益指标会被不可执行的杠杆路径
欺骗**，任何候选配置必须通过 `log/verify_1m.py`（4H 疑似 → 1 分钟标记价逐分钟复核）
才算可执行。

### 已知风险

1. 中位数月仅 +0.1%，17/35 个月为负；收益由少数强势月贡献。
2. 后段（2026 验证窗）平均月收益 +10.0%，参数对 2026 年样本外表现已减弱。
3. 35x/40x 的高平均配置全部被强平核验证伪——不要为了名义平均提高杠杆。
4. 账户回撤降档在深回撤期间会把当月剩余交易压到 1X（约 1–2 个月的恢复期）。

### 复现

```bash
agent/.venv/bin/python -m agent.backtest \
  --data log/neon-star-data \
  --split 2026-01-01 --silver-bullet --silver-bullet-profile neon-star \
  --position-tiers log/okx-cross-tiers.json \
  --mark-4h log/okx-mark-4h.json \
  --initial-equity 10000 --out log/tidegate-final2
# 1 分钟强平复核（对 4H 疑似信号逐分钟验证）：
agent/.venv/bin/python log/verify_1m.py log/tidegate-final2 full
```

## 满帆（Man Fan）· 强平核验通过的最高复利策略（2026-12-05，v2 2026-12-07）

`manfan`（别名 `ict-tide-plus`）在 ict-tide 基座上以 **基座 7X + 满帆 22X** 运行，
新增**满帆一击**（`monthly_win_loss_rearm`：当月 win 仓净亏损平仓后当月不再升帆，
下月重新武装——截断连续 30X 止损对闸门的瞬时穿透，2024-01 怪物月内
峰值 102,221 → 谷底 46,156 的 −54.85% 即两笔连续 30X 止损所致），
并**并入月度熔断**（亏损 −7% 降帆 1X 且当月停开新仓，开仓 1,346→524 笔）。

### 与潮闸的差异

| 层 | 潮闸（neon-star） | **满帆（manfan）** |
| --- | --- | --- |
| 基座杠杆 | 10X | **7X**（`--cross-leverage 7`） |
| 杠杆调度 | −10%→1X+熔断，+15%→30X | **−7%→1X+熔断，+8%→22X** |
| 月内峰值回撤降档 | 回吐 50%→1X | 无（由满帆一击承担该职责） |
| 满帆一击 | 无 | **有**：win 仓净亏损 → 当月不再升帆 |
| 账户级回撤降档 | −45%→1X / 75% 恢复 | 无 |

### 验收结果（OKX BTC-USDT-SWAP，2023-12→2026-11，连续复利，2/5bps，`log/manfan-v2-win22-acceptance`）

| 指标 | 潮闸+熔断 | **满帆（manfan v2）** |
| --- | ---: | ---: |
| 三年复利（10k 起） | +2,222% | **+25,455.67%（→2,555,567）** |
| 平均月收益 | +68.1% | **+31.9%** |
| 月收益中位数 | +0.6% | **−8.35%** |
| 最差月 | −16.3% | **−14.91%** |
| 最大回撤 | 54.8% | 75.94% |
| 高费（4/8bps）复利 | +976% | **+361.4%（全窗口为正）** |
| 强平核验 | 安全 | **安全（3/3 笔，最差盈余 +2.97%）** |

**定位**：满帆是本策略族**强平核验通过的最高复利**配置——复利更高的全部候选
（40X 满帆、base10 高频 30X、本策略 30X/28X 档）均被 1 分钟标记价逐笔核验证伪
（真实强平，单笔损失 ≈ 抵押金 93%），核验矩阵见 `doc/neon-star-monthly-target-research.md` §10。
**强平边界是路径依赖的**：同一档杠杆在不同路径/数据快照上的余量不同，
任何实盘部署前必须在最新数据上重跑核验。按风险偏好三选一——
潮闸·守（回撤优先，dd 46.85%）/ 潮闸（均衡，dd 54.8%）/ 满帆（收益优先，dd 75.9%）。

### 复现

```bash
agent/.venv/bin/python -m agent.backtest \
  --data log/ict-silver-bullet-monthly-2026-12-01/calendar-input \
  --split 2026-01-01 --silver-bullet --silver-bullet-profile manfan --cross-leverage 7 \
  --position-tiers log/ict-1x-capacity-2026-12-02/okx-cross-tiers-current.json \
  --mark-4h log/ict-cross10-sweep-2026-12-01/okx-mark-4h.json \
  --initial-equity 10000 --out log/manfan-v2-win22-acceptance
```

## 与潮闸的差异

| 层 | 潮闸（neon-star） | **满帆（manfan）** |
| --- | --- | --- |
| 基座杠杆 | 10X | **7X**（`--cross-leverage 7`） |
| 杠杆调度 | −10%→1X+熔断，+15%→30X | −10%→1X，**+8%→30X**（无熔断） |
| 月内峰值回撤降档 | 回吐 50%→1X | 无（由满帆一击承担该职责） |
| 满帆一击 | 无 | **有**：win 仓净亏损 → 当月不再升帆 |
| 账户级回撤降档 | −45%→1X / 75% 恢复 | 无 |

### 验收结果（OKX BTC-USDT-SWAP，2023-12→2026-11，连续复利，2/5bps，`log/manfan-acceptance`）

| 指标 | 潮闸+熔断 | **满帆（manfan）** |
| --- | ---: | ---: |
| 三年复利（10k 起） | +2,222% | **+9,382.75%（→948,275）** |
| 平均月收益 | +68.1% | +37.1% |
| 最差月 | −16.3% | −28.5% |
| 最大回撤 | 54.8% | 87.0% |
| 强平核验 | 安全 | **安全（6/6 笔，最差盈余 +1.06%）** |

**定位**：满帆是本策略族**强平核验通过的最高复利**配置——复利更高的全部候选
（40X 满帆、base10 高频 30X）均被 1 分钟标记价逐笔核验证伪（真实强平，单笔
损失 ≈ 抵押金 93%），核验矩阵见 `doc/neon-star-monthly-target-research.md` §10。
代价是回撤与最差月更深：按风险偏好三选一——潮闸·守（回撤优先，dd 46.85%）/
潮闸（均衡，dd 54.8%）/ 满帆（收益优先，dd 87.0%）。

### 复现

```bash
agent/.venv/bin/python -m agent.backtest \
  --data log/ict-silver-bullet-monthly-2026-12-01/calendar-input \
  --split 2026-01-01 --silver-bullet --silver-bullet-profile manfan --cross-leverage 7 \
  --position-tiers log/ict-1x-capacity-2026-12-02/okx-cross-tiers-current.json \
  --mark-4h log/ict-cross10-sweep-2026-12-01/okx-mark-4h.json \
  --initial-equity 10000 --out log/manfan-acceptance
```

## ICT Tide（潮汐）· 已封装的正式策略

`ict-tide` 是本仓库当前唯一推荐上线的封装策略（profile 名 `ict-tide`），在
`structural-stop-10x` 基座上加入月内动态杠杆调度，命名取意「退潮收帆、涨潮满帆」。

### 规则规格（全仓 BTC-USDT-SWAP 永续）

| 层 | 规则 |
| --- | --- |
| 方向 | 上一根完整纽约日线扩张方向（收涨且上半区看多，收跌且下半区看空）；无扩张日用窗口外部流动性 |
| 入场 | 纽约 03:00–04:00 / 10:00–11:00 / 14:00–15:00 窗口内 3 分钟 FVG，位移前 60 分钟内须有已确认流动性的扫荡并收回；限价挂 FVG 中点，Post Only 模拟 |
| 止损 | FVG 前两根保护极值外 1 跳 + 10bps 缓冲，距入场至少 90bps；开仓前已确认的枢轴可作首次收紧参考 |
| 止盈 | 最近未触及流动性（分批 75%/25%），15 分钟确认结构动态收紧止盈止损，反向结构失效提前离场 |
| 杠杆调度 | 全仓基座 10X；月度平仓权益较月初 **−10% → 降至 1X 并当月停止开新仓**（熔断，存量持仓照常管理）；**+20% → 升为 20X**（每次切换记录 `leverage_scaled` 事件） |
| 月度目标 | 开仓 ≥30 次且空仓时月净收益 ≥30% 后当月停止新挂单 |

### 验收结果（OKX BTC-USDT-SWAP，2023-12→2026-11，连续复利，2/5bps 费率）

| 指标 | 数值 |
| --- | --- |
| 平均月收益 | **+38.69%** |
| 月收益中位数 / 最差月 | −12.4% / **−25.4%** |
| 连续复利净收益 | **+1,546.7%**（10,000 → 约 164,670 USDT） |
| 月度粒度最大回撤 | **82.0%**（2024-01 峰值 → 2025-12 谷底） |
| 平均月开仓 | **13.5 次**（熔断月提前停止） |
| 强平核验 | 4H 粒度 4 笔疑似，1 分钟标记价逐分钟复核全部安全（最小盈余 +3.31%） |
| 亏损月/盈利月 | 29 / 7（收益由少数爆发月承担，结构性特征） |

### 已知风险（必须阅读）

1. **费率敏感**：4/8bps 情景下复利 −92.5%。上线前须确认实际手续费 ≤ OKX VIP0 挂牌
   （maker 2bps / taker 5bps，回测基准即此）。
2. **收益右尾集中**：中位数月为负，平均由 20X 段的少数强势月贡献；连续路径在
   2023-12→2026-01 亦为负（−15.6%），盈亏高度集中于 2026 年。
3. **长回撤**：月度粒度最大回撤 82.0%（2024-01 → 2025-12 约 23 个月）。
4. **最差月 −25.4%**：未达到「每月 ≥+15%」的理想下限；该下限在期望 ≈0 的信号上
   被证明不可达（详见 `doc/ict-monthly-target-research.md`）。
5. **小样本右尾**：+1,547% 主要由 2026 年少数月份驱动，样本外表现需实盘小资金验证。

### 复现

```bash
agent/.venv/bin/python -m agent.backtest \
  --data log/ict-silver-bullet-monthly-2026-12-01/calendar-input \
  --split 2026-01-01 --silver-bullet --silver-bullet-profile ict-tide \
  --position-tiers log/ict-1x-capacity-2026-12-02/okx-cross-tiers-current.json \
  --mark-4h log/ict-cross10-sweep-2026-12-01/okx-mark-4h.json \
  --initial-equity 10000 --fixed-equity-months --out <out>
```

## ICT Tide 模拟盘实测 runner

`agent/scripts/ict_tide_paper.py` 把 ICT Tide 接入实时模拟交易：

- 常驻轮询 OKX 已确认 1 分钟线（BTC-USDT-SWAP），驱动常驻 `SilverBulletReplay`
  （`ict-tide` 规则、21 天预热建结构、启用点为启动时刻）；
- 策略事件镜像到 **OKX 模拟盘**（`.env` 的 `OKX_USE_SIMULATED=true`）：入场 Post Only
  限价 + reduce-only 止损触发单；挂单失效/结构止损/目标移动/到时退出时自动撤单与重挂；
- 纸面权益、月度杠杆调度（1X/10X/20X）、`leverage_scaled` 全部留痕
  （`log/ict-tide-paper/{state.json,events.jsonl}`），进程重启按 `last_bar_ms` 增量重放、
  状态确定性重建；
- 信号与模拟成交可逐条对账（事件 → OKX 订单回执）。

```bash
# 试运行（只记录信号，不下单）
agent/.venv/bin/python -m agent.scripts.ict_tide_paper --no-orders
# 正式模拟盘实测（需 .env 模拟盘 API key 且本机 IP 在白名单内）
agent/.venv/bin/python -m agent.scripts.ict_tide_paper --paper-equity 10000
```

## ICT 策略预览接口

`POST /analysis/ict-preview` 用确认后的分钟线运行 BTC-USDT-SWAP 纸面回放。它与命令行的 `--silver-bullet --silver-bullet-profile structural-stop-10x --position-tiers <路径>` 共用策略配置。仓位默认全仓 5×，请求体 `cross_leverage` 可覆盖（命令行用 `--cross-leverage`），入场使用 3 分钟 FVG，动态止盈止损使用 15 分钟确认结构。若某 UTC 月已开仓至少 30 次，且空仓时月净收益达到 30%，当月停止新挂单。接口的成本假设为挂单 2 bps、吃单 5 bps、止损及市价退出滑点 2 bps。它使用请求里的行情和历史资金费，所有执行均在本地模拟。

请求体包含以下字段。

- `start_ms` 是纸面交易开始的 UTC 毫秒时间。此前的分钟线用于预热。至少覆盖前一个完整纽约交易日，外部流动性最长回看 20 天。复核既有回测时使用同一段预热行情。
- `equity_usdt` 是起始纸面权益。价格、费率和合约张数可用十进制字符串传递。
- `instrument` 包含 OKX 的 `instId`、`tickSz`、`lotSz`、`minSz`、`ctVal`、`ctMult`。该入口接收 `BTC-USDT-SWAP`。
- `cross_tiers` 包含全仓档位的 `instFamily`、`maxSz`、`maxLever`、`imr`。按支持 10× 的档位和手续费预留计算可用仓位。
- `candles` 最多包含 60 天连续 1 分钟线，可覆盖完整月份及其预热区间。每行是 `[ts, open, high, low, close, "1"]`，按时间升序。最后一位取自 OKX `confirm` 字段。[OKX 历史 K 线](https://www.okx.com/docs-v5/en/#order-book-trading-market-data-get-candlesticks-history)
- `funding` 可选，每行是 `[ts, rate, mark_price]`。省略时响应的 `funding_input_supplied` 为 `false`，纸面权益只包含所供费率。

`as_of_ms` 是最后一根分钟线的收盘时刻。`active` 为空时没有模拟仓位和挂单，`expiry_due` 表示挂单已到有效期截止时刻。确认结构失效后，`active.scheduled_market_exit` 提供市价退出原因和可执行的下一分钟开盘时间。模拟平仓以该分钟的开盘执行结果为准。`monthly_equity` 返回截至该时点的逐月纸面权益与开仓次数，`monthly_targets` 仅统计完整 UTC 月。`monthly_target_locked` 显示当前 UTC 月的新挂单是否因达标而锁定。长期月度验收另用连续回放及独立标记价保证金核验。

## MCP 工具列表

| 名称 | 说明 |
| --- | --- |
| `get_ticker` | 获取指定交易对实时行情，可按需指定 `bar` 周期 |
| `get_multi_ticker` | 批量获取多个合约/周期的行情快照 |
| `get_instrument_specs` | 查询合约规格（lotSz/minSz/tickSz），确保下单数量满足最小交易单位 |
| `get_account_balance` | 获取账户余额 |
| `get_positions` | 获取持仓信息 |
| `place_order` | 提交交易订单 |
| `cancel_order` | 撤销交易订单 |

`get_ticker(inst_id, bar=None)` 支持将 `bar` 设为 `1m`、`3m`、`5m`、`15m`、`30m`、`1H`、`2H`、`4H`、`6H`、`12H`、`1D`、`2D`、`3D`、`1W` 或 `1M`。若省略该参数则默认使用 `3m`。

`get_multi_ticker({ "requests": [...] })` 接受一个数组，每个元素包含 `inst_id` 以及可选的 `bars` 列表（默认 `["3m"]`）。例如：

```json
{
  "requests": [
    {"inst_id": "BTC-USDT-SWAP", "bars": ["1m", "5m", "1H"]},
    {"inst_id": "ETH-USDT-SWAP"}  // 只需默认 3m 时可省略 bars
  ]
}
```

响应会并发拉取所有组合，返回：

```json
{
  "success": true,
  "data": {
    "results": [
      {"instId": "BTC-USDT-SWAP", "bar": "1m", "ticker": {...}},
      {"instId": "BTC-USDT-SWAP", "bar": "5m", "ticker": {...}},
      {"instId": "ETH-USDT-SWAP", "bar": "3m", "ticker": {...}}
    ]
  }
}
```

若某个子请求失败（例如合约不存在或 `bar` 非法），该项目会被跳过，仅在全部失败时整体抛出错误。

### `get_positions` 调用说明

`get_positions` 与 OKX `/api/v5/account/positions` 对齐，支持以下可选参数：

| 字段 | 描述 |
| --- | --- |
| `inst_type` | 产品类型（如 `SWAP`/`SPOT`），为空则返回所有类型 |
| `inst_id` | 精确的合约 ID（如 `BNB-USDT-SWAP`），用于只拉取某一支仓位 |

LLM 若在特定合约上下文中工作，应显式传入 `inst_id`，以免拉取其它合约的仓位影响推理。

### `place_order` 工具详细说明

`place_order` 对应 OKX `/api/v5/trade/order`，参数完全可选地对齐 OKX REST 规范，FastMCP 通过 Pydantic `PlaceOrderInput` 提供字段说明与 schema：

| 字段 | 描述 | 示例 |
| --- | --- | --- |
| `instId` | 交易产品 ID | `BTC-USDT-SWAP` |
| `tdMode` | 交易模式，`cross`/`isolated`/`cash` | `cross` |
| `side` | 买卖方向，`buy` 表示做多、`sell` 表示做空 | `buy` |
| `posSide` | 持仓方向（`long` 或 `short`），`SWAP` 合约必填 | `long` |
| `ordType` | 订单类型，如 `market`、`limit` | `market` |
| `sz` | 下单张数/数量（字符串） | `0.1` |
| `lever` | 杠杆倍数；传入时工具会先调用 `/account/set-leverage` 将该合约调整到对应倍数 | `5` |
| `px` | 限价单价格，仅限价单需填写 | `106000` |
| `attachAlgoOrds` | 可选一组算法单（如止盈/止损），每个元素需包含 `algoSide`/`algoOrdType`/`triggerPx`/`px`/`ordType` 等字段 | `[{"algoSide":"tp","algoOrdType":"conditional","triggerPx":"108000","px":"108000","ordType":"limit"}]` |
| `reduceOnly` | 是否纯减仓（`true`/`false`） | `false` |

工具 schema 会自动将这些字段暴露给 DeepSeek，LLM 在请求 `place_order` 前应：
1. 先用 `get_positions` 确认当前持仓方向与数量。
2. 决定方向后填写 `side` 与对应 `posSide` (`buy`→`long`、`sell`→`short`)。
3. 附上 `sz`、`tdMode`，若为限价单再提供 `px`。
4. 若需要止盈止损，可手动指定 `attachAlgoOrds`；否则将只是单纯的市价/限价主单。
5. 添加 `reduceOnly: true` 表示只减仓，默认可省略。

示例：

```json
{
  "order": {
    "instId": "BTC-USDT-SWAP",
    "tdMode": "cross",
    "side": "buy",
    "posSide": "long",
    "ordType": "market",
    "sz": "0.1"
  }
}
```

工具通过 FastMCP 自动生成 Schema，函数签名与 Pydantic 模型同时负责参数校验与文档描述。

## HTTP 交互协议

### 前端 ↔ Rust Backend（常规查询）
```
GET /api/account/balance
GET /api/account/positions
GET /api/market/ticker
GET /api/account/orders/open
...
```

### 前端 ↔ Rust Backend ↔ Agent（策略分析）
1. 前端调用 `POST /api/ai/analysis`
2. Rust 转发到 `POST http://agent:8001/analysis/`
3. Agent 完成 DeepSeek 推理与工具调用后返回分析结果

### Agent ↔ OKX API
FastMCP 工具内部直接调用 OKX REST：
- 公共行情接口无需签名
- 账户、交易接口自动添加签名与 `x-simulated-trading: 1`
- 响应统一通过 `wrap_response` 规整为字典

## 快速开始

1. 复制环境变量示例并按需修改（在仓库根目录）：
   ```bash
   cp .env.example .env
   # 填入 DEEPSEEK、OKX 等密钥，日志路径可通过 LOG_FILE 指定
   ```

2. 准备虚拟环境并安装依赖：
   ```bash
   cd agent
   python -m venv .venv
   source .venv/bin/activate  # Windows 使用 .venv\Scripts\activate
   pip install -r requirements.txt
   ```
   若已执行 `nginx/build.sh`，上述步骤已自动完成，可跳过安装环节。

3. 启动 Agent：
   ```bash
   python -m agent.scripts.run_agent
   # 或在已激活虚拟环境下
   uvicorn agent.llm.main:app --reload --host 0.0.0.0 --port 8001
   ```
   默认日志写入仓库根目录 `log/agent.log`，可在 `.env` 中调整。

## 核心模块说明

- `core.config`：基于 `pydantic-settings` 读取配置，支持 `.env` 链式查找与类型校验。  
- `core.logging_config`：structlog 配置，输出到 stdout 与 `log/agent.log`。  
- `core.okx_client`：OKX REST 封装，负责签名、重试与错误处理。  
- `llm.services.deepseek_client`：对 DeepSeek 的封装，内置 `httpx` + `tenacity` 重试。  
- `llm.services.conversation_manager`：内存态会话存储，支持历史截断。  
- `llm.api.analysis`：策略分析入口，协调 LLM 推理与工具调用。  
- `mcp.server`：FastMCP Server 单例，负责工具注册、Schema 缓存与工具执行。  
- `scripts.run_agent`：本地启动脚本，自动复用 `agent/.venv` 并启用热重载。

## 配置说明

常用环境变量（详见 `.env.example`）：

- `DEEPSEEK_API_KEY` / `DEEPSEEK_API_BASE`：大模型密钥与地址  
- `OKX_API_KEY` / `OKX_SECRET_KEY` / `OKX_PASSPHRASE`：OKX 凭证（支持模拟盘）  
- `OKX_BASE_URL`：OKX API 基地址  
- `OKX_USE_SIMULATED`：是否对请求附带 `X-SIMULATED-TRADING: 1`（默认开启，设为 `false` 走实盘）  
- `AGENT_HOST` / `AGENT_PORT`：FastAPI 监听地址  
- `AGENT_BASE_URL`：提供给 Rust 的 Agent 地址（后端读取），必须是完整的 WebSocket URL（例如 `ws://localhost:8001/agent/events/ws`），Rust 会按原样用它与 `/agent/events/ws` 建立连接以接收策略执行后的 `task_result` 事件  
- `LOG_FILE`：日志文件路径，默认 `log/agent.log`

## 测试

```bash
cd agent
python -m venv .venv && source .venv/bin/activate  # 若尚未创建
pip install -r requirements.txt
pytest
```

## 技术栈

- FastAPI / Uvicorn：异步 Web 服务与 OpenAPI 文档  
- FastMCP 2.x：工具注册、Schema 管理与调用链编排  
- httpx：异步 HTTP 客户端  
- structlog：结构化日志  
- Pydantic v2 + pydantic-settings：配置与数据模型  
- tenacity、pytest、ruff、mypy：可靠性与质量保障工具链

## 开发计划

- 丰富工具请求/响应模型，增强错误分类与提示。  
- 引入 Redis 等持久化层，支持对话历史跨实例共享。  
- 建立 CI：`ruff`、`mypy`、异步接口集成测试。  
- 拓展市场分析能力（资金费率、希腊值等）。  
- 评估会话历史持久化方案，完善水平扩展策略。
