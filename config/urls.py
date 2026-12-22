from django.conf import settings
from django.contrib import admin
from django.urls import include, path

from config import pwa
from connector.views import McpView

# Кореневої сторінки немає навмисно: редирект на адмінку розкрив би її нестандартний шлях.
urlpatterns = [
    # Перед адмінкою: інакше її catch-all відправить на сторінку входу.
    path(settings.ADMIN_URL + "manifest.webmanifest", pwa.manifest, name="pwa_manifest"),
    path(settings.ADMIN_URL + "sw.js", pwa.service_worker, name="pwa_service_worker"),
    path(settings.ADMIN_URL, admin.site.urls),
    path("api/budget/", include("budget.api.urls")),
    path("api/expenses/", include("expenses.api.urls")),
    path("mcp/", McpView.as_view(), name="mcp"),
    # Без слеша теж: POST не можна перенаправити, не загубивши тіла.
    path("mcp", McpView.as_view()),
]
