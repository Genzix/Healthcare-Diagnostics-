from django.test import TestCase
from rest_framework.test import APIClient
from rest_framework import status
from .models import Category, DiagnosticTest, HealthPackage


class DiagnosticsCatalogTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.category = Category.objects.create(
            name="Pathology",
            slug="pathology",
            description="Blood and urine laboratory testing"
        )

    def test_category_create_and_list(self):
        # Create category via API
        res = self.client.post('/api/categories/', {
            'name': 'Radiology',
            'description': 'X-ray, MRI, CT scans'
        }, format='json')
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertTrue(res.data['success'])
        self.assertEqual(res.data['category']['name'], 'Radiology')

        # List categories
        list_res = self.client.get('/api/categories/')
        self.assertEqual(list_res.status_code, status.HTTP_200_OK)
        self.assertEqual(list_res.data['count'], 2)

    def test_diagnostic_test_crud_flow(self):
        # 1. Create a diagnostic test
        test_data = {
            'name': 'Complete Blood Count (CBC)',
            'code': 'CBC-001',
            'category': self.category.id,
            'description': 'Evaluates overall health and detects a wide range of disorders.',
            'sample_type': 'BLOOD',
            'fasting_required': False,
            'fasting_duration_hours': 0,
            'turnaround_time_hours': 12,
            'preparation_instructions': 'No special preparation needed.',
            'base_price': '299.00',
            'is_available': True
        }
        create_res = self.client.post('/api/tests/', test_data, format='json')
        self.assertEqual(create_res.status_code, status.HTTP_201_CREATED)
        self.assertTrue(create_res.data['success'])
        test_id = create_res.data['test']['id']

        # 2. Get test detail
        get_res = self.client.get(f'/api/tests/{test_id}/')
        self.assertEqual(get_res.status_code, status.HTTP_200_OK)
        self.assertEqual(get_res.data['test']['code'], 'CBC-001')
        self.assertEqual(get_res.data['test']['base_price'], '299.00')

        # 3. Update test (PATCH)
        patch_res = self.client.patch(f'/api/tests/{test_id}/', {'base_price': '350.00'}, format='json')
        self.assertEqual(patch_res.status_code, status.HTTP_200_OK)
        self.assertEqual(patch_res.data['test']['base_price'], '350.00')

        # 4. Filter tests
        list_res = self.client.get('/api/tests/?search=CBC')
        self.assertEqual(list_res.status_code, status.HTTP_200_OK)
        self.assertEqual(list_res.data['count'], 1)

        # 5. Delete test
        del_res = self.client.delete(f'/api/tests/{test_id}/')
        self.assertEqual(del_res.status_code, status.HTTP_200_OK)
        self.assertFalse(DiagnosticTest.objects.filter(id=test_id).exists())

    def test_health_package_create_and_detail(self):
        # Create 2 tests
        t1 = DiagnosticTest.objects.create(
            name='Test 1', code='T1', category=self.category,
            description='Test 1', sample_type='BLOOD', base_price='100.00'
        )
        t2 = DiagnosticTest.objects.create(
            name='Test 2', code='T2', category=self.category,
            description='Test 2', sample_type='BLOOD', base_price='200.00'
        )

        # Create package
        pkg_data = {
            'name': 'Wellness Duo Package',
            'code': 'WELL-DUO',
            'description': 'Includes test 1 and test 2',
            'price': '250.00',
            'market_price': '300.00',
            'test_ids': [t1.id, t2.id]
        }
        res = self.client.post('/api/packages/', pkg_data, format='json')
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertTrue(res.data['success'])
        pkg_id = res.data['package']['id']

        # Get package detail
        detail_res = self.client.get(f'/api/packages/{pkg_id}/')
        self.assertEqual(detail_res.status_code, status.HTTP_200_OK)
        self.assertEqual(detail_res.data['package']['tests_count'], 2)



# ───────────────────────── multi sample types ─────────────────────────

import io

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile

from .sample_types import infer_sample_types, parse_sample_types


class SampleTypeParsingTests(TestCase):
    def test_infers_types_from_lab_menu_text_in_order(self):
        cases = {
            'Serum (1ml)': ['BLOOD'],
            'WB-EDTA (3ml)': ['BLOOD'],
            'EDTA (1ml)': ['BLOOD'],
            '24 hrs vol + Urine 10 ml': ['URINE'],
            'Serum (2ml) / CSF (3 ml)': ['BLOOD', 'CSF'],
            'WB-EDTA/CSF (3ml) urine': ['BLOOD', 'CSF', 'URINE'],
            'Tissue in formalin': ['TISSUE'],
            'Bone Marrow- Na.Heparin(3ml)': ['TISSUE'],
            'Pleural Fluid(1ml)': ['BODY_FLUID'],
            'Nasopharyngeal & oral Swab': ['SWAB'],
            'Any Sample': ['OTHER'],
            'Sputum in Sterile Container': ['SPUTUM'],
        }
        for text, expected in cases.items():
            self.assertEqual(infer_sample_types(text), expected, text)

    def test_parse_accepts_lists_strings_and_reports_unknowns(self):
        self.assertEqual(parse_sample_types(['blood', 'URINE', 'Blood']), (['BLOOD', 'URINE'], []))
        self.assertEqual(parse_sample_types('Blood, Body fluid'), (['BLOOD', 'BODY_FLUID'], []))
        self.assertEqual(parse_sample_types('BLOOD'), (['BLOOD'], []))
        self.assertEqual(parse_sample_types('Blood, Moonrock'), (['BLOOD'], ['Moonrock']))


class MultiSampleTypeApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.cat = Category.objects.create(name='Biochemistry')

    def _create(self, **extra):
        body = {'name': 'CMV DNA PCR', 'code': 'MB05', 'category': self.cat.id, 'base_price': '4000.00', **extra}
        return self.client.post('/api/tests/', body, format='json')

    def test_create_with_several_sample_types_keeps_primary_in_sync(self):
        res = self._create(sample_types=['blood', 'CSF'])
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['test']['sample_types'], ['BLOOD', 'CSF'])
        self.assertEqual(res.data['test']['sample_type'], 'BLOOD')
        t = DiagnosticTest.objects.get(code='MB05')
        self.assertEqual((t.sample_type, t.sample_types), ('BLOOD', ['BLOOD', 'CSF']))

        res = self.client.patch(f'/api/tests/{t.id}/', {'sample_types': 'Urine'}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        t.refresh_from_db()
        self.assertEqual((t.sample_type, t.sample_types), ('URINE', ['URINE']))

    def test_legacy_single_sample_type_still_works(self):
        res = self._create(sample_type='SALIVA')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['test']['sample_types'], ['SALIVA'])

    def test_rejects_unknown_or_empty_sample_types(self):
        self.assertEqual(self._create(sample_types=['BLOOD', 'Moonrock']).status_code, 400)
        res = self._create(sample_types=[])
        self.assertEqual(res.status_code, 400)
        self.assertIn('sample_types', res.data['errors'])

    def test_filter_matches_any_listed_sample_type(self):
        self._create(sample_types=['BLOOD', 'CSF'])
        DiagnosticTest.objects.create(name='Urine R/M', code='CP1', description='', base_price='100', sample_types=['URINE'])
        self.assertEqual(self.client.get('/api/tests/?sample_type=CSF').data['count'], 1)
        self.assertEqual(self.client.get('/api/tests/?sample_type=URINE,CSF').data['count'], 2)
        self.assertEqual(self.client.get('/api/tests/?sample_type=STOOL').data['count'], 0)

    def test_mrp_is_stored_and_lab_price_is_admin_only(self):
        res = self._create(sample_types=['BLOOD'], mrp='5000', lab_price='2400')
        self.assertEqual(res.status_code, 201, res.data)
        t = DiagnosticTest.objects.get(code='MB05')
        self.assertEqual((t.mrp, t.lab_price, t.description), (5000, 2400, ''))
        public = self.client.get(f'/api/tests/{t.id}/').data['test']
        self.assertEqual(public['mrp'], 5000.0)
        self.assertNotIn('lab_price', public)
        admin = self.client.get(f'/api/admin/tests/{t.id}/').data['test']
        self.assertEqual(admin['lab_price'], '2400.00')

    def test_mrp_below_price_is_rejected(self):
        res = self._create(sample_types=['BLOOD'], mrp='100')
        self.assertEqual(res.status_code, 400)
        self.assertIn('mrp', res.data['errors'])


# ───────────────────────── bulk import ─────────────────────────

URL = '/api/admin/tests/import/'

MENU_CSV = """Sl No.,Code,Test Name,Category,Sample & Volume,MRP,L to L
1,S005,(HMGCR) 3-Hydroxy-3-Methylglutaryl-Coa Reductase,Biochemistry,Serum (1ml),"4,950",4200
2,BC 017A,Adenosine Deaminase (ADA) peritoneal fluid,Biochemistry,Peritoneal Fluid,600,300
3,S13,Anti Ganglioside Antibodies - IgG,Serology,Serum (2ml) / CSF (3 ml),8000,5500
4,BC079,Cholesterol - Total,Biochemistry,Serum (1ml) - Fasting,150,50
5,BC091,24 hrs Urine Cortisol,Biochemistry,24hrsVol + 10ml Urine,500,150
6,BC091,24Hrs Urine Cortisol,Biochemistry,Urine,500,150
7,X1,Bad price,Biochemistry,Serum,abc,
8,,No code,Biochemistry,Serum,100,
"""


def upload(text, name='menu.csv'):
    return SimpleUploadedFile(name, text.encode('utf-8'), content_type='text/csv')


class BulkImportTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        User = get_user_model()
        self.admin = User.objects.create_user(phone_number='+919800000777', role='ADMIN')
        self.client.force_authenticate(self.admin)

    def post(self, text=MENU_CSV, name='menu.csv', **opts):
        return self.client.post(URL, {'file': upload(text, name), **opts}, format='multipart')

    def test_requires_admin(self):
        anon = APIClient()
        self.assertIn(anon.post(URL, {'file': upload(MENU_CSV)}, format='multipart').status_code, (401, 403))
        patient = get_user_model().objects.create_user(phone_number='+919800000778')
        anon.force_authenticate(patient)
        self.assertEqual(anon.post(URL, {'file': upload(MENU_CSV)}, format='multipart').status_code, 403)

    def test_dry_run_previews_without_writing(self):
        res = self.post()
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(res.data['dry_run'])
        s = res.data['summary']
        self.assertEqual((s['total'], s['create'], s['error']), (8, 5, 3))
        self.assertEqual(s['new_categories'], ['Biochemistry', 'Serology'])
        self.assertEqual(DiagnosticTest.objects.count(), 0)
        self.assertEqual(Category.objects.count(), 0)

        rows = {r['line']: r for r in res.data['rows']}
        self.assertEqual(rows[2]['price'], 4950.0)                       # "4,950" parsed
        self.assertEqual(rows[3]['code'], 'BC017A')                      # spaces in code removed
        self.assertEqual(rows[4]['sample_types'], ['BLOOD', 'CSF'])      # multi sample inferred
        self.assertIn('Duplicate code', rows[7]['errors'][0])
        self.assertTrue(rows[8]['errors'])                               # bad price
        self.assertIn('Code is required', rows[9]['errors'][0])
        self.assertEqual(res.data['columns']['ignored'], [])             # "Sl No." is expected

    def test_commit_creates_valid_rows_and_skips_errors(self):
        res = self.post(dry_run='false')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual((res.data['created'], res.data['updated']), (5, 0))
        t = DiagnosticTest.objects.get(code='S13')
        self.assertEqual((t.sample_type, t.sample_types, t.mrp, t.lab_price, t.base_price),
                         ('BLOOD', ['BLOOD', 'CSF'], 8000, 5500, 8000))
        self.assertEqual(t.category.name, 'Serology')
        chol = DiagnosticTest.objects.get(code='BC079')
        self.assertTrue(chol.fasting_required)
        self.assertEqual(chol.fasting_duration_hours, 8)
        self.assertEqual(DiagnosticTest.objects.get(code='BC091').name, '24 hrs Urine Cortisol')  # first wins

    def test_reupload_updates_only_changed_fields_and_keeps_blanks(self):
        self.post(dry_run='false')
        t = DiagnosticTest.objects.get(code='S005')
        t.description = 'Kept'
        t.save()
        sheet = 'code,name,mrp,price,lab_price\nS005,,5200,5000,\nBC079,Cholesterol - Total,150,,\n'
        res = self.post(sheet)
        rows = {r['code']: r for r in res.data['rows']}
        self.assertEqual(rows['S005']['action'], 'update')
        self.assertEqual(set(rows['S005']['changes']), {'mrp', 'base_price'})
        self.assertEqual(rows['BC079']['action'], 'unchanged')

        self.post(sheet, dry_run='false')
        t.refresh_from_db()
        self.assertEqual((t.mrp, t.base_price, t.lab_price, t.description), (5200, 5000, 4200, 'Kept'))
        self.assertIn('Reductase', t.name)                               # blank name left alone

    def test_create_only_mode_skips_existing(self):
        self.post(dry_run='false')
        res = self.post('code,name,mrp\nS005,Renamed,1\nNEW1,New test,99\n', mode='create_only', dry_run='false')
        self.assertEqual((res.data['created'], res.data['summary']['skip']), (1, 1))
        self.assertNotEqual(DiagnosticTest.objects.get(code='S005').name, 'Renamed')

    def test_strict_mode_imports_nothing_when_any_row_fails(self):
        res = self.post(dry_run='false', skip_invalid='false')
        self.assertEqual(res.status_code, 400)
        self.assertFalse(res.data['committed'])
        self.assertEqual(DiagnosticTest.objects.count(), 0)

    def test_unknown_category_is_an_error_when_creation_is_off(self):
        Category.objects.create(name='Biochemistry')
        res = self.post(create_categories='false')
        rows = {r['code']: r for r in res.data['rows']}
        self.assertEqual(rows['S005']['action'], 'create')
        self.assertIn('Unknown category', rows['S13']['errors'][0])

    def test_mrp_lower_than_price_is_an_error(self):
        res = self.post('code,name,price,mrp\nA1,Test A,500,400\n')
        self.assertIn('MRP', res.data['rows'][0]['errors'][0])

    def test_reads_xlsx_with_title_rows_above_the_header(self):
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.append(['TEST MENU'])
        ws.append([])
        ws.append(['Code', 'Test Name', 'Sample type', 'Price', 'TAT'])
        ws.append(['H10', 'CBC', 'Blood', 250, '1 day'])
        ws.append([12297, 'Biotinidase', 'Blood; Urine', 5000.0, ''])
        buf = io.BytesIO()
        wb.save(buf)
        f = SimpleUploadedFile('menu.xlsx', buf.getvalue())
        res = self.client.post(URL, {'file': f, 'dry_run': 'false'}, format='multipart')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(DiagnosticTest.objects.get(code='H10').turnaround_time_hours, 24)
        self.assertEqual(DiagnosticTest.objects.get(code='12297').sample_types, ['BLOOD', 'URINE'])

    def test_rejects_files_it_cannot_use(self):
        self.assertEqual(self.post('a,b\n1,2\n').status_code, 400)                      # no header
        self.assertEqual(self.post('name,price\nCBC,100\n').status_code, 400)            # no code column
        self.assertEqual(self.post('x', name='menu.pdf').status_code, 400)
        res = self.client.post(URL, {}, format='multipart')
        self.assertEqual(res.status_code, 400)

    def test_template_download(self):
        res = self.client.get('/api/admin/tests/import/template/')
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.content.decode().startswith('code,name,category,sample_types'))


class CategoryCountTests(TestCase):
    """A category chip's count must equal what /api/tests/?category= then lists."""

    def setUp(self):
        from decimal import Decimal
        from partners.test_menu import make_partner
        self.client = APIClient()
        self.bio = Category.objects.create(name='Biochemistry')
        self.empty = Category.objects.create(name='Dihydrotestosterone')   # stray import row
        mk = lambda code, **kw: DiagnosticTest.objects.create(
            name=code, code=code, category=kw.pop('category', self.bio), description='',
            base_price=Decimal('300'), **kw)
        self.kept = mk('BC1')
        mk('BC2')
        mk('BC3', is_available=False)
        mk('BC4', merged_into=self.kept)
        mk('DHT', category=self.empty, is_available=False)
        make_partner('Lab A')          # FULL menu, pincode 500081

    def counts(self, **params):
        res = self.client.get('/api/categories/', params)
        self.assertEqual(res.status_code, 200)
        return {c['name']: (c['tests_count'], c['total_tests']) for c in res.data['categories']}

    def listed(self, **params):
        return len(self.client.get('/api/tests/', {'category': self.bio.id, **params}).data['tests'])

    def test_counts_only_listable_tests(self):
        self.assertEqual(self.counts(), {'Biochemistry': (2, 4), 'Dihydrotestosterone': (0, 1)})

    def test_listed_mode_matches_catalogue_and_drops_empty(self):
        self.assertEqual(self.counts(listed='true'), {'Biochemistry': (2, 4)})
        self.assertEqual(self.listed(), 2)

    def test_listed_mode_follows_the_area(self):
        self.assertEqual(self.counts(listed='true', pincode='500081'), {'Biochemistry': (2, 4)})
        self.assertEqual(self.counts(listed='true', pincode='110001'), {})   # no lab there
        self.assertEqual(self.listed(pincode='110001'), 0)
