"""Build WorldTrace windows using the T-Drive bell-shaped rank selection."""
from collections import defaultdict
import csv
import json
import math
from pathlib import Path
import random
import statistics
import subprocess
import sys

import build_large_windows as base


def main(out):
    base.OUT = out / "window-build"
    base.OUT.mkdir()
    data, proof = base.verified_source()
    anchors = []
    seen = set()
    with (base.PROBE / "counts.csv").open() as stream:
        for row in csv.DictReader(stream):
            if row["pool"] != "previous" or int(row["side_km"]) != 10:
                continue
            day, t0, t1 = (int(row[key]) for key in ("days", "start", "end"))
            x, y = (float(row[key]) for key in ("x", "y"))
            identity = (day, x, y, t0)
            if identity in seen:
                continue
            seen.add(identity)
            assert day in base.DAYS and t1 - t0 == day * 86400
            anchors.append(dict(day=day, x=x, y=y, t0=t0, t1=t1,
                                dx=5000/(111320*math.cos(math.radians(y)))))
    print("CANDIDATE_ANCHORS", len(anchors), flush=True)
    checks, _ = base.write_candidates(anchors, data / "segments_meta.csv")
    binary, exact = (base.OUT / name for name in ("window_point_hits", "point-hits.tsv"))
    subprocess.run(["g++", "-std=c++17", "-O3", "-ffp-contract=off",
                    str(out / "source/window_point_hits.cpp"), "-o", str(binary)], check=True)
    subprocess.run([binary, checks, data / "segments_points.csv", exact], check=True)
    assert all(base.path_identity(data/name)==identity for name,identity in proof["stats"].items())
    hits = [[set() for _ in base.SIDES] for _ in anchors]
    with exact.open() as stream:
        for line in stream:
            index, sid, first = map(int, line.split())
            assert 1 <= first <= 5 and sid not in hits[index][-1]
            for group in hits[index][first-1:]:
                group.add(sid)
    ranked = defaultdict(list)
    for index, anchor in enumerate(anchors):
        counts = list(map(len, hits[index]))
        if counts[0] >= 20 and all(a < b for a,b in zip(counts, counts[1:])):
            ranked[anchor["day"]].append((counts[2], index))
    targets = [.5 + .21 * statistics.NormalDist().inv_cdf((i+.5)/20) for i in range(20)]
    windows, oracle, selection = [], {}, {}
    for day in base.DAYS:
        options = sorted(ranked[day])
        assert len(options) >= 26, (day, len(options))
        ranks = [round(q*(len(options)-1)) for q in targets]
        assert len(set(ranks)) == 20, (day, ranks)
        selection[f"{day}d"] = dict(eligible=len(options), ranks=ranks,
                                    hits_at_30km=[options[i][0] for i in ranks])
        for pair, rank in enumerate(ranks, 1):
            _, index = options[rank]
            a = anchors[index]
            x,y,dx = (a[k] for k in ("x","y","dx"))
            for k, side in enumerate(base.SIDES, 1):
                label = f"worldtrace_bell_{day}d_{side}km_{pair:02d}"
                ids = sorted(f"worldtrace:{sid}" for sid in hits[index][k-1])
                oracle[label] = ids
                windows.append(dict(label=label, span=f"{day}d", space_km=side, pair=pair,
                                    window=[a["t0"],a["t1"],x-k*dx,y-k*base.DY,x+k*dx,y+k*base.DY],
                                    answer_count=len(ids)))
    order = list(oracle)
    random.Random(20261031).shuffle(order)
    assert len(windows) == len(oracle) == len({tuple(w["window"]) for w in windows}) == 500
    groups = defaultdict(list)
    for w in windows:
        span, side = w["span"], w["space_km"]
        for key in ("all",span,str(side),f"{span}/{side}"):
            groups[key].append(w["answer_count"])
    summaries = {key:dict(n=len(values), mean=statistics.mean(values), median=statistics.median(values),
                          min=min(values), max=max(values),
                          p90=sorted(values)[(9*len(values)+9)//10-1]) for key,values in groups.items()}
    docs = {"windows.json":windows,"oracle-ids.json":oracle,"query-order.json":order,
            "hit-summary.json":dict(groups=summaries,selection=selection)}
    for name, value in docs.items():
        base.save(out/name,value)
    by_label = {w["label"]:w for w in windows}
    with (out/"query-order.tsv").open("x") as stream:
        for label in order:
            w = by_label[label]
            t0,t1,x0,y0,x1,y1 = w["window"]
            stream.write(f"{label}\tworldtrace\t{w['span']}\t{x0},{y0},{x1},{y1},{t0*1000},{t1*1000}\n")
    base.save(out/"windows-complete.json",dict(passed=True,windows=500,repeats=3,source=proof["sha256"],
              sha256={name:base.sha(out/name) for name in (*docs,"query-order.tsv")}))
    print("WINDOWS_COMPLETE",json.dumps(summaries["all"]),flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
