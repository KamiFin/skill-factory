from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .sandbox import SECRET_NAME

GRADER_FIELDS = {
    "file_exists": {"required": ["path"], "optional": []},
    "file_absent": {"required": ["path"], "optional": []},
    "file_contains": {"required": ["path"], "optional": ["text", "regex"]},
    "no_emdash": {"required": ["glob"], "optional": []},
    "command": {"required": ["shell"], "optional": ["timeout"]},
    "skill_triggered": {"required": ["skill"], "optional": []},
    "python": {"required": ["ref"], "optional": []},
}
GIT_REF_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./@^~-]*$")
REF_RE = re.compile(r"^[A-Za-z_][\w.]*:[A-Za-z_]\w*$")


class SchemaError(Exception):
    def __init__(self, errors):
        self.errors = list(errors)
        super().__init__("invalid suite:\n" + "\n".join(f"  - {e}" for e in self.errors))


@dataclass
class Target:
    name: str
    install_path: str
    source: str = "vault"


@dataclass
class Arm:
    kind: str
    file: Path | None = None
    repo: str | None = None
    ref: str | None = None
    path: str | None = None
    vars: dict = field(default_factory=dict)
    skill: str | None = None
    install_path: str | None = None


@dataclass
class Fixture:
    kind: str
    dir: Path | None = None
    callable: str | None = None


@dataclass
class Defaults:
    model: str | None = None
    effort: str | None = None
    allowed_tools: list = field(default_factory=list)
    disallowed_tools: list = field(default_factory=list)
    tools: list = field(default_factory=list)
    pass_env: list = field(default_factory=list)
    setting_sources: str = "project,local"
    timeout: int = 300
    extra_args: list = field(default_factory=list)
    permission_mode: str = "acceptEdits"


@dataclass
class Case:
    id: str
    prompt: str
    graders: list
    tags: list = field(default_factory=list)
    vars: dict = field(default_factory=dict)
    rubric: str = ""


@dataclass
class Suite:
    name: str
    base_dir: Path
    skill: Target | None
    arms: dict
    fixture: Fixture
    defaults: Defaults
    cases: list
    environment: str = "bare"
    vault: Path | None = None
    judge: dict = field(default_factory=dict)
    baseline: str | None = None
    prompt: str | None = None


def _path(base, value):
    p = Path(os.path.expandvars(os.path.expanduser(str(value))))
    return p if p.is_absolute() else base / p


def _is_str(v):
    return isinstance(v, str) and v.strip() != ""


def _parse_target(raw, errs):
    if raw is None:
        return None
    if not isinstance(raw, dict):
        errs.append("target must be a mapping with skill and install_path")
        return None
    ok = True
    for k in ("skill", "install_path"):
        if not _is_str(raw.get(k)):
            errs.append(f"target.{k} is required")
            ok = False
    if not ok:
        return None
    return Target(raw["skill"], raw["install_path"], raw.get("source", "vault"))


ARM_KEYS = ("file", "dir", "git", "ref", "path", "skill", "install_path", "vars")
ARM_SHAPE = "must be null, or a mapping with {git, ref, path}, {file} or {dir}, and optionally vars"


def _arm_source(spec, where, base, errs):
    if len([k for k in ("git", "file", "dir") if k in spec]) > 1:
        errs.append(f"{where}: use one of git, file or dir, not several")
    elif "file" in spec:
        return Arm("file", file=_path(base, spec["file"]))
    elif "dir" in spec:
        if not _is_str(spec["dir"]):
            errs.append(f"{where}: dir must be the path of a skill folder, as text")
        else:
            return Arm("dir", file=_path(base, spec["dir"]))
    elif "git" in spec:
        missing = [k for k in ("ref", "path") if not _is_str(spec.get(k))]
        if missing:
            errs.append(f"{where}: git arm needs {', '.join(missing)}")
        elif not GIT_REF_RE.match(spec["ref"]) or spec["path"].startswith("-"):
            errs.append(f"{where}: git ref or path looks like an option, refusing")
        else:
            return Arm("git", repo=str(_path(base, spec["git"])), ref=spec["ref"], path=spec["path"])
    elif "ref" in spec or "path" in spec:
        errs.append(f"{where}: {ARM_SHAPE}")
    else:
        return Arm("none")
    return None


def _parse_arms(raw, base, errs, has_target):
    arms = {}
    if not isinstance(raw, dict) or not raw:
        errs.append("arms must be a non-empty mapping of name to null or a source")
        return arms
    for name, spec in raw.items():
        where = f"arms.{name}"
        if spec is None:
            arms[name] = None
            continue
        if not isinstance(spec, dict):
            errs.append(f"{where}: {ARM_SHAPE}")
            continue
        n = len(errs)
        unknown = sorted(set(spec) - set(ARM_KEYS))
        if unknown:
            errs.append(f"{where}: unknown keys {unknown} (known: {', '.join(sorted(ARM_KEYS))})")
        if not isinstance(spec.get("vars", {}), dict):
            errs.append(f"{where}: vars must be a mapping")
        arm = _arm_source(spec, where, base, errs)
        own = [k for k in ("skill", "install_path") if k in spec]
        if arm is not None and own:
            if arm.kind == "none":
                errs.append(f"{where}: skill and install_path need a skill source (file, dir or git)")
            elif len(own) != 2 or not all(_is_str(spec[k]) for k in own):
                errs.append(f"{where}: skill and install_path must be given together, as text")
        elif arm is not None and arm.kind != "none" and not has_target:
            errs.append(f"{where}: a skill arm needs target, or its own skill and install_path")
        if len(errs) == n:
            arm.vars, arm.skill, arm.install_path = dict(spec.get("vars", {})), spec.get("skill"), spec.get("install_path")
            arms[name] = arm
    return arms


def _parse_fixture(raw, base, errs):
    if not isinstance(raw, dict) or len([k for k in ("dir", "callable") if k in raw]) != 1:
        errs.append("fixture must have exactly one of dir or callable")
        return None
    if "dir" in raw:
        d = _path(base, raw["dir"])
        if not d.is_dir():
            errs.append(f"fixture.dir {d} does not exist")
            return None
        return Fixture("dir", dir=d)
    if not isinstance(raw["callable"], str) or not REF_RE.match(raw["callable"]):
        errs.append("fixture.callable must look like module:function")
        return None
    return Fixture("callable", callable=raw["callable"])


def _parse_defaults(raw, errs):
    d = Defaults()
    if raw is None:
        return d
    if not isinstance(raw, dict):
        errs.append("defaults must be a mapping")
        return d
    for k in ("model", "effort", "setting_sources", "permission_mode"):
        if k in raw:
            if _is_str(raw[k]):
                setattr(d, k, raw[k])
            else:
                errs.append(f"defaults.{k} must be a string")
    if "timeout" in raw:
        if isinstance(raw["timeout"], int) and not isinstance(raw["timeout"], bool) and raw["timeout"] > 0:
            d.timeout = raw["timeout"]
        else:
            errs.append("defaults.timeout must be a positive integer")
    if isinstance(raw.get("pass_env"), list):
        bad = [n for n in raw["pass_env"] if isinstance(n, str) and SECRET_NAME.search(n)]
        if bad:
            errs.append(f"defaults.pass_env must not name secrets: {bad}")
            raw = {k: v for k, v in raw.items() if k != "pass_env"}
    if isinstance(raw.get("extra_args"), list) and "--tools" in raw["extra_args"]:
        errs.append("defaults.extra_args must not carry --tools: use defaults.tools, which the preflight does not inherit")
    for k in ("allowed_tools", "disallowed_tools", "tools", "pass_env", "extra_args"):
        if k in raw:
            if isinstance(raw[k], list) and all(isinstance(x, str) for x in raw[k]):
                setattr(d, k, list(raw[k]))
            else:
                errs.append(f"defaults.{k} must be a list of strings")
    return d


def _check_grader(g, where, errs):
    if not isinstance(g, dict) or "type" not in g:
        errs.append(f"{where}: grader must be a mapping with a type")
        return
    spec = GRADER_FIELDS.get(g["type"])
    if spec is None:
        errs.append(f"{where}: unknown grader type {g['type']!r} (known: {', '.join(sorted(GRADER_FIELDS))})")
        return
    for k in spec["required"]:
        if not _is_str(g.get(k)):
            errs.append(f"{where}: {g['type']} needs {k}")
    if g["type"] == "file_contains":
        if ("text" in g) == ("regex" in g):
            errs.append(f"{where}: file_contains needs exactly one of text or regex")
        elif "regex" in g:
            try:
                re.compile(g["regex"])
            except (re.error, TypeError) as e:
                errs.append(f"{where}: bad regex: {e}")
    if g["type"] == "python" and _is_str(g.get("ref")) and not REF_RE.match(g["ref"]):
        errs.append(f"{where}: python ref must look like module:function")


def _parse_cases(raw, errs):
    cases, seen = [], set()
    if not isinstance(raw, list) or not raw:
        errs.append("cases must be a non-empty list")
        return cases
    for i, c in enumerate(raw):
        where = f"cases[{i}]"
        if not isinstance(c, dict):
            errs.append(f"{where}: must be a mapping")
            continue
        n = len(errs)
        if not _is_str(c.get("id")):
            errs.append(f"{where}: id is required")
        elif c["id"] in seen:
            errs.append(f"{where}: duplicate case id {c['id']!r}")
        else:
            seen.add(c["id"])
        if not _is_str(c.get("prompt")):
            errs.append(f"{where}: prompt is required")
        graders = c.get("graders")
        if not isinstance(graders, list) or not graders:
            errs.append(f"{where}: graders must be a non-empty list")
        else:
            for j, g in enumerate(graders):
                _check_grader(g, f"{where}.graders[{j}]", errs)
        tags = c.get("tags", [])
        if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
            errs.append(f"{where}: tags must be a list of strings")
        if not isinstance(c.get("vars", {}), dict):
            errs.append(f"{where}: vars must be a mapping")
        if not isinstance(c.get("rubric", ""), str):
            errs.append(f"{where}: rubric must be text")
        if len(errs) == n:
            cases.append(Case(c["id"], c["prompt"], graders, list(tags), dict(c.get("vars", {})), c.get("rubric", "")))
    return cases


def _parse_judge(raw, errs):
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        errs.append("judge must be a mapping")
        return {}
    unknown = sorted(set(raw) - {"model", "effort", "rubric"})
    if unknown:
        errs.append(f"judge: unknown keys {unknown} (known: effort, model, rubric)")
    for k in ("model", "effort", "rubric"):
        if k in raw and not _is_str(raw[k]):
            errs.append(f"judge.{k} must be a non-empty string")
    return {k: raw[k] for k in ("model", "effort", "rubric") if _is_str(raw.get(k))}


def _parse_environment(data, base, errs):
    env = data.get("environment", "bare")
    if env not in ("bare", "realistic"):
        errs.append("environment must be 'bare' or 'realistic'")
        return "bare", None
    vault = data.get("vault")
    if env == "bare":
        if vault is not None:
            errs.append("vault is only valid with environment: realistic")
        return env, None
    if not _is_str(vault):
        errs.append("environment: realistic requires vault (the path of the vault git repo)")
        return env, None
    p = _path(base, vault)
    if not p.is_dir():
        errs.append(f"vault {p} is not a directory")
        return env, None
    return env, p


def parse_suite(data, base_dir) -> Suite:
    base = Path(base_dir)
    errs = []
    if not isinstance(data, dict):
        raise SchemaError(["suite file must be a mapping at the top level"])
    name = data.get("suite")
    if not _is_str(name):
        errs.append("suite (the suite name) is required")
    target = _parse_target(data.get("target"), errs)
    arms = _parse_arms(data.get("arms"), base, errs, data.get("target") is not None)
    fixture = _parse_fixture(data.get("fixture"), base, errs)
    defaults = _parse_defaults(data.get("defaults"), errs)
    cases = _parse_cases(data.get("cases"), errs)
    environment, vault = _parse_environment(data, base, errs)
    judge = _parse_judge(data.get("judge"), errs)
    baseline = data.get("baseline")
    if baseline is not None and (not _is_str(baseline) or baseline not in arms):
        errs.append(f"baseline {baseline!r} is not one of the arms")
    prompt = data.get("prompt")
    if prompt is not None and (not isinstance(prompt, str) or not REF_RE.match(prompt)):
        errs.append("prompt must look like module:function")
    if errs:
        raise SchemaError(errs)
    return Suite(name, base, target, arms, fixture, defaults, cases, environment, vault, judge, baseline, prompt)


def load_suite(path) -> Suite:
    p = Path(path)
    try:
        data = yaml.safe_load(p.read_text())
    except (OSError, yaml.YAMLError) as e:
        raise SchemaError([f"cannot read {p}: {e}"])
    return parse_suite(data, p.parent)
