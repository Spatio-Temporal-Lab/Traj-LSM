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

## Performance highlights

In the paper's three-node evaluation, Traj-LSM (Leveled) achieved mean query
latencies of **106.56 ms on T-Drive** and **120.63 ms on WorldTrace**, each
over 500 query windows. On the 119 targeted empty windows used in the
WorldTrace ST-Compaction ablation, Full ST reduced Data Block fetches from
4,642 to 12. These are results from the historical evaluation configurations.
The repository records the corresponding binary hashes in
[experiment provenance](experiments/binary-provenance.json).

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

## Run Traj-LSM experiments

Start PD and deploy the built TiKV server to each store before running these
commands. Use one configuration and a separate database directory per
experiment. The configuration's relative Raft Engine directory is resolved
from the server's working directory, so give each instance its own working
directory.

### Ingestion and overall query performance

Choose a [Leveled or Tiered configuration](experiments/ingest/configs/).
For the pre-encoded WorldTrace workload, set the archive directory, PD
endpoint, and metrics URLs for the stores:

```bash
export PD=http://localhost:2379
# Replace these names with your three TiKV hosts.
export E7_METRIC_HOSTS=tikv-1,tikv-2,tikv-3
export E7_METRICS_URLS=http://tikv-1:20180/metrics,http://tikv-2:20180/metrics,http://tikv-3:20180/metrics
export WORLDTRACE_BUCKET_SECONDS=3600
export TRAJ_LSM_TIME_BUCKET_SECONDS=3600
mkdir -p outputs

E7_PREENCODED=data/worldtrace/archive E7_OUT=outputs/worldtrace-ingest.json \
  python3 experiments/common/ingest_parallel_worldtrace.py
```

Run queries against the loaded cluster:

```bash
python3 experiments/overall/worldtrace/query_bell.py \
  --pd "$PD" \
  --workload data/worldtrace/workload \
  --metadata data/worldtrace/segments_meta.csv.e7indexed \
  --out outputs/worldtrace-query-leveled \
  --index both --repeats 10
```

Use the corresponding [T-Drive runner](experiments/overall/tdrive/query_bell.py)
for T-Drive. Supply an unused output directory for each run. Match the bucket
width and repeat count to the workload and protocol you intend to reproduce.

### Ablation studies

- **Indexing.** Run the same workload on the same database with
  `--index none`, `global`, `local`, and `both`.
- **ST-Compaction.** Build a separate database for each configuration under
  [compaction ablation](experiments/compaction-ablation/configs/). Query each
  database with the same workload and index settings.

### Parameter sensitivity

See [parameter configurations](experiments/parameters/) for block splitting
thresholds, level trigger ratios, and trigger weights. Use the same input
and query windows across configurations within a sweep.

Use the overall query runner for each configuration and pass the same
workload, oracle, and repeat count. For metrics beyond its timing output,
collect the counter deltas from the TiKV stores using the same measurement
boundaries in each run.

## Upstream licenses

See the notices for [TiKV](tikv/LICENSE),
[RocksDB](rocksdb/LICENSE.Apache), and
[Rust RocksDB](rust-rocksdb/LICENSE). Additional dependency notices are
kept with their source directories.
