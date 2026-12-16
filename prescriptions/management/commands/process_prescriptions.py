"""
Run every few minutes from cron (required when PRESCRIPTION_RUN_MODE=cron; a safety net otherwise):

    */2 * * * *  python manage.py process_prescriptions

  · reads PROCESSING uploads that no worker picked up, or whose worker died
  · retries FAILED ones with backoff (2 min x attempts), up to PRESCRIPTION_MAX_ATTEMPTS
  · re-reads DISABLED ones once GEMINI_API_KEY is configured
"""
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db.models import Q
from django.utils import timezone

from prescriptions import engine, gemini
from prescriptions.models import Prescription


class Command(BaseCommand):
    help = 'Read queued / retryable prescription uploads.'

    def add_arguments(self, parser):
        parser.add_argument('--limit', type=int, default=25)

    def handle(self, *args, limit, **opts):
        if not gemini.is_configured():
            self.stdout.write('Gemini not configured (GEMINI_API_KEY): nothing to do.')
            return
        now = timezone.now()
        stale = now - timedelta(minutes=getattr(settings, 'PRESCRIPTION_STALE_MINUTES', 5))
        max_attempts = getattr(settings, 'PRESCRIPTION_MAX_ATTEMPTS', 3)

        Prescription.objects.filter(status=Prescription.DISABLED).update(attempts=0)
        candidates = Prescription.objects.filter(
            Q(status=Prescription.DISABLED)
            | Q(status=Prescription.PROCESSING, started_at__isnull=True)
            | Q(status=Prescription.PROCESSING, started_at__lt=stale)
            | Q(status=Prescription.FAILED, attempts__lt=max_attempts)
        ).order_by('created_at')

        done = 0
        for rx in candidates[: limit * 2]:
            if done >= limit:
                break
            if rx.status == Prescription.FAILED and rx.updated_at > now - timedelta(minutes=2 * rx.attempts):
                continue   # backoff
            # A freshly uploaded one is probably being read by its thread right now.
            if rx.status == Prescription.PROCESSING and not rx.started_at and rx.created_at > now - timedelta(minutes=1):
                continue
            if engine.run(rx.pk):
                done += 1
        self.stdout.write(f'Processed {done} prescription(s).')
