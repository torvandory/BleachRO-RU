#pragma once

#include "common.h"

#include <atomic>
#include <string>
#include <string_view>
#include <unordered_map>

namespace bleach_ru {

// Initialize dictionary & lookup tables (called on InitThread before installing hooks)
bool DllTextHooksInitialize(
    const std::wstring& gameDir,
    const Config& cfg,
    const std::unordered_map<std::string, std::string>& eventNameRu,
    const std::unordered_map<std::string, std::string>& saCourseRu);

// Stage 1 (called BEFORE releasing dinput8.dll): installs ONLY LoadLibrary* watcher hooks
// so BLEACH_Rebirth_of_Souls.exe stays 100% pristine stock bytes while all ReBalance plugins
// run BrosPluginInit() and verify stock prologues (roomtrain.dll, dcreborn.dll, pl017.dll, etc.)!
bool DllTextHooksInstallLoadWatcher();

// Stage 2 (called on InitWorkerThread AFTER releasing dinput8.dll and plugin loads settle):
// installs Win32 text hooks, EXE text setter hooks, In-RAM patches, and dcbossrush draw hooks!
bool DllTextHooksWaitAndInstallStage2(const std::atomic<bool>& shuttingDown);

// Notify text-hooks engine that a module finished loading (safe & idempotent; called by early dinput8 IAT hook too)
void DllTextHooksNotifyModuleLoaded(HMODULE hMod);

// Clean teardown (for explicit FreeLibrary) and runtime revert when only_when_ru detects non-RU language
void DllTextHooksRevertRamPatches();
void DllTextHooksShutdown();

// Pure translation functions (also callable from unit tests!)
bool TranslateUiUtf8(const std::string& input, const std::string& dllNameLower, std::string& outRu);
bool TranslateUiWide(const std::wstring& input, const std::string& dllNameLower, std::wstring& outRu);
std::string FormatTitleVersionLine(std::string_view baseTitle);

// Standalone helper for unit-testing dll_ui_dict loading + template matching without installing hooks
bool LoadDllUiDictForTest(
    const std::wstring& dictPath,
    const std::unordered_map<std::string, std::string>& eventNameRu,
    const std::unordered_map<std::string, std::string>& saCourseRu);

} // namespace bleach_ru
