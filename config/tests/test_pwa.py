import json

from django.contrib.staticfiles import finders
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse


class PwaTests(TestCase):
    def test_manifest_is_public_and_scoped_to_admin(self):
        response = self.client.get(reverse("pwa_manifest"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/manifest+json")
        data = json.loads(response.content)
        admin_root = reverse("admin:index")
        self.assertEqual(data["scope"], admin_root)
        self.assertEqual(data["display"], "standalone")
        self.assertEqual(data["start_url"], reverse("admin:budget_month_overview"))
        self.assertTrue(data["start_url"].startswith(admin_root))
        sizes = {icon["sizes"] for icon in data["icons"]}
        self.assertTrue({"192x192", "512x512"} <= sizes)
        self.assertIn("maskable", {icon["purpose"] for icon in data["icons"]})
        for icon in data["icons"]:
            self.assertIsNotNone(finders.find(icon["src"].removeprefix("/static/")), icon["src"])

    def test_service_worker_lives_in_admin_scope(self):
        url = reverse("pwa_service_worker")
        self.assertTrue(url.startswith(reverse("admin:index")))
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("javascript", response["Content-Type"])
        self.assertIn('addEventListener("fetch"', response.content.decode())

    def test_admin_pages_link_manifest_and_register_worker(self):
        user = User.objects.create_superuser("admin", "admin@example.com", "password-for-tests")
        self.client.force_login(user)
        response = self.client.get(reverse("admin:budget_month_overview"))
        self.assertContains(response, f'rel="manifest" href="{reverse("pwa_manifest")}"')
        self.assertContains(response, reverse("pwa_service_worker"))
        self.assertContains(response, 'href="/static/favicon.svg"')
        self.assertContains(response, 'href="/static/pwa/apple-touch-icon.png"')
        self.assertIsNotNone(finders.find("pwa/apple-touch-icon.png"))
