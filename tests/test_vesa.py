import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dns import DNSServer, QTYPE_A, extract_cache_meta, parse_question
from http_app import ServerLoop, handle_http_request, load_redirects, save_redirects


def build_dns_query(name, qtype=1, qclass=1, txid=0x1234, rd=1, edns=False):
    flags = 0x0100 if rd else 0x0000
    arcount = 1 if edns else 0
    header = struct.pack("!HHHHHH", txid, flags, 1, 0, 0, arcount)
    qname = b""
    for label in name.split("."):
        b = label.encode("ascii")
        qname += bytes([len(b)]) + b
    qname += b"\x00"
    question = qname + struct.pack("!HH", qtype, qclass)
    extra = b""
    if edns:
        # OPT pseudo-RR: root name(0), type=41, UDP payload=1232, ext_rcode/flags=0, rdlen=0
        extra = b"\x00" + struct.pack("!HHIH", 41, 1232, 0, 0)
    return header + question + extra


def build_dns_a_response(query_pkt, ip_str, ttl=120, include_edns=False):
    txid, req_flags, _, _, _, qend, _ = parse_question(query_pkt)
    resp_flags = 0x8180 | (req_flags & 0x0100)
    arcount = 1 if include_edns else 0
    header = struct.pack("!HHHHHH", txid, resp_flags, 1, 1, 0, arcount)
    ip_bytes = bytes(int(p) for p in ip_str.split("."))
    answer = b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, ttl, 4) + ip_bytes
    extra = b""
    if include_edns:
        extra = b"\x00" + struct.pack("!HHIH", 41, 1232, 0, 0)
    return header + query_pkt[12:qend] + answer + extra


def parse_a_response(resp_pkt):
    txid, flags, qdcount, ancount, _, _ = struct.unpack_from("!HHHHHH", resp_pkt, 0)
    rcode = flags & 0x000F
    if ancount == 0:
        return txid, flags, rcode, None, None
    # Skip question
    pos = 12
    while resp_pkt[pos] != 0:
        pos += 1 + resp_pkt[pos]
    pos += 1 + 4
    # Skip compressed name pointer
    assert resp_pkt[pos] == 0xC0
    pos += 2
    rtype, rclass, ttl, rdlen = struct.unpack_from("!HHIH", resp_pkt, pos)
    pos += 10
    assert rtype == 1 and rclass == 1 and rdlen == 4
    ip = ".".join(str(b) for b in resp_pkt[pos:pos + 4])
    return txid, flags, rcode, ip, ttl


class TestDNSLogic(unittest.TestCase):
    def test_parse_and_local_matching(self):
        srv = DNSServer(local_ip="192.168.1.42")
        self.assertTrue(srv.is_local_domain(["go"]))
        self.assertTrue(srv.is_local_domain(["go", "lan"]))
        self.assertTrue(srv.is_local_domain(["go", "home", "arpa"]))
        self.assertTrue(srv.is_local_domain(["ves"]))
        self.assertTrue(srv.is_local_domain(["ves", "lan"]))
        self.assertFalse(srv.is_local_domain(["go", "com"]))
        self.assertFalse(srv.is_local_domain(["ves", "com"]))
        self.assertFalse(srv.is_local_domain(["google", "com"]))

    def test_local_a_and_nodata_responses(self):
        srv = DNSServer(local_ip="192.168.1.42", local_ttl=60)
        q_a = build_dns_query("GO", qtype=1, txid=0xBEEF)
        parsed = parse_question(q_a)
        resp_a = srv.build_local_response(q_a, parsed[0], parsed[1], parsed[3], parsed[4], parsed[5])
        txid, flags, rcode, ip, ttl = parse_a_response(resp_a)
        self.assertEqual(txid, 0xBEEF)
        self.assertEqual(rcode, 0)
        self.assertTrue(flags & 0x0400)  # AA bit
        self.assertEqual(ip, "192.168.1.42")
        self.assertEqual(ttl, 60)

        # AAAA and HTTPS (65) should return NOERROR with 0 answers (NODATA)
        for qt in (28, 65):
            q = build_dns_query("go", qtype=qt, txid=0xCAFE)
            p = parse_question(q)
            resp = srv.build_local_response(q, p[0], p[1], p[3], p[4], p[5])
            txid, flags, rcode, ip, ttl = parse_a_response(resp)
            self.assertEqual(txid, 0xCAFE)
            self.assertEqual(rcode, 0)
            self.assertIsNone(ip)

    def test_extract_cache_meta_skips_edns_opt(self):
        q = build_dns_query("example.com", qtype=1, txid=0x1111, edns=True)
        resp = build_dns_a_response(q, "93.184.216.34", ttl=90, include_edns=True)
        meta = extract_cache_meta(resp)
        self.assertIsNotNone(meta)
        min_ttl, offsets = meta
        self.assertEqual(min_ttl, 90)
        self.assertEqual(len(offsets), 1)
        self.assertEqual(struct.unpack_from("!I", resp, offsets[0])[0], 90)


class TestHTTPApp(unittest.TestCase):
    def test_admin_save_redirect_and_multi_delete(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "redirects.txt")
            redirects = {"/twi": "https://twitter.com", "/yt": "https://youtube.com"}
            save_redirects(redirects, path)
            loaded = load_redirects(path)
            self.assertEqual(loaded, redirects)

            # GET / -> 302 to /admin
            resp = handle_http_request(b"GET / HTTP/1.1\r\nHost: go\r\n\r\n", loaded, lambda r: save_redirects(r, path))
            self.assertIn(b"302 Found", resp)
            self.assertIn(b"Location: /admin", resp)

            # GET /settings -> 302 to /admin
            resp = handle_http_request(b"GET /settings HTTP/1.1\r\nHost: go\r\n\r\n", loaded, lambda r: save_redirects(r, path))
            self.assertIn(b"302 Found", resp)
            self.assertIn(b"Location: /admin", resp)

            # GET /admin -> 200 HTML with Quick Website Search form & OpenSearch link
            resp = handle_http_request(
                b"GET /admin HTTP/1.1\r\nHost: go\r\n\r\n",
                loaded,
                lambda r: save_redirects(r, path),
                status_fn=lambda: "IP 192.168.1.42 | DNS ok",
            )
            self.assertIn(b"200 OK", resp)
            self.assertIn(b'action="/admin"', resp)
            self.assertIn(b'action="/q"', resp)
            self.assertIn(b'rel="search"', resp)
            self.assertIn(b"IP 192.168.1.42 | DNS ok", resp)

            # GET /redirect_search.xml uses request Host header
            resp = handle_http_request(b"GET /redirect_search.xml HTTP/1.1\r\nHost: go.lan\r\n\r\n", loaded, lambda r: save_redirects(r, path))
            self.assertIn(b"200 OK", resp)
            self.assertIn(b"http://go.lan/q?to={searchTerms}", resp)

            # GET /q?to=yt -> 200 OK with immediate client redirect (so Safari registers QWS)
            resp = handle_http_request(b"GET /q?to=yt HTTP/1.1\r\nHost: go\r\n\r\n", loaded, lambda r: save_redirects(r, path))
            self.assertIn(b"200 OK", resp)
            self.assertIn(b'location.replace("https://youtube.com")', resp)

            resp = handle_http_request(b"GET /q?to=admin HTTP/1.1\r\nHost: go\r\n\r\n", loaded, lambda r: save_redirects(r, path))
            self.assertIn(b"200 OK", resp)
            self.assertIn(b'location.replace("/admin")', resp)

            resp = handle_http_request(b"GET /q?to=nope HTTP/1.1\r\nHost: go\r\n\r\n", loaded, lambda r: save_redirects(r, path))
            self.assertIn(b"200 OK", resp)
            self.assertIn(b"No shortlink found", resp)

            # POST /admin save: add new link with query params, ignore blank row and reserved /admin
            body = (
                "action=save"
                "&path_0=twi&url_0=https%3A%2F%2Fx.com"
                "&path_1=yt&url_1=https%3A%2F%2Fyoutube.com%2Fwatch%3Fv%3D1%26t%3D2"
                "&path_2=docs&url_2=https%3A%2F%2Fdocs.python.org"
                "&path_3=admin&url_3=https%3A%2F%2Fevil.example"
                "&path_4=&url_4="
            ).encode("utf-8")
            req = (
                b"POST /admin HTTP/1.1\r\nHost: go\r\n"
                + ("Content-Length: %d\r\n\r\n" % len(body)).encode("ascii")
                + body
            )
            resp = handle_http_request(req, loaded, lambda r: save_redirects(r, path))
            self.assertIn(b"303 See Other", resp)
            self.assertEqual(loaded["/twi"], "https://x.com")
            self.assertEqual(loaded["/yt"], "https://youtube.com/watch?v=1&t=2")
            self.assertEqual(loaded["/docs"], "https://docs.python.org")
            self.assertNotIn("/admin", loaded)

            # GET /docs and /docs/ -> 302
            resp = handle_http_request(b"GET /docs/ HTTP/1.1\r\nHost: go\r\n\r\n", loaded, lambda r: save_redirects(r, path))
            self.assertIn(b"302 Found", resp)
            self.assertIn(b"Location: https://docs.python.org", resp)

            # POST /admin delete multiple entries at once
            del_body = b"action=delete&delete=twi&delete=docs"
            del_req = (
                b"POST /admin HTTP/1.1\r\nHost: go\r\n"
                + ("Content-Length: %d\r\n\r\n" % len(del_body)).encode("ascii")
                + del_body
            )
            resp = handle_http_request(del_req, loaded, lambda r: save_redirects(r, path))
            self.assertIn(b"303 See Other", resp)
            self.assertEqual(list(loaded.keys()), ["/yt"])
            self.assertEqual(load_redirects(path), {"/yt": "https://youtube.com/watch?v=1&t=2"})


class TestEndToEndServerLoop(unittest.TestCase):
    def test_live_dns_passthrough_cache_failover_and_http(self):
        # Two mock UDP upstream DNS servers on loopback
        up1 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        up1.bind(("127.0.0.1", 0))
        up1_addr = up1.getsockname()
        up1.settimeout(0.05)

        up2 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        up2.bind(("127.0.0.1", 0))
        up2_addr = up2.getsockname()
        up2.settimeout(0.05)

        stop_ev = threading.Event()
        up1_queries = []
        up2_queries = []
        drop_up1_for = {"failover.example"}

        def upstream_worker():
            while not stop_ev.is_set():
                for sock, log, drop_set, ip in (
                    (up1, up1_queries, drop_up1_for, "1.2.3.4"),
                    (up2, up2_queries, set(), "5.6.7.8"),
                ):
                    try:
                        data, addr = sock.recvfrom(512)
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    qname = ".".join(parse_question(data)[2])
                    log.append(qname)
                    if qname in drop_set:
                        continue
                    sock.sendto(build_dns_a_response(data, ip, ttl=120), addr)

        t_up = threading.Thread(target=upstream_worker, daemon=True)
        t_up.start()

        # Find free ports for our DNS and HTTP servers
        dns_srv = DNSServer(
            local_ip="192.168.1.99",
            upstreams=(up1_addr, up2_addr),
            port=0,
            bind_host="127.0.0.1",
            upstream_timeout_ms=150,
        )
        redirects = {"/gh": "https://github.com"}
        loop = ServerLoop(
            dns_server=dns_srv,
            redirects=redirects,
            save_fn=lambda r: None,
            http_port=0,
            http_bind="127.0.0.1",
        )
        loop.open()
        dns_addr = dns_srv.listen_sock.getsockname()
        http_addr = loop.http_sock.getsockname()

        t_srv = threading.Thread(target=loop.serve_forever, kwargs={"poll_timeout_ms": 20}, daemon=True)
        t_srv.start()

        cli = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        cli.settimeout(2.0)

        try:
            # 1. Bare `go` resolves locally
            cli.sendto(build_dns_query("go", qtype=1, txid=0x0001), dns_addr)
            data, _ = cli.recvfrom(512)
            txid, _, rcode, ip, ttl = parse_a_response(data)
            self.assertEqual((txid, rcode, ip, ttl), (0x0001, 0, "192.168.1.99", 60))

            # 2. `go` AAAA returns NODATA without hitting upstream
            cli.sendto(build_dns_query("go", qtype=28, txid=0x0002), dns_addr)
            data, _ = cli.recvfrom(512)
            txid, _, rcode, ip, _ = parse_a_response(data)
            self.assertEqual((txid, rcode, ip), (0x0002, 0, None))
            self.assertEqual(len(up1_queries), 0)

            # 3. External domain forwarded to primary upstream, then served from cache
            cli.sendto(build_dns_query("example.org", qtype=1, txid=0x0003), dns_addr)
            data, _ = cli.recvfrom(512)
            txid, _, rcode, ip, _ = parse_a_response(data)
            self.assertEqual((txid, rcode, ip), (0x0003, 0, "1.2.3.4"))
            self.assertEqual(up1_queries.count("example.org"), 1)

            cli.sendto(build_dns_query("example.org", qtype=1, txid=0x0004), dns_addr)
            data, _ = cli.recvfrom(512)
            txid, _, rcode, ip, _ = parse_a_response(data)
            self.assertEqual((txid, rcode, ip), (0x0004, 0, "1.2.3.4"))
            self.assertEqual(up1_queries.count("example.org"), 1)  # served from cache!
            self.assertEqual(dns_srv.stats["cache"], 1)

            # 4. Failover when primary upstream drops packet -> secondary answers
            cli.sendto(build_dns_query("failover.example", qtype=1, txid=0x0005), dns_addr)
            data, _ = cli.recvfrom(512)
            txid, _, rcode, ip, _ = parse_a_response(data)
            self.assertEqual((txid, rcode, ip), (0x0005, 0, "5.6.7.8"))
            self.assertEqual(dns_srv.stats["fallbacks"], 1)

            # 5. Concurrent HTTP redirect & /admin UI
            with socket.create_connection(http_addr, timeout=2.0) as hc:
                hc.sendall(b"GET /gh HTTP/1.1\r\nHost: go\r\n\r\n")
                resp = b""
                while True:
                    chunk = hc.recv(4096)
                    if not chunk:
                        break
                    resp += chunk
            self.assertIn(b"302 Found", resp)
            self.assertIn(b"Location: https://github.com", resp)

            with socket.create_connection(http_addr, timeout=2.0) as hc:
                hc.sendall(b"GET /admin HTTP/1.1\r\nHost: go\r\n\r\n")
                resp = b""
                while True:
                    chunk = hc.recv(4096)
                    if not chunk:
                        break
                    resp += chunk
            self.assertIn(b"200 OK", resp)
            self.assertIn(b"go/admin", resp)
            self.assertIn(b"local: 2, cache: 1", resp)
        finally:
            cli.close()
            loop._running = False
            t_srv.join(timeout=1.0)
            loop.close()
            stop_ev.set()
            t_up.join(timeout=1.0)
            up1.close()
            up2.close()


if __name__ == "__main__":
    unittest.main()
