"""
Firebase Cloud Messaging (HTTP v1) push backend.

    PUSH_NOTIFICATION_BACKEND = 'push.fcm.FCMPushBackend'   (picked automatically when credentials are set)
    FCM_SERVICE_ACCOUNT_FILE  path to the Firebase service-account JSON   } one of these
    FCM_SERVICE_ACCOUNT_JSON  the JSON itself, or base64 of it            }
    FCM_PROJECT_ID            optional; defaults to the service account's project
    PUSH_WEB_BASE_URL         optional; site origin for absolute links (e.g. https://app.example.com)

One notification -> one message per registered device (web browsers, and Android / iOS apps if
they register later). Web messages are data-only: our service worker (public/sw.js) draws them,
so the look, click target and "replace the earlier reminder" behaviour are the same everywhere.
Native apps get a `notification` block so the OS shows them when the app is in the background.

Delivery rules:
  - Dead tokens (UNREGISTERED / invalid / sender mismatch) are deleted: the browser was reset,
    the app uninstalled or notifications were revoked.
  - 429 / 5xx / network errors are retried with backoff (honouring Retry-After), then raised so the
    Notification row is marked FAILED; one bad device never stops the others.
  - Reminders expire after REMINDER_TTL: a phone that was off all morning should not buzz with
    "take your 8 AM tablet" at 3 PM.
"""
import base64
import json
import logging
import threading
import time

import requests
from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)

SCOPE = 'https://www.googleapis.com/auth/firebase.messaging'
ENDPOINT = 'https://fcm.googleapis.com/v1/projects/{project}/messages:send'
TIMEOUT = 10
RETRIES = 2
REMINDER_TTL = 60 * 60          # seconds
DEFAULT_TTL = 24 * 60 * 60
DEAD_TOKEN_CODES = {'UNREGISTERED', 'SENDER_ID_MISMATCH'}
TIME_SENSITIVE = {'MEDICINE_REMINDER', 'BOOKING_REMINDER', 'OTP', 'DOCTOR_APPOINTMENT', 'APPOINTMENT_REMINDER', 'NEW_BOOKING'}
# A ring is useless once the call has stopped ringing (Exi gives up after 60s).
CALL_KINDS = {'INCOMING_CALL', 'CALL_ENDED'}
CALL_TTL = 60

_lock = threading.Lock()
_creds = None


class FCMError(Exception):
    pass


# ─────────────────────────────── credentials ───────────────────────────────

def _service_account_info():
    raw = getattr(settings, 'FCM_SERVICE_ACCOUNT_JSON', '') or ''
    path = getattr(settings, 'FCM_SERVICE_ACCOUNT_FILE', '') or ''
    if raw.strip():
        text = raw.strip()
        if not text.startswith('{'):
            text = base64.b64decode(text).decode()
        return json.loads(text)
    if path:
        with open(path, encoding='utf-8') as fh:
            return json.load(fh)
    return None


def is_configured():
    try:
        return _service_account_info() is not None
    except (OSError, ValueError):
        return False


def project_id():
    return getattr(settings, 'FCM_PROJECT_ID', '') or (_service_account_info() or {}).get('project_id', '')


def _access_token(force=False):
    """OAuth token for FCM, cached and refreshed ~5 min before expiry (thread-safe)."""
    global _creds
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account
    with _lock:
        if _creds is None:
            info = _service_account_info()
            if not info:
                raise FCMError('FCM is not configured.')
            _creds = service_account.Credentials.from_service_account_info(info, scopes=[SCOPE])
        if force or not _creds.valid or (_creds.expiry and (_creds.expiry - timezone.now().replace(tzinfo=None)).total_seconds() < 300):
            _creds.refresh(Request())
        return _creds.token


# ─────────────────────────────── message ───────────────────────────────

def link_for(data):
    """Where tapping the notification opens (a path in the web app); notify() normally sets data['link']."""
    from bookings.notifications import link_for as _link
    return _link(data.get('type', ''), data.get('audience') or 'PATIENT', ref=data.get('booking_id'))


def _channel(kind):
    """Android notification channel (users can tune each one in system settings)."""
    from bookings.notifications import category_of
    return 'reminders' if kind.startswith('MEDICINE') else category_of(kind).lower()


def build_message(token, platform, title, body, data):
    kind = str(data.get('type', ''))
    link = data.get('link') or link_for(data)
    base = (getattr(settings, 'PUSH_WEB_BASE_URL', '') or '').rstrip('/')
    ttl = CALL_TTL if kind in CALL_KINDS else REMINDER_TTL if kind in TIME_SENSITIVE else DEFAULT_TTL
    # Same tag => the newer notification replaces the older one instead of stacking.
    tag = data.get('tag') or (kind.lower() if kind else 'general')
    payload = {k: str(v) for k, v in {**data, 'title': title, 'body': body, 'link': link, 'tag': tag}.items() if v is not None}
    msg = {'token': token, 'data': payload}
    if platform == 'WEB':
        msg['webpush'] = {'headers': {'Urgency': 'high' if kind in TIME_SENSITIVE | CALL_KINDS else 'normal', 'TTL': str(ttl)}}
        if base:
            msg['webpush']['data'] = {**payload, 'link': base + link}
    elif kind in CALL_KINDS and platform == 'ANDROID':
        # Data-only, high priority: the app itself shows the full-screen incoming-call UI
        # (or takes it down), instead of the OS showing a plain notification.
        msg['android'] = {'priority': 'high', 'ttl': f'{ttl}s'}
    else:
        msg['notification'] = {'title': title, 'body': body}
        msg['android'] = {'priority': 'high', 'ttl': f'{ttl}s', 'collapse_key': tag,
                          'notification': {'tag': tag, 'channel_id': _channel(kind)}}
        msg['apns'] = {'headers': {'apns-priority': '10', 'apns-expiration': str(int(time.time()) + ttl),
                                   'apns-collapse-id': tag},
                       'payload': {'aps': {'sound': 'default', 'thread-id': tag}}}
    return {'message': msg}


# ─────────────────────────────── sending ───────────────────────────────

def _error_code(res):
    try:
        err = res.json().get('error', {})
    except ValueError:
        return '', res.text[:200]
    for d in err.get('details', []):
        if d.get('errorCode'):
            return d['errorCode'], err.get('message', '')
    return err.get('status', ''), err.get('message', '')


def send_one(device, title, body, data):
    """True = delivered, False = token dead (device removed). Raises FCMError on a transient failure."""
    url = ENDPOINT.format(project=project_id())
    message = build_message(device.token, device.platform, title, body, data)
    reauthed = False
    err = FCMError('FCM send failed')
    for attempt in range(RETRIES + 1):
        retry_after = None
        try:
            res = requests.post(url, json=message, timeout=TIMEOUT,
                                headers={'Authorization': f'Bearer {_access_token(force=reauthed)}'})
        except requests.RequestException as exc:
            err = FCMError(f'FCM unreachable: {exc.__class__.__name__}')
        else:
            if res.status_code == 200:
                return True
            code, text = _error_code(res)
            if res.status_code == 404 or code in DEAD_TOKEN_CODES or (
                    res.status_code == 400 and code == 'INVALID_ARGUMENT' and 'token' in text.lower()):
                logger.info('FCM token dead (%s) for device %s; removing', code or res.status_code, device.pk)
                device.delete()
                return False
            if res.status_code == 401 and not reauthed:
                reauthed = True
                continue
            err = FCMError(f'FCM {res.status_code} {code}: {text}'[:255])
            if res.status_code not in (429, 500, 502, 503, 504):
                raise err
            retry_after = res.headers.get('Retry-After')
        if attempt < RETRIES:
            try:
                delay = min(float(retry_after), 10.0)
            except (TypeError, ValueError):
                delay = 0.5 * 2 ** attempt
            time.sleep(delay)
    raise err


class FCMPushBackend:
    """bookings.notifications push backend: send(user, title, body, data) -> bool."""

    def send(self, user, title, body, data=None):
        from .models import PushDevice
        devices = list(PushDevice.objects.filter(user=user))
        if not devices:
            return False
        data = dict(data or {})
        delivered, errors = 0, []
        for d in devices:
            try:
                if send_one(d, title, body, data):
                    delivered += 1
                    PushDevice.objects.filter(pk=d.pk).update(last_sent_at=timezone.now(), failures=0)
            except FCMError as exc:
                errors.append(str(exc))
                PushDevice.objects.filter(pk=d.pk).update(failures=d.failures + 1)
        if delivered:
            return True
        if errors:
            raise FCMError(errors[0])
        return False     # every token was dead
