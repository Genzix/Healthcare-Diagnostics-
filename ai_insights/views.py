from django.http import FileResponse
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from . import consult, daily, engine, llm
from .models import ReportInsight


def _err(exc):
    return Response({'success': False, 'code': exc.code, 'message': exc.message}, status=exc.status)


def _booking(user, ref):
    from bookings.models import Booking
    qs = Booking.objects.select_related('user', 'partner').filter(user=user)
    b = qs.filter(pk=ref).first() if str(ref).isdigit() else qs.filter(booking_id=ref).first()
    if not b:
        raise engine.InsightError('Booking not found.', code='not_found', status=404)
    return b


def _pref_payload(user):
    p = engine.preference_for(user)
    return {
        'consent': p.has_consent,
        'consent_given_at': p.consent_given_at,
        'auto_review_reports': p.auto_review_reports,
        'daily_checkin_enabled': p.daily_checkin_enabled,
        'ai_available': llm.is_configured(),
        'disclaimer': engine.DISCLAIMER,
    }


# ─────────────────────────── preferences & consent ───────────────────────────

class AIPreferenceView(APIView):
    """
    GET   /api/ai/preferences/
    PATCH /api/ai/preferences/ {auto_review_reports?, daily_checkin_enabled?}
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response({'success': True, 'preferences': _pref_payload(request.user)})

    def patch(self, request):
        p = engine.preference_for(request.user)
        for f in ('auto_review_reports', 'daily_checkin_enabled'):
            if f in request.data:
                setattr(p, f, bool(request.data[f]) and str(request.data[f]).lower() not in ('false', '0'))
        p.save()
        return Response({'success': True, 'preferences': _pref_payload(request.user)})


class AIConsentView(APIView):
    """
    POST   /api/ai/consent/ {accept: true, auto_review_reports?, daily_checkin_enabled?}
    DELETE /api/ai/consent/   withdraw (nothing more is sent to the AI provider)
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        if request.data.get('accept') not in (True, 'true', 'True', 1, '1'):
            return Response({'success': False, 'message': 'Please accept to enable AI review.'}, status=400)
        engine.give_consent(request.user, request.data.get('auto_review_reports'), request.data.get('daily_checkin_enabled'))
        # Reports waiting for consent are queued now.
        for insight in ReportInsight.objects.filter(user=request.user, status=ReportInsight.CONSENT_REQUIRED).select_related('booking'):
            try:
                engine.ensure_insight(insight.booking, explicit=True)
            except engine.InsightError:
                pass
        return Response({'success': True, 'preferences': _pref_payload(request.user)})

    def delete(self, request):
        engine.withdraw_consent(request.user)
        return Response({'success': True, 'preferences': _pref_payload(request.user)})


# ─────────────────────────── report reviews ───────────────────────────

class ReportInsightListView(APIView):
    """GET /api/ai/reports/ — the patient's reviewed reports, newest first."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        rows = ReportInsight.objects.filter(user=request.user).select_related('booking').order_by('-updated_at')[:50]
        return Response({'success': True, 'insights': [
            {**engine.public_payload(i), 'patient_name': i.booking.patient_name,
             'tests': [x.item_name for x in i.booking.items.all()]}
            for i in rows
        ]})


class ReportInsightView(APIView):
    """GET /api/ai/reports/<booking>/ — the AI review of one report (created on first look)."""
    permission_classes = [IsAuthenticated]

    def get(self, request, ref):
        try:
            b = _booking(request.user, ref)
            insight = ReportInsight.objects.filter(booking=b).first() or engine.ensure_insight(b)
        except engine.InsightError as exc:
            return _err(exc)
        return Response({'success': True, 'insight': engine.public_payload(insight),
                         'preferences': _pref_payload(request.user)})


class ReportInsightGenerateView(APIView):
    """POST /api/ai/reports/<booking>/generate/ — start (or retry) the review now."""
    permission_classes = [IsAuthenticated]

    def post(self, request, ref):
        try:
            b = _booking(request.user, ref)
            if not engine.has_consent(request.user):
                raise engine.InsightError('Please allow AI review first.', code='consent_required', status=403)
            if not llm.is_configured():
                raise engine.InsightError('AI review is not available yet. Please check back soon.', code='ai_disabled', status=503)
            insight = engine.ensure_insight(b, explicit=True)
            if insight.status == ReportInsight.FAILED:
                insight.attempts = 0
                insight.status = ReportInsight.QUEUED
                insight.save(update_fields=['attempts', 'status', 'updated_at'])
                engine.schedule(insight)
        except engine.InsightError as exc:
            return _err(exc)
        insight.refresh_from_db()
        return Response({'success': True, 'insight': engine.public_payload(insight)}, status=status.HTTP_202_ACCEPTED)


class ReportInsightAnswerView(APIView):
    """POST /api/ai/reports/<booking>/answers/ {answers: {question_id: answer}} → refined review."""
    permission_classes = [IsAuthenticated]

    def post(self, request, ref):
        try:
            b = _booking(request.user, ref)
            insight = ReportInsight.objects.filter(booking=b).first()
            if not insight:
                raise engine.InsightError('No AI review for this report yet.', code='not_found', status=404)
            engine.submit_answers(insight, request.data.get('answers'))
        except engine.InsightError as exc:
            return _err(exc)
        insight.refresh_from_db()
        return Response({'success': True, 'message': 'Thanks — refining your review.',
                         'insight': engine.public_payload(insight)}, status=status.HTTP_202_ACCEPTED)


class ReportDoctorsView(APIView):
    """GET /api/ai/reports/<booking>/doctors/ — doctors for the recommended specialties, with fees and next slot."""
    permission_classes = [IsAuthenticated]

    def get(self, request, ref):
        try:
            b = _booking(request.user, ref)
        except engine.InsightError as exc:
            return _err(exc)
        insight = ReportInsight.objects.filter(booking=b).first() or ReportInsight(booking=b, user=request.user)
        return Response({'success': True, 'booking': b.pk, **consult.recommended_doctors(insight, request=request)})


# ─────────────────────────── daily check-in ───────────────────────────

def _checkin_payload(c):
    return {
        'id': c.id, 'date': c.date, 'topic': c.topic, 'question': c.question, 'answer_type': c.answer_type,
        'options': c.options, 'why': c.why, 'answered': bool(c.answered_at), 'answer': c.answer,
        'tip': c.tip if c.answered_at else '', 'source': c.source,
    }


class DailyCheckInView(APIView):
    """GET /api/ai/daily/ — today's question + streak."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        c = daily.todays_checkin(request.user)
        return Response({'success': True, 'checkin': _checkin_payload(c), 'streak': daily.streak(request.user),
                         'disclaimer': engine.DISCLAIMER})


class DailyCheckInAnswerView(APIView):
    """POST /api/ai/daily/answer/ {answer}"""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        c = daily.todays_checkin(request.user)
        try:
            daily.answer_checkin(c, request.data.get('answer'))
        except ValueError as exc:
            return Response({'success': False, 'message': str(exc)}, status=400)
        return Response({'success': True, 'checkin': _checkin_payload(c), 'streak': daily.streak(request.user)})


class DailyCheckInHistoryView(APIView):
    """GET /api/ai/daily/history/?days=30"""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        try:
            days = max(1, min(int(request.query_params.get('days', 30)), 180))
        except ValueError:
            days = 30
        rows = request.user.daily_checkins.order_by('-date')[:days]
        return Response({'success': True, 'streak': daily.streak(request.user),
                         'checkins': [_checkin_payload(c) for c in rows]})


# ─────────────────────────── doctor: shared reports ───────────────────────────

def _doctor_appt(request, pk):
    from doctors.models import DoctorAppointment
    from doctors.views import get_doctor
    doctor = get_doctor(request.user)
    if doctor is None:
        return None
    return get_object_or_404(DoctorAppointment.objects.select_related('doctor'), pk=pk, doctor=doctor)


class DoctorSharedReportsView(APIView):
    """GET /api/doctor/appointments/<pk>/reports/ — opens AI_DOCTOR_ACCESS_MINUTES_BEFORE the slot."""
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        appt = _doctor_appt(request, pk)
        if appt is None:
            return Response({'success': False, 'message': 'Doctor account required.'}, status=403)
        window = consult.access_window(appt)
        count = appt.shared_bookings.count()
        body = {'success': True, 'access': window, 'shared_count': count, 'reason': appt.reason, 'reports': []}
        if window['open']:
            body['reports'] = consult.shared_reports_payload(appt, request)
        return Response(body)


class DoctorSharedReportDownloadView(APIView):
    """GET /api/doctor/appointments/<pk>/reports/<booking_pk>/download/"""
    permission_classes = [IsAuthenticated]

    def get(self, request, pk, booking_pk):
        appt = _doctor_appt(request, pk)
        if appt is None:
            return Response({'success': False, 'message': 'Doctor account required.'}, status=403)
        window = consult.access_window(appt)
        if not window['open']:
            return Response({'success': False, 'message': window['message'], 'access': window}, status=403)
        b = appt.shared_bookings.filter(pk=booking_pk).first()
        if not b or not b.report_file:
            return Response({'success': False, 'message': 'Report not found.'}, status=404)
        return FileResponse(b.report_file.open('rb'), content_type='application/pdf', as_attachment=False,
                            filename=f'{b.booking_id}.pdf')
