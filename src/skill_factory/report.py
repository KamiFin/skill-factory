from __future__ import annotations

import datetime
import json
from pathlib import Path

from .fsutil import private_dir, write_private
from .runner import arm_sha, has_skill, skill_target


def skill_quality(suite, results) -> dict:
    now = datetime.datetime.now(datetime.timezone.utc)
    rows = []
    for arm in (a for a in results["arms"] if has_skill(suite.arms[a])):
        arm_m = results["metrics"]["arms"].get(arm)
        comp = next((c for c in results["metrics"]["comparison"] if c["arm"] == arm), None)
        ablation = None
        if comp and comp["win_rate"] is not None:
            ablation = {"date": now.date().isoformat(), "with_skill_win_rate": comp["win_rate"],
                        "runs": results["runs_per_case"]}
        rows.append({
            "arm": arm, "skill": skill_target(suite, suite.arms[arm])[0],
            "source": suite.skill.source if suite.skill else "vault", "sha": arm_sha(suite.arms[arm]),
            "scan_verdict": "not_scanned", "scan_findings": None, "lint_failures": [],
            "calls_30d": None, "calls_typed_30d": None, "context_tokens_per_call": None,
            "cost_usd_per_call_est": arm_m["mean_cost_usd"] if arm_m else None,
            "papercuts_open": None, "last_ablation": ablation, "last_checked": now.date().isoformat(),
        })
    return {"generated_at": now.isoformat(timespec="seconds"), "skills": rows}


def write_outputs(suite, results) -> Path:
    out = private_dir(results["out_dir"])
    write_private(out / "results.json", json.dumps(results, indent=1))
    write_private(out / "skill_quality.json", json.dumps(skill_quality(suite, results), indent=1))
    return out


def _pct(x):
    return "-" if x is None else f"{x * 100:.0f}%"


def summary_text(results) -> str:
    m = results["metrics"]
    k = results["runs_per_case"]
    lines = [f"suite {results['suite']}  run {results['run_id']}  runs/case {k}  "
             f"spent ${results['spent_usd']:.3f}" + (f" of ${results['max_usd']:.2f}" if results["max_usd"] else "")]
    if results["partial"]:
        skipped = sum(1 for r in results["runs"] if r["status"] == "skipped")
        lines.append(f"PARTIAL: cost cap reached, {skipped} runs not executed")
    if results.get("preflight"):
        lines.append(f"preflight {results['preflight']['status']} (sandbox {results['preflight']['sandbox']})")
    lines.append("")
    lines.append(f"{'arm':<10}{'pass':>9}{'rate':>6}{'pass@k':>8}{'pass^k':>8}{'trigger':>9}{'cost$':>8}"
                 f"{'host$':>8}{'secs':>6}{'err':>5}")
    for arm, a in m["arms"].items():
        cost = "-" if a["mean_cost_usd"] is None else f"{a['mean_cost_usd']:.4f}"
        host = "-" if a.get("mean_cost_usd_host") is None else f"{a['mean_cost_usd_host']:.4f}"
        secs = "-" if a["mean_duration_s"] is None else f"{a['mean_duration_s']:.0f}"
        lines.append(f"{arm:<10}{a['passed']:>5}/{a['runs']:<3}{_pct(a['pass_rate']):>6}{_pct(a['pass_at_k']):>8}"
                     f"{_pct(a['pass_hat_k']):>8}{_pct(a['trigger_rate']):>9}{cost:>8}{host:>8}{secs:>6}"
                     f"{a['errors']:>5}")
    names = list(dict.fromkeys(k for a in m["arms"].values() for k in a.get("measures", {})))
    if names:
        lines.append("")
        lines.append(f"{'measure (mean)':<24}" + "".join(f"{a:>10}" for a in m["arms"]))
        for name in names:
            vals = [(a.get("measures", {}).get(name) or {}).get("mean") for a in m["arms"].values()]
            lines.append(f"{name:<24}" + "".join(f"{'-' if v is None else format(v, '.3f'):>10}" for v in vals))
    if m["comparison"]:
        lines.append("")
        sources = results.get("arm_sources") or {}
        for c in m["comparison"]:
            label = "skill arm vs none" if sources.get(c["arm"]) and not sources.get(c["baseline"]) else "arm vs baseline"
            lines.append(f"{label}: {c['arm']} {_pct(c['pass_rate'])} vs {c['baseline']} "
                         f"{_pct(c['baseline_pass_rate'])}  delta {c['delta'] * 100:+.0f} pts  "
                         f"win rate {_pct(c['win_rate'])}")
    lines.append("")
    arms = list(m["arms"])
    lines.append(f"{'case':<16}" + "".join(f"{a:>8}" for a in arms))
    for cid in results["cases"]:
        row = f"{cid:<16}"
        for a in arms:
            c = m["arms"][a]["cases"].get(cid)
            row += f"{(str(round(c['pass_rate'] * c['k'])) + '/' + str(c['k'])) if c else '-':>8}"
        lines.append(row + ("  INVALID (passes on untouched fixture)" if cid in m["invalid_cases"] else ""))
    fails = {}
    for r in results["runs"]:
        if r["status"] == "skipped":
            continue
        if r["error"]:
            key = (r["arm"], r["case"], "RUN ERROR: " + r["error"][:80])
            fails[key] = fails.get(key, 0) + 1
        for g in r["graders"]:
            if not g["passed"]:
                key = (r["arm"], r["case"], f"{g['name']} ({g['reason'][:60]})")
                fails[key] = fails.get(key, 0) + 1
    lines.append("")
    lines.append("failed graders (arm / case: grader x count):")
    for (a, c, name), n in sorted(fails.items()):
        lines.append(f"  {a} / {c}: {name} x{n}")
    if not fails:
        lines.append("  none")
    lines.append(f"\nresults: {results['out_dir']}")
    return "\n".join(lines)
