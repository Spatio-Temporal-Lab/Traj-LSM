// SPDX-License-Identifier: Apache-2.0
//
// Independent ST Index Block (Traj-LSM design, Figure 2).
//
// The ST Index Block coexists with the conventional Index Block and holds one
// entry per Data Block, in Data Block key order.
//
//   key   = [Bs : Pe]
//           Bs = max start-time bucket over segments in this Data Block
//           Pe = prefix max end-time bucket, i.e. max(Be_1..Be_i)
//           both uint32, big-endian
//
//   value = [min_timestamp, max_timestamp, MBR, offset, size]
//           min_timestamp/max_timestamp : uint32 little-endian
//           MBR                        : x_min, y_min, x_max, y_max (float)
//           offset, size               : uint64, physical Data Block location

#pragma once

#include <cstdint>
#include <string>
#include <vector>

#include "rocksdb/slice.h"
#include "rocksdb/status.h"
#include "table/format.h"

namespace ROCKSDB_NAMESPACE {

// Meta block name registered in the SST Meta Index Block.
extern const char kStIndexBlockName[];

// Fixed 8-byte ST index key: [Bs(4, BE) : Pe(4, BE)].
constexpr size_t kStIndexKeyBytes = 8;

// The ST Index Block is self-describing: its first 4 bytes hold the
// bucket_seconds that was used to build Bs/Pe. The remainder of the block is
// an ordinary RocksDB block. Readers therefore need no external bucket
// parameter, and each SST stays self-consistent even if the global default
// changes later.
constexpr size_t kStIndexHeaderBytes = 4;
constexpr uint32_t kStIndexDefaultBucketSeconds = 3600;

void EncodeStIndexHeader(uint32_t bucket_seconds, std::string* dst);
Status DecodeStIndexHeader(const Slice& input, uint32_t* bucket_seconds);

struct StIndexEntry {
  uint32_t bs = 0;
  uint32_t pe = 0;

  uint32_t min_timestamp = 0;
  uint32_t max_timestamp = 0;

  float x_min = 0.f;
  float y_min = 0.f;
  float x_max = 0.f;
  float y_max = 0.f;

  uint64_t offset = 0;
  uint64_t size = 0;

  BlockHandle handle() const { return BlockHandle(offset, size); }
};

// Encode/decode of the fixed-width ST index key.
void EncodeStIndexKey(uint32_t bs, uint32_t pe, std::string* dst);
Status DecodeStIndexKey(const Slice& input, uint32_t* bs, uint32_t* pe);

// Encode/decode of the ST index value.
void EncodeStIndexValue(const StIndexEntry& entry, std::string* dst);
Status DecodeStIndexValue(const Slice& input, StIndexEntry* entry);

// In-memory ST Index Block contents, in Data Block key order.
//
// Invariants maintained by Add():
//   entries_[i].bs is non-decreasing
//   entries_[i].pe is non-decreasing
class StIndexBlock {
 public:
  explicit StIndexBlock(uint32_t bucket_seconds = kStIndexDefaultBucketSeconds)
      : bucket_seconds_(bucket_seconds == 0 ? kStIndexDefaultBucketSeconds
                                            : bucket_seconds) {}

  uint32_t bucket_seconds() const { return bucket_seconds_; }

  // bs must be >= the bs of the previously added entry.
  // be is the max end-time bucket of this Data Block; pe is derived here as
  // max(previous pe, be), so callers do not maintain the prefix max.
  void Add(uint32_t bs, uint32_t be, uint32_t min_timestamp,
           uint32_t max_timestamp, const BlockHandle& handle, float x_min,
           float y_min, float x_max, float y_max);

  bool empty() const { return entries_.empty(); }
  size_t size() const { return entries_.size(); }
  const StIndexEntry& at(size_t i) const { return entries_[i]; }
  const std::vector<StIndexEntry>& entries() const { return entries_; }

  // Build once before publishing the immutable reader to query threads.
  void BuildSearchIndex();

  // Candidate range produced by the two binary searches described below.
  //
  // 1) upper_bound on suffix minimum start timestamps determines the end.
  // 2) lower_bound on prefix maximum end timestamps within that prefix.
  // This remains safe for mixed-bucket and legacy blocks with unordered starts.
  //
  // Returns [left, right] inclusive. Returns false when no entry can overlap
  // [qs_bucket, qe_bucket]; then left/right are set to 0.
  bool FindCandidateRange(uint32_t qs_bucket, uint32_t qe_bucket, size_t* left,
                          size_t* right) const;

  // Appends an entry exactly as stored, preserving its Pe value. Used by the
  // read path, where Pe is already part of the on-disk key.
  void AppendDecoded(const StIndexEntry& entry);

 private:
  std::vector<StIndexEntry> entries_;
  std::vector<uint32_t> prefix_max_end_bucket_;
  std::vector<uint32_t> suffix_min_start_bucket_;
  uint32_t bucket_seconds_ = kStIndexDefaultBucketSeconds;
  uint32_t running_prefix_max_be_ = 0;
};


// Union finite ST index entries into *meta. Match-all entries (a block whose
// value could not be decoded) are ignored so they do not expand the file MBR
// to the whole key space. Returns false when no finite entry is present.
struct SpatioTemporalBlockMeta;
bool UnionFiniteStIndexEntries(const Slice& raw_st_index_block,
                               SpatioTemporalBlockMeta* meta);

}  // namespace ROCKSDB_NAMESPACE
