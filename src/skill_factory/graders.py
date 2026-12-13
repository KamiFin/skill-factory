from __future__ import annotations

import hashlib
import importlib.util
import os
import threading
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from . import sandbox

EMDASH = chr(8212)


@dataclass
class GraderResult:
    name: str
    passed: bool
    reason: str
    value: float | None = None
    measure: bool = False


def snapshot(workdir) -> dict:
    root = Path(workdir)
    out = {}
    for d, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = sorted(x for x in dirs if not (Path(d) / x).is_symlink())
        for n in sorted(names):
            p = Path(d) / n
            rel = p.relative_to(root)
            if p.is_symlink() or ".claude" in rel.parts or "__pycache__" in rel.parts:
                continue
            out[rel.as_posix()] = hashlib.sha1(p.read_bytes()).hexdigest()
    return out


def _inside(wd, rel):
    base = Path(wd).resolve()
    p = (base / rel).resolve()
    return p if p == base or base in p.parents else None


ESCAPES = "path escapes the workdir (symlink or ..)"


def _file_exists(g, wd, res, base):
    p = _inside(wd, g["path"])
    if p is None:
        return [GraderResult(f"file_exists:{g['path']}", False, ESCAPES)]
    ok = p.exists()
    return [GraderResult(f"file_exists:{g['path']}", ok, "exists" if ok else "missing")]


def _file_absent(g, wd, res, base):
    p = _inside(wd, g["path"])
    if p is None:
        return [GraderResult(f"file_absent:{g['path']}", False, ESCAPES)]
    ok = not p.exists()
    return [GraderResult(f"file_absent:{g['path']}", ok, "absent" if ok else "still exists")]


def _file_contains(g, wd, res, base):
    name = f"file_contains:{g['path']}"
    p = _inside(wd, g["path"])
    if p is None:
        return [GraderResult(name, False, ESCAPES)]
    if not p.is_file():
        return [GraderResult(name, False, "file missing")]
    text = p.read_text(errors="replace")
    if "text" in g:
        ok, what = g["text"] in text, f"text {g['text']!r}"
    else:
        ok, what = re.search(g["regex"], text, re.M) is not None, f"regex {g['regex']!r}"
    return [GraderResult(name, ok, f"{what} {'found' if ok else 'not found'}")]


def _no_emdash(g, wd, res, base):
    hits, seen, escaped = [], 0, []
    for p in sorted(wd.glob(g["glob"])):
        rel = p.relative_to(wd)
        if ".claude" in rel.parts:
            continue
        real = _inside(wd, rel)
        if real is None:
            escaped.append(rel.as_posix())
        elif real.is_file():
            seen += 1
            if EMDASH in real.read_text(errors="replace"):
                hits.append(rel.as_posix())
    if escaped:
        return [GraderResult(f"no_emdash:{g['glob']}", False, f"{ESCAPES}: {', '.join(escaped)}")]
    reason = f"em-dash in {', '.join(hits)}" if hits else f"clean ({seen} files checked)"
    return [GraderResult(f"no_emdash:{g['glob']}", not hits, reason)]


def _command(g, wd, res, base, isolate=False):
    name = f"command:{g['shell']}"
    scratch = None
    try:
        if isolate:
            if not sandbox.bwrap_available():
                return [GraderResult(name, False, "sandbox unavailable: refusing to run a command grader on the "
                                                  "host for a real agent run")]
            scratch = sandbox.make_scratch_home()
            p = subprocess.run(sandbox.wrap(["bash", "-c", g["shell"]], wd, scratch), cwd=wd, capture_output=True,
                               text=True, timeout=g.get("timeout", 30), env=sandbox.child_env())
        else:
            p = subprocess.run(g["shell"], shell=True, cwd=wd, capture_output=True, text=True,
                               timeout=g.get("timeout", 30))
    except subprocess.TimeoutExpired:
        return [GraderResult(name, False, f"timeout after {g.get('timeout', 30)}s")]
    finally:
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)
    if p.returncode == 0:
        return [GraderResult(name, True, "exit 0")]
    return [GraderResult(name, False, f"exit {p.returncode}: {(p.stderr or p.stdout)[-200:].strip()}")]


def _skill_triggered(g, wd, res, base):
    ok = g["skill"] in res.skills_invoked
    return [GraderResult(f"skill_triggered:{g['skill']}", ok,
                         "Skill tool called" if ok else f"not called (saw {res.skills_invoked or 'none'})")]


_LOAD_LOCK = threading.Lock()


def _load_ref(ref, base):
    mod, fn = ref.split(":")
    root = Path(base).resolve()
    rel = Path(*mod.split("."))
    path = next((c for c in (root / f"{rel}.py", root / rel / "__init__.py") if c.is_file()), None)
    if path is None:
        raise ImportError(f"module {mod!r} not found under {root}")
    name = "_sf_" + hashlib.sha1(str(path).encode()).hexdigest()[:10] + "_" + mod.replace(".", "_")
    stamp = path.stat().st_mtime_ns
    with _LOAD_LOCK:
        m = sys.modules.get(name)
        if m is None or getattr(m, "__sf_stamp__", None) != stamp:
            spec = importlib.util.spec_from_file_location(name, path)
            m = importlib.util.module_from_spec(spec)
            sys.modules[name] = m
            try:
                spec.loader.exec_module(m)
            except BaseException:
                sys.modules.pop(name, None)
                raise
            m.__sf_stamp__ = stamp
    return getattr(m, fn)


def _entry(name, v, key=None):
    if isinstance(v, dict) and "value" in v and "passed" not in v:
        x = v["value"]
        if x is None or (isinstance(x, (int, float)) and not isinstance(x, bool)):
            return GraderResult(key or name, True, "", value=x, measure=True)
        return GraderResult(name, False, f"measure value is {type(x).__name__}, expected a number or None")
    if isinstance(v, dict):
        return GraderResult(name, bool(v.get("passed")), str(v.get("reason", "")))
    if isinstance(v, tuple) and len(v) == 2:
        return GraderResult(name, bool(v[0]), str(v[1]))
    return GraderResult(name, bool(v), "ok" if v else "check failed (no reason supplied by the grader)")


def _python(g, wd, res, base):
    name = f"python:{g['ref']}"
    try:
        out = _load_ref(g["ref"], base)(wd, res)
    except Exception as e:
        return [GraderResult(name, False, f"{type(e).__name__}: {e}")]
    if isinstance(out, dict):
        return [_entry(f"{name}:{k}", v, str(k)) for k, v in out.items()]
    if isinstance(out, tuple) and len(out) == 2:
        return [GraderResult(name, bool(out[0]), str(out[1]))]
    return [GraderResult(name, False, f"grader returned {type(out).__name__}, expected (bool, reason)")]


HANDLERS = {
    "file_exists": _file_exists, "file_absent": _file_absent, "file_contains": _file_contains,
    "no_emdash": _no_emdash, "command": _command, "skill_triggered": _skill_triggered, "python": _python,
}


def run_graders(specs, workdir, result, base_dir, isolate=False) -> list:
    wd, out = Path(workdir), []
    for g in specs:
        if g["type"] == "command":
            out.extend(_command(g, wd, result, base_dir, isolate))
        else:
            out.extend(HANDLERS[g["type"]](g, wd, result, base_dir))
    return out
