#!/usr/bin/env python3
"""Full-points E7 RawKV ingest into the 3-node TiKV cluster."""
from __future__ import annotations

import csv
import importlib.util
import json
import os
import struct
import threading
import time
import urllib.error
import urllib.request
from bisect import bisect_right
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BASE = Path(os.environ.get("E7_HELPER", str(Path(__file__).with_name("_e7_grpc_base.py"))))
spec = importlib.util.spec_from_file_location("e7base", BASE)
e7 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(e7)
import fixed_transport
fixed_transport.install(e7)

META = Path(os.environ.get("E7_META", "data/segments_meta.csv.e7indexed"))
POINTS = Path(os.environ.get("E7_POINTS", "data/segments_points.csv"))
OUT = Path(os.environ.get("E7_OUT", "outputs/insert.json"))
STORES = os.environ.get("E7_METRICS_URLS", "http://127.0.0.1:20180/metrics").split(",")
BATCH = int(os.environ.get("E7_BATCH", "512"))
WORKERS = int(os.environ.get("E7_WORKERS", "8"))
L0_TRIGGER = int(os.environ.get("E7_L0_TRIGGER", "8"))

_orig_pd_json = e7.pd_json


def pd_json_retry(path, tries=8):
    last = None
    for i in range(tries):
        try:
            return _orig_pd_json(path)
        except Exception as exc:
            last = exc
            time.sleep(min(2.0 * (i + 1), 10))
    raise last


e7.pd_json = pd_json_retry


def parse_point(rec):
    ts = int(float(rec["unix_time_s"]))
    if ts > 10**12:
        ts //= 1000
    ts = max(0, min(ts, 0xFFFFFFFF))
    return ts, float(rec["lon"]), float(rec["lat"])


def load_meta(path: Path):
    rows = []
    with path.open(newline="", encoding="utf-8", errors="replace") as f:
        r = csv.DictReader(f)
        for rec in r:
            rows.append(rec)
    print("meta", len(rows), flush=True)
    return rows


def snap_metrics():
    out = []
    for url in STORES:
        text = None
        last = None
        for i in range(6):
            try:
                text = urllib.request.urlopen(url, timeout=15).read().decode()
                break
            except Exception as exc:
                last = exc
                time.sleep(2)
        if text is None:
            raise last
        item = {"url": url, "flush": 0.0, "compact": 0.0, "default": 0.0, "l0": -1, "l1": -1, "keys": 0.0}
        flush_found = compact_found = size_found = False
        for line in text.splitlines():
            if line.startswith("#"):
                continue
            if line.startswith('tikv_engine_pending_compaction_bytes{cf="default",db="kv"}'):
                item["pending"] = float(line.rsplit(None, 1)[-1])
            elif line.startswith('tikv_engine_num_immutable_mem_table{cf="default",db="kv"}'):
                item["immutable"] = float(line.rsplit(None, 1)[-1])
            elif line.startswith('tikv_engine_flow_bytes{db="kv",type="flush_write_bytes"}'):
                flush_found = True
                item["flush"] = float(line.rsplit(None, 1)[-1])
            elif line.startswith('tikv_engine_compaction_flow_bytes{db="kv",type="bytes_written"}'):
                compact_found = True
                item["compact"] = float(line.rsplit(None, 1)[-1])
            elif line.startswith('tikv_engine_size_bytes{db="kv",type="default"}'):
                size_found = True
                item["default"] = float(line.rsplit(None, 1)[-1])
            elif line.startswith('tikv_engine_num_files_at_level{cf="default",db="kv",level="0"}'):
                item["l0"] = float(line.rsplit(None, 1)[-1])
            elif line.startswith('tikv_engine_num_files_at_level{cf="default",db="kv",level="1"}'):
                item["l1"] = float(line.rsplit(None, 1)[-1])
            elif line.startswith('tikv_engine_estimate_num_keys{cf="default",db="kv"}'):
                item["keys"] = float(line.rsplit(None, 1)[-1])
        if not (flush_found and compact_found and size_found and {'pending','immutable'} <= item.keys()):
            raise RuntimeError("missing required engine metric: " + url)
        out.append(item)
    return out


def wait_l0(timeout=21600, trigger=8, no_compaction=False):
    """Wait for stable write counters and layout; allow retained L0 in ablations."""
    t0 = time.time()
    prev = None
    stable = 0
    while time.time() - t0 < timeout:
        snap = snap_metrics()
        l0s = [s["l0"] for s in snap]
        print("L0", l0s, "L1", [s["l1"] for s in snap], "pending_bytes", [s["pending"] for s in snap], flush=True)
        signature = [(s['flush'], s['compact'], s['default'], s['l0'], s['l1'], s['pending'], s['immutable']) for s in snap]
        eligible = all(x >= 0 for x in l0s) and (no_compaction or all(x < trigger for x in l0s))
        eligible = eligible and all(s['pending'] == 0 and s['immutable'] == 0 for s in snap)
        if eligible and signature == prev:
            stable += 1
            if stable >= 3 and time.time() - t0 >= 90:
                print("write counters and layout stable, stop waiting", l0s, flush=True)
                return snap
        else:
            stable = 0
        prev = signature
        time.sleep(10)
    raise RuntimeError("engine writes/layout did not settle within timeout")


_regions = []
_regions_lock = threading.Lock()


def current_regions():
    with _regions_lock:
        if _regions:
            return list(_regions)
    return refresh_regions()


def refresh_regions():
    global _regions
    found = e7.pd_regions()
    with _regions_lock:
        _regions = found
    return list(found)


def region_of(key, regions):
    """TiKV checks the raw user key against region bounds on this build."""
    best = None
    best_start = None
    for cand in regions:
        start = bytes.fromhex(cand.get("start_key") or "")
        end = bytes.fromhex(cand.get("end_key") or "")
        if start and key < start:
            continue
        if end and key >= end:
            continue
        if best is None or start >= best_start:
            best = cand
            best_start = start
    return best


def _split_by_region(pairs, regions):
    bounds = [(bytes.fromhex(region.get("start_key") or ""),
               bytes.fromhex(region.get("end_key") or ""), region) for region in regions]
    bounds.sort(key=lambda row: row[0])
    starts = [row[0] for row in bounds]
    coherent = all(end and end == successor[0]
                   for (_, end, _), successor in zip(bounds, bounds[1:]))
    groups = defaultdict(list)
    for key, value in pairs:
        if coherent:
            j = bisect_right(starts, key) - 1
            if j < 0 or (bounds[j][1] and key >= bounds[j][1]):
                return None
            region = bounds[j][2]
        else:
            # Retain the original tie-breaking on transitional or overlapping PD snapshots.
            region = region_of(key, regions)
            if region is None:
                return None
        groups[region["id"]].append((region, key, value))
    return groups


def bounded_chunks(pairs):
    # Bound raft payload as well as count; 128 bytes per entry reserves encoding overhead.
    max_bytes = 4 * 1024 * 1024
    group, cost = [], 0
    for key, val in pairs:
        item_cost = len(key) + len(val) + 128
        if item_cost > max_bytes:
            raise ValueError("one record exceeds safe request budget")
        if group and (len(group) >= BATCH or cost + item_cost > max_bytes):
            yield group
            group, cost = [], 0
        group.append((key, val))
        cost += item_cost
    if group:
        yield group


"""Source injected into the existing online CSV writer before it starts."""

def put_pairs(pairs):
    """Retry failed Region groups with the same keys and values."""
    if not pairs:
        return

    def report(event, **fields):
        import sys

        line = event + " " + json.dumps(fields, ensure_ascii=False) + "\n"
        sys.stdout.write(line)
        sys.stdout.flush()

    pending = [pairs]
    retry_until = None
    attempt = 0
    while True:
        failed, errors = [], []

        def record_error(chunk, exc, region=None):
            message = str(exc).lower()
            transient = any(marker in message for marker in (
                "not leader", "notleader", "epoch not match", "epochnotmatch",
                "key not in any region", "proposal dropped",
            ))
            leader = (region or {}).get("leader") or {}
            report("put-retry",
                unix_time=time.time(), attempt=attempt + 1, region=(region or {}).get("id"),
                leader_store=leader.get("store_id"), epoch=(region or {}).get("epoch"),
                pairs=len(chunk), transient=transient, error=str(exc),
            )
            errors.append((exc, transient))
            failed.append(chunk)

        try:
            regions = refresh_regions() if attempt else current_regions()
        except urllib.error.HTTPError as exc:
            if exc.code not in (408, 429, 500, 502, 503, 504):
                raise
            regions = None
            route_error = exc
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            regions = None
            route_error = exc

        if regions is None:
            pairs_waiting = sum(map(len, pending))
            report("put-route-retry",
                unix_time=time.time(), attempt=attempt + 1, pairs=pairs_waiting,
                error=str(route_error),
            )
            failed = pending
            errors.append((route_error, True))
        else:
            for chunk in pending:
                groups = _split_by_region(chunk, regions)
                if groups is None:
                    record_error(chunk, RuntimeError("key not in any region"))
                    continue
                for items in groups.values():
                    region = items[0][0]
                    body = [(key, value) for _, key, value in items]
                    try:
                        e7.raw_batch_put(region, body)
                    except Exception as exc:
                        record_error(body, exc, region)
        if not failed:
            if attempt:
                report("put-retry-recovered",
                    unix_time=time.time(), retries=attempt, original_pairs=len(pairs),
                )
            return

        now = time.monotonic()
        ordinary_error = next((exc for exc, transient in errors if not transient), None)
        if ordinary_error is not None and attempt >= 7:
            raise ordinary_error
        if retry_until is None and any(transient for _, transient in errors):
            retry_until = now + 180
        if retry_until is not None and now >= retry_until:
            raise errors[-1][0]
        delay = min(0.5 * (attempt + 1), 4)
        if retry_until is not None:
            delay = min(delay, retry_until - now)
        e7.drop_conns()
        time.sleep(delay)
        attempt += 1
        pending = failed


def _times(rec):
    t0s = int(float(rec["t_start"]))
    t1s = int(float(rec["t_end"]))
    if t0s > 10**12:
        t0s //= 1000
    if t1s > 10**12:
        t1s //= 1000
    t0s = max(0, min(t0s, 0xFFFFFFFF))
    t1s = max(0, min(t1s, 0xFFFFFFFF))
    return t0s, t1s


WORLDTRACE_BUCKET_SECONDS = int(os.environ["WORLDTRACE_BUCKET_SECONDS"])


WORLDTRACE_SFC = os.environ.get("WORLDTRACE_SFC", "Z-Order")
if WORLDTRACE_SFC != "Z-Order":
    from parameter_encoding import morton_decode, sfc_encode


def row_key(rec, fallback_i):
    t0s, _t1s = _times(rec)
    if rec.get("e7_bucket_id"):
        assert int(rec["e7_bucket_id"]) == t0s // 3600
        bid = t0s // WORLDTRACE_BUCKET_SECONDS
        z = int(rec["e7_zorder"])
        vid = int(rec["e7_vehicle_id"])
        seq = int(rec["e7_segment_seq"])
        chunk = int(rec["e7_chunk_seq"])
    else:
        xmin = float(rec["x_min"])
        xmax = float(rec["x_max"])
        ymin = float(rec["y_min"])
        ymax = float(rec["y_max"])
        bid = t0s // WORLDTRACE_BUCKET_SECONDS
        z = e7.morton_z((xmin + xmax) / 2.0, (ymin + ymax) / 2.0)
        vid = abs(hash(rec["segment_id"])) % (10**9)
        seq = fallback_i
        chunk = 0
    if WORLDTRACE_SFC != "Z-Order":
        z = sfc_encode(*morton_decode(z), WORLDTRACE_SFC)
    return e7.e7_key(bid, z, vid, seq, chunk)


def encode_row(rec, plist, fallback_i):
    t0s, t1s = _times(rec)
    key = row_key(rec, fallback_i)
    val = e7.v2_value(
        t0s,
        t1s,
        float(rec["x_min"]),
        float(rec["y_min"]),
        float(rec["x_max"]),
        float(rec["y_max"]),
        len(plist),
        0,
        0,
        plist or None,
    )
    xy = bytearray(b"XY64" + struct.pack("<I", len(plist)))
    for _ts, lon, lat in plist:
        xy.extend(struct.pack("<dd", lon, lat))
    return key, val + bytes(xy)


def pd_post(path, obj, timeout=120):
    data = json.dumps(obj).encode()
    req = urllib.request.Request(
        e7.PD.rstrip("/") + path,
        data=data,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode(errors="replace")


def _our_key_span():
    return b"\xe7", b"\xe8"


def _region_overlaps_ours(rg):
    lo, hi = _our_key_span()
    start = bytes.fromhex(rg.get("start_key") or "")
    end = bytes.fromhex(rg.get("end_key") or "")
    if end and end <= lo:
        return False
    if start and start >= hi:
        return False
    return True


def _leader_store(rg):
    leader = e7.leader_peer(rg)
    return leader.get("store_id") or leader.get("storeId")


def presplit_regions():
    """Split the key space into 3 time ranges and put one leader on each store."""
    t0 = time.perf_counter()
    fixed = json.loads((Path(__file__).parent / 'desired-comp-bounds.json').read_text())
    split_enc = [bytes.fromhex(x) for x in fixed['bounds'][1:-1]]
    cuts = fixed['bounds'][1:-1]
    counts = {}
    fixed_path = OUT.with_name('fixed-regions.json')
    if fixed_path.exists() and json.loads(fixed_path.read_text()) != fixed:
        raise RuntimeError('fixed Region boundaries differ from preceding group')
    fixed_path.write_text(json.dumps(fixed, indent=2))
    print("presplit buckets", len(counts), "keys", len(split_enc), "cuts", cuts, flush=True)
    refresh_regions()
    already = [rg for rg in current_regions() if _region_overlaps_ours(rg)]
    if len(already) >= max(100, len(split_enc) // 2):
        print("presplit already", len(already), "regions", flush=True)
        split_enc = []
    for i in range(0, len(split_enc), 64):
        chunk = split_enc[i : i + 64]
        body = {"split_keys": [k.hex() for k in chunk]}
        status, text = pd_post("/pd/api/v1/regions/split", body, timeout=180)
        print("split", i, "status", status, text[:300].replace("\n", " "), flush=True)
        if status >= 300:
            raise RuntimeError("region split failed %s %s" % (status, text[:400]))
    stores = []
    for item in e7.pd_json("/pd/api/v1/stores").get("stores") or []:
        st = item.get("store") or item
        if st.get("state_name") == "Up":
            stores.append(st["id"])
    stores = sorted(stores)
    target = next(x["store"]["id"] for x in e7.pd_json("/pd/api/v1/stores")["stores"] if x["store"]["address"] == os.environ["E7_PRESPLIT_LEADER_ADDR"])
    if len(stores) < 3:
        raise RuntimeError("need 3 up stores, got %s" % stores)
    for attempt in range(24):
        refresh_regions()
        ours = [rg for rg in current_regions() if _region_overlaps_ours(rg)]
        ours.sort(key=lambda rg: rg.get("start_key") or "")
        bad = 0
        hist = defaultdict(int)
        for i, rg in enumerate(ours):
            want = target
            cur = _leader_store(rg)
            hist[cur] += 1
            if cur == want:
                continue
            bad += 1
            status, text = pd_post(
                "/pd/api/v1/operators",
                {"name": "transfer-leader", "region_id": rg["id"], "to_store_id": want},
                timeout=15,
            )
            if status >= 300 and attempt == 0:
                print("transfer", rg["id"], status, text[:160].replace("\n", " "), flush=True)
        print("leaders", dict(hist), "pending", bad, "regions", len(ours), flush=True)
        if bad == 0 and len(ours) == len(split_enc)+1:
            break
        time.sleep(1.0)
    refresh_regions()
    ours = [rg for rg in current_regions() if _region_overlaps_ours(rg)]
    if len(ours) != len(split_enc)+1:
        raise RuntimeError("presplit left %d data regions" % len(ours))
    ours.sort(key=lambda rg: rg.get("start_key") or "")
    if len(ours) != len(split_enc)+1 or any(_leader_store(rg) != target for rg in ours):
        raise RuntimeError("expected fixed data regions with all ingestion leaders on07")
    print("presplit_sec %.1f" % (time.perf_counter() - t0), flush=True)


def _worker_init():
    e7.drop_conns()
    refresh_regions()


def worker_encode_put(rows):
    pairs = [encode_row(rec, plist, i) for rec, plist, i in rows]
    put_pairs(pairs)
    return len(pairs), sum(len(val) for _key, val in pairs)


def main():
    archive_dir = os.environ.get("E7_PREENCODED")
    if archive_dir:
        from worldtrace_kv import records
        archive = Path(archive_dir) / "records.kv"
        manifest = json.loads(archive.with_name("manifest.json").read_text())
        if not manifest["passed"] or archive.stat().st_size != manifest["archive_bytes"]:
            raise ValueError("pre-encoded archive is incomplete")
        expected_rows = manifest["rows"]
    else:
        meta_rows = load_meta(META)
        meta = {rec["segment_id"]: (i, rec) for i, rec in enumerate(meta_rows)}
        expected_rows = len(meta_rows)
    if os.environ.get("E7_PRESPLIT") == "1":
        presplit_regions()
    before = snap_metrics()
    print("before", json.dumps(before), "batch", BATCH, "workers", WORKERS, flush=True)
    refresh_regions()
    put_n = 0
    user_bytes = 0
    key_bytes = 0
    seen = set()
    batch = []
    started_at = time.time()
    t0 = time.perf_counter()
    pool = ThreadPoolExecutor(max_workers=WORKERS)
    inflight = []

    def reap(wait_all=False):
        nonlocal put_n
        limit = 0 if wait_all else WORKERS
        while len(inflight) > limit:
            n = inflight.pop(0).result()
            put_n += n
            if put_n // 4096 != (put_n - n) // 4096:
                dt = time.perf_counter() - t0
                print("put", put_n, "sec=%.1f" % dt, "rps=%.1f" % (put_n / max(dt, 1e-6)), flush=True)

    def flush_batch():
        nonlocal batch
        if not batch:
            return
        groups = _split_by_region(batch, current_regions())
        chunks = list(bounded_chunks(batch)) if groups is None else []
        if groups is not None:
            for items in groups.values():
                body = [(k, v) for _rg, k, v in items]
                chunks.extend(bounded_chunks(body))
        batch = []
        for chunk in chunks:
            inflight.append(pool.submit(lambda c=chunk: (put_pairs(c), len(c))[1]))
        reap(False)

    def enqueue(key, val):
        nonlocal user_bytes, key_bytes, batch
        user_bytes += len(val)
        key_bytes += len(key)
        batch.append((key, val))
        if len(batch) >= BATCH:
            flush_batch()

    def emit(sid, plist):
        item = meta.get(sid)
        if item is None:
            return
        i, rec = item
        if sid in seen:
            return
        seen.add(sid)
        enqueue(*encode_row(rec, plist, i))

    npts = 0
    if archive_dir:
        with archive.open("rb", buffering=8 << 20) as stream:
            for key, val in records(stream):
                npts += (len(val) - 40) // 28
                enqueue(key, val)
        if npts != manifest["points"] or user_bytes != manifest["value_bytes"]:
            raise ValueError("pre-encoded archive totals differ from manifest")
    else:
        from parallel_online_csv import encoded_ranges
        for points, pairs in encoded_ranges(POINTS, meta, parse_point, encode_row, 8):
            npts += points
            for sid, key, value in pairs:
                if sid in seen:
                    raise ValueError("repeated segment: " + sid)
                seen.add(sid)
                enqueue(key, value)
            print("stream_points", npts, "put", put_n, flush=True)
        assert npts == 877431221 and len(seen) == expected_rows
        print("points_stream_done", npts, "emitted", len(seen), flush=True)
        for sid in meta:
            if sid not in seen:
                emit(sid, [])
    flush_batch()
    reap(True)
    pool.shutdown(wait=True)
    put_sec = time.perf_counter() - t0
    print("put_done", put_n, "sec=%.3f" % put_sec, flush=True)
    if put_n != expected_rows:
        raise RuntimeError("ingest count mismatch")
    after_put = snap_metrics()
    checkpoint = OUT.with_name("put-boundary.json")
    with checkpoint.open("x") as f:
        json.dump(dict(rows=put_n,points=npts,put_sec=put_sec,user_put_bytes=user_bytes,
                       before=before,after_put=after_put,put_finished_at=time.time()),f,indent=2)
    drained = wait_l0(trigger=L0_TRIGGER, no_compaction=os.environ.get("E7_NO_COMPACTION") == "1")
    ingest_sec = time.perf_counter() - t0
    print("ingest_done", put_n, "put_sec=%.3f" % put_sec, "total_sec=%.3f" % ingest_sec, flush=True)
    flush = sum(a["flush"] - b["flush"] for a, b in zip(drained, before))
    compact = sum(a["compact"] - b["compact"] for a, b in zip(drained, before))
    live = sum(s["default"] for s in drained)
    wa = (flush + compact) / user_bytes if user_bytes else 0
    result = {
        "input_format": "worldtrace-e7-xy64-archive" if archive_dir else "csv",
        "csv_encode_processes": 8,
        "raw_batch_put_threads": WORKERS,
        "input_archive_sha256": manifest["archive_sha256"] if archive_dir else None,
        "rows": put_n,
        "points": npts,
        "timing_start_epoch": started_at,
        "presplit": os.environ.get("E7_PRESPLIT") == "1",
        "put_sec": put_sec,
        "ingest_sec": ingest_sec,
        "throughput_seg_per_s": put_n / ingest_sec if ingest_sec else 0,
        "put_throughput_seg_per_s": put_n / put_sec if put_sec else 0,
        "user_put_bytes": user_bytes,
        "user_key_bytes": key_bytes,
        "flush_write_bytes": flush,
        "compact_write_bytes": compact,
        "live_sst_bytes": live,
        "wa": wa,
        "wa_actual_value": wa,
        "canonical_value_bytes": 10607616188,
        "wa_canonical": (flush + compact) / 10607616188,
        "wa_scope": "3 replicas live flush+compact/canonical single logical input; WAL/Raft excluded",
        "storage_gb": live / (1024**3),
        "before": before,
        "after_put": after_put,
        "after_drain": drained,
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(result, indent=2))
    tsv = OUT.with_suffix(".tsv")
    tsv.write_text(
        "system\t灌库时间_s\t吞吐量_seg_per_s\t写放大_WA\t存储空间_GB\trows\tuser_put_bytes\tflush_write_bytes\tcompact_write_bytes\tlive_sst_bytes\tnotes\n"
        "ST-LSM 三节点TiKV\t%.3f\t%.3f\t%.6f\t%.6f\t%d\t%d\t%.0f\t%.0f\t%.0f\tE7 pooled h2 batch %d workers %d threads\n" % (
            ingest_sec,
            result["throughput_seg_per_s"],
            wa,
            result["storage_gb"],
            put_n,
            user_bytes,
            flush,
            compact,
            live,
            BATCH,
            WORKERS,
        )
    )
    print("wrote", OUT, tsv, flush=True)
    print(tsv.read_text(), flush=True)


if __name__ == "__main__":
    main()
