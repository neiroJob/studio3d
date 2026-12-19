"""Веб-формы, журнал, резерв и фактический файл при повторных событиях."""

from decimal import Decimal
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from accounts.roles import ROLE_ADMIN, ROLE_MANAGER, ROLE_OPERATOR
from core.models import OrderFile, OrderItem, StockGroup, StockItem
from core.stock import correct, finish, observe
from core.stock_models import PrinterStockSetup, PrintStockRun, Spool, StockMovement
from printers.models import Printer, PrintJob
from printers.state import view_state, write_state
from tests.test_crm import make_order, make_user
from tests.test_stock_automation import end_job, state

pytestmark = pytest.mark.django_db


@pytest.fixture
def workshop(client, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    client.force_login(make_user("shop", ROLE_ADMIN))
    group = StockGroup.objects.create(name="Пластик")
    plastic = StockItem.objects.create(group=group, name="PETG", quantity=750, unit="г")
    spool = Spool.objects.create(
        item=plastic, code="PETG-75", nominal_g=750, remaining_g=750, purchase_price=900
    )
    product = StockItem.objects.create(group=group, name="Деталь", finished_product=True, unit="шт")
    printer = Printer.objects.create(name="Демо", profile_id="qidi_q1_pro", host="printer.invalid", port=7125)
    item = OrderItem.objects.create(
        order=make_order(), name="Панель", quantity=2, unit_weight_g=50, plastic=plastic
    )
    return PrinterStockSetup.objects.create(
        printer=printer, spool=spool, order_item=item, output_item=product
    )


def clear(client, config, quality="defect"):
    config.printer.awaiting_removal = True
    config.printer.save(update_fields=["awaiting_removal"])
    url = reverse("printer_cleared", args=[config.printer_id])
    payload = {"quality": quality, "defect_reason": "clog"}
    for _ in range(2):
        assert client.post(url, payload).status_code == 302


def test_rejected_completed_job_keeps_demand_and_debits_only_once(client, workshop):
    config = workshop
    item, material = config.order_item, config.spool.item
    observe(config.printer_id, state(weight=50))
    assert material.reserved_grams() == 100
    job = end_job(config)
    finish(job)
    assert material.reserved_grams() == 100
    clear(client, config)
    job.refresh_from_db()
    finish(job)
    material.refresh_from_db()
    item.refresh_from_db()
    config.spool.refresh_from_db()
    config.output_item.refresh_from_db()
    assert job.quality == "defect"
    assert item.printed == config.output_item.quantity == 0
    assert material.quantity == config.spool.remaining_g == 700
    assert config.spool.status == "open"
    assert item.stock_accounted_g == 50 and material.reserved_grams() == item.remaining_grams == 100
    assert material.available_grams() == 600
    assert list(StockMovement.objects.values_list("quantity", flat=True)) == [-50]
    correct(job.stock_run.pk, 51, "Взвешивание", None)
    assert material.reserved_grams() == 100
    body = client.get(reverse("stock_item_detail", args=[material.pk])).content.decode()
    assert "100,00" in body and "599,00" in body


def test_spool_empty_and_corrected_cost_in_repeat_preview(client, workshop):
    observe(workshop.printer_id, state(weight=750))
    job = end_job(workshop)
    finish(job)
    workshop.spool.refresh_from_db()
    assert workshop.spool.status == "empty"
    correct(job.stock_run.pk, 50, "Взвешивание", None)
    workshop.spool.refresh_from_db()
    assert workshop.spool.status == "open" and workshop.spool.remaining_g == 700
    response = client.get(reverse("order_create"), {"repeat": workshop.order_item.order_id})
    assert response.context["source"].print_material_cost == 60
    assert "60,00 ₽" in response.content.decode()


def test_good_units_drive_reserve_even_with_waste(client, workshop):
    config = workshop
    observe(config.printer_id, state(weight=80))
    job = end_job(config)
    finish(job)
    clear(client, config, "ok")
    config.order_item.refresh_from_db()
    assert config.order_item.printed == 1
    assert config.spool.item.reserved_grams() == 50
    assert StockMovement.objects.filter(kind="output").get().quantity == 1
    correct(job.stock_run.pk, 110, "Уточнение", None)
    assert config.spool.item.reserved_grams() == 50


def test_no_quality_cannot_receive_product(client, workshop):
    observe(workshop.printer_id, state(weight=50))
    finish(end_job(workshop))
    clear(client, workshop, "")
    workshop.printer.refresh_from_db()
    assert workshop.printer.awaiting_removal
    assert not StockMovement.objects.filter(kind="output").exists()


def upload(client, workshop, monkeypatch, content=b"; sample A", start=True):
    item = workshop.order_item
    src = OrderFile.objects.create(
        order=item.order,
        title="Проверенный проект",
        version=3,
        original_name="Задание.gcode",
        file=SimpleUploadedFile("src.gcode", b"; sample A"),
    )
    item.print_file = src
    item.save()
    mock = Mock()
    monkeypatch.setattr("printers.views.client_for", mock)
    write_state(workshop.printer_id, {"status": "ready"})
    response = client.post(
        reverse("printer_upload", args=[workshop.printer_id]),
        {
            "file": SimpleUploadedFile("part.gcode", content),
            "start": "on" if start else "",
            "confirm_warnings": "1",
        },
    )
    assert response.status_code == 302
    mock.return_value.upload.assert_called_once()
    return src


def test_actual_version_is_snapshot_only_after_matched_upload_and_telemetry(client, workshop, monkeypatch):
    attachment = upload(client, workshop, monkeypatch)
    assert not PrintStockRun.objects.exists()
    OrderItem.objects.filter(pk=workshop.order_item_id).update(print_file=None)
    run = observe(workshop.printer_id, state())
    assert run.source_file_id == attachment.pk and run.source_version == 3
    assert run.source_name == "Задание.gcode" and len(run.source_sha256) == 64
    attachment.delete()
    run.refresh_from_db()
    assert not run.source_file_id and run.source_version == 3
    page = client.get(reverse("order_detail", args=[workshop.order_item.order_id])).content.decode()
    assert "Задание.gcode" in page and "вложение удалено" in page
    assert (
        "Проверенный проект"
        in client.get(reverse("order_create"), {"repeat": workshop.order_item.order_id}).content.decode()
    )
    client.force_login(make_user("worker", ROLE_OPERATOR))
    assert (
        "Задание.gcode"
        not in client.get(reverse("order_detail", args=[workshop.order_item.order_id])).content.decode()
    )


@pytest.mark.parametrize("mismatch", ["bytes", "other", "old", "late", "upload_only"])
def test_name_is_not_enough_to_claim_a_version(client, workshop, monkeypatch, mismatch):
    upload(
        client,
        workshop,
        monkeypatch,
        b"; sample B" if mismatch == "bytes" else b"; sample A",
        mismatch != "upload_only",
    )
    first = state(elapsed=500 if mismatch == "late" else 0)
    if mismatch == "other":
        first["job"]["filename"] = "other.gcode"
    if mismatch == "old":
        workshop.refresh_from_db()
        workshop.pending_launch["sent_at"] -= 130
        workshop.save()
    run = observe(workshop.printer_id, first)
    assert run.source_file_id is None and not run.source_version
    workshop.refresh_from_db()
    assert not workshop.pending_launch


@pytest.mark.parametrize("operation", ["upload", "file_delete", "file_rename"])
def test_replacing_file_before_first_observation_invalidates_version(
    client, workshop, monkeypatch, operation
):
    upload(client, workshop, monkeypatch)
    if operation == "upload":
        data = {"file": SimpleUploadedFile("part.gcode", b"; sample B"), "confirm_warnings": "1"}
    elif operation == "file_delete":
        data = {"path": "part.gcode"}
    else:
        data = {"path": "replacement.gcode", "new_name": "part.gcode"}
    response = client.post(reverse("printer_" + operation, args=[workshop.printer_id]), data)
    assert response.status_code == 302
    run = observe(workshop.printer_id, state())
    assert run.source_version is None


def test_unrelated_file_change_keeps_launch(client, workshop, monkeypatch):
    upload(client, workshop, monkeypatch)
    client.post(reverse("printer_file_delete", args=[workshop.printer_id]), {"path": "other.gcode"})
    assert observe(workshop.printer_id, state()).source_version == 3


def test_stock_setup_cannot_promise_output_without_spool(client, workshop):
    form = client.post(
        reverse("stock_setup", args=[workshop.printer_id]),
        {"output_item": workshop.output_item_id, "output_quantity": 1},
    ).context["form"]
    assert "Выберите катушку" in str(form.errors["spool"])
    workshop.refresh_from_db()
    assert workshop.spool_id


def manual_data(config, **extra):
    config.printer.profile_id = "manual"
    config.printer.enabled = False
    config.printer.save()
    return {
        "request_id": str(uuid4()),
        "filename": "Левая панель",
        "duration": "30",
        "weight": "50",
        "result": "completed",
        "setup": f"{config.spool_id}/{config.order_item_id}/{config.output_item_id}/1",
        **extra,
    }


@pytest.mark.parametrize("result", ["completed", "error", "cancelled"])
def test_manual_form_posts_actual_grams_once(client, workshop, result):
    data = manual_data(workshop, result=result)
    url = reverse("printer_manual", args=[workshop.printer_id])
    for _ in range(2):
        assert client.post(url, data).status_code == 302
    assert workshop.printer.jobs.count() == 1 and workshop.printer.print_seconds == 1800
    assert StockMovement.objects.get().quantity == -50
    assert workshop.spool.item.reserved_grams() == 100
    workshop.printer.refresh_from_db()
    assert workshop.printer.awaiting_removal == (result == "completed")
    if result == "completed":
        clear(client, workshop, "ok")
        assert workshop.spool.item.reserved_grams() == 50
        assert StockMovement.objects.filter(kind="output").count() == 1
    else:
        assert not StockMovement.objects.filter(kind="output").exists()


@pytest.mark.parametrize("change", [{"weight": "1000"}, {"setup": "0"}, {"weight": ""}])
def test_bad_manual_form_rolls_back_whole_record(client, workshop, change):
    data = manual_data(workshop, **change)
    assert client.post(reverse("printer_manual", args=[workshop.printer_id]), data).status_code == 200
    assert not PrintJob.objects.exists() and not StockMovement.objects.exists()
    assert workshop.spool.item.reserved_grams() == Decimal("100")


def test_operating_rights_and_printer_level_are_both_required(client, workshop, monkeypatch):
    p = workshop.printer
    driver = Mock()
    monkeypatch.setattr("printers.views.client_for", driver)
    for level in ("observe", "light", "operate"):
        p.access_level = level
        p.save()
        write_state(p.pk, {"status": "ready", "light": True})
        assert view_state(p, {"status": "ready", "light": True})["light"] is True
        for action in ("printer_start", "printer_upload", "printer_file_delete", "printer_file_rename"):
            response = client.post(
                reverse(action, args=[p.pk]),
                {
                    "file": SimpleUploadedFile("part.gcode", b"G28"),
                    "filename": "part.gcode",
                    "start": "on",
                    "confirm": "1",
                    "path": "part.gcode",
                    "new_name": "new.gcode",
                },
            )
            assert response.status_code == 302
        if level != "operate":
            write_state(p.pk, {"status": "printing"})
            for action in ("pause", "cancel", "heaters_off"):
                client.post(reverse("printer_command", args=[p.pk, action]))
        if level == "observe":
            client.post(reverse("printer_light", args=[p.pk, "off"]))
    driver.assert_not_called()
    client.force_login(make_user("mgr", ROLE_MANAGER))
    assert client.post(reverse("printer_light", args=[p.pk, "off"])).status_code == 403
    driver.assert_not_called()


def test_dashboard_search_and_red_alerts_agree(client, workshop):
    p = workshop.printer
    p.zone = "Северный цех"
    p.save()
    workshop.delete()
    write_state(p.pk, state())
    for name in ("printer_tiles", "dashboard"):
        response = client.get(reverse(name), {"q": "сЕвеР", "f": "error"})
        assert response.context["items"][0]["printer"] == p
        assert response.context["attention"][0]["printer"] == p
        assert response.context["filter"] == "error"
        assert not client.get(reverse(name), {"q": "юг"}).context["items"]
