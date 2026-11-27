# -*- coding: utf-8 -*-
"""HMM 11 档影子通道回填.

用途: 在 ``ROTATION_STATE=hmm11`` 下把影子窗口补齐, 供 P5 并行验收使用。
做三件事, 全部是**加法**:

1. ``state_card.sync_hmm_card(d)``  —— 11 档档位/天数/转移先验写入 ``*_hmm`` 列
2. ``state_card.sync_q2_hmm(d, m1, m3)`` —— Q2 模型概率写入 ``p_next1_hmm``/``p_next3_hmm``
3. ``compute_day`` 的结果只取长表信号, 写 ``rotation_signal_daily_hmm11``
   (不写状态卡: 卡片主列仍归默认口径所有)

用法::

    ROTATION_STATE=hmm11 python scripts/backfill_hmm_shadow.py --start 2026-10-27 --end 2026-11-26
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from typing import Any, Dict, List

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("ROTATION_STATE", "hmm11")
# 这是影子工具: 长表固定写后缀表(ROTATION_SHADOW=1), 不动主口径的信号行。
# 切换主口径之后若要留 v2 对照, 把它换成 ROTATION_STATE=state_v2 再跑即可。
# `--main`: 切主口径后回填历史窗口用——写主长表 + 主卡片列, 让该窗口的
# Q3b/Q4b 等定宽列也变成 11 档数值(否则历史段还是 v2 数值, 新旧混在一起)。
if "--main" in sys.argv:
    os.environ["ROTATION_SHADOW"] = "0"
else:
    os.environ.setdefault("ROTATION_SHADOW", "1")

from services.rotation.rotation_core import execute_query  # noqa: E402
from services.rotation_state import level_calib, versions  # noqa: E402
from services.rotation_hub import state_card  # noqa: E402
from services.rotation_ml.state_model import predict_range  # noqa: E402


def _dates(start: str, end: str) -> List[str]:
    rows = execute_query(
        "SELECT DISTINCT trade_date FROM trade_rotation_state_hmm "
        "WHERE entity_type = 'concept' AND trade_date BETWEEN %s AND %s "
        "ORDER BY trade_date", (start, end))
    return [str(r["trade_date"])[:10] for r in rows]


def backfill(start: str, end: str) -> Dict[str, Any]:
    if not versions.is_hmm():
        raise SystemExit("必须在 ROTATION_STATE=hmm11 下运行(当前 %s)"
                         % versions.STATE_MAIN)
    dates = _dates(start, end)
    if not dates:
        return {"ok": False, "message": "窗口内没有 hmm 状态行"}

    t0 = time.time()
    # 先验必须用足够长的历史窗口: build_prior_series 需要前一交易日的档位来统计迁移,
    # 只传单日窗口会退化成空表(merge on prev_date 报 dtype 错)。
    prior_start = state_card.PRIOR_START if hasattr(state_card, "PRIOR_START") else "2026-01-26"
    priors = state_card.build_prior_series(prior_start, dates[-1])
    m1 = predict_range(dates[0], dates[-1], 1)
    m3 = predict_range(dates[0], dates[-1], 3)
    # Q3b/Q4b 水平校准要用"当日的预测", 回填期间逐日读信号表会拿不到早期的预测,
    # 直接把整窗预测灌进去(仍是逐日 point-in-time 的模型输出, 不含未来信息)。
    primed = level_calib.prime_predictions(m3["probs"], prior_start, dates[-1])
    print("prior+predict %.1fs, %d 个交易日, 校准预测 Q4b %d / Q3b %d 行" % (
        time.time() - t0, len(dates), primed.get("q4b", 0), primed.get("q3b", 0)))

    out: Dict[str, Any] = {"ok": True, "days": 0, "signals": 0,
                           "card": 0, "q2": 0, "start": dates[0],
                           "end": dates[-1], "write_table": state_card.SIGNAL_WRITE_TABLE}
    main_mode = not os.environ.get("ROTATION_SHADOW", "").strip().lower() in (
        "1", "true", "yes", "on")
    for d in dates:
        t1 = time.time()
        rows = state_card.compute_day(d, priors.get(d) or {}, m1, m3)
        if main_mode:
            # 主口径回填: 卡片定宽列 + 主长表一起重写, 当天不留 v2 残值
            out["signals"] += state_card.save_day(rows, d)
        else:
            out["signals"] += state_card._save_signals(rows, d)
        out["days"] += 1
        card = state_card.sync_hmm_card(d)
        out["card"] += int(card.get("updated") or 0)
        q2 = state_card.sync_q2_hmm(d, m1, m3)
        out["q2"] += int(q2.get("updated") or 0)
        print("  %s signals=%d card=%d q2=%d (%.1fs)" % (
            d, len(rows), card.get("updated") or 0, q2.get("updated") or 0,
            time.time() - t1))
    out["elapsed"] = round(time.time() - t0, 1)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2026-10-27")
    ap.add_argument("--end", default=None)
    ap.add_argument("--out", default=None, help="把结果写成 JSON(供父进程读取)")
    ap.add_argument("--main", action="store_true",
                    help="按主口径回填(写主长表+主卡片列); 切口径后补历史窗口用")
    args = ap.parse_args()
    end = args.end or str(execute_query(
        "SELECT MAX(trade_date) AS d FROM trade_rotation_state_hmm")[0]["d"])[:10]
    print("mode=%s shadow_table=%s" % (versions.STATE_MAIN,
                                       state_card.SIGNAL_WRITE_TABLE))
    result = backfill(args.start, end)
    print(result)
    if args.out:
        import json
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(result, fh, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
