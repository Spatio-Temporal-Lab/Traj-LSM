#pragma once

#include <cstdint>

namespace ROCKSDB_NAMESPACE {

struct StPruneTlsCounters {
  uint64_t file_skipped = 0;
  uint64_t file_considered = 0;
  uint64_t block_skipped = 0;
  uint64_t keys_examined = 0;
  uint64_t keys_skipped = 0;

  void reset() { *this = StPruneTlsCounters(); }
};

inline StPruneTlsCounters& StPruneTls() {
  thread_local StPruneTlsCounters tls;
  return tls;
}

// Separate from StPruneTlsCounters so already-built translation units keep
// the old thread-local layout. Reset from crocksdb_readoptions_set_st_prune_scan.
inline uint64_t& StPruneBlockExamined() {
  thread_local uint64_t n = 0;
  return n;
}

}  // namespace ROCKSDB_NAMESPACE
