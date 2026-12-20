import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from tempfile import TemporaryDirectory
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

from vw_app_connector import (
    DetailData, RefreshEvents, TransientEndpointState, UsageLimiter,
    VehicleData, VolkswagenReader, report_source_time,
)


class RefreshEventTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now().astimezone().replace(microsecond=0)
        self.sync = Mock(data={}, evcc="meter")
        self.sync.snapshot.return_value = {"lastConfirmedAt": ""}
        self.sync.timestamp.return_value = self.now.isoformat()
        self.sync.meter.return_value = False
        self.app = self.sync.app
        self.app.latest_trip = None
        self.app.details.value = DetailData(odometerKm=800)
        self.app.charge.value = VehicleData(
            status="A", locked=True, soc=60, sourceObservedAt=self.now.isoformat()
        )
        for cache in (self.app.details, self.app.location):
            cache.age.return_value = 7200
            cache.request_early_refresh.return_value = {"state": "queued"}
        self.events = RefreshEvents(self.sync)

    def poll(self, seconds=0):
        with patch("time.time", return_value=self.now.timestamp() + seconds):
            self.events.poll()

    def test_end_debounce_outage_and_restart(self):
        for t, power in [(0, True), (60, False), (120, True), (180, False),
                         (240, None), (300, False), (360, False)]:
            self.sync.meter.return_value = power
            self.poll(t)
        self.app.details.request_early_refresh.assert_not_called()
        self.sync.data = self.sync.save.call_args.kwargs
        self.events = RefreshEvents(self.sync)
        self.poll(420)
        self.poll(480)
        self.app.details.request_early_refresh.assert_called_once()
        self.assertEqual(self.events.events["details"]["reason"], "charge_end")

    def test_no_meter_only_fresh_charge_transition(self):
        self.sync.evcc = ""
        v = self.app.charge.value
        v.status = "C"
        self.poll()
        v.status, v.sourceStale = "B", True
        self.poll(60)
        self.poll(240)
        self.app.details.request_early_refresh.assert_not_called()
        v.sourceStale = False
        self.poll(300)
        self.poll(420)
        self.app.details.request_early_refresh.assert_called_once()

    def test_fresh_park_after_use_and_odometer(self):
        self.poll()
        v = self.app.charge.value
        v.soc, v.locked = 55, False
        self.poll()
        v.locked, v.sourceStale = True, True
        self.poll()
        self.app.location.request_early_refresh.assert_not_called()
        v.sourceStale = False
        self.poll()
        self.poll()
        self.app.location.request_early_refresh.assert_called_once()
        self.app.details.value.odometerKm += 1
        self.app.location.age.return_value = 100
        self.poll()
        self.app.location.request_early_refresh.assert_called_once()
        self.app.location.age.return_value = 1800
        self.app.details.value.odometerKm += 1
        self.poll()
        self.assertEqual(self.app.location.request_early_refresh.call_count, 2)

    def test_localized_report_and_bounded_retry(self):
        for label in ("Vor 18 h 9 min", "18 h 9 min ago", "18 hours 9 minutes ago"):
            self.assertEqual(report_source_time(label, self.now.isoformat()),
                             (self.now - timedelta(hours=18, minutes=9)).isoformat())
        self.assertEqual(report_source_time("unknown", self.now.isoformat()), "")
        self.app.details.value.warningLightsSourceAt = report_source_time(
            "Vor 18 h 9 min", self.now.isoformat()
        )
        self.app.details.value.observedAt = self.now.isoformat()
        self.poll()
        self.app.details.request_early_refresh.assert_not_called()
        self.sync.snapshot.return_value["lastConfirmedAt"] = self.now.isoformat()
        self.poll()
        self.poll()
        self.sync.snapshot.return_value["lastConfirmedAt"] = (
            self.now + timedelta(minutes=16)).isoformat()
        self.poll(960)
        self.app.details.request_early_refresh.assert_called_once()

    def test_recent_report_does_not_trigger(self):
        self.app.details.value.warningLightsSourceAt = (self.now - timedelta(hours=1)).isoformat()
        self.sync.snapshot.return_value["lastConfirmedAt"] = self.now.isoformat()
        self.poll()
        self.app.details.request_early_refresh.assert_not_called()

    def test_drive_between_connected_reads(self):
        v = self.app.charge.value
        v.status = "B"
        self.poll()
        v.status, v.soc = "A", 52
        self.poll(300)
        self.poll(360)
        self.app.location.request_early_refresh.assert_called_once()

    def test_event_budget_reserve_and_spacing(self):
        with TemporaryDirectory() as directory, patch.dict("os.environ", {
            "USAGE_STATE_FILE": str(Path(directory) / "usage.json"),
            "BACKGROUND_DAILY_LIMIT": "50", "BACKGROUND_MIN_INTERVAL_SECONDS": "0",
        }):
            limiter = UsageLimiter()
            with patch.object(limiter, "seconds_until_midnight", return_value=36000):
                def event(reserve=2):
                    limiter.acquire_background(
                        3, budget_name="details", event_refresh=True, reserve=lambda: reserve,
                        schedule=lambda: {"details": (3, 43200), "charge": (1, 300)},
                    )
                event()
                with self.assertRaises(TransientEndpointState) as caught:
                    event()
                self.assertEqual(caught.exception.reason, "BACKGROUND_BUDGET_PACED")
                limiter.state["backgroundLastByName"]["details"] -= 3600
                with self.assertRaises(TransientEndpointState) as caught:
                    event(45)
                self.assertEqual(caught.exception.reason, "BACKGROUND_BUDGET_RESERVED")
                event()
                self.assertEqual(limiter.snapshot()["backgroundUsed"], 6)

    def test_warning_card_not_maintenance_footer(self):
        for heading, label, expected in (
            ("Keine Meldungen", "Synchronisiert: Vor 21 h 5 min", True),
            ("No issues found", "Synchronised: 45 minutes ago", True),
            ("2 issues found", "Synced: Just now", True),
            ("Next service", "Synced: 45 minutes ago", False),
            ("Keine Meldungen", "Synchronisiert: Vor 2 Tagen", False),
        ):
            with self.subTest(heading=heading, label=label):
                root = ET.fromstring(f'<hierarchy><node text="{heading}"/>'
                                     f'<node text="{label}"/></hierarchy>')
                result = DetailData()
                VolkswagenReader.parse_vehicle_report(root, result)
                self.assertEqual(bool(result.warningLightsSourceAt), expected)
                self.assertTrue(result.reportSourceAt)

    def test_trip_delayed_and_durable(self):
        self.poll()
        self.app.charge.value.soc -= 3
        self.poll(60)
        self.app.location.request_early_refresh.assert_called_once()
        self.sync.data = self.sync.save.call_args.kwargs
        self.events = RefreshEvents(self.sync)
        self.poll(359)
        self.app.details.request_early_refresh.assert_not_called()
        self.poll(360)
        self.poll(420)
        self.app.details.request_early_refresh.assert_called_once()
        self.app.details.value.odometerKm += 4
        self.app.details.age.return_value = 10
        self.poll(480)
        self.assertNotIn("tripDue", self.events.events)

    def compare(self, offset, delta, vehicle_confirmed=True):
        base = self.now - timedelta(hours=18)
        at = self.now + timedelta(seconds=offset)
        self.sync.snapshot.return_value.update(
            lastConfirmedAt=at.isoformat() if vehicle_confirmed else "",
            lastReadbackAt=at.isoformat(), warningBaseline=base.isoformat(),
            readbackRequestedAt=(at - timedelta(seconds=120)).isoformat(),
        )
        self.app.details.value.warningLightsSourceAt = base.isoformat()
        self.poll(offset)
        self.assertEqual(self.events.events["warningState"], "pending")
        self.app.details.value.observedAt = (at + timedelta(seconds=30)).isoformat()
        self.app.details.value.warningLightsSourceAt = (
            (base + timedelta(seconds=delta)).isoformat() if delta is not None else ""
        )
        self.poll(offset + 60)
        self.poll(offset + 120)
        return self.events.events["warningState"]

    def test_pause_until_trip(self):
        self.assertEqual(self.compare(0, 60), "unchanged")
        self.assertEqual(self.compare(22000, -60), "unchanged")
        self.assertEqual(self.events.events["unchangedCount"], 2)
        self.assertEqual(self.compare(44000, None), "unknown")
        self.assertEqual(self.app.details.request_early_refresh.call_count, 2)
        self.app.charge.value.sourceObservedAt = (self.now + timedelta(seconds=44200)).isoformat()
        self.app.charge.value.soc -= 3
        self.poll(44200)
        self.assertEqual(self.events.events["unchangedCount"], 0)

    def test_warning_result_independent_of_vehicle(self):
        self.assertEqual(self.compare(0, 0, False), "unchanged")
        self.assertEqual(self.events.events.get("unchangedCount", 0), 0)
        self.assertEqual(self.compare(1200, 18 * 3600 + 1200, False), "confirmed")
        self.assertEqual(self.compare(2400, 1200), "advanced")
        self.assertEqual(self.compare(3600, None), "unknown")

    def test_expired_comparison_cannot_penalize_vehicle(self):
        old = self.now - timedelta(hours=18)
        self.sync.snapshot.return_value.update(
            lastConfirmedAt=self.now.isoformat(), warningBaseline=old.isoformat(),
        )
        self.poll()
        self.assertEqual(self.events.events["warningState"], "pending")
        self.app.details.value.observedAt = (self.now + timedelta(minutes=31)).isoformat()
        self.app.details.value.warningLightsSourceAt = old.isoformat()
        self.poll(1860)
        self.assertEqual(self.events.events["warningState"], "unknown")
        self.assertEqual(self.events.events.get("unchangedCount", 0), 0)

    def test_pause_survives_restart_but_charge_end_still_runs(self):
        self.events.events.update(unchangedCount=2, charging=True)
        self.poll()
        self.sync.data = self.sync.save.call_args.kwargs
        self.events = RefreshEvents(self.sync)
        self.poll(120)
        self.assertEqual(self.events.events["details"]["reason"], "charge_end")
        self.assertEqual(self.events.events["unchangedCount"], 2)

    def test_recent_location_does_not_cancel_trip_details(self):
        self.app.location.age.return_value = 30
        self.poll()
        self.app.charge.value.soc -= 3
        self.poll(60)
        self.poll(360)
        self.app.location.request_early_refresh.assert_not_called()
        self.app.details.request_early_refresh.assert_called_once()
