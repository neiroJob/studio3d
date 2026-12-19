from django import forms
from django.core.exceptions import ValidationError
from django.utils.formats import localize

from .models import OrderItem, StockItem
from .stock_models import PrinterStockSetup, PrintStockRun, Spool


def _item_label(item):
    return f"{item.name} · {localize(item.quantity)} {item.unit} · {item.group.name}"


class SpoolSelect(forms.Select):
    """Форма документа связывает варианты с позицией по ID, а не по названию."""

    def create_option(self, name, value, *args, **kwargs):
        option = super().create_option(name, value, *args, **kwargs)
        if value:
            option["attrs"]["data-item"] = value.instance.item_id
        return option


class SpoolForm(forms.ModelForm):
    opening = forms.BooleanField(
        label="Распределить старый остаток (не создавать повторный приход)", required=False
    )

    class Meta:
        model = Spool
        fields = [
            "item",
            "code",
            "nominal_g",
            "remaining_g",
            "tare_g",
            "purchase_price",
            "location",
            "status",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        item = self.fields["item"]
        if self.instance.pk:
            # В форме изменения материал зафиксирован, в том числе у архивной позиции.
            item.queryset = StockItem.objects.filter(pk=self.instance.item_id).select_related("group")
        else:
            item.queryset = StockItem.objects.filter(
                is_archived=False, finished_product=False
            ).select_related("group")
        item.empty_label = "Выберите материал"
        item.label_from_instance = _item_label
        self.fields["nominal_g"].help_text = "Только пластик, без тары: например, 750 или 1000 г."
        self.fields["status"].help_text = (
            "При нулевом остатке катушка считается израсходованной. "
            "После расхода пластика запечатанная катушка станет открытой."
        )
        if self.instance.pk:
            self.initial["status"] = self.instance.status_for_balance()

    def clean(self):
        data = super().clean()
        item = data.get("item")
        if item and item.is_archived:
            self.add_error("item", "Сначала восстановите позицию из архива.")
        if item and not item.grams_per_unit:
            self.add_error(
                "item",
                "Откройте Склад → Остатки → Изменить у этого материала. "
                "Выберите единицу «Граммы (г)» и пересчитайте остаток в граммы. "
                "Затем вернитесь к приходу катушки.",
            )
        if data.get("remaining_g") is not None and data.get("nominal_g") is not None:
            if data["remaining_g"] > data["nominal_g"]:
                self.add_error("remaining_g", "Остаток не может превышать номинальный вес.")
        return data


class StockSetupForm(forms.ModelForm):
    class Meta:
        model = PrinterStockSetup
        fields = ["spool", "order_item", "output_item", "output_quantity"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["spool"].queryset = Spool.objects.filter(
            item__is_archived=False, remaining_g__gt=0
        ).select_related("item")
        self.fields["spool"].empty_label = "Без катушки"
        self.fields["order_item"].queryset = OrderItem.objects.filter(order__status__is_final=False)
        self.fields["order_item"].empty_label = "Без привязки к заказу"
        self.fields["order_item"].label_from_instance = lambda item: f"Изделие #{item.pk} · {item.name}"
        self.fields["output_item"].queryset = StockItem.objects.filter(
            is_archived=False, finished_product=True, unit="шт"
        )
        self.fields["output_item"].empty_label = "Без оприходования"

    def clean(self):
        data = super().clean()
        if (
            self.instance.printer_id
            and PrintStockRun.objects.filter(printer_id=self.instance.printer_id, state="active").exists()
        ):
            raise ValidationError("Во время печати нельзя менять привязку катушки и изделия.")
        if self.instance.printer_id:
            from printers.state import read_state

            state = read_state(self.instance.printer_id) or {}
            if state.get("status") in ("printing", "paused"):
                raise ValidationError("Настройте катушку и выпуск до запуска печати, на свободном принтере.")
        if (data.get("order_item") or data.get("output_item")) and "spool" in data and not data["spool"]:
            self.add_error("spool", "Выберите катушку. Без неё расход и выпуск не учитываются.")
        if data.get("order_item") and data.get("spool"):
            if data["order_item"].plastic_id != data["spool"].item_id:
                self.add_error("order_item", "Материал заказа должен совпадать с материалом катушки.")
        if data.get("order_item") and not data.get("output_item"):
            self.add_error("output_item", "Выберите готовое изделие для оприходования после снятия.")
        return data


class MovementForm(forms.Form):
    kind = forms.ChoiceField(
        label="Операция",
        choices=[
            ("income", "Приход"),
            ("writeoff", "Списание"),
            ("count", "Инвентаризация: фактический остаток"),
        ],
    )
    item = forms.ModelChoiceField(
        label="Позиция",
        queryset=StockItem.objects.filter(is_archived=False).select_related("group"),
        empty_label="Выберите позицию",
    )
    spool = forms.ModelChoiceField(
        label="Катушка (если пластик)",
        queryset=Spool.objects.select_related("item"),
        required=False,
        empty_label="Без катушки",
        widget=SpoolSelect,
    )
    quantity = forms.DecimalField(
        label="Количество в единицах позиции (для катушки — г)", min_value=0, max_digits=10, decimal_places=2
    )
    reason = forms.CharField(label="Основание / причина", max_length=255)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["item"].label_from_instance = _item_label
        self.fields["spool"].label_from_instance = lambda spool: (
            f"{spool.code} · {localize(spool.remaining_g)} г · {spool.item.name}"
        )

    def clean(self):
        data = super().clean()
        item, spool = data.get("item"), data.get("spool")
        # Черновик нельзя отредактировать после сохранения. Проверяем связь
        # сразу, а доступный вес и резерв по-прежнему проверяет проведение.
        if item and "spool" in data:
            if spool and (spool.item_id != item.pk or not item.grams_per_unit):
                self.add_error("spool", "Катушка не соответствует выбранной позиции.")
            elif not spool and item.spools.exists():
                self.add_error("spool", "Выберите катушку этой позиции для изменения веса.")
        return data


class CorrectionForm(forms.Form):
    weight = forms.DecimalField(
        label="Уточнённый суммарный расход задания, г", min_value=0, max_digits=10, decimal_places=2
    )
    reason = forms.CharField(label="Причина корректировки", max_length=180)
