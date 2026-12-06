"""Этапы воронки, услуги и заказы Сфера."""

from decimal import Decimal
from io import BytesIO
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db import models
from django.utils import timezone
from PIL import Image, ImageOps, UnidentifiedImageError


class PipelineStage(models.Model):
    """Настраиваемый мастером этап воронки (колонка канбана)."""

    COLOR_PRIMARY = "primary"
    COLOR_WARNING = "warning"
    COLOR_INFO = "info"
    COLOR_SUCCESS = "success"
    COLOR_SECONDARY = "secondary"
    COLORS = [
        (COLOR_PRIMARY, "Синий"),
        (COLOR_WARNING, "Жёлтый"),
        (COLOR_INFO, "Голубой"),
        (COLOR_SUCCESS, "Зелёный"),
        (COLOR_SECONDARY, "Серый"),
    ]
    COLOR_VALUES = [value for value, _ in COLORS]

    TEMPLATES = {
        "quick": {
            "title": "Быстрые услуги",
            "description": "Маникюр, стрижка, шиномонтаж, диагностика — короткий цикл.",
            "stages": [
                {"name": "Новая заявка", "color": COLOR_PRIMARY, "is_final": False},
                {"name": "Подтверждено", "color": COLOR_INFO, "is_final": False},
                {"name": "В работе", "color": COLOR_WARNING, "is_final": False},
                {"name": "Выполнено", "color": COLOR_SUCCESS, "is_final": True},
            ],
        },
        "complex": {
            "title": "Сложные заказы / Изготовление",
            "description": "Замер, предоплата, производство и сдача под ключ.",
            "stages": [
                {"name": "Новая заявка", "color": COLOR_PRIMARY, "is_final": False},
                {"name": "Замер / Осмотр", "color": COLOR_INFO, "is_final": False},
                {"name": "Предоплата", "color": COLOR_WARNING, "is_final": False},
                {
                    "name": "В работе / Изготовление",
                    "color": COLOR_SECONDARY,
                    "is_final": False,
                },
                {"name": "Выполнено", "color": COLOR_SUCCESS, "is_final": True},
            ],
        },
    }

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name="Мастер",
        on_delete=models.CASCADE,
        related_name="pipeline_stages",
    )
    name = models.CharField("Название этапа", max_length=80)
    order = models.PositiveIntegerField("Порядок", default=0)
    color = models.CharField(
        "Цвет", max_length=16, choices=COLORS, default=COLOR_PRIMARY
    )
    is_final = models.BooleanField(
        "Финальный этап", default=False, help_text="Этап успешного завершения заказа."
    )

    class Meta:
        verbose_name = "Этап воронки"
        verbose_name_plural = "Этапы воронки"
        ordering = ["order", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["owner", "name"], name="unique_stage_name_per_owner"
            )
        ]

    def __str__(self) -> str:
        return self.name

    @property
    def badge_class(self) -> str:
        return f"text-bg-{self.color}"

    @property
    def is_first(self) -> bool:
        return not PipelineStage.objects.filter(
            owner_id=self.owner_id, order__lt=self.order
        ).exists()

    @classmethod
    def seed_defaults(cls, owner, template: str = "quick"):
        """Базовые этапы для нового мастера."""
        return cls.apply_template(owner, template)

    @classmethod
    def apply_template(cls, owner, template_key: str, replace: bool = False) -> int:
        """Приводит воронку к шаблону, добавляя недостающие этапы.

        replace=True пересобирает воронку с нуля, но только пока у мастера
        нет заказов — историю нельзя потерять. Существующие этапы с теми же
        названиями сохраняются и встают на свои места, а пользовательские
        этапы-дополнения уходят в конец.
        """
        template = cls.TEMPLATES.get(template_key)
        if template is None:
            raise ValueError(f"Неизвестный шаблон воронки: {template_key}")

        if replace and not Order.objects.filter(owner=owner).exists():
            cls.objects.filter(owner=owner).delete()

        existing = list(cls.objects.filter(owner=owner))
        by_name = {stage.name.strip().casefold(): stage for stage in existing}
        template_names = set()
        created = 0

        for index, item in enumerate(template["stages"], start=1):
            key = item["name"].strip().casefold()
            template_names.add(key)
            stage = by_name.get(key)
            if stage is None:
                cls.objects.create(
                    owner=owner,
                    name=item["name"],
                    order=index,
                    color=item["color"],
                    is_final=item["is_final"],
                )
                created += 1
                continue

            updates = []
            if stage.order != index:
                stage.order = index
                updates.append("order")
            if stage.color != item["color"]:
                stage.color = item["color"]
                updates.append("color")
            if stage.is_final != item["is_final"]:
                stage.is_final = item["is_final"]
                updates.append("is_final")
            if updates:
                stage.save(update_fields=updates)

        next_order = len(template["stages"]) + 1
        extras = [
            stage
            for stage in existing
            if stage.name.strip().casefold() not in template_names
        ]
        for stage in sorted(extras, key=lambda item: (item.order, item.pk)):
            # Этапы без заказов при загрузке шаблона убираем, а этапы с историей
            # сохраняем и переносим в конец, чтобы ничего не потерять.
            if not stage.orders.exists():
                stage.delete()
                continue
            if stage.order < next_order:
                stage.order = next_order
                stage.save(update_fields=["order"])
            next_order = max(next_order, stage.order) + 1

        return created


class Service(models.Model):
    """Услуга мастера с ценой, себестоимостью и длительностью."""

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name="Мастер",
        on_delete=models.CASCADE,
        related_name="services",
    )
    name = models.CharField("Название услуги", max_length=160)
    price = models.DecimalField(
        "Цена", max_digits=10, decimal_places=2, default=Decimal("0.00")
    )
    old_price = models.DecimalField(
        "Старая цена",
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Если указать цену выше текущей, на публичной странице появится скидка.",
    )
    cost_price = models.DecimalField(
        "Себестоимость",
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
        help_text="Расходники и материалы — вычитаются из прибыли.",
    )
    duration_minutes = models.PositiveIntegerField("Длительность, мин", default=60)
    is_express = models.BooleanField(
        "Экспресс-услуга",
        default=False,
        help_text="Быстрая услуга на 5–15 минут: её можно вклинить в свободное окно.",
    )
    pause_start_min = models.PositiveIntegerField(
        "Технологическая пауза, через мин",
        null=True,
        blank=True,
        help_text="Через сколько минут от начала услуги мастер освобождается.",
    )
    pause_duration_min = models.PositiveIntegerField(
        "Длительность паузы, мин",
        null=True,
        blank=True,
        help_text="Сколько минут клиент ждёт, пока мастер свободен.",
    )
    is_active = models.BooleanField(
        "Показывать на публичной странице", default=True
    )
    created_at = models.DateTimeField("Создана", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлена", auto_now=True)

    class Meta:
        verbose_name = "Услуга"
        verbose_name_plural = "Услуги"
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["owner", "name"], name="unique_service_name_per_owner"
            )
        ]

    def __str__(self) -> str:
        return self.name

    @property
    def margin(self) -> Decimal:
        return self.price - self.cost_price

    @property
    def discount_percent(self) -> int:
        """Целый процент скидки: старая цена выше текущей."""
        if self.old_price is None or self.old_price <= self.price:
            return 0
        if self.old_price <= 0:
            return 0
        discount = (self.old_price - self.price) / self.old_price * 100
        return int(discount.quantize(Decimal("1")))

    @property
    def has_discount(self) -> bool:
        return self.old_price is not None and self.old_price > self.price

    @property
    def margin_percent(self) -> Decimal:
        if self.price <= 0:
            return Decimal("0.00")
        return (self.margin / self.price * 100).quantize(Decimal("0.1"))

    @property
    def duration_label(self) -> str:
        hours, minutes = divmod(self.duration_minutes, 60)
        if hours and minutes:
            return f"{hours} ч {minutes} мин"
        if hours:
            return f"{hours} ч"
        return f"{minutes} мин"

    @property
    def has_technological_pause(self) -> bool:
        if not self.pause_start_min or not self.pause_duration_min:
            return False
        pause_end = self.pause_start_min + self.pause_duration_min
        return 0 < self.pause_start_min and pause_end < self.duration_minutes

    def clean(self):
        super().clean()
        if self.is_express and not 5 <= self.duration_minutes <= 15:
            raise ValidationError(
                {
                    "duration_minutes": (
                        "Экспресс-услуга должна длиться от 5 до 15 минут."
                    )
                }
            )
        if self.is_express and (self.pause_start_min or self.pause_duration_min):
            raise ValidationError(
                {
                    "is_express": (
                        "Для экспресс-услуги технологическая пауза не нужна."
                    )
                }
            )
        if self.pause_start_min or self.pause_duration_min:
            if not self.pause_start_min or not self.pause_duration_min:
                raise ValidationError(
                    {
                        "pause_start_min": (
                            "Укажите и время начала паузы, и её длительность."
                        )
                    }
                )
            if (
                self.pause_start_min + self.pause_duration_min
                >= self.duration_minutes
            ):
                raise ValidationError(
                    {
                        "pause_duration_min": (
                            "Пауза должна закончиться до окончания услуги."
                        )
                    }
                )


class ServicePhoto(models.Model):
    """Фотография примера работы, привязанная к услуге мастера."""

    MAX_PHOTOS = 6
    MAX_SOURCE_SIZE = 10 * 1024 * 1024
    MAX_SIDE = 1200
    WEBP_QUALITY = 82
    ALLOWED_FORMATS = {"JPEG", "PNG", "WEBP"}

    service = models.ForeignKey(
        Service,
        verbose_name="Услуга",
        on_delete=models.CASCADE,
        related_name="photos",
    )
    image = models.ImageField("Фотография", upload_to="services/%Y/%m/")
    caption = models.CharField("Подпись к фото", max_length=120, blank=True)
    order = models.PositiveIntegerField("Порядок", default=0)
    created_at = models.DateTimeField("Загружена", auto_now_add=True)

    class Meta:
        verbose_name = "Фотография услуги"
        verbose_name_plural = "Фотографии услуг"
        ordering = ["order", "id"]
        indexes = [models.Index(fields=["service", "order"])]

    def __str__(self) -> str:
        return self.caption or f"Фото услуги «{self.service.name}»"

    @classmethod
    def validate_source_image(cls, upload):
        """Проверяет исходный файл: размер и реальный формат изображения."""
        if upload is None:
            raise ValidationError("Выберите файл изображения.")
        if getattr(upload, "size", 0) > cls.MAX_SOURCE_SIZE:
            limit_mb = cls.MAX_SOURCE_SIZE // (1024 * 1024)
            raise ValidationError(f"Файл больше {limit_mb} МБ.")

        try:
            with Image.open(upload) as image:
                image_format = (image.format or "").upper()
                image.verify()
        except (UnidentifiedImageError, OSError, ValueError) as error:
            raise ValidationError("Не удалось прочитать изображение.") from error
        finally:
            try:
                upload.seek(0)
            except (AttributeError, OSError):
                pass

        if image_format not in cls.ALLOWED_FORMATS:
            raise ValidationError("Поддерживаются только JPG, PNG и WebP.")
        return image_format

    def _check_photo_limit(self) -> None:
        if not self.service_id:
            return
        siblings = ServicePhoto.objects.filter(service_id=self.service_id)
        if self.pk:
            siblings = siblings.exclude(pk=self.pk)
        if siblings.count() >= self.MAX_PHOTOS:
            raise ValidationError(
                f"К услуге можно добавить не более {self.MAX_PHOTOS} фотографий."
            )

    def _convert_to_webp(self) -> None:
        """Поворачивает по EXIF, уменьшает до 1200 px и сохраняет в WebP."""
        source = self.image
        self.validate_source_image(source)

        try:
            with Image.open(source) as original:
                image = ImageOps.exif_transpose(original)
                image.load()

                if image.mode in ("RGBA", "LA") or (
                    image.mode == "P" and "transparency" in image.info
                ):
                    rgba = image.convert("RGBA")
                    background = Image.new("RGB", rgba.size, (255, 255, 255))
                    background.paste(rgba, mask=rgba.getchannel("A"))
                    image = background
                else:
                    image = image.convert("RGB")

                image.thumbnail(
                    (self.MAX_SIDE, self.MAX_SIDE),
                    getattr(Image, "Resampling", Image).LANCZOS,
                )
                buffer = BytesIO()
                image.save(
                    buffer,
                    format="WEBP",
                    quality=self.WEBP_QUALITY,
                    method=6,
                )
        except ValidationError:
            raise
        except (UnidentifiedImageError, OSError, ValueError) as error:
            raise ValidationError(
                "Не удалось обработать изображение."
            ) from error

        original_name = Path(getattr(source, "name", "") or "photo").stem[:80]
        self.image = ContentFile(
            buffer.getvalue(), name=f"{original_name or 'photo'}.webp"
        )

    def save(self, *args, **kwargs):
        self._check_photo_limit()
        if self.image and not getattr(self.image, "_committed", False):
            self._convert_to_webp()
        super().save(*args, **kwargs)


class PromoOffer(models.Model):
    """Акция мастера или нативное партнёрское предложение.

    Показывается на публичной странице, пока включена и не истекла дата.
    Переходы по ссылке партнёра считаются в clicks_count.
    """

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name="Мастер",
        on_delete=models.CASCADE,
        related_name="promo_offers",
    )
    title = models.CharField("Заголовок акции", max_length=120)
    description = models.TextField("Описание предложения", blank=True)
    badge_text = models.CharField(
        "Текст бейджа", max_length=32, default="Акция"
    )
    promo_code = models.CharField("Промокод", max_length=40, blank=True)
    target_url = models.URLField("Ссылка партнёра", blank=True)
    is_featured = models.BooleanField(
        "Закрепить под шапкой",
        default=False,
        help_text="Главная акция месяца — показывается отдельной карточкой.",
    )
    expires_at = models.DateField("Действует до", null=True, blank=True)
    clicks_count = models.PositiveIntegerField("Переходов", default=0)
    is_active = models.BooleanField("Активна", default=True)
    created_at = models.DateTimeField("Создана", auto_now_add=True)

    class Meta:
        verbose_name = "Акция"
        verbose_name_plural = "Акции"
        ordering = ["-is_featured", "-created_at", "-id"]
        indexes = [models.Index(fields=["owner", "is_active"])]

    def __str__(self) -> str:
        return self.title

    @property
    def is_expired(self) -> bool:
        return bool(
            self.expires_at and self.expires_at < timezone.localdate()
        )

    @property
    def is_live(self) -> bool:
        return self.is_active and not self.is_expired

    @property
    def status_label(self) -> str:
        if self.is_expired:
            return "Истекла"
        if self.is_active:
            return "Активна"
        return "Выключена"

    @property
    def status_class(self) -> str:
        return "status-pill--on" if self.is_live else "status-pill--off"

    @property
    def has_action(self) -> bool:
        return bool(self.promo_code or self.target_url)


class Employee(models.Model):
    """Сотрудник мастерской владельца — не отдельный аккаунт платформы."""

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="employees",
        verbose_name="Владелец",
    )
    name = models.CharField("Имя", max_length=120)
    role = models.CharField("Роль", max_length=80, blank=True)
    is_active = models.BooleanField("Активен", default=True)
    created_at = models.DateTimeField("Создан", auto_now_add=True)

    class Meta:
        verbose_name = "Сотрудник"
        verbose_name_plural = "Сотрудники"
        ordering = ("name", "id")

    def __str__(self) -> str:
        return f"{self.name} · {self.role}" if self.role else self.name


class Order(models.Model):
    """Запись клиента: сделка, визит или заказ на изготовление."""

    STATUS_NEW = "new"
    STATUS_CONFIRMED = "confirmed"
    STATUS_IN_PROGRESS = "in_progress"
    STATUS_TO_PAY = "to_pay"
    STATUS_DONE = "done"
    STATUS_CHOICES = [
        (STATUS_NEW, "Новая заявка"),
        (STATUS_CONFIRMED, "Подтверждено"),
        (STATUS_IN_PROGRESS, "В работе"),
        (STATUS_TO_PAY, "К оплате"),
        (STATUS_DONE, "Выполнено"),
    ]
    STATUS_LABELS = dict(STATUS_CHOICES)
    STATUS_SHORT_LABELS = {
        STATUS_NEW: "Новая",
        STATUS_CONFIRMED: "Подтв.",
        STATUS_IN_PROGRESS: "В работе",
        STATUS_TO_PAY: "К оплате",
        STATUS_DONE: "Выполнено",
    }
    STATUS_COLORS = {
        STATUS_NEW: "primary",
        STATUS_CONFIRMED: "info",
        STATUS_IN_PROGRESS: "warning",
        STATUS_TO_PAY: "danger",
        STATUS_DONE: "success",
    }
    STATUS_FLOW = {
        STATUS_NEW: STATUS_CONFIRMED,
        STATUS_CONFIRMED: STATUS_IN_PROGRESS,
        STATUS_IN_PROGRESS: STATUS_TO_PAY,
    }

    PAYMENT_CASH = "cash"
    PAYMENT_CARD = "card"
    PAYMENT_MIXED = "mixed"
    PAYMENT_TRANSFER = "transfer"
    PAYMENT_NONE = "none"
    PAYMENT_CHOICES = [
        (PAYMENT_CASH, "Наличные"),
        (PAYMENT_CARD, "Карта"),
        (PAYMENT_MIXED, "Комбинированная: наличные + карта"),
        (PAYMENT_TRANSFER, "Перевод"),
        (PAYMENT_NONE, "Без оплаты"),
    ]

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name="Мастер",
        on_delete=models.CASCADE,
        related_name="orders",
    )
    executor = models.ForeignKey(
        Employee,
        verbose_name="Исполнитель",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="orders",
        help_text="Владелец или сотрудник мастерской, который выполняет заказ.",
    )
    client = models.ForeignKey(
        "core.Client",
        verbose_name="Клиент",
        on_delete=models.CASCADE,
        related_name="orders",
    )
    service = models.ForeignKey(
        Service,
        verbose_name="Услуга",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="orders",
    )
    service_name = models.CharField("Услуга (снимок)", max_length=160, blank=True)
    stage = models.ForeignKey(
        PipelineStage,
        verbose_name="Этап (устаревшее)",
        on_delete=models.RESTRICT,
        null=True,
        blank=True,
        related_name="orders",
    )
    status = models.CharField(
        "Статус",
        max_length=16,
        choices=STATUS_CHOICES,
        default=STATUS_NEW,
        db_index=True,
    )
    scheduled_at = models.DateTimeField("Дата и время визита")
    duration_minutes = models.PositiveIntegerField(
        "Длительность, мин",
        null=True,
        blank=True,
        help_text="Снимок длительности услуги на момент записи.",
    )
    is_overbook = models.BooleanField(
        "Экспресс поверх графика",
        default=False,
        help_text="Экспресс-запись, вклинившаяся в занятое время.",
    )
    total_amount = models.DecimalField(
        "Итого", max_digits=10, decimal_places=2, default=Decimal("0.00")
    )
    paid_amount = models.DecimalField(
        "Оплачено", max_digits=10, decimal_places=2, default=Decimal("0.00")
    )
    is_paid = models.BooleanField("Оплачен полностью", default=False)
    cancelled_at = models.DateTimeField("Отменён", null=True, blank=True)
    cancelled_reason = models.CharField(
        "Причина отмены", max_length=200, blank=True
    )
    cash_amount = models.DecimalField(
        "Наличными, ₽",
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    card_amount = models.DecimalField(
        "Картой, ₽",
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    payment_method = models.CharField(
        "Способ оплаты",
        max_length=10,
        choices=PAYMENT_CHOICES,
        default=PAYMENT_NONE,
    )
    work_details = models.TextField(
        "Работы и материалы",
        blank=True,
        help_text="История работ: марка масла, запчасти, формула краски и т.д.",
    )
    created_at = models.DateTimeField("Создан", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлён", auto_now=True)

    class Meta:
        verbose_name = "Заказ"
        verbose_name_plural = "Заказы"
        ordering = ["scheduled_at", "id"]
        indexes = [
            models.Index(fields=["owner", "stage"]),
            models.Index(fields=["owner", "status"]),
            models.Index(fields=["owner", "scheduled_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.client.name} · {self.service_name or 'Без услуги'}"

    def save(self, *args, **kwargs):
        if self.service_id and not (self.service_name or "").strip():
            self.service_name = (
                Service.objects.filter(pk=self.service_id)
                .values_list("name", flat=True)
                .first()
                or ""
            )
        if self.service_id and not self.duration_minutes:
            self.duration_minutes = (
                Service.objects.filter(pk=self.service_id)
                .values_list("duration_minutes", flat=True)
                .first()
                or 30
            )
        super().save(*args, **kwargs)

    @property
    def effective_duration_minutes(self) -> int:
        if self.duration_minutes:
            return self.duration_minutes
        if self.service_id and self.service:
            return self.service.duration_minutes
        return 30

    @property
    def is_express(self) -> bool:
        return bool(self.service_id and self.service and self.service.is_express)

    @property
    def is_overdue(self) -> bool:
        return (
            self.status == self.STATUS_TO_PAY
            and self.scheduled_at < timezone.now()
        )

    @property
    def status_label(self) -> str:
        return self.get_status_display()

    @property
    def status_short_label(self) -> str:
        return self.STATUS_SHORT_LABELS.get(self.status, self.status_label)

    @property
    def status_color(self) -> str:
        return self.STATUS_COLORS.get(self.status, "secondary")

    @property
    def next_status(self):
        if self.is_cancelled:
            return None
        return self.STATUS_FLOW.get(self.status)

    @property
    def next_status_label(self) -> str:
        next_status = self.next_status
        return self.STATUS_LABELS.get(next_status, "")

    @property
    def next_status_action(self) -> str:
        return {
            self.STATUS_NEW: "Подтвердить",
            self.STATUS_CONFIRMED: "В работу",
            self.STATUS_IN_PROGRESS: "Завершить работу",
        }.get(self.status, "")

    @property
    def is_done(self) -> bool:
        return self.status == self.STATUS_DONE

    @property
    def is_cancelled(self) -> bool:
        return self.cancelled_at is not None

    @property
    def can_pay(self) -> bool:
        return (
            self.status == self.STATUS_TO_PAY
            and not self.is_paid
            and not self.is_cancelled
        )

    @property
    def executor_name(self) -> str:
        if self.executor_id and self.executor:
            return self.executor.name
        profile = getattr(self.owner, "master_profile", None)
        return (
            profile.display_name
            if profile is not None
            else self.owner.get_username()
        )

    @property
    def review_message(self) -> str:
        profile = getattr(self.owner, "master_profile", None)
        business_name = (
            profile.display_name if profile is not None else self.owner.get_username()
        )
        review_url = (
            (profile.review_url or "").strip() if profile is not None else ""
        )
        lines = [
            f"Здравствуйте, {self.client.name}!",
            f"Спасибо, что выбрали «{business_name}».",
        ]
        if self.service_name:
            lines.append(f"Надеемся, вам понравилась услуга «{self.service_name}».")
        if review_url:
            lines.append(f"Будем очень благодарны за отзыв: {review_url}")
        else:
            lines.append("Будем очень благодарны за отзыв о нашей работе.")
        return "\n".join(lines)

    @property
    def cost_amount(self) -> Decimal:
        return self.service.cost_price if self.service_id else Decimal("0.00")

    @property
    def profit_amount(self) -> Decimal:
        return self.paid_amount - self.cost_amount

    @property
    def payment_label(self) -> str:
        return self.get_payment_method_display()

    def next_stage(self):
        """Следующий этап воронки этого мастера или None (legacy)."""
        stages = list(
            PipelineStage.objects.filter(owner_id=self.owner_id).order_by("order", "id")
        )
        for index, stage in enumerate(stages):
            if stage.pk == self.stage_id:
                return stages[index + 1] if index + 1 < len(stages) else None
        return None


def __getattr__(name):
    """Совместимый доступ к модели закрытых дней из shop.models."""
    if name in {"ScheduleException", "ClosedDay"}:
        from core.models import ScheduleException

        return ScheduleException
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

