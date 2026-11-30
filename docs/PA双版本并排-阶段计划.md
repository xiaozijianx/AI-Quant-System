# PA 双版本并排对比 · 阶段计划

> 日期：2026-11-10
> 依据：`docs/PA复刻差异-2026-11-10.md` 第 8.5/8.6 节
> 原则：架构双轨、功能单轨；6.24 主线，6.16 只做宿主适配；共享增强两边都有，原生策略差异不互相补。

## 0. 目标与非目标

**目标**

1. 页面内可并排对比 6.16 / 6.24：同一冻结 K 线帧、同一宿主能力、同一前端骨架。
2. 可只开一个版本运行，行为与当前页面一致，不产生第二份 token。
3. 对比结果可落盘、可回看、可导出；单版本记录与对比记录分目录。

**非目标**

- 不把 6.24 的策略（§9.0P、neutral AIL/AIS、连续性、structure_flip、形态 23–28、路由）移植进 6.16。
- 不追求与上游 PyQt 像素级一致；只对齐图形语法与交互语义。
- 不在对比模式里做增量分析；对比只跑全量、同帧。

## 1. 阶段总表

| 阶段 | 周期 | 范围 | 退出条件 |
|---|---|---|---|
| P0 隔离骨架 | 2–3 天 | profile 注册表、6.16 vendor/prompts 落位、worker 协议、同帧传递、隔离 spike | 两个 worker 各自 import 自己的 `pa_agent`，同帧产出 prompt 指纹；互不污染 |
| P1 对比 MVP | 3–4 天 | `/compare` API、`records/compare/<id>/`、双 SSE、并排 UI、差异摘要、单/双模式切换 | 页面可选 6.16/6.24/并排；并排两侧同帧出结果；单版本不启第二个 worker |
| P2 6.24 主线 P0 | 4–6 天 | keep_analysis、实时图表、trade_logger+通知、api_key 加密 | 四项验收通过；单版本模式可用 |
| P3 6.16 宿主适配 | 3–5 天 | qtcompat、provider 字段映射、A 股口径/质量/尺度/状态列移植、bar_status/quality 兼容 | 6.16 能跑完整两阶段；prompt 仍保留 6.16 原生策略文本 |
| P4 前端图形层 | 5–7 天 | 蜡烛图补全、决策树动效/缩放、决策卡、原始/调试、对比联动 | 同视口两版结构一致；对比页组件同源 |
| P5 对比深化 | 3–5 天 | as_of 双跑、差异指标、批量对比、导出 | 可对历史日期双跑并产出差异报告 |
| P6 收口 | 2–3 天 | 测试、文档、死代码清理、性能 | 全量测试通过；文档与代码一致 |

> 状态（2026-11-12）：P0–P6 全部完成；审计整改完成 alignment/P1 快修、6.16 页面级一等化、演示连播、自动通知开关、共享 PAChart、全量 app 验收、6.16 真实单票扫描与追问/续跑、Web 设置面板、web/runner/SSE 拆分。测试 88/88，浏览器 41/41（全量 app），spike 16/16。真实双 profile 对比已完成一次干净双跑（`cmp_20261112_150355_2fe04e`，status=done，errors={}）。

## 2. P0 任务拆解（当前阶段）

| 编号 | 任务 | 交付物 | 验收 |
|---|---|---|---|
| P0-1 | profile 注册表 | `services/pa_analysis/profiles.py` | 624/616 的 vendor、prompts、experience、records 路径与 capabilities 可查询 |
| P0-2 | 6.16 资产落位 | `services/pa_analysis/vendor_616/pa_agent`、`prompts_616/`、`experience_616/`、`records_616/` | 6.16 包可独立 import；prompt 文件数与上游一致 |
| P0-3 | worker 协议 | `services/pa_analysis/profile_worker.py` | stdin/JSON 入、stdout/JSON 出；错误带 traceback；不 import 宿主包 |
| P0-4 | 同帧传递 | `scripts/pa_profile_spike.py` 生成 frame JSON | 两个 worker 收到同一份 bars/indicators，指纹一致 |
| P0-5 | 隔离 spike | 上述脚本 + 结果 JSON | 两个 worker 的 `pa_agent.__file__` 分属不同树；prompt 指纹不同；无 6.24 污染 6.16 |
| P0-6 | 前端骨架契约 | `docs/PA双版本并排-前端契约.md`（P1 前补齐） | tab 顺序、组件 id、capability 字段冻结 |

**P0 完成定义**：`python scripts/pa_profile_spike.py` 退出码 0，输出两份结果，且满足：

- `profile=624` 的 `package_file` 在 `vendor/pa_agent`；
- `profile=616` 的 `package_file` 在 `vendor_616/pa_agent`；
- 两者 `frame_sha256` 相同；
- 两者 `prompt_sha256` 不同（证明各用各的 prompt 集）；
- 6.16 结果里 `has_extra_gate=false`，6.24 为 `true`；
- 6.16 的 `prompt_dir` 指向 `prompts_616`，不是 6.24 的 `prompts`。

> **P0-2 落位记录（2026-11-10 21:40）**：沙箱权限放开后已用 `Copy-Item` 把 6.16
> 整树复制进 `services/pa_analysis/vendor_616/pa_agent`（130 个 py），
> `prompt_engineering/*` → `prompts_616/`（27 个文件），`experience/*` →
> `experience_616/`，并新建 `records_616/`。`profiles.py` 的 616 `source` 已改为
> `vendor`、`vendor_dir` 指向 `vendor_616`、`prompt_dir` 指向 `prompts_616`。
> 之前的 third_party 只读口径作废；worker 协议与调用方无改动。

## 3. 目录与边界

```text
services/pa_analysis/
  profiles.py                 # 唯一版本注册表
  profile_worker.py           # 子进程入口（只认 --vendor/--prompts，不 import 宿主包）
  vendor/pa_agent/            # 6.24（现状）
  vendor_616/pa_agent/        # 6.16（新增）
  prompts/                    # 6.24 prompt（现状）
  prompts_616/                # 6.16 prompt（新增）
  experience/                 # 6.24 经验（现状）
  experience_616/             # 6.16 经验（新增）
  records/                    # 单版本记录（现状）
  records_616/                # 6.16 单版本记录（新增）
  records/compare/<id>/       # 对比记录（P1）
```

**边界规则**

- `profiles.py` 不 import `pa_agent`；只做路径与能力描述。
- `profile_worker.py` 不 import `services.pa_analysis`（否则会先插入 6.24 vendor）。
- 父进程不 import 6.16 vendor；所有 6.16 调用都在子进程。
- 6.16 的 `config/paths.py` 只改资产根（prompts/experience/records），不改策略代码。

## 4. worker 协议（P0 冻结）

请求（stdin JSON）：

```json
{
  "request_id": "uuid",
  "profile": "616",
  "frame": { "symbol": "000001.SZ", "timeframe": "1d", "bars": [], "indicators": {}, "snapshot_ts_local_ms": 0 },
  "options": { "build_prompts": true }
}
```

响应（stdout 最后一行 JSON）：

```json
{
  "ok": true,
  "request_id": "uuid",
  "profile": "616",
  "package_file": ".../vendor_616/pa_agent/__init__.py",
  "prompt_dir": ".../prompts_616",
  "prompt_count": 27,
  "frame_sha256": "...",
  "prompt_sha256": "...",
  "prompt_chars": 12345,
  "settings": { "experience_max_entries": 3, "reasoning_effort": "max", "analysis_bar_count": 100 },
  "capabilities": { "extra_gate": false, "structure_flip": false },
  "elapsed_ms": 123
}
```

失败：

```json
{ "ok": false, "request_id": "uuid", "error": "...", "traceback": "..." }
```

## 5. 关键风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| 6.16 的 `path` 常量在 import 时固化 | prompt 指错目录 | 复制前先改 `config/paths.py`，再 import；spike 校验 `prompt_dir` |
| 6.16 非 GUI 模块 import PyQt6 | worker 起不来 | 复制后打 `util/qtcompat` 补丁（P3 前置，可提前到 P0） |
| 父进程 import 了 6.24 包 | 子进程继承 `sys.path` | worker 用独立 `python` 进程，显式 `sys.path.insert(0, vendor)` |
| 两版 records 混写 | 增量/续跑串版本 | 每 profile 独立 records 目录；对比记录独立目录 |
| 双跑成本翻倍 | token 账单 | 对比默认手动触发；单版本模式只起一个 worker；成本账本按 profile 拆分 |

## 6. 当前进度

- [x] 评估报告落盘
- [x] 8.5 双轨架构 / 8.6 前端骨架写入评估文档
- [x] P0-1 profile 注册表：`services/pa_analysis/profiles.py`
- [x] P0-2 6.16 资产落位：**已完成（2026-11-10）** —— `vendor_616/pa_agent`（130 个 py）、`prompts_616/`（27 个文件）、`experience_616/`、`records_616/` 均已落位；`profiles.py` 的 616 改指本地 vendor，spike 16/16 通过
- [x] P0-3 worker 协议：`services/pa_analysis/profile_worker.py`（含 PyQt6 最小 stub）
- [x] P0-4 同帧传递：`scripts/pa_profile_spike.py` 生成 120 根 synthetic frame
- [x] P0-5 隔离 spike：**通过 16/16 检查**，结果见下
- [x] P0-6 前端契约：`docs/PA双版本并排-前端契约.md`（模式、组件 id、能力矩阵、SSE、差异字段、验收）

### 6.1 P0-5 实测结果（2026-11-10 18:45）

命令：`python scripts\pa_profile_spike.py`（工作目录 `CASE-AI量化系统`）

- 退出码 0，`ok: true`，16 项检查全过。
- 6.16：`package_file` 在 `third_party/.../PA_Agent-6.16/PA_Agent/pa_agent/__init__.py`；`prompt_dir` 为同项目 `prompt_engineering`；`prompt_count=27`；`prompt_chars=115,288`；`extra_gate=false`；`experience_max_entries=3`；`reasoning_effort=max`。
- 6.24：`package_file` 在 `services/pa_analysis/vendor/pa_agent/__init__.py`；`prompt_dir=services/pa_analysis/prompts`；`prompt_count=29`；`prompt_chars=121,682`；`extra_gate=true`；`experience_max_entries=0`；`reasoning_effort=high`。
- 两 worker 的 `frame_sha256` 均为 `d49c0c58…926bea`；`prompt_sha256` 分别为 `5c4dbc47…78aa2`（616）与 `9c26c19c…f675d`（624），证明各用各的 prompt 集。
- 结果文件：`E:\jikeAI\code\pa_profile_spike_out\result.json`（沙箱内 Python 不能写 `%TEMP%`，故落到工作区根目录；正式 CI 应改为项目 `outputs/pa_profile_spike/`）。
- 6.16 worker 起跑前注入了最小 `PyQt6.QtCore` stub（`QObject` / `pyqtSignal` / `QThread`），否则 `pa_agent.util.event_bus` 在 import 阶段就失败；这与 6.24 vendor 的 `util/qtcompat.py` 语义一致，未改 third_party 源码。

### 6.2 P1 后端进度（2026-11-10 19:20）

- [x] `services/pa_analysis/compare.py`：会话、同帧 payload、差异摘要、双 worker SSE、落盘。
- [x] `services/pa_analysis/profile_worker.py`：新增 `--experience` 与 `action=analyze` 分支，逐行输出 `event/reasoning/content/warn/result`。
- [x] `services/pa_analysis/__init__.py`：`PA_PROFILE` / `PA_PROMPTS_DIR` / `PA_EXPERIENCE_DIR` / `PA_RECORDS_DIR` 覆盖；616 不再插入 6.24 vendor。
- [x] `services/pa_analysis/provider.py`、`runner.py`：按构造签名过滤字段，兼容 6.16 缺 `extra_headers/max_output_tokens/extra_gate`。
- [x] `routes/pa_analysis/__init__.py`：`POST /compare/frame`、`GET /compare/stream`、`GET /compare/{compare_id}`。
- [x] 记录目录：默认 `services/pa_analysis/records/compare/<compare_id>/`（`meta.json` / `frame.json` / `<profile>.json` / `done.json`）；测试用 `PA_COMPARE_ROOT` 指向工作区。
- [x] 验证：`AST_OK`；`create_session` 实取 000001.SZ 日线 20 根并落盘；`get_session` 可从磁盘回读；`compare_views` 单测输出 2 条差异；`compare.stream` 用 fake pump 跑通 `start → result → done`（2 个 profile，status=done）。
- [ ] 未验证：真实 worker `action=analyze`（会调模型，本轮不烧 token）；FastAPI HTTP 层未起服务；全量测试仍被宿主文件锁阻塞。
- [x] 前端并排 MVP：`static/js/pa_analysis/compare.js` + 模板「对比」tab；双版本/单版本切换、同帧双图、决策摘要、思考流、差异表。
- [x] 前端静态检查：`node --check compare.js` 通过；Jinja 解析通过；DOM 祖先为 `div.card`（右栏）；`<div>`/`</div>` 369/369 平衡；`scripts/pa_browser_check.py` 的 TABS 已加「对比」并断言组件挂载。
- [x] worker 子进程传输改为 `subprocess.Popen` + daemon stderr 线程 + `asyncio.to_thread(readline/wait)`：Windows 沙箱下 `asyncio.create_subprocess_exec` 报 `PermissionError [WinError 5]`，而 `subprocess.run/Popen` 正常；`pa_pump_smoke.py`（300KB `raw` 假 result）通过，`KINDS ['profile','result','profile']`、`ERRORS {}`、`HAS_RAW False`、`SAVED_EXISTS True`。
- [x] `_compact_view()` 在落盘/入队前剥离 `view["raw"]`，避免单行数 MB 的完整记录撑爆 SSE 与磁盘旁车。
- [x] 6.16 装配冒烟：qt stub 下 `PARunner._build()` 能构造 6.16 `TwoStageOrchestrator`；`build_settings(profile='616')` 与 624 同宿主口径（`deepseek-v4.1-flash`/`medium`/experience 0），原生 6.16 的 `experience=3`/`reasoning=max` 本轮不启用。
- [x] 路由快速验证：最小 FastAPI + TestClient，`GET /api/pa-analysis/profiles` 200（2 个 profile），`GET /api/pa-analysis/compare/nope` 404；导入时项目内 `records/compare` 不可写告警符合沙箱预期。
- [ ] 未验证：浏览器实际渲染（需要启动服务 + 可用 API key）；单/双模式切换后的 worker 生命周期；SSE 断线重连。
- [ ] `tests/pa_analysis/test_compare.py` 3 例已写，直接加载运行通过；`pa_run_tests.py -k compare` 仍被测试收集阶段的宿主 session 文件锁卡住。

> 结论：P1 后端 + 前端骨架均可进入联调；下一步用一个小样本（单品种、20 根、1 个 profile）跑真实 worker，确认 SSE 事件与落盘，再开双 profile 对比。真实 analyze 会消耗 token，需用户确认后执行。

### 6.3 真实小样本联调（2026-11-10 19:44，单 profile 624）

方式：一次性临时脚本直接消费 `compare.stream`（未入库；生产入口仍是 `POST /compare/frame` + `GET /compare/stream`），`PA_COMPARE_ROOT=E:\jikeAI\code\pa_compare_out`。

- 样本：`000001.SZ` / `1d` / 20 根 / `balanced` / 单 profile `624`；未启动 HTTP 服务，直接消费 `compare.stream`。
- 结果：`status=done`、`errors={}`；耗时 **161.9s**；`usage={input:159985, cached:46080, output:13975}`。
- 事件面：`start → profile(start) → Stage1Started → reasoning* → content* → Stage1Done → Stage2Started → Stage2Done → result → profile(done) → done`；SSE 分片数 `reasoning=4921`、`content=2844`（模型按 token 流式返回，前端只展示截断文本）。
- 阶段一：`cycle_position=broad_channel`、`alternative=trading_range`、`direction=bullish`、`gate_result=proceed`、`diagnosis_confidence=70`、`patterns=[breakout_test, always_in]`。
- 阶段二：`order_type=限价单`、`order_direction=做多`、`entry=11.73`、`SL=11.55`、`TP1=11.91`、`TP2=12.04`、`confidence=50`；`equation.rr=1.0`、`win_rate=53`、`consistent=true`、`passed=true`。
- 校验：`stage1_retries=0`、`stage2_retries=0`、`stage2_skipped=false`、`passed=true`；执行层闸门未命中（`policy.gate=""`）。
- 提示词构成：`prompt_chars=116,811`（system 24,818 + user 91,993），策略 9 个文件 46,218 字符（39.6%），K 线表仅 1,863 字符（1.6%）。
- 落盘：`meta.json` 344B、`frame.json` 6,697B、`624.json` 22,979B、`done.json` 24,071B；`result` 事件结构为 `{profile, view}`，与 `compare.js` 的 `data.view` 读取一致。
- 结论：worker 子进程、真实模型、SSE、压缩结果、按 profile 落盘全链路已通；下一步可开双 profile，或先做浏览器渲染验证。

### 6.4 浏览器渲染验证（2026-11-10 20:39，24/24）

- 用 `scripts/pa_render_server.py` 起最小 PA 服务（只挂 PA 路由/模板/静态资源，端口 7867），避免完整 `app.py` 被宿主 session 文件锁拖住。
- `python scripts\pa_browser_check.py --base http://127.0.0.1:7867 --out E:\jikeAI\code\pa_browser_out`：**24 项通过 24，失败 0**；0 JS 异常、0 console error、12 个 tab 切换正常、「对比」组件已挂载、K 线/快照/质检/演示/扫描/成本/记录/决策树均通过。
- 截图与 `report.json` 在 `E:\jikeAI\code\pa_browser_out`；`02-tabs.png` 可见「对比」tab。
- 限制：Playwright 在默认 `workspace-write` 下无法创建命名管道（`WinError 5` / mojo `拒绝访问`），本次用一次性 `danger-full-access` 跑通；后续浏览器自检需同样放开，或只做静态检查。

### 6.5 P2-1 持续跟踪分析（keep_analysis，2026-11-10）

- 后端：`GET /bar-status` 增加 `refresh` 查询参数；`web.bar_status_payload(..., refresh=True)` 跳过 180s 帧缓存，供轮询发现新收盘 K 线。
- 后端：`/stream` 的 `start` 事件新增 `latest_ts_open`（本次实际分析到的最新一根开盘时间），作为前端哨兵。
- 前端：新增 `keepAnalysis` 开关；开启后锁定「等待最新K线收盘」，每 2s 轮询 `/bar-status?refresh=true`，发现新 `ts_open` 自动 `start('auto')`；分析进行中只记新棒，`done` 后补跑；代码/周期/根数变化时哨兵作废。
- 修正：持续跟踪命中新棒时调用 `start('auto', { skipWaitClose: true })`，不再把 `wait_close=true` 传给服务端——否则“刚检测到新收盘棒”还会被服务端再等下一根，固定晚一根。
- 验收：`AST_OK`、`node --check app.js`、Jinja 解析通过；浏览器检查新增「持续跟踪开关已挂载」断言。

### 6.6 P0-2 落位复验（2026-11-10 21:40）

- `python scripts\pa_profile_spike.py` 退出码 0，16/16 通过；616 的 `package_file` 已是
  `services/pa_analysis/vendor_616/pa_agent/__init__.py`，`prompt_dir` 为
  `services/pa_analysis/prompts_616`，`prompt_count=27`、`prompt_chars=115,288`；
  624 仍为 `prompt_count=29`、`prompt_chars=121,682`。
- 两版 `frame_sha256` 相同、`prompt_sha256` 不同；616 `extra_gate=false`、`structure_flip=false`、
  `pattern_files_23_28=false`、`experience_max_entries=3`、`reasoning_effort=max`；624 对应为
  `true/true/true`、`0`、`high`。
- 6.16 的 `prompt_sha256=5c4dbc47…78aa2`，与落位前 third_party 只读源一致，证明复制未改内容。

### 6.7 P2-2 实时图表 / 支撑阻力（2026-11-10）

- 后端：`web.candles_payload()` 每条 K 线新增 `closed`；`runner.record_to_view()` 的 stage1 新增
  `support_levels` / `resistance_levels`，前端直接读阶段一结构位。
- 前端 `app.js`：
  - 新增「实时刷新」开关：每 3s `GET /frame` 刷新图表；分析中、或已有 result 时自动停止，避免抢快照/破坏冻结语义。
  - `drawChart()` 增加 S/R：支撑绿、阻力红；单值画虚线、`low-high` 区间画矩形带，右侧标注原文；各取前 3 条。
  - 未收盘 K 线（`closed=false`）用空心圆标记并标注“未收盘”；序号按 5/10 根抽稀显示 `#N`；仍保留入场/止损/TP1/TP2。
- 模板：刷新按钮旁增加「实时刷新」；决策 tab 增加支撑区/阻力区两个指标。
- 验收：`node --check app.js`、Jinja 解析通过；浏览器自检 **28/28 通过**（含实时刷新开关、S/R 模板、无 JS 异常）。
- 口径说明：本系统数据源当前基本只返回已收盘 K 线，空心棒分支是兼容路径；实时刷新是 3s 轮询，不是上游 pyqtgraph 的 30Hz。

### 6.8 P2-3 交易记录 + 自动通知（2026-11-10）

- 新增 `services/pa_analysis/trade_log.py`，复用 vendored `pa_agent.records.trade_logger.save_trade_record`：
  - 目录 `trade_records/`，CSV 命名 `<symbol>_<tf>.csv`，PNG 命名 `<symbol>_<tf>_<时间戳>.png`（最近 ≤50 根）。
  - 命中条件与上游一致：限价/突破/市价单，且 `trade_confidence >= min_confidence`（默认 40）。
  - 配置 `agent_config/pa_trade_log.json`：`enabled=true`、`min_confidence=40`、`notify_enabled=false`、`notify_channels=["feishu"]`。
  - 自动通知默认关闭，保持本页“显式按钮触发”的安全口径；需要时把 `notify_enabled` 改为 `true`。
- `runner.analyze(..., log_trade=True)` 在分析结果落盘后写 `view["trade_log"]`；异常只记日志，不影响分析。
- `profile_worker` 双版本对比固定 `log_trade=False`，避免两版写同一本交易账。
- 6.16 没有 `records/trade_logger.py`，会返回 `{ok:false,error:...}`，不影响 6.16 分析。
- 冒烟：30 根 `TEST.SZ`、限价做多、confidence 60；1.75s 生成 CSV + PNG，返回
  `{"ok": true, "csv": "...trade_records\\TEST.SZ_1d.csv", "image": "...TEST.SZ_1d_...png", "notifications": []}`。
- 决策 tab 增加“交易记录已落盘”提示框（CSV/PNG 路径、自动通知结果）。

### 6.9 P2-4 api_key DPAPI 加密（2026-11-10）

- 新增 `agent/secret_store.py`：Windows `win32crypt` DPAPI，密文前缀 `dpapi:` + base64；解密失败返回空串并告警。
- `agent/provider_settings.py`：
  - `ProviderConfig.to_storage_dict()` 落盘时把 `api_key` 置空、写 `api_key_enc`；`from_dict()` 自动解密。
  - `_save()` 改用 `to_storage_dict()`；`ProviderSettingsStore.__init__` 加载旧明文时自动迁移为密文（仅在能加密的平台）。
  - 内存里仍是明文，供模型客户端使用；`to_dict()` 仍返回明文供 API 层脱敏。
- `lib/web_search.py` 的直接 YAML 读取已兼容 `api_key_enc`，不再依赖明文。
- 迁移实测：`agent_config/providers.yaml` 3 个 provider 全部转为 `dpapi:` 密文，`api_key` 明文 0 条；
  重新加载后 3 个 key 与迁移前哈希一致；`build_settings()` 解出 51 字符 key，`web_search` 解出 35 字符 key。
- 安全边界：DPAPI 绑定当前 Windows 用户/机器，换用户或换机无法解密；非 Windows/无 pywin32 会退回明文并告警。
  备份 `providers.yaml` 时需知道它已不是可直接复制到其他机器的明文配置。
- 验收：AST 8 文件通过；`node --check app.js/compare.js` 通过；Jinja 解析通过；浏览器自检 28/28。

### 6.10 P3-1 6.16 数据/质量兼容（2026-11-10）

- 把本地共享增强 `ai/ashare_flags.py` 复制进 `services/pa_analysis/vendor_616/pa_agent/ai/`：
  6.16 原生没有涨跌停/停牌判定，但 `trading_calendar.frame_quality()` 会按 `pa_agent.ai.ashare_flags`
  动态导入；不复制则 6.16 的停牌统计恒为 0。该模块只做 A 股状态判定，不含 6.24 策略文本。
- `vendor_616/pa_agent/data/base.py` 的 `KlineFrame` 追加可选 `gaps=()`、`quality=None`，与 6.24 同名；
  `profile_worker._build_frame()` 现在可以把宿主质检结果传给 6.16。6.16 原生 prompt_assembler 暂不读取，
  这是下一步“质量/尺度/状态列移植”的落点。
- 验证：`PA_PROFILE=616` 下 `pa_agent.__file__` 指向 `vendor_616`；`frame_quality()` 对 5 根样本识别
  1 根停牌补行（`suspend_ratio=0.2`、未触发 blocked），证明 6.16 现在能拿到与 6.24 同源的 A 股质检。
- 未做：6.16 prompt 的 A 股口径块/质量块/尺度块/状态列移植；6.16 真实两阶段调用；6.16 决策树/图表能力差异。

### 6.11 P3-2 6.16 共享 prompt 块与真实两阶段（2026-11-10）

- `vendor_616/pa_agent/ai/prompt_assembler.py` 已移植三块共享口径：
  `_ASHARE_DATA_CONTEXT`、`_render_frame_quality_block()`、`_render_scale_block()`、K 线表“状态”列；
  只移植数据口径，不动 6.16 原生的通道/尖峰/区间策略文本与路由。
  - 阶段一注入位置在“当前分析目标”之后；阶段二在“本消息下方附有完整 K 线表与几何特征。”之后。
  - 30 根合成帧检查：`HAS_ASHARE=True`、`HAS_STATUS_HEADER=True`、`HAS_SCALE=True`，user prompt 65,502 字符。
- 6.16 网关与流式兼容：
  - `AIProviderSettings` 补 `extra_headers`，`deepseek_client` 两处 `_OpenAI` 传 `default_headers`，
    解决 OpenCode 网关 `MissingSessionID`（400）导致的阶段一空响应。
  - `stream_chat` 的 `elif delta.content:` 改为独立 `if delta.content:`。这是 6.16 的真实上游缺陷：
    同一 chunk 同时带 reasoning 与正文首字符时，正文开头的 `{` 会被丢掉，阶段一校验连续失败。
    该补丁与 6.24 本地修复同源，属于“两版都必须打的必要 bug 修复”，不是策略移植。
- 6.16 路径：
  - `vendor_616/pa_agent/config/paths.py` 的 `PROMPT_DIR` 支持 `PA_PROMPTS_DIR` 覆盖；
    `decision_tree.load_decision_tree()` 等绕过 `PromptAssembler(prompt_dir=...)` 的模块现在读取
    `prompts_616`，不再要求 `vendor_616/prompt_engineering` 副本。
- 6.16 真实小样本（`000001.SZ` / `1d` / 20 根 / balanced / 单 profile 616）：
  - 记录 `records_616/2026-11-10_22-26-46_000001.SZ_1d.json`（583,852 B）。
  - 阶段一：`broad_channel` / `bullish` / `proceed` / `diagnosis_confidence=55`。
  - 阶段二：`不下单`、`terminal.outcome=reject`、`trade_confidence=32`；三价 null。
  - 校验：`stage1_retries=0`、`stage2_retries=0`、`passed=true`。
  - 用量：`prompt=125,027`、`cached=51,584`、`completion=18,179`、`total=143,206`。
  - 策略文件 8 个；`experience_loaded=[]`（同宿主口径，6.16 原生 experience=3 未启用）。
- 6.16 的 `prompt_count`/fingerprint 仍由 `prompts_616` 计算，spike 16/16 保持通过。
  P3-2 移植后 616 的 `prompt_chars` 从 115,288 增至 118,222，`prompt_sha256=682e3faa…26edf`；
  624 仍为 `121,682` / `9c26c19c…f675d`。6.6 的 115,288 是移植前口径，保留作历史记录。
- 遗留：6.16 与 6.24 同帧 prompt 的逐块 diff 尚未量化；6.16 的决策树/图表能力差异留到 P4。

### 6.12 P4-1 决策树缩放/平移/播放（2026-11-10）

- `static/js/pa_analysis/app.js`：
  - 决策树 SVG 仍由 `_treeSvg()` 纯字符串生成，不改 trace 数据；每个节点 `<g data-pa-step>` 带序号，供播放使用。
  - `_bindTree()` 给 SVG 挂滚轮缩放（以鼠标位置为锚点，0.35×–2.5×）、拖拽平移、双击复位；
    `_treeClampViewBox()` 限制视图不漂出画布；`_treeCenterOn()` 在播放时把当前节点移到视口中心。
  - `playTree()` 每 750ms 高亮一个节点；`stopTreePlay()`/`resetTree()` 清理定时器与视图。
- `templates/pa_analysis.html`：决策树工具栏新增「播放」「重置视图」，提示改为
  “滚轮缩放 · 拖拽平移 · 双击复位 · 播放逐节点高亮”；`.pa-tree-wrap` 改为 `overflow:hidden`，
  高亮节点用蓝色描边 + drop-shadow。
- 验证：`node --check app.js`、Jinja 解析通过；浏览器自检新增 3 项断言（滚轮改变 viewBox、
  播放出现 `g.is-active`、重置恢复原 viewBox），合计 **31/31 通过**；截图/报告
  `E:\jikeAI\code\pa_browser_out_p4d`。
- 未做：对比页两张图共享缩放/十字光标、决策树与上游 PyQt 自动播放的节奏参数对齐、6.16/6.24 图形差异收敛。

### 6.13 P4-2 对比页共享缩放 / 十字光标（2026-11-10）

- `static/js/pa_analysis/compare.js`：
  - `_bindChart(pid)` 在 `Plotly.react` 后绑定 `plotly_relayout` / `plotly_hover` / `plotly_unhover`，
    用 `el._paSyncBound` 防止重复绑定；两张图各自独立实例，但共享手势。
  - `_onChartRelayout()` 同时兼容 Plotly 的两种事件形态：
    `xaxis.range: [a,b]` 与 `xaxis.range[0]/range[1]`；只同步事件里实际出现的轴，
    避免“只缩 x 却把 y 重置”。120ms `_syncLock` 防双向回环。
  - `_onChartHover()` 在两张图上画同一条 `yref:'paper'` 竖线；`_scheduleClearHover()` 延迟 80ms
    清理，避免在数据点之间移动时闪烁。
- 页面提示补“双图共享缩放与十字光标”。
- 冒烟（临时 `pa_compare_sync_test.py`，假 40 根 K 线，不调模型）：
  `Plotly.relayout(616, xaxis.range=[3,12])` 后 624 的 x 轴同样为 `[3,12]`；
  `_onChartHover` 后两张图 `shapes` 均为 1，清理后均为 0。
- 浏览器自检仍 **31/31 通过**，截图/报告 `E:\jikeAI\code\pa_browser_out_p4e`。
- 未做：把两张图抽成同一个组件实例（当前仍是 `x-for` 两个 pane，但共享交互逻辑已集中）；
  hover 竖线没有显示价格标签；决策树/图表的 6.16/6.24 差异收敛留到 P5。

### 6.14 P5-1 as_of 同帧回放 + 差异指标（2026-11-10）

- 后端：
  - `CompareFrameBody` 新增 `as_of`；`compare.create_session(..., as_of=...)` 调
    `build_frame(symbol, timeframe, n, as_of=as_of or None)`，两个 worker 共用这份历史帧。
  - `CompareSession` 新增 `as_of/metrics`；`meta.json`、`payload()`、SSE `start/done` 都带
    `as_of`；worker `options.as_of` 透传到 `runner.analyze(as_of=...)`，结果按历史视角落盘。
  - 新增 `compare_metrics(results)`：输出 `summary`（total/same/different/missing、
    decision_changed、direction_changed、gate_changed、terminal_changed、
    confidence_delta、rr_delta）与 `panes`（每版 cycle/direction/gate/order/价格/
    confidence/RR/win_rate/equation_passed/terminal）。
  - `get_session()` 回看时从 `done.json` 恢复 `status/metrics`。
  - 新增 `render_report(session)` 与 `GET /compare/{id}/report`：导出 Markdown
    差异报告（指标摘要、分版指标表、原生字段差异、错误），响应头带
    `Content-Disposition: attachment`。
- 前端：
  - 对比表单新增“历史视角”日期输入（留空=最新），请求体带 `as_of`；运行后显示
    `as_of` 徽标，`done` 后渲染“对比指标”四张卡 + 方向/闸门/终态变化 + 两版订单口径。
  - 指标块用 `<template x-if>` 包裹，避免 `metrics=null` 时 Alpine 求值报错。
  - compare_id 行新增“下载差异报告”，直链 `/compare/{id}/report`。
- 验证：
  - `compare.create_session('000001.SZ','1d',bars=20,as_of='2026-11-05')` 最新一根
    `ts_open` 对应 2026-11-05；`meta.as_of` 正确；`payload` 含 `as_of/metrics`。
  - `POST /api/pa-analysis/compare/frame`（TestClient，as_of=2026-11-05）200，回看
    `GET /compare/{id}` 的 `as_of` 一致。
  - `tests/pa_analysis/test_compare.py` 新增 2 例指标 + 1 例报告用例，6 个函数直接执行全过；
    AST/`node --check`/Jinja 通过；浏览器自检 **31/31**，报告
    `E:\jikeAI\code\pa_browser_out_p5`。
  - `GET /compare/{id}/report` 实测 200、`text/markdown`，正文含标题与 as_of。
- 未做：真实双 profile 的 as_of 实跑（仍省 token）；批量对比（P5-2）。

### 6.15 P5-2 串行批量对比（2026-11-10）

- 设计：不新增后端批量执行器，前端串行驱动现有 `POST /compare/frame` +
  `GET /compare/stream`；一项完成后再启动下一项，避免并发放大 token 流量。
- 硬上限：最多 3 个标的 × 2 个日期，合计 4 个组合；超过直接拒绝运行。
  单项失败即停、不自动重试；单项 15 分钟超时。
- 前端（`static/js/pa_analysis/compare.js`）：
  - 新增 `batchSymbols/batchDates/batchRows/batchRunning/batchStop`、
    `batchSymbolList/batchDateList/batchTooLarge/batchItems/batchCalls/batchTotalUsage`、
    `reportUrlFor()`、`startBatch/stopBatch/_batchOne/_batchUsage`。
  - 每个组合复用现有对比帧/ SSE 流程，完成后累计 usage；结果行带 compare_id、
    差异数、token 数与 Markdown 报告直链。
- 模板（`templates/pa_analysis.html`）：对比 tab 下新增可折叠“批量对比”区，
  标的/日期文本框、组合数 × 版本数 = 调用数提示、超限提示、开始/停止、
  结果表与说明。
- 验证：`node --check compare.js` 通过；Jinja 解析通过；`<div>`/`</div>` 406/406；
  浏览器自检 **32/32**（新增“批量对比已挂载”），报告
  `E:\jikeAI\code\pa_browser_out_p5c`。
- 未做：真实批量实跑（按用户要求控制 token）；批量任务不落独立汇总文件，
  关闭页面即停止；批量级汇总报告留到需要时再加。

### 6.16 P6 收口（2026-11-10）

- 离线测试：`python scripts/pa_run_tests.py` → **76/76 通过，14.14s**。
  之前卡住的 `agent_data/sessions` 文件锁本次未再出现（宿主进程/锁状态变化，
  未改业务代码）；`test_api_contract` 单独跑 5/5，适合锁复发时用来定位。
- 隔离 spike：`python scripts/pa_profile_spike.py` → 16/16；
  616/624 同帧 `frame_sha256=d49c0c58…926bea`，prompt hash 不同
  （616 `682e3faa…26edf`、624 `9c26c19c…f675d`）。
- 浏览器：`scripts/pa_browser_check.py` → **32/32**，12 tab、对比、批量区、
  实时刷新、持续跟踪、决策树交互全部通过；报告 `E:\jikeAI\code\pa_browser_out_p5c`。
- 清理：删除 P2/P4/P5 中间浏览器输出目录，仅保留 `pa_browser_out_p5c`；
  `pa_compare_out` 仅保留 P1 真实单 profile 会话 `cmp_20261110_194407_00a9c6`；
  删除失败/测试用 compare 会话；`pa_profile_spike_out` 保留作隔离证据。
- 真实双 profile 批量：**按 token 预算决定不跑**。两版已各自跑通一次真实两阶段
  （624：161.9s / 159,985 input；616：143,206 total），批量 UI 与串行调度
  已通过浏览器挂载/静态检查；真正需要时再按“小样本、最多 4 组合”执行。
- 结论：P0–P6 全部完成。剩余可选项只有真实双 profile 对比跑、批量级汇总报告、
  以及宿主全量 app 启动下的端到端验收（当前用最小渲染服务验证页面）。

### 6.17 审计后第一批修复：alignment + P1 快修（2026-11-11）

- 新增 `services/pa_analysis/alignment.py`，提供 `native/system/custom` 三档：
  - native 6.16 = experience 3 / effort max；6.24 = experience 0 / effort high；
  - system = 两版统一宿主设置；custom = 显式覆盖。
- 打通 `provider.build_settings`、`PARunner`、`profile_worker`、`compare.create_session`、
  `/compare/frame`、SSE `start/done`、`meta.json` 与 Markdown 报告。
- 对比页新增“对比口径”下拉与 badge；切换 mode/profile/标的/周期/as_of/alignment 自动清空旧结果。
- P1 快修：`fmtTime` UTC（修复 1h/15m +8h）、批量状态三态、单版本指标分支、diff 过滤 same、
  `create_session` profile 去重/上限、`trade_log` 按签名过滤 6.16 参数、`bar_count=150→100`、
  注释漂移与 `_t_chat3.py` 清理。
- 验证：`pa_run_tests.py` **78/78（15.43s）**；浏览器 **33/33**，报告
  `E:\jikeAI\code\pa_browser_out_alignment2`；6.16 native 构建保留 experience=3/effort=max。
- 未做：6.16 页面级一等化、演示自动连播、自动通知开关、对比图与主图同源、真实双 profile 实跑。

### 6.18 6.16 页面级一等化（2026-11-11）

- 主进程仍只加载 6.24 vendor；6.16 页面分析走 `profile_worker` 子进程，
  新增 `services/pa_analysis/profile_stream.py` 代理 `stream_profile/stream_chat/stream_resume`。
- `/stream` 增 `profile/alignment`；`/records`、`/records/{id}`、`/incremental`、`/cost`、
  `/demo/*`、`/chat/*`、`/resume*` 全部按 profile 取目录；`demo.py` 增 `records_dir` 参数；
  `web._light_runner(profile)` 按 profile 构造只读 runner。
- 前端顶部增“分析版本/分析口径”；`main.js` 对 PA API 自动注入 `profile`；切版本清空结果、
  重载帧/增量；记录/成本/演示/追问按版本隔离。
- 6.16 真实页面 stream：`000001.SZ / 1d / 20 根 / full`，185.3s，input 117,217 / output 21,255；
  阶段一 broad_channel/bullish/proceed，阶段二 不下单/55；记录
  `services/pa_analysis/records_616/2026-11-11_10-11-02_000001.SZ_1d.json`（559,631 B）。
- 616 追问/续跑已走独立 worker；fake worker 验证 chat `start/reasoning/content/reply/done`、
  resume `event/content/result/done`。616 批量扫描仍明确降级（需要独立 worker 池），
  UI 给出说明并禁用。
- 验证：浏览器 **35/35**（新增版本选择/切 6.16 断言），报告
  `E:\jikeAI\code\pa_browser_out_profile2`；`pa_run_tests.py` **82/82（13.38s）**，
  其中新增 `tests/pa_analysis/test_profile_stream.py` 4 例；
  AST 10 文件、`node --check app.js/compare.js/main.js` 通过。
- 未做：真实双 profile 批量、全量 `app.py` 启动端到端；6.16 批量扫描由 6.21 补齐。

### 6.19 演示自动连播 + 下单机会自动通知开关（2026-11-11）

- 演示自动连播：`app.js` 新增 `demoAutoPlay/demoQueue/demoIndex/_demoNextTimer`；
  `startDemo(recordId, auto)` 手动入口会清连播队列，`startDemoAuto()` 拉当前 profile 的
  `/demo/records?limit=20` 并按顺序回放；`done` 后 1.4 秒切下一条，播完 toast
  “演示连播完成”；`stop()/切版本/停止连播` 都会清理定时器。控制栏新增「自动连播」按钮与
  “连播中 n/N + 停止连播”提示。
- 下单机会自动通知：`services/pa_analysis/trade_log.py` 新增 `save_config()`（只接受
  `enabled/min_confidence/notify_enabled/notify_channels`，通道白名单 feishu/pushplus，
  原子写 `agent_config/pa_trade_log.json`）；`GET/POST /trade-log/config` 暴露当前配置与
  通道就绪状态；前端决策 tab 新增“下单机会自动推送”复选框与最低信心输入，保存即持久化。
  默认仍为关闭，保持“显式开启后才自动外发”的安全口径。
- 验证：`node --check app.js`、AST（trade_log/routes）、Jinja 通过；
  `pa_run_tests.py` **82/82（21.16s）**；浏览器 **38/38**（新增自动连播按钮、自动通知配置、
  配置加载 3 项），报告 `E:\jikeAI\code\pa_browser_out_demoauto2`。
- 未做：真实点一次自动连播观察跨记录切换（需回放完整记录，耗时较长）；真实开启自动通知
  外发（需先在 `agent_config/pa_notify.json` 配置通道）。

### 6.20 对比图与主图视觉同源（2026-11-11）

- `static/js/pa_analysis/compare.js` 的 `drawPane()` 对齐 `app.js` 主图：
  - 蜡烛颜色改为 `#e11d48` / `#059669`，EMA20 `#f59e0b` 宽 1.4；
  - 未收盘棒用空心圆 + “未收盘”标记（读 `frame.bars[].closed`）；
  - stage1 `support_levels/resistance_levels` 画支撑绿/阻力红，区间画矩形带，单值画虚线，右侧标原文，各取前 3；
  - 决策价位线统一为入场 `#2563eb`、止损 `#dc2626`、TP1 `#059669`、TP2 `#047857`，右侧标价位；
  - 序号按 5/10 根抽稀标 `#N`。
- 冒烟：伪造 20 根帧 + 两版 view → `shapes=6`、`annotations=10`、`traces=3`（含未收盘 1 条），
  支撑区间/阻力线/四价位线均出现。
- 浏览器复跑 **38/38**，报告 `E:\jikeAI\code\pa_browser_out_chartparity`。
- 未做：把两处图表代码抽成共享 `PAChart` 模块（当前为视觉同源、代码仍各一份）；
  hover 竖线价格标签；真实双 profile 图对照。

### 6.21 6.16 批量扫描 worker 池（2026-11-11）

- `services/pa_analysis/scan.py`：
  - 新增 `_row_from_view()`，把单票 view → 表格行集中；行带 `profile`。
  - 新增 `_scan_worker_command(profile)` 与 `_scan_one_worker()`：616 每票起一个
    `profile_worker.py` 子进程，父进程取一次帧后把 `frame_to_payload()` 传入，逐行读 stdout，
    取 `type=result` 的 view；stderr 保留尾部 80 行；`cancel_event` 置位时 terminate。
  - `_scan_one()` 增 `profile/alignment/cancel_event`：624 仍进程内 `PARunner`，616 走子进程。
  - `_run_codes()` 增 `profile/alignment`；616 强制 `pool_size=1`；取消事件透传。
  - `_payload()` 记录 `profile/alignment`；`CONFIG_DEFAULTS` 增 `profile/alignment`，
    `load_config/save_config` 规范化，616 强制 workers=1；`run_scan_sync` 支持 profile/alignment；
    `scan_stream/_stream_scan` 增参数并在 `start` 事件带 profile/alignment。
- `routes/pa_analysis/__init__.py`：`/scan/stream` 去掉 616 400，增 `alignment`，透传；
  `ScanConfigBody` 增 `profile/alignment`，`POST /scan/config` 持久化。
- `static/js/pa_analysis/app.js`：`startScan()` 对 616 不再直接拒绝；请求带 `profile/alignment`，
  616 `workers` 固定 1；`saveScanAuto()` 保存当前 profile/alignment。
- `templates/pa_analysis.html`：扫描按钮不再按版本禁用；提示改为“6.16 按单票 worker 串行执行”。
- 验证：
  - fake worker 单票：`_run_codes(profile=616, workers=2)` 产出 1 行 `status=ok/profile=616/record_id`；
  - `scan_stream(profile=616)` 事件 `start/item/progress/summary/done`，`start` 中 `workers=1`、
    `profile=616`；
  - `GET /scan/stream?profile=616&symbols=999999.XX` 返回 200，事件含 `"profile": "616"`、`done`；
  - `pa_run_tests.py` **84/84（16–18s）**，新增 `tests/pa_analysis/test_scan_profile.py` 2 例；
  - 浏览器 **38/38**，报告 `E:\jikeAI\code\pa_browser_out_scan616`。
- 未做：616 真实批量（多票、会调模型，按 token 预算未跑）；616 扫描结果与 624 的成本/记录聚合
  仍分目录；`scan.py` 的 worker 编排尚未抽到公共模块。

### 6.22 结构清理：死代码、公共 worker、数据目录（2026-11-11）

- 删除 6.16 vendor 死代码：`vendor_616/pa_agent/gui/`（39 py）、`main.py`、`app_context.py`；
  `vendor_616` 剩 90 个 py。删除 `vendor_616/prompt_engineering/` 副本（26 文件/448KB）。
- 6.16 `config/paths.py` 改为 `ASSET_ROOT = PROJECT_ROOT.parent`，默认读
  `prompts_616 / records_616 / experience_616`；不再依赖 vendor 内副本。
- 新增 `services/pa_analysis/worker_proxy.py`：统一 `worker_command`、`start_worker`、
  `run_worker_sync`（Popen + stderr 尾部 + stdout 队列 + 取消）。
  `compare.py`、`scan.py`、`profile_stream.py` 均改用它，三处重复 Popen 收敛。
- 新增 `services/pa_analysis/data_paths.py`：`PA_DATA_DIR / PA_CONFIG_DIR / PA_TRADE_DIR /
  PA_SCAN_DIR` 统一入口，默认路径与历史完全一致（不迁移）。
- 验证：`pa_run_tests.py` **86/86（17.97s）**（新增 `test_worker_proxy.py` 2 例）；
  `pa_profile_spike.py` 16/16；浏览器 **38/38**（`pa_browser_out_cleanup`）。
- 仍未做：`web.py`/`runner.py` 拆分、共享 `PAChart`、616 真实多票扫描。

### 6.23 结构拆分：record_view / web_records（2026-11-11）

- `runner.py` 的“记录→前端视图”整段抽到 `services/pa_analysis/record_view.py`：
  `prompt_composition / _library_chars / _record_id / _prompt_files / _trader_equation /
  record_to_view`；runner 只保留装配与编排，底部重新导出旧名字，外部 import 不变。
- `web.py` 的只读记录负载抽到 `services/pa_analysis/web_records.py`：
  `_light_runner / _empty_settings / records_payload / cost_payload / record_payload /
  chat_open_payload / notify_* / writeback_payload / demo_*_payload / resume_plan_payload`。
  `web.py` 顶部重新导出，routes 与 profile_stream 无需改 import，SSE 流仍留在 web。
- 规模：`runner.py` 约 1,137 行（原 1,381）；`web.py` 约 1,012 行（原 1,335）；
  新增 `record_view.py`、`web_records.py`。
- 验证：`AST_OK`；`pa_run_tests.py` **86/86（18.20s）**；浏览器 **38/38**
  （`E:\jikeAI\code\pa_browser_out_split`）。
- 仍未做：共享 `PAChart`、616 真实多票扫描、全量 `app.py` 启动验收。

### 6.24 共享 PAChart：主图/对比图同一套语法（2026-11-11）

- 新增 `static/js/pa_analysis/chart.js`（`window.PAChart`）：
  `fmtTime`（UTC 语义，日线/分钟一致）、`parseLevel`（价位/“5380-5400”区间）、
  `build(candles, view, options)` 统一产出蜡烛、EMA20、未收盘空心、S/R 带/线、
  入场/止损/TP1/TP2、`#N` 序号抽稀、hover 模板与 layout。
- `app.js.drawChart()` 与 `compare.js.drawPane()` 都改为调用 `PAChart.build`，
  主图/对比图不再各自维护一份 Plotly 代码；`compare.fmtTime` 委托给 `PAChart`。
- 模板在 `app.js` 前加载 `chart.js`；主图高度 520、对比图 320 由 options 控制。
- 规模：`app.js` 2,269→1,984 行；`compare.js` 598→545 行；`chart.js` 152 行。
- 验证：`node --check` 三个文件通过；`PAChart.build` 冒烟 20 根假帧
  `traces=3 / shapes=6 / annotations=10`；浏览器 **38/38**
  （`E:\jikeAI\code\pa_browser_out_chart3`）；全量测试 86/86。
- 仍未做：616 真实多票扫描、全量 `app.py` 启动验收。

### 6.25 全量 app 验收 + 6.16 真实扫描（2026-11-11）

- 全量入口：`python app.py --port 7900 --no-auto-port` 启动成功；
  `/api/pa-analysis/profiles` 200；浏览器自检 **38/38**
  （`E:\jikeAI\code\pa_browser_out_fullapp`），0 JS 异常 / 0 console error。
- 6.16 真实单票扫描（`profile=616`、`alignment=native`、`000001.SZ`/1d/20 根、1 worker）：
  463.5s，input 116,844 / cached 0 / output 38,151；阶段一 `normal_channel/bullish/proceed`；
  阶段二 `限价单/做多`，entry 11.62 / SL 11.41 / TP1 11.89，confidence 52，terminal `trade`；
  记录 `records_616/2026-11-11_13-15-38_000001.SZ_1d.json`（612,730 B；后因续跑碰撞测试误删，见 6.26）。
- 扫描输出 `outputs/pa_scan/2026-11-11_13-15-34.json`（1 行 ok）。
- 发现并修复 6.16 记录文件名 bug：`vendor_616/pa_agent/records/pending_writer.py`
  的 `%H-%m-%S` 把月份当分钟，已改 `%H-%M-%S`；本次旧文件已按 record_id 改名对齐。
- 验证：`pa_run_tests.py` **86/86（20.43s）**；`load_record('2026-11-11_13-15-38_000001.SZ_1d')` 成功。
- 仍未做：6.16 真实追问/续跑、真实双 profile 对比、桌面设置项补齐。

### 6.26 6.16 真实追问 + 续跑（2026-11-11）

- 追问：`profile_stream.stream_chat(profile=616, record_id=..., message="请用一句话总结当前结论")`
  14.7s，usage 10,960 / cached 9,344 / completion 229；SSE `start/reasoning/content/reply/done` 正常。
- 续跑：完整记录正确返回 `ResumeUnavailable`；用合成 partial 验证
  `resume_plan(..., resumable=true)` → 258.3s 完成，事件 `Stage2Done/RecordSaved/result/done`；
  结果 `不下单 / reject / confidence 55`，`usage_total` 181,991 / cached 65,024 / completion 58,030。
- 修复 4 个 6.16 兼容问题：
  1. `profile_worker._run` 的 chat/resume 分支先插 project root + vendor、设
     `PA_PROFILE/PA_PROMPTS_DIR/PA_EXPERIENCE_DIR/PA_RECORDS_DIR`，再分派；
  2. `_run_chat` 的 `datafeed.build_frame` 不再传不存在的 `refresh` 参数；
  3. `resume.py` 按 `inspect.signature` 过滤 `build_stage2_continuation` / `JsonValidator.validate`
     的 6.16 不支持参数；
  4. 两版 `free_chat._derive_record_id` 的 `%H-%m-%S`（月份当分钟）改 `%H-%M-%S`，
     追问 sidecar 与 record_id 对齐。
- 事故与修复：合成 partial 复用原记录时间戳，旧 `_save_in_place` 先写
  `records/13-15-38.json` 再 `unlink`，把原记录删掉。已改为“写入临时目录 → 复制回原文件名”，
  不再删除同时间戳文件；新增回归测试 `test_save_in_place_does_not_delete_colliding_record`。
  原记录已不可恢复；原 stage1 + 合成 stage2 保存在
  `outputs/pa_test_artifacts/2026-11-11_616_followup_resume/`，未伪装成原记录。
- 验证：`pa_run_tests.py` **87/87（21.81s）**。

### 6.27 Web 设置面板（2026-11-11）

- 后端：
  - `prefs.py` 新增 `ui()` / `save_ui()`，管理 5 个页面级参数：`live_refresh_ms`（1000–10000）、
    `demo_auto_delay_ms`（300–5000）、`tree_play_ms`（300–3000）、`context_warning_pct`（50–95）、
    `default_bars`（20–300）；只写 `agent_config/pa_analysis.json`，不改上游 `Settings`。
  - `GET/POST /api/pa-analysis/ui-config`；`config_payload` 返回 `ui`。
  - `GET /api/pa-analysis/prompts?profile=` 列只读提示词；`GET /api/pa-analysis/prompts/content`
    校验文件名/扩展名/父目录，拒绝路径穿越。
- 前端：
  - `app.js` 增加 `uiCfg`、`promptLibrary/promptName/promptContent` 与
    `loadSettings/loadUiConfig/saveUiConfig/loadPromptFiles/openPrompt`；
    实时刷新间隔、演示连播间隔、决策树播放间隔、上下文告警阈值、默认根数均改为读 `uiCfg`。
  - 新增「设置」tab（第 13 个）：通用参数、模型只读卡（模型/接口/推理强度/上下文/别名）、
    提示词列表 + 只读正文。
  - 修复 `promptFiles` 与既有 getter 同名导致的状态覆盖；提示词列表改用 `promptLibrary`。
- 验证：AST、`node --check app.js`、Jinja；API TestClient（读写/默认值/提示词/路径穿越 400）；
  `pa_run_tests.py` **87/87（18.28s）**；浏览器 **41/41**（`pa_browser_out_settings4`），
  含设置面板、提示词列表、提示词正文断言，0 JS 异常 / 0 console error。
- 仍未做：真实双 profile 对比、616 真实多票扫描、hover 价格标签、`web.py`/`runner.py` 继续拆分。

### 6.28 真实双 profile 对比（2026-11-11）

- 会话 `cmp_20261111_152644_a69aef`：`000001.SZ / 1d / 20 根 / balanced / alignment=native`，
  616 与 624 各起一个 worker，同一帧 `frame_id=3fdebb819f44…`。
- 结果：
  - 624：`broad_channel / bullish / proceed`，阶段二 `不下单`，终态 `wait`，信心 45；
    usage input 162,463 / cached 52,224 / output 11,719。
  - 616：`normal_channel / bullish / proceed`，阶段二 `不下单`，终态 `reject`，信心 55；
    usage input 117,594 / cached 0 / output 28,392。
- 指标：10 字段，相同 4 / 差异 6 / 缺失 0；方向、闸门、决策类型未变，终态变化；
  信心差 10，RR 差 null。差异集中在周期分类、备选周期、信心、终态、下一周期预测、
  策略文件集合。
- 已知记账 bug：两侧 `result` 落盘后 `compare._pump` 仍引用已移除的 `stderr_thread`，
  触发 `NameError`，使该会话 `status=partial`。已删除该行并新增
  `test_pump_after_result_keeps_session_clean` 回归用例；未重跑模型（结果与用量已完整落盘）。
- 注意：该会话的 `done.json` 保留 `partial` 状态与两条错误，作为 bug 证据；
  两个 `616.json` / `624.json` 的视图完整可用，报告可正常生成。
- 验证：`pa_run_tests.py` **88/88（16.02s）**。

### 6.29 web.py / runner.py 继续拆分（2026-11-12）

- `runner.py` 尾部（校验旁车、记录 ID/摘要、facet、阶段二基准、短路成本估算）
  抽到 `services/pa_analysis/runner_reports.py`；`runner.py` 776 行，
  `runner_reports.py` 387 行，runner 重新导出旧名字，`web_records`/测试 import 不变。
- `web.py` 的帧/快照层抽到 `services/pa_analysis/web_frame.py`：
  快照指纹与登记、帧缓存、根数收敛、K 线日期、帧构建、蜡烛负载、`frame_payload`、
  `bar_status_payload`；`web.py` 994 行，`web_frame.py` 206 行，web 顶部重导出。
- 拆分中曾把 `_sse` 误移进 `web_frame.py` 且未重导出，导致演示回放 SSE 报
  `NameError: name '_sse' is not defined`；已把 `_sse` 恢复到 `web.py`。
- 验证：`AST_OK`、`IMPORT_OK`；`pa_run_tests.py` **88/88（13.74s）**；
  浏览器 **41/41**（`E:\jikeAI\code\pa_browser_out_split3`），0 JS 异常 / 0 console error。
- 未做：`web.py` 的 SSE 会话流程（analysis/chat/demo/resume）仍集中在一个文件；
  `runner.py` 的 `PARunner` 类仍约 640 行；6.16 多票真实扫描、provider 写配置。

### 6.30 SSE 流程拆分（2026-11-12）

- 新增 `services/pa_analysis/web_stream.py`：`_sse`、`stream_response`、
  `_stream_analysis`、`_safe_provider`、`chat_stream_response`、`_stream_chat`、
  `demo_stream_response`、`_stream_demo`、`resume_stream_response`、`_stream_resume`。
- `web.py` 只保留 REST 负载/配置/策略开关等；从 `web_stream` 重新导出旧名字，
  routes 与 `profile_stream` 的 import 不变。
- 规模：`web.py` 994→322 行；`web_stream.py` 725 行；`web_frame.py` 206 行。
- 验证：`AST_OK`、`IMPORT_OK`；`pa_run_tests.py` **88/88（14.03s）**；
  浏览器 **41/41**（`E:\jikeAI\code\pa_browser_out_split4`），0 JS 异常 / 0 console error。
- 未做：`web_stream.py` 的四个 SSE 生成器仍各自维护队列/取消样板；可再抽
  `_sse_worker` 公共函数；`PARunner` 仍约 640 行。

### 6.31 全量 app 41 项复验 + 真实双 profile 干净双跑（2026-11-12）

- 全量 `python app.py --port 7901 --no-auto-port` 启动，浏览器 41/41，
  0 JS 异常 / 0 console error；报告 `E:\jikeAI\code\pa_browser_out_fullapp41`。
- 第一次双跑 `cmp_20261112_150122_4cebd4`：624 成功，616 阶段一 400：
  `max_tokens (current value: 524288) must be between 0 and 393216`。
  根因：6.16 `_provider_max_output_tokens()` 只对 `api.deepseek.com` 原生域名
  封顶 393216；opencode 网关落到 `_PRACTICAL_UNLIMITED_MAX_TOKENS=524288`。
  已在 `vendor_616/pa_agent/ai/deepseek_client.py` 增加
  `if _is_deepseek_model(model): return _DEEPSEEK_MAX_OUTPUT_TOKENS`；
  单元验证 `MAX 393216`。624 已有 `settings.max_output_tokens` 覆盖，不受影响。
- 第二次双跑 `cmp_20261112_150355_2fe04e`：status=done，errors={}。
  - 616：`normal_channel / bullish / proceed`；阶段二限价做多，entry 11.62，
    SL 11.41，TP1 11.86，RR 1.14，win 55，confidence 56，terminal `trade`；
    usage input 116,342 / cached 14,336 / output 26,259。
  - 624：`trending_tr / bullish / proceed`；阶段二不下单，terminal `wait`，
    confidence 40；usage input 162,976 / cached 104,448 / output 12,370。
  - 指标：13 字段，same 3 / different 7 / missing 3；decision_changed=true，
    direction_changed=false，gate_changed=false，terminal_changed=true，
    confidence_delta=16。
  - 报告：`outputs/pa_reports/cmp_20261112_150355_2fe04e.md`。
- 全量测试 88/88；双跑未再重跑，作为本轮最终验收证据。

### 6.32 6.16 多票扫描：第一次范围被配置池覆盖（2026-11-12）

- 第一次尝试 `run_scan_sync(profile="616", symbols="000001.SZ,600519.SH",
  timeframe="1d", bars=20, workers=1, alignment="native")` 未传 `pool`，
  `run_scan_sync` 从 `pa_scan.json` 读到配置池并优先使用，实际扫的是
  配置池（首条 `300308.SZ`），不是传入的两只票。
- 发现范围扩大后立即取消；本次不计入成功，也没有证据表明网关挂起。
- 防护：`worker_proxy.run_worker_sync` 增加 `timeout_s`；`scan.py`
  默认 `PA_SCAN_WORKER_TIMEOUT_SEC=900`，超时 terminate 并报
  “worker 超时（900s）”，避免线程池被永久占住；新增超时用例，
  `pa_run_tests.py` **89/89（14.09s）**。
- 结论：用 `symbols` 时必须同时传 `pool="manual"`；单票真实扫描此前
  已通过（`2026-11-11_13-15-38_000001.SZ_1d`）。

### 6.33 6.16 两票真实扫描（2026-11-12，通过）

- 参数：`profile="616"`、`alignment="native"`、`pool="manual"`、
  `symbols="000001.SZ,600519.SH"`、`limit=2`、1d、20 根、1 worker、
  `alias="deepseek"`（用快速模型验证多票编排，非生产默认别名）。
- 结果 `scan_id=2026-11-12_15-30-17`：
  - total 2 / ok 2 / trades 1 / waits 1 / skipped 0 / errors 0；
  - input 249,673 / cached 128,000 / output 72,351；elapsed 427.5s。
- 行结果：
  - `000001.SZ`：broad_channel / bullish / proceed / 限价单做多；
  - `600519.SH`：normal_channel / neutral / proceed / 不下单。
- 落盘记录：`2026-11-12_15-30-20_000001.SZ_1d.json`（634,117 B）、
  `2026-11-12_15-32-57_600519.SH_1d.json`（658,673 B）；
  扫描文件 `outputs/pa_scan/2026-11-12_15-30-17.json`。
- 结论：多票 worker 串行编排、逐票取帧、结果聚合、记录落盘已真实验证。

### 6.34 SSE 桥接与 runner 记录查询收口（2026-11-12）

- `web_stream.py` 新增 `_SseBridge`：统一队列、`push/finish`、线程启动与 `drain`；
  `_stream_analysis`、`_stream_chat`、`_stream_resume` 共用，三个生成器不再各自
  维护 `loop/queue/push/finish` 样板。
- `runner.py` 的只读记录查询抽到 `runner_records.py`：
  `find_record_path/list_records/search_records/load_record`；`PARunner` 同名方法
  改为薄委托。
- 规模：`runner.py` 776→705 行；新增 `runner_records.py` 119 行；
  `web_stream.py` 725→722 行。
- 验证：`AST_OK`/`IMPORT_OK`；fake SSE 冒烟覆盖 analysis（start/warn/frame/
  reasoning/result/done）、chat（frame/start/content/reply/done）、resume
  （start/resume/content/result/done）；`pa_run_tests.py` **89/89（16.79s）**；
  全量 app 浏览器 **41/41**（`E:\jikeAI\code\pa_browser_out_struct2`），
  0 JS 异常 / 0 console error。
- 仍未做：6.16 生产默认模型多票扫描（明确不再用快速别名降本）；
  `PARunner` 编排本体仍较大。

### 6.35 最终验收整改：根数上限 + 速度预设（2026-11-12）

- S1：K 线根数上限 300 → 5000（`web_frame.MAX_BARS`、`prefs.default_bars` 夹取、
  路由 bars `le`、模板输入、`app.js` 回退）。
- S3：新增快速/标准/深度三档预设（50/low/thinking off、100/high、200/max），
  套用后自动切 `custom` 口径；`/stream`、`web_stream`、`profile_stream`、
  `profile_worker` 已打通 `thinking` / `reasoning_effort`。
- S2/S4/S5 按用户确认保留：飞书通知不附图、实时刷新默认 3 秒、自动通知默认关闭。
- 验证：`AST_OK`、`node --check app.js`、Jinja；`pa_run_tests.py` **89/89（21.95s）**；
  浏览器 **42/42**（`E:\jikeAI\code\pa_browser_out_presets`），新增“速度预设-快速已生效”断言；
  0 JS 异常 / 0 console error。
- 未验证：真实模型下 `thinking=false` 的网关接受度（未消耗 token 实跑）。

### 6.36 股票代码/名称联想 + 页面语义说明（2026-11-12）

- 新增 `GET /api/pa-analysis/symbols/search?q=&limit=12`：调 `lib.stock_utils.search_stocks`
  查代码/名称；数据库异常时回退 `normalize_code` 单条，页面不阻断。
- 页面股票输入改为自定义下拉：输入代码或名称（如 `600519` / `茅台`）180ms 防抖联想，
  展示完整代码 + 名称 + 行业；上下键/回车选择，选择后写入 `.SH/.SZ/.BJ` 完整代码；
  空输入聚焦时仍显示最近记录。
- 使用说明补充“K 线根数是什么、历史视角/回放/批量/持续跟踪的区别”，明确：
  每次提交取截至最新已收盘的最近 N 根；历史视角是单点复盘；回放不重调模型；
  批量是多个单点；持续跟踪是逐根再次提交，不是自动逐日滚动回测。
- 验证：API `600519`→`600519.SH 贵州茅台`、`茅台`→同一结果、`6005` 前缀可联想；
  `pa_run_tests.py` **89/89（20.45s）**；浏览器 **43/43**（`E:\jikeAI\code\pa_browser_out_symbol`），
  新增“股票联想（名称→代码）”断言，0 JS 异常 / 0 console error。

