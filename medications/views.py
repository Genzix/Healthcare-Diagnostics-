"""
/api/medications/            GET ?status=active (default) | past | all      POST add one by hand
/api/medications/<id>/       GET · PATCH · DELETE
/api/medications/<id>/stop/  POST   stopped early (kept in history)
/api/medications/<id>/doses/ POST {slot, taken, date?}   tick / untick a dose
/api/medications/today/      GET    today's schedule with ticks
/api/medications/reminders/  GET · PATCH   reminder routine (meal times, follow-up, refill) + today's upcoming
"""
import datetime as dt
from decimal import Decimal

from django.db.models import Prefetch
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from . import reminders
from .models import (ANY_SLOT, FORMS, FREQUENCIES, SLOTS, TIMING_LABELS, TIMINGS, Medication, MedicationDose,
                     ReminderSettings, local_today)

DOSE_BACKDATE_DAYS = 7
MAX_DOSE = Decimal('10')


class MedicationSerializer(serializers.ModelSerializer):
    form = serializers.ChoiceField(FORMS, required=False)
    frequency = serializers.ChoiceField(FREQUENCIES, required=False)
    timing = serializers.ChoiceField(TIMINGS, required=False)
    start_date = serializers.DateField(required=False)
    duration_days = serializers.IntegerField(min_value=1, max_value=3650, required=False, write_only=True)
    reminder_times = serializers.DictField(child=serializers.CharField(allow_blank=True, allow_null=True), required=False)

    class Meta:
        model = Medication
        fields = ('name', 'generic_name', 'form', 'strength', 'dose_morning', 'dose_afternoon', 'dose_night',
                  'frequency', 'timing', 'instructions', 'start_date', 'end_date', 'duration_days', 'quantity',
                  'reminders_enabled', 'reminder_times')

    def validate_reminder_times(self, value):
        """{"MORNING": "07:45", "NIGHT": null}: null / "" resets that slot to the suggested time."""
        merged = dict(self.instance.reminder_times or {}) if self.instance else {}
        for slot, raw in value.items():
            slot = str(slot).upper()
            if slot not in (*SLOTS, ANY_SLOT):
                raise serializers.ValidationError(f'Unknown slot {slot}.')
            if not raw:
                merged.pop(slot, None)
                continue
            try:
                merged[slot] = reminders.parse_hhmm(raw).strftime('%H:%M')
            except ValueError:
                raise serializers.ValidationError(f'{slot}: use HH:MM (24-hour).')
        return merged

    def update(self, instance, validated_data):
        # A new quantity (a refill bought) re-arms the low-stock alert.
        if 'quantity' in validated_data and validated_data['quantity'] != instance.quantity:
            instance.refill_notified_at = None
        return super().update(instance, validated_data)

    def validate(self, attrs):
        for f in ('dose_morning', 'dose_afternoon', 'dose_night'):
            v = attrs.get(f)
            if v is not None and (v < 0 or v > MAX_DOSE or (v * 4) % 1):
                raise serializers.ValidationError({f: 'Use 0–10 in quarters (e.g. 0.5 for ½).'})
        start = attrs.get('start_date') or (self.instance.start_date if self.instance else local_today())
        attrs['start_date'] = start
        days = attrs.pop('duration_days', None)
        if days:
            attrs['end_date'] = Medication.end_for(start, days)
        end = attrs.get('end_date', self.instance.end_date if self.instance else None)
        if end and end < start:
            raise serializers.ValidationError({'end_date': 'End date is before the start date.'})
        return attrs


def _num(v):
    return float(v) if v is not None else None


def payload(m, today=None, taken=None, cfg=None):
    """`taken`: set of slots ticked today (pass it to avoid a query per medicine)."""
    today = today or local_today()
    cfg = cfg or ReminderSettings.for_user(m.user)
    if taken is None:
        taken = set(m.doses.filter(date=today).values_list('slot', flat=True))
    doses = {s: getattr(m, f'dose_{s.lower()}') for s in SLOTS}
    return {
        'id': m.id, 'name': m.name, 'generic_name': m.generic_name, 'form': m.form, 'strength': m.strength,
        'dose': {s.lower(): _num(v) for s, v in doses.items()}, 'dose_pattern': m.dose_pattern,
        'frequency': m.frequency, 'timing': m.timing, 'timing_label': TIMING_LABELS.get(m.timing, ''),
        'instructions': m.instructions, 'start_date': m.start_date, 'end_date': m.end_date,
        'days_left': m.days_left(today), 'quantity': m.quantity, 'source': m.source, 'prescription_id': m.prescription_id,
        'is_active': m.is_active(today), 'stopped_at': m.stopped_at,
        'today': [{'slot': s, 'dose': _num(doses.get(s)) if s != ANY_SLOT else None, 'taken': s in taken}
                  for s in m.due_slots(today)],
        'reminders': {'enabled': m.reminders_enabled, 'times': reminders.schedule(m, cfg)},
        'refill': reminders.refill_status(m, today),
    }


def payload_many(qs, today=None, cfg=None):
    today = today or local_today()
    qs = qs.prefetch_related(Prefetch('doses', queryset=MedicationDose.objects.filter(date=today), to_attr='today_doses'))
    meds = list(qs)
    if cfg is None and meds:
        cfg = ReminderSettings.for_user(meds[0].user)
    return [payload(m, today, {d.slot for d in m.today_doses}, cfg) for m in meds]


def _mine(request, pk):
    return get_object_or_404(Medication, pk=pk, user=request.user)


class MedicationListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        today = local_today()
        qs = Medication.objects.filter(user=request.user)
        st = request.query_params.get('status', 'active')
        meds = payload_many(qs, today)
        if st == 'active':
            meds = [m for m in meds if m['is_active']]
        elif st == 'past':
            meds = [m for m in meds if not m['is_active']]
        return Response({'success': True, 'medications': meds})

    def post(self, request):
        s = MedicationSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        m = s.save(user=request.user, source=Medication.SOURCE_MANUAL)
        return Response({'success': True, 'medication': payload(m)}, status=status.HTTP_201_CREATED)


class MedicationDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        return Response({'success': True, 'medication': payload(_mine(request, pk))})

    def patch(self, request, pk):
        s = MedicationSerializer(_mine(request, pk), data=request.data, partial=True)
        s.is_valid(raise_exception=True)
        return Response({'success': True, 'medication': payload(s.save())})

    def delete(self, request, pk):
        _mine(request, pk).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class MedicationStopView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        m = _mine(request, pk)
        if m.stopped_at is None:
            m.stopped_at = timezone.now()
            m.save(update_fields=['stopped_at', 'updated_at'])
        return Response({'success': True, 'medication': payload(m)})


class MedicationDoseView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        m = _mine(request, pk)
        today = local_today()
        try:
            day = dt.date.fromisoformat(str(request.data.get('date') or today))
        except ValueError:
            return Response({'success': False, 'code': 'invalid_date', 'message': 'date must be YYYY-MM-DD.'}, status=400)
        if day > today or day < today - dt.timedelta(days=DOSE_BACKDATE_DAYS):
            return Response({'success': False, 'code': 'invalid_date',
                             'message': f'You can mark doses for today and the last {DOSE_BACKDATE_DAYS} days.'}, status=400)
        slot = str(request.data.get('slot') or '').upper()
        if slot not in m.due_slots(day):
            return Response({'success': False, 'code': 'invalid_slot', 'message': 'This dose is not due then.'}, status=400)
        if request.data.get('taken', True) in (False, 'false', 'False', '0', 0):
            MedicationDose.objects.filter(medication=m, date=day, slot=slot).delete()
        else:
            MedicationDose.objects.get_or_create(medication=m, date=day, slot=slot)
        return Response({'success': True, 'medication': payload(m, today)})


class MedicationTodayView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        today = local_today()
        meds = [m for m in payload_many(Medication.objects.filter(user=request.user, stopped_at__isnull=True), today) if m['today']]
        slots = [s for m in meds for s in m['today']]
        return Response({'success': True, 'date': today, 'medications': meds,
                         'progress': {'taken': sum(s['taken'] for s in slots), 'total': len(slots)}})


class ReminderSettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = ReminderSettings
        fields = ('enabled', 'breakfast_time', 'lunch_time', 'dinner_time', 'bedtime', 'follow_up', 'refill_alerts',
                  'hide_medicine_names')

    def validate(self, attrs):
        get = lambda k: attrs.get(k, getattr(self.instance, k))   # noqa: E731
        if not (get('breakfast_time') < get('lunch_time') < get('dinner_time')):
            raise serializers.ValidationError({'lunch_time': 'Meals must be in order: breakfast, lunch, dinner.'})
        return attrs


def _settings_payload(cfg, user):
    data = ReminderSettingsSerializer(cfg).data
    for k in ('breakfast_time', 'lunch_time', 'dinner_time', 'bedtime'):
        data[k] = (data[k] or '')[:5]
    data['upcoming'] = [{k: v for k, v in g.items() if k != 'at'} for g in reminders.upcoming_today(user)]
    return data


class ReminderSettingsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response({'success': True, 'settings': _settings_payload(ReminderSettings.for_user(request.user), request.user)})

    def patch(self, request):
        s = ReminderSettingsSerializer(ReminderSettings.for_user(request.user), data=request.data, partial=True)
        s.is_valid(raise_exception=True)
        cfg = s.save(user=request.user)
        return Response({'success': True, 'settings': _settings_payload(cfg, request.user)})
