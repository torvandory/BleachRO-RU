#pragma once

#include <cstdint>
#include <string>
#include <utility>
#include <vector>

namespace bleach_ru {

struct TexPatchSummary {
    uint32_t redirectsRegistered = 0;
    uint32_t warmCacheHits = 0;
    uint32_t coldBuilds = 0;
    uint32_t lazyRegistered = 0;
    uint32_t texturesPatched = 0;
    uint32_t meshesPatched = 0;
    uint32_t skippedMissingOrMismatch = 0;
};

enum class LazyTexKind : uint8_t {
    PzzeNamed = 0,
    PzzeDdsHash = 1,
    RawCatDdsAndTmd = 2,
};

struct LazyNamedTexEntry {
    std::string name;
    std::string file;
    uint32_t width = 0;
    uint32_t height = 0;
    uint32_t dxgi = 0;
    uint32_t ddsBytes = 0;
};

struct LazyHashDdsEntry {
    std::string id;
    std::string file;
    uint32_t width = 0;
    uint32_t height = 0;
    uint32_t dxgi = 0;
    uint32_t ddsBytes = 0;
    uint64_t srcFnv1a64 = 0;
    uint32_t srcCrc32 = 0;
};

struct LazyTmdPatchEntry {
    std::string id;
    std::string subName;
    std::string file;
    uint32_t bytes = 0;
    uint64_t srcFnv1a64 = 0;
    uint32_t srcCrc32 = 0;
};

struct LazyTexTarget {
    LazyTexKind kind = LazyTexKind::RawCatDdsAndTmd;
    std::string targetRelUtf8;
    std::wstring targetRel;
    std::wstring gameDir;
    std::wstring texDir;
    std::wstring cacheAbs;
    std::wstring sharedCacheAbs;
    std::wstring primaryTargetRel;
    size_t targetIndex = 0;
    size_t primaryIndex = 0;
    size_t targetCount = 1;
    bool isPrimary = true;
    uint64_t combinedHash = 0;
    uint32_t mergerVersion = 0;
    std::vector<LazyNamedTexEntry> namedEntries;
    std::vector<LazyHashDdsEntry> ddsEntries;
    std::vector<LazyTmdPatchEntry> tmdEntries;
};

// Processes <texDir>\manifest.json (pzzecat_named, pzzecat_dds_hash, and raw_cat_dds_hash),
// builds or validates cached patched .cat files under <cacheRoot>, and appends
// (target_rel, abs_cache_path) redirect pairs to outRedirects.
// When an item has "lazy": true and !forceEager:
// - If already warm-fresh on disk, it is immediately promoted to outRedirects (++warmCacheHits).
// - If cold and source exists, it is appended to *outLazy (if non-null) and counted in lazyRegistered
//   without reading or copying the source .cat archive.
bool ProcessTextureCatManifest(
    const std::wstring& gameDir,
    const std::wstring& texDir,
    const std::wstring& cacheRoot,
    uint32_t mergerVersion,
    std::vector<std::pair<std::wstring, std::wstring>>& outRedirects,
    TexPatchSummary* summary = nullptr,
    std::string* errOut = nullptr,
    std::vector<LazyTexTarget>* outLazy = nullptr,
    bool forceEager = false);

// Materializes a single lazy texture .cat target on demand (guarded by HookGuard and noexcept-safe
// against allocation failures so it can safely run inside hooked CreateFileW/A).
bool MaterializeLazyTextureTarget(
    const LazyTexTarget& target,
    std::wstring& outCacheAbs,
    TexPatchSummary* summary = nullptr,
    std::string* errOut = nullptr);

} // namespace bleach_ru
