from django.urls import path

from . import maintenance, manual, views

urlpatterns = [
    path("settings/maintenance/", maintenance.maintenance_catalog, name="maintenance_catalog"),
    path("settings/maintenance/<int:pk>/", maintenance.maintenance_catalog, name="maintenance_catalog_edit"),
    path("printers/tiles/", views.tiles, name="printer_tiles"),
    path("printers/add/", views.add, name="printer_add"),
    path("printers/check/", views.check, name="printer_check"),
    path("printers/<int:pk>/", views.detail, name="printer_detail"),
    path(
        "printers/<int:pk>/faults/acknowledge/", views.acknowledge_faults, name="printer_faults_acknowledge"
    ),
    path("printers/<int:pk>/live/", views.live, name="printer_live"),
    path("printers/<int:pk>/snapshot.jpg", views.snapshot, name="printer_snapshot"),
    path("printers/<int:pk>/camera-frame/", views.camera_frame, name="printer_camera_frame"),
    path("printers/<int:pk>/files/thumb/<path:name>", views.file_thumbnail, name="printer_file_thumbnail"),
    path("printers/<int:pk>/edit/", views.edit, name="printer_edit"),
    path("printers/<int:pk>/delete/", views.delete, name="printer_delete"),
    path("printers/<int:pk>/start/", views.start, name="printer_start"),
    path("printers/<int:pk>/check-file/", views.check_file, name="printer_check_file"),
    path("printers/<int:pk>/upload/", views.upload, name="printer_upload"),
    path("printers/<int:pk>/upload/<str:upload_id>/", views.upload_progress, name="printer_upload_progress"),
    path("printers/<int:pk>/files/delete/", views.file_delete, name="printer_file_delete"),
    path("printers/<int:pk>/files/rename/", views.file_rename, name="printer_file_rename"),
    path("printers/<int:pk>/cleared/", views.plate_cleared, name="printer_cleared"),
    path("printers/<int:pk>/manual/", manual.manual_entry, name="printer_manual"),
    path("printers/<int:pk>/maintenance/", maintenance.maintenance, name="printer_maintenance"),
    path("printers/<int:pk>/light/<str:mode>/", views.light, name="printer_light"),
    path("printers/<int:pk>/<str:action>/", views.command, name="printer_command"),
]
