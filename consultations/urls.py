from django.urls import path, re_path

from . import views as v

D = 'api/doctor/appointments/<int:pk>/'
P = 'api/doctor-appointments/<int:pk>/'

urlpatterns = [
    # Doctor portal
    path(D + 'consultation/', v.DoctorConsultationView.as_view(), name='doctor_consultation'),
    path(D + 'call/', v.DoctorCallView.as_view(), name='doctor_call'),
    path(D + 'call/token/', v.DoctorCallTokenView.as_view(), name='doctor_call_token'),
    path(D + 'call/end/', v.DoctorCallEndView.as_view(), name='doctor_call_end'),
    re_path(r'^api/doctor/appointments/(?P<pk>\d+)/call/(?P<what>recording|transcript)/(?P<action>start|stop)/$',
            v.DoctorCallToggleView.as_view(), name='doctor_call_toggle'),
    path(D + 'call/draft/', v.DoctorCallDraftView.as_view(), name='doctor_call_draft'),
    path(D + 'patient-history/', v.DoctorPatientHistoryView.as_view(), name='doctor_patient_history'),
    path(D + 'prescriptions/', v.DoctorPrescriptionView.as_view(), name='doctor_consult_prescriptions'),
    path(D + 'transcripts/<int:t_id>/notes/', v.DoctorNotesRetryView.as_view(), name='doctor_notes_retry'),
    path(D + 'recordings/<int:rec_id>/', v.DoctorRecordingView.as_view(), name='doctor_consult_recording'),
    # Patient
    path(P + 'consultation/', v.PatientConsultationView.as_view(), name='patient_consultation'),
    path(P + 'call/ai-notes/', v.PatientAINotesConsentView.as_view(), name='patient_ai_notes'),
    path(P + 'call/join/', v.PatientCallJoinView.as_view(), name='patient_call_join'),
    re_path(r'^api/doctor-appointments/(?P<pk>\d+)/call/(?P<what>recording|transcript)/stop/$',
            v.PatientCallStopView.as_view(), name='patient_call_stop'),
    path(P + 'prescriptions/<int:rx_id>/cart/', v.PatientPrescriptionCartView.as_view(), name='patient_rx_cart'),
    path(P + 'prescriptions/<int:rx_id>/medicines/', v.PatientPrescriptionMedicinesView.as_view(), name='patient_rx_medicines'),
    path(P + 'recordings/<int:rec_id>/', v.PatientRecordingView.as_view(), name='patient_consult_recording'),
    # Exi
    path('api/consultations/incoming-call/', v.PatientIncomingCallView.as_view(), name='patient_incoming_call'),
    path('api/exi/webhook/', v.ExiWebhookView.as_view(), name='exi_webhook'),
]
