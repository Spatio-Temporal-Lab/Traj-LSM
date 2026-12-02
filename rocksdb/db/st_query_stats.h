#pragma once
#include <array>
#include <atomic>
#include <cstdint>
#include "rocksdb/perf_context.h"
#include "rocksdb/perf_level.h"
namespace ROCKSDB_NAMESPACE {
enum StQueryCounter : size_t {
  kStIndexEntries, kStTimeCandidates, kStMbrChecked, kStMbrPassed,
  kStBlockAccesses, kStBlockAccessSuccesses, kStBlockCacheHits,
  kStBlockReads, kStBlockReadBytes, kStFileUpperBoundStops, kStQueryCounterCount
};
inline std::array<std::atomic<uint64_t>, kStQueryCounterCount>& StQueryStats() {
  static std::array<std::atomic<uint64_t>, kStQueryCounterCount> stats{};
  return stats;
}
inline void StQueryCount(StQueryCounter c, uint64_t n = 1) {
  StQueryStats()[c].fetch_add(n, std::memory_order_relaxed);
}
// Scope is the data-block retrieval operation, including cache/prefetch work.
// RocksDB read counters are not storage-device IO, and offsets are not deduped.
class StDataBlockProbe {
 public:
  explicit StDataBlockProbe(bool enabled) : enabled_(enabled) {
    if (!enabled_) return;
    level_ = GetPerfLevel();
    if (level_ < kEnableCount) SetPerfLevel(kEnableCount);
    auto* p = get_perf_context();
    hits_ = p->block_cache_hit_count; reads_ = p->block_read_count;
    bytes_ = p->block_read_byte;
    StQueryCount(kStBlockAccesses);
  }
  void Success() { if (enabled_) StQueryCount(kStBlockAccessSuccesses); }
  void CachedEntry() { if (enabled_) StQueryCount(kStBlockCacheHits); }
  ~StDataBlockProbe() {
    if (!enabled_) return;
    auto* p = get_perf_context();
    StQueryCount(kStBlockCacheHits, p->block_cache_hit_count - hits_);
    StQueryCount(kStBlockReads, p->block_read_count - reads_);
    StQueryCount(kStBlockReadBytes, p->block_read_byte - bytes_);
    if (level_ < kEnableCount) SetPerfLevel(level_);
  }
 private:
  bool enabled_; PerfLevel level_ = kDisable;
  uint64_t hits_ = 0, reads_ = 0, bytes_ = 0;
};
}  // namespace ROCKSDB_NAMESPACE
