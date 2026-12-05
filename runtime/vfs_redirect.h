#pragma once

#include "common.h"

#include <atomic>
#include <string>
#include <unordered_map>

namespace bleach_ru {

enum class CallerKind {
    Other = 0,
    Dinput8,             // NEVER redirect anything!
    Online,              // ONLY redirect Font\en_US -> Font\ru_RU; NEVER .txt/.cat/.dll!
    FontRedirectAllowed, // replay.dll, savestate.dll: redirect Font\en_US AND normal VFS files
};

enum class LangState : int {
    Unknown = 0,
    Russian = 1,
    NonRussian = 2,
};

// Pure decision helper (also callable from unit tests!)
bool ShouldAllowVfsRedirect(
    const std::wstring& relPathLower,
    CallerKind caller,
    bool isWriteAccess,
    bool isFontEnUsRedirect);

// Stage 1 (called inside DllMain — strictly Loader-Lock-safe, NO LoadLibrary / SuspendThread!)
void VfsInstallEarlyIatHooks(HANDLE initDoneEvent);
void VfsSetInitThreadId(DWORD tid);

// Stage 2 (called from InitThread outside Loader Lock)
bool VfsInitializeAndBuildCache(
    const std::wstring& gameDir,
    const Config& cfg,
    std::unordered_map<std::string, std::string>& outEventNameRu,
    std::unordered_map<std::string, std::string>& outSaCourseRu);

bool VfsInstallMinHooks();
void VfsRestoreEarlyIatHooks();
void VfsNotifyModuleLoaded(HMODULE hMod);
void VfsShutdown();

// Runtime language state (detected passively from game's Font\<lang>\ opens)
LangState VfsGetDetectedLanguage();
bool VfsIsRussianActive(const Config& cfg);

} // namespace bleach_ru
