#pragma once

#include <cstdint>
#include <string>
#include <unordered_map>

#include "third_party/nlohmann/json.hpp"

namespace bleach_ru {

struct TxtMergeStats {
    uint32_t totalLines = 0;
    uint32_t translatedLines = 0;
    uint32_t skippedLines = 0;
};

// Merge a single ReBalance .txt/.npc content string using a mode + parsed JSON object.
// Supported modes:
//   "line_exact", "kv_exact", "model_gallery",
//   "dcbossrush_txt", "dcbossrush_adv_events",
//   "adventure_script", "adventure_spots", "adventure_npc",
//   "route_npc", "route_txt", "dcreborn_subtitles"
bool MergeTxtContent(
    const std::string& srcContent,
    const std::string& mode,
    const nlohmann::json& dictObj,
    std::string& outContent,
    TxtMergeStats* stats = nullptr,
    std::string* errOut = nullptr);

// Convenience file wrapper: reads srcPath, loads dictJsonPath (or uses subKey inside "files"),
// merges, and writes dstPath atomically.
bool MergeTxtFile(
    const std::wstring& srcPath,
    const std::wstring& dstPath,
    const std::string& mode,
    const nlohmann::json& dictObj,
    TxtMergeStats* stats = nullptr,
    std::string* errOut = nullptr);

// Helper: extract string->string map safely from a JSON object field
void ExtractStringMap(
    const nlohmann::json& obj,
    const char* fieldName,
    std::unordered_map<std::string, std::string>& out);

} // namespace bleach_ru
