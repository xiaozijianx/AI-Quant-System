# RL 因子挖掘 GPU 训练与输出标准化设计方案

> 目标：实现 RL 因子挖掘的可选 GPU 批量计算，并把输出标准化调整为与多因子评价一致的截面处理流程，同时通过因子名称/描述记录中性化配置，不修改数据表结构。

---

## 一、任务总览

### 任务 1：RL 因子挖掘 GPU 批量计算（可选）

- 默认仍使用 CPU StackVM，保证原逻辑不变；
- 新增可选 GPU 批量计算路径；
- 使用 BatchStackVM 在 GPU 上批量执行多条公式；
- 输出标准化也在这个批量张量上完成，提升 GPU 效率。

### 任务 2：输出标准化调整

- 单股票场景：保持原有滚动时序 z-score，先不处理，后续单独做；
- 多股票场景：截面标准化流程对齐多因子评价 B1：
  1. 3 倍 MAD 去极值
  2. 中位数填充缺失值
  3. 可选中性化（无/市值/行业/板块/概念/Barra 风格）
  4. 截面 z-score
- 全部在批量张量上完成，支持 GPU。

### 任务 3：因子名称/描述记录中性化配置

- 不修改数据表结构；
- 保存 RL 因子时，在因子中文名称和描述中带上中性化配置；
- 例如：
  - `RL复合_市值中性_...`
  - `RL复合_行业中性_...`
  - `RL复合_无中性_...`
- 让人在因子库列表中一眼能看到该因子是如何生成的。

---

## 二、总体架构

```
RL 训练主路径（默认 CPU）
  └─ 可选 GPU 批量路径
        ├─ BatchStackVM（已有原型，继续优化）
        └─ BatchOutputNormalizer（新增，批量截面预处理）
              ├─ MAD 去极值
              ├─ 中位数填充
              ├─ 可选中性化
              └─ z-score
```

新增模块：

```
lib/factor_rl/
  batch_vm.py            # 已有，BatchStackVM
  output_norm.py         # 新增，批量输出标准化
  neutralizer.py         # 新增，批量中性化（市值/行业/板块/概念/风格）
  gpu_trainer.py         # 可选：GPU 训练评估路径封装
```

---

## 三、任务 1：GPU 批量训练设计

### 3.1 开关

新增训练参数：

```python
use_batch_gpu: bool = False
```

- `False`：使用原 CPU StackVM；
- `True`：使用 BatchStackVM + GPU。

### 3.2 训练循环改动

在 `AlphaEngine` 中新增：

```python
if self.cfg.get("use_batch_gpu"):
    evaluate = self._evaluate_batch_gpu
else:
    evaluate = self._evaluate_cpu
```

`_evaluate_batch_gpu`：

1. 将 `feat_tensor / future_ret` 移到 GPU；
2. 收集一批公式 tokens；
3. 调用 `BatchStackVM.execute(formulas, feat_tensor)`；
4. 对输出调用 `BatchOutputNormalizer.normalize(out)`；
5. 调用 GPU 版 `mean_rank_ic` 计算奖励；
6. 梯度更新仍在 GPU 上完成。

### 3.3 与原实现的兼容

- 不改 CPU 路径；
- 不改 checkpoint 结构；
- 不改 RLBacktest 的 CPU 逻辑；
- 仅在 `use_batch_gpu=true` 时走新路径。

---

## 四、任务 2：批量输出标准化设计

### 4.1 输入/输出

```python
Input:
  factors: [B, N, T] 或 [N, T]  # 公式输出
  neutralize: str               # none / marketcap / industry / sector / concept / style
  neutralizer_data: dict        # 预计算的中性化数据

Output:
  normalized: [B, N, T] 或 [N, T]
```

### 4.2 多股票（N>1）处理流程

对每个时间点 t，在 N 只股票之间：

1. **NaN/Inf 处理**
   - 将 Inf 转 NaN；
   - 每列（股票）用当天截面中位数填充缺失值；
   - 如果某天全部缺失，则该天输出 0。

2. **3 倍 MAD 去极值**
   - 计算截面 median 和 MAD；
   - 上下界：
     - `lower = median - 3 * 1.4826 * MAD`
     - `upper = median + 3 * 1.4826 * MAD`
   - 对因子值 clip。

3. **可选中性化**
   - `none`：不处理；
   - `marketcap`：对 `[1, log(marketcap)]` 回归取残差；
   - `industry / sector / concept`：对分组哑变量回归取残差；
   - `style`：对 Barra 风格面板回归取残差。

4. **截面 z-score**
   - 计算截面 mean/std；
   - `z = (x - mean) / std`。

### 4.3 单股票（N=1）处理流程

保持原逻辑：

- 滚动时序 z-score，窗口 500；
- warm-up 期输出 0；
- clip [-3,3]；
- 后续单独处理单股票页面，本次不重点改。

### 4.4 全部在批量张量上完成

- 所有步骤都基于 `[B,N,T]` 张量；
- 不逐条公式循环；
- 支持 GPU；
- 与 BatchStackVM 配合。

---

## 五、中性化设计

### 5.1 预计算数据

训练前一次性预计算：

- `marketcap_proxy`: `[T,N]`，例如 `log(近N日成交额均值)`
- `industry_map`: `{stock_code: industry_id}`
- `sector_map`: `{stock_code: sector_id}`
- `concept_map`: `{stock_code: concept_id}`
- `style_panels`: `[T,N,K]`，例如 SIZE/BETA/MOMENTUM/RESVOL/NONLINEAR_MV/LIQUIDITY

### 5.2 批量回归取残差

对 `[B,N,T]` 的因子张量：

- 构造设计矩阵 `X`：`[T,N,K]`
- 预计算 `X^T X` 的逆：`[T,K,K]`
- 对每个公式每个时间点求：
  - `beta = (X^T X)^{-1} X^T factor`
  - `residual = factor - X beta`
- 全部用 einsum 批量完成，适合 GPU。

### 5.3 中性化配置来源

- 前端 RL 参数区新增“中性化方式”下拉框；
- 可选：
  - 无中性化
  - 市值中性化
  - 行业中性化
  - 板块中性化
  - 概念中性化
  - Barra 风格中性化（后续扩展）

---

## 六、任务 3：因子名称/描述记录配置

### 6.1 不修改数据表

- 不使用新字段；
- 只在 `factor_library.name` 和 `description` 中记录。

### 6.2 名称规则

保存 RL 因子时生成名称：

```
RL复合_{中性化标签}_{表达式截断}
```

例如：

- 无中性化：
  - `RL复合_无中性_ts_OutputNorm(...)`
- 市值中性化：
  - `RL复合_市值中性_ts_OutputNorm(...)`
- 行业中性化：
  - `RL复合_行业中性_ts_OutputNorm(...)`
- 板块中性化：
  - `RL复合_板块中性_ts_OutputNorm(...)`
- 概念中性化：
  - `RL复合_概念中性_ts_OutputNorm(...)`

### 6.3 描述规则

`description` 中追加：

```
RL训练中性化: 市值中性化
中性化窗口: 20
生成配置: use_batch_gpu=true, batch_size=192, ...
```

### 6.4 前端展示

- 因子库列表已经展示 `name`；
- 用户可直接从名称看到中性化方式；
- 详情/评价时也可以通过 `description` 查看完整配置。

---

## 七、BatchStackVM 需要配合的改动

当前 `batch_vm.py` 中的 `_normalize_output_batch` 是简单 z-score + clip。

需要替换为调用新的 `BatchOutputNormalizer`：

```python
from .output_norm import BatchOutputNormalizer

class BatchStackVM:
    def __init__(self, neutralize=None, neutralizer_data=None):
        self.output_norm = BatchOutputNormalizer(neutralize, neutralizer_data)

    def execute(self, formulas, feat_tensor):
        ...
        out = self.output_norm(out)
        return out, valid
```

这样 BatchStackVM 和普通训练路径共用同一套输出标准化。

---

## 八、实施步骤

1. 新建 `lib/factor_rl/output_norm.py`
   - 实现 `BatchOutputNormalizer`
   - 支持 MAD / 中位数填充 / z-score
   - 支持单股票原逻辑

2. 新建 `lib/factor_rl/neutralizer.py`
   - 实现市值/行业/板块/概念/风格中性化
   - 支持批量张量计算

3. 修改 `lib/factor_rl/batch_vm.py`
   - 接入新的输出标准化
   - 支持中性化配置

4. 修改 `lib/factor_rl/trainer.py`
   - 增加 `use_batch_gpu` 开关
   - 增加 GPU 批量评估路径

5. 修改 `lib/factor_rl/pipeline.py`
   - 透传中性化配置
   - 生成因子名称/描述

6. 前端 `templates/factor/mining/rl.html`
   - 增加中性化方式选择
   - 增加 `use_batch_gpu` 开关

7. 测试
   - CPU 原路径回归
   - GPU 批量路径回归
   - 输出标准化数值一致性
   - 保存因子名称/描述正确
   - 小规模端到端训练

---

## 九、风险与注意

- GPU 批量路径需要保证和 CPU StackVM 数值一致；
- 中性化需要预计算数据，训练前准备；
- 因子名称长度需要控制，过长可截断；
- 单股票场景本次保持原逻辑，后续单独处理；
- 不改数据表结构，只通过名称/描述记录配置。

---

## 十、实施进度记录（2026-09-01）

### 已实现

- [x] `lib/factor_rl/output_norm.py`
  - BatchOutputNormalizer
  - 支持 MAD / 中位数填充 / z-score
  - 支持单股票原滚动时序逻辑
- [x] `lib/factor_rl/neutralizer.py`
  - 支持 marketcap / industry / sector / concept / style
  - 批量张量计算
- [x] `lib/factor_rl/batch_vm.py`
  - 已接入 BatchOutputNormalizer
- [x] `lib/factor_rl/trainer.py`
  - 新增 `use_batch_gpu` 开关
  - 新增 GPU 批量评估路径
- [x] `lib/factor_rl/pipeline.py`
  - 透传 `use_batch_gpu` / `neutralize`
  - 预计算中性化数据
  - 返回结果带 `neutralize` / `use_batch_gpu`
- [x] `static/js/factor/mining/rl.js`
  - 新增 `rlUseBatchGpu` / `rlNeutralize`
  - 保存因子名称/描述带中性化标签
- [x] `templates/factor/mining/rl.html`
  - 新增 GPU 批量训练开关
  - 新增中性化方式选择

### 验证结果

- [x] 合成数据小规模 GPU 批量训练通过
- [x] 真实 5 只股票端到端 `use_batch_gpu=true` + `neutralize=marketcap` 通过
- [x] 返回结果包含 `progress / elite / done`

---

## 十一、GPU 批量训练优化后性能测试（2026-09-01）

### 11.1 已优化内容

- 奖励计算从逐条 `RLBacktest.evaluate` 改为批量 `batch_mean_rank_ic`
- 分层单调性改为批量 `batch_layered_monotonicity`
- BatchStackVM 接入新的批量输出标准化

### 11.2 评估环节性能（仅公式评估 + 奖励计算）

| T | CPU 评估 | GPU 批量评估 | 加速比 |
|---|---:|---:|---:|
| 300 | 0.748s | 0.870s | 0.86x |
| 500 | 1.097s | 0.927s | 1.18x |

结论：

> 评估环节在 T=500 时 GPU 批量已经比 CPU 快约 1.18 倍；  
> 在 T=300 时仍略慢。

### 11.3 完整训练循环性能

| T | CPU 完整训练 | GPU 完整训练 | 加速比 |
|---|---:|---:|---:|
| 300 | 28.45s / 5步 | 53.24s / 5步 | 0.53x |
| 500 | 28.75s / 5步 | 53.90s / 5步 | 0.53x |

结论：

> 完整训练循环 GPU 仍明显慢于 CPU。  
> 剩余瓶颈主要在采样、模型更新、每步 Python 调度，以及奖励/相关性惩罚仍有一部分逐条处理。

### 11.4 下一步建议

- 向量化相关性惩罚；
- 进一步优化采样循环；
- 减少每步 host↔device 同步；
- 或者将 BatchStackVM 仅用于“评估环节”的可选加速，不默认用于完整训练。
