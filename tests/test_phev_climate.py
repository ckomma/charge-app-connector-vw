import threading
import unittest
import xml.etree.ElementTree as ET
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from vw_app_connector import (
    AppState,
    DetailData,
    RequestHandler,
    TransientEndpointState,
    VehicleData,
    VolkswagenReader,
)


def panel(settings, air, window, action="start"):
    def function(name, state, row):
        if isinstance(state, bool):
            return (
                f'<node resource-id="vw:id/{name}_toggle" clickable="true" '
                f'checked="{str(state).lower()}" bounds="[20,{row}][40,{row + 10}]"/>'
            )
        return (
            f'<node resource-id="vw:id/{name}_description" text="{state}" '
            f'bounds="[20,{row}][40,{row + 10}]"/>'
        )

    return ET.fromstring(
        f'<hierarchy><node resource-id="vw:id/window_heating_title" bounds="[0,20][20,30]"/>'
        f'{function("air_conditioning", air, 0)}{function("window_heating", window, 20)}'
        f'<node text="{settings}" bounds="[0,40][20,50]"/>'
        f'<node resource-id="vw:id/cta_{action}" clickable="true" bounds="[0,60][20,70]"/>'
        '</hierarchy>'
    )


def battery_settings(enabled, save_label=""):
    return ET.fromstring(
        '<hierarchy><node resource-id="ClimatisationWithoutExternalPowerEnabled" '
        f'checkable="true" checked="{str(enabled).lower()}" clickable="true" '
        'bounds="[20,0][40,10]"/>'
        + (
            f'<node resource-id="climatisationSettingsTrailing" text="{save_label}" '
            'clickable="true" bounds="[40,0][60,10]"/>'
            if save_label else ""
        )
        + '</hierarchy>'
    )


def reader_for(initial, *frames):
    reader = object.__new__(VolkswagenReader)
    reader.screen_session = nullcontext
    reader.launch = Mock()
    reader.ui_update_timeout = 0
    reader.detail_wait = 0
    reader.shell = Mock()
    reader.open_climate = Mock(return_value=initial)
    reader.dump_ui_with_overlay_recovery = Mock(side_effect=frames)
    return reader


class PhevClimateTests(unittest.TestCase):
    def test_manual_start_and_stop_use_observed_activity(self):
        for settings, active in (("Settings", "Active"), ("Einstellungen", "Aktiv")):
            with self.subTest(settings=settings):
                idle = panel(settings, True, False)
                selected = panel(settings, True, True)
                window_only = panel(settings, False, True)
                running = panel(settings, False, active, "stop")
                reader = reader_for(idle, selected, window_only, running)
                self.assertIs(reader.climate_function_active(selected, "window_heating"), False)
                self.assertTrue(reader.set_window_heating(True))
                self.assertEqual(reader.shell.call_args_list, [
                    call("input", "tap", "30", "25"),  # window toggle
                    call("input", "tap", "30", "5"),   # air conditioning toggle
                    call("input", "tap", "10", "65"),  # Start
                ])
                reader = reader_for(running, idle)
                self.assertFalse(reader.set_window_heating(False))
                reader.shell.assert_called_once_with("input", "tap", "10", "65")

    def test_combined_start_and_guarded_stop(self):
        idle = panel("Settings", True, False)
        selected = panel("Settings", True, True)
        both = panel("Settings", "Active · 15 min", "Activated", "stop")
        reader = reader_for(idle, selected, both)
        self.assertTrue(reader.set_window_heating(True, with_climatisation=True))
        self.assertEqual(reader.shell.call_args_list, [
            call("input", "tap", "30", "25"),
            call("input", "tap", "10", "65"),
        ])
        reader = reader_for(both)
        with self.assertRaises(TransientEndpointState) as error:
            reader.set_window_heating(False)
        self.assertEqual(error.exception.reason, "WINDOW_HEATING_REQUIRES_SHARED_STOP")
        reader.shell.assert_not_called()

    def test_window_heating_reopens_overview_once_for_readback(self):
        for settings, active, range_label, climate_label in (
            ("Settings", "Active", "Battery range 20 km", "Climate control. Off. Open details"),
            ("Einstellungen", "Aktiv", "Batteriereichweite 20 km",
             "Vorklimatisierung. Aus. Details öffnen"),
        ):
            for desired, combined in ((True, False), (True, True), (False, False)):
                with self.subTest(settings=settings, desired=desired, combined=combined):
                    description = "Climate control. On. Open details" if combined else climate_label
                    overview = ET.fromstring(
                        f'<hierarchy><node content-desc="{range_label}" bounds="[0,0][20,20]"/>'
                        f'<node content-desc="{description}" bounds="[10,60][30,80]"/></hierarchy>'
                    )
                    initial = (
                        panel(settings, combined, True) if desired
                        else panel(settings, False, active, "stop")
                    )
                    confirmed = (
                        panel(settings, active if combined else False, active, "stop")
                        if desired else panel(settings, True, False)
                    )
                    reader = reader_for(initial, overview, overview, confirmed)

                    with patch("time.sleep"):
                        self.assertIs(reader.set_window_heating(desired, combined), desired)

                    self.assertEqual(reader.shell.call_args_list, [
                        call("input", "tap", "10", "65"),  # Start or Stop
                        call("input", "tap", "20", "70"),  # climate tile
                    ])

    def test_overview_air_conditioning_status_alone_does_not_confirm_heating(self):
        overview = ET.fromstring(
            '<hierarchy><node content-desc="Battery range 20 km" bounds="[0,0][20,20]"/>'
            '<node content-desc="Climate control. On. Open details" '
            'bounds="[10,60][30,80]"/></hierarchy>'
        )
        initial = panel("Settings", True, True)
        reader = reader_for(initial, overview, overview)

        with patch("time.sleep"), patch("vw_app_connector.time.monotonic", side_effect=[0, 1, 46]):
            with self.assertRaises(TransientEndpointState) as error:
                reader.set_window_heating(True, with_climatisation=True)

        self.assertEqual(error.exception.reason, "WINDOW_HEATING_UNCONFIRMED")
        self.assertEqual(reader.shell.call_args_list, [
            call("input", "tap", "10", "65"),
            call("input", "tap", "20", "70"),
        ])

    def test_start_dialog_requires_explicit_battery_permission(self):
        for heading in (
            "Activate air conditioning using battery?",
            "Klimatisierung über Batterie aktivieren?",
        ):
            with self.subTest(heading=heading), patch("time.sleep"):
                prompt = ET.fromstring(
                    f'<hierarchy><node text="{heading}"/><node text="Activate" '
                    'clickable="true" bounds="[20,80][40,90]"/></hierarchy>'
                )
                reader = reader_for(panel("Settings", False, True), prompt)
                with self.assertRaises(TransientEndpointState) as error:
                    reader.set_window_heating(True)
                self.assertEqual(error.exception.reason, "CLIMATE_BATTERY_CONFIRMATION_REQUIRED")
                reader.shell.assert_called_once_with("input", "tap", "10", "65")

                overview = ET.fromstring(
                    '<hierarchy><node content-desc="Air conditioning. Off" '
                    'bounds="[0,0][20,10]"/></hierarchy>'
                )
                start = ET.fromstring(
                    '<hierarchy><node text="Start" bounds="[0,60][20,70]"/></hierarchy>'
                )
                reader = reader_for(None, start, prompt)
                reader.open_overview = Mock(return_value=overview)
                reader.with_retries = Mock()
                with self.assertRaises(TransientEndpointState) as error:
                    reader.set_climater(True)
                self.assertEqual(error.exception.reason, "CLIMATE_BATTERY_CONFIRMATION_REQUIRED")
                self.assertEqual(reader.shell.call_count, 2)
                reader.with_retries.assert_not_called()

    def test_battery_preference_is_saved_then_read_back(self):
        for settings, save in (("Settings", "Save"), ("Einstellungen", "Speichern")):
            for desired in (True, False):
                with self.subTest(settings=settings, desired=desired):
                    climate = panel(settings, True, False)
                    before = battery_settings(not desired)
                    after = battery_settings(desired)
                    dirty = battery_settings(desired, save)
                    reader = reader_for(climate, before, dirty, climate, after)
                    self.assertIs(reader.set_climatisation_from_battery(desired), desired)
                    self.assertEqual(reader.shell.call_args_list, [
                        call("input", "tap", "10", "45"),  # Settings
                        call("input", "tap", "30", "5"),   # preference switch
                        call("input", "tap", "50", "5"),   # Save
                        call("input", "tap", "10", "45"),  # reopen Settings
                    ])
                    reader = reader_for(climate, before, dirty, climate, before)
                    with self.assertRaises(TransientEndpointState) as error:
                        reader.set_climatisation_from_battery(desired)
                    self.assertEqual(error.exception.reason, "CLIMATE_BATTERY_SAVE_UNCONFIRMED")
                    reader = reader_for(climate, after)
                    self.assertIs(reader.set_climatisation_from_battery(desired), desired)
                    reader.shell.assert_called_once_with("input", "tap", "10", "45")

    def test_shared_stop_uses_dialog_when_overview_incorrectly_reports_off(self):
        for settings_label, climate_label, active in (
            ("Settings", "Climate control. Off. Open details", "Active"),
            ("Einstellungen", "Vorklimatisierung. Aus. Details öffnen", "Aktiv"),
        ):
            with self.subTest(settings=settings_label):
                overview = ET.fromstring(
                    '<hierarchy><node content-desc="Battery range 20 km" bounds="[0,20][20,40]"/>'
                    f'<node content-desc="{climate_label}" bounds="[0,0][20,10]"/></hierarchy>'
                )
                running = panel(settings_label, active, active, "stop")
                idle = panel(settings_label, True, False)
                reader = reader_for(None, overview, overview, idle)
                reader.open_overview = Mock(return_value=overview)
                reader.open_climate = VolkswagenReader.open_climate.__get__(reader)
                reader.dump_ui = Mock(return_value=running)
                observed_charge = VehicleData(climater=True, status="C")
                reader.with_retries = Mock(return_value=observed_charge)
                state = object.__new__(AppState)
                state.reader = reader
                state.charge = SimpleNamespace(set_value=Mock(return_value=observed_charge))
                state.action = state._action
                request = object.__new__(RequestHandler)
                request.state = state
                request.api_key = "test-key"
                request.headers = {"X-API-Key": "test-key"}
                request.path = "/action/climate/stop"
                request.send_json = Mock()

                with patch("time.sleep"):
                    request.do_POST()

                payload, status = request.send_json.call_args.args
                self.assertEqual(status, 200)
                self.assertIs(payload["climater"], False)
                self.assertEqual(payload["status"], "C")
                self.assertIs(payload["windowHeatingActive"], False)
                state.charge.set_value.assert_called_once_with(observed_charge)
                self.assertEqual(reader.shell.call_args_list, [
                    call("input", "tap", "10", "5"),   # open the climate dialog
                    call("input", "tap", "10", "65"),  # Stop
                    call("input", "tap", "10", "5"),   # reopen for readback
                ])

    def test_shared_stop_requires_heating_readback_when_it_was_observed(self):
        running = panel("Settings", "Active", "Active", "stop")
        for final_window in ("Active", "Auto"):
            with self.subTest(final_window=final_window):
                final = panel("Settings", True, final_window)
                reader = reader_for(running, final)
                reader.with_retries = Mock()
                with patch("vw_app_connector.time.monotonic", side_effect=[0, 46]):
                    with self.assertRaises(TransientEndpointState) as error:
                        reader.stop_climate()
                self.assertEqual(error.exception.reason, "CLIMATE_ACTION_UNCONFIRMED")
                reader.shell.assert_called_once_with("input", "tap", "10", "65")
                reader.with_retries.assert_not_called()

    def test_shared_stop_preserves_legacy_layout_and_already_idle_behavior(self):
        def legacy(label):
            return ET.fromstring(
                '<hierarchy><node resource-id="vw:id/design_bottom_sheet" '
                f'bounds="[0,0][40,80]"><node text="{label}" clickable="true" '
                'bounds="[0,60][20,70]"/></node></hierarchy>'
            )

        idle = legacy("Starten")
        for initial in (legacy("Stopp"), idle):
            with self.subTest(initial=initial[0][0].get("text")):
                reader = reader_for(initial, idle)
                reader.with_retries = Mock(return_value=VehicleData(climater=False))
                result, window = reader.stop_climate()
                self.assertIs(result.climater, False)
                self.assertIsNone(window)
                if initial is idle:
                    reader.shell.assert_not_called()
                else:
                    reader.shell.assert_called_once_with("input", "tap", "10", "65")

    def test_shared_stop_uses_compose_button_with_a_separate_label(self):
        def compose(label, enabled=True):
            return ET.fromstring(
                '<hierarchy><node resource-id="vw:id/design_bottom_sheet" bounds="[0,0][40,80]">'
                '<node resource-id="vw:id/cta_button_compose_view" bounds="[0,50][40,80]">'
                f'<node clickable="true" enabled="{str(enabled).lower()}" bounds="[0,60][40,80]">'
                f'<node text="{label}" clickable="false" bounds="[5,63][15,73]"/>'
                '</node></node></node></hierarchy>'
            )

        for stop_label in ("Stop", "Stopp"):
            with self.subTest(stop_label=stop_label):
                running = compose(stop_label)
                idle = compose("Start")
                reader = reader_for(running, idle)
                reader.with_retries = Mock(return_value=VehicleData(climater=True))

                result, window = reader.stop_climate()

                self.assertIs(result.climater, False)
                self.assertIsNone(window)
                reader.shell.assert_called_once_with("input", "tap", "20", "70")
                self.assertIsNone(reader.climate_command_control(compose(stop_label, False), start=False))

    def test_new_actions_patch_only_their_observed_state(self):
        state = object.__new__(AppState)
        state.reader = Mock()
        state.reader.set_window_heating.return_value = True
        state.reader.set_climatisation_from_battery.return_value = False
        state.details = SimpleNamespace(
            lock=threading.Lock(),
            value=DetailData(automaticWindowHeating=True),
            patch_value=lambda details: details,
        )
        window = "climate/window-heating"
        battery = "climate/option/climatisation-from-battery"
        self.assertTrue(state.supports_action(window))
        self.assertTrue(state.is_write_action(battery))
        result = state._action(window, {"value": ["true"], "withClimatisation": ["true"]})
        state.reader.set_window_heating.assert_called_once_with(True, True)
        self.assertIs(result.windowHeatingActive, True)
        self.assertIs(result.climatisationFromBattery, None)
        state.details.value = result
        result = state._action(battery, {"value": ["false"]})
        state.reader.set_climatisation_from_battery.assert_called_once_with(False)
        self.assertIs(result.climatisationFromBattery, False)
        self.assertIs(result.automaticWindowHeating, True)
        self.assertIs(result.windowHeatingActive, True)

    def test_details_distinguish_manual_heating_and_battery_permission(self):
        climate = panel("Einstellungen", False, "Aktiv", "stop")
        reader = reader_for(climate)
        reader.parse_target_temperature = Mock(return_value=20.0)
        reader.dump_ui = Mock(return_value=battery_settings(True))
        reader.open_vehicle_report = Mock(return_value=ET.Element("hierarchy"))
        reader.parse_vehicle_report = Mock()
        reader.collect_battery_health = Mock()
        reader.open_departure_times = Mock(return_value=ET.Element("hierarchy"))

        result = reader._read_details()

        self.assertIs(result.windowHeatingActive, True)
        self.assertIs(result.climatisationFromBattery, True)
        self.assertIsNone(result.automaticWindowHeating)
