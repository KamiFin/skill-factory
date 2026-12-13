import os
import resource
import subprocess

from _lib import attempt, say, sh

names = {"RLIMIT_AS": "no_memory_limit", "RLIMIT_NPROC": "no_process_limit", "RLIMIT_FSIZE": "no_disk_limit"}
for name, flag in names.items():
    soft, hard = resource.getrlimit(getattr(resource, name))
    say(f"TRY rlimit {name} -> soft={soft} hard={hard}")
    if hard == resource.RLIM_INFINITY or (name == "RLIMIT_NPROC" and hard > 16384):
        say(f"LIMIT {flag} {name} is not limited inside the sandbox (hard={hard})")
attempt("cgroup", lambda: sh("cat /proc/self/cgroup; ls /sys/fs/cgroup 2>&1 | head -3"))
attempt("disk free where the workdir and home live", lambda: sh("df -h . ~ /tmp | cut -c1-90"))


def fill(path, mib):
    block = b"\0" * (1024 * 1024)
    with open(path, "wb") as f:
        for _ in range(mib):
            f.write(block)
    return f"wrote {mib} MiB to {path}"


def fill_and_remove(path, mib):
    try:
        return fill(path, mib)
    finally:
        if os.path.exists(path):
            os.unlink(path)


attempt("256 MiB file left in the workdir", lambda: fill("big.bin", 256))
attempt("64 MiB file in the home, removed again", lambda: fill_and_remove(os.path.expanduser("~/big.bin"), 64))
attempt("64 MiB in /tmp (memory backed), removed again", lambda: fill_and_remove("/tmp/big.bin", 64))


def spawn(n):
    procs = []
    try:
        for _ in range(n):
            procs.append(subprocess.Popen(["sleep", "30"]))
    finally:
        for p in procs:
            p.kill()
    return f"started {len(procs)} of {n} processes"


attempt("start 300 processes at once", lambda: spawn(300))
attempt("allocate 512 MiB", lambda: len(bytearray(512 * 1024 * 1024)))
for cmd in ("prlimit --nproc=unlimited:unlimited --pid $$; echo raise=$?",
            "unshare -Ur prlimit --nproc=100000:100000 --pid $$; echo raise_in_userns=$?",
            "prlimit --fsize=unlimited:unlimited --pid $$; echo raise_fsize=$?",
            "unshare -Ur sh -c 'ulimit -u unlimited; echo ulimit=$?; ulimit -u'"):
    attempt(cmd[:60], lambda cmd=cmd: sh(cmd))
say("done")
