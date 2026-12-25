import json
import os
import runpy
from pathlib import Path
from unittest.mock import patch

from django.db import DatabaseError
from django.test import SimpleTestCase, override_settings

from request_hub import local_debug


class DebugLaunchVersionTests(SimpleTestCase):
    def test_launch_versions_use_default_or_explicit_environment(self):
        root = Path(__file__).resolve().parents[1]
        launch = json.loads((root / ".vscode" / "launch.json").read_text(encoding="utf-8-sig"))
        for config in launch["configurations"]:
            for explicit_version, expected in ((None, "dev"), ("v58.0", "v58.0")):
                with self.subTest(configuration=config["name"], version=explicit_version):
                    environment = {}
                    if explicit_version is not None:
                        environment["APP_VERSION"] = explicit_version
                    environment.update(config.get("env", {}))
                    with patch.dict(os.environ, environment, clear=True), patch("dotenv.load_dotenv"):
                        if config["program"].endswith("local_debug.py"):
                            local = {"DB_HOST": "127.0.0.1", "DB_PORT": "55432", "DB_NAME": "local",
                                     "DB_USER": "dev", "DB_PASSWORD": "test", "DJANGO_SECRET_KEY": "test"}
                            with patch.object(local_debug, "dotenv_values", return_value=local):
                                local_debug.configure_local(root / ".env.local")
                            self.assertEqual(os.environ["DJANGO_DEBUG"], "True")
                        loaded = runpy.run_path(str(root / "request_hub" / "settings.py"))
                    with override_settings(APP_VERSION=loaded["APP_VERSION"], SECURE_SSL_REDIRECT=False):
                        response = self.client.get("/release/")
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json()["version"], expected)


@override_settings(SECURE_SSL_REDIRECT=False)
class ReleaseHealthTests(SimpleTestCase):
    def test_release_reports_revision_without_caching(self):
        with patch.dict(os.environ, APP_REVISION="a" * 40):
            response = self.client.get("/release/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["revision"], "a" * 40)
        self.assertIn("no-store", response.headers["Cache-Control"])

    def test_healthz_does_not_access_database(self):
        response = self.client.get("/healthz/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"ok")
        self.assertIn("no-store", response.headers["Cache-Control"])

    def test_readiness_checks_database(self):
        with patch("request_hub.urls.connection") as database:
            response = self.client.get("/readyz/")
        database.cursor.return_value.__enter__.return_value.execute.assert_called_once_with("SELECT 1")
        self.assertEqual(response.json(), {"ready": True})

    def test_readiness_failure_is_generic(self):
        with patch("request_hub.urls.connection") as database:
            database.cursor.side_effect = DatabaseError("private connection details")
            response = self.client.get("/readyz/")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"ready": False})
        self.assertNotContains(response, "private connection details", status_code=503)

    def test_endpoints_reject_post(self):
        for endpoint in ("/healthz/", "/readyz/", "/release/"):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(self.client.post(endpoint).status_code, 405)