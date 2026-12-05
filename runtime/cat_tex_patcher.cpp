#include "cat_tex_patcher.h"
#include "common.h"

#include "third_party/miniz/miniz.h"
#include "third_party/nlohmann/json.hpp"

#include <algorithm>
#include <cerrno>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <new>
#include <unordered_map>

namespace bleach_ru {

namespace {

inline uint32_t ReadU32(const uint8_t* p) noexcept {
    uint32_t v;
    std::memcpy(&v, p, 4);
    return v;
}

inline uint64_t ReadU64(const uint8_t* p) noexcept {
    uint64_t v;
    std::memcpy(&v, p, 8);
    return v;
}

inline void WriteU64(uint8_t* p, uint64_t v) noexcept {
    std::memcpy(p, &v, 8);
}

bool TryResizeBytes(std::vector<uint8_t>& buf, size_t sz) noexcept {
    try {
        buf.resize(sz);
        return true;
    } catch (...) {
        buf.clear();
        buf.shrink_to_fit();
        return false;
    }
}

// Reads large .cat or .z files up to maxBytes (default 1 GiB, needed for 280.5 MB ui_Action_mdl.cat
// which exceeds common.cpp::ReadFileBytes's 256 MiB cap) without ever throwing std::bad_alloc.
bool ReadCatFileBytesNoThrow(
    const std::wstring& path,
    std::vector<uint8_t>& out,
    uint64_t maxBytes = 1024ULL * 1024ULL * 1024ULL) noexcept {
    HookGuard guard;
    out.clear();

    HANDLE h = CreateFileW(
        path.c_str(),
        GENERIC_READ,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        nullptr,
        OPEN_EXISTING,
        FILE_FLAG_SEQUENTIAL_SCAN,
        nullptr);
    if (h == INVALID_HANDLE_VALUE) {
        return false;
    }

    LARGE_INTEGER li{};
    if (!GetFileSizeEx(h, &li) || li.QuadPart < 0 ||
        static_cast<uint64_t>(li.QuadPart) > maxBytes) {
        CloseHandle(h);
        return false;
    }

    const size_t sz = static_cast<size_t>(li.QuadPart);
    if (!TryResizeBytes(out, sz)) {
        CloseHandle(h);
        return false;
    }

    size_t offset = 0;
    while (offset < sz) {
        DWORD chunk = static_cast<DWORD>(std::min<size_t>(sz - offset, 16U * 1024U * 1024U));
        DWORD got = 0;
        if (!ReadFile(h, out.data() + offset, chunk, &got, nullptr) || got == 0) {
            CloseHandle(h);
            out.clear();
            out.shrink_to_fit();
            return false;
        }
        offset += got;
    }

    CloseHandle(h);
    return true;
}

std::wstring ToWindowsRelPath(const std::string& utf8Rel) {
    std::wstring w = Utf8ToWide(utf8Rel);
    for (wchar_t& c : w) {
        if (c == L'/') c = L'\\';
    }
    while (!w.empty() && (w.front() == L'\\' || w.front() == L'/')) {
        w.erase(w.begin());
    }
    return w;
}

bool ParseLazyFlag(const nlohmann::json& obj) {
    if (obj.contains("lazy") && obj["lazy"].is_boolean()) {
        return obj["lazy"].get<bool>();
    }
    return false;
}

bool ParseJsonU64(const nlohmann::json& v, uint64_t& out) {
    if (v.is_number_unsigned()) {
        out = v.get<uint64_t>();
        return true;
    }
    if (v.is_number_integer()) {
        int64_t iv = v.get<int64_t>();
        if (iv < 0) return false;
        out = static_cast<uint64_t>(iv);
        return true;
    }
    if (v.is_string()) {
        // String numeric fields in texture manifest v1 are hex hashes (src_fnv1a64 / src_crc32).
        std::string s = TrimAscii(v.get<std::string>());
        if (s.empty()) return false;
        const char* p = s.c_str();
        if (s.size() >= 2 && p[0] == '0' && (p[1] == 'x' || p[1] == 'X')) {
            p += 2;
        }
        if (*p == '\0') return false;
        errno = 0;
        char* end = nullptr;
        unsigned long long val = std::strtoull(p, &end, 16);
        if (errno == ERANGE || !end || *end != '\0') return false;
        out = static_cast<uint64_t>(val);
        return true;
    }
    return false;
}

bool ParseJsonU32(const nlohmann::json& v, uint32_t& out) {
    uint64_t tmp = 0;
    if (!ParseJsonU64(v, tmp) || tmp > 0xFFFFFFFFULL) return false;
    out = static_cast<uint32_t>(tmp);
    return true;
}

uint64_t FoldU64(uint64_t seed, uint64_t val) noexcept {
    return Fnv1a64(&val, sizeof(val), seed);
}

uint64_t FoldStr(uint64_t seed, const std::string& s) noexcept {
    seed = FoldU64(seed, static_cast<uint64_t>(s.size()));
    return Fnv1a64(s.data(), s.size(), seed);
}

uint64_t FoldFileSig(uint64_t seed, const FileSig& sig) noexcept {
    seed = FoldU64(seed, sig.exists ? 1ULL : 0ULL);
    seed = FoldU64(seed, sig.size);
    seed = FoldU64(seed, sig.mtime);
    return seed;
}

bool IsCacheFreshWithMeta(
    const std::wstring& cachePath,
    const std::wstring& metaPath,
    const FileSig& srcSig,
    uint64_t patchHash,
    uint32_t mergerVersion) {
    if (!srcSig.exists) return false;
    FileSig cacheSig = GetFileSig(cachePath);
    if (!cacheSig.exists || cacheSig.size == 0) return false;

    std::string meta;
    if (!ReadFileText(metaPath, meta)) return false;

    uint64_t mSize = 0, mTime = 0, mHash = 0;
    uint32_t mVer = 0;
    if (std::sscanf(meta.c_str(), "%llu|%llu|%llx|%u",
                    reinterpret_cast<unsigned long long*>(&mSize),
                    reinterpret_cast<unsigned long long*>(&mTime),
                    reinterpret_cast<unsigned long long*>(&mHash),
                    &mVer) != 4) {
        return false;
    }
    return mSize == srcSig.size && mTime == srcSig.mtime && mHash == patchHash && mVer == mergerVersion;
}

bool WriteCacheMetaAt(
    const std::wstring& metaPath,
    const FileSig& srcSig,
    uint64_t patchHash,
    uint32_t mergerVersion) {
    char buf[128];
    int n = std::snprintf(
        buf, sizeof(buf), "%llu|%llu|%llx|%u\n",
        static_cast<unsigned long long>(srcSig.size),
        static_cast<unsigned long long>(srcSig.mtime),
        static_cast<unsigned long long>(patchHash),
        mergerVersion);
    if (n <= 0) return false;
    return WriteFileAtomic(metaPath, buf, static_cast<size_t>(n));
}

std::wstring MakeSharedMetaPath(const std::wstring& sharedCacheAbs, size_t idx) {
    return sharedCacheAbs + L"." + std::to_wstring(idx) + L".meta";
}

bool VerifyDdsDx10Header(
    const uint8_t* p,
    size_t len,
    uint32_t expW,
    uint32_t expH,
    uint32_t expDxgi) noexcept {
    if (!p || len < 148) return false;
    if (std::memcmp(p, "DDS ", 4) != 0) return false;
    if (ReadU32(p + 4) != 124) return false;          // dwSize
    if (ReadU32(p + 12) != expH) return false;        // dwHeight
    if (ReadU32(p + 16) != expW) return false;        // dwWidth
    if (ReadU32(p + 28) != 1) return false;           // dwMipMapCount
    if (std::memcmp(p + 84, "DX10", 4) != 0) return false;
    if (ReadU32(p + 128) != expDxgi) return false;    // dxgiFormat
    return true;
}

bool InflateZlibExact(
    const std::wstring& zPath,
    uint32_t minBytes,
    uint32_t maxBytes,
    uint32_t expectedBytes,
    std::vector<uint8_t>& outPayload,
    std::string* errOut) {
    outPayload.clear();
    if (expectedBytes < minBytes || expectedBytes > maxBytes) {
        if (errOut) *errOut = "Invalid expected uncompressed byte count";
        return false;
    }

    std::vector<uint8_t> comp;
    if (!ReadCatFileBytesNoThrow(zPath, comp, 128ULL * 1024ULL * 1024ULL) || comp.empty()) {
        if (errOut) *errOut = "Failed to read .z payload";
        return false;
    }

    // Allocate +1 byte so we detect if stream decompresses larger than expectedBytes
    if (!TryResizeBytes(outPayload, static_cast<size_t>(expectedBytes) + 1U)) {
        if (errOut) *errOut = "Out of memory allocating inflate buffer";
        return false;
    }

    mz_ulong dstLen = static_cast<mz_ulong>(outPayload.size());
    mz_ulong srcLen = static_cast<mz_ulong>(comp.size());
    int rc = mz_uncompress2(outPayload.data(), &dstLen, comp.data(), &srcLen);
    if (rc != MZ_OK || dstLen != expectedBytes) {
        if (errOut) {
            *errOut = "zlib inflate failed (rc=" + std::to_string(rc) +
                      ", got=" + std::to_string(dstLen) +
                      ", exp=" + std::to_string(expectedBytes) + ")";
        }
        outPayload.clear();
        return false;
    }
    outPayload.resize(expectedBytes);
    return true;
}

bool InflateDdsZ(
    const std::wstring& zPath,
    uint32_t expectedDdsBytes,
    std::vector<uint8_t>& outDds,
    std::string* errOut) {
    return InflateZlibExact(zPath, 148U, 128U * 1024U * 1024U, expectedDdsBytes, outDds, errOut);
}

bool InflateTmdZ(
    const std::wstring& zPath,
    uint32_t expectedTmdBytes,
    std::vector<uint8_t>& outTmd,
    std::string* errOut) {
    if (!InflateZlibExact(zPath, 16U, 64U * 1024U * 1024U, expectedTmdBytes, outTmd, errOut)) {
        return false;
    }
    if (outTmd.size() < 4 || std::memcmp(outTmd.data(), "tmd0", 4) != 0) {
        if (errOut) *errOut = "Inflated .tmd.z payload missing 'tmd0' magic";
        outTmd.clear();
        return false;
    }
    return true;
}

bool AreFilesByteIdenticalStreaming(const std::wstring& pathA, const std::wstring& pathB) {
    HookGuard guard;
    FileSig sigA = GetFileSig(pathA);
    FileSig sigB = GetFileSig(pathB);
    if (!sigA.exists || !sigB.exists || sigA.size != sigB.size) {
        return false;
    }

    HANDLE hA = CreateFileW(
        pathA.c_str(), GENERIC_READ,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        nullptr, OPEN_EXISTING, FILE_FLAG_SEQUENTIAL_SCAN, nullptr);
    if (hA == INVALID_HANDLE_VALUE) return false;

    HANDLE hB = CreateFileW(
        pathB.c_str(), GENERIC_READ,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        nullptr, OPEN_EXISTING, FILE_FLAG_SEQUENTIAL_SCAN, nullptr);
    if (hB == INVALID_HANDLE_VALUE) {
        CloseHandle(hA);
        return false;
    }

    constexpr size_t kChunk = 1024 * 1024; // 1 MiB per handle -> 2 MiB peak RAM
    std::vector<uint8_t> bufA;
    std::vector<uint8_t> bufB;
    if (!TryResizeBytes(bufA, kChunk) || !TryResizeBytes(bufB, kChunk)) {
        CloseHandle(hB);
        CloseHandle(hA);
        return false;
    }

    uint64_t remaining = sigA.size;
    bool same = true;
    while (remaining > 0) {
        DWORD toRead = static_cast<DWORD>(std::min<uint64_t>(remaining, kChunk));
        DWORD gotA = 0, gotB = 0;
        if (!ReadFile(hA, bufA.data(), toRead, &gotA, nullptr) ||
            !ReadFile(hB, bufB.data(), toRead, &gotB, nullptr) ||
            gotA != toRead || gotB != toRead) {
            same = false;
            break;
        }
        if (std::memcmp(bufA.data(), bufB.data(), toRead) != 0) {
            same = false;
            break;
        }
        remaining -= toRead;
    }

    CloseHandle(hB);
    CloseHandle(hA);
    return same;
}

bool ReadPzzeCatUncompressed(
    const std::wstring& srcAbs,
    const std::string& labelUtf8,
    uint64_t minUncompSz,
    std::vector<uint8_t>& outUncomp) {
    outUncomp.clear();
    std::vector<uint8_t> srcCat;
    if (!ReadCatFileBytesNoThrow(srcAbs, srcCat, 512ULL * 1024ULL * 1024ULL) ||
        srcCat.size() < 0x1A ||
        std::memcmp(srcCat.data(), "PZZEcat\0", 8) != 0) {
        LogInfo("TexPatch: Invalid PZZEcat header in %s", labelUtf8.c_str());
        return false;
    }

    uint64_t uncompSz = ReadU64(srcCat.data() + 8);
    uint64_t dataOff = ReadU64(srcCat.data() + 16);
    if (dataOff < 0x18 || dataOff >= srcCat.size() ||
        uncompSz < minUncompSz || uncompSz > 512ULL * 1024ULL * 1024ULL) {
        LogInfo("TexPatch: Invalid PZZEcat bounds in %s (uncomp=%llu, off=%llu)",
                labelUtf8.c_str(),
                static_cast<unsigned long long>(uncompSz),
                static_cast<unsigned long long>(dataOff));
        return false;
    }

    if (!TryResizeBytes(outUncomp, static_cast<size_t>(uncompSz))) {
        LogInfo("TexPatch: Out of memory inflating PZZEcat %s (%llu B)",
                labelUtf8.c_str(), static_cast<unsigned long long>(uncompSz));
        return false;
    }

    mz_ulong dstLen = static_cast<mz_ulong>(uncompSz);
    mz_ulong srcLen = static_cast<mz_ulong>(srcCat.size() - static_cast<size_t>(dataOff));
    int rc = mz_uncompress2(outUncomp.data(), &dstLen, srcCat.data() + dataOff, &srcLen);
    // Release compressed source buffer immediately before any further allocation
    std::vector<uint8_t>().swap(srcCat);
    if (rc != MZ_OK || dstLen != uncompSz) {
        LogInfo("TexPatch: PZZEcat inflate failed for %s (rc=%d)", labelUtf8.c_str(), rc);
        outUncomp.clear();
        outUncomp.shrink_to_fit();
        return false;
    }
    return true;
}

bool CompressAndWritePzzeCat(
    const std::wstring& cacheAbs,
    const std::string& labelUtf8,
    std::vector<uint8_t>& uncomp,
    size_t& outCompressedBytes) {
    outCompressedBytes = 0;
    const size_t uncompSize = uncomp.size();
    mz_ulong compBound = mz_compressBound(static_cast<mz_ulong>(uncompSize));
    std::vector<uint8_t> outCat;
    if (!TryResizeBytes(outCat, 0x18U + static_cast<size_t>(compBound))) {
        LogInfo("TexPatch: Out of memory compressing PZZEcat %s", labelUtf8.c_str());
        return false;
    }

    std::memcpy(outCat.data(), "PZZEcat\0", 8);
    WriteU64(outCat.data() + 8, static_cast<uint64_t>(uncompSize));
    WriteU64(outCat.data() + 16, 0x18ULL);

    mz_ulong compLen = compBound;
    int zrc = mz_compress2(
        outCat.data() + 0x18, &compLen,
        uncomp.data(), static_cast<mz_ulong>(uncompSize),
        MZ_BEST_SPEED);
    // Release uncompressed buffer before atomic disk write
    std::vector<uint8_t>().swap(uncomp);
    if (zrc != MZ_OK) {
        LogInfo("TexPatch: PZZEcat deflate failed for %s (rc=%d)", labelUtf8.c_str(), zrc);
        return false;
    }
    outCat.resize(0x18U + static_cast<size_t>(compLen));
    outCompressedBytes = outCat.size();

    if (!WriteFileAtomic(cacheAbs, outCat.data(), outCat.size())) {
        LogInfo("TexPatch: Failed writing cached %s", WideToUtf8(cacheAbs).c_str());
        return false;
    }
    return true;
}

struct LoadedHashDdsEntry {
    LazyHashDdsEntry meta;
    std::vector<uint8_t> payload;
};

struct LoadedTmdEntry {
    LazyTmdPatchEntry meta;
    std::vector<uint8_t> payload;
};

void LoadHashDdsEntries(
    const std::wstring& texDir,
    const std::vector<LazyHashDdsEntry>& specs,
    std::vector<LoadedHashDdsEntry>& outLoaded) {
    outLoaded.clear();
    outLoaded.reserve(specs.size());
    for (const auto& e : specs) {
        LoadedHashDdsEntry le;
        le.meta = e;
        std::string infErr;
        std::wstring zPath = texDir + L"\\" + ToWindowsRelPath(e.file);
        if (!InflateDdsZ(zPath, e.ddsBytes, le.payload, &infErr)) {
            LogInfo("TexPatch: Failed inflating '%s': %s", e.file.c_str(), infErr.c_str());
            continue;
        }
        if (!VerifyDdsDx10Header(le.payload.data(), le.payload.size(), e.width, e.height, e.dxgi)) {
            LogInfo("TexPatch: Patch DDS header mismatch in '%s'", e.file.c_str());
            continue;
        }
        outLoaded.push_back(std::move(le));
    }
}

void LoadTmdPatchEntries(
    const std::wstring& texDir,
    const std::vector<LazyTmdPatchEntry>& specs,
    std::vector<LoadedTmdEntry>& outLoaded) {
    outLoaded.clear();
    outLoaded.reserve(specs.size());
    for (const auto& t : specs) {
        LoadedTmdEntry lt;
        lt.meta = t;
        std::string infErr;
        std::wstring zPath = texDir + L"\\" + ToWindowsRelPath(t.file);
        if (!InflateTmdZ(zPath, t.bytes, lt.payload, &infErr)) {
            LogInfo("TexPatch: Failed inflating '%s': %s", t.file.c_str(), infErr.c_str());
            continue;
        }
        outLoaded.push_back(std::move(lt));
    }
}

bool ParseHashDdsJsonEntries(
    const nlohmann::json& arr,
    const std::wstring& texDir,
    uint64_t& ioCombinedHash,
    std::vector<LazyHashDdsEntry>& outEntries) {
    if (!arr.is_array()) return false;
    for (const auto& ej : arr) {
        if (!ej.is_object()) continue;
        LazyHashDdsEntry e;
        if (!ej.contains("file") || !ej["file"].is_string() ||
            !ej.contains("width") || !ParseJsonU32(ej["width"], e.width) ||
            !ej.contains("height") || !ParseJsonU32(ej["height"], e.height) ||
            !ej.contains("dxgi") || !ParseJsonU32(ej["dxgi"], e.dxgi) ||
            !ej.contains("dds_bytes") || !ParseJsonU32(ej["dds_bytes"], e.ddsBytes) ||
            !ej.contains("src_fnv1a64") || !ParseJsonU64(ej["src_fnv1a64"], e.srcFnv1a64) ||
            !ej.contains("src_crc32") || !ParseJsonU32(ej["src_crc32"], e.srcCrc32)) {
            continue;
        }
        e.id = (ej.contains("id") && ej["id"].is_string()) ? ej["id"].get<std::string>() : "";
        e.file = ej["file"].get<std::string>();
        std::wstring zPath = texDir + L"\\" + ToWindowsRelPath(e.file);
        FileSig pSig = GetFileSig(zPath);
        ioCombinedHash = FoldStr(ioCombinedHash, e.id);
        ioCombinedHash = FoldStr(ioCombinedHash, e.file);
        ioCombinedHash = FoldU64(ioCombinedHash, e.width);
        ioCombinedHash = FoldU64(ioCombinedHash, e.height);
        ioCombinedHash = FoldU64(ioCombinedHash, e.dxgi);
        ioCombinedHash = FoldU64(ioCombinedHash, e.ddsBytes);
        ioCombinedHash = FoldU64(ioCombinedHash, e.srcFnv1a64);
        ioCombinedHash = FoldU64(ioCombinedHash, e.srcCrc32);
        ioCombinedHash = FoldFileSig(ioCombinedHash, pSig);
        outEntries.push_back(std::move(e));
    }
    return true;
}

bool ParseTmdPatchJsonEntries(
    const nlohmann::json& arr,
    const std::wstring& texDir,
    uint64_t& ioCombinedHash,
    std::vector<LazyTmdPatchEntry>& outEntries) {
    if (!arr.is_array()) return false;
    ioCombinedHash = FoldStr(ioCombinedHash, "tmd_patches_v1");
    for (const auto& tj : arr) {
        if (!tj.is_object()) continue;
        LazyTmdPatchEntry t;
        if (!tj.contains("sub_name") || !tj["sub_name"].is_string() ||
            !tj.contains("file") || !tj["file"].is_string() ||
            !tj.contains("bytes") || !ParseJsonU32(tj["bytes"], t.bytes) ||
            !tj.contains("src_fnv1a64") || !ParseJsonU64(tj["src_fnv1a64"], t.srcFnv1a64) ||
            !tj.contains("src_crc32") || !ParseJsonU32(tj["src_crc32"], t.srcCrc32)) {
            continue;
        }
        t.id = (tj.contains("id") && tj["id"].is_string()) ? tj["id"].get<std::string>() : "";
        t.subName = TrimAscii(tj["sub_name"].get<std::string>());
        t.file = tj["file"].get<std::string>();
        if (t.subName.empty() || t.file.empty()) continue;

        std::wstring zPath = texDir + L"\\" + ToWindowsRelPath(t.file);
        FileSig tSig = GetFileSig(zPath);
        ioCombinedHash = FoldStr(ioCombinedHash, t.id);
        ioCombinedHash = FoldStr(ioCombinedHash, t.subName);
        ioCombinedHash = FoldStr(ioCombinedHash, t.file);
        ioCombinedHash = FoldU64(ioCombinedHash, t.bytes);
        ioCombinedHash = FoldU64(ioCombinedHash, t.srcFnv1a64);
        ioCombinedHash = FoldU64(ioCombinedHash, t.srcCrc32);
        ioCombinedHash = FoldFileSig(ioCombinedHash, tSig);
        outEntries.push_back(std::move(t));
    }
    return true;
}

// Fast in-place multi-occurrence DDS DX10 hash patcher.
// Replaces EVERY matching (width, height, dxgi, dds_bytes, src_fnv1a64, src_crc32) occurrence
// across buf[0..n), advancing past e.ddsBytes after each replacement.
uint32_t PatchDdsInBufferByHash(
    uint8_t* buf,
    size_t n,
    const std::vector<LoadedHashDdsEntry>& entries) noexcept {
    if (!buf || n < 148 || entries.empty()) return 0;

    uint32_t patchedCount = 0;
    size_t pos = 0;
    while (pos + 148 <= n) {
        const void* hit = std::memchr(buf + pos, 'D', (n - 147) - pos);
        if (!hit) break;
        size_t off = static_cast<size_t>(static_cast<const uint8_t*>(hit) - buf);
        if (buf[off + 1] == 'D' && buf[off + 2] == 'S' && buf[off + 3] == ' ') {
            if (ReadU32(buf + off + 4) == 124 &&
                ReadU32(buf + off + 28) == 1 &&
                std::memcmp(buf + off + 84, "DX10", 4) == 0) {
                uint32_t h = ReadU32(buf + off + 12);
                uint32_t w = ReadU32(buf + off + 16);
                uint32_t dxgi = ReadU32(buf + off + 128);
                for (const auto& le : entries) {
                    const auto& e = le.meta;
                    if (e.width == w && e.height == h && e.dxgi == dxgi &&
                        off + static_cast<size_t>(e.ddsBytes) <= n) {
                        uint64_t fnv = Fnv1a64(buf + off, e.ddsBytes);
                        if (fnv == e.srcFnv1a64) {
                            uint32_t crc = static_cast<uint32_t>(
                                mz_crc32(MZ_CRC32_INIT, buf + off, e.ddsBytes));
                            if (crc == e.srcCrc32) {
                                std::memcpy(buf + off, le.payload.data(), e.ddsBytes);
                                ++patchedCount;
                                off += static_cast<size_t>(e.ddsBytes) - 1U;
                                break;
                            }
                        }
                    }
                }
            }
        }
        pos = off + 1U;
    }
    return patchedCount;
}

// In-place Tamsoft raw model .cat tmd0 subfile patcher (used for vector battle callouts in ui_Action_mdl.cat).
uint32_t PatchTmdInRawCatBuffer(
    uint8_t* buf,
    size_t bufSize,
    const std::vector<LoadedTmdEntry>& tmdEntries,
    const char* labelUtf8) noexcept {
    if (!buf || tmdEntries.empty()) return 0;
    if (bufSize < 0x20 || ReadU32(buf + 0x00) != 1U || ReadU32(buf + 0x04) != 1U) {
        LogInfo("TexPatch: Outer raw .cat header mismatch (expected 1,1) for tmd_patches in %s", labelUtf8);
        return 0;
    }

    uint32_t subOff = ReadU32(buf + 0x0C);
    if (subOff < 0x10U || static_cast<size_t>(subOff) + 0x20U > bufSize) {
        LogInfo("TexPatch: Invalid subOff=0x%x for tmd_patches in %s", subOff, labelUtf8);
        return 0;
    }

    uint8_t* sub = buf + subOff;
    const size_t subLen = bufSize - static_cast<size_t>(subOff);
    uint32_t nItems = ReadU32(sub + 0x04);
    if (nItems < 2U || nItems > 100000U ||
        0x14ULL + 4ULL * static_cast<uint64_t>(nItems) > subLen) {
        LogInfo("TexPatch: Invalid sub header nItems=%u for tmd_patches in %s", nItems, labelUtf8);
        return 0;
    }

    const uint8_t* offsPtr = sub + 0x14;
    uint32_t offs0 = ReadU32(offsPtr + 0);
    uint32_t offs1 = ReadU32(offsPtr + 4);
    if (offs0 >= subLen || offs1 > subLen || offs0 >= offs1) {
        LogInfo("TexPatch: Invalid subfile name list bounds in %s", labelUtf8);
        return 0;
    }

    size_t nameEnd = offs0;
    while (nameEnd < offs1 && sub[nameEnd] != 0) {
        ++nameEnd;
    }
    std::string_view nameBlob(reinterpret_cast<const char*>(sub + offs0), nameEnd - offs0);

    // Note: names appear TWICE in Tamsoft model .cat archives (0..K-1 are tmd0 meshes, K..2K-1 are texture banks),
    // so keep all indexed names in order rather than collapsing duplicates in an unordered_map.
    std::vector<std::string> subNames;
    try {
        subNames.reserve(nItems - 1U);
        size_t p = 0;
        while (p < nameBlob.size() && subNames.size() < static_cast<size_t>(nItems - 1U)) {
            size_t comma = nameBlob.find(',', p);
            std::string_view tok = (comma == std::string_view::npos)
                ? nameBlob.substr(p)
                : nameBlob.substr(p, comma - p);
            std::string clean = TrimAscii(tok);
            if (!clean.empty()) {
                subNames.push_back(std::move(clean));
            }
            if (comma == std::string_view::npos) break;
            p = comma + 1U;
        }
    } catch (...) {
        return 0;
    }

    uint32_t patchedCount = 0;
    for (const auto& lt : tmdEntries) {
        const auto& t = lt.meta;
        uint32_t entryHits = 0;
        for (size_t idx = 0; idx < subNames.size(); ++idx) {
            if (subNames[idx] != t.subName) continue;

            uint64_t curOff = ReadU32(offsPtr + 4ULL * (idx + 1ULL));
            uint64_t nextOff = (idx + 2ULL < static_cast<size_t>(nItems))
                ? static_cast<uint64_t>(ReadU32(offsPtr + 4ULL * (idx + 2ULL)))
                : static_cast<uint64_t>(subLen);
            if (curOff > nextOff || nextOff > subLen) continue;
            if (curOff + static_cast<uint64_t>(t.bytes) > subLen) continue;
            if ((nextOff - curOff) != static_cast<uint64_t>(t.bytes)) continue;
            if (t.bytes < 4U || std::memcmp(sub + curOff, "tmd0", 4) != 0) continue;

            uint8_t* dst = sub + curOff;
            if (Fnv1a64(dst, t.bytes) != t.srcFnv1a64) continue;
            uint32_t crc = static_cast<uint32_t>(mz_crc32(MZ_CRC32_INIT, dst, t.bytes));
            if (crc != t.srcCrc32) continue;

            std::memcpy(dst, lt.payload.data(), t.bytes);
            ++patchedCount;
            ++entryHits;
        }
        if (entryHits == 0) {
            LogInfo("TexPatch: TMD subfile '%s' (%u B) did not match in %s",
                    t.subName.c_str(), t.bytes, labelUtf8);
        }
    }
    return patchedCount;
}

bool BuildPzzeCatNamedTarget(
    const std::wstring& srcAbs,
    const FileSig& srcSig,
    const std::string& targetRelUtf8,
    const std::wstring& texDir,
    const std::wstring& cacheAbs,
    const std::vector<LazyNamedTexEntry>& entries,
    uint64_t combinedHash,
    uint32_t mergerVersion,
    uint32_t& outPatchedCount,
    bool& outHardError) {
    outPatchedCount = 0;
    outHardError = false;

    std::vector<uint8_t> uncomp;
    if (!ReadPzzeCatUncompressed(srcAbs, targetRelUtf8, 0x121ULL, uncomp)) {
        outHardError = true;
        return false;
    }

    const size_t origUncompSize = uncomp.size();
    uint8_t* sub = uncomp.data() + 0x100;
    const size_t subLen = uncomp.size() - 0x100;
    if (subLen <= 0x20) {
        outHardError = true;
        return false;
    }

    uint32_t nItems = ReadU32(sub + 0x04);
    uint32_t type6 = ReadU32(sub + 0x08);
    if (type6 != 6 || nItems < 2 || nItems > 100000U ||
        0x14ULL + 4ULL * static_cast<uint64_t>(nItems) > subLen) {
        LogInfo("TexPatch: Unexpected Tamsoft texture bank header in %s (type=%u, n=%u)",
                targetRelUtf8.c_str(), type6, nItems);
        outHardError = true;
        return false;
    }

    const uint8_t* offsPtr = sub + 0x14;
    uint32_t offs0 = ReadU32(offsPtr + 0);
    uint32_t offs1 = ReadU32(offsPtr + 4);
    if (offs0 >= subLen || offs1 > subLen || offs0 >= offs1) {
        LogInfo("TexPatch: Invalid name list bounds in %s", targetRelUtf8.c_str());
        outHardError = true;
        return false;
    }

    size_t nameEnd = offs0;
    while (nameEnd < offs1 && sub[nameEnd] != 0) {
        ++nameEnd;
    }
    std::string_view nameBlob(reinterpret_cast<const char*>(sub + offs0), nameEnd - offs0);
    std::unordered_map<std::string, uint32_t> nameToIdx;
    nameToIdx.reserve(nItems);
    uint32_t curIdx = 0;
    size_t p = 0;
    while (p < nameBlob.size() && curIdx < nItems - 1) {
        size_t comma = nameBlob.find(',', p);
        std::string_view tok = (comma == std::string_view::npos)
            ? nameBlob.substr(p)
            : nameBlob.substr(p, comma - p);
        std::string clean = TrimAscii(tok);
        if (!clean.empty()) {
            nameToIdx.emplace(std::move(clean), curIdx++);
        }
        if (comma == std::string_view::npos) break;
        p = comma + 1;
    }

    uint32_t patchedCount = 0;
    for (const auto& e : entries) {
        auto it = nameToIdx.find(e.name);
        if (it == nameToIdx.end()) {
            LogInfo("TexPatch: Named texture '%s' not found in %s", e.name.c_str(), targetRelUtf8.c_str());
            continue;
        }
        uint32_t idx = it->second;
        uint32_t so = ReadU32(offsPtr + 4ULL * (1U + idx));
        if (static_cast<uint64_t>(so) + 16ULL > subLen) continue;

        uint32_t hdrOff = ReadU32(sub + so + 0);
        uint32_t ddsSz = ReadU32(sub + so + 8);
        if (hdrOff < 16 || ddsSz < e.ddsBytes ||
            static_cast<uint64_t>(so) + hdrOff + e.ddsBytes > subLen) {
            LogInfo("TexPatch: Texture '%s' bounds/size mismatch (dds_sz=%u, exp>=%u)",
                    e.name.c_str(), ddsSz, e.ddsBytes);
            continue;
        }

        uint8_t* dstDds = sub + so + hdrOff;
        if (!VerifyDdsDx10Header(dstDds, e.ddsBytes, e.width, e.height, e.dxgi)) {
            LogInfo("TexPatch: Target DDS header mismatch for '%s' in %s", e.name.c_str(), targetRelUtf8.c_str());
            continue;
        }

        std::vector<uint8_t> patchDds;
        std::string infErr;
        std::wstring zPath = texDir + L"\\" + ToWindowsRelPath(e.file);
        if (!InflateDdsZ(zPath, e.ddsBytes, patchDds, &infErr)) {
            LogInfo("TexPatch: Failed inflating '%s': %s", e.file.c_str(), infErr.c_str());
            continue;
        }
        if (!VerifyDdsDx10Header(patchDds.data(), patchDds.size(), e.width, e.height, e.dxgi)) {
            LogInfo("TexPatch: Patch DDS header mismatch in '%s'", e.file.c_str());
            continue;
        }

        // Overwrite ONLY e.ddsBytes, preserving any trailing alignment bytes verbatim!
        std::memcpy(dstDds, patchDds.data(), e.ddsBytes);
        ++patchedCount;
    }

    if (patchedCount == 0) {
        LogInfo("TexPatch: 0 textures matched in %s (skipped)", targetRelUtf8.c_str());
        return false;
    }

    size_t compBytes = 0;
    if (!CompressAndWritePzzeCat(cacheAbs, targetRelUtf8, uncomp, compBytes)) {
        outHardError = true;
        return false;
    }
    WriteCacheMeta(cacheAbs, srcSig, combinedHash, mergerVersion);
    outPatchedCount = patchedCount;
    LogInfo("TexPatch: Patched %s (%u/%zu textures, %zu -> %zu bytes)",
            targetRelUtf8.c_str(), patchedCount, entries.size(), origUncompSize, compBytes);
    return true;
}

bool ProcessPzzeCatNamedItem(
    const nlohmann::json& item,
    const std::wstring& gameDir,
    const std::wstring& texDir,
    const std::wstring& cacheRoot,
    uint64_t manifestHash,
    uint32_t mergerVersion,
    std::vector<std::pair<std::wstring, std::wstring>>& outRedirects,
    TexPatchSummary* summary,
    std::vector<LazyTexTarget>* outLazy,
    bool forceEager) {
    if (!item.is_object() ||
        !item.contains("target_rel") || !item["target_rel"].is_string() ||
        !item.contains("cache_rel") || !item["cache_rel"].is_string() ||
        !item.contains("entries") || !item["entries"].is_array()) {
        return false;
    }

    const std::string targetRelUtf8 = item["target_rel"].get<std::string>();
    const std::string cacheRelUtf8 = item["cache_rel"].get<std::string>();
    const bool lazy = ParseLazyFlag(item);
    std::wstring targetRelW = ToWindowsRelPath(targetRelUtf8);
    std::wstring cacheRelW = ToWindowsRelPath(cacheRelUtf8);
    if (targetRelW.empty() || cacheRelW.empty()) return false;

    std::wstring srcAbs = gameDir + L"\\" + targetRelW;
    FileSig srcSig = GetFileSig(srcAbs);
    if (!srcSig.exists) {
        if (summary) ++summary->skippedMissingOrMismatch;
        LogInfo("TexPatch: Source missing (skipped): %s", targetRelUtf8.c_str());
        return true;
    }

    std::vector<LazyNamedTexEntry> entries;
    uint64_t combinedHash = FoldStr(manifestHash, targetRelUtf8);
    for (const auto& ej : item["entries"]) {
        if (!ej.is_object()) continue;
        LazyNamedTexEntry e;
        if (!ej.contains("name") || !ej["name"].is_string() ||
            !ej.contains("file") || !ej["file"].is_string() ||
            !ej.contains("width") || !ParseJsonU32(ej["width"], e.width) ||
            !ej.contains("height") || !ParseJsonU32(ej["height"], e.height) ||
            !ej.contains("dxgi") || !ParseJsonU32(ej["dxgi"], e.dxgi) ||
            !ej.contains("dds_bytes") || !ParseJsonU32(ej["dds_bytes"], e.ddsBytes)) {
            continue;
        }
        e.name = ej["name"].get<std::string>();
        e.file = ej["file"].get<std::string>();
        std::wstring filePath = texDir + L"\\" + ToWindowsRelPath(e.file);
        FileSig pSig = GetFileSig(filePath);
        combinedHash = FoldStr(combinedHash, e.name);
        combinedHash = FoldStr(combinedHash, e.file);
        combinedHash = FoldU64(combinedHash, e.width);
        combinedHash = FoldU64(combinedHash, e.height);
        combinedHash = FoldU64(combinedHash, e.dxgi);
        combinedHash = FoldU64(combinedHash, e.ddsBytes);
        combinedHash = FoldFileSig(combinedHash, pSig);
        entries.push_back(std::move(e));
    }
    if (entries.empty()) return true;

    std::wstring cacheAbs = cacheRoot + L"\\" + cacheRelW;
    if (IsCacheFresh(cacheAbs, srcSig, combinedHash, mergerVersion)) {
        outRedirects.emplace_back(targetRelW, cacheAbs);
        if (summary) {
            ++summary->redirectsRegistered;
            ++summary->warmCacheHits;
        }
        return true;
    }

    if (lazy && !forceEager) {
        if (summary) ++summary->lazyRegistered;
        if (outLazy) {
            LazyTexTarget lt;
            lt.kind = LazyTexKind::PzzeNamed;
            lt.targetRelUtf8 = targetRelUtf8;
            lt.targetRel = std::move(targetRelW);
            lt.gameDir = gameDir;
            lt.texDir = texDir;
            lt.cacheAbs = std::move(cacheAbs);
            lt.combinedHash = combinedHash;
            lt.mergerVersion = mergerVersion;
            lt.namedEntries = std::move(entries);
            outLazy->push_back(std::move(lt));
        }
        return true;
    }

    uint32_t patchedCount = 0;
    bool hardErr = false;
    if (!BuildPzzeCatNamedTarget(
            srcAbs, srcSig, targetRelUtf8, texDir, cacheAbs,
            entries, combinedHash, mergerVersion, patchedCount, hardErr)) {
        if (summary) ++summary->skippedMissingOrMismatch;
        return !hardErr;
    }

    outRedirects.emplace_back(targetRelW, cacheAbs);
    if (summary) {
        ++summary->redirectsRegistered;
        ++summary->coldBuilds;
        summary->texturesPatched += patchedCount;
    }
    return true;
}

bool BuildPzzeCatDdsHashTarget(
    const std::wstring& srcAbs,
    const FileSig& srcSig,
    const std::string& targetRelUtf8,
    const std::wstring& texDir,
    const std::wstring& cacheAbs,
    const std::vector<LazyHashDdsEntry>& entries,
    uint64_t combinedHash,
    uint32_t mergerVersion,
    uint32_t& outPatchedCount,
    bool& outHardError) {
    outPatchedCount = 0;
    outHardError = false;

    std::vector<LoadedHashDdsEntry> loadedEntries;
    LoadHashDdsEntries(texDir, entries, loadedEntries);
    if (loadedEntries.empty()) {
        return false;
    }

    std::vector<uint8_t> uncomp;
    if (!ReadPzzeCatUncompressed(srcAbs, targetRelUtf8, 148ULL, uncomp)) {
        outHardError = true;
        return false;
    }

    const size_t origUncompSize = uncomp.size();
    uint32_t patchedCount = PatchDdsInBufferByHash(uncomp.data(), uncomp.size(), loadedEntries);
    if (patchedCount == 0) {
        LogInfo("TexPatch: 0 hash-matched textures in PZZEcat %s (skipped)", targetRelUtf8.c_str());
        return false;
    }

    size_t compBytes = 0;
    if (!CompressAndWritePzzeCat(cacheAbs, targetRelUtf8, uncomp, compBytes)) {
        outHardError = true;
        return false;
    }
    WriteCacheMeta(cacheAbs, srcSig, combinedHash, mergerVersion);
    outPatchedCount = patchedCount;
    LogInfo("TexPatch: Patched PZZEcat-hash %s (%u DDS replacements from %zu entries, %zu -> %zu bytes)",
            targetRelUtf8.c_str(), patchedCount, loadedEntries.size(), origUncompSize, compBytes);
    return true;
}

bool ProcessPzzeCatDdsHashItem(
    const nlohmann::json& item,
    const std::wstring& gameDir,
    const std::wstring& texDir,
    const std::wstring& cacheRoot,
    uint64_t manifestHash,
    uint32_t mergerVersion,
    std::vector<std::pair<std::wstring, std::wstring>>& outRedirects,
    TexPatchSummary* summary,
    std::vector<LazyTexTarget>* outLazy,
    bool forceEager) {
    if (!item.is_object() ||
        !item.contains("target_rel") || !item["target_rel"].is_string() ||
        !item.contains("cache_rel") || !item["cache_rel"].is_string() ||
        !item.contains("entries") || !item["entries"].is_array()) {
        return false;
    }

    const std::string targetRelUtf8 = item["target_rel"].get<std::string>();
    const std::string cacheRelUtf8 = item["cache_rel"].get<std::string>();
    const bool lazy = ParseLazyFlag(item);
    std::wstring targetRelW = ToWindowsRelPath(targetRelUtf8);
    std::wstring cacheRelW = ToWindowsRelPath(cacheRelUtf8);
    if (targetRelW.empty() || cacheRelW.empty()) return false;

    std::wstring srcAbs = gameDir + L"\\" + targetRelW;
    FileSig srcSig = GetFileSig(srcAbs);
    if (!srcSig.exists) {
        if (summary) ++summary->skippedMissingOrMismatch;
        LogInfo("TexPatch: Source missing (skipped): %s", targetRelUtf8.c_str());
        return true;
    }

    uint64_t combinedHash = FoldStr(manifestHash, "pzzecat_dds_hash_v1");
    combinedHash = FoldStr(combinedHash, targetRelUtf8);
    combinedHash = FoldStr(combinedHash, cacheRelUtf8);

    std::vector<LazyHashDdsEntry> entries;
    ParseHashDdsJsonEntries(item["entries"], texDir, combinedHash, entries);
    if (entries.empty()) return true;

    std::wstring cacheAbs = cacheRoot + L"\\" + cacheRelW;
    if (IsCacheFresh(cacheAbs, srcSig, combinedHash, mergerVersion)) {
        outRedirects.emplace_back(targetRelW, cacheAbs);
        if (summary) {
            ++summary->redirectsRegistered;
            ++summary->warmCacheHits;
        }
        return true;
    }

    if (lazy && !forceEager) {
        if (summary) ++summary->lazyRegistered;
        if (outLazy) {
            LazyTexTarget lt;
            lt.kind = LazyTexKind::PzzeDdsHash;
            lt.targetRelUtf8 = targetRelUtf8;
            lt.targetRel = std::move(targetRelW);
            lt.gameDir = gameDir;
            lt.texDir = texDir;
            lt.cacheAbs = std::move(cacheAbs);
            lt.combinedHash = combinedHash;
            lt.mergerVersion = mergerVersion;
            lt.ddsEntries = std::move(entries);
            outLazy->push_back(std::move(lt));
        }
        return true;
    }

    uint32_t patchedCount = 0;
    bool hardErr = false;
    if (!BuildPzzeCatDdsHashTarget(
            srcAbs, srcSig, targetRelUtf8, texDir, cacheAbs,
            entries, combinedHash, mergerVersion, patchedCount, hardErr)) {
        if (summary) ++summary->skippedMissingOrMismatch;
        return !hardErr;
    }

    outRedirects.emplace_back(targetRelW, cacheAbs);
    if (summary) {
        ++summary->redirectsRegistered;
        ++summary->coldBuilds;
        summary->texturesPatched += patchedCount;
    }
    return true;
}

bool PatchRawCatBufferByHash(
    const std::wstring& srcAbs,
    const std::wstring& dstCacheAbs,
    const char* labelUtf8,
    const std::vector<LoadedHashDdsEntry>& loadedDds,
    const std::vector<LoadedTmdEntry>& loadedTmd,
    uint32_t& outDdsPatched,
    uint32_t& outTmdPatched) {
    outDdsPatched = 0;
    outTmdPatched = 0;

    std::vector<uint8_t> buf;
    if (!ReadCatFileBytesNoThrow(srcAbs, buf) || buf.size() < 32) {
        return false;
    }

    if (!loadedDds.empty() && buf.size() >= 148) {
        outDdsPatched = PatchDdsInBufferByHash(buf.data(), buf.size(), loadedDds);
    }
    if (!loadedTmd.empty()) {
        outTmdPatched = PatchTmdInRawCatBuffer(buf.data(), buf.size(), loadedTmd, labelUtf8);
    }

    if (outDdsPatched + outTmdPatched == 0) {
        return false;
    }
    return WriteFileAtomic(dstCacheAbs, buf.data(), buf.size());
}

bool ProcessRawCatDdsHashGroup(
    const nlohmann::json& group,
    const std::wstring& gameDir,
    const std::wstring& texDir,
    const std::wstring& cacheRoot,
    uint64_t manifestHash,
    uint32_t mergerVersion,
    std::vector<std::pair<std::wstring, std::wstring>>& outRedirects,
    TexPatchSummary* summary,
    std::vector<LazyTexTarget>* outLazy,
    bool forceEager) {
    const bool hasEntries = group.is_object() && group.contains("entries") && group["entries"].is_array();
    const bool hasTmd = group.is_object() && group.contains("tmd_patches") && group["tmd_patches"].is_array();
    if (!group.is_object() ||
        !group.contains("target_rels") || !group["target_rels"].is_array() ||
        !group.contains("cache_rel_shared") || !group["cache_rel_shared"].is_string() ||
        (!hasEntries && !hasTmd)) {
        return false;
    }

    const bool lazy = ParseLazyFlag(group);
    std::vector<std::string> targetRelsUtf8;
    std::vector<std::wstring> targetRelsW;
    for (const auto& tr : group["target_rels"]) {
        if (!tr.is_string()) continue;
        std::string s = tr.get<std::string>();
        std::wstring w = ToWindowsRelPath(s);
        if (!w.empty()) {
            targetRelsUtf8.push_back(std::move(s));
            targetRelsW.push_back(std::move(w));
        }
    }
    if (targetRelsW.empty()) return true;

    std::string cacheSharedUtf8 = group["cache_rel_shared"].get<std::string>();
    std::wstring cacheSharedW = ToWindowsRelPath(cacheSharedUtf8);
    if (cacheSharedW.empty()) return false;
    std::wstring sharedCacheAbs = cacheRoot + L"\\" + cacheSharedW;

    uint64_t combinedHash = FoldStr(manifestHash, cacheSharedUtf8);
    std::vector<LazyHashDdsEntry> entries;
    if (hasEntries) {
        ParseHashDdsJsonEntries(group["entries"], texDir, combinedHash, entries);
    }
    std::vector<LazyTmdPatchEntry> tmdEntries;
    if (hasTmd) {
        ParseTmdPatchJsonEntries(group["tmd_patches"], texDir, combinedHash, tmdEntries);
    }
    if (entries.empty() && tmdEntries.empty()) return true;

    const size_t nTargets = targetRelsW.size();
    std::vector<std::wstring> srcAbs(nTargets);
    std::vector<std::wstring> ownCacheAbs(nTargets);
    std::vector<FileSig> srcSigs(nTargets);

    auto sharedMetaPath = [&](size_t k) -> std::wstring {
        return MakeSharedMetaPath(sharedCacheAbs, k);
    };

    size_t primaryIdx = nTargets;
    for (size_t k = 0; k < nTargets; ++k) {
        srcAbs[k] = gameDir + L"\\" + targetRelsW[k];
        ownCacheAbs[k] = cacheRoot + L"\\" + targetRelsW[k];
        srcSigs[k] = GetFileSig(srcAbs[k]);
        if (!srcSigs[k].exists) {
            if (summary) ++summary->skippedMissingOrMismatch;
            continue;
        }
        if (primaryIdx == nTargets) primaryIdx = k;
    }
    if (primaryIdx == nTargets) {
        return true;
    }

    // Pass 1: Fast warm-launch freshness check (ZERO large file reads!)
    // Evaluate primaryIdx FIRST: a consumer (k != primaryIdx) may trust sharedCacheAbs ONLY
    // when primaryIdx's own shared sidecar is still fresh. If primaryIdx changed (or newly appeared
    // before a previously-primary target), invalidate all non-primary shared sidecars so cold/lazy
    // builds re-dedup against the rebuilt primary via byte compare!
    bool sharedCacheValid = false;
    std::vector<size_t> coldIndices;

    const bool primarySharedWarm = IsCacheFreshWithMeta(
        sharedCacheAbs, sharedMetaPath(primaryIdx), srcSigs[primaryIdx], combinedHash, mergerVersion);
    if (primarySharedWarm) {
        sharedCacheValid = true;
        outRedirects.emplace_back(targetRelsW[primaryIdx], sharedCacheAbs);
        if (summary) {
            ++summary->redirectsRegistered;
            ++summary->warmCacheHits;
        }
    } else {
        for (size_t k = 0; k < nTargets; ++k) {
            if (k != primaryIdx) {
                DeleteFileW(sharedMetaPath(k).c_str());
            }
        }
        coldIndices.push_back(primaryIdx);
    }

    for (size_t k = 0; k < nTargets; ++k) {
        if (k == primaryIdx || !srcSigs[k].exists) continue;
        if (primarySharedWarm &&
            IsCacheFreshWithMeta(sharedCacheAbs, sharedMetaPath(k), srcSigs[k], combinedHash, mergerVersion)) {
            outRedirects.emplace_back(targetRelsW[k], sharedCacheAbs);
            if (summary) {
                ++summary->redirectsRegistered;
                ++summary->warmCacheHits;
            }
        } else if (IsCacheFresh(ownCacheAbs[k], srcSigs[k], combinedHash, mergerVersion)) {
            outRedirects.emplace_back(targetRelsW[k], ownCacheAbs[k]);
            if (summary) {
                ++summary->redirectsRegistered;
                ++summary->warmCacheHits;
            }
        } else {
            coldIndices.push_back(k);
        }
    }

    if (coldIndices.empty()) {
        return true;
    }

    if (lazy && !forceEager) {
        for (size_t k : coldIndices) {
            if (summary) ++summary->lazyRegistered;
            if (outLazy) {
                LazyTexTarget lt;
                lt.kind = LazyTexKind::RawCatDdsAndTmd;
                lt.targetRelUtf8 = targetRelsUtf8[k];
                lt.targetRel = targetRelsW[k];
                lt.gameDir = gameDir;
                lt.texDir = texDir;
                lt.cacheAbs = (k == primaryIdx) ? sharedCacheAbs : ownCacheAbs[k];
                lt.sharedCacheAbs = sharedCacheAbs;
                lt.primaryTargetRel = (k == primaryIdx) ? std::wstring{} : targetRelsW[primaryIdx];
                lt.targetIndex = k;
                lt.primaryIndex = primaryIdx;
                lt.targetCount = nTargets;
                lt.isPrimary = (k == primaryIdx);
                lt.combinedHash = combinedHash;
                lt.mergerVersion = mergerVersion;
                lt.ddsEntries = entries;
                lt.tmdEntries = tmdEntries;
                outLazy->push_back(std::move(lt));
            }
        }
        return true;
    }

    // Load & inflate all .dds.z and .tmd.z payloads once for cold builds
    std::vector<LoadedHashDdsEntry> loadedDds;
    LoadHashDdsEntries(texDir, entries, loadedDds);
    std::vector<LoadedTmdEntry> loadedTmd;
    LoadTmdPatchEntries(texDir, tmdEntries, loadedTmd);
    if (loadedDds.empty() && loadedTmd.empty()) {
        if (summary) summary->skippedMissingOrMismatch += static_cast<uint32_t>(coldIndices.size());
        return true;
    }

    // Pass 2: Build primaryIdx into sharedCacheAbs if cold
    if (primaryIdx < nTargets &&
        std::find(coldIndices.begin(), coldIndices.end(), primaryIdx) != coldIndices.end()) {
        uint32_t ddsPatched = 0, tmdPatched = 0;
        if (PatchRawCatBufferByHash(
                srcAbs[primaryIdx], sharedCacheAbs, targetRelsUtf8[primaryIdx].c_str(),
                loadedDds, loadedTmd, ddsPatched, tmdPatched)) {
            WriteCacheMetaAt(sharedMetaPath(primaryIdx), srcSigs[primaryIdx], combinedHash, mergerVersion);
            sharedCacheValid = true;
            outRedirects.emplace_back(targetRelsW[primaryIdx], sharedCacheAbs);
            if (summary) {
                ++summary->redirectsRegistered;
                ++summary->coldBuilds;
                summary->texturesPatched += ddsPatched;
                summary->meshesPatched += tmdPatched;
            }
            LogInfo("TexPatch: Patched %s -> shared cache (%u DDS, %u TMD)",
                    targetRelsUtf8[primaryIdx].c_str(), ddsPatched, tmdPatched);
        } else {
            if (summary) ++summary->skippedMissingOrMismatch;
            LogInfo("TexPatch: 0 hash-matched items in %s (skipped gracefully)",
                    targetRelsUtf8[primaryIdx].c_str());
        }
    }

    // Pass 3: Handle remaining cold targets (deduplicate against primaryIdx via 1 MiB streaming compare!)
    for (size_t k : coldIndices) {
        if (k == primaryIdx) continue;
        if (sharedCacheValid && AreFilesByteIdenticalStreaming(srcAbs[primaryIdx], srcAbs[k])) {
            WriteCacheMetaAt(sharedMetaPath(k), srcSigs[k], combinedHash, mergerVersion);
            outRedirects.emplace_back(targetRelsW[k], sharedCacheAbs);
            if (summary) {
                ++summary->redirectsRegistered;
            }
            LogInfo("TexPatch: Deduplicated %s -> shared cache %s",
                    targetRelsUtf8[k].c_str(), cacheSharedUtf8.c_str());
        } else {
            uint32_t ddsPatched = 0, tmdPatched = 0;
            if (PatchRawCatBufferByHash(
                    srcAbs[k], ownCacheAbs[k], targetRelsUtf8[k].c_str(),
                    loadedDds, loadedTmd, ddsPatched, tmdPatched)) {
                WriteCacheMeta(ownCacheAbs[k], srcSigs[k], combinedHash, mergerVersion);
                DeleteFileW(sharedMetaPath(k).c_str());
                outRedirects.emplace_back(targetRelsW[k], ownCacheAbs[k]);
                if (summary) {
                    ++summary->redirectsRegistered;
                    ++summary->coldBuilds;
                    summary->texturesPatched += ddsPatched;
                    summary->meshesPatched += tmdPatched;
                }
                LogInfo("TexPatch: Patched %s -> own cache (%u DDS, %u TMD)",
                        targetRelsUtf8[k].c_str(), ddsPatched, tmdPatched);
            } else {
                if (summary) ++summary->skippedMissingOrMismatch;
                LogInfo("TexPatch: 0 hash-matched items in %s (skipped gracefully)",
                        targetRelsUtf8[k].c_str());
            }
        }
    }

    return true;
}

} // namespace

bool ProcessTextureCatManifest(
    const std::wstring& gameDir,
    const std::wstring& texDir,
    const std::wstring& cacheRoot,
    uint32_t mergerVersion,
    std::vector<std::pair<std::wstring, std::wstring>>& outRedirects,
    TexPatchSummary* summary,
    std::string* errOut,
    std::vector<LazyTexTarget>* outLazy,
    bool forceEager) {
    HookGuard guard;
    try {
        if (summary) *summary = TexPatchSummary{};
        if (outLazy) outLazy->clear();

        std::wstring manifestPath = texDir + L"\\manifest.json";
        std::string raw;
        if (!ReadFileText(manifestPath, raw)) {
            if (errOut) *errOut = "manifest.json not found";
            return false;
        }

        uint64_t manifestHash = Fnv1a64(raw.data(), raw.size());
        nlohmann::json j;
        try {
            j = nlohmann::json::parse(raw);
        } catch (const std::exception& e) {
            if (errOut) *errOut = std::string("manifest.json parse error: ") + e.what();
            LogInfo("TexPatch: manifest.json parse error: %s", e.what());
            return false;
        }

        if (!j.is_object() || j.value("version", 0) != 1) {
            if (errOut) *errOut = "Unsupported texture manifest version";
            return false;
        }

        if (j.contains("pzzecat_named") && j["pzzecat_named"].is_array()) {
            for (const auto& item : j["pzzecat_named"]) {
                ProcessPzzeCatNamedItem(
                    item, gameDir, texDir, cacheRoot,
                    manifestHash, mergerVersion, outRedirects, summary, outLazy, forceEager);
            }
        }

        if (j.contains("pzzecat_dds_hash") && j["pzzecat_dds_hash"].is_array()) {
            for (const auto& item : j["pzzecat_dds_hash"]) {
                ProcessPzzeCatDdsHashItem(
                    item, gameDir, texDir, cacheRoot,
                    manifestHash, mergerVersion, outRedirects, summary, outLazy, forceEager);
            }
        }

        if (j.contains("raw_cat_dds_hash") && j["raw_cat_dds_hash"].is_array()) {
            for (const auto& group : j["raw_cat_dds_hash"]) {
                ProcessRawCatDdsHashGroup(
                    group, gameDir, texDir, cacheRoot,
                    manifestHash, mergerVersion, outRedirects, summary, outLazy, forceEager);
            }
        }

        return true;
    } catch (const std::exception& e) {
        if (errOut) *errOut = std::string("ProcessTextureCatManifest exception: ") + e.what();
        LogInfo("TexPatch: Exception in ProcessTextureCatManifest: %s", e.what());
        return false;
    } catch (...) {
        if (errOut) *errOut = "ProcessTextureCatManifest unknown exception";
        LogInfo("TexPatch: Unknown exception in ProcessTextureCatManifest");
        return false;
    }
}

bool MaterializeLazyTextureTarget(
    const LazyTexTarget& target,
    std::wstring& outCacheAbs,
    TexPatchSummary* summary,
    std::string* errOut) {
    HookGuard guard;
    outCacheAbs.clear();
    if (summary) *summary = TexPatchSummary{};

    try {
        std::wstring srcAbs = target.gameDir + L"\\" + target.targetRel;
        FileSig srcSig = GetFileSig(srcAbs);
        if (!srcSig.exists) {
            if (summary) ++summary->skippedMissingOrMismatch;
            if (errOut) *errOut = "Source .cat missing";
            return false;
        }

        const std::string label = target.targetRelUtf8.empty()
            ? WideToUtf8(target.targetRel)
            : target.targetRelUtf8;

        if (target.kind == LazyTexKind::PzzeNamed) {
            if (IsCacheFresh(target.cacheAbs, srcSig, target.combinedHash, target.mergerVersion)) {
                outCacheAbs = target.cacheAbs;
                if (summary) {
                    ++summary->redirectsRegistered;
                    ++summary->warmCacheHits;
                }
                return true;
            }
            uint32_t patched = 0;
            bool hardErr = false;
            if (!BuildPzzeCatNamedTarget(
                    srcAbs, srcSig, label, target.texDir, target.cacheAbs,
                    target.namedEntries, target.combinedHash, target.mergerVersion,
                    patched, hardErr)) {
                if (summary) ++summary->skippedMissingOrMismatch;
                if (errOut) *errOut = hardErr ? "PZZEcat named build failed" : "0 named textures matched";
                return false;
            }
            outCacheAbs = target.cacheAbs;
            if (summary) {
                ++summary->redirectsRegistered;
                ++summary->coldBuilds;
                summary->texturesPatched += patched;
            }
            return true;
        }

        if (target.kind == LazyTexKind::PzzeDdsHash) {
            if (IsCacheFresh(target.cacheAbs, srcSig, target.combinedHash, target.mergerVersion)) {
                outCacheAbs = target.cacheAbs;
                if (summary) {
                    ++summary->redirectsRegistered;
                    ++summary->warmCacheHits;
                }
                return true;
            }
            uint32_t patched = 0;
            bool hardErr = false;
            if (!BuildPzzeCatDdsHashTarget(
                    srcAbs, srcSig, label, target.texDir, target.cacheAbs,
                    target.ddsEntries, target.combinedHash, target.mergerVersion,
                    patched, hardErr)) {
                if (summary) ++summary->skippedMissingOrMismatch;
                if (errOut) *errOut = hardErr ? "PZZEcat hash build failed" : "0 hash textures matched";
                return false;
            }
            outCacheAbs = target.cacheAbs;
            if (summary) {
                ++summary->redirectsRegistered;
                ++summary->coldBuilds;
                summary->texturesPatched += patched;
            }
            return true;
        }

        // LazyTexKind::RawCatDdsAndTmd
        const std::wstring primaryMeta = MakeSharedMetaPath(target.sharedCacheAbs, target.primaryIndex);
        if (target.isPrimary) {
            if (IsCacheFreshWithMeta(
                    target.sharedCacheAbs, primaryMeta, srcSig,
                    target.combinedHash, target.mergerVersion)) {
                outCacheAbs = target.sharedCacheAbs;
                if (summary) {
                    ++summary->redirectsRegistered;
                    ++summary->warmCacheHits;
                }
                return true;
            }

            std::vector<LoadedHashDdsEntry> loadedDds;
            LoadHashDdsEntries(target.texDir, target.ddsEntries, loadedDds);
            std::vector<LoadedTmdEntry> loadedTmd;
            LoadTmdPatchEntries(target.texDir, target.tmdEntries, loadedTmd);
            if (loadedDds.empty() && loadedTmd.empty()) {
                if (summary) ++summary->skippedMissingOrMismatch;
                if (errOut) *errOut = "No valid .dds.z/.tmd.z payloads loaded";
                return false;
            }

            // Invalidate non-primary shared sidecars before rebuilding primary shared cache (Phase 8 rule)
            for (size_t k = 0; k < target.targetCount; ++k) {
                if (k != target.primaryIndex) {
                    DeleteFileW(MakeSharedMetaPath(target.sharedCacheAbs, k).c_str());
                }
            }

            uint32_t ddsPatched = 0, tmdPatched = 0;
            if (!PatchRawCatBufferByHash(
                    srcAbs, target.sharedCacheAbs, label.c_str(),
                    loadedDds, loadedTmd, ddsPatched, tmdPatched)) {
                if (summary) ++summary->skippedMissingOrMismatch;
                if (errOut) *errOut = "0 DDS/TMD items matched in raw .cat";
                return false;
            }

            WriteCacheMetaAt(primaryMeta, srcSig, target.combinedHash, target.mergerVersion);
            outCacheAbs = target.sharedCacheAbs;
            if (summary) {
                ++summary->redirectsRegistered;
                ++summary->coldBuilds;
                summary->texturesPatched += ddsPatched;
                summary->meshesPatched += tmdPatched;
            }
            LogInfo("TexPatch: Lazy-patched %s -> shared cache (%u DDS, %u TMD)",
                    label.c_str(), ddsPatched, tmdPatched);
            return true;
        }

        // Secondary consumer target (k != primaryIndex):
        // First check if primary shared cache is warm and byte-identical to srcAbs
        const std::wstring mySharedMeta = MakeSharedMetaPath(target.sharedCacheAbs, target.targetIndex);
        if (!target.primaryTargetRel.empty()) {
            std::wstring primarySrcAbs = target.gameDir + L"\\" + target.primaryTargetRel;
            FileSig primarySig = GetFileSig(primarySrcAbs);
            const bool primaryWarm = IsCacheFreshWithMeta(
                target.sharedCacheAbs, primaryMeta, primarySig,
                target.combinedHash, target.mergerVersion);
            if (primaryWarm) {
                if (IsCacheFreshWithMeta(
                        target.sharedCacheAbs, mySharedMeta, srcSig,
                        target.combinedHash, target.mergerVersion)) {
                    outCacheAbs = target.sharedCacheAbs;
                    if (summary) {
                        ++summary->redirectsRegistered;
                        ++summary->warmCacheHits;
                    }
                    return true;
                }
                if (AreFilesByteIdenticalStreaming(primarySrcAbs, srcAbs)) {
                    WriteCacheMetaAt(mySharedMeta, srcSig, target.combinedHash, target.mergerVersion);
                    outCacheAbs = target.sharedCacheAbs;
                    if (summary) {
                        ++summary->redirectsRegistered;
                    }
                    LogInfo("TexPatch: Lazy-deduplicated %s -> shared cache", label.c_str());
                    return true;
                }
            }
        }

        if (IsCacheFresh(target.cacheAbs, srcSig, target.combinedHash, target.mergerVersion)) {
            outCacheAbs = target.cacheAbs;
            if (summary) {
                ++summary->redirectsRegistered;
                ++summary->warmCacheHits;
            }
            return true;
        }

        std::vector<LoadedHashDdsEntry> loadedDds;
        LoadHashDdsEntries(target.texDir, target.ddsEntries, loadedDds);
        std::vector<LoadedTmdEntry> loadedTmd;
        LoadTmdPatchEntries(target.texDir, target.tmdEntries, loadedTmd);
        if (loadedDds.empty() && loadedTmd.empty()) {
            if (summary) ++summary->skippedMissingOrMismatch;
            if (errOut) *errOut = "No valid .dds.z/.tmd.z payloads loaded";
            return false;
        }

        uint32_t ddsPatched = 0, tmdPatched = 0;
        if (!PatchRawCatBufferByHash(
                srcAbs, target.cacheAbs, label.c_str(),
                loadedDds, loadedTmd, ddsPatched, tmdPatched)) {
            if (summary) ++summary->skippedMissingOrMismatch;
            if (errOut) *errOut = "0 DDS/TMD items matched in raw .cat";
            return false;
        }

        WriteCacheMeta(target.cacheAbs, srcSig, target.combinedHash, target.mergerVersion);
        DeleteFileW(mySharedMeta.c_str());
        outCacheAbs = target.cacheAbs;
        if (summary) {
            ++summary->redirectsRegistered;
            ++summary->coldBuilds;
            summary->texturesPatched += ddsPatched;
            summary->meshesPatched += tmdPatched;
        }
        LogInfo("TexPatch: Lazy-patched %s -> own cache (%u DDS, %u TMD)",
                label.c_str(), ddsPatched, tmdPatched);
        return true;
    } catch (const std::exception& e) {
        if (errOut) *errOut = std::string("MaterializeLazyTextureTarget exception: ") + e.what();
        LogInfo("TexPatch: Exception in MaterializeLazyTextureTarget: %s", e.what());
        return false;
    } catch (...) {
        if (errOut) *errOut = "MaterializeLazyTextureTarget unknown exception";
        LogInfo("TexPatch: Unknown exception in MaterializeLazyTextureTarget");
        return false;
    }
}

} // namespace bleach_ru
