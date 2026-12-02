#!/usr/bin/env python3
"""Sheet2 unified TDrive+Wuxi queries: client -> PD regions -> RawScan(st_prune) on leaders."""
from __future__ import annotations

import argparse
import csv
import importlib.util
import os
import socket
import statistics
import struct
import threading
import time
import urllib.request
from pathlib import Path

HELPER = Path(__file__).parent / "_e7_grpc_base.py"
spec = importlib.util.spec_from_file_location("e7base", HELPER)
e7 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(e7)

START = bytes([0xE7])
END = bytes([0xE8])
BUCKET = int(os.environ.get("TRAJ_LSM_TIME_BUCKET_SECONDS", "3600"))
SPAN = {
    "base_5m": "5min",
    "base_10m": "10min",
    "base_30m": "30min",
    "base_1h": "1h",
    "base_6h": "6h",
    "base_12h": "12h",
    "base_24h": "24h",
}
SPANS = ["5min", "10min", "30min", "1h", "6h", "12h", "24h"]
INDEX_FLAGS = {
    "both": (1, 1),
    "global": (1, 0),
    "local": (0, 1),
    "none": (0, 0),
}
FILE_ON, BLOCK_ON = INDEX_FLAGS["both"]
METRIC_HOSTS = os.environ.get("E7_METRIC_HOSTS", "127.0.0.1").split(",")
PRUNE_METRICS = (
    "tikv_st_prune_files_considered_total",
    "tikv_st_prune_files_skipped_total",
    "tikv_st_prune_blocks_examined_total",
    "tikv_st_prune_blocks_skipped_total",
    'tikv_st_query_index_entries_total',
    'tikv_st_query_time_candidates_total',
    'tikv_st_query_mbr_checked_total',
    'tikv_st_query_mbr_passed_total',
    'tikv_st_query_block_accesses_total',
    'tikv_st_query_block_access_successes_total',
    'tikv_st_query_block_cache_hits_total',
    'tikv_st_query_block_reads_total',
    'tikv_st_query_block_read_bytes_total',
    'tikv_st_query_file_upper_bound_stops_total',
)

_store_cache: dict = {}
_orig_store_addr = e7.store_addr
_regions = None


def store_addr_cached(store_id):
    if store_id not in _store_cache:
        _store_cache[store_id] = _orig_store_addr(store_id)
    return _store_cache[store_id]


e7.store_addr = store_addr_cached


class _H2Conn:
    def __init__(self, addr: str, timeout: float = 60):
        self.addr = addr
        self.timeout = timeout
        self.sock = None
        self.sid = 1
        self.buf = b""

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None
        self.sid = 1
        self.buf = b""

    def _ensure(self):
        if self.sock:
            return
        host, port = self.addr.split(":")
        s = socket.create_connection((host, int(port)), timeout=self.timeout)
        s.settimeout(self.timeout)
        s.sendall(b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n")
        s.sendall(e7._h2_frame(0x4, 0, 0, struct.pack("!HI", 0x4, 16 * 1024 * 1024)))
        s.sendall(e7._h2_frame(0x8, 0, 0, struct.pack("!I", 16 * 1024 * 1024)))
        self.sock = s
        self.buf = b""
        self.sid = 1
        # wait for server SETTINGS then ACK
        self._read_until_settings()

    def _read_more(self):
        chunk = self.sock.recv(65536)
        if not chunk:
            raise RuntimeError("eof from %s" % self.addr)
        self.buf += chunk

    def _next_frame(self):
        while len(self.buf) < 9:
            self._read_more()
        ln = int.from_bytes(self.buf[:3], "big")
        while len(self.buf) < 9 + ln:
            self._read_more()
        typ, flags = self.buf[3], self.buf[4]
        sid = int.from_bytes(self.buf[5:9], "big") & 0x7FFFFFFF
        body = self.buf[9 : 9 + ln]
        self.buf = self.buf[9 + ln :]
        return typ, flags, sid, body

    def _read_until_settings(self):
        t_end = time.time() + self.timeout
        while time.time() < t_end:
            typ, flags, _sid, body = self._next_frame()
            if typ == 0x4 and flags & 0x1 == 0:
                self.sock.sendall(e7._h2_frame(0x4, 0x1, 0))
                return
            if typ == 0x6 and flags & 0x1 == 0:
                self.sock.sendall(e7._h2_frame(0x6, 0x1, 0, body))
            if typ == 0x7:
                raise RuntimeError("goaway %r" % body[:80])

    def unary(self, method: str, req: bytes) -> bytes:
        self._ensure()
        payload = b"\x00" + struct.pack("!I", len(req)) + req
        hdr = b""
        hdr += e7._hpack_lit(":method", "POST")
        hdr += e7._hpack_lit(":scheme", "http")
        hdr += e7._hpack_lit(":path", method)
        hdr += e7._hpack_lit(":authority", self.addr)
        hdr += e7._hpack_lit("content-type", "application/grpc")
        hdr += e7._hpack_lit("te", "trailers")
        hdr += e7._hpack_lit("user-agent", "st-lsm-e7/1")
        sid = self.sid
        self.sid += 2
        self.sock.sendall(e7._h2_frame(0x1, 0x4, sid, hdr))
        self.sock.sendall(e7._h2_frame(0x0, 0x1, sid, payload))
        data = b""
        t_end = time.time() + self.timeout
        while time.time() < t_end:
            typ, flags, fsid, body = self._next_frame()
            if typ == 0x4 and flags & 0x1 == 0:
                self.sock.sendall(e7._h2_frame(0x4, 0x1, 0))
            elif typ == 0x6 and flags & 0x1 == 0:
                self.sock.sendall(e7._h2_frame(0x6, 0x1, 0, body))
            elif typ == 0x7:
                raise RuntimeError("goaway %r" % body[:80])
            elif typ == 0x8:
                continue
            elif typ == 0x0 and fsid == sid:
                data += body
                if body:
                    self.sock.sendall(e7._h2_frame(0x8, 0, 0, struct.pack("!I", max(len(body), 1))))
                    self.sock.sendall(e7._h2_frame(0x8, 0, fsid, struct.pack("!I", max(len(body), 1))))
                if flags & 0x1:
                    break
            elif typ in (0x1, 0x9) and fsid == sid and (flags & 0x1):
                break
        else:
            raise TimeoutError("h2 unary timeout %s" % self.addr)
        if len(data) < 5:
            raise RuntimeError("empty grpc %s data=%r" % (self.addr, data[:40]))
        msg_len = struct.unpack("!I", data[1:5])[0]
        return data[5 : 5 + msg_len]


_conns: dict[str, _H2Conn] = {}
_conn_lock = threading.Lock()


def grpc_unary_reuse(addr, method, req, timeout=60):
    with _conn_lock:
        conn = _conns.get(addr)
        if conn is None:
            conn = _H2Conn(addr, timeout)
            _conns[addr] = conn
        try:
            return conn.unary(method, req)
        except Exception:
            conn.close()
            _conns.pop(addr, None)
            conn = _H2Conn(addr, timeout)
            _conns[addr] = conn
            return conn.unary(method, req)


e7.grpc_unary = grpc_unary_reuse


def decode_memcomparable(enc: bytes) -> bytes:
    out = bytearray()
    i = 0
    n = len(enc)
    while i + 9 <= n:
        block = enc[i : i + 8]
        marker = enc[i + 8]
        pad = 0xFF - marker
        if pad < 0 or pad > 8:
            break
        out += block[: 8 - pad]
        i += 9
        if pad != 0:
            break
    return bytes(out)


def pd_to_user(hexs: str) -> bytes:
    if not hexs:
        return b""
    raw = bytes.fromhex(hexs)
    if raw[:1] == bytes([0xE7]) or raw[:1] == bytes([0xE8]):
        return raw
    dec = decode_memcomparable(raw)
    if dec[:1] == b"z":
        return dec[1:]
    return dec or raw


def region_bounds(rg):
    rs = pd_to_user(rg.get("start_key") or "")
    re = pd_to_user(rg.get("end_key") or "")
    start = START if (not rs or rs < START) else rs
    end = END if (not re or re > END) else re
    return start, end


def refresh_regions():
    global _regions
    all_r = e7.pd_regions()
    keep = []
    for rg in all_r:
        start, end = region_bounds(rg)
        if start < end:
            keep.append(rg)
    _regions = keep
    return _regions


def regions():
    global _regions
    if not _regions:
        refresh_regions()
    return _regions


def scan_one(rg, src, limit):
    start, end = region_bounds(rg)
    err, kvs = e7.raw_scan(rg, start, end, limit, source=src)
    return err, len(kvs), (rg.get("leader") or {}).get("store_id")


def scrape_prune():
    tot = {k: 0.0 for k in PRUNE_METRICS}
    for host in METRIC_HOSTS:
        try:
            text = urllib.request.urlopen("http://%s:20180/metrics" % host, timeout=20).read().decode(
                errors="replace"
            )
        except Exception as exc:
            print("metrics skip", host, exc, flush=True)
            continue
        for line in text.splitlines():
            if not line or line.startswith("#"):
                continue
            name = line.split(" ", 1)[0].split("{", 1)[0]
            if name in tot:
                tot[name] += float(line.rsplit(None, 1)[-1])
    return tot


def scan_prune(t0, t1, xmin, ymin, xmax, ymax, limit=200000):
    src = "st_prune:%d,%d,%s,%s,%s,%s,%d,%d,%d" % (
        t0,
        t1,
        xmin,
        ymin,
        xmax,
        ymax,
        BUCKET,
        FILE_ON,
        BLOCK_ON,
    )
    last = None
    for attempt in range(8):
        rgs = list(regions())
        t_wall = time.perf_counter()
        hits = 0
        try:
            if not rgs:
                return 0, (time.perf_counter() - t_wall) * 1000.0
            for rg in rgs:
                err, n, _sid = scan_one(rg, src, limit)
                if err:
                    raise RuntimeError("region error: %s" % (err,))
                hits += n
            return hits, (time.perf_counter() - t_wall) * 1000.0
        except Exception as exc:
            last = exc
            refresh_regions()
            _store_cache.clear()
            for k in list(_conns):
                _conns[k].close()
                _conns.pop(k, None)
            time.sleep(min(1.0 * (attempt + 1), 8))
    raise last


def load_windows(path: Path) -> dict[str, list[tuple]]:
    buckets: dict[str, list[tuple]] = {v: [] for v in SPAN.values()}
    with path.open(encoding="utf-8-sig", newline="") as f:
        for rec in csv.DictReader(f):
            span = SPAN[rec["Label"].rsplit("_", 1)[0]]
            t0 = int(float(rec["TMin"]))
            t1 = int(float(rec["TMax"]))
            if t0 > 10**12:
                t0 //= 1000
                t1 //= 1000
            buckets[span].append(
                (
                    t0,
                    t1,
                    float(rec["XMin"]),
                    float(rec["YMin"]),
                    float(rec["XMax"]),
                    float(rec["YMax"]),
                )
            )
    return buckets


def fmt_cell(avg: float, med: float, mx: float, mn: float) -> str:
    def r(x: float) -> str:
        if abs(x) >= 100:
            return f"{x:.1f}"
        if abs(x) >= 10:
            return f"{x:.2f}"
        return f"{x:.3f}"

    return f"{r(avg)} / {r(med)} / {r(mx)} / {r(mn)}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--windows", default="data/query_windows.csv")
    ap.add_argument("--out", default="outputs/combined.tsv")
    ap.add_argument("--n-win", type=int, default=100)
    ap.add_argument("--n-rep", type=int, default=100)
    ap.add_argument("--spans", default="")
    ap.add_argument("--index", default="both", choices=sorted(INDEX_FLAGS))
    ap.add_argument("--append", action="store_true", help="append rows to existing TSV")
    args = ap.parse_args()
    global FILE_ON, BLOCK_ON
    FILE_ON, BLOCK_ON = INDEX_FLAGS[args.index]
    spans = [s.strip() for s in args.spans.split(",") if s.strip()] or list(SPANS)
    wins = load_windows(Path(args.windows))
    rgs = refresh_regions()
    leaders = []
    for rg in rgs:
        sid = (rg.get("leader") or {}).get("store_id")
        start, end = region_bounds(rg)
        leaders.append((rg.get("id"), sid, store_addr_cached(sid), start.hex(), end.hex()))
    print(
        f"tikv_e7_regions={leaders} n_win={args.n_win} n_rep={args.n_rep} spans={spans} index={args.index} file={FILE_ON} block={BLOCK_ON}",
        flush=True,
    )

    outp = Path(args.out)
    outp.parent.mkdir(parents=True, exist_ok=True)
    cells = []
    mode = "a" if args.append and outp.is_file() else "w"
    with outp.open(mode, encoding="utf-8") as out:
        if mode == "w":
            out.write(
                "index\tspan\tavg\tmedian\tmax\tmin\tcell\thit_avg\t"
                "sst_read\tsst_total\tblock_read\tblock_total\n"
            )
        for name in spans:
            rows = wins[name][: args.n_win]
            if len(rows) != args.n_win:
                raise SystemExit(f"{name}: got {len(rows)} windows, expected {args.n_win}")
            meds = []
            hit_acc = []
            before = scrape_prune()
            for i, (t0, t1, xmin, ymin, xmax, ymax) in enumerate(rows):
                samples = []
                last_hits = 0
                for _ in range(args.n_rep):
                    hits, ms = scan_prune(t0, t1, xmin, ymin, xmax, ymax)
                    samples.append(ms)
                    last_hits = hits
                meds.append(statistics.median(samples))
                hit_acc.append(last_hits)
                if (i + 1) % 10 == 0 or i == 0:
                    print(
                        f"{name} win {i+1}/{args.n_win} med={meds[-1]:.2f} hits={last_hits}",
                        flush=True,
                    )
            avg, med, mx, mn = (
                statistics.fmean(meds),
                statistics.median(meds),
                max(meds),
                min(meds),
            )
            cell = fmt_cell(avg, med, mx, mn)
            cells.append(cell)
            hit_avg = statistics.fmean(hit_acc)
            after = scrape_prune()
            nq = float(len(rows) * args.n_rep)
            files_considered = (after[PRUNE_METRICS[0]] - before[PRUNE_METRICS[0]]) / nq
            files_skipped = (after[PRUNE_METRICS[1]] - before[PRUNE_METRICS[1]]) / nq
            blocks_examined = (after[PRUNE_METRICS[2]] - before[PRUNE_METRICS[2]]) / nq
            blocks_skipped = (after[PRUNE_METRICS[3]] - before[PRUNE_METRICS[3]]) / nq
            sst_read = files_considered - files_skipped
            block_read = blocks_examined - blocks_skipped
            out.write(
                f"{args.index}\t{name}\t{avg:.6f}\t{med:.6f}\t{mx:.6f}\t{mn:.6f}\t{cell}\t{hit_avg:.2f}\t"
                f"{sst_read:.2f}\t{files_considered:.2f}\t{block_read:.2f}\t{blocks_examined:.2f}\n"
            )
            out.flush()
            print(
                f"{args.index} {name}: {cell} hit_avg={hit_avg:.1f} "
                f"sst={sst_read:.1f}/{files_considered:.1f} block={block_read:.1f}/{blocks_examined:.1f}",
                flush=True,
            )
        if not args.append:
            out.write(args.index + "\t" + "\t".join(cells) + "\n")
    if args.append and outp.is_file():
        rows = [ln for ln in outp.read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.startswith("ST-LSM_")]
        body = [ln for ln in rows if not ln.startswith("span\t")]
        summary = "ST-LSM_tikv3\t" + "\t".join(ln.split("\t")[5] for ln in body if "\t" in ln)
        outp.write_text("\n".join(rows + [summary, ""]), encoding="utf-8")
    print("wrote", outp, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
