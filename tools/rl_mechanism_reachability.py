"""T4 真实运行机制可达性审计

读取阶段 5 的 8 组结果, 检查每个机制在真实训练中是否真的被触发:
  - 相关性惩罚 / 暴露惩罚(仅开启组) / 冠军闸门 / 退化拦截 / 重启 / 熵坍塌
  - 重复惩罚 / 非法 / 常数 / 弱 IC 门控 / 精英池容量 / 唯一公式数
输出逐组 PASS/FAIL 与汇总。
"""

import glob
import json
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "outputs")


def load_runs():
    runs = []
    for d in sorted(glob.glob(os.path.join(OUT, "rl_stage5_*"))):
        fs = [p for p in glob.glob(os.path.join(d, "stage5_*.json"))
              if os.path.basename(p) != "summary.json"]
        if not fs:
            continue
        with open(fs[0], "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("summary"):
            runs.append(data)
    return runs


def agg(run):
    hist = run.get("training_history") or []
    n_total = sum(h.get("n_total") or 0 for h in hist)
    s = {
        "run": run["run_id"],
        "exposure_on": bool((run.get("config") or {}).get("exposure")),
        "corr": sum(h.get("n_corr_penalized") or 0 for h in hist),
        "expo": sum(h.get("n_exposure_penalized") or 0 for h in hist),
        "champ": sum(h.get("n_champion_dispersion_gated") or 0 for h in hist),
        "deg": sum(h.get("n_degenerate") or 0 for h in hist),
        "rep": sum(h.get("n_rep_penalized") or 0 for h in hist),
        "illegal": sum(h.get("n_illegal") or 0 for h in hist),
        "const": sum(h.get("n_const") or 0 for h in hist),
        "weak_ic": sum(h.get("n_weak_ic") or 0 for h in hist),
        "restart": (run.get("summary") or {}).get("restart_count") or 0,
        "ent_min": (run.get("summary", {}).get("entropy") or {}).get("min"),
        "below": (run.get("summary", {}).get("entropy") or {}).get("steps_below_collapse"),
        "elite": run.get("summary", {}).get("elite_pool_size"),
        "unique_steps": sum(1 for h in hist if (h.get("unique_formulas") or 0) > 1),
        "n_total": n_total,
    }
    return s


def main():
    runs = load_runs()
    if not runs:
        print("没有找到阶段 5 结果")
        return 1
    rows = [agg(r) for r in runs]
    checks = []
    for s in rows:
        c = []
        c.append(("corr>0", s["corr"] > 0, s["corr"]))
        c.append(("champ>0", s["champ"] > 0, s["champ"]))
        c.append(("deg>0", s["deg"] > 0, s["deg"]))
        c.append(("rep>0", s["rep"] > 0, s["rep"]))
        c.append(("weak_ic>0", s["weak_ic"] > 0, s["weak_ic"]))
        c.append(("restart>0", s["restart"] > 0, s["restart"]))
        c.append(("ent_min<0.736", s["ent_min"] is not None and s["ent_min"] < 0.736,
                  s["ent_min"]))
        c.append(("below>0", (s["below"] or 0) > 0, s["below"]))
        c.append(("elite=60", s["elite"] == 60, s["elite"]))
        c.append(("unique_steps>0", s["unique_steps"] > 0, s["unique_steps"]))
        if s["exposure_on"]:
            c.append(("expo>0(开启组)", s["expo"] > 0, s["expo"]))
        else:
            c.append(("expo=0(关闭组)", s["expo"] == 0, s["expo"]))
        checks.append((s, c))

    for s, c in checks:
        ok = all(x[1] for x in c)
        print(f"[{'PASS' if ok else 'FAIL'}] {s['run']}  "
              f"corr={s['corr']} expo={s['expo']} champ={s['champ']} "
              f"deg={s['deg']} rep={s['rep']} weak={s['weak_ic']} "
              f"restart={s['restart']} ent_min={s['ent_min']:.3f} "
              f"elite={s['elite']}", flush=True)
        for name, passed, val in c:
            if not passed:
                print(f"     -> {name} 实际={val}", flush=True)

    print("-" * 70)
    n_ok = sum(1 for _, c in checks if all(x[1] for x in c))
    print(f"T4: PASS {n_ok}/{len(checks)} 组")

    print("\n机制汇总（8 组）:")
    for key in ("corr", "expo", "champ", "deg", "rep", "illegal", "const",
                "weak_ic", "restart", "elite", "unique_steps"):
        vals = [s[key] for s in rows]
        print(f"  {key:10s} min={min(vals)} max={max(vals)}")
    return 0 if n_ok == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
