"""
Doctor consultations API.

Website (public)      /api/doctors/...
Patient (logged in)   /api/doctor-appointments/...
Doctor portal         /api/doctor/...
Admin portal          /api/admin/doctors/..., /api/admin/specializations/..., /api/admin/doctor-appointments/...
"""
import datetime as dt
import math
import re

from django.db import transaction
from django.db.models import Count, Q, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny, BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.serializers import UserSerializer
from accounts.services import get_tokens_for_user
from diagnostics.views import IsCatalogueAdmin
from partners.cities import filter_by_city, tidy_city
from partners.models import business_today

from . import services
from .models import (
    Doctor,
    DoctorAppointment,
    DoctorAvailability,
    DoctorTimeOff,
    Specialization,
)
from .scheduling import SlotEngine, group_by_day_part
from .serializers import (
    AppointmentSerializer,
    AvailabilityWindowSerializer,
    BookAppointmentSerializer,
    DoctorAdminSerializer,
    DoctorAppointmentSerializer,
    DoctorCardSerializer,
    DoctorDetailSerializer,
    DoctorSelfSerializer,
    RescheduleSerializer,
    SpecializationSerializer,
    TimeOffSerializer,
    schedule_by_day,
    slot_payload,
)
from .services import AppointmentError

A = DoctorAppointment
UPLOAD_PARSERS = [JSONParser, MultiPartParser, FormParser]


# ── helpers ───────────────────────────────────────────────────────────

def ok(payload=None, http_status=status.HTTP_200_OK, **extra):
    return Response({'success': True, **(payload or {}), **extra}, status=http_status)


def fail(message, http_status=status.HTTP_400_BAD_REQUEST, **extra):
    return Response({'success': False, 'message': message, **extra}, status=http_status)


def first_error(errors):
    if isinstance(errors, dict):
        for k, v in errors.items():
            m = first_error(v)
            if m:
                return m if k in ('non_field_errors', 'detail') else f"{k}: {m}"
    elif isinstance(errors, (list, tuple)):
        for v in errors:
            m = first_error(v)
            if m:
                return m
    elif errors:
        return str(errors)
    return ''


def invalid(serializer):
    return fail(first_error(serializer.errors) or 'Invalid data.', errors=serializer.errors)


def from_error(e: AppointmentError):
    return fail(e.message, e.status, code=e.code)


def parse_date(value, default=None):
    if not value:
        return default
    try:
        return dt.date.fromisoformat(str(value))
    except ValueError:
        return None


def truthy(v):
    return str(v).strip().lower() in ('1', 'true', 'yes', 'on')


def paginate(request, items, default_size=20, max_size=100):
    try:
        page = max(1, int(request.query_params.get('page', 1)))
        size = min(max_size, max(1, int(request.query_params.get('page_size', default_size))))
    except ValueError:
        page, size = 1, default_size
    total = len(items) if isinstance(items, list) else items.count()
    return items[(page - 1) * size: page * size], {
        'count': total, 'page': page, 'page_size': size, 'total_pages': max(1, math.ceil(total / size)),
    }


def get_doctor(user):
    if not user or not user.is_authenticated:
        return None
    return Doctor.objects.filter(user=user).first()


class IsDoctor(BasePermission):
    message = 'Doctor account required.'

    def has_permission(self, request, view):
        doctor = get_doctor(request.user)
        if doctor is None:
            return False
        if doctor.status == Doctor.STATUS_SUSPENDED:
            self.message = 'Your doctor account is suspended. Please contact support.'
            return False
        request.doctor = doctor
        return True


class IsAdmin(IsCatalogueAdmin):
    message = 'Only admins can manage doctors.'


def resolve_public_doctor(ref):
    qs = Doctor.objects.filter(status=Doctor.STATUS_ACTIVE).prefetch_related('specializations')
    return qs.filter(pk=int(ref)).first() if str(ref).isdigit() else qs.filter(slug=ref).first()


# ═════════════════════════════════════════════════════════════════════
# Website (public)
# ═════════════════════════════════════════════════════════════════════

class SpecializationListView(APIView):
    """GET /api/doctors/specializations/ — active specialities with live doctor counts."""
    permission_classes = [AllowAny]

    def get(self, request):
        qs = Specialization.objects.filter(is_active=True).annotate(
            doctor_count=Count('doctors', filter=Q(doctors__status=Doctor.STATUS_ACTIVE), distinct=True)
        )
        if not truthy(request.query_params.get('include_empty', 'false')):
            qs = qs.filter(doctor_count__gt=0)
        data = SpecializationSerializer(qs, many=True).data
        return ok({'count': len(data), 'specializations': data})


class DoctorListView(APIView):
    """
    GET /api/doctors/
      search          name, speciality, clinic, qualification
      specialization  slug or id (comma separated for several)
      city            alias-aware (bangalore == bengaluru)
      mode            VIDEO | CLINIC
      gender          MALE | FEMALE
      language        e.g. Telugu
      available       today | tomorrow | YYYY-MM-DD  (only doctors with a free slot that day)
      sort            relevance (default) | experience | fee_low | fee_high | next_available
      page, page_size
    """
    permission_classes = [AllowAny]
    LOOKAHEAD_DAYS = 14

    def get(self, request):
        p = request.query_params
        qs = Doctor.objects.filter(status=Doctor.STATUS_ACTIVE).prefetch_related('specializations')

        if search := (p.get('search') or p.get('q') or '').strip():
            term = re.sub(r'^dr\.?\s+', '', search, flags=re.I) or search
            qs = qs.filter(
                Q(full_name__icontains=term) | Q(specializations__name__icontains=search)
                | Q(clinic_name__icontains=search) | Q(qualifications__icontains=search)
            )
        if spec := (p.get('specialization') or p.get('speciality') or '').strip():
            parts = [s.strip() for s in spec.split(',') if s.strip()]
            ids = [int(s) for s in parts if s.isdigit()]
            slugs = [s.lower() for s in parts if not s.isdigit()]
            qs = qs.filter(Q(specializations__id__in=ids) | Q(specializations__slug__in=slugs))
        if city := tidy_city(p.get('city')):
            qs = filter_by_city(qs, city)
        mode = (p.get('mode') or '').upper()
        if mode == 'VIDEO':
            qs = qs.filter(offers_video=True)
        elif mode == 'CLINIC':
            qs = qs.filter(offers_clinic=True)
        else:
            mode = None
        if gender := (p.get('gender') or '').upper():
            qs = qs.filter(gender=gender)
        qs = qs.distinct()

        doctors = list(qs)
        if lang := (p.get('language') or '').strip().lower():
            doctors = [d for d in doctors if any(lang == str(l).lower() for l in (d.languages or []))]

        # Availability: one engine per doctor over the lookahead window.
        today = business_today()
        target = None
        if av := (p.get('available') or '').strip().lower():
            target = {'today': today, 'tomorrow': today + dt.timedelta(days=1)}.get(av) or parse_date(av)
            if target is None:
                return fail("available must be today, tomorrow or YYYY-MM-DD.")
        end = max(target or today, today + dt.timedelta(days=self.LOOKAHEAD_DAYS))
        next_available = {}
        if doctors:
            for d in doctors:
                engine = SlotEngine(d, today, end)
                if target is not None:
                    free = engine.available(target, mode)
                    if free:
                        next_available[d.pk] = (target, free[0])
                    continue
                nxt = engine.next_available(mode)
                if nxt:
                    next_available[d.pk] = nxt
            if target is not None:
                doctors = [d for d in doctors if d.pk in next_available]

        fee = (lambda d: d.video_fee) if mode == 'VIDEO' else (lambda d: d.clinic_fee if d.offers_clinic else d.video_fee)
        far = (dt.date.max, dt.time.max)
        nxt_key = lambda d: (next_available[d.pk][0], next_available[d.pk][1]['start_time']) if d.pk in next_available else far
        sort = (p.get('sort') or 'relevance').lower()
        if sort == 'experience':
            doctors.sort(key=lambda d: (-d.experience_years, d.full_name))
        elif sort == 'fee_low':
            doctors.sort(key=lambda d: (fee(d), d.full_name))
        elif sort == 'fee_high':
            doctors.sort(key=lambda d: (-fee(d), d.full_name))
        elif sort == 'next_available':
            doctors.sort(key=lambda d: (nxt_key(d), d.full_name))
        else:  # featured first, then those free soonest, then experience
            doctors.sort(key=lambda d: (not d.is_featured, d.pk not in next_available, nxt_key(d)[0], -d.experience_years))

        page, meta = paginate(request, doctors)
        ctx = {'request': request, 'next_available': next_available}
        data = DoctorCardSerializer(page, many=True, context=ctx).data
        return ok({**meta, 'doctors': data, 'results': data})


class DoctorDetailView(APIView):
    """GET /api/doctors/<id or slug>/"""
    permission_classes = [AllowAny]

    def get(self, request, ref):
        doctor = resolve_public_doctor(ref)
        if not doctor:
            return fail("Doctor not found.", status.HTTP_404_NOT_FOUND)
        nxt = SlotEngine(doctor, business_today(), business_today() + dt.timedelta(days=14)).next_available()
        ctx = {'request': request, 'next_available': {doctor.pk: nxt} if nxt else {}}
        return ok({'doctor': DoctorDetailSerializer(doctor, context=ctx).data})


class DoctorSlotsView(APIView):
    """
    GET /api/doctors/<id or slug>/slots/?date=YYYY-MM-DD&days=7&mode=VIDEO

    One call fills the whole booking screen:
      calendar  next `days` days with free-slot counts (for the date strip)
      date      the requested date, or the first day with free slots
      slots     free slots on that date, plus the same grouped by morning / afternoon / evening
    """
    permission_classes = [AllowAny]

    def get(self, request, ref):
        doctor = resolve_public_doctor(ref)
        if not doctor:
            return fail("Doctor not found.", status.HTTP_404_NOT_FOUND)
        p = request.query_params
        mode = (p.get('mode') or '').upper() or None
        if mode and mode not in doctor.offered_modes():
            return fail(f"{doctor.display_name} doesn't offer {mode.lower()} consultations.")
        try:
            days = min(max(int(p.get('days', 7)), 1), 31)
        except ValueError:
            days = 7

        today = business_today()
        requested = parse_date(p.get('date'))
        if p.get('date') and requested is None:
            return fail("date must be YYYY-MM-DD.")
        start = today
        if requested and requested > today + dt.timedelta(days=days - 1):
            start = requested
        end = start + dt.timedelta(days=days - 1)
        engine = SlotEngine(doctor, start, max(end, requested or end))
        calendar = engine.calendar(mode)

        day = requested
        if day is None:
            day = next((dt.date.fromisoformat(c['date']) for c in calendar if c['is_available']), today)
        slots = engine.available(day, mode)
        payload = [slot_payload(s) for s in slots]
        grouped = {k: [slot_payload(s) for s in v] for k, v in group_by_day_part(slots).items()}
        return ok({
            'doctor': {'id': doctor.id, 'slug': doctor.slug, 'name': doctor.display_name,
                       'modes': doctor.offered_modes(),
                       'fees': {'VIDEO': float(doctor.video_fee), 'CLINIC': float(doctor.clinic_fee)},
                       'duration_minutes': doctor.slot_duration_minutes},
            'date': day.isoformat(),
            'booking_window_days': doctor.booking_window_days,
            'calendar': calendar,
            'count': len(payload),
            'slots': payload,
            'slots_by_day_part': grouped,
        })


# ═════════════════════════════════════════════════════════════════════
# Patient
# ═════════════════════════════════════════════════════════════════════

def _patient_appts(user):
    return A.objects.filter(patient=user).select_related('doctor', 'patient').prefetch_related('doctor__specializations', 'shared_bookings__items')


class PatientAppointmentListCreateView(APIView):
    """
    GET  /api/doctor-appointments/?scope=upcoming|past|all
    POST /api/doctor-appointments/  {doctor_id, date, start_time, mode, family_member_id?, reason?,
                                      booking_ids?, share_health_card?}
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        qs = _patient_appts(request.user)
        scope = (request.query_params.get('scope') or 'all').lower()
        today = business_today()
        if scope == 'upcoming':
            qs = qs.filter(status=A.STATUS_BOOKED, date__gte=today).order_by('date', 'start_time')
        elif scope == 'past':
            qs = qs.filter(Q(date__lt=today) | ~Q(status=A.STATUS_BOOKED)).order_by('-date', '-start_time')
        else:
            qs = qs.order_by('-date', '-start_time')
        page, meta = paginate(request, qs)
        data = AppointmentSerializer(page, many=True, context={'request': request}).data
        return ok({**meta, 'appointments': data})

    def post(self, request):
        s = BookAppointmentSerializer(data=request.data)
        if not s.is_valid():
            return invalid(s)
        try:
            appt = services.book_appointment(request.user, **s.validated_data)
        except AppointmentError as e:
            return from_error(e)
        return ok({
            'message': f"Appointment booked with {appt.doctor.display_name}.",
            'appointment': AppointmentSerializer(appt, context={'request': request}).data,
        }, status.HTTP_201_CREATED)


class PatientAppointmentDetailView(APIView):
    """GET /api/doctor-appointments/<pk>/"""
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        appt = get_object_or_404(_patient_appts(request.user), pk=pk)
        return ok({'appointment': AppointmentSerializer(appt, context={'request': request}).data})


class PatientAppointmentCancelView(APIView):
    """POST /api/doctor-appointments/<pk>/cancel/  {reason?}"""
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        appt = get_object_or_404(A, pk=pk, patient=request.user)
        try:
            appt = services.cancel_appointment(appt, by='PATIENT', reason=request.data.get('reason', ''))
        except AppointmentError as e:
            return from_error(e)
        return ok({'message': 'Appointment cancelled.',
                   'appointment': AppointmentSerializer(appt, context={'request': request}).data})


class PatientHealthCardShareView(APIView):
    """POST /api/doctor-appointments/<pk>/health-card/  {share: true|false}"""
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        appt = get_object_or_404(_patient_appts(request.user), pk=pk)
        share = request.data.get('share')
        if not isinstance(share, bool):
            return fail("share must be true or false.")
        try:
            appt = services.set_health_card_sharing(appt, share)
        except AppointmentError as e:
            return from_error(e)
        return ok({'message': 'Health card shared with your doctor.' if share else 'Health card is no longer shared.',
                   'appointment': AppointmentSerializer(appt, context={'request': request}).data})


class PatientAppointmentRescheduleView(APIView):
    """POST /api/doctor-appointments/<pk>/reschedule/  {date, start_time, mode?}"""
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        appt = get_object_or_404(A, pk=pk, patient=request.user)
        s = RescheduleSerializer(data=request.data)
        if not s.is_valid():
            return invalid(s)
        try:
            appt = services.reschedule_appointment(appt, by='PATIENT', **s.validated_data)
        except AppointmentError as e:
            return from_error(e)
        return ok({'message': 'Appointment rescheduled.',
                   'appointment': AppointmentSerializer(appt, context={'request': request}).data})


# ═════════════════════════════════════════════════════════════════════
# Doctor portal
# ═════════════════════════════════════════════════════════════════════

class DoctorLoginView(APIView):
    """POST /api/doctor/login/  {phone_number | email | username, password}"""
    permission_classes = [AllowAny]

    def post(self, request):
        d = request.data
        ident = d.get('email') or d.get('phone_number') or d.get('mobile') or d.get('phone') or d.get('username')
        password = str(d.get('password') or '')
        if not ident or not password:
            return fail("Mobile number / email and password are required.")
        user = services.find_user_by_login(ident)
        if not user or not user.check_password(password):
            return fail("Invalid mobile number / email or password.", status.HTTP_401_UNAUTHORIZED)
        doctor = get_doctor(user)
        if not doctor:
            return fail("No doctor profile is linked to this account.", status.HTTP_403_FORBIDDEN)
        if not user.is_active:
            return fail("This account has been deactivated.", status.HTTP_403_FORBIDDEN)
        if doctor.status == Doctor.STATUS_SUSPENDED:
            return fail("Your doctor account is suspended. Please contact support.", status.HTTP_403_FORBIDDEN)

        user.last_login = timezone.now()
        user.save(update_fields=['last_login'])
        tokens = get_tokens_for_user(user) or {}
        return ok({
            'message': f"Welcome, {doctor.display_name}.",
            'doctor': DoctorSelfSerializer(doctor, context={'request': request}).data,
            'is_live': doctor.status == Doctor.STATUS_ACTIVE,
            'user': UserSerializer(user).data,
            'tokens': tokens,
            'access': tokens.get('access'),
            'refresh': tokens.get('refresh'),
        })


class DoctorMeView(APIView):
    """GET / PATCH /api/doctor/me/ — own profile & consultation settings (photo via multipart)."""
    permission_classes = [IsDoctor]
    parser_classes = UPLOAD_PARSERS

    def get(self, request):
        return ok({'doctor': DoctorSelfSerializer(request.doctor, context={'request': request}).data,
                   'is_live': request.doctor.status == Doctor.STATUS_ACTIVE})

    def patch(self, request):
        s = DoctorSelfSerializer(request.doctor, data=_plain(request.data), partial=True, context={'request': request})
        if not s.is_valid():
            return invalid(s)
        s.save()
        return ok({'message': 'Profile updated.', 'doctor': s.data})


class DoctorChangePasswordView(APIView):
    """POST /api/doctor/change-password/  {old_password, new_password}"""
    permission_classes = [IsDoctor]

    def post(self, request):
        from django.contrib.auth.password_validation import validate_password
        from django.core.exceptions import ValidationError

        old, new = request.data.get('old_password') or '', request.data.get('new_password') or ''
        if not request.user.check_password(old):
            return fail("Current password is incorrect.")
        try:
            validate_password(new, request.user)
        except ValidationError as e:
            return fail(' '.join(e.messages))
        request.user.set_password(new)
        request.user.save(update_fields=['password'])
        tokens = get_tokens_for_user(request.user) or {}
        return ok({'message': 'Password changed.', 'tokens': tokens})


def _schedule_get(doctor):
    windows = DoctorAvailability.objects.filter(doctor=doctor, is_active=True)
    return {
        'slot_duration_minutes': doctor.slot_duration_minutes,
        'buffer_minutes': doctor.buffer_minutes,
        'days': schedule_by_day(windows),
    }


def _schedule_put(request, doctor):
    """
    PUT body: {"windows": [{"weekday": "MON", "start_time": "09:00", "end_time": "13:00", "mode": "BOTH"}, ...]}
    Replaces the whole week. Send [] to clear it.
    """
    raw = request.data.get('windows', request.data.get('schedule')) if hasattr(request.data, 'get') else request.data
    if raw is None or not isinstance(raw, list):
        return fail('Send {"windows": [...]} with the full weekly schedule.')
    s = AvailabilityWindowSerializer(data=raw, many=True)
    if not s.is_valid():
        errs = [(i, e) for i, e in enumerate(s.errors) if e]
        i, e = errs[0]
        return fail(f"Window #{i + 1}: {first_error(e)}", errors=s.errors)
    try:
        outside = services.replace_schedule(doctor, s.validated_data)
    except AppointmentError as e:
        return from_error(e)
    msg = 'Weekly schedule saved.'
    if outside:
        msg += f" {len(outside)} booked appointment(s) now fall outside your hours; they are kept, reschedule or cancel them if needed."
    return ok({
        'message': msg,
        **_schedule_get(doctor),
        'appointments_outside_schedule': DoctorAppointmentSerializer(outside, many=True).data,
    })


class DoctorScheduleView(APIView):
    """GET / PUT /api/doctor/schedule/ — weekly working hours."""
    permission_classes = [IsDoctor]

    def get(self, request):
        return ok(_schedule_get(request.doctor))

    def put(self, request):
        return _schedule_put(request, request.doctor)

    post = put


class DoctorTimeOffListCreateView(APIView):
    """
    GET  /api/doctor/time-off/              upcoming time off
    POST /api/doctor/time-off/  {start_date, end_date?, start_time?, end_time?, reason?, cancel_conflicting?}
         Fails with 409 + the clashing appointments unless cancel_conflicting=true.
    """
    permission_classes = [IsDoctor]

    def get(self, request):
        qs = DoctorTimeOff.objects.filter(doctor=request.doctor, end_date__gte=business_today())
        return ok({'time_off': TimeOffSerializer(qs, many=True).data})

    def post(self, request):
        s = TimeOffSerializer(data=request.data)
        if not s.is_valid():
            return invalid(s)
        v = s.validated_data
        try:
            off, cancelled = services.add_time_off(
                request.doctor, start_date=v['start_date'], end_date=v['end_date'],
                start_time=v.get('start_time'), end_time=v.get('end_time'), reason=v.get('reason', ''),
                cancel_conflicting=truthy(request.data.get('cancel_conflicting', False)),
            )
        except AppointmentError as e:
            conflicts = services.time_off_conflicts(request.doctor, v['start_date'], v['end_date'],
                                                    v.get('start_time'), v.get('end_time'))
            return fail(e.message, e.status, code=e.code,
                        conflicts=DoctorAppointmentSerializer(conflicts, many=True).data)
        msg = 'Time off added.'
        if cancelled:
            msg += f" {len(cancelled)} appointment(s) cancelled and patients notified."
        return ok({'message': msg, 'time_off': TimeOffSerializer(off).data,
                   'cancelled_appointments': [a.reference for a in cancelled]}, status.HTTP_201_CREATED)


class DoctorTimeOffDeleteView(APIView):
    """DELETE /api/doctor/time-off/<pk>/"""
    permission_classes = [IsDoctor]

    def delete(self, request, pk):
        off = get_object_or_404(DoctorTimeOff, pk=pk, doctor=request.doctor)
        off.delete()
        return ok({'message': 'Time off removed. Those slots are bookable again.'})


class DoctorSlotPreviewView(APIView):
    """
    GET /api/doctor/slots/?date=YYYY-MM-DD&days=1
    The doctor's own day view: every slot with status AVAILABLE / BOOKED / BLOCKED / PAST.
    """
    permission_classes = [IsDoctor]

    def get(self, request):
        start = parse_date(request.query_params.get('date'), business_today())
        if start is None:
            return fail("date must be YYYY-MM-DD.")
        try:
            days = min(max(int(request.query_params.get('days', 1)), 1), 14)
        except ValueError:
            days = 1
        engine = SlotEngine(request.doctor, start, start + dt.timedelta(days=days - 1))
        out = []
        for day in engine.days():
            slots = [slot_payload(s, include_appointment=True) for s in engine.slots_for(day)]
            counts = {}
            for s in slots:
                counts[s['status']] = counts.get(s['status'], 0) + 1
            out.append({'date': day.isoformat(), 'counts': counts, 'slots': slots})
        return ok({'days': out})


def _doctor_appts(doctor):
    return A.objects.filter(doctor=doctor).select_related('doctor', 'patient')


class DoctorAppointmentListView(APIView):
    """
    GET /api/doctor/appointments/
      scope   today (default) | upcoming | past | all
      date    YYYY-MM-DD (overrides scope)
      status  BOOKED | COMPLETED | CANCELLED | NO_SHOW
      search  patient name / phone / reference
    """
    permission_classes = [IsDoctor]

    def get(self, request):
        p = request.query_params
        qs = _doctor_appts(request.doctor)
        today = business_today()
        if p.get('date'):
            day = parse_date(p.get('date'))
            if day is None:
                return fail("date must be YYYY-MM-DD.")
            qs = qs.filter(date=day).order_by('start_time')
        else:
            scope = (p.get('scope') or 'today').lower()
            if scope == 'today':
                qs = qs.filter(date=today).order_by('start_time')
            elif scope == 'upcoming':
                qs = qs.filter(date__gte=today, status=A.STATUS_BOOKED).order_by('date', 'start_time')
            elif scope == 'past':
                qs = qs.filter(Q(date__lt=today) | ~Q(status=A.STATUS_BOOKED)).order_by('-date', '-start_time')
            else:
                qs = qs.order_by('-date', '-start_time')
        if st := (p.get('status') or '').upper():
            qs = qs.filter(status=st)
        if q := (p.get('search') or '').strip():
            qs = qs.filter(Q(patient_name__icontains=q) | Q(patient_phone__icontains=q) | Q(reference__iexact=q))
        page, meta = paginate(request, qs, default_size=50)
        return ok({**meta, 'appointments': DoctorAppointmentSerializer(page, many=True).data})


class DoctorAppointmentDetailView(APIView):
    """
    GET   /api/doctor/appointments/<pk>/
    PATCH /api/doctor/appointments/<pk>/  {doctor_notes?, meeting_link?, payment_status?}
    """
    permission_classes = [IsDoctor]

    def get(self, request, pk):
        appt = get_object_or_404(_doctor_appts(request.doctor), pk=pk)
        history = _doctor_appts(request.doctor).filter(patient=appt.patient, family_member=appt.family_member) \
            .exclude(pk=appt.pk).order_by('-date')[:10]
        return ok({'appointment': DoctorAppointmentSerializer(appt).data,
                   'previous_visits': DoctorAppointmentSerializer(history, many=True).data})

    def patch(self, request, pk):
        appt = get_object_or_404(_doctor_appts(request.doctor), pk=pk)
        s = DoctorAppointmentSerializer(appt, data=request.data, partial=True)
        if not s.is_valid():
            return invalid(s)
        s.save()
        return ok({'message': 'Appointment updated.', 'appointment': s.data})


class DoctorAppointmentActionView(APIView):
    """
    POST /api/doctor/appointments/<pk>/action/
      {"action": "complete", "notes"?, "payment_status"?}
      {"action": "no_show"}
      {"action": "cancel", "reason"}
      {"action": "reschedule", "date", "start_time", "mode"?}
    """
    permission_classes = [IsDoctor]

    def post(self, request, pk):
        appt = get_object_or_404(_doctor_appts(request.doctor), pk=pk)
        return _appointment_action(request, appt, by='DOCTOR')


def _appointment_action(request, appt, by):
    d = request.data
    action = (d.get('action') or d.get('status') or '').lower()
    try:
        if action in ('complete', 'completed'):
            appt = services.set_outcome(appt, status=A.STATUS_COMPLETED, notes=d.get('notes'),
                                        payment_status=d.get('payment_status'))
            msg = 'Marked as completed.'
        elif action in ('no_show', 'noshow'):
            appt = services.set_outcome(appt, status=A.STATUS_NO_SHOW, notes=d.get('notes'))
            msg = 'Marked as no-show.'
        elif action in ('cancel', 'cancelled'):
            if not (d.get('reason') or '').strip():
                return fail("Please give a reason; the patient will see it.")
            appt = services.cancel_appointment(appt, by=by, reason=d.get('reason'))
            msg = 'Appointment cancelled and patient notified.'
        elif action == 'reschedule':
            s = RescheduleSerializer(data=d)
            if not s.is_valid():
                return invalid(s)
            appt = services.reschedule_appointment(appt, by=by, **s.validated_data)
            msg = 'Appointment rescheduled and patient notified.'
        else:
            return fail("action must be complete, no_show, cancel or reschedule.")
    except AppointmentError as e:
        return from_error(e)
    return ok({'message': msg, 'appointment': DoctorAppointmentSerializer(appt).data})


class DoctorDashboardView(APIView):
    """GET /api/doctor/dashboard/ — today at a glance + this month."""
    permission_classes = [IsDoctor]

    def get(self, request):
        doctor = request.doctor
        today = business_today()
        month_start = today.replace(day=1)
        qs = A.objects.filter(doctor=doctor)
        todays = qs.filter(date=today)
        by_status = dict(todays.values('status').annotate(n=Count('id')).values_list('status', 'n'))
        month = qs.filter(date__gte=month_start, date__lte=today)
        month_done = month.filter(status=A.STATUS_COMPLETED)
        now = timezone.now()
        upcoming = [a for a in qs.filter(status=A.STATUS_BOOKED, date__gte=today).order_by('date', 'start_time')[:20]
                    if a.ends_at > now]
        free_today = len(SlotEngine(doctor, today).available(today)) if doctor.is_bookable else 0
        return ok({
            'doctor': {'id': doctor.id, 'name': doctor.display_name, 'status': doctor.status,
                       'is_live': doctor.status == Doctor.STATUS_ACTIVE,
                       'has_schedule': DoctorAvailability.objects.filter(doctor=doctor, is_active=True).exists()},
            'today': {
                'date': today.isoformat(),
                'total': sum(v for k, v in by_status.items() if k != A.STATUS_CANCELLED),
                'remaining': by_status.get(A.STATUS_BOOKED, 0),
                'completed': by_status.get(A.STATUS_COMPLETED, 0),
                'no_show': by_status.get(A.STATUS_NO_SHOW, 0),
                'cancelled': by_status.get(A.STATUS_CANCELLED, 0),
                'free_slots_left': free_today,
            },
            'next_appointment': DoctorAppointmentSerializer(upcoming[0]).data if upcoming else None,
            'upcoming_count': qs.filter(status=A.STATUS_BOOKED, date__gte=today).count(),
            'this_month': {
                'completed': month_done.count(),
                'no_show': month.filter(status=A.STATUS_NO_SHOW).count(),
                'cancelled': month.filter(status=A.STATUS_CANCELLED).count(),
                'earnings': float(month_done.aggregate(s=Sum('fee'))['s'] or 0),
                'unique_patients': month_done.values('patient', 'family_member').distinct().count(),
            },
        })


# ═════════════════════════════════════════════════════════════════════
# Admin portal
# ═════════════════════════════════════════════════════════════════════

def _admin_stats(doctor_ids):
    today = business_today()
    rows = A.objects.filter(doctor_id__in=doctor_ids).values('doctor_id').annotate(
        total=Count('id'),
        upcoming=Count('id', filter=Q(status=A.STATUS_BOOKED, date__gte=today)),
        completed=Count('id', filter=Q(status=A.STATUS_COMPLETED)),
        revenue=Sum('fee', filter=Q(status=A.STATUS_COMPLETED)),
    )
    has_schedule = set(DoctorAvailability.objects.filter(doctor_id__in=doctor_ids, is_active=True)
                       .values_list('doctor_id', flat=True))
    out = {i: {'total': 0, 'upcoming': 0, 'completed': 0, 'revenue': 0.0, 'has_schedule': i in has_schedule}
           for i in doctor_ids}
    for r in rows:
        out[r['doctor_id']].update(total=r['total'], upcoming=r['upcoming'], completed=r['completed'],
                                   revenue=float(r['revenue'] or 0))
    return out


def _admin_doctor_payload(request, doctor):
    return DoctorAdminSerializer(doctor, context={'request': request, 'stats': _admin_stats([doctor.pk])}).data


class AdminDoctorListCreateView(APIView):
    """
    GET  /api/admin/doctors/?search=&status=&specialization=&city=&page=
    POST /api/admin/doctors/  (JSON or multipart with photo)
         {full_name, registration_number, phone, email?, specialization_ids: [..], qualifications,
          experience_years, languages, bio, clinic_name, clinic_address, city, pincode,
          offers_video, offers_clinic, video_fee, clinic_fee, slot_duration_minutes, status?,
          password?   (blank = auto-generate; returned once in the response),
          windows?    (optional weekly schedule, same shape as the schedule endpoint)}
    """
    permission_classes = [IsAdmin]
    parser_classes = UPLOAD_PARSERS

    def get(self, request):
        p = request.query_params
        qs = Doctor.objects.select_related('user').prefetch_related('specializations').order_by('-created_at')
        if st := (p.get('status') or '').upper():
            qs = qs.filter(status=st)
        if spec := (p.get('specialization') or '').strip():
            qs = qs.filter(specializations__id=int(spec)) if spec.isdigit() else qs.filter(specializations__slug=spec)
        if city := tidy_city(p.get('city')):
            qs = filter_by_city(qs, city)
        if q := (p.get('search') or '').strip():
            qs = qs.filter(Q(full_name__icontains=q) | Q(registration_number__icontains=q) | Q(phone__icontains=q)
                           | Q(email__icontains=q) | Q(clinic_name__icontains=q))
        qs = qs.distinct()
        counts = dict(Doctor.objects.values('status').annotate(n=Count('id')).values_list('status', 'n'))
        page, meta = paginate(request, qs)
        page = list(page)
        ctx = {'request': request, 'stats': _admin_stats([d.pk for d in page])}
        data = DoctorAdminSerializer(page, many=True, context=ctx).data
        return ok({**meta, 'summary': {
            'total': sum(counts.values()), 'active': counts.get('ACTIVE', 0),
            'pending': counts.get('PENDING', 0), 'suspended': counts.get('SUSPENDED', 0),
            'appointments_today': A.objects.filter(date=business_today(), status__in=[A.STATUS_BOOKED, A.STATUS_COMPLETED]).count(),
        }, 'doctors': data, 'results': data})

    def post(self, request):

        data = _plain(request.data)
        password = (data.pop('password', '') or '').strip() or None
        windows = data.pop('windows', None)
        data.setdefault('status', Doctor.STATUS_ACTIVE)
        if not data.get('phone'):
            return fail("phone: The doctor's mobile number is required (it is their login).",
                        errors={'phone': ['This field is required.']})
        s = DoctorAdminSerializer(data=data, context={'request': request})
        if not s.is_valid():
            return invalid(s)
        win = None
        if windows:
            ws = AvailabilityWindowSerializer(data=windows, many=True)
            if not ws.is_valid():
                return fail("Weekly schedule: " + first_error([e for e in ws.errors if e]), errors={'windows': ws.errors})
            win = ws.validated_data
        try:
            with transaction.atomic():
                doctor = s.save()
                _, new_pw = services.provision_doctor_login(doctor, password)
                if win:
                    services.replace_schedule(doctor, win)
        except AppointmentError as e:
            return from_error(e)
        return ok({
            'message': f"{doctor.display_name} added." + ('' if win else ' Next: set their weekly schedule.'),
            'doctor': _admin_doctor_payload(request, doctor),
            'login': {'username': doctor.user.phone_number, 'password': new_pw,
                      'note': 'Share these with the doctor. The password is shown only once.' if new_pw
                      else 'Doctor already had an account; they log in with their existing password.'},
        }, status.HTTP_201_CREATED)


def _plain(data):
    """QueryDict (multipart) or dict -> plain dict, keeping lists for list fields."""
    import json

    if not hasattr(data, 'getlist'):
        return dict(data)
    out = {}
    for k in data.keys():
        vals = data.getlist(k)
        if k in ('windows', 'languages', 'specialization_ids') and len(vals) == 1 and str(vals[0]).strip().startswith('['):
            try:
                out[k] = json.loads(vals[0])
                continue
            except ValueError:
                pass
        if k in ('specialization_ids', 'languages'):
            out[k] = [v.strip() for x in vals for v in str(x).split(',') if v.strip()]
        else:
            out[k] = vals[-1] if vals else None
    return out


class AdminDoctorDetailView(APIView):
    """
    GET    /api/admin/doctors/<pk>/
    PATCH  /api/admin/doctors/<pk>/   any profile field, status, is_featured, specialization_ids, photo
    DELETE /api/admin/doctors/<pk>/   only if they never had appointments (otherwise suspend)
    """
    permission_classes = [IsAdmin]
    parser_classes = UPLOAD_PARSERS

    def get(self, request, pk):
        doctor = get_object_or_404(Doctor.objects.select_related('user'), pk=pk)
        return ok({'doctor': _admin_doctor_payload(request, doctor), **_schedule_get(doctor),
                   'time_off': TimeOffSerializer(
                       DoctorTimeOff.objects.filter(doctor=doctor, end_date__gte=business_today()), many=True).data})

    def patch(self, request, pk):
        doctor = get_object_or_404(Doctor, pk=pk)
        data = _plain(request.data)
        data.pop('password', None)
        s = DoctorAdminSerializer(doctor, data=data, partial=True, context={'request': request})
        if not s.is_valid():
            return invalid(s)
        old_status = doctor.status
        try:
            with transaction.atomic():
                doctor = s.save()
                login_moved = 'phone' in data and services.sync_login_phone(doctor)
        except AppointmentError as e:
            return from_error(e)
        msg = 'Doctor updated.'
        if login_moved:
            msg = f"Doctor updated. Their login number is now {doctor.user.phone_number}."
        if old_status != doctor.status and doctor.status != Doctor.STATUS_ACTIVE:
            n = A.objects.filter(doctor=doctor, status=A.STATUS_BOOKED, date__gte=business_today()).count()
            msg = f"{doctor.display_name} is now hidden from the website."
            if n:
                msg += f" They still have {n} upcoming appointment(s); cancel them from the appointments list if needed."
        return ok({'message': msg, 'doctor': _admin_doctor_payload(request, doctor)})

    def delete(self, request, pk):
        doctor = get_object_or_404(Doctor, pk=pk)
        if A.objects.filter(doctor=doctor).exists():
            return fail("This doctor has appointment history. Suspend them instead of deleting.", status.HTTP_409_CONFLICT)
        user = doctor.user
        name = doctor.display_name
        doctor.delete()
        if user and user.role == 'DOCTOR':
            user.role = 'PATIENT'
            user.save(update_fields=['role'])
        return ok({'message': f"{name} deleted."})


class AdminDoctorResetPasswordView(APIView):
    """POST /api/admin/doctors/<pk>/reset-password/  {password?}  (blank = generate)"""
    permission_classes = [IsAdmin]

    def post(self, request, pk):
        doctor = get_object_or_404(Doctor, pk=pk)
        password = (request.data.get('password') or '').strip() or services.generate_password()
        if len(password) < 8:
            return fail("Password must be at least 8 characters.")
        try:
            if not doctor.user:
                services.provision_doctor_login(doctor, password)
            doctor.refresh_from_db()
            doctor.user.set_password(password)
            doctor.user.save(update_fields=['password'])
        except AppointmentError as e:
            return from_error(e)
        return ok({'message': 'Password reset. Share it with the doctor; it is shown only once.',
                   'login': {'username': doctor.user.phone_number, 'password': password}})


class AdminDoctorScheduleView(APIView):
    """GET / PUT /api/admin/doctors/<pk>/schedule/ — same body as the doctor's own schedule endpoint."""
    permission_classes = [IsAdmin]

    def get(self, request, pk):
        return ok(_schedule_get(get_object_or_404(Doctor, pk=pk)))

    def put(self, request, pk):
        return _schedule_put(request, get_object_or_404(Doctor, pk=pk))

    post = put


class AdminDoctorSlotsView(APIView):
    """GET /api/admin/doctors/<pk>/slots/?date=&days= — the doctor's day view, for support staff."""
    permission_classes = [IsAdmin]

    def get(self, request, pk):
        request.doctor = get_object_or_404(Doctor, pk=pk)
        return DoctorSlotPreviewView.get(self, request)


class AdminSpecializationListCreateView(APIView):
    """GET / POST /api/admin/specializations/"""
    permission_classes = [IsAdmin]

    def get(self, request):
        qs = Specialization.objects.annotate(doctor_count=Count('doctors', distinct=True))
        return ok({'specializations': SpecializationSerializer(qs, many=True).data})

    def post(self, request):
        s = SpecializationSerializer(data=request.data)
        if not s.is_valid():
            return invalid(s)
        s.save()
        return ok({'message': 'Specialization added.', 'specialization': s.data}, status.HTTP_201_CREATED)


class AdminSpecializationDetailView(APIView):
    """PATCH / DELETE /api/admin/specializations/<pk>/"""
    permission_classes = [IsAdmin]

    def patch(self, request, pk):
        spec = get_object_or_404(Specialization, pk=pk)
        s = SpecializationSerializer(spec, data=request.data, partial=True)
        if not s.is_valid():
            return invalid(s)
        s.save()
        return ok({'message': 'Specialization updated.', 'specialization': s.data})

    def delete(self, request, pk):
        spec = get_object_or_404(Specialization, pk=pk)
        n = spec.doctors.count()
        if n:
            return fail(f"{n} doctor(s) use this specialization. Hide it (is_active=false) instead.", status.HTTP_409_CONFLICT)
        spec.delete()
        return ok({'message': 'Specialization deleted.'})


class AdminAppointmentListView(APIView):
    """
    GET /api/admin/doctor-appointments/
      doctor, status, date, start_date, end_date, mode, search (patient / phone / reference)
    """
    permission_classes = [IsAdmin]

    def get(self, request):
        p = request.query_params
        qs = A.objects.select_related('doctor', 'patient').order_by('-date', '-start_time')
        if p.get('doctor'):
            qs = qs.filter(doctor_id=p.get('doctor'))
        if st := (p.get('status') or '').upper():
            qs = qs.filter(status=st)
        if m := (p.get('mode') or '').upper():
            qs = qs.filter(mode=m)
        if day := parse_date(p.get('date')):
            qs = qs.filter(date=day)
        if s := parse_date(p.get('start_date')):
            qs = qs.filter(date__gte=s)
        if e := parse_date(p.get('end_date')):
            qs = qs.filter(date__lte=e)
        if q := (p.get('search') or '').strip():
            qs = qs.filter(Q(patient_name__icontains=q) | Q(patient_phone__icontains=q)
                           | Q(patient__phone_number__icontains=q) | Q(reference__iexact=q)
                           | Q(doctor__full_name__icontains=q))
        totals = qs.aggregate(
            booked=Count('id', filter=Q(status=A.STATUS_BOOKED)),
            completed=Count('id', filter=Q(status=A.STATUS_COMPLETED)),
            cancelled=Count('id', filter=Q(status=A.STATUS_CANCELLED)),
            no_show=Count('id', filter=Q(status=A.STATUS_NO_SHOW)),
            revenue=Sum('fee', filter=Q(status=A.STATUS_COMPLETED)),
        )
        totals['revenue'] = float(totals['revenue'] or 0)
        page, meta = paginate(request, qs, default_size=50)
        return ok({**meta, 'summary': totals, 'appointments': DoctorAppointmentSerializer(page, many=True).data})


class AdminAppointmentActionView(APIView):
    """POST /api/admin/doctor-appointments/<pk>/action/ — same actions as the doctor's endpoint."""
    permission_classes = [IsAdmin]

    def post(self, request, pk):
        appt = get_object_or_404(A.objects.select_related('doctor', 'patient'), pk=pk)
        return _appointment_action(request, appt, by='ADMIN')
