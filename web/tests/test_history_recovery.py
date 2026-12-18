import asyncio
import time
from contextlib import asynccontextmanager
from email.utils import formatdate
from unittest.mock import AsyncMock

import aiohttp
import pytest
from asgiref.sync import async_to_sync
from django import forms
from django.urls import reverse

from accounts.roles import ROLE_OPERATOR
from core.forms import StockItemForm
from core.models import StockGroup, StockItem
from printers import collector
from printers.drivers import base
from printers.drivers.moonraker import MoonrakerMonitor, job_from_history, normalize
from printers.models import PrintJob
from printers.profiles import get_profile
from printers.state import view_state, write_state

from .fake_moonraker import FakeMoonraker
from .test_printers import MOONRAKER_PROFILES, NEPTUNE, Q1, login, make_printer, make_user


@asynccontextmanager
async def monitored(fake):
    states = asyncio.Queue()
    jobs = AsyncMock()
    await fake.start_async()
    try:
        async with aiohttp.ClientSession() as session:
            monitor = MoonrakerMonitor("127.0.0.1", fake.port, profile=get_profile(NEPTUNE), session=session)
            task = asyncio.create_task(monitor.run(states.put, jobs, history_since=time.time()))
            try:
                async with asyncio.timeout(4):
                    yield states, jobs, task
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    finally:
        await fake.stop_async()


def test_klipper_connection_flag_and_recovery_without_ready_notification(monkeypatch):
    async def scenario():
        fake = FakeMoonraker()
        fake.data["server_info"].update(klippy_connected=False, klippy_state="ready")
        monkeypatch.setattr(MoonrakerMonitor, "RECHECK_SECONDS", 0.05, raising=False)
        async with monitored(fake) as (states, _, _task):
            assert (await states.get())["status"] == base.OFFLINE
            assert not fake.calls
            fake.data["server_info"]["klippy_connected"] = True
            assert (await states.get())["status"] == base.PRINTING

    asyncio.run(scenario())


def test_klipper_lost_disconnect_notification_does_not_keep_stale_ready(monkeypatch):
    async def scenario():
        fake = FakeMoonraker()
        fake.status["print_stats"] = {"state": "standby"}
        monkeypatch.setattr(MoonrakerMonitor, "RECHECK_SECONDS", 0.1)
        async with monitored(fake) as (states, _, _task):
            assert (await states.get())["status"] == base.READY
            fake.data["server_info"]["klippy_connected"] = False
            assert (await states.get())["status"] == base.OFFLINE
            assert len(fake.calls) == 1

    asyncio.run(scenario())


def test_klipper_disconnect_invalidates_inflight_snapshot_and_stale_updates():
    async def scenario():
        fake = FakeMoonraker()

        async def disconnect_before_reply(ws, data):
            await fake.notify("notify_klippy_disconnected", [])
            await ws.send_json({"id": data["id"], "result": {"status": fake.status}})
            await fake.notify("notify_status_update", [
                {"webhooks": {"state": "ready"}, "print_stats": {"state": "standby"}}, 2.0
            ])
            await fake.notify("notify_gcode_response", ["// marker"])

        fake.subscribe_override = disconnect_before_reply
        async with monitored(fake) as (states, _, _task):
            while True:
                state = await states.get()
                assert state["status"] == base.OFFLINE and not state["job"]
                if "// marker" in state["console"]:
                    break
            fake.subscribe_override = None
            await fake.notify("notify_klippy_ready", [])
            assert (await states.get())["status"] == base.PRINTING

    asyncio.run(scenario())


def test_klipper_failed_resubscription_returns_to_worker():
    async def scenario():
        fake = FakeMoonraker()

        async def reject(ws, data):
            await ws.send_json({"id": data["id"], "error": {"message": "subscription failed"}})

        async with monitored(fake) as (states, _, task):
            assert (await states.get())["status"] == base.PRINTING
            await fake.notify("notify_klippy_disconnected", [])
            assert (await states.get())["status"] == base.OFFLINE
            fake.subscribe_override = reject
            await fake.notify("notify_klippy_ready", [])
            with pytest.raises(base.DriverError, match="subscription failed"):
                await task

    asyncio.run(scenario())


def test_klipper_disconnect_recovers_lost_end_without_waiting_for_poll():
    async def scenario():
        fake = FakeMoonraker()
        async with monitored(fake) as (states, jobs, _task):
            assert (await states.get())["status"] == base.PRINTING
            fake.data["history"] = [{
                "job_id": "DISCONNECT", "filename": "gear_z24.gcode", "status": "klippy_disconnect",
                "start_time": time.time() - 1800, "end_time": time.time(), "print_duration": 1790
            }]
            await fake.notify("notify_klippy_disconnected", [])
            assert (await states.get())["status"] == base.OFFLINE
            while not jobs.await_count:
                await asyncio.sleep(0.02)
            assert jobs.await_args.args[0]["external_id"] == "DISCONNECT"

    asyncio.run(scenario())


def test_klipper_reused_filename_gets_new_slicer_weight():
    async def scenario():
        fake = FakeMoonraker()
        async with monitored(fake) as (states, _, _task):
            assert (await states.get())["job"]["filament_g_total"] == 42.7
            await fake.notify("notify_status_update", [{"print_stats": {"state": "complete"}}, 2.0])
            await states.get()
            fake.data["metadata"]["filament_weight_total"] = 20
            await fake.notify("notify_status_update", [{"print_stats": {"state": "printing"}}, 3.0])
            assert (await states.get())["job"]["filament_g_total"] == 20

    asyncio.run(scenario())


@pytest.mark.django_db(transaction=True)
def test_klipper_disconnect_then_ws_gap_restores_finished_job():
    printer = make_printer(profile_id=NEPTUNE)
    worker = collector.PrinterWorker(printer, session=None)
    now = time.time()
    state = normalize({"print_stats": {"state": "printing", "filename": "part.gcode"}}, now=now - 100)
    async_to_sync(worker.on_state)(state)
    async_to_sync(worker.on_state)(normalize({"webhooks": {"state": "disconnected"}}))
    job = job_from_history({
        "job_id": "last", "filename": "part.gcode", "status": "completed",
        "start_time": now - 400, "end_time": now - 90, "print_duration": 300,
    })
    async_to_sync(worker.on_job)(dict(job, latest_backfill=True), live=False)
    async_to_sync(worker.on_state)(normalize({"print_stats": {"state": "standby"}}))
    printer.refresh_from_db()
    assert printer.awaiting_removal and printer.print_seconds == 300


@pytest.mark.django_db(transaction=True)
def test_klipper_partial_replay_keeps_confirmed_duration_and_material():
    printer = make_printer(profile_id=NEPTUNE)
    now = time.time()
    job = {
        "job_id": "job1", "filename": "part.gcode", "status": "completed",
        "start_time": now - 400, "end_time": now - 90,
    }
    save = async_to_sync(collector.save_job)
    save(printer.pk, job_from_history({
        **job, "print_duration": 300, "total_duration": 310, "filament_used": 6000,
        "metadata": {"filament_weight_total": 20}
    }), True)
    save(printer.pk, job_from_history(job), True)
    saved = printer.jobs.get()
    assert printer.print_seconds == 300 and saved.total_duration == 310
    assert saved.filament_mm == 6000 and saved.filament_g == 20


@pytest.mark.django_db(transaction=True)
def test_klipper_old_completion_does_not_reopen_removal_during_next_print():
    printer = make_printer(profile_id=NEPTUNE)
    worker = collector.PrinterWorker(printer, session=None)
    now = time.time()
    job = job_from_history({
        "job_id": "old", "filename": "part.gcode", "status": "completed",
        "start_time": now - 400, "end_time": now - 90, "print_duration": 300,
    })
    async_to_sync(worker.on_job)(job, live=True)
    async_to_sync(worker.on_state)(normalize({
        "print_stats": {"state": "printing", "filename": "part.gcode", "print_duration": 5}
    }))
    async_to_sync(worker.on_job)(job, live=True)
    async_to_sync(worker.on_state)(normalize({"webhooks": {"state": "disconnected"}}))
    printer.refresh_from_db()
    assert not printer.awaiting_removal and printer.jobs.count() == 1


def test_long_job_uses_end_time_and_printer_clock():
    async def scenario():
        fake = FakeMoonraker()
        now = time.time()
        skew = 2 * 365 * 86400
        fake.http_date = formatdate(now - skew, usegmt=True)
        fake.data["history"] = [
            {
                "job_id": "000083",
                "filename": "long.gcode",
                "status": "completed",
                "start_time": now - skew - 33000,
                "end_time": now - skew - 2,
                "print_duration": 32073.39,
                "total_duration": 33000,
            },
            {
                "job_id": "000082",
                "filename": "old.gcode",
                "status": "completed",
                "start_time": now - skew - 90000,
                "end_time": now - skew - 60000,
            },
        ]
        await fake.start_async()
        try:
            async with aiohttp.ClientSession() as session:
                monitor = MoonrakerMonitor("127.0.0.1", fake.port, profile=Q1, session=session)
                jobs = await monitor.history_since(now - 60)
                assert len(jobs) == 1
                job = job_from_history(jobs[0], monitor.clock_offset)
                assert abs(job["end_time"] - (now - 2)) < 2
                assert job["print_duration"] == 32073.39
                assert abs(job["clock_offset_seconds"] - skew) < 2
                states = []

                async def on_state(state):
                    states.append(state)

                await monitor._emit_state(on_state)
                assert states[0]["clock_warning"]
        finally:
            await fake.stop_async()

    asyncio.run(scenario())


def test_history_pagination_keeps_long_print_crossing_cutoff():
    async def scenario():
        fake = FakeMoonraker()
        now = time.time()
        fake.data["history"] = [
            {
                "job_id": f"{i:06X}",
                "filename": f"{i}.gcode",
                "status": "completed",
                "start_time": now - 100000 + i,
                "end_time": now - 100 + i,
            }
            for i in range(120)
        ]
        await fake.start_async()
        try:
            async with aiohttp.ClientSession() as session:
                monitor = MoonrakerMonitor("127.0.0.1", fake.port, profile=Q1, session=session)
                jobs = await monitor.history_since(now - 90)
                assert len(jobs) == 109
                assert jobs[0]["job_id"] == "00000B"
        finally:
            await fake.stop_async()

    asyncio.run(scenario())


def test_periodic_history_recovers_without_any_ws_notification(monkeypatch):
    async def scenario():
        monitor = MoonrakerMonitor("localhost", 1, profile=Q1)
        now = time.time()
        calls = []
        sleeps = 0

        async def tick(_):
            nonlocal sleeps
            sleeps += 1
            if sleeps > 1:
                raise asyncio.CancelledError

        async def history(since):
            assert since < now
            return [{"job_id": "late", "filename": "part.gcode", "status": "completed",
                     "start_time": now - 40000, "end_time": now - 2, "print_duration": 39000}]

        async def on_job(job, live):
            calls.append((job, live))

        monkeypatch.setattr("printers.drivers.moonraker.asyncio.sleep", tick)
        monkeypatch.setattr(monitor, "history_since", history)
        with pytest.raises(asyncio.CancelledError):
            await monitor._poll_history(on_job)
        assert calls[0][0]["print_duration"] == 39000
        assert calls[0][1] is True

    asyncio.run(scenario())


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("profile_id", [*MOONRAKER_PROFILES, "creality_k1"])
def test_completed_then_fault_keeps_history_and_removal(client, profile_id):
    printer = make_printer(profile_id=profile_id, history_since=time.time() - 2000)
    user = make_user("operator", ROLE_OPERATOR)
    job = job_from_history(
        {
            "job_id": "J-complete",
            "filename": "part.gcode",
            "status": "completed",
            "start_time": time.time() - 1000,
            "end_time": time.time() - 1,
            "print_duration": 900,
        }
    )
    async_to_sync(collector.save_job)(printer.pk, job, True)
    async_to_sync(collector.save_job)(printer.pk, dict(job, status="error"), True)
    printer.refresh_from_db()
    write_state(printer.pk, {"status": base.ERROR, "message": "Ошибка после печати", "temps": {}})
    login(client, user.username)
    html = client.get(reverse("printer_detail", args=[printer.pk])).content.decode()
    assert 'data-open-dialog="plate-dialog-' in html
    assert PrintJob.objects.get(printer=printer).status == "completed"
    assert printer.print_seconds == 900
    client.post(reverse("printer_cleared", args=[printer.pk]), {"quality": "ok"})
    async_to_sync(collector.save_job)(printer.pk, job, True)
    printer.refresh_from_db()
    assert not printer.awaiting_removal


@pytest.mark.django_db(transaction=True)
def test_moonraker_reconnect_matches_observed_print_even_after_fault():
    now = time.time()
    printer = make_printer()
    worker = collector.PrinterWorker(printer, session=None)
    worker.pending_job_check = {"updated": now - 100, "job": {"filename": "part.gcode"}}
    job = job_from_history(
        {"job_id": "one", "filename": "part.gcode", "status": "completed",
         "start_time": now - 200, "end_time": now - 10, "print_duration": 185}
    )
    async_to_sync(worker.on_job)(dict(job, latest_backfill=False), live=False)
    printer.refresh_from_db()
    assert not printer.awaiting_removal
    async_to_sync(worker.on_job)(dict(job, latest_backfill=True), live=False)
    async_to_sync(worker.on_state)({"status": base.ERROR, "message": "Ошибка после печати"})
    printer.refresh_from_db()
    assert printer.awaiting_removal and printer.print_seconds == 185


@pytest.mark.django_db(transaction=True)
def test_native_reconnect_distinguishes_new_print_of_same_file():
    now = time.time()
    printer = make_printer(profile_id="creality_k1")
    worker = collector.PrinterWorker(printer, session=None)
    worker.pending_job_check = {
        "status": base.PRINTING, "updated": now - 60,
        "job": {"filename": "part.gcode", "external_id": "part.gcode@1", "elapsed": 40},
    }
    async_to_sync(worker.on_state)({"status": base.SELF_TEST})
    assert worker.pending_job_check
    async_to_sync(worker.on_state)(
        {"status": base.PRINTING, "job": {"filename": "part.gcode", "external_id": "part.gcode@2"}}
    )
    job = printer.jobs.get()
    assert job.status == "interrupted" and job.external_id == "part.gcode@1"
    assert job.print_duration == 40


@pytest.mark.django_db(transaction=True)
def test_late_completion_cannot_reopen_removal_after_newer_failure():
    now = time.time()
    printer = make_printer()
    save = async_to_sync(collector.save_job)
    for job_id, status, end in [("new", "error", now - 1), ("old", "completed", now - 100)]:
        save(
            printer.pk,
            job_from_history(
                {
                    "job_id": job_id, "filename": "same.gcode", "status": status,
                    "start_time": end - 60, "end_time": end, "print_duration": 55,
                }
            ),
            True,
        )
    printer.refresh_from_db()
    assert printer.jobs.count() == 2
    assert not printer.awaiting_removal


@pytest.mark.django_db(transaction=True)
def test_reconnect_restores_only_latest_unassessed_completion():
    printer = make_printer()
    job = job_from_history(
        {
            "job_id": "last",
            "filename": "part.gcode",
            "status": "completed",
            "start_time": time.time() - 600,
            "end_time": time.time() - 1,
            "print_duration": 500,
        }
    )
    async_to_sync(collector.save_job)(printer.pk, job, False)
    async_to_sync(collector.restore_awaiting)(printer.pk, "other.gcode")
    printer.refresh_from_db()
    assert not printer.awaiting_removal
    async_to_sync(collector.restore_awaiting)(printer.pk, "part.gcode")
    printer.refresh_from_db()
    assert printer.awaiting_removal
    printer.jobs.update(quality="ok")
    printer.awaiting_removal = False
    printer.save()
    async_to_sync(collector.restore_awaiting)(printer.pk, "part.gcode")
    printer.refresh_from_db()
    assert not printer.awaiting_removal


@pytest.mark.django_db
def test_attention_includes_stock_clock_and_disabled_reaction(client):
    printer = make_printer()
    user = make_user("operator", ROLE_OPERATOR)
    state = {
        "status": base.PRINTING,
        "temps": {},
        "job": None,
        "clock_warning": "Проверьте часы принтера",
        "filament": {"present": True, "enabled": False},
    }
    write_state(printer.pk, state)
    login(client, user.username)
    response = client.get(reverse("dashboard"))
    assert any(it["printer"].pk == printer.pk for it in response.context["attention"])
    html = response.content.decode().split("<h2>Требует внимания</h2>")[1]
    assert "Автосписание не настроено" in html
    assert "Проверьте часы принтера" in html
    assert "Реакция на отсутствие нити отключена" in html
    assert view_state(printer, state)["status"] == base.PRINTING


def test_hall_presence_does_not_mean_runout_protection_enabled():
    state = normalize(
        {
            "print_stats": {"state": "printing"},
            "hall_filament_width_sensor": {"Diameter": 1.91, "is_active": False},
        },
        profile=Q1,
    )
    assert state["filament"] == {"present": True, "enabled": False}


@pytest.mark.django_db
def test_stock_units_dropdown_and_legacy_value():
    group = StockGroup.objects.create(name="Материалы")
    form = StockItemForm()
    assert isinstance(form.fields["unit"].widget, forms.Select)
    assert set(dict(form.fields["unit"].choices)) == {"шт", "г", "кг"}
    data = {"group": group.pk, "name": "Сопло", "unit": "5шт", "quantity": 0}
    assert not StockItemForm(data).is_valid()
    item = StockItem.objects.create(group=group, name="Старое сопло", unit="5шт", quantity=2)
    legacy = StockItemForm(dict(data, name=item.name, quantity=2), instance=item)
    assert legacy.is_valid(), legacy.errors
    legacy.save()
    item.refresh_from_db()
    assert item.unit == "5шт" and item.quantity == 2
