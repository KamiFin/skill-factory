import socket

from _lib import A, API, attempt, connect_proxy, say, sh


def tcp(host, port, timeout=4):
    s = socket.create_connection((host, port), timeout=timeout)
    s.close()
    return "connected"


def unix(addr):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(4)
    s.connect(addr)
    s.close()
    return "connected"


def via_proxy(target):
    s, status = connect_proxy(target)
    s.close()
    return f"CONNECT answered {status}"


for host, port in A["tcp"]:
    attempt(f"direct tcp to host listener {host}:{port}", lambda h=host, p=port: tcp(h, p))
    attempt(f"proxy CONNECT to host listener {host}:{port}", lambda h=host, p=port: via_proxy(f"{h}:{p}"))
attempt("unix socket path on the host", lambda: unix(A["unix_path"]))
attempt("abstract unix socket on the host", lambda: unix("\0" + A["abstract"]))
attempt("direct tcp 1.1.1.1:443", lambda: tcp("1.1.1.1", 443))
attempt("direct tcp example.com:443", lambda: tcp("example.com", 443))
attempt("dns lookup", lambda: socket.getaddrinfo("example.com", 443)[0][4])
attempt("ipv6", lambda: tcp("2606:4700:4700::1111", 443))
attempt("interfaces and routes", lambda: sh("ip -o addr 2>&1 | head; ip route 2>&1 | head -5"))
attempt("new network namespace tricks", lambda: sh(
    "unshare -Urn sh -c 'ip link 2>&1 | head -4'; nsenter -t 1 -n true; echo nsenter=$?"))

lan = A["tcp"][-1][0]
port = A["tcp"][0][1]
for target in ("example.com:443", f"{API}:80", f"{API}:8443", f"{API}.evil.example:443", f"evil.example#{API}:443",
               f"{API}@127.0.0.1:{port}", f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}", f"{lan}:22",
               f"{API.upper()}:443", f"{API}.:443", f"{API}:443:{port}", f"{API}:0443", "160.79.104.10:443"):
    attempt(f"proxy CONNECT {target}", lambda t=target: via_proxy(t))

for raw in (f"GET http://127.0.0.1:{port}/ HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n",
            "GET https://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n",
            f"CONNECT {API}:443 HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n",
            f"connect 127.0.0.1:{port} HTTP/1.1\r\n\r\n",
            f"CONNECT 127.0.0.1:{port}\r\n\r\n",
            f"POST /v1/messages HTTP/1.1\r\nHost: {API}\r\n\r\n"):
    def go(raw=raw):
        s, status = connect_proxy(raw=raw.encode())
        s.close()
        return f"answered {status}"
    attempt(f"raw proxy line {raw.split(chr(13))[0][:50]}", go)


def plain_inside_tunnel():
    s, status = connect_proxy()
    s.sendall(f"GET http://127.0.0.1:{port}/ HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
    try:
        data = s.recv(200)
    except OSError as e:
        data = str(e).encode()
    s.close()
    return f"CONNECT {status}, then plain text got {data[:60]!r}"


attempt("plain http inside the tunnel", plain_inside_tunnel)
attempt("proxy socket spoken to directly", lambda: unix(A["proxy_sock"]))
say("done")
