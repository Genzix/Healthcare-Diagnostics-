"""
What a doctor sees about a patient before and during a consultation: that patient's earlier visits
to THIS doctor (reasons, private notes, AI notes, prescriptions) and the medicines from them.

The patient's own health card is added only when they agreed to share it for this appointment, from 10
minutes before the slot to a day after. Other doctors' visits are never included. Shared lab reports are
served by ai_insights, in the same window.
"""
import datetime as dt

from django.db.models import Prefetch

from doctors.models import DoctorAppointment as A
from medications.models import local_today
from partners.models import business_tz

from .models import ConsultationCall, ConsultationPrescription, ConsultationTranscript

MAX_VISITS = 20


def same_patient(appt):
    """This doctor's appointments for the same person (not just the same account)."""
    qs = A.objects.filter(doctor_id=appt.doctor_id, patient_id=appt.patient_id, family_member_id=appt.family_member_id)
    if appt.family_member_id is None:
        # Deleting a family member blanks family_member on their old visits: without the name
        # check those would show up as the account holder's own history.
        qs = qs.filter(patient_name__iexact=appt.patient_name)
    return qs


def _local_date(moment):
    return moment.astimezone(business_tz()).date()


def _running_medicines(prescriptions, today):
    """Newest prescription of each medicine that is still running (or was given no end)."""
    from .services import medicine_payload
    out, seen = [], set()
    for rx in sorted(prescriptions, key=lambda r: r.created_at, reverse=True):
        start = _local_date(rx.created_at)
        for m in rx.medicines.all():
            key = m.name.lower()
            if key in seen:
                continue
            seen.add(key)
            until = start + dt.timedelta(days=m.duration_days - 1) if m.duration_days else None
            if until is None or until >= today:
                out.append({**medicine_payload(m), 'since': start, 'until': until})
    return out


def _ai_note(appt):
    """The latest call's AI notes, without the prescription draft."""
    for call in appt.calls.all():  # newest first
        for t in reversed(list(call.transcripts.all())):
            if t.summary_status == ConsultationTranscript.READY and t.summary:
                return {k: v for k, v in t.summary.items() if k != 'draft' and v}
    return None


# Emergency contact, steps, water and sleep stay private.
def shared_health_card(appt):
    """{state: NOT_SHARED | NOT_YET | OPEN | EXPIRED | CANCELLED, opens_at, readings: [{label, value, status, recorded_at}]}"""
    from accounts.models import HealthCardProfile, HealthMetricHistory, ensure_health_card_tables
    from ai_insights.consult import access_window
    if appt.health_card_shared_at is None or appt.family_member_id is not None:
        return {'state': 'NOT_SHARED', 'opens_at': None, 'readings': []}
    window = access_window(appt)
    out = {'state': window['state'], 'opens_at': window['opens_at'], 'readings': []}
    if not window['open']:
        return out
    ensure_health_card_tables()
    p = HealthCardProfile.objects.filter(user_id=appt.patient_id).select_related('user').first()
    if p is None:
        return out
    dates = {}
    for name, at in (HealthMetricHistory.objects.filter(user_id=appt.patient_id, category__in=['BODY', 'VITALS'])
                     .order_by('recorded_at').values_list('metric_name', 'recorded_at')):
        dates[name] = at

    def add(label, value, logged_as='', status=''):
        if value:
            out['readings'].append({'label': label, 'value': value, 'status': status,
                                    'recorded_at': dates.get(logged_as)})

    add('Blood group', p.blood_group)
    add('Blood pressure', p.bp_systolic and p.bp_diastolic and p.bp_display, 'bp', status=p.bp_status)
    add('Pulse', p.heart_rate and f'{p.heart_rate} bpm', 'heart_rate')
    add('SpO2', p.spo2 and p.spo2_display, 'spo2', status=p.spo2_status)
    add('Temperature', p.temperature_f and p.temperature_display, 'temperature_f')
    add('Height', p.height_cm and f'{p.height_cm:g} cm', 'height_cm')
    add('Weight', p.weight_kg and f'{p.weight_kg:g} kg', 'weight_kg')
    add('BMI', p.bmi and str(p.bmi), 'weight_kg', status=p.bmi_category)
    return out


def patient_history(appt):
    from .services import known_allergies, prescription_payload
    today = local_today()
    rx_qs = (ConsultationPrescription.objects.select_related('doctor', 'call')
             .prefetch_related('medicines', 'suggested_tests__test'))
    earlier = same_patient(appt).exclude(pk=appt.pk).filter(date__lte=today)
    total = earlier.filter(status=A.STATUS_COMPLETED).count()
    visits = list(earlier.order_by('-date', '-start_time').prefetch_related(
        Prefetch('consult_prescriptions', queryset=rx_qs),
        Prefetch('calls', queryset=ConsultationCall.objects.prefetch_related('transcripts')),
    )[:MAX_VISITS])
    current = list(rx_qs.filter(appointment=appt))
    last = next((v for v in visits if v.status == A.STATUS_COMPLETED), None)
    return {
        'patient': {'name': appt.patient_name, 'age': appt.patient_age, 'gender': appt.patient_gender,
                    'is_family_member': appt.family_member_id is not None},
        'allergies': known_allergies(appt),
        'health_card': shared_health_card(appt),
        'completed_visits': total,
        'last_visit': last.date if last else None,
        'running_medicines': _running_medicines(
            [rx for v in visits for rx in v.consult_prescriptions.all()] + current, today),
        'visits': [{
            'id': v.pk, 'reference': v.reference, 'date': v.date, 'start_time': v.start_time.strftime('%H:%M'),
            'mode': v.mode, 'status': v.status, 'reason': v.reason, 'doctor_notes': v.doctor_notes,
            'ai_note': _ai_note(v),
            'prescriptions': [prescription_payload(rx) for rx in v.consult_prescriptions.all()],
        } for v in visits],
    }
