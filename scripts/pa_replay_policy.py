"""回放结果离线重算：对已落盘的案例套用不同「执行策略」，不调用任何模型。

用途：回答「如果在执行层加一条规则，同样的 AI 输出会变成什么样」。
成本：0 token；耗时：秒级。

用法：
    python scripts/pa_replay_policy.py                    # 默认读 outputs/pa_replay/cases
    python scripts/pa_replay_policy.py --dir 其它目录

判据说明：
    * 成交/止盈/止损来自 cases/*.json 的 settlement，本脚本不重新结算。
    * 扣费按双边 0.1% ÷ 中位止损距离 1.30% ≈ 0.077R/笔（与文档一致）。
    * 「放弃信号」= 策略未采纳、因而没有发生的交易（R 记 0，不计入均值分母）。
"""
from __future__ import annotations

import argparse
import glob
import io
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

FEE_R = 0.077


@dataclass
class Case:
    symbol: str
    day: str
    s1: dict[str, Any]
    s2: dict[str, Any]
    st: dict[str, Any]

    @property
    def has_signal(self) -> bool:
        return bool(self.st.get("entry"))

    @property
    def filled(self) -> bool:
        return bool(self.st.get("filled"))

    @property
    def r(self) -> float | None:
        return self.st.get("r")

    @property
    def cycle(self) -> str:
        return str(self.s1.get("cycle_position") or "")

    @property
    def conf(self) -> int:
        return int(self.s2.get("trade_confidence") or 0)

    def direction_consistent(self) -> bool | None:
        """信号方向是否与阶段一诊断方向一致；阶段一 neutral 时返回 None。"""
        d1 = str(self.s1.get("direction") or "").lower()
        d2 = str(self.s2.get("order_direction") or "")
        if not d2:
            return None
        if d1 == "bullish":
            return "多" in d2
        if d1 == "bearish":
            return "空" in d2
        return None


def load_cases(directory: Path) -> list[Case]:
    out: list[Case] = []
    for path in sorted(glob.glob(str(directory / "cases" / "*.json"))):
        raw = json.load(io.open(path, encoding="utf-8"))
        if raw.get("status") != "ok":
            continue
        out.append(Case(
            symbol=raw.get("symbol", ""),
            day=str(raw.get("day", "")),
            s1=raw.get("stage1") or {},
            s2=raw.get("stage2") or {},
            st=raw.get("settlement") or {},
        ))
    return out


@dataclass
class Policy:
    name: str
    take: Callable[[Case], bool]
    note: str = ""


POLICIES = [
    Policy("A 基线（全部采纳）", lambda c: True, "现在页面/回放的实际行为"),
    Policy("B 禁做 trading_range", lambda c: c.cycle != "trading_range",
           "上游《震荡区间交易策略》本来就要求 neutral/中部不下单"),
    Policy("C 只做与阶段一同向", lambda c: c.direction_consistent() is True,
           "上游要求「仅顺 direction 交易」"),
    Policy("D B+C", lambda c: c.cycle != "trading_range" and c.direction_consistent() is True,
           "两条结构性规则叠加"),
    Policy("E 只做 conf>=55", lambda c: c.conf >= 55, "反例：用自报信心度做筛选"),
    Policy("F 只做 broad_channel", lambda c: c.cycle == "broad_channel",
           "反例：只挑历史表现好的周期（过拟合示范）"),
    Policy("G 区间+无方向→不下单", lambda c: not (c.cycle == "trading_range" and str(c.s1.get("direction")) == "neutral"),
           "最贴近上游原文的一条：区间里阶段一判 neutral 就不下单"),
    Policy("H G+只做同向", lambda c: (not (c.cycle == "trading_range" and str(c.s1.get("direction")) == "neutral"))
           and c.direction_consistent() is True, "G 再叠加同向约束"),
]


def evaluate(cases: list[Case], policy: Policy) -> dict[str, Any]:
    taken = [c for c in cases if c.has_signal and policy.take(c)]
    filled = [c for c in taken if c.filled and c.r is not None]
    rs = [c.r for c in filled]
    total = sum(rs) if rs else 0.0
    wins = sum(1 for x in rs if x > 0)
    return {
        "name": policy.name,
        "signals": len(taken),
        "filled": len(filled),
        "win_rate": (wins / len(rs) * 100) if rs else 0.0,
        "total_r": total,
        "avg_r": (total / len(rs)) if rs else 0.0,
        "net_r": total - len(rs) * FEE_R,
        "skipped_filled": sum(1 for c in cases if c.has_signal and c.filled and not policy.take(c)),
        "skipped_win": sum(1 for c in cases if c.has_signal and c.filled and not policy.take(c) and (c.r or 0) > 0),
        "skipped_r": sum((c.r or 0.0) for c in cases if c.has_signal and c.filled and not policy.take(c)),
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="回放结果离线策略重算")
    ap.add_argument("--dir", default="outputs/pa_replay", help="回放输出目录（含 cases/）")
    args = ap.parse_args()

    cases = load_cases(Path(args.dir))
    signals = [c for c in cases if c.has_signal]
    print(f"案例 {len(cases)} 个，其中有交易信号 {len(signals)} 个（成交 {sum(1 for c in signals if c.filled)}）\n")

    rows = [evaluate(cases, p) for p in POLICIES]
    head = f"{'策略':<22}{'采纳':>5}{'成交':>5}{'胜率':>7}{'总R':>8}{'每笔':>7}{'扣费后':>8}{'砍掉盈利单':>10}{'砍掉R':>8}"
    print(head)
    print("-" * len(head))
    for r in rows:
        print(f"{r['name']:<22}{r['signals']:>5}{r['filled']:>5}{r['win_rate']:>6.1f}%"
              f"{r['total_r']:>8.2f}{r['avg_r']:>7.2f}{r['net_r']:>8.2f}"
              f"{r['skipped_win']:>10}{r['skipped_r']:>8.2f}")

    print("\n说明：")
    for p in POLICIES:
        print(f"  {p.name}：{p.note}")

    print("\ntrading_range 里的成交明细（B 砍掉的部分）：")
    for c in cases:
        if c.cycle == "trading_range" and c.filled:
            print(f"  {c.day} {c.symbol} {c.s2.get('order_type')}/{c.s2.get('order_direction')} "
                  f"conf={c.conf} r={c.r} stage1={c.s1.get('direction')} 同向={c.direction_consistent()}")


if __name__ == "__main__":
    main()
