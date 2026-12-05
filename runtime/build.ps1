param(
    [string]$GxxPath = "",
    [string]$GccPath = ""
)
$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$BuildDir = Join-Path $Root "build"
New-Item -ItemType Directory -Force -Path $BuildDir | Out-Null

# Locate MinGW-w64 UCRT toolchain automatically (check PATH first, guard sandboxed candidate probes)
if (-not $GxxPath) {
    $cmd = Get-Command g++ -ErrorAction SilentlyContinue
    if ($cmd) {
        $GxxPath = $cmd.Source
        $GccPath = (Get-Command gcc).Source
    }
}
if (-not $GxxPath) {
    $candidates = @(
        "C:\msys64\ucrt64\bin",
        "C:\mingw64\bin"
    )
    foreach ($dir in $candidates) {
        try {
            if (Test-Path (Join-Path $dir "g++.exe")) {
                $GxxPath = Join-Path $dir "g++.exe"
                $GccPath = Join-Path $dir "gcc.exe"
                $env:PATH = "$dir;$env:PATH"
                break
            }
        } catch {}
    }
}
if (-not $GxxPath) {
    throw "MinGW-w64 g++ not found!"
}
Write-Host "Using compiler: $GxxPath"

$CommonCFlags = @("-O2", "-DNDEBUG", "-DWIN32_LEAN_AND_MEAN", "-DNOMINMAX", "-I$Root", "-I$Root\third_party")
$CommonCxxFlags = @("-std=c++17", "-O2", "-Wall", "-Wextra", "-Wno-unused-parameter", "-DNDEBUG", "-DWIN32_LEAN_AND_MEAN", "-DNOMINMAX", "-I$Root", "-I$Root\third_party")

# 1. Compile C third-party objects (MinHook + miniz)
$CSources = @(
    "third_party\minhook\src\buffer.c",
    "third_party\minhook\src\hook.c",
    "third_party\minhook\src\trampoline.c",
    "third_party\minhook\src\hde\hde64.c",
    "third_party\miniz\miniz.c"
)
$CObjs = @()
foreach ($src in $CSources) {
    $full = Join-Path $Root $src
    $obj = Join-Path $BuildDir (([IO.Path]::GetFileNameWithoutExtension($src)) + ".o")
    Write-Host "CC $src"
    & $GccPath @CommonCFlags -c $full -o $obj
    if ($LASTEXITCODE -ne 0) { throw "CC failed on $src" }
    $CObjs += $obj
}

# 2. Compile C++ runtime objects
$CxxSources = @(
    "common.cpp",
    "pzzecat_merger.cpp",
    "cat_tex_patcher.cpp",
    "txt_merger.cpp",
    "vfs_redirect.cpp",
    "dll_text_hooks.cpp",
    "xinput_proxy.cpp",
    "dllmain.cpp",
    "test_mergers.cpp"
)
$ObjMap = @{}
foreach ($src in $CxxSources) {
    $full = Join-Path $Root $src
    $obj = Join-Path $BuildDir (([IO.Path]::GetFileNameWithoutExtension($src)) + ".o")
    Write-Host "CXX $src"
    & $GxxPath @CommonCxxFlags -c $full -o $obj
    if ($LASTEXITCODE -ne 0) { throw "CXX failed on $src" }
    $ObjMap[$src] = $obj
}

# 3. Link xinput9_1_0.dll (100% static C/C++/pthread runtime -> ZERO non-Windows DLL deps!)
$DllOut = Join-Path $BuildDir "xinput9_1_0.dll"
$DefFile = Join-Path $Root "xinput9_1_0.def"
$DllObjs = $CObjs + @(
    $ObjMap["common.cpp"],
    $ObjMap["pzzecat_merger.cpp"],
    $ObjMap["cat_tex_patcher.cpp"],
    $ObjMap["txt_merger.cpp"],
    $ObjMap["vfs_redirect.cpp"],
    $ObjMap["dll_text_hooks.cpp"],
    $ObjMap["xinput_proxy.cpp"],
    $ObjMap["dllmain.cpp"]
)
Write-Host "LINK $DllOut"
$LinkFlags = @(
    "-static-libgcc", "-static-libstdc++",
    "-Wl,-Bstatic", "-lstdc++", "-lwinpthread", "-Wl,-Bdynamic",
    "-lkernel32", "-luser32", "-lgdi32",
    "-Wl,--enable-stdcall-fixup", "-s"
)
& $GxxPath -shared -o $DllOut @DllObjs $DefFile @LinkFlags
if ($LASTEXITCODE -ne 0) { throw "DLL link failed" }

# 4. Link test_mergers.exe (from the EXACT same C++ implementation files!)
$TestOut = Join-Path $BuildDir "test_mergers.exe"
$TestObjs = $CObjs + @(
    $ObjMap["common.cpp"],
    $ObjMap["pzzecat_merger.cpp"],
    $ObjMap["cat_tex_patcher.cpp"],
    $ObjMap["txt_merger.cpp"],
    $ObjMap["vfs_redirect.cpp"],
    $ObjMap["dll_text_hooks.cpp"],
    $ObjMap["test_mergers.cpp"]
)
Write-Host "LINK $TestOut"
& $GxxPath -municode -o $TestOut @TestObjs @LinkFlags
if ($LASTEXITCODE -ne 0) { throw "test_mergers.exe link failed" }

# 5. Build tiny live-VFS test helper DLLs (workspace-accessible for any verifier/sandbox!)
$HelperSrcDir = Join-Path $Root "test_helpers"
$HelperOutDir = Join-Path $BuildDir "test_helpers"
if (Test-Path $HelperSrcDir) {
    New-Item -ItemType Directory -Force -Path $HelperOutDir | Out-Null
    $Helpers = @(
        @{ Src = "fake_dinput8.cpp";    Out = "dinput8.dll";    Libs = @("-lgdi32") },
        @{ Src = "fake_dcbossrush.cpp"; Out = "dcbossrush.dll"; Libs = @("-lgdi32", "-lole32", "-lwindowscodecs") },
        @{ Src = "fake_online.cpp";     Out = "online.dll";     Libs = @() }
    )
    foreach ($h in $Helpers) {
        $srcP = Join-Path $HelperSrcDir $h.Src
        $outP = Join-Path $HelperOutDir $h.Out
        if (Test-Path $srcP) {
            Write-Host "HELPER $($h.Out)"
            & $GxxPath -shared -O1 -static-libgcc -static-libstdc++ "-Wl,-Bstatic" -lstdc++ -lwinpthread "-Wl,-Bdynamic" $srcP -o $outP @($h.Libs) -s
            if ($LASTEXITCODE -ne 0) { throw "Helper DLL build failed: $($h.Out)" }
        }
    }
}

Write-Host "BUILD SUCCEEDED!"
Get-Item $DllOut, $TestOut | Format-Table Name, Length, LastWriteTime
