#!/usr/bin/env python3
"""Package BLEACH Rebirth of Souls + ReBalance of Souls V2.0 Zero-Touch Russian Localization.

Outputs:
  d:\\BleachRO-RU\\dist\\BleachRO_RU_Release\\
    xinput9_1_0.dll
    README_RU.txt
    BleachRO_RU\\
      config.ini
      dict\\
        cat_overrides.json
        dll_ui_dict.json
        rebalance_txt\\*.json
      fonts\\
        font_{00,02,03,04}.{txt,png}
        Anton-Regular.ttf
      textures\\
        manifest.json
        *.dds.z
        *.tmd.z
  d:\\BleachRO-RU\\dist\\BleachRO_RU_v1.2.zip
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import zipfile
from pathlib import Path

ROOT = Path(r"d:\BleachRO-RU")
RUNTIME_DLL = ROOT / "runtime" / "build" / "xinput9_1_0.dll"
TRANSLATIONS_DIR = ROOT / "translations"
FONTS_DIR = ROOT / "assets" / "fonts"
TEXTURES_DIR = ROOT / "assets" / "textures"
DIST_DIR = ROOT / "dist"
RELEASE_DIR = DIST_DIR / "BleachRO_RU_Release"
ZIP_PATH = DIST_DIR / "BleachRO_RU_v1.2.zip"

REQUIRED_TRANSLATION_FILES = [
    "cat_overrides.json",
    "dll_ui_dict.json",
    "rebalance_txt/balance_changes.json",
    "rebalance_txt/gamemodes.json",
    "rebalance_txt/gamemodes_rules.json",
    "rebalance_txt/model_gallery.json",
    "rebalance_txt/dcbossrush_core.json",
    "rebalance_txt/dcbossrush_routes.json",
    "rebalance_txt/dcbossrush_encounters.json",
    "rebalance_txt/dcbossrush_spots.json",
    "rebalance_txt/dcbossrush_npc.json",
    "rebalance_txt/dcreborn_subtitles.json",
]

REQUIRED_FONT_FILES = [
    "font_00.txt", "font_00.png",
    "font_02.txt", "font_02.png",
    "font_03.txt", "font_03.png",
    "font_04.txt", "font_04.png",
    "Anton-Regular.ttf",
]

CONFIG_INI = """[BleachRO_RU]
; 1 = включить русификатор, 0 = отключить (оставить только прокси XInput)
enabled=1
; 1 = переводить интерфейс DLL/мода только когда в игре выбран русский язык
only_when_ru=1
; 1 = писать диагностический лог в BleachRO_RU\\ru_loader.log
debug_log=0
"""

README_RU = """================================================================================
  BLEACH Rebirth of Souls + ReBalance of Souls V2.0 — Полный русификатор (v1.2)
================================================================================

УСТАНОВКА (за 10 секунд):
  1. Откройте папку с игрой BLEACH Rebirth of Souls
     (в Steam: ПКМ по игре -> Управление -> Просмотреть локальные файлы).
  2. Скопируйте из архива в папку с игрой (рядом с BLEACH_Rebirth_of_Souls.exe)
     всего 2 элемента:
       • файл xinput9_1_0.dll
       • папку BleachRO_RU
     (при обновлении русификатора просто подтвердите замену файлов — кеш
     обновится автоматически при следующем запуске).
  3. Запускайте игру как обычно (через Steam или лаунчер ReBalance of Souls)
     и убедитесь, что в настройках игры выбран русский язык текста.

УДАЛЕНИЕ:
  • Просто удалите файл xinput9_1_0.dll и папку BleachRO_RU из папки с игрой.
  • Игра сразу вернётся в исходный вид — ни один оригинальный файл игры или
    патча ReBalance на диске не изменялся.

--------------------------------------------------------------------------------
ЗАЧЕМ НУЖЕН ФАЙЛ xinput9_1_0.dll И КАК РАБОТАЕТ РУСИФИКАТОР
--------------------------------------------------------------------------------

Почему нельзя просто заменить текстовые файлы игры, как в старых русификаторах?
  1. Лаунчер ReBalance и онлайн-проверка.
     У патча ReBalance of Souls есть лаунчер-проверщик и онлайн-проверка
     целостности файлов (код пула 266707). Если перезаписать файлы игры или
     патча на диске, лаунчер либо откатит перевод обратно на английский, либо
     игра перестанет находить других игроков в онлайне.
  2. Часть английского текста зашита внутри кода плагинов.
     Фреймдата в тренировке, настройки хитбоксов, кнопки и меню Приключения
     (Adventure / Events / Endless), повторы — этих строк вообще нет в
     текстовых файлах, они вшиты прямо внутрь .dll самого патча.
  3. В шрифтах патча нет русских букв.
     Без подмены шрифтов кириллица в Приключении просто исчезает (остаются
     пустые места и цифры).

Как работает xinput9_1_0.dll (точно по тому же принципу, что dinput8.dll у
самого патча ReBalance of Souls):
  • Когда игра запускается, Windows автоматически подгружает рядом лежащий
    файл xinput9_1_0.dll (стандартная «обёртка» поверх системной библиотеки
    геймпада).
  • Все сигналы геймпада он без задержек передаёт настоящей системной
    библиотеке Windows, а параллельно работает как «живой переводчик на лету»:
      1) При запуске берёт оригинальные файлы игры и словари из папки
         BleachRO_RU\\dict\\, склеивает переведённые копии в отдельную папку
         кеша BleachRO_RU\\cache\\ (оригиналы на диске НЕ трогает!).
      2) Когда игра или плагины ReBalance открывают текстовые файлы или шрифты,
         незаметно подсовывает им русские копии и кириллические шрифты из
         BleachRO_RU\\. А когда онлайн-проверщик online.dll считает контрольную
         сумму для матчмейкинга — пропускает его напрямую к чистым оригиналам,
         поэтому онлайн-пул 266707 остаётся нетронутым.
      3) Когда плагины рисуют зашитые в них английские кнопки и подсказки на
         экране — подменяет их на русский перевод прямо в оперативной памяти
         перед выводом.
  • Безопасность и производительность:
      - xinput9_1_0.dll не выходит в интернет, не устанавливается в систему,
        не трогает реестр Windows и не висит в фоне после закрытия игры.
      - При выходе новых обновлений ReBalance of Souls перевод подстраивается
        автоматически (кеш пересобирается сам).

--------------------------------------------------------------------------------
НАСТРОЙКА (BleachRO_RU\\config.ini)
--------------------------------------------------------------------------------
  • enabled=1      — 1 включить русификатор, 0 временно отключить без удаления.
  • only_when_ru=1 — переводить интерфейс патча только при русском языке игры.
  • debug_log=0    — поставьте 1 для записи диагностического лога ru_loader.log.

--------------------------------------------------------------------------------
СООБЩЕСТВО
--------------------------------------------------------------------------------
  Bleach ROS СНГ сообщество: https://discord.gg/Zw7pVtayK
"""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def write_crlf_utf8(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
    path.write_bytes(normalized.encode("utf-8"))


def package_release(allow_partial: bool = False) -> dict:
    missing: list[str] = []
    if not RUNTIME_DLL.exists():
        missing.append(str(RUNTIME_DLL))

    for rel in REQUIRED_TRANSLATION_FILES:
        p = TRANSLATIONS_DIR / rel
        if not p.exists():
            missing.append(str(p))

    for fn in REQUIRED_FONT_FILES:
        p = FONTS_DIR / fn
        if not p.exists():
            missing.append(str(p))

    tex_manifest = TEXTURES_DIR / "manifest.json"
    tex_dds_files: list[Path] = []
    tex_tmd_files: list[Path] = []
    if not tex_manifest.exists():
        missing.append(str(tex_manifest))
    else:
        tex_dds_files = sorted(TEXTURES_DIR.glob("*.dds.z"))
        tex_tmd_files = sorted(TEXTURES_DIR.glob("*.tmd.z"))
        if not tex_dds_files:
            missing.append(str(TEXTURES_DIR / "*.dds.z"))

    if missing and not allow_partial:
        raise FileNotFoundError("Missing required release inputs:\n  " + "\n  ".join(missing))

    DIST_DIR.mkdir(parents=True, exist_ok=True)
    if RELEASE_DIR.exists():
        shutil.rmtree(RELEASE_DIR)
    RELEASE_DIR.mkdir(parents=True, exist_ok=True)

    mod_dir = RELEASE_DIR / "BleachRO_RU"
    dict_dir = mod_dir / "dict"
    txt_dict_dir = dict_dir / "rebalance_txt"
    fonts_out_dir = mod_dir / "fonts"
    txt_dict_dir.mkdir(parents=True, exist_ok=True)
    fonts_out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Runtime DLL
    if RUNTIME_DLL.exists():
        shutil.copy2(RUNTIME_DLL, RELEASE_DIR / "xinput9_1_0.dll")

    # 2. Translations (validate valid JSON as we copy)
    copied_dicts = 0
    for rel in REQUIRED_TRANSLATION_FILES:
        src = TRANSLATIONS_DIR / rel
        if not src.exists():
            continue
        # Validate JSON syntax
        json.loads(src.read_text(encoding="utf-8"))
        dst = dict_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied_dicts += 1

    # 3. Fonts
    copied_fonts = 0
    for fn in REQUIRED_FONT_FILES:
        src = FONTS_DIR / fn
        if not src.exists():
            continue
        shutil.copy2(src, fonts_out_dir / fn)
        copied_fonts += 1

    # 3b. UI Texture & tmd0 Mesh patches (BleachRO_RU/textures/manifest.json + *.dds.z + *.tmd.z)
    copied_textures = 0
    copied_tmds = 0
    if tex_manifest.exists():
        textures_out_dir = mod_dir / "textures"
        textures_out_dir.mkdir(parents=True, exist_ok=True)
        manifest_obj = json.loads(tex_manifest.read_text(encoding="utf-8"))
        # Verify every .dds.z and .tmd.z referenced in manifest.json exists
        ref_files: set[str] = set()
        for group_key in ("pzzecat_named", "pzzecat_dds_hash", "raw_cat_dds_hash"):
            for item in manifest_obj.get(group_key, []):
                for entry in item.get("entries", []):
                    fn = entry.get("file")
                    if fn:
                        ref_files.add(fn)
                for tmd_entry in item.get("tmd_patches", []):
                    fn = tmd_entry.get("file")
                    if fn:
                        ref_files.add(fn)
        missing_tex = [fn for fn in sorted(ref_files) if not (TEXTURES_DIR / fn).exists()]
        if missing_tex and not allow_partial:
            raise FileNotFoundError(
                "Missing texture/mesh payloads referenced by manifest.json: " + ", ".join(missing_tex)
            )
        shutil.copy2(tex_manifest, textures_out_dir / "manifest.json")
        for src in tex_dds_files:
            shutil.copy2(src, textures_out_dir / src.name)
            copied_textures += 1
        for src in tex_tmd_files:
            shutil.copy2(src, textures_out_dir / src.name)
            copied_tmds += 1

    # 4. Config & README (no .bat scripts — clean drag-and-drop install/uninstall)
    write_crlf_utf8(mod_dir / "config.ini", CONFIG_INI)
    write_crlf_utf8(RELEASE_DIR / "README_RU.txt", README_RU)

    # 5. Build clean reproducible ZIP archive
    if ZIP_PATH.exists():
        ZIP_PATH.unlink()

    files_packaged = sorted(p for p in RELEASE_DIR.rglob("*") if p.is_file())
    with zipfile.ZipFile(ZIP_PATH, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for p in files_packaged:
            arcname = p.relative_to(RELEASE_DIR).as_posix()
            zf.write(p, arcname)

    summary = {
        "release_dir": str(RELEASE_DIR),
        "zip_path": str(ZIP_PATH),
        "zip_size_bytes": ZIP_PATH.stat().st_size,
        "dll_size_bytes": (RELEASE_DIR / "xinput9_1_0.dll").stat().st_size if (RELEASE_DIR / "xinput9_1_0.dll").exists() else 0,
        "dll_sha256": sha256_file(RELEASE_DIR / "xinput9_1_0.dll") if (RELEASE_DIR / "xinput9_1_0.dll").exists() else "",
        "files_count": len(files_packaged),
        "dicts_count": copied_dicts,
        "fonts_count": copied_fonts,
        "textures_count": copied_textures,
        "tmd_count": copied_tmds,
        "missing_optional": missing,
    }
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Package BleachRO_RU zero-touch localization release.")
    parser.add_argument("--allow-partial", action="store_true", help="Allow missing translations/fonts during dev.")
    args = parser.parse_args()

    try:
        summary = package_release(allow_partial=args.allow_partial)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
