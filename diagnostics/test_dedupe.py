"""One master test per real test: patient list rollup, duplicate guards, duplicates report and merge."""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from rest_framework.test import APIClient

from partners.models import DiagnosticPartner, PartnerServiceArea, PartnerTestPricing

from .dedupe import NameIndex
from .models import Category, DiagnosticTest, HealthPackage

User = get_user_model()


def partner(name, pincode='500081', **kw):
    n = DiagnosticPartner.objects.count() + 1
    return DiagnosticPartner.objects.create(
        centre_name=name, license_number=f'LIC-D-{n}', contact_person='Ops', contact_phone='+919800000002',
        contact_email=f'd{n}@lab.com', address_line='Street', city='Hyderabad', state='TS', pincode=pincode,
        status='ACTIVE', **kw,
    )


def test_row(name, code, price='400', **kw):
    return DiagnosticTest.objects.create(name=name, code=code, description='', base_price=Decimal(price), **kw)


class NameMatchingTests(SimpleTestCase):
    def match(self, a, b):
        idx = NameIndex([{'id': 1, 'name': b, 'code': 'X'}])
        return bool(idx.strong(a))

    def test_same_test_different_names(self):
        for a, b in [
            ('CBC', 'Complete Blood Count (CBC)'),
            ('C.B.C. Test', 'Complete Blood Count'),
            ('Haemogram', 'Hemogram'),
            ('Total Cholesterol Test', 'Serum Cholesterol - Total'),
            ('TSH', 'Thyroid Stimulating Hormone'),
            ('HbA1c', 'Glycated Haemoglobin (HbA1c)'),
            ('Vitamin D 3', 'Vitamin D3'),
            ('S. Creatinine', 'Creatinine'),
            ('Fasting Glucose', 'Glucose (Fasting)'),
        ]:
            with self.subTest(a=a, b=b):
                self.assertTrue(self.match(a, b))

    def test_different_tests_stay_apart(self):
        for a, b in [
            ('Glucose (Fasting)', 'Glucose (PP)'),
            ('Urine Creatinine', 'Creatinine'),
            ('Vitamin B12', 'Vitamin B1'),
            ('T3 Total', 'T4 Total'),
            ('Lipid Profile (Fasting)', 'Lipid Profile (Random)'),
        ]:
            with self.subTest(a=a, b=b):
                self.assertFalse(self.match(a, b))

    def test_typo_is_only_possible(self):
        idx = NameIndex([{'id': 1, 'name': 'Total Cholesterol', 'code': 'X'}])
        self.assertEqual(idx.strong('Cholestrol Total'), [])
        self.assertEqual([t['id'] for t in idx.possible('Cholestrol Total')], [1])


class PatientCatalogueTests(TestCase):
    """Same test at many labs under many codes -> one row with the price range."""

    def setUp(self):
        self.client = APIClient()
        self.cbc = test_row('Complete Blood Count (CBC)', 'H01', '400', mrp=Decimal('600'))
        self.tsh = test_row('TSH', 'BC10', '300')
        self.a = partner('Lab A')
        self.b = partner('Lab B', pincode='500032')
        self.c = partner('Lab C', menu_mode='CUSTOM')       # sells only what's on its menu
        PartnerTestPricing.objects.create(partner=self.a, test=self.cbc, code='A-HEMO-1', price=Decimal('350'))
        PartnerTestPricing.objects.create(partner=self.b, test=self.cbc, code='HM001', price=Decimal('480'),
                                          mrp=Decimal('700'))
        PartnerTestPricing.objects.create(partner=self.c, test=self.cbc, code='C-CBC')
        PartnerTestPricing.objects.create(partner=self.b, test=self.tsh, partner_paused=True)

    def list(self, **params):
        res = self.client.get('/api/tests/', params)
        self.assertEqual(res.status_code, 200, res.data)
        return {t['code']: t for t in res.data['tests']}, res.data

    def test_one_row_per_test_with_lab_count_and_price_range(self):
        tests, body = self.list()
        self.assertEqual(set(tests), {'H01', 'BC10'})
        cbc = tests['H01']
        self.assertEqual(cbc['labs_count'], 3)                   # A, B and CUSTOM lab C (on its menu)
        self.assertEqual(cbc['availability']['price_from'], 350.0)
        self.assertEqual(cbc['availability']['price_to'], 480.0)
        self.assertEqual(cbc['availability']['mrp'], 600.0)       # catalogue MRP for Lab A's offer
        self.assertEqual(tests['BC10']['labs_count'], 1)          # B paused it, C doesn't list it
        self.assertEqual(body['labs_in_area'], 3)
        self.assertNotIn('lab_price', cbc)

    def test_any_lab_code_finds_the_one_master_test(self):
        for code in ('HM001', 'a-hemo-1', 'C-CBC', 'H01'):
            with self.subTest(code=code):
                tests, _ = self.list(search=code)
                self.assertEqual(list(tests), ['H01'])

    def test_test_no_lab_sells_is_hidden(self):
        lonely = test_row('Rare Assay', 'R1')
        PartnerTestPricing.objects.create(partner=self.a, test=lonely, is_available=False)
        PartnerTestPricing.objects.create(partner=self.b, test=lonely, partner_paused=True)
        tests, _ = self.list()
        self.assertNotIn('R1', tests)
        tests, _ = self.list(include_unavailable='true')
        self.assertEqual(tests['R1']['labs_count'], 0)

    def test_pincode_scopes_to_nearby_labs(self):
        PartnerServiceArea.objects.create(partner=self.a, city='Hyderabad', pincode='500050', is_active=True)
        tests, body = self.list(pincode='500050')
        self.assertEqual(body['labs_in_area'], 1)
        self.assertEqual(tests['H01']['labs_count'], 1)
        self.assertEqual(tests['H01']['price_from'], 350.0)
        tests, body = self.list(pincode='110001')                # no lab there
        self.assertEqual((body['labs_in_area'], tests), (0, {}))

    def test_sort_by_lowest_price(self):
        _, body = self.list(sort='price')
        self.assertEqual([t['code'] for t in body['tests']], ['BC10', 'H01'])

    def test_detail_shows_availability(self):
        res = self.client.get(f'/api/tests/{self.cbc.pk}/')
        self.assertEqual(res.data['test']['labs_count'], 3)

    def test_packages_get_the_same_rollup(self):
        HealthPackage.objects.create(name='Full Body', code='PK1', description='', price=Decimal('1500'))
        res = self.client.get('/api/packages/')
        self.assertEqual(res.data['packages'][0]['labs_count'], 2)   # FULL labs A and B; C is CUSTOM


class DuplicateGuardTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(User.objects.create_user(phone_number='+919800000555', role='ADMIN'))
        self.cat = Category.objects.create(name='Haematology')
        self.cbc = test_row('Complete Blood Count (CBC)', 'H01', category=self.cat)

    def test_admin_create_blocks_same_test_under_new_code(self):
        body = {'name': 'CBC', 'code': 'HM001', 'base_price': '400', 'category': self.cat.pk}
        res = self.client.post('/api/admin/tests/', body, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertIn('duplicate_of', res.data['errors'])
        res = self.client.post('/api/admin/tests/', {**body, 'allow_duplicate': True}, format='json')
        self.assertEqual(res.status_code, 201, res.data)

    def test_admin_create_allows_different_test(self):
        res = self.client.post('/api/admin/tests/', {'name': 'Glucose (PP)', 'code': 'G2', 'base_price': '90'},
                               format='json')
        self.assertEqual(res.status_code, 201, res.data)

    def import_csv(self, text, **opts):
        f = SimpleUploadedFile('lab.csv', text.encode(), content_type='text/csv')
        return self.client.post('/api/admin/tests/import/', {'file': f, **opts}, format='multipart')

    def test_import_flags_other_labs_code_for_same_test(self):
        csv = ('Code,Test Name,Price\n'
               'HM002,CBC,450\n'                      # same test as H01
               'HM003,Thyroid Stimulating Hormone (TSH),300\n'
               'HM004,TSH,300\n'                      # same as the row above
               'H01,Complete Blood Count (CBC),420\n')  # existing code: normal update
        res = self.import_csv(csv, dry_run='false')
        self.assertEqual(res.status_code, 200, res.data)
        rows = {r['code']: r for r in res.data['rows']}
        self.assertEqual(rows['HM002']['action'], 'duplicate')
        self.assertEqual(rows['HM002']['duplicate_of'][0]['code'], 'H01')
        self.assertEqual(rows['HM003']['action'], 'create')
        self.assertEqual(rows['HM004']['action'], 'duplicate')
        self.assertEqual(rows['HM004']['duplicate_of'][0]['line'], 3)
        self.assertEqual(rows['H01']['action'], 'update')
        self.assertFalse(DiagnosticTest.objects.filter(code__in=['HM002', 'HM004']).exists())
        self.assertEqual(res.data['summary']['duplicate'], 2)

    def test_import_on_duplicate_create_overrides(self):
        res = self.import_csv('Code,Test Name,Price\nHM002,CBC,450\n', dry_run='false', on_duplicate='create')
        self.assertEqual(res.data['rows'][0]['action'], 'create')
        self.assertTrue(DiagnosticTest.objects.filter(code='HM002').exists())


class MergeTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(User.objects.create_user(phone_number='+919800000556', role='ADMIN'))
        self.keep = test_row('Complete Blood Count (CBC)', 'H01')
        self.dup = test_row('CBC', 'HM001')
        self.dup2 = test_row('C.B.C. Test', 'X9')
        self.a, self.b = partner('Lab A'), partner('Lab B')
        PartnerTestPricing.objects.create(partner=self.a, test=self.keep, code='A-CBC', price=Decimal('350'))
        PartnerTestPricing.objects.create(partner=self.a, test=self.dup, code='A-OLD')      # conflict
        PartnerTestPricing.objects.create(partner=self.b, test=self.dup, code='HM001', price=Decimal('480'))
        self.pkg = HealthPackage.objects.create(name='Basic', code='PK1', description='', price=Decimal('900'))
        self.pkg.tests.add(self.dup)

    def test_duplicates_report_groups_them(self):
        res = self.client.get('/api/admin/tests/duplicates/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['groups_count'], 1)
        g = res.data['groups'][0]
        self.assertEqual({t['code'] for t in g['tests']}, {'H01', 'HM001', 'X9'})
        self.assertIn(g['suggested_keep'], (self.keep.pk, self.dup.pk))

    def test_merge_dry_run_then_apply(self):
        body = {'keep': self.keep.pk, 'merge': [self.dup.pk, self.dup2.pk]}
        res = self.client.post('/api/admin/tests/merge/', body, format='json')
        self.assertTrue(res.data['dry_run'])
        self.assertEqual([m['code'] for m in res.data['partner_codes_moved']], ['HM001'])
        self.assertEqual([m['code'] for m in res.data['partner_conflicts']], ['A-OLD'])
        self.assertEqual(PartnerTestPricing.objects.filter(test=self.keep).count(), 1)   # untouched

        res = self.client.post('/api/admin/tests/merge/', {**body, 'dry_run': False}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        # Lab B keeps its own code and price, now on the master test.
        row = PartnerTestPricing.objects.get(partner=self.b)
        self.assertEqual((row.test_id, row.code, row.price), (self.keep.pk, 'HM001', Decimal('480')))
        self.assertEqual(list(self.pkg.tests.all()), [self.keep])
        self.dup.refresh_from_db()
        self.assertEqual((self.dup.merged_into_id, self.dup.is_available), (self.keep.pk, False))

        # Patients: one CBC, findable by either lab's code; an old link opens the kept test.
        anon = APIClient()
        tests = anon.get('/api/tests/', {'search': 'HM001'}).data['tests']
        self.assertEqual([t['code'] for t in tests], ['H01'])
        self.assertEqual(tests[0]['labs_count'], 2)
        detail = anon.get(f'/api/tests/{self.dup.pk}/').data
        self.assertEqual((detail['test']['id'], detail['merged_from']), (self.keep.pk, self.dup.pk))
        self.assertEqual(self.client.get('/api/admin/tests/duplicates/').data['groups_count'], 0)

    def test_merge_rejects_bad_input(self):
        url = '/api/admin/tests/merge/'
        self.assertEqual(self.client.post(url, {'keep': self.keep.pk, 'merge': []}, format='json').status_code, 400)
        self.assertEqual(self.client.post(url, {'keep': 999, 'merge': [self.dup.pk]}, format='json').status_code, 404)
        anon = APIClient().post(url, {'keep': self.keep.pk, 'merge': [self.dup.pk]}, format='json')
        self.assertIn(anon.status_code, (401, 403))

    def test_import_of_merged_code_is_skipped(self):
        self.client.post('/api/admin/tests/merge/', {'keep': self.keep.pk, 'merge': [self.dup.pk], 'dry_run': False},
                         format='json')
        f = SimpleUploadedFile('lab.csv', b'Code,Test Name,Price\nHM001,CBC,500\n', content_type='text/csv')
        res = self.client.post('/api/admin/tests/import/', {'file': f, 'dry_run': 'false'}, format='multipart')
        self.assertEqual(res.data['rows'][0]['action'], 'skip')
