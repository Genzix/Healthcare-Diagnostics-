"""
Saved addresses (address book) + geocoding.

Address book rules
------------------
* First address a user saves becomes the default automatically.
* Exactly one default (DB constraint); switching default is atomic.
* Deleting the default promotes the most recently used remaining address.
* The default is mirrored to User.address / city / pincode so legacy screens and
  profile-completion checks keep working.
* One HOME + one WORK per user (DB constraint); unlimited OTHER, capped at
  UserAddress.MAX_PER_USER in total.

Geocoding
---------
Server-side proxy so the browser never talks to a geocoder directly: one place to
cache, rate-limit and swap providers. With GOOGLE_MAPS_API_KEY set it uses Google
(Places API (New) autocomplete + details, Geocoding API for pins and pincodes, see
google_maps.py). Without it, while Google is failing, or when Google has no match,
type-ahead falls back to OpenStreetMap: Photon first (typo-tolerant, built for
autocomplete), then Nominatim (strict matching; ~1 request/second, which the cache
+ gate below respect).
"""
import hashlib
import logging
import re
import threading
import time
from dataclasses import dataclass, field as dc_field
from decimal import Decimal, ROUND_HALF_UP

import requests
from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from . import google_maps as gmaps
from .models import UserAddress

logger = logging.getLogger(__name__)

PINCODE_RE = re.compile(r'^[1-9]\d{5}$')
# Generous India bounding box (incl. A&N and Lakshadweep).
INDIA_BOUNDS = (6.0, 37.6, 68.0, 97.6)  # lat_min, lat_max, lng_min, lng_max


@dataclass
class AddressError(Exception):
    message: str
    code: str = 'invalid'
    status: int = 400
    field: str = None
    extra: dict = dc_field(default_factory=dict)

    def __str__(self):
        return self.message


# ───────────────────────── coordinates ─────────────────────────

def quantize(v):
    """6 decimal places ≈ 11 cm — more precision than any phone GPS."""
    return Decimal(str(v)).quantize(Decimal('0.000001'), rounding=ROUND_HALF_UP)


def parse_coords(lat, lng):
    try:
        lat, lng = float(lat), float(lng)
    except (TypeError, ValueError):
        raise AddressError('Invalid map location.', 'invalid_location', field='latitude')
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        raise AddressError('Invalid map location.', 'invalid_location', field='latitude')
    return lat, lng


def in_service_country(lat, lng):
    a, b, c, d = INDIA_BOUNDS
    return a <= lat <= b and c <= lng <= d


# ───────────────────────── address book ─────────────────────────

def _mirror_default_to_profile(user, address):
    """Keeps User.address/city/pincode in sync with the default address."""
    if address is None:
        return
    line = ', '.join(p for p in [address.house, address.area, address.landmark and f"Near {address.landmark}"] if p)
    type(user).objects.filter(pk=user.pk).update(address=line, city=address.city, pincode=address.pincode)
    user.address, user.city, user.pincode = line, address.city, address.pincode


def _lock_user(user):
    """Serializes address-book writes per user (row lock on Postgres)."""
    type(user).objects.select_for_update().filter(pk=user.pk).first()


def _label_conflict(user, label, exclude_id=None):
    if label not in UserAddress.UNIQUE_LABELS:
        return None
    qs = UserAddress.objects.filter(user=user, label=label)
    if exclude_id:
        qs = qs.exclude(pk=exclude_id)
    return qs.first()


def save_address(user, data: dict, instance: UserAddress = None, replace_label=False):
    """
    Create or update an address. `data` is validated serializer data.
    If HOME/WORK is already taken: raise `label_taken` unless replace_label=True,
    in which case the other one is relabelled OTHER (keeps its data, like Swiggy).
    """
    with transaction.atomic():
        _lock_user(user)

        if instance is None and UserAddress.objects.filter(user=user).count() >= UserAddress.MAX_PER_USER:
            raise AddressError(
                f'You can save up to {UserAddress.MAX_PER_USER} addresses. Remove one to add another.', 'limit_reached',
            )

        label = data.get('label', instance.label if instance else 'HOME')
        clash = _label_conflict(user, label, exclude_id=instance.pk if instance else None)
        if clash:
            if not replace_label:
                raise AddressError(
                    f'You already have a {clash.get_label_display()} address. Replace it, or save this one as Other.',
                    'label_taken', status=409, field='label', extra={'existing_id': clash.pk},
                )
            clash.label = 'OTHER'
            clash.custom_label = clash.custom_label or f'Old {clash.get_label_display().lower()}'
            clash.save(update_fields=['label', 'custom_label', 'updated_at'])

        make_default = data.pop('is_default', None)
        obj = instance or UserAddress(user=user)
        for k, v in data.items():
            setattr(obj, k, v)
        if obj.label != 'OTHER':
            obj.custom_label = ''

        has_any = UserAddress.objects.filter(user=user).exclude(pk=obj.pk).exists()
        want_default = bool(make_default) or not has_any or (instance is not None and instance.is_default and make_default is not False)
        if want_default:
            UserAddress.objects.filter(user=user, is_default=True).exclude(pk=obj.pk).update(is_default=False)
        elif make_default is False and instance is not None and instance.is_default:
            # Can't un-default without choosing another one.
            raise AddressError('Choose another address as default first.', 'default_required', field='is_default')
        obj.is_default = want_default

        try:
            obj.save()
        except IntegrityError:
            raise AddressError('That address conflicts with another one. Please retry.', 'conflict', status=409)

        if obj.is_default:
            _mirror_default_to_profile(user, obj)
    return obj


def set_default_address(user, address_id):
    with transaction.atomic():
        _lock_user(user)
        obj = UserAddress.objects.filter(user=user, pk=address_id).first()
        if not obj:
            raise AddressError('Address not found.', 'not_found', status=404)
        if not obj.is_default:
            UserAddress.objects.filter(user=user, is_default=True).update(is_default=False)
            obj.is_default = True
            obj.save(update_fields=['is_default', 'updated_at'])
        _mirror_default_to_profile(user, obj)
    return obj


def delete_address(user, address_id):
    with transaction.atomic():
        _lock_user(user)
        obj = UserAddress.objects.filter(user=user, pk=address_id).first()
        if not obj:
            raise AddressError('Address not found.', 'not_found', status=404)
        was_default = obj.is_default
        obj.delete()
        promoted = None
        if was_default:
            promoted = UserAddress.objects.filter(user=user).order_by(
                F('last_used_at').desc(nulls_last=True), '-updated_at',
            ).first()
            if promoted:
                promoted.is_default = True
                promoted.save(update_fields=['is_default', 'updated_at'])
                _mirror_default_to_profile(user, promoted)
    return promoted


def touch_address(address):
    UserAddress.objects.filter(pk=address.pk).update(last_used_at=timezone.now())


# ───────────────────────── geocoding ─────────────────────────
#
# Provider chain: Google (accounts/google_maps.py) when a key is configured and
# its circuit is closed, else OpenStreetMap Nominatim. A failing Google call
# falls through to Nominatim per request, so users still get an answer.

NOMINATIM = 'https://nominatim.openstreetmap.org'
PHOTON = 'https://photon.komoot.io'
# lng_min, lat_min, lng_max, lat_max (Photon's bbox order), India incl. islands.
PHOTON_BBOX = f'{INDIA_BOUNDS[2]},{INDIA_BOUNDS[0]},{INDIA_BOUNDS[3]},{INDIA_BOUNDS[1]}'
_PHOTON_OSM_TYPES = {'N': 'node', 'W': 'way', 'R': 'relation'}
_gate_lock = threading.Lock()
_last_call = [0.0]

REVERSE_TTL = 60 * 60 * 24
SUGGEST_TTL = 60 * 10
SUGGEST_MISS_TTL = 60  # an empty answer may be a provider hiccup: don't pin it for long
PLACE_TTL = 60 * 60 * 24
PINCODE_TTL = 60 * 60 * 24 * 30
PINCODE_MISS_TTL = 60 * 60 * 24
_MISS = '__miss__'


def _user_agent():
    return getattr(settings, 'GEOCODER_USER_AGENT', '1MinDoc-Diagnostics/1.0 (address lookup)')


def _unavailable():
    return AddressError('Location service is unavailable right now. Enter the address manually.', 'geocoder_unavailable', status=503)


def _http_get(url, params):
    # Nominatim: max 1 req/s per application. Gate within this process.
    if 'nominatim' in url:
        with _gate_lock:
            wait = 1.0 - (time.monotonic() - _last_call[0])
            if wait > 0:
                time.sleep(wait)
            _last_call[0] = time.monotonic()
    try:
        r = requests.get(url, params=params, timeout=6, headers={
            'User-Agent': _user_agent(), 'Accept-Language': 'en-IN,en',
        })
        r.raise_for_status()
        return r.json()
    except (requests.RequestException, ValueError) as exc:
        logger.warning('Geocoder request failed: %s', exc)
        raise _unavailable()


def _first(d, *keys):
    for k in keys:
        v = d.get(k)
        if v:
            return v
    return ''


def _clean_pin(v):
    v = re.sub(r'\D', '', str(v or ''))
    return v if PINCODE_RE.match(v) else ''


def _from_nominatim(item):
    a = item.get('address') or {}
    area_parts = [
        _first(a, 'house_number') and f"{a.get('house_number')}",
        _first(a, 'road', 'pedestrian', 'footway'),
        _first(a, 'neighbourhood', 'residential', 'quarter'),
        _first(a, 'suburb', 'city_district', 'hamlet'),
    ]
    area = ', '.join(dict.fromkeys(p for p in area_parts if p))  # ordered de-dupe
    city = _first(a, 'city', 'town', 'village', 'municipality', 'county', 'state_district')
    title = _first(a, 'amenity', 'building', 'shop', 'office', 'neighbourhood', 'suburb', 'road', 'village', 'town', 'city') or city
    return {
        'title': title,
        'house': _first(a, 'building', 'house_name'),
        'area': area,
        'city': city,
        'district': _first(a, 'state_district', 'county'),
        'state': a.get('state', ''),
        'pincode': _clean_pin(a.get('postcode')),
        'country': (a.get('country_code') or '').upper(),
        'formatted': item.get('display_name', ''),
        'latitude': float(item['lat']),
        'longitude': float(item['lon']),
        'place_id': f"osm:{item.get('osm_type', '')}{item.get('osm_id', '')}",
        'precision': 'rooftop' if a.get('house_number') or a.get('building') else ('street' if a.get('road') else 'area'),
        'types': [t for t in (item.get('category'), item.get('type')) if t],
        'provider': 'osm',
    }


def _google_key():
    return gmaps.api_key()


def _use_google():
    return gmaps.is_enabled()


def _near_key(near, places=2):
    """~1 km grid for cache keys; None when there is no usable bias."""
    if not near:
        return None, ''
    try:
        lat, lng = parse_coords(*near)
    except AddressError:
        return None, ''
    return (lat, lng), f'{round(lat, places)}:{round(lng, places)}'


def haversine_m(a, b):
    from math import asin, cos, radians, sin, sqrt
    (lat1, lng1), (lat2, lng2) = a, b
    h = sin(radians(lat2 - lat1) / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(radians(lng2 - lng1) / 2) ** 2
    return int(2 * 6371000 * asin(sqrt(h)))


def _word_matches(text, query):
    """[start, end] spans of query words that start a word in `text` (for highlighting)."""
    spans, low = [], text.lower()
    for word in {w for w in re.split(r'[\s,]+', query.lower()) if len(w) >= 2}:
        for m in re.finditer(r'(?<![\w])' + re.escape(word), low):
            spans.append([m.start(), m.end()])
    spans.sort()
    merged = []
    for s, e in spans:
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return merged


def _normalise_query(q):
    return re.sub(r'\s+', ' ', (q or '')).strip()[:120]


# ── reverse geocode (map pin → address) ──

def reverse_geocode(lat, lng):
    lat, lng = parse_coords(lat, lng)
    # ~1 m grid: neighbouring drags share a cache entry.
    key = f'geo:rev:{round(lat, 5)}:{round(lng, 5)}'
    hit = cache.get(key)
    if hit:
        return hit

    result = None
    if _use_google():
        try:
            result = gmaps.reverse_geocode(lat, lng)
        except gmaps.GoogleMapsError as e:
            logger.info('Google reverse geocode fell back to OSM (%s)', e.kind)

    if result is None:
        data = _http_get(f'{NOMINATIM}/reverse', {
            'format': 'jsonv2', 'lat': lat, 'lon': lng, 'zoom': 18, 'addressdetails': 1,
        })
        result = _from_nominatim(data) if data and not data.get('error') else None

    if not result:
        raise AddressError('We couldn’t find an address here. Move the pin a little.', 'not_found', status=404)
    # Keep the user's exact pin, not the geocoder's snapped point.
    result.update(latitude=lat, longitude=lng, serviceable_country=in_service_country(lat, lng))
    cache.set(key, result, REVERSE_TTL)
    return result


# ── autocomplete (type-ahead suggestions) ──

def _from_photon(feature):
    """Photon GeoJSON feature → the app's place dict (same shape as `_from_nominatim`)."""
    p = feature.get('properties') or {}
    coords = (feature.get('geometry') or {}).get('coordinates') or []
    if len(coords) != 2 or (p.get('countrycode') or '').upper() not in ('', 'IN'):
        return None
    lng, lat = float(coords[0]), float(coords[1])
    street = ' '.join(x for x in (p.get('housenumber'), p.get('street')) if x)
    area = ', '.join(dict.fromkeys(x for x in (street, p.get('locality'), p.get('district')) if x))
    name = p.get('name') or ''
    title = name or p.get('street') or p.get('locality') or p.get('district') or p.get('city') or ''
    city = p.get('city') or ''
    formatted = ', '.join(dict.fromkeys(
        x for x in (name, street, p.get('locality'), p.get('district'), city, p.get('state'), p.get('postcode')) if x
    ))
    osm_type = _PHOTON_OSM_TYPES.get(p.get('osm_type'), '')
    return {
        'title': title,
        'house': '',
        'area': area,
        'city': city,
        'district': p.get('county', ''),
        'state': p.get('state', ''),
        'pincode': _clean_pin(p.get('postcode')),
        'country': 'IN',
        'formatted': formatted,
        'latitude': lat,
        'longitude': lng,
        'place_id': f"osm:{osm_type}{p.get('osm_id', '')}" if osm_type else '',
        'precision': 'rooftop' if p.get('housenumber') else ('street' if p.get('street') else 'area'),
        'types': [t for t in (p.get('osm_key'), p.get('osm_value')) if t],
        'provider': 'osm',
    }


def _fill_city_from_pincode(places):
    """
    OSM often tags Indian localities without a city (only a mandal / tehsil). Borrow
    the city from the pincode lookup: cached for 30 days, and at most one uncached
    lookup per call so type-ahead stays fast.
    """
    budget = 1
    for place in places:
        pin = place.get('pincode')
        if place.get('city') or not pin:
            continue
        cached = cache.get(f'geo:pin:{pin}')
        if cached is None and budget > 0:
            budget -= 1
            try:
                cached = lookup_pincode(pin)
            except AddressError:
                cached = _MISS
        if cached and cached != _MISS:
            place['city'] = cached.get('city') or ''
            place['district'] = place.get('district') or cached.get('district') or ''
            place['state'] = place.get('state') or cached.get('state') or ''


def _suggestion_from_place(place, q, near):
    """Shared suggestion shape for OSM-backed providers (coordinates included up front)."""
    place['serviceable_country'] = in_service_country(place['latitude'], place['longitude'])
    if place['place_id']:
        cache.set(f"geo:place:{place['place_id']}", place, PLACE_TTL)
    title = place['title'] or place['area'] or place['city']
    rest = place['formatted']
    if rest.lower().startswith(title.lower()):
        rest = rest[len(title):].lstrip(', ')
    return {
        'place_id': place['place_id'],
        'title': title,
        'subtitle': rest,
        'matches': _word_matches(title, q),
        'distance_m': haversine_m(near, (place['latitude'], place['longitude'])) if near else None,
        'types': place['types'],
        # OSM already has the coordinates; the client can skip the details call.
        'place': place,
    }


def _photon_suggestions(q, near, limit):
    params = {'q': q, 'limit': limit + 4, 'lang': 'en', 'bbox': PHOTON_BBOX}
    if near:
        params.update(lat=near[0], lon=near[1])
    data = _http_get(f'{PHOTON}/api', params)
    places, seen = [], set()
    for feature in (data.get('features') if isinstance(data, dict) else None) or []:
        place = _from_photon(feature)
        if not place or not place['place_id'] or not place['title']:
            continue
        # The same stop / locality is often mapped as several nodes a few metres apart.
        sig = (place['title'].lower(), place['pincode'] or place['area'].lower())
        if sig in seen:
            continue
        seen.add(sig)
        places.append(place)
        if len(places) >= limit:
            break
    _fill_city_from_pincode(places)
    for place in places:
        place['formatted'] = place['formatted'] or ', '.join(x for x in (place['title'], place['city']) if x)
    return [_suggestion_from_place(p, q, near) for p in places]


def _osm_suggestions(q, near, limit):
    params = {'format': 'jsonv2', 'q': q, 'addressdetails': 1, 'countrycodes': 'in', 'limit': limit}
    if near:
        nlat, nlng = near
        d = 0.5  # ~55 km box: prefer, don't restrict, nearby matches
        params.update(viewbox=f'{nlng - d},{nlat + d},{nlng + d},{nlat - d}', bounded=0)
    out, seen = [], set()
    data = _http_get(f'{NOMINATIM}/search', params)
    for item in data if isinstance(data, list) else []:
        place = _from_nominatim(item)
        # OSM often has the same locality as a node, a way and a boundary.
        sig = (place['title'].lower(), place['formatted'].lower())
        if sig in seen:
            continue
        seen.add(sig)
        out.append(_suggestion_from_place(place, q, near))
    return out


def _open_map_suggestions(q, near, limit):
    """Photon, then Nominatim. Raises `geocoder_unavailable` only when both fail."""
    failed = 0
    for fetch in (_photon_suggestions, _osm_suggestions):
        try:
            results = fetch(q, near, limit)
        except AddressError:
            failed += 1
            continue
        if results:
            return results
    if failed == 2:
        raise _unavailable()
    return []


def autocomplete(query, near=None, session=None, limit=6):
    """
    Suggestions for a partly typed address. Each item: place_id, title, subtitle,
    matches (highlight spans in title), distance_m, types and, when the provider
    returns coordinates up front, `place` (else resolve with `place_details`).
    """
    q = _normalise_query(query)
    if len(q) < 2:
        return {'provider': None, 'results': []}
    limit = max(1, min(int(limit or 6), 8))
    near, bias = _near_key(near)
    google = _use_google()
    provider = 'google' if google else 'osm'
    if provider == 'osm' and len(q) < 3:
        return {'provider': provider, 'results': []}  # Nominatim is useless (and rate-limited) for 2 letters

    digest = hashlib.sha1(f'{provider}|{q.lower()}|{bias}|{limit}'.encode()).hexdigest()
    key = f'geo:ac:{digest}'
    hit = cache.get(key)
    if hit is not None:
        return {'provider': provider, 'results': hit}

    results = []
    if google:
        try:
            results = gmaps.autocomplete(q, session=session, near=near, limit=limit)
        except gmaps.GoogleMapsError as e:
            logger.info('Google autocomplete fell back to OSM (%s)', e.kind)
        if not results:
            # Google failed or had nothing: OSM often knows the locality anyway.
            provider = 'osm'
            if len(q) < 3:
                return {'provider': provider, 'results': []}
    if not results:
        results = _open_map_suggestions(q, near, limit)

    cache.set(key, results, SUGGEST_TTL if results else SUGGEST_MISS_TTL)
    return {'provider': provider, 'results': results}


def place_details(place_id, session=None):
    """Full structured address + coordinates for a suggestion's place_id."""
    place_id = (place_id or '').strip()
    if not place_id or len(place_id) > 320:
        raise AddressError('Unknown place.', 'invalid_place', field='place_id')
    key = f'geo:place:{place_id}'
    hit = cache.get(key)
    if hit:
        return hit

    if place_id.startswith('osm:'):
        m = re.fullmatch(r'osm:(node|way|relation)(\d+)', place_id)
        if not m:
            raise AddressError('Unknown place.', 'invalid_place', field='place_id')
        data = _http_get(f'{NOMINATIM}/lookup', {
            'format': 'jsonv2', 'addressdetails': 1, 'osm_ids': f'{m.group(1)[0].upper()}{m.group(2)}',
        })
        if not data:
            raise AddressError('That place is no longer available. Search again.', 'not_found', status=404)
        result = _from_nominatim(data[0])
    else:
        if not _google_key():
            raise AddressError('Unknown place.', 'invalid_place', field='place_id')
        gid = place_id[2:] if place_id.startswith('g:') else place_id
        try:
            result = gmaps.place_details(gid, session=session)
        except gmaps.GoogleMapsError as e:
            if e.kind in ('not_found', 'invalid'):
                raise AddressError('That place is no longer available. Search again.', 'not_found', status=404)
            raise _unavailable()

    result['serviceable_country'] = in_service_country(result['latitude'], result['longitude'])
    cache.set(key, result, PLACE_TTL)
    return result


# ── pincode lookup (typed pincode → city / district / state / centroid) ──

def lookup_pincode(pincode):
    pin = _clean_pin(pincode)
    if not pin:
        raise AddressError('Enter a valid 6-digit pincode.', 'invalid_pincode', field='pincode')
    key = f'geo:pin:{pin}'
    hit = cache.get(key)
    if hit == _MISS:
        raise AddressError('We couldn’t find that pincode. Check it once.', 'not_found', status=404)
    if hit:
        return hit

    result = None
    if _use_google():
        try:
            result = gmaps.geocode_pincode(pin)
        except gmaps.GoogleMapsError as e:
            if e.kind == 'not_found':
                cache.set(key, _MISS, PINCODE_MISS_TTL)
                raise AddressError('We couldn’t find that pincode. Check it once.', 'not_found', status=404)
            logger.info('Google pincode lookup fell back to OSM (%s)', e.kind)

    if result is None:
        data = _http_get(f'{NOMINATIM}/search', {
            'format': 'jsonv2', 'postalcode': pin, 'countrycodes': 'in', 'addressdetails': 1, 'limit': 1,
        })
        if not data:
            cache.set(key, _MISS, PINCODE_MISS_TTL)
            raise AddressError('We couldn’t find that pincode. Check it once.', 'not_found', status=404)
        result = _from_nominatim(data[0])
        result['pincode'] = pin

    payload = {k: result.get(k, '') for k in ('pincode', 'city', 'district', 'state', 'latitude', 'longitude', 'provider')}
    cache.set(key, payload, PINCODE_TTL)
    return payload


# ── legacy free-text search (kept for older app builds) ──

def search_places(query, near=None, limit=6):
    q = _normalise_query(query)
    if len(q) < 3:
        return []
    near, bias = _near_key(near, places=1)
    digest = hashlib.sha1(f'{q.lower()}|{bias}'.encode()).hexdigest()
    key = f'geo:search:{digest}'
    hit = cache.get(key)
    if hit is not None:
        return hit

    results = None
    if _use_google():
        try:
            results = []
            for s in gmaps.autocomplete(q, near=near, limit=min(limit, 3)):
                try:
                    results.append(place_details(s['place_id']))
                except AddressError:
                    continue
        except gmaps.GoogleMapsError as e:
            logger.info('Google search fell back to OSM (%s)', e.kind)
            results = None
    if not results:
        results = [s['place'] for s in _open_map_suggestions(q, near, limit)]

    cache.set(key, results, 60 * 60 if results else SUGGEST_MISS_TTL)
    return results
