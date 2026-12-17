"""
Notifications for everyone on the platform: patients, partner labs, doctors and admins.

    notify(user, type, title, message, booking=None, audience=PATIENT, link=None, push=None, push_text=None)
    notify_admins(type, title, message, booking=None, link=None)

In-app: a `Notification` row, created inside the caller's transaction so it appears atomically
with the change it describes.

Push: sent *after* the transaction commits (never announce a change that then rolls back) through
a pluggable backend (`PUSH_NOTIFICATION_BACKEND`, FCM in production, logging otherwise). A backend
implements `send(user, title, body, data) -> bool` (False = no device); raising marks the row
FAILED and never breaks the request.

Who gets a push is decided here, not at each call site:
  - push=None (the default) -> every type pushes except those in IN_APP_ONLY.
  - push=False / True        -> the caller overrides (e.g. no push for the patient's own action).
  - The recipient can mute a whole category (push.models.NotificationPreference); the in-app row
    is still created, so nothing is lost.

`audience` says which portal the recipient is acting in for this notification (one phone number can
be a patient *and* a partner), so the link opens the right screen: a partner tapping "New booking"
lands in /partner/bookings, not in the patient app.
"""
import logging

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils.module_loading import import_string

from .models import Notification

logger = logging.getLogger(__name__)

PATIENT, PARTNER, DOCTOR, ADMIN = 'PATIENT', 'PARTNER', 'DOCTOR', 'ADMIN'

# Categories the recipient can mute for push (in-app always keeps the row).
CATEGORIES = {
    'BOOKINGS': ('Bookings & payments', 'Confirmations, cancellations, payments, refunds and visit reminders'),
    'TEST_PROGRESS': ('Test progress & reports', 'Sample collected, lab updates and report ready'),
    'APPOINTMENTS': ('Doctor appointments', 'Bookings, changes and reminders for consultations'),
    'MEDICINES': ('Medicine reminders', 'Dose reminders and refill alerts'),
    'HEALTH': ('Health insights', 'AI report reviews, follow-up questions and the daily check-in'),
    'ADMIN_ALERTS': ('Platform alerts', 'New bookings, partner sign-ups and support questions'),
}

TYPE_CATEGORY = {
    'PAYMENT_RESULT': 'BOOKINGS', 'PARTNER_CONFIRMATION': 'BOOKINGS', 'PARTNER_REJECTION': 'BOOKINGS',
    'BOOKING_REMINDER': 'BOOKINGS', 'BOOKING_CANCELLED': 'BOOKINGS', 'BALANCE_PAYMENT_REMINDER': 'BOOKINGS',
    'NEW_BOOKING': 'BOOKINGS',
    'SAMPLE_COLLECTED': 'TEST_PROGRESS', 'SAMPLE_RECEIVED': 'TEST_PROGRESS', 'LAB_ANALYSIS': 'TEST_PROGRESS',
    'REPORT_READY': 'TEST_PROGRESS', 'TEST_COMPLETED': 'TEST_PROGRESS', 'REPORT_DOWNLOADED': 'TEST_PROGRESS',
    'DOCTOR_APPOINTMENT': 'APPOINTMENTS', 'APPOINTMENT_REMINDER': 'APPOINTMENTS',
    'MEDICINE_REMINDER': 'MEDICINES', 'MEDICINE_REFILL': 'MEDICINES',
    'AI_INSIGHT': 'HEALTH', 'DAILY_CHECKIN': 'HEALTH',
    'SUPPORT': 'SUPPORT',
    'SUPPORT_INQUIRY': 'ADMIN_ALERTS', 'PARTNER_SIGNUP': 'ADMIN_ALERTS', 'ADMIN_BOOKING': 'ADMIN_ALERTS',
}

# Recorded in-app, never pushed: the user did it themselves a moment ago, or it is pure noise.
IN_APP_ONLY = {'REPORT_DOWNLOADED'}


def category_of(notification_type):
    return TYPE_CATEGORY.get(notification_type, 'BOOKINGS')


# ─────────────────────────────── links ───────────────────────────────

def link_for(notification_type, audience=PATIENT, booking=None, ref=None):
    """Path in the web app that this notification opens, for the recipient's portal."""
    bid = booking.booking_id if booking is not None else ref
    if audience == PARTNER:
        return f'/partner/bookings?q={bid}' if bid else '/partner/bookings'
    if audience == DOCTOR:
        return f'/doctor/appointments?date={ref}' if ref else '/doctor/appointments'
    if audience == ADMIN:
        if notification_type == 'PARTNER_SIGNUP':
            return f'/admin/partners?q={ref}' if ref else '/admin/partners'
        if notification_type == 'SUPPORT_INQUIRY':
            return '/admin'
        return f'/admin/bookings?q={bid}' if bid else '/admin/bookings'
    # Patient app
    if notification_type in ('MEDICINE_REMINDER', 'MEDICINE_REFILL'):
        return '/profile#medicines'
    if notification_type == 'DAILY_CHECKIN':
        return '/dashboard'
    if notification_type in ('DOCTOR_APPOINTMENT', 'APPOINTMENT_REMINDER'):
        return '/appointments'
    if bid:
        return f'/bookings/{bid}'
    return '/notifications'


# ─────────────────────────────── push ───────────────────────────────

class LoggingPushBackend:
    """Default backend: no push provider configured — log and mark SKIPPED."""

    def send(self, user, title, body, data=None):
        logger.info("push(skipped, no provider) user=%s title=%r data=%s", getattr(user, 'pk', None), title, data)
        return False


def _backend():
    path = getattr(settings, 'PUSH_NOTIFICATION_BACKEND', 'bookings.notifications.LoggingPushBackend')
    return import_string(path)()


# Categories offered in each portal's notification settings.
PORTAL_CATEGORIES = {
    PATIENT: ('BOOKINGS', 'TEST_PROGRESS', 'APPOINTMENTS', 'MEDICINES', 'HEALTH'),
    PARTNER: ('BOOKINGS',),
    DOCTOR: ('APPOINTMENTS',),
    ADMIN: ('ADMIN_ALERTS',),
}


def _muted(notif):
    try:
        from push.models import NotificationPreference
    except ImportError:   # push app not installed
        return False
    return NotificationPreference.is_muted(notif.user, notif.audience, category_of(notif.notification_type))


def _tag(notif):
    """Same tag = the newer notification replaces the older one on the device instead of stacking."""
    kind = notif.notification_type
    if kind.startswith('MEDICINE'):
        return kind.lower()                                   # follow-up replaces the reminder
    if notif.booking_id and kind in TYPE_CATEGORY and category_of(kind) == 'TEST_PROGRESS':
        return f'booking-{notif.booking_id}'                  # "sample received" replaces "sample collected"
    return f'n-{notif.pk}'


def _deliver_push(notification_id, push_title=None, push_body=None):
    notif = Notification.objects.select_related('user', 'booking').filter(pk=notification_id).first()
    if not notif:
        return
    if _muted(notif):
        notif.push_status, notif.push_error = 'SKIPPED', 'muted by user'
        notif.save(update_fields=['push_status', 'push_error'])
        return
    data = {'type': notif.notification_type, 'notification_id': notif.pk, 'audience': notif.audience,
            'link': notif.link or link_for(notif.notification_type, notif.audience, notif.booking),
            'tag': _tag(notif)}
    if notif.booking_id:
        data.update(booking_id=notif.booking.booking_id, booking_pk=notif.booking_id)
    try:
        sent = _backend().send(notif.user, push_title or notif.title, push_body or notif.message, data)
        notif.push_status = 'SENT' if sent else 'SKIPPED'
        notif.push_error = ''
    except Exception as exc:  # a push outage must never fail the request
        logger.exception("push delivery failed for notification %s", notification_id)
        notif.push_status = 'FAILED'
        notif.push_error = str(exc)[:255]
    notif.save(update_fields=['push_status', 'push_error'])


# ─────────────────────────────── API ───────────────────────────────

def notify(user, notification_type, title, message, booking=None, push=None, push_text=None,
           audience=PATIENT, link=None):
    """
    Create an in-app notification and (unless push=False or the type is IN_APP_ONLY) queue a push
    for after commit.
    push_text=(title, body) replaces the text on the device (lock screen) only, e.g. to keep
    medicine names out of it; the in-app notification keeps the full message.
    """
    if user is None:
        return None
    if push is None:
        push = notification_type not in IN_APP_ONLY
    notif = Notification.objects.create(
        user=user,
        booking=booking,
        notification_type=notification_type,
        title=title[:200],
        message=message,
        audience=audience,
        link=(link or link_for(notification_type, audience, booking))[:255],
        push_status='PENDING' if push else 'NOT_REQUESTED',
    )
    if push:
        pt, pb = push_text or (None, None)
        transaction.on_commit(lambda: _deliver_push(notif.pk, pt, pb))
    return notif


def admin_users():
    from django.contrib.auth import get_user_model
    return get_user_model().objects.filter(is_active=True).filter(Q(role='ADMIN') | Q(is_superuser=True))


def notify_admins(notification_type, title, message, booking=None, link=None, ref=None, exclude=None):
    """One notification per active admin. Never raises: an alert must not break the request."""
    try:
        link = link or link_for(notification_type, ADMIN, booking, ref)
        out = []
        for admin in admin_users():
            if exclude is not None and admin.pk == getattr(exclude, 'pk', exclude):
                continue
            out.append(notify(admin, notification_type, title, message, booking=booking, audience=ADMIN, link=link))
        return out
    except Exception:
        logger.exception('admin notification failed: %s', title)
        return []
