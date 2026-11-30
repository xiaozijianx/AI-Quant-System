# PA 双版本并排 · 前端契约（P0-6）

> 日期：2026-11-10
> 依据：`docs/PA双版本并排-阶段计划.md`、`docs/PA复刻差异-2026-11-10.md` 第 8.5/8.6 节
> 状态：P1 实现前冻结；实现时可加字段，不改已有语义。

## 1. 原则

1. **一套前端代码**，不按 6.16/6.24 分叉模板；版本差异只通过 `profile.capabilities` 与数据字段体现。
2. **同骨架、同图形语法**：单版本与对比模式共用同一组组件实例/渲染函数。
3. **对比只比原生差异**：宿主增强（A 股口径、质量块、状态列、SSE、成本等）两边都有，不进差异摘要。
4. **缺字段显式化**：能力矩阵没有的字段显示“该版本无此字段”，不静默留空。

## 2. 页面模式

| 模式 | profile 选择 | worker 数量 | 记录目录 | 说明 |
|---|---|---|---|---|
| `single` | 单选 616 / 624 | 1 | `records/`（624）或 `records_616/`（616） | 与当前页面行为一致 |
| `compare` | 固定 616 + 624 | 2（各一子进程） | `records/compare/<id>/` | 同一冻结帧，并排 |

- 模式切换只重建 pane，不刷新整页；`compare → single` 必须终止多余 worker。
- 对比模式不做增量分析；`mode` 只允许 `full`，前端隐藏增量/强制增量控件。
- 单版本模式保留现有增量、等待收盘、续跑、演示、扫描等全部宿主能力。

## 3. 布局与组件 id

```text
pa-shell
├─ pa-toolbar            品种/周期/根数/取帧/提交/取消/模式切换
├─ pa-compare-grid       compare 时两列；single 时一列
│  ├─ pa-pane-616        （compare 左列）
│  │  ├─ pa-pane-header  profile 标签 + capability 徽标
│  │  ├─ pa-chart
│  │  └─ pa-tabs
│  └─ pa-pane-624
│     ├─ pa-pane-header
│     ├─ pa-chart
│     └─ pa-tabs
├─ pa-diff               仅 compare：原生差异摘要
└─ pa-status
```

每个 pane 内的 tab 顺序固定：

1. `live` 实时（阶段一/二思考流 + token 条 + 重发）
2. `diag` 诊断
3. `decision` 决策（入场/止损/TP1/TP2/信心/方程）
4. `tree` 决策树
5. `future` 未来走势
6. `raw` 原始
7. `debug` 调试
8. `records` 记录（单版本）
9. `chat` 追问
10. `scan` 扫描（单版本；对比模式隐藏）
11. `cost` 成本（对比模式显示双列）

> 组件 id 只是契约名；实现可用 Vue/DOM 结构包裹，但 `data-pa-id` 必须保留，便于浏览器自检。

## 4. Profile 能力矩阵

```json
{
  "id": "616",
  "label": "6.16 稳但机会少",
  "version": "6.16",
  "capabilities": {
    "extra_gate": false,
    "structure_flip": false,
    "pattern_files_23_28": false,
    "next_cycle_prediction": true,
    "native_prompt_set": "6.16",
    "keep_analysis": true
  }
}
```

前端只读 `capabilities`，禁止写 `if (version === '6.16')`。字段缺失时：

- `extra_gate=false`：不显示“执行层闸门”开关/短路原因行；
- `structure_flip=false`：决策树不画结构翻转节点；
- `pattern_files_23_28=false`：调试 tab 的文件清单不出现 23–28；
- `next_cycle_prediction=false`：future tab 只显示下一根，不显示下一周期；
- `keep_analysis=false`：不显示“持续跟踪”开关。

## 5. 数据契约（P1 冻结）

### 5.1 查询 profile

`GET /api/pa-analysis/profiles` →

```json
{
  "profiles": [ { "id": "616", "...": "...", "available": true, "capabilities": {} } ],
  "default": "624"
}
```

### 5.2 对比帧

`POST /api/pa-analysis/compare/frame`（或 GET，参数同现有 `/frame`）→

请求体新增可选 `as_of`：`YYYY-MM-DD` 或带时间的 ISO 串；留空 = 最新。
请求体新增可选 `alignment`：`system`（默认，两版统一宿主设置）/ `native`（各版本上游默认）/
`custom`（显式覆盖）。响应、`meta.json`、SSE `start/done` 均回带该字段。

```json
{
  "compare_id": "cmp_20261110_184500_ab12",
  "frame_id": "sha256:...",
  "symbol": "000001.SZ",
  "timeframe": "1d",
  "bars": 100,
  "as_of": "2026-11-05",
  "alignment": "native",
  "frame": { "bars": [], "indicators": {} },
  "quality": {},
  "profiles": ["616", "624"],
  "metrics": {}
}
```

- 父进程只取一次帧，`frame_id` 为内容哈希；两个 worker 收到同一份 `frame`。
- 前端后续 `/compare/stream?compare_id=...` 不再重新取帧。

### 5.3 对比流

`GET /api/pa-analysis/compare/stream?compare_id=...`（SSE）事件：

| event | data | 说明 |
|---|---|---|
| `start` | `{compare_id, profiles, frame_id, as_of, alignment}` | 双 worker 已起 |
| `profile` | `{profile, phase}` | 某侧开始/结束 |
| `reasoning` | `{profile, stage, delta}` | 思考流 |
| `content` | `{profile, stage, delta}` | 正文流 |
| `result` | `{profile, view}` | 单侧最终结果 |
| `error` | `{profile, message}` | 单侧失败，另一侧继续 |
| `done` | `{compare_id, ok, as_of, alignment, diff, metrics}` | 双侧结束 + 差异摘要 + 指标 |

- 前端按 `profile` 分流到左右 pane；`done.diff` 直接渲染 `pa-diff`。
- 单侧失败不取消另一侧；`done.ok=false` 但保留已完成侧结果。

### 5.4 单版本流

沿用现有 `GET /stream`，增加可选 `profile` 参数（默认 624）与 `alignment`；SSE 事件形状不变，避免破坏现有前端。

- `profile=624` 走进程内 `_stream_analysis`；`profile=616` 走 `profile_stream` 子进程代理，
  事件仍为 `start/frame/warn/event/reasoning/content/result/error/done`，`result` 直接给 `view`。
- 同 profile 参数已覆盖：`/frame`、`/bar-status`、`/incremental`、`/records`、`/records/{id}`、
  `/cost`、`/demo/*`、`/chat/*`、`/resume*`；前端由 `main.js` 对 PA API 自动注入
  `profile=window.__PA_PROFILE__`，EventSource 手动带。
- 616 追问/续跑走 `profile_worker` 的 `action=chat/resume`；616 批量扫描走单票
  `profile_worker` 串行（并发固定 1），`/scan/stream?profile=616` 可用，`start` 事件带
  `profile/alignment/workers=1`。

### 5.5 批量对比（P5-2，前端串行）

- 不新增后端执行器；前端对每个组合串行调用 5.2 + 5.3，一项完成后再启动下一项。
- 硬上限：3 个标的 × 2 个日期、合计 4 个组合；超限不发起请求。
- 单项失败即停，不自动重试；单组合 15 分钟超时。
- 结果行只保留 `compare_id`、状态、差异数、usage、报告直链；不做批量级汇总文件。
- 关闭页面即停止；与单次对比共用同一套 `records/compare/<id>/` 存储。

## 6. 差异摘要字段

只比较原生策略/编排输出：

- `stage1.cycle_position`、`stage1.direction`、`stage1.gate_result`
- `stage2.order_type`、`order_direction`、`entry_price`、`stop_loss_price`、`take_profit_price`、`take_profit_price_2`
- `trade_confidence`、`terminal.outcome`
- `next_cycle_prediction.cycle` / `direction`（存在时）
- `strategy_files_used` 的原生文件差异（23–28 只在 624 出现）

不比较：token 用量、耗时、prompt 字符数、数据质检、宿主增强字段。

差异摘要每条包含：`field`、`left`、`right`、`kind`（`native` / `missing` / `same`）。`same` 默认折叠。

## 7. 状态机

```text
idle
  └─ frame_ready（取帧成功，frame_id 固定）
       ├─ single_running → single_done / single_error
       └─ compare_running → compare_done / compare_partial
```

- `frame_ready` 之前禁用提交；
- `compare_running` 时禁用取帧/切换品种/周期；
- `cancel` 双发到两个 worker，收到两侧 `done` 后回 `idle`；
- 页面卸载/切模式必须 abort SSE 并终止 worker（父进程负责）。

## 8. 验收清单

- [ ] 单版本 616 / 624 各能完成一次全量分析，tab 结构一致。
- [ ] 对比模式两侧 chart 同一 `frame_id`，缩放/十字光标联动。
- [ ] `capabilities.extra_gate=false` 的 pane 不出现闸门开关/短路行。
- [ ] 6.16 pane 的调试文件清单无 23–28；6.24 pane 有。
- [ ] 单侧失败时另一侧结果仍可查看，`done.ok=false`。
- [ ] 对比模式不出现增量/扫描控件；单版本模式保留。
- [ ] 切换 `compare → single` 后进程列表只剩一个 PA worker。
- [ ] 记录分别落到 `records/compare/<id>/` 与单版本目录，meta 带 `profile`。

## 9. P0 已知偏差

- 6.16 代码已落 `services/pa_analysis/vendor_616`（90 py），提示词在 `prompts_616`；能力矩阵已按 6.16 实测填写。
- 6.16 worker 依赖最小 PyQt6 stub（`profile_worker.py` 内联）；正式落位时替换为 `util/qtcompat.py` 补丁，行为不变。

## 10. 页面设置（2026-11-11）

- `GET/POST /api/pa-analysis/ui-config`：页面级参数（刷新/连播/树播放/上下文告警/默认根数），
  只写 `agent_config/pa_analysis.json`，不改上游 Settings。
- `GET /api/pa-analysis/prompts?profile=624|616`：只读列提示词；
  `GET /api/pa-analysis/prompts/content?profile=&name=`：只读正文，拒绝路径穿越。
- 第 13 个 tab「设置」：通用参数、模型只读卡、提示词浏览；模型卡不显示 API Key。
- 所有 PA REST 由 `main.js` 自动追加 `profile`；EventSource 由 `app.js` 显式带 `profile`。

## 11. 速度预设（2026-11-12）

- 工具栏「快速 / 标准 / 深度」分别套用 50 根/low/thinking off、100 根/high/thinking on、200 根/max/thinking on。
- 套用后 `alignment` 自动切 `custom`，并在 `/stream` 查询串显式带 `thinking` 与 `reasoning_effort`；
  `system`/`native` 口径不发送显式 effort，避免覆盖口径策略。
- `max bars` 统一上限 5000（分析、扫描、设置默认根数、对比）。