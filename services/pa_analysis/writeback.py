"""把价格行为分析的结论回写到交易计划（方案 A：只追加备注）。

设计取舍（2026-11-09 与用户确认）：

- **只写在「## 说明」段落里追加一行**，不动 frontmatter、不动条件段落、
  不新建候选计划——因此不会影响 ``parse_plan()`` 的结构化解析，也不会被
  执行引擎当成分仓/止损条件。
- 幂等：备注里已经出现该 ``record_id`` 就跳过，重复点按钮不会刷屏。
- 写完后调用 ``PlanManager.save()`` 复用现有流程（markdown 落盘 + 数据库
  同步），不自己拼 SQL。

方案 B（写进候选池、带结构化 entry/sl/tp）已记录为后续项，见
``docs/价格行为分析-系统联动.md`` 第 5 节。
"""

from __future__ import annotations

import datetime as _dt
import logging
import re
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

NOTE_HEADING = "## 说明"
PLAN_TYPES = ("sim", "live")
_MAX_REASON = 60


class WritebackUnavailable(RuntimeError):
    """无法回写（没有计划、记录不可用等），路由层转成 422。"""


# ── 交易计划读写 ────────────────────────────────────────────────


def _manager():
    from lib.trading_plan import PlanManager

    return PlanManager()


def load_plan(code: str, plan_type: str = "sim") -> dict:
    """取该股票最新的交易计划（按今天找，找不到自动回退到最新一份）。"""
    plan_type = (plan_type or "sim").strip()
    if plan_type not in PLAN_TYPES:
        raise WritebackUnavailable(f"plan_type 只能是 {'/'.join(PLAN_TYPES)}")
    today = _dt.date.today().isoformat()
    doc = _manager().get(code, plan_type, today)
    if not doc:
        raise WritebackUnavailable(
            f"{code} 还没有{('实盘' if plan_type == 'live' else '模拟盘')}交易计划，先在该页面生成一份再回写"
        )
    meta = doc.get("metadata") or {}
    return {
        "code": code,
        "plan_type": plan_type,
        "trade_date": str(meta.get("trade_date") or today),
        "raw_markdown": doc.get("raw_markdown") or "",
        "metadata": meta,
    }


# ── 备注文本 ────────────────────────────────────────────────────


def _fmt_price(value: Any) -> str:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "—"
    return f"{num:.2f}" if abs(num - round(num, 2)) < 1e-9 else f"{num:.3f}"


def _clip(text: Any, limit: int = _MAX_REASON) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


def render_note(view: dict, record_id: str) -> str:
    """一行备注：日期 + PA 结论 + 关键价位 + 记录 id。"""
    s1 = view.get("stage1") or {}
    s2 = view.get("stage2") or {}
    eq = view.get("equation") or {}

    day = _dt.date.today().isoformat()
    tf = view.get("timeframe") or ""
    order_type = (s2.get("order_type") or "").strip()
    direction = (s2.get("order_direction") or "").strip()
    outcome = (s2.get("terminal_outcome") or "").strip()
    conf = s2.get("trade_confidence")
    cycle = (s1.get("cycle_position") or "").strip()

    head = f"PA（{tf}｜{cycle}）"

    if order_type and order_type != "不下单":
        bits = [order_type]
        if direction:
            bits.append(direction)
        if eq.get("entry"):
            bits.append(f"入场 {_fmt_price(eq.get('entry'))}")
        if eq.get("stop"):
            bits.append(f"止损 {_fmt_price(eq.get('stop'))}")
        if eq.get("tp1"):
            bits.append(f"TP1 {_fmt_price(eq.get('tp1'))}")
        if eq.get("tp2"):
            bits.append(f"TP2 {_fmt_price(eq.get('tp2'))}")
        if isinstance(conf, (int, float)):
            bits.append(f"信心 {int(conf)}")
        body = " ".join(bits)
    else:
        reason = _clip(s2.get("reasoning") or s1.get("risk_warning") or "", 40)
        body = "不下单" + (f"：{reason}" if reason else "")
        if outcome:
            body += f"（{outcome}）"

    return f"- {day} {head} {body}（记录 {record_id}）"


def insert_note(raw_md: str, note: str) -> str:
    """把 note 插进「## 说明」段落末尾；没有该段落就新建一个。"""
    lines = raw_md.splitlines()
    start = None
    for idx, line in enumerate(lines):
        if line.strip() == NOTE_HEADING:
            start = idx
            break

    if start is None:
        tail = "" if raw_md.endswith("\n") else "\n"
        return f"{raw_md}{tail}\n{NOTE_HEADING}\n{note}\n"

    end = len(lines)
    for idx in range(start + 1, len(lines)):
        stripped = lines[idx].strip()
        if stripped.startswith("# ") or stripped.startswith("## "):
            end = idx
            break

    # 段落末尾（跳过尾部空行），保持原文件换行风格
    insert_at = end
    while insert_at - 1 > start and not lines[insert_at - 1].strip():
        insert_at -= 1

    new_lines = lines[:insert_at] + [note] + lines[insert_at:]
    return "\n".join(new_lines) + ("\n" if raw_md.endswith("\n") else "")


# ── 对外入口 ────────────────────────────────────────────────────


def writeback(record_id: str, view: dict, *, plan_type: str = "sim") -> dict:
    """追加一条备注，返回 {ok, message, plan, note, skipped}。"""
    record_id = (record_id or "").strip()
    code = (view.get("symbol") or "").strip()
    if not record_id:
        raise WritebackUnavailable("缺少记录 id")
    if not code:
        raise WritebackUnavailable("该记录没有股票代码，无法回写")

    plan = load_plan(code, plan_type)
    raw = plan["raw_markdown"]
    if record_id in raw:
        return {
            "ok": True,
            "skipped": True,
            "message": f"{code} 的交易计划里已有这条分析的备注，未重复写入",
            "plan": {k: plan[k] for k in ("code", "plan_type", "trade_date")},
            "note": "",
        }

    note = render_note(view, record_id)
    updated = insert_note(raw, note)

    res = _manager().save(plan["code"], plan["plan_type"], plan["trade_date"], updated)
    if not res.get("ok"):
        raise WritebackUnavailable(f"写入交易计划失败：{res.get('message')}")

    logger.info("pa writeback: %s -> %s/%s %s", record_id, plan["code"], plan["plan_type"], plan["trade_date"])
    return {
        "ok": True,
        "skipped": False,
        "message": f"已写入 {plan['code']} 的{('实盘' if plan['plan_type'] == 'live' else '模拟盘')}交易计划备注",
        "plan": {k: plan[k] for k in ("code", "plan_type", "trade_date")},
        "note": note,
    }
