from django.urls import path

from . import views as v

app_name = 'medications'

urlpatterns = [
    path('api/medications/', v.MedicationListCreateView.as_view(), name='list_create'),
    path('api/medications/today/', v.MedicationTodayView.as_view(), name='today'),
    path('api/medications/reminders/', v.ReminderSettingsView.as_view(), name='reminders'),
    path('api/medications/<int:pk>/', v.MedicationDetailView.as_view(), name='detail'),
    path('api/medications/<int:pk>/stop/', v.MedicationStopView.as_view(), name='stop'),
    path('api/medications/<int:pk>/doses/', v.MedicationDoseView.as_view(), name='doses'),
]
