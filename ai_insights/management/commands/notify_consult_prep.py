"""
Every minute:

    * * * * *  python manage.py notify_consult_prep

Tells doctors when the reports a patient shared become viewable (AI_DOCTOR_ACCESS_MINUTES_BEFORE
before the slot), once per appointment.
"""
from django.core.management.base import BaseCommand
from django.utils import timezone

from ai_insights import consult


class Command(BaseCommand):
    help = 'Notify doctors that shared reports are open for an upcoming consultation.'

    def handle(self, *args, **opts):
        from bookings.notifications import DOCTOR, link_for, notify
        n = 0
        for appt in consult.due_for_prep():
            count = appt.shared_bookings.count()
            notify(appt.doctor.user, 'DOCTOR_APPOINTMENT', 'Reports ready for your next consult',
                   f"{appt.patient_name} shared {count} lab report{'s' if count != 1 else ''} with an AI review "
                   f"for {appt.start_time:%I:%M %p}. Open the appointment to review before you start.",
                   audience=DOCTOR, link=link_for('DOCTOR_APPOINTMENT', DOCTOR, ref=appt.date.isoformat()))
            appt.reports_prep_notified_at = timezone.now()
            appt.save(update_fields=['reports_prep_notified_at'])
            n += 1
        self.stdout.write(f'notified={n}')
