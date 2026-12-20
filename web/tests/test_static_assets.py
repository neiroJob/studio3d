import re

import pytest
from django.conf import settings
from django.contrib.auth.models import Group
from django.template.loader import render_to_string
from django.test import override_settings
from django.urls import reverse

from accounts.roles import ROLE_ADMIN
from core.templatetags.studio_static import studio_static


def test_common_head_uses_versioned_css_and_js():
    for section, assets in [
        ("orders", ["css/app.css", "js/app.js", "css/crm.css", "js/crm.js"]),
        ("stock", ["css/app.css", "js/app.js", "css/stock.css", "js/stock.js"]),
        ("printers", ["css/app.css", "js/app.js", "css/printer-ux.css", "js/printer-ux.js"]),
    ]:
        html = render_to_string("_head.html", {"section": section})
        for asset in [*assets, "vendor/htmx-2.0.4.min.js", "vendor/alpine-3.14.9.min.js"]:
            assert re.search(rf'{re.escape(settings.STATIC_URL + asset)}\?v=[0-9a-f]{{16}}"', html)


@override_settings(DEBUG=True)
def test_asset_url_changes_each_time_content_changes(tmp_path):
    css = tmp_path / "example.css"
    urls = []
    with override_settings(STATICFILES_DIRS=[tmp_path]):
        for color in ("red", "green", "blue"):
            css.write_text(f"body {{ color: {color} }}")
            url = studio_static("example.css")
            assert url == studio_static("example.css")
            urls.append(url)

    assert len(set(urls)) == 3
    assert all(url.startswith(settings.STATIC_URL + "example.css?v=") for url in urls)


@pytest.mark.django_db
def test_dashboard_markup_stays_compatible_with_old_css(client, django_user_model):
    user = django_user_model.objects.create_user(username="nav-icon-qa")
    user.groups.add(Group.objects.get(name=ROLE_ADMIN))
    client.force_login(user)

    response = client.get(reverse("dashboard"))
    assert response.status_code == 200
    html = response.content.decode()
    assert re.search(r'</aside>\s*<div class="mainwrap">', html)
    assert re.search(r'</main>\s*</div>\s*</div>\s*<div class="nav-shade"', html)
    icons = re.findall(r'<svg class="nav-icon"[^>]+>', html)
    assert len(icons) == 4
    assert all('width="18"' in icon and 'height="18"' in icon for icon in icons)
