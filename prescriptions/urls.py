from django.urls import path

from . import views as v

app_name = 'prescriptions'

urlpatterns = [
    path('api/prescriptions/', v.PrescriptionListCreateView.as_view(), name='list_create'),
    path('api/prescriptions/<int:pk>/', v.PrescriptionDetailView.as_view(), name='detail'),
    path('api/prescriptions/<int:pk>/retry/', v.PrescriptionRetryView.as_view(), name='retry'),
    path('api/prescriptions/<int:pk>/confirm/', v.PrescriptionConfirmView.as_view(), name='confirm'),
    path('api/prescriptions/<int:pk>/medicines/', v.PrescriptionMedicinesView.as_view(), name='medicines'),
    path('api/prescriptions/<int:pk>/file/', v.PrescriptionFileView.as_view(), name='file'),
    # Admin review queue
    path('api/admin/prescriptions/', v.AdminPrescriptionListView.as_view(), name='admin_list'),
    path('api/admin/prescriptions/<int:pk>/', v.AdminPrescriptionDetailView.as_view(), name='admin_detail'),
    path('api/admin/prescriptions/<int:pk>/items/<int:item_id>/', v.AdminPrescriptionItemView.as_view(), name='admin_item'),
    path('api/admin/prescriptions/<int:pk>/reviewed/', v.AdminPrescriptionReviewedView.as_view(), name='admin_reviewed'),
    path('api/admin/prescriptions/<int:pk>/file/', v.AdminPrescriptionFileView.as_view(), name='admin_file'),
]
