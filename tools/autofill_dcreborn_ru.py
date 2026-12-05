r"""Auto-match non-song subtitles from d:\BleachRO-RU\exports\03_dcreborn_subtitles_and_lyrics.csv
against ALL official Russian Text\*.cat files (READ-ONLY) and emit
d:\BleachRO-RU\audit_data\dcreborn_autofill.json.

STRICT RULES:
- SKIP ALL song lyrics (bgm_lyric / lyric) and OST/BGM titles (bgm_title / bgmtrack).
- Keep mod title 'ReBalance of Souls V2.0' untranslated.
- Match by exact subtitle key first, then speaker-aware normalized EN, then loose/CI EN.
- Collapse embedded newlines to single spaces and guarantee zero '|' pipes in Russian text.
- Apply safe unambiguous normative 'ё'/'Ё' normalization on matched lines (while also keeping raw official RU).
"""
from __future__ import annotations

import csv
import json
import re
import struct
import zlib
from collections import Counter, defaultdict
from pathlib import Path

GAME = Path(r"D:\SteamLibrary\steamapps\common\BLEACH Rebirth of Souls")
VANILLA = GAME / "_launcher_vanilla_backup"
CSV_PATH = Path(r"d:\BleachRO-RU\exports\03_dcreborn_subtitles_and_lyrics.csv")
GLOSSARY_PATH = Path(r"d:\BleachRO-RU\glossary\bleach_official_glossary.json")
OUT_PATH = Path(r"d:\BleachRO-RU\audit_data\dcreborn_autofill.json")

CYR_RE = re.compile(r"[А-Яа-яЁё]")
TAG_RE = re.compile(r"<[^>]+>")

# Exact speaker -> character ID prefixes (used to disambiguate identical EN lines across speakers)
SPEAKER_TO_PREFIXES: dict[str, tuple[str, ...]] = {
    "Ichigo Kurosaki": ("pl000", "pl001", "pl002", "pl051"),
    "Ichigo Kurosaki (The True Zangetsu)": ("pl051", "pl000", "pl002"),
    "Uryu Ishida": ("pl003",),
    "Yasutora Sado": ("pl004",),
    "Zangetsu": ("pl005", "ad017"),
    "Zangetsu (Fused)": ("pl005", "ad616"),
    "Tensa Zangetsu": ("ad616", "pl005"),
    "Kisuke Urahara": ("pl006",),
    "Yoruichi Shihoin": ("pl007", "ad001"),
    "Renji Abarai": ("pl008",),
    "Rukia Kuchiki": ("pl010",),
    "Shuhei Hisagi": ("pl011",),
    "Rangiku Matsumoto": ("pl012",),
    "Izuru Kira": ("pl013",),
    "Ikkaku Madarame": ("pl014",),
    "Yumichika Ayasegawa": ("pl015", "ad029"),
    "Shigekuni Genryusai Yamamoto": ("pl016",),
    "Soi-Fon": ("pl017",),
    "Gin Ichimaru": ("pl018",),
    "Retsu Unohana": ("pl019",),
    "Sosuke Aizen": ("pl020", "pl044", "pl021"),
    "Sosuke Aizen (Transcended)": ("pl021", "pl020", "pl044"),
    "Byakuya Kuchiki": ("pl022",),
    "Sajin Komamura": ("pl023",),
    "Shunsui Kyoraku": ("pl024",),
    "Kaname Tosen": ("pl025",),
    "Toshiro Hitsugaya": ("pl026",),
    "Kenpachi Zaraki": ("pl027",),
    "Mayuri Kurotsuchi": ("pl029",),
    "Kaien Shiba": ("pl031",),
    "Shinji Hirako": ("pl032",),
    "Coyote Stark": ("pl033", "pl043"),
    "Tier Halibel": ("pl035",),
    "Ulquiorra Cifer": ("pl036",),
    "Nnoitora Gilga": ("pl037",),
    "Grimmjow Jaegerjaquez": ("pl038",),
    "Szayelaporro Granz": ("pl039",),
    "Isane Kotetsu": ("pl040", "ad024"),
    "Aaroniero Aaruruerie": ("pl041", "en037"),
    "Nelliel Tu Odelschwanck": ("pl042", "ad006"),
    "Ichibe Hyosube": ("pl050",),
    "Yhwach": ("pl052",),
    "Ryuken Ishida": ("pl053",),
    "Momo Hinamori": ("ad018",),
    "Hiyori Sarugaki": ("ad019",),
}

# 100% unambiguous Russian words where 'е' should ALWAYS be normative 'ё'
# (NO homographs like все/всё, узнаем/узнаём, небо/нёбо, мел/мёл, села/сёла!)
UNAMBIGUOUS_YO_EXACT: dict[str, str] = {
    "еще": "ещё",
    "вперед": "вперёд",
    "наперед": "наперёд",
    "твое": "твоё",
    "мое": "моё",
    "свое": "своё",
    "твоем": "твоём",
    "моем": "моём",
    "своем": "своём",
    "твоей": "твоей",  # untouched
    "ее": "её",
    "нее": "неё",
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
    "темный": "тёмный",
    "темная": "тёмная",
    "темное": "тёмное",
    "темные": "тёмные",
    "темного": "тёмного",
    "темной": "тёмной",
    "темным": "тёмным",
    "темную": "тёмную",
    "темных": "тёмных",
    "тяжелый": "тяжёлый",
    "тяжелая": "тяжёлая",
    "тяжелое": "тяжёлое",
    "тяжелые": "тяжёлые",
    "тяжелого": "тяжёлого",
    "тяжелой": "тяжёлой",
    "тяжелым": "тяжёлым",
    "тяжелую": "тяжёлую",
    "тяжелых": "тяжёлых",
    "легкий": "лёгкий",
    "легкая": "лёгкая",
    "легкое": "лёгкое",
    "легкие": "лёгкие",
    "легкого": "лёгкого",
    "легкой": "лёгкой",
    "легким": "лёгким",
    "легкую": "лёгкую",
    "легких": "лёгких",
    "жесткий": "жёсткий",
    "жесткая": "жёсткая",
    "жесткое": "жёсткое",
    "жесткие": "жёсткие",
    "жестко": "жёстко",
    "четкий": "чёткий",
    "четко": "чётко",
    "мертвый": "мёртвый",
    "мертвая": "мёртвая",
    "мертвое": "мёртвое",
    "мертвые": "мёртвые",
    "мертвых": "мёртвых",
    "мертвец": "мертвец",  # untouched
    "теплый": "тёплый",
    "теплая": "тёплая",
    "теплое": "тёплое",
    "теплые": "тёплые",
    "зеленый": "зелёный",
    "зеленая": "зелёная",
    "зеленое": "зелёное",
    "зеленые": "зелёные",
    "желтый": "жёлтый",
    "желтая": "жёлтая",
    "желтое": "жёлтое",
    "желтые": "жёлтые",
    "серьезный": "серьёзный",
    "серьезная": "серьёзная",
    "серьезное": "серьёзное",
    "серьезные": "серьёзные",
    "серьезно": "серьёзно",
    "серьезнее": "серьёзнее",
    "серьезность": "серьёзность",
    "серьезности": "серьёзности",
    "серьезностью": "серьёзностью",
    "серьезного": "серьёзного",
    "серьезной": "серьёзной",
    "серьезным": "серьёзным",
    "серьезную": "серьёзную",
    "серьезных": "серьёзных",
    "всерьез": "всерьёз",
    "лед": "лёд",
    "полет": "полёт",
    "полета": "полёта",
    "полете": "полёте",
    "счет": "счёт",
    "насчет": "насчёт",
    "отчет": "отчёт",
    "почет": "почёт",
    "расчет": "расчёт",
    "копье": "копьё",
    "острие": "остриё",
    "зверье": "зверьё",
    "гнилье": "гнильё",
    "вранье": "враньё",
    "дурье": "дурьё",
    "живье": "живьё",
    "живьем": "живьём",
    "вдвоем": "вдвоём",
    "втроем": "втроём",
    "вчетвером": "вчетвером",  # untouched
    "нипочем": "нипочём",
    "причем": "причём",
    "почем": "почём",
    "о чем": "о чём",
    "ни о чем": "ни о чём",
    "перекресток": "перекрёсток",
    "ребенок": "ребёнок",
    "котенок": "котёнок",
    "щенок": "щенок",  # untouched
    "черт": "чёрт",
    "чертов": "чёртов",
    "чертова": "чёртова",
    "чертово": "чёртово",
    "чертовы": "чёртовы",
    "чертовски": "чёртовски",
    "пес": "пёс",
    "звезд": "звёзд",
    "звездам": "звёздам",
    "звездами": "звёздами",
    "звездах": "звёздах",
    "гнезда": "гнезда",  # homograph (гнезда́ vs гнёзда) -> untouched
    "щеке": "щеке",  # untouched
    "пощечина": "пощёчина",
    "челюсть": "челюсть",  # untouched
    "плечо": "плечо",  # untouched
    "решетка": "решётка",
    "решетку": "решётку",
    "веревки": "верёвки",
    "веревку": "верёвку",
    "веревка": "верёвка",
    "веревкой": "верёвкой",
    "ковер": "ковёр",
    "костер": "костёр",
    "шатер": "шатёр",
    "актер": "актёр",
    "боксер": "боксёр",
    "партнер": "партнёр",
    "партнера": "партнёра",
    "тренировка": "тренировка",  # untouched
    "надежный": "надёжный",
    "надежная": "надёжная",
    "надежное": "надёжное",
    "надежно": "надёжно",
    "безнадежный": "безнадёжный",
    "безнадежно": "безнадёжно",
    "ученый": "учёный",
    "ученого": "учёного",
    "ученые": "учёные",
    "пробужденный": "пробуждённый",
    "пробужденная": "пробуждённая",
    "пробужденное": "пробуждённое",
    "пробужденные": "пробуждённые",
    "рожденный": "рождённый",
    "рожденная": "рождённая",
    "прирожденный": "прирождённый",
    "обреченный": "обречённый",
    "обречен": "обречён",
    "обречена": "обречена",  # untouched
    "обречены": "обречены",  # untouched
    "заключенный": "заключённый",
    "пораженный": "поражённый",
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
    "разъяренный": "разъярённый",
    "ослепленный": "ослеплённый",
    "вдохновленный": "вдохновлённый",
    "вооруженный": "вооружённый",
    "напряженный": "напряжённый",
    "подчиненный": "подчинённый",
    "подчиненные": "подчинённые",
    "подчиненных": "подчинённых",
    "определен": "определён",
    "определенный": "определённый",
    "определенная": "определённая",
    "определенное": "определённое",
    "определенные": "определённые",
    "определенно": "определённо",
    "предрешен": "предрешён",
    "удивлен": "удивлён",
    "впечатлен": "впечатлён",
    "разочарован": "разочарован",  # untouched
    "польщен": "польщён",
    "убежден": "убеждён",
    "принужден": "принуждён",
    "вынужден": "вынужден",  # untouched
    "защищен": "защищён",
    "лишен": "лишён",
    "решен": "решён",
    "спасен": "спасён",
    "побежден": "побеждён",
    "раздражен": "раздражён",
    "поглощен": "поглощён",
    "окружен": "окружён",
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
    "выйдет": "выйдет",  # untouched (stress on вы)
    "произойдет": "произойдёт",
    "обойдется": "обойдётся",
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
    "выберется": "выберется",  # untouched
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
    "отнимет": "отнимет",  # untouched
    "живет": "живёт",
    "живешь": "живёшь",
    "живем": "живём",
    "живете": "живёте",
    "выживет": "выживет",  # untouched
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
    "ведет": "ведёт",
    "ведешь": "ведёшь",
    "ведем": "ведём",
    "приведет": "приведёт",
    "уведет": "уведёт",
    "проведет": "проведёт",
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
    "сечет": "сечёт",
    "рассечет": "рассечёт",
    "бережет": "бережёт",
    "сбережет": "сбережёт",
    "поможет": "поможет",  # untouched
    "сможет": "сможет",  # untouched
    "растет": "растёт",
    "вырастет": "вырастет",  # untouched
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
    "вырвется": "вырвется",  # untouched
    "поет": "поёт",
    "смеется": "смеётся",
    "смеешься": "смеёшься",
    "посмеешь": "посмеешь",  # untouched
    "признает": "признает",  # ambiguous (признает/признаёт) -> leave untouched!
    "узнает": "узнает",  # ambiguous -> untouched!
    "сотрет": "сотрёт",
    "сотрешь": "сотрёшь",
    "протрет": "протрёт",
    "трясет": "трясёт",
    "трясется": "трясётся",
    "ревет": "ревёт",
    "плывет": "плывёт",
    "плюет": "плюёт",
    "клюет": "клюёт",
    "жует": "жуёт",
    "шлет": "шлёт",
    "пришлет": "пришлёт",
    "пересечет": "пересечёт",
    "зажжет": "зажжёт",
    "пожнет": "пожнёт",
    "уснет": "уснёт",
    "проснется": "проснётся",
    "коснется": "коснётся",
    "прикоснется": "прикоснётся",
    "столкнется": "столкнётся",
    "столкнешься": "столкнёшься",
    "улыбнется": "улыбнётся",
    "сверкнет": "сверкнёт",
    "вспыхнет": "вспыхнет",  # untouched
    "исчезнет": "исчезнет",  # untouched
    "промелькнет": "промелькнёт",
    "рухнет": "рухнет",  # untouched
    "погибнет": "погибнет",  # untouched
    "шагнет": "шагнёт",
    "взмахнет": "взмахнёт",
    "вздохнет": "вздохнёт",
    "отдохнет": "отдохнёт",
    "отдохнем": "отдохнём",
    "дохнет": "дохнет",  # ambiguous -> untouched
    "проклянет": "проклянёт",
    "потрясет": "потрясёт",
    "привлечет": "привлечёт",
    "поглотит": "поглотит",  # untouched
    "обретет": "обретёт",
    "обретешь": "обретёшь",
    "обретем": "обретём",
    "приобретет": "приобретёт",
    "поведет": "поведёт",
    "отведет": "отведёт",
    "снесет": "снесёт",
    "вознесет": "вознесёт",
    "понесет": "понесёт",
    "понесешь": "понесёшь",
    "перенесет": "перенесёт",
    "разнесет": "разнесёт",
    "разнесешь": "разнесёшь",
    "вынесет": "вынесет",  # untouched
    "превзойдет": "превзойдёт",
    "превзойдешь": "превзойдёшь",
    "перейдет": "перейдёт",
    "сойдет": "сойдёт",
    "сойдешь": "сойдёшь",
    "взойдет": "взойдёт",
    "снизойдет": "снизойдёт",
    "разойдется": "разойдётся",
    "везет": "везёт",
    "повезет": "повезёт",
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
    "в чем": "в чём",
    "на чем": "на чём",
    "при чем": "при чём",
    "какого черта": "какого чёрта",
    "к черту": "к чёрту",
    "все было": "всё было",
    "все твоё": "всё твоё",
    "все твое": "всё твоё",
    "все моё": "всё моё",
    "все мое": "всё моё",
    "все своё": "всё своё",
    "все свое": "всё своё",
    "все равно": "всё равно",
    "все еще": "всё ещё",
    "все ещё": "всё ещё",
    "все это": "всё это",
    "все в порядке": "всё в порядке",
    "все кончено": "всё кончено",
    "все пропало": "всё пропало",
    "все понятно": "всё понятно",
    "все ясно": "всё ясно",
    "вот и все": "вот и всё",
    "это все": "это всё",
    "это не все": "это не всё",
    "во всем": "во всём",
    "обо всем": "обо всём",
    "при всем": "при всём",
    "все, что": "всё, что",
    "все-таки": "всё-таки",
    "все же": "всё же",
    "все больше": "всё больше",
    "все меньше": "всё меньше",
    "все сильнее": "всё сильнее",
    "все слабее": "всё слабее",
    "все быстрее": "всё быстрее",
    "все дальше": "всё дальше",
    "все ближе": "всё ближе",
    "все хуже": "всё хуже",
    "все лучше": "всё лучше",
    "ни при чем": "ни при чём",
    "не при чем": "ни при чём",
    "прежде всего": "прежде всего",  # untouched
    "почти все": "почти все",  # ambiguous -> untouched
}
# Filter out no-op entries
UNAMBIGUOUS_YO_WORDS = {k: v for k, v in UNAMBIGUOUS_YO_EXACT.items() if " " not in k and "-" not in k and k != v}
UNAMBIGUOUS_YO_PHRASES = {k: v for k, v in UNAMBIGUOUS_YO_EXACT.items() if (" " in k or "-" in k) and k != v}

WORD_RE = re.compile(r"[А-Яа-яЁё]+")


def preserve_case(src: str, dst: str) -> str:
    if src.isupper():
        return dst.upper()
    if src and src[0].isupper():
        return dst[0].upper() + dst[1:]
    return dst


def normalize_yo_safe(text: str) -> tuple[str, int]:
    """Apply ONLY 100% unambiguous Russian ё replacements, preserving case."""
    changes = 0
    out = text

    # Multi-word unambiguous phrases first (e.g., "все равно" -> "всё равно")
    # Guard: never turn stressed-не "не о чем" / "не в чем" / "не на чем" into "не о чём"!
    for src_p, dst_p in UNAMBIGUOUS_YO_PHRASES.items():
        pat = re.compile(r"(?<![А-Яа-яЁё])" + re.escape(src_p) + r"(?![А-Яа-яЁё])", re.I)

        def _rep_phrase(m: re.Match) -> str:
            nonlocal changes
            if src_p in ("о чем", "в чем", "на чем"):
                prefix = out[: m.start()]
                if re.search(r"(?<![А-Яа-яЁё])не\s+$", prefix, re.I):
                    return m.group(0)
            orig = m.group(0)
            rep = preserve_case(orig, dst_p)
            if rep != orig:
                changes += 1
            return rep

        out = pat.sub(_rep_phrase, out)

    # Single unambiguous words
    def _rep_word(m: re.Match) -> str:
        nonlocal changes
        w = m.group(0)
        wl = w.lower()
        if wl in UNAMBIGUOUS_YO_WORDS:
            rep = preserve_case(w, UNAMBIGUOUS_YO_WORDS[wl])
            if rep != w:
                changes += 1
            return rep
        return w

    out = WORD_RE.sub(_rep_word, out)
    return out, changes


def parse_pzzecat_exact(path: Path) -> dict[str, dict[str, str]]:
    blob = path.read_bytes()
    assert blob[:8] == b"PZZEcat\x00", f"Not PZZEcat: {path}"
    data = zlib.decompress(blob[0x18:])
    _n0, count, _unk = struct.unpack_from("<3I", data, 0)
    offs = struct.unpack_from(f"<{count}I", data, 12)
    sizes = struct.unpack_from(f"<{count}I", data, 12 + 4 * count)
    out: dict[str, dict[str, str]] = {}
    for i in range(count):
        a = offs[i]
        b = a + sizes[i]
        nlang = struct.unpack_from("<9I", data, a)[8]
        parts = data[a + 36 : b].split(b"\x00")
        k = parts[0].decode("utf-8", "replace")
        vals = {}
        for j in range(nlang):
            vals[parts[1 + j * 2].decode("utf-8", "replace")] = parts[
                2 + j * 2
            ].decode("utf-8", "replace")
        out[k] = vals
    return out


def norm_ws(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def norm_loose(s: str) -> str:
    s = TAG_RE.sub("", s)
    s = (
        s.replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u2026", "...")
        .replace("\u2014", "-")
        .replace("\u2013", "-")
    )
    return re.sub(r"\s+", " ", s).strip()


LATIN_TO_CYR_LOOKALIKE = str.maketrans("ABCEHKMOPTXacekopxy", "АВСЕНКМОРТХасекорху")
MIXED_SCRIPT_RE = re.compile(r"[A-Za-zА-Яа-яЁё]+")


def fix_cyr_homoglyphs(s: str) -> str:
    def _fix(m: re.Match) -> str:
        tok = m.group(0)
        if re.search(r"[A-Za-z]", tok) and re.search(r"[А-Яа-яЁё]", tok):
            return tok.translate(LATIN_TO_CYR_LOOKALIKE)
        return tok
    return MIXED_SCRIPT_RE.sub(_fix, s)


def clean_ru_for_dcreborn(s: str) -> str:
    s = TAG_RE.sub("", s)
    s = s.replace("|", " / ")
    s = fix_cyr_homoglyphs(s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def pick_best_candidate(
    candidates: list[tuple[str, str, str]],
    speaker: str,
) -> tuple[str, str, str]:
    """Choose best (key, ru, source_cat) candidate preferring exact speaker prefix,
    then battle/action voice files (act000_id / CommonText), then most common RU.
    """
    if len(candidates) == 1:
        return candidates[0]

    prefs = SPEAKER_TO_PREFIXES.get(speaker, ())
    if prefs:
        spk_hits = [c for c in candidates if any(c[0].startswith(p) for p in prefs)]
        if spk_hits:
            # Prefer act* battle lines if available
            act_hits = [c for c in spk_hits if "act" in c[0] or "sys" in c[0]]
            return act_hits[0] if act_hits else spk_hits[0]

    # Prefer battle voice / act files over story dialogue
    act_cands = [c for c in candidates if "act" in c[0] or c[2] == "Text/Scenario/act000_id.cat"]
    pool = act_cands if act_cands else candidates
    freq = Counter(clean_ru_for_dcreborn(c[1]) for c in pool)
    best_ru = freq.most_common(1)[0][0]
    for c in pool:
        if clean_ru_for_dcreborn(c[1]) == best_ru:
            return c
    return pool[0]


def main() -> None:
    glossary = json.loads(GLOSSARY_PATH.read_text(encoding="utf-8")) if GLOSSARY_PATH.is_file() else {}
    canon_chars = glossary.get("characters", {})

    key_to_ru: dict[str, tuple[str, str, str]] = {}
    en_exact: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    en_loose: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    en_ci: dict[str, list[tuple[str, str, str]]] = defaultdict(list)

    all_cats = sorted((GAME / "Text").rglob("*.cat"))
    cat_count = 0
    # Pass 1: Vanilla backups where present, otherwise current .cat
    for cf in all_cats:
        rel = cf.relative_to(GAME)
        vp = VANILLA / rel
        src_path = vp if vp.is_file() else cf
        recs = parse_pzzecat_exact(src_path)
        cat_count += 1
        rel_str = rel.as_posix()
        for k, vals in recs.items():
            en = vals.get("en_US", "")
            ru = vals.get("ru_RU", "")
            if not en or not ru or not CYR_RE.search(ru):
                continue
            key_to_ru.setdefault(k, (en, ru, rel_str))
            en_exact[norm_ws(en)].append((k, ru, rel_str))
            en_loose[norm_loose(en)].append((k, ru, rel_str))
            en_ci[norm_loose(en).lower()].append((k, ru, rel_str))

    # Pass 2: Patched .cat files for any valid Cyrillic keys added in patch (not in vanilla)
    for cf in all_cats:
        rel = cf.relative_to(GAME)
        vp = VANILLA / rel
        if not vp.is_file():
            continue
        recs = parse_pzzecat_exact(cf)
        rel_str = rel.as_posix()
        for k, vals in recs.items():
            if k in key_to_ru:
                continue
            en = vals.get("en_US", "")
            ru = vals.get("ru_RU", "")
            if en and ru and CYR_RE.search(ru):
                key_to_ru.setdefault(k, (en, ru, rel_str))
                en_exact[norm_ws(en)].append((k, ru, rel_str))
                en_loose[norm_loose(en)].append((k, ru, rel_str))
                en_ci[norm_loose(en).lower()].append((k, ru, rel_str))

    # Read 03_dcreborn_subtitles_and_lyrics.csv
    rows = []
    with CSV_PATH.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            rows.append(row)

    skipped_counts: Counter[str] = Counter()
    match_breakdown: Counter[str] = Counter()
    speakers_seen: set[str] = set()

    matched_by_key: dict[str, dict] = {}
    matched_by_en_acc: dict[str, dict] = {}
    unmatched_acc: dict[str, dict] = {}
    title_keep: dict[str, str] = {}

    total_yo_changes = 0
    matched_row_count = 0
    unmatched_row_count = 0

    for row in rows:
        cat = row["category"]
        if cat in ("bgm_lyric", "bgm_title"):
            skipped_counts[cat] += 1
            continue

        en = row["en_US"]
        key = row["key"]
        m_spk = re.search(r"speaker=([^|]+)", row["notes"])
        speaker = m_spk.group(1).strip() if m_spk else ""
        if speaker:
            speakers_seen.add(speaker)

        if cat == "reborn_title":
            title_keep[en] = en
            match_breakdown["title_keep"] += 1
            continue

        matched_cand: tuple[str, str, str] | None = None
        mtype: str | None = None
        all_ru_variants: list[str] = []

        # 1. Exact subtitle key match
        if cat == "action_sub_subtitle":
            parts = key.split(":", 2)
            tkey = parts[2] if len(parts) == 3 else ""
            if tkey and tkey in key_to_ru:
                _oen, oru, ocat = key_to_ru[tkey]
                matched_cand = (tkey, oru, ocat)
                mtype = "exact_key"

        # 2. Exact whitespace-normalized EN match (speaker-aware)
        if not matched_cand:
            nw = norm_ws(en)
            if nw in en_exact:
                cands = en_exact[nw]
                matched_cand = pick_best_candidate(cands, speaker)
                mtype = "exact_en"
                all_ru_variants = sorted({clean_ru_for_dcreborn(c[1]) for c in cands})

        # 3. Loose punctuation/tag-normalized EN match
        if not matched_cand:
            nl = norm_loose(en)
            if nl in en_loose:
                cands = en_loose[nl]
                matched_cand = pick_best_candidate(cands, speaker)
                mtype = "loose_en"
                all_ru_variants = sorted({clean_ru_for_dcreborn(c[1]) for c in cands})

        # 4. Case-insensitive normalized EN match
        if not matched_cand:
            nci = norm_loose(en).lower()
            if nci in en_ci:
                cands = en_ci[nci]
                matched_cand = pick_best_candidate(cands, speaker)
                mtype = "ci_en"
                all_ru_variants = sorted({clean_ru_for_dcreborn(c[1]) for c in cands})

        if matched_cand:
            matched_row_count += 1
            match_breakdown[mtype] += 1
            src_key, raw_ru, src_cat = matched_cand
            cleaned_ru = clean_ru_for_dcreborn(raw_ru)
            yo_ru, n_ch = normalize_yo_safe(cleaned_ru)
            total_yo_changes += n_ch
            assert "|" not in yo_ru and "\n" not in yo_ru and "\r" not in yo_ru

            if cat == "action_sub_subtitle":
                tkey = key.split(":", 2)[2]
                matched_by_key[tkey] = {
                    "en": en,
                    "ru": yo_ru,
                    "ru_raw_official": cleaned_ru,
                    "speaker": speaker,
                    "source_key": src_key,
                    "source_cat": src_cat,
                    "match_type": mtype,
                }

            # Also record under matched_by_en so vline/rsubtitle/kline lookups work cleanly
            if en not in matched_by_en_acc:
                matched_by_en_acc[en] = {
                    "ru": yo_ru,
                    "ru_raw_official": cleaned_ru,
                    "source_key": src_key,
                    "source_cat": src_cat,
                    "match_type": mtype,
                    "count": 1,
                    "categories": [cat],
                    "speakers": [speaker] if speaker else [],
                    "other_official_variants": [v for v in all_ru_variants if v != cleaned_ru],
                }
            else:
                ent = matched_by_en_acc[en]
                ent["count"] += 1
                if cat not in ent["categories"]:
                    ent["categories"].append(cat)
                if speaker and speaker not in ent["speakers"]:
                    ent["speakers"].append(speaker)
        else:
            unmatched_row_count += 1
            match_breakdown["unmatched"] += 1
            if en not in unmatched_acc:
                unmatched_acc[en] = {
                    "en": en,
                    "count": 1,
                    "categories": [cat],
                    "speakers": [speaker] if speaker else [],
                    "sample_keys": [key],
                }
            else:
                ent = unmatched_acc[en]
                ent["count"] += 1
                if cat not in ent["categories"]:
                    ent["categories"].append(cat)
                if speaker and speaker not in ent["speakers"]:
                    ent["speakers"].append(speaker)
                if len(ent["sample_keys"]) < 5:
                    ent["sample_keys"].append(key)

    # Map all 46 speakers to canonical Russian names
    speakers_official_ru: dict[str, str] = {}
    for sp in sorted(speakers_seen):
        if sp == "???":
            speakers_official_ru[sp] = "???"
        elif sp in canon_chars:
            speakers_official_ru[sp] = canon_chars[sp]
        else:
            speakers_official_ru[sp] = sp  # Flag if anything missing!

    unmatched_list = sorted(
        unmatched_acc.values(),
        key=lambda x: (-x["count"], x["speakers"][0] if x["speakers"] else "", x["en"]),
    )

    ready_by_key = {k: v["ru"] for k, v in sorted(matched_by_key.items())}
    ready_by_en = {k: v["ru"] for k, v in sorted(matched_by_en_acc.items())}

    result = {
        "meta": {
            "source_csv": str(CSV_PATH),
            "cats_scanned": cat_count,
            "official_keys_indexed": len(key_to_ru),
            "total_csv_rows": len(rows),
            "skipped_songs_and_lyrics": dict(skipped_counts),
            "skipped_total": sum(skipped_counts.values()),
            "non_song_rows": len(rows) - sum(skipped_counts.values()),
            "title_keep_count": len(title_keep),
            "matched_rows": matched_row_count,
            "unmatched_rows": unmatched_row_count,
            "unique_matched_by_key": len(matched_by_key),
            "unique_matched_by_en": len(matched_by_en_acc),
            "unique_unmatched_en": len(unmatched_list),
            "match_breakdown": dict(match_breakdown),
            "safe_yo_replacements_applied": total_yo_changes,
            "unique_speakers": len(speakers_official_ru),
        },
        "speakers_official_ru": speakers_official_ru,
        "title_keep": title_keep,
        "ready_to_merge_by_key": ready_by_key,
        "ready_to_merge_by_en": ready_by_en,
        "matched_by_key": matched_by_key,
        "matched_by_en": matched_by_en_acc,
        "unmatched_unique_en": unmatched_list,
    }

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Sanity check: all speakers resolved (except "???")
    unresolved_speakers = [s for s, r in speakers_official_ru.items() if s != "???" and s == r]
    print("=== autofill_dcreborn_ru.py SUMMARY ===")
    print(json.dumps(result["meta"], ensure_ascii=False, indent=2))
    print(f"Unresolved speakers: {unresolved_speakers}")


if __name__ == "__main__":
    main()
