"""
Second-opinion consults: which doctors to suggest for a report, and when a doctor may
open the reports a patient shared with an appointment.

    access window = [slot start − AI_DOCTOR_ACCESS_MINUTES_BEFORE (10),  slot end + AI_DOCTOR_ACCESS_HOURS_AFTER (24)]
                    and the appointment is not cancelled
"""
import datetime as dt

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from .models import ReportInsight

FALLBACK_SPECIALTIES = ('general physician', 'general medicine', 'internal medicine', 'family medicine')


def minutes_before():
    return int(getattr(settings, 'AI_DOCTOR_ACCESS_MINUTES_BEFORE', 10))


def hours_after():
    return int(getattr(settings, 'AI_DOCTOR_ACCESS_HOURS_AFTER', 24))


def access_window(appt, now=None):
    """{open, opens_at, closes_at, message} for the doctor's view of the shared reports."""
    now = now or timezone.now()
    opens = appt.starts_at - dt.timedelta(minutes=minutes_before())
    closes = appt.ends_at + dt.timedelta(hours=hours_after())
    if appt.status == 'CANCELLED':
        return {'open': False, 'opens_at': opens, 'closes_at': closes, 'state': 'CANCELLED',
                'message': 'This appointment was cancelled, so its reports are no longer shared.'}
    if now < opens:
        return {'open': False, 'opens_at': opens, 'closes_at': closes, 'state': 'NOT_YET',
                'message': f'Reports open {minutes_before()} minutes before the consultation.'}
    if now > closes:
        return {'open': False, 'opens_at': opens, 'closes_at': closes, 'state': 'EXPIRED',
                'message': 'Access to these reports has ended.'}
    return {'open': True, 'opens_at': opens, 'closes_at': closes, 'state': 'OPEN', 'message': ''}


def recommended_doctors(insight, limit=6, request=None):
    """
    Active doctors for the AI's recommended specialties (in that order), falling back to
    general physicians, then featured doctors. Each card carries fees and the next free slot.
    """
    from doctors.models import Doctor
    from doctors.scheduling import SlotEngine
    from doctors.serializers import DoctorCardSerializer
    from partners.models import business_today

    wanted = [s.lower() for s in (insight.recommended_specialties or [])]
    qs = Doctor.objects.filter(status=Doctor.STATUS_ACTIVE).filter(Q(offers_video=True) | Q(offers_clinic=True)) \
        .prefetch_related('specializations').distinct()

    def rank(d):
        names = [s.name.lower() for s in d.specializations.all()]
        for i, w in enumerate(wanted):
            if any(w == n or w in n or n in w for n in names):
                return i
        if any(any(f in n for f in FALLBACK_SPECIALTIES) for n in names):
            return len(wanted)
        return None

    pool = [(rank(d), d) for d in qs]
    matched = [(r, d) for r, d in pool if r is not None]
    reason = 'specialty' if any(r < len(wanted) for r, _ in matched) else 'general'
    if not matched:
        matched = [(99, d) for _, d in pool if d.is_featured] or [(99, d) for _, d in pool]
        reason = 'featured'

    today = business_today()
    nxt = {}
    for _, d in matched:
        slot = SlotEngine(d, today, today + dt.timedelta(days=14)).next_available()
        if slot:
            nxt[d.pk] = slot
    far = (dt.date.max, dt.time.max)
    matched.sort(key=lambda rd: (
        rd[0], rd[1].pk not in nxt,
        (nxt[rd[1].pk][0], nxt[rd[1].pk][1]['start_time']) if rd[1].pk in nxt else far,
        not rd[1].is_featured, -rd[1].experience_years,
    ))
    doctors = [d for _, d in matched[:limit]]
    data = DoctorCardSerializer(doctors, many=True, context={'request': request, 'next_available': nxt}).data
    return {'match': reason, 'specialties': insight.recommended_specialties, 'doctors': data}


def shared_reports_payload(appt, request=None):
    """What the doctor sees for an appointment's shared reports (only call inside the window)."""
    from .engine import public_payload
    out = []
    for b in appt.shared_bookings.select_related('partner').prefetch_related('items'):
        insight = ReportInsight.objects.filter(booking=b).first()
        ai = public_payload(insight, audience='DOCTOR') if insight and insight.revision > 0 else None
        out.append({
            'id': b.pk,
            'booking_id': b.booking_id,
            'lab': b.partner.centre_name,
            'tests': [i.item_name for i in b.items.all()],
            'collected_on': b.sample_collected_at or b.booking_date,
            'released_at': b.report_released_at,
            'verified_by': b.report_verified_by_name,
            'lab_notes': b.report_notes,
            'download_url': f'/api/doctor/appointments/{appt.pk}/reports/{b.pk}/download/',
            'ai_review': ai,
        })
    return out


def due_for_prep(now=None):
    """BOOKED appointments with shared reports whose access window opens now (for the prep reminder)."""
    from doctors.models import DoctorAppointment
    now = now or timezone.now()
    horizon = now + dt.timedelta(minutes=minutes_before())
    today = timezone.localdate(now)
    candidates = DoctorAppointment.objects.filter(
        status='BOOKED', reports_prep_notified_at__isnull=True, shared_bookings__isnull=False,
        date__gte=today - dt.timedelta(days=1), date__lte=today + dt.timedelta(days=1),
    ).select_related('doctor', 'doctor__user').distinct()
    return [a for a in candidates if a.starts_at <= horizon and a.ends_at >= now]
