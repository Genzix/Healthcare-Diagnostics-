"""
Safety net for lost callbacks: settle Razorpay orders that were paid but never
confirmed (browser closed, webhook not delivered), and resend failed refunds.

    python manage.py reconcile_payments            # orders from the last 48 h
    python manage.py reconcile_payments --hours 6

Run it from cron every ~15 minutes in production.
"""
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from bookings import razorpay_gateway as rzp
from bookings.models import GatewayOrder, Payment
from bookings.payments import issue_gateway_refund, reconcile_order


class Command(BaseCommand):
    help = "Reconcile open Razorpay orders and retry failed gateway refunds."

    def add_arguments(self, parser):
        parser.add_argument('--hours', type=int, default=48)

    def handle(self, *args, hours, **options):
        if not (rzp.is_enabled() and rzp.is_configured()):
            self.stdout.write("Razorpay is not enabled — nothing to do.")
            return
        since = timezone.now() - timedelta(hours=hours)
        settled = 0
        for order in GatewayOrder.objects.filter(status=GatewayOrder.CREATED, created_at__gte=since).order_by('created_at'):
            if reconcile_order(order).status != GatewayOrder.CREATED:
                settled += 1
        retried = 0
        for refund in Payment.objects.filter(payment_type='REFUND', status__in=('FAILED', 'INITIATED'), created_at__gte=since).exclude(gateway=''):
            if not refund.gateway_transaction_id.startswith('rfnd_'):
                issue_gateway_refund(refund.pk, retry=True)
                retried += 1
        self.stdout.write(self.style.SUCCESS(f"Settled {settled} order(s); retried {retried} refund(s)."))
