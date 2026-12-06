"""
City matching for the patient-facing centre search.

Patients type cities freely ("  hyderabad ", "Bangalore", "vizag") and partners
register them freely too ("Hyderabad ", "Bengaluru"). Both sides go through
`city_key`, so lookups ignore case, stray / repeated spaces, punctuation and the
common old / colloquial names of Indian cities.
"""
import re

from django.db.models import Value
from django.db.models.functions import Lower, Replace, Trim

# alias → canonical key (lower-case). Keep keys already normalised (no punctuation).
CITY_ALIASES = {
    'bangalore': 'bengaluru',
    'bombay': 'mumbai',
    'calcutta': 'kolkata',
    'madras': 'chennai',
    'vizag': 'visakhapatnam',
    'vishakhapatnam': 'visakhapatnam',
    'vishakapatnam': 'visakhapatnam',
    'visakapatnam': 'visakhapatnam',
    'gurgaon': 'gurugram',
    'poona': 'pune',
    'trivandrum': 'thiruvananthapuram',
    'cochin': 'kochi',
    'mysore': 'mysuru',
    'mangalore': 'mangaluru',
    'baroda': 'vadodara',
    'benares': 'varanasi',
    'banaras': 'varanasi',
    'pondicherry': 'puducherry',
    'new delhi': 'delhi',
    'secunderabad': 'hyderabad',
    'cyberabad': 'hyderabad',
}

MAX_CITY_LEN = 100


def tidy_city(raw) -> str:
    """User-facing form: trimmed, single spaces, no stray punctuation at the ends."""
    s = re.sub(r'\s+', ' ', str(raw or '')).strip(' .,-')
    return s[:MAX_CITY_LEN]


def city_key(raw) -> str:
    """Comparison key: lower-case letters / digits / single spaces, aliases folded."""
    s = re.sub(r'[^a-z0-9 ]+', ' ', tidy_city(raw).lower())
    s = re.sub(r'\s+', ' ', s).strip()
    return CITY_ALIASES.get(s, s)


def city_variants(raw) -> set:
    """Every lower-case spelling that should match `raw` (its key plus the aliases of that key)."""
    key = city_key(raw)
    if not key:
        return set()
    return {key} | {alias for alias, canon in CITY_ALIASES.items() if canon == key}


def filter_by_city(queryset, raw, field='city'):
    """
    Case / space-insensitive, alias-aware city filter. Stored values are trimmed
    and lower-cased in SQL; double spaces inside stored names are collapsed once
    (good enough for real data, and index-free either way at this table size).
    """
    variants = city_variants(raw)
    if not variants:
        return queryset.none()
    norm = Lower(Trim(Replace(field, Value('  '), Value(' '))))
    return queryset.annotate(_city_norm=norm).filter(_city_norm__in=variants)
