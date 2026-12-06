"""Рабочий стол, заказы, услуги, аналитика и Excel-обмен."""

import logging
from datetime import datetime, time, timedelta
from decimal import Decimal
from urllib.parse import urlsplit

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import F, Q
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from core.models import Client, MasterProfile, ScheduleException
from core.templatetags.sfera import rub

from . import analytics as analytics_service
from . import scheduling
from . import timeline as timeline_service
from .assistant import build_suggestions
from .excel import export_workbook, import_workbook, template_workbook
from .executors import executor_options, has_employees
from .forms import (
    OrderForm,
    PaymentForm,
    PromoOfferForm,
    ServiceForm,
    ServicePhotoCaptionForm,
    ServicePhotoUploadForm,
)
from .models import Employee, Order, PromoOffer, Service, ServicePhoto

logger = logging.getLogger(__name__)

LIST_FILTERS = [
    ("active", "Все активные"),
    ("today", "Сегодня"),
    ("tomorrow", "Завтра"),
    ("to_pay", "К оплате"),
    ("done", "Выполненные"),
]
KANBAN_LIMIT = 80


# --------------------------------------------------------------------------- #
# Служебные помощники
# --------------------------------------------------------------------------- #


def _wants_json(request) -> bool:
    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return True
    return "application/json" in request.headers.get("accept", "")


def _form_errors(form) -> dict:
    errors = {}
    for field, field_errors in form.errors.items():
        if field == "__all__":
            continue
        if field_errors:
            errors[field] = field_errors[0]
    return errors


def _form_error(form) -> str:
    for field_errors in form.errors.values():
        if field_errors:
            return field_errors[0]
    return "Проверьте поля формы."


def _safe_next(request):
    candidate = request.POST.get("next") or request.GET.get("next")
    if candidate and url_has_allowed_host_and_scheme(
        candidate,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return candidate
    return None


def _redirect_back(request, default: str = "shop:dashboard"):
    return redirect(_safe_next(request) or default)


def _local_day_start(day):
    naive = datetime.combine(day, time.min)
    return timezone.make_aware(naive, timezone.get_current_timezone())


def _next_hour():
    moment = timezone.localtime() + timedelta(hours=1)
    return moment.replace(minute=0, second=0, microsecond=0)


def _parse_day(value, default=None):
    default = default or timezone.localdate()
    if not value:
        return default
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return default


def _cancellation_message(profile, day, order) -> str:
    business = profile.display_name if profile else "Сфера"
    phone = (getattr(profile, "phone", "") or "").strip()
    tail = f" Позвоните или напишите нам: {phone}." if phone else ""
    service = order.service_name or "услуга"
    local = timezone.localtime(order.scheduled_at)
    return (
        f"Здравствуйте, {order.client.short_name}! Это {business}. "
        f"К сожалению, {day:%d.%m.%Y} нам нужно закрыть день по независящим "
        f"причинам. Ваша запись на {local:%H:%M} ({service}) отменена. "
        f"Давайте подберём другое время — ответьте на это сообщение.{tail}"
    )


# --------------------------------------------------------------------------- #
# Рабочий стол
# --------------------------------------------------------------------------- #


@login_required
def dashboard(request):
    user = request.user
    profile = MasterProfile.for_user(user)
    today = timezone.localdate()
    selected_date = _parse_day(request.GET.get("date"), today)

    raw_view = request.GET.get("view") or request.GET.get("mode") or "kanban"
    calendar_scale = request.GET.get("scale") or "month"
    if raw_view in ("timeline", "grid", "day", "schedule"):
        view_mode = "calendar"
        if not request.GET.get("scale"):
            calendar_scale = "week" if raw_view == "timeline" else "day"
    elif raw_view == "calendar":
        view_mode = "calendar"
    elif raw_view in ("kanban", "list"):
        view_mode = raw_view
    else:
        view_mode = "kanban"
    if calendar_scale not in ("month", "week", "day"):
        calendar_scale = "month"

    filter_key = request.GET.get("filter") or "active"
    if filter_key not in dict(LIST_FILTERS):
        filter_key = "active"

    orders = list(
        Order.objects.filter(
            owner=user, cancelled_at__isnull=True
        )
        .select_related(
            "client",
            "service",
            "executor",
            "owner__master_profile",
            "stage",
        )
        .order_by("scheduled_at", "id")
    )

    columns = []
    for status, label in Order.STATUS_CHOICES:
        items = [order for order in orders if order.status == status]
        items.sort(
            key=lambda order: (order.scheduled_at, order.pk),
            reverse=status == Order.STATUS_DONE,
        )
        columns.append(
            {
                "status": status,
                "label": label,
                "color": Order.STATUS_COLORS.get(status, "secondary"),
                "orders": items[:KANBAN_LIMIT],
                "count": len(items),
                "total": sum((order.total_amount for order in items), Decimal("0.00")),
                "hidden": max(len(items) - KANBAN_LIMIT, 0),
            }
        )

    today_start = _local_day_start(today)
    today_end = today_start + timedelta(days=1)

    day_start = _local_day_start(selected_date)
    day_end = day_start + timedelta(days=1)
    day_orders = [
        order
        for order in orders
        if day_start <= order.scheduled_at < day_end
    ]
    closed_day = ScheduleException.objects.filter(
        owner=user, date=selected_date, is_active=True
    ).first()
    active_day_orders = [
        order
        for order in day_orders
        if order.status
        in (Order.STATUS_NEW, Order.STATUS_CONFIRMED, Order.STATUS_IN_PROGRESS)
    ]
    for order in active_day_orders:
        order.cancel_message = _cancellation_message(profile, selected_date, order)

    if filter_key == "today":
        list_orders = [
            order
            for order in orders
            if today_start <= order.scheduled_at < today_end
        ]
    elif filter_key == "tomorrow":
        tomorrow_start = today_start + timedelta(days=1)
        list_orders = [
            order
            for order in orders
            if tomorrow_start <= order.scheduled_at < tomorrow_start + timedelta(days=1)
        ]
    elif filter_key == "done":
        list_orders = [order for order in orders if order.status == Order.STATUS_DONE]
    elif filter_key == "to_pay":
        list_orders = [
            order for order in orders if order.status == Order.STATUS_TO_PAY
        ]
    else:
        list_orders = [order for order in orders if order.status != Order.STATUS_DONE]

    if filter_key in ("done", "to_pay"):
        list_orders.sort(key=lambda order: order.scheduled_at, reverse=True)

    active_orders = [order for order in orders if order.status != Order.STATUS_DONE]
    to_pay_orders = [order for order in orders if order.status == Order.STATUS_TO_PAY]
    month_start = _local_day_start(today.replace(day=1))
    month_end = _local_day_start(
        (today.replace(day=28) + timedelta(days=4)).replace(day=1)
    )
    has_services = Service.objects.filter(owner=user).exists()
    executors = executor_options(user)
    show_executor_select = has_employees(user)

    service_durations = list(
        Service.objects.filter(owner=user, is_active=True).values_list(
            "duration_minutes", flat=True
        )
    )
    load_duration = min(
        [duration for duration in service_durations if duration] or [30]
    )
    expand_start = (request.GET.get("expand") or "").strip()

    calendar_month_start = selected_date.replace(day=1)
    closed_month = set(
        ScheduleException.objects.filter(
            owner=user,
            date__year=selected_date.year,
            date__month=selected_date.month,
            is_active=True,
        ).values_list("date", flat=True)
    )
    calendar_month = timeline_service.build_month_grid(
        profile=profile,
        month_start=calendar_month_start,
        orders=orders,
        closed_dates=closed_month,
        selected_date=selected_date,
        today=today,
        has_services=has_services,
        load_duration=load_duration,
        now=timezone.now(),
    )

    week_start = selected_date - timedelta(days=selected_date.weekday())
    week_end = week_start + timedelta(days=6)
    week_days = [
        week_start + timedelta(days=index) for index in range(7)
    ]
    week_working_days = [
        day for day in week_days if profile.is_working_day(day)
    ]
    week_orders_by_day = {}
    for order in orders:
        order_day = timezone.localtime(order.scheduled_at).date()
        if week_start <= order_day <= week_end:
            week_orders_by_day.setdefault(order_day, []).append(order)
    closed_week = set(
        ScheduleException.objects.filter(
            owner=user,
            date__gte=week_start,
            date__lte=week_end,
            is_active=True,
        ).values_list("date", flat=True)
    )
    week_columns = []
    for day in week_working_days:
        day_orders_for_day = week_orders_by_day.get(day, [])
        closed_for_day = day in closed_week
        load = timeline_service.day_load(
            profile,
            day,
            day_orders_for_day,
            closed=closed_for_day,
            load_duration=load_duration,
        )
        week_columns.append(
            {
                "id": None,
                "day": day,
                "orders": day_orders_for_day,
                "header_title": (
                    f"{timeline_service.WEEKDAY_SHORT[day.weekday()]} "
                    f"{day.day}"
                ),
                "is_today": day == today,
                "is_selected": day == selected_date,
                "is_past": day < today,
                "is_closed": closed_for_day,
                "is_working": True,
                "load": load,
                "load_label": timeline_service.LOAD_LABELS[load],
            }
        )
    calendar_week = None
    if week_columns:
        calendar_week = timeline_service.build_timeline_grid(
            profile=profile,
            columns=week_columns,
            mode="week",
            has_services=has_services,
            selected_day=selected_date,
            expand_start=expand_start,
            collapse_gaps=False,
        )
        calendar_week["range_label"] = (
            f"{week_start:%d.%m}–{week_end:%d.%m}"
        )

    day_is_working = profile.is_working_day(selected_date)
    calendar_day_load = timeline_service.day_load(
        profile,
        selected_date,
        day_orders,
        closed=bool(closed_day),
        load_duration=load_duration,
    )
    calendar_day = None
    if day_is_working:
        if executors:
            day_columns = [
                {
                    "id": None,
                    "name": profile.display_name,
                    "header_title": profile.display_name,
                    "day": selected_date,
                    "orders": [
                        order
                        for order in day_orders
                        if order.executor_id is None
                    ],
                    "is_today": selected_date == today,
                    "is_selected": False,
                    "is_past": selected_date < today,
                    "is_closed": bool(closed_day),
                    "is_working": True,
                }
            ]
            for employee in executors:
                if not employee["id"]:
                    continue
                day_columns.append(
                    {
                        "id": employee["id"],
                        "name": employee["name"],
                        "header_title": employee["name"],
                        "day": selected_date,
                        "orders": [
                            order
                            for order in day_orders
                            if order.executor_id == employee["id"]
                        ],
                        "is_today": selected_date == today,
                        "is_selected": False,
                        "is_past": selected_date < today,
                        "is_closed": bool(closed_day),
                        "is_working": True,
                    }
                )
            known_ids = {
                column["id"]
                for column in day_columns
                if column["id"]
            }
            for order in day_orders:
                if (
                    order.executor_id
                    and order.executor_id not in known_ids
                ):
                    day_columns.append(
                        {
                            "id": order.executor_id,
                            "name": order.executor_name,
                            "header_title": order.executor_name,
                            "day": selected_date,
                            "orders": [
                                item
                                for item in day_orders
                                if item.executor_id == order.executor_id
                            ],
                            "is_today": selected_date == today,
                            "is_selected": False,
                            "is_past": selected_date < today,
                            "is_closed": bool(closed_day),
                            "is_working": True,
                        }
                    )
                    known_ids.add(order.executor_id)
            calendar_day = timeline_service.build_timeline_grid(
                profile=profile,
                columns=day_columns,
                mode="team",
                has_services=has_services,
                selected_day=selected_date,
                expand_start=expand_start,
                collapse_gaps=False,
            )
        else:
            day_columns = [
                {
                    "id": None,
                    "name": profile.display_name,
                    "header_title": (
                        f"{timeline_service.WEEKDAY_SHORT[selected_date.weekday()]} "
                        f"{selected_date.day}"
                    ),
                    "day": selected_date,
                    "orders": day_orders,
                    "is_today": selected_date == today,
                    "is_selected": True,
                    "is_past": selected_date < today,
                    "is_closed": bool(closed_day),
                    "is_working": True,
                }
            ]
            calendar_day = timeline_service.build_timeline_grid(
                profile=profile,
                columns=day_columns,
                mode="day",
                has_services=has_services,
                selected_day=selected_date,
                expand_start=expand_start,
                collapse_gaps=False,
            )

    calendar_nav = {
        "month": {
            "prev": (
                calendar_month_start - timedelta(days=1)
            ).replace(day=1),
            "next": (
                calendar_month_start + timedelta(days=32)
            ).replace(day=1),
            "today": today,
        },
        "week": {
            "prev": selected_date - timedelta(days=7),
            "next": selected_date + timedelta(days=7),
            "today": today,
        },
        "day": {
            "prev": selected_date - timedelta(days=1),
            "next": selected_date + timedelta(days=1),
            "today": today,
        },
    }

    timeline = None
    if calendar_scale == "week":
        timeline = calendar_week
    elif calendar_scale == "day":
        timeline = calendar_day

    stats = {
        "active": len(active_orders),
        "today": sum(
            1 for order in orders if today_start <= order.scheduled_at < today_end
        ),
        "to_pay_count": len(to_pay_orders),
        "to_pay_total": sum(
            (order.total_amount for order in to_pay_orders), Decimal("0.00")
        ),
        "paid_month": sum(
            (
                order.paid_amount
                for order in orders
                if order.status == Order.STATUS_DONE
                and month_start <= order.scheduled_at < month_end
            ),
            Decimal("0.00"),
        ),
    }

    now = timezone.now()
    next_visit = next(
        (
            order
            for order in orders
            if order.scheduled_at >= now
            and order.status != Order.STATUS_DONE
        ),
        None,
    )

    active_nav = calendar_nav[calendar_scale]
    return render(
        request,
        "shop/dashboard.html",
        {
            "profile": profile,
            "view_mode": view_mode,
            "filter_key": filter_key,
            "list_filters": LIST_FILTERS,
            "columns": columns,
            "orders": list_orders,
            "stats": stats,
            "suggestions": build_suggestions(user, profile),
            "order_form": OrderForm(owner=user, allow_past=True),
            "payment_form": PaymentForm(),
            "executors": executors,
            "show_executor_select": show_executor_select,
            "today": today,
            "selected_date": selected_date,
            "prev_date": active_nav["prev"],
            "next_date": active_nav["next"],
            "closed_day": closed_day,
            "active_day_orders": active_day_orders,
            "day_reason_choices": ScheduleException.REASON_CHOICES,
            "timeline": timeline,
            "expand_start": expand_start,
            "calendar_scale": calendar_scale,
            "calendar_month": calendar_month,
            "calendar_week": calendar_week,
            "calendar_day": calendar_day,
            "calendar_day_load": calendar_day_load,
            "calendar_day_load_label": timeline_service.LOAD_LABELS[
                calendar_day_load
            ],
            "calendar_nav": calendar_nav,
            "calendar_month_start": calendar_month_start,
            "day_is_working": day_is_working,
            "load_duration": load_duration,
            "next_visit": next_visit,
            "has_services": has_services,
            "public_url": request.build_absolute_uri(profile.get_absolute_url()),
        },
    )


@login_required
def order_create(request):
    user = request.user
    clients = list(Client.objects.filter(owner=user).order_by("name"))

    initial = {"scheduled_at": _next_hour()}
    date_param = request.GET.get("date")
    time_param = request.GET.get("time")
    if date_param:
        try:
            day = datetime.strptime(date_param, "%Y-%m-%d").date()
            clock = None
            if time_param:
                try:
                    clock = datetime.strptime(time_param, "%H:%M").time()
                except (TypeError, ValueError):
                    clock = None
            if clock is None:
                clock = MasterProfile.for_user(user).get_shift_times()[0]
            initial["scheduled_at"] = timezone.make_aware(
                datetime.combine(day, clock),
                timezone.get_current_timezone(),
            )
        except (TypeError, ValueError):
            pass
    executor_param = (request.GET.get("executor") or "").strip()
    if executor_param.isdigit():
        initial["executor"] = int(executor_param)
    client_id = request.GET.get("client")
    if client_id:
        selected = next(
            (client for client in clients if str(client.pk) == str(client_id)), None
        )
        if selected is not None:
            initial["client"] = selected

    if request.method == "POST":
        form = OrderForm(request.POST, owner=user)
        if form.is_valid():
            order = form.save(commit=False)
            order.owner = user
            if not order.status:
                order.status = Order.STATUS_NEW
            order.save()
            messages.success(
                request,
                f"Запись создана: {order.client.name} · "
                f"{timezone.localtime(order.scheduled_at):%d.%m.%Y %H:%M}.",
            )
            return redirect("shop:dashboard")
    else:
        form = OrderForm(owner=user, initial=initial)

    return render(
        request,
        "shop/order_form.html",
        {
            "form": form,
            "clients": clients,
            "title": "Новая запись",
            "status_label": Order.STATUS_LABELS[Order.STATUS_NEW],
            "show_executor_select": has_employees(user),
        },
    )


@login_required
@require_POST
def order_edit(request, pk):
    order = get_object_or_404(Order, pk=pk, owner=request.user)
    if order.is_cancelled:
        return JsonResponse(
            {
                "ok": False,
                "error": "Заявка отменена — редактирование недоступно.",
                "errors": {},
            },
            status=400,
        )
    form = OrderForm(request.POST, instance=order, owner=request.user)
    if not form.is_valid():
        return JsonResponse(
            {
                "ok": False,
                "error": _form_error(form),
                "errors": _form_errors(form),
            },
            status=400,
        )
    form.save()
    return JsonResponse(
        {
            "ok": True,
            "message": "Запись обновлена.",
            "redirect": reverse("shop:dashboard"),
        }
    )


@login_required
@require_POST
def order_pay(request, pk):
    """Единовременная полная оплата заказа на этапе «К оплате»."""
    order = get_object_or_404(Order, pk=pk, owner=request.user)
    if order.is_cancelled:
        return JsonResponse(
            {
                "ok": False,
                "error": "Заявка отменена — оплата недоступна.",
                "errors": {},
            },
            status=400,
        )
    if order.status != Order.STATUS_TO_PAY:
        return JsonResponse(
            {
                "ok": False,
                "error": "Оплату можно принять только на этапе «К оплате».",
                "errors": {},
            },
            status=400,
        )
    if order.is_paid:
        return JsonResponse(
            {"ok": False, "error": "Заказ уже полностью оплачен.", "errors": {}},
            status=400,
        )

    form = PaymentForm(request.POST, total_amount=order.total_amount)
    if not form.is_valid():
        return JsonResponse(
            {
                "ok": False,
                "error": _form_error(form),
                "errors": _form_errors(form),
            },
            status=400,
        )

    method = form.cleaned_data["payment_method"]
    zero = Decimal("0.00")
    if method == Order.PAYMENT_MIXED:
        cash_amount = form.cleaned_data.get("cash_amount") or zero
        card_amount = form.cleaned_data.get("card_amount") or zero
    elif method == Order.PAYMENT_CASH:
        cash_amount = order.total_amount
        card_amount = zero
    elif method == Order.PAYMENT_CARD:
        cash_amount = zero
        card_amount = order.total_amount
    else:
        cash_amount = zero
        card_amount = zero

    order.paid_amount = order.total_amount
    order.is_paid = True
    order.payment_method = method
    order.cash_amount = cash_amount
    order.card_amount = card_amount
    order.status = Order.STATUS_DONE
    order.save(
        update_fields=[
            "paid_amount",
            "is_paid",
            "payment_method",
            "cash_amount",
            "card_amount",
            "status",
            "updated_at",
        ]
    )

    message = (
        f"Оплата принята: {rub(order.total_amount)}. "
        "Заказ переведён в «Выполнено»."
    )
    return JsonResponse(
        {
            "ok": True,
            "message": message,
            "status": order.status,
            "status_label": order.status_label,
            "payment_label": order.payment_label,
            "paid_amount": str(order.paid_amount),
            "redirect": reverse("shop:dashboard"),
        }
    )


@login_required
@require_POST
def order_advance(request, pk):
    order = get_object_or_404(Order, pk=pk, owner=request.user)
    if order.is_cancelled:
        message = "Заявка отменена — действие недоступно."
        if _wants_json(request):
            return JsonResponse({"ok": False, "error": message}, status=400)
        messages.error(request, message)
        return _redirect_back(request)
    if order.status == Order.STATUS_TO_PAY:
        message = "Сначала примите полную оплату по заказу."
        if _wants_json(request):
            return JsonResponse({"ok": False, "error": message}, status=400)
        messages.error(request, message)
        return _redirect_back(request)

    next_status = order.next_status
    if next_status is None:
        message = "Заказ уже выполнен."
        if _wants_json(request):
            return JsonResponse({"ok": False, "error": message}, status=400)
        messages.info(request, message)
        return _redirect_back(request)

    order.status = next_status
    order.save(update_fields=["status", "updated_at"])
    message = f"{order.client.name}: статус «{order.status_label}»."
    if order.executor_id:
        message += f" Исполнитель: {order.executor_name}."
    if _wants_json(request):
        return JsonResponse(
            {
                "ok": True,
                "message": message,
                "status": order.status,
                "status_label": order.status_label,
                "redirect": reverse("shop:dashboard"),
            }
        )
    messages.success(request, message)
    return _redirect_back(request)


@login_required
@require_POST
def order_executor(request, pk):
    order = get_object_or_404(Order, pk=pk, owner=request.user)
    if order.is_cancelled:
        message = "Заявка отменена — действие недоступно."
        if _wants_json(request):
            return JsonResponse(
                {"ok": False, "error": message, "errors": {"executor": message}},
                status=400,
            )
        messages.error(request, message)
        return _redirect_back(request)
    raw_executor = (
        request.POST.get("executor")
        or request.POST.get("executor_id")
        or ""
    ).strip()
    executor = None
    if raw_executor and has_employees(request.user):
        if not raw_executor.isdigit():
            message = "Исполнитель не найден."
            if _wants_json(request):
                return JsonResponse(
                    {"ok": False, "error": message, "errors": {"executor": message}},
                    status=400,
                )
            messages.error(request, message)
            return _redirect_back(request)
        executor = Employee.objects.filter(
            pk=int(raw_executor),
            owner=request.user,
            is_active=True,
        ).first()
        if executor is None:
            message = "Исполнитель не найден."
            if _wants_json(request):
                return JsonResponse(
                    {"ok": False, "error": message, "errors": {"executor": message}},
                    status=400,
                )
            messages.error(request, message)
            return _redirect_back(request)

    order.executor = executor
    order.save(update_fields=["executor", "updated_at"])
    message = (
        f"Исполнитель: {order.executor_name}." if executor else "Заказ на владельце."
    )
    if _wants_json(request):
        return JsonResponse(
            {
                "ok": True,
                "message": message,
                "executor_id": executor.pk if executor else None,
                "executor_name": order.executor_name,
                "redirect": reverse("shop:dashboard"),
            }
        )
    messages.success(request, message)
    return _redirect_back(request)


@login_required
@require_POST
def day_close(request):
    user = request.user
    day = _parse_day(request.POST.get("date"), timezone.localdate())
    reason_raw = (request.POST.get("reason") or "").strip()
    reason_keys = {
        key for key, _label in ScheduleException.REASON_CHOICES
    }
    if reason_raw in reason_keys:
        reason = reason_raw
    else:
        reason_by_label = {
            label.casefold(): key
            for key, label in ScheduleException.REASON_CHOICES
        }
        reason = reason_by_label.get(
            reason_raw.casefold(), ScheduleException.REASON_FORCE
        )
    comment = (request.POST.get("comment") or "").strip()[:1000]

    exception, _ = ScheduleException.objects.get_or_create(
        owner=user,
        date=day,
        defaults={"reason": reason, "comment": comment},
    )
    exception.reason = reason
    exception.comment = comment
    exception.is_active = True
    exception.save(update_fields=["reason", "comment", "is_active"])

    messages.success(
        request,
        f"День {day:%d.%m.%Y} закрыт: {exception.reason_label}. "
        "Он исключён из онлайн-записи.",
    )
    return _redirect_back(request)


@login_required
@require_POST
def day_reopen(request):
    day = _parse_day(request.POST.get("date"), timezone.localdate())
    exception = ScheduleException.objects.filter(
        owner=request.user, date=day, is_active=True
    ).first()
    if exception is None:
        messages.info(request, "Этот день уже открыт.")
    else:
        exception.is_active = False
        exception.save(update_fields=["is_active"])
        messages.success(
            request,
            f"День {day:%d.%m.%Y} снова открыт для записи.",
        )
    return _redirect_back(request)


@login_required
@require_POST
def order_cancel(request, pk):
    order = get_object_or_404(Order, pk=pk, owner=request.user)
    if order.is_cancelled:
        messages.info(request, "Заявка уже отменена.")
        return _redirect_back(request)
    if order.status not in (
        Order.STATUS_NEW,
        Order.STATUS_CONFIRMED,
        Order.STATUS_IN_PROGRESS,
    ):
        messages.error(
            request,
            "Отменить можно только новую, подтверждённую или активную заявку.",
        )
        return _redirect_back(request)

    order.cancelled_at = timezone.now()
    order.cancelled_reason = (
        request.POST.get("reason") or "Форс-мажор"
    ).strip()[:200]
    order.save(
        update_fields=[
            "cancelled_at",
            "cancelled_reason",
            "updated_at",
        ]
    )
    messages.success(
        request,
        f"Заявка {order.client.name} на {timezone.localtime(order.scheduled_at):%d.%m %H:%M} отменена.",
    )
    return _redirect_back(request)


# --------------------------------------------------------------------------- #
# Услуги
# --------------------------------------------------------------------------- #


@login_required
def service_list(request):
    user = request.user
    services = list(
        Service.objects.filter(owner=user)
        .prefetch_related("photos")
        .order_by("name")
    )
    profile = MasterProfile.for_user(user)

    photo_service = None
    photos = []
    photos_param = (request.GET.get("photos") or "").strip()
    if photos_param:
        if not photos_param.isdigit():
            raise Http404("Услуга не найдена")
        photo_service = get_object_or_404(
            Service, pk=int(photos_param), owner=user
        )
        photos = list(photo_service.photos.all())
        for photo in photos:
            photo.caption_form = ServicePhotoCaptionForm(
                instance=photo,
                auto_id=f"photo-caption-{photo.pk}-%s",
            )

    return render(
        request,
        "shop/services.html",
        {
            "services": services,
            "service_form": ServiceForm(owner=user),
            "active_count": sum(1 for service in services if service.is_active),
            "profile": profile,
            "public_url": request.build_absolute_uri(profile.get_absolute_url()),
            "show_onboarding": not services,
            "photo_service": photo_service,
            "photos": photos,
            "photo_upload_form": ServicePhotoUploadForm(),
            "photo_limit": ServicePhoto.MAX_PHOTOS,
            "photo_remaining": max(
                ServicePhoto.MAX_PHOTOS - len(photos), 0
            ),
        },
    )


@login_required
@require_POST
def service_save(request):
    user = request.user
    service_id = (request.POST.get("id") or "").strip()
    instance = None
    if service_id:
        if not service_id.isdigit():
            return JsonResponse(
                {"ok": False, "error": "Услуга не найдена.", "errors": {}}, status=404
            )
        instance = get_object_or_404(Service, pk=service_id, owner=user)

    form = ServiceForm(request.POST, instance=instance, owner=user)
    if not form.is_valid():
        return JsonResponse(
            {
                "ok": False,
                "error": _form_error(form),
                "errors": _form_errors(form),
            },
            status=400,
        )

    service = form.save(commit=False)
    service.owner = user
    service.save()
    return JsonResponse(
        {
            "ok": True,
            "message": (
                "Услуга обновлена: " if instance else "Услуга добавлена: "
            )
            + service.name,
            "redirect": reverse("shop:services"),
        }
    )


@login_required
@require_POST
def service_delete(request, pk):
    service = get_object_or_404(Service, pk=pk, owner=request.user)
    name = service.name
    service.delete()
    return JsonResponse(
        {
            "ok": True,
            "message": f"Услуга удалена: {name}",
            "redirect": reverse("shop:services"),
        }
    )


# --------------------------------------------------------------------------- #
# Фотографии услуг
# --------------------------------------------------------------------------- #


@login_required
@require_POST
def service_photo_upload(request, pk):
    """Загрузка нескольких фото к услуге с проверкой лимита и форматов."""
    service = get_object_or_404(Service, pk=pk, owner=request.user)
    form = ServicePhotoUploadForm(request.POST, request.FILES)
    if not form.is_valid():
        return JsonResponse(
            {
                "ok": False,
                "error": _form_error(form),
                "errors": _form_errors(form),
            },
            status=400,
        )

    files = form.cleaned_data.get("images") or []
    if not isinstance(files, (list, tuple)):
        files = [files]
    files = [upload for upload in files if upload]
    if not files:
        message = "Выберите хотя бы одну фотографию."
        return JsonResponse(
            {"ok": False, "error": message, "errors": {"images": message}},
            status=400,
        )

    remaining = ServicePhoto.MAX_PHOTOS - service.photos.count()
    if remaining <= 0:
        message = (
            f"К услуге уже загружено {ServicePhoto.MAX_PHOTOS} фото — "
            "удалите лишние, чтобы добавить новые."
        )
        return JsonResponse(
            {"ok": False, "error": message, "errors": {"images": message}},
            status=400,
        )

    caption = form.cleaned_data["caption"]
    created = 0
    skipped = []
    for upload in files:
        if created >= remaining:
            skipped.append(f"{upload.name}: превышен лимит фото")
            continue
        try:
            ServicePhoto.validate_source_image(upload)
            ServicePhoto.objects.create(
                service=service,
                image=upload,
                caption=caption,
            )
        except ValidationError as error:
            skipped.append(f"{upload.name}: {'; '.join(error.messages)}")
            continue
        created += 1

    if not created:
        details = " ".join(skipped[:3])
        message = "Не удалось загрузить фотографии. " + details
        return JsonResponse(
            {"ok": False, "error": message, "errors": {"images": message}},
            status=400,
        )

    message = f"Загружено фото: {created}."
    if skipped:
        message += f" Пропущено: {len(skipped)}."
    return JsonResponse(
        {
            "ok": True,
            "message": message,
            "created": created,
            "redirect": f"{reverse('shop:services')}?photos={service.pk}",
        }
    )


@login_required
@require_POST
def service_photo_caption(request, pk):
    """Меняет подпись к фото услуги текущего мастера."""
    photo = get_object_or_404(
        ServicePhoto.objects.select_related("service"),
        pk=pk,
        service__owner=request.user,
    )
    form = ServicePhotoCaptionForm(request.POST, instance=photo)
    if not form.is_valid():
        return JsonResponse(
            {
                "ok": False,
                "error": _form_error(form),
                "errors": _form_errors(form),
            },
            status=400,
        )
    form.save()
    return JsonResponse(
        {
            "ok": True,
            "message": "Подпись к фото обновлена.",
            "redirect": f"{reverse('shop:services')}?photos={photo.service_id}",
        }
    )


@login_required
@require_POST
def service_photo_delete(request, pk):
    """Удаляет фото услуги текущего мастера и файл с диска."""
    photo = get_object_or_404(
        ServicePhoto,
        pk=pk,
        service__owner=request.user,
    )
    service_id = photo.service_id
    photo.delete()
    return JsonResponse(
        {
            "ok": True,
            "message": "Фотография удалена.",
            "redirect": f"{reverse('shop:services')}?photos={service_id}",
        }
    )


# --------------------------------------------------------------------------- #
# Публичное расписание: доступные даты и слоты
# --------------------------------------------------------------------------- #


def _schedule_context(master_id, service_id):
    profiles = list(
        MasterProfile.objects.filter(
            Q(user_id=master_id) | Q(pk=master_id)
        )
    )
    if not profiles:
        raise Http404("Мастер не найден")
    service = get_object_or_404(
        Service,
        pk=service_id,
        owner_id__in=[profile.user_id for profile in profiles],
        is_active=True,
    )
    profile = next(
        profile
        for profile in profiles
        if profile.user_id == service.owner_id
    )
    return profile, service


def available_days(request, master_id, service_id):
    """JSON: доступные даты месяца для услуги мастера."""
    profile, service = _schedule_context(master_id, service_id)
    month_raw = request.GET.get("month") or timezone.localdate().strftime(
        "%Y-%m"
    )
    try:
        month_start = datetime.strptime(month_raw, "%Y-%m").date()
    except ValueError:
        return JsonResponse(
            {"ok": False, "error": "Месяц должен быть в формате ГГГГ-ММ."},
            status=400,
        )

    days = scheduling.get_available_days(
        profile, service, month_start.year, month_start.month
    )
    return JsonResponse(
        {
            "ok": True,
            "master_id": master_id,
            "service_id": service.pk,
            "month": f"{month_start.year:04d}-{month_start.month:02d}",
            "days": days,
            "available_dates": [
                item["date"] for item in days if item["available"]
            ],
        }
    )


def available_slots(request, master_id, service_id):
    """JSON: свободные слоты на выбранную дату."""
    profile, service = _schedule_context(master_id, service_id)
    date_raw = (request.GET.get("date") or "").strip()
    try:
        day = datetime.strptime(date_raw, "%Y-%m-%d").date()
    except ValueError:
        return JsonResponse(
            {"ok": False, "error": "Дата должна быть в формате ГГГГ-ММ-ДД."},
            status=400,
        )

    orders = scheduling.get_orders_for_day(profile.user, day)
    slots = scheduling.get_slots_for_day(
        profile, service, day, orders=orders
    )
    limit = profile.max_express_slots or 0
    used = sum(1 for order in orders if order.is_overbook)

    message = ""
    today = timezone.localdate()
    if day < today:
        message = "Прошедшая дата."
    elif day > today + timedelta(days=scheduling.MAX_BOOKING_DAYS):
        message = "Запись открыта не более чем на 180 дней вперёд."
    elif scheduling.is_day_closed(profile.user, day):
        message = "Этот день закрыт мастером. Выберите другую дату."
    elif not profile.is_working_day(day):
        message = "В этот день мастер не работает."
    elif service.is_express and used >= limit:
        message = "Лимит экспресс-записей на этот день исчерпан."
    elif not slots:
        message = "На эту дату нет свободного времени."

    return JsonResponse(
        {
            "ok": True,
            "master_id": master_id,
            "service_id": service.pk,
            "date": day.isoformat(),
            "is_express": service.is_express,
            "max_express_slots": limit,
            "overbook_used": used,
            "overbook_remaining": (
                max(limit - used, 0) if service.is_express else None
            ),
            "slots": [slot.start.strftime("%H:%M") for slot in slots],
            "slot_details": [
                {
                    "time": slot.start.strftime("%H:%M"),
                    "is_overbook": slot.is_overbook,
                }
                for slot in slots
            ],
            "message": message,
        }
    )


# --------------------------------------------------------------------------- #
# Акции и партнёрские предложения
# --------------------------------------------------------------------------- #


@login_required
def promo_list(request):
    """Кабинет акций: создание, статусы и счётчик переходов."""
    promos = list(PromoOffer.objects.filter(owner=request.user))
    profile = MasterProfile.for_user(request.user)
    return render(
        request,
        "shop/promos.html",
        {
            "promos": promos,
            "promo_form": PromoOfferForm(owner=request.user),
            "active_count": sum(1 for promo in promos if promo.is_live),
            "total_clicks": sum(promo.clicks_count for promo in promos),
            "profile": profile,
            "public_url": request.build_absolute_uri(profile.get_absolute_url()),
        },
    )


@login_required
@require_POST
def promo_save(request):
    user = request.user
    promo_id = (request.POST.get("id") or "").strip()
    instance = None
    if promo_id:
        if not promo_id.isdigit():
            return JsonResponse(
                {"ok": False, "error": "Акция не найдена.", "errors": {}},
                status=404,
            )
        instance = get_object_or_404(PromoOffer, pk=promo_id, owner=user)

    form = PromoOfferForm(request.POST, instance=instance, owner=user)
    if not form.is_valid():
        return JsonResponse(
            {
                "ok": False,
                "error": _form_error(form),
                "errors": _form_errors(form),
            },
            status=400,
        )

    promo = form.save(commit=False)
    promo.owner = user
    promo.save()
    return JsonResponse(
        {
            "ok": True,
            "message": (
                "Акция обновлена: " if instance else "Акция создана: "
            )
            + promo.title,
            "redirect": reverse("shop:promos"),
        }
    )


@login_required
@require_POST
def promo_toggle(request, pk):
    promo = get_object_or_404(PromoOffer, pk=pk, owner=request.user)
    promo.is_active = not promo.is_active
    promo.save(update_fields=["is_active"])
    state = "включена" if promo.is_active else "выключена"
    return JsonResponse(
        {
            "ok": True,
            "message": f"Акция «{promo.title}» {state}.",
            "is_active": promo.is_active,
            "redirect": reverse("shop:promos"),
        }
    )


@login_required
@require_POST
def promo_delete(request, pk):
    promo = get_object_or_404(PromoOffer, pk=pk, owner=request.user)
    title = promo.title
    promo.delete()
    return JsonResponse(
        {
            "ok": True,
            "message": f"Акция удалена: {title}",
            "redirect": reverse("shop:promos"),
        }
    )


def promo_go(request, pk):
    """Публичный переход по ссылке партнёра с атомарным подсчётом кликов."""
    promo = get_object_or_404(PromoOffer, pk=pk)
    target = (promo.target_url or "").strip()
    if not promo.is_live or not target:
        raise Http404("Акция недоступна")
    parts = urlsplit(target)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise Http404("Ссылка акции недоступна")

    PromoOffer.objects.filter(pk=promo.pk).update(
        clicks_count=F("clicks_count") + 1
    )
    return redirect(target)


@login_required
def service_export(request):
    stream = export_workbook(request.user)
    response = HttpResponse(
        stream.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    filename = f"sfera-services-{timezone.localdate():%Y%m%d}.xlsx"
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@login_required
def service_template(request):
    stream = template_workbook()
    response = HttpResponse(
        stream.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = (
        'attachment; filename="sfera-services-template.xlsx"'
    )
    return response


@login_required
def service_import(request):
    result = None
    if request.method == "POST":
        upload = request.FILES.get("file")
        if upload is None:
            messages.error(request, "Выберите файл .xlsx.")
        elif not upload.name.lower().endswith(".xlsx"):
            messages.error(request, "Поддерживаются только файлы .xlsx.")
        else:
            try:
                imported = import_workbook(upload, request.user)
            except Exception as error:  # noqa: BLE001 - показываем причину пользователю
                logger.exception("Импорт услуг не удался")
                messages.error(request, f"Не удалось прочитать файл: {error}")
            else:
                logger.info(
                    "Импорт услуг: всего %s, создано %s, обновлено %s, пропущено %s",
                    imported["total"],
                    imported["created"],
                    imported["updated"],
                    imported["skipped"],
                )
                request.session["service_import_result"] = imported
                return redirect("shop:service_import")
    else:
        result = request.session.pop("service_import_result", None)

    return render(
        request,
        "shop/import.html",
        {"result": result},
    )


# --------------------------------------------------------------------------- #
# Аналитика
# --------------------------------------------------------------------------- #


@login_required
def analytics(request):
    period = request.GET.get("period", "today")
    context = analytics_service.build_analytics(request.user, period)
    return render(request, "shop/analytics.html", context)
