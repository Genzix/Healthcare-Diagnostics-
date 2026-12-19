"""
Thin Google Gemini client (native generateContent REST API, plain `requests`, no SDK).

    GEMINI_API_KEY          required: without it prescription reading reports DISABLED
    GEMINI_MODEL            default gemini-3.8-flash
    GEMINI_BASE_URL         default https://generativelanguage.googleapis.com/v1beta
    GEMINI_TIMEOUT          seconds per attempt, default 60
    GEMINI_THINKING_BUDGET  default 0 (off: reading a slip needs no reasoning and it costs
                            output tokens). Empty = let the model decide.

The native API is used rather than Gemini's OpenAI-compatible endpoint because it takes
images and PDFs inline and enforces `responseSchema`, so callers get a dict or a
GeminiError, never free text. 429 / 5xx / timeouts are retried with backoff.
"""
import base64
import json
import logging
import time

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}


class GeminiError(Exception):
    def __init__(self, message, retryable=False, status=None):
        super().__init__(message)
        self.message = message
        self.retryable = retryable
        self.status = status


def _cfg(name, default=None):
    return getattr(settings, name, default)


def is_configured():
    return bool(_cfg('GEMINI_API_KEY')) and _cfg('PRESCRIPTION_AI_ENABLED', True)


def model_name():
    return _cfg('GEMINI_MODEL', 'gemini-3.8-flash')


def file_part(data, mime_type):
    return {'inlineData': {'mimeType': mime_type, 'data': base64.b64encode(data).decode()}}


def text_part(text):
    return {'text': text}


def generate_json(system, parts, schema, *, max_tokens=4096, temperature=0.1, retries=2, timeout=None):
    """
    One structured generation. `parts` is a list of file_part / text_part.
    Returns (data: dict, meta: {model, usage}). Raises GeminiError.
    """
    if not is_configured():
        raise GeminiError('Gemini is not configured (GEMINI_API_KEY missing).')
    base = _cfg('GEMINI_BASE_URL', 'https://generativelanguage.googleapis.com/v1beta').rstrip('/')
    url = f'{base}/models/{model_name()}:generateContent'
    generation = {
        'temperature': temperature,
        'maxOutputTokens': max_tokens,
        'responseMimeType': 'application/json',
        'responseSchema': schema,
    }
    budget = _cfg('GEMINI_THINKING_BUDGET', '0')
    if str(budget).strip() != '':
        generation['thinkingConfig'] = {'thinkingBudget': int(budget)}
    body = {
        'systemInstruction': {'parts': [{'text': system}]},
        'contents': [{'role': 'user', 'parts': parts}],
        'generationConfig': generation,
    }
    headers = {'x-goog-api-key': _cfg('GEMINI_API_KEY'), 'Content-Type': 'application/json'}
    timeout = float(timeout or _cfg('GEMINI_TIMEOUT', 60))

    last = None
    for attempt in range(retries + 1):
        retry_after = None
        try:
            res = requests.post(url, json=body, headers=headers, timeout=timeout)
        except requests.RequestException as exc:
            last = GeminiError(f'Gemini unreachable: {exc.__class__.__name__}', retryable=True)
        else:
            if res.status_code == 200:
                return _parse(res)
            last = GeminiError(_error_text(res), retryable=res.status_code in RETRYABLE_STATUS, status=res.status_code)
            if not last.retryable:
                break
            retry_after = res.headers.get('retry-after')
        if attempt < retries:
            time.sleep(_backoff(attempt, retry_after))
    logger.warning('Gemini call failed: %s', last.message)
    raise last


def _backoff(attempt, retry_after=None):
    try:
        return min(float(retry_after), 20.0)
    except (TypeError, ValueError):
        return min(2 ** attempt * 1.5, 20.0)


def _error_text(res):
    try:
        msg = res.json().get('error', {}).get('message', '')
    except ValueError:
        msg = res.text[:200]
    return f'Gemini error {res.status_code}: {msg}'[:450]


def _parse(res):
    try:
        payload = res.json()
    except ValueError:
        raise GeminiError('Gemini returned an unexpected response.', retryable=True)
    blocked = (payload.get('promptFeedback') or {}).get('blockReason')
    if blocked:
        raise GeminiError(f'Gemini declined the request ({blocked}).')
    try:
        candidate = payload['candidates'][0]
    except (KeyError, IndexError, TypeError):
        raise GeminiError('Gemini returned no answer.', retryable=True)
    finish = candidate.get('finishReason', 'STOP')
    if finish == 'MAX_TOKENS':
        raise GeminiError('Gemini response was cut off (token limit).', retryable=True)
    if finish not in ('STOP', 'FINISH_REASON_UNSPECIFIED'):
        raise GeminiError(f'Gemini stopped early ({finish}).')
    text = ''.join(p.get('text', '') for p in (candidate.get('content') or {}).get('parts', []) if not p.get('thought'))
    try:
        data = json.loads(text)
    except ValueError:
        raise GeminiError('Gemini returned invalid JSON.', retryable=True)
    if not isinstance(data, dict):
        raise GeminiError('Gemini returned invalid JSON.', retryable=True)
    return data, {'model': payload.get('modelVersion', model_name()), 'usage': payload.get('usageMetadata', {})}
