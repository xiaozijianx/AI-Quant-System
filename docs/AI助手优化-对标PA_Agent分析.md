# AI 助手优化分析：对标 PA_Agent

> 分析对象：`third_party/智能体项目/PA_Agent6.24（激进但机会多）/PA_Agent`
> 对比对象：本项目 `agent/`（Charles，复刻 cline 的通用助手）
> 目标：找出 PA_Agent 里真正值得移植的机制，给出可落地的优化路径

---

## 一、结论先行

PA_Agent 值得学的**不是**"Agent 技术"——它甚至不是 ReAct Agent，没有工具调用循环、没有自主规划、没有多轮环境交互。它值得学的是另一件事：

> **把大模型的自由文本输出，关进一个可校验、可重试、可审计的笼子里。**

Charles 现在的问题不在"Agent 骨架"。循环、工具、上下文压缩、记忆、MCP、审批、遥测，这些 cline 有的它基本都有，而且实现得比多数开源项目扎实。真正的短板在另外两层：

1. **输出治理层**：模型输出错了，系统只是"把错误原样回显给它看"，没有分类、没有针对性反馈、没有防作弊、没有降级路径。
2. **提示词编译层**：所有任务共用一份大 system prompt + 按文件路径激活的 rules，而不是"按任务状态动态装配"。

因此建议的优先级是：**输出治理 > 提示词装配 > 经验沉淀 > 推理可审计**，而不是去重构 Agent 循环。

---

## 二、PA_Agent 的形态定位

| 维度 | PA_Agent | Charles（本项目 agent/） |
|---|---|---|
| 形态 | 单任务、两阶段、结构化推理流水线 | 通用 ReAct Agent，多轮工具调用 |
| 谁决定下一步 | 程序（固定 Step 1→17） | 模型（工具调用驱动） |
| 输出 | 严格 JSON，jsonschema 校验 | 自由文本 + 工具调用 |
| 失败处理 | 错误分类 → 定向重试 / 程序降级 | 回显错误 → 模型自行修正 |
| 提示词 | 30+ 个领域文件，按状态路由装配 | 1 份 system prompt + rules |
| 记忆 | 成功/失败案例库，按状态检索 | 会话记忆 + 会话内错误计数 |
| 可解释性 | 决策树节点级 trace + 一致性校验 | 工具调用日志 |
| 宿主 | PyQt6 桌面端 | Web（routes/ + templates/） |

**关键判断**：不要把 Charles 改成流水线。PA_Agent 的可靠性来自"任务单一 + 输出受约束"，这是它放弃通用性换来的。Charles 要的是**把它的约束手段，移植到通用 Agent 的局部环节**。

它的执行路径是线性的、可枚举的：

```
用户点"提交分析"
  └─ 预检数据闸门 check_preflight_data（不通过直接落盘 insufficient_data）
      └─ Stage1 LLM（K线 + 诊断框架 + 检查单 + 经验）→ JSON
          ├─ 校验失败 → 分类 → 定向重试（≤3 次）→ 仍失败则落盘 validation_error
          └─ 校验通过 → gate_result
              ├─ wait / unknown → 程序合成"不下单"，落盘（不调 Stage2）
              └─ proceed → 路由策略文件 + 检索经验 → Stage2 LLM → JSON
                            └─ 校验（含一致性/连续性）→ 落盘完整 record
```

这个形状值得注意的地方：**每一步都有"落盘的部分结果"**。取消、网络错、校验失败，都不丢信息，事后能复盘是"模型没答好"还是"程序判错了"。

---

## 三、七个可复用机制

### 3.1 两阶段 + 程序闸门（Stage Gate）

`pa_agent/orchestrator/two_stage.py:649-684`：Stage1 输出 `gate_result ∈ {proceed, wait, unknown}`；只要不是 `proceed`，**程序直接短路**，不调用 Stage2，用 `build_stage2_gate_wait_response()` 合成一个"不下单"的结论落盘。

价值：
- 省掉一次最贵的模型调用（Stage2 提示词更长）；
- 更重要的是**不让模型在证据不足时硬给结论**——闸门是程序判的，模型无法绕过。

对应到 Charles：`plan` 模式目前是自由文本计划，模型说"我理解了"就进入执行。可以改成结构化计划 + 程序闸门（见 P1-1）。

### 3.2 输出契约 + 宽松修复（Schema + Lenient Repair）

`pa_agent/ai/prompts/schemas.py` 定义 Stage1/Stage2 的 JSON Schema；`pa_agent/ai/json_validator.py:439-558` 做分层校验：

| 错误类 | 含义 | 处理 |
|---|---|---|
| a | JSON 语法错 | 先尝试 `_escape_control_chars_in_json_strings`、`_repair_unescaped_quotes`、`_balance_json_brackets` 等**确定性修复**，修不好才报错 |
| b | 缺必填字段 | 报字段名，进重试 |
| c | 值/一致性违规 | 报字段路径，进重试（限 1 次） |
| d | 输出纯文本不是 JSON | 提示"JSON 要写在 content，不要只写在思考区" |
| e | 供应商/配额错误 | **永不重试**，直接降级 |

注意 Stage2 **不做截断修复**（`json_validator.py:500-509`）——因为补全尾部等于替模型编造交易结论。这是有意的取舍：**格式可以修，语义不能猜**。

### 3.3 错误分类驱动的重试策略

`pa_agent/ai/retry_policy.py`：
- `a/b/d` 可重试，`retry_max` 默认 3；
- `c`（语义类）最多 `retry_max_semantic` 默认 1 —— 语义错重试多了只会让模型"猜答案"；
- `_NO_RETRY_PREFIXES = ("metrics:", "trace:§14", "s2:order_direction")` 这类错误**禁止重试**，改为程序降级；
- `IMMUTABLE_FIELDS` 声明哪些字段在重试中不可变。

核心思想：**不是所有错误都值得重试**。格式错重试有效，语义错重试有害，供应商错重试有害。Charles 现在 `runtime.py:2065-2189` 是"超时 + 指数退避 + is_error 重试"，对所有错误一视同仁。

### 3.4 最小修正反馈 + 防作弊

`pa_agent/ai/retry_feedback.py:82-95` 的重试提示词模板：

```
**必须修正（仅修下列项；其余字段保持与上一轮一致）：**
1. [缺少] xxx
2. [无效] yyy

**禁止为通过校验而修改：**
- direction / cycle_position / gate_result（除非反馈明确要求且你有 K 线依据）
- bar_by_bar_summary[].bar_type（必须服从程序几何表）
```

再配合 `orchestrator/validation_retry.py` 的 `detect_cheat`：重试成功后，比对不可变字段是否被篡改，篡改则判定 `category="c"`、`cheat_detected=True` 并失败。

这套东西解决的是**模型为了"通过检查"而篡改结论**这个真实问题——在投研场景是致命的（方向被改反），在编码场景同样存在（为了让测试过而改断言）。

### 3.5 提示词按状态装配（Prompt Compiler）

`pa_agent/ai/prompt_assembler.py:1599-1643`：Stage2 的用户提示词不是一份静态文档，而是按诊断结果拼装：

```
stance_block（风险档位） + continuity_block（与上次决策的连续性）
+ conflict_block（趋势冲突） + transition_block（结构转换）
+ planned_limit_block（计划限价）
+ *[按 cycle_position/direction/patterns 路由到的策略文件]
+ experience_block（经验案例）
```

`stage2_user_task_txt_files()`（同文件 836 行）就是路由表：通道类加载"通道分析+策略+宽窄通道"，尖峰加载"极速上涨/下跌"，交易区间加载"震荡区间"，再按 `detected_patterns` 叠加楔形/二次入场/H1H2 等专项文件。

对比 Charles：`agent/rules_loader.py:433` 的 `evaluate_rule_conditionals` 已经很不错（按 paths / applyTo / business_mode 激活），但**触发维度是"文件路径"，不是"任务状态"**。模型在处理一个"因子回测结果异常"的任务时，没有任何机制告诉它"该加载数据诊断规则而不是前端规则"。

### 3.6 经验库（成功/失败案例）

`pa_agent/records/experience_reader.py:82-184`：
- 目录结构 `experience/<市场状态>/{success_cases,failure_cases}/`，文件名带时间戳；
- `read_top5()` 取最近 5 条（成功与失败混排）；
- `read_for_stage2()` 再按 `direction` 匹配 +2 分、`patterns` 交集 +n 分排序，截断到 3 条、每条 400 字符。

注入是有配额的（`experience_max_entries`、`experience_max_chars_per_entry`），不是无脑全灌。

这是 PA_Agent 里**越用越值钱**的部分：同样的错误不踩第二次。Charles 的 `mistake_tracker.py` 只做会话内连续错误计数（对标 cline），关掉会话就归零；`memory/` 存的是偏好与事实，不是"案例-教训"。

### 3.7 可审计推理链（Decision Trace）

`pa_agent/ai/prompts/schemas.py:23-40` 的 trace item 要求：`node_id / question / answer / reason / bar_range / branch / next_node / skipped`。

配套校验（`pa_agent/ai/coherence_checks.py`）：
- `validate_skipped_node_consistency`：跳过必需节点必须给 `override_reason`；
- `validate_trace_bars_in_frame`：引用的 K 线序号必须真实存在；
- `validate_duplicate_bar_ranges`：同一根 K 线不能被两个节点重复引用；
- `validate_stage1_coherence` / `validate_stage2_coherence`：结论必须与诊断一致，覆盖必须留痕（`_stage2_trace_documents_override`）；
- `decision_continuity.py:411 apply_continuity_guard`：方向翻转需满足冷却期，否则打回。

一句话：**推理过程不是给人看的散文，是能被程序检查的结构化数据**。

---

## 四、Charles 现状与差距

| 能力 | 现状 | 差距 |
|---|---|---|
| 工具契约 | `tools/base.py:36-96`：`input_schema` / `retryable` / `timeout_ms` / `requires_approval` / `read_only` | 契约很完整，**但校验失败反馈只有一句话** |
| 无效工具调用 | `runtime.py:2594-2621`：只回 "工具调用参数无法解析为合法 JSON，请检查参数格式" | 没有字段名、没有 schema 片段、没有"只修这一项"约束 |
| 重试 | `runtime.py:2065-2189`：超时 + 指数退避 + `is_error` 重试 | 无错误分类，语义错也会重试 |
| 循环检测 | `loop_detection.py:65-122`：工具调用签名比对 | 已有，够用 |
| 上下文压缩 | `context.py:933-1100`：0.9 触发比 + 摘要 + 持久化 | 已有，但压缩后前缀会变（缓存失效） |
| 记忆 | `memory/`：manager / recall / extract / age | 有记忆，**无案例库** |
| 规则 | `rules_loader.py`：AGENTS.md + rules_dir + 条件激活 + toggles | 触发维度是路径，不是任务状态 |
| 提示词 | `prompts/charles_system_prompt.py`：单模板 + 占位符 + rules + metadata | 无"按任务装配"的编层 |
| 缓存 | `providers/openai.py:290` 已采集 `cache_read_tokens` | 数据有了，**布局没为此优化**：`context.py:430-474` 把 git commit hash 写进 system prompt |
| 可观测 | `telemetry.py`（多 sink）、`events.py`（30+ 事件类型） | 相当完整，缺"每次调用的完整 prompt/raw 落盘" |
| 结论校验 | 无 | 完全空白 |

最刺眼的一条：`context.py:430-474` 把 `latestGitCommitHash` 放进 system prompt。只要提交一次代码，整个前缀缓存作废；DeepSeek/OpenAI 的前缀缓存按 token 前缀命中，system prompt 一变，后面几万 token 全部重算。Cline 的原生做法是把 workspace/git 状态放进 user 消息末尾的 `environment_details`，system prompt 只放不变的身份与规则——正是为了保住缓存前缀。这段代码的注释写着"对齐 Cline 顺序"，但 Cline 实际是把环境信息放在 user turn 的。

对照 PA_Agent：`prompt_assembler.py:1541-1597` 明确为缓存设计了两套消息布局——能链式复用时，Stage2 直接复用 Stage1 的 `[system, user, assistant]` 作为前缀，只追加一个新的 user turn（DeepSeek 原生前缀缓存可命中）；不能用前缀链的供应商（如某些 OpenClaw Agent 网关）则退回独立模式，重新组织消息。**同一份提示词，两种布局，按供应商能力切换**——这是 Charles 完全没有做的。

---

## 五、移植清单

### P0（1–2 周，性价比最高）

| # | 机制 | 落点 | 改动量 | 收益 |
|---|---|---|---|---|
| P0-1 | 工具失败的结构化反馈 | 新增 `agent/tool_feedback.py`；改 `runtime.py:2594` | 小 | 直接减少"同一参数错三遍"的循环 |
| P0-2 | 错误分类重试 | 新增 `agent/retry_policy.py`；改 `runtime.py:2065` | 小 | 语义错不再空转，省 token |
| P0-3 | 前缀稳定化 | 改 `context.py:430`，metadata 移到 user turn 末尾 | 极小 | 缓存命中率可观测提升 |
| P0-4 | 结论契约（先做一个场景） | 新增 `agent/output_contract.py` + `write_result` 工具 | 中 | 投研结论不再漏字段/自相矛盾 |

P0-1 的具体形态（照抄 3.4 的骨架，但用工具 schema 生成）：

```
工具 read_files 调用失败：缺少必填参数 path
可用参数：path (string, 必填), start_line (integer, 可选)
请只修正上述参数后重试，不要改用其他工具绕过。
```

P0-4 的示例契约（投研结论场景，先只做一个）：

```json
{
  "type": "object",
  "required": ["conclusion", "evidence", "confidence", "risks", "next_action"],
  "properties": {
    "conclusion": {"type": "string", "minLength": 10},
    "evidence": {
      "type": "array", "minItems": 2,
      "items": {"type": "object", "required": ["source", "quote"],
                "properties": {"source": {"type": "string"}, "quote": {"type": "string"}}}
    },
    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
    "risks": {"type": "array", "items": {"type": "string"}},
    "next_action": {"enum": ["observe", "verify", "act"]}
  }
}
```

有了它，程序就能检查"结论有没有证据支撑""置信度是否与证据条数匹配"，而不是靠模型自觉。

### P1（2–4 周）

| # | 机制 | 落点 | 说明 |
|---|---|---|---|
| P1-1 | 诊断闸门 | 增强 `tools/plan_mode.py` 的 plan 契约 | 计划必须含：目标 / 已读证据 / 风险 / 验证方式 / `can_proceed`；程序检查"未读文件不得修改" |
| P1-2 | 经验案例库 | 新增 `agent/experience/`，与 `memory/` 并列 | 问题签名 → 错误做法 → 正确做法 → 验证命令；检索按签名+时间打分，注入限 2–3 条 |
| P1-3 | 提示词编译器 | 扩展 `rules_loader`，加"任务状态 → prompt pack"层 | 先做 3 类：投研结论 / 数据诊断 / 代码修改 |

### P2（1 季度，锦上添花）

- **P2-1 推理链可审计**：高风险动作（删文件、跑命令、给交易建议）要求 trace 结构，跳过必需节点必须写理由。
- **P2-2 决策树可视化**：把 trace 渲染成可交互树，前端已有 `static/` 基础。
- **P2-3 全量落盘回放**：`agent_data/runs/<run_id>/` 存 prompt + raw + 校验结果 + usage。

---

## 六、不建议照搬

1. **AGPL-3.0 代码**。PA_Agent 是 AGPL，直接复制会传染整个项目。只借鉴机制、自己重写。
2. **单任务流水线形态**。它没有工具循环，遇到"读文件→改代码→跑测试→再改"这种任务会散架。Charles 的通用性不能丢。
3. **JSON-only 输出**。给聊天助手强制 JSON 会毁掉体验。契约只用在"结论型"环节。
4. **全量注入策略库**。PA_Agent 那 20 万字价格行为知识是领域资产，不是 agent 机制；Charles 该做的是"按需装配"，不是"全部塞进 system prompt"。
5. **PyQt 那套 GUI 与线程模型**。Web 端已有更好的流式方案。

---

## 七、落地节奏与验收

**方法**：先攒 20 条真实历史任务（成功/失败各半），做回放基线。

| 指标 | 采集方式 | 目标（1 个月） |
|---|---|---|
| 任务成功率 | 回放判定 | +15% |
| 平均工具轮数 | `events.py` turn 统计 | −20% |
| 单任务 token | `usage` 累计 | −25% |
| 缓存命中率 | `cache_read_tokens / prompt_tokens` | > 60% |
| 重复错误率 | 同一 `tool_call_signature` 连续失败 | −50% |
| 人工中断率 | 用户手动停止占比 | −30% |

**节奏**：
- 第 1 周：P0-1 + P0-2（改 `runtime.py` 两处，风险最低，先拿收益）；
- 第 2 周：P0-3 + P0-4（缓存看板 + 一个场景的结论契约）；
- 第 3–4 周：P1-1（计划闸门）；
- 第 2 个月：P1-2（经验库）+ P1-3（提示词编译器）。

---

## 附：代码索引

**PA_Agent**
- `pa_agent/orchestrator/two_stage.py:541` Stage1 校验重试入口
- `pa_agent/orchestrator/two_stage.py:649` 闸门短路
- `pa_agent/orchestrator/validation_retry.py` 重试循环 + `detect_cheat`
- `pa_agent/ai/retry_policy.py` 错误分类与不可变字段
- `pa_agent/ai/retry_feedback.py:56` 最小修正反馈模板
- `pa_agent/ai/json_validator.py:439` 分层校验与宽松修复
- `pa_agent/ai/prompt_assembler.py:1541` 前缀链复用（Stage2 复用 Stage1 消息）
- `pa_agent/ai/prompt_assembler.py:1599` Stage2 提示词装配
- `pa_agent/ai/coherence_checks.py:303` 诊断一致性校验
- `pa_agent/ai/decision_tree.py:462` 闸门结果一致性
- `pa_agent/records/experience_reader.py:82` 经验库检索
- `pa_agent/ai/deepseek_client.py:127` KV 前缀链能力判定

**Charles**
- `agent/runtime.py:2594` 无效工具调用反馈（待改）
- `agent/runtime.py:2065` 工具重试（待改）
- `agent/context.py:430` workspace metadata（待移位）
- `agent/tools/base.py:36` 工具契约基类
- `agent/rules_loader.py:433` 规则条件激活
- `agent/loop_detection.py:65` 重复调用检测
- `agent/mistake_tracker.py:123` 会话内错误计数
