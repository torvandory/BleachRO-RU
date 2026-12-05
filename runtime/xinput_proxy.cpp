#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

#include <cstdint>

namespace {

using FnXInputGetState = DWORD(WINAPI*)(DWORD, void*);
using FnXInputSetState = DWORD(WINAPI*)(DWORD, void*);
using FnXInputGetCapabilities = DWORD(WINAPI*)(DWORD, DWORD, void*);
using FnXInputGetDSoundAudioDeviceGuids = DWORD(WINAPI*)(DWORD, GUID*, GUID*);

INIT_ONCE g_xinputInitOnce = INIT_ONCE_STATIC_INIT;
HMODULE g_realXInput = nullptr;
FnXInputGetState g_fnGetState = nullptr;
FnXInputSetState g_fnSetState = nullptr;
FnXInputGetCapabilities g_fnGetCaps = nullptr;
FnXInputGetDSoundAudioDeviceGuids g_fnGetDSound = nullptr;

BOOL CALLBACK LoadRealXInputOnce(PINIT_ONCE, PVOID, PVOID*) {
    wchar_t sysDir[MAX_PATH] = {};
    UINT len = GetSystemDirectoryW(sysDir, MAX_PATH);
    if (len == 0 || len >= MAX_PATH - 20) {
        return TRUE;
    }
    wchar_t fullPath[MAX_PATH + 32] = {};
    lstrcpynW(fullPath, sysDir, MAX_PATH);
    lstrcatW(fullPath, L"\\xinput9_1_0.dll");

    g_realXInput = LoadLibraryW(fullPath);
    if (g_realXInput) {
        g_fnGetState = reinterpret_cast<FnXInputGetState>(
            reinterpret_cast<void*>(GetProcAddress(g_realXInput, "XInputGetState")));
        g_fnSetState = reinterpret_cast<FnXInputSetState>(
            reinterpret_cast<void*>(GetProcAddress(g_realXInput, "XInputSetState")));
        g_fnGetCaps = reinterpret_cast<FnXInputGetCapabilities>(
            reinterpret_cast<void*>(GetProcAddress(g_realXInput, "XInputGetCapabilities")));
        g_fnGetDSound = reinterpret_cast<FnXInputGetDSoundAudioDeviceGuids>(
            reinterpret_cast<void*>(GetProcAddress(g_realXInput, "XInputGetDSoundAudioDeviceGuids")));
    }
    return TRUE;
}

void EnsureRealXInputLoaded() {
    InitOnceExecuteOnce(&g_xinputInitOnce, LoadRealXInputOnce, nullptr, nullptr);
}

} // namespace

namespace bleach_ru {

void XInputProxyShutdown() {
    // NEVER call FreeLibrary() inside DllMain(DLL_PROCESS_DETACH) — violates Windows Loader Lock!
    // Clear cached function pointers cleanly; OS releases module ref on process exit.
    g_fnGetState = nullptr;
    g_fnSetState = nullptr;
    g_fnGetCaps = nullptr;
    g_fnGetDSound = nullptr;
    g_realXInput = nullptr;
}

} // namespace bleach_ru

extern "C" {

DWORD WINAPI Proxy_XInputGetState(DWORD dwUserIndex, void* pState) {
    EnsureRealXInputLoaded();
    if (!g_fnGetState) return ERROR_DEVICE_NOT_CONNECTED;
    return g_fnGetState(dwUserIndex, pState);
}

DWORD WINAPI Proxy_XInputSetState(DWORD dwUserIndex, void* pVibration) {
    EnsureRealXInputLoaded();
    if (!g_fnSetState) return ERROR_DEVICE_NOT_CONNECTED;
    return g_fnSetState(dwUserIndex, pVibration);
}

DWORD WINAPI Proxy_XInputGetCapabilities(DWORD dwUserIndex, DWORD dwFlags, void* pCapabilities) {
    EnsureRealXInputLoaded();
    if (!g_fnGetCaps) return ERROR_DEVICE_NOT_CONNECTED;
    return g_fnGetCaps(dwUserIndex, dwFlags, pCapabilities);
}

DWORD WINAPI Proxy_XInputGetDSoundAudioDeviceGuids(
    DWORD dwUserIndex, GUID* pDSoundRenderGuid, GUID* pDSoundCaptureGuid) {
    EnsureRealXInputLoaded();
    if (!g_fnGetDSound) return ERROR_DEVICE_NOT_CONNECTED;
    return g_fnGetDSound(dwUserIndex, pDSoundRenderGuid, pDSoundCaptureGuid);
}

} // extern "C"
