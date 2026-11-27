"""
Razorpay webhook endpoint — plain Django (not DRF) so we read the exact raw bytes
the signature was computed over. Configure in Razorpay Dashboard → Webhooks:

    URL     https://<api-host>/api/payments/razorpay/webhook/
    Secret  same value as RAZORPAY_WEBHOOK_SECRET
    Events  payment.captured, payment.failed, order.paid, refund.processed, refund.failed
"""
import logging

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import payments
from .razorpay_gateway import GatewayError

logger = logging.getLogger(__name__)


@csrf_exempt
@require_POST
def razorpay_webhook(request):
    try:
        result = payments.handle_webhook(
            request.body,
            request.headers.get('X-Razorpay-Signature', ''),
            request.headers.get('X-Razorpay-Event-Id', ''),
        )
    except payments.WebhookRejected as exc:
        logger.warning("Rejected Razorpay webhook: %s", exc)
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
    except GatewayError as exc:
        # Transient — a non-2xx makes Razorpay redeliver the event.
        return JsonResponse({'ok': False, 'error': exc.message}, status=503)
    except Exception:  # never leak internals; Razorpay retries on 5xx
        logger.exception("Razorpay webhook processing crashed")
        return JsonResponse({'ok': False}, status=500)
    return JsonResponse({'ok': True, 'result': result})
