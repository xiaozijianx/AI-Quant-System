---
name: web-search
description: "带日期约束的联网搜索与网页抓取 (DeepSeek Search/Fetch)。Use when 需要查最新新闻、政策、公告、个股涨停原因、行业驱动逻辑, 或需要打开某个网页读原文时。"
---

# web-search 技能

用 DeepSeek 自研搜索 / 抓取接口获取实时网页信息。所有检索都强制带日期范围,
避免"最近 / 近期"这类模糊时间导致答非所问。

## 何时使用

- 查某日或某段时间的新闻、政策、公告、行业事件
- 查个股涨停 / 异动的原因
- 需要打开具体网页读原文（公告、研报、新闻）
- 验证某个说法是否有公开来源

不适用:

- 财务数字 / 行情 / 板块排名 → 用 financial-analysis / stock-price / sector-rotation / concept-rotation 技能读本地库
- 本地已有的涨停与概念结构 → 调用涨停天梯接口，不要用搜索猜

## 调用命令

搜索（日期必填）:

```
python agent_config/skills/web-search/scripts/web_search.py --query "机器人 减速器 涨停 原因" --date-from 2026-10-22 --date-to 2026-10-22 --count 8 --require-date
```

抓取网页原文:

```
python agent_config/skills/web-search/scripts/web_search.py --fetch "https://..."
```

## 硬性规则

1. `--date-from` / `--date-to` 必须显式传 YYYY-MM-DD，不允许用"最近""近期"代替；
   不知道日期时先向用户确认，或使用上下文里的 trade_date。
2. 做"某日发生"的证据时加 `--require-date`：只保留 `date_cn`（北京时间发布日期）
   落在 `--date-from ~ --date-to` 内的条目；`date` 是 UTC，不能直接拿去判断 A 股日期。
3. 引用新闻 / 公告必须同时给出标题、url 和 `date_cn`。
4. 搜索结果只是线索，关键结论要打开原文（`--fetch`）核对。
5. 财报数字、行情、涨停家数一律以本地数据库为准，不以搜索摘要为准。

## 输出

成功:

```json
{"ok": true, "query": "...", "date_from": "2026-10-22", "date_to": "2026-10-22",
 "results": [{"title": "...", "url": "...", "snippet": "...", "summary": "...",
              "content": "", "date": "2026-10-21T16:00:00+00:00",
              "date_cn": "2026-10-22", "site_name": "...", "authority": 3}]}
```

失败: `{"ok": false, "error": "..."}`（退出码 1）
