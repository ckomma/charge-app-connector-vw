import io
import os
import time
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, Mock, patch

from vw_app_connector import (
    ActionQuarantined, BackgroundCache, TransientEndpointState, VehicleData,
    VehicleSync, VolkswagenReader, VolkswagenRateLimit,
)


def sample(age, status="C"):
    return VehicleData(status=status, sourceObservedAt=datetime.fromtimestamp(
        int(time.time()) - age * 60).astimezone().isoformat(), syncAgeMinutes=age)


class VehicleSyncTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {"VEHICLE_SYNC_AUTO": "true", "VEHICLE_SYNC_EVCC_URL": "",
                                      "VEHICLE_SYNC_MIN_SECONDS": "900",
                                      "VEHICLE_SYNC_DAILY_LIMIT": "6"})
        env.start()
        self.addCleanup(env.stop)
        self.app = app = MagicMock()
        app.background_backoff.blocking_reason.return_value = ""
        app.usage.snapshot.return_value = dict(cooldownSeconds=0, actionsUsed=1, actionsLimit=20,
                                               backgroundUsed=5, backgroundLimit=180)
        app.charge.value = sample(20)
        app.charge.set_value.side_effect = lambda v: v
        app.reader._read.return_value = sample(20)
        app.reader.read.return_value = sample(0)
        app.reader.press_vehicle_sync.side_effect = lambda callback: callback()
        self.sync = VehicleSync(app, Path(tmp.name) / "sync.json")

    def test_exact_localized_button_and_disabled_states(self):
        for label in ("Jetzt synchronisieren", "Synchronise now", "Synchronize now"):
            root = ET.fromstring(f'<node text="{label}" enabled="true" clickable="true" bounds="[10,30][110,90]"/>')
            self.assertEqual(VolkswagenReader.sync_button(root), (60, 60))
            root.set("enabled", "false")
            with self.assertRaises(TransientEndpointState):
                VolkswagenReader.sync_button(root)
            root.set("text", label + " info")
            self.assertIsNone(VolkswagenReader.sync_button(root))

    def test_no_retry_after_ambiguous_tap(self):
        reader = VolkswagenReader.__new__(VolkswagenReader)
        reader.launch = Mock()
        reader.app_in_foreground = Mock(return_value=True)
        reader.open_charging_settings = Mock(return_value=ET.fromstring(
            '<node text="Jetzt synchronisieren" enabled="true" clickable="true" bounds="[0,0][100,80]"/>'))
        reader.shell = Mock(side_effect=RuntimeError("transport lost"))
        with self.assertRaises(RuntimeError):
            reader.press_vehicle_sync(Mock())
        reader.shell.assert_called_once_with("input", "tap", "50", "40")

    def test_evcc_authoritative_and_age(self):
        self.assertFalse(self.sync.due(sample(9)))
        self.assertFalse(self.sync.due(sample(20, "A")))
        self.assertTrue(self.sync.due(sample(10)))
        self.sync.evcc = "http://example.invalid/api/state"
        for state, expected in [(b'{"loadpoints":[{"charging":false,"chargePower":0}]}', False),
                                (b'{"result":{"loadpoints":[{"charging":true,"chargePower":1000}]}}', True),
                                (b'{}', False)]:
            with patch("vw_app_connector.urlopen", return_value=io.BytesIO(state)):
                self.assertEqual(self.sync.due(sample(20, "A" if expected else "C")), expected)
        with patch("vw_app_connector.urlopen", side_effect=TimeoutError()):
            self.assertFalse(self.sync.due(sample(20)))

    def test_attempt_is_durable_and_coalesces(self):
        self.sync.busy = True
        self.assertEqual(self.sync.request()["status"], "coalesced")
        with patch("time.sleep") as wait:
            self.sync.run(False)
        wait.assert_called_once_with(90)
        saved = VehicleSync(self.app, self.sync.path)
        self.assertEqual(saved.snapshot()["state"], "confirmed")
        self.assertTrue(saved.snapshot()["lastConfirmedAt"])
        self.assertEqual(saved.request()["reason"], "SYNC_INTERVAL")
        saved.limit = 1
        self.assertEqual(saved.request()["reason"], "SYNC_LIMIT")
        self.app.usage.acquire_action.assert_called_once()

    def test_guardrails(self):
        for reason in ("REST_MODE_PAUSED", "LOGIN_REQUIRED", "APP_VERSION"):
            self.app.ensure_action_allowed.side_effect = ActionQuarantined(reason, "", "")
            self.assertEqual(self.sync.request()["reason"], reason)
        self.app.ensure_action_allowed.side_effect = None
        self.app.usage.snapshot.return_value["cooldownSeconds"] = 60
        self.assertEqual(self.sync.request()["reason"], "RATE_LIMIT")
        self.app.reader.press_vehicle_sync.assert_not_called()

    @patch("time.sleep")
    def test_automatic_rechecks_and_limits_retry(self, _):
        self.app.reader._read.return_value = sample(0)
        self.sync.run(True)
        self.app.reader.press_vehicle_sync.assert_not_called()
        self.app.reader._read.return_value = sample(20)
        self.app.reader.read.return_value = sample(19.5)
        self.sync.run(True)
        self.assertEqual(self.sync.snapshot()["state"], "unconfirmed")
        self.assertFalse(self.sync.due(sample(20)))
        self.sync.data["lastAttempt"] -= 1801
        self.assertTrue(self.sync.due(sample(20)))
        self.sync.run(True)
        self.sync.data["lastAttempt"] -= 1801
        self.assertFalse(self.sync.due(sample(20)))
        self.assertFalse(self.sync.snapshot()["lastConfirmedAt"])

    def test_rate_limit_preserved(self):
        self.app.reader.press_vehicle_sync.side_effect = VolkswagenRateLimit("TOO_MANY_REQUESTS", "")
        self.sync.run(False)
        self.app.usage.record_rate_limit.assert_called_once_with("TOO_MANY_REQUESTS")
        self.app.reader.read.assert_not_called()

    def test_paced_startup_does_not_invalidate_fresh_sync(self):
        loader = Mock(side_effect=TransientEndpointState(
            "BACKGROUND_BUDGET_PACED", "waiting", retry_after_seconds=1200))
        cache = BackgroundCache("charge", loader, lambda _: 300, VehicleData, auto_refresh=False)
        cache.set_value(sample(1))
        cache.request_early_refresh()
        self.assertFalse(cache.refresh().stale)
        self.assertTrue(cache.early_refresh_requested)
        self.assertFalse(cache.get().stale)
        self.assertGreater(cache.activity()["retryInSeconds"], 0)
        cache.auto_refresh = True
        cache.last_success_monotonic -= 301
        expired = cache.get()
        self.assertTrue(expired.stale)
        self.assertEqual(expired.errorCategory, "BACKGROUND_BUDGET_PACED")
