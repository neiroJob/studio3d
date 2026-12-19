import re
from decimal import Decimal
from ipaddress import IPv4Address
from urllib.parse import urlsplit

from django import forms

from .models import Printer
from .profiles import all_profiles


class PrinterForm(forms.ModelForm):
    """Добавление и настройки принтера (ТЗ, раздел 4: «Добавление принтера»)."""

    profile_id = forms.ChoiceField(label="Модель")
    port = forms.IntegerField(
        label="Порт API",
        required=False,
        min_value=1,
        max_value=65535,
        help_text="Оставьте пустым для порта из адреса или профиля модели.",
    )
    api_key = forms.CharField(
        label="API-ключ",
        required=False,
        widget=forms.PasswordInput(render_value=True),
        help_text="Только если на принтере включена авторизация Moonraker.",
    )
    print_hours_base = forms.DecimalField(
        label="Часы печати до подключения",
        required=False,
        min_value=0,
        max_digits=10,
        decimal_places=1,
        help_text="Подставляется из истории принтера при проверке связи.",
    )

    class Meta:
        model = Printer
        fields = [
            "profile_id",
            "access_level",
            "name",
            "host",
            "port",
            "zone",
            "power_w",
            "purchase_cost",
            "amortization_hours",
            "enabled",
        ]
        widgets = {
            "host": forms.TextInput(
                attrs={"placeholder": "printer.local", "autocapitalize": "none", "spellcheck": "false"}
            ),
            "name": forms.TextInput(attrs={"placeholder": "например, Q1Pro-01"}),
            "zone": forms.TextInput(attrs={"placeholder": "Зал печати"}),
        }
        help_texts = {
            "power_w": "Средняя мощность при печати — для расчёта электроэнергии.",
            "amortization_hours": "За сколько часов печати принтер должен окупиться.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["profile_id"].choices = [("", "—")] + [
            (p.id, p.title) for p in sorted(all_profiles().values(), key=lambda p: p.title)
        ]
        self.fields["host"].label = "IP-адрес или имя узла"
        self.fields["host"].required = False
        self.fields["host"].help_text = "Можно указать порт API через двоеточие. Закрепите IP в роутере."
        self.fields["access_level"].required = False
        if self.instance.pk:
            self.fields["api_key"].initial = self.instance.api_key
            self.fields["print_hours_base"].initial = Decimal(
                f"{self.instance.print_seconds_base / 3600:.1f}"
            )
            self.fields["print_hours_base"].help_text = "Наработка до подключения к системе."
        else:
            self.fields.pop("enabled")
        # У ручного принтера нет подключения. Не сохраняем прежний адрес и ключ даже при POST без JS.
        if self.is_bound and self.data.get(self.add_prefix("profile_id")) == "manual":
            for name in ("host", "port", "api_key", "access_level", "enabled"):
                if name in self.fields:
                    self.fields[name].disabled = True
            self.initial.update(
                host="", port=1, api_key="", access_level=Printer.Access.OBSERVE, enabled=False
            )

    def clean_host(self):
        address = self.cleaned_data["host"]
        if self.cleaned_data.get("profile_id") == "manual":
            return ""
        if not address:
            raise forms.ValidationError("Укажите IP-адрес или имя принтера.")
        try:
            url = urlsplit(address if "://" in address else f"//{address}")
            host = url.hostname or ""
            if (
                url.scheme not in ("", "http", "https")
                or url.username is not None
                or not re.fullmatch(r"[\w.-]+", host)
                or ".." in host
                or url.netloc.endswith(":")
                or url.port == 0
            ):
                raise ValueError
            if re.fullmatch(r"[\d.]+", host):
                IPv4Address(host)
        except ValueError as exc:
            raise forms.ValidationError(
                "Укажите IPv4-адрес или имя принтера, при необходимости с портом от 1 до 65535."
            ) from exc
        self._address_port = url.port
        return host

    def clean(self):
        data = super().clean()
        profile = all_profiles().get(data.get("profile_id"))
        if "access_level" in data and not data["access_level"]:
            # В уже открытой форме до обновления этого поля ещё нет.
            data["access_level"] = self.instance.access_level
        if profile and profile.driver != "manual" and "host" in data and "port" in data:
            if data["port"] is None:
                data["port"] = self._address_port or profile.port
            elif self._address_port is not None and data["port"] != self._address_port:
                self.add_error("port", "В адресе и в поле «Порт API» указаны разные порты. Оставьте один.")
        return data

    def save(self, commit=True):
        printer = super().save(commit=False)
        if printer.is_manual:
            printer.enabled = False
        printer.port = self.cleaned_data["port"]
        printer.api_key = self.cleaned_data.get("api_key", "")
        hours = self.cleaned_data.get("print_hours_base")
        # При изменении других настроек не теряем исходные секунды из-за округления поля до 0,1 ч.
        if hours is not None and "print_hours_base" in self.changed_data:
            printer.print_seconds_base = int(hours * 3600)
        if commit:
            printer.save()
        return printer


class UploadForm(forms.Form):
    file = forms.FileField(label="Файл G-code")
    start = forms.BooleanField(label="Сразу запустить печать", required=False)

    def clean_file(self):
        f = self.cleaned_data["file"]
        if not f.name.lower().endswith((".gcode", ".gco", ".g", ".3mf")):
            raise forms.ValidationError("Нужен файл G-code (.gcode) или проект .3mf (Bambu Studio).")
        return f
