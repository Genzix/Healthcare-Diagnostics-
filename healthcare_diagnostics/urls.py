"""
URL configuration for healthcare_diagnostics project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.1/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static
from .views import api_root_view

urlpatterns = [
    path('', api_root_view, name='api_root'),
    path('admin/', admin.site.urls),
    path('', include('accounts.urls')),
    path('', include('diagnostics.urls')),
    path('', include('partners.urls')),
    path('', include('bookings.urls')),
    path('', include('doctors.urls')),
    path('', include('ai_insights.urls')),
    path('', include('prescriptions.urls')),
    path('', include('medications.urls')),
    path('', include('push.urls')),
    path('', include('consultations.urls')),
]

if settings.DEBUG or getattr(settings, 'SERVE_MEDIA_LOCAL', True):
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
