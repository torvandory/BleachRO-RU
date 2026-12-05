#include "dll_text_hooks.h"
#include "vfs_redirect.h"

#include "third_party/minhook/include/MinHook.h"
#include "third_party/nlohmann/json.hpp"

#include <algorithm>
#include <atomic>
#include <climits>
#include <cstring>
#include <vector>

namespace bleach_ru {

namespace {

enum class SpecKind {
    String,
    Int,
    Hex,
    Float,
};

struct CompiledTemplate {
    std::string dllFilter; // empty = any UI DLL
    std::string rawPattern;
    std::string rawRu;
    std::vector<std::string> enLiterals;
    std::vector<SpecKind> enSpecs;
    std::vector<std::string> ruLiterals;
    std::vector<SpecKind> ruSpecs;
    size_t enMinLen = 0;
    size_t ruMinLen = 0;
    std::string enAnchor; // longest non-empty EN literal for O(1) rejection
    std::string ruAnchor; // longest non-empty RU literal for O(1) rejection
    bool hasLiteralPercent = false;
    bool hasStringSpec = false;
};

struct UiModuleInfo {
    uintptr_t base = 0;
    uintptr_t end = 0;
    std::string lowerName;
    bool patchedInRam = false;
    bool hookedCustomDraw = false;
};

// Lock-free hot-path caller lookup slots (zero SRWLOCK, zero OS Loader Lock!)
struct FastUiModSlot {
    uintptr_t start = 0;
    uintptr_t end = 0;
    char lowerName[40] = {};
};

struct FastSysModSlot {
    uintptr_t start = 0;
    uintptr_t end = 0;
};

struct PatchRecord {
    void* addr = nullptr;
    uint64_t origValue = 0;
    bool isRel32 = false;
};

struct RamArena {
    void* base = nullptr;
    size_t size = 0;
};

// Config & dictionary state (populated once during Initialize before hooks are enabled)
Config g_cfg;
std::unordered_map<std::string, std::string> g_exactUtf8;
std::unordered_map<std::wstring, std::wstring> g_exactWide;
std::unordered_map<std::string, std::unordered_map<std::string, std::string>> g_perDllUtf8;
std::unordered_map<std::string, std::unordered_map<std::wstring, std::wstring>> g_perDllWide;
std::vector<CompiledTemplate> g_templates;
std::unordered_map<std::string, std::string> g_templateExactFmt; // format pattern -> ru format pattern

std::atomic<bool> g_hooksReady{false};
std::atomic<bool> g_stage2Ready{false};
std::atomic<uint32_t> g_rebalanceLoadCount{0};
std::atomic<ULONGLONG> g_lastRebalanceLoadTick{0};

// Tracked UI-DLLs (writers hold g_uiModLock; hot-path readers use lock-free g_fastUiMods!)
SRWLOCK g_uiModLock = SRWLOCK_INIT;
SRWLOCK g_ramPatchLock = SRWLOCK_INIT;
std::vector<UiModuleInfo> g_uiMods;
std::vector<PatchRecord> g_ramPatches;
std::vector<RamArena> g_ramArenas;

constexpr size_t kMaxFastUiMods = 64;
constexpr size_t kMaxFastSysMods = 32;
FastUiModSlot g_fastUiMods[kMaxFastUiMods];
std::atomic<uint32_t> g_fastUiModCount{0};
std::atomic<uintptr_t> g_fastUiMinAddr{UINTPTR_MAX};
std::atomic<uintptr_t> g_fastUiMaxAddr{0};

FastSysModSlot g_fastSysMods[kMaxFastSysMods];
std::atomic<uint32_t> g_fastSysModCount{0};

// Strict allowlist of UI-text-producing ReBalance plugins.
// Non-UI combat/netcode/diagnostic plugins (pl005..pl039, pacing, fulldiag, chasegate, evobuf, etc.)
// are NEVER tracked so internal engine strings during battle loading can never be intercepted!
// Note: online.dll is intentionally excluded because online.dll+0x13590 uses an ASCII-only
// 128-entry glyph table (test r15b, r15b; js skip) that drops all Cyrillic UTF-8 bytes >= 0x80!
const char* const kUiPluginDllNames[] = {
    "replay.dll",
    "dcbossrush.dll",
    "trainlab.dll",
    "roomtrain.dll",
    "hitbox.dll",
    "savestate.dll",
    "framedata.dll",
    "dcreborn.dll",
    "dckeys.dll",
    "rapidreverse.dll",
    "dpadmove.dll",
    "maintenance.dll",
    "taskicon.dll",
    "tag2v2.dll",
    "trainsel.dll",
    "gamemode.dll",
    "titlebgm.dll",
    "spectate.dll",
    "studio.dll",
    "dcgallery.dll",
    "dcstory.dll",
    "dctrainstage.dll",
};

// Subset eligible for In-RAM .rdata LEA/pointer patching
// Note: framedata.dll is excluded from In-RAM patching & Hook_UiBaseSetDirectText because
// framedata.dll!0xB3F0 compares engine widget text against its internal lastWrittenByFramedata;
// instead we hook framedata.dll!FormatAll8Lines directly so all 8 HUD buffers are translated
// in-place BEFORE framedata.dll builds & caches lastWrittenByFramedata (zero duplication/corruption!).
const char* const kRamPatchDllNames[] = {
    "replay.dll",
    "dcbossrush.dll",
    "trainlab.dll",
    "roomtrain.dll",
    "hitbox.dll",
    "savestate.dll",
    "dcreborn.dll",
    "dckeys.dll",
    "rapidreverse.dll",
    "dpadmove.dll",
    "maintenance.dll",
    "taskicon.dll",
    "tag2v2.dll",
    "trainsel.dll",
    "gamemode.dll",
    "titlebgm.dll",
    "spectate.dll",
};

// Verified prologues from BLEACH_Rebirth_of_Souls.exe
constexpr uintptr_t kExeRvaEngineStringCtor = 0x8DFE0;
constexpr uint8_t kSigEngineStringCtor[16] = {
    0x48, 0x89, 0x5C, 0x24, 0x10, 0x48, 0x89, 0x6C,
    0x24, 0x18, 0x48, 0x89, 0x4C, 0x24, 0x08, 0x56
};

constexpr uintptr_t kExeRvaSetRowText = 0x308070;
constexpr uint8_t kSigSetRowText[16] = {
    0x83, 0xFA, 0x17, 0x0F, 0x87, 0x88, 0x00, 0x00,
    0x00, 0x48, 0x89, 0x5C, 0x24, 0x08, 0x57, 0x48
};

// CUiBase::SetDirectText (vtable[+0x328]): called directly by framedata.dll, roomtrain.dll,
// dcbossrush.dll, tag2v2.dll, trainsel.dll, and dcreborn.dll!
constexpr uintptr_t kExeRvaUiBaseSetDirectText = 0x2247F0;
constexpr uint8_t kSigUiBaseSetDirectText[24] = {
    0x48, 0x89, 0x5C, 0x24, 0x08, 0x48, 0x89, 0x74,
    0x24, 0x10, 0x57, 0x48, 0x83, 0xEC, 0x20, 0x48,
    0x8B, 0xF2, 0x48, 0x81, 0xC1, 0x08, 0x07, 0x00
};

// Pause-menu row text wrapper (EXE+0x3583D0): called directly by hitbox.dll (3 sites,
// including "Hitbox Display: %s") and roomtrain.dll (4 sites), forwarding internally to
// vtable[+0x328] -> CUiBase::SetDirectText!
constexpr uintptr_t kExeRvaPauseMenuSetRowText = 0x3583D0;
constexpr uint8_t kSigPauseMenuSetRowText[24] = {
    0x41, 0x83, 0xF8, 0x1E, 0x0F, 0x87, 0xFD, 0x00,
    0x00, 0x00, 0x48, 0x89, 0x5C, 0x24, 0x08, 0x48,
    0x89, 0x6C, 0x24, 0x10, 0x48, 0x89, 0x74, 0x24
};

// Unique .text byte signatures for dcbossrush.dll & online.dll (RVA-independent so hooks survive ReBalance updates!)
constexpr uint8_t kSigDcbossrushMeasureText[24] = {
    0x41, 0x54, 0x55, 0x57, 0x56, 0x53, 0x48, 0x81,
    0xEC, 0xA0, 0x02, 0x00, 0x00, 0x0F, 0x29, 0xB4,
    0x24, 0x90, 0x02, 0x00, 0x00, 0x41, 0x8D, 0x41
};

constexpr uint8_t kSigDcbossrushDrawBanner[28] = {
    0x41, 0x57, 0x41, 0x56, 0x41, 0x55, 0x41, 0x54,
    0x55, 0x57, 0x56, 0x53, 0x48, 0x81, 0xEC, 0xD8,
    0x00, 0x00, 0x00, 0x0F, 0x29, 0xB4, 0x24, 0xA0,
    0x00, 0x00, 0x00, 0x0F
};

constexpr uint8_t kSigDcbossrushDrawParagraph[28] = {
    0x41, 0x57, 0x41, 0x56, 0x41, 0x55, 0x41, 0x54,
    0x55, 0x57, 0x56, 0x53, 0x48, 0x81, 0xEC, 0x18,
    0x03, 0x00, 0x00, 0x0F, 0x29, 0xB4, 0x24, 0x70,
    0x02, 0x00, 0x00, 0x0F
};

constexpr uint8_t kSigDcbossrushDrawMain[28] = {
    0x41, 0x57, 0x41, 0x56, 0x41, 0x55, 0x41, 0x54,
    0x55, 0x57, 0x56, 0x53, 0x48, 0x81, 0xEC, 0x48,
    0x09, 0x00, 0x00, 0x0F, 0x29, 0xB4, 0x24, 0xD0,
    0x08, 0x00, 0x00, 0x0F
};

constexpr uint8_t kSigDcbossrushDrawWrapped[28] = {
    0x41, 0x57, 0x41, 0x56, 0x41, 0x55, 0x41, 0x54,
    0x55, 0x57, 0x56, 0x53, 0x48, 0x81, 0xEC, 0x08,
    0x09, 0x00, 0x00, 0x0F, 0x29, 0xB4, 0x24, 0x90,
    0x08, 0x00, 0x00, 0x0F
};

// framedata.dll!FormatAll8Lines (RVA 0xA930): fills the 8 static HUD line buffers
// (Startup, Active, Recovery, Advantage, Fighting Spirit, Combo FS, Spiritual Power, Combo SP).
constexpr uint8_t kSigFramedataFormatLines[24] = {
    0x55, 0x56, 0x57, 0x48, 0x83, 0xEC, 0x70, 0x48,
    0x8D, 0x6C, 0x24, 0x70, 0x48, 0x63, 0x05, 0xAD,
    0x1F, 0x05, 0x00, 0x48, 0x69, 0xC8, 0xA0, 0x04
};

// replay.dll!DrawTextWide (RVA 0x21BE0): renders Extras pages (Balance Changes, Gamemodes Rules,
// Model Gallery, Replays) using Font\ru_RU\binary_01.bin (falling back to GDI DrawTextW).
// Balance Changes / Gamemodes Rules pass Latin-1 zero-extended UTF-8 bytes as wchar_t[80];
// hooking DrawTextWide repairs them to true UTF-16LE Cyrillic BEFORE native font lookup!
constexpr uint8_t kSigReplayDrawTextWide[24] = {
    0x55, 0x41, 0x57, 0x41, 0x56, 0x41, 0x55, 0x41,
    0x54, 0x56, 0x57, 0x53, 0x48, 0x81, 0xEC, 0x48,
    0x02, 0x00, 0x00, 0x48, 0x8D, 0xAC, 0x24, 0x80
};

// replay.dll!WrapLine (RVA 0x351A0): wraps balance_changes.txt / gamemodes_rules.txt lines into
// char g_lines[0x800][80] during BrosPluginInit(). Stock code measures each UTF-8 byte as an ASCII
// char (wrapping Russian ~2x too narrow and risking mid-UTF-8 cuts at byte 79).
constexpr uint8_t kSigReplayWrapLine[48] = {
    0x55, 0x41, 0x57, 0x41, 0x56, 0x41, 0x55, 0x41,
    0x54, 0x56, 0x57, 0x53, 0x48, 0x81, 0xEC, 0x98,
    0x00, 0x00, 0x00, 0x48, 0x8D, 0xAC, 0x24, 0x80,
    0x00, 0x00, 0x00, 0x44, 0x0F, 0x29, 0x4D, 0x00,
    0x44, 0x0F, 0x29, 0x45, 0xF0, 0x0F, 0x29, 0x7D,
    0xE0, 0x0F, 0x29, 0x75, 0xD0, 0x45, 0x89, 0xCE
};

// dcreborn.dll!TitleVersion (RVA 0x27E0, 138 bytes): hooked ONLY in Stage 2 (post BrosPluginInit)
// to display "Версия русификатора 1.2" directly beneath the game/mod version line on the title screen
// ("ReBalance of Souls V2.0\nВерсия русификатора 1.2", rendered via EXE font00 = Font\ru_RU\binary_00.bin).
// Masked opcode signature across +0x00..+0x33 tolerates .bss/.data displacement shifts while still
// requiring an EXACTLY UNIQUE match (count == 1) in .text + dual-site RIP-relative pointer cross-checks.
constexpr const char* kRuLocalizationVersionLabel =
    "\xD0\x92\xD0\xB5\xD1\x80\xD1\x81\xD0\xB8\xD1\x8F "
    "\xD1\x80\xD1\x83\xD1\x81\xD0\xB8\xD1\x84\xD0\xB8\xD0\xBA\xD0\xB0\xD1\x82\xD0\xBE\xD1\x80\xD0\xB0 1.2";

constexpr uint8_t kSigDcrebornTitleVersion[52] = {
    0x48, 0x83, 0xEC, 0x58,                         // +0x00: sub rsp, 0x58
    0x80, 0x3D, 0x00, 0x00, 0x00, 0x00, 0x00,       // +0x04: cmp byte ptr [rip+disp32], 0  (g_title)
    0x49, 0x89, 0xC9,                               // +0x0B: mov r9, rcx
    0x74, 0x16,                                     // +0x0E: je +0x16
    0x48, 0x8B, 0x05, 0x00, 0x00, 0x00, 0x00,       // +0x10: mov rax, [rip+disp32]         (g_fnStrInitSlot)
    0x48, 0x85, 0xC0,                               // +0x17: test rax, rax
    0x74, 0x0A,                                     // +0x1A: je +0x0A
    0x48, 0x83, 0x3D, 0x00, 0x00, 0x00, 0x00, 0x00, // +0x1C: cmp qword ptr [rip+disp32], 0 (g_fnStrFreeSlot)
    0x75, 0x12,                                     // +0x24: jne +0x12
    0x4C, 0x89, 0xC9,                               // +0x26: mov rcx, r9
    0x48, 0x83, 0xC4, 0x58,                         // +0x29: add rsp, 0x58
    0x48, 0xFF, 0x25, 0x00, 0x00, 0x00, 0x00        // +0x2D: jmp qword ptr [rip+disp32]    (g_origAssignSlot)
};

constexpr uint8_t kMaskDcrebornTitleVersion[52] = {
    0xFF, 0xFF, 0xFF, 0xFF,
    0xFF, 0xFF, 0x00, 0x00, 0x00, 0x00, 0xFF,
    0xFF, 0xFF, 0xFF,
    0xFF, 0xFF,
    0xFF, 0xFF, 0xFF, 0x00, 0x00, 0x00, 0x00,
    0xFF, 0xFF, 0xFF,
    0xFF, 0xFF,
    0xFF, 0xFF, 0xFF, 0x00, 0x00, 0x00, 0x00, 0xFF,
    0xFF, 0xFF,
    0xFF, 0xFF, 0xFF,
    0xFF, 0xFF, 0xFF, 0xFF,
    0xFF, 0xFF, 0xFF, 0x00, 0x00, 0x00, 0x00
};

struct FramedataLineBuf {
    char* ptr = nullptr;
    size_t cap = 0;
};
constexpr size_t kMaxFramedataLineBufs = 16;
FramedataLineBuf g_fdLineBufs[kMaxFramedataLineBufs];
std::atomic<size_t> g_fdLineBufCount{0};

struct ReplayWrapGlobals {
    int* totalLines = nullptr;
    char (*lines)[80] = nullptr;
    const float* glyphWidths = nullptr;
    uint8_t* lineFlags = nullptr;
};
ReplayWrapGlobals g_replayWrapGlobals{};
std::atomic<bool> g_replayWrapHooked{false};
std::atomic<bool> g_replayWrapReady{false};
std::atomic<bool> g_replayDrawHooked{false};

using FnTamStrInit = void*(__fastcall*)(void*, const char*, size_t);
using FnTamStrFree = void(__fastcall*)(void*);
using FnTamStrAssign = void*(__fastcall*)(void*, void*);

struct DcrebornTitleGlobals {
    const char* titleBuf = nullptr;
    FnTamStrInit* fnStrInitSlot = nullptr;
    FnTamStrFree* fnStrFreeSlot = nullptr;
    FnTamStrAssign* origAssignSlot = nullptr;
};
DcrebornTitleGlobals g_dcTitle{};
std::atomic<bool> g_dcrebornTitleHooked{false};
std::atomic<bool> g_dcrebornTitleReady{false};

// Trampolines
using FnLoadLibraryA = HMODULE(WINAPI*)(LPCSTR);
using FnLoadLibraryW = HMODULE(WINAPI*)(LPCWSTR);
using FnLoadLibraryExA = HMODULE(WINAPI*)(LPCSTR, HANDLE, DWORD);
using FnLoadLibraryExW = HMODULE(WINAPI*)(LPCWSTR, HANDLE, DWORD);
using FnDrawTextW = int(WINAPI*)(HDC, LPCWSTR, int, LPRECT, UINT);
using FnTextOutW = BOOL(WINAPI*)(HDC, int, int, LPCWSTR, int);
using FnGetTextExtentPoint32W = BOOL(WINAPI*)(HDC, LPCWSTR, int, LPSIZE);
using FnSetWindowTextW = BOOL(WINAPI*)(HWND, LPCWSTR);
using FnMessageBoxW = int(WINAPI*)(HWND, LPCWSTR, LPCWSTR, UINT);
using FnMultiByteToWideChar = int(WINAPI*)(UINT, DWORD, LPCCH, int, LPWSTR, int);
using FnEngineStringCtor = void*(__fastcall*)(void*, const char*, size_t);
using FnSetRowText = void(__fastcall*)(void*, uint32_t, const char*);
using FnUiBaseSetDirectText = void(__fastcall*)(void*, const char*, uint32_t, uint8_t);
using FnDcbossrushMeasure = float(__fastcall*)(void*, const char*, float, int);
using FnDcbossrushDraw = void(__fastcall*)(void*, const char*, float, float, uint64_t);
using FnDcbossrushDrawParagraph = float(__fastcall*)(void*, const char*, float, float, uint64_t, uint64_t, uint64_t, uint64_t, uint64_t, uint64_t, uint64_t, uint64_t, uint64_t, uint64_t);
using FnDcbossrushDrawMain = float(__fastcall*)(void*, const char*, float, float, uint64_t, uint64_t, uint64_t, uint64_t, uint64_t, uint64_t, uint64_t, uint64_t);
using FnDcbossrushDrawWrapped = float(__fastcall*)(void*, const char*, float, float, uint64_t, uint64_t, uint64_t, uint64_t, uint64_t, uint64_t, uint64_t, uint64_t);
using FnFramedataFormatLines = void(__fastcall*)();
using FnReplayDrawTextWide = void(__fastcall*)(void*, const wchar_t*, int, int, int, int, float, uint32_t, int);
using FnReplayWrapLine = void(__fastcall*)(void*, int, const char*, int);
using FnDcrebornTitleVersion = void*(__fastcall*)(void*, void*);

FnLoadLibraryA g_origLoadLibraryA = nullptr;
FnLoadLibraryW g_origLoadLibraryW = nullptr;
FnLoadLibraryExA g_origLoadLibraryExA = nullptr;
FnLoadLibraryExW g_origLoadLibraryExW = nullptr;
FnDrawTextW g_origDrawTextW = nullptr;
FnTextOutW g_origTextOutW = nullptr;
FnGetTextExtentPoint32W g_origGetTextExtentPoint32W = nullptr;
FnSetWindowTextW g_origSetWindowTextW = nullptr;
FnMessageBoxW g_origMessageBoxW = nullptr;
FnMultiByteToWideChar g_origMultiByteToWideChar = nullptr;
FnEngineStringCtor g_origEngineStringCtor = nullptr;
FnSetRowText g_origSetRowText = nullptr;
FnUiBaseSetDirectText g_origUiBaseSetDirectText = nullptr;
FnUiBaseSetDirectText g_origPauseMenuSetRowText = nullptr;
FnDcbossrushMeasure g_origDcbossrushMeasure = nullptr;
FnDcbossrushDraw g_origDcbossrushDraw = nullptr;
FnDcbossrushDrawParagraph g_origDcbossrushDrawParagraph = nullptr;
FnDcbossrushDrawMain g_origDcbossrushDrawMain = nullptr;
FnDcbossrushDrawWrapped g_origDcbossrushDrawWrapped = nullptr;
FnFramedataFormatLines g_origFramedataFormatLines = nullptr;
FnReplayDrawTextWide g_origReplayDrawTextWide = nullptr;
FnReplayWrapLine g_origReplayWrapLine = nullptr;
FnDcrebornTitleVersion g_origDcrebornTitleVersion = nullptr;

std::string ToLowerAscii(std::string_view s) {
    std::string out(s);
    for (char& c : out) {
        if (c >= 'A' && c <= 'Z') c = static_cast<char>(c - 'A' + 'a');
    }
    return out;
}

bool IsRamPatchUiDll(const std::string& lowerName) {
    for (const char* name : kRamPatchDllNames) {
        if (lowerName == name) return true;
    }
    return false;
}

bool IsTrackedUiPluginDll(const std::string& lowerName) {
    for (const char* name : kUiPluginDllNames) {
        if (lowerName == name) return true;
    }
    return false;
}

// Scan executable section(s) of a PE module for an EXACTLY UNIQUE byte sequence.
// Returns nullptr if 0 or >=2 matches are found so wrong targets can never be hooked.
void* FindUniquePatternInTextSection(
    uintptr_t base,
    size_t imageSize,
    const uint8_t* sig,
    size_t sigLen,
    uintptr_t* outRva = nullptr) {
    if (!base || !sig || sigLen == 0) return nullptr;
    auto* dos = reinterpret_cast<const IMAGE_DOS_HEADER*>(base);
    if (dos->e_magic != IMAGE_DOS_SIGNATURE) return nullptr;
    auto* nt = reinterpret_cast<const IMAGE_NT_HEADERS*>(base + dos->e_lfanew);
    if (nt->Signature != IMAGE_NT_SIGNATURE) return nullptr;

    auto* sec = IMAGE_FIRST_SECTION(nt);
    const WORD nSec = nt->FileHeader.NumberOfSections;

    void* found = nullptr;
    size_t matchCount = 0;

    for (WORD i = 0; i < nSec; ++i) {
        if ((sec[i].Characteristics & IMAGE_SCN_MEM_EXECUTE) == 0) continue;
        uintptr_t va = base + sec[i].VirtualAddress;
        size_t sz = sec[i].Misc.VirtualSize ? sec[i].Misc.VirtualSize : sec[i].SizeOfRawData;
        if (va + sz > base + imageSize || sz < sigLen) continue;

        const auto* bytes = reinterpret_cast<const uint8_t*>(va);
        const size_t limit = sz - sigLen;
        for (size_t pos = 0; pos <= limit; ++pos) {
            if (bytes[pos] == sig[0] && std::memcmp(bytes + pos, sig, sigLen) == 0) {
                ++matchCount;
                if (matchCount == 1) {
                    found = const_cast<uint8_t*>(bytes + pos);
                    if (outRva) *outRva = sec[i].VirtualAddress + pos;
                } else {
                    if (outRva) *outRva = 0;
                    return nullptr; // Ambiguous — refuse to hook!
                }
            }
        }
    }
    return (matchCount == 1) ? found : nullptr;
}

// Scan executable section(s) of a PE module for an EXACTLY UNIQUE masked byte sequence
// (where (byte & mask[k]) == sig[k]). Returns nullptr if 0 or >=2 matches are found.
void* FindUniqueMaskedPatternInTextSection(
    uintptr_t base,
    size_t imageSize,
    const uint8_t* sig,
    const uint8_t* mask,
    size_t sigLen,
    uintptr_t* outRva = nullptr) {
    if (!base || !sig || !mask || sigLen == 0) return nullptr;
    auto* dos = reinterpret_cast<const IMAGE_DOS_HEADER*>(base);
    if (dos->e_magic != IMAGE_DOS_SIGNATURE) return nullptr;
    auto* nt = reinterpret_cast<const IMAGE_NT_HEADERS*>(base + dos->e_lfanew);
    if (nt->Signature != IMAGE_NT_SIGNATURE) return nullptr;

    auto* sec = IMAGE_FIRST_SECTION(nt);
    const WORD nSec = nt->FileHeader.NumberOfSections;

    void* found = nullptr;
    size_t matchCount = 0;

    for (WORD i = 0; i < nSec; ++i) {
        if ((sec[i].Characteristics & IMAGE_SCN_MEM_EXECUTE) == 0) continue;
        uintptr_t va = base + sec[i].VirtualAddress;
        size_t sz = sec[i].Misc.VirtualSize ? sec[i].Misc.VirtualSize : sec[i].SizeOfRawData;
        if (va + sz > base + imageSize || sz < sigLen) continue;

        const auto* bytes = reinterpret_cast<const uint8_t*>(va);
        const size_t limit = sz - sigLen;
        for (size_t pos = 0; pos <= limit; ++pos) {
            if ((bytes[pos] & mask[0]) != sig[0]) continue;
            bool ok = true;
            for (size_t k = 1; k < sigLen; ++k) {
                if ((bytes[pos + k] & mask[k]) != sig[k]) {
                    ok = false;
                    break;
                }
            }
            if (ok) {
                ++matchCount;
                if (matchCount == 1) {
                    found = const_cast<uint8_t*>(bytes + pos);
                    if (outRva) *outRva = sec[i].VirtualAddress + pos;
                } else {
                    if (outRva) *outRva = 0;
                    return nullptr; // Ambiguous — refuse to hook!
                }
            }
        }
    }
    return (matchCount == 1) ? found : nullptr;
}

bool VerifyBytesSafe(const void* addr, const uint8_t* expected, size_t len) {
    if (!addr || !expected || len == 0) return false;
    MEMORY_BASIC_INFORMATION mbi{};
    if (!VirtualQuery(addr, &mbi, sizeof(mbi))) return false;
    if (mbi.State != MEM_COMMIT) return false;
    constexpr DWORD kReadMask = PAGE_READONLY | PAGE_READWRITE | PAGE_EXECUTE_READ | PAGE_EXECUTE_READWRITE | PAGE_EXECUTE_WRITECOPY | PAGE_WRITECOPY;
    if ((mbi.Protect & kReadMask) == 0 || (mbi.Protect & PAGE_GUARD)) return false;
    auto start = reinterpret_cast<uintptr_t>(addr);
    auto regionEnd = reinterpret_cast<uintptr_t>(mbi.BaseAddress) + mbi.RegionSize;
    if (start + len > regionEnd) return false;
    return std::memcmp(addr, expected, len) == 0;
}

// Parse a printf format string into literal segments and specifier types.
// Unescapes "%%" into literal "%" so it matches post-formatted runtime strings!
bool ParseTemplateString(
    const std::string& fmt,
    std::vector<std::string>& outLiterals,
    std::vector<SpecKind>& outSpecs,
    bool& outHasLiteralPercent) {
    outLiterals.clear();
    outSpecs.clear();
    outHasLiteralPercent = false;

    std::string curLit;
    size_t i = 0;
    const size_t n = fmt.size();
    while (i < n) {
        if (fmt[i] != '%') {
            curLit.push_back(fmt[i++]);
            continue;
        }
        if (i + 1 < n && fmt[i + 1] == '%') {
            curLit.push_back('%');
            outHasLiteralPercent = true;
            i += 2;
            continue;
        }
        // Parse printf format specifier: %[flags][width][.prec][length]conv
        size_t j = i + 1;
        while (j < n && (fmt[j] == '-' || fmt[j] == '+' || fmt[j] == ' ' || fmt[j] == '#' || fmt[j] == '0')) ++j;
        while (j < n && fmt[j] >= '0' && fmt[j] <= '9') ++j;
        if (j < n && fmt[j] == '.') {
            ++j;
            while (j < n && fmt[j] >= '0' && fmt[j] <= '9') ++j;
        }
        while (j < n && (fmt[j] == 'l' || fmt[j] == 'h' || fmt[j] == 'z')) ++j;
        if (j >= n) {
            curLit.push_back(fmt[i++]);
            continue;
        }
        char conv = fmt[j];
        SpecKind sk{};
        bool recognized = true;
        if (conv == 's' || conv == 'S' || conv == 'c') sk = SpecKind::String;
        else if (conv == 'd' || conv == 'i' || conv == 'u') sk = SpecKind::Int;
        else if (conv == 'x' || conv == 'X' || conv == 'p') sk = SpecKind::Hex;
        else if (conv == 'f' || conv == 'g' || conv == 'e' || conv == 'F') sk = SpecKind::Float;
        else recognized = false;

        if (!recognized) {
            curLit.push_back(fmt[i++]);
            continue;
        }
        outLiterals.push_back(std::move(curLit));
        curLit.clear();
        outSpecs.push_back(sk);
        i = j + 1;
    }
    outLiterals.push_back(std::move(curLit));
    return !outSpecs.empty();
}

bool ValidateCapturedArg(std::string_view arg, SpecKind kind) {
    if (arg.empty()) return kind == SpecKind::String;
    if (kind == SpecKind::Int) {
        size_t start = (arg[0] == '-' || arg[0] == '+') ? 1 : 0;
        if (start >= arg.size()) return false;
        for (size_t i = start; i < arg.size(); ++i) {
            if (arg[i] < '0' || arg[i] > '9') return false;
        }
        return true;
    }
    if (kind == SpecKind::Hex) {
        size_t start = 0;
        if (arg.size() >= 2 && arg[0] == '0' && (arg[1] == 'x' || arg[1] == 'X')) start = 2;
        if (start >= arg.size()) return false;
        for (size_t i = start; i < arg.size(); ++i) {
            char c = arg[i];
            bool ok = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F');
            if (!ok) return false;
        }
        return true;
    }
    if (kind == SpecKind::Float) {
        bool hasDigit = false;
        for (size_t i = 0; i < arg.size(); ++i) {
            char c = arg[i];
            if (c >= '0' && c <= '9') hasDigit = true;
            else if (c == '.' || c == '-' || c == '+') continue;
            else return false;
        }
        return hasDigit;
    }
    return true;
}

bool MatchTemplatePartsRec(
    const std::vector<std::string>& literals,
    const std::vector<SpecKind>& specs,
    const std::string& input,
    size_t litIdx,
    size_t pos,
    std::vector<std::string>& captures,
    int& stepsLeft) {
    if (--stepsLeft <= 0) return false;
    const size_t nSpecs = specs.size();
    if (litIdx == nSpecs) {
        return pos == input.size();
    }

    const std::string& nextLit = literals[litIdx + 1];
    SpecKind sk = specs[litIdx];

    if (litIdx + 1 == nSpecs && nextLit.empty()) {
        std::string_view cap(input.data() + pos, input.size() - pos);
        if (!ValidateCapturedArg(cap, sk)) return false;
        captures.emplace_back(cap);
        return true;
    }

    if (nextLit.empty()) {
        // Adjacent specifiers with no literal between them (e.g. "%s%d", "+%d%s", "%s%s%s"):
        SpecKind nextSk = specs[litIdx + 1];
        if (sk == SpecKind::String && nextSk == SpecKind::String) {
            captures.emplace_back();
            if (MatchTemplatePartsRec(literals, specs, input, litIdx + 1, pos, captures, stepsLeft)) {
                return true;
            }
            captures.pop_back();
            return false;
        }
        if (sk != SpecKind::String) {
            size_t maxEnd = pos;
            while (maxEnd < input.size() && maxEnd - pos < 32) {
                std::string_view cand(input.data() + pos, (maxEnd + 1) - pos);
                if (!ValidateCapturedArg(cand, sk)) {
                    if (maxEnd == pos && (input[maxEnd] == '+' || input[maxEnd] == '-' || input[maxEnd] == '.')) {
                        ++maxEnd;
                        continue;
                    }
                    break;
                }
                ++maxEnd;
            }
            for (size_t end = maxEnd; end > pos && stepsLeft > 0; --end) {
                std::string_view cap(input.data() + pos, end - pos);
                if (ValidateCapturedArg(cap, sk)) {
                    captures.emplace_back(cap);
                    if (MatchTemplatePartsRec(literals, specs, input, litIdx + 1, end, captures, stepsLeft)) {
                        return true;
                    }
                    captures.pop_back();
                }
            }
            return false;
        }
        // String specifier followed immediately by numeric/hex specifier (e.g. "Advantage : %s%d (%s)"):
        size_t maxSplit = std::min(input.size(), pos + 48);
        for (size_t split = pos; split < maxSplit && stepsLeft > 0; ++split) {
            char c = input[split];
            bool canStartNum = (c >= '0' && c <= '9') || c == '+' || c == '-' || c == '.' ||
                               (nextSk == SpecKind::Hex && ((c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F')));
            if (!canStartNum) continue;
            captures.emplace_back(input.data() + pos, split - pos);
            if (MatchTemplatePartsRec(literals, specs, input, litIdx + 1, split, captures, stepsLeft)) {
                return true;
            }
            captures.pop_back();
        }
        return false;
    }

    size_t searchPos = pos;
    while (stepsLeft > 0) {
        size_t found = input.find(nextLit, searchPos);
        if (found == std::string::npos) return false;
        std::string_view cap(input.data() + pos, found - pos);
        if (ValidateCapturedArg(cap, sk)) {
            captures.emplace_back(cap);
            if (MatchTemplatePartsRec(literals, specs, input, litIdx + 1, found + nextLit.size(), captures, stepsLeft)) {
                return true;
            }
            captures.pop_back();
        }
        searchPos = found + 1;
    }
    return false;
}

bool MatchTemplateRec(
    const CompiledTemplate& tpl,
    const std::string& input,
    size_t litIdx,
    size_t pos,
    std::vector<std::string>& captures) {
    int stepsLeft = 64;
    return MatchTemplatePartsRec(tpl.enLiterals, tpl.enSpecs, input, litIdx, pos, captures, stepsLeft);
}

bool LookupExactUtf8Only(
    const std::string& s,
    const std::string& dllLower,
    std::string& outRu) {
    if (!dllLower.empty()) {
        auto dit = g_perDllUtf8.find(dllLower);
        if (dit != g_perDllUtf8.end()) {
            auto it = dit->second.find(s);
            if (it != dit->second.end()) {
                outRu = it->second;
                return true;
            }
        }
    }
    auto it = g_exactUtf8.find(s);
    if (it != g_exactUtf8.end()) {
        outRu = it->second;
        return true;
    }
    return false;
}

std::string PostProcessForDll(const std::string& ru, const std::string& dllLower) {
    if (dllLower == "dcbossrush.dll") {
        return NormalizeDcbossrushPunctuation(ru);
    }
    return ru;
}

// Lock-free O(1)-pruned immediate-caller lookup (~2 ns, ZERO SRWLOCK, ZERO RtlCaptureStackBackTrace, ZERO OS Loader Lock!).
// Used on hot EXE text hooks (EngineStringCtor, SetRowText, CUiBase::SetDirectText) so engine battle-loading
// calls never stall and never walk past BLEACH_Rebirth_of_Souls.exe into a hooking plugin!
const char* FindImmediateCallerUiDll(void* retAddr) {
    uint32_t cnt = g_fastUiModCount.load(std::memory_order_acquire);
    if (cnt == 0) return nullptr;
    auto addr = reinterpret_cast<uintptr_t>(retAddr);
    if (addr < g_fastUiMinAddr.load(std::memory_order_relaxed) ||
        addr >= g_fastUiMaxAddr.load(std::memory_order_relaxed)) {
        return nullptr;
    }
    for (uint32_t i = 0; i < cnt; ++i) {
        if (addr >= g_fastUiMods[i].start && addr < g_fastUiMods[i].end) {
            return g_fastUiMods[i].lowerName;
        }
    }
    return nullptr;
}

bool IsInFastSysMod(uintptr_t addr) {
    uint32_t cnt = g_fastSysModCount.load(std::memory_order_acquire);
    for (uint32_t i = 0; i < cnt; ++i) {
        if (addr >= g_fastSysMods[i].start && addr < g_fastSysMods[i].end) {
            return true;
        }
    }
    return false;
}

// Lock-free Win32 API caller lookup (for MultiByteToWideChar, DrawTextW, TextOutW, etc.):
// Checks immediate return address first; only if immediate caller is a Win32 thunk DLL (e.g. kernel32 -> kernelbase),
// inspects up to 4 frames and STOPS AT THE FIRST NON-SYSTEM FRAME (never walking past EXE into a plugin!).
const char* FindWin32CallerUiDll(void* retAddr) {
    if (const char* direct = FindImmediateCallerUiDll(retAddr)) {
        return direct;
    }
    auto addr0 = reinterpret_cast<uintptr_t>(retAddr);
    if (!IsInFastSysMod(addr0)) {
        return nullptr; // Immediate caller is EXE or a non-UI DLL -> instant O(1) reject!
    }
    void* frames[4] = {};
    USHORT n = RtlCaptureStackBackTrace(2, 4, frames, nullptr);
    for (USHORT i = 0; i < n; ++i) {
        auto a = reinterpret_cast<uintptr_t>(frames[i]);
        if (a == 0) continue;
        if (IsInFastSysMod(a)) continue;
        return FindImmediateCallerUiDll(frames[i]);
    }
    return nullptr;
}

void SeedFastSysModules() {
    const wchar_t* kSysNames[] = {
        L"kernel32.dll", L"kernelbase.dll", L"user32.dll", L"gdi32.dll",
        L"gdi32full.dll", L"win32u.dll", L"ucrtbase.dll", L"msvcrt.dll",
        L"ntdll.dll", L"xinput9_1_0.dll",
    };
    uint32_t idx = 0;
    for (const wchar_t* nm : kSysNames) {
        if (idx >= kMaxFastSysMods) break;
        HMODULE hm = GetModuleHandleW(nm);
        if (!hm) continue;
        auto base = reinterpret_cast<uintptr_t>(hm);
        auto* dos = reinterpret_cast<const IMAGE_DOS_HEADER*>(base);
        if (dos->e_magic != IMAGE_DOS_SIGNATURE) continue;
        auto* nt = reinterpret_cast<const IMAGE_NT_HEADERS*>(base + dos->e_lfanew);
        if (nt->Signature != IMAGE_NT_SIGNATURE) continue;
        g_fastSysMods[idx].start = base;
        g_fastSysMods[idx].end = base + nt->OptionalHeader.SizeOfImage;
        ++idx;
    }
    g_fastSysModCount.store(idx, std::memory_order_release);
}

bool LooksLikeFilePathUtf8(const char* s, size_t len) {
    if (len >= 3 && ((s[0] >= 'A' && s[0] <= 'Z') || (s[0] >= 'a' && s[0] <= 'z')) && s[1] == ':' &&
        (s[2] == '\\' || s[2] == '/')) {
        return true;
    }
    if (len >= 2 && s[0] == '\\' && s[1] == '\\') return true;
    if (len >= 4) {
        const char* ext = s + len - 4;
        if (_strnicmp(ext, ".png", 4) == 0 || _strnicmp(ext, ".txt", 4) == 0 ||
            _strnicmp(ext, ".ttf", 4) == 0 || _strnicmp(ext, ".bin", 4) == 0 ||
            _strnicmp(ext, ".lds", 4) == 0 || _strnicmp(ext, ".dll", 4) == 0 ||
            _strnicmp(ext, ".exe", 4) == 0 || _strnicmp(ext, ".cat", 4) == 0 ||
            _strnicmp(ext, ".npc", 4) == 0) {
            return true;
        }
    }
    return false;
}

// Determine whether an English literal is safe for In-RAM .rdata LEA/pointer redirection.
// Short/single-word tokens that might double as config keys are left to runtime output hooks!
bool IsSafeForInRamPatch(const std::string& en) {
    if (en.size() < 6) return false;
    if (en[0] == '%' || en[0] == '.' || en[0] == '\\' || en[0] == '/') return false;
    // Never patch file paths or printf-only tokens
    if (en.find(".txt") != std::string::npos ||
        en.find(".dll") != std::string::npos ||
        en.find(".cat") != std::string::npos ||
        en.find(".png") != std::string::npos ||
        en.find(".bin") != std::string::npos ||
        en.find(".lds") != std::string::npos ||
        en.find(".ttf") != std::string::npos ||
        en.find(".json") != std::string::npos ||
        en.find("ReBalanceOfSouls") != std::string::npos ||
        en.find("Font\\") != std::string::npos) {
        return false;
    }
    // Must contain at least a space, punctuation, colon, pipe, or color tag so it isn't a bare identifier/key!
    bool hasPhraseMarker = false;
    for (char c : en) {
        if (c == ' ' || c == ':' || c == '|' || c == '?' || c == '!' || c == '<' || c == '(' || c == '\n') {
            hasPhraseMarker = true;
            break;
        }
    }
    if (!hasPhraseMarker) return false;
    return true;
}

// Allocate RW memory strictly within +/- 0x70000000 (< 2GB) of targetBase so rel32 LEA always fits!
void* AllocWithinRel32Range(uintptr_t targetBase, size_t targetSize, size_t allocSize) {
    SYSTEM_INFO si{};
    GetSystemInfo(&si);
    size_t gran = si.dwAllocationGranularity ? si.dwAllocationGranularity : 65536;
    allocSize = (allocSize + gran - 1) & ~(gran - 1);

    constexpr int64_t kMaxSpan = 0x70000000LL; // Safely inside +/- 2GB
    uintptr_t minAddr = reinterpret_cast<uintptr_t>(si.lpMinimumApplicationAddress);
    uintptr_t maxAddr = reinterpret_cast<uintptr_t>(si.lpMaximumApplicationAddress);

    uintptr_t loLimit = (targetBase > static_cast<uintptr_t>(kMaxSpan))
                            ? (targetBase - static_cast<uintptr_t>(kMaxSpan))
                            : minAddr;
    if (loLimit < minAddr) loLimit = minAddr;

    uintptr_t hiLimit = targetBase + targetSize + static_cast<uintptr_t>(kMaxSpan);
    if (hiLimit > maxAddr || hiLimit < targetBase) hiLimit = maxAddr;

    // Search upward from module end first
    uintptr_t cur = ((targetBase + targetSize + gran - 1) & ~(gran - 1));
    while (cur < hiLimit) {
        MEMORY_BASIC_INFORMATION mbi{};
        if (!VirtualQuery(reinterpret_cast<void*>(cur), &mbi, sizeof(mbi))) break;
        if (mbi.State == MEM_FREE && mbi.RegionSize >= allocSize) {
            uintptr_t aligned = (reinterpret_cast<uintptr_t>(mbi.BaseAddress) + gran - 1) & ~(gran - 1);
            if (aligned + allocSize <= reinterpret_cast<uintptr_t>(mbi.BaseAddress) + mbi.RegionSize &&
                aligned + allocSize <= hiLimit) {
                void* p = VirtualAlloc(reinterpret_cast<void*>(aligned), allocSize, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE);
                if (p) return p;
            }
        }
        uintptr_t next = reinterpret_cast<uintptr_t>(mbi.BaseAddress) + mbi.RegionSize;
        if (next <= cur) break;
        cur = next;
    }

    // Search downward from module start
    cur = targetBase;
    while (cur > loLimit + gran) {
        uintptr_t probe = (cur > gran) ? (cur - gran) : loLimit;
        MEMORY_BASIC_INFORMATION mbi{};
        if (!VirtualQuery(reinterpret_cast<void*>(probe), &mbi, sizeof(mbi))) break;
        if (mbi.State == MEM_FREE && mbi.RegionSize >= allocSize) {
            uintptr_t regStart = reinterpret_cast<uintptr_t>(mbi.BaseAddress);
            uintptr_t regEnd = regStart + mbi.RegionSize;
            uintptr_t cand = (regEnd - allocSize) & ~(gran - 1);
            if (cand >= regStart && cand >= loLimit) {
                void* p = VirtualAlloc(reinterpret_cast<void*>(cand), allocSize, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE);
                if (p) return p;
            }
        }
        uintptr_t base = reinterpret_cast<uintptr_t>(mbi.BaseAddress);
        if (base == 0 || base >= cur) break;
        cur = base;
    }

    return nullptr;
}

// RAM-only .rdata string LEA & pointer-table redirector (ZERO disk writes!)
void PatchUiDllInRam(uintptr_t base, size_t imageSize, const std::string& dllLower) {
    if (!VfsIsRussianActive(g_cfg)) return;

    auto* dos = reinterpret_cast<const IMAGE_DOS_HEADER*>(base);
    if (dos->e_magic != IMAGE_DOS_SIGNATURE) return;
    auto* nt = reinterpret_cast<const IMAGE_NT_HEADERS*>(base + dos->e_lfanew);
    if (nt->Signature != IMAGE_NT_SIGNATURE) return;

    auto* sec = IMAGE_FIRST_SECTION(nt);
    const WORD nSec = nt->FileHeader.NumberOfSections;

    struct SecSpan { uintptr_t start; size_t size; bool exec; bool isData; };
    std::vector<SecSpan> rdataSpans, textSpans, ptrSpans;

    for (WORD i = 0; i < nSec; ++i) {
        char name[9] = {};
        std::memcpy(name, sec[i].Name, 8);
        uintptr_t va = base + sec[i].VirtualAddress;
        size_t sz = sec[i].Misc.VirtualSize ? sec[i].Misc.VirtualSize : sec[i].SizeOfRawData;
        if (va + sz > base + imageSize) continue;
        bool isExec = (sec[i].Characteristics & IMAGE_SCN_MEM_EXECUTE) != 0;
        if (isExec) {
            textSpans.push_back({va, sz, true, false});
        } else if (std::strcmp(name, ".rdata") == 0) {
            rdataSpans.push_back({va, sz, false, false});
            ptrSpans.push_back({va, sz, false, true});
        } else if (std::strcmp(name, ".data") == 0) {
            ptrSpans.push_back({va, sz, false, true});
        }
    }
    if (rdataSpans.empty() || textSpans.empty()) return;

    // 1. Scan .rdata for exact NUL-terminated UTF-8 strings that have safe translations
    struct StrMatch {
        uintptr_t origVa;
        std::string ruBytes;
        uintptr_t newVa = 0;
    };
    std::unordered_map<uintptr_t, StrMatch> matches;

    for (const auto& sp : rdataSpans) {
        const char* p = reinterpret_cast<const char*>(sp.start);
        size_t i = 0;
        while (i < sp.size) {
            // Only examine printable ASCII starts immediately after NUL or section start!
            if (i > 0 && p[i - 1] != '\0') {
                ++i;
                continue;
            }
            unsigned char ch = static_cast<unsigned char>(p[i]);
            if (ch < 0x20 || ch > 0x7E) {
                ++i;
                continue;
            }
            size_t j = i;
            while (j < sp.size && p[j] != '\0' && (j - i) < 1024) ++j;
            if (j < sp.size && p[j] == '\0' && (j - i) >= 6) {
                std::string cand(p + i, j - i);
                if (IsSafeForInRamPatch(cand)) {
                    std::string ru;
                    bool found = LookupExactUtf8Only(cand, dllLower, ru);
                    if (!found) {
                        auto tit = g_templateExactFmt.find(cand);
                        if (tit != g_templateExactFmt.end()) {
                            ru = tit->second;
                            found = true;
                        }
                    }
                    if (found && !ru.empty() && ru != cand) {
                        ru = PostProcessForDll(ru, dllLower);
                        // Phase 7 & 9 C-struct safety guards for dcbossrush.dll In-RAM .rdata patches:
                        // (1) Sound popup button labels live in contiguous char[4][32] without NUL on full write
                        //     ("<Label>: Off" adds +5B -> keep label <= 24B so it can NEVER bleed into "Back"!).
                        // (2) Character names from .rdata table are copied into char[48] node/fight slots;
                        //     skip any > 47B replacement here so draw-time hooks translate safely without overflow!
                        // (3) Non-NUL-terminating UCRT _snprintf (options|1 @ 0x65d90) fixed stack/struct buffers:
                        //     - char[16]: "Endless %d" (@0x15672, @0x3463c; RU 25B overwrote 16B w/o NUL into bust_pl036),
                        //       "Test Route" (@0x156bf, @0x35896; RU 31B), "LEVEL %d" (@0x40904; RU 17B+), "Lv%d".
                        //     - char[32]: "Adventure Endless, depth %d" (@0x52e88; RU 64B truncated mid-UTF-8 @ 31B),
                        //       "Adventure Lv%u" (@0x536fc; RU 30B+ with digits).
                        //     - char[48]: "Adventure Lv%d" (@0x1f37e; leave to draw-time hooks too).
                        //     Skipping In-RAM patching keeps intermediate buffers short ASCII so outer formatters
                        //     ("%s - %s", "%s, step %d...") receive intact English tokens and draw-time hooks
                        //     translate the final unbounded std::string cleanly!
                        bool skipUnsafeLen = false;
                        if (dllLower == "dcbossrush.dll") {
                            if ((cand == "Sound Effects" || cand == "Text Sound" || cand == "Music") &&
                                ru.size() > 24) {
                                skipUnsafeLen = true;
                            } else if ((cand.find("Yamamoto") != std::string::npos ||
                                        cand.find("Ichigo Kurosaki (") != std::string::npos ||
                                        cand.find("Sosuke Aizen (") != std::string::npos) &&
                                       ru.size() > 47) {
                                skipUnsafeLen = true;
                            } else if (cand == "Endless %d" ||
                                       cand == "Test Route" ||
                                       cand == "LEVEL %d" ||
                                       cand == "Lv%d" ||
                                       cand == "Adventure Endless, depth %d" ||
                                       cand == "Adventure Lv%u" ||
                                       cand == "Adventure Lv%d") {
                                skipUnsafeLen = true;
                            }
                        }
                        if (!skipUnsafeLen) {
                            uintptr_t va = sp.start + i;
                            matches.emplace(va, StrMatch{va, std::move(ru), 0});
                        }
                    }
                }
            }
            i = j + 1;
        }
    }

    if (matches.empty()) return;

    // 2. Allocate contiguous arena within +/- 2GB of this DLL
    size_t totalBytes = 0;
    for (const auto& kv : matches) {
        totalBytes += kv.second.ruBytes.size() + 1;
        totalBytes = (totalBytes + 7) & ~static_cast<size_t>(7);
    }
    void* arena = AllocWithinRel32Range(base, imageSize, totalBytes + 64);
    if (!arena) {
        LogInfo("Hooks: Could not allocate +/-2GB arena near %s (skipping In-RAM patch; sink hooks still active)",
                dllLower.c_str());
        return;
    }

    uint8_t* wp = static_cast<uint8_t*>(arena);
    for (auto& kv : matches) {
        kv.second.newVa = reinterpret_cast<uintptr_t>(wp);
        std::memcpy(wp, kv.second.ruBytes.data(), kv.second.ruBytes.size());
        wp[kv.second.ruBytes.size()] = 0;
        size_t step = (kv.second.ruBytes.size() + 1 + 7) & ~static_cast<size_t>(7);
        wp += step;
    }

    AcquireSRWLockExclusive(&g_ramPatchLock);
    g_ramArenas.push_back(RamArena{arena, totalBytes + 64});
    ReleaseSRWLockExclusive(&g_ramPatchLock);

    size_t leaPatched = 0;
    size_t ptrPatched = 0;

    // 3. Patch RIP-relative LEA reg, [rip + disp32] in .text with STRICT +/-2GB bounds verification!
    for (const auto& tsp : textSpans) {
        auto* code = reinterpret_cast<uint8_t*>(tsp.start);
        if (tsp.size < 7) continue;

        std::vector<std::pair<size_t, int32_t>> pending;
        for (size_t pos = 0; pos + 7 <= tsp.size; ++pos) {
            uint8_t b0 = code[pos];
            uint8_t b1 = code[pos + 1];
            uint8_t b2 = code[pos + 2];
            if ((b0 == 0x48 || b0 == 0x4C) && b1 == 0x8D && (b2 & 0xC7) == 0x05) {
                int32_t origDisp = 0;
                std::memcpy(&origDisp, code + pos + 3, 4);
                uintptr_t nextRip = tsp.start + pos + 7;
                uintptr_t targetVa = static_cast<uintptr_t>(static_cast<int64_t>(nextRip) + origDisp);
                auto it = matches.find(targetVa);
                if (it != matches.end()) {
                    int64_t delta = static_cast<int64_t>(it->second.newVa) - static_cast<int64_t>(nextRip);
                    if (delta >= static_cast<int64_t>(INT32_MIN) && delta <= static_cast<int64_t>(INT32_MAX)) {
                        pending.emplace_back(pos + 3, static_cast<int32_t>(delta));
                    }
                }
            }
        }

        if (!pending.empty()) {
            DWORD oldProt = 0;
            if (VirtualProtect(code, tsp.size, PAGE_EXECUTE_READWRITE, &oldProt)) {
                AcquireSRWLockExclusive(&g_ramPatchLock);
                for (const auto& item : pending) {
                    int32_t origDisp = 0;
                    std::memcpy(&origDisp, code + item.first, 4);
                    g_ramPatches.push_back(PatchRecord{
                        code + item.first, static_cast<uint64_t>(static_cast<uint32_t>(origDisp)), true});
                    std::memcpy(code + item.first, &item.second, 4);
                    ++leaPatched;
                }
                ReleaseSRWLockExclusive(&g_ramPatchLock);
                VirtualProtect(code, tsp.size, oldProt, &oldProt);
                FlushInstructionCache(GetCurrentProcess(), code, tsp.size);
            }
        }
    }

    // 4. Patch aligned 64-bit pointer tables in .rdata / .data
    for (const auto& psp : ptrSpans) {
        auto* slots = reinterpret_cast<uint64_t*>(psp.start);
        size_t count = psp.size / sizeof(uint64_t);
        std::vector<std::pair<size_t, uint64_t>> pendingPtrs;
        for (size_t i = 0; i < count; ++i) {
            auto it = matches.find(static_cast<uintptr_t>(slots[i]));
            if (it != matches.end()) {
                pendingPtrs.emplace_back(i, static_cast<uint64_t>(it->second.newVa));
            }
        }
        if (!pendingPtrs.empty()) {
            DWORD oldProt = 0;
            if (VirtualProtect(slots, psp.size, PAGE_READWRITE, &oldProt)) {
                AcquireSRWLockExclusive(&g_ramPatchLock);
                for (const auto& item : pendingPtrs) {
                    g_ramPatches.push_back(PatchRecord{&slots[item.first], slots[item.first], false});
                    slots[item.first] = item.second;
                    ++ptrPatched;
                }
                ReleaseSRWLockExclusive(&g_ramPatchLock);
                VirtualProtect(slots, psp.size, oldProt, &oldProt);
            }
        }
    }

    LogInfo("Hooks: In-RAM patched %s (%zu unique literals, %zu LEA rel32, %zu ptr slots)",
            dllLower.c_str(), matches.size(), leaPatched, ptrPatched);
}

// =========================================================================
// Detours for EXE & ReBalance DLL custom draw hooks
// NOTE: All text detours use TextHookGuard (t_textHookDepth ONLY), NEVER HookGuard!
// Keeping t_textHookDepth strictly separate from t_vfsHookDepth ensures that when
// g_origDcbossrush* lazily loads font_00/02/03/04.{txt,png} via fopen/WIC inside a
// translated draw call, VFS CreateFileW redirection stays 100% ACTIVE!
// =========================================================================
void* __fastcall Hook_EngineStringCtor(void* self, const char* s, size_t len) {
    if (t_textHookDepth == 0 && s != nullptr && g_hooksReady.load(std::memory_order_acquire) &&
        VfsIsRussianActive(g_cfg)) {
        // Lock-free ~2 ns immediate-caller check: NEVER walks past EXE into hooking plugins!
        if (const char* dllLower = FindImmediateCallerUiDll(__builtin_return_address(0))) {
            TextHookGuard guard;
            size_t slen = 0;
            if (len == static_cast<size_t>(-1)) {
                slen = strnlen(s, 1537);
            } else if (len > 0 && len <= 1536) {
                slen = len;
            }
            if (slen > 0 && slen <= 1536 && !LooksLikeFilePathUtf8(s, slen)) {
                std::string input(s, slen);
                std::string ru;
                if (TranslateUiUtf8(input, dllLower, ru)) {
                    return g_origEngineStringCtor(self, ru.c_str(), ru.size());
                }
            }
        }
    }
    return g_origEngineStringCtor(self, s, len);
}

void __fastcall Hook_SetRowText(void* widget, uint32_t rowIdx, const char* text) {
    if (t_textHookDepth == 0 && text != nullptr && text[0] != '\0' &&
        g_hooksReady.load(std::memory_order_acquire) && VfsIsRussianActive(g_cfg)) {
        if (const char* dllLower = FindImmediateCallerUiDll(__builtin_return_address(0))) {
            TextHookGuard guard;
            size_t slen = strnlen(text, 1537);
            if (slen > 0 && slen <= 1536) {
                std::string ru;
                if (TranslateUiUtf8(std::string(text, slen), dllLower, ru)) {
                    g_origSetRowText(widget, rowIdx, ru.c_str());
                    return;
                }
            }
        }
    }
    g_origSetRowText(widget, rowIdx, text);
}

// CUiBase::SetDirectText (vtable[+0x328] -> EXE+0x2247F0):
// Intercepts direct native UI text updates from roomtrain.dll (Hitbox Display: Off),
// dcbossrush.dll (Events/Endless/ADVENTURE/LEVEL), tag2v2.dll, trainsel.dll, etc.
// NOTE: framedata.dll is intentionally skipped here! framedata.dll compares the engine widget
// text back against its own `lastWrittenByFramedata` buffer every frame (`strcmp`), and any
// post-write substitution breaks that equality check (causing recursive line duplication + 159B
// truncation). Instead, Hook_FramedataFormatLines translates framedata.dll's 8 static line
// buffers BEFORE framedata.dll builds its damage-block string, keeping both copies bit-identical!
void __fastcall Hook_UiBaseSetDirectText(void* uiNode, const char* text, uint32_t slotIdx, uint8_t flag) {
    if (t_textHookDepth == 0 && text != nullptr && text[0] != '\0' &&
        g_hooksReady.load(std::memory_order_acquire) && VfsIsRussianActive(g_cfg)) {
        if (const char* dllLower = FindImmediateCallerUiDll(__builtin_return_address(0))) {
            if (std::strcmp(dllLower, "framedata.dll") != 0) {
                TextHookGuard guard;
                size_t slen = strnlen(text, 1537);
                if (slen > 0 && slen <= 1536) {
                    std::string ru;
                    if (TranslateUiUtf8(std::string(text, slen), dllLower, ru)) {
                        g_origUiBaseSetDirectText(uiNode, ru.c_str(), slotIdx, flag);
                        return;
                    }
                }
            }
        }
    }
    g_origUiBaseSetDirectText(uiNode, text, slotIdx, flag);
}

// Pause-menu row text wrapper (EXE+0x3583D0): catches direct calls from hitbox.dll ("Hitbox Display: Off")
// and roomtrain.dll (4 sites) with lock-free ~2 ns immediate-caller check before forwarding to vtable[+0x328]!
void __fastcall Hook_PauseMenuSetRowText(void* self, const char* text, uint32_t rowIdx, uint8_t enabled) {
    if (t_textHookDepth == 0 && text != nullptr && text[0] != '\0' &&
        g_hooksReady.load(std::memory_order_acquire) && VfsIsRussianActive(g_cfg)) {
        if (const char* dllLower = FindImmediateCallerUiDll(__builtin_return_address(0))) {
            TextHookGuard guard;
            size_t slen = strnlen(text, 1537);
            if (slen > 0 && slen <= 1536) {
                std::string ru;
                if (TranslateUiUtf8(std::string(text, slen), dllLower, ru)) {
                    g_origPauseMenuSetRowText(self, ru.c_str(), rowIdx, enabled);
                    return;
                }
            }
        }
    }
    g_origPauseMenuSetRowText(self, text, rowIdx, enabled);
}

float __fastcall Hook_DcbossrushMeasure(void* ctx, const char* text, float scale, int fontId) {
    if (t_textHookDepth == 0 && text != nullptr && text[0] != '\0' &&
        g_hooksReady.load(std::memory_order_acquire) && VfsIsRussianActive(g_cfg)) {
        TextHookGuard guard;
        std::string ru;
        if (TranslateUiUtf8(text, "dcbossrush.dll", ru)) {
            float res = g_origDcbossrushMeasure(ctx, ru.c_str(), scale, fontId);
            return res;
        }
    }
    return g_origDcbossrushMeasure(ctx, text, scale, fontId);
}

void __fastcall Hook_DcbossrushDraw(
    void* ctx, const char* text, float x, float y, uint64_t a5) {
    if (t_textHookDepth == 0 && text != nullptr && text[0] != '\0' &&
        g_hooksReady.load(std::memory_order_acquire) && VfsIsRussianActive(g_cfg)) {
        TextHookGuard guard;
        std::string ru;
        if (TranslateUiUtf8(text, "dcbossrush.dll", ru)) {
            g_origDcbossrushDraw(ctx, ru.c_str(), x, y, a5);
            return;
        }
    }
    g_origDcbossrushDraw(ctx, text, x, y, a5);
}

float __fastcall Hook_DcbossrushDrawParagraph(
    void* ctx, const char* text, float x, float y,
    uint64_t a5, uint64_t a6, uint64_t a7, uint64_t a8, uint64_t a9,
    uint64_t a10, uint64_t a11, uint64_t a12, uint64_t a13, uint64_t a14) {
    if (t_textHookDepth == 0 && text != nullptr && text[0] != '\0' &&
        g_hooksReady.load(std::memory_order_acquire) && VfsIsRussianActive(g_cfg)) {
        TextHookGuard guard;
        std::string ru;
        if (TranslateUiUtf8(text, "dcbossrush.dll", ru)) {
            float res = g_origDcbossrushDrawParagraph(
                ctx, ru.c_str(), x, y, a5, a6, a7, a8, a9, a10, a11, a12, a13, a14);
            return res;
        }
    }
    return g_origDcbossrushDrawParagraph(
        ctx, text, x, y, a5, a6, a7, a8, a9, a10, a11, a12, a13, a14);
}

float __fastcall Hook_DcbossrushDrawMain(
    void* ctx, const char* text, float x, float y,
    uint64_t a5, uint64_t a6, uint64_t a7, uint64_t a8,
    uint64_t a9, uint64_t a10, uint64_t a11, uint64_t a12) {
    if (t_textHookDepth == 0 && text != nullptr && text[0] != '\0' &&
        g_hooksReady.load(std::memory_order_acquire) && VfsIsRussianActive(g_cfg)) {
        TextHookGuard guard;
        std::string ru;
        if (TranslateUiUtf8(text, "dcbossrush.dll", ru)) {
            float res = g_origDcbossrushDrawMain(ctx, ru.c_str(), x, y, a5, a6, a7, a8, a9, a10, a11, a12);
            return res;
        }
    }
    return g_origDcbossrushDrawMain(ctx, text, x, y, a5, a6, a7, a8, a9, a10, a11, a12);
}

float __fastcall Hook_DcbossrushDrawWrapped(
    void* ctx, const char* text, float x, float y,
    uint64_t a5, uint64_t a6, uint64_t a7, uint64_t a8,
    uint64_t a9, uint64_t a10, uint64_t a11, uint64_t a12) {
    if (t_textHookDepth == 0 && text != nullptr && text[0] != '\0' &&
        g_hooksReady.load(std::memory_order_acquire) && VfsIsRussianActive(g_cfg)) {
        TextHookGuard guard;
        std::string ru;
        if (TranslateUiUtf8(text, "dcbossrush.dll", ru)) {
            float res = g_origDcbossrushDrawWrapped(ctx, ru.c_str(), x, y, a5, a6, a7, a8, a9, a10, a11, a12);
            return res;
        }
    }
    return g_origDcbossrushDrawWrapped(ctx, text, x, y, a5, a6, a7, a8, a9, a10, a11, a12);
}

// framedata.dll!FormatAll8Lines post-hook: translates the 8 static HUD buffers in-place right
// after framedata.dll formats them, strictly respecting each buffer's byte cap (48B / 64B) on
// clean UTF-8 codepoint boundaries so framedata.dll's own lastWrittenByFramedata == widget text!
void __fastcall Hook_FramedataFormatLines() {
    g_origFramedataFormatLines();
    if (t_textHookDepth == 0 &&
        g_hooksReady.load(std::memory_order_acquire) && VfsIsRussianActive(g_cfg)) {
        TextHookGuard guard;
        const size_t count = g_fdLineBufCount.load(std::memory_order_acquire);
        std::string ru;
        for (size_t i = 0; i < count; ++i) {
            char* buf = g_fdLineBufs[i].ptr;
            const size_t cap = g_fdLineBufs[i].cap;
            if (!buf || cap < 2 || buf[0] == '\0') continue;
            size_t slen = strnlen(buf, cap);
            if (slen == 0 || slen >= cap) continue;
            if (TranslateUiUtf8(std::string(buf, slen), "framedata.dll", ru)) {
                size_t copyLen = std::min(ru.size(), cap - 1);
                if (copyLen < ru.size()) {
                    while (copyLen > 0 && (static_cast<uint8_t>(ru[copyLen]) & 0xC0u) == 0x80u) {
                        --copyLen;
                    }
                }
                std::memcpy(buf, ru.data(), copyLen);
                buf[copyLen] = '\0';
            }
        }
    }
}

// Detects Latin-1 zero-extended UTF-8 bytes stored in a wchar_t buffer (e.g. replay.dll's
// 0x1358b inline loop widening balance_changes.txt / gamemodes_rules.txt UTF-8 bytes into
// wchar_t[80]) and decodes them back to proper UTF-16LE Cyrillic before Font\ru_RU lookup.
bool TryDecodeLatin1WidenedUtf8(const wchar_t* text, std::wstring& outFixed) {
    if (!text || text[0] == L'\0') return false;
    bool hasHigh = false;
    size_t len = 0;
    for (; len < 512 && text[len] != L'\0'; ++len) {
        if (text[len] > 0x00FF) return false; // already real Unicode (e.g. Cyrillic U+04xx)
        if (text[len] >= 0x0080) hasHigh = true;
    }
    if (!hasHigh || len == 0) return false;

    std::string raw;
    raw.resize(len);
    for (size_t i = 0; i < len; ++i) {
        raw[i] = static_cast<char>(static_cast<uint8_t>(text[i]));
    }

    // Strictly validate UTF-8 (allowing a single dangling truncated lead/tail sequence at the very end)
    // and require at least one Cyrillic/Russian typography codepoint so real Latin-1 words are untouched.
    bool hasCyrillicOrRuPunct = false;
    size_t validEnd = 0;
    size_t i = 0;
    while (i < raw.size()) {
        uint8_t b0 = static_cast<uint8_t>(raw[i]);
        if (b0 < 0x80) {
            ++i;
            validEnd = i;
        } else if ((b0 & 0xE0u) == 0xC0u && b0 >= 0xC2u) {
            if (i + 1 >= raw.size()) break; // trailing truncated 2-byte char
            uint8_t b1 = static_cast<uint8_t>(raw[i + 1]);
            if ((b1 & 0xC0u) != 0x80u) return false;
            uint32_t cp = ((b0 & 0x1Fu) << 6) | (b1 & 0x3Fu);
            if ((cp >= 0x0400 && cp <= 0x04FF) || cp == 0x00AB || cp == 0x00BB ||
                cp == 0x00B7 || cp == 0x00D7) {
                hasCyrillicOrRuPunct = true;
            }
            i += 2;
            validEnd = i;
        } else if ((b0 & 0xF0u) == 0xE0u) {
            if (i + 2 >= raw.size()) break; // trailing truncated 3-byte char
            uint8_t b1 = static_cast<uint8_t>(raw[i + 1]);
            uint8_t b2 = static_cast<uint8_t>(raw[i + 2]);
            if ((b1 & 0xC0u) != 0x80u || (b2 & 0xC0u) != 0x80u) return false;
            uint32_t cp = ((b0 & 0x0Fu) << 12) | ((b1 & 0x3Fu) << 6) | (b2 & 0x3Fu);
            if (cp < 0x0800) return false;
            if (cp == 0x2013 || cp == 0x2014 || cp == 0x2022 || cp == 0x2026 ||
                cp == 0x2116 || cp == 0x2192) {
                hasCyrillicOrRuPunct = true;
            }
            i += 3;
            validEnd = i;
        } else {
            return false;
        }
    }
    if (!hasCyrillicOrRuPunct || validEnd == 0) return false;

    outFixed = Utf8ToWide(std::string_view(raw.data(), validEnd));
    return !outFixed.empty();
}

void __fastcall Hook_ReplayDrawTextWide(
    void* surface, const wchar_t* text, int x, int y,
    int maxW, int maxH, float fontSize, uint32_t colorRgb, int align) {
    if (t_textHookDepth == 0 && text != nullptr && text[0] != L'\0') {
        TextHookGuard guard;
        std::wstring fixed;
        if (TryDecodeLatin1WidenedUtf8(text, fixed)) {
            g_origReplayDrawTextWide(surface, fixed.c_str(), x, y, maxW, maxH, fontSize, colorRgb, align);
            return;
        }
    }
    g_origReplayDrawTextWide(surface, text, x, y, maxW, maxH, fontSize, colorRgb, align);
}

// UTF-8-aware replacement for replay.dll!WrapLine (RVA 0x351A0) when wrapping Cyrillic text in
// balance_changes.txt / gamemodes_rules.txt: measures each UTF-8 codepoint once against
// Font\ru_RU\binary_01.bin metrics instead of counting each byte twice, and keeps every output
// line strictly <= 79 UTF-8 bytes on clean codepoint boundaries!
float MeasureReplayUtf8Width(std::string_view s, const float* asciiWidths) {
    constexpr float kTracking = 0.045f;
    float total = 0.0f;
    size_t chars = 0;
    size_t i = 0;
    while (i < s.size()) {
        uint8_t b0 = static_cast<uint8_t>(s[i]);
        uint32_t cp = b0;
        size_t adv = 1;
        if (b0 >= 0xC2 && (b0 & 0xE0u) == 0xC0u && i + 1 < s.size()) {
            uint8_t b1 = static_cast<uint8_t>(s[i + 1]);
            if ((b1 & 0xC0u) == 0x80u) {
                cp = ((b0 & 0x1Fu) << 6) | (b1 & 0x3Fu);
                adv = 2;
            }
        } else if ((b0 & 0xF0u) == 0xE0u && i + 2 < s.size()) {
            uint8_t b1 = static_cast<uint8_t>(s[i + 1]);
            uint8_t b2 = static_cast<uint8_t>(s[i + 2]);
            if ((b1 & 0xC0u) == 0x80u && (b2 & 0xC0u) == 0x80u) {
                cp = ((b0 & 0x0Fu) << 12) | ((b1 & 0x3Fu) << 6) | (b2 & 0x3Fu);
                adv = 3;
            }
        }
        float w = 0.42f;
        if (cp < 0x80) {
            w = asciiWidths[cp];
            if (w <= 0.0f) w = 0.35f;
        } else if ((cp >= 0x0410 && cp <= 0x042F) || cp == 0x0401) {
            // Russian uppercase (binary_01.bin avg 0.463, wide Ж/М/Ф/Ш/Щ/Ы/Ю ~0.62)
            bool wide = (cp == 0x0416 || cp == 0x041C || cp == 0x0424 ||
                         cp == 0x0428 || cp == 0x0429 || cp == 0x042B || cp == 0x042E);
            w = wide ? 0.62f : 0.48f;
        } else if ((cp >= 0x0430 && cp <= 0x044F) || cp == 0x0451) {
            // Russian lowercase (binary_01.bin avg 0.399, wide ж/м/ф/ш/щ/ы/ю ~0.54)
            bool wide = (cp == 0x0436 || cp == 0x043C || cp == 0x0444 ||
                         cp == 0x0448 || cp == 0x0449 || cp == 0x044B || cp == 0x044E);
            w = wide ? 0.54f : 0.41f;
        } else if (cp == 0x2022) {
            w = 0.26f;
        } else if (cp == 0x00B7) {
            w = 0.24f;
        } else if (cp == 0x00D7) {
            w = 0.38f;
        } else if (cp == 0x00AB || cp == 0x00BB) {
            w = 0.36f;
        } else if (cp == 0x2013) {
            w = 0.40f;
        } else if (cp == 0x2014) {
            w = 0.62f;
        } else if (cp == 0x2192) {
            w = 0.50f;
        } else if (cp == 0x2026) {
            w = 0.58f;
        } else {
            w = 0.50f;
        }
        if (chars > 0) total += kTracking;
        total += w;
        ++chars;
        i += adv;
    }
    return total;
}

void __fastcall Hook_ReplayWrapLine(void* entry, int indentLevel, const char* text, int isHeading) {
    if (!entry || !text || text[0] == '\0' || !g_replayWrapReady.load(std::memory_order_acquire) ||
        !VfsIsRussianActive(g_cfg)) {
        g_origReplayWrapLine(entry, indentLevel, text, isHeading);
        return;
    }

    // Fast pass-through for pure ASCII lines
    bool hasNonAscii = false;
    size_t rawLen = 0;
    for (; text[rawLen] != '\0' && rawLen < 4096; ++rawLen) {
        if (static_cast<uint8_t>(text[rawLen]) >= 0x80) hasNonAscii = true;
    }
    if (!hasNonAscii) {
        g_origReplayWrapLine(entry, indentLevel, text, isHeading);
        return;
    }

    // Trim trailing spaces (matches 0x35210..0x35235)
    while (rawLen > 0 && text[rawLen - 1] == ' ') --rawLen;
    if (rawLen == 0) return;

    int headingFlag = isHeading;
    if (headingFlag < 0) {
        headingFlag = (text[rawLen - 1] == ':') ? 1 : 0;
    } else {
        headingFlag = (headingFlag > 0) ? 1 : 0;
    }

    // Skip leading spaces
    size_t pos = 0;
    while (pos < rawLen && text[pos] == ' ') ++pos;
    if (pos >= rawLen) return;

    const int effIndent = (indentLevel >= 2) ? indentLevel : 1;
    float maxW = 20.4f - 1.3f * static_cast<float>(effIndent - 1);
    auto* entryLineCount = reinterpret_cast<int*>(reinterpret_cast<uint8_t*>(entry) + 0x6C);
    int* totalLines = g_replayWrapGlobals.totalLines;
    char (*lines)[80] = g_replayWrapGlobals.lines;
    const float* glyphWidths = g_replayWrapGlobals.glyphWidths;
    uint8_t* lineFlags = g_replayWrapGlobals.lineFlags;

    int lineNo = 0;
    while (pos < rawLen && *totalLines < 0x800) {
        std::string cur;
        cur.reserve(80);

        while (pos < rawLen) {
            size_t wStart = pos;
            while (pos < rawLen && text[pos] != ' ') ++pos;
            std::string_view word(text + wStart, pos - wStart);

            if (cur.empty()) {
                if (word.size() <= 79) {
                    cur.assign(word.data(), word.size());
                } else {
                    // Ultra-long unbroken token: split cleanly on UTF-8 codepoint boundary <= 79B
                    size_t cut = 79;
                    while (cut > 0 && (static_cast<uint8_t>(word[cut]) & 0xC0u) == 0x80u) --cut;
                    if (cut == 0) cut = 79;
                    cur.assign(word.data(), cut);
                    pos = wStart + cut;
                    break;
                }
            } else {
                if (cur.size() + 1 + word.size() > 79) {
                    pos = wStart;
                    break;
                }
                std::string cand = cur;
                cand.push_back(' ');
                cand.append(word.data(), word.size());
                if (MeasureReplayUtf8Width(cand, glyphWidths) > maxW) {
                    pos = wStart;
                    break;
                }
                cur.swap(cand);
            }
            while (pos < rawLen && text[pos] == ' ') ++pos;
        }

        const int idx = *totalLines;
        std::memcpy(lines[idx], cur.data(), cur.size());
        lines[idx][cur.size()] = '\0';
        lineFlags[idx] = static_cast<uint8_t>(
            ((indentLevel & 0x0F) << 4) | (headingFlag ? 1 : 0) | (lineNo > 0 ? 2 : 0));
        *totalLines = idx + 1;
        *entryLineCount += 1;
        if (lineNo == 0) {
            maxW -= 0.9f;
        }
        ++lineNo;
    }
}

void TryAttachReplayWrapHook(HMODULE hMod) {
    if (!hMod || g_replayWrapHooked.load(std::memory_order_acquire)) return;
    auto base = reinterpret_cast<uintptr_t>(hMod);
    auto* dos = reinterpret_cast<const IMAGE_DOS_HEADER*>(base);
    if (dos->e_magic != IMAGE_DOS_SIGNATURE) return;
    auto* nt = reinterpret_cast<const IMAGE_NT_HEADERS*>(base + dos->e_lfanew);
    if (nt->Signature != IMAGE_NT_SIGNATURE) return;
    size_t imgSize = nt->OptionalHeader.SizeOfImage;

    uintptr_t foundRva = 0;
    void* target = FindUniquePatternInTextSection(
        base, imgSize, kSigReplayWrapLine, sizeof(kSigReplayWrapLine), &foundRva);
    if (!target) {
        LogInfo("Hooks: replay.dll!WrapLine unique pattern not found (skipped safely)");
        return;
    }

    const auto* fn = reinterpret_cast<const uint8_t*>(target);
    if (reinterpret_cast<uintptr_t>(fn) + 0x330 > base + imgSize) return;
    // Verify exact RIP-relative instruction opcodes before resolving globals:
    //   +0x0bc: 8B 0D <disp32> (mov ecx, [g_totalLines])
    //   +0x102: 48 8D 15 <disp32> (lea rdx, [g_lines])
    //   +0x11b: 4C 8D 35 <disp32> (lea r14, [g_glyphWidths])
    //   +0x320: 4C 8D 15 <disp32> (lea r10, [g_lineFlags])
    if (!(fn[0x0bc] == 0x8B && fn[0x0bd] == 0x0D &&
          fn[0x102] == 0x48 && fn[0x103] == 0x8D && fn[0x104] == 0x15 &&
          fn[0x11b] == 0x4C && fn[0x11c] == 0x8D && fn[0x11d] == 0x35 &&
          fn[0x320] == 0x4C && fn[0x321] == 0x8D && fn[0x322] == 0x15)) {
        LogInfo("Hooks: replay.dll!WrapLine global opcodes mismatch @ +0x%zX (skipped safely)", foundRva);
        return;
    }

    auto resolveRip = [&](size_t insnOff, size_t dispOff, size_t insnLen) -> uintptr_t {
        int32_t disp = 0;
        std::memcpy(&disp, fn + dispOff, sizeof(disp));
        return reinterpret_cast<uintptr_t>(fn + insnOff + insnLen) + static_cast<intptr_t>(disp);
    };
    uintptr_t pTotal = resolveRip(0x0bc, 0x0be, 6);
    uintptr_t pLines = resolveRip(0x102, 0x105, 7);
    uintptr_t pWidths = resolveRip(0x11b, 0x11e, 7);
    uintptr_t pFlags = resolveRip(0x320, 0x323, 7);

    auto inImg = [&](uintptr_t a, size_t sz) {
        return a >= base && a + sz <= base + imgSize;
    };
    if (!inImg(pTotal, sizeof(int)) || !inImg(pLines, 0x800 * 80) ||
        !inImg(pWidths, 128 * sizeof(float)) || !inImg(pFlags, 0x800)) {
        LogInfo("Hooks: replay.dll!WrapLine resolved globals out of image bounds (skipped safely)");
        return;
    }

    if (g_replayWrapHooked.exchange(true, std::memory_order_acq_rel)) return;
    g_replayWrapGlobals.totalLines = reinterpret_cast<int*>(pTotal);
    g_replayWrapGlobals.lines = reinterpret_cast<char (*)[80]>(pLines);
    g_replayWrapGlobals.glyphWidths = reinterpret_cast<const float*>(pWidths);
    g_replayWrapGlobals.lineFlags = reinterpret_cast<uint8_t*>(pFlags);
    g_replayWrapReady.store(true, std::memory_order_release);

    if (MH_CreateHook(target, reinterpret_cast<void*>(&Hook_ReplayWrapLine),
                      reinterpret_cast<void**>(&g_origReplayWrapLine)) == MH_OK) {
        MH_EnableHook(target);
        LogInfo("Hooks: Attached replay.dll!WrapLine @ +0x%zX (UTF-8 aware width wrap)", foundRva);
    } else {
        g_replayWrapReady.store(false, std::memory_order_release);
        LogInfo("Hooks: MH_CreateHook failed for replay.dll!WrapLine @ +0x%zX", foundRva);
    }
}

void* __fastcall Hook_DcrebornTitleVersion(void* dstStr, void* srcStr) {
    if (dstStr != nullptr && t_textHookDepth == 0 &&
        g_dcrebornTitleReady.load(std::memory_order_acquire) &&
        g_cfg.enabled && VfsIsRussianActive(g_cfg)) {
        TextHookGuard guard;
        FnTamStrInit fnInit = g_dcTitle.fnStrInitSlot ? *g_dcTitle.fnStrInitSlot : nullptr;
        FnTamStrFree fnFree = g_dcTitle.fnStrFreeSlot ? *g_dcTitle.fnStrFreeSlot : nullptr;
        FnTamStrAssign fnAssign = g_dcTitle.origAssignSlot ? *g_dcTitle.origAssignSlot : nullptr;
        if (fnInit && fnFree && fnAssign) {
            std::string_view baseTitle;
            if (g_dcTitle.titleBuf && g_dcTitle.titleBuf[0] != '\0') {
                size_t len = strnlen(g_dcTitle.titleBuf, 64);
                baseTitle = std::string_view(g_dcTitle.titleBuf, len);
            } else if (srcStr != nullptr) {
                // Tamsoft::String (libc++ alternate layout verified at EXE+0x9D2050):
                //   tag = byte[0]: (tag & 1) == 0 -> SSO inline at +1, len = tag >> 1 (<= 22);
                //                  (tag & 1) != 0 -> heap: qword[+0x08] = size, qword[+0x10] = data.
                const auto* p = reinterpret_cast<const uint8_t*>(srcStr);
                const uint8_t tag = p[0];
                if ((tag & 1u) == 0) {
                    size_t ssoLen = std::min<size_t>(static_cast<size_t>(tag >> 1), 22);
                    const char* ssoPtr = reinterpret_cast<const char*>(p + 1);
                    baseTitle = std::string_view(ssoPtr, strnlen(ssoPtr, ssoLen));
                } else {
                    size_t heapLen = 0;
                    const char* heapPtr = nullptr;
                    std::memcpy(&heapLen, p + 0x08, sizeof(heapLen));
                    std::memcpy(&heapPtr, p + 0x10, sizeof(heapPtr));
                    if (heapPtr != nullptr && heapLen > 0 && heapLen <= 256) {
                        baseTitle = std::string_view(heapPtr, strnlen(heapPtr, heapLen));
                    }
                }
            }
            if (!baseTitle.empty()) {
                std::string combined = FormatTitleVersionLine(baseTitle);
                if (!combined.empty()) {
                    alignas(16) uint8_t tmp[32] = {};
                    fnInit(tmp, combined.c_str(), static_cast<size_t>(-1));
                    void* res = fnAssign(dstStr, tmp);
                    fnFree(tmp);
                    return res;
                }
            }
        }
    }
    return g_origDcrebornTitleVersion(dstStr, srcStr);
}

void TryAttachDcrebornTitleVersionHook(HMODULE hMod) {
    if (!hMod || g_dcrebornTitleHooked.load(std::memory_order_acquire)) return;
    auto base = reinterpret_cast<uintptr_t>(hMod);
    auto* dos = reinterpret_cast<const IMAGE_DOS_HEADER*>(base);
    if (dos->e_magic != IMAGE_DOS_SIGNATURE) return;
    auto* nt = reinterpret_cast<const IMAGE_NT_HEADERS*>(base + dos->e_lfanew);
    if (nt->Signature != IMAGE_NT_SIGNATURE) return;
    size_t imgSize = nt->OptionalHeader.SizeOfImage;

    uintptr_t foundRva = 0;
    void* target = FindUniqueMaskedPatternInTextSection(
        base, imgSize,
        kSigDcrebornTitleVersion, kMaskDcrebornTitleVersion, sizeof(kSigDcrebornTitleVersion),
        &foundRva);
    if (!target) {
        LogInfo("Hooks: dcreborn.dll!TitleVersion unique pattern not found (skipped safely)");
        return;
    }

    const auto* fn = reinterpret_cast<const uint8_t*>(target);
    if (reinterpret_cast<uintptr_t>(fn) + 0x8A > base + imgSize) {
        LogInfo("Hooks: dcreborn.dll!TitleVersion @ +0x%zX truncated before +0x8A (skipped safely)", foundRva);
        return;
    }

    // Verify second-half fixed opcodes (+0x3C mov r8,-1; +0x48 lea rdx,[rip+d]; +0x5E call rax;
    // +0x6A call [rip+d]; +0x7A call [rip+d]; +0x89 ret)
    if (!(fn[0x3C] == 0x49 && fn[0x3D] == 0xC7 && fn[0x3E] == 0xC0 &&
          fn[0x3F] == 0xFF && fn[0x40] == 0xFF && fn[0x41] == 0xFF && fn[0x42] == 0xFF &&
          fn[0x48] == 0x48 && fn[0x49] == 0x8D && fn[0x4A] == 0x15 &&
          fn[0x5E] == 0xFF && fn[0x5F] == 0xD0 &&
          fn[0x6A] == 0xFF && fn[0x6B] == 0x15 &&
          fn[0x7A] == 0xFF && fn[0x7B] == 0x15 &&
          fn[0x89] == 0xC3)) {
        LogInfo("Hooks: dcreborn.dll!TitleVersion tail opcodes mismatch @ +0x%zX (skipped safely)", foundRva);
        return;
    }

    auto resolveRip = [&](size_t insnOff, size_t dispOff, size_t insnLen) -> uintptr_t {
        int32_t disp = 0;
        std::memcpy(&disp, fn + dispOff, sizeof(disp));
        return reinterpret_cast<uintptr_t>(fn + insnOff + insnLen) + static_cast<intptr_t>(disp);
    };

    uintptr_t pTitle1 = resolveRip(0x04, 0x06, 7);
    uintptr_t pFnInitSlot = resolveRip(0x10, 0x13, 7);
    uintptr_t pFnFree1 = resolveRip(0x1C, 0x1F, 8);
    uintptr_t pOrigAssign1 = resolveRip(0x2D, 0x30, 7);

    uintptr_t pTitle2 = resolveRip(0x48, 0x4B, 7);
    uintptr_t pOrigAssign2 = resolveRip(0x6A, 0x6C, 6);
    uintptr_t pFnFree2 = resolveRip(0x7A, 0x7C, 6);

    if (pTitle1 != pTitle2 || pOrigAssign1 != pOrigAssign2 || pFnFree1 != pFnFree2) {
        LogInfo("Hooks: dcreborn.dll!TitleVersion RIP cross-check mismatch @ +0x%zX (skipped safely)", foundRva);
        return;
    }

    auto inImg = [&](uintptr_t a, size_t sz) {
        return a >= base && a + sz <= base + imgSize;
    };
    if (!inImg(pTitle1, 64) || !inImg(pFnInitSlot, sizeof(void*)) ||
        !inImg(pFnFree1, sizeof(void*)) || !inImg(pOrigAssign1, sizeof(void*))) {
        LogInfo("Hooks: dcreborn.dll!TitleVersion resolved globals out of image bounds (skipped safely)");
        return;
    }

    if (g_dcrebornTitleHooked.exchange(true, std::memory_order_acq_rel)) return;
    g_dcTitle.titleBuf = reinterpret_cast<const char*>(pTitle1);
    g_dcTitle.fnStrInitSlot = reinterpret_cast<FnTamStrInit*>(pFnInitSlot);
    g_dcTitle.fnStrFreeSlot = reinterpret_cast<FnTamStrFree*>(pFnFree1);
    g_dcTitle.origAssignSlot = reinterpret_cast<FnTamStrAssign*>(pOrigAssign1);
    g_dcrebornTitleReady.store(true, std::memory_order_release);

    if (MH_CreateHook(target, reinterpret_cast<void*>(&Hook_DcrebornTitleVersion),
                      reinterpret_cast<void**>(&g_origDcrebornTitleVersion)) == MH_OK &&
        MH_EnableHook(target) == MH_OK) {
        LogInfo("Hooks: Attached dcreborn.dll!TitleVersion @ +0x%zX (RU version subtitle)", foundRva);
    } else {
        g_dcrebornTitleReady.store(false, std::memory_order_release);
        LogInfo("Hooks: MH_CreateHook/EnableHook failed for dcreborn.dll!TitleVersion @ +0x%zX", foundRva);
    }
}

// =========================================================================
// Detours for Win32 GDI / UTF-8 text APIs
// =========================================================================
int WINAPI Hook_DrawTextW(HDC hdc, LPCWSTR lpchText, int cchText, LPRECT lprc, UINT format) {
    if (t_textHookDepth == 0 && lpchText != nullptr && cchText != 0 &&
        g_hooksReady.load(std::memory_order_acquire) && VfsIsRussianActive(g_cfg)) {
        if (const char* dllLower = FindWin32CallerUiDll(__builtin_return_address(0))) {
            TextHookGuard guard;
            std::wstring in = (cchText < 0) ? std::wstring(lpchText)
                                            : std::wstring(lpchText, static_cast<size_t>(cchText));
            std::wstring ru;
            if (TranslateUiWide(in, dllLower, ru)) {
                return g_origDrawTextW(hdc, ru.c_str(), static_cast<int>(ru.size()), lprc, format);
            }
        }
    }
    return g_origDrawTextW(hdc, lpchText, cchText, lprc, format);
}

BOOL WINAPI Hook_TextOutW(HDC hdc, int x, int y, LPCWSTR lpString, int c) {
    if (t_textHookDepth == 0 && lpString != nullptr && c > 0 &&
        g_hooksReady.load(std::memory_order_acquire) && VfsIsRussianActive(g_cfg)) {
        if (const char* dllLower = FindWin32CallerUiDll(__builtin_return_address(0))) {
            TextHookGuard guard;
            std::wstring in(lpString, static_cast<size_t>(c));
            std::wstring ru;
            if (TranslateUiWide(in, dllLower, ru)) {
                return g_origTextOutW(hdc, x, y, ru.c_str(), static_cast<int>(ru.size()));
            }
        }
    }
    return g_origTextOutW(hdc, x, y, lpString, c);
}

BOOL WINAPI Hook_GetTextExtentPoint32W(HDC hdc, LPCWSTR lpString, int c, LPSIZE psizl) {
    if (t_textHookDepth == 0 && lpString != nullptr && c > 0 &&
        g_hooksReady.load(std::memory_order_acquire) && VfsIsRussianActive(g_cfg)) {
        if (const char* dllLower = FindWin32CallerUiDll(__builtin_return_address(0))) {
            TextHookGuard guard;
            std::wstring in(lpString, static_cast<size_t>(c));
            std::wstring ru;
            if (TranslateUiWide(in, dllLower, ru)) {
                return g_origGetTextExtentPoint32W(hdc, ru.c_str(), static_cast<int>(ru.size()), psizl);
            }
        }
    }
    return g_origGetTextExtentPoint32W(hdc, lpString, c, psizl);
}

BOOL WINAPI Hook_SetWindowTextW(HWND hWnd, LPCWSTR lpString) {
    if (t_textHookDepth == 0 && lpString != nullptr && lpString[0] != L'\0' &&
        g_hooksReady.load(std::memory_order_acquire) && VfsIsRussianActive(g_cfg)) {
        if (const char* dllLower = FindWin32CallerUiDll(__builtin_return_address(0))) {
            TextHookGuard guard;
            std::wstring ru;
            if (TranslateUiWide(lpString, dllLower, ru)) {
                return g_origSetWindowTextW(hWnd, ru.c_str());
            }
        }
    }
    return g_origSetWindowTextW(hWnd, lpString);
}

int WINAPI Hook_MessageBoxW(HWND hWnd, LPCWSTR lpText, LPCWSTR lpCaption, UINT uType) {
    if (t_textHookDepth == 0 && g_hooksReady.load(std::memory_order_acquire) &&
        VfsIsRussianActive(g_cfg)) {
        if (const char* dllLower = FindWin32CallerUiDll(__builtin_return_address(0))) {
            TextHookGuard guard;
            std::wstring textRu, capRu;
            LPCWSTR finalText = lpText;
            LPCWSTR finalCap = lpCaption;
            if (lpText && lpText[0] && TranslateUiWide(lpText, dllLower, textRu)) {
                finalText = textRu.c_str();
            }
            if (lpCaption && lpCaption[0] && TranslateUiWide(lpCaption, dllLower, capRu)) {
                finalCap = capRu.c_str();
            }
            return g_origMessageBoxW(hWnd, finalText, finalCap, uType);
        }
    }
    return g_origMessageBoxW(hWnd, lpText, lpCaption, uType);
}

int WINAPI Hook_MultiByteToWideChar(
    UINT CodePage, DWORD dwFlags, LPCCH lpMultiByteStr, int cbMultiByte,
    LPWSTR lpWideCharStr, int cchWideChar) {
    if (t_textHookDepth == 0 && CodePage == CP_UTF8 && lpMultiByteStr != nullptr && cbMultiByte != 0 &&
        g_hooksReady.load(std::memory_order_acquire) && VfsIsRussianActive(g_cfg)) {
        if (const char* dllLower = FindWin32CallerUiDll(__builtin_return_address(0))) {
            TextHookGuard guard;
            bool nullTerminated = (cbMultiByte == -1);
            size_t slen = 0;
            if (nullTerminated) {
                slen = strnlen(lpMultiByteStr, 1537);
            } else if (cbMultiByte > 0 && cbMultiByte <= 1536) {
                slen = static_cast<size_t>(cbMultiByte);
            }
            if (slen > 0 && slen <= 1536 && !LooksLikeFilePathUtf8(lpMultiByteStr, slen)) {
                std::string in(lpMultiByteStr, slen);
                std::string ru;
                if (TranslateUiUtf8(in, dllLower, ru)) {
                    int ruCb = nullTerminated ? -1 : static_cast<int>(ru.size());
                    int res = g_origMultiByteToWideChar(
                        CodePage, dwFlags, ru.c_str(), ruCb, lpWideCharStr, cchWideChar);
                    if (res == 0 && cchWideChar > 0 && lpWideCharStr != nullptr &&
                        GetLastError() == ERROR_INSUFFICIENT_BUFFER) {
                        std::wstring wru = Utf8ToWide(ru);
                        int maxChars = nullTerminated ? (cchWideChar - 1) : cchWideChar;
                        if (maxChars > 0) {
                            int copyN = static_cast<int>(std::min<size_t>(wru.size(), static_cast<size_t>(maxChars)));
                            std::memcpy(lpWideCharStr, wru.data(), static_cast<size_t>(copyN) * sizeof(wchar_t));
                            if (nullTerminated) {
                                lpWideCharStr[copyN] = L'\0';
                                return copyN + 1;
                            }
                            return copyN;
                        }
                    }
                    return res;
                }
            }
        }
    }
    return g_origMultiByteToWideChar(
        CodePage, dwFlags, lpMultiByteStr, cbMultiByte, lpWideCharStr, cchWideChar);
}

// =========================================================================
// Dynamic module registration + custom draw hook attachment
// =========================================================================
void RegisterAndAttachUiModule(HMODULE hMod) {
    if (!hMod) return;
    HookGuard guard;

    VfsNotifyModuleLoaded(hMod);

    wchar_t buf[MAX_PATH * 2];
    DWORD n = GetModuleFileNameW(hMod, buf, MAX_PATH * 2);
    if (n == 0 || n >= MAX_PATH * 2) return;
    std::wstring full(buf, n);
    size_t slash = full.find_last_of(L"\\/");
    std::wstring baseW = (slash == std::wstring::npos) ? full : full.substr(slash + 1);
    std::string lowerName = ToLowerAscii(WideToUtf8(baseW));
    if (!IsTrackedUiPluginDll(lowerName)) return;

    auto base = reinterpret_cast<uintptr_t>(hMod);
    auto* dos = reinterpret_cast<const IMAGE_DOS_HEADER*>(base);
    if (dos->e_magic != IMAGE_DOS_SIGNATURE) return;
    auto* nt = reinterpret_cast<const IMAGE_NT_HEADERS*>(base + dos->e_lfanew);
    if (nt->Signature != IMAGE_NT_SIGNATURE) return;
    size_t imgSize = nt->OptionalHeader.SizeOfImage;

    bool needPatch = false;
    bool needCustomHook = false;

    AcquireSRWLockExclusive(&g_uiModLock);
    bool exists = false;
    for (auto& m : g_uiMods) {
        if (m.base == base) {
            exists = true;
            break;
        }
    }
    if (!exists) {
        bool allowRamPatch = IsRamPatchUiDll(lowerName);
        g_uiMods.push_back(UiModuleInfo{base, base + imgSize, lowerName, allowRamPatch, true});
        // Publish into lock-free hot-path lookup table (widen bounds BEFORE publishing count!)
        uint32_t slotIdx = g_fastUiModCount.load(std::memory_order_relaxed);
        if (slotIdx < kMaxFastUiMods) {
            auto& sl = g_fastUiMods[slotIdx];
            sl.start = base;
            sl.end = base + imgSize;
            size_t copyN = std::min(lowerName.size(), sizeof(sl.lowerName) - 1);
            std::memcpy(sl.lowerName, lowerName.data(), copyN);
            sl.lowerName[copyN] = '\0';
            uintptr_t curMin = g_fastUiMinAddr.load(std::memory_order_relaxed);
            if (base < curMin) g_fastUiMinAddr.store(base, std::memory_order_relaxed);
            uintptr_t curMax = g_fastUiMaxAddr.load(std::memory_order_relaxed);
            if (base + imgSize > curMax) g_fastUiMaxAddr.store(base + imgSize, std::memory_order_relaxed);
            g_fastUiModCount.store(slotIdx + 1, std::memory_order_release);
        }
        needPatch = allowRamPatch;
        needCustomHook = (lowerName == "dcbossrush.dll" || lowerName == "framedata.dll" ||
                          lowerName == "replay.dll" || lowerName == "dcreborn.dll");
    }
    ReleaseSRWLockExclusive(&g_uiModLock);

    if (needPatch) {
        PatchUiDllInRam(base, imgSize, lowerName);
    }

    if (needCustomHook) {
        auto tryHookByPattern = [&](const uint8_t* sig, size_t sigLen, void* detour, void** orig, const char* label) {
            uintptr_t foundRva = 0;
            void* target = FindUniquePatternInTextSection(base, imgSize, sig, sigLen, &foundRva);
            if (target) {
                if (MH_CreateHook(target, detour, orig) == MH_OK) {
                    MH_EnableHook(target);
                    LogInfo("Hooks: Attached %s @ +0x%zX (pattern match)", label, foundRva);
                } else {
                    LogInfo("Hooks: MH_CreateHook failed for %s @ +0x%zX", label, foundRva);
                }
            } else {
                LogInfo("Hooks: %s unique pattern not found (skipped safely)", label);
            }
        };

        if (lowerName == "dcbossrush.dll") {
            tryHookByPattern(kSigDcbossrushMeasureText, sizeof(kSigDcbossrushMeasureText),
                             reinterpret_cast<void*>(&Hook_DcbossrushMeasure),
                             reinterpret_cast<void**>(&g_origDcbossrushMeasure),
                             "dcbossrush.dll!measure_text");
            tryHookByPattern(kSigDcbossrushDrawBanner, sizeof(kSigDcbossrushDrawBanner),
                             reinterpret_cast<void*>(&Hook_DcbossrushDraw),
                             reinterpret_cast<void**>(&g_origDcbossrushDraw),
                             "dcbossrush.dll!draw_banner");
            tryHookByPattern(kSigDcbossrushDrawParagraph, sizeof(kSigDcbossrushDrawParagraph),
                             reinterpret_cast<void*>(&Hook_DcbossrushDrawParagraph),
                             reinterpret_cast<void**>(&g_origDcbossrushDrawParagraph),
                             "dcbossrush.dll!draw_paragraph");
            tryHookByPattern(kSigDcbossrushDrawMain, sizeof(kSigDcbossrushDrawMain),
                             reinterpret_cast<void*>(&Hook_DcbossrushDrawMain),
                             reinterpret_cast<void**>(&g_origDcbossrushDrawMain),
                             "dcbossrush.dll!draw_text_main");
            tryHookByPattern(kSigDcbossrushDrawWrapped, sizeof(kSigDcbossrushDrawWrapped),
                             reinterpret_cast<void*>(&Hook_DcbossrushDrawWrapped),
                             reinterpret_cast<void**>(&g_origDcbossrushDrawWrapped),
                             "dcbossrush.dll!draw_text_wrapped");
        } else if (lowerName == "framedata.dll") {
            uintptr_t foundRva = 0;
            void* target = FindUniquePatternInTextSection(
                base, imgSize, kSigFramedataFormatLines, sizeof(kSigFramedataFormatLines), &foundRva);
            if (target) {
                // Dynamically discover the 8 static HUD line buffers via:
                //   48 8D 0D <disp32>  (lea rcx, [rip + disp32])
                // followed within [+7..+32) by:
                //   BA 2F 00 00 00 (mov edx, 0x2F -> 48B) or BA 3F 00 00 00 (mov edx, 0x3F -> 64B).
                const auto* fnBytes = reinterpret_cast<const uint8_t*>(target);
                const size_t maxScan = std::min<size_t>(0x570, (base + imgSize) - reinterpret_cast<uintptr_t>(fnBytes));
                size_t foundCount = 0;
                for (size_t off = 0; off + 12 <= maxScan && foundCount < kMaxFramedataLineBufs; ++off) {
                    if (fnBytes[off] == 0x48 && fnBytes[off + 1] == 0x8D && fnBytes[off + 2] == 0x0D) {
                        int32_t disp = 0;
                        std::memcpy(&disp, fnBytes + off + 3, sizeof(disp));
                        uintptr_t bufAddr = reinterpret_cast<uintptr_t>(fnBytes + off + 7) + static_cast<intptr_t>(disp);
                        if (bufAddr < base || bufAddr + 64 > base + imgSize) continue;
                        size_t cap = 0;
                        const size_t winEnd = std::min(off + 32, maxScan >= 5 ? maxScan - 5 : 0);
                        for (size_t q = off + 7; q <= winEnd; ++q) {
                            if (fnBytes[q] == 0xBA && fnBytes[q + 2] == 0x00 &&
                                fnBytes[q + 3] == 0x00 && fnBytes[q + 4] == 0x00) {
                                if (fnBytes[q + 1] == 0x2F) { cap = 48; break; }
                                if (fnBytes[q + 1] == 0x3F) { cap = 64; break; }
                            }
                        }
                        if (cap == 0) continue;
                        bool dup = false;
                        for (size_t k = 0; k < foundCount; ++k) {
                            if (reinterpret_cast<uintptr_t>(g_fdLineBufs[k].ptr) == bufAddr) {
                                dup = true;
                                break;
                            }
                        }
                        if (!dup) {
                            g_fdLineBufs[foundCount++] = FramedataLineBuf{reinterpret_cast<char*>(bufAddr), cap};
                        }
                    }
                }
                if (foundCount == 8) {
                    g_fdLineBufCount.store(foundCount, std::memory_order_release);
                    if (MH_CreateHook(target, reinterpret_cast<void*>(&Hook_FramedataFormatLines),
                                      reinterpret_cast<void**>(&g_origFramedataFormatLines)) == MH_OK) {
                        MH_EnableHook(target);
                        LogInfo("Hooks: Attached framedata.dll!FormatAll8Lines @ +0x%zX (%zu static HUD buffers)",
                                foundRva, foundCount);
                    } else {
                        LogInfo("Hooks: MH_CreateHook failed for framedata.dll!FormatAll8Lines @ +0x%zX", foundRva);
                    }
                } else {
                    LogInfo("Hooks: framedata.dll!FormatAll8Lines @ +0x%zX found %zu buffers (expected 8; skipped safely)",
                            foundRva, foundCount);
                }
            } else {
                LogInfo("Hooks: framedata.dll!FormatAll8Lines unique pattern not found (skipped safely)");
            }
        } else if (lowerName == "replay.dll") {
            TryAttachReplayWrapHook(hMod);
            if (!g_replayDrawHooked.exchange(true, std::memory_order_acq_rel)) {
                tryHookByPattern(kSigReplayDrawTextWide, sizeof(kSigReplayDrawTextWide),
                                 reinterpret_cast<void*>(&Hook_ReplayDrawTextWide),
                                 reinterpret_cast<void**>(&g_origReplayDrawTextWide),
                                 "replay.dll!DrawTextWide");
            }
        } else if (lowerName == "dcreborn.dll") {
            TryAttachDcrebornTitleVersionHook(hMod);
        }
    }
}

void OnModuleLoadedWatched(HMODULE hMod) {
    if (!hMod) return;
    HookGuard guard;
    VfsNotifyModuleLoaded(hMod);

    wchar_t buf[MAX_PATH * 2];
    DWORD n = GetModuleFileNameW(hMod, buf, MAX_PATH * 2);
    if (n > 0 && n < MAX_PATH * 2) {
        std::wstring norm = NormalizePathLower(std::wstring_view(buf, n));
        if (norm.find(L"\\rebalanceofsouls\\") != std::wstring::npos) {
            g_lastRebalanceLoadTick.store(GetTickCount64(), std::memory_order_release);
            g_rebalanceLoadCount.fetch_add(1, std::memory_order_acq_rel);
            // Attach replay.dll's own private WrapLine hook BEFORE dinput8 calls BrosPluginInit()
            // so balance_changes.txt & gamemodes_rules.txt wrap with proper UTF-8 Cyrillic widths
            // (never touches BLEACH_Rebirth_of_Souls.exe prologues!).
            if (norm.size() >= 11 && norm.compare(norm.size() - 11, 11, L"\\replay.dll") == 0) {
                TryAttachReplayWrapHook(hMod);
            }
        }
    }

    // Only patch RAM / attach UI hooks AFTER Stage 2 has armed (post BrosPluginInit)!
    if (g_stage2Ready.load(std::memory_order_acquire)) {
        RegisterAndAttachUiModule(hMod);
    }
}

HMODULE WINAPI Hook_LoadLibraryA(LPCSTR lpLibFileName) {
    HMODULE h = g_origLoadLibraryA(lpLibFileName);
    if (h && t_vfsHookDepth == 0) OnModuleLoadedWatched(h);
    return h;
}

HMODULE WINAPI Hook_LoadLibraryW(LPCWSTR lpLibFileName) {
    HMODULE h = g_origLoadLibraryW(lpLibFileName);
    if (h && t_vfsHookDepth == 0) OnModuleLoadedWatched(h);
    return h;
}

HMODULE WINAPI Hook_LoadLibraryExA(LPCSTR lpLibFileName, HANDLE hFile, DWORD dwFlags) {
    HMODULE h = g_origLoadLibraryExA(lpLibFileName, hFile, dwFlags);
    if (h && t_vfsHookDepth == 0 && (dwFlags & (LOAD_LIBRARY_AS_DATAFILE | LOAD_LIBRARY_AS_IMAGE_RESOURCE)) == 0) {
        OnModuleLoadedWatched(h);
    }
    return h;
}

HMODULE WINAPI Hook_LoadLibraryExW(LPCWSTR lpLibFileName, HANDLE hFile, DWORD dwFlags) {
    HMODULE h = g_origLoadLibraryExW(lpLibFileName, hFile, dwFlags);
    if (h && t_vfsHookDepth == 0 && (dwFlags & (LOAD_LIBRARY_AS_DATAFILE | LOAD_LIBRARY_AS_IMAGE_RESOURCE)) == 0) {
        OnModuleLoadedWatched(h);
    }
    return h;
}

std::string UnescapeDoublePercent(const std::string& s) {
    if (s.find("%%") == std::string::npos) return s;
    std::string out;
    out.reserve(s.size());
    for (size_t i = 0; i < s.size(); ++i) {
        if (s[i] == '%' && i + 1 < s.size() && s[i + 1] == '%') {
            out.push_back('%');
            ++i;
        } else {
            out.push_back(s[i]);
        }
    }
    return out;
}

bool LoadUiDictInternal(
    const std::wstring& dictPath,
    const std::unordered_map<std::string, std::string>& eventNameRu,
    const std::unordered_map<std::string, std::string>& saCourseRu) {
    g_exactUtf8.clear();
    g_exactWide.clear();
    g_perDllUtf8.clear();
    g_perDllWide.clear();
    g_templates.clear();
    g_templateExactFmt.clear();

    std::string raw;
    if (ReadFileText(dictPath, raw)) {
        try {
            nlohmann::json j = nlohmann::json::parse(raw);
            if (j.contains("exact") && j["exact"].is_object()) {
                for (auto it = j["exact"].begin(); it != j["exact"].end(); ++it) {
                    if (!it.value().is_string()) continue;
                    std::string en = it.key();
                    std::string ru = it.value().get<std::string>();
                    if (en.empty() || ru.empty()) continue;
                    g_exactUtf8[en] = ru;
                    g_exactWide[Utf8ToWide(en)] = Utf8ToWide(ru);
                    if (en.find("%%") != std::string::npos) {
                        std::string enUn = UnescapeDoublePercent(en);
                        std::string ruUn = UnescapeDoublePercent(ru);
                        if (g_exactUtf8.find(enUn) == g_exactUtf8.end()) {
                            g_exactUtf8[enUn] = ruUn;
                            g_exactWide[Utf8ToWide(enUn)] = Utf8ToWide(ruUn);
                        }
                    }
                }
                // Auto-index individual pipe-separated option tokens (e.g. "Normal|Always On|Off" -> "Always On" => "Всегда вкл.")
                // without overwriting explicit standalone entries, so %s template arg recursion translates every option!
                for (auto it = j["exact"].begin(); it != j["exact"].end(); ++it) {
                    if (!it.value().is_string()) continue;
                    std::string en = it.key();
                    std::string ru = it.value().get<std::string>();
                    if (en.find('|') == std::string::npos || en.find('\n') != std::string::npos) continue;
                    // Skip key-help bars containing [ps5_ / [pc_ icon tags so icon tokens aren't split weirdly
                    if (en.find("[ps5_") != std::string::npos || en.find("[pc_") != std::string::npos) continue;
                    std::vector<std::string> enToks, ruToks;
                    size_t p = 0;
                    while (true) {
                        size_t q = en.find('|', p);
                        enToks.push_back(TrimAscii(q == std::string::npos ? en.substr(p) : en.substr(p, q - p)));
                        if (q == std::string::npos) break;
                        p = q + 1;
                    }
                    p = 0;
                    while (true) {
                        size_t q = ru.find('|', p);
                        ruToks.push_back(TrimAscii(q == std::string::npos ? ru.substr(p) : ru.substr(p, q - p)));
                        if (q == std::string::npos) break;
                        p = q + 1;
                    }
                    if (enToks.size() == ruToks.size()) {
                        for (size_t k = 0; k < enToks.size(); ++k) {
                            if (enToks[k].empty() || ruToks[k].empty() || enToks[k] == ruToks[k]) continue;
                            if (g_exactUtf8.find(enToks[k]) == g_exactUtf8.end()) {
                                g_exactUtf8.emplace(enToks[k], ruToks[k]);
                                g_exactWide.emplace(Utf8ToWide(enToks[k]), Utf8ToWide(ruToks[k]));
                            }
                        }
                    }
                }
            }
            if (j.contains("per_dll_overrides") && j["per_dll_overrides"].is_object()) {
                for (auto dit = j["per_dll_overrides"].begin(); dit != j["per_dll_overrides"].end(); ++dit) {
                    if (!dit.value().is_object()) continue;
                    std::string dllKey = ToLowerAscii(dit.key());
                    auto& u8Map = g_perDllUtf8[dllKey];
                    auto& wMap = g_perDllWide[dllKey];
                    for (auto kv = dit.value().begin(); kv != dit.value().end(); ++kv) {
                        if (!kv.value().is_string()) continue;
                        std::string en = kv.key();
                        std::string ru = kv.value().get<std::string>();
                        if (en.empty() || ru.empty()) continue;
                        u8Map[en] = ru;
                        wMap[Utf8ToWide(en)] = Utf8ToWide(ru);
                        if (en.find("%%") != std::string::npos) {
                            std::string enUn = UnescapeDoublePercent(en);
                            std::string ruUn = UnescapeDoublePercent(ru);
                            if (u8Map.find(enUn) == u8Map.end()) {
                                u8Map[enUn] = ruUn;
                                wMap[Utf8ToWide(enUn)] = Utf8ToWide(ruUn);
                            }
                        }
                    }
                }
            }
            if (j.contains("templates") && j["templates"].is_array()) {
                for (const auto& item : j["templates"]) {
                    if (!item.is_object()) continue;
                    if (!item.contains("pattern") || !item.contains("ru")) continue;
                    if (!item["pattern"].is_string() || !item["ru"].is_string()) continue;

                    CompiledTemplate tpl;
                    tpl.rawPattern = item["pattern"].get<std::string>();
                    tpl.rawRu = item["ru"].get<std::string>();
                    if (item.contains("dll") && item["dll"].is_string()) {
                        tpl.dllFilter = ToLowerAscii(item["dll"].get<std::string>());
                    }

                    bool ruPct = false;
                    if (ParseTemplateString(tpl.rawPattern, tpl.enLiterals, tpl.enSpecs, tpl.hasLiteralPercent) &&
                        ParseTemplateString(tpl.rawRu, tpl.ruLiterals, tpl.ruSpecs, ruPct) &&
                        tpl.enSpecs.size() == tpl.ruSpecs.size()) {
                        // Precompute O(1) structural pruning anchors (minLen & longest literal) for EN and RU!
                        tpl.enMinLen = 0;
                        for (const auto& lit : tpl.enLiterals) {
                            tpl.enMinLen += lit.size();
                            if (lit.size() > tpl.enAnchor.size()) tpl.enAnchor = lit;
                        }
                        tpl.ruMinLen = 0;
                        for (const auto& lit : tpl.ruLiterals) {
                            tpl.ruMinLen += lit.size();
                            if (lit.size() > tpl.ruAnchor.size()) tpl.ruAnchor = lit;
                        }
                        // CRITICAL: Do NOT patch `%s` templates In-RAM! If the format string is patched
                        // to Russian in RAM while a short `%s` arg ("Off"/"Normal") stays English, snprintf
                        // would produce a half-RU/half-EN string. Only allow In-RAM patching for purely
                        // numeric templates (no SpecKind::String)!
                        tpl.hasStringSpec = false;
                        for (SpecKind sk : tpl.enSpecs) {
                            if (sk == SpecKind::String) {
                                tpl.hasStringSpec = true;
                                break;
                            }
                        }
                        if (!tpl.hasStringSpec && tpl.enSpecs == tpl.ruSpecs) {
                            g_templateExactFmt[tpl.rawPattern] = tpl.rawRu;
                        }
                        g_templates.push_back(std::move(tpl));
                    }
                }
                // Sort templates longest fixed literal text first for most specific match!
                std::sort(g_templates.begin(), g_templates.end(),
                          [](const CompiledTemplate& a, const CompiledTemplate& b) {
                              size_t la = 0, lb = 0;
                              for (const auto& s : a.enLiterals) la += s.size();
                              for (const auto& s : b.enLiterals) lb += s.size();
                              return la > lb;
                          });
            }
        } catch (const std::exception& e) {
            LogInfo("Hooks: JSON parse error in dll_ui_dict.json: %s", e.what());
        }
    } else {
        LogInfo("Hooks: dll_ui_dict.json not found at %s", WideToUtf8(dictPath).c_str());
    }

    // Inject draw-time event names and sa_course names for dcbossrush.dll
    // (kept EN in merged .txt files so evclear/evprog and dcbossrush_records.txt stay 100% compatible!)
    auto& dcU8 = g_perDllUtf8["dcbossrush.dll"];
    auto& dcW = g_perDllWide["dcbossrush.dll"];
    for (const auto& kv : eventNameRu) {
        if (kv.first.empty() || kv.second.empty()) continue;
        std::string clean = NormalizeDcbossrushPunctuation(kv.second);
        dcU8[kv.first] = clean;
        dcW[Utf8ToWide(kv.first)] = Utf8ToWide(clean);
    }
    for (const auto& kv : saCourseRu) {
        if (kv.first.empty() || kv.second.empty()) continue;
        std::string clean = NormalizeDcbossrushPunctuation(kv.second);
        dcU8[kv.first] = clean;
        dcW[Utf8ToWide(kv.first)] = Utf8ToWide(clean);
    }

    LogInfo("Hooks: Loaded dll_ui_dict (%zu exact, %zu templates, %zu dcbossrush overrides)",
            g_exactUtf8.size(), g_templates.size(), dcU8.size());
    return true;
}

bool IsEnglishPluralSuffixSlot(const std::string& prevLiteral, const std::string& captured) {
    if (captured != "s" && captured != "S") return false;
    if (prevLiteral.empty()) return false;
    char last = prevLiteral.back();
    return (last >= 'a' && last <= 'z') || (last >= 'A' && last <= 'Z');
}

bool TryLookupTruncatedDcbossrushPrefix(const std::string& prefix, std::string& outRu) {
    if (prefix.size() < 9) return false;
    const std::string* matchRu = nullptr;

    auto scanMap = [&](const std::unordered_map<std::string, std::string>& m) -> bool {
        for (const auto& kv : m) {
            if (kv.first.size() > prefix.size() &&
                kv.first.compare(0, prefix.size(), prefix) == 0) {
                if (matchRu != nullptr && *matchRu != kv.second) {
                    return false; // Ambiguous
                }
                matchRu = &kv.second;
            }
        }
        return true;
    };

    auto dit = g_perDllUtf8.find("dcbossrush.dll");
    if (dit != g_perDllUtf8.end()) {
        if (!scanMap(dit->second)) return false;
        if (matchRu) {
            outRu = *matchRu;
            return true;
        }
    }
    if (!scanMap(g_exactUtf8)) return false;
    if (matchRu) {
        outRu = *matchRu;
        return true;
    }
    return false;
}

bool TranslateUiUtf8Rec(
    const std::string& input,
    const std::string& dllNameLower,
    std::string& outRu,
    int depth) {
    if (input.empty() || input.size() > 1536 || depth > 4) return false;

    // 1. Exact lookup (per-DLL override -> global exact) — O(1) hash lookup (allowed up to depth 4 for %s leaf args!)
    if (LookupExactUtf8Only(input, dllNameLower, outRu)) {
        outRu = PostProcessForDll(outRu, dllNameLower);
        return outRu != input;
    }
    if (depth >= 4) return false;

    // Fast byte scan: if input has ZERO ASCII letters [A-Za-z] (already pure Russian or pure numbers),
    // skip all English template matching and recursive splits immediately — EXCEPT normalize >U+04FF
    // punctuation (e.g. U+2014 '—' in stock CommonText.cat talisman names) for dcbossrush.dll!
    bool hasAsciiLetter = false;
    bool hasNonAscii = false;
    bool hasWidePunctByte = false;
    for (size_t i = 0; i < input.size(); ++i) {
        unsigned char c = static_cast<unsigned char>(input[i]);
        if ((c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z')) {
            hasAsciiLetter = true;
        } else if (c >= 0x80) {
            hasNonAscii = true;
            if (c == 0xE2 || (c == 0xC2 && i + 1 < input.size() &&
                              static_cast<unsigned char>(input[i + 1]) == 0xA0)) {
                hasWidePunctByte = true;
            }
        }
    }
    if (!hasAsciiLetter) {
        if (hasWidePunctByte && dllNameLower == "dcbossrush.dll") {
            std::string norm = NormalizeDcbossrushPunctuation(input);
            if (norm != input) {
                outRu = std::move(norm);
                return true;
            }
        }
        return false;
    }

    // 2. Preserve outer <color ...>...</color...> and <scale ...>...</scale...> rich-text wrappers
    // (e.g. "<color 000000>Events</color 000000>" or "<scale 0.85>Шаг 5/12  Soul Society</scale>")
    if (depth < 2 && input.size() > 16 && input.front() == '<' && input.back() == '>') {
        const bool isColor = (input.compare(0, 7, "<color ") == 0);
        const bool isScale = (input.compare(0, 7, "<scale ") == 0 || input.compare(0, 7, "<scale>") == 0);
        if (isColor || isScale) {
            const char* closeTag = isColor ? "</color" : "</scale";
            size_t openEnd = input.find('>', 6);
            size_t closeBeg = input.rfind(closeTag);
            if (openEnd != std::string::npos && closeBeg != std::string::npos && closeBeg > openEnd + 1) {
                std::string inner = input.substr(openEnd + 1, closeBeg - (openEnd + 1));
                std::string innerRu;
                if (inner.size() < input.size() && TranslateUiUtf8Rec(inner, dllNameLower, innerRu, depth + 1)) {
                    std::string rebuilt = input.substr(0, openEnd + 1) + innerRu + input.substr(closeBeg);
                    outRu = PostProcessForDll(rebuilt, dllNameLower);
                    return outRu != input;
                }
            }
        }
    }

    // 2b. Preserve outer ASCII double quotes "..." in dcbossrush.dll (e.g. '"EVENT CLEARED -- <reward>"')
    if (depth < 2 && dllNameLower == "dcbossrush.dll" && input.size() >= 4 &&
        input.front() == '"' && input.back() == '"' &&
        input.find('"', 1) == input.size() - 1) {
        std::string inner = input.substr(1, input.size() - 2);
        std::string innerRu;
        if (inner.size() < input.size() && TranslateUiUtf8Rec(inner, dllNameLower, innerRu, depth + 1)) {
            outRu = PostProcessForDll("\"" + innerRu + "\"", dllNameLower);
            return outRu != input;
        }
    }

    // 3. Compiled printf template matcher (2-pass: exact DLL match first, then cross-DLL fallback!)
    // O(1) prefix + suffix + minLen + longest-anchor pruning rejects 99.9% of templates in nanoseconds,
    // and MatchTemplatePartsRec enforces a hard 64-step budget so exponential backtracking is impossible!
    for (int pass = 0; pass < 2; ++pass) {
        for (const auto& tpl : g_templates) {
            const bool exactDllMatch = (!tpl.dllFilter.empty() && !dllNameLower.empty() && tpl.dllFilter == dllNameLower);
            if (pass == 0) {
                if (!exactDllMatch) continue;
            } else {
                if (exactDllMatch) continue;
            }
            if (input.size() >= tpl.enMinLen) {
                const std::string& lead = tpl.enLiterals[0];
                const std::string& tail = tpl.enLiterals.back();
                bool leadOk = lead.empty() || input.compare(0, lead.size(), lead) == 0;
                bool tailOk = tail.empty() ||
                              (input.size() >= tail.size() &&
                               input.compare(input.size() - tail.size(), tail.size(), tail) == 0);
                if (leadOk && tailOk &&
                    (tpl.enAnchor.empty() || input.find(tpl.enAnchor) != std::string::npos)) {
                    std::vector<std::string> captures;
                    captures.reserve(tpl.enSpecs.size());
                    if (MatchTemplateRec(tpl, input, 0, lead.size(), captures)) {
                        std::string built;
                        built.reserve(tpl.rawRu.size() + input.size());
                        for (size_t i = 0; i < tpl.ruSpecs.size(); ++i) {
                            built.append(tpl.ruLiterals[i]);
                            std::string arg = captures[i];
                            if (tpl.ruSpecs[i] == SpecKind::String) {
                                if (IsEnglishPluralSuffixSlot(tpl.enLiterals[i], arg)) {
                                    arg.clear();
                                } else if (!arg.empty() && arg.size() < input.size()) {
                                    std::string argRu;
                                    if (TranslateUiUtf8Rec(arg, dllNameLower, argRu, depth + 1)) {
                                        arg = std::move(argRu);
                                    }
                                }
                            }
                            built.append(arg);
                        }
                        built.append(tpl.ruLiterals.back());
                        outRu = PostProcessForDll(built, dllNameLower);
                        return outRu != input;
                    }
                }
            }

            // Reverse RU-template pass ONLY when input has BOTH Russian (non-ASCII) AND English letters
            // (e.g. a Russian template carrying an untranslated English %s argument)!
            if (tpl.hasStringSpec && hasNonAscii && input.size() >= tpl.ruMinLen) {
                const std::string& ruLead = tpl.ruLiterals[0];
                const std::string& ruTail = tpl.ruLiterals.back();
                bool leadOk = ruLead.empty() || input.compare(0, ruLead.size(), ruLead) == 0;
                bool tailOk = ruTail.empty() ||
                              (input.size() >= ruTail.size() &&
                               input.compare(input.size() - ruTail.size(), ruTail.size(), ruTail) == 0);
                if (leadOk && tailOk &&
                    (tpl.ruAnchor.empty() || input.find(tpl.ruAnchor) != std::string::npos)) {
                    std::vector<std::string> captures;
                    captures.reserve(tpl.ruSpecs.size());
                    int stepsLeft = 64;
                    if (MatchTemplatePartsRec(tpl.ruLiterals, tpl.ruSpecs, input, 0, ruLead.size(), captures, stepsLeft)) {
                        std::string built;
                        built.reserve(input.size() + 32);
                        bool anyArgChanged = false;
                        for (size_t i = 0; i < tpl.ruSpecs.size(); ++i) {
                            built.append(tpl.ruLiterals[i]);
                            std::string arg = captures[i];
                            if (tpl.ruSpecs[i] == SpecKind::String) {
                                if (IsEnglishPluralSuffixSlot(tpl.enLiterals[i], arg)) {
                                    arg.clear();
                                    anyArgChanged = true;
                                } else if (!arg.empty() && arg.size() < input.size()) {
                                    std::string argRu;
                                    if (TranslateUiUtf8Rec(arg, dllNameLower, argRu, depth + 1) && argRu != arg) {
                                        arg = std::move(argRu);
                                        anyArgChanged = true;
                                    }
                                }
                            }
                            built.append(arg);
                        }
                        built.append(tpl.ruLiterals.back());
                        if (anyArgChanged) {
                            outRu = PostProcessForDll(built, dllNameLower);
                            return outRu != input;
                        }
                    }
                }
            }
        }
    }

    // 3b. Truncated Ally Talisman description fallback for dcbossrush.dll
    // (e.g. "Brings Рукия Кучики into your party for this fight. Used up when", truncated before
    // "the fight starts." at ~64 chars / ~75B inside dcbossrush.dll before reaching our hook!)
    if (depth < 2 && dllNameLower == "dcbossrush.dll" && input.size() > 28 &&
        input.compare(0, 7, "Brings ") == 0) {
        static constexpr std::string_view kIntoParty = " into your party for ";
        size_t marker = input.find(kIntoParty, 7);
        if (marker != std::string::npos && marker > 7) {
            std::string who = input.substr(7, marker - 7);
            std::string whoRu;
            if (who.size() < input.size() && TranslateUiUtf8Rec(who, dllNameLower, whoRu, depth + 1)) {
                who = std::move(whoRu);
            }
            std::string_view tail(input.data() + marker + kIntoParty.size(),
                                  input.size() - (marker + kIntoParty.size()));
            std::string rebuilt;
            if (tail.compare(0, 3, "thi") == 0) {
                // "Призывает <who> в ваш отряд на этот бой. Расходуется в начале боя."
                rebuilt = "\xD0\x9F\xD1\x80\xD0\xB8\xD0\xB7\xD1\x8B\xD0\xB2\xD0\xB0\xD0\xB5\xD1\x82 " + who +
                          " \xD0\xB2 \xD0\xB2\xD0\xB0\xD1\x88 \xD0\xBE\xD1\x82\xD1\x80\xD1\x8F\xD0\xB4 "
                          "\xD0\xBD\xD0\xB0 \xD1\x8D\xD1\x82\xD0\xBE\xD1\x82 \xD0\xB1\xD0\xBE\xD0\xB9. "
                          "\xD0\xA0\xD0\xB0\xD1\x81\xD1\x85\xD0\xBE\xD0\xB4\xD1\x83\xD0\xB5\xD1\x82\xD1\x81\xD1\x8F "
                          "\xD0\xB2 \xD0\xBD\xD0\xB0\xD1\x87\xD0\xB0\xD0\xBB\xD0\xB5 \xD0\xB1\xD0\xBE\xD1\x8F.";
            } else if (tail.compare(0, 5, "the n") == 0 || tail.compare(0, 4, "next") == 0) {
                // "Призывает <who> в ваш отряд на следующий бой. Расходуется в начале боя."
                rebuilt = "\xD0\x9F\xD1\x80\xD0\xB8\xD0\xB7\xD1\x8B\xD0\xB2\xD0\xB0\xD0\xB5\xD1\x82 " + who +
                          " \xD0\xB2 \xD0\xB2\xD0\xB0\xD1\x88 \xD0\xBE\xD1\x82\xD1\x80\xD1\x8F\xD0\xB4 "
                          "\xD0\xBD\xD0\xB0 \xD1\x81\xD0\xBB\xD0\xB5\xD0\xB4\xD1\x83\xD1\x8E\xD1\x89\xD0\xB8\xD0\xB9 "
                          "\xD0\xB1\xD0\xBE\xD0\xB9. \xD0\xA0\xD0\xB0\xD1\x81\xD1\x85\xD0\xBE\xD0\xB4\xD1\x83\xD0\xB5\xD1\x82\xD1\x81\xD1\x8F "
                          "\xD0\xB2 \xD0\xBD\xD0\xB0\xD1\x87\xD0\xB0\xD0\xBB\xD0\xB5 \xD0\xB1\xD0\xBE\xD1\x8F.";
            } else if (tail.compare(0, 3, "one") == 0) {
                // "Призывает <who> в ваш отряд на один бой."
                rebuilt = "\xD0\x9F\xD1\x80\xD0\xB8\xD0\xB7\xD1\x8B\xD0\xB2\xD0\xB0\xD0\xB5\xD1\x82 " + who +
                          " \xD0\xB2 \xD0\xB2\xD0\xB0\xD1\x88 \xD0\xBE\xD1\x82\xD1\x80\xD1\x8F\xD0\xB4 "
                          "\xD0\xBD\xD0\xB0 \xD0\xBE\xD0\xB4\xD0\xB8\xD0\xBD \xD0\xB1\xD0\xBE\xD0\xB9.";
            } else if (tail.empty() || tail == "t" || tail == "th" || tail == "the" || tail == "the ") {
                // Extremely long fighter name truncated right after "for "
                rebuilt = "\xD0\x9F\xD1\x80\xD0\xB8\xD0\xB7\xD1\x8B\xD0\xB2\xD0\xB0\xD0\xB5\xD1\x82 " + who +
                          " \xD0\xB2 \xD0\xB2\xD0\xB0\xD1\x88 \xD0\xBE\xD1\x82\xD1\x80\xD1\x8F\xD0\xB4 "
                          "\xD0\xBD\xD0\xB0 \xD1\x8D\xD1\x82\xD0\xBE\xD1\x82 \xD0\xB1\xD0\xBE\xD0\xB9.";
            }
            if (!rebuilt.empty()) {
                outRu = PostProcessForDll(rebuilt, dllNameLower);
                return outRu != input;
            }
        }
    }

    // 4. Multi-line '\n' fallback (handles framedata.dll's 8-line HUD block, tag2v2.dll 2-line HUD, etc.!)
    if (depth < 2 && input.find('\n') != std::string::npos) {
        std::string built;
        built.reserve(input.size() + 64);
        bool anyLineChanged = false;
        size_t start = 0;
        size_t lineCount = 0;
        while (true) {
            size_t nl = input.find('\n', start);
            if (++lineCount > 32) {
                built.append(input, start, input.size() - start);
                break;
            }
            std::string line = (nl == std::string::npos) ? input.substr(start) : input.substr(start, nl - start);
            bool hasCr = !line.empty() && line.back() == '\r';
            if (hasCr) line.pop_back();

            std::string lineRu;
            if (!line.empty() && line.size() < input.size() &&
                TranslateUiUtf8Rec(line, dllNameLower, lineRu, depth + 1)) {
                built.append(lineRu);
                anyLineChanged = true;
            } else {
                built.append(line);
            }
            if (hasCr) built.push_back('\r');
            if (nl == std::string::npos) break;
            built.push_back('\n');
            start = nl + 1;
        }
        if (anyLineChanged) {
            outRu = PostProcessForDll(built, dllNameLower);
            return outRu != input;
        }
    }

    // 5. Pipe-delimited list / composite banner fallback
    // Handles BOTH "Normal|Always On|Off" AND "ACTIVE   |   Halloween -- Rebalance V1.7"
    if (depth < 2 && input.find('|') != std::string::npos && input.find('\n') == std::string::npos) {
        std::string built;
        built.reserve(input.size() + 32);
        bool anyChanged = false;
        size_t start = 0;
        size_t segCount = 0;
        while (true) {
            size_t p = input.find('|', start);
            if (++segCount > 16) {
                built.append(input, start, input.size() - start);
                break;
            }
            std::string rawTok = (p == std::string::npos) ? input.substr(start) : input.substr(start, p - start);
            size_t lws = 0;
            while (lws < rawTok.size() && (rawTok[lws] == ' ' || rawTok[lws] == '\t')) ++lws;
            size_t rws = rawTok.size();
            while (rws > lws && (rawTok[rws - 1] == ' ' || rawTok[rws - 1] == '\t')) --rws;
            std::string core = rawTok.substr(lws, rws - lws);

            std::string tokRu;
            if (!core.empty() && core.size() < input.size() &&
                TranslateUiUtf8Rec(core, dllNameLower, tokRu, depth + 1)) {
                built.append(rawTok, 0, lws);
                built.append(SanitizeNoPipeOrNewline(tokRu));
                built.append(rawTok, rws, rawTok.size() - rws);
                anyChanged = true;
            } else {
                built.append(rawTok);
            }
            if (p == std::string::npos) break;
            built.push_back('|');
            start = p + 1;
        }
        if (anyChanged) {
            outRu = PostProcessForDll(built, dllNameLower);
            return outRu != input;
        }
    }

    // 5b. Bounded duo / multi-fighter " & " fallback (runs strictly AFTER exact dict, wrappers,
    // templates, multi-line, and pipe splits so "Save & Quit" / "Player & CPU vs CPU" stay exact!).
    // Handles Adventure duo captains formatted with "%s & %s" (e.g. "Coyote Starrk & Rudbornn Chelute"
    // or "Coyote Starrk & ???") both standalone and inside template %s slots up to depth 3.
    if (depth < 4 &&
        input.find(" & ") != std::string::npos &&
        input.find('\n') == std::string::npos &&
        input.find('\r') == std::string::npos) {
        std::vector<std::string> translatedParts;
        translatedParts.reserve(4);
        bool allValid = true;
        bool anyChanged = false;
        size_t start = 0;
        while (true) {
            if (translatedParts.size() >= 6) {
                allValid = false;
                break;
            }
            size_t amp = input.find(" & ", start);
            std::string_view rawPart = (amp == std::string::npos)
                ? std::string_view(input.data() + start, input.size() - start)
                : std::string_view(input.data() + start, amp - start);
            std::string part = TrimAscii(rawPart);
            if (part.empty()) {
                allValid = false;
                break;
            }
            std::string partRu;
            if (LookupExactUtf8Only(part, dllNameLower, partRu)) {
                if (partRu != part) anyChanged = true;
                translatedParts.push_back(std::move(partRu));
            } else {
                bool partHasAscii = false;
                for (unsigned char ch : part) {
                    if ((ch >= 'A' && ch <= 'Z') || (ch >= 'a' && ch <= 'z')) {
                        partHasAscii = true;
                        break;
                    }
                }
                if (!partHasAscii) {
                    // Already Cyrillic, digits, or placeholder like "???" -> keep verbatim
                    translatedParts.push_back(std::move(part));
                } else {
                    // Unrecognized English token -> refuse partial corruption
                    allValid = false;
                    break;
                }
            }
            if (amp == std::string::npos) break;
            start = amp + 3;
        }
        if (allValid && anyChanged && translatedParts.size() >= 2) {
            std::string built;
            built.reserve(input.size() + 32);
            for (size_t i = 0; i < translatedParts.size(); ++i) {
                if (i > 0) built.append(" \xD0\xB8 "); // " и "
                built.append(translatedParts[i]);
            }
            outRu = PostProcessForDll(built, dllNameLower);
            return outRu != input;
        }
    }

    // 6. Ellipsis-truncated fallback for dcbossrush.dll (in case a caller truncated before draw)
    if (depth == 0 && dllNameLower == "dcbossrush.dll" && input.size() >= 12 &&
        input.compare(input.size() - 3, 3, "...") == 0) {
        std::string prefix = input.substr(0, input.size() - 3);
        std::string fullRu;
        if (TryLookupTruncatedDcbossrushPrefix(prefix, fullRu)) {
            outRu = PostProcessForDll(fullRu, dllNameLower);
            return outRu != input;
        }
    }

    // 7. Mixed ASCII+Cyrillic fallback: even when no translation matched, still normalize
    // >U+04FF punctuation (e.g. U+2014 '—') for dcbossrush.dll bitmap fonts!
    if (depth == 0 && hasWidePunctByte && dllNameLower == "dcbossrush.dll") {
        std::string norm = NormalizeDcbossrushPunctuation(input);
        if (norm != input) {
            outRu = std::move(norm);
            return true;
        }
    }

    return false;
}

} // namespace

bool TranslateUiUtf8(const std::string& input, const std::string& dllNameLower, std::string& outRu) {
    return TranslateUiUtf8Rec(input, dllNameLower, outRu, 0);
}

std::string FormatTitleVersionLine(std::string_view baseTitle) {
    while (!baseTitle.empty() && (baseTitle.back() == '\r' || baseTitle.back() == '\n')) {
        baseTitle.remove_suffix(1);
    }
    if (baseTitle.empty()) {
        return {};
    }
    static constexpr std::string_view kRuMarker =
        "\xD1\x80\xD1\x83\xD1\x81\xD0\xB8\xD1\x84\xD0\xB8\xD0\xBA\xD0\xB0\xD1\x82\xD0\xBE\xD1\x80\xD0\xB0";
    if (baseTitle.find(kRuLocalizationVersionLabel) != std::string_view::npos ||
        baseTitle.find(kRuMarker) != std::string_view::npos) {
        return std::string(baseTitle);
    }
    std::string out;
    out.reserve(baseTitle.size() + 1 + std::strlen(kRuLocalizationVersionLabel));
    out.append(baseTitle.data(), baseTitle.size());
    out.push_back('\n');
    out.append(kRuLocalizationVersionLabel);
    return out;
}

bool TranslateUiWide(const std::wstring& input, const std::string& dllNameLower, std::wstring& outRu) {
    if (input.empty()) return false;

    // 1. Fast UTF-16 exact lookup
    if (!dllNameLower.empty()) {
        auto dit = g_perDllWide.find(dllNameLower);
        if (dit != g_perDllWide.end()) {
            auto it = dit->second.find(input);
            if (it != dit->second.end()) {
                outRu = it->second;
                return outRu != input;
            }
        }
    }
    auto it = g_exactWide.find(input);
    if (it != g_exactWide.end()) {
        if (dllNameLower == "dcbossrush.dll") {
            outRu = Utf8ToWide(NormalizeDcbossrushPunctuation(WideToUtf8(it->second)));
        } else {
            outRu = it->second;
        }
        return outRu != input;
    }

    // 2. Fallback to UTF-8 template/pipe translation
    std::string u8 = WideToUtf8(input);
    std::string u8Ru;
    if (TranslateUiUtf8(u8, dllNameLower, u8Ru)) {
        outRu = Utf8ToWide(u8Ru);
        return outRu != input;
    }
    return false;
}

bool LoadDllUiDictForTest(
    const std::wstring& dictPath,
    const std::unordered_map<std::string, std::string>& eventNameRu,
    const std::unordered_map<std::string, std::string>& saCourseRu) {
    return LoadUiDictInternal(dictPath, eventNameRu, saCourseRu);
}

bool DllTextHooksInitialize(
    const std::wstring& gameDir,
    const Config& cfg,
    const std::unordered_map<std::string, std::string>& eventNameRu,
    const std::unordered_map<std::string, std::string>& saCourseRu) {
    HookGuard guard;
    g_cfg = cfg;
    std::wstring dictPath = gameDir + L"\\BleachRO_RU\\dict\\dll_ui_dict.json";
    return LoadUiDictInternal(dictPath, eventNameRu, saCourseRu);
}

bool DllTextHooksInstallLoadWatcher() {
    HookGuard guard;
    if (!g_cfg.enabled) return true;

    SeedFastSysModules();

    auto hookApiFallback = [](HMODULE primary, HMODULE fallback, const char* name, void* detour, void** orig) {
        FARPROC fn = primary ? GetProcAddress(primary, name) : nullptr;
        if (!fn && fallback) fn = GetProcAddress(fallback, name);
        if (!fn) return;
        if (MH_CreateHook(reinterpret_cast<void*>(fn), detour, orig) == MH_OK) {
            MH_EnableHook(reinterpret_cast<void*>(fn));
        }
    };

    // Stage 1: ONLY watch LoadLibrary* so VFS tracks loaded plugin ranges and Stage 2 knows
    // when dinput8.dll finishes loading ReBalanceOfSouls\*.dll. Zero EXE bytes modified yet!
    HMODULE hKb = GetModuleHandleW(L"kernelbase.dll");
    HMODULE hK32 = GetModuleHandleW(L"kernel32.dll");
    hookApiFallback(hKb, hK32, "LoadLibraryA", reinterpret_cast<void*>(&Hook_LoadLibraryA), reinterpret_cast<void**>(&g_origLoadLibraryA));
    hookApiFallback(hKb, hK32, "LoadLibraryW", reinterpret_cast<void*>(&Hook_LoadLibraryW), reinterpret_cast<void**>(&g_origLoadLibraryW));
    hookApiFallback(hKb, hK32, "LoadLibraryExA", reinterpret_cast<void*>(&Hook_LoadLibraryExA), reinterpret_cast<void**>(&g_origLoadLibraryExA));
    hookApiFallback(hKb, hK32, "LoadLibraryExW", reinterpret_cast<void*>(&Hook_LoadLibraryExW), reinterpret_cast<void**>(&g_origLoadLibraryExW));

    LogInfo("Hooks: Stage 1 LoadLibrary watcher active (EXE bytes untouched during plugin BrosPluginInit)");
    return true;
}

bool DllTextHooksWaitAndInstallStage2(const std::atomic<bool>& shuttingDown) {
    HookGuard guard;
    if (!g_cfg.enabled) return true;

    const bool hasDinput8 = (GetModuleHandleW(L"dinput8.dll") != nullptr);
    const ULONGLONG startTick = GetTickCount64();

    // If dinput8.dll is present (real game or fake-dinput8 host), wait for ReBalanceOfSouls\*.dll
    // loads to finish and settle for 750 ms so EVERY plugin's BrosPluginInit() completes while
    // BLEACH_Rebirth_of_Souls.exe prologue bytes (0x8DFE0 etc.) are 100% stock!
    if (hasDinput8) {
        while (!shuttingDown.load(std::memory_order_acquire)) {
            const ULONGLONG now = GetTickCount64();
            const uint32_t cnt = g_rebalanceLoadCount.load(std::memory_order_acquire);
            const ULONGLONG lastTick = g_lastRebalanceLoadTick.load(std::memory_order_acquire);
            if (cnt >= 1 && lastTick > 0 && now >= lastTick && (now - lastTick) >= 750) {
                break;
            }
            if (cnt == 0 && (now - startTick) >= 3000) {
                break;
            }
            if ((now - startTick) >= 10000) {
                break;
            }
            Sleep(50);
        }
    }

    if (shuttingDown.load(std::memory_order_acquire)) {
        return false;
    }

    const ULONGLONG waitedMs = GetTickCount64() - startTick;
    LogInfo("Hooks: Stage 2 starting (dinput8=%d, plugins_seen=%u, waited=%llu ms)",
            hasDinput8 ? 1 : 0, g_rebalanceLoadCount.load(std::memory_order_acquire),
            static_cast<unsigned long long>(waitedMs));

    auto hookApiFallback = [](HMODULE primary, HMODULE fallback, const char* name, void* detour, void** orig) {
        FARPROC fn = primary ? GetProcAddress(primary, name) : nullptr;
        if (!fn && fallback) fn = GetProcAddress(fallback, name);
        if (!fn) return;
        if (MH_CreateHook(reinterpret_cast<void*>(fn), detour, orig) == MH_OK) {
            MH_EnableHook(reinterpret_cast<void*>(fn));
        }
    };

    HMODULE hKb = GetModuleHandleW(L"kernelbase.dll");
    HMODULE hK32 = GetModuleHandleW(L"kernel32.dll");
    HMODULE hUser = GetModuleHandleW(L"user32.dll");
    HMODULE hGdi = GetModuleHandleW(L"gdi32.dll");

    hookApiFallback(hKb, hK32, "MultiByteToWideChar", reinterpret_cast<void*>(&Hook_MultiByteToWideChar), reinterpret_cast<void**>(&g_origMultiByteToWideChar));

    if (hUser) {
        hookApiFallback(hUser, nullptr, "DrawTextW", reinterpret_cast<void*>(&Hook_DrawTextW), reinterpret_cast<void**>(&g_origDrawTextW));
        hookApiFallback(hUser, nullptr, "SetWindowTextW", reinterpret_cast<void*>(&Hook_SetWindowTextW), reinterpret_cast<void**>(&g_origSetWindowTextW));
        hookApiFallback(hUser, nullptr, "MessageBoxW", reinterpret_cast<void*>(&Hook_MessageBoxW), reinterpret_cast<void**>(&g_origMessageBoxW));
    }
    if (hGdi) {
        hookApiFallback(hGdi, nullptr, "TextOutW", reinterpret_cast<void*>(&Hook_TextOutW), reinterpret_cast<void**>(&g_origTextOutW));
        hookApiFallback(hGdi, nullptr, "GetTextExtentPoint32W", reinterpret_cast<void*>(&Hook_GetTextExtentPoint32W), reinterpret_cast<void**>(&g_origGetTextExtentPoint32W));
    }

    // Hook verified stock BLEACH_Rebirth_of_Souls.exe text setters (NOW safe after BrosPluginInit!)
    HMODULE hExe = GetModuleHandleW(nullptr);
    if (hExe) {
        auto exeBase = reinterpret_cast<uintptr_t>(hExe);
        size_t exeImgSize = 0;
        auto* exeDos = reinterpret_cast<const IMAGE_DOS_HEADER*>(exeBase);
        if (exeDos->e_magic == IMAGE_DOS_SIGNATURE) {
            auto* exeNt = reinterpret_cast<const IMAGE_NT_HEADERS*>(exeBase + exeDos->e_lfanew);
            if (exeNt->Signature == IMAGE_NT_SIGNATURE) {
                exeImgSize = exeNt->OptionalHeader.SizeOfImage;
            }
        }

        void* fnStrCtor = reinterpret_cast<void*>(exeBase + kExeRvaEngineStringCtor);
        if (VerifyBytesSafe(fnStrCtor, kSigEngineStringCtor, sizeof(kSigEngineStringCtor))) {
            if (MH_CreateHook(fnStrCtor, reinterpret_cast<void*>(&Hook_EngineStringCtor),
                              reinterpret_cast<void**>(&g_origEngineStringCtor)) == MH_OK) {
                MH_EnableHook(fnStrCtor);
                LogInfo("Hooks: Attached EXE EngineString_Ctor @ +0x8DFE0");
            }
        } else {
            LogInfo("Hooks: EXE +0x8DFE0 signature mismatch (skipped safely)");
        }

        void* fnSetRow = reinterpret_cast<void*>(exeBase + kExeRvaSetRowText);
        if (VerifyBytesSafe(fnSetRow, kSigSetRowText, sizeof(kSigSetRowText))) {
            if (MH_CreateHook(fnSetRow, reinterpret_cast<void*>(&Hook_SetRowText),
                              reinterpret_cast<void**>(&g_origSetRowText)) == MH_OK) {
                MH_EnableHook(fnSetRow);
                LogInfo("Hooks: Attached EXE SetRowText @ +0x308070");
            }
        } else {
            LogInfo("Hooks: EXE +0x308070 signature mismatch (skipped safely)");
        }

        uintptr_t directTextRva = kExeRvaUiBaseSetDirectText;
        void* fnSetDirect = reinterpret_cast<void*>(exeBase + kExeRvaUiBaseSetDirectText);
        if (!VerifyBytesSafe(fnSetDirect, kSigUiBaseSetDirectText, sizeof(kSigUiBaseSetDirectText))) {
            fnSetDirect = exeImgSize
                              ? FindUniquePatternInTextSection(
                                    exeBase, exeImgSize,
                                    kSigUiBaseSetDirectText, sizeof(kSigUiBaseSetDirectText),
                                    &directTextRva)
                              : nullptr;
        }
        if (fnSetDirect) {
            if (MH_CreateHook(fnSetDirect, reinterpret_cast<void*>(&Hook_UiBaseSetDirectText),
                              reinterpret_cast<void**>(&g_origUiBaseSetDirectText)) == MH_OK) {
                MH_EnableHook(fnSetDirect);
                LogInfo("Hooks: Attached EXE CUiBase::SetDirectText @ +0x%zX", directTextRva);
            }
        } else {
            LogInfo("Hooks: EXE CUiBase::SetDirectText signature not found (skipped safely)");
        }

        uintptr_t pauseRowRva = kExeRvaPauseMenuSetRowText;
        void* fnPauseRow = reinterpret_cast<void*>(exeBase + kExeRvaPauseMenuSetRowText);
        if (!VerifyBytesSafe(fnPauseRow, kSigPauseMenuSetRowText, sizeof(kSigPauseMenuSetRowText))) {
            fnPauseRow = exeImgSize
                             ? FindUniquePatternInTextSection(
                                   exeBase, exeImgSize,
                                   kSigPauseMenuSetRowText, sizeof(kSigPauseMenuSetRowText),
                                   &pauseRowRva)
                             : nullptr;
        }
        if (fnPauseRow) {
            if (MH_CreateHook(fnPauseRow, reinterpret_cast<void*>(&Hook_PauseMenuSetRowText),
                              reinterpret_cast<void**>(&g_origPauseMenuSetRowText)) == MH_OK) {
                MH_EnableHook(fnPauseRow);
                LogInfo("Hooks: Attached EXE PauseMenuSetRowText @ +0x%zX", pauseRowRva);
            }
        } else {
            LogInfo("Hooks: EXE PauseMenuSetRowText signature not found (skipped safely)");
        }
    }

    // Publish Stage 2 ready BEFORE enumerating so any concurrent LoadLibrary also attaches cleanly
    g_stage2Ready.store(true, std::memory_order_release);

    // Attach to ALL ReBalance UI plugins loaded so far (enumerated via K32EnumProcessModules)
    using FnK32EnumProcessModules = BOOL(WINAPI*)(HANDLE, HMODULE*, DWORD, LPDWORD);
    auto fnEnumMods = hK32 ? reinterpret_cast<FnK32EnumProcessModules>(
                                 reinterpret_cast<void*>(GetProcAddress(hK32, "K32EnumProcessModules")))
                           : nullptr;
    if (fnEnumMods) {
        std::vector<HMODULE> mods(256);
        DWORD needed = 0;
        if (fnEnumMods(GetCurrentProcess(), mods.data(), static_cast<DWORD>(mods.size() * sizeof(HMODULE)), &needed)) {
            size_t count = needed / sizeof(HMODULE);
            if (count > mods.size()) {
                mods.resize(count);
                if (fnEnumMods(GetCurrentProcess(), mods.data(), needed, &needed)) {
                    count = needed / sizeof(HMODULE);
                } else {
                    count = 0;
                }
            }
            for (size_t i = 0; i < count; ++i) {
                if (mods[i]) RegisterAndAttachUiModule(mods[i]);
            }
        }
    } else {
        for (const char* name : kUiPluginDllNames) {
            std::wstring wn = Utf8ToWide(name);
            HMODULE hm = GetModuleHandleW(wn.c_str());
            if (hm) RegisterAndAttachUiModule(hm);
        }
    }

    g_hooksReady.store(true, std::memory_order_release);
    LogInfo("Hooks: Stage 2 complete (all EXE + Win32 + UI DLL hooks active)");
    return true;
}

void DllTextHooksNotifyModuleLoaded(HMODULE hMod) {
    if (!hMod) return;
    OnModuleLoadedWatched(hMod);
}

void DllTextHooksRevertRamPatches() {
    HookGuard guard;
    AcquireSRWLockExclusive(&g_ramPatchLock);
    for (auto it = g_ramPatches.rbegin(); it != g_ramPatches.rend(); ++it) {
        DWORD oldProt = 0;
        size_t sz = it->isRel32 ? 4 : 8;
        if (VirtualProtect(it->addr, sz, PAGE_EXECUTE_READWRITE, &oldProt)) {
            if (it->isRel32) {
                uint32_t v = static_cast<uint32_t>(it->origValue);
                std::memcpy(it->addr, &v, 4);
            } else {
                std::memcpy(it->addr, &it->origValue, 8);
            }
            VirtualProtect(it->addr, sz, oldProt, &oldProt);
            if (it->isRel32) FlushInstructionCache(GetCurrentProcess(), it->addr, 4);
        }
    }
    g_ramPatches.clear();
    ReleaseSRWLockExclusive(&g_ramPatchLock);
}

void DllTextHooksShutdown() {
    g_hooksReady.store(false, std::memory_order_release);
    g_stage2Ready.store(false, std::memory_order_release);
    g_replayWrapReady.store(false, std::memory_order_release);
    g_replayWrapHooked.store(false, std::memory_order_release);
    g_replayDrawHooked.store(false, std::memory_order_release);
    g_dcrebornTitleReady.store(false, std::memory_order_release);
    g_dcrebornTitleHooked.store(false, std::memory_order_release);
    HookGuard guard;

    DllTextHooksRevertRamPatches();

    AcquireSRWLockExclusive(&g_ramPatchLock);
    for (const auto& a : g_ramArenas) {
        if (a.base) VirtualFree(a.base, 0, MEM_RELEASE);
    }
    g_ramArenas.clear();
    ReleaseSRWLockExclusive(&g_ramPatchLock);
}

} // namespace bleach_ru
