#!/usr/bin/env python3
"""3-node TiKV RawKV E7 ingest + prune vs full scan (Sheet2 windows)."""
import csv, json, os, socket, struct, sys, threading, time, urllib.request
from pathlib import Path

PD = os.environ.get("PD", "http://127.0.0.1:2379")
DATA = Path(os.environ.get("E7_DATA", "data"))
META = DATA / "segments_meta.csv"
OUT = Path("outputs/sheet2_e7_tikv3.json")
BUCKET = 3600
MAX_ROWS = int(os.environ.get("E7_MAX_ROWS", "8000"))
MAX_WINDOWS = int(os.environ.get("E7_MAX_WINDOWS", "8"))
SPANS = ["5min", "10min", "30min", "1h", "6h", "12h", "24h"]


def be_u32(v):
    return struct.pack(">I", v & 0xFFFFFFFF)


def be_u64(v):
    return struct.pack(">Q", v & 0xFFFFFFFFFFFFFFFF)


def be_u16(v):
    return struct.pack(">H", v & 0xFFFF)


def morton_z(lon, lat):
    import math
    flon = struct.unpack("I", struct.pack("f", float(lon)))[0]
    flat = struct.unpack("I", struct.pack("f", float(lat)))[0]
    code = 0
    for i in range(31, -1, -1):
        code = (code << 2) | (((flon >> i) & 1) << 1) | ((flat >> i) & 1)
    return code


def e7_key(bucket_id, zorder, vehicle_id, segment_seq, chunk_seq):
    return (
        bytes([0xE7])
        + be_u32(bucket_id)
        + be_u64(zorder)
        + be_u64(vehicle_id)
        + be_u32(segment_seq)
        + be_u16(chunk_seq)
    )


def v2_value(t0, t1, xmin, ymin, xmax, ymax, n, lon, lat, points=None):
    """Seg2: magic + header + packed (unix_s, lon, lat) points.

    If points is None, keep a single placeholder at (lon, lat) — old meta-only ingest.
    """
    if points is None:
        pts = ((int(t0), float(lon), float(lat)),)
    else:
        pts = points
    magic = struct.pack("<I", 0x32676553)  # Seg2
    head = struct.pack(
        "<IIffffI",
        int(t0),
        int(t1),
        float(xmin),
        float(ymin),
        float(xmax),
        float(ymax),
        len(pts),
    )
    chunks = [magic, head]
    for pt in pts:
        chunks.append(struct.pack("<Iff", int(pt[0]), float(pt[1]), float(pt[2])))
    return b"".join(chunks)


def enc_varint(n):
    out = bytearray()
    while n > 0x7F:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


def pb_field(fn, wt, payload):
    return enc_varint((fn << 3) | wt) + payload


def pb_bytes(fn, b):
    b = b if isinstance(b, (bytes, bytearray)) else b.encode()
    return pb_field(fn, 2, enc_varint(len(b)) + b)


def pb_str(fn, s):
    return pb_bytes(fn, s.encode())


def pb_u64(fn, v):
    return pb_field(fn, 0, enc_varint(int(v)))


def pb_u32(fn, v):
    return pb_u64(fn, v)


def pb_bool(fn, v):
    return pb_u64(fn, 1 if v else 0)


def pb_msg(fn, inner):
    return pb_bytes(fn, inner)


def pd_json(path):
    url = PD.rstrip("/") + path
    with urllib.request.urlopen(url, timeout=15) as r:
        return json.loads(r.read().decode())


def encode_bytes(data: bytes) -> bytes:
    """TiKV memcomparable bytes codec (PD region keys)."""
    out = bytearray()
    i = 0
    n = len(data)
    while True:
        remain = n - i
        if remain >= 8:
            out += data[i : i + 8]
            out.append(0xFF)
            i += 8
            continue
        out += data[i:]
        pad = 8 - remain
        out += b"\x00" * pad
        out.append(0xFF - pad)
        return bytes(out)


def data_key(user_key: bytes) -> bytes:
    return b"z" + user_key


def pd_regions():
    return pd_json("/pd/api/v1/regions").get("regions") or []


def _hexb(s):
    if not s:
        return b""
    return bytes.fromhex(s)


def region_contains_encoded(rg, enc: bytes) -> bool:
    s = _hexb(rg.get("start_key") or "")
    e = _hexb(rg.get("end_key") or "")
    if s and enc < s:
        return False
    if e and enc >= e:
        return False
    return True


def region_for_key(key: bytes):
    enc = encode_bytes(data_key(key))
    for rg in pd_regions():
        if region_contains_encoded(rg, enc):
            return rg
    # last resort: PD API with encoded hex
    j = pd_json("/pd/api/v1/region/key/" + enc.hex())
    return j.get("region") or j


def leader_peer(region):
    leader = region.get("leader") or {}
    if leader:
        return leader
    peers = region.get("peers") or []
    return peers[0]


_store_cache = {}
_store_lock = threading.Lock()


def store_addr(store_id):
    with _store_lock:
        cached = _store_cache.get(store_id)
    if cached:
        return cached
    j = pd_json("/pd/api/v1/store/%s" % store_id)
    st = j.get("store") or j
    addr = st.get("address") or st.get("addr")
    if not addr:
        raise RuntimeError("no store addr " + str(j)[:200])
    with _store_lock:
        _store_cache[store_id] = addr
    return addr


def build_context(region, source=""):
    epoch = region.get("region_epoch") or region.get("epoch") or {}
    peer = leader_peer(region)
    inner = b""
    inner += pb_u64(1, region["id"])
    ep = pb_u64(1, epoch.get("conf_ver") or epoch.get("confVer") or 0)
    ep += pb_u64(2, epoch.get("version") or 0)
    inner += pb_msg(2, ep)
    pr = pb_u64(1, peer.get("id") or 0)
    pr += pb_u64(2, peer.get("store_id") or peer.get("storeId") or 0)
    inner += pb_msg(3, pr)
    if source:
        inner += pb_str(24, source)
    return inner


def _h2_frame(typ, flags, stream_id, payload=b""):
    n = len(payload)
    return struct.pack("!I", n)[1:] + bytes([typ, flags]) + struct.pack("!I", stream_id) + payload


def _hpack_lit(name, value):
    def enc(s):
        if not isinstance(s, bytes):
            s = s.encode()
        return bytes([len(s)]) + s

    return b"\x00" + enc(name) + enc(value)


_CONN_PER_ADDR = int(os.environ.get("E7_CONN_PER_ADDR", "4"))
_pool_lock = threading.Lock()
_pools = {}


class _H2Conn:
    """One prior-knowledge HTTP/2 connection. Requests are serialized on this socket."""

    def __init__(self, addr, timeout=120):
        self.addr = addr
        self.timeout = timeout
        self.lock = threading.Lock()
        self.sock = None
        self.sid = 1
        self.buf = b""

    def close(self):
        sock = self.sock
        self.sock = None
        self.sid = 1
        self.buf = b""
        if sock:
            try:
                sock.close()
            except OSError:
                pass

    def _recv(self, deadline):
        self.sock.settimeout(max(0.2, deadline - time.time()))
        chunk = self.sock.recv(65536)
        if not chunk:
            raise RuntimeError("eof from %s" % self.addr)
        self.buf += chunk

    def _read_frame(self, deadline):
        while len(self.buf) < 9:
            self._recv(deadline)
        ln = int.from_bytes(self.buf[:3], "big")
        while len(self.buf) < 9 + ln:
            self._recv(deadline)
        typ, flags = self.buf[3], self.buf[4]
        sid = int.from_bytes(self.buf[5:9], "big") & 0x7FFFFFFF
        body = self.buf[9 : 9 + ln]
        self.buf = self.buf[9 + ln :]
        return typ, flags, sid, body

    def _ensure(self):
        if self.sock is not None:
            return
        host, port = self.addr.split(":")
        s = socket.create_connection((host, int(port)), timeout=self.timeout)
        s.settimeout(self.timeout)
        s.sendall(b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n")
        s.sendall(_h2_frame(0x4, 0, 0, struct.pack("!HI", 0x4, 16 * 1024 * 1024)))
        s.sendall(_h2_frame(0x8, 0, 0, struct.pack("!I", 16 * 1024 * 1024)))
        self.sock = s
        self.sid = 1
        self.buf = b""
        deadline = time.time() + self.timeout
        while time.time() < deadline:
            typ, flags, _sid, body = self._read_frame(deadline)
            if typ == 0x4 and (flags & 0x1) == 0:
                s.sendall(_h2_frame(0x4, 0x1, 0))
                return
            if typ == 0x7:
                raise RuntimeError("goaway during handshake %r" % body[:40])
        raise RuntimeError("no http2 settings from %s" % self.addr)

    def request(self, method, req):
        with self.lock:
            try:
                return self._request(method, req)
            except Exception:
                self.close()
                raise

    def _request(self, method, req):
        self._ensure()
        sid = self.sid
        self.sid += 2
        payload = b"\x00" + struct.pack("!I", len(req)) + req
        hdr = b""
        hdr += _hpack_lit(":method", "POST")
        hdr += _hpack_lit(":scheme", "http")
        hdr += _hpack_lit(":path", method)
        hdr += _hpack_lit(":authority", self.addr)
        hdr += _hpack_lit("content-type", "application/grpc")
        hdr += _hpack_lit("te", "trailers")
        hdr += _hpack_lit("user-agent", "st-lsm-e7/1")
        self.sock.sendall(_h2_frame(0x1, 0x4, sid, hdr))
        self.sock.sendall(_h2_frame(0x0, 0x1, sid, payload))
        data = b""
        end = False
        deadline = time.time() + self.timeout
        while not end and time.time() < deadline:
            typ, flags, fsid, body = self._read_frame(deadline)
            if typ == 0x4 and (flags & 0x1) == 0:
                self.sock.sendall(_h2_frame(0x4, 0x1, 0))
            elif typ == 0x6 and (flags & 0x1) == 0:
                self.sock.sendall(_h2_frame(0x6, 0x1, 0, body))
            elif typ == 0x7:
                raise RuntimeError("goaway from %s" % self.addr)
            elif typ == 0x0 and fsid == sid:
                data += body
                if flags & 0x1:
                    end = True
            elif typ in (0x1, 0x9) and fsid == sid and (flags & 0x1):
                end = True
        if not end or len(data) < 5:
            raise RuntimeError("empty grpc response from %s %s" % (self.addr, method))
        msg_len = struct.unpack("!I", data[1:5])[0]
        return data[5 : 5 + msg_len]


def _acquire_conn(addr):
    with _pool_lock:
        conns = _pools.setdefault(addr, [])
        for conn in conns:
            if conn.lock.acquire(blocking=False):
                return conn
        if len(conns) < _CONN_PER_ADDR:
            conn = _H2Conn(addr)
            conn.lock.acquire()
            conns.append(conn)
            return conn
        conn = conns[0]
    conn.lock.acquire()
    return conn


def grpc_pooled(addr, method, req, timeout=120):
    conn = _acquire_conn(addr)
    try:
        conn.timeout = timeout
        # request() takes the same lock; release the acquire lock first.
        conn.lock.release()
        return conn.request(method, req)
    except Exception:
        try:
            conn.lock.release()
        except RuntimeError:
            pass
        raise


def drop_conns():
    with _pool_lock:
        conns = []
        for group in _pools.values():
            conns.extend(group)
        _pools.clear()
    for conn in conns:
        conn.close()


def grpc_unary(addr, method, req, timeout=60):
    """Unary gRPC over prior-knowledge HTTP/2 (no grpcio)."""
    host, port = addr.split(":")
    payload = b"\x00" + struct.pack("!I", len(req)) + req
    hdr = b""
    hdr += _hpack_lit(":method", "POST")
    hdr += _hpack_lit(":scheme", "http")
    hdr += _hpack_lit(":path", method)
    hdr += _hpack_lit(":authority", addr)
    hdr += _hpack_lit("content-type", "application/grpc")
    hdr += _hpack_lit("te", "trailers")
    hdr += _hpack_lit("user-agent", "st-lsm-e7/1")
    s = socket.create_connection((host, int(port)), timeout=timeout)
    s.settimeout(timeout)
    try:
        s.sendall(b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n")
        # SETTINGS_INITIAL_WINDOW_SIZE = 16MiB
        s.sendall(_h2_frame(0x4, 0, 0, struct.pack("!HI", 0x4, 16 * 1024 * 1024)))
        s.sendall(_h2_frame(0x8, 0, 0, struct.pack("!I", 16 * 1024 * 1024)))
        buf = b""
        data = b""
        end = False
        sent_req = False
        t_end = time.time() + timeout

        def read_more():
            nonlocal buf
            chunk = s.recv(65536)
            if not chunk:
                raise RuntimeError("eof from %s" % addr)
            buf += chunk

        while not end and time.time() < t_end:
            if len(buf) < 9:
                read_more()
                continue
            ln = int.from_bytes(buf[:3], "big")
            if len(buf) < 9 + ln:
                read_more()
                continue
            typ, flags = buf[3], buf[4]
            sid = int.from_bytes(buf[5:9], "big") & 0x7FFFFFFF
            body = buf[9 : 9 + ln]
            buf = buf[9 + ln :]
            if typ == 0x4:  # SETTINGS
                if flags & 0x1 == 0:
                    s.sendall(_h2_frame(0x4, 0x1, 0))
                if not sent_req:
                    s.sendall(_h2_frame(0x1, 0x4, 1, hdr))
                    s.sendall(_h2_frame(0x0, 0x1, 1, payload))
                    sent_req = True
            elif typ == 0x8:
                pass
            elif typ == 0x6:  # PING
                if flags & 0x1 == 0:
                    s.sendall(_h2_frame(0x6, 0x1, 0, body))
            elif typ == 0x7:
                raise RuntimeError("goaway from %s: %r" % (addr, body[:80]))
            elif typ == 0x0 and sid == 1:
                data += body
                if flags & 0x1:
                    end = True
            elif typ in (0x1, 0x9) and sid == 1 and (flags & 0x1):
                end = True
        if not sent_req:
            raise RuntimeError("no http2 settings from %s" % addr)
        if len(data) < 5:
            raise RuntimeError("empty grpc response from %s %s data=%r" % (addr, method, data[:40]))
        msg_len = struct.unpack("!I", data[1:5])[0]
        return data[5 : 5 + msg_len]
    finally:
        s.close()


def parse_kv_pairs(resp):
    """Parse RawScanResponse / RawBatchPutResponse loosely."""
    # Walk protobuf: field 1 region_error, field 2 repeated KvPair
    i = 0
    kvs = []
    err = None
    while i < len(resp):
        key, wt = resp[i] & 7, resp[i] >> 3
        # actually first byte is tag varint
        n, i = _read_varint(resp, i)
        fn, wt = n >> 3, n & 7
        if wt == 0:
            v, i = _read_varint(resp, i)
            continue
        if wt == 2:
            ln, i = _read_varint(resp, i)
            blob = resp[i : i + ln]
            i += ln
            if fn == 1:
                err = blob
            elif fn == 2:
                kvs.append(_parse_kv(blob))
            continue
        if wt == 5:
            i += 4
            continue
        if wt == 1:
            i += 8
            continue
        break
    return err, kvs


def _read_varint(buf, i):
    x = 0
    s = 0
    while True:
        b = buf[i]
        i += 1
        x |= (b & 0x7F) << s
        if b < 0x80:
            return x, i
        s += 7


def _parse_kv(blob):
    i = 0
    key = b""
    val = b""
    while i < len(blob):
        n, i = _read_varint(blob, i)
        fn, wt = n >> 3, n & 7
        if wt == 2:
            ln, i = _read_varint(blob, i)
            data = blob[i : i + ln]
            i += ln
            if fn == 2:
                key = data
            elif fn == 3:
                val = data
        elif wt == 0:
            _, i = _read_varint(blob, i)
        else:
            break
    return key, val


def raw_batch_put(region, pairs, cf="default"):
    ctx = build_context(region)
    body = pb_msg(1, ctx)
    for k, v in pairs:
        pair = pb_bytes(2, k) + pb_bytes(3, v)
        body += pb_msg(2, pair)
    body += pb_str(3, cf)
    addr = store_addr(leader_peer(region).get("store_id") or leader_peer(region).get("storeId"))
    resp = grpc_pooled(addr, "/tikvpb.Tikv/RawBatchPut", body)
    err, _ = parse_kv_pairs(resp)
    if err:
        raise RuntimeError("region error from %s: %r" % (addr, err[:80]))
    return resp


def raw_scan(region, start, end, limit, source="", cf="default"):
    ctx = build_context(region, source)
    body = pb_msg(1, ctx)
    body += pb_bytes(2, start)
    body += pb_u32(3, limit)
    body += pb_bool(4, False)
    body += pb_str(5, cf)
    body += pb_bytes(7, end)
    addr = store_addr(leader_peer(region).get("store_id") or leader_peer(region).get("storeId"))
    resp = grpc_unary(addr, "/tikvpb.Tikv/RawScan", body)
    return parse_kv_pairs(resp)


def load_segments(path, limit):
    rows = []
    with path.open(newline="", encoding="utf-8", errors="replace") as f:
        r = csv.DictReader(f)
        for i, rec in enumerate(r):
            if i >= limit:
                break
            # tolerate several CSV schemas
            def g(*names, default="0"):
                for n in names:
                    if n in rec and rec[n] not in (None, ""):
                        return rec[n]
                return default

            vid = int(float(g("vehicle_id", "vid", default="0")))
            if vid == 0:
                sid = g("segment_id", "seg_id", default=str(i))
                vid = abs(hash(sid)) % (10**9)
            seq = int(float(g("segment_seq", "seg", default=str(i))))
            chunk = int(float(g("chunk_seq", "chunk", default="0")))
            t0 = int(float(g("t_start_unix", "t_start", "tmin", "start_ts")))
            t1 = int(float(g("t_end_unix", "t_end", "tmax", "end_ts")))
            if t0 > 10**12:
                t0 //= 1000
            if t1 > 10**12:
                t1 //= 1000
            xmin = float(g("lon_min", "x_min", "xmin", "min_lon"))
            ymin = float(g("lat_min", "y_min", "ymin", "min_lat"))
            xmax = float(g("lon_max", "x_max", "xmax", "max_lon"))
            ymax = float(g("lat_max", "y_max", "ymax", "max_lat"))
            n = int(float(g("point_count", "n", default="1")))
            cx = (xmin + xmax) / 2.0
            cy = (ymin + ymax) / 2.0
            bid = t0 // BUCKET
            z = morton_z(cx, cy)
            k = e7_key(bid, z, vid, seq, chunk)
            v = v2_value(t0, t1, xmin, ymin, xmax, ymax, n, cx, cy)
            rows.append((k, v))
    return rows


def parse_query_line(ln):
    # lonmin,latmin,lonmax,latmax,tmin_ms,tmax_ms
    p = [x.strip() for x in ln.split(",")]
    xmin, ymin, xmax, ymax = map(float, p[:4])
    t0, t1 = int(p[4]), int(p[5])
    if t0 > 10**12:
        t0 //= 1000
    if t1 > 10**12:
        t1 //= 1000
    return xmin, ymin, xmax, ymax, t0, t1


def all_regions_covering(start, end):
    """Walk PD regions overlapping encoded [z+start, z+end)."""
    s_enc = encode_bytes(data_key(start))
    e_enc = encode_bytes(data_key(end)) if end else None
    regs = []
    for rg in pd_regions():
        rs = _hexb(rg.get("start_key") or "")
        re = _hexb(rg.get("end_key") or "")
        if re and re <= s_enc:
            continue
        if e_enc and rs and rs >= e_enc:
            continue
        regs.append(rg)
    return regs


def scan_all(start, end, limit, source):
    total = 0
    t0 = time.perf_counter()
    for rg in all_regions_covering(start, end):
        err, kvs = raw_scan(rg, start, end, limit, source=source)
        total += len(kvs)
        if err:
            # retry once with fresh region
            rg2 = region_for_key(start)
            err, kvs = raw_scan(rg2, start, end, limit, source=source)
            total = len(kvs)
    return total, (time.perf_counter() - t0) * 1000.0


def main():
    print("meta", META, "exists", META.exists())
    rows = load_segments(META, MAX_ROWS)
    print("loaded", len(rows), "segments")
    # ingest in batches grouped by region of first key
    batch = []
    put_n = 0
    t_ing0 = time.perf_counter()
    for k, v in rows:
        batch.append((k, v))
        if len(batch) >= 64:
            rg = region_for_key(batch[0][0])
            raw_batch_put(rg, batch)
            put_n += len(batch)
            batch = []
            if put_n % 1024 == 0:
                print("put", put_n)
    if batch:
        rg = region_for_key(batch[0][0])
        raw_batch_put(rg, batch)
        put_n += len(batch)
    print("ingest", put_n, "in %.1fs" % (time.perf_counter() - t_ing0))

    start = bytes([0xE7])
    end = bytes([0xE8])
    results = []
    for span in SPANS:
        qf = DATA / ("query_%s.txt" % span)
        if not qf.exists():
            continue
        lines = [ln for ln in qf.read_text().splitlines() if ln.strip()][:MAX_WINDOWS]
        prune_ms, full_ms, hits = [], [], []
        for ln in lines:
            xmin, ymin, xmax, ymax, t0, t1 = parse_query_line(ln)
            src = "st_prune:%d,%d,%s,%s,%s,%s,%d" % (t0, t1, xmin, ymin, xmax, ymax, BUCKET)
            n1, ms1 = scan_all(start, end, 100000, src)
            n0, ms0 = scan_all(start, end, 100000, "")
            prune_ms.append(ms1)
            full_ms.append(ms0)
            hits.append(n1)
            print(span, "prune_ms=%.1f full_ms=%.1f hits_prune=%d hits_full=%d" % (ms1, ms0, n1, n0))
        results.append(
            {
                "span": span,
                "n": len(lines),
                "prune_avg_ms": sum(prune_ms) / len(prune_ms),
                "full_avg_ms": sum(full_ms) / len(full_ms),
                "hit_avg": sum(hits) / len(hits),
            }
        )
    OUT.write_text(json.dumps({"rows": put_n, "spans": results}, indent=2))
    print("wrote", OUT)


if __name__ == "__main__":
    main()
