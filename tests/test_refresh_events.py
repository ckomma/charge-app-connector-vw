import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

from vw_app_connector import (
    DetailData, RefreshEvents, TransientEndpointState, UsageLimiter,
    VehicleData, report_source_time,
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
        self.app.details.value.reportSyncAge = "Vor 18 h 9 min"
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
        self.app.details.value.reportSourceAt = (self.now - timedelta(hours=1)).isoformat()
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
