# PA 复刻一致性审核（Parity Audit）

> 目的：先证明"复刻得对不对"，再谈"适配得好不好"。
> 结论：当前实现存在 **2 处意外不一致（真 bug）**、**4 处我引入的参数偏离**、**7 项功能缺失**、**3 项语义等价性未验证**。
> 状态：审核已完成（静态比对 + 默认值实测）。**本文记录的是审核当时的发现**；
> 处置结果与逐项证据见 [`docs/PA复刻一致性-差异登记表.md`](./PA复刻一致性-差异登记表.md)。
>
> 处置摘要（2026-11-04）：
> - A1 / A2 两处真 bug 已修复并实测（交易取向严格校验、`snapshot_id` 快照冻结）；
> - B1 / B2 / B3 四项参数偏离已回滚为上游默认（`retry_max=3`、`disable_truncation_repair=False`、`experience_max_entries=0`、`enable_next_bar_prediction=False`）；
> - 语义等价性已补证：83 个文件哈希一致 / 7 个补丁全部登记；system prompt 逐字相同，user prompt 去掉 681 字符注入块与「状态」列后逐行一致；
> - 功能缺失中「增量分析 / 等待收盘 / 原始 tab / 调试 tab」仍未做（属优化方案 P1/P2）。

---

## 0. 为什么需要这一层

原方案（`价格行为分析-全面优化方案.md`）直接从"适配"讲起，隐含假设是"复刻本身没问题"。
但复刻是手写的，不是照搬 GUI，必然存在**未察觉的偏离**。一旦偏离混进适配改动里，后面所有调优都无法归因：
分不清是"模型变准了"还是"因为我们少传了一段提示词"。

因此顺序必须是：

```
复刻 → 审核一致性 → 修正意外偏离 → 登记有意偏离 → 再做适配/优化
```

---

## 1. 审核方法

| 层次 | 做法 | 覆盖 |
| --- | --- | --- |
| 静态比对 | 逐个构造函数/配置项，对比上游 `Settings()` 默认值与我方 `build_settings()` | 已完成 |
| 契约比对 | 上游 GUI 的每个交互动作 → 找对应内核调用 → 查我方是否等价调用 | 已完成 |
| 数据对照 | 同一份 K 线分别过上游 `data.snapshot` + `ai.kline_features` 与我方输出，diff | 待做 |
| 黄金对照跑 | 同一 frame 分别走上游 `TwoStageOrchestrator` 与 `PARunner`，diff stage1/stage2 JSON | 待做 |

上游 GUI 只是壳，`TwoStageOrchestrator` 本身是纯 Python（`tools/run_live_two_stage_smoke.py` 即为无 GUI 参考实现），
所以"黄金对照跑"技术上可行，不需要启动 Qt。

---

## 2. 意外不一致（真 bug，必须修）

### A1 — `stance` 枚举值错误，极度激进静默退化为保守

| 项 | 内容 |
| --- | --- |
| 位置 | `services/pa_analysis/web.py:170-175` |
| 现状 | 页面下发 `{"value": "very_aggressive", "label": "极度激进"}` |
| 实测 | `normalize_stance("very_aggressive")` → `"conservative"`；正确值是 `extreme_aggressive` |
| 后果 | 用户选"极度激进"（该档位**禁止输出不下单**），实际得到最保守档位，行为完全相反且无任何报错 |
| 修复 | 值改为 `extreme_aggressive`，并在 `provider.build_settings` 里对非法值抛错而非静默回落 |

### A2 — 快照冻结机制缺失，图表与模型看到的不是同一份数据

| 项 | 内容 |
| --- | --- |
| 位置 | `services/pa_analysis/web.py:180-185`（`frame_payload` 默认 `refresh=True`）、`:291`（`_stream_analysis` 里 `refresh=True`） |
| 上游契约 | 提交分析时**冻结快照**，分析期间 K 线更新不影响本轮；GUI 有独立"图表实时更新"开关 |
| 我方现状 | 拉图重建一次、开始分析又重建一次，两次数据可能不同；`_frame_cache` 因此形同虚设 |
| 后果 | ① 用户看着 K1 收盘 1439 点开始分析，模型可能拿到 1445；② 跨收盘时两次分析窗口不同，记录无法复现 |
| 修复 | `/frame` 返回 `snapshot_id`（帧指纹），`/stream` 必须携带该 id 并复用同一帧；无 id 才重建 |

---

## 3. 我引入的参数偏离（需回滚或登记）

逐项对比 `Settings()`（上游默认）与 `build_settings()`（我方）：

| 配置项 | 上游默认 | 我方 | 影响 | 处置建议 |
| --- | --- | --- | --- | --- |
| `validation.retry_max` | 3 | **2** | 重试少一次，格式错误更容易直接失败 | 回滚为 3 |
| `validation.disable_truncation_repair` | False | **True** | 阶段一 JSON 截断后不再尝试修复 | 回滚为 False |
| `AIProviderSettings.max_output_tokens` | 393216（DeepSeek 通道）/ 524288（其他） | **128000** | 长 JSON 输出上限被压低 | 与上一项叠加=脆弱路径，建议回滚或调高 |
| `prompt.experience_max_entries` | 0（不注入） | **3** | 经验库一旦有样本就会注入 | 保留，登记为"有意" |
| `general.enable_next_bar_prediction` | False | **True** | 输出变长、成本上升 | 保留，登记为"有意" |
| `general.last_symbol/timeframe` | XAUUSDm / 15m | 000001.SZ / 1d | 仅记忆上次选择 | 合理适配 |

> **重点**：`disable_truncation_repair=True` 与 `max_output_tokens=128000` 单独看都合理，
> 叠加后形成"输出可能截断 + 截断不修复"的组合，是我在改配置时没有意识到的风险。

---

## 4. 功能缺失（上游有、我方无）

| # | 功能 | 上游实现 | 我方 | 定性 |
| --- | --- | --- | --- | --- |
| C1 | 增量分析 | `submit(..., previous_record, incremental_new_bar_count)` | 未接 | **应补**（省 60% token） |
| C2 | 等待 K 线收盘 | 提交前轮询收盘状态 | 未接 | **应补**（日线场景含义不同，改为"等 15:00 后"） |
| C3 | 「原始」tab | `debug_widget.py` 展示原始请求/响应 | 记录里 `stage1_messages/stage1_response/stage2_messages/stage2_response` 都在，**只是没渲染** | **应补**（纯前端） |
| C4 | 「调试」tab | 展示本轮加载的提示词文件、经验条数、token 明细 | 数据在 `strategy_files_used/experience_loaded/usage`，未渲染 | **应补**（纯前端） |
| C5 | 决策树可视化 | `decision_flow_viz.py` 1215 行 QGraphics 动画 | 无 | 有意不做（Web 端可用现成图库替代，另立项） |
| C6 | 通知 | `notify/` 飞书 + PushPlus | 无 | 暂不做（系统内已有通知中心） |
| C7 | 演示模式 | 内置样例数据 | 无 | 不做 |

---

## 5. 语义等价性未验证

| # | 项 | 怎么验 |
| --- | --- | --- |
| D1 | 策略路由结果是否一致 | `route_strategy_files(stage1_json)` 是纯函数：取一份真实 stage1 JSON 分别用上游与我方调用，diff 文件列表 |
| D2 | 程序预计算字段是否一致 | 同一份 K 线喂 `data.snapshot.compute_indicators` + `ai.kline_features`，与我方 K 线表/几何特征逐项 diff（bar_type、实体比、影线比、EMA20、ATR14） |
| D3 | 校验强度是否等价 | 构造 5 类非法输出（缺字段/类型错/纯文本/栅栏/自相矛盾），两边都应拦下；我方因 `disable_truncation_repair` 会在截断类上放宽 |

---

## 6. 审核暴露的方法问题

1. **没有偏离登记表**。6 处 vendor 补丁有注释，但"我改了哪些运行参数"没有台账，导致 A1 这种静默降级无人发现。
2. **没有对照组**。所有验证都是"跑通了"，没有一次是"和上游结果一致"。
3. **适配与复刻混在同一批改动里**（`ashare_flags`、数据口径块），事后无法判断某个结论差异来自模型还是来自我们的注入。

---

## 7. 修复优先级

| 级别 | 项 | 工作量 | 说明 |
| --- | --- | --- | --- |
| S0 | A1 stance 枚举 | 0.2 d | 行为完全相反，必须立即修 |
| S0 | A2 快照冻结 | 0.5 d | 决定记录可复现性 |
| S0 | 回滚 retry_max / truncation_repair，复核输出上限 | 0.3 d | 恢复上游容错 |
| S1 | D1 路由对照 + D2 预计算对照 | 1 d | 证明"算得一样" |
| S1 | 黄金对照跑（同 frame 双跑 diff） | 1 d | 唯一能证明"想得一样"的手段 |
| S2 | C3「原始」+ C4「调试」tab | 1 d | 纯前端，数据已就绪 |
| S2 | C1 增量分析 | 2 d | 成本收益最大 |
| S3 | C2 等待收盘、偏离登记表沉淀 | 1.5 d | |

---

## 8. 与优化方案的关系

原 `价格行为分析-全面优化方案.md` 的 P0–P3 全部是"适配与增强"。
本审核结论要求在其前面插入 **P-1（一致性）阶段**，并把每一项改动显式标注为：

- **无意偏离**（bug）→ 修回上游行为
- **有意偏离**（适配）→ 登记原因、影响面、回滚方法
- **功能取舍**（不做）→ 登记理由

只有 P-1 通过，"适配"才有意义。
