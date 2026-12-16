"""
Thin OpenAI Chat Completions client (plain `requests`, no SDK).

    OPENAI_API_KEY      required — without it every AI feature reports DISABLED
    OPENAI_MODEL        default gpt-4o-mini (must accept PDF file input for report reviews)
    OPENAI_BASE_URL     default https://api.openai.com/v1 (Azure / proxy compatible)
    OPENAI_TIMEOUT      seconds, default 90

Output is forced into a JSON schema (structured outputs), so callers get a dict or an
LLMError — never free text to parse. 429 / 5xx / timeouts are retried with backoff.
"""
import base64
import json
import logging
import time

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

RETRYABLE_STATUS = {408, 409, 429, 500, 502, 503, 504}


class LLMError(Exception):
    def __init__(self, message, retryable=False, status=None):
        super().__init__(message)
        self.message = message
        self.retryable = retryable
        self.status = status


def _cfg(name, default=None):
    return getattr(settings, name, default)


def is_configured():
    return bool(_cfg('OPENAI_API_KEY')) and _cfg('AI_INSIGHTS_ENABLED', True)


def model_name():
    return _cfg('OPENAI_MODEL', 'gpt-4o-mini')


def pdf_part(pdf_bytes, filename='report.pdf'):
    """A user-message content part carrying a PDF (works for scanned reports too)."""
    return {
        'type': 'file',
        'file': {'filename': filename, 'file_data': 'data:application/pdf;base64,' + base64.b64encode(pdf_bytes).decode()},
    }


def complete_json(system, user_content, schema_name, schema, *, max_tokens=2500, temperature=0.2, retries=2):
    """
    One structured completion. `user_content` is a string or a list of content parts.
    Returns (data: dict, meta: {model, usage}). Raises LLMError.
    """
    if not is_configured():
        raise LLMError('AI is not configured (OPENAI_API_KEY missing).')
    url = _cfg('OPENAI_BASE_URL', 'https://api.openai.com/v1').rstrip('/') + '/chat/completions'
    body = {
        'model': model_name(),
        'temperature': temperature,
        'max_tokens': max_tokens,
        'messages': [
            {'role': 'system', 'content': system},
            {'role': 'user', 'content': user_content},
        ],
        'response_format': {'type': 'json_schema', 'json_schema': {'name': schema_name, 'strict': True, 'schema': schema}},
    }
    headers = {'Authorization': f"Bearer {_cfg('OPENAI_API_KEY')}", 'Content-Type': 'application/json'}
    timeout = float(_cfg('OPENAI_TIMEOUT', 90))

    last = None
    for attempt in range(retries + 1):
        retry_after = None
        try:
            res = requests.post(url, json=body, headers=headers, timeout=timeout)
        except requests.RequestException as exc:
            last = LLMError(f'AI provider unreachable: {exc.__class__.__name__}', retryable=True)
        else:
            if res.status_code == 200:
                return _parse(res)
            last = LLMError(_error_text(res), retryable=res.status_code in RETRYABLE_STATUS, status=res.status_code)
            if not last.retryable:
                break
            retry_after = res.headers.get('retry-after')
        if attempt < retries:
            time.sleep(_backoff(attempt, retry_after))
    logger.warning('LLM call failed: %s', last.message)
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
    return f'AI provider error {res.status_code}: {msg}'[:450]


def _parse(res):
    try:
        payload = res.json()
        choice = payload['choices'][0]
        message = choice['message']
    except (ValueError, KeyError, IndexError):
        raise LLMError('AI provider returned an unexpected response.', retryable=True)
    if message.get('refusal'):
        raise LLMError(f"AI declined the request: {message['refusal'][:200]}")
    if choice.get('finish_reason') == 'length':
        raise LLMError('AI response was cut off (token limit).', retryable=True)
    try:
        data = json.loads(message.get('content') or '')
    except ValueError:
        raise LLMError('AI returned invalid JSON.', retryable=True)
    return data, {'model': payload.get('model', model_name()), 'usage': payload.get('usage', {})}
