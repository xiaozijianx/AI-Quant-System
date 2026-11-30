# PA 复刻一致性：差异登记表（S0 修复 + S1 对照结果）

> 配套文档：`docs/PA复刻一致性审核.md`（问题清单）、`docs/价格行为分析页面实施方案.md`（实现细节）。
> 本文回答一个问题：**这个复制品和上游 PA_Agent 到底哪儿一样、哪儿不一样、每处不一样是否说得清**。

---

## 一、结论

1. 代码层：`services/pa_analysis/vendor/pa_agent` 与上游 `pa_agent` 逐文件哈希比对，**83 个文件完全一致，7 个有补丁，48 个未复制（全部是 GUI / 演示 / 通知），2 个为本地新增**。没有"悄悄改逻辑"的文件。
2. 提示词层：同一份 60 根日 K 帧分别喂给上游装配器与本地装配器，**system prompt 逐字相同（24,818 字符）**；user prompt 去掉本地注入的「A 股数据口径」块（681 字符 / 16 行）与 K 线表的「状态」列后，**正文逐行一致，K 线表 120 行逐单元格一致**。
3. 运行层：带 `snapshot_id` 的真实分析跑通，`start.frozen=true`，结果与冻结前一致（spike / bullish / proceed，终态 wait）。
4. 剩余偏离只剩两类且都登记在案：**A 股数据适配**（4 项）与**宿主集成**（模型配置 / 传输 / 存储）。业务逻辑零改动。

---

## 二、S0：先修掉自己的错，再谈复刻

| 编号 | 问题 | 修改前 | 修改后 | 验证 |
|---|---|---|---|---|
| A1 | 交易取向枚举错位 | 页面下发 `very_aggressive`，上游 `normalize_stance` 静默映射成 `conservative`——选「极度激进」（该档硬性禁止输出"不下单"）实际得到最保守档 | `provider.py` 新增 `_normalize_stance_strict()`，只认 `conservative/balanced/aggressive/extreme_aggressive`（含中文四档），非法值直接抛 `ValueError` 并列出可选值 | `very_aggressive` 被拒；`extreme_aggressive` 生效；页面四档全部通过 |
| A2 | 图表与模型看的不是同一份 K 线 | 拉图与分析各建一帧（都 `refresh=True`），记录不可复现 | 新增 `snapshot_id`（标的+周期+根数+最新一根 `ts_open`/`close` 的 sha1 前 16 位）；`/frame` 登记快照，`/stream` 必须带回该 id 复用同一帧；未命中才重建并推 `warn` 事件 | `/frame` 连续调用 id 稳定；`/stream?snapshot_id=...` 返回 `frozen=true`；前端改代码/周期后指纹自动失效 |
| B1 | 校验重试次数被收紧 | `retry_max=2` | `retry_max=3`（= 上游默认） | `build_settings()` 实测输出 3 |
| B2 | 截断修复被关闭 | `disable_truncation_repair=True` | `False`（= 上游默认） | 同上 |
| B3 | 经验库默认注入 3 条 / 未来预期默认开 | `experience_max_entries=3`、`enable_next_bar_prediction=True` | 均为上游默认 `0` / `False` | `build_settings()` 实测 0 / False |

> B3 的取舍：严格一致优先。经验库要启用属于产品决策（见优化方案 P1），届时显式打开并单独登记，而不是在复刻阶段偷开。
> `max_output_tokens` 保留宿主值 128000（上游按网关给 393216）——它是生成上限不是生成目标，实际输出约 1.3 万 token；截断修复已随 B2 恢复。

---

## 三、S1：语义等价性证据

### 3.1 代码树逐文件哈希

上游 `third_party/智能体项目/PA_Agent6.24（激进但机会多）/PA_Agent/pa_agent` vs 本地 `services/pa_analysis/vendor/pa_agent`（忽略 `__pycache__`）：

| 状态 | 数量 | 说明 |
|---|---|---|
| 完全一致 | 83 | 全部 `ai/`、`orchestrator/`、`records/`、`indicators/` 业务逻辑 |
| 有补丁 | 7 | 见下表 |
| 未复制 | 48 | `gui/` 40 + `demo/` 3 + `notify/` 3 + `main.py` + `app_context.py` |
| 本地新增 | 2 | `ai/ashare_flags.py`（涨跌停判定）、`util/qtcompat.py`（去 PyQt 依赖） |

补丁行数（`Compare-Object` 统计，`+` 新增 / `-` 删除）：

| 文件 | 行数 | 用途 |
|---|---|---|
| `ai/prompt_assembler.py` | +41 / −4 | 注入「A 股数据口径」块（681 字符 / 16 行）；K 线表新增「状态」列 |
| `config/paths.py` | +18 / −3 | 提示词/记录/经验目录改指到 `services/pa_analysis/` |
| `ai/deepseek_client.py` | +11 / −0 | 支持 `extra_headers`（opencode 需 `x-opencode-session`）与 `max_output_tokens` 覆盖 |
| `config/settings.py` | +4 / −0 | 增加上述两个字段 |
| `util/event_bus.py` | 1 行替换 | `PyQt6.QtCore` → `util.qtcompat` |
| `ai/session_ledger.py` | 1 行替换 | 同上 |
| `data/refresh_loop.py` | 1 行替换 | 同上 |

### 3.2 装配器对照跑

同一份 60 根日 K 帧（`600519.SH`，含 EMA20/ATR14）分别交给上游与本地的 `PromptAssembler.build_stage1()`：

| 指标 | 结果 |
|---|---|
| system prompt | **逐字相同**（24,818 字符） |
| user prompt 长度 | 上游 77,768 / 本地 79,131 |
| 差异来源 1 | 「A 股数据口径」块 681 字符 / 16 行（本地新增） |
| 差异来源 2 | K 线表「状态」列（每行 1 格，120 行） |
| 去掉上述两处后 | **正文逐行一致；K 线表 120 行逐单元格一致**（仅表格分隔线因列宽不同） |

复现：`_s1_prompt_dump.py up|mine <out.json>` → `_s1_check.py`（脚本为一次性校验工具，结果见本节，跑完即删）。

### 3.2b stage2 装配对照（链式 / 非链式两种布局）

`build_stage2_continuation()` 是纯函数，喂 3 条真实记录（`600519.SH` 两条、`000995.SZ` 一条，均含 `stage1_messages` 与 `stage1_diagnosis`），上游与本地方各装配一次：

| 布局 | 结果 |
|---|---|
| `use_prefix_chain=True`（生产路径：deepseek 直连走链式） | **roles / 各消息长度 / 正文逐字全等**，3/3 条一致 |
| `use_prefix_chain=False`（OpenClaw 类 agent 通道才走） | 差异仅两处已知项：+681 字符口径块、K 线表多 1 列状态；**去掉两处后逐行、逐单元格一致**（仅表格分隔线宽度不同） |

同时补跑 `route_strategy_files()` 双跑 diff：9 种 `cycle_position` × 3 方向 + 1 个七形态组合共 **28 个用例，identical=28、diff=0**。

### 3.3 运行时回归

`GET /api/pa-analysis/stream?symbol=600519.SH&timeframe=1d&bars=60&stance=balanced&snapshot_id=5802f3b4befecad4`（真实模型调用）：

- 事件计数 `start×1 frame×1 event×5 reasoning×2478 content×1521 result×1 done×1`，耗时 157.5s，无 `warn` / `error`；
- `start.frozen=true`，`snapshot_id` 与 `/frame` 返回一致；
- 诊断 `cycle_position=spike`、`direction=bullish`、`gate_result=proceed`、`diagnosis_confidence=78`；
- 决策 `order_type=不下单`、`terminal=wait`、`trade_confidence=62`；
- 用量 `input 163,404 / cached 57,088 / output 12,654`。

### 3.4 快照未命中的 `warn` 路径（stub 无模型调用）

用假 `PARunner` 替换 `web.PARunner`，进程内起 uvicorn 走真实 HTTP + SSE，两个场景各跑一遍：

| 场景 | 事件序列 | 关键断言 |
|---|---|---|
| `snapshot_id` 不存在 | `start → warn → frame → event×2 → reasoning → content → result → done` | `start.frozen=false`、出现 `warn`、不报 `error` |
| `snapshot_id` 命中 | `start → frame → event×2 → reasoning → content → result → done` | `start.frozen=true`、`start.snapshot_id` 与 `/frame` 一致、无 `warn` |

6 项断言全部 PASS，退出码 0。证明"图表与模型看到的必须是同一份 K 线"这条不只在正常路径成立，降级路径也会显式告知用户。

---

## 四、差异登记表

### A. 缺陷修复（修的是我们自己的移植错误，与上游无关）

见第二节 A1 / A2 / B1 / B2 / B3。

### A2. 上游流式解析缺陷（2026-11-05 发现并修复）

`vendor/pa_agent/ai/deepseek_client.py::stream_chat` 的累加分支原本是：

```python
if r:                    # reasoning_content
    reasoning_content += r
elif delta.content:      # ← 上游写法
    content += delta.content
```

思考结束、正文开始的交界 chunk **同时携带** `reasoning_content` 与 `content`，`elif` 会把这一块正文整段丢掉。
表现为模型回复**开头被吃掉**（JSON 少 `{` 或缺前几个字段），进而 schema 校验失败 → 定向重试 → 每次重试再丢一次。

| | 修复前 | 修复后 |
|---|---|---|
| `603131.SH` 1d as_of=2026-10-30 | `Stage1Retry×1 + Stage2Retry×3`，input 599,733，决策信心 38 | 0 次重试，131s，input 186,272（缓存 62%），信心 74 |
| `600584.SH` 1h | 3 次重试后 `Stage1Failed`（category b） | 0 次重试，159.6s，input 157,028（缓存 73%） |

**这是「上游代码本身有 bug」，不属于移植偏差**——上游用 DeepSeek 官方接口（思考内容与正文严格分阶段）时不会触发，
接到会把两者混在同一 chunk 返回的网关时才暴露。已在文件内注释「本地补丁」。

### B. A 股数据适配（上游按 5 分钟期货设计，本系统是 A 股日线/60 分钟）

| 项 | 上游行为 | 本地行为 | 依据 |
|---|---|---|---|
| 时间戳语义 | `format_epoch_for_display()` 按 UTC 墙钟打印 | 交易日按 UTC 零点存放，图表与分析同口径 | 否则日线显示成"前一天 16:00"，跨周末出现周日 |
| 周期集合 | `1h / 4h / 1d`（4h 由 60 分钟重采样） | 只保留 `1d / 1h` | A 股每天仅 4 小时，重采样后 4h 一天一根，请求 60 根只得 32 根 |
| 涨跌停 / 一字板 | 无概念（期货无涨跌停） | `ai/ashare_flags.py` 判 `涨停/跌停/一字涨停/一字跌停`，K 线表新增「状态」列 | 一字板 O=H=L=C，上游几何特征判成 `flat`+`bull_gap`，模型会读成"十字星+跳空"，丢失"封死无成交" |
| 时间与报价口径 | 提示词假设 5 分钟、`2小时=24根`、`1 tick`、点差 | 注入「A 股数据口径」块：一根=一交易日 / 60 分钟一根=1 小时 / 24 根=24 个交易日 / 1 tick=0.01 元 / 涨跌停 10%-20%-30% / T+1 / 成交量单位手 | 29 个提示词 txt 里 `收盘`172 次、`2小时`24根 的写法确证 5 分钟假设 |

### C. 宿主集成（不改变业务逻辑）

| 项 | 说明 |
|---|---|
| 模型配置 | 复用 `agent/provider_settings.py` 的默认 provider（alias `deepseek-v4.1` / `opencode`），不再读上游 `config.json` |
| 传输头 | opencode 网关注入 `x-opencode-session`（缺它直接 400 `MissingSessionID`） |
| 去 Qt | `util/qtcompat.py` 提供 `Signal/pyqtSignal/QObject/QThread`，三个文件各换 1 行导入 |
| 目录 | `config/paths.py` 指向 `services/pa_analysis/{prompts,records,experience}` |
| 记录 | 仍用上游 `PendingWriter.save_full()`（JSON 全量落盘），页面按 `record_to_view()` 映射展示 |
| 交互 | PyQt 六标签 → Web 五标签（实时/诊断/决策/决策树/记录），SSE 推送思考流 |

### D. 未复刻（有意）

| 项 | 原因 |
|---|---|
| GUI 40 个文件 | 用 Web 页面替代，不移植 Qt |
| 演示模式 / 决策树动画 / 通知（飞书、pushplus） | 与当前"页面内分析"目标无关，属 P2 产品化范畴 |

> 「增量分析」「原始 / 调试 tab」「等待收盘」原先也记在这里，2026-11-05 复核后
> 移到下方 F 类（复刻欠账，需要补），因为它们不是"有意不做"，而是"还没做"。

### F. 复刻欠账（2026-11-05 复核，待补）

完整清单与排期见《PA复刻完整性审核-2026-11-05.md》第 4 节。要点：

| 编号 | 欠账 | 状态 |
|---|---|---|
| C1 | 增量分析语义（自动 + 强制 + 阈值可配） | ✅ 已修（见 H 节） |
| C2 | 默认根数 100 → 150/240 | ✅ 已修（见 H 节） |
| C3 | 「原始」tab（阶段一/二 prompt + 原始响应） | ✅ 2026-11-05（见 H 节） |
| C4 | 「调试」tab（策略文件列表 / 经验库条目数） | ✅ 2026-11-05（见 H 节） |
| C11 | 决策 tab 缺交易者方程（R:R / 胜率 / 是否通过） | ✅ 2026-11-05（见 H 节） |
| C5 | 「未来走势预期」tab（上游默认关闭） | ✅ 2026-11-05（见 H 节） |
| C12 | 实时 tab 缺 token 进度条阈值色 + 重发上一条 | ✅ 2026-11-05（见 H 节） |
| C8 | 等待 K 线收盘后分析 | ✅ 2026-11-05（见 H3 节） |
| C7 | 分析后自由对话（`free_chat.py` 已 vendored 未接） | ✅ 2026-11-05（见 H5 节） |
| C6 | 决策树可视化（上游 PyQt 自绘 1215 行） | ✅ 2026-11-09（见 H9 节；Web 版属重画，非移植） |
| C9 | 演示模式 | ✅ 已修（见 H6 节） |
| C10 | 通知（飞书 / PushPlus） | ✅ 已修（见 H6 节） |

### H. 2026-11-05 复刻完整性修复

| 项 | 上游 | 修复前（我们） | 修复后 |
|---|---|---|---|
| 增量触发 | 新增 ≤ `general.incremental_max_new_bars`（默认 10，0=关）时「提交分析」自动增量；「增量分析」按钮无视阈值 | 只有一个手动勾选框 | `mode=auto/force/full`，两个按钮 + 「自动增量阈值」输入框 |
| 增量阈值 | 设置项可配，默认 10 | 写死 `max(10, 窗口 30%)` | 用上游阈值，0=关闭；`auto` 超阈值静默走全量，只有 `force` 才提示 |
| 默认根数 | `analysis_bar_count = 100`（全周期） | `1d/1h=150, 15m=240` | 全部 100 |

代码位置：`runner.normalize_mode()` / `_resolve_incremental()` / `incremental_status()`、
`web.py` 的 `mode` + `incremental_threshold`、`routes/pa_analysis` 的 `inc_threshold`。

真实验证（2026-11-05 17:00，600519.SH 1d 100 根，`mode=auto`）：
`applied=true, new_bars=1, base=2026-11-05_14-11-26`，105.5s，
input 214,374 / cached 129,408（60%）/ output 15,299。

### H2. 2026-11-05 五项展示欠账补齐（C3 / C4 / C11 / C5 / C12）

页面 tab 由 5 个补齐为 8 个：实时 / 诊断 / 决策 / 决策树 / **未来走势** / **原始** / **调试** / 记录
（上游为 7 个：实时 / 决策树 / 决策树可视化 / 决策 / 未来走势预期 / 原始 / 调试；
`诊断`、`记录` 是宿主形态，`决策树可视化` 仍欠账 C6）。

| 项 | 实现 | 验证 |
|---|---|---|
| C11 交易者方程 | `runner._trader_equation()` 服务端算 risk / reward1 / rr / rr_tp2 / consistent / passed；TP1 参与方程、TP2 只展示 | 600519 1d：entry 1422 / sl 1412 / TP1 1435.1 → 1.31R，通过 |
| C3 原始 tab | 复用 `/records/{id}` 的 `raw`；`record_to_view` 增 `record_id`（dict 兜底） | 实测 `raw` 返回 13 个键含 `stage1_messages` / `stage1_response` |
| C4 调试 tab | `_prompt_files()` 走模块级 `stage1_prompt_txt_files()` / `stage2_prompt_txt_files()` | 阶段一 4 个、阶段二 16–18 个（随路由变化） |
| C5 未来走势 | 视图透出 `next_cycle_prediction`（8 档概率条）；`next_bar_prediction` 上游默认关，无数据时说明 | 本轮 3 条记录均有 `next_cycle_prediction`，`next_bar_prediction` 均为 null |
| C12 token 条 + 重发 | `tokenPct/tokenColor/tokenTextClass` 按 `context_window`，80%/95% 变色；重发 = `start('full')` | 真实 SSE 118.5s，进度条与「重发上一条」绑定无报错 |

踩坑记录：`stage1_prompt_txt_files` / `stage2_prompt_txt_files` 是**模块级函数**，不是
`PromptAssembler` 的方法；`_build_basename` 只接受 `AnalysisRecord`，传 dict 会得到空串（已加兜底）。

### H3. 2026-11-05 C8「等待 K 线收盘」补齐

上游语义（`gui/main_window.py:2068 _arm_wait_for_bar_close` / `:2029 _check_pending_bar_close`）：
**取当前未收盘那根的收盘时刻 → 到点才真正提交，提交时用最新 bars 作快照**；没有未收盘根则立即提交。

| 层 | 实现 |
|---|---|
| 时钟 | `datafeed.bar_clock(timeframe, now=None)` → `{seconds, close_at_text, already_closed, in_session}`；边界表 `1d:15:00`、`1h:10:30/11:30/14:00/15:00`、`15m` 共 16 根；非交易时段/周末返回 `seconds=0`（立即提交，与上游一致） |
| 服务 | `web._stream_analysis(..., wait_close=True)` 循环重算时钟，节流 `1s/5s/30s` 推 `waiting` 事件；`cancel_token` 可中断；等完 `refresh=True` 重建快照（作废旧快照） |
| 接口 | `GET /api/pa-analysis/stream?wait_close=true`；`GET /api/pa-analysis/bar-status`（倒计时 + 数据源 + 陈旧告警） |
| 前端 | 复选框「等待最新K线收盘」+ 琥珀色倒计时条（可点取消）；`waiting` 事件入事件流 |

验证：桩测试（时钟 2s→0s）事件序 `waiting×2 → start → warn → frame → result → done`；收盘后真实 SSE
`start.waited=false`、无 `waiting`、正常出结果（600519.SH 1h，4553 事件）；`/bar-status` 三周期 200。

同时修掉两个数据管道真 bug（详见 H4）：
- **分钟线「最新一根」判据反了**：QMT 的 `time` 是**收盘时刻**，原代码按开盘时刻推算 `closed`，会把刚收盘的那根误标未收盘而被丢弃（盘中永远慢一根）。
- **`download_history_data2` 深拉阻塞页面**：每次刷新都同步拉 400 天历史，实测卡 >2 分钟；改为每 (代码,周期) 只深拉一次 + 守护线程 25s 预算。

新增运维告警：分钟线数据源没跟上最近一根时，`quality.warnings` 会写明「最新一根是 14:30，按交易时段应已收在 15:00（缺 2 根）」——miniQMT 客户端断开时实测会停更。

### H4. 2026-11-05 事故记录：PowerShell 改源码导致文件乱码

用 `(Get-Content -Raw) -replace ... | Set-Content -Encoding utf8` 改 `services/pa_analysis/trading_calendar.py`
的一行 import，把整个文件的中文写成乱码（本机 `pwsh` 实为 Windows PowerShell 5.1，按 GBK 解码 + 写 BOM）。
该文件尚未入 git、无备份，只能整文件重写（395 行，逻辑等价）。

**规矩**：改源码一律用编辑器工具（`edit`/`write`），禁止用 PowerShell 的 `Get-Content`/`Set-Content` 做文本替换。

### H5. 2026-11-05 C7「分析后自由对话」补齐

| 层 | 落点 |
|---|---|
| 上游 | `orchestrator/free_chat.py`（420 行，**未改**）：`FreeChatSession(base_record, client, assembler, pending_writer, ledger, kline_snapshot_fn)`；`_build_prefix` 三条稳定前缀（system 规则 / 上次结果 JSON / 由**已校验** stage2 合成的回忆摘要）；`send()` 把「当前图表 K 线表」拼在新消息前，只进 API 不写历史；成功后 `pending_writer.append_followup()` → `records/<id>.followups.jsonl` |
| 适配层 | 新建 `services/pa_analysis/chat.py`：`WebChatSession` 只加 `set_snapshot_fn()`（上游把快照函数固定在构造时）+ `open_session/read_history/history_messages/open_payload`；会话缓存 6 个（LRU） |
| 本地补丁 | `_seed_history()`：HTTP 进程重启后从 JSONL 回灌历史并续上轮次号（否则「同一条分析继续问」会断档丢上下文） |
| 服务 | `runner.chat_parts()` 复用编排器的 client/assembler/writer + 新建 `SessionTokenLedger`；`web.chat_open_payload()` / `web.chat_stream_response()`；事件序 `frame(先刷新并冻结 K 线) → start → reasoning → content → reply → done` |
| 接口 | `POST /api/pa-analysis/chat/open`、`POST /api/pa-analysis/chat/send`（SSE，与 `/stream` 同样套 `StreamingResponse` + `_SSE_HEADERS`） |
| 前端 | 第 9 个 tab「追问」：气泡对话、思考过程折叠、每轮 tokens/缓存、Enter 发送 / Shift+Enter 换行、停止按钮（AbortController）；`streamPost()` 用 fetch 读流解析 SSE（EventSource 只支持 GET） |

验证：真实两轮对话 + HTTP 端到端 —— 第一轮 15.6s（prompt 15,956 / completion 341，注入 K 线表 13,091 字符）；
第二轮**换进程**后仍能引用上一轮的结构位与 EMA20（`_seed_history` 生效），缓存命中 54%；
HTTP `POST /chat/send` 事件 `frame1 start1 reasoning3 content25 reply1 done1`，6.3s，缓存 8,960/16,884；
`records/<id>.followups.jsonl` 逐轮追加；页面 tab 与 `sendChat()` 已在生产 200 页面中确认。

### H6. 2026-11-05 C9「演示模式」+ C10「通知」补齐

| 层 | 落点 |
|---|---|
| 上游 | `demo/replayer.py`（142 行，PyQt `QTimer` 逐字回放，`_CHAR_MS=16`、`_STAGE_GAP_MS=450`）+ `demo/record_loader.py`（138 行，`list_pending_record_paths` / `pick_random_record_path` / `is_demo_playable` / `has_flow_viz_payload` / `frame_from_record_klines`）；`notify/feishu_notifier.py`（16.5KB 交互卡片）+ `notify/pushplus_notifier.py`（5.7KB） |
| 适配层 | 新建 `services/pa_analysis/demo.py`（`list_playable/pick_record/frame_from_record/replay_steps/open_payload`，节奏 40 字/块、60ms/块）+ `services/pa_analysis/notify.py`（`load_config/config_status/preview_card/send`，`SimpleNamespace` shim 喂上游不改签名） |
| vendored | `vendor/pa_agent/notify/` 三个文件**原样复制、未改一行**（上游 `notify/__init__.py` 只有一行注释） |
| 配置 | 从上游 `config/settings.json` 的 `feishu` 段换到 `agent_config/pa_notify.json`（宿主约定；全 `enabled:false` 占位，就地填写） |
| 接口 | `GET /demo/records`、`GET /demo/open`、`GET /demo/stream?record_id=&speed=`、`GET /notify/config`、`POST /notify/send`；demo 事件契约**复用真实分析 SSE**，只多 `demo:true` |
| 前端 | 设置卡「演示回放」+ 记录行「回放」（指定记录）；决策 tab 底部「推送到 飞书 / PushPlus」（未配置时禁用并提示配置文件路径） |
| **有意偏离** | ①通知改为**按钮显式触发**（上游是下单决策后由 GUI 调用），避免静默外发；②演示回放走 SSE 而非 QTimer（Web 无 GUI 定时器），节奏对齐上游量级 |

验证：`list_playable(5)` → 5 条；`/demo/stream?speed=8` 0.5s 推完（`start.demo=true`、`view.demo=true`）；
`speed=1` 690 块 / 首块 0.74s / 总 41.3s（0.06×690≈41.4s 对得上）；`preview_card()` 生成飞书卡片 1,647 字符；
未配置 `POST /notify/send` → 422 带「请在 …\agent_config\pa_notify.json 里填好 feishu 段」；
`notify_channels` 全部 `configured:false` 且不暴露凭据；14 条 pa-analysis 路由已注册，生产 7865 页面确认含三处新 UI。

### H7. 2026-11-06 执行层闸门「区间 + 无方向 → 不下单」（首个基于回放的优化）

不是复刻欠账，是回放跑完后的**第一处主动优化**；因为动了 vendor 编排层，故登记在此。

| 层 | 落点 |
|---|---|
| 上游机制 | `orchestrator/two_stage.py` Step 13 已有「闸门短路」：`gate_result in ("wait","unknown")` 时用 `build_stage2_gate_wait_response()` 合成结果、跳过阶段二 |
| 本地补丁 | 同文件 `__init__(..., extra_gate: Callable[[dict], str\|None] = None)`，Step 13 改为 `if gate_result in ("wait","unknown") or extra_gate_reason:`；短路文案区分「阶段一闸门未通过」与「执行层闸门：…」 |
| 规则 | 新建 `services/pa_analysis/policy.py`：`cycle_position=="trading_range" and direction=="neutral"` → 返回原因；`build_gate()` 关闸返回 `None` |
| 开关 | `agent_config/pa_analysis.json` 的 `range_neutral_gate`（默认 `true`）；页面设置卡复选框 + `POST /api/pa-analysis/policy` 实时切换，**关掉即与上游逐字一致** |
| 可观测 | `warn` 事件（`kind="policy"`）+ 记录 `view.policy = {gate, reason, enabled}`；页面提示「未调用阶段二模型」 |
| 依据 | ①上游 `prompts/震荡区间交易策略.txt` 原文：`direction=neutral：不下单（wait）`、`中间 1/3：不交易`、`禁止中部交易、禁止追突破`；②同文件「80% 突破会失败」+ 实测止损中位 1.30% 窄于日线 ATR(~2%)；③回放 100 例里 6 笔区间成交 5 亏，其中 **4 笔是阶段一判 neutral、阶段二仍开仓** |
| 预期收益 | 离线重算 G：38 → 33 笔成交，胜率 50.0% → 54.5%，总 R +6.50 → +9.18（扣费 +3.57 → +6.64），只砍 1 张盈利单 |

验证：`trading_range+neutral` → 命中、`trading_range+bullish` → 不命中、`broad_channel+neutral` → 不命中；
强制命中实跑（600519.SH 2026-09-21 60 根）**`stage2_messages=0`、`stage2_response=None`、terminal=wait/不下单、usage 57,776 vs 两阶段 168,722（约 1/3）**、`warn(kind=policy)` 正常；
未命中实跑（000001.SZ 2026-09-21 被判 `trending_tr/neutral`）仍走满两阶段，`policy.gate=""`——闸门按**本次** stage1 判定，不按历史。

### H8. 2026-11-06 P1-4 严格一致性校验（默认开启）+ P1-5 校验可视化

| 项 | 内容 |
|---|---|
| 上游默认 | `ValidationSettings.stage1_coherence_checks / stage2_coherence_checks / trace_semantic_checks` 三项默认 `False` |
| 本地默认 | **`True`**（E 类有意偏离），存 `agent_config/pa_analysis.json` 的 `coherence_checks`，页面设置卡可关 |
| 证据①（离线） | `scripts/pa_coherence_audit.py` 复核最近 200 条记录 / 358 份阶段输出：两套规则都通过 357 份，严格规则只多拒 **1 份（0.28%）** |
| 证据②（在线） | `scripts/pa_coherence_ab.py` 三案例 × 开关两遍，**六次运行 0 次重试**，耗时/token 差异属抽样波动（±10%） |
| 那 1 份被拒的理由 | `2026-11-05_22-11-55_300750.SZ_1d` 阶段一 `trace_semantic:gate_trace[2].reason: boilerplate text not allowed`（决策节点写套话） |
| 结论 | 成本≈0、抓的是「决策链理由不可审计」，故默认开启；想逐字对齐上游取消勾选即可 |
| P1-5 落地 | `runner._note_validation()` 从事件流数 `Stage1Retry`/`Stage2Retry` → `view.validation` + `records/validation/<id>.json` 旁车（**子目录**避免被上游 `glob("*.json")` 当增量基线）；「调试」tab 四色徽标：一次通过/重试后通过/失败/未记录 |

文档：`docs/价格行为分析-校验强度对照.md`。

### H9. 2026-11-09 C6 决策树可视化（Web 重画，非移植）

| 项 | 内容 |
|---|---|
| 上游形态 | `gui/decision_flow_viz.py` 1215 行，PyQt 自绘 + 逐节点高亮动画 + 缩放拖拽；未复制 |
| 数据事实 | `decision_trace` / `gate_trace` 节点键只有 `answer/bar_range/node_id/question/reason/section/skipped`，**没有 branch/next_node**，所以画的是「两条链」而不是分叉树 |
| 本地形态 | `static/js/pa_analysis/app.js` 的 `drawTree()/_treeSvg()`：手写 SVG 字符串，无图表库、无新依赖；颜色=答案、虚线=被跳过、每列最多 9 节点向右折行、末端接 `terminal.outcome` |
| 兼容点 | `record_to_view()` 的 `stage2.terminal` 是**字符串**（原始 JSON 里是对象 `{node_id,outcome,label}`），前端做形状兼容 |
| 验证 | 600519 1d（8 闸门 + 18 决策 + terminal=wait）→ SVG 15.6KB / 26 个 `<g>` / 53 个 `<rect>` / viewBox 1126×901 / 无 undefined；8 个 skipped 节点正确标记；页面 98,283 字节含 `pa-tree-wrap`、`openTree()` |
| 保留对照 | 「列表」视图保留原扁平问答，便于复制 `reason` 长文本 |
| 性质 | **D→E**：属「重新实现」（Web 无 Qt 动画），登记为有意偏离，不改后端一行 |

文档：`docs/价格行为分析-决策树可视化.md`。

### A3. 上游记录文件名把「分钟」写成了「月份」（2026-11-06 发现并修复）

`vendor/pa_agent/records/pending_writer.py::_build_basename` 用 `"%Y-%m-%d_%H-%m-%S"`，
其中 `%m` 是**月份**（分钟应为 `%M`），所以每条记录的文件名里分钟位恒等于月份：
`meta.timestamp_local_iso=11:26:33` 的记录被存成 `2026-11-06_11-11-33_300750.SZ_1h.json`。

- 危害：同一小时、同一秒的两条记录会**同名声**部覆；页面 `record_id`（按 meta 反推）与
  文件 stem 不一致，导致追问会话、校验旁车按 id 找不到对应文件。
- 本地补丁：改为 `%M`；`web.record_payload()` 以实际文件名 stem 为准回填 `view["record_id"]`，
  老记录（旧命名）也能点得开。
- 老数据不作批量改名（会破坏已有引用），只保证新记录正确。

### E. 有意偏离（当前 4 项）

| 项 | 上游 | 本地 | 影响 |
|---|---|---|---|
| `max_output_tokens` | 按网关 393,216 | 宿主配置 128,000 | 生成上限，实际输出约 1.3 万 token，不触及；截断修复已恢复 |
| 执行层闸门（区间+无方向） | 只有提示词要求，无程序强制 | 程序在阶段二前拦截，默认开、可关 | 见 H7：回放 100 例支撑；关掉即恢复上游行为 |
| 严格一致性校验（coherence 三项） | 默认关 | 默认开、可关 | 见 H8：0.28% 额外拒绝率，抓「决策链写套话」 |
| 经验库注入（P1-1） | 机制在、案例缺；`experience_max_chars_per_entry=400` | 离线归档 58 条；开启时 3 条 / **每条 600 字符**；同一周期位置案例 <5 条不注入 | 上游 400 会把我们 450–500 字符的案例 JSON 拦腰截断；`GatedExperienceReader` 是本地新增的样本量闸门，上游组件未改。默认关，页面可开 |


### G. 后续计划的偏离门禁

凡改动落在 `services/pa_analysis/vendor/pa_agent/`、或改变 `/stream` 语义、默认参数、提示词内容，
必须同步登记本表并写明「上游在哪、改成什么、为什么」。已知风险项：

| 计划项 | 风险 | 处置 |
|---|---|---|
| P1-3 提示词裁剪 | 直接改上游提示词内容 | 需 A/B 对照，默认关 |
| P1-4 指标参数化（ATR / 缺口阈值按周期） | 上游无此机制 | 属优化，需回放证据，不覆盖上游默认 |
| 二消息轻量增量 | 上游当前是四消息，二消息是其**遗留未调用**实现（`prompt_assembler.py:1496`） | 启用需标注，默认关 |
| 决策树可视化 Web 版 | 上游 PyQt 自绘，只能重画 | 登记为「重新实现」 |

---

## 五、尚未验证 / 已知风险

1. **程序预计算字段（bar_type / 实体比 / 影线比）未逐值对照**：渲染函数哈希一致且两侧跑同一份代码，差异只可能来自本次 4 处补丁，而补丁只增加「状态」列与口径块——表格逐单元格对照已间接覆盖；要更硬的证据需上游支持 A 股数据源，成本高、收益低。
2. **校验强度（`coherence_checks`）开启后的行为未评估**：上游默认关闭、本地保持关闭，属一致；开启属 P1 调优，不在一致性范围内。
3. **浏览器交互未自动化**：冻结徽标、取消按钮、tab 切换靠接口验证 + 人工点选，属 P3 工程项。
4. **JSON Schema 之外的语义校验差异未逐条对照**：`_check_*` 系列函数随代码一并复制、哈希一致，但未构造错误样本逐一触发。

> 已关闭的三项（原第 1/2/3 条）：stage2 装配对照、`route_strategy_files` 双跑 diff、`warn` 退化路径端到端，见 3.2b 与 3.4。

---

## 六、一页速查

```text
一致性三支柱
  代码  83 文件哈希一致 / 7 文件补丁（+92 行，全部登记） / 48 文件未复制（GUI 等）
  提示  system 逐字相同；user 去掉 681 字符注入块 + 状态列后逐行一致
  运行  frozen=true 真实跑通，结论与冻结前一致

偏离四类
  A 缺陷修复 5 项（A1/A2/B1/B2/B3）—— 已修
  B 数据适配 4 项（时间/周期/涨跌停/口径块）—— 已登记
  C 宿主集成 6 项 —— 已登记
  D 未复刻 2 项 —— 有意（GUI / 演示·动画·通知）
  E 有意偏离 3 项（max_output_tokens / 执行层闸门 G / coherence 默认开启）—— 均可关
  F 复刻欠账 12 项 —— **已全部收口**（C1–C12；C6 于 2026-11-09 以 SVG 重画完成，见 H9）
  G 回放驱动的优化 —— 1 项（H7 区间+无方向闸门，离线重算 +6.50R → +9.18R）
```
