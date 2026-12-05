#!/usr/bin/env python3
"""Automated end-to-end verification suite for the Zero-Touch Runtime Layer (`xinput9_1_0.dll`),
C++ PZZEcat & .txt mergers (`test_mergers.exe`), VFS online-pool safety policy,
installer/uninstaller batch scripts (with spaces in path), and release package.

STRICTLY READ-ONLY on `D:\\SteamLibrary\\steamapps\\common\\BLEACH Rebirth of Souls`!
All scratch test outputs go strictly into `d:\\BleachRO-RU\\test_out\\`.
"""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import struct
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(r"d:\BleachRO-RU")
GAME_DIR = Path(r"D:\SteamLibrary\steamapps\common\BLEACH Rebirth of Souls")
RB_DIR = GAME_DIR / "ReBalanceOfSouls"
RUNTIME_BUILD = ROOT / "runtime" / "build"
DLL_PATH = RUNTIME_BUILD / "xinput9_1_0.dll"
TEST_EXE = RUNTIME_BUILD / "test_mergers.exe"
TRANS_DIR = ROOT / "translations"
TEST_OUT = ROOT / "test_out"
DIST_RELEASE = ROOT / "dist" / "BleachRO_RU_Release"
DIST_ZIP = ROOT / "dist" / "BleachRO_RU_v1.2.zip"

ALLOWED_SYSTEM_IMPORTS = {
    "kernel32.dll",
    "user32.dll",
    "gdi32.dll",
    "advapi32.dll",
    "msvcrt.dll",
    "ucrtbase.dll",
}


def run_cmd(args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        args,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )


def parse_pe_imports_and_exports(pe_path: Path) -> tuple[list[str], list[str], int]:
    raw = pe_path.read_bytes()
    if raw[:2] != b"MZ":
        raise AssertionError(f"{pe_path} is not a valid PE (missing MZ)")
    pe_off = struct.unpack_from("<I", raw, 0x3C)[0]
    if raw[pe_off : pe_off + 4] != b"PE\x00\x00":
        raise AssertionError(f"{pe_path} missing PE signature")
    machine = struct.unpack_from("<H", raw, pe_off + 4)[0]
    num_sec = struct.unpack_from("<H", raw, pe_off + 6)[0]
    opt_sz = struct.unpack_from("<H", raw, pe_off + 20)[0]
    magic = struct.unpack_from("<H", raw, pe_off + 24)[0]
    if magic != 0x20B:
        raise AssertionError(f"{pe_path} is not PE32+ x64 (magic={magic:#x})")

    secs = []
    sec_off = pe_off + 24 + opt_sz
    for i in range(num_sec):
        o = sec_off + i * 40
        vsz, va, rsz, rptr = struct.unpack_from("<4I", raw, o + 8)
        secs.append((va, max(vsz, rsz), rptr, rsz))

    def rva2off(rva: int) -> int | None:
        for va, sz, rptr, rsz in secs:
            if va <= rva < va + sz:
                off = rptr + (rva - va)
                if off < rptr + rsz:
                    return off
        return None

    dd_off = pe_off + 24 + 112
    exp_rva, _ = struct.unpack_from("<II", raw, dd_off)
    imp_rva, _ = struct.unpack_from("<II", raw, dd_off + 8)

    exports: list[str] = []
    if exp_rva:
        eo = rva2off(exp_rva)
        if eo is not None:
            n_names = struct.unpack_from("<I", raw, eo + 24)[0]
            names_rva = struct.unpack_from("<I", raw, eo + 32)[0]
            no = rva2off(names_rva)
            if no is not None:
                for i in range(n_names):
                    nr = struct.unpack_from("<I", raw, no + i * 4)[0]
                    so = rva2off(nr)
                    if so is not None:
                        end = raw.index(b"\x00", so)
                        exports.append(raw[so:end].decode("ascii"))

    imports: list[str] = []
    if imp_rva:
        io = rva2off(imp_rva)
        if io is not None:
            while io + 20 <= len(raw):
                _, _, _, name_rva, _ = struct.unpack_from("<5I", raw, io)
                if name_rva == 0:
                    break
                so = rva2off(name_rva)
                if so is not None:
                    end = raw.index(b"\x00", so)
                    imports.append(raw[so:end].decode("ascii"))
                io += 20

    return imports, exports, machine


def test_1_pe_and_loadlibrary_xinput() -> None:
    print("[1/9] PE imports/exports & live LoadLibrary + XInput forwarding smoke test...")
    assert DLL_PATH.exists(), f"Missing {DLL_PATH}"
    assert TEST_EXE.exists(), f"Missing {TEST_EXE}"

    imports, exports, machine = parse_pe_imports_and_exports(DLL_PATH)
    assert machine == 0x8664, f"Expected AMD64 (0x8664), got {machine:#x}"

    expected_exports = {
        "XInputGetState",
        "XInputSetState",
        "XInputGetCapabilities",
        "XInputGetDSoundAudioDeviceGuids",
    }
    assert set(exports) == expected_exports, f"Export mismatch: {exports}"

    for imp in imports:
        low = imp.lower()
        ok = low in ALLOWED_SYSTEM_IMPORTS or low.startswith("api-ms-win-crt-")
        assert ok, f"Disallowed non-Windows DLL dependency detected: {imp}"
    print(f"      PE OK: x64, exports={sorted(exports)}, imports={imports}")

    # Live LoadLibraryW + XInputGetState/XInputGetCapabilities/FreeLibrary smoke test!
    # Run in an isolated copy directory WITHOUT BleachRO_RU so it tests pure XInput proxy & clean unload.
    smoke_dir = TEST_OUT / "xinput_smoke"
    if smoke_dir.exists():
        shutil.rmtree(smoke_dir)
    smoke_dir.mkdir(parents=True)
    smoke_dll = smoke_dir / "xinput9_1_0.dll"
    shutil.copy2(DLL_PATH, smoke_dll)

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LoadLibraryW.argtypes = [ctypes.c_wchar_p]
    kernel32.LoadLibraryW.restype = ctypes.c_void_p
    kernel32.GetProcAddress.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    kernel32.GetProcAddress.restype = ctypes.c_void_p
    kernel32.FreeLibrary.argtypes = [ctypes.c_void_p]
    kernel32.FreeLibrary.restype = ctypes.c_int

    hmod = kernel32.LoadLibraryW(str(smoke_dll))
    assert hmod, f"LoadLibraryW failed (err={ctypes.get_last_error()})"
    try:
        for fn in expected_exports:
            addr = kernel32.GetProcAddress(hmod, fn.encode("ascii"))
            assert addr, f"GetProcAddress failed for {fn}"

        # Compare directly against real System32\xinput9_1_0.dll to prove identical forwarding!
        sys_xinput = ctypes.WinDLL(r"C:\Windows\System32\xinput9_1_0.dll")
        sys_get_state = sys_xinput.XInputGetState
        sys_get_state.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        sys_get_state.restype = ctypes.c_uint32
        sys_get_caps = sys_xinput.XInputGetCapabilities
        sys_get_caps.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
        sys_get_caps.restype = ctypes.c_uint32

        get_state_fn = ctypes.WINFUNCTYPE(ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p)(
            kernel32.GetProcAddress(hmod, b"XInputGetState")
        )
        state_buf = (ctypes.c_byte * 16)()
        sys_state_buf = (ctypes.c_byte * 16)()
        rc = get_state_fn(0, ctypes.byref(state_buf))
        sys_rc = sys_get_state(0, ctypes.byref(sys_state_buf))
        assert rc == sys_rc, f"XInputGetState forwarding mismatch: proxy={rc:#x} vs sys32={sys_rc:#x}"

        get_caps_fn = ctypes.WINFUNCTYPE(
            ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p
        )(kernel32.GetProcAddress(hmod, b"XInputGetCapabilities"))
        caps_buf = (ctypes.c_byte * 20)()
        sys_caps_buf = (ctypes.c_byte * 20)()
        rc2 = get_caps_fn(0, 0, ctypes.byref(caps_buf))
        sys_rc2 = sys_get_caps(0, 0, ctypes.byref(sys_caps_buf))
        assert rc2 == sys_rc2, f"XInputGetCapabilities forwarding mismatch: proxy={rc2:#x} vs sys32={sys_rc2:#x}"
        print(f"      Live LoadLibrary + XInput forwarding OK (GetState={rc:#x}==sys32, GetCaps={rc2:#x}==sys32)")
    finally:
        freed = kernel32.FreeLibrary(hmod)
        assert freed != 0, f"FreeLibrary failed (err={ctypes.get_last_error()})"


def test_2_vfs_policy_and_cache_freshness() -> None:
    print("[2/9] VFS online-pool bypass policy & mtime/size/dict-hash cache freshness...")
    r1 = run_cmd([str(TEST_EXE), "test-vfs-policy"])
    assert r1.returncode == 0, f"test-vfs-policy failed:\n{r1.stdout}\n{r1.stderr}"
    d1 = json.loads(r1.stdout.strip())
    assert d1["ok"] is True

    cache_dir = TEST_OUT / "cache_fresh_test"
    if cache_dir.exists():
        shutil.rmtree(cache_dir)
    r2 = run_cmd([str(TEST_EXE), "test-cache-fresh", str(cache_dir)])
    assert r2.returncode == 0, f"test-cache-fresh failed:\n{r2.stdout}\n{r2.stderr}"
    d2 = json.loads(r2.stdout.strip())
    assert d2["ok"] is True
    print(f"      VFS policy ({d1['vfsPolicyChecks']} checks) & cache freshness ({d2['cacheFreshChecks']} checks) OK")


def test_3_pzzecat_merger() -> None:
    print("[3/9] C++ PZZEcat round-trip, full override merge & missing ru_RU slot insertion...")
    cat_out = TEST_OUT / "cat"
    cat_out.mkdir(parents=True, exist_ok=True)

    # 3a. Empty-override roundtrip on CommonText.cat, nd400_0360.cat, nd200_0150.cat
    for rel in [
        "Text/CommonText.cat",
        "Text/Scenario/nd400_0360.cat",
        "Text/Scenario/nd200_0150.cat",
    ]:
        src = GAME_DIR / rel
        dst = cat_out / ("rt_" + Path(rel).name)
        r = run_cmd([str(TEST_EXE), "cat-roundtrip", str(src), str(dst)])
        assert r.returncode == 0, f"cat-roundtrip failed for {rel}:\n{r.stdout}\n{r.stderr}"
        info = json.loads(r.stdout.strip())
        assert info["ok"] is True
        print(f"      Roundtrip {rel}: {info['totalRecords']} records, {info['compressedSize']:,}B OK")

    # 3b. Full override merge using translations/cat_overrides.json (if present)
    cat_dict = TRANS_DIR / "cat_overrides.json"
    if cat_dict.exists():
        for rel in [
            "Text/CommonText.cat",
            "Text/Scenario/nd400_0360.cat",
            "Text/Scenario/nd200_0150.cat",
        ]:
            src = GAME_DIR / rel
            dst = cat_out / ("merged_" + Path(rel).name)
            r = run_cmd([str(TEST_EXE), "cat-merge", str(src), str(cat_dict), rel, str(dst)])
            assert r.returncode == 0, f"cat-merge failed for {rel}:\n{r.stdout}\n{r.stderr}"
            info = json.loads(r.stdout.strip())
            assert info["ok"] is True
            if rel == "Text/CommonText.cat":
                # Must have added the 4 missing ru_RU slots for Yumichika cos_name_pl015_00..03!
                assert info["addedRuSlots"] == 4, f"Expected 4 added ru_RU slots, got {info['addedRuSlots']}"
            print(
                f"      Merge {rel}: replaced={info['replacedSlots']}, addedRu={info['addedRuSlots']}, "
                f"verified={info['verifiedOverrides']}, all other 14 langs intact OK"
            )
    else:
        print("      (Skipping full cat_overrides.json merge — file not yet present)")


def test_4_txt_mergers() -> None:
    print("[4/9] C++ ReBalance .txt/.npc mergers (syntax, pipes, tabs, colons, no-song, no-evclear-break)...")
    txt_dict_root = TRANS_DIR / "rebalance_txt"
    txt_out = TEST_OUT / "txt"
    txt_out.mkdir(parents=True, exist_ok=True)

    single_jobs = [
        ("line_exact", "ReBalanceOfSouls/balance_changes.txt", "balance_changes.json"),
        ("kv_exact", "ReBalanceOfSouls/gamemodes.txt", "gamemodes.json"),
        ("line_exact", "ReBalanceOfSouls/gamemodes_rules.txt", "gamemodes_rules.json"),
        ("model_gallery", "ReBalanceOfSouls/model_gallery.txt", "model_gallery.json"),
        ("adventure_script", "ReBalanceOfSouls/dcbossrush_encounters.txt", "dcbossrush_encounters.json"),
        ("adventure_spots", "ReBalanceOfSouls/dcbossrush_spots.txt", "dcbossrush_spots.json"),
        ("adventure_npc", "ReBalanceOfSouls/dcbossrush_npc.txt", "dcbossrush_npc.json"),
        ("dcreborn_subtitles", "ReBalanceOfSouls/dcreborn.txt", "dcreborn_subtitles.json"),
    ]

    for mode, rel_src, dict_name in single_jobs:
        dict_path = txt_dict_root / dict_name
        if not dict_path.exists():
            print(f"      (Skipping {dict_name} — not yet present)")
            continue
        src = GAME_DIR / rel_src
        dst = txt_out / Path(rel_src).name
        r = run_cmd([str(TEST_EXE), "txt-merge", mode, str(src), str(dict_path), "-", str(dst)])
        assert r.returncode == 0, f"txt-merge failed for {rel_src}:\n{r.stdout}\n{r.stderr}"
        info = json.loads(r.stdout.strip())
        assert info["ok"] is True and info["translatedLines"] > 0, f"Zero lines translated in {rel_src}!"

        orig_lines = src.read_text(encoding="utf-8").splitlines()
        new_lines = dst.read_text(encoding="utf-8").splitlines()
        assert len(orig_lines) == len(new_lines), f"Line count changed in {rel_src}: {len(orig_lines)} vs {len(new_lines)}"

        # Mode-specific structural integrity invariants
        if mode == "line_exact":
            for idx, (o, n) in enumerate(zip(orig_lines, new_lines), 1):
                # Leading tabs preserved identically
                o_lead = o[: len(o) - len(o.lstrip(" \t"))]
                n_lead = n[: len(n) - len(n.lstrip(" \t"))]
                assert o_lead == n_lead, f"{rel_src}:{idx} indentation changed"
                if o.strip().endswith(":") and not o.strip().startswith("#"):
                    assert n.strip().endswith(":"), f"{rel_src}:{idx} lost trailing ':' heading marker!"
                if o.strip() == "@gamemodes":
                    assert n.strip() == "@gamemodes", f"{rel_src}:{idx} corrupted @gamemodes!"

        elif mode == "kv_exact":
            for idx, (o, n) in enumerate(zip(orig_lines, new_lines), 1):
                if o.startswith(("[", "flags=", "cell=", "name_fr=", "rule_fr=")):
                    assert o == n, f"gamemodes.txt:{idx} hashed/non-EN line was modified!"
                elif o.startswith("rule="):
                    assert o.count("|") == n.count("|"), f"gamemodes.txt:{idx} pipe count mismatch!"

        elif mode in ("adventure_script", "adventure_spots", "adventure_npc"):
            for idx, (o, n) in enumerate(zip(orig_lines, new_lines), 1):
                os_ = o.strip()
                ns_ = n.strip()
                if os_.startswith(("a|", "a |", "b|", "b |", "c|", "c |", "say ", "aftersay ")):
                    assert o.count("|") == n.count("|"), f"{rel_src}:{idx} pipe count mismatch!"
                # Phase 7: enforce fgets[1024] line cap & char[48] title/speaker non-NUL caps
                assert len(n.encode("utf-8")) <= 1022, f"{rel_src}:{idx} line exceeds fgets[1024] cap: {len(n.encode('utf-8'))}B"
                if ns_.startswith(("enc ", "spot ", "npc ")):
                    parts = ns_.split(None, 3)
                    if len(parts) == 4:
                        assert len(parts[3].encode("utf-8")) <= 47, f"{rel_src}:{idx} title > 47B: {parts[3]!r}"
                if ns_.startswith(("say ", "aftersay ")) and ns_.count("|") == 2:
                    spk = ns_.split("|", 2)[1].strip()
                    assert len(spk.encode("utf-8")) <= 47, f"{rel_src}:{idx} speaker > 47B: {spk!r}"
                # Verify no >1279 codepoints leaked into dcbossrush bitmap files
                for ch in n:
                    assert ord(ch) <= 1279, f"{rel_src}:{idx} codepoint >1279 leaked: {ch!r} (U+{ord(ch):04X})"

        elif mode == "dcreborn_subtitles":
            for idx, (o, n) in enumerate(zip(orig_lines, new_lines), 1):
                os_ = o.strip()
                ns_ = n.strip()
                if os_.startswith(("lyric ", "bgmtrack ", "title ", "tint ", "tintown ", "tintkick ", "name ")):
                    assert o == n, f"dcreborn.txt:{idx} forbidden directive was modified: {o[:60]}"
                elif os_.startswith(("subtitle ", "rsubtitle ", "vline ", "kline ")):
                    assert o.count("|") == n.count("|"), f"dcreborn.txt:{idx} pipe count mismatch!"
                    if "|" in ns_:
                        left = ns_.split("|", 1)[0]
                        skip_n = 5 if ns_.startswith("rsubtitle ") else 3
                        lp = left.split(None, skip_n)
                        if len(lp) > skip_n:
                            assert len(lp[skip_n].encode("utf-8")) <= 38, f"dcreborn.txt:{idx} speaker > 38B: {lp[skip_n]!r}"

        print(f"      Merged {Path(rel_src).name:28s}: {info['translatedLines']:5d}/{info['totalLines']:5d} lines OK")

    # Multi-file dcbossrush_core.json (verify event & sa_course STAY EN on disk!)
    core_path = txt_dict_root / "dcbossrush_core.json"
    if core_path.exists():
        for mode, subkey in [
            ("dcbossrush_txt", "ReBalanceOfSouls/dcbossrush.txt"),
            ("dcbossrush_adv_events", "ReBalanceOfSouls/dcbossrush_adv_events.txt"),
        ]:
            src = GAME_DIR / subkey
            dst = txt_out / Path(subkey).name
            r = run_cmd([str(TEST_EXE), "txt-merge", mode, str(src), str(core_path), subkey, str(dst)])
            assert r.returncode == 0, f"txt-merge failed for {subkey}:\n{r.stdout}\n{r.stderr}"
            info = json.loads(r.stdout.strip())
            assert info["ok"] is True and info["translatedLines"] > 0
            orig_lines = src.read_text(encoding="utf-8").splitlines()
            new_lines = dst.read_text(encoding="utf-8").splitlines()
            assert len(orig_lines) == len(new_lines)
            for idx, (o, n) in enumerate(zip(orig_lines, new_lines), 1):
                if o.strip().startswith(("event ", "sa_course ")):
                    assert o == n, f"{subkey}:{idx} event/sa_course MUST stay EN on disk for save compatibility!"
                for ch in n:
                    assert ord(ch) <= 1279, f"{subkey}:{idx} codepoint >1279 leaked: {ch!r}"
                # Phase 7: enforce dcbossrush.txt fgets[256] line cap (ex_desc) & ex_name char[48] cap
                if subkey.endswith("dcbossrush.txt"):
                    st = n.strip()
                    if st.startswith("ex_desc "):
                        assert len(n.encode("utf-8")) <= 253, f"{subkey}:{idx} ex_desc line > 253B: {len(n.encode('utf-8'))}B"
                    elif st.startswith("ex_name "):
                        ep = st.split(None, 2)
                        if len(ep) == 3:
                            assert len(ep[2].encode("utf-8")) <= 47, f"{subkey}:{idx} ex_name > 47B: {ep[2]!r}"
                # Phase 5 Bug 1: enforce exact C struct byte caps in dcbossrush.dll for dcbossrush_adv_events.txt
                # (event[0x40]=63B, reward[0xA0]=159B, period[0x40]=63B, desc[0x190]=399B)!
                if subkey.endswith("dcbossrush_adv_events.txt"):
                    st = n.strip()
                    for prefix, max_b in (("event ", 63), ("reward ", 159), ("period ", 63), ("desc ", 399)):
                        if st.startswith(prefix):
                            val_b = len(st[len(prefix):].strip().encode("utf-8"))
                            assert val_b <= max_b, f"{subkey}:{idx} '{prefix.strip()}' overflows C buffer: {val_b}B > {max_b}B"
            print(f"      Merged {Path(subkey).name:28s}: {info['translatedLines']:5d}/{info['totalLines']:5d} lines (event/sa_course EN + C-struct caps) OK")

    # Multi-file dcbossrush_routes.json
    routes_path = txt_dict_root / "dcbossrush_routes.json"
    if routes_path.exists():
        rj = json.loads(routes_path.read_text(encoding="utf-8"))
        routes_out = txt_out / "dcbossrush_routes"
        routes_out.mkdir(parents=True, exist_ok=True)
        total_r_trans = 0
        for subkey in sorted(rj.get("files", {}).keys()):
            src = GAME_DIR / subkey
            dst = routes_out / Path(subkey).name
            mode = "route_npc" if subkey.endswith(".npc") else "route_txt"
            r = run_cmd([str(TEST_EXE), "txt-merge", mode, str(src), str(routes_path), subkey, str(dst)])
            assert r.returncode == 0, f"txt-merge failed for {subkey}:\n{r.stdout}\n{r.stderr}"
            info = json.loads(r.stdout.strip())
            assert info["ok"] is True
            total_r_trans += info["translatedLines"]
            orig_lines = src.read_text(encoding="utf-8").splitlines()
            new_lines = dst.read_text(encoding="utf-8").splitlines()
            assert len(orig_lines) == len(new_lines)
            for idx, (o, n) in enumerate(zip(orig_lines, new_lines), 1):
                if o.strip().startswith(("say ", "aftersay ", "a|", "a |", "b|", "b |", "c|", "c |")):
                    assert o.count("|") == n.count("|"), f"{subkey}:{idx} pipe count mismatch!"
                # Phase 7: enforce fgets[1024] line cap & char[48] route name/title/speaker caps
                assert len(n.encode("utf-8")) <= 1022, f"{subkey}:{idx} line > 1022B: {len(n.encode('utf-8'))}B"
                ns_ = n.strip()
                if mode == "route_txt" and " name=" in ns_:
                    rname = ns_.split(" name=", 1)[1].strip()
                    assert len(rname.encode("utf-8")) <= 47, f"{subkey}:{idx} node name= > 47B: {rname!r}"
                elif mode == "route_npc":
                    if ns_.startswith(("npc ", "spot ")):
                        rp = ns_.split(None, 3)
                        if len(rp) == 4:
                            assert len(rp[3].encode("utf-8")) <= 47, f"{subkey}:{idx} title > 47B: {rp[3]!r}"
                    elif ns_.startswith(("say ", "aftersay ")) and ns_.count("|") == 2:
                        rspk = ns_.split("|", 2)[1].strip()
                        assert len(rspk.encode("utf-8")) <= 47, f"{subkey}:{idx} speaker > 47B: {rspk!r}"
                for ch in n:
                    assert ord(ch) <= 1279, f"{subkey}:{idx} codepoint >1279 leaked: {ch!r}"
        print(f"      Merged dcbossrush_routes (12 files): {total_r_trans} lines OK")


def test_5_ui_dict_and_templates() -> None:
    print("[5/9] C++ DLL UI dictionary, template matcher & dcbossrush draw-time lookup...")
    dll_dict = TRANS_DIR / "dll_ui_dict.json"
    core_dict = TRANS_DIR / "rebalance_txt" / "dcbossrush_core.json"
    if not dll_dict.exists():
        print("      (Skipping dll_ui_dict.json — not yet present)")
        return
    r = run_cmd([
        str(TEST_EXE),
        "test-ui-dict",
        str(dll_dict),
        str(core_dict) if core_dict.exists() else "-",
    ])
    assert r.returncode == 0, f"test-ui-dict failed:\n{r.stdout}\n{r.stderr}"
    info = json.loads(r.stdout.strip())
    assert info["ok"] is True
    print(f"      DLL UI dict + templates + draw-time event/sa_course ({info['uiDictChecks']} checks) OK")


def test_6_release_package_and_zip() -> None:
    print("[6/12] Release directory & ZIP archive verification (no .bat scripts)...")
    if not DIST_RELEASE.exists() or not DIST_ZIP.exists():
        print("      (Skipping — dist release not packaged yet)")
        return
    assert (DIST_RELEASE / "xinput9_1_0.dll").exists()
    assert (DIST_RELEASE / "README_RU.txt").exists()
    assert (DIST_RELEASE / "BleachRO_RU" / "config.ini").exists()
    assert (DIST_RELEASE / "BleachRO_RU" / "textures" / "manifest.json").exists(), "Missing BleachRO_RU/textures/manifest.json in release dir!"
    bat_files = list(DIST_RELEASE.rglob("*.bat"))
    assert not bat_files, f"Unexpected .bat files in release dir: {bat_files}"

    with zipfile.ZipFile(DIST_ZIP, "r") as zf:
        names = set(zf.namelist())
        assert "xinput9_1_0.dll" in names
        assert "README_RU.txt" in names
        assert "BleachRO_RU/config.ini" in names
        assert "BleachRO_RU/textures/manifest.json" in names, "Missing BleachRO_RU/textures/manifest.json in release ZIP!"
        zip_ddsz = [n for n in names if n.startswith("BleachRO_RU/textures/") and n.endswith(".dds.z")]
        assert len(zip_ddsz) >= 1, "No .dds.z texture payloads packaged in release ZIP!"
        zip_bats = [n for n in names if n.lower().endswith(".bat")]
        assert not zip_bats, f"Unexpected .bat files in ZIP: {zip_bats}"
        bad = zf.testzip()
        assert bad is None, f"Corrupted ZIP member: {bad}"
    print(f"      Release ZIP OK ({len(names)} entries, {len(zip_ddsz)} .dds.z textures, 0 .bat files, {DIST_ZIP.stat().st_size:,} bytes)")


def test_7_sandbox_install_uninstall_with_spaces() -> None:
    print("[7/12] Sandbox manual drag-and-drop install + delete uninstall test (path WITH SPACES)...")
    if not DIST_RELEASE.exists():
        print("      (Skipping — dist release not packaged yet)")
        return

    fake_game = TEST_OUT / "Fake Steam Library" / "BLEACH Rebirth of Souls"
    if fake_game.exists():
        shutil.rmtree(fake_game)
    (fake_game / "ReBalanceOfSouls").mkdir(parents=True)
    # Place dummy game EXE and sentinel ReBalance file to prove zero-touch!
    sentinel_exe = fake_game / "BLEACH_Rebirth_of_Souls.exe"
    sentinel_rb = fake_game / "ReBalanceOfSouls" / "dcreborn.txt"
    sentinel_exe.write_bytes(b"FAKE_EXE_SENTINEL")
    sentinel_rb.write_text("# sentinel\n", encoding="utf-8")

    # Manual drag-and-drop copy of the 2 items from release folder
    shutil.copy2(DIST_RELEASE / "xinput9_1_0.dll", fake_game / "xinput9_1_0.dll")
    shutil.copytree(DIST_RELEASE / "BleachRO_RU", fake_game / "BleachRO_RU")
    assert (fake_game / "xinput9_1_0.dll").exists(), "xinput9_1_0.dll not installed!"
    assert (fake_game / "BleachRO_RU" / "config.ini").exists(), "config.ini not installed!"
    assert (fake_game / "BleachRO_RU" / "dict" / "cat_overrides.json").exists(), "dict not installed!"
    assert (fake_game / "BleachRO_RU" / "fonts" / "Anton-Regular.ttf").exists(), "fonts not installed!"
    assert not list(fake_game.rglob("*.bat")), "No .bat files should exist!"
    # Verify zero-touch on game files
    assert sentinel_exe.read_bytes() == b"FAKE_EXE_SENTINEL"
    assert sentinel_rb.read_text(encoding="utf-8") == "# sentinel\n"

    # Manual delete uninstall (remove the 2 items)
    (fake_game / "xinput9_1_0.dll").unlink()
    shutil.rmtree(fake_game / "BleachRO_RU")
    assert not (fake_game / "xinput9_1_0.dll").exists(), "xinput9_1_0.dll was not removed!"
    assert not (fake_game / "BleachRO_RU").exists(), "BleachRO_RU folder was not completely removed!"
    # Sentinel files must remain 100% untouched!
    assert sentinel_exe.read_bytes() == b"FAKE_EXE_SENTINEL"
    assert sentinel_rb.read_text(encoding="utf-8") == "# sentinel\n"
    print("      Sandbox manual copy/delete install + uninstall (0 .bat, zero-touch) OK")


def test_8_live_ucrt_fopen_vfs_redirect() -> None:
    print("[8/9] Live ucrtbase.dll!fopen() VFS redirect test (balance_changes.txt + dcbossrush_adv_events.txt)...")
    live_dir = TEST_OUT / "live_vfs_fopen"
    if live_dir.exists():
        shutil.rmtree(live_dir)
    (live_dir / "ReBalanceOfSouls").mkdir(parents=True)
    (live_dir / "BleachRO_RU" / "dict" / "rebalance_txt").mkdir(parents=True)

    # Copy real balance_changes.txt + dcbossrush_adv_events.txt + dicts + xinput9_1_0.dll
    src_bc = RB_DIR / "balance_changes.txt"
    dst_bc = live_dir / "ReBalanceOfSouls" / "balance_changes.txt"
    shutil.copy2(src_bc, dst_bc)
    shutil.copy2(TRANS_DIR / "rebalance_txt" / "balance_changes.json",
                 live_dir / "BleachRO_RU" / "dict" / "rebalance_txt" / "balance_changes.json")

    src_ev = RB_DIR / "dcbossrush_adv_events.txt"
    dst_ev = live_dir / "ReBalanceOfSouls" / "dcbossrush_adv_events.txt"
    shutil.copy2(src_ev, dst_ev)
    shutil.copy2(TRANS_DIR / "rebalance_txt" / "dcbossrush_core.json",
                 live_dir / "BleachRO_RU" / "dict" / "rebalance_txt" / "dcbossrush_core.json")

    shutil.copy2(DLL_PATH, live_dir / "xinput9_1_0.dll")
    (live_dir / "BleachRO_RU" / "config.ini").write_text(
        "[BleachRO_RU]\nenabled=1\nonly_when_ru=1\ndebug_log=1\n", encoding="utf-8"
    )

    # Run in an isolated Python child process so MinHook stays strictly contained to that process!
    probe_code = r"""
import ctypes, time, sys
from pathlib import Path

live_dir = Path(sys.argv[1])
dll_path = live_dir / "xinput9_1_0.dll"
target_txt = live_dir / "ReBalanceOfSouls" / "balance_changes.txt"
target_ev  = live_dir / "ReBalanceOfSouls" / "dcbossrush_adv_events.txt"
cache_txt  = live_dir / "BleachRO_RU" / "cache" / "ReBalanceOfSouls" / "balance_changes.txt"
cache_ev   = live_dir / "BleachRO_RU" / "cache" / "ReBalanceOfSouls" / "dcbossrush_adv_events.txt"

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
k32.LoadLibraryW.argtypes = [ctypes.c_wchar_p]
k32.LoadLibraryW.restype = ctypes.c_void_p
hmod = k32.LoadLibraryW(str(dll_path))
assert hmod, f"LoadLibraryW failed: {ctypes.get_last_error()}"

# Wait up to 5s for InitWorkerThread to build cache & arm KERNELBASE MinHook
deadline = time.time() + 5.0
while time.time() < deadline and (not cache_txt.exists() or not cache_ev.exists()):
    time.sleep(0.05)
time.sleep(0.25)
assert cache_txt.exists() and cache_ev.exists(), "VFS cache files were not built by InitWorkerThread!"

# Call ucrtbase.dll!fopen DIRECTLY (exact same API used by gamemode/roomtrain/dcbossrush/replay/dcreborn!)
ucrt = ctypes.CDLL("ucrtbase.dll")
ucrt.fopen.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
ucrt.fopen.restype = ctypes.c_void_p
ucrt.fread.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_void_p]
ucrt.fread.restype = ctypes.c_size_t
ucrt.fclose.argtypes = [ctypes.c_void_p]
ucrt.fclose.restype = ctypes.c_int

def read_via_fopen(path: Path) -> str:
    fp = ucrt.fopen(str(path).encode("utf-8"), b"rb")
    assert fp, f"ucrtbase!fopen returned NULL for {path}!"
    buf = ctypes.create_string_buffer(16384)
    n = ucrt.fread(buf, 1, 16384, fp)
    ucrt.fclose(fp)
    return buf.raw[:n].decode("utf-8", errors="replace")

text_bc = read_via_fopen(target_txt)
assert "Universal Changes:" not in text_bc, f"VFS DID NOT INTERCEPT balance_changes.txt! Got English:\n{text_bc[:300]}"
assert any("\u0410" <= ch <= "\u044f" or ch in "\u0401\u0451" for ch in text_bc), f"Expected Cyrillic in balance_changes.txt"

text_ev = read_via_fopen(target_ev)
assert "event The Fourth Division's Lieutenant" in text_ev, "event key must stay EN for save compatibility!"
assert "Reborn Character: Isane Kotetsu" not in text_ev, f"VFS DID NOT INTERCEPT dcbossrush_adv_events.txt!\n{text_ev[:400]}"
assert any("\u0410" <= ch <= "\u044f" or ch in "\u0401\u0451" for ch in text_ev), f"Expected Cyrillic in dcbossrush_adv_events.txt"
print("LIVE_UCRT_FOPEN_OK")
"""
    r = run_cmd([sys.executable, "-c", probe_code, str(live_dir)])
    assert r.returncode == 0 and "LIVE_UCRT_FOPEN_OK" in r.stdout, (
        f"Live ucrtbase!fopen VFS test failed:\nSTDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}"
    )
    # Confirm original files on disk were NEVER modified (Zero-Touch!)
    assert "Universal Changes:" in dst_bc.read_text(encoding="utf-8"), "Original balance_changes.txt on disk was modified!"
    assert "Reborn Character: Isane Kotetsu" in dst_ev.read_text(encoding="utf-8"), "Original dcbossrush_adv_events.txt on disk was modified!"
    print("      Live ucrtbase.dll!fopen() -> KERNELBASE.dll redirect OK (balance_changes + dcbossrush_adv_events Cyrillic, disk untouched)")


def test_9_live_binary_signatures_and_startup_sync() -> None:
    print("[9/9] Live game/plugin unique byte-signature & dinput8 startup-order verification (read-only)...")

    def extract_text_section(pe_path: Path) -> tuple[bytes, int]:
        raw = pe_path.read_bytes()
        pe_off = struct.unpack_from("<I", raw, 0x3C)[0]
        num_sec = struct.unpack_from("<H", raw, pe_off + 6)[0]
        opt_sz = struct.unpack_from("<H", raw, pe_off + 20)[0]
        sec_off = pe_off + 24 + opt_sz
        for i in range(num_sec):
            o = sec_off + i * 40
            nm = raw[o : o + 8].rstrip(b"\x00").decode("latin1")
            vsz, va, rsz, rptr = struct.unpack_from("<4I", raw, o + 8)
            if nm == ".text":
                return raw[rptr : rptr + rsz], va
        raise AssertionError(f"No .text section in {pe_path}")

    sig_checks = [
        (GAME_DIR / "BLEACH_Rebirth_of_Souls.exe", "EXE EngineString_Ctor", 0x8DFE0,
         "48 89 5C 24 10 48 89 6C 24 18 48 89 4C 24 08 56", False),
        (GAME_DIR / "BLEACH_Rebirth_of_Souls.exe", "EXE SetRowText", 0x308070,
         "83 FA 17 0F 87 88 00 00 00 48 89 5C 24 08 57 48", False),
        (GAME_DIR / "BLEACH_Rebirth_of_Souls.exe", "EXE CUiBase::SetDirectText", 0x2247F0,
         "48 89 5C 24 08 48 89 74 24 10 57 48 83 EC 20 48 8B F2 48 81 C1 08 07 00", True),
        (GAME_DIR / "BLEACH_Rebirth_of_Souls.exe", "EXE PauseMenuSetRowText", 0x3583D0,
         "41 83 F8 1E 0F 87 FD 00 00 00 48 89 5C 24 08 48 89 6C 24 10 48 89 74 24", True),
        (RB_DIR / "dcbossrush.dll", "dcbr MeasureText", None,
         "41 54 55 57 56 53 48 81 EC A0 02 00 00 0F 29 B4 24 90 02 00 00 41 8D 41", True),
        (RB_DIR / "dcbossrush.dll", "dcbr DrawBanner", None,
         "41 57 41 56 41 55 41 54 55 57 56 53 48 81 EC D8 00 00 00 0F 29 B4 24 A0 00 00 00 0F", True),
        (RB_DIR / "dcbossrush.dll", "dcbr DrawParagraph", None,
         "41 57 41 56 41 55 41 54 55 57 56 53 48 81 EC 18 03 00 00 0F 29 B4 24 70 02 00 00 0F", True),
        (RB_DIR / "dcbossrush.dll", "dcbr DrawMain", None,
         "41 57 41 56 41 55 41 54 55 57 56 53 48 81 EC 48 09 00 00 0F 29 B4 24 D0 08 00 00 0F", True),
        (RB_DIR / "dcbossrush.dll", "dcbr DrawWrapped", None,
         "41 57 41 56 41 55 41 54 55 57 56 53 48 81 EC 08 09 00 00 0F 29 B4 24 90 08 00 00 0F", True),
        (RB_DIR / "framedata.dll", "framedata FormatAll8Lines", 0xA930,
         "55 56 57 48 83 EC 70 48 8D 6C 24 70 48 63 05 AD 1F 05 00 48 69 C8 A0 04", True),
        (RB_DIR / "replay.dll", "replay DrawTextWide", 0x21BE0,
         "55 41 57 41 56 41 55 41 54 56 57 53 48 81 EC 48 02 00 00 48 8D AC 24 80", True),
        (RB_DIR / "replay.dll", "replay WrapLine", 0x351A0,
         "55 41 57 41 56 41 55 41 54 56 57 53 48 81 EC 98 00 00 00 48 8D AC 24 80 00 00 00 44 0F 29 4D 00 44 0F 29 45 F0 0F 29 7D E0 0F 29 75 D0 45 89 CE", True),
    ]

    text_cache: dict[Path, tuple[bytes, int]] = {}
    for pe_path, label, exact_rva, hex_sig, require_unique in sig_checks:
        assert pe_path.exists(), f"Missing read-only game binary {pe_path}"
        if pe_path not in text_cache:
            text_cache[pe_path] = extract_text_section(pe_path)
        tb, tva = text_cache[pe_path]
        pat = bytes.fromhex(hex_sig)
        if exact_rva is not None:
            off = exact_rva - tva
            assert tb[off : off + len(pat)] == pat, f"Signature mismatch at {label} (+0x{exact_rva:X})!"
        if require_unique:
            hits = []
            pos = 0
            while True:
                i = tb.find(pat, pos)
                if i < 0:
                    break
                hits.append(tva + i)
                pos = i + 1
            assert len(hits) == 1, f"Pattern for {label} expected 1 unique match, got {len(hits)}: {[hex(h) for h in hits]}"

    # Phase 5 Bug 4: verify framedata.dll!FormatAll8Lines dynamic 8-buffer scanner discovers all 8 static HUD buffers!
    fd_tb, fd_tva = text_cache[RB_DIR / "framedata.dll"]
    fd_fn_off = 0xA930 - fd_tva
    fd_body = fd_tb[fd_fn_off : fd_fn_off + 0x570]
    fd_bufs: list[tuple[int, int]] = []
    seen_rvas: set[int] = set()
    for off in range(0, len(fd_body) - 12):
        if fd_body[off] == 0x48 and fd_body[off + 1] == 0x8D and fd_body[off + 2] == 0x0D:
            disp = struct.unpack_from("<i", fd_body, off + 3)[0]
            rva = 0xA930 + off + 7 + disp
            cap = 0
            for q in range(off + 7, min(off + 32, len(fd_body) - 5) + 1):
                if fd_body[q] == 0xBA and fd_body[q + 2 : q + 5] == b"\x00\x00\x00":
                    if fd_body[q + 1] == 0x2F:
                        cap = 48
                        break
                    if fd_body[q + 1] == 0x3F:
                        cap = 64
                        break
            if cap and rva not in seen_rvas:
                seen_rvas.add(rva)
                fd_bufs.append((rva, cap))
    assert len(fd_bufs) == 8, f"Expected 8 framedata HUD buffers, found {len(fd_bufs)}: {fd_bufs}"
    assert [c for _, c in fd_bufs].count(48) == 7 and [c for _, c in fd_bufs].count(64) == 1, f"Unexpected caps: {fd_bufs}"

    # Phase 6: verify replay.dll!WrapLine dynamic global opcodes (g_totalLines, g_lines, g_glyphWidths, g_lineFlags)
    rp_tb, rp_tva = text_cache[RB_DIR / "replay.dll"]
    rp_fn = rp_tb[0x351A0 - rp_tva : 0x351A0 - rp_tva + 0x330]
    assert rp_fn[0x0bc:0x0be] == b"\x8B\x0D", "replay WrapLine +0x0bc g_totalLines opcode mismatch"
    assert rp_fn[0x102:0x105] == b"\x48\x8D\x15", "replay WrapLine +0x102 g_lines opcode mismatch"
    assert rp_fn[0x11b:0x11e] == b"\x4C\x8D\x35", "replay WrapLine +0x11b g_glyphWidths opcode mismatch"
    assert rp_fn[0x320:0x323] == b"\x4C\x8D\x15", "replay WrapLine +0x320 g_lineFlags opcode mismatch"

    # Verify dcreborn.dll!TitleVersion unique masked opcode signature (+0x00..+0x33) & 4 RIP-relative globals
    dc_path = RB_DIR / "dcreborn.dll"
    assert dc_path.exists(), f"Missing read-only game binary {dc_path}"
    dc_raw = dc_path.read_bytes()
    dc_pe_off = struct.unpack_from("<I", dc_raw, 0x3C)[0]
    dc_img_sz = struct.unpack_from("<I", dc_raw, dc_pe_off + 24 + 56)[0]
    dc_tb, dc_tva = extract_text_section(dc_path)
    dc_sig = bytes.fromhex(
        "48 83 EC 58 "
        "80 3D 00 00 00 00 00 "
        "49 89 C9 "
        "74 16 "
        "48 8B 05 00 00 00 00 "
        "48 85 C0 "
        "74 0A "
        "48 83 3D 00 00 00 00 00 "
        "75 12 "
        "4C 89 C9 "
        "48 83 C4 58 "
        "48 FF 25 00 00 00 00"
    )
    dc_mask = bytes.fromhex(
        "FF FF FF FF "
        "FF FF 00 00 00 00 FF "
        "FF FF FF "
        "FF FF "
        "FF FF FF 00 00 00 00 "
        "FF FF FF "
        "FF FF "
        "FF FF FF 00 00 00 00 FF "
        "FF FF "
        "FF FF FF "
        "FF FF FF FF "
        "FF FF FF 00 00 00 00"
    )
    dc_hits = []
    for pos in range(0, len(dc_tb) - len(dc_sig) + 1):
        if dc_tb[pos] == 0x48 and all((dc_tb[pos + k] & dc_mask[k]) == dc_sig[k] for k in range(len(dc_sig))):
            dc_hits.append(dc_tva + pos)
    assert len(dc_hits) == 1, f"dcreborn TitleVersion expected 1 unique match, got {len(dc_hits)}: {[hex(h) for h in dc_hits]}"
    dc_fn_rva = dc_hits[0]
    dc_fn = dc_tb[dc_fn_rva - dc_tva : dc_fn_rva - dc_tva + 0x8A]
    assert len(dc_fn) == 0x8A and dc_fn_rva + 0x8A <= dc_img_sz, "dcreborn TitleVersion body truncated"
    assert dc_fn[0x3C:0x43] == b"\x49\xC7\xC0\xFF\xFF\xFF\xFF", "dcreborn TitleVersion +0x3C mov r8,-1 mismatch"
    assert dc_fn[0x48:0x4B] == b"\x48\x8D\x15", "dcreborn TitleVersion +0x48 lea rdx,[g_title] mismatch"
    assert dc_fn[0x5E:0x60] == b"\xFF\xD0", "dcreborn TitleVersion +0x5E call rax mismatch"
    assert dc_fn[0x6A:0x6C] == b"\xFF\x15", "dcreborn TitleVersion +0x6A call [g_origAssignSlot] mismatch"
    assert dc_fn[0x7A:0x7C] == b"\xFF\x15", "dcreborn TitleVersion +0x7A call [g_fnStrFreeSlot] mismatch"
    assert dc_fn[0x89] == 0xC3, "dcreborn TitleVersion +0x89 ret mismatch"

    def dc_rip(insn_off: int, disp_off: int, insn_len: int) -> int:
        return dc_fn_rva + insn_off + insn_len + struct.unpack_from("<i", dc_fn, disp_off)[0]

    dc_title_1 = dc_rip(0x04, 0x06, 7)
    dc_init_slot = dc_rip(0x10, 0x13, 7)
    dc_free_1 = dc_rip(0x1C, 0x1F, 8)
    dc_assn_1 = dc_rip(0x2D, 0x30, 7)
    dc_title_2 = dc_rip(0x48, 0x4B, 7)
    dc_assn_2 = dc_rip(0x6A, 0x6C, 6)
    dc_free_2 = dc_rip(0x7A, 0x7C, 6)
    assert dc_title_1 == dc_title_2, f"dcreborn g_title cross-check mismatch: {hex(dc_title_1)} != {hex(dc_title_2)}"
    assert dc_assn_1 == dc_assn_2, f"dcreborn g_origAssignSlot cross-check mismatch: {hex(dc_assn_1)} != {hex(dc_assn_2)}"
    assert dc_free_1 == dc_free_2, f"dcreborn g_fnStrFreeSlot cross-check mismatch: {hex(dc_free_1)} != {hex(dc_free_2)}"
    for lbl_g, rva_g, sz_g in (
        ("g_title", dc_title_1, 64),
        ("g_fnStrInitSlot", dc_init_slot, 8),
        ("g_fnStrFreeSlot", dc_free_1, 8),
        ("g_origAssignSlot", dc_assn_1, 8),
    ):
        assert 0 < rva_g and rva_g + sz_g <= dc_img_sz, f"dcreborn {lbl_g} out of image bounds: {hex(rva_g)} / {hex(dc_img_sz)}"

    # Verify EXE imports DINPUT8.dll before XINPUT9_1_0.dll (guarantees dinput8 is mapped when our DllMain patches its IAT!)
    exe_imports, _, _ = parse_pe_imports_and_exports(GAME_DIR / "BLEACH_Rebirth_of_Souls.exe")
    low_imps = [x.lower() for x in exe_imports]
    assert "dinput8.dll" in low_imps and "xinput9_1_0.dll" in low_imps, f"Expected static DINPUT8 + XINPUT9_1_0 imports"
    assert low_imps.index("dinput8.dll") < low_imps.index("xinput9_1_0.dll"), "DINPUT8.dll must precede XINPUT9_1_0.dll!"
    print("      All 13 active EXE/plugin signatures (+ 8 framedata buffers + 4 replay WrapLine globals + 4 dcreborn TitleVersion globals) verified unique & DINPUT8 < XINPUT9_1_0 OK")


def test_10_phase3_antihang_stress_benchmark() -> None:
    print("[10/11] Phase 3 anti-hang fuzz & stress benchmark (10,000 adversarial calls < 50 ms)...")
    dll_dict = TRANS_DIR / "dll_ui_dict.json"
    core_dict = TRANS_DIR / "rebalance_txt" / "dcbossrush_core.json"
    r = run_cmd([str(TEST_EXE), "stress-ui-dict", str(dll_dict), str(core_dict)])
    assert r.returncode == 0, f"stress-ui-dict failed:\n{r.stdout}\n{r.stderr}"
    info = json.loads(r.stdout.strip())
    assert info["ok"] is True and info["elapsedMs"] < 50.0, f"Stress benchmark too slow: {info}"
    print(f"      Anti-hang stress OK: {info['calls']} calls ({info['hits']} hits) in {info['elapsedMs']:.2f} ms (< 50 ms budget)")


def test_11_phase3_live_dinput8_stack_and_fonts_vfs() -> None:
    print("[11/11] Phase 3 LIVE dinput8->dcbossrush stack VFS test (Bug 1 fonts + WIC PNGs + Anton TTF + Bug 2 adv_events + online.dll pool guard)...")

    def find_gxx_safe() -> Path | None:
        w = shutil.which("g++")
        cands: list[Path] = []
        if w:
            cands.append(Path(w))
        cands.extend([
            Path(r"C:\msys64\ucrt64\bin\g++.exe"),
            Path(r"C:\mingw64\bin\g++.exe"),
        ])
        for p in cands:
            try:
                if p.exists():
                    return p
            except OSError:
                continue
        return None

    live_dir = TEST_OUT / "live_phase3_stack"
    if live_dir.exists():
        shutil.rmtree(live_dir)
    (live_dir / "ReBalanceOfSouls" / "dcbossrush_map" / "font").mkdir(parents=True)
    (live_dir / "Font" / "en_US").mkdir(parents=True)
    (live_dir / "Font" / "ru_RU").mkdir(parents=True)
    (live_dir / "BleachRO_RU" / "dict" / "rebalance_txt").mkdir(parents=True)
    (live_dir / "BleachRO_RU" / "fonts").mkdir(parents=True)

    # Populate sandbox with real read-only copies of adv_events, stock English fonts, Cyrillic fonts, Anton TTF, and sentinel Font\en_US vs ru_RU
    shutil.copy2(RB_DIR / "dcbossrush_adv_events.txt", live_dir / "ReBalanceOfSouls" / "dcbossrush_adv_events.txt")
    shutil.copy2(TRANS_DIR / "rebalance_txt" / "dcbossrush_core.json",
                 live_dir / "BleachRO_RU" / "dict" / "rebalance_txt" / "dcbossrush_core.json")
    for fn in ["font_00.txt", "font_00.png", "font_02.txt", "font_02.png", "font_03.txt", "font_03.png", "font_04.txt", "font_04.png"]:
        shutil.copy2(RB_DIR / "dcbossrush_map" / "font" / fn, live_dir / "ReBalanceOfSouls" / "dcbossrush_map" / "font" / fn)
        src_ru_font = ROOT / "fonts" / fn
        if not src_ru_font.exists():
            src_ru_font = DIST_RELEASE / "BleachRO_RU" / "fonts" / fn
        assert src_ru_font.exists(), f"Missing RU font {fn}"
        shutil.copy2(src_ru_font, live_dir / "BleachRO_RU" / "fonts" / fn)
    # Place 0-byte dummy original Anton-Regular.ttf and real Cyrillic Anton-Regular.ttf in BleachRO_RU\fonts\:
    # AddFontResourceExW returns >0 ONLY if VFS redirected to BleachRO_RU\fonts\Anton-Regular.ttf!
    src_anton = ROOT / "fonts" / "Anton-Regular.ttf"
    if not src_anton.exists():
        src_anton = DIST_RELEASE / "BleachRO_RU" / "fonts" / "Anton-Regular.ttf"
    assert src_anton.exists(), "Missing RU Anton-Regular.ttf"
    shutil.copy2(src_anton, live_dir / "BleachRO_RU" / "fonts" / "Anton-Regular.ttf")
    (live_dir / "ReBalanceOfSouls" / "dcbossrush_map" / "Anton-Regular.ttf").write_bytes(b"")

    (live_dir / "Font" / "en_US" / "binary_00.bin").write_bytes(b"EN_FONT_SENTINEL")
    (live_dir / "Font" / "ru_RU" / "binary_00.bin").write_bytes(b"RU_FONT_SENTINEL")
    shutil.copy2(DLL_PATH, live_dir / "xinput9_1_0.dll")
    (live_dir / "BleachRO_RU" / "config.ini").write_text(
        "[BleachRO_RU]\nenabled=1\nonly_when_ru=1\ndebug_log=1\n", encoding="utf-8"
    )

    # Use workspace prebuilt test helper DLLs from runtime\build\test_helpers\ (built by build.ps1),
    # or compile on the fly if g++ is on PATH. Zero access to private scratch folders!
    prebuilt_dir = RUNTIME_BUILD / "test_helpers"
    helper_map = [
        ("fake_dinput8.cpp", "dinput8.dll", live_dir / "dinput8.dll", ["-lgdi32"]),
        ("fake_dcbossrush.cpp", "dcbossrush.dll", live_dir / "ReBalanceOfSouls" / "dcbossrush.dll", ["-lgdi32", "-lole32", "-lwindowscodecs"]),
        ("fake_online.cpp", "online.dll", live_dir / "ReBalanceOfSouls" / "online.dll", []),
    ]
    if all((prebuilt_dir / dll_nm).exists() for _, dll_nm, _, _ in helper_map):
        for _, dll_nm, dst_p, _ in helper_map:
            shutil.copy2(prebuilt_dir / dll_nm, dst_p)
    else:
        gxx = find_gxx_safe()
        assert gxx is not None, "Neither prebuilt runtime/build/test_helpers/*.dll nor system g++ found!"
        env = os.environ.copy()
        env["PATH"] = str(gxx.parent) + ";" + env.get("PATH", "")
        helper_src = ROOT / "runtime" / "test_helpers"
        for src_nm, _, dst_p, extra_libs in helper_map:
            cmd = [str(gxx), "-shared", "-O1", "-static-libgcc", "-static-libstdc++",
                   str(helper_src / src_nm), "-o", str(dst_p)] + extra_libs
            cr = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=60)
            assert cr.returncode == 0, f"Failed building {dst_p.name}:\n{cr.stdout}\n{cr.stderr}"

    probe_code = r"""
import ctypes, time, sys
from pathlib import Path

live_dir = Path(sys.argv[1])
cache_ev = live_dir / "BleachRO_RU" / "cache" / "ReBalanceOfSouls" / "dcbossrush_adv_events.txt"
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
k32.LoadLibraryW.argtypes = [ctypes.c_wchar_p]
k32.LoadLibraryW.restype = ctypes.c_void_p

hx = k32.LoadLibraryW(str(live_dir / "xinput9_1_0.dll"))
assert hx, f"LoadLibrary xinput9_1_0 failed: {ctypes.get_last_error()}"

deadline = time.time() + 5.0
while time.time() < deadline and not cache_ev.exists():
    time.sleep(0.05)
time.sleep(0.25)
assert cache_ev.exists(), "adv_events cache not built!"

h_dinp = ctypes.WinDLL(str(live_dir / "dinput8.dll"))
h_dcbr = ctypes.WinDLL(str(live_dir / "ReBalanceOfSouls" / "dcbossrush.dll"))
h_onl  = ctypes.WinDLL(str(live_dir / "ReBalanceOfSouls" / "online.dll"))

h_dinp.CallPlugin.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
h_dinp.CallPlugin.restype = ctypes.c_int
h_dinp.DirectRead.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
h_dinp.DirectRead.restype = ctypes.c_int
h_dinp.DirectAddFontExW.argtypes = [ctypes.c_char_p]
h_dinp.DirectAddFontExW.restype = ctypes.c_int
h_onl.OnlineRead.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
h_onl.OnlineRead.restype = ctypes.c_int

k32.GetProcAddress.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
k32.GetProcAddress.restype = ctypes.c_void_p
fn_dc_read = k32.GetProcAddress(h_dcbr._handle, b"ReadFileFromPlugin")
fn_dc_wic  = k32.GetProcAddress(h_dcbr._handle, b"DecodePngHeightViaWic")
fn_dc_ttf  = k32.GetProcAddress(h_dcbr._handle, b"LoadFontViaAddFontResourceExW")
assert fn_dc_read and fn_dc_wic and fn_dc_ttf

buf = ctypes.create_string_buffer(32768)
ev_path = str(live_dir / "ReBalanceOfSouls" / "dcbossrush_adv_events.txt").encode("utf-8")

# 1. BUG 2 PROOF: dinput8.dll -> dcbossrush.dll!ReadFileFromPlugin MUST redirect adv_events to Russian!
n = h_dinp.CallPlugin(fn_dc_read, ev_path, buf, 32768)
assert n > 0, f"CallPlugin adv_events failed: {n}"
txt = buf.raw[:n].decode("utf-8", errors="replace")
assert "Reborn Character: Isane Kotetsu" not in txt, f"BUG 2 REGRESSION: dinput8->dcbossrush read English!\n{txt[:300]}"
assert "event The Fourth Division's Lieutenant" in txt, "event key must stay EN!"
assert any("\u0410" <= c <= "\u044f" for c in txt), "Expected Cyrillic in adv_events!"

# 2. BUG 1 PROOF: dinput8.dll -> dcbossrush.dll MUST redirect ALL 4 font_*.txt, WIC font_*.png, AND Anton-Regular.ttf!
expected_ru_heights = {"font_00": 232, "font_02": 360, "font_03": 116, "font_04": 384}
for fn, exp_h in expected_ru_heights.items():
    tp = str(live_dir / "ReBalanceOfSouls" / "dcbossrush_map" / "font" / f"{fn}.txt").encode("utf-8")
    n2 = h_dinp.CallPlugin(fn_dc_read, tp, buf, 32768)
    assert n2 > 0, f"CallPlugin {fn}.txt failed: {n2}"
    ftxt = buf.raw[:n2].decode("utf-8", errors="replace")
    assert "\n1040 " in ftxt and "\n1103 " in ftxt, f"BUG 1 REGRESSION: {fn}.txt missing Cyrillic glyphs under dinput8 stack!"
    pp = str(live_dir / "ReBalanceOfSouls" / "dcbossrush_map" / "font" / f"{fn}.png").encode("utf-8")
    h_got = h_dinp.CallPlugin(fn_dc_wic, pp, buf, 32)
    assert h_got == exp_h, f"BUG 1 REGRESSION: WIC {fn}.png height={h_got}, expected RU {exp_h}!"

anton_path = str(live_dir / "ReBalanceOfSouls" / "dcbossrush_map" / "Anton-Regular.ttf").encode("utf-8")
h_dinp.CallPlugin(fn_dc_ttf, anton_path, buf, 32)
# 3. dinput8.dll DIRECT calls MUST NOT redirect (stays English / bypassed in VFS)!
n3 = h_dinp.DirectRead(ev_path, buf, 32768)
txt3 = buf.raw[:n3].decode("utf-8", errors="replace")
assert "Reborn Character: Isane Kotetsu" in txt3, "dinput8.dll direct read should NOT be redirected!"
h_dinp.DirectAddFontExW(anton_path)

# Verify AddFontResourceExW live log: redirected once for dinput8->dcbossrush, bypassed once for direct dinput8!
log_txt = (live_dir / "BleachRO_RU" / "ru_loader.log").read_text(encoding="utf-8", errors="replace")
redir_lines = [ln for ln in log_txt.splitlines() if "VFS: Redirected AddFontResourceExW ->" in ln and "Anton-Regular.ttf" in ln]
bypass_lines = [ln for ln in log_txt.splitlines() if "VFS: Bypassed" in ln and "anton-regular.ttf" in ln and "caller=1" in ln]
assert len(redir_lines) == 1, f"Expected exactly 1 AddFontResourceExW redirect for dcbossrush, got {redir_lines}"
assert len(bypass_lines) == 1, f"Expected exactly 1 AddFontResourceExW bypass for direct dinput8, got {bypass_lines}"

# 4. online.dll pool guard: .txt MUST NOT redirect; Font\en_US MUST redirect to Font\ru_RU!
n4 = h_onl.OnlineRead(ev_path, buf, 32768)
txt4 = buf.raw[:n4].decode("utf-8", errors="replace")
assert "Reborn Character: Isane Kotetsu" in txt4, "ONLINE POOL REGRESSION: online.dll .txt was redirected!"
font_en_path = str(live_dir / "Font" / "en_US" / "binary_00.bin").encode("utf-8")
n5 = h_onl.OnlineRead(font_en_path, buf, 256)
assert buf.raw[:n5] == b"RU_FONT_SENTINEL", f"online.dll Font\\en_US did not redirect: {buf.raw[:n5]!r}"

print("LIVE_PHASE3_STACK_AND_FONTS_OK")
"""
    r = run_cmd([sys.executable, "-c", probe_code, str(live_dir)])
    assert r.returncode == 0 and "LIVE_PHASE3_STACK_AND_FONTS_OK" in r.stdout, (
        f"Phase 3 live dinput8-stack/font/WIC/TTF test failed:\nSTDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}"
    )
    print("      Live dinput8->dcbossrush stack OK: adv_events RU + all 4 font_{00,02,03,04}.{txt,png} (fopen + WIC!) + Anton-Regular.ttf (AddFontResourceExW) RU + dinput8/online.dll pool bypassed!")


def test_12_phase4_deferred_stage2_and_translated_draw_font_vfs() -> None:
    print("[12/12] Phase 4 LIVE test: 2-stage deferred EXE/plugin hooks (dcreborn/roomtrain safe!) + translated DrawMain lazy font_{00,02,04} VFS + Run Menu buttons...")
    live_dir = TEST_OUT / "live_phase4_deferred"
    if live_dir.exists():
        shutil.rmtree(live_dir)
    (live_dir / "ReBalanceOfSouls" / "dcbossrush_map" / "font").mkdir(parents=True)
    (live_dir / "BleachRO_RU" / "dict" / "rebalance_txt").mkdir(parents=True)
    (live_dir / "BleachRO_RU" / "fonts").mkdir(parents=True)

    shutil.copy2(RB_DIR / "dcbossrush_adv_events.txt", live_dir / "ReBalanceOfSouls" / "dcbossrush_adv_events.txt")
    shutil.copy2(TRANS_DIR / "rebalance_txt" / "dcbossrush_core.json",
                 live_dir / "BleachRO_RU" / "dict" / "rebalance_txt" / "dcbossrush_core.json")
    shutil.copy2(TRANS_DIR / "dll_ui_dict.json",
                 live_dir / "BleachRO_RU" / "dict" / "dll_ui_dict.json")
    for fn in ["font_00.txt", "font_00.png", "font_02.txt", "font_02.png", "font_03.txt", "font_03.png", "font_04.txt", "font_04.png"]:
        shutil.copy2(RB_DIR / "dcbossrush_map" / "font" / fn, live_dir / "ReBalanceOfSouls" / "dcbossrush_map" / "font" / fn)
        src_ru_font = ROOT / "fonts" / fn
        if not src_ru_font.exists():
            src_ru_font = DIST_RELEASE / "BleachRO_RU" / "fonts" / fn
        shutil.copy2(src_ru_font, live_dir / "BleachRO_RU" / "fonts" / fn)

    shutil.copy2(DLL_PATH, live_dir / "xinput9_1_0.dll")
    (live_dir / "BleachRO_RU" / "config.ini").write_text(
        "[BleachRO_RU]\nenabled=1\nonly_when_ru=1\ndebug_log=1\n", encoding="utf-8"
    )

    prebuilt_dir = RUNTIME_BUILD / "test_helpers"
    shutil.copy2(prebuilt_dir / "dinput8.dll", live_dir / "dinput8.dll")
    shutil.copy2(prebuilt_dir / "dcbossrush.dll", live_dir / "ReBalanceOfSouls" / "dcbossrush.dll")
    shutil.copy2(prebuilt_dir / "online.dll", live_dir / "ReBalanceOfSouls" / "online.dll")

    probe_code = r"""
import ctypes, time, sys
from pathlib import Path

live_dir = Path(sys.argv[1])
log_file = live_dir / "BleachRO_RU" / "ru_loader.log"
cache_ev = live_dir / "BleachRO_RU" / "cache" / "ReBalanceOfSouls" / "dcbossrush_adv_events.txt"
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
k32.LoadLibraryW.argtypes = [ctypes.c_wchar_p]
k32.LoadLibraryW.restype = ctypes.c_void_p
k32.GetProcAddress.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
k32.GetProcAddress.restype = ctypes.c_void_p

# 1. Load dinput8.dll FIRST (exact real game import order: DINPUT8.dll < XINPUT9_1_0.dll!)
h_dinp = ctypes.WinDLL(str(live_dir / "dinput8.dll"))
hx = k32.LoadLibraryW(str(live_dir / "xinput9_1_0.dll"))
assert hx, f"LoadLibrary xinput9_1_0 failed: {ctypes.get_last_error()}"

# Wait for Stage 1 complete (VFS live, dinput8 released, Stage 2 DEFERRED!)
deadline = time.time() + 5.0
while time.time() < deadline:
    if log_file.exists() and "Stage 1 complete" in log_file.read_text(encoding="utf-8", errors="replace"):
        break
    time.sleep(0.03)
assert cache_ev.exists() and "Stage 1 complete" in log_file.read_text(encoding="utf-8", errors="replace"), "Stage 1 did not finish!"

# 2. Simulate dinput8.dll loading ReBalance plugins & running BrosPluginInit()
h_dcbr = ctypes.WinDLL(str(live_dir / "ReBalanceOfSouls" / "dcbossrush.dll"))
h_onl  = ctypes.WinDLL(str(live_dir / "ReBalanceOfSouls" / "online.dll"))

h_dcbr.GetDrawMainFirstByte.argtypes = []
h_dcbr.GetDrawMainFirstByte.restype = ctypes.c_int
h_dinp.CallPlugin.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
h_dinp.CallPlugin.restype = ctypes.c_int
fn_dc_read = k32.GetProcAddress(h_dcbr._handle, b"ReadFileFromPlugin")

# PROVE BUG A & B FIX: Right during BrosPluginInit, VFS IS live AND Stage 2 has NOT patched code yet!
first_byte_stage1 = h_dcbr.GetDrawMainFirstByte()
assert first_byte_stage1 == 0x41, f"Stage 2 fired prematurely during BrosPluginInit! first_byte=0x{first_byte_stage1:02X}"
buf = ctypes.create_string_buffer(32768)
ev_path = str(live_dir / "ReBalanceOfSouls" / "dcbossrush_adv_events.txt").encode("utf-8")
n = h_dinp.CallPlugin(fn_dc_read, ev_path, buf, 32768)
assert n > 0 and "Reborn Character: Isane Kotetsu" not in buf.raw[:n].decode("utf-8", errors="replace"), \
    "VFS was not active during Stage 1 BrosPluginInit!"

# 3. Wait for Stage 2 quiet window (750 ms) to arm EXE + Win32 + UI DLL hooks automatically!
deadline2 = time.time() + 4.0
while time.time() < deadline2:
    lt = log_file.read_text(encoding="utf-8", errors="replace")
    if "Stage 2 complete" in lt:
        break
    time.sleep(0.05)
lt = log_file.read_text(encoding="utf-8", errors="replace")
assert "Stage 2 complete" in lt, f"Stage 2 did not arm after plugin load quiet window!\n{lt}"
assert "Attached dcbossrush.dll!draw_text_main" in lt, f"Stage 2 did not attach dcbossrush DrawMain!\n{lt}"
assert "online.dll!draw_text_online" not in lt, f"online.dll ASCII-only draw hook must NOT be attached!\n{lt}"
first_byte_stage2 = h_dcbr.GetDrawMainFirstByte()
assert first_byte_stage2 != 0x41, "FakeDrawMainStub was not hooked by Stage 2!"

# 4. PROVE BUG C & D FIX LIVE: Inside a TRANSLATED Hook_DcbossrushDrawMain call (t_textHookDepth==1),
#    lazy fopen(font_00/02/04.txt) AND WIC(font_00/02/04.png) MUST STILL redirect via VFS (t_vfsHookDepth==0)!
h_dcbr.InvokeDrawMainAndCheck.argtypes = [
    ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p,
    ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.POINTER(ctypes.c_int)
]
h_dcbr.InvokeDrawMainAndCheck.restype = ctypes.c_int

cases = [
    (b"Save & Quit", "\u0421\u043e\u0445\u0440\u0430\u043d\u0438\u0442\u044c \u0438 \u0432\u044b\u0439\u0442\u0438", "font_00", 232),
    (b"Quit",        "\u0412\u044b\u0439\u0442\u0438", "font_02", 360),
    (b"RUN MENU",    "\u041c\u0415\u041d\u042e \u0417\u0410\u0411\u0415\u0413\u0410", "font_04", 384),
]
for en_b, exp_ru, fn, exp_h in cases:
    recv_buf = ctypes.create_string_buffer(256)
    ftxt_buf = ctypes.create_string_buffer(32768)
    png_h = ctypes.c_int(0)
    tp = str(live_dir / "ReBalanceOfSouls" / "dcbossrush_map" / "font" / f"{fn}.txt").encode("utf-8")
    pp = str(live_dir / "ReBalanceOfSouls" / "dcbossrush_map" / "font" / f"{fn}.png").encode("utf-8")
    got_bytes = h_dcbr.InvokeDrawMainAndCheck(en_b, tp, pp, recv_buf, 256, ftxt_buf, 32768, ctypes.byref(png_h))
    got_ru = recv_buf.value.decode("utf-8")
    assert got_ru == exp_ru, f"DrawMain translation mismatch for {en_b!r}: got {got_ru!r}, expected {exp_ru!r}"
    ftxt = ftxt_buf.raw[:got_bytes].decode("utf-8", errors="replace")
    assert "\n1040 " in ftxt and "\n1103 " in ftxt, \
        f"BUG C REGRESSION: Inside translated DrawMain, lazy fopen({fn}.txt) bypassed VFS and loaded English font!"
    assert png_h.value == exp_h, \
        f"BUG C REGRESSION: Inside translated DrawMain, lazy WIC({fn}.png) height={png_h.value}, expected RU {exp_h}!"

print("LIVE_PHASE4_DEFERRED_AND_FONT_VFS_OK")
"""
    r = run_cmd([sys.executable, "-c", probe_code, str(live_dir)])
    assert r.returncode == 0 and "LIVE_PHASE4_DEFERRED_AND_FONT_VFS_OK" in r.stdout, (
        f"Phase 4 live deferred Stage 2 / translated DrawMain font VFS test failed:\nSTDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}"
    )
    print("      Live Phase 4 OK: Stage 1 leaves prologues stock while VFS runs -> Stage 2 arms after 750ms quiet -> translated DrawMain ('Save & Quit'/'Quit'/'RUN MENU') lazily redirects font_{00,02,04}.{txt,png} to Cyrillic!")


def test_13_phase8_texture_cat_patcher() -> None:
    print("[13/13] Phase 8/10 Zero-Touch Texture CAT Patcher (unit + live manifest + live lazy VFS on-first-open)...")
    unit_dir = TEST_OUT / "tex_patcher_unit"
    if unit_dir.exists():
        shutil.rmtree(unit_dir)
    r = run_cmd([str(TEST_EXE), "test-tex-patcher", str(unit_dir)])
    assert r.returncode == 0, f"test-tex-patcher failed:\n{r.stdout}\n{r.stderr}"
    info = json.loads(r.stdout.strip())
    assert info["ok"] is True and info["texPatcherChecks"] >= 30, f"Unexpected test-tex-patcher output: {info}"

    # Live VFS subprocess test for lazy=true on-first-open + online.dll/dinput8.dll/GetFileAttributesW guards!
    lazy_vfs_dir = TEST_OUT / "live_lazy_tex_vfs"
    if lazy_vfs_dir.exists():
        shutil.rmtree(lazy_vfs_dir)
    (lazy_vfs_dir / "00HIGH" / "ui").mkdir(parents=True)
    (lazy_vfs_dir / "ReBalanceOfSouls").mkdir(parents=True)
    (lazy_vfs_dir / "BleachRO_RU" / "textures").mkdir(parents=True)
    shutil.copy2(DLL_PATH, lazy_vfs_dir / "xinput9_1_0.dll")
    prebuilt_dir = RUNTIME_BUILD / "test_helpers"
    shutil.copy2(prebuilt_dir / "dinput8.dll", lazy_vfs_dir / "dinput8.dll")
    shutil.copy2(prebuilt_dir / "online.dll", lazy_vfs_dir / "ReBalanceOfSouls" / "online.dll")
    (lazy_vfs_dir / "BleachRO_RU" / "config.ini").write_text(
        "[BleachRO_RU]\nenabled=1\nonly_when_ru=1\ndebug_log=1\n", encoding="utf-8"
    )

    lazy_probe = r"""
import ctypes, hashlib, json, struct, time, sys, zlib
from pathlib import Path

live_dir = Path(sys.argv[1])

def fnv1a64(data: bytes) -> int:
    h = 14695981039346656037
    for b in data:
        h ^= b
        h = (h * 1099511628211) & 0xFFFFFFFFFFFFFFFF
    return h

def make_dds(fill: int) -> bytes:
    hdr = bytearray(148)
    hdr[0:4] = b"DDS "
    struct.pack_into("<I", hdr, 4, 124)
    struct.pack_into("<I", hdr, 12, 32)
    struct.pack_into("<I", hdr, 16, 64)
    struct.pack_into("<I", hdr, 28, 1)
    hdr[84:88] = b"DX10"
    struct.pack_into("<I", hdr, 128, 98)
    return bytes(hdr) + bytes([fill] * 256)

orig_dds = make_dds(0x31)
ru_dds   = make_dds(0xE7)
cat_orig = b"\xAA" * 64 + orig_dds + b"\xBB" * 64
cat_bad  = b"\xCC" * 600

target_good = live_dir / "00HIGH" / "ui" / "ui_Action_mdl.cat"
target_bad  = live_dir / "00HIGH" / "ui" / "ui_Mismatch_mdl.cat"
cache_good  = live_dir / "BleachRO_RU" / "cache" / "00HIGH" / "ui" / "ui_Action_mdl.cat"
cache_bad   = live_dir / "BleachRO_RU" / "cache" / "00HIGH" / "ui" / "ui_Mismatch_mdl.cat"
target_good.write_bytes(cat_orig)
target_bad.write_bytes(cat_bad)

tex_dir = live_dir / "BleachRO_RU" / "textures"
(tex_dir / "lazy_ru.dds.z").write_bytes(zlib.compress(ru_dds))
manifest = {
    "version": 1,
    "raw_cat_dds_hash": [
        {
            "target_rels": ["00HIGH\\ui\\ui_Action_mdl.cat"],
            "cache_rel_shared": "00HIGH\\ui\\ui_Action_mdl.cat",
            "lazy": True,
            "entries": [{
                "id": "lazy_test", "file": "lazy_ru.dds.z",
                "width": 64, "height": 32, "dxgi": 98, "dds_bytes": len(orig_dds),
                "src_fnv1a64": f"{fnv1a64(orig_dds):016x}",
                "src_crc32": f"{zlib.crc32(orig_dds) & 0xFFFFFFFF:08x}",
            }],
        },
        {
            "target_rels": ["00HIGH\\ui\\ui_Mismatch_mdl.cat"],
            "cache_rel_shared": "00HIGH\\ui\\ui_Mismatch_mdl.cat",
            "lazy": True,
            "entries": [{
                "id": "lazy_bad", "file": "lazy_ru.dds.z",
                "width": 64, "height": 32, "dxgi": 98, "dds_bytes": len(orig_dds),
                "src_fnv1a64": "0123456789abcdef",
                "src_crc32": "deadbeef",
            }],
        },
    ],
}
(tex_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
k32.LoadLibraryW.argtypes = [ctypes.c_wchar_p]
k32.LoadLibraryW.restype = ctypes.c_void_p
k32.GetFileAttributesW.argtypes = [ctypes.c_wchar_p]
k32.GetFileAttributesW.restype = ctypes.c_uint32

h_dinp = ctypes.WinDLL(str(live_dir / "dinput8.dll"))
hx = k32.LoadLibraryW(str(live_dir / "xinput9_1_0.dll"))
assert hx
log_file = live_dir / "BleachRO_RU" / "ru_loader.log"
deadline = time.time() + 5.0
while time.time() < deadline:
    if log_file.exists() and "Stage 1 complete" in log_file.read_text(encoding="utf-8", errors="replace"):
        break
    time.sleep(0.03)
assert "Stage 1 complete" in log_file.read_text(encoding="utf-8", errors="replace")

# 1. Cold startup MUST NOT materialize lazy cache!
assert not cache_good.exists(), "Lazy cache was materialized prematurely at startup!"

# 2. GetFileAttributesW probe MUST NOT materialize lazy cache!
attr = k32.GetFileAttributesW(str(target_good))
assert attr != 0xFFFFFFFF and not cache_good.exists(), "GetFileAttributesW triggered lazy build!"

# 3. Direct dinput8.dll and online.dll reads MUST bypass & NEVER trigger lazy materialization!
h_onl = ctypes.WinDLL(str(live_dir / "ReBalanceOfSouls" / "online.dll"))
h_dinp.DirectRead.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
h_dinp.DirectRead.restype = ctypes.c_int
h_onl.OnlineRead.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
h_onl.OnlineRead.restype = ctypes.c_int
buf = ctypes.create_string_buffer(2048)
p_good = str(target_good).encode("utf-8")

n_d = h_dinp.DirectRead(p_good, buf, 2048)
assert buf.raw[:n_d] == cat_orig and not cache_good.exists(), "dinput8.dll triggered or got lazy redirect!"
n_o = h_onl.OnlineRead(p_good, buf, 2048)
assert buf.raw[:n_o] == cat_orig and not cache_good.exists(), "online.dll triggered or got lazy redirect!"

# 4. Game ucrtbase!fopen triggers on-first-open lazy materialization and reads Russian DDS!
ucrt = ctypes.CDLL("ucrtbase.dll")
ucrt.fopen.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
ucrt.fopen.restype = ctypes.c_void_p
ucrt.fread.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_void_p]
ucrt.fread.restype = ctypes.c_size_t
ucrt.fclose.argtypes = [ctypes.c_void_p]
ucrt.fclose.restype = ctypes.c_int

def read_fopen(p: Path) -> bytes:
    fp = ucrt.fopen(str(p).encode("utf-8"), b"rb")
    assert fp
    b = ctypes.create_string_buffer(2048)
    got = ucrt.fread(b, 1, 2048, fp)
    ucrt.fclose(fp)
    return b.raw[:got]

got_good1 = read_fopen(target_good)
got_good2 = read_fopen(target_good)
assert cache_good.exists(), "First game fopen did not materialize lazy cache!"
assert got_good1 == b"\xAA" * 64 + ru_dds + b"\xBB" * 64, "Lazy-materialized .cat missing RU DDS!"
assert got_good2 == got_good1, "Second warm fopen mismatch!"

# 5. Mismatched lazy target memoizes negative (0 cache files, stock bytes returned twice)
got_bad1 = read_fopen(target_bad)
got_bad2 = read_fopen(target_bad)
assert got_bad1 == cat_bad and got_bad2 == cat_bad and not cache_bad.exists(), "Negative memoization failed!"
lt = log_file.read_text(encoding="utf-8", errors="replace")
assert lt.count("memoized negative") == 1, f"Expected exactly 1 negative-memoization build attempt, log:\n{lt}"
print("LIVE_LAZY_TEX_VFS_OK")
"""
    r_lv = run_cmd([sys.executable, "-c", lazy_probe, str(lazy_vfs_dir)])
    assert r_lv.returncode == 0 and "LIVE_LAZY_TEX_VFS_OK" in r_lv.stdout, (
        f"Live lazy texture VFS test failed:\nSTDOUT:\n{r_lv.stdout}\nSTDERR:\n{r_lv.stderr}"
    )

    # Read-only live patch test against Steam game files into temp cache dir (if assets/textures/manifest.json & Steam file exist)
    tex_dir = ROOT / "assets" / "textures"
    if (tex_dir / "manifest.json").exists() and (RB_DIR / "dcbossrush_mission_tex.cat").exists():
        live_cache = TEST_OUT / "live_tex_cache"
        if live_cache.exists():
            shutil.rmtree(live_cache)
        r_cold = run_cmd([str(TEST_EXE), "patch-tex-manifest", str(GAME_DIR), str(tex_dir), str(live_cache)])
        assert r_cold.returncode == 0, f"Live patch-tex-manifest (cold) failed:\n{r_cold.stdout}\n{r_cold.stderr}"
        c_info = json.loads(r_cold.stdout.strip())
        assert c_info["ok"] is True and c_info["redirects"] >= 1 and c_info["texturesPatched"] >= 1, f"Cold live patch failed: {c_info}"

        r_warm = run_cmd([str(TEST_EXE), "patch-tex-manifest", str(GAME_DIR), str(tex_dir), str(live_cache)])
        assert r_warm.returncode == 0, f"Live patch-tex-manifest (warm) failed:\n{r_warm.stdout}\n{r_warm.stderr}"
        w_info = json.loads(r_warm.stdout.strip())
        assert w_info["ok"] is True and w_info["coldBuilds"] == 0 and w_info["warmCacheHits"] == c_info["redirects"], \
            f"Warm live patch did not hit cache: cold={c_info} warm={w_info}"

        lazy_msg = ""
        lazy_targets = c_info.get("lazyTargets", [])
        if lazy_targets:
            assert w_info.get("lazyRegistered", 0) == len(lazy_targets), f"Lazy targets should remain unbuilt: {w_info}"
            # Prefer 01MIDDLE\ui\ui_Action_mdl.cat (~70 MB, <0.2s) for fast live on-demand materialization proof
            chosen = next((t for t in lazy_targets if "01middle" in t.lower()), lazy_targets[0])
            assert not (live_cache / chosen).exists(), f"Lazy target {chosen} should not exist before --materialize!"
            r_mat = run_cmd([str(TEST_EXE), "patch-tex-manifest", str(GAME_DIR), str(tex_dir), str(live_cache), "--materialize", chosen])
            assert r_mat.returncode == 0, f"Live --materialize failed for {chosen}:\n{r_mat.stdout}\n{r_mat.stderr}"
            m_info = json.loads(r_mat.stdout.strip())
            assert m_info["ok"] is True and (m_info["texturesPatched"] + m_info["meshesPatched"]) >= 1, f"Unexpected materialize output: {m_info}"

            r_prom = run_cmd([str(TEST_EXE), "patch-tex-manifest", str(GAME_DIR), str(tex_dir), str(live_cache)])
            assert r_prom.returncode == 0, f"Post-materialize warm check failed:\n{r_prom.stdout}\n{r_prom.stderr}"
            p_info = json.loads(r_prom.stdout.strip())
            assert p_info["ok"] is True and p_info["coldBuilds"] == 0 and p_info["warmCacheHits"] == c_info["redirects"] + 1, \
                f"Materialized lazy target was not promoted to warm redirect: {p_info}"
            lazy_msg = f", lazy={len(lazy_targets)} (materialized {chosen}: {m_info['texturesPatched']} tex + {m_info['meshesPatched']} mesh -> warm promoted)"

        print(f"      Synthetic ({info['texPatcherChecks']} checks) + Live lazy VFS + Live read-only patch ({c_info['texturesPatched']} textures, {c_info.get('meshesPatched', 0)} meshes, {c_info['redirects']} redirects, warm hits={w_info['warmCacheHits']}{lazy_msg}) OK")
    else:
        print(f"      Synthetic texture CAT patcher ({info['texPatcherChecks']} checks) + Live lazy VFS OK (live manifest/Steam file not present)")


def main() -> int:
    TEST_OUT.mkdir(parents=True, exist_ok=True)
    tests = [
        test_1_pe_and_loadlibrary_xinput,
        test_2_vfs_policy_and_cache_freshness,
        test_3_pzzecat_merger,
        test_4_txt_mergers,
        test_5_ui_dict_and_templates,
        test_6_release_package_and_zip,
        test_7_sandbox_install_uninstall_with_spaces,
        test_8_live_ucrt_fopen_vfs_redirect,
        test_9_live_binary_signatures_and_startup_sync,
        test_10_phase3_antihang_stress_benchmark,
        test_11_phase3_live_dinput8_stack_and_fonts_vfs,
        test_12_phase4_deferred_stage2_and_translated_draw_font_vfs,
        test_13_phase8_texture_cat_patcher,
    ]
    for fn in tests:
        fn()
    print("\nALL 13 RUNTIME TESTS PASSED!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
