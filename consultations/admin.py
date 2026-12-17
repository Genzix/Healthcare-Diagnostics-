from django.contrib import admin

from .models import (
    ConsultationCall,
    ConsultationMedicine,
    ConsultationPrescription,
    ConsultationRecording,
    ConsultationTranscript,
    SuggestedTest,
)


class RecordingInline(admin.TabularInline):
    model = ConsultationRecording
    extra = 0
    readonly_fields = ('exi_recording_id', 'state', 'audio_only', 'duration_seconds', 'file_size', 'error')


class TranscriptInline(admin.StackedInline):
    model = ConsultationTranscript
    extra = 0
    readonly_fields = ('exi_transcript_id', 'lines', 'summary', 'summary_status', 'summary_error')


@admin.register(ConsultationCall)
class ConsultationCallAdmin(admin.ModelAdmin):
    list_display = ('appointment', 'call_type', 'status', 'created_at', 'duration_seconds')
    list_filter = ('status', 'call_type')
    search_fields = ('appointment__reference', 'exi_call_id')
    raw_id_fields = ('appointment',)
    inlines = [RecordingInline, TranscriptInline]


class MedicineInline(admin.TabularInline):
    model = ConsultationMedicine
    extra = 0
    raw_id_fields = ('added_medication',)


class SuggestedTestInline(admin.TabularInline):
    model = SuggestedTest
    extra = 0
    raw_id_fields = ('test',)


@admin.register(ConsultationPrescription)
class ConsultationPrescriptionAdmin(admin.ModelAdmin):
    list_display = ('id', 'appointment', 'doctor', 'diagnosis', 'created_at')
    search_fields = ('appointment__reference', 'diagnosis')
    raw_id_fields = ('appointment', 'doctor', 'call')
    inlines = [MedicineInline, SuggestedTestInline]
