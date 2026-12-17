"""
Client for Exi's integration API (Exi_backend/integrations/README.md).

    EXI_BASE_URL          e.g. https://api.exi.example        (required)
    EXI_INTEGRATION_KEY   from `manage.py create_integration_client` on Exi (required)
    EXI_WEBHOOK_SECRET    printed with the key; checks Exi's webhooks to /api/exi/webhook/
    EXI_TIMEOUT           seconds, default 10

Exi runs the call (ringing state, LiveKit media, recording, transcript). The apps talk to
Exi directly only with a participant token, for one call: join, heartbeat, captions, leave.
"""
import hashlib
import hmac
import logging
import time

import requests
from django.conf import settings

logger = logging.getLogger(__name__)


class ExiError(Exception):
    def __init__(self, message, code='exi_error', status=502):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


def is_configured():
    return bool(getattr(settings, 'EXI_BASE_URL', '') and getattr(settings, 'EXI_INTEGRATION_KEY', ''))


def base_url():
    return settings.EXI_BASE_URL.rstrip('/')


def participant_api_url():
    """Where the apps send participant calls (join, heartbeat, captions, leave)."""
    return f'{base_url()}/api/integrations/participant/'


def _request(method, path, body=None):
    if not is_configured():
        raise ExiError('Video consultations are not set up yet.', 'calls_unavailable', 503)
    url = f'{base_url()}/api/integrations/{path.lstrip("/")}'
    try:
        res = requests.request(
            method, url, json=body, timeout=float(getattr(settings, 'EXI_TIMEOUT', 10)),
            headers={'Authorization': f'Integration {settings.EXI_INTEGRATION_KEY}'},
        )
    except requests.RequestException as exc:
        logger.warning('Exi %s %s unreachable: %s', method, path, exc)
        raise ExiError('The call service is unreachable. Please try again.', 'exi_unreachable', 502)
    try:
        data = res.json()
    except ValueError:
        data = {}
    if 200 <= res.status_code < 300:
        return data
    if res.status_code in (401, 403):
        logger.error('Exi rejected our integration key (HTTP %s)', res.status_code)
        raise ExiError('The call service is misconfigured.', 'exi_auth', 502)
    # Exi's own errors (call_not_active, already_in_call, …) are meaningful: pass them on.
    status = res.status_code if res.status_code in (400, 404, 409, 503) else 502
    raise ExiError(data.get('detail') or f'Call service error {res.status_code}.', data.get('code') or 'exi_error', status)


def start_call(*, external_ref, host, guest, call_type, record, transcribe, metadata=None):
    return _request('POST', 'calls/', {
        'external_ref': external_ref, 'host': host, 'guest': guest, 'call_type': call_type,
        'record': record, 'transcribe': transcribe, 'metadata': metadata or {},
    })


def get_call(call_id):
    return _request('GET', f'calls/{call_id}/')


def end_call(call_id):
    return _request('POST', f'calls/{call_id}/end/')


def participant_token(call_id, external_id):
    return _request('POST', f'calls/{call_id}/participant-token/', {'external_id': external_id})['token']


def recording(call_id, action, by=None):
    return _request('POST', f'calls/{call_id}/recording/{action}/', {'by': by} if by else {})


def transcript(call_id, action, by=None):
    return _request('POST', f'calls/{call_id}/transcript/{action}/', {'by': by} if by else {})


def recording_detail(call_id, recording_id):
    return _request('GET', f'calls/{call_id}/recordings/{recording_id}/')


# --- Webhooks ---------------------------------------------------------------------

def verify_webhook(body, timestamp, signature, now=None):
    """True when Exi signed [body] (raw bytes) recently."""
    secret = getattr(settings, 'EXI_WEBHOOK_SECRET', '')
    if not (secret and timestamp and signature):
        return False
    try:
        age = abs((now or time.time()) - int(timestamp))
    except (TypeError, ValueError):
        return False
    if age > int(getattr(settings, 'EXI_WEBHOOK_TOLERANCE', 300)):
        return False
    mac = hmac.new(secret.encode(), f'{timestamp}.'.encode() + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(f'v1={mac}', signature)
