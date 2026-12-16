"""
One master test per real-world test, whatever each lab calls it.

Labs name and code the same test differently ("Complete Blood Count (CBC)" / "CBC" /
"Haemogram - C.B.C." under codes H01, HM001, 1MD-CBC). The catalogue keeps a single
DiagnosticTest; each lab's own code lives on its PartnerTestPricing row. This module
stops a second master test being created for the same thing, and finds/merges the
ones that slipped in before.

Matching
    strong    the two names share a *name key* (exact after normalisation), or one
              name's key equals the other's alias / acronym. Blocks creation.
    possible  names are very similar (typos: "Cholestrol" ~ "Cholesterol"). Warning only.

A name key is the sorted set of significant tokens, so word order, case, punctuation,
"S." / "Serum" / "Test" / "Level" noise and British spellings don't matter:
    "Serum Cholesterol - Total"  ->  "cholesterol total"
    "Total Cholesterol Test"     ->  "cholesterol total"
Qualifiers stay significant: "Glucose (Fasting)" and "Glucose (PP)" are different keys.
"""
import re
import unicodedata
from collections import defaultdict
from difflib import SequenceMatcher

# Words that never change which test is meant.
NOISE = {
    'test', 'tests', 'the', 'of', 'for', 'in', 'and', 'by', 'with', 'estimation', 'level', 'levels',
    'serum', 'plasma', 's', 'assay', 'investigation', 'examination', 'exam',
}
# Kept out of acronyms only (still significant in the key itself).
ACRONYM_SKIP = {'of', 'the', 'for', 'in', 'and', 'by', 'with', 's'}
# Parenthesised text that qualifies a test rather than renaming it: "Glucose (PP)" is not "PP".
QUALIFIERS = {
    'pp', 'f', 'r', 'rbs', 'fasting', 'random', 'post', 'prandial', 'total', 'free', 'direct', 'indirect',
    'edta', 'serum', 'plasma', 'urine', 'blood', 'csf', 'stool', 'spot', 'quantitative', 'qualitative',
    'quant', 'qual', 'igg', 'igm', 'iga', 'rapid', 'card', 'elisa', 'clia', 'pcr', 'rt', 'male', 'female',
    'adult', 'child', 'paediatric', 'pediatric', 'hrs', 'hr', '24', 'h', 'manual', 'automated',
}
SPELLING = [            # British -> American, applied to each token
    (re.compile(r'^haem'), 'hem'), (re.compile(r'aem'), 'em'), (re.compile(r'^oes'), 'es'),
    (re.compile(r'^foet'), 'fet'), (re.compile(r'^paed'), 'ped'), (re.compile(r'oea'), 'ea'),
    (re.compile(r'^sulph'), 'sulf'), (re.compile(r'isation$'), 'ization'), (re.compile(r'our$'), 'or'),
]
SIMILAR_RATIO = 0.9
_PARENS = re.compile(r'[\(\[]([^\)\]]*)[\)\]]')


def _ascii(text):
    return unicodedata.normalize('NFKD', str(text or '')).encode('ascii', 'ignore').decode()


def _tokens(text, drop=NOISE):
    s = _ascii(text).lower().replace('&', ' and ')
    s = re.sub(r'(?<=[a-z])\.(?=[a-z])', '', s)            # c.b.c -> cbc
    s = re.sub(r'\b([a-z])[\s-]+(\d{1,2})\b', r'\1\2', s)    # vitamin d 3 -> d3, b-12 -> b12
    out = []
    for tok in re.split(r'[^a-z0-9]+', s):
        if not tok:
            continue
        for pattern, repl in SPELLING:
            tok = pattern.sub(repl, tok)
        if tok not in drop:
            out.append(tok)
    return out


def _key(tokens):
    return ' '.join(sorted(set(tokens)))


def _acronym(text):
    words = _tokens(text, drop=ACRONYM_SKIP)
    words = [w for w in words if not w.isdigit()]
    return ''.join(w[0] for w in words) if len(words) >= 3 else ''


def name_keys(name):
    """
    {key: kind} for one test name. kind is 'name' (the name itself, or an alias the
    name declares in brackets) or 'acronym' (initials of a 3+ word name).
    """
    name = str(name or '')
    keys = {}
    full = _key(_tokens(_PARENS.sub(r' \1 ', name)))
    if full:
        keys[full] = 'name'

    main = _PARENS.sub(' ', name)
    for inner in _PARENS.findall(name):
        inner_raw = inner.strip()
        inner_tokens = _tokens(inner_raw)
        # A bracketed alias renames the test: one word, written as an abbreviation (CBC, HbA1c, TSH).
        is_alias = (
            len(inner_tokens) == 1 and len(inner_raw.split()) == 1
            and inner_tokens[0] not in QUALIFIERS
            and sum(c.isupper() for c in inner_raw) >= 2
        )
        if is_alias:
            keys.setdefault(inner_tokens[0], 'name')
            main_key = _key(_tokens(main))
            if main_key:
                keys.setdefault(main_key, 'name')

    acr = _acronym(main)
    if acr and acr not in keys:
        keys[acr] = 'acronym'
    return keys


def _similar_text(name):
    return _key(_tokens(_PARENS.sub(r' \1 ', name)))


def normalize(name):
    """The canonical spelling key of a test name ("Sr. Creatinine Test" and "creatinine sr" agree)."""
    return _similar_text(str(name or ''))


class NameIndex:
    """In-memory index of catalogue names for strong / possible duplicate lookups."""

    def __init__(self, items=()):
        self.by_key = defaultdict(list)          # key -> [(item, kind)]
        self.by_token = defaultdict(set)         # token -> {item id}
        self.items = {}
        self.text = {}
        for item in items:
            self.add(item)

    @staticmethod
    def _id(item):
        return item['id'] if isinstance(item, dict) else item.pk

    @staticmethod
    def _name(item):
        return item['name'] if isinstance(item, dict) else item.name

    def add(self, item):
        iid, name = self._id(item), self._name(item)
        self.items[iid] = item
        for key, kind in name_keys(name).items():
            self.by_key[key].append((item, kind))
        text = _similar_text(name)
        self.text[iid] = text
        for tok in text.split():
            if len(tok) >= 3:
                self.by_token[tok].add(iid)

    def strong(self, name, exclude=None):
        """Items that are the same test as `name` (an acronym only matches a real name)."""
        found, seen = [], set()
        for key, kind in name_keys(name).items():
            for item, other_kind in self.by_key.get(key, ()):
                iid = self._id(item)
                if iid == exclude or iid in seen or (kind == 'acronym' and other_kind == 'acronym'):
                    continue
                seen.add(iid)
                found.append(item)
        return found

    def possible(self, name, exclude=None, skip=()):
        """Items whose name is nearly the same (typos), excluding strong matches passed in `skip`."""
        text = _similar_text(name)
        if len(text) < 5:
            return []
        candidates = set()
        for tok in text.split():
            if len(tok) >= 3:
                candidates |= self.by_token.get(tok, set())
        skip = {self._id(i) for i in skip} | {exclude}
        out = []
        for iid in candidates - skip:
            other = self.text[iid]
            if other != text and SequenceMatcher(None, text, other).ratio() >= SIMILAR_RATIO:
                out.append(self.items[iid])
        return out


def catalogue_index(exclude_merged=True):
    from .models import DiagnosticTest
    qs = DiagnosticTest.objects.all()
    if exclude_merged:
        qs = qs.filter(merged_into__isnull=True)
    return NameIndex(qs.values('id', 'name', 'code', 'is_available'))


def brief(item):
    get = item.get if isinstance(item, dict) else (lambda f: getattr(item, f))
    return {'id': get('id'), 'code': get('code'), 'name': get('name')}


def duplicate_groups():
    """Existing catalogue tests that are the same test: [[test, test, ...], ...] (strong matches only)."""
    from .models import DiagnosticTest
    tests = list(DiagnosticTest.objects.filter(merged_into__isnull=True).values('id', 'name', 'code', 'is_available'))
    index = NameIndex(tests)
    parent = {t['id']: t['id'] for t in tests}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    possible = []
    seen_pairs = set()
    for t in tests:
        strong = index.strong(t['name'], exclude=t['id'])
        for other in strong:
            parent[find(t['id'])] = find(other['id'])
        for other in index.possible(t['name'], exclude=t['id'], skip=strong):
            pair = tuple(sorted((t['id'], other['id'])))
            if pair not in seen_pairs:
                seen_pairs.add(pair)
                possible.append(pair)

    groups = defaultdict(list)
    for t in tests:
        groups[find(t['id'])].append(t)
    strong_groups = [sorted(g, key=lambda t: t['id']) for g in groups.values() if len(g) > 1]
    same_group = {t['id']: find(t['id']) for t in tests}
    possible = [p for p in possible if same_group[p[0]] != same_group[p[1]]]
    return strong_groups, possible


# ───────────────────────── merge ─────────────────────────

class MergeError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message, self.status = message, status


def merge_tests(keep_id, merge_ids, dry_run=False):
    """
    Fold duplicate master tests into `keep`. Nothing is deleted:
      - each partner's row (its own code and prices) moves to `keep`, unless that partner
        already has a row for `keep`, which wins (the other is reported, left on the hidden test);
      - packages that contained a duplicate now contain `keep`;
      - past booking items point at `keep` (their name / code / price snapshots are untouched);
      - duplicates become unavailable with merged_into = keep, so old links still resolve.
    """
    from django.db import transaction
    from bookings.models import BookingItem
    from partners.models import PartnerTestPricing
    from .models import DiagnosticTest, HealthPackage

    try:
        keep_id = int(keep_id)
        merge_ids = sorted({int(i) for i in merge_ids or []} - {keep_id})
    except (TypeError, ValueError):
        raise MergeError('keep and merge must be test ids.')
    if not merge_ids:
        raise MergeError('Give at least one other test id in "merge".')
    if len(merge_ids) > 50:
        raise MergeError('Merge at most 50 tests at a time.')

    with transaction.atomic():
        tests = DiagnosticTest.objects.select_for_update().in_bulk([keep_id, *merge_ids])
        keep = tests.get(keep_id)
        if keep is None:
            raise MergeError('The test to keep does not exist.', status=404)
        if keep.merged_into_id:
            raise MergeError(f'Test {keep.code} was itself merged into another test; keep that one instead.')
        missing = [i for i in merge_ids if i not in tests]
        if missing:
            raise MergeError(f'Unknown test id(s): {", ".join(map(str, missing))}.', status=404)
        already = [tests[i].code for i in merge_ids if tests[i].merged_into_id]
        if already:
            raise MergeError(f'Already merged: {", ".join(already)}.')

        kept_partners = set(PartnerTestPricing.objects.filter(test=keep).values_list('partner_id', flat=True))
        moved, conflicts = [], []
        for row in PartnerTestPricing.objects.select_related('partner').filter(test_id__in=merge_ids).order_by('pk'):
            entry = {'partner_id': row.partner_id, 'partner': row.partner.centre_name, 'code': row.code,
                     'from_test': tests[row.test_id].code}
            if row.partner_id in kept_partners:
                conflicts.append(entry)          # partner already sells `keep`: its existing row stands
                continue
            kept_partners.add(row.partner_id)
            moved.append((row, entry))

        packages = list(HealthPackage.objects.filter(tests__in=merge_ids).distinct())
        bookings = BookingItem.objects.filter(test_id__in=merge_ids)
        report = {
            'dry_run': dry_run,
            'keep': brief(keep),
            'merged': [brief(tests[i]) for i in merge_ids],
            'partner_codes_moved': [e for _, e in moved],
            'partner_conflicts': conflicts,
            'packages_updated': [{'id': p.pk, 'code': p.code, 'name': p.name} for p in packages],
            'booking_items_repointed': bookings.count(),
        }
        if dry_run:
            return report

        for row, _ in moved:
            row.test = keep
            row.save(update_fields=['test', 'updated_at'])
        for pkg in packages:
            pkg.tests.remove(*merge_ids)
            pkg.tests.add(keep)
        bookings.update(test=keep)
        DiagnosticTest.objects.filter(pk__in=merge_ids).update(merged_into=keep, is_available=False)
        DiagnosticTest.objects.filter(merged_into_id__in=merge_ids).update(merged_into=keep)  # earlier chains
    return report
