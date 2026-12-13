from django.urls import path

from . import views

app_name = "web"

urlpatterns = [
    path("", views.home, name="home"),
    path("teile/kern/", views.live_core, name="live_core"),
    path("teile/laeuft/", views.live_running, name="live_running"),
    path("teile/braucht-dich/", views.live_needs, name="live_needs"),
    path("schnellaktion/", views.quick_action, name="quick_action"),
    path("vorschlaege/<int:pk>/annehmen/", views.suggestion_accept, name="suggestion_accept"),
    path("vorschlaege/<int:pk>/verwerfen/", views.suggestions_dismiss, name="suggestions_dismiss"),
    path("eingang/", views.inbox, name="inbox"),
    path("eingang/<int:pk>/", views.proposal_detail, name="proposal"),
    path("hinweise/<int:pk>/analysieren/", views.notice_analyse, name="notice_analyse"),
    path("hinweise/<int:pk>/verwerfen/", views.notice_discard, name="notice_discard"),
    path("eingang/<int:pk>/verwerfen/", views.proposal_discard, name="proposal_discard"),
    path("eingang/<int:pk>/neu-analysieren/", views.proposal_reanalyse, name="proposal_reanalyse"),
    path("eingang/<int:pk>/ziel/", views.proposal_target, name="proposal_target"),
    path("eingang/<int:pk>/freigeben/", views.proposal_approve, name="proposal_approve"),
    path("eingang/<int:pk>/ablehnen/", views.proposal_reject, name="proposal_reject"),
    path("eingang/<int:pk>/korrigieren/", views.proposal_correct, name="proposal_correct"),
    path("studio/", views.studio, name="studio"),
    path("kontext/", views.context_search, name="context"),
    path("post/", views.mail_page, name="mail"),
    path("gedaechtnis/", views.memory_page, name="memory"),
    path("verbindungen/", views.connections_page, name="connections"),
    path("studio/entwuerfe/<int:pk>/<str:decision>/", views.draft_decide, name="draft_decide"),
    path("verbindungen/<int:pk>/anmelden/", views.connection_login, name="connection_login"),
    path("verbindungen/<int:pk>/werkzeuge/", views.connection_sync_tools, name="connection_tools"),
    path("verbindungen/werkzeuge/einstufen/", views.tools_classify, name="tools_classify"),
    path("verbindungen/oauth/callback/", views.oauth_callback, name="oauth_callback"),
    path("gedaechtnis/neu/", views.fact_add, name="fact_add"),
    path("gedaechtnis/<int:pk>/<str:decision>/", views.fact_decide, name="fact_decide"),
    path("leitstand/", views.control_room, name="control_room"),
    path("leitstand/autonomie/", views.autonomy_toggle, name="autonomy_toggle"),
    path("leitstand/auftraege/<int:pk>/abbrechen/", views.task_cancel, name="task_cancel"),
    path("upload/", views.upload, name="upload"),
    path("dateien/<int:pk>/", views.download, name="download"),
]
