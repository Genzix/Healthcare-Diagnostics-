from django.contrib import admin

from .models import Prescription, PrescriptionItem, PrescriptionMedicine, TestAlias


class PrescriptionItemInline(admin.TabularInline):
    model = PrescriptionItem
    extra = 0
    fields = ('raw_text', 'name', 'kind', 'read_confidence', 'match_type', 'matched_test', 'preselected', 'selected_test', 'reviewed')
    raw_id_fields = ('matched_test', 'selected_test')


class PrescriptionMedicineInline(admin.TabularInline):
    model = PrescriptionMedicine
    extra = 0
    fields = ('raw_text', 'name', 'strength', 'dose_morning', 'dose_afternoon', 'dose_night', 'frequency', 'timing',
              'duration_days', 'read_confidence', 'added_medication')
    raw_id_fields = ('added_medication',)


@admin.register(Prescription)
class PrescriptionAdmin(admin.ModelAdmin):
    list_display = ('id', 'user', 'status', 'is_prescription', 'legibility', 'attempts', 'last_error', 'created_at', 'confirmed_at')
    list_filter = ('status', 'legibility', 'is_prescription')
    search_fields = ('user__phone_number', 'file_sha256')
    readonly_fields = ('file_sha256', 'usage', 'model_name', 'prompt_version', 'created_at', 'updated_at')
    inlines = [PrescriptionItemInline, PrescriptionMedicineInline]


@admin.register(TestAlias)
class TestAliasAdmin(admin.ModelAdmin):
    list_display = ('alias_text', 'alias_key', 'test', 'created_by', 'created_at')
    search_fields = ('alias_text', 'alias_key', 'test__name', 'test__code')
    raw_id_fields = ('test',)
    readonly_fields = ('alias_key',)

    def save_model(self, request, obj, form, change):
        from diagnostics.dedupe import normalize
        obj.alias_key = normalize(obj.alias_text)[:200]
        if not obj.created_by_id:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)
