"""Единый интерфейс драйверов и единая модель состояния принтера (ТЗ, раздел 4).

Состояние — обычный dict, его пишет коллектор и читает веб:

    {
      "status": "offline|ready|printing|paused|error",   # «завершено» и «обслуживание» добавляет веб
      "message": "текст ошибки или пусто",
      "faults": [str, ...],  # все доступные сообщения об ошибках/предупреждениях
      "filament": {"present": bool|None, "enabled": bool|None},  # None — нет достоверного датчика
      "temps": {"nozzle": [тек, цель], "bed": [тек, цель], "chamber": [тек, цель] | None},
      "job": None | {
          "filename": str, "progress": 0..1, "layer": int|None, "total_layers": int|None,
          "elapsed": сек, "remaining": сек|None, "filament_mm": float, "filament_g_total": float|None,
      },
      "updated": unix time,
    }
"""

import re

OFFLINE = "offline"
READY = "ready"
PRINTING = "printing"
PAUSED = "paused"
ERROR = "error"
FINISHED = "finished"  # завершено, ждёт снятия — признак хранится в БД
MAINTENANCE = "maintenance"  # обслуживание — появится на этапе ТО
SELF_TEST = "self_test"
MANUAL = "manual"

STATUS_LABELS = {
    OFFLINE: "Нет связи",
    READY: "Готов",
    PRINTING: "Печать",
    PAUSED: "Пауза",
    ERROR: "Ошибка",
    FINISHED: "Ждёт снятия",
    MAINTENANCE: "Обслуживание",
    SELF_TEST: "Самопроверка",
    MANUAL: "Ручной учёт",
}

_IGNORED_DASHBOARD_FAULT = re.compile(r"^\s*(?://\s*)?Unknown command\b", re.IGNORECASE)


def show_fault_on_dashboard(message):
    """Unknown-command notices remain in console logs but are not printer faults."""
    return bool(message) and not _IGNORED_DASHBOARD_FAULT.match(str(message))


class DriverError(Exception):
    """Принтер не ответил или ответил ошибкой. Текст — для пользователя."""


def offline_state(message="", updated=0.0):
    return {
        "status": OFFLINE,
        "message": message,
        "faults": [],
        "filament": {"present": None, "enabled": None},
        "temps": {},
        "job": None,
        "updated": updated,
    }


class BaseClient:
    """Синхронные запросы к принтеру из веба: проверка связи, команды, файлы."""

    def __init__(self, host, port, api_key="", profile=None, timeout=8):
        self.host = host
        self.port = port
        self.api_key = api_key
        self.profile = profile
        self.timeout = timeout

    def check(self):
        """Проверка связи. Возвращает dict с версиями и найденной камерой или бросает DriverError."""
        raise NotImplementedError

    def history_totals(self):
        """Наработка по истории принтера: {"print_seconds": float}."""
        raise NotImplementedError

    def pause(self):
        raise NotImplementedError

    def resume(self):
        raise NotImplementedError

    def cancel(self):
        raise NotImplementedError

    def heaters_off(self):
        """Выключить все нагреватели."""
        raise NotImplementedError

    def set_light(self, on):
        """Включить или выключить свет (если в профиле есть возможность light)."""
        raise NotImplementedError

    def list_files(self):
        """[{"path": str, "size": int, "modified": unix time}] — новые сверху."""
        raise NotImplementedError

    def start(self, filename):
        raise NotImplementedError

    def upload(self, fileobj, filename, start=False, progress=None):
        """progress(sent, total) — по мере отправки на принтер."""
        raise NotImplementedError

    def delete_file(self, path):
        raise NotImplementedError

    def rename_file(self, path, new_name):
        """new_name — новое имя файла (без пути: остаётся в той же папке, где лежал path)."""
        raise NotImplementedError

    def file_exists(self, path):
        """Есть ли файл с принтера по точному пути. По умолчанию — нет способа проверить."""
        return False


class BaseMonitor:
    """Постоянное соединение с принтером в коллекторе.

    run() вызывает on_state(state) при изменении и on_job(job, live=...) для итогов задания.
    Живые события и дочитанная история используют один стабильный ID. has_job_history
    указывает, умеет ли драйвер дочитывать итоги при подключении. Если API истории нет,
    активное задание должно передавать тот же external_id в state["job"] для сверки после обрыва.
    """

    has_job_history = True

    def __init__(self, host, port, api_key="", profile=None):
        self.host = host
        self.port = port
        self.api_key = api_key
        self.profile = profile

    async def run(self, on_state, on_job, history_since=0.0):
        raise NotImplementedError
