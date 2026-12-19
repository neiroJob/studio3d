"""Локальная регистрация состоявшейся печати без сетевого драйвера."""

from datetime import timedelta
from uuid import uuid4

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.roles import has_right, right_required
from core import audit
from core.stock import record_manual_usage
from core.stock_models import PrinterStockSetup

from .models import Printer, PrintJob


class ManualEntry(forms.Form):
    request_id = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)
    setup = forms.CharField(widget=forms.HiddenInput, required=False)
    filename = forms.CharField(label="Файл или название работы", max_length=500)
    duration = forms.IntegerField(label="Время печати, мин", min_value=1, max_value=525600)
    weight = forms.DecimalField(
        label="Фактически потрачено, г", min_value=0, max_digits=10, decimal_places=2, required=False
    )
    result = forms.ChoiceField(
        label="Результат",
        choices=[("completed", "Завершена"), ("cancelled", "Отменена"), ("error", "Ошибка")],
    )

    def __init__(self, printer, data=None):
        super().__init__(data)
        config = PrinterStockSetup.objects.filter(printer=printer).first()
        self.config = config
        self.binding = ""
        if config and config.spool_id:
            self.fields["weight"].required = True
            self.binding = (
                f"{config.spool_id}/{config.order_item_id}/{config.output_item_id}/{config.output_quantity}"
            )
        self.initial["setup"] = self.binding

    def clean_setup(self):
        if self.cleaned_data["setup"] != self.binding:
            raise ValidationError("Настройка катушки или выпуска изменилась. Обновите страницу.")
        return self.binding


@transaction.atomic
def record(printer, form, user):
    data = form.cleaned_data
    key = f"manual-{data['request_id']}"
    if printer.jobs.filter(external_id=key).exists():
        return False
    if printer.awaiting_removal or printer.stock_runs.filter(state="active").exists():
        raise ValidationError("Завершите учёт предыдущей печати.")
    setup = form.config
    if setup and setup.spool_id:
        if not has_right(user, "stock_writeoff"):
            raise PermissionDenied
        if setup.spool.item.is_archived or (
            setup.order_item_id
            and (setup.order_item.plastic_id != setup.spool.item_id or setup.order_item.order.status.is_final)
        ):
            raise ValidationError("Проверьте материал и открытый заказ в «Катушка и выпуск».")
    now = timezone.now()
    seconds = data["duration"] * 60
    job = printer.jobs.create(
        external_id=key,
        filename=data["filename"],
        print_duration=seconds,
        total_duration=seconds,
        filament_g=data["weight"],
        started_at=now - timedelta(seconds=seconds),
        ended_at=now,
        status=data["result"],
    )
    if setup and setup.spool_id:
        record_manual_usage(job, setup, data["weight"], user)
    if job.status == PrintJob.Status.COMPLETED:
        printer.awaiting_removal = True
        printer.save(update_fields=["awaiting_removal"])
    return True


@require_POST
@right_required("print_plate")
@transaction.atomic
def manual_entry(request, pk):
    printer = get_object_or_404(Printer.objects.select_for_update(), pk=pk, profile_id="manual")
    form = ManualEntry(printer, request.POST)
    if form.is_valid():
        try:
            created = record(printer, form, request.user)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            if created:
                audit.log(
                    request,
                    audit.Action.MANUAL_PRINT,
                    target=printer.name,
                    filename=form.cleaned_data["filename"],
                    result=form.cleaned_data["result"],
                    grams=str(form.cleaned_data["weight"]),
                    minutes=form.cleaned_data["duration"],
                )
            messages.success(request, "Печать записана." if created else "Эта печать уже учтена.")
            return redirect("printer_detail", pk=pk)
    return render(request, "printers/manual.html", {"printer": printer, "manual_form": form})
