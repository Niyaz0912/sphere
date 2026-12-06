"""Данные для календаря и временных сеток рабочего стола."""

import calendar as calendar_module
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal

from django.urls import reverse
from django.utils import timezone

PX_PER_MINUTE = 1.15
STEP_MINUTES = 30
MIN_GRID_HEIGHT = 240
MIN_CARD_HEIGHT = 40
GAP_MINUTES = 120
GAP_HEIGHT = 34
WEEKDAY_SHORT = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
LOAD_LABELS = {
    "free": "Свободно",
    "partial": "Частично",
    "full": "Занято",
    "blocked": "Закрыто",
    "off": "Выходной",
}


def _aware(day, clock):
    return timezone.make_aware(
        datetime.combine(day, clock), timezone.get_current_timezone()
    )


def _minutes(start, end) -> int:
    return max(int((end - start).total_seconds() // 60), 0)


def _merge_intervals(intervals):
    merged = []
    for start, end in sorted(intervals):
        if end <= start:
            continue
        if not merged or start > merged[-1][1]:
            merged.append([start, end])
        else:
            merged[-1][1] = max(merged[-1][1], end)
    return merged


def _row_in_gap(row, gap) -> bool:
    return row["start"] < gap["end"] and row["end"] > gap["start"]


def _day_free_intervals(profile, day, orders):
    shift_start, shift_end = profile.get_shift_times()
    start_dt = _aware(day, shift_start)
    end_dt = _aware(day, shift_end)
    if end_dt <= start_dt:
        return []

    busy = []
    for order in orders:
        order_start = timezone.localtime(order.scheduled_at)
        block_start = _aware(day, order_start.time())
        block_end = block_start + timedelta(
            minutes=order.effective_duration_minutes or 30
        )
        if block_start < end_dt and block_end > start_dt:
            busy.append(
                (max(block_start, start_dt), min(block_end, end_dt))
            )
    lunch = profile.get_lunch_times()
    if lunch:
        lunch_start = _aware(day, lunch[0])
        lunch_end = _aware(day, lunch[1])
        if lunch_start < end_dt and lunch_end > start_dt:
            busy.append(
                (max(lunch_start, start_dt), min(lunch_end, end_dt))
            )

    free = []
    cursor = start_dt
    for block_start, block_end in _merge_intervals(busy):
        if block_start > cursor:
            free.append((cursor, block_start))
        cursor = max(cursor, block_end)
    if cursor < end_dt:
        free.append((cursor, end_dt))
    return free


def day_load(profile, day, orders, *, closed=False, load_duration=30) -> str:
    if closed:
        return "blocked"
    if not profile.is_working_day(day):
        return "off"
    if not orders:
        return "free"
    required = max(int(load_duration or 30), 1)
    free = _day_free_intervals(profile, day, orders)
    if any(_minutes(start, end) >= required for start, end in free):
        return "partial"
    return "full"


def build_month_grid(
    *,
    profile,
    month_start,
    orders,
    closed_dates,
    selected_date,
    today,
    has_services: bool,
    load_duration: int = 30,
    now=None,
) -> dict:
    now = now or timezone.now()
    month_start = month_start.replace(day=1)
    weeks = calendar_module.Calendar(firstweekday=0).monthdatescalendar(
        month_start.year, month_start.month
    )
    orders_by_day = defaultdict(list)
    for order in orders:
        orders_by_day[
            timezone.localtime(order.scheduled_at).date()
        ].append(order)

    shift_start_time, shift_end_time = profile.get_shift_times()
    grid = []
    for week in weeks:
        row = []
        for day in week:
            day_orders = orders_by_day.get(day, [])
            is_working = profile.is_working_day(day)
            is_closed = day in closed_dates
            load = day_load(
                profile,
                day,
                day_orders,
                closed=is_closed,
                load_duration=load_duration,
            )
            in_month = (
                day.year == month_start.year
                and day.month == month_start.month
            )
            is_past = day < today
            can_book = (
                in_month
                and is_working
                and not is_closed
                and has_services
                and not is_past
            )
            booking_clock = None
            if can_book:
                candidate = _aware(day, shift_start_time)
                shift_end = _aware(day, shift_end_time)
                if day == today:
                    while candidate <= now:
                        candidate += timedelta(minutes=STEP_MINUTES)
                if candidate < shift_end:
                    booking_clock = candidate.strftime("%H:%M")
                else:
                    can_book = False
            row.append(
                {
                    "date": day,
                    "day": day.day,
                    "in_month": in_month,
                    "is_today": day == today,
                    "is_selected": day == selected_date,
                    "is_past": is_past,
                    "is_working": is_working,
                    "is_closed": is_closed,
                    "load": load,
                    "load_label": LOAD_LABELS[load],
                    "count": len(day_orders),
                    "total": sum(
                        (order.total_amount for order in day_orders),
                        Decimal("0.00"),
                    ),
                    "show_book": can_book,
                    "book_url": (
                        reverse("shop:order_create")
                        + f"?date={day:%Y-%m-%d}"
                        + (
                            f"&time={booking_clock}"
                            if booking_clock
                            else ""
                        )
                    ),
                    "day_url": (
                        reverse("shop:dashboard")
                        + f"?view=calendar&scale=day&date={day:%Y-%m-%d}"
                    ),
                }
            )
        grid.append(row)

    return {
        "month_start": month_start,
        "weeks": grid,
        "weekdays": WEEKDAY_SHORT,
        "load_duration": load_duration,
    }


def build_timeline_grid(
    *,
    profile,
    columns,
    mode,
    has_services: bool,
    selected_day=None,
    now=None,
    expand_start: str = "",
    collapse_gaps: bool = True,
) -> dict:
    now = now or timezone.now()
    anchor_day = (
        columns[0].get("day")
        if columns
        else selected_day or timezone.localdate()
    )
    selected_day = (
        selected_day
        or next(
            (
                column.get("day")
                for column in columns
                if column.get("is_selected")
            ),
            None,
        )
        or anchor_day
    )

    shift_start, shift_end = profile.get_shift_times()
    start_dt = _aware(anchor_day, shift_start)
    end_dt = _aware(anchor_day, shift_end)
    total_minutes = max(_minutes(start_dt, end_dt), 60)
    original_height = round(total_minutes * PX_PER_MINUTE)

    rows = []
    cursor = start_dt
    while cursor < end_dt:
        next_cursor = min(
            cursor + timedelta(minutes=STEP_MINUTES), end_dt
        )
        local_cursor = timezone.localtime(cursor)
        rows.append(
            {
                "time": local_cursor.strftime("%H:%M"),
                "label": local_cursor.strftime("%H:%M"),
                "start": cursor,
                "end": next_cursor,
                "top": round(_minutes(start_dt, cursor) * PX_PER_MINUTE),
                "height": max(
                    round(_minutes(cursor, next_cursor) * PX_PER_MINUTE),
                    1,
                ),
                "is_hour": local_cursor.minute == 0,
            }
        )
        cursor = next_cursor

    lunch = profile.get_lunch_times()
    lunch_start = lunch_end = None
    if lunch:
        lunch_start = _aware(anchor_day, lunch[0])
        lunch_end = _aware(anchor_day, lunch[1])
        if not (lunch_start < end_dt and lunch_end > start_dt):
            lunch_start = lunch_end = None

    # Свободные интервалы ищем сразу по всем колонкам: схлопывать можно
    # только время, которое пустует и у соло-мастера, и у всей команды.
    busy = []
    for column in columns:
        for order in column.get("orders", []):
            order_start = timezone.localtime(order.scheduled_at)
            day_start = _aware(anchor_day, order_start.time())
            day_end = day_start + timedelta(
                minutes=order.effective_duration_minutes or 30
            )
            if day_start < end_dt and day_end > start_dt:
                busy.append(
                    (
                        max(day_start, start_dt),
                        min(day_end, end_dt),
                    )
                )
    if lunch_start and lunch_end:
        busy.append((lunch_start, lunch_end))
    merged = _merge_intervals(busy)

    free = []
    cursor = start_dt
    for block_start, block_end in merged:
        if block_start > cursor:
            free.append((cursor, block_start))
        cursor = max(cursor, block_end)
    if cursor < end_dt:
        free.append((cursor, end_dt))

    gaps = []
    if collapse_gaps:
        for gap_start, gap_end in free:
            if _minutes(gap_start, gap_end) < GAP_MINUTES:
                continue
            start_label = timezone.localtime(gap_start).strftime("%H:%M")
            if expand_start and start_label == expand_start:
                continue
            original_gap_height = round(
                _minutes(gap_start, gap_end) * PX_PER_MINUTE
            )
            gaps.append(
                {
                    "start": gap_start,
                    "end": gap_end,
                    "start_label": start_label,
                    "end_label": timezone.localtime(gap_end).strftime("%H:%M"),
                    "saved": max(original_gap_height - GAP_HEIGHT, 0),
                    "top": 0,
                    "height": GAP_HEIGHT,
                    "label": (
                        f"{start_label}–"
                        f"{timezone.localtime(gap_end).strftime('%H:%M')} "
                        "• Свободное время"
                    ),
                    "book_url": (
                        reverse("shop:order_create")
                        + f"?date={selected_day:%Y-%m-%d}&time={start_label}"
                    ),
                    "expand_url": (
                        reverse("shop:dashboard")
                        + f"?view=calendar&date={selected_day:%Y-%m-%d}"
                        + f"&expand={start_label}"
                    ),
                }
            )

    def compressed_top(moment) -> int:
        original = _minutes(start_dt, moment) * PX_PER_MINUTE
        saved = sum(
            gap["saved"] for gap in gaps if moment >= gap["end"]
        )
        return max(round(original - saved), 0)

    total_saved = sum(gap["saved"] for gap in gaps)
    height = max(round(original_height - total_saved), MIN_GRID_HEIGHT)

    for gap in gaps:
        gap["top"] = compressed_top(gap["start"])

    visible_rows = []
    for row in rows:
        if any(_row_in_gap(row, gap) for gap in gaps):
            continue
        top = compressed_top(row["start"])
        if top >= height:
            continue
        visible_rows.append(
            {
                **row,
                "top": top,
                "height": max(min(row["height"], height - top), 1),
            }
        )

    lunch_block = None
    if lunch_start and lunch_end:
        lunch_top = compressed_top(lunch_start)
        lunch_block = {
            "top": lunch_top,
            "height": max(
                min(
                    round(_minutes(lunch_start, lunch_end) * PX_PER_MINUTE),
                    height - lunch_top,
                ),
                1,
            ),
            "label": "Обед",
        }

    today = timezone.localdate()
    for column in columns:
        column_day = column.get("day") or selected_day
        column_orders = list(column.get("orders", []))
        is_closed = bool(column.get("is_closed"))
        is_working = bool(column.get("is_working", True))
        can_book_column = (
            has_services
            and not is_closed
            and is_working
            and column_day >= today
        )

        column_busy = []
        cards = []
        for order in column_orders:
            start = timezone.localtime(order.scheduled_at)
            duration = order.effective_duration_minutes or 30
            end = start + timedelta(minutes=duration)
            column_busy.append((start, end))
            card_time = _aware(anchor_day, start.time())
            top = min(
                compressed_top(card_time),
                max(height - MIN_CARD_HEIGHT, 0),
            )
            card_height = max(
                round(max(duration, 15) * PX_PER_MINUTE),
                MIN_CARD_HEIGHT,
            )
            card_height = min(card_height, max(height - top, 30))

            pause = None
            service = order.service
            if service and service.has_technological_pause:
                pause = {
                    "top": round(service.pause_start_min * PX_PER_MINUTE),
                    "height": max(
                        round(service.pause_duration_min * PX_PER_MINUTE),
                        12,
                    ),
                    "label": "Окно ожидания",
                }

            cards.append(
                {
                    "order": order,
                    "top": top,
                    "height": card_height,
                    "start_label": start.strftime("%H:%M"),
                    "end_label": end.strftime("%H:%M"),
                    "is_side": bool(order.is_overbook),
                    "is_express": bool(
                        order.is_express or order.is_overbook
                    ),
                    "pause": pause,
                }
            )

        column_lunch_start = (
            _aware(column_day, lunch[0]) if lunch else None
        )
        column_lunch_end = (
            _aware(column_day, lunch[1]) if lunch else None
        )
        slots = []
        for row in visible_rows:
            slot_start = _aware(
                column_day, timezone.localtime(row["start"]).time()
            )
            slot_end = slot_start + timedelta(minutes=STEP_MINUTES)
            in_lunch = bool(
                column_lunch_start
                and column_lunch_end
                and slot_start < column_lunch_end
                and slot_end > column_lunch_start
            )
            in_order = any(
                slot_start < order_end and slot_end > order_start
                for order_start, order_end in column_busy
            )
            disabled = (
                not can_book_column
                or slot_start <= now
                or in_lunch
                or in_order
            )
            url = ""
            if not disabled:
                url = reverse("shop:order_create") + (
                    f"?date={column_day:%Y-%m-%d}&time={row['time']}"
                )
                if column.get("id"):
                    url += f"&executor={column['id']}"
            slots.append(
                {
                    "top": row["top"],
                    "height": row["height"],
                    "time": row["time"],
                    "url": url,
                    "disabled": disabled,
                }
            )

        column["cards"] = cards
        column["slots"] = slots
        column["count"] = len(column_orders)
        column["total"] = sum(
            (order.total_amount for order in column_orders), Decimal("0.00")
        )
        column["is_today"] = bool(column.get("is_today"))
        column["is_selected"] = bool(column.get("is_selected"))
        column["is_closed"] = is_closed
        column["is_working"] = is_working
        column["header_title"] = column.get(
            "header_title"
        ) or column.get("name") or f"{column_day:%d.%m}"

    if mode == "week" and columns:
        week_start = columns[0]["day"]
        week_end = columns[-1]["day"]
        range_label = (
            f"{week_start:%d.%m}–{week_end:%d.%m}"
            if week_start != week_end
            else f"{week_start:%d.%m.%Y}"
        )
    else:
        range_label = f"{selected_day:%d.%m.%Y}"

    return {
        "mode": mode,
        "height": height,
        "rows": visible_rows,
        "lunch": lunch_block,
        "columns": columns,
        "gaps": gaps,
        "is_working_day": profile.is_working_day(selected_day),
        "can_book": has_services,
        "shift_start": shift_start.strftime("%H:%M"),
        "shift_end": shift_end.strftime("%H:%M"),
        "range_label": range_label,
        "expand_start": expand_start,
    }
