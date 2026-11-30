# -*- coding: utf-8 -*-
"""单一口径(HMM 11 档)不变式测试.

背景: 2026-11-28~29 把六档/B1 口径整体删除, 只保留 HMM 11 档。删改面很大
(11 个模块 + 4 张表 + 20 个信号键 + 前端 24 个 B1 区块), 没有自动化回归时,
下一次改动很容易把已删的旧标识/旧表名重新引回来。

这里只做两类**便宜且稳定**的检查:
1. 不变式(纯内存/静态): 版本常量、11 档标签、标签代次、角色集合、无旧标识。
2. 数值算法: AUC / 分位差 / 矩阵同档位增量, 用构造数据验证符号与方向。

需要真实库的检查(接口行数、卡片列、视图口径)用 ``ROTATION_TEST_DB=1`` 打开,
默认跳过 —— 它们慢(overview 15s 级)且依赖行情更新节奏。

运行:
    python -m unittest discover -s tests/rotation -t . -v
    # 含库检查
    $env:ROTATION_TEST_DB=1; python -m unittest discover -s tests/rotation -t . -v
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DB = os.getenv("ROTATION_TEST_DB", "").strip().lower() in ("1", "true", "yes")


class TestVersionAndStages(unittest.TestCase):
    def test_single_caliber_constants(self):
        from services.rotation_state import versions as v
        self.assertEqual(v.STATE_MAIN, "hmm11")
        self.assertEqual(v.MAIN, "hmm11")
        self.assertEqual(v.STATE_VERSION, "hmm11")
        self.assertEqual(v.HMM_VERSION, "hmm11")
        # 2026-11-30 结构清理: 恒真/恒假的兼容壳(is_hmm 等)已删除, 不再对外暴露
        for gone in ("is_hmm", "is_six_stage", "b1_main_enabled",
                     "KNOWN_VERSIONS", "SHADOW", "PROD_VERSION", "B1_VERSION"):
            self.assertFalse(hasattr(v, gone), gone)

    def test_tag_column_semantics(self):
        """decision_tag_v2 的 v2 指算法代, 不是词表代次; 取值必须走 tag_store."""
        from services.rotation_state import tag_store as ts
        self.assertEqual(ts.TAG_COLUMN, "decision_tag_v2")
        self.assertEqual(ts.LEGACY_TAG_COLUMN, "decision_tag")
        self.assertEqual(ts.tag_of({"decision_tag_v2": "强势机会"}), "强势机会")
        self.assertEqual(ts.tag_of({"decision_tag_v2": "", "decision_tag": "风险优先"}),
                         "风险优先")
        self.assertIsNone(ts.tag_of({}))

    def test_eleven_stages_and_labels(self):
        from services.rotation_state.stage_hmm import STAGE_KEYS, STAGE_LABELS
        self.assertEqual(len(STAGE_KEYS), 11)
        self.assertEqual(len(STAGE_LABELS), 11)
        keys = set(STAGE_KEYS.values())
        # 六个六档时代的老名字不应再出现
        for old in ("ferment", "diverge", "ebb"):
            self.assertNotIn(old, keys)
        self.assertEqual(STAGE_KEYS[0], "ice")

    def test_state_roles_no_six_tables(self):
        from services.rotation_state import state_roles as sr
        self.assertFalse(hasattr(sr, "project_to_six"))
        self.assertFalse(hasattr(sr, "PROJECTION_11_TO_6"))
        self.assertEqual(set(sr.ROLES), {"hmm11"})
        # 角色集合是 11 档英文键; 六档老名字不应再出现
        keys = {k for v in sr.ROLES.values() for vals in v.values() for k in vals}
        # 注意用集合精确匹配: "diverge" 是 "mid_diverge" 的子串, 不能用字符串包含判断
        for old in ("ferment", "diverge", "ebb"):
            self.assertNotIn(old, keys)
        self.assertIn("ice", sr.HMM_START_SRC)
        self.assertTrue(sr.members("start"))
        self.assertEqual(sr.rank_of("ice"), 0)
        self.assertIsNone(sr.rank_of("ferment"))


class TestTagEra(unittest.TestCase):
    def test_four_eras(self):
        from services.rotation_state import tag_era as te
        self.assertEqual(len(te.describe()), 4)
        self.assertEqual(te.era_of("2026-03-02")["key"], "era1")
        self.assertEqual(te.era_of("2026-07-15")["key"], "era2")
        self.assertEqual(te.era_of("2026-10-20")["key"], "era3")
        self.assertEqual(te.era_of("2026-11-27")["key"], "era4")
        self.assertTrue(te.era_of("2026-11-27")["current"])
        self.assertEqual(te.era_of("2020-01-01")["key"], "unknown")

    def test_note_mentions_era(self):
        from services.rotation_state.tag_era import note_for
        self.assertIn("era4", note_for("2026-11-27"))
        self.assertIn("era3", note_for("2026-10-20"))


class TestLegacyIdentifiersGone(unittest.TestCase):
    """旧口径的表名/列名/标识不应再出现在运行代码里."""

    FORBIDDEN = (
        "trade_rotation_state_daily_v2",
        "rotation_state_b1_shadow",
        "rotation_q5c_b1_shadow",
        "trade_rotation_state_b1",
        "current_stage_six",
        "p_next1_advance",
        "p_next3_ferment",
        "state_b1_pending",
        "ROTATION_SHADOW",
        "backfill_hmm_shadow",
    )
    SCAN_DIRS = ("services", "routes", "scripts", "templates", "static")
    SUFFIXES = (".py", ".js", ".html", ".sql")

    def test_no_forbidden_tokens(self):
        hits = []
        for d in self.SCAN_DIRS:
            base = ROOT / d
            if not base.exists():
                continue
            for p in base.rglob("*"):
                if not p.is_file() or p.suffix not in self.SUFFIXES:
                    continue
                if ".tmp" in p.parts or "third_party" in p.parts:
                    continue
                try:
                    text = p.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                for tok in self.FORBIDDEN:
                    if tok in text:
                        hits.append(f"{p.relative_to(ROOT)}: {tok}")
        self.assertEqual(hits, [], "旧口径标识仍在运行代码里: %s" % hits)


class TestAxisValidationMath(unittest.TestCase):
    def test_params(self):
        from services.rotation_eval import axis_validation as av
        self.assertEqual(av.VALIDATION_VERSION, 6)
        self.assertEqual(tuple(av.WINDOWS), (60, 120, 160))
        self.assertAlmostEqual(av.DAILY_CORR_SHARE_MAX, 0.30)
        self.assertAlmostEqual(av.DD_THRESHOLD, -0.08)
        # 机会轴是档位函数, 与强度轴的共动是设计使然 -> 该对不进共动判据
        self.assertIn("strength_pct_vs_opportunity_pct", av.CORR_EXEMPT_PAIRS)
        # gate 三项: 共动 / 机会·结构 / 风险; 矩阵与收益口径只展示
        self.assertEqual(tuple(av.GATE_ITEMS), ("correlation", "opportunity_structure", "risk"))
        self.assertAlmostEqual(av.STRUCT_AUC_MIN, 0.60)

    def test_auc_perfect_separation(self):
        import numpy as np
        from services.rotation_eval.axis_validation import _auc
        score = np.array([0.1, 0.2, 0.8, 0.9])
        label = np.array([0, 0, 1, 1])
        self.assertAlmostEqual(_auc(score, label), 1.0)
        self.assertAlmostEqual(_auc(-score, label), 0.0)
        # 常数分数 = 0.5
        self.assertAlmostEqual(_auc(np.array([0.5, 0.5, 0.5, 0.5]), label), 0.5)

    def test_quantile_diff_direction(self):
        import numpy as np
        from services.rotation_eval.axis_validation import _quantile_diff
        # 样本要够大: 分位桶需 ≥ MIN_DECILE_N(100) 行才会给出点估计
        score = np.linspace(0, 1, 4000)
        # 高分位正收益、低分位负收益 → 差为正
        excess = score - 0.5
        diff, n_top, n_bot = _quantile_diff(score, excess)
        self.assertGreater(diff, 0)
        self.assertGreater(n_top, 0)
        self.assertGreater(n_bot, 0)
        # 反向 → 差为负
        diff2, _, _ = _quantile_diff(score, -excess)
        self.assertLess(diff2, 0)

    def test_same_stage_point_sign(self):
        import pandas as pd
        from services.rotation_eval.axis_validation import _same_stage_point
        # 两个档位, 每档 100 行/2 天; 高机会分组超额更高
        rows = []
        for stage in ("ice", "low_start"):
            for day in ("2026-11-26", "2026-11-27"):
                for i in range(50):
                    hi = i < 25
                    rows.append({
                        "d": day, "stage11": stage, "opportunity_pct": 0.9 if hi else 0.2,
                        "excess5": 0.01 if hi else -0.01,
                    })
        val = _same_stage_point(pd.DataFrame(rows))
        self.assertIsNotNone(val)
        self.assertGreater(val, 0)


class TestQ7xFeatures(unittest.TestCase):
    def test_feature_groups(self):
        from services.rotation_state import q7x
        self.assertEqual(len(q7x.INPUT_KEYS), 17)
        self.assertEqual(len(q7x.CARD_KEYS), 5)
        self.assertEqual(len(q7x.EVENT_TYPES), 10)
        # 卡片组不应再包含六档定宽列
        for bad in ("p_next1_advance", "p_next3_ebb", "current_stage_six"):
            self.assertNotIn(bad, q7x.CARD_KEYS)
            self.assertNotIn(bad, q7x.FEATURES)
        self.assertTrue(all(f.startswith("st_") for f in q7x.STAGE_FEATURES))
        self.assertEqual(len(q7x.STAGE_FEATURES), 11)


@unittest.skipUnless(DB, "需要真实库: 设 ROTATION_TEST_DB=1")
class TestDatabase(unittest.TestCase):
    def test_overview_rows_and_stage_legend(self):
        from services.rotation_hub.overview import build_overview
        payload = build_overview(None, section="summary")
        self.assertTrue(payload.get("ok"), payload.get("message"))
        rows = payload["market_table"]
        self.assertGreater(len(rows), 200)
        self.assertEqual(len(payload["stage_legend"]), 11)
        self.assertIn(payload["market_table"][0]["stage"], {s["key"] for s in payload["stage_legend"]})

    def test_card_has_no_legacy_columns(self):
        from services.rotation.rotation_core import execute_query
        rows = execute_query(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'rotation_state_card_daily'")
        cols = {r["column_name"] for r in rows}
        for bad in ("current_stage_six", "p_next1_advance", "p_next3_ebb", "b1_status"):
            self.assertNotIn(bad, cols)
        for good in ("current_state_hmm", "p_next1_hmm", "p_next3_hmm", "p_up10_xsec"):
            self.assertIn(good, cols)

    def test_base_has_no_stage_columns(self):
        from services.rotation.rotation_core import execute_query
        rows = execute_query(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'trade_rotation_state_base'")
        cols = {r["column_name"] for r in rows}
        self.assertNotIn("stage", cols)
        self.assertNotIn("stage_reason", cols)
        self.assertNotIn("stage_days", cols)


if __name__ == "__main__":
    unittest.main(verbosity=2)
