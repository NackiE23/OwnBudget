"""
Встановлення OwnBudget як застосунку (PWA): маніфест і service worker.

Обидва файли віддаються з-під шляху адмінки, бо область застосунку (scope)
не може бути ширшою за каталог маніфесту й service worker. Окремим
статичним файлом їх не зробити: шлях адмінки задається змінною середовища.
Доступні без входу, бо браузер завантажує маніфест без cookies; секретів
у них немає.
"""

import json

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.templatetags.static import static
from django.urls import reverse
from django.views.decorators.cache import cache_control
from django.views.decorators.http import require_GET

# Колір верхньої панелі застосунку й екрана запуску: темний фон іконки.
THEME_COLOR = "#0f172a"
BACKGROUND_COLOR = "#0f172a"


def admin_root() -> str:
    return "/" + settings.ADMIN_URL


@require_GET
@cache_control(max_age=3600)
def manifest(request: HttpRequest) -> HttpResponse:
    start_url = reverse("admin:budget_month_overview")
    data = {
        "id": admin_root(),
        "name": "OwnBudget",
        "short_name": "OwnBudget",
        "description": "Місячний бюджет і накопичення",
        "lang": "uk",
        "start_url": start_url,
        "scope": admin_root(),
        "display": "standalone",
        "theme_color": THEME_COLOR,
        "background_color": BACKGROUND_COLOR,
        "icons": [
            {"src": static("pwa/icon-192.png"), "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": static("pwa/icon-512.png"), "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": static("pwa/icon-maskable-512.png"), "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
    }
    return HttpResponse(json.dumps(data, ensure_ascii=False), content_type="application/manifest+json")


# Мережа завжди першою: дані бюджету не кешуються. Без мережі сторінка
# застосунку показує коротке повідомлення замість помилки браузера.
SERVICE_WORKER = """\
const OFFLINE_PAGE = `<!doctype html>
<html lang="uk"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>OwnBudget</title>
<style>
  body { align-items: center; background: %(background)s; color: #e2e8f0; display: flex; font-family: system-ui, sans-serif;
         justify-content: center; margin: 0; min-height: 100vh; padding: 1rem; text-align: center; }
  button { background: #e2e8f0; border: 0; border-radius: 0.375rem; color: #0f172a; font: inherit; margin-top: 1rem; padding: 0.5rem 1rem; }
</style></head>
<body><div><p>Немає з'єднання з сервером.</p><button onclick="location.reload()">Спробувати ще раз</button></div></body></html>`;

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

self.addEventListener("fetch", (event) => {
    if (event.request.mode !== "navigate") return;
    event.respondWith(
        fetch(event.request).catch(
            () => new Response(OFFLINE_PAGE, { headers: { "Content-Type": "text/html; charset=utf-8" } }),
        ),
    );
});
"""


@require_GET
@cache_control(no_cache=True)
def service_worker(request: HttpRequest) -> HttpResponse:
    script = SERVICE_WORKER % {"background": BACKGROUND_COLOR}
    return HttpResponse(script, content_type="text/javascript; charset=utf-8")
