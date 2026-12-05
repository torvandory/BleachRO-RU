#include "pzzecat_merger.h"
#include "common.h"

#include "third_party/miniz/miniz.h"

#include <cstring>

namespace bleach_ru {

namespace {

const uint32_t* GetCrcTable() {
    static const struct CrcTableInit {
        uint32_t t[256];
        CrcTableInit() {
            for (uint32_t i = 0; i < 256; ++i) {
                uint32_t c = i;
                for (int k = 0; k < 8; ++k) {
                    c = (c & 1) ? ((c >> 1) ^ 0xEDB88320U) : (c >> 1);
                }
                t[i] = c;
            }
        }
    } s_table;
    return s_table.t;
}

inline uint32_t ReadU32(const uint8_t* p) {
    uint32_t v;
    std::memcpy(&v, p, 4);
    return v;
}

inline void WriteU32(uint8_t* p, uint32_t v) {
    std::memcpy(p, &v, 4);
}

inline void AppendU32(std::vector<uint8_t>& dst, uint32_t v) {
    uint8_t b[4];
    std::memcpy(b, &v, 4);
    dst.insert(dst.end(), b, b + 4);
}

bool DecompressPzzeCat(
    const std::vector<uint8_t>& srcCat,
    std::vector<uint8_t>& uncomp,
    std::string* errOut) {
    if (srcCat.size() < 0x18 + 2) {
        if (errOut) *errOut = "PZZEcat too small";
        return false;
    }
    if (std::memcmp(srcCat.data(), "PZZEcat\0", 8) != 0) {
        if (errOut) *errOut = "Invalid PZZEcat magic";
        return false;
    }
    uint32_t uncompSize = ReadU32(srcCat.data() + 8);
    uint32_t dataOffset = ReadU32(srcCat.data() + 16);
    if (dataOffset < 0x18 || dataOffset >= srcCat.size()) {
        if (errOut) *errOut = "Invalid PZZEcat data offset";
        return false;
    }
    if (uncompSize == 0 || uncompSize > 256U * 1024U * 1024U) {
        if (errOut) *errOut = "Unreasonable PZZEcat uncompressed size";
        return false;
    }

    uncomp.resize(uncompSize);
    mz_ulong dstLen = static_cast<mz_ulong>(uncompSize);
    mz_ulong srcLen = static_cast<mz_ulong>(srcCat.size() - dataOffset);
    int rc = mz_uncompress2(
        uncomp.data(), &dstLen,
        srcCat.data() + dataOffset, &srcLen);
    if (rc != MZ_OK || dstLen != uncompSize) {
        if (errOut) *errOut = "PZZEcat zlib inflate failed (rc=" + std::to_string(rc) + ")";
        return false;
    }
    return true;
}

} // namespace

uint32_t PzzeKeyHash(const std::string& key) {
    const uint32_t* tbl = GetCrcTable();
    uint32_t crc = static_cast<uint32_t>(key.size());
    for (unsigned char b : key) {
        crc = (crc >> 8) ^ tbl[(crc ^ b) & 0xFFU];
    }
    return crc;
}

bool MergePzzeCatBytes(
    const std::vector<uint8_t>& srcCat,
    const std::unordered_map<std::string, std::string>& ruOverrides,
    std::vector<uint8_t>& outCat,
    CatMergeStats* stats,
    std::string* errOut) {
    (void)GetCrcTable();
    std::vector<uint8_t> uncomp;
    if (!DecompressPzzeCat(srcCat, uncomp, errOut)) {
        return false;
    }
    if (uncomp.size() < 12) {
        if (errOut) *errOut = "Inner PZZEcat header truncated";
        return false;
    }

    uint32_t n0 = ReadU32(uncomp.data() + 0);
    uint32_t count = ReadU32(uncomp.data() + 4);
    uint32_t pad0 = ReadU32(uncomp.data() + 8);
    if (n0 != 3 || count > 2000000U) {
        if (errOut) *errOut = "Unexpected inner PZZEcat header fields";
        return false;
    }
    uint64_t headerBytes = 12ULL + 16ULL * static_cast<uint64_t>(count);
    if (headerBytes > uncomp.size()) {
        if (errOut) *errOut = "Inner PZZEcat table exceeds buffer";
        return false;
    }

    const uint8_t* offsPtr = uncomp.data() + 12;
    const uint8_t* sizesPtr = offsPtr + 4ULL * count;
    const uint8_t* hashesPtr = sizesPtr + 4ULL * count;
    const uint8_t* onesPtr = hashesPtr + 4ULL * count;

    std::vector<uint32_t> newOffs(count);
    std::vector<uint32_t> newSizes(count);
    std::vector<uint32_t> newHashes(count);
    std::vector<uint32_t> newOnes(count);

    std::vector<uint8_t> body;
    body.reserve(uncomp.size() - static_cast<size_t>(headerBytes) + 65536);

    uint32_t replacedCount = 0;
    uint32_t addedCount = 0;

    for (uint32_t i = 0; i < count; ++i) {
        uint32_t off = ReadU32(offsPtr + 4ULL * i);
        uint32_t sz = ReadU32(sizesPtr + 4ULL * i);
        uint32_t origHash = ReadU32(hashesPtr + 4ULL * i);
        uint32_t origOne = ReadU32(onesPtr + 4ULL * i);

        if (off < headerBytes || sz < 36 || static_cast<uint64_t>(off) + sz > uncomp.size()) {
            if (errOut) *errOut = "Record out of bounds at index " + std::to_string(i);
            return false;
        }

        const uint8_t* rec = uncomp.data() + off;
        const uint8_t* strStart = rec + 36;
        const uint8_t* recEnd = rec + sz;

        // Extract null-terminated key
        const uint8_t* keyEnd = static_cast<const uint8_t*>(
            std::memchr(strStart, 0, static_cast<size_t>(recEnd - strStart)));
        if (!keyEnd) {
            if (errOut) *errOut = "Unterminated key at index " + std::to_string(i);
            return false;
        }
        std::string key(reinterpret_cast<const char*>(strStart), static_cast<size_t>(keyEnd - strStart));

        uint32_t curOff = static_cast<uint32_t>(headerBytes + body.size());
        newOffs[i] = curOff;
        newOnes[i] = origOne;

        auto it = ruOverrides.find(key);
        if (it == ruOverrides.end()) {
            // Fast path: preserve untouched record verbatim!
            body.insert(body.end(), rec, recEnd);
            newSizes[i] = sz;
            newHashes[i] = origHash;
            continue;
        }

        // Rebuild record with updated or inserted ru_RU slot
        uint32_t head[9];
        for (int h = 0; h < 9; ++h) head[h] = ReadU32(rec + h * 4);
        uint32_t nlang = head[8];

        std::vector<std::pair<std::string, std::string>> pairs;
        pairs.reserve(nlang + 1);
        const uint8_t* p = keyEnd + 1;
        bool foundRu = false;
        for (uint32_t j = 0; j < nlang; ++j) {
            if (p >= recEnd) {
                if (errOut) *errOut = "Truncated lang entry for key " + key;
                return false;
            }
            const uint8_t* langEnd = static_cast<const uint8_t*>(
                std::memchr(p, 0, static_cast<size_t>(recEnd - p)));
            if (!langEnd || langEnd + 1 >= recEnd) {
                if (errOut) *errOut = "Unterminated lang for key " + key;
                return false;
            }
            std::string lang(reinterpret_cast<const char*>(p), static_cast<size_t>(langEnd - p));
            const uint8_t* valStart = langEnd + 1;
            const uint8_t* valEnd = static_cast<const uint8_t*>(
                std::memchr(valStart, 0, static_cast<size_t>(recEnd - valStart)));
            if (!valEnd) {
                if (errOut) *errOut = "Unterminated text for key " + key;
                return false;
            }
            std::string val(reinterpret_cast<const char*>(valStart), static_cast<size_t>(valEnd - valStart));
            p = valEnd + 1;

            if (lang == "ru_RU") {
                val = it->second;
                foundRu = true;
                ++replacedCount;
            }
            pairs.emplace_back(std::move(lang), std::move(val));
        }

        if (!foundRu) {
            pairs.emplace_back("ru_RU", it->second);
            head[8] = static_cast<uint32_t>(pairs.size());
            ++addedCount;
        }

        // Trailing bytes after all lang/text pairs (normally 0 bytes, preserve if any)
        size_t trailingLen = (p < recEnd) ? static_cast<size_t>(recEnd - p) : 0;

        // Calculate new record size
        size_t payloadBytes = key.size() + 1;
        for (const auto& kv : pairs) {
            payloadBytes += kv.first.size() + 1 + kv.second.size() + 1;
        }
        payloadBytes += trailingLen;
        uint32_t newRecSize = static_cast<uint32_t>(36 + payloadBytes);

        uint32_t keyHash = PzzeKeyHash(key);
        head[2] = keyHash;
        head[6] = newRecSize - 32;

        size_t startPos = body.size();
        body.resize(startPos + newRecSize);
        uint8_t* dst = body.data() + startPos;
        for (int h = 0; h < 9; ++h) WriteU32(dst + h * 4, head[h]);
        uint8_t* wp = dst + 36;
        std::memcpy(wp, key.data(), key.size());
        wp += key.size();
        *wp++ = 0;
        for (const auto& kv : pairs) {
            std::memcpy(wp, kv.first.data(), kv.first.size());
            wp += kv.first.size();
            *wp++ = 0;
            std::memcpy(wp, kv.second.data(), kv.second.size());
            wp += kv.second.size();
            *wp++ = 0;
        }
        if (trailingLen > 0) {
            std::memcpy(wp, p, trailingLen);
        }

        newSizes[i] = newRecSize;
        newHashes[i] = keyHash;
    }

    // Assemble uncompressed inner buffer
    size_t totalUncomp = static_cast<size_t>(headerBytes) + body.size();
    std::vector<uint8_t> newUncomp;
    newUncomp.reserve(totalUncomp);
    AppendU32(newUncomp, n0);
    AppendU32(newUncomp, count);
    AppendU32(newUncomp, pad0);
    for (uint32_t v : newOffs) AppendU32(newUncomp, v);
    for (uint32_t v : newSizes) AppendU32(newUncomp, v);
    for (uint32_t v : newHashes) AppendU32(newUncomp, v);
    for (uint32_t v : newOnes) AppendU32(newUncomp, v);
    newUncomp.insert(newUncomp.end(), body.begin(), body.end());

    // Compress using zlib level 1 (MZ_BEST_SPEED, matches vanilla game files & runs in ~60ms!)
    mz_ulong compBound = mz_compressBound(static_cast<mz_ulong>(newUncomp.size()));
    outCat.resize(0x18 + compBound);
    std::memcpy(outCat.data(), "PZZEcat\0", 8);
    WriteU32(outCat.data() + 8, static_cast<uint32_t>(newUncomp.size()));
    WriteU32(outCat.data() + 12, 0);
    WriteU32(outCat.data() + 16, 0x18);
    WriteU32(outCat.data() + 20, 0);

    mz_ulong compLen = compBound;
    int zrc = mz_compress2(
        outCat.data() + 0x18, &compLen,
        newUncomp.data(), static_cast<mz_ulong>(newUncomp.size()),
        MZ_BEST_SPEED);
    if (zrc != MZ_OK) {
        if (errOut) *errOut = "PZZEcat zlib deflate failed (rc=" + std::to_string(zrc) + ")";
        outCat.clear();
        return false;
    }
    outCat.resize(0x18 + static_cast<size_t>(compLen));

    if (stats) {
        stats->totalRecords = count;
        stats->replacedSlots = replacedCount;
        stats->addedRuSlots = addedCount;
        stats->uncompressedSize = static_cast<uint32_t>(newUncomp.size());
        stats->compressedSize = static_cast<uint32_t>(outCat.size());
    }
    return true;
}

bool MergePzzeCatFile(
    const std::wstring& srcPath,
    const std::wstring& dstPath,
    const std::unordered_map<std::string, std::string>& ruOverrides,
    CatMergeStats* stats,
    std::string* errOut) {
    std::vector<uint8_t> srcBytes;
    if (!ReadFileBytes(srcPath, srcBytes)) {
        if (errOut) *errOut = "Failed to read source .cat file";
        return false;
    }
    std::vector<uint8_t> outBytes;
    if (!MergePzzeCatBytes(srcBytes, ruOverrides, outBytes, stats, errOut)) {
        return false;
    }
    if (!WriteFileAtomic(dstPath, outBytes.data(), outBytes.size())) {
        if (errOut) *errOut = "Failed to write merged .cat file";
        return false;
    }
    return true;
}

bool ParsePzzeCatBytes(
    const std::vector<uint8_t>& catBytes,
    std::unordered_map<std::string, std::unordered_map<std::string, std::string>>& outEntries,
    std::string* errOut) {
    outEntries.clear();
    std::vector<uint8_t> uncomp;
    if (!DecompressPzzeCat(catBytes, uncomp, errOut)) return false;
    if (uncomp.size() < 12) return false;
    uint32_t count = ReadU32(uncomp.data() + 4);
    uint64_t headerBytes = 12ULL + 16ULL * count;
    if (headerBytes > uncomp.size()) return false;

    const uint8_t* offsPtr = uncomp.data() + 12;
    const uint8_t* sizesPtr = offsPtr + 4ULL * count;
    const uint8_t* hashesPtr = sizesPtr + 4ULL * count;

    for (uint32_t i = 0; i < count; ++i) {
        uint32_t off = ReadU32(offsPtr + 4ULL * i);
        uint32_t sz = ReadU32(sizesPtr + 4ULL * i);
        uint32_t h = ReadU32(hashesPtr + 4ULL * i);
        if (off < headerBytes || sz < 36 || static_cast<uint64_t>(off) + sz > uncomp.size()) {
            if (errOut) *errOut = "Record out of bounds during parse";
            return false;
        }
        const uint8_t* rec = uncomp.data() + off;
        uint32_t recSzField = ReadU32(rec + 24);
        uint32_t nlang = ReadU32(rec + 32);
        if (recSzField != sz - 32) {
            if (errOut) *errOut = "Record size field mismatch at " + std::to_string(i);
            return false;
        }
        const uint8_t* strStart = rec + 36;
        const uint8_t* recEnd = rec + sz;
        const uint8_t* keyEnd = static_cast<const uint8_t*>(
            std::memchr(strStart, 0, static_cast<size_t>(recEnd - strStart)));
        if (!keyEnd) return false;
        std::string key(reinterpret_cast<const char*>(strStart), static_cast<size_t>(keyEnd - strStart));
        if (PzzeKeyHash(key) != h || ReadU32(rec + 8) != h) {
            if (errOut) *errOut = "Hash mismatch for key " + key;
            return false;
        }
        auto& langMap = outEntries[key];
        const uint8_t* p = keyEnd + 1;
        for (uint32_t j = 0; j < nlang; ++j) {
            const uint8_t* le = static_cast<const uint8_t*>(std::memchr(p, 0, static_cast<size_t>(recEnd - p)));
            if (!le || le + 1 >= recEnd) return false;
            std::string lang(reinterpret_cast<const char*>(p), static_cast<size_t>(le - p));
            const uint8_t* vs = le + 1;
            const uint8_t* ve = static_cast<const uint8_t*>(std::memchr(vs, 0, static_cast<size_t>(recEnd - vs)));
            if (!ve) return false;
            std::string val(reinterpret_cast<const char*>(vs), static_cast<size_t>(ve - vs));
            p = ve + 1;
            langMap[std::move(lang)] = std::move(val);
        }
    }
    return true;
}

} // namespace bleach_ru
