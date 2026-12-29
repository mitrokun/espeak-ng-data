"""
Модуль для преобразования английских слов в русское фонетическое представление.
Активируется, только если установлена библиотека `eng-to-ipa`.
"""
import logging
import re
import unicodedata
from typing import Match

import eng_to_ipa as ipa

_LOGGER = logging.getLogger(__name__)

# Предкомпилированные регулярки для пост-обработки русской фонетики
_RE_DOUBLE_Y = re.compile(r'йй')
_RE_SOFT_SIGN = re.compile(r'(дж|[чшщж])ь')
_RE_SLASHES = re.compile(r'[/]')

# Символы пали и санскрита (диакритика -> базовая латиница для словаря исключений)
PALI_MAP = {
    "ā": "a", "Ā": "A", "ī": "i", "Ī": "I", "ū": "u", "Ū": "U",
    "ṭ": "t", "Ṭ": "T", "ḍ": "d", "Ḍ": "D", "ṇ": "n", "Ṇ": "N",
    "ḷ": "l", "Ḷ": "L", "ḹ": "l", "Ḹ": "L",
    "ṃ": "m", "Ṃ": "M", "ṁ": "m", "Ṁ": "M",
    "ṅ": "n", "Ṅ": "N", "ŋ": "n", "Ŋ": "N", "ñ": "n", "Ñ": "N",
    # редкие санскритские символы в комментариях
    "ś": "s", "Ś": "S", "ṣ": "s", "Ṣ": "S", "ḥ": "h", "Ḥ": "H",
    "ṛ": "r", "Ṛ": "R", "ṝ": "r", "Ṝ": "R",
    "ē": "e", "Ē": "E", "ō": "o", "Ō": "O",
}
_PALI_CHARS = frozenset(PALI_MAP.keys())
_PALI_TRANS = str.maketrans(PALI_MAP)
_PALI_CHARS_STR = "".join(re.escape(c) for c in PALI_MAP)

# Транслитерация пали/санскрита -> кириллица (длинные диграфы идут первыми)
_PALI_TO_RU_MAP = [
    ("jh", "джх"), ("ch", "чх"), ("kh", "кх"), ("gh", "гх"),
    ("th", "тх"), ("dh", "дх"), ("ph", "пх"), ("bh", "бх"),
    ("sh", "ш"), ("ś", "ш"), ("ṣ", "ш"),
    ("ṝ", "ри"), ("ṛ", "ри"),
    ("ṅ", "нг"), ("ŋ", "нг"), ("ñ", "нь"),
    ("ṃ", "м"), ("ṁ", "м"), ("ḥ", "х"),
    ("c", "ч"), ("j", "дж"), ("y", "й"),
    ("ā", "а"), ("ī", "и"), ("ū", "у"), ("ē", "е"), ("ō", "о"),
    ("ṭ", "т"), ("ḍ", "д"), ("ṇ", "н"), ("ḷ", "л"), ("ḹ", "л"),
    ("a", "а"), ("b", "б"), ("d", "д"), ("e", "е"), ("f", "ф"),
    ("g", "г"), ("h", "х"), ("i", "и"), ("k", "к"), ("l", "л"),
    ("m", "м"), ("n", "н"), ("o", "о"), ("p", "п"), ("q", "к"),
    ("r", "р"), ("s", "с"), ("t", "т"), ("u", "у"), ("v", "в"),
    ("w", "в"), ("x", "кс"), ("z", "з"),
]
_PALI_RU_REGEX = re.compile("|".join(re.escape(k) for k, _ in _PALI_TO_RU_MAP))
_PALI_RU_DICT = dict(_PALI_TO_RU_MAP)
_RE_CONS_YA = re.compile(r'([бвгджзклмнпрстфхцчшщ])й([ауе])')
_RE_YA = re.compile(r'й([ауе])')
_YA_MAP = {"а": "я", "у": "ю", "е": "е"}

# Поиск английских и палийских слов и сокращений с возможной точкой на конце
_ENG_WORD_PATTERN = re.compile(
    rf"\b(?=[0-9a-zA-Z{_PALI_CHARS_STR}]*[a-zA-Z{_PALI_CHARS_STR}])"
    rf"[a-zA-Z0-9{_PALI_CHARS_STR}]+(?:[-'’][a-zA-Z0-9{_PALI_CHARS_STR}]+)*\b\.?"
)

# Паттерн для поиска римских веков, которые НЕЛЬЗЯ трогать англофикатором
_CENTURY_GUARD_PATTERN = re.compile(
    r'\b[IVXLCDM]+(?:-[а-яё]{1,3})?'
    r'(?:\s*(?:[-–—]|и|или)\s*[IVXLCDM]+(?:-[а-яё]{1,3})?)?'
    r'\s+век(?:а|у|ом|е|ов|ам|ами|ах)?\b',
    re.IGNORECASE
)


def _transliterate_pali(word: str) -> str:
    """Преобразует термин пали/санскрита в русскую фонетическую запись."""
    ru = _PALI_RU_REGEX.sub(lambda m: _PALI_RU_DICT[m.group(0)], word.lower())
    ru = ru.replace("ньа", "ня").replace("ньу", "ню")
    ru = _RE_CONS_YA.sub(lambda m: f"{m.group(1)}ь{_YA_MAP[m.group(2)]}", ru)
    ru = _RE_YA.sub(lambda m: _YA_MAP[m.group(1)], ru)
    return ru


class EnglishNormalizer:
    """
    Инкапсулирует логику для преобразования английских слов
    (и терминов пали с диакритикой) в русское фонетическое представление.
    """
    ABBREVIATIONS_NO_DOT = {"mr", "mrs", "ms", "dr", "prof", "st", "jr", "inc"}

    ENGLISH_EXCEPTIONS = {
        # Бренды, компании, авто и сервисы
        "google": "гугл", "apple": "эпл", "microsoft": "майкрософт", "xiaomi": "ся+оми",
        "samsung": "самсунг", "nvidia": "энв+идия", "intel": "+интэл", "amd": "эйэмд+и",
        "ibm": "айб+и эм", "amazon": "амазон", "spacex": "спэйс икс", "nasa": "н+аса",
        "ozon": "озон", "wildberries": "в+айлдбэрриз", "avito": "авито", "sber": "сбер",
        "uber": "+убер", "ikea": "ик+ея", "adidas": "адид+ас", "lego": "л+его",
        "toyota": "тойота", "volkswagen": "фольцваген", "tesla": "тесла", "audi": "+ауди",
        "lexus": "л+ексус", "bmw": "бээмв+э", "coca": "кока", "cola": "кола", "pepsi": "пэпси",

        # Соцсети, медиа, игры и культура
        "whatsapp": "вотсап", "telegram": "телеграм", "youtube": "ютуб", "instagram": "инстаграм",
        "facebook": "фэйсбук", "twitter": "твиттер", "tiktok": "тикт+ок", "spotify": "спотиф+ай",
        "disney": "диснэй", "CINEWS": "си Ньюз", "roblox": "р+облокс", "xbox": "иксб+окс",
        "warhammer": "вархаммер", "cyberpunk": "киберпанк",
        "rammstein": "рамшт+айн", "eminem": "+эминем", "metallica": "мет+аллика",

        # ИИ, голосовые ассистенты и умный дом
        "AI": "эй+ай", "llm": "элэл+эм", "chatgpt": "чат джипит+и", "gpt": "джипит+и",
        "copilot": "коп+айлот", "anthropic": "антр+опик", "deepseek": "дипс+ик",
        "tts": "тити+эс", "silero": "сил+еро", "assistant": "ас+истэнт", "alisa": "алиса",
        "alexa": "ал+екса", "glados": "гл+адос", "wyoming": "ваёминг", "grok": "грок",
        "esphome": "иэсп+и хом", "mqtt": "эмкью тит+и", "zigbee": "зиг би", "omnilink": "омнил+инк",

        # Разработка, DevOps, ОС и софт
        "python": "пайтон", "cpp": "сипип+и", "api": "эйпиай", "IT": "+ай т+и",
        "docker": "д+окер", "portainer": "порт+эйнер", "proxmox": "пр+оксмокс", "github": "гитх+аб",
        "linux": "линукс", "ubuntu": "уб+унту", "android": "андроид",
        "photoshop": "фотош+оп", "excel": "экс+эль", "vpn": "випи+эн",
        "debug": "деб+аг", "runtime": "рант+айм", "legacy": "л+егаси", "data": "д+ата",
        "setup": "сет+ап", "mode": "мод", "enter": "+энта", "error": "+эрор",

        # Железо, гаджеты, сети и форматы
        "iphone": "айф+он", "macbook": "макб+ук", "airpods": "эйрп+одс", "pc": "пис+и",
        "cpu": "сипи+ю", "rtx": "эрте+икс", "arm64": "арм 64", "cuda": "к+уда",
        "usb": "ю эсб+и", "camera": "к+амера", "3d": "трид+э",
        "wi-fi": "вай фай", "http": "аштитипи", "https": "аштитипи+эс", "ru": "ру", "com": "ком",
        "scp": "эссип+и", "RCP": "эрсип+и",
        "pdf": "пэдэ+эф", "wav": "в+эйв", "raw": "р+оу", "dvd": "дивид+и",
        "video": "видео", "media": "медиа", "DGX": "д+иджи икс",

        # Аббревиатуры, общие слова и прочее
        "SOS": "сос", "PR": "пи+ар", "HR": "эйч+ар", "btw": "байзэв+эй", "bdsm": "бэд+ээс+эм",
        "knowledge": "ноуледж", "new": "нью", "just": "джаст", "done": "дон",
        "hot": "хот", "upper": "аппер", "classiﬁed": "классиф+айд", "qualia": "кв+алиа",
        "authentic": "аут+энтик", "aesthetic": "эст+этик", "stunning": "ст+аннинг",
        "nice": "найс", "job": "джоб", "pulsar": "пульсар", "ussr": "юэсэс+ар",
        "piper": "пайпер", "silicon": "с+иликон",

        # Флот, армия и альянсы
        "uss": "юэс+эс", "hms": "эйчэм+эс", "nato": "н+ато",
        "norad": "н+орад", "darpa": "д+арпа", "usaf": "юэсэй+эф",
        "usmc": "юэсэмс+и", "idf": "айди+эф", "SEAL": "с+ил",

        # Спецслужбы
        "fbi": "эфби+ай", "cia": "сиай+эй", "nsa": "энэс+эй",
        "dea": "диэ+эй", "atf": "эйти+эф", "dhs": "диэйч+эс",
        "interpol": "интерп+ол", "europol": "европ+ол",
        "mi6": "эм+ай сикс", "mi5": "эм+ай файв", "mossad": "мосс+ад",

        # Международные организации
        "usaid": "юс+эйд", "unicef": "юнис+эф", "unesco": "юн+эско", "UN": "ю+эн",
        "unhcr": "юэнэйчси+ар", "opec": "оп+ек", "brics": "брикс", "asean": "асе+ан",
        "nafta": "н+афта", "imf": "айэм+эф", "wef": "вэф",

        # Госагентства
        "cern": "церн", "fda": "эфди+эй", "cdc": "сидис+и", "faa": "эфэй+эй",
        "fema": "фема", "noaa": "н+оа", "usps": "юэспи+эс", "SEC": "сээк",

        # Медиа и спорт
        "bbc": "бибис+и", "cnn": "сиэн+эн", "cbs": "сиби+эс",
        "nbc": "энбис+и", "abc": "эйбис+и", "hbo": "эйчби+оу",
        "fifa": "фиф+а", "uefa": "уэф+а", "ufc": "юэфс+и",
        "nba": "энби+эй", "nhl": "энэйч+эл",

        "trex": "трэкс", "dddd": "дидидид+и", "psrt": "пиэсэрт+и", "cmsf": "сиэмэс+эф",
        "grss": "джиарэс+эс", "crew": "крю", "shpl": "эсэйчпи+эль", "cctv": "сиситив+и", 
        "aipac": "айп+ак", "kgbt": "кейджибит+и", "ussa": "юэсэс+эй",  "b2b": "битуб+и",

        # Ё
        "work": "ворк", "world": "ворлд", "bird": "бёрд",
        "girl": "гёрл", "burn": "бёрн", "her": "хёр",
        "early": "ёрли", "service": "сёрвис",

        # Служебные слова
        "a": "э", "the": "зэ", "of": "оф", "and": "энд", "for": "фо",
        "to": "ту", "in": "ин", "on": "он", "is": "из", "or": "ор",

    }

    IPA_TO_RUSSIAN_MAP = {
        "ˈ": "", "ˌ": "", "ː": "", "p": "п", "b": "б", "t": "т", "d": "д",
        "k": "к", "g": "г", "m": "м", "n": "н", "f": "ф", "v": "в", "s": "с",
        "z": "з", "h": "х", "l": "л", "r": "р", "w": "в", "j": "й", "ʃ": "ш",
        "ʒ": "ж", "tʃ": "ч", "ʧ": "ч", "dʒ": "дж", "ʤ": "дж", "ŋ": "нг",
        "θ": "с", "ð": "з", "i": "и", "ɪ": "и", "ɛ": "э", "æ": "э", "ɑ": "а",
        "ɔ": "о", "u": "у", "ʊ": "у", "ʌ": "а", "ə": "э", "ər": "эр", "ɚ": "эр",
        "eɪ": "эй", "aɪ": "ай", "ɔɪ": "ой", "aʊ": "ау", "oʊ": "оу", "ɪə": "иэ",
        "eə": "еэ", "ʊə": "уэ",
    }

    def __init__(self):
        sorted_keys = sorted(self.IPA_TO_RUSSIAN_MAP.keys(), key=len, reverse=True)
        pattern_str = "|".join(re.escape(k) for k in sorted_keys)
        self._ipa_regex = re.compile(f"({pattern_str})")

    def _convert_ipa_to_russian(self, ipa_text: str) -> str:
        """Быстрая замена IPA-символов на русские звуки через скомпилированную регулярку."""
        return self._ipa_regex.sub(lambda m: self.IPA_TO_RUSSIAN_MAP[m.group(1)], ipa_text)

    def _transliterate_word(self, match: Match[str]) -> str:
        raw_match = match.group(0)

        # 1. Отделяем точку, если она есть
        has_dot = raw_match.endswith('.')
        word_original = raw_match[:-1] if has_dot else raw_match

        has_pali = any(ch in _PALI_CHARS for ch in word_original)
        normalized_word = (
            word_original.translate(_PALI_TRANS) if has_pali else word_original
        ).replace("’", "'")
        word_lower = normalized_word.lower()

        # 2. Получаем транслитерацию
        if normalized_word in self.ENGLISH_EXCEPTIONS:
            translated = self.ENGLISH_EXCEPTIONS[normalized_word]
        elif word_lower in self.ENGLISH_EXCEPTIONS:
            translated = self.ENGLISH_EXCEPTIONS[word_lower]
        elif has_pali:
            translated = _transliterate_pali(word_original)
            _LOGGER.debug(f"Pali replacement: '{word_original}' -> '{translated}'")
        else:
            try:
                ipa_transcription = ipa.convert(word_lower)
                ipa_transcription = _RE_SLASHES.sub('', ipa_transcription).strip()
                if '*' in ipa_transcription:
                    raise ValueError("IPA conversion failed.")

                russian_phonetics = self._convert_ipa_to_russian(ipa_transcription)
                russian_phonetics = _RE_DOUBLE_Y.sub('й', russian_phonetics)
                russian_phonetics = _RE_SOFT_SIGN.sub(r'\1', russian_phonetics)
                _LOGGER.debug(f"Replacement: '{word_lower}' -> '{ipa_transcription}' -> '{russian_phonetics}'")
                translated = russian_phonetics
            except Exception:
                _LOGGER.debug(f"Could not get IPA for '{word_lower}'. Falling back to original word for espeak.")
                translated = word_original

        # 3. Возвращаем точку на место, ЕСЛИ это не сокращение
        if has_dot:
            if word_lower in self.ABBREVIATIONS_NO_DOT:
                return translated
            return translated + "."

        return translated

    def normalize(self, text: str) -> str:
        """Находит в тексте английские и палийские слова и заменяет их на русское произношение, игнорируя века."""
        if not text:
            return text

        if not text.isascii():
            text = unicodedata.normalize("NFC", text)

        # Если в тексте есть слово 'век', находим диапазоны, которые нельзя трогать
        century_spans = []
        if 'век' in text.lower():
            century_spans = [m.span() for m in _CENTURY_GUARD_PATTERN.finditer(text)]

        def _replace_guarded(match: Match[str]) -> str:
            m_start, m_end = match.span()
            # Если токен находится внутри фразы с веком (например V или VI в "V—VI веков") — не трогаем
            for c_start, c_end in century_spans:
                if c_start <= m_start < c_end:
                    return match.group(0)
            return self._transliterate_word(match)

        return _ENG_WORD_PATTERN.sub(_replace_guarded, text)