"""Доступные мастера-исполнители для назначения на заказ."""

from django.contrib.auth import get_user_model


def executor_queryset():
    return get_user_model().objects.filter(is_active=True).order_by("username")


def available_executors():
    return list(executor_queryset())


def executor_display_name(user) -> str:
    profile = getattr(user, "master_profile", None)
    return profile.display_name if profile is not None else user.get_username()


def executor_options():
    return [
        {"id": user.pk, "name": executor_display_name(user)}
        for user in executor_queryset()
    ]


def single_executor():
    executors = list(executor_queryset()[:2])
    return executors[0] if len(executors) == 1 else None
