r"""Build d:\BleachRO-RU\glossary\bleach_official_glossary.json
directly from vanilla CommonText.cat (READ-ONLY) combined with
the user-approved Russian localization rules.
"""
from __future__ import annotations

import json
import re
import struct
import zlib
from collections import defaultdict
from pathlib import Path

GAME = Path(r"D:\SteamLibrary\steamapps\common\BLEACH Rebirth of Souls")
VANILLA_COMMON = GAME / "_launcher_vanilla_backup" / "Text" / "CommonText.cat"
OUT_PATH = Path(r"d:\BleachRO-RU\glossary\bleach_official_glossary.json")

CYR_RE = re.compile(r"[А-Яа-яЁё]")


def parse_pzzecat_exact(path: Path) -> dict[str, dict[str, str]]:
    """Parse PZZEcat using the exact verified layout:
    Uncompressed header: 12B (n0=3, count, 0),
    followed by count*u32 offsets at +0x0C, count*u32 sizes,
    count*u32 hashes, count*u32 ones.
    """
    blob = path.read_bytes()
    assert blob[:8] == b"PZZEcat\x00", f"Not a PZZEcat file: {path}"
    uncomp_size, _u1, data_off, _u2 = struct.unpack_from("<4I", blob, 8)
    data = zlib.decompress(blob[data_off:])
    assert len(data) == uncomp_size, f"Size mismatch: {len(data)} != {uncomp_size}"
    n0, count, unk0 = struct.unpack_from("<3I", data, 0)
    assert n0 == 3 and unk0 == 0, f"Unexpected header: n0={n0}, unk0={unk0}"
    offs = struct.unpack_from(f"<{count}I", data, 12)
    sizes = struct.unpack_from(f"<{count}I", data, 12 + 4 * count)
    hashes = struct.unpack_from(f"<{count}I", data, 12 + 8 * count)
    flags = struct.unpack_from(f"<{count}I", data, 12 + 12 * count)
    assert offs[0] == 12 + 16 * count
    assert all(f == 1 for f in flags)

    records: dict[str, dict[str, str]] = {}
    for i in range(count):
        a = offs[i]
        b = a + sizes[i]
        head = struct.unpack_from("<9I", data, a)
        assert head[2] == hashes[i] and head[7] == 0x24
        parts = data[a + 36 : b].split(b"\x00")
        key = parts[0].decode("utf-8", "replace")
        vals: dict[str, str] = {}
        for j in range(head[8]):
            lang = parts[1 + j * 2].decode("utf-8", "replace")
            text = parts[2 + j * 2].decode("utf-8", "replace")
            vals[lang] = text
        records[key] = vals
    return records


def norm_ws(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def find_evidence(
    recs: dict[str, dict[str, str]],
    by_en_lower: dict[str, list[tuple[str, str, str]]],
    en_term: str,
    fallback_keys: list[str] | None = None,
    max_items: int = 5,
) -> list[dict[str, str]]:
    hits: list[dict[str, str]] = []
    seen: set[str] = set()
    if fallback_keys:
        for fk in fallback_keys:
            if fk in recs:
                v = recs[fk]
                en_v = norm_ws(v.get("en_US", ""))
                ru_v = norm_ws(v.get("ru_RU", ""))
                if ru_v and fk not in seen:
                    seen.add(fk)
                    hits.append({"key": fk, "en_US": en_v, "ru_RU": ru_v})
    for k, en_v, ru_v in by_en_lower.get(en_term.lower(), []):
        if k not in seen and CYR_RE.search(ru_v):
            seen.add(k)
            hits.append({"key": k, "en_US": en_v, "ru_RU": ru_v})
            if len(hits) >= max_items:
                break
    return hits[:max_items]


def build_glossary() -> dict:
    recs = parse_pzzecat_exact(VANILLA_COMMON)
    by_en_lower: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    for k, v in recs.items():
        en = norm_ws(v.get("en_US", ""))
        ru = norm_ws(v.get("ru_RU", ""))
        if en and ru:
            by_en_lower[en.lower()].append((k, en, ru))

    # 1. Core official game mechanics (strict developer terminology + normative ё)
    mechanics_spec = [
        ("Reishi", "Духовные частицы", [], ["EXTRAS_GLOSSARY_YOUGO_50"], "Не транслитерировать как «Рэйси»."),
        ("Reishi Gauge", "Шкала духовных частиц", [], ["vit"], ""),
        ("Konpaku", "Конпаку", ["Душа"], ["soul", "TUTORIAL_DIALOG_TITLE_1", "EXTRAS_GLOSSARY_YOUGO_15"], "«Конпаку» в бою/механиках; «Душа» допустимо в заголовке меню/глоссария."),
        ("Fighting Spirit", "Боевой дух", [], ["BASIC_HEADING_SENNI_1", "ADVANCE_HEADING_SENNI_1"], ""),
        ("Spiritual Pressure", "Духовная энергия", [], ["SUBMENU_SPIRIT", "EXTRAS_GLOSSARY_YOUGO_42"], "Не путать с «Духовной силой» (Spirit Energy/Spiritual Power)."),
        ("Spiritual Pressure Move", "Приём духовной энергии", [], ["GUIDE_ACT_SPI_UNIQUE", "BASIC_NAME_REIATSU", "BASE_ACT_SPI_UNIQUE"], "Нормативная «ё» (в ванильном .cat было «Прием»)."),
        ("Reverse Gauge", "Обратная шкала", [], ["BASIC_HEADING_REVERSE_GAGE_1", "ADVANCE_HEADING_REVERSE_GAGE_1", "revGage"], ""),
        ("Reverse Action", "Обратное действие", [], ["COMMON_REVERSEACTION", "TUTORIAL_DIALOG_TITLE_23", "GUIDE_ACT_SPI_REVERSE"], ""),
        ("Chain Reverse", "Цепной ответ", [], ["ADVANCE_HEADING_REVERSE_RED_1"], ""),
        ("Burst Reverse", "Обратный ответ", [], ["ADVANCE_HEADING_REVERSE_BLUE_1"], ""),
        ("Guard", "Защита", [], ["TXT_BTLBTN_4", "COMMON_GUARD", "COMMON_DEFENSE"], ""),
        ("Guard Gauge", "Шкала защиты", [], ["grdGage"], ""),
        ("Awakening", "Пробуждение", [], ["TXT_BTLBTN_12", "COMMON_KAKUSEI", "COMMON_STATE_2"], ""),
        ("Reawakening", "Второе пробуждение", [], ["COMMON_STATE_3", "skillKind14", "ADVANCE_HEADING_AWAKENING_1", "rev"], ""),
        ("Spirit Drive", "Духовное наступление", [], ["ADVANCE_HEADING_SPIRITDRIVE_1"], ""),
        ("Quick Attack", "Быстрая атака", [], ["TXT_BTLBTN_0", "COMMON_SOKUGEKI", "TUTORIAL_DIALOG_TITLE_4"], ""),
        ("Flash Attack", "Атака-вспышка", [], ["TXT_BTLBTN_1", "COMMON_SENGEKI", "TUTORIAL_DIALOG_TITLE_5"], ""),
        ("Signature Move", "Коронный приём", [], ["TXT_BTLBTN_2", "COMMON_UNIQUESKILL", "TUTORIAL_DIALOG_TITLE_8_1"], "Нормативная «ё» (в ванильном .cat было «Коронный прием»)."),
        ("Breaker", "Пробитие", [], ["TXT_BTLBTN_5", "COMMON_KUMIUCHI", "TUTORIAL_DIALOG_TITLE_19"], ""),
        ("Kikon Move", "Приём кикон", ["Кикон"], ["COMMON_KIKON", "TUTORIAL_DIALOG_TITLE_2", "GUIDE_ACT_KIKON"], "Нормативная «ё» (в ванильном .cat было «Прием кикон» / «Кикон»)."),
        ("Hohô", "Хохо", [], ["TXT_BTLBTN_11", "COMMON_HOHOU", "GUIDE_ACT_SPI_HOHOU"], "Также для варианта написания Hoho."),
        ("Flash Step", "Мгновенный шаг", [], ["SKILL_HOHOU01", "EXTRAS_GLOSSARY_YOUGO_60"], "Не использовать «Шунпо»."),
        ("Hakugeki", "Хакугэки", [], ["BASIC_HEADING_ATTACK_2", "counterAction10"], ""),
        ("Strike Back", "Ответный удар", [], ["strikeBack"], ""),
        ("Step", "Шаг", [], ["TXT_BTLBTN_3", "TUTORIAL_DIALOG_TITLE_11", "GUIDE_ACT_STEP"], ""),
        ("Dash", "Рывок", [], ["TXT_BTLBTN_18", "GUIDE_ACT_DUSH", "BASIC_HEADING_MOVE_3"], ""),
        ("Soul Crystal", "Кристалл души", [], ["SCREENNAME_HAKUSYOSEKI", "PLAYMENU_CHARACTER", "PLAYMENU_HAKUSYOSEKI"], ""),
        ("Spirit Talisman", "Духовный талисман", [], ["SUBMENU_HAKUREIFU", "COMMON_HAKUREIFU"], ""),
        ("Ally Talisman", "Талисман союзника", [], [], "Новые талисманы ReBalance (HAKUREIFU_*)."),
        ("CPU Lv.6", "Компьютер ур. 6", [], ["CPU_LEVEL_1", "CPU_LEVEL_5"], "По образцу ванильных CPU_LEVEL_1..5 («Компьютер ур. 1..5»)."),
        ("CPU Lv.7", "Компьютер ур. 7", [], ["CPU_LEVEL_5"], ""),
        ("CPU Lv.8", "Компьютер ур. 8", [], ["CPU_LEVEL_5"], ""),
        ("CPU Lv.9", "Компьютер ур. 9", [], ["CPU_LEVEL_5"], ""),
        ("CPU Lv.X", "Компьютер ур. X", [], ["CPU_LEVEL_5"], "Для CPU_LEVEL_10 (CPU Lv.X)."),
        ("On", "Вкл.", [], ["COMMON_ON", "COMMON_YUKOU"], ""),
        ("Off", "Выкл.", [], ["COMMON_OFF", "COMMON_MUKOU"], ""),
        ("Room Match", "Матч в комнате", [], ["ONLINE_MENU_ROOMMATCH", "COMMON_ROOM_MATCH"], ""),
        ("Free Match", "Свободный матч", [], ["ONLINE_MENU_FREEMATCH", "COMMON_FREE_MATCH"], ""),
        ("Ranked Match", "Ранговый матч", [], ["ONLINE_MENU_RANKMATCH", "PLAYJ_ETC_RANKMATCH"], ""),
    ]

    game_mechanics = {}
    for en, ru, alts, fkeys, note in mechanics_spec:
        game_mechanics[en] = {
            "ru": ru,
            "alt": alts,
            "note": note,
            "vanilla_evidence": find_evidence(recs, by_en_lower, en, fkeys),
        }

    # 2. Bleach canon & TYBW terminology
    canon_spec = [
        ("Soul Reaper", "Синигами", ["EXTRAS_GLOSSARY_YOUGO_2", "COMMON_CHARANAME_GRIM_REAPER_A"], "Строго «Синигами», НЕ «Шинигами»."),
        ("Zanpakuto", "Дзанпакто", ["EXTRAS_GLOSSARY_YOUGO_5"], "Строго «Дзанпакто», НЕ «Занпакто»."),
        ("Shikai", "Сикай", ["EXTRAS_GLOSSARY_YOUGO_72", "skillNamePl022_02"], "Строго «Сикай», НЕ «Шикай»."),
        ("Bankai", "Банкай", ["EXTRAS_GLOSSARY_YOUGO_70"], ""),
        ("Resurrección", "Ресуррексион", ["EXTRAS_GLOSSARY_YOUGO_133"], ""),
        ("Hollow", "Пустой", ["EXTRAS_GLOSSARY_YOUGO_11"], ""),
        ("Arrancar", "Арранкар", ["EXTRAS_GLOSSARY_YOUGO_104", "COMMON_CHARANAME_ARRANCAR"], ""),
        ("Espada", "Эспада", ["EXTRAS_GLOSSARY_YOUGO_117"], ""),
        ("Quincy", "Квинси", ["EXTRAS_GLOSSARY_YOUGO_22"], ""),
        ("Soul Society", "Сообщество Душ", ["EXTRAS_GLOSSARY_YOUGO_4", "COMMON_SOULSOCIETY"], ""),
        ("Seireitei", "Сэйрэйтэй", ["EXTRAS_GLOSSARY_YOUGO_35"], ""),
        ("Hueco Mundo", "Уэко Мундо", ["EXTRAS_GLOSSARY_YOUGO_109", "COMMON_WECOMUND"], ""),
        ("Karakura", "Каракура", ["STORY_MENU_THUMBNAIL_5", "STATUS_EXP_GENSE"], ""),
        ("Karakura Town", "Каракура", ["battle_stage_name_1", "STATUS_EXP_GENSE"], ""),
        ("Getsugatensho", "Гецугатэнсё", ["EXTRAS_GLOSSARY_YOUGO_84", "skillNamePl000_10"], "Нормативная «ё»."),
        ("Getsuga Tensho", "Гецугатэнсё", ["EXTRAS_GLOSSARY_YOUGO_84"], ""),
        ("Zangetsu", "Дзангэцу", ["EXTRAS_GLOSSARY_YOUGO_55", "COMMON_CHARANAME_ZANGETSU"], ""),
        ("Tensa Zangetsu", "Тэнса Дзангэцу", ["EXTRAS_GLOSSARY_YOUGO_85", "ad616_name"], ""),
        ("Garganta", "Гарганта", ["EXTRAS_GLOSSARY_YOUGO_130"], ""),
        ("Senkaimon", "Сэнкаймон", ["EXTRAS_GLOSSARY_YOUGO_96"], ""),
        ("Hôgyoku", "Хогьёку", ["EXTRAS_GLOSSARY_YOUGO_92"], ""),
        ("Kido", "Кидо", ["EXTRAS_GLOSSARY_YOUGO_6"], ""),
        ("Hado", "Хадо", ["EXTRAS_GLOSSARY_YOUGO_7"], ""),
        ("Bakudo", "Бакудо", ["EXTRAS_GLOSSARY_YOUGO_8"], ""),
        ("Kaido", "Кайдо", ["EXTRAS_GLOSSARY_YOUGO_9"], ""),
        ("Sonído", "Сонидо", ["EXTRAS_GLOSSARY_YOUGO_131"], ""),
        ("Hirenkyaku", "Хирэн Кяку", ["EXTRAS_GLOSSARY_YOUGO_67"], ""),
        ("The Visored", "Вайзарды", ["EXTRAS_GLOSSARY_YOUGO_100"], ""),
        ("Las Noches", "Лас Ночес", ["EXTRAS_GLOSSARY_YOUGO_110"], ""),
        ("Sokyoku", "Сокёку", ["EXTRAS_GLOSSARY_YOUGO_44"], ""),
        ("Soul King", "Король Душ", ["EXTRAS_GLOSSARY_YOUGO_122"], ""),
        ("Dangai", "Дангай", ["EXTRAS_GLOSSARY_YOUGO_128"], ""),
        ("Muken", "Мукэн", ["EXTRAS_GLOSSARY_YOUGO_152"], ""),
        # TYBW & approved user canon terms
        ("Blut Arterie", "Блут Артерие", ["skillNamePl052_02_3"], "Утверждённый термин ТКВ."),
        ("Blut Vene", "Блут Вене", ["skillNamePl052_02_3"], "Ср. ванильный skillNamePl052_02_3: «Блут Вене Анхабен»."),
        ("Hierro", "Йерро", ["EXTRAS_GLOSSARY_YOUGO_114", "skillNamePl037_02"], "Утверждённое написание «Йерро» (в ванильном глоссарии встречалось «Иерро»)."),
        ("Cero", "Серо", ["EXTRAS_GLOSSARY_YOUGO_129", "skillNamePl001_07"], ""),
        ("Sublimation", "Сублимация", [], "Утверждённый термин (ReBalance / TYBW)."),
        ("Schatten Bereich", "Шаттен Берайх", [], "Утверждённый термин ТКВ."),
        ("Lichtreich", "Лихтрайх", [], "Утверждённый термин ТКВ."),
        ("Wahrwelt", "Варвельт", [], "Утверждённый термин ТКВ."),
        ("Kaiser Gesang", "Кайзер Гезанг", ["skillNamePl052_00"], "Утверждённое название ТКВ (в ванильном skillNamePl052_00 было «Кровь Короля»)."),
    ]

    bleach_canon = {}
    for en, ru, fkeys, note in canon_spec:
        bleach_canon[en] = {
            "ru": ru,
            "note": note,
            "vanilla_evidence": find_evidence(recs, by_en_lower, en, fkeys),
        }

    # 3. Characters: extract ALL from vanilla CommonText.cat + apply normative ё & approved canon forms
    vanilla_charanames = {}
    for k in sorted(recs):
        if (
            (k.startswith("COMMON_CHARANAME_") and not k.startswith("COMMON_CHARANAME_EN_"))
            or re.fullmatch(r"(?:pl|ad)\d{3}_name", k)
        ):
            en = norm_ws(recs[k].get("en_US", ""))
            ru = norm_ws(recs[k].get("ru_RU", ""))
            if en and ru and CYR_RE.search(ru):
                vanilla_charanames[k] = {"en_US": en, "ru_RU": ru}

    canonical_characters = {
        # Mandatory user-approved canon roster (aligned with official Russian release)
        "Ichigo Kurosaki": "Ичиго Куросаки",
        "Ichigo Kurosaki (Bankai)": "Ичиго Куросаки (банкай)",
        "Ichigo Kurosaki (Final Getsugatensho)": "Ичиго Куросаки (последний Гецугатэнсё)",
        "Ichigo Kurosaki (Thousand-Year Blood War)": "Ичиго Куросаки (арка Тысячелетней кровавой войны)",
        "Ichigo Kurosaki (The True Zangetsu)": "Ичиго Куросаки (настоящий Дзангэцу)",
        "Ichigo Kurosaki (Hollowfied)": "Ичиго Куросаки (пустофицированный)",
        "Ichigo Kurosaki (Awakening)": "Ичиго Куросаки (пробудившийся)",
        "White Ichigo": "Белый Ичиго",
        "White Ichigo (Bankai)": "Белый Ичиго (банкай)",
        "Uryu Ishida": "Урю Исида",
        "Ryuken Ishida": "Рюкэн Исида",
        "Soken Ishida": "Сокэн Исида",
        "Yasutora Sado": "Ясутора Садо",
        "Orihime Inoue": "Орихимэ Иноуэ",
        "Kisuke Urahara": "Кискэ Урахара",
        "Yoruichi Shihoin": "Ёруити Сихоин",
        "Renji Abarai": "Рэндзи Абараи",
        "Rukia Kuchiki": "Рукия Кучики",
        "Byakuya Kuchiki": "Бякуя Кучики",
        "Shuhei Hisagi": "Сюхэй Хисаги",
        "Rangiku Matsumoto": "Рангику Мацумото",
        "Izuru Kira": "Идзуру Кира",
        "Ikkaku Madarame": "Иккаку Мадарамэ",
        "Yumichika Ayasegawa": "Юмитика Аясэгава",
        "Shigekuni Genryusai Yamamoto": "Сигэкуни Гэнрюсай Ямамото",
        "Soi Fon": "Сой Фон",
        "Soi-Fon": "Сой Фон",
        "Gin Ichimaru": "Гин Итимару",
        "Retsu Unohana": "Рэцу Унохана",
        "Isane Kotetsu": "Исанэ Котэцу",
        "Hanataro Yamada": "Ханатаро Ямада",
        "Sosuke Aizen": "Соскэ Айдзэн",
        "Sosuke Aizen (Transcended)": "Соскэ Айдзэн (Возвысившийся)",
        "Sosuke Aizen (Awakened)": "Соскэ Айдзэн (пробуждённый)",
        "Sajin Komamura": "Сэйдзин Комамура",
        "Shunsui Kyoraku": "Сюнсуй Кёраку",
        "Nanao Ise": "Нанао Исэ",
        "Kaname Tosen": "Канамэ Тосэн",
        "Toshiro Hitsugaya": "Тосиро Хицугая",
        "Kenpachi Zaraki": "Кэнпати Дзараки",
        "Mayuri Kurotsuchi": "Маюри Куроцути",
        "Nemu Kurotsuchi": "Нэму Куроцути",
        "Jushiro Ukitake": "Дзюсиро Укитакэ",
        "Kaien Shiba": "Кайэн Сиба",
        "Kukaku Shiba": "Кукаку Сиба",
        "Ganju Shiba": "Гандзю Сиба",
        "Momo Hinamori": "Момо Хинамори",
        "Shinji Hirako": "Синдзи Хирако",
        "Hiyori Sarugaki": "Хиёри Саругаки",
        "Ichibe Hyosube": "Итибэ Хёсубэ",
        "Yhwach": "Яхве",
        "Zangetsu": "Дзангэцу",
        "Tensa Zangetsu": "Тэнса Дзангэцу",
        "Zangetsu (Fused)": "Дзангэцу (слияние)",
        "Zangetsu (Fusion)": "Дзангэцу (слияние)",
        "Young Zangetsu": "Молодой Дзангэцу",
        # Espada & Arrancar (verified against vanilla CommonText.cat & Scenario/*.cat)
        "Stark": "Старк",
        "Coyote Stark": "Койот Старк",
        "Coyote Starrk": "Койот Старк",
        "Lilinette": "Лилинетт",
        "Halibel": "Харрибэл",
        "Tier Halibel": "Тия Харрибэл",
        "Tier Harribel": "Тия Харрибэл",
        "Ulquiorra": "Улькиорра",
        "Ulquiorra Cifer": "Улькиорра Сифер",
        "Ulquiorra Shifar": "Улькиорра Сифер",
        "Nnoitora": "Ннойтора",
        "Nnoitora Gilga": "Ннойтора Дзируга",
        "Grimmjow": "Гриммджоу",
        "Grimmjow Jaegerjaquez": "Гриммджоу Джагерджак",
        "Grimmjow Jeagerjaques": "Гриммджоу Джагерджак",
        "Szayelaporro": "Заэляпорро",
        "Szayelaporro Granz": "Заэляпорро Гранц",
        "Szayelaporro Grantz": "Заэляпорро Гранц",
        "Aaroniero": "Аарониро",
        "Aaroniero Aaruruerie": "Аарониро Арруруэри",
        "Aaroniero Arruruerie": "Аарониро Арруруэри",
        "Nelliel": "Неллиель",
        "Nelliel Tu Odelschwanck": "Неллиель Ту Одершванк",
        "Nel": "Нелл",
        "Barragan": "Барагган",
        "Yammy": "Ямми",
        "Zommari Rureaux": "Зоммари Леру",
        "Luppi": "Луппи",
        "Dordoni": "Дордони",
        "Cirucci": "Чируччи",
        "Gantenbainne": "Гантенбейн",
        "Wonderweiss": "Вандервайс",
        "Pesche": "Пеше",
        "Dondochakka": "Дондочакка",
        "Ayon": "Айон",
        "Kon": "Кон",
    }

    # 4. Live Russian FGC slang (for training / balance / hitbox / framedata)
    fgc_slang = {
        "frame data": "фреймдата",
        "framedata": "фреймдата",
        "hitboxes": "хитбоксы",
        "hitbox": "хитбокс",
        "hurtboxes": "хёртбоксы",
        "hurtbox": "хёртбокс",
        "pushboxes": "пушбоксы",
        "pushbox": "пушбокс",
        "backdash": "бэкдэш",
        "sidestep": "сайдстеп",
        "option select": "опшн-селект",
        "whiff punish": "вифф-паниш",
        "frame trap": "фрейм-трап",
        "startup": "стартап",
        "active frames": "активные кадры",
        "recovery": "восстановление",
        "on block": "на блоке",
        "on hit": "на хите",
        "super armor": "суперброня",
    }

    # 5. Extract ALL 163 official in-game encyclopedia glossary terms (EXTRAS_GLOSSARY_YOUGO_*)
    vanilla_encyclopedia = {}
    for k in sorted(recs):
        if k.startswith("EXTRAS_GLOSSARY_YOUGO_") and not k.endswith("_EX"):
            en = norm_ws(recs[k].get("en_US", ""))
            ru = norm_ws(recs[k].get("ru_RU", ""))
            if en and ru and CYR_RE.search(ru):
                vanilla_encyclopedia[k] = {"en_US": en, "ru_RU": ru}

    # 6. Extract ALL vanilla stage names
    vanilla_stages = {}
    for k in sorted(recs):
        if k.startswith("battle_stage_name_"):
            en = norm_ws(recs[k].get("en_US", ""))
            ru = norm_ws(recs[k].get("ru_RU", ""))
            if en and ru and CYR_RE.search(ru):
                vanilla_stages[k] = {"en_US": en, "ru_RU": ru}

    # 7. Extract key vanilla UI / menu / pause / CPU / online terms
    ui_prefixes = (
        "OFFLINE_MENU_",
        "ONLINE_MENU_",
        "CPU_LEVEL_",
        "PAUSEMENU_",
        "COMMON_ON",
        "COMMON_OFF",
        "COMMON_ROOM_MATCH",
        "COMMON_FREE_MATCH",
        "COMMON_GUARD",
        "COMMON_KAKUSEI",
        "COMMON_KIKON",
        "COMMON_HOHOU",
        "COMMON_HAKUREIFU",
        "COMMON_REVERSEACTION",
        "SUBMENU_",
        "TXT_BTLBTN_",
    )
    vanilla_ui_terms = {}
    for k in sorted(recs):
        if k.startswith(ui_prefixes):
            en = norm_ws(recs[k].get("en_US", ""))
            ru = norm_ws(recs[k].get("ru_RU", ""))
            if en and ru and CYR_RE.search(ru) and len(en) <= 120:
                vanilla_ui_terms[k] = {"en_US": en, "ru_RU": ru}

    # 8. Strict Do-Not-Translate rules
    do_not_translate = {
        "rule": "NEVER translate songs, OST/BGM track titles, song lyrics, music band/group names, open-source licenses, or decorative uppercase EN graphic character headers.",
        "cat_key_prefixes": [
            "EXTRAS_SOUNDS_",
            "UNLOCK_BGM_",
            "EXTRAS_LICENCE_",
            "COMMON_CHARANAME_EN_",
        ],
        "cat_categories": [
            "bgm_title",
            "legal_license",
            "en_graphic_header",
        ],
        "dcreborn_directives": [
            "lyric",
            "bgmtrack",
        ],
        "dcreborn_keep_exact": [
            "ReBalance of Souls V2.0",
        ],
    }

    # 9. Forbidden mistranslations for automated QA linting
    forbidden_mistranslations = [
        {"pattern": r"\bр[эе]й[сш]и\b", "canonical": "духовные частицы", "severity": "error", "reason": "Official game term for Reishi is 'Духовные частицы' (never Рэйси/Рейши/Рэйши/Рейси)."},
        {"pattern": r"\bшинигами\b", "canonical": "Синигами", "severity": "error", "reason": "Official release spelling is 'Синигами'."},
        {"pattern": r"\bзанпакт\w*", "canonical": "Дзанпакто", "severity": "error", "reason": "Official release spelling is 'Дзанпакто'."},
        {"pattern": r"\bзанпакут\w*", "canonical": "Дзанпакто", "severity": "error", "reason": "Official release spelling is 'Дзанпакто'."},
        {"pattern": r"\bшика[йяею]\b", "canonical": "Сикай", "severity": "error", "reason": "Official release spelling is 'Сикай'."},
        {"pattern": r"\bшунпо\b", "canonical": "Хохо / Мгновенный шаг", "severity": "error", "reason": "Official game terms are 'Хохо' (Hohô) and 'Мгновенный шаг' (Flash Step)."},
        {"pattern": r"\bс[эе]йрейте\w*", "canonical": "Сэйрэйтэй", "severity": "error", "reason": "Official release spelling is 'Сэйрэйтэй'."},
        {"pattern": r"\bхуэко\s+мундо\b", "canonical": "Уэко Мундо", "severity": "error", "reason": "Official release spelling is 'Уэко Мундо'."},
        {"pattern": r"\bхьюэко\s+мундо\b", "canonical": "Уэко Мундо", "severity": "error", "reason": "Official release spelling is 'Уэко Мундо'."},
        {"pattern": r"\bкенпачи\b", "canonical": "Кэнпати", "severity": "error", "reason": "Official release spelling is 'Кэнпати Дзараки'."},
        {"pattern": r"\bзараки\b", "canonical": "Дзараки", "severity": "error", "reason": "Official release spelling is 'Кэнпати Дзараки'."},
        {"pattern": r"\bтоширо\b", "canonical": "Тосиро", "severity": "error", "reason": "Official release spelling is 'Тосиро Хицугая'."},
        {"pattern": r"\bшунсу[йяею]\b", "canonical": "Сюнсуй", "severity": "error", "reason": "Official release spelling is 'Сюнсуй Кёраку'."},
        {"pattern": r"\bкиске\b", "canonical": "Кискэ", "severity": "error", "reason": "Official release spelling is 'Кискэ Урахара'."},
        {"pattern": r"\bйоруич\w*|\bёруич\w*", "canonical": "Ёруити", "severity": "error", "reason": "Official release spelling is 'Ёруити Сихоин'."},
        {"pattern": r"\bюмичик\w*", "canonical": "Юмитика", "severity": "error", "reason": "Official release spelling is 'Юмитика Аясэгава'."},
        {"pattern": r"\bичиб[еэ]й?\b", "canonical": "Итибэ", "severity": "error", "reason": "Official release spelling is 'Итибэ Хёсубэ'."},
        {"pattern": r"\bгетсуг\w*", "canonical": "Гецугатэнсё", "severity": "error", "reason": "Official release spelling is 'Гецугатэнсё'."},
        {"pattern": r"\bгецугат[еэ]ншо\w*", "canonical": "Гецугатэнсё", "severity": "error", "reason": "Official release spelling is 'Гецугатэнсё'."},
        {"pattern": r"\bзанг[еэ]цу\b", "canonical": "Дзангэцу", "severity": "error", "reason": "Official release spelling is 'Дзангэцу'."},
        {"pattern": r"\bайзен\w*", "canonical": "Айдзэн", "severity": "error", "reason": "Official release spelling is 'Соскэ Айдзэн'."},
        {"pattern": r"\bсосук[еэ]\b|\bсоске\b", "canonical": "Соскэ", "severity": "error", "reason": "Official release spelling is 'Соскэ Айдзэн'."},
        {"pattern": r"\bулькиор[ауеыо]\b|\bулькиорой\b", "canonical": "Улькиорра", "severity": "error", "reason": "Official release spelling has double 'р': 'Улькиорра Сифер'."},
        {"pattern": r"\bишид[ауеыой]\b", "canonical": "Исида", "severity": "error", "reason": "Official release spelling is 'Урю/Рюкэн Исида'."},
        {"pattern": r"\bрюкен\w*", "canonical": "Рюкэн", "severity": "error", "reason": "Official release spelling is 'Рюкэн Исида'."},
        {"pattern": r"\bисане\b|\bкотецу\b", "canonical": "Исанэ Котэцу", "severity": "error", "reason": "Official release spelling is 'Исанэ Котэцу'."},
        {"pattern": r"\bя[х]?вач\w*|\bюха\s+бах\w*", "canonical": "Яхве", "severity": "error", "reason": "Official release spelling is 'Яхве'."},
        {"pattern": r"\bрецу\b", "canonical": "Рэцу", "severity": "error", "reason": "Official release spelling is 'Рэцу Унохана'."},
        {"pattern": r"\bрендж\w*|\bрендз\w*", "canonical": "Рэндзи", "severity": "error", "reason": "Official release spelling is 'Рэндзи Абараи'."},
        {"pattern": r"\bхиртбокс\w*|\bхартбокс\w*|\bхертбокс\w*", "canonical": "хёртбоксы", "severity": "error", "reason": "Approved FGC term with normative 'ё' is 'хёртбокс(ы)'."},
        {"pattern": r"\bдуховн\w+\s+давлени\w+", "canonical": "Духовная энергия", "severity": "error", "reason": "Official game term for Spiritual Pressure is 'Духовная энергия'."},
        {"pattern": r"\bсигнатурн\w+\s+при[её]м\w*", "canonical": "Коронный приём", "severity": "error", "reason": "Official game term for Signature Move is 'Коронный приём'."},
        {"pattern": r"\bшкал\w+\s+разворот\w+|\bразворотн\w+\s+действ\w+", "canonical": "Обратная шкала / Обратное действие", "severity": "error", "reason": "Official game terms for Reverse Gauge / Reverse Action are 'Обратная шкала' / 'Обратное действие'."},
        {"pattern": r"\bповторн\w+\s+пробуждени\w+", "canonical": "Второе пробуждение", "severity": "error", "reason": "Official game term for Reawakening is 'Второе пробуждение'."},
        {"pattern": r"\bбоев\w+\s+ярост\w+", "canonical": "Боевой дух", "severity": "error", "reason": "Official game term for Fighting Spirit is 'Боевой дух'."},
    ]

    # 10. Normative ё policy
    normative_yo = {
        "required": True,
        "policy": "Full normative Russian ё/Ё MUST be used everywhere in our translations.",
        "common_examples": {
            "прием": "приём",
            "пробужденный": "пробуждённый",
            "еще": "ещё",
            "перекресток": "перекрёсток",
            "тяжелый": "тяжёлый",
            "черный": "чёрный",
            "темный": "тёмный",
            "идет": "идёт",
            "дает": "даёт",
            "берет": "берёт",
            "убьет": "убьёт",
            "умрет": "умрёт",
            "произойдет": "произойдёт",
            "вернется": "вернётся",
            "вперед": "вперёд",
            "твое": "твоё",
            "мое": "моё",
            "свое": "своё",
            "все (в значении everything)": "всё",
        },
    }

    glossary = {
        "meta": {
            "version": 1,
            "source_vanilla_cat": str(VANILLA_COMMON),
            "vanilla_common_key_count": len(recs),
            "full_normative_yo": True,
        },
        "game_mechanics": game_mechanics,
        "bleach_canon": bleach_canon,
        "characters": canonical_characters,
        "fgc_slang": fgc_slang,
        "do_not_translate": do_not_translate,
        "forbidden_mistranslations": forbidden_mistranslations,
        "normative_yo": normative_yo,
        "vanilla_official_encyclopedia": vanilla_encyclopedia,
        "vanilla_charanames_raw": vanilla_charanames,
        "vanilla_stages_raw": vanilla_stages,
        "vanilla_ui_terms_raw": vanilla_ui_terms,
    }

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(glossary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        f"Wrote {OUT_PATH}: {len(game_mechanics)} mechanics, {len(bleach_canon)} canon terms, "
        f"{len(canonical_characters)} characters, {len(fgc_slang)} FGC terms, "
        f"{len(vanilla_encyclopedia)} official encyclopedia terms, {len(vanilla_stages)} stages, "
        f"{len(vanilla_ui_terms)} UI terms, {len(forbidden_mistranslations)} forbidden rules."
    )
    return glossary


if __name__ == "__main__":
    build_glossary()
