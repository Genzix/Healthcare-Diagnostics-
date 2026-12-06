"""
Person-name rules shared by every endpoint that accepts a patient's name
(registration, profile, family members, guardian). Mirrors the frontend's
`fullNameError` (src/utils/names.js) so both sides accept the same input.

Letters from any script are allowed, including combining marks (Indic vowel
signs: "राम", "కృష్ణ"), plus spaces and . ' - between them.
"""
import re
import unicodedata

NAME_MIN_CHARS = 3
_SEPARATORS = set(" .'-")


def tidy_name(value) -> str:
    return re.sub(r'\s+', ' ', str(value or '')).strip()


def _is_letter(ch) -> bool:
    return unicodedata.category(ch)[0] in ('L', 'M')


def name_char_count(value) -> int:
    """Characters that count toward the minimum: letters and their marks, not separators."""
    return sum(1 for ch in str(value or '') if _is_letter(ch))


def name_error(value):
    """None when valid, otherwise a user-facing message."""
    name = tidy_name(value)
    if not name:
        return 'Enter the full name.'
    if unicodedata.category(name[0])[0] != 'L' or any(not (_is_letter(c) or c in _SEPARATORS) for c in name):
        return "Use letters only (spaces, . ' - allowed)."
    if name_char_count(name) < NAME_MIN_CHARS:
        return f'Name must be at least {NAME_MIN_CHARS} characters.'
    return None
