"""
Once a day (morning, business time zone):

    0 8 * * *  python manage.py send_daily_checkins

Creates today's 1MinDoc question for every patient who has it on, and sends one reminder.
"""
from django.core.management.base import BaseCommand
from django.utils import timezone

from ai_insights import daily


class Command(BaseCommand):
    help = "Create and push today's daily check-in question."

    def add_arguments(self, parser):
        parser.add_argument('--limit', type=int, default=5000)

    def handle(self, *args, limit, **opts):
        from bookings.notifications import notify
        sent = 0
        for user in daily.users_for_daily_push()[:limit]:
            checkin = daily.todays_checkin(user)
            if checkin.notified_at or checkin.answered_at:
                continue
            notify(user, 'DAILY_CHECKIN', 'Your 1-minute health check-in', checkin.question, push=True)
            checkin.notified_at = timezone.now()
            checkin.save(update_fields=['notified_at'])
            sent += 1
        self.stdout.write(f'sent={sent}')
