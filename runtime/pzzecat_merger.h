#pragma once

#include <cstdint>
#include <string>
#include <unordered_map>
#include <vector>

namespace bleach_ru {

struct CatMergeStats {
    uint32_t totalRecords = 0;
    uint32_t replacedSlots = 0;
    uint32_t addedRuSlots = 0;
    uint32_t uncompressedSize = 0;
    uint32_t compressedSize = 0;
};

// Exact game CRC-32 IEEE hash for PZZEcat keys: init = key.size(), xorout = 0
uint32_t PzzeKeyHash(const std::string& key);

// Merge overrides (key -> ru_RU UTF-8 text) into a PZZEcat file in memory.
// Preserves all other 14 languages byte-for-byte, adds missing ru_RU slots when absent,
// recalculates exact offsets, sizes, hashes, and container header.
bool MergePzzeCatBytes(
    const std::vector<uint8_t>& srcCat,
    const std::unordered_map<std::string, std::string>& ruOverrides,
    std::vector<uint8_t>& outCat,
    CatMergeStats* stats = nullptr,
    std::string* errOut = nullptr);

// Convenience file wrapper (reads srcPath, merges, writes dstPath atomically)
bool MergePzzeCatFile(
    const std::wstring& srcPath,
    const std::wstring& dstPath,
    const std::unordered_map<std::string, std::string>& ruOverrides,
    CatMergeStats* stats = nullptr,
    std::string* errOut = nullptr);

// Parse a PZZEcat buffer into key -> (lang -> text) for testing/verification
bool ParsePzzeCatBytes(
    const std::vector<uint8_t>& catBytes,
    std::unordered_map<std::string, std::unordered_map<std::string, std::string>>& outEntries,
    std::string* errOut = nullptr);

} // namespace bleach_ru
