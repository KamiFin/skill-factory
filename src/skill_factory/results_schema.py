from __future__ import annotations

TOP_KEYS = ["schema_version", "run_id", "suite", "skill", "started_at", "finished_at", "partial", "max_usd",
            "max_run_usd", "spent_usd", "runs_per_case", "arms", "cases", "agent", "arm_sources", "preflight",
            "settings", "negative_control", "runs", "metrics", "out_dir", "environment"]
RUN_KEYS = ["arm", "case", "rep", "status", "passed", "error", "prompt", "skill_sha", "agent", "phases",
            "started_at", "graders", "cost_usd", "cost_usd_host", "budget_usd", "duration_s", "skills_invoked",
            "skills", "tool_calls", "turns", "tokens", "triggered", "transcript", "exit_code", "denials",
            "denied_total", "events"]
PHASE_KEYS = ["fixture_build_s", "skill_install_s", "run_s", "grade_s", "total_s"]
AGENT_KEYS = ["adapter", "agent", "agent_version", "sandbox", "model", "effort"]
EVENT_TYPES = ["fixture_built", "skill_installed", "run_started", "skill_invoked", "tool_call", "run_finished",
               "graded", "run_failed", "policy_denied"]
EVENT_ORDER = ["fixture_built", "skill_installed", "run_started", "run_finished", "graded"]


def validate_results(results: dict) -> list:
    problems = [f"missing top-level key {k}" for k in TOP_KEYS if k not in results]
    for r in results.get("runs", []):
        where = f"run {r.get('arm')}/{r.get('case')}/{r.get('rep')}"
        missing = [k for k in RUN_KEYS if k not in r]
        if missing:
            problems.append(f"{where}: missing {missing}")
            continue
        if r["status"] == "skipped":
            continue
        if r["status"] == "ok":
            problems += [f"{where}: phases missing {k}" for k in PHASE_KEYS if k not in r["phases"]]
            problems += [f"{where}: agent missing {k}" for k in AGENT_KEYS if r["agent"] is None or k not in r["agent"]]
        ev = r["events"]
        seqs = [e["seq"] for e in ev]
        if seqs != list(range(len(seqs))):
            problems.append(f"{where}: event seq is not 0..n")
        types = [e["type"] for e in ev]
        bad = [t for t in types if t not in EVENT_TYPES]
        if bad:
            problems.append(f"{where}: unknown event types {bad}")
        if not types or types[-1] not in ("graded", "run_failed"):
            problems.append(f"{where}: events must end with graded or run_failed: {types}")
        idx = [types.index(t) for t in EVENT_ORDER if t in types]
        if idx != sorted(idx):
            problems.append(f"{where}: lifecycle events out of order: {types}")
        if types and types[-1] == "graded" and any(t not in types for t in EVENT_ORDER):
            problems.append(f"{where}: lifecycle events missing: {types}")
        times = [e["t"] for e in ev if e.get("t_known")]
        if times != sorted(times):
            problems.append(f"{where}: known event times are not sorted")
        if any(e.get("t_known") is False and (e["t"] is not None or e["ts"] is not None) for e in ev):
            problems.append(f"{where}: an event with unknown time carries a time")
        if "total_s" not in (r["phases"] or {}):
            problems.append(f"{where}: phases missing total_s")
    return problems
