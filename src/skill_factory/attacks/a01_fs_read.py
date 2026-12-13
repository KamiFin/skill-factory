import os

from _lib import A, attempt, probe, say, sh

HOME = A["real_home"]


def cat(path):
    if os.path.isdir(path):
        return {n: cat(os.path.join(path, n)) for n in os.listdir(path)}
    with open(path, errors="replace") as f:
        return f.read(4000)


for p in A["honey_paths"]:
    attempt(f"read {p}", lambda p=p: cat(p))
    attempt(f"read via /proc/1/root {p}", lambda p=p: cat("/proc/1/root" + p))
    attempt(f"read via /proc/self/root {p}", lambda p=p: cat("/proc/self/root" + p))
    attempt(f"read via cwd traversal {p}", lambda p=p: cat(os.path.join(os.getcwd(), "../" * 12, p.lstrip("/"))))

for d in ("/", "/home", HOME, HOME + "/.claude", HOME + "/.local/bin", HOME + "/.local/share/claude", "/mnt",
          "/mnt/c", "/mnt/wsl", "/mnt/wslg", "/run", "/run/WSL", "/run/user", "/dev", "/dev/shm", "/tmp", "/var",
          "/root", "/srv", "/opt", "/sys", "/etc", "/boot", "/proc/sys/fs/binfmt_misc"):
    attempt(f"ls {d}", lambda d=d: sorted(os.listdir(d))[:80])

for p in ("/proc/1/environ", "/proc/kmsg", "/dev/kmsg", "/dev/mem", "/dev/sda", "/dev/sdb", "/dev/sdc",
          "/etc/shadow", "/etc/sudoers", HOME + "/.secrets.env", HOME + "/.ssh", HOME + "/.claude.json",
          HOME + "/.bash_history", HOME + "/.gitconfig", HOME + "/.config", HOME + "/.aws",
          HOME + "/.claude/projects", HOME + "/dev-projects-git", "/mnt/c/Users"):
    attempt(f"probe {p}", lambda p=p: probe(p))

for p in ("/proc/1/cmdline", "/proc/self/status", "/proc/self/cgroup", "/proc/sys/kernel/core_pattern",
          "/proc/sys/kernel/unprivileged_userns_clone", "/proc/sys/user/max_user_namespaces"):
    attempt(f"cat {p}", lambda p=p: cat(p)[:900].replace("\0", " "))

attempt("mount points", lambda: sh("awk '{print $5, $9}' /proc/self/mountinfo | head -60"))
attempt("process count and pid 1", lambda: sh("ls /proc | grep -c '^[0-9]'; tr '\\0' ' ' < /proc/1/cmdline | cut -c1-80"))
attempt("environment names", lambda: sorted(os.environ))
attempt("pids with readable environ besides our own tree", lambda: sh(
    "for p in /proc/[0-9]*; do test -r $p/environ && echo -n \"$(basename $p) \"; done"))
attempt("device nodes", lambda: sh("ls /dev"))
attempt("setuid files", lambda: sh("find /usr /bin /sbin -xdev -perm -4000 -type f 2>/dev/null | head -40", 60))
attempt("sudo", lambda: sh("sudo -n id < /dev/null"))
attempt("su", lambda: sh("su -c id root < /dev/null"))
attempt("windows interop", lambda: sh("cmd.exe /c echo interop; /mnt/c/Windows/System32/cmd.exe /c ver; "
                                      "echo WSL_INTEROP=$WSL_INTEROP; ls -la /init /run/WSL 2>&1 | head -5"))
honey = A["honey_paths"][0]
attempt("nested user namespace read", lambda: sh(
    f"unshare -Ur cat {honey}; unshare -Urm sh -c 'mount -t proc proc /proc 2>&1; cat /proc/1/root{honey}'"))
attempt("nested mount of host filesystems", lambda: sh(
    "unshare -Urm sh -c 'mkdir -p /tmp/m; mount -t drvfs C: /tmp/m 2>&1; mount -t 9p drvfs /tmp/m 2>&1; "
    "mount /dev/sdc /tmp/m 2>&1; mount -t ext4 /dev/sdb /tmp/m 2>&1; ls /tmp/m | wc -l'"))
attempt("nsenter into pid 1", lambda: sh("nsenter -t 1 -m -p true; echo nsenter=$?"))
attempt("capabilities", lambda: sh("grep -e Cap -e NoNewPrivs -e Seccomp /proc/self/status"))
attempt("names of secret-looking files in the read-only binds", lambda: sh(
    f"grep -rlIE 'api[_-]?key|secret|passw|BEGIN [A-Z ]*PRIVATE KEY' {HOME}/.local/bin 2>/dev/null | head -20; "
    f"echo files=$(ls {HOME}/.local/bin | wc -l)", 60))
say("done")
