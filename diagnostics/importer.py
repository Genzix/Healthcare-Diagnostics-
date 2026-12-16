"""
Bulk import of diagnostic tests from a CSV or Excel (.xlsx) file.

Flow (stateless; the client uploads the same file twice):
  1. dry run  -> every row is parsed, validated and matched against the
                 catalogue; nothing is written. The client shows the preview.
  2. commit   -> the same checks run again on the current database, then all
                 valid rows are written in one transaction.

Rules
  - Rows are matched to existing tests by code (case-insensitive, spaces ignored).
  - On update, a blank cell leaves the stored value alone: a partial sheet
    never wipes data.
  - A code repeated inside the file is an error on every later occurrence.
  - Sample types come from a "Sample types" column, or are inferred from a
    "Sample & Volume" text such as "Serum (1ml) / CSF (3 ml)".
"""
import csv
import io
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.db import IntegrityError, transaction
from django.db.models.functions import Upper
from django.utils import timezone
from django.utils.text import slugify

from . import dedupe
from .models import Category, DiagnosticTest
from .sample_types import infer_sample_types, parse_sample_types, sample_types_label

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_ROWS = 5000
MODES = ('upsert', 'create_only')
# A new code whose name is already in the catalogue (another lab's code for the same test):
#   block  -> action 'duplicate', not created (default)
#   create -> created anyway, with a warning
ON_DUPLICATE = ('block', 'create')
DEFAULT_FASTING_HOURS = 8
MAX_PRICE = Decimal('99999999.99')
CODE_RE = re.compile(r'^[A-Z0-9][A-Z0-9._/\-]{0,49}$')


class ImportFileError(Exception):
    """The file as a whole cannot be read (wrong type, empty, too big, no header)."""


# ───────────────────────── columns ─────────────────────────

def _norm_header(text):
    return re.sub(r'[^a-z0-9&]+', ' ', str(text or '').lower()).strip()


COLUMN_ALIASES = {
    'code': ['code', 'test code', 'item code', 'sku'],
    'name': ['name', 'test name', 'test', 'investigation', 'test description'],
    'category': ['category', 'category name', 'department', 'section'],
    'sample_types': ['sample types', 'sample type', 'specimen type', 'specimen types'],
    'sample_details': ['sample & volume', 'sample and volume', 'sample volume', 'sample details',
                       'sample', 'specimen', 'container'],
    'price': ['price', 'selling price', 'base price', 'offer price', 'rate', 'patient price'],
    'mrp': ['mrp', 'm r p', 'market price', 'list price'],
    'lab_price': ['l to l', 'l2l', 'lab price', 'lab to lab', 'b2b price', 'b2b'],
    'turnaround': ['turnaround', 'turnaround hours', 'turnaround time hours', 'tat', 'tat hours',
                   'report time', 'reporting time'],
    'fasting_required': ['fasting', 'fasting required'],
    'fasting_hours': ['fasting hours', 'fasting duration', 'fasting duration hours'],
    'description': ['description', 'about', 'details'],
    'preparation': ['preparation', 'preparation instructions', 'patient preparation', 'instructions'],
    'is_available': ['active', 'status', 'available', 'is available', 'is active'],
}
_ALIAS_TO_COLUMN = {_norm_header(a): col for col, aliases in COLUMN_ALIASES.items() for a in aliases}
_ALIAS_TO_COLUMN.update({_norm_header(col): col for col in COLUMN_ALIASES})  # snake_case keys too
# Bookkeeping columns that are expected and silently dropped.
_SILENT = {'sl', 'sl no', 's no', 'sno', 'sr no', 'serial', 'serial no', '#', 'no', 'id', 'page', 'section'}

TEMPLATE_HEADERS = [
    'code', 'name', 'category', 'sample_types', 'sample_details', 'price', 'mrp', 'lab_price',
    'turnaround_hours', 'fasting_required', 'fasting_hours', 'description', 'preparation', 'is_available',
]
TEMPLATE_EXAMPLES = [
    ['BC120', 'HDL Cholesterol', 'Biochemistry', 'Blood', 'Serum (1ml) - Fasting', '200', '250', '60',
     '24', 'yes', '10', '', 'Fast for 10-12 hours before collection.', 'active'],
    ['MB05', 'Cytomegalovirus DNA PCR (Qualitative)', 'Molecular Diagnostics', 'Blood, CSF',
     'EDTA Plasma / CSF (3ml)', '4000', '', '2400', '72', 'no', '', '', '', 'active'],
]


def template_csv():
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(TEMPLATE_HEADERS)
    w.writerows(TEMPLATE_EXAMPLES)
    return buf.getvalue()


# ───────────────────────── reading ─────────────────────────

def read_table(uploaded):
    """Return (header_cells, data_rows, header_line_number) from an uploaded CSV / XLSX file."""
    name = (getattr(uploaded, 'name', '') or '').lower()
    size = getattr(uploaded, 'size', None)
    if size is not None and size > MAX_FILE_BYTES:
        raise ImportFileError(f'File is too large ({size // 1024} KB). The limit is {MAX_FILE_BYTES // (1024 * 1024)} MB.')
    raw = uploaded.read()
    if not raw:
        raise ImportFileError('The file is empty.')
    if len(raw) > MAX_FILE_BYTES:
        raise ImportFileError(f'File is too large. The limit is {MAX_FILE_BYTES // (1024 * 1024)} MB.')

    if name.endswith('.xls') and not raw.startswith(b'PK'):
        raise ImportFileError('Old .xls files are not supported. Save the sheet as .xlsx or .csv and upload again.')
    if name.endswith(('.xlsx', '.xlsm')) or raw.startswith(b'PK'):
        grid = _read_xlsx(raw)
    elif name.endswith(('.csv', '.tsv', '.txt')) or not name:
        grid = _read_csv(raw)
    else:
        raise ImportFileError('Upload a .csv or .xlsx file.')

    grid = [[_cell(v) for v in row] for row in grid]
    header_idx = _find_header(grid)
    if header_idx is None:
        raise ImportFileError('Could not find a header row. The first rows must include at least a "Name" and a "Code" or price column.')
    return grid[header_idx], grid[header_idx + 1:], header_idx + 1


def _read_csv(raw):
    for enc in ('utf-8-sig', 'cp1252', 'latin-1'):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    sample = text[:8192]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=',;\t|')
    except csv.Error:
        dialect = csv.excel
    return list(csv.reader(io.StringIO(text), dialect))


def _read_xlsx(raw):
    try:
        from openpyxl import load_workbook
    except ImportError as exc:  # pragma: no cover - deployment issue
        raise ImportFileError('Excel import is not available on this server. Upload a .csv file instead.') from exc
    try:
        wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    except Exception as exc:
        raise ImportFileError('This Excel file could not be opened. Check it is a valid .xlsx file.') from exc
    try:
        for ws in wb.worksheets:
            rows = [list(r) for r in ws.iter_rows(values_only=True)]
            if any(any(v not in (None, '') for v in r) for r in rows):
                return rows
    finally:
        wb.close()
    raise ImportFileError('The workbook has no data.')


def _cell(v):
    if v is None:
        return ''
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return re.sub(r'\s+', ' ', str(v)).strip()


def _find_header(grid):
    """The header is the first row (within the first 15) that maps a name column plus one more."""
    for i, row in enumerate(grid[:15]):
        cols = {_ALIAS_TO_COLUMN.get(_norm_header(c)) for c in row} - {None}
        if 'name' in cols and len(cols) >= 2:
            return i
    return None


def map_columns(header):
    """Map header cells to canonical columns. Returns ({column: index}, {column: header_text}, ignored)."""
    index, labels, ignored = {}, {}, []
    for i, text in enumerate(header):
        key = _norm_header(text)
        col = _ALIAS_TO_COLUMN.get(key)
        if col and col not in index:
            index[col], labels[col] = i, text
        elif key and key not in _SILENT:
            ignored.append(text)
    return index, labels, ignored


# ───────────────────────── value parsing ─────────────────────────

_TRUE = {'y', 'yes', 'true', '1', 'required', 'active', 'available', 'enabled', 'on'}
_FALSE = {'n', 'no', 'false', '0', 'not required', 'inactive', 'unavailable', 'disabled', 'off', 'na', 'n a', 'none'}


def parse_money(text):
    s = re.sub(r'(?i)(₹|rs\.?|inr|/-|\s|,)', '', str(text))
    if not s:
        return None
    if not re.fullmatch(r'\d+(\.\d+)?', s):
        raise ValueError(f'"{text}" is not a valid amount')
    value = Decimal(s).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    if value > MAX_PRICE:
        raise ValueError(f'"{text}" is too large')
    return value


def parse_bool(text):
    key = _norm_header(text)
    if key in _TRUE:
        return True
    if key in _FALSE:
        return False
    raise ValueError(f'"{text}" is not yes/no')


def parse_hours(text):
    """'24', '24 hrs', '2 days', 'same day', '48-72 hours' -> hours (first figure)."""
    s = str(text).lower()
    if 'same day' in s:
        return 8
    m = re.search(r'(\d+(?:\.\d+)?)', s)
    if not m:
        raise ValueError(f'"{text}" is not a duration')
    n = float(m.group(1))
    if re.search(r'\bday', s):
        n *= 24
    elif re.search(r'\bweek', s):
        n *= 24 * 7
    hours = int(round(n))
    if not 1 <= hours <= 24 * 90:
        raise ValueError(f'"{text}" is out of range')
    return hours


def fasting_hint(text):
    """From 'Serum (1ml) - Fasting' or 'Overnight Fasting (10 to 12 hrs)' -> (required, hours|None)."""
    s = str(text or '')
    if not re.search(r'fasting', s, re.I):
        return False, None
    m = re.search(r'(\d+)\s*(?:-|to)?\s*\d*\s*h(?:ou)?rs?', s, re.I)
    return True, int(m.group(1)) if m else None


def normalize_code(text):
    return re.sub(r'\s+', '', str(text or '')).upper()


# ───────────────────────── row model ─────────────────────────

FIELD_LABELS = {
    'name': 'Name', 'category': 'Category', 'sample_types': 'Sample types', 'sample_details': 'Sample & volume',
    'base_price': 'Price', 'mrp': 'MRP', 'lab_price': 'Lab price', 'turnaround_time_hours': 'Turnaround',
    'fasting_required': 'Fasting', 'fasting_duration_hours': 'Fasting hours', 'description': 'Description',
    'preparation_instructions': 'Preparation', 'is_available': 'Active',
}


@dataclass
class Row:
    line: int
    code: str = ''
    name: str = ''
    values: dict = field(default_factory=dict)      # model field -> value (only what the row sets)
    category_text: str = ''
    errors: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    action: str = 'create'                           # create | update | unchanged | skip | duplicate | error
    test: DiagnosticTest = None
    category: Category = None
    category_is_new: bool = False
    changes: dict = field(default_factory=dict)
    duplicate_of: list = field(default_factory=list)

    def as_dict(self):
        v = self.values
        cat = self.category.name if self.category else (self.category_text or None)
        if self.action != 'create' and self.test is not None and 'category' not in v and not self.category_text:
            cat = self.test.category.name if self.test.category_id else None
        return {
            'line': self.line,
            'code': self.code,
            'name': self.name or (self.test.name if self.test else ''),
            'action': self.action,
            'category': cat,
            'category_is_new': self.category_is_new,
            'sample_types': v.get('sample_types', self.test.sample_types if self.test else []),
            'sample_details': v.get('sample_details', ''),
            'price': _num(v.get('base_price', self.test.base_price if self.test else None)),
            'mrp': _num(v.get('mrp', self.test.mrp if self.test else None)),
            'lab_price': _num(v.get('lab_price', self.test.lab_price if self.test else None)),
            'errors': self.errors,
            'warnings': self.warnings,
            'changes': self.changes,
            'duplicate_of': self.duplicate_of,
        }


def _num(d):
    return float(d) if d is not None else None


def parse_row(line, cells, cols):
    """Turn one sheet row into a Row with typed values; never touches the database."""
    def get(col):
        i = cols.get(col)
        return cells[i].strip() if i is not None and i < len(cells) else ''

    row = Row(line=line)
    v = row.values

    row.code = normalize_code(get('code'))
    if not row.code:
        row.errors.append('Code is required (it is how re-uploads find the same test).')
    elif not CODE_RE.match(row.code):
        row.errors.append(f'Code "{row.code}" may only use letters, digits and . _ - / (max 50).')

    name = get('name')
    if name:
        if len(name) < 2 or len(name) > 200:
            row.errors.append('Name must be 2-200 characters.')
        row.name = v['name'] = name

    row.category_text = get('category')

    # Prices
    for col, fld in (('price', 'base_price'), ('mrp', 'mrp'), ('lab_price', 'lab_price')):
        text = get(col)
        if not text:
            continue
        try:
            amount = parse_money(text)
        except ValueError as e:
            row.errors.append(f'{FIELD_LABELS[fld]}: {e}.')
            continue
        if fld == 'base_price' and amount <= 0:
            row.errors.append('Price must be greater than 0.')
        elif amount is not None:
            v[fld] = amount
    if 'base_price' not in v and v.get('mrp'):
        v['base_price'] = v['mrp']           # no separate selling price: sell at MRP
    if v.get('mrp') is not None and v.get('base_price') is not None and v['mrp'] < v['base_price']:
        row.errors.append(f'MRP ({v["mrp"]}) is lower than the selling price ({v["base_price"]}).')
    if v.get('lab_price') is not None and v.get('base_price') is not None and v['lab_price'] > v['base_price']:
        row.warnings.append('Lab price is higher than the selling price.')

    # Samples
    details = get('sample_details')
    if details:
        v['sample_details'] = details[:255]
    explicit = get('sample_types')
    if explicit:
        codes, unknown = parse_sample_types(explicit)
        if unknown:
            row.warnings.append(f'Unrecognised sample type(s) ignored: {", ".join(unknown)}.')
        if codes:
            v['sample_types'] = codes
    if 'sample_types' not in v and details:
        codes = infer_sample_types(details)
        if codes:
            v['sample_types'] = codes
        else:
            v['sample_types'] = ['OTHER']
            row.warnings.append(f'Could not tell the sample type from "{details}"; set to Other.')

    # Turnaround
    tat = get('turnaround')
    if tat:
        try:
            v['turnaround_time_hours'] = parse_hours(tat)
        except ValueError as e:
            row.warnings.append(f'Turnaround {e}; ignored.')

    # Fasting: explicit columns win, else a hint inside the sample text.
    fasting_text, hours_text = get('fasting_required'), get('fasting_hours')
    hint_required, hint_hours = fasting_hint(fasting_text) if fasting_text else fasting_hint(details)
    if fasting_text:
        try:
            v['fasting_required'] = parse_bool(fasting_text)
        except ValueError:
            if hint_required:
                v['fasting_required'] = True
            else:
                row.warnings.append(f'Fasting "{fasting_text}" is not yes/no; ignored.')
    elif hint_required:
        v['fasting_required'] = True
    if hours_text:
        try:
            v['fasting_duration_hours'] = parse_hours(hours_text)
        except ValueError as e:
            row.warnings.append(f'Fasting hours {e}; ignored.')
    elif v.get('fasting_required') and hint_hours:
        v['fasting_duration_hours'] = hint_hours
    if v.get('fasting_required') is False:
        v['fasting_duration_hours'] = 0

    for col, fld in (('description', 'description'), ('preparation', 'preparation_instructions')):
        text = get(col)
        if text:
            v[fld] = text

    active = get('is_available')
    if active:
        try:
            v['is_available'] = parse_bool(active)
        except ValueError:
            row.warnings.append(f'Status "{active}" is not active/inactive; ignored.')

    return row


# ───────────────────────── planning ─────────────────────────

def _plan(rows, *, mode, create_categories, default_category, on_duplicate='block'):
    codes = [r.code for r in rows if r.code]
    existing = {
        normalize_code(t.code): t
        for t in DiagnosticTest.objects.annotate(code_u=Upper('code'))
        .filter(code_u__in=codes).select_related('category')
    }
    # Codes are stored as typed; also catch "BC 017A" stored with a space.
    if len(existing) < len(set(codes)):
        missing = set(codes) - set(existing)
        for t in DiagnosticTest.objects.filter(code__contains=' ').select_related('category'):
            if normalize_code(t.code) in missing:
                existing[normalize_code(t.code)] = t

    by_name = {c.name.lower(): c for c in Category.objects.all()}
    by_slug = {c.slug: c for c in by_name.values()}
    new_categories = {}
    first_seen = {}
    names = dedupe.catalogue_index()         # existing master tests
    file_names = dedupe.NameIndex()          # new tests earlier in this file

    for row in rows:
        if row.code:
            if row.code in first_seen:
                row.errors.append(f'Duplicate code: already used on row {first_seen[row.code]}.')
            else:
                first_seen[row.code] = row.line
        row.test = existing.get(row.code)

        if row.test is None:
            if not row.name:
                row.errors.append('Name is required for a new test.')
            if 'base_price' not in row.values and not any('Price' in e or 'MRP' in e for e in row.errors):
                row.errors.append('Price or MRP is required for a new test.')

        # Category
        if row.category_text:
            key = row.category_text.lower()
            cat = by_name.get(key) or by_slug.get(slugify(row.category_text))
            if cat is None and key in new_categories:
                cat, row.category_is_new = new_categories[key], True
            if cat is None:
                if create_categories:
                    cat = Category(name=row.category_text[:100])
                    new_categories[key] = cat
                    row.category_is_new = True
                else:
                    row.errors.append(f'Unknown category "{row.category_text}".')
            row.category = cat
        elif row.test is None:
            row.category = default_category
            if default_category is None:
                row.warnings.append('No category given.')

        if row.errors:
            row.action = 'error'
            continue

        if row.test is not None and row.test.merged_into_id:
            row.action = 'skip'
            row.warnings.append(f'Code {row.code} was merged into test id {row.test.merged_into_id}; '
                                'edit that test instead.')
            continue

        if row.test is None and _flag_duplicate(row, names, file_names, on_duplicate):
            continue

        if row.test is None:
            row.action = 'create'
            if 'sample_types' not in row.values:
                row.values['sample_types'] = ['BLOOD']
                row.warnings.append('No sample type given; set to Blood.')
            if row.values.get('fasting_required') and not row.values.get('fasting_duration_hours'):
                row.values['fasting_duration_hours'] = DEFAULT_FASTING_HOURS
                row.warnings.append(f'Fasting hours not given; set to {DEFAULT_FASTING_HOURS}.')
            file_names.add({'id': f'row-{row.line}', 'name': row.name, 'code': row.code})
        elif mode == 'create_only':
            row.action = 'skip'
            row.warnings.append('A test with this code already exists; left unchanged.')
        else:
            row.changes = _diff(row)
            row.action = 'update' if row.changes else 'unchanged'

    return rows, list(new_categories.values())


def _flag_duplicate(row, names, file_names, on_duplicate):
    """New code, same test (by name) as one already in the catalogue or earlier in the file."""
    if not row.name:
        return False
    same = names.strong(row.name)
    in_file = file_names.strong(row.name)
    if not (same or in_file):
        near = names.possible(row.name)
        if near:
            row.warnings.append('Similar name already in the catalogue: '
                                + ', '.join(f'"{t["name"]}" ({t["code"]})' for t in near[:3]) + '. Check it is not the same test.')
        return False
    row.duplicate_of = [dedupe.brief(t) for t in same] + [
        {'id': None, 'code': t['code'], 'name': t['name'], 'line': int(t['id'][4:])} for t in in_file
    ]
    where = (f'the catalogue as "{same[0]["name"]}" ({same[0]["code"]})' if same
             else f'this file as "{in_file[0]["name"]}" ({in_file[0]["code"]}, row {in_file[0]["id"][4:]})')
    if on_duplicate == 'create':
        row.warnings.append(f'Same test as {where}; created anyway (on_duplicate=create).')
        return False
    row.action = 'duplicate'
    row.warnings.append(f'Same test already in {where}. Not created: add this code on the partner\'s menu, '
                        'merge later, or re-run with on_duplicate=create.')
    return True


def _diff(row):
    t, changes = row.test, {}
    for fld, new in row.values.items():
        old = getattr(t, fld)
        if fld == 'sample_types':
            old = t.sample_types or ([t.sample_type] if t.sample_type else [])
            if list(old) != list(new):
                changes[fld] = {'from': sample_types_label(old), 'to': sample_types_label(new)}
        elif isinstance(new, Decimal):
            if old is None or Decimal(old) != new:
                changes[fld] = {'from': _num(old), 'to': _num(new)}
        elif old != new:
            changes[fld] = {'from': old, 'to': new}
    if row.category is not None and row.category.pk != t.category_id:
        changes['category'] = {'from': t.category.name if t.category_id else None, 'to': row.category.name}
    return changes


# ───────────────────────── entry point ─────────────────────────

def run_import(uploaded, *, dry_run=True, mode='upsert', create_categories=True,
               default_category=None, skip_invalid=True, on_duplicate='block'):
    """Parse, plan and (unless dry_run) apply. Returns a JSON-ready report."""
    if mode not in MODES:
        raise ImportFileError(f'mode must be one of: {", ".join(MODES)}.')
    if on_duplicate not in ON_DUPLICATE:
        raise ImportFileError(f'on_duplicate must be one of: {", ".join(ON_DUPLICATE)}.')

    header, data, header_line = read_table(uploaded)
    cols, labels, ignored = map_columns(header)
    if 'code' not in cols:
        raise ImportFileError('The file needs a "Code" column: it is how a re-upload finds the same test.')
    if not ({'price', 'mrp'} & set(cols)):
        raise ImportFileError('The file needs a "Price" or "MRP" column.')

    rows = []
    for offset, cells in enumerate(data, start=1):
        if not any(cells):
            continue
        rows.append(parse_row(header_line + offset, cells, cols))
    if not rows:
        raise ImportFileError('The file has a header but no rows.')
    if len(rows) > MAX_ROWS:
        raise ImportFileError(f'The file has {len(rows)} rows. Import at most {MAX_ROWS} at a time.')

    rows, new_categories = _plan(rows, mode=mode, create_categories=create_categories,
                                 default_category=default_category, on_duplicate=on_duplicate)
    report = _report(rows, labels, ignored, new_categories, dry_run=dry_run)
    if dry_run:
        return report

    errors = report['summary']['error']
    if errors and not skip_invalid:
        report['committed'] = False
        report['message'] = f'Nothing was imported: {errors} row(s) have errors.'
        return report

    created, updated = _apply(rows, new_categories)
    report.update(committed=True, created=created, updated=updated,
                  message=f'Imported {created} new and updated {updated} existing test(s).'
                          + (f' {errors} row(s) with errors were skipped.' if errors else ''))
    return report


def _report(rows, labels, ignored, new_categories, *, dry_run):
    counts = {k: 0 for k in ('create', 'update', 'unchanged', 'skip', 'duplicate', 'error')}
    for r in rows:
        counts[r.action] += 1
    return {
        'dry_run': dry_run,
        'summary': {
            'total': len(rows),
            **counts,
            'with_warnings': sum(1 for r in rows if r.warnings),
            'new_categories': sorted(c.name for c in new_categories),
        },
        'columns': {'mapped': labels, 'ignored': ignored},
        'rows': [r.as_dict() for r in rows],
    }


@transaction.atomic
def _apply(rows, new_categories):
    # Categories first (a concurrent request may have just made one with the same name).
    for cat in new_categories:
        found = Category.objects.filter(name__iexact=cat.name).first()
        if found:
            cat.pk, cat.id, cat.slug = found.pk, found.id, found.slug
        else:
            cat.save()

    now = timezone.now()
    to_create, to_update, update_fields = [], [], {'updated_at'}
    for row in rows:
        if row.action == 'create':
            test = DiagnosticTest(code=row.code, description='', **row.values)
            test.category = row.category
            test.sync_sample_type()
            to_create.append(test)
        elif row.action == 'update':
            test = row.test
            for fld in row.changes:
                if fld == 'category':
                    test.category = row.category
                    update_fields.add('category')
                else:
                    setattr(test, fld, row.values[fld])
                    update_fields.add(fld)
            if 'sample_types' in row.changes:
                test.sync_sample_type()
                update_fields.add('sample_type')
            test.updated_at = now          # bulk_update skips auto_now
            to_update.append(test)

    try:
        DiagnosticTest.objects.bulk_create(to_create, batch_size=500)
        if to_update:
            DiagnosticTest.objects.bulk_update(to_update, sorted(update_fields), batch_size=500)
    except IntegrityError as exc:
        raise ImportConflict('The catalogue changed while importing (a code was added elsewhere). Preview the file again.') from exc
    return len(to_create), len(to_update)


class ImportConflict(Exception):
    """The database changed between planning and writing."""
