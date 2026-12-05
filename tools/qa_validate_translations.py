r"""Comprehensive automated QA validator for BLEACH Rebirth of Souls Russian localization.

Validates ALL translation JSON files under translations/:
  - translations/cat_overrides.json
  - translations/dll_ui_dict.json
  - translations/rebalance_txt/balance_changes.json
  - translations/rebalance_txt/gamemodes.json
  - translations/rebalance_txt/gamemodes_rules.json
  - translations/rebalance_txt/model_gallery.json
  - translations/rebalance_txt/dcbossrush_core.json
  - translations/rebalance_txt/dcbossrush_routes.json
  - translations/rebalance_txt/dcbossrush_encounters.json
  - translations/rebalance_txt/dcbossrush_spots.json
  - translations/rebalance_txt/dcbossrush_npc.json
  - translations/rebalance_txt/dcreborn_subtitles.json

Checks:
  1. Exact preservation of engine tags (<scale>, <color>, <rep>, [ps5_*], [BtlBtn_*], [var *]).
  2. Exact ordered preservation of printf specifiers (%s, %d, %u, %ls, %08X, %%, etc.).
  3. Pipe '|' discipline (forbidden inside field-delimited Adventure/dcreborn strings; exact count match elsewhere).
  4. Newline discipline (no raw newlines in single-line directives; balanced newlines in multiline .cat).
  5. Official glossary compliance (flags forbidden mistranslations like Рэйси, Шинигами, Занпакто, Шикай, Шунпо, etc.).
  6. Normative Russian 'ё'/'Ё' enforcement (unambiguous missing-ё words + high-confidence 'всё' contexts).
  7. Zero untranslated English leaks in required strings.
  8. Zero accidentally translated songs, OST/BGM titles, lyrics, or licenses.
  9. 100% coverage count against all exports/*.csv files.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any

ROOT = Path(r"d:\BleachRO-RU")
DEFAULT_TRANSLATIONS_DIR = ROOT / "translations"
DEFAULT_EXPORTS_DIR = ROOT / "exports"
DEFAULT_GLOSSARY_PATH = ROOT / "glossary" / "bleach_official_glossary.json"
DEFAULT_FONT00_PATH = ROOT / "assets" / "fonts" / "font_00.txt"
DEFAULT_SPOTS_CACHE_PATH = Path(
    r"D:\SteamLibrary\steamapps\common\BLEACH Rebirth of Souls\BleachRO_RU\cache\ReBalanceOfSouls\dcbossrush_spots.txt"
)

# =========================================================================
# REGEX DEFINITIONS
# =========================================================================
ANGLE_TAG_RE = re.compile(r"</?(?:scale|color|rep|br|ruby|rt|size|font|b|i|u)\b[^>]*>", re.I)
ANY_ANGLE_TAG_RE = re.compile(r"<[^>]+>")
BRACKET_TAG_RE = re.compile(
    r"\[(?:ps5|ps4|xb|pc|nx|BtlBtn|var|ver|btn|key|icon|pad)[^\]]*\]", re.I
)
PRINTF_RE = re.compile(
    r"%%|(?<!\d)%(?:[+\-#0]|\d+|\.\d+)*(?:ll|l|h|hh|z|j|t)?[sdifuoxXeEgGcCp]"
)
CYR_RE = re.compile(r"[А-Яа-яЁё]")
LAT_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9'’\-]*")
RU_WORD_RE = re.compile(r"[А-Яа-яЁё]+")

# Allowed Latin tokens strictly limited to genuinely non-translatable abbreviations/brands/keycaps
ALLOWED_LATIN_TOKENS = {
    "BLEACH", "REBALANCE", "TYBW", "REBORN", "BASIC",
    "TAMSOFT", "BANDAI", "NAMCO", "STEAM", "PLAYSTATION", "XBOX", "MICROSOFT", "WINDOWS",
    "DISCORD", "GITHUB", "YOUTUBE", "TWITCH",
    "NVIDIA", "AMD", "INTEL", "HAVOK", "WWISE", "CRIWARE", "DIRECTX", "DX11", "DX12",
    "PC", "PS", "PS4", "PS5",
    "HP", "SP", "SP1", "SP2", "SP3", "KO", "K.O.", "OK", "VS", "VS.",
    "BGM", "OST", "SE", "SFX", "UI", "HUD", "FPS", "DLC", "ID", "LV", "LV.", "EXP", "XP",
    "EX", "MAX", "MIN", "AI", "PVP", "PVE", "RNG", "GG", "OS", "DHC", "KOF",
    "1P", "2P", "3P", "4P", "P1", "P2", "P3", "P4",
    "2D", "3D", "1V1", "2V2", "3V3", "4K", "HD", "FHD", "HDR", "RGB",
    "MSAA", "FXAA", "TAA", "SMAA", "SSAO", "SSR", "LOD", "FOV", "DLSS", "FSR", "VSYNC", "V-SYNC",
    "CTRL", "ALT", "SHIFT", "TAB", "ESC", "WASD", "DPAD", "D-PAD",
    "LT", "RT", "LB", "RB", "LS", "RS", "L1", "L2", "L3", "R1", "R2", "R3",
    "F1", "F2", "F3", "F4", "F5", "F6", "F7", "F8", "F9", "F10", "F11", "F12",
    "V1", "V2", "V2.0", "X1", "X2", "X3", "X4",
    "MP4", "PNG", "TXT", "JSON", "INI", "DLL", "EXE", "URL", "HTTP", "HTTPS", "WWW",
    "NAT", "LAN", "WIFI", "PING", "UTC", "EULA", "TOS", "UTF-8", "UTF8", "ASCII", "HEX", "CRC",
    "KB", "MB", "GB", "MS", "HZ", "PX",
    "I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI", "XII",
    # Canonical untranslated musical/song/work titles referenced in dialogue (Rule #3: do not translate songs)
    "EIN", "HELDENLEBEN",
}

# Cat keys that MUST NOT be translated (songs, OST/BGM titles, licenses)
# Note: COMMON_CHARANAME_EN_* and dc3_character_*_english ARE translated (all 7 game fonts support Cyrillic + Ё).
DO_NOT_TRANSLATE_CAT_PREFIXES = (
    "EXTRAS_SOUNDS_",
    "UNLOCK_BGM_",
    "EXTRAS_LICENCE_",
)
DO_NOT_TRANSLATE_CAT_SUFFIXES: tuple[str, ...] = ()
DO_NOT_TRANSLATE_CAT_CATEGORIES = {
    "bgm_title",
    "legal_license",
}

# Verified C-struct UTF-8 byte caps (audit_data/phase7_struct_limits.json)
CAP_HAKUREIFU_NAME_BYTES = 63           # dcbossrush.dll loot toast char[64]
CAP_DCBR_EX_DESC_LINE_BYTES = 253       # dcbossrush.txt fgets char[256]
CAP_DCBR_TITLE_BYTES = 47               # dcbossrush.dll char[48] non-NUL title/speaker/fighter
CAP_DCBR_SPOTS_LINE_BYTES = 1022        # dcbossrush_spots.txt fgets char[1024]
CAP_DCBR_SOUND_POPUP_BYTES = 31         # dcbossrush.dll Sound popup char[4][32] non-NUL slot
CAP_DCBR_ADV_EVENT_BYTES = {
    "event": 63,                        # char[64]
    "reward": 159,                      # char[160]
    "period": 63,                       # char[64]
    "desc": 399,                        # char[400]
}
CAP_DCREBORN_SPEAKER_BYTES = 38         # dcreborn.dll battle subtitle speaker clamp
CAP_DCREBORN_TEXT_BYTES = 199           # dcreborn.dll battle subtitle char text[200] (max 199B UTF-8 + NUL)
CAP_DCBR_SPEECH_MAX_LINES = 4           # dcbossrush.dll encounter speech box max lines
CAP_DCBR_SPEECH_MAX_W_PX = 1260.0       # calibrated font_00.txt advance width

DCBR_SOUND_BASE_LABELS = ("Music", "Text Sound", "Sound Effects")
DCBR_SOUND_TOGGLE_KEYS = (
    "Music: On", "Music: Off",
    "Text Sound: On", "Text Sound: Off",
    "Sound Effects: On", "Sound Effects: Off",
    "Музыка: On", "Музыка: Off",
    "Текст: On", "Текст: Off",
    "Эффекты: On", "Эффекты: Off",
    "Звук текста: On", "Звук текста: Off",
)
DCBR_SOUND_TEMPLATES = ("Music: %s", "Text Sound: %s", "Sound Effects: %s")
DCBR_CHAR_NAME_KEYS = {
    "Ichigo Kurosaki",
    "Ichigo Kurosaki (Bankai)",
    "Ichigo Kurosaki (Final Getsugatensho)",
    "Ichigo Kurosaki (Thousand-Year Blood War)",
    "Ichigo Kurosaki (The True Zangetsu)",
    "Shigekuni Genryusai Yamamoto",
    "Genryusai Shigekuni Yamamoto",
    "Sosuke Aizen",
    "Sosuke Aizen (Awakened)",
    "Sosuke Aizen (Monster)",
    "Sosuke Aizen (Transcended)",
    "Nelliel Tu Odelschwanck",
    "Grimmjow Jaegerjaquez",
    "Aaroniero Aaruruerie",
    "Szayelaporro Grantz",
    "Nnoitra Gilga",
    "Ulquiorra Shifar",
    "Tier Halibel",
    "Coyote Starrk",
    "Rangiku Matsumoto",
    "Sajin Komamura",
    "Kenpachi Zaraki",
    "Ikkaku Madarame",
    "Toshiro Hitsugaya",
    "Mayuri Kurotsuchi",
    "Nemu Kurotsuchi",
    "Shunsui Kyoraku",
    "Kisuke Urahara",
    "Yoruichi Shihoin",
    "Renji Abarai",
    "Shinji Hirako",
    "Rukia Kuchiki",
    "Byakuya Kuchiki",
    "Retsu Unohana",
    "Isane Kotetsu",
    "Ryuken Ishida",
    "Ichibe Hyosube",
    "Yasutora Sado",
    "Shuhei Hisagi",
    "Kaname Tosen",
    "Izuru Kira",
    "Gin Ichimaru",
    "Uryu Ishida",
    "Yhwach",
}


def is_forbidden_cat_key(key: str) -> bool:
    return key.startswith(DO_NOT_TRANSLATE_CAT_PREFIXES) or key.lower().endswith(DO_NOT_TRANSLATE_CAT_SUFFIXES)


def load_font00_advances(font_path: Path = DEFAULT_FONT00_PATH) -> dict[int, int]:
    adv: dict[int, int] = {}
    if not font_path.is_file():
        return adv
    lines = font_path.read_text(encoding="utf-8", errors="replace").splitlines()
    for line in lines[1:]:
        parts = line.split()
        if len(parts) >= 8:
            try:
                adv[int(parts[0])] = int(parts[7])
            except ValueError:
                continue
    return adv


def measure_font00_lines(text: str, advances: dict[int, int], max_w: float = CAP_DCBR_SPEECH_MAX_W_PX) -> int:
    if not text or not advances:
        return 1
    sp = advances.get(32, 12)
    lines = 1
    cur = 0.0
    for word in text.split(" "):
        ww = float(sum(advances.get(ord(ch), 20) for ch in word))
        if cur == 0.0:
            cur = ww
        elif cur + sp + ww <= max_w:
            cur += sp + ww
        else:
            lines += 1
            cur = ww
    return lines


def load_spots_line_overheads(cache_path: Path = DEFAULT_SPOTS_CACHE_PATH) -> dict[str, int]:
    """Return exact non-translated ASCII prefix + ' | ' separator byte overhead per L<num> if cache exists."""
    overheads: dict[str, int] = {}
    try:
        if not cache_path.is_file():
            return overheads
        raw_lines = cache_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return overheads
    for idx, line in enumerate(raw_lines, start=1):
        parts = line.split("|")
        if len(parts) >= 7 and parts[0].strip() in ("a", "b", "c"):
            # Fixed columns 0..3 + spaces around the remaining translated field pipes
            prefix_b = len(("|".join(parts[:4]) + "| ").encode("utf-8"))
            # Each translated column after col 3 separated by ' | ' (3 bytes), last column has no trailing sep
            n_text_cols = len(parts) - 4
            sep_b = max(0, n_text_cols - 1) * 3
            overheads[f"L{idx}"] = prefix_b + sep_b
    return overheads

# =========================================================================
# NORMATIVE RUSSIAN 'ё'/'Ё' CHECKER (ZERO FALSE POSITIVES)
# =========================================================================
# Exact unambiguous Russian lowercase word forms that MUST contain 'ё'
MISSING_YO_EXACT_WORDS: dict[str, str] = {
    "еще": "ещё",
    "вперед": "вперёд",
    "наперед": "наперёд",
    "твое": "твоё",
    "мое": "моё",
    "свое": "своё",
    "твоем": "твоём",
    "моем": "моём",
    "своем": "своём",
    "ее": "её",
    "нее": "неё",
    # приём (NOTE: приемлемый / преемник are NOT in this dict -> 0 false positives!)
    "прием": "приём",
    "приема": "приёма",
    "приему": "приёму",
    "приемом": "приёмом",
    "приеме": "приёме",
    "приемы": "приёмы",
    "приемов": "приёмов",
    "приемам": "приёмам",
    "приемами": "приёмами",
    "приемах": "приёмах",
    "приемник": "приёмник",
    "приемника": "приёмника",
    # пробуждённый & common -ённый/-ён participles
    "пробужден": "пробуждён",
    "пробужденный": "пробуждённый",
    "пробужденная": "пробуждённая",
    "пробужденное": "пробуждённое",
    "пробужденные": "пробуждённые",
    "пробужденного": "пробуждённого",
    "пробужденной": "пробуждённой",
    "пробужденному": "пробуждённому",
    "пробужденным": "пробуждённым",
    "пробужденную": "пробуждённую",
    "пробужденных": "пробуждённых",
    "пробужденными": "пробуждёнными",
    "пробужденном": "пробуждённом",
    "подчиненный": "подчинённый",
    "подчиненная": "подчинённая",
    "подчиненное": "подчинённое",
    "подчиненные": "подчинённые",
    "подчиненных": "подчинённых",
    "определенный": "определённый",
    "определенная": "определённая",
    "определенное": "определённое",
    "определенные": "определённые",
    "определенного": "определённого",
    "определенной": "определённой",
    "определенным": "определённым",
    "определенных": "определённых",
    "определенно": "определённо",
    "рожденный": "рождённый",
    "рожденная": "рождённая",
    "рожденное": "рождённое",
    "рожденные": "рождённые",
    "прирожденный": "прирождённый",
    "обреченный": "обречённый",
    "обреченная": "обречённая",
    "обреченные": "обречённые",
    "обречен": "обречён",
    "заключенный": "заключённый",
    "заключенные": "заключённые",
    "заключенных": "заключённых",
    "пораженный": "поражённый",
    "определен": "определён",
    "предрешен": "предрешён",
    "искаженный": "искажённый",
    "искаженная": "искажённая",
    "искаженное": "искажённое",
    "искаженные": "искажённые",
    "искаженного": "искажённого",
    "искаженной": "искажённой",
    "искаженному": "искажённому",
    "искаженным": "искажённым",
    "искаженную": "искажённую",
    "искаженных": "искажённых",
    "искаженными": "искажёнными",
    "искаженном": "искажённом",
    "обнаженный": "обнажённый",
    "обнаженная": "обнажённая",
    "обнаженное": "обнажённое",
    "обнаженные": "обнажённые",
    "разъяренный": "разъярённый",
    "ослепленный": "ослеплённый",
    "вооруженный": "вооружённый",
    "вооруженная": "вооружённая",
    "вооруженные": "вооружённые",
    "напряженный": "напряжённый",
    "напряженная": "напряжённая",
    "напряженное": "напряжённое",
    "напряженные": "напряжённые",
    "напряженно": "напряжённо",
    "ослабленный": "ослабленный",  # wait: weakened is ослабленный (no ё!) - skipped below
    "усиленный": "усиленный",  # no ё - skipped below
    "удивлен": "удивлён",
    "удивленный": "удивлённый",
    "впечатлен": "впечатлён",
    "впечатленный": "впечатлённый",
    "польщен": "польщён",
    "убежден": "убеждён",
    "принужден": "принуждён",
    "защищен": "защищён",
    "защищенный": "защищённый",
    "лишен": "лишён",
    "лишенный": "лишённый",
    "решен": "решён",
    "решенный": "решённый",
    "спасен": "спасён",
    "спасенный": "спасённый",
    "побежден": "побеждён",
    "побежденный": "побеждённый",
    "раздражен": "раздражён",
    "поглощен": "поглощён",
    "поглощенный": "поглощённый",
    "окружен": "окружён",
    "окруженный": "окружённый",
    "опустошенный": "опустошённый",
    "опустошен": "опустошён",
    "устремленный": "устремлённый",
    "посвященный": "посвящённый",
    "запрещенный": "запрещённый",
    "запрещен": "запрещён",
    "завершен": "завершён",
    "завершенный": "завершённый",
    "незавершенный": "незавершённый",
    "включен": "включён",
    "отключен": "отключён",
    "исключен": "исключён",
    "увеличен": "увеличен",  # no ё - skipped
    "уменьшен": "уменьшен",  # no ё - skipped
    "пересечен": "пересечён",
    "рассечен": "рассечён",
    "отражен": "отражён",
    "отраженный": "отражённый",
    "заражен": "заражён",
    "зараженный": "заражённый",
    "сожжен": "сожжён",
    "сожженный": "сожжённый",
    "нанесен": "нанесён",
    "нанесенный": "нанесённый",
    "принесенный": "принесённый",
    "унесенный": "унесённый",
    "проведенный": "проведённый",
    "приведенный": "приведённый",
    "вознесенный": "вознесённый",
    "приобретенный": "приобретённый",
    "обретенный": "обретённый",
    "приглушенный": "приглушённый",
    "оглушен": "оглушён",
    "оглушенный": "оглушённый",
    "замедленный": "замедленный",  # no ё - skipped
    # Colours & adjectives (strict inflected forms only, NOT темно/легко/тяжело/чернеть/тепло!)
    "черный": "чёрный",
    "черная": "чёрная",
    "черное": "чёрное",
    "черные": "чёрные",
    "черного": "чёрного",
    "черной": "чёрной",
    "черному": "чёрному",
    "черным": "чёрным",
    "черную": "чёрную",
    "черных": "чёрных",
    "черными": "чёрными",
    "черном": "чёрном",
    "темный": "тёмный",
    "темная": "тёмная",
    "темное": "тёмное",
    "темные": "тёмные",
    "темного": "тёмного",
    "темной": "тёмной",
    "темному": "тёмному",
    "темным": "тёмным",
    "темную": "тёмную",
    "темных": "тёмных",
    "темными": "тёмными",
    "темном": "тёмном",
    "тяжелый": "тяжёлый",
    "тяжелая": "тяжёлая",
    "тяжелое": "тяжёлое",
    "тяжелые": "тяжёлые",
    "тяжелого": "тяжёлого",
    "тяжелой": "тяжёлой",
    "тяжелому": "тяжёлому",
    "тяжелым": "тяжёлым",
    "тяжелую": "тяжёлую",
    "тяжелых": "тяжёлых",
    "тяжелыми": "тяжёлыми",
    "тяжелом": "тяжёлом",
    "легкий": "лёгкий",
    "легкая": "лёгкая",
    "легкое": "лёгкое",
    "легкие": "лёгкие",
    "легкого": "лёгкого",
    "легкой": "лёгкой",
    "легкому": "лёгкому",
    "легким": "лёгким",
    "легкую": "лёгкую",
    "легких": "лёгких",
    "легкими": "лёгкими",
    "легком": "лёгком",
    "жесткий": "жёсткий",
    "жесткая": "жёсткая",
    "жесткое": "жёсткое",
    "жесткие": "жёсткие",
    "жесткого": "жёсткого",
    "жесткой": "жёсткой",
    "жестким": "жёстким",
    "жесткую": "жёсткую",
    "жестких": "жёстких",
    "жестко": "жёстко",
    "четкий": "чёткий",
    "четкая": "чёткая",
    "четкое": "чёткое",
    "четкие": "чёткие",
    "четкого": "чёткого",
    "четкой": "чёткой",
    "четким": "чётким",
    "четкую": "чёткую",
    "четких": "чётких",
    "четко": "чётко",
    "четкость": "чёткость",
    "мертвый": "мёртвый",
    "мертвая": "мёртвая",
    "мертвое": "мёртвое",
    "мертвые": "мёртвые",
    "мертвого": "мёртвого",
    "мертвой": "мёртвой",
    "мертвым": "мёртвым",
    "мертвую": "мёртвую",
    "мертвых": "мёртвых",
    "мертвыми": "мёртвыми",
    "теплый": "тёплый",
    "теплая": "тёплая",
    "теплое": "тёплое",
    "теплые": "тёплые",
    "теплого": "тёплого",
    "теплой": "тёплой",
    "теплым": "тёплым",
    "теплую": "тёплую",
    "теплых": "тёплых",
    "зеленый": "зелёный",
    "зеленая": "зелёная",
    "зеленое": "зелёное",
    "зеленые": "зелёные",
    "зеленого": "зелёного",
    "зеленой": "зелёной",
    "зеленым": "зелёным",
    "зеленую": "зелёную",
    "зеленых": "зелёных",
    "желтый": "жёлтый",
    "желтая": "жёлтая",
    "желтое": "жёлтое",
    "желтые": "жёлтые",
    "желтого": "жёлтого",
    "желтой": "жёлтой",
    "желтым": "жёлтым",
    "желтую": "жёлтую",
    "желтых": "жёлтых",
    "серьезный": "серьёзный",
    "серьезная": "серьёзная",
    "серьезное": "серьёзное",
    "серьезные": "серьёзные",
    "серьезного": "серьёзного",
    "серьезной": "серьёзной",
    "серьезным": "серьёзным",
    "серьезную": "серьёзную",
    "серьезных": "серьёзных",
    "серьезно": "серьёзно",
    "серьезнее": "серьёзнее",
    "серьезность": "серьёзность",
    "всерьез": "всерьёз",
    "надежный": "надёжный",
    "надежная": "надёжная",
    "надежное": "надёжное",
    "надежные": "надёжные",
    "надежного": "надёжного",
    "надежной": "надёжной",
    "надежным": "надёжным",
    "надежную": "надёжную",
    "надежных": "надёжных",
    "надежно": "надёжно",
    "безнадежный": "безнадёжный",
    "безнадежная": "безнадёжная",
    "безнадежное": "безнадёжное",
    "безнадежно": "безнадёжно",
    "дешевый": "дешёвый",
    "дешевая": "дешёвая",
    "дешевое": "дешёвое",
    "дешевые": "дешёвые",
    "дешево": "дёшево",
    "далекий": "далёкий",
    "далекая": "далёкая",
    "далекое": "далёкое",
    "далекие": "далёкие",
    "далекого": "далёкого",
    "далекой": "далёкой",
    "далеком": "далёком",
    "далеким": "далёким",
    "далекую": "далёкую",
    "далеких": "далёких",
    "далекими": "далёкими",
    # Nouns & adverbs
    "перекресток": "перекрёсток",
    "перекрестка": "перекрёстка",
    "перекрестке": "перекрёстке",
    "перекрестку": "перекрёстку",
    "перекрестком": "перекрёстком",
    "лед": "лёд",
    "полет": "полёт",
    "полета": "полёта",
    "полете": "полёте",
    "полету": "полёту",
    "полетом": "полётом",
    "полеты": "полёты",
    "полетов": "полётов",
    "счет": "счёт",
    "счету": "счёту",
    "счетом": "счётом",
    "счете": "счёте",
    "насчет": "насчёт",
    "отчет": "отчёт",
    "отчета": "отчёта",
    "отчете": "отчёте",
    "почет": "почёт",
    "расчет": "расчёт",
    "расчета": "расчёта",
    "учет": "учёт",
    "учетом": "учётом",
    "копье": "копьё",
    "острие": "остриё",
    "живьем": "живьём",
    "вдвоем": "вдвоём",
    "втроем": "втроём",
    "нипочем": "нипочём",
    "причем": "причём",
    "ребенок": "ребёнок",
    "котенок": "котёнок",
    "черт": "чёрт",
    "чертов": "чёртов",
    "чертова": "чёртова",
    "чертово": "чёртово",
    "чертовы": "чёртовы",
    "чертовом": "чёртовом",
    "чертового": "чёртового",
    "чертовой": "чёртовой",
    "чертовых": "чёртовых",
    "чертовски": "чёртовски",
    "пес": "пёс",
    "звезд": "звёзд",
    "звездам": "звёздам",
    "звездами": "звёздами",
    "звездах": "звёздах",
    "пощечина": "пощёчина",
    "решетка": "решётка",
    "решетку": "решётку",
    "решетки": "решётки",
    "веревка": "верёвка",
    "веревку": "верёвку",
    "веревки": "верёвки",
    "веревкой": "верёвкой",
    "ковер": "ковёр",
    "костер": "костёр",
    "шатер": "шатёр",
    "актер": "актёр",
    "партнер": "партнёр",
    "партнера": "партнёра",
    "партнеры": "партнёры",
    "шепот": "шёпот",
    "шепотом": "шёпотом",
    "ученый": "учёный",
    "ученого": "учёного",
    "ученому": "учёному",
    "ученым": "учёным",
    "ученые": "учёные",
    "ученых": "учёных",
    "объем": "объём",
    "объема": "объёма",
    "объемы": "объёмы",
    "подъем": "подъём",
    "подъема": "подъёма",
    "разъем": "разъём",
    "съемка": "съёмка",
    "съемки": "съёмки",
    "переплет": "переплёт",
    "налет": "налёт",
    "проем": "проём",
    "водоем": "водоём",
    "козел": "козёл",
    "орел": "орёл",
    "щелк": "щёлк",
    "щелчок": "щелчок",  # no ё - skipped
    # Unambiguous verbs
    "идет": "идёт",
    "идешь": "идёшь",
    "идем": "идём",
    "идете": "идёте",
    "пойдет": "пойдёт",
    "пойдешь": "пойдёшь",
    "пойдем": "пойдём",
    "пойдете": "пойдёте",
    "придет": "придёт",
    "придешь": "придёшь",
    "придем": "придём",
    "придете": "придёте",
    "придется": "придётся",
    "уйдет": "уйдёт",
    "уйдешь": "уйдёшь",
    "уйдем": "уйдём",
    "уйдете": "уйдёте",
    "пройдет": "пройдёт",
    "пройдешь": "пройдёшь",
    "пройдем": "пройдём",
    "дойдет": "дойдёт",
    "найдет": "найдёт",
    "найдешь": "найдёшь",
    "найдем": "найдём",
    "найдется": "найдётся",
    "произойдет": "произойдёт",
    "обойдется": "обойдётся",
    "перейдет": "перейдёт",
    "сойдет": "сойдёт",
    "сойдешь": "сойдёшь",
    "взойдет": "взойдёт",
    "снизойдет": "снизойдёт",
    "превзойдет": "превзойдёт",
    "разойдется": "разойдётся",
    "пришел": "пришёл",
    "ушел": "ушёл",
    "пошел": "пошёл",
    "прошел": "прошёл",
    "нашел": "нашёл",
    "дошел": "дошёл",
    "зашел": "зашёл",
    "вошел": "вошёл",
    "отошел": "отошёл",
    "подошел": "подошёл",
    "сошел": "сошёл",
    "превзошел": "превзошёл",
    "шел": "шёл",
    "дает": "даёт",
    "даешь": "даёшь",
    "даем": "даём",
    "даете": "даёте",
    "дается": "даётся",
    "отдает": "отдаёт",
    "передает": "передаёт",
    "предает": "предаёт",
    "продает": "продаёт",
    "создает": "создаёт",
    "придает": "придаёт",
    "удается": "удаётся",
    "остается": "остаётся",
    "остаешься": "остаёшься",
    "встает": "встаёт",
    "устает": "устаёт",
    "достает": "достаёт",
    "перестает": "перестаёт",
    "берет": "берёт",
    "берешь": "берёшь",
    "берем": "берём",
    "берете": "берёте",
    "уберет": "уберёт",
    "соберет": "соберёт",
    "доберется": "доберётся",
    "доберешься": "доберёшься",
    "бьет": "бьёт",
    "бьешь": "бьёшь",
    "бьем": "бьём",
    "убьет": "убьёт",
    "убьешь": "убьёшь",
    "убьем": "убьём",
    "убьете": "убьёте",
    "разобьет": "разобьёт",
    "добьет": "добьёт",
    "пробьет": "пробьёт",
    "пробьешь": "пробьёшь",
    "сбьет": "сбьёт",
    "пьет": "пьёт",
    "пьешь": "пьёшь",
    "льет": "льёт",
    "льется": "льётся",
    "вьется": "вьётся",
    "ждет": "ждёт",
    "ждешь": "ждёшь",
    "ждем": "ждём",
    "ждете": "ждёте",
    "подождет": "подождёт",
    "сожжет": "сожжёт",
    "жжет": "жжёт",
    "зажжет": "зажжёт",
    "умрет": "умрёт",
    "умрешь": "умрёшь",
    "умрем": "умрём",
    "умрете": "умрёте",
    "замрет": "замрёт",
    "замерзнет": "замёрзнет",
    "замерзнешь": "замёрзнешь",
    "замерз": "замёрз",
    "вернет": "вернёт",
    "вернешь": "вернёшь",
    "вернем": "вернём",
    "вернется": "вернётся",
    "вернешься": "вернёшься",
    "вернемся": "вернёмся",
    "повернет": "повернёт",
    "повернется": "повернётся",
    "обернется": "обернётся",
    "начнет": "начнёт",
    "начнешь": "начнёшь",
    "начнем": "начнём",
    "начнете": "начнёте",
    "начнется": "начнётся",
    "возьмет": "возьмёт",
    "возьмешь": "возьмёшь",
    "возьмем": "возьмём",
    "возьмете": "возьмёте",
    "поймет": "поймёт",
    "поймешь": "поймёшь",
    "поймем": "поймём",
    "поймете": "поймёте",
    "займет": "займёт",
    "займемся": "займёмся",
    "живет": "живёт",
    "живешь": "живёшь",
    "живем": "живём",
    "живете": "живёте",
    "зовет": "зовёт",
    "зовешь": "зовёшь",
    "позовет": "позовёт",
    "назовет": "назовёт",
    "назовешь": "назовёшь",
    "несет": "несёт",
    "несешь": "несёшь",
    "несем": "несём",
    "принесет": "принесёт",
    "унесет": "унесёт",
    "снесет": "снесёт",
    "понесет": "понесёт",
    "перенесет": "перенесёт",
    "разнесет": "разнесёт",
    "ведет": "ведёт",
    "ведешь": "ведёшь",
    "ведем": "ведём",
    "приведет": "приведёт",
    "уведет": "уведёт",
    "проведет": "проведёт",
    "поведет": "поведёт",
    "отведет": "отведёт",
    "спасет": "спасёт",
    "спасешь": "спасёшь",
    "спасем": "спасём",
    "упадет": "упадёт",
    "упадешь": "упадёшь",
    "попадет": "попадёт",
    "попадешь": "попадёшь",
    "пропадет": "пропадёт",
    "падет": "падёт",
    "падешь": "падёшь",
    "течет": "течёт",
    "влечет": "влечёт",
    "привлечет": "привлечёт",
    "сечет": "сечёт",
    "рассечет": "рассечёт",
    "пересечет": "пересечёт",
    "бережет": "бережёт",
    "сбережет": "сбережёт",
    "растет": "растёт",
    "врет": "врёт",
    "врешь": "врёшь",
    "рвет": "рвёт",
    "разорвет": "разорвёт",
    "порвет": "порвёт",
    "сорвет": "сорвёт",
    "оторвет": "оторвёт",
    "взорвет": "взорвёт",
    "взорвется": "взорвётся",
    "прорвет": "прорвёт",
    "прорвется": "прорвётся",
    "поет": "поёт",
    "смеется": "смеётся",
    "смеешься": "смеёшься",
    "смеемся": "смеёмся",
    "смеетесь": "смеётесь",
    "сотрет": "сотрёт",
    "сотрешь": "сотрёшь",
    "протрет": "протрёт",
    "трясет": "трясёт",
    "трясется": "трясётся",
    "потрясет": "потрясёт",
    "ревет": "ревёт",
    "плывет": "плывёт",
    "плюет": "плюёт",
    "шлет": "шлёт",
    "пришлет": "пришлёт",
    "пожнет": "пожнёт",
    "уснет": "уснёт",
    "проснется": "проснётся",
    "коснется": "коснётся",
    "прикоснется": "прикоснётся",
    "столкнется": "столкнётся",
    "столкнешься": "столкнёшься",
    "улыбнется": "улыбнётся",
    "сверкнет": "сверкнёт",
    "шагнет": "шагнёт",
    "взмахнет": "взмахнёт",
    "вздохнет": "вздохнёт",
    "отдохнет": "отдохнёт",
    "отдохнем": "отдохнём",
    "проклянет": "проклянёт",
    "обретет": "обретёт",
    "обретешь": "обретёшь",
    "обретем": "обретём",
    "приобретет": "приобретёт",
    "везет": "везёт",
    "повезет": "повезёт",
    "трех": "трёх",
    "четырех": "четырёх",
    "четвертый": "четвёртый",
    "четвертая": "четвёртая",
    "четвертое": "четвёртое",
    "четвертые": "четвёртые",
    "четвертого": "четвёртого",
    "четвертой": "четвёртой",
    "четвертому": "четвёртому",
    "четвертым": "четвёртым",
    "четвертую": "четвёртую",
    "четвертых": "четвёртых",
    "четвертыми": "четвёртыми",
    "четвертом": "четвёртом",
    "заберет": "заберёт",
    "заберешь": "заберёшь",
    "заберем": "заберём",
    "заберете": "заберёте",
    "наберет": "наберёт",
    "наберешь": "наберёшь",
    "наберем": "наберём",
    "отберет": "отберёт",
    "отберешь": "отберёшь",
    "отберем": "отберём",
    "подберет": "подберёт",
    "подберешь": "подберёшь",
    "подберется": "подберётся",
    "переберет": "переберёт",
    "разберет": "разберёт",
    "разберешь": "разберёшь",
    "разберем": "разберём",
    "разберется": "разберётся",
    "разберемся": "разберёмся",
    "разберешься": "разберёшься",
    "замерзший": "замёрзший",
    "замерзшая": "замёрзшая",
    "замерзшее": "замёрзшее",
    "замерзшие": "замёрзшие",
    "замерзшего": "замёрзшего",
    "замерзшей": "замёрзшей",
    "замерзшему": "замёрзшему",
    "замерзшим": "замёрзшим",
    "замерзшую": "замёрзшую",
    "замерзших": "замёрзших",
    "замерзшими": "замёрзшими",
    "замерзшем": "замёрзшем",
    "перевернутый": "перевёрнутый",
    "перевернутая": "перевёрнутая",
    "перевернутое": "перевёрнутое",
    "перевернутые": "перевёрнутые",
    "перевернутого": "перевёрнутого",
    "перевернутой": "перевёрнутой",
    "перевернутым": "перевёрнутым",
    "перевернутую": "перевёрнутую",
    "перевернутых": "перевёрнутых",
    "отстаешь": "отстаёшь",
    "отстает": "отстаёт",
    "отстаем": "отстаём",
    "отстаете": "отстаёте",
    "сдаешься": "сдаёшься",
    "сдается": "сдаётся",
    "сдаемся": "сдаёмся",
    "сдаетесь": "сдаётесь",
    "встаешь": "встаёшь",
    "встаем": "встаём",
    "встаете": "встаёте",
    "разойдемся": "разойдёмся",
    "разойдешься": "разойдёшься",
    "превзойдем": "превзойдём",
    "превзойдете": "превзойдёте",
    "отойдем": "отойдём",
    "отойдешь": "отойдёшь",
    "отойдет": "отойдёт",
    "отойдете": "отойдёте",
    "попадешься": "попадёшься",
    "попадется": "попадётся",
    "попадемся": "попадёмся",
    "добьешься": "добьёшься",
    "добьется": "добьётся",
    "добьемся": "добьёмся",
    "добьетесь": "добьётесь",
    "увернешься": "увернёшься",
    "увернется": "увернётся",
    "увернемся": "увернёмся",
    "коснешься": "коснёшься",
    "коснемся": "коснёмся",
    "разжевывать": "разжёвывать",
    "разжевываю": "разжёвываю",
    "разжевывает": "разжёвывает",
    "моргнешь": "моргнёшь",
    "моргнет": "моргнёт",
    "моргнем": "моргнём",
    "рискнешь": "рискнёшь",
    "рискнет": "рискнёт",
    "рискнем": "рискнём",
    "огнем": "огнём",
    "силен": "силён",
    "пожнешь": "пожнёшь",
    "пожнем": "пожнём",
    "пожнете": "пожнёте",
    "заткнет": "заткнёт",
    "заткнешь": "заткнёшь",
    "заткнется": "заткнётся",
    "выжжет": "выжжет",  # no ё - skipped
    # Bleach canon names/terms that MUST use ё
    "гецугатенсе": "Гецугатэнсё",
    "гецугатэнсе": "Гецугатэнсё",
    "кераку": "Кёраку",
    "хесубэ": "Хёсубэ",
    "хесубе": "Хёсубэ",
    "еруити": "Ёруити",
    "сокеку": "Сокёку",
    "херинмару": "Хёринмару",
    "хогьеку": "Хогьёку",
    "хиори": "Хиёри",
    "хиер": "Хиёри",  # skipped below
}
MISSING_YO_EXACT_WORDS = {k: v for k, v in MISSING_YO_EXACT_WORDS.items() if k != v and k != "хиер"}

# Unambiguous multi-word 'всё' / 'о чём' / 'в чём' contexts where 'е' is strictly wrong
MISSING_YO_PHRASES: list[tuple[re.Pattern, str]] = [
    (re.compile(r"(?<![А-Яа-яЁё])все\s+равно(?![А-Яа-яЁё])", re.I), "всё равно"),
    (re.compile(r"(?<![А-Яа-яЁё])все\s+ещ[её](?![А-Яа-яЁё])", re.I), "всё ещё"),
    (re.compile(r"(?<![А-Яа-яЁё])все\s+это(?![А-Яа-яЁё])", re.I), "всё это"),
    (re.compile(r"(?<![А-Яа-яЁё])все\s+было(?![А-Яа-яЁё])", re.I), "всё было"),
    (re.compile(r"(?<![А-Яа-яЁё])все\s+тво[её](?![А-Яа-яЁё])", re.I), "всё твоё"),
    (re.compile(r"(?<![А-Яа-яЁё])все\s+мо[её](?![А-Яа-яЁё])", re.I), "всё моё"),
    (re.compile(r"(?<![А-Яа-яЁё])все\s+сво[её](?![А-Яа-яЁё])", re.I), "всё своё"),
    (re.compile(r"(?<![А-Яа-яЁё])все\s+в\s+порядке(?![А-Яа-яЁё])", re.I), "всё в порядке"),
    (re.compile(r"(?<![А-Яа-яЁё])все\s+кончено(?![А-Яа-яЁё])", re.I), "всё кончено"),
    (re.compile(r"(?<![А-Яа-яЁё])все\s+пропало(?![А-Яа-яЁё])", re.I), "всё пропало"),
    (re.compile(r"(?<![А-Яа-яЁё])все\s+понятно(?![А-Яа-яЁё])", re.I), "всё понятно"),
    (re.compile(r"(?<![А-Яа-яЁё])все\s+ясно(?![А-Яа-яЁё])", re.I), "всё ясно"),
    (re.compile(r"(?<![А-Яа-яЁё])вот\s+и\s+все(?![А-Яа-яЁё])", re.I), "вот и всё"),
    (re.compile(r"(?<![А-Яа-яЁё])это\s+(?:не\s+)?все(?![А-Яа-яЁё])", re.I), "это (не) всё"),
    (re.compile(r"(?<![А-Яа-яЁё])во\s+всем(?![А-Яа-яЁё])", re.I), "во всём"),
    (re.compile(r"(?<![А-Яа-яЁё])обо\s+всем(?![А-Яа-яЁё])", re.I), "обо всём"),
    (re.compile(r"(?<![А-Яа-яЁё])при\s+всем(?![А-Яа-яЁё])", re.I), "при всём"),
    (re.compile(r"(?<![А-Яа-яЁё])все-таки(?![А-Яа-яЁё])", re.I), "всё-таки"),
    (re.compile(r"(?<![А-Яа-яЁё])все\s+же(?![А-Яа-яЁё])", re.I), "всё же"),
    (re.compile(r"(?<![А-Яа-яЁё])все,\s*что(?![А-Яа-яЁё])", re.I), "всё, что"),
    (re.compile(r"(?<![А-Яа-яЁё])все\s+больше(?![А-Яа-яЁё])", re.I), "всё больше"),
    (re.compile(r"(?<![А-Яа-яЁё])все\s+меньше(?![А-Яа-яЁё])", re.I), "всё меньше"),
    (re.compile(r"(?<![А-Яа-яЁё])все\s+сильнее(?![А-Яа-яЁё])", re.I), "всё сильнее"),
    (re.compile(r"(?<![А-Яа-яЁё])все\s+слабее(?![А-Яа-яЁё])", re.I), "всё слабее"),
    (re.compile(r"(?<![А-Яа-яЁё])все\s+быстрее(?![А-Яа-яЁё])", re.I), "всё быстрее"),
    (re.compile(r"(?<![А-Яа-яЁё])все\s+дальше(?![А-Яа-яЁё])", re.I), "всё дальше"),
    (re.compile(r"(?<![А-Яа-яЁё])все\s+ближе(?![А-Яа-яЁё])", re.I), "всё ближе"),
    (re.compile(r"(?<![А-Яа-яЁё])все\s+хуже(?![А-Яа-яЁё])", re.I), "всё хуже"),
    (re.compile(r"(?<![А-Яа-яЁё])все\s+лучше(?![А-Яа-яЁё])", re.I), "всё лучше"),
    (re.compile(r"(?<![А-Яа-яЁё])о\s+чем(?![А-Яа-яЁё])", re.I), "о чём"),
    (re.compile(r"(?<![А-Яа-яЁё])в\s+чем(?![А-Яа-яЁё])", re.I), "в чём"),
    (re.compile(r"(?<![А-Яа-яЁё])на\s+чем(?![А-Яа-яЁё])", re.I), "на чём"),
    (re.compile(r"(?<![А-Яа-яЁё])при\s+чем(?![А-Яа-яЁё])", re.I), "при чём"),
    (re.compile(r"(?<![А-Яа-яЁё])какого\s+черта(?![А-Яа-яЁё])", re.I), "какого чёрта"),
    (re.compile(r"(?<![А-Яа-яЁё])к\s+черту(?![А-Яа-яЁё])", re.I), "к чёрту"),
    (re.compile(r"(?<![А-Яа-яЁё])ни\s+при\s+чем(?![А-Яа-яЁё])", re.I), "ни при чём"),
    (re.compile(r"(?<![А-Яа-яЁё])не\s+при\s+чем(?![А-Яа-яЁё])", re.I), "ни при чём"),
]


@dataclass
class Issue:
    severity: str  # "error" | "warning"
    code: str
    file: str
    key: str
    message: str
    en: str = ""
    ru: str = ""


def strip_all_tags(s: str) -> str:
    s = ANY_ANGLE_TAG_RE.sub(" ", s)
    s = BRACKET_TAG_RE.sub(" ", s)
    s = PRINTF_RE.sub(" ", s)
    s = re.sub(r"https?://\S+", " ", s)
    return s


def is_neutral_en(en: str) -> bool:
    """Return True if EN contains no translatable English words (numbers, symbols, neutral abbrs)."""
    c = strip_all_tags(en).strip()
    if not c:
        return True
    words = LAT_WORD_RE.findall(c)
    if not words:
        return True
    for w in words:
        wu = w.upper()
        if len(w) <= 1:
            continue
        if wu in ALLOWED_LATIN_TOKENS:
            continue
        if re.fullmatch(r"[IVXLCDM]+", w):
            continue
        if re.fullmatch(r"[A-Za-z]\d+|\d+[A-Za-z]+|\d+(?:\.\d+)?[a-zA-Z]*", w):
            continue
        return False
    return True


def load_forbidden_rules(glossary_path: Path) -> list[tuple[re.Pattern, str, str]]:
    if glossary_path.is_file():
        gl = json.loads(glossary_path.read_text(encoding="utf-8"))
        rules = []
        for item in gl.get("forbidden_mistranslations", []):
            rules.append((re.compile(item["pattern"], re.I), item["canonical"], item.get("reason", "")))
        return rules
    # Fallback minimal rules
    return [
        (re.compile(r"\bрэйси\b", re.I), "духовные частицы", "Official term for Reishi"),
        (re.compile(r"\bшинигами\b", re.I), "Синигами", "Official canon"),
        (re.compile(r"\bзанпакт\w*", re.I), "Дзанпакто", "Official canon"),
        (re.compile(r"\bшика[йяею]\b", re.I), "Сикай", "Official canon"),
        (re.compile(r"\bшунпо\b", re.I), "Хохо / Мгновенный шаг", "Official term"),
    ]


class TranslationValidator:
    def __init__(
        self,
        translations_dir: Path,
        exports_dir: Path,
        glossary_path: Path,
        allow_missing_files: bool = False,
    ) -> None:
        self.translations_dir = translations_dir
        self.exports_dir = exports_dir
        self.glossary_path = glossary_path
        self.allow_missing_files = allow_missing_files
        self.forbidden_rules = load_forbidden_rules(glossary_path)
        self.font00_adv = load_font00_advances(DEFAULT_FONT00_PATH)
        self.spots_overheads = load_spots_line_overheads(DEFAULT_SPOTS_CACHE_PATH)
        self.issues: list[Issue] = []
        self.coverage: dict[str, dict[str, Any]] = {}

    def check_max_utf8_bytes(
        self,
        file_label: str,
        key: str,
        text: Any,
        max_bytes: int,
        struct_desc: str,
        en: str = "",
        measured_bytes: int | None = None,
    ) -> None:
        if not isinstance(text, str):
            return
        b = len(text.encode("utf-8")) if measured_bytes is None else measured_bytes
        if b > max_bytes:
            self.add_issue(
                "error",
                "struct_byte_overflow",
                file_label,
                key,
                f"UTF-8 byte length {b}B exceeds {max_bytes}B cap ({struct_desc})",
                en,
                text,
            )

    def check_dcbossrush_codepoints(
        self,
        file_label: str,
        key: str,
        text: Any,
        en: str = "",
    ) -> None:
        if not isinstance(text, str):
            return
        bad = sorted({f"{ch!r}(U+{ord(ch):04X})" for ch in text if ord(ch) > 0x4FF})
        if bad:
            self.add_issue(
                "error",
                "dcbossrush_codepoint_gt_04ff",
                file_label,
                key,
                f"dcbossrush bitmap font supports <= U+04FF; found {', '.join(bad[:6])}",
                en,
                text,
            )

    def add_issue(
        self,
        severity: str,
        code: str,
        file_label: str,
        key: str,
        message: str,
        en: str = "",
        ru: str = "",
    ) -> None:
        self.issues.append(
            Issue(
                severity=severity,
                code=code,
                file=file_label,
                key=key,
                message=message,
                en=en[:160],
                ru=ru[:160],
            )
        )

    # ---------------------------------------------------------------------
    # PER-ENTRY QUALITY CHECKS
    # ---------------------------------------------------------------------
    def validate_pair(
        self,
        file_label: str,
        key: str,
        en: str,
        ru: Any,
        *,
        forbid_pipe: bool = False,
        forbid_newline: bool = False,
        check_printf: bool = False,
        check_trailing_colon: bool = False,
        check_escaped_nl_balance: bool = False,
        check_multiline_cat: bool = False,
        allow_same_as_en: bool = False,
        trim_trailing_space_check: bool = False,
    ) -> None:
        if not isinstance(ru, str):
            self.add_issue("error", "non_string_value", file_label, key, f"Expected string, got {type(ru).__name__}", en, str(ru))
            return
        if en.strip() and not ru.strip():
            self.add_issue("error", "empty_translation", file_label, key, "Translation is empty", en, ru)
            return

        if trim_trailing_space_check and ru != ru.rstrip(" "):
            self.add_issue("error", "trailing_padding_spaces", file_label, key, "Trailing padding spaces should be trimmed", en, ru)

        # 1. Angle tags (<scale>, <color>, <rep>, etc.)
        en_angle = Counter(ANY_ANGLE_TAG_RE.findall(en))
        ru_angle = Counter(ANY_ANGLE_TAG_RE.findall(ru))
        if en_angle != ru_angle:
            self.add_issue(
                "error",
                "tag_mismatch_angle",
                file_label,
                key,
                f"Angle tags mismatch: EN={dict(en_angle)} vs RU={dict(ru_angle)}",
                en,
                ru,
            )

        # 2. Bracket engine tags ([ps5_*], [BtlBtn_*], [var *])
        en_br = Counter(BRACKET_TAG_RE.findall(en))
        ru_br = Counter(BRACKET_TAG_RE.findall(ru))
        if en_br != ru_br:
            self.add_issue(
                "error",
                "tag_mismatch_bracket",
                file_label,
                key,
                f"Bracket tags mismatch: EN={dict(en_br)} vs RU={dict(ru_br)}",
                en,
                ru,
            )

        # 3. Printf format specifiers (strict ordered match when check_printf is enabled)
        if check_printf:
            en_pf = PRINTF_RE.findall(en)
            ru_pf = PRINTF_RE.findall(ru)
            if en_pf != ru_pf:
                self.add_issue(
                    "error",
                    "printf_mismatch",
                    file_label,
                    key,
                    f"Printf specifiers mismatch: EN={en_pf} vs RU={ru_pf}",
                    en,
                    ru,
                )

        # 4. Pipe '|' checks
        if forbid_pipe:
            if "|" in ru:
                self.add_issue("error", "forbidden_pipe", file_label, key, "Russian text contains forbidden '|' field delimiter", en, ru)
        else:
            if en.count("|") != ru.count("|"):
                self.add_issue(
                    "error",
                    "pipe_count_mismatch",
                    file_label,
                    key,
                    f"Pipe '|' count mismatch: EN={en.count('|')} vs RU={ru.count('|')}",
                    en,
                    ru,
                )

        # 5. Newline checks
        if forbid_newline:
            if "\n" in ru or "\r" in ru:
                self.add_issue("error", "forbidden_raw_newline", file_label, key, "Raw newline not allowed in single-line directive", en, ru)
        if check_escaped_nl_balance:
            if "\n" in ru or "\r" in ru:
                self.add_issue("error", "forbidden_raw_newline", file_label, key, "Use literal \\n escape, not raw newline", en, ru)
            en_enl = en.count("\\n")
            ru_enl = ru.count("\\n")
            if en_enl > 0 and ru_enl == 0:
                self.add_issue("warning", "escaped_newline_lost", file_label, key, f"EN has {en_enl} literal \\n escapes, RU has 0", en, ru)
        if check_multiline_cat:
            en_lines = en.replace("\r\n", "\n").count("\n")
            ru_lines = ru.replace("\r\n", "\n").count("\n")
            if en_lines >= 3 and ru_lines == 0:
                self.add_issue("error", "newline_collapsed", file_label, key, f"EN has {en_lines+1} lines, RU collapsed to 1 line", en, ru)
            elif abs(en_lines - ru_lines) > max(2, en_lines):
                self.add_issue("warning", "newline_imbalance", file_label, key, f"Newline count differs significantly: EN={en_lines} vs RU={ru_lines}", en, ru)

        # 6. Trailing colon heading preservation (balance_changes.txt)
        if check_trailing_colon and en.rstrip().endswith(":") and not ru.rstrip().endswith(":"):
            self.add_issue("error", "missing_heading_colon", file_label, key, "Heading line must preserve trailing ':' (replay.dll yellow header detection)", en, ru)

        # 7. Glossary compliance (forbidden mistranslations)
        clean_ru = strip_all_tags(ru)
        for pat, canon, reason in self.forbidden_rules:
            m = pat.search(clean_ru)
            if m:
                self.add_issue(
                    "error",
                    "glossary_violation",
                    file_label,
                    key,
                    f"Forbidden term '{m.group(0)}' -> use '{canon}' ({reason})",
                    en,
                    ru,
                )

        # Context-specific glossary checks
        clean_en_low = strip_all_tags(en).lower()
        clean_ru_low = clean_ru.lower()
        if "soul reaper" in clean_en_low and re.search(r"\bжнец\w*\s+душ", clean_ru_low):
            self.add_issue("error", "glossary_violation", file_label, key, "Use 'Синигами' instead of 'жнец душ' for Soul Reaper", en, ru)
        if re.search(r"\bcpu\s+lv\.", clean_en_low) and "компьютер" not in clean_ru_low:
            self.add_issue("error", "glossary_violation", file_label, key, "CPU Lv.X must use official 'Компьютер ур. X'", en, ru)

        # 8. Normative Russian 'ё'/'Ё' check
        for m_w in RU_WORD_RE.finditer(clean_ru):
            w = m_w.group(0)
            wl = w.lower()
            if wl in MISSING_YO_EXACT_WORDS:
                self.add_issue(
                    "error",
                    "missing_yo",
                    file_label,
                    key,
                    f"Missing normative 'ё': '{w}' -> '{MISSING_YO_EXACT_WORDS[wl]}'",
                    en,
                    ru,
                )
        for p_re, suggestion in MISSING_YO_PHRASES:
            for m_p in p_re.finditer(clean_ru):
                # Guard: stressed-не "не́ о чем / не́ в чем / не́ на чем" legitimately has NO 'ё'!
                if suggestion in ("о чём", "в чём", "на чём"):
                    prefix = clean_ru[: m_p.start()]
                    if re.search(r"(?<![А-Яа-яЁё])не\s+$", prefix, re.I):
                        continue
                self.add_issue(
                    "error",
                    "missing_yo_phrase",
                    file_label,
                    key,
                    f"Missing normative 'ё' in phrase '{m_p.group(0)}' -> '{suggestion}'",
                    en,
                    ru,
                )

        # 8b. Mixed Latin/Cyrillic homoglyph check (e.g. Latin 'C' inside 'Cуйгэцу')
        for m_mix in re.finditer(r"[A-Za-zА-Яа-яЁё]+", clean_ru):
            tok = m_mix.group(0)
            if re.search(r"[A-Za-z]", tok) and re.search(r"[А-Яа-яЁё]", tok):
                self.add_issue(
                    "error",
                    "mixed_script_homoglyph",
                    file_label,
                    key,
                    f"Mixed Latin/Cyrillic characters in token {tok!r}",
                    en,
                    ru,
                )

        # 9. Untranslated English leak check
        if not allow_same_as_en and not is_neutral_en(en):
            if ru.strip() == en.strip():
                self.add_issue("error", "untranslated_same_as_en", file_label, key, "Translation is identical to English source", en, ru)
            elif not CYR_RE.search(clean_ru):
                self.add_issue("error", "no_cyrillic", file_label, key, "Required Russian translation contains no Cyrillic characters", en, ru)
            else:
                # Check leaked English words in Cyrillic text
                en_words = {w.lower() for w in LAT_WORD_RE.findall(strip_all_tags(en))}
                ru_lat = LAT_WORD_RE.findall(clean_ru)
                leaked = []
                for w in ru_lat:
                    wu = w.upper()
                    if len(w) <= 2 or wu in ALLOWED_LATIN_TOKENS:
                        continue
                    if re.fullmatch(r"[IVXLCDM]+|\d+[A-Za-z]+|[A-Za-z]\d+", w):
                        continue
                    if w.lower() in en_words:
                        leaked.append(w)
                if len(leaked) >= 2:
                    self.add_issue(
                        "error",
                        "partial_english_leak",
                        file_label,
                        key,
                        f"Untranslated English words leaked into RU: {leaked}",
                        en,
                        ru,
                    )
                elif len(leaked) == 1 and len(leaked[0]) >= 5:
                    # Single long shared word: warn (could be rare proper name / song / technique)
                    self.add_issue(
                        "warning",
                        "possible_english_word",
                        file_label,
                        key,
                        f"Latin word shared with EN in RU: {leaked[0]!r}",
                        en,
                        ru,
                    )

    # ---------------------------------------------------------------------
    # 1. VALIDATE cat_overrides.json vs 01_text_cat_untranslated.csv
    # ---------------------------------------------------------------------
    def validate_cat_overrides(self) -> None:
        fpath = self.translations_dir / "cat_overrides.json"
        label = "cat_overrides.json"
        csv_path = self.exports_dir / "01_text_cat_untranslated.csv"
        rows = list(csv.DictReader(csv_path.open("r", encoding="utf-8-sig", newline="")))

        mandatory_rows = []
        forbidden_keys: dict[str, dict] = {}
        mandatory_key_set: set[tuple[str, str]] = set()
        for r in rows:
            k = r["key"]
            cat = r["category"]
            if is_forbidden_cat_key(k) or cat in DO_NOT_TRANSLATE_CAT_CATEGORIES:
                forbidden_keys[(r["source_file"], k)] = r
            else:
                mandatory_rows.append(r)
                mandatory_key_set.add((r["source_file"], k))

        if not fpath.is_file():
            self.coverage[label] = {"present": False, "covered": 0, "required": len(mandatory_rows)}
            if not self.allow_missing_files:
                self.add_issue("error", "missing_file", label, "*", f"Missing translation file: {fpath}")
            return

        data = json.loads(fpath.read_text(encoding="utf-8"))
        file_map = data.get("files", data) if isinstance(data, dict) else {}

        # Check no forbidden song/license/graphic-header/*_english key was translated (CSV + direct scan)
        flagged_forb: set[tuple[str, str]] = set()
        for src_file, fdict in file_map.items():
            if not isinstance(fdict, dict):
                continue
            for k, val in fdict.items():
                if is_forbidden_cat_key(k):
                    row = forbidden_keys.get((src_file, k))
                    orig_en = row["en_US"] if row else ""
                    if isinstance(val, str) and (not orig_en or val.strip() != orig_en.strip()):
                        flagged_forb.add((src_file, k))
                        self.add_issue(
                            "error",
                            "translated_forbidden_cat_key",
                            label,
                            f"{src_file}:{k}",
                            f"DO-NOT-TRANSLATE key '{k}' (prefix/suffix rule) must not be translated!",
                            orig_en,
                            val,
                        )
                # C-struct byte cap: dcbossrush.dll loot toast talisman name = char[64] (<= 63B UTF-8)
                if k.startswith("HAKUREIFU_NAME_"):
                    self.check_max_utf8_bytes(
                        label,
                        f"{src_file}:{k}",
                        val,
                        CAP_HAKUREIFU_NAME_BYTES,
                        "dcbossrush.dll loot toast char[64]",
                    )
                    self.check_dcbossrush_codepoints(label, f"{src_file}:{k}", val)
                # Validate extra non-CSV vanilla overrides (e.g. shortened vanilla HAKUREIFU_NAME_*)
                if (src_file, k) not in mandatory_key_set and (src_file, k) not in flagged_forb and not is_forbidden_cat_key(k):
                    self.validate_pair(
                        label,
                        f"{src_file}:{k}",
                        val if isinstance(val, str) else "",
                        val,
                        allow_same_as_en=True,
                    )
        for (src_file, k), row in forbidden_keys.items():
            if (src_file, k) in flagged_forb:
                continue
            fdict = file_map.get(src_file, {})
            if isinstance(fdict, dict) and k in fdict:
                val = fdict[k]
                if isinstance(val, str) and val.strip() != row["en_US"].strip():
                    self.add_issue(
                        "error",
                        "translated_forbidden_cat_key",
                        label,
                        f"{src_file}:{k}",
                        f"DO-NOT-TRANSLATE category '{row['category']}' was translated!",
                        row["en_US"],
                        val,
                    )

        # Check all mandatory keys are covered and valid
        covered = 0
        trim_keys = {"cos_name_pl001_01", "cos_name_pl007_01", "cos_name_pl012_04"}
        for r in mandatory_rows:
            src_file = r["source_file"]
            k = r["key"]
            en = r["en_US"]
            fdict = file_map.get(src_file, {})
            if not isinstance(fdict, dict) or k not in fdict:
                self.add_issue(
                    "error",
                    "missing_coverage",
                    label,
                    f"{src_file}:{k}",
                    f"Missing mandatory .cat key ({r['origin']}/{r['category']}/{r['priority']})",
                    en,
                    "",
                )
                continue
            covered += 1
            self.validate_pair(
                label,
                f"{src_file}:{k}",
                en,
                fdict[k],
                check_printf=True,
                check_multiline_cat=True,
                trim_trailing_space_check=(k in trim_keys or k.startswith("COMMON_CHARANAME_EN_")),
            )

        self.coverage[label] = {
            "present": True,
            "covered": covered,
            "required": len(mandatory_rows),
            "forbidden_excluded_checked": len(forbidden_keys),
            "pct": round(100.0 * covered / len(mandatory_rows), 2) if mandatory_rows else 100.0,
        }

    # ---------------------------------------------------------------------
    # 2. VALIDATE dll_ui_dict.json vs 04_dll_ui_strings.csv
    # ---------------------------------------------------------------------
    def validate_dll_ui(self) -> None:
        fpath = self.translations_dir / "dll_ui_dict.json"
        label = "dll_ui_dict.json"
        csv_path = self.exports_dir / "04_dll_ui_strings.csv"
        rows = list(csv.DictReader(csv_path.open("r", encoding="utf-8-sig", newline="")))

        if not fpath.is_file():
            self.coverage[label] = {"present": False, "covered": 0, "required": len(rows)}
            if not self.allow_missing_files:
                self.add_issue("error", "missing_file", label, "*", f"Missing translation file: {fpath}")
            return

        data = json.loads(fpath.read_text(encoding="utf-8"))
        exact = data.get("exact", {}) or {}
        templates_raw = data.get("templates", []) or []
        per_dll = data.get("per_dll_overrides", {}) or {}
        skip_raw = data.get("skip_debug_verified", []) or []

        # Index templates by pattern (and optional dll)
        tmpl_by_pat: dict[str, dict] = {}
        tmpl_by_dll_pat: dict[tuple[str, str], dict] = {}
        for t in templates_raw:
            if isinstance(t, dict) and "pattern" in t:
                pat = t["pattern"]
                dll_n = t.get("dll", "")
                tmpl_by_pat[pat] = t
                if dll_n:
                    tmpl_by_dll_pat[(Path(dll_n).name.lower(), pat)] = t

        # Index skip_debug_verified (supports list[str], list[dict], or dict[str, str])
        skip_set: set[str] = set()
        if isinstance(skip_raw, dict):
            skip_set.update(skip_raw.keys())
        elif isinstance(skip_raw, list):
            for item in skip_raw:
                if isinstance(item, str):
                    skip_set.add(item)
                elif isinstance(item, dict):
                    for field in ("en", "en_US", "text", "string", "pattern", "key"):
                        if field in item and isinstance(item[field], str):
                            skip_set.add(item[field])
                            break

        # Validate every entry in exact, templates, per_dll_overrides
        seen_pairs: set[tuple[str, str]] = set()
        for en, ru in exact.items():
            seen_pairs.add(("exact", en))
            self.validate_pair(
                label,
                f"exact:{en[:50]}",
                en,
                ru,
                check_printf=True,
                allow_same_as_en=is_neutral_en(en),
            )
        for idx, t in enumerate(templates_raw):
            if isinstance(t, dict) and "pattern" in t and "ru" in t:
                self.validate_pair(
                    label,
                    f"template[{idx}]:{t['pattern'][:50]}",
                    t["pattern"],
                    t["ru"],
                    check_printf=True,
                    allow_same_as_en=is_neutral_en(t["pattern"]),
                )
        for dll_k, mapping in per_dll.items():
            if isinstance(mapping, dict):
                for en, ru in mapping.items():
                    self.validate_pair(
                        label,
                        f"override:{dll_k}:{en[:40]}",
                        en,
                        ru,
                        check_printf=True,
                        allow_same_as_en=is_neutral_en(en),
                    )

        # Coverage check against 04_dll_ui_strings.csv
        dcb_ovr = per_dll.get("dcbossrush.dll", {}) if isinstance(per_dll.get("dcbossrush.dll"), dict) else {}
        dcb_csv_ens = {r["en_US"] for r in rows if Path(r["source_file"]).name.lower() == "dcbossrush.dll"}

        # Phase 7: dcbossrush.dll bitmap font codepoint check (<= U+04FF)
        for en, ru in dcb_ovr.items():
            self.check_dcbossrush_codepoints(label, f"override:dcbossrush.dll:{en[:40]}", ru, en)
        for en in dcb_csv_ens:
            if en not in dcb_ovr and en in exact:
                self.check_dcbossrush_codepoints(label, f"exact:{en[:50]}", exact[en], en)
        for idx, t in enumerate(templates_raw):
            if isinstance(t, dict) and Path(t.get("dll", "")).name.lower() == "dcbossrush.dll":
                pat = t.get("pattern", "")
                ru = t.get("ru", "")
                self.check_dcbossrush_codepoints(label, f"template[{idx}]:{pat[:50]}", ru, pat)
                if pat == "%sinto %s":
                    self.add_issue(
                        "error",
                        "greedy_template_hijack",
                        label,
                        f"template[{idx}]:%sinto %s",
                        "Overly greedy '%sinto %s' template hijacks standalone portal descriptions!",
                        pat,
                        ru,
                    )
                if pat in DCBR_SOUND_TEMPLATES and isinstance(ru, str):
                    sample_off = ru.replace("%s", "Выкл.")
                    self.check_max_utf8_bytes(
                        label,
                        f"template[{idx}]:{pat}",
                        sample_off,
                        CAP_DCBR_SOUND_POPUP_BYTES,
                        "dcbossrush.dll Sound popup char[32] (with 'Выкл.')",
                        pat,
                    )

        # Phase 7: dcbossrush.dll effective character name cap (<= 47B UTF-8, char[48])
        for en in sorted(DCBR_CHAR_NAME_KEYS):
            if en in dcb_ovr or en in exact:
                eff = dcb_ovr.get(en, exact.get(en))
                self.check_max_utf8_bytes(
                    label,
                    f"dcbossrush_char:{en}",
                    eff,
                    CAP_DCBR_TITLE_BYTES,
                    "dcbossrush.dll fighter name char[48] (add per_dll_overrides['dcbossrush.dll'])",
                    en,
                )

        # Phase 7: dcbossrush.dll Sound popup cap (<= 31B UTF-8, char[4][32] non-NUL)
        for base_k in DCBR_SOUND_BASE_LABELS:
            if base_k in dcb_ovr or base_k in exact:
                eff = dcb_ovr.get(base_k, exact.get(base_k))
                if isinstance(eff, str):
                    self.check_max_utf8_bytes(
                        label,
                        f"dcbossrush_sound_label:{base_k}",
                        eff,
                        CAP_DCBR_SOUND_POPUP_BYTES,
                        "dcbossrush.dll Sound popup char[32] base label",
                        base_k,
                    )
                    self.check_max_utf8_bytes(
                        label,
                        f"dcbossrush_sound_slot:{base_k}",
                        f"{eff}: Выкл.",
                        CAP_DCBR_SOUND_POPUP_BYTES,
                        "dcbossrush.dll Sound popup char[32] slot ('<label>: Выкл.')",
                        f"{base_k}: Off",
                    )
        for tog_k in DCBR_SOUND_TOGGLE_KEYS:
            if tog_k in dcb_ovr or tog_k in exact:
                eff = dcb_ovr.get(tog_k, exact.get(tog_k))
                self.check_max_utf8_bytes(
                    label,
                    f"dcbossrush_sound:{tog_k}",
                    eff,
                    CAP_DCBR_SOUND_POPUP_BYTES,
                    "dcbossrush.dll Sound popup char[32] toggle string",
                    tog_k,
                )

        covered_translated = 0
        covered_skipped = 0
        for r in rows:
            en = r["en_US"]
            src_rel = r["source_file"]
            dll_base = Path(src_rel).name
            dll_low = dll_base.lower()

            matched = False
            # Check per_dll_overrides
            for dk, dm in per_dll.items():
                if isinstance(dm, dict) and (dk == src_rel or Path(dk).name.lower() == dll_low):
                    if en in dm:
                        matched = True
                        break
            if not matched and en in exact:
                matched = True
            if not matched and ((dll_low, en) in tmpl_by_dll_pat or en in tmpl_by_pat):
                matched = True

            if matched:
                covered_translated += 1
            elif en in skip_set or r["key"] in skip_set:
                covered_skipped += 1
            else:
                self.add_issue(
                    "error",
                    "missing_coverage",
                    label,
                    f"{dll_base}:{r['key']}",
                    f"DLL UI string not in exact/templates/per_dll_overrides/skip_debug_verified ({r['priority']})",
                    en,
                    "",
                )

        total_acc = covered_translated + covered_skipped
        self.coverage[label] = {
            "present": True,
            "covered": total_acc,
            "translated": covered_translated,
            "skip_debug_verified": covered_skipped,
            "required": len(rows),
            "pct": round(100.0 * total_acc / len(rows), 2) if rows else 100.0,
        }

    # ---------------------------------------------------------------------
    # 3. VALIDATE ALL 10 rebalance_txt/*.json vs 02 & 03 CSVs
    # ---------------------------------------------------------------------
    def _load_rb_json(self, filename: str, required_count: int) -> dict | None:
        fpath = self.translations_dir / "rebalance_txt" / filename
        label = f"rebalance_txt/{filename}"
        if not fpath.is_file():
            self.coverage[label] = {"present": False, "covered": 0, "required": required_count}
            if not self.allow_missing_files:
                self.add_issue("error", "missing_file", label, "*", f"Missing translation file: {fpath}")
            return None
        return json.loads(fpath.read_text(encoding="utf-8"))

    def validate_rebalance_txt(self, only: str | None = None) -> None:
        csv02_rows = list(
            csv.DictReader((self.exports_dir / "02_rebalance_menus_and_adventure.csv").open("r", encoding="utf-8-sig", newline=""))
        )
        by_src02: dict[str, list[dict]] = defaultdict(list)
        for r in csv02_rows:
            by_src02[r["source_file"]].append(r)

        # 3.1 balance_changes.json
        if not only or only in ("rebalance_txt", "balance_changes"):
            src = "ReBalanceOfSouls/balance_changes.txt"
            rows = by_src02[src]
            data = self._load_rb_json("balance_changes.json", len(rows))
            if data is not None:
                label = "rebalance_txt/balance_changes.json"
                entries = data.get("entries", {})
                covered = 0
                for r in rows:
                    en = r["en_US"]
                    if en not in entries:
                        self.add_issue("error", "missing_coverage", label, r["key"], "Missing balance_changes line", en)
                        continue
                    covered += 1
                    self.validate_pair(
                        label,
                        r["key"],
                        en,
                        entries[en],
                        forbid_newline=True,
                        check_trailing_colon=True,
                        allow_same_as_en=is_neutral_en(en),
                    )
                self.coverage[label] = {"present": True, "covered": covered, "required": len(rows), "pct": round(100.0 * covered / len(rows), 2)}

        # 3.2 gamemodes_rules.json
        if not only or only in ("rebalance_txt", "gamemodes_rules"):
            src = "ReBalanceOfSouls/gamemodes_rules.txt"
            rows = by_src02[src]
            data = self._load_rb_json("gamemodes_rules.json", len(rows))
            if data is not None:
                label = "rebalance_txt/gamemodes_rules.json"
                entries = data.get("entries", {})
                covered = 0
                for r in rows:
                    en = r["en_US"]
                    if en not in entries:
                        self.add_issue("error", "missing_coverage", label, r["key"], "Missing gamemodes_rules line", en)
                        continue
                    covered += 1
                    self.validate_pair(
                        label,
                        r["key"],
                        en,
                        entries[en],
                        forbid_newline=True,
                        check_trailing_colon=True,
                        allow_same_as_en=is_neutral_en(en),
                    )
                self.coverage[label] = {"present": True, "covered": covered, "required": len(rows), "pct": round(100.0 * covered / len(rows), 2)}

        # 3.3 gamemodes.json
        if not only or only in ("rebalance_txt", "gamemodes"):
            src = "ReBalanceOfSouls/gamemodes.txt"
            rows = by_src02[src]
            data = self._load_rb_json("gamemodes.json", len(rows))
            if data is not None:
                label = "rebalance_txt/gamemodes.json"
                entries = data.get("entries", {})
                covered = 0
                for r in rows:
                    en = r["en_US"]
                    if en not in entries:
                        self.add_issue("error", "missing_coverage", label, r["key"], "Missing gamemodes entry", en)
                        continue
                    covered += 1
                    self.validate_pair(
                        label,
                        r["key"],
                        en,
                        entries[en],
                        forbid_newline=True,
                        allow_same_as_en=is_neutral_en(en),
                    )
                self.coverage[label] = {"present": True, "covered": covered, "required": len(rows), "pct": round(100.0 * covered / len(rows), 2)}

        # 3.4 model_gallery.json
        if not only or only in ("rebalance_txt", "model_gallery"):
            src = "ReBalanceOfSouls/model_gallery.txt"
            rows = by_src02[src]
            data = self._load_rb_json("model_gallery.json", len(rows))
            if data is not None:
                label = "rebalance_txt/model_gallery.json"
                model_names = data.get("model_names", {})
                descs = data.get("descs", {})
                forms = data.get("forms", {})
                poses = data.get("poses", {})
                covered = 0
                for r in rows:
                    en = r["en_US"]
                    k = r["key"]
                    cat = r["category"]
                    if cat == "model_gallery_form":
                        mapping = forms
                        is_desc = False
                    elif cat == "model_gallery_pose":
                        mapping = poses
                        is_desc = False
                    elif ":desc" in k:
                        mapping = descs
                        is_desc = True
                    else:
                        mapping = model_names
                        is_desc = False
                    if en not in mapping:
                        self.add_issue("error", "missing_coverage", label, k, f"Missing model_gallery entry ({cat})", en)
                        continue
                    covered += 1
                    self.validate_pair(
                        label,
                        k,
                        en,
                        mapping[en],
                        forbid_newline=True,
                        check_escaped_nl_balance=is_desc,
                        allow_same_as_en=is_neutral_en(en),
                    )
                self.coverage[label] = {"present": True, "covered": covered, "required": len(rows), "pct": round(100.0 * covered / len(rows), 2)}

        # 3.5 dcbossrush_core.json
        if not only or only in ("rebalance_txt", "dcbossrush_core"):
            rows_br = by_src02["ReBalanceOfSouls/dcbossrush.txt"]
            rows_ev = by_src02["ReBalanceOfSouls/dcbossrush_adv_events.txt"]
            total_req = len(rows_br) + len(rows_ev)
            data = self._load_rb_json("dcbossrush_core.json", total_req)
            if data is not None:
                label = "rebalance_txt/dcbossrush_core.json"
                files_d = data.get("files", {})
                br_d = files_d.get("ReBalanceOfSouls/dcbossrush.txt", {})
                ev_d = files_d.get("ReBalanceOfSouls/dcbossrush_adv_events.txt", {})
                covered = 0
                for r in rows_br:
                    en = r["en_US"]
                    k = r["key"]
                    parts = k.split(":")
                    dtype = parts[0]
                    if dtype in ("ex_desc", "ex_name"):
                        item_id = parts[1]
                        sub = br_d.get(dtype, {})
                        ru = sub.get(item_id) if item_id in sub else sub.get(en)
                    else:
                        sub = br_d.get("sa_course", {})
                        ru = sub.get(en)
                    if ru is None:
                        self.add_issue("error", "missing_coverage", label, k, f"Missing dcbossrush.txt {dtype}", en)
                        continue
                    covered += 1
                    self.validate_pair(label, k, en, ru, forbid_newline=True, allow_same_as_en=is_neutral_en(en))
                    self.check_dcbossrush_codepoints(label, k, ru, en)
                    if dtype == "ex_desc" and isinstance(ru, str):
                        full_line = f"ex_desc {parts[1]} {ru}"
                        self.check_max_utf8_bytes(
                            label,
                            k,
                            ru,
                            CAP_DCBR_EX_DESC_LINE_BYTES,
                            f"dcbossrush.txt fgets char[256] (full line 'ex_desc {parts[1]} <ru>')",
                            en,
                            measured_bytes=len(full_line.encode("utf-8")),
                        )
                    elif dtype in ("ex_name", "sa_course"):
                        self.check_max_utf8_bytes(label, k, ru, CAP_DCBR_TITLE_BYTES, f"dcbossrush.txt {dtype} char[48]", en)

                for r in rows_ev:
                    en = r["en_US"]
                    k = r["key"]
                    parts = k.split(":")
                    fld = parts[1] if len(parts) >= 2 else ""
                    sub = ev_d.get(fld, {})
                    ru = sub.get(en)
                    if ru is None:
                        self.add_issue("error", "missing_coverage", label, k, f"Missing dcbossrush_adv_events.txt {fld}", en)
                        continue
                    covered += 1
                    self.validate_pair(label, k, en, ru, forbid_newline=True, allow_same_as_en=is_neutral_en(en))
                    self.check_dcbossrush_codepoints(label, k, ru, en)
                    if fld in CAP_DCBR_ADV_EVENT_BYTES:
                        self.check_max_utf8_bytes(
                            label,
                            k,
                            ru,
                            CAP_DCBR_ADV_EVENT_BYTES[fld],
                            f"dcbossrush_adv_events.txt {fld} buffer",
                            en,
                        )

                self.coverage[label] = {"present": True, "covered": covered, "required": total_req, "pct": round(100.0 * covered / total_req, 2)}

        # 3.6 dcbossrush_routes.json
        if not only or only in ("rebalance_txt", "dcbossrush_routes"):
            route_srcs = sorted(s for s in by_src02 if s.startswith("ReBalanceOfSouls/dcbossrush_routes/"))
            rows = [r for s in route_srcs for r in by_src02[s]]
            data = self._load_rb_json("dcbossrush_routes.json", len(rows))
            if data is not None:
                label = "rebalance_txt/dcbossrush_routes.json"
                files_d = data.get("files", {})
                covered = 0
                validated_speakers: set[tuple[str, str]] = set()
                for r in rows:
                    src = r["source_file"]
                    en = r["en_US"]
                    k = r["key"]
                    fobj = files_d.get(src, {})
                    lines_d = fobj.get("lines", {})
                    titles_d = fobj.get("titles", {})
                    spks_d = fobj.get("speakers", {})
                    ru = lines_d.get(en) if en in lines_d else titles_d.get(en)
                    if ru is None:
                        self.add_issue("error", "missing_coverage", label, f"{Path(src).name}:{k}", "Missing route text", en)
                    else:
                        covered += 1
                        rkey = f"{Path(src).name}:{k}"
                        self.validate_pair(label, rkey, en, ru, forbid_pipe=True, forbid_newline=True, allow_same_as_en=is_neutral_en(en))
                        self.check_dcbossrush_codepoints(label, rkey, ru, en)
                        if k.endswith((":name", ":npc_title", ":spot_title")):
                            self.check_max_utf8_bytes(label, rkey, ru, CAP_DCBR_TITLE_BYTES, "dcbossrush.dll route title/name char[48]", en)
                        elif k.endswith(":say") and isinstance(ru, str) and self.font00_adv:
                            rendered = f'"{ru}"' if "speaker=" in r["notes"] else ru
                            n_lines = measure_font00_lines(rendered, self.font00_adv, CAP_DCBR_SPEECH_MAX_W_PX)
                            if n_lines > CAP_DCBR_SPEECH_MAX_LINES:
                                self.add_issue(
                                    "error",
                                    "speech_box_line_overflow",
                                    label,
                                    rkey,
                                    f"Rendered speech wraps to {n_lines} lines (> {CAP_DCBR_SPEECH_MAX_LINES} @ font_00 {CAP_DCBR_SPEECH_MAX_W_PX:.0f}px)",
                                    en,
                                    ru,
                                )
                    m_sp = re.search(r"speaker=([^|]+)", r["notes"])
                    if m_sp:
                        sp = m_sp.group(1).strip()
                        if sp and sp != "???" and (src, sp) not in validated_speakers:
                            validated_speakers.add((src, sp))
                            if sp not in spks_d:
                                self.add_issue("error", "missing_speaker", label, f"{Path(src).name}:speaker:{sp}", f"Missing speaker translation for {sp!r}", sp)
                            else:
                                sp_key = f"{Path(src).name}:speaker:{sp}"
                                self.validate_pair(label, sp_key, sp, spks_d[sp], forbid_pipe=True, forbid_newline=True, allow_same_as_en=is_neutral_en(sp))
                                self.check_dcbossrush_codepoints(label, sp_key, spks_d[sp], sp)
                                self.check_max_utf8_bytes(label, sp_key, spks_d[sp], CAP_DCBR_TITLE_BYTES, "dcbossrush.dll route speaker char[48]", sp)
                self.coverage[label] = {"present": True, "covered": covered, "required": len(rows), "pct": round(100.0 * covered / len(rows), 2)}

        # 3.7 dcbossrush_encounters.json
        if not only or only in ("rebalance_txt", "dcbossrush_encounters"):
            src = "ReBalanceOfSouls/dcbossrush_encounters.txt"
            rows = by_src02[src]
            data = self._load_rb_json("dcbossrush_encounters.json", len(rows))
            if data is not None:
                label = "rebalance_txt/dcbossrush_encounters.json"
                titles_d = data.get("titles", {})
                spks_d = data.get("speakers", {})
                lines_d = data.get("lines", {})
                covered = 0
                seen_en: set[str] = set()
                seen_sp: set[str] = set()
                for r in rows:
                    en = r["en_US"]
                    k = r["key"]
                    is_title = k.endswith(":enc_name")
                    ru = titles_d.get(en) if is_title else lines_d.get(en)
                    if ru is None and is_title:
                        ru = lines_d.get(en)
                    if ru is None:
                        self.add_issue("error", "missing_coverage", label, k, "Missing encounter text", en)
                    else:
                        covered += 1
                        if (is_title, en) not in seen_en:
                            seen_en.add((is_title, en))
                            self.validate_pair(label, k, en, ru, forbid_pipe=True, forbid_newline=True, allow_same_as_en=is_neutral_en(en))
                            self.check_dcbossrush_codepoints(label, k, ru, en)
                            if is_title:
                                self.check_max_utf8_bytes(label, k, ru, CAP_DCBR_TITLE_BYTES, "dcbossrush.dll encounter title char[48]", en)
                    m_sp = re.search(r"speaker=([^|]+)", r["notes"])
                    if m_sp:
                        sp = m_sp.group(1).strip()
                        if sp and sp != "???" and sp not in seen_sp:
                            seen_sp.add(sp)
                            if sp not in spks_d:
                                self.add_issue("error", "missing_speaker", label, f"speaker:{sp}", f"Missing speaker {sp!r}", sp)
                            else:
                                self.validate_pair(label, f"speaker:{sp}", sp, spks_d[sp], forbid_pipe=True, forbid_newline=True, allow_same_as_en=is_neutral_en(sp))
                                self.check_dcbossrush_codepoints(label, f"speaker:{sp}", spks_d[sp], sp)
                                self.check_max_utf8_bytes(label, f"speaker:{sp}", spks_d[sp], CAP_DCBR_TITLE_BYTES, "dcbossrush.dll encounter speaker char[48]", sp)
                for an_en, an_ru in (data.get("as_names", {}) or {}).items():
                    self.check_dcbossrush_codepoints(label, f"as_name:{an_en}", an_ru, an_en)
                    self.check_max_utf8_bytes(label, f"as_name:{an_en}", an_ru, CAP_DCBR_TITLE_BYTES, "dcbossrush.dll encounter as_name char[48]", an_en)
                self.coverage[label] = {"present": True, "covered": covered, "required": len(rows), "pct": round(100.0 * covered / len(rows), 2)}

        # 3.8 dcbossrush_spots.json
        if not only or only in ("rebalance_txt", "dcbossrush_spots"):
            src = "ReBalanceOfSouls/dcbossrush_spots.txt"
            rows = by_src02[src]
            data = self._load_rb_json("dcbossrush_spots.json", len(rows))
            if data is not None:
                label = "rebalance_txt/dcbossrush_spots.json"
                titles_d = data.get("titles", {})
                portals_d = data.get("portals", {})
                lines_d = data.get("lines", {})
                cards_d = data.get("card_fields", {})
                covered = 0
                seen_en: set[tuple[str, str]] = set()
                card_line_bytes: dict[str, int] = defaultdict(int)
                for r in rows:
                    en = r["en_US"]
                    k = r["key"]
                    if k.endswith(":spot_name"):
                        bucket, mapping = "titles", titles_d
                    elif ":portal_" in k:
                        bucket, mapping = "portals", portals_d
                    elif "_card_" in k:
                        bucket, mapping = "card_fields", cards_d
                    else:
                        bucket, mapping = "lines", lines_d
                    ru = mapping.get(en)
                    if ru is None:
                        self.add_issue("error", "missing_coverage", label, k, f"Missing spot {bucket} entry", en)
                        continue
                    covered += 1
                    if bucket == "card_fields" and isinstance(ru, str):
                        ln = k.split(":", 1)[0]
                        card_line_bytes[ln] += len(ru.encode("utf-8"))
                    if (bucket, en) not in seen_en:
                        seen_en.add((bucket, en))
                        self.validate_pair(label, k, en, ru, forbid_pipe=True, forbid_newline=True, allow_same_as_en=is_neutral_en(en))
                        self.check_dcbossrush_codepoints(label, k, ru, en)
                        if bucket == "titles":
                            self.check_max_utf8_bytes(label, k, ru, CAP_DCBR_TITLE_BYTES, "dcbossrush.dll spot title char[48]", en)
                for ln, fld_b in sorted(card_line_bytes.items()):
                    overhead = self.spots_overheads.get(ln, 52)
                    est_total = fld_b + overhead
                    if est_total > CAP_DCBR_SPOTS_LINE_BYTES:
                        src_tag = "exact cache overhead" if ln in self.spots_overheads else "est +52B overhead"
                        self.check_max_utf8_bytes(
                            label,
                            f"{ln}:card_line",
                            f"(sum_fields={fld_b}B + {overhead}B {src_tag})",
                            CAP_DCBR_SPOTS_LINE_BYTES,
                            "dcbossrush_spots.txt fgets char[1024]",
                            measured_bytes=est_total,
                        )
                self.coverage[label] = {"present": True, "covered": covered, "required": len(rows), "pct": round(100.0 * covered / len(rows), 2)}

        # 3.9 dcbossrush_npc.json
        if not only or only in ("rebalance_txt", "dcbossrush_npc"):
            src = "ReBalanceOfSouls/dcbossrush_npc.txt"
            rows = by_src02[src]
            data = self._load_rb_json("dcbossrush_npc.json", len(rows))
            if data is not None:
                label = "rebalance_txt/dcbossrush_npc.json"
                titles_d = data.get("titles", {})
                lines_d = data.get("lines", {})
                cards_d = data.get("card_fields", {})
                covered = 0
                seen_en: set[tuple[str, str]] = set()
                for r in rows:
                    en = r["en_US"]
                    k = r["key"]
                    if k.endswith(":npc_name"):
                        bucket, mapping = "titles", titles_d
                    elif "_card_" in k:
                        bucket, mapping = "card_fields", cards_d
                    else:
                        bucket, mapping = "lines", lines_d
                    ru = mapping.get(en)
                    if ru is None:
                        self.add_issue("error", "missing_coverage", label, k, f"Missing NPC {bucket} entry", en)
                        continue
                    covered += 1
                    if (bucket, en) not in seen_en:
                        seen_en.add((bucket, en))
                        self.validate_pair(label, k, en, ru, forbid_pipe=True, forbid_newline=True, allow_same_as_en=is_neutral_en(en))
                        self.check_dcbossrush_codepoints(label, k, ru, en)
                        if bucket == "titles":
                            self.check_max_utf8_bytes(label, k, ru, CAP_DCBR_TITLE_BYTES, "dcbossrush.dll npc title char[48]", en)
                self.coverage[label] = {"present": True, "covered": covered, "required": len(rows), "pct": round(100.0 * covered / len(rows), 2)}

        # 3.10 dcreborn_subtitles.json vs 03_dcreborn_subtitles_and_lyrics.csv
        if not only or only in ("rebalance_txt", "dcreborn", "dcreborn_subtitles"):
            csv03_rows = list(
                csv.DictReader((self.exports_dir / "03_dcreborn_subtitles_and_lyrics.csv").open("r", encoding="utf-8-sig", newline=""))
            )
            non_song_sub_rows = [r for r in csv03_rows if r["category"] not in ("bgm_lyric", "bgm_title", "reborn_title")]
            song_only_ens = {r["en_US"] for r in csv03_rows if r["category"] in ("bgm_lyric", "bgm_title")}
            non_song_ens = {r["en_US"] for r in non_song_sub_rows}
            pure_forbidden_song_ens = song_only_ens - non_song_ens
            title_ens = {r["en_US"] for r in csv03_rows if r["category"] == "reborn_title"}

            data = self._load_rb_json("dcreborn_subtitles.json", len(non_song_sub_rows))
            if data is not None:
                label = "rebalance_txt/dcreborn_subtitles.json"
                spks_d = data.get("speakers", {})
                by_key = data.get("by_key", {})
                by_en = data.get("by_en", {})

                # STRICT GUARD: No song lyrics or OST titles translated!
                for fen in pure_forbidden_song_ens:
                    if fen in by_en and by_en[fen].strip() != fen.strip():
                        self.add_issue(
                            "error",
                            "translated_forbidden_song_or_lyric",
                            label,
                            f"by_en:{fen[:40]}",
                            "DO-NOT-TRANSLATE song lyric or BGM title was translated!",
                            fen,
                            by_en[fen],
                        )
                for ten in title_ens:
                    if ten in by_en and by_en[ten].strip() != ten.strip():
                        self.add_issue(
                            "error",
                            "translated_mod_brand_title",
                            label,
                            f"by_en:{ten}",
                            "Mod brand title must stay untranslated",
                            ten,
                            by_en[ten],
                        )

                covered = 0
                seen_en: set[str] = set()
                seen_key: set[str] = set()
                seen_sp: set[str] = set()
                for r in non_song_sub_rows:
                    en = r["en_US"]
                    k = r["key"]
                    cat = r["category"]
                    ru = None
                    used_key = None
                    if cat == "action_sub_subtitle":
                        parts = k.split(":", 2)
                        tkey = parts[2] if len(parts) == 3 else ""
                        if tkey in by_key:
                            ru = by_key[tkey]
                            used_key = f"by_key:{tkey}"
                    if ru is None and en in by_en:
                        ru = by_en[en]
                        used_key = f"by_en:{en[:40]}"

                    if ru is None:
                        self.add_issue("error", "missing_coverage", label, k, f"Missing dcreborn {cat} translation", en)
                    else:
                        covered += 1
                        if used_key.startswith("by_key:"):
                            if used_key not in seen_key:
                                seen_key.add(used_key)
                                self.validate_pair(label, k, en, ru, forbid_pipe=True, forbid_newline=True, allow_same_as_en=is_neutral_en(en))
                        elif en not in seen_en:
                            seen_en.add(en)
                            self.validate_pair(label, k, en, ru, forbid_pipe=True, forbid_newline=True, allow_same_as_en=is_neutral_en(en))

                    m_sp = re.search(r"speaker=([^|]+)", r["notes"])
                    if m_sp:
                        sp = m_sp.group(1).strip()
                        if sp and sp != "???" and sp not in seen_sp:
                            seen_sp.add(sp)
                            if sp not in spks_d:
                                self.add_issue("error", "missing_speaker", label, f"speaker:{sp}", f"Missing dcreborn speaker {sp!r}", sp)
                            else:
                                self.validate_pair(label, f"speaker:{sp}", sp, spks_d[sp], forbid_pipe=True, forbid_newline=True, allow_same_as_en=is_neutral_en(sp))
                                self.check_max_utf8_bytes(label, f"speaker:{sp}", spks_d[sp], CAP_DCREBORN_SPEAKER_BYTES, "dcreborn.dll subtitle speaker clamp", sp)

                for sp_en, sp_ru in spks_d.items():
                    if sp_en not in seen_sp:
                        self.check_max_utf8_bytes(label, f"speaker:{sp_en}", sp_ru, CAP_DCREBORN_SPEAKER_BYTES, "dcreborn.dll subtitle speaker clamp", sp_en)

                for bk_k, bk_ru in by_key.items():
                    self.check_max_utf8_bytes(
                        label,
                        f"by_key:{bk_k}",
                        bk_ru,
                        CAP_DCREBORN_TEXT_BYTES,
                        "dcreborn.dll subtitle char text[200]",
                    )
                for be_en, be_ru in by_en.items():
                    self.check_max_utf8_bytes(
                        label,
                        f"by_en:{be_en[:40]}",
                        be_ru,
                        CAP_DCREBORN_TEXT_BYTES,
                        "dcreborn.dll subtitle char text[200]",
                        be_en,
                    )

                self.coverage[label] = {
                    "present": True,
                    "covered": covered,
                    "required": len(non_song_sub_rows),
                    "forbidden_songs_checked": len(pure_forbidden_song_ens),
                    "pct": round(100.0 * covered / len(non_song_sub_rows), 2) if non_song_sub_rows else 100.0,
                }

    def run(self, only: str | None = None) -> dict[str, Any]:
        if only == "cat_overrides":
            only = "cat"
        elif only == "dll_ui_dict":
            only = "dll"
        if not only or only == "cat":
            self.validate_cat_overrides()
        if not only or only == "dll":
            self.validate_dll_ui()
        if not only or only not in ("cat", "dll"):
            self.validate_rebalance_txt(only=only)

        errors = [i for i in self.issues if i.severity == "error"]
        warnings = [i for i in self.issues if i.severity == "warning"]
        code_counts = Counter((i.severity, i.code) for i in self.issues)
        return {
            "passed": len(errors) == 0,
            "error_count": len(errors),
            "warning_count": len(warnings),
            "issue_counts_by_code": {f"{sev}:{code}": cnt for (sev, code), cnt in sorted(code_counts.items())},
            "coverage": self.coverage,
            "errors": [asdict(i) for i in errors],
            "warnings": [asdict(i) for i in warnings],
        }


# =========================================================================
# BUILT-IN ADVERSARIAL SELF-TEST (PLANTED BUGS + ZERO FALSE POSITIVES)
# =========================================================================
def run_self_test() -> bool:
    """Verify every single QA rule catches planted defects AND stays silent on clean text."""
    v = TranslationValidator(DEFAULT_TRANSLATIONS_DIR, DEFAULT_EXPORTS_DIR, DEFAULT_GLOSSARY_PATH, allow_missing_files=True)

    planted_cases = [
        ("missing_yo", "Special Move", "Коронный прием", {}, "missing_yo"),
        ("missing_yo_2", "Awakened Aizen", "Пробужденный Айдзэн", {}, "missing_yo"),
        ("missing_yo_3", "Within three ri", "В трех ри", {}, "missing_yo"),
        ("missing_yo_4", "He will take it", "Он заберет это", {}, "missing_yo"),
        ("missing_yo_5", "Winner is decided", "Победитель уже определен", {}, "missing_yo"),
        ("missing_yo_6", "Frozen heavens", "Замерзшие небеса", {}, "missing_yo"),
        ("missing_yo_phrase", "Doesn't matter anyway", "Все равно неважно", {}, "missing_yo_phrase"),
        ("missing_yo_v_chem", "What is the point?", "В чем смысл?", {}, "missing_yo_phrase"),
        ("mixed_homoglyph", "Kyoka Suigetsu", "Кёка Cуйгэцу", {}, "mixed_script_homoglyph"),
        ("glossary_reishi", "Restores Reishi", "Восстанавливает Рэйси", {}, "glossary_violation"),
        ("glossary_reishi_2", "Restores Reishi", "Восстанавливает Рейши", {}, "glossary_violation"),
        ("glossary_shinigami", "Soul Reaper", "Шинигами", {}, "glossary_violation"),
        ("glossary_zanpakuto", "Zanpakuto", "Занпакто", {}, "glossary_violation"),
        ("glossary_shikai", "Shikai", "Шикай", {}, "glossary_violation"),
        ("glossary_shunpo", "Flash Step", "Шунпо", {}, "glossary_violation"),
        ("glossary_hurtbox", "Hurtboxes", "Хертбоксы", {}, "glossary_violation"),
        ("glossary_seireitei", "Seireitei", "Сэйрейтей", {}, "glossary_violation"),
        ("glossary_getsuga", "Getsugatensho", "Гецугатеншо", {}, "glossary_violation"),
        ("glossary_ulquiorra", "Ulquiorra", "Улькиора", {}, "glossary_violation"),
        ("glossary_sp_pressure", "Spiritual Pressure", "Духовное давление", {}, "glossary_violation"),
        ("glossary_sig_move", "Signature Move", "Сигнатурный приём", {}, "glossary_violation"),
        ("glossary_reverse", "Reverse Gauge", "Шкала разворота", {}, "glossary_violation"),
        ("glossary_reawakening", "Reawakening", "Повторное пробуждение", {}, "glossary_violation"),
        ("glossary_fspirit", "Fighting Spirit", "Боевая ярость", {}, "glossary_violation"),
        ("broken_scale_tag", "<scale 0.8>Hello</scale>", "<scale 0.9>Привет</scale>", {}, "tag_mismatch_angle"),
        ("broken_color_tag", "<color ff0c00>Warn</color ff0c00>", "<color ff0c00>Внимание</color>", {}, "tag_mismatch_angle"),
        ("broken_bracket_tag", "[ps5_Decide] Confirm", "[ps5_Cancel] Подтвердить", {}, "tag_mismatch_bracket"),
        ("broken_printf_order", "Score: %s (%d)", "Счёт: %d (%s)", {"check_printf": True}, "printf_mismatch"),
        ("forbidden_pipe", "Heal 50%", "Исцеление | 50%", {"forbid_pipe": True}, "forbidden_pipe"),
        ("pipe_count_mismatch", "Normal|Always On|Off", "Обычный|Выкл.", {}, "pipe_count_mismatch"),
        ("raw_newline", "Single line", "Первая\nВторая", {"forbid_newline": True}, "forbidden_raw_newline"),
        ("missing_colon", "Universal Changes:", "Общие изменения", {"check_trailing_colon": True}, "missing_heading_colon"),
        ("untranslated_en", "Challenge a string of CPU opponents.", "Challenge a string of CPU opponents.", {}, "untranslated_same_as_en"),
        ("untranslated_options", "Options", "Options", {}, "untranslated_same_as_en"),
        ("untranslated_mouse4", "Mouse 4", "Mouse 4", {}, "untranslated_same_as_en"),
        ("untranslated_bankai", "Bankai", "Bankai", {}, "untranslated_same_as_en"),
        ("untranslated_back", "Back", "Back", {}, "untranslated_same_as_en"),
        ("untranslated_cpu", "CPU", "CPU", {}, "untranslated_same_as_en"),
        ("untranslated_hollow", "Hollow", "Hollow", {}, "untranslated_same_as_en"),
        ("untranslated_gamepad", "Gamepad", "Gamepad", {}, "untranslated_same_as_en"),
        ("partial_en_leak", "Press confirm to open settings", "Нажмите confirm to open настройки", {}, "partial_english_leak"),
        ("trailing_pad", "Soul Reaper Garb", "Одеяние синигами   ", {"trim_trailing_space_check": True}, "trailing_padding_spaces"),
    ]

    ok = True
    for name, en, ru, kwargs, expected_code in planted_cases:
        v.issues.clear()
        v.validate_pair("self_test", name, en, ru, **kwargs)
        codes = {i.code for i in v.issues if i.severity == "error"}
        if expected_code not in codes:
            print(f"[SELF-TEST FAIL] {name}: expected {expected_code}, got {codes}")
            ok = False

    # Planted forbidden song & cat header test in a temp dir
    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td)
        (tdir / "rebalance_txt").mkdir()
        (tdir / "cat_overrides.json").write_text(
            json.dumps({
                "Text/CommonText.cat": {
                    "EXTRAS_SOUNDS_REV_0000": "Сверкающая Гецуга",
                    "UNLOCK_BGM_REV0450": "Багровое небо",
                    "EXTRAS_LICENCE_2_1": "Лицензия",
                    "COMMON_CHARANAME_EN_ICHIGO_1": "ИЧИГО КУРОСАКИ",
                    "dc3_character_pl040_english": "ИСАНЭ КОТЭЦУ",
                    "HAKUREIFU_NAME_AL_pl051": "Талисман союзника - Ичиго Куросаки (арка Тысячелетней кровавой войны)",
                }
            }),
            encoding="utf-8",
        )
        (tdir / "dll_ui_dict.json").write_text(
            json.dumps({
                "version": 1,
                "exact": {
                    "Sound Effects": "Звуковые эффекты",
                    "Shigekuni Genryusai Yamamoto": "Сигэкуни Гэнрюсай Ямамото",
                    "Back": "Назад — выход",
                },
                "templates": [
                    {"pattern": "%sinto %s", "ru": "%sв %s", "dll": "dcbossrush.dll"},
                ],
                "per_dll_overrides": {
                    "dcbossrush.dll": {
                        "Boss": "Босс — тест",
                    }
                },
                "skip_debug_verified": [],
            }),
            encoding="utf-8",
        )
        (tdir / "rebalance_txt" / "dcbossrush_core.json").write_text(
            json.dumps({
                "files": {
                    "ReBalanceOfSouls/dcbossrush.txt": {
                        "ex_desc": {"55": "А" * 130},
                        "ex_name": {},
                        "sa_course": {},
                    },
                    "ReBalanceOfSouls/dcbossrush_adv_events.txt": {
                        "event": {},
                        "reward": {},
                        "period": {},
                        "desc": {},
                    },
                }
            }),
            encoding="utf-8",
        )
        (tdir / "rebalance_txt" / "dcreborn_subtitles.json").write_text(
            json.dumps({
                "speakers": {
                    "Nelliel Tu Odelschwanck": "Неллиель Ту Одершванк",
                },
                "by_key": {
                    "pl000act00272": "А" * 100,
                },
                "by_en": {
                    "Oh the fading twilight": "О, угасающие сумерки",
                    "Karakura First High School": "Первая старшая школа Каракуры",
                    "Long battle subtitle overflow": "Б" * 100,
                    "Exact 199B subtitle boundary": ("В" * 99) + "!",
                },
            }),
            encoding="utf-8",
        )
        vt = TranslationValidator(tdir, DEFAULT_EXPORTS_DIR, DEFAULT_GLOSSARY_PATH, allow_missing_files=True)
        vt.validate_cat_overrides()
        cat_forb = [i for i in vt.issues if i.code == "translated_forbidden_cat_key"]
        cat_forb_keys = {i.key for i in cat_forb}
        if len(cat_forb) != 3 or "Text/CommonText.cat:COMMON_CHARANAME_EN_ICHIGO_1" in cat_forb_keys or "Text/CommonText.cat:dc3_character_pl040_english" in cat_forb_keys:
            print(f"[SELF-TEST FAIL] cat forbidden/allowed rules mismatch (expected 3 song/bgm/license, 0 charaname_en/*_english, got {cat_forb_keys})")
            ok = False
        cat_ovf = [i for i in vt.issues if i.code == "struct_byte_overflow"]
        if len(cat_ovf) < 1:
            print(f"[SELF-TEST FAIL] HAKUREIFU_NAME_* > 63B overflow not caught")
            ok = False

        vt.issues.clear()
        vt.validate_dll_ui()
        dll_codes = {i.code for i in vt.issues if i.severity == "error"}
        dll_ovf_keys = {i.key for i in vt.issues if i.code == "struct_byte_overflow"}
        if "dcbossrush_sound_slot:Sound Effects" not in dll_ovf_keys:
            print(f"[SELF-TEST FAIL] dcbossrush Sound Effects char[32] overflow not caught: {dll_ovf_keys}")
            ok = False
        if "dcbossrush_char:Shigekuni Genryusai Yamamoto" not in dll_ovf_keys:
            print(f"[SELF-TEST FAIL] dcbossrush Yamamoto char[48] overflow not caught: {dll_ovf_keys}")
            ok = False
        if "greedy_template_hijack" not in dll_codes:
            print(f"[SELF-TEST FAIL] greedy '%sinto %s' template not caught")
            ok = False
        if "dcbossrush_codepoint_gt_04ff" not in dll_codes:
            print(f"[SELF-TEST FAIL] dcbossrush codepoint > U+04FF not caught")
            ok = False

        vt.issues.clear()
        vt.validate_rebalance_txt(only="dcbossrush_core")
        if not any(i.code == "struct_byte_overflow" and i.key.startswith("ex_desc:55:") for i in vt.issues):
            print("[SELF-TEST FAIL] dcbossrush_core ex_desc > 253B overflow not caught")
            ok = False

        vt.issues.clear()
        vt.validate_rebalance_txt(only="dcreborn")
        sub_forb = [i for i in vt.issues if i.code == "translated_forbidden_song_or_lyric"]
        if len(sub_forb) != 2:
            print(f"[SELF-TEST FAIL] forbidden lyric/bgmtrack not caught (expected 2, got {len(sub_forb)})")
            ok = False
        if not any(i.code == "struct_byte_overflow" and "Nelliel" in i.key for i in vt.issues):
            print("[SELF-TEST FAIL] dcreborn speaker > 38B overflow not caught")
            ok = False
        dcr_ovf_keys = {i.key for i in vt.issues if i.code == "struct_byte_overflow"}
        if "by_key:pl000act00272" not in dcr_ovf_keys or "by_en:Long battle subtitle overflow" not in dcr_ovf_keys:
            print(f"[SELF-TEST FAIL] dcreborn by_key/by_en > 199B overflow not caught: {dcr_ovf_keys}")
            ok = False
        if "by_en:Exact 199B subtitle boundary" in dcr_ovf_keys:
            print(f"[SELF-TEST FAIL] dcreborn exact 199B subtitle falsely flagged: {dcr_ovf_keys}")
            ok = False

        # Planted font_00 4-line speech-box overflow check
        if vt.font00_adv:
            long_speech = " ".join(["Длиннаяреплика"] * 22)
            if measure_font00_lines(long_speech, vt.font00_adv, CAP_DCBR_SPEECH_MAX_W_PX) <= CAP_DCBR_SPEECH_MAX_LINES:
                print("[SELF-TEST FAIL] font_00 >4-line speech overflow not detected")
                ok = False

    # Zero-false-positive clean samples (including tricky valid 'е' words & Russian homographs!)
    clean_cases = [
        ("clean_tricky_e", "Heavy battle, easy win, dark night, he dares to cross the line under a star", "Тяжело в бою, легко победить, темно вокруг, он смеет пересечь черту под звездой — это вполне приемлемо и поможет всем игрокам.", {}),
        ("clean_no_fake_yo", "Destroyed district, charged strike", "Уничтоженный район и заряженный удар — нормативное написание без ложной ё.", {}),
        ("clean_ne_o_chem", "Nothing to worry about, nothing to reproach", "Волноваться не о чем, упрекнуть не в чем, сидеть не на чем.", {}),
        ("clean_homographs", "Execution of his sister, gleam of a star, drop of a tear, bills, smoke settled", "Казнь сестры, блеск звезды, капля слезы, оплата счета, дым осел — на 25% слабее и на 10% медленнее.", {}),
        ("clean_tags_and_yo", "<scale 0.9>[ps5_Decide] Signature Move</scale>", "<scale 0.9>[ps5_Decide] Коронный приём</scale>", {}),
        ("clean_printf", "Hitbox Display: %s (%d%%)", "Отображение хитбоксов: %s (%d%%)", {"check_printf": True}),
        ("clean_pipes", "Normal|Always On|Off", "Обычный|Всегда вкл.|Выкл.", {}),
        ("clean_canon", "Soul Reaper Zanpakuto Shikai Bankai Reishi", "Синигами, Дзанпакто, Сикай, Банкай, духовные частицы и хёртбоксы.", {}),
        ("clean_neutral", "4-5", "4-5", {}),
    ]
    for name, en, ru, kwargs in clean_cases:
        v.issues.clear()
        v.validate_pair("self_test_clean", name, en, ru, **kwargs)
        if v.issues:
            print(f"[SELF-TEST FALSE POSITIVE] {name}: {v.issues}")
            ok = False

    total_planted = len(planted_cases) + 15
    print("SELF-TEST:", f"PASS ({total_planted}/{total_planted} planted bugs caught, {len(clean_cases)}/{len(clean_cases)} clean cases zero false positives)" if ok else "FAIL")
    return ok


def main() -> int:
    ap = argparse.ArgumentParser(description="Validate BLEACH Rebirth of Souls Russian localization JSONs.")
    ap.add_argument("--translations-dir", type=Path, default=DEFAULT_TRANSLATIONS_DIR)
    ap.add_argument("--exports-dir", type=Path, default=DEFAULT_EXPORTS_DIR)
    ap.add_argument("--glossary", type=Path, default=DEFAULT_GLOSSARY_PATH)
    ap.add_argument("--only", type=str, default=None, help="Validate only one target (cat, dll, balance_changes, gamemodes, gamemodes_rules, model_gallery, dcbossrush_core, dcbossrush_routes, dcbossrush_encounters, dcbossrush_spots, dcbossrush_npc, dcreborn)")
    ap.add_argument("--allow-missing-files", action="store_true", help="Do not fail on translation JSON files not created yet")
    ap.add_argument("--json-out", type=Path, default=None, help="Write full JSON report to this path")
    ap.add_argument("--max-print", type=int, default=40, help="Max errors/warnings to print to stdout")
    ap.add_argument("--self-test", action="store_true", help="Run built-in planted-bug self-test suite")
    args = ap.parse_args()

    if args.self_test:
        return 0 if run_self_test() else 1

    validator = TranslationValidator(
        translations_dir=args.translations_dir,
        exports_dir=args.exports_dir,
        glossary_path=args.glossary,
        allow_missing_files=args.allow_missing_files,
    )
    report = validator.run(only=args.only)

    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print("=== QA VALIDATION SUMMARY ===")
    print(f"Status: {'PASS' if report['passed'] else 'FAIL'} | Errors: {report['error_count']} | Warnings: {report['warning_count']}")
    print("\nCoverage:")
    for fname, cov in report["coverage"].items():
        if not cov["present"]:
            print(f"  [MISSING] {fname} (0/{cov['required']})")
        else:
            extra = ""
            if "skip_debug_verified" in cov:
                extra = f" (translated={cov['translated']}, skip_debug={cov['skip_debug_verified']})"
            print(f"  [{cov['pct']:6.2f}%] {fname}: {cov['covered']}/{cov['required']}{extra}")

    if report["issue_counts_by_code"]:
        print("\nIssue breakdown:")
        for code, cnt in report["issue_counts_by_code"].items():
            print(f"  {code}: {cnt}")

    if report["errors"]:
        print(f"\nFirst {min(args.max_print, len(report['errors']))} errors:")
        for err in report["errors"][: args.max_print]:
            print(f"  [ERR:{err['code']}] {err['file']} :: {err['key']} -> {err['message']}")
            if err["en"] or err["ru"]:
                print(f"     EN: {err['en']!r}")
                print(f"     RU: {err['ru']!r}")

    if report["warnings"]:
        print(f"\nFirst {min(20, len(report['warnings']))} warnings:")
        for w in report["warnings"][:20]:
            print(f"  [WARN:{w['code']}] {w['file']} :: {w['key']} -> {w['message']}")

    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
