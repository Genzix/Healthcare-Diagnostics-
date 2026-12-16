"""
Map a test name read off a prescription to a DiagnosticTest in our catalogue.

Tried in order, first hit wins; every spelling the AI gave (name, alt_names, raw_text)
is tried at each step:

    ALIAS      TestAlias rows: spellings an admin has confirmed before
    EXACT      same test after diagnostics.dedupe normalisation ("Haemogram - CBC" = "CBC")
    SHORTHAND  built-in Indian prescription abbreviations below, then EXACT on the expansion
    FUZZY      near spelling (typos). Offered, never ticked for the patient
    NONE       a few name-contains hits are offered as alternatives
"""
import re
from difflib import get_close_matches

from diagnostics import dedupe
from diagnostics.models import DiagnosticTest

from .models import PrescriptionItem, TestAlias

# Shorthand on Indian prescriptions -> names catalogues commonly use. Keys go through
# dedupe.normalize, so "Sr." / "S." / case / punctuation differences don't matter.
SHORTHAND = {
    'cbc': ['Complete Blood Count', 'Hemogram', 'CBC'],
    'hemogram': ['Complete Blood Count', 'CBC'],
    'cbp': ['Complete Blood Count', 'Complete Blood Picture'],
    'esr': ['Erythrocyte Sedimentation Rate', 'ESR'],
    'lft': ['Liver Function Test', 'LFT'],
    'kft': ['Kidney Function Test', 'Renal Function Test', 'KFT'],
    'rft': ['Renal Function Test', 'Kidney Function Test', 'RFT'],
    'tft': ['Thyroid Profile', 'Thyroid Function Test', 'Thyroid Profile Total'],
    't3 t4 tsh': ['Thyroid Profile', 'Thyroid Profile Total', 'Thyroid Function Test'],
    'tsh': ['Thyroid Stimulating Hormone', 'TSH'],
    'fbs': ['Glucose Fasting', 'Blood Sugar Fasting', 'Fasting Blood Sugar'],
    'sugar f': ['Glucose Fasting', 'Blood Sugar Fasting'],
    'ppbs': ['Glucose Post Prandial', 'Glucose PP', 'Blood Sugar PP', 'Post Prandial Blood Sugar'],
    'sugar pp': ['Glucose Post Prandial', 'Glucose PP'],
    'rbs': ['Glucose Random', 'Blood Sugar Random', 'Random Blood Sugar'],
    'grbs': ['Glucose Random', 'Random Blood Sugar'],
    'hba1c': ['Glycosylated Hemoglobin', 'HbA1c', 'Glycated Hemoglobin'],
    'lipid profile': ['Lipid Profile'],
    'cue': ['Complete Urine Examination', 'Urine Routine', 'Urine Routine and Microscopy'],
    'urine r m': ['Urine Routine and Microscopy', 'Urine Routine', 'Complete Urine Examination'],
    'urine r e': ['Urine Routine', 'Complete Urine Examination'],
    'e r stool': ['Stool Routine', 'Stool Examination'],
    'stool r e': ['Stool Routine', 'Stool Examination'],
    'sgpt': ['Alanine Aminotransferase', 'ALT', 'SGPT'],
    'sgot': ['Aspartate Aminotransferase', 'AST', 'SGOT'],
    'creat': ['Creatinine'],
    'creatinine sr': ['Creatinine'],
    'sr uric acid': ['Uric Acid'],
    'acid uric': ['Uric Acid'],
    'crp': ['C-Reactive Protein', 'CRP'],
    'factor ra': ['Rheumatoid Factor', 'RA Factor'],
    'aso': ['Antistreptolysin O', 'ASO Titre'],
    'd vit': ['Vitamin D', 'Vitamin D 25 Hydroxy', '25-OH Vitamin D'],
    'b12 vit': ['Vitamin B12'],
    'ns1': ['Dengue NS1 Antigen', 'Dengue NS1'],
    'mp': ['Malaria Parasite', 'Malaria Antigen'],
    'widal': ['Widal'],
    'hbsag': ['Hepatitis B Surface Antigen', 'HBsAg'],
    'hcv': ['Hepatitis C Antibody', 'Anti HCV'],
    'hiv': ['HIV 1 and 2 Antibody', 'HIV'],
    'vdrl': ['VDRL'],
    'bt ct': ['Bleeding Time and Clotting Time', 'Bleeding Time', 'BT CT'],
    'inr pt': ['Prothrombin Time', 'PT INR'],
    'aptt': ['Activated Partial Thromboplastin Time', 'APTT'],
    'upt': ['Urine Pregnancy Test'],
    'beta hcg': ['Beta HCG'],
    'electrolytes': ['Serum Electrolytes', 'Electrolytes'],
    'cl k na': ['Serum Electrolytes', 'Electrolytes'],
    'psa': ['Prostate Specific Antigen', 'PSA Total'],
    'blood group': ['Blood Grouping and Rh Typing', 'Blood Group'],
}
SHORTHAND = {dedupe.normalize(k): v for k, v in SHORTHAND.items()}

MAX_ALTERNATIVES = 5
FUZZY_CUTOFF = 0.85
_WORD = re.compile(r'[A-Za-z0-9]{3,}')


class Match:
    __slots__ = ('test_id', 'match_type', 'alternative_ids')

    def __init__(self, test_id=None, match_type=PrescriptionItem.MATCH_NONE, alternative_ids=()):
        self.test_id = test_id
        self.match_type = match_type
        self.alternative_ids = [i for i in dict.fromkeys(alternative_ids) if i != test_id][:MAX_ALTERNATIVES]


class Matcher:
    """Built once per prescription: an in-memory index of bookable catalogue tests."""

    def __init__(self):
        rows = list(DiagnosticTest.objects.filter(is_available=True, merged_into__isnull=True).values('id', 'name', 'code'))
        self.index = dedupe.NameIndex(rows)
        self.available = {r['id'] for r in rows}
        self.by_text = {}   # normalised name -> [ids], for typo matching across the whole catalogue
        for r in sorted(rows, key=lambda r: (len(r['name']), r['id'])):
            self.by_text.setdefault(dedupe.normalize(r['name']), []).append(r['id'])
        self.aliases = None   # loaded lazily

    def _alias(self, key):
        if self.aliases is None:
            self.aliases = dict(TestAlias.objects.values_list('alias_key', 'test_id'))
        test_id = self.aliases.get(key)
        return test_id if test_id in self.available else None

    def _strong(self, spelling):
        hits = self.index.strong(spelling)
        # Several catalogue tests can share a key (unmerged duplicates): shortest name first.
        return [h['id'] for h in sorted(hits, key=lambda h: (len(h['name']), h['id']))]

    def match(self, spellings):
        spellings = [s for s in dict.fromkeys(str(s).strip() for s in spellings) if s]
        keys = [k for k in dict.fromkeys(dedupe.normalize(s) for s in spellings) if k]

        for key in keys:
            test_id = self._alias(key)
            if test_id:
                return Match(test_id, PrescriptionItem.MATCH_ALIAS, self._strong_all(spellings))

        exact = self._strong_all(spellings)
        if exact:
            return Match(exact[0], PrescriptionItem.MATCH_EXACT, exact[1:])

        for key in keys:
            for expansion in SHORTHAND.get(key, ()):
                hits = self._strong(expansion)
                if hits:
                    return Match(hits[0], PrescriptionItem.MATCH_SHORTHAND, hits[1:])

        fuzzy = []
        for key in keys:
            for text in get_close_matches(key, self.by_text, n=MAX_ALTERNATIVES, cutoff=FUZZY_CUTOFF):
                fuzzy += self.by_text[text]
        if fuzzy:
            return Match(fuzzy[0], PrescriptionItem.MATCH_FUZZY, fuzzy[1:])

        return Match(alternative_ids=self._contains(spellings))

    def _strong_all(self, spellings):
        out = []
        for s in spellings:
            out += self._strong(s)
        return list(dict.fromkeys(out))

    def _contains(self, spellings):
        """Last resort for the 'did you mean' list: catalogue names containing the longest word."""
        words = sorted({w for s in spellings for w in _WORD.findall(s)}, key=len, reverse=True)[:2]
        ids = []
        for w in words:
            ids += list(DiagnosticTest.objects.filter(
                is_available=True, merged_into__isnull=True, name__icontains=w,
            ).order_by('name').values_list('id', flat=True)[:MAX_ALTERNATIVES])
        return ids
