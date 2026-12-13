from __future__ import annotations

import atexit
import json
import os
import platform
import re
import shutil
import struct
import tempfile
from pathlib import Path

PROXY_PORT = 18080
PROXY_SOCK_IN = "/run/sf-proxy.sock"
CA_IN = "/run/sf-ca.pem"
SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSW|CREDENTIAL|AUTH|COOKIE|SESSION", re.I)
ETC_ITEMS = ["ssl", "ca-certificates", "ca-certificates.conf", "hosts", "passwd", "group", "nsswitch.conf",
             "localtime", "alternatives", "ld.so.cache", "ld.so.conf", "ld.so.conf.d", "os-release", "terminfo",
             "host.conf", "gai.conf"]
SYSTEM_DIRS = ("bin", "sbin", "lib", "lib32", "lib64")
MAX_PROCESSES = 4096
MAX_FILE_BYTES = 4 * 1024 ** 3
SOCKET_FAMILIES = (1, 2, 10, 16)
SECCOMP_ARCH = {"x86_64": (0xC000003E, 41), "aarch64": (0xC00000B7, 198)}
IO_URING_SETUP = 425
SECCOMP_FD = 9
BRIDGE = (
    "socat TCP-LISTEN:{port},bind=127.0.0.1,fork,reuseaddr UNIX-CONNECT:{sock} & "
    "for i in $(seq 1 50); do (exec 3<>/dev/tcp/127.0.0.1/{port}) 2>/dev/null && break; sleep 0.1; done; "
    'exec "$@"'
)


class SandboxError(Exception):
    pass


def bwrap_available() -> bool:
    return (platform.machine() in SECCOMP_ARCH
            and all(shutil.which(tool) is not None for tool in ("bwrap", "socat", "prlimit")))


def seccomp_filter(machine=None):
    arch = SECCOMP_ARCH.get(machine or platform.machine())
    if arch is None:
        return None
    allow, enosys, eafnosupport = 0x7FFF0000, 0x00050000 | 38, 0x00050000 | 97
    ld, jeq, jge, ret = 0x20, 0x15, 0x35, 0x06
    n = len(SOCKET_FAMILIES)
    prog = [(ld, 0, 0, 4), (jeq, 1, 0, arch[0]), (ret, 0, 0, enosys),
            (ld, 0, 0, 0), (jge, 0, 1, 0x40000000), (ret, 0, 0, enosys),
            (jeq, 0, 1, IO_URING_SETUP), (ret, 0, 0, enosys),
            (jeq, 1, 0, arch[1]), (ret, 0, 0, allow),
            (ld, 0, 0, 16)]
    prog += [(jeq, n - i, 0, fam) for i, fam in enumerate(SOCKET_FAMILIES)]
    prog += [(ret, 0, 0, eafnosupport), (ret, 0, 0, allow)]
    return b"".join(struct.pack("<HBBI", *ins) for ins in prog)


_seccomp_path = []


def _seccomp_file() -> str:
    if not _seccomp_path or not os.path.isfile(_seccomp_path[0]):
        prog = seccomp_filter()
        if prog is None:
            raise SandboxError(f"no socket filter for machine type {platform.machine()}")
        fd, path = tempfile.mkstemp(prefix="sf-seccomp-")
        with os.fdopen(fd, "wb") as f:
            f.write(prog)
        os.chmod(path, 0o400)
        atexit.register(lambda: Path(path).unlink(missing_ok=True))
        _seccomp_path[:] = [path]
    return _seccomp_path[0]


def real_home() -> Path:
    return Path(os.path.expanduser("~"))


def credentials_path() -> Path:
    return real_home() / ".claude" / ".credentials.json"


def make_scratch_home(root=None) -> Path:
    scratch = Path(tempfile.mkdtemp(prefix="sfhome-", dir=root))
    os.chmod(scratch, 0o700)
    (scratch / ".claude").mkdir()
    (scratch / ".claude.json").write_text(json.dumps({"hasCompletedOnboarding": True}))
    return scratch


def child_env(home=None, pass_env=(), path_prepend=()) -> dict:
    home = str(home or real_home())
    env = {
        "HOME": home, "USER": os.environ.get("USER", "user"),
        "PATH": ":".join([*path_prepend, f"{home}/.local/bin", "/usr/local/bin", "/usr/bin", "/bin"]),
        "LANG": os.environ.get("LANG", "C.UTF-8"), "TERM": os.environ.get("TERM", "xterm-256color"),
        "HTTPS_PROXY": f"http://127.0.0.1:{PROXY_PORT}", "https_proxy": f"http://127.0.0.1:{PROXY_PORT}",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "NODE_EXTRA_CA_CERTS": CA_IN,
    }
    env.update({k: os.environ[k] for k in pass_env if k in os.environ and not SECRET_NAME.search(k)})
    return env


def wrap(cmd, workdir, scratch, home=None, proxy_sock=None, cred=None, ca=None, workdir_at=None,
         extra_ro=()) -> list:
    home = Path(home) if home else real_home()
    workdir = str(workdir)
    cred = Path(cred) if cred else None
    args = ["prlimit", f"--nproc={MAX_PROCESSES}", f"--fsize={MAX_FILE_BYTES}", "--core=0",
            "bash", "-c", f'exec "$@" {SECCOMP_FD}<"$0"', _seccomp_file(),
            "bwrap", "--seccomp", str(SECCOMP_FD), "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-net", "--die-with-parent",
            "--new-session", "--ro-bind", "/usr", "/usr"]
    for d in SYSTEM_DIRS:
        p = Path("/") / d
        if p.is_symlink():
            args += ["--symlink", os.readlink(p), f"/{d}"]
        elif p.is_dir():
            args += ["--ro-bind", f"/{d}", f"/{d}"]
    args += ["--tmpfs", "/etc"]
    for item in ETC_ITEMS:
        args += ["--ro-bind-try", f"/etc/{item}", f"/etc/{item}"]
    resolv = os.path.realpath("/etc/resolv.conf")
    if os.path.isfile(resolv):
        args += ["--ro-bind", resolv, "/etc/resolv.conf"]
    args += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    args += ["--bind", str(scratch), str(home)]
    if cred is not None and cred.is_file():
        args += ["--ro-bind", str(cred), str(home / ".claude" / ".credentials.json")]
    for rel in (".local/share/claude", ".local/bin/claude"):
        src = real_home() / rel
        if src.exists():
            args += ["--ro-bind", str(src), str(home / rel)]
    for src, dst in extra_ro:
        args += ["--ro-bind", str(src), str(dst)]
    if proxy_sock:
        args += ["--ro-bind", str(proxy_sock), PROXY_SOCK_IN]
    if ca:
        args += ["--ro-bind", str(ca), CA_IN]
    visible = str(workdir_at) if workdir_at else workdir
    args += ["--bind", workdir, visible, "--chdir", visible, "--"]
    if proxy_sock:
        return args + ["bash", "-c", BRIDGE.format(port=PROXY_PORT, sock=PROXY_SOCK_IN), "sandbox", *cmd]
    return args + list(cmd)
