"""Страницы склада, видимость данных и действия по правам."""

from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from accounts.roles import ROLE_ADMIN, ROLE_MANAGER, ROLE_OPERATOR
from core.models import OrderItem, StockGroup, StockItem
from core.stock_models import PrinterStockSetup, PrintStockRun, Spool, StockDocument, StockMovement
from printers.models import Printer
from tests.test_crm import make_order
from tests.test_stock import make_user

pytestmark = pytest.mark.django_db


@pytest.fixture
def spool():
    group = StockGroup.objects.create(name="Пластик")
    item = StockItem.objects.create(
        group=group, name="PETG", unit="г", quantity=150, min_quantity=75, purchase_price=1370
    )
    return Spool.objects.create(item=item, code="КТ-1", nominal_g=750, remaining_g=150, purchase_price=1450)


def test_detail_and_reorder_match_available_stock_with_linked_run(client, spool):
    client.force_login(make_user("manager", ROLE_MANAGER))
    order_item = OrderItem.objects.create(
        order=make_order(), name="Крышка", quantity=2, unit_weight_g=50, plastic=spool.item
    )
    printer = Printer.objects.create(
        name="Стенд", profile_id="qidi_q1_pro", host="example.invalid", port=7125
    )
    PrintStockRun.objects.create(
        printer=printer,
        spool=spool,
        order_item=order_item,
        started_at=timezone.now(),
        filename="part.gcode",
        estimated_g=50,
    )
    detail = client.get(reverse("stock_item_detail", args=[spool.item_id]))
    assert detail.status_code == 200
    assert detail.context["reserved"] == 100
    assert detail.context["available"] == 50
    assert detail.context["low"]
    assert 'id="reserve"' in detail.content.decode()
    for tab in ("balances", "reorder"):
        page = client.get(reverse("stock"), {"tab": tab})
        assert page.context["rows"] == [
            {"item": spool.item, "reserved": Decimal("100"), "available": Decimal("50"), "low": True}
        ]
        assert "#reserve" in page.content.decode()


@pytest.mark.parametrize(
    ("role", "allowed"),
    [
        (ROLE_OPERATOR, {"writeoff"}),
        (ROLE_MANAGER, {"income"}),
        (ROLE_ADMIN, {"writeoff", "income", "count"}),
    ],
)
def test_draft_buttons_match_post_permissions_and_operation_choices(client, spool, role, allowed):
    user = make_user("staff", role)
    client.force_login(user)
    docs = [
        StockDocument.objects.create(
            item=spool.item, spool=spool, kind=kind, quantity=5, unit="г", reason=kind, created_by=user
        )
        for kind in ("income", "writeoff", "count")
    ]
    content = client.get(reverse("stock"), {"tab": "documents"}).content.decode()
    form = client.get(reverse("stock_operation")).context["form"]
    assert {kind for kind, _ in form.fields["kind"].choices} == allowed
    for doc in docs:
        action = reverse("stock_document_post", args=[doc.pk])
        assert (action in content) == (doc.kind in allowed)
        if doc.kind not in allowed:
            assert client.post(action).status_code == 403
    assert not StockMovement.objects.exists()


def test_unpostable_spool_pair_cannot_be_saved_as_draft(client, spool):
    client.force_login(make_user("operator", ROLE_OPERATOR))
    other = StockItem.objects.create(group=spool.item.group, name="ABS", unit="г")
    url = reverse("stock_operation")
    initial = client.get(url, {"item": spool.item_id})
    assert str(initial.context["form"]["item"].value()) == str(spool.item_id)
    assert f'data-item="{spool.item_id}"' in initial.content.decode()
    data = {"kind": "writeoff", "quantity": "10", "reason": "Проверка", "save": "draft"}
    for item_id, spool_id in [(spool.item_id, ""), (other.pk, spool.pk)]:
        result = client.post(url, {**data, "item": item_id, "spool": spool_id})
        assert "spool" in result.context["form"].errors
    assert not StockDocument.objects.exists()
    draft = client.post(url, {**data, "item": spool.item_id, "spool": spool.pk})
    assert draft.url == reverse("stock", query={"tab": "documents"})
    assert not StockMovement.objects.exists()
    doc = StockDocument.objects.get()
    result = client.post(reverse("stock_document_post", args=[doc.pk]), follow=True)
    assert "Проверка" in result.content.decode()
    assert StockMovement.objects.get().quantity == -10
    spool.refresh_from_db()
    spool.item.refresh_from_db()
    assert spool.remaining_g == spool.item.quantity == 140


@pytest.mark.parametrize(("role", "priced"), [(ROLE_OPERATOR, False), (ROLE_MANAGER, True)])
def test_purchase_and_print_costs_follow_role(client, spool, role, priced):
    client.force_login(make_user("staff", role))
    printer = Printer.objects.create(
        name="Стенд", profile_id="qidi_q1_pro", host="example.invalid", port=7125
    )
    PrintStockRun.objects.create(
        printer=printer,
        spool=spool,
        started_at=timezone.now(),
        filename="part.gcode",
        state="settled",
        consumed_g=10,
        price_per_g=12,
    )
    for tab in ("balances", "spools", "prints"):
        content = client.get(reverse("stock"), {"tab": tab}).content.decode()
        assert ("₽" in content) == priced
        assert spool.code in content or spool.item.name in content
    detail = client.get(reverse("stock_item_detail", args=[spool.item_id])).content.decode()
    assert ("₽" in detail) == priced
    assert "Документ склада" in detail


def test_manual_setup_shows_message_without_disclosing_client_or_prices(client):
    printer = Printer.objects.create(name="Вручную", profile_id="manual", port=1, enabled=False)
    order = make_order()
    item = OrderItem.objects.create(order=order, name="Крышка", quantity=2)
    url = reverse("stock_setup", args=[printer.pk])
    client.force_login(make_user("operator", ROLE_OPERATOR))
    page = client.get(url).content.decode()
    assert "После печати внесите время и вес в карточке" in page
    assert "Ручное внесение после печати" in client.get(reverse("stock"), {"tab": "prints"}).content.decode()
    assert f"Изделие #{item.pk} · {item.name}" in page
    assert order.client.name not in page and order.number not in page and "₽" not in page
    client.force_login(make_user("admin", ROLE_ADMIN))
    admin_page = client.get(url).content.decode()
    assert f"{order.number} · {item.name}" in admin_page
    assert order.client.name not in admin_page


def test_order_requires_spool_and_saved_setup_clears_previous_launch(client, spool, monkeypatch):
    client.force_login(make_user("operator", ROLE_OPERATOR))
    monkeypatch.setattr("printers.state.read_state", lambda pk: {"status": "ready"})
    printer = Printer.objects.create(
        name="Стенд", profile_id="qidi_q1_pro", host="example.invalid", port=7125
    )
    setup = PrinterStockSetup.objects.create(printer=printer, pending_launch={"filename": "old.gcode"})
    item = OrderItem.objects.create(order=make_order(), name="Крышка", quantity=2, plastic=spool.item)
    output = StockItem.objects.create(group=spool.item.group, name="Крышка", finished_product=True)
    url = reverse("stock_setup", args=[printer.pk])
    data = {"order_item": item.pk, "output_item": output.pk, "output_quantity": 2}
    result = client.post(url, data)
    assert "spool" in result.context["form"].errors
    setup.refresh_from_db()
    assert setup.pending_launch == {"filename": "old.gcode"}
    assert client.post(url, {**data, "spool": spool.pk}).status_code == 302
    setup.refresh_from_db()
    assert setup.pending_launch == {}
    assert setup.spool_id == spool.pk and setup.order_item_id == item.pk


def test_archived_spool_keeps_material_visible_but_cannot_be_edited(client, spool):
    client.force_login(make_user("manager", ROLE_MANAGER))
    StockItem.objects.filter(pk=spool.item_id).update(is_archived=True)
    url = reverse("stock_spool_edit", args=[spool.pk])
    content = client.get(url).content.decode()
    assert spool.item.name in content and "восстановите позицию" in content
    result = client.post(url, {"code": "КТ-2", "tare_g": "70", "location": "Полка", "status": "open"})
    assert "item" in result.context["form"].errors
    spool.refresh_from_db()
    assert spool.code == "КТ-1"
