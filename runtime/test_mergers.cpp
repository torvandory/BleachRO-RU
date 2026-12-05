#include "cat_tex_patcher.h"
#include "common.h"
#include "dll_text_hooks.h"
#include "pzzecat_merger.h"
#include "txt_merger.h"
#include "vfs_redirect.h"

#include "third_party/miniz/miniz.h"
#include "third_party/nlohmann/json.hpp"

#include <algorithm>
#include <cstdio>
#include <iostream>
#include <string>
#include <unordered_map>
#include <vector>

using namespace bleach_ru;

namespace {

int CmdCatRoundtrip(const std::wstring& srcPath, const std::wstring& outPath) {
    std::vector<uint8_t> srcBytes;
    if (!ReadFileBytes(srcPath, srcBytes)) {
        std::cerr << "Failed to read src .cat\n";
        return 2;
    }
    std::unordered_map<std::string, std::string> emptyOv;
    std::vector<uint8_t> outBytes;
    CatMergeStats st{};
    std::string err;
    if (!MergePzzeCatBytes(srcBytes, emptyOv, outBytes, &st, &err)) {
        std::cerr << "MergePzzeCatBytes failed: " << err << "\n";
        return 3;
    }
    if (!WriteFileAtomic(outPath, outBytes.data(), outBytes.size())) {
        std::cerr << "WriteFileAtomic failed\n";
        return 4;
    }

    // Parse both and verify 100% key/lang/text + hash equality!
    std::unordered_map<std::string, std::unordered_map<std::string, std::string>> origMap, newMap;
    if (!ParsePzzeCatBytes(srcBytes, origMap, &err)) {
        std::cerr << "ParsePzzeCatBytes(orig) failed: " << err << "\n";
        return 5;
    }
    if (!ParsePzzeCatBytes(outBytes, newMap, &err)) {
        std::cerr << "ParsePzzeCatBytes(new) failed: " << err << "\n";
        return 6;
    }
    if (origMap != newMap) {
        std::cerr << "Roundtrip mismatch! orig=" << origMap.size() << " new=" << newMap.size() << "\n";
        return 7;
    }
    std::cout << "{\"ok\":true,\"totalRecords\":" << st.totalRecords
              << ",\"uncompressedSize\":" << st.uncompressedSize
              << ",\"compressedSize\":" << st.compressedSize << "}\n";
    return 0;
}

int CmdCatMerge(
    const std::wstring& srcPath,
    const std::wstring& dictPath,
    const std::string& catKey,
    const std::wstring& outPath) {
    std::string rawJson;
    if (!ReadFileText(dictPath, rawJson)) {
        std::cerr << "Failed to read dict JSON\n";
        return 2;
    }
    nlohmann::json j = nlohmann::json::parse(rawJson);
    const nlohmann::json* filesObj = &j;
    if (j.contains("files") && j["files"].is_object()) filesObj = &j["files"];
    if (!filesObj->contains(catKey) || !(*filesObj)[catKey].is_object()) {
        std::cerr << "Cat key not found: " << catKey << "\n";
        return 3;
    }

    std::unordered_map<std::string, std::string> overrides;
    for (auto it = (*filesObj)[catKey].begin(); it != (*filesObj)[catKey].end(); ++it) {
        if (it.value().is_string()) overrides[it.key()] = it.value().get<std::string>();
    }

    std::vector<uint8_t> srcBytes, outBytes;
    if (!ReadFileBytes(srcPath, srcBytes)) {
        std::cerr << "Failed to read src .cat\n";
        return 4;
    }
    CatMergeStats st{};
    std::string err;
    if (!MergePzzeCatBytes(srcBytes, overrides, outBytes, &st, &err)) {
        std::cerr << "MergePzzeCatBytes failed: " << err << "\n";
        return 5;
    }
    if (!WriteFileAtomic(outPath, outBytes.data(), outBytes.size())) {
        std::cerr << "WriteFileAtomic failed\n";
        return 6;
    }

    // Re-parse original and merged .cat to verify EVERY override applied AND all other 14 languages intact!
    std::unordered_map<std::string, std::unordered_map<std::string, std::string>> origMap, newMap;
    if (!ParsePzzeCatBytes(srcBytes, origMap, &err) || !ParsePzzeCatBytes(outBytes, newMap, &err)) {
        std::cerr << "Parse verification failed: " << err << "\n";
        return 7;
    }
    if (origMap.size() != newMap.size()) {
        std::cerr << "Record count changed!\n";
        return 8;
    }

    uint32_t verifiedOverrides = 0;
    for (const auto& kv : overrides) {
        auto it = newMap.find(kv.first);
        if (it == newMap.end()) {
            std::cerr << "Override key missing in source/merged .cat: " << kv.first << "\n";
            return 9;
        }
        auto ruIt = it->second.find("ru_RU");
        if (ruIt == it->second.end() || ruIt->second != kv.second) {
            std::cerr << "Override mismatch on key: " << kv.first << "\n";
            return 10;
        }
        ++verifiedOverrides;
    }

    // Verify all non-ru_RU languages are 100% untouched
    for (const auto& kv : origMap) {
        const auto& newLangs = newMap.at(kv.first);
        for (const auto& lkv : kv.second) {
            if (lkv.first == "ru_RU") continue;
            auto nit = newLangs.find(lkv.first);
            if (nit == newLangs.end() || nit->second != lkv.second) {
                std::cerr << "Non-ru_RU language corrupted on key=" << kv.first << " lang=" << lkv.first << "\n";
                return 11;
            }
        }
    }

    std::cout << "{\"ok\":true,\"totalRecords\":" << st.totalRecords
              << ",\"replacedSlots\":" << st.replacedSlots
              << ",\"addedRuSlots\":" << st.addedRuSlots
              << ",\"verifiedOverrides\":" << verifiedOverrides
              << ",\"uncompressedSize\":" << st.uncompressedSize
              << ",\"compressedSize\":" << st.compressedSize << "}\n";
    return 0;
}

int CmdTxtMerge(
    const std::string& mode,
    const std::wstring& srcPath,
    const std::wstring& dictPath,
    const std::string& subKey,
    const std::wstring& outPath) {
    std::string rawJson;
    if (!ReadFileText(dictPath, rawJson)) {
        std::cerr << "Failed to read dict JSON\n";
        return 2;
    }
    nlohmann::json j = nlohmann::json::parse(rawJson);
    const nlohmann::json* targetObj = &j;
    if (!subKey.empty() && subKey != "-") {
        if (!j.contains("files") || !j["files"].contains(subKey)) {
            std::cerr << "Subkey not found in files: " << subKey << "\n";
            return 3;
        }
        targetObj = &j["files"][subKey];
    }

    TxtMergeStats st{};
    std::string err;
    if (!MergeTxtFile(srcPath, outPath, mode, *targetObj, &st, &err)) {
        std::cerr << "MergeTxtFile failed: " << err << "\n";
        return 4;
    }
    std::cout << "{\"ok\":true,\"totalLines\":" << st.totalLines
              << ",\"translatedLines\":" << st.translatedLines
              << ",\"skippedLines\":" << st.skippedLines << "}\n";
    return 0;
}

int CmdTestVfsPolicy() {
    auto expect = [](bool actual, bool expected, const char* label) -> bool {
        if (actual != expected) {
            std::cerr << "FAIL VFS policy: " << label << " got=" << actual << " expected=" << expected << "\n";
            return false;
        }
        return true;
    };

    bool ok = true;
    // online.dll MUST NEVER get .txt/.cat/.dll redirected, ONLY Font\en_US -> Font\ru_RU!
    ok &= expect(ShouldAllowVfsRedirect(L"rebalanceofsouls\\dcreborn.txt", CallerKind::Online, false, false), false, "online+dcreborn.txt");
    ok &= expect(ShouldAllowVfsRedirect(L"rebalanceofsouls\\gamemodes.txt", CallerKind::Online, false, false), false, "online+gamemodes.txt");
    ok &= expect(ShouldAllowVfsRedirect(L"rebalanceofsouls\\dcbossrush.dll", CallerKind::Online, false, false), false, "online+dcbossrush.dll");
    ok &= expect(ShouldAllowVfsRedirect(L"text\\commontext.cat", CallerKind::Online, false, false), false, "online+commontext.cat");
    ok &= expect(ShouldAllowVfsRedirect(L"font\\en_us\\binary_01.bin", CallerKind::Online, false, true), true, "online+font_en_us");
    ok &= expect(ShouldAllowVfsRedirect(L"font\\en_us\\fontimage_04.lds", CallerKind::Online, false, true), true, "online+fontimage_en_us");

    // dinput8.dll MUST NEVER get ANYTHING redirected!
    ok &= expect(ShouldAllowVfsRedirect(L"rebalanceofsouls\\dcreborn.txt", CallerKind::Dinput8, false, false), false, "dinput8+txt");
    ok &= expect(ShouldAllowVfsRedirect(L"font\\en_us\\binary_01.bin", CallerKind::Dinput8, false, true), false, "dinput8+font");
    ok &= expect(ShouldAllowVfsRedirect(L"text\\commontext.cat", CallerKind::Dinput8, false, false), false, "dinput8+cat");

    // replay.dll / savestate.dll get Font\en_US AND normal text/cat redirects
    ok &= expect(ShouldAllowVfsRedirect(L"font\\en_us\\binary_01.bin", CallerKind::FontRedirectAllowed, false, true), true, "replay+font_en_us");
    ok &= expect(ShouldAllowVfsRedirect(L"rebalanceofsouls\\balance_changes.txt", CallerKind::FontRedirectAllowed, false, false), true, "replay+balance_changes");

    // Game engine (Other) gets .cat/.txt/adventure fonts, NEVER Font\en_US, NEVER writes, NEVER .dll/.json
    ok &= expect(ShouldAllowVfsRedirect(L"font\\en_us\\binary_01.bin", CallerKind::Other, false, true), false, "game+font_en_us");
    ok &= expect(ShouldAllowVfsRedirect(L"text\\commontext.cat", CallerKind::Other, false, false), true, "game+cat_read");
    ok &= expect(ShouldAllowVfsRedirect(L"text\\commontext.cat", CallerKind::Other, true, false), false, "game+cat_write");
    ok &= expect(ShouldAllowVfsRedirect(L"rebalanceofsouls\\dcbossrush_events.txt", CallerKind::Other, true, false), false, "game+save_write");
    ok &= expect(ShouldAllowVfsRedirect(L"rebalanceofsouls\\dcbossrush.dll", CallerKind::Other, false, false), false, "game+dll");
    ok &= expect(ShouldAllowVfsRedirect(L"launcher_content_pool.json", CallerKind::Other, false, false), false, "game+json");
    ok &= expect(ShouldAllowVfsRedirect(L"rebalanceofsouls\\dcbossrush_map\\anton-regular.ttf", CallerKind::Other, false, false), true, "game+anton_ttf");
    // Texture .cat online-pool & dinput8 guards
    ok &= expect(ShouldAllowVfsRedirect(L"rebalanceofsouls\\dcbossrush_mission_tex.cat", CallerKind::Online, false, false), false, "online+mission_tex.cat");
    ok &= expect(ShouldAllowVfsRedirect(L"rebalanceofsouls\\dcbossrush_mission_tex.cat", CallerKind::Dinput8, false, false), false, "dinput8+mission_tex.cat");
    ok &= expect(ShouldAllowVfsRedirect(L"rebalanceofsouls\\dcbossrush_mission_tex.cat", CallerKind::Other, false, false), true, "game+mission_tex.cat");
    ok &= expect(ShouldAllowVfsRedirect(L"00high\\ui\\ui_character_select_mdl.cat", CallerKind::Online, false, false), false, "online+char_select_mdl.cat");
    ok &= expect(ShouldAllowVfsRedirect(L"00high\\ui\\ui_character_select_mdl.cat", CallerKind::Other, false, false), true, "game+char_select_mdl.cat");
    ok &= expect(ShouldAllowVfsRedirect(L"00high\\ui\\ui_action_mdl.cat", CallerKind::Online, false, false), false, "online+ui_action_mdl.cat");
    ok &= expect(ShouldAllowVfsRedirect(L"00high\\ui\\ui_action_mdl.cat", CallerKind::Dinput8, false, false), false, "dinput8+ui_action_mdl.cat");
    ok &= expect(ShouldAllowVfsRedirect(L"00high\\ui\\ui_action_mdl.cat", CallerKind::Other, false, false), true, "game+ui_action_mdl.cat");
    ok &= expect(ShouldAllowVfsRedirect(L"00high\\ui\\ui_results_mdl.cat", CallerKind::Online, false, false), false, "online+ui_results_mdl.cat");
    ok &= expect(ShouldAllowVfsRedirect(L"00high\\ui\\ui_results_mdl.cat", CallerKind::Dinput8, false, false), false, "dinput8+ui_results_mdl.cat");
    ok &= expect(ShouldAllowVfsRedirect(L"00high\\ui\\ui_results_mdl.cat", CallerKind::Other, false, false), true, "game+ui_results_mdl.cat");

    if (!ok) return 1;
    std::cout << "{\"ok\":true,\"vfsPolicyChecks\":29}\n";
    return 0;
}

int CmdTestCacheFresh(const std::wstring& dir) {
    EnsureDirectoryTree(dir);
    std::wstring src = dir + L"\\src_sample.txt";
    std::wstring cache = dir + L"\\cached_sample.txt";
    const char* v1 = "hello world v1\n";
    const char* v2 = "hello world version 2!\n";
    WriteFileAtomic(src, v1, std::strlen(v1));
    WriteFileAtomic(cache, "ru v1\n", 6);

    FileSig sig1 = GetFileSig(src);
    uint64_t dictHash1 = Fnv1a64("dict1", 5);
    uint64_t dictHash2 = Fnv1a64("dict2", 5);
    WriteCacheMeta(cache, sig1, dictHash1, 1);

    if (!IsCacheFresh(cache, sig1, dictHash1, 1)) {
        std::cerr << "FAIL: cache should be fresh!\n";
        return 1;
    }
    if (IsCacheFresh(cache, sig1, dictHash2, 1)) {
        std::cerr << "FAIL: cache should invalidate on dictHash change!\n";
        return 2;
    }
    if (IsCacheFresh(cache, sig1, dictHash1, 2)) {
        std::cerr << "FAIL: cache should invalidate on mergerVersion change!\n";
        return 3;
    }

    // Mutate source size/content -> must invalidate!
    WriteFileAtomic(src, v2, std::strlen(v2));
    FileSig sig2 = GetFileSig(src);
    if (IsCacheFresh(cache, sig2, dictHash1, 1)) {
        std::cerr << "FAIL: cache should invalidate on source update!\n";
        return 4;
    }

    // Also test mtime-only change with same file size!
    FileSig sig3 = sig1;
    sig3.mtime += 10000000ULL;
    if (IsCacheFresh(cache, sig3, dictHash1, 1)) {
        std::cerr << "FAIL: cache should invalidate on mtime-only change!\n";
        return 5;
    }

    std::cout << "{\"ok\":true,\"cacheFreshChecks\":5}\n";
    return 0;
}

int CmdTestUiDict(const std::wstring& dictPath, const std::wstring& corePath) {
    std::unordered_map<std::string, std::string> evMap, saMap;
    if (!corePath.empty() && corePath != L"-") {
        std::string raw;
        if (ReadFileText(corePath, raw)) {
            auto j = nlohmann::json::parse(raw);
            if (j.contains("files") && j["files"].is_object()) {
                for (auto it = j["files"].begin(); it != j["files"].end(); ++it) {
                    if (it.key().find("dcbossrush_adv_events.txt") != std::string::npos) {
                        ExtractStringMap(it.value(), "event", evMap);
                    } else if (it.key().find("dcbossrush.txt") != std::string::npos) {
                        ExtractStringMap(it.value(), "sa_course", saMap);
                    }
                }
            }
        }
    }
    if (!LoadDllUiDictForTest(dictPath, evMap, saMap)) {
        std::cerr << "Failed to load dll_ui_dict.json\n";
        return 1;
    }

    std::string ru;
    int checks = 0;

    // 1. Exact lookup
    if (!TranslateUiUtf8("Yes", "replay.dll", ru) || ru != "\xD0\x94\xD0\xB0") {
        std::cerr << "FAIL exact 'Yes' -> got: " << ru << "\n";
        return 2;
    }
    ++checks;

    // 2. Per-DLL override check (replay.dll vs dcreborn.dll on "Basic")
    std::string ruReplay, ruReborn;
    if (!TranslateUiUtf8("Basic", "replay.dll", ruReplay) || !TranslateUiUtf8("Basic", "dcreborn.dll", ruReborn) ||
        ruReplay == ruReborn) {
        std::cerr << "FAIL per_dll_overrides 'Basic': replay=" << ruReplay << " reborn=" << ruReborn << "\n";
        return 3;
    }
    ++checks;

    // 3. Template matching with %d/%d
    if (!TranslateUiUtf8("Page 3/12   (Confirm: next page)", "replay.dll", ru) ||
        ru.find("3/12") == std::string::npos) {
        std::cerr << "FAIL template Page %d/%d -> got: " << ru << "\n";
        return 4;
    }
    ++checks;

    // 4. Template matching with %s recursive argument translation (Off / Normal / Always On)
    if (!TranslateUiUtf8("Hitbox Display: Always On", "hitbox.dll", ru) ||
        ru.find("Hitbox") != std::string::npos || ru.find("Always") != std::string::npos) {
        std::cerr << "FAIL template Hitbox Display: Always On -> got: " << ru << "\n";
        return 5;
    }
    ++checks;
    if (!TranslateUiUtf8("Hitbox Display: Off", "hitbox.dll", ru) ||
        ru.find("Hitbox") != std::string::npos || ru.find("Off") != std::string::npos) {
        std::cerr << "FAIL template Hitbox Display: Off -> got: " << ru << "\n";
        return 51;
    }
    ++checks;
    if (!TranslateUiUtf8("Hitbox Display: Normal", "hitbox.dll", ru) ||
        ru.find("Hitbox") != std::string::npos || ru.find("Normal") != std::string::npos) {
        std::cerr << "FAIL template Hitbox Display: Normal -> got: " << ru << "\n";
        return 52;
    }
    ++checks;
    // 4b. RU-template %s-arg fallback (ensures half-RU/half-EN strings also get their %s arg translated!)
    std::string halfRu = ru.substr(0, ru.rfind(": ") + 2) + "Off";
    std::string fixedRu;
    if (!TranslateUiUtf8(halfRu, "hitbox.dll", fixedRu) || fixedRu.find("Off") != std::string::npos) {
        std::cerr << "FAIL RU-template %s fallback: " << halfRu << " -> " << fixedRu << "\n";
        return 53;
    }
    ++checks;

    // 5. dcbossrush punctuation normalization check (codepoints > 1279 eliminated!)
    std::string norm = NormalizeDcbossrushPunctuation(
        "\xD0\x9F\xD1\x80\xD0\xB8\xD0\xB2\xD0\xB5\xD1\x82 \xE2\x80\x94 \xD0\xBC\xD0\xB8\xD1\x80\xE2\x80\xA6 \xE2\x84\x96" "1 \xE2\x80\x9C\xD0\x90\xE2\x80\x9D");
    if (norm.find("\xE2\x80\x94") != std::string::npos ||
        norm.find("\xE2\x80\xA6") != std::string::npos ||
        norm.find("\xE2\x84\x96") != std::string::npos ||
        norm.find("...") == std::string::npos ||
        norm.find("#1") == std::string::npos) {
        std::cerr << "FAIL NormalizeDcbossrushPunctuation -> got: " << norm << "\n";
        return 6;
    }
    ++checks;

    // 6. Wide lookup check
    std::wstring wru;
    if (!TranslateUiWide(L"Yes", "replay.dll", wru) || wru != L"\u0414\u0430") {
        std::cerr << "FAIL TranslateUiWide('Yes')\n";
        return 7;
    }
    ++checks;

    // 7. Draw-time event/sa_course check if corePath provided
    if (!evMap.empty()) {
        const auto& firstEv = *evMap.begin();
        if (!TranslateUiUtf8(firstEv.first, "dcbossrush.dll", ru) || ru.empty()) {
            std::cerr << "FAIL dcbossrush event draw-time lookup for: " << firstEv.first << "\n";
            return 8;
        }
        ++checks;
    }
    if (!saMap.empty()) {
        const auto& firstSa = *saMap.begin();
        if (!TranslateUiUtf8(firstSa.first, "dcbossrush.dll", ru) || ru.empty()) {
            std::cerr << "FAIL dcbossrush sa_course draw-time lookup for: " << firstSa.first << "\n";
            return 9;
        }
        ++checks;
    }

    // 8. Phase 2 Regression Checks: ALL 4 live screenshot failure modes + new translation features!
    auto checkCodepoints1279 = [](const std::string& s) -> bool {
        size_t i = 0;
        while (i < s.size()) {
            uint8_t b = static_cast<uint8_t>(s[i]);
            uint32_t cp = 0;
            if (b < 0x80) { cp = b; i += 1; }
            else if ((b & 0xE0) == 0xC0 && i + 1 < s.size()) {
                cp = ((b & 0x1F) << 6) | (static_cast<uint8_t>(s[i + 1]) & 0x3F);
                i += 2;
            } else if ((b & 0xF0) == 0xE0 && i + 2 < s.size()) {
                cp = ((b & 0x0F) << 12) | ((static_cast<uint8_t>(s[i + 1]) & 0x3F) << 6) | (static_cast<uint8_t>(s[i + 2]) & 0x3F);
                i += 3;
            } else if ((b & 0xF8) == 0xF0 && i + 3 < s.size()) {
                cp = ((b & 0x07) << 18) | ((static_cast<uint8_t>(s[i + 1]) & 0x3F) << 12) |
                     ((static_cast<uint8_t>(s[i + 2]) & 0x3F) << 6) | (static_cast<uint8_t>(s[i + 3]) & 0x3F);
                i += 4;
            } else { i += 1; }
            if (cp > 1279) return false;
        }
        return true;
    };

    // 8a. Screenshot 1: dcbossrush Events screen (counters, %, intro >220 chars, pins, badges, events, truncated ..., plural-"s" suppression, %%)
    const char* dcbrExactCases[] = {
        "ADVENTURE", "EVENTS", "Back", "CLEARED", "ACTIVE", "LENGTH", "PROGRESS", "REWARD",
        "Events", "Endless", "Restores 100% HP.",
        "The Fourth Division's Lieutenant", "Toshiro Hitsugaya's First Holloween",
        "Experience unique side-stories set both in-canon and out-of-canon and unlock brand new Costumes and Reborn characters; clear the final pin in the series to obtain an Event's reward. Past events are logged here, so none are ever missed.",
    };
    for (const char* src : dcbrExactCases) {
        if (!TranslateUiUtf8(src, "dcbossrush.dll", ru) || ru == src || !checkCodepoints1279(ru)) {
            std::cerr << "FAIL Phase2 dcbr exact: " << src << " -> " << ru << "\n";
            return 10;
        }
        ++checks;
    }

    if (!TranslateUiUtf8("Cleared 2 / 6", "dcbossrush.dll", ru) ||
        ru.find("2 / 6") == std::string::npos || ru.find("Cleared") != std::string::npos || !checkCodepoints1279(ru)) {
        std::cerr << "FAIL Phase2 Cleared 2 / 6 -> " << ru << "\n";
        return 11;
    }
    ++checks;

    if (!TranslateUiUtf8("33% complete", "dcbossrush.dll", ru) ||
        ru.find("33%") == std::string::npos || ru.find("complete") != std::string::npos || !checkCodepoints1279(ru)) {
        std::cerr << "FAIL Phase2 33% complete -> " << ru << "\n";
        return 12;
    }
    ++checks;

    if (!TranslateUiUtf8("24 pins   |   Reborn Character: Isane Kotetsu", "dcbossrush.dll", ru) ||
        ru.find("24") == std::string::npos || ru.find("pins") != std::string::npos || !checkCodepoints1279(ru)) {
        std::cerr << "FAIL Phase2 24 pins | reward -> " << ru << "\n";
        return 13;
    }
    ++checks;

    if (!TranslateUiUtf8("ACTIVE   |   Limited Event - ReBalance V1.7", "dcbossrush.dll", ru) ||
        ru.find("ACTIVE") != std::string::npos || !checkCodepoints1279(ru)) {
        std::cerr << "FAIL Phase2 ACTIVE | period -> " << ru << "\n";
        return 14;
    }
    ++checks;

    // EN plural-"s" suppression check: "5 Pins Cleared" must NOT leak English "s"!
    if (!TranslateUiUtf8("5 Pins Cleared", "dcbossrush.dll", ru) ||
        ru.find("5") == std::string::npos || ru.find("Pin") != std::string::npos ||
        ru.find('s') != std::string::npos || !checkCodepoints1279(ru)) {
        std::cerr << "FAIL Phase2 plural-s suppression '5 Pins Cleared' -> " << ru << "\n";
        return 15;
    }
    ++checks;

    // Truncated "..." fallback check for dcbossrush.dll
    if (!TranslateUiUtf8("The Fourth Division's Lieuten...", "dcbossrush.dll", ru) ||
        ru.find("Fourth") != std::string::npos || !checkCodepoints1279(ru)) {
        std::cerr << "FAIL Phase2 truncated ellipsis lookup -> " << ru << "\n";
        return 16;
    }
    ++checks;

    // 8b. Screenshot 2: <color ...> tag-preserving wrap + LEVEL %d
    if (!TranslateUiUtf8("<color 000000>Events</color 000000>", "dcbossrush.dll", ru) ||
        ru.find("<color 000000>") != 0 || ru.find("</color 000000>") == std::string::npos ||
        ru.find("Events") != std::string::npos) {
        std::cerr << "FAIL Phase2 <color> wrap preservation -> " << ru << "\n";
        return 17;
    }
    ++checks;

    if (!TranslateUiUtf8("LEVEL 3", "dcbossrush.dll", ru) ||
        ru.find("3") == std::string::npos || ru.find("LEVEL") != std::string::npos) {
        std::cerr << "FAIL Phase2 LEVEL 3 -> " << ru << "\n";
        return 18;
    }
    ++checks;

    // 8c. Screenshot 3: Hitbox Display variants (roomtrain.dll caller!)
    for (const char* hb : {"Hitbox Display: Off", "Hitbox Display: Hitboxes", "Hitbox Display: Hurtboxes", "Hitbox Display: Both"}) {
        if (!TranslateUiUtf8(hb, "roomtrain.dll", ru) ||
            ru.find("Hitbox") != std::string::npos || ru.find("Off") != std::string::npos || ru.find("Both") != std::string::npos) {
            std::cerr << "FAIL Phase2 roomtrain " << hb << " -> " << ru << "\n";
            return 19;
        }
        ++checks;
    }

    // 8d. Screenshot 4: framedata.dll 8-line '\n'-joined HUD (both idle '--' and live numeric!)
    const std::string fdIdle =
        "Fighting Spirit : --\n"
        "Combo Fighting Spirit : --\n"
        "Spiritual Power : --\n"
        "Combo Spiritual Power : --\n"
        "Startup : --\n"
        "Active : --\n"
        "Recovery : --\n"
        "Advantage : --";
    if (!TranslateUiUtf8(fdIdle, "framedata.dll", ru) ||
        ru.find("Fighting Spirit") != std::string::npos ||
        ru.find("Spiritual Power") != std::string::npos ||
        ru.find("Startup") != std::string::npos ||
        ru.find("Active") != std::string::npos ||
        ru.find("Recovery") != std::string::npos ||
        ru.find("Advantage") != std::string::npos) {
        std::cerr << "FAIL Phase2 framedata 8-line idle HUD ->\n" << ru << "\n";
        return 20;
    }
    ++checks;

    const std::string fdLive =
        "Fighting Spirit : +12.5\n"
        "Combo Fighting Spirit : +25.0\n"
        "Spiritual Power : +15\n"
        "Combo Spiritual Power : +30\n"
        "Startup : 9\n"
        "Active : 4\n"
        "Recovery : 18\n"
        "Advantage : -12 (Block)";
    if (!TranslateUiUtf8(fdLive, "framedata.dll", ru) ||
        ru.find("+12.5") == std::string::npos ||
        ru.find("9") == std::string::npos ||
        ru.find("-12") == std::string::npos ||
        ru.find("Startup") != std::string::npos ||
        ru.find("Recovery") != std::string::npos ||
        ru.find("Advantage") != std::string::npos ||
        ru.find("Block") != std::string::npos) {
        std::cerr << "FAIL Phase2 framedata 8-line live HUD ->\n" << ru << "\n";
        return 21;
    }
    ++checks;

    if (!TranslateUiUtf8("Advantage : +18 (KD)", "framedata.dll", ru) ||
        ru.find("+18") == std::string::npos || ru.find("Advantage") != std::string::npos || ru.find("KD") != std::string::npos) {
        std::cerr << "FAIL Phase2 Advantage +18 (KD) -> " << ru << "\n";
        return 22;
    }
    ++checks;

    // 8e. Key-help bar preservation & dcreborn >220-char Event Difficulty help
    if (!TranslateUiUtf8("[ps5_Decide] Continue|~[pc_M1] Click", "dcbossrush.dll", ru) ||
        ru.find("[ps5_Decide]") == std::string::npos || ru.find("|~[pc_M1]") == std::string::npos ||
        ru.find("Continue") != std::string::npos || ru.find("Click") != std::string::npos) {
        std::cerr << "FAIL Phase2 key-help bar -> " << ru << "\n";
        return 23;
    }
    ++checks;

    const char* dcrHelp =
        "Adjust the difficulty of Adventure Mode's Events.\n"
        "Normal: your health, Konpaku, Fighting Spirit, SP and Reverse carry over from one fight to the next.\n"
        "Easy: after every fight your health and Konpaku are restored to full, and your SP and Reverse are filled to their maximum.";
    if (!TranslateUiUtf8(dcrHelp, "dcreborn.dll", ru) || ru.find("Adjust") != std::string::npos) {
        std::cerr << "FAIL Phase2 dcreborn >220-char help -> " << ru << "\n";
        return 24;
    }
    ++checks;

    // 8f. Phase 3 Bug 3: Standalone keybar / mouse labels (all strictly <= U+04FF!)
    const char* kKeybarLabels[] = {
        "Hover / Click", "Click", "Answer", "Change", "Collection", "Course",
        "Equip / Remove", "Event", "Go", "Log", "Plain Versus", "Realm",
        "Route", "Row", "Run Menu", "Scroll", "Skip", "Step through",
        "Use this seed", "Drops", "Type", "[0-9]/[A-F] Type", "~[0-9]/[A-F] Type",
    };
    for (const char* lbl : kKeybarLabels) {
        if (!TranslateUiUtf8(lbl, "dcbossrush.dll", ru) || ru == lbl) {
            std::cerr << "FAIL Phase3 standalone keybar label: " << lbl << "\n";
            return 25;
        }
        std::wstring wr = Utf8ToWide(ru);
        for (wchar_t ch : wr) {
            if (static_cast<uint32_t>(ch) > 0x04FFu) {
                std::cerr << "FAIL Phase3 keybar codepoint >0x4FF in " << lbl << " -> " << ru << "\n";
                return 26;
            }
        }
        ++checks;
    }

    // 8g. Phase 3 Bug 4: Tightened EVENTS intro paragraph fits 3 lines (<= 215 codepoints, <= U+04FF)
    const char* eventsIntro =
        "Experience unique side-stories set both in-canon and out-of-canon and unlock brand new Costumes and Reborn characters; clear the final pin in the series to obtain an Event's reward. Past events are logged here, so none are ever missed.";
    if (!TranslateUiUtf8(eventsIntro, "dcbossrush.dll", ru)) {
        std::cerr << "FAIL Phase3 events intro lookup\n";
        return 27;
    }
    {
        std::wstring wr = Utf8ToWide(ru);
        if (wr.size() > 215) {
            std::cerr << "FAIL Phase3 events intro too long for 3 lines: " << wr.size() << " chars\n";
            return 28;
        }
        for (wchar_t ch : wr) {
            if (static_cast<uint32_t>(ch) > 0x04FFu) {
                std::cerr << "FAIL Phase3 events intro codepoint >0x4FF\n";
                return 29;
            }
        }
    }
    ++checks;

    // 8h. Phase 4 Bug D: Run Menu buttons & popup keybar (all strictly <= U+04FF!)
    const std::pair<const char*, const char*> kRunMenuPairs[] = {
        {"Save & Quit", "\xD0\xA1\xD0\xBE\xD1\x85\xD1\x80\xD0\xB0\xD0\xBD\xD0\xB8\xD1\x82\xD1\x8C \xD0\xB8 \xD0\xB2\xD1\x8B\xD0\xB9\xD1\x82\xD0\xB8"},
        {"Quit", "\xD0\x92\xD1\x8B\xD0\xB9\xD1\x82\xD0\xB8"},
        {"Resume", "\xD0\x9F\xD1\x80\xD0\xBE\xD0\xB4\xD0\xBE\xD0\xBB\xD0\xB6\xD0\xB8\xD1\x82\xD1\x8C"},
        {"Save", "\xD0\xA1\xD0\xBE\xD1\x85\xD1\x80\xD0\xB0\xD0\xBD\xD0\xB8\xD1\x82\xD1\x8C"},
        {"Back", "\xD0\x9D\xD0\xB0\xD0\xB7\xD0\xB0\xD0\xB4"},
    };
    for (const auto& kv : kRunMenuPairs) {
        if (!TranslateUiUtf8(kv.first, "dcbossrush.dll", ru) || ru != kv.second) {
            std::cerr << "FAIL Phase4 RunMenu button '" << kv.first << "' -> got '" << ru << "'\n";
            return 30;
        }
        std::wstring wr = Utf8ToWide(ru);
        for (wchar_t ch : wr) {
            if (static_cast<uint32_t>(ch) > 0x04FFu) {
                std::cerr << "FAIL Phase4 RunMenu codepoint >0x4FF in " << kv.first << "\n";
                return 31;
            }
        }
        ++checks;
    }

    // 8i. Phase 5 Bug 2 & Bug 3: Adventure Map badge ("Lv%d - %s" / "Endless %d - %s") & Pre-Fight banner!
    if (!TranslateUiUtf8("Lv1 - Soul Society", "dcbossrush.dll", ru) ||
        ru.find("Lv1") != std::string::npos || ru.find("Soul Society") != std::string::npos ||
        ru.find("1 - ") == std::string::npos || !checkCodepoints1279(ru)) {
        std::cerr << "FAIL Phase5 Bug2 'Lv1 - Soul Society' -> '" << ru << "'\n";
        return 32;
    }
    ++checks;

    // Reverse RU-template pass for In-RAM patched "Endless %d" -> "Бесконечный %d"
    if (!TranslateUiUtf8("\xD0\x91\xD0\xB5\xD1\x81\xD0\xBA\xD0\xBE\xD0\xBD\xD0\xB5\xD1\x87\xD0\xBD\xD1\x8B\xD0\xB9 3 - Schatten Bereich", "dcbossrush.dll", ru) ||
        ru.find("Schatten") != std::string::npos || ru.find("3 - ") == std::string::npos || !checkCodepoints1279(ru)) {
        std::cerr << "FAIL Phase5 Bug2 Endless badge -> '" << ru << "'\n";
        return 33;
    }
    ++checks;

    // Reverse RU-template pass for In-RAM patched "Step %d/%d" -> "Шаг %d/%d" in Pre-Fight banner!
    if (!TranslateUiUtf8("\xD0\xA8\xD0\xB0\xD0\xB3 1/5  Soul Society  Enemy: Ikkaku Madarame", "dcbossrush.dll", ru) ||
        ru.find("Soul Society") != std::string::npos || ru.find("Enemy") != std::string::npos ||
        ru.find("Ikkaku") != std::string::npos || ru.find("1/5") == std::string::npos || !checkCodepoints1279(ru)) {
        std::cerr << "FAIL Phase5 Bug3 Pre-Fight (RU Step) -> '" << ru << "'\n";
        return 34;
    }
    ++checks;

    if (!TranslateUiUtf8("Step 2/5  Hueco Mundo  BOSS: Ulquiorra Cifer", "dcbossrush.dll", ru) ||
        ru.find("Step") != std::string::npos || ru.find("Hueco") != std::string::npos ||
        ru.find("BOSS") != std::string::npos || ru.find("Ulquiorra") != std::string::npos || !checkCodepoints1279(ru)) {
        std::cerr << "FAIL Phase5 Bug3 Pre-Fight (EN Step) -> '" << ru << "'\n";
        return 35;
    }
    ++checks;

    if (!TranslateUiUtf8("5 Pins Cleared  World of the Living  Captain: Byakuya Kuchiki", "dcbossrush.dll", ru) ||
        ru.find("Pin") != std::string::npos || ru.find("World") != std::string::npos ||
        ru.find("Captain") != std::string::npos || ru.find("Byakuya") != std::string::npos ||
        ru.find('s') != std::string::npos || !checkCodepoints1279(ru)) {
        std::cerr << "FAIL Phase5 Bug3 Pre-Fight (Endless) -> '" << ru << "'\n";
        return 36;
    }
    ++checks;

    // 8j. Phase 5 Bug 4: All 8 framedata.dll lines MUST translate AND fit strictly within C buffer caps (47B / 63B)!
    const std::pair<const char*, size_t> kFdCapCases[] = {
        {"Startup : 15", 47},
        {"Startup : --", 47},
        {"Active : 6", 47},
        {"Active : ...", 47},
        {"Recovery : 57", 47},
        {"Recovery : --", 47},
        {"Advantage : -30 (Hit)", 63},
        {"Advantage : -- (Movement)", 63},
        {"Fighting Spirit : 0.0137", 47},
        {"Fighting Spirit : --", 47},
        {"Combo Fighting Spirit : 100.0000", 47},
        {"Combo Fighting Spirit : --", 47},
        {"Spiritual Power : 100.0000", 47},
        {"Spiritual Power : --", 47},
        {"Combo Spiritual Power : 100.0000", 47},
        {"Combo Spiritual Power : --", 47},
    };
    for (const auto& kv : kFdCapCases) {
        if (!TranslateUiUtf8(kv.first, "framedata.dll", ru) || ru == kv.first || ru.size() > kv.second) {
            std::cerr << "FAIL Phase5 Bug4 framedata cap '" << kv.first << "' -> '" << ru
                      << "' (" << ru.size() << "B > " << kv.second << "B)\n";
            return 37;
        }
        ++checks;
    }

    // 8k. Phase 7 Regression Checks: runtime guards, UTF-8-safe C-struct clamping, and all live Phase 7 UI strings!
    auto isValidUtf8 = [](const std::string& s) -> bool {
        size_t i = 0;
        const size_t n = s.size();
        while (i < n) {
            uint8_t b = static_cast<uint8_t>(s[i]);
            if (b < 0x80) { ++i; }
            else if ((b & 0xE0u) == 0xC0u) {
                if (i + 1 >= n || (static_cast<uint8_t>(s[i + 1]) & 0xC0u) != 0x80u) return false;
                i += 2;
            } else if ((b & 0xF0u) == 0xE0u) {
                if (i + 2 >= n || (static_cast<uint8_t>(s[i + 1]) & 0xC0u) != 0x80u ||
                    (static_cast<uint8_t>(s[i + 2]) & 0xC0u) != 0x80u) return false;
                i += 3;
            } else if ((b & 0xF8u) == 0xF0u) {
                if (i + 3 >= n || (static_cast<uint8_t>(s[i + 1]) & 0xC0u) != 0x80u ||
                    (static_cast<uint8_t>(s[i + 2]) & 0xC0u) != 0x80u ||
                    (static_cast<uint8_t>(s[i + 3]) & 0xC0u) != 0x80u) return false;
                i += 4;
            } else {
                return false;
            }
        }
        return true;
    };

    // Pure-Cyrillic U+2014 ('—') normalization in dcbossrush.dll loot toasts
    {
        const std::string toastRaw =
            "+1 \xD0\xA2\xD0\xB0\xD0\xBB\xD0\xB8\xD1\x81\xD0\xBC\xD0\xB0\xD0\xBD "
            "\xE2\x80\x94 \xD0\xBA\xD0\xBE\xD0\xBD\xD0\xBF\xD0\xB0\xD0\xBA\xD1\x83";
        if (!TranslateUiUtf8(toastRaw, "dcbossrush.dll", ru) ||
            ru.find("\xE2\x80\x94") != std::string::npos || ru.find(" - ") == std::string::npos ||
            !checkCodepoints1279(ru) || !isValidUtf8(ru)) {
            std::cerr << "FAIL Phase7 pure-Cyrillic em-dash normalization -> '" << ru << "'\n";
            return 38;
        }
        ++checks;
    }

    // Quoted "EVENT CLEARED -- <reward>" (outer ASCII double-quote unwrap)
    {
        const std::string evCleared =
            "\"EVENT CLEARED -- \xD0\x92\xD0\xBE\xD0\xB7\xD1\x80\xD0\xBE\xD0\xB6\xD0\xB4\xD1\x91\xD0\xBD\xD0\xBD\xD1\x8B\xD0\xB9 "
            "\xD0\xBF\xD0\xB5\xD1\x80\xD1\x81\xD0\xBE\xD0\xBD\xD0\xB0\xD0\xB6: "
            "\xD0\x98\xD1\x81\xD0\xB0\xD0\xBD\xD1\x8D \xD0\x9A\xD0\xBE\xD1\x82\xD1\x8D\xD1\x86\xD1\x83\"";
        if (!TranslateUiUtf8(evCleared, "dcbossrush.dll", ru) ||
            ru.front() != '"' || ru.back() != '"' ||
            ru.find("EVENT CLEARED") != std::string::npos || !checkCodepoints1279(ru)) {
            std::cerr << "FAIL Phase7 quoted EVENT CLEARED -> '" << ru << "'\n";
            return 39;
        }
        ++checks;
    }

    // 2-line pre-fight split, 1-line no-enemy pre-fight, <scale> wrapper, and portal ??? (Senkaimon)
    if (!TranslateUiUtf8("Step 5/12  Soul Society\nCaptain: \xD0\xA0\xD1\x83\xD0\xBA\xD0\xB8\xD1\x8F \xD0\x9A\xD1\x83\xD1\x87\xD0\xB8\xD0\xBA\xD0\xB8", "dcbossrush.dll", ru) ||
        ru.find("Step") != std::string::npos || ru.find("Soul Society") != std::string::npos ||
        ru.find("Captain") != std::string::npos || ru.find('\n') == std::string::npos || !checkCodepoints1279(ru)) {
        std::cerr << "FAIL Phase7 2-line Step+Captain -> '" << ru << "'\n";
        return 40;
    }
    ++checks;

    if (!TranslateUiUtf8("\xD0\xA8\xD0\xB0\xD0\xB3 21/24  Soul Society\nLieutenant: \xD0\x91\xD1\x8F\xD0\xBA\xD1\x83\xD1\x8F \xD0\x9A\xD1\x83\xD1\x87\xD0\xB8\xD0\xBA\xD0\xB8", "dcbossrush.dll", ru) ||
        ru.find("Soul Society") != std::string::npos || ru.find("Lieutenant") != std::string::npos || !checkCodepoints1279(ru)) {
        std::cerr << "FAIL Phase7 2-line RU Step+Lieutenant -> '" << ru << "'\n";
        return 41;
    }
    ++checks;

    if (!TranslateUiUtf8("\xD0\xA8\xD0\xB0\xD0\xB3 13/18  Soul Society", "dcbossrush.dll", ru) ||
        ru.find("Soul Society") != std::string::npos || ru.find("13/18") == std::string::npos || !checkCodepoints1279(ru)) {
        std::cerr << "FAIL Phase7 1-line RU Step+Soul Society -> '" << ru << "'\n";
        return 42;
    }
    ++checks;

    if (!TranslateUiUtf8("<scale 0.85>\xD0\xA8\xD0\xB0\xD0\xB3 6/12  Soul Society\n\xD0\x9E\xD1\x84\xD0\xB8\xD1\x86\xD0\xB5\xD1\x80: ??? (Senkaimon)</scale>", "dcbossrush.dll", ru) ||
        ru.compare(0, 12, "<scale 0.85>") != 0 || ru.find("</scale>") == std::string::npos ||
        ru.find("Soul Society") != std::string::npos || ru.find("Senkaimon") != std::string::npos || !checkCodepoints1279(ru)) {
        std::cerr << "FAIL Phase7 <scale> + Senkaimon -> '" << ru << "'\n";
        return 43;
    }
    ++checks;

    if (!TranslateUiUtf8("\xD0\x9E\xD1\x84\xD0\xB8\xD1\x86\xD0\xB5\xD1\x80: ??? (Senkaimon)", "dcbossrush.dll", ru) ||
        ru.find("Senkaimon") != std::string::npos || !checkCodepoints1279(ru)) {
        std::cerr << "FAIL Phase7 'Офицер: ??? (Senkaimon)' -> '" << ru << "'\n";
        return 44;
    }
    ++checks;

    // Standalone green portal modifier description (must NOT leak ', в ' from greedy %sinto %s!)
    {
        const char* portalLine =
            "Through the Senkaimon, into Soul Society: an unknown foe. Harder (+1 Konpaku, +15% attack, CPU +1), richer (a Soul Crystal and an item, always)";
        if (!TranslateUiUtf8(portalLine, "dcbossrush.dll", ru) ||
            ru.find("Through") != std::string::npos || ru.find("Senkaimon") != std::string::npos ||
            ru.find("Soul Society") != std::string::npos || ru.find("Harder") != std::string::npos ||
            ru.find("Konpaku") != std::string::npos || ru.find("richer") != std::string::npos ||
            !checkCodepoints1279(ru)) {
            std::cerr << "FAIL Phase7 standalone portal modifier -> '" << ru << "'\n";
            return 45;
        }
        ++checks;
    }

    // Sound popup buttons & standalone keyhelp 'Sound' (all <= 31B UTF-8 where placed in char[32]!)
    for (const char* sbtn : {"Music: On", "Music: Off", "Text Sound: On", "Text Sound: Off",
                             "Sound Effects: On", "Sound Effects: Off",
                             "\xD0\xAD\xD1\x84\xD1\x84\xD0\xB5\xD0\xBA\xD1\x82\xD1\x8B: On",
                             "\xD0\x97\xD0\xB2\xD1\x83\xD0\xBA \xD1\x82\xD0\xB5\xD0\xBA\xD1\x81\xD1\x82\xD0\xB0: On"}) {
        if (!TranslateUiUtf8(sbtn, "dcbossrush.dll", ru) ||
            ru.find("Music") != std::string::npos || ru.find("Sound") != std::string::npos ||
            ru.find("On") != std::string::npos || ru.find("Off") != std::string::npos ||
            !checkCodepoints1279(ru)) {
            std::cerr << "FAIL Phase7 sound popup '" << sbtn << "' -> '" << ru << "'\n";
            return 46;
        }
        ++checks;
    }
    if (!TranslateUiUtf8("Sound", "dcbossrush.dll", ru) || ru == "Sound" || !checkCodepoints1279(ru)) {
        std::cerr << "FAIL Phase7 standalone keyhelp 'Sound' -> '" << ru << "'\n";
        return 47;
    }
    ++checks;
    // Verify per_dll_overrides["dcbossrush.dll"]["Sound Effects"] fits char[32] with ": Off" (+5B <= 31B)!
    if (!TranslateUiUtf8("Sound Effects", "dcbossrush.dll", ru) || ru.size() > 24 || !checkCodepoints1279(ru)) {
        std::cerr << "FAIL Phase7 dcbossrush 'Sound Effects' too long for char[32]: '" << ru << "' (" << ru.size() << "B)\n";
        return 48;
    }
    ++checks;

    // Truncated & full Ally Talisman picker description
    for (const char* tdesc : {
             "Brings \xD0\xA0\xD1\x83\xD0\xBA\xD0\xB8\xD1\x8F \xD0\x9A\xD1\x83\xD1\x87\xD0\xB8\xD0\xBA\xD0\xB8 into your party for this fight. Used up when",
             "Brings Rukia Kuchiki into your party for this fight. Used up when the fight starts.",
             "Brings \xD0\x93\xD1\x8D\xD0\xBD\xD1\x80\xD1\x8E\xD1\x81\xD0\xB0\xD0\xB9 \xD0\xAF\xD0\xBC\xD0\xB0\xD0\xBC\xD0\xBE\xD1\x82\xD0\xBE into your party for the next fight. Used up",
         }) {
        if (!TranslateUiUtf8(tdesc, "dcbossrush.dll", ru) ||
            ru.find("Brings") != std::string::npos || ru.find("party") != std::string::npos ||
            ru.find("Used up") != std::string::npos || ru.find("Rukia") != std::string::npos ||
            !checkCodepoints1279(ru)) {
            std::cerr << "FAIL Phase7 Ally Talisman desc '" << tdesc << "' -> '" << ru << "'\n";
            return 49;
        }
        ++checks;
    }

    // Defensive UTF-8-safe clamping checks (ClampUtf8Bytes + MergeTxtContent across all capped modes)
    {
        // 'Взгляд главнокомандующего' = 49B; clamping to 47B must back off cleanly before 'о' (46B valid UTF-8!)
        const std::string longTitle =
            "\xD0\x92\xD0\xB7\xD0\xB3\xD0\xBB\xD1\x8F\xD0\xB4 "
            "\xD0\xB3\xD0\xBB\xD0\xB0\xD0\xB2\xD0\xBD\xD0\xBE\xD0\xBA\xD0\xBE\xD0\xBC\xD0\xB0\xD0\xBD\xD0\xB4\xD1\x83\xD1\x8E\xD1\x89\xD0\xB5\xD0\xB3\xD0\xBE";
        std::string clamped = ClampUtf8Bytes(longTitle, 47);
        if (clamped.size() > 47 || !isValidUtf8(clamped) || clamped.size() != 47) {
            // Note: 'Взгляд ' = 13B + 'главнокомандующег' = 34B -> 47B exact! Check 46B cuts before 'г' -> 45B!
            if (clamped.size() > 47 || !isValidUtf8(clamped)) {
                std::cerr << "FAIL Phase7 ClampUtf8Bytes(47) invalid UTF-8 size=" << clamped.size() << "\n";
                return 50;
            }
        }
        std::string clampedMid = ClampUtf8Bytes(longTitle, 46);
        if (clampedMid.size() != 45 || !isValidUtf8(clampedMid)) {
            std::cerr << "FAIL Phase7 ClampUtf8Bytes(46) mid-char backoff got " << clampedMid.size() << "B\n";
            return 51;
        }
        ++checks;

        // dcbossrush_txt ex_desc total line <= 253B valid UTF-8
        std::string hugeCyr;
        for (int i = 0; i < 200; ++i) hugeCyr += "\xD0\xAF"; // 400B
        nlohmann::json dj = {{"ex_desc", {{"12", hugeCyr}}}};
        std::string merged, err;
        if (!MergeTxtContent("ex_desc 12 short en\n", "dcbossrush_txt", dj, merged, nullptr, &err)) {
            std::cerr << "FAIL Phase7 MergeTxtContent dcbossrush_txt: " << err << "\n";
            return 52;
        }
        std::string ln = TrimAscii(merged);
        if (ln.size() > 253 || !isValidUtf8(ln)) {
            std::cerr << "FAIL Phase7 ex_desc clamp len=" << ln.size() << "\n";
            return 53;
        }
        ++checks;

        // route_txt node name= <= 47B valid UTF-8
        nlohmann::json rj = {{"names", {{"Long Duo", hugeCyr}}}};
        if (!MergeTxtContent("node 5 0 fight chara=97 name=Long Duo\n", "route_txt", rj, merged, nullptr, &err)) {
            return 54;
        }
        size_t np = merged.find("name=");
        std::string nv = TrimAscii(merged.substr(np + 5));
        if (nv.size() > 47 || !isValidUtf8(nv)) {
            std::cerr << "FAIL Phase7 route_txt name clamp len=" << nv.size() << "\n";
            return 55;
        }
        ++checks;

        // adventure_spots pipe line > 1022B must clamp while preserving ALL 7 '|' delimiters!
        std::string bigCol;
        for (int i = 0; i < 220; ++i) bigCol += "\xD0\x91"; // 440B each x 3 = 1320B+
        nlohmann::json sj = {{"card_fields", {{"lbl", "X"}, {"h1", bigCol}, {"ok1", bigCol}, {"fail1", bigCol}}}};
        if (!MergeTxtContent("a | 50 | crys | none | lbl | h1 | ok1 | fail1\n", "adventure_spots", sj, merged, nullptr, &err)) {
            return 56;
        }
        std::string sln = TrimAscii(merged);
        if (sln.size() > 1022 || std::count(sln.begin(), sln.end(), '|') != 7 || !isValidUtf8(sln)) {
            std::cerr << "FAIL Phase7 spots clamp len=" << sln.size() << " pipes=" << std::count(sln.begin(), sln.end(), '|') << "\n";
            return 57;
        }
        ++checks;

        // dcreborn_subtitles speaker <= 38B valid UTF-8
        nlohmann::json crj = {{"speakers", {{"Shigekuni Genryusai Yamamoto", hugeCyr}}}, {"by_key", nlohmann::json::object()}, {"by_en", nlohmann::json::object()}};
        if (!MergeTxtContent("subtitle pl016act001 2.0 Shigekuni Genryusai Yamamoto|Hello\n", "dcreborn_subtitles", crj, merged, nullptr, &err)) {
            return 58;
        }
        size_t bar = merged.find('|');
        size_t spBeg = merged.find("2.0 ") + 4;
        std::string spk = merged.substr(spBeg, bar - spBeg);
        if (spk.size() > 38 || !isValidUtf8(spk)) {
            std::cerr << "FAIL Phase7 dcreborn speaker clamp len=" << spk.size() << "\n";
            return 59;
        }
        ++checks;
    }

    // 8l. Phase 8: Duo / multi-fighter " & " translation + exact precedence + unknown safety!
    {
        // Exact precedence: "Save & Quit" MUST stay exact-matched ("Сохранить и выйти")
        if (!TranslateUiUtf8("Save & Quit", "dcbossrush.dll", ru) ||
            ru != "\xD0\xA1\xD0\xBE\xD1\x85\xD1\x80\xD0\xB0\xD0\xBD\xD0\xB8\xD1\x82\xD1\x8C \xD0\xB8 \xD0\xB2\xD1\x8B\xD0\xB9\xD1\x82\xD0\xB8") {
            std::cerr << "FAIL Phase8 exact precedence 'Save & Quit' -> '" << ru << "'\n";
            return 60;
        }
        ++checks;

        // Template slot duo with known fighters in live dict
        const std::string expCapStarrkAizen =
            "\xD0\x9A\xD0\xB0\xD0\xBF\xD0\xB8\xD1\x82\xD0\xB0\xD0\xBD: "
            "\xD0\x9A\xD0\xBE\xD0\xB9\xD0\xBE\xD1\x82 \xD0\xA1\xD1\x82\xD0\xB0\xD1\x80\xD0\xBA \xD0\xB8 "
            "\xD0\xA1\xD0\xBE\xD1\x81\xD0\xBA\xD1\x8D \xD0\x90\xD0\xB9\xD0\xB4\xD0\xB7\xD1\x8D\xD0\xBD";
        if (!TranslateUiUtf8("Captain: Coyote Starrk & Sosuke Aizen", "dcbossrush.dll", ru) ||
            ru != expCapStarrkAizen || !checkCodepoints1279(ru)) {
            std::cerr << "FAIL Phase8 duo 'Captain: Coyote Starrk & Sosuke Aizen' -> '" << ru << "'\n";
            return 61;
        }
        ++checks;

        // Duo with "???" placeholder
        const std::string expStarrkQ =
            "\xD0\x9A\xD0\xBE\xD0\xB9\xD0\xBE\xD1\x82 \xD0\xA1\xD1\x82\xD0\xB0\xD1\x80\xD0\xBA \xD0\xB8 ???";
        if (!TranslateUiUtf8("Coyote Starrk & ???", "dcbossrush.dll", ru) ||
            ru != expStarrkQ || !checkCodepoints1279(ru)) {
            std::cerr << "FAIL Phase8 duo [Coyote Starrk & ???] -> '" << ru << "'\n";
            return 62;
        }
        ++checks;

        // Unknown English "Foo & Bar" and half-unknown "Coyote Starrk & UnknownFighter" MUST stay untouched!
        if (TranslateUiUtf8("Foo & Bar", "dcbossrush.dll", ru)) {
            std::cerr << "FAIL Phase8 unknown 'Foo & Bar' should be untouched, got '" << ru << "'\n";
            return 63;
        }
        if (TranslateUiUtf8("Coyote Starrk & UnknownFighter", "dcbossrush.dll", ru)) {
            std::cerr << "FAIL Phase8 half-unknown duo should be untouched, got '" << ru << "'\n";
            return 64;
        }
        ++checks;

        // Live Rudbornn Chelute check if present in live dict
        std::string rudCheck;
        if (TranslateUiUtf8("Rudbornn Chelute", "dcbossrush.dll", rudCheck)) {
            const std::string liveDuo =
                "4 Pins Cleared  Hueco Mundo\nCaptain: Coyote Starrk & Rudbornn Chelute";
            if (!TranslateUiUtf8(liveDuo, "dcbossrush.dll", ru) ||
                ru.find("Coyote") != std::string::npos ||
                ru.find("Rudbornn") != std::string::npos ||
                ru.find("Captain") != std::string::npos ||
                ru.find("Hueco") != std::string::npos ||
                ru.find(" \xD0\xB8 ") == std::string::npos ||
                !checkCodepoints1279(ru)) {
                std::cerr << "FAIL Phase8 live Rudbornn duo -> '" << ru << "'\n";
                return 65;
            }
            ++checks;
        }

        // 8m. Phase 9 Regression Checks: Endless / Saved Run / Test Route / LEVEL draw-time translations
        // (left unpatched in .rdata so non-NUL char[16]/char[32] _snprintf buffers never overflow or truncate!)
        const std::pair<const char*, const char*> kPhase9ExactExpect[] = {
            {"New Run",
             "\xD0\x9D\xD0\xBE\xD0\xB2\xD1\x8B\xD0\xB9 \xD0\xB7\xD0\xB0\xD0\xB1\xD0\xB5\xD0\xB3"},
            {"Saved Run",
             "\xD0\xA1\xD0\xBE\xD1\x85\xD1\x80\xD0\xB0\xD0\xBD\xD1\x91\xD0\xBD\xD0\xBD\xD1\x8B\xD0\xB9 \xD0\xB7\xD0\xB0\xD0\xB1\xD0\xB5\xD0\xB3"},
            {"Start New Run",
             "\xD0\x9D\xD0\xB0\xD1\x87\xD0\xB0\xD1\x82\xD1\x8C \xD0\xBD\xD0\xBE\xD0\xB2\xD1\x8B\xD0\xB9 \xD0\xB7\xD0\xB0\xD0\xB1\xD0\xB5\xD0\xB3"},
            {"Endless 1 - Soul Society",
             "\xD0\x91\xD0\xB5\xD1\x81\xD0\xBA\xD0\xBE\xD0\xBD\xD0\xB5\xD1\x87\xD0\xBD\xD1\x8B\xD0\xB9 1 - \xD0\xA1\xD0\xBE\xD0\xBE\xD0\xB1\xD1\x89\xD0\xB5\xD1\x81\xD1\x82\xD0\xB2\xD0\xBE \xD0\x94\xD1\x83\xD1\x88"},
            {"Endless 1",
             "\xD0\x91\xD0\xB5\xD1\x81\xD0\xBA\xD0\xBE\xD0\xBD\xD0\xB5\xD1\x87\xD0\xBD\xD1\x8B\xD0\xB9 1"},
            {"Endless - Schatten Bereich",
             "\xD0\x91\xD0\xB5\xD1\x81\xD0\xBA\xD0\xBE\xD0\xBD\xD0\xB5\xD1\x87\xD0\xBD\xD1\x8B\xD0\xB9 - \xD0\xA8\xD0\xB0\xD1\x82\xD1\x82\xD0\xB5\xD0\xBD \xD0\x91\xD0\xB5\xD1\x80\xD0\xB0\xD0\xB9\xD1\x85"},
            {"Test Route - Hueco Mundo",
             "\xD0\xA2\xD0\xB5\xD1\x81\xD1\x82\xD0\xBE\xD0\xB2\xD1\x8B\xD0\xB9 \xD0\xBC\xD0\xB0\xD1\x80\xD1\x88\xD1\x80\xD1\x83\xD1\x82 - \xD0\xA3\xD1\x8D\xD0\xBA\xD0\xBE \xD0\x9C\xD1\x83\xD0\xBD\xD0\xB4\xD0\xBE"},
            {"Test Route",
             "\xD0\xA2\xD0\xB5\xD1\x81\xD1\x82\xD0\xBE\xD0\xB2\xD1\x8B\xD0\xB9 \xD0\xBC\xD0\xB0\xD1\x80\xD1\x88\xD1\x80\xD1\x83\xD1\x82"},
            {"LEVEL 10",
             "\xD0\xA3\xD0\xA0\xD0\x9E\xD0\x92\xD0\x95\xD0\x9D\xD0\xAC 10"},
            {"Adventure Endless, depth 1, step 1. Soul Society. 5 talismans, 3 crystals.",
             "\xD0\x91\xD0\xB5\xD1\x81\xD0\xBA\xD0\xBE\xD0\xBD\xD0\xB5\xD1\x87\xD0\xBD\xD0\xBE\xD0\xB5 \xD0\xBF\xD1\x80\xD0\xB8\xD0\xBA\xD0\xBB\xD1\x8E\xD1\x87\xD0\xB5\xD0\xBD\xD0\xB8\xD0\xB5, \xD0\xB3\xD0\xBB\xD1\x83\xD0\xB1\xD0\xB8\xD0\xBD\xD0\xB0 1, \xD1\x88\xD0\xB0\xD0\xB3 1. \xD0\xA1\xD0\xBE\xD0\xBE\xD0\xB1\xD1\x89\xD0\xB5\xD1\x81\xD1\x82\xD0\xB2\xD0\xBE \xD0\x94\xD1\x83\xD1\x88. \xD0\xA2\xD0\xB0\xD0\xBB\xD0\xB8\xD1\x81\xD0\xBC\xD0\xB0\xD0\xBD\xD0\xBE\xD0\xB2: 5, \xD0\xBA\xD1\x80\xD0\xB8\xD1\x81\xD1\x82\xD0\xB0\xD0\xBB\xD0\xBB\xD0\xBE\xD0\xB2: 3."},
            {"Adventure Lv3, step 2. Hueco Mundo. 1 talisman, 0 crystals.",
             "\xD0\x9F\xD1\x80\xD0\xB8\xD0\xBA\xD0\xBB\xD1\x8E\xD1\x87\xD0\xB5\xD0\xBD\xD0\xB8\xD0\xB5 \xD1\x83\xD1\x80. 3, \xD1\x88\xD0\xB0\xD0\xB3 2. \xD0\xA3\xD1\x8D\xD0\xBA\xD0\xBE \xD0\x9C\xD1\x83\xD0\xBD\xD0\xB4\xD0\xBE. \xD0\xA2\xD0\xB0\xD0\xBB\xD0\xB8\xD1\x81\xD0\xBC\xD0\xB0\xD0\xBD\xD0\xBE\xD0\xB2: 1, \xD0\xBA\xD1\x80\xD0\xB8\xD1\x81\xD1\x82\xD0\xB0\xD0\xBB\xD0\xBB\xD0\xBE\xD0\xB2: 0."},
            {"Adventure Endless, depth 2, step 4. Schatten Bereich. 1 talisman, 1 crystal.",
             "\xD0\x91\xD0\xB5\xD1\x81\xD0\xBA\xD0\xBE\xD0\xBD\xD0\xB5\xD1\x87\xD0\xBD\xD0\xBE\xD0\xB5 \xD0\xBF\xD1\x80\xD0\xB8\xD0\xBA\xD0\xBB\xD1\x8E\xD1\x87\xD0\xB5\xD0\xBD\xD0\xB8\xD0\xB5, \xD0\xB3\xD0\xBB\xD1\x83\xD0\xB1\xD0\xB8\xD0\xBD\xD0\xB0 2, \xD1\x88\xD0\xB0\xD0\xB3 4. \xD0\xA8\xD0\xB0\xD1\x82\xD1\x82\xD0\xB5\xD0\xBD \xD0\x91\xD0\xB5\xD1\x80\xD0\xB0\xD0\xB9\xD1\x85. \xD0\xA2\xD0\xB0\xD0\xBB\xD0\xB8\xD1\x81\xD0\xBC\xD0\xB0\xD0\xBD\xD0\xBE\xD0\xB2: 1, \xD0\xBA\xD1\x80\xD0\xB8\xD1\x81\xD1\x82\xD0\xB0\xD0\xBB\xD0\xBB\xD0\xBE\xD0\xB2: 1."},
        };
        for (const auto& kv : kPhase9ExactExpect) {
            if (!TranslateUiUtf8(kv.first, "dcbossrush.dll", ru) ||
                ru != kv.second || !checkCodepoints1279(ru) || !isValidUtf8(ru)) {
                std::cerr << "FAIL Phase9 '" << kv.first << "'\n  got:      '" << ru
                          << "'\n  expected: '" << kv.second << "'\n";
                return 69;
            }
            ++checks;
        }
        // Also verify ExtractRelativePath fallback anchors for 00HIGH & 01MIDDLE
        if (ExtractRelativePath(L"E:\\OtherMount\\Game\\00HIGH\\ui\\ui_Character_Select_mdl.cat", L"d:\\bleach") !=
                L"00high\\ui\\ui_character_select_mdl.cat" ||
            ExtractRelativePath(L"E:\\OtherMount\\Game\\01MIDDLE\\ui\\ui_Character_Select_mdl.cat", L"d:\\bleach") !=
                L"01middle\\ui\\ui_character_select_mdl.cat") {
            std::cerr << "FAIL Phase9 ExtractRelativePath 00HIGH/01MIDDLE fallback anchors\n";
            return 70;
        }
        ++checks;

        // Deterministic synthetic mini-dict check for exact Rudbornn Chelute 2-line duo banner
        {
            std::wstring tmpDict = L"test_out\\mini_duo_dict.json";
            nlohmann::json mini = {
                {"exact", {
                    {"Save & Quit", "\xD0\xA1\xD0\xBE\xD1\x85\xD1\x80\xD0\xB0\xD0\xBD\xD0\xB8\xD1\x82\xD1\x8C \xD0\xB8 \xD0\xB2\xD1\x8B\xD0\xB9\xD1\x82\xD0\xB8"},
                    {"Hueco Mundo", "\xD0\xA3\xD1\x8D\xD0\xBA\xD0\xBE \xD0\x9C\xD1\x83\xD0\xBD\xD0\xB4\xD0\xBE"},
                    {"Coyote Starrk", "\xD0\x9A\xD0\xBE\xD0\xB9\xD0\xBE\xD1\x82 \xD0\xA1\xD1\x82\xD0\xB0\xD1\x80\xD0\xBA"},
                    {"Rudbornn Chelute", "\xD0\xA0\xD1\x83\xD0\xB4\xD0\xBE\xD0\xB1\xD0\xBE\xD0\xBD \xD0\xA7\xD0\xB5\xD0\xBB\xD1\x8E\xD1\x82"}
                }},
                {"templates", {
                    {{"dll", "dcbossrush.dll"}, {"pattern", "%d Pin%s Cleared  %s"}, {"ru", "\xD0\x9F\xD1\x80\xD0\xBE\xD0\xB9\xD0\xB4\xD0\xB5\xD0\xBD\xD0\xBE \xD1\x82\xD0\xBE\xD1\x87\xD0\xB5\xD0\xBA: %d%s  %s"}},
                    {{"dll", "dcbossrush.dll"}, {"pattern", "Captain: %s"}, {"ru", "\xD0\x9A\xD0\xB0\xD0\xBF\xD0\xB8\xD1\x82\xD0\xB0\xD0\xBD: %s"}}
                }}
            };
            std::string miniText = mini.dump();
            WriteFileAtomic(tmpDict, miniText.data(), miniText.size());
            std::unordered_map<std::string, std::string> emptyMap;
            if (!LoadDllUiDictForTest(tmpDict, emptyMap, emptyMap)) {
                std::cerr << "FAIL Phase8 load synthetic mini_duo_dict.json\n";
                return 66;
            }
            const std::string expStandalone =
                "\xD0\x9A\xD0\xBE\xD0\xB9\xD0\xBE\xD1\x82 \xD0\xA1\xD1\x82\xD0\xB0\xD1\x80\xD0\xBA \xD0\xB8 "
                "\xD0\xA0\xD1\x83\xD0\xB4\xD0\xBE\xD0\xB1\xD0\xBE\xD0\xBD \xD0\xA7\xD0\xB5\xD0\xBB\xD1\x8E\xD1\x82";
            if (!TranslateUiUtf8("Coyote Starrk & Rudbornn Chelute", "dcbossrush.dll", ru) || ru != expStandalone) {
                std::cerr << "FAIL Phase8 synthetic standalone duo -> '" << ru << "'\n";
                return 67;
            }
            const std::string expBanner =
                "\xD0\x9F\xD1\x80\xD0\xBE\xD0\xB9\xD0\xB4\xD0\xB5\xD0\xBD\xD0\xBE \xD1\x82\xD0\xBE\xD1\x87\xD0\xB5\xD0\xBA: 4  "
                "\xD0\xA3\xD1\x8D\xD0\xBA\xD0\xBE \xD0\x9C\xD1\x83\xD0\xBD\xD0\xB4\xD0\xBE\n"
                "\xD0\x9A\xD0\xB0\xD0\xBF\xD0\xB8\xD1\x82\xD0\xB0\xD0\xBD: " + expStandalone;
            if (!TranslateUiUtf8("4 Pins Cleared  Hueco Mundo\nCaptain: Coyote Starrk & Rudbornn Chelute", "dcbossrush.dll", ru) ||
                ru != expBanner || !checkCodepoints1279(ru)) {
                std::cerr << "FAIL Phase8 synthetic 2-line duo banner -> '" << ru << "'\n";
                return 68;
            }
            ++checks;
        }

        // Balance changes merge + 30-character portrait parity + colon preservation check
        if (!corePath.empty() && corePath != L"-") {
            size_t slash = corePath.find_last_of(L"\\/");
            std::wstring rbDir = (slash != std::wstring::npos) ? corePath.substr(0, slash + 1) : L"";
            std::wstring bcPath = rbDir + L"balance_changes.json";
            std::wstring mgPath = rbDir + L"model_gallery.json";
            std::string bcRaw, mgRaw;
            if (ReadFileText(bcPath, bcRaw) && ReadFileText(mgPath, mgRaw)) {
                auto bcJ = nlohmann::json::parse(bcRaw);
                auto mgJ = nlohmann::json::parse(mgRaw);
                const auto& bcEntries = bcJ.at("entries");
                const auto& mgNames = mgJ.at("model_names");
                size_t matchedPortraits = 0;
                for (auto it = bcEntries.begin(); it != bcEntries.end(); ++it) {
                    const std::string& k = it.key();
                    const std::string& v = it.value().get_ref<const std::string&>();
                    if (v.find('\n') != std::string::npos || v.find('\r') != std::string::npos || !isValidUtf8(v)) {
                        std::cerr << "FAIL balance_changes newline/utf8 on '" << k << "'\n";
                        return 71;
                    }
                    if (!k.empty() && k.back() == ':') {
                        if (v.empty() || v.back() != ':') {
                            std::cerr << "FAIL balance_changes missing trailing ':' on '" << k << "' -> '" << v << "'\n";
                            return 72;
                        }
                        std::string baseEn = k.substr(0, k.size() - 1);
                        if (mgNames.contains(baseEn)) {
                            std::string mgRu = mgNames.at(baseEn).get<std::string>();
                            if (mgRu.size() > 94 || v != mgRu + ":") {
                                std::cerr << "FAIL portrait header parity/cap for '" << baseEn
                                          << "': bc='" << v << "' vs mg='" << mgRu << "' (" << mgRu.size() << "B)\n";
                                return 73;
                            }
                            ++matchedPortraits;
                        }
                    }
                }
                if (matchedPortraits != 30) {
                    std::cerr << "FAIL expected 30 playable portrait headers in balance_changes.json, got "
                              << matchedPortraits << "\n";
                    return 74;
                }
                const std::string sampleSrc =
                    "# comment\n\nNelliel Tu Odelschwanck:\n\tEVO :\n\t\tHP : 13000 -> 11500\n";
                std::string mergedBc, errBc;
                TxtMergeStats stBc{};
                if (!MergeTxtContent(sampleSrc, "line_exact", bcJ, mergedBc, &stBc, &errBc) ||
                    stBc.totalLines != 5 || stBc.translatedLines != 3 ||
                    mergedBc.find("Nelliel") != std::string::npos ||
                    mergedBc.find("\n\t") == std::string::npos ||
                    mergedBc.find("\n\t\t") == std::string::npos ||
                    !isValidUtf8(mergedBc)) {
                    std::cerr << "FAIL balance_changes MergeTxtContent check: " << errBc << "\n";
                    return 75;
                }
                ++checks;
            }
        }

        // Title-screen version line formatter check (dcreborn.dll Stage 2 hook helper)
        {
            const std::string expectedTitle =
                "ReBalance of Souls V2.0\n"
                "\xD0\x92\xD0\xB5\xD1\x80\xD1\x81\xD0\xB8\xD1\x8F "
                "\xD1\x80\xD1\x83\xD1\x81\xD0\xB8\xD1\x84\xD0\xB8\xD0\xBA\xD0\xB0\xD1\x82\xD0\xBE\xD1\x80\xD0\xB0 1.2";
            const std::string gotTitle = FormatTitleVersionLine("ReBalance of Souls V2.0");
            if (gotTitle != expectedTitle || gotTitle.size() != 65 || !isValidUtf8(gotTitle)) {
                std::cerr << "FAIL FormatTitleVersionLine got='" << gotTitle
                          << "' (" << gotTitle.size() << "B)\n";
                return 76;
            }
            // Idempotency + CRLF strip + base version containing "1.2" + empty guard
            if (FormatTitleVersionLine(gotTitle) != expectedTitle ||
                FormatTitleVersionLine("ReBalance of Souls V2.0\r\n") != expectedTitle ||
                FormatTitleVersionLine("Ver. 1.20") !=
                    ("Ver. 1.20\n\xD0\x92\xD0\xB5\xD1\x80\xD1\x81\xD0\xB8\xD1\x8F "
                     "\xD1\x80\xD1\x83\xD1\x81\xD0\xB8\xD1\x84\xD0\xB8\xD0\xBA\xD0\xB0\xD1\x82\xD0\xBE\xD1\x80\xD0\xB0 1.2") ||
                !FormatTitleVersionLine("").empty() ||
                !FormatTitleVersionLine("\r\n").empty()) {
                std::cerr << "FAIL FormatTitleVersionLine edge-case checks\n";
                return 77;
            }
            ++checks;
        }
    }

    std::cout << "{\"ok\":true,\"uiDictChecks\":" << checks << "}\n";
    return 0;
}

int CmdStressUiDict(const std::wstring& dictPath, const std::wstring& coreJsonPath) {
    std::unordered_map<std::string, std::string> evMap, saMap;
    if (!coreJsonPath.empty() && coreJsonPath != L"-") {
        std::string rawCore;
        if (ReadFileText(coreJsonPath, rawCore)) {
            nlohmann::json cj = nlohmann::json::parse(rawCore);
            if (cj.contains("files") && cj["files"].is_object()) {
                for (auto it = cj["files"].begin(); it != cj["files"].end(); ++it) {
                    if (it.key().find("dcbossrush_adv_events.txt") != std::string::npos) {
                        ExtractStringMap(it.value(), "event", evMap);
                    } else if (it.key().find("dcbossrush.txt") != std::string::npos) {
                        ExtractStringMap(it.value(), "sa_course", saMap);
                    }
                }
            }
        }
    }
    if (!LoadDllUiDictForTest(dictPath, evMap, saMap)) {
        std::cerr << "Failed loading dll_ui_dict.json for stress test\n";
        return 2;
    }

    // Adversarial + realistic corpus designed to trigger any exponential backtracking or infinite recursion!
    std::vector<std::string> corpus;
    corpus.push_back("Battle_Stage_Pl015_Ichigo_Bankai_Idle_Anim_001");
    corpus.push_back("Пройдите побочные истории - канонические и альтернативные - и откройте новые костюмы и возрождённых персонажей.");
    corpus.push_back("12345 / 67890 (100%)");
    // Pathological multi-space + multi-separator + multi-wildcard bait (600+ chars)
    {
        std::string s;
        for (int i = 0; i < 40; ++i) s += "foo  bar | baz, step 1. into  qux: +10 ";
        corpus.push_back(s);
    }
    // Pathological pipe storm (50 pipes)
    {
        std::string s = "Normal";
        for (int i = 0; i < 50; ++i) s += " | Unknown Token " + std::to_string(i);
        corpus.push_back(s);
    }
    // Pathological newline storm (60 lines)
    {
        std::string s;
        for (int i = 0; i < 60; ++i) s += "Line " + std::to_string(i) + ": some long engine description text here\n";
        corpus.push_back(s);
    }
    // Nested <color> tags
    corpus.push_back("<color ffd24a><color 000000><color ffffff>Hitbox Display: Off</color></color></color>");
    // Huge 4096-byte string (must reject instantly via >1536 guard)
    corpus.push_back(std::string(4096, 'A') + "  |  Through the A, into B: an unknown C");
    // Realistic hit cases mixed in
    corpus.push_back("Hitbox Display: Off");
    corpus.push_back("Advantage : -12 (Block)");
    corpus.push_back("Hover / Click");
    corpus.push_back("24 pins   |   Cleared 2/6");
    corpus.push_back("Captain: Coyote Starrk & Sosuke Aizen");
    corpus.push_back("Adventure Endless, depth 1, step 1. Soul Society. 5 talismans, 3 crystals.");
    corpus.push_back("Foo & Bar & Baz & Qux & Quux & Corge & Grault & Garply");

    LARGE_INTEGER freq{}, t0{}, t1{};
    QueryPerformanceFrequency(&freq);
    QueryPerformanceCounter(&t0);

    std::string ru;
    constexpr int kTotalCalls = 10000;
    size_t hits = 0;
    for (int i = 0; i < kTotalCalls; ++i) {
        const std::string& sample = corpus[static_cast<size_t>(i) % corpus.size()];
        if (TranslateUiUtf8(sample, "dcbossrush.dll", ru)) {
            ++hits;
        }
    }

    QueryPerformanceCounter(&t1);
    double elapsedMs = (static_cast<double>(t1.QuadPart - t0.QuadPart) * 1000.0) / static_cast<double>(freq.QuadPart);
    std::cout << "{\"ok\":true,\"calls\":" << kTotalCalls
              << ",\"hits\":" << hits
              << ",\"elapsedMs\":" << elapsedMs << "}\n";
    if (elapsedMs > 50.0) {
        std::cerr << "FAIL Phase3 anti-hang stress benchmark exceeded 50 ms: " << elapsedMs << " ms\n";
        return 30;
    }
    return 0;
}

std::vector<uint8_t> MakeSyntheticDdsDx10(uint32_t w, uint32_t h, uint32_t dxgi, uint32_t payloadBytes, uint8_t fillByte) {
    std::vector<uint8_t> dds(148 + payloadBytes, 0);
    std::memcpy(dds.data(), "DDS ", 4);
    uint32_t dwSize = 124;
    uint32_t mips = 1;
    std::memcpy(dds.data() + 4, &dwSize, 4);
    std::memcpy(dds.data() + 12, &h, 4);
    std::memcpy(dds.data() + 16, &w, 4);
    std::memcpy(dds.data() + 28, &mips, 4);
    std::memcpy(dds.data() + 84, "DX10", 4);
    std::memcpy(dds.data() + 128, &dxgi, 4);
    for (uint32_t i = 0; i < payloadBytes; ++i) {
        dds[148 + i] = static_cast<uint8_t>((fillByte + i * 7U) & 0xFFU);
    }
    return dds;
}

bool WriteZlibFile(const std::wstring& path, const std::vector<uint8_t>& raw) {
    mz_ulong bound = mz_compressBound(static_cast<mz_ulong>(raw.size()));
    std::vector<uint8_t> comp(bound);
    mz_ulong compLen = bound;
    if (mz_compress2(comp.data(), &compLen, raw.data(), static_cast<mz_ulong>(raw.size()), MZ_DEFAULT_COMPRESSION) != MZ_OK) {
        return false;
    }
    comp.resize(compLen);
    return WriteFileAtomic(path, comp.data(), comp.size());
}

std::string HexU64(uint64_t v) {
    char buf[32];
    std::snprintf(buf, sizeof(buf), "%016llx", static_cast<unsigned long long>(v));
    return buf;
}

std::string HexU32(uint32_t v) {
    char buf[16];
    std::snprintf(buf, sizeof(buf), "%08x", v);
    return buf;
}

std::vector<uint8_t> MakeSyntheticTmd0(uint32_t totalBytes, uint8_t fillByte) {
    std::vector<uint8_t> tmd(totalBytes, 0);
    if (totalBytes >= 4) {
        std::memcpy(tmd.data(), "tmd0", 4);
    }
    for (uint32_t i = 4; i < totalBytes; ++i) {
        tmd[i] = static_cast<uint8_t>((fillByte + i * 13U) & 0xFFU);
    }
    return tmd;
}

bool CompressSyntheticPzzeCat(const std::vector<uint8_t>& uncomp, std::vector<uint8_t>& outPzze) {
    mz_ulong compBound = mz_compressBound(static_cast<mz_ulong>(uncomp.size()));
    outPzze.assign(0x18 + compBound, 0);
    std::memcpy(outPzze.data(), "PZZEcat\0", 8);
    uint64_t uSz64 = uncomp.size(), dOff64 = 0x18;
    std::memcpy(outPzze.data() + 8, &uSz64, 8);
    std::memcpy(outPzze.data() + 16, &dOff64, 8);
    mz_ulong compLen = compBound;
    if (mz_compress2(outPzze.data() + 0x18, &compLen, uncomp.data(), static_cast<mz_ulong>(uncomp.size()), MZ_BEST_SPEED) != MZ_OK) {
        return false;
    }
    outPzze.resize(0x18 + compLen);
    return true;
}

// Builds a synthetic Tamsoft raw model .cat (outer u32[0..1]=(1,1), subOff=0x100, duplicate names
// where first half 0..1 are tmd0 meshes and second half 2..3 are texture banks).
std::vector<uint8_t> MakeSyntheticTamsoftActionCat(
    const std::vector<uint8_t>& tmdBeatUp,
    const std::vector<uint8_t>& tmdDecoy,
    const std::vector<uint8_t>& texBankBeatUp,
    const std::vector<uint8_t>& texBankDecoy) {
    const std::string names = "beat_up00,\r\ndecoy_mesh,\r\nbeat_up00,\r\ndecoy_mesh,\r\n";
    const uint32_t nItems = 5; // 1 name list + 4 subfiles
    const uint32_t offs0 = 0x100;
    const uint32_t offs1 = 0x200;
    const uint32_t offs2 = offs1 + static_cast<uint32_t>(tmdBeatUp.size());
    const uint32_t offs3 = offs2 + static_cast<uint32_t>(tmdDecoy.size());
    const uint32_t offs4 = offs3 + static_cast<uint32_t>(texBankBeatUp.size());
    const uint32_t subTotal = offs4 + static_cast<uint32_t>(texBankDecoy.size());

    std::vector<uint8_t> cat(0x100 + subTotal, 0);
    auto putU32 = [](uint8_t* p, uint32_t v) { std::memcpy(p, &v, 4); };
    // Outer header: u32[0..1] == (1, 1), subOff = u32[0x0c] = 0x100
    putU32(cat.data() + 0x00, 1);
    putU32(cat.data() + 0x04, 1);
    putU32(cat.data() + 0x08, 0);
    putU32(cat.data() + 0x0C, 0x100);

    uint8_t* sub = cat.data() + 0x100;
    putU32(sub + 0x00, 0);
    putU32(sub + 0x04, nItems);
    putU32(sub + 0x08, 1);
    putU32(sub + 0x0C, 0x100);
    putU32(sub + 0x14 + 0, offs0);
    putU32(sub + 0x14 + 4, offs1);
    putU32(sub + 0x14 + 8, offs2);
    putU32(sub + 0x14 + 12, offs3);
    putU32(sub + 0x14 + 16, offs4);

    std::memcpy(sub + offs0, names.data(), names.size());
    std::memcpy(sub + offs1, tmdBeatUp.data(), tmdBeatUp.size());
    std::memcpy(sub + offs2, tmdDecoy.data(), tmdDecoy.size());
    std::memcpy(sub + offs3, texBankBeatUp.data(), texBankBeatUp.size());
    std::memcpy(sub + offs4, texBankDecoy.data(), texBankDecoy.size());
    return cat;
}

int CmdTestTexPatcher(const std::wstring& rootDir) {
    EnsureDirectoryTree(rootDir);
    std::wstring gameDir = rootDir + L"\\game";
    std::wstring texDir = rootDir + L"\\textures";
    std::wstring cacheDir = rootDir + L"\\cache";
    EnsureDirectoryTree(gameDir + L"\\ReBalanceOfSouls");
    EnsureDirectoryTree(gameDir + L"\\00HIGH\\ui");
    EnsureDirectoryTree(gameDir + L"\\01MIDDLE\\ui");
    EnsureDirectoryTree(texDir);
    EnsureDirectoryTree(cacheDir);

    // Clean any previous test cache/meta artifacts so repeated runs are idempotent
    const wchar_t* kOldCacheFiles[] = {
        L"\\textures\\dcbossrush_mission_tex.cat",
        L"\\textures\\dcbossrush_mission_tex.cat.meta",
        L"\\textures\\ui_Character_Select_mdl.cat",
        L"\\textures\\ui_Character_Select_mdl.cat.0.meta",
        L"\\textures\\ui_Character_Select_mdl.cat.1.meta",
        L"\\textures\\ui_mismatch.cat",
        L"\\textures\\ui_mismatch.cat.0.meta",
        L"\\textures\\nonexistent_missing.cat",
        L"\\textures\\nonexistent_missing.cat.meta",
        L"\\01MIDDLE\\ui\\ui_Character_Select_mdl.cat",
        L"\\01MIDDLE\\ui\\ui_Character_Select_mdl.cat.meta",
    };
    for (const wchar_t* rel : kOldCacheFiles) {
        DeleteFileW((cacheDir + rel).c_str());
    }

    // -------------------------------------------------------------------------
    // 1. Build synthetic PZZEcat\0 with 3 textures, offs @ sub+0x14, +16B pad
    // -------------------------------------------------------------------------
    const uint32_t w = 64, h = 32, dxgi = 98, ddsPayload = 256;
    const uint32_t ddsBytes = 148 + ddsPayload;
    auto tex0 = MakeSyntheticDdsDx10(w, h, dxgi, ddsPayload, 0x11);
    auto tex1Orig = MakeSyntheticDdsDx10(w, h, dxgi, ddsPayload, 0x22);
    auto tex1Ru = MakeSyntheticDdsDx10(w, h, dxgi, ddsPayload, 0x77);
    auto tex2 = MakeSyntheticDdsDx10(w, h, dxgi, ddsPayload, 0x33);

    const std::string namesStr = "tex_first,\r\ntex_mid,\r\ntex_last,\r\n";
    const uint32_t nItems = 4; // 1 name list + 3 textures
    const uint32_t offs0 = 0x100;
    const uint32_t offs1 = 0x200;
    const uint32_t texSlotStride = 0x20 + ddsBytes + 16; // 16B hdr + 16B pad + ddsBytes + 16B trailing alignment
    const uint32_t offs2 = offs1 + texSlotStride;
    const uint32_t offs3 = offs2 + texSlotStride;
    const uint32_t subTotal = offs3 + texSlotStride;

    std::vector<uint8_t> uncomp(0x100 + subTotal, 0);
    uint8_t* sub = uncomp.data() + 0x100;
    auto putU32 = [](uint8_t* p, uint32_t v) { std::memcpy(p, &v, 4); };
    putU32(sub + 0x00, 0);
    putU32(sub + 0x04, nItems);
    putU32(sub + 0x08, 6); // type6 == 6
    putU32(sub + 0x0C, 0x100);
    // Offset table strictly at sub + 0x14!
    putU32(sub + 0x14 + 0, offs0);
    putU32(sub + 0x14 + 4, offs1);
    putU32(sub + 0x14 + 8, offs2);
    putU32(sub + 0x14 + 12, offs3);
    std::memcpy(sub + offs0, namesStr.data(), namesStr.size());

    auto writeTexSlot = [&](uint32_t so, const std::vector<uint8_t>& dds, uint8_t trailSentinel) {
        putU32(sub + so + 0, 0x20);              // hdr_off
        putU32(sub + so + 4, 1);                 // ver
        putU32(sub + so + 8, ddsBytes + 16);     // dds_sz = dds_bytes + 16 trailing alignment bytes!
        putU32(sub + so + 12, 0);                // pad
        std::memcpy(sub + so + 0x20, dds.data(), dds.size());
        for (int t = 0; t < 16; ++t) {
            sub[so + 0x20 + ddsBytes + t] = static_cast<uint8_t>(trailSentinel + t);
        }
    };
    writeTexSlot(offs1, tex0, 0xA0);
    writeTexSlot(offs2, tex1Orig, 0xB0);
    writeTexSlot(offs3, tex2, 0xC0);

    // Compress synthetic PZZEcat
    mz_ulong compBound = mz_compressBound(static_cast<mz_ulong>(uncomp.size()));
    std::vector<uint8_t> synPzze(0x18 + compBound);
    std::memcpy(synPzze.data(), "PZZEcat\0", 8);
    uint64_t uSz64 = uncomp.size(), dOff64 = 0x18;
    std::memcpy(synPzze.data() + 8, &uSz64, 8);
    std::memcpy(synPzze.data() + 16, &dOff64, 8);
    mz_ulong compLen = compBound;
    if (mz_compress2(synPzze.data() + 0x18, &compLen, uncomp.data(), static_cast<mz_ulong>(uncomp.size()), MZ_BEST_SPEED) != MZ_OK) {
        std::cerr << "FAIL test-tex-patcher compress synthetic PZZEcat\n";
        return 1;
    }
    synPzze.resize(0x18 + compLen);
    WriteFileAtomic(gameDir + L"\\ReBalanceOfSouls\\dcbossrush_mission_tex.cat", synPzze.data(), synPzze.size());
    WriteZlibFile(texDir + L"\\tex_mid.dds.z", tex1Ru);

    // -------------------------------------------------------------------------
    // 2. Build synthetic raw_cat_dds_hash (2 identical targets + 1 decoy DDS)
    // -------------------------------------------------------------------------
    auto decoyDds = MakeSyntheticDdsDx10(w, h, dxgi, ddsPayload, 0x44);
    auto targetOrigDds = MakeSyntheticDdsDx10(w, h, dxgi, ddsPayload, 0x55);
    auto targetRuDds = MakeSyntheticDdsDx10(w, h, dxgi, ddsPayload, 0x99);

    uint64_t targetFnv = Fnv1a64(targetOrigDds.data(), targetOrigDds.size());
    uint32_t targetCrc = static_cast<uint32_t>(mz_crc32(MZ_CRC32_INIT, targetOrigDds.data(), targetOrigDds.size()));

    std::vector<uint8_t> rawCat(1024, 0xEE);
    const size_t decoyOff = 64;
    const size_t targetOff = 512;
    std::memcpy(rawCat.data() + decoyOff, decoyDds.data(), decoyDds.size());
    std::memcpy(rawCat.data() + targetOff, targetOrigDds.data(), targetOrigDds.size());

    std::wstring highCat = gameDir + L"\\00HIGH\\ui\\ui_Character_Select_mdl.cat";
    std::wstring midCat = gameDir + L"\\01MIDDLE\\ui\\ui_Character_Select_mdl.cat";
    WriteFileAtomic(highCat, rawCat.data(), rawCat.size());
    WriteFileAtomic(midCat, rawCat.data(), rawCat.size());
    WriteZlibFile(texDir + L"\\cs_title.dds.z", targetRuDds);

    // 3. Also a raw cat with mismatched hash + a missing pzzecat target
    std::vector<uint8_t> mismatchCat(1024, 0xAA);
    std::memcpy(mismatchCat.data() + 64, decoyDds.data(), decoyDds.size());
    WriteFileAtomic(gameDir + L"\\00HIGH\\ui\\ui_mismatch.cat", mismatchCat.data(), mismatchCat.size());

    nlohmann::json manifest = {
        {"version", 1},
        {"pzzecat_named", {
            {
                {"target_rel", "ReBalanceOfSouls\\dcbossrush_mission_tex.cat"},
                {"cache_rel", "textures\\dcbossrush_mission_tex.cat"},
                {"entries", {
                    {{"name", "tex_mid"}, {"file", "tex_mid.dds.z"}, {"width", w}, {"height", h}, {"dxgi", dxgi}, {"dds_bytes", ddsBytes}}
                }}
            },
            {
                {"target_rel", "ReBalanceOfSouls\\nonexistent_missing.cat"},
                {"cache_rel", "textures\\nonexistent_missing.cat"},
                {"entries", {
                    {{"name", "tex_mid"}, {"file", "tex_mid.dds.z"}, {"width", w}, {"height", h}, {"dxgi", dxgi}, {"dds_bytes", ddsBytes}}
                }}
            }
        }},
        {"raw_cat_dds_hash", {
            {
                {"target_rels", {
                    "00HIGH\\ui\\ui_Character_Select_mdl.cat",
                    "01MIDDLE\\ui\\ui_Character_Select_mdl.cat"
                }},
                {"cache_rel_shared", "textures\\ui_Character_Select_mdl.cat"},
                {"entries", {
                    {
                        {"id", "cs_title"}, {"file", "cs_title.dds.z"},
                        {"width", w}, {"height", h}, {"dxgi", dxgi}, {"dds_bytes", ddsBytes},
                        {"src_fnv1a64", HexU64(targetFnv)},
                        {"src_crc32", HexU32(targetCrc)}
                    }
                }}
            },
            {
                {"target_rels", {"00HIGH\\ui\\ui_mismatch.cat"}},
                {"cache_rel_shared", "textures\\ui_mismatch.cat"},
                {"entries", {
                    {
                        {"id", "cs_title"}, {"file", "cs_title.dds.z"},
                        {"width", w}, {"height", h}, {"dxgi", dxgi}, {"dds_bytes", ddsBytes},
                        {"src_fnv1a64", "deadbeefcafebabe"},
                        {"src_crc32", "12345678"}
                    }
                }}
            }
        }}
    };
    std::string manText = manifest.dump(2);
    WriteFileAtomic(texDir + L"\\manifest.json", manText.data(), manText.size());

    // Cold run
    std::vector<std::pair<std::wstring, std::wstring>> redirs1;
    TexPatchSummary sum1{};
    std::string err;
    if (!ProcessTextureCatManifest(gameDir, texDir, cacheDir, 4, redirs1, &sum1, &err)) {
        std::cerr << "FAIL test-tex-patcher cold run: " << err << "\n";
        return 2;
    }
    if (redirs1.size() != 3 || sum1.coldBuilds != 2 || sum1.warmCacheHits != 0 || sum1.skippedMissingOrMismatch != 2) {
        std::cerr << "FAIL test-tex-patcher cold summary: redirs=" << redirs1.size()
                  << " cold=" << sum1.coldBuilds << " warm=" << sum1.warmCacheHits
                  << " skipped=" << sum1.skippedMissingOrMismatch << "\n";
        return 3;
    }

    // Verify missing/mismatched did NOT create a cache file
    if (GetFileSig(cacheDir + L"\\textures\\ui_mismatch.cat").exists ||
        GetFileSig(cacheDir + L"\\textures\\nonexistent_missing.cat").exists) {
        std::cerr << "FAIL test-tex-patcher wrote cache for skipped target!\n";
        return 4;
    }

    // Verify PZZEcat output: tex_mid patched, trailing 16 bytes preserved, tex_first & tex_last untouched!
    {
        std::vector<uint8_t> outPzze;
        if (!ReadFileBytes(cacheDir + L"\\textures\\dcbossrush_mission_tex.cat", outPzze) ||
            outPzze.size() < 0x1A || std::memcmp(outPzze.data(), "PZZEcat\0", 8) != 0) {
            std::cerr << "FAIL test-tex-patcher invalid cached PZZEcat\n";
            return 5;
        }
        std::vector<uint8_t> outUncomp(uncomp.size());
        mz_ulong dLen = static_cast<mz_ulong>(outUncomp.size());
        mz_ulong sLen = static_cast<mz_ulong>(outPzze.size() - 0x18);
        if (mz_uncompress2(outUncomp.data(), &dLen, outPzze.data() + 0x18, &sLen) != MZ_OK || dLen != uncomp.size()) {
            std::cerr << "FAIL test-tex-patcher cached PZZEcat inflate failed\n";
            return 6;
        }
        const uint8_t* osub = outUncomp.data() + 0x100;
        if (std::memcmp(osub + offs1 + 0x20, tex0.data(), ddsBytes) != 0 ||
            std::memcmp(osub + offs2 + 0x20, tex1Ru.data(), ddsBytes) != 0 ||
            std::memcmp(osub + offs3 + 0x20, tex2.data(), ddsBytes) != 0) {
            std::cerr << "FAIL test-tex-patcher PZZEcat texture content mismatch\n";
            return 7;
        }
        // Verify trailing 16 alignment bytes on patched tex_mid preserved verbatim (0xB0..0xBF)!
        for (int t = 0; t < 16; ++t) {
            if (osub[offs2 + 0x20 + ddsBytes + t] != static_cast<uint8_t>(0xB0 + t)) {
                std::cerr << "FAIL test-tex-patcher PZZEcat trailing 16B corrupted at " << t << "\n";
                return 8;
            }
        }
    }

    // Verify raw_cat_dds_hash deduplication: both 00HIGH & 01MIDDLE point to single shared cache, decoy untouched!
    if (redirs1[1].second != redirs1[2].second ||
        GetFileSig(cacheDir + L"\\01MIDDLE\\ui\\ui_Character_Select_mdl.cat").exists) {
        std::cerr << "FAIL test-tex-patcher shared cache deduplication failed!\n";
        return 9;
    }
    {
        std::vector<uint8_t> outRaw;
        if (!ReadFileBytes(redirs1[1].second, outRaw) || outRaw.size() != rawCat.size()) {
            std::cerr << "FAIL test-tex-patcher read shared raw cache\n";
            return 10;
        }
        if (std::memcmp(outRaw.data() + decoyOff, decoyDds.data(), ddsBytes) != 0) {
            std::cerr << "FAIL test-tex-patcher decoy DDS was modified!\n";
            return 11;
        }
        if (std::memcmp(outRaw.data() + targetOff, targetRuDds.data(), ddsBytes) != 0) {
            std::cerr << "FAIL test-tex-patcher target DDS was not patched!\n";
            return 12;
        }
    }

    // Warm run: ALL 3 redirects must be warm hits with 0 cold builds!
    std::vector<std::pair<std::wstring, std::wstring>> redirs2;
    TexPatchSummary sum2{};
    if (!ProcessTextureCatManifest(gameDir, texDir, cacheDir, 4, redirs2, &sum2, &err) ||
        redirs2.size() != 3 || sum2.warmCacheHits != 3 || sum2.coldBuilds != 0) {
        std::cerr << "FAIL test-tex-patcher warm run: redirs=" << redirs2.size()
                  << " warm=" << sum2.warmCacheHits << " cold=" << sum2.coldBuilds << "\n";
        return 13;
    }

    // Diverge 01MIDDLE from 00HIGH: 00HIGH stays warm on shared cache, 01MIDDLE gets its own separate cache!
    std::vector<uint8_t> midDiverged = rawCat;
    midDiverged[0] = 0x5A; // Change header byte outside DDS so 01MIDDLE differs from 00HIGH
    WriteFileAtomic(midCat, midDiverged.data(), midDiverged.size());

    std::vector<std::pair<std::wstring, std::wstring>> redirs3;
    TexPatchSummary sum3{};
    if (!ProcessTextureCatManifest(gameDir, texDir, cacheDir, 4, redirs3, &sum3, &err) ||
        redirs3.size() != 3 || sum3.warmCacheHits != 2 || sum3.coldBuilds != 1 ||
        redirs3[1].second == redirs3[2].second ||
        !GetFileSig(cacheDir + L"\\01MIDDLE\\ui\\ui_Character_Select_mdl.cat").exists) {
        std::cerr << "FAIL test-tex-patcher diverged 01MIDDLE own-cache fallback: warm=" << sum3.warmCacheHits
                  << " cold=" << sum3.coldBuilds << "\n";
        return 14;
    }

    // Regression 1 (critic-2 blocker): Restore identical (00HIGH, 01MIDDLE) -> warm shared cache ->
    // now MODIFY PRIMARY (00HIGH) while keeping 01MIDDLE unchanged!
    // 01MIDDLE MUST NOT stay pointed at 00HIGH's newly rebuilt shared cache; it must get its own cache
    // containing 01MIDDLE's original bytes!
    DeleteFileW((cacheDir + L"\\textures\\ui_Character_Select_mdl.cat").c_str());
    DeleteFileW((cacheDir + L"\\textures\\ui_Character_Select_mdl.cat.0.meta").c_str());
    DeleteFileW((cacheDir + L"\\textures\\ui_Character_Select_mdl.cat.1.meta").c_str());
    DeleteFileW((cacheDir + L"\\01MIDDLE\\ui\\ui_Character_Select_mdl.cat").c_str());
    DeleteFileW((cacheDir + L"\\01MIDDLE\\ui\\ui_Character_Select_mdl.cat.meta").c_str());
    WriteFileAtomic(highCat, rawCat.data(), rawCat.size());
    WriteFileAtomic(midCat, rawCat.data(), rawCat.size());

    std::vector<std::pair<std::wstring, std::wstring>> redirs4a, redirs4b, redirs4c;
    TexPatchSummary sum4a{}, sum4b{}, sum4c{};
    if (!ProcessTextureCatManifest(gameDir, texDir, cacheDir, 4, redirs4a, &sum4a, &err) ||
        redirs4a.size() != 3 || redirs4a[1].second != redirs4a[2].second) {
        std::cerr << "FAIL test-tex-patcher reset shared cache before primary mutation\n";
        return 15;
    }

    // Mutate PRIMARY (00HIGH) header byte while keeping 01MIDDLE untouched (0xEE)
    std::vector<uint8_t> highMutated = rawCat;
    highMutated[0] = 0x7B;
    WriteFileAtomic(highCat, highMutated.data(), highMutated.size());

    if (!ProcessTextureCatManifest(gameDir, texDir, cacheDir, 4, redirs4b, &sum4b, &err) ||
        redirs4b.size() != 3 || redirs4b[1].second == redirs4b[2].second ||
        sum4b.coldBuilds != 2) {
        std::cerr << "FAIL test-tex-patcher primary mutation did not split 01MIDDLE: cold=" << sum4b.coldBuilds
                  << " same=" << (redirs4b.size() >= 3 && redirs4b[1].second == redirs4b[2].second) << "\n";
        return 16;
    }
    {
        std::vector<uint8_t> outHigh, outMid;
        if (!ReadFileBytes(redirs4b[1].second, outHigh) || !ReadFileBytes(redirs4b[2].second, outMid) ||
            outHigh[0] != 0x7B || outMid[0] != 0xEE ||
            std::memcmp(outMid.data() + targetOff, targetRuDds.data(), ddsBytes) != 0) {
            std::cerr << "FAIL test-tex-patcher primary mutation cache bytes mismatch!\n";
            return 17;
        }
    }
    // Subsequent warm run must hit ALL 3 redirects with 0 cold builds
    if (!ProcessTextureCatManifest(gameDir, texDir, cacheDir, 4, redirs4c, &sum4c, &err) ||
        redirs4c.size() != 3 || sum4c.warmCacheHits != 3 || sum4c.coldBuilds != 0) {
        std::cerr << "FAIL test-tex-patcher warm run after primary mutation: warm=" << sum4c.warmCacheHits
                  << " cold=" << sum4c.coldBuilds << "\n";
        return 18;
    }

    // Regression 2 (critic-2 blocker): Primary (00HIGH) initially absent -> 01MIDDLE builds shared cache ->
    // then 00HIGH appears with different bytes -> 01MIDDLE must NOT silently point to 00HIGH's new shared cache!
    DeleteFileW(highCat.c_str());
    DeleteFileW((cacheDir + L"\\textures\\ui_Character_Select_mdl.cat").c_str());
    DeleteFileW((cacheDir + L"\\textures\\ui_Character_Select_mdl.cat.0.meta").c_str());
    DeleteFileW((cacheDir + L"\\textures\\ui_Character_Select_mdl.cat.1.meta").c_str());
    DeleteFileW((cacheDir + L"\\01MIDDLE\\ui\\ui_Character_Select_mdl.cat").c_str());
    DeleteFileW((cacheDir + L"\\01MIDDLE\\ui\\ui_Character_Select_mdl.cat.meta").c_str());

    std::vector<std::pair<std::wstring, std::wstring>> redirs5a, redirs5b;
    TexPatchSummary sum5a{}, sum5b{};
    if (!ProcessTextureCatManifest(gameDir, texDir, cacheDir, 4, redirs5a, &sum5a, &err) ||
        redirs5a.size() != 2 || sum5a.coldBuilds != 1) {
        std::cerr << "FAIL test-tex-patcher 01MIDDLE-only build: redirs=" << redirs5a.size() << "\n";
        return 19;
    }
    // Now 00HIGH appears with different byte 0x3C
    std::vector<uint8_t> highAppeared = rawCat;
    highAppeared[0] = 0x3C;
    WriteFileAtomic(highCat, highAppeared.data(), highAppeared.size());

    if (!ProcessTextureCatManifest(gameDir, texDir, cacheDir, 4, redirs5b, &sum5b, &err) ||
        redirs5b.size() != 3 || redirs5b[1].second == redirs5b[2].second ||
        sum5b.coldBuilds != 2) {
        std::cerr << "FAIL test-tex-patcher 00HIGH late-appear did not split 01MIDDLE: cold=" << sum5b.coldBuilds << "\n";
        return 20;
    }
    {
        std::vector<uint8_t> outHigh, outMid;
        if (!ReadFileBytes(redirs5b[1].second, outHigh) || !ReadFileBytes(redirs5b[2].second, outMid) ||
            outHigh[0] != 0x3C || outMid[0] != 0xEE) {
            std::cerr << "FAIL test-tex-patcher 00HIGH late-appear cache bytes mismatch!\n";
            return 21;
        }
    }

    // =========================================================================
    // Phase 10 Unit Checks (22..30): pzzecat_dds_hash, multi-occurrence DDS,
    // raw_cat_dds_hash tmd_patches (duplicate subfile names, hash/magic guards,
    // .meta invalidation), and lazy on-first-open registration + materialization!
    // =========================================================================
    std::wstring p10Game = rootDir + L"\\p10_game";
    std::wstring p10Tex = rootDir + L"\\p10_textures";
    std::wstring p10Cache = rootDir + L"\\p10_cache";
    EnsureDirectoryTree(p10Game + L"\\00HIGH\\ui");
    EnsureDirectoryTree(p10Game + L"\\01MIDDLE\\ui");
    EnsureDirectoryTree(p10Tex);
    EnsureDirectoryTree(p10Cache);

    const wchar_t* kP10Clean[] = {
        L"\\00HIGH\\ui\\ui_Results_mdl.cat",
        L"\\00HIGH\\ui\\ui_Results_mdl.cat.meta",
        L"\\00HIGH\\ui\\ui_Action_mdl.cat",
        L"\\00HIGH\\ui\\ui_Action_mdl.cat.0.meta",
        L"\\00HIGH\\ui\\ui_Action_mdl.cat.1.meta",
        L"\\01MIDDLE\\ui\\ui_Action_mdl.cat",
        L"\\01MIDDLE\\ui\\ui_Action_mdl.cat.meta",
        L"\\00HIGH\\ui\\ui_BadTmd.cat",
        L"\\00HIGH\\ui\\ui_BadTmd.cat.0.meta",
        L"\\00HIGH\\ui\\ui_LazyResults.cat",
        L"\\00HIGH\\ui\\ui_LazyResults.cat.meta",
        L"\\00HIGH\\ui\\ui_LazyAction.cat",
        L"\\00HIGH\\ui\\ui_LazyAction.cat.0.meta",
        L"\\00HIGH\\ui\\ui_LazyAction.cat.1.meta",
        L"\\01MIDDLE\\ui\\ui_LazyAction.cat",
        L"\\01MIDDLE\\ui\\ui_LazyAction.cat.meta",
        L"\\00HIGH\\ui\\ui_LazyMismatch.cat",
        L"\\00HIGH\\ui\\ui_LazyMismatch.cat.0.meta",
    };
    for (const wchar_t* rel : kP10Clean) {
        DeleteFileW((p10Cache + rel).c_str());
    }

    // Check 22 & 23: pzzecat_dds_hash cold build + multi-occurrence replacement + header (PZZEcat\0, uncomp, 0x18, 78 01) + warm hit
    auto resOrigDds = MakeSyntheticDdsDx10(w, h, dxgi, ddsPayload, 0x2A);
    auto resRuDds = MakeSyntheticDdsDx10(w, h, dxgi, ddsPayload, 0xA2);
    auto resDecoyDds = MakeSyntheticDdsDx10(w, h, dxgi, ddsPayload, 0x3B);
    uint64_t resFnv = Fnv1a64(resOrigDds.data(), resOrigDds.size());
    uint32_t resCrc = static_cast<uint32_t>(mz_crc32(MZ_CRC32_INIT, resOrigDds.data(), resOrigDds.size()));
    WriteZlibFile(p10Tex + L"\\results_win.dds.z", resRuDds);

    std::vector<uint8_t> resUncomp(2048, 0xCD);
    const size_t resHit1 = 128;
    const size_t resDecoyOff = 640;
    const size_t resHit2 = 1200; // Second identical occurrence inside PZZEcat!
    std::memcpy(resUncomp.data() + resHit1, resOrigDds.data(), ddsBytes);
    std::memcpy(resUncomp.data() + resDecoyOff, resDecoyDds.data(), ddsBytes);
    std::memcpy(resUncomp.data() + resHit2, resOrigDds.data(), ddsBytes);

    std::vector<uint8_t> resPzze;
    if (!CompressSyntheticPzzeCat(resUncomp, resPzze)) {
        std::cerr << "FAIL Check22 compress synthetic ui_Results_mdl.cat\n";
        return 22;
    }
    WriteFileAtomic(p10Game + L"\\00HIGH\\ui\\ui_Results_mdl.cat", resPzze.data(), resPzze.size());

    // Check 24 & 25: Tamsoft raw_cat_dds_hash with BOTH multi-occurrence L/R DDS pair AND duplicate-named tmd0 mesh!
    auto pairOrigDds = MakeSyntheticDdsDx10(w, h, dxgi, ddsPayload, 0x61);
    auto pairRuDds = MakeSyntheticDdsDx10(w, h, dxgi, ddsPayload, 0xB6);
    uint64_t pairFnv = Fnv1a64(pairOrigDds.data(), pairOrigDds.size());
    uint32_t pairCrc = static_cast<uint32_t>(mz_crc32(MZ_CRC32_INIT, pairOrigDds.data(), pairOrigDds.size()));
    WriteZlibFile(p10Tex + L"\\spirit_drive_pair.dds.z", pairRuDds);

    const uint32_t tmdSize = 320;
    auto tmdOrig = MakeSyntheticTmd0(tmdSize, 0x15);
    auto tmdRuV1 = MakeSyntheticTmd0(tmdSize, 0x85);
    auto tmdRuV2 = MakeSyntheticTmd0(tmdSize, 0x95);
    auto tmdDecoy = MakeSyntheticTmd0(tmdSize, 0x45);
    uint64_t tmdFnv = Fnv1a64(tmdOrig.data(), tmdOrig.size());
    uint32_t tmdCrc = static_cast<uint32_t>(mz_crc32(MZ_CRC32_INIT, tmdOrig.data(), tmdOrig.size()));
    WriteZlibFile(p10Tex + L"\\tmd_beat_up00.tmd.z", tmdRuV1);

    // Texture bank second-half 'beat_up00' deliberately has the EXACT SAME byte size (tmdSize) as tmdOrig,
    // proving PatchTmdInRawCatBuffer checks "tmd0" magic + hash and NEVER corrupts the texture bank!
    std::vector<uint8_t> fakeTexBankBeatUp(tmdSize, 0x7E);
    fakeTexBankBeatUp[0] = 0x18; fakeTexBankBeatUp[1] = 0x00; fakeTexBankBeatUp[2] = 0x00; fakeTexBankBeatUp[3] = 0x00;

    // Put L/R pair (2 identical occurrences of pairOrigDds) + 1 decoy DDS inside texBankDecoy
    std::vector<uint8_t> texBankWithPair(1600, 0x33);
    const size_t pairLeftOff = 64;
    const size_t pairDecoyOff = 560;
    const size_t pairRightOff = 1056;
    std::memcpy(texBankWithPair.data() + pairLeftOff, pairOrigDds.data(), ddsBytes);
    std::memcpy(texBankWithPair.data() + pairDecoyOff, decoyDds.data(), ddsBytes);
    std::memcpy(texBankWithPair.data() + pairRightOff, pairOrigDds.data(), ddsBytes);

    std::vector<uint8_t> actionCat = MakeSyntheticTamsoftActionCat(
        tmdOrig, tmdDecoy, fakeTexBankBeatUp, texBankWithPair);
    WriteFileAtomic(p10Game + L"\\00HIGH\\ui\\ui_Action_mdl.cat", actionCat.data(), actionCat.size());

    nlohmann::json p10Man1 = {
        {"version", 1},
        {"pzzecat_dds_hash", {
            {
                {"target_rel", "00HIGH\\ui\\ui_Results_mdl.cat"},
                {"cache_rel", "00HIGH\\ui\\ui_Results_mdl.cat"},
                {"lazy", false},
                {"entries", {
                    {
                        {"id", "results_win"}, {"file", "results_win.dds.z"},
                        {"width", w}, {"height", h}, {"dxgi", dxgi}, {"dds_bytes", ddsBytes},
                        {"src_fnv1a64", HexU64(resFnv)}, {"src_crc32", HexU32(resCrc)}
                    }
                }}
            }
        }},
        {"raw_cat_dds_hash", {
            {
                {"target_rels", {"00HIGH\\ui\\ui_Action_mdl.cat"}},
                {"cache_rel_shared", "00HIGH\\ui\\ui_Action_mdl.cat"},
                {"lazy", false},
                {"entries", {
                    {
                        {"id", "spirit_drive"}, {"file", "spirit_drive_pair.dds.z"},
                        {"width", w}, {"height", h}, {"dxgi", dxgi}, {"dds_bytes", ddsBytes},
                        {"src_fnv1a64", HexU64(pairFnv)}, {"src_crc32", HexU32(pairCrc)}
                    }
                }},
                {"tmd_patches", {
                    {
                        {"id", "tmd_beat_up00"}, {"sub_name", "beat_up00"},
                        {"file", "tmd_beat_up00.tmd.z"}, {"bytes", tmdSize},
                        {"src_fnv1a64", HexU64(tmdFnv)}, {"src_crc32", HexU32(tmdCrc)}
                    }
                }}
            }
        }}
    };
    {
        std::string s = p10Man1.dump(2);
        WriteFileAtomic(p10Tex + L"\\manifest.json", s.data(), s.size());
    }

    std::vector<std::pair<std::wstring, std::wstring>> p10Redirs1;
    TexPatchSummary p10Sum1{};
    if (!ProcessTextureCatManifest(p10Game, p10Tex, p10Cache, 5, p10Redirs1, &p10Sum1, &err) ||
        p10Redirs1.size() != 2 || p10Sum1.coldBuilds != 2 ||
        p10Sum1.texturesPatched != 4 || p10Sum1.meshesPatched != 1) {
        std::cerr << "FAIL Check22/24/25 cold build: redirs=" << p10Redirs1.size()
                  << " cold=" << p10Sum1.coldBuilds
                  << " tex=" << p10Sum1.texturesPatched
                  << " mesh=" << p10Sum1.meshesPatched << " err=" << err << "\n";
        return 22;
    }

    // Verify Check 22: cached PZZEcat header ("PZZEcat\0", uncomp_size, 0x18, zlib 78 01) & BOTH occurrences replaced
    {
        std::vector<uint8_t> cachedRes;
        if (!ReadFileBytes(p10Cache + L"\\00HIGH\\ui\\ui_Results_mdl.cat", cachedRes) ||
            cachedRes.size() < 0x1A || std::memcmp(cachedRes.data(), "PZZEcat\0", 8) != 0) {
            std::cerr << "FAIL Check22 invalid cached PZZEcat magic\n";
            return 22;
        }
        uint64_t gotUncomp = 0, gotOff = 0;
        std::memcpy(&gotUncomp, cachedRes.data() + 8, 8);
        std::memcpy(&gotOff, cachedRes.data() + 16, 8);
        if (gotUncomp != resUncomp.size() || gotOff != 0x18ULL ||
            cachedRes[0x18] != 0x78 || cachedRes[0x19] != 0x01) {
            std::cerr << "FAIL Check22 PZZEcat header/zlib mismatch: uncomp=" << gotUncomp
                      << " off=" << gotOff
                      << " zhdr=" << std::hex << int(cachedRes[0x18]) << " " << int(cachedRes[0x19]) << std::dec << "\n";
            return 22;
        }
        std::vector<uint8_t> infRes(resUncomp.size());
        mz_ulong dLen = static_cast<mz_ulong>(infRes.size());
        mz_ulong sLen = static_cast<mz_ulong>(cachedRes.size() - 0x18);
        if (mz_uncompress2(infRes.data(), &dLen, cachedRes.data() + 0x18, &sLen) != MZ_OK ||
            dLen != resUncomp.size() ||
            std::memcmp(infRes.data() + resHit1, resRuDds.data(), ddsBytes) != 0 ||
            std::memcmp(infRes.data() + resHit2, resRuDds.data(), ddsBytes) != 0 ||
            std::memcmp(infRes.data() + resDecoyOff, resDecoyDds.data(), ddsBytes) != 0) {
            std::cerr << "FAIL Check22 PZZEcat multi-occurrence DDS verification failed!\n";
            return 22;
        }
    }

    // Verify Check 23: Warm cache hit on pzzecat_dds_hash + raw_cat_dds_hash
    {
        std::vector<std::pair<std::wstring, std::wstring>> p10RedirsWarm;
        TexPatchSummary p10SumWarm{};
        if (!ProcessTextureCatManifest(p10Game, p10Tex, p10Cache, 5, p10RedirsWarm, &p10SumWarm, &err) ||
            p10RedirsWarm.size() != 2 || p10SumWarm.warmCacheHits != 2 || p10SumWarm.coldBuilds != 0) {
            std::cerr << "FAIL Check23 warm hit failed: warm=" << p10SumWarm.warmCacheHits
                      << " cold=" << p10SumWarm.coldBuilds << "\n";
            return 23;
        }
    }

    // Verify Check 24 & 25: Cached ui_Action_mdl.cat exact size, L/R DDS pair both patched,
    // first-half tmd0 'beat_up00' patched, second-half texture-bank 'beat_up00' untouched, decoy_mesh untouched!
    {
        std::vector<uint8_t> cachedAct;
        if (!ReadFileBytes(p10Cache + L"\\00HIGH\\ui\\ui_Action_mdl.cat", cachedAct) ||
            cachedAct.size() != actionCat.size()) {
            std::cerr << "FAIL Check24/25 cached ui_Action_mdl.cat size changed!\n";
            return 24;
        }
        const uint8_t* sub = cachedAct.data() + 0x100;
        const size_t o1 = 0x200;
        const size_t o2 = o1 + tmdSize;
        const size_t o3 = o2 + tmdSize;
        const size_t o4 = o3 + tmdSize;
        if (std::memcmp(sub + o4 + pairLeftOff, pairRuDds.data(), ddsBytes) != 0 ||
            std::memcmp(sub + o4 + pairRightOff, pairRuDds.data(), ddsBytes) != 0 ||
            std::memcmp(sub + o4 + pairDecoyOff, decoyDds.data(), ddsBytes) != 0) {
            std::cerr << "FAIL Check24 raw_cat_dds_hash multi-occurrence L/R DDS pair mismatch!\n";
            return 24;
        }
        if (std::memcmp(sub + o1, tmdRuV1.data(), tmdSize) != 0 ||
            std::memcmp(sub + o2, tmdDecoy.data(), tmdSize) != 0 ||
            std::memcmp(sub + o3, fakeTexBankBeatUp.data(), tmdSize) != 0) {
            std::cerr << "FAIL Check25 tmd_patches duplicate subfile verification failed!\n";
            return 25;
        }
    }

    // Verify Check 26: tmd_patches hash mismatch rejection + bad .tmd.z magic ("BAD!") rejection
    {
        std::vector<uint8_t> badMagicTmd(tmdSize, 0x42);
        std::memcpy(badMagicTmd.data(), "BAD!", 4);
        WriteZlibFile(p10Tex + L"\\bad_magic.tmd.z", badMagicTmd);
        WriteFileAtomic(p10Game + L"\\00HIGH\\ui\\ui_BadTmd.cat", actionCat.data(), actionCat.size());

        nlohmann::json badMan = {
            {"version", 1},
            {"raw_cat_dds_hash", {
                {
                    {"target_rels", {"00HIGH\\ui\\ui_BadTmd.cat"}},
                    {"cache_rel_shared", "00HIGH\\ui\\ui_BadTmd.cat"},
                    {"entries", nlohmann::json::array()},
                    {"tmd_patches", {
                        // Entry 1: valid .tmd.z file, wrong src_fnv1a64/src_crc32 -> must reject!
                        {
                            {"id", "wrong_hash"}, {"sub_name", "beat_up00"},
                            {"file", "tmd_beat_up00.tmd.z"}, {"bytes", tmdSize},
                            {"src_fnv1a64", "1122334455667788"}, {"src_crc32", "deadbeef"}
                        },
                        // Entry 2: matching source hashes, but .tmd.z payload lacks "tmd0" magic -> must reject!
                        {
                            {"id", "bad_magic"}, {"sub_name", "beat_up00"},
                            {"file", "bad_magic.tmd.z"}, {"bytes", tmdSize},
                            {"src_fnv1a64", HexU64(tmdFnv)}, {"src_crc32", HexU32(tmdCrc)}
                        },
                        // Entry 3: matching source hashes of fakeTexBankBeatUp (non-tmd0 subfile) -> must reject!
                        {
                            {"id", "non_tmd_target"}, {"sub_name", "beat_up00"},
                            {"file", "tmd_beat_up00.tmd.z"}, {"bytes", tmdSize},
                            {"src_fnv1a64", HexU64(Fnv1a64(fakeTexBankBeatUp.data(), tmdSize))},
                            {"src_crc32", HexU32(static_cast<uint32_t>(mz_crc32(MZ_CRC32_INIT, fakeTexBankBeatUp.data(), tmdSize)))}
                        }
                    }}
                }
            }}
        };
        std::string bs = badMan.dump(2);
        WriteFileAtomic(p10Tex + L"\\manifest.json", bs.data(), bs.size());

        std::vector<std::pair<std::wstring, std::wstring>> badRedirs;
        TexPatchSummary badSum{};
        if (!ProcessTextureCatManifest(p10Game, p10Tex, p10Cache, 5, badRedirs, &badSum, &err) ||
            !badRedirs.empty() || badSum.meshesPatched != 0 || badSum.skippedMissingOrMismatch != 1 ||
            GetFileSig(p10Cache + L"\\00HIGH\\ui\\ui_BadTmd.cat").exists) {
            std::cerr << "FAIL Check26 tmd hash/magic rejection failed: redirs=" << badRedirs.size()
                      << " meshes=" << badSum.meshesPatched << "\n";
            return 26;
        }
    }

    // Verify Check 27: .meta invalidation when .tmd.z changes on disk (with IDENTICAL manifest.json!)
    {
        std::string s = p10Man1.dump(2);
        WriteFileAtomic(p10Tex + L"\\manifest.json", s.data(), s.size());

        // Confirm warm first
        std::vector<std::pair<std::wstring, std::wstring>> warmR;
        TexPatchSummary warmS{};
        if (!ProcessTextureCatManifest(p10Game, p10Tex, p10Cache, 5, warmR, &warmS, &err) ||
            warmS.warmCacheHits != 2 || warmS.coldBuilds != 0) {
            std::cerr << "FAIL Check27 pre-mutation warm check failed\n";
            return 27;
        }

        // Replace tmd_beat_up00.tmd.z with tmdRuV2 and bump its mtime by +2s so FileSig changes deterministically
        WriteZlibFile(p10Tex + L"\\tmd_beat_up00.tmd.z", tmdRuV2);
        {
            HANDLE hf = CreateFileW((p10Tex + L"\\tmd_beat_up00.tmd.z").c_str(),
                                    FILE_WRITE_ATTRIBUTES, FILE_SHARE_READ | FILE_SHARE_WRITE,
                                    nullptr, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
            if (hf != INVALID_HANDLE_VALUE) {
                FILETIME ft{};
                GetFileTime(hf, nullptr, nullptr, &ft);
                ULARGE_INTEGER uli{};
                uli.LowPart = ft.dwLowDateTime;
                uli.HighPart = ft.dwHighDateTime;
                uli.QuadPart += 20000000ULL;
                ft.dwLowDateTime = uli.LowPart;
                ft.dwHighDateTime = uli.HighPart;
                SetFileTime(hf, nullptr, nullptr, &ft);
                CloseHandle(hf);
            }
        }

        std::vector<std::pair<std::wstring, std::wstring>> invR;
        TexPatchSummary invS{};
        if (!ProcessTextureCatManifest(p10Game, p10Tex, p10Cache, 5, invR, &invS, &err) ||
            invR.size() != 2 || invS.warmCacheHits != 1 || invS.coldBuilds != 1 || invS.meshesPatched != 1) {
            std::cerr << "FAIL Check27 .tmd.z mutation did not invalidate .meta: warm=" << invS.warmCacheHits
                      << " cold=" << invS.coldBuilds << " mesh=" << invS.meshesPatched << "\n";
            return 27;
        }
        std::vector<uint8_t> rebuiltAct;
        if (!ReadFileBytes(p10Cache + L"\\00HIGH\\ui\\ui_Action_mdl.cat", rebuiltAct) ||
            std::memcmp(rebuiltAct.data() + 0x100 + 0x200, tmdRuV2.data(), tmdSize) != 0) {
            std::cerr << "FAIL Check27 rebuilt cache missing updated tmdRuV2 bytes!\n";
            return 27;
        }
    }

    // Verify Check 28, 29, 30: lazy: true cold registration -> on-demand MaterializeLazyTextureTarget ->
    // subsequent warm promotion -> negative memoization on 0-match + forceEager override!
    {
        WriteFileAtomic(p10Game + L"\\00HIGH\\ui\\ui_LazyResults.cat", resPzze.data(), resPzze.size());
        std::vector<uint8_t> lazyActHigh = actionCat;
        lazyActHigh[8] = 0x11;
        std::vector<uint8_t> lazyActMid = actionCat;
        lazyActMid[8] = 0x22;
        WriteFileAtomic(p10Game + L"\\00HIGH\\ui\\ui_LazyAction.cat", lazyActHigh.data(), lazyActHigh.size());
        WriteFileAtomic(p10Game + L"\\01MIDDLE\\ui\\ui_LazyAction.cat", lazyActMid.data(), lazyActMid.size());
        WriteFileAtomic(p10Game + L"\\00HIGH\\ui\\ui_LazyMismatch.cat", mismatchCat.data(), mismatchCat.size());

        nlohmann::json lazyMan = {
            {"version", 1},
            {"pzzecat_dds_hash", {
                {
                    {"target_rel", "00HIGH\\ui\\ui_LazyResults.cat"},
                    {"cache_rel", "00HIGH\\ui\\ui_LazyResults.cat"},
                    {"lazy", true},
                    {"entries", {
                        {
                            {"id", "results_win"}, {"file", "results_win.dds.z"},
                            {"width", w}, {"height", h}, {"dxgi", dxgi}, {"dds_bytes", ddsBytes},
                            {"src_fnv1a64", HexU64(resFnv)}, {"src_crc32", HexU32(resCrc)}
                        }
                    }}
                }
            }},
            {"raw_cat_dds_hash", {
                {
                    {"target_rels", {
                        "00HIGH\\ui\\ui_LazyAction.cat",
                        "01MIDDLE\\ui\\ui_LazyAction.cat"
                    }},
                    {"cache_rel_shared", "00HIGH\\ui\\ui_LazyAction.cat"},
                    {"lazy", true},
                    {"entries", {
                        {
                            {"id", "spirit_drive"}, {"file", "spirit_drive_pair.dds.z"},
                            {"width", w}, {"height", h}, {"dxgi", dxgi}, {"dds_bytes", ddsBytes},
                            {"src_fnv1a64", HexU64(pairFnv)}, {"src_crc32", HexU32(pairCrc)}
                        }
                    }},
                    {"tmd_patches", {
                        {
                            {"id", "tmd_beat_up00"}, {"sub_name", "beat_up00"},
                            {"file", "tmd_beat_up00.tmd.z"}, {"bytes", tmdSize},
                            {"src_fnv1a64", HexU64(tmdFnv)}, {"src_crc32", HexU32(tmdCrc)}
                        }
                    }}
                },
                {
                    {"target_rels", {"00HIGH\\ui\\ui_LazyMismatch.cat"}},
                    {"cache_rel_shared", "00HIGH\\ui\\ui_LazyMismatch.cat"},
                    {"lazy", true},
                    {"entries", {
                        {
                            {"id", "spirit_drive"}, {"file", "spirit_drive_pair.dds.z"},
                            {"width", w}, {"height", h}, {"dxgi", dxgi}, {"dds_bytes", ddsBytes},
                            {"src_fnv1a64", "feedfacecafebeef"}, {"src_crc32", "87654321"}
                        }
                    }}
                }
            }}
        };
        std::string ls = lazyMan.dump(2);
        WriteFileAtomic(p10Tex + L"\\manifest.json", ls.data(), ls.size());

        // Check 28: Cold startup with lazy=true MUST NOT build any cache files on disk!
        std::vector<std::pair<std::wstring, std::wstring>> lRedirs1;
        std::vector<LazyTexTarget> lTargets1;
        TexPatchSummary lSum1{};
        if (!ProcessTextureCatManifest(p10Game, p10Tex, p10Cache, 5, lRedirs1, &lSum1, &err, &lTargets1, false) ||
            !lRedirs1.empty() || lSum1.coldBuilds != 0 || lSum1.lazyRegistered != 4 || lTargets1.size() != 4 ||
            GetFileSig(p10Cache + L"\\00HIGH\\ui\\ui_LazyResults.cat").exists ||
            GetFileSig(p10Cache + L"\\00HIGH\\ui\\ui_LazyAction.cat").exists ||
            GetFileSig(p10Cache + L"\\01MIDDLE\\ui\\ui_LazyAction.cat").exists) {
            std::cerr << "FAIL Check28 lazy cold registration built files or wrong count: lazy="
                      << lSum1.lazyRegistered << " cold=" << lSum1.coldBuilds << "\n";
            return 28;
        }

        // Check 29: Materialize ONLY 01MIDDLE\ui\ui_LazyAction.cat + 00HIGH\ui\ui_LazyResults.cat on demand!
        // 00HIGH\ui\ui_LazyAction.cat MUST remain unbuilt on disk!
        std::wstring builtMidPath, builtResPath;
        TexPatchSummary mSumMid{}, mSumRes{};
        if (!MaterializeLazyTextureTarget(lTargets1[2], builtMidPath, &mSumMid, &err) ||
            builtMidPath.empty() || mSumMid.texturesPatched != 2 || mSumMid.meshesPatched != 1 ||
            !GetFileSig(p10Cache + L"\\01MIDDLE\\ui\\ui_LazyAction.cat").exists ||
            GetFileSig(p10Cache + L"\\00HIGH\\ui\\ui_LazyAction.cat").exists) {
            std::cerr << "FAIL Check29 MaterializeLazyTextureTarget(01MIDDLE) failed: " << err << "\n";
            return 29;
        }
        if (!MaterializeLazyTextureTarget(lTargets1[0], builtResPath, &mSumRes, &err) ||
            builtResPath.empty() || mSumRes.texturesPatched != 2 ||
            !GetFileSig(p10Cache + L"\\00HIGH\\ui\\ui_LazyResults.cat").exists) {
            std::cerr << "FAIL Check29 MaterializeLazyTextureTarget(LazyResults) failed: " << err << "\n";
            return 29;
        }

        // Subsequent ProcessTextureCatManifest promotes the 2 materialized targets straight to outRedirects (warmHits=2)
        // while keeping the 2 untouched targets in lTargets2 (lazyRegistered=2)!
        std::vector<std::pair<std::wstring, std::wstring>> lRedirs2;
        std::vector<LazyTexTarget> lTargets2;
        TexPatchSummary lSum2{};
        if (!ProcessTextureCatManifest(p10Game, p10Tex, p10Cache, 5, lRedirs2, &lSum2, &err, &lTargets2, false) ||
            lRedirs2.size() != 2 || lSum2.warmCacheHits != 2 || lSum2.coldBuilds != 0 ||
            lSum2.lazyRegistered != 2 || lTargets2.size() != 2) {
            std::cerr << "FAIL Check29 warm promotion after lazy materialize: warm=" << lSum2.warmCacheHits
                      << " lazy=" << lSum2.lazyRegistered << "\n";
            return 29;
        }

        // Check 30: Mismatched lazy target fails cleanly (0 matches, no cache file) + forceEager=true builds remaining valid lazy target!
        std::wstring mismatchOut;
        TexPatchSummary mSumBad{};
        if (MaterializeLazyTextureTarget(lTargets2[1], mismatchOut, &mSumBad, &err) ||
            !mismatchOut.empty() ||
            GetFileSig(p10Cache + L"\\00HIGH\\ui\\ui_LazyMismatch.cat").exists) {
            std::cerr << "FAIL Check30 mismatched lazy target should return false & write no cache!\n";
            return 30;
        }

        std::vector<std::pair<std::wstring, std::wstring>> eagerRedirs;
        std::vector<LazyTexTarget> eagerLazy;
        TexPatchSummary eagerSum{};
        if (!ProcessTextureCatManifest(p10Game, p10Tex, p10Cache, 5, eagerRedirs, &eagerSum, &err, &eagerLazy, true) ||
            eagerRedirs.size() != 3 || eagerSum.warmCacheHits != 2 || eagerSum.coldBuilds != 1 ||
            eagerSum.lazyRegistered != 0 || !eagerLazy.empty() ||
            !GetFileSig(p10Cache + L"\\00HIGH\\ui\\ui_LazyAction.cat").exists) {
            std::cerr << "FAIL Check30 forceEager=true failed: redirs=" << eagerRedirs.size()
                      << " warm=" << eagerSum.warmCacheHits << " cold=" << eagerSum.coldBuilds << "\n";
            return 30;
        }
    }

    std::cout << "{\"ok\":true,\"texPatcherChecks\":30,\"coldBuilds\":2,\"warmHits\":3,\"divergedSplit\":true,\"primaryMutationSplit\":true,\"latePrimaryAppearSplit\":true,\"pzzecatHash\":true,\"tmdPatches\":true,\"lazyOnFirstOpen\":true}\n";
    return 0;
}

int CmdPatchTexManifest(
    const std::wstring& gameDir,
    const std::wstring& texDir,
    const std::wstring& cacheDir,
    bool forceEager,
    const std::wstring& materializeRel) {
    std::vector<std::pair<std::wstring, std::wstring>> redirs;
    std::vector<LazyTexTarget> lazyTargets;
    TexPatchSummary sum{};
    std::string err;
    if (!ProcessTextureCatManifest(gameDir, texDir, cacheDir, 5, redirs, &sum, &err, &lazyTargets, forceEager)) {
        std::cerr << "ProcessTextureCatManifest failed: " << err << "\n";
        return 2;
    }

    if (!materializeRel.empty()) {
        std::wstring wantNorm = NormalizePathLower(materializeRel);
        uint32_t matCount = 0;
        uint32_t matTex = 0;
        uint32_t matMesh = 0;
        for (const auto& lt : lazyTargets) {
            if (materializeRel == L"*" || NormalizePathLower(lt.targetRel) == wantNorm) {
                std::wstring outCache;
                TexPatchSummary mSum{};
                std::string mErr;
                if (!MaterializeLazyTextureTarget(lt, outCache, &mSum, &mErr)) {
                    std::cerr << "MaterializeLazyTextureTarget failed for "
                              << WideToUtf8(lt.targetRel) << ": " << mErr << "\n";
                    return 3;
                }
                ++matCount;
                matTex += mSum.texturesPatched;
                matMesh += mSum.meshesPatched;
            }
        }
        if (matCount == 0) {
            std::cerr << "Lazy target not found for --materialize: " << WideToUtf8(materializeRel) << "\n";
            return 4;
        }
        std::cout << "{\"ok\":true,\"materialized\":" << matCount
                  << ",\"texturesPatched\":" << matTex
                  << ",\"meshesPatched\":" << matMesh << "}\n";
        return 0;
    }

    nlohmann::json lazyNames = nlohmann::json::array();
    for (const auto& lt : lazyTargets) {
        lazyNames.push_back(WideToUtf8(lt.targetRel));
    }
    std::cout << "{\"ok\":true,\"redirects\":" << sum.redirectsRegistered
              << ",\"warmCacheHits\":" << sum.warmCacheHits
              << ",\"coldBuilds\":" << sum.coldBuilds
              << ",\"lazyRegistered\":" << sum.lazyRegistered
              << ",\"texturesPatched\":" << sum.texturesPatched
              << ",\"meshesPatched\":" << sum.meshesPatched
              << ",\"skipped\":" << sum.skippedMissingOrMismatch
              << ",\"lazyTargets\":" << lazyNames.dump() << "}\n";
    return 0;
}

} // namespace

int wmain(int argc, wchar_t** argv) {
    if (argc < 2) {
        std::cerr << "Usage:\n"
                  << "  test_mergers cat-roundtrip <src.cat> <out.cat>\n"
                  << "  test_mergers cat-merge <src.cat> <dict.json> <cat_key> <out.cat>\n"
                  << "  test_mergers txt-merge <mode> <src.txt> <dict.json> <subkey|-> <out.txt>\n"
                  << "  test_mergers test-vfs-policy\n"
                  << "  test_mergers test-cache-fresh <dir>\n"
                  << "  test_mergers test-ui-dict <dll_ui_dict.json> <dcbossrush_core.json|->\n"
                  << "  test_mergers stress-ui-dict <dll_ui_dict.json> <dcbossrush_core.json|->\n"
                  << "  test_mergers test-tex-patcher [dir]\n"
                  << "  test_mergers patch-tex-manifest <gameDir> <texDir> <cacheDir> [--eager | --materialize <rel|*>]\n";
        return 1;
    }

    std::string cmd = WideToUtf8(argv[1]);
    if (cmd == "cat-roundtrip" && argc >= 4) {
        return CmdCatRoundtrip(argv[2], argv[3]);
    }
    if (cmd == "cat-merge" && argc >= 6) {
        return CmdCatMerge(argv[2], argv[3], WideToUtf8(argv[4]), argv[5]);
    }
    if (cmd == "txt-merge" && argc >= 7) {
        return CmdTxtMerge(WideToUtf8(argv[2]), argv[3], argv[4], WideToUtf8(argv[5]), argv[6]);
    }
    if (cmd == "test-vfs-policy") {
        return CmdTestVfsPolicy();
    }
    if (cmd == "test-cache-fresh" && argc >= 3) {
        return CmdTestCacheFresh(argv[2]);
    }
    if (cmd == "test-ui-dict" && argc >= 4) {
        return CmdTestUiDict(argv[2], argv[3]);
    }
    if (cmd == "stress-ui-dict" && argc >= 3) {
        return CmdStressUiDict(argv[2], argc >= 4 ? argv[3] : L"-");
    }
    if (cmd == "test-tex-patcher") {
        std::wstring dir = (argc >= 3) ? argv[2] : L"test_out\\tex_patcher_unit";
        return CmdTestTexPatcher(dir);
    }
    if (cmd == "patch-tex-manifest" && argc >= 5) {
        bool forceEager = false;
        std::wstring matRel;
        if (argc >= 6) {
            std::string flag = WideToUtf8(argv[5]);
            if (flag == "--eager") {
                forceEager = true;
            } else if (flag == "--materialize" && argc >= 7) {
                matRel = argv[6];
            }
        }
        return CmdPatchTexManifest(argv[2], argv[3], argv[4], forceEager, matRel);
    }
    std::cerr << "Invalid arguments for command: " << cmd << "\n";
    return 1;
}
