#include <windows.h>
#include <cstdio>

extern "C" __declspec(dllexport) int __stdcall OnlineRead(
    const char* path, char* out, int cap) {
    FILE* f = std::fopen(path, "rb");
    if (!f) return -1;
    size_t n = std::fread(out, 1, static_cast<size_t>(cap - 1), f);
    std::fclose(f);
    out[n] = '\0';
    return static_cast<int>(n);
}
