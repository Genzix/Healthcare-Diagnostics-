from django.urls import path

from . import views as v

app_name = 'push'

urlpatterns = [
    path('api/push/devices/', v.PushDeviceView.as_view(), name='devices'),
    path('api/push/devices/unregister/', v.PushDeviceUnregisterView.as_view(), name='unregister'),
    path('api/push/test/', v.PushTestView.as_view(), name='test'),
    path('api/push/preferences/', v.NotificationPreferenceView.as_view(), name='preferences'),
]
