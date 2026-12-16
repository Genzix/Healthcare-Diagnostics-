"""
Run every few minutes from cron (required when AI_INSIGHTS_RUN_MODE=cron; a safety net otherwise):

    */5 * * * *  python manage.py process_ai_insights

  · runs QUEUED reviews and stale PROCESSING ones (worker died mid-run)
  · retries FAILED reviews with backoff (5 min × attempts), up to AI_MAX_ATTEMPTS
  · re-queues DISABLED reviews once an API key is configured
  · creates reviews for released reports that never got one (e.g. paid after release)
"""
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from ai_insights import engine, llm
from ai_insights.models import AIPreference, ReportInsight


class Command(BaseCommand):
    help = 'Run queued / retryable AI report reviews.'

    def add_arguments(self, parser):
        parser.add_argument('--limit', type=int, default=25)
        parser.add_argument('--sweep-days', type=int, default=30, help='Look back this far for released reports without a review')

    def handle(self, *args, limit, sweep_days, **opts):
        if not llm.is_configured():
            self.stdout.write('AI not configured (OPENAI_API_KEY) — nothing to do.')
            return
        now = timezone.now()
        max_attempts = getattr(settings, 'AI_MAX_ATTEMPTS', 3)

        requeued = 0
        for i in ReportInsight.objects.filter(status=ReportInsight.DISABLED).select_related('user'):
            if engine.has_consent(i.user):
                i.status = ReportInsight.QUEUED
                i.save(update_fields=['status', 'updated_at'])
                requeued += 1

        swept = self._sweep(now - timedelta(days=sweep_days))

        stale = now - timedelta(minutes=getattr(settings, 'AI_STALE_MINUTES', 10))
        ids = list(ReportInsight.objects.filter(status=ReportInsight.QUEUED).order_by('queued_at').values_list('pk', flat=True)[:limit])
        ids += list(ReportInsight.objects.filter(status=ReportInsight.PROCESSING, started_at__lt=stale).values_list('pk', flat=True)[:limit])
        for i in ReportInsight.objects.filter(status=ReportInsight.FAILED, attempts__lt=max_attempts)[:limit]:
            if i.updated_at <= now - timedelta(minutes=5 * max(1, i.attempts)):
                ids.append(i.pk)

        done = failed = 0
        for pk in dict.fromkeys(ids[:limit]):
            result = engine.run(pk)
            if result is None:
                continue
            if result.status == ReportInsight.FAILED:
                failed += 1
            else:
                done += 1
        self.stdout.write(f'requeued={requeued} swept={swept} completed={done} failed={failed}')

    def _sweep(self, since):
        from bookings import workflow as wf
        from bookings.models import Booking
        consented = AIPreference.objects.filter(consent_given_at__isnull=False, consent_withdrawn_at__isnull=True,
                                                auto_review_reports=True).values('user_id')
        rows = Booking.objects.filter(
            booking_status__in=wf.REPORT_RELEASED, report_released_at__gte=since, ai_insight__isnull=True,
            user_id__in=consented,
        ).exclude(report_file='').select_related('user')[:100]
        n = 0
        for b in rows:
            try:
                engine.ensure_insight(b)
                n += 1
            except engine.InsightError:
                pass  # not visible yet (unpaid)
        return n
