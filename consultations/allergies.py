"""
A basic allergy check before a prescription goes out: medicines that match, or belong to the same
family as, an allergy the patient mentioned. It knows common families and Indian brands only. It
catches slips; it is not a complete drug database, and no warning does not mean "safe".
"""
import re

# family: (words that name the allergy, words that name its medicines, generic or brand)
FAMILIES = {
    'penicillins': ('penicillin penicilin', 'amoxicillin amoxycillin ampicillin cloxacillin dicloxacillin flucloxacillin '
                    'piperacillin penicillin augmentin mox novamox moxikind moxclav clavam megapen blumox ampilox wymox pentids penidure'),
    'cephalosporins': ('cephalosporin cephalosporins', 'cefixime cefalexin cephalexin cefuroxime cefpodoxime ceftriaxone cefadroxil '
                       'cefaclor cefdinir cefotaxime cefoperazone taxim zifi ceftum cepodem monocef sporidex'),
    'sulfa medicines': ('sulfa sulpha sulfonamide sulfonamides sulphonamide', 'sulfamethoxazole cotrimoxazole sulfadiazine '
                        'sulfasalazine sulfadoxine bactrim septran'),
    'painkillers (NSAIDs)': ('nsaid nsaids painkiller painkillers', 'ibuprofen diclofenac aceclofenac naproxen ketorolac aspirin '
                             'mefenamic etoricoxib nimesulide piroxicam indomethacin brufen combiflam voveran zerodol ecosprin '
                             'disprin meftal naprosyn ketorol nise nicip hifenac dolonex'),
    'macrolides': ('macrolide macrolides', 'azithromycin erythromycin clarithromycin roxithromycin azithral azee althrocin zithrocin'),
    'quinolones': ('quinolone quinolones fluoroquinolone', 'ciprofloxacin levofloxacin ofloxacin moxifloxacin norfloxacin '
                   'ciplox cifran zenflox norflox levoflox oflox zanocin'),
    'tetracyclines': ('tetracycline tetracyclines', 'doxycycline minocycline tetracycline doxy'),
    'paracetamol': ('paracetamol acetaminophen', 'paracetamol acetaminophen dolo crocin calpol combiflam zerodol-sp pacimol'),
}
FAMILIES = {k: (set(a.split()), set(m.split())) for k, (a, m) in FAMILIES.items()}
# A penicillin allergy can extend to cephalosporins.
RELATED = {'penicillins': ['cephalosporins'], 'cephalosporins': ['penicillins']}
_NOISE = {'allergy', 'allergic', 'allergies', 'medicine', 'medicines', 'drug', 'drugs', 'tablet', 'tablets', 'capsule', 'syrup',
          'injection', 'with', 'from', 'like', 'and', 'the', 'acid', 'sodium', 'forte', 'plus', 'duo'}
_NONE = re.compile(r'^(no|none|nil|nkda|not|never|denies)\b', re.I)


def real(items):
    """Drop "none", "no known allergies" and the like."""
    return [a for a in items if a and not _NONE.match(a.strip())]


def _words(text):
    return {w for w in re.findall(r'[a-z]+', text.lower()) if len(w) >= 3 and w not in _NOISE}


def conflicts(allergies, medicines):
    """allergies: [str]; medicines: [{name, generic_name}] -> [{medicine, allergy, reason}]"""
    out = []
    for m in medicines:
        med = _words(f"{m.get('name') or ''} {m.get('generic_name') or ''}")
        for allergy in real(allergies):
            said = _words(allergy)
            reason = 'same medicine' if said & med else ''
            for family, (names, members) in FAMILIES.items():
                if reason:
                    break
                if said & (names | members):
                    if med & members:
                        reason = f'both are {family}' if family != 'paracetamol' else 'contains paracetamol'
                    else:
                        near = next((r for r in RELATED.get(family, []) if med & FAMILIES[r][1]), None)
                        if near:
                            reason = f'{near} can react with a {family[:-1]} allergy'
            if reason:
                out.append({'medicine': m.get('name') or '', 'allergy': allergy, 'reason': reason})
                break
    return out
