from django.urls import path
from documents import export_views, views
from documents.llm import views as llm_views
from documents.reconstruction import views as reconstruction_views

app_name = "documents"
urlpatterns = [
    path("", views.document_list, name="list"),
    path("upload/", views.upload_document, name="upload"),
    path("hosted/", llm_views.connection_status, name="hosted-status"),
    path("<uuid:document_id>/hosted/", llm_views.consent_preview, name="hosted-preview"),
    path("<uuid:document_id>/hosted/confirm/", llm_views.consent_confirm, name="hosted-confirm"),
    path("exports/", export_views.export_list, name="exports"),
    path("exports/preview/", export_views.export_preview, name="export-preview"),
    path("exports/capture/", export_views.export_capture, name="export-capture"),
    path("exports/<uuid:run_id>/", export_views.export_detail, name="export-detail"),
    path("exports/<uuid:run_id>/download/", export_views.export_download, name="export-download"),
    path("<uuid:document_id>/", views.document_detail, name="detail"),
    path("<uuid:document_id>/status/", views.document_status, name="status"),
    path("<uuid:document_id>/reconstruction/",reconstruction_views.create,name="reconstruction-create"),
    path("<uuid:document_id>/reconstruction/<uuid:snapshot_id>/",reconstruction_views.detail,name="reconstruction"),
    path("<uuid:document_id>/reconstruction/<uuid:snapshot_id>/rebuild/",reconstruction_views.rebuild,name="reconstruction-rebuild"),
    path("<uuid:document_id>/assets/<uuid:asset_id>/", views.asset_download, name="asset"),
    path("<uuid:document_id>/retry/", views.retry_document, name="retry"),
    path("<uuid:document_id>/extract/", views.extract_document, name="extract"),
    path("<uuid:document_id>/delete/", views.delete_document, name="delete"),
    path("<uuid:document_id>/save/", views.save_document, name="save"),
    path("<uuid:document_id>/review/", views.review_document, name="review"),
    path("<uuid:document_id>/acknowledge/", views.acknowledge_finding, name="acknowledge"),
    path("<uuid:document_id>/duplicates/<uuid:case_id>/", views.decide_duplicate, name="duplicate-decision"),
]

