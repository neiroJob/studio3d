"""Драйвер bambu, профиль Bambu Lab A1 (MQTT 8883, камера TLS 6000, FTPS 990).

Статус — запись реального A1 в режиме ожидания без серийного номера и кода доступа
(web/tests/fixtures/bambu_a1_idle.json). Сеть не используется: MQTT-запросы подменяются,
камера и серийный номер проверяются на локальном TLS-сервере.
"""

import asyncio
import datetime
import io
import socket
import ssl
import struct
import threading
import zipfile

import pytest
from django.core.cache import cache

from printers.drivers import DRIVERS, bambu, base, client_for
from printers.drivers.bambu import BambuClient, BambuMonitor, derive_status, normalize
from printers.profiles import ProfileError, get_profile, parse_profile

from .fake_creality import load_fixture

A1 = get_profile("bambu_a1")
IDLE = load_fixture("bambu_a1_idle.json")["print"]
CODE = "12345678"


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    bambu._ACTIVE_JOBS.clear()
    yield
    cache.clear()
    bambu._ACTIVE_JOBS.clear()


def printing(**extra):
    return {
        **IDLE,
        "gcode_state": "RUNNING",
        "gcode_file": "Metadata/plate_1.gcode",
        "subtask_name": "Кубик",
        "task_id": "77",
        "mc_percent": 40,
        "mc_remaining_time": 30,
        "layer_num": 20,
        "total_layer_num": 50,
        "nozzle_temper": 215.0,
        "nozzle_target_temper": 220,
        **extra,
    }


# --- профиль и реестр ---------------------------------------------------------------------------


def test_profile():
    assert A1.driver == "bambu" and A1.port == 8883 and A1.camera_type == "bambu_tls"
    assert A1.has_snapshot and A1.snapshot_url == ""
    assert A1.can("light") and A1.can("start_file") and A1.can("pause")
    assert DRIVERS["bambu"] == (BambuClient, BambuMonitor)
    assert isinstance(client_for(profile=A1, host="10.0.0.9", port=8883, api_key=CODE), BambuClient)


def test_light_needs_some_source():
    base_profile = {
        "id": "x",
        "manufacturer": "M",
        "model": "X",
        "driver": "bambu",
        "capabilities": ["light"],
    }
    with pytest.raises(ProfileError):
        parse_profile(base_profile)
    assert parse_profile({**base_profile, "light": {"driver_native": True}}).can("light")


def test_other_profiles_have_no_bambu_camera():
    assert not get_profile("creality_k1c").has_snapshot
    assert get_profile("creality_k1").has_snapshot


def test_split_credentials():
    assert bambu.split_credentials(CODE) == (None, CODE)
    assert bambu.split_credentials(" SN01:abc ") == ("SN01", "abc")
    assert bambu.split_credentials("") == (None, "")


# --- состояние ----------------------------------------------------------------------------------


def test_idle():
    assert derive_status(IDLE) == (base.READY, "")
    state = normalize(IDLE, A1, now=100.0)
    assert state["status"] == base.READY and state["job"] is None and state["faults"] == []
    assert state["light"] is False
    assert state["temps"]["nozzle"] == [12.6, 0.0]
    assert state["temps"]["chamber"] is None  # у A1 нет закрытой камеры


def test_offline_and_partial():
    assert normalize({}, A1, connected=False)["status"] == base.OFFLINE
    assert normalize({"mc_percent": 5}, A1)["status"] == base.OFFLINE  # частичное обновление без статуса


def test_printing_job():
    state = normalize({**printing(), "_meta": {"filament_g": 20.0, "filament_m": 6.5}}, A1)
    assert state["status"] == base.PRINTING
    job = state["job"]
    assert job["filename"] == "Кубик" and job["progress"] == 0.4
    assert job["layer"] == 20 and job["total_layers"] == 50
    assert job["remaining"] == 1800 and job["elapsed"] == 1200
    assert job["filament_g_total"] == 20.0 and job["filament_mm"] == 2600.0


def test_job_filename_falls_back_to_gcode_file():
    data = printing(subtask_name="", gcode_file="/sdcard/part.gcode.3mf")
    assert bambu.job_filename(data) == "part"


def test_paused_with_error_and_runout():
    paused = printing(gcode_state="PAUSE", stg_cur=6)
    status, message = derive_status(paused)
    assert status == base.PAUSED and "пластик" in message
    state = normalize(paused, A1)
    assert state["filament"]["present"] is False and state["faults"]


def test_failed_with_error_vs_cancelled():
    failed = printing(gcode_state="FAILED", print_error=0x0500C011)
    status, message = derive_status(failed)
    assert status == base.ERROR and "0500C011" in message
    cancelled = printing(gcode_state="FAILED", print_error=bambu.CANCELLED_ERROR)
    assert derive_status(cancelled) == (base.READY, "")


def test_hms_serious_only():
    data = {**IDLE, "hms": [{"attr": 0x0C000300, "code": 0x00020001}, {"attr": 1, "code": 0x00040001}]}
    faults = bambu.hms_faults(data)
    assert len(faults) == 1 and "0C000300_00020001" in faults[0]
    assert normalize(data, A1)["faults"] == faults


# --- метаданные .3mf ----------------------------------------------------------------------------

SLICE_INFO = """<config><plate>
<metadata key="index" value="1"/><filament id="1" used_m="3.20" used_g="9.5"/>
<filament id="2" used_m="1.00" used_g="3.0"/></plate>
<plate><metadata key="index" value="2"/><filament id="1" used_m="9" used_g="30"/></plate></config>"""


def make_3mf(plate_png=b"\x89PNG-fake"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("Metadata/slice_info.config", SLICE_INFO)
        z.writestr("Metadata/plate_1.png", plate_png)
    return buf.getvalue()


def test_slice_info_and_thumbnail():
    assert bambu.parse_slice_info(SLICE_INFO, 1) == {"filament_g": 12.5, "filament_m": 4.2}
    assert bambu.parse_slice_info(SLICE_INFO, 2) == {"filament_g": 30.0, "filament_m": 9.0}
    assert bambu.parse_slice_info("не xml") == {}
    data = make_3mf()
    assert bambu.read_3mf_meta(data)["filament_g"] == 12.5
    assert bambu.read_3mf_thumbnail(data) == b"\x89PNG-fake"
    assert bambu.read_3mf_thumbnail(b"not a zip") is None
    assert bambu.plate_from_gcode_path("Metadata/plate_3.gcode") == 3


def test_list_line():
    line = "-rw-r--r--   1 root  root   1048576 Nov 29 18:20 Кубик.gcode.3mf"
    entry = bambu.parse_list_line(line, now=1_800_000_000)
    assert entry["name"] == "Кубик.gcode.3mf" and entry["size"] == 1048576 and not entry["is_dir"]
    assert entry["modified"] > 0
    assert bambu.parse_list_line("drwxr-xr-x 2 root root 0 Jan  1 2024 cache")["is_dir"]
    assert bambu.parse_list_line("мусор") is None
    old = bambu.parse_list_line("-rw-r--r-- 1 a b 5 Dec 31 23:59 x.3mf", now=1_700_000_000)
    assert old["modified"] < 1_700_000_000  # декабрь без года не бывает «в будущем»


# --- клиент: подмена MQTT ------------------------------------------------------------------------


class FakeRequest:
    """Подмена bambu._Request: запоминает отправленное, отвечает по подготовленному."""

    sent = []
    replies = {}

    def __init__(self, host, port, api_key, timeout):
        self.api_key = api_key

    def run(self, section, payload, match=None, want=None):
        FakeRequest.sent.append((section, payload))
        return FakeRequest.replies.get(
            payload.get("command"), {section: {"command": payload["command"], "result": "success"}}
        )


@pytest.fixture
def client(monkeypatch):
    FakeRequest.sent, FakeRequest.replies = [], {}
    monkeypatch.setattr(bambu, "_Request", FakeRequest)
    return BambuClient("10.0.0.9", 8883, CODE, A1)


def test_commands(client):
    client.pause()
    client.resume()
    client.cancel()
    client.heaters_off()
    client.set_light(True)
    client.set_light(False)
    sent = FakeRequest.sent
    assert [s[1]["command"] for s in sent[:3]] == ["pause", "resume", "stop"]
    assert sent[3] == ("print", {"command": "gcode_line", "param": "M104 S0\n"})
    assert sent[4][1]["param"] == "M140 S0\n"
    assert (
        sent[5][0] == "system"
        and sent[5][1]["led_node"] == "chamber_light"
        and sent[5][1]["led_mode"] == "on"
    )
    assert sent[6][1]["led_mode"] == "off"


def test_command_refused(client):
    FakeRequest.replies["pause"] = {"print": {"command": "pause", "result": "fail", "reason": "нельзя"}}
    with pytest.raises(base.DriverError, match="нельзя"):
        client.pause()


def test_unexpected_error_becomes_driver_error(client, monkeypatch):
    def broken(self, *args, **kwargs):
        raise RuntimeError("сбой")

    monkeypatch.setattr(FakeRequest, "run", broken)
    with pytest.raises(base.DriverError, match="Сбой связи с принтером"):
        client.start("cache/a.3mf")


def test_start_3mf_and_gcode(client):
    client.start("cache/Кубик.gcode.3mf")
    section, payload = FakeRequest.sent[-1]
    assert section == "print" and payload["command"] == "project_file"
    assert (
        payload["url"] == "file:///sdcard/cache/Кубик.gcode.3mf"
        and payload["param"] == "Metadata/plate_1.gcode"
    )
    assert payload["subtask_name"] == "Кубик" and payload["use_ams"] is False
    client.start("a.gcode")
    assert FakeRequest.sent[-1][1] == {"command": "gcode_file", "param": "/sdcard/a.gcode"}
    with pytest.raises(base.DriverError):
        client.start("a.stl")
    with pytest.raises(base.DriverError):
        client.start("../etc/a.3mf")


def test_check_and_history(client, monkeypatch):
    FakeRequest.replies["pushall"] = {"print": {"command": "push_status", **IDLE}}
    FakeRequest.replies["get_version"] = {
        "info": {"command": "get_version", "module": [{"name": "ota", "sw_ver": "01.09.00.00"}]}
    }
    monkeypatch.setattr(BambuClient, "snapshot", lambda self, timeout=5: b"\xff\xd8x\xff\xd9")
    result = client.check()
    assert result["klipper"] == "01.09.00.00" and result["camera_ok"] is True
    assert result["printer_state"] == base.STATUS_LABELS[base.READY]
    with pytest.raises(base.DriverError):
        client.history_totals()
    with pytest.raises(base.DriverError):
        client.read_head_tail("a.3mf")


# --- локальный TLS-сервер: серийный номер и камера ----------------------------------------------


def make_cert(common_name):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    return (
        cert.public_bytes(serialization.Encoding.PEM),
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        ),
    )


@pytest.fixture
def tls_server(tmp_path):
    cert, key = make_cert("01P00A000000000")
    (tmp_path / "c.pem").write_bytes(cert)
    (tmp_path / "k.pem").write_bytes(key)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(tmp_path / "c.pem", tmp_path / "k.pem")
    raw = socket.socket()
    raw.bind(("127.0.0.1", 0))
    raw.listen(5)
    box = {"auth": [], "frame": b"\xff\xd8camera-frame\xff\xd9"}

    def serve():
        while True:
            try:
                conn, _ = raw.accept()
            except OSError:
                return
            try:
                with ctx.wrap_socket(conn, server_side=True) as tls:
                    auth = b""
                    while len(auth) < 80:
                        chunk = tls.recv(80 - len(auth))
                        if not chunk:
                            break
                        auth += chunk
                    if len(auth) == 80:
                        box["auth"].append(auth)
                        tls.sendall(struct.pack("<IIII", len(box["frame"]), 0, 1, 0) + box["frame"])
            except (OSError, ssl.SSLError):
                pass

    threading.Thread(target=serve, daemon=True).start()
    box["port"] = raw.getsockname()[1]
    yield box
    raw.close()


def test_camera_frame(tls_server):
    frame = bambu.fetch_camera_frame("127.0.0.1", CODE, timeout=5, port=tls_server["port"])
    assert frame == tls_server["frame"]
    auth = tls_server["auth"][0]
    assert struct.unpack("<IIQ", auth[:16]) == (0x40, 0x3000, 0)
    assert auth[16:48].rstrip(b"\0") == b"bblp" and auth[48:].rstrip(b"\0") == CODE.encode()


def test_camera_bad_frame(tls_server):
    tls_server["frame"] = b"not a jpeg"
    with pytest.raises(base.DriverError):
        bambu.fetch_camera_frame("127.0.0.1", CODE, timeout=5, port=tls_server["port"])


def test_tls_close_without_close_notify_is_a_clean_end(tmp_path):
    """Принтер закрывает TLS без close_notify; на OpenSSL 3 это было SSL: UNEXPECTED_EOF_WHILE_READING."""
    cert, key = make_cert("x")
    (tmp_path / "c.pem").write_bytes(cert)
    (tmp_path / "k.pem").write_bytes(key)
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(tmp_path / "c.pem", tmp_path / "k.pem")
    raw = socket.socket()
    raw.bind(("127.0.0.1", 0))
    raw.listen(1)

    def serve():
        conn, _ = raw.accept()
        tls = server_ctx.wrap_socket(conn, server_side=True)
        tls.sendall(b"listing")
        tls.close()  # без unwrap(): close_notify не отправляется

    threading.Thread(target=serve, daemon=True).start()
    with raw, socket.create_connection(raw.getsockname(), timeout=5) as sock:
        with bambu._tls_context().wrap_socket(sock, server_hostname="x") as tls:
            data = b""
            while chunk := tls.recv(100):
                data += chunk
    assert data == b"listing"


class _Channel:
    """Data-канал, у которого unwrap() падает, как у принтера, не приславшего close_notify."""

    def __init__(self, payload):
        self.payload = payload
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True

    def unwrap(self):
        raise ssl.SSLEOFError(8, "EOF occurred in violation of protocol")

    def makefile(self, mode, encoding=None):
        return io.StringIO(self.payload.decode())

    def recv(self, size):
        chunk, self.payload = self.payload[:size], self.payload[size:]
        return chunk


def test_ftps_reads_do_not_unwrap_data_channel(monkeypatch):
    ftp = bambu.ImplicitFTPS(context=bambu._tls_context())
    monkeypatch.setattr(ftp, "sendcmd", lambda cmd: "200")
    monkeypatch.setattr(ftp, "voidcmd", lambda cmd: "200")
    monkeypatch.setattr(ftp, "voidresp", lambda: "226")
    monkeypatch.setattr(
        ftp,
        "transfercmd",
        lambda cmd, rest=None: _Channel(b"-rw-r--r-- 1 a b 5 Nov 1 10:00 x.3mf\r\nsecond\r\n"),
    )
    lines = []
    assert ftp.retrlines("LIST /", lines.append) == "226"
    assert lines == ["-rw-r--r-- 1 a b 5 Nov 1 10:00 x.3mf", "second"]
    chunks = []
    monkeypatch.setattr(ftp, "transfercmd", lambda cmd, rest=None: _Channel(b"0123456789"))
    assert ftp.retrbinary("RETR /x", chunks.append, blocksize=4) == "226"
    assert b"".join(chunks) == b"0123456789"


def test_camera_unreachable():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with pytest.raises(base.DriverError):
        bambu.fetch_camera_frame("127.0.0.1", CODE, timeout=1, port=port)


def test_serial_from_certificate(tls_server, monkeypatch):
    monkeypatch.setattr(bambu, "MQTT_PORT", tls_server["port"])
    bambu._SERIALS.clear()
    assert bambu.resolve_serial("127.0.0.1", CODE) == "01P00A000000000"
    assert bambu.resolve_serial("127.0.0.1", "SN9:" + CODE) == "SN9"  # явный серийник — без сети


# --- монитор ------------------------------------------------------------------------------------


class NoFilesMonitor(BambuMonitor):
    def _load_meta(self, filename, plate):
        return {"filament_g": 20.0, "filament_m": 6.5}


def push(**fields):
    return {"print": {"command": "push_status", **fields}}


def feed(monitor, messages):
    states, jobs = [], []

    async def on_state(state):
        states.append(state)

    async def on_job(job, live=False):
        jobs.append((job, live))

    async def go():
        for message in messages:
            await monitor.handle_message(message, on_state, on_job)

    asyncio.run(go())
    return states, jobs


def new_monitor():
    return NoFilesMonitor("10.0.0.9", 8883, CODE, A1)


def test_monitor_partial_before_full_is_ignored():
    states, _ = feed(new_monitor(), [push(mc_percent=3)])
    assert states == []


def test_monitor_merges_partial_updates():
    monitor = new_monitor()
    states, jobs = feed(monitor, [push(**IDLE), push(**printing()), push(mc_percent=45, layer_num=22)])
    assert [s["status"] for s in states] == [base.READY, base.PRINTING, base.PRINTING]
    job = states[-1]["job"]
    assert job["progress"] == 0.45 and job["layer"] == 22 and job["filename"] == "Кубик"
    assert job["external_id"].startswith("Кубик@77") and job["filament_g_total"] == 20.0
    assert jobs == []


def test_monitor_completed_job():
    monitor = new_monitor()
    _, jobs = feed(
        monitor,
        [
            push(**printing()),
            push(mc_percent=100, mc_remaining_time=0),
            push(gcode_state="FINISH", subtask_name="Кубик"),
        ],
    )
    ((job, live),) = jobs
    assert live and job["status"] == "completed" and job["filename"] == "Кубик"
    assert job["external_id"].startswith("Кубик@77")
    assert job["filament_g"] == 20.0 and job["filament_mm"] == 6500.0


def test_monitor_cancelled_job_counts_used_share():
    monitor = new_monitor()
    _, jobs = feed(
        monitor,
        [
            push(**printing()),
            push(mc_percent=50),
            push(gcode_state="FAILED", print_error=bambu.CANCELLED_ERROR, mc_percent=0, subtask_name=""),
        ],
    )
    ((job, _),) = jobs
    assert job["status"] == "cancelled" and job["filament_g"] == 10.0


def test_monitor_error_job():
    monitor = new_monitor()
    states, jobs = feed(monitor, [push(**printing()), push(gcode_state="FAILED", print_error=0x0500C011)])
    assert states[-1]["status"] == base.ERROR and states[-1]["faults"]
    assert jobs[0][0]["status"] == "error"


def test_monitor_job_survives_reconnect():
    first = new_monitor()
    _, jobs = feed(first, [push(**printing())])
    second = new_monitor()  # коллектор пересоздаёт монитор при переподключении
    states, jobs = feed(second, [push(**printing(mc_percent=60)), push(gcode_state="FINISH", mc_percent=100)])
    assert len(jobs) == 1 and jobs[0][0]["status"] == "completed"
    assert states[0]["job"]["external_id"].startswith("Кубик@77")


def test_monitor_no_history_flag():
    assert BambuMonitor.has_job_history is False


def test_monitor_run_uses_link(monkeypatch):
    """run(): подключение, полный статус из очереди → on_state; обрыв → ConnectionError."""

    class Link:
        def __init__(self, loop, queue):
            self.loop, self.queue = loop, queue
            self.stopped = False

        def start(self):
            self.queue.put_nowait(("message", push(**IDLE)))
            self.queue.put_nowait(("error", "обрыв"))

        def pushall(self):
            pass

        def stop(self):
            self.stopped = True

    links = []

    class M(BambuMonitor):
        def open_link(self, serial, code, loop, queue):
            links.append(Link(loop, queue))
            assert serial == "SN9" and code == CODE
            return links[-1]

    states = []

    async def on_state(state):
        states.append(state)

    async def on_job(job, live=False):
        pass

    with pytest.raises(ConnectionError, match="обрыв"):
        asyncio.run(M("10.0.0.9", 8883, "SN9:" + CODE, A1).run(on_state, on_job))
    assert [s["status"] for s in states] == [base.READY] and links[0].stopped
