import os
import tempfile
from pathlib import Path

from django.test import SimpleTestCase, override_settings

from budget.templatetags.versioned_static import versioned_static


class VersionedStaticTests(SimpleTestCase):
    def test_version_follows_the_collected_file(self):
        with tempfile.TemporaryDirectory() as root, override_settings(DEBUG=False, STATIC_ROOT=root):
            file = Path(root, "budget", "overview.css")
            file.parent.mkdir()
            file.write_text("")
            os.utime(file, (100, 100))
            self.assertTrue(versioned_static("budget/overview.css").endswith("budget/overview.css?v=100"))
            os.utime(file, (200, 200))
            self.assertTrue(versioned_static("budget/overview.css").endswith("?v=200"))

    def test_missing_file_has_no_version(self):
        with tempfile.TemporaryDirectory() as root, override_settings(DEBUG=False, STATIC_ROOT=root):
            self.assertTrue(versioned_static("budget/overview.css").endswith("budget/overview.css"))

    @override_settings(DEBUG=True)
    def test_development_uses_the_source_file(self):
        self.assertRegex(versioned_static("budget/overview.css"), r"\?v=\d+$")
