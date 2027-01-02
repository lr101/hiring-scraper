from __future__ import annotations

import csv
import re
import unicodedata
from functools import lru_cache
from importlib.resources import files

from .election_data import (
    _ENGLISH_CITY_ALIASES,
    _FOREIGN_COUNTRY_CODES,
    _FOREIGN_COUNTRY_NAMES,
    _GERMANY_LABELS,
    _STATE_ALIASES,
)

_COMMON_WORDS = frozenset({
    "au", "bad", "berg", "buch", "burg", "elbe", "hof", "insel", "lage", "lehre", "list", "mark",
    "post", "rain", "senden", "singen", "stelle", "wald", "wiesen", "wissen", "werben", "weil", "lauf",
})
_BASE_NAME = re.compile(
    r"^(.+?)\s+(?:am|im|an der|an den|a\.\s?d\.|a\.d\.|a\.|ob der|in der|in|bei|vor der|v\.\s?d\.\s?h\.)\s+.+$", re.I)
_POSTAL_CODE = re.compile(r"\b\d{5}\b")
_STREET = re.compile(r"(?:straße|strasse|str\.|weg|allee|platz|ring|gasse|damm|ufer|chaussee|avenue|street)\s*\d|"
                     r"^\s*[a-zäöüß.-]+\s+\d{1,4}\s*[a-z]?\s*$", re.I)
_WORK_STYLE = re.compile(r"\b(?:hybrid|remote|homeoffice|home[- ]office|mobiles arbeiten|vor[- ]ort|on[- ]?site|"
                         r"und|oder|bzw\.?|or|and|deutschlandweit|bundesweit|germany[- ]wide)\b", re.I)
_DECORATION = re.compile(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200d]|<<|>>|\*{2,}")
_SEPARATORS = re.compile(r"\s*(?:[|•·;/]|\s[-–—]\s)\s*")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_EINSCHL_PARENS = re.compile(r"\s*\(einschl\.[^)]*\)")
_ANY_PARENS = re.compile(r"\s*\([^)]*\)")
_TRAILING_PARENS = re.compile(r"\s*\([^)]*\)\s*$")
_GERMANY_PARENS = re.compile(r"\((?:deutschland|germany|de)\)", re.I)
_DIGIT = re.compile(r"\d")
_HYPHEN_SUFFIX = re.compile(r"[A-ZÄÖÜ][\w]+(?:\s[A-ZÄÖÜ][\w]+)?")
_GROUP_SPLIT = re.compile(r"\s*[;|•·]\s*|\s+/\s+")
_COMMA_SPLIT = re.compile(r"\s*,\s*")
_POSTAL_ONLY = re.compile(r"\d{4,6}")
_NON_PLACE_CHARS = re.compile(r"\d|[@:/]")


def normalize(value: str) -> str:
    if value.isascii():
        return " ".join(_NON_ALNUM.sub(" ", value.lower()).split())
    value = unicodedata.normalize("NFKD", value).replace("ß", "ss")
    value = "".join(char for char in value if not unicodedata.combining(char)).casefold()
    return " ".join(_NON_ALNUM.sub(" ", value).split())


@lru_cache(maxsize=1)
def _municipalities() -> frozenset[str]:
    keys: set[str] = set()
    resource = files("hiring_scraper").joinpath("elections", "btw25_municipalities.csv")
    with resource.open("r", encoding="utf-8", newline="") as source:
        for row in csv.DictReader(source):
            name = row["name"].split(",", 1)[0].strip()
            name = _EINSCHL_PARENS.sub("", name)
            variants = {name, _ANY_PARENS.sub("", name)}
            base = _BASE_NAME.match(name)
            if base:
                variants.add(base.group(1))
            keys.update(normalize(variant) for variant in variants if variant)
    keys.update(_ENGLISH_CITY_ALIASES)
    keys.update({"frankfurt", "freiburg", "halle", "offenbach", "mulheim", "neustadt"})
    keys.discard("")
    return frozenset(keys)


def is_municipality(value: str) -> bool:
    key = normalize(value)
    return bool(key) and key in _municipalities()


_WORKPLACE_NOISE_RE = re.compile(
    r'\([^)]*\)|\b\d{4,5}\b|\ba\.\s?M\.|\bi\.\s?Br\.|\b(?:office|büro|hq|headquarters|hybrid|remote|onsite)\b', re.I)
_WORKPLACE_PART_RE = re.compile(r'[,;/|]|\b(?:bei|oder)\b')
_CITY_REGION_RE = re.compile(r'\s+(?:am|an|im|in|ob)\s.*')
_REGION_CODE_RE = re.compile(r',\s*(?!DE\b)[A-Z]{2}$')
_GERMAN_STATE_CODE_RE = re.compile(r'([^,]+),\s*(?:BB|BE|BW|BY|HB|HE|HH|MV|NI|NW|RP|SH|SL|SN|ST|TH)')
_FOREIGN_CITIES = {
    **dict.fromkeys(('bregenz', 'graz', 'innsbruck', 'klagenfurt', 'kufstein', 'linz', 'salzburg', 'vienna', 'villach',
                     'wels', 'wien'), 'AT'),
    **dict.fromkeys(('basel', 'bern', 'geneva', 'genf', 'lausanne', 'luzern', 'st. gallen', 'winterthur', 'zug',
                     'zurich', 'zürich'), 'CH'),
    **dict.fromkeys(('amsterdam', 'eindhoven', 'groningen', 'rotterdam'), 'NL'),
    **dict.fromkeys(('krakow', 'warsaw', 'warschau'), 'PL'),
    'barcelona': 'ES', 'brussels': 'BE', 'brüssel': 'BE', 'copenhagen': 'DK', 'dublin': 'IE',
    'london': 'GB', 'luxembourg': 'LU', 'luxemburg': 'LU', 'madrid': 'ES', 'milan': 'IT', 'paris': 'FR',
    'prag': 'CZ', 'prague': 'CZ', 'stockholm': 'SE',
}
_GERMAN_AREAS = frozenset({'bavaria', 'bundesweit', 'deutschlandweit', 'nrw'})


def is_german_city(name: str) -> bool:
    """Whether this is a German municipality, also when the label adds its region, as in "Lindenberg im Allgäu"."""
    from hiring_scraper.app.board_scope import resolve_german_city_centroid

    return any(bool(city) and (is_municipality(city) or resolve_german_city_centroid(city) is not None)
               for city in (name, _CITY_REGION_RE.sub('', name)))


def workplace_country(label: str) -> str | None:
    """The country a workplace label states or its first place is known to be in, or None when neither is clear."""
    from hiring_scraper.app.board_scope import location_text_countries
    from hiring_scraper.geography import GERMAN_STATES

    with_state = _GERMAN_STATE_CODE_RE.fullmatch(label.strip())
    if with_state and is_german_city(with_state[1]):
        return 'DE'
    countries = location_text_countries(label)
    if countries:
        return 'DE' if 'DE' in countries else sorted(countries)[0]
    if _REGION_CODE_RE.search(label.strip()):
        return None
    parts = (' '.join(part.split()).strip(' -–') for part in
             _WORKPLACE_PART_RE.split(_WORKPLACE_NOISE_RE.sub(' ', label)))
    place, *others = [part for part in parts if part] or ['']
    key = place.casefold()
    if key in _FOREIGN_CITIES:
        return None if others else _FOREIGN_CITIES[key]
    german_area = key in _GERMAN_AREAS or key in {state.casefold() for state in GERMAN_STATES}
    return 'DE' if german_area or is_german_city(place) else None


def _country(value: str, *, codes: bool) -> str | None:
    key = normalize(value)
    if key in _GERMANY_LABELS and (codes or len(key) > 3):
        return "de"
    if key in _FOREIGN_COUNTRY_NAMES or (codes and len(key) == 2 and key in _FOREIGN_COUNTRY_CODES and value.strip().isupper()):
        return "foreign"
    return None


def _city(part: str) -> str | None:
    text = _POSTAL_CODE.sub(" ", part)
    text = _GERMANY_PARENS.sub(" ", text)
    text = " ".join(text.split()).strip(" ,.:-–")
    if not text or len(text) > 60 or _DIGIT.search(text):
        return None
    if is_municipality(text):
        return text
    head, _, rest = text.partition("-")
    if (rest and len(head) > 3 and _HYPHEN_SUFFIX.fullmatch(rest) and
            is_municipality(head) and not is_municipality(rest) and normalize(head) not in _COMMON_WORDS):
        return text
    bare = _TRAILING_PARENS.sub("", text)
    if bare != text and is_municipality(bare):
        return text
    return None


@lru_cache(maxsize=4096)
def _parse_places_cached(line: str, labeled: bool) -> tuple[str, ...]:
    line = " ".join(_DECORATION.sub(" ", line.replace("\u00a0", " ")).split()).strip(" ,.;:|·•-–—")
    if not line or len(line) > 160:
        return ()
    groups = [group for group in _GROUP_SPLIT.split(line) if group.strip(" ,.-–")]
    if len(groups) > 1:
        found: list[str] = []
        for group in groups:
            places = _parse_group(group, labeled=labeled)
            if not places:
                return ()
            found.extend(place for place in places if place not in found)
        return tuple(found)
    whole = _parse_group(line, labeled=labeled)
    if not whole and "/" in line:
        parts = [_parse_group(group, labeled=False) for group in line.split("/")]
        if len(parts) > 1 and all(parts):
            return tuple(place for found in parts for place in found)
    return tuple(whole)


def parse_places(line: str, *, labeled: bool = False) -> list[str]:
    return list(_parse_places_cached(line, bool(labeled)))


def _parse_group(line: str, *, labeled: bool) -> list[str]:
    line = line.strip(" ,.;:|·•-–—")
    original = line
    line = _WORK_STYLE.sub(",", line)
    parts = [part.strip() for part in _COMMA_SPLIT.split(line) if part.strip(" ()-–")]
    parts = [part[:-1] if part.endswith(")") and "(" not in part else part for part in parts]
    cities: list[str] = []
    foreign = german = False
    unknown: list[str] = []
    for index, part in enumerate(parts):
        city = _city(part)
        kind = _country(part, codes=index > 0)
        if city and not (len(parts) == 1 and normalize(city) in _COMMON_WORDS and not labeled):
            cities.append(city)
        elif kind == "foreign":
            foreign = True
        elif kind == "de" or normalize(part) in _STATE_ALIASES or normalize(part) in {"nrw", "bw"}:
            german = True
        elif _STREET.search(part) and index < len(parts) - 1:
            continue
        elif _POSTAL_ONLY.fullmatch(part.strip()):
            continue
        else:
            unknown.append(part)
    if foreign and not cities:
        if (not unknown or labeled and all(_looks_like_place(item) for item in unknown) or
                len(unknown) == 1 and parts[0] == unknown[0] and _looks_like_place(unknown[0]) and len(parts) > 1):
            return [original]
        return []
    if unknown:
        if labeled and not cities and len(unknown) == 1 and _looks_like_place(unknown[0]):
            return [original if len(parts) == 1 else unknown[0]]
        if labeled and cities and len(unknown) <= 2 and all(_looks_like_place(item) for item in unknown):
            return [part for part in parts if _city(part) or part in unknown]
        return []
    if foreign and cities and len(cities) == 1:
        return [original]
    if len(cities) > 1 and len(parts) == 2 and normalize(parts[1]) in {"germany", "deutschland"}:
        return [cities[0]]
    return cities if cities or german else []


def _looks_like_place(value: str) -> bool:
    words = value.split()
    return (0 < len(words) <= 4 and value[:1].isupper() and not _NON_PLACE_CHARS.search(value)
            and normalize(value) not in {"plz", "ort", "standort", "location", "stadt", "region"}
            and all(word[:1].isupper() or word.casefold() in {"am", "im", "an", "der", "a.", "d.", "ob", "bei", "-"}
                    for word in words))


def places_in_segments(line: str) -> list[str]:
    whole = parse_places(line)
    if whole:
        return whole
    found: list[str] = []
    for segment in _SEPARATORS.split(line):
        for place in parse_places(segment):
            if place not in found:
                found.append(place)
    return found


def trailing_place(value: str) -> str | None:
    words = re.sub(r"[,;|·•]", " ", value).split()
    for size in (3, 2, 1):
        if len(words) > size:
            candidate = " ".join(words[-size:])
            if _city(candidate) and normalize(candidate) not in _COMMON_WORDS:
                return candidate
    return None


def title_place(title: str) -> str | None:
    clean = " ".join(_DECORATION.sub(" ", title).split())
    clean = re.sub(r"\s*\((?:[mwdfxi*]\s*[/|,]\s*){1,3}[mwdfxi*]\)\s*$|\s*\((?:all genders|alle geschlechter)\)\s*$", "", clean, flags=re.I)
    lead = re.match(r"^([A-ZÄÖÜ][\w.()' -]{1,40}?)\s+[–—|]\s+\S", clean)
    if lead:
        places = parse_places(lead.group(1))
        if len(places) == 1:
            return places[0]
    clean = re.sub(r"\s+(?:gesucht|ab sofort|befristet|unbefristet)$", "", clean, flags=re.I)
    for match in reversed(list(re.finditer(r"\b(?i:in|am standort|standort)\s+(?=[A-ZÄÖÜ])", clean))):
        tail = clean[match.end():]
        for candidate in (tail, re.split(r"\s*(?:[,|;(]|\s[–—-]\s)", tail, maxsplit=1)[0]):
            if len(candidate) <= 40:
                places = parse_places(candidate)
                if len(places) == 1:
                    return places[0]
        break
    match = re.search(r"\((?:[mwdfx*]\s*/\s*){1,3}[mwdfx*]\)\s*[-–|,]?\s*([A-ZÄÖÜ][\w.()' -]{1,40})$", clean, re.I)
    if match:
        places = parse_places(match.group(1))
        if len(places) == 1:
            return places[0]
    return None
