"""
Every 5 minutes:

    */5 * * * *  python manage.py send_medication_reminders

Sends due medicine reminders (grouped per patient and time), one follow-up for doses still not
ticked an hour later, and low-stock refill alerts. Idempotent: safe to overlap or re-run.
See medications/reminders.py.
"""
from django.core.management.base import BaseCommand

from medications import reminders


class Command(BaseCommand):
    help = 'Send due medicine reminders, follow-ups and refill alerts.'

    def add_arguments(self, parser):
        parser.add_argument('--no-push', action='store_true', help='In-app notifications only.')
        parser.add_argument('--skip-refills', action='store_true')

    def handle(self, *args, no_push=False, skip_refills=False, **opts):
        sent = reminders.send_due(push=not no_push)
        refills = 0 if skip_refills else reminders.send_refills(push=not no_push)
        self.stdout.write(f"reminders={sent['reminders']} follow_ups={sent['follow_ups']} refills={refills}")
