"""Сотрудники мастерской и безопасный перенос исполнителей заказов."""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def map_executors(apps, schema_editor):
    Order = apps.get_model("shop", "Order")
    Employee = apps.get_model("shop", "Employee")
    User = apps.get_model("auth", "User")

    for order in Order.objects.exclude(executor_id=None).select_related("owner"):
        old_executor_id = order.executor_id
        employee = None
        if old_executor_id != order.owner_id:
            user = User.objects.filter(pk=old_executor_id).first()
            name = (
                user.get_username()
                if user is not None
                else f"Сотрудник {old_executor_id}"
            )[:120]
            employee, _ = Employee.objects.get_or_create(
                owner_id=order.owner_id,
                name=name,
                defaults={"role": "Мастер", "is_active": True},
            )
        order.executor_employee = employee
        order.save(update_fields=["executor_employee"])


class Migration(migrations.Migration):

    dependencies = [
        ("shop", "0008_order_cancelled_at_order_cancelled_reason"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="Employee",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("name", models.CharField(max_length=120, verbose_name="Имя")),
                (
                    "role",
                    models.CharField(
                        blank=True, max_length=80, verbose_name="Роль"
                    ),
                ),
                (
                    "is_active",
                    models.BooleanField(default=True, verbose_name="Активен"),
                ),
                (
                    "created_at",
                    models.DateTimeField(
                        auto_now_add=True, verbose_name="Создан"
                    ),
                ),
                (
                    "owner",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="employees",
                        to=settings.AUTH_USER_MODEL,
                        verbose_name="Владелец",
                    ),
                ),
            ],
            options={
                "verbose_name": "Сотрудник",
                "verbose_name_plural": "Сотрудники",
                "ordering": ("name", "id"),
            },
        ),
        migrations.AddField(
            model_name="order",
            name="executor_employee",
            field=models.ForeignKey(
                blank=True,
                help_text="Владелец или сотрудник мастерской, который выполняет заказ.",
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="orders",
                to="shop.employee",
                verbose_name="Исполнитель",
            ),
        ),
        migrations.RunPython(map_executors, migrations.RunPython.noop),
        migrations.RemoveField(
            model_name="order",
            name="executor",
        ),
        migrations.RenameField(
            model_name="order",
            old_name="executor_employee",
            new_name="executor",
        ),
    ]
