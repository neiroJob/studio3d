"""Драйвер Bambu Lab (A1 и родственные модели) в режиме «Только локальная сеть».

Нужно на самом принтере: Настройки → Сеть → «Только локальная сеть» и «Режим разработчика» —
иначе MQTT с локальным кодом доступа не открывается. Облако Bambu не используется.

Протокол (документации у Bambu нет; собрано по открытым проектам Home Assistant Bambu Lab,
bambulabs_api, OpenBambuAPI и по записи реального A1, прошивка 01.09.00.00 — память проекта, printers.md):

* MQTT по TLS, порт 8883, логин ``bblp``, пароль — код доступа с экрана принтера.
  Сертификат подписан «BBL CA», поэтому проверка цепочки отключена (адрес принтера — локальный).
  Топики: ``device/<серийный номер>/report`` (статус, частичные обновления) и ``.../request``.
  Полный статус запрашивается командой ``pushing/pushall``.
* Серийный номер принтера не вводится вручную: он записан в CN TLS-сертификата порта 8883.
  Если нужно задать его явно, в поле «код доступа» можно написать ``СЕРИЙНИК:КОД``.
* Камера — TLS-порт 6000: пакет авторизации и поток JPEG-кадров с 16-байтным заголовком.
* Файлы — FTPS с неявным TLS, порт 990, тот же логин и код доступа. Корень FTP — карта памяти.
* Локальной истории заданий у принтера нет (как у Creality K1): задания записываются по переходам
  состояния, увиденным коллектором вживую.
* AMS в профиле A1 нет: катушка выбирается при запуске, как на других принтерах.

Что проверено на живом A1 — в профиле ``bambu_a1.yaml`` (поле ``verified``) и в памяти проекта.
"""

import asyncio
import contextlib
import ftplib
import io
import json
import logging
import re
import socket
import ssl
import struct
import threading
import time
import xml.etree.ElementTree as ET
import zipfile

from . import base

log = logging.getLogger(__name__)

USERNAME = "bblp"
MQTT_PORT = 8883
CAMERA_PORT = 6000
FTPS_PORT = 990

PRINT_EXTENSIONS = (".3mf", ".gcode")
CANCELLED_ERROR = 0x0300400C  # «задание отменено пользователем» — код print_error, а не неисправность
PUSHALL_EVERY = 60  # сек — как часто просить полный статус
SILENCE_LIMIT = 180  # сек без сообщений от принтера — считаем связь потерянной

# Стадии печати (stg_cur) с понятным оператору смыслом. Остальные стадии — штатная работа.
STAGE_WARNINGS = {
    6: "Закончился пластик или нить не проходит — загрузите нить и продолжите печать.",
    20: "Пауза: неисправность температуры сопла.",
    21: "Пауза: неисправность температуры стола.",
}

# Статусы gcode_state → единая модель.
_PRINTING = {"RUNNING", "PREPARE", "SLICING"}


# --- учётные данные и серийный номер ------------------------------------------------------------


def split_credentials(api_key):
    """«СЕРИЙНИК:КОД» → (серийник, код); просто «КОД» → (None, код)."""
    api_key = (api_key or "").strip()
    if ":" in api_key:
        serial, code = api_key.split(":", 1)
        return serial.strip() or None, code.strip()
    return None, api_key


_SERIALS = {}  # хост → серийный номер (не меняется у принтера)


def _tls_context():
    # Без загрузки системных сертификатов: проверка цепочки всё равно отключена, а загрузка хранилища
    # стоит десятки миллисекунд на каждое соединение.
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    # Принтер закрывает TLS-соединение без close_notify (особенно data-канал FTPS). OpenSSL 3 (Python в
    # Docker/Linux) считает это ошибкой UNEXPECTED_EOF_WHILE_READING — просим относиться как к обычному концу.
    ctx.options |= getattr(ssl, "OP_IGNORE_UNEXPECTED_EOF", 0)
    return ctx


def serial_from_certificate(der):
    """CN сертификата принтера — его серийный номер."""
    from cryptography import x509
    from cryptography.x509.oid import NameOID

    cert = x509.load_der_x509_certificate(der)
    names = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    if not names:
        raise base.DriverError("В сертификате принтера нет серийного номера")
    return str(names[0].value)


def resolve_serial(host, api_key, timeout=8):
    """Серийный номер: из api_key (СЕРИЙНИК:КОД) либо из сертификата принтера."""
    serial, _ = split_credentials(api_key)
    if serial:
        return serial
    if host in _SERIALS:
        return _SERIALS[host]
    try:
        with socket.create_connection((host, MQTT_PORT), timeout=timeout) as raw:
            with _tls_context().wrap_socket(raw, server_hostname=host) as tls:
                der = tls.getpeercert(binary_form=True)
    except OSError as e:
        raise base.DriverError("Нет связи с принтером: проверьте IP и что принтер включён") from e
    _SERIALS[host] = serial = serial_from_certificate(der)
    return serial


# --- нормализация состояния ---------------------------------------------------------------------


def _float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def job_filename(data):
    """Имя задания: название проекта, а если его нет — имя gcode без расширения."""
    name = (data.get("subtask_name") or "").strip()
    if name:
        return name
    name = (data.get("gcode_file") or "").rsplit("/", 1)[-1]
    return re.sub(r"(\.gcode)?(\.3mf)?$", "", name, flags=re.IGNORECASE)


def hms_faults(data):
    """Сообщения HMS (диагностика Bambu), требующие внимания: серьёзность 1–3 (4 — справочные)."""
    faults = []
    for item in data.get("hms") or []:
        if not isinstance(item, dict):
            continue
        attr, code = _int(item.get("attr")), _int(item.get("code"))
        if 1 <= code >> 16 <= 3:
            faults.append(
                f"Диагностика принтера HMS {attr:08X}_{code:08X}: подробности на экране принтера "
                f"или на wiki.bambulab.com/en/hms/error-code"
            )
    return faults


def derive_status(data):
    """(статус единой модели, сообщение) по полям статуса Bambu."""
    state = (data.get("gcode_state") or "").upper()
    error = _int(data.get("print_error"))
    stage = _int(data.get("stg_cur"), -1)
    if state in _PRINTING:
        return base.PRINTING, ""
    if state == "PAUSE":
        message = STAGE_WARNINGS.get(stage, "")
        if not message and error and error != CANCELLED_ERROR:
            message = f"Пауза из-за ошибки принтера (код {error:08X})."
        return base.PAUSED, message
    if state == "FAILED" and error and error != CANCELLED_ERROR:
        return base.ERROR, f"Ошибка принтера (код {error:08X}). Подробности — на экране принтера."
    return base.READY, ""


def estimated_elapsed(percent, remaining_min):
    """Сколько уже печатается: у Bambu нет такого поля, считаем из процента и остатка времени."""
    if 0 < percent < 100 and remaining_min > 0:
        return remaining_min * 60 * percent / (100 - percent)
    return 0.0


def normalize(data, profile=None, connected=True, now=None):
    now = now or time.time()
    if not connected or not data or "gcode_state" not in data:
        return base.offline_state(updated=now)

    status, message = derive_status(data)
    has_chamber = bool(profile and profile.objects.get("chamber"))
    temps = {
        "nozzle": [
            round(_float(data.get("nozzle_temper")), 1),
            round(_float(data.get("nozzle_target_temper")), 1),
        ],
        "bed": [round(_float(data.get("bed_temper")), 1), round(_float(data.get("bed_target_temper")), 1)],
        # У A1 нет закрытой камеры, поле chamber_temper там показывает комнатную температуру.
        "chamber": (
            [round(_float(data.get("chamber_temper")), 1), 0.0]
            if has_chamber and "chamber_temper" in data
            else None
        ),
    }

    job = None
    if status in (base.PRINTING, base.PAUSED):
        percent = _float(data.get("mc_percent"))
        remaining_min = _float(data.get("mc_remaining_time"))
        meta = data.get("_meta") or {}
        elapsed = data.get("_elapsed")
        if elapsed is None:
            elapsed = estimated_elapsed(percent, remaining_min)
        total_mm = meta.get("filament_m")
        job = {
            "filename": job_filename(data),
            "progress": round(max(percent, 0) / 100, 4),
            "layer": _int(data.get("layer_num")) or None,
            "total_layers": _int(data.get("total_layer_num")) or None,
            "elapsed": round(elapsed),
            "remaining": round(remaining_min * 60) if "mc_remaining_time" in data else None,
            "filament_mm": round(total_mm * 1000 * max(percent, 0) / 100, 1) if total_mm else 0.0,
            "filament_g_total": meta.get("filament_g"),
            "estimated_seconds": (round(elapsed + remaining_min * 60) if remaining_min else None),
        }
        if data.get("_external_id"):
            job["external_id"] = data["_external_id"]

    lights = {i.get("node"): i.get("mode") for i in data.get("lights_report") or [] if isinstance(i, dict)}
    light = lights["chamber_light"] == "on" if "chamber_light" in lights else None

    faults = []
    if message and status in (base.ERROR, base.PAUSED):
        faults.append(message)
    faults.extend(hms_faults(data))
    stage = _int(data.get("stg_cur"), -1)
    out_of_filament = status in (base.PRINTING, base.PAUSED) and stage == 6
    return {
        "status": status,
        "message": message,
        "faults": faults,
        "filament": {"present": False if out_of_filament else None, "enabled": None},
        "temps": temps,
        "job": job,
        "light": light,
        "updated": now,
    }


# --- метаданные задания (.3mf) ------------------------------------------------------------------


def parse_slice_info(xml_text, plate=1):
    """Расход пластика плиты из Metadata/slice_info.config: {"filament_g", "filament_m"} или {}."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return {}
    plates = root.findall("plate")
    chosen = None
    for item in plates:
        index = {m.get("key"): m.get("value") for m in item.findall("metadata")}.get("index")
        if _int(index, -1) == plate:
            chosen = item
            break
    if chosen is None and plates:
        chosen = plates[0]
    if chosen is None:
        return {}
    grams = meters = 0.0
    for fil in chosen.findall("filament"):
        grams += _float(fil.get("used_g"))
        meters += _float(fil.get("used_m"))
    return {"filament_g": round(grams, 2), "filament_m": round(meters, 3)} if grams or meters else {}


def plate_from_gcode_path(path):
    m = re.search(r"plate_(\d+)\.gcode", path or "")
    return int(m.group(1)) if m else 1


def read_3mf_meta(data, plate=1):
    """Расход пластика из байтов .3mf."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            return parse_slice_info(z.read("Metadata/slice_info.config"), plate)
    except (KeyError, zipfile.BadZipFile, OSError):
        return {}


def read_3mf_thumbnail(data, plate=1):
    """PNG-превью плиты из байтов .3mf или None."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = z.namelist()
            for candidate in (f"Metadata/plate_{plate}.png", "Metadata/plate_1.png"):
                if candidate in names:
                    return z.read(candidate)
    except (zipfile.BadZipFile, OSError):
        pass
    return None


# --- MQTT: короткие запросы из веба -------------------------------------------------------------


def _new_mqtt_client(client_id):
    import paho.mqtt.client as mqtt

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
    return client


def _configure(client, code):
    client.username_pw_set(USERNAME, code)
    client.tls_set(cert_reqs=ssl.CERT_NONE)
    client.tls_insecure_set(True)


def _connect_error(reason):
    text = str(reason).lower()
    if "not authori" in text or "bad user" in text or reason == 5:
        return "Принтер не принял код доступа: проверьте код на экране принтера."
    return f"Принтер отклонил подключение: {reason}"


class _Request:
    """Одна команда или запрос по MQTT: подключиться, подписаться на report, отправить, дождаться ответа."""

    def __init__(self, host, port, api_key, timeout):
        self.host = host
        self.port = port or MQTT_PORT
        self.api_key = api_key
        self.timeout = timeout

    def run(self, section, payload, match=None, want=None):
        """Отправить {section: payload}. match(message) → True для ответа на эту команду.

        want — сообщение, которое нужно собрать из ответа (для чтения без команды: pushall)."""
        serial = resolve_serial(self.host, self.api_key, self.timeout)
        _, code = split_credentials(self.api_key)
        done = threading.Event()
        box = {}
        sequence = str(int(time.time() * 1000) % 10**9)
        payload = {**payload, "sequence_id": sequence}
        client = _new_mqtt_client(f"studio3d-{sequence}")
        _configure(client, code)

        def on_connect(c, userdata, flags, reason, properties=None):
            if reason.is_failure:
                box["error"] = _connect_error(reason)
                done.set()
                return
            c.subscribe(f"device/{serial}/report")
            c.publish(f"device/{serial}/request", json.dumps({section: payload}), qos=1)

        def on_message(c, userdata, msg):
            try:
                data = json.loads(msg.payload)
            except ValueError:
                return
            if not isinstance(data, dict):
                return
            if match is not None and match(data, sequence):
                box["reply"] = data
                done.set()

        client.on_connect = on_connect
        client.on_message = on_message
        try:
            client.connect(self.host, self.port, 30)
        except OSError as e:
            raise base.DriverError("Нет связи с принтером: проверьте IP, порт и что принтер включён") from e
        client.loop_start()
        try:
            if not done.wait(self.timeout):
                raise base.DriverError("Принтер не ответил вовремя")
        finally:
            # Сначала disconnect: пока в очереди есть публикация без PUBACK, loop_stop не завершится
            with contextlib.suppress(Exception):
                client.disconnect()
            client.loop_stop()
        if "error" in box:
            raise base.DriverError(box["error"])
        return box.get("reply")


def _ack_matcher(section, command):
    def match(data, sequence):
        body = data.get(section)
        return (
            isinstance(body, dict)
            and body.get("command") == command
            and str(body.get("sequence_id")) == sequence
        )

    return match


def _status_matcher(data, sequence):
    body = data.get("print")
    return isinstance(body, dict) and body.get("command") == "push_status" and "gcode_state" in body


# --- FTPS ---------------------------------------------------------------------------------------


class ImplicitFTPS(ftplib.FTP_TLS):
    """FTPS с неявным TLS (порт 990): TLS сразу при подключении, data-канал — с той же TLS-сессией."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._sock = None

    @property
    def sock(self):
        return self._sock

    @sock.setter
    def sock(self, value):
        if value is not None and not isinstance(value, ssl.SSLSocket):
            value = self.context.wrap_socket(value, server_hostname=self.host)
        self._sock = value

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host, session=self.sock.session)
        return conn, size

    # Стандартные retrlines/retrbinary/storbinary в конце передачи вызывают unwrap() data-канала и ждут
    # close_notify от принтера. Принтер его не присылает: загрузка зависает до таймаута (A1, прошивка
    # 01.09.00.00), а чтение на Linux/OpenSSL 3 падает с «SSL: UNEXPECTED_EOF_WHILE_READING». Итог передачи
    # всё равно подтверждает ответ 226 по управляющему каналу (voidresp), поэтому канал просто закрываем.

    def retrlines(self, cmd, callback=None):
        callback = callback or print
        self.sendcmd("TYPE A")
        with self.transfercmd(cmd) as conn, conn.makefile("r", encoding=self.encoding) as fp:
            while True:
                line = fp.readline(self.maxline + 1)
                if len(line) > self.maxline:
                    raise ftplib.Error(f"got more than {self.maxline} bytes")
                if not line:
                    break
                callback(line.rstrip("\r\n"))
        return self.voidresp()

    def retrbinary(self, cmd, callback, blocksize=8192, rest=None):
        self.voidcmd("TYPE I")
        with self.transfercmd(cmd, rest) as conn:
            while data := conn.recv(blocksize):
                callback(data)
        return self.voidresp()

    def storbinary(self, cmd, fp, blocksize=8192, callback=None, rest=None):
        """Как в ftplib, но без unwrap() data-канала (см. выше)."""
        self.voidcmd("TYPE I")
        conn = self.transfercmd(cmd, rest)
        try:
            while block := fp.read(blocksize):
                conn.sendall(block)
                if callback:
                    callback(block)
        finally:
            conn.close()
        return self.voidresp()


@contextlib.contextmanager
def ftps_session(host, code, timeout=15, port=FTPS_PORT):
    ftp = ImplicitFTPS(context=_tls_context())
    try:
        ftp.connect(host, port, timeout=timeout)
        ftp.login(USERNAME, code)
        ftp.prot_p()
    except ftplib.error_perm as e:
        with contextlib.suppress(Exception):
            ftp.close()
        raise base.DriverError("Принтер не принял код доступа: проверьте код на экране принтера.") from e
    except (OSError, EOFError) as e:
        with contextlib.suppress(Exception):
            ftp.close()
        raise base.DriverError("Нет связи с файлами принтера (FTPS, порт 990)") from e
    try:
        yield ftp
    except (ftplib.Error, OSError, EOFError) as e:
        raise base.DriverError(f"Ошибка обмена файлами с принтером: {e}") from e
    finally:
        with contextlib.suppress(Exception):
            ftp.close()


_LIST_RE = re.compile(
    r"^(?P<perm>[-dl][rwxsStT-]{9})\s+\d+\s+\S+\s+\S+\s+(?P<size>\d+)\s+"
    r"(?P<month>[A-Za-z]{3})\s+(?P<day>\d{1,2})\s+(?P<time>\d{1,2}:\d{2}|\d{4})\s+(?P<name>.+)$"
)
_MONTHS = {m: i for i, m in enumerate("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(), 1)}


def parse_list_line(line, now=None):
    """Строка ``LIST`` в стиле ls → {"name", "size", "modified", "is_dir"} или None."""
    m = _LIST_RE.match(line.strip())
    if not m:
        return None
    now = now or time.time()
    year_now = time.gmtime(now).tm_year
    month, day = _MONTHS.get(m["month"].title(), 1), int(m["day"])
    if ":" in m["time"]:
        hour, minute = map(int, m["time"].split(":"))
        year = year_now
    else:
        hour = minute = 0
        year = int(m["time"])
    try:
        modified = float(calendar_timegm((year, month, day, hour, minute, 0)))
    except (ValueError, OverflowError):
        modified = 0.0
    if ":" in m["time"] and modified > now + 86400:  # дата без года в будущем — это прошлый год
        modified = float(calendar_timegm((year - 1, month, day, hour, minute, 0)))
    return {
        "name": m["name"],
        "size": int(m["size"]),
        "modified": modified,
        "is_dir": m["perm"].startswith("d"),
    }


def calendar_timegm(parts):
    import calendar

    return calendar.timegm(parts)


def is_print_file(name):
    return name.lower().endswith(PRINT_EXTENSIONS)


# --- клиент -------------------------------------------------------------------------------------


class BambuClient(base.BaseClient):
    FILE_DIRS = ("/", "/cache")
    UPLOAD_DIR = "/"

    @property
    def code(self):
        return split_credentials(self.api_key)[1]

    def _request(self):
        return _Request(self.host, self.port, self.api_key, self.timeout)

    def _run(self, section, payload, match):
        """Запрос по MQTT: любой неожиданный сбой становится DriverError с понятным текстом.

        Иначе веб-страница получает необработанное исключение и показывает оператору «500»."""
        try:
            return self._request().run(section, payload, match=match)
        except base.DriverError:
            raise
        except Exception as e:  # paho, ssl, потоки — не должны ронять страницу
            log.exception("Bambu: сбой команды %s", payload.get("command"))
            raise base.DriverError(f"Сбой связи с принтером ({type(e).__name__}: {e})") from e

    def _command(self, command, **extra):
        reply = self._run("print", {"command": command, **extra}, _ack_matcher("print", command))
        self._raise_if_refused(reply, "print")

    @staticmethod
    def _raise_if_refused(reply, section):
        body = (reply or {}).get(section) or {}
        if str(body.get("result", "success")).lower() not in ("success", ""):
            raise base.DriverError(f"Принтер отклонил команду: {body.get('reason') or body.get('result')}")

    # --- проверка связи ---

    def check(self):
        started = time.monotonic()
        reply = self._request().run("pushing", {"command": "pushall"}, match=_status_matcher)
        latency_ms = round((time.monotonic() - started) * 1000)
        data = (reply or {}).get("print") or {}
        status, _ = derive_status(data)
        firmware = ""
        with contextlib.suppress(base.DriverError):
            version = self._request().run(
                "info", {"command": "get_version"}, match=_ack_matcher("info", "get_version")
            )
            modules = ((version or {}).get("info") or {}).get("module") or []
            firmware = next(
                (m.get("sw_ver", "") for m in modules if m.get("name") == "ota"),
                modules[0].get("sw_ver", "") if modules else "",
            )
        camera_ok = False
        with contextlib.suppress(base.DriverError):
            camera_ok = bool(self.snapshot(timeout=5))
        return {
            "latency_ms": latency_ms,
            "moonraker": "",
            "protocol": "Bambu Lab (MQTT 8883)",
            "klipper": firmware,
            "hostname": "",
            "camera": "Камера принтера (порт 6000)",
            "camera_ok": camera_ok,
            "klippy_state": "",
            "printer_state": base.STATUS_LABELS.get(status, status),
        }

    def history_totals(self):
        raise base.DriverError("У этой модели нет истории печати на самом принтере")

    # --- команды ---

    def pause(self):
        self._command("pause")

    def resume(self):
        self._command("resume")

    def cancel(self):
        self._command("stop")

    def _gcode(self, line):
        self._command("gcode_line", param=f"{line}\n")

    def heaters_off(self):
        self._gcode("M104 S0")
        self._gcode("M140 S0")

    def set_light(self, on):
        reply = self._run(
            "system",
            {
                "command": "ledctrl",
                "led_node": "chamber_light",
                "led_mode": "on" if on else "off",
                "led_on_time": 500,
                "led_off_time": 500,
                "loop_times": 0,
                "interval_time": 0,
            },
            _ack_matcher("system", "ledctrl"),
        )
        self._raise_if_refused(reply, "system")

    # --- камера ---

    def snapshot(self, timeout=5):
        """Один JPEG-кадр с камеры принтера (TLS 6000) или DriverError."""
        return fetch_camera_frame(self.host, self.code, timeout=timeout)

    # --- файлы ---

    def list_files(self):
        files = {}
        with ftps_session(self.host, self.code, self.timeout) as ftp:
            for directory in self.FILE_DIRS:
                lines = []
                try:
                    ftp.retrlines(f"LIST {directory}", lines.append)
                except ftplib.error_perm:
                    continue
                for line in lines:
                    entry = parse_list_line(line)
                    if entry and not entry["is_dir"] and is_print_file(entry["name"]):
                        # Путь без ведущего «/»: он идёт в адрес превью и в форму запуска.
                        path = f"{directory.strip('/')}/{entry['name']}".lstrip("/")
                        files[path] = {"path": path, "size": entry["size"], "modified": entry["modified"]}
        return sorted(files.values(), key=lambda f: f["modified"], reverse=True)

    def read_head_tail(self, path):
        raise base.DriverError("Чтение файла с принтера не поддерживается у этой модели")

    def file_exists(self, path):
        return any(f["path"] == path for f in self.list_files())

    def start(self, filename):
        """filename — путь файла на карте памяти принтера, как отдаёт list_files()."""
        name = filename.lstrip("/")
        if ".." in name.split("/"):
            raise base.DriverError("Недопустимый путь файла")
        if name.lower().endswith(".3mf"):
            plate = 1
            self._command(
                "project_file",
                param=f"Metadata/plate_{plate}.gcode",
                project_id="0",
                profile_id="0",
                task_id="0",
                subtask_id="0",
                subtask_name=re.sub(r"(\.gcode)?\.3mf$", "", name.rsplit("/", 1)[-1], flags=re.IGNORECASE),
                file=name,
                url=f"file:///sdcard/{name}",
                md5="",
                timelapse=False,
                bed_type="auto",
                bed_leveling=True,
                flow_cali=False,
                vibration_cali=True,
                layer_inspect=False,
                use_ams=False,
                ams_mapping=[0],
            )
        elif name.lower().endswith(".gcode"):
            self._command("gcode_file", param=f"/sdcard/{name}")
        else:
            raise base.DriverError("Принтер печатает файлы .3mf (из Bambu Studio) и .gcode")

    def thumbnail(self, path, timeout=20):
        if not path.lower().endswith(".3mf"):
            return None
        try:
            with ftps_session(self.host, self.code, timeout) as ftp:
                buffer = io.BytesIO()
                ftp.retrbinary(f"RETR /{path.lstrip('/')}", buffer.write)
        except base.DriverError:
            return None
        return read_3mf_thumbnail(buffer.getvalue())

    def delete_file(self, path):
        with ftps_session(self.host, self.code, self.timeout) as ftp:
            try:
                ftp.delete(f"/{path.lstrip('/')}")
            except ftplib.error_perm as e:
                raise base.DriverError(f"Принтер не удалил файл: {e}") from e

    def rename_file(self, path, new_name):
        path = path.lstrip("/")
        directory = path.rsplit("/", 1)[0] + "/" if "/" in path else ""
        with ftps_session(self.host, self.code, self.timeout) as ftp:
            try:
                ftp.rename(f"/{path}", f"/{directory}{new_name}")
            except ftplib.error_perm as e:
                raise base.DriverError(f"Принтер не переименовал файл: {e}") from e

    def upload(self, fileobj, filename, start=False, progress=None):
        if not is_print_file(filename):
            raise base.DriverError("Принтер печатает файлы .3mf (из Bambu Studio) и .gcode")
        fileobj.seek(0, 2)
        total = fileobj.tell()
        fileobj.seek(0)
        sent = [0]
        last = [0.0]

        def callback(block):
            sent[0] += len(block)
            now = time.monotonic()
            if progress and (now - last[0] > 0.3 or sent[0] >= total):
                last[0] = now
                progress(sent[0], total)

        path = f"{self.UPLOAD_DIR.strip('/')}/{filename}".lstrip("/")
        with ftps_session(self.host, self.code, max(self.timeout, 30)) as ftp:
            ftp.storbinary(f"STOR /{path}", fileobj, blocksize=64 * 1024, callback=callback)
        if start:
            self.start(path)


def fetch_camera_frame(host, code, timeout=5, port=CAMERA_PORT):
    """Кадр JPEG с камеры по протоколу порта 6000: авторизация, затем кадры с 16-байтным заголовком."""
    auth = (
        struct.pack("<IIQ", 0x40, 0x3000, 0)
        + USERNAME.encode().ljust(32, b"\0")
        + code.encode().ljust(32, b"\0")
    )
    try:
        with socket.create_connection((host, port), timeout=timeout) as raw:
            with _tls_context().wrap_socket(raw, server_hostname=host) as tls:
                tls.settimeout(timeout)
                tls.sendall(auth)
                header = _read_exact(tls, 16)
                size = struct.unpack("<I", header[:4])[0]
                if not 0 < size < 4_000_000:
                    raise base.DriverError("Камера прислала неверный кадр")
                image = _read_exact(tls, size)
    except (OSError, EOFError) as e:
        raise base.DriverError("Камера принтера не отвечает") from e
    if not (image.startswith(b"\xff\xd8") and image.endswith(b"\xff\xd9")):
        raise base.DriverError("Камера прислала неверный кадр")
    return image


def _read_exact(sock, size):
    data = b""
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise EOFError("камера закрыла соединение")
        data += chunk
    return data


# --- монитор ------------------------------------------------------------------------------------

# Активное задание переживает пересоздание монитора при переподключении (коллектор создаёт новый
# монитор на каждое подключение): по хосту и порту. Иначе после обрыва связи задание получило бы
# новый ID, а итог записался бы второй раз.
_ACTIVE_JOBS = {}


class _MqttLink:
    """MQTT-подключение в потоке paho с передачей сообщений в asyncio-очередь."""

    def __init__(self, host, port, serial, code, loop, queue):
        self.serial = serial
        self.loop = loop
        self.queue = queue
        self.client = _new_mqtt_client(f"studio3d-{int(time.time())}")
        _configure(self.client, code)
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message
        self.client.on_disconnect = self._on_disconnect
        self.host, self.port = host, port

    def _put(self, item):
        self.loop.call_soon_threadsafe(self.queue.put_nowait, item)

    def _on_connect(self, client, userdata, flags, reason, properties=None):
        if reason.is_failure:
            self._put(("error", _connect_error(reason)))
            return
        client.subscribe(f"device/{self.serial}/report")
        self.pushall()

    def _on_message(self, client, userdata, msg):
        try:
            data = json.loads(msg.payload)
        except ValueError:
            return
        if isinstance(data, dict):
            self._put(("message", data))

    def _on_disconnect(self, client, userdata, *args):
        self._put(("error", "Соединение закрыто принтером"))

    def pushall(self):
        self.client.publish(
            f"device/{self.serial}/request",
            json.dumps({"pushing": {"sequence_id": "1", "command": "pushall"}}),
        )

    def start(self):
        self.client.connect(self.host, self.port, 60)
        self.client.loop_start()

    def stop(self):
        with contextlib.suppress(Exception):
            self.client.disconnect()
        with contextlib.suppress(Exception):
            self.client.loop_stop()


class BambuMonitor(base.BaseMonitor):
    """Постоянное MQTT-подключение: принтер сам присылает частичные обновления статуса.

    Истории заданий принтер не хранит, поэтому задания пишутся по переходам, увиденным вживую.
    """

    has_job_history = False

    def __init__(self, *args, session=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.session = session
        self.data = {}
        self.meta = {}
        self.meta_for = None

    @property
    def job_key(self):
        return f"{self.host}:{self.port}"

    def open_link(self, serial, code, loop, queue):
        return _MqttLink(self.host, self.port or MQTT_PORT, serial, code, loop, queue)

    async def run(self, on_state, on_job, history_since=0.0):
        serial = await asyncio.to_thread(resolve_serial, self.host, self.api_key)
        _, code = split_credentials(self.api_key)
        loop = asyncio.get_running_loop()
        queue = asyncio.Queue()
        link = self.open_link(serial, code, loop, queue)
        try:
            await asyncio.to_thread(link.start)
        except OSError as e:
            link.stop()
            raise ConnectionError("Нет связи с принтером") from e
        last_message = last_pushall = time.monotonic()
        try:
            while True:
                try:
                    kind, payload = await asyncio.wait_for(queue.get(), timeout=10)
                except TimeoutError:
                    now = time.monotonic()
                    if now - last_message > SILENCE_LIMIT:
                        raise ConnectionError("Принтер давно не присылает данные") from None
                    if now - last_pushall >= PUSHALL_EVERY:
                        last_pushall = now
                        link.pushall()
                    continue
                if kind == "error":
                    raise ConnectionError(payload)
                last_message = time.monotonic()
                await self.handle_message(payload, on_state, on_job, link)
        finally:
            link.stop()

    async def handle_message(self, message, on_state, on_job, link=None):
        body = message.get("print")
        if not isinstance(body, dict) or body.get("command") != "push_status":
            return
        self.data.update(body)
        if "gcode_state" not in self.data:
            return  # частичное обновление до первого полного статуса
        filename = (
            job_filename(self.data) if derive_status(self.data)[0] in (base.PRINTING, base.PAUSED) else ""
        )
        await self._refresh_meta(filename)
        job = self._track(filename)
        percent = _float(self.data.get("mc_percent"))
        state = normalize(
            {
                **self.data,
                "_meta": self.meta,
                "_elapsed": (time.time() - job["start_time"]) if job and job.get("seen_start") else None,
                "_external_id": job["external_id"] if job else None,
            },
            self.profile,
        )
        if job:
            job["last_percent"] = max(job.get("last_percent", 0.0), percent)
            job["last_elapsed"] = max(job.get("last_elapsed", 0.0), (state["job"] or {}).get("elapsed") or 0)
        await self._finish_if_ended(state, on_job)
        await on_state(state)

    async def _refresh_meta(self, filename):
        """Расход пластика берём из .3mf на карте памяти один раз на задание; нет файла — не страшно."""
        if not filename or filename == self.meta_for:
            return
        self.meta_for = filename
        self.meta = {}
        plate = plate_from_gcode_path(self.data.get("gcode_file"))
        self.meta = await asyncio.to_thread(self._load_meta, filename, plate)

    def _load_meta(self, filename, plate):
        _, code = split_credentials(self.api_key)
        for directory in BambuClient.FILE_DIRS:
            for ext in (".gcode.3mf", ".3mf"):
                path = f"{directory.rstrip('/')}/{filename}{ext}"
                try:
                    with ftps_session(self.host, code, 15) as ftp:
                        buffer = io.BytesIO()
                        ftp.retrbinary(f"RETR {path}", buffer.write)
                except (base.DriverError, ftplib.Error):
                    continue
                meta = read_3mf_meta(buffer.getvalue(), plate)
                if meta:
                    return meta
        return {}

    def _track(self, filename):
        """Запомнить активное задание; вернуть его запись (или None, если печати нет)."""
        job = _ACTIVE_JOBS.get(self.job_key)
        if not filename:
            return None
        if job and job["filename"] == filename:
            return job
        percent = _float(self.data.get("mc_percent"))
        elapsed = estimated_elapsed(percent, _float(self.data.get("mc_remaining_time")))
        start = time.time() - elapsed
        stable = self.data.get("task_id")
        stable_id = str(stable) if stable not in (None, "", "0", 0) else ""
        job = _ACTIVE_JOBS[self.job_key] = {
            "external_id": f"{filename}@{stable_id or round(start)}",
            "filename": filename,
            "start_time": start,
            "seen_start": percent < 2,  # увидели начало печати — время старта точное
        }
        return job

    async def _finish_if_ended(self, state, on_job):
        job = _ACTIVE_JOBS.get(self.job_key)
        if not job or state["status"] in (base.PRINTING, base.PAUSED):
            return
        _ACTIVE_JOBS.pop(self.job_key, None)
        gcode_state = (self.data.get("gcode_state") or "").upper()
        error = _int(self.data.get("print_error"))
        percent = max(job.get("last_percent", 0.0), 100.0 if gcode_state == "FINISH" else 0.0)
        if state["status"] == base.ERROR:
            status = "error"
        elif gcode_state == "FINISH" or percent >= 99.5:
            status = "completed"
        elif gcode_state == "FAILED" and error and error != CANCELLED_ERROR:
            status = "error"
        else:
            status = "cancelled"
        elapsed = job.get("last_elapsed", 0.0)
        total_g = self.meta.get("filament_g")
        total_m = self.meta.get("filament_m")
        share = 1.0 if status == "completed" else percent / 100
        await on_job(
            {
                "external_id": job["external_id"],
                "filename": job["filename"],
                "status": status,
                "start_time": job["start_time"],
                "end_time": time.time(),
                "print_duration": elapsed,
                "total_duration": elapsed,
                "filament_mm": round(total_m * 1000 * share, 1) if total_m else 0.0,
                "filament_g": round(total_g * share, 2) if total_g else None,
            },
            live=True,
        )
