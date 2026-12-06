"""Тесты воронки, заказов, услуг, аналитики, Excel и демо-данных."""

import shutil
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from threading import Barrier

from django.contrib.auth import get_user_model
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import close_old_connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook, load_workbook
from PIL import Image

from core.models import Client, MasterProfile, ScheduleException

from .analytics import build_analytics
from .assistant import build_suggestions
from .executors import active_employees, executor_options, has_employees
from .excel import HEADERS, export_workbook, template_workbook
from .models import (
    Employee,
    Order,
    PipelineStage,
    PromoOffer,
    Service,
    ServicePhoto,
)
from .scheduling import (
    BookingError,
    create_booking,
    get_available_days,
    get_slots_for_day,
    validate_booking,
)

User = get_user_model()


def uploaded_image(
    name="photo.jpg",
    size=(1600, 900),
    image_format="JPEG",
    color=(37, 99, 235),
):
    buffer = BytesIO()
    Image.new("RGB", size, color).save(buffer, format=image_format)
    content_type = {
        "JPEG": "image/jpeg",
        "PNG": "image/png",
        "WEBP": "image/webp",
        "GIF": "image/gif",
    }.get(image_format, "application/octet-stream")
    return SimpleUploadedFile(
        name, buffer.getvalue(), content_type=content_type
    )


class MediaTestCase(TestCase):
    """Общий временный MEDIA_ROOT, чтобы тесты не писали фото в проект."""

    @classmethod
    def setUpClass(cls):
        cls._media_dir = settings.BASE_DIR / "test-media-shop"
        shutil.rmtree(cls._media_dir, ignore_errors=True)
        cls._media_dir.mkdir(parents=True, exist_ok=True)
        cls._media_override = override_settings(MEDIA_ROOT=str(cls._media_dir))
        cls._media_override.enable()
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        cls._media_override.disable()
        shutil.rmtree(cls._media_dir, ignore_errors=True)


def local_at(days: int = 0, hour: int = 12, minute: int = 0):
    base = timezone.localtime() + timedelta(days=days)
    naive = datetime.combine(base.date(), time(hour, minute))
    return timezone.make_aware(naive, timezone.get_current_timezone())


def at_time(day, hour: int, minute: int = 0):
    return timezone.make_aware(
        datetime.combine(day, time(hour, minute)),
        timezone.get_current_timezone(),
    )


def configure_profile(
    user,
    *,
    work_days="Без выходных (Ежедневно)",
    shift=(time(9, 0), time(18, 0)),
    lunch=(time(13, 0), time(14, 0)),
    max_express_slots=3,
):
    profile = MasterProfile.for_user(user)
    profile.work_days = work_days
    profile.work_start_time = shift[0]
    profile.work_end_time = shift[1]
    profile.lunch_start_time = lunch[0] if lunch else None
    profile.lunch_end_time = lunch[1] if lunch else None
    profile.max_express_slots = max_express_slots
    profile.save()
    return profile



class ShopBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("master", password="StrongPass123")
        cls.stages = list(
            PipelineStage.objects.filter(owner=cls.user).order_by("order", "id")
        )
        cls.service = Service.objects.create(
            owner=cls.user,
            name="Компьютерная диагностика",
            price=Decimal("2000.00"),
            cost_price=Decimal("500.00"),
            duration_minutes=90,
        )
        cls.client_obj = Client.objects.create(
            owner=cls.user,
            name="Иван Петров",
            phone="+7 999 123-45-67",
            identifier="А123ВС 77",
        )

    def setUp(self):
        self.client.force_login(self.user)

    def make_order(self, **overrides):
        data = {
            "owner": self.user,
            "client": self.client_obj,
            "service": self.service,
            "service_name": self.service.name,
            "stage": self.stages[0],
            "status": Order.STATUS_NEW,
            "scheduled_at": local_at(0),
            "total_amount": Decimal("2000.00"),
            "paid_amount": Decimal("0.00"),
            "is_paid": False,
            "payment_method": Order.PAYMENT_NONE,
            "work_details": "",
        }
        data.update(overrides)
        return Order.objects.create(**data)

    def make_employee(self, name="Анна Мастер", role="Мастер", **overrides):
        data = {
            "owner": self.user,
            "name": name,
            "role": role,
            "is_active": True,
        }
        data.update(overrides)
        return Employee.objects.create(**data)


class PipelineStageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("master", password="StrongPass123")

    def test_apply_template_merges_missing_stages(self):
        added = PipelineStage.apply_template(self.user, "complex")
        self.assertEqual(added, 3)
        names = set(
            PipelineStage.objects.filter(owner=self.user).values_list(
                "name", flat=True
            )
        )
        self.assertEqual(len(names), 5)
        self.assertIn("Предоплата", names)
        stages = list(
            PipelineStage.objects.filter(owner=self.user).order_by("order", "id")
        )
        self.assertEqual(stages[-1].name, "Выполнено")

    def test_replace_template_without_orders(self):
        PipelineStage.apply_template(self.user, "complex", replace=True)
        stages = list(
            PipelineStage.objects.filter(owner=self.user).order_by("order", "id")
        )
        self.assertEqual(len(stages), 5)
        self.assertEqual(stages[-1].name, "Выполнено")
        self.assertTrue(stages[-1].is_final)

    def test_replace_template_keeps_stages_with_orders(self):
        stage = PipelineStage.objects.filter(owner=self.user).first()
        client = Client.objects.create(
            owner=self.user, name="Клиент", phone="+7 999 111-22-33"
        )
        Order.objects.create(
            owner=self.user,
            client=client,
            stage=stage,
            scheduled_at=local_at(0),
            total_amount=Decimal("1000.00"),
        )
        PipelineStage.apply_template(self.user, "complex", replace=True)
        self.assertTrue(Order.objects.filter(owner=self.user).exists())
        self.assertTrue(PipelineStage.objects.filter(pk=stage.pk).exists())

    def test_unknown_template_raises(self):
        with self.assertRaises(ValueError):
            PipelineStage.apply_template(self.user, "unknown")


class ServiceModelTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("master", password="StrongPass123")

    def test_margin_and_duration(self):
        service = Service.objects.create(
            owner=self.user,
            name="Кухня",
            price=Decimal("100000.00"),
            cost_price=Decimal("40000.00"),
            duration_minutes=150,
        )
        self.assertEqual(service.margin, Decimal("60000.00"))
        self.assertEqual(service.margin_percent, Decimal("60.0"))
        self.assertEqual(service.duration_label, "2 ч 30 мин")

    def test_zero_price_margin(self):
        service = Service(price=Decimal("0.00"), cost_price=Decimal("0.00"))
        self.assertEqual(service.margin_percent, Decimal("0.00"))
        self.assertEqual(service.duration_label, "1 ч")

    def test_discount_percent_from_old_price(self):
        service = Service(
            price=Decimal("800.00"), old_price=Decimal("1000.00")
        )
        self.assertTrue(service.has_discount)
        self.assertEqual(service.discount_percent, 20)

    def test_no_discount_without_or_lower_old_price(self):
        service = Service(price=Decimal("1000.00"))
        self.assertFalse(service.has_discount)
        self.assertEqual(service.discount_percent, 0)

        service.old_price = Decimal("900.00")
        self.assertFalse(service.has_discount)
        self.assertEqual(service.discount_percent, 0)


class PromoOfferModelTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("promo-master", password="StrongPass123")

    def test_defaults_and_status(self):
        promo = PromoOffer.objects.create(owner=self.user, title="Скидка 20%")
        self.assertEqual(promo.badge_text, "Акция")
        self.assertEqual(promo.clicks_count, 0)
        self.assertTrue(promo.is_active)
        self.assertFalse(promo.is_expired)
        self.assertTrue(promo.is_live)
        self.assertEqual(promo.status_label, "Активна")
        self.assertEqual(str(promo), "Скидка 20%")

    def test_expired_promo_is_not_live(self):
        promo = PromoOffer.objects.create(
            owner=self.user,
            title="Старая акция",
            expires_at=timezone.localdate() - timedelta(days=1),
        )
        self.assertTrue(promo.is_expired)
        self.assertFalse(promo.is_live)
        self.assertEqual(promo.status_label, "Истекла")

    def test_disabled_promo_is_not_live(self):
        promo = PromoOffer.objects.create(
            owner=self.user,
            title="Выключенная акция",
            is_active=False,
        )
        self.assertFalse(promo.is_expired)
        self.assertFalse(promo.is_live)
        self.assertEqual(promo.status_label, "Выключена")

    def test_promo_expires_today_is_still_live(self):
        promo = PromoOffer.objects.create(
            owner=self.user,
            title="Последний день",
            expires_at=timezone.localdate(),
        )
        self.assertFalse(promo.is_expired)
        self.assertTrue(promo.is_live)


class OrderModelTests(ShopBase):
    def test_snapshot_and_status_flow(self):
        order = self.make_order(service_name="")
        order.refresh_from_db()
        self.assertEqual(order.service_name, "Компьютерная диагностика")
        self.assertEqual(order.status, Order.STATUS_NEW)
        self.assertFalse(order.is_paid)
        self.assertEqual(order.next_status, Order.STATUS_CONFIRMED)
        self.assertEqual(order.next_status_action, "Подтвердить")
        self.assertEqual(order.duration_minutes, 90)

    def test_status_flow_stops_at_payment_and_done(self):
        order = self.make_order(status=Order.STATUS_TO_PAY)
        self.assertIsNone(order.next_status)
        order.status = Order.STATUS_DONE
        self.assertIsNone(order.next_status)
        self.assertTrue(order.is_done)

    def test_cost_and_profit(self):
        order = self.make_order(
            total_amount=Decimal("2000.00"),
            paid_amount=Decimal("2000.00"),
            is_paid=True,
        )
        self.assertEqual(order.cost_amount, Decimal("500.00"))
        self.assertEqual(order.profit_amount, Decimal("1500.00"))

    def test_order_without_service_has_zero_cost(self):
        order = self.make_order(service=None, service_name="Ручная работа")
        self.assertEqual(order.cost_amount, Decimal("0.00"))

    def test_review_message_contains_review_url(self):
        profile = MasterProfile.for_user(self.user)
        profile.review_url = "https://2gis.ru/company/demo"
        profile.save()
        order = self.make_order(status=Order.STATUS_DONE, is_paid=True)
        message = order.review_message
        self.assertIn("Иван Петров", message)
        self.assertIn("Компьютерная диагностика", message)
        self.assertIn("https://2gis.ru/company/demo", message)

    def test_review_message_without_url(self):
        order = self.make_order(status=Order.STATUS_DONE, is_paid=True)
        self.assertNotIn("http", order.review_message)
        self.assertIn("благодарны за отзыв", order.review_message)


class EmployeeModelTests(ShopBase):
    def test_employee_scope_and_string(self):
        employee = self.make_employee(name="Анна", role="Мастер")
        other = User.objects.create_user("other-owner", password="StrongPass123")
        foreign = Employee.objects.create(
            owner=other, name="Чужой сотрудник", role="Мастер"
        )
        self.assertEqual(str(employee), "Анна · Мастер")
        self.assertIsNotNone(employee.created_at)
        self.assertTrue(has_employees(self.user))
        options = executor_options(self.user)
        self.assertEqual(len(options), 2)
        self.assertEqual(options[0]["id"], "")
        self.assertTrue(options[0]["is_owner"])
        self.assertEqual(options[1]["id"], employee.pk)
        self.assertNotIn(
            foreign.pk,
            [item["id"] for item in options],
        )
        self.assertIn(employee, active_employees(self.user))

    def test_inactive_employee_is_not_available(self):
        self.make_employee(name="Скрытый", is_active=False)
        self.assertFalse(has_employees(self.user))
        self.assertEqual(executor_options(self.user), [])


class DashboardTests(ShopBase):
    def workday(self):
        day = timezone.localdate() + timedelta(days=1)
        while day.weekday() >= 5:
            day += timedelta(days=1)
        return day

    def test_dashboard_requires_login(self):
        self.client.logout()
        response = self.client.get(reverse("shop:dashboard"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response["Location"])

    def test_kanban_columns_and_own_orders_only(self):
        self.make_order(scheduled_at=local_at(0, 10))

        other = User.objects.create_user("other", password="StrongPass123")
        other_client = Client.objects.create(
            owner=other, name="Чужой Клиент", phone="+7 900 000-00-09"
        )
        Order.objects.create(
            owner=other,
            client=other_client,
            stage=PipelineStage.objects.filter(owner=other).first(),
            scheduled_at=local_at(0),
            total_amount=Decimal("999.00"),
        )

        response = self.client.get(reverse("shop:dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["columns"]), 5)
        self.assertEqual(
            [column["status"] for column in response.context["columns"]],
            ["new", "confirmed", "in_progress", "to_pay", "done"],
        )
        self.assertEqual(response.context["view_mode"], "kanban")
        self.assertContains(response, "Иван Петров")
        self.assertNotContains(response, "Чужой Клиент")
        self.assertContains(response, "Умный помощник")

    def test_list_filters(self):
        today = self.make_order(scheduled_at=local_at(0, 10))
        tomorrow = self.make_order(scheduled_at=local_at(1, 10))
        old = self.make_order(scheduled_at=local_at(-5, 10))
        to_pay = self.make_order(
            scheduled_at=local_at(0, 11), status=Order.STATUS_TO_PAY
        )
        done = self.make_order(
            scheduled_at=local_at(0, 9),
            status=Order.STATUS_DONE,
            paid_amount=Decimal("2000.00"),
            is_paid=True,
        )

        url = reverse("shop:dashboard")
        cases = {
            "today": {today.pk, to_pay.pk, done.pk},
            "tomorrow": {tomorrow.pk},
            "active": {today.pk, tomorrow.pk, old.pk, to_pay.pk},
            "to_pay": {to_pay.pk},
            "done": {done.pk},
        }
        for filter_key, expected in cases.items():
            response = self.client.get(url, {"view": "list", "filter": filter_key})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context["view_mode"], "list")
            actual = {order.pk for order in response.context["orders"]}
            self.assertEqual(actual, expected, filter_key)

    def test_invalid_view_and_filter_fall_back(self):
        response = self.client.get(
            reverse("shop:dashboard"), {"view": "hacked", "filter": "hacked"}
        )
        self.assertEqual(response.context["view_mode"], "kanban")
        self.assertEqual(response.context["filter_key"], "active")

    def test_stats(self):
        self.make_order(
            scheduled_at=local_at(0, 10),
            status=Order.STATUS_IN_PROGRESS,
            total_amount=Decimal("3000.00"),
        )
        self.make_order(
            scheduled_at=local_at(3, 10),
            status=Order.STATUS_TO_PAY,
            total_amount=Decimal("5000.00"),
        )
        self.make_order(
            scheduled_at=local_at(0, 9),
            status=Order.STATUS_DONE,
            total_amount=Decimal("2000.00"),
            paid_amount=Decimal("2000.00"),
            is_paid=True,
        )
        response = self.client.get(reverse("shop:dashboard"))
        stats = response.context["stats"]
        self.assertEqual(stats["active"], 2)
        self.assertEqual(stats["today"], 2)
        self.assertEqual(stats["to_pay_count"], 1)
        self.assertEqual(stats["to_pay_total"], Decimal("5000.00"))
        self.assertEqual(stats["paid_month"], Decimal("2000.00"))

    def test_overbook_order_has_express_badge(self):
        self.make_order(is_overbook=True)
        response = self.client.get(reverse("shop:dashboard"))
        self.assertContains(response, "Экспресс")
        self.assertContains(response, "order-card__express")

    def test_cards_have_new_status_actions_without_debt_block(self):
        self.make_order(status=Order.STATUS_NEW)
        self.make_order(status=Order.STATUS_CONFIRMED)
        self.make_order(status=Order.STATUS_IN_PROGRESS)
        self.make_order(
            status=Order.STATUS_TO_PAY, total_amount=Decimal("3000.00")
        )
        self.make_order(
            status=Order.STATUS_DONE,
            total_amount=Decimal("2000.00"),
            paid_amount=Decimal("2000.00"),
            is_paid=True,
        )
        response = self.client.get(reverse("shop:dashboard"))
        self.assertContains(response, "Связаться")
        self.assertContains(response, "Подтвердить")
        self.assertContains(response, "В работу")
        self.assertContains(response, "Завершить работу")
        self.assertContains(response, "Принять оплату: 3 000 ₽")
        self.assertContains(response, "Запросить отзыв")
        self.assertContains(response, "Оплачено · 2 000 ₽")
        self.assertNotContains(response, "Долг")

    def test_dashboard_shows_executor_name(self):
        employee = self.make_employee(name="Мастер Анна")
        self.make_order(
            status=Order.STATUS_IN_PROGRESS,
            executor=employee,
        )
        response = self.client.get(reverse("shop:dashboard"))
        self.assertContains(response, "Мастер Анна")

    def test_single_master_hides_executor_select(self):
        self.make_order(status=Order.STATUS_CONFIRMED)
        response = self.client.get(reverse("shop:dashboard"))
        self.assertFalse(response.context["show_executor_select"])
        self.assertEqual(response.context["executors"], [])
        self.assertNotContains(response, "executor-form")
        self.assertNotContains(response, 'name="executor"')
        self.assertNotContains(response, "id_executor")

    def test_other_platform_users_are_not_executors(self):
        other = User.objects.create_user(
            "other-org", password="StrongPass123"
        )
        self.make_order(status=Order.STATUS_CONFIRMED)
        response = self.client.get(reverse("shop:dashboard"))
        self.assertFalse(response.context["show_executor_select"])
        self.assertEqual(response.context["executors"], [])
        self.assertNotContains(response, other.username)

        timeline = self.client.get(
            reverse("shop:dashboard"),
            {
                "view": "calendar",
                "scale": "week",
                "date": timezone.localdate().isoformat(),
            },
        )
        self.assertEqual(
            len(timeline.context["timeline"]["columns"]), 5
        )
        self.assertEqual(
            timeline.context["timeline"]["mode"], "week"
        )
        self.assertNotContains(timeline, other.username)

    def test_cabinet_sidebar_and_clean_topbar(self):
        response = self.client.get(reverse("shop:dashboard"))
        self.assertEqual(response.status_code, 200)
        for marker in (
            "app-sidebar",
            "app-topbar",
            "data-sidebar-toggle",
            "stats-strip",
            "Ближайший клиент",
            "Форс-мажор / Закрыть день",
            "Моя страница",
            "Заказы",
            "Услуги",
            "Клиенты",
            "Аналитика",
            "Настройки",
        ):
            self.assertContains(response, marker)
        self.assertNotContains(response, 'class="app-nav"')
        self.assertNotContains(response, "page-head--dashboard")
        self.assertNotContains(response, "public-link-card")
        self.assertNotContains(response, "mini-calendar")

    def test_pay_button_carries_total_amount(self):
        order = self.make_order(
            status=Order.STATUS_TO_PAY,
            total_amount=Decimal("3000.00"),
        )
        response = self.client.get(reverse("shop:dashboard"))
        self.assertContains(response, f'data-amount="{order.total_amount}"')
        self.assertContains(response, 'id="pay-amount-value"')
        self.assertContains(response, "Принять оплату: 3 000 ₽")

    def test_calendar_renders_all_scales_for_instant_switch(self):
        response = self.client.get(reverse("shop:dashboard"))
        self.assertEqual(response.status_code, 200)
        for marker in (
            'id="calendar-view"',
            'id="calendar-month-view"',
            'id="calendar-week-view"',
            'id="calendar-day-view"',
            'id="calendar-controls"',
            'data-calendar-scale="month"',
            'data-calendar-scale="week"',
            'data-calendar-scale="day"',
            'data-calendar-nav="month"',
            'data-calendar-nav="week"',
            'data-calendar-nav="day"',
            "data-calendar-date",
        ):
            self.assertContains(response, marker)
        self.assertNotContains(response, 'type="submit">Показать')

    def test_calendar_month_default_and_load_colors(self):
        free_day = self.workday()
        partial_day = free_day + timedelta(days=1)
        full_day = free_day + timedelta(days=2)
        blocked_day = free_day + timedelta(days=3)
        off_day = free_day + timedelta(days=5)
        self.make_order(
            scheduled_at=at_time(partial_day, 10),
            duration_minutes=90,
        )
        self.make_order(
            scheduled_at=at_time(full_day, 9),
            duration_minutes=660,
        )
        ScheduleException.objects.create(
            owner=self.user,
            date=blocked_day,
            reason=ScheduleException.REASON_FORCE,
            is_active=True,
        )
        response = self.client.get(
            reverse("shop:dashboard"),
            {
                "view": "calendar",
                "date": free_day.isoformat(),
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["calendar_scale"], "month")
        self.assertContains(response, "calendar-month")
        self.assertContains(response, "cal-day--free")
        self.assertContains(response, "cal-day--partial")
        self.assertContains(response, "cal-day--full")
        self.assertContains(response, "cal-day--blocked")
        self.assertContains(response, "cal-day--off")
        self.assertContains(response, "cal-day__plus")

        days = {
            day["date"]: day
            for week in response.context["calendar_month"]["weeks"]
            for day in week
        }
        self.assertEqual(days[free_day]["load"], "free")
        self.assertEqual(days[partial_day]["load"], "partial")
        self.assertEqual(days[full_day]["load"], "full")
        self.assertEqual(days[blocked_day]["load"], "blocked")
        self.assertEqual(days[off_day]["load"], "off")
        self.assertTrue(days[free_day]["show_book"])
        self.assertFalse(days[blocked_day]["show_book"])
        self.assertIn("scale=day", days[free_day]["day_url"])

    def test_calendar_past_days_have_no_quick_add(self):
        past_day = timezone.localdate() - timedelta(days=1)
        while past_day.weekday() >= 5:
            past_day -= timedelta(days=1)
        month_response = self.client.get(
            reverse("shop:dashboard"),
            {
                "view": "calendar",
                "scale": "month",
                "date": past_day.isoformat(),
            },
        )
        self.assertEqual(month_response.status_code, 200)
        self.assertContains(month_response, "is-past")
        self.assertContains(month_response, "cal-day__open")
        self.assertNotContains(month_response, "cal-day__plus")

        week_response = self.client.get(
            reverse("shop:dashboard"),
            {
                "view": "calendar",
                "scale": "week",
                "date": past_day.isoformat(),
            },
        )
        self.assertContains(week_response, "tl-col--past")
        self.assertNotContains(week_response, "tl-slot__plus")

        day_response = self.client.get(
            reverse("shop:dashboard"),
            {
                "view": "calendar",
                "scale": "day",
                "date": past_day.isoformat(),
            },
        )
        self.assertContains(day_response, "tl-col--past")
        self.assertNotContains(day_response, "tl-slot__plus")

    def test_calendar_day_weekend_is_empty(self):
        saturday = self.workday() + timedelta(days=5)
        response = self.client.get(
            reverse("shop:dashboard"),
            {
                "view": "calendar",
                "scale": "day",
                "date": saturday.isoformat(),
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["calendar_day"])
        self.assertContains(response, "Выходной день")

    def test_calendar_day_solo_is_one_column(self):
        day = self.workday()
        response = self.client.get(
            reverse("shop:dashboard"),
            {
                "view": "calendar",
                "scale": "day",
                "date": day.isoformat(),
            },
        )
        timeline = response.context["timeline"]
        self.assertEqual(timeline["mode"], "day")
        self.assertEqual(len(timeline["columns"]), 1)
        self.assertContains(response, "timeline-grid--day")
        self.assertContains(response, "tl-slot")

    def test_timeline_view_renders_day_grid(self):
        day = self.workday()
        order = self.make_order(scheduled_at=at_time(day, 10))
        response = self.client.get(
            reverse("shop:dashboard"),
            {
                "view": "calendar",
                "scale": "week",
                "date": day.isoformat(),
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["view_mode"], "calendar")
        timeline = response.context["timeline"]
        self.assertIsNotNone(timeline)
        self.assertEqual(timeline["mode"], "week")
        self.assertEqual(len(timeline["columns"]), 5)
        self.assertIsNotNone(timeline["lunch"])
        self.assertContains(response, "Календарь")
        self.assertContains(response, "timeline-grid--week")
        self.assertContains(response, "Обед")
        self.assertContains(response, order.client.name)
        self.assertContains(response, "forceMajeureModal")
        self.assertContains(response, "tl-card--status-new")
        self.assertContains(response, "tl-card__top")
        self.assertContains(response, "tl-card__service")
        self.assertContains(response, "tl-card__bottom")
        self.assertNotContains(response, "tl-card__main")
        self.assertNotContains(response, "0 0 записей")

    def test_timeline_hides_extra_dashboard_blocks(self):
        self.make_order(scheduled_at=local_at(0, 10))
        response = self.client.get(
            reverse("shop:dashboard"),
            {
                "view": "calendar",
                "scale": "week",
                "date": timezone.localdate().isoformat(),
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "timeline-grid")
        self.assertContains(response, 'id="dashboard-summary" hidden')
        self.assertContains(response, 'id="board-toolbar" hidden')

    def test_timeline_solo_is_weekly(self):
        day = self.workday()
        self.make_order(scheduled_at=at_time(day, 10))
        response = self.client.get(
            reverse("shop:dashboard"),
            {
                "view": "calendar",
                "scale": "week",
                "date": day.isoformat(),
            },
        )
        timeline = response.context["timeline"]
        columns = timeline["columns"]
        self.assertEqual(timeline["mode"], "week")
        self.assertEqual(len(columns), 5)
        self.assertEqual(columns[0]["header_title"].split()[0], "Пн")
        self.assertEqual(columns[-1]["header_title"].split()[0], "Пт")
        self.assertTrue(any(column["is_selected"] for column in columns))
        self.assertContains(response, "timeline-grid--week")
        self.assertContains(response, "tl-col--selected")
        self.assertContains(response, "tl-col--load-free")
        self.assertContains(response, "Календарь")
        self.assertNotContains(response, "Сб ")
        self.assertNotContains(response, "Вс ")

    def test_calendar_week_shows_hourly_free_slots(self):
        day = self.workday()
        response = self.client.get(
            reverse("shop:dashboard"),
            {
                "view": "calendar",
                "scale": "week",
                "date": day.isoformat(),
            },
        )
        timeline = response.context["timeline"]
        self.assertFalse(timeline["gaps"])
        self.assertContains(response, "tl-slot__plus")
        self.assertContains(response, "Создать запись на 09:00")
        self.assertNotContains(response, "Свободное время")

    def test_timeline_renders_pause_and_overbook(self):
        day = self.workday()
        pause_service = Service.objects.create(
            owner=self.user,
            name="Окрашивание с паузой",
            price=Decimal("6000.00"),
            duration_minutes=120,
            pause_start_min=30,
            pause_duration_min=30,
        )
        self.make_order(
            service=pause_service,
            service_name=pause_service.name,
            scheduled_at=at_time(day, 9),
        )
        express_service = Service.objects.create(
            owner=self.user,
            name="Экспресс-полировка",
            price=Decimal("500.00"),
            duration_minutes=10,
            is_express=True,
        )
        self.make_order(
            service=express_service,
            service_name=express_service.name,
            scheduled_at=at_time(day, 11),
            is_overbook=True,
        )
        response = self.client.get(
            reverse("shop:dashboard"),
            {
                "view": "calendar",
                "scale": "week",
                "date": day.isoformat(),
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "tl-pause")
        self.assertContains(response, "Окно ожидания")
        self.assertContains(response, "tl-card--side")
        self.assertContains(response, "Экспресс")

    def test_timeline_has_column_per_master(self):
        day = timezone.localdate() + timedelta(days=1)
        while day.weekday() >= 5:
            day += timedelta(days=1)
        employee = self.make_employee(name="Второй мастер")
        self.make_order(scheduled_at=at_time(day, 9))
        self.make_order(
            scheduled_at=at_time(day, 11),
            executor=employee,
        )
        response = self.client.get(
            reverse("shop:dashboard"),
            {
                "view": "calendar",
                "scale": "day",
                "date": day.isoformat(),
            },
        )
        self.assertEqual(response.status_code, 200)
        timeline = response.context["timeline"]
        self.assertEqual(timeline["mode"], "team")
        columns = timeline["columns"]
        names = {column["name"] for column in columns}
        self.assertEqual(len(columns), 2)
        self.assertIn("Второй мастер", names)
        self.assertNotContains(response, "Без исполнителя")
        self.assertNotContains(response, "tl-col--wide")
        self.assertEqual(
            sum(len(column["cards"]) for column in columns), 2
        )
        by_name = {column["name"]: column for column in columns}
        second_slots = {
            slot["time"]: slot
            for slot in by_name["Второй мастер"]["slots"]
        }
        own_slots = {
            slot["time"]: slot
            for column in columns
            if column["name"] != "Второй мастер"
            for slot in column["slots"]
        }
        self.assertTrue(second_slots["10:00"]["url"])
        self.assertFalse(second_slots["11:00"]["url"])
        self.assertFalse(own_slots["10:00"]["url"])
        self.assertTrue(own_slots["11:00"]["url"])

        form_response = self.client.get(second_slots["10:00"]["url"])
        self.assertEqual(form_response.status_code, 200)
        self.assertEqual(
            str(form_response.context["form"]["executor"].value()),
            str(employee.pk),
        )
        self.assertEqual(
            form_response.context["form"]
            .initial["scheduled_at"]
            .strftime("%Y-%m-%dT%H:%M"),
            f"{day.isoformat()}T10:00",
        )

    def test_multiple_masters_show_executor_select(self):
        employee = self.make_employee(name="Сотрудник")
        self.make_order(status=Order.STATUS_CONFIRMED)
        response = self.client.get(reverse("shop:dashboard"))
        self.assertTrue(response.context["show_executor_select"])
        self.assertEqual(len(response.context["executors"]), 2)
        self.assertEqual(response.context["executors"][0]["name"], "Владелец")
        self.assertContains(response, "executor-form")
        self.assertContains(response, 'name="executor"')
        self.assertContains(response, "id_executor")
        self.assertContains(response, "Владелец")
        self.assertContains(response, employee.name)


class ForceMajeureTests(ShopBase):
    def workday(self):
        day = timezone.localdate() + timedelta(days=1)
        while day.weekday() >= 5:
            day += timedelta(days=1)
        return day

    def slots_url(self):
        return reverse(
            "shop:available_slots",
            kwargs={
                "master_id": self.user.pk,
                "service_id": self.service.pk,
            },
        )

    def days_url(self):
        return reverse(
            "shop:available_days",
            kwargs={
                "master_id": self.user.pk,
                "service_id": self.service.pk,
            },
        )

    def test_close_day_blocks_slots_and_available_days(self):
        day = self.workday()
        response = self.client.post(
            reverse("shop:day_close"),
            {
                "date": day.isoformat(),
                "reason": ScheduleException.REASON_SICK,
                "comment": "Заболел мастер",
            },
        )
        self.assertEqual(response.status_code, 302)
        exception = ScheduleException.objects.get(
            owner=self.user, date=day
        )
        self.assertTrue(exception.is_active)
        self.assertEqual(exception.reason, ScheduleException.REASON_SICK)
        self.assertEqual(exception.comment, "Заболел мастер")

        slots = self.client.get(
            self.slots_url(), {"date": day.isoformat()}
        ).json()
        self.assertEqual(slots["slots"], [])
        self.assertIn("закрыт", slots["message"].casefold())

        days = self.client.get(
            self.days_url(), {"month": day.strftime("%Y-%m")}
        ).json()
        row = next(item for item in days["days"] if item["date"] == day.isoformat())
        self.assertFalse(row["available"])
        self.assertEqual(row["reason"], "День закрыт мастером")

    def test_reopen_day_restores_slots(self):
        day = self.workday()
        ScheduleException.objects.create(
            owner=self.user,
            date=day,
            reason=ScheduleException.REASON_FORCE,
        )
        self.assertEqual(
            self.client.get(
                self.slots_url(), {"date": day.isoformat()}
            ).json()["slots"],
            [],
        )

        response = self.client.post(
            reverse("shop:day_reopen"), {"date": day.isoformat()}
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(
            ScheduleException.objects.get(
                owner=self.user, date=day
            ).is_active
        )
        slots = self.client.get(
            self.slots_url(), {"date": day.isoformat()}
        ).json()
        self.assertTrue(slots["slots"])

    def test_force_majeure_modal_lists_active_orders(self):
        day = self.workday()
        order = self.make_order(scheduled_at=at_time(day, 10))
        response = self.client.get(
            reverse("shop:dashboard"),
            {
                "view": "calendar",
                "scale": "day",
                "date": day.isoformat(),
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(order, response.context["active_day_orders"])
        active_order = response.context["active_day_orders"][0]
        self.assertIn(order.client.short_name, active_order.cancel_message)
        self.assertContains(response, "Отменить заявку")
        self.assertContains(response, "Текст отмены")

    def test_cancel_order_marks_cancelled_and_removes_from_board(self):
        order = self.make_order(scheduled_at=local_at(0, 10))
        response = self.client.post(
            reverse("shop:order_cancel", kwargs={"pk": order.pk}),
            {"reason": "Форс-мажор"},
        )
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertIsNotNone(order.cancelled_at)
        self.assertEqual(order.cancelled_reason, "Форс-мажор")
        dashboard = self.client.get(reverse("shop:dashboard"))
        self.assertNotIn(order, dashboard.context["orders"])

    def test_cancelled_order_frees_slot(self):
        day = self.workday()
        order = self.make_order(scheduled_at=at_time(day, 10))
        before = self.client.get(
            self.slots_url(), {"date": day.isoformat()}
        ).json()["slots"]
        self.assertNotIn("10:00", before)

        self.client.post(
            reverse("shop:order_cancel", kwargs={"pk": order.pk}),
            {"reason": "Форс-мажор"},
        )
        after = self.client.get(
            self.slots_url(), {"date": day.isoformat()}
        ).json()["slots"]
        self.assertIn("10:00", after)


class DashboardOnboardingTests(ShopBase):
    def test_dashboard_has_sidebar_public_link_and_copy(self):
        response = self.client.get(reverse("shop:dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "/s/master/")
        self.assertContains(response, "app-sidebar__copy")
        self.assertContains(response, "Скопировать ссылку на запись")
        self.assertNotContains(response, "Открыть страницу глазами клиента")
        self.assertContains(response, "Создать запись")

    def test_dashboard_without_services_shows_onboarding_button(self):
        self.service.delete()
        response = self.client.get(reverse("shop:dashboard"))
        self.assertContains(response, "Сначала добавьте услуги")
        self.assertNotContains(response, "Создать запись")

    def test_services_page_has_public_link_card(self):
        response = self.client.get(reverse("shop:services"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Скопировать ссылку")
        self.assertContains(response, "Открыть страницу глазами клиента")
        self.assertContains(response, "/s/master/")

    def test_services_page_onboarding_banner(self):
        self.service.delete()
        response = self.client.get(
            f"{reverse('shop:services')}?onboarding=1"
        )
        self.assertContains(
            response,
            "Шаг 1: Создайте хотя бы одну услугу, чтобы клиенты могли "
            "записываться на вашу страницу",
        )

    def test_dashboard_is_not_root(self):
        response = self.client.get("/dashboard/")
        self.assertEqual(response.status_code, 200)
        dashboard = self.client.get("/")
        self.assertRedirects(dashboard, reverse("shop:dashboard"))


class AssistantTests(ShopBase):
    def test_no_suggestions_for_empty_account(self):
        self.assertEqual(build_suggestions(self.user), [])

    def test_payment_stage_suggestion(self):
        self.make_order(
            status=Order.STATUS_TO_PAY,
            total_amount=Decimal("1000.00"),
        )
        suggestions = build_suggestions(self.user)
        self.assertEqual([item["kind"] for item in suggestions], ["payment"])
        self.assertIn("1 000 ₽", suggestions[0]["text"])

    def test_stale_order(self):
        order = self.make_order(stage=self.stages[0])
        Order.objects.filter(pk=order.pk).update(
            updated_at=timezone.now() - timedelta(days=5)
        )
        suggestions = build_suggestions(self.user)
        self.assertEqual([item["kind"] for item in suggestions], ["stale"])
        self.assertIn("Иван Петров", suggestions[0]["text"])

    def test_sleeping_client(self):
        sleeping = Client.objects.create(
            owner=self.user, name="Спящий Клиент", phone="+7 900 111-22-33"
        )
        self.make_order(
            client=sleeping,
            scheduled_at=local_at(-100),
            status=Order.STATUS_DONE,
            total_amount=Decimal("2000.00"),
            paid_amount=Decimal("2000.00"),
            is_paid=True,
            payment_method=Order.PAYMENT_CASH,
        )
        profile = MasterProfile.objects.get(user=self.user)
        profile.business_name = "Мастерская «Тест»"
        profile.phone = "+7 999 000-00-00"
        profile.save()

        suggestions = build_suggestions(self.user, profile)
        self.assertEqual([item["kind"] for item in suggestions], ["sleeping"])
        self.assertEqual(len(suggestions[0]["items"]), 1)
        reminder = suggestions[0]["items"][0]["reminder"]
        self.assertIn("Спящий", reminder)
        self.assertIn("Мастерская «Тест»", reminder)

    def test_all_three_suggestions_and_limit(self):
        self.make_order(
            status=Order.STATUS_TO_PAY,
            total_amount=Decimal("1000.00"),
        )
        stale = self.make_order(stage=self.stages[0])
        Order.objects.filter(pk=stale.pk).update(
            updated_at=timezone.now() - timedelta(days=6)
        )
        sleeping = Client.objects.create(
            owner=self.user, name="Спящий", phone="+7 900 222-33-44"
        )
        old = self.make_order(
            client=sleeping,
            scheduled_at=local_at(-120),
            status=Order.STATUS_DONE,
            is_paid=True,
        )
        Order.objects.filter(pk=old.pk).update(
            updated_at=timezone.now() - timedelta(days=120)
        )

        suggestions = build_suggestions(self.user)
        self.assertEqual(
            [item["kind"] for item in suggestions],
            ["payment", "stale", "sleeping"],
        )
        self.assertLessEqual(len(suggestions), 3)

    def test_recent_client_is_not_sleeping(self):
        self.make_order(scheduled_at=local_at(-5))
        self.assertEqual(build_suggestions(self.user), [])


class OrderCreateTests(ShopBase):
    def test_create_page_opens(self):
        response = self.client.get(reverse("shop:order_create"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Новая запись")
        self.assertContains(response, "Иван Петров")
        scheduled_field = response.context["form"].fields["scheduled_at"]
        self.assertIn("min", scheduled_field.widget.attrs)
        self.assertTrue(
            scheduled_field.widget.attrs["min"].startswith(
                timezone.localdate().isoformat()
            )
        )

    def test_create_order_rejects_past_date(self):
        past = timezone.localtime() - timedelta(days=1)
        response = self.client.post(
            reverse("shop:order_create"),
            {
                "client": self.client_obj.pk,
                "service": self.service.pk,
                "scheduled_at": past.strftime("%Y-%m-%dT%H:%M"),
                "total_amount": "2500.00",
                "work_details": "",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            "scheduled_at", response.context["form"].errors
        )
        self.assertContains(response, "прошлом")
        self.assertFalse(Order.objects.filter(owner=self.user).exists())

    def test_create_order_rejects_past_time_today(self):
        past = timezone.localtime() - timedelta(hours=1)
        response = self.client.post(
            reverse("shop:order_create"),
            {
                "client": self.client_obj.pk,
                "service": self.service.pk,
                "scheduled_at": past.strftime("%Y-%m-%dT%H:%M"),
                "total_amount": "2500.00",
                "work_details": "",
            },
        )
        self.assertEqual(response.status_code, 200)
        errors = response.context["form"].errors["scheduled_at"]
        self.assertTrue(
            any(
                "прошл" in str(error).lower()
                for error in errors
            )
        )
        self.assertFalse(Order.objects.filter(owner=self.user).exists())

    def test_create_order(self):
        response = self.client.post(
            reverse("shop:order_create"),
            {
                "client": self.client_obj.pk,
                "service": self.service.pk,
                "scheduled_at": local_at(1, 15).strftime("%Y-%m-%dT%H:%M"),
                "total_amount": "2500.00",
                "work_details": "Проверить подвеску",
            },
        )
        self.assertRedirects(response, reverse("shop:dashboard"))
        order = Order.objects.get(owner=self.user)
        self.assertEqual(order.client, self.client_obj)
        self.assertEqual(order.service_name, "Компьютерная диагностика")
        self.assertEqual(order.status, Order.STATUS_NEW)
        self.assertIsNone(order.executor)
        self.assertEqual(order.total_amount, Decimal("2500.00"))
        self.assertEqual(order.paid_amount, Decimal("0.00"))
        self.assertFalse(order.is_paid)
        self.assertEqual(order.duration_minutes, 90)
        self.assertIsNone(order.stage)

    def test_create_order_with_employee(self):
        employee = self.make_employee(name="Сотрудник")
        response = self.client.post(
            reverse("shop:order_create"),
            {
                "client": self.client_obj.pk,
                "service": self.service.pk,
                "executor": employee.pk,
                "scheduled_at": local_at(1, 15).strftime("%Y-%m-%dT%H:%M"),
                "total_amount": "2500.00",
                "work_details": "",
            },
        )
        self.assertRedirects(response, reverse("shop:dashboard"))
        order = Order.objects.get(owner=self.user)
        self.assertEqual(order.executor, employee)

    def test_total_amount_defaults_to_service_price(self):
        response = self.client.post(
            reverse("shop:order_create"),
            {
                "client": self.client_obj.pk,
                "service": self.service.pk,
                "scheduled_at": local_at(1, 15).strftime("%Y-%m-%dT%H:%M"),
                "work_details": "",
            },
        )
        self.assertRedirects(response, reverse("shop:dashboard"))
        order = Order.objects.get(owner=self.user)
        self.assertEqual(order.total_amount, self.service.price)
        self.assertIsNone(order.executor)

    def test_foreign_client_is_rejected(self):
        other = User.objects.create_user("other", password="StrongPass123")
        foreign_client = Client.objects.create(
            owner=other, name="Чужой", phone="+7 900 333-44-55"
        )
        response = self.client.post(
            reverse("shop:order_create"),
            {
                "client": foreign_client.pk,
                "scheduled_at": local_at(1).strftime("%Y-%m-%dT%H:%M"),
                "total_amount": "1000.00",
                "work_details": "",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("client", response.context["form"].errors)
        self.assertFalse(Order.objects.filter(owner=self.user).exists())


class OrderEditPayAdvanceTests(ShopBase):
    def setUp(self):
        super().setUp()
        self.order = self.make_order(total_amount=Decimal("2000.00"))

    def edit_payload(self, **overrides):
        data = {
            "client": self.client_obj.pk,
            "service": self.service.pk,
            "scheduled_at": local_at(2, 16).strftime("%Y-%m-%dT%H:%M"),
            "total_amount": "2500.00",
            "work_details": "Новые работы и материалы",
        }
        data.update(overrides)
        return data

    def test_order_edit_updates_fields(self):
        response = self.client.post(
            reverse("shop:order_edit", kwargs={"pk": self.order.pk}),
            self.edit_payload(),
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        self.order.refresh_from_db()
        self.assertIsNone(self.order.executor)
        self.assertEqual(self.order.status, Order.STATUS_NEW)
        self.assertEqual(self.order.total_amount, Decimal("2500.00"))
        self.assertEqual(self.order.work_details, "Новые работы и материалы")

    def test_order_edit_allows_past_scheduled_at(self):
        self.order.scheduled_at = local_at(-2, 15)
        self.order.save(update_fields=["scheduled_at"])
        response = self.client.post(
            reverse("shop:order_edit", kwargs={"pk": self.order.pk}),
            self.edit_payload(
                scheduled_at=self.order.scheduled_at.strftime(
                    "%Y-%m-%dT%H:%M"
                )
            ),
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        self.order.refresh_from_db()
        self.assertEqual(
            timezone.localtime(self.order.scheduled_at),
            timezone.localtime(local_at(-2, 15)),
        )

    def test_order_edit_keeps_owner_order_without_employees(self):
        Order.objects.filter(pk=self.order.pk).update(
            status=Order.STATUS_CONFIRMED
        )
        response = self.client.post(
            reverse("shop:order_edit", kwargs={"pk": self.order.pk}),
            self.edit_payload(),
        )
        self.assertEqual(response.status_code, 200)
        self.order.refresh_from_db()
        self.assertIsNone(self.order.executor)

    def test_order_edit_assigns_executor_with_employee(self):
        employee = self.make_employee(name="Сотрудник")
        response = self.client.post(
            reverse("shop:order_edit", kwargs={"pk": self.order.pk}),
            self.edit_payload(executor=employee.pk),
        )
        self.assertEqual(response.status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.executor, employee)

    def test_order_edit_changes_service_snapshot(self):
        second = Service.objects.create(
            owner=self.user, name="Шиномонтаж", price=Decimal("4000.00")
        )
        payload = self.edit_payload(service=second.pk)
        payload.pop("total_amount")
        response = self.client.post(
            reverse("shop:order_edit", kwargs={"pk": self.order.pk}), payload
        )
        self.assertEqual(response.status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.service, second)
        self.assertEqual(self.order.service_name, "Шиномонтаж")
        self.assertEqual(self.order.total_amount, second.price)

    def test_order_edit_can_clear_service(self):
        response = self.client.post(
            reverse("shop:order_edit", kwargs={"pk": self.order.pk}),
            self.edit_payload(service=""),
        )
        self.assertEqual(response.status_code, 200)
        self.order.refresh_from_db()
        self.assertIsNone(self.order.service)
        self.assertEqual(self.order.service_name, "")

    def test_order_edit_missing_total_uses_service_price(self):
        payload = self.edit_payload()
        payload.pop("total_amount")
        response = self.client.post(
            reverse("shop:order_edit", kwargs={"pk": self.order.pk}), payload
        )
        self.assertEqual(response.status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.total_amount, self.service.price)

    def test_order_edit_foreign_order_is_404(self):
        other = User.objects.create_user("other", password="StrongPass123")
        other_client = Client.objects.create(
            owner=other, name="Чужой", phone="+7 900 555-66-77"
        )
        foreign = Order.objects.create(
            owner=other,
            client=other_client,
            scheduled_at=local_at(0),
            total_amount=Decimal("1000.00"),
        )
        response = self.client.post(
            reverse("shop:order_edit", kwargs={"pk": foreign.pk}),
            self.edit_payload(),
        )
        self.assertEqual(response.status_code, 404)

    def advance(self, order=None):
        return self.client.post(
            reverse("shop:order_advance", kwargs={"pk": (order or self.order).pk}),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

    def pay(self, order=None, method="cash"):
        return self.client.post(
            reverse("shop:order_pay", kwargs={"pk": (order or self.order).pk}),
            {"payment_method": method},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

    def pay_mixed(self, cash, card, order=None):
        return self.client.post(
            reverse("shop:order_pay", kwargs={"pk": (order or self.order).pk}),
            {
                "payment_method": Order.PAYMENT_MIXED,
                "cash_amount": str(cash),
                "card_amount": str(card),
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

    def test_advance_moves_new_to_confirmed(self):
        response = self.advance()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], Order.STATUS_CONFIRMED)
        self.assertEqual(response.json()["status_label"], "Подтверждено")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.STATUS_CONFIRMED)
        self.assertIsNone(self.order.executor)

    def test_advance_to_in_progress_keeps_owner(self):
        Order.objects.filter(pk=self.order.pk).update(
            status=Order.STATUS_CONFIRMED
        )
        response = self.advance()
        self.assertEqual(response.status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.STATUS_IN_PROGRESS)
        self.assertIsNone(self.order.executor)

    def test_advance_does_not_auto_assign_with_employees(self):
        self.make_employee()
        response = self.advance()
        self.assertEqual(response.status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.STATUS_CONFIRMED)
        self.assertIsNone(self.order.executor)

    def test_full_status_flow_and_full_payment(self):
        for expected in (
            Order.STATUS_CONFIRMED,
            Order.STATUS_IN_PROGRESS,
            Order.STATUS_TO_PAY,
        ):
            response = self.advance()
            self.assertEqual(response.status_code, 200)
            self.order.refresh_from_db()
            self.assertEqual(self.order.status, expected)
            self.assertIsNone(self.order.executor)

        # На этапе «К оплате» обычный перевод запрещён.
        response = self.advance()
        self.assertEqual(response.status_code, 400)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.STATUS_TO_PAY)
        self.assertFalse(self.order.is_paid)

        response = self.pay(method="card")
        self.assertEqual(response.status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.STATUS_DONE)
        self.assertTrue(self.order.is_paid)
        self.assertEqual(self.order.paid_amount, self.order.total_amount)
        self.assertEqual(self.order.payment_method, Order.PAYMENT_CARD)

    def test_pay_requires_to_pay_stage(self):
        response = self.pay()
        self.assertEqual(response.status_code, 400)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.STATUS_NEW)
        self.assertFalse(self.order.is_paid)

    def test_pay_accepts_cash_card_and_transfer(self):
        for method in (
            Order.PAYMENT_CASH,
            Order.PAYMENT_CARD,
            Order.PAYMENT_TRANSFER,
        ):
            Order.objects.filter(pk=self.order.pk).update(
                status=Order.STATUS_TO_PAY,
                is_paid=False,
                paid_amount=Decimal("0.00"),
            )
            self.order.refresh_from_db()
            response = self.pay(method=method)
            self.assertEqual(response.status_code, 200)
            self.order.refresh_from_db()
            self.assertEqual(self.order.status, Order.STATUS_DONE)
            self.assertTrue(self.order.is_paid)
            self.assertEqual(self.order.payment_method, method)
            if method == Order.PAYMENT_CASH:
                self.assertEqual(self.order.cash_amount, self.order.total_amount)
                self.assertEqual(self.order.card_amount, Decimal("0.00"))
            elif method == Order.PAYMENT_CARD:
                self.assertEqual(self.order.cash_amount, Decimal("0.00"))
                self.assertEqual(self.order.card_amount, self.order.total_amount)
            else:
                self.assertEqual(self.order.cash_amount, Decimal("0.00"))
                self.assertEqual(self.order.card_amount, Decimal("0.00"))

    def _mark_to_pay(self):
        Order.objects.filter(pk=self.order.pk).update(
            status=Order.STATUS_TO_PAY,
            is_paid=False,
            paid_amount=Decimal("0.00"),
            cash_amount=Decimal("0.00"),
            card_amount=Decimal("0.00"),
        )
        self.order.refresh_from_db()

    def test_pay_mixed_splits_amounts(self):
        self._mark_to_pay()
        response = self.pay_mixed("500.00", "1500.00")
        self.assertEqual(response.status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.STATUS_DONE)
        self.assertTrue(self.order.is_paid)
        self.assertEqual(self.order.payment_method, Order.PAYMENT_MIXED)
        self.assertEqual(self.order.cash_amount, Decimal("500.00"))
        self.assertEqual(self.order.card_amount, Decimal("1500.00"))
        self.assertEqual(self.order.paid_amount, self.order.total_amount)

    def test_pay_mixed_requires_exact_total(self):
        self._mark_to_pay()
        response = self.pay_mixed("500.00", "1000.00")
        self.assertEqual(response.status_code, 400)
        self.assertIn("cash_amount", response.json()["errors"])
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.STATUS_TO_PAY)
        self.assertFalse(self.order.is_paid)

    def test_pay_mixed_rejects_negative_amounts(self):
        self._mark_to_pay()
        response = self.pay_mixed("-100.00", "2100.00")
        self.assertEqual(response.status_code, 400)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.STATUS_TO_PAY)
        self.assertFalse(self.order.is_paid)

    def test_pay_already_done_is_rejected(self):
        Order.objects.filter(pk=self.order.pk).update(
            status=Order.STATUS_DONE,
            is_paid=True,
            paid_amount=self.order.total_amount,
        )
        response = self.pay()
        self.assertEqual(response.status_code, 400)

    def test_pay_invalid_method_is_rejected(self):
        Order.objects.filter(pk=self.order.pk).update(
            status=Order.STATUS_TO_PAY,
            is_paid=False,
            paid_amount=Decimal("0.00"),
        )
        response = self.pay(method="bitcoin")
        self.assertEqual(response.status_code, 400)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.STATUS_TO_PAY)
        self.assertFalse(self.order.is_paid)

    def test_pay_foreign_order_is_404(self):
        other = User.objects.create_user("other", password="StrongPass123")
        other_client = Client.objects.create(
            owner=other, name="Чужой", phone="+7 900 777-66-55"
        )
        foreign = Order.objects.create(
            owner=other,
            client=other_client,
            scheduled_at=local_at(0),
            total_amount=Decimal("1000.00"),
        )
        response = self.pay(foreign)
        self.assertEqual(response.status_code, 404)

    def test_advance_foreign_order_is_404(self):
        other = User.objects.create_user("other", password="StrongPass123")
        other_client = Client.objects.create(
            owner=other, name="Чужой", phone="+7 900 777-66-55"
        )
        foreign = Order.objects.create(
            owner=other,
            client=other_client,
            scheduled_at=local_at(0),
            total_amount=Decimal("1000.00"),
        )
        response = self.advance(foreign)
        self.assertEqual(response.status_code, 404)

    def test_executor_can_be_assigned_and_cleared(self):
        employee = self.make_employee(name="Сотрудник")
        response = self.client.post(
            reverse("shop:order_executor", kwargs={"pk": self.order.pk}),
            {"executor": employee.pk},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        self.order.refresh_from_db()
        self.assertEqual(self.order.executor, employee)
        self.assertEqual(self.order.executor_name, employee.name)

        response = self.client.post(
            reverse("shop:order_executor", kwargs={"pk": self.order.pk}),
            {"executor": ""},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        self.order.refresh_from_db()
        self.assertIsNone(self.order.executor)

    def test_executor_assignment_foreign_order_is_404(self):
        other = User.objects.create_user("other", password="StrongPass123")
        other_client = Client.objects.create(
            owner=other, name="Чужой", phone="+7 900 777-66-55"
        )
        foreign = Order.objects.create(
            owner=other,
            client=other_client,
            scheduled_at=local_at(0),
            total_amount=Decimal("1000.00"),
        )
        response = self.client.post(
            reverse("shop:order_executor", kwargs={"pk": foreign.pk}),
            {"executor": self.user.pk},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 404)



class ServiceViewTests(ShopBase):
    def test_list_shows_only_own_services(self):
        other = User.objects.create_user("other", password="StrongPass123")
        Service.objects.create(owner=other, name="Чужая услуга", price=Decimal("10"))
        response = self.client.get(reverse("shop:services"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Компьютерная диагностика")
        self.assertNotContains(response, "Чужая услуга")

    def test_create_service(self):
        response = self.client.post(
            reverse("shop:service_save"),
            {
                "name": "Полировка кузова",
                "price": "8000.00",
                "cost_price": "2200.00",
                "duration_minutes": "120",
                "is_active": "on",
            },
        )
        self.assertEqual(response.status_code, 200)
        service = Service.objects.get(owner=self.user, name="Полировка кузова")
        self.assertEqual(service.price, Decimal("8000.00"))
        self.assertEqual(service.cost_price, Decimal("2200.00"))
        self.assertTrue(service.is_active)

    def test_duplicate_service_name_is_rejected_case_insensitively(self):
        response = self.client.post(
            reverse("shop:service_save"),
            {
                "name": "компьютерная диагностика",
                "price": "1000.00",
                "cost_price": "0.00",
                "duration_minutes": "60",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("name", response.json()["errors"])

    def test_negative_price_is_rejected(self):
        response = self.client.post(
            reverse("shop:service_save"),
            {
                "name": "Минус",
                "price": "-10.00",
                "cost_price": "0.00",
                "duration_minutes": "60",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("price", response.json()["errors"])

    def test_edit_service(self):
        response = self.client.post(
            reverse("shop:service_save"),
            {
                "id": self.service.pk,
                "name": "Диагностика Pro",
                "price": "3000.00",
                "cost_price": "700.00",
                "duration_minutes": "120",
                "is_active": "on",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.service.refresh_from_db()
        self.assertEqual(self.service.name, "Диагностика Pro")
        self.assertEqual(self.service.price, Decimal("3000.00"))
        self.assertEqual(self.service.duration_minutes, 120)

    def test_edit_foreign_service_is_404(self):
        other = User.objects.create_user("other", password="StrongPass123")
        foreign = Service.objects.create(
            owner=other, name="Чужая", price=Decimal("100")
        )
        response = self.client.post(
            reverse("shop:service_save"),
            {
                "id": foreign.pk,
                "name": "Взлом",
                "price": "1.00",
                "duration_minutes": "60",
            },
        )
        self.assertEqual(response.status_code, 404)

    def test_delete_service_keeps_order_snapshot(self):
        order = self.make_order()
        response = self.client.post(
            reverse("shop:service_delete", kwargs={"pk": self.service.pk})
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Service.objects.filter(pk=self.service.pk).exists())
        order.refresh_from_db()
        self.assertIsNone(order.service)
        self.assertEqual(order.service_name, "Компьютерная диагностика")

    def test_delete_foreign_service_is_404(self):
        other = User.objects.create_user("other", password="StrongPass123")
        foreign = Service.objects.create(
            owner=other, name="Чужая", price=Decimal("100")
        )
        response = self.client.post(
            reverse("shop:service_delete", kwargs={"pk": foreign.pk})
        )
        self.assertEqual(response.status_code, 404)

    def test_service_export_workbook(self):
        response = self.client.get(reverse("shop:service_export"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("spreadsheetml", response["Content-Type"])
        workbook = load_workbook(BytesIO(response.content))
        sheet = workbook.active
        self.assertEqual([cell.value for cell in sheet[1]], HEADERS)
        self.assertEqual(sheet.cell(row=2, column=1).value, "Компьютерная диагностика")

    def test_template_workbook_has_only_headers(self):
        response = self.client.get(reverse("shop:service_template"))
        workbook = load_workbook(BytesIO(response.content))
        sheet = workbook.active
        self.assertEqual([cell.value for cell in sheet[1]], HEADERS)
        self.assertEqual(sheet.max_row, 1)

    def test_import_services(self):
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(HEADERS)
        sheet.append(["Новая услуга", 3000, 500, 60, "да"])
        sheet.append(["Компьютерная диагностика", 2500, 500, 90, "нет"])
        sheet.append(["", 1000, 0, 30, "да"])
        sheet.append(["Плохая услуга", "не число", 0, 30, "да"])
        stream = BytesIO()
        workbook.save(stream)
        stream.seek(0)
        upload = SimpleUploadedFile(
            "price.xlsx",
            stream.getvalue(),
            content_type=(
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            ),
        )

        response = self.client.post(
            reverse("shop:service_import"), {"file": upload}
        )
        self.assertRedirects(
            response,
            reverse("shop:service_import"),
            fetch_redirect_response=False,
        )

        result = self.client.session["service_import_result"]
        self.assertEqual(result["created"], 1)
        self.assertEqual(result["updated"], 1)
        self.assertEqual(result["skipped"], 2)
        self.assertEqual(result["total"], 4)

        self.assertTrue(
            Service.objects.filter(owner=self.user, name="Новая услуга").exists()
        )
        self.service.refresh_from_db()
        self.assertEqual(self.service.price, Decimal("2500.00"))
        self.assertFalse(self.service.is_active)

        page = self.client.get(reverse("shop:service_import"))
        self.assertContains(page, "Результат импорта")
        self.assertContains(page, "Создано: 1")

    def test_import_rejects_wrong_extension(self):
        upload = SimpleUploadedFile("price.csv", b"name,price", content_type="text/csv")
        response = self.client.post(
            reverse("shop:service_import"), {"file": upload}, follow=True
        )
        self.assertContains(response, "только файлы .xlsx")
        self.assertEqual(Service.objects.filter(owner=self.user).count(), 1)

    def test_export_workbook_helper_contains_headers(self):
        workbook = load_workbook(export_workbook(self.user))
        self.assertEqual([cell.value for cell in workbook.active[1]], HEADERS)
        empty = load_workbook(template_workbook())
        self.assertEqual(empty.active.max_row, 1)


class ServiceOldPriceTests(ShopBase):
    def test_create_service_with_old_price(self):
        response = self.client.post(
            reverse("shop:service_save"),
            {
                "name": "Полировка с акцией",
                "price": "4000.00",
                "old_price": "5000.00",
                "cost_price": "1000.00",
                "duration_minutes": "120",
                "is_active": "on",
            },
        )
        self.assertEqual(response.status_code, 200)
        service = Service.objects.get(owner=self.user, name="Полировка с акцией")
        self.assertEqual(service.old_price, Decimal("5000.00"))
        self.assertEqual(service.discount_percent, 20)

    def test_negative_old_price_is_rejected(self):
        response = self.client.post(
            reverse("shop:service_save"),
            {
                "name": "Минус старая цена",
                "price": "1000.00",
                "old_price": "-10.00",
                "cost_price": "0.00",
                "duration_minutes": "60",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("old_price", response.json()["errors"])
        self.assertFalse(
            Service.objects.filter(owner=self.user, name="Минус старая цена").exists()
        )

    def test_edit_service_sets_old_price(self):
        response = self.client.post(
            reverse("shop:service_save"),
            {
                "id": self.service.pk,
                "name": self.service.name,
                "price": "2000.00",
                "old_price": "2500.00",
                "cost_price": "500.00",
                "duration_minutes": "90",
                "is_active": "on",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.service.refresh_from_db()
        self.assertEqual(self.service.old_price, Decimal("2500.00"))
        self.assertEqual(self.service.discount_percent, 20)

    def test_express_service_must_be_short(self):
        response = self.client.post(
            reverse("shop:service_save"),
            {
                "name": "Слишком долгий экспресс",
                "price": "1000.00",
                "duration_minutes": "45",
                "is_express": "on",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("duration_minutes", response.json()["errors"])

    def test_technological_pause_is_saved(self):
        response = self.client.post(
            reverse("shop:service_save"),
            {
                "name": "Окрашивание с паузой",
                "price": "6000.00",
                "cost_price": "0.00",
                "duration_minutes": "120",
                "pause_start_min": "30",
                "pause_duration_min": "30",
            },
        )
        self.assertEqual(response.status_code, 200)
        service = Service.objects.get(
            owner=self.user, name="Окрашивание с паузой"
        )
        self.assertEqual(service.pause_start_min, 30)
        self.assertEqual(service.pause_duration_min, 30)
        self.assertTrue(service.has_technological_pause)


class ServicePhotoTests(MediaTestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            "photo-master", password="StrongPass123"
        )
        cls.service = Service.objects.create(
            owner=cls.user, name="Полировка кузова", price=Decimal("5000.00")
        )
        cls.other = User.objects.create_user(
            "photo-other", password="StrongPass123"
        )
        cls.foreign_service = Service.objects.create(
            owner=cls.other, name="Чужая услуга", price=Decimal("1000.00")
        )

    def setUp(self):
        self.client.force_login(self.user)

    def make_photo(self, service=None, **kwargs):
        data = {
            "service": service or self.service,
            "image": uploaded_image(size=(800, 600)),
            "caption": "Пример работы",
        }
        data.update(kwargs)
        return ServicePhoto.objects.create(**data)

    def test_new_photo_is_converted_to_webp_and_resized(self):
        photo = ServicePhoto.objects.create(
            service=self.service,
            image=uploaded_image(size=(1600, 900)),
            caption="До / после",
        )
        self.assertTrue(photo.image.name.endswith(".webp"))
        path = Path(photo.image.path)
        self.assertTrue(path.exists())
        with Image.open(path) as image:
            self.assertEqual(image.format, "WEBP")
            self.assertEqual(image.size, (1200, 675))
            self.assertLessEqual(max(image.size), 1200)

    def test_upload_view_accepts_multiple_files(self):
        response = self.client.post(
            reverse(
                "shop:service_photo_upload",
                kwargs={"pk": self.service.pk},
            ),
            {
                "images": [
                    uploaded_image("one.jpg", size=(800, 600)),
                    uploaded_image(
                        "two.png", size=(640, 480), image_format="PNG"
                    ),
                ],
                "caption": "Пример работы",
            },
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["created"], 2)
        photos = list(self.service.photos.all())
        self.assertEqual(len(photos), 2)
        self.assertTrue(all(photo.image.name.endswith(".webp") for photo in photos))
        self.assertTrue(all(photo.caption == "Пример работы" for photo in photos))

    def test_six_photo_limit_is_enforced(self):
        for index in range(ServicePhoto.MAX_PHOTOS):
            self.make_photo(caption=f"Фото {index + 1}")

        with self.assertRaises(ValidationError):
            ServicePhoto.objects.create(
                service=self.service,
                image=uploaded_image("seven.jpg", size=(100, 100)),
                caption="Седьмое фото",
            )
        self.assertEqual(
            self.service.photos.count(), ServicePhoto.MAX_PHOTOS
        )

    def test_upload_view_rejects_when_limit_is_reached(self):
        for index in range(ServicePhoto.MAX_PHOTOS):
            self.make_photo(caption=f"Фото {index + 1}")

        response = self.client.post(
            reverse(
                "shop:service_photo_upload",
                kwargs={"pk": self.service.pk},
            ),
            {"images": uploaded_image("extra.jpg", size=(100, 100))},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("6", response.json()["error"])
        self.assertEqual(
            self.service.photos.count(), ServicePhoto.MAX_PHOTOS
        )

    def test_upload_to_foreign_service_is_404(self):
        response = self.client.post(
            reverse(
                "shop:service_photo_upload",
                kwargs={"pk": self.foreign_service.pk},
            ),
            {"images": uploaded_image("hack.jpg", size=(100, 100))},
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(self.foreign_service.photos.exists())

    def test_invalid_image_format_is_rejected(self):
        response = self.client.post(
            reverse(
                "shop:service_photo_upload",
                kwargs={"pk": self.service.pk},
            ),
            {
                "images": uploaded_image(
                    "animation.gif", size=(100, 100), image_format="GIF"
                )
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("JPG", response.json()["error"])
        self.assertFalse(self.service.photos.exists())

    def test_oversized_source_is_rejected(self):
        class Oversized:
            size = ServicePhoto.MAX_SOURCE_SIZE + 1
            name = "big.jpg"

        with self.assertRaises(ValidationError):
            ServicePhoto.validate_source_image(Oversized())

    def test_delete_removes_file_from_disk(self):
        photo = self.make_photo()
        path = Path(photo.image.path)
        self.assertTrue(path.exists())

        response = self.client.post(
            reverse(
                "shop:service_photo_delete",
                kwargs={"pk": photo.pk},
            )
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(ServicePhoto.objects.filter(pk=photo.pk).exists())
        self.assertFalse(path.exists())

    def test_caption_can_be_updated(self):
        photo = self.make_photo(caption="Старая подпись")
        response = self.client.post(
            reverse(
                "shop:service_photo_caption",
                kwargs={"pk": photo.pk},
            ),
            {"caption": "Новая подпись"},
        )
        self.assertEqual(response.status_code, 200)
        photo.refresh_from_db()
        self.assertEqual(photo.caption, "Новая подпись")

    def test_foreign_photo_cannot_be_changed_or_deleted(self):
        foreign_photo = ServicePhoto.objects.create(
            service=self.foreign_service,
            image=uploaded_image("foreign.jpg", size=(100, 100)),
            caption="Чужая",
        )
        caption_response = self.client.post(
            reverse(
                "shop:service_photo_caption",
                kwargs={"pk": foreign_photo.pk},
            ),
            {"caption": "Взлом"},
        )
        delete_response = self.client.post(
            reverse(
                "shop:service_photo_delete",
                kwargs={"pk": foreign_photo.pk},
            )
        )
        self.assertEqual(caption_response.status_code, 404)
        self.assertEqual(delete_response.status_code, 404)
        foreign_photo.refresh_from_db()
        self.assertEqual(foreign_photo.caption, "Чужая")

    def test_services_page_shows_photo_counter_and_panel(self):
        self.make_photo(caption="Красивая работа")

        page = self.client.get(reverse("shop:services"))
        self.assertContains(page, "Фото: 1 из 6")
        self.assertContains(page, "service-photo-thumb")

        panel = self.client.get(
            f"{reverse('shop:services')}?photos={self.service.pk}"
        )
        self.assertEqual(panel.status_code, 200)
        self.assertContains(panel, "Фотографии услуги")
        self.assertContains(panel, "Фото: 1 из 6")
        self.assertContains(panel, "Красивая работа")
        self.assertContains(panel, 'enctype="multipart/form-data"')
        self.assertContains(panel, "Загрузить фото")

    def test_foreign_photos_panel_is_404(self):
        response = self.client.get(
            f"{reverse('shop:services')}?photos={self.foreign_service.pk}"
        )
        self.assertEqual(response.status_code, 404)

    def test_deleting_service_removes_photo_files(self):
        photo = self.make_photo()
        path = Path(photo.image.path)
        self.assertTrue(path.exists())

        response = self.client.post(
            reverse("shop:service_delete", kwargs={"pk": self.service.pk})
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(path.exists())


class PromoManagementTests(ShopBase):
    def setUp(self):
        super().setUp()
        self.other = User.objects.create_user("promo-other", password="StrongPass123")
        self.promo = PromoOffer.objects.create(
            owner=self.user,
            title="Скидка на диагностику",
            description="Скидка 10% по промокоду.",
            badge_text="Акция",
            promo_code="DIAG10",
            target_url="https://partner.example/diag",
            is_featured=True,
        )

    def payload(self, **overrides):
        data = {
            "title": "Скидка на диагностику",
            "description": "Скидка 10% по промокоду.",
            "badge_text": "Акция",
            "promo_code": "DIAG10",
            "target_url": "https://partner.example/diag",
            "is_featured": "on",
            "expires_at": (timezone.localdate() + timedelta(days=10)).isoformat(),
            "is_active": "on",
        }
        data.update(overrides)
        return data

    def test_page_requires_login(self):
        self.client.logout()
        response = self.client.get(reverse("shop:promos"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response["Location"])

    def test_page_shows_only_own_promos_and_clicks(self):
        PromoOffer.objects.filter(pk=self.promo.pk).update(clicks_count=7)
        PromoOffer.objects.create(
            owner=self.other, title="Чужая акция", badge_text="Партнёр"
        )
        response = self.client.get(reverse("shop:promos"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Скидка на диагностику")
        self.assertContains(response, "<strong>7</strong>")
        self.assertNotContains(response, "Чужая акция")
        self.assertEqual(
            [promo.pk for promo in response.context["promos"]], [self.promo.pk]
        )

    def test_create_promo_assigns_owner(self):
        response = self.client.post(
            reverse("shop:promo_save"),
            self.payload(
                title="Бонус к первому визиту",
                badge_text="Бонус",
                promo_code="FIRST",
                target_url="https://partner.example/first",
                is_featured="",
            ),
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        promo = PromoOffer.objects.get(
            owner=self.user, title="Бонус к первому визиту"
        )
        self.assertEqual(promo.badge_text, "Бонус")
        self.assertEqual(promo.promo_code, "FIRST")
        self.assertEqual(promo.target_url, "https://partner.example/first")
        self.assertFalse(promo.is_featured)
        self.assertTrue(promo.is_active)

    def test_create_promo_without_title_is_rejected(self):
        response = self.client.post(
            reverse("shop:promo_save"), self.payload(title="   ")
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("title", response.json()["errors"])
        self.assertFalse(
            PromoOffer.objects.filter(owner=self.user, title="").exists()
        )

    def test_invalid_target_url_is_rejected(self):
        response = self.client.post(
            reverse("shop:promo_save"),
            self.payload(target_url="javascript:alert(1)"),
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("target_url", response.json()["errors"])

    def test_edit_promo(self):
        response = self.client.post(
            reverse("shop:promo_save"),
            self.payload(
                id=self.promo.pk,
                title="Обновлённая акция",
                badge_text="Партнёр",
                is_featured="",
            ),
        )
        self.assertEqual(response.status_code, 200)
        self.promo.refresh_from_db()
        self.assertEqual(self.promo.title, "Обновлённая акция")
        self.assertEqual(self.promo.badge_text, "Партнёр")
        self.assertFalse(self.promo.is_featured)
        self.assertEqual(self.promo.owner, self.user)

    def test_edit_foreign_promo_is_404(self):
        foreign = PromoOffer.objects.create(owner=self.other, title="Чужая")
        response = self.client.post(
            reverse("shop:promo_save"),
            self.payload(id=foreign.pk, title="Взлом"),
        )
        self.assertEqual(response.status_code, 404)
        foreign.refresh_from_db()
        self.assertEqual(foreign.title, "Чужая")

    def test_toggle_promo(self):
        response = self.client.post(
            reverse("shop:promo_toggle", kwargs={"pk": self.promo.pk})
        )
        self.assertEqual(response.status_code, 200)
        self.promo.refresh_from_db()
        self.assertFalse(self.promo.is_active)

        response = self.client.post(
            reverse("shop:promo_toggle", kwargs={"pk": self.promo.pk})
        )
        self.assertEqual(response.status_code, 200)
        self.promo.refresh_from_db()
        self.assertTrue(self.promo.is_active)

    def test_toggle_foreign_promo_is_404(self):
        foreign = PromoOffer.objects.create(owner=self.other, title="Чужая")
        response = self.client.post(
            reverse("shop:promo_toggle", kwargs={"pk": foreign.pk})
        )
        self.assertEqual(response.status_code, 404)
        foreign.refresh_from_db()
        self.assertTrue(foreign.is_active)

    def test_delete_promo(self):
        response = self.client.post(
            reverse("shop:promo_delete", kwargs={"pk": self.promo.pk})
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(PromoOffer.objects.filter(pk=self.promo.pk).exists())

    def test_delete_foreign_promo_is_404(self):
        foreign = PromoOffer.objects.create(owner=self.other, title="Чужая")
        response = self.client.post(
            reverse("shop:promo_delete", kwargs={"pk": foreign.pk})
        )
        self.assertEqual(response.status_code, 404)
        self.assertTrue(PromoOffer.objects.filter(pk=foreign.pk).exists())


class PromoClickTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("click-master", password="StrongPass123")
        cls.promo = PromoOffer.objects.create(
            owner=cls.user,
            title="Партнёрский бонус",
            target_url="https://partner.example/bonus",
        )

    def test_click_increments_counter_and_redirects(self):
        response = self.client.get(
            reverse("shop:promo_go", kwargs={"pk": self.promo.pk})
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "https://partner.example/bonus")
        self.promo.refresh_from_db()
        self.assertEqual(self.promo.clicks_count, 1)

    def test_repeated_clicks_are_counted(self):
        url = reverse("shop:promo_go", kwargs={"pk": self.promo.pk})
        self.client.get(url)
        self.client.get(url)
        self.promo.refresh_from_db()
        self.assertEqual(self.promo.clicks_count, 2)

    def test_inactive_promo_does_not_count(self):
        PromoOffer.objects.filter(pk=self.promo.pk).update(is_active=False)
        response = self.client.get(
            reverse("shop:promo_go", kwargs={"pk": self.promo.pk})
        )
        self.assertEqual(response.status_code, 404)
        self.promo.refresh_from_db()
        self.assertEqual(self.promo.clicks_count, 0)

    def test_expired_promo_does_not_count(self):
        PromoOffer.objects.filter(pk=self.promo.pk).update(
            expires_at=timezone.localdate() - timedelta(days=1)
        )
        response = self.client.get(
            reverse("shop:promo_go", kwargs={"pk": self.promo.pk})
        )
        self.assertEqual(response.status_code, 404)
        self.promo.refresh_from_db()
        self.assertEqual(self.promo.clicks_count, 0)

    def test_promo_without_target_url_is_not_clickable(self):
        PromoOffer.objects.filter(pk=self.promo.pk).update(target_url="")
        response = self.client.get(
            reverse("shop:promo_go", kwargs={"pk": self.promo.pk})
        )
        self.assertEqual(response.status_code, 404)

    def test_unknown_promo_is_404(self):
        response = self.client.get(
            reverse("shop:promo_go", kwargs={"pk": 999999})
        )
        self.assertEqual(response.status_code, 404)


class SchedulingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            "schedule-master", password="StrongPass123"
        )
        cls.profile = configure_profile(cls.user)
        cls.stage = PipelineStage.objects.filter(owner=cls.user).first()
        cls.client_obj = Client.objects.create(
            owner=cls.user,
            name="Клиент расписания",
            phone="+7 900 100-00-01",
        )
        cls.regular = Service.objects.create(
            owner=cls.user,
            name="Стрижка",
            price=Decimal("2000.00"),
            duration_minutes=60,
        )
        cls.short = Service.objects.create(
            owner=cls.user,
            name="Короткая услуга",
            price=Decimal("500.00"),
            duration_minutes=10,
        )
        cls.long = Service.objects.create(
            owner=cls.user,
            name="Окрашивание",
            price=Decimal("6000.00"),
            duration_minutes=120,
            pause_start_min=30,
            pause_duration_min=30,
        )
        cls.express = Service.objects.create(
            owner=cls.user,
            name="Экспресс",
            price=Decimal("500.00"),
            duration_minutes=10,
            is_express=True,
        )

    @property
    def future_day(self):
        return timezone.localdate() + timedelta(days=1)

    def make_order(self, service, day, hour, minute=0, **overrides):
        data = {
            "owner": self.user,
            "client": self.client_obj,
            "service": service,
            "service_name": service.name,
            "stage": self.stage,
            "scheduled_at": at_time(day, hour, minute),
            "total_amount": service.price,
            "paid_amount": Decimal("0.00"),
            "payment_method": Order.PAYMENT_NONE,
            "work_details": "",
        }
        data.update(overrides)
        return Order.objects.create(**data)

    def test_booking_outside_shift_is_rejected(self):
        day = self.future_day
        for hour, minute in ((8, 0), (17, 30), (18, 0)):
            with self.assertRaises(BookingError, msg=f"{hour}:{minute}"):
                validate_booking(
                    self.profile, self.regular, at_time(day, hour, minute)
                )

    def test_booking_during_lunch_is_rejected(self):
        day = self.future_day
        for hour, minute in ((12, 30), (13, 0), (13, 30)):
            with self.assertRaises(BookingError, msg=f"{hour}:{minute}"):
                validate_booking(
                    self.profile, self.regular, at_time(day, hour, minute)
                )
        self.assertIsNotNone(
            validate_booking(self.profile, self.regular, at_time(day, 12, 0))
        )
        self.assertIsNotNone(
            validate_booking(self.profile, self.regular, at_time(day, 14, 0))
        )

    def test_weekend_is_closed(self):
        day = timezone.localdate() + timedelta(days=1)
        while day.weekday() != 5:
            day += timedelta(days=1)
        self.profile.work_days = "Пн–Пт"
        self.profile.save()
        self.assertEqual(
            get_slots_for_day(self.profile, self.regular, day), []
        )
        with self.assertRaises(BookingError):
            validate_booking(
                self.profile, self.regular, at_time(day, 10, 0)
            )

    def test_past_date_is_rejected(self):
        day = timezone.localdate() - timedelta(days=1)
        self.assertEqual(
            get_slots_for_day(self.profile, self.regular, day), []
        )
        with self.assertRaises(BookingError):
            validate_booking(
                self.profile, self.regular, at_time(day, 10, 0)
            )

    def test_short_regular_service_fits_in_long_pause(self):
        day = self.future_day
        self.make_order(self.long, day, 10)
        slots = get_slots_for_day(self.profile, self.short, day)
        times = {slot.start.strftime("%H:%M") for slot in slots}
        self.assertIn("10:30", times)
        self.assertNotIn("10:20", times)

        order, slot = create_booking(
            owner=self.user,
            service=self.short,
            scheduled_at=at_time(day, 10, 30),
            client_name="Мария",
            phone="+7 900 100-00-02",
            stage=self.stage,
        )
        self.assertFalse(slot.is_overbook)
        self.assertFalse(order.is_overbook)
        self.assertEqual(order.duration_minutes, 10)

    def test_regular_day_closed_without_continuous_window(self):
        day = self.future_day
        self.profile.lunch_start_time = time(0, 0)
        self.profile.lunch_end_time = time(0, 0)
        self.profile.save()
        morning = Service.objects.create(
            owner=self.user,
            name="Длинная утренняя",
            price=Decimal("1000.00"),
            duration_minutes=240,
        )
        afternoon = Service.objects.create(
            owner=self.user,
            name="Длинная дневная",
            price=Decimal("1000.00"),
            duration_minutes=285,
        )
        self.make_order(morning, day, 9)
        self.make_order(afternoon, day, 13, 15)

        self.assertEqual(
            get_slots_for_day(self.profile, self.regular, day), []
        )
        self.assertTrue(
            get_slots_for_day(self.profile, self.express, day),
            "Экспресс-услуга должна оставаться доступной для вклинивания",
        )

    def test_express_overbooking_and_daily_limit(self):
        day = self.future_day
        full_day = Service.objects.create(
            owner=self.user,
            name="Занятый день",
            price=Decimal("1000.00"),
            duration_minutes=540,
        )
        self.make_order(full_day, day, 9)

        slots = get_slots_for_day(self.profile, self.express, day)
        self.assertTrue(slots)
        self.assertTrue(all(slot.is_overbook for slot in slots))

        for hour, minute, phone in (
            (9, 0, "+7 900 100-00-11"),
            (9, 15, "+7 900 100-00-12"),
            (9, 30, "+7 900 100-00-13"),
        ):
            order, slot = create_booking(
                owner=self.user,
                service=self.express,
                scheduled_at=at_time(day, hour, minute),
                client_name="Экспресс-клиент",
                phone=phone,
                stage=self.stage,
            )
            self.assertTrue(slot.is_overbook)
            self.assertTrue(order.is_overbook)

        self.assertEqual(
            get_slots_for_day(self.profile, self.express, day), []
        )
        with self.assertRaises(BookingError):
            validate_booking(
                self.profile, self.express, at_time(day, 10, 0)
            )

        month_days = get_available_days(
            self.profile, self.express, day.year, day.month
        )
        item = next(entry for entry in month_days if entry["date"] == day.isoformat())
        self.assertFalse(item["available"])
        self.assertEqual(item["reason"], "Лимит экспресс-записей")

    def test_express_does_not_overlap_another_express(self):
        day = self.future_day
        full_day = Service.objects.create(
            owner=self.user,
            name="Полный день",
            price=Decimal("1000.00"),
            duration_minutes=540,
        )
        self.make_order(full_day, day, 9)
        create_booking(
            owner=self.user,
            service=self.express,
            scheduled_at=at_time(day, 9, 0),
            client_name="Первый экспресс",
            phone="+7 900 100-00-21",
            stage=self.stage,
        )
        times = {
            slot.start.strftime("%H:%M")
            for slot in get_slots_for_day(
                self.profile, self.express, day
            )
        }
        self.assertNotIn("09:00", times)
        self.assertIn("09:10", times)


class ScheduleApiTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            "api-master", password="StrongPass123"
        )
        cls.profile = configure_profile(cls.user)
        cls.stage = PipelineStage.objects.filter(owner=cls.user).first()
        cls.client_obj = Client.objects.create(
            owner=cls.user,
            name="API клиент",
            phone="+7 900 300-00-01",
        )
        cls.service = Service.objects.create(
            owner=cls.user,
            name="Часовая услуга",
            price=Decimal("2000.00"),
            duration_minutes=60,
        )
        cls.express = Service.objects.create(
            owner=cls.user,
            name="Экспресс API",
            price=Decimal("500.00"),
            duration_minutes=10,
            is_express=True,
        )
        cls.full_day = Service.objects.create(
            owner=cls.user,
            name="Полный день API",
            price=Decimal("1000.00"),
            duration_minutes=540,
        )

    @property
    def future_day(self):
        return timezone.localdate() + timedelta(days=1)

    def days_url(self, service=None):
        return reverse(
            "shop:available_days",
            kwargs={
                "master_id": self.user.pk,
                "service_id": (service or self.service).pk,
            },
        )

    def slots_url(self, service=None):
        return reverse(
            "shop:available_slots",
            kwargs={
                "master_id": self.user.pk,
                "service_id": (service or self.service).pk,
            },
        )

    def test_available_days_endpoint(self):
        day = self.future_day
        response = self.client.get(
            self.days_url(), {"month": day.strftime("%Y-%m")}
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["month"], day.strftime("%Y-%m"))
        self.assertIn(day.isoformat(), payload["available_dates"])
        self.assertTrue(
            any(
                item["date"] == day.isoformat() and item["available"]
                for item in payload["days"]
            )
        )

    def test_slots_endpoint_blocks_lunch_and_shift_edges(self):
        day = self.future_day
        response = self.client.get(
            self.slots_url(), {"date": day.isoformat()}
        )
        self.assertEqual(response.status_code, 200)
        slots = response.json()["slots"]
        self.assertIn("12:00", slots)
        self.assertNotIn("12:30", slots)
        self.assertIn("14:00", slots)
        self.assertNotIn("08:00", slots)
        self.assertNotIn("17:30", slots)

    def test_slots_endpoint_express_marks_overbook(self):
        day = self.future_day
        Order.objects.create(
            owner=self.user,
            client=self.client_obj,
            service=self.full_day,
            service_name=self.full_day.name,
            stage=self.stage,
            scheduled_at=at_time(day, 9, 0),
            total_amount=self.full_day.price,
        )
        response = self.client.get(
            self.slots_url(self.express), {"date": day.isoformat()}
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["is_express"])
        self.assertTrue(payload["slots"])
        self.assertTrue(
            any(item["is_overbook"] for item in payload["slot_details"])
        )
        self.assertEqual(payload["max_express_slots"], 3)

    def test_foreign_service_returns_404(self):
        other = User.objects.create_user(
            "foreign-api-master", password="StrongPass123"
        )
        foreign = Service.objects.create(
            owner=other,
            name="Чужая API услуга",
            price=Decimal("1000.00"),
            duration_minutes=60,
        )
        response = self.client.get(
            self.days_url(foreign),
            {"month": self.future_day.strftime("%Y-%m")},
        )
        self.assertEqual(response.status_code, 404)

    def test_invalid_date_returns_400(self):
        response = self.client.get(self.slots_url(), {"date": "not-a-date"})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()["ok"])


class ConcurrentBookingTests(TransactionTestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            "race-master", password="StrongPass123"
        )
        self.profile = configure_profile(self.user)
        self.stage = PipelineStage.objects.filter(owner=self.user).first()
        self.service = Service.objects.create(
            owner=self.user,
            name="Конкурентная услуга",
            price=Decimal("2000.00"),
            duration_minutes=60,
        )
        self.day = timezone.localdate() + timedelta(days=1)
        self.scheduled = at_time(self.day, 10, 0)

    def test_two_concurrent_bookings_create_one_order(self):
        barrier = Barrier(2)

        def attempt(index):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                create_booking(
                    owner=self.user,
                    service=self.service,
                    scheduled_at=self.scheduled,
                    client_name=f"Клиент {index}",
                    phone=f"+7 900 400-00-0{index}",
                    stage=self.stage,
                )
                return "ok"
            except BookingError:
                return "conflict"
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(attempt, [1, 2]))

        self.assertEqual(sorted(results), ["conflict", "ok"])
        self.assertEqual(
            Order.objects.filter(owner=self.user).count(),
            1,
            "Должна создаться ровно одна запись",
        )


class AnalyticsTests(ShopBase):
    def test_today_finance_and_top_services(self):
        self.make_order(
            status=Order.STATUS_DONE,
            scheduled_at=local_at(0, 10),
            total_amount=Decimal("2000.00"),
            paid_amount=Decimal("2000.00"),
            is_paid=True,
            payment_method=Order.PAYMENT_CASH,
        )
        self.make_order(
            status=Order.STATUS_TO_PAY,
            scheduled_at=local_at(0, 11),
            total_amount=Decimal("3000.00"),
            paid_amount=Decimal("0.00"),
        )
        self.make_order(
            status=Order.STATUS_NEW,
            scheduled_at=local_at(0, 12),
            total_amount=Decimal("1000.00"),
            paid_amount=Decimal("0.00"),
        )
        second = Service.objects.create(
            owner=self.user,
            name="Полировка",
            price=Decimal("5000.00"),
            cost_price=Decimal("1000.00"),
        )
        self.make_order(
            service=second,
            service_name=second.name,
            status=Order.STATUS_DONE,
            scheduled_at=local_at(0, 13),
            total_amount=Decimal("5000.00"),
            paid_amount=Decimal("5000.00"),
            is_paid=True,
            payment_method=Order.PAYMENT_CASH,
        )

        data = build_analytics(self.user, "today")
        finance = data["finance"]
        self.assertEqual(finance["revenue"], Decimal("7000.00"))
        self.assertEqual(finance["cost"], Decimal("1500.00"))
        self.assertEqual(finance["profit"], Decimal("5500.00"))
        self.assertEqual(finance["paid_orders"], 2)
        self.assertEqual(finance["cash"]["total"], Decimal("7000.00"))
        self.assertEqual(finance["cash"]["count"], 2)
        self.assertEqual(finance["card"]["total"], Decimal("0.00"))
        self.assertEqual(finance["to_pay_count"], 1)
        self.assertEqual(finance["to_pay_total"], Decimal("3000.00"))
        self.assertEqual(finance["completed_count"], 2)
        self.assertEqual(data["top_services"][0]["name"], "Полировка")
        self.assertEqual(data["top_services"][0]["revenue"], Decimal("5000.00"))
        self.assertEqual(data["top_services"][1]["name"], "Компьютерная диагностика")
        self.assertEqual(len(data["executor_stats"]), 1)
        self.assertEqual(data["executor_stats"][0]["revenue"], Decimal("7000.00"))
        self.assertEqual(data["executor_stats"][0]["count"], 2)

    def test_mixed_payment_is_split_between_cash_and_card(self):
        self.make_order(
            status=Order.STATUS_DONE,
            total_amount=Decimal("2000.00"),
            paid_amount=Decimal("2000.00"),
            is_paid=True,
            payment_method=Order.PAYMENT_MIXED,
            cash_amount=Decimal("500.00"),
            card_amount=Decimal("1500.00"),
        )
        data = build_analytics(self.user, "today")
        finance = data["finance"]
        self.assertEqual(finance["cash"]["total"], Decimal("500.00"))
        self.assertEqual(finance["cash"]["count"], 1)
        self.assertEqual(finance["card"]["total"], Decimal("1500.00"))
        self.assertEqual(finance["card"]["count"], 1)
        self.assertEqual(finance["revenue"], Decimal("2000.00"))
        self.assertEqual(finance["paid_orders"], 1)

    def test_period_bounds(self):
        week_order = self.make_order(
            scheduled_at=local_at(-3),
            status=Order.STATUS_DONE,
            total_amount=Decimal("2000.00"),
            paid_amount=Decimal("2000.00"),
            is_paid=True,
        )
        self.make_order(
            scheduled_at=local_at(-40),
            status=Order.STATUS_NEW,
            total_amount=Decimal("1000.00"),
            paid_amount=Decimal("0.00"),
        )

        today = build_analytics(self.user, "today")
        week = build_analytics(self.user, "week")
        month = build_analytics(self.user, "month")
        self.assertEqual(today["finance"]["revenue"], Decimal("0.00"))
        self.assertEqual(week["finance"]["revenue"], week_order.paid_amount)
        self.assertEqual(month["finance"]["revenue"], week_order.paid_amount)

    def test_invalid_period_defaults_to_today(self):
        data = build_analytics(self.user, "year")
        self.assertEqual(data["period"], "today")

    def test_other_users_orders_are_excluded(self):
        other = User.objects.create_user("other", password="StrongPass123")
        other_client = Client.objects.create(
            owner=other, name="Чужой", phone="+7 900 000-00-01"
        )
        Order.objects.create(
            owner=other,
            client=other_client,
            status=Order.STATUS_DONE,
            scheduled_at=local_at(0),
            total_amount=Decimal("5000.00"),
            paid_amount=Decimal("5000.00"),
            is_paid=True,
        )
        data = build_analytics(self.user, "today")
        self.assertEqual(data["finance"]["revenue"], Decimal("0.00"))

    def test_missing_cost_is_reported(self):
        service = Service.objects.create(
            owner=self.user, name="Без себестоимости", price=Decimal("1000.00")
        )
        self.make_order(
            service=service,
            service_name=service.name,
            status=Order.STATUS_DONE,
            scheduled_at=local_at(0),
            total_amount=Decimal("1000.00"),
            paid_amount=Decimal("1000.00"),
            is_paid=True,
        )
        data = build_analytics(self.user, "today")
        self.assertEqual(data["finance"]["missing_cost_count"], 1)

    def test_analytics_page(self):
        self.make_order(
            scheduled_at=local_at(0),
            status=Order.STATUS_DONE,
            total_amount=Decimal("2000.00"),
            paid_amount=Decimal("2000.00"),
            is_paid=True,
        )
        response = self.client.get(reverse("shop:analytics"), {"period": "today"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Выручка")
        self.assertContains(response, "Топ-5 услуг")
        self.assertEqual(response.context["period"], "today")


class SeedDemoTests(TestCase):
    def test_seed_demo_creates_data_and_is_idempotent(self):
        call_command("seed_demo", verbosity=0)

        user = User.objects.get(username="admin")
        self.assertTrue(user.check_password("admin123"))
        profile = MasterProfile.objects.get(user=user)
        self.assertEqual(profile.slug, "demo-service")
        self.assertEqual(profile.business_name, "Автосервис «Сфера»")
        self.assertTrue(profile.phone)

        services = Service.objects.filter(owner=user)
        self.assertEqual(services.count(), 5)
        self.assertTrue(services.filter(name="Развал-схождение").exists())
        names = [service.name.casefold() for service in services]
        self.assertFalse(any("кухн" in name for name in names))

        clients = Client.objects.filter(owner=user)
        self.assertEqual(clients.count(), 3)
        self.assertTrue(all(client.identifier for client in clients))

        self.assertEqual(Order.objects.filter(owner=user).count(), 8)
        self.assertTrue(
            Order.objects.filter(owner=user, status=Order.STATUS_TO_PAY).exists()
        )
        self.assertFalse(Employee.objects.filter(owner=user).exists())
        self.assertFalse(
            Order.objects.filter(
                owner=user, executor__isnull=False
            ).exists()
        )
        stages = PipelineStage.objects.filter(owner=user).order_by("order", "id")
        self.assertEqual(stages.count(), 5)
        self.assertEqual(stages.last().name, "Выполнено")

        kinds = [item["kind"] for item in build_suggestions(user, profile)]
        self.assertEqual(kinds, ["payment", "stale", "sleeping"])

        analytics = build_analytics(user, "month")
        self.assertGreater(analytics["finance"]["revenue"], Decimal("0.00"))

        home = self.client.get(reverse("home"))
        self.assertContains(home, "Автосервис «Сфера»")
        self.assertContains(
            home, reverse("public_master", kwargs={"slug": "demo-service"})
        )

        # Повторный запуск не должен дублировать данные.
        call_command("seed_demo", verbosity=0)
        self.assertEqual(Service.objects.filter(owner=user).count(), 5)
        self.assertEqual(Client.objects.filter(owner=user).count(), 3)
        self.assertEqual(Order.objects.filter(owner=user).count(), 8)

        login = self.client.post(
            reverse("login"), {"username": "admin", "password": "admin123"}
        )
        self.assertRedirects(login, reverse("shop:dashboard"))

        public = self.client.get(
            reverse("public_master", kwargs={"slug": "demo-service"})
        )
        self.assertEqual(public.status_code, 200)
        self.assertContains(public, "Автосервис «Сфера»")


class AccessTests(ShopBase):
    def test_pages_require_login(self):
        self.client.logout()
        for url in (
            reverse("shop:dashboard"),
            reverse("shop:services"),
            reverse("shop:analytics"),
            reverse("shop:order_create"),
            reverse("settings"),
            reverse("core:client_list"),
        ):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 302, url)
            self.assertIn(reverse("login"), response["Location"], url)

    def test_authenticated_pages_open(self):
        for url in (
            reverse("shop:dashboard"),
            reverse("shop:services"),
            reverse("shop:analytics"),
            reverse("shop:order_create"),
            reverse("settings"),
            reverse("core:client_list"),
        ):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, url)
