---
name: concept-grouping
description: "概念近重复审计与展示层归组：发现真别名/父子/近邻概念，人工确认后写入 display_head 映射，只影响展示不改计算。Use when 概念成员或标签变化后需要重新审计、更新概念归组、检查 TopN 重复占位。"
---

# concept-grouping 技能

## 适用场景

- 概念成员快照更新后，需要重新检查近重复概念；
- TopN 展示里出现同一主题的多个概念，需要归组显示；
- 需要确认父子/近邻概念是否应该合并展示；
- 需要评估归组前后的 TopN 覆盖率与重复占位。

## 边界

- 只影响概念展示层，不修改 `concept_stock_tag`、`concept_meta`、评分表；
- 不进入 M1/M2/M3 计算；
- 组内概念分别显示，只占一个 TopN 名额；
- 板块、题材、龙头是独立功能，不参与归组；
- 映射表按版本写入，可一键关闭、可回滚。

## 规则

三层判定，基于最新成员快照、60 日概念指数收益和涨停共现：

| 层级 | 条件 | 是否自动归组 |
|---|---|---|
| alias | 核心词相同/包含 + Jaccard≥0.5 + 相关≥0.9；或名称无关但 Jaccard≥0.6、重叠≥0.8、相关≥0.99 | 是 |
| family | 核心词包含或共享连续两字 + Jaccard≥0.3 + 重叠≥0.6 + 相关≥0.9 + 共现≥3 天 | 是 |
| candidate | 名称无关 + Jaccard≥0.35 + 重叠≥0.7 + 相关≥0.95 + 共现≥3 天 | 否，人工确认 |

排除：成员数 <10、相关 <0.85、偶然重叠。

## 工作流

### 1. 审计

```bash
python agent_config/skills/concept-grouping/scripts/run_concept_grouping.py audit
```

输出正式组、候选对和证据。只读，不写库。

### 2. 人工确认

编辑 `agent_config/skills/concept-grouping/confirmations.json`：

```json
{
  "version": "m4_v1",
  "confirmed": [
    ["军工", "军民融合"],
    ["人工智能", "AI应用"]
  ]
}
```

只把确认可以合并展示的概念对加入。父子/近邻可以合并，但要确认不会抹掉子题材差异。

### 3. 应用确认并写表

```bash
python agent_config/skills/concept-grouping/scripts/run_concept_grouping.py confirm
```

会先清空该版本的旧映射，再按确认清单融合候选对并重建 `concept_display_group`。

### 4. 只按规则生成

```bash
python agent_config/skills/concept-grouping/scripts/run_concept_grouping.py build
```

不使用候选确认，只写自动组。

### 5. 覆盖率审计

```bash
python agent_config/skills/concept-grouping/scripts/run_concept_grouping.py verify
```

输出原始 Top20 与归组后 Top20 组的覆盖率、重复占位数。

## 数据表

`concept_display_group`：

- `version`：映射版本，当前 `m4_v1`；
- `concept_code`：原始概念；
- `display_head`：展示组头；
- `layer`：alias / family / candidate；
- `enabled`：是否启用；
- `evidence`：Jaccard、重叠、相关、共现。

## 前端

概念强度全景卡片的“归组显示”开关默认关闭。打开后：

- 组头行显示组名和 `×N`；
- 组内子行缩进显示；
- 子行不占排名名额；
- 关闭后回到原始排序。

## 验收

- 正式组只包含可解释的别名/父子/近邻；
- 组内概念可以在详情页下钻；
- 归组前后 TopN 覆盖率不下降；
- 关闭开关后展示与原始完全一致；
- 映射表可回滚到旧版本。
