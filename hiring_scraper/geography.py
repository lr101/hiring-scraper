import math
import re
import unicodedata


GERMAN_STATES = (
    'Baden-Württemberg', 'Bayern', 'Berlin', 'Brandenburg', 'Bremen', 'Hamburg',
    'Hessen', 'Mecklenburg-Vorpommern', 'Niedersachsen', 'Nordrhein-Westfalen',
    'Rheinland-Pfalz', 'Saarland', 'Sachsen', 'Sachsen-Anhalt',
    'Schleswig-Holstein', 'Thüringen',
)


def _state_key(value):
    value = unicodedata.normalize('NFC', str(value)).strip().casefold()
    for source, replacement in (('ä', 'ae'), ('ö', 'oe'), ('ü', 'ue'), ('ß', 'ss')):
        value = value.replace(source, replacement)
    return re.sub(r'[^a-z0-9]', '', value)


_STATE_NAMES = {_state_key(name): name for name in GERMAN_STATES}
_STATE_NAMES['badenwurttemberg'] = 'Baden-Württemberg'


def normalize_german_state(value):
    try:
        return _STATE_NAMES[_state_key(value)]
    except KeyError as error:
        raise ValueError(f'Unknown German state: {value!r}') from error


def _coordinate(value, label, low, high):
    try:
        number = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f'{label} must be numeric') from error
    if not math.isfinite(number) or not low <= number <= high:
        raise ValueError(f'{label} must be between {low} and {high}')
    return number


def _format_coordinate(value):
    return format(float(value), '.8g')


def build_osm_radius_query(latitude, longitude, radius_m):
    lat = _coordinate(latitude, 'latitude', -90, 90)
    lon = _coordinate(longitude, 'longitude', -180, 180)
    if isinstance(radius_m, bool) or not isinstance(radius_m, (int, float)):
        raise ValueError('radius_m must be numeric')
    if not math.isfinite(radius_m) or not 0 < radius_m <= 200_000:
        raise ValueError('radius_m must be greater than 0 and at most 200000')
    radius_m = int(radius_m)
    location = f'around:{radius_m},{_format_coordinate(lat)},{_format_coordinate(lon)}'
    return f'''[out:json][timeout:60];
(
  nwr({location})[name][office];
  nwr({location})[name][craft];
  nwr({location})[name][industrial];
);
out center tags;'''


def build_osm_state_query(state, office_value=None, *, bbox=None):
    name = normalize_german_state(state)
    quoted_name = '"' + name.replace('\\', '\\\\').replace('"', '\\"') + '"'
    area = f'area["boundary"="administrative"]["admin_level"="4"]["name"={quoted_name}]->.region;'
    location = 'area.region'
    if bbox is not None:
        south, west, north, east = bbox
        south = _coordinate(south, 'south', -90, 90)
        north = _coordinate(north, 'north', -90, 90)
        west = _coordinate(west, 'west', -180, 180)
        east = _coordinate(east, 'east', -180, 180)
        if south >= north or west >= east:
            raise ValueError('Invalid state search bounding box')
        location = ','.join(_format_coordinate(value) for value in (south, west, north, east))
    boundary_filter = '(area.region)' if bbox is not None else ''
    if office_value:
        office_value = str(office_value).strip()
        if not office_value or len(office_value) > 80:
            raise ValueError('office_value must contain 1 to 80 characters')
        tag = '"' + office_value.replace('\\', '\\\\').replace('"', '\\"') + '"'
        selectors = f'nwr({location})[name]["office"={tag}]{boundary_filter};'
    else:
        selectors = f'''(
  nwr({location})[name][office]{boundary_filter};
  nwr({location})[name][craft]{boundary_filter};
  nwr({location})[name][industrial]{boundary_filter};
);'''
    timeout = 30 if bbox is not None else 90
    return f'''[out:json][timeout:{timeout}];
{area}
{selectors}
out center tags;'''


def build_osm_state_bounds_query(state):
    name = normalize_german_state(state)
    return f'[out:json][timeout:30];rel["boundary"="administrative"]["admin_level"="4"]["name"="{name}"];out bb;'


def osm_element_coordinates(element):
    point = element if element.get('type') == 'node' else element.get('center')
    if not isinstance(point, dict) or 'lat' not in point or 'lon' not in point:
        return None
    try:
        latitude = _coordinate(point['lat'], 'latitude', -90, 90)
        longitude = _coordinate(point['lon'], 'longitude', -180, 180)
    except ValueError:
        return None
    return latitude, longitude


def resolve_nominatim_city(results, requested_name):
    if not isinstance(results, list) or not results:
        raise ValueError(f'No German city match for {requested_name!r}')
    result = results[0]
    address = result.get('address', {})
    if not isinstance(address, dict) or address.get('country_code') != 'de':
        raise ValueError(f'Nominatim result for {requested_name!r} is not in Germany')
    city = next((address.get(key) for key in ('city', 'town', 'village', 'municipality', 'hamlet') if address.get(key)), requested_name)
    state = address.get('state')
    if state:
        try:
            state = normalize_german_state(state)
        except ValueError:
            pass
    return {
        'city': city,
        'state': state,
        'lat': _coordinate(result.get('lat'), 'latitude', -90, 90),
        'lon': _coordinate(result.get('lon'), 'longitude', -180, 180),
        'display_name': result.get('display_name', ''),
        'osm_type': result.get('osm_type'),
        'osm_id': result.get('osm_id'),
    }


def _point_in_ring(longitude, latitude, ring):
    if not isinstance(ring, list) or len(ring) < 4:
        return False
    first = ring[0]
    if not isinstance(first, (list, tuple)) or len(first) < 2:
        return False
    inside = False
    x1, y1 = float(first[0]), float(first[1])
    x0, y0 = x1, y1
    for index in range(1, len(ring) + 1):
        point = ring[index] if index < len(ring) else None
        if point is None:
            x2, y2 = x0, y0
        else:
            if not isinstance(point, (list, tuple)) or len(point) < 2:
                return False
            x2, y2 = float(point[0]), float(point[1])
        if (y1 <= latitude <= y2 or y2 <= latitude <= y1) and (x1 <= longitude <= x2 or x2 <= longitude <= x1):
            cross = (longitude - x1) * (y2 - y1) - (latitude - y1) * (x2 - x1)
            if abs(cross) < 1e-12:
                return True
        if (y1 > latitude) != (y2 > latitude):
            if longitude < (x2 - x1) * (latitude - y1) / (y2 - y1) + x1:
                inside = not inside
        x1, y1 = x2, y2
    return inside


def _point_in_polygon(longitude, latitude, polygon):
    if not isinstance(polygon, list) or not polygon or not _point_in_ring(longitude, latitude, polygon[0]):
        return False
    return not any(_point_in_ring(longitude, latitude, hole) for hole in polygon[1:])


def state_for_point(latitude, longitude, geojson_features):
    latitude = _coordinate(latitude, 'latitude', -90, 90)
    longitude = _coordinate(longitude, 'longitude', -180, 180)
    if not isinstance(geojson_features, list):
        return None
    for feature in geojson_features:
        if not isinstance(feature, dict):
            continue
        properties = feature.get('properties', {})
        geometry = feature.get('geometry', {})
        if not isinstance(properties, dict) or not isinstance(geometry, dict):
            continue
        try:
            state = normalize_german_state(properties.get('gen'))
        except ValueError:
            continue
        coordinates = geometry.get('coordinates')
        if geometry.get('type') == 'Polygon':
            polygons = [coordinates]
        elif geometry.get('type') == 'MultiPolygon':
            polygons = coordinates
        else:
            continue
        if isinstance(polygons, list) and any(_point_in_polygon(longitude, latitude, polygon) for polygon in polygons):
            return state
    return None


def haversine_m(latitude_a, longitude_a, latitude_b, longitude_b):
    lat_a = math.radians(_coordinate(latitude_a, 'latitude_a', -90, 90))
    lon_a = math.radians(_coordinate(longitude_a, 'longitude_a', -180, 180))
    lat_b = math.radians(_coordinate(latitude_b, 'latitude_b', -90, 90))
    lon_b = math.radians(_coordinate(longitude_b, 'longitude_b', -180, 180))
    dlat, dlon = lat_b - lat_a, lon_b - lon_a
    chord = math.sin(dlat / 2) ** 2 + math.cos(lat_a) * math.cos(lat_b) * math.sin(dlon / 2) ** 2
    return 6_371_008.8 * 2 * math.asin(math.sqrt(min(1, chord)))
