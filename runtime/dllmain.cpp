#include "common.h"
#include "dll_text_hooks.h"
#include "vfs_redirect.h"

#include "third_party/minhook/include/MinHook.h"

#include <atomic>
#include <string>
#include <unordered_map>

namespace bleach_ru {
void XInputProxyShutdown();
}

namespace {

HMODULE g_hSelf = nullptr;
HANDLE g_initDoneEvent = nullptr;
HANDLE g_initThread = nullptr;
std::atomic<bool> g_mhInitialized{false};
std::atomic<bool> g_shuttingDown{false};
std::atomic<bool> g_workerExited{false};

bool IsBleachGameHostProcess() {
    // When loaded inside the real game (or a test harness that explicitly provides BleachRO_RU\config.ini
    // beside the host exe / DLL), initialize cleanly.
    // Check if BleachRO_RU folder exists beside the host EXE or beside this DLL.
    std::wstring exeDir = bleach_ru::GetModuleDirectory(nullptr);
    std::wstring dllDir = bleach_ru::GetModuleDirectory(g_hSelf);
    auto hasModDir = [](const std::wstring& dir) -> bool {
        if (dir.empty()) return false;
        DWORD attr = GetFileAttributesW((dir + L"\\BleachRO_RU").c_str());
        return attr != INVALID_FILE_ATTRIBUTES && (attr & FILE_ATTRIBUTE_DIRECTORY);
    };
    return hasModDir(exeDir) || hasModDir(dllDir);
}

std::wstring ResolveModBaseDir() {
    std::wstring exeDir = bleach_ru::GetModuleDirectory(nullptr);
    if (!exeDir.empty()) {
        DWORD attr = GetFileAttributesW((exeDir + L"\\BleachRO_RU").c_str());
        if (attr != INVALID_FILE_ATTRIBUTES && (attr & FILE_ATTRIBUTE_DIRECTORY)) {
            return exeDir;
        }
    }
    return bleach_ru::GetModuleDirectory(g_hSelf);
}

DWORD WINAPI InitWorkerThread(LPVOID) {
    bleach_ru::HookGuard guard;
    bleach_ru::VfsSetInitThreadId(GetCurrentThreadId());

    struct WorkerExitGuard {
        HANDLE ev;
        ~WorkerExitGuard() {
            if (ev) SetEvent(ev);
            g_workerExited.store(true, std::memory_order_release);
        }
    } exitGuard{g_initDoneEvent};

    if (g_shuttingDown.load(std::memory_order_acquire)) {
        bleach_ru::VfsRestoreEarlyIatHooks();
        return 0;
    }

    if (!IsBleachGameHostProcess()) {
        // Loaded as pure XInput proxy without BleachRO_RU directory present (e.g. smoke test)
        bleach_ru::VfsRestoreEarlyIatHooks();
        return 0;
    }

    std::wstring gameDir = ResolveModBaseDir();
    std::wstring modRoot = gameDir + L"\\BleachRO_RU";
    bleach_ru::Config cfg = bleach_ru::LoadConfig(modRoot + L"\\config.ini");
    bleach_ru::LogInit(modRoot + L"\\ru_loader.log", cfg.debug_log);

    bleach_ru::LogInfo("=== BleachRO_RU Runtime Loader v1.2 (2-Stage Deferred EXE Hooks) starting ===");
    bleach_ru::LogInfo("Config: enabled=%d only_when_ru=%d debug_log=%d",
                       cfg.enabled ? 1 : 0, cfg.only_when_ru ? 1 : 0, cfg.debug_log ? 1 : 0);

    if (!cfg.enabled) {
        bleach_ru::VfsRestoreEarlyIatHooks();
        bleach_ru::LogInfo("Runtime disabled in config.ini; running as pure XInput proxy.");
        return 0;
    }

    MH_STATUS mhSt = MH_Initialize();
    if (mhSt != MH_OK && mhSt != MH_ERROR_ALREADY_INITIALIZED) {
        bleach_ru::LogInfo("ERROR: MH_Initialize failed (%d)", static_cast<int>(mhSt));
        bleach_ru::VfsRestoreEarlyIatHooks();
        return 0;
    }
    g_mhInitialized.store(true, std::memory_order_release);

    std::unordered_map<std::string, std::string> eventNameRu;
    std::unordered_map<std::string, std::string> saCourseRu;
    bleach_ru::VfsInitializeAndBuildCache(gameDir, cfg, eventNameRu, saCourseRu);
    bleach_ru::DllTextHooksInitialize(gameDir, cfg, eventNameRu, saCourseRu);

    // STAGE 1: Install ONLY VFS MinHooks (CreateFile*, GetFileAttributes*, AddFontResource*)
    // and LoadLibrary* watcher hooks. Leave BLEACH_Rebirth_of_Souls.exe bytes 100% PRISTINE
    // while dinput8.dll runs BrosPluginInit() across all ReBalance plugins so roomtrain.dll,
    // dcreborn.dll (battle subtitles + Battle Music + Action Subtitles), pl017.dll, and
    // dpadmove.dll ALL pass their stock-prologue checks and arm cleanly!
    if (!g_shuttingDown.load(std::memory_order_acquire)) {
        bleach_ru::VfsInstallMinHooks();
        bleach_ru::DllTextHooksInstallLoadWatcher();
    }

    // Release dinput8.dll's plugin loader NOW (VFS is 100% live; EXE bytes are 100% stock!)
    bleach_ru::VfsRestoreEarlyIatHooks();
    if (g_initDoneEvent) {
        SetEvent(g_initDoneEvent);
    }
    bleach_ru::LogInfo("=== BleachRO_RU Stage 1 complete (VFS live, dinput8 released) ===");

    // STAGE 2: Wait cleanly for dinput8.dll to finish loading ReBalance plugins, then install
    // EXE text setter hooks, Win32 text hooks, In-RAM patches, and dcbossrush draw hooks!
    if (!g_shuttingDown.load(std::memory_order_acquire)) {
        bleach_ru::DllTextHooksWaitAndInstallStage2(g_shuttingDown);
    }

    bleach_ru::LogInfo("=== BleachRO_RU Runtime Loader fully initialized ===");
    return 0;
}

} // namespace

BOOL WINAPI DllMain(HINSTANCE hinstDLL, DWORD fdwReason, LPVOID lpvReserved) {
    if (fdwReason == DLL_PROCESS_ATTACH) {
        g_hSelf = hinstDLL;
        DisableThreadLibraryCalls(hinstDLL);

        // Strictly Loader-Lock-safe setup:
        // NO LoadLibrary, NO SuspendThread, NO file I/O, NO JSON parsing in DllMain!
        g_initDoneEvent = CreateEventW(nullptr, TRUE, FALSE, nullptr);
        bleach_ru::VfsInstallEarlyIatHooks(g_initDoneEvent);

        g_initThread = CreateThread(nullptr, 0, InitWorkerThread, nullptr, 0, nullptr);
        if (!g_initThread) {
            bleach_ru::VfsRestoreEarlyIatHooks();
            if (g_initDoneEvent) SetEvent(g_initDoneEvent);
        }
    } else if (fdwReason == DLL_PROCESS_DETACH) {
        g_shuttingDown.store(true, std::memory_order_release);
        if (lpvReserved == nullptr) {
            // Dynamic FreeLibrary teardown — strictly Loader-Lock-safe:
            // NEVER block on WaitForSingleObject(g_initThread, ...) or call FreeLibrary inside DllMain!
            bool workerAlreadyExited = g_workerExited.load(std::memory_order_acquire);
            if (g_initThread) {
                CloseHandle(g_initThread);
                g_initThread = nullptr;
            }
            bleach_ru::VfsShutdown();
            if (workerAlreadyExited) {
                bleach_ru::DllTextHooksShutdown();
                if (g_mhInitialized.exchange(false, std::memory_order_acq_rel)) {
                    MH_DisableHook(MH_ALL_HOOKS);
                    MH_Uninitialize();
                }
            }
            bleach_ru::LogShutdown();
            bleach_ru::XInputProxyShutdown();
            if (g_initDoneEvent) {
                CloseHandle(g_initDoneEvent);
                g_initDoneEvent = nullptr;
            }
        }
    }
    return TRUE;
}
