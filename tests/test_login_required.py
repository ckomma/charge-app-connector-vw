import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from vw_app_connector import (
    ActionQuarantined, AppState, BackgroundCache, BackgroundTransientBackoff,
    HealthData, TransientVolkswagenState, VehicleData, VolkswagenReader,
)


def screen(*labels, package="test.vw"):
    root = ET.Element("hierarchy")
    for index, label in enumerate(labels):
        ET.SubElement(root, "node", {
            "package": package, "bounds": "[0,0][300,60]",
            "text" if index % 2 else "content-desc": label,
        })
    return root


class LoginTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "backoff.json"
        self.guard = BackgroundTransientBackoff(self.path)
        self.reader = VolkswagenReader.__new__(VolkswagenReader)
        self.reader.package = "test.vw"
        self.reader.login_guard = self.guard
        self.reader.shell = Mock()
        self.reader.read_ui_dump = Mock()
        self.welcome = screen("Willkommen bei Volkswagen", "Anmelden", "Registrieren")

    def test_localized_welcome_stops_before_navigation_or_relaunch(self):
        for root in (self.welcome, screen(" WELCOME to Volkswagen! ", "Log in", "Register"),
                     screen("Welcome to Volkswagen", "Sign in", "Sign up")):
            with self.subTest(root=root):
                self.reader.read_ui_dump.return_value = ET.tostring(root)
                self.reader.shell.reset_mock()
                with self.assertRaises(TransientVolkswagenState) as caught:
                    self.reader.with_retries(lambda: self.reader.dump_ui("test.xml"), "CHARGE")
                self.assertEqual(self.reader.error_category(caught.exception), "LOGIN_REQUIRED")
                self.reader.shell.assert_called_once()
                self.assertTrue(self.guard.login_required)

    def test_no_false_positive(self):
        for root in (screen("Anmelden", "Registrieren"),
                     screen("Welcome to Volkswagen", "Sign in"),
                     screen("Welcome to Volkswagen", "Log in", "Register", package="other")):
            self.reader.check_login_screen(root)
        self.assertFalse(self.guard.login_required)

    def test_restart_expiry_and_verified_recovery(self):
        with self.assertRaises(TransientVolkswagenState):
            self.reader.check_login_screen(self.welcome)
        self.assertAlmostEqual(self.guard.retry_in_seconds(), 1800, delta=3)
        guard = self.reader.login_guard = BackgroundTransientBackoff(self.path)
        self.assertTrue(guard.login_required)
        loader = Mock()
        cache = BackgroundCache("charge", loader, lambda _: 10, VehicleData,
                                shared_backoff=guard, auto_refresh=False)
        cache.value = VehicleData(soc=42)
        self.assertEqual(cache.get().errorCategory, "LOGIN_REQUIRED")
        self.assertTrue(cache.get().stale)
        self.assertEqual(cache.refresh().soc, 42)
        loader.assert_not_called()
        with patch("time.time", return_value=guard.state["nextAttemptAt"] + 1):
            self.assertEqual(guard.retry_in_seconds(), 0)
            self.assertTrue(guard.login_required)
            self.reader.app_in_foreground = Mock(return_value=True)
            self.reader.ui_update_timeout = 5
            self.reader.dump_ui_with_compose_fallback = Mock(
                return_value=screen("Battery range 123 km"))
            self.reader.open_overview()
        self.assertFalse(BackgroundTransientBackoff(self.path).login_required)
        loader.return_value = VehicleData(soc=55)
        self.assertEqual(cache.refresh().soc, 55)
        self.assertFalse(cache.get().stale)

    def test_health_and_write_gate_before_budget_or_queue(self):
        state = AppState.__new__(AppState)
        state.reader = Mock()
        state.background_backoff = self.guard
        state.verified_app_version = "4.12.2"
        state.reader.phone_health.side_effect = lambda: HealthData(
            adbState="device", appVersion=state.verified_app_version)
        state.charge = SimpleNamespace(last_success_at="now", refreshing=False,
                                       value=VehicleData(), last_error="", age=lambda: 1)
        state.details = state.location = SimpleNamespace(last_success_at="", age=lambda: 1)
        state.usage = Mock()
        state.usage.snapshot.return_value = dict(backgroundUsed=1, backgroundLimit=180,
                                                 actionsUsed=0, actionsLimit=20, cooldownSeconds=0)
        self.guard.record_failure("LOGIN_REQUIRED")
        for submit in (state.action, state.submit_action):
            with self.assertRaises(ActionQuarantined) as exc:
                submit("charging/start", {})
            self.assertEqual(exc.exception.category, "LOGIN_REQUIRED")
        state.usage.acquire_action.assert_not_called()
        state.reader.phone_health.assert_not_called()
        health = state.health()
        self.assertTrue(health.loginRequired)
        self.assertFalse(health.actionAvailable)
        self.assertEqual(health.actionBlockedReason, "LOGIN_REQUIRED")
        self.assertIn("LOGIN_REQUIRED", health.statusReasons)
        self.assertEqual(health.status, "degraded")
        self.guard.confirm_overview()
        state.ensure_action_allowed("charging/start")
        self.assertTrue(state.health().actionAvailable)
        self.assertNotIn("LOGIN_REQUIRED", state.health().statusReasons)
