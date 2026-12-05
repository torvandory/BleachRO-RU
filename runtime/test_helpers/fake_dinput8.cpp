#include <windows.h>
#include <cstdio>

typedef int (*FnPluginCallback)(const char*, char*, int);

extern "C" __declspec(dllexport) int __stdcall CallPlugin(
    FnPluginCallback cb, const char* path, char* out, int cap) {
    return cb(path, out, cap);
}

extern "C" __declspec(dllexport) int __stdcall DirectRead(
    const char* path, char* out, int cap) {
    FILE* f = std::fopen(path, "rb");
    if (!f) return -1;
    size_t n = std::fread(out, 1, static_cast<size_t>(cap - 1), f);
    std::fclose(f);
    out[n] = '\0';
    return static_cast<int>(n);
}

extern "C" __declspec(dllexport) int __stdcall DirectAddFontExW(const char* utf8Path) {
    wchar_t wpath[512] = {};
    MultiByteToWideChar(CP_UTF8, 0, utf8Path, -1, wpath, 512);
    int added = AddFontResourceExW(wpath, FR_PRIVATE, nullptr);
    if (added > 0) {
        RemoveFontResourceExW(wpath, FR_PRIVATE, nullptr);
    }
    return added;
}
