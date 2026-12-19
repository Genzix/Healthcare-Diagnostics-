from django.urls import path

from . import views as v

app_name = 'doctors'

urlpatterns = [
    # Website (public)
    path('api/doctors/', v.DoctorListView.as_view(), name='doctor_list'),
    path('api/doctors/specializations/', v.SpecializationListView.as_view(), name='specializations'),
    path('api/doctors/<str:ref>/', v.DoctorDetailView.as_view(), name='doctor_detail'),
    path('api/doctors/<str:ref>/slots/', v.DoctorSlotsView.as_view(), name='doctor_slots'),

    # Patient
    path('api/doctor-appointments/', v.PatientAppointmentListCreateView.as_view(), name='my_appointments'),
    path('api/doctor-appointments/<int:pk>/', v.PatientAppointmentDetailView.as_view(), name='my_appointment'),
    path('api/doctor-appointments/<int:pk>/cancel/', v.PatientAppointmentCancelView.as_view(), name='my_appointment_cancel'),
    path('api/doctor-appointments/<int:pk>/health-card/', v.PatientHealthCardShareView.as_view(), name='my_appointment_health_card'),
    path('api/doctor-appointments/<int:pk>/reschedule/', v.PatientAppointmentRescheduleView.as_view(), name='my_appointment_reschedule'),

    # Doctor portal
    path('api/doctor/login/', v.DoctorLoginView.as_view(), name='doctor_login'),
    path('api/doctor/me/', v.DoctorMeView.as_view(), name='doctor_me'),
    path('api/doctor/change-password/', v.DoctorChangePasswordView.as_view(), name='doctor_change_password'),
    path('api/doctor/dashboard/', v.DoctorDashboardView.as_view(), name='doctor_dashboard'),
    path('api/doctor/schedule/', v.DoctorScheduleView.as_view(), name='doctor_schedule'),
    path('api/doctor/time-off/', v.DoctorTimeOffListCreateView.as_view(), name='doctor_time_off'),
    path('api/doctor/time-off/<int:pk>/', v.DoctorTimeOffDeleteView.as_view(), name='doctor_time_off_delete'),
    path('api/doctor/slots/', v.DoctorSlotPreviewView.as_view(), name='doctor_slots_preview'),
    path('api/doctor/appointments/', v.DoctorAppointmentListView.as_view(), name='doctor_appointments'),
    path('api/doctor/appointments/<int:pk>/', v.DoctorAppointmentDetailView.as_view(), name='doctor_appointment'),
    path('api/doctor/appointments/<int:pk>/action/', v.DoctorAppointmentActionView.as_view(), name='doctor_appointment_action'),

    # Admin portal
    path('api/admin/doctors/', v.AdminDoctorListCreateView.as_view(), name='admin_doctors'),
    path('api/admin/doctors/<int:pk>/', v.AdminDoctorDetailView.as_view(), name='admin_doctor'),
    path('api/admin/doctors/<int:pk>/reset-password/', v.AdminDoctorResetPasswordView.as_view(), name='admin_doctor_reset_password'),
    path('api/admin/doctors/<int:pk>/schedule/', v.AdminDoctorScheduleView.as_view(), name='admin_doctor_schedule'),
    path('api/admin/doctors/<int:pk>/slots/', v.AdminDoctorSlotsView.as_view(), name='admin_doctor_slots'),
    path('api/admin/specializations/', v.AdminSpecializationListCreateView.as_view(), name='admin_specializations'),
    path('api/admin/specializations/<int:pk>/', v.AdminSpecializationDetailView.as_view(), name='admin_specialization'),
    path('api/admin/doctor-appointments/', v.AdminAppointmentListView.as_view(), name='admin_appointments'),
    path('api/admin/doctor-appointments/<int:pk>/action/', v.AdminAppointmentActionView.as_view(), name='admin_appointment_action'),
]
