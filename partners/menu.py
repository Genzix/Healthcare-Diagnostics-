"""
Partner menus: which tests / packages a centre sells, under which code, at which prices.

Three prices per item, each resolved "partner override → catalogue default":

    mrp            actual price, shown struck-through to the patient
    price          discounted price the patient pays
    partner_price  what the partner earns (shown to the partner, never to patients)

Catalogue defaults
    test     mrp = test.mrp          price = test.base_price   payout = test.lab_price
    package  mrp = pkg.market_price  price = pkg.price         payout = —
    payout fallback (both): partner.payout_percent % of the resolved price

Whether an item is offered
    a menu row exists → row.is_available and not row.partner_paused
    no row            → partner.menu_mode == FULL
    and always        → the catalogue item itself is available

Invariant enforced on every write:  0 ≤ partner_price ≤ price ≤ mrp, price ≥ 1.
"""
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.db import IntegrityError, transaction

KINDS = ('test', 'package')
PRICE_FIELDS = ('mrp', 'price', 'partner_price')
MAX_PRICE = Decimal('1000000')
CODE_RE = re.compile(r'^[A-Z0-9][A-Z0-9._/-]{0,79}$')
PARTNER_CODE_RE = re.compile(r'^[A-Z0-9][A-Z0-9-]{1,19}$')


class MenuError(Exception):
    def __init__(self, message, status=400, errors=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.errors = errors or []


# ─────────────────────────── codes ───────────────────────────

def _tokens(text):
    return re.findall(r'[A-Z0-9]+', (text or '').upper())


def partner_code_base(centre_name, city=''):
    """'1MinDoc Diagnostics', 'Hyderabad' → '1MD-HYD'; 'Vijaya' → 'VIJA-HYD'."""
    words = [w for w in _tokens(centre_name) if w not in {'THE', 'AND', 'OF'}] or ['P']
    if len(words) == 1:
        head = words[0][:4]
    else:
        head = ''.join(w[0] for w in words[:4])
        if len(head) < 3:
            head = (words[0][:3] + ''.join(w[0] for w in words[1:]))[:4]
    city_part = ''.join(_tokens(city))[:3]
    return f"{head}-{city_part}" if city_part else head


def generate_partner_code(centre_name, city='', exclude_pk=None):
    from .models import DiagnosticPartner
    base = partner_code_base(centre_name, city)[:16]
    taken = set(
        DiagnosticPartner.objects.filter(code__startswith=base)
        .exclude(pk=exclude_pk).values_list('code', flat=True)
    )
    if base not in taken:
        return base
    n = 2
    while f"{base}{n}" in taken:
        n += 1
    return f"{base}{n}"


def offering_code(partner, item):
    prefix = partner.code or f"P{partner.pk}"
    return f"{prefix}-{(item.code or item.pk)}".upper()[:80]


def normalize_code(value):
    return re.sub(r'\s+', '-', str(value or '').strip().upper())


# ─────────────────────────── money ───────────────────────────

def money(value, field_name='value', allow_none=True):
    """Parse a price: None/'' → None (inherit). Rejects negatives, NaN and absurd values."""
    if value is None or (isinstance(value, str) and not value.strip()):
        if allow_none:
            return None
        raise MenuError(f"{field_name} is required.")
    if isinstance(value, bool):
        raise MenuError(f"{field_name} must be a number.")
    try:
        d = Decimal(str(value).replace(',', '').replace('₹', '').strip())
    except (InvalidOperation, ValueError):
        raise MenuError(f"{field_name} must be a number.")
    if not d.is_finite() or d < 0:
        raise MenuError(f"{field_name} cannot be negative.")
    if d > MAX_PRICE:
        raise MenuError(f"{field_name} is too large.")
    return d.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def round_price(value, step):
    """Round to a friendly price. step: None/0 (paise), 1, 5, 10, 50, 100, or 'x9' (…99 → 499, 1299)."""
    if value is None:
        return None
    if step in (None, '', 0, '0', 'none'):
        return value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    if step == 'x9':
        whole = int(value.quantize(Decimal('1'), rounding=ROUND_HALF_UP))
        if whole < 10:
            return Decimal(max(whole, 1))
        return Decimal(int(round((whole + 1) / 10.0)) * 10 - 1)
    s = Decimal(str(step))
    return ((value / s).quantize(Decimal('1'), rounding=ROUND_HALF_UP) * s).quantize(Decimal('0.01'))


def pct(part, whole):
    if part is None or not whole:
        return None
    return float(((part / whole) * 100).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP))


# ─────────────────────────── resolution ───────────────────────────

def _model(kind):
    from .models import PartnerTestPricing, PartnerPackagePricing
    return PartnerTestPricing if kind == 'test' else PartnerPackagePricing


def _catalogue(kind):
    from diagnostics.models import DiagnosticTest, HealthPackage
    return DiagnosticTest if kind == 'test' else HealthPackage


def catalogue_defaults(kind, item, partner=None):
    """Catalogue mrp / price / partner_price for an item (partner_price may fall back to payout %)."""
    if kind == 'test':
        price, mrp, payout = item.base_price, item.mrp, item.lab_price
    else:
        price, mrp, payout = item.price, item.market_price, None
    return {
        'mrp': mrp if mrp is not None and mrp >= price else None,
        'price': price,
        'partner_price': payout,
    }


@dataclass
class Offer:
    kind: str
    item: object
    row: object = None
    offered: bool = False
    code: str = ''
    mrp: Decimal = None
    price: Decimal = None
    partner_price: Decimal = None
    sources: dict = field(default_factory=dict)   # field → 'custom' | 'catalogue' | 'percent' | 'none'
    defaults: dict = field(default_factory=dict)

    @property
    def margin(self):
        if self.price is None or self.partner_price is None:
            return None
        return self.price - self.partner_price

    def public(self):
        """Patient-safe view: no payout."""
        return {
            'kind': self.kind,
            'id': self.item.pk,
            'code': self.code,
            'mrp': _f(self.mrp),
            'price': _f(self.price),
            'discount_percent': discount_percent(self.mrp, self.price),
        }


def _f(d):
    return float(d) if d is not None else None


def discount_percent(mrp, price):
    if mrp is None or price is None or mrp <= 0 or mrp <= price:
        return 0
    return int(((mrp - price) / mrp * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))


def resolve(partner, kind, item, row=None):
    d = catalogue_defaults(kind, item, partner)
    o = Offer(kind=kind, item=item, row=row, defaults=d)

    if row is not None:
        o.offered = bool(row.is_available and not row.partner_paused)
    else:
        o.offered = partner.menu_mode == partner.MENU_FULL
    o.offered = o.offered and bool(item.is_available)
    o.code = (row.code if row is not None and row.code else offering_code(partner, item))

    for f in ('price', 'mrp'):
        v = getattr(row, f, None) if row is not None else None
        setattr(o, f, v if v is not None else d[f])
        o.sources[f] = 'custom' if v is not None else ('catalogue' if d[f] is not None else 'none')

    if o.mrp is not None and o.price is not None and o.mrp < o.price:
        # A catalogue MRP below a custom price would show a fake "negative discount".
        o.mrp = None if o.sources['mrp'] == 'catalogue' else o.mrp
        if o.mrp is None:
            o.sources['mrp'] = 'none'

    explicit = row.partner_price if row is not None else None
    if explicit is not None:
        o.partner_price, o.sources['partner_price'] = explicit, 'custom'
    elif d['partner_price'] is not None:
        o.partner_price, o.sources['partner_price'] = d['partner_price'], 'catalogue'
    elif partner.payout_percent is not None and o.price is not None:
        o.partner_price = (o.price * partner.payout_percent / 100).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        o.sources['partner_price'] = 'percent'
    else:
        o.sources['partner_price'] = 'none'
    return o


def offers_for(partner, kind, ids=None, items=None):
    """{item_id: Offer} for the given catalogue ids (or item objects), offered or not."""
    if items is None:
        items = list(_catalogue(kind).objects.filter(pk__in=ids)) if ids is not None else []
    fk = f'{kind}_id'
    rows = {getattr(r, fk): r for r in _model(kind).objects.filter(partner=partner, **{f'{kind}__in': [i.pk for i in items]})}
    return {i.pk: resolve(partner, kind, i, rows.get(i.pk)) for i in items}


def active_partners(city='', pincode=''):
    """ACTIVE centres, optionally only those in a city or serving a pincode (centre or home collection)."""
    from django.db.models import Q
    from .cities import filter_by_city, tidy_city
    from .models import DiagnosticPartner
    qs = DiagnosticPartner.objects.filter(status='ACTIVE')
    city = tidy_city(city)
    pin = re.sub(r'\D', '', str(pincode or ''))[:6]
    if pin:
        near = Q(pincode=pin) | Q(service_areas__pincode=pin, service_areas__is_active=True)
        if city:
            near |= Q(pk__in=filter_by_city(qs, city).values('pk'))
        qs = qs.filter(near).distinct()
    elif city:
        qs = filter_by_city(qs, city)
    return list(qs)


def availability(kind, items, partners):
    """
    Patient view of each catalogue item across many centres: one entry per item, however
    many labs sell it under however many codes.

        {item_id: {'labs': 3, 'price_from': 350.0, 'price_to': 480.0, 'mrp': 600.0,
                   'discount_percent': 42}}

    Prices come from resolve(), the same rule booking uses, so the list never shows a
    price the checkout won't honour. Queries: one, whatever the number of items/partners.
    """
    items = list(items)
    partners = {p.pk: p for p in partners}
    rows = {}
    if items and partners:
        for r in _model(kind).objects.filter(partner_id__in=partners, **{f'{kind}_id__in': [i.pk for i in items]}):
            rows.setdefault(getattr(r, f'{kind}_id'), {})[r.partner_id] = r
    full = [p for p in partners.values() if p.menu_mode == p.MENU_FULL]

    out = {}
    for item in items:
        item_rows = rows.get(item.pk, {})
        offers = [o for o in (resolve(partners[pid], kind, item, r) for pid, r in item_rows.items()) if o.offered]
        plain = [p for p in full if p.pk not in item_rows]
        if plain:
            o = resolve(plain[0], kind, item)       # every no-override FULL centre sells on catalogue terms
            if o.offered:
                offers.extend([o] * len(plain))
        if not offers:
            out[item.pk] = {'labs': 0, 'price_from': None, 'price_to': None, 'mrp': None, 'discount_percent': 0}
            continue
        best = min(offers, key=lambda o: (o.price, -(o.mrp or 0)))
        out[item.pk] = {
            'labs': len(offers),
            'price_from': _f(best.price),
            'price_to': _f(max(o.price for o in offers)),
            'mrp': _f(best.mrp),
            'discount_percent': discount_percent(best.mrp, best.price),
        }
    return out


def partners_offering(partners, test_ids=(), package_ids=()):
    """Subset of `partners` (ids) that offer every requested item. One query per kind."""
    from .models import DiagnosticPartner
    test_ids, package_ids = set(map(int, test_ids)), set(map(int, package_ids))
    partners = list(partners)
    if not partners or not (test_ids or package_ids):
        return partners
    ok = {p.pk: True for p in partners}
    for kind, wanted in (('test', test_ids), ('package', package_ids)):
        if not wanted:
            continue
        live = set(_catalogue(kind).objects.filter(pk__in=wanted, is_available=True).values_list('pk', flat=True))
        if live != wanted:
            return []  # something requested isn't sold anywhere
        rows = {}
        for pid, iid, avail, paused in _model(kind).objects.filter(
            partner__in=[p.pk for p in partners], **{f'{kind}__in': wanted}
        ).values_list('partner_id', f'{kind}_id', 'is_available', 'partner_paused'):
            rows[(pid, iid)] = avail and not paused
        for p in partners:
            for iid in wanted:
                state = rows.get((p.pk, iid))
                if state is None:
                    state = p.menu_mode == DiagnosticPartner.MENU_FULL
                if not state:
                    ok[p.pk] = False
                    break
    return [p for p in partners if ok[p.pk]]


# ─────────────────────────── validation ───────────────────────────

def check_prices(mrp, price, partner_price):
    """Return a list of human errors for the resolved triple."""
    errors = []
    if price is None:
        errors.append('Patient price is required.')
        return errors
    if price < 1:
        errors.append('Patient price must be at least ₹1.')
    if mrp is not None and mrp < price:
        errors.append(f'MRP ₹{mrp:,.0f} is below the patient price ₹{price:,.0f}.')
    if partner_price is not None and partner_price > price:
        errors.append(f'Partner price ₹{partner_price:,.0f} is above the patient price ₹{price:,.0f} — you would lose money.')
    return errors


# ─────────────────────────── serialization ───────────────────────────

def admin_row(o):
    item, row = o.item, o.row
    category = getattr(item, 'category', None)
    return {
        'kind': o.kind,
        'id': item.pk,
        'item_code': item.code,
        'name': item.name,
        'category': getattr(category, 'name', None) if o.kind == 'test' else 'Package',
        'category_id': getattr(item, 'category_id', None),
        'catalogue_available': bool(item.is_available),
        'on_menu': bool(row is not None and row.is_available),
        'has_row': row is not None,
        'partner_paused': bool(row is not None and row.partner_paused),
        'offered': o.offered,
        'code': o.code,
        'custom_code': bool(row is not None and row.code and row.code != offering_code(row.partner, item)),
        'mrp': _f(o.mrp),
        'price': _f(o.price),
        'partner_price': _f(o.partner_price),
        'overrides': {f: _f(getattr(row, f, None)) if row is not None else None for f in PRICE_FIELDS},
        'defaults': {f: _f(v) for f, v in o.defaults.items()},
        'sources': o.sources,
        'margin': _f(o.margin),
        'margin_percent': pct(o.margin, o.price),
        'discount_percent': discount_percent(o.mrp, o.price),
        'warnings': check_prices(o.mrp, o.price, o.partner_price) + (
            ['No partner price set — payout unknown.'] if o.partner_price is None else []
        ),
        'updated_at': row.updated_at.isoformat() if row is not None and row.updated_at else None,
    }


def partner_row(o):
    """What the partner sees for one of their items: patient prices + what they earn."""
    return {
        'kind': o.kind,
        'id': o.item.pk,
        'item_code': o.item.code,
        'code': o.code,
        'name': o.item.name,
        'category': getattr(getattr(o.item, 'category', None), 'name', None) if o.kind == 'test' else 'Package',
        'mrp': _f(o.mrp),
        'price': _f(o.price),
        'you_earn': _f(o.partner_price),
        'discount_percent': discount_percent(o.mrp, o.price),
        'paused': bool(o.row is not None and o.row.partner_paused),
        'live': o.offered,
    }


def menu_items(partner, kind, only_menu=False):
    """All catalogue items of `kind` resolved for this partner (admin listing)."""
    Model = _catalogue(kind)
    qs = Model.objects.all().order_by('name')
    if kind == 'test':
        qs = qs.select_related('category')
    items = list(qs)
    rows = {getattr(r, f'{kind}_id'): r for r in _model(kind).objects.filter(partner=partner)}
    for r in rows.values():
        r.partner = partner  # avoid N+1 in offering_code
    offers = [resolve(partner, kind, i, rows.get(i.pk)) for i in items]
    if only_menu:
        offers = [o for o in offers if o.offered or (o.row is not None and o.row.is_available)]
    return offers


def menu_summary(partner):
    out = {}
    for kind in KINDS:
        offers = menu_items(partner, kind)
        live = [o for o in offers if o.offered]
        out[kind] = {
            'catalogue': len(offers),
            'offered': len(live),
            'custom_priced': sum(1 for o in offers if o.row is not None and o.row.is_available and any(
                getattr(o.row, f) is not None for f in PRICE_FIELDS)),
            'paused': sum(1 for o in offers if o.row is not None and o.row.partner_paused),
            'missing_payout': sum(1 for o in live if o.partner_price is None),
            'loss_making': sum(1 for o in live if o.margin is not None and o.margin < 0),
        }
    return out


# ─────────────────────────── writes ───────────────────────────

def _ids(value, name='ids'):
    if not isinstance(value, (list, tuple)):
        raise MenuError(f'{name} must be a list.')
    try:
        ids = list(dict.fromkeys(int(v) for v in value))
    except (TypeError, ValueError):
        raise MenuError(f'{name} must contain numeric ids.')
    if len(ids) > 5000:
        raise MenuError('Too many items in one request (max 5000).')
    return ids


def _load(partner, kind, ids):
    items = {i.pk: i for i in _catalogue(kind).objects.filter(pk__in=ids)}
    missing = [i for i in ids if i not in items]
    if missing:
        raise MenuError(f"Unknown {kind} id(s): {', '.join(map(str, missing[:10]))}.", status=404)
    rows = {getattr(r, f'{kind}_id'): r for r in _model(kind).objects.select_for_update().filter(
        partner=partner, **{f'{kind}__in': ids})}
    return items, rows


def _new_row(partner, kind, item):
    # A price edit on an item not yet on the menu must not silently add it to a CUSTOM menu.
    row = _model(kind)(partner=partner, is_available=partner.menu_mode == partner.MENU_FULL, **{kind: item})
    row.code = offering_code(partner, item)
    return row


def _save_rows(kind, new, changed, fields):
    Model = _model(kind)
    try:
        if new:
            Model.objects.bulk_create(new)
        if changed:
            Model.objects.bulk_update(changed, list(fields) + ['updated_at'])
    except IntegrityError:
        raise MenuError('Another change to this menu happened at the same time, or a code is already used. Reload and try again.', status=409)


def set_on_menu(partner, kind, ids, on=True):
    """Add (on=True) or remove (on=False) items. Removing keeps the row & prices for later."""
    from django.utils import timezone
    ids = _ids(ids)
    with transaction.atomic():
        items, rows = _load(partner, kind, ids)
        new, changed = [], []
        for iid in ids:
            row = rows.get(iid)
            if row is None:
                if not on and partner.menu_mode == partner.MENU_CUSTOM:
                    continue  # not on a custom menu anyway
                row = _new_row(partner, kind, items[iid])
                row.is_available = on
                new.append(row)
            elif row.is_available != on:
                row.is_available = on
                row.updated_at = timezone.now()
                changed.append(row)
        _save_rows(kind, new, changed, ['is_available'])
    return {'added' if on else 'removed': len(new) + len(changed), 'unchanged': len(ids) - len(new) - len(changed)}


def reset(partner, kind, ids):
    """Drop rows entirely: prices & code go back to the catalogue (and off a CUSTOM menu)."""
    ids = _ids(ids)
    n, _ = _model(kind).objects.filter(partner=partner, **{f'{kind}__in': ids}).delete()
    return {'reset': n}


def _apply_patch(partner, kind, item, row, patch):
    """Apply {mrp, price, partner_price, code} (None = inherit) to a row, validate the resolved triple."""
    for f in PRICE_FIELDS:
        if f in patch:
            setattr(row, f, money(patch[f], f.replace('_', ' ')))
    if 'code' in patch:
        code = normalize_code(patch['code'])
        if code and not CODE_RE.match(code):
            raise MenuError('Code may use letters, numbers and . _ / - (max 80).')
        row.code = code or offering_code(partner, item)
    o = resolve(partner, kind, item, row)
    # resolve() hides a catalogue MRP that sits below a custom price; on an explicit edit, say so instead.
    mrp = row.mrp if row.mrp is not None else o.defaults['mrp']
    errs = check_prices(mrp, o.price, o.partner_price)
    if errs:
        raise MenuError(' '.join(errs))
    return o


def update(partner, kind, patches, dry_run=False):
    """
    patches: [{id, mrp?, price?, partner_price?, code?, on_menu?}]
    A present key with null resets that field to the catalogue; an absent key is left alone.
    All-or-nothing: any invalid row rejects the whole request with per-row errors.
    """
    from django.utils import timezone
    if not isinstance(patches, list) or not patches:
        raise MenuError('items must be a non-empty list.')
    ids = _ids([p.get('id') if isinstance(p, dict) else None for p in patches], 'items')
    with transaction.atomic():
        items, rows = _load(partner, kind, ids)
        new, changed, errors, result, codes = [], [], [], [], {}
        for p in patches:
            iid = int(p['id'])
            item = items[iid]
            row = rows.get(iid)
            is_new = row is None
            if is_new:
                row = _new_row(partner, kind, item)
                rows[iid] = row
            try:
                if 'on_menu' in p:
                    row.is_available = bool(p['on_menu'])
                o = _apply_patch(partner, kind, item, row, p)
            except MenuError as e:
                errors.append({'id': iid, 'name': item.name, 'error': e.message})
                continue
            codes.setdefault(row.code, []).append(iid)
            row.updated_at = timezone.now()
            (new if is_new else changed).append(row)
            result.append(admin_row(o))
        # code clashes: within the request and with the partner's other rows
        for code, owners in codes.items():
            if len(owners) > 1:
                errors.append({'id': owners[1], 'name': items[owners[1]].name, 'error': f'Code {code} is used twice in this change.'})
        clash = set(_model(kind).objects.filter(partner=partner, code__in=list(codes)).exclude(
            **{f'{kind}__in': ids}).values_list('code', flat=True))
        for code in clash:
            iid = codes[code][0]
            errors.append({'id': iid, 'name': items[iid].name, 'error': f'Code {code} is already used by another {kind} of this partner.'})
        if errors:
            raise MenuError(f'{len(errors)} item(s) could not be saved.', errors=errors)
        if not dry_run:
            _save_rows(kind, new, changed, ['mrp', 'price', 'partner_price', 'code', 'is_available'])
    return {'updated': len(result), 'items': result, 'dry_run': dry_run}


RULE_FIELDS = {'mrp', 'price', 'partner_price'}
RULE_BASES = {'catalogue_mrp', 'catalogue_price', 'mrp', 'price'}


def apply_rule(partner, kind, ids, rule, dry_run=False):
    """
    Bulk pricing for many items at once.

    rule = {
      "field":   "price" | "mrp" | "partner_price",
      "op":      "percent" | "inherit" | "fixed",
      "basis":   "mrp" | "price" | "catalogue_mrp" | "catalogue_price",   (op=percent)
      "percent": 80,          # e.g. price = 80% of MRP (20% off), payout = 60% of price
      "amount":  499,         # op=fixed
      "round":   null | 1 | 5 | 10 | 50 | 100 | "x9",
      "skip_invalid": true    # items that would break mrp ≥ price ≥ payout are skipped, not fatal
    }
    Items without a basis value (e.g. no MRP) are skipped with a reason.
    """
    from django.utils import timezone
    ids = _ids(ids)
    if not isinstance(rule, dict):
        raise MenuError('rule must be an object.')
    f = rule.get('field')
    op = rule.get('op', 'percent')
    if f not in RULE_FIELDS:
        raise MenuError('rule.field must be mrp, price or partner_price.')
    if op not in ('percent', 'inherit', 'fixed'):
        raise MenuError('rule.op must be percent, fixed or inherit.')
    basis = rule.get('basis')
    percent = None
    if op == 'percent':
        if basis not in RULE_BASES:
            raise MenuError('rule.basis must be mrp, price, catalogue_mrp or catalogue_price.')
        if basis == 'price' and f in ('price', 'mrp') or basis == 'mrp' and f == 'mrp':
            raise MenuError('A price cannot be based on itself; use a catalogue basis.')
        percent = money(rule.get('percent'), 'percent', allow_none=False)
        if percent <= 0 or percent > 1000:
            raise MenuError('percent must be between 0 and 1000.')
    amount = money(rule.get('amount'), 'amount', allow_none=False) if op == 'fixed' else None
    step = rule.get('round')
    if step not in (None, '', 0, 1, 5, 10, 50, 100, 'x9', '1', '5', '10', '50', '100'):
        raise MenuError('rule.round must be one of 1, 5, 10, 50, 100 or x9.')
    skip_invalid = rule.get('skip_invalid', True)

    with transaction.atomic():
        items, rows = _load(partner, kind, ids)
        new, changed, skipped, preview = [], [], [], []
        for iid in ids:
            item = items[iid]
            row = rows.get(iid)
            is_new = row is None
            if is_new:
                row = _new_row(partner, kind, item)
            before = resolve(partner, kind, item, row)
            if op == 'inherit':
                value = None
            elif op == 'fixed':
                value = amount
            else:
                base = {
                    'catalogue_mrp': before.defaults['mrp'],
                    'catalogue_price': before.defaults['price'],
                    'mrp': before.mrp,
                    'price': before.price,
                }[basis]
                if base is None:
                    skipped.append({'id': iid, 'name': item.name, 'error': f"No {basis.replace('_', ' ')} to base on."})
                    continue
                value = round_price(base * percent / 100, step)
            old = getattr(row, f)
            setattr(row, f, value)
            after = resolve(partner, kind, item, row)
            errs = check_prices(after.mrp, after.price, after.partner_price)
            if errs:
                setattr(row, f, old)
                skipped.append({'id': iid, 'name': item.name, 'error': ' '.join(errs)})
                continue
            if old == value:
                continue
            row.updated_at = timezone.now()
            (new if is_new else changed).append(row)
            preview.append({
                'id': iid, 'name': item.name,
                'before': _f(getattr(before, f)), 'after': _f(getattr(after, f)),
            })
        if skipped and not skip_invalid:
            raise MenuError(f'{len(skipped)} item(s) would break pricing rules.', errors=skipped)
        if not dry_run:
            _save_rows(kind, new, changed, [f])
    return {
        'changed': len(preview),
        'skipped': skipped,
        'preview': preview[:200],
        'dry_run': dry_run,
    }


def set_paused(partner, kind, item_id, paused):
    """Partner-side pause / resume of one of its offered items."""
    try:
        iid = int(item_id)
    except (TypeError, ValueError):
        raise MenuError('id must be numeric.')
    with transaction.atomic():
        items, rows = _load(partner, kind, [iid])
        row = rows.get(iid)
        on_menu = row.is_available if row is not None else partner.menu_mode == partner.MENU_FULL
        if not on_menu:
            raise MenuError('This item is not on your menu. Contact 1MinDoc to add it.', status=403)
        if row is None:
            row = _new_row(partner, kind, items[iid])
            row.is_available = True
        row.partner_paused = bool(paused)
        row.save()
        return resolve(partner, kind, items[iid], row)
