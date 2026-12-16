from django.contrib import admin

from .models import Doctor, DoctorAppointment, DoctorAvailability, DoctorTimeOff, Specialization


@admin.register(Specialization)
class SpecializationAdmin(admin.ModelAdmin):
    list_display = ('name', 'slug', 'display_order', 'is_active')
    list_editable = ('display_order', 'is_active')
    search_fields = ('name',)


class AvailabilityInline(admin.TabularInline):
    model = DoctorAvailability
    extra = 0


class TimeOffInline(admin.TabularInline):
    model = DoctorTimeOff
    extra = 0


@admin.register(Doctor)
class DoctorAdmin(admin.ModelAdmin):
    list_display = ('full_name', 'city', 'phone', 'registration_number', 'experience_years',
                    'offers_video', 'offers_clinic', 'status', 'is_featured')
    list_filter = ('status', 'is_featured', 'specializations', 'city', 'offers_video', 'offers_clinic')
    search_fields = ('full_name', 'registration_number', 'phone', 'email', 'clinic_name')
    filter_horizontal = ('specializations',)
    readonly_fields = ('slug', 'created_at', 'updated_at')
    raw_id_fields = ('user',)
    inlines = [AvailabilityInline, TimeOffInline]
    actions = ['activate', 'suspend']

    @admin.action(description="Activate (show on website)")
    def activate(self, request, queryset):
        queryset.update(status=Doctor.STATUS_ACTIVE)

    @admin.action(description="Suspend (hide from website)")
    def suspend(self, request, queryset):
        queryset.update(status=Doctor.STATUS_SUSPENDED)


@admin.register(DoctorAppointment)
class DoctorAppointmentAdmin(admin.ModelAdmin):
    list_display = ('reference', 'doctor', 'patient_name', 'date', 'start_time', 'mode', 'fee', 'status', 'payment_status')
    list_filter = ('status', 'mode', 'payment_status', 'date', 'doctor')
    search_fields = ('reference', 'patient_name', 'patient_phone', 'doctor__full_name')
    raw_id_fields = ('patient', 'family_member', 'doctor')
    date_hierarchy = 'date'
    readonly_fields = ('reference', 'created_at', 'updated_at', 'cancelled_at', 'completed_at')
