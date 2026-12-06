"""Расчёт свободных слотов и серверная валидация записи.

Модуль не зависит от шаблонов и используется и публичным API, и формой
записи. Все интервалы считаются в локальной таймзоне проекта.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from threading import Lock

from django.db import transaction
from django.utils import timezone

from core.models import Client, MasterProfile, ScheduleException
from .models import Order, Service

SLOT_STEP_MINUTES = 15
MAX_BOOKING_DAYS = 180
DEFAULT_ORDER_DURATION = 30


class BookingError(Exception):
    """Запись не может быть создана по правилам расписания."""


@dataclass(frozen=True)
class BusyInterval:
    start: datetime
    end: datetime
    is_express: bool = False
    is_overbook: bool = False


@dataclass(frozen=True)
class Slot:
    start: datetime
    end: datetime
    is_overbook: bool = False


_locks_guard = Lock()
_booking_locks: dict[int, Lock] = {}


def booking_lock(owner_id: int) -> Lock:
    """Процессный мьютекс мастера — страховка для SQLite и select_for_update."""
    with _locks_guard:
        lock = _booking_locks.get(owner_id)
        if lock is None:
            lock = Lock()
            _booking_locks[owner_id] = lock
        return lock


def _at(day: date, clock: time) -> datetime:
    return timezone.make_aware(
        datetime.combine(day, clock), timezone.get_current_timezone()
    )


def _aware_or_current(value: datetime) -> datetime:
    if timezone.is_naive(value):
        return timezone.make_aware(
            value, timezone.get_current_timezone()
        )
    return value


def ensure_future_booking(
    scheduled_at: datetime, *, now: datetime | None = None
) -> None:
    """Не даёт создать новую запись в прошлом.

    Проверка используется и публичной записью, и CRM-формой. Для
    редактирования уже существующего заказа она не применяется.
    """
    scheduled_at = _aware_or_current(scheduled_at)
    current = now or timezone.now()
    
    # Округляем до 15-минутных интервалов
    scheduled_local = timezone.localtime(scheduled_at)
    current_local = timezone.localtime(current)
    
    scheduled_rounded = scheduled_local.replace(
        minute=(scheduled_local.minute // 15) * 15, 
        second=0, 
        microsecond=0
    )
    current_rounded = current_local.replace(
        minute=(current_local.minute // 15) * 15, 
        second=0, 
        microsecond=0
    )
    
    if scheduled_local.date() < current_local.date():
        raise BookingError(
            "Нельзя записаться на прошедшую дату. "
            "Выберите сегодняшний или будущий день."
        )
    if scheduled_rounded <= current_rounded:
        raise BookingError(
            "Это время уже прошло. Выберите более позднее время (следующий 15-минутный интервал)."
        )


def _day_bounds(day: date) -> tuple[datetime, datetime]:
    start = _at(day, time.min)
    return start, start + timedelta(days=1)


def _shift_bounds(profile: MasterProfile, day: date) -> tuple[datetime, datetime]:
    start, end = profile.get_shift_times()
    return _at(day, start), _at(day, end)


def _lunch_bounds(
    profile: MasterProfile, day: date
) -> tuple[datetime, datetime] | None:
    lunch = profile.get_lunch_times()
    if not lunch:
        return None
    return _at(day, lunch[0]), _at(day, lunch[1])


def _overlaps(
    start: datetime, end: datetime, other_start: datetime, other_end: datetime
) -> bool:
    return start < other_end and end > other_start


def _order_duration(order: Order) -> int:
    return order.effective_duration_minutes or DEFAULT_ORDER_DURATION


def _busy_intervals(orders: list[Order]) -> list[BusyInterval]:
    """Занятые интервалы; технологическая пауза оставляет окно свободным."""
    intervals: list[BusyInterval] = []
    for order in orders:
        start = timezone.localtime(order.scheduled_at)
        end = start + timedelta(minutes=_order_duration(order))
        is_express = bool(
            getattr(order, "is_express", False) or order.is_overbook
        )
        service = order.service
        if service and service.has_technological_pause:
            pause_start = start + timedelta(minutes=service.pause_start_min)
            pause_end = pause_start + timedelta(
                minutes=service.pause_duration_min
            )
            intervals.append(
                BusyInterval(start, pause_start, is_express, order.is_overbook)
            )
            intervals.append(
                BusyInterval(pause_end, end, is_express, order.is_overbook)
            )
        else:
            intervals.append(
                BusyInterval(start, end, is_express, order.is_overbook)
            )
    return intervals


def _service_busy_parts(
    service: Service, start: datetime
) -> list[tuple[datetime, datetime]]:
    end = start + timedelta(minutes=service.duration_minutes)
    if service.has_technological_pause:
        pause_start = start + timedelta(minutes=service.pause_start_min)
        pause_end = pause_start + timedelta(
            minutes=service.pause_duration_min
        )
        return [(start, pause_start), (pause_end, end)]
    return [(start, end)]


def _candidate_starts(
    profile: MasterProfile,
    service: Service,
    day: date,
    busy: list[BusyInterval],
    shift_start: datetime,
    shift_end: datetime,
    lunch: tuple[datetime, datetime] | None,
) -> list[datetime]:
    duration = service.duration_minutes
    if duration <= 0:
        return []
    latest_start = shift_end - timedelta(minutes=duration)
    if latest_start < shift_start:
        return []

    starts: set[datetime] = set()
    current = shift_start
    while current <= latest_start:
        starts.add(current)
        current += timedelta(minutes=SLOT_STEP_MINUTES)

    # Стыки, начало/конец пауз и границы записей: даже если они не попали
    # на 15-минутную сетку, мастер должен видеть эти точки старта.
    boundaries: set[datetime] = {shift_start, latest_start}
    if lunch:
        boundaries.add(lunch[0])
        boundaries.add(lunch[1])
    for interval in busy:
        boundaries.add(interval.start)
        boundaries.add(interval.end)

    for boundary in boundaries:
        for candidate in (
            boundary,
            boundary - timedelta(minutes=duration),
        ):
            if shift_start <= candidate <= latest_start:
                starts.add(candidate)

    return sorted(starts)


def _slot_for_start(
    profile: MasterProfile,
    service: Service,
    start: datetime,
    busy: list[BusyInterval],
    shift_start: datetime,
    shift_end: datetime,
    lunch: tuple[datetime, datetime] | None,
) -> Slot | None:
    duration = service.duration_minutes
    end = start + timedelta(minutes=duration)
    parts = _service_busy_parts(service, start)

    for part_start, part_end in parts:
        if part_start < shift_start or part_end > shift_end:
            return None
        if lunch and _overlaps(part_start, part_end, lunch[0], lunch[1]):
            return None

    if service.is_express:
        # Экспресс не должен накладываться на другую экспресс-запись.
        for part_start, part_end in parts:
            for interval in busy:
                if interval.is_express and _overlaps(
                    part_start, part_end, interval.start, interval.end
                ):
                    return None

        # Наложение на обычную запись — это контролируемый овербукинг.
        is_overbook = False
        for part_start, part_end in parts:
            for interval in busy:
                if not interval.is_express and _overlaps(
                    part_start, part_end, interval.start, interval.end
                ):
                    is_overbook = True
                    break
            if is_overbook:
                break
        return Slot(start, end, is_overbook)

    for part_start, part_end in parts:
        for interval in busy:
            if _overlaps(
                part_start, part_end, interval.start, interval.end
            ):
                return None
    return Slot(start, end, False)


def _overbook_count(orders: list[Order]) -> int:
    return sum(1 for order in orders if order.is_overbook)


def get_closed_day(owner, day: date):
    return ScheduleException.objects.filter(
        owner=owner, date=day, is_active=True
    ).first()


def is_day_closed(owner, day: date) -> bool:
    return get_closed_day(owner, day) is not None


def get_orders_for_day(owner, day: date) -> list[Order]:
    start, end = _day_bounds(day)
    return list(
        Order.objects.filter(
            owner=owner,
            scheduled_at__gte=start,
            scheduled_at__lt=end,
            cancelled_at__isnull=True,
        ).select_related("service")
    )


def get_slots_for_day(
    profile: MasterProfile,
    service: Service,
    day: date,
    *,
    orders: list[Order] | None = None,
    now: datetime | None = None,
) -> list[Slot]:
    today = timezone.localdate()
    if day < today or day > today + timedelta(days=MAX_BOOKING_DAYS):
        return []
    if is_day_closed(profile.user, day):
        return []
    if not profile.is_working_day(day):
        return []

    orders = orders if orders is not None else get_orders_for_day(
        profile.user, day
    )
    limit = profile.max_express_slots or 0
    if service.is_express and _overbook_count(orders) >= limit:
        return []

    shift_start, shift_end = _shift_bounds(profile, day)
    lunch = _lunch_bounds(profile, day)
    busy = _busy_intervals(orders)
    starts = _candidate_starts(
        profile, service, day, busy, shift_start, shift_end, lunch
    )
    current = now or timezone.now()

    slots: list[Slot] = []
    for start in starts:
        if start <= current:
            continue
        slot = _slot_for_start(
            profile,
            service,
            start,
            busy,
            shift_start,
            shift_end,
            lunch,
        )
        if slot is not None:
            slots.append(slot)
    return slots


def get_slot_for_start(
    profile: MasterProfile,
    service: Service,
    scheduled_at: datetime,
    *,
    orders: list[Order] | None = None,
    now: datetime | None = None,
) -> Slot | None:
    if timezone.is_naive(scheduled_at):
        scheduled_at = timezone.make_aware(
            scheduled_at, timezone.get_current_timezone()
        )
    local = timezone.localtime(scheduled_at)
    if local.second or local.microsecond:
        return None
    slots = get_slots_for_day(
        profile,
        service,
        local.date(),
        orders=orders,
        now=now,
    )
    for slot in slots:
        if slot.start == local:
            return slot
    return None


def get_available_days(
    profile: MasterProfile,
    service: Service,
    year: int,
    month: int,
    *,
    now: datetime | None = None,
) -> list[dict]:
    first = date(year, month, 1)
    next_month = date(year + (month == 12), (month % 12) + 1, 1)
    start = _at(first, time.min)
    end = _at(next_month, time.min)
    orders = list(
        Order.objects.filter(
            owner=profile.user,
            scheduled_at__gte=start,
            scheduled_at__lt=end,
            cancelled_at__isnull=True,
        ).select_related("service")
    )
    grouped: dict[date, list[Order]] = defaultdict(list)
    for order in orders:
        grouped[timezone.localtime(order.scheduled_at).date()].append(order)

    closed_dates = set(
        ScheduleException.objects.filter(
            owner=profile.user,
            date__gte=first,
            date__lt=next_month,
            is_active=True,
        ).values_list("date", flat=True)
    )

    today = timezone.localdate()
    last_day = today + timedelta(days=MAX_BOOKING_DAYS)
    limit = profile.max_express_slots or 0
    result = []
    cursor = first
    while cursor < next_month:
        reason = ""
        if cursor < today:
            reason = "Прошедшая дата"
        elif cursor > last_day:
            reason = "Слишком далеко"
        elif cursor in closed_dates:
            reason = "День закрыт мастером"
        elif not profile.is_working_day(cursor):
            reason = "Выходной"
        elif service.is_express and _overbook_count(grouped[cursor]) >= limit:
            reason = "Лимит экспресс-записей"
        else:
            slots = get_slots_for_day(
                profile,
                service,
                cursor,
                orders=grouped[cursor],
                now=now,
            )
            if not slots:
                reason = "Нет свободного времени"
        result.append(
            {
                "date": cursor.isoformat(),
                "day": cursor.day,
                "weekday": cursor.weekday(),
                "available": not reason,
                "reason": reason,
            }
        )
        cursor += timedelta(days=1)
    return result


def validate_booking(
    profile: MasterProfile, service: Service, scheduled_at: datetime
) -> Slot:
    scheduled_at = _aware_or_current(scheduled_at)
    if service.owner_id != profile.user_id:
        raise BookingError("Услуга не принадлежит этому мастеру.")
    if not service.is_active:
        raise BookingError("Эта услуга сейчас недоступна для записи.")
    ensure_future_booking(scheduled_at)
    local_day = timezone.localtime(scheduled_at).date()
    if is_day_closed(profile.user, local_day):
        raise BookingError(
            "Этот день закрыт мастером. Выберите другую дату."
        )
    slot = get_slot_for_start(profile, service, scheduled_at)
    if slot is None:
        raise BookingError(
            "Выбранное время недоступно. Выберите другой день или слот."
        )
    return slot


def create_booking(
    *,
    owner,
    service: Service,
    scheduled_at: datetime,
    client_name: str,
    phone: str,
    stage=None,
) -> tuple[Order, Slot]:
    """Создаёт запись под блокировкой мастера и повторной проверкой слота.

    ``stage`` оставлен только для совместимости со старыми вызовами:
    новая воронка работает через ``Order.status``.
    """
    if timezone.is_naive(scheduled_at):
        scheduled_at = timezone.make_aware(
            scheduled_at, timezone.get_current_timezone()
        )
    ensure_future_booking(scheduled_at)
    lock = booking_lock(owner.pk)
    with lock:
        with transaction.atomic():
            profile = MasterProfile.for_user(owner)
            profile = MasterProfile.objects.select_for_update().get(
                pk=profile.pk
            )
            try:
                service = Service.objects.select_for_update().get(
                    pk=service.pk, owner=owner, is_active=True
                )
            except Service.DoesNotExist as error:
                raise BookingError("Услуга недоступна для записи.") from error

            day = timezone.localtime(scheduled_at).date()
            if is_day_closed(owner, day):
                raise BookingError(
                    "Этот день закрыт мастером. Выберите другую дату."
                )
            start, end = _day_bounds(day)
            orders = list(
                Order.objects.select_for_update()
                .filter(
                    owner=owner,
                    scheduled_at__gte=start,
                    scheduled_at__lt=end,
                    cancelled_at__isnull=True,
                )
                .select_related("service")
            )
            slot = get_slot_for_start(
                profile, service, scheduled_at, orders=orders
            )
            if slot is None:
                raise BookingError(
                    "Это время уже заняли. Выберите другой слот."
                )

            client = Client.find_by_phone(owner, phone)
            if client is None:
                client = Client.objects.create(
                    owner=owner, name=client_name, phone=phone
                )

            order = Order.objects.create(
                owner=owner,
                client=client,
                service=service,
                service_name=service.name,
                status=Order.STATUS_NEW,
                scheduled_at=scheduled_at,
                duration_minutes=service.duration_minutes,
                is_overbook=slot.is_overbook,
                total_amount=service.price,
                paid_amount=0,
                is_paid=False,
                payment_method=Order.PAYMENT_NONE,
                work_details="",
            )
            return order, slot
