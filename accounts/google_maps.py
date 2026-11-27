"""
Google Maps Platform client (server side).

Used by accounts/addresses.py; the browser never sees this key. APIs used —
enable them on the key's Google Cloud project:

  * Places API (New)  – Autocomplete + Place Details (address suggestions)
  * Geocoding API     – reverse geocoding (map pin → address) and pincode lookup

Design
------
* Autocomplete is billed per *session*: the client sends one session token for
  every keystroke and closes the session with the Place Details call. That makes
  the whole search one cheap billable unit.
* One pooled HTTPS session with keep-alive and retry on transient 5xx.
* Circuit breaker: an invalid or over-quota key, or repeated timeouts, "opens"
  the circuit for a while. Callers then go straight to the fallback geocoder
  instead of waiting on Google for every request.
* All results are normalised to one dict shape (see `normalise_components`) so
  the rest of the app does not care which provider answered.
"""
import logging
import re
import threading

import requests
from django.conf import settings
from django.core.cache import cache
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logger = logging.getLogger(__name__)

PLACES_BASE = 'https://places.googleapis.com/v1'
GEOCODE_URL = 'https://maps.googleapis.com/maps/api/geocode/json'

DETAILS_FIELDS = ','.join([
    'id', 'displayName', 'formattedAddress', 'shortFormattedAddress',
    'addressComponents', 'location', 'types', 'viewport',
])

SESSION_TOKEN_RE = re.compile(r'^[A-Za-z0-9_-]{8,64}$')
PLACE_ID_RE = re.compile(r'^[A-Za-z0-9_-]{10,300}$')

# Geocoding result types, best first. A plus code is never a useful address.
REVERSE_TYPE_RANK = [
    'subpremise', 'premise', 'street_address', 'establishment', 'point_of_interest',
    'route', 'intersection', 'sublocality_level_3', 'sublocality_level_2', 'neighborhood',
    'sublocality_level_1', 'sublocality', 'postal_code', 'locality',
]
PRECISION = {
    'ROOFTOP': 'rooftop',
    'RANGE_INTERPOLATED': 'street',
    'GEOMETRIC_CENTER': 'street',
    'APPROXIMATE': 'area',
}

BREAKER_KEY = 'gmaps:breaker'
FAIL_KEY = 'gmaps:fails'


class GoogleMapsError(Exception):
    """kind: denied | quota | unavailable | invalid | not_found"""

    def __init__(self, kind, message=''):
        super().__init__(message or kind)
        self.kind = kind


# ───────────────────────── config ─────────────────────────

def api_key():
    return (getattr(settings, 'GOOGLE_MAPS_API_KEY', '') or '').strip()


def _timeout():
    return (
        float(getattr(settings, 'GOOGLE_MAPS_CONNECT_TIMEOUT', 3)),
        float(getattr(settings, 'GOOGLE_MAPS_READ_TIMEOUT', 5)),
    )


def region():
    return (getattr(settings, 'GOOGLE_MAPS_REGION', 'in') or 'in').lower()


def language():
    return getattr(settings, 'GOOGLE_MAPS_LANGUAGE', 'en') or 'en'


def is_enabled():
    """Key configured and the circuit is closed."""
    return bool(api_key()) and not cache.get(BREAKER_KEY)


# ───────────────────────── transport ─────────────────────────

_session = None
_session_lock = threading.Lock()


def _http():
    global _session
    if _session is None:
        with _session_lock:
            if _session is None:
                s = requests.Session()
                retry = Retry(
                    total=2, connect=2, read=1, backoff_factor=0.25,
                    status_forcelist=(500, 502, 503, 504),
                    allowed_methods=frozenset({'GET', 'POST'}),
                    raise_on_status=False,
                )
                s.mount('https://', HTTPAdapter(max_retries=retry, pool_connections=4, pool_maxsize=16))
                _session = s
    return _session


def _trip(kind, seconds, detail):
    if not cache.get(BREAKER_KEY):
        logger.error('Google Maps disabled for %ss (%s): %s', seconds, kind, detail)
    cache.set(BREAKER_KEY, kind, seconds)


def _record_failure():
    """Three transient failures inside a minute open the circuit for a minute."""
    try:
        n = cache.incr(FAIL_KEY)
    except ValueError:
        cache.set(FAIL_KEY, 1, 60)
        n = 1
    if n >= 3:
        _trip('unavailable', 60, 'repeated timeouts / 5xx')
        cache.delete(FAIL_KEY)


def _request(method, url, *, params=None, json=None, headers=None):
    try:
        r = _http().request(method, url, params=params, json=json, headers=headers, timeout=_timeout())
    except requests.RequestException as exc:
        _record_failure()
        logger.warning('Google Maps request failed: %s', exc.__class__.__name__)
        raise GoogleMapsError('unavailable', str(exc))

    try:
        data = r.json()
    except ValueError:
        data = {}

    if r.status_code >= 500:
        _record_failure()
        raise GoogleMapsError('unavailable', f'HTTP {r.status_code}')
    if r.status_code in (401, 403):
        _trip('denied', 600, (data.get('error') or {}).get('message', f'HTTP {r.status_code}'))
        raise GoogleMapsError('denied')
    if r.status_code == 429:
        _trip('quota', 120, 'HTTP 429')
        raise GoogleMapsError('quota')
    if r.status_code == 404:
        raise GoogleMapsError('not_found')
    if r.status_code >= 400:
        msg = (data.get('error') or {}).get('message', f'HTTP {r.status_code}')
        logger.warning('Google Maps rejected request: %s', msg)
        raise GoogleMapsError('invalid', msg)

    # The legacy Geocoding API reports errors in the body with HTTP 200.
    status = data.get('status')
    if status in ('REQUEST_DENIED',):
        _trip('denied', 600, data.get('error_message', status))
        raise GoogleMapsError('denied')
    if status in ('OVER_QUERY_LIMIT', 'OVER_DAILY_LIMIT'):
        _trip('quota', 300 if status == 'OVER_DAILY_LIMIT' else 60, status)
        raise GoogleMapsError('quota')
    if status in ('UNKNOWN_ERROR',):
        _record_failure()
        raise GoogleMapsError('unavailable', status)
    if status == 'INVALID_REQUEST':
        raise GoogleMapsError('invalid', data.get('error_message', status))
    return data


def _places_headers(field_mask=None):
    h = {'X-Goog-Api-Key': api_key(), 'Content-Type': 'application/json'}
    if field_mask:
        h['X-Goog-FieldMask'] = field_mask
    return h


# ───────────────────────── normalisation ─────────────────────────

def _clean_pin(v):
    v = re.sub(r'\D', '', str(v or ''))
    return v if re.fullmatch(r'[1-9]\d{5}', v) else ''


def normalise_components(components):
    """
    Address components from either API (Places: longText/shortText,
    Geocoding: long_name/short_name) → {type: long name}, first one wins.
    """
    out = {}
    for c in components or []:
        long_ = c.get('longText') or c.get('long_name') or ''
        short = c.get('shortText') or c.get('short_name') or ''
        for t in c.get('types', []):
            out.setdefault(t, long_)
            if t == 'country':
                out.setdefault('country_code', short)
    return out


def structured(comps, *, title='', formatted='', lat=None, lng=None, place_id='', precision='', types=None):
    """Builds the app's place dict from normalised components (India-aware)."""
    # Indian addresses lean on sublocality levels far more than on street names.
    area = ', '.join(dict.fromkeys(p for p in [
        comps.get('street_number'),
        comps.get('route'),
        comps.get('sublocality_level_3'),
        comps.get('sublocality_level_2'),
        comps.get('sublocality_level_1') or comps.get('neighborhood') or comps.get('sublocality'),
    ] if p))
    city = (
        comps.get('locality')
        or comps.get('administrative_area_level_3')
        or comps.get('administrative_area_level_2', '')
    )
    house = ', '.join(p for p in [comps.get('subpremise'), comps.get('premise')] if p)
    return {
        'title': title or comps.get('premise') or comps.get('sublocality_level_1') or comps.get('route') or city,
        'house': house,
        'area': area,
        'city': city,
        'district': comps.get('administrative_area_level_2', ''),
        'state': comps.get('administrative_area_level_1', ''),
        'pincode': _clean_pin(comps.get('postal_code')),
        'country': (comps.get('country_code') or '').upper(),
        'formatted': formatted,
        'latitude': lat,
        'longitude': lng,
        'place_id': f'g:{place_id}' if place_id else '',
        'precision': precision,
        'types': list(types or [])[:6],
        'provider': 'google',
    }


def _rank(result):
    types = result.get('types') or []
    if 'plus_code' in types:
        return 999
    return min((REVERSE_TYPE_RANK.index(t) for t in types if t in REVERSE_TYPE_RANK), default=500)


# ───────────────────────── API calls ─────────────────────────

def autocomplete(text, *, session=None, near=None, radius_m=30000, limit=6):
    """
    Places API (New) Autocomplete. Returns suggestions without coordinates; the
    caller resolves the chosen one with `place_details(…, session=same token)`.
    """
    body = {
        'input': text,
        'languageCode': language(),
        'regionCode': region(),
        'includedRegionCodes': [region()],
        'includeQueryPredictions': False,
    }
    if session and SESSION_TOKEN_RE.match(session):
        body['sessionToken'] = session
    if near:
        lat, lng = near
        body['locationBias'] = {'circle': {'center': {'latitude': lat, 'longitude': lng}, 'radius': float(radius_m)}}
        body['origin'] = {'latitude': lat, 'longitude': lng}

    data = _request('POST', f'{PLACES_BASE}/places:autocomplete', json=body, headers=_places_headers())
    out = []
    for s in data.get('suggestions') or []:
        p = s.get('placePrediction')
        if not p or not p.get('placeId'):
            continue
        fmt = p.get('structuredFormat') or {}
        main = fmt.get('mainText') or p.get('text') or {}
        secondary = (fmt.get('secondaryText') or {}).get('text', '')
        out.append({
            'place_id': f"g:{p['placeId']}",
            'title': main.get('text', ''),
            'subtitle': secondary,
            # proto3 drops zero values, so a match at the very start has no startOffset.
            'matches': [
                [int(m.get('startOffset', 0)), int(m['endOffset'])]
                for m in main.get('matches') or [] if 'endOffset' in m
            ],
            'distance_m': p.get('distanceMeters'),
            'types': (p.get('types') or [])[:4],
        })
        if len(out) >= limit:
            break
    return out


def place_details(place_id, *, session=None):
    if not PLACE_ID_RE.match(place_id or ''):
        raise GoogleMapsError('invalid', 'bad place id')
    params = {'languageCode': language(), 'regionCode': region()}
    if session and SESSION_TOKEN_RE.match(session):
        params['sessionToken'] = session
    data = _request('GET', f'{PLACES_BASE}/places/{place_id}', params=params, headers=_places_headers(DETAILS_FIELDS))
    loc = data.get('location') or {}
    if 'latitude' not in loc:
        raise GoogleMapsError('not_found')
    comps = normalise_components(data.get('addressComponents'))
    types = data.get('types') or []
    # Named places (a hospital, an apartment complex) get their name as the title;
    # bare addresses fall back to the locality.
    named = not set(types) & {'street_address', 'route', 'postal_code', 'locality', 'sublocality', 'political'}
    title = (data.get('displayName') or {}).get('text', '') if named else ''
    return structured(
        comps, title=title,
        formatted=data.get('formattedAddress', ''),
        lat=loc['latitude'], lng=loc['longitude'],
        place_id=data.get('id', place_id),
        precision='rooftop' if {'premise', 'subpremise', 'street_address', 'establishment'} & set(types) else 'area',
        types=types,
    )


def reverse_geocode(lat, lng):
    data = _request('GET', GEOCODE_URL, params={
        'latlng': f'{lat},{lng}', 'key': api_key(), 'language': language(), 'region': region(),
    })
    results = [r for r in data.get('results') or [] if 'plus_code' not in (r.get('types') or [])]
    if not results:
        raise GoogleMapsError('not_found')
    best = min(results, key=_rank)
    comps = normalise_components(best.get('address_components'))
    # The most precise result often lacks the pincode or city; borrow from the
    # coarser results for the same point instead of returning blanks.
    for r in results:
        if all(comps.get(k) for k in ('postal_code', 'locality', 'administrative_area_level_1')):
            break
        for k, v in normalise_components(r.get('address_components')).items():
            comps.setdefault(k, v)
    geo = best.get('geometry') or {}
    return structured(
        comps,
        formatted=best.get('formatted_address', ''),
        lat=lat, lng=lng,
        place_id=best.get('place_id', ''),
        precision=PRECISION.get(geo.get('location_type'), 'area'),
        types=best.get('types'),
    )


def geocode_pincode(pincode):
    data = _request('GET', GEOCODE_URL, params={
        'components': f'postal_code:{pincode}|country:{region().upper()}',
        'key': api_key(), 'language': language(),
    })
    results = data.get('results') or []
    if not results:
        raise GoogleMapsError('not_found')
    r = results[0]
    comps = normalise_components(r.get('address_components'))
    if _clean_pin(comps.get('postal_code')) != pincode:
        # Google sometimes answers an unknown pincode with the whole state.
        raise GoogleMapsError('not_found')
    loc = (r.get('geometry') or {}).get('location') or {}
    return structured(
        comps, formatted=r.get('formatted_address', ''),
        lat=loc.get('lat'), lng=loc.get('lng'), place_id=r.get('place_id', ''), precision='area',
        types=r.get('types'),
    )


# ───────────────────────── system check ─────────────────────────

def check_maps_config(app_configs=None, **kwargs):
    from django.core.checks import Warning
    import sys

    if api_key() or 'test' in sys.argv[1:2]:
        return []
    return [Warning(
        'GOOGLE_MAPS_API_KEY is not set: address search and map pins use the OpenStreetMap fallback.',
        hint='Add GOOGLE_MAPS_API_KEY to .env (enable Places API (New) + Geocoding API).',
        id='accounts.W201',
    )]
