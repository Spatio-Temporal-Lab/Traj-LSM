// SPDX-License-Identifier: GPL-2.0-only OR Apache-2.0
#pragma once

#include <functional>
#include <vector>

#include "rocksdb/rocksdb_namespace.h"

namespace ROCKSDB_NAMESPACE {
struct FileMetaData;

void SelectBestMergeBatch(const std::vector<FileMetaData*>& level_files,
                         double alpha, int k_max,
                         std::vector<FileMetaData*>* out_selected,
                         const std::function<bool(const std::vector<FileMetaData*>&, size_t)>& admissible);

}  // namespace ROCKSDB_NAMESPACE
