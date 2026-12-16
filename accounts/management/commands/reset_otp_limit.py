"""
Unblock a phone number that hit the OTP send limits (testing, or a genuine user
locked out), without turning the limits off for everyone.

    python manage.py reset_otp_limit 8297048755
    python manage.py reset_otp_limit +918297048755 --dry-run

Clears that number's LOGIN / REGISTRATION / PASSWORD_RESET OTP history and its
double-tap send locks. Family-member OTPs are left alone: verified ones are
reused later to link a family member's phone.
"""
import re

from django.core.cache import cache
from django.core.management.base import BaseCommand, CommandError

from accounts.models import PhoneOTP

PURPOSES = ('LOGIN', 'REGISTRATION', 'PASSWORD_RESET')


class Command(BaseCommand):
    help = 'Clear the OTP rate limit for one phone number.'

    def add_arguments(self, parser):
        parser.add_argument('phone', help='Mobile number, with or without +91.')
        parser.add_argument('--dry-run', action='store_true', help='Show what would be cleared.')

    def handle(self, phone, dry_run=False, **opts):
        digits = re.sub(r'\D', '', phone)
        if len(digits) < 10:
            raise CommandError('Give a full 10-digit mobile number.')
        local = digits[-10:]

        records = PhoneOTP.objects.filter(phone_number__endswith=local, purpose__in=PURPOSES)
        numbers = sorted(set(records.values_list('phone_number', flat=True)))
        count = records.count()

        if dry_run:
            self.stdout.write(f'Would clear {count} OTP record(s) for {", ".join(numbers) or local}.')
            return

        records.delete()
        for number in numbers or [f'+91{local}']:
            cache.delete_many([f'otp-send:{p}:{number}' for p in PURPOSES])
        self.stdout.write(self.style.SUCCESS(
            f'Cleared {count} OTP record(s) for {", ".join(numbers) or local}. They can request an OTP now.'
        ))
