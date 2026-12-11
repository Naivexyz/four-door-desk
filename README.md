# channel-signal · 第一版

本地行情与信号面板。程序从币安公开接口拉取行情，计算趋势通道、横盘箱体和常用指标（MACD、EMA、RSI、成交量），在本机网页上展示 K 线、通道和信号。

面板里有两套只读信号：

- **趋势通道内交易信号**：按通道/箱体规则给出的买/卖与诊断标记。
- **四道门机会**：按「定周期 → 看趋势 → 关键位 → 信号」四道门判断，状态分为可交易机会、机会靠近、有分歧、等，并按策略组（G1–G9）展示。

覆盖币安 USDT 计价的加密与传统金融（TradFi）标的，名单在 `config.yaml` 的 `universe` 段。周期为 15 分钟、1 小时、4 小时、日线；合约另有 1 分钟、5 分钟短线层。时间一律按北京时间（Asia/Shanghai）。

默认只提醒，不下单。模拟交易（纸面自动开平仓，`config.yaml` 中 `paper.auto_fill: false`）和自动交易默认关闭。公开行情不需要 API Key。页签「MACD·对照」「均线交叉·对照」「均线压制·对照」中的 MACD、均线交叉、日EMA120 只做对照和质量参考，不单独定方向。

## 怎么打开

1. 安装 Python 3.11（需要 `py` 启动器）。
2. 在项目目录双击 `run.bat`。首次运行会自动创建 `.venv` 并安装依赖。
3. 浏览器打开：

```text
http://127.0.0.1:8765/
```

面板已经在运行时，再双击 `run.bat` 只会打开浏览器，不会启动第二个实例。

其他用法：

```text
run.bat --restart        关闭旧进程并重新启动面板
run.bat --once           只跑一轮扫描
run.bat --reset-ledger   清空本地纸面账本
```

## 主要文件

```text
run.bat            启动脚本
config.yaml        交易对名单、周期、通道/箱体参数、纸面与自动交易开关（不含密钥）
requirements.txt   Python 依赖
src/               服务端：行情拉取、通道/箱体识别、信号、四道门机会层、纸面账本、面板服务
  server.py        本地面板服务（127.0.0.1:8765）
  scan.py          后台扫描
  structure.py     通道与箱体识别
  rules.py         趋势通道内交易信号规则
  opportunity.py   四道门机会层与策略组
web/               面板页面
  index.html       页面结构
  app.js           K 线、标记小箭头与悬停提示、四道门展示
  tiles.js         功能窗布局
  styles.css       样式
  vendor/          lightweight-charts 图表库
  avatar.jpg       左上角 Logo
scripts/           本机看门狗（保持面板运行）
var/               运行时数据目录（密钥、纸面账本、缓存、日志），不随仓库发布
```

## K 线与信号显示

- K 线上的信号只画小箭头，不直接写策略文字。鼠标移到小箭头上，会弹出提示框，显示来源、策略或状态、北京时间和价格。
- 趋势通道内交易信号：买入/做多是 K 线下方的向上箭头，卖出/做空是 K 线上方的向下箭头；诊断「策略同向」也用箭头表示，悬停里注明只是诊断展示。
- 四道门机会画在机会所属的那根 K 线上：
  - 「可交易机会」「机会靠近」：按方向画向上（多）或向下（空）箭头。
  - 「有分歧」「等」：中性圆点，不选边。
- 悬停提示里会注明两套信号方向是否不一致；两套逻辑并存，互不覆盖。
- 右侧有「四道门机会」工作列表，下方有四道门完整列表。

## 2026-12-09 优化记录

7 项优化（2026-12-09 重做并验证通过，commit 见 git log）。默认口径：纸面 500U 保证金 ×3 倍杠杆 → 单笔名义 1500U，本金 1 万 U，只做合约；自动交易默认关闭。

### 1. 回测框架（新增）

- 新增 `src/backtest.py`（`python3 -m src.backtest --symbols BTCUSDT,ETHUSDT,SOLUSDT --intervals 1h,4h --limit 500 --cash 10000`）、`var/backtest_report.md`、`var/backtest_trades_<日期>.csv`、K 线缓存 `data/klines/`。
- 口径：逐根已收盘 K 重放 `evaluate_chart`，status=可交易机会才开仓，成交价=信号根收盘价，同标的同时最多一仓；出场 = 新版硬止损 max(区宽半宽, 1×ATR，封顶入场价 10%，日内高低刺穿触发）+ 完整复用 `_fd_trend_end` + 备用出场 `_fd_backup_exit`；费用 taker 0.05%/边 + 滑点 5bps/边 + 资金费 0.01%/8h（有符号，多付空收）；仓位 500U×3 倍、本金 1 万 U；每系列预热 200 根后重放。
- 本轮实测（BTC/ETH/SOL × 1h/4h 各 500 根）：**46 笔已平（另 2 笔持有），胜率 6.5%，平均 R -0.40，总净盈亏 -400.69 USDT，最大回撤 534.55 USDT，期末权益 9588.36 USDT**；出场：硬止损 31 笔（-734.09U，0 胜）、ATR 追踪止损 5 笔（+397.43U，2 胜，平均 R 3.67）、趋势结束 10 笔（-64.03U）。**策略仍未验证有效，不要据此实盘。**
- 与上一轮（28 笔已平、胜率 14.3%、总净盈亏 -26.90 USDT）有偏差：上一轮的回放口径（预热根数、硬止损触发方式等）没有留档，本轮按上述口径如实重跑，数字以本轮报告与 CSV 为准。
- 数据限制：本机 fapi 与 api.binance.com 均 451，唯一可用源是 data-api.binance.vision 现货归档，回测用现货 K 线作永续价格代理，资金费按默认费率计提、未用真实费率。ATR 来源差异未消除：回测用 opportunity._atr（截尾均值）算入场 ATR，纸面信号用信号 extras["atr"]。

### 2. 多策略共振死代码

- `src/strategies.py`：EMA9/26 交叉升为第二方向投票者（带 EMA200 趋势过滤；没选 MACD——假信号多，也没选高一级通道方向——共振判定只拿到本周期一张图）。`DIRECTION_STRATEGY_IDS = ("channel_local", "ema_cross")`，`REFERENCE_STRATEGY_IDS` 只剩 `("macd_cross", "ema120_daily")`；`evaluate_confluence` 返回结构不变，共振仍要求同向票 ≥2 且多于反向票。

### 3. 止损太紧

- `src/paper_sim.py`：止损距离 = max(区宽半宽, 1×ATR)，`STOP_ATR_MULT = 1.0`，10% 封顶保留；`_stop_level`/`_hard_stop_hit` 加 `atr=None` 参数（无 ATR 回退旧口径）。`src/ledger.py` 实时硬止损 `_stop_price`/`check_hard_stops_live` 对齐同一公式（注释指向 `paper_sim._stop_distance` 为 canonical 定义，ledger 不反向 import 该函数）。
- ATR 穿透链：`collect_four_door_tradeables` 现算 entry_atr → `plan_four_door` 写信号 extras → 持仓 `entry_atr`（经 `_stamp_entry` 落盘）。如实说明：这是入场时刻 ATR，不是当前 ATR（实时轮询无 K 线可算当前 ATR）；改动前已开的老仓无 entry_atr，回退仅区宽半宽。
- 账本核对已完成（用户 Windows 电脑上的 `var/paper_ledger.json`，快照 2026-12-09 08:14，模拟自 2026-12-08 20:05 运行约 12 小时）：已平仓 122 笔，胜 4 负 118（胜率 3.3%），合计 -789.83 USDT；硬止损平仓 46 笔，占已平仓 37.7%（合计 -335.39 USDT，平均 -7.29 USDT/笔，最亏一笔 STRK 1h -25.12 USDT）；持仓中位仅 8.3 分钟，71% 不到 15 分钟、85% 不到 30 分钟。数据支持"旧口径（仅区宽半宽）止损偏紧"。但同时必须如实写：**非硬止损平仓 76 笔也亏了 -454.44 USDT，总胜率仅 3.3%，只放宽止损救不回策略**，回测的负结论（46 笔、-400.69 USDT）与实盘行为一致。不要把账本数字读成"放宽止损后就能赚钱"的证据。另：权益快照时 9,968.64 USDT（最大回撤 3.35%，手续费 178.62 USDT）；cash 字段 -15,586.67 USDT 是记账口径（开仓按全额名义扣现金），权益为准；在手 17 仓、保证金 8,497.85 USDT、名义约 24,813 USDT（未超 30,000U 容量）；跳过记录 1103 条（占 79%），多为名义低于 5 USDT 下限或现金/保证金不足。

### 4. 仓位上限（杠杆可配，由杠杆推导）

- 杠杆改成配置项，不写死 3X：`paper.leverage`（默认 3，纸面用）与 `autotrade.leverage`（默认 3，实盘用），可改 5/10，改配置即生效，不用改代码。
- 上限由杠杆推导（`src/paper_sim.py:_fd_position_caps`）：`max_concurrent_positions` 默认 = 本金 / 单笔保证金（1 万 / 500 = 20 仓）；`max_total_notional_usdt` 默认 = 仓数 × 单笔保证金 × `paper.leverage`（3X 时 20×500×3 = 30000U；改 5X 自动变 50000U，10X 变 100000U）。config 里这两个键未填则按公式推导，用户也可以显式填一个更紧的数覆盖。
- `plan_four_door` 按 `_fd_row_rank` 排序只开最好的（质量备注数 ↓、门 4 命中形态数 ↓、标的/周期/bar_time/方向 ↑）；被上限拦下的机会不生成 Decision、不写流水、不贴"现金不足/保证金不足"标签（那两个文案会把信号 K 永久作废；上限拦下只是本轮不开）。
- 风险提示（用户已知）：20 仓满杠杆时保证金占满本金，缓冲为零，新信号仍可能被保证金卡住。

### 5. 出场死拿（备用出场）

- 新增 `_fd_backup_exit`，只在 `_fd_trend_end` 非 exit 时触发：(a) ATR 追踪止损默认 2.0 倍（极值存持仓 `fd_trail_extreme`）；(b) 高一级连续 unknown 默认 3 根平（`fd_unknown_bars` 计数）。字段随持仓经 `ledger.save()` 整 dict 落盘，重启不丢（冒烟测试已验证 save/load roundtrip）。config 键：`paper.four_door_exit.trailing_atr_mult: 2.0`、`no_channel_bars: 3`。
- 根因 bug 已修：`_fd_tf_view` 以前只选"包含收盘价"的通道，where 恒为 inside，`_fd_trend_end` 的 exit/conflict 实际不可达；现改为都不含收盘时取主通道（无主通道取离收盘最近的次级通道）比出 below/above。冒烟测试验证：4h 跌破下轨 → exit，4h 跌破 + 1d 未跌破 → conflict，轨内 → hold。

### 6. 纸面实盘仓位差

- `config.yaml` 加 `paper.align_with_live: false`（默认不变，未静默改变正在跑的纸面规模，仍是 500U×3 倍）。`src/ledger.py`：align=true 时单笔保证金改写为 `autotrade.max_notional_usdt / autotrade.leverage`（默认 50U/3 ≈ 16.67U；实盘杠杆改 5X 则为 10U）。
- `sim_snapshot_fields` 永远并排显示纸面单笔名义 vs 实盘上限 + 不一致警告（默认"paper_notional 1500U vs live 50U，纸面是实盘的 30.0 倍"；align=true 时"已按实盘对齐：50U = 50U"；杠杆倍数取配置值，不写死）。

### 7. 小修

- (a) `config.yaml` 新增 `opportunity.atr_mults`：fake_break 0.02、near_level 0.05、retest_tolerance 0.1、far_from_level 0.25、pivot_near 0.35、pivot_below 0.15、fake_break_geom 0.05（全部 = 改动前字面值）；`src/opportunity.py` 新增 `ATR_MULTS_DEFAULT`/`_atr_mults()`/`set_atr_mults()`/`apply_config()`，`_detect_2b`/`_detect_sb`/`_detect_bpb`/`_detect_isolated_pivot_twice`/`_detect_2b_geometry` 全部改走 config（`server.py`/`main.py` 启动时调 `apply_config`）。未动：door_level 的 half = min(0.35*atr, 0.015*price)、海龟汤与斐波那契二次测试。
- (b) `REPORT_AT` 写死值只保留作回退；`_apply_signals_unlocked` 每轮扫描把 `sim_report_at` 写成当下时间（Asia/Shanghai）。
- (c) `plan()` 旧注释修正为"1m 既不开仓也不参与平仓判断（含硬止损）"。
- (d) 新增 `scripts/refresh_universe.py`；`config.yaml` 新增 `universe_filters`（min_quote_volume_usdt: 1000000、top_n_crypto: 30、top_n_tradfi: 30、pinned: SOXL/XAU/SNDK/SKHYNIX/SKHY）。默认 dry-run 只打印；`--write` 写前备份 `config.yaml.bak.时间戳`，只手术替换 `universe:` 段。网络：先试 api.binance.com（451）自动 fallback 到 data-api.binance.vision（实测 200）；合约 fapi 本机 451，tradfi 段原样保留并警告；新标的 markets 只写 `[spot]`（合约市场待核实，不写假数据）。2026-12-09 dry-run 实测：crypto 30→30（新增 10、移出 10），代币化 TradFi（NVDAB/SOXLB 等）与稳定币（另含实测 ≈$1 的 RLUSD/RWUSD/U）及黄金代币（XAUT/PAXG，与 tradfi XAU 重复）均已排除；`--write` 已在副本上验证通过（备份生成、仅 universe 段被替换、YAML 仍可解析）。

验证：`python3 tests/test_paper_sim_smoke.py` 12 passed, 0 failed；`import src.paper_sim, src.ledger, src.opportunity, src.backtest, src.strategies` 全过；回测重跑数字与报告文件、CSV 逐笔清单一致；`scripts/refresh_universe.py --dry-run` 能正常输出。每周刷新用法：`python3 scripts/refresh_universe.py --dry-run` 先看，确认后再加 `--write`。

### 2026-12-09 补充：面板改杠杆

- 面板「API / 自动交易」设置抽屉新增两个数字框：纸面杠杆、实盘杠杆，直接输入 1–10 的整数（前端与后端都夹紧到 1–10 倍，非法值回退默认 3）。
- 后端 `POST /api/settings` 接受 `paper_leverage` / `autotrade_leverage`，`src/secrets_store.py:save_leverage_config` 手术式改写 `config.yaml` 的 `paper.leverage` / `autotrade.leverage` 两行（保留注释与其它内容，写前备份 `config.yaml.bak.时间戳`），同时同步内存 `state.cfg` 与当前账本杠杆，下一轮扫描重载账本即生效，不用重启面板。
- 只对新开仓生效，在手仓位保持进场杠杆；名义上限随杠杆自动推导（见第 4 项公式）。
- 测试：`python3 tests/test_panel_leverage.py` 4 passed, 0 failed（夹紧、写回 roundtrip、5X/10X 派生上限、public_status 回显）。

### 2026-12-09 补充：砍 1m/5m 短线层、入场K须收盘确认

- 账本诊断（2026-12-09 20:05 快照，模拟自 12-08 07:25）：累计已平 217 笔 -1,287.54 USDT，权益 9,651.29，最大回撤 4.94%；分周期全亏（5m 113 笔 -500.89、15m 77 笔 -432.54、1h 21 笔 -235.91、4h 6 笔全亏；1m 上 40 笔平仓 0 胜）；入场形态（海龟汤/顶分型/底分型/W底/2B/双十字星/吞没/三鸦）全亏；不少入场记录写着“信号K·待确认”。
- 根因：`door_signal` 里 `_entry_k_confirm` 的结果只作展示（注释写明“不单独改 found”），未确认的入场K仍可开仓。另已核实：`_entry_k_confirm` 用的本就是已收盘 K（`_closed_candles` 已剔除形成中 K，`scan._one_job` 也先去形成 K 再评估），问题不在形成中 K，在确认条件不作门槛。
- 修复 1：`config.yaml` 的 `scan.scalp_intervals` 由 `[1m, 5m]` 置空，扫描不再生成 1m/5m 任务；`evaluate_chart` 把 1m 的降级扩展到 5m（此前“5m 多单样本尚可且盈利”的判断已被新账本推翻），双重保险。15m/1h/4h/1d 不动。
- 修复 2：`door_signal` 里入场K未确认（`ek` 存在且 `ok` 为 False）时 `found=False`，状态停在“机会靠近”，只展示、不开仓；收盘确认（收盘突破信号K极值）后才放行。
- 测试：新增 `tests/test_entry_k_confirm.py` 6 passed（确认/待确认两种入场K、`door_signal` 门槛、形成中 K 被剔除且不改变决策、`scalp_intervals` 为空、扫描任务无 1m/5m）；冒烟测试 12 passed；面板杠杆测试 4 passed。
- 回测对比（BTC/ETH/SOL × 各 500 根，现货 K 作价格代理，同口径）：1h/4h 信号 48→38、已平 46→36、胜率 6.5%→13.9%、平均 R -0.40→-0.46、净亏 -400.69→-234.54 USDT、最大回撤 534.55→380.45；15m 信号 70→42、已平 69→41、胜率 36.2%→43.9%、平均 R -0.23→-0.07、净亏 -180.06→-34.20、最大回撤 204.60→76.09；5m 信号 52→0、已平 49→0、净亏 -205.39→0.00。**结论：三组仍亏，策略仍未验证有效，不要据此实盘。**回测能体现入场K门槛（每根重放的收盘 K 就是入场K），形成中 K 的剔除由单测验证。

## 2026-12-11 优化记录：长样本回测框架、三重滤网与对比验证

对照 Google Drive「Joy讲交易」系列资料（《三重滤网01/02/03》《三重滤网指标测试训练》《千盘试炼352/381》），补齐此前缺失的长历史回测能力与三重滤网策略，并在 3 年样本上同口径对比四道门与三重滤网：

1. **长历史 K 线拉取与缓存**（`src/history.py`）：按 `data-api.binance.vision` 分页拉取多年 K 线，本地原子缓存至 `data/history/`（不入库）。用法：`python -m src.history --symbols BTCUSDT,ETHUSDT,SOLUSDT --intervals 1h,4h,1d --days 1095`。
2. **通用撮合与统计引擎**（`src/bt_engine.py`）：与具体策略解耦，统一处理滑点、双边 taker 费用、有符号资金费、同根止损止盈保守判负、跳空按开盘成交；支持「以损定仓（每笔风险 1%）」与「固定名义」两种仓位模式，以及 70%/30% 样本内/样本外切分、盈亏因子 PF、按周期/标的/方向/年份/位置标签拆分。
3. **三重滤网策略模块**（`src/triple_screen.py`）：按资料七步口诀完整实现（MA40/MA160 定方向 → MA10/MA40 交叉切笔等回踩 → 二买/三买位置与不破 MA160 → MACD 在 40 线下方金叉提醒 → 回调根数 ≥ 前笔 1/3 时间关 → 实体收盘站上 MA40 扣扳机 → 结构外止损 + 2R 目标），做空镜像，单次正向扫描无前视。
4. **3 年长样本多进程对比回测**（`src/backtest_compare.py`，输出 `var/backtest_compare.md`）：BTCUSDT / ETHUSDT / SOLUSDT × 1h / 4h，区间 `2023-12-12 → 2026-12-11`（1095 天），样本内/外切分 `2026-01-17`：
   - **A 四道门·原版**（固定 1500U、原出场）：2252 笔，胜率 25.5%，平均 R `-0.161`，PF `0.77`，样本外 `-0.206`（699 笔）。
   - **B 四道门·2R+以损定仓**：2558 笔，胜率 31.7%，平均 R `-0.185`，PF `0.76`，样本外 `-0.232`（755 笔）。
   - **C 四道门·B+三重滤网方向过滤**：1849 笔（过滤 709 笔逆势单），胜率 32.4%，平均 R `-0.162`，PF `0.79`，样本外 `-0.198`（534 笔）。
   - **D 三重滤网**（资料默认参数，未调参）：115 笔，胜率 31.3%，平均 R `-0.116`，PF `0.84`，最大回撤 17.8%，样本外 `-0.130`（35 笔）；其中 4h 周期 24 笔胜率 33.3%、平均 R `-0.032`、PF `0.95`（扩展至 6 标的 4h 46 笔平均 R `+0.021`）。
5. **结论与边界**：四组策略在 3 年 1h+4h 样本外均为负期望，均尚未验证有效；因此**未接入自动开仓与实盘**（`autotrade` 继续默认关闭，纸面账本未改写）。三重滤网显著降低了交易频率与回撤、PF 最高，但仍需进一步解决短周期费用侵蚀与入场过滤问题后再考虑实盘。
6. **测试**：新增 `tests/test_triple_screen.py`（5 passed：2R 止盈/以损定仓、同根保守止损、做空与样本内外切分、趋势方向、无前视验证）；全套测试共 27 passed, 0 failed。

### 2026-12-11 补充：美股 / RWA AI 智能交易策略（双动量 + Walk-Forward AI 多因子 + 顺势回调 RSI-2）

针对用户转向美股/大宗 RWA 资产（`SPY/QQQ/NVDA/AMD/TSLA/GOOGL/MU/INTC/MSTR/COIN/SOXL/TQQQ/XAU/XAG/CL`），构建并验证了三套专门面向美股 RWA 特征（长期正向漂移 + 短期均值回归 + 跨资产动量轮动）的严格无前视策略：

- **数据拉取**：`src/rwa_history.py`（Yahoo Finance 复权 5 年日线 / 2 年小时线，消除拆股失真，缓存至 `data/history_rwa/`）。
- **策略模块**：`src/rwa_strategies.py`，包含：
  1. `rwa_pullback_rsi2`（美股顺势回调均值回归：`Close > MA160` + `RSI(2) < 10` 回踩 + 站上 `MA5` 止盈 + `2.5×ATR` 硬止损 + 以损定仓 1%）；
  2. `rwa_dual_momentum`（双动量 + 波动率目标轮动：绝对动量门控避熊 + Top 4 相对动量 + 波动率倒数加权）；
  3. `rwa_ai_multifactor`（Walk-Forward AI 多因子打分：10 维横截面标准化特征，纯 numpy 滚动岭回归 Ridge，仅用已兑现标签训练，输出 0–100 AI 评分）。
- **5 年严格样本内外回测**（`python -m src.rwa_backtest`，详见 `var/rwa_backtest_report.md`，评估区间 `2022-08 → 2026-12`，样本内/外切分 `2025-03-21`）：
  - **美股顺势回调 RSI-2（456 笔）**：现货口径胜率 **68.6%**、PF **1.58**、最大回撤 **7.9%**（样本外 179 笔胜率 **69.3%**、PF **1.67**、回撤 **5.1%**）；即使按币安 RWA 永续含年化 ~11% 资金费口径，样本外 179 笔仍达胜率 **68.2%**、PF **1.56**、回撤 **5.4%**。
  - **双动量 + 波动率目标**：现货口径全样本 `+92.2%`（年化 `+16.4%` vs SPY `+13.6%`），样本外年化 **`+22.7%`**（夏普 `1.02`，平均仓位 `64%`）；与 AI 多因子等权融合后全样本夏普提升至 **`0.92`**（高于 SPY `0.86`），并在 2022 与 2026 年底下跌中自动降仓/空仓避险。
- **面板只读接口**：`src/server.py` 新增 `GET /api/rwa_ai`（支持 `?refresh=1`），返回最新美股/RWA AI 评分、融合推荐权重及 RSI-2 回调买点状态；默认只读展示，不自动下单。
- **测试**：新增 `tests/test_rwa_strategies.py`（4 passed：三套策略严格无前视、熊市自动空仓、费用扣除与实时接口验证）。

## 本机数据

密钥保存在本机 `var/secrets.yaml`，由面板「API / 自动交易」写入，不在仓库中。纸面账本 `var/paper_ledger.json`、K 线离线缓存 `var/kline_seed/`、日志等运行时文件同样只在本机生成。