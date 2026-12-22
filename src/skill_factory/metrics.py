from __future__ import annotations


def pass_at_k(outcomes) -> bool:
    return any(outcomes)


def pass_hat_k(outcomes) -> bool:
    return len(outcomes) > 0 and all(outcomes)


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def _group(runs):
    return {
        "runs": len(runs),
        "passed": sum(1 for r in runs if r["passed"]),
        "errors": sum(1 for r in runs if r["status"] == "error"),
        "pass_rate": (sum(1 for r in runs if r["passed"]) / len(runs)) if runs else None,
        "mean_cost_usd": _mean([r.get("cost_usd") for r in runs]),
        "mean_cost_usd_host": _mean([r.get("cost_usd_host") for r in runs]),
        "mean_duration_s": _mean([r.get("duration_s") for r in runs]),
    }


def _measures(runs):
    ok = [r.get("measures") or {} for r in runs if r["status"] == "ok"]
    out = {}
    for name in dict.fromkeys(k for m in ok for k in m):
        vals = [m[name] for m in ok if m.get(name) is not None]
        out[name] = {"mean": _mean(vals), "n": len(vals)}
    return out


def compute_metrics(runs, case_tags, skill_arms, baseline, invalid=(), compared=None) -> dict:
    compared = skill_arms if compared is None else compared
    invalid = set(invalid)
    done = [r for r in runs if r["status"] != "skipped"]
    arms = {}
    for arm in dict.fromkeys(r["arm"] for r in done):
        arm_runs = [r for r in done if r["arm"] == arm]
        cases = {}
        for cid in case_tags:
            cr = [r for r in arm_runs if r["case"] == cid]
            if not cr:
                continue
            outs = [bool(r["passed"]) for r in cr]
            entry = _group(cr)
            entry.update({"k": len(cr), "pass_at_k": 1.0 if pass_at_k(outs) else 0.0,
                          "pass_hat_k": 1.0 if pass_hat_k(outs) else 0.0, "invalid": cid in invalid,
                          "measures": _measures(cr)})
            cases[cid] = entry
        valid = [r for r in arm_runs if r["case"] not in invalid]
        valid_cases = [c for cid, c in cases.items() if cid not in invalid]
        arm_m = _group(valid)
        arm_m["pass_at_k"] = _mean([c["pass_at_k"] for c in valid_cases])
        arm_m["pass_hat_k"] = _mean([c["pass_hat_k"] for c in valid_cases])
        arm_m["trigger_rate"] = (
            sum(1 for r in valid if r.get("triggered")) / len(valid) if arm in skill_arms and valid else None
        )
        tags = {}
        for tag in sorted({t for cid, ts in case_tags.items() if cid not in invalid for t in ts}):
            tr = [r for r in valid if tag in case_tags.get(r["case"], [])]
            if tr:
                tags[tag] = sum(1 for r in tr if r["passed"]) / len(tr)
        arm_m["by_tag"] = tags
        arm_m["measures"] = _measures(valid)
        arm_m["cases"] = cases
        arms[arm] = arm_m

    comparison = []
    if baseline in arms:
        base = arms[baseline]
        for arm in arms:
            if arm == baseline or arm not in compared:
                continue
            wins, n = 0.0, 0
            for cid, c in arms[arm]["cases"].items():
                b = base["cases"].get(cid)
                if c["invalid"] or b is None:
                    continue
                n += 1
                wins += 1.0 if c["pass_rate"] > b["pass_rate"] else 0.5 if c["pass_rate"] == b["pass_rate"] else 0.0
            if arms[arm]["pass_rate"] is None or base["pass_rate"] is None:
                continue
            comparison.append({
                "arm": arm, "baseline": baseline, "pass_rate": arms[arm]["pass_rate"],
                "baseline_pass_rate": base["pass_rate"], "delta": arms[arm]["pass_rate"] - base["pass_rate"],
                "win_rate": wins / n if n else None,
            })
    return {"arms": arms, "comparison": comparison, "invalid_cases": sorted(invalid)}
