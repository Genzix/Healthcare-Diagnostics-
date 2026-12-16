"""
Online payments (Razorpay Standard Checkout).

    1. POST /api/payments/razorpay/orders/   server computes the amount, creates a Razorpay order
    2. Browser opens Razorpay Checkout with that order_id
    3. POST /api/payments/razorpay/verify/   signature check + gateway fetch → settle
    4. POST /api/payments/razorpay/webhook/  the same settlement, server-to-server (source of truth
                                             when the browser closes mid-payment)
    5. GET  /api/payments/razorpay/orders/<id>/  status + on-demand reconciliation

Guarantees
  * The client never chooses an amount; the gateway's captured amount must equal what is
    owed at settlement time, checked under the booking row lock.
  * Settlement is idempotent — checkout callback, webhook and reconciliation may all race;
    exactly one applies the payment.
  * Money that was captured but can no longer be applied (slot filled, booking cancelled,
    lab already collected cash) is refunded automatically, never silently kept.
"""
import hashlib
import json
import logging
from collections import Counter
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from . import razorpay_gateway as rzp
from . import workflow as wf
from .models import Booking, GatewayOrder, Payment, PaymentWebhookEvent
from .notifications import notify
from .services import (
    WorkflowError,
    _awaiting_payment,
    payable_statuses,
    pay_group_advance,
    process_advance_payment,
    process_balance_payment,
)
from partners.models import PartnerSlot

logger = logging.getLogger(__name__)

ORDER_REUSE_WINDOW = timedelta(minutes=30)
MIN_AMOUNT_PAISE = 100  # Razorpay minimum: ₹1


# =====================================================================
# Config exposed to the frontend
# =====================================================================

def gateway_config():
    enabled = rzp.is_enabled()
    ready = enabled and rzp.is_configured()
    if enabled and not ready:
        logger.error("PAYMENT_GATEWAY=razorpay but RAZORPAY_KEY_ID / RAZORPAY_KEY_SECRET are not set — online payments are OFF.")
    return {
        'gateway': 'razorpay' if enabled else 'simulated',
        # False → keys missing on the server: the UI must refuse online payment, not fake it.
        'available': ready if enabled else True,
        'key_id': rzp.key_id() if ready else '',
        'test_mode': rzp.is_test_mode() if ready else False,
        'currency': 'INR',
        'brand_name': getattr(settings, 'PAYMENT_BRAND_NAME', '1MinDoc'),
        'theme_color': getattr(settings, 'PAYMENT_THEME_COLOR', '#0F766E'),
    }


def _require_gateway():
    if not rzp.is_enabled():
        raise WorkflowError("Online payments are not enabled.", code='gateway_disabled', http_status=409)
    if not rzp.is_configured():
        logger.error("PAYMENT_GATEWAY=razorpay but RAZORPAY_KEY_ID / RAZORPAY_KEY_SECRET are missing.")
        raise WorkflowError("Online payments are temporarily unavailable.", code='gateway_unavailable', http_status=503)


# =====================================================================
# 1. Order creation
# =====================================================================

def _user_booking(user, ref):
    qs = Booking.objects.select_related('partner', 'slot').filter(user=user)
    booking = qs.filter(pk=ref).first() if str(ref).isdigit() else qs.filter(booking_id=ref).first()
    if not booking:
        raise WorkflowError("Booking not found.", code='not_found', http_status=404)
    return booking


def _slot_has_room(slot, seats):
    return slot is None or (slot.is_active and slot.max_capacity - slot.booked_count >= seats)


def _resolve_target(user, purpose, booking_ref=None, group_ref=None):
    """→ (lead_booking, group_ref, [bookings], amount). Validates the payment is allowed right now."""
    if purpose == GatewayOrder.PURPOSE_ADVANCE:
        b = _user_booking(user, booking_ref)
        if b.booking_status != wf.AWAITING_ADVANCE_PAYMENT:
            raise WorkflowError("The advance has already been paid or this booking can no longer be paid.", code='nothing_due', http_status=409)
        # Fail fast (unlocked pre-check) — the authoritative check runs again at settlement.
        if not _slot_has_room(b.slot, 1):
            raise WorkflowError("This time slot just filled up. Please choose another slot.", code='slot_full', http_status=409)
        return b, '', [b], b.advance_amount_due

    if purpose == GatewayOrder.PURPOSE_BALANCE:
        b = _user_booking(user, booking_ref)
        if b.booking_status in wf.VOID:
            raise WorkflowError("This booking is cancelled; no payment is due.", code='nothing_due', http_status=409)
        if b.payment_status == 'FULLY_PAID' or b.amount_outstanding <= Decimal('0.00'):
            raise WorkflowError("This booking is already fully paid.", code='nothing_due', http_status=409)
        if b.booking_status not in payable_statuses(b):
            msg = ("Payment can be made once the lab confirms your booking." if b.payment_plan == 'PAY_AT_COLLECTION'
                   else "The balance can be paid once your sample has been collected.")
            raise WorkflowError(msg, code='not_payable_yet', http_status=409)
        return b, '', [b], b.amount_outstanding

    if purpose == GatewayOrder.PURPOSE_GROUP_ADVANCE:
        rows = list(Booking.objects.select_related('partner', 'slot').filter(user=user, group_ref=group_ref or '').exclude(group_ref='').order_by('pk'))
        if not rows:
            raise WorkflowError("Booking not found.", code='not_found', http_status=404)
        pending = _awaiting_payment(rows)
        for slot_id, seats in Counter(b.slot_id for b in pending if b.slot_id).items():
            if not _slot_has_room(PartnerSlot.objects.get(pk=slot_id), seats):
                raise WorkflowError(f"This time slot no longer has {seats} free seats. Please choose another slot.", code='slot_full', http_status=409)
        return pending[0], group_ref, pending, sum((b.advance_amount_due for b in pending), Decimal('0.00'))

    raise WorkflowError("Unknown payment purpose.", code='invalid_purpose')


def _description(purpose, lead, bookings):
    if purpose == GatewayOrder.PURPOSE_GROUP_ADVANCE:
        labs = Booking.objects.filter(pk__in=bookings).values('partner_id').distinct().count()
        return f"30% advance · {len(bookings)} bookings{f' · {labs} labs' if labs > 1 else ''} · {lead.group_ref}"
    if purpose == GatewayOrder.PURPOSE_ADVANCE:
        return f"30% advance · {lead.booking_id}"
    return f"{'Balance' if lead.advance_amount_paid > 0 else 'Payment'} · {lead.booking_id}"


def checkout_options(order, user):
    """Everything the browser needs to open Razorpay Checkout for this order (no secrets)."""
    cfg = gateway_config()
    lead = order.booking or Booking.objects.filter(pk__in=order.booking_ids).order_by('pk').first()
    name = (user.get_full_name() if hasattr(user, 'get_full_name') else '') or (lead.patient_name if lead else '')
    return {
        'key': cfg['key_id'],
        'order_id': order.order_id,
        'amount': order.amount_paise,
        'currency': order.currency,
        'name': cfg['brand_name'],
        'description': _description(order.purpose, lead, order.booking_ids) if lead else cfg['brand_name'],
        'prefill': {
            'name': name or '',
            'email': getattr(user, 'email', '') or '',
            'contact': getattr(user, 'phone_number', '') or '',
        },
        'notes': {'purpose': order.purpose, 'booking_id': lead.booking_id if lead else '', 'group_ref': order.group_ref},
        'theme': {'color': cfg['theme_color']},
        'test_mode': cfg['test_mode'],
    }


def create_checkout_order(user, purpose, booking_ref=None, group_ref=None):
    """Create (or reuse) a Razorpay order for exactly what is owed. Returns (order, checkout_options)."""
    _require_gateway()
    lead, group_ref, bookings, amount = _resolve_target(user, purpose, booking_ref, group_ref)
    paise = rzp.to_paise(amount)
    if paise < MIN_AMOUNT_PAISE:
        raise WorkflowError("The amount due is below the minimum for online payment.", code='amount_too_small')
    booking_ids = sorted(b.pk for b in bookings)
    booking_fk = None if purpose == GatewayOrder.PURPOSE_GROUP_ADVANCE else lead

    # A double-click or a retry after closing the popup reuses the same open order:
    # Razorpay allows many attempts per order and still captures at most once.
    reusable = GatewayOrder.objects.filter(
        user=user, purpose=purpose, booking=booking_fk, group_ref=group_ref or '',
        status=GatewayOrder.CREATED, amount_paise=paise,
        created_at__gte=timezone.now() - ORDER_REUSE_WINDOW,
    ).order_by('-created_at')
    for existing in reusable:
        if sorted(existing.booking_ids) == booking_ids:
            return existing, checkout_options(existing, user)

    receipt = f"{(group_ref or lead.booking_id)}-{purpose[:3]}-{timezone.now():%H%M%S}"[:40]
    try:
        remote = rzp.create_order(paise, receipt, notes={
            'purpose': purpose,
            'booking_id': '' if group_ref else lead.booking_id,
            'group_ref': group_ref or '',
            'user_id': user.pk,
        })
    except rzp.GatewayError as exc:
        raise WorkflowError(exc.message if not exc.retryable else "Could not start the payment. Please try again.",
                            code='gateway_error', http_status=502) from exc

    order = GatewayOrder.objects.create(
        order_id=remote['id'], user=user, purpose=purpose, booking=booking_fk, group_ref=group_ref or '',
        booking_ids=booking_ids, amount=rzp.from_paise(paise), amount_paise=paise, currency=remote.get('currency', 'INR'),
        receipt=receipt,
    )
    logger.info("Razorpay order %s created: %s ₹%s user=%s", order.order_id, purpose, order.amount, user.pk)
    return order, checkout_options(order, user)


# =====================================================================
# 2. Settlement (checkout callback, webhook and reconciliation all end here)
# =====================================================================

def _apply(order, payment_id, payment_mode):
    """Apply a captured payment to the booking(s). Raises WorkflowError when it can't be applied."""
    if order.purpose == GatewayOrder.PURPOSE_GROUP_ADVANCE:
        pay_group_advance(
            order.user, order.group_ref, payment_mode=payment_mode, gateway_transaction_id=payment_id,
            gateway_order=order, expected_amount=order.amount, expected_booking_ids=order.booking_ids,
        )
        return
    fn = process_advance_payment if order.purpose == GatewayOrder.PURPOSE_ADVANCE else process_balance_payment
    _, error = fn(order.booking, payment_mode=payment_mode, gateway_transaction_id=payment_id,
                  gateway_order=order, expected_amount=order.amount)
    if error:
        raise WorkflowError(error, code='not_applicable', http_status=409)


def _ensure_captured(order, payment):
    """Validate the gateway payment belongs to this order; capture it if it is only authorized."""
    if payment.get('order_id') != order.order_id:
        raise WorkflowError("Payment does not belong to this order.", code='order_mismatch')
    if payment.get('currency', 'INR') != order.currency:
        raise WorkflowError("Payment currency mismatch.", code='amount_mismatch')

    status = payment.get('status')
    if status == 'authorized':
        # Manual-capture accounts. If auto-capture beat us to it, re-read the payment.
        try:
            payment = rzp.capture_payment(payment['id'], int(payment['amount']))
        except rzp.GatewayError:
            payment = rzp.fetch_payment(payment['id'])
        status = payment.get('status')
    if status == 'failed':
        raise WorkflowError(payment.get('error_description') or "The payment failed. No money was taken.", code='payment_failed', http_status=402)
    if status in ('refunded',):
        raise WorkflowError("This payment has been refunded.", code='payment_refunded', http_status=409)
    if status != 'captured':
        raise WorkflowError("The payment is still processing. We'll update your booking as soon as it completes.",
                            code='payment_pending', http_status=202)
    return payment


def settle_gateway_payment(order, payment, source='checkout'):
    """
    Idempotently apply a gateway payment to its order. Returns the (fresh) GatewayOrder.
    Raises WorkflowError for failed / pending / mismatched payments.
    """
    payment = _ensure_captured(order, payment)
    payment_id = payment['id']
    captured_paise = int(payment.get('amount', 0))
    mode = rzp.payment_mode_for(payment.get('method'))
    stray_refund = False

    with transaction.atomic():
        locked = GatewayOrder.objects.select_for_update().select_related('booking', 'user').get(pk=order.pk)
        if locked.status != GatewayOrder.CREATED:
            if locked.gateway_payment_id == payment_id:
                return locked  # already settled by the other channel
            stray_refund = True  # a second captured payment on a settled order
        else:
            locked.gateway_payment_id = payment_id
            locked.payment_method = (payment.get('method') or '')[:30]
            locked.paid_at = timezone.now()
            try:
                if captured_paise != locked.amount_paise:
                    raise WorkflowError(f"Captured ₹{rzp.from_paise(captured_paise)} for an order of ₹{locked.amount}.", code='amount_mismatch')
                with transaction.atomic():  # savepoint: a failed apply leaves no partial ledger rows
                    _apply(locked, payment_id, mode)
                locked.status = GatewayOrder.PAID
                locked.last_error = ''
                logger.info("Razorpay %s settled order %s via %s", payment_id, locked.order_id, source)
            except WorkflowError as exc:
                locked.status = GatewayOrder.REFUND_PENDING
                locked.last_error = exc.message[:255]
                logger.warning("Razorpay %s captured but not applicable to %s: %s", payment_id, locked.order_id, exc.message)
            locked.save()

    if stray_refund:
        _refund_stray(locked, payment_id, captured_paise)
    elif locked.status == GatewayOrder.REFUND_PENDING:
        _refund_unapplied(locked)
    locked.refresh_from_db()
    return locked


def _refund_unapplied(order):
    """The money arrived but the booking can't take it — send it straight back."""
    try:
        refund = rzp.refund_payment(order.gateway_payment_id, order.amount_paise,
                                    notes={'reason': order.last_error, 'order_id': order.order_id},
                                    receipt=f"AUTO-{order.receipt}"[:40])
        order.refund_id = refund.get('id', '')
        order.status = GatewayOrder.REFUNDED
    except rzp.GatewayError as exc:
        order.status = GatewayOrder.REFUND_FAILED
        order.last_error = f"{order.last_error} | refund failed: {exc.message}"[:255]
        logger.error("AUTO-REFUND FAILED for Razorpay %s (order %s): %s", order.gateway_payment_id, order.order_id, exc.message)
    order.save(update_fields=['refund_id', 'status', 'last_error', 'updated_at'])

    lead = order.booking or Booking.objects.filter(pk__in=order.booking_ids).order_by('pk').first()
    notify(order.user, 'PAYMENT_RESULT', 'Payment refunded',
           f"We received ₹{order.amount} but couldn't apply it: {order.last_error.split(' | ')[0]} "
           "The full amount is being refunded to your original payment method (usually 5-7 working days).",
           booking=lead)


def _refund_stray(order, payment_id, paise):
    try:
        rzp.refund_payment(payment_id, paise, notes={'reason': 'duplicate payment on settled order', 'order_id': order.order_id})
        logger.warning("Refunded duplicate Razorpay payment %s on settled order %s", payment_id, order.order_id)
    except rzp.GatewayError as exc:
        logger.error("DUPLICATE PAYMENT REFUND FAILED: %s on %s: %s", payment_id, order.order_id, exc.message)


def verify_checkout_payment(user, order_id, payment_id, signature):
    """Checkout success callback: trust nothing from the browser except a valid signature."""
    _require_gateway()
    order = GatewayOrder.objects.select_related('booking').filter(order_id=order_id, user=user).first()
    if not order:
        raise WorkflowError("Payment order not found.", code='not_found', http_status=404)
    if not rzp.verify_payment_signature(order_id, payment_id, signature):
        logger.warning("Invalid Razorpay signature: order=%s payment=%s user=%s", order_id, payment_id, user.pk)
        raise WorkflowError("Payment verification failed.", code='invalid_signature')
    if order.status != GatewayOrder.CREATED and order.gateway_payment_id == payment_id:
        return order
    try:
        payment = rzp.fetch_payment(payment_id)
    except rzp.GatewayError as exc:
        # The webhook / reconciliation will finish the job; the client polls the order.
        raise WorkflowError("Payment received — confirming with the bank. This can take a moment.",
                            code='payment_pending', http_status=202) from exc
    return settle_gateway_payment(order, payment, source='checkout')


def reconcile_order(order):
    """Ask Razorpay what happened to an open order and settle it. Safe to call any time."""
    if order.status != GatewayOrder.CREATED:
        return order
    try:
        payments = rzp.fetch_order_payments(order.order_id)
    except rzp.GatewayError as exc:
        logger.info("Reconcile %s: gateway unreachable (%s)", order.order_id, exc.message)
        return order
    for status in ('captured', 'authorized'):
        for p in payments:
            if p.get('status') == status:
                try:
                    return settle_gateway_payment(order, p, source='reconcile')
                except WorkflowError:
                    return GatewayOrder.objects.get(pk=order.pk)
    failed = [p for p in payments if p.get('status') == 'failed']
    if failed:
        order.attempts = len(failed)
        order.last_error = (failed[0].get('error_description') or 'Payment failed')[:255]
        order.save(update_fields=['attempts', 'last_error', 'updated_at'])
    return order


ORDER_MESSAGES = {
    GatewayOrder.CREATED: "Awaiting payment.",
    GatewayOrder.PAID: "Payment successful.",
    GatewayOrder.REFUND_PENDING: "Payment received but could not be applied — a refund is being processed.",
    GatewayOrder.REFUNDED: "Payment received but could not be applied — it has been refunded.",
    GatewayOrder.REFUND_FAILED: "Payment received but could not be applied — our team will refund it shortly.",
}


def order_summary(order):
    return {
        'order_id': order.order_id,
        'purpose': order.purpose,
        'status': order.status,
        'message': ORDER_MESSAGES.get(order.status, ''),
        'reason': order.last_error if order.status != GatewayOrder.PAID else '',
        'amount': str(order.amount),
        'booking_id': order.booking.booking_id if order.booking_id else '',
        'group_ref': order.group_ref,
        'payment_id': order.gateway_payment_id,
        'payment_method': order.payment_method,
        'paid_at': order.paid_at,
    }


# =====================================================================
# 3. Refunds for cancelled / rejected bookings
# =====================================================================

def issue_gateway_refund(refund_pk, retry=False):
    """Send an INITIATED refund row to Razorpay (runs after the cancelling transaction commits)."""
    with transaction.atomic():
        refund = Payment.objects.select_for_update().select_related('refund_of', 'booking').get(pk=refund_pk)
        allowed = {'INITIATED', 'FAILED'} if retry else {'INITIATED'}
        if refund.payment_type != 'REFUND' or refund.status not in allowed or refund.gateway_transaction_id.startswith('rfnd_'):
            return refund
        source = refund.refund_of
        if not source or not source.gateway_transaction_id:
            refund.status, refund.failure_reason = 'FAILED', 'No gateway payment to refund against.'
            refund.save(update_fields=['status', 'failure_reason', 'updated_at'])
            return refund
        try:
            remote = rzp.refund_payment(
                source.gateway_transaction_id, rzp.to_paise(refund.amount),
                notes={'booking_id': refund.booking.booking_id, 'refund_ref': refund.payment_id},
                receipt=refund.payment_id,
            )
        except rzp.GatewayError as exc:
            refund.status, refund.failure_reason = 'FAILED', exc.message[:255]
            refund.save(update_fields=['status', 'failure_reason', 'updated_at'])
            logger.error("Gateway refund %s for %s FAILED: %s", refund.payment_id, refund.booking.booking_id, exc.message)
            return refund
        refund.gateway_transaction_id = remote.get('id', '')
        refund.status = 'SUCCESS' if remote.get('status') == 'processed' else 'INITIATED'
        refund.failure_reason = ''
        refund.save(update_fields=['gateway_transaction_id', 'status', 'failure_reason', 'updated_at'])
        logger.info("Gateway refund %s → %s (%s)", refund.payment_id, refund.gateway_transaction_id, remote.get('status'))
        return refund


# =====================================================================
# 4. Webhooks
# =====================================================================

class WebhookRejected(Exception):
    pass


def handle_webhook(raw_body: bytes, signature: str, event_id: str = ''):
    """Verify, de-duplicate and process one Razorpay webhook. Returns a short status string."""
    if not rzp.verify_webhook_signature(raw_body, signature):
        raise WebhookRejected("invalid signature")
    try:
        payload = json.loads(raw_body.decode('utf-8'))
    except (ValueError, UnicodeDecodeError) as exc:
        raise WebhookRejected("invalid JSON") from exc

    event = payload.get('event', '')
    event_id = (event_id or payload.get('id') or hashlib.sha256(raw_body).hexdigest())[:64]
    record, created = PaymentWebhookEvent.objects.get_or_create(
        event_id=event_id, defaults={'event': event[:60], 'payload': payload},
    )
    if not created and record.processed_at:
        return 'duplicate'

    try:
        result = _dispatch(event, payload.get('payload') or {})
    except rzp.GatewayError as exc:
        record.error = exc.message
        record.save(update_fields=['error'])
        raise  # 5xx → Razorpay retries later
    except WorkflowError as exc:
        result = f"ignored: {exc.message}"  # business outcome, retrying won't change it
    record.processed_at = timezone.now()
    record.error = '' if not result.startswith('ignored') else result[:1000]
    record.save(update_fields=['processed_at', 'error'])
    return result


def _entity(payload, name):
    return ((payload.get(name) or {}).get('entity')) or {}


def _dispatch(event, payload):
    # `payment.authorized` is deliberately not handled: with auto-capture it races the
    # capture, and `payment.captured` / `order.paid` always follow a successful capture.
    if event in ('payment.captured', 'order.paid'):
        payment = _entity(payload, 'payment')
        order = GatewayOrder.objects.filter(order_id=payment.get('order_id', '')).first()
        if not order:
            return 'ignored: unknown order'
        settle_gateway_payment(order, payment, source=f'webhook:{event}')
        return 'settled'

    if event == 'payment.failed':
        payment = _entity(payload, 'payment')
        order = GatewayOrder.objects.filter(order_id=payment.get('order_id', ''), status=GatewayOrder.CREATED).first()
        if order:
            order.attempts += 1
            order.last_error = (payment.get('error_description') or 'Payment failed')[:255]
            order.save(update_fields=['attempts', 'last_error', 'updated_at'])
        return 'recorded failure'

    if event in ('refund.processed', 'refund.failed'):
        refund = _entity(payload, 'refund')
        ok = event == 'refund.processed'
        Payment.objects.filter(payment_type='REFUND', gateway_transaction_id=refund.get('id', '')).update(
            status='SUCCESS' if ok else 'FAILED',
            failure_reason='' if ok else 'Refund failed at the gateway.',
            updated_at=timezone.now(),
        )
        GatewayOrder.objects.filter(refund_id=refund.get('id', '') or '-').update(
            status=GatewayOrder.REFUNDED if ok else GatewayOrder.REFUND_FAILED, updated_at=timezone.now(),
        )
        if not ok:
            logger.error("Razorpay refund %s FAILED (payment %s)", refund.get('id'), refund.get('payment_id'))
        return 'refund updated'

    return f'ignored: {event}'
