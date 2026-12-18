import json
import re
import time
from contextlib import contextmanager, nullcontext

from django.contrib import messages
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404, HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from accounts.roles import right_required, user_rights
from core import audit
from core.stock_models import PrinterStockSetup, PrintStockRun, Spool

from .drivers import DriverError, base, client_for
from .drivers.moonraker import fetch_snapshot, page_reachable
from .forms import PrinterForm, UploadForm
from .gcode_check import check_gcode, read_head_tail
from .models import Printer, PrinterFault, PrintJob
from .profiles import get_profile, manufacturers
from .state import light_available, read_state, read_states, view_state, write_state

FILTERS = [
    ("all", "Все принтеры", "--ink3"),
    (base.PRINTING, "Печатают", "--st-print"),
    (base.FINISHED, "Ждут снятия", "--st-done"),
    (base.PAUSED, "На паузе", "--st-pause"),
    (base.ERROR, "Ошибки", "--st-err"),
    (base.OFFLINE, "Нет связи", "--st-off"),
]

NO_SIGNAL_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 320 200">'
    '<rect width="320" height="200" fill="#202830"/>'
    '<text x="160" y="105" fill="#9aa4ad" font-size="15" text-anchor="middle" '
    'font-family="system-ui,sans-serif">Камера недоступна</text></svg>'
)


def _items(printers):
    states = read_states([p.pk for p in printers])
    return [{"printer": p, "state": view_state(p, states.get(p.pk))} for p in printers]


def dashboard_context(request):
    """Плитки принтеров и счётчики для дашборда."""
    all_items = _items(list(Printer.objects.all()))  # один раз: на каждый принтер уходит 4–5 запросов к БД
    items = all_items
    counts = {key: 0 for key, _, _ in FILTERS}
    counts["all"] = len(items)
    for it in items:
        counts[it["state"]["status"]] = counts.get(it["state"]["status"], 0) + 1
        if it["state"]["status"] != base.ERROR and it["state"].get("faults"):
            counts[base.ERROR] = counts.get(base.ERROR, 0) + 1
    current = request.GET.get("f", "all")
    if current != "all":
        items = [
            it
            for it in items
            if it["state"]["status"] == current or (current == base.ERROR and it["state"].get("faults"))
        ]
    strip = [
        {"key": k, "label": label, "color": color, "count": counts.get(k, 0)} for k, label, color in FILTERS
    ]
    attention = [
        it
        for it in all_items
        if it["state"]["status"] in (base.ERROR, base.FINISHED, base.PAUSED)
        or it["state"]["heating_idle"]
        or it["state"].get("faults")
        or it["state"].get("stock_warning")
        or it["state"].get("clock_warning")
        or it["state"].get("filament_warning")
        or it["state"].get("awaiting_removal")
        # Печать идёт, но принтер сам сообщил предупреждение (например, датчик нити) —
        # статус при этом не меняется (unverified-сигнал, печать не останавливаем сами).
        or (it["state"]["status"] == base.PRINTING and it["state"].get("message"))
    ]
    back = reverse("dashboard") + (f"?f={current}" if current != "all" else "")
    return {
        "items": items,
        "strip": strip,
        "filter": current,
        "attention": attention,
        "back": back,
        "rights": user_rights(request.user),
    }


@right_required("view_dashboard")
def tiles(request):
    return render(request, "printers/_tiles.html", dashboard_context(request))


def _redirect_back(request, printer):
    nxt = request.POST.get("next") or request.GET.get("next")
    if nxt and url_has_allowed_host_and_scheme(nxt, {request.get_host()}):
        if nxt.startswith("?"):
            # «?tab=files» — это параметры страницы принтера, а не имя view и не путь
            # (относительная ссылка вела бы на адрес самой команды).
            nxt = reverse("printer_detail", args=[printer.pk]) + nxt
        return HttpResponseRedirect(nxt)
    return redirect("printer_detail", pk=printer.pk)


@right_required("print_control")
@require_POST
def acknowledge_faults(request, pk):
    printer = get_object_or_404(Printer, pk=pk)
    count = PrinterFault.objects.filter(printer=printer, acknowledged_at__isnull=True).update(
        acknowledged_at=timezone.now(), acknowledged_by=request.user
    )
    if count:
        audit.log(request, "printer_fault_acknowledged", target=printer.name, count=count)
        messages.success(request, f"{printer.name}: неисправности отмечены как увиденные, действия приняты.")
    else:
        messages.info(request, f"{printer.name}: новых неподтверждённых неисправностей нет.")
    return _redirect_back(request, printer)


FILES_TTL = 20  # сек: список файлов с принтера (у Bambu — отдельное FTPS-соединение, ~2 с)


def _printer_files(printer):
    """Список файлов принтера с короткой памятью: повторный заход на вкладку не ходит на принтер.
    Любое изменение файлов из Студии сбрасывает память (_drop_files_cache)."""
    key = f"printer:files:{printer.pk}"
    files = cache.get(key)
    if files is None:
        files = client_for(printer).list_files()[:200]
        cache.set(key, files, timeout=FILES_TTL)
    return files


def _drop_files_cache(pk):
    cache.delete(f"printer:files:{pk}")


@right_required("view_dashboard")
def detail(request, pk):
    printer = get_object_or_404(Printer, pk=pk)
    rights = user_rights(request.user)
    tab = request.GET.get("tab", "now")
    ctx = {
        "printer": printer,
        "profile": printer.profile,
        "state": view_state(printer, read_state(printer.pk)),
        "tab": tab,
        "web_ui": printer.profile.web_ui_for(printer.host) if printer.profile else "",
        "camera_page_url": printer.profile.page_url_for(printer.host) if printer.profile else "",
        "can_control": "print_control" in rights,
        "defect_reasons": PrintJob.DefectReason.choices,
    }
    if tab == "files":
        if not ctx["can_control"]:
            return redirect("printer_detail", pk=pk)
        try:
            ctx["files"] = _printer_files(printer)
        except DriverError as e:
            ctx["files_error"] = str(e)
        ctx["upload_form"] = UploadForm()
        ctx["launch_spools"] = (
            Spool.objects.filter(item__is_archived=False, remaining_g__gt=0)
            .exclude(installed_on__printer_id__in=Printer.objects.exclude(pk=pk))
            .select_related("item")
            .order_by("item__name", "code")
        )
        recovery_path = printer.profile.power_loss_recovery if printer.profile else ""
        if recovery_path:
            try:
                if client_for(printer).file_exists(recovery_path):
                    ctx["recovery_file"] = recovery_path
            except DriverError:
                pass
    elif tab == "history":
        ctx["jobs"] = printer.jobs.all()[:100]
    elif tab == "hours":
        ctx["jobs_count"] = printer.jobs.count()
    return render(request, "printers/detail.html", ctx)


@right_required("view_dashboard")
def live(request, pk):
    printer = get_object_or_404(Printer, pk=pk)
    return render(
        request,
        "printers/_live.html",
        {
            "printer": printer,
            "state": view_state(printer, read_state(printer.pk)),
            "can_control": "print_control" in user_rights(request.user),
        },
    )


THUMBNAIL_NAME_RE = re.compile(r"^(?!.*\.\.)[^\\]+\.(gcode|gco|g|3mf)$", re.IGNORECASE)


def _bambu_thumbnail(pk, key, thumbnail, name):
    """Миниатюра .3mf у Bambu: принтер отдаёт весь файл (1–2 МБ) по FTPS со скоростью ~200 КБ/с, то есть
    5–8 с на файл, и тянет несколько соединений плохо. Поэтому скачиваем по одному файлу за раз на
    принтер, а готовую миниатюру помним сутки: файл на карте памяти не меняется.

    Запрос НИКОГДА не ждёт чужую загрузку: поток gunicorn (их всего 24 на всех) нельзя занимать
    ожиданием — иначе страницы «История», «Обслуживание» и дашборд встают в очередь за миниатюрами.
    Если принтер уже отдаёт другой файл, возвращаем None («ещё не готово») — страница спросит позже."""
    lock_key = f"printer:thumb:lock:{pk}"
    if not cache.add(lock_key, 1, timeout=30):
        return None
    try:
        image = cache.get(key)
        if image is None:
            image = thumbnail(name) or b""
            # Пусто — у файла нет картинки или принтер не ответил: не дёргаем его заново минут десять.
            cache.set(key, image, timeout=86400 if image else 600)
    finally:
        cache.delete(lock_key)
    return image


@right_required("view_dashboard")
def file_thumbnail(request, pk, name):
    printer = get_object_or_404(Printer, pk=pk)
    thumbnail = getattr(client_for(printer), "thumbnail", None) if printer.profile else None
    if thumbnail is None or not THUMBNAIL_NAME_RE.match(name):
        raise Http404
    is_bambu = printer.profile.driver == "bambu"
    if is_bambu and not name.lower().endswith(".3mf"):
        raise Http404  # в .gcode у Bambu нет картинки — не ходим за ней на принтер
    key = f"printer:thumb:{pk}:{name}"
    image = cache.get(key)
    if image is None:
        if is_bambu:
            image = _bambu_thumbnail(pk, key, thumbnail, name)
            if image is None:
                resp = HttpResponse(status=202)  # принтер занят другой миниатюрой: повторить позже
                resp["Retry-After"] = "3"
                resp["Cache-Control"] = "no-store"
                return resp
        else:
            image = thumbnail(name) or b""
            cache.set(key, image, timeout=300)
    if not image:
        raise Http404
    resp = HttpResponse(image, content_type="image/png")
    resp["Cache-Control"] = "private, max-age=300"
    return resp


BAMBU_FRAME_TTL = 8  # сек: кадр делят все открытые плитки и страницы (обновление — раз в 10 с)
BAMBU_FRAME_STALE = 30  # сек: столько показываем прошлый кадр, если новый не получился
BAMBU_FRAME_TIMEOUT = 9


def _bambu_frame(printer, pk):
    """Кадр камеры Bambu. Новое TLS-соединение и ожидание кадра занимают 3–7 с, а принтер держит всего
    несколько камерных соединений: поэтому один запрос на принтер за раз, остальные получают прошлый кадр."""
    last_key = f"printer:snapshot:last:{pk}"
    lock_key = f"printer:snapshot:lock:{pk}"
    if not cache.add(lock_key, 1, timeout=BAMBU_FRAME_TIMEOUT + 2):
        return cache.get(last_key) or b""
    try:
        image = client_for(printer).snapshot(timeout=BAMBU_FRAME_TIMEOUT)
    except DriverError:
        return cache.get(last_key) or b""
    finally:
        cache.delete(lock_key)
    cache.set(last_key, image, timeout=BAMBU_FRAME_STALE)
    return image


@right_required("view_dashboard")
def snapshot(request, pk):
    printer = get_object_or_404(Printer, pk=pk)
    key = f"printer:snapshot:{pk}"
    image = cache.get(key)
    if image is None:
        image = b""
        profile = printer.profile
        ttl = 3
        if profile and profile.camera_type == "bambu_tls":
            image = _bambu_frame(printer, pk)
            ttl = BAMBU_FRAME_TTL if image else 2
        elif profile:
            url = profile.snapshot_url_for(printer.host)
            image = (fetch_snapshot(url, timeout=4) if url else None) or b""
        cache.set(key, image, timeout=ttl)
    if not image:
        resp = HttpResponse(NO_SIGNAL_SVG, content_type="image/svg+xml")
    else:
        resp = HttpResponse(image, content_type="image/jpeg")
    resp["Cache-Control"] = "no-store"
    return resp


@right_required("view_dashboard")
def camera_frame(request, pk):
    """Содержимое фрейма камеры (camera.type: webrtc_iframe) — с тем же «Камера недоступна»,

    что у снимка, если страница принтера не отвечает (сама по себе доступность страницы
    не гарантирует, что видео на ней покажется, — например, если ICE/STUN не проходит
    через сеть, — но дальше этого без доступа к внутренней телеметрии принтера не проверить).
    """
    printer = get_object_or_404(Printer, pk=pk)
    url = printer.profile.page_url_for(printer.host) if printer.profile else ""
    key = f"printer:camera_ok:{pk}"
    ok = cache.get(key)
    if ok is None:
        ok = bool(url) and page_reachable(url, timeout=4)
        cache.set(key, ok, timeout=10)
    if not ok:
        return HttpResponse(NO_SIGNAL_SVG, content_type="image/svg+xml")
    return redirect(url)


# --- команды ----------------------------------------------------------------------------------

COMMANDS = {
    "pause": ("pause", "Пауза отправлена.", audit.Action.PRINT_PAUSE),
    "resume": ("resume", "Печать продолжается.", audit.Action.PRINT_RESUME),
    "cancel": ("cancel", "Печать отменена.", audit.Action.PRINT_CANCEL),
    "heaters_off": ("heaters_off", "Нагреватели выключены.", audit.Action.HEATERS_OFF),
}
ALWAYS_AVAILABLE = {"heaters_off"}  # стандартные команды Klipper, в профиле не описываются
PRINT_COMMAND_STATES = {
    "pause": (base.PRINTING,),
    "resume": (base.PAUSED,),
    "cancel": (base.PRINTING, base.PAUSED),
}


def _klipper_error(printer):
    """Последняя ошибка Klipper из сообщений принтера — она понятнее, чем ответ HTTP."""
    state = read_state(printer.pk) or {}
    errors = [line for line in state.get("console") or [] if line.startswith("!!")]
    return errors[-1].lstrip("! ").strip() if errors else ""


@right_required("print_control")
@require_POST
def command(request, pk, action):
    printer = get_object_or_404(Printer, pk=pk)
    if action not in COMMANDS or not (action in ALWAYS_AVAILABLE or printer.can(action)):
        messages.error(request, "Эта модель не поддерживает команду.")
        return _redirect_back(request, printer)
    if action in PRINT_COMMAND_STATES and printer.profile.driver == "moonraker":
        status = (read_state(pk) or {}).get("status")
        if status not in PRINT_COMMAND_STATES[action]:
            messages.error(request, "Состояние принтера изменилось. Проверьте задание перед командой.")
            return _redirect_back(request, printer)
    method, ok_text, audit_action = COMMANDS[action]
    try:
        getattr(client_for(printer), method)()
    except DriverError as e:
        text = f"{printer.name}: {e}"
        klipper = _klipper_error(printer)
        if klipper:
            text += f". Klipper: {klipper}"
        if action == "cancel":
            text += (
                ". Макрос отмены на принтере не выполнился до конца — проверьте, что печать остановлена "
                "и нагреватели выключены."
            )
        messages.error(request, text)
        audit.log(request, audit_action, target=printer.name, error=str(e), klipper=klipper)
    else:
        audit.log(request, audit_action, target=printer.name)
        messages.success(request, f"{printer.name}: {ok_text}")
    return _redirect_back(request, printer)


@right_required("print_control")
@require_POST
def light(request, pk, mode):
    printer = get_object_or_404(Printer, pk=pk)
    if mode not in ("on", "off") or not light_available(printer, read_state(pk)):
        messages.error(request, "Управление светом сейчас недоступно.")
        return _redirect_back(request, printer)
    try:
        client_for(printer).set_light(mode == "on")
    except DriverError as e:
        messages.error(request, f"{printer.name}: {e}")
    else:
        audit.log(request, audit.Action.PRINTER_LIGHT, target=printer.name, on=mode == "on")
        # Состояние в кэше обновит коллектор; отражаем сразу, чтобы кнопка не «мигала».
        state = read_state(printer.pk)
        if state and light_available(printer, state):
            state["light"] = mode == "on"
            write_state(printer.pk, state)
        # Для моделей без живого статуса света (K1C) живая телеметрия этот кэш почти сразу
        # перезапишет обратно в «неизвестно» — последняя команда хранится в БД отдельно.
        printer.light_hint = mode == "on"
        printer.save(update_fields=["light_hint"])
    return _redirect_back(request, printer)


@right_required("print_plate")
@require_POST
@transaction.atomic
def plate_cleared(request, pk):
    printer = get_object_or_404(Printer.objects.select_for_update(), pk=pk)
    if not printer.awaiting_removal:
        messages.info(request, "Снятие изделия уже учтено.")
        return _redirect_back(request, printer)
    quality = request.POST.get("quality") or ""
    if quality not in PrintJob.Quality.values:
        quality = ""
    defect_reason = request.POST.get("defect_reason") or ""
    defect_note = request.POST.get("defect_note", "").strip()
    if quality == PrintJob.Quality.DEFECT:
        if defect_reason not in PrintJob.DefectReason.values:
            messages.error(request, "Выберите причину брака в окне снятия изделия.")
            return redirect("printer_detail", pk=pk)
        if defect_reason in {"other", "printer_failure"} and not defect_note:
            messages.error(request, "Добавьте комментарий к выбранной причине брака.")
            return redirect("printer_detail", pk=pk)
    printer.awaiting_removal = False
    printer.save(update_fields=["awaiting_removal"])
    if defect_reason not in PrintJob.DefectReason.values:
        defect_reason = ""
    # Последнее завершённое задание без оценки — то самое, что только что сняли со стола.
    job = printer.jobs.filter(status=PrintJob.Status.COMPLETED, quality="").order_by("-ended_at").first()
    if quality and job:
        job.quality = quality
        job.defect_reason = defect_reason if quality == PrintJob.Quality.DEFECT else ""
        job.defect_note = defect_note if quality == PrintJob.Quality.DEFECT else ""
        job.save(update_fields=["quality", "defect_reason", "defect_note"])

    if job:
        from core.stock import receive_output

        receive_output(job, request.user)

    audit.log(
        request,
        audit.Action.PLATE_CLEARED,
        target=printer.name,
        quality=quality,
        defect_reason=defect_reason if quality == PrintJob.Quality.DEFECT else "",
    )
    if quality == PrintJob.Quality.DEFECT:
        messages.success(request, f"{printer.name}: изделие снято, брак отмечен, принтер готов.")
    else:
        messages.success(request, f"{printer.name}: изделие снято, принтер готов.")
    return _redirect_back(request, printer)


def _state_blocks_start(printer):
    state = view_state(printer, read_state(printer.pk))
    if state.get("awaiting_removal"):
        return "Сначала отметьте, что изделие снято со стола."
    if state["status"] in (base.PRINTING, base.PAUSED):
        return "Принтер занят: идёт печать."
    if state["status"] == base.OFFLINE:
        return "Нет связи с принтером."
    if state["status"] != base.READY:
        return "Запуск доступен только в состоянии «Готов»."
    return ""


def _check_launch(printer):
    blocked = _state_blocks_start(printer)
    if blocked or PrintStockRun.objects.filter(printer=printer, state="active").exists():
        raise ValidationError(blocked or "Принтер занят: идёт печать.")


@contextmanager
def _launch_material(printer, spool_id):
    if spool_id and not re.fullmatch(r"[1-9][0-9]{0,17}", spool_id):
        raise ValidationError("Выберите катушку со склада.")
    # Чтение G-code могло занять несколько секунд. Проверяем и при запуске с текущей катушкой.
    if not spool_id:
        printer.refresh_from_db(fields=["awaiting_removal"])
        _check_launch(printer)
        yield
        return
    with transaction.atomic():
        locked = Printer.objects.select_for_update().get(pk=printer.pk)
        _check_launch(locked)
        spool = Spool.objects.select_for_update().filter(pk=spool_id).first()
        if not spool or spool.remaining_g <= 0 or spool.item.is_archived:
            raise ValidationError("Катушка недоступна или закончилась. Выберите другую.")
        if PrinterStockSetup.objects.filter(spool=spool).exclude(printer=locked).exists():
            raise ValidationError("Катушка уже установлена на другой принтер.")
        setup, _ = PrinterStockSetup.objects.get_or_create(printer=locked)
        if setup.order_item_id and setup.order_item.plastic_id != spool.item_id:
            raise ValidationError("Материал не совпадает с заказом. Проверьте раздел «Катушка и выпуск».")
        setup.spool = spool
        setup.save(update_fields=["spool"])
        yield


@right_required("print_control")
@require_POST
def start(request, pk):
    printer = get_object_or_404(Printer, pk=pk)
    filename = request.POST.get("filename", "")
    spool_id = request.POST.get("spool", "")
    confirmed = request.POST.get("confirm") == "1"
    blocked = _state_blocks_start(printer)
    if blocked:
        messages.error(request, f"{printer.name}: {blocked}")
    elif not printer.can("start_file") or not filename:
        messages.error(request, "Запуск файла недоступен.")
    else:
        warnings = []
        if not confirmed:
            try:
                head, tail = client_for(printer).read_head_tail(filename)
                warnings = check_gcode(head, tail, printer.profile)
            except DriverError:
                warnings = []  # не смогли прочитать — не мешаем запуску, Klipper всё равно проверит
        if warnings:
            return render(
                request,
                "printers/confirm_start.html",
                {
                    "printer": printer,
                    "filename": filename,
                    "warnings": warnings,
                    "spool_id": spool_id,
                },
            )
        try:
            with _launch_material(printer, spool_id):
                client_for(printer).start(filename)
        except ValidationError as e:
            messages.error(request, " ".join(e.messages))
        except DriverError as e:
            messages.error(request, f"{printer.name}: {e}")
        else:
            audit.log(
                request,
                audit.Action.PRINT_START,
                target=printer.name,
                filename=filename,
                warnings_confirmed=confirmed,
            )
            messages.success(request, f"{printer.name}: печать «{filename}» запущена.")
            return redirect("printer_detail", pk=pk)
    return _redirect_back(request, printer)


@right_required("print_control")
@require_POST
def check_file(request, pk):
    """Проверка G-code до загрузки: браузер присылает начало и конец файла (head, tail)."""
    printer = get_object_or_404(Printer, pk=pk)
    warnings = check_gcode(request.POST.get("head", ""), request.POST.get("tail", ""), printer.profile)
    return JsonResponse({"warnings": warnings})


UPLOAD_ID_RE = re.compile(r"^[a-z0-9]{8,40}$")


def _upload_key(pk, upload_id):
    return f"printer:upload:{pk}:{upload_id}"


@right_required("print_control")
@require_POST
def upload(request, pk):
    """Загрузка G-code на принтер.

    Браузер отправляет файл через XMLHttpRequest и сам показывает прогресс загрузки на сервер.
    Вторую часть — передачу с сервера на принтер — он узнаёт опросом upload_progress по upload_id.
    """
    printer = get_object_or_404(Printer, pk=pk)
    is_xhr = request.headers.get("X-Requested-With") == "XMLHttpRequest"
    upload_id = request.POST.get("upload_id", "")
    key = _upload_key(pk, upload_id) if UPLOAD_ID_RE.match(upload_id) else None
    form = UploadForm(request.POST, request.FILES)
    target = reverse("printer_detail", args=[pk]) + "?tab=files"
    if not printer.can("upload"):
        messages.error(request, "Эта модель не поддерживает загрузку файлов.")
    elif not form.is_valid():
        messages.error(request, " ".join(e for errs in form.errors.values() for e in errs))
    else:
        f = form.cleaned_data["file"]
        start_now = form.cleaned_data["start"]
        blocked = _state_blocks_start(printer) if start_now else ""
        warnings = check_gcode(*read_head_tail(f), printer.profile)
        confirmed = request.POST.get("confirm_warnings") == "1"
        if warnings and not confirmed:
            messages.error(request, f"{printer.name}: файл не загружен. " + " ".join(warnings))
        elif blocked:
            messages.error(request, f"{printer.name}: {blocked} Файл не загружен.")
        else:

            def progress(sent, total):
                if key:
                    cache.set(key, {"sent": sent, "total": total}, timeout=600)

            try:
                launch = (
                    _launch_material(printer, request.POST.get("spool", "")) if start_now else nullcontext()
                )
                with launch:
                    client_for(printer).upload(f, f.name, start=start_now, progress=progress)
            except ValidationError as e:
                messages.error(request, " ".join(e.messages))
            except DriverError as e:
                messages.error(request, f"{printer.name}: {e}")
            else:
                audit.log(
                    request,
                    audit.Action.FILE_UPLOAD,
                    target=printer.name,
                    filename=f.name,
                    start=start_now,
                    warnings_confirmed=bool(warnings),
                )
                text = "загружен и запущен" if start_now else "загружен"
                messages.success(request, f"{printer.name}: файл «{f.name}» {text}.")
                if start_now:
                    target = reverse("printer_detail", args=[pk])
    _drop_files_cache(pk)  # и при неудаче: на карте мог остаться недогруженный файл
    if key:
        cache.delete(key)
    if is_xhr:
        return JsonResponse({"redirect": target})
    return redirect(target)


@right_required("print_control")
def upload_progress(request, pk, upload_id):
    if not UPLOAD_ID_RE.match(upload_id):
        return JsonResponse({}, status=404)
    return JsonResponse(cache.get(_upload_key(pk, upload_id)) or {})


NEW_FILENAME_RE = re.compile(r"^[^/\\]+\.(gcode|gco|g|3mf)$", re.IGNORECASE)


@right_required("print_control")
@require_POST
def file_delete(request, pk):
    printer = get_object_or_404(Printer, pk=pk)
    path = request.POST.get("path", "")
    target = reverse("printer_detail", args=[pk]) + "?tab=files"
    if not printer.can("delete_file") or not path:
        messages.error(request, "Удаление файлов недоступно.")
    else:
        try:
            client_for(printer).delete_file(path)
        except DriverError as e:
            messages.error(request, f"{printer.name}: {e}")
        else:
            _drop_files_cache(pk)
            audit.log(request, audit.Action.FILE_DELETE, target=printer.name, filename=path)
            messages.success(request, f"{printer.name}: файл «{path.rsplit('/', 1)[-1]}» удалён.")
    return redirect(target)


@right_required("print_control")
@require_POST
def file_rename(request, pk):
    printer = get_object_or_404(Printer, pk=pk)
    path = request.POST.get("path", "")
    new_name = request.POST.get("new_name", "").strip()
    target = reverse("printer_detail", args=[pk]) + "?tab=files"
    if not printer.can("rename_file") or not path:
        messages.error(request, "Переименование файлов недоступно.")
    elif not NEW_FILENAME_RE.match(new_name):
        messages.error(request, "Укажите новое имя файла с расширением .gcode/.gco/.g/.3mf, без пути.")
    else:
        try:
            client_for(printer).rename_file(path, new_name)
        except DriverError as e:
            messages.error(request, f"{printer.name}: {e}")
        else:
            _drop_files_cache(pk)
            audit.log(
                request, audit.Action.FILE_RENAME, target=printer.name, filename=path, new_name=new_name
            )
            messages.success(request, f"{printer.name}: файл переименован в «{new_name}».")
    return redirect(target)


# --- добавление и настройки -------------------------------------------------------------------


def _profiles_json():
    return json.dumps(
        {
            man: [
                {
                    "id": p.id,
                    "model": p.model,
                    "port": p.port,
                    "power_w": p.power_w,
                    "camera": bool(p.has_snapshot or p.page_url),
                    "verified": p.verified,
                    "driver": p.driver,
                }
                for p in items
            ]
            for man, items in manufacturers().items()
        },
        ensure_ascii=False,
    )


@right_required("printers_manage")
def add(request):
    form = PrinterForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        printer = form.save(commit=False)
        if form.cleaned_data.get("print_hours_base") is None:
            try:
                totals = client_for(
                    profile=printer.profile, host=printer.host, port=printer.port, api_key=printer.api_key
                ).history_totals()
                printer.print_seconds_base = int(totals["print_seconds"])
            except DriverError:
                printer.print_seconds_base = 0
        printer.history_since = time.time()
        printer.save()
        audit.log(
            request,
            audit.Action.PRINTER_ADD,
            target=printer.name,
            model=printer.profile_id,
            host=printer.host,
            base_hours=round(printer.print_hours, 1),
        )
        messages.success(request, f"Принтер {printer.name} добавлен. Состояние появится в течение 10 секунд.")
        return redirect("printer_detail", pk=printer.pk)
    return render(
        request,
        "printers/form.html",
        {
            "form": form,
            "title": "Новый принтер",
            "profiles_json": _profiles_json(),
        },
    )


@right_required("printers_manage")
def edit(request, pk):
    printer = get_object_or_404(Printer, pk=pk)
    form = PrinterForm(request.POST or None, instance=printer)
    if request.method == "POST" and form.is_valid():
        form.save()
        audit.log(
            request,
            audit.Action.PRINTER_UPDATE,
            target=printer.name,
            changed=form.changed_data and [f for f in form.changed_data if f != "api_key"],
        )
        messages.success(request, f"Настройки {printer.name} сохранены.")
        return redirect("printer_detail", pk=pk)
    return render(
        request,
        "printers/form.html",
        {
            "form": form,
            "printer": printer,
            "title": f"Настройки: {printer.name}",
            "profiles_json": _profiles_json(),
        },
    )


@right_required("printers_manage")
@require_POST
def delete(request, pk):
    printer = get_object_or_404(Printer, pk=pk)
    name = printer.name
    printer.delete()
    audit.log(request, audit.Action.PRINTER_DELETE, target=name)
    messages.success(request, f"Принтер {name} удалён.")
    return redirect("dashboard")


@right_required("printers_manage")
@require_POST
def check(request):
    """«Проверить связь» в форме: HTMX-фрагмент с результатом."""
    profile = get_profile(request.POST.get("profile_id", ""))
    host = request.POST.get("host", "").strip()
    ctx = {}
    if profile is None:
        ctx["error"] = "Сначала выберите модель."
    elif not host:
        ctx["error"] = "Укажите IP-адрес."
    else:
        form = PrinterForm(data={**request.POST.dict(), "name": "check", "amortization_hours": 1})
        form.is_valid()
        host = form.cleaned_data.get("host", host)
        port = request.POST.get("port") or profile.port
        try:
            client = client_for(
                profile=profile, host=host, port=int(port), api_key=request.POST.get("api_key", "")
            )
            ctx["result"] = client.check()
            try:
                ctx["hours"] = round(client.history_totals()["print_seconds"] / 3600, 1)
            except DriverError:
                ctx["hours"] = None
        except (DriverError, ValueError) as e:
            ctx["error"] = str(e)
        ctx["profile"] = profile
    return render(request, "printers/_check.html", ctx)
