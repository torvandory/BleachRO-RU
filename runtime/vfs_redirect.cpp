#include "vfs_redirect.h"
#include "cat_tex_patcher.h"
#include "dll_text_hooks.h"
#include "pzzecat_merger.h"
#include "txt_merger.h"

#include "third_party/minhook/include/MinHook.h"
#include "third_party/nlohmann/json.hpp"

#include <algorithm>
#include <cstring>
#include <memory>
#include <vector>

namespace bleach_ru {

namespace {

constexpr uint32_t kMergerVersion = 5;

struct RedirectEntry {
    std::wstring targetAbsPath;
    bool isFontEnUs = false;
    bool isCatFile = false;
};

struct LazySlot {
    LazyTexTarget spec;
    std::atomic<uint8_t> state{0}; // 0 = pending, 1 = ready, 2 = failed/skipped (negative memoization)
    std::wstring resolvedCacheAbs;
};

struct ModuleRange {
    uintptr_t start = 0;
    uintptr_t end = 0;
    CallerKind kind = CallerKind::Other;
    bool isIgnoredSystem = false;
};

// Immutable map structures after VfsInitializeAndBuildCache completes (before g_initReady = true)
std::wstring g_gameDir;
std::wstring g_gameDirNorm;
Config g_cfg;
std::unordered_map<std::wstring, RedirectEntry> g_redirectMap;
std::unordered_map<std::wstring, std::unique_ptr<LazySlot>> g_lazyMap;
SRWLOCK g_lazyBuildLock = SRWLOCK_INIT;

// Atomic state
std::atomic<bool> g_initReady{false};
std::atomic<bool> g_minhookActive{false};
std::atomic<DWORD> g_initThreadId{0};
std::atomic<int> g_detectedLang{static_cast<int>(LangState::Unknown)};
HANDLE g_initDoneEvent = nullptr;

// Module range cache protected by SRWLOCK
SRWLOCK g_modLock = SRWLOCK_INIT;
std::vector<ModuleRange> g_modRanges;

// Early IAT hook state (EXE's own imports for CreateFileW/A + dinput8.dll's LoadLibrary* imports)
using FnCreateFileW = HANDLE(WINAPI*)(LPCWSTR, DWORD, DWORD, LPSECURITY_ATTRIBUTES, DWORD, DWORD, HANDLE);
using FnCreateFileA = HANDLE(WINAPI*)(LPCSTR, DWORD, DWORD, LPSECURITY_ATTRIBUTES, DWORD, DWORD, HANDLE);
using FnLoadLibraryA = HMODULE(WINAPI*)(LPCSTR);
using FnLoadLibraryW = HMODULE(WINAPI*)(LPCWSTR);
using FnLoadLibraryExA = HMODULE(WINAPI*)(LPCSTR, HANDLE, DWORD);
using FnLoadLibraryExW = HMODULE(WINAPI*)(LPCWSTR, HANDLE, DWORD);
using FnGetFileAttributesW = DWORD(WINAPI*)(LPCWSTR);
using FnGetFileAttributesA = DWORD(WINAPI*)(LPCSTR);
using FnGetFileAttributesExW = BOOL(WINAPI*)(LPCWSTR, GET_FILEEX_INFO_LEVELS, LPVOID);
using FnGetFileAttributesExA = BOOL(WINAPI*)(LPCSTR, GET_FILEEX_INFO_LEVELS, LPVOID);
using FnAddFontResourceExW = int(WINAPI*)(LPCWSTR, DWORD, PVOID);
using FnAddFontResourceW = int(WINAPI*)(LPCWSTR);
using FnAddFontResourceExA = int(WINAPI*)(LPCSTR, DWORD, PVOID);

void** g_iatSlotCreateFileW = nullptr;
void** g_iatSlotCreateFileA = nullptr;
FnCreateFileW g_origIatCreateFileW = nullptr;
FnCreateFileA g_origIatCreateFileA = nullptr;

void** g_iatSlotDinput8LoadLibA = nullptr;
void** g_iatSlotDinput8LoadLibW = nullptr;
void** g_iatSlotDinput8LoadLibExA = nullptr;
void** g_iatSlotDinput8LoadLibExW = nullptr;
FnLoadLibraryA g_origDinput8LoadLibA = nullptr;
FnLoadLibraryW g_origDinput8LoadLibW = nullptr;
FnLoadLibraryExA g_origDinput8LoadLibExA = nullptr;
FnLoadLibraryExW g_origDinput8LoadLibExW = nullptr;
std::atomic<bool> g_earlyDinput8Waited{false};

// MinHook trampolines
FnCreateFileW g_origCreateFileW = nullptr;
FnCreateFileA g_origCreateFileA = nullptr;
FnGetFileAttributesW g_origGetFileAttributesW = nullptr;
FnGetFileAttributesA g_origGetFileAttributesA = nullptr;
FnGetFileAttributesExW g_origGetFileAttributesExW = nullptr;
FnGetFileAttributesExA g_origGetFileAttributesExA = nullptr;
FnAddFontResourceExW g_origAddFontResourceExW = nullptr;
FnAddFontResourceW g_origAddFontResourceW = nullptr;
FnAddFontResourceExA g_origAddFontResourceExA = nullptr;

bool EndsWithInsensitiveW(LPCWSTR s, LPCWSTR suffix) {
    if (!s || !suffix) return false;
    size_t slen = std::wcslen(s);
    size_t suflen = std::wcslen(suffix);
    if (slen < suflen) return false;
    const wchar_t* p = s + (slen - suflen);
    for (size_t i = 0; i < suflen; ++i) {
        wchar_t a = p[i];
        wchar_t b = suffix[i];
        if (a >= L'A' && a <= L'Z') a = static_cast<wchar_t>(a - L'A' + L'a');
        if (b >= L'A' && b <= L'Z') b = static_cast<wchar_t>(b - L'A' + L'a');
        if (a != b) return false;
    }
    return true;
}

bool EndsWithInsensitiveA(LPCSTR s, LPCSTR suffix) {
    if (!s || !suffix) return false;
    size_t slen = std::strlen(s);
    size_t suflen = std::strlen(suffix);
    if (slen < suflen) return false;
    const char* p = s + (slen - suflen);
    for (size_t i = 0; i < suflen; ++i) {
        char a = p[i];
        char b = suffix[i];
        if (a >= 'A' && a <= 'Z') a = static_cast<char>(a - 'A' + 'a');
        if (b >= 'A' && b <= 'Z') b = static_cast<char>(b - 'A' + 'a');
        if (a != b) return false;
    }
    return true;
}

bool HasRedirectableSuffixW(LPCWSTR s) {
    return EndsWithInsensitiveW(s, L".cat") ||
           EndsWithInsensitiveW(s, L".txt") ||
           EndsWithInsensitiveW(s, L".npc") ||
           EndsWithInsensitiveW(s, L".bin") ||
           EndsWithInsensitiveW(s, L".lds") ||
           EndsWithInsensitiveW(s, L".png") ||
           EndsWithInsensitiveW(s, L".ttf");
}

bool HasRedirectableSuffixA(LPCSTR s) {
    return EndsWithInsensitiveA(s, ".cat") ||
           EndsWithInsensitiveA(s, ".txt") ||
           EndsWithInsensitiveA(s, ".npc") ||
           EndsWithInsensitiveA(s, ".bin") ||
           EndsWithInsensitiveA(s, ".lds") ||
           EndsWithInsensitiveA(s, ".png") ||
           EndsWithInsensitiveA(s, ".ttf");
}

bool IsWriteOpen(DWORD desiredAccess, DWORD creationDisposition) {
    constexpr DWORD kWriteMask =
        GENERIC_WRITE | GENERIC_ALL |
        FILE_WRITE_DATA | FILE_APPEND_DATA | FILE_WRITE_ATTRIBUTES | DELETE;
    if (desiredAccess & kWriteMask) return true;
    if (creationDisposition == CREATE_NEW ||
        creationDisposition == CREATE_ALWAYS ||
        creationDisposition == TRUNCATE_EXISTING) {
        return true;
    }
    return false;
}

bool GetModuleImageRange(HMODULE hMod, uintptr_t& outStart, uintptr_t& outEnd) {
    if (!hMod) return false;
    auto base = reinterpret_cast<uintptr_t>(hMod);
    auto* dos = reinterpret_cast<const IMAGE_DOS_HEADER*>(base);
    if (dos->e_magic != IMAGE_DOS_SIGNATURE) return false;
    auto* nt = reinterpret_cast<const IMAGE_NT_HEADERS*>(base + dos->e_lfanew);
    if (nt->Signature != IMAGE_NT_SIGNATURE) return false;
    outStart = base;
    outEnd = base + nt->OptionalHeader.SizeOfImage;
    return true;
}

CallerKind ClassifyModuleBasename(const std::wstring& lowerName, bool& outIsSystem) {
    outIsSystem = false;
    if (lowerName == L"dinput8.dll") return CallerKind::Dinput8;
    if (lowerName == L"online.dll") return CallerKind::Online;
    if (lowerName == L"replay.dll" || lowerName == L"savestate.dll") {
        return CallerKind::FontRedirectAllowed;
    }
    if (lowerName == L"kernel32.dll" || lowerName == L"kernelbase.dll" ||
        lowerName == L"ntdll.dll" || lowerName == L"ucrtbase.dll" ||
        lowerName == L"msvcrt.dll" || lowerName == L"vcruntime140.dll" ||
        lowerName == L"vcruntime140_1.dll" || lowerName == L"msvcp140.dll" ||
        lowerName == L"gdi32.dll" || lowerName == L"gdi32full.dll" ||
        lowerName == L"win32u.dll" || lowerName == L"user32.dll" ||
        lowerName == L"windowscodecs.dll" || lowerName == L"ole32.dll" ||
        lowerName == L"combase.dll" || lowerName == L"shlwapi.dll" ||
        lowerName == L"shcore.dll" || lowerName == L"rpcrt4.dll" ||
        lowerName == L"shell32.dll" || lowerName == L"advapi32.dll" ||
        lowerName == L"sechost.dll" || lowerName == L"bcrypt.dll" ||
        lowerName == L"crypt32.dll" || lowerName == L"xinput9_1_0.dll" ||
        lowerName.rfind(L"api-ms-win-", 0) == 0 ||
        lowerName.rfind(L"ext-ms-win-", 0) == 0) {
        outIsSystem = true;
    }
    return CallerKind::Other;
}

void RegisterModuleRangeLocked(HMODULE hMod) {
    uintptr_t start = 0, end = 0;
    if (!GetModuleImageRange(hMod, start, end)) return;
    for (const auto& r : g_modRanges) {
        if (r.start == start) return;
    }
    wchar_t buf[MAX_PATH * 2];
    DWORD n = GetModuleFileNameW(hMod, buf, MAX_PATH * 2);
    if (n == 0 || n >= MAX_PATH * 2) return;
    std::wstring full(buf, n);
    size_t slash = full.find_last_of(L"\\/");
    std::wstring base = (slash == std::wstring::npos) ? full : full.substr(slash + 1);
    for (wchar_t& c : base) {
        if (c >= L'A' && c <= L'Z') c = static_cast<wchar_t>(c - L'A' + L'a');
    }
    bool isSys = false;
    CallerKind kind = ClassifyModuleBasename(base, isSys);
    g_modRanges.push_back(ModuleRange{start, end, kind, isSys});
}

CallerKind ClassifyCallerStack() {
    HookGuard guard;
    void* frames[24] = {};
    USHORT count = RtlCaptureStackBackTrace(1, 24, frames, nullptr);

    // CRITICAL PHASE 3 FIX:
    // Determine the IMMEDIATE non-system caller (skipping only OS/CRT/WIC/COM shims and our own DLL).
    // Previously, walking past dcbossrush.dll all the way up to dinput8.dll!BrosPluginInit / Present
    // returned CallerKind::Dinput8 and blocked VFS redirects for dcbossrush_adv_events.txt AND
    // dcbossrush_map\font\font_{00,02,04}.{txt,png}!
    // Stopping at the very first non-system module preserves 100% protection when dinput8.dll or
    // online.dll opens files directly, while allowing plugins invoked by dinput8.dll to redirect!
    for (USHORT i = 0; i < count; ++i) {
        auto addr = reinterpret_cast<uintptr_t>(frames[i]);
        if (addr == 0) continue;

        bool found = false;
        CallerKind k = CallerKind::Other;
        bool isSys = false;

        AcquireSRWLockShared(&g_modLock);
        for (const auto& r : g_modRanges) {
            if (addr >= r.start && addr < r.end) {
                found = true;
                k = r.kind;
                isSys = r.isIgnoredSystem;
                break;
            }
        }
        ReleaseSRWLockShared(&g_modLock);

        if (!found) {
            HMODULE hMod = nullptr;
            if (GetModuleHandleExW(
                    GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                    reinterpret_cast<LPCWSTR>(addr),
                    &hMod) && hMod) {
                AcquireSRWLockExclusive(&g_modLock);
                RegisterModuleRangeLocked(hMod);
                for (const auto& r : g_modRanges) {
                    if (addr >= r.start && addr < r.end) {
                        found = true;
                        k = r.kind;
                        isSys = r.isIgnoredSystem;
                        break;
                    }
                }
                ReleaseSRWLockExclusive(&g_modLock);
            }
        }

        if (!found || isSys) continue;
        return k;
    }
    return CallerKind::Other;
}

void ObserveGameFontLanguage(const std::wstring& relLower, CallerKind caller) {
    if (caller != CallerKind::Other) return;
    // Game engine opens "font\<lang>\binary_00.bin" (or binary_01..06.bin)
    if (relLower.rfind(L"font\\", 0) != 0) return;
    size_t secondSlash = relLower.find(L'\\', 5);
    if (secondSlash == std::wstring::npos) return;
    std::wstring lang = relLower.substr(5, secondSlash - 5);
    std::wstring file = relLower.substr(secondSlash + 1);
    if (file.rfind(L"binary_", 0) != 0) return;

    LangState st = (lang == L"ru_ru") ? LangState::Russian : LangState::NonRussian;
    int prev = g_detectedLang.exchange(static_cast<int>(st), std::memory_order_acq_rel);
    if (prev != static_cast<int>(st)) {
        LogInfo("VFS: Detected active game language folder: %s (ru=%d)",
                WideToUtf8(lang).c_str(), st == LangState::Russian ? 1 : 0);
        if (st == LangState::NonRussian && g_cfg.only_when_ru) {
            DllTextHooksRevertRamPatches();
        }
    }
}

void LogHighlightedRedirect(const std::wstring& rel, const std::wstring& outPath, CallerKind ck) {
    if (rel.find(L"dcbossrush_map\\font\\") != std::wstring::npos ||
        rel.find(L"dcbossrush_adv_events.txt") != std::wstring::npos ||
        rel.find(L"commontext.cat") != std::wstring::npos ||
        rel.find(L"dcbossrush_mission_tex.cat") != std::wstring::npos ||
        rel.find(L"ui_character_select_mdl.cat") != std::wstring::npos ||
        rel.find(L"ui_action_mdl.cat") != std::wstring::npos ||
        rel.find(L"ui_results_mdl.cat") != std::wstring::npos) {
        LogInfo("VFS: Redirected %s -> %s (caller=%d)",
                WideToUtf8(rel).c_str(), WideToUtf8(outPath).c_str(), static_cast<int>(ck));
    }
}

bool TryResolveRedirectW(
    LPCWSTR lpFileName,
    bool isWriteAccess,
    bool allowLazyMaterialize,
    std::wstring& outPath) {
    if (!lpFileName || !lpFileName[0]) return false;
    if (!g_initReady.load(std::memory_order_acquire)) return false;
    if (!g_cfg.enabled) return false;
    if (isWriteAccess) return false;
    if (!HasRedirectableSuffixW(lpFileName)) return false;

    std::wstring rel = ExtractRelativePath(lpFileName, g_gameDirNorm);
    if (rel.empty()) return false;

    // Passive language observation (only runs on font\*\binary_*.bin)
    if (rel.rfind(L"font\\", 0) == 0) {
        CallerKind ck = ClassifyCallerStack();
        ObserveGameFontLanguage(rel, ck);
        auto it = g_redirectMap.find(rel);
        if (it == g_redirectMap.end()) return false;
        if (!VfsIsRussianActive(g_cfg)) return false;
        if (!ShouldAllowVfsRedirect(rel, ck, isWriteAccess, it->second.isFontEnUs)) return false;
        outPath = it->second.targetAbsPath;
        return true;
    }

    auto it = g_redirectMap.find(rel);
    if (it != g_redirectMap.end()) {
        // For non-.cat files, respect only_when_ru if game language was positively detected as non-Russian
        if (!it->second.isCatFile && !VfsIsRussianActive(g_cfg)) {
            return false;
        }

        CallerKind ck = ClassifyCallerStack();
        if (!ShouldAllowVfsRedirect(rel, ck, isWriteAccess, it->second.isFontEnUs)) {
            if (ck == CallerKind::Online || ck == CallerKind::Dinput8) {
                LogInfo("VFS: Bypassed %s for caller=%d (online pool safe)",
                        WideToUtf8(rel).c_str(), static_cast<int>(ck));
            }
            return false;
        }

        outPath = it->second.targetAbsPath;
        LogHighlightedRedirect(rel, outPath, ck);
        return true;
    }

    // Check lazy texture .cat registry (only materialized on allowed Russian CreateFileW/A opens!)
    auto lit = g_lazyMap.find(rel);
    if (lit == g_lazyMap.end()) return false;

    if (!VfsIsRussianActive(g_cfg)) {
        return false;
    }

    CallerKind ck = ClassifyCallerStack();
    if (!ShouldAllowVfsRedirect(rel, ck, isWriteAccess, false)) {
        if (ck == CallerKind::Online || ck == CallerKind::Dinput8) {
            LogInfo("VFS: Bypassed %s for caller=%d (online pool safe)",
                    WideToUtf8(rel).c_str(), static_cast<int>(ck));
        }
        return false;
    }

    LazySlot* slot = lit->second.get();
    uint8_t st = slot->state.load(std::memory_order_acquire);
    if (st == 2) {
        return false;
    }
    if (st == 0) {
        if (!allowLazyMaterialize) {
            return false;
        }
        AcquireSRWLockExclusive(&g_lazyBuildLock);
        st = slot->state.load(std::memory_order_relaxed);
        if (st == 0) {
            std::wstring builtPath;
            TexPatchSummary lazySum{};
            std::string lazyErr;
            if (MaterializeLazyTextureTarget(slot->spec, builtPath, &lazySum, &lazyErr) &&
                !builtPath.empty()) {
                slot->resolvedCacheAbs = std::move(builtPath);
                slot->state.store(1, std::memory_order_release);
                st = 1;
                LogInfo("VFS: Lazy-materialized %s -> %s (textures=%u, meshes=%u)",
                        WideToUtf8(rel).c_str(), WideToUtf8(slot->resolvedCacheAbs).c_str(),
                        lazySum.texturesPatched, lazySum.meshesPatched);
            } else {
                slot->state.store(2, std::memory_order_release);
                st = 2;
                LogInfo("VFS: Lazy target %s skipped/failed (%s) - memoized negative",
                        WideToUtf8(rel).c_str(), lazyErr.empty() ? "0 matches" : lazyErr.c_str());
            }
        }
        ReleaseSRWLockExclusive(&g_lazyBuildLock);
        if (st != 1) {
            return false;
        }
    }

    outPath = slot->resolvedCacheAbs;
    LogHighlightedRedirect(rel, outPath, ck);
    return true;
}

std::wstring AnsiToWideRaw(LPCSTR s) {
    if (!s || !s[0]) return {};
    TextHookGuard guard;
    int n = MultiByteToWideChar(CP_ACP, 0, s, -1, nullptr, 0);
    if (n <= 1) return {};
    std::wstring ws(static_cast<size_t>(n - 1), L'\0');
    MultiByteToWideChar(CP_ACP, 0, s, -1, ws.data(), n - 1);
    return ws;
}

std::string WideToAnsiRaw(const std::wstring& ws) {
    if (ws.empty()) return {};
    TextHookGuard guard;
    int n = WideCharToMultiByte(CP_ACP, 0, ws.data(), static_cast<int>(ws.size()), nullptr, 0, nullptr, nullptr);
    if (n <= 0) return {};
    std::string s(static_cast<size_t>(n), '\0');
    WideCharToMultiByte(CP_ACP, 0, ws.data(), static_cast<int>(ws.size()), s.data(), n, nullptr, nullptr);
    return s;
}

// =========================================================================
// Stage 1 Early IAT Hook Detours (runs only until MinHook takes over)
// =========================================================================
HANDLE WINAPI EarlyIat_CreateFileW(
    LPCWSTR lpFileName, DWORD dwDesiredAccess, DWORD dwShareMode,
    LPSECURITY_ATTRIBUTES lpSec, DWORD dwCreationDisposition,
    DWORD dwFlagsAndAttributes, HANDLE hTemplateFile) {
    if (g_minhookActive.load(std::memory_order_acquire) ||
        t_vfsHookDepth > 0 ||
        GetCurrentThreadId() == g_initThreadId.load(std::memory_order_acquire)) {
        return g_origIatCreateFileW(
            lpFileName, dwDesiredAccess, dwShareMode, lpSec,
            dwCreationDisposition, dwFlagsAndAttributes, hTemplateFile);
    }

    if (!IsWriteOpen(dwDesiredAccess, dwCreationDisposition) && HasRedirectableSuffixW(lpFileName)) {
        if (!g_initReady.load(std::memory_order_acquire) && g_initDoneEvent) {
            WaitForSingleObject(g_initDoneEvent, 15000);
        }
        if (g_minhookActive.load(std::memory_order_acquire)) {
            return g_origIatCreateFileW(
                lpFileName, dwDesiredAccess, dwShareMode, lpSec,
                dwCreationDisposition, dwFlagsAndAttributes, hTemplateFile);
        }
        std::wstring redirected;
        if (TryResolveRedirectW(lpFileName, false, true, redirected)) {
            VfsHookGuard guard;
            return g_origIatCreateFileW(
                redirected.c_str(), dwDesiredAccess, dwShareMode, lpSec,
                dwCreationDisposition, dwFlagsAndAttributes, hTemplateFile);
        }
    }

    return g_origIatCreateFileW(
        lpFileName, dwDesiredAccess, dwShareMode, lpSec,
        dwCreationDisposition, dwFlagsAndAttributes, hTemplateFile);
}

HANDLE WINAPI EarlyIat_CreateFileA(
    LPCSTR lpFileName, DWORD dwDesiredAccess, DWORD dwShareMode,
    LPSECURITY_ATTRIBUTES lpSec, DWORD dwCreationDisposition,
    DWORD dwFlagsAndAttributes, HANDLE hTemplateFile) {
    if (g_minhookActive.load(std::memory_order_acquire) ||
        t_vfsHookDepth > 0 ||
        GetCurrentThreadId() == g_initThreadId.load(std::memory_order_acquire)) {
        return g_origIatCreateFileA(
            lpFileName, dwDesiredAccess, dwShareMode, lpSec,
            dwCreationDisposition, dwFlagsAndAttributes, hTemplateFile);
    }

    if (!IsWriteOpen(dwDesiredAccess, dwCreationDisposition) && HasRedirectableSuffixA(lpFileName)) {
        if (!g_initReady.load(std::memory_order_acquire) && g_initDoneEvent) {
            WaitForSingleObject(g_initDoneEvent, 15000);
        }
        if (g_minhookActive.load(std::memory_order_acquire)) {
            return g_origIatCreateFileA(
                lpFileName, dwDesiredAccess, dwShareMode, lpSec,
                dwCreationDisposition, dwFlagsAndAttributes, hTemplateFile);
        }
        std::wstring wide = AnsiToWideRaw(lpFileName);
        std::wstring redirected;
        if (TryResolveRedirectW(wide.c_str(), false, true, redirected)) {
            VfsHookGuard guard;
            // Use CreateFileW directly so Unicode paths never corrupt under non-UTF8 ACP!
            if (g_origIatCreateFileW) {
                return g_origIatCreateFileW(
                    redirected.c_str(), dwDesiredAccess, dwShareMode, lpSec,
                    dwCreationDisposition, dwFlagsAndAttributes, hTemplateFile);
            }
            std::string ansi = WideToAnsiRaw(redirected);
            return g_origIatCreateFileA(
                ansi.c_str(), dwDesiredAccess, dwShareMode, lpSec,
                dwCreationDisposition, dwFlagsAndAttributes, hTemplateFile);
        }
    }

    return g_origIatCreateFileA(
        lpFileName, dwDesiredAccess, dwShareMode, lpSec,
        dwCreationDisposition, dwFlagsAndAttributes, hTemplateFile);
}

// Skip holding system32\dinput8.dll forwarding so DirectInput8 initialization never waits unnecessarily.
bool IsSystemDinput8NameA(LPCSTR lpLibFileName) {
    if (!lpLibFileName || !lpLibFileName[0]) return false;
    return EndsWithInsensitiveA(lpLibFileName, "\\dinput8.dll") ||
           _stricmp(lpLibFileName, "dinput8.dll") == 0;
}

bool IsSystemDinput8NameW(LPCWSTR lpLibFileName) {
    if (!lpLibFileName || !lpLibFileName[0]) return false;
    return EndsWithInsensitiveW(lpLibFileName, L"\\dinput8.dll") ||
           _wcsicmp(lpLibFileName, L"dinput8.dll") == 0;
}

void WaitForBleachRuInitBeforePluginLoad() {
    if (g_initDoneEvent && GetCurrentThreadId() != g_initThreadId.load(std::memory_order_acquire)) {
        if (WaitForSingleObject(g_initDoneEvent, 0) != WAIT_OBJECT_0) {
            g_earlyDinput8Waited.store(true, std::memory_order_release);
            // Bounded 15s timeout: eliminates the 280 ms dinput8 vs xinput9_1_0 startup race
            // with ZERO risk of infinite hang or OS Loader-Lock deadlock.
            WaitForSingleObject(g_initDoneEvent, 15000);
        }
    }
}

HMODULE WINAPI EarlyIat_Dinput8LoadLibraryA(LPCSTR lpLibFileName) {
    if (t_vfsHookDepth == 0 && !IsSystemDinput8NameA(lpLibFileName)) {
        WaitForBleachRuInitBeforePluginLoad();
    }
    HMODULE h = g_origDinput8LoadLibA(lpLibFileName);
    if (h && t_vfsHookDepth == 0) {
        DllTextHooksNotifyModuleLoaded(h);
    }
    return h;
}

HMODULE WINAPI EarlyIat_Dinput8LoadLibraryW(LPCWSTR lpLibFileName) {
    if (t_vfsHookDepth == 0 && !IsSystemDinput8NameW(lpLibFileName)) {
        WaitForBleachRuInitBeforePluginLoad();
    }
    HMODULE h = g_origDinput8LoadLibW(lpLibFileName);
    if (h && t_vfsHookDepth == 0) {
        DllTextHooksNotifyModuleLoaded(h);
    }
    return h;
}

HMODULE WINAPI EarlyIat_Dinput8LoadLibraryExA(LPCSTR lpLibFileName, HANDLE hFile, DWORD dwFlags) {
    const bool isDataOnly = (dwFlags & (LOAD_LIBRARY_AS_DATAFILE | LOAD_LIBRARY_AS_IMAGE_RESOURCE)) != 0;
    if (t_vfsHookDepth == 0 && !isDataOnly && !IsSystemDinput8NameA(lpLibFileName)) {
        WaitForBleachRuInitBeforePluginLoad();
    }
    HMODULE h = g_origDinput8LoadLibExA(lpLibFileName, hFile, dwFlags);
    if (h && t_vfsHookDepth == 0 && !isDataOnly) {
        DllTextHooksNotifyModuleLoaded(h);
    }
    return h;
}

HMODULE WINAPI EarlyIat_Dinput8LoadLibraryExW(LPCWSTR lpLibFileName, HANDLE hFile, DWORD dwFlags) {
    const bool isDataOnly = (dwFlags & (LOAD_LIBRARY_AS_DATAFILE | LOAD_LIBRARY_AS_IMAGE_RESOURCE)) != 0;
    if (t_vfsHookDepth == 0 && !isDataOnly && !IsSystemDinput8NameW(lpLibFileName)) {
        WaitForBleachRuInitBeforePluginLoad();
    }
    HMODULE h = g_origDinput8LoadLibExW(lpLibFileName, hFile, dwFlags);
    if (h && t_vfsHookDepth == 0 && !isDataOnly) {
        DllTextHooksNotifyModuleLoaded(h);
    }
    return h;
}

// =========================================================================
// Stage 2 MinHook Detours (process-wide)
// =========================================================================
HANDLE WINAPI Hook_CreateFileW(
    LPCWSTR lpFileName, DWORD dwDesiredAccess, DWORD dwShareMode,
    LPSECURITY_ATTRIBUTES lpSec, DWORD dwCreationDisposition,
    DWORD dwFlagsAndAttributes, HANDLE hTemplateFile) {
    if (t_vfsHookDepth == 0 && GetCurrentThreadId() != g_initThreadId.load(std::memory_order_acquire)) {
        bool isWrite = IsWriteOpen(dwDesiredAccess, dwCreationDisposition);
        std::wstring redirected;
        if (TryResolveRedirectW(lpFileName, isWrite, true, redirected)) {
            VfsHookGuard guard;
            return g_origCreateFileW(
                redirected.c_str(), dwDesiredAccess, dwShareMode, lpSec,
                dwCreationDisposition, dwFlagsAndAttributes, hTemplateFile);
        }
    }
    return g_origCreateFileW(
        lpFileName, dwDesiredAccess, dwShareMode, lpSec,
        dwCreationDisposition, dwFlagsAndAttributes, hTemplateFile);
}

HANDLE WINAPI Hook_CreateFileA(
    LPCSTR lpFileName, DWORD dwDesiredAccess, DWORD dwShareMode,
    LPSECURITY_ATTRIBUTES lpSec, DWORD dwCreationDisposition,
    DWORD dwFlagsAndAttributes, HANDLE hTemplateFile) {
    if (t_vfsHookDepth == 0 && GetCurrentThreadId() != g_initThreadId.load(std::memory_order_acquire) &&
        HasRedirectableSuffixA(lpFileName)) {
        bool isWrite = IsWriteOpen(dwDesiredAccess, dwCreationDisposition);
        if (!isWrite) {
            std::wstring wide = AnsiToWideRaw(lpFileName);
            std::wstring redirected;
            if (TryResolveRedirectW(wide.c_str(), false, true, redirected)) {
                VfsHookGuard guard;
                if (g_origCreateFileW) {
                    return g_origCreateFileW(
                        redirected.c_str(), dwDesiredAccess, dwShareMode, lpSec,
                        dwCreationDisposition, dwFlagsAndAttributes, hTemplateFile);
                }
                std::string ansi = WideToAnsiRaw(redirected);
                return g_origCreateFileA(
                    ansi.c_str(), dwDesiredAccess, dwShareMode, lpSec,
                    dwCreationDisposition, dwFlagsAndAttributes, hTemplateFile);
            }
        }
    }
    return g_origCreateFileA(
        lpFileName, dwDesiredAccess, dwShareMode, lpSec,
        dwCreationDisposition, dwFlagsAndAttributes, hTemplateFile);
}

DWORD WINAPI Hook_GetFileAttributesW(LPCWSTR lpFileName) {
    if (t_vfsHookDepth == 0 && GetCurrentThreadId() != g_initThreadId.load(std::memory_order_acquire)) {
        std::wstring redirected;
        if (TryResolveRedirectW(lpFileName, false, false, redirected)) {
            VfsHookGuard guard;
            return g_origGetFileAttributesW(redirected.c_str());
        }
    }
    return g_origGetFileAttributesW(lpFileName);
}

DWORD WINAPI Hook_GetFileAttributesA(LPCSTR lpFileName) {
    if (t_vfsHookDepth == 0 && GetCurrentThreadId() != g_initThreadId.load(std::memory_order_acquire) &&
        HasRedirectableSuffixA(lpFileName)) {
        std::wstring wide = AnsiToWideRaw(lpFileName);
        std::wstring redirected;
        if (TryResolveRedirectW(wide.c_str(), false, false, redirected)) {
            VfsHookGuard guard;
            if (g_origGetFileAttributesW) return g_origGetFileAttributesW(redirected.c_str());
            std::string ansi = WideToAnsiRaw(redirected);
            return g_origGetFileAttributesA(ansi.c_str());
        }
    }
    return g_origGetFileAttributesA(lpFileName);
}

BOOL WINAPI Hook_GetFileAttributesExW(
    LPCWSTR lpFileName, GET_FILEEX_INFO_LEVELS fInfoLevelId, LPVOID lpFileInformation) {
    if (t_vfsHookDepth == 0 && GetCurrentThreadId() != g_initThreadId.load(std::memory_order_acquire)) {
        std::wstring redirected;
        if (TryResolveRedirectW(lpFileName, false, false, redirected)) {
            VfsHookGuard guard;
            return g_origGetFileAttributesExW(redirected.c_str(), fInfoLevelId, lpFileInformation);
        }
    }
    return g_origGetFileAttributesExW(lpFileName, fInfoLevelId, lpFileInformation);
}

BOOL WINAPI Hook_GetFileAttributesExA(
    LPCSTR lpFileName, GET_FILEEX_INFO_LEVELS fInfoLevelId, LPVOID lpFileInformation) {
    if (t_vfsHookDepth == 0 && GetCurrentThreadId() != g_initThreadId.load(std::memory_order_acquire) &&
        HasRedirectableSuffixA(lpFileName)) {
        std::wstring wide = AnsiToWideRaw(lpFileName);
        std::wstring redirected;
        if (TryResolveRedirectW(wide.c_str(), false, false, redirected)) {
            VfsHookGuard guard;
            if (g_origGetFileAttributesExW) {
                return g_origGetFileAttributesExW(redirected.c_str(), fInfoLevelId, lpFileInformation);
            }
            std::string ansi = WideToAnsiRaw(redirected);
            return g_origGetFileAttributesExA(ansi.c_str(), fInfoLevelId, lpFileInformation);
        }
    }
    return g_origGetFileAttributesExA(lpFileName, fInfoLevelId, lpFileInformation);
}

int WINAPI Hook_AddFontResourceExW(LPCWSTR name, DWORD fl, PVOID res) {
    if (t_vfsHookDepth == 0 && name && EndsWithInsensitiveW(name, L".ttf")) {
        std::wstring redirected;
        if (TryResolveRedirectW(name, false, false, redirected)) {
            VfsHookGuard guard;
            LogInfo("VFS: Redirected AddFontResourceExW -> %s", WideToUtf8(redirected).c_str());
            return g_origAddFontResourceExW(redirected.c_str(), fl, res);
        }
    }
    return g_origAddFontResourceExW(name, fl, res);
}

int WINAPI Hook_AddFontResourceW(LPCWSTR name) {
    if (t_vfsHookDepth == 0 && name && EndsWithInsensitiveW(name, L".ttf")) {
        std::wstring redirected;
        if (TryResolveRedirectW(name, false, false, redirected)) {
            VfsHookGuard guard;
            LogInfo("VFS: Redirected AddFontResourceW -> %s", WideToUtf8(redirected).c_str());
            return g_origAddFontResourceW(redirected.c_str());
        }
    }
    return g_origAddFontResourceW(name);
}

int WINAPI Hook_AddFontResourceExA(LPCSTR name, DWORD fl, PVOID res) {
    if (t_vfsHookDepth == 0 && name && EndsWithInsensitiveA(name, ".ttf")) {
        std::wstring wide = AnsiToWideRaw(name);
        std::wstring redirected;
        if (TryResolveRedirectW(wide.c_str(), false, false, redirected)) {
            VfsHookGuard guard;
            if (g_origAddFontResourceExW) {
                return g_origAddFontResourceExW(redirected.c_str(), fl, res);
            }
            std::string ansi = WideToAnsiRaw(redirected);
            return g_origAddFontResourceExA(ansi.c_str(), fl, res);
        }
    }
    return g_origAddFontResourceExA(name, fl, res);
}

void RegisterCacheEntry(
    const std::wstring& relPath,
    const std::wstring& absTarget,
    bool isFontEnUs = false,
    bool isCatFile = false) {
    g_redirectMap[NormalizePathLower(relPath)] = RedirectEntry{absTarget, isFontEnUs, isCatFile};
}

void RegisterLazyCacheEntry(LazyTexTarget&& spec) {
    std::wstring key = NormalizePathLower(spec.targetRel);
    if (key.empty()) return;
    auto slot = std::make_unique<LazySlot>();
    slot->spec = std::move(spec);
    g_lazyMap[std::move(key)] = std::move(slot);
}

bool LoadJsonFile(const std::wstring& path, nlohmann::json& outJson, uint64_t& outHash) {
    std::string raw;
    if (!ReadFileText(path, raw)) return false;
    outHash = Fnv1a64(raw.data(), raw.size());
    try {
        outJson = nlohmann::json::parse(raw);
        return true;
    } catch (const std::exception& e) {
        LogInfo("VFS: JSON parse error in %s: %s", WideToUtf8(path).c_str(), e.what());
        return false;
    }
}

void ProcessSingleTxtTarget(
    const std::wstring& relTarget,
    const std::string& mode,
    const nlohmann::json& dictObj,
    uint64_t dictHash,
    const std::wstring& cacheRoot) {
    std::wstring srcAbs = g_gameDir + L"\\" + relTarget;
    FileSig srcSig = GetFileSig(srcAbs);
    if (!srcSig.exists) {
        LogInfo("VFS: Source missing (skipped): %s", WideToUtf8(relTarget).c_str());
        return;
    }

    std::wstring dstAbs = cacheRoot + L"\\" + relTarget;
    if (IsCacheFresh(dstAbs, srcSig, dictHash, kMergerVersion)) {
        RegisterCacheEntry(relTarget, dstAbs, false, false);
        return;
    }

    TxtMergeStats st{};
    std::string err;
    if (MergeTxtFile(srcAbs, dstAbs, mode, dictObj, &st, &err)) {
        WriteCacheMeta(dstAbs, srcSig, dictHash, kMergerVersion);
        RegisterCacheEntry(relTarget, dstAbs, false, false);
        LogInfo("VFS: Merged %s (%u/%u lines translated)",
                WideToUtf8(relTarget).c_str(), st.translatedLines, st.totalLines);
    } else {
        LogInfo("VFS: Failed merging %s: %s", WideToUtf8(relTarget).c_str(), err.c_str());
    }
}

} // namespace

bool ShouldAllowVfsRedirect(
    const std::wstring& relPathLower,
    CallerKind caller,
    bool isWriteAccess,
    bool isFontEnUsRedirect) {
    if (isWriteAccess) return false;
    if (caller == CallerKind::Dinput8) return false;

    // CRITICAL ONLINE POOL GUARD:
    // online.dll may ONLY receive Font\en_US -> Font\ru_RU font redirects!
    // NEVER redirect .txt, .npc, .cat, .dll, or any hashed file for online.dll!
    if (caller == CallerKind::Online) {
        return isFontEnUsRedirect;
    }

    // Font\en_US -> Font\ru_RU is ONLY for replay.dll, savestate.dll, and online.dll
    if (isFontEnUsRedirect) {
        return (caller == CallerKind::FontRedirectAllowed);
    }

    // Never redirect .dll or .exe or launcher JSONs under any circumstance
    if (EndsWithInsensitiveW(relPathLower.c_str(), L".dll") ||
        EndsWithInsensitiveW(relPathLower.c_str(), L".exe") ||
        EndsWithInsensitiveW(relPathLower.c_str(), L".json")) {
        return false;
    }
    return true;
}

void VfsSetInitThreadId(DWORD tid) {
    g_initThreadId.store(tid, std::memory_order_release);
}

void PatchModuleIatSlot(
    HMODULE hMod,
    const char* importDllPrefix,
    const char* fnNameTarget,
    void* detour,
    void*** outSlot,
    void** outOrig) {
    if (!hMod || !fnNameTarget || !detour || !outSlot || !outOrig) return;
    auto base = reinterpret_cast<uintptr_t>(hMod);
    auto* dos = reinterpret_cast<const IMAGE_DOS_HEADER*>(base);
    if (dos->e_magic != IMAGE_DOS_SIGNATURE) return;
    auto* nt = reinterpret_cast<const IMAGE_NT_HEADERS*>(base + dos->e_lfanew);
    if (nt->Signature != IMAGE_NT_SIGNATURE) return;

    const auto& impDir = nt->OptionalHeader.DataDirectory[IMAGE_DIRECTORY_ENTRY_IMPORT];
    if (!impDir.VirtualAddress || !impDir.Size) return;

    const size_t prefixLen = importDllPrefix ? std::strlen(importDllPrefix) : 0;
    auto* desc = reinterpret_cast<const IMAGE_IMPORT_DESCRIPTOR*>(base + impDir.VirtualAddress);
    for (; desc->Name != 0; ++desc) {
        const char* dllName = reinterpret_cast<const char*>(base + desc->Name);
        if (prefixLen > 0 && _strnicmp(dllName, importDllPrefix, prefixLen) != 0) continue;

        auto* origThunk = reinterpret_cast<const IMAGE_THUNK_DATA*>(
            base + (desc->OriginalFirstThunk ? desc->OriginalFirstThunk : desc->FirstThunk));
        auto* iatThunk = reinterpret_cast<IMAGE_THUNK_DATA*>(base + desc->FirstThunk);

        for (; origThunk->u1.AddressOfData != 0; ++origThunk, ++iatThunk) {
            if (IMAGE_SNAP_BY_ORDINAL(origThunk->u1.Ordinal)) continue;
            auto* byName = reinterpret_cast<const IMAGE_IMPORT_BY_NAME*>(base + origThunk->u1.AddressOfData);
            if (std::strcmp(reinterpret_cast<const char*>(byName->Name), fnNameTarget) != 0) continue;

            void** slot = reinterpret_cast<void**>(&iatThunk->u1.Function);
            DWORD oldProt = 0;
            if (VirtualProtect(slot, sizeof(void*), PAGE_READWRITE, &oldProt)) {
                *outSlot = slot;
                *outOrig = InterlockedExchangePointer(slot, detour);
                VirtualProtect(slot, sizeof(void*), oldProt, &oldProt);
            }
            return;
        }
    }
}

void RestoreModuleIatSlot(void*** slotPtr, void* origFn) {
    if (!slotPtr || !*slotPtr || !origFn) return;
    void** slot = *slotPtr;
    *slotPtr = nullptr;
    DWORD oldProt = 0;
    if (VirtualProtect(slot, sizeof(void*), PAGE_READWRITE, &oldProt)) {
        InterlockedExchangePointer(slot, origFn);
        VirtualProtect(slot, sizeof(void*), oldProt, &oldProt);
    }
}

void VfsInstallEarlyIatHooks(HANDLE initDoneEvent) {
    g_initDoneEvent = initDoneEvent;

    // 1. Patch EXE's CreateFileW / CreateFileA IAT slots so early EXE reads wait for cache init
    HMODULE exeMod = GetModuleHandleW(nullptr);
    if (exeMod) {
        PatchModuleIatSlot(exeMod, "KERNEL32.dll", "CreateFileW",
                           reinterpret_cast<void*>(&EarlyIat_CreateFileW),
                           &g_iatSlotCreateFileW, reinterpret_cast<void**>(&g_origIatCreateFileW));
        PatchModuleIatSlot(exeMod, "KERNEL32.dll", "CreateFileA",
                           reinterpret_cast<void*>(&EarlyIat_CreateFileA),
                           &g_iatSlotCreateFileA, reinterpret_cast<void**>(&g_origIatCreateFileA));
    }

    // 2. Patch dinput8.dll's LoadLibrary* IAT slots (Loader-Lock-safe: GetModuleHandleW only looks up
    // already-mapped modules; BLEACH_Rebirth_of_Souls.exe statically imports DINPUT8.dll before XINPUT9_1_0.dll,
    // so dinput8.dll is already mapped and its worker thread cannot run until our DllMain returns!).
    // This eliminates the 280 ms race where dinput8.dll loaded all 60+ plugins and read .txt/.npc files
    // before BleachRO_RU cache & KERNELBASE VFS/text hooks finished arming!
    HMODULE dinputMod = GetModuleHandleW(L"dinput8.dll");
    if (dinputMod) {
        PatchModuleIatSlot(dinputMod, "KERNEL32.dll", "LoadLibraryA",
                           reinterpret_cast<void*>(&EarlyIat_Dinput8LoadLibraryA),
                           &g_iatSlotDinput8LoadLibA, reinterpret_cast<void**>(&g_origDinput8LoadLibA));
        PatchModuleIatSlot(dinputMod, "KERNEL32.dll", "LoadLibraryW",
                           reinterpret_cast<void*>(&EarlyIat_Dinput8LoadLibraryW),
                           &g_iatSlotDinput8LoadLibW, reinterpret_cast<void**>(&g_origDinput8LoadLibW));
        PatchModuleIatSlot(dinputMod, "KERNEL32.dll", "LoadLibraryExA",
                           reinterpret_cast<void*>(&EarlyIat_Dinput8LoadLibraryExA),
                           &g_iatSlotDinput8LoadLibExA, reinterpret_cast<void**>(&g_origDinput8LoadLibExA));
        PatchModuleIatSlot(dinputMod, "KERNEL32.dll", "LoadLibraryExW",
                           reinterpret_cast<void*>(&EarlyIat_Dinput8LoadLibraryExW),
                           &g_iatSlotDinput8LoadLibExW, reinterpret_cast<void**>(&g_origDinput8LoadLibExW));
    }
}

void VfsRestoreEarlyIatHooks() {
    RestoreModuleIatSlot(&g_iatSlotCreateFileW, reinterpret_cast<void*>(g_origIatCreateFileW));
    RestoreModuleIatSlot(&g_iatSlotCreateFileA, reinterpret_cast<void*>(g_origIatCreateFileA));
    RestoreModuleIatSlot(&g_iatSlotDinput8LoadLibA, reinterpret_cast<void*>(g_origDinput8LoadLibA));
    RestoreModuleIatSlot(&g_iatSlotDinput8LoadLibW, reinterpret_cast<void*>(g_origDinput8LoadLibW));
    RestoreModuleIatSlot(&g_iatSlotDinput8LoadLibExA, reinterpret_cast<void*>(g_origDinput8LoadLibExA));
    RestoreModuleIatSlot(&g_iatSlotDinput8LoadLibExW, reinterpret_cast<void*>(g_origDinput8LoadLibExW));
    if (g_earlyDinput8Waited.exchange(false, std::memory_order_acq_rel)) {
        LogInfo("VFS: Synchronized dinput8.dll plugin loader until cache & hooks were ready (zero startup race)");
    }
}

void VfsNotifyModuleLoaded(HMODULE hMod) {
    if (!hMod) return;
    HookGuard guard;
    AcquireSRWLockExclusive(&g_modLock);
    RegisterModuleRangeLocked(hMod);
    ReleaseSRWLockExclusive(&g_modLock);
}

bool VfsInitializeAndBuildCache(
    const std::wstring& gameDir,
    const Config& cfg,
    std::unordered_map<std::string, std::string>& outEventNameRu,
    std::unordered_map<std::string, std::string>& outSaCourseRu) {
    HookGuard guard;
    g_gameDir = gameDir;
    g_gameDirNorm = NormalizePathLower(gameDir);
    g_cfg = cfg;
    g_redirectMap.clear();
    g_lazyMap.clear();
    outEventNameRu.clear();
    outSaCourseRu.clear();

    // Seed ALL currently loaded modules (EXE, dinput8, kernel32, ucrtbase, WIC, COM, etc.)
    // so ClassifyCallerStack() resolves callers from cache with minimal GetModuleHandleExW calls.
    {
        HMODULE hK32 = GetModuleHandleW(L"kernel32.dll");
        using FnK32EnumProcessModules = BOOL(WINAPI*)(HANDLE, HMODULE*, DWORD, LPDWORD);
        auto fnEnumMods = hK32 ? reinterpret_cast<FnK32EnumProcessModules>(
                                     reinterpret_cast<void*>(GetProcAddress(hK32, "K32EnumProcessModules")))
                               : nullptr;
        AcquireSRWLockExclusive(&g_modLock);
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
                    if (mods[i]) RegisterModuleRangeLocked(mods[i]);
                }
            }
        }
        const wchar_t* seedMods[] = {
            nullptr, L"dinput8.dll", L"online.dll", L"replay.dll", L"savestate.dll",
            L"kernel32.dll", L"kernelbase.dll", L"ntdll.dll", L"ucrtbase.dll",
            L"gdi32.dll", L"user32.dll", L"windowscodecs.dll", L"ole32.dll", L"combase.dll"
        };
        for (const wchar_t* m : seedMods) {
            HMODULE hm = GetModuleHandleW(m);
            if (hm) RegisterModuleRangeLocked(hm);
        }
        ReleaseSRWLockExclusive(&g_modLock);
    }

    if (!cfg.enabled) {
        LogInfo("VFS: Disabled via config.ini");
        g_initReady.store(true, std::memory_order_release);
        return true;
    }

    std::wstring modRoot = g_gameDir + L"\\BleachRO_RU";
    std::wstring dictRoot = modRoot + L"\\dict";
    std::wstring txtDictRoot = dictRoot + L"\\rebalance_txt";
    std::wstring cacheRoot = modRoot + L"\\cache";
    std::wstring fontRoot = modRoot + L"\\fonts";
    EnsureDirectoryTree(cacheRoot);

    // 1. Merge Text\*.cat files from cat_overrides.json
    {
        nlohmann::json catJson;
        uint64_t catDictHash = 0;
        if (LoadJsonFile(dictRoot + L"\\cat_overrides.json", catJson, catDictHash) && catJson.is_object()) {
            const nlohmann::json* filesObj = &catJson;
            if (catJson.contains("files") && catJson["files"].is_object()) {
                filesObj = &catJson["files"];
            }
            for (auto it = filesObj->begin(); it != filesObj->end(); ++it) {
                if (!it.value().is_object()) continue;
                std::string relUtf8 = it.key();
                std::wstring relW = Utf8ToWide(relUtf8);
                for (wchar_t& c : relW) if (c == L'/') c = L'\\';
                if (relW.empty() || !EndsWithInsensitiveW(relW.c_str(), L".cat")) continue;

                std::wstring srcAbs = g_gameDir + L"\\" + relW;
                FileSig srcSig = GetFileSig(srcAbs);
                if (!srcSig.exists) continue;

                std::wstring dstAbs = cacheRoot + L"\\" + relW;
                if (IsCacheFresh(dstAbs, srcSig, catDictHash, kMergerVersion)) {
                    RegisterCacheEntry(relW, dstAbs, false, true);
                    continue;
                }

                std::unordered_map<std::string, std::string> overrides;
                overrides.reserve(it.value().size());
                for (auto kv = it.value().begin(); kv != it.value().end(); ++kv) {
                    if (kv.value().is_string()) {
                        overrides.emplace(kv.key(), kv.value().get<std::string>());
                    }
                }
                if (overrides.empty()) continue;

                CatMergeStats st{};
                std::string err;
                if (MergePzzeCatFile(srcAbs, dstAbs, overrides, &st, &err)) {
                    WriteCacheMeta(dstAbs, srcSig, catDictHash, kMergerVersion);
                    RegisterCacheEntry(relW, dstAbs, false, true);
                    LogInfo("VFS: Merged %s (%u replaced, %u added ru_RU slots, %u -> %u bytes)",
                            relUtf8.c_str(), st.replacedSlots, st.addedRuSlots,
                            st.uncompressedSize, st.compressedSize);
                } else {
                    LogInfo("VFS: Failed merging %s: %s", relUtf8.c_str(), err.c_str());
                }
            }
        } else {
            LogInfo("VFS: cat_overrides.json not found or invalid");
        }
    }

    // 2. Merge single-target ReBalanceOfSouls\*.txt dictionaries
    struct SingleTxtSpec {
        const wchar_t* dictFile;
        const wchar_t* relTarget;
        const char* mode;
    };
    const SingleTxtSpec kSingleSpecs[] = {
        {L"balance_changes.json",        L"ReBalanceOfSouls\\balance_changes.txt",        "line_exact"},
        {L"gamemodes.json",              L"ReBalanceOfSouls\\gamemodes.txt",              "kv_exact"},
        {L"gamemodes_rules.json",        L"ReBalanceOfSouls\\gamemodes_rules.txt",        "line_exact"},
        {L"model_gallery.json",          L"ReBalanceOfSouls\\model_gallery.txt",          "model_gallery"},
        {L"dcbossrush_encounters.json",  L"ReBalanceOfSouls\\dcbossrush_encounters.txt",  "adventure_script"},
        {L"dcbossrush_spots.json",       L"ReBalanceOfSouls\\dcbossrush_spots.txt",       "adventure_spots"},
        {L"dcbossrush_npc.json",         L"ReBalanceOfSouls\\dcbossrush_npc.txt",         "adventure_npc"},
        {L"dcreborn_subtitles.json",     L"ReBalanceOfSouls\\dcreborn.txt",               "dcreborn_subtitles"},
    };
    for (const auto& sp : kSingleSpecs) {
        nlohmann::json j;
        uint64_t h = 0;
        if (LoadJsonFile(txtDictRoot + L"\\" + sp.dictFile, j, h)) {
            ProcessSingleTxtTarget(sp.relTarget, sp.mode, j, h, cacheRoot);
        }
    }

    // 3. Merge multi-file dcbossrush_core.json (dcbossrush.txt + dcbossrush_adv_events.txt)
    {
        nlohmann::json coreJson;
        uint64_t h = 0;
        if (LoadJsonFile(txtDictRoot + L"\\dcbossrush_core.json", coreJson, h) &&
            coreJson.contains("files") && coreJson["files"].is_object()) {
            const auto& files = coreJson["files"];
            for (auto it = files.begin(); it != files.end(); ++it) {
                if (!it.value().is_object()) continue;
                std::wstring relW = Utf8ToWide(it.key());
                for (wchar_t& c : relW) if (c == L'/') c = L'\\';
                std::wstring low = NormalizePathLower(relW);
                if (EndsWithInsensitiveW(low.c_str(), L"dcbossrush.txt")) {
                    ProcessSingleTxtTarget(relW, "dcbossrush_txt", it.value(), h, cacheRoot);
                    ExtractStringMap(it.value(), "sa_course", outSaCourseRu);
                } else if (EndsWithInsensitiveW(low.c_str(), L"dcbossrush_adv_events.txt")) {
                    ProcessSingleTxtTarget(relW, "dcbossrush_adv_events", it.value(), h, cacheRoot);
                    ExtractStringMap(it.value(), "event", outEventNameRu);
                }
            }
        }
    }

    // 4. Merge multi-file dcbossrush_routes.json (dcbossrush_routes\*.npc & *.txt)
    {
        nlohmann::json routesJson;
        uint64_t h = 0;
        if (LoadJsonFile(txtDictRoot + L"\\dcbossrush_routes.json", routesJson, h) &&
            routesJson.contains("files") && routesJson["files"].is_object()) {
            const auto& files = routesJson["files"];
            for (auto it = files.begin(); it != files.end(); ++it) {
                if (!it.value().is_object()) continue;
                std::wstring relW = Utf8ToWide(it.key());
                for (wchar_t& c : relW) if (c == L'/') c = L'\\';
                std::string mode = EndsWithInsensitiveW(relW.c_str(), L".npc") ? "route_npc" : "route_txt";
                ProcessSingleTxtTarget(relW, mode, it.value(), h, cacheRoot);
            }
        }
    }

    // 5. Register Adventure Cyrillic font redirects (BleachRO_RU\fonts\*)
    const wchar_t* kAdvFontNames[] = {
        L"font_00.txt", L"font_00.png",
        L"font_02.txt", L"font_02.png",
        L"font_03.txt", L"font_03.png",
        L"font_04.txt", L"font_04.png",
    };
    for (const wchar_t* fn : kAdvFontNames) {
        std::wstring dst = fontRoot + L"\\" + fn;
        if (GetFileSig(dst).exists) {
            RegisterCacheEntry(std::wstring(L"ReBalanceOfSouls\\dcbossrush_map\\font\\") + fn, dst, false, false);
        }
    }
    {
        std::wstring dstAnton = fontRoot + L"\\Anton-Regular.ttf";
        if (GetFileSig(dstAnton).exists) {
            RegisterCacheEntry(L"ReBalanceOfSouls\\dcbossrush_map\\Anton-Regular.ttf", dstAnton, false, false);
        }
    }

    // 6. Register Font\en_US -> Font\ru_RU redirects (ONLY for replay.dll, savestate.dll, online.dll!)
    for (int i = 0; i <= 6; ++i) {
        wchar_t binRel[64], binDst[64], ldsRel[64], ldsDst[64];
        std::swprintf(binRel, 64, L"Font\\en_US\\binary_%02d.bin", i);
        std::swprintf(binDst, 64, L"Font\\ru_RU\\binary_%02d.bin", i);
        std::swprintf(ldsRel, 64, L"Font\\en_US\\fontImage_%02d.lds", i);
        std::swprintf(ldsDst, 64, L"Font\\ru_RU\\fontImage_%02d.lds", i);

        std::wstring absBin = g_gameDir + L"\\" + binDst;
        std::wstring absLds = g_gameDir + L"\\" + ldsDst;
        if (GetFileSig(absBin).exists) RegisterCacheEntry(binRel, absBin, true, false);
        if (GetFileSig(absLds).exists) RegisterCacheEntry(ldsRel, absLds, true, false);
    }

    // 7. Patch UI texture .cat archives via BleachRO_RU\textures\manifest.json (zero-touch cache!)
    // Registered with isFontEnUs=false (so ShouldAllowVfsRedirect ALWAYS bypasses online.dll & dinput8.dll)
    // and isCatFile=false (so Russian bitmap/mesh textures respect only_when_ru when game language is non-RU).
    {
        std::wstring texDir = modRoot + L"\\textures";
        if (GetFileSig(texDir + L"\\manifest.json").exists) {
            std::vector<std::pair<std::wstring, std::wstring>> texRedirects;
            std::vector<LazyTexTarget> lazyTargets;
            TexPatchSummary texSum{};
            std::string texErr;
            if (ProcessTextureCatManifest(
                    g_gameDir, texDir, cacheRoot, kMergerVersion,
                    texRedirects, &texSum, &texErr, &lazyTargets, false)) {
                for (const auto& kv : texRedirects) {
                    RegisterCacheEntry(kv.first, kv.second, false, false);
                }
                for (auto& lt : lazyTargets) {
                    RegisterLazyCacheEntry(std::move(lt));
                }
                LogInfo("VFS: Texture CAT patcher registered %u redirects, %u lazy "
                        "(warm=%u, cold=%u, textures=%u, meshes=%u, skipped=%u)",
                        texSum.redirectsRegistered, texSum.lazyRegistered,
                        texSum.warmCacheHits, texSum.coldBuilds,
                        texSum.texturesPatched, texSum.meshesPatched,
                        texSum.skippedMissingOrMismatch);
            } else {
                LogInfo("VFS: Texture CAT patcher error: %s", texErr.c_str());
            }
        }
    }

    LogInfo("VFS: Registered %zu redirect entries (%zu lazy)", g_redirectMap.size(), g_lazyMap.size());
    g_initReady.store(true, std::memory_order_release);
    return true;
}

bool VfsInstallMinHooks() {
    HookGuard guard;
    // Prefer kernelbase.dll directly! On Windows 10/11, ucrtbase.dll (fopen/_wfopen) imports
    // CreateFileW/GetFileAttributesExW via api-ms-win-core-* -> kernelbase.dll, bypassing kernel32.dll thunks.
    HMODULE hKb = GetModuleHandleW(L"kernelbase.dll");
    HMODULE hK32 = GetModuleHandleW(L"kernel32.dll");
    HMODULE hGdiFull = GetModuleHandleW(L"gdi32full.dll");
    HMODULE hGdi = GetModuleHandleW(L"gdi32.dll");
    if (!hKb && !hK32) return false;

    auto hookApiFallback = [](HMODULE primary, HMODULE fallback, const char* name, void* detour, void** orig) {
        FARPROC fn = primary ? GetProcAddress(primary, name) : nullptr;
        if (!fn && fallback) fn = GetProcAddress(fallback, name);
        if (!fn) return;
        MH_STATUS st = MH_CreateHook(reinterpret_cast<void*>(fn), detour, orig);
        if (st == MH_OK) {
            MH_EnableHook(reinterpret_cast<void*>(fn));
        } else {
            LogInfo("VFS: MH_CreateHook failed for %s (st=%d)", name, static_cast<int>(st));
        }
    };

    hookApiFallback(hKb, hK32, "CreateFileW", reinterpret_cast<void*>(&Hook_CreateFileW), reinterpret_cast<void**>(&g_origCreateFileW));
    hookApiFallback(hKb, hK32, "CreateFileA", reinterpret_cast<void*>(&Hook_CreateFileA), reinterpret_cast<void**>(&g_origCreateFileA));
    hookApiFallback(hKb, hK32, "GetFileAttributesW", reinterpret_cast<void*>(&Hook_GetFileAttributesW), reinterpret_cast<void**>(&g_origGetFileAttributesW));
    hookApiFallback(hKb, hK32, "GetFileAttributesA", reinterpret_cast<void*>(&Hook_GetFileAttributesA), reinterpret_cast<void**>(&g_origGetFileAttributesA));
    hookApiFallback(hKb, hK32, "GetFileAttributesExW", reinterpret_cast<void*>(&Hook_GetFileAttributesExW), reinterpret_cast<void**>(&g_origGetFileAttributesExW));
    hookApiFallback(hKb, hK32, "GetFileAttributesExA", reinterpret_cast<void*>(&Hook_GetFileAttributesExA), reinterpret_cast<void**>(&g_origGetFileAttributesExA));

    if (hGdiFull || hGdi) {
        hookApiFallback(hGdiFull, hGdi, "AddFontResourceExW", reinterpret_cast<void*>(&Hook_AddFontResourceExW), reinterpret_cast<void**>(&g_origAddFontResourceExW));
        hookApiFallback(hGdiFull, hGdi, "AddFontResourceW", reinterpret_cast<void*>(&Hook_AddFontResourceW), reinterpret_cast<void**>(&g_origAddFontResourceW));
        hookApiFallback(hGdiFull, hGdi, "AddFontResourceExA", reinterpret_cast<void*>(&Hook_AddFontResourceExA), reinterpret_cast<void**>(&g_origAddFontResourceExA));
    }

    g_minhookActive.store(true, std::memory_order_release);
    LogInfo("VFS: MinHook hooks active (target=%s)", hKb ? "kernelbase.dll" : "kernel32.dll");
    return true;
}

void VfsShutdown() {
    g_initReady.store(false, std::memory_order_release);
    VfsRestoreEarlyIatHooks();
}

LangState VfsGetDetectedLanguage() {
    return static_cast<LangState>(g_detectedLang.load(std::memory_order_acquire));
}

bool VfsIsRussianActive(const Config& cfg) {
    if (!cfg.enabled) return false;
    if (!cfg.only_when_ru) return true;
    LangState st = VfsGetDetectedLanguage();
    // Active when Russian or before the game's first Font\<lang>\ load; disabled if positively non-Russian
    return st != LangState::NonRussian;
}

} // namespace bleach_ru
