from django.apps import AppConfig


class ConnectorConfig(AppConfig):
    """MCP-сервер: Claude читає бюджет і витрати для статистики, але нічого не змінює."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "connector"
    verbose_name = "Claude"
