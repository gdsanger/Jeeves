from django.urls import path

from . import views

app_name = "web"

urlpatterns = [
    path("", views.home, name="home"),
    path("eingang/", views.inbox, name="inbox"),
    path("eingang/<int:pk>/", views.proposal_detail, name="proposal"),
    path("eingang/<int:pk>/freigeben/", views.proposal_approve, name="proposal_approve"),
    path("eingang/<int:pk>/ablehnen/", views.proposal_reject, name="proposal_reject"),
    path("eingang/<int:pk>/korrigieren/", views.proposal_correct, name="proposal_correct"),
    path("studio/", views.studio, name="studio"),
    path("upload/", views.upload, name="upload"),
    path("dateien/<int:pk>/", views.download, name="download"),
]
