from django.conf import settings
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView

from . import engine, gemini
from .models import Prescription, PrescriptionItem

TRUE = (True, 'true', 'True', '1', 1, 'yes', 'on')


def _err(exc):
    return Response({'success': False, 'code': exc.code, 'message': exc.message}, status=exc.status)


class IsAdmin(BasePermission):
    """Staff, superusers and users with role ADMIN (same rule as the catalogue admin)."""

    def has_permission(self, request, view):
        u = request.user
        return bool(u and u.is_authenticated and (u.is_staff or u.is_superuser or getattr(u, 'role', '') == 'ADMIN'))


class UploadThrottle(UserRateThrottle):
    """Each upload is a paid AI call: cap per user."""
    scope = 'prescription_upload'

    def get_rate(self):
        return getattr(settings, 'PRESCRIPTION_UPLOAD_RATE', '20/hour')


def _mine(request, pk):
    return get_object_or_404(Prescription.objects.prefetch_related('items', 'medicines'), pk=pk, user=request.user)


def _file_response(rx):
    ext = rx.file.name.rsplit('.', 1)[-1]
    return FileResponse(rx.file.open('rb'), content_type=rx.content_type, as_attachment=False,
                        filename=f'prescription-{rx.pk}.{ext}')


# ─────────────────────────────── patient ───────────────────────────────

class PrescriptionListCreateView(APIView):
    """
    GET  /api/prescriptions/            my last 20 uploads
    POST /api/prescriptions/            multipart: file=<jpg|png|webp|heic|pdf>, consent=true
         201 new (status PROCESSING: poll GET /api/prescriptions/<id>/), 200 same file uploaded before
    """
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get_throttles(self):
        return [UploadThrottle()] if self.request.method == 'POST' else []

    def get(self, request):
        qs = Prescription.objects.filter(user=request.user).prefetch_related('items', 'medicines')[:20]
        return Response({'success': True, 'ai_available': gemini.is_configured(),
                         'prescriptions': [engine.payload(rx) for rx in qs]})

    def post(self, request):
        if request.data.get('consent') not in TRUE:
            return Response({'success': False, 'code': 'consent_required',
                             'message': 'Please agree to let us read your prescription with AI.'}, status=400)
        try:
            rx, created = engine.create_from_upload(request.user, request.FILES.get('file'))
        except engine.PrescriptionError as exc:
            return _err(exc)
        rx.refresh_from_db()
        return Response({'success': True, 'duplicate': not created, 'prescription': engine.payload(rx)},
                        status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


class PrescriptionDetailView(APIView):
    """
    GET    /api/prescriptions/<id>/     status, tests read and their catalogue matches
    DELETE /api/prescriptions/<id>/     delete the upload and everything read from it
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        return Response({'success': True, 'prescription': engine.payload(_mine(request, pk))})

    def delete(self, request, pk):
        rx = _mine(request, pk)
        rx.file.delete(save=False)
        rx.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class PrescriptionRetryView(APIView):
    """POST /api/prescriptions/<id>/retry/   read again after FAILED / DISABLED."""
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        rx = _mine(request, pk)
        if rx.status not in (Prescription.FAILED, Prescription.DISABLED):
            return Response({'success': False, 'code': 'not_retryable',
                             'message': 'Only a failed reading can be retried.'}, status=409)
        rx.attempts = 0
        engine.schedule(rx)
        rx.refresh_from_db()
        return Response({'success': True, 'prescription': engine.payload(rx)}, status=202)


class PrescriptionConfirmView(APIView):
    """
    POST /api/prescriptions/<id>/confirm/
         {}                                              accept the preselected tests
         {"selections": [{"item_id": 1, "test_id": 7}]}  the tests the patient ticked
    -> {test_ids, tests}: add these to the cart, then use /api/bookings/lab-plan/ as usual.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        rx = _mine(request, pk)
        try:
            tests = engine.confirm(rx, request.data.get('selections'))
        except engine.PrescriptionError as exc:
            return _err(exc)
        return Response({
            'success': True, 'prescription_id': rx.id,
            'test_ids': [t.id for t in tests], 'tests': [engine.test_brief(t) for t in tests],
        })


class PrescriptionMedicinesView(APIView):
    """
    POST /api/prescriptions/<id>/medicines/  {"medicine_ids": [3, 4]}
    -> the patient's new Medication rows ("My medicines"); adding the same one twice is a no-op.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        from medications.views import payload as medication_payload
        rx = _mine(request, pk)
        try:
            meds = engine.add_medicines(rx, request.data.get('medicine_ids'))
        except engine.PrescriptionError as exc:
            return _err(exc)
        return Response({'success': True, 'medications': [medication_payload(m) for m in meds],
                         'prescription': engine.payload(_mine(request, pk))})


class PrescriptionFileView(APIView):
    """GET /api/prescriptions/<id>/file/   the original upload."""
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        return _file_response(_mine(request, pk))


# ─────────────────────────────── admin review ───────────────────────────────

def _admin_rx(pk):
    return get_object_or_404(Prescription.objects.select_related('user').prefetch_related('items', 'medicines'), pk=pk)


class AdminPrescriptionListView(APIView):
    """GET /api/admin/prescriptions/?status=NEEDS_REVIEW (default) | FAILED | ... | ALL"""
    permission_classes = [IsAdmin]

    def get(self, request):
        st = (request.query_params.get('status') or Prescription.NEEDS_REVIEW).upper()
        qs = Prescription.objects.select_related('user').prefetch_related('items', 'medicines')
        if st != 'ALL':
            qs = qs.filter(status=st)
        qs = qs.order_by('created_at' if st == Prescription.NEEDS_REVIEW else '-created_at')[:100]
        return Response({'success': True, 'prescriptions': [engine.payload(rx, audience='ADMIN') for rx in qs]})


class AdminPrescriptionDetailView(APIView):
    """GET /api/admin/prescriptions/<id>/"""
    permission_classes = [IsAdmin]

    def get(self, request, pk):
        return Response({'success': True, 'prescription': engine.payload(_admin_rx(pk), audience='ADMIN')})


class AdminPrescriptionItemView(APIView):
    """
    PATCH /api/admin/prescriptions/<id>/items/<item_id>/  {"test_id": 7 | null, "remember": true}
          remember=true saves the spelling as a TestAlias so future prescriptions match by themselves.
    """
    permission_classes = [IsAdmin]

    def patch(self, request, pk, item_id):
        item = get_object_or_404(PrescriptionItem, pk=item_id, prescription_id=pk)
        if 'test_id' not in request.data:
            return Response({'success': False, 'code': 'test_id_required', 'message': 'Send test_id (or null).'}, status=400)
        raw = request.data.get('test_id')
        try:
            test_id = None if raw in (None, '') else int(raw)
        except (TypeError, ValueError):
            return Response({'success': False, 'code': 'invalid', 'message': 'test_id must be a number.'}, status=400)
        try:
            engine.admin_set_item(item, test_id, remember=request.data.get('remember') in TRUE, admin=request.user)
        except engine.PrescriptionError as exc:
            return _err(exc)
        return Response({'success': True, 'prescription': engine.payload(_admin_rx(pk), audience='ADMIN')})


class AdminPrescriptionReviewedView(APIView):
    """POST /api/admin/prescriptions/<id>/reviewed/   done checking: NEEDS_REVIEW -> READY."""
    permission_classes = [IsAdmin]

    def post(self, request, pk):
        rx = engine.mark_reviewed(_admin_rx(pk), request.user)
        return Response({'success': True, 'prescription': engine.payload(rx, audience='ADMIN')})


class AdminPrescriptionFileView(APIView):
    """GET /api/admin/prescriptions/<id>/file/"""
    permission_classes = [IsAdmin]

    def get(self, request, pk):
        return _file_response(_admin_rx(pk))
