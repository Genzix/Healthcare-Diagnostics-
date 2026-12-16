from django.contrib import admin

from .models import Medication


@admin.register(Medication)
class MedicationAdmin(admin.ModelAdmin):
    list_display = ('name', 'user', 'dose_pattern', 'frequency', 'start_date', 'end_date', 'source', 'stopped_at')
    list_filter = ('source', 'frequency', 'form')
    search_fields = ('name', 'generic_name', 'user__phone_number')
    raw_id_fields = ('user', 'prescription')
