"""Сотрудники мастерской и варианты исполнителя для заказа."""

from .models import Employee


def active_employees(owner):
    return Employee.objects.filter(owner=owner, is_active=True).order_by(
        "name", "id"
    )


def has_employees(owner) -> bool:
    return active_employees(owner).exists()


def executor_options(owner):
    employees = active_employees(owner)
    if not employees.exists():
        return []
    return [
        {
            "id": "",
            "name": "Владелец",
            "role": "",
            "is_owner": True,
        },
        *[
            {
                "id": employee.pk,
                "name": employee.name,
                "role": employee.role,
                "is_owner": False,
            }
            for employee in employees
        ],
    ]
