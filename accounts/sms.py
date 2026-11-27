"""
SMS delivery for OTPs.

Providers
---------
``aoc``      – AOC Portal HTTP gateway (``GET /v1/sms``) on the transactional route.
``console``  – prints the code to stdout / log. Local development and the test-suite.

The provider is chosen by ``settings.SMS_PROVIDER`` (defaults to ``aoc`` when an
API key is configured, otherwise ``console``).

DLT (India)
-----------
Transactional SMS in India is only delivered when the text matches a DLT-registered
template character for character. Every OTP therefore goes out through
``settings.SMS_OTP_TEMPLATE``; callers can't pass free text. To send a different
wording, register it with DLT first, then change the setting.

Delivery outcome
----------------
``send_otp`` never raises. It returns an ``SmsResult`` with one of three statuses:

* ``sent``    – the gateway accepted the message.
* ``failed``  – it definitely was not sent (bad config, rejected, unreachable).
                The caller should discard the OTP and tell the user to retry.
* ``unknown`` – the request reached the gateway but no answer came back (read
                timeout). The SMS may still arrive, so the caller keeps the OTP.

Retries happen only when the request provably never reached the gateway
(connection refused / DNS / connect timeout) or the gateway answered 429/502/503/504.
A read timeout is never retried, so the user can't get two different codes.

The API key and the OTP are never written to logs.
"""
import logging
import re
import time
from dataclasses import dataclass
from urllib.parse import quote, urlencode

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

SENT, FAILED, UNKNOWN = 'sent', 'failed', 'unknown'

DEFAULT_OTP_TEMPLATE = (
    'Dear Customer, OTP for your mobile number verification is {otp}. Regards, The Chakra.'
)

_RETRY_STATUSES = {429, 502, 503, 504}
_ERROR_WORDS = ('error', 'fail', 'invalid', 'insufficient', 'denied', 'blocked', 'reject', 'unauthor')
_OK_WORDS = ('success', 'ok', 'sent', 'submit', 'accept', 'queue', 'deliver')


class SmsConfigError(Exception):
    pass


@dataclass(frozen=True)
class SmsResult:
    status: str
    provider: str
    message_id: str = ''
    error: str = ''

    @property
    def ok(self) -> bool:
        """True unless the message was definitely not sent."""
        return self.status != FAILED


def _setting(name, default=None):
    return getattr(settings, name, default)


def provider_name() -> str:
    explicit = (_setting('SMS_PROVIDER') or '').strip().lower()
    if explicit:
        return explicit
    return 'aoc' if _setting('SMS_API_KEY') else 'console'


def uses_real_gateway() -> bool:
    return provider_name() != 'console'


# ─────────────────────────── formatting ───────────────────────────

def to_msisdn(phone) -> str:
    """
    Any Indian mobile form → '91XXXXXXXXXX' (what the gateway expects).
    Raises ValueError for anything that isn't a valid Indian mobile.
    """
    digits = re.sub(r'\D', '', str(phone or ''))
    if digits.startswith('00'):
        digits = digits[2:]
    if len(digits) == 11 and digits.startswith('0'):
        digits = digits[1:]
    if len(digits) == 10:
        digits = '91' + digits
    if not re.fullmatch(r'91[6-9]\d{9}', digits):
        raise ValueError('SMS OTP is supported for Indian mobile numbers only.')
    return digits


def mask(phone) -> str:
    d = re.sub(r'\D', '', str(phone or ''))
    return f'{d[:-10]}{d[-10:-8]}xxxxxx{d[-2:]}' if len(d) >= 10 else 'x' * len(d)


def render_otp_message(otp_code: str) -> str:
    template = _setting('SMS_OTP_TEMPLATE') or DEFAULT_OTP_TEMPLATE
    if '{otp}' not in template:
        raise SmsConfigError('SMS_OTP_TEMPLATE must contain the {otp} placeholder.')
    return template.replace('{otp}', otp_code)


# ─────────────────────────── providers ───────────────────────────

def _send_console(msisdn: str, text: str, otp_code: str) -> SmsResult:
    logger.info('SMS[console] to %s: %s', mask(msisdn), text.replace(otp_code, '******'))
    print('\n' + '=' * 55)
    print(f' [SMS CONSOLE] To: +{msisdn}')
    print(f' OTP CODE: {otp_code}')
    print('=' * 55 + '\n')
    return SmsResult(SENT, 'console', message_id='console')


def _is_connect_failure(exc) -> bool:
    """True when the request certainly never reached the gateway."""
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return True
    if not isinstance(exc, requests.exceptions.ConnectionError):
        return False
    text = repr(exc)
    return any(s in text for s in (
        'NewConnectionError', 'NameResolutionError', 'Failed to resolve',
        'Connection refused', 'Max retries exceeded',
    )) and 'RemoteDisconnected' not in text and 'Connection aborted' not in text


def _interpret(response) -> SmsResult:
    """
    Classify a gateway response. Handles JSON and plain text bodies, because
    gateway answers vary by account and API version.
    """
    body_text = (response.text or '').strip()
    try:
        body = response.json()
    except ValueError:
        body = None

    if response.status_code >= 400:
        detail = ''
        if isinstance(body, dict):
            detail = str(body.get('message') or body.get('error') or body.get('description') or '')
        return SmsResult(FAILED, 'aoc', error=f'HTTP {response.status_code} {detail or body_text[:200]}'.strip())

    if isinstance(body, dict):
        status = body.get('status', body.get('Status'))
        message = str(body.get('message') or body.get('Message') or body.get('description') or '')
        if body.get('error') or body.get('errors'):
            return SmsResult(FAILED, 'aoc', error=str(body.get('error') or body.get('errors'))[:300])
        if status is not None:
            s = str(status).strip().lower()
            if status is False or s in ('0', 'false') or any(w in s for w in _ERROR_WORDS):
                return SmsResult(FAILED, 'aoc', error=(message or s)[:300])
            if status is True or s in ('1', 'true', '200') or any(w in s for w in _OK_WORDS):
                return SmsResult(SENT, 'aoc', message_id=_message_id(body))
        if message and any(w in message.lower() for w in _ERROR_WORDS):
            return SmsResult(FAILED, 'aoc', error=message[:300])
        logger.warning('SMS gateway returned an unrecognised body; treating as sent: %s', body_text[:300])
        return SmsResult(SENT, 'aoc', message_id=_message_id(body))

    lowered = body_text.lower()
    if any(w in lowered for w in _ERROR_WORDS):
        return SmsResult(FAILED, 'aoc', error=body_text[:300])
    return SmsResult(SENT, 'aoc', message_id=body_text[:64])


def _message_id(body: dict) -> str:
    for key in ('msgid', 'message_id', 'messageId', 'id', 'request_id', 'requestId', 'batch_id'):
        if body.get(key):
            return str(body[key])
    data = body.get('data')
    if isinstance(data, list) and data and isinstance(data[0], dict):
        data = data[0]
    if isinstance(data, dict):
        for key in ('msgid', 'message_id', 'messageId', 'id'):
            if data.get(key):
                return str(data[key])
    return ''


def _send_aoc(msisdn: str, text: str) -> SmsResult:
    api_key = _setting('SMS_API_KEY')
    sender = _setting('SMS_SENDER')
    if not api_key or not sender:
        raise SmsConfigError('SMS_API_KEY and SMS_SENDER must be set for the aoc provider.')

    params = {
        'apikey': api_key,
        'sender': sender,
        'type': _setting('SMS_ROUTE', 'TRANS'),
        'to': msisdn,
        'text': text,
    }
    # %20 (not '+') for spaces: the text must match the DLT template exactly.
    url = f"{_setting('SMS_API_URL', 'https://api.aoc-portal.com/v1/sms')}?{urlencode(params, quote_via=quote)}"
    timeout = (_setting('SMS_CONNECT_TIMEOUT_SECONDS', 4), _setting('SMS_READ_TIMEOUT_SECONDS', 10))
    max_retries = max(0, int(_setting('SMS_MAX_RETRIES', 2)))

    for attempt in range(max_retries + 1):
        last = attempt == max_retries
        try:
            response = requests.get(url, timeout=timeout, headers={'Accept': 'application/json'})
        except requests.exceptions.ReadTimeout:
            # The gateway has the request; it may well deliver. Don't resend.
            return SmsResult(UNKNOWN, 'aoc', error='read timeout')
        except requests.exceptions.RequestException as exc:
            if _is_connect_failure(exc) and not last:
                time.sleep(0.4 * 2 ** attempt)
                continue
            # Never log `exc` verbatim: its message embeds the URL and the API key.
            return SmsResult(FAILED, 'aoc', error=f'{type(exc).__name__}: gateway unreachable')

        if response.status_code in _RETRY_STATUSES and not last:
            time.sleep(0.4 * 2 ** attempt)
            continue
        return _interpret(response)

    return SmsResult(FAILED, 'aoc', error='retries exhausted')  # pragma: no cover


_PROVIDERS = {'aoc': _send_aoc}


# ─────────────────────────── public API ───────────────────────────

def send_otp(phone, otp_code: str, *, purpose: str = '') -> SmsResult:
    """Sends ``otp_code`` to ``phone`` using the DLT OTP template. Never raises."""
    provider = provider_name()
    started = time.monotonic()
    try:
        msisdn = to_msisdn(phone)
        text = render_otp_message(otp_code)
        if provider == 'console':
            result = _send_console(msisdn, text, otp_code)
        elif provider in _PROVIDERS:
            result = _PROVIDERS[provider](msisdn, text)
        else:
            raise SmsConfigError(f'Unknown SMS_PROVIDER {provider!r}.')
    except ValueError as exc:
        result = SmsResult(FAILED, provider, error=str(exc))
    except SmsConfigError as exc:
        logger.error('SMS misconfigured: %s', exc)
        result = SmsResult(FAILED, provider, error='SMS service is not configured.')
    except Exception:  # noqa: BLE001 — a crash here must not take the request down
        logger.exception('Unexpected SMS failure (provider=%s, purpose=%s)', provider, purpose)
        result = SmsResult(FAILED, provider, error='unexpected error')

    elapsed_ms = int((time.monotonic() - started) * 1000)
    log = logger.info if result.status == SENT else logger.warning if result.status == UNKNOWN else logger.error
    log('SMS %s provider=%s purpose=%s to=%s id=%s ms=%d %s',
        result.status, result.provider, purpose or '-', mask(phone), result.message_id or '-',
        elapsed_ms, result.error)
    return result


# ─────────────────────────── system checks ───────────────────────────

def check_sms_config(app_configs=None, **kwargs):
    from django.core.checks import Error, Warning

    issues = []
    provider = provider_name()
    if provider not in ('console', *_PROVIDERS):
        issues.append(Error(f'Unknown SMS_PROVIDER {provider!r}.', id='accounts.E101'))
    if provider == 'aoc' and not (_setting('SMS_API_KEY') and _setting('SMS_SENDER')):
        issues.append(Error('SMS_PROVIDER is "aoc" but SMS_API_KEY / SMS_SENDER are missing.', id='accounts.E102'))
    if '{otp}' not in (_setting('SMS_OTP_TEMPLATE') or DEFAULT_OTP_TEMPLATE):
        issues.append(Error('SMS_OTP_TEMPLATE must contain {otp}.', id='accounts.E103'))
    if provider != 'console' and _setting('SHOW_DEBUG_OTP', False):
        issues.append(Warning(
            'SHOW_DEBUG_OTP is on while a real SMS gateway is configured: OTPs are returned in API responses.',
            hint='Set SHOW_DEBUG_OTP=False in production.', id='accounts.W101'))
    if provider == 'console' and not _setting('DEBUG', False) and 'test' not in __import__('sys').argv[1:2]:
        issues.append(Warning(
            'No SMS gateway configured: OTPs are only printed to the server console.',
            hint='Set SMS_API_KEY in .env.', id='accounts.W102'))
    return issues
