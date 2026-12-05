#include "common.h"

#include <algorithm>
#include <cstdarg>
#include <cstdio>
#include <cstring>

namespace bleach_ru {

thread_local int t_vfsHookDepth = 0;
thread_local int t_textHookDepth = 0;

namespace {

CRITICAL_SECTION g_logCs;
bool g_logCsInit = false;
bool g_logEnabled = false;
HANDLE g_logFile = INVALID_HANDLE_VALUE;

} // namespace

void LogInit(const std::wstring& logPath, bool enabled) {
    HookGuard guard;
    if (!g_logCsInit) {
        InitializeCriticalSection(&g_logCs);
        g_logCsInit = true;
    }
    EnterCriticalSection(&g_logCs);
    g_logEnabled = enabled;
    if (g_logFile != INVALID_HANDLE_VALUE) {
        CloseHandle(g_logFile);
        g_logFile = INVALID_HANDLE_VALUE;
    }
    if (enabled) {
        EnsureParentDirectory(logPath);
        g_logFile = CreateFileW(
            logPath.c_str(),
            GENERIC_WRITE,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            nullptr,
            CREATE_ALWAYS,
            FILE_ATTRIBUTE_NORMAL,
            nullptr);
    }
    LeaveCriticalSection(&g_logCs);
}

void LogShutdown() {
    HookGuard guard;
    if (!g_logCsInit) return;
    EnterCriticalSection(&g_logCs);
    g_logEnabled = false;
    if (g_logFile != INVALID_HANDLE_VALUE) {
        CloseHandle(g_logFile);
        g_logFile = INVALID_HANDLE_VALUE;
    }
    LeaveCriticalSection(&g_logCs);
}

void LogInfo(const char* fmt, ...) {
    if (!g_logEnabled || !g_logCsInit) return;
    HookGuard guard;

    char buf[2048];
    SYSTEMTIME st{};
    GetLocalTime(&st);
    int prefixLen = std::snprintf(
        buf, sizeof(buf),
        "[%02u:%02u:%02u.%03u][T%lu] ",
        st.wHour, st.wMinute, st.wSecond, st.wMilliseconds,
        static_cast<unsigned long>(GetCurrentThreadId()));
    if (prefixLen < 0) prefixLen = 0;

    va_list args;
    va_start(args, fmt);
    int msgLen = std::vsnprintf(
        buf + prefixLen,
        sizeof(buf) - static_cast<size_t>(prefixLen) - 3,
        fmt, args);
    va_end(args);

    if (msgLen < 0) msgLen = 0;
    size_t total = static_cast<size_t>(prefixLen) + static_cast<size_t>(msgLen);
    if (total > sizeof(buf) - 3) total = sizeof(buf) - 3;
    buf[total++] = '\r';
    buf[total++] = '\n';
    buf[total] = '\0';

    EnterCriticalSection(&g_logCs);
    if (g_logEnabled && g_logFile != INVALID_HANDLE_VALUE) {
        DWORD written = 0;
        WriteFile(g_logFile, buf, static_cast<DWORD>(total), &written, nullptr);
    }
    LeaveCriticalSection(&g_logCs);
}

std::wstring Utf8ToWide(std::string_view s) {
    if (s.empty()) return {};
    TextHookGuard guard;
    int needed = MultiByteToWideChar(
        CP_UTF8, 0, s.data(), static_cast<int>(s.size()), nullptr, 0);
    if (needed <= 0) return {};
    std::wstring out(static_cast<size_t>(needed), L'\0');
    MultiByteToWideChar(
        CP_UTF8, 0, s.data(), static_cast<int>(s.size()), out.data(), needed);
    return out;
}

std::string WideToUtf8(std::wstring_view ws) {
    if (ws.empty()) return {};
    TextHookGuard guard;
    int needed = WideCharToMultiByte(
        CP_UTF8, 0, ws.data(), static_cast<int>(ws.size()), nullptr, 0, nullptr, nullptr);
    if (needed <= 0) return {};
    std::string out(static_cast<size_t>(needed), '\0');
    WideCharToMultiByte(
        CP_UTF8, 0, ws.data(), static_cast<int>(ws.size()), out.data(), needed, nullptr, nullptr);
    return out;
}

std::wstring GetModuleDirectory(HMODULE hMod) {
    HookGuard guard;
    wchar_t buf[32768];
    DWORD n = GetModuleFileNameW(hMod, buf, 32768);
    if (n == 0 || n >= 32768) return {};
    std::wstring p(buf, n);
    size_t slash = p.find_last_of(L"\\/");
    if (slash == std::wstring::npos) return {};
    return p.substr(0, slash);
}

std::wstring NormalizePathLower(std::wstring_view path) {
    std::wstring s(path);
    // Strip extended-length prefix \\?\ or \??\ if present
    if (s.size() >= 4 &&
        ((s[0] == L'\\' && s[1] == L'\\' && s[2] == L'?' && s[3] == L'\\') ||
         (s[0] == L'\\' && s[1] == L'?' && s[2] == L'?' && s[3] == L'\\'))) {
        s.erase(0, 4);
    }
    std::wstring out;
    out.reserve(s.size());
    bool prevSlash = false;
    for (size_t i = 0; i < s.size(); ++i) {
        wchar_t ch = s[i];
        if (ch == L'/') ch = L'\\';
        if (ch == L'\\') {
            if (prevSlash && i > 1) continue;
            prevSlash = true;
        } else {
            prevSlash = false;
        }
        if (ch >= L'A' && ch <= L'Z') {
            ch = static_cast<wchar_t>(ch - L'A' + L'a');
        }
        out.push_back(ch);
    }
    // Strip leading ".\"
    while (out.size() >= 2 && out[0] == L'.' && out[1] == L'\\') {
        out.erase(0, 2);
    }
    // Strip trailing '\'
    while (out.size() > 3 && out.back() == L'\\') {
        out.pop_back();
    }
    return out;
}

std::wstring ExtractRelativePath(const std::wstring& path, const std::wstring& gameDirNorm) {
    std::wstring norm = NormalizePathLower(path);
    if (norm.empty()) return {};

    // Resolve simple "\.\" and "\..\" segments inside path
    size_t pos = 0;
    while ((pos = norm.find(L"\\.\\", pos)) != std::wstring::npos) {
        norm.erase(pos, 2);
    }
    pos = 0;
    while ((pos = norm.find(L"\\..\\", pos)) != std::wstring::npos) {
        if (pos == 0) {
            norm.erase(0, 3);
            continue;
        }
        size_t prevSlash = norm.rfind(L'\\', pos - 1);
        if (prevSlash == std::wstring::npos) {
            // Keep drive root like "d:" intact
            if (pos >= 2 && norm[1] == L':') {
                norm.erase(pos, 3);
            } else {
                norm.erase(0, pos + 4);
            }
            pos = 0;
        } else {
            norm.erase(prevSlash, (pos + 3) - prevSlash);
            pos = prevSlash;
        }
    }

    if (!gameDirNorm.empty()) {
        if (norm.size() > gameDirNorm.size() + 1 &&
            norm.compare(0, gameDirNorm.size(), gameDirNorm) == 0 &&
            norm[gameDirNorm.size()] == L'\\') {
            return norm.substr(gameDirNorm.size() + 1);
        }
    }

    // If it's a relative path (no drive letter and not UNC), return as-is
    bool hasDrive = (norm.size() >= 2 && norm[1] == L':');
    bool isUnc = (norm.size() >= 2 && norm[0] == L'\\' && norm[1] == L'\\');
    if (!hasDrive && !isUnc && norm[0] != L'\\') {
        return norm;
    }

    // Fallback: look for known game subdirectories inside an absolute path
    static const wchar_t* kAnchors[] = {
        L"\\rebalanceofsouls\\",
        L"\\text\\",
        L"\\font\\",
        L"\\00high\\",
        L"\\01middle\\",
    };
    for (const wchar_t* anchor : kAnchors) {
        size_t idx = norm.rfind(anchor);
        if (idx != std::wstring::npos) {
            return norm.substr(idx + 1);
        }
    }
    return {};
}

bool EnsureDirectoryTree(const std::wstring& dirPath) {
    HookGuard guard;
    if (dirPath.empty()) return false;
    DWORD attr = GetFileAttributesW(dirPath.c_str());
    if (attr != INVALID_FILE_ATTRIBUTES && (attr & FILE_ATTRIBUTE_DIRECTORY)) {
        return true;
    }
    size_t slash = dirPath.find_last_of(L"\\/");
    if (slash != std::wstring::npos && slash > 2) {
        EnsureDirectoryTree(dirPath.substr(0, slash));
    }
    if (CreateDirectoryW(dirPath.c_str(), nullptr)) {
        return true;
    }
    DWORD err = GetLastError();
    return err == ERROR_ALREADY_EXISTS;
}

bool EnsureParentDirectory(const std::wstring& filePath) {
    size_t slash = filePath.find_last_of(L"\\/");
    if (slash == std::wstring::npos) return true;
    return EnsureDirectoryTree(filePath.substr(0, slash));
}

bool ReadFileBytes(const std::wstring& path, std::vector<uint8_t>& out) {
    HookGuard guard;
    out.clear();
    HANDLE h = CreateFileW(
        path.c_str(),
        GENERIC_READ,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        nullptr,
        OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL,
        nullptr);
    if (h == INVALID_HANDLE_VALUE) return false;

    LARGE_INTEGER li{};
    if (!GetFileSizeEx(h, &li) || li.QuadPart < 0 || li.QuadPart > (256LL * 1024 * 1024)) {
        CloseHandle(h);
        return false;
    }
    size_t sz = static_cast<size_t>(li.QuadPart);
    out.resize(sz);
    size_t offset = 0;
    while (offset < sz) {
        DWORD chunk = static_cast<DWORD>(std::min<size_t>(sz - offset, 16 * 1024 * 1024));
        DWORD got = 0;
        if (!ReadFile(h, out.data() + offset, chunk, &got, nullptr) || got == 0) {
            CloseHandle(h);
            out.clear();
            return false;
        }
        offset += got;
    }
    CloseHandle(h);
    return true;
}

bool ReadFileText(const std::wstring& path, std::string& out) {
    std::vector<uint8_t> bytes;
    if (!ReadFileBytes(path, bytes)) return false;
    // Strip UTF-8 BOM if present
    size_t start = 0;
    if (bytes.size() >= 3 && bytes[0] == 0xEF && bytes[1] == 0xBB && bytes[2] == 0xBF) {
        start = 3;
    }
    out.assign(reinterpret_cast<const char*>(bytes.data() + start), bytes.size() - start);
    return true;
}

bool WriteFileAtomic(const std::wstring& path, const void* data, size_t size) {
    HookGuard guard;
    EnsureParentDirectory(path);
    wchar_t tmpSuffix[64];
    std::swprintf(tmpSuffix, 64, L".tmp.%lu.%lu",
                  static_cast<unsigned long>(GetCurrentProcessId()),
                  static_cast<unsigned long>(GetCurrentThreadId()));
    std::wstring tmpPath = path + tmpSuffix;

    HANDLE h = CreateFileW(
        tmpPath.c_str(),
        GENERIC_WRITE,
        0,
        nullptr,
        CREATE_ALWAYS,
        FILE_ATTRIBUTE_NORMAL,
        nullptr);
    if (h == INVALID_HANDLE_VALUE) return false;

    const uint8_t* ptr = static_cast<const uint8_t*>(data);
    size_t offset = 0;
    while (offset < size) {
        DWORD chunk = static_cast<DWORD>(std::min<size_t>(size - offset, 16 * 1024 * 1024));
        DWORD written = 0;
        if (!WriteFile(h, ptr + offset, chunk, &written, nullptr) || written != chunk) {
            CloseHandle(h);
            DeleteFileW(tmpPath.c_str());
            return false;
        }
        offset += written;
    }
    FlushFileBuffers(h);
    CloseHandle(h);

    if (!MoveFileExW(tmpPath.c_str(), path.c_str(), MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH)) {
        DeleteFileW(tmpPath.c_str());
        return false;
    }
    return true;
}

FileSig GetFileSig(const std::wstring& path) {
    HookGuard guard;
    FileSig sig{};
    WIN32_FILE_ATTRIBUTE_DATA fad{};
    if (!GetFileAttributesExW(path.c_str(), GetFileExInfoStandard, &fad)) {
        return sig;
    }
    if (fad.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) {
        return sig;
    }
    sig.exists = true;
    sig.size = (static_cast<uint64_t>(fad.nFileSizeHigh) << 32) | fad.nFileSizeLow;
    sig.mtime = (static_cast<uint64_t>(fad.ftLastWriteTime.dwHighDateTime) << 32) |
                fad.ftLastWriteTime.dwLowDateTime;
    return sig;
}

uint64_t Fnv1a64(const void* data, size_t len, uint64_t seed) {
    const uint8_t* p = static_cast<const uint8_t*>(data);
    uint64_t h = seed;
    for (size_t i = 0; i < len; ++i) {
        h ^= static_cast<uint64_t>(p[i]);
        h *= 1099511628211ULL;
    }
    return h;
}

uint64_t HashFileFnv1a64(const std::wstring& path) {
    std::vector<uint8_t> bytes;
    if (!ReadFileBytes(path, bytes)) return 0;
    return Fnv1a64(bytes.data(), bytes.size());
}

bool IsCacheFresh(const std::wstring& cachePath, const FileSig& srcSig, uint64_t dictHash, uint32_t mergerVersion) {
    if (!srcSig.exists) return false;
    FileSig cacheSig = GetFileSig(cachePath);
    if (!cacheSig.exists || cacheSig.size == 0) return false;

    std::string meta;
    if (!ReadFileText(cachePath + L".meta", meta)) return false;

    uint64_t mSize = 0, mTime = 0, mDict = 0;
    uint32_t mVer = 0;
    if (std::sscanf(meta.c_str(), "%llu|%llu|%llx|%u",
                    reinterpret_cast<unsigned long long*>(&mSize),
                    reinterpret_cast<unsigned long long*>(&mTime),
                    reinterpret_cast<unsigned long long*>(&mDict),
                    &mVer) != 4) {
        return false;
    }
    return mSize == srcSig.size && mTime == srcSig.mtime && mDict == dictHash && mVer == mergerVersion;
}

bool WriteCacheMeta(const std::wstring& cachePath, const FileSig& srcSig, uint64_t dictHash, uint32_t mergerVersion) {
    char buf[128];
    int n = std::snprintf(
        buf, sizeof(buf), "%llu|%llu|%llx|%u\n",
        static_cast<unsigned long long>(srcSig.size),
        static_cast<unsigned long long>(srcSig.mtime),
        static_cast<unsigned long long>(dictHash),
        mergerVersion);
    if (n <= 0) return false;
    return WriteFileAtomic(cachePath + L".meta", buf, static_cast<size_t>(n));
}

Config LoadConfig(const std::wstring& iniPath) {
    Config cfg;
    std::string text;
    if (!ReadFileText(iniPath, text)) {
        return cfg;
    }
    size_t pos = 0;
    while (pos < text.size()) {
        size_t eol = text.find('\n', pos);
        if (eol == std::string::npos) eol = text.size();
        std::string line = TrimAscii(std::string_view(text.data() + pos, eol - pos));
        pos = (eol < text.size()) ? eol + 1 : text.size();
        if (line.empty() || line[0] == '#' || line[0] == ';' || line[0] == '[') continue;
        size_t eq = line.find('=');
        if (eq == std::string::npos) continue;
        std::string key = TrimAscii(std::string_view(line.data(), eq));
        std::string val = TrimAscii(std::string_view(line.data() + eq + 1, line.size() - eq - 1));
        for (char& c : key) if (c >= 'A' && c <= 'Z') c = static_cast<char>(c - 'A' + 'a');
        bool bval = (val == "1" || val == "true" || val == "True" || val == "yes");
        if (key == "enabled") cfg.enabled = bval;
        else if (key == "only_when_ru") cfg.only_when_ru = bval;
        else if (key == "debug_log") cfg.debug_log = bval;
    }
    return cfg;
}

std::string NormalizeDcbossrushPunctuation(const std::string& utf8) {
    // dcbossrush.dll bitmap font table holds codepoints 0..1279 (0x4FF).
    // Cyrillic U+0401..U+0451 (1025..1105) and guillemets U+00AB/U+00BB (171/187) fit natively.
    // Punctuation > 1279 (em-dash, en-dash, ellipsis, numero, curly quotes) must be normalized so it isn't dropped.
    std::string out;
    out.reserve(utf8.size() + 8);
    size_t i = 0;
    const size_t n = utf8.size();
    while (i < n) {
        unsigned char c = static_cast<unsigned char>(utf8[i]);
        if (c == 0xE2 && i + 2 < n) {
            unsigned char c1 = static_cast<unsigned char>(utf8[i + 1]);
            unsigned char c2 = static_cast<unsigned char>(utf8[i + 2]);
            if (c1 == 0x80 && (c2 == 0x94 || c2 == 0x93 || c2 == 0x92 || c2 == 0x95)) {
                // U+2012..U+2015 dashes -> '-'
                out.push_back('-');
                i += 3;
                continue;
            }
            if (c1 == 0x80 && c2 == 0xA6) {
                // U+2026 ellipsis -> "..."
                out.append("...");
                i += 3;
                continue;
            }
            if (c1 == 0x80 && c2 == 0x9C) {
                // U+201C left double quote -> '«' (U+00AB = 0xC2 0xAB, codepoint 171 <= 1279)
                out.append("\xC2\xAB");
                i += 3;
                continue;
            }
            if (c1 == 0x80 && (c2 == 0x9D || c2 == 0x9E)) {
                // U+201D/U+201E -> '»' (U+00BB = 0xC2 0xBB, codepoint 187 <= 1279)
                out.append("\xC2\xBB");
                i += 3;
                continue;
            }
            if (c1 == 0x80 && (c2 == 0x98 || c2 == 0x99)) {
                // U+2018/U+2019 curly single quotes -> '\''
                out.push_back('\'');
                i += 3;
                continue;
            }
            if (c1 == 0x84 && c2 == 0x96) {
                // U+2116 Numero sign '№' -> '#'
                out.push_back('#');
                i += 3;
                continue;
            }
            if (c1 == 0x88 && c2 == 0x92) {
                // U+2212 minus sign -> '-'
                out.push_back('-');
                i += 3;
                continue;
            }
        } else if (c == 0xC2 && i + 1 < n && static_cast<unsigned char>(utf8[i + 1]) == 0xA0) {
            // NBSP U+00A0 -> space
            out.push_back(' ');
            i += 2;
            continue;
        }
        out.push_back(utf8[i++]);
    }
    return out;
}

std::string SanitizeNoPipeOrNewline(const std::string& utf8) {
    std::string out;
    out.reserve(utf8.size());
    for (char c : utf8) {
        if (c == '|') out.push_back('/');
        else if (c == '\r' || c == '\n') out.push_back(' ');
        else out.push_back(c);
    }
    return out;
}

std::string TrimAscii(std::string_view s) {
    size_t a = 0;
    size_t b = s.size();
    while (a < b && (s[a] == ' ' || s[a] == '\t' || s[a] == '\r' || s[a] == '\n')) ++a;
    while (b > a && (s[b - 1] == ' ' || s[b - 1] == '\t' || s[b - 1] == '\r' || s[b - 1] == '\n')) --b;
    return std::string(s.substr(a, b - a));
}

std::string ClampUtf8Bytes(const std::string& utf8, size_t maxBytes) {
    if (utf8.size() <= maxBytes) return utf8;
    size_t n = maxBytes;
    // Never split a multi-byte UTF-8 sequence (back off while byte at cut point is 10xxxxxx continuation).
    while (n > 0 && (static_cast<unsigned char>(utf8[n]) & 0xC0u) == 0x80u) {
        --n;
    }
    // Trim trailing ASCII whitespace left by truncation.
    while (n > 0 && (utf8[n - 1] == ' ' || utf8[n - 1] == '\t')) {
        --n;
    }
    return utf8.substr(0, n);
}

} // namespace bleach_ru
