"""
data_parser.py

Parses War Thunder VROMFS game data files:
  - char.vromfs.bin → UnitTags: vehicle classification (fighter, bomber, tank, etc.)
  - lang.vromfs.bin → LangTableReader: vehicle name translation (internal ID → display name)
  - lang.vromfs.bin → WeaponTableReader: weapon/ammo name translation (internal ID → display name)
"""

# Standard Library Imports
import csv
import logging
import re
import unicodedata
from io import StringIO

# Third-Party Library Imports
from WtFileUtils.vromfs.VROMFs import VROMFs

from bot.gamedata import GAMEDATA_DIR

# ---------------------------------------------------------------------------
# Unit tags — lazy-loaded from char.vromfs.bin
# ---------------------------------------------------------------------------

_TAG_TO_TYPE = {
    "type_spaa":             "SPAA",
    "type_light_tank":       "Light Tank",
    "type_heavy_tank":       "Tank",
    "type_medium_tank":      "Tank",
    "type_tank_destroyer":   "Tank",
    "type_missile_tank":     "Tank",
    "type_fighter":          "Fighter",
    "type_strike_aircraft":  "Fighter",
    "type_bomber":           "Bomber",
    "type_helicopter":       "Helicopter",
}

_TAG_TO_ABBREV = {
    "type_spaa":             "AA",
    "type_light_tank":       "L",
    "type_heavy_tank":       "T",
    "type_medium_tank":      "T",
    "type_tank_destroyer":   "T",
    "type_missile_tank":     "T",
    "tank":                  "T",
    "type_fighter":          "F",
    "type_strike_aircraft":  "F",
    "type_bomber":           "B",
    "helicopter":            "H",
    "type_helicopter":       "H",
}


class UnitTags:
    """Lazy-loaded lookup for vehicle classification from char.vromfs.bin."""

    _instance: "UnitTags | None" = None

    def __init__(self):
        self._data: dict | None = None
        self._lowercase_map: dict[str, str] | None = None

    @classmethod
    def get(cls) -> "UnitTags":
        """Return the singleton UnitTags instance, creating it on first call.

        Returns:
            The shared UnitTags instance.
        """
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def _ensure_loaded(self):
        """Parse char.vromfs.bin and populate ``_data`` and ``_lowercase_map`` if not already loaded."""
        if self._data is not None:
            return
        path = GAMEDATA_DIR / "char.vromfs.bin"
        v = VROMFs(str(path)).get_directory()
        data = v["config"]["unittags.blk"].get_data()["root"]  # type: ignore[index,union-attr]
        self._data = data
        self._lowercase_map = {k.lower(): k for k in data}

    def _resolve_key(self, internal_name: str) -> str | None:
        """Return the actual key in the data dict, or None if not found."""
        self._ensure_loaded()
        assert self._data is not None and self._lowercase_map is not None
        if internal_name in self._data:
            return internal_name
        return self._lowercase_map.get(internal_name.lower())

    def _get_tags(self, internal_name: str) -> list[str] | None:
        """Return the tag list for a vehicle, or None if not found."""
        key = self._resolve_key(internal_name)
        if key is None:
            return None
        entry = self._data[key]  # type: ignore[index]
        tags = list(entry["tags"].keys())
        if entry.get("type"):
            tags.append(entry["type"])
        if entry.get("type") == "helicopter" and "type_helicopter" not in tags:
            tags.append("type_helicopter")
        return tags

    @property
    def all_names(self) -> list[str]:
        """All vehicle internal names known to unittags.blk."""
        self._ensure_loaded()
        return list(self._data.keys())  # type: ignore[union-attr]

    @property
    def raw(self) -> dict:
        """Direct access to the parsed unittags dict."""
        self._ensure_loaded()
        return self._data  # type: ignore[return-value]

    @staticmethod
    def _best_match(tags: list[str], mapping: dict[str, str]) -> str | None:
        """Return the most specific matching value from *mapping* for *tags*.

        Specific ``type_*`` tags (e.g. ``type_spaa``, ``type_light_tank``) are
        checked first so they take priority over generic tags like ``tank`` or
        ``helicopter``.
        """
        fallback = None
        for tag in tags:
            if tag not in mapping:
                continue
            if tag.startswith("type_"):
                return mapping[tag]
            if fallback is None:
                fallback = mapping[tag]
        return fallback

    def get_unit_type(self, internal_name: str) -> str | None:
        """Return full vehicle type like 'Tank', 'Fighter', 'SPAA', etc."""
        tags = self._get_tags(internal_name)
        if tags is None:
            print(f"ERROR: Vehicle {internal_name} not found in unit tags")
            return None
        result = self._best_match(tags, _TAG_TO_TYPE)
        if result is None:
            print(f"ERROR DETERMINING VEHICLE TYPE FOR UNIT: {internal_name} WITH TAGS: {tags}")
        return result

    def get_unit_type_abbrev(self, internal_name: str | None) -> str:
        """Return abbreviated vehicle type like 'T', 'F', 'AA', etc."""
        if not internal_name or internal_name == "DISCONNECTED":
            return "?"
        tags = self._get_tags(internal_name)
        if tags is None:
            print(f"ERROR: Vehicle {internal_name} not found in unit tags")
            return "?"
        result = self._best_match(tags, _TAG_TO_ABBREV)
        if result is None:
            print(f"ERROR DETERMINING VEHICLE TYPE FOR UNIT: {internal_name} WITH TAGS: {tags}")
            return "?"
        return result


# Module-level convenience functions (so callers don't need to touch UnitTags directly)

def get_unit_type(internal_name: str) -> str | None:
    """Return full vehicle type (e.g. ``'Tank'``, ``'Fighter'``) for an internal name.

    Args:
        internal_name: War Thunder internal vehicle identifier.

    Returns:
        Human-readable type string, or None if unrecognised.
    """
    return UnitTags.get().get_unit_type(internal_name)

def get_unit_type_abbrev(internal_name: str | None) -> str:
    """Return abbreviated vehicle type (e.g. ``'T'``, ``'F'``, ``'AA'``).

    Args:
        internal_name: War Thunder internal vehicle identifier, or None.

    Returns:
        Single-letter abbreviation, or ``'?'`` if unknown/None.
    """
    return UnitTags.get().get_unit_type_abbrev(internal_name)

def count_unit_types(internal_name_list: list[str]) -> dict[str, int]:
    """Count vehicle types in a list, returning e.g. {'T': 2, 'F': 1}."""
    counts: dict[str, int] = {}
    for name in internal_name_list:
        if name != "MEOW":
            t = get_unit_type_abbrev(name)
            counts[t] = counts.get(t, 0) + 1
    return counts


# ---------------------------------------------------------------------------
# Lang CSV readers — translations from lang.vromfs.bin
# ---------------------------------------------------------------------------

class _LazyTable:
    """Class attribute read from the subclass's CSV on first access."""

    def __set_name__(self, owner, name):
        self.name = name

    def __get__(self, obj, owner):
        return owner._table()[self.name]


class _LangCSVBase:
    """Shared loader for semicolon-delimited lang CSVs inside lang.vromfs.bin.

    Subclasses set ``_csv_path``. The CSV is read on first use, not at import,
    so importing this module does not need the game files.
    """

    _csv_path: str
    header_info = _LazyTable()
    global_data = _LazyTable()
    lowercase_key_map = _LazyTable()

    _lang_dir = None  # lazily shared across subclasses

    @classmethod
    def _table(cls) -> dict:
        """Return the parsed CSV of this subclass, loading it once."""
        table = cls.__dict__.get("_loaded")
        if table is None:
            header, data, lc_map = cls._load_csv(cls._csv_path)
            table = {"header_info": header, "global_data": data, "lowercase_key_map": lc_map}
            cls._loaded = table
        return table

    @classmethod
    def _get_lang_dir(cls):
        """Return the parsed lang.vromfs.bin directory, loading it once on first call."""
        if _LangCSVBase._lang_dir is None:
            p = GAMEDATA_DIR / "lang.vromfs.bin"
            _LangCSVBase._lang_dir = VROMFs(str(p)).get_directory()
        return _LangCSVBase._lang_dir

    @classmethod
    def _load_csv(cls, csv_path: str):
        """Load a CSV from the lang vromfs. Returns (header, data_dict, lowercase_map)."""
        lang_dir = cls._get_lang_dir()
        parts = csv_path.split("/")
        node = lang_dir[parts[0]][parts[1]]  # type: ignore[index]
        reader = csv.reader(StringIO(node.get_data().decode("utf-8")), delimiter=";")
        header = next(reader)[1:]
        data = {}
        lc_map = {}
        for line in reader:
            key = line[0]
            data[key] = line[1:]
            lc_map[key.lower()] = key
        return header, data, lc_map

    def __init__(self, language: str):
        """Initialise the reader with the given language column.

        Args:
            language: Language column name (e.g. ``"English"``).
        """
        self.index = 0
        self.update_language(language)

    def update_language(self, lang: str) -> bool:
        """Switch translation output to *lang*.

        Accepts either the literal column header (e.g. ``"<English>"``)
        or the bare language name (e.g. ``"English"``) — the columns in
        the WT lang CSVs are stored with literal angle brackets, so we
        try both forms before giving up. If neither matches we keep the
        previous index and log a warning so silent fallthrough to column 0
        (the historical bug) doesn't recur.

        Args:
            lang: Language column name with or without angle brackets.

        Returns:
            True if the language was found and set, False otherwise.
        """
        if lang in self.header_info:
            self.index = self.header_info.index(lang)
            return True
        bracketed = f"<{lang}>"
        if bracketed in self.header_info:
            self.index = self.header_info.index(bracketed)
            return True
        logging.warning(
            "%s: unknown language column '%s' (also tried '%s'); "
            "keeping current column index %d (%s). Available columns: %s",
            type(self).__name__, lang, bracketed, self.index,
            self.header_info[self.index] if 0 <= self.index < len(self.header_info) else '?',
            self.header_info,
        )
        return False

    # Keep old misspelled name working
    update_langauge = update_language

    def _lookup(self, key: str) -> str | None:
        """Case-insensitive lookup, returns translated string or None."""
        try:
            if key in self.global_data:
                val = self.global_data[key][self.index]
            elif key.lower() in self.lowercase_key_map:
                actual = self.lowercase_key_map[key.lower()]
                val = self.global_data[actual][self.index]
            else:
                return None
            return val.replace("\\t", "\t")
        except (KeyError, IndexError):
            return None


class LangTableReader(_LangCSVBase):
    """Translate internal vehicle/unit names to human-readable names."""
    _csv_path = "lang/units.csv"

    def get_translate(self, value: str) -> str | None:
        """Translate a vehicle internal name to its display name.

        Args:
            value: Internal vehicle identifier (e.g. ``"ussr_t_34_1941_l_11"``).

        Returns:
            Translated display name, or None if not found.
        """
        return self._lookup(value + "_shop")


class WeaponTableReader(_LangCSVBase):
    """Translate internal weapon/ammo names to human-readable names."""
    _csv_path = "lang/units_weaponry.csv"

    def get_translate(self, value: str) -> str | None:
        """Translate a weapon/ammo internal name to its display name.

        Args:
            value: Internal weapon identifier (e.g. ``"120mm_dm53"``).
                   Also accepts bare names without the ``weapons/`` prefix.

        Returns:
            Translated display name, or None if not found.
        """
        result = self._lookup(value)
        if result is None and not value.startswith("weapons/"):
            result = self._lookup("weapons/" + value)
        return result


# ---------------------------------------------------------------------------
# Name cleanup utilities
# ---------------------------------------------------------------------------

# Ace-pilot prefixes. Every one of these is a real vehicle name in
# lang/units.csv ("Prendergast's Spitfire FR Mk XIVe"), and the pilot name
# makes the string too long for a scoreboard row. The plain apostrophe form is
# listed here; the curly form (U+2019) is generated below.
#
# Do not turn this into a rule such as "strip a leading word that ends in 's".
# These names must survive it: Sho't Kal Alef, Sa'ar, Ra'am Sagol,
# Jeanne d'Arc, L'Intrepide, UAV Raven's Eye.
_ACE_PILOT_PREFIXES = [
    "Bong's",
    "Brown's",
    "Challe's",
    "Dolgushin's",
    "Eremin's",
    "Flegel's",
    "Galer's",
    "Golovachev's",
    "Hagiri's",
    "Iacobi's",
    "Krasnolutsky's",
    "Marcolin's",
    "Pallier's",
    "Plagis'",
    "Pokryshkin's",
    "Prendergast's",
    "Rasmussen's",
    "Tada's",
    "Thach's",
    "Tuck's",
    "Weizman's",
    "Zhukovsky's",
]

# The same 23 ace vehicles in the other 20 languages. Each locale writes the
# pilot name its own way — a suffix ("Spitfire FR Mk.XIVe di Prendergast"), a
# declined surname ("... Прендергаста", "... Prendergasta"), brackets ("...
# [Prendergast]"), or a prefix ("Prendergasts ...", "Prendergast'in ...").
# One literal per form, taken straight from lang/units.csv, so no rule has to
# guess where a name ends. \u200b is the zero-width space Gaijin puts between
# CJK glyphs and \xa0 is a non-breaking space; both are part of the string.
#
# Every literal here was checked against all other vehicle names in all 21
# languages — none of them matches anything but an ace vehicle.
_ACE_PILOT_LOCALIZED = [
    # French
    " de Bong",
    # Italian
    " Cap. L.Marcolin",
    " di Brown",
    " di Dolgushin",
    " di Eremin",
    " di Flegel",
    " di Galer",
    " di Hagiri",
    " di Iacobi",
    " di Krasnolutsky",
    " di Marcolin",
    " di Pallier",
    " di Plagis",
    " di Prendergast",
    " di Rasmussen",
    " di Richard Bong",
    " di Tada",
    " di Thach",
    " di Tuck",
    " di Weizman",
    " di Zhukovsky",
    # German
    "Browns ",
    "Dolgushins ",
    "Flegels ",
    "Galers ",
    "Golovachevs ",
    "Hagiris ",
    "Marcolins ",
    "Plagis ",
    "Pokryshkins ",
    "Rasmussens ",
    "Richard Bongs ",
    "Thachs ",
    "Tucks ",
    "Zhukovskys ",
    # Spanish
    " de Brown",
    " de Challe",
    " de Dolgushin",
    " de Eremin",
    " de Flegel",
    " de Galer",
    " de Golovachev",
    " de Hagiri",
    " de Iacobi",
    " de Krasnolutsky",
    " de Marcolin",
    " de Pallier",
    " de Plagis",
    " de Prendergast",
    " de Rasmussen",
    " de Tada",
    " de Thach",
    " de Tuck",
    " de Weizman",
    " de Zhukovsky",
    "\xa0de Pokryshkin",
    # Russian
    " Бонга",
    " Брауна",
    " Вейцмана",
    " Головачёва",
    " Гэлера",
    " Долгушина",
    " Ерёмина",
    " Жуковского",
    " Краснолуцкого",
    " Марколина",
    " Пальера",
    " Плагиса",
    " Прендергаста",
    " Расмуссена",
    " Тада",
    " Така",
    " Тача",
    " Флегеля",
    " Хагири",
    " Шалля",
    " Якоби",
    "\xa0Покрышкина",
    # Polish
    " Browna",
    " Challsa",
    " Dołguszyna",
    " Eremina",
    " Flegela",
    " Galera",
    " Gołowaczewa",
    " Hagiriego",
    " Iacobiego",
    " Marcolina",
    " Palliera",
    " Plagisa",
    " Pokryszkina",
    " Prendergasta",
    " R. Bonga",
    " Rasmussena",
    " Tady",
    " Thacha",
    " Tucka",
    " Weizmana",
    " Żukowskiego",
    "Krasnolutsky ",
    # Czech
    " [Bong]",
    " [Brown]",
    " [Challe]",
    " [Dolgušin]",
    " [Flegel]",
    " [Galer]",
    " [Golovačev]",
    " [Hagiri]",
    " [Iacobi]",
    " [Jeremin]",
    " [Krasnoluckij]",
    " [Marcolin]",
    " [Pallier]",
    " [Plagis]",
    " [Pokryškin]",
    " [Prendergast]",
    " [Rasmussen]",
    " [Tada]",
    " [Thach]",
    " [Tuck]",
    " [Weizman]",
    " [Žukovskij]",
    # Turkish
    "Dolgushin'in ",
    "Flegel'in ",
    "Golovachev'in ",
    "Marcolin'in ",
    "Pallier'in ",
    "Rasmussen'in ",
    # Chinese
    " (克\u200b拉\u200b斯\u200b诺\u200b伦\u200b斯\u200b基\u200b座\u200b机)",
    " (埃\u200b雷\u200b明\u200b座\u200b机)",
    " (塔\u200b克\u200b座\u200b机)",
    " (多\u200b尔\u200b古\u200b申\u200b座\u200b机)",
    " (布\u200b朗\u200b座\u200b机)",
    " (帕\u200b里\u200b耶\u200b座\u200b机)",
    " (弗\u200b莱\u200b格\u200b尔\u200b座\u200b机)",
    " (戈\u200b洛\u200b瓦\u200b乔\u200b夫\u200b座\u200b机)",
    " (拉\u200b斯\u200b马\u200b森\u200b座\u200b机)",
    " (普\u200b伦\u200b德\u200b加\u200b斯\u200b特\u200b座\u200b机)",
    " (普\u200b拉\u200b吉\u200b斯\u200b座\u200b机)",
    " (沙\u200b勒\u200b座\u200b机)",
    " (波\u200b克\u200b雷\u200b什\u200b金\u200b座\u200b机)",
    " (盖\u200b勒\u200b座\u200b机)",
    " (羽\u200b切\u200b松\u200b雄\u200b座\u200b机)",
    " (茹\u200b科\u200b夫\u200b斯\u200b基\u200b座\u200b机)",
    " (萨\u200b奇\u200b座\u200b机)",
    " (邦\u200b格\u200b座\u200b机)",
    " (雅\u200b各\u200b比\u200b座\u200b机)",
    " (马\u200b考\u200b林\u200b座\u200b机)",
    " (魏\u200b茨\u200b曼\u200b座\u200b机)",
    # Japanese
    "Plagisの\t",
    " (ソ\t連)",
    " エレミン\t搭乗機",
    " プレンダーガスト\t搭乗機",
    " ヴァイツマン\t搭乗機",
    " 多田搭乗機",
    " 羽切搭乗機",
    "クラスノルツキーの",
    "ゲイラーの ",
    "ゴロヴァチェフの",
    "サッチの ",
    "シャールの ",
    "ジュコーフスキーの ",
    "タックの ",
    "ドルグーシンの",
    "パリアの ",
    "フレーゲルの",
    "ブラウンの ",
    "ボングの",
    "マルコリンの ",
    "ラスムッセンの ",
    # Portuguese
    " de Pokryshkin",
    # Ukrainian
    " (Єрьоміна)",
    " (Бонга)",
    " (Вейцмана)",
    " (Гелера)",
    " (Головачова)",
    " (Долгушина)",
    " (Жуковського)",
    " (Краснолуцького)",
    " (Марколіна)",
    " (Пальєра)",
    " (Плагіса)",
    " (Прендергаста)",
    " (Расмуссена)",
    " (Тада)",
    " (Така)",
    " (Тача)",
    " (Флегеля)",
    " (Хагірі)",
    " (Шалля)",
    " (Якобі)",
    "\xa0(Покришкіна)",
    # Serbian
    "Braunov ",
    "Dolgušinov ",
    "Ereminov ",
    "Galerov ",
    "Plegisov ",
    "Vajzmanov ",
    # Hungarian
    " (Bong)",
    " (Brown)",
    " (Challe)",
    " (Dolgusin)",
    " (Flegel)",
    " (Galer)",
    " (Golovacsev)",
    " (Hagiri)",
    " (Iacobi)",
    " (Marcolin)",
    " (Pallier)",
    " (Plagis)",
    " (Pokriskin)",
    " (Rasmussen)",
    " (Thach)",
    " (Tuck)",
    " (Zsukovszkij)",
    # Korean
    " 게일러 탑승기",
    " 골로바체프",
    " 돌구신",
    " 라스무센",
    " 마르콜린",
    " 바이츠만 탑승기",
    " 봉",
    " 브라운",
    " 샬레",
    " 야코비",
    " 에레민 탑승기",
    " 주코프스키",
    " 크라스노루트스키",
    " 타다 탑승기",
    " 태치",
    " 턱",
    " 팔리에",
    " 포크리쉬킨",
    " 프렌더개스트 탑승기",
    " 플레겔 탑승기",
    " 하기리",
    # Belarusian
    " Браўна",
    " Галавачова",
    " Далгушына",
    " Жукоўскага",
    " Марколіна",
    " Плагіса",
    " Расмусэна",
    " Хагіры",
    "\xa0Пакрышкіна",
    # Romanian
    " [Dolgușin]",
    " [Golovachev]",
    " [Pokryshkin]",
    " [Zhukovsky]",
    # TChinese
    " (克\u200b拉\u200b斯\u200b諾\u200b倫\u200b斯\u200b基\u200b座\u200b機)",
    " (埃\u200b雷\u200b明\u200b座\u200b機)",
    " (多\u200b田\u200b座\u200b機)",
    " (普\u200b倫\u200b德\u200b加\u200b斯\u200b特\u200b座\u200b機)",
    " (魏\u200b茨\u200b曼\u200b座\u200b機)",
    " （波\u200b克\u200b雷\u200b什\u200b金\u200b座\u200b機）",
    " （馬\u200b考\u200b林\u200b座\u200b機）",
    "（塔\u200b克\u200b座\u200b機）",
    "（多\u200b爾\u200b古\u200b申\u200b座\u200b機）",
    "（布\u200b朗\u200b座\u200b機）",
    "（帕\u200b里\u200b耶\u200b座\u200b機）",
    "（弗\u200b莱\u200b格\u200b爾\u200b座\u200b機）",
    "（戈\u200b洛\u200b瓦\u200b喬\u200b夫\u200b座\u200b機）",
    "（拉\u200b斯\u200b馬\u200b森\u200b座\u200b機）",
    "（普\u200b拉\u200b吉\u200b斯\u200b座\u200b機）",
    "（沙\u200b勒\u200b座\u200b機）",
    "（羽\u200b切\u200b松\u200b雄\u200b座\u200b機 ）",
    "（茹\u200b科\u200b夫\u200b斯\u200b基\u200b座\u200b機）",
    "（蓋\u200b勒\u200b座\u200b機）",
    "（薩\u200b奇\u200b座\u200b機）",
    "（邦\u200b格\u200b座\u200b機）",
    "（雅\u200b各\u200b比\u200b座\u200b機）",
    # HChinese
    "（塔\u200b克\u200b座\u200b机）",
    "（多\u200b尔\u200b古\u200b申\u200b座\u200b机）",
    "（布\u200b朗\u200b座\u200b机）",
    "（帕\u200b里\u200b耶\u200b座\u200b机）",
    "（弗\u200b莱\u200b格\u200b尔\u200b座\u200b机）",
    "（戈\u200b洛\u200b瓦\u200b乔\u200b夫\u200b座\u200b机）",
    "（拉\u200b斯\u200b马\u200b森\u200b座\u200b机）",
    "（普\u200b拉\u200b吉\u200b斯\u200b座\u200b机）",
    "（波\u200b克\u200b雷\u200b什\u200b金\u200b座\u200b机）",
    "（盖\u200b勒\u200b座\u200b机）",
    "（茹\u200b科\u200b夫\u200b斯\u200b基\u200b座\u200b机）",
    "（萨\u200b奇\u200b座\u200b机）",
    "（邦\u200b格\u200b座\u200b机）",
    "（雅\u200b各\u200b比\u200b座\u200b机）",
    "（马\u200b考\u200b林\u200b座\u200b机）",
    # Vietnamese
    " của Eremin",
    " của Tada",
    " của Weizman",
]

VEHICLE_NAME_FILTERS = [
    (" (TEL)", ""),
    (" (TADS)", ""),
    (" (Mamba)", ""),
] + [
    (prefix + " ", "") for prefix in _ACE_PILOT_PREFIXES
] + [
    (prefix.replace("'", "\u2019") + " ", "") for prefix in _ACE_PILOT_PREFIXES
] + [
    (fragment, "") for fragment in _ACE_PILOT_LOCALIZED
]

# Decoration glyphs (country tree-leak ▄ ▀, event/premium markers
# ◊ ◌ ◔, block elements ▂▃▅▆▇█,
# control pictures ␗ etc.) used to live in this list and were stripped
# *unconditionally* by the loop in apply_vehicle_name_filters() —
# running before the strip_decorations flag was checked, making
# strip_decorations=False silently a no-op. That's why
# vehicle_translations.json had glyphs stripped despite
# init_vehicle_translation_cache() passing False. _DECORATION_RE already
# covers the same set, so the strip_decorations branch now handles them
# correctly: kept when False (web i18n), stripped when True (Discord PNG).

# Strip every WT decoration glyph in one sweep instead of chasing individual
# codepoints as Gaijin adds new tree-leak indicators.
#
# Covered ranges:
#   U+2400-U+27FF — Control Pictures, Box Drawing, Block Elements (▀ ▄ etc.),
#                   Geometric Shapes (◊ ◌ ◢ ◣ ◤ ◥), Dingbats, Misc Symbols.
#   U+E000-U+F8FF — Private Use Area, where older WT variants stored sprite
#                   refs that survived a few client patches.
#
# Mirrors normalizeVehicleName() in server.js — keep both sides in sync.
_DECORATION_RE = re.compile(r"[␀-⟿-]")
_PRIVATE_USE_RE = _DECORATION_RE  # backward-compat alias for any external imports


def apply_vehicle_name_filters(name: str, strip_decorations: bool = True) -> str:
    """Apply standard vehicle-name cleanup.

    Args:
        name: Raw vehicle display string from lang/units.csv.
        strip_decorations: When True (the historical default), drop every
            glyph in ``_DECORATION_RE`` — country tree-leak indicators (▄ ▀),
            event/premium markers (◊), tree shape markers (◢ ◣ ◤ ◥), control
            pictures, and the Private Use Area. The Discord scoreboard PNG
            renderer uses this because its font can't draw those reliably.
            When False, keep every visible glyph and only strip the Private
            Use Area (true tofu cruft that no font renders). Used by the
            website i18n cache so country indicators survive to the UI.
    """
    if not name:
        return name
    for target, repl in VEHICLE_NAME_FILTERS:
        name = name.replace(target, repl)
    if strip_decorations:
        name = _DECORATION_RE.sub("", name)
    else:
        # Just the PUA — keep all visible decorations.
        name = re.sub(r"[-]", "", name)
    return name.strip()


def normalize_name(name: str):
    """Normalize a vehicle display name to ASCII-safe form.

    Replaces Cyrillic ``T`` with Latin ``T``, converts ``No.`` symbols,
    folds Unicode spaces and accents to ASCII, strips the remaining
    non-ASCII characters, and collapses whitespace.

    Args:
        name: Raw display name string.

    Returns:
        Cleaned ASCII string, or None if *name* is falsy.
    """
    if not name:
        return None
    name = name.replace("Т", "T")       # Cyrillic Т → Latin T
    name = name.replace("№", "No.")     # Number Symbol to No.
    # The game uses NBSP between name parts ("Spitfire\xa0Mk\xa0Vc") and
    # accented letters ("Zerstörer"). The ASCII pass below deletes both, which
    # gave "SpitfireMkVc" and "Zerstrer". NFKD turns NBSP into a plain space
    # and splits an accent into base letter + combining mark, so the base
    # letter survives.
    name = unicodedata.normalize("NFKD", name)
    name = name.encode("ascii", "ignore").decode("ascii")
    # Keep / ' " , + : 137 vehicle names carry a slash ("M4/T26"), 36 an
    # apostrophe ("T-34-85 ('45)"), 28 quotes ("M18 \"Black Cat\"").
    name = re.sub(r"""[^A-Za-z0-9 .\-\(\)/',+"]""", "", name)
    return re.sub(r"\s+", " ", name).strip()


# ---------------------------------------------------------------------------
# Self-test
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    translate = LangTableReader("English")

    vehicles_list = [
        "ussr_t_34_1941_l_11",
        "spitfire_lf_mk9e_weisman",
        "spitfire_ix_usa",
        "germ_pzkpfw_V_ausf_d_panther",
        "tankModels/germ_pzkpfw_V_ausf_d_panther",
        "DISCONNECTED",
    ]
    print("Vehicles:", vehicles_list)
    print("Abbreviated types:", count_unit_types(vehicles_list))
    print("\nHuman-readable vehicle translations:")
    for vehicle in vehicles_list:
        if vehicle and vehicle != "DISCONNECTED":
            readable = translate.get_translate(vehicle)
            print(f"  {vehicle} -> {readable}")
        else:
            print(f"  {vehicle} -> (skipped)")

    print("\n--- Weapon translations ---")
    weapons = WeaponTableReader("English")
    weapon_list = ["120mm_dm13", "120mm_dm33", "120mm_dm53", "105mm_dm33", "weapons/cannonMGC30L"]
    for w in weapon_list:
        print(f"  {w} -> {weapons.get_translate(w)}")
