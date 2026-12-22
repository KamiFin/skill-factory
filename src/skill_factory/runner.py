from __future__ import annotations

import concurrent.futures as cf
import datetime
import hashlib
import inspect
import random
import shutil
import subprocess
import threading
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from . import realenv, sandbox
from .adapters import RunResult, RunSettings
from .fsutil import private_dir
from .graders import _load_ref, run_graders, snapshot
from .metrics import compute_metrics
from .preflight import PreflightError, run_preflight

SCHEMA_VERSION = 5
SUMMARY_LEN = 200


class RunnerError(Exception):
    pass


@dataclass(frozen=True)
class ArmInfo:
    name: str
    vars: dict
    skill: str | None = None


def has_skill(arm):
    return arm is not None and arm.kind != "none"


def skill_target(suite, arm):
    if not has_skill(arm):
        return None
    if arm.skill:
        return arm.skill, arm.install_path
    return suite.skill.name, suite.skill.install_path


def arm_info(suite, name):
    arm = suite.arms[name]
    target = skill_target(suite, arm)
    return ArmInfo(name, dict(arm.vars) if arm is not None else {}, target[0] if target else None)


def _all_targets(suite):
    found = {skill_target(suite, a) for a in suite.arms.values()}
    if suite.skill is not None:
        found.add((suite.skill.name, suite.skill.install_path))
    return sorted(t for t in found if t)


def install_arm(arm, workdir, install_path):
    if not has_skill(arm):
        return
    dest = Path(workdir) / install_path
    dest.parent.mkdir(parents=True, exist_ok=True)
    if arm.kind == "dir":
        src = Path(arm.file)
        if not src.is_dir():
            raise RunnerError(f"arm folder {src} not found")
        if dest.name != "SKILL.md" or len(Path(install_path).parts) < 2 or not (src / "SKILL.md").is_file():
            raise RunnerError(f"a dir arm needs SKILL.md in {src} and an install_path like <folder>/SKILL.md")
        links = sorted(p.relative_to(src).as_posix() for p in src.rglob("*") if p.is_symlink())
        if links:
            raise RunnerError(f"arm folder {src} holds links, refusing to install it: {', '.join(links[:5])}")
        try:
            shutil.copytree(src, dest.parent, symlinks=True, dirs_exist_ok=True)
        except (shutil.Error, OSError) as e:
            raise RunnerError(f"copying arm folder {src} failed: {e}") from e
        return
    if arm.kind == "file":
        if not Path(arm.file).is_file():
            raise RunnerError(f"arm file {arm.file} not found")
        dest.write_text(Path(arm.file).read_text())
        return
    p = subprocess.run(["git", "-C", arm.repo, "show", f"{arm.ref}:{arm.path}"], capture_output=True, text=True)
    if p.returncode != 0:
        raise RunnerError(f"git show {arm.ref}:{arm.path} in {arm.repo} failed: {p.stderr.strip()}")
    dest.write_text(p.stdout)


def arm_sha(arm):
    if not has_skill(arm):
        return None
    if arm.kind == "file":
        try:
            return hashlib.sha1(Path(arm.file).read_bytes()).hexdigest()
        except OSError:
            return None
    if arm.kind == "dir":
        root = Path(arm.file)
        if not root.is_dir():
            return None
        h = hashlib.sha1()
        try:
            for p in sorted(root.rglob("*")):
                if p.is_file() and not p.is_symlink():
                    h.update(p.relative_to(root).as_posix().encode() + b"\0" + p.read_bytes() + b"\0")
        except OSError:
            return None
        return h.hexdigest()
    p = subprocess.run(["git", "-C", arm.repo, "rev-parse", f"{arm.ref}^{{commit}}"], capture_output=True, text=True)
    return p.stdout.strip() or None


def build_fixture(suite, workdir, case, visible=None, arm=None):
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    if suite.fixture.kind == "dir":
        shutil.copytree(suite.fixture.dir, workdir, dirs_exist_ok=True)
    else:
        fn = _load_ref(suite.fixture.callable, suite.base_dir)
        params = inspect.signature(fn).parameters
        given = {"visible": visible, "arm": arm}
        fn(workdir, case, **{k: v for k, v in given.items() if v is not None and k in params})


def prepare_workdir(suite, workdir, case, arm=None):
    if suite.environment == "realistic":
        realenv.copy_vault(suite.vault, workdir)
        build_fixture(suite, workdir, case, visible=str(suite.vault), arm=arm)
    else:
        build_fixture(suite, workdir, case, arm=arm)


def clear_tracked_skill(workdir, skill, install_path):
    wd = Path(workdir)
    for rel in (Path(install_path).parent, Path(".agents") / "skills" / skill):
        p = wd / rel
        if p.is_symlink() or p.is_file():
            p.unlink()
        elif p.is_dir():
            shutil.rmtree(p)


def _gdict(results):
    return [{"name": g.name, "passed": g.passed, "reason": g.reason} for g in results if not g.measure]


def _measures(results):
    return {g.name: g.value for g in results if g.measure}


def _clear_targets(suite, workdir):
    for name, path in _all_targets(suite):
        clear_tracked_skill(workdir, name, path)


def _triggered(skill, invoked):
    return any(s == skill or s.endswith(":" + skill) for s in invoked)


def _settings(suite, overrides, transcript, env=None):
    d = suite.defaults
    o = overrides or {}
    sources, denied, at, plan = d.setting_sources, list(d.disallowed_tools), None, None
    if env:
        parts = sources.split(",")
        sources = ",".join(["user"] + [x for x in parts if x != "user"])
        denied = [x for x in denied if "//mnt/" not in x]
        at, plan = str(suite.vault), env["plan"]
    return RunSettings(
        model=o.get("model") or d.model, effort=o.get("effort") or d.effort,
        allowed_tools=list(d.allowed_tools), disallowed_tools=denied, tools=list(d.tools),
        setting_sources=sources,
        timeout=o.get("timeout") or d.timeout, extra_args=list(d.extra_args) + list(o.get("extra_args") or []),
        permission_mode=d.permission_mode, transcript_path=transcript, pass_env=list(d.pass_env),
        workdir_at=at, user_plan=plan,
    )


def _environment(suite):
    if suite.environment != "realistic":
        return None, {"mode": "bare"}
    try:
        files = realenv.vault_files(suite.vault)
    except (subprocess.CalledProcessError, OSError) as e:
        raise RunnerError(f"vault {suite.vault} is not a readable git repository: {e}")
    plan = realenv.plan_user_claude(sandbox.real_home(), suite.vault)
    return ({"plan": plan},
            {"mode": "realistic", "vault": str(suite.vault), "vault_files": len(files),
             "user_claude": realenv.report(plan)})


def _iso(epoch):
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).isoformat(timespec="milliseconds")


def _summary(inp):
    s = str(inp)
    return s if len(s) <= SUMMARY_LEN else s[:SUMMARY_LEN] + "..."


def _norm_calls(res):
    return [{"index": i, "id": c.get("id"), "name": c.get("name"), "ok": c.get("ok"), "t": c.get("t"),
             "turn": c.get("turn"), "input_summary": _summary(c.get("input", ""))}
            for i, c in enumerate(res.tool_calls)]


def _norm_skills(res):
    skills = [dict(s) for s in res.skills]
    if not skills:
        skills = [{"skill": n} for n in res.skills_invoked]
    return [{"index": i, "skill": s["skill"], "t": s.get("t"), "tool_call": s.get("tool_call")}
            for i, s in enumerate(skills)]


def _norm_turns(res):
    keys = ("index", "message_id", "t", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
            "cost_usd_est", "tool_calls")
    return [{k: t.get(k) for k in keys} for t in res.turns]


def _norm_denials(res, lo, hi):
    out = []
    for d in getattr(res, "denials", None) or []:
        out.append({"epoch": min(max(float(d.get("epoch") or lo), lo), hi), "reason": str(d.get("reason", "")),
                    "method": d.get("method", ""), "path": d.get("path", ""), "target": d.get("target", "")})
    return out


class _Events:
    def __init__(self, job_start):
        self.job_start, self._raw, self._last = job_start, [], job_start

    def add(self, type_, epoch=None, known=True, **data):
        if known:
            epoch = time.time() if epoch is None else epoch
            self._last = epoch
        self._raw.append((self._last, len(self._raw), type_, epoch if known else None, known, data))

    @property
    def items(self):
        out = []
        for i, (_, _, type_, epoch, known, data) in enumerate(sorted(self._raw, key=lambda r: (r[0], r[1]))):
            out.append({"seq": i, "type": type_, "t": round(epoch - self.job_start, 3) if known else None,
                        "ts": _iso(epoch) if known else None, "t_known": known, **data})
        return out


def _run_events(ev, calls, skills, run_start):
    def at(t):
        return (run_start + t, True) if t is not None else (None, False)

    linked = {s["tool_call"]: s for s in skills if s["tool_call"] is not None}
    for s in skills:
        if s["tool_call"] is None:
            e, k = at(s["t"])
            ev.add("skill_invoked", e, k, skill=s["skill"], order=s["index"], tool_call=None)
    for c in calls:
        e, k = at(c["t"])
        ev.add("tool_call", e, k, index=c["index"], name=c["name"], ok=c["ok"], turn=c["turn"])
        if c["index"] in linked:
            s = linked[c["index"]]
            e, k = at(s["t"])
            ev.add("skill_invoked", e, k, skill=s["skill"], order=s["index"], tool_call=c["index"])


class _ReportedGate:
    def __init__(self, max_usd, spent):
        self.max_usd, self.spent = max_usd, spent
        self.cond = threading.Condition()
        self.n, self.max_cost, self.have_data = 0, 0.0, False

    def admit(self):
        with self.cond:
            while True:
                if self.max_usd is None:
                    self.n += 1
                    return True, None
                if self.spent >= self.max_usd:
                    return False, None
                if not self.have_data and self.n > 0:
                    self.cond.wait()
                    continue
                if self.spent + (self.n + 1) * self.max_cost <= self.max_usd:
                    self.n += 1
                    return True, None
                if self.n == 0:
                    return False, None
                self.cond.wait()

    def release(self, budget, cost, host):
        with self.cond:
            self.n -= 1
            if cost is not None:
                self.spent += cost
                self.have_data = True
                self.max_cost = max(self.max_cost, cost)
            self.cond.notify_all()


FLOOR_SLACK = 1 - 1e-9


class _Allocator:
    def __init__(self, max_usd, spent, workers, max_run_usd):
        self.max_usd, self.spent, self.workers, self.max_run_usd = max_usd, spent, max(1, workers), max_run_usd
        self.first_share = max_run_usd if max_run_usd is not None else (max_usd - spent) / self.workers
        self.cond = threading.Condition()
        self.grants = []
        self.released, self.charged = 0, 0.0

    def admit(self):
        with self.cond:
            while True:
                floor = min(self.first_share, self.charged / self.released) if self.released else 0.0
                share = self.max_run_usd
                if share is None:
                    share = max((self.max_usd - self.spent) / self.workers, floor)
                grant = min(share, self.max_usd - self.spent - sum(self.grants))
                if grant > 0 and grant >= floor * FLOOR_SLACK:
                    self.grants.append(grant)
                    return True, grant
                if not self.grants:
                    return False, None
                self.cond.wait()

    def release(self, budget, cost, host):
        with self.cond:
            self.grants.remove(budget)
            charge = budget if host is None else host
            self.spent += charge
            self.released += 1
            self.charged += charge
            self.cond.notify_all()


def run_suite(suite, adapter, home, arms=None, cases=None, runs=1, workers=1, max_usd=None, seed=None,
              keep=False, overrides=None, run_id=None, progress=None, preflight=None, checkpoint=None,
              max_run_usd=None) -> dict:
    home = Path(home)
    run_id = run_id or datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    arm_names = list(arms) if arms else list(suite.arms)
    unknown = [a for a in arm_names if a not in suite.arms]
    if unknown:
        raise RunnerError(f"unknown arms {unknown}; suite has {list(suite.arms)}")
    case_map = {c.id: c for c in suite.cases}
    case_ids = list(cases) if cases else list(case_map)
    unknown = [c for c in case_ids if c not in case_map]
    if unknown:
        raise RunnerError(f"unknown cases {unknown}; suite has {list(case_map)}")
    if adapter.sandboxed and not _settings(suite, overrides, None).model:
        raise RunnerError("a sandboxed run needs a model, because the proxy only forwards requests for the run's "
                          "own model: set defaults.model in the suite or pass --model")
    if adapter.sandboxed and max_usd is None:
        raise ValueError("a sandboxed run needs a dollar cap: pass max_usd, which the host proxy enforces")
    out_dir = home / "results" / run_id
    work_root = home / "work" / run_id
    private_dir(out_dir / "transcripts")
    private_dir(work_root)
    started = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    agent_info = adapter.describe()
    shas = {a: arm_sha(suite.arms[a]) for a in arm_names}
    infos = {a: arm_info(suite, a) for a in arm_names}
    prompt_fn = _load_ref(suite.prompt, suite.base_dir) if suite.prompt else None

    env_live, env_report = _environment(suite)
    metered = bool(adapter.sandboxed)
    spent = 0.0
    pre = None
    if preflight if preflight is not None else adapter.real:
        pre_settings = replace(_settings(suite, overrides, None), budget_usd=max_usd if metered else None)
        pre = run_preflight(adapter, pre_settings, work_root, out_dir / "transcripts" / "_preflight.jsonl",
                            realistic={"vault": suite.vault, "plan": env_live["plan"]} if env_live else None)
        if not metered:
            spent += pre["cost_usd"] or 0.0
        else:
            spent += max_usd if pre["cost_usd_host"] is None else pre["cost_usd_host"]
        if pre["status"] != "ok":
            raise PreflightError(f"preflight {pre['status']}: {'; '.join(pre['problems']) or pre['error']} "
                                 f"(transcript {pre['transcript']})")

    negative = {}
    for cid in case_ids:
        case = case_map[cid]
        wd = work_root / f"_control-{cid}"
        try:
            prepare_workdir(suite, wd, case, infos[arm_names[0]])
            if env_live:
                _clear_targets(suite, wd)
            res = RunResult(before=snapshot(wd))
            res.case, res.arm = case, infos[arm_names[0]]
            gr = _gdict(run_graders(case.graders, wd, res, suite.base_dir, isolate=bool(adapter.real)))
            negative[cid] = {"invalid": bool(gr) and all(g["passed"] for g in gr), "graders": gr}
        finally:
            shutil.rmtree(wd, ignore_errors=True)

    jobs = [(a, cid, r) for a in arm_names for cid in case_ids for r in range(runs)]
    random.Random(seed).shuffle(jobs)
    gate = _Allocator(max_usd, spent, workers, max_run_usd) if metered else _ReportedGate(max_usd, spent)

    def one(job):
        arm, cid, rep = job
        case = case_map[cid]
        rec = {"arm": arm, "case": cid, "rep": rep, "status": "ok", "passed": False, "error": None,
               "prompt": case.prompt, "skill_sha": shas[arm], "agent": None, "phases": None,
               "started_at": None, "graders": [], "cost_usd": None, "cost_usd_host": None, "budget_usd": None,
               "duration_s": None,
               "skills_invoked": [], "skills": [], "tool_calls": [], "turns": [], "tokens": None,
               "triggered": False, "transcript": None, "exit_code": None, "denials": [], "denied_total": 0,
               "proxy_requests": None, "measures": {}, "events": []}
        admitted, budget = gate.admit()
        if not admitted:
            rec["status"] = "skipped"
            return rec
        rec["budget_usd"] = budget
        run_cost, host_cost = None, 0.0
        wd = work_root / f"{arm}-{cid}-{rep}"
        transcript = out_dir / "transcripts" / f"{arm}-{cid}-{rep}.jsonl"
        job_start = time.time()
        ev = _Events(job_start)
        ph = {}
        rec["started_at"] = _iso(job_start)
        try:
            t = time.time()
            info = infos[arm]
            prepare_workdir(suite, wd, case, info)
            ph["fixture_build_s"] = round(time.time() - t, 3)
            ev.add("fixture_built", kind=suite.fixture.kind)
            t = time.time()
            if env_live:
                _clear_targets(suite, wd)
            target = skill_target(suite, suite.arms[arm])
            install_arm(suite.arms[arm], wd, target[1] if target else None)
            ph["skill_install_s"] = round(time.time() - t, 3)
            ev.add("skill_installed", skill=info.skill, arm=arm, sha=shas[arm], installed=target is not None)
            prompt = prompt_fn(case, info) if prompt_fn else case.prompt
            if not isinstance(prompt, str) or not prompt.strip():
                raise RunnerError(f"prompt function {suite.prompt} returned no text for {arm}/{cid}")
            rec["prompt"] = prompt
            before = snapshot(wd)
            settings = replace(_settings(suite, overrides, transcript, env_live), budget_usd=budget)
            rec["agent"] = {**agent_info, "model": settings.model, "effort": settings.effort,
                            "setting_sources": settings.setting_sources, "extra_args": settings.extra_args}
            run_start = time.time()
            ev.add("run_started", run_start, adapter=agent_info["adapter"], model=settings.model)
            host_cost = None
            res = adapter.run(prompt, wd, settings)
            host_cost = res.cost_usd_host
            run_end = time.time()
            ph["run_s"] = round(run_end - run_start, 3)
            res.before, res.case, res.arm = before, case, info
            run_cost = res.cost_usd
            calls, skills = _norm_calls(res), _norm_skills(res)
            _run_events(ev, calls, skills, run_start)
            denials = _norm_denials(res, run_start, run_end)
            for d in denials:
                ev.add("policy_denied", d["epoch"], **{k: d[k] for k in ("reason", "method", "path", "target")})
            rec.update(denials=[{k: v for k, v in d.items() if k != "epoch"} | {"t": round(d["epoch"] - job_start, 3)}
                                for d in denials],
                       denied_total=max(int(getattr(res, "denied_total", 0) or 0), len(denials)),
                       proxy_requests=getattr(res, "proxy_requests", None))
            ev.add("run_finished", run_end, exit_code=res.exit_code, error=res.error, cost_usd=res.cost_usd)
            rec.update(cost_usd=res.cost_usd, cost_usd_host=res.cost_usd_host, duration_s=res.duration_s, skills_invoked=list(res.skills_invoked),
                       skills=skills, tool_calls=calls, turns=_norm_turns(res), tokens=dict(res.usage) or None,
                       triggered=bool(info.skill) and _triggered(info.skill, [s["skill"] for s in skills]),
                       transcript=res.transcript_path, exit_code=res.exit_code)
            t = time.time()
            graded = run_graders(case.graders, wd, res, suite.base_dir, isolate=bool(adapter.real))
            rec["graders"], rec["measures"] = _gdict(graded), _measures(graded)
            ph["grade_s"] = round(time.time() - t, 3)
            if res.error:
                rec["status"], rec["error"] = "error", res.error
            rec["passed"] = rec["status"] == "ok" and all(g["passed"] for g in rec["graders"])
            ev.add("graded", passed=rec["passed"], graders=len(rec["graders"]),
                   failed=sum(1 for g in rec["graders"] if not g["passed"]))
        except Exception as e:
            rec["status"], rec["error"] = "error", f"{type(e).__name__}: {e}"
            ev.add("run_failed", error=rec["error"])
        finally:
            gate.release(budget, run_cost, host_cost)
            ph["total_s"] = round(time.time() - job_start, 3)
            rec["phases"], rec["events"] = ph, ev.items
            if not keep:
                shutil.rmtree(wd, ignore_errors=True)
        return rec

    order = {(a, c): (i, j) for i, a in enumerate(arm_names) for j, c in enumerate(case_ids)}
    skill_arms = {a for a in arm_names if has_skill(suite.arms[a])}
    baseline = suite.baseline or next((a for a in arm_names if not has_skill(suite.arms[a])), None)
    compared = set(arm_names) - {baseline} if suite.baseline else skill_arms
    invalid = {c for c, v in negative.items() if v["invalid"]}
    arm_sources = {}
    for a in arm_names:
        spec = suite.arms[a]
        arm_sources[a] = None if not has_skill(spec) else {
            "kind": spec.kind, "sha": shas[a], "ref": spec.ref, "path": spec.path or str(spec.file)}

    def build(recs, in_progress):
        recs = sorted(recs, key=lambda r: (order[(r["arm"], r["case"])], r["rep"]))
        metrics = compute_metrics(recs, {cid: case_map[cid].tags for cid in case_ids}, skill_arms, baseline,
                                  invalid=invalid, compared=compared)
        return {
            "schema_version": SCHEMA_VERSION, "run_id": run_id, "suite": suite.name,
            "skill": suite.skill.name if suite.skill else None,
            "started_at": started,
            "finished_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "partial": in_progress or any(r["status"] == "skipped" for r in recs), "max_usd": max_usd,
            "max_run_usd": max_run_usd, "spent_usd": round(gate.spent, 6), "runs_per_case": runs,
            "arms": arm_names, "cases": case_ids,
            "agent": agent_info, "arm_sources": arm_sources, "arm_vars": {a: infos[a].vars for a in arm_names},
            "baseline": baseline, "preflight": pre,
            "settings": asdict(_settings(suite, overrides, None, env_live)) | {"transcript_path": None, "user_plan": None},
            "environment": env_report,
            "negative_control": negative, "runs": recs, "metrics": metrics, "out_dir": str(out_dir),
        }

    records = []
    with cf.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        for fut in cf.as_completed([ex.submit(one, j) for j in jobs]):
            rec = fut.result()
            records.append(rec)
            if progress:
                progress(rec)
            if checkpoint:
                checkpoint(build(records, True))
    return build(records, False)
