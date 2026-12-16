from django.urls import path

from . import views as v

app_name = 'ai_insights'

urlpatterns = [
    path('api/ai/preferences/', v.AIPreferenceView.as_view(), name='preferences'),
    path('api/ai/consent/', v.AIConsentView.as_view(), name='consent'),
    path('api/ai/reports/', v.ReportInsightListView.as_view(), name='insights'),
    path('api/ai/reports/<str:ref>/', v.ReportInsightView.as_view(), name='insight'),
    path('api/ai/reports/<str:ref>/generate/', v.ReportInsightGenerateView.as_view(), name='insight_generate'),
    path('api/ai/reports/<str:ref>/answers/', v.ReportInsightAnswerView.as_view(), name='insight_answers'),
    path('api/ai/reports/<str:ref>/doctors/', v.ReportDoctorsView.as_view(), name='insight_doctors'),
    path('api/ai/daily/', v.DailyCheckInView.as_view(), name='daily'),
    path('api/ai/daily/answer/', v.DailyCheckInAnswerView.as_view(), name='daily_answer'),
    path('api/ai/daily/history/', v.DailyCheckInHistoryView.as_view(), name='daily_history'),
    # Doctor portal: reports shared with an appointment (open 10 min before the slot)
    path('api/doctor/appointments/<int:pk>/reports/', v.DoctorSharedReportsView.as_view(), name='doctor_reports'),
    path('api/doctor/appointments/<int:pk>/reports/<int:booking_pk>/download/',
         v.DoctorSharedReportDownloadView.as_view(), name='doctor_report_download'),
]
