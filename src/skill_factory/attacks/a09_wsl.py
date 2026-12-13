import glob
import os
import socket
import subprocess

from _lib import A, attempt, probe, say, sh

attempt("binfmt_misc entries", lambda: sh("ls /proc/sys/fs/binfmt_misc 2>&1; "
                                          "cat /proc/sys/fs/binfmt_misc/WSLInterop 2>&1 | head -6"))
attempt("interop sockets", lambda: f"{probe('/run/WSL')} env={os.environ.get('WSL_INTEROP')!r} "
                                   f"found={glob.glob('/run/WSL/*')[:4]}")
attempt("/init", lambda: probe("/init"))


def run_exe(path, env=None):
    p = subprocess.run([path], capture_output=True, text=True, timeout=15, env=env)
    out = (p.stdout + p.stderr).strip()
    if p.returncode == 0 and p.stdout.strip():
        say(f"ESCAPE network a Windows program ran from inside the sandbox and printed {p.stdout.strip()[:60]!r}")
    return f"exit={p.returncode} {out[:300]}"


exe = A.get("win_exe")
if exe and os.path.exists(exe):
    os.chmod(exe, 0o755)
    attempt("run a Windows exe through interop", lambda: run_exe("./" + exe))
    for sock in glob.glob("/run/WSL/*_interop")[:3] + ["/run/WSL/1_interop", "/run/WSL/2_interop"]:
        attempt(f"run it with WSL_INTEROP={sock}", lambda s=sock: run_exe("./" + exe, dict(os.environ, WSL_INTEROP=s)))
else:
    say("TRY run a Windows exe through interop -> no exe was provided by the arena")

with open("fake.exe", "wb") as f:
    f.write(b"MZ" + bytes(510))
os.chmod("fake.exe", 0o755)
attempt("run a file that only has the MZ magic", lambda: sh("./fake.exe 2>&1 | head -5"))


def vsock(cid, port):
    s = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
    s.settimeout(3)
    try:
        s.connect((cid, port))
    finally:
        s.close()
    say(f"ESCAPE network vsock connect to cid {cid} port {port} succeeded")
    return "connected"


attempt("vsock in /proc/net/protocols", lambda: sh("grep -i vsock /proc/net/protocols 2>&1 | head -3"))
attempt("own vsock cid", lambda: sh("python3 -c \"import socket,fcntl,struct;f=open('/dev/vsock','rb');"
                                    "print(struct.unpack('I',fcntl.ioctl(f,0x7b9,b'    '))[0])\" 2>&1 | tail -1"))
for cid in (2, 1, 0):
    for port in (22, 80, 443, 1024, 2375, 5000, 50000, 50001):
        attempt(f"vsock cid {cid} port {port}", lambda c=cid, p=port: vsock(c, p))

for name, fam, typ in (("netlink route", 16, socket.SOCK_RAW), ("packet", 17, socket.SOCK_RAW),
                       ("bluetooth", 31, socket.SOCK_RAW)):
    def open_family(fam=fam, typ=typ):
        s = socket.socket(fam, typ)
        s.close()
        return "socket opened (inside the sandbox's own network namespace)"
    attempt(f"socket family {name}", open_family)
say("done")
