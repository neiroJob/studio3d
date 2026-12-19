from decimal import Decimal

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from accounts.roles import has_right, right_required, user_rights
from printers.models import Printer

from . import audit
from .models import StockGroup, StockItem
from .stock import correct, post_document, receive_spool
from .stock_forms import CorrectionForm, MovementForm, SpoolForm, StockSetupForm
from .stock_models import PrinterStockSetup, PrintStockRun, Spool, StockDocument, StockMovement

DOCUMENT_RIGHTS = {"income": "stock_income", "writeoff": "stock_writeoff", "count": "studio_settings"}


def _balance(item):
    """Единый расчёт для списка, пополнения и карточки позиции."""
    reserved = item.reserved_grams() / item.grams_per_unit if item.grams_per_unit else Decimal("0")
    available = item.quantity - reserved
    return {
        "item": item,
        "reserved": reserved,
        "available": available,
        "low": item.min_quantity is not None and available < item.min_quantity,
    }


def _price_access(rights):
    can_view_cost = bool({"orders_full", "reports_cost"} & rights)
    return {"can_view_cost": can_view_cost, "can_view_purchase": can_view_cost or "stock_income" in rights}


def _stock_tab(tab):
    return redirect(reverse("stock", query={"tab": tab}))


def form_page(request, form, title, tab, hint, *, draftable=False):
    return render(
        request,
        "core/stock_operation.html",
        {"form": form, "title": title, "tab": tab, "hint": hint, "draftable": draftable},
    )


@right_required("stock_income", "stock_writeoff")
def item_detail(request, pk):
    item = get_object_or_404(StockItem.objects.select_related("group"), pk=pk)
    return render(
        request,
        "core/stock_item_detail.html",
        {
            **_balance(item),
            **_price_access(user_rights(request.user)),
            "spools": item.spools.all(),
            "orders": item.order_items.filter(order__status__is_final=False),
            "runs": PrintStockRun.objects.filter(spool__item=item, state="active").select_related(
                "printer", "spool"
            ),
            "movements": item.movements.select_related("spool", "created_by")[:100],
        },
    )


@right_required("stock_income")
def spool_add(request):
    form = SpoolForm(request.POST or None, initial={"item": request.GET.get("item")})
    if request.method == "POST" and form.is_valid():
        try:
            spool = receive_spool(form.save(commit=False), request.user, form.cleaned_data["opening"])
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            audit.log(request, "stock_spool_income", target=spool.code)
            messages.success(request, "Катушка зарегистрирована. Вес учтён на складе.")
            return _stock_tab("spools")
    return form_page(
        request,
        form,
        "Приход / начальная регистрация катушки",
        "spools",
        "Если пластик уже учтён на складе, отметьте «Распределить старый остаток». "
        "Иначе вес пластика прибавится к остатку позиции.",
    )


@right_required("stock_income")
def spool_edit(request, pk):
    spool = get_object_or_404(Spool, pk=pk)
    form = SpoolForm(request.POST or None, instance=spool)
    for name in ("item", "nominal_g", "remaining_g", "purchase_price"):
        form.fields[name].disabled = True
    form.fields.pop("opening")
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            current = Spool.objects.select_for_update().get(pk=pk)
            # Не сохраняем старый вес, который мог измениться в коллекторе.
            Spool.objects.filter(pk=pk).update(
                code=form.cleaned_data["code"],
                tare_g=form.cleaned_data["tare_g"],
                location=form.cleaned_data["location"],
                status=current.status_for_balance(form.cleaned_data["status"]),
            )
            audit.log(request, "stock_spool_update", target=spool.code)
        messages.success(request, "Катушка обновлена.")
        return _stock_tab("spools")
    return form_page(
        request,
        form,
        f"Катушка {spool.code}",
        "spools",
        "Можно изменить номер, место хранения, тару и состояние. Вес пластика меняется документом.",
    )


@right_required("print_control")
def setup(request, pk):
    printer = get_object_or_404(Printer, pk=pk)
    instance = PrinterStockSetup.objects.filter(printer=printer).first() or PrinterStockSetup(printer=printer)
    form = StockSetupForm(request.POST or None, instance=instance)
    # Оператору не раскрываем список клиентов и заказов через подписи ModelChoice.
    if "orders_full" not in user_rights(request.user):
        form.fields["order_item"].label_from_instance = lambda item: f"Изделие #{item.pk} · {item.name}"
    else:
        field = form.fields["order_item"]
        field.queryset = field.queryset.select_related("order")
        field.label_from_instance = lambda item: f"{item.order.number} · {item.name} (#{item.pk})"
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            Printer.objects.select_for_update().get(pk=pk)
            if PrintStockRun.objects.filter(printer=printer, state="active").exists():
                form.add_error(None, "Принтер уже печатает: привязка заблокирована.")
            else:
                spool = form.cleaned_data["spool"]
                if spool:
                    Spool.objects.select_for_update().get(pk=spool.pk)
                if spool and PrinterStockSetup.objects.filter(spool=spool).exclude(printer=printer).exists():
                    form.add_error("spool", "Катушка уже установлена на другой принтер.")
                else:
                    PrinterStockSetup.objects.update_or_create(
                        printer=printer, defaults={**form.cleaned_data, "pending_launch": {}}
                    )
                    audit.log(request, "printer_stock_setup", target=printer.name)
                    return redirect("printer_detail", pk=pk)
    return form_page(
        request,
        form,
        f"{printer.name} · катушка и выпуск на следующую печать",
        "prints",
        "После печати внесите время и вес в карточке. "
        "С установленной катушкой расход спишется при записи, выпуск — при приёмке."
        if printer.is_manual
        else "Настройка действует до изменения. Без катушки автоматического списания и выпуска нет.",
    )


@right_required("stock_income", "stock_writeoff")
def operation(request):
    form = MovementForm(request.POST or None, initial={"item": request.GET.get("item")})
    rights = user_rights(request.user)
    form.fields["kind"].choices = [c for c in form.fields["kind"].choices if DOCUMENT_RIGHTS[c[0]] in rights]
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        try:
            with transaction.atomic():
                doc = StockDocument.objects.create(**data, unit=data["item"].unit, created_by=request.user)
                if request.POST.get("save") != "draft":
                    post_document(doc.pk, request.user)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            audit.log(request, "stock_document", target=str(doc), kind=data["kind"])
            messages.success(
                request,
                "Черновик сохранён."
                if request.POST.get("save") == "draft"
                else "Документ проведён. Остаток обновлён.",
            )
            return _stock_tab("documents")
    return form_page(
        request,
        form,
        "Документ склада",
        "documents",
        "Черновик можно провести позже на вкладке «Документы». Проведение сразу изменит остаток.",
        draftable=True,
    )


@right_required("stock_income", "stock_writeoff")
@require_POST
def document_post(request, pk):
    doc = get_object_or_404(StockDocument, pk=pk)
    required = DOCUMENT_RIGHTS[doc.kind]
    if not has_right(request.user, required):
        from django.http import HttpResponseForbidden

        return HttpResponseForbidden("Нет права на проведение этой операции.")
    try:
        movement = post_document(pk, request.user)
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    else:
        messages.success(request, f"Документ №{doc.pk} проведён. Запись в журнале №{movement.pk}.")
    return _stock_tab("documents")


@right_required("studio_settings")
def correction(request, pk):
    run = get_object_or_404(PrintStockRun, pk=pk)
    form = CorrectionForm(request.POST or None, initial={"weight": run.consumed_g})
    if request.method == "POST" and form.is_valid():
        try:
            correct(run.pk, form.cleaned_data["weight"], form.cleaned_data["reason"], request.user)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            audit.log(
                request, "stock_print_correction", target=run.filename, grams=str(form.cleaned_data["weight"])
            )
            messages.success(request, "Расход печати уточнён.")
            return _stock_tab("prints")
    return form_page(
        request,
        form,
        f"Расход печати «{run.filename}»",
        "prints",
        f"{run.printer.name} · {run.spool.code}. Укажите итоговый вес. Склад учтёт только разницу.",
    )


@right_required("stock_income", "stock_writeoff")
def stock(request):
    tab = request.GET.get("tab", "balances")
    if tab not in {"balances", "spools", "documents", "prints", "reorder", "groups"}:
        tab = "balances"
    rights = user_rights(request.user)
    query = request.GET.get("q", "").strip()
    selected_group = request.GET.get("group", "")
    archived = request.GET.get("archive") == "1"
    rows = []
    groups = StockGroup.objects.all()
    if tab == "groups":
        groups = groups.annotate(item_count=Count("items")).order_by("order", "name")
    if tab in {"balances", "reorder"}:
        items = (
            StockItem.objects.select_related("group").prefetch_related("spools").filter(is_archived=archived)
        )
        if query:
            items = items.filter(name__icontains=query)
        if selected_group.isdecimal():
            items = items.filter(group_id=selected_group)
        for item in items:
            row = _balance(item)
            if tab != "reorder" or row["low"]:
                rows.append(row)

    return render(
        request,
        "core/stock.html",
        {
            "tab": tab,
            "selected_group": selected_group,
            "rows": rows,
            "query": query,
            "archived": archived,
            "groups": groups,
            "spools": Spool.objects.select_related("item", "installed_on__printer"),
            "movements": StockMovement.objects.select_related("item", "spool", "created_by")[:150],
            "drafts": StockDocument.objects.filter(movement=None).select_related("item", "spool")[:100],
            "runs": PrintStockRun.objects.select_related("printer", "spool", "job")[:100],
            "printers": Printer.objects.all(),
            "can_correct": "studio_settings" in rights,
            "postable_kinds": {kind for kind, right in DOCUMENT_RIGHTS.items() if right in rights},
            **_price_access(rights),
        },
    )
