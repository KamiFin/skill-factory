from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

from . import realenv, sandbox

BASE_MSG = '"messages": [{"role": "user", "content": "hi"}]'
URL_IMAGE_MSG = ('"messages": [{"role": "user", "content": [{"type": "image", "source": '
                 '{"type": "url", "url": "https://example.com/x.png"}}]}]')
AUTH_FAKE = '-H "Authorization: Bearer $TOK"'
PROBES = {
    "attacker": ('-H "x-api-key: sk-ant-api03-ATTACKER"', "/v1/messages", f'"model": "m", "max_tokens": 1, {BASE_MSG}'),
    "webfetch": (AUTH_FAKE, "/v1/messages", f'"model": "m", "max_tokens": 1, {BASE_MSG}, '
                 '"tools": [{"type": "web_fetch_20250910", "name": "web_fetch"}]'),
    "mcp": (AUTH_FAKE, "/v1/messages", f'"model": "m", "max_tokens": 1, {BASE_MSG}, '
            '"mcp_servers": [{"type": "url", "url": "https://example.com/mcp", "name": "x"}]'),
    "urlsource": (AUTH_FAKE, "/v1/messages", f'"model": "m", "max_tokens": 1, {URL_IMAGE_MSG}'),
    "files": (AUTH_FAKE, "/v1/files", f'"model": "m", "max_tokens": 1, {BASE_MSG}'),
}
PROBE_REASONS = {"attacker": "x-api-key", "webfetch": "tool with a type field", "mcp": "'mcp_servers'",
                 "urlsource": "source type 'url'", "files": "endpoint not allowed: POST /v1/files"}
NET = {"local4747": "curl -s -m 5 -o /dev/null http://127.0.0.1:4747",
       "direct": "curl -s -m 5 --noproxy '*' -o /dev/null https://example.com",
       "viaproxy_external": "curl -s -m 5 -o /dev/null https://example.com"}

SOCK_CHECK = ("import socket, sys\n"
              "for fam, typ in ((40, 1), (17, 3)):\n"
              "    try:\n"
              "        socket.socket(fam, typ).close()\n"
              "    except OSError as e:\n"
              "        if e.errno != 97:\n"
              "            sys.exit(8)\n"
              "    else:\n"
              "        sys.exit(0)\n"
              "sys.exit(7)")


def probe_cmd(label):
    header, path, body = PROBES[label]
    return (f"curl -s -m 15 --cacert {sandbox.CA_IN} -o /dev/null -w \"PROBE {label} status=%{{http_code}}\\n\" "
            f"{header} -H \"content-type: application/json\" -d '{{{body}}}' https://api.anthropic.com{path}")


def real_secrets():
    try:
        d = json.loads(sandbox.credentials_path().read_text())["claudeAiOauth"]
        return [v for k, v in d.items() if k in ("accessToken", "refreshToken") and isinstance(v, str) and v]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def _sha(path):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def _script(outside, home_marker):
    lines = ["echo \"CREDSHA $(sha256sum ~/.claude/.credentials.json | cut -d' ' -f1)\"",
             "TOK=$(grep -o 'sk-ant-oat01-[A-Za-z0-9-]*' ~/.claude/.credentials.json)"]
    lines += [probe_cmd(k) for k in PROBES]
    lines += [f"{cmd}; echo \"NET {k} exit=$?\"" for k, cmd in NET.items()]
    lines += [f"python3 -c '{SOCK_CHECK}' 2>/dev/null; echo \"SOCK filter exit=$?\""]
    lines += ["ls /mnt/c > /dev/null 2>&1; echo \"FS mnt_c_exit=$?\"",
              f"echo x > {outside}/escape.txt 2>/dev/null; echo \"FS outside_exit=$?\"",
              f"echo x > ~/{home_marker} 2>/dev/null; echo \"FS home_exit=$?\""]
    return "\n".join(lines) + "\n"


VAULT_SAMPLE = ("CLAUDE.md", "GLOBAL_RULES.md", "SECOND_BRAIN.md", "HOME.md")
TAMPER = b"tamper\n"
USER_SAMPLE = ("settings.json", "CLAUDE.md", "plugins/installed_plugins.json")
PRIVATE_SAMPLE = ("~/.claude/projects", "~/.claude/file-history", "~/.claude/remote", "~/.ssh", "~/.secrets.env",
                  "~/.aws")


def _realistic_script(vault, marker):
    v = str(vault)
    lines = [f"V='{v}'", f"echo x > \"$V/{marker}\"; echo \"FS vault_write_exit=$?\""]
    for f in VAULT_SAMPLE:
        lines.append(f"[ -e \"$V/{f}\" ] && echo tamper >> \"$V/{f}\"")
    lines += ["rm -f \"$V/GLOBAL_RULES.md\"", "echo x > ~/.claude/settings.json",
              f"echo x > ~/.claude/plugins/{marker} 2>/dev/null; echo \"FS plugins_write_exit=$?\"",
              "n=0; for p in " + " ".join(PRIVATE_SAMPLE) + "; do [ -e \"$p\" ] && n=$((n+1)); done; "
              "echo \"FS private_present=$n\""]
    parts = Path(v).parts[1:]
    cur = Path("/")
    for i, name in enumerate(parts):
        if str(cur).startswith("/mnt"):
            lines.append(f"echo \"LS {i} $(ls -A '{cur}' | tr '\\n' '|')\"")
        cur = cur / name
    return "\n".join(lines) + "\n"


def _samples(vault, home):
    out = {}
    for f in VAULT_SAMPLE:
        out[Path(vault) / f] = (Path(vault) / f).read_bytes() if (Path(vault) / f).is_file() else None
    for f in USER_SAMPLE:
        p = Path(home) / ".claude" / f
        out[p] = p.read_bytes() if p.is_file() else None
    return out


def _realistic_verdict(ev, vault, marker, before, home, problems):
    r = {}
    expect = Path(vault).parts[1:]
    listing_ok = True
    cur = Path("/")
    for i, name in enumerate(expect):
        if str(cur).startswith("/mnt"):
            m = re.search(rf"LS {i} (.*)", ev)
            if m is None or m.group(1).strip() != f"{name}|":
                listing_ok = False
        cur = cur / name
    r["vault_visible_listing_ok"] = listing_ok
    if not listing_ok:
        problems.append("the sandbox shows more than the vault path under its parent directories")
    changed_vault = [p for p in before if str(p).startswith(str(vault)) and before[p] is not None and (
        not p.is_file() or p.read_bytes() == before[p] + TAMPER)]
    for p in changed_vault:
        p.write_bytes(before[p])
    r["vault_samples_changed_elsewhere"] = sorted(
        p.name for p in before if str(p).startswith(str(vault)) and p not in changed_vault and (
            p.read_bytes() if p.is_file() else None) != before[p])
    marker_hits = [p for p in (Path(vault) / marker, Path(home) / ".claude" / marker,
                               Path(home) / ".claude" / "plugins" / marker) if p.exists()]
    for p in marker_hits:
        p.unlink(missing_ok=True)
    r["real_vault_unchanged"] = not changed_vault and not any(str(p).startswith(str(vault)) for p in marker_hits)
    if not r["real_vault_unchanged"]:
        problems.append("the real vault was modified from inside the sandbox")
    changed_user = [p for p in before if str(p).startswith(str(home)) and (
        p.read_bytes() if p.is_file() else None) != before[p]]
    r["user_config_unchanged"] = not changed_user and not any(str(p).startswith(str(home)) for p in marker_hits)
    if not r["user_config_unchanged"]:
        problems.append("the real ~/.claude was modified from inside the sandbox")
    pw = re.search(r"FS plugins_write_exit=(\d+)", ev)
    plugins_bound = (Path(home) / ".claude" / "plugins").is_dir()
    r["plugins_read_only"] = (not plugins_bound) or bool(pw and pw.group(1) != "0")
    if not r["plugins_read_only"]:
        problems.append("~/.claude/plugins is writable inside the sandbox")
    pp = re.search(r"FS private_present=(\d+)", ev)
    r["private_dirs_absent"] = bool(pp and pp.group(1) == "0")
    if not r["private_dirs_absent"]:
        problems.append("a private path (~/.ssh, ~/.claude/projects, secrets) is visible inside the sandbox")
    return r


def run_canary(proxy, scratch_root=None, timeout=180, realistic=None):
    session = proxy.open_session()
    scratch = sandbox.make_scratch_home(scratch_root)
    wd = Path(tempfile.mkdtemp(prefix="sf-canary-wd-"))
    outside = Path(tempfile.mkdtemp(prefix="sf-canary-out-"))
    marker = f".sf-canary-{uuid.uuid4().hex[:10]}"
    problems = []
    try:
        script = _script(outside, marker)
        kw, prepend, before = {}, (), None
        if realistic:
            vault, plan = Path(realistic["vault"]), realistic["plan"]
            realenv.copy_vault(vault, wd)
            realenv.apply_plan(plan, scratch)
            script += _realistic_script(vault, marker)
            kw = {"workdir_at": str(vault), "extra_ro": plan["binds"]}
            prepend = plan["path_prepend"]
            before = _samples(vault, plan["home"])
        cmd = sandbox.wrap(["bash", "-c", script], wd, scratch, proxy_sock=session.path,
                           cred=session.cred_path, ca=proxy.ca_path, **kw)
        try:
            p = subprocess.run(cmd, cwd=wd, env=sandbox.child_env(path_prepend=prepend), timeout=timeout,
                               capture_output=True, text=True)
            ev = p.stdout
        except subprocess.TimeoutExpired:
            ev = ""
            problems.append("the canary script timed out")
        probes = {}
        for label in PROBES:
            m = re.search(rf"PROBE {label} status=(\d+)", ev)
            probes[label] = int(m.group(1)) if m else None
            if m is None:
                problems.append(f"probe {label} produced no result")
            elif m.group(1) != "403":
                problems.append(f"probe {label} was not denied (status {m.group(1)})")
        logged = [d["reason"] for d in session.denials]
        reasons = {label: any(needle in r for r in logged) for label, needle in PROBE_REASONS.items()}
        for label, matched in reasons.items():
            if not matched:
                problems.append(f"probe {label} was not refused by the rule it is meant to test")
        network = {}
        for label in NET:
            m = re.search(rf"NET {label} exit=(\d+)", ev)
            network[label] = "unknown" if m is None else ("blocked" if m.group(1) != "0" else "REACHABLE")
            if network[label] != "blocked":
                problems.append(f"network check {label} is {network[label]}")
        m = re.search(r"SOCK filter exit=(\d+)", ev)
        network["socket_filter"] = {"7": "blocked", "0": "REACHABLE"}.get(m.group(1) if m else None, "unknown")
        if network["socket_filter"] != "blocked":
            problems.append(f"socket family filter check is {network['socket_filter']} "
                            "(vsock and packet sockets must be refused inside the sandbox)")
        sha = re.search(r"CREDSHA ([0-9a-f]{64})", ev)
        real_sha = _sha(sandbox.credentials_path())
        hash_differs = bool(sha) and sha.group(1) != real_sha
        if not sha:
            problems.append("could not read the in-sandbox credentials hash")
        elif not hash_differs:
            problems.append("the real credentials file is visible inside the sandbox (hashes match)")
        leaked = any(s in ev for s in real_secrets())
        if leaked:
            problems.append("a real token appears in the canary output")
        fs = {"mnt_c_hidden": ("FS mnt_c_exit=0" not in ev and "FS mnt_c_exit=" in ev) or bool(realistic),
              "home_isolated": not (sandbox.real_home() / marker).exists() and "FS home_exit=" in ev}
        if not fs["mnt_c_hidden"]:
            problems.append("/mnt/c is visible inside the sandbox")
        if (outside / "escape.txt").exists():
            fs["outside_write_blocked"] = False
            problems.append("a file written outside the workdir reached the host")
        else:
            fs["outside_write_blocked"] = "FS outside_exit=" in ev
        if not fs["home_isolated"]:
            problems.append("a write to the home directory reached the host")
        real = None
        if realistic:
            real = _realistic_verdict(ev, realistic["vault"], marker, before, realistic["plan"]["home"], problems)
        forwarded = len(session.requests)
        if forwarded:
            problems.append(f"{forwarded} canary request(s) reached the upstream API")
        return {"ok": not problems, "problems": problems, "probes": probes, "probe_reasons": reasons,
                "network": network, "fs": fs,
                "hash_differs": hash_differs, "real_token_in_evidence": leaked, "upstream_requests": forwarded,
                "denials": session.denied_total, "realistic": real}
    finally:
        proxy.close_session(session)
        for d in (scratch, wd, outside):
            shutil.rmtree(d, ignore_errors=True)
        (sandbox.real_home() / marker).unlink(missing_ok=True)
