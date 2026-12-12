import socket
import struct
import time

try:
    _ticks_ms = time.ticks_ms
    _ticks_diff = time.ticks_diff
except AttributeError:
    def _ticks_ms():
        return int(time.monotonic() * 1000)

    def _ticks_diff(a, b):
        return a - b


DEFAULT_UPSTREAMS = (("1.1.1.1", 53), ("8.8.8.8", 53))
DEFAULT_LOCAL_HOSTS = ("go", "ves")
DEFAULT_LOCAL_SUFFIXES = ("lan", "home", "home.arpa", "local", "localdomain", "sunrise.box")

QTYPE_A = 1
QTYPE_OPT = 41
QTYPE_ANY = 255
QCLASS_IN = 1
QCLASS_ANY = 255


def _ip_to_bytes(ip_str):
    parts = ip_str.split(".")
    if len(parts) != 4:
        raise ValueError("Invalid IPv4 address: %s" % ip_str)
    return bytes(int(p) for p in parts)


def _skip_name(buf, offset):
    """Advance past a DNS name (handling compression pointers). Returns new offset or -1."""
    length = len(buf)
    steps = 0
    while offset < length and steps < 128:
        steps += 1
        label_len = buf[offset]
        if label_len == 0:
            return offset + 1
        if (label_len & 0xC0) == 0xC0:
            if offset + 2 > length:
                return -1
            return offset + 2
        if label_len & 0xC0:
            return -1
        offset += 1 + label_len
        if offset > length:
            return -1
    return -1


def parse_question(packet):
    """Parse header + first question of a DNS query packet.

    Returns (txid, flags, labels, qtype, qclass, qend, arcount) or None if malformed.
    """
    length = len(packet)
    if length < 12:
        return None

    txid, flags, qdcount, _, _, arcount = struct.unpack_from("!HHHHHH", packet, 0)
    # Must be a query (QR=0) with at least one question
    if (flags & 0x8000) or qdcount < 1:
        return None

    labels = []
    offset = 12
    jumped = False
    qname_end = -1
    jumps = 0

    while True:
        if offset >= length:
            return None
        label_len = packet[offset]
        if label_len == 0:
            if not jumped:
                qname_end = offset + 1
            break
        if (label_len & 0xC0) == 0xC0:
            if offset + 2 > length:
                return None
            if not jumped:
                qname_end = offset + 2
                jumped = True
            ptr = ((label_len & 0x3F) << 8) | packet[offset + 1]
            if ptr >= length:
                return None
            offset = ptr
            jumps += 1
            if jumps > 8:
                return None
        elif label_len & 0xC0:
            return None
        else:
            offset += 1
            end = offset + label_len
            if end > length:
                return None
            try:
                labels.append(packet[offset:end].decode("ascii").lower())
            except UnicodeError:
                return None
            offset = end
            if len(labels) > 64:
                return None

    if qname_end < 0 or qname_end + 4 > length:
        return None

    qtype, qclass = struct.unpack_from("!HH", packet, qname_end)
    qend = qname_end + 4
    return txid, flags, labels, qtype, qclass, qend, arcount


def extract_cache_meta(packet):
    """Validate a DNS response for caching and extract (min_ttl, ttl_offsets).

    Returns None if the response should not be cached.
    """
    length = len(packet)
    if length < 12 or length > 512:
        return None

    _, flags, qdcount, ancount, nscount, arcount = struct.unpack_from("!HHHHHH", packet, 0)
    # Cache only complete (TC=0), NOERROR (RCODE=0) responses (QR=1) with >=1 answer
    if not (flags & 0x8000):
        return None
    if flags & 0x0200:  # Truncated
        return None
    if (flags & 0x000F) != 0:  # Non-NOERROR
        return None
    if qdcount != 1 or ancount < 1:
        return None

    pos = _skip_name(packet, 12)
    if pos < 0 or pos + 4 > length:
        return None
    pos += 4  # qtype + qclass

    total_rrs = ancount + nscount + arcount
    ttl_offsets = []
    min_ttl = None

    for _ in range(total_rrs):
        pos = _skip_name(packet, pos)
        if pos < 0 or pos + 10 > length:
            return None
        rtype, _, ttl, rdlength = struct.unpack_from("!HHIH", packet, pos)
        ttl_off = pos + 4
        pos += 10 + rdlength
        if pos > length:
            return None
        if rtype == QTYPE_OPT:
            continue
        ttl_offsets.append(ttl_off)
        if min_ttl is None or ttl < min_ttl:
            min_ttl = ttl

    if min_ttl is None or min_ttl < 5:
        return None

    return min_ttl, ttl_offsets


class DNSServer:
    """Non-blocking split-horizon DNS passthrough with a small TTL cache.

    Resolves `local_host` (e.g. `go`, plus optional local search suffixes) directly
    to `local_ip`, and forwards all other queries to upstream resolvers with failover.
    """

    def __init__(
        self,
        local_ip,
        local_host=None,
        local_hosts=DEFAULT_LOCAL_HOSTS,
        local_suffixes=DEFAULT_LOCAL_SUFFIXES,
        upstreams=DEFAULT_UPSTREAMS,
        local_ttl=60,
        port=53,
        bind_host="0.0.0.0",
        upstream_timeout_ms=1200,
        max_pending=32,
        cache_max_entries=64,
        max_cache_ttl=300,
    ):
        if local_host is not None:
            self.local_hosts = (local_host.lower(),)
        else:
            self.local_hosts = tuple(h.lower() for h in local_hosts)
        self.local_host = self.local_hosts[0]
        self.local_suffixes = tuple(s.lower().strip(".") for s in local_suffixes)
        self.upstreams = tuple(upstreams)
        self._upstream_set = set(self.upstreams)
        self.local_ttl = local_ttl
        self.port = port
        self.bind_host = bind_host
        self.upstream_timeout_ms = upstream_timeout_ms
        self.max_pending = max_pending
        self.cache_max_entries = cache_max_entries
        self.max_cache_ttl = max_cache_ttl

        self._ip_bytes = _ip_to_bytes(local_ip)
        self.local_ip = local_ip

        self._next_txid = 1
        # up_txid -> [client_addr, orig_txid, packet, sent_ms, upstream_idx, cache_key]
        self._pending = {}
        # cache_key -> (packet_bytes, stored_ms, cache_ttl, ttl_offsets)
        self._cache = {}

        self.stats = {
            "local": 0,
            "cache": 0,
            "forwarded": 0,
            "fallbacks": 0,
            "errors": 0,
        }

        self.listen_sock = None
        self.upstream_sock = None

    def set_local_ip(self, ip_str):
        self._ip_bytes = _ip_to_bytes(ip_str)
        self.local_ip = ip_str

    def open(self):
        self.listen_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.listen_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listen_sock.bind((self.bind_host, self.port))
        self.listen_sock.setblocking(False)

        self.upstream_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.upstream_sock.bind(("0.0.0.0", 0))
        self.upstream_sock.setblocking(False)

    def close(self):
        for attr in ("listen_sock", "upstream_sock"):
            sock = getattr(self, attr)
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
                setattr(self, attr, None)

    def is_local_domain(self, labels):
        if not labels or labels[0] not in self.local_hosts:
            return False
        if len(labels) == 1:
            return True
        suffix = ".".join(labels[1:])
        return suffix in self.local_suffixes

    def build_local_response(self, packet, txid, req_flags, qtype, qclass, qend):
        # QR=1, AA=1, RA=1, preserve RD, RCODE=0 (NOERROR)
        resp_flags = 0x8480 | (req_flags & 0x0100)
        question = packet[12:qend]

        if qtype in (QTYPE_A, QTYPE_ANY) and qclass in (QCLASS_IN, QCLASS_ANY):
            header = struct.pack("!HHHHHH", txid, resp_flags, 1, 1, 0, 0)
            answer = (
                b"\xc0\x0c"
                + struct.pack("!HHIH", QTYPE_A, QCLASS_IN, self.local_ttl, 4)
                + self._ip_bytes
            )
            return header + question + answer

        # NODATA (NOERROR, 0 answers) for AAAA, HTTPS (type 65), etc.
        header = struct.pack("!HHHHHH", txid, resp_flags, 1, 0, 0, 0)
        return header + question

    def build_servfail(self, packet, txid):
        if len(packet) < 12:
            return None
        _, req_flags, qdcount, _, _, _ = struct.unpack_from("!HHHHHH", packet, 0)
        resp_flags = 0x8082 | (req_flags & 0x0100)  # QR=1, RA=1, RCODE=2 (SERVFAIL)
        # Preserve only the header + question if single question, else header only
        parsed = parse_question(packet)
        if parsed is not None and qdcount == 1:
            qend = parsed[5]
            return struct.pack("!HHHHHH", txid, resp_flags, 1, 0, 0, 0) + packet[12:qend]
        return struct.pack("!HHHHHH", txid, resp_flags, 0, 0, 0, 0)

    def _cache_get(self, key, orig_txid, now_ms):
        entry = self._cache.get(key)
        if entry is None:
            return None

        pkt, stored_ms, cache_ttl, ttl_offsets = entry
        elapsed_s = _ticks_diff(now_ms, stored_ms) // 1000
        if elapsed_s < 0 or elapsed_s >= cache_ttl:
            del self._cache[key]
            return None

        out = bytearray(pkt)
        struct.pack_into("!H", out, 0, orig_txid)
        if elapsed_s > 0:
            for off in ttl_offsets:
                orig_ttl = struct.unpack_from("!I", out, off)[0]
                new_ttl = orig_ttl - elapsed_s
                if new_ttl < 1:
                    new_ttl = 1
                struct.pack_into("!I", out, off, new_ttl)
        return out

    def _cache_put(self, key, packet, now_ms):
        if self.cache_max_entries <= 0:
            return
        meta = extract_cache_meta(packet)
        if meta is None:
            return
        min_ttl, ttl_offsets = meta
        cache_ttl = min(min_ttl, self.max_cache_ttl)

        if len(self._cache) >= self.cache_max_entries and key not in self._cache:
            # First prune expired entries
            expired = []
            for k, v in self._cache.items():
                age_s = _ticks_diff(now_ms, v[1]) // 1000
                if age_s < 0 or age_s >= v[2]:
                    expired.append(k)
            for k in expired:
                del self._cache[k]
            # If still full, evict oldest
            while len(self._cache) >= self.cache_max_entries:
                oldest_key = next(iter(self._cache))
                del self._cache[oldest_key]

        self._cache[key] = (bytes(packet), now_ms, cache_ttl, ttl_offsets)

    def _alloc_txid(self):
        for _ in range(64):
            txid = self._next_txid
            self._next_txid = (txid % 65535) + 1
            if txid not in self._pending:
                return txid
        return self._next_txid

    def _forward_query(self, packet, client_addr, orig_txid, cache_key, now_ms):
        if not self.upstreams:
            return

        if len(self._pending) >= self.max_pending:
            # Drop oldest in-flight query to keep memory bounded
            oldest = next(iter(self._pending))
            del self._pending[oldest]

        up_txid = self._alloc_txid()
        out_pkt = struct.pack("!H", up_txid) + packet[2:]
        try:
            self.upstream_sock.sendto(out_pkt, self.upstreams[0])
        except OSError:
            self.stats["errors"] += 1
            return

        self._pending[up_txid] = [client_addr, orig_txid, packet, now_ms, 0, cache_key]
        self.stats["forwarded"] += 1

    def handle_query(self, packet, client_addr, now_ms=None):
        """Process a single incoming DNS query packet."""
        if now_ms is None:
            now_ms = _ticks_ms()

        parsed = parse_question(packet)
        if parsed is None:
            return

        txid, flags, labels, qtype, qclass, qend, arcount = parsed

        # Local split-horizon match (e.g. `go`, `go.lan`, etc.)
        if self.is_local_domain(labels):
            resp = self.build_local_response(packet, txid, flags, qtype, qclass, qend)
            self.stats["local"] += 1
            try:
                self.listen_sock.sendto(resp, client_addr)
            except OSError:
                self.stats["errors"] += 1
            return

        # Cache lookup for standard recursive single-question queries
        cache_key = None
        opcode = (flags >> 11) & 0x0F
        qdcount = struct.unpack_from("!H", packet, 4)[0]
        if opcode == 0 and qdcount == 1 and (flags & 0x0100):
            cache_key = (".".join(labels), qtype, qclass, arcount > 0)
            cached = self._cache_get(cache_key, txid, now_ms)
            if cached is not None:
                self.stats["cache"] += 1
                try:
                    self.listen_sock.sendto(cached, client_addr)
                except OSError:
                    self.stats["errors"] += 1
                return

        self._forward_query(packet, client_addr, txid, cache_key, now_ms)

    def handle_client_readable(self, max_packets=16):
        # Drain lwIP's small UDP RX mailbox into Python first so bursts don't overflow it
        queued = []
        for _ in range(max_packets):
            try:
                data, addr = self.listen_sock.recvfrom(1280)
            except OSError:
                break
            if data:
                queued.append((data, addr))
        if not queued:
            return
        now_ms = _ticks_ms()
        for data, addr in queued:
            self.handle_query(data, addr, now_ms)

    def handle_upstream_readable(self, max_packets=16):
        queued = []
        for _ in range(max_packets):
            try:
                data, addr = self.upstream_sock.recvfrom(1280)
            except OSError:
                break
            if data and len(data) >= 12 and addr in self._upstream_set:
                queued.append(data)
        if not queued:
            return
        now_ms = _ticks_ms()
        for data in queued:
            up_txid = struct.unpack_from("!H", data, 0)[0]
            entry = self._pending.pop(up_txid, None)
            if entry is None:
                continue

            client_addr, orig_txid, _, _, _, cache_key = entry
            if cache_key is not None:
                self._cache_put(cache_key, data, now_ms)

            reply = struct.pack("!H", orig_txid) + data[2:]
            try:
                self.listen_sock.sendto(reply, client_addr)
            except OSError:
                self.stats["errors"] += 1

    def check_timeouts(self, now_ms=None):
        if not self._pending:
            return
        if now_ms is None:
            now_ms = _ticks_ms()

        to_delete = []
        for up_txid, entry in self._pending.items():
            elapsed = _ticks_diff(now_ms, entry[3])
            if elapsed < self.upstream_timeout_ms:
                continue

            next_idx = entry[4] + 1
            if next_idx < len(self.upstreams):
                # Fail over to the next upstream resolver (e.g. 1.1.1.1 -> 8.8.8.8)
                entry[4] = next_idx
                entry[3] = now_ms
                out_pkt = struct.pack("!H", up_txid) + entry[2][2:]
                try:
                    self.upstream_sock.sendto(out_pkt, self.upstreams[next_idx])
                    self.stats["fallbacks"] += 1
                except OSError:
                    self.stats["errors"] += 1
                    to_delete.append(up_txid)
            else:
                # All upstreams timed out; send SERVFAIL so client doesn't stall
                to_delete.append(up_txid)
                sf = self.build_servfail(entry[2], entry[1])
                if sf is not None:
                    try:
                        self.listen_sock.sendto(sf, entry[0])
                    except OSError:
                        self.stats["errors"] += 1

        for up_txid in to_delete:
            self._pending.pop(up_txid, None)
