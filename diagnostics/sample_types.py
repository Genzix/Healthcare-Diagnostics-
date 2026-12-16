"""
Sample types: the canonical list, and turning free text into it.

Lab menus describe specimens loosely ("Serum (1ml)", "WB-EDTA/CSF (3ml)",
"24 hrs vol + Urine 10 ml", "Tissue in formalin"). Everything that accepts a
sample type (the test serializer, list filters, the bulk importer) goes through
`parse_sample_types` so the same text always maps to the same codes.
"""
import re

SAMPLE_TYPE_CHOICES = (
    ('BLOOD', 'Blood'),
    ('URINE', 'Urine'),
    ('STOOL', 'Stool'),
    ('SALIVA', 'Saliva'),
    ('SWAB', 'Swab'),
    ('SPUTUM', 'Sputum'),
    ('CSF', 'CSF'),
    ('BODY_FLUID', 'Body fluid'),
    ('TISSUE', 'Tissue'),
    ('SEMEN', 'Semen'),
    ('IMAGING', 'Imaging'),
    ('OTHER', 'Other'),
)
SAMPLE_TYPE_CODES = [code for code, _ in SAMPLE_TYPE_CHOICES]
SAMPLE_TYPE_LABELS = dict(SAMPLE_TYPE_CHOICES)

# Keyword patterns per type. A text can match several types; they are returned
# in the order they first appear, so the main specimen stays first.
_PATTERNS = [
    ('CSF', r'\bcsf\b|cerebro\s*spinal'),
    ('URINE', r'urine|urinary'),
    ('STOOL', r'stool|f(a)?ec(al|es)'),
    ('SALIVA', r'saliva|oral\s+fluid'),
    ('SPUTUM', r'sputum'),
    ('SEMEN', r'semen|seminal'),
    ('SWAB', r'swab|\bvtm\b|\bmtm\b|naso\s*pharyn|oro\s*pharyn|throat|(pap|vaginal|cervical)\s*smear'),
    ('TISSUE', r'tissue|biops|paraffin|\bffpe\b|formalin|\bblocks?\b|\bslides?\b|\bbone\b|placenta|\bpoc\b|foetus|fetus|\bfnac\b'),
    ('BODY_FLUID', r'fluid|aspirate|\bbal\b|bronch\w*\s*(wash|lavage)|lavage|pleural|ascitic|synovial|pericardial|peritoneal|amniotic'),
    ('BLOOD', r'blood|serum|plasma|\bwb\b|whole\s*blood|\bdbs\b|filter\s*paper|streck|bactec|\bbd\s*bottle'),
    ('IMAGING', r'x-?ray|\bmri\b|\bct\s*scan|ultra\s*sound|\busg\b|\becg\b|\becho\b|imaging'),
    # Specimens that are legitimately "other", recognised so they don't raise warnings.
    ('OTHER', r'\bany\s+(sample|specimen)|\bhair\b|\bnails?\b|\bstone\b|\bwater\b|\bpus\b|\bskin\b|catheter|endotracheal|central\s*tip|culture|isolate'),
]
_COMPILED = [(code, re.compile(rx, re.I)) for code, rx in _PATTERNS]

# Anticoagulant / tube names imply blood only when nothing else was named:
# "Bone Marrow - Na.Heparin" is a marrow sample, "EDTA (1ml)" is blood.
_TUBE_ONLY_BLOOD = re.compile(r'edta|heparin|citrate|fluoride|flouride|\bnaf\b|na-f|\bclot\b', re.I)

# Free-text names a user may type in a "sample types" column.
_ALIASES = {
    'BLOOD': 'BLOOD', 'SERUM': 'BLOOD', 'PLASMA': 'BLOOD', 'WHOLE BLOOD': 'BLOOD',
    'URINE': 'URINE', 'STOOL': 'STOOL', 'FECES': 'STOOL', 'FAECES': 'STOOL',
    'SALIVA': 'SALIVA', 'SWAB': 'SWAB', 'SPUTUM': 'SPUTUM', 'CSF': 'CSF',
    'BODY FLUID': 'BODY_FLUID', 'BODY_FLUID': 'BODY_FLUID', 'FLUID': 'BODY_FLUID',
    'TISSUE': 'TISSUE', 'BIOPSY': 'TISSUE', 'SEMEN': 'SEMEN', 'IMAGING': 'IMAGING',
    'OTHER': 'OTHER', 'ANY': 'OTHER', 'ANY SAMPLE': 'OTHER',
}


def infer_sample_types(text):
    """
    Detect sample types mentioned in free text, in order of appearance.
    Returns [] when nothing recognisable is found.
    """
    text = str(text or '')
    if not text.strip():
        return []
    hits = []
    for code, rx in _COMPILED:
        m = rx.search(text)
        if m:
            hits.append((m.start(), code))
    if not hits and _TUBE_ONLY_BLOOD.search(text):
        return ['BLOOD']
    hits.sort()
    return _dedupe(code for _, code in hits)


def parse_sample_types(value):
    """
    Normalise anything a client may send into an ordered, de-duplicated list of codes.

    Accepts a list (["BLOOD", "urine"]), a delimited string ("Blood, Urine",
    "Serum / CSF") or a single legacy value ("BLOOD"). Returns (codes, unknown)
    where `unknown` lists the pieces that matched nothing.
    """
    if value is None:
        return [], []
    parts = value if isinstance(value, (list, tuple)) else re.split(r'[,;/|+&\n]', str(value))
    codes, unknown = [], []
    for raw in parts:
        piece = str(raw or '').strip()
        if not piece:
            continue
        key = re.sub(r'[\s_-]+', ' ', piece).upper()
        if key in _ALIASES:
            codes.append(_ALIASES[key])
        elif key.replace(' ', '_') in SAMPLE_TYPE_LABELS:
            codes.append(key.replace(' ', '_'))
        else:
            found = infer_sample_types(piece)
            if found:
                codes.extend(found)
            else:
                unknown.append(piece)
    return _dedupe(codes), unknown


def sample_types_label(codes):
    return ', '.join(SAMPLE_TYPE_LABELS.get(c, c.title()) for c in codes or [])


def _dedupe(items):
    seen, out = set(), []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out
