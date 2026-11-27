"""
Razorpay integration tests. The gateway is a stateful in-memory fake behind
`requests.request`, so the real client code (auth, paths, error mapping) runs.
"""
import hashlib
import hmac
import itertools
import json
from decimal import Decimal
from unittest import mock

import requests
from django.test import TestCase, override_settings

from bookings.models import Booking, GatewayOrder, Payment, PaymentWebhookEvent
from bookings.services import cancel_booking, create_booking_order, partner_accept_booking, partner_reject_booking
from bookings import tests as base_tests  # module import: keeps the base TestCase out of discovery here
TEST_MEDIA = base_tests.TEST_MEDIA

KEY_ID, KEY_SECRET, WEBHOOK_SECRET = 'rzp_test_fakekey', 'fake_secret', 'whsec_fake'
RZP = dict(PAYMENT_GATEWAY='razorpay', RAZORPAY_KEY_ID=KEY_ID, RAZORPAY_KEY_SECRET=KEY_SECRET,
           RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET, RAZORPAY_API_BASE='https://rzp.test/v1', MEDIA_ROOT=TEST_MEDIA)


def sign(order_id, payment_id, secret=KEY_SECRET):
    return hmac.new(secret.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256).hexdigest()


class FakeResponse:
    def __init__(self, status, body):
        self.status_code, self._body, self.text = status, body, json.dumps(body)

    def json(self):
        return self._body


class FakeRazorpay:
    """Just enough of the Razorpay API: orders, payments (incl. capture), refunds."""

    def __init__(self):
        self.orders, self.payments, self.refunds = {}, {}, {}
        self.calls = []
        self.ids = itertools.count(1)
        self.fail_refunds = False
        self.down = False

    def __call__(self, method, url, auth=None, json=None, params=None, timeout=None):
        assert auth == (KEY_ID, KEY_SECRET)
        assert timeout, "every gateway call must have a timeout"
        path = url.split('/v1', 1)[1]
        self.calls.append((method, path, json))
        if self.down:
            raise requests.ConnectionError("gateway down")
        parts = path.strip('/').split('/')
        if method == 'POST' and parts == ['orders']:
            oid = f"order_{next(self.ids):06d}"
            self.orders[oid] = {'id': oid, 'amount': json['amount'], 'currency': json['currency'], 'status': 'created', 'receipt': json['receipt']}
            return FakeResponse(200, self.orders[oid])
        if method == 'GET' and parts[0] == 'orders' and parts[2:] == ['payments']:
            return FakeResponse(200, {'items': [p for p in self.payments.values() if p['order_id'] == parts[1]]})
        if parts[0] == 'payments':
            p = self.payments.get(parts[1])
            if not p:
                return FakeResponse(400, {'error': {'code': 'BAD_REQUEST_ERROR', 'description': 'The id provided does not exist'}})
            if method == 'GET' and len(parts) == 2:
                return FakeResponse(200, p)
            if parts[2:] == ['capture']:
                p['status'] = 'captured'
                return FakeResponse(200, p)
            if parts[2:] == ['refund']:
                if self.fail_refunds:
                    return FakeResponse(400, {'error': {'code': 'BAD_REQUEST_ERROR', 'description': 'Refund failed'}})
                rid = f"rfnd_{next(self.ids):06d}"
                self.refunds[rid] = {'id': rid, 'payment_id': p['id'], 'amount': json['amount'], 'status': 'processed'}
                return FakeResponse(200, self.refunds[rid])
        return FakeResponse(404, {'error': {'description': f'unhandled {method} {path}'}})

    # what the customer does inside Checkout
    def pay(self, order_id, method='upi', status='captured', amount=None):
        pid = f"pay_{next(self.ids):06d}"
        self.payments[pid] = {'id': pid, 'order_id': order_id, 'amount': amount or self.orders[order_id]['amount'],
                              'currency': 'INR', 'status': status, 'method': method,
                              'error_description': 'Card declined' if status == 'failed' else None}
        return pid

    def refund_calls(self):
        return [c for c in self.calls if c[1].endswith('/refund')]


@override_settings(**RZP)
class RazorpayFlowTests(TestCase):
    setUp_base = base_tests.FullApplicationFlowTests.setUp

    def setUp(self):
        self.setUp_base()
        self.gw = FakeRazorpay()
        patcher = mock.patch('bookings.razorpay_gateway.requests.request', self.gw)
        patcher.start()
        self.addCleanup(patcher.stop)

    # ── helpers ──
    def make_booking(self, **extra):
        booking, err = create_booking_order(self.user, {
            'partner_id': self.partner.id, 'service_mode': 'CENTRE_VISIT', 'slot_id': self.slot.id,
            'patient_type': 'SELF', 'test_ids': [self.test1.id], **extra,
        })
        self.assertIsNone(err)
        return booking

    def order(self, purpose='ADVANCE', **body):
        res = self.client.post('/api/payments/razorpay/orders/', {'purpose': purpose, **body}, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        return res.data

    def verify(self, order_id, payment_id, signature=None):
        return self.client.post('/api/payments/razorpay/verify/', {
            'razorpay_order_id': order_id, 'razorpay_payment_id': payment_id,
            'razorpay_signature': signature or sign(order_id, payment_id),
        }, format='json')

    def webhook(self, event, entity_name, entity, event_id='evt_1', secret=WEBHOOK_SECRET):
        raw = json.dumps({'event': event, 'payload': {entity_name: {'entity': entity}}}).encode()
        sig = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        return self.client.generic('POST', '/api/payments/razorpay/webhook/', raw, content_type='application/json',
                                   HTTP_X_RAZORPAY_SIGNATURE=sig, HTTP_X_RAZORPAY_EVENT_ID=event_id)

    # ── config & lock-down ──
    def test_config_exposes_public_key_only(self):
        res = self.client.get('/api/payments/config/')
        self.assertEqual(res.data['gateway'], 'razorpay')
        self.assertEqual(res.data['key_id'], KEY_ID)
        self.assertTrue(res.data['test_mode'])
        self.assertNotIn(KEY_SECRET, json.dumps(res.data))

    @override_settings(RAZORPAY_KEY_ID='', RAZORPAY_KEY_SECRET='')
    def test_missing_keys_mean_unavailable_not_free(self):
        res = self.client.get('/api/payments/config/')
        self.assertEqual((res.data['gateway'], res.data['available'], res.data['key_id']), ('razorpay', False, ''))
        b = self.make_booking()
        self.assertEqual(self.client.post(f'/api/bookings/{b.booking_id}/pay-advance/', {}, format='json').status_code, 409)
        res = self.client.post('/api/payments/razorpay/orders/', {'purpose': 'ADVANCE', 'booking_id': b.booking_id}, format='json')
        self.assertEqual(res.status_code, 503)

    def test_simulated_pay_endpoints_are_locked(self):
        b = self.make_booking()
        for url in (f'/api/bookings/{b.booking_id}/pay-advance/', f'/api/bookings/{b.booking_id}/pay-balance/',
                    '/api/bookings/group/GRP-X/pay-advance/'):
            res = self.client.post(url, {'payment_mode': 'UPI'}, format='json')
            self.assertEqual(res.status_code, 409, url)
            self.assertEqual(res.data['code'], 'online_payment_required')
        b.refresh_from_db()
        self.assertEqual(b.booking_status, 'AWAITING_ADVANCE_PAYMENT')

    # ── order creation ──
    def test_order_amount_is_computed_by_server_and_reused(self):
        b = self.make_booking()
        data = self.order(booking_id=b.booking_id, amount=1)  # a client-sent amount is ignored
        self.assertEqual(data['checkout']['amount'], 15000)  # 30% of ₹500 in paise
        self.assertEqual(data['checkout']['key'], KEY_ID)
        self.assertEqual(data['checkout']['prefill']['contact'], self.user.phone_number)
        again = self.order(booking_id=b.booking_id)
        self.assertEqual(again['order']['order_id'], data['order']['order_id'])
        self.assertEqual(len(self.gw.orders), 1)

    def test_cannot_order_for_someone_elses_booking(self):
        b = self.make_booking()
        from django.contrib.auth import get_user_model
        other = get_user_model().objects.create_user(phone_number='+919000000077', is_phone_verified=True)
        self.client.force_authenticate(other)
        res = self.client.post('/api/payments/razorpay/orders/', {'purpose': 'ADVANCE', 'booking_id': b.booking_id}, format='json')
        self.assertEqual(res.status_code, 404)

    def test_gateway_down_on_order_create_is_502(self):
        b = self.make_booking()
        self.gw.down = True
        res = self.client.post('/api/payments/razorpay/orders/', {'purpose': 'ADVANCE', 'booking_id': b.booking_id}, format='json')
        self.assertEqual(res.status_code, 502)
        self.assertFalse(GatewayOrder.objects.exists())

    # ── verification ──
    def test_successful_checkout_settles_once(self):
        b = self.make_booking()
        oid = self.order(booking_id=b.booking_id)['order']['order_id']
        pid = self.gw.pay(oid, method='upi')
        res = self.verify(oid, pid)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data['booking']['booking_status'], 'AWAITING_PARTNER_CONFIRMATION')
        self.assertEqual(res.data['order']['status'], 'PAID')
        p = Payment.objects.get(booking=b)
        self.assertEqual((p.gateway, p.gateway_transaction_id, p.payment_mode, p.amount), ('RAZORPAY', pid, 'UPI', Decimal('150.00')))
        self.slot.refresh_from_db()
        self.assertEqual(self.slot.booked_count, 1)

        # replayed callback + late webhook: still one payment, one seat
        self.assertEqual(self.verify(oid, pid).status_code, 200)
        self.assertEqual(self.webhook('payment.captured', 'payment', self.gw.payments[pid]).status_code, 200)
        self.assertEqual(Payment.objects.filter(booking=b).count(), 1)
        self.slot.refresh_from_db()
        self.assertEqual(self.slot.booked_count, 1)

    def test_forged_signature_is_rejected(self):
        b = self.make_booking()
        oid = self.order(booking_id=b.booking_id)['order']['order_id']
        pid = self.gw.pay(oid)
        res = self.verify(oid, pid, signature=sign(oid, pid, secret='wrong'))
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data['code'], 'invalid_signature')
        b.refresh_from_db()
        self.assertEqual(b.booking_status, 'AWAITING_ADVANCE_PAYMENT')

    def test_signature_for_unpaid_payment_does_not_settle(self):
        """A valid signature is not enough: the gateway must report the payment captured."""
        b = self.make_booking()
        oid = self.order(booking_id=b.booking_id)['order']['order_id']
        pid = self.gw.pay(oid, status='failed')
        res = self.verify(oid, pid)
        self.assertEqual(res.status_code, 402)
        self.assertFalse(Payment.objects.filter(booking=b).exists())

    def test_authorized_payment_is_captured(self):
        b = self.make_booking()
        oid = self.order(booking_id=b.booking_id)['order']['order_id']
        pid = self.gw.pay(oid, status='authorized', method='card')
        self.assertEqual(self.verify(oid, pid).status_code, 200)
        self.assertEqual(self.gw.payments[pid]['status'], 'captured')
        self.assertEqual(Payment.objects.get(booking=b).payment_mode, 'CARD')

    def test_payment_for_cancelled_booking_is_auto_refunded(self):
        b = self.make_booking()
        oid = self.order(booking_id=b.booking_id)['order']['order_id']
        cancel_booking(b, self.user, 'Changed my mind')  # cancelled in another tab mid-checkout
        pid = self.gw.pay(oid)
        res = self.verify(oid, pid)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'payment_refunded')
        order = GatewayOrder.objects.get(order_id=oid)
        self.assertEqual(order.status, 'REFUNDED')
        self.assertEqual(self.gw.refund_calls()[0][2]['amount'], 15000)
        b.refresh_from_db()
        self.assertEqual(b.booking_status, 'CANCELLED')
        self.assertFalse(Payment.objects.filter(booking=b, payment_type='ADVANCE_30').exists())

    def test_payment_into_full_slot_is_auto_refunded(self):
        b = self.make_booking()
        oid = self.order(booking_id=b.booking_id)['order']['order_id']
        self.slot.booked_count = self.slot.max_capacity
        self.slot.save()
        res = self.verify(oid, self.gw.pay(oid))
        self.assertEqual(res.status_code, 409)
        self.assertEqual(GatewayOrder.objects.get(order_id=oid).status, 'REFUNDED')

    # ── webhook ──
    def test_webhook_settles_when_browser_never_returns(self):
        b = self.make_booking()
        oid = self.order(booking_id=b.booking_id)['order']['order_id']
        pid = self.gw.pay(oid)
        res = self.webhook('payment.captured', 'payment', self.gw.payments[pid])
        self.assertEqual(res.status_code, 200, res.content)
        b.refresh_from_db()
        self.assertEqual(b.payment_status, 'ADVANCE_PAID')
        # Razorpay redelivers → de-duplicated
        self.assertEqual(json.loads(self.webhook('payment.captured', 'payment', self.gw.payments[pid]).content)['result'], 'duplicate')
        self.assertEqual(PaymentWebhookEvent.objects.count(), 1)

    def test_webhook_with_bad_signature_is_rejected(self):
        res = self.webhook('payment.captured', 'payment', {'order_id': 'x'}, secret='nope')
        self.assertEqual(res.status_code, 400)
        self.assertFalse(PaymentWebhookEvent.objects.exists())

    def test_webhook_records_failed_attempt(self):
        b = self.make_booking()
        oid = self.order(booking_id=b.booking_id)['order']['order_id']
        pid = self.gw.pay(oid, status='failed')
        self.webhook('payment.failed', 'payment', self.gw.payments[pid])
        order = GatewayOrder.objects.get(order_id=oid)
        self.assertEqual((order.status, order.attempts, order.last_error), ('CREATED', 1, 'Card declined'))

    # ── reconciliation ──
    def test_status_endpoint_reconciles_paid_order(self):
        b = self.make_booking()
        oid = self.order(booking_id=b.booking_id)['order']['order_id']
        res = self.client.get(f'/api/payments/razorpay/orders/{oid}/')
        self.assertEqual(res.status_code, 202)
        self.assertEqual(res.data['order']['status'], 'CREATED')
        self.gw.pay(oid)
        res = self.client.get(f'/api/payments/razorpay/orders/{oid}/')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data['booking']['payment_status'], 'ADVANCE_PAID')

    def test_reconcile_command(self):
        from django.core.management import call_command
        b = self.make_booking()
        oid = self.order(booking_id=b.booking_id)['order']['order_id']
        self.gw.pay(oid)
        call_command('reconcile_payments', stdout=mock.MagicMock())
        b.refresh_from_db()
        self.assertEqual(b.payment_status, 'ADVANCE_PAID')

    # ── balance ──
    def test_pay_at_collection_full_amount_online(self):
        b = self.make_booking()
        self.client.post(f'/api/bookings/{b.booking_id}/pay-at-collection/')
        partner_accept_booking(Booking.objects.get(pk=b.pk), self.partner_user)
        data = self.order('BALANCE', booking_id=b.booking_id)
        self.assertEqual(data['checkout']['amount'], 50000)
        oid = data['order']['order_id']
        res = self.verify(oid, self.gw.pay(oid, method='netbanking'))
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data['booking']['payment_status'], 'FULLY_PAID')
        p = Payment.objects.get(booking=b)
        self.assertEqual((p.payment_type, p.payment_mode), ('FULL', 'NET_BANKING'))

    def test_balance_not_orderable_before_due(self):
        b = self.make_booking()
        res = self.client.post('/api/payments/razorpay/orders/', {'purpose': 'BALANCE', 'booking_id': b.booking_id}, format='json')
        self.assertEqual(res.status_code, 409)

    # ── refunds ──
    def pay_advance(self, b):
        oid = self.order(booking_id=b.booking_id)['order']['order_id']
        pid = self.gw.pay(oid)
        self.assertEqual(self.verify(oid, pid).status_code, 200)
        return pid

    def test_partner_rejection_refunds_through_gateway(self):
        b = self.make_booking()
        pid = self.pay_advance(b)
        with self.captureOnCommitCallbacks(execute=True):
            partner_reject_booking(Booking.objects.get(pk=b.pk), self.partner_user, 'Machine down')
        refund = Payment.objects.get(booking=b, payment_type='REFUND')
        self.assertEqual((refund.status, refund.amount, refund.refund_of.gateway_transaction_id), ('SUCCESS', Decimal('150.00'), pid))
        self.assertTrue(refund.gateway_transaction_id.startswith('rfnd_'))
        self.assertEqual(self.gw.refund_calls()[0][1], f'/payments/{pid}/refund')

    def test_failed_refund_is_flagged_and_retryable(self):
        from bookings.payments import issue_gateway_refund
        b = self.make_booking()
        self.pay_advance(b)
        self.gw.fail_refunds = True
        with self.captureOnCommitCallbacks(execute=True):
            cancel_booking(Booking.objects.get(pk=b.pk), self.user, 'Travel')
        refund = Payment.objects.get(booking=b, payment_type='REFUND')
        self.assertEqual(refund.status, 'FAILED')
        self.gw.fail_refunds = False
        self.assertEqual(issue_gateway_refund(refund.pk, retry=True).status, 'SUCCESS')
        # never refunded twice
        issue_gateway_refund(refund.pk, retry=True)
        self.assertEqual(len([c for c in self.gw.refund_calls()]), 2)  # 1 failed + 1 success

    def test_refund_webhook_marks_pending_refund_processed(self):
        b = self.make_booking()
        self.pay_advance(b)
        with self.captureOnCommitCallbacks(execute=True):
            cancel_booking(Booking.objects.get(pk=b.pk), self.user, 'Travel')
        refund = Payment.objects.get(booking=b, payment_type='REFUND')
        Payment.objects.filter(pk=refund.pk).update(status='INITIATED')  # gateway said "pending"
        self.webhook('refund.processed', 'refund', {'id': refund.gateway_transaction_id}, event_id='evt_rf')
        refund.refresh_from_db()
        self.assertEqual(refund.status, 'SUCCESS')

    # ── household order ──
    def test_household_advance_one_order_and_partial_refunds(self):
        from accounts.models import FamilyMember
        spouse = FamilyMember.objects.create(user=self.user, name='Sita Ram', relationship='SPOUSE', gender='FEMALE')
        res = self.client.post('/api/bookings/group/', {
            'partner_id': self.partner.id, 'service_mode': 'CENTRE_VISIT', 'slot_id': self.slot.id, 'test_ids': [self.test1.id],
            'patients': [{'patient_type': 'SELF'}, {'patient_type': 'FAMILY_MEMBER', 'family_member_id': spouse.id}],
        }, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        ref = res.data['group']['group_ref']
        data = self.order('GROUP_ADVANCE', group_ref=ref)
        self.assertEqual(data['checkout']['amount'], 30000)
        oid = data['order']['order_id']
        pid = self.gw.pay(oid)
        res = self.verify(oid, pid)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual({b['booking_status'] for b in res.data['bookings']}, {'AWAITING_PARTNER_CONFIRMATION'})
        self.assertEqual(set(Payment.objects.filter(gateway_order__order_id=oid).values_list('gateway_transaction_id', flat=True)), {pid})

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(f'/api/bookings/group/{ref}/cancel/', {'reason': 'Travel'}, format='json')
        calls = self.gw.refund_calls()
        self.assertEqual([c[2]['amount'] for c in calls], [15000, 15000])  # two partial refunds of one payment
        self.assertEqual({c[1] for c in calls}, {f'/payments/{pid}/refund'})

    def test_household_changed_mid_checkout_is_refunded(self):
        from accounts.models import FamilyMember
        spouse = FamilyMember.objects.create(user=self.user, name='Sita Ram', relationship='SPOUSE', gender='FEMALE')
        res = self.client.post('/api/bookings/group/', {
            'partner_id': self.partner.id, 'service_mode': 'CENTRE_VISIT', 'slot_id': self.slot.id, 'test_ids': [self.test1.id],
            'patients': [{'patient_type': 'SELF'}, {'patient_type': 'FAMILY_MEMBER', 'family_member_id': spouse.id}],
        }, format='json')
        ref = res.data['group']['group_ref']
        oid = self.order('GROUP_ADVANCE', group_ref=ref)['order']['order_id']
        cancel_booking(Booking.objects.filter(group_ref=ref).last(), self.user, 'Not coming')
        res = self.verify(oid, self.gw.pay(oid))
        self.assertEqual(res.status_code, 409)
        self.assertEqual(GatewayOrder.objects.get(order_id=oid).status, 'REFUNDED')
        self.assertFalse(Payment.objects.filter(booking__group_ref=ref, payment_type='ADVANCE_30').exists())


class SignatureUnitTests(TestCase):
    @override_settings(RAZORPAY_KEY_ID=KEY_ID, RAZORPAY_KEY_SECRET=KEY_SECRET)
    def test_payment_signature(self):
        from bookings import razorpay_gateway as rzp
        self.assertTrue(rzp.verify_payment_signature('order_1', 'pay_1', sign('order_1', 'pay_1')))
        self.assertFalse(rzp.verify_payment_signature('order_1', 'pay_2', sign('order_1', 'pay_1')))
        self.assertFalse(rzp.verify_payment_signature('order_1', 'pay_1', ''))

    def test_paise_conversion(self):
        from bookings import razorpay_gateway as rzp
        self.assertEqual(rzp.to_paise(Decimal('150.005')), 15001)
        self.assertEqual(rzp.to_paise('1168.30'), 116830)
        self.assertEqual(rzp.from_paise(116830), Decimal('1168.30'))
