"""
Lab matching: which centre(s) should run the patient's basket?

    1. Nearest lab that offers EVERY test / package          → SINGLE_LAB
    2. Otherwise the fewest labs that together cover it       → SPLIT
       (one booking per lab, linked by one group_ref, one checkout)
    3. Items no nearby lab offers are reported as `unavailable`
       and the plan covers the rest (complete = False)          → patient decides
    4. Nothing offered anywhere nearby                         → NONE

"Nearby" = ACTIVE centres in the patient's city / pincode, plus (when the patient's
coordinates are known) any centre within LAB_MATCH_RADIUS_KM. Home collection also
requires the centre to collect at the patient's pincode. "Nearest" is the haversine
distance when both pins are known; centres without coordinates rank after them,
same-pincode first.

Every price in a plan comes from calculate_booking_pricing(): the plan never shows a
number the checkout won't charge.
"""
import math
import re
from dataclasses import dataclass, field
from decimal import Decimal
from itertools import combinations

from django.conf import settings
from django.db.models import Q

from . import menu

ITEM_KINDS = (('test', 'TEST'), ('package', 'PACKAGE'))

SINGLE_LAB = 'SINGLE_LAB'
SPLIT = 'SPLIT'
NONE = 'NONE'


class MatchError(Exception):
    def __init__(self, message, code='invalid'):
        super().__init__(message)
        self.message = message
        self.code = code


def _setting(name, default):
    return getattr(settings, name, default)


def max_labs_per_order():
    return max(1, int(_setting('BOOKING_MAX_LABS_PER_ORDER', 3)))


# ─────────────────────────── geometry ───────────────────────────

def haversine_km(lat1, lng1, lat2, lng2):
    if None in (lat1, lng1, lat2, lng2):
        return None
    lat1, lng1, lat2, lng2 = (math.radians(float(v)) for v in (lat1, lng1, lat2, lng2))
    a = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2
    return 6371.0 * 2 * math.asin(min(1.0, math.sqrt(a)))


def _coord(value):
    if value in (None, ''):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _bbox(lat, lng, km):
    """Cheap DB pre-filter for a radius search (exact distance is checked afterwards)."""
    dlat = km / 111.0
    dlng = km / max(1e-6, 111.0 * math.cos(math.radians(lat)))
    return Q(latitude__gte=lat - dlat, latitude__lte=lat + dlat, longitude__gte=lng - dlng, longitude__lte=lng + dlng)


# ─────────────────────────── data ───────────────────────────

@dataclass
class Candidate:
    partner: object
    distance_km: float = None
    rank: int = 0
    offers: dict = field(default_factory=dict)      # item key → Offer (offered only)

    @property
    def covers(self):
        return set(self.offers)


def _item_key(kind, pk):
    return f'{kind}:{pk}'


def _load_items(test_ids, package_ids):
    from diagnostics.models import DiagnosticTest, HealthPackage
    wanted = {
        'test': list(dict.fromkeys(int(i) for i in (test_ids or []))),
        'package': list(dict.fromkeys(int(i) for i in (package_ids or []))),
    }
    if not wanted['test'] and not wanted['package']:
        raise MatchError('Select at least one test or package.', code='items_required')
    items = {}
    for kind, Model in (('test', DiagnosticTest), ('package', HealthPackage)):
        if not wanted[kind]:
            continue
        found = Model.objects.in_bulk(wanted[kind])
        missing = [i for i in wanted[kind] if i not in found]
        if missing:
            raise MatchError(f"Some selected {kind}s no longer exist. Please refresh and try again.", code='item_not_found')
        for pk in wanted[kind]:                   # keep the patient's order
            items[_item_key(kind, pk)] = (kind, found[pk])
    return items


def _item_public(key, kind, item):
    return {
        'key': key,
        'item_type': dict(ITEM_KINDS)[kind],
        'id': item.pk,
        'name': item.name,
        'code': item.code,
    }


def candidate_partners(service_mode, city='', pincode='', lat=None, lng=None):
    """ACTIVE centres the patient could use, before looking at menus."""
    from .models import DiagnosticPartner, PartnerServiceArea
    pin = re.sub(r'\D', '', str(pincode or ''))[:6]
    radius = float(_setting('LAB_MATCH_RADIUS_KM', 25))

    pool = {p.pk: p for p in menu.active_partners(city=city, pincode=pin)} if (city or pin) else {}
    if lat is not None and lng is not None:
        near = DiagnosticPartner.objects.filter(status='ACTIVE').exclude(latitude=None).exclude(longitude=None).filter(
            _bbox(lat, lng, radius))
        for p in near:
            pool.setdefault(p.pk, p)

    partners = list(pool.values())
    if service_mode == 'HOME_COLLECTION':
        partners = [p for p in partners if p.offers_home_collection]
        if len(pin) == 6:
            serving = set(PartnerServiceArea.objects.filter(
                partner__in=[p.pk for p in partners], pincode=pin, is_active=True,
            ).values_list('partner_id', flat=True))
            partners = [p for p in partners if p.pk in serving]
    return partners, pin


def rank_by_distance(partners, lat=None, lng=None, pincode='', max_km=None):
    """[Candidate] nearest first. Known distances first, then same pincode, then name."""
    out = []
    for p in partners:
        d = haversine_km(lat, lng, p.latitude, p.longitude)
        if d is not None and max_km is not None and d > max_km:
            continue
        out.append(Candidate(partner=p, distance_km=round(d, 2) if d is not None else None))
    out.sort(key=lambda c: (
        c.distance_km is None,
        c.distance_km or 0,
        0 if pincode and c.partner.pincode == pincode else 1,
        c.partner.centre_name.lower(),
        c.partner.pk,
    ))
    for i, c in enumerate(out):
        c.rank = i
    return out


def attach_offers(candidates, items):
    """Fill candidate.offers with what each centre sells from the basket. One query per kind."""
    from .menu import _model, resolve
    by_pid = {c.partner.pk: c for c in candidates}
    if not by_pid:
        return
    for kind, _label in ITEM_KINDS:
        kind_items = {item.pk: (key, item) for key, (k, item) in items.items() if k == kind}
        if not kind_items:
            continue
        rows = {}
        for r in _model(kind).objects.filter(partner_id__in=list(by_pid), **{f'{kind}_id__in': list(kind_items)}):
            rows[(r.partner_id, getattr(r, f'{kind}_id'))] = r
        for pid, cand in by_pid.items():
            for iid, (key, item) in kind_items.items():
                row = rows.get((pid, iid))
                if row is not None:
                    row.partner = cand.partner          # avoid a query in offering_code
                o = resolve(cand.partner, kind, item, row)
                if o.offered:
                    cand.offers[key] = o


# ─────────────────────────── choosing labs ───────────────────────────

def _basket_price(cand, keys):
    return sum((cand.offers[k].price for k in keys), Decimal('0'))


def _assign(combo, keys):
    """
    Give every item to one lab of the combo: the lab that covers the most of the
    basket (fewer, fuller visits), then the nearer one, then the cheaper one.
    """
    reach = {c.partner.pk: len(c.covers & keys) for c in combo}
    legs = {c.partner.pk: [] for c in combo}
    for key in keys:
        owners = [c for c in combo if key in c.offers]
        best = min(owners, key=lambda c: (-reach[c.partner.pk], c.rank, c.offers[key].price))
        legs[best.partner.pk].append(key)
    return [(c, legs[c.partner.pk]) for c in combo if legs[c.partner.pk]]


def best_split(candidates, keys, max_labs, pool_size=12):
    """
    Fewest labs that together cover `keys` (exact search over the nearest
    `pool_size` useful labs, up to `max_labs`), tie-broken by closeness (sum of
    distance ranks) then price. Falls back to a greedy cover when no combination
    within max_labs exists. Returns [(Candidate, [keys])] or None.
    """
    useful = [c for c in candidates if c.covers & keys][:pool_size]
    for size in range(2, max_labs + 1):
        best, best_score = None, None
        for combo in combinations(useful, size):
            if not keys <= set().union(*(c.covers for c in combo)):
                continue
            legs = _assign(combo, keys)
            if len(legs) < size:
                continue                     # a smaller combo would have been found already
            score = (sum(c.rank for c, _ in legs), sum(_basket_price(c, ks) for c, ks in legs))
            if best_score is None or score < best_score:
                best, best_score = legs, score
        if best:
            return best

    # Greedy fallback over ALL labs (the exact search only saw the nearest `pool_size`):
    # repeatedly take the lab adding the most uncovered items, nearest first.
    remaining, chosen = set(keys), []
    pool = [c for c in candidates if c.covers & keys]
    while remaining:
        pick = max(pool, key=lambda c: (len(c.covers & remaining), -c.rank), default=None)
        if pick is None or not (pick.covers & remaining) or len(chosen) >= max_labs:
            return None
        chosen.append(pick)
        remaining -= pick.covers
        pool.remove(pick)
    return _assign(chosen, keys)


# ─────────────────────────── pricing & payload ───────────────────────────

def partner_public(cand):
    p = cand.partner
    return {
        'id': p.pk,
        'name': p.centre_name,
        'code': p.code,
        'address': p.address_line,
        'city': p.city,
        'state': p.state,
        'pincode': p.pincode,
        'latitude': float(p.latitude) if p.latitude is not None else None,
        'longitude': float(p.longitude) if p.longitude is not None else None,
        'distance_km': cand.distance_km,
        'offers_home_collection': p.offers_home_collection,
        'home_collection_fee': float(p.home_collection_fee or 0),
        'accepts_pay_at_collection': p.accepts_pay_at_collection,
        'contact_phone': p.contact_phone,
    }


def _ids(keys, kind):
    return [int(k.split(':', 1)[1]) for k in keys if k.startswith(f'{kind}:')]


def _price_leg(cand, keys, service_mode, pincode, patient_count):
    from bookings.services import calculate_booking_pricing, public_pricing
    pricing, error = calculate_booking_pricing(
        partner=cand.partner, test_ids=_ids(keys, 'test'), package_ids=_ids(keys, 'package'),
        service_mode=service_mode, pincode=pincode or None, patient_count=patient_count,
    )
    if error:
        raise MatchError(error, code='pricing_error')
    return public_pricing(pricing)


def _leg_payload(cand, keys, items, estimate):
    return {
        'partner': partner_public(cand),
        'item_keys': keys,
        'items': [_item_public(k, *items[k]) for k in keys],
        'test_ids': _ids(keys, 'test'),
        'package_ids': _ids(keys, 'package'),
        'estimate': estimate,
    }


def _money(v):
    return float(Decimal(str(v)).quantize(Decimal('0.01')))


def _totals(legs):
    def s(field_name):
        return _money(sum(Decimal(str(leg['estimate'][field_name])) for leg in legs))
    return {
        'subtotal_amount': s('subtotal_amount'),
        'home_collection_fee': s('home_collection_fee'),
        'total_amount': s('total_amount'),
        'advance_amount_due_30_percent': s('advance_amount_due_30_percent'),
        'balance_amount_due_70_percent': s('balance_amount_due_70_percent'),
        'mrp_total': s('mrp_total'),
        'savings_amount': s('savings_amount'),
    }


def _pay_later(legs, user):
    """Pay at collection for the whole order only if every lab allows it for its share."""
    from bookings.services import pay_at_collection_eligibility
    from .models import DiagnosticPartner
    partners = DiagnosticPartner.objects.in_bulk([leg['partner']['id'] for leg in legs])
    for leg in legs:
        ok, reason = pay_at_collection_eligibility(partners[leg['partner']['id']], leg['estimate']['total_amount'], user)
        if not ok:
            if len(legs) > 1:
                reason = f"{leg['partner']['name']}: {reason}"
            return {'available': False, 'reason': reason}
    return {'available': True, 'reason': ''}


def _message(strategy, legs, unavailable, service_mode):
    if strategy == NONE:
        where = 'collect at your pincode' if service_mode == 'HOME_COLLECTION' else 'are near you'
        return f"None of the labs that {where} offer the selected tests yet."
    head = legs[0]['partner']
    if strategy == SINGLE_LAB:
        dist = f" ({head['distance_km']:.1f} km away)" if head['distance_km'] is not None else ''
        msg = f"{head['name']}{dist} offers {'everything you selected' if not unavailable else 'all the available tests'}."
    else:
        msg = (f"No single lab nearby offers every test, so your order is split across {len(legs)} labs. "
               "You pay once; each lab confirms, collects and reports its own tests.")
    if unavailable:
        names = ', '.join(u['name'] for u in unavailable[:3]) + (f' and {len(unavailable) - 3} more' if len(unavailable) > 3 else '')
        msg += f" {names} {'is' if len(unavailable) == 1 else 'are'} not offered by any lab nearby."
    return msg


def plan_labs(test_ids=(), package_ids=(), service_mode='HOME_COLLECTION', city='', pincode='',
              latitude=None, longitude=None, patient_count=1, max_labs=None, user=None, alternatives=5):
    """Build the lab plan for a basket. Raises MatchError for bad input."""
    if service_mode not in ('HOME_COLLECTION', 'CENTRE_VISIT'):
        raise MatchError("Invalid service mode. Choose 'HOME_COLLECTION' or 'CENTRE_VISIT'.", code='invalid_service_mode')
    lat, lng = _coord(latitude), _coord(longitude)
    if lat is not None and not (-90 <= lat <= 90) or lng is not None and not (-180 <= lng <= 180):
        lat = lng = None
    if not (city or '').strip() and not (pincode or '').strip() and lat is None:
        raise MatchError('Share your location, city or pincode to find labs near you.', code='location_required')
    limit = max_labs_per_order()
    max_labs = max(1, min(int(max_labs or limit), limit))

    items = _load_items(test_ids, package_ids)
    partners, pin = candidate_partners(service_mode, city, pincode, lat, lng)
    if service_mode == 'HOME_COLLECTION' and len(pin) != 6:
        raise MatchError('Enter a valid 6-digit pincode for home collection.', code='pincode_required')
    max_km = None if service_mode == 'HOME_COLLECTION' else _setting('LAB_MATCH_MAX_CENTRE_KM', None)
    candidates = rank_by_distance(partners, lat, lng, pin, max_km=max_km)
    attach_offers(candidates, items)

    requested = set(items)
    covered = set().union(*(c.covers for c in candidates)) if candidates else set()
    unavailable = [_item_public(k, *items[k]) for k in items if k not in covered]
    keys = requested & covered

    base = {
        'service_mode': service_mode,
        'patient_count': patient_count,
        'max_labs': max_labs,
        'requested': [_item_public(k, *v) for k, v in items.items()],
        'unavailable': unavailable,
        'complete': not unavailable,
        'labs_checked': len(candidates),
        'used_location': lat is not None,
    }
    if not keys:
        return {**base, 'strategy': NONE, 'complete': False, 'plan': None, 'alternatives': [],
                'message': _message(NONE, [], unavailable, service_mode)}

    ordered = [k for k in items if k in keys]
    full = [c for c in candidates if keys <= c.covers]
    if full:
        strategy = SINGLE_LAB
        chosen = [(full[0], ordered)]
        others = full[1:1 + alternatives]
    else:
        strategy = SPLIT
        chosen = best_split(candidates, keys, max_labs)
        others = []
        if not chosen:
            return {**base, 'strategy': NONE, 'complete': False, 'plan': None, 'alternatives': [],
                    'message': f"Your tests need more than {max_labs} labs. Remove a few tests or book them separately."}
        chosen = [(c, [k for k in ordered if k in ks]) for c, ks in sorted(chosen, key=lambda x: x[0].rank)]

    legs = [_leg_payload(c, ks, items, _price_leg(c, ks, service_mode, pin, patient_count)) for c, ks in chosen]
    alt = []
    for c in others:
        est = _price_leg(c, ordered, service_mode, pin, patient_count)
        alt.append({'partner': partner_public(c), 'total_amount': est['total_amount'],
                    'advance_amount_due_30_percent': est['advance_amount_due_30_percent'],
                    'home_collection_fee': est['home_collection_fee']})

    totals = _totals(legs)
    all_prices = [totals['total_amount']] + [a['total_amount'] for a in alt]
    for a in alt:
        a['is_cheapest'] = a['total_amount'] == min(all_prices) and a['total_amount'] < totals['total_amount']
    return {
        **base,
        'strategy': strategy,
        'message': _message(strategy, legs, unavailable, service_mode),
        'plan': {
            'lab_count': len(legs),
            'legs': legs,
            'totals': totals,
            'pay_at_collection': _pay_later(legs, user),
        },
        'alternatives': alt,
    }
