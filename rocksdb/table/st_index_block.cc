// SPDX-License-Identifier: Apache-2.0

#include "table/st_index_block.h"

#include <algorithm>
#include <cassert>
#include <cmath>
#include <cstring>
#include <limits>
#include <memory>

#include "table/block_based/block.h"
#include "table/st_meta_index_extension.h"

#include "util/coding.h"

namespace ROCKSDB_NAMESPACE {

const char kStIndexBlockName[] = "st index block";

namespace {

void AppendFloatLE(std::string* dst, float v) {
  static_assert(sizeof(float) == sizeof(uint32_t), "float size");
  uint32_t bits = 0;
  std::memcpy(&bits, &v, sizeof(bits));
  PutFixed32(dst, bits);
}

bool ReadFloatLE(Slice* input, float* out) {
  if (input->size() < 4) {
    return false;
  }
  uint32_t bits = 0;
  if (!GetFixed32(input, &bits)) {
    return false;
  }
  std::memcpy(out, &bits, sizeof(*out));
  return true;
}

void PutFixed32BE(char* dst, uint32_t v) {
  dst[0] = static_cast<char>((v >> 24) & 0xFF);
  dst[1] = static_cast<char>((v >> 16) & 0xFF);
  dst[2] = static_cast<char>((v >> 8) & 0xFF);
  dst[3] = static_cast<char>(v & 0xFF);
}

uint32_t GetFixed32BE(const char* p) {
  return (static_cast<uint32_t>(static_cast<uint8_t>(p[0])) << 24) |
         (static_cast<uint32_t>(static_cast<uint8_t>(p[1])) << 16) |
         (static_cast<uint32_t>(static_cast<uint8_t>(p[2])) << 8) |
         static_cast<uint32_t>(static_cast<uint8_t>(p[3]));
}

}  // namespace

void EncodeStIndexHeader(uint32_t bucket_seconds, std::string* dst) {
  assert(dst != nullptr);
  PutFixed32(dst, bucket_seconds);
}

Status DecodeStIndexHeader(const Slice& input, uint32_t* bucket_seconds) {
  if (bucket_seconds == nullptr) {
    return Status::InvalidArgument("null out-parameter");
  }
  Slice in = input;
  if (!GetFixed32(&in, bucket_seconds)) {
    return Status::Corruption("truncated ST index header");
  }
  if (*bucket_seconds == 0) {
    return Status::Corruption("zero bucket_seconds in ST index block");
  }
  return Status::OK();
}

void EncodeStIndexKey(uint32_t bs, uint32_t pe, std::string* dst) {
  assert(dst != nullptr);
  char buf[kStIndexKeyBytes];
  // Big-endian so that RocksDB bytewise key comparison orders by Bs first,
  // then by Pe.
  PutFixed32BE(buf, bs);
  PutFixed32BE(buf + 4, pe);
  dst->append(buf, sizeof(buf));
}

Status DecodeStIndexKey(const Slice& input, uint32_t* bs, uint32_t* pe) {
  if (bs == nullptr || pe == nullptr) {
    return Status::InvalidArgument("null out-parameter");
  }
  if (input.size() < kStIndexKeyBytes) {
    return Status::Corruption("truncated ST index key");
  }
  *bs = GetFixed32BE(input.data());
  *pe = GetFixed32BE(input.data() + 4);
  return Status::OK();
}

void EncodeStIndexValue(const StIndexEntry& entry, std::string* dst) {
  assert(dst != nullptr);
  PutFixed32(dst, entry.min_timestamp);
  PutFixed32(dst, entry.max_timestamp);
  AppendFloatLE(dst, entry.x_min);
  AppendFloatLE(dst, entry.y_min);
  AppendFloatLE(dst, entry.x_max);
  AppendFloatLE(dst, entry.y_max);
  PutFixed64(dst, entry.offset);
  PutFixed64(dst, entry.size);
}

Status DecodeStIndexValue(const Slice& input, StIndexEntry* entry) {
  if (entry == nullptr) {
    return Status::InvalidArgument("null out-parameter");
  }
  if (input.size() < 32) {
    return Status::Corruption("truncated ST index value");
  }
  Slice in = input;
  if (!GetFixed32(&in, &entry->min_timestamp) ||
      !GetFixed32(&in, &entry->max_timestamp) ||
      !ReadFloatLE(&in, &entry->x_min) || !ReadFloatLE(&in, &entry->y_min) ||
      !ReadFloatLE(&in, &entry->x_max) || !ReadFloatLE(&in, &entry->y_max) ||
      !GetFixed64(&in, &entry->offset) || !GetFixed64(&in, &entry->size)) {
    return Status::Corruption("bad ST index value");
  }
  return Status::OK();
}

void StIndexBlock::Add(uint32_t bs, uint32_t be, uint32_t min_timestamp,
                       uint32_t max_timestamp, const BlockHandle& handle,
                       float x_min, float y_min, float x_max, float y_max) {
  assert(entries_.empty() || bs >= entries_.back().bs);
  // Pe is the prefix max over end-time buckets, so it never decreases.
  if (running_prefix_max_be_ < be) {
    running_prefix_max_be_ = be;
  }

  StIndexEntry e;
  e.bs = bs;
  e.pe = running_prefix_max_be_;
  e.min_timestamp = min_timestamp;
  e.max_timestamp = max_timestamp;
  e.x_min = x_min;
  e.y_min = y_min;
  e.x_max = x_max;
  e.y_max = y_max;
  e.offset = handle.offset();
  e.size = handle.size();
  entries_.push_back(e);
}

void StIndexBlock::BuildSearchIndex() {
  const size_t n = entries_.size();
  prefix_max_end_bucket_.resize(n);
  suffix_min_start_bucket_.resize(n);
  uint32_t end = 0, start = UINT32_MAX;
  for (size_t i = 0; i < n; ++i) {
    const auto& e = entries_[i];
    end = std::max(end, e.min_timestamp <= e.max_timestamp
                           ? e.max_timestamp / bucket_seconds_ : UINT32_MAX);
    prefix_max_end_bucket_[i] = end;
  }
  for (size_t i = n; i > 0; --i) {
    const auto& e = entries_[i - 1];
    start = std::min(start, e.min_timestamp <= e.max_timestamp
                               ? e.min_timestamp / bucket_seconds_ : 0);
    suffix_min_start_bucket_[i - 1] = start;
  }
}

bool StIndexBlock::FindCandidateRange(uint32_t qs_bucket, uint32_t qe_bucket,
                                      size_t* left, size_t* right) const {
  assert(left != nullptr && right != nullptr);
  *left = *right = 0;
  if (entries_.empty() || qs_bucket > qe_bucket) return false;
  if (prefix_max_end_bucket_.size() != entries_.size() ||
      suffix_min_start_bucket_.size() != entries_.size()) {
    // Unfinalized construction/test callers: conservative, never lose a block.
    *right = entries_.size() - 1;
    return true;
  }
  auto end = std::upper_bound(suffix_min_start_bucket_.begin(),
                              suffix_min_start_bucket_.end(), qe_bucket);
  const size_t count = end - suffix_min_start_bucket_.begin();
  if (count == 0) return false;
  auto begin = std::lower_bound(prefix_max_end_bucket_.begin(),
                                prefix_max_end_bucket_.begin() + count,
                                qs_bucket);
  if (begin == prefix_max_end_bucket_.begin() + count) return false;
  *left = begin - prefix_max_end_bucket_.begin();
  *right = count - 1;
  return true;
}

void StIndexBlock::AppendDecoded(const StIndexEntry& entry) {
  assert(entries_.empty() || entry.bs >= entries_.back().bs);
  assert(entries_.empty() || entry.pe >= entries_.back().pe);
  entries_.push_back(entry);
  if (running_prefix_max_be_ < entry.pe) {
    running_prefix_max_be_ = entry.pe;
  }
}


bool UnionFiniteStIndexEntries(const Slice& raw_st_index_block,
                               SpatioTemporalBlockMeta* meta) {
  if (meta == nullptr || raw_st_index_block.size() < kStIndexHeaderBytes) {
    return false;
  }
  uint32_t bucket_seconds = 0;
  if (!DecodeStIndexHeader(raw_st_index_block, &bucket_seconds).ok()) {
    return false;
  }
  BlockContents entries_contents(
      Slice(raw_st_index_block.data() + kStIndexHeaderBytes,
            raw_st_index_block.size() - kStIndexHeaderBytes));
  Block entries_block(std::move(entries_contents));
  std::unique_ptr<InternalIterator> iter(entries_block.NewMetaIterator());
  SpatioTemporalBlockMeta acc;
  bool any = false;
  for (iter->SeekToFirst(); iter->Valid(); iter->Next()) {
    uint32_t bs = 0;
    uint32_t pe = 0;
    StIndexEntry entry;
    if (!DecodeStIndexKey(iter->key(), &bs, &pe).ok() ||
        !DecodeStIndexValue(iter->value(), &entry).ok()) {
      return false;
    }
    const bool finite =
        entry.max_timestamp != std::numeric_limits<uint32_t>::max() &&
        entry.min_timestamp <= entry.max_timestamp &&
        std::isfinite(entry.x_min) && std::isfinite(entry.x_max) &&
        std::isfinite(entry.y_min) && std::isfinite(entry.y_max);
    if (!finite) {
      return false;
    }
    if (!any) {
      acc.t_min = entry.min_timestamp;
      acc.t_max = entry.max_timestamp;
      acc.x_min = entry.x_min;
      acc.y_min = entry.y_min;
      acc.x_max = entry.x_max;
      acc.y_max = entry.y_max;
      any = true;
    } else {
      acc.t_min = std::min(acc.t_min, entry.min_timestamp);
      acc.t_max = std::max(acc.t_max, entry.max_timestamp);
      acc.x_min = std::min(acc.x_min, entry.x_min);
      acc.y_min = std::min(acc.y_min, entry.y_min);
      acc.x_max = std::max(acc.x_max, entry.x_max);
      acc.y_max = std::max(acc.y_max, entry.y_max);
    }
  }
  if (!any || !iter->status().ok()) {
    return false;
  }
  *meta = acc;
  return true;
}

}  // namespace ROCKSDB_NAMESPACE
