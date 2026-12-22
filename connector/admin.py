from django.contrib import admin, messages
from django.http import HttpRequest, HttpResponseRedirect
from django.urls import reverse
from django.utils.html import format_html
from unfold.admin import ModelAdmin
from unfold.decorators import action, display

from connector.models import AccessToken
from expenses.api.authentication import issue_token


@admin.register(AccessToken)
class AccessTokenAdmin(ModelAdmin):
    list_display = ["name", "token_hint_display", "is_active", "last_used_at"]
    fields = ["name", "is_active", "token_hint_display", "created_at", "last_used_at"]
    readonly_fields = ["token_hint_display", "created_at", "last_used_at"]
    actions_detail = ["rotate_token"]

    @display(description="токен")
    def token_hint_display(self, obj: AccessToken) -> str:
        return f"{obj.token_hint}…" if obj.token_hint else "—"

    def save_model(self, request, obj: AccessToken, form, change):
        token = None if change else issue_token(obj)
        super().save_model(request, obj, form, change)
        if token:
            self._show_token(request, obj, token)

    @staticmethod
    def _show_token(request: HttpRequest, obj: AccessToken, token: str) -> None:
        messages.warning(
            request,
            format_html(
                "Токен «{}»: <code class='select-all'>{}</code> Адреса конектора: <code class='select-all'>{}</code> "
                "Впишіть їх у налаштуваннях конектора в Claude: токен більше не показується.",
                obj,
                token,
                request.build_absolute_uri(reverse("mcp")),
            ),
        )

    @action(description="Новий токен", icon="key", url_path="rotate-token")
    def rotate_token(self, request: HttpRequest, object_id):
        obj = AccessToken.objects.get(pk=object_id)
        token = issue_token(obj)
        obj.save(update_fields=["token_hash", "token_hint"])
        self._show_token(request, obj, token)
        messages.info(request, "Старий токен більше не працює.")
        return HttpResponseRedirect(reverse("admin:connector_accesstoken_change", args=[obj.pk]))
