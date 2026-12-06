"""Формы услуг, акций, заказов и приёма оплаты."""

from decimal import Decimal
from urllib.parse import urlsplit

from django import forms
from django.utils import timezone

from core.forms import BootstrapFormMixin
from core.templatetags.sfera import rub

from .executors import active_employees
from .models import Order, PipelineStage, PromoOffer, Service, ServicePhoto


class ServiceForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = Service
        fields = [
            "name",
            "price",
            "old_price",
            "cost_price",
            "duration_minutes",
            "is_express",
            "pause_start_min",
            "pause_duration_min",
            "is_active",
        ]
        labels = {
            "name": "Название",
            "price": "Цена, ₽",
            "old_price": "Старая цена, ₽",
            "cost_price": "Себестоимость, ₽",
            "duration_minutes": "Длительность, мин",
            "is_express": "Экспресс-услуга (5–15 минут)",
            "pause_start_min": "Пауза через, мин",
            "pause_duration_min": "Длительность паузы, мин",
            "is_active": "Показывать на публичной странице",
        }
        widgets = {
            "name": forms.TextInput(
                attrs={"placeholder": "Например, Замена масла и фильтров"}
            ),
            "price": forms.NumberInput(attrs={"step": "0.01", "min": "0"}),
            "old_price": forms.NumberInput(
                attrs={
                    "step": "0.01",
                    "min": "0",
                    "placeholder": "Например, 3000",
                }
            ),
            "cost_price": forms.NumberInput(attrs={"step": "0.01", "min": "0"}),
            "duration_minutes": forms.NumberInput(attrs={"step": "5", "min": "1"}),
            "pause_start_min": forms.NumberInput(
                attrs={"step": "5", "min": "0", "placeholder": "Например, 45"}
            ),
            "pause_duration_min": forms.NumberInput(
                attrs={"step": "5", "min": "0", "placeholder": "Например, 30"}
            ),
        }

    def __init__(self, *args, owner=None, **kwargs):
        self.owner = owner or getattr(kwargs.get("instance"), "owner", None)
        super().__init__(*args, **kwargs)

    def clean_name(self):
        name = (self.cleaned_data.get("name") or "").strip()
        if not name:
            raise forms.ValidationError("Введите название услуги.")
        if self.owner is not None:
            others = Service.objects.filter(owner=self.owner)
            if self.instance.pk:
                others = others.exclude(pk=self.instance.pk)
            needle = name.casefold()
            for service in others.only("id", "name"):
                if service.name.strip().casefold() == needle:
                    raise forms.ValidationError("Услуга с таким названием уже есть.")
        return name

    def clean_price(self):
        price = self.cleaned_data.get("price")
        if price is None or price < 0:
            raise forms.ValidationError("Цена не может быть отрицательной.")
        return price

    def clean_old_price(self):
        old_price = self.cleaned_data.get("old_price")
        if old_price is not None and old_price < 0:
            raise forms.ValidationError("Старая цена не может быть отрицательной.")
        return old_price

    def clean_cost_price(self):
        cost = self.cleaned_data.get("cost_price")
        if cost is None or cost < 0:
            raise forms.ValidationError("Себестоимость не может быть отрицательной.")
        return cost

    def clean_duration_minutes(self):
        duration = self.cleaned_data.get("duration_minutes")
        if duration is None or duration < 1:
            raise forms.ValidationError("Длительность должна быть хотя бы 1 минута.")
        if duration > 1440:
            raise forms.ValidationError("Длительность не может быть больше 24 часов.")
        return duration

    def clean(self):
        cleaned = super().clean()
        duration = cleaned.get("duration_minutes")
        is_express = cleaned.get("is_express")
        pause_start = cleaned.get("pause_start_min")
        pause_duration = cleaned.get("pause_duration_min")

        if is_express and duration and not 5 <= duration <= 15:
            self.add_error(
                "duration_minutes",
                "Экспресс-услуга должна длиться от 5 до 15 минут.",
            )
        if is_express and (pause_start or pause_duration):
            self.add_error(
                "is_express",
                "Для экспресс-услуги технологическая пауза не нужна.",
            )
        if pause_start or pause_duration:
            if not pause_start or not pause_duration:
                self.add_error(
                    "pause_start_min",
                    "Укажите и время начала паузы, и её длительность.",
                )
            elif duration and pause_start + pause_duration >= duration:
                self.add_error(
                    "pause_duration_min",
                    "Пауза должна закончиться до окончания услуги.",
                )
        return cleaned


class PromoOfferForm(BootstrapFormMixin, forms.ModelForm):
    """Акция мастера или партнёрское предложение в кабинете."""

    class Meta:
        model = PromoOffer
        fields = [
            "title",
            "description",
            "badge_text",
            "promo_code",
            "target_url",
            "is_featured",
            "expires_at",
            "is_active",
        ]
        labels = {
            "title": "Заголовок акции",
            "description": "Описание предложения",
            "badge_text": "Текст бейджа",
            "promo_code": "Промокод",
            "target_url": "Ссылка партнёра",
            "is_featured": "Закрепить под шапкой",
            "expires_at": "Действует до",
            "is_active": "Активна",
        }
        widgets = {
            "title": forms.TextInput(
                attrs={"placeholder": "Например, Скидка 20% на первый визит"}
            ),
            "description": forms.Textarea(
                attrs={
                    "rows": 3,
                    "placeholder": "Что получает клиент и какие условия акции.",
                }
            ),
            "badge_text": forms.TextInput(
                attrs={
                    "placeholder": "Акция, Партнёр, Бонус",
                    "maxlength": "32",
                }
            ),
            "promo_code": forms.TextInput(
                attrs={"placeholder": "SPRING20", "maxlength": "40"}
            ),
            "target_url": forms.URLInput(
                attrs={"placeholder": "https://partner.example/promo"}
            ),
            "expires_at": forms.DateInput(
                format="%Y-%m-%d", attrs={"type": "date"}
            ),
        }

    def __init__(self, *args, owner=None, **kwargs):
        self.owner = owner or getattr(kwargs.get("instance"), "owner", None)
        super().__init__(*args, **kwargs)
        self.fields["expires_at"].input_formats = ["%Y-%m-%d", "%d.%m.%Y"]
        self.fields["title"].required = True
        self.fields["badge_text"].required = False

    def clean_title(self):
        title = (self.cleaned_data.get("title") or "").strip()
        if not title:
            raise forms.ValidationError("Введите заголовок акции.")
        return title

    def clean_description(self):
        return (self.cleaned_data.get("description") or "").strip()

    def clean_badge_text(self):
        badge = (self.cleaned_data.get("badge_text") or "").strip()
        return badge or "Акция"

    def clean_promo_code(self):
        return (self.cleaned_data.get("promo_code") or "").strip()

    def clean_target_url(self):
        target = (self.cleaned_data.get("target_url") or "").strip()
        if not target:
            return ""
        parts = urlsplit(target)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise forms.ValidationError(
                "Ссылка должна начинаться с http:// или https://."
            )
        return target


class MultipleFileInput(forms.FileInput):
    """FileInput, которому разрешено принимать несколько файлов."""

    allow_multiple_selected = True


class MultipleFileField(forms.FileField):
    """FileField, который валидирует и возвращает список файлов."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault(
            "widget",
            MultipleFileInput(attrs={"multiple": True}),
        )
        super().__init__(*args, **kwargs)

    def clean(self, data, initial=None):
        if isinstance(data, (list, tuple)):
            files = [
                super(MultipleFileField, self).clean(item, initial)
                for item in data
                if item
            ]
            if not files:
                raise forms.ValidationError(
                    self.error_messages["required"], code="required"
                )
            return files
        return super().clean(data, initial)


class ServicePhotoCaptionForm(BootstrapFormMixin, forms.ModelForm):
    """Редактирование подписи к фотографии услуги."""

    class Meta:
        model = ServicePhoto
        fields = ["caption"]
        labels = {"caption": "Подпись к фото"}
        widgets = {
            "caption": forms.TextInput(
                attrs={
                    "placeholder": "Например, «До / после»",
                    "maxlength": "120",
                }
            )
        }

    def clean_caption(self):
        return (self.cleaned_data.get("caption") or "").strip()


class ServicePhotoUploadForm(BootstrapFormMixin, forms.Form):
    """Загрузка нескольких фотографий к услуге."""

    images = MultipleFileField(
        label="Фотографии",
        widget=MultipleFileInput(
            attrs={
                "multiple": True,
                "accept": "image/jpeg,image/png,image/webp",
            }
        ),
        help_text="JPG, PNG или WebP, до 10 МБ каждая.",
    )
    caption = forms.CharField(
        label="Подпись для новых фото",
        max_length=120,
        required=False,
        widget=forms.TextInput(
            attrs={
                "placeholder": "Например, «До / после»",
                "maxlength": "120",
            }
        ),
    )

    def clean_caption(self):
        return (self.cleaned_data.get("caption") or "").strip()


class OrderForm(BootstrapFormMixin, forms.ModelForm):
    """Создание и редактирование записи мастера."""

    class Meta:
        model = Order
        fields = [
            "client",
            "service",
            "executor",
            "scheduled_at",
            "total_amount",
            "work_details",
        ]
        labels = {
            "client": "Клиент",
            "service": "Услуга из прайса",
            "executor": "Исполнитель",
            "scheduled_at": "Дата и время",
            "total_amount": "Стоимость услуги, ₽",
            "work_details": "Работы и материалы",
        }
        widgets = {
            "scheduled_at": forms.DateTimeInput(
                format="%Y-%m-%dT%H:%M", attrs={"type": "datetime-local"}
            ),
            "total_amount": forms.NumberInput(attrs={"step": "0.01", "min": "0"}),
            "work_details": forms.Textarea(
                attrs={
                    "rows": 3,
                    "placeholder": "Марка масла, запчасти, формула краски, договорённости…"
                },
            ),
        }

    def __init__(self, *args, owner=None, allow_past=False, **kwargs):
        self.owner = owner or getattr(kwargs.get("instance"), "owner", None)
        self.allow_past = allow_past
        super().__init__(*args, **kwargs)

        if self.owner is not None:
            self.fields["client"].queryset = self.owner.clients.order_by("name")
            self.fields["service"].queryset = self.owner.services.order_by("name")

        self.fields["service"].required = False
        self.fields["service"].empty_label = "Без услуги"
        if self.owner is not None:
            employees = active_employees(self.owner)
            self.fields["executor"].queryset = employees
            self.fields["executor"].required = False
            self.fields["executor"].empty_label = "Владелец"
            if not employees.exists():
                self.fields.pop("executor", None)
        else:
            self.fields.pop("executor", None)
        self.fields["total_amount"].required = False
        self.fields["scheduled_at"].input_formats = [
            "%Y-%m-%dT%H:%M",
            "%Y-%m-%d %H:%M",
            "%Y-%m-%dT%H:%M:%S",
        ]
        # Устанавливаем минимальную дату для новых записей
        if not self.instance.pk and not self.allow_past:
            now = timezone.localtime()
            min_datetime = now.replace(minute=((now.minute // 15) * 15), second=0, microsecond=0)
            self.fields["scheduled_at"].widget.attrs["min"] = (
                min_datetime.strftime("%Y-%m-%dT%H:%M")
            )

    def clean(self):
        cleaned = super().clean()
        total = cleaned.get("total_amount")
        service = cleaned.get("service")
        if total is None:
            total = service.price if service else Decimal("0.00")
            cleaned["total_amount"] = total
        if total is not None and total < 0:
            self.add_error("total_amount", "Сумма не может быть отрицательной.")

        scheduled_at = cleaned.get("scheduled_at")
        if scheduled_at and not self.instance.pk and not self.allow_past:
            if timezone.is_naive(scheduled_at):
                scheduled_at = timezone.make_aware(
                    scheduled_at, timezone.get_current_timezone()
                )
            local = timezone.localtime(scheduled_at)
            now = timezone.localtime()
            
            # Проверка даты
            if local.date() < now.date():
                self.add_error(
                    "scheduled_at",
                    "Нельзя создать запись в прошлом. "
                    "Выберите сегодняшнюю или будущую дату.",
                )
            elif local.date() == now.date():
                # Проверка времени для сегодняшней даты
                # Округляем до 15-минутных интервалов
                rounded_minute = (local.minute // 15) * 15
                local_rounded = local.replace(minute=rounded_minute, second=0, microsecond=0)
                now_rounded = now.replace(minute=((now.minute // 15) * 15), second=0, microsecond=0)
                
                if local_rounded <= now_rounded:
                    self.add_error(
                        "scheduled_at",
                        "Это время уже прошло. Выберите более позднее время (следующий 15-минутный интервал).",
                    )
            # Проверка на будущее время для любых дат
            if scheduled_at <= timezone.now():
                self.add_error(
                    "scheduled_at",
                    "Нельзя создать запись в прошлом времени. "
                    "Выберите время в будущем.",
                )
        return cleaned

    def save(self, commit=True):
        order = super().save(commit=False)
        if order.service_id:
            order.service_name = order.service.name
            order.duration_minutes = order.service.duration_minutes
            if (
                "service" in self.changed_data
                and "total_amount" not in self.changed_data
            ):
                order.total_amount = order.service.price
        elif "service" in self.changed_data:
            order.service_name = ""
        if order.total_amount is None:
            order.total_amount = Decimal("0.00")
        if commit:
            order.save()
            self.save_m2m()
        return order


class PaymentForm(BootstrapFormMixin, forms.Form):
    """Единовременная полная оплата заказа, включая комбинированную."""

    payment_method = forms.ChoiceField(
        label="Способ оплаты",
        choices=[
            (Order.PAYMENT_CASH, "Наличные"),
            (Order.PAYMENT_CARD, "Карта"),
            (
                Order.PAYMENT_MIXED,
                "Комбинированная: наличные + карта",
            ),
            (Order.PAYMENT_TRANSFER, "Перевод"),
        ],
        initial=Order.PAYMENT_CASH,
        widget=forms.RadioSelect,
    )
    cash_amount = forms.DecimalField(
        label="Наличными, ₽",
        max_digits=10,
        decimal_places=2,
        min_value=Decimal("0.00"),
        required=False,
        widget=forms.NumberInput(
            attrs={"step": "0.01", "min": "0", "inputmode": "decimal"}
        ),
    )
    card_amount = forms.DecimalField(
        label="Картой, ₽",
        max_digits=10,
        decimal_places=2,
        min_value=Decimal("0.00"),
        required=False,
        widget=forms.NumberInput(
            attrs={"step": "0.01", "min": "0", "inputmode": "decimal"}
        ),
    )

    def __init__(self, *args, total_amount=None, **kwargs):
        self.total_amount = (
            Decimal(str(total_amount))
            if total_amount is not None
            else Decimal("0.00")
        )
        super().__init__(*args, **kwargs)

    def clean(self):
        cleaned = super().clean()
        method = cleaned.get("payment_method")
        cash = cleaned.get("cash_amount") or Decimal("0.00")
        card = cleaned.get("card_amount") or Decimal("0.00")

        if method == Order.PAYMENT_MIXED and cash + card != self.total_amount:
            self.add_error(
                "cash_amount",
                "Сумма наличных и карты должна быть равна "
                f"{rub(self.total_amount)}.",
            )
        return cleaned
