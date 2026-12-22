from django.db import models


class AccessToken(models.Model):
    """Токен, яким Claude входить на /mcp/. Дає лише читання; у базі лежить тільки його SHA-256."""

    name = models.CharField("назва", max_length=100)
    token_hash = models.CharField("хеш токена", max_length=64, unique=True, editable=False)
    token_hint = models.CharField(
        "початок токена", max_length=8, editable=False, help_text="Щоб упізнати токен, не зберігаючи його."
    )
    is_active = models.BooleanField("активний", default=True)
    created_at = models.DateTimeField("створено", auto_now_add=True)
    last_used_at = models.DateTimeField("останній запит", null=True, blank=True, editable=False)

    class Meta:
        ordering = ["name"]
        verbose_name = "токен Claude"
        verbose_name_plural = "токени Claude"

    def __str__(self) -> str:
        return self.name
