"""Build and verify the WorldTrace logical RawKV archive in CSV segment order."""
import argparse
import csv
import hashlib
import itertools
import json
import os
from pathlib import Path
import shutil
import struct

MAGIC = b"WT-E7-XY64\x00\x01"
KEY_SIZE = 27
LENGTH = struct.Struct("<I")
KEY = struct.Struct(">IQQIH")
HEADER = struct.Struct("<IIIffffI")
POINT = struct.Struct("<Iff")
XY = struct.Struct("<dd")
ENCODING = {
    "key": "E7 + indexed bucket/Z-order/vehicle/segment/chunk, big endian",
    "bucket_seconds": 3600,
    "value": "Seg2 header and uint32 seconds/float32 points; XY64 float64 lon/lat trailer",
    "order": "original CSV segment order",
}


def sha256(path):
    with path.open("rb") as stream:
        digest = hashlib.sha256()
        for block in iter(lambda: stream.read(8 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def records(stream):
    if stream.read(len(MAGIC)) != MAGIC:
        raise ValueError("unexpected archive format")
    while key := stream.read(KEY_SIZE):
        raw_size = stream.read(LENGTH.size)
        if len(key) != KEY_SIZE or key[0] != 0xe7 or len(raw_size) != LENGTH.size:
            raise ValueError("invalid record header")
        size, = LENGTH.unpack(raw_size)
        if not 40 <= size <= (4 << 20) - KEY_SIZE - 128 or (size - 40) % 28:
            raise ValueError(f"invalid value length {size}")
        value = stream.read(size)
        count, = LENGTH.unpack_from(value, 28) if len(value) >= 32 else (0,)
        trailer = 32 + POINT.size * count
        if (len(value) != size or size != 40 + 28 * count
                or value[trailer:trailer+8] != b"XY64" + LENGTH.pack(count)):
            raise ValueError("invalid or truncated Seg2/XY64 record")
        yield key, value


def csv_records(meta_path, point_path):
    columns = ("e7_bucket_id", "e7_zorder", "e7_vehicle_id", "e7_segment_seq", "e7_chunk_seq")
    with meta_path.open(newline="", encoding="utf-8") as meta_file, \
            point_path.open(newline="", encoding="utf-8") as point_file:
        meta = csv.DictReader(meta_file)
        points = csv.reader(point_file)
        if next(points) != ["segment_id", "dataset", "point_index", "unix_time_s", "lon", "lat"]:
            raise ValueError("unexpected point columns")
        groups = itertools.groupby(points, lambda row: row[0])
        for row, (segment, group) in zip(meta, groups, strict=True):
            if row["segment_id"] != segment:
                raise ValueError(f"segment order differs at {segment}")
            start, end = int(row["t_start"]), int(row["t_end"])
            count = int(row["point_count"])
            bounds = [float(row[name]) for name in ("x_min", "y_min", "x_max", "y_max")]
            key = b"\xe7" + KEY.pack(*(int(row[name]) for name in columns))
            value = bytearray(HEADER.pack(0x32676553, start, end, *bounds, count))
            coords = bytearray()
            actual = 0
            for _, _, _, stamp, longitude, latitude in group:
                x, y = float(longitude), float(latitude)
                value.extend(POINT.pack(int(stamp), x, y))
                coords.extend(XY.pack(x, y))
                actual += 1
            if actual != count:
                raise ValueError(f"point count differs at {segment}")
            value.extend(b"XY64" + LENGTH.pack(count))
            value.extend(coords)
            yield key, value


def check_contents(path, proof):
    entries = []
    points = value_bytes = 0
    with path.open("rb", buffering=8 << 20) as stream:
        for key, value in records(stream):
            entries.append((key, hashlib.sha256(value).digest()))
            points += (len(value) - 40) // 28
            value_bytes += len(value)
    entries.sort()
    keys, values, logical = (hashlib.sha256() for _ in range(3))
    previous = None
    for key, digest in entries:
        if key == previous:
            raise ValueError("duplicate RawKV key")
        keys.update(key)
        values.update(key + digest)
        previous = key
    entries.sort(key=lambda entry: entry[0][13:])
    for key, digest in entries:
        logical.update(key[13:] + digest)
    oracles = proof["oracles"]
    actual = (len(entries), points, value_bytes, keys.hexdigest(), values.hexdigest(), logical.hexdigest())
    expected = (proof["segments"], proof["points"], proof["value_bytes"],
                oracles["all-keys-oracle.json"]["sha256"], oracles["all-values-oracle.json"]["sha256"],
                oracles["logical-id-values-oracle.json"]["sha256"])
    if actual != expected:
        raise ValueError(f"archive differs from historical dataset oracles: {actual!r}")


def identity(path):
    stat = path.stat()
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


def build(verified_path, destination):
    verified = json.loads(verified_path.read_text())
    proof = verified["proof"]
    meta, points = (Path(verified[name]) for name in ("meta", "points"))
    initial = {path: identity(path) for path in (meta, points)}
    for path in initial:
        if sha256(path) != proof["input_sha256"][path.name]:
            raise ValueError(f"input checksum differs: {path}")
    if shutil.disk_usage(destination.parent).free < proof["value_bytes"] + (2 << 30):
        raise RuntimeError("insufficient archive storage")
    staging = destination.with_name(destination.name + ".building")
    if destination.exists():
        raise FileExistsError(destination)
    staging.mkdir()
    archive = staging / "records.kv"
    with archive.open("xb", buffering=8 << 20) as out:
        out.write(MAGIC)
        for count, (key, value) in enumerate(csv_records(meta, points), 1):
            out.write(key + LENGTH.pack(len(value)))
            out.write(value)
            if count % 50000 == 0:
                print("encoded", count, flush=True)
        out.flush()
        os.fsync(out.fileno())
    if any(identity(path) != saved for path, saved in initial.items()):
        raise RuntimeError("CSV inputs changed during encoding")
    print("verifying written archive against historical KV oracles", flush=True)
    check_contents(archive, proof)
    manifest = dict(passed=True, encoding=ENCODING, input_sha256=proof["input_sha256"],
                    source_sha256=proof["source_sha256"], oracles=proof["oracles"],
                    rows=proof["segments"], points=proof["points"], value_bytes=proof["value_bytes"],
                    archive_sha256=sha256(archive), archive_bytes=archive.stat().st_size)
    with (staging / "manifest.json").open("x") as stream:
        json.dump(manifest, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    staging.rename(destination)
    print("PASS", json.dumps(manifest), flush=True)


def verify_archive(directory, proof):
    archive = directory / "records.kv"
    manifest = json.loads((directory / "manifest.json").read_text())
    expected = dict(passed=True, encoding=ENCODING, input_sha256=proof["input_sha256"],
                    source_sha256=proof["source_sha256"], oracles=proof["oracles"],
                    rows=proof["segments"], points=proof["points"], value_bytes=proof["value_bytes"])
    if any(manifest.get(k) != v for k, v in expected.items()):
        raise ValueError("archive does not match the requested source or encoding")
    if manifest["archive_bytes"] != archive.stat().st_size or manifest["archive_sha256"] != sha256(archive):
        raise ValueError("archive checksum differs")
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("verified_input", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    build(args.verified_input, args.destination)
