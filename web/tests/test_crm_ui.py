"""Поиск, предварительный просмотр и создание повтора через обычные URL CRM."""

from datetime import date
from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from accounts.roles import ROLE_MANAGER, ROLE_OPERATOR
from core.models import (
    AuditLog,
    ContactPerson,
    Order,
    OrderFile,
    OrderStatus,
    WorkStage,
)
from core.stock_models import PrinterStockSetup, PrintStockRun, Spool, StockMovement
from printers.models import Printer

from .test_crm import make_client, make_item, make_order, make_plastic, make_user

pytestmark = pytest.mark.django_db


@pytest.fixture
def manager(client, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    user = make_user("manager", ROLE_MANAGER)
    client.force_login(user)
    return user


def attachment(order, version):
    name = f"cover part {version}.gcode"
    return order.files.create(
        title="Крышка",
        version=version,
        file=SimpleUploadedFile(name, f"revision {version}".encode()),
        original_name=name,
    )


def preview(client, order):
    url = f"{reverse('order_create')}?repeat={order.pk}"
    page = client.get(url)
    assert page.status_code == 200
    data = {
        "title": "Второй тираж",
        "price": "1300",
        "tax_percent": "6",
        "confirm_repeat": page.context["repeat_token"],
    }
    return page.content.decode(), url, data


def test_repeat_preview_and_copy_selected_versions_only(client, manager):
    customer = make_client()
    contact = ContactPerson.objects.create(client=customer, name="Тестовый контакт")
    order = make_order(
        customer, price="1200", contact=contact, tax_percent=Decimal("6"), deadline=date(2025, 1, 1)
    )
    order.status = OrderStatus.objects.filter(is_final=True).first()
    order.save()
    order.payments.create(amount=500)
    order.cost_lines.create(amount=100)
    order.checklist.create(title="Прежний этап", done=True)
    chosen = attachment(order, 2)
    attachment(order, 3)
    stock = make_plastic()
    make_item(order, stock, print_file=chosen, printed=4, stock_accounted_g=200)
    make_item(order, stock, print_file=chosen)
    body, url, data = preview(client, order)
    assert "Прежняя цена для клиента" in body and "1200,00" in body
    assert "Прежняя себестоимость" in body and "172,00" in body
    assert chosen.filename in body and "cover part 3" not in body
    assert Order.objects.count() == 1 and OrderFile.objects.count() == 2
    assert not PrintStockRun.objects.exists() and stock.reserved_grams() == 0

    response = client.post(url, {**data, "contact": contact.pk})
    assert response.status_code == 302
    saved = Order.objects.exclude(pk=order.pk).get()
    assert response.url == reverse("order_detail", args=[saved.pk])
    assert saved.number != order.number and saved.created_by == manager
    assert saved.client == customer and saved.contact == contact
    assert saved.price == 1300 and saved.cost_total == 78  # Только налог нового заказа.
    assert saved.status == OrderStatus.first() and saved.deadline is None and saved.paid == 0
    assert not saved.cost_lines.exists() and saved.checklist_progress == (0, WorkStage.objects.count())
    assert saved.events.filter(text__contains=order.number).exists()
    assert AuditLog.objects.get(action=AuditLog.Action.ORDER_CREATE).details["repeat_of"] == order.number
    copy = saved.files.get()
    assert copy.file.name != chosen.file.name and copy.filename == chosen.filename and copy.version == 2
    assert saved.items.filter(print_file=copy, printed=0, stock_accounted_g=0, unit_price=100).count() == 2
    assert not StockMovement.objects.exists() and not PrintStockRun.objects.exists()
    assert stock.reserved_grams() == 1000
    client.post(reverse("file_delete", args=[chosen.pk]))
    download = client.get(reverse("file_download", args=[copy.pk]))
    assert b"".join(download.streaming_content) == b"revision 2"


def test_repeat_needs_current_preview(client, manager):
    order = make_order()
    item = make_item(order, print_file=attachment(order, 1))
    _, url, data = preview(client, order)
    item.print_file = attachment(order, 2)
    item.save()
    result = client.post(url, data)
    assert "Состав заказа изменился" in result.content.decode()
    assert Order.objects.count() == 1 and OrderFile.objects.count() == 2


def test_repeat_missing_attachment_creates_nothing(client, manager):
    order = make_order()
    file = attachment(order, 1)
    make_item(order, print_file=file)
    _, url, data = preview(client, order)
    file.file.storage.delete(file.file.name)
    assert "Файл недоступен" in client.post(url, data).content.decode()
    assert Order.objects.count() == OrderFile.objects.count() == 1


def test_repeat_storage_failure_rolls_back_first_copy(client, manager, tmp_path, monkeypatch):
    order = make_order()
    make_item(order, print_file=attachment(order, 1))
    second = attachment(order, 2)
    make_item(order, print_file=second)
    _, url, data = preview(client, order)
    previous_files = set(tmp_path.rglob("*.gcode"))
    storage = second.file.storage
    original_open = storage.open

    def fail_second(name, *args, **kwargs):
        if name == second.file.name:
            raise OSError
        return original_open(name, *args, **kwargs)

    monkeypatch.setattr(storage, "open", fail_second)
    assert "Не удалось скопировать" in client.post(url, data).content.decode()
    assert Order.objects.count() == 1 and OrderFile.objects.count() == 2
    assert set(tmp_path.rglob("*.gcode")) == previous_files


def test_archived_customer_cannot_be_substituted_on_repeat(client, manager):
    other = make_client("Другой клиент")
    order = make_order()
    order.client.is_archived = True
    order.client.save()
    body, url, data = preview(client, order)
    assert "восстановите клиента" in body
    assert client.post(url, {**data, "client": other.pk}).status_code == 200
    assert Order.objects.count() == 1


def test_operator_cannot_repeat_or_find_by_filename(client, manager):
    order = make_order()
    make_item(order, print_file=attachment(order, 1))
    _, url, data = preview(client, order)
    client.force_login(make_user("operator", ROLE_OPERATOR))
    assert client.get(url).status_code == client.post(url, data).status_code == 403
    assert not client.get(reverse("orders"), {"q": "cover part"}).context["page"].object_list
    body = client.get(reverse("order_detail", args=[order.pk])).content.decode()
    assert "Повторить заказ" not in body and order.client.name not in body
    assert Order.objects.count() == 1


def test_search_original_filename_title_legacy_and_closed(client, manager):
    order = make_order()
    add_file = reverse("file_add", args=[order.pk])
    for version in (1, 2):
        upload = SimpleUploadedFile("exact name.stl", b"test")
        assert client.post(add_file, {"title": "Мой проект", "file": upload}).status_code == 302
        assert order.files.get(version=version).original_name == "exact name.stl"
    order.files.create(title="Прежний", file="orders/2025/10/legacy.stl")
    listing = reverse("orders")
    for query in ("exact name", "Мой проект", "legacy.stl"):
        page = client.get(listing, {"q": query}).context["page"]
        assert list(page) == [order]
    order.status = OrderStatus.objects.filter(is_final=True).first()
    order.save()
    hidden = client.get(listing, {"q": "exact name"})
    assert hidden.context["closed_matches"] == 1 and not hidden.context["page"]
    assert "closed=1" in hidden.content.decode()
    assert list(client.get(listing, {"q": "exact name", "closed": "1"}).context["page"]) == [order]


def test_item_upload_remembers_original_filename(client, manager):
    order = make_order()
    upload = SimpleUploadedFile("part 5.gcode", b";TIME:123")
    data = {"name": "Планка", "quantity": 1, "unit_price": 0, "new_file": upload}
    assert client.post(reverse("item_create", args=[order.pk]), data).status_code == 302
    assert order.items.get().print_file.original_name == "part 5.gcode"


def test_source_version_and_last_unverified_run_are_distinct(client, manager):
    order = make_order()
    first, selected = attachment(order, 1), attachment(order, 2)
    stock = make_plastic()
    item = make_item(order, stock, print_file=selected)
    spool = Spool.objects.create(item=stock, code="A", nominal_g=1000, remaining_g=900)
    printer = Printer.objects.create(name="Стенд", profile_id="manual", port=1, enabled=False)
    run = {"printer": printer, "order_item": item, "state": "settled", "spool": spool}
    PrintStockRun.objects.create(
        **run,
        filename="on-device.gcode",
        started_at=timezone.now(),
        source_file=first,
        source_title="Прежний макет",
        source_name="confirmed.gcode",
        source_version=1,
    )
    PrintStockRun.objects.create(**run, filename="unknown.gcode", started_at=timezone.now())
    body, url, data = preview(client, order)
    for text in (
        "версия не подтверждена",
        "Файл запуска отличается",
        "on-device.gcode",
        "unknown.gcode",
        selected.filename,
    ):
        assert text in body
    assert client.post(url, data).status_code == 302
    assert Order.objects.exclude(pk=order.pk).get().files.get().version == 2
    client.post(reverse("file_delete", args=[first.pk]))
    for query in ("Прежний макет", "confirmed.gcode", "on-device.gcode"):
        assert list(client.get(reverse("orders"), {"q": query}).context["page"]) == [order]
    client.force_login(make_user("operator", ROLE_OPERATOR))
    assert "confirmed.gcode" not in client.get(reverse("order_detail", args=[order.pk])).content.decode()
    assert not client.get(reverse("orders"), {"q": "on-device.gcode"}).context["page"]


def test_in_use_item_stays_visible_on_delete(client, manager):
    order = make_order()
    item = make_item(order)
    printer = Printer.objects.create(name="Стенд", profile_id="manual", port=1, enabled=False)
    PrinterStockSetup.objects.create(printer=printer, order_item=item)
    response = client.post(reverse("item_delete", args=[item.pk]), follow=True)
    assert "Нельзя удалить изделие" in response.content.decode() and order.items.exists()


def test_stale_manual_counter_cannot_overwrite_new_progress(client, manager):
    stock = make_plastic("1000", unit="г")
    item = make_item(make_order(), stock)
    url = reverse("item_printed", args=[item.pk])
    client.post(url, {"printed": "2", "expected_printed": "0"})
    response = client.post(url, {"printed": "1", "expected_printed": "0"}, follow=True)
    assert "Количество уже изменилось" in response.content.decode()
    item.refresh_from_db()
    stock.refresh_from_db()
    assert item.printed == 2 and stock.quantity == 900
