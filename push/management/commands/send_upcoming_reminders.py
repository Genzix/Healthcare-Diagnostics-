from django.core.management.base import BaseCommand

from push import upcoming


class Command(BaseCommand):
    help = 'Remind patients about tomorrow\'s / upcoming lab visits and doctor consultations (cron: every 5-10 min).'

    def add_arguments(self, parser):
        parser.add_argument('--prune', action='store_true', help='Also delete reminder claims older than 30 days.')

    def handle(self, *args, **opts):
        sent = upcoming.send_all()
        msg = f"lab={sent['lab']} consult={sent['consult']}"
        if opts['prune']:
            msg += f' pruned={upcoming.prune()}'
        self.stdout.write(msg)
