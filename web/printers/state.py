"""Живое состояние принтеров: коллектор пишет его в кэш (Redis), веб читает."""

import logging
import time
from datetime import timedelta

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from .drivers import base

STATE_TTL = 30  # сек: если коллектор молчит дольше, принтер считается без связи
log = logging.getLogger(__name__)

STATUS_COLORS = {
    base.OFFLINE: "--st-off",
    base.READY: "--st-idle",
    base.PRINTING: "--st-print",
    base.PAUSED: "--st-pause",
    base.ERROR: "--st-err",
    base.FINISHED: "--st-done",
    base.MAINTENANCE: "--st-maint",
    base.SELF_TEST: "--st-idle",
    base.MANUAL: "--st-maint",
}


def _key(printer_id):
    return f"printer:state:{printer_id}"


def write_state(printer_id, state):
    _persist_faults(printer_id, state)
    cache.set(_key(printer_id), state, timeout=STATE_TTL)


def _persist_faults(printer_id, state):
    """Latch reported printer faults in the database until a user acknowledges them."""
    from .models import PrinterFault

    messages = list(
        dict.fromkeys(
            str(item).strip()
            for item in state.get("faults") or []
            if str(item).strip() and base.show_fault_on_dashboard(item)
        )
    )
    message = str(state.get("message") or "").strip()
    if (
        state.get("status") == base.ERROR
        and base.show_fault_on_dashboard(message)
        and message not in messages
    ):
        messages.append(message)

    try:
        now = timezone.now()
        with transaction.atomic():
            active_rows = list(
                PrinterFault.objects.select_for_update().filter(printer_id=printer_id, active=True)
            )
            active_by_message = {fault.message: fault for fault in active_rows}
            for fault in active_rows:
                if fault.message not in messages:
                    fault.active = False
                    fault.save(update_fields=["active"])
            for text in messages:
                fault = active_by_message.get(text)
                if fault is None:
                    PrinterFault.objects.create(printer_id=printer_id, message=text)
                elif fault.last_seen < now - timedelta(seconds=20):
                    fault.last_seen = now
                    fault.save(update_fields=["last_seen"])
    except Exception:  # noqa: BLE001 — Redis state must still update if DB fault logging fails
        log.exception("Could not persist printer faults for printer %s", printer_id)


def read_state(printer_id):
    return cache.get(_key(printer_id))


def read_states(printer_ids):
    keys = {_key(pk): pk for pk in printer_ids}
    found = cache.get_many(list(keys))
    return {keys[k]: v for k, v in found.items()}


def light_available(printer, state):
    return printer.can("light") and _light_connected(printer, state)


def _light_connected(printer, state):
    if not printer.profile or not printer.profile.can("light"):
        return False
    # У K1C свет работает по отдельному протоколу даже без Klipper.
    if printer.profile.driver != "moonraker" or printer.profile.light_native_port:
        return True
    return bool(state and state.get("status") != base.OFFLINE and state.get("klippy_ready", True))


def view_state(printer, state=None):
    """Состояние для шаблонов: единая модель + признаки из БД («ждёт снятия»)."""
    if printer.is_manual:
        state = {**base.offline_state(), "status": base.MANUAL}
    state = dict(state or base.offline_state())
    pending = []
    acknowledged_active = set()
    if printer.pk is not None:
        pending = list(
            printer.fault_events.filter(acknowledged_at__isnull=True).values_list("message", flat=True)
        )
        acknowledged_active = set(
            printer.fault_events.filter(acknowledged_at__isnull=False, active=True).values_list(
                "message", flat=True
            )
        )
    current = [
        str(item)
        for item in state.get("faults") or []
        if str(item) not in acknowledged_active and base.show_fault_on_dashboard(item)
    ]
    state["faults"] = list(dict.fromkeys(pending + current))
    if state.get("message") in acknowledged_active or not base.show_fault_on_dashboard(state.get("message")):
        state["message"] = ""
    filament = state.get("filament")
    if not isinstance(filament, dict):
        filament = {"present": None, "enabled": None}
    state["filament"] = filament
    status = state.get("status", base.OFFLINE)
    state["awaiting_removal"] = printer.awaiting_removal and status not in (base.PRINTING, base.PAUSED)
    state["filament_warning"] = (
        "Реакция на отсутствие нити отключена в прошивке. Наличие нити и защита от обрыва — разные показания."
        if filament.get("enabled") is False and status == base.PRINTING
        else ""
    )
    if status in (base.READY, base.MANUAL) and printer.awaiting_removal:
        status = base.FINISHED
    state["status"] = status
    state["stock_warning"] = ""
    if printer.pk is not None:
        from core.stock_models import PrinterStockSetup, PrintStockRun

        active_print = status in (base.PRINTING, base.PAUSED)
        if (
            active_print
            and not PrinterStockSetup.objects.filter(printer=printer, spool__isnull=False).exists()
        ):
            state["stock_warning"] = "Автосписание не настроено: выберите катушку в «Катушка и выпуск»."
        elif active_print:
            run = PrintStockRun.objects.filter(printer=printer, state="active").first()
            if run and run.issue:
                state["stock_warning"] = run.issue
        if not state["stock_warning"]:
            state["stock_warning"] = (
                PrintStockRun.objects.filter(printer=printer, state="pending")
                .exclude(issue="")
                .order_by("-started_at")
                .values_list("issue", flat=True)
                .first()
                or ""
            )
    state["label"] = base.STATUS_LABELS.get(status, status)
    state["color"] = STATUS_COLORS.get(status, "--st-off")
    state["age"] = time.time() - float(state.get("updated") or 0)
    # Нагрев без печати: например, макрос отмены на принтере оборвался и не выключил нагреватели.
    names = {"nozzle": "сопло", "bed": "стол", "chamber": "камера"}
    temps = state.get("temps") or {}
    state["heating_idle"] = []
    if status not in (base.PRINTING, base.PAUSED, base.OFFLINE, base.SELF_TEST):
        state["heating_idle"] = [
            f"{names[k]} {round(v[1])} °C"
            for k, v in temps.items()
            if k in names and v and float(v[1] or 0) > 0
        ]
    job = state.get("job")
    if job:
        job = state["job"] = dict(job)
        progress = job.get("progress")
        job["percent"] = round(float(progress) * 100) if progress is not None else None
        total_g = job.get("filament_g_total")
        job["filament_g_now"] = round(total_g * float(progress)) if total_g and progress is not None else None
    # Модели без живого статуса света (K1C: свет только отдельной командой, не в телеметрии) —
    # последняя отправленная команда, пока принтер не скажет точнее.
    state["light_available"] = light_available(printer, state)
    if not _light_connected(printer, state):
        state["light"] = None
    elif state.get("light") is None and printer.light_hint is not None and not printer.profile.light_object:
        state["light"] = printer.light_hint
    return state


def fmt_duration(seconds):
    if seconds is None:
        return "—"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m = rem // 60
    return f"{h} ч {m:02d} мин" if h else f"{m} мин"
