"""Коллектор: держит соединение с каждым принтером, пишет состояние в кэш и задания в БД.

Запуск: python manage.py run_collector (контейнер collector).
Обрыв связи с принтером не роняет сервис: каждое соединение переподключается само.
"""

import asyncio
import datetime as dt
import hashlib
import logging
import time

from asgiref.sync import sync_to_async
from django.db import close_old_connections, transaction
from django.db.models import F
from django.utils import timezone

from .drivers import base, monitor_class
from .models import Printer, PrintJob
from .state import write_state

log = logging.getLogger("collector")

RELOAD_EVERY = 10  # сек — как часто перечитывать список принтеров
HEARTBEAT = 5  # сек — обновление состояния в кэше и учёт времени включения
FLUSH_ON_EVERY = 60  # сек — запись времени включения в БД


def _ts(value):
    return dt.datetime.fromtimestamp(value, tz=dt.UTC) if value else None


@sync_to_async
def load_printers():
    close_old_connections()
    return list(Printer.objects.filter(enabled=True).exclude(profile_id="manual"))


@sync_to_async
def save_job(printer_id, job, live):
    """Записать завершённое задание. Возвращает True, если запись новая."""
    close_old_connections()
    with transaction.atomic():
        return _save_job(printer_id, job, live)


def _save_job(printer_id, job, live):
    printer = Printer.objects.select_for_update().get(pk=printer_id)
    if not job["end_time"] or job["end_time"] <= printer.history_since:
        return False  # уже учтено в базе наработки на момент добавления принтера
    status = job["status"] if job["status"] in PrintJob.Status.values else PrintJob.Status.OTHER
    external_id = job["external_id"]
    # K1 включает полный путь в ID; PostgreSQL не примет его длиннее varchar(64).
    # Хеш сохраняет стабильное сопоставление повторных событий без обрезания пути.
    if len(external_id) > PrintJob._meta.get_field("external_id").max_length:
        external_id = hashlib.sha256(external_id.encode("utf-8")).hexdigest()
    existing = PrintJob.objects.filter(printer=printer, external_id=external_id).first()
    if existing and (
        (existing.status == PrintJob.Status.COMPLETED and status != PrintJob.Status.COMPLETED)
        or job.get("estimated_terminal")
    ):
        # Запоздавшая резервная оценка не должна понизить подтверждённое завершение.
        return False
    if existing and existing.status == status and job.get("missing_fields"):
        # При повторе не заменяем отсутствующие в сообщении показания нулями.
        job = {**job, **{key: getattr(existing, key) for key in job["missing_fields"]}}
    saved, created = PrintJob.objects.update_or_create(
        printer=printer,
        external_id=external_id,
        defaults={
            "filename": job["filename"],
            "status": status,
            "started_at": existing.started_at if existing else _ts(job["start_time"]) or timezone.now(),
            "ended_at": existing.ended_at if existing else _ts(job["end_time"]),
            "clock_offset_seconds": existing.clock_offset_seconds
            if existing
            else job.get("clock_offset_seconds", 0),
            "print_duration": job["print_duration"],
            "total_duration": job["total_duration"],
            "filament_mm": job["filament_mm"],
            "filament_g": job["filament_g"],
        },
    )
    from core.stock import finish

    finish(saved, timing_uncertain=bool(job.get("estimated_terminal")))
    if (
        live
        and status == PrintJob.Status.COMPLETED
        and not saved.quality
        and not printer.jobs.filter(ended_at__gt=saved.ended_at).exists()
    ):
        from core.stock_models import PrintStockRun

        if not PrintStockRun.objects.filter(job=saved, removed_at__isnull=False).exists():
            Printer.objects.filter(pk=printer_id).update(awaiting_removal=True)
    return created


@sync_to_async
def last_job_end(printer_id, default):
    close_old_connections()
    job = PrintJob.objects.filter(printer_id=printer_id).exclude(ended_at=None).order_by("-ended_at").first()
    return max(job.ended_at.timestamp(), default) if job else default


@sync_to_async
def add_on_seconds(printer_id, seconds):
    close_old_connections()
    Printer.objects.filter(pk=printer_id).update(
        on_seconds=F("on_seconds") + int(seconds), last_seen_at=timezone.now()
    )


@sync_to_async
def clear_awaiting(printer_id):
    close_old_connections()
    Printer.objects.filter(pk=printer_id, awaiting_removal=True).update(awaiting_removal=False)


@sync_to_async
def restore_awaiting(printer_id, filename):
    """Restore the latest unassessed completed job after reconnect, never an older print."""
    close_old_connections()
    with transaction.atomic():
        printer = Printer.objects.select_for_update().get(pk=printer_id)
        job = printer.jobs.order_by("-ended_at").first()
        if job and job.status == PrintJob.Status.COMPLETED and job.filename == filename and not job.quality:
            from core.stock_models import PrintStockRun

            if not PrintStockRun.objects.filter(job=job, removed_at__isnull=False).exists():
                Printer.objects.filter(pk=printer_id).update(awaiting_removal=True)


class PrinterWorker:
    def __init__(self, printer, session):
        self.printer = printer
        self.session = session
        self.signature = self.make_signature(printer)
        self.has_job_history = monitor_class(printer.profile).has_job_history if printer.profile else True
        self.connected = False
        self.last_state = base.offline_state()
        self.pending_on = 0.0
        self.pending_job_check = None  # состояние перед обрывом связи, если задание было активно
        self.task = None

    @staticmethod
    def make_signature(p):
        return (p.host, p.port, p.api_key_encrypted, p.profile_id)

    def start(self):
        self.task = asyncio.create_task(self.loop(), name=f"printer-{self.printer.pk}")

    async def stop(self):
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        await sync_to_async(write_state)(self.printer.pk, base.offline_state("Опрос выключен", time.time()))

    async def on_state(self, state):
        self.connected = True
        from core.stock import observe

        if (
            self.has_job_history
            and state["status"] == base.OFFLINE
            and self.last_state.get("status") in (base.PRINTING, base.PAUSED)
        ):
            # Klipper может отключиться раньше WebSocket. Не теряем снимок для сверки истории.
            self.pending_job_check = self.last_state
        if state["status"] in (base.PRINTING, base.PAUSED) and self.last_state.get("status") not in (
            base.PRINTING,
            base.PAUSED,
        ):
            await clear_awaiting(self.printer.pk)
        elif state.get("completed_filename") and state["status"] not in (base.PRINTING, base.PAUSED):
            await restore_awaiting(self.printer.pk, state["completed_filename"])
        previous_job = self.last_state.get("job") or {}
        if (
            not self.has_job_history
            and self.last_state.get("status") in (base.PRINTING, base.PAUSED)
            and state.get("status") == base.READY
            and previous_job.get("filename")
        ):
            await self._finish_untracked_job(self.last_state)
        if self.pending_job_check is not None and state["status"] not in (base.OFFLINE, base.SELF_TEST):
            pending = self.pending_job_check
            pending_job = pending.get("job") or {}
            current_job = state.get("job") or {}
            pending_id, current_id = pending_job.get("external_id"), current_job.get("external_id")
            same_job = current_job.get("filename") == pending_job.get("filename") and (
                not pending_id or not current_id or pending_id == current_id
            )
            if not self.has_job_history and not same_job:
                await self._finish_untracked_job(
                    pending,
                    after_gap=True,
                    fault=state["status"] == base.ERROR,
                    live=state["status"] not in (base.PRINTING, base.PAUSED),
                )
            self.pending_job_check = None
        await sync_to_async(observe)(self.printer.pk, state)
        self.last_state = state
        await sync_to_async(write_state)(self.printer.pk, state)

    async def on_job(self, job, live):
        snapshot = self.pending_job_check or self.last_state
        if live and self.has_job_history and snapshot.get("status") in (base.PRINTING, base.PAUSED):
            # Опрос с перекрытием повторяет и предыдущий результат. Он остаётся в истории,
            # но не должен снова требовать снятия во время следующего задания.
            elapsed = (snapshot.get("job") or {}).get("elapsed") or 0
            if job["end_time"] and job["end_time"] < (snapshot.get("updated") or 0) - elapsed - 2:
                live = False
        if not live and job.get("latest_backfill") and self.pending_job_check:
            snapshot = self.pending_job_check
            observed_at = snapshot.get("updated") or 0
            live = (
                job["filename"] == (snapshot.get("job") or {}).get("filename")
                and bool(job["start_time"])
                and job["start_time"] <= observed_at <= job["end_time"]
            )
        created = await save_job(self.printer.pk, job, live)
        if created:
            log.info("%s: задание %s — %s", self.printer.name, job["filename"], job["status"])

    async def _finish_untracked_job(self, snapshot, *, after_gap=False, fault=False, live=True):
        """Резервная запись для протокола без истории, по последнему видимому кадру."""
        job = snapshot.get("job") or {}
        if not job.get("filename"):
            return
        elapsed = job.get("elapsed") or 0.0
        progress = job.get("progress") or 0.0
        start_time = (snapshot.get("updated") or time.time()) - elapsed
        await self.on_job(
            {
                "external_id": job.get("external_id") or f"{job['filename']}@{round(start_time)}",
                "filename": job["filename"],
                "status": "completed" if progress >= 1 and not fault else "interrupted",
                "estimated_terminal": True,
                "start_time": start_time,
                "end_time": time.time(),
                "print_duration": elapsed,
                "total_duration": elapsed,
                "filament_mm": job.get("filament_mm") or 0.0,
                "filament_g": None if after_gap else job.get("filament_g_total"),
            },
            live=live,
        )

    async def heartbeat(self):
        last_flush = time.monotonic()
        while True:
            await asyncio.sleep(HEARTBEAT)
            if self.connected:
                self.pending_on += HEARTBEAT
                state = dict(self.last_state, updated=time.time())
                await sync_to_async(write_state)(self.printer.pk, state)
            if time.monotonic() - last_flush >= FLUSH_ON_EVERY and self.pending_on:
                await add_on_seconds(self.printer.pk, self.pending_on)
                self.pending_on = 0
                last_flush = time.monotonic()

    async def loop(self):
        profile = self.printer.profile
        if profile is None:
            await sync_to_async(write_state)(self.printer.pk, base.offline_state("Профиль модели не найден"))
            return
        beat = asyncio.create_task(self.heartbeat())
        delay = 5
        try:
            while True:
                monitor = monitor_class(profile)(
                    self.printer.host, self.printer.port, self.printer.api_key, profile, session=self.session
                )
                last_end = await last_job_end(self.printer.pk, self.printer.history_since)
                # Read a small overlap in case multiple results arrived out of order.
                since = max(self.printer.history_since, last_end - 60)
                try:
                    await monitor.run(self.on_state, self.on_job, history_since=since)
                    raise ConnectionError("Соединение с принтером завершилось")
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001 — любая ошибка связи ведёт к переподключению
                    if self.connected:
                        delay = 5
                    log.info("%s: нет связи (%s), повтор через %s с", self.printer.name, e, delay)
                    self.connected = False
                    if self.last_state.get("job") and self.last_state.get("status") in (
                        base.PRINTING,
                        base.PAUSED,
                    ):
                        self.pending_job_check = self.last_state
                    self.last_state = base.offline_state(updated=time.time())
                    await sync_to_async(write_state)(self.printer.pk, self.last_state)
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 60)
                    continue
        finally:
            beat.cancel()
            if self.pending_on:
                await add_on_seconds(self.printer.pk, self.pending_on)


async def run_forever():
    import aiohttp

    workers = {}
    async with aiohttp.ClientSession() as session:
        log.info("Коллектор запущен")
        while True:
            try:
                printers = {p.pk: p for p in await load_printers()}
            except Exception as e:  # noqa: BLE001 — БД может быть недоступна при старте
                log.warning("Не удалось прочитать список принтеров: %s", e)
                await asyncio.sleep(RELOAD_EVERY)
                continue
            for pk in list(workers):
                p = printers.get(pk)
                if p is None or PrinterWorker.make_signature(p) != workers[pk].signature:
                    await workers.pop(pk).stop()
            for pk, p in printers.items():
                if pk not in workers:
                    workers[pk] = PrinterWorker(p, session)
                    workers[pk].start()
                    log.info("Подключаю %s (%s:%s)", p.name, p.host, p.port)
                elif workers[pk].task.done():
                    workers.pop(pk)  # пересоздадим на следующем круге
            await asyncio.sleep(RELOAD_EVERY)
