"""Безопасный маппинг старых этапов воронки в новые статусы заказа."""

from django.db import migrations


def map_orders(apps, schema_editor):
    Order = apps.get_model("shop", "Order")
    for order in Order.objects.select_related("stage").all():
        name = (order.stage.name.casefold() if order.stage_id else "")
        is_paid = bool(
            order.total_amount > 0
            and order.paid_amount >= order.total_amount
        )
        if is_paid:
            status = "done"
        elif order.stage_id and order.stage.is_final:
            status = "to_pay"
        elif any(word in name for word in ("выполн", "заверш", "готов")):
            status = "to_pay"
        elif any(word in name for word in ("оплат", "касс")):
            status = "to_pay"
        elif any(
            word in name
            for word in ("работ", "изготов", "замер", "осмотр", "предоплат")
        ):
            status = "in_progress"
        elif any(word in name for word in ("подтвержд", "согласован")):
            status = "confirmed"
        else:
            status = "new"
        Order.objects.filter(pk=order.pk).update(
            status=status, is_paid=is_paid
        )


class Migration(migrations.Migration):
    dependencies = [
        ("shop", "0005_order_executor_order_is_paid_order_status_and_more"),
    ]

    operations = [
        migrations.RunPython(map_orders, migrations.RunPython.noop),
    ]
