// Copyright 2021 TiKV Project Authors. Licensed under Apache-2.0.

use std::{marker::PhantomData, time::Duration};

use api_version::{ApiV1, ApiV1Ttl, ApiV2, KvFormat};
use engine_traits::{CfName, IterOptions, DATA_KEY_PREFIX_LEN};
use kvproto::kvrpcpb::{ApiVersion, KeyRange};
use tikv_util::time::Instant;
use txn_types::{Key, KvPair};
use yatp::task::future::reschedule;

use super::{encoded::RawEncodeSnapshot, raw_mvcc::RawMvccSnapshot};
use crate::{
    coprocessor::checksum_crc64_xor,
    storage::{
        kv::{Cursor, Result, ScanMode, Snapshot},
        metrics, Statistics,
    },
};

static ST_PRUNE_EXPORT_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());


fn st_segment_in_window(value: &[u8], q: (bool, u32, u32, f32, f32, f32, f32, u32), point_truth: bool) -> bool {
    if value.len() < 32 || &value[..4] != b"Seg2" { return false; }
    let u = |off: usize| u32::from_le_bytes(value[off..off+4].try_into().unwrap());
    let f = |off: usize| f32::from_le_bytes(value[off..off+4].try_into().unwrap());
    if u(8) < q.1 || u(4) > q.2 || f(20) < q.3 || f(12) > q.5 || f(24) < q.4 || f(16) > q.6 { return false; }
    if !point_truth { return true; }
    let count = u(28) as usize;
    if value.len() != 32 + count * 12 { return false; }
    for i in 0..count {
        let off = 32 + i * 12;
        let t = u(off); let x = f(off+4); let y = f(off+8);
        if t >= q.1 && t <= q.2 && x >= q.3 && x <= q.5 && y >= q.4 && y <= q.6 { return true; }
    }
    false
}

struct StPruneGuard;
impl Drop for StPruneGuard {
    fn drop(&mut self) {
        let _export_lock = ST_PRUNE_EXPORT_LOCK.lock().unwrap();
        let values = engine_rocks::options::st_query_execution_counters();
        metrics::ST_QUERY_INDEX_ENTRIES.inc_by(values[0].saturating_sub(metrics::ST_QUERY_INDEX_ENTRIES.get()));
        metrics::ST_QUERY_TIME_CANDIDATES.inc_by(values[1].saturating_sub(metrics::ST_QUERY_TIME_CANDIDATES.get()));
        metrics::ST_QUERY_MBR_CHECKED.inc_by(values[2].saturating_sub(metrics::ST_QUERY_MBR_CHECKED.get()));
        metrics::ST_QUERY_MBR_PASSED.inc_by(values[3].saturating_sub(metrics::ST_QUERY_MBR_PASSED.get()));
        metrics::ST_QUERY_BLOCK_ACCESSES.inc_by(values[4].saturating_sub(metrics::ST_QUERY_BLOCK_ACCESSES.get()));
        metrics::ST_QUERY_BLOCK_ACCESS_SUCCESSES.inc_by(values[5].saturating_sub(metrics::ST_QUERY_BLOCK_ACCESS_SUCCESSES.get()));
        metrics::ST_QUERY_BLOCK_CACHE_HITS.inc_by(values[6].saturating_sub(metrics::ST_QUERY_BLOCK_CACHE_HITS.get()));
        metrics::ST_QUERY_BLOCK_READS.inc_by(values[7].saturating_sub(metrics::ST_QUERY_BLOCK_READS.get()));
        metrics::ST_QUERY_BLOCK_READ_BYTES.inc_by(values[8].saturating_sub(metrics::ST_QUERY_BLOCK_READ_BYTES.get()));
        metrics::ST_QUERY_FILE_UPPER_BOUND_STOPS.inc_by(values[9].saturating_sub(metrics::ST_QUERY_FILE_UPPER_BOUND_STOPS.get()));
        let (files_considered, files_skipped, blocks_examined, blocks_skipped) =
            engine_rocks::options::st_prune_counters();
        if files_considered > 0 {
            metrics::ST_PRUNE_FILES_CONSIDERED.inc_by(files_considered.saturating_sub(metrics::ST_PRUNE_FILES_CONSIDERED.get()));
        }
        if files_skipped > 0 {
            metrics::ST_PRUNE_FILES_SKIPPED.inc_by(files_skipped.saturating_sub(metrics::ST_PRUNE_FILES_SKIPPED.get()));
        }
        if blocks_examined > 0 {
            metrics::ST_PRUNE_BLOCKS_EXAMINED.inc_by(blocks_examined.saturating_sub(metrics::ST_PRUNE_BLOCKS_EXAMINED.get()));
        }
        if blocks_skipped > 0 {
            metrics::ST_PRUNE_BLOCKS_SKIPPED.inc_by(blocks_skipped.saturating_sub(metrics::ST_PRUNE_BLOCKS_SKIPPED.get()));
        }
    }
}

const MAX_TIME_SLICE: Duration = Duration::from_millis(2);
const MAX_BATCH_SIZE: usize = 1024;

// TODO: refactor to utilize generic type `KvFormat` and eliminate matching
// `api_version`.
pub enum RawStore<S: Snapshot> {
    V1(RawStoreInner<S, ApiV1>),
    V1Ttl(RawStoreInner<RawEncodeSnapshot<S, ApiV1Ttl>, ApiV1Ttl>),
    V2(RawStoreInner<RawEncodeSnapshot<RawMvccSnapshot<S>, ApiV2>, ApiV2>),
}

fn apply_st_prune_source(option: &mut IterOptions, source: &str) {
    let Some(rest) = source.strip_prefix("st_prune:") else {
        return;
    };
    let parts: Vec<&str> = rest.split(',').collect();
    if parts.len() != 7 && parts.len() != 9 {
        return;
    }
    let Ok(t_min) = parts[0].parse::<u32>() else {
        return;
    };
    let Ok(t_max) = parts[1].parse::<u32>() else {
        return;
    };
    let Ok(x_min) = parts[2].parse::<f32>() else {
        return;
    };
    let Ok(y_min) = parts[3].parse::<f32>() else {
        return;
    };
    let Ok(x_max) = parts[4].parse::<f32>() else {
        return;
    };
    let Ok(y_max) = parts[5].parse::<f32>() else {
        return;
    };
    let Ok(bucket) = parts[6].parse::<u32>() else {
        return;
    };
    option.set_st_prune_scan(true, t_min, t_max, x_min, y_min, x_max, y_max, bucket);
    let file_level = parts.len() < 9 || parts[7] != "0";
    let block_level = parts.len() < 9 || parts[8] != "0";
    option.set_st_prune_levels(file_level, block_level);
}

impl<'a, S: Snapshot> RawStore<S> {
    pub fn new(snapshot: S, api_version: ApiVersion) -> Self {
        match api_version {
            ApiVersion::V1 => RawStore::V1(RawStoreInner::new(snapshot)),
            ApiVersion::V1ttl => RawStore::V1Ttl(RawStoreInner::new(
                RawEncodeSnapshot::from_snapshot(snapshot),
            )),
            ApiVersion::V2 => RawStore::V2(RawStoreInner::new(RawEncodeSnapshot::from_snapshot(
                RawMvccSnapshot::from_snapshot(snapshot),
            ))),
        }
    }

    pub fn raw_get_key_value(
        &self,
        cf: CfName,
        key: &Key,
        stats: &mut Statistics,
    ) -> Result<Option<Vec<u8>>> {
        match self {
            RawStore::V1(inner) => inner.raw_get_key_value(cf, key, stats),
            RawStore::V1Ttl(inner) => inner.raw_get_key_value(cf, key, stats),
            RawStore::V2(inner) => inner.raw_get_key_value(cf, key, stats),
        }
    }

    pub fn raw_get_key_ttl(
        &self,
        cf: CfName,
        key: &'a Key,
        stats: &'a mut Statistics,
    ) -> Result<Option<u64>> {
        match self {
            RawStore::V1(_) => panic!("get ttl on non-ttl store"),
            RawStore::V1Ttl(inner) => inner.snapshot.get_key_ttl_cf(cf, key, stats),
            RawStore::V2(inner) => inner.snapshot.get_key_ttl_cf(cf, key, stats),
        }
    }

    pub async fn forward_raw_scan(
        &'a self,
        cf: CfName,
        start_key: &'a Key,
        end_key: Option<&'a Key>,
        limit: usize,
        statistics: &'a mut Statistics,
        key_only: bool,
        source: &str,
    ) -> Result<Vec<Result<KvPair>>> {
        let mut option = IterOptions::default();
        if let Some(end) = end_key {
            option.set_upper_bound(end.as_encoded(), DATA_KEY_PREFIX_LEN);
        }
        apply_st_prune_source(&mut option, source);
        match self {
            RawStore::V1(inner) => {
                if key_only {
                    option.set_key_only(key_only);
                }
                inner
                    .forward_raw_scan(cf, start_key, limit, statistics, option, key_only)
                    .await
            }
            RawStore::V1Ttl(inner) => {
                inner
                    .forward_raw_scan(cf, start_key, limit, statistics, option, key_only)
                    .await
            }
            RawStore::V2(inner) => {
                inner
                    .forward_raw_scan(cf, start_key, limit, statistics, option, key_only)
                    .await
            }
        }
    }

    pub async fn reverse_raw_scan(
        &'a self,
        cf: CfName,
        start_key: &'a Key,
        end_key: Option<&'a Key>,
        limit: usize,
        statistics: &'a mut Statistics,
        key_only: bool,
        source: &str,
    ) -> Result<Vec<Result<KvPair>>> {
        let mut option = IterOptions::default();
        if let Some(end) = end_key {
            option.set_lower_bound(end.as_encoded(), DATA_KEY_PREFIX_LEN);
        }
        apply_st_prune_source(&mut option, source);
        match self {
            RawStore::V1(inner) => {
                if key_only {
                    option.set_key_only(key_only);
                }
                inner
                    .reverse_raw_scan(cf, start_key, limit, statistics, option, key_only)
                    .await
            }
            RawStore::V1Ttl(inner) => {
                inner
                    .reverse_raw_scan(cf, start_key, limit, statistics, option, key_only)
                    .await
            }
            RawStore::V2(inner) => {
                inner
                    .reverse_raw_scan(cf, start_key, limit, statistics, option, key_only)
                    .await
            }
        }
    }

    pub async fn raw_checksum_ranges(
        &'a self,
        cf: CfName,
        ranges: &[KeyRange],
        statistics: &'a mut Vec<Statistics>,
    ) -> Result<(u64, u64, u64)> {
        match self {
            RawStore::V1(inner) => inner.raw_checksum_ranges(cf, ranges, statistics).await,
            RawStore::V1Ttl(inner) => inner.raw_checksum_ranges(cf, ranges, statistics).await,
            RawStore::V2(inner) => inner.raw_checksum_ranges(cf, ranges, statistics).await,
        }
    }
}

pub struct RawStoreInner<S: Snapshot, F: KvFormat> {
    snapshot: S,
    _phantom: PhantomData<F>,
}

impl<'a, S: Snapshot, F: KvFormat> RawStoreInner<S, F> {
    pub fn new(snapshot: S) -> Self {
        RawStoreInner {
            snapshot,
            _phantom: PhantomData,
        }
    }

    pub fn raw_get_key_value(
        &self,
        cf: CfName,
        key: &Key,
        stats: &mut Statistics,
    ) -> Result<Option<Vec<u8>>> {
        // no scan_count for this kind of op.
        let key_len = key.as_encoded().len();
        self.snapshot.get_cf(cf, key).map(|value| {
            stats.data.flow_stats.read_keys = 1;
            stats.data.flow_stats.read_bytes =
                key_len + value.as_ref().map(|v| v.len()).unwrap_or(0);
            value
        })
    }

    /// Scan raw keys in [`start_key`, `end_key`), returns at most `limit` keys.
    /// If `end_key` is `None`, it means unbounded.
    ///
    /// If `key_only` is true, the value corresponding to the key will not be
    /// read. Only scanned keys will be returned.
    pub async fn forward_raw_scan(
        &'a self,
        cf: CfName,
        start_key: &'a Key,
        limit: usize,
        statistics: &'a mut Statistics,
        option: IterOptions,
        key_only: bool,
    ) -> Result<Vec<Result<KvPair>>> {
        if limit == 0 {
            return Ok(vec![]);
        }
        let st_window = option.st_prune_scan();
        let point_truth = std::env::var("ST_QUERY_SEMANTICS").unwrap_or_else(|_| "points".to_owned()) == "points";
        let _st_guard = if st_window.is_some() {
            Some(StPruneGuard)
        } else {
            None
        };
        let mut cursor = Cursor::new(self.snapshot.iter(cf, option)?, ScanMode::Forward, false);
        let statistics = statistics.mut_cf_statistics(cf);
        if !cursor.seek(start_key, statistics)? {
            return Ok(vec![]);
        }
        let mut pairs = vec![];
        let mut row_count = 0;
        let mut time_slice_start = Instant::now();
        while cursor.valid()? {
            row_count += 1;
            if row_count >= MAX_BATCH_SIZE {
                if time_slice_start.saturating_elapsed() > MAX_TIME_SLICE {
                    reschedule().await;
                    time_slice_start = Instant::now();
                }
                row_count = 0;
            }
            if let Some(window) = st_window {
                if !st_segment_in_window(cursor.value(statistics), window, point_truth) {
                    cursor.next(statistics);
                    continue;
                }
            }
            pairs.push(Ok((cursor.key(statistics).to_owned(),
                if key_only { vec![] } else { cursor.value(statistics).to_owned() })));
            if pairs.len() < limit {
                cursor.next(statistics);
            } else {
                break;
            }
        }
        Ok(pairs)
    }

    /// Scan raw keys in [`end_key`, `start_key`) in reverse order, returns at
    /// most `limit` keys. If `start_key` is `None`, it means it's unbounded.
    ///
    /// If `key_only` is true, the value
    /// corresponding to the key will not be read out. Only scanned keys will be
    /// returned.
    pub async fn reverse_raw_scan(
        &'a self,
        cf: CfName,
        start_key: &'a Key,
        limit: usize,
        statistics: &'a mut Statistics,
        option: IterOptions,
        key_only: bool,
    ) -> Result<Vec<Result<KvPair>>> {
        if limit == 0 {
            return Ok(vec![]);
        }
        let st_window = option.st_prune_scan();
        let point_truth = std::env::var("ST_QUERY_SEMANTICS").unwrap_or_else(|_| "points".to_owned()) == "points";
        let _st_guard = if st_window.is_some() {
            Some(StPruneGuard)
        } else {
            None
        };
        let mut cursor = Cursor::new(self.snapshot.iter(cf, option)?, ScanMode::Backward, false);
        let statistics = statistics.mut_cf_statistics(cf);
        if !cursor.reverse_seek(start_key, statistics)? {
            return Ok(vec![]);
        }
        let mut pairs = vec![];
        let mut row_count = 0;
        let mut time_slice_start = Instant::now();
        while cursor.valid()? {
            row_count += 1;
            if row_count >= MAX_BATCH_SIZE {
                if time_slice_start.saturating_elapsed() > MAX_TIME_SLICE {
                    reschedule().await;
                    time_slice_start = Instant::now();
                }
                row_count = 0;
            }
            if let Some(window) = st_window {
                if !st_segment_in_window(cursor.value(statistics), window, point_truth) {
                    cursor.prev(statistics);
                    continue;
                }
            }
            pairs.push(Ok((cursor.key(statistics).to_owned(),
                if key_only { vec![] } else { cursor.value(statistics).to_owned() })));
            if pairs.len() < limit {
                cursor.prev(statistics);
            } else {
                break;
            }
        }
        Ok(pairs)
    }

    pub async fn raw_checksum_ranges(
        &'a self,
        cf: CfName,
        ranges: &[KeyRange],
        statistics: &'a mut Vec<Statistics>,
    ) -> Result<(u64, u64, u64)> {
        let mut total_bytes = 0;
        let mut total_kvs = 0;
        let digest = crc64fast::Digest::new();
        let mut checksum: u64 = 0;
        let mut row_count = 0;
        let mut time_slice_start = Instant::now();
        for r in ranges {
            let mut stats = Statistics::default();
            let cf_stats = stats.mut_cf_statistics(cf);
            let mut opts = IterOptions::new(None, None, false);
            opts.set_upper_bound(r.get_end_key(), DATA_KEY_PREFIX_LEN);
            let mut cursor = Cursor::new(self.snapshot.iter(cf, opts)?, ScanMode::Forward, false);
            cursor.seek(&Key::from_encoded(r.get_start_key().to_vec()), cf_stats)?;
            while cursor.valid()? {
                row_count += 1;
                if row_count >= MAX_BATCH_SIZE {
                    if time_slice_start.saturating_elapsed() > MAX_TIME_SLICE {
                        reschedule().await;
                        time_slice_start = Instant::now();
                    }
                    row_count = 0;
                }
                // Calculate checksum on user key, as timestamp is not visible on client side.
                let v = cursor.value(cf_stats);
                let (raw_key, _) =
                    F::decode_raw_key_owned(Key::from_encoded_slice(cursor.key(cf_stats)), true)?;
                checksum = checksum_crc64_xor(checksum, digest.clone(), &raw_key, v);
                total_kvs += 1;
                total_bytes += raw_key.len() + v.len();
                cursor.next(cf_stats);
            }
            statistics.push(stats);
        }
        Ok((checksum, total_kvs, total_bytes as u64))
    }
}
