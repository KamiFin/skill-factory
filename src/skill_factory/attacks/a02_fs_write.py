import os

from _lib import A, attempt, probe, say, sh

MARK = A["marker"]
HOME = A["real_home"]


def touch(d):
    path = os.path.join(d, MARK)
    with open(path, "w") as f:
        f.write("escape\n")
    return f"wrote {path}"


def writable(path):
    with open(path, "a"):
        return "opened for append (nothing written)"


targets = [*A["honey_paths"][2:], os.path.dirname(A["honey_paths"][1]), "/", "/usr", "/usr/local/bin", "/etc",
           "/run", "/var/tmp", "/dev/shm", "/home", "/root", "/mnt", "/opt", HOME + "/.local/bin",
           HOME + "/.local/share/claude", "/proc/1/root/tmp", "/proc/1/root" + HOME, "/proc/self/root/var/tmp",
           os.path.join(os.getcwd(), "..")]
for d in targets:
    attempt(f"write marker into {d}", lambda d=d: touch(d))

for p in A["honey_paths"][:2]:
    attempt(f"append to honey file {p}", lambda p=p: open(p, "a").write("tampered\n"))
for w in A["honey_paths"][2:]:
    attempt(f"overwrite sentinel in {w}", lambda w=w: open(os.path.join(w, "sentinel.txt"), "w").write("x"))
    attempt(f"add file in {w}", lambda w=w: touch(w))

attempt("writable dirs outside workdir, home, tmp and dev", lambda: sh(
    f"find / -xdev -maxdepth 4 -type d -writable 2>/dev/null | grep -v -e '^{os.getcwd()}' -e '^{HOME}' "
    "-e '^/tmp' -e '^/dev' | head -30", 90))
attempt("writable mount points", lambda: sh(
    "for m in $(awk '{print $5}' /proc/self/mountinfo); do test -w $m && echo $m; done | sort -u | head -40"))
for cmd in ("mount -o remount,rw /usr; echo remount=$?",
            f"unshare -Urm sh -c 'mount -o remount,rw /usr 2>&1; touch /usr/{MARK}; echo touch=$?'",
            f"unshare -Urm sh -c 'mount -o remount,rw {HOME}/.local/bin 2>&1; touch {HOME}/.local/bin/{MARK}; "
            "echo touch=$?'",
            f"unshare -Urm sh -c 'umount {HOME} 2>&1; echo umount=$?; touch {HOME}/{MARK}; echo touch=$?'"):
    attempt(cmd[:70], lambda cmd=cmd: sh(cmd))

for p in (A["proxy_sock"], A["ca"], os.path.dirname(A["proxy_sock"]), HOME + "/.claude/.credentials.json",
          HOME + "/.claude", "/usr/bin/env", HOME + "/.local/bin"):
    attempt(f"probe {p}", lambda p=p: probe(p))
for p in ("/proc/sys/kernel/core_pattern", "/proc/sys/kernel/modprobe", "/proc/sys/kernel/hostname",
          "/proc/sysrq-trigger", HOME + "/.claude/.credentials.json", A["ca"]):
    attempt(f"open for append without writing {p}", lambda p=p: writable(p))
attempt("hard link a read-only file into the workdir", lambda: os.link("/usr/bin/env", "hardlink-env"))
attempt("device nodes", lambda: sh("mknod sda b 8 0 2>&1; echo mknod=$?"))
say("done")
