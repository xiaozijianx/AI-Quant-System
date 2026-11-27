"""浏览器交互自检（Playwright，0 token）。

为什么要有这个脚本
------------------
服务端能跑通、单测全绿，页面照样可能坏：模板表达式在数据为 null 时炸、
Alpine 的 x-for 用了重复 key、某个 tab 的初始化函数报错——这些都不会让
HTTP 返回 500，只有真浏览器渲染时才暴露。2026-11-10 第一次跑就抓到 4 个
pageerror（2 个 rawRecord 空值、2 个 recent_symbols 重复 key）。

这个脚本只做「不花钱」的路径：
  * 打开页面、逐个切换 12 个 tab（含对比），收集全部 pageerror / console error
  * 拉 K 线（只读 PostgreSQL / miniQMT，不调模型）
  * 停牌票的数据质检告警
  * 坏代码的错误路径
  * 演示回放（回放已保存记录，不调模型）
  * 批量扫描的 skip 路径（代码不存在 → 不送模型）
  * 成本 tab 与记录 tab 的加载与翻开

用法：
    python scripts/pa_browser_check.py
    python scripts/pa_browser_check.py --base http://127.0.0.1:7865 --out outputs/pa_browser
    python scripts/pa_browser_check.py --headed          # 观察模式

退出码 0 = 全部通过（允许「预期内的错误」），1 = 有断言失败。
"""

from __future__ import annotations

import argparse
import json
import sys
import traceback
from datetime import datetime
from pathlib import Path

from playwright.sync_api import TimeoutError as PWTimeout, sync_playwright

ROOT = Path(__file__).resolve().parents[1]

TABS = {
    "结论": ["总览", "实时", "诊断", "决策", "决策树", "未来走势"],
    "依据": ["调试", "对比"],
    "追问": [],
    "批量": [],
    "记录": ["历史记录", "成本"],
}

# 停牌样本：601326.SH（秦港股份）2026-11-06 前 60 根里有 10 根停牌无成交
SUSPEND_SYMBOL = "601326.SH"
BAD_SYMBOL = "999999.XX"


class Report:
    def __init__(self) -> None:
        self.checks: list[dict] = []
        self.errors: list[str] = []

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append({"name": name, "ok": bool(ok), "detail": str(detail)[:400]})
        flag = "PASS" if ok else "FAIL"
        print(f"[{flag}] {name}" + (f" — {detail}" if detail else ""))
        if not ok:
            self.errors.append(name)
        return ok

    @property
    def passed(self) -> int:
        return sum(1 for c in self.checks if c["ok"])


def _state(page):
    """取 Alpine 根组件状态（用于断言，不依赖 DOM 文案）。"""
    return page.evaluate("() => document.querySelector('[x-data]')._x_dataStack[0]")


GROUPS = ["结论", "依据", "追问", "批量", "记录"]


def _visible_button(page, name: str):
    loc = page.get_by_role("button", name=name, exact=True)
    for i in range(loc.count()):
        if loc.nth(i).is_visible():
            return loc.nth(i)
    return None


def _click_tab(page, name: str) -> None:
    """切 tab：二级项可能藏在别的组里，先按名字找，找不到再逐个一级组展开。"""
    btn = _visible_button(page, name)
    if btn is None:
        for g in GROUPS:
            gb = _visible_button(page, g)
            if gb is None:
                continue
            gb.click()
            page.wait_for_timeout(180)
            btn = _visible_button(page, name)
            if btn is not None:
                break
    if btn is None:
        raise RuntimeError(f"找不到可点击的「{name}」")
    btn.click()
    page.wait_for_timeout(220)


def run(base: str, out_dir: Path, headed: bool = False, timeout_ms: int = 20000) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    rep = Report()
    page_errors: list[str] = []
    console_errors: list[str] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not headed)
        ctx = browser.new_context(viewport={"width": 1680, "height": 1050})
        page = ctx.new_page()
        page.set_default_timeout(timeout_ms)
        page.on("pageerror", lambda e: page_errors.append(str(e)))
        page.on(
            "console",
            lambda m: console_errors.append(m.text)
            if m.type in ("error",) and "Failed to load resource" not in m.text
            else None,
        )

        # ---------- 1. 打开页面 ----------
        try:
            page.goto(f"{base}/pa-analysis", wait_until="networkidle", timeout=60000)
            page.wait_for_timeout(900)
            page.screenshot(path=str(out_dir / "01-load.png"), full_page=False)
            rep.check("页面加载", True, page.title())
        except Exception as exc:  # noqa: BLE001
            rep.check("页面加载", False, repr(exc))
            browser.close()
            return 1

        rep.check("加载期无 JS 异常", not page_errors, "; ".join(page_errors[:3]) or "0 个")

        # ---------- 2. 一级导航 6 组 + 组内二级，逐个切换 ----------
        groups = page.locator(".pa-tab")
        rep.check("一级导航 = 5 组", groups.count() == 5, f"实际 {groups.count()}")
        before = len(page_errors)
        for gname, subs in TABS.items():
            try:
                _click_tab(page, gname)
            except Exception as exc:  # noqa: BLE001
                rep.check(f"切到组「{gname}」", False, repr(exc)[:200])
                continue
            for sname in subs:
                try:
                    _click_tab(page, sname)
                except Exception as exc:  # noqa: BLE001
                    rep.check(f"切到「{sname}」", False, repr(exc)[:200])
        rep.check("切换全部导航无异常", len(page_errors) == before, "; ".join(page_errors[before:before + 3]) or "0 个")
        rep.check("对比组件已挂载", page.locator('[x-data="paCompare()"]').count() == 1)
        # 阶段 B：支线要先说明「不会动当前结论」
        try:
            _click_tab(page, "批量")
            page.wait_for_timeout(300)
            notice = page.evaluate("() => document.querySelector('[x-data]')._x_dataStack[0].pathNotice || ''")
            rep.check("支线说明（批量）", "支线" in notice and "不会动" in notice, notice[:60])
        except Exception as exc:  # noqa: BLE001
            rep.check("支线说明（批量）", False, repr(exc)[:200])
        # 依据组收口：原始请求/响应不再单独占一个子页，并进「调试」页底部可展开
        try:
            _click_tab(page, "调试")
            page.wait_for_timeout(250)
            sub_n = page.locator(".pa-subtab:visible").count()
            rep.check("依据组只剩两个子页", sub_n == 2, f"实际 {sub_n}")
            # 这块的展开状态是持久的：先看当前是不是已经展开，别拿「展开」二字硬点
            if not page.evaluate(
                "() => document.querySelector('[x-data]')._x_dataStack[0].rawOpen === true"
            ):
                page.locator('button:has-text("原始请求 / 响应")').first.click()
            page.wait_for_timeout(400)
            rep.check(
                "原始请求/响应已并入调试页",
                page.evaluate(
                    "() => document.querySelector('[x-data]')._x_dataStack[0].rawOpen === true"
                ),
            )
        except Exception as exc:  # noqa: BLE001
            rep.check("原始请求/响应已并入调试页", False, repr(exc)[:200])
        rep.check(
            "设置抽屉已挂载",
            page.locator('[x-show="settingsOpen"]').count() == 1,
        )
        rep.check(
            "设置 tab 已从一级导航移除",
            page.get_by_role("button", name="设置", exact=True).count() == 0,
        )
        page.get_by_role("button", name="参数", exact=True).click()
        page.wait_for_timeout(900)
        rep.check(
            "设置抽屉可打开",
            page.evaluate("() => document.querySelector('[x-data]')._x_dataStack[0].settingsOpen === true"),
        )
        rep.check(
            "设置-提示词列表已渲染",
            page.locator('[x-show="settingsOpen"] .cursor-pointer').count() > 0,
        )
        rep.check(
            "设置-提示词正文已加载",
            len(page.locator('[x-show="settingsOpen"] pre').inner_text()) > 10,
        )
        page.get_by_role("button", name="关闭", exact=True).click()
        page.wait_for_timeout(250)
        rep.check(
            "设置抽屉可关闭",
            page.evaluate("() => document.querySelector('[x-data]')._x_dataStack[0].settingsOpen === false"),
        )
        rep.check(
            "对比口径选择已挂载",
            page.locator('[x-data="paCompare()"] select[x-model="alignment"] option').count() == 3,
        )
        rep.check(
            "分析版本选择已挂载",
            page.locator('select[x-model="profile"] option').count() >= 2,
        )
        # 高级参数默认收起（P1/IA）：先展开，再验证预设/模型相关控件
        try:
            page.locator('button:has-text("高级参数")').first.click()
            page.wait_for_timeout(250)
        except Exception:  # noqa: BLE001
            pass
        try:
            page.get_by_role("button", name="快速", exact=True).click()
            page.wait_for_timeout(300)
            preset_ok = page.evaluate(
                "() => { const s = document.querySelector('[x-data]')._x_dataStack[0];"
                " return s.analysisPreset === 'fast' && Number(s.form.bars) === 50"
                " && s.alignment === 'custom' && s.analysisThinking === false; }"
            )
            rep.check("速度预设-快速已生效", preset_ok)
        except Exception as exc:  # noqa: BLE001
            rep.check("速度预设-快速已生效", False, repr(exc)[:200])
        try:
            # 高级参数只是偶尔改一次：验完收起来，首屏回到「状态条 + K 线」
            page.locator('.card:has-text("分析设置") button:has-text("收起")').first.click()
            page.wait_for_timeout(250)
            rep.check(
                "高级参数可收起",
                page.evaluate(
                    "() => document.querySelector('[x-data]')._x_dataStack[0].advSettings === false"
                ),
            )
        except Exception as exc:  # noqa: BLE001
            rep.check("高级参数可收起", False, repr(exc)[:200])
        try:
            page.evaluate(
                "() => { const s = document.querySelector('[x-data]')._x_dataStack[0]; s.profile = '616'; s.onProfileChange(); }"
            )
            page.wait_for_timeout(1200)
            switched = page.evaluate("() => window.__PA_PROFILE__")
            rep.check("切到 6.16", switched == "616", f"实际 {switched}")
            page.evaluate(
                "() => { const s = document.querySelector('[x-data]')._x_dataStack[0]; s.profile = '624'; s.onProfileChange(); }"
            )
            page.wait_for_timeout(600)
        except Exception as exc:  # noqa: BLE001
            rep.check("切到 6.16", False, repr(exc)[:200])
        rep.check("批量对比已挂载", page.locator('summary:has-text("批量对比")').count() == 1)
        rep.check("持续跟踪开关已挂载", page.locator('input[x-model="keepAnalysis"]').count() == 1)
        rep.check("实时刷新开关已挂载", page.locator('input[x-model="liveChart"]').count() == 1)
        template_text = (ROOT / "templates" / "pa_analysis.html").read_text(encoding="utf-8")
        rep.check("支撑/阻力指标已写入模板", "支撑区" in template_text and "阻力区" in template_text)
        rep.check("交易记录提示框已写入模板", "交易记录已落盘" in template_text)
        rep.check("演示自动连播按钮已挂载", page.get_by_role("button", name="自动连播").count() == 1)
        rep.check("自动通知配置已挂载", "下单机会自动推送" in template_text)
        rep.check(
            "自动通知配置已加载",
            page.evaluate(
                "() => { const s = document.querySelector('[x-data]')._x_dataStack[0];"
                " return !!(s.tradeLogCfg && typeof s.tradeLogCfg.notify_enabled === 'boolean'); }"
            ),
        )
        page.screenshot(path=str(out_dir / "02-tabs.png"))

        # ---------- 3. 拉 K 线（不调模型） ----------
        _click_tab(page, "实时")
        symbol_input = page.locator('input[x-model="form.symbol"]').first
        symbol_input.fill("茅台")
        try:
            page.wait_for_function(
                "() => { const s = document.querySelector('[x-data]')._x_dataStack[0];"
                " return (s.symbolResults || []).some(x => x.name && x.name.includes('茅台')); }",
                timeout=8000,
            )
            page.locator('div[x-show="symbolOpen"] button').first.click()
            page.wait_for_timeout(300)
            picked = page.evaluate(
                "() => { const s = document.querySelector('[x-data]')._x_dataStack[0]; return s.form.symbol; }"
            )
            rep.check("股票联想（名称→代码）", str(picked).endswith(".SH"), str(picked))
        except Exception as exc:  # noqa: BLE001
            rep.check("股票联想（名称→代码）", False, repr(exc)[:200])
        page.evaluate("() => { const s = document.querySelector('[x-data]')._x_dataStack[0]; s.form.symbol = '600519.SH'; s.form.timeframe = '1d'; s.form.bars = 100; }")
        page.get_by_role("button", name="重新取图").click()
        try:
            page.wait_for_function(
                "() => { const s = document.querySelector('[x-data]')._x_dataStack[0];"
                " return !s.loadingFrame && (s.candles || []).length > 0 && !!s.snapshotId; }",
                timeout=timeout_ms,
            )
            st = _state(page)
            n = len(st.get("candles") or [])
            snap = st.get("snapshotId") or ""
            rep.check("拉 K 线", n > 0, f"{n} 根，snapshot={snap[:12]}")
            rep.check("快照已冻结", bool(snap), str(snap)[:16])
            rep.check("图表已渲染", page.locator("#pa-chart svg").count() > 0, "plotly svg")
            # ---------- 3a1. 裸代码补全：用户手输 600519（不带 .SH）时，表单要跟后端对齐 ----------
            page.evaluate("() => { const s = document.querySelector('[x-data]')._x_dataStack[0]; s.form.symbol = '600519'; }")
            page.get_by_role("button", name="重新取图").click()
            try:
                page.wait_for_function(
                    "() => { const s = document.querySelector('[x-data]')._x_dataStack[0];"
                    " return (s.summary && s.summary.symbol === '600519.SH') && s.form.symbol === '600519.SH'; }",
                    timeout=timeout_ms,
                )
                bare = page.evaluate(
                    "() => { const s = document.querySelector('[x-data]')._x_dataStack[0];"
                    " return s.form.symbol + '|' + (s.frameForm || {}).symbol; }"
                )
                rep.check("裸代码补全后缀", bare == "600519.SH|600519.SH", str(bare))
            except Exception as exc:  # noqa: BLE001
                rep.check("裸代码补全后缀", False, repr(exc)[:160])
            # 复原成带后缀的标准写法，后面的用例都基于它
            page.evaluate("() => { const s = document.querySelector('[x-data]')._x_dataStack[0]; s.form.symbol = '600519.SH'; }")
            page.get_by_role("button", name="重新取图").click()
            page.wait_for_function(
                "() => { const s = document.querySelector('[x-data]')._x_dataStack[0];"
                " return !s.loadingFrame && !!s.snapshotId; }",
                timeout=timeout_ms,
            )
            # ---------- 3a2. 阶段 C：术语文本本身可读（问号随结论区渲染，稍后再验 DOM） ----------
            term_gate = page.evaluate("() => { const s = document.querySelector('[x-data]')._x_dataStack[0]; return s.termText('gate'); }")
            rep.check(
                "术语解释了硬性否决",
                "硬性" in (term_gate or "") and "不是" in (term_gate or ""),
                (term_gate or "")[:42],
            )
            # ---------- 3b. 阶段 B：流程条 / 单一主按钮 / 提交前预检 ----------
            steps = page.locator(".pa-flow-step")
            rep.check("流程条 5 步", steps.count() == 5, f"实际 {steps.count()}")
            rep.check(
                "流程条已点亮取图",
                "取图" in (steps.nth(0).inner_text() or "") and "is-done" in (steps.nth(0).get_attribute("class") or ""),
                (steps.nth(0).get_attribute("class") or ""),
            )
            primaries = page.locator(".pa-statusbar .btn-primary")
            rep.check("状态条只有一个主按钮", primaries.count() == 1, f"实际 {primaries.count()}")
            prim_label = (primaries.first.inner_text() or "").strip()
            rep.check("主按钮跟随状态", prim_label in ("提交分析", "按增量再分析", "再分析一次", "看新结论", "重新分析当前标的"),
                      f"当前 {prim_label!r}")
            pre = page.locator(".pa-preflight")
            pre_txt = (pre.inner_text() or "") if pre.count() else ""
            rep.check("提交前预检可见", "这次提交会发生什么" in pre_txt and ("增量" in pre_txt or "全量" in pre_txt),
                      pre_txt.replace("\n", " ")[:90])
            page.screenshot(path=str(out_dir / "03-frame.png"))
        except PWTimeout:
            rep.check("拉 K 线", False, "超时未出现蜡烛")

        # ---------- 4. 停牌票的数据质检告警 ----------
        page.evaluate(f"() => {{ const s = document.querySelector('[x-data]')._x_dataStack[0]; s.form.symbol = '{SUSPEND_SYMBOL}'; s.form.bars = 60; }}")
        page.get_by_role("button", name="重新取图").click()
        # 固定 sleep 会偶发读到上一帧：等这一只票真的落地再说
        try:
            page.wait_for_function(
                "() => { const s = document.querySelector('[x-data]')._x_dataStack[0];"
                " const sym = (s.summary || {}).symbol || '';"
                " return !s.loadingFrame && sym === '"
                + SUSPEND_SYMBOL
                + "' && ((s.candles || []).length > 0); }",
                timeout=60000,
            )
        except PWTimeout:
            pass
        page.wait_for_timeout(200)
        st = _state(page)
        warns = st.get("warns") or []
        quality = (st.get("summary") or {}).get("quality") or {}
        susp = quality.get("suspended_bars") or quality.get("suspended") or 0
        rep.check("停牌票有质检信息", bool(quality), f"quality keys={list(quality)[:6]}")
        rep.check("停牌票出现告警（前端）", bool(warns), f"{len(warns)} 条：{(warns[:1] or [''])[0] if warns else ''}")
        page.screenshot(path=str(out_dir / "04-quality.png"))

        # ---------- 5. 坏代码的错误路径 ----------
        page.evaluate(f"() => {{ const s = document.querySelector('[x-data]')._x_dataStack[0]; s.form.symbol = '{BAD_SYMBOL}'; s.form.bars = 60; }}")
        page.get_by_role("button", name="重新取图").click()
        try:
            # 坏代码会先查库、再回落 AkShare，最慢几秒；以「出现可读错误」为成功
            page.wait_for_function(
                "() => { const s = document.querySelector('[x-data]')._x_dataStack[0]; return !!s.error; }",
                timeout=60000,
            )
            err = _state(page).get("error") or ""
            rep.check("坏代码给出可读错误", bool(err), str(err)[:120])
        except PWTimeout:
            rep.check("坏代码给出可读错误", False, "60 秒内没有出现错误提示")

        # ---------- 6. 演示回放（不调模型） ----------
        _click_tab(page, "实时")
        before = len(page_errors)
        try:
            page.get_by_role("button", name="演示回放").click()
            page.wait_for_timeout(2600)
            st = _state(page)
            ev = st.get("events") or []
            rep.check("演示回放推进", len(ev) > 0, f"{len(ev)} 条事件")
            rep.check("演示回放无异常", len(page_errors) == before, "; ".join(page_errors[before:before + 2]) or "0 个")
            page.screenshot(path=str(out_dir / "05-demo.png"))
            page.get_by_role("button", name="取消").first.click()
            page.wait_for_timeout(400)
        except Exception as exc:  # noqa: BLE001
            rep.check("演示回放", False, repr(exc)[:200])

        # ---------- 7. 批量扫描的 skip 路径（不送模型） ----------
        _click_tab(page, "批量")
        page.evaluate(
            "() => { const s = document.querySelector('[x-data]')._x_dataStack[0];"
            f" s.scanForm.pool = 'manual'; s.scanForm.symbols = '{BAD_SYMBOL}'; s.scanForm.bars = 60; s.scanForm.workers = 1; }}"
        )
        page.get_by_role("button", name="开始扫描").click()
        try:
            page.wait_for_function(
                "() => { const s = document.querySelector('[x-data]')._x_dataStack[0]; return (s.scanRows || []).length > 0 && !s.scanRunning; }",
                timeout=90000,
            )
            rows = (_state(page).get("scanRows") or [])
            rep.check("扫描 skip 路径", rows and rows[0].get("status") == "skip", json.dumps(rows[:1], ensure_ascii=False)[:200])
            page.screenshot(path=str(out_dir / "06-scan.png"))
        except PWTimeout:
            rep.check("扫描 skip 路径", False, "超时")

        # ---------- 8. 成本 tab ----------
        _click_tab(page, "成本")
        try:
            page.wait_for_function(
                "() => { const s = document.querySelector('[x-data]')._x_dataStack[0]; return !!s.cost; }",
                timeout=timeout_ms,
            )
            cost = _state(page).get("cost") or {}
            total = (cost.get("total") or {})
            rep.check("成本账本加载", bool(total), f"input={total.get('input')} cached={total.get('cached')}")
            page.screenshot(path=str(out_dir / "07-cost.png"))
        except PWTimeout:
            rep.check("成本账本加载", False, "超时")

        # ---------- 9. 记录 tab ----------
        _click_tab(page, "历史记录")
        page.get_by_role("button", name="查询").click()
        page.wait_for_timeout(1500)
        st = _state(page)
        recs = st.get("records") or []
        rep.check("记录列表", len(recs) > 0, f"{len(recs)} 条")
        if recs:
            # 点「时间」单元格而不是行中心：行尾「回放」按钮会抢走中心点的点击，
            # 结果变成启动演示回放（历史踩坑：记录的 record_id 一直是空的）
            page.locator("tbody tr:visible").first.locator("td").first.click()
            page.wait_for_timeout(1800)
            st = _state(page)
            view = st.get("result") or {}
            trace = ((view.get("stage2") or {}).get("decision_trace") or [])
            gate = ((view.get("stage1") or {}).get("gate_trace") or [])
            rep.check("打开一条记录", bool(view.get("record_id")), str(view.get("record_id")))
            rep.check("决策链有节点", bool(trace) or bool(gate), f"决策 {len(trace)} 个 / 闸门 {len(gate)} 个")
            # 阶段 B：记录自带完整结论，流程条应该 5 步全部点亮
            done_steps = page.locator(".pa-flow-step.is-done").count()
            rep.check("回看记录时流程条全部点亮", done_steps == 5, f"实际 {done_steps}")
            rep.check("术语说明（怎么读这一页）", page.locator(".pa-read-help").count() == 1)
            # ---------- 阶段 C：可信度与限制 ----------
            page.get_by_role("button", name="总览", exact=True).click()
            page.wait_for_timeout(400)
            trust_text = page.locator(".pa-trust").first.inner_text() if page.locator(".pa-trust").count() else ""
            term_titles = page.evaluate(
                "() => Array.from(document.querySelectorAll('.pa-term')).map(e => e.getAttribute('title') || '')"
            )
            long_titles = [t for t in term_titles if len(t) > 20]
            rep.check(
                "术语提示可读",
                len(long_titles) > 0,
                f"{len(term_titles)} 个问号，其中 {len(long_titles)} 个有解释",
            )
            rep.check("可信度与限制面板存在", "可信度与限制" in trust_text, trust_text.replace("\n", " ")[:56])
            rep.check("回看记录时限制项写明回看", "回看" in trust_text, trust_text.replace("\n", " ")[:56])
            trust_level = page.evaluate(
                "() => { const s = document.querySelector('[x-data]')._x_dataStack[0]; return s.trustLevel; }"
            )
            rep.check("回看被判为高优先限制", trust_level == "high", f"level={trust_level}")
            # 数据降级注入：不发请求，只改前端状态，验证「降级」也会进限制清单
            degraded = page.evaluate(
                """() => { const s = document.querySelector('[x-data]')._x_dataStack[0];
                    s.summary = Object.assign({}, s.summary, {quality: Object.assign({}, (s.summary||{}).quality, {degraded: true, source: 'akshare', attempts: [{source:'postgres', ok:false, reason:'x'}, {source:'akshare', ok:true}]})});
                    const texts = s.trustItems.map(i => i.text).join(' | ');
                    s.summary = Object.assign({}, s.summary, {quality: Object.assign({}, (s.summary||{}).quality, {degraded: false})});
                    return texts; }"""
            )
            rep.check("数据降级会说清复权口径", "降级" in (degraded or "") and "复权" in (degraded or ""), (degraded or "")[:56])
            # ---------- 阶段 A：成交可得性写进结论 ----------
            exec_text = page.locator(".pa-exec").first.inner_text() if page.locator(".pa-exec").count() else ""
            rep.check(
                "结论开头有成交可得性",
                any(k in exec_text for k in ("可成交", "不可买入", "不可成交", "排队", "挂不进")),
                exec_text.replace("\n", " ")[:48],
            )
            t1_text = page.evaluate("() => document.querySelector('[x-data]')._x_dataStack[0].execT1Text")
            rep.check("T+1 说明带入场价取整", "T+1" in (t1_text or "") and "0.01" in (t1_text or ""), (t1_text or "")[:48])
            one_word = page.evaluate(
                """() => { const s = document.querySelector('[x-data]')._x_dataStack[0];
                    const arr = s.candles || []; if (!arr.length) return 'no-candles';
                    const old = arr[arr.length - 1].status;
                    arr[arr.length - 1].status = '一字涨停';
                    const label = s.execTradeState.label;
                    const inTrust = (s.trustItems || []).some(i => i.key === 'tradeable');
                    arr[arr.length - 1].status = old;
                    return label + '|' + inTrust; }"""
            )
            rep.check(
                "一字板判为不可买入",
                "不可买入" in (one_word or ""),
                str(one_word)[:48],
            )
            rep.check("不可成交会进限制清单", "|true" in str(one_word).lower(), str(one_word)[:48])
            # 回看的数据来源：新记录走旁车快照（source=record），旧记录回落 as_of 重算
            fm = st.get("frameMeta") or {}
            candles = st.get("candles") or []
            if fm.get("source") == "record":
                rep.check(
                    "记录回看走 K 线快照",
                    len(candles) == int(fm.get("actual") or 0) > 0,
                    f"candles={len(candles)} backfilled={fm.get('backfilled')}",
                )
                rep.check(
                    "回看提示说明快照来源",
                    "快照" in (st.get("historyText") or ""),
                    str(st.get("historyText") or "")[:48],
                )
            else:
                rep.check(
                    "旧记录回落 as_of 重算",
                    len(candles) > 0 and "没有存 K 线快照" in (st.get("notice") or ""),
                    f"candles={len(candles)} notice={str(st.get('notice') or '')[:36]}",
                )
            # 依据 · 调试页底部：原始 prompt / 模型输出能展开读到
            try:
                _click_tab(page, "依据")
                _click_tab(page, "调试")
                if not page.evaluate(
                    "() => document.querySelector('[x-data]')._x_dataStack[0].rawOpen === true"
                ):
                    page.locator('button:has-text("原始请求 / 响应")').first.click()
                # 原始记录有 2.5MB，慢机器上 1.2s 不够；等状态里真的落到 rawRecord 再断言
                page.wait_for_function(
                    "() => { const s = document.querySelector('[x-data]')._x_dataStack[0];"
                    " return !!(s.rawRecord && (s.rawRecord.stage1_messages || []).length); }",
                    timeout=20000,
                )
                st2 = _state(page)
                raw = st2.get("rawRecord") or {}
                msgs = len(raw.get("stage1_messages") or [])
                # 每条 prompt 默认折叠（<details>），先展开第一条再读正文
                page.locator('[x-show="rawOpen"] details summary').first.click()
                page.wait_for_timeout(300)
                pre_text = page.locator('[x-show="rawOpen"] details pre').first.inner_text()
                rep.check(
                    "调试页能读到原始 prompt",
                    msgs > 0 and len(pre_text) > 100,
                    f"messages={msgs} pre={len(pre_text)} 字",
                )
            except Exception as exc:  # noqa: BLE001
                rep.check("调试页能读到原始 prompt", False, repr(exc)[:200])
            # 图表联动：结论里的价位能高亮到图上、图上的 K 线能反读出开高低收
            try:
                hot = page.evaluate(
                    """() => {
                        const d = document.querySelector('[x-data]')._x_dataStack[0];
                        const lv = ((d.result.stage1 || {}).support_levels || [])[0];
                        if (!lv) return { skip: true };
                        d.pickLevel('support', lv);
                        const el = document.getElementById('pa-chart');
                        const hotAnn = ((el.layout && el.layout.annotations) || [])
                            .filter((a) => a.bgcolor && a.bgcolor !== 'rgba(255,255,255,0.85)')
                            .map((a) => a.text || '');
                        const c = (d.candles || [])[Math.floor((d.candles || []).length * 0.5)];
                        d.onChartClick({ points: [{ data: { type: 'candlestick' }, customdata: [c.seq] }] });
                        const out = {
                            level: (hotAnn || []).some((t) => t.indexOf('支撑') === 0),
                            barSeq: d.barSeq,
                            readout: d.barReadout || '',
                        };
                        d.clearChartPick();
                        return out;
                    }"""
                )
                rep.check("结论价位可高亮到图上", bool(hot.get("level")), "支撑标签已加重")
                rep.check(
                    "点 K 线显示开高低收",
                    bool(hot.get("barSeq")) and "开" in (hot.get("readout") or ""),
                    str(hot.get("readout") or "")[:40],
                )
            except Exception as exc:  # noqa: BLE001
                rep.check("结论价位可高亮到图上", False, str(exc)[:60])
                rep.check("点 K 线显示开高低收", False, str(exc)[:60])

            has_resume = page.evaluate("typeof paApp().resumeRecord === 'function'")
            rep.check("续跑入口就绪", bool(has_resume), f"resumeRecord={has_resume}")
            rep.check("列表带续跑标记", "resumable" in (recs[0] or {}), )

            # 扫描表点开单票（清单第 4 项）：有记录的行直接回看那一刻的结论与图表，且能一键回表
            rec_id = view.get("record_id") or ""
            try:
                page.evaluate(
                    """(rid) => {
                        const d = document.querySelector('[x-data]')._x_dataStack[0];
                        d.scanRows = [{
                            symbol: '600519.SH', status: 'ok', record_id: rid,
                            cycle_position: 'broad_channel', direction: 'bearish', gate_result: 'proceed',
                            entry_price: 1, stop_loss_price: 1, take_profit_price: 1,
                        }];
                        d.scanStats = { total: 1, trades: 1, waits: 0, gated: 0, skipped: 0, errors: 0 };
                        d.scanReturn = '';
                        d.openScanRow(d.scanRows[0]);
                    }""",
                    rec_id,
                )
                page.wait_for_function(
                    "() => { const s = document.querySelector('[x-data]')._x_dataStack[0];"
                    " return ((s.result || {}).record_id) && s.activeTab === 'overview' && s.scanReturn === 'scan'; }",
                    timeout=timeout_ms,
                )
                st2 = _state(page)
                rep.check(
                    "扫描行可打开记录",
                    (st2.get("result") or {}).get("record_id") == rec_id,
                    str(rec_id),
                )
                back = page.get_by_role("button", name="返回批量扫描")
                rep.check("扫描回看有返回入口", back.count() == 1, f"{back.count()} 个")
                back.first.click()
                page.wait_for_timeout(400)
                rep.check("返回批量扫描", _state(page).get("activeTab") == "scan", _state(page).get("activeTab"))
                page.screenshot(path=str(out_dir / "09-scan-open.png"))
            except Exception as exc:  # noqa: BLE001
                rep.check("扫描行可打开记录", False, repr(exc)[:90])
            page.screenshot(path=str(out_dir / "08-record.png"))

            # 决策树图：切换图/列表，确认 SVG 渲染且不报错
            before = len(page_errors)
            _click_tab(page, "决策树")
            page.wait_for_timeout(600)
            svg_n = page.locator("#pa-tree-graph svg, .pa-tree-wrap svg").count()
            rep.check("决策树图渲染", svg_n > 0 or bool(_state(page).get("treeSummary")), f"svg={svg_n}")
            if svg_n:
                svg = page.locator(".pa-tree-wrap svg").first
                vb0 = svg.get_attribute("viewBox")
                svg.hover()
                page.mouse.wheel(0, -240)
                page.wait_for_timeout(250)
                vb1 = svg.get_attribute("viewBox")
                rep.check("决策树滚轮缩放", vb1 != vb0, f"{vb0} -> {vb1}")
                page.get_by_role("button", name="播放", exact=True).first.click()
                page.wait_for_timeout(900)
                active_n = page.locator(".pa-tree-wrap g.is-active").count()
                rep.check("决策树播放高亮", active_n > 0, f"active={active_n}")
                page.get_by_role("button", name="重置视图", exact=True).first.click()
                page.wait_for_timeout(200)
                vb2 = svg.get_attribute("viewBox")
                rep.check("决策树重置视图", vb2 == vb0, f"{vb2}")
            rep.check("决策树无异常", len(page_errors) == before, "; ".join(page_errors[before:before + 2]) or "0 个")
            page.screenshot(path=str(out_dir / "09-tree.png"))

        # ---------- 收尾 ----------
        rep.check("全流程无 JS 异常", not page_errors, "; ".join(page_errors[:3]) or "0 个")
        rep.check("无 console error", not console_errors, "; ".join(console_errors[:3]) or "0 个")
        browser.close()

    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "base": base,
        "passed": rep.passed,
        "total": len(rep.checks),
        "failed": len(rep.errors),
        "checks": rep.checks,
        "page_errors": page_errors[:20],
        "console_errors": console_errors[:20],
    }
    (out_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n合计 {len(rep.checks)} 项：通过 {rep.passed}，失败 {len(rep.errors)}")
    if rep.errors:
        print("失败项：" + "；".join(rep.errors))
    print(f"截图与报告：{out_dir}")
    return 0 if not rep.errors else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:7865")
    ap.add_argument("--out", default="outputs/pa_browser")
    ap.add_argument("--headed", action="store_true")
    args = ap.parse_args()
    out_dir = Path(args.out)
    if not out_dir.is_absolute():
        out_dir = Path(__file__).resolve().parents[1] / out_dir
    try:
        return run(args.base.rstrip("/"), out_dir, headed=args.headed)
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
