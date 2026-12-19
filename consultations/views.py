"""
Consultation calls, prescriptions and suggested tests.

Doctor portal   /api/doctor/appointments/<pk>/consultation/            GET   everything for this appointment
                /api/doctor/appointments/<pk>/call/                    POST  {call_type?, record?, transcribe?} call the patient
                /api/doctor/appointments/<pk>/call/token/              POST  fresh Exi participant token (app restarted)
                /api/doctor/appointments/<pk>/call/end/                POST
                /api/doctor/appointments/<pk>/call/recording/<start|stop>/
                /api/doctor/appointments/<pk>/call/transcript/<start|stop>/
                /api/doctor/appointments/<pk>/call/draft/              POST  {lines} -> prescription draft so far
                /api/doctor/appointments/<pk>/patient-history/         GET   earlier visits to this doctor
                /api/doctor/appointments/<pk>/prescriptions/           POST  send a prescription (in the call or after)
                /api/doctor/appointments/<pk>/recordings/<id>/         GET   fresh download URL
Patient         /api/doctor-appointments/<pk>/consultation/            GET
                /api/doctor-appointments/<pk>/call/join/               POST  -> {participant_api, participant_token, call}
                /api/doctor-appointments/<pk>/call/recording/stop/     POST  (and transcript/stop/): the patient's say
                /api/doctor-appointments/<pk>/prescriptions/<id>/cart/       POST {test_ids?} -> tests to add to the cart
                /api/doctor-appointments/<pk>/prescriptions/<id>/medicines/  POST {medicine_ids?} -> "My medicines"
                /api/doctor-appointments/<pk>/recordings/<id>/         GET
Exi             /api/exi/webhook/                                      POST  signed by Exi
"""
import json
import logging

from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from doctors.models import DoctorAppointment
from doctors.views import IsDoctor

from . import exi, history, services
from .models import ConsultationCall, ConsultationPrescription, ConsultationRecording, ConsultationTranscript, ExiWebhookDelivery
from .services import ConsultationError

logger = logging.getLogger(__name__)


def ok(payload=None, http_status=status.HTTP_200_OK):
    return Response({'success': True, **(payload or {})}, status=http_status)


def err(e):
    return Response({'success': False, 'code': e.code, 'message': e.message, **e.extra}, status=e.status)


def _flag(v):
    return v.strip().lower() in ('1', 'true', 'yes', 'on') if isinstance(v, str) else bool(v)


def _doctor_appt(request, pk):
    return get_object_or_404(DoctorAppointment.objects.select_related('doctor', 'patient'), pk=pk, doctor=request.doctor)


def _patient_appt(request, pk):
    return get_object_or_404(DoctorAppointment.objects.select_related('doctor', 'patient'), pk=pk, patient=request.user)


def _live(appt):
    call = services.live_call(appt)
    if call is None:
        raise ConsultationError('There is no call going on.', 'no_live_call', 404)
    return call


def _join_payload(call, token):
    return {'participant_api': exi.participant_api_url(), 'participant_token': token,
            'call': services.call_payload(call, for_doctor=False)}


class Base(APIView):
    def handle_exception(self, exc):
        if isinstance(exc, ConsultationError):
            return err(exc)
        return super().handle_exception(exc)


# ─────────────────────────────── doctor ───────────────────────────────

class DoctorConsultationView(Base):
    permission_classes = [IsDoctor]

    def get(self, request, pk):
        return ok({'consultation': services.consultation_payload(_doctor_appt(request, pk), for_doctor=True)})


class DoctorCallView(Base):
    """POST call/ — ring the patient. Returns the doctor's own Exi participant token: join with it at once."""
    permission_classes = [IsDoctor]

    def post(self, request, pk):
        appt = _doctor_appt(request, pk)
        d = request.data
        call, token = services.start_call(
            appt, call_type=d.get('call_type') or 'video',
            record=_flag(d.get('record', False)), transcribe=_flag(d.get('transcribe', False)),
        )
        return ok(_join_payload(call, token), status.HTTP_201_CREATED)


class DoctorCallTokenView(Base):
    permission_classes = [IsDoctor]

    def post(self, request, pk):
        call = _live(_doctor_appt(request, pk))
        return ok(_join_payload(call, services.participant_token(call, 'doctor')))


class DoctorCallEndView(Base):
    permission_classes = [IsDoctor]

    def post(self, request, pk):
        call = services.end_call(_live(_doctor_appt(request, pk)))
        return ok({'call': services.call_payload(call, for_doctor=True)})


class DoctorCallToggleView(Base):
    permission_classes = [IsDoctor]

    def post(self, request, pk, what, action):
        call = _live(_doctor_appt(request, pk))
        return ok({'result': services.toggle(call, what, action, 'doctor')})


class DoctorCallDraftView(Base):
    """POST call/draft/ {"lines": [{"speaker": "doctor"|"patient", "text": "..."}]}
    -> {notes: {chief_complaint, …, draft: {diagnosis, advice, follow_up_date, medicines, tests, unmatched_tests}}}
    Only while the call is on and being transcribed; at most once every few seconds (429 too_soon)."""
    permission_classes = [IsDoctor]

    def post(self, request, pk):
        return ok({'notes': services.live_draft(_live(_doctor_appt(request, pk)), request.data.get('lines'))})


class DoctorPatientHistoryView(Base):
    permission_classes = [IsDoctor]

    def get(self, request, pk):
        return ok({'history': history.patient_history(_doctor_appt(request, pk))})


class DoctorPrescriptionView(Base):
    """POST prescriptions/
    {
      "diagnosis": "Viral fever", "advice": "Rest, fluids. Come back if fever > 3 days.",
      "follow_up_date": "2026-12-24",
      "medicines": [{"name": "Dolo 650", "form": "TABLET", "dose_morning": 1, "dose_night": 1,
                     "timing": "AFTER_FOOD", "duration_days": 3}],
      "tests": [{"test_id": 12, "note": "fasting"}, 15],
      "allergies": ["Penicillin"],       // heard in the live notes
      "allergies_checked": true          // send despite a 409 allergy_warning {conflicts: [{medicine, allergy, reason}]}
    }"""
    permission_classes = [IsDoctor]

    def post(self, request, pk):
        appt = _doctor_appt(request, pk)
        rx = services.create_prescription(appt, request.doctor, request.data)
        return ok({'prescription': services.prescription_payload(rx)}, status.HTTP_201_CREATED)


class DoctorNotesRetryView(Base):
    """POST transcripts/<id>/notes/ — write the AI notes again after they failed."""
    permission_classes = [IsDoctor]

    def post(self, request, pk, t_id):
        appt = _doctor_appt(request, pk)
        services.retry_summary(get_object_or_404(
            ConsultationTranscript.objects.select_related('call__appointment'), pk=t_id, call__appointment=appt))
        return ok({}, status.HTTP_202_ACCEPTED)


class DoctorRecordingView(Base):
    permission_classes = [IsDoctor]

    def get(self, request, pk, rec_id):
        appt = _doctor_appt(request, pk)
        rec = get_object_or_404(ConsultationRecording.objects.select_related('call'), pk=rec_id, call__appointment=appt)
        return ok({'url': services.recording_url(rec)})


# ─────────────────────────────── patient ───────────────────────────────

class PatientConsultationView(Base):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        return ok({'consultation': services.consultation_payload(_patient_appt(request, pk), for_doctor=False)})


class PatientIncomingCallView(Base):
    """GET /api/consultations/incoming-call/ -> {call: {...} | null, poll_after: seconds}.
    Polled by the patient app while open; poll_after keeps it cheap outside consultation times."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        call = services.incoming_call(request.user)
        poll_after = services.POLL_FAST if call else services.incoming_poll_after(request.user)
        return ok({'call': call, 'poll_after': poll_after})


class PatientCallJoinView(Base):
    """POST call/join/ — the patient tapped Accept (or "Join" in the appointment screen).
    Then: POST {participant_api}join/ with `Authorization: Participant <token>` -> LiveKit url + token."""
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        call = _live(_patient_appt(request, pk))
        return ok(_join_payload(call, services.participant_token(call, 'patient')))


class PatientCallStopView(Base):
    """POST call/recording/stop/ or call/transcript/stop/ — the patient does not want it."""
    permission_classes = [IsAuthenticated]

    def post(self, request, pk, what):
        call = _live(_patient_appt(request, pk))
        return ok({'result': services.toggle(call, what, 'stop', 'patient')})


class PatientAINotesConsentView(Base):
    """POST call/ai-notes/ {"agree": true|false} — may this consultation be transcribed and read by AI?
    Ask while live_call.transcribe is true and ai_consent is null. Can be changed at any time."""
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        agree = request.data.get('agree')
        if not isinstance(agree, bool):
            raise ConsultationError('agree must be true or false.')
        return ok({'transcribing': services.set_ai_consent(_patient_appt(request, pk), agree), 'ai_consent': agree})


def _patient_rx(request, pk, rx_id):
    appt = _patient_appt(request, pk)
    return get_object_or_404(ConsultationPrescription.objects.select_related('appointment__patient'),
                             pk=rx_id, appointment=appt)


class PatientPrescriptionCartView(Base):
    """POST prescriptions/<id>/cart/  {test_ids?: all by default}
    -> {test_ids, tests}: add these to the cart, then book with /api/bookings/lab-plan/ as usual."""
    permission_classes = [IsAuthenticated]

    def post(self, request, pk, rx_id):
        from prescriptions.engine import test_brief
        tests = services.add_tests_to_cart(_patient_rx(request, pk, rx_id), request.data.get('test_ids'))
        return ok({'test_ids': [t.id for t in tests], 'tests': [test_brief(t) for t in tests]})


class PatientPrescriptionMedicinesView(Base):
    """POST prescriptions/<id>/medicines/  {medicine_ids?: all by default} -> added to "My medicines"."""
    permission_classes = [IsAuthenticated]

    def post(self, request, pk, rx_id):
        from medications.views import payload as medication_payload
        meds = services.add_medicines(_patient_rx(request, pk, rx_id), request.data.get('medicine_ids'))
        return ok({'medications': [medication_payload(m) for m in meds]})


class PatientRecordingView(Base):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk, rec_id):
        appt = _patient_appt(request, pk)
        rec = get_object_or_404(ConsultationRecording.objects.select_related('call'), pk=rec_id, call__appointment=appt)
        return ok({'url': services.recording_url(rec)})


# ─────────────────────────────── Exi webhook ───────────────────────────────

class ExiWebhookView(APIView):
    """Signed by Exi (X-Exi-Signature over "<timestamp>.<raw body>"). 2xx = done; anything else is retried."""
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        body = request.body
        if not exi.verify_webhook(body, request.headers.get('X-Exi-Timestamp'), request.headers.get('X-Exi-Signature')):
            return Response({'detail': 'Bad signature.'}, status=status.HTTP_401_UNAUTHORIZED)
        try:
            event = json.loads(body)
            delivery = event['id']
            kind = event['type']
        except (ValueError, KeyError, TypeError):
            return Response({'detail': 'Bad event.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            with transaction.atomic():
                ExiWebhookDelivery.objects.create(delivery_id=delivery, event_type=kind[:40])
                result = services.handle_webhook(event)
        except IntegrityError:
            return Response({'result': 'duplicate'})
        except Exception:
            # Rolled back, delivery row included: Exi's retry gets another go.
            logger.exception('Exi webhook %s (%s) failed', delivery, kind)
            return Response({'detail': 'Failed.'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        return Response({'result': result})
