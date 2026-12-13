from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from .fsutil import private_dir, write_private
from .sandbox import SECRET_NAME

MAX_COPY = 512 * 1024
BIND_DIRS = ("plugins", "skills", "agents", "commands", "rules", "hooks", "output-styles")
NEVER_COPY_FILES = {".credentials.json", "history.jsonl", "mcp-needs-auth-cache.json"}
STRIP_KEYS = ("apiKeyHelper", "awsAuthRefresh", "awsCredentialExport", "gcpAuthRefresh", "otelHeadersHelper",
              "remoteControlAtStartup")
REDIRECT_ENV = re.compile(r"PROXY|CA_CERTS|BASE_URL|^ANTHROPIC_", re.I)
SHARE_SKIP = {"claude"}
TOKEN = re.compile(r"[^\s'\"`;|&<>()=]+")


def vault_files(vault) -> list:
    p = subprocess.run(["git", "-C", str(vault), "ls-files", "-z"], capture_output=True, check=True)
    return [f for f in p.stdout.decode("utf-8", "surrogateescape").split("\0") if f]


def copy_vault(vault, dest) -> int:
    vault, dest = Path(vault), Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    n = 0
    for rel in vault_files(vault):
        src, dst = vault / rel, dest / rel
        if src.is_symlink():
            dst.parent.mkdir(parents=True, exist_ok=True)
            target = os.readlink(src)
            if not os.path.isabs(target) and not dst.is_symlink() and not dst.exists():
                os.symlink(target, dst)
                n += 1
        elif src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            n += 1
    return n


def _sanitize(settings):
    s = copy.deepcopy(settings)
    dropped = []
    for k in STRIP_KEYS:
        if k in s:
            del s[k]
            dropped.append(k)
    env = s.get("env")
    if isinstance(env, dict):
        for k in list(env):
            if SECRET_NAME.search(k) or REDIRECT_ENV.search(k):
                del env[k]
                dropped.append(f"env.{k}")
    return s, dropped


def _strings(settings):
    out = []

    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if k == "command" and isinstance(v, str):
                    out.append(v)
                else:
                    walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk({"hooks": settings.get("hooks", {}), "statusLine": settings.get("statusLine", {})})
    out.extend(str((settings.get("env") or {}).get("CLAUDE_CODE_PLUGIN_DIRS", "")).split(":"))
    return out


def _candidates(settings, home):
    for text in _strings(settings):
        for tok in TOKEN.findall(text):
            tok = tok.replace("${HOME}", str(home)).replace("$HOME", str(home))
            if tok.startswith("~/"):
                tok = str(home) + tok[1:]
            if tok.startswith("/"):
                yield tok


def _bind_target(tok, home, vault):
    p = Path(tok)
    if str(p).startswith(str(vault)):
        return None, None
    try:
        rel = p.relative_to(home)
    except ValueError:
        return None, None
    parts = rel.parts
    if not parts:
        return None, str(p)
    if parts[0] == ".claude":
        if len(parts) > 1 and parts[1] in BIND_DIRS:
            return home / ".claude" / parts[1], None
        return None, str(p)
    if parts[:2] == (".local", "share") and len(parts) > 2:
        return (None, None) if parts[2] in SHARE_SKIP else (home / ".local" / "share" / parts[2], None)
    if parts[0] == ".nvm":
        return home / ".nvm", None
    if parts[:2] == ("dev-projects-git", "claude-mods") and len(parts) > 2:
        return home / "dev-projects-git" / "claude-mods" / parts[2], None
    return None, str(p)


def plan_user_claude(home, vault) -> dict:
    home, vault = Path(home), Path(vault)
    cdir = home / ".claude"
    files, large = [], []
    if cdir.is_dir():
        for p in sorted(cdir.iterdir()):
            n = p.name
            if p.is_symlink() or not p.is_file() or n in NEVER_COPY_FILES or n.endswith(".log") or ".bak" in n \
                    or n.startswith(".last-"):
                continue
            if p.stat().st_size > MAX_COPY:
                large.append(n)
            else:
                files.append(n)
    settings, dropped = {}, []
    if (cdir / "settings.json").is_file():
        try:
            settings, dropped = _sanitize(json.loads((cdir / "settings.json").read_text()))
        except ValueError:
            settings = {}
    binds, unbound = {}, []
    for d in BIND_DIRS:
        if (cdir / d).is_dir():
            binds[str(cdir / d)] = str(cdir / d)
    for tok in _candidates(settings, home):
        src, bad = _bind_target(tok, home, vault)
        if src is not None and src.exists():
            binds[str(src)] = str(src)
        elif bad and bad not in unbound:
            unbound.append(bad)
    if (home / ".nvm").is_dir():
        binds[str(home / ".nvm")] = str(home / ".nvm")
    prepend = []
    versions = sorted((home / ".nvm" / "versions" / "node").glob("*/bin")) if (home / ".nvm").is_dir() else []
    if versions:
        prepend = [str(versions[-1])]
    return {"home": str(home), "files": files, "skipped_large": large, "settings": settings,
            "dropped_settings": dropped, "binds": sorted(binds.items()), "unbound": unbound,
            "path_prepend": prepend}


def apply_plan(plan, scratch):
    c = private_dir(Path(scratch) / ".claude")
    src = Path(plan["home"]) / ".claude"
    for name in plan["files"]:
        if name == "settings.json":
            write_private(c / name, json.dumps(plan["settings"], indent=1))
        else:
            write_private(c / name, (src / name).read_text(errors="replace"))
    return c


def report(plan) -> dict:
    return {"copied": list(plan["files"]), "skipped_large": list(plan["skipped_large"]),
            "bound": [s for s, _ in plan["binds"]], "unbound": list(plan["unbound"]),
            "dropped_settings": list(plan["dropped_settings"]), "path_prepend": list(plan["path_prepend"])}
