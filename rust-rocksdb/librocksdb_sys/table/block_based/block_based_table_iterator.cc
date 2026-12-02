//  Copyright (c) 2011-present, Facebook, Inc.  All rights reserved.
//  This source code is licensed under both the GPLv2 (found in the
//  COPYING file in the root directory) and Apache 2.0 License
//  (found in the LICENSE.Apache file in the root directory).
//
// Copyright (c) 2011 The LevelDB Authors. All rights reserved.
// Use of this source code is governed by a BSD-style license that can be
// found in the LICENSE file. See the AUTHORS file for names of contributors.
#include "table/block_based/block_based_table_iterator.h"

#include <chrono>

#include "db/dbformat.h"
#include "table/format.h"
#include "table/block_based/block.h"
#include "table/st_meta_user_key.h"

namespace ROCKSDB_NAMESPACE {

namespace {

inline bool IsStLocalPruneShortCircuited(const ReadOptions& ro) {
  const auto& q = ro.experimental_st_prune_scan;
  return q.enable &&
         q.file_level_overlap_result == STPruneResult::kContains;
}

inline bool StPruneNeedsMaterializedDataBlock(const ReadOptions& ro) {
  const auto& q = ro.experimental_st_prune_scan;
  return q.enable &&
         (q.key_level_enable || q.value_level_point_truth_enable);
}

// Env-var controlled switches for ablation experiments.
// ST_DISABLE_FORWARD_TRUNCATION=1 → skip block-level t_max/MBR disjoint check
// ST_DISABLE_BACKWARD_TRUNCATION=1 → skip bucket_id early termination
static bool StDisableForwardTruncation() {
  const char* v = std::getenv("ST_DISABLE_FORWARD_TRUNCATION");
  return v != nullptr && v[0] == '1' && v[1] == '\0';
}
static bool StDisableBackwardTruncation() {
  const char* v = std::getenv("ST_DISABLE_BACKWARD_TRUNCATION");
  return v != nullptr && v[0] == '1' && v[1] == '\0';
}

void SeekStPruneIndexForScan(const ReadOptions& ro,
                             InternalIteratorBase<IndexValue>* index_iter) {
  const auto& q = ro.experimental_st_prune_scan;
  if (!q.enable || !q.block_level_enable ||
      !q.block_level_index_seek_lower_bound_enable) {
    index_iter->SeekToFirst();
    return;
  }
  std::string user_key;
  AppendStPruneSeekLowerBoundUserKey(
      q.t_min, q.event_time_bucket_width_sec, q.event_time_bucket_lookback,
      3600.0, 149, q.event_time_bucket_lookback,
      StUserKeySchemaPrefersTmanSt(), &user_key);
  std::string ikey;
  AppendInternalKey(
      &ikey, ParsedInternalKey(user_key, kMaxSequenceNumber, kValueTypeForSeek));
  index_iter->Seek(ikey);
}

// Check whether the index separator key's bucket_id exceeds the query's
// maximum bucket_id. If so, all subsequent blocks start after the query
// window (keys are sorted by bucket_id) and we can safely stop.
// Returns true when iteration should stop.
//
// RocksDB may shorten the index separator key. When two adjacent data blocks
// have different bucket_ids, the separator placed between them may be shorter
// than 6 bytes. We handle this by extracting a conservative lower bound from
// the available bytes and comparing it to max_query_bucket.
inline bool IndexBucketPastQueryWindow(const Slice& index_separator_key,
                                        const ReadOptions::ExperimentalSpatioTemporalPruneScan& q) {
  if (q.event_time_bucket_width_sec == 0) {
    return false;  // no bucket width configured, cannot optimize
  }
  const Slice uk = UserKeyFromIteratorKey(index_separator_key);
  if (uk.size() < 2) return false;
  const unsigned char magic = static_cast<unsigned char>(uk.data()[0]);
  if (magic != kSpatioTemporalSegmentKeyTzidMagic) {
    return false;  // not E7, skip optimization
  }
  const unsigned char* p = reinterpret_cast<const unsigned char*>(uk.data());
  const uint32_t max_query_bucket = q.t_max / q.event_time_bucket_width_sec;
  // E7 segment key: bucket_id at bytes [1:5) big-endian.
  // Shortened separators are padded with zero to form a lower bound
  // for keys in subsequent blocks (not the current block).
  // boundary — reconstruct a conservative lower bound: pad missing lower
  // bytes with 0x00. The true next-block bucket_id is >= this lower bound.
  uint32_t bucket_id_lower = 0;
  for (size_t i = 1; i < 5; ++i) {
    bucket_id_lower <<= 8;
    if (i < uk.size()) {
      bucket_id_lower |= static_cast<uint32_t>(p[i]);
    }
    // else: pad with 0x00 (missing lower bytes → conservative lower bound)
  }
  return bucket_id_lower > max_query_bucket;
}

void AdvanceIndexPastPrunedForward(
    const ReadOptions& ro, InternalIteratorBase<IndexValue>* index_iter,
    bool skip_prefix_max_backward) {
  if (!ro.experimental_st_prune_scan.enable) {
    return;  // ST prune disabled: nothing to advance
  }
  // ── Forward truncation via prefix_max_t_end ──────────────────────
  // Each index entry carries prefix_max_t_end = max{t_end of all blocks
  // before this one}. If at the Seek landing position this value is
  // strictly less than q.t_min, every preceding block ends before the
  // query and we can safely start from here. Otherwise, a long segment
  // starting in an earlier bucket may extend into the query window, so
  // walk backward one entry at a time until we find a safe position.
  //
  // IMPORTANT: this backward walk is ONLY correct for initial positioning
  // (after Seek/SeekToFirst). During forward iteration (FindBlockForward),
  // the iterator is already past the safe starting point and walking
  // backward would re-process already-read blocks. Use
  // skip_prefix_max_backward=true from forward-iteration call sites.
  if (!skip_prefix_max_backward &&
      index_iter->Valid() && ro.experimental_st_prune_scan.enable &&
      ro.experimental_st_prune_scan.block_level_enable &&
      !IsStLocalPruneShortCircuited(ro) && !StDisableForwardTruncation()) {
    const IndexValue& first = index_iter->value();
    if (first.has_st_meta &&
        first.st_meta.prefix_max_t_end >= ro.experimental_st_prune_scan.t_min) {
      // Binary-search backward to the first entry whose data block can overlap:
      // prefix_max_t_end is monotonically non-decreasing, so the rightmost entry
      // with prefix_max_t_end < q.t_min is the safe starting position (all
      // blocks before it end strictly before the query). The first entry
      // (prefix_max=0) remains the always-safe fallback.
      static_cast<IndexBlockIter*>(index_iter)
          ->SeekToFirstPotentialOverlap(ro.experimental_st_prune_scan.t_min);
    }
  }
  // ── Per-entry forward pruning + backward truncation ──────────────
  while (index_iter->Valid()) {
    // ST overlap check: always active in Local index (every index entry
    // must pass time+space overlap before its data block is decompressed).
    // Controlled by block_level_enable, not by ST_DISABLE_FORWARD_TRUNCATION
    // (which only disables the prefix_max_t_end backward walk above).
    bool do_forward_check = ro.experimental_st_prune_scan.enable &&
                            ro.experimental_st_prune_scan.block_level_enable &&
                            !IsStLocalPruneShortCircuited(ro);
    const auto t0 = std::chrono::steady_clock::now();
    const IndexValue& v = index_iter->value();
    const auto& q = ro.experimental_st_prune_scan;
    if (q.block_level_index_entries_examined != nullptr) {
      ++(*q.block_level_index_entries_examined);
    }
    auto record_prune_ns = [&] {
      if (q.block_level_index_prune_ns != nullptr) {
        *q.block_level_index_prune_ns += static_cast<uint64_t>(
            std::chrono::duration_cast<std::chrono::nanoseconds>(
                std::chrono::steady_clock::now() - t0)
                .count());
      }
    };
    if (!v.has_st_meta) {
      if (q.block_level_index_stops_missing_meta != nullptr) {
        ++(*q.block_level_index_stops_missing_meta);
      }
      record_prune_ns();
      break;
    }
    const auto& m = v.st_meta;
    if (do_forward_check &&
        (m.t_max < q.t_min || m.t_min > q.t_max || m.x_max < q.x_min ||
         m.x_min > q.x_max || m.y_max < q.y_min || m.y_min > q.y_max)) {
      if (q.block_level_index_entries_skipped_st_disjoint != nullptr) {
        ++(*q.block_level_index_entries_skipped_st_disjoint);
      }
      record_prune_ns();
      // The separator bounds subsequent blocks, not this block. Only use
      // it after independently proving the current block is disjoint.
      if (!StDisableBackwardTruncation() &&
          IndexBucketPastQueryWindow(index_iter->key(), q)) {
        static_cast<IndexBlockIter*>(index_iter)->Invalidate(Status::OK());
        return;
      }
      index_iter->Next();
      continue;
    }
    record_prune_ns();
    break;
  }
}

}  // namespace

void BlockBasedTableIterator::SeekToFirst() { SeekImpl(nullptr, false); }

void BlockBasedTableIterator::Seek(const Slice& target) {
  SeekImpl(&target, true);
}

void BlockBasedTableIterator::SeekSecondPass(const Slice* target) {
  AsyncInitDataBlock(/*is_first_pass=*/false);

  if (target) {
    block_iter_.Seek(*target);
  } else {
    block_iter_.SeekToFirst();
  }
  FindKeyForward();

  CheckOutOfBound();

  if (target) {
    assert(!Valid() || icomp_.Compare(*target, key()) <= 0);
  }
  if (target == nullptr && read_options_.experimental_st_prune_scan.enable &&
      (read_options_.experimental_st_prune_scan.key_level_enable ||
       read_options_.experimental_st_prune_scan.value_level_point_truth_enable) &&
      !IsStLocalPruneShortCircuited(read_options_) && Valid()) {
    st_prune_key_level_forward_active_ = true;
  }
}

void BlockBasedTableIterator::SeekImpl(const Slice* target,
                                       bool async_prefetch) {
  // TODO(hx235): set `seek_key_prefix_for_readahead_trimming_`
  // even when `target == nullptr` that is when `SeekToFirst()` is called
  st_prune_key_level_forward_active_ = false;
  if (!multi_scan_status_.ok()) {
    return;
  }

  // MultiScan requires an explicit seek key — SeekToFirst() is not supported
  if (multi_scan_read_set_ && !target) {
    multi_scan_status_ = Status::InvalidArgument("No seek key for MultiScan");
    RecordTick(table_->GetStatistics(), MULTISCAN_SEEK_ERRORS);
    return;
  }

  if (target != nullptr && prefix_extractor_ &&
      read_options_.prefix_same_as_start) {
    const Slice& seek_user_key = ExtractUserKey(*target);
    seek_key_prefix_for_readahead_trimming_ =
        prefix_extractor_->InDomain(seek_user_key)
            ? prefix_extractor_->Transform(seek_user_key).ToString()
            : "";
  }

  bool is_first_pass = !async_read_in_progress_;

  if (!is_first_pass) {
    SeekSecondPass(target);
    return;
  }

  ResetBlockCacheLookupVar();

  bool autotune_readaheadsize =
      read_options_.auto_readahead_size &&
      (read_options_.iterate_upper_bound || read_options_.prefix_same_as_start);

  if (autotune_readaheadsize && !multi_scan_read_set_ &&
      table_->get_rep()->table_options.block_cache.get() &&
      direction_ == IterDirection::kForward) {
    readahead_cache_lookup_ = true;
  }

  is_out_of_bound_ = false;
  is_at_first_key_from_index_ = false;
  seek_stat_state_ = kNone;
  bool filter_checked = false;
  if (target &&
      !CheckPrefixMayMatch(*target, IterDirection::kForward, &filter_checked)) {
    ResetDataIter();
    RecordTick(table_->GetStatistics(), is_last_level_
                                            ? LAST_LEVEL_SEEK_FILTERED
                                            : NON_LAST_LEVEL_SEEK_FILTERED);
    return;
  }
  if (filter_checked) {
    seek_stat_state_ = kFilterUsed;
    RecordTick(table_->GetStatistics(), is_last_level_
                                            ? LAST_LEVEL_SEEK_FILTER_MATCH
                                            : NON_LAST_LEVEL_SEEK_FILTER_MATCH);
  }

  bool need_seek_index = true;

  //  In case of readahead_cache_lookup_, index_iter_ could change to find the
  //  readahead size in BlockCacheLookupForReadAheadSize so it needs to
  //  reseek.
  // MultiScan must always go through index_iter_->Seek() so that
  // MultiScanIndexIterator can update its scan range tracking state.
  if (!multi_scan_read_set_ && IsIndexAtCurr() &&
      block_iter_points_to_real_block_ && block_iter_.Valid()) {
    // Reseek.
    prev_block_offset_ = index_iter_->value().handle.offset();

    if (target) {
      // We can avoid an index seek if:
      // 1. The new seek key is larger than the current key
      // 2. The new seek key is within the upper bound of the block
      // Since we don't necessarily know the internal key for either
      // the current key or the upper bound, we check user keys and
      // exclude the equality case. Considering internal keys can
      // improve for the boundary cases, but it would complicate the
      // code.
      if (user_comparator_.Compare(ExtractUserKey(*target),
                                   block_iter_.user_key()) > 0 &&
          user_comparator_.Compare(ExtractUserKey(*target),
                                   index_iter_->user_key()) < 0) {
        need_seek_index = false;
      }
    }
  }

  if (need_seek_index) {
    if (target) {
      // ST-LSM suffix-max forward cutoff: setup before index Seek.
      // Controlled by block_level_index_suffix_max_stops != nullptr.
      if (read_options_.experimental_st_prune_scan.enable &&
          table_->get_rep()->table_options
              .experimental_spatio_temporal_meta_in_index_value &&
          read_options_.experimental_st_prune_scan
              .block_level_index_suffix_max_stops != nullptr) {
        auto* ib_iter = static_cast<IndexBlockIter*>(index_iter_.get());
        ib_iter->EnsureSuffixMaxComputed();
        ib_iter->SetQueryStartTimeForSuffixMax(
            read_options_.experimental_st_prune_scan.t_min,
            read_options_.experimental_st_prune_scan
                .block_level_index_suffix_max_stops);
      }
      index_iter_->Seek(*target);
    } else {
      SeekStPruneIndexForScan(read_options_, index_iter_.get());
      // A long segment may overlap the query even when its start bucket
      // precedes every seek key in this file. Recover before prefix search.
      if (!index_iter_->Valid() && index_iter_->status().ok() &&
          read_options_.experimental_st_prune_scan.enable) {
        index_iter_->SeekToFirst();
      }
    }
    is_index_at_curr_block_ = true;
    if (!index_iter_->Valid()) {
      ResetDataIter();
      return;
    }
    if (target == nullptr &&
        !IsStLocalPruneShortCircuited(read_options_)) {
      AdvanceIndexPastPrunedForward(read_options_, index_iter_.get(),
                                     /*skip_prefix_max_backward=*/false);
      if (!index_iter_->Valid()) {
        ResetDataIter();
        return;
      }
    }
  }

  // After reseek, index_iter_ point to the right key i.e. target in
  // case of readahead_cache_lookup_. So index_iter_ can be used directly.
  IndexValue v = index_iter_->value();
  const bool same_block = block_iter_points_to_real_block_ &&
                          v.handle.offset() == prev_block_offset_;

  if (!v.first_internal_key.empty() && !same_block &&
      (!target || icomp_.Compare(*target, v.first_internal_key) <= 0) &&
      allow_unprepared_value_ && !StPruneNeedsMaterializedDataBlock(read_options_)) {
    // Index contains the first key of the block, and it's >= target.
    // We can defer reading the block.
    is_at_first_key_from_index_ = true;
    // ResetDataIter() will invalidate block_iter_. Thus, there is no need to
    // call CheckDataBlockWithinUpperBound() to check for iterate_upper_bound
    // as that will be done later when the data block is actually read.
    ResetDataIter();
  } else {
    // Need to use the data block.
    if (!same_block) {
      if (read_options_.async_io && async_prefetch && !multi_scan_read_set_) {
        AsyncInitDataBlock(/*is_first_pass=*/true);
        if (async_read_in_progress_) {
          // Status::TryAgain indicates asynchronous request for retrieval of
          // data blocks has been submitted. So it should return at this point
          // and Seek should be called again to retrieve the requested block
          // and execute the remaining code.
          return;
        }
      } else {
        InitDataBlock();
        if (multi_scan_read_set_ && !block_iter_points_to_real_block_) {
          // MultiScan InitDataBlock failed (e.g., prefetch limit or IO error)
          return;
        }
      }
    } else {
      // When the user does a reseek, the iterate_upper_bound might have
      // changed. CheckDataBlockWithinUpperBound() needs to be called
      // explicitly if the reseek ends up in the same data block.
      // If the reseek ends up in a different block, InitDataBlock() will do
      // the iterator upper bound check.
      CheckDataBlockWithinUpperBound();
    }

    if (target) {
      block_iter_.Seek(*target);
    } else {
      block_iter_.SeekToFirst();
    }
    FindKeyForward();
  }

  CheckOutOfBound();

  if (target) {
    // MultiScan uses user-key separators in its index, so after a reseek
    // with the same user key but a different sequence number (e.g., from
    // max_sequential_skip_in_iterations), the data block entry may appear
    // "before" the target in internal key order. The user-key invariant
    // still holds and the iteration is correct because DBIter will skip
    // remaining same-user-key entries.
    assert(multi_scan_read_set_ || !Valid() ||
           icomp_.Compare(*target, key()) <= 0);
  }
  if (target == nullptr && read_options_.experimental_st_prune_scan.enable &&
      (read_options_.experimental_st_prune_scan.key_level_enable ||
       read_options_.experimental_st_prune_scan.value_level_point_truth_enable) &&
      !IsStLocalPruneShortCircuited(read_options_) && Valid()) {
    st_prune_key_level_forward_active_ = true;
  }
}

void BlockBasedTableIterator::SeekForPrev(const Slice& target) {
  ResetMultiScan();
  st_prune_key_level_forward_active_ = false;
  direction_ = IterDirection::kBackward;
  ResetBlockCacheLookupVar();
  is_out_of_bound_ = false;
  is_at_first_key_from_index_ = false;
  seek_stat_state_ = kNone;
  bool filter_checked = false;
  // For now totally disable prefix seek in auto prefix mode because we don't
  // have logic
  if (!CheckPrefixMayMatch(target, IterDirection::kBackward, &filter_checked)) {
    ResetDataIter();
    RecordTick(table_->GetStatistics(), is_last_level_
                                            ? LAST_LEVEL_SEEK_FILTERED
                                            : NON_LAST_LEVEL_SEEK_FILTERED);
    return;
  }
  if (filter_checked) {
    seek_stat_state_ = kFilterUsed;
    RecordTick(table_->GetStatistics(), is_last_level_
                                            ? LAST_LEVEL_SEEK_FILTER_MATCH
                                            : NON_LAST_LEVEL_SEEK_FILTER_MATCH);
  }

  SavePrevIndexValue();

  // Call Seek() rather than SeekForPrev() in the index block, because the
  // target data block will likely to contain the position for `target`, the
  // same as Seek(), rather than than before.
  // For example, if we have three data blocks, each containing two keys:
  //   [2, 4]  [6, 8] [10, 12]
  //  (the keys in the index block would be [4, 8, 12])
  // and the user calls SeekForPrev(7), we need to go to the second block,
  // just like if they call Seek(7).
  // The only case where the block is difference is when they seek to a position
  // in the boundary. For example, if they SeekForPrev(5), we should go to the
  // first block, rather than the second. However, we don't have the information
  // to distinguish the two unless we read the second block. In this case, we'll
  // end up with reading two blocks.
  index_iter_->Seek(target);
  is_index_at_curr_block_ = true;

  if (!index_iter_->Valid()) {
    auto seek_status = index_iter_->status();
    // Check for IO error
    if (!seek_status.IsNotFound() && !seek_status.ok()) {
      ResetDataIter();
      return;
    }

    // With prefix index, Seek() returns NotFound if the prefix doesn't exist
    if (seek_status.IsNotFound()) {
      // Any key less than the target is fine for prefix seek
      ResetDataIter();
      return;
    } else {
      index_iter_->SeekToLast();
    }
    // Check for IO error
    if (!index_iter_->Valid()) {
      ResetDataIter();
      return;
    }
  }

  InitDataBlock();

  block_iter_.SeekForPrev(target);

  FindKeyBackward();
  CheckDataBlockWithinUpperBound();
  assert(!block_iter_.Valid() ||
         icomp_.Compare(target, block_iter_.key()) >= 0);
}

void BlockBasedTableIterator::SeekToLast() {
  ResetMultiScan();
  st_prune_key_level_forward_active_ = false;
  direction_ = IterDirection::kBackward;
  ResetBlockCacheLookupVar();
  is_out_of_bound_ = false;
  is_at_first_key_from_index_ = false;
  seek_stat_state_ = kNone;

  SavePrevIndexValue();

  index_iter_->SeekToLast();
  is_index_at_curr_block_ = true;

  if (!index_iter_->Valid()) {
    ResetDataIter();
    return;
  }

  InitDataBlock();
  block_iter_.SeekToLast();
  FindKeyBackward();
  CheckDataBlockWithinUpperBound();
}

void BlockBasedTableIterator::Next() {
  assert(Valid());
  if (is_at_first_key_from_index_ && !MaterializeCurrentBlock()) {
    assert(!multi_scan_read_set_);
    return;
  }
  assert(block_iter_points_to_real_block_);
  block_iter_.Next();
  FindKeyForward();
  CheckOutOfBound();
}

bool BlockBasedTableIterator::NextAndGetResult(IterateResult* result) {
  Next();
  bool is_valid = Valid();
  if (is_valid) {
    result->key = key();
    result->bound_check_result = UpperBoundCheckResult();
    result->value_prepared = !is_at_first_key_from_index_;
  }
  return is_valid;
}

void BlockBasedTableIterator::Prev() {
  if ((readahead_cache_lookup_ && !IsIndexAtCurr()) || multi_scan_read_set_) {
    ResetMultiScan();
    // In case of readahead_cache_lookup_, index_iter_ has moved forward. So we
    // need to reseek the index_iter_ to point to current block by using
    // block_iter_'s key.
    if (Valid()) {
      ResetBlockCacheLookupVar();
      direction_ = IterDirection::kBackward;
      Slice last_key = key();

      index_iter_->Seek(last_key);
      is_index_at_curr_block_ = true;

      // Check for IO error.
      if (!index_iter_->Valid()) {
        ResetDataIter();
        return;
      }
    }

    if (!Valid()) {
      ResetDataIter();
      return;
    }
  }

  ResetBlockCacheLookupVar();
  if (is_at_first_key_from_index_) {
    is_at_first_key_from_index_ = false;

    index_iter_->Prev();
    if (!index_iter_->Valid()) {
      return;
    }

    InitDataBlock();
    block_iter_.SeekToLast();
  } else {
    assert(block_iter_points_to_real_block_);
    block_iter_.Prev();
  }

  FindKeyBackward();
}

void BlockBasedTableIterator::InitDataBlock() {
  // MultiScan path: load block from ReadSet
  if (multi_scan_read_set_) {
    BlockHandle data_block_handle = index_iter_->value().handle;
    if (!block_iter_points_to_real_block_ ||
        data_block_handle.offset() != prev_block_offset_) {
      if (block_iter_points_to_real_block_) {
        ResetDataIter();
      }
      size_t rs_idx = multi_scan_index_iter_->current_read_set_index();
      if (rs_idx >= prefetch_max_idx_) {
        if (multi_scan_index_iter_->GetMaxPrefetchSize() == 0) {
          // max_prefetch_size is not set, treat as end of file
          return;
        } else {
          // max_prefetch_size is set, treat as error
          multi_scan_status_ = Status::PrefetchLimitReached();
          return;
        }
      }
      CachableEntry<Block> block_entry;
      multi_scan_status_ =
          multi_scan_read_set_->ReadIndex(rs_idx, &block_entry);
      if (!multi_scan_status_.ok()) {
        return;
      }
      table_->NewDataBlockIterator<DataBlockIter>(read_options_, block_entry,
                                                  &block_iter_, Status::OK());
      block_iter_points_to_real_block_ = true;
      prev_block_offset_ = data_block_handle.offset();
      CheckDataBlockWithinUpperBound();
    }
    return;
  }

  // Regular path
  BlockHandle data_block_handle;
  bool is_in_cache = false;
  bool use_block_cache_for_lookup = true;

  if (DoesContainBlockHandles()) {
    data_block_handle = block_handles_->front().handle_;
    is_in_cache = block_handles_->front().is_cache_hit_;
    use_block_cache_for_lookup = false;
  } else {
    data_block_handle = index_iter_->value().handle;
  }

  if (!block_iter_points_to_real_block_ ||
      data_block_handle.offset() != prev_block_offset_ ||
      // if previous attempt of reading the block missed cache, try again
      block_iter_.status().IsIncomplete()) {
    if (block_iter_points_to_real_block_) {
      ResetDataIter();
    }

    bool is_for_compaction =
        lookup_context_.caller == TableReaderCaller::kCompaction;

    // Initialize Data Block From CacheableEntry.
    if (is_in_cache) {
      Status s;
      block_iter_.Invalidate(Status::OK());
      table_->NewDataBlockIterator<DataBlockIter>(
          read_options_, (block_handles_->front().cachable_entry_).As<Block>(),
          &block_iter_, s);
    } else {
      auto* rep = table_->get_rep();

      std::function<void(bool, uint64_t&, uint64_t&)> readaheadsize_cb =
          nullptr;
      if (readahead_cache_lookup_) {
        readaheadsize_cb = std::bind(
            &BlockBasedTableIterator::BlockCacheLookupForReadAheadSize, this,
            std::placeholders::_1, std::placeholders::_2,
            std::placeholders::_3);
      }

      // Prefetch additional data for range scans (iterators).
      // Implicit auto readahead:
      //   Enabled after 2 sequential IOs when ReadOptions.readahead_size == 0.
      // Explicit user requested readahead:
      //   Enabled from the very first IO when ReadOptions.readahead_size is
      //   set.
      block_prefetcher_.PrefetchIfNeeded(
          rep, data_block_handle, read_options_.readahead_size,
          is_for_compaction,
          /*no_sequential_checking=*/false, read_options_, readaheadsize_cb,
          read_options_.async_io);

      Status s;
      table_->NewDataBlockIterator<DataBlockIter>(
          read_options_, data_block_handle, &block_iter_, BlockType::kData,
          /*get_context=*/nullptr, &lookup_context_,
          block_prefetcher_.prefetch_buffer(),
          /*for_compaction=*/is_for_compaction, /*async_read=*/false, s,
          use_block_cache_for_lookup);
    }
    block_iter_points_to_real_block_ = true;

    CheckDataBlockWithinUpperBound();
    if (!is_for_compaction &&
        (seek_stat_state_ & kDataBlockReadSinceLastSeek) == 0) {
      RecordTick(table_->GetStatistics(), is_last_level_
                                              ? LAST_LEVEL_SEEK_DATA
                                              : NON_LAST_LEVEL_SEEK_DATA);
      seek_stat_state_ = static_cast<SeekStatState>(
          seek_stat_state_ | kDataBlockReadSinceLastSeek | kReportOnUseful);
    }
  }
}

void BlockBasedTableIterator::AsyncInitDataBlock(bool is_first_pass) {
  BlockHandle data_block_handle;
  bool is_for_compaction =
      lookup_context_.caller == TableReaderCaller::kCompaction;
  if (is_first_pass) {
    data_block_handle = index_iter_->value().handle;
    if (!block_iter_points_to_real_block_ ||
        data_block_handle.offset() != prev_block_offset_ ||
        // if previous attempt of reading the block missed cache, try again
        block_iter_.status().IsIncomplete()) {
      if (block_iter_points_to_real_block_) {
        ResetDataIter();
      }
      auto* rep = table_->get_rep();

      std::function<void(bool, uint64_t&, uint64_t&)> readaheadsize_cb =
          nullptr;
      if (readahead_cache_lookup_) {
        readaheadsize_cb = std::bind(
            &BlockBasedTableIterator::BlockCacheLookupForReadAheadSize, this,
            std::placeholders::_1, std::placeholders::_2,
            std::placeholders::_3);
      }

      // Prefetch additional data for range scans (iterators).
      // Implicit auto readahead:
      //   Enabled after 2 sequential IOs when ReadOptions.readahead_size == 0.
      // Explicit user requested readahead:
      //   Enabled from the very first IO when ReadOptions.readahead_size is
      //   set.
      // In case of async_io with Implicit readahead, block_prefetcher_ will
      // always the create the prefetch buffer by setting no_sequential_checking
      // = true.
      block_prefetcher_.PrefetchIfNeeded(
          rep, data_block_handle, read_options_.readahead_size,
          is_for_compaction, /*no_sequential_checking=*/read_options_.async_io,
          read_options_, readaheadsize_cb, read_options_.async_io);

      Status s;
      table_->NewDataBlockIterator<DataBlockIter>(
          read_options_, data_block_handle, &block_iter_, BlockType::kData,
          /*get_context=*/nullptr, &lookup_context_,
          block_prefetcher_.prefetch_buffer(),
          /*for_compaction=*/is_for_compaction, /*async_read=*/true, s,
          /*use_block_cache_for_lookup=*/true);

      if (s.IsTryAgain()) {
        async_read_in_progress_ = true;
        return;
      }
    }
  } else {
    // Second pass will call the Poll to get the data block which has been
    // requested asynchronously.
    bool is_in_cache = false;

    if (DoesContainBlockHandles()) {
      data_block_handle = block_handles_->front().handle_;
      is_in_cache = block_handles_->front().is_cache_hit_;
    } else {
      data_block_handle = index_iter_->value().handle;
    }

    Status s;
    // Initialize Data Block From CacheableEntry.
    if (is_in_cache) {
      block_iter_.Invalidate(Status::OK());
      table_->NewDataBlockIterator<DataBlockIter>(
          read_options_, (block_handles_->front().cachable_entry_).As<Block>(),
          &block_iter_, s);
    } else {
      table_->NewDataBlockIterator<DataBlockIter>(
          read_options_, data_block_handle, &block_iter_, BlockType::kData,
          /*get_context=*/nullptr, &lookup_context_,
          block_prefetcher_.prefetch_buffer(),
          /*for_compaction=*/is_for_compaction, /*async_read=*/false, s,
          /*use_block_cache_for_lookup=*/false);
    }
  }
  block_iter_points_to_real_block_ = true;
  CheckDataBlockWithinUpperBound();

  if (!is_for_compaction &&
      (seek_stat_state_ & kDataBlockReadSinceLastSeek) == 0) {
    RecordTick(table_->GetStatistics(), is_last_level_
                                            ? LAST_LEVEL_SEEK_DATA
                                            : NON_LAST_LEVEL_SEEK_DATA);
    seek_stat_state_ = static_cast<SeekStatState>(
        seek_stat_state_ | kDataBlockReadSinceLastSeek | kReportOnUseful);
  }
  async_read_in_progress_ = false;
}

bool BlockBasedTableIterator::MaterializeCurrentBlock() {
  assert(is_at_first_key_from_index_);
  assert(!block_iter_points_to_real_block_);
  assert(index_iter_->Valid());

  is_at_first_key_from_index_ = false;
  InitDataBlock();
  assert(block_iter_points_to_real_block_);

  if (!block_iter_.status().ok()) {
    return false;
  }

  block_iter_.SeekToFirst();

  // MaterializeCurrentBlock is called when block is actually read by
  // calling InitDataBlock. is_at_first_key_from_index_ will be false for block
  // handles placed in blockhandle. So index_ will be pointing to current block.
  // After InitDataBlock, index_iter_ can point to different block if
  // BlockCacheLookupForReadAheadSize is called.
  Slice first_internal_key;
  if (DoesContainBlockHandles()) {
    first_internal_key = block_handles_->front().first_internal_key_;
  } else {
    first_internal_key = index_iter_->value().first_internal_key;
  }

  if (!block_iter_.Valid() ||
      icomp_.Compare(block_iter_.key(), first_internal_key) != 0) {
    block_iter_.Invalidate(Status::Corruption(
        "first key in index doesn't match first key in block"));
    return false;
  }
  return true;
}

void BlockBasedTableIterator::FindKeyForward() {
  // This method's code is kept short to make it likely to be inlined.
  assert(!is_out_of_bound_);
  assert(block_iter_points_to_real_block_);

  for (;;) {
    if (!block_iter_.Valid()) {
      // This is the only call site of FindBlockForward(), but it's extracted
      // into a separate method to keep FindKeyForward() short and likely to be
      // inlined. When transitioning to a different block, we call
      // FindBlockForward(), which is much longer and is probably not inlined.
      FindBlockForward();
      if (!block_iter_.Valid()) {
        return;
      }
    }
    const auto& q = read_options_.experimental_st_prune_scan;
    if (!q.enable || IsStLocalPruneShortCircuited(read_options_) ||
        !st_prune_key_level_forward_active_) {
      return;
    }
    if (!q.key_level_enable && !q.value_level_point_truth_enable) {
      return;
    }
    if (q.key_level_enable && StKeyLevelSkipBecauseBlockFullyContained()) {
      return;
    }
    if (q.key_level_keys_examined != nullptr) {
      ++(*q.key_level_keys_examined);
    }
    const Slice ukey = ExtractUserKey(block_iter_.key());
    if (q.key_level_enable &&
        UserKeySpatioTemporalDisjointFromPruneScan(ukey, q)) {
      if (q.key_level_keys_skipped_disjoint != nullptr) {
        ++(*q.key_level_keys_skipped_disjoint);
      }
      block_iter_.Next();
      continue;
    }
    // Key-level checks (temporal / MBR) are conservative and can produce
    // false positives. Always verify with point-level truth to guarantee
    // only segments with actual trajectory points in the window are yielded.
    if (q.value_level_point_truth_enable || q.key_level_enable) {
      const Slice val = block_iter_.value();
      if (!KeyValueHasPointInSpatioTemporalWindow(ukey, val, q)) {
        if (q.key_level_keys_skipped_false_positive != nullptr) {
          ++(*q.key_level_keys_skipped_false_positive);
        }
        block_iter_.Next();
        continue;
      }
    }
    return;
  }
}

bool BlockBasedTableIterator::StKeyLevelSkipBecauseBlockFullyContained() {
  const auto& q = read_options_.experimental_st_prune_scan;
  if (!q.enable || !q.key_level_enable ||
      !q.key_level_boundary_blocks_only_enable) {
    return false;
  }
  SpatioTemporalBlockMeta m{};
  bool has = false;
  if (DoesContainBlockHandles()) {
    if (block_handles_ == nullptr || block_handles_->empty()) {
      return false;
    }
    const auto& bh = block_handles_->front();
    has = bh.index_st_meta_valid;
    m = bh.index_st_meta;
  } else {
    if (!index_iter_->Valid()) {
      return false;
    }
    const IndexValue& v = index_iter_->value();
    has = v.has_st_meta;
    m = v.st_meta;
  }
  if (!has) {
    return false;
  }
  return q.x_min <= m.x_min && q.x_max >= m.x_max &&
         q.y_min <= m.y_min && q.y_max >= m.y_max && q.t_min <= m.t_min &&
         q.t_max >= m.t_max;
}

void BlockBasedTableIterator::FindBlockForward() {
  // TODO the while loop inherits from two-level-iterator. We don't know
  // whether a block can be empty so it can be replaced by an "if".
  do {
    if (!block_iter_.status().ok()) {
      return;
    }
    // Whether next data block is out of upper bound, if there is one.
    //  index_iter_ can point to different block in case of
    //  readahead_cache_lookup_. readahead_cache_lookup_ will be handle the
    //  upper_bound check.
    // MultiScan handles scan range boundaries via IsScanRangeExhausted()
    // after index_iter_->Next(), so we must not use the
    // next_block_is_out_of_bound mechanism which can prematurely terminate
    // a scan range when the block separator >= iterate_upper_bound but
    // valid keys still remain in the current range's blocks.
    bool next_block_is_out_of_bound =
        !multi_scan_read_set_ && IsIndexAtCurr() &&
        read_options_.iterate_upper_bound != nullptr &&
        block_iter_points_to_real_block_ &&
        block_upper_bound_check_ == BlockUpperBound::kUpperBoundInCurBlock;

    assert(!next_block_is_out_of_bound ||
           user_comparator_.CompareWithoutTimestamp(
               *read_options_.iterate_upper_bound, /*a_has_ts=*/false,
               index_iter_->user_key(), /*b_has_ts=*/true) <= 0);

    ResetDataIter();

    if (DoesContainBlockHandles()) {
      // Advance and point to that next Block handle to make that block handle
      // current.
      block_handles_->pop_front();
    }

    // ST pruning: clear any queued block handles so every subsequent
    // block goes through AdvanceIndexPastPrunedForward for ST checks.
    if (read_options_.experimental_st_prune_scan.enable && DoesContainBlockHandles()) {
      block_handles_->clear();
    }
    if (!DoesContainBlockHandles()) {
      // For readahead_cache_lookup_ enabled scenario -
      // 1. In case of Seek, block_handle will be empty and it should be follow
      //    as usual doing index_iter_->Next().
      // 2. If block_handles is empty and index is not at current because of
      //    lookup (during Next), it should skip doing index_iter_->Next(), as
      //    it's already pointing to next block;
      // 3. Last block could be out of bound and it won't iterate over that
      // during BlockCacheLookup. We need to set for that block here.
      if (IsIndexAtCurr() || is_index_out_of_bound_) {
        index_iter_->Next();
        if (is_index_out_of_bound_) {
          next_block_is_out_of_bound = is_index_out_of_bound_;
          is_index_out_of_bound_ = false;
        }
        // MultiScan: detect scan range boundary after Next()
        if (multi_scan_index_iter_ &&
            multi_scan_index_iter_->IsScanRangeExhausted()) {
          if (multi_scan_index_iter_->HasMoreScanRanges()) {
            // More ranges remain — signal out-of-bound so DBIter/LevelIter
            // will trigger the next Seek for the next scan range.
            is_out_of_bound_ = true;
          }
          // For last range: index_iter_->Valid() is false, so we fall
          // through to the !Valid() return below. LevelIterator advances.
          return;
        }
      } else {
        // Skip Next as index_iter_ already points to correct index when it
        // iterates in BlockCacheLookupForReadAheadSize.
        is_index_at_curr_block_ = true;
      }

      if (next_block_is_out_of_bound) {
        // The next block is out of bound. No need to read it.
        TEST_SYNC_POINT_CALLBACK("BlockBasedTableIterator:out_of_bound",
                                 nullptr);
        // We need to make sure this is not the last data block before setting
        // is_out_of_bound_, since the index key for the last data block can be
        // larger than smallest key of the next file on the same level.
        if (index_iter_->Valid()) {
          is_out_of_bound_ = true;
        }
        return;
      }

      if (!index_iter_->Valid()) {
        return;
      }
      // ST pruning: check every index entry before decompressing its block.
      // skip_prefix_max_backward=true: during forward iteration the iterator
      // is already past the safe starting point — only run per-entry pruning.
      AdvanceIndexPastPrunedForward(read_options_, index_iter_.get(),
                                     /*skip_prefix_max_backward=*/true);
      if (!index_iter_->Valid()) {
        return;
      }
      IndexValue v = index_iter_->value();

      if (!v.first_internal_key.empty() && allow_unprepared_value_ &&
          !StPruneNeedsMaterializedDataBlock(read_options_)) {
        // Index contains the first key of the block. Defer reading the block.
        is_at_first_key_from_index_ = true;
        return;
      }
    }
    InitDataBlock();
    if (multi_scan_read_set_ && !block_iter_points_to_real_block_) {
      // MultiScan InitDataBlock failed (prefetch limit or IO error)
      return;
    }
    block_iter_.SeekToFirst();
  } while (!block_iter_.Valid());
}

void BlockBasedTableIterator::FindKeyBackward() {
  while (!block_iter_.Valid()) {
    if (!block_iter_.status().ok()) {
      return;
    }

    ResetDataIter();
    index_iter_->Prev();

    if (index_iter_->Valid()) {
      InitDataBlock();
      block_iter_.SeekToLast();
    } else {
      return;
    }
  }

  // We could have check lower bound here too, but we opt not to do it for
  // code simplicity.
}

void BlockBasedTableIterator::CheckOutOfBound() {
  if (read_options_.iterate_upper_bound != nullptr &&
      block_upper_bound_check_ != BlockUpperBound::kUpperBoundBeyondCurBlock &&
      Valid()) {
    is_out_of_bound_ =
        user_comparator_.CompareWithoutTimestamp(
            *read_options_.iterate_upper_bound, /*a_has_ts=*/false, user_key(),
            /*b_has_ts=*/true) <= 0;
  }
}

void BlockBasedTableIterator::CheckDataBlockWithinUpperBound() {
  if (IsIndexAtCurr() && read_options_.iterate_upper_bound != nullptr &&
      block_iter_points_to_real_block_) {
    block_upper_bound_check_ = (user_comparator_.CompareWithoutTimestamp(
                                    *read_options_.iterate_upper_bound,
                                    /*a_has_ts=*/false, index_iter_->user_key(),
                                    /*b_has_ts=*/true) > 0)
                                   ? BlockUpperBound::kUpperBoundBeyondCurBlock
                                   : BlockUpperBound::kUpperBoundInCurBlock;
  }
}

void BlockBasedTableIterator::InitializeStartAndEndOffsets(
    bool read_curr_block, bool& found_first_miss_block,
    uint64_t& start_updated_offset, uint64_t& end_updated_offset,
    size_t& prev_handles_size) {
  assert(block_handles_ != nullptr);
  prev_handles_size = block_handles_->size();
  size_t footer = table_->get_rep()->footer.GetBlockTrailerSize();

  // It initialize start and end offset to begin which is covered by following
  // scenarios
  if (read_curr_block) {
    if (!DoesContainBlockHandles()) {
      // Scenario 1 : read_curr_block (callback made on miss block which caller
      //              was reading) and it has no existing handles in queue. i.e.
      //              index_iter_ is pointing to block that is being read by
      //              caller.
      //
      // Add current block here as it doesn't need any lookup.
      BlockHandleInfo block_handle_info;
      const IndexValue& iv_enqueue = index_iter_->value();
      block_handle_info.handle_ = iv_enqueue.handle;
      block_handle_info.SetFirstInternalKey(iv_enqueue.first_internal_key);
      block_handle_info.index_st_meta_valid = iv_enqueue.has_st_meta;
      if (iv_enqueue.has_st_meta) {
        block_handle_info.index_st_meta = iv_enqueue.st_meta;
      }

      end_updated_offset = block_handle_info.handle_.offset() + footer +
                           block_handle_info.handle_.size();
      block_handles_->emplace_back(std::move(block_handle_info));

      index_iter_->Next();
      is_index_at_curr_block_ = false;
      found_first_miss_block = true;
    } else {
      // Scenario 2 : read_curr_block (callback made on miss block which caller
      //              was reading) but the queue already has some handles.
      //
      // It can be due to reading error in second buffer in FilePrefetchBuffer.
      // BlockHandles already added to the queue but there was error in fetching
      // those data blocks. So in this call they need to be read again.
      found_first_miss_block = true;
      // Initialize prev_handles_size to 0 as all those handles need to be read
      // again.
      prev_handles_size = 0;
      start_updated_offset = block_handles_->front().handle_.offset();
      end_updated_offset = block_handles_->back().handle_.offset() + footer +
                           block_handles_->back().handle_.size();
    }
  } else {
    // Scenario 3 : read_curr_block is false (callback made to do additional
    //              prefetching in buffers) and the queue already has some
    //              handles from first buffer.
    if (DoesContainBlockHandles()) {
      start_updated_offset = block_handles_->back().handle_.offset() + footer +
                             block_handles_->back().handle_.size();
      end_updated_offset = start_updated_offset;
    } else {
      // Scenario 4 : read_curr_block is false (callback made to do additional
      //              prefetching in buffers) but the queue has no handle
      //              from first buffer.
      //
      // It can be when Reseek is from block cache (which doesn't clear the
      // buffers in FilePrefetchBuffer but clears block handles from queue) and
      // reseek also lies within the buffer. So Next will get data from
      // existing buffers until this callback is made to prefetch additional
      // data. All handles need to be added to the queue starting from
      // index_iter_.
      assert(index_iter_->Valid());
      start_updated_offset = index_iter_->value().handle.offset();
      end_updated_offset = start_updated_offset;
    }
  }
}

// BlockCacheLookupForReadAheadSize API lookups in the block cache and tries to
// reduce the start and end offset passed.
//
// Implementation -
// This function looks into the block cache for the blocks between start_offset
// and end_offset and add all the handles in the queue.
// It then iterates from the end to find first miss block and update the end
// offset to that block.
// It also iterates from the start and find first miss block and update the
// start offset to that block.
//
// Arguments -
// start_offset    : Offset from which the caller wants to read.
// end_offset      : End offset till which the caller wants to read.
// read_curr_block : True if this call was due to miss in the cache and
//                   caller wants to read that block.
//                   False if current call is to prefetch additional data in
//                   extra buffers.
void BlockBasedTableIterator::BlockCacheLookupForReadAheadSize(
    bool read_curr_block, uint64_t& start_offset, uint64_t& end_offset) {
  uint64_t start_updated_offset = start_offset;

  // readahead_cache_lookup_ can be set false, if after Seek and Next
  // there is SeekForPrev or any other backward operation.
  if (!readahead_cache_lookup_) {
    return;
  }

  size_t footer = table_->get_rep()->footer.GetBlockTrailerSize();
  if (read_curr_block && !DoesContainBlockHandles() &&
      IsNextBlockOutOfReadaheadBound()) {
    end_offset = index_iter_->value().handle.offset() + footer +
                 index_iter_->value().handle.size();
    return;
  }

  uint64_t end_updated_offset = start_updated_offset;
  bool found_first_miss_block = false;
  size_t prev_handles_size;

  // Initialize start and end offsets based on exisiting handles in the queue
  // and read_curr_block argument passed.
  if (block_handles_ == nullptr) {
    block_handles_.reset(new std::deque<BlockHandleInfo>());
  }
  InitializeStartAndEndOffsets(read_curr_block, found_first_miss_block,
                               start_updated_offset, end_updated_offset,
                               prev_handles_size);

  while (index_iter_->Valid() && !is_index_out_of_bound_) {
    BlockHandle block_handle = index_iter_->value().handle;

    // Adding this data block exceeds end offset. So this data
    // block won't be added.
    // There can be a case where passed end offset is smaller than
    // block_handle.size() + footer because of readahead_size truncated to
    // upper_bound. So we prefer to read the block rather than skip it to avoid
    // sync read calls in case of async_io.
    if (start_updated_offset != end_updated_offset &&
        (end_updated_offset + block_handle.size() + footer > end_offset)) {
      break;
    }

    // For current data block, do the lookup in the cache. Lookup should pin the
    // data block in cache.
    BlockHandleInfo block_handle_info;
    const IndexValue& iv_ra = index_iter_->value();
    block_handle_info.handle_ = iv_ra.handle;
    block_handle_info.SetFirstInternalKey(iv_ra.first_internal_key);
    block_handle_info.index_st_meta_valid = iv_ra.has_st_meta;
    if (iv_ra.has_st_meta) {
      block_handle_info.index_st_meta = iv_ra.st_meta;
    }
    end_updated_offset += footer + block_handle_info.handle_.size();

    Status s = table_->LookupAndPinBlocksInCache<Block_kData>(
        read_options_, block_handle,
        &(block_handle_info.cachable_entry_).As<Block_kData>());
    if (!s.ok()) {
#ifndef NDEBUG
      // To allow fault injection verification to pass since non-okay status in
      // `BlockCacheLookupForReadAheadSize()` won't fail the read but to have
      // less or no readahead
      IGNORE_STATUS_IF_ERROR(s);
#endif
      break;
    }

    block_handle_info.is_cache_hit_ =
        (block_handle_info.cachable_entry_.GetValue() ||
         block_handle_info.cachable_entry_.GetCacheHandle());

    // If this is the first miss block, update start offset to this block.
    if (!found_first_miss_block && !block_handle_info.is_cache_hit_) {
      found_first_miss_block = true;
      start_updated_offset = block_handle_info.handle_.offset();
    }

    // Add the handle to the queue.
    block_handles_->emplace_back(std::move(block_handle_info));

    // Can't figure out for current block if current block
    // is out of bound. But for next block we can find that.
    // If curr block's index key >= iterate_upper_bound, it
    // means all the keys in next block or above are out of
    // bound.
    if (IsNextBlockOutOfReadaheadBound()) {
      is_index_out_of_bound_ = true;
      break;
    }
    index_iter_->Next();
    is_index_at_curr_block_ = false;
  }

#ifndef NDEBUG
  // To allow fault injection verification to pass since non-okay status in
  // `BlockCacheLookupForReadAheadSize()` won't fail the read but to have less
  // or no readahead
  if (!index_iter_->status().ok()) {
    IGNORE_STATUS_IF_ERROR(index_iter_->status());
  }
#endif

  if (found_first_miss_block) {
    // Iterate cache hit block handles from the end till a Miss is there, to
    // truncate and update the end offset till that Miss.
    auto it = block_handles_->rbegin();
    auto it_end =
        block_handles_->rbegin() + (block_handles_->size() - prev_handles_size);

    while (it != it_end && (*it).is_cache_hit_ &&
           start_updated_offset != (*it).handle_.offset()) {
      it++;
    }
    end_updated_offset = (*it).handle_.offset() + footer + (*it).handle_.size();
  } else {
    // Nothing to read. Can be because of IOError in index_iter_->Next() or
    // reached upper_bound.
    end_updated_offset = start_updated_offset;
  }

  end_offset = end_updated_offset;
  start_offset = start_updated_offset;
  ResetPreviousBlockOffset();
}

// Note:
// - Iterator should not be reused for multiple multiscans or mixing
// multiscan with regular iterator usage.
// - scan ranges should be non-overlapping, and have increasing start keys.
// If a scan range's limit is not set, then there should only be one scan range.
// - After Prepare(), the iterator expects Seek to be called on the start key
// of each ScanOption in order. If any other Seek is done, an error status is
// returned
// - Whenever all blocks of a scan opt are exhausted, the iterator will become
// invalid and UpperBoundCheckResult() will return kOutOfBound. So that the
// upper layer (LevelIterator) will stop scanning instead thinking EOF is
// reached and continue into the next file. The only exception is for the last
// scan opt. If we reach the end of the last scan opt, UpperBoundCheckResult()
// will return kUnknown instead of kOutOfBound. This mechanism requires that
// scan opts are properly pruned such that there is no scan opt that is after
// this file's key range.
// FIXME: DBIter and MergingIterator may
// internally do Seek() on child iterators, e.g. due to
// ReadOptions::max_skippable_internal_keys or reseeking into range deletion
// end key. These Seeks will be handled properly, as long as the target is
// moving forward.
void BlockBasedTableIterator::Prepare(const MultiScanArgs* multiscan_opts) {
  assert(!multi_scan_read_set_);
  RecordTick(table_->GetStatistics(), MULTISCAN_PREPARE_CALLS);
  StopWatch sw(table_->get_rep()->ioptions.clock, table_->GetStatistics(),
               MULTISCAN_PREPARE_MICROS);

  if (!index_iter_->status().ok()) {
    multi_scan_status_ = index_iter_->status();
    RecordTick(table_->GetStatistics(), MULTISCAN_PREPARE_ERRORS);
    return;
  }
  if (multi_scan_read_set_) {
    multi_scan_read_set_.reset();
    multi_scan_status_ = Status::InvalidArgument("Prepare already called");
    RecordTick(table_->GetStatistics(), MULTISCAN_PREPARE_ERRORS);
    return;
  }

  index_iter_->Prepare(multiscan_opts);

  std::vector<BlockHandle> scan_block_handles;
  std::vector<std::string> data_block_separators;
  std::vector<std::tuple<size_t, size_t>> block_index_ranges_per_scan;
  const std::vector<ScanOptions>& scan_opts = multiscan_opts->GetScanRanges();
  multi_scan_status_ =
      CollectBlockHandles(scan_opts, &scan_block_handles,
                          &block_index_ranges_per_scan, &data_block_separators);
  if (!multi_scan_status_.ok()) {
    RecordTick(table_->GetStatistics(), MULTISCAN_PREPARE_ERRORS);
    return;
  }

  // Calculate prefetch_max_idx (enforces max_prefetch_size)
  size_t prefetch_max_idx = scan_block_handles.size();
  if (multiscan_opts->max_prefetch_size > 0) {
    uint64_t total_size = 0;
    for (size_t i = 0; i < scan_block_handles.size(); ++i) {
      total_size +=
          BlockBasedTable::BlockSizeWithTrailer(scan_block_handles[i]);
      if (total_size > multiscan_opts->max_prefetch_size) {
        prefetch_max_idx = i;
        break;
      }
    }
  }

  // Create block handles vector for IODispatcher (limited to prefetch_max_idx)
  std::vector<BlockHandle> blocks_to_prefetch;
  if (prefetch_max_idx > 0) {
    blocks_to_prefetch.assign(scan_block_handles.begin(),
                              scan_block_handles.begin() + prefetch_max_idx);
  }

  // Submit to IODispatcher
  auto job = std::make_shared<IOJob>();
  job->table = const_cast<BlockBasedTable*>(table_);
  job->block_handles = std::move(blocks_to_prefetch);
  job->job_options.io_coalesce_threshold =
      multiscan_opts->io_coalesce_threshold;
  job->job_options.read_options = read_options_;
  job->job_options.read_options.async_io = multiscan_opts->use_async_io;

  std::shared_ptr<ReadSet> read_set;
  // IODispatcher should be provided by DBIter::Prepare() to enable sharing
  // across all BlockBasedTableIterators in the scan. Create one if not
  // provided (for direct calls to Prepare, e.g., in unit tests).
  std::shared_ptr<IODispatcher> dispatcher = multiscan_opts->io_dispatcher;
  if (!dispatcher) {
    dispatcher.reset(NewIODispatcher());
  }
  multi_scan_status_ = dispatcher->SubmitJob(job, &read_set);
  if (!multi_scan_status_.ok()) {
    RecordTick(table_->GetStatistics(), MULTISCAN_PREPARE_ERRORS);
    return;
  }

  // Successful Prepare. Create MultiScanIndexIterator and swap it in as
  // the index iterator. The original index_iter_ is saved for restoration
  // on backward operations.
  // Note: data_block_separators keeps full size for seek logic, even though
  // only blocks up to prefetch_max_idx are actually prefetched.
  auto multi_scan_idx_iter = std::make_unique<MultiScanIndexIterator>(
      std::move(scan_block_handles), std::move(data_block_separators),
      std::move(block_index_ranges_per_scan), multiscan_opts, read_set,
      prefetch_max_idx, icomp_, table_->GetStatistics());
  assert(multi_scan_idx_iter->status().ok());

  multi_scan_read_set_ = std::move(read_set);
  multi_scan_index_iter_ = multi_scan_idx_iter.get();
  prefetch_max_idx_ = prefetch_max_idx;
  original_index_iter_ = std::move(index_iter_);
  index_iter_ = std::move(multi_scan_idx_iter);

  is_index_at_curr_block_ = false;
  block_iter_points_to_real_block_ = false;
}

constexpr auto kVerbose = false;

Status BlockBasedTableIterator::CollectBlockHandles(
    const std::vector<ScanOptions>& scan_opts,
    std::vector<BlockHandle>* scan_block_handles,
    std::vector<std::tuple<size_t, size_t>>* block_index_ranges_per_scan,
    std::vector<std::string>* data_block_separators) {
  // print file name and level
  if (UNLIKELY(kVerbose)) {
    auto file_name = table_->get_rep()->file->file_name();
    auto level = table_->get_rep()->level;
    printf("file name : %s, level %d\n", file_name.c_str(), level);
  }
  for (const auto& scan_opt : scan_opts) {
    size_t num_blocks = 0;
    bool check_overlap = !scan_block_handles->empty();

    InternalKey start_key;
    const size_t timestamp_size =
        user_comparator_.user_comparator()->timestamp_size();
    if (timestamp_size == 0) {
      start_key = InternalKey(scan_opt.range.start.value(), kMaxSequenceNumber,
                              kValueTypeForSeek);
    } else {
      std::string seek_key;
      AppendKeyWithMaxTimestamp(&seek_key, scan_opt.range.start.value(),
                                timestamp_size);
      start_key = InternalKey(seek_key, kMaxSequenceNumber, kValueTypeForSeek);
    }
    index_iter_->Seek(start_key.Encode());
    while (index_iter_->status().ok() && index_iter_->Valid() &&
           (!scan_opt.range.limit.has_value() ||
            user_comparator_.CompareWithoutTimestamp(index_iter_->user_key(),
                                                     /*a_has_ts*/ true,
                                                     *scan_opt.range.limit,
                                                     /*b_has_ts=*/false) < 0)) {
      // Only add the block if the index separator is smaller than limit. When
      // they are equal or larger, it will be handled later below.
      if (check_overlap &&
          scan_block_handles->back() == index_iter_->value().handle) {
        // Skip the current block since it's already in the list
      } else {
        scan_block_handles->push_back(index_iter_->value().handle);
        // clone the Slice to avoid the lifetime issue
        data_block_separators->push_back(index_iter_->user_key().ToString());
      }
      ++num_blocks;
      index_iter_->Next();
      check_overlap = false;
    }

    if (!index_iter_->status().ok()) {
      // Abort: index iterator error
      return index_iter_->status();
    }

    if (index_iter_->Valid()) {
      // Handle the last block when its separator is equal or larger than limit
      if (check_overlap &&
          scan_block_handles->back() == index_iter_->value().handle) {
        // Skip adding the current block since it's already in the list
      } else {
        scan_block_handles->push_back(index_iter_->value().handle);
        data_block_separators->push_back(index_iter_->user_key().ToString());
      }
      ++num_blocks;
    }
    block_index_ranges_per_scan->emplace_back(
        scan_block_handles->size() - num_blocks, scan_block_handles->size());
    if (UNLIKELY(kVerbose)) {
      printf("separators :");
      for (const auto& separator : *data_block_separators) {
        printf("%s, ", separator.c_str());
      }
      printf("\nblock_index_ranges_per_scan :");
      for (auto const& block_index_range : *block_index_ranges_per_scan) {
        printf("[%zu, %zu], ", std::get<0>(block_index_range),
               std::get<1>(block_index_range));
      }
      printf("\n");
    }
  }
  return Status::OK();
}

}  // namespace ROCKSDB_NAMESPACE
