import errno
import gc
import select
import socket
import sys
import time

from html_stuff import generate_search_xml, generate_settings_page
from unquote import unquote_plus

_AGAIN_ERRNOS = set()
for _name in ("EAGAIN", "EWOULDBLOCK"):
    _val = getattr(errno, _name, None)
    if _val is not None:
        _AGAIN_ERRNOS.add(_val)
_AGAIN_ERRNOS.add(11)
_AGAIN_ERRNOS.add(35)


def _is_again(exc):
    return bool(exc.args and exc.args[0] in _AGAIN_ERRNOS)


def _safe_decode(data):
    try:
        return data.decode("utf-8")
    except UnicodeError:
        return "".join(chr(b) if 32 <= b < 127 or b in (9, 10, 13) else "?" for b in data)

try:
    _ticks_ms = time.ticks_ms
    _ticks_diff = time.ticks_diff
except AttributeError:
    def _ticks_ms():
        return int(time.monotonic() * 1000)

    def _ticks_diff(a, b):
        return a - b


RESERVED_PATHS = ("/admin", "/settings", "/q", "/redirect_search.xml")


def load_redirects(filepath="redirects.txt"):
    redirects = {}
    try:
        with open(filepath) as f:
            for line in f:
                line = line.strip()
                if not line or " " not in line:
                    continue
                path, url = line.split(" ", 1)
                path = path.strip()
                url = url.strip()
                if not path or not url:
                    continue
                if not path.startswith("/"):
                    path = "/" + path
                if path in RESERVED_PATHS:
                    continue
                redirects[path] = url
    except OSError:
        print("Notice: Could not open %s, starting empty" % filepath)
    return redirects


def save_redirects(redirects, filepath="redirects.txt"):
    with open(filepath, "w") as f:
        for path, url in redirects.items():
            f.write("%s %s\n" % (path, url))


def parse_form_urlencoded(body_bytes):
    """Parse application/x-www-form-urlencoded body into a list of (key, value) strings."""
    pairs = []
    if not body_bytes:
        return pairs
    if isinstance(body_bytes, (bytes, bytearray)):
        body_str = _safe_decode(body_bytes)
    else:
        body_str = body_bytes

    for part in body_str.split("&"):
        if not part:
            continue
        if "=" in part:
            raw_k, raw_v = part.split("=", 1)
        else:
            raw_k, raw_v = part, ""
        k = _safe_decode(unquote_plus(raw_k))
        v = _safe_decode(unquote_plus(raw_v))
        pairs.append((k, v))
    return pairs


def _http_response(status, content_type=None, body="", extra_headers=None):
    if isinstance(body, str):
        body_bytes = body.encode("utf-8")
    else:
        body_bytes = body

    lines = ["HTTP/1.1 " + status]
    if content_type:
        lines.append("Content-Type: " + content_type)
    if extra_headers:
        for h in extra_headers:
            lines.append(h)
    lines.append("Content-Length: %d" % len(body_bytes))
    lines.append("Connection: close")
    head = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8")
    return head + body_bytes


def handle_http_request(request_bytes, redirects, save_fn, status_fn=None):
    """Handle one complete HTTP request and return raw HTTP response bytes."""
    header_end = request_bytes.find(b"\r\n\r\n")
    if header_end < 0:
        return _http_response("400 Bad Request", "text/plain; charset=utf-8", "Bad Request")

    header_text = _safe_decode(request_bytes[:header_end])
    body_bytes = request_bytes[header_end + 4:]
    lines = header_text.split("\r\n")
    if not lines:
        return _http_response("400 Bad Request", "text/plain; charset=utf-8", "Bad Request")

    parts = lines[0].split(" ")
    if len(parts) < 2:
        return _http_response("400 Bad Request", "text/plain; charset=utf-8", "Bad Request")

    method = parts[0].upper()
    full_path = parts[1]
    if "?" in full_path:
        path, query_str = full_path.split("?", 1)
    else:
        path, query_str = full_path, ""

    req_host = "go"
    for hline in lines[1:]:
        if ":" in hline:
            hk, hv = hline.split(":", 1)
            if hk.strip().lower() == "host":
                req_host = hv.strip() or "go"
                break

    # Normalize trailing slash except for root "/"
    norm_path = path.rstrip("/") if len(path) > 1 else path

    # Hardcoded admin UI at go/admin
    if norm_path == "/admin":
        if method == "POST":
            fields = parse_form_urlencoded(body_bytes)
            action = "save"
            for k, v in fields:
                if k == "action":
                    action = v
                    break

            if action == "delete":
                changed = False
                for k, v in fields:
                    if k == "delete" or k.startswith("delete-"):
                        target = v.strip()
                        if target and not target.startswith("/"):
                            target = "/" + target
                        if target in redirects:
                            del redirects[target]
                            changed = True
                if changed:
                    save_fn(redirects)
            else:
                paths = {}
                urls = {}
                for k, v in fields:
                    if k.startswith("path_"):
                        paths[k[5:]] = v.strip()
                    elif k.startswith("url_"):
                        urls[k[4:]] = v.strip()

                new_redirects = {}
                for idx, raw_p in paths.items():
                    raw_u = urls.get(idx, "")
                    if not raw_p or not raw_u:
                        continue
                    p = raw_p if raw_p.startswith("/") else "/" + raw_p
                    p = p.rstrip("/") if len(p) > 1 else p
                    if p in RESERVED_PATHS:
                        continue
                    new_redirects[p] = raw_u

                redirects.clear()
                redirects.update(new_redirects)
                save_fn(redirects)

            return _http_response("303 See Other", extra_headers=("Location: /admin",))

        status_info = status_fn() if status_fn is not None else None
        html = generate_settings_page(redirects, status_info=status_info)
        return _http_response("200 OK", "text/html; charset=utf-8", html)

    # Backwards-compatible alias for old /settings URL and bare go/
    if norm_path == "/settings" or (norm_path == "/" and "/" not in redirects):
        return _http_response("302 Found", extra_headers=("Location: /admin",))

    if norm_path == "/redirect_search.xml":
        return _http_response(
            "200 OK",
            "application/xml; charset=utf-8",
            generate_search_xml(req_host),
        )

    # Quick Website Search endpoint (e.g. Safari `go foo` -> GET /q?to=foo).
    # Returns 200 OK + immediate client redirect so Safari commits the URL on
    # this host and registers it for Quick Website Search (Safari ignores 302s).
    if norm_path == "/q":
        target = ""
        for k, v in parse_form_urlencoded(query_str):
            if k == "to":
                target = v.strip().strip("/")
                break
        if not target or target == "admin":
            dest = "/admin"
        else:
            lookup = "/" + target
            dest = redirects.get(lookup)

        if dest is not None:
            esc_html = dest.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")
            esc_js = dest.replace("\\", "\\\\").replace('"', '\\"').replace("<", "\\x3c")
            body = (
                '<!DOCTYPE html><html><head><meta charset="utf-8">'
                '<meta http-equiv="refresh" content="0;url=%s">'
                '<title>Redirecting...</title></head>'
                '<body style="background:#0d1117;color:#e6edf3;font-family:monospace;padding:2rem">'
                '<p>Redirecting to <a style="color:#58a6ff" href="%s">%s</a>...</p>'
                '<script>location.replace("%s");</script>'
                '</body></html>' % (esc_html, esc_html, esc_html, esc_js)
            )
            return _http_response("200 OK", "text/html; charset=utf-8", body)

        esc_target = target.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        body = (
            '<!DOCTYPE html><html><head><meta charset="utf-8">'
            '<title>ves-a Search</title></head>'
            '<body style="background:#0d1117;color:#e6edf3;font-family:monospace;padding:2rem">'
            '<p>No shortlink found for <code>/%s</code>.</p>'
            '<p><a style="color:#58a6ff" href="/admin">Manage shortlinks at go/admin</a></p>'
            '</body></html>' % esc_target
        )
        return _http_response("200 OK", "text/html; charset=utf-8", body)

    # Shortlink redirect lookup
    target_url = redirects.get(path)
    if target_url is None and norm_path != path:
        target_url = redirects.get(norm_path)
    if target_url is not None:
        return _http_response("302 Found", extra_headers=("Location: " + target_url,))

    not_found_body = (
        '<!DOCTYPE html><html><body>'
        '<p>Not found: <code>%s</code></p>'
        '<p><a href="/admin">Manage shortlinks at go/admin</a></p>'
        '</body></html>' % norm_path.replace("<", "&lt;").replace(">", "&gt;")
    )
    return _http_response("404 Not Found", "text/html; charset=utf-8", not_found_body)


class _HTTPConn:
    __slots__ = ("sock", "buf", "header_end", "content_length", "resp", "resp_off", "last_ms")

    def __init__(self, sock, now_ms):
        self.sock = sock
        self.buf = bytearray()
        self.header_end = -1
        self.content_length = 0
        self.resp = None
        self.resp_off = 0
        self.last_ms = now_ms


def _parse_content_length(header_bytes):
    text = _safe_decode(header_bytes)
    for line in text.split("\r\n")[1:]:
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        if k.strip().lower() == "content-length":
            try:
                val = int(v.strip())
                return val if val > 0 else 0
            except ValueError:
                return 0
    return 0


class ServerLoop:
    """Single non-blocking poll() loop serving HTTP (:80) and DNS (:53) concurrently."""

    def __init__(
        self,
        dns_server,
        redirects,
        save_fn,
        http_port=80,
        http_bind="0.0.0.0",
        max_http_clients=4,
        http_timeout_ms=3000,
        max_http_bytes=8192,
    ):
        self.dns_server = dns_server
        self.redirects = redirects
        self.save_fn = save_fn
        self.http_port = http_port
        self.http_bind = http_bind
        self.max_http_clients = max_http_clients
        self.http_timeout_ms = http_timeout_ms
        self.max_http_bytes = max_http_bytes

        self.http_sock = None
        self._poll = None
        self._running = False
        # Map poll key (fd on CPython, socket object on MicroPython) -> socket
        self._sock_by_key = {}
        # Map socket -> _HTTPConn
        self._clients = {}
        self._last_gc_ms = _ticks_ms()

    def _poll_key(self, sock):
        # CPython poll() returns int fd; MicroPython poll() returns the socket object.
        if hasattr(sock, "fileno"):
            try:
                return sock.fileno()
            except Exception:
                pass
        return sock

    def _register(self, sock, mask):
        self._poll.register(sock, mask)
        self._sock_by_key[self._poll_key(sock)] = sock
        self._sock_by_key[sock] = sock

    def _modify(self, sock, mask):
        try:
            self._poll.modify(sock, mask)
        except Exception:
            try:
                self._poll.unregister(sock)
            except Exception:
                pass
            self._poll.register(sock, mask)

    def _unregister(self, sock):
        try:
            self._poll.unregister(sock)
        except Exception:
            pass
        self._sock_by_key.pop(self._poll_key(sock), None)
        self._sock_by_key.pop(sock, None)

    def open(self):
        self.dns_server.open()

        self.http_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.http_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.http_sock.bind((self.http_bind, self.http_port))
        self.http_sock.listen(5)
        self.http_sock.setblocking(False)

        self._poll = select.poll()
        self._register(self.dns_server.listen_sock, select.POLLIN)
        self._register(self.dns_server.upstream_sock, select.POLLIN)
        self._register(self.http_sock, select.POLLIN)

    def close(self):
        self._running = False
        for sock in list(self._clients.keys()):
            self._close_client(sock)
        if self.http_sock is not None:
            self._unregister(self.http_sock)
            try:
                self.http_sock.close()
            except OSError:
                pass
            self.http_sock = None
        if self.dns_server is not None:
            for s in (self.dns_server.listen_sock, self.dns_server.upstream_sock):
                if s is not None:
                    self._unregister(s)
            self.dns_server.close()

    def _status_summary(self):
        st = self.dns_server.stats
        return "IP %s | DNS local: %d, cache: %d, fwd: %d, fallback: %d, err: %d" % (
            self.dns_server.local_ip,
            st["local"],
            st["cache"],
            st["forwarded"],
            st["fallbacks"],
            st["errors"],
        )

    def _close_client(self, sock):
        self._clients.pop(sock, None)
        self._unregister(sock)
        try:
            sock.close()
        except OSError:
            pass

    def _accept_http(self, now_ms):
        for _ in range(4):
            try:
                conn, _ = self.http_sock.accept()
            except OSError:
                break

            if len(self._clients) >= self.max_http_clients:
                # Evict oldest idle HTTP client to avoid exhausting Pico lwIP sockets
                oldest_sock = None
                oldest_ms = None
                for s, c in self._clients.items():
                    if oldest_ms is None or _ticks_diff(c.last_ms, oldest_ms) < 0:
                        oldest_ms = c.last_ms
                        oldest_sock = s
                if oldest_sock is not None:
                    self._close_client(oldest_sock)

            conn.setblocking(False)
            self._clients[conn] = _HTTPConn(conn, now_ms)
            self._register(conn, select.POLLIN)

    def _read_http(self, sock, now_ms):
        client = self._clients.get(sock)
        if client is None or client.resp is not None:
            return

        try:
            chunk = sock.recv(1024)
        except OSError as exc:
            if not _is_again(exc):
                self._close_client(sock)
            return

        if not chunk:
            self._close_client(sock)
            return

        client.last_ms = now_ms
        client.buf.extend(chunk)
        if len(client.buf) > self.max_http_bytes:
            client.resp = _http_response("413 Payload Too Large", "text/plain", "Request too large")
            self._modify(sock, select.POLLOUT)
            return

        if client.header_end < 0:
            idx = client.buf.find(b"\r\n\r\n")
            if idx >= 0:
                client.header_end = idx
                client.content_length = _parse_content_length(bytes(client.buf[:idx]))

        if client.header_end >= 0:
            needed = client.header_end + 4 + client.content_length
            if len(client.buf) >= needed:
                req_bytes = bytes(client.buf[:needed])
                client.buf = bytearray()
                client.resp = handle_http_request(
                    req_bytes,
                    self.redirects,
                    self.save_fn,
                    status_fn=self._status_summary,
                )
                self._modify(sock, select.POLLOUT)
                # Try sending immediately to cut a poll round-trip
                self._write_http(sock, now_ms)

    def _write_http(self, sock, now_ms):
        client = self._clients.get(sock)
        if client is None or client.resp is None:
            return

        try:
            sent = sock.send(memoryview(client.resp)[client.resp_off:])
        except OSError as exc:
            if not _is_again(exc):
                self._close_client(sock)
            return

        if not sent:
            return

        client.last_ms = now_ms
        client.resp_off += sent
        if client.resp_off >= len(client.resp):
            self._close_client(sock)

    def _expire_http_clients(self, now_ms):
        if not self._clients:
            return
        stale = [
            s for s, c in self._clients.items()
            if _ticks_diff(now_ms, c.last_ms) >= self.http_timeout_ms
        ]
        for s in stale:
            self._close_client(s)

    def step(self, timeout_ms=200):
        """Run one poll iteration. Useful for both production loop and tests."""
        events = self._poll.poll(timeout_ms)
        now_ms = _ticks_ms()

        for key, ev in events:
            sock = self._sock_by_key.get(key)
            if sock is None:
                continue

            if sock is self.dns_server.listen_sock:
                if ev & select.POLLIN:
                    self.dns_server.handle_client_readable()
            elif sock is self.dns_server.upstream_sock:
                if ev & select.POLLIN:
                    self.dns_server.handle_upstream_readable()
            elif sock is self.http_sock:
                if ev & select.POLLIN:
                    self._accept_http(now_ms)
            else:
                if ev & (select.POLLERR | select.POLLHUP):
                    self._close_client(sock)
                elif ev & select.POLLOUT:
                    self._write_http(sock, now_ms)
                elif ev & select.POLLIN:
                    self._read_http(sock, now_ms)

        self.dns_server.check_timeouts(now_ms)
        self._expire_http_clients(now_ms)

        # Gentle periodic GC to avoid heap fragmentation on Pico W
        if not self._clients and _ticks_diff(now_ms, self._last_gc_ms) >= 5000:
            gc.collect()
            self._last_gc_ms = now_ms

    def serve_forever(self, poll_timeout_ms=200, tick_hook=None):
        self._running = True
        while self._running:
            try:
                self.step(poll_timeout_ms)
            except KeyboardInterrupt:
                raise
            except MemoryError:
                # Shed DNS cache and recover instead of crashing out of the server loop
                self.dns_server._cache.clear()
                self.dns_server.stats["errors"] += 1
                gc.collect()
                print("Recovered from MemoryError (cleared DNS cache)")
            except Exception as exc:
                self.dns_server.stats["errors"] += 1
                if hasattr(sys, "print_exception"):
                    sys.print_exception(exc)
                else:
                    print("Loop error:", repr(exc))
                gc.collect()
            if tick_hook is not None:
                tick_hook()
