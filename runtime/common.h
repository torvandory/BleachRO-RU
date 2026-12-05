#pragma once

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

#include <cstdint>
#include <string>
#include <string_view>
#include <vector>

namespace bleach_ru {

struct Config {
    bool enabled = true;
    bool only_when_ru = true;
    bool debug_log = false;
};

struct FileSig {
    uint64_t size = 0;
    uint64_t mtime = 0;
    bool exists = false;
};

// Independent re-entrancy guards on the current thread:
// - t_vfsHookDepth  guards VFS file/font hooks (CreateFile*, GetFileAttributes*, AddFontResource*)
// - t_textHookDepth guards UI text translation hooks (EXE, Win32 GDI/UTF-8, dcbossrush draw hooks)
// Keeping them separate ensures translated draw hooks (e.g. dcbossrush DrawMain) NEVER suppress
// VFS redirects when a plugin lazily opens font_*.txt / font_*.png during a draw call!
extern thread_local int t_vfsHookDepth;
extern thread_local int t_textHookDepth;

struct VfsHookGuard {
    VfsHookGuard() { ++t_vfsHookDepth; }
    ~VfsHookGuard() { --t_vfsHookDepth; }
    VfsHookGuard(const VfsHookGuard&) = delete;
    VfsHookGuard& operator=(const VfsHookGuard&) = delete;
};

struct TextHookGuard {
    TextHookGuard() { ++t_textHookDepth; }
    ~TextHookGuard() { --t_textHookDepth; }
    TextHookGuard(const TextHookGuard&) = delete;
    TextHookGuard& operator=(const TextHookGuard&) = delete;
};

// Dual guard for internal loader/maintenance helpers (logging, cache I/O, module attachment)
struct HookGuard {
    HookGuard() {
        ++t_vfsHookDepth;
        ++t_textHookDepth;
    }
    ~HookGuard() {
        --t_textHookDepth;
        --t_vfsHookDepth;
    }
    HookGuard(const HookGuard&) = delete;
    HookGuard& operator=(const HookGuard&) = delete;
};

// Logging (thread-safe via CRITICAL_SECTION, safe inside DLL)
void LogInit(const std::wstring& logPath, bool enabled);
void LogShutdown();
void LogInfo(const char* fmt, ...);

// Configuration
Config LoadConfig(const std::wstring& iniPath);

// UTF-8 / UTF-16 helpers (use unhooked Win32 conversion via HookGuard)
std::wstring Utf8ToWide(std::string_view s);
std::string WideToUtf8(std::wstring_view ws);

// Path helpers
std::wstring GetModuleDirectory(HMODULE hMod);
std::wstring NormalizePathLower(std::wstring_view path);
std::wstring ExtractRelativePath(const std::wstring& path, const std::wstring& gameDirNorm);
bool EnsureDirectoryTree(const std::wstring& dirPath);
bool EnsureParentDirectory(const std::wstring& filePath);

// File & hashing helpers
bool ReadFileBytes(const std::wstring& path, std::vector<uint8_t>& out);
bool ReadFileText(const std::wstring& path, std::string& out);
bool WriteFileAtomic(const std::wstring& path, const void* data, size_t size);
FileSig GetFileSig(const std::wstring& path);
uint64_t Fnv1a64(const void* data, size_t len, uint64_t seed = 14695981039346656037ULL);
uint64_t HashFileFnv1a64(const std::wstring& path);

// Cache freshness metadata (.meta sidecar)
bool IsCacheFresh(const std::wstring& cachePath, const FileSig& srcSig, uint64_t dictHash, uint32_t mergerVersion);
bool WriteCacheMeta(const std::wstring& cachePath, const FileSig& srcSig, uint64_t dictHash, uint32_t mergerVersion);

// Text sanitization helpers
std::string NormalizeDcbossrushPunctuation(const std::string& utf8);
std::string SanitizeNoPipeOrNewline(const std::string& utf8);
std::string TrimAscii(std::string_view s);
std::string ClampUtf8Bytes(const std::string& utf8, size_t maxBytes);

} // namespace bleach_ru
