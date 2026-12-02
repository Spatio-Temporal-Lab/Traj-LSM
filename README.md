# Traj-LSM

Traj-LSM is a distributed storage engine for trajectory data and
spatio-temporal range queries. It extends TiKV and RocksDB with
trajectory-aware data organization, hierarchical indexing, and
ST-Compaction.

## Key features

- **Hierarchical spatio-temporal indexing.** ST-Version uses per-SSTable
  summaries to prune files. The ST Index Block prunes Data Blocks within
  the retained SSTables.
- **ST-Compaction.** Adaptive block splitting limits the expansion of block
  bounding rectangles. Intra-level merging reorganizes spatially related
  SSTables, including files whose key ranges do not overlap.
- **Configurable compaction.** Traj-LSM supports Leveled and Universal-based
  Tiered compaction. Experiment configurations expose block split thresholds,
  intra-level merge limits, and compaction trigger settings.
- **Experiment controls.** Query runs can enable global and local indexing
  independently. Compaction experiments use separate configurations for
  Native, Block Only, Intra Only, and Full ST.

## Prerequisites

- Linux, Bash, Git, a C/C++ compiler, CMake, and the native build
  dependencies for TiKV and RocksDB.
- Rust nightly `nightly-2023-12-28`, pinned in
  [tikv/rust-toolchain.toml](tikv/rust-toolchain.toml).
- Python 3.10 or later for the experiment scripts.
- A TiKV cluster with Placement Driver (PD) for ingestion and query runs.
  Use three stores and three replicas to match the paper's evaluation.
- Prepared T-Drive or WorldTrace data and query workloads. The query runner
  expects indexed segment metadata and a workload directory containing
  `windows.json`, `query-order.json`, and `oracle-ids.json`.

## Repository layout

| Path | Contents |
| --- | --- |
| [`tikv/`](tikv/) | TiKV server, trajectory queries, and configuration |
| [`rocksdb/`](rocksdb/) | Trajectory indexes, block construction, and compaction |
| [`rust-rocksdb/`](rust-rocksdb/) | Rust bindings for the modified storage engine |
| [`third-party/`](third-party/) | Source dependencies used by the build |
| [`scripts/`](scripts/) | Linux build entry point |
| [`experiments/`](experiments/) | Ingestion and query runners, ablation presets, and parameter configurations |

## Build

From the repository root, run:

```bash
./scripts/build.sh -j4
```

The build produces `build/cargo/release/tikv-server` by default. Set
`CARGO_TARGET_DIR` to place Cargo's build output elsewhere.

## Experiment setup

Run these commands from the repository root. Start a PD instance and deploy
the built TiKV server to each store. Use three stores and three replicas
for the three-node experiments. Use a fresh database and PD state for every
run that changes a storage configuration. Keep the same database when
varying only the query-time index flags.

On each TiKV host, set the addresses and paths for that store and start
TiKV from a dedicated working directory:

```bash
export ROCKSDB_ST_USER_KEY_SCHEMA=e7
export ROCKSDB_ST_TIKV_DATA_PREFIX=1
export ST_QUERY_SEMANTICS=mbr
export TRAJ_LSM_TIME_BUCKET_SECONDS=10800

cd "$STORE_WORKDIR"
"$REPO/build/cargo/release/tikv-server" \
  --config "$REPO/$CONFIG" --pd "$PD" \
  --addr 0.0.0.0:20160 --advertise-addr "$STORE_HOST:20160" \
  --status-addr 0.0.0.0:20180 --data-dir "$STORE_WORKDIR/tikv"
```

Prepare a pre-encoded archive (`records.kv` and `manifest.json`), indexed
segment metadata, and a workload directory containing `windows.json`,
`query-order.json`, and `oracle-ids.json`. Each window entry supplies the
label, time and space bounds, duration label, and spatial size. The oracle
maps each window label to the expected segment IDs. Keep the archive,
metadata, TiKV configuration, and query client on the same key encoding
and bucket width.

In the client shell, set the endpoints and define the ingestion and query
commands used below. Replace the example hostnames with your addresses.

```bash
export PD=http://pd-host:2379
export E7_METRIC_HOSTS=tikv-1,tikv-2,tikv-3
export E7_METRICS_URLS=http://tikv-1:20180/metrics,http://tikv-2:20180/metrics,http://tikv-3:20180/metrics
export WORLDTRACE_BUCKET_SECONDS=10800
export TRAJ_LSM_TIME_BUCKET_SECONDS="$WORLDTRACE_BUCKET_SECONDS"
export E7_WORKERS=4 E7_BATCH=512 E7_CONN_PER_ADDR=4
mkdir -p outputs

ingest() {
  local dataset=$1 case_name=$2
  E7_PREENCODED="data/$dataset/archive" \
  E7_OUT="outputs/$case_name-ingest.json" \
    python3 experiments/common/ingest_parallel_worldtrace.py
}

query() {
  local dataset=$1 workload=$2 case_name=$3 index=$4 repeats=$5
  python3 "experiments/overall/$dataset/query_bell.py" \
    --pd "$PD" --workload "$workload" \
    --metadata "data/$dataset/segments_meta.csv.e7indexed" \
    --out "outputs/$case_name" --index "$index" --repeats "$repeats"
}
```

Use the repeat count from the protocol you are reproducing. Each query
run writes per-window timings and checks returned IDs against the oracle.
Use a fresh output path for each run.

### Overall ingestion and query performance

For each dataset and compaction policy, start a fresh cluster with the
corresponding [ingestion configuration](experiments/ingest/configs/).
For example, after starting a Leveled cluster for WorldTrace:

```bash
ingest worldtrace worldtrace-leveled
query worldtrace data/worldtrace/workload worldtrace-leveled both 10
```

Repeat with `tdrive` for T-Drive. For Tiered, start the cluster with
`experiments/ingest/configs/tiered.toml` and use a distinct case name.
If the Tiered layout retains L0 runs after background writes stabilize,
set `E7_NO_COMPACTION=1` for the ingestion command to allow retained L0
runs in the stability check.

### Hierarchical indexing ablation

On one loaded WorldTrace database, run all four index modes with the
same workload and repeat count:

```bash
for mode in none global local both; do
  query worldtrace data/worldtrace/workload "index-$mode" "$mode" 10
done
```

### ST-Compaction ablation

Run Native, Block Only, Intra Only, and Full ST on separate databases.
For each case, deploy the matching configuration from
[compaction-ablation/configs](experiments/compaction-ablation/configs/),
then ingest and query. For example, with `block.toml` deployed:

```bash
ingest worldtrace ablation-block
query worldtrace data/worldtrace/targeted-empty ablation-block both 10
```

Use the same targeted workload and oracle for every configuration. Collect
Data Block fetch counter deltas across the stores over the query interval
when comparing block accesses.

### Parameter sensitivity

Choose one preset under [experiments/parameters](experiments/parameters/)
for block expansion threshold, level occupancy threshold, or overlap
weight. Start a separate database with that configuration, then run:

```bash
case_name=level-ratio-0p7
ingest worldtrace "$case_name"
query worldtrace data/worldtrace/workload "$case_name" both 3
```

Keep the input, query windows, and repeat count fixed within each sweep.
For sweeps over block size or maximum merge group size, vary only the
corresponding TiKV configuration field. For time-bucket width or SFC
sweeps, regenerate the archive and indexed metadata for each encoding.
The checked-in presets cover the three configuration families listed
above. The ingestion receipt provides write-amplification counters;
compare them at the same ingestion boundary across runs.

### Scalability

For data scalability, prepare a separate shifted-replica WorldTrace
archive and metadata file for each scale and keep the query windows fixed.
For node scalability, keep the archive and workload fixed and repeat the
overall procedure on each cluster size. Set `E7_METRIC_HOSTS` and
`E7_METRICS_URLS` to the stores in the active cluster and use isolated
output paths. The overall runners recognize the original-scale dataset
metadata. Scale-specific workload generation and exact-result verification
for expanded metadata require additional setup.

## Upstream licenses

See the notices for [TiKV](tikv/LICENSE),
[RocksDB](rocksdb/LICENSE.Apache), and
[Rust RocksDB](rust-rocksdb/LICENSE). Additional dependency notices are
kept with their source directories.
