from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from bookings.services import calculate_booking_pricing, public_pricing, _item_templates
from diagnostics.models import Category, DiagnosticTest, HealthPackage
from partners import menu
from partners.models import DiagnosticPartner, PartnerTestPricing

User = get_user_model()


def make_partner(name, city='Hyderabad', user=None, **kw):
    n = DiagnosticPartner.objects.count() + 1
    return DiagnosticPartner.objects.create(
        user=user, centre_name=name, license_number=f'LIC-M-{n}', contact_person='Ops',
        contact_phone='+919800000002', contact_email=f'm{n}@lab.com', address_line='Street',
        city=city, state='TS', pincode='500081', status='ACTIVE', **kw,
    )


class MenuFixture(TestCase):
    def setUp(self):
        self.cat = Category.objects.create(name='Biochemistry')
        self.cbc = DiagnosticTest.objects.create(
            name='CBC', code='H01', category=self.cat, description='', sample_type='BLOOD',
            base_price=Decimal('400'), mrp=Decimal('600'), lab_price=Decimal('200'),
        )
        self.tsh = DiagnosticTest.objects.create(
            name='TSH', code='BC10', category=self.cat, description='', sample_type='BLOOD',
            base_price=Decimal('300'),
        )
        self.pkg = HealthPackage.objects.create(
            name='Full Body', code='PK1', description='', price=Decimal('1500'), market_price=Decimal('3000'),
        )
        self.a = make_partner('1MinDoc Diagnostics')
        self.b = make_partner('Vijaya Labs', payout_percent=Decimal('60'))
        self.admin = User.objects.create_user(phone_number='+919800000099', is_staff=True, is_phone_verified=True)
        self.client = APIClient()


class PartnerCodeTests(MenuFixture):
    def test_codes_are_generated_readable_and_unique(self):
        self.assertEqual(self.a.code, '1MID-HYD')
        self.assertEqual(self.b.code, 'VIJL-HYD')
        dup = make_partner('1MinDoc Diagnostics')
        self.assertEqual(dup.code, '1MID-HYD2')

    def test_offering_code_defaults_to_partner_and_item_code(self):
        row = PartnerTestPricing.objects.create(partner=self.a, test=self.cbc)
        self.assertEqual(row.code, '1MID-HYD-H01')


class ResolutionTests(MenuFixture):
    def test_full_menu_inherits_catalogue_prices(self):
        o = menu.offers_for(self.a, 'test', [self.cbc.pk])[self.cbc.pk]
        self.assertTrue(o.offered)
        self.assertEqual((o.mrp, o.price, o.partner_price), (Decimal('600'), Decimal('400'), Decimal('200')))
        self.assertEqual(o.sources, {'price': 'catalogue', 'mrp': 'catalogue', 'partner_price': 'catalogue'})

    def test_overrides_and_payout_percent_fallback(self):
        PartnerTestPricing.objects.create(partner=self.b, test=self.tsh, price=Decimal('250'), mrp=Decimal('500'))
        o = menu.offers_for(self.b, 'test', [self.tsh.pk])[self.tsh.pk]
        self.assertEqual((o.mrp, o.price), (Decimal('500'), Decimal('250')))
        self.assertEqual(o.partner_price, Decimal('150.00'))  # 60% of 250
        self.assertEqual(o.sources['partner_price'], 'percent')

    def test_custom_menu_only_offers_added_items_and_pause_hides(self):
        self.a.menu_mode = 'CUSTOM'
        self.a.save()
        offers = menu.offers_for(self.a, 'test', [self.cbc.pk, self.tsh.pk])
        self.assertFalse(offers[self.cbc.pk].offered)
        menu.set_on_menu(self.a, 'test', [self.cbc.pk])
        self.assertTrue(menu.offers_for(self.a, 'test', [self.cbc.pk])[self.cbc.pk].offered)
        menu.set_paused(self.a, 'test', self.cbc.pk, True)
        self.assertFalse(menu.offers_for(self.a, 'test', [self.cbc.pk])[self.cbc.pk].offered)

    def test_price_edit_does_not_add_item_to_custom_menu(self):
        self.a.menu_mode = 'CUSTOM'
        self.a.save()
        menu.update(self.a, 'test', [{'id': self.tsh.pk, 'price': 280}])
        self.assertFalse(menu.offers_for(self.a, 'test', [self.tsh.pk])[self.tsh.pk].offered)

    def test_update_validates_price_order(self):
        with self.assertRaises(menu.MenuError) as e:
            menu.update(self.a, 'test', [{'id': self.cbc.pk, 'price': 700}])  # above MRP 600
        self.assertIn('MRP', e.exception.errors[0]['error'])
        with self.assertRaises(menu.MenuError):
            menu.update(self.a, 'test', [{'id': self.cbc.pk, 'partner_price': 450}])  # payout > price
        menu.update(self.a, 'test', [{'id': self.cbc.pk, 'mrp': 800, 'price': 700, 'partner_price': 500}])
        o = menu.offers_for(self.a, 'test', [self.cbc.pk])[self.cbc.pk]
        self.assertEqual((o.mrp, o.price, o.partner_price), (Decimal('800'), Decimal('700'), Decimal('500')))
        # null → back to catalogue
        menu.update(self.a, 'test', [{'id': self.cbc.pk, 'mrp': None, 'price': None, 'partner_price': None}])
        o = menu.offers_for(self.a, 'test', [self.cbc.pk])[self.cbc.pk]
        self.assertEqual(o.price, Decimal('400'))

    def test_duplicate_code_rejected(self):
        menu.update(self.a, 'test', [{'id': self.cbc.pk, 'code': 'X1'}])
        with self.assertRaises(menu.MenuError):
            menu.update(self.a, 'test', [{'id': self.tsh.pk, 'code': 'x1'}])

    def test_rule_percent_with_rounding_and_skips(self):
        res = menu.apply_rule(self.a, 'test', [self.cbc.pk, self.tsh.pk],
                              {'field': 'price', 'op': 'percent', 'basis': 'catalogue_mrp', 'percent': 75, 'round': 'x9'})
        self.assertEqual(res['changed'], 1)               # CBC: 75% of 600 = 450 → 449
        self.assertEqual(len(res['skipped']), 1)          # TSH has no MRP
        self.assertEqual(menu.offers_for(self.a, 'test', [self.cbc.pk])[self.cbc.pk].price, Decimal('449'))
        dry = menu.apply_rule(self.a, 'test', [self.cbc.pk],
                              {'field': 'partner_price', 'op': 'percent', 'basis': 'price', 'percent': 50, 'round': 1}, dry_run=True)
        self.assertEqual(dry['preview'][0]['after'], 225.0)
        self.assertIsNone(PartnerTestPricing.objects.get(partner=self.a, test=self.cbc).partner_price)

    def test_rounding(self):
        self.assertEqual(menu.round_price(Decimal('452.3'), 'x9'), Decimal('449'))
        self.assertEqual(menu.round_price(Decimal('456'), 'x9'), Decimal('459'))
        self.assertEqual(menu.round_price(Decimal('452.3'), 10), Decimal('450.00'))


class BookingPricingTests(MenuFixture):
    def test_estimate_uses_partner_prices_and_snapshots_payout(self):
        menu.update(self.a, 'test', [{'id': self.cbc.pk, 'price': 350, 'partner_price': 250}])
        pricing, err = calculate_booking_pricing(self.a, [self.cbc.pk], [self.pkg.pk], 'CENTRE_VISIT')
        self.assertIsNone(err)
        self.assertEqual(pricing['subtotal_amount'], 1850.0)
        self.assertEqual(pricing['mrp_total'], 3600.0)
        self.assertEqual(pricing['items'][0]['item_code'], '1MID-HYD-H01')
        self.assertNotIn('_partner_price', pricing['items'][0])
        # package has no payout configured → payout unknown
        self.assertIsNone(pricing['_ledgers'][0]['partner_payout_amount'])
        out = public_pricing(pricing)
        self.assertNotIn('partner_payout_amount', str(out))
        tpl = _item_templates(pricing['_items'])
        self.assertEqual(tpl[0]['partner_price'], Decimal('250'))
        self.assertEqual(tpl[0]['mrp'], Decimal('600'))

    def test_payout_includes_items_when_all_known(self):
        pricing, _ = calculate_booking_pricing(self.b, [self.tsh.pk], [], 'CENTRE_VISIT')
        self.assertEqual(pricing['_ledgers'][0]['partner_payout_amount'], Decimal('180.00'))

    def test_not_offered_item_is_rejected(self):
        self.a.menu_mode = 'CUSTOM'
        self.a.save()
        pricing, err = calculate_booking_pricing(self.a, [self.cbc.pk], [], 'CENTRE_VISIT')
        self.assertIsNone(pricing)
        self.assertIn('does not currently offer CBC', err)

    def test_partner_list_filters_by_basket(self):
        self.a.menu_mode = 'CUSTOM'
        self.a.save()
        res = self.client.get('/api/partners/', {'city': 'Hyderabad', 'test_ids': f'{self.cbc.pk}'})
        self.assertEqual([p['centre_name'] for p in res.data['partners']], ['Vijaya Labs'])
        self.assertNotIn('payout_percent', res.data['partners'][0])


class MenuApiTests(MenuFixture):
    def url(self, p=None):
        return f'/api/admin/partners/{(p or self.a).pk}/menu/'

    def test_requires_admin(self):
        self.assertIn(self.client.get(self.url()).status_code, (401, 403))

    def test_admin_flow(self):
        self.client.force_authenticate(self.admin)
        res = self.client.post(self.url(), {'action': 'settings', 'menu_mode': 'CUSTOM', 'payout_percent': 65}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data['partner']['menu_mode'], 'CUSTOM')
        self.assertEqual(res.data['summary']['test']['offered'], 0)

        res = self.client.post(self.url(), {'action': 'add', 'kind': 'test', 'ids': [self.cbc.pk, self.tsh.pk]}, format='json')
        self.assertEqual(res.data['summary']['test']['offered'], 2)

        res = self.client.post(self.url(), {'action': 'update', 'kind': 'test',
                                            'items': [{'id': self.tsh.pk, 'mrp': 500, 'price': 260, 'code': 'vl tsh'}]}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        row = next(i for i in res.data['items'] if i['id'] == self.tsh.pk)
        self.assertEqual((row['mrp'], row['price'], row['partner_price'], row['code']), (500.0, 260.0, 169.0, 'VL-TSH'))
        self.assertEqual(row['discount_percent'], 48)

        bad = self.client.post(self.url(), {'action': 'update', 'kind': 'test',
                                            'items': [{'id': self.tsh.pk, 'price': 900}]}, format='json')
        self.assertEqual(bad.status_code, 400)
        self.assertTrue(bad.data['errors'])

        res = self.client.post(self.url(), {'action': 'remove', 'kind': 'test', 'ids': [self.tsh.pk]}, format='json')
        self.assertEqual(res.data['summary']['test']['offered'], 1)
        # prices kept after removal
        self.assertEqual(PartnerTestPricing.objects.get(partner=self.a, test=self.tsh).price, Decimal('260'))

    def test_registration_cannot_set_admin_fields(self):
        from partners.serializers import DiagnosticPartnerSerializer
        s = DiagnosticPartnerSerializer(self.a, data={'menu_mode': 'CUSTOM', 'payout_percent': 99}, partial=True)
        self.assertTrue(s.is_valid(), s.errors)
        s.save()
        self.a.refresh_from_db()
        self.assertEqual(self.a.menu_mode, 'FULL')
        self.assertIsNone(self.a.payout_percent)


class PartnerPortalTests(MenuFixture):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(phone_number='+919800000055', is_phone_verified=True)
        self.a.user = self.user
        self.a.save()
        self.client.force_authenticate(self.user)

    def test_partner_sees_earnings_and_can_pause_not_reprice(self):
        res = self.client.get('/api/partner/tests/')
        self.assertEqual(res.status_code, 200)
        cbc = next(i for i in res.data['items'] if i['id'] == self.cbc.pk)
        self.assertEqual((cbc['price'], cbc['mrp'], cbc['you_earn']), (400.0, 600.0, 200.0))

        res = self.client.post('/api/partner/tests/', {'test_id': self.cbc.pk, 'price': 1}, format='json')
        self.assertEqual(res.status_code, 403)

        res = self.client.post('/api/partner/tests/', {'id': self.cbc.pk, 'paused': True}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(res.data['item']['paused'])
        self.assertFalse(menu.offers_for(self.a, 'test', [self.cbc.pk])[self.cbc.pk].offered)

    def test_partner_cannot_pause_item_off_menu(self):
        self.a.menu_mode = 'CUSTOM'
        self.a.save()
        res = self.client.post('/api/partner/tests/', {'id': self.cbc.pk, 'paused': False}, format='json')
        self.assertEqual(res.status_code, 403)
