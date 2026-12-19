from django.conf import settings

from accounts.roles import user_rights
from studio3d import __version__

from .models import StudioSettings


def _section(request):
    name = getattr(getattr(request, "resolver_match", None), "url_name", "") or ""
    if name.startswith("stock"):
        return "stock"
    if name.startswith(("client", "contact_", "document_", "note_")):
        return "clients"
    if name.startswith(("order", "item_", "payment_", "cost_", "file_", "checklist_", "stage")):
        return "orders"
    if name == "dashboard" or name.startswith(("printer_", "maintenance_catalog")):
        return "printers"
    return ""


def studio(request):
    if request.path.startswith(("/static/", "/healthz")):
        return {}
    settings_obj = StudioSettings.objects.filter(pk=1).first()
    return {
        "section": _section(request),
        "studio_name": settings_obj.name if settings_obj else "Студия 3D",
        "rights": user_rights(request.user) if hasattr(request, "user") else set(),
        "app_version": __version__,
        "camera_refresh": settings.CAMERA_REFRESH_SECONDS,
    }
