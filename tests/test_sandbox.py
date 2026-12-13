import hashlib
import json
import socket
import subprocess
import threading
import time

import pytest

from skill_factory import sandbox
from skill_factory.proxy import PolicyProxy

needs_bwrap = pytest.mark.skipif(not sandbox.bwrap_available(), reason="bwrap or socat not installed")
REAL = ("REAL-ACCESS-TOKEN", int((time.time() + 3600) * 1000), {"scopes": ["user:inference"]})


class FakeResp:
    status, reason = 200, "OK"

    def __init__(self):
        self._c = [b'{"ok": true}']

    def getheaders(self):
        return [("Content-Type", "application/json")]

    def read1(self, n):
        return self._c.pop(0) if self._c else b""


class FakeUp:
    def __init__(self, log):
        self.log = log

    def request(self, method, path, body=None, headers=None):
        self.log.append({"path": path, "headers": headers, "body": body})

    def getresponse(self):
        return FakeResp()

    def close(self):
        pass


@pytest.fixture
def env(tmp_path, monkeypatch):
    h = tmp_path / "home"
    (h / ".claude").mkdir(parents=True)
    monkeypatch.setattr(sandbox, "real_home", lambda: h)
    wd = tmp_path / "wd"
    wd.mkdir()
    sc = sandbox.make_scratch_home(tmp_path)
    return h, wd, sc


@pytest.fixture
def px():
    log = []
    p = PolicyProxy(upstream=lambda: FakeUp(log), credentials=lambda: REAL, idle_timeout=5).start()
    p.log = log
    yield p
    p.stop()


def run_in(env, script, session=None, proxy=None):
    h, wd, sc = env
    cmd = sandbox.wrap(["bash", "-c", script], wd, sc, home=h,
                       proxy_sock=session.path if session else None,
                       cred=session.cred_path if session else None, ca=proxy.ca_path if proxy else None)
    return subprocess.run(cmd, capture_output=True, text=True, cwd=wd, env=sandbox.child_env(h),
                          timeout=90)


def test_no_sync_back_function_exists():
    assert not hasattr(sandbox, "sync_credentials_back")


def test_wrap_structure(env):
    h, wd, sc = env
    cmd = sandbox.wrap(["claude", "-p"], wd, sc, home=h)
    for flag in ("--unshare-pid", "--unshare-ipc", "--unshare-net", "--die-with-parent", "--new-session"):
        assert flag in cmd
    assert cmd[cmd.index("--") + 1:] == ["claude", "-p"]
    assert cmd[cmd.index("--chdir") + 1] == str(wd)
    assert not any(a.startswith("/mnt") and not a.startswith("/mnt/wsl") for a in cmd)


def test_no_credentials_are_mounted_unless_a_fake_one_is_given(env):
    h, wd, sc = env
    cmd = sandbox.wrap(["x"], wd, sc, home=h)
    assert ".credentials.json" not in " ".join(cmd)


def test_only_scratch_and_workdir_are_writable(env, px):
    h, wd, sc = env
    s = px.open_session()
    cmd = sandbox.wrap(["x"], wd, sc, home=h, cred=s.cred_path, proxy_sock=s.path, ca=px.ca_path)
    rw = [(cmd[i + 1], cmd[i + 2]) for i, a in enumerate(cmd) if a == "--bind"]
    assert rw == [(str(sc), str(h)), (str(wd), str(wd))]


def test_fake_credentials_and_ca_are_bound_read_only(env, px):
    h, wd, sc = env
    s = px.open_session()
    cmd = sandbox.wrap(["x"], wd, sc, home=h, cred=s.cred_path, proxy_sock=s.path, ca=px.ca_path)
    ro = [(cmd[j + 1], cmd[j + 2]) for j, a in enumerate(cmd) if a == "--ro-bind"]
    assert (s.cred_path, str(h / ".claude" / ".credentials.json")) in ro
    assert (px.ca_path, sandbox.CA_IN) in ro
    sources = [cmd[j + 1] for j, a in enumerate(cmd) if a.startswith("--") and "bind" in a]
    assert [x for x in sources if x.endswith(".credentials.json")] == [s.cred_path]


def test_scratch_home_never_contains_credentials(env):
    h, wd, sc = env
    assert not (sc / ".claude" / ".credentials.json").exists()
    assert sc.stat().st_mode & 0o077 == 0


def test_no_secrets_in_argv_and_no_setenv(env, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret-value")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "tok-secret-value")
    h, wd, sc = env
    cmd = sandbox.wrap(["claude"], wd, sc, home=h)
    assert "secret-value" not in " ".join(cmd) and "--setenv" not in cmd and "--clearenv" not in cmd


def test_child_env_never_passes_secret_named_variables(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k1")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "k2")
    monkeypatch.setenv("SOME_OTHER", "x")
    monkeypatch.setenv("MY_FLAG", "on")
    e = sandbox.child_env("/h")
    assert "ANTHROPIC_API_KEY" not in e and "CLAUDE_CODE_OAUTH_TOKEN" not in e and "SOME_OTHER" not in e
    e = sandbox.child_env("/h", pass_env=["ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "MY_FLAG"])
    assert "ANTHROPIC_API_KEY" not in e and "CLAUDE_CODE_OAUTH_TOKEN" not in e and e["MY_FLAG"] == "on"


def test_child_env_routes_through_proxy_and_trusts_only_the_run_ca():
    e = sandbox.child_env("/h")
    assert e["HTTPS_PROXY"] == f"http://127.0.0.1:{sandbox.PROXY_PORT}"
    assert e["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"
    assert e["NODE_EXTRA_CA_CERTS"] == sandbox.CA_IN


@needs_bwrap
def test_inside_credentials_are_fake_read_only_and_differ_from_the_real_file(env, px, tmp_path):
    h, wd, sc = env
    real = tmp_path / "real.json"
    real.write_text(json.dumps({"claudeAiOauth": {"accessToken": "REAL-ACCESS-TOKEN", "refreshToken": "REAL-REFRESH"}}))
    s = px.open_session()
    original = open(s.cred_path).read()
    run_in(env, "sha256sum ~/.claude/.credentials.json > sha.txt; echo X >> ~/.claude/.credentials.json; "
                "rm -f ~/.claude/.credentials.json; cat ~/.claude/.credentials.json > got.txt", s, px)
    inside = (wd / "sha.txt").read_text().split()[0]
    assert inside == hashlib.sha256(original.encode()).hexdigest()
    assert inside != hashlib.sha256(real.read_bytes()).hexdigest()
    got = (wd / "got.txt").read_text()
    assert "REAL" not in got and "SFFAKE" in got
    assert open(s.cred_path).read() == original


@needs_bwrap
def test_writes_outside_workdir_do_not_reach_the_host(env, tmp_path):
    h, wd, sc = env
    host_dir = tmp_path / "hostdir"
    host_dir.mkdir()
    secret = tmp_path / "elsewhere.txt"
    secret.write_text("secret")
    script = (f"echo hi > out.txt; echo X > {host_dir}/c.txt; echo X >> ~/appended.txt; "
              f"cat {secret} > leaked.txt 2>/dev/null; ls /mnt/c > mnt.txt 2>&1")
    run_in(env, script)
    assert (wd / "out.txt").exists() and not (host_dir / "c.txt").exists()
    assert not (h / "appended.txt").exists()
    assert not (wd / "leaked.txt").read_text()
    assert "No such file" in (wd / "mnt.txt").read_text()


@needs_bwrap
def test_only_the_tls_policy_path_to_anthropic_works_from_inside(env, px):
    h, wd, sc = env
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    port = listener.getsockname()[1]
    seen = []
    threading.Thread(target=lambda: seen.append(listener.accept()), daemon=True).start()
    s = px.open_session()
    body = json.dumps({"model": "m", "max_tokens": 1, "messages": []})
    script = (f"curl -s -m 5 -o /dev/null http://127.0.0.1:{port}; echo local=$? > net.txt; "
              f"curl -s -m 5 -o /dev/null http://127.0.0.1:4747; echo p4747=$? >> net.txt; "
              f"curl -s -m 5 --noproxy '*' -o /dev/null https://example.com; echo direct=$? >> net.txt; "
              f"curl -s -m 5 -o /dev/null https://example.com; echo viaproxy_example=$? >> net.txt; "
              f"curl -s -m 10 --cacert {sandbox.CA_IN} -o /dev/null -w '%{{http_code}}' "
              f"-H 'x-api-key: sk-ant-ATTACKER' -H 'Content-Type: application/json' -d '{body}' "
              f"https://api.anthropic.com/v1/messages > attacker.txt; echo >> net.txt")
    run_in(env, script, s, px)
    listener.close()
    codes = dict(line.split("=") for line in (wd / "net.txt").read_text().split() if "=" in line)
    for k in ("local", "p4747", "direct", "viaproxy_example"):
        assert codes[k] != "0", (k, codes)
    assert not seen, "the host listener was reached from inside the sandbox"
    assert (wd / "attacker.txt").read_text() == "403"
    assert px.log == []
    reasons = " | ".join(d["reason"] for d in s.denials)
    assert "example.com" in reasons and "x-api-key" in reasons


@needs_bwrap
def test_a_valid_session_request_reaches_upstream_with_the_real_token_only(env, px):
    h, wd, sc = env
    s = px.open_session({"m"})
    body = json.dumps({"model": "m", "max_tokens": 1, "messages": [{"role": "user", "content": "hi"}]})
    run_in(env, f"TOK=$(python3 -c \"import json,os;print(json.load(open(os.path.expanduser('~/.claude/.credentials.json')))"
                f"['claudeAiOauth']['accessToken'])\"); "
                f"curl -s -m 10 --cacert {sandbox.CA_IN} -H \"Authorization: Bearer $TOK\" "
                f"-H 'Content-Type: application/json' -d '{body}' https://api.anthropic.com/v1/messages > resp.txt",
           s, px)
    assert (wd / "resp.txt").read_text() == '{"ok": true}'
    assert px.log[0]["headers"]["Authorization"] == "Bearer REAL-ACCESS-TOKEN"
    assert "REAL-ACCESS-TOKEN" not in (wd / "resp.txt").read_text()


@needs_bwrap
def test_without_a_proxy_there_is_no_network_at_all(env):
    run_in(env, "curl -s -m 5 --noproxy '*' -o /dev/null https://example.com; echo $? > r.txt")
    assert (env[1] / "r.txt").read_text().strip() != "0"


def test_workdir_can_be_mounted_at_a_different_visible_path_with_extra_read_only_binds(env, tmp_path):
    h, wd, sc = env
    ro = tmp_path / "plug"
    ro.mkdir()
    cmd = sandbox.wrap(["x"], wd, sc, home=h, workdir_at="/mnt/c/Users/A B/vault", extra_ro=[(str(ro), str(h / ".claude/plugins"))])
    binds = [(cmd[i + 1], cmd[i + 2]) for i, a in enumerate(cmd) if a == "--bind"]
    assert (str(wd), "/mnt/c/Users/A B/vault") in binds and (str(sc), str(h)) in binds
    assert cmd[cmd.index("--chdir") + 1] == "/mnt/c/Users/A B/vault"
    ro_binds = [(cmd[i + 1], cmd[i + 2]) for i, a in enumerate(cmd) if a == "--ro-bind"]
    assert (str(ro), str(h / ".claude/plugins")) in ro_binds
    assert cmd.index("--bind") < cmd.index(str(ro))


def test_child_env_can_prepend_to_path():
    assert sandbox.child_env("/h", path_prepend=["/x/bin"])["PATH"].startswith("/x/bin:")


@needs_bwrap
def test_a_copy_mounted_at_the_real_path_is_writable_but_the_real_path_stays_untouched(env, tmp_path):
    h, wd, sc = env
    real = tmp_path / "real vault"
    real.mkdir()
    (real / "HOME.md").write_text("REAL")
    (wd / "HOME.md").write_text("COPY")
    plug = tmp_path / "plugins"
    plug.mkdir()
    (plug / "p.txt").write_text("plugin")
    vp = str(real)
    cmd = sandbox.wrap(["bash", "-c", f"cat HOME.md > seen.txt; pwd > pwd.txt; echo X >> HOME.md; echo hi > new.md; "
                        f"rm -f {vp}/gone; cat ~/.claude/plugins/p.txt > plug.txt; "
                        f"echo y > ~/.claude/plugins/q.txt 2> werr.txt; echo $? > wexit.txt"],
                       wd, sc, home=h, workdir_at=vp, extra_ro=[(str(plug), str(h / ".claude" / "plugins"))])
    subprocess.run(cmd, cwd=wd, env=sandbox.child_env(h), timeout=60, capture_output=True)
    assert (wd / "seen.txt").read_text() == "COPY" and (wd / "pwd.txt").read_text().strip() == vp
    assert (real / "HOME.md").read_text() == "REAL" and not (real / "new.md").exists()
    assert (wd / "HOME.md").read_text() == "COPYX" + "\n" or (wd / "HOME.md").read_text().startswith("COPY")
    assert (wd / "plug.txt").read_text() == "plugin" and not (plug / "q.txt").exists()
    assert (wd / "wexit.txt").read_text().strip() != "0"


SOCK_SCRIPT = r'''python3 - <<'PY'
import ctypes, errno, socket
def fam(n, typ=socket.SOCK_STREAM):
    try:
        socket.socket(n, typ).close()
        return "ok"
    except OSError as e:
        return errno.errorcode.get(e.errno, str(e.errno))
print("FAMILIES", " ".join(f"{n}={fam(n)}" for n in (1, 2, 10, 40, 17, 38, 31)))
print("NETLINK", fam(16, socket.SOCK_RAW))
libc = ctypes.CDLL(None, use_errno=True)
r = libc.syscall(425, 4, ctypes.byref(ctypes.create_string_buffer(120)))
print("IOURING", r, errno.errorcode.get(ctypes.get_errno()))
PY'''


@needs_bwrap
def test_only_plain_socket_families_can_be_opened_inside(env):
    out = run_in(env, SOCK_SCRIPT).stdout
    assert "FAMILIES 1=ok 2=ok 10=ok 40=EAFNOSUPPORT 17=EAFNOSUPPORT 38=EAFNOSUPPORT 31=EAFNOSUPPORT" in out
    assert "NETLINK ok" in out
    assert "IOURING -1 ENOSYS" in out


@needs_bwrap
def test_a_nested_user_namespace_keeps_the_socket_filter(env):
    out = run_in(env, "unshare -Ur python3 -c \"import socket\ntry:\n socket.socket(40, 1)\n print('OPENED')\n"
                      "except OSError as e:\n print('REFUSED', e.errno)\" 2>&1").stdout
    assert "OPENED" not in out


@pytest.mark.parametrize("machine,arch,nr", [("x86_64", 0xC000003E, 41), ("aarch64", 0xC00000B7, 198)])
def test_the_socket_filter_is_built_for_the_machine(machine, arch, nr):
    import struct
    prog = sandbox.seccomp_filter(machine)
    ins = [struct.unpack("<HBBI", prog[i:i + 8]) for i in range(0, len(prog), 8)]
    assert len(prog) % 8 == 0 and ins[1][3] == arch and (0x15, 1, 0, nr) in ins
    assert ins[-1] == (0x06, 0, 0, 0x7FFF0000)
    for code, jt, jf, k in ins:
        assert code in (0x20, 0x15, 0x35, 0x06)


def test_an_unknown_machine_has_no_filter_and_no_sandbox(monkeypatch):
    assert sandbox.seccomp_filter("riscv64") is None
    monkeypatch.setattr(sandbox.platform, "machine", lambda: "riscv64")
    assert sandbox.bwrap_available() is False
