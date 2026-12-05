#include "txt_merger.h"
#include "common.h"

#include <algorithm>
#include <vector>

namespace bleach_ru {

namespace {

// Find byte offset of the remainder after N whitespace-separated tokens (skipping leading spaces/tabs).
// Returns std::string::npos if fewer than N tokens exist or there is no trailing text.
bool SplitAfterNTokens(
    const std::string& line,
    int nTokens,
    std::string& prefixOut,
    std::string& restOut,
    std::vector<std::string>* tokensOut = nullptr) {
    if (tokensOut) tokensOut->clear();
    size_t i = 0;
    const size_t n = line.size();
    for (int t = 0; t < nTokens; ++t) {
        while (i < n && (line[i] == ' ' || line[i] == '\t')) ++i;
        if (i >= n) return false;
        size_t start = i;
        while (i < n && line[i] != ' ' && line[i] != '\t') ++i;
        if (tokensOut) tokensOut->emplace_back(line.substr(start, i - start));
    }
    if (i >= n) return false;
    // Consume the separator whitespace between token N and the rest
    while (i < n && (line[i] == ' ' || line[i] == '\t')) ++i;
    if (i >= n) return false;
    prefixOut = line.substr(0, i);
    restOut = line.substr(i);
    return true;
}

std::string FirstToken(const std::string& line) {
    size_t i = 0;
    const size_t n = line.size();
    while (i < n && (line[i] == ' ' || line[i] == '\t')) ++i;
    size_t start = i;
    while (i < n && line[i] != ' ' && line[i] != '\t') ++i;
    return line.substr(start, i - start);
}

std::vector<std::string> SplitPipe(const std::string& s) {
    std::vector<std::string> parts;
    size_t start = 0;
    while (true) {
        size_t p = s.find('|', start);
        if (p == std::string::npos) {
            parts.push_back(s.substr(start));
            break;
        }
        parts.push_back(s.substr(start, p - start));
        start = p + 1;
    }
    return parts;
}

const std::string* LookupMap(
    const std::unordered_map<std::string, std::string>& m,
    const std::string& key) {
    auto it = m.find(key);
    if (it != m.end() && !it->second.empty()) return &it->second;
    std::string trimmed = TrimAscii(key);
    if (trimmed != key) {
        it = m.find(trimmed);
        if (it != m.end() && !it->second.empty()) return &it->second;
    }
    return nullptr;
}

const std::string* LookupTwo(
    const std::unordered_map<std::string, std::string>& m1,
    const std::unordered_map<std::string, std::string>& m2,
    const std::string& key) {
    if (const std::string* p = LookupMap(m1, key)) return p;
    return LookupMap(m2, key);
}

std::string CleanAdventure(const std::string& s, bool noPipe) {
    std::string r = NormalizeDcbossrushPunctuation(s);
    if (noPipe) r = SanitizeNoPipeOrNewline(r);
    else {
        for (char& c : r) {
            if (c == '\r' || c == '\n') c = ' ';
        }
    }
    return r;
}

// Verified C-struct & fgets UTF-8 byte limits (defensive belt-and-suspenders clamping;
// source JSON dictionaries are also kept within these exact caps so normal strings never truncate).
constexpr size_t kDcbrTxtMaxLineBytes = 253;      // dcbossrush.txt: fgets(buf, 0x100) incl. \r\n + NUL
constexpr size_t kDcbrScriptMaxLineBytes = 1022;  // encounters/spots/npc/routes: fgets(buf, 0x400)
constexpr size_t kDcbrTitleOrSpeakerMax = 47;     // dcbossrush.dll char[0x30] non-NUL strncpy
constexpr size_t kDcbrAdvRewardMax = 159;         // adv_events char reward[0xA0]
constexpr size_t kDcbrAdvPeriodMax = 63;          // adv_events char period[0x40]
constexpr size_t kDcbrAdvDescMax = 399;           // adv_events char desc[0x190]
constexpr size_t kDcrebornSpeakerMax = 38;        // dcreborn.dll speaker cap (covers both char[40] & char[48])

std::string ClampAfterPrefix(const std::string& prefix, const std::string& text, size_t maxLineBytes) {
    if (prefix.size() >= maxLineBytes) return {};
    return ClampUtf8Bytes(text, maxLineBytes - prefix.size());
}

void ClampCardPartsToMaxLine(std::vector<std::string>& parts, size_t maxLineBytes) {
    auto totalLen = [&]() -> size_t {
        size_t s = parts.empty() ? 0 : (parts.size() - 1);
        for (const auto& p : parts) s += p.size();
        return s;
    };
    while (totalLen() > maxLineBytes) {
        size_t bestIdx = 0;
        size_t bestCoreLen = 0;
        for (size_t idx = 4; idx <= 7 && idx < parts.size(); ++idx) {
            std::string core = TrimAscii(parts[idx]);
            if (core != "-" && core.size() > bestCoreLen && core.size() > 8) {
                bestCoreLen = core.size();
                bestIdx = idx;
            }
        }
        if (bestIdx == 0) break;
        size_t excess = totalLen() - maxLineBytes;
        std::string core = TrimAscii(parts[bestIdx]);
        size_t target = (core.size() > excess + 4) ? (core.size() - excess) : (core.size() / 2);
        std::string shrunk = ClampUtf8Bytes(core, target);
        if (shrunk.size() >= core.size()) break;
        parts[bestIdx] = " " + shrunk + (bestIdx < 7 ? " " : "");
    }
}

bool ProcessCardPipeLine(
    const std::string& line,
    const std::unordered_map<std::string, std::string>& cardFields,
    const std::unordered_map<std::string, std::string>& linesFallback,
    std::string& outLine) {
    auto parts = SplitPipe(line);
    if (parts.size() < 8) return false;
    bool changed = false;
    for (size_t idx = 4; idx <= 7; ++idx) {
        std::string orig = TrimAscii(parts[idx]);
        if (orig.empty() || orig == "-") continue;
        const std::string* ru = LookupTwo(cardFields, linesFallback, orig);
        if (ru) {
            std::string rep = CleanAdventure(*ru, true);
            parts[idx] = " " + rep + (idx < 7 ? " " : "");
            changed = true;
        }
    }
    if (!changed) return false;
    ClampCardPartsToMaxLine(parts, kDcbrScriptMaxLineBytes);
    outLine.clear();
    for (size_t i = 0; i < parts.size(); ++i) {
        if (i > 0) outLine.push_back('|');
        outLine.append(parts[i]);
    }
    return true;
}

bool ProcessSayLine(
    const std::string& line,
    const std::unordered_map<std::string, std::string>& speakers,
    const std::unordered_map<std::string, std::string>& lines,
    std::string& outLine) {
    auto parts = SplitPipe(line);
    if (parts.size() != 3) return false;
    bool changed = false;

    std::string spkOrig = TrimAscii(parts[1]);
    if (!spkOrig.empty()) {
        if (const std::string* spkRu = LookupMap(speakers, spkOrig)) {
            parts[1] = " " + ClampUtf8Bytes(CleanAdventure(*spkRu, true), kDcbrTitleOrSpeakerMax) + " ";
            changed = true;
        }
    }

    std::string txtOrig = TrimAscii(parts[2]);
    if (!txtOrig.empty()) {
        if (const std::string* txtRu = LookupMap(lines, txtOrig)) {
            std::string cleaned = CleanAdventure(*txtRu, true);
            size_t overhead = parts[0].size() + parts[1].size() + 3; // two '|' + leading ' '
            if (overhead < kDcbrScriptMaxLineBytes) {
                cleaned = ClampUtf8Bytes(cleaned, kDcbrScriptMaxLineBytes - overhead);
            }
            parts[2] = " " + cleaned;
            changed = true;
        }
    }

    if (!changed) return false;
    outLine = parts[0] + "|" + parts[1] + "|" + parts[2];
    return true;
}

} // namespace

void ExtractStringMap(
    const nlohmann::json& obj,
    const char* fieldName,
    std::unordered_map<std::string, std::string>& out) {
    out.clear();
    if (!obj.is_object()) return;
    auto it = obj.find(fieldName);
    if (it == obj.end() || !it->is_object()) return;
    out.reserve(it->size());
    for (auto kv = it->begin(); kv != it->end(); ++kv) {
        if (kv.value().is_string()) {
            out.emplace(kv.key(), kv.value().get<std::string>());
        }
    }
}

bool MergeTxtContent(
    const std::string& srcContent,
    const std::string& mode,
    const nlohmann::json& dictObj,
    std::string& outContent,
    TxtMergeStats* stats,
    std::string* errOut) {
    if (!dictObj.is_object()) {
        if (errOut) *errOut = "Dictionary JSON root is not an object";
        return false;
    }

    // Pre-extract maps based on mode
    std::unordered_map<std::string, std::string> entries;
    std::unordered_map<std::string, std::string> modelNames, descs, forms, poses, outfits;
    std::unordered_map<std::string, std::string> exDesc, exName, rewardMap, periodMap, descMap;
    std::unordered_map<std::string, std::string> titles, portals, speakers, lines, cardFields, names;
    std::unordered_map<std::string, std::string> tells, asNames;
    std::unordered_map<std::string, std::string> byKey, byEn;

    if (mode == "line_exact" || mode == "kv_exact") {
        ExtractStringMap(dictObj, "entries", entries);
    } else if (mode == "model_gallery") {
        ExtractStringMap(dictObj, "model_names", modelNames);
        ExtractStringMap(dictObj, "descs", descs);
        ExtractStringMap(dictObj, "forms", forms);
        ExtractStringMap(dictObj, "poses", poses);
        ExtractStringMap(dictObj, "outfits", outfits);
    } else if (mode == "dcbossrush_txt") {
        ExtractStringMap(dictObj, "ex_desc", exDesc);
        ExtractStringMap(dictObj, "ex_name", exName);
        // NOTE: sa_course is intentionally kept EN in merged dcbossrush.txt so dcbossrush_records.txt stays valid!
    } else if (mode == "dcbossrush_adv_events") {
        // NOTE: event <name> is intentionally kept EN in merged dcbossrush_adv_events.txt so evclear/evprog stays valid!
        ExtractStringMap(dictObj, "reward", rewardMap);
        ExtractStringMap(dictObj, "period", periodMap);
        ExtractStringMap(dictObj, "desc", descMap);
    } else if (mode == "adventure_script") {
        ExtractStringMap(dictObj, "titles", titles);
        ExtractStringMap(dictObj, "speakers", speakers);
        ExtractStringMap(dictObj, "lines", lines);
        ExtractStringMap(dictObj, "tells", tells);
        ExtractStringMap(dictObj, "as_names", asNames);
    } else if (mode == "adventure_spots") {
        ExtractStringMap(dictObj, "titles", titles);
        ExtractStringMap(dictObj, "portals", portals);
        ExtractStringMap(dictObj, "lines", lines);
        ExtractStringMap(dictObj, "card_fields", cardFields);
    } else if (mode == "adventure_npc") {
        ExtractStringMap(dictObj, "titles", titles);
        ExtractStringMap(dictObj, "lines", lines);
        ExtractStringMap(dictObj, "card_fields", cardFields);
    } else if (mode == "route_npc" || mode == "route_txt") {
        ExtractStringMap(dictObj, "titles", titles);
        ExtractStringMap(dictObj, "names", names);
        ExtractStringMap(dictObj, "speakers", speakers);
        ExtractStringMap(dictObj, "lines", lines);
        ExtractStringMap(dictObj, "card_fields", cardFields);
    } else if (mode == "dcreborn_subtitles") {
        ExtractStringMap(dictObj, "speakers", speakers);
        ExtractStringMap(dictObj, "by_key", byKey);
        ExtractStringMap(dictObj, "by_en", byEn);
    } else {
        if (errOut) *errOut = "Unknown merge mode: " + mode;
        return false;
    }

    outContent.clear();
    outContent.reserve(srcContent.size() + srcContent.size() / 2 + 4096);

    TxtMergeStats localStats{};
    size_t pos = 0;
    const size_t totalLen = srcContent.size();

    while (pos < totalLen) {
        size_t nl = srcContent.find('\n', pos);
        size_t lineEnd = (nl == std::string::npos) ? totalLen : nl;
        bool hasCr = (lineEnd > pos && srcContent[lineEnd - 1] == '\r');
        size_t contentEnd = hasCr ? (lineEnd - 1) : lineEnd;

        std::string line = srcContent.substr(pos, contentEnd - pos);
        std::string eol;
        if (nl != std::string::npos) {
            eol = hasCr ? "\r\n" : "\n";
            pos = nl + 1;
        } else {
            pos = totalLen;
        }

        ++localStats.totalLines;
        std::string trimmed = TrimAscii(line);

        if (trimmed.empty() || trimmed[0] == '#') {
            outContent.append(line);
            outContent.append(eol);
            ++localStats.skippedLines;
            continue;
        }

        std::string outLine = line;
        bool translated = false;

        if (mode == "line_exact") {
            if (trimmed != "@gamemodes") {
                size_t leadEnd = 0;
                while (leadEnd < line.size() && (line[leadEnd] == ' ' || line[leadEnd] == '\t')) ++leadEnd;
                std::string lead = line.substr(0, leadEnd);

                const std::string* ru = LookupMap(entries, trimmed);
                if (!ru && !trimmed.empty() && trimmed.back() == ':') {
                    // Fallback if dict trimmed trailing colon or space before colon
                    std::string noColon = TrimAscii(std::string_view(trimmed.data(), trimmed.size() - 1));
                    ru = LookupMap(entries, noColon);
                }
                if (ru) {
                    std::string rep = *ru;
                    for (char& c : rep) if (c == '\r' || c == '\n') c = ' ';
                    // Preserve heading trailing ':' required by replay.dll!
                    if (trimmed.back() == ':' && (rep.empty() || rep.back() != ':')) {
                        rep.push_back(':');
                    }
                    outLine = lead + rep;
                    translated = true;
                }
            }
        } else if (mode == "kv_exact") {
            size_t eq = line.find('=');
            if (eq != std::string::npos) {
                std::string key = TrimAscii(std::string_view(line.data(), eq));
                if (key == "name" || key == "rule") {
                    std::string val = line.substr(eq + 1);
                    const std::string* ru = LookupMap(entries, val);
                    if (ru) {
                        std::string rep = *ru;
                        for (char& c : rep) if (c == '\r' || c == '\n') c = ' ';
                        if (key == "rule") {
                            size_t origPipes = static_cast<size_t>(std::count(val.begin(), val.end(), '|'));
                            size_t newPipes = static_cast<size_t>(std::count(rep.begin(), rep.end(), '|'));
                            if (origPipes == newPipes) {
                                outLine = line.substr(0, eq + 1) + rep;
                                translated = true;
                            }
                        } else {
                            outLine = line.substr(0, eq + 1) + rep;
                            translated = true;
                        }
                    }
                }
            }
        } else if (mode == "model_gallery") {
            std::string tok = FirstToken(line);
            std::string prefix, rest;
            if (tok == "model" && SplitAfterNTokens(line, 6, prefix, rest)) {
                if (const std::string* ru = LookupMap(modelNames, rest)) {
                    std::string rep = *ru;
                    for (char& c : rep) if (c == '\r' || c == '\n') c = ' ';
                    outLine = prefix + rep;
                    translated = true;
                }
            } else if (tok == "desc" && SplitAfterNTokens(line, 1, prefix, rest)) {
                if (const std::string* ru = LookupMap(descs, rest)) {
                    std::string rep = *ru;
                    for (char& c : rep) if (c == '\r' || c == '\n') c = ' ';
                    outLine = prefix + rep;
                    translated = true;
                }
            } else if (tok == "form" && SplitAfterNTokens(line, 3, prefix, rest)) {
                if (const std::string* ru = LookupMap(forms, rest)) {
                    std::string rep = *ru;
                    for (char& c : rep) if (c == '\r' || c == '\n') c = ' ';
                    outLine = prefix + rep;
                    translated = true;
                }
            } else if (tok == "pose" && SplitAfterNTokens(line, 4, prefix, rest)) {
                if (const std::string* ru = LookupMap(poses, rest)) {
                    std::string rep = *ru;
                    for (char& c : rep) if (c == '\r' || c == '\n') c = ' ';
                    outLine = prefix + rep;
                    translated = true;
                }
            } else if (tok == "outfit" && SplitAfterNTokens(line, 2, prefix, rest)) {
                if (const std::string* ru = LookupMap(outfits, rest)) {
                    std::string rep = *ru;
                    for (char& c : rep) if (c == '\r' || c == '\n') c = ' ';
                    outLine = prefix + rep;
                    translated = true;
                }
            }
        } else if (mode == "dcbossrush_txt") {
            std::string tok = FirstToken(line);
            std::string prefix, rest;
            std::vector<std::string> toks;
            if (tok == "ex_desc" && SplitAfterNTokens(line, 2, prefix, rest, &toks) && toks.size() == 2) {
                const std::string* ru = LookupMap(exDesc, toks[1]);
                if (!ru) ru = LookupMap(exDesc, rest);
                if (ru) {
                    outLine = prefix + ClampAfterPrefix(prefix, CleanAdventure(*ru, false), kDcbrTxtMaxLineBytes);
                    translated = true;
                }
            } else if (tok == "ex_name" && SplitAfterNTokens(line, 2, prefix, rest, &toks) && toks.size() == 2) {
                const std::string* ru = LookupMap(exName, toks[1]);
                if (!ru) ru = LookupMap(exName, rest);
                if (ru) {
                    outLine = prefix + ClampUtf8Bytes(CleanAdventure(*ru, false), kDcbrTitleOrSpeakerMax);
                    translated = true;
                }
            }
            // sa_course intentionally left EN in file to keep dcbossrush_records.txt compatible!
        } else if (mode == "dcbossrush_adv_events") {
            std::string tok = FirstToken(line);
            std::string prefix, rest;
            if (tok == "reward" && SplitAfterNTokens(line, 1, prefix, rest)) {
                if (const std::string* ru = LookupMap(rewardMap, rest)) {
                    outLine = prefix + ClampUtf8Bytes(CleanAdventure(*ru, false), kDcbrAdvRewardMax);
                    translated = true;
                }
            } else if (tok == "period" && SplitAfterNTokens(line, 1, prefix, rest)) {
                if (const std::string* ru = LookupMap(periodMap, rest)) {
                    outLine = prefix + ClampUtf8Bytes(CleanAdventure(*ru, false), kDcbrAdvPeriodMax);
                    translated = true;
                }
            } else if (tok == "desc" && SplitAfterNTokens(line, 1, prefix, rest)) {
                if (const std::string* ru = LookupMap(descMap, rest)) {
                    outLine = prefix + ClampUtf8Bytes(CleanAdventure(*ru, false), kDcbrAdvDescMax);
                    translated = true;
                }
            }
            // event <name> intentionally left EN in file so evclear/evprog in dcbossrush_events.txt never breaks!
        } else if (mode == "adventure_script") {
            std::string tok = FirstToken(line);
            std::string prefix, rest;
            if (tok == "enc" && SplitAfterNTokens(line, 3, prefix, rest)) {
                if (const std::string* ru = LookupTwo(titles, lines, rest)) {
                    outLine = prefix + ClampUtf8Bytes(CleanAdventure(*ru, false), kDcbrTitleOrSpeakerMax);
                    translated = true;
                }
            } else if ((tok == "desc" || tok == "line" || tok == "opt" ||
                        tok == "opt2" || tok == "opt3" || tok == "opt4" ||
                        tok == "reply" || tok == "exit" || tok == "after") &&
                       SplitAfterNTokens(line, 1, prefix, rest)) {
                if (const std::string* ru = LookupMap(lines, rest)) {
                    outLine = prefix + ClampAfterPrefix(prefix, CleanAdventure(*ru, false), kDcbrScriptMaxLineBytes);
                    translated = true;
                }
            } else if (tok == "say" || tok == "aftersay") {
                translated = ProcessSayLine(line, speakers, lines, outLine);
            } else if (tok == "do" && (!tells.empty() || !asNames.empty())) {
                std::string cur = line;
                bool anyDo = false;
                auto replaceAfterKeyword = [&](const std::string& kw,
                                               const std::unordered_map<std::string, std::string>& mp) {
                    if (mp.empty()) return;
                    size_t search = 0;
                    while (true) {
                        size_t kp = cur.find(kw, search);
                        if (kp == std::string::npos) break;
                        size_t valStart = kp + kw.size();
                        size_t valEnd = valStart;
                        while (valEnd < cur.size() && cur[valEnd] != ' ' && cur[valEnd] != '\t' && cur[valEnd] != '|') {
                            ++valEnd;
                        }
                        if (valEnd > valStart) {
                            std::string origTok = cur.substr(valStart, valEnd - valStart);
                            if (const std::string* ru = LookupMap(mp, origTok)) {
                                std::string rep = CleanAdventure(*ru, true);
                                // Tokens in `do tell`/`do as` cannot contain spaces; replace spaces with '_'
                                for (char& c : rep) if (c == ' ') c = '_';
                                cur.replace(valStart, valEnd - valStart, rep);
                                search = valStart + rep.size();
                                anyDo = true;
                                continue;
                            }
                        }
                        search = valEnd;
                    }
                };
                replaceAfterKeyword(" tell ", tells);
                replaceAfterKeyword(" as ", asNames);
                if (anyDo) {
                    outLine = std::move(cur);
                    translated = true;
                }
            }
        } else if (mode == "adventure_spots") {
            std::string tok = FirstToken(line);
            std::string prefix, rest;
            if (tok == "spot" && SplitAfterNTokens(line, 3, prefix, rest)) {
                if (const std::string* ru = LookupTwo(titles, lines, rest)) {
                    outLine = prefix + ClampUtf8Bytes(CleanAdventure(*ru, false), kDcbrTitleOrSpeakerMax);
                    translated = true;
                }
            } else if (tok == "portal" && SplitAfterNTokens(line, 2, prefix, rest)) {
                if (const std::string* ru = LookupTwo(portals, lines, rest)) {
                    outLine = prefix + ClampAfterPrefix(prefix, CleanAdventure(*ru, false), kDcbrScriptMaxLineBytes);
                    translated = true;
                }
            } else if ((tok == "desc" || tok == "line" || tok == "exit") &&
                       SplitAfterNTokens(line, 1, prefix, rest)) {
                if (const std::string* ru = LookupMap(lines, rest)) {
                    outLine = prefix + ClampAfterPrefix(prefix, CleanAdventure(*ru, false), kDcbrScriptMaxLineBytes);
                    translated = true;
                }
            } else if (tok == "a" || tok == "b" || tok == "c" ||
                       (trimmed.size() >= 2 && (trimmed[0] == 'a' || trimmed[0] == 'b' || trimmed[0] == 'c') && trimmed[1] == '|')) {
                translated = ProcessCardPipeLine(line, cardFields, lines, outLine);
            }
        } else if (mode == "adventure_npc") {
            std::string tok = FirstToken(line);
            std::string prefix, rest;
            if (tok == "npc" && SplitAfterNTokens(line, 3, prefix, rest)) {
                if (const std::string* ru = LookupTwo(titles, lines, rest)) {
                    outLine = prefix + ClampUtf8Bytes(CleanAdventure(*ru, false), kDcbrTitleOrSpeakerMax);
                    translated = true;
                }
            } else if ((tok == "desc" || tok == "line" || tok == "exit") &&
                       SplitAfterNTokens(line, 1, prefix, rest)) {
                if (const std::string* ru = LookupMap(lines, rest)) {
                    outLine = prefix + ClampAfterPrefix(prefix, CleanAdventure(*ru, false), kDcbrScriptMaxLineBytes);
                    translated = true;
                }
            } else if (tok == "a" || tok == "b" || tok == "c" ||
                       (trimmed.size() >= 2 && (trimmed[0] == 'a' || trimmed[0] == 'b' || trimmed[0] == 'c') && trimmed[1] == '|')) {
                translated = ProcessCardPipeLine(line, cardFields, lines, outLine);
            }
        } else if (mode == "route_npc") {
            std::string tok = FirstToken(line);
            std::string prefix, rest;
            if ((tok == "npc" || tok == "spot") && SplitAfterNTokens(line, 3, prefix, rest)) {
                if (const std::string* ru = LookupTwo(titles, lines, rest)) {
                    outLine = prefix + ClampUtf8Bytes(CleanAdventure(*ru, false), kDcbrTitleOrSpeakerMax);
                    translated = true;
                }
            } else if ((tok == "desc" || tok == "line" || tok == "exit" ||
                        tok == "opt" || tok == "opt2" || tok == "opt3" || tok == "opt4" ||
                        tok == "reply" || tok == "after") &&
                       SplitAfterNTokens(line, 1, prefix, rest)) {
                if (const std::string* ru = LookupMap(lines, rest)) {
                    outLine = prefix + ClampAfterPrefix(prefix, CleanAdventure(*ru, false), kDcbrScriptMaxLineBytes);
                    translated = true;
                }
            } else if (tok == "say" || tok == "aftersay") {
                translated = ProcessSayLine(line, speakers, lines, outLine);
            } else if (tok == "a" || tok == "b" || tok == "c" ||
                       (trimmed.size() >= 2 && (trimmed[0] == 'a' || trimmed[0] == 'b' || trimmed[0] == 'c') && trimmed[1] == '|')) {
                translated = ProcessCardPipeLine(line, cardFields, lines, outLine);
            }
        } else if (mode == "route_txt") {
            std::string tok = FirstToken(line);
            if (tok == "node") {
                size_t namePos = line.find(" name=");
                if (namePos == std::string::npos) namePos = line.find("\tname=");
                if (namePos != std::string::npos) {
                    size_t valStart = namePos + 6;
                    std::string origName = line.substr(valStart);
                    const std::string* ru = LookupTwo(lines, titles, origName);
                    if (!ru) ru = LookupMap(names, origName);
                    if (ru) {
                        outLine = line.substr(0, valStart) + ClampUtf8Bytes(CleanAdventure(*ru, false), kDcbrTitleOrSpeakerMax);
                        translated = true;
                    }
                }
            }
        } else if (mode == "dcreborn_subtitles") {
            std::string tok = FirstToken(line);
            // STRICTLY SKIP songs/lyrics/OST tracks and mod title!
            if (tok == "lyric" || tok == "bgmtrack" || tok == "title") {
                ++localStats.skippedLines;
            } else if (tok == "subtitle" || tok == "rsubtitle" || tok == "vline" || tok == "kline") {
                int prefixTokens = (tok == "rsubtitle") ? 5 : 3;
                std::string prefix, rest;
                std::vector<std::string> toks;
                if (SplitAfterNTokens(line, prefixTokens, prefix, rest, &toks)) {
                    size_t pipePos = rest.find('|');
                    if (pipePos != std::string::npos) {
                        std::string spkEn = rest.substr(0, pipePos);
                        std::string txtEn = rest.substr(pipePos + 1);

                        std::string spkOut = spkEn;
                        if (const std::string* spkRu = LookupMap(speakers, spkEn)) {
                            spkOut = ClampUtf8Bytes(SanitizeNoPipeOrNewline(*spkRu), kDcrebornSpeakerMax);
                        }

                        std::string txtOut = txtEn;
                        const std::string* txtRu = nullptr;
                        // CRITICAL: Use by_key ONLY on `subtitle` lines!
                        // `rsubtitle` reuses 53 base-character keys with different dialogue.
                        if (tok == "subtitle" && toks.size() >= 2) {
                            txtRu = LookupMap(byKey, toks[1]);
                        }
                        if (!txtRu) {
                            txtRu = LookupMap(byEn, txtEn);
                        }
                        if (txtRu) {
                            txtOut = SanitizeNoPipeOrNewline(*txtRu);
                        }

                        if (spkOut != spkEn || txtOut != txtEn) {
                            outLine = prefix + spkOut + "|" + txtOut;
                            translated = true;
                        }
                    }
                }
            }
        }

        if (translated) ++localStats.translatedLines;
        outContent.append(outLine);
        outContent.append(eol);
    }

    if (stats) *stats = localStats;
    return true;
}

bool MergeTxtFile(
    const std::wstring& srcPath,
    const std::wstring& dstPath,
    const std::string& mode,
    const nlohmann::json& dictObj,
    TxtMergeStats* stats,
    std::string* errOut) {
    std::string srcText;
    if (!ReadFileText(srcPath, srcText)) {
        if (errOut) *errOut = "Failed to read source text file";
        return false;
    }
    std::string outText;
    if (!MergeTxtContent(srcText, mode, dictObj, outText, stats, errOut)) {
        return false;
    }
    if (!WriteFileAtomic(dstPath, outText.data(), outText.size())) {
        if (errOut) *errOut = "Failed to write merged text file";
        return false;
    }
    return true;
}

} // namespace bleach_ru
