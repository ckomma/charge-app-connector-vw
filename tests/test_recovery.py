import os
import time
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from vw_app_connector import (
    ActionPriority, AppState, BackgroundCache, BackgroundTransientBackoff,
    DetailData, LocationData, TransientEndpointState, TransientVolkswagenState,
    UsageLimiter, VehicleData, VolkswagenRateLimit, VolkswagenReader,
    current_charge_freshness,
)


class RecoveryTests(unittest.TestCase):
    def test_partial_read_and_bounded_schedule(self):
        reader = VolkswagenReader.__new__(VolkswagenReader)
        reader.read_climate_section = lambda v: setattr(v, "targetTemperatureC", 21)
        reader.read_departure_section = lambda v: setattr(v, "departureTimes", [{"enabled": True}])
        reader.read_report_section = Mock(side_effect=RuntimeError("report not found"))
        previous = None
        for hours in [1, 2, 4, 8, 12, 12]:
            value = AppState.annotate_details(reader._read_details(), previous)
            self.assertEqual(value.sectionErrors, {"report": "UI_PARSE"})
            self.assertEqual(value.targetTemperatureC, 21)
            self.assertTrue(value.departureTimes[0]["enabled"])
            self.assertIsNone(value.odometerKm)
            self.assertEqual(AppState.detail_interval(value, 43200), hours * 3600)
            previous = value
        reader.read_report_section = Mock()
        self.assertEqual(AppState.annotate_details(reader._read_details(), previous).partialReadCount, 0)

    def test_global_failures_never_look_like_partial_success(self):
        reader = VolkswagenReader.__new__(VolkswagenReader)
        reader.read_departure_section = Mock()
        reader.read_report_section = Mock()
        for error in [ActionPriority(), TransientVolkswagenState("LOGIN_REQUIRED", ""),
                      VolkswagenRateLimit("RATE_LIMIT", ""),
                      TransientEndpointState("APP_INTERACTION_REQUIRED", "")]:
            reader.read_climate_section = Mock(side_effect=error)
            with self.assertRaises(type(error)):
                reader._read_details()
        reader.read_departure_section.assert_not_called()

    def test_exponential_navigation_retry_is_local_and_resets(self):
        loader = Mock(side_effect=RuntimeError("tile not found"))
        cache = BackgroundCache("location", loader, lambda _: 14400, LocationData,
                                auto_refresh=False)
        with patch("time.monotonic", return_value=1000):
            for delay in [900, 1800, 3600, 7200, 7200]:
                cache.refresh()
                self.assertEqual(cache.next_attempt_monotonic, 1000 + delay)
            loader.side_effect = RuntimeError("other tile not found")
            cache.refresh()
            self.assertEqual(cache.navigation_failures, 1)
            loader.side_effect = None
            loader.return_value = LocationData()
            cache.refresh()
            self.assertEqual(cache.navigation_failures, 0)

    def test_login_recovers_both_caches_once_even_across_restart(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "backoff.json"
            state = AppState.__new__(AppState)
            guard = state.background_backoff = BackgroundTransientBackoff(path)
            state.details = BackgroundCache("details", Mock(), lambda _: 43200,
                                            DetailData, auto_refresh=False)
            state.location = BackgroundCache("location", Mock(), lambda _: 14400,
                                             LocationData, auto_refresh=False)
            guard.on_login_recovered = state.queue_login_recovery
            guard.record_failure("LOGIN_REQUIRED")
            for cache in [state.location, state.details]:
                cache.last_error_category = "BACKGROUND_BUDGET_PACED"
                cache.next_attempt_monotonic = time.monotonic() + 30000
            guard.confirm_overview()
            for cache in [state.location, state.details]:
                self.assertTrue(cache.early_refresh_requested)
                self.assertEqual(cache.next_attempt_monotonic, 0)
            guard.recovery_admitted("location")
            guard.confirm_overview()
            restored = BackgroundTransientBackoff(path)
            self.assertFalse(restored.recovery_pending("location"))
            self.assertTrue(restored.recovery_pending("details"))

    def test_recovery_keeps_budget_reserve_and_pacing(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ, {
            "USAGE_STATE_FILE": str(Path(directory) / "usage.json"),
            "BACKGROUND_DAILY_LIMIT": "50", "BACKGROUND_MIN_INTERVAL_SECONDS": "0",
        }):
            limiter = UsageLimiter()
            schedule = lambda: {"details": (3, 43200), "charge": (1, 300)}
            with patch.object(limiter, "seconds_until_midnight", return_value=36000):
                limiter.acquire_background(3, budget_name="details", schedule=schedule)
                def retry(reserve=2):
                    limiter.acquire_background(3, budget_name="details", schedule=schedule,
                                               after_login=True, reserve=lambda: reserve)
                with self.assertRaises(TransientEndpointState) as caught:
                    retry()
                self.assertEqual(caught.exception.reason, "BACKGROUND_BUDGET_PACED")
                limiter.state["backgroundLastByName"]["details"] -= 3600
                with self.assertRaises(TransientEndpointState) as caught:
                    retry(45)
                self.assertEqual(caught.exception.reason, "BACKGROUND_BUDGET_RESERVED")
                retry()
                self.assertEqual(limiter.snapshot()["backgroundUsed"], 6)

    def test_only_active_charging_ages_earlier(self):
        with patch.dict(os.environ, {"CHARGING_SOURCE_STALE_AFTER_MINUTES": "15"}):
            for status, age, expected in [("A", 25, False), ("B", 25, False),
                                          ("C", 14, False), ("C", 15, True)]:
                value = VehicleData(status=status, syncAgeMinutes=age)
                self.assertEqual(AppState.annotate_vehicle_source(value, None, 60).sourceStale,
                                 expected)
            observed = datetime.now().astimezone() - timedelta(minutes=22)
            value = VehicleData(status="C", sourceObservedAt=observed.isoformat(), sourceAgeMinutes=1)
            self.assertTrue(current_charge_freshness(value).sourceStale)
            self.assertFalse(value.sourceStale)
            self.assertEqual(value.sourceAgeMinutes, 1)

    def test_service_navigation_both_languages(self):
        for label, distance in [("Fahrzeugzustandsbericht", "Gesamtstrecke"),
                                ("Vehicle health report", "Total distance")]:
            reader = VolkswagenReader.__new__(VolkswagenReader)
            reader.launch = Mock()
            reader.detail_wait = 0
            reader.ui_update_timeout = 0
            reader.shell = Mock()
            overview = ET.fromstring(
                '<hierarchy><node text="Service Tab Help" bounds="[10,10][20,20]"/>'
                '<node content-desc="Service Tab" bounds="[10,80][20,100]"/></hierarchy>')
            reader.open_overview = Mock(return_value=overview)
            service = ET.fromstring(
                f'<hierarchy><node text="{label}" bounds="[20,30][60,50]"/></hierarchy>')
            reader.dump_ui_with_overlay_recovery = Mock(return_value=service)
            page = ET.fromstring(f'<hierarchy><node text="{distance}"/><node text="100 km"/></hierarchy>')
            reader.dump_ui = Mock(return_value=page)
            self.assertIs(reader.open_vehicle_report(), page)
            self.assertEqual([c.args for c in reader.shell.call_args_list], [
                ("input", "tap", "15", "90"), ("input", "tap", "40", "40")])
            reader.shell.reset_mock()
            reader.dump_ui_with_overlay_recovery.return_value = ET.Element("hierarchy")
            with self.assertRaises(TransientEndpointState) as caught:
                reader.open_vehicle_report()
            self.assertEqual(caught.exception.reason, "VEHICLE_REPORT_UNAVAILABLE")
            reader.shell.assert_called_once()

    def test_map_route_fallback_only_taps_localized_tab(self):
        for label in ("Karte Tab", "MAP TAB", "Navigation Tab"):
            reader = VolkswagenReader.__new__(VolkswagenReader)
            reader.launch = Mock()
            reader.shell = Mock()
            reader.detail_wait = 0
            reader.dismiss_app_notice = lambda root, _: root
            reader.dump_ui_with_overlay_recovery = Mock(return_value=ET.fromstring(
                '<hierarchy><node text="Map Tab Settings" bounds="[10,10][20,20]"/>'
                f'<node content-desc="{label}" bounds="[20,80][60,100]"/></hierarchy>'))
            reader.wait_for_car_locate_button = Mock(side_effect=[
                RuntimeError("no map"), TransientEndpointState("LOCATION_GPS_UNAVAILABLE", "")])
            with self.assertRaises(TransientEndpointState):
                reader._read_location()
            reader.shell.assert_called_once_with("input", "tap", "40", "90")
