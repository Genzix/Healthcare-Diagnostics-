"""
Thin, dependency-free Razorpay client (Orders, Payments, Refunds + signature checks).

Why not the official SDK: we only need five endpoints, and owning the HTTP call
gives us explicit timeouts, one error type and trivially mockable tests.

Credentials come from settings (RAZORPAY_KEY_ID / RAZORPAY_KEY_SECRET /
RAZORPAY_WEBHOOK_SECRET) which are read from .env — never hard-code them.
Amounts crossing this boundary are always integer paise.
"""
import hashlib
import hmac
import logging
from decimal import Decimal, ROUND_HALF_UP

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

# Razorpay payment `method` → our Payment.payment_mode choices.
METHOD_TO_MODE = {
    'upi': 'UPI',
    'card': 'CARD',
    'netbanking': 'NET_BANKING',
    'wallet': 'WALLET',
}


class GatewayError(Exception):
    """Any failure talking to Razorpay. `retryable` = network / 5xx, worth trying again."""

    def __init__(self, message, status=None, code='', retryable=False, payload=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.retryable = retryable
        self.payload = payload or {}


# ── Configuration ───────────────────────────────────────────────────

def key_id():
    return getattr(settings, 'RAZORPAY_KEY_ID', '') or ''


def _key_secret():
    return getattr(settings, 'RAZORPAY_KEY_SECRET', '') or ''


def is_configured():
    return bool(key_id() and _key_secret())


def is_enabled():
    """Real money flows through Razorpay (the simulated pay endpoints are then locked)."""
    return getattr(settings, 'PAYMENT_GATEWAY', 'simulated') == 'razorpay'


def is_test_mode():
    return key_id().startswith('rzp_test_')


def to_paise(amount) -> int:
    return int((Decimal(str(amount)) * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))


def from_paise(paise) -> Decimal:
    return (Decimal(int(paise)) / 100).quantize(Decimal('0.01'))


def payment_mode_for(method):
    return METHOD_TO_MODE.get((method or '').lower(), 'ONLINE')


# ── Signatures ──────────────────────────────────────────────────────

def _hmac_hex(secret: str, message: bytes) -> str:
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def verify_payment_signature(order_id: str, payment_id: str, signature: str) -> bool:
    """Checkout handler signature: HMAC_SHA256(order_id + "|" + payment_id, key_secret)."""
    if not (order_id and payment_id and signature and _key_secret()):
        return False
    expected = _hmac_hex(_key_secret(), f"{order_id}|{payment_id}".encode())
    return hmac.compare_digest(expected, str(signature))


def verify_webhook_signature(raw_body: bytes, signature: str) -> bool:
    """Webhook signature: HMAC_SHA256(raw request body, webhook_secret)."""
    secret = getattr(settings, 'RAZORPAY_WEBHOOK_SECRET', '') or ''
    if not (secret and signature):
        return False
    return hmac.compare_digest(_hmac_hex(secret, raw_body), str(signature))


# ── HTTP ────────────────────────────────────────────────────────────

def _request(method, path, json=None, params=None):
    if not is_configured():
        raise GatewayError("Online payments are not configured.", code='not_configured')
    url = f"{getattr(settings, 'RAZORPAY_API_BASE', 'https://api.razorpay.com/v1').rstrip('/')}{path}"
    timeout = (
        float(getattr(settings, 'RAZORPAY_CONNECT_TIMEOUT', 4)),
        float(getattr(settings, 'RAZORPAY_READ_TIMEOUT', 15)),
    )
    try:
        resp = requests.request(method, url, auth=(key_id(), _key_secret()), json=json, params=params, timeout=timeout)
    except requests.RequestException as exc:
        logger.warning("Razorpay %s %s failed: %s", method, path, exc)
        raise GatewayError("Could not reach the payment gateway. Please try again.", retryable=True) from exc

    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code >= 400:
        err = (body or {}).get('error') or {}
        logger.warning("Razorpay %s %s → %s %s", method, path, resp.status_code, err.get('description') or resp.text[:300])
        raise GatewayError(
            err.get('description') or f"Payment gateway error ({resp.status_code}).",
            status=resp.status_code, code=err.get('code', ''), retryable=resp.status_code >= 500 or resp.status_code == 429,
            payload=body,
        )
    return body


def create_order(amount_paise: int, receipt: str, notes: dict) -> dict:
    return _request('POST', '/orders', json={
        'amount': int(amount_paise),
        'currency': 'INR',
        'receipt': receipt[:40],
        'notes': {k: str(v)[:255] for k, v in (notes or {}).items()},
    })


def fetch_payment(payment_id: str) -> dict:
    return _request('GET', f'/payments/{payment_id}')


def fetch_order_payments(order_id: str) -> list:
    return (_request('GET', f'/orders/{order_id}/payments') or {}).get('items', [])


def capture_payment(payment_id: str, amount_paise: int) -> dict:
    """Only needed when the account isn't on auto-capture (payment left `authorized`)."""
    return _request('POST', f'/payments/{payment_id}/capture', json={'amount': int(amount_paise), 'currency': 'INR'})


def refund_payment(payment_id: str, amount_paise: int, notes: dict, receipt: str = '') -> dict:
    payload = {'amount': int(amount_paise), 'speed': 'normal', 'notes': {k: str(v)[:255] for k, v in (notes or {}).items()}}
    if receipt:
        payload['receipt'] = receipt[:40]
    return _request('POST', f'/payments/{payment_id}/refund', json=payload)
