"""Форма, проверка связи и доступность действий в веб-интерфейсе принтеров."""

import json
from unittest.mock import Mock

import pytest
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.urls import reverse

from accounts.roles import ROLE_ADMIN
from printers.forms import PrinterForm
from printers.models import Printer
from printers.profiles import all_profiles
from printers.state import write_state

pytestmark = pytest.mark.django_db


@pytest.fixture
def admin(client, django_user_model):
    user = django_user_model.objects.create_user(username="printer-admin")
    user.groups.add(Group.objects.get(name=ROLE_ADMIN))
    client.force_login(user)
    cache.clear()
    yield client
    cache.clear()


def test_add_form_uses_current_profiles_and_server_permissions(admin):
    response = admin.get(reverse("printer_add"))
    html = response.content.decode()
    assert 'id="id_access_level"' in html and "printer-ux.js" in html
    profiles = json.loads(response.context["profiles_json"])
    by_id = {row["id"]: row for group in profiles.values() for row in group}
    for pid, profile in all_profiles().items():
        row = by_id[pid]
        assert row["camera_type"] == profile.camera_type
        assert row["light_native_port"] == profile.light_native_port
        assert row["driver"] == profile.driver
        for level in Printer.Access.values:
            assert set(row["commands_by_level"][level]) == Printer.commands(profile, level)


@pytest.mark.parametrize(
    ("address", "port", "host", "expected_port"),
    [
        ("http://PRINTER.local:17125/status", "", "printer.local", 17125),
        ("127.0.0.1:1234", 1234, "127.0.0.1", 1234),
        ("printer.local", "", "printer.local", 7125),
        ("https://printer.local/", 5000, "printer.local", 5000),
    ],
)
def test_check_and_save_use_same_connection(admin, monkeypatch, address, port, host, expected_port):
    driver = Mock()
    driver.return_value.check.return_value = {"moonraker": "v1", "klippy_state": "ready", "latency_ms": 3}
    driver.return_value.history_totals.return_value = {"print_seconds": 3600}
    monkeypatch.setattr("printers.views.client_for", driver)
    data = {
        "profile_id": "qidi_q1_pro",
        "host": address,
        "port": port,
        "name": "Test",
        "amortization_hours": 50,
    }
    assert "Связь есть" in admin.post(reverse("printer_check"), data).content.decode()
    assert admin.post(reverse("printer_add"), data).status_code == 302
    printer = Printer.objects.get()
    assert (printer.host, printer.port) == (host, expected_port)
    assert driver.call_count == 2
    for call in driver.call_args_list:
        assert (call.kwargs["host"], call.kwargs["port"]) == (host, expected_port)


@pytest.mark.parametrize(
    ("address", "port"),
    [
        ("", ""),
        ("http://", ""),
        ("printer.local", 0),
        ("printer.local", 65536),
        ("printer.local:0", ""),
        ("printer.local:65536", ""),
        ("printer.local:invalid", ""),
        ("printer.local:1234", 7125),
        ("192.0.2.300", ""),
    ],
)
def test_invalid_connection_neither_saved_nor_probed(admin, monkeypatch, address, port):
    driver = Mock()
    monkeypatch.setattr("printers.views.client_for", driver)
    data = {
        "profile_id": "qidi_q1_pro",
        "host": address,
        "port": port,
        "name": "Test",
        "amortization_hours": 50,
    }
    assert "Проверка не выполнена" in admin.post(reverse("printer_check"), data).content.decode()
    assert admin.post(reverse("printer_add"), data).context["form"].errors
    assert not Printer.objects.exists()
    driver.assert_not_called()


def test_manual_form_does_not_inherit_connection_data():
    printer = Printer.objects.create(name="Old", host="printer.local", port=7125, profile_id="qidi_q1_pro")
    form = PrinterForm(
        data={
            "profile_id": "manual",
            "name": "Manual",
            "host": "printer.local",
            "port": "invalid",
            "api_key": "temporary",
            "enabled": "on",
            "access_level": "full",
            "amortization_hours": 5000,
            "print_hours_base": "12.5",
        },
        instance=printer,
    )
    assert form.is_valid(), form.errors
    saved = form.save()
    saved.refresh_from_db()
    assert saved.is_manual and saved.access_level == Printer.Access.OBSERVE
    assert not saved.enabled and not saved.host and not saved.api_key
    assert saved.print_seconds_base == 45000


def test_edit_access_does_not_round_saved_history():
    printer = Printer.objects.create(
        name="A1", profile_id="bambu_a1", host="printer.local", port=8883, print_seconds_base=12345
    )
    form = PrinterForm(
        data={
            "profile_id": printer.profile_id,
            "name": printer.name,
            "host": printer.host,
            "access_level": "observe",
            "enabled": "on",
            "amortization_hours": 5000,
            "print_hours_base": "3.4",  # в поле формы показаны часы с точностью до десятых
        },
        instance=printer,
    )
    assert form.is_valid(), form.errors
    saved = form.save()
    assert saved.access_level == Printer.Access.OBSERVE
    assert saved.print_seconds_base == 12345


@pytest.mark.parametrize(
    ("profile_id", "camera", "hint"),
    [
        ("creality_k1", "", "связь с камерой не проверялась"),
        ("creality_k1c", "page", "страница доступна, видео не проверялось"),
        ("elegoo_neptune_4_max", "", "нет в профиле"),
        ("bambu_a1", "snapshot", "получен снимок"),
    ],
)
def test_check_separates_page_snapshot_and_missing_camera(admin, monkeypatch, profile_id, camera, hint):
    driver = Mock()
    driver.return_value.check.return_value = {"camera": camera, "camera_ok": bool(camera)}
    driver.return_value.history_totals.return_value = {"print_seconds": 3600}
    monkeypatch.setattr("printers.views.client_for", driver)
    response = admin.post(reverse("printer_check"), {"profile_id": profile_id, "host": "printer.local"})
    assert hint in response.content.decode()


@pytest.mark.parametrize("level", Printer.Access.values)
def test_levels_apply_on_tiles_detail_and_live_updates(admin, level):
    printer = Printer.objects.create(
        name="Max", profile_id="elegoo_neptune_4_max", host="printer.local", port=7125, access_level=level
    )
    urls = [
        reverse("dashboard"),
        reverse("printer_detail", args=[printer.pk]),
        reverse("printer_live", args=[printer.pk]),
    ]
    for state, command in (("printing", "pause"), ("paused", "resume"), ("ready", "start_file")):
        write_state(printer.pk, {"status": state, "light": True, "temps": {"bed": [20, 40]}})
        overview, detail, live = [admin.get(url).content.decode() for url in urls]
        assert "В профиле нет камеры" in detail and "Свет рамы" in detail
        assert ('href="?tab=files"' in detail) == printer.allows_files
        for html in (overview, detail, live):
            assert ("/light/off/" in html) == printer.can("light")
            if command == "start_file":
                assert ("Поставить на печать" in html) == printer.can(command)
            else:
                assert (f"/{command}/" in html) == printer.can(command)
        for html in (detail, live):
            assert ("Сейчас ничего не печатается" in html) == (state == "ready")
            assert "Свет рамы: <b>включён</b>" in html
            assert ("/cancel/" in html) == (command != "start_file" and printer.can("cancel"))
            assert ("/heaters_off/" in html) == (state == "ready" and printer.can("heaters_off"))


def test_files_keep_real_filename_in_rename_prompt(admin, monkeypatch):
    printer = Printer.objects.create(name="A1", profile_id="bambu_a1", host="printer.local", port=8883)
    files = [{"path": "cache/part-v2.3mf", "size": 20, "modified": 1}]
    monkeypatch.setattr("printers.views._printer_files", lambda p: files)
    html = admin.get(reverse("printer_detail", args=[printer.pk]), {"tab": "files"}).content.decode()
    assert 'data-rename-btn="part-v2.3mf"' in html
    assert "карте памяти" in html and "первая пластина" in html


def test_manual_printer_recording_and_plate_dialog_need_no_network(admin, monkeypatch):
    driver = Mock()
    monkeypatch.setattr("printers.views.client_for", driver)
    data = {"profile_id": "manual", "name": "Manual", "amortization_hours": 5000}
    response = admin.post(reverse("printer_add"), data, follow=True)
    printer = Printer.objects.get()
    assert not printer.host and not printer.enabled and printer.access_level == Printer.Access.OBSERVE
    html = response.content.decode()
    assert 'name="duration"' in html and "Проверить связь" not in html
    assert 'hx-trigger="every 3s"' not in html and 'href="?tab=files"' not in html
    form = response.context["manual_form"]
    response = admin.post(
        reverse("printer_manual", args=[printer.pk]),
        {
            "request_id": form["request_id"].value(),
            "setup": form["setup"].value(),
            "filename": "Sample",
            "duration": 30,
            "result": "completed",
        },
        follow=True,
    )
    html = response.content.decode()
    assert "Снял изделие" in html and "Подтвердить снятие" in html and 'name="duration"' not in html
    assert printer.jobs.count() == 1
    driver.assert_not_called()
