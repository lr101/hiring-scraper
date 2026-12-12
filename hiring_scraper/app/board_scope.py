"""Evidence-based area eligibility and verified vacancy identity for the board."""
from datetime import date, datetime, time, timezone
from functools import lru_cache
import json
import re
import unicodedata
from importlib.resources import files
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from hiring_scraper.geography import GERMAN_STATES, haversine_m, state_for_point

_COUNTRIES = {
    'germany': 'DE', 'deutschland': 'DE', 'united states': 'US', 'united states of america': 'US',
    'usa': 'US', 'vereinigte staaten': 'US', 'united kingdom': 'GB', 'uk': 'GB',
    'england': 'GB', 'scotland': 'GB', 'großbritannien': 'GB', 'vereinigtes königreich': 'GB',
    'france': 'FR', 'frankreich': 'FR', 'switzerland': 'CH', 'schweiz': 'CH',
    'austria': 'AT', 'österreich': 'AT', 'spain': 'ES', 'españa': 'ES', 'spanien': 'ES',
    'canada': 'CA', 'kanada': 'CA', 'australia': 'AU', 'australien': 'AU',
    'netherlands': 'NL', 'niederlande': 'NL', 'italy': 'IT', 'italien': 'IT',
    'belgium': 'BE', 'belgien': 'BE', 'poland': 'PL', 'polen': 'PL',
    'ireland': 'IE', 'irland': 'IE', 'india': 'IN', 'indien': 'IN',
    'china': 'CN', 'japan': 'JP', 'brazil': 'BR', 'brasilien': 'BR', 'portugal': 'PT',
    'sweden': 'SE', 'schweden': 'SE', 'denmark': 'DK', 'dänemark': 'DK',
    'norway': 'NO', 'norwegen': 'NO', 'finland': 'FI', 'finnland': 'FI',
    'mexico': 'MX', 'mexiko': 'MX', 'new zealand': 'NZ', 'neuseeland': 'NZ',
    'romania': 'RO', 'rumänien': 'RO', 'czechia': 'CZ', 'czech republic': 'CZ', 'tschechien': 'CZ',
    'hungary': 'HU', 'ungarn': 'HU', 'bulgaria': 'BG', 'bulgarien': 'BG',
    'croatia': 'HR', 'kroatien': 'HR', 'greece': 'GR', 'griechenland': 'GR',
    'slovakia': 'SK', 'slowakei': 'SK', 'slovenia': 'SI', 'slowenien': 'SI',
    'singapore': 'SG', 'singapur': 'SG', 'luxembourg': 'LU', 'luxemburg': 'LU',
    'turkey': 'TR', 'türkei': 'TR', 'israel': 'IL', 'taiwan': 'TW',
    'philippines': 'PH', 'philippinen': 'PH', 'costa rica': 'CR', 'uae': 'AE',
    'south korea': 'KR', 'südkorea': 'KR', 'south africa': 'ZA', 'südafrika': 'ZA',
    'argentina': 'AR', 'argentinien': 'AR', 'colombia': 'CO', 'kolumbien': 'CO', 'chile': 'CL',
    'estonia': 'EE', 'estland': 'EE', 'latvia': 'LV', 'lettland': 'LV',
    'lithuania': 'LT', 'litauen': 'LT',
}
_TEXT_COUNTRY_CODES = {'DE', 'US', 'UK', 'GB', 'FR', 'CH', 'AT', 'ES', 'CA', 'AU', 'NL', 'IT',
                       'BE', 'PL', 'IE', 'IN', 'CN', 'JP', 'BR', 'PT', 'SE', 'DK', 'NO', 'FI',
                       'MX', 'NZ'}
# Two-letter country codes that also occur as common words or job terms ("IT Manager",
# "Work IN Berlin", "AT headquarters", "NO remote") require an explicit delimiter slot.
_AMBIGUOUS_WORD_COUNTRY_CODES = {'IT', 'IN', 'AT', 'NO'}
# Well-known US cities paired with state abbreviations that collide with ISO country codes.
_US_STATE_CITY_PREFIXES = {
    'CA': frozenset({
        'alameda', 'anaheim', 'berkeley', 'burbank', 'campbell', 'carlsbad', 'costa mesa',
        'culver city', 'cupertino', 'el segundo', 'emeryville', 'foster city', 'fremont',
        'fresno', 'glendale', 'irvine', 'long beach', 'los angeles', 'los gatos', 'menlo park',
        'milpitas', 'mountain view', 'oakland', 'palo alto', 'pasadena', 'pleasanton',
        'redwood city', 'sacramento', 'san bruno', 'san carlos', 'san diego', 'san francisco',
        'san jose', 'san mateo', 'san rafael', 'santa barbara', 'santa clara', 'santa cruz',
        'santa monica', 'santa rosa', 'south san francisco', 'stanford', 'sunnyvale',
        'thousand oaks', 'torrance', 'walnut creek', 'woodland hills',
    }),
    'IN': frozenset({
        'bloomington', 'carmel', 'evansville', 'fishers', 'fort wayne', 'gary', 'hammond',
        'indianapolis', 'lafayette', 'muncie', 'noblesville', 'south bend', 'terre haute',
        'west lafayette',
    }),
    'DE': frozenset({'dover', 'newark', 'wilmington'}),
}
_US_STATE_EXPLICIT_RE = re.compile(
    r'(?:,\s*|\s+)([A-Z]{2})(?=\s*(?:,\s*(?:US|USA|United States)\b|\s+\d{5}(?:-\d{4})?\b))'
)
_US_STATE_CODES_COLLIDING = frozenset({'CA', 'IN', 'DE'})
_STATE_TEXT_ALIASES = {
    'baden wurttemberg': 'Baden-Württemberg', 'baden wuerttemberg': 'Baden-Württemberg',
    'bavaria': 'Bayern', 'north rhine westphalia': 'Nordrhein-Westfalen',
    'north rhine-westphalia': 'Nordrhein-Westfalen', 'lower saxony': 'Niedersachsen',
    'hesse': 'Hessen', 'saxony': 'Sachsen', 'saxony anhalt': 'Sachsen-Anhalt',
    'thuringia': 'Thüringen', 'rhineland palatinate': 'Rheinland-Pfalz',
    'mecklenburg western pomerania': 'Mecklenburg-Vorpommern',
    'schleswig holstein': 'Schleswig-Holstein',
}
_GERMAN_CITIES_BY_STATE = {
    'Baden-Württemberg': (
        'Karlsruhe', 'Stuttgart', 'Mannheim', 'Freiburg', 'Heidelberg', 'Ulm',
        'Heilbronn', 'Pforzheim', 'Reutlingen', 'Tübingen', 'Baden-Baden',
        'Konstanz', 'Esslingen', 'Ludwigsburg', 'Offenburg',
    ),
    'Bayern': (
        'München', 'Munich', 'Nürnberg', 'Nuremberg', 'Augsburg', 'Regensburg',
        'Ingolstadt', 'Würzburg', 'Fürth', 'Erlangen', 'Bamberg', 'Bayreuth',
        'Landshut', 'Passau', 'Rosenheim', 'Kempten',
    ),
    'Berlin': ('Berlin',),
    'Brandenburg': ('Potsdam', 'Cottbus', 'Brandenburg an der Havel',
                    'Frankfurt Oder', 'Frankfurt an der Oder'),
    'Bremen': ('Bremen', 'Bremerhaven'),
    'Hamburg': ('Hamburg',),
    'Hessen': (
        'Frankfurt', 'Frankfurt am Main', 'Wiesbaden', 'Kassel', 'Darmstadt',
        'Offenbach', 'Hanau', 'Marburg', 'Gießen', 'Giessen',
    ),
    'Mecklenburg-Vorpommern': ('Rostock', 'Schwerin', 'Greifswald', 'Stralsund'),
    'Niedersachsen': (
        'Hannover', 'Braunschweig', 'Osnabrück', 'Osnabrueck', 'Oldenburg',
        'Wolfsburg', 'Göttingen', 'Goettingen', 'Hildesheim', 'Salzgitter',
    ),
    'Nordrhein-Westfalen': (
        'Köln', 'Cologne', 'Düsseldorf', 'Duesseldorf', 'Dortmund', 'Essen',
        'Duisburg', 'Bochum', 'Wuppertal', 'Bonn', 'Münster', 'Muenster',
        'Bielefeld', 'Aachen', 'Gelsenkirchen', 'Krefeld', 'Halle Westf', 'Halle Westfalen',
    ),
    'Rheinland-Pfalz': ('Mainz', 'Ludwigshafen', 'Koblenz', 'Trier', 'Kaiserslautern'),
    'Saarland': ('Saarbrücken', 'Saarbruecken'),
    'Sachsen': ('Dresden', 'Leipzig', 'Chemnitz', 'Zwickau', 'Görlitz', 'Goerlitz'),
    'Sachsen-Anhalt': ('Magdeburg', 'Halle', 'Dessau-Roßlau', 'Dessau-Rosslau'),
    'Schleswig-Holstein': (
        'Kiel', 'Lübeck', 'Luebeck', 'Flensburg', 'Neumünster', 'Neumuenster',
        'Oldenburg in Holstein', 'Oldenburg Holstein',
    ),
    'Thüringen': ('Erfurt', 'Jena', 'Gera', 'Weimar', 'Gotha'),
}
_CITY_NAME_GROUPS = (
    ('München', 'Munich'), ('Nürnberg', 'Nuremberg'), ('Köln', 'Cologne'),
    ('Düsseldorf', 'Duesseldorf'), ('Münster', 'Muenster'),
    ('Saarbrücken', 'Saarbruecken'), ('Frankfurt am Main', 'Frankfurt'),
)


def german_location_text_names(state=None):
    """Return German state and common city names used for bounded SQL candidates."""
    if state:
        return tuple(dict.fromkeys((state, *(
            alias for alias, canonical in _STATE_TEXT_ALIASES.items() if canonical == state
        ), *_GERMAN_CITIES_BY_STATE.get(state, ()))))
    return tuple(dict.fromkeys((
        *GERMAN_STATES, *_STATE_TEXT_ALIASES.keys(),
        *(city for cities in _GERMAN_CITIES_BY_STATE.values() for city in cities),
    )))


def _location_words(value):
    if not isinstance(value, str):
        return ''
    normalized = unicodedata.normalize('NFKD', value.casefold().replace('ß', 'ss'))
    normalized = ''.join(char for char in normalized if not unicodedata.combining(char))
    return ' '.join(re.findall(r'[a-z0-9]+', normalized))


def _location_word_variants(value):
    if not isinstance(value, str):
        return frozenset()
    return _cached_location_word_variants(value)


@lru_cache(maxsize=4096)
def _cached_location_word_variants(value):
    # The same workplace labels and static aliases occur across many jobs.
    # Immutable results keep the bounded process-local cache safe to share.
    source = value.casefold().replace('ß', 'ss')
    transliterated = source.translate(str.maketrans({'ä': 'ae', 'ö': 'oe', 'ü': 'ue'}))
    return frozenset((_location_words(source), _location_words(transliterated)))


@lru_cache(maxsize=1)
def _german_state_features():
    """Load the bundled BKG state boundaries used to classify workplace points."""
    try:
        source = files(__package__).joinpath('german_states.json').read_text(encoding='utf-8')
        return tuple(json.loads(source).get('features', ()))
    except (OSError, json.JSONDecodeError):
        return ()


@lru_cache(maxsize=1)
def german_state_bounds():
    """Return WGS84 bounding boxes keyed by canonical German state name."""
    bounds = {}
    for feature in _german_state_features():
        properties = feature.get('properties', {})
        try:
            state = next(name for name in GERMAN_STATES if name == properties.get('gen'))
            west, south, east, north = feature['bbox']
        except (AttributeError, KeyError, TypeError, ValueError, StopIteration):
            continue
        if state in bounds:
            old_west, old_south, old_east, old_north = bounds[state]
            bounds[state] = (min(old_west, west), min(old_south, south),
                             max(old_east, east), max(old_north, north))
        else:
            bounds[state] = (west, south, east, north)
    return bounds


def _location_state(location_country, latitude, longitude):
    if location_country not in {None, 'DE'} or latitude is None or longitude is None:
        return None
    try:
        longitude, latitude = float(longitude), float(latitude)
        features = [feature for feature in _german_state_features()
                    if len(feature.get('bbox', ())) == 4
                    and feature['bbox'][0] <= longitude <= feature['bbox'][2]
                    and feature['bbox'][1] <= latitude <= feature['bbox'][3]]
        return state_for_point(latitude, longitude, features)
    except (TypeError, ValueError):
        return None


@lru_cache(maxsize=4096)
def location_text_names(target):
    """Return configured city names and their common feed spelling aliases."""
    target_variants = _location_word_variants(target)
    names = {target}
    for group in _CITY_NAME_GROUPS:
        group_variants = {variant for name in group for variant in _location_word_variants(name)}
        if target_variants & group_variants:
            names.update(group)
    return tuple(names)


def location_text_matches(value, target):
    """Match a whole city or region name in a feed's free-text work location."""
    value_variants = _location_word_variants(value)
    target_variants = {variant for name in location_text_names(target)
                       for variant in _location_word_variants(name)}
    frankfurt_oder = any(
        phrase in f' {words} '
        for words in value_variants
        for phrase in (' frankfurt oder ', ' frankfurt an der oder ')
    )
    halle_westfalen = any(' halle westf ' in f' {words} ' for words in value_variants)
    halle_westfalen = halle_westfalen or any(' halle westfalen ' in f' {words} ' for words in value_variants)
    oldenburg_holstein = any(
        phrase in f' {words} '
        for words in value_variants
        for phrase in (' oldenburg in holstein ', ' oldenburg holstein ')
    )
    return any(target_words and f' {target_words} ' in f' {words} '
               and not (frankfurt_oder and target_words == 'frankfurt')
               and not (halle_westfalen and target_words == 'halle')
               and not (oldenburg_holstein and target_words == 'oldenburg')
               for words in value_variants for target_words in target_variants)


def _work_location_text_evidence(job):
    """Return independent text/code pairs for each listed work location."""
    locations = list(job.locations or ())
    raw_values = []
    if isinstance(job.location_text, str):
        raw_values = [part.strip() for part in re.split(r'[;\n|]+|(?<=\s)/(?=\s)', job.location_text)
                      if part.strip()]
    evidence = []
    for value in raw_values:
        matched_location = next((item for item in locations
                                 if isinstance(item.label, str) and item.label.strip()
                                 and (location_text_matches(value, item.label)
                                      or location_text_matches(item.label, value))), None)
        if matched_location is None and len(locations) == 1:
            matched_location = locations[0]
        code = country_code(matched_location.country_code) if matched_location else None
        coordinates = (matched_location.latitude, matched_location.longitude) if matched_location else (None, None)
        evidence.append((value, code, *coordinates))
    evidence.extend((item.label.strip() if isinstance(item.label, str) else '',
                     country_code(item.country_code), item.latitude, item.longitude)
                    for item in locations
                    if (isinstance(item.label, str) and item.label.strip())
                    or item.latitude is not None or item.longitude is not None)
    return list(dict.fromkeys(evidence))


def location_text_countries(value):
    """Return countries named in a work-location string, including short country codes."""
    words = _location_words(value)
    codes = {code for name, code in _COUNTRIES.items() if location_text_matches(words, name)}
    if isinstance(value, str):
        standalone_code = value.strip().upper()
        if standalone_code in _TEXT_COUNTRY_CODES:
            codes.add('GB' if standalone_code == 'UK' else standalone_code)
        us_state_spans: list[tuple[int, int]] = []
        for match in _US_STATE_EXPLICIT_RE.finditer(value):
            us_state_spans.append(match.span(1))
            codes.add('US')
        for match in re.finditer(r'([^,;|\n()/-]+?)\s*,\s*(CA|IN|DE)(?![A-Za-z0-9])', value):
            state_code = match.group(2)
            city_words = _location_words(match.group(1))
            if city_words in _US_STATE_CITY_PREFIXES[state_code]:
                us_state_spans.append(match.span(2))
                codes.add('US')

        def in_us_state_span(start: int, end: int) -> bool:
            return any(span_start <= start and end <= span_end for span_start, span_end in us_state_spans)

        for match in re.finditer(r'(?<![A-Za-z0-9])([A-Z]{2})(?![A-Za-z0-9])', value):
            token = match.group(1)
            if token not in _TEXT_COUNTRY_CODES or in_us_state_span(*match.span(1)):
                continue
            if token in _AMBIGUOUS_WORD_COUNTRY_CODES:
                before = value[:match.start(1)]
                after = value[match.end(1):]
                delimited_after = bool(re.match(r'^(?:\s*(?:[,)/|]|$)|\s+-\s+)', after))
                delimited_before = bool(re.search(r'(?:[,(/|]|-\s+)\s*$', before)) or not before.strip()
                if not (delimited_before and delimited_after):
                    continue
            codes.add('GB' if token == 'UK' else token)
        for match in re.finditer(r'[,(/]\s*([a-z]{2})(?![A-Za-z0-9])', value):
            token = match.group(1).upper()
            if token not in _TEXT_COUNTRY_CODES or in_us_state_span(*match.span(1)):
                continue
            if token in _AMBIGUOUS_WORD_COUNTRY_CODES:
                after = value[match.end(1):]
                if not re.match(r'^(?:\s*(?:[,)/|]|$)|\s+-\s+)', after):
                    continue
            codes.add('GB' if token == 'UK' else token)
    return codes


# WGS84 city centroids for German cities and major tech/industrial employer hubs.
# Used when an ATS feed provides a city name without source coordinates.
_GERMAN_CITY_CENTROIDS: dict[str, tuple[float, float]] = {
    # Baden-Württemberg
    'karlsruhe': (49.0068705, 8.4034195),
    'stuttgart': (48.7758459, 9.1829321),
    'mannheim': (49.4874592, 8.4660395),
    'freiburg': (47.9990077, 7.8421043),
    'freiburg im breisgau': (47.9990077, 7.8421043),
    'heidelberg': (49.3987524, 8.6724335),
    'ulm': (48.4010822, 9.9876076),
    'heilbronn': (49.1426929, 9.2108790),
    'pforzheim': (48.8921862, 8.6946286),
    'reutlingen': (48.4914400, 9.2042700),
    'tuebingen': (48.5216364, 9.0576448),
    'tubingen': (48.5216364, 9.0576448),
    'baden baden': (48.7606000, 8.2397500),
    'konstanz': (47.6779496, 9.1732384),
    'esslingen': (48.7427585, 9.3071333),
    'esslingen am neckar': (48.7427585, 9.3071333),
    'ludwigsburg': (48.8973100, 9.1921600),
    'offenburg': (48.4734510, 7.9447920),
    'walldorf': (49.3063890, 8.6427780),
    'sindelfingen': (48.7133330, 9.0027780),
    'boeblingen': (48.6855560, 9.0152780),
    'boblingen': (48.6855560, 9.0152780),
    'friedrichshafen': (47.6541670, 9.4791670),
    'ettlingen': (48.9408330, 8.4072220),
    'bruchsal': (49.1241670, 8.5983330),
    'neckarsulm': (49.1916670, 9.2244440),
    'weinheim': (49.5561110, 8.6697220),
    'villingen schwenningen': (48.0602780, 8.4936110),
    'waiblingen': (48.8302780, 9.3169440),
    'goeppingen': (48.7025000, 9.6527780),
    'goppingen': (48.7025000, 9.6527780),
    'ravensburg': (47.7819440, 9.6136110),
    # Bayern
    'muenchen': (48.1351253, 11.5819806),
    'munchen': (48.1351253, 11.5819806),
    'munich': (48.1351253, 11.5819806),
    'nuernberg': (49.4521018, 11.0766654),
    'nurnberg': (49.4521018, 11.0766654),
    'nuremberg': (49.4521018, 11.0766654),
    'augsburg': (48.3705449, 10.8977900),
    'regensburg': (49.0134297, 12.1016236),
    'ingolstadt': (48.7665351, 11.4257541),
    'wuerzburg': (49.7913044, 9.9533548),
    'wurzburg': (49.7913044, 9.9533548),
    'fuerth': (49.4771169, 10.9886670),
    'furth': (49.4771169, 10.9886670),
    'erlangen': (49.5896744, 11.0119611),
    'bamberg': (49.8988135, 10.9027636),
    'bayreuth': (49.9456399, 11.5713346),
    'landshut': (48.5441917, 12.1468532),
    'passau': (48.5667364, 13.4319466),
    'rosenheim': (47.8563700, 12.1224700),
    'kempten': (47.7267063, 10.3168835),
    'aschaffenburg': (49.9737426, 9.1520693),
    'schweinfurt': (50.0492047, 10.2194230),
    'coburg': (50.2585116, 10.9641649),
    'neu ulm': (48.3939772, 10.0114602),
    'herzogenaurach': (49.5702780, 10.8819440),
    'garching': (48.2489620, 11.6510150),
    'unterfoehring': (48.1916670, 11.6458330),
    'unterfohring': (48.1916670, 11.6458330),
    'ottobrunn': (48.0644440, 11.6638890),
    # Berlin & Brandenburg
    'berlin': (52.5200066, 13.4049540),
    'potsdam': (52.3905689, 13.0644729),
    'cottbus': (51.7563108, 14.3328679),
    'brandenburg an der havel': (52.4125287, 12.5316444),
    'frankfurt oder': (52.3471400, 14.5506200),
    'frankfurt an der oder': (52.3471400, 14.5506200),
    # Bremen & Hamburg
    'bremen': (53.0792962, 8.8016937),
    'bremerhaven': (53.5395845, 8.5809419),
    'hamburg': (53.5510846, 9.9936819),
    # Hessen
    'frankfurt': (50.1109221, 8.6821267),
    'frankfurt am main': (50.1109221, 8.6821267),
    'wiesbaden': (50.0782184, 8.2397608),
    'kassel': (51.3127114, 9.4797461),
    'darmstadt': (49.8728253, 8.6511929),
    'offenbach': (50.0956347, 8.7760843),
    'offenbach am main': (50.0956347, 8.7760843),
    'hanau': (50.1264123, 8.9283105),
    'marburg': (50.8021728, 8.7667933),
    'giessen': (50.5840512, 8.6784031),
    'fulda': (50.5558095, 9.6808449),
    'eschborn': (50.1433330, 8.5713890),
    'bad homburg': (50.2268000, 8.6181000),
    'ruesselsheim': (49.9950000, 8.4119440),
    'russelsheim': (49.9950000, 8.4119440),
    'bad vilbel': (50.1783330, 8.7361110),
    # Mecklenburg-Vorpommern
    'rostock': (54.0924406, 12.0991466),
    'schwerin': (53.6355022, 11.4012499),
    'greifswald': (54.0865463, 13.3923414),
    'stralsund': (54.3091154, 13.0818090),
    # Niedersachsen
    'hannover': (52.3758916, 9.7320104),
    'hanover': (52.3758916, 9.7320104),
    'braunschweig': (52.2688736, 10.5267696),
    'osnabrueck': (52.2799112, 8.0471788),
    'osnabruck': (52.2799112, 8.0471788),
    'oldenburg': (53.1434501, 8.2145521),
    'wolfsburg': (52.4226503, 10.7865461),
    'goettingen': (51.5412804, 9.9158035),
    'gottingen': (51.5412804, 9.9158035),
    'hildesheim': (52.1547780, 9.9579652),
    'salzgitter': (52.1544215, 10.4150226),
    'lueneburg': (53.2464212, 10.4115179),
    'luneburg': (53.2464212, 10.4115179),
    # Nordrhein-Westfalen
    'koeln': (50.9375310, 6.9602786),
    'koln': (50.9375310, 6.9602786),
    'cologne': (50.9375310, 6.9602786),
    'duesseldorf': (51.2277411, 6.7734556),
    'dusseldorf': (51.2277411, 6.7734556),
    'dortmund': (51.5135872, 7.4652981),
    'essen': (51.4556432, 7.0115552),
    'duisburg': (51.4344079, 6.7623293),
    'bochum': (51.4818445, 7.2162363),
    'wuppertal': (51.2562128, 7.1507636),
    'bonn': (50.7374300, 7.0982068),
    'muenster': (51.9606649, 7.6261347),
    'munster': (51.9606649, 7.6261347),
    'bielefeld': (52.0302285, 8.5324708),
    'aachen': (50.7753455, 6.0838868),
    'gelsenkirchen': (51.5177439, 7.0857173),
    'krefeld': (51.3387609, 6.5853417),
    'moenchengladbach': (51.1804572, 6.4428041),
    'monchengladbach': (51.1804572, 6.4428041),
    'oberhausen': (51.4963000, 6.8638000),
    'hagen': (51.3670778, 7.4632840),
    'hamm': (51.6738584, 7.8159820),
    'muelheim': (51.4275470, 6.8825550),
    'mulheim': (51.4275470, 6.8825550),
    'muelheim an der ruhr': (51.4275470, 6.8825550),
    'mulheim an der ruhr': (51.4275470, 6.8825550),
    'leverkusen': (51.0459248, 7.0192196),
    'solingen': (51.1652202, 7.0671161),
    'herne': (51.5368990, 7.2009000),
    'neuss': (51.2041965, 6.6879511),
    'paderborn': (51.7189205, 8.7575093),
    'bottrop': (51.5247000, 6.9285000),
    'recklinghausen': (51.6140652, 7.1979454),
    'bergisch gladbach': (50.9916000, 7.1367000),
    'remscheid': (51.1787420, 7.1896959),
    'moers': (51.4516000, 6.6408000),
    'siegen': (50.8748100, 8.0243100),
    'guetersloh': (51.9032391, 8.3857511),
    'gutersloh': (51.9032391, 8.3857511),
    'witten': (51.4439000, 7.3531000),
    'halle westf': (52.0602780, 8.3602780),
    'halle westfalen': (52.0602780, 8.3602780),
    # Rheinland-Pfalz & Saarland
    'mainz': (49.9928617, 8.2472526),
    'ludwigshafen': (49.4774100, 8.4451800),
    'ludwigshafen am rhein': (49.4774100, 8.4451800),
    'koblenz': (50.3569429, 7.5889959),
    'trier': (49.7499920, 6.6371433),
    'kaiserslautern': (49.4400657, 7.7491265),
    'worms': (49.6341372, 8.3507182),
    'saarbruecken': (49.2401572, 6.9969327),
    'saarbrucken': (49.2401572, 6.9969327),
    # Sachsen & Sachsen-Anhalt
    'dresden': (51.0504088, 13.7372621),
    'leipzig': (51.3396955, 12.3730747),
    'chemnitz': (50.8278450, 12.9213697),
    'zwickau': (50.7101280, 12.4785595),
    'goerlitz': (51.1506260, 14.9687166),
    'gorlitz': (51.1506260, 14.9687166),
    'magdeburg': (52.1205333, 11.6276237),
    'halle': (51.4969802, 11.9688029),
    'halle saale': (51.4969802, 11.9688029),
    'halle an der saale': (51.4969802, 11.9688029),
    'dessau rosslau': (51.8386400, 12.2455500),
    # Schleswig-Holstein
    'kiel': (54.3232927, 10.1227652),
    'luebeck': (53.8654673, 10.6865593),
    'lubeck': (53.8654673, 10.6865593),
    'flensburg': (54.7937431, 9.4469964),
    'neumuenster': (54.0713600, 9.9900200),
    'neumunster': (54.0713600, 9.9900200),
    'oldenburg in holstein': (54.2933330, 10.8858330),
    'oldenburg holstein': (54.2933330, 10.8858330),
    # Thüringen
    'erfurt': (50.9847679, 11.0298799),
    'jena': (50.9270540, 11.5892372),
    'gera': (50.8848400, 12.0798100),
    'weimar': (50.9794934, 11.3235439),
    'gotha': (50.9491670, 10.7019440),
}


def resolve_german_city_centroid(label, country=None):
    """Return a WGS84 (latitude, longitude) centroid for a known German city label, or None.

    Never overrides an explicit foreign country code or foreign country named in ``label``.
    """
    if not isinstance(label, str) or not label.strip():
        return None
    explicit_country = country_code(country)
    if explicit_country and explicit_country != 'DE':
        return None
    text_countries = location_text_countries(label)
    if text_countries and 'DE' not in text_countries:
        return None
    full_variants = _location_word_variants(label)
    # Check full phrase first so disambiguated names ("Frankfurt (Oder)", "Halle Westfalen",
    # "Oldenburg in Holstein") resolve accurately before splitting on separators.
    for variant in full_variants:
        if variant in _GERMAN_CITY_CENTROIDS:
            return _GERMAN_CITY_CENTROIDS[variant]
    # Try leading locality segment before "," or " - " or "(" (e.g. "München, Bayern, Germany",
    # "Stuttgart - Hybrid", "Frankfurt am Main (DE)").
    primary = label.split(' - ', 1)[0].split(',', 1)[0].split('(', 1)[0].strip()
    if primary:
        # Guard ambiguous city stems when a more specific disambiguator appears later in label.
        has_oder = any(p in f' {v} ' for v in full_variants for p in (' frankfurt oder ', ' frankfurt an der oder '))
        has_westf = any(p in f' {v} ' for v in full_variants for p in (' halle westf ', ' halle westfalen '))
        has_holstein = any(p in f' {v} ' for v in full_variants for p in (' oldenburg in holstein ', ' oldenburg holstein '))
        if has_oder:
            return _GERMAN_CITY_CENTROIDS['frankfurt oder']
        if has_westf:
            return _GERMAN_CITY_CENTROIDS['halle westfalen']
        if has_holstein:
            return _GERMAN_CITY_CENTROIDS['oldenburg in holstein']
        for variant in _location_word_variants(primary):
            if variant in _GERMAN_CITY_CENTROIDS:
                return _GERMAN_CITY_CENTROIDS[variant]
    return None


def location_text_states(value):
    """Return German states explicitly named in a work-location string."""
    phrases_by_state = {state: [state] for state in GERMAN_STATES}
    for phrase, state in _STATE_TEXT_ALIASES.items():
        phrases_by_state[state].append(phrase)
    for state, cities in _GERMAN_CITIES_BY_STATE.items():
        phrases_by_state[state].extend(cities)

    occurrences = []
    for state, phrases in phrases_by_state.items():
        for text_variant in _location_word_variants(value):
            haystack = f' {text_variant} '
            for phrase in phrases:
                for phrase_variant in _location_word_variants(phrase):
                    if not phrase_variant:
                        continue
                    needle = f' {phrase_variant} '
                    start = 0
                    while (index := haystack.find(needle, start)) >= 0:
                        occurrences.append((text_variant, index, index + len(needle), state,
                                            len(phrase_variant.split())))
                        start = index + 1
    states = set()
    for text_variant, start, end, state, phrase_length in occurrences:
        shadowed = any(
            other_text == text_variant and other_state != state and other_length > phrase_length
            and other_start <= start and other_end >= end
            for other_text, other_start, other_end, other_state, other_length in occurrences
        )
        if not shadowed:
            states.add(state)
    return states


def _location_text_is_unspecified(value):
    words = _location_words(value)
    if words in {
        'remote', 'fully remote', 'hybrid', 'onsite', 'on site', 'office',
        'flexible', 'multiple locations', 'various locations', 'work from home',
        'home office', 'field based', 'field work', 'anywhere',
    }:
        return True
    tokens = set(words.split())
    return bool(tokens and tokens <= {
        'remote', 'fully', 'hybrid', 'onsite', 'on', 'site', 'office',
        'flexible', 'multiple', 'various', 'locations', 'location', 'work',
        'from', 'home', 'field', 'based', 'role', 'possible', 'available',
    })


def vacancy_text_scope(job, *, place=None, state=None, country=None):
    """Use meaningful vacancy locations as authoritative scope evidence.

    None signals that the location is missing or generic, so callers may use
    their existing employer-location fallback.
    """
    evidence = _work_location_text_evidence(job)
    meaningful = [(value, code, latitude, longitude) for value, code, latitude, longitude in evidence
                  if not _location_text_is_unspecified(value)]
    if place:
        if not meaningful:
            return None
        target_country = country_code(country)
        eligible_values = []
        for value, location_country, latitude, longitude in meaningful:
            text_countries = location_text_countries(value)
            if target_country and text_countries and target_country not in text_countries:
                continue
            if target_country and not text_countries and location_country and target_country != location_country:
                continue
            eligible_values.append(value)
            if location_text_matches(value, place):
                return True
        # A different city name can still be within a configured radius. Let
        # precise work-location coordinates decide that case; without them the
        # meaningful text rules the job out of this city.
        if eligible_values and any(location.latitude is not None and location.longitude is not None
               for location in job.locations):
            return None
        return False
    if country:
        target_country = country_code(country)
        unresolved = False
        for value, location_country, latitude, longitude in meaningful:
            text_countries = location_text_countries(value)
            if target_country in text_countries:
                return True
            if text_countries:
                continue
            if location_text_states(value):
                if target_country == 'DE' and location_country in {None, 'DE'}:
                    return True
                if location_country == target_country:
                    return True
                continue
            if location_country:
                if target_country == location_country:
                    return True
                continue
            if target_country == 'DE' and _location_state(location_country, latitude, longitude) is not None:
                return True
            unresolved = True
        return False if unresolved or meaningful else None
    if state:
        unresolved = False
        for value, location_country, latitude, longitude in meaningful:
            text_countries = location_text_countries(value)
            if text_countries and 'DE' not in text_countries:
                continue
            workplace_state = _location_state(location_country, latitude, longitude)
            if workplace_state:
                if workplace_state == state:
                    return True
                continue
            text_states = location_text_states(value)
            if state in text_states and location_country in {None, 'DE'}:
                return True
            if text_states:
                continue
            if location_country and location_country != 'DE':
                continue
            unresolved = True
        return False if unresolved or meaningful else None
    return None


def country_code(value):
    if isinstance(value, dict):
        for key in ('addressCountry', 'country_code', 'name', 'address'):
            if code := country_code(value.get(key)):
                return code
        return None
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value.upper() if len(value) == 2 and value.isalpha() else _COUNTRIES.get(value.casefold())


def expiry(job):
    metadata = job.raw_metadata or {}
    value = metadata.get('validThrough') or metadata.get('valid_through')
    expired = False
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
            if len(value) == 10:
                parsed = datetime.combine(parsed.date(), time.max)
            parsed = parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed
            expired = parsed < datetime.now(timezone.utc)
        except ValueError:
            pass
    return {'valid_through': value if isinstance(value, str) else None, 'expired': expired}


def fully_remote(job):
    return job.work_arrangement in {None, 'remote'} and (job.is_remote or job.work_arrangement == 'remote')


_REMOTE_COUNTRY_REQUIREMENT_FIELDS = (
    'remote_country_codes', 'applicantLocationRequirements', 'applicant_location_requirements', 'remote_country',
)
REMOTE_SCOPE_METADATA_FIELDS = (
    *_REMOTE_COUNTRY_REQUIREMENT_FIELDS, 'remote_scope_source', 'country_code', 'country',
    'office_country_code', 'office',
)


def _remote_scope(job):
    """Office addresses do not establish applicant permission to work remotely."""
    if not fully_remote(job):
        return set(), False
    raw = job.raw_metadata or {}
    for key in _REMOTE_COUNTRY_REQUIREMENT_FIELDS:
        values = raw.get(key)
        # Producers use missing/null fields and empty country lists for absent scope.
        # Other present values must parse, including falsey malformed objects/scalars.
        if values is None or isinstance(values, list) and not values:
            continue
        values = values if isinstance(values, list) else [values]
        codes = {code for item in values if (code := country_code(item))}
        return codes, not bool(codes)
    if raw.get('remote_scope_source'):
        codes = {code for location in job.locations if (code := country_code(location.country_code))}
        for key in ('country_code', 'country', 'office_country_code'):
            if code := country_code(raw.get(key)):
                codes.add(code)
        office = raw.get('office')
        if isinstance(office, dict):
            if code := country_code(office.get('country_code') or office.get('country')):
                codes.add(code)
        return codes, False
    return set(), False


def workplace_outside_country(job, country) -> bool:
    """True only when the posting states where the work happens and none of it is in
    ``country``: every listed workplace is abroad, or a remote posting is restricted to
    other countries. Missing or generic locations are never evidence of being abroad.
    Same rules as ``geographic_scope`` for a country search."""
    country = country_code(country)
    if not country:
        return False
    if fully_remote(job):
        countries, unresolved_restriction = _remote_scope(job)
        return bool(unresolved_restriction or countries and country not in countries)
    meaningful = [entry for entry in _work_location_text_evidence(job) if not _location_text_is_unspecified(entry[0])]
    if not meaningful:
        return False
    for value, location_country, latitude, longitude in meaningful:
        text_countries = location_text_countries(value)
        if country in text_countries or location_country == country:
            return False
        if country == 'DE' and (location_text_states(value) or _location_state(location_country, latitude, longitude)):
            return False
        # An unrecognised place name (a small German town missing from the gazetteer) is
        # not evidence of being abroad; only a named foreign country, a foreign country
        # code or coordinates are.
        abroad = (bool(text_countries) or bool(location_country)
                  or (country == 'DE' and latitude is not None and longitude is not None))
        if not abroad:
            return False
    return True


def remote_countries(job):
    return _remote_scope(job)[0]


UNKNOWN_WORK_LOCATION = 'Work location not stated in the posting'


def states_work_location(job):
    """Whether the posting names any workplace: meaningful text, a country code or coordinates."""
    if any(not _location_text_is_unspecified(value) for value, *_ in _work_location_text_evidence(job)):
        return True
    return any(country_code(location.country_code) or location.latitude is not None or location.longitude is not None
               for location in job.locations or ())


def employer_in_scope(job, *, country=None, state=None):
    """The employer (or source feed) is in the searched country/state.

    Never evidence of the workplace; it only decides whether a posting that
    states no work location at all is worth showing as "location unknown".
    """
    feed_company = job.feed.company if job.feed is not None else None
    companies = [company for company in (job.employer_company, feed_company) if company is not None]
    if state:
        return any(company.state == state for company in companies)
    code = country_code(country)
    if not code:
        return False
    if code == 'DE' and feed_company is not None and feed_company.source == 'default_job_feed':
        return True
    return any(country_code(company.country_code) == code or code == 'DE' and company.state in GERMAN_STATES
               for company in companies)


def unknown_location_scope(job, *, country=None, state=None):
    """Keep a posting without any stated workplace, flagged as location unknown."""
    if fully_remote(job) or states_work_location(job) or not employer_in_scope(job, country=country, state=state):
        return None
    return {'eligible': True, 'reason': None, 'unknowns': [UNKNOWN_WORK_LOCATION], 'match_kind': 'location_unknown'}


def geographic_scope(job, latitude, longitude, radius_km, place=None, country=None, *, include_expired=False):
    country = country_code(country)
    if not include_expired and expiry(job)['expired']:
        return {'eligible': False, 'reason': 'expired', 'unknowns': [], 'match_kind': None}
    if fully_remote(job):
        countries, unresolved_restriction = _remote_scope(job)
        if country and (unresolved_restriction or countries and country not in countries):
            return {'eligible': False, 'reason': 'remote_country', 'unknowns': [], 'match_kind': 'remote'}
        gaps = ['Remote country eligibility not stated'] if country and not countries else []
        return {'eligible': True, 'reason': None, 'unknowns': gaps, 'match_kind': 'remote'}
    text_scope = vacancy_text_scope(job, place=place, country=country)
    if text_scope is not None:
        return {'eligible': text_scope, 'reason': None if text_scope else 'outside_area',
                'unknowns': [], 'match_kind': 'in_area' if text_scope else None}
    place_key = place.strip().casefold() if place else None
    country_wide = bool(country and place_key is None and latitude is None and longitude is None)
    for location in job.locations:
        location_country = country_code(location.country_code)
        if country and location_country and country != location_country:
            continue
        if country_wide:
            if location_country == country:
                return {'eligible': True, 'reason': None, 'unknowns': [], 'match_kind': 'in_area'}
            if country == 'DE' and _location_state(location_country, location.latitude, location.longitude) is not None:
                return {'eligible': True, 'reason': None, 'unknowns': [], 'match_kind': 'in_area'}
            continue
        # A partial coordinate is not evidence that the city-text fallback is safe.
        if location.latitude is not None or location.longitude is not None:
            if location.latitude is not None and location.longitude is not None and latitude is not None and longitude is not None:
                if haversine_m(latitude, longitude, location.latitude, location.longitude) <= radius_km * 1000:
                    return {'eligible': True, 'reason': None, 'unknowns': [], 'match_kind': 'in_area'}
        elif place_key and location.label.split(',', 1)[0].strip().casefold() == place_key:
            return {'eligible': True, 'reason': None, 'unknowns': [], 'match_kind': 'in_area'}
    return {'eligible': False, 'reason': 'outside_area', 'unknowns': [], 'match_kind': None}


def canonical_vacancy_url(url):
    try:
        parsed = urlsplit(url)
    except (ValueError, TypeError):
        return None
    if parsed.scheme not in {'http', 'https'} or not parsed.netloc:
        return None
    query = [(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)
             if not key.casefold().startswith('utm_') and key.casefold() not in
             {'gh_src', 'gclid', 'fbclid', 'msclkid', 'trk'}]
    path = parsed.path.rstrip('/') or '/'
    fragment = parsed.fragment
    if fragment.casefold() in {'top', 'jobs', 'careers', 'main', 'content'}:
        fragment = ''
    generic = {'', 'jobs', 'job', 'careers', 'career', 'stellenangebote', 'stellen', 'vacancies',
               'openings', 'positions', 'open-positions', 'job-openings', 'all-jobs', 'join-us',
               'careers.html', 'career.html', 'jobs.html', 'index.html', 'index.php'}
    identity_keys = {'id', 'ref', 'jobid', 'job_id', 'job-id', 'gh_jid', 'gh_job', 'jid',
                     'requisitionid', 'requisition_id', 'reqid', 'req_id', 'vacancyid',
                     'vacancy_id', 'positionid', 'position_id', 'reference', 'referenznummer'}
    has_identity = any(key.casefold() in identity_keys and value.strip() for key, value in query)
    if path.rsplit('/', 1)[-1].casefold() in generic and not has_identity and not fragment:
        return None
    return urlunsplit((parsed.scheme.casefold(), parsed.netloc.casefold(), path,
                       urlencode(sorted(query)), fragment))


def vacancy_keys(job):
    keys = [('source', job.feed_id, job.external_id)]
    if (group_id := getattr(job, 'vacancy_group_id', None)) is not None:
        keys.append(('retained-vacancy', group_id))
    if url := canonical_vacancy_url(job.url):
        keys.append(('url', url))
    employer_id = getattr(job, 'employer_company_id', None)
    company = getattr(getattr(job, 'feed', None), 'company', None)
    if employer_id is None and company is not None and company.category != 'job_board_source' and company.source not in {
            'default_job_feed', 'managed_feed'}:
        employer_id = company.id
    requisition = (job.raw_metadata or {}).get('requisition_id')
    if requisition not in (None, '') and isinstance(requisition, (str, int)):
        # Company identity keeps existing Greenhouse language-variant behavior.
        keys.append(('requisition', job.feed.provider, 'company', job.feed.company_id, str(requisition)))
        if job.feed.tenant:
            keys.append(('requisition', job.feed.provider, 'tenant', job.feed.tenant, str(requisition)))
        if employer_id is not None:
            keys.append(('requisition', 'employer', employer_id, str(requisition)))
    if employer_id is not None and isinstance(job.date_posted, str) and job.date_posted:
        title = _vacancy_text(job.title)
        location = _vacancy_text(job.location_text or '; '.join(
            item.label for item in getattr(job, 'locations', []) if item.label))
        if len(title) >= 8 and title not in _GENERIC_VACANCY_TITLES:
            if location:
                keys.append(('employer-vacancy', employer_id, title, location, job.date_posted[:10]))
            # Boards format one place differently ("80331 München, Bayern" vs
            # "München") and often stamp a repost a few days apart. Two
            # overlapping weekly grids make postings at most three days apart
            # always share a key and postings more than six days apart never
            # do, so months-old reposts stay separate.
            place = _vacancy_place(job)
            posted = _posted_day(job.date_posted)
            if place and posted is not None:
                for grid, offset in ((0, 0), (1, _VACANCY_WINDOW_OFFSET)):
                    keys.append(('employer-vacancy-window', employer_id, title, place, grid,
                                 (posted + offset) // _VACANCY_WINDOW_DAYS))
    return keys


_GENERIC_VACANCY_TITLES = frozenset({
    'initiativbewerbung', 'general application', 'unsolicited application', 'talent pool'})
_VACANCY_WINDOW_DAYS = 7
_VACANCY_WINDOW_OFFSET = 4
_PLACE_NOISE = re.compile(
    r'\b(?:deutschland|germany|de|bayern|bavaria|baden wurttemberg|hessen|hesse|'
    r'nordrhein westfalen|nrw|niedersachsen|sachsen anhalt|sachsen|thuringen|rheinland pfalz|'
    r'saarland|schleswig holstein|mecklenburg vorpommern|remote|hybrid|vor ort|on site|onsite)\b')


def _posted_day(value):
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return date.fromisoformat(value[:10]).toordinal()
    except ValueError:
        return None


def _locality(label):
    """Normalized city of one place label, ignoring postal codes and regions."""
    if not isinstance(label, str):
        return ''
    for part in re.split(r'[,;/|()]', label):
        text = _vacancy_text(re.sub(r'\b\d{4,5}\b', ' ', part))
        text = ' '.join(_PLACE_NOISE.sub(' ', text).split())
        if text:
            return text
    return ''


def _vacancy_place(job):
    labels = [item.label for item in getattr(job, 'locations', None) or [] if getattr(item, 'label', None)]
    if not labels and isinstance(job.location_text, str):
        labels = [part for part in job.location_text.split(';') if part.strip()]
    places = sorted({place for place in map(_locality, labels) if place})
    return '|'.join(places)


def _vacancy_text(value):
    if not isinstance(value, str):
        return ''
    normalized = unicodedata.normalize('NFKD', value.casefold().replace('ß', 'ss'))
    normalized = ''.join(char for char in normalized if not unicodedata.combining(char))
    normalized = re.sub(r'\b(?:deutschland|germany)\b', ' ', normalized)
    return ' '.join(re.findall(r'[a-z0-9]+', normalized))


def deduplicate_jobs(jobs):
    groups, seen = {}, {}
    for job in jobs:
        keys = vacancy_keys(job)
        existing = {seen[key] for key in keys if key in seen}
        group = min(existing) if existing else job.id
        combined = [job]
        for old_group in existing:
            combined.extend(groups.pop(old_group, []))
        groups[group] = combined
        for candidate in combined:
            for key in vacancy_keys(candidate):
                seen[key] = group
    def richness(job):
        return (job.is_active and not expiry(job)['expired'], len(job.description or ''),
                len(job.locations), -job.id)
    return [max(group, key=richness) for group in groups.values()]
