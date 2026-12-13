from __future__ import annotations

import contextlib
import datetime
import fcntl
import hashlib
import os
import re
import unicodedata
from pathlib import Path

import yaml

from .schema import SchemaError, load_suite

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")
SHORT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
TAG_RE = re.compile(r"^[A-Za-z0-9_-]+$")
SOURCES = ("vault", "user", "plugin")
BASE_KEYS = ("fixture", "defaults", "environment", "vault", "judge")
PLAIN_CONTROLS = "\n\t\r"
DEFAULTS = {
    "model": "claude-haiku-5-5",
    "effort": "high",
    "timeout": 300,
    "setting_sources": "project,local",
    "allowed_tools": ["Read", "Write", "Edit", "Glob", "Grep"],
}


class DraftError(Exception):
    pass


def _text(value, what, required=True):
    if not isinstance(value, str) or (required and not value.strip()):
        raise DraftError(f"{what} is required")
    if any(unicodedata.category(c) == "Cc" and c not in PLAIN_CONTROLS for c in value):
        raise DraftError(f"{what} holds a control character; remove it")
    return value.strip()


def _read_base(base):
    try:
        load_suite(base)
        raw = yaml.safe_load(Path(base).read_text())
    except SchemaError as e:
        raise DraftError(f"base suite {base} is not usable: {e}")
    return raw


def _read_existing(path, name, short):
    if not path.exists():
        return None
    try:
        data = yaml.safe_load(path.read_text())
    except (OSError, yaml.YAMLError) as e:
        raise DraftError(f"cannot read {path}: {e}")
    if (not isinstance(data, dict) or data.get("suite") != name
            or not isinstance(data.get("cases"), list) or not isinstance(data.get("arms"), dict)):
        raise DraftError(f"{path} exists and is not the draft suite {name}; move it or choose another place")
    target = data.get("target")
    if not isinstance(target, dict) or target.get("skill") != short:
        raise DraftError(f"{path} is the draft suite of another skill ({target.get('skill') if isinstance(target, dict) else None!r}); "
                         "two skill names map to the same file, move it or choose another place")
    return data


def _next_id(cases, today):
    prefix = f"pc-{today:%Y%m%d}-"
    taken = {c.get("id") for c in cases if isinstance(c, dict)}
    n = 1
    while f"{prefix}{n}" in taken:
        n += 1
    return f"{prefix}{n}"


@contextlib.contextmanager
def _locked(folder):
    fd = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def draft_case(skill_file, skill, prompt, expected, got="", base=None, out=None, tag="natural", source=None,
               today=None) -> dict:
    if not isinstance(skill, str) or not NAME_RE.match(skill):
        raise DraftError(f"skill name {skill!r} must be letters, digits and _ . : - only")
    short = skill.rsplit(":", 1)[-1]
    if not SHORT_RE.match(short):
        raise DraftError(f"skill name {skill!r} has no usable name after the last colon")
    prompt = _text(prompt, "prompt")
    expected = _text(expected, "expected")
    got = _text(got, "got", required=False)
    if not isinstance(tag, str) or not TAG_RE.match(tag):
        raise DraftError(f"tag {tag!r} must be one word")
    if source is not None and source not in SOURCES:
        raise DraftError(f"source must be one of {', '.join(SOURCES)}")
    if (base is None) == (out is None):
        raise DraftError("give either a base suite or an output folder, not both and not neither")
    skill_file = Path(skill_file)
    try:
        body = skill_file.read_bytes()
    except OSError as e:
        raise DraftError(f"cannot read skill file {skill_file}: {e}")
    today = today or datetime.date.today()
    sha = hashlib.sha1(body).hexdigest()
    slug = re.sub(r"[^A-Za-z0-9_.-]", "-", skill)
    name = f"draft-{slug}"
    arm = f"v-{sha[:5]}"

    if base is not None:
        raw_base = _read_base(base)
        folder = Path(base).resolve().parent
        path = folder / f"{name}.yaml"
        snap = folder / f"{name}-{sha[:5]}.md"
    else:
        raw_base = None
        folder = Path(out) / slug
        path = folder / "suite.yaml"
        snap = folder / f"skill-{sha[:5]}.md"

    folder.mkdir(parents=True, exist_ok=True)
    with _locked(folder):
        data = _read_existing(path, name, short)
        changed = False
        if data is None:
            changed = True
            data = {"suite": name,
                    "target": {"skill": short, "install_path": f".claude/skills/{short}/SKILL.md", "source": "user"},
                    "arms": {"none": None}}
            if raw_base is None:
                data["fixture"] = {"dir": "fixture"}
                data["defaults"] = dict(DEFAULTS)
            else:
                if isinstance(raw_base.get("target"), dict) and raw_base["target"].get("source"):
                    data["target"]["source"] = raw_base["target"]["source"]
                for k in BASE_KEYS:
                    if k in raw_base:
                        data[k] = raw_base[k]
            if source:
                data["target"]["source"] = source
            data["cases"] = []

        if snap.exists() and snap.read_bytes() != body:
            raise DraftError(f"{snap} exists with other content; remove it and try again")
        new_arm = arm not in data["arms"]
        if new_arm:
            data["arms"][arm] = {"file": snap.name}
            changed = True

        case_id = next((c.get("id") for c in data["cases"] if isinstance(c, dict) and c.get("prompt") == prompt), None)
        added = case_id is None
        if added:
            case_id = _next_id(data["cases"], today)
            data["cases"].append({
                "id": case_id,
                "tags": ["draft", tag],
                "vars": {"papercut": {"date": today.isoformat(), "skill": skill, "skill_sha": sha, "got": got}},
                "rubric": expected,
                "prompt": prompt,
                "graders": [{"type": "skill_triggered", "skill": short}],
            })
            changed = True

        if changed:
            made = []
            if raw_base is None:
                (folder / "fixture").mkdir(exist_ok=True)
            if not snap.exists():
                snap.write_bytes(body)
                made.append(snap)
            tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
            made.append(tmp)
            try:
                tmp.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100))
                load_suite(tmp)
                os.replace(tmp, path)
            except SchemaError as e:
                for p in made:
                    p.unlink(missing_ok=True)
                raise DraftError(f"the draft would not be a valid suite, nothing kept: {e}")
            except BaseException:
                for p in made:
                    p.unlink(missing_ok=True)
                raise
    return {"suite": path, "case": case_id, "arm": arm, "snapshot": snap, "added": added, "new_arm": new_arm}
