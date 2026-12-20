#!/usr/bin/env python3
"""Read Volkswagen app vehicle data through ADB UI automation.

Modified from janphkre/charge-app-connector for the Volkswagen Android app.
"""

from __future__ import annotations

import hmac
import json
import logging
import math
import os
import queue
import random
import re
import subprocess
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, is_dataclass, replace
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Generic, TypeVar
from urllib.parse import parse_qs, urlparse
from urllib.request import urlopen

from mqtt_publisher import MqttPublisher


LOG = logging.getLogger("vw-app-connector")
T = TypeVar("T")


def charging_stale_minutes() -> int:
    return max(1, int(os.getenv("CHARGING_SOURCE_STALE_AFTER_MINUTES", "15")))


class ActionPriority(RuntimeError):
    pass


class UsageLimit(RuntimeError):
    pass


class VolkswagenRateLimit(UsageLimit):
    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class TransientBackgroundState(UsageLimit):
    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class TransientVolkswagenState(TransientBackgroundState):
    pass


class TransientTransportState(TransientBackgroundState):
    pass


class TransientEndpointState(UsageLimit):
    """Expected endpoint-local Volkswagen state that must not pause other caches."""

    def __init__(
        self, reason: str, message: str, retry_after_seconds: float | None = None
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.retry_after_seconds = retry_after_seconds


class CooldownProbeRejected(RuntimeError):
    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class ActionQuarantined(RuntimeError):
    def __init__(self, reason: str, app_version: str, verified_version: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.category = reason if reason in ("REST_MODE_PAUSED", "LOGIN_REQUIRED") else "APP_VERSION"
        self.app_version = app_version
        self.verified_version = verified_version


class IdempotencyConflict(RuntimeError):
    pass


class UsageLimiter:
    def __init__(self) -> None:
        self.path = Path(
            os.getenv(
                "USAGE_STATE_FILE", "/var/lib/vw-app-connector/usage.json"
            )
        )
        self.background_daily_limit = int(
            os.getenv("BACKGROUND_DAILY_LIMIT", "180")
        )
        self.action_daily_limit = int(os.getenv("ACTION_DAILY_LIMIT", "20"))
        self.background_min_interval = float(
            os.getenv("BACKGROUND_MIN_INTERVAL_SECONDS", "300")
        )
        self.action_min_interval = float(
            os.getenv("ACTION_MIN_INTERVAL_SECONDS", "60")
        )
        self.rate_limit_cooldown = float(
            os.getenv("RATE_LIMIT_COOLDOWN_SECONDS", "43200")
        )
        self.cooldown_probe_min_interval = float(
            os.getenv("COOLDOWN_PROBE_MIN_INTERVAL_SECONDS", "900")
        )
        self.lock = threading.Lock()
        self.state = self._load()

    @staticmethod
    def today() -> str:
        return datetime.now().astimezone().date().isoformat()

    def _empty(self) -> dict[str, object]:
        return {
            "day": self.today(),
            "backgroundUsed": 0,
            "actionsUsed": 0,
            "lastBackgroundAt": 0.0,
            "backgroundLastByName": {},
            "lastActionAt": 0.0,
            "cooldownUntil": 0.0,
            "cooldownReason": "",
            "lastCooldownProbeAt": 0.0,
        }

    def _load(self) -> dict[str, object]:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
            for key, default in self._empty().items():
                value.setdefault(key, default)
            if value.get("day") == self.today():
                return value
            fresh = self._empty()
            if float(value["cooldownUntil"]) > time.time():
                fresh["cooldownUntil"] = value["cooldownUntil"]
                fresh["cooldownReason"] = value["cooldownReason"]
                fresh["lastCooldownProbeAt"] = value["lastCooldownProbeAt"]
            return fresh
        except (
            FileNotFoundError,
            TypeError,
            ValueError,
            json.JSONDecodeError,
            OSError,
        ):
            pass
        return self._empty()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.state), encoding="utf-8")
        temporary.replace(self.path)

    def _rollover(self) -> None:
        if self.state.get("day") != self.today():
            previous = self.state
            self.state = self._empty()
            if float(previous.get("cooldownUntil", 0.0)) > time.time():
                self.state["cooldownUntil"] = previous["cooldownUntil"]
                self.state["cooldownReason"] = previous.get(
                    "cooldownReason", ""
                )
                self.state["lastCooldownProbeAt"] = previous.get(
                    "lastCooldownProbeAt", 0.0
                )

    def acquire_background(
        self,
        cost: int,
        yield_to: Callable[[], bool] | None = None,
        bypass_cooldown: bool = False,
        reserve: Callable[[], int] | None = None,
        budget_name: str = "",
        schedule: Callable[[], dict[str, tuple[int, float]]] | None = None,
        after_login: bool = False,
        event_refresh: bool = False,
    ) -> None:
        while True:
            with self.lock:
                self._rollover()
                now = time.time()
                cooldown = float(self.state["cooldownUntil"])
                used = int(self.state["backgroundUsed"])
                if now < cooldown and not bypass_cooldown:
                    raise UsageLimit(
                        f"Volkswagen rate-limit cooldown active for "
                        f"{round(cooldown - now)} seconds"
                    )
                if used + cost > self.background_daily_limit:
                    raise UsageLimit(
                        "Volkswagen background daily budget exhausted"
                    )
                if budget_name and schedule is not None:
                    intervals = schedule()
                    remaining = self.background_daily_limit - used
                    horizon = self.seconds_until_midnight(now)
                    demand = sum(
                        weight * horizon / max(1.0, interval)
                        for weight, interval in intervals.values()
                    )
                    # Stretch all schedules together under pressure. Do not
                    # reserve the entire day exclusively for charge reads.
                    factor = max(1.0, demand / max(1, remaining - 2))
                    last = float(self.state["backgroundLastByName"].get(budget_name, 0))
                    interval = intervals[budget_name][1]
                    # Pace recovery and event-triggered reads like a charge
                    # read, retaining their full cost, spacing and reserve.
                    if (after_login or event_refresh) and budget_name in ("location", "details"):
                        interval = min(interval, intervals["charge"][1])
                    wait = last + max(1.0, interval) * factor - now
                    if factor > 1 and last and wait > 0:
                        raise TransientEndpointState(
                            "BACKGROUND_BUDGET_PACED",
                            "Background refresh paced to share remaining daily budget",
                            retry_after_seconds=min(wait, horizon),
                        )
                if reserve is not None and (
                    used + cost + max(0, reserve()) > self.background_daily_limit
                ):
                    raise TransientEndpointState(
                        "BACKGROUND_BUDGET_RESERVED",
                        "Remaining background budget reserved for charge refreshes",
                    )
                wait = (
                    0.25
                    if yield_to is not None and yield_to()
                    else self.background_min_interval
                    - (now - float(self.state["lastBackgroundAt"]))
                )
                if wait <= 0:
                    self.state["backgroundUsed"] = used + cost
                    self.state["lastBackgroundAt"] = now
                    if budget_name:
                        self.state["backgroundLastByName"][budget_name] = now
                    self._save()
                    return
            time.sleep(min(wait, 5))

    @staticmethod
    def seconds_until_midnight(now: float) -> float:
        local = datetime.fromtimestamp(now).astimezone()
        midnight = datetime.combine(
            local.date() + timedelta(days=1), datetime.min.time()
        ).astimezone()
        return max(0.0, midnight.timestamp() - now)

    def acquire_action(self, cost: int = 1) -> None:
        self._acquire_slot(cost)

    def acquire_sync_slot(self) -> None:
        # VehicleSync owns the daily allowance. Keep the shared spacing and
        # cooldown even when all regular vehicle actions have been spent.
        self._acquire_slot(0)

    def _acquire_slot(self, cost: int) -> None:
        while True:
            with self.lock:
                self._rollover()
                now = time.time()
                cooldown = float(self.state["cooldownUntil"])
                used = int(self.state["actionsUsed"])
                if now < cooldown:
                    raise UsageLimit(
                        f"Volkswagen rate-limit cooldown active for "
                        f"{round(cooldown - now)} seconds"
                    )
                if cost and used + cost > self.action_daily_limit:
                    raise UsageLimit("Volkswagen action daily budget exhausted")
                wait = self.action_min_interval - (
                    now - float(self.state["lastActionAt"])
                )
                if wait <= 0:
                    if cost:
                        self.state["actionsUsed"] = used + cost
                    self.state["lastActionAt"] = now
                    self._save()
                    return
            time.sleep(min(wait, 2))

    def record_rate_limit(self, reason: str) -> None:
        with self.lock:
            self._rollover()
            self.state["cooldownUntil"] = time.time() + self.rate_limit_cooldown
            self.state["cooldownReason"] = reason
            self._save()

    def begin_cooldown_probe(self) -> float:
        with self.lock:
            self._rollover()
            now = time.time()
            cooldown = float(self.state["cooldownUntil"])
            if now >= cooldown:
                raise CooldownProbeRejected(
                    "NO_ACTIVE_COOLDOWN",
                    "No active Volkswagen rate-limit cooldown",
                )
            wait = self.cooldown_probe_min_interval - (
                now - float(self.state.get("lastCooldownProbeAt", 0.0))
            )
            if wait > 0:
                raise CooldownProbeRejected(
                    "PROBE_MIN_INTERVAL",
                    f"Cooldown probe available in {round(wait)} seconds",
                )
            self.state["lastCooldownProbeAt"] = now
            self._save()
            return cooldown

    def clear_rate_limit(self, expected_until: float) -> bool:
        with self.lock:
            self._rollover()
            if float(self.state["cooldownUntil"]) != expected_until:
                return False
            self.state["cooldownUntil"] = 0.0
            self.state["cooldownReason"] = ""
            self._save()
            return True

    def snapshot(self) -> dict[str, object]:
        with self.lock:
            self._rollover()
            now = time.time()
            cooldown_until = float(self.state["cooldownUntil"])
            cooldown_seconds = max(0, round(cooldown_until - now))
            probe_wait = max(
                0,
                round(
                    self.cooldown_probe_min_interval
                    - (now - float(self.state.get("lastCooldownProbeAt", 0.0)))
                ),
            )
            return {
                "backgroundUsed": int(self.state["backgroundUsed"]),
                "backgroundLimit": self.background_daily_limit,
                "actionsUsed": int(self.state["actionsUsed"]),
                "actionsLimit": self.action_daily_limit,
                "cooldownSeconds": cooldown_seconds,
                "cooldownReason": (
                    str(self.state.get("cooldownReason", ""))
                    if cooldown_seconds
                    else ""
                ),
                "cooldownUntil": (
                    datetime.fromtimestamp(cooldown_until)
                    .astimezone()
                    .isoformat(timespec="seconds")
                    if cooldown_seconds
                    else ""
                ),
                "cooldownProbeAvailableInSeconds": (
                    probe_wait if cooldown_seconds else 0
                ),
            }


@dataclass
class VehicleData:
    status: str = "A"
    soc: int | None = None
    range: int | None = None
    fuelRange: int | None = None
    remainingChargeMinutes: int | None = None
    chargeRateKmH: int | None = None
    chargePowerKw: float | None = None
    targetSoc: int | None = None
    chargingMode: str = ""
    climater: bool | None = None
    locked: bool | None = None
    syncAgeMinutes: int | None = None
    sourceAgeMinutes: int | None = None
    sourceObservedAt: str = ""
    sourceFreshnessKnown: bool = False
    sourceStale: bool = False
    consecutiveSourceStaleReads: int = 0
    lastFreshVehicleDataAt: str = ""
    vehicleEnergyProtectionLastSeenAt: str = ""
    observedAt: str = ""
    error: str = ""
    errorCategory: str = ""
    stale: bool = False
    lastSuccessfulAt: str = ""
    refreshDurationSeconds: float | None = None
    capabilities: dict[str, bool] | None = None
    refreshing: bool = False
    refreshRequested: bool = False
    refreshStartedAt: str = ""
    retryInSeconds: int = 0


@dataclass
class ChargingSettingsData:
    targetSoc: int | None = None
    maxChargingCurrentA: int | None = None
    batteryCare: bool | None = None
    reducedAc: bool | None = None
    autoReleaseAcConnector: bool | None = None


@dataclass
class ChargingLocationSettingsData:
    name: str = ""
    directSoc: int | None = None
    targetSoc: int | None = None
    reducedAc: bool | None = None
    autoUnlock: bool | None = None
    previousDirectSoc: int | None = None
    previousTargetSoc: int | None = None


@dataclass
class ChargingLocationsData:
    locations: list[str] | None = None


@dataclass
class LocationData:
    address: str = ""
    parkedDuration: str = ""
    latitude: float | None = None
    longitude: float | None = None
    observedAt: str = ""
    error: str = ""
    errorCategory: str = ""
    stale: bool = False
    lastSuccessfulAt: str = ""
    refreshDurationSeconds: float | None = None
    refreshing: bool = False
    refreshRequested: bool = False
    refreshStartedAt: str = ""
    retryInSeconds: int = 0


@dataclass
class DetailData:
    targetTemperatureC: float | None = None
    automaticWindowHeating: bool | None = None
    windowHeatingActive: bool | None = None
    climatisationFromBattery: bool | None = None
    climateZoneFrontLeft: bool | None = None
    climateZoneFrontRight: bool | None = None
    odometerKm: int | None = None
    batteryHealthPercent: float | None = None
    batteryHealthCalculatedOn: str = ""
    serviceDays: int | None = None
    serviceDistanceKm: int | None = None
    oilServiceDays: int | None = None
    oilServiceDistanceKm: int | None = None
    warningStatus: str = ""
    warnings: list[dict[str, str]] | None = None
    reportItems: list[dict[str, str]] | None = None
    reportSyncAge: str = ""
    reportSourceAt: str = ""
    warningLightsSourceAt: str = ""
    departureTimes: list[dict[str, object]] | None = None
    observedAt: str = ""
    error: str = ""
    errorCategory: str = ""
    stale: bool = False
    lastSuccessfulAt: str = ""
    refreshDurationSeconds: float | None = None
    capabilities: dict[str, bool] | None = None
    refreshing: bool = False
    refreshRequested: bool = False
    refreshStartedAt: str = ""
    retryInSeconds: int = 0
    sectionErrors: dict[str, str] | None = None
    partialReadCount: int = 0


@dataclass
class SoftwareData:
    available: bool | None = None
    installedVersion: str | None = None
    updateAvailable: bool | None = None
    updateStatus: str = "unknown"
    releaseNotesAvailable: bool | None = None
    observedAt: str = ""
    error: str = ""
    errorCategory: str = ""
    stale: bool = False
    lastSuccessfulAt: str = ""
    refreshDurationSeconds: float | None = None
    refreshing: bool = False
    refreshRequested: bool = False
    refreshStartedAt: str = ""
    retryInSeconds: int = 0


@dataclass
class TripData:
    tripEndedAtLocal: str = ""
    odometerKmAtObservation: int | None = None
    distanceKm: float | None = None
    averageSpeedKmh: float | None = None
    drivingMinutes: int | None = None
    electricConsumption: dict[str, object] | None = None
    fuelConsumption: dict[str, object] | None = None
    observedAt: str = ""
    error: str = ""
    errorCategory: str = ""
    stale: bool = False
    lastSuccessfulAt: str = ""
    refreshDurationSeconds: float | None = None
    refreshing: bool = False
    refreshRequested: bool = False
    refreshStartedAt: str = ""
    retryInSeconds: int = 0


@dataclass
class HealthData:
    status: str = "ok"
    restModePaused: bool = False
    restModeSince: str = ""
    restModeReason: str = ""
    statusReasons: tuple[str, ...] = ()
    dataWarnings: tuple[str, ...] = ()
    adbState: str = ""
    adbMode: str = ""
    adbTransport: str = ""
    adbWifiConfigured: bool = False
    adbLastConnectError: str = ""
    appVersion: str = ""
    verifiedAppVersion: str = ""
    appVersionVerified: bool = True
    loginRequired: bool = False
    actionAvailable: bool = True
    actionBlockedReason: str = ""
    phoneBatteryLevel: int | None = None
    phoneBatteryTemperatureC: float | None = None
    phoneBatteryStatus: str = ""
    phoneUsbPowered: bool | None = None
    phonePowered: bool | None = None
    phonePowerSource: str = ""
    chargeLastSuccessfulAt: str = ""
    chargeAgeSeconds: int | None = None
    chargeRefreshing: bool = False
    detailLastSuccessfulAt: str = ""
    detailAgeSeconds: int | None = None
    locationLastSuccessfulAt: str = ""
    locationAgeSeconds: int | None = None
    locationErrorCategory: str = ""
    vehicleSourceAgeMinutes: int | None = None
    vehicleSourceFreshnessKnown: bool = False
    vehicleSourceStale: bool = False
    vehicleConsecutiveSourceStaleReads: int = 0
    vehicleLastFreshDataAt: str = ""
    vehicleEnergyProtectionLastSeenAt: str = ""
    vehicleEnergyProtectionNoticeCount: int = 0
    backgroundBackoffSeconds: int = 0
    backgroundBackoffReason: str = ""
    backgroundBackoffUntil: str = ""
    backgroundBackoffFailureCount: int = 0
    usageBackgroundUsed: int = 0
    usageBackgroundLimit: int = 0
    vehicleSync: dict[str, object] | None = None
    usageActionsUsed: int = 0
    usageActionsLimit: int = 0
    usageCooldownSeconds: int = 0
    usageCooldownReason: str = ""
    usageCooldownUntil: str = ""
    usageCooldownProbeAvailableInSeconds: int = 0
    refreshActivity: dict[str, dict[str, object]] | None = None


class VolkswagenReader:
    CLIMATE_TILE_LABELS = ("Vorklimatisierung.", "Air conditioning.", "Climate control.")
    CLIMATE_SETTINGS_LABELS = ("Einstellungen", "Settings")
    BATTERY_CLIMATE_SWITCH = "ClimatisationWithoutExternalPowerEnabled"
    BATTERY_CLIMATE_SAVE = "climatisationSettingsTrailing"
    MAP_TAB_LABELS = ("Karte Tab", "Map Tab", "Navigation Tab")
    CAR_LOCATE_LABELS = (
        "Car Locate Button",
        "Find vehicle",
        "Fahrzeugstandort",
        "Vehicle location",
    )
    # This is the high-voltage charging preference. Keep it separate from the
    # overview's intelligent power-saving/energy-protection notice telemetry.
    BATTERY_CARE_LABELS = ("Batterieschutz", "Battery Care", "Battery care")
    REDUCED_AC_LABELS = (
        "Reduzierter AC-Ladestrom",
        "Reduced AC current",
        "Reduced AC charging current",
    )
    AUTO_RELEASE_AC_LABELS = (
        "Automatisch entriegeln",
        "Automatic unlock",
        "Auto unlock",
        "Automatically release AC connector",
    )
    SERVICE_TAB_LABELS = ("Service Tab", "Tab Service", "Service, Tab")
    VEHICLE_REPORT_LABELS = (
        "Fahrzeugzustandsbericht.",
        "Fahrzeugzustandsbericht",
        "Fahrzeugzustand.",
        "Fahrzeugzustand",
        "Vehicle health report.",
        "Vehicle health report",
        "Vehicle Health Report",
        "Vehicle health.",
        "Vehicle health",
        "Vehicle Health",
        "Vehicle status report.",
        "Vehicle status report",
    )
    DRIVING_DATA_LABELS = ("Fahrdaten", "Driving data")
    DRIVING_DATA_UNITS = {
        "kilowatt hours per 100 kilometres": "kwh/100km",
        "kilowattstunden pro 100 kilometer": "kwh/100km",
        "litres per 100 kilometres": "l/100km",
        "liter pro 100 kilometer": "l/100km",
        "miles per gallon": "mpg",
        "meilen pro gallone": "mpg",
        "miles per kilowatt hour": "mi/kwh",
        "meilen pro kilowattstunde": "mi/kwh",
        "kilometres per kilowatt hour": "km/kwh",
        "kilometer pro kilowattstunde": "km/kwh",
        "kilometres per litre": "km/l",
        "kilometer pro liter": "km/l",
    }
    DRIVING_DATA_DESCRIPTION = re.compile(
        r"\b(?:Last driven:\s*(?P<distance_en>\d[\d., ]*)\s*(?P<unit_en>kilometres|miles)"
        r"\s*[.,]?\s*Average consumption:|"
        r"Zuletzt\s+(?P<distance_de>\d[\d., ]*)\s*(?P<unit_de>Kilometer|Meilen)\s+gefahren"
        r"\s*[.,]?\s*Durchschnittlicher Verbrauch:)\s*"
        r"(?P<consumption>[-−]?\d+(?:[.,]\d+)?)\s+"
        r"(?P<unit>" + "|".join(map(re.escape, DRIVING_DATA_UNITS)) + r")\b",
        re.I,
    )
    DRIVING_DATA_SUBTITLE = re.compile(
        r"\b(\d[\d., ]*)\s*(km|mi)\s*[·•]\s*([-−]?\d+(?:[.,]\d+)?)\s*"
        r"(kwh\s*/\s*100\s*km|l\s*/\s*100\s*km|mpg|(?:km|mi)\s*/\s*(?:kwh|l))\b",
        re.I,
    )
    SINGLE_TRIP_LABEL = re.compile(r"\b(?:Letzte Einzelfahrt|Last single trip)\b", re.I)
    TRIP_CARD_END = re.compile(
        r"\b(?:Alle Einzelfahrten|All single trips|Letzte Langstrecke|"
        r"Last long-haul trip|Letzte Fahrt ab|Last trip (?:since|from)|"
        r"From (?:charging|refuelling)|Ab (?:Laden|Tanken)|"
        r"Letzte Einzelfahrt|Last single trip)\b", re.I
    )
    VEHICLE_REPORT_CONTENT_LABELS = (
        "Gesamtstrecke",
        "Total distance",
        "Odometer",
        "Kilometerstand",
        "Nächster Service",
        "NÃ¤chster Service",
        "NÃƒÂ¤chster Service",
        "Next service",
        "Nächster Ölwechsel",
        "Next oil service",
        "Keine Meldungen",
        "No issues found",
        "Synchronisiert:",
        "Synchronised:",
        "Synced:",
    )
    VEHICLE_REPORT_ITEM_LABELS = (
        r"Batteriezustand|Battery health",
        r"Gesamtstrecke|Gesamtkilometer|Total distance|Odometer",
        r"Nächster Service|NÃ¤chster Service|Next service",
        r"Nächster Ölwechsel|NÃ¤chster Ã–lwechsel|Next oil service",
        r"Fahrerassistenzsysteme|Driver assistance systems?",
        r"Elektrik|Elektrisches System|Electrical system",
        r"Bremsen|Brakes?",
        r"Motor(?: und Getriebe)?|Engine(?: and transmission)?",
        r"Reifen|Tyres?|Tires?",
        r"Beleuchtung|Lights?",
        r"Flüssigkeiten|Fluids?",
        r"Warnungen|Warnings?|Meldungen|Messages|Issues?",
    )
    DEPARTURE_WEEKDAYS = {
        "monday": "/cta_monday",
        "tuesday": "/cta_tuesday",
        "wednesday": "/cta_wednesday",
        "thursday": "/cta_thursday",
        "friday": "/cta_friday",
        "saturday": "/cta_saturday",
        "sunday": "/cta_sunday",
    }
    DEPARTURE_SAVE_LABELS = ("Speichern", "Save")
    DEPARTURE_SAVE_FAILURE_LABELS = (
        "Abfahrtszeit speichern fehlgeschlagen",
        "Error saving departure time",
    )
    CHARGING_MODES = {
        "immediate": ("Sofortladen", "Immediate charging"),
        "preferred-times": (
            "Laden zu bevorzugten Zeiten",
            "Zu bevorzugten Zeiten laden",
            "Charge at preferred times",
        ),
        "departure": (
            "Laden zur Abfahrtszeit",
            "Zur Abfahrtszeit laden",
            "Charge for departure time",
        ),
        "departure-climate": (
            "Laden & Klima zur Abfahrt",
            "Zur Abfahrtszeit laden und klimatisieren",
            "Charge/air condition for departure",
        ),
        "solar": ("Laden mit Solarstrom", "Charge using solar power"),
        "bidirectional": ("Bidirektionales Laden", "Bidirectional charging"),
        "discharge": ("Entladen", "Discharge"),
    }

    def __init__(self) -> None:
        self.usb_serial = required_env("ADB_SERIAL")
        self.adb_mode = os.getenv("ADB_MODE", "usb").casefold()
        if self.adb_mode not in ("usb", "wifi", "auto"):
            raise RuntimeError("ADB_MODE must be usb, wifi or auto")
        self.wifi_address = os.getenv("ADB_WIFI_ADDRESS", "").strip()
        if self.adb_mode == "wifi" and not self.wifi_address:
            raise RuntimeError("ADB_WIFI_ADDRESS is required for ADB_MODE=wifi")
        self.serial = self.usb_serial
        self.adb_transport = "usb"
        self.adb_last_connect_error = ""
        self.adb_connection_lock = threading.Lock()
        self.adb_recovery_lock = threading.Lock()
        self.package = os.getenv("APP_PACKAGE", "com.volkswagen.weconnect")
        self.maps_package = os.getenv("MAPS_PACKAGE", "com.google.android.apps.maps")
        self.start_wait = float(os.getenv("APP_START_WAIT_SECONDS", "8"))
        self.detail_wait = float(os.getenv("DETAIL_WAIT_SECONDS", "3"))
        self.ui_update_timeout = float(
            os.getenv("UI_UPDATE_TIMEOUT_SECONDS", "8")
        )
        self.spin = os.getenv("VW_SPIN", "")
        self.sleep_after_operation = (
            os.getenv("SLEEP_AFTER_OPERATION", "true").casefold() == "true"
        )
        self.diagnostics_dir = Path(
            os.getenv(
                "DIAGNOSTICS_DIR", "/var/lib/vw-app-connector/diagnostics"
            )
        )
        self.diagnostics_dir.mkdir(parents=True, exist_ok=True)
        self.operation_lock = threading.RLock()
        self.action_pending = threading.Event()
        self.context = threading.local()
        self.telemetry_lock = threading.Lock()
        self.energy_protection_last_seen_at = ""
        self.energy_protection_notice_count = 0

    @staticmethod
    def run_adb(*args: str, timeout: float = 20) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["adb", *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    @staticmethod
    def parse_adb_devices(output: str) -> list[str]:
        serials: list[str] = []
        for line in output.splitlines():
            line = line.strip()
            if not line or line.startswith("List of devices attached"):
                continue
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "device":
                serials.append(parts[0])
        return serials

    @staticmethod
    def redact_adb_error(message: str, *identifiers: str) -> str:
        """Remove device-specific identifiers from API-visible ADB errors."""
        redacted = message
        for identifier in identifiers:
            if identifier:
                redacted = redacted.replace(identifier, "<redacted>")
        redacted = re.sub(
            r"\bdevice\s+(['\"]?)[^\s'\"]+\1\s+not found\b",
            "device <redacted> not found",
            redacted,
            flags=re.IGNORECASE,
        )
        redacted = re.sub(
            r"\b(?:\d{1,3}\.){3}\d{1,3}:\d+\b",
            "<redacted>",
            redacted,
        )
        return redacted

    def resolve_usb_serial(self) -> str:
        if self.usb_serial.casefold() != "auto":
            return self.usb_serial

        result = self.run_adb("devices", "-l", timeout=5)
        if result.returncode:
            self.adb_last_connect_error = "ADB device discovery failed"
            raise RuntimeError(self.adb_last_connect_error)

        serials = [
            serial
            for serial in self.parse_adb_devices(result.stdout)
            if ":" not in serial
        ]
        if len(serials) == 1:
            self.adb_last_connect_error = ""
            return serials[0]
        if not serials:
            self.adb_last_connect_error = "No authorized USB ADB device found"
        else:
            self.adb_last_connect_error = "Multiple USB ADB devices found"
        raise RuntimeError(self.adb_last_connect_error)

    @classmethod
    def adb_state(cls, serial: str) -> str:
        result = cls.run_adb("-s", serial, "get-state", timeout=5)
        return result.stdout.strip() if result.returncode == 0 else ""

    def connect_wifi(self) -> bool:
        if not self.wifi_address:
            return False
        result = self.run_adb("connect", self.wifi_address, timeout=10)
        message = (result.stdout or result.stderr).strip()
        if result.returncode == 0 and self.adb_state(self.wifi_address) == "device":
            self.adb_last_connect_error = ""
            return True
        self.adb_last_connect_error = self.redact_adb_error(
            message or "ADB Wi-Fi connection failed",
            self.wifi_address,
        )
        return False

    def select_serial(self) -> str:
        with self.adb_connection_lock:
            if self.adb_mode in ("usb", "auto"):
                try:
                    usb_serial = self.resolve_usb_serial()
                except RuntimeError:
                    if self.adb_mode == "usb":
                        self.serial = self.usb_serial
                        self.adb_transport = "usb"
                        raise
                else:
                    if self.adb_state(usb_serial) == "device":
                        self.serial = usb_serial
                        self.adb_transport = "usb"
                        self.adb_last_connect_error = ""
                        return self.serial
                    if self.adb_mode == "usb":
                        self.serial = usb_serial
                        self.adb_transport = "usb"
                        return self.serial

            if self.adb_mode in ("wifi", "auto") and self.wifi_address:
                if self.adb_state(self.wifi_address) == "device" or self.connect_wifi():
                    self.serial = self.wifi_address
                    self.adb_transport = "wifi"
                    self.adb_last_connect_error = ""
                    return self.serial

            if self.adb_mode == "auto":
                self.serial = self.usb_serial
                self.adb_transport = "unavailable"
                raise RuntimeError(
                    "Neither USB nor configured ADB Wi-Fi connection is available"
                )
            self.serial = self.wifi_address
            self.adb_transport = "wifi"
            raise RuntimeError(
                self.adb_last_connect_error or "ADB Wi-Fi connection is unavailable"
            )

    @staticmethod
    def recoverable_adb_error(message: str) -> bool:
        normalized = message.casefold()
        if "device" in normalized and "not found" in normalized:
            return True
        return any(
            marker in normalized
            for marker in (
                "device offline",
                "device unauthorized",
                "no devices/emulators found",
                "no authorized usb adb device found",
                "neither usb nor configured adb wi-fi connection is available",
                "adb wi-fi connection is unavailable",
                "cannot connect",
                "connection refused",
                "connection reset",
                "transport error",
            )
        )

    def adb_transport_ready(self) -> bool:
        try:
            serial = self.select_serial()
            return self.adb_state(serial) == "device"
        except subprocess.TimeoutExpired:
            self.adb_last_connect_error = "ADB transport probe timed out"
            return False
        except RuntimeError:
            return False

    def require_background_adb_transport(self) -> None:
        """Reject background work before budget use when ADB is unavailable."""
        if self.adb_transport_ready():
            return
        self.recover_adb_transport()
        if self.adb_transport_ready():
            return
        raise TransientTransportState(
            "ADB_UNAVAILABLE",
            "ADB transport unavailable before Volkswagen app access",
        )

    def recover_adb_transport(self) -> None:
        """Try one bounded reconnect, then restart the local ADB server."""
        with self.adb_recovery_lock:
            if self.adb_transport_ready():
                return
            LOG.warning("ADB transport unavailable; attempting bounded recovery")
            self.run_adb("reconnect", "offline", timeout=10)
            if self.adb_transport_ready():
                return
            self.run_adb("kill-server", timeout=10)
            self.run_adb("start-server", timeout=10)

    def run_selected_adb(
        self, *args: str, timeout: float, text: bool
    ) -> subprocess.CompletedProcess:
        for attempt in range(2):
            try:
                serial = self.select_serial()
                result = subprocess.run(
                    ["adb", "-s", serial, *args],
                    check=False,
                    capture_output=True,
                    text=text,
                    timeout=timeout,
                )
            except subprocess.TimeoutExpired as exc:
                message = self.redact_adb_error(
                    str(exc),
                    self.serial,
                    self.usb_serial,
                    self.wifi_address,
                )
                raise TimeoutError(message) from None
            except RuntimeError as exc:
                if attempt == 0 and self.recoverable_adb_error(str(exc)):
                    self.recover_adb_transport()
                    continue
                raise

            raw_message = result.stderr or result.stdout
            message = (
                raw_message
                if isinstance(raw_message, str)
                else raw_message.decode(errors="replace")
            ).strip()
            if result.returncode == 0:
                return result
            if attempt == 0 and self.recoverable_adb_error(message):
                self.recover_adb_transport()
                continue
            redacted = self.redact_adb_error(
                message,
                serial,
                self.usb_serial,
                self.wifi_address,
            )
            raise RuntimeError(f"ADB failed ({result.returncode}): {redacted}")
        raise AssertionError("bounded ADB retry exhausted")

    def adb(self, *args: str, timeout: float = 20) -> str:
        result = self.run_selected_adb(*args, timeout=timeout, text=True)
        assert isinstance(result.stdout, str)
        return result.stdout

    def shell(self, *args: str, timeout: float = 20) -> str:
        return self.adb("shell", *args, timeout=timeout)

    def adb_bytes(self, *args: str, timeout: float = 20) -> bytes:
        result = self.run_selected_adb(*args, timeout=timeout, text=False)
        assert isinstance(result.stdout, bytes)
        return result.stdout

    @staticmethod
    def ui_dump_paths(remote_name: str) -> tuple[str, str]:
        return f"/sdcard/{remote_name}", f"/storage/emulated/0/{remote_name}"

    def read_ui_dump(self, remote_name: str, timeout: float = 10) -> str:
        primary_path, fallback_path = self.ui_dump_paths(remote_name)
        try:
            return self.shell("cat", primary_path, timeout=timeout)
        except RuntimeError:
            return self.shell("cat", fallback_path, timeout=timeout)

    login_guard: BackgroundTransientBackoff | None = None

    def check_login_screen(self, root: ET.Element) -> None:
        # Match the complete welcome screen, never a single sign-in link.
        labels = {
            " ".join(node.get(key, "").casefold().split()).rstrip(".!")
            for node in root.iter() if node.get("package") == self.package
            for key in ("text", "content-desc")
        }
        if not (
            {"willkommen bei volkswagen", "anmelden", "registrieren"} <= labels
            or ("welcome to volkswagen" in labels
                and labels.intersection({"log in", "sign in", "login"})
                and labels.intersection({"register", "sign up", "create account"}))
        ):
            return
        if self.login_guard is not None:
            self.login_guard.record_failure_unless_active("LOGIN_REQUIRED")
        raise TransientVolkswagenState(
            "LOGIN_REQUIRED", "Sign in to the Volkswagen app on the connector phone"
        )

    def dump_ui(self, remote_name: str, compressed: bool = False) -> ET.Element:
        remote_path, _ = self.ui_dump_paths(remote_name)
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                args = ["uiautomator", "dump"]
                if compressed:
                    args.append("--compressed")
                args.append(remote_path)
                self.shell(*args, timeout=30)
                root = ET.fromstring(self.read_ui_dump(remote_name, timeout=10))
            except (RuntimeError, ET.ParseError) as exc:
                last_error = exc
                if attempt == 0:
                    time.sleep(1)
            else:
                self.check_login_screen(root)
                self.raise_for_feedback_prompt(root)
                return root
        assert last_error is not None
        raise last_error

    def raise_for_feedback_prompt(self, root: ET.Element) -> None:
        titles = (
            "how do you like the volkswagen app?",
            "wie gefällt ihnen die volkswagen app?",
        )
        has_title = any(value.casefold().startswith(titles) for value in self.strings(root))
        resource_ids = {node.get("resource-id") for node in root.iter()}
        buttons = {
            f"{self.package}:id/cta_thumb_{direction}" for direction in ("up", "down")
        }
        if has_title or buttons.issubset(resource_ids):
            raise TransientEndpointState(
                "APP_INTERACTION_REQUIRED",
                "Dismiss the Volkswagen feedback prompt on the connector phone",
            )

    @classmethod
    def is_proximity_overlay(cls, root: ET.Element) -> bool:
        text = "\n".join(cls.strings(root)).casefold()
        return any(
            phrase in text
            for phrase in (
                "den kopfhörerbereich nicht abdecken",
                "don't cover the earphone area",
                "do not cover the earphone area",
                "don't cover the top of the screen",
            )
        )

    def dump_ui_with_overlay_recovery(self, remote_name: str) -> ET.Element:
        root = self.dump_ui(remote_name)
        if self.is_proximity_overlay(root) or not self.strings(root):
            self.shell("input", "keyevent", "KEYCODE_VOLUME_UP")
            time.sleep(2)
            root = self.dump_ui(remote_name)
        return root

    def dump_ui_with_compose_fallback(self, remote_name: str) -> ET.Element:
        root = self.dump_ui_with_overlay_recovery(remote_name)
        if self.has_app_resource_nodes(root) or not self.app_in_foreground():
            return root
        compressed = self.dump_ui(remote_name, compressed=True)
        return compressed if self.has_app_resource_nodes(compressed) else root

    def has_app_resource_nodes(self, root: ET.Element) -> bool:
        return any(
            self.package in node.attrib.get("resource-id", "")
            for node in root.iter()
        )

    def save_diagnostics(self, category: str, error: Exception) -> None:
        stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
        stem = self.diagnostics_dir / f"{stamp}-{category.casefold()}"
        try:
            self.shell("uiautomator", "dump", "/sdcard/vw-error.xml", timeout=30)
            xml = self.read_ui_dump("vw-error.xml", timeout=10)
            stem.with_suffix(".xml").write_text(xml, encoding="utf-8")
            stem.with_suffix(".png").write_bytes(
                self.adb_bytes("exec-out", "screencap", "-p", timeout=20)
            )
            stem.with_suffix(".txt").write_text(
                f"{type(error).__name__}: {error}\n", encoding="utf-8"
            )
            files = sorted(self.diagnostics_dir.glob("*"), key=lambda p: p.stat().st_mtime)
            for old in files[:-60]:
                old.unlink(missing_ok=True)
        except Exception:
            LOG.exception("Could not save diagnostics")

    def open_overview(
        self, required_prefixes: tuple[str, ...] = ()
    ) -> ET.Element:
        for navigation_attempt in range(2):
            deadline = time.monotonic() + self.ui_update_timeout
            saw_overview = False
            nudged_overview = False
            while True:
                overview = self.dump_ui_with_compose_fallback("vw-overview.xml")
                overview = self.dismiss_overview_notice(
                    overview, "vw-overview-notice-dismissed.xml"
                )
                if not self.app_in_foreground():
                    if time.monotonic() >= deadline:
                        break
                    self.close_system_overlays()
                    if not self.app_in_foreground():
                        self.launch()
                    time.sleep(1)
                    continue
                self.raise_for_rate_limit_state(overview)
                self.raise_for_lockout_state(overview)
                try:
                    self.range_tile_center(overview)
                    if self.login_guard is not None:
                        self.login_guard.confirm_overview()
                    saw_overview = True
                    if not required_prefixes:
                        return overview
                except RuntimeError:
                    pass
                if required_prefixes:
                    try:
                        self.described_node_center_any(overview, required_prefixes)
                        return overview
                    except RuntimeError:
                        pass
                if time.monotonic() >= deadline:
                    self.raise_for_overview_interaction(overview)
                    break
                if saw_overview and required_prefixes and not nudged_overview:
                    width, height = self.viewport_size(overview)
                    # Volkswagen occasionally shows a non-semantic promotional
                    # banner over the overview menu. A single bounds-derived
                    # content nudge gives that transient layer time to clear
                    # without depending on a fixed close-button coordinate.
                    self.shell(
                        "input",
                        "swipe",
                        str(width // 2),
                        str(round(height * 0.78)),
                        str(width // 2),
                        str(round(height * 0.48)),
                        "300",
                    )
                    nudged_overview = True
                    time.sleep(1)
                else:
                    time.sleep(0.5)
            if navigation_attempt == 0:
                self.shell("input", "keyevent", "KEYCODE_BACK")
                time.sleep(2)
        raise RuntimeError("Volkswagen overview not found")

    @classmethod
    def raise_for_overview_interaction(cls, root: ET.Element) -> None:
        """Classify a failed overview read without choosing a privacy preference.

        Recommendation cards can coexist with usable vehicle tiles. Only call
        this after the requested tile remained unavailable through the normal
        readiness wait and bounded scroll, never merely because a card exists.
        Button labels alone are not enough to identify a data-consent prompt.
        """
        labels = {
            " ".join(value.casefold().split()).rstrip(".!:")
            for value in cls.strings(root)
        }
        text = "\n".join(labels)
        accepts = labels.intersection(
            ("accept", "agree", "i agree", "allow", "akzeptieren",
             "zustimmen", "ich stimme zu", "erlauben")
        )
        rejects = labels.intersection(
            ("reject", "decline", "i decline", "do not agree", "ablehnen",
             "nicht zustimmen", "ich lehne ab")
        )
        data_consent = any(
            phrase in text
            for phrase in (
                "your consent", "data usage", "use your data", "driving data",
                "usage data", "data processing", "with your data",
                "einwilligung", "datennutzung", "fahrdaten", "nutzungsdaten",
                "datenverarbeitung", "mit deinen daten", "mit ihren daten",
            )
        )
        if accepts and rejects and data_consent:
            raise TransientEndpointState(
                "APP_INTERACTION_REQUIRED",
                "Volkswagen overview is unavailable while a data-consent prompt "
                "is visible. Open the Volkswagen app on the connector phone, "
                "review the prompt and choose your preference manually.",
            )

    def dismiss_overview_notice(
        self, root: ET.Element, remote_name: str
    ) -> ET.Element:
        text = "\n".join(self.strings(root)).casefold()
        optimized_energy_notice = any(
            value in text
            for value in (
                "activate optimised battery use",
                "activate optimized battery use",
                "optimierte batterienutzung aktivieren",
                "aktivieren sie optimierte batterienutzung",
            )
        )
        if optimized_energy_notice:
            self.record_energy_protection_notice()
            try:
                x, y = self.described_node_center_any(
                    root, ("Nicht jetzt", "Not now")
                )
            except RuntimeError:
                pass
            else:
                self.shell("input", "tap", str(x), str(y))
                time.sleep(1)
            raise TransientVolkswagenState(
                "VEHICLE_ENERGY_UNAVAILABLE",
                "Volkswagen app reports insufficient vehicle energy for app operation",
            )
        german_notice = "intelligentes stromsparen" in text or (
            "stromsparen" in text and "batterie" in text and "schon" in text
        )
        english_notice = "intelligent power saving" in text or (
            "power saving" in text and "battery" in text and "protect" in text
        )
        if not german_notice and not english_notice:
            return root
        self.record_energy_protection_notice()
        try:
            x, y = self.described_node_center_any(
                root, ("Alles klar", "Got it", "Understood", "OK", "Okay")
            )
        except RuntimeError:
            return root
        self.shell("input", "tap", str(x), str(y))
        time.sleep(1)
        return self.dump_ui_with_compose_fallback(remote_name)

    def record_energy_protection_notice(self) -> None:
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        with self.telemetry_lock:
            self.energy_protection_last_seen_at = now
            self.energy_protection_notice_count += 1

    def energy_protection_telemetry(self) -> tuple[str, int]:
        with self.telemetry_lock:
            return (
                self.energy_protection_last_seen_at,
                self.energy_protection_notice_count,
            )

    @staticmethod
    def strings(root: ET.Element) -> list[str]:
        values: list[str] = []
        for node in root.iter():
            for key in ("text", "content-desc"):
                value = node.attrib.get(key, "").strip()
                if value and value not in values:
                    values.append(value)
        return values

    @classmethod
    def raise_for_rate_limit_state(cls, root: ET.Element) -> None:
        text = "\n".join(cls.strings(root)).casefold()
        if "request limit reached" in text or "anfragelimit erreicht" in text:
            raise VolkswagenRateLimit(
                "REQUEST_LIMIT_REACHED",
                "Volkswagen app reports request limit reached",
            )
        if "too many requests" in text or "zu viele anfragen" in text:
            raise VolkswagenRateLimit(
                "TOO_MANY_REQUESTS",
                "Volkswagen app reports too many requests",
            )

    @classmethod
    def raise_for_lockout_state(cls, root: ET.Element) -> None:
        text = "\n".join(cls.strings(root)).casefold()
        # Volkswagen 4.6.4 presents a data-saving recovery screen while vehicle
        # data is loading. Identify the recovery wording and mode together;
        # a settings entry or an unrelated loading indicator is not a lockout.
        data_saving = "datensparmodus" in text or "data saving mode" in text
        data_loading = any(
            phrase in text
            for phrase in (
                "ihre daten werden geladen",
                "your data is loading",
                "ladedaten werden jetzt aktualisiert",
                "charging data is now being updated",
                "vehicle information, such as charging data, is now being updated",
            )
        )
        if data_saving and data_loading:
            raise TransientVolkswagenState(
                "APP_DATA_UPDATING",
                "Volkswagen app is updating vehicle data after data saving mode",
            )
        if any(
            value in text
            for value in (
                "vehicle is offline",
                "vehicle is in offline mode",
                "fahrzeug ist offline",
                "fahrzeug ist im offline-modus",
                "fahrzeug befindet sich im offline-modus",
            )
        ):
            raise TransientVolkswagenState(
                "VEHICLE_OFFLINE",
                "Volkswagen app reports that the vehicle is offline",
            )
        if any(
            value in text
            for value in (
                "another user is logged into the vehicle",
                "another user is currently logged into the vehicle",
                "ein anderer benutzer ist im fahrzeug angemeldet",
                "eine andere person ist im fahrzeug angemeldet",
                "anderer nutzer im fahrzeug angemeldet",
            )
        ):
            raise TransientVolkswagenState(
                "VEHICLE_USER_CONFLICT",
                "Volkswagen app reports another active vehicle user",
            )
        if any(
            value in text
            for value in (
                "data no longer up-to-date",
                "daten nicht mehr aktuell",
                "daten sind nicht mehr aktuell",
            )
        ):
            raise TransientVolkswagenState(
                "APP_DATA_STALE",
                "Volkswagen app reports data no longer up-to-date",
            )
        if any(
            value in text
            for value in (
                "currently unavailable. please try again later.",
                "derzeit nicht verfügbar. bitte versuche es später erneut.",
                "derzeit nicht verfügbar. bitte versuchen sie es später erneut.",
            )
        ):
            raise TransientVolkswagenState(
                "APP_UNAVAILABLE",
                "Volkswagen app reports data currently unavailable",
            )

    @classmethod
    def raise_for_location_state(cls, root: ET.Element) -> None:
        text = "\n".join(cls.strings(root)).casefold()
        if any(
            value in text
            for value in (
                "maps unavailable",
                "maps is unavailable",
                "map unavailable",
                "karten nicht verfügbar",
                "karte nicht verfügbar",
            )
        ):
            raise TransientEndpointState(
                "LOCATION_MAPS_UNAVAILABLE",
                "Volkswagen app reports maps unavailable",
            )
        if any(
            value in text
            for value in (
                "gps unavailable",
                "gps is unavailable",
                "gps nicht verfügbar",
                "location unavailable",
                "standort nicht verfügbar",
            )
        ):
            raise TransientEndpointState(
                "LOCATION_GPS_UNAVAILABLE",
                "Volkswagen app reports GPS unavailable",
            )

    @staticmethod
    def node_bounds(node: ET.Element) -> tuple[int, int, int, int] | None:
        match = re.fullmatch(
            r"\[(\d+),(\d+)]\[(\d+),(\d+)]", node.attrib.get("bounds", "")
        )
        if not match:
            return None
        return tuple(map(int, match.groups()))

    @classmethod
    def node_center(cls, node: ET.Element) -> tuple[int, int] | None:
        bounds = cls.node_bounds(node)
        if not bounds:
            return None
        left, top, right, bottom = bounds
        return ((left + right) // 2, (top + bottom) // 2)

    @classmethod
    def described_node_center(cls, root: ET.Element, prefix: str) -> tuple[int, int]:
        return cls.described_node_center_any(root, (prefix,))

    @classmethod
    def described_node_center_any(
        cls, root: ET.Element, prefixes: tuple[str, ...]
    ) -> tuple[int, int]:
        for node in root.iter():
            description = node.attrib.get("content-desc", "")
            text = node.attrib.get("text", "")
            if not any(
                cls.text_matches_label(description, prefix)
                or cls.text_matches_label(text, prefix)
                for prefix in prefixes
            ):
                continue
            center = cls.node_center(node)
            if center:
                return center
        raise RuntimeError(
            f"Volkswagen UI element not found: {' / '.join(prefixes)}"
        )

    @staticmethod
    def text_matches_label(value: str, label: str) -> bool:
        lowered = value.casefold()
        wanted = label.casefold()
        if wanted in lowered:
            return True
        return wanted.rstrip(".:") in lowered

    @classmethod
    def resource_nodes(cls, root: ET.Element, suffix: str) -> list[ET.Element]:
        return [
            node
            for node in root.iter()
            if node.attrib.get("resource-id", "").endswith(suffix)
            and cls.node_center(node) is not None
        ]

    @classmethod
    def resource_node_center(cls, root: ET.Element, suffix: str) -> tuple[int, int]:
        nodes = cls.resource_nodes(root, suffix)
        if not nodes:
            raise RuntimeError(f"Volkswagen UI resource not found: {suffix}")
        center = cls.node_center(nodes[0])
        assert center is not None
        return center

    @classmethod
    def range_tile_center(cls, root: ET.Element) -> tuple[int, int]:
        candidates: list[tuple[int, int, int]] = []
        for node in root.iter():
            text = " ".join(
                value
                for key in ("text", "content-desc")
                if (value := node.attrib.get(key, "").strip())
            )
            if not re.search(
                r"Batteriereichweite|Battery range|Electric range",
                text,
                re.IGNORECASE,
            ):
                continue
            if not re.search(
                r"\b\d+\s*(?:Kilometer|kilometres?|km)\b",
                text,
                re.IGNORECASE,
            ):
                continue
            center = cls.node_center(node)
            bounds = cls.node_bounds(node)
            if center and bounds:
                left, top, right, bottom = bounds
                candidates.append(((right - left) * (bottom - top), *center))
        if candidates:
            _area, x, y = max(candidates)
            return (x, y)
        raise RuntimeError(
            "Volkswagen UI element not found: "
            "Batteriereichweite / Battery range / Electric range"
        )

    @classmethod
    def map_view_center(cls, root: ET.Element) -> tuple[int, int]:
        for node in root.iter():
            if node.attrib.get("class") == "android.view.TextureView":
                center = cls.node_center(node)
                if center:
                    return center
        for node in root.iter():
            if node.attrib.get("resource-id", "").endswith("catNavMapFragment"):
                center = cls.node_center(node)
                if center:
                    return center
        # VW 4.2 dumps can omit both semantic map nodes. The centered map
        # fills the visible viewport, so its center anchors marker selection
        # better than the legacy fixed phone coordinates.
        try:
            width, height = cls.viewport_size(root)
        except RuntimeError:
            return (540, 786)
        return (width // 2, height // 2)

    @classmethod
    def vehicle_marker_label_center(cls, root: ET.Element) -> tuple[int, int]:
        x, y = cls.map_view_center(root)
        _width, height = cls.viewport_size(root)
        # Google Maps renders the vehicle label in the map canvas, so Android
        # exposes neither semantic text nor bounds for it. Car Locate centers
        # the marker pin; its tappable label sits just above that pin.
        return (x, y - max(40, round(height * 0.075)))

    @classmethod
    def vehicle_marker_center(cls, root: ET.Element) -> tuple[int, int] | None:
        """Return the explicit, anonymous Google Maps vehicle marker if exposed.

        Recent Volkswagen app versions expose the centered vehicle marker as a
        small clickable view without a label.  Prefer that actual hit target to
        a calculated coordinate.  A single marker-sized candidate is trusted
        directly because Car Locate / Find vehicle has just centered the map on
        the vehicle; the dump may lack the map view geometry needed for a
        reliable calculated pin position.  With several candidates (nearby POI
        markers) only the one close to the calculated pin position is trusted.
        """
        candidates: list[tuple[int, int]] = []
        for node in root.iter():
            if node.attrib.get("class") != "android.view.View":
                continue
            if node.attrib.get("clickable") != "true":
                continue
            if any(node.attrib.get(key, "").strip() for key in ("text", "content-desc", "resource-id")):
                continue
            bounds = cls.node_bounds(node)
            center = cls.node_center(node)
            if not bounds or not center:
                continue
            left, top, right, bottom = bounds
            width, height = right - left, bottom - top
            if not (20 <= width <= 100 and 20 <= height <= 120):
                continue
            candidates.append(center)
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]
        expected_x, expected_y = cls.vehicle_marker_label_center(root)
        distance, center = min(
            (abs(x - expected_x) + abs(y - expected_y), (x, y))
            for x, y in candidates
        )
        return center if distance <= 180 else None

    @classmethod
    def vehicle_marker_tap_centers(
        cls, root: ET.Element
    ) -> tuple[tuple[int, int], ...]:
        # App and Maps versions differ: some expose a tappable label above the
        # centered pin, while others expose only the pin itself in the canvas.
        # Prefer the live hit target when the map provides one, then preserve
        # the label and pin-coordinate fallbacks for older app versions.
        centers: list[tuple[int, int]] = []
        marker = cls.vehicle_marker_center(root)
        if marker:
            centers.append(marker)
        for center in (cls.vehicle_marker_label_center(root), cls.map_view_center(root)):
            if center not in centers:
                centers.append(center)
        return tuple(centers)

    @classmethod
    def vehicle_marker_is_selected(cls, root: ET.Element, vehicle_name: str) -> bool:
        values = cls.strings(root)
        if vehicle_name and any(
            vehicle_name.casefold() in value.casefold() for value in values
        ):
            return True
        # The map bottom sheet can name the vehicle differently from the
        # overview greeting.  A parked-duration line identifies the vehicle
        # details sheet; nearby POI cards never show one.
        return any(
            re.search(
                r"(?:Geparkt seit|Parkt seit|Parked since|Parked for)\b",
                value,
                re.IGNORECASE,
            )
            for value in values
        )

    @classmethod
    def parse_vehicle_name(cls, root: ET.Element) -> str:
        text = "\n".join(cls.strings(root))
        match = re.search(
            r"(?:Ihr Fahrzeug|Your vehicle):\s*(.+?)\.\s*"
            r"(?:Gerade synchronisiert|Just synchronized|Just synchronised|"
            r"Just synced|Synchronisiert|Synchronised|Synced)\b",
            text,
            re.IGNORECASE,
        )
        return match.group(1).strip() if match else ""

    @classmethod
    def vehicle_report_center(cls, root: ET.Element) -> tuple[int, int]:
        return cls.described_node_center_any(root, cls.VEHICLE_REPORT_LABELS)

    @classmethod
    def is_vehicle_report_page(cls, root: ET.Element) -> bool:
        text = "\n".join(cls.strings(root)).casefold()
        return any(
            label.casefold() in text
            for label in cls.VEHICLE_REPORT_CONTENT_LABELS
        )

    @classmethod
    def viewport_size(cls, root: ET.Element) -> tuple[int, int]:
        bounds = [
            value
            for node in root.iter()
            if (value := cls.node_bounds(node)) is not None
        ]
        if not bounds:
            raise RuntimeError("Volkswagen UI viewport not found")
        return (
            max(value[2] for value in bounds),
            max(value[3] for value in bounds),
        )

    @classmethod
    def editable_node_center(cls, root: ET.Element) -> tuple[int, int]:
        for node in root.iter():
            if node.attrib.get("class") != "android.widget.EditText":
                continue
            center = cls.node_center(node)
            if center:
                return center
        raise RuntimeError("Volkswagen S-PIN input field not found")

    def wait_for_lock_control(self, expected: bool) -> ET.Element:
        deadline = time.monotonic() + self.ui_update_timeout
        while True:
            root = self.dump_ui_with_overlay_recovery("vw-lock-control.xml")
            current = self.parse_locked("\n".join(self.strings(root)))
            if current is expected:
                return root
            if time.monotonic() >= deadline:
                raise RuntimeError("Volkswagen lock control not found")
            time.sleep(0.5)

    def wait_for_pin_dialog(self) -> ET.Element:
        deadline = time.monotonic() + self.ui_update_timeout
        while True:
            root = self.dump_ui("vw-pin.xml")
            text = "\n".join(self.strings(root))
            if re.search(r"S-?PIN", text, re.IGNORECASE):
                try:
                    self.editable_node_center(root)
                except RuntimeError:
                    pass
                else:
                    return root
            if time.monotonic() >= deadline:
                raise RuntimeError("Volkswagen S-PIN dialog not found")
            time.sleep(0.5)

    def dismiss_map_notice(self, root: ET.Element) -> ET.Element:
        text = "\n".join(self.strings(root)).casefold()
        if "google maps" not in text:
            return root
        try:
            x, y = self.described_node_center_any(
                root,
                (
                    "Agree",
                    "I agree",
                    "Accept",
                    "OK",
                    "Zustimmen",
                    "Einverstanden",
                    "Akzeptieren",
                ),
            )
        except RuntimeError:
            return root
        self.shell("input", "tap", str(x), str(y))
        time.sleep(1)
        return self.dump_ui_with_overlay_recovery("vw-location-map-notice-dismissed.xml")

    def dismiss_app_notice(self, root: ET.Element, remote_name: str) -> ET.Element:
        for labels in (
            (
                "Not now",
                "Maybe later",
                "No thanks",
                "Later",
                "Nicht jetzt",
                "Später",
                "Spaeter",
                "Nein danke",
            ),
            ("Close", "Schließen", "Schliessen"),
        ):
            try:
                x, y = self.described_node_center_any(root, labels)
            except RuntimeError:
                continue
            self.shell("input", "tap", str(x), str(y))
            time.sleep(1)
            return self.dump_ui_with_overlay_recovery(remote_name)
        return root

    def dismiss_charge_notice(self, root: ET.Element, remote_name: str) -> ET.Element:
        text = "\n".join(self.strings(root)).casefold()
        english_notice = any(
            phrase in text
            for phrase in (
                "vehicle health",
                "commands may be executed",
                "executed with a delay",
                "may be delayed",
            )
        )
        german_notice = "fahrzeuggesundheit" in text or (
            ("befehl" in text or "kommando" in text) and "verz" in text
        )
        if not english_notice and not german_notice:
            return root
        for labels in (
            ("Verstanden", "Alles klar", "Got it", "OK", "Okay"),
            ("Close", "SchlieÃŸen", "Schliessen"),
        ):
            try:
                x, y = self.described_node_center_any(root, labels)
                break
            except RuntimeError:
                continue
        else:
            try:
                x, y = self.described_node_center_any(
                    root,
                    (
                        "Warning",
                        "Warnung",
                        "vehicle health",
                        "commands may be executed",
                        "Fahrzeuggesundheit",
                    ),
                )
            except RuntimeError:
                return root
        self.shell("input", "tap", str(x), str(y))
        time.sleep(1)
        return self.dump_ui_with_overlay_recovery(remote_name)

    @classmethod
    def is_charge_detail_page(cls, root: ET.Element) -> bool:
        text = "\n".join(cls.strings(root))
        if cls.parse_soc(text) is not None:
            return True
        if any(
            node.attrib.get("resource-id", "").endswith(
                ("rangeArcBatterySoc", "rangeArcRangeAndUnit")
            )
            for node in root.iter()
        ):
            return True
        return bool(
            re.search(
                r"Laden starten|Laden stoppen|Wird geladen|Start charging|"
                r"Stop charging|Is charging|Zielladestand|Target charge",
                text,
                re.IGNORECASE,
            )
        )

    def wait_for_charge_detail(self, remote_name: str) -> ET.Element:
        deadline = time.monotonic() + self.ui_update_timeout
        overview_retapped = False
        while True:
            root = self.dump_ui_with_overlay_recovery(remote_name)
            root = self.dismiss_charge_notice(root, remote_name)
            if self.is_charge_detail_page(root):
                return root
            if time.monotonic() >= deadline:
                still_on_overview = any(
                    (
                        node.attrib.get("resource-id", "").endswith("rangeTile")
                        or re.search(
                            r"(?:Details öffnen|Open details)",
                            node.attrib.get("content-desc", ""),
                            re.IGNORECASE,
                        )
                    )
                    and re.search(
                        r"Batteriereichweite|Battery range|Electric range",
                        " ".join(
                            node.attrib.get(key, "")
                            for key in ("text", "content-desc")
                        ),
                        re.IGNORECASE,
                    )
                    for node in root.iter()
                )
                if still_on_overview and not overview_retapped:
                    x, y = self.range_tile_center(root)
                    self.shell("input", "tap", str(x), str(y))
                    time.sleep(self.detail_wait)
                    deadline = time.monotonic() + self.ui_update_timeout
                    overview_retapped = True
                    continue
                raise RuntimeError("Volkswagen charge details did not open")
            time.sleep(0.5)

    def wait_for_car_locate_button(self, remote_name: str) -> ET.Element:
        deadline = time.monotonic() + self.ui_update_timeout
        while True:
            root = self.dismiss_map_notice(
                self.dump_ui_with_overlay_recovery(remote_name)
            )
            self.raise_for_location_state(root)
            try:
                self.described_node_center_any(
                    root, self.CAR_LOCATE_LABELS
                )
                return root
            except RuntimeError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.5)

    @classmethod
    def parse_location_details(cls, root: ET.Element) -> tuple[str, str]:
        for value in cls.strings(root):
            if not re.search(
                r"\n(?:Geparkt seit|Parkt seit|Parked since|Parked for)\s+",
                value,
                re.IGNORECASE,
            ):
                continue
            return tuple(value.split("\n", 1))  # type: ignore[return-value]

        parked_duration = ""
        for value in cls.strings(root):
            if re.match(
                r"(?:Geparkt seit|Parkt seit|Parked since|Parked for)\b",
                value,
                re.IGNORECASE,
            ):
                parked_duration = value
                break

        try:
            _route_x, route_y = cls.described_node_center(root, "Route")
        except RuntimeError:
            return "", ""

        candidates: list[tuple[int, str]] = []
        ignored = {
            "Route",
            "Share",
            *cls.MAP_TAB_LABELS,
            "Google Map",
            "Google Maps",
            "Map Back Button",
            "Map Settings Button",
            "Device Location Button",
            "Close details view",
        }
        ignored.update(cls.CAR_LOCATE_LABELS)
        ignored = {label.casefold() for label in ignored}
        for node in root.iter():
            if node.attrib.get("class") != "android.widget.TextView":
                continue
            text = node.attrib.get("text", "").strip()
            if not text or text.casefold() in ignored or text == parked_duration:
                continue
            bounds = cls.node_bounds(node)
            if not bounds:
                continue
            left, top, right, _bottom = bounds
            if top >= route_y or left > 140 or right - left < 360:
                continue
            candidates.append((top, text))

        if candidates:
            candidates.sort()
            return candidates[-1][1], parked_duration
        return "", ""

    @staticmethod
    def parse_locked(text: str) -> bool | None:
        # Progress labels are not completed vehicle states. In particular,
        # "Is being unlocked" contains "unlocked" but must remain unknown.
        if re.search(
            r"\b(?:wird\s+(?:ent|ver)riegelt|is being (?:un)?locked|"
            r"(?:un)?locking\s*(?:\.+|…|$)|(?:ent|ver)riegeln\s*(?:\.{2,}|…))",
            text, re.IGNORECASE | re.MULTILINE,
        ):
            return None
        if re.search(r"\b(?:entriegelt|unlocked)\b", text, re.IGNORECASE):
            return False
        if re.search(r"\b(?:verriegelt|locked)\b", text, re.IGNORECASE):
            return True
        return None

    @staticmethod
    def parse_sync_age(text: str) -> int | None:
        # Accessibility labels spell out singular durations in both languages.
        match = re.search(
            r"(?:Synchronisiert vor|Synced|Synchronised|Updated)\s*"
            r"(?:(\d+|eine?|one|an?)\s*(?:Stunden?|hours?)\s*)?"
            r"(?:(\d+|eine?|one|a)\s*(?:Minuten?|minutes?))?(?:\s*ago)?",
            text,
            re.IGNORECASE,
        )
        if match and any(match.groups()):
            hours, minutes = (
                int(value) if value and value.isdecimal() else 1 if value else 0
                for value in match.groups()
            )
            return hours * 60 + minutes
        if re.search(
            r"Gerade (?:eben )?synchronisiert|Just synced|Synced just now|"
            r"Synchronised just now|Just updated",
            text,
            re.IGNORECASE,
        ):
            return 0
        return None

    @staticmethod
    def parse_climater(text: str) -> bool | None:
        if not re.search(
            r"Vorklimatisierung|Air conditioning|Climate control",
            text,
            re.IGNORECASE,
        ):
            return None
        return not bool(
            re.search(
                r"(?:Vorklimatisierung|Air conditioning|Climate control)"
                r"[.\s:]*(?:Aus|Off)\b",
                text,
                re.IGNORECASE,
            )
        )

    @staticmethod
    def parse_soc(text: str) -> int | None:
        match = re.search(
            r"(?:Batterie(?:ladung)?|Battery(?: charge level| charge| level)?|"
            r"State of charge):?\s*(\d+)\s*(?:%|Prozent|per cent|percent)",
            text,
            re.IGNORECASE,
        )
        if match:
            return int(match.group(1))
        compact_match = re.search(
            r"\b(\d+)\s*%\s*[•·]\s*(?:Charging|Wird geladen|Lädt|LÃ¤dt)\b",
            text,
            re.IGNORECASE,
        )
        return int(compact_match.group(1)) if compact_match else None

    @staticmethod
    def text_reports_active_charging(text: str) -> bool:
        # The stop control remains visible after charging completes. Explicit
        # vehicle feedback takes precedence over that control's action label.
        if VolkswagenReader.text_reports_idle_charging(text):
            return False
        return bool(
            re.search(
                r"Laden stoppen|Wird geladen|Lädt|Stop charging|"
                r"Is charging|charging in progress|"
                r"(?:^|\n)\s*(?:Stop|Stopp)\s*(?:\n|$)|"
                r"%\s*[•·]\s*Charging\b(?!\s+station)",
                text,
                re.IGNORECASE,
            )
        )

    @staticmethod
    def text_reports_idle_charging(text: str) -> bool:
        return bool(re.search(
            r"Lädt\s+(?:gerade\s+)?nicht|Wird\s+(?:gerade\s+)?nicht\s+geladen|"
            r"\b(?:Laden\s+angehalten|Charging\s+stopped)\b|"
            r"Zielladestand\s+erreicht|(?:Is\s+)?not\s+(?:currently\s+)?charging|"
            r"(?:Target\s+charge\s+(?:level\s+)?|Charge\s+target\s+)reached",
            text, re.IGNORECASE,
        ))

    @staticmethod
    def text_reports_disconnected(text: str) -> bool:
        """Return whether the charge view explicitly says that no cable is connected."""
        return bool(
            re.search(
                r"Ladekabel\s+(?:anschließen|verbinden)|"
                r"(?:Please\s+)?Connect\s+(?:the\s+)?charging\s+cable|"
                r"Charging\s+cable\s+disconnected",
                text,
                re.IGNORECASE,
            )
        )

    @staticmethod
    def parse_range_value(text: str, labels: tuple[str, ...]) -> int | None:
        label_pattern = "|".join(re.escape(label) for label in labels)
        match = re.search(
            rf"(?:{label_pattern}):\s*(\d+)\s*"
            r"(?:Kilometer|kilometres?|km)",
            text,
            re.IGNORECASE,
        )
        return int(match.group(1)) if match else None

    @staticmethod
    def temperature_label_value(label: str) -> float | None:
        value = label.strip().replace(",", ".")
        if value.casefold() == "lo":
            return 15.5
        if value.casefold() == "hi":
            return 30.0
        if re.fullmatch(r"\d{2}(?:\.\d)?", value):
            return float(value)
        return None

    @staticmethod
    def temperature_node_value(node: ET.Element) -> float | None:
        for key in ("text", "content-desc"):
            value = VolkswagenReader.temperature_label_value(
                node.attrib.get(key, "")
            )
            if value is not None:
                return value
        return None

    @staticmethod
    def parse_target_temperature(root: ET.Element) -> float:
        viewport_bounds = [
            bounds
            for node in root.iter()
            if (bounds := VolkswagenReader.node_bounds(node)) is not None
        ]
        if not viewport_bounds:
            raise RuntimeError("Volkswagen target temperature not found")
        viewport_center = (
            min(bounds[0] for bounds in viewport_bounds)
            + max(bounds[2] for bounds in viewport_bounds)
        ) / 2
        candidates: list[tuple[float, float]] = []
        for node in root.iter():
            value = VolkswagenReader.temperature_node_value(node)
            if value is None:
                continue
            center = VolkswagenReader.node_center(node)
            if center:
                candidates.append((abs(center[0] - viewport_center), value))
        if not candidates:
            raise RuntimeError("Volkswagen target temperature not found")
        return min(candidates)[1]

    @classmethod
    def temperature_value_center(
        cls, root: ET.Element, desired: float
    ) -> tuple[int, int]:
        for node in root.iter():
            value = cls.temperature_node_value(node)
            if value != desired:
                continue
            center = cls.node_center(node)
            if center:
                return center
        raise RuntimeError(
            f"Volkswagen target temperature value not found: {desired:g}"
        )

    def wait_for_target_temperature(
        self, desired: float, remote_name: str
    ) -> ET.Element:
        deadline = time.monotonic() + self.ui_update_timeout
        while True:
            root = self.dump_ui_with_overlay_recovery(remote_name)
            try:
                if self.parse_target_temperature(root) == desired:
                    return root
            except RuntimeError:
                pass
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    "Volkswagen target temperature adjustment failed"
                )
            time.sleep(0.5)

    def wait_for_described_node(
        self, remote_name: str, labels: tuple[str, ...]
    ) -> tuple[ET.Element, tuple[int, int]]:
        deadline = time.monotonic() + self.ui_update_timeout
        while True:
            root = self.dump_ui(remote_name)
            try:
                return root, self.described_node_center_any(root, labels)
            except RuntimeError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.5)

    @staticmethod
    def duration_part_minutes(value: str, unit_minutes: int) -> int:
        lowered = value.casefold()
        if lowered in ("null", "zero"):
            return 0
        if lowered in ("eine", "one"):
            return unit_minutes
        return int(value) * unit_minutes

    @staticmethod
    def parse_charging_details(text: str, result: VehicleData) -> None:
        details_match = re.search(
            r"(\d+|Null|Zero)\s*(?:Stunden?|hours?)\s+(?:und\.?|and\.?)\s*"
            r"(\d+)\s*(?:Minuten?|minutes?)"
            r".*?(?:Ladegeschwindigkeit|Charging speed):\s*(\d+)\s*"
            r"(?:Kilometer pro Stunde|kilometres? per hour|km/h)"
            r".*?(?:Ladeleistung|Charging power|Charging capacity):\s*"
            r"(\d+(?:[,.]\d+)?)\s*"
            r"(?:Kilowatt|kW)"
            r".*?(?:Zielladestand|Target charge level|Target charge):\s*(\d+)\s*"
            r"(?:Prozent|per cent|percent|%)",
            text,
            re.DOTALL | re.IGNORECASE,
        )
        if details_match:
            hours_text, minutes_text, rate_text, power_text, target_text = (
                details_match.groups()
            )
            result.remainingChargeMinutes = (
                VolkswagenReader.duration_part_minutes(hours_text, 60)
                + int(minutes_text)
            )
            result.chargeRateKmH = int(rate_text)
            result.chargePowerKw = float(power_text.replace(",", "."))
            result.targetSoc = int(target_text)

        remaining_time = re.search(
            r"\b(?:(\d+|Null|Zero|Eine|One)\s+(?:Stunden?|hours?)\s+"
            r"(?:und|and)[.,]?\s+)?"
            r"(\d+|Null|Zero|Eine|One)\s+(?:Minuten?|minutes?)\s+"
            r"(?:Ladezeit\s+verbleibend|of\s+charging\s+time\s+left)\b",
            text,
            re.IGNORECASE,
        )
        if remaining_time:
            hours_text, minutes_text = remaining_time.groups()
            result.remainingChargeMinutes = (
                VolkswagenReader.duration_part_minutes(hours_text or "0", 60)
                + VolkswagenReader.duration_part_minutes(minutes_text, 1)
            )

        compact_time = re.search(r"\b(\d{1,2}):(\d{2})\s*h\b", text)
        if compact_time:
            hours_text, minutes_text = compact_time.groups()
            result.remainingChargeMinutes = int(hours_text) * 60 + int(minutes_text)

        compact_rate = re.search(
            r"\b(\d+)\s*(?:km\s*per\s*h|km/h|Kilometer pro Stunde)\b",
            text,
            re.IGNORECASE,
        )
        if compact_rate:
            result.chargeRateKmH = int(compact_rate.group(1))

        compact_power = re.search(
            r"\b(\d+(?:[,.]\d+)?)\s*(?:kW|Kilowatt)\b",
            text,
            re.IGNORECASE,
        )
        if compact_power:
            result.chargePowerKw = float(compact_power.group(1).replace(",", "."))

        target_match = re.search(
            r"(?:Zielladestand|Target charge level|Target charge|"
            r"Upper charge limit|Ladeobergrenze|Obere Ladegrenze):?\s*(\d+)\s*"
            r"(?:Prozent|per cent|percent|%)",
            text,
            re.IGNORECASE,
        )
        if target_match:
            result.targetSoc = int(target_match.group(1))

        mode_match = re.search(
            r"(?:Ladeverfahren|Charging mode|Charging type|Charging method)\.\s*"
            r"([^.]+)\.\s*"
            r"(?:Ladeverfahren ändern|Change charging mode|Change charging type|"
            r"Change charging method)",
            text,
            re.IGNORECASE,
        )
        if mode_match:
            result.chargingMode = mode_match.group(1).strip()
        elif mode_match := re.search(
            r"\b(Sofortladen|Immediate charging)\b",
            text,
            re.IGNORECASE,
        ):
            result.chargingMode = mode_match.group(1).strip()

    @classmethod
    def report_interval(
        cls, values: list[str], labels: str
    ) -> tuple[int | None, int | None]:
        label = re.compile(rf"(?:{labels})", re.IGNORECASE)
        any_label = re.compile(
            rf"(?:{'|'.join(cls.VEHICLE_REPORT_ITEM_LABELS)})",
            re.IGNORECASE,
        )
        for index, value in enumerate(values):
            inline = label.search(value)
            candidates = [value]
            if inline or label.fullmatch(value.strip()):
                for candidate in values[index + 1:index + 4]:
                    if any_label.fullmatch(candidate.strip()):
                        break
                    candidates.append(candidate)
            else:
                continue
            combined = "\n".join(candidates)
            days = re.search(
                r"(\d{1,4})\s*(?:Tage?n?|days?)\b", combined, re.IGNORECASE
            )
            distance = re.search(
                r"([\d.,\s\u00a0\u202f]+)\s*(?:km|kilomet(?:er|re)s?)\b",
                combined,
                re.IGNORECASE,
            )
            distance_value = (
                int(re.sub(r"[\s.,]", "", distance.group(1)))
                if distance
                else None
            )
            return (int(days.group(1)) if days else None, distance_value)
        return (None, None)

    @classmethod
    def vehicle_report_items(cls, values: list[str]) -> list[dict[str, str]]:
        labels = re.compile(
            rf"(?:{'|'.join(cls.VEHICLE_REPORT_ITEM_LABELS)})",
            re.IGNORECASE,
        )
        items: list[dict[str, str]] = []
        for index, value in enumerate(values):
            if not labels.fullmatch(value.strip()):
                continue
            item_value = ""
            for candidate in values[index + 1:index + 4]:
                if labels.fullmatch(candidate.strip()):
                    break
                if candidate.strip():
                    item_value = candidate.strip()
                    break
            if item_value:
                items.append({"label": value.strip(), "value": item_value})
        return items

    @staticmethod
    def report_item_is_healthy(value: str) -> bool:
        return bool(
            re.search(
                r"Keine Meldungen|Keine Warnungen|Alles in Ordnung|"
                r"No issues(?: found)?|No messages|No warnings|No problems|"
                r"No defects|^OK$",
                value,
                re.IGNORECASE,
            )
        )

    @classmethod
    def parse_vehicle_report(cls, root: ET.Element, result: DetailData) -> None:
        values = cls.strings(root)
        report_text = "\n".join(values)

        odometer = re.search(
            r"(?:Gesamtstrecke|Total distance|Odometer)\s*"
            r"([\d.,\s\u00a0\u202f]+)\s*km",
            report_text,
            re.IGNORECASE,
        )
        if not odometer:
            for index, value in enumerate(values):
                if not re.fullmatch(
                    r"Gesamtstrecke|Total distance|Odometer",
                    value,
                    re.IGNORECASE,
                ):
                    continue
                for candidate in values[index + 1:index + 4]:
                    odometer = re.search(
                        r"([\d.,\s\u00a0\u202f]+)\s*km",
                        candidate,
                        re.IGNORECASE,
                    )
                    if odometer:
                        break
                if odometer:
                    break

        service_days, service_distance = cls.report_interval(
            values, r"Nächster Service|NÃ¤chster Service|Next service"
        )
        oil_days, oil_distance = cls.report_interval(
            values,
            r"Nächster Ölwechsel|NÃ¤chster Ã–lwechsel|Next oil service",
        )

        report_sync = re.search(
            r"(?:Synchronisiert|Synchronised|Synced):\s*([^\n]+)",
            report_text,
            re.IGNORECASE,
        )

        if not (
            odometer
            or service_days is not None
            or service_distance is not None
            or oil_days is not None
            or oil_distance is not None
            or report_sync
            or cls.is_vehicle_report_page(root)
        ):
            raise RuntimeError("Volkswagen vehicle health report did not open")

        result.odometerKm = (
            int(re.sub(r"[\s.,]", "", odometer.group(1))) if odometer else None
        )
        result.serviceDays = service_days
        result.serviceDistanceKm = service_distance
        result.oilServiceDays = oil_days
        result.oilServiceDistanceKm = oil_distance
        result.reportItems = cls.vehicle_report_items(values)
        overall_healthy = bool(
            re.search(
                r"Keine Meldungen|No messages|No warnings|No issues found",
                report_text,
                re.IGNORECASE,
            )
        )
        result.warnings = (
            []
            if overall_healthy
            else [
                item
                for item in result.reportItems
                if re.search(
                    r"Fahrerassistenz|Driver assistance|Elektr|Electrical|"
                    r"Brems|Brake|Motor|Engine|Reifen|Tyre|Tire|Beleuchtung|"
                    r"Light|Flüss|Fluid|Warnung|Warning|Meldung|Message|Issue",
                    item["label"],
                    re.IGNORECASE,
                )
                and not cls.report_item_is_healthy(item["value"])
            ]
        )
        result.warningStatus = (
            "Keine Meldungen"
            if overall_healthy
            else "Meldungen vorhanden"
        )
        result.reportSyncAge = report_sync.group(1).strip() if report_sync else ""
        result.reportSourceAt = report_source_time(
            result.reportSyncAge, datetime.now().astimezone().isoformat(timespec="seconds")
        )
        # Without a warnings card the same label belongs to maintenance.
        # Keep the legacy report fields but never infer the warning time from
        # an unclassified footer or an older persisted cache.
        if report_sync and re.search(
            r"(?:Keine Meldungen|(?:\d+\s+)?Meldung(?:en)?(?: vorhanden)?|"
            r"No (?:issues found|messages|warnings)|(?:\d+\s+)?issues? found|"
            r"Warnings? present)\s*$",
            report_text[:report_sync.start()], re.IGNORECASE,
        ):
            # A whole-day or whole-hour label is too coarse for sync comparisons.
            if re.search(r"\d+\s*(?:min|m\b)|just now|gerade eben|soeben",
                         result.reportSyncAge, re.I):
                result.warningLightsSourceAt = result.reportSourceAt
        cls.parse_battery_health(root, result)
        if result.capabilities is None:
            result.capabilities = {}
        result.capabilities.update(
            {
                "vehicle-report.odometer": result.odometerKm is not None,
                "vehicle-report.service": (
                    result.serviceDays is not None
                    or result.serviceDistanceKm is not None
                ),
                "vehicle-report.oil-service": (
                    result.oilServiceDays is not None
                    or result.oilServiceDistanceKm is not None
                ),
                "vehicle-report.warnings": True,
            }
        )

    @classmethod
    def parse_battery_health(cls, root: ET.Element, result: DetailData) -> bool:
        """Read only a labelled state-of-health card, never charge percentages."""
        values = cls.strings(root)
        labels = re.compile(r"(?:Batteriezustand|Battery health)(?:[.:]\s*|$)", re.I)
        boundaries = re.compile(
            rf"(?:{'|'.join(cls.VEHICLE_REPORT_ITEM_LABELS)}|Ladezustand|State of charge|SoC|Reichweite|Range)(?:[.:]|$)", re.I
        )
        for index, value in enumerate(values):
            match = labels.match(value.strip())
            if not match:
                continue
            candidates = [value.strip()[match.end():]]
            for candidate in values[index + 1:index + 5]:
                if boundaries.match(candidate.strip()):
                    break
                candidates.append(candidate)
            card = " ".join(candidates).strip()
            percent = re.search(r"(?<![\w.,])(\d{1,3}(?:[.,]\d+)?)\s*%(?:\s|[.]|$)", card)
            result.batteryHealthPercent = (
                float(percent.group(1).replace(",", ".")) if percent else None
            )
            if result.batteryHealthPercent is not None and not (
                0 <= result.batteryHealthPercent <= 100
            ):
                result.batteryHealthPercent = None
            result.batteryHealthCalculatedOn = ""
            for position, candidate in enumerate(candidates):
                date = re.search(
                    r"(?:Ermittelt am|Calculated on)(?:\s+(.+?))?(?=\s+\d{1,3}(?:[.,]\d+)?\s*%|$)",
                    candidate.strip(), re.I,
                )
                if date:
                    value = date.group(1) or next(iter(candidates[position + 1:position + 2]), "")
                    # Keep the localized date's own accessibility node; help
                    # text from neighbouring nodes is not part of the date.
                    result.batteryHealthCalculatedOn = value if "%" not in value else ""
                    break
            if result.capabilities is None:
                result.capabilities = {}
            result.capabilities["vehicle-report.battery-health"] = (
                result.batteryHealthPercent is not None
            )
            return True
        return False

    def collect_battery_health(self, root: ET.Element, result: DetailData) -> None:
        # Scroll only within the already opened report; no additional backend
        # refresh or daily budget acquisition is introduced.
        for attempt in range(4):
            self.raise_for_rate_limit_state(root)
            self.raise_for_lockout_state(root)
            if self.parse_battery_health(root, result):
                return
            if attempt == 3:
                return
            width, height = self.viewport_size(root)
            previous = self.strings(root)
            self.shell("input", "swipe", str(width // 2), str(round(height * .75)),
                       str(width // 2), str(round(height * .35)), "400")
            time.sleep(.5)
            root = self.dump_ui_with_overlay_recovery("vw-report-battery.xml")
            self.raise_for_lockout_state(root)
            if self.strings(root) == previous:
                return

    @classmethod
    def parse_software(cls, root: ET.Element) -> SoftwareData:
        values = [" ".join(v.split()) for v in cls.strings(root)]
        labels = {v.casefold() for v in values}
        if any("updates nicht abrufbar" in v or "unable to fetch" in v
               or "can't retrieve any updates" in v for v in labels):
            raise TransientEndpointState(
                "SOFTWARE_SERVICES_UNAVAILABLE",
                "Volkswagen app cannot retrieve vehicle software updates",
            )
        result = SoftwareData(available=True)
        for index, value in enumerate(values):
            match = re.match(r"(?:Aktuelle Software|Current software):\s*(.*)$", value, re.I)
            if not match:
                continue
            candidates = [match.group(1)] + values[index + 1:index + 2]
            for candidate in candidates:
                if re.fullmatch(r"(?:ID\.?\s*Software\s+)?v?\d{1,5}(?:[.\-]\w+){0,5}", candidate, re.I):
                    result.installedVersion = candidate
                    break
        available = bool(labels.intersection(("update verfügbar", "update available")))
        current = bool(labels.intersection((
            "fahrzeug ist up to date", "vehicle is up-to-date", "vehicle is up to date",
        )))
        if available != current:
            result.updateAvailable = available
            result.updateStatus = "available" if available else "up-to-date"
        result.releaseNotesAvailable = bool(labels.intersection(("versionshinweise", "release notes")))
        if not (result.installedVersion or available or current):
            raise RuntimeError("Volkswagen software page did not finish loading")
        return result

    def read_software(self) -> SoftwareData:
        with self.screen_session():
            return self.with_retries(self._read_software, "SOFTWARE")

    @staticmethod
    def sync_button(root: ET.Element) -> tuple[int, int] | None:
        labels = {"jetzt synchronisieren", "synchronise now", "synchronize now"}
        nodes = [node for node in root.iter() if any(
            node.get(key, "").strip().casefold() in labels for key in ("text", "content-desc")
        )]
        if not nodes:
            return None
        if len(nodes) != 1 or nodes[0].get("enabled") != "true" or nodes[0].get("clickable") != "true":
            raise TransientEndpointState("SYNC_UNAVAILABLE", "Sync button disabled or ambiguous")
        return VolkswagenReader.node_center(nodes[0])

    def press_vehicle_sync(self, before_tap: Callable[[], None]) -> None:
        # The caller owns the screen session. Never replay a possibly sent tap.
        self.launch()
        root = self.open_charging_settings(require_charging_values=False)
        for attempt in range(6):
            self.raise_for_rate_limit_state(root)
            self.raise_for_lockout_state(root)
            point = self.sync_button(root)
            if point:
                if not self.app_in_foreground():
                    raise TransientEndpointState("SYNC_UNAVAILABLE", "App is not in foreground")
                before_tap()
                self.shell("input", "tap", str(point[0]), str(point[1]))
                time.sleep(self.detail_wait)
                result = self.dump_ui("vw-sync-result.xml")
                self.raise_for_rate_limit_state(result)
                self.raise_for_lockout_state(result)
                return
            if attempt == 5:
                break
            width, height = self.viewport_size(root)
            self.shell("input", "swipe", str(width // 2), str(round(height * .74)),
                       str(width // 2), str(round(height * .34)), "450")
            time.sleep(.8)
            root = self.dump_ui_with_overlay_recovery("vw-sync-settings.xml")
        raise TransientEndpointState("SYNC_NOT_FOUND", "Vehicle sync button not exposed")

    def _read_software(self) -> SoftwareData:
        self.launch()
        settings = self.open_charging_settings(require_charging_values=False)
        for attempt in range(4):
            self.raise_for_rate_limit_state(settings)
            self.raise_for_lockout_state(settings)
            try:
                x, y = self.described_node_center_any(settings, ("Software-Updates", "Software Updates"))
                break
            except RuntimeError:
                if attempt == 3:
                    return SoftwareData(
                        available=False, updateStatus="not-exposed",
                        observedAt=datetime.now().astimezone().isoformat(timespec="seconds"),
                    )
                width, height = self.viewport_size(settings)
                self.shell("input", "swipe", str(width // 2), str(round(height * .75)),
                           str(width // 2), str(round(height * .35)), "400")
                time.sleep(.5)
                settings = self.dump_ui_with_overlay_recovery("vw-software-settings.xml")
        self.shell("input", "tap", str(x), str(y))
        deadline = time.monotonic() + self.ui_update_timeout
        while True:
            root = self.dump_ui_with_overlay_recovery("vw-software.xml")
            self.raise_for_rate_limit_state(root)
            self.raise_for_lockout_state(root)
            try:
                result = self.parse_software(root)
            except RuntimeError as exc:
                if isinstance(exc, TransientEndpointState) or time.monotonic() >= deadline:
                    raise
                time.sleep(.5)
                continue
            result.observedAt = datetime.now().astimezone().isoformat(timespec="seconds")
            return result

    @staticmethod
    def parse_navigation_coordinates(text: str) -> tuple[float, float]:
        matches = re.findall(
            r"google\.navigation:q=(-?\d+(?:\.\d+)?)(?:%2C|,)"
            r"(-?\d+(?:\.\d+)?)",
            text,
            re.IGNORECASE,
        )
        if not matches:
            raise RuntimeError("Volkswagen navigation coordinates not found")
        latitude, longitude = matches[-1]
        return (float(latitude), float(longitude))

    def launch(self, route: str = "vehicle") -> None:
        if route not in ("vehicle", "map"):
            raise ValueError("Volkswagen app route must be vehicle or map")
        self.close_system_overlays()
        self.shell("am", "force-stop", self.package)
        used_deep_link = True
        try:
            self.shell(
                "am",
                "start",
                "-W",
                "-a",
                "android.intent.action.VIEW",
                "-d",
                f"weconnect://app/{route}",
                self.package,
                timeout=15,
            )
        except RuntimeError:
            used_deep_link = False
            LOG.info(
                "Volkswagen %s route unavailable; using direct activity", route
            )
            self.shell(
                "am",
                "start",
                "-n",
                f"{self.package}/.SingleActivity",
                timeout=15,
            )
        time.sleep(self.start_wait)
        self.close_system_overlays()
        foreground = self.app_in_foreground()
        if used_deep_link and not foreground:
            self.close_system_overlays()
            self.shell(
                "am",
                "start",
                "-n",
                f"{self.package}/.SingleActivity",
                timeout=15,
            )
            time.sleep(self.start_wait)
            self.close_system_overlays()
            foreground = self.app_in_foreground()
        if not foreground:
            self.close_system_overlays()
            self.shell(
                "monkey",
                "-p",
                self.package,
                "-c",
                "android.intent.category.LAUNCHER",
                "1",
                timeout=15,
            )
            time.sleep(self.start_wait)
            self.close_system_overlays()
            foreground = self.app_in_foreground()
        if not foreground:
            raise RuntimeError("Volkswagen app did not reach the foreground")
        if (
            getattr(self.context, "background", False)
            and self.action_pending.is_set()
        ):
            raise ActionPriority("Background refresh preempted by action")

    def close_system_overlays(self) -> None:
        try:
            self.shell("cmd", "statusbar", "collapse", timeout=5)
        except RuntimeError:
            LOG.debug("Android status bar collapse failed", exc_info=True)

    def app_in_foreground(self) -> bool:
        windows = self.shell("dumpsys", "window", timeout=20)
        current_focus = re.search(r"mCurrentFocus=([^\n]+)", windows)
        if current_focus:
            focused_window = current_focus.group(1)
            if self.package in focused_window:
                return True
            if "null" not in focused_window.casefold():
                return False
        activity = self.shell("dumpsys", "activity", "activities", timeout=20)
        for line in activity.splitlines():
            if (
                "topResumedActivity" in line
                or "mResumedActivity" in line
            ) and self.package in line:
                return True
        return bool(
            re.search(rf"mObscuringWindow=.*{re.escape(self.package)}", windows)
            or re.search(rf"mFocusedApp=.*{re.escape(self.package)}", windows)
        )

    def keyguard_showing(self) -> bool:
        policy = self.shell("dumpsys", "window", "policy", timeout=20)
        return "isKeyguardShowing=true" in policy

    def display_size(self) -> tuple[int, int]:
        output = self.shell("wm", "size", timeout=10)
        match = re.search(r"(?:Physical|Override) size:\s*(\d+)x(\d+)", output)
        if not match:
            raise RuntimeError("Android display size not found")
        return int(match.group(1)), int(match.group(2))

    def wake_screen(self) -> None:
        self.shell("input", "keyevent", "KEYCODE_WAKEUP")
        time.sleep(0.5)
        power = self.shell("dumpsys", "power", timeout=10)
        if "mWakefulness=Awake" not in power:
            self.shell("input", "keyevent", "KEYCODE_POWER")
            time.sleep(1)
        self.shell("svc", "power", "stayon", "true")
        self.shell("wm", "dismiss-keyguard")
        self.shell("input", "keyevent", "82")
        time.sleep(1)
        if self.keyguard_showing():
            width, height = self.display_size()
            self.shell(
                "input",
                "swipe",
                str(width // 2),
                str(round(height * 0.8)),
                str(width // 2),
                str(round(height * 0.2)),
                "700",
            )
            time.sleep(1)
            if self.keyguard_showing():
                raise RuntimeError(
                    "Android keyguard could not be dismissed; disable the secure lock"
                )

    def sleep_screen(self) -> None:
        if self.sleep_after_operation:
            self.shell("input", "keyevent", "KEYCODE_SLEEP")

    @contextmanager
    def screen_session(self):
        with self.operation_lock:
            if (self.login_guard is not None and self.login_guard.login_required
                    and self.login_guard.retry_in_seconds() > 0):
                raise TransientVolkswagenState("LOGIN_REQUIRED", "Waiting for Volkswagen sign-in")
            self.wake_screen()
            try:
                yield
            finally:
                self.sleep_screen()

    def read(
        self, *, on_driving_data: Callable[[str, int | None], None] | None = None
    ) -> VehicleData:
        with self.screen_session():
            if on_driving_data is None:
                return self.with_retries(self._read, "CHARGE")
            return self.with_retries(lambda: self._read(on_driving_data), "CHARGE")

    def with_retries(self, operation: Callable[[], T], category: str) -> T:
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                return operation()
            except (
                VolkswagenRateLimit,
                TransientVolkswagenState,
                TransientEndpointState,
            ):
                # These are already meaningful Volkswagen responses. Reopening
                # the app immediately cannot repair them and can create another
                # avoidable backend/vehicle request.
                raise
            except Exception as exc:
                if isinstance(exc, ActionPriority):
                    raise
                last_error = exc
                self.save_diagnostics(category, exc)
                label = "CHARGE read" if category == "CHARGE" else category
                LOG.warning("%s attempt %d failed: %s", label, attempt + 1, exc)
                if attempt == 0:
                    try:
                        self.launch()
                    except Exception:
                        LOG.exception("Recovery launch failed")
        assert last_error is not None
        raise last_error

    @staticmethod
    def error_category(exc: Exception) -> str:
        if isinstance(exc, (TransientBackgroundState, TransientEndpointState)):
            return exc.reason
        if isinstance(exc, UsageLimit):
            return "RATE_LIMIT"
        message = str(exc).casefold()
        if "too many requests" in message or "zu viele anfragen" in message:
            return "RATE_LIMIT"
        if "adb failed" in message:
            return "ADB"
        if "not found" in message or "parse" in message:
            return "UI_PARSE"
        if "timed out" in message or isinstance(exc, TimeoutError):
            return "TIMEOUT"
        return "APP"

    def phone_health(self) -> HealthData:
        health = HealthData(
            adbMode=self.adb_mode,
            adbTransport=self.adb_transport,
            adbWifiConfigured=bool(self.wifi_address),
        )
        try:
            health.adbState = self.adb("get-state", timeout=5).strip()
            health.adbTransport = self.adb_transport
            health.adbLastConnectError = self.redact_adb_error(
                self.adb_last_connect_error,
                self.serial,
                self.usb_serial,
                self.wifi_address,
            )
            battery = self.shell("dumpsys", "battery", timeout=8)
            values: dict[str, str] = {}
            for line in battery.splitlines():
                if ":" not in line:
                    continue
                key, value = line.strip().split(":", 1)
                values[key.strip()] = value.strip()
            health.phoneBatteryLevel = int(values["level"])
            health.phoneBatteryTemperatureC = int(values["temperature"]) / 10
            health.phoneUsbPowered = values.get("USB powered", "false") == "true"
            power_sources = [
                name
                for name, key in (
                    ("AC", "AC powered"),
                    ("USB", "USB powered"),
                    ("wireless", "Wireless powered"),
                )
                if values.get(key, "false") == "true"
            ]
            health.phonePowered = bool(power_sources)
            health.phonePowerSource = ", ".join(power_sources)
            health.phoneBatteryStatus = {
                "2": "charging",
                "3": "discharging",
                "4": "not_charging",
                "5": "full",
            }.get(values.get("status", ""), values.get("status", "unknown"))
            package = self.shell("dumpsys", "package", self.package, timeout=8)
            match = re.search(r"versionName=([^\s]+)", package)
            health.appVersion = match.group(1) if match else ""
        except Exception as exc:
            health.status = "error"
            health.adbState = self.redact_adb_error(
                str(exc),
                self.serial,
                self.usb_serial,
                self.wifi_address,
            )
            health.adbTransport = self.adb_transport
            health.adbLastConnectError = self.redact_adb_error(
                self.adb_last_connect_error,
                self.serial,
                self.usb_serial,
                self.wifi_address,
            )
        return health

    def _read(
        self, on_driving_data: Callable[[str, int | None], None] | None = None
    ) -> VehicleData:
        self.launch()
        overview = self.open_overview()
        overview_text = "\n".join(self.strings(overview))
        result = VehicleData(
            capabilities={},
            observedAt=datetime.now().astimezone().isoformat(timespec="seconds")
        )

        result.range = self.parse_range_value(
            overview_text,
            ("Batteriereichweite", "Battery range", "Electric range"),
        )
        result.fuelRange = self.parse_range_value(
            overview_text,
            ("Kraftstoffreichweite", "Fuel range"),
        )

        result.syncAgeMinutes = self.parse_sync_age(overview_text)
        result.climater = self.parse_climater(overview_text)
        result.locked = self.parse_locked(overview_text)
        result.capabilities.update(
            {
                "vehicle.lock": result.locked is not None,
                "climate.start-stop": result.climater is not None,
                "charging.read": True,
            }
        )
        overview_soc = self.parse_soc(overview_text)

        x, y = self.range_tile_center(overview)
        self.shell("input", "tap", str(x), str(y))
        time.sleep(self.detail_wait)

        detail_text = "\n".join(
            self.strings(self.wait_for_charge_detail("vw-detail.xml"))
        )
        detail_soc = self.parse_soc(detail_text)
        result.soc = detail_soc if detail_soc is not None else overview_soc
        if result.soc is None:
            raise RuntimeError("Volkswagen state of charge not found")
        self.parse_charging_details(detail_text, result)
        result.capabilities.update(
            {
                "charging.start-stop": True,
                "charging.target-soc": result.targetSoc is not None,
                "charging.mode": bool(result.chargingMode),
            }
        )

        lowered = detail_text.casefold()
        if self.text_reports_disconnected(detail_text):
            result.status = "A"
        elif self.text_reports_idle_charging(detail_text):
            result.status = "B"
        elif self.text_reports_active_charging(detail_text):
            result.status = "C"
        elif any(
            value in lowered
            for value in (
                "laden starten",
                "ladestation zeigt den aktuellen status",
                "ladekabel verbunden",
                "start charging",
                "charging station shows the current status",
                "charging cable connected",
            )
        ):
            result.status = "B"

        if on_driving_data is not None:
            summary = self.driving_data_summary(overview)
            if summary:
                on_driving_data(summary, result.syncAgeMinutes)
        return result

    def set_locked(self, desired: bool) -> VehicleData:
        with self.screen_session():
            if not self.spin:
                raise RuntimeError("VW_SPIN is not configured")
            self.launch()
            overview = self.open_overview()
            current_text = "\n".join(self.strings(overview))
            current = self.parse_locked(current_text)
            if current is desired:
                result = self.with_retries(self._read, "ACTION_VERIFY")
                if result.locked is not desired:
                    raise TransientEndpointState("LOCK_ACTION_UNCONFIRMED", "Volkswagen did not confirm the requested lock state")
                return result

            x, y = self.described_node_center_any(
                overview, ("Fahrzeug.", "Vehicle.")
            )
            self.shell("input", "tap", str(x), str(y))
            try:
                self.wait_for_lock_control(current)
                width, height = self.display_size()
                swipe_x = width // 2
                lower_y = round(height * 0.85)
                upper_y = round(height * 0.63)
                # The Compose lock graphic has no stable accessibility node.
                # Use physical display coordinates because MIUI clips the app's
                # accessibility viewport above the gesture's actual touch area.
                if desired:
                    self.shell(
                        "input", "swipe", str(swipe_x), str(lower_y),
                        str(swipe_x), str(upper_y), "900"
                    )
                else:
                    self.shell(
                        "input", "swipe", str(swipe_x), str(upper_y),
                        str(swipe_x), str(lower_y), "900"
                    )

                pin_root = self.wait_for_pin_dialog()
                x, y = self.editable_node_center(pin_root)
                self.shell("input", "tap", str(x), str(y))
                self.shell("input", "text", self.spin)
            except Exception as exc:
                self.save_diagnostics("LOCK" if desired else "UNLOCK", exc)
                raise
            self.wait_for_lock_action_result(desired)
            result = self.with_retries(self._read, "ACTION_VERIFY")
            if result.locked is not desired:
                raise TransientEndpointState(
                    "LOCK_ACTION_UNCONFIRMED",
                    "Volkswagen did not confirm the requested lock state",
                )
            return result

    def wait_for_lock_action_result(self, desired: bool) -> ET.Element:
        # Keep the app alive while its asynchronous vehicle request is pending.
        # Restarting it after a fixed delay discards the completion/error UI.
        deadline = time.monotonic() + max(self.ui_update_timeout, 90)
        while True:
            root = self.dump_ui_with_overlay_recovery("vw-lock-action-result.xml")
            self.raise_for_rate_limit_state(root)
            self.raise_for_lockout_state(root)
            text = "\n".join(self.strings(root))
            if any(phrase in text.casefold() for phrase in (
                "connection to your vehicle is currently unstable",
                "verbindung zu ihrem fahrzeug ist gerade instabil",
            )):
                raise TransientEndpointState(
                    "LOCK_ACTION_FAILED", "Volkswagen reports an unstable vehicle connection",
                )
            if self.parse_locked(text) is desired:
                return root
            if time.monotonic() >= deadline:
                raise TransientEndpointState(
                    "LOCK_ACTION_UNCONFIRMED",
                    "Volkswagen did not confirm the requested lock state",
                )
            time.sleep(.5)



    def _read_location(self) -> LocationData:
        self.launch("map")
        root = self.dismiss_app_notice(
            self.dump_ui_with_overlay_recovery("vw-location-start.xml"),
            "vw-location-start-notice-dismissed.xml",
        )
        self.raise_for_location_state(root)
        root_text = "\n".join(self.strings(root)).casefold()
        if (
            "not logged into the vehicle" in root_text
            or "nicht im fahrzeug angemeldet" in root_text
        ):
            raise TransientEndpointState(
                "LOCATION_USER_CONTEXT_UNAVAILABLE",
                "Volkswagen app reports that the account is not logged into the vehicle",
            )
        if (
            "limited services" in root_text
            or "eingeschränkte dienste" in root_text
            or "eingeschraenkte dienste" in root_text
        ):
            raise TransientEndpointState(
                "LOCATION_SERVICES_UNAVAILABLE",
                "Volkswagen app reports limited location services",
            )
        vehicle_name = self.parse_vehicle_name(root)
        try:
            map_root = self.wait_for_car_locate_button("vw-location-map.xml")
        except TransientEndpointState:
            raise
        except RuntimeError:
            # Older or remotely configured variants may ignore the map route.
            # Preserve the established vehicle-overview navigation as fallback.
            self.launch()
            root = self.dismiss_app_notice(
                self.dump_ui_with_overlay_recovery("vw-location-fallback.xml"),
                "vw-location-fallback-notice-dismissed.xml",
            )
            self.raise_for_location_state(root)
            vehicle_name = self.parse_vehicle_name(root)
            x, y = self.tab_center(root, self.MAP_TAB_LABELS)
            self.shell("input", "tap", str(x), str(y))
            time.sleep(self.detail_wait)
            map_root = self.wait_for_car_locate_button("vw-location-map.xml")
        x, y = self.described_node_center_any(
            map_root, self.CAR_LOCATE_LABELS
        )
        self.shell("input", "tap", str(x), str(y))
        time.sleep(self.detail_wait)

        centered_map = self.dump_ui("vw-location-centered-map.xml")
        details = centered_map
        tried: set[tuple[int, int]] = set()
        for marker_attempt in range(3):
            candidates = [
                center
                for center in self.vehicle_marker_tap_centers(centered_map)
                if center not in tried
            ]
            if not candidates:
                break
            x, y = candidates[0]
            tried.add((x, y))
            self.shell("input", "tap", str(x), str(y))
            time.sleep(self.detail_wait)
            details = self.dump_ui("vw-location-details.xml")
            if self.vehicle_marker_is_selected(details, vehicle_name):
                break
            if marker_attempt < 2:
                # A missed label tap leaves the map open; a nearby charging POI
                # opens a details card. Close only the latter before centering
                # the vehicle again. Re-centering can move the map, so marker
                # candidates are recomputed from the fresh dump above.
                try:
                    self.described_node_center(details, "Route")
                except RuntimeError:
                    pass
                else:
                    self.shell("input", "keyevent", "KEYCODE_BACK")
                    time.sleep(1)
                map_root = self.wait_for_car_locate_button("vw-location-map.xml")
                x, y = self.described_node_center_any(
                    map_root, self.CAR_LOCATE_LABELS
                )
                self.shell("input", "tap", str(x), str(y))
                time.sleep(self.detail_wait)
                centered_map = self.dump_ui("vw-location-centered-map.xml")

        if not self.vehicle_marker_is_selected(details, vehicle_name):
            raise RuntimeError("Volkswagen vehicle marker was not selected")
        result = LocationData(
            observedAt=datetime.now().astimezone().isoformat(timespec="seconds")
        )
        result.address, result.parkedDuration = self.parse_location_details(details)
        if not result.address:
            raise RuntimeError("Volkswagen vehicle address not found")

        x, y = self.described_node_center(details, "Route")
        self.shell("am", "force-stop", self.maps_package)
        time.sleep(1)
        self.shell("input", "tap", str(x), str(y))
        time.sleep(self.detail_wait)
        activity = self.shell("dumpsys", "activity", "activities", timeout=20)
        result.latitude, result.longitude = self.parse_navigation_coordinates(
            activity
        )
        for _ in range(3):
            focus = self.shell("dumpsys", "window", "windows", timeout=20)
            focus_match = re.search(r"mCurrentFocus=([^\n]+)", focus)
            if focus_match and self.package in focus_match.group(1):
                break
            self.shell("input", "keyevent", "KEYCODE_BACK")
            time.sleep(1)
        return result

    def read_location(self) -> LocationData:
        with self.screen_session():
            return self.with_retries(
                self._read_location,
                "LOCATION",
            )

    @classmethod
    def trip_carousel(cls, root: ET.Element) -> ET.Element | None:
        # The carousel is the innermost scroll container that contains trip cards.
        return next(
            (
                node for node in reversed(list(root.iter()))
                if node.get("scrollable") == "true"
                and any(
                    cls.SINGLE_TRIP_LABEL.search(value) or cls.TRIP_CARD_END.search(value)
                    for value in cls.strings(node)
                )
            ),
            None,
        )

    @classmethod
    def parse_latest_trip(cls, root: ET.Element) -> TripData | None:
        carousel = cls.trip_carousel(root)
        if carousel is None:
            return cls.parse_trip_card(root)
        for card in carousel:
            trip = cls.parse_trip_card(card)
            if trip is not None:
                return trip
        return None

    @classmethod
    def parse_trip_card(cls, root: ET.Element) -> TripData | None:
        # Prefer visible text when the same node also exposes an alternate
        # accessibility representation, such as the same date with slashes.
        text = "\n".join(
            value.strip()
            for node in root.iter()
            if (value := node.get("text", "").strip() or node.get("content-desc", "").strip())
        )
        for heading in cls.SINGLE_TRIP_LABEL.finditer(text):
            card = cls.TRIP_CARD_END.split(text[heading.end():], maxsplit=1)[0]
            # Compose can expose both a merged description and child text.
            # Match the visible numeric date/time in either representation.
            ended = re.search(
                r"\b(\d{1,2}\.\d{1,2}\.\d{4})[\s,;·]+"
                r"(\d{1,2}:\d{2}(?:\s*[AP]M)?)\b", card, re.I
            )
            if not ended:
                continue
            date, clock = ended.groups()
            try:
                clock = re.sub(r"\s+", "", clock).upper()
                fmt = "%I:%M%p" if clock.endswith(("AM", "PM")) else "%H:%M"
                trip_time = datetime.strptime(f"{date} {clock}", f"%d.%m.%Y {fmt}")
            except ValueError:
                continue

            def measure(value: str, units: str) -> tuple[float, str] | None:
                match = re.search(
                    rf"(?<![\w.,/−–-])(\d{{1,3}}(?:[ \u00a0\u202f]\d{{3}})+|\d+)"
                    rf"([.,]\d+)?\s*({units})(?!\w|\s*/)",
                    value, re.I,
                )
                if match:
                    number = re.sub(r"\s", "", match[1]) + (match[2] or "")
                    return float(number.replace(",", ".")), match[3]
                return None

            fields = re.split(
                r"\b(Zurückgelegte Strecke|Distance travel(?:l)?ed|"
                r"Durchschnittsgeschwindigkeit|Average speed|Fahrzeit|Driving time|"
                r"Gesamtverbrauch|Total consumption|Verbrauch|Consumption)\b",
                card, flags=re.I,
            )
            values = {
                label.casefold(): value for label, value in zip(fields[1::2], fields[2::2])
                if value.strip(" ,.:;\n")
            }

            def field(*labels: str) -> str:
                return " ".join(values.get(label, "") for label in labels)

            distance = measure(
                field("zurückgelegte strecke", "distance travelled", "distance traveled"),
                r"km|mi",
            )
            speed = measure(
                field("durchschnittsgeschwindigkeit", "average speed"), r"km\s*/\s*h|mph"
            )
            duration = field("fahrzeit", "driving time")
            hours = measure(duration, r"h|Std\.?|Stunden?|hours?")
            minutes = measure(duration, r"min\.?|Minuten?|minutes?")
            if distance is None or (hours is None and minutes is None):
                continue
            consumption = field("verbrauch", "consumption")
            electric = measure(consumption, r"kWh\s*/\s*(?:100\s*km|60\s*mi)|(?:km|mi)\s*/\s*kWh")
            fuel = measure(consumption, r"l\s*/\s*(?:100\s*km|60\s*mi)|km\s*/\s*l|mpg")
            return TripData(
                tripEndedAtLocal=trip_time.isoformat(timespec="minutes"),
                distanceKm=round(distance[0] * (1.609344 if distance[1].lower() == "mi" else 1), 3),
                averageSpeedKmh=(
                    round(speed[0] * (1.609344 if speed[1].lower() == "mph" else 1), 3)
                    if speed else None
                ),
                drivingMinutes=round(
                    (hours[0] * 60 if hours else 0) + (minutes[0] if minutes else 0)
                ),
                electricConsumption={"value": electric[0], "unit": electric[1]} if electric else None,
                fuelConsumption={"value": fuel[0], "unit": fuel[1]} if fuel else None,
                observedAt=datetime.now().astimezone().isoformat(timespec="seconds"),
            )
        return None

    @classmethod
    def driving_data_summary(cls, root: ET.Element) -> str:
        """Use only a Driving data row already exposed in the overview dump."""
        title = re.compile(r"^(?:Fahrdaten|Driving data)(?=$|[\s.,:])", re.I)

        def summary(distance: str, distance_unit: str, consumption: str, unit: str) -> str:
            def normalize(value: str) -> str:
                value = re.sub(r"\s+", "", value).replace(",", ".").replace("−", "-")
                return value.rstrip("0").rstrip(".") if value.count(".") == 1 else value

            return f"{normalize(distance)} {distance_unit} {normalize(consumption)} {unit}"

        for node in root.iter("node"):
            if node.get("visible-to-user") == "false" or node.get("enabled") == "false":
                continue
            labels = (node.get("text", ""), node.get("content-desc", ""))
            named = any(title.match(label.strip()) for label in labels)
            if not named and node.get("clickable") != "true":
                continue
            values = cls.strings(node)
            if not named and not any(title.fullmatch(value) for value in values):
                continue
            for value in values:
                # The app can merge a spoken description into the row, or
                # expose the compact subtitle as a separate child.
                value = " ".join(value.casefold().split())
                if match := cls.DRIVING_DATA_DESCRIPTION.search(value):
                    distance = match["distance_en"] or match["distance_de"]
                    unit = match["unit_en"] or match["unit_de"]
                    return summary(
                        distance, "mi" if unit in ("miles", "meilen") else "km",
                        match["consumption"], cls.DRIVING_DATA_UNITS[match["unit"]],
                    )
                if match := cls.DRIVING_DATA_SUBTITLE.search(value):
                    distance, distance_unit, consumption, unit = match.groups()
                    return summary(distance, distance_unit, consumption, unit.replace(" ", ""))
        return ""

    @classmethod
    def driving_data_tile_center(cls, root: ET.Element) -> tuple[int, int] | None:
        for node in root.iter():
            if node.get("enabled") == "false" or node.get("visible-to-user") == "false":
                continue
            labels = (node.get("content-desc", ""), node.get("text", ""))
            if any(
                re.match(rf"^{re.escape(label)}(?:\s*[.,:]|$)", value.strip(), re.I)
                for label in cls.DRIVING_DATA_LABELS for value in labels
            ):
                center = cls.node_center(node)
                if center is not None:
                    return center
        return None

    def _read_latest_trip(self) -> TripData:
        self.launch()
        root = self.open_overview()
        for attempt in range(4):
            # The overview contains both feature tiles and informational text.
            # Match the beginning of the tile's label or merged description.
            center = self.driving_data_tile_center(root)
            if center is not None:
                self.shell("input", "tap", str(center[0]), str(center[1]))
                break
            if attempt == 3:
                self.raise_for_overview_interaction(root)
                raise TransientEndpointState(
                    "TRIPS_NOT_EXPOSED", "Volkswagen driving data tile is unavailable"
                )
            width, height = self.viewport_size(root)
            self.shell(
                "input", "swipe", str(width // 2), str(round(height * .78)),
                str(width // 2), str(round(height * .36)), "350",
            )
            time.sleep(0.5)
            root = self.dump_ui_with_compose_fallback("vw-driving-data-overview.xml")
            self.raise_for_rate_limit_state(root)
            self.raise_for_lockout_state(root)

        deadline = time.monotonic() + self.ui_update_timeout
        swipes = 0
        while True:
            root = self.dump_ui_with_compose_fallback("vw-latest-trip.xml")
            self.raise_for_rate_limit_state(root)
            self.raise_for_lockout_state(root)
            trip = self.parse_latest_trip(root)
            if trip is not None:
                return trip
            text = " ".join(self.strings(root)).casefold()
            if "no driving data" in text or "keine fahrdaten verfügbar" in text:
                break
            carousel = self.trip_carousel(root)
            bounds = self.node_bounds(carousel) if carousel is not None else None
            if bounds is not None and swipes < 4:
                left, top, right, bottom = bounds
                width = right - left
                y = (top + bottom) // 2
                # Walk two cards forward, then back up to two cards from an
                # end position. Swipes stay inside the semantic carousel.
                start = left + round(width * .82)
                end = left + round(width * .18)
                if swipes >= 2:
                    start, end = end, start
                self.shell("input", "swipe", str(start), str(y), str(end), str(y), "350")
                swipes += 1
                time.sleep(0.5)
                continue
            if time.monotonic() >= deadline:
                break
            time.sleep(0.5)
        raise TransientEndpointState(
            "TRIP_NOT_AVAILABLE", "Volkswagen did not expose a readable latest single trip"
        )

    def read_latest_trip(self, previous: TripData | None = None) -> TripData:
        def read_pair() -> TripData:
            report = DetailData()
            self.parse_vehicle_report(self.open_vehicle_report(), report)
            odometer = report.odometerKm
            if odometer is None:
                raise TransientEndpointState("TRIP_ODOMETER_UNAVAILABLE", "Vehicle mileage is unavailable")
            if previous is not None and previous.odometerKmAtObservation is not None:
                if odometer == previous.odometerKmAtObservation:
                    return replace(previous)
                if odometer < previous.odometerKmAtObservation:
                    raise TransientEndpointState(
                        "TRIP_ODOMETER_REGRESSED", "Vehicle mileage is older than the last paired reading"
                    )
            trip = self._read_latest_trip()
            if previous is not None and trip.tripEndedAtLocal <= previous.tripEndedAtLocal:
                raise TransientEndpointState(
                    "TRIP_NOT_UPDATED", "Volkswagen still shows the previous single trip"
                )
            return replace(trip, odometerKmAtObservation=odometer)

        with self.screen_session():
            return self.with_retries(read_pair, "TRIPS")

    def set_charging(self, desired: bool) -> VehicleData:
        with self.screen_session():
            self.launch()
            overview = self.open_overview()
            x, y = self.range_tile_center(overview)
            self.shell("input", "tap", str(x), str(y))
            time.sleep(self.detail_wait)
            detail = self.wait_for_charge_detail("vw-charge-action.xml")
            text = "\n".join(self.strings(detail))
            current = self.text_reports_active_charging(text)
            if current != desired:
                # A user or another automation can change the backend after
                # the first UI snapshot. Re-read immediately before resolving
                # and tapping the action button to narrow that race window.
                detail = self.wait_for_charge_detail(
                    "vw-charge-action-before-tap.xml"
                )
                text = "\n".join(self.strings(detail))
                current = self.text_reports_active_charging(text)
            if current != desired:
                labels = (
                    ("Laden starten", "Start charging")
                    if desired
                    else ("Laden stoppen", "Stop charging")
                )
                x, y = self.described_node_center_any(detail, labels)
                self.shell("input", "tap", str(x), str(y))
                time.sleep(8)
            result = self.with_retries(self._read, "ACTION_VERIFY")
            if desired and result.status != "C":
                if (
                    result.soc is not None
                    and result.targetSoc is not None
                    and result.soc >= result.targetSoc
                ):
                    raise RuntimeError(
                        "Volkswagen did not start charging; current SoC is at "
                        "or above the target charge level"
                    )
                raise RuntimeError("Volkswagen did not start charging")
            if not desired and result.status == "C":
                raise RuntimeError("Volkswagen did not stop charging")
            return result

    def set_climater(self, desired: bool) -> VehicleData:
        with self.screen_session():
            return self._set_climater(desired)

    def stop_climate(self) -> tuple[VehicleData, bool | None]:
        with self.screen_session():
            self.launch()
            panel = self.open_climate(require_temperature=False)

            def stopped(root: ET.Element, *, require_window: bool = False) -> bool:
                window = self.climate_function_active(root, "window_heating")
                air = self.climate_function_active(root, "air_conditioning")
                if (air is True or window is True or (require_window and window is None)
                        or self.climate_command_control(root, start=False) is not None):
                    return False
                return air is False or self.climate_command_control(root, start=True) is not None

            def ready(root: ET.Element) -> bool:
                return self.climate_command_control(root, start=False) is not None or stopped(root)

            # The overview can report air conditioning off while the dialog
            # still offers the shared Stop command.
            if not ready(panel):
                panel = self.wait_for_climate_ui(
                    "vw-climate-stop-panel.xml", ready,
                    "CLIMATE_ACTION_UNCONFIRMED",
                    "Volkswagen did not expose a stop control or confirm that climate is off",
                )
            window = self.climate_function_active(panel, "window_heating")
            stop = self.climate_command_control(panel, start=False)
            if stop is not None:
                x, y = self.node_center(stop)
                self.shell("input", "tap", str(x), str(y))
                panel = self.wait_for_climate_readback(
                    "vw-climate-stop-result.xml",
                    lambda root: stopped(root, require_window=window is not None),
                    "CLIMATE_ACTION_UNCONFIRMED",
                    "Volkswagen did not confirm that the climate functions stopped",
                )
                window = self.climate_function_active(panel, "window_heating")

            result = self.with_retries(self._read, "ACTION_VERIFY")
            result.climater = False  # Confirmed in the climate dialog.
            return result, window

    def _set_climater(self, desired: bool) -> VehicleData:
        self.launch()
        overview = self.open_overview()
        overview_text = "\n".join(self.strings(overview))
        current = self.parse_climater(overview_text)
        if current != desired:
            x, y = self.described_node_center_any(
                overview,
                ("Vorklimatisierung.", "Air conditioning.", "Climate control."),
            )
            self.shell("input", "tap", str(x), str(y))
            time.sleep(self.detail_wait)
            detail = self.dump_ui_with_overlay_recovery("vw-climate-action.xml")
            self.raise_for_rate_limit_state(detail)
            self.raise_for_lockout_state(detail)
            self.raise_for_climate_battery_prompt(detail)
            labels = ("Starten", "Start") if desired else ("Stoppen", "Stop")
            x, y = self.described_node_center_any(detail, labels)
            self.shell("input", "tap", str(x), str(y))
            # Wait for command feedback on this page before reading the
            # overview; a fixed delay does not establish completion.
            # Vehicle commands can outlast a normal navigation transition.
            deadline = time.monotonic() + max(self.ui_update_timeout, 45)
            expected = ("Stoppen", "Stopp", "Stop") if desired else ("Starten", "Start")
            while True:
                detail = self.dump_ui_with_overlay_recovery("vw-climate-action-result.xml")
                self.raise_for_rate_limit_state(detail)
                self.raise_for_lockout_state(detail)
                self.raise_for_climate_battery_prompt(detail)
                feedback = "\n".join(self.strings(detail))
                overview_confirmed = (
                    self.parse_locked(feedback) is not None
                    and self.parse_climater(feedback) is desired
                )
                if overview_confirmed or any(
                    node.attrib.get("enabled", "true") == "true"
                    and (node.attrib.get("clickable") == "true"
                         or node.attrib.get("class", "").endswith("Button"))
                    and any(self.text_matches_label(node.attrib.get(key, ""), label)
                            for key in ("text", "content-desc") for label in expected)
                    for node in detail.iter()
                ):
                    break
                if time.monotonic() >= deadline:
                    raise TransientEndpointState(
                        "CLIMATE_ACTION_UNCONFIRMED",
                        "Volkswagen did not confirm the requested climate state",
                    )
                time.sleep(.5)
        # The command can be acknowledged before the overview reflects
        # its result. Read back with a bounded wait, without tapping again.
        deadline = time.monotonic() + self.ui_update_timeout
        for attempt in range(3):
            result = self.with_retries(self._read, "ACTION_VERIFY")
            if result.climater is desired:
                return result
            if attempt == 2 or time.monotonic() >= deadline:
                break
            time.sleep(3)
        raise TransientEndpointState(
            "CLIMATE_ACTION_UNCONFIRMED",
            "Volkswagen did not confirm the requested climate state",
        )

    @classmethod
    def raise_for_climate_battery_prompt(cls, root: ET.Element) -> None:
        headings = (
            "activate air conditioning using battery",
            "klimatisierung über batterie aktivieren",
        )
        if any(value.casefold().rstrip("?").strip() in headings for value in cls.strings(root)):
            raise TransientEndpointState(
                "CLIMATE_BATTERY_CONFIRMATION_REQUIRED",
                "Volkswagen requires permission to use the battery. Enable "
                "climatisation-from-battery explicitly before retrying.",
            )

    @classmethod
    def climate_control(cls, root: ET.Element, resource: str) -> ET.Element | None:
        return next((
            node for node in cls.resource_nodes(root, resource)
            if node.attrib.get("enabled", "true") == "true"
            and node.attrib.get("clickable") == "true"
        ), None)

    @classmethod
    def climate_command_control(cls, root: ET.Element, *, start: bool) -> ET.Element | None:
        native = cls.climate_control(root, "/cta_start" if start else "/cta_stop")
        if native is not None:
            return native
        if not (cls.is_climate_panel(root) or cls.resource_nodes(root, "/design_bottom_sheet")):
            return None
        labels = ("start", "starten") if start else ("stop", "stopp", "stoppen")
        labelled = next((
            node for node in root.iter()
            if node.attrib.get("enabled", "true") == "true"
            and (node.attrib.get("clickable") == "true"
                 or node.attrib.get("class", "").endswith("Button"))
            and any(node.attrib.get(key, "").strip().casefold() in labels
                    for key in ("text", "content-desc"))
            and cls.node_center(node) is not None
        ), None)
        if labelled is not None:
            return labelled

        # Compose can expose the label only on a child of the clickable control.
        for container in cls.resource_nodes(root, "/cta_button_compose_view"):
            for button in reversed(list(container.iter())):
                if (button.attrib.get("clickable") == "true"
                        and button.attrib.get("enabled", "true") == "true"
                        and cls.node_center(button) is not None
                        and any(value.casefold() in labels for value in cls.strings(button))):
                    return button
        return None

    @classmethod
    def climate_function_active(cls, root: ET.Element, function: str) -> bool | None:
        # Visible toggles select the next start. Even a checked toggle is idle.
        if cls.resource_nodes(root, f"/{function}_toggle"):
            return False
        for node in cls.resource_nodes(root, f"/{function}_description"):
            text = node.attrib.get("text", "").strip().casefold()
            if re.match(r"^(?:active|activated|aktiv|aktiviert)\b", text):
                return True
            if text in ("off", "aus"):
                return False
        return None

    @classmethod
    def battery_climate_switch(cls, root: ET.Element) -> ET.Element | None:
        return next((
            node for node in cls.resource_nodes(root, cls.BATTERY_CLIMATE_SWITCH)
            if node.attrib.get("checkable") == "true"
            and node.attrib.get("checked") in ("true", "false")
        ), None)

    @classmethod
    def is_climate_panel(cls, root: ET.Element) -> bool:
        labels = {label.casefold() for label in cls.CLIMATE_SETTINGS_LABELS}
        return bool(cls.resource_nodes(root, "/clima_compose_view")
                    or cls.resource_nodes(root, "/window_heating_title")) and any(
            value.casefold() in labels for value in cls.strings(root)
        )

    def wait_for_climate_ui(
        self, remote_name: str, ready: Callable[[ET.Element], bool],
        reason: str, message: str, *, timeout: float | None = None,
    ) -> ET.Element:
        deadline = time.monotonic() + (self.ui_update_timeout if timeout is None else timeout)
        while True:
            root = self.dump_ui_with_overlay_recovery(remote_name)
            self.raise_for_rate_limit_state(root)
            self.raise_for_lockout_state(root)
            self.raise_for_climate_battery_prompt(root)
            if ready(root):
                return root
            if time.monotonic() >= deadline:
                raise TransientEndpointState(reason, message)
            time.sleep(0.5)

    def wait_for_climate_readback(
        self, remote_name: str, confirmed: Callable[[ET.Element], bool],
        reason: str, message: str,
    ) -> ET.Element:
        reopened = False

        def verify(root: ET.Element) -> bool:
            nonlocal reopened
            if confirmed(root):
                return True
            if (reopened or self.is_climate_panel(root)
                    or self.resource_nodes(root, "/design_bottom_sheet")
                    or self.resource_nodes(root, "/window_heating_title")
                    or self.climate_function_active(root, "window_heating") is not None
                    or self.climate_function_active(root, "air_conditioning") is not None):
                return False
            # The overview cannot confirm window heating. Reopen for readback
            # at most once without resending the command.
            try:
                self.range_tile_center(root)
                x, y = self.described_node_center_any(root, self.CLIMATE_TILE_LABELS)
            except RuntimeError:
                return False
            reopened = True
            self.shell("input", "tap", str(x), str(y))
            return False

        return self.wait_for_climate_ui(
            remote_name, verify, reason, message, timeout=max(self.ui_update_timeout, 45),
        )

    def tap_climate_control(self, root: ET.Element, resource: str) -> None:
        node = self.climate_control(root, resource)
        if node is None:
            raise TransientEndpointState(
                "CLIMATE_CONTROL_UNAVAILABLE",
                "Volkswagen did not expose the requested climate control",
            )
        x, y = self.node_center(node)
        self.shell("input", "tap", str(x), str(y))

    @classmethod
    def climate_switch_selected(cls, root: ET.Element, resource: str) -> bool | None:
        node = cls.climate_control(root, resource)
        if node is None or node.attrib.get("checked") not in ("true", "false"):
            return None
        return node.attrib["checked"] == "true"

    def set_window_heating(self, desired: bool, with_climatisation: bool = False) -> bool:
        with self.screen_session():
            self.launch()
            panel = self.open_climate(require_temperature=False)
            if any(self.climate_function_active(panel, name) is None for name in (
                "window_heating", "air_conditioning",
            )):
                panel = self.wait_for_climate_ui(
                    "vw-window-heating-panel.xml",
                    lambda root: self.climate_function_active(root, "window_heating") is not None
                    and self.climate_function_active(root, "air_conditioning") is not None,
                    "WINDOW_HEATING_UNAVAILABLE",
                    "Volkswagen did not expose the manual window heating and air conditioning states",
                )
            current = self.climate_function_active(panel, "window_heating")
            air = self.climate_function_active(panel, "air_conditioning")
            if current is desired and (not desired or air is with_climatisation):
                return current
            if air and (not desired or not with_climatisation):
                raise TransientEndpointState(
                    "WINDOW_HEATING_REQUIRES_SHARED_STOP",
                    "Volkswagen cannot isolate this window heating operation while air conditioning is active",
                )
            if desired:
                # Select the window heater first so the dialog always has at
                # least one selected function before Start.
                for resource, selected in (
                    ("/window_heating_toggle", True),
                    ("/air_conditioning_toggle", with_climatisation),
                ):
                    if (resource == "/window_heating_toggle" and current) or (
                        resource == "/air_conditioning_toggle" and air
                    ):
                        continue
                    selection = self.climate_switch_selected(panel, resource)
                    if selection is None:
                        raise TransientEndpointState(
                            "CLIMATE_CONTROL_UNAVAILABLE",
                            "Volkswagen did not expose the requested climate switch state",
                        )
                    if selection is selected:
                        continue
                    self.tap_climate_control(panel, resource)
                    panel = self.wait_for_climate_ui(
                        "vw-window-heating-selection.xml",
                        lambda root: self.climate_switch_selected(root, resource) is selected,
                        "WINDOW_HEATING_SELECTION_UNCONFIRMED",
                        "Volkswagen did not confirm the window heating start selection",
                    )
                self.tap_climate_control(panel, "/cta_start")
            else:
                self.tap_climate_control(panel, "/cta_stop")

            expected_air = desired and with_climatisation
            self.wait_for_climate_readback(
                "vw-window-heating-result.xml",
                lambda root: self.climate_function_active(root, "window_heating") is desired
                and self.climate_function_active(root, "air_conditioning") is expected_air,
                "WINDOW_HEATING_UNCONFIRMED",
                "Volkswagen did not confirm the requested window heating state",
            )
            return desired

    def open_battery_climate_settings(self, panel: ET.Element) -> ET.Element:
        x, y = self.described_node_center_any(panel, self.CLIMATE_SETTINGS_LABELS)
        self.shell("input", "tap", str(x), str(y))
        return self.wait_for_climate_ui(
            "vw-climate-battery-settings.xml",
            lambda root: self.battery_climate_switch(root) is not None,
            "CLIMATE_BATTERY_OPTION_UNAVAILABLE",
            "Volkswagen did not expose the setting for climatisation from battery",
        )

    def set_climatisation_from_battery(self, desired: bool) -> bool:
        with self.screen_session():
            self.launch()
            panel = self.open_climate(require_temperature=False)
            settings = self.open_battery_climate_settings(panel)
            selected = self.battery_climate_switch(settings)
            assert selected is not None
            if (selected.attrib["checked"] == "true") is desired:
                return desired
            self.tap_climate_control(settings, self.BATTERY_CLIMATE_SWITCH)
            settings = self.wait_for_climate_ui(
                "vw-climate-battery-save.xml",
                lambda root: self.climate_switch_selected(root, self.BATTERY_CLIMATE_SWITCH)
                is desired and self.climate_control(root, self.BATTERY_CLIMATE_SAVE) is not None,
                "CLIMATE_BATTERY_SELECTION_UNCONFIRMED",
                "Volkswagen did not confirm the new battery setting or offer to save it",
            )
            self.tap_climate_control(settings, self.BATTERY_CLIMATE_SAVE)
            panel = self.wait_for_climate_ui(
                "vw-climate-battery-saved.xml",
                lambda root: self.battery_climate_switch(root) is None
                and self.is_climate_panel(root),
                "CLIMATE_BATTERY_SAVE_UNCONFIRMED",
                "Volkswagen did not return to the climate dialog after saving",
                timeout=max(self.ui_update_timeout, 45),
            )
            saved = self.open_battery_climate_settings(panel)
            saved_switch = self.battery_climate_switch(saved)
            assert saved_switch is not None
            if (saved_switch.attrib["checked"] == "true") is not desired:
                raise TransientEndpointState(
                    "CLIMATE_BATTERY_SAVE_UNCONFIRMED",
                    "Volkswagen did not persist the requested battery setting",
                )
            return desired

    @staticmethod
    def checked_nodes(root: ET.Element) -> list[ET.Element]:
        nodes = [
            node
            for node in root.iter()
            if node.attrib.get("checkable") == "true"
            and node.attrib.get("clickable") == "true"
        ]
        unique: dict[str, ET.Element] = {}
        for node in nodes:
            unique[node.attrib.get("bounds", "")] = node
        return sorted(
            unique.values(),
            key=lambda node: VolkswagenReader.node_center(node) or (0, 0),
        )

    @classmethod
    def checked_node_near_labels(
        cls, root: ET.Element, labels: tuple[str, ...]
    ) -> ET.Element:
        label_centers: list[tuple[int, int]] = []
        for node in root.iter():
            text = " ".join(
                (
                    node.attrib.get("text", ""),
                    node.attrib.get("content-desc", ""),
                )
            ).casefold()
            if not any(label.casefold() in text for label in labels):
                continue
            center = cls.node_center(node)
            if center:
                label_centers.append(center)
        switches = cls.checked_nodes(root)
        if not label_centers or not switches:
            raise RuntimeError(
                f"Volkswagen climate option not found: {' / '.join(labels)}"
            )
        return min(
            switches,
            key=lambda node: min(
                abs((cls.node_center(node) or (0, 0))[1] - label[1])
                for label in label_centers
            ),
        )

    def wait_for_checked_option(
        self,
        remote_name: str,
        labels: tuple[str, ...],
        desired: bool | None = None,
    ) -> tuple[ET.Element, ET.Element]:
        deadline = time.monotonic() + self.ui_update_timeout
        while True:
            root = self.dump_ui(remote_name)
            try:
                node = self.checked_node_near_labels(root, labels)
                if desired is None or (
                    node.attrib.get("checked") == "true"
                ) == desired:
                    return root, node
            except RuntimeError:
                pass
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"Volkswagen climate option not found or not updated: "
                    f"{' / '.join(labels)}"
                )
            time.sleep(0.5)

    def open_climate(self, *, require_temperature: bool = True) -> ET.Element:
        overview = self.open_overview(self.CLIMATE_TILE_LABELS)
        x, y = self.described_node_center_any(overview, self.CLIMATE_TILE_LABELS)
        self.shell("input", "tap", str(x), str(y))
        deadline = time.monotonic() + self.ui_update_timeout
        while True:
            root = self.dump_ui("vw-climate.xml")
            self.raise_for_rate_limit_state(root)
            self.raise_for_lockout_state(root)
            self.raise_for_climate_battery_prompt(root)
            if not require_temperature and (
                self.is_climate_panel(root)
                or self.climate_command_control(root, start=False) is not None
                or self.climate_command_control(root, start=True) is not None
            ):
                return root
            try:
                self.parse_target_temperature(root)
                return root
            except RuntimeError:
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        "Volkswagen climate page did not finish loading"
                    )
                time.sleep(0.5)

    @classmethod
    def departure_time_rows(
        cls, root: ET.Element
    ) -> list[tuple[ET.Element, dict[str, object]]]:
        rows: list[tuple[ET.Element, dict[str, object]]] = []
        weekday = re.compile(
            r"Montag|Dienstag|Mittwoch|Donnerstag|Freitag|Samstag|Sonntag|"
            r"Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday",
            re.IGNORECASE,
        )
        for row in root.iter():
            if row.attrib.get("clickable") != "true":
                continue
            values = cls.strings(row)
            time_value = next(
                (value for value in values if re.fullmatch(r"\d{1,2}:\d{2}", value)),
                "",
            )
            if not time_value:
                continue
            day_value = next((value for value in values if weekday.fullmatch(value)), "")
            switches: list[ET.Element] = []
            switch_bounds: set[str] = set()
            for switch in cls.checked_nodes(row):
                bounds = switch.attrib.get("bounds", "")
                if bounds and bounds in switch_bounds:
                    continue
                switch_bounds.add(bounds)
                switches.append(switch)
            rows.append(
                (
                    row,
                    {
                        "index": len(rows) + 1,
                        "time": time_value,
                        "day": day_value,
                        "enabled": (
                            switches[0].attrib.get("checked") == "true"
                            if switches
                            else None
                        ),
                    },
                )
            )
        return rows

    @classmethod
    def parse_departure_times(cls, root: ET.Element) -> list[dict[str, object]]:
        return [value for _row, value in cls.departure_time_rows(root)]

    def open_departure_times(
        self, require_rows: bool = False, recover_once: bool = False
    ) -> ET.Element:
        attempts = 2 if recover_once else 1
        for attempt in range(attempts):
            overview = self.open_overview(("Abfahrtszeiten.", "Departure times."))
            _overview, (x, y) = self.find_overview_element(
                overview,
                ("Abfahrtszeiten.", "Departure times."),
                "departureTimesTile",
            )
            self.shell("input", "tap", str(x), str(y))
            deadline = time.monotonic() + self.ui_update_timeout
            last_root: ET.Element | None = None
            header_visible = False
            while True:
                last_root = self.dump_ui_with_overlay_recovery("vw-departures.xml")
                if self.departure_time_rows(last_root):
                    return last_root
                text = "\n".join(self.strings(last_root))
                header_visible = bool(
                    re.search(r"Abfahrtszeiten|Departure times", text, re.IGNORECASE)
                )
                if time.monotonic() >= deadline:
                    if header_visible and not require_rows:
                        return last_root
                    break
                time.sleep(0.5)
            if attempt + 1 < attempts:
                LOG.warning(
                    "Volkswagen departure-time rows missing; restarting app once"
                )
                self.shell("am", "force-stop", self.package)
                time.sleep(1)
        raise RuntimeError("Volkswagen departure-times page did not expose rows")

    def open_departure_time_editor(self, index: int) -> ET.Element:
        root = self.open_departure_times(require_rows=True, recover_once=True)
        return self.open_departure_time_editor_from_list(root, index)

    def open_departure_time_editor_from_list(
        self, root: ET.Element, index: int
    ) -> ET.Element:
        rows = self.departure_time_rows(root)
        if not 1 <= index <= len(rows):
            raise ValueError(f"departure-time index must be between 1 and {len(rows)}")
        center = self.node_center(rows[index - 1][0])
        if center is None:
            raise RuntimeError("Volkswagen departure-time row has no geometry")
        self.shell("input", "tap", str(center[0]), str(center[1]))
        deadline = time.monotonic() + self.ui_update_timeout
        while True:
            editor = self.dump_ui_with_overlay_recovery("vw-departure-editor.xml")
            if self.resource_nodes(editor, "/time_picker"):
                return editor
            if time.monotonic() >= deadline:
                raise RuntimeError("Volkswagen departure-time editor did not open")
            time.sleep(0.5)

    @classmethod
    def read_departure_time_editor(
        cls, index: int, root: ET.Element
    ) -> dict[str, object]:
        inputs = sorted(
            cls.resource_nodes(root, "/numberpicker_input"),
            key=lambda node: (cls.node_center(node) or (0, 0))[0],
        )
        if len(inputs) < 2:
            raise RuntimeError("Volkswagen departure-time picker not found")
        try:
            hour = int(inputs[0].attrib.get("text", ""))
            minute = int(inputs[1].attrib.get("text", ""))
        except ValueError as exc:
            raise RuntimeError("Volkswagen departure-time value not readable") from exc
        weekdays = [
            name
            for name, suffix in cls.DEPARTURE_WEEKDAYS.items()
            if (
                (nodes := cls.resource_nodes(root, suffix))
                and nodes[0].attrib.get("selected") == "true"
            )
        ]
        repeat_nodes = cls.resource_nodes(root, "/cta_repeat")
        charging_nodes = cls.resource_nodes(root, "/cta_charging")
        climate_nodes = cls.resource_nodes(root, "/cta_clima")
        preferred_nodes = cls.resource_nodes(root, "/layout_preferred_times")
        preferred_active_nodes = cls.resource_nodes(
            root, "/preferred_times_active_label"
        )
        return {
            "index": index,
            "time": f"{hour:02d}:{minute:02d}",
            "weekdays": weekdays,
            "repeat": (
                repeat_nodes[0].attrib.get("checked") == "true"
                if repeat_nodes
                else None
            ),
            "charging": (
                charging_nodes[0].attrib.get("checked") == "true"
                if charging_nodes
                else None
            ),
            "climate": (
                climate_nodes[0].attrib.get("checked") == "true"
                if climate_nodes
                else None
            ),
            "preferredTimesAvailable": bool(preferred_nodes),
            "preferredTimesActive": (
                preferred_active_nodes[0].attrib.get("visible-to-user") == "true"
                if preferred_active_nodes
                else None
            ),
        }

    def _read_details(self) -> DetailData:
        result = DetailData(
            departureTimes=[],
            warnings=[],
            reportItems=[],
            capabilities={},
            observedAt=datetime.now().astimezone().isoformat(timespec="seconds"),
        )

        result.sectionErrors = {}
        sections = (
            ("climate", self.read_climate_section),
            ("report", self.read_report_section),
            ("departures", self.read_departure_section),
        )
        for name, read in sections:
            try:
                read(result)
            except TransientEndpointState as exc:
                if exc.reason == "APP_INTERACTION_REQUIRED":
                    raise
                result.sectionErrors[name] = exc.reason
            except (ActionPriority, UsageLimit):
                raise
            except (RuntimeError, ValueError) as exc:
                category = self.error_category(exc)
                if category in ("ADB", "RATE_LIMIT"):
                    raise
                result.sectionErrors[name] = category
        if len(result.sectionErrors) == len(sections):
            raise TransientEndpointState("UI_PARSE", "No detail section could be read")
        if result.sectionErrors:
            LOG.warning("Partial details: %s", result.sectionErrors)
        return result

    def read_climate_section(self, result: DetailData) -> None:
        self.launch()
        climate = self.open_climate()
        result.targetTemperatureC = self.parse_target_temperature(climate)
        result.capabilities["climate.target-temperature"] = True
        result.windowHeatingActive = self.climate_function_active(climate, "window_heating")
        result.capabilities["climate.window-heating"] = result.windowHeatingActive is not None
        x, y = self.described_node_center_any(climate, ("Einstellungen", "Settings"))
        self.shell("input", "tap", str(x), str(y))
        time.sleep(self.detail_wait)
        settings = self.dump_ui("vw-climate-settings.xml")
        battery_switch = self.battery_climate_switch(settings)
        if battery_switch is not None:
            result.climatisationFromBattery = battery_switch.attrib["checked"] == "true"
        result.capabilities["climate.climatisation-from-battery"] = battery_switch is not None
        try:
            result.automaticWindowHeating = self.option_state(
                settings,
                ("Automatische Scheibenheizung", "Automatic window heating"),
            )
        except RuntimeError:
            switches = self.checked_nodes(settings)
            if battery_switch is None and len(switches) >= 2:
                result.automaticWindowHeating = (
                    switches[1].attrib.get("checked") == "true"
                )
        result.capabilities["climate.automatic-window-heating"] = (
            result.automaticWindowHeating is not None
        )
        try:
            zone_center = self.described_node_center_any(settings, ("Zonen", "Zones"))
        except RuntimeError:
            # Some vehicles expose climate settings without any zone controls.
            zones = None
        else:
            self.shell("input", "tap", str(zone_center[0]), str(zone_center[1]))
            time.sleep(self.detail_wait)
            zones = self.dump_ui("vw-climate-zones.xml")
        for attribute, capability, labels in (
            ("climateZoneFrontLeft", "climate.zone-front-left", ("Vorne links", "Front left")),
            ("climateZoneFrontRight", "climate.zone-front-right", ("Vorne rechts", "Front right")),
        ):
            try:
                if zones is not None:
                    setattr(result, attribute, self.option_state(zones, labels))
            except RuntimeError:
                pass
            result.capabilities[capability] = getattr(result, attribute) is not None

    def read_report_section(self, result: DetailData) -> None:
        report = self.open_vehicle_report()
        self.parse_vehicle_report(report, result)
        self.collect_battery_health(report, result)

    def read_departure_section(self, result: DetailData) -> None:
        self.launch()
        departure = self.open_departure_times()
        result.departureTimes = self.parse_departure_times(departure)
        departure_text = "\n".join(self.strings(departure))
        result.capabilities["departure-times.read"] = True
        result.capabilities["departure-times.write"] = bool(result.departureTimes)
        result.capabilities["departure-times.enabled-write"] = bool(
            result.departureTimes
        )
        result.capabilities["departure-times.editor-write"] = bool(
            result.departureTimes
        )
        result.capabilities["departure-times.charging-locations"] = not bool(
            re.search(
                r"Legen Sie zuerst.*Ladeorte|first.*charging locations?",
                departure_text,
                re.IGNORECASE | re.DOTALL,
            )
        )

    @classmethod
    def tab_center(cls, root: ET.Element, labels: tuple[str, ...]) -> tuple[int, int]:
        # Only the navigation tab, never a service request or the vehicle card.
        tabs = {label.casefold() for label in labels}
        for node in root.iter():
            if any(node.get(key, "").strip().casefold() in tabs for key in ("text", "content-desc")):
                center = cls.node_center(node)
                if center:
                    return center
        raise RuntimeError(f"Volkswagen tab not found: {labels[0]}")

    def report_from_service_tab(self, overview: ET.Element) -> tuple[int, int]:
        x, y = self.tab_center(overview, self.SERVICE_TAB_LABELS)
        self.shell("input", "tap", str(x), str(y))
        time.sleep(self.detail_wait)
        deadline = time.monotonic() + self.ui_update_timeout
        while True:
            service = self.dump_ui_with_overlay_recovery("vw-service.xml")
            self.raise_for_rate_limit_state(service)
            self.raise_for_lockout_state(service)
            self.raise_for_overview_interaction(service)
            try:
                return self.vehicle_report_center(service)
            except RuntimeError:
                if time.monotonic() >= deadline:
                    raise TransientEndpointState(
                        "VEHICLE_REPORT_UNAVAILABLE", "No vehicle health report on Service tab"
                    ) from None
                time.sleep(0.5)

    def open_vehicle_report(self) -> ET.Element:
        self.launch()
        overview = self.open_overview(self.VEHICLE_REPORT_LABELS + self.SERVICE_TAB_LABELS)
        try:
            x, y = self.vehicle_report_center(overview)
        except RuntimeError:
            x, y = self.report_from_service_tab(overview)
        self.shell("input", "tap", str(x), str(y))
        time.sleep(self.detail_wait)
        deadline = time.monotonic() + self.ui_update_timeout
        while True:
            report = self.dump_ui("vw-report.xml")
            self.raise_for_rate_limit_state(report)
            self.raise_for_lockout_state(report)
            if self.is_vehicle_report_page(report):
                return report
            text = "\n".join(self.strings(report)).casefold()
            if not any(label.casefold() in text for label in self.VEHICLE_REPORT_LABELS):
                raise RuntimeError("Volkswagen vehicle health report did not open")
            if time.monotonic() >= deadline:
                raise TransientEndpointState(
                    "VEHICLE_REPORT_NOT_READY",
                    "Volkswagen vehicle health report is open but contains no data",
                )
            time.sleep(0.5)

    def read_details(self) -> DetailData:
        with self.screen_session():
            return self.with_retries(self._read_details, "DETAILS")

    def get_departure_time_settings(self, index: int) -> dict[str, object]:
        with self.screen_session():
            root = self.open_departure_time_editor(index)
            return self.read_departure_time_editor(index, root)

    def set_target_temperature(self, desired: float) -> float:
        desired = round(desired * 2) / 2
        if desired < 15.5 or desired > 30:
            raise ValueError("Target temperature must be between 15.5 and 30 °C")
        with self.screen_session():
            self.launch()
            climate = self.open_climate()
            current = self.parse_target_temperature(climate)
            while current != desired:
                next_value = current + (0.5 if desired > current else -0.5)
                x, y = self.temperature_value_center(climate, next_value)
                self.shell("input", "tap", str(x), str(y))
                climate = self.wait_for_target_temperature(
                    next_value, "vw-climate-adjust.xml"
                )
                current = next_value
            verify = self.parse_target_temperature(climate)
            if verify != desired:
                raise RuntimeError("Volkswagen target temperature verification failed")
            return desired

    def set_climate_option(self, option: str, desired: bool) -> bool:
        option_spec = {
            "automatic-window-heating": (
                "settings",
                ("Automatische Scheibenheizung", "Automatic window heating"),
            ),
            "zone-front-left": (
                "zones",
                ("Vorne links", "Front left"),
            ),
            "zone-front-right": (
                "zones",
                ("Vorne rechts", "Front right"),
            ),
        }
        if option not in option_spec:
            raise KeyError(option)
        page, labels = option_spec[option]
        with self.screen_session():
            self.launch()
            climate = self.open_climate()
            x, y = self.described_node_center_any(
                climate, ("Einstellungen", "Settings")
            )
            self.shell("input", "tap", str(x), str(y))
            if page == "zones":
                _root, (x, y) = self.wait_for_described_node(
                    "vw-option-settings.xml", ("Zonen", "Zones")
                )
                self.shell("input", "tap", str(x), str(y))
                _root, switch = self.wait_for_checked_option(
                    "vw-option-zones.xml", labels
                )
            else:
                _root, switch = self.wait_for_checked_option(
                    "vw-option-settings.xml", labels
                )
            current = switch.attrib.get("checked") == "true"
            if current != desired:
                center = self.node_center(switch)
                assert center is not None
                self.shell("input", "tap", str(center[0]), str(center[1]))
                _root, verify = self.wait_for_checked_option(
                    "vw-option-verify.xml", labels, desired
                )
            return desired

    def wait_for_departure_times(
        self, remote_name: str, timeout: float | None = None
    ) -> ET.Element:
        deadline = time.monotonic() + (
            self.ui_update_timeout if timeout is None else timeout
        )
        while True:
            root = self.dump_ui_with_overlay_recovery(remote_name)
            if self.departure_time_rows(root):
                return root
            if time.monotonic() >= deadline:
                raise RuntimeError("Volkswagen departure-times update did not finish")
            time.sleep(0.5)

    def wait_for_departure_editor(self, remote_name: str) -> ET.Element:
        deadline = time.monotonic() + self.ui_update_timeout
        while True:
            root = self.dump_ui_with_overlay_recovery(remote_name)
            if len(self.resource_nodes(root, "/numberpicker_input")) >= 2:
                return root
            if time.monotonic() >= deadline:
                raise RuntimeError("Volkswagen departure-time editor did not finish")
            time.sleep(0.5)

    @classmethod
    def departure_editor_save_center(
        cls, root: ET.Element
    ) -> tuple[int, int]:
        save_labels = {label.casefold() for label in cls.DEPARTURE_SAVE_LABELS}
        for toolbar in cls.resource_nodes(root, "/toolbar"):
            candidates: list[tuple[int, int]] = []
            for node in toolbar.iter():
                values = (
                    node.attrib.get("text", "").strip(),
                    node.attrib.get("content-desc", "").strip(),
                )
                if not any(value.casefold() in save_labels for value in values):
                    continue
                center = cls.node_center(node)
                if center is not None:
                    candidates.append(center)
            if candidates:
                return max(candidates, key=lambda center: center[0])
        raise RuntimeError("Volkswagen departure-time save action not found")

    def wait_for_departure_save_action(
        self, remote_name: str
    ) -> tuple[ET.Element, tuple[int, int]]:
        deadline = time.monotonic() + self.ui_update_timeout
        while True:
            root = self.dump_ui_with_overlay_recovery(remote_name)
            try:
                return root, self.departure_editor_save_center(root)
            except RuntimeError:
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        "Volkswagen departure-time save action did not appear"
                    )
                time.sleep(0.5)

    def wait_for_departure_save_completion(
        self, remote_name: str, timeout: float = 45
    ) -> ET.Element:
        deadline = time.monotonic() + timeout
        pin_submitted = False
        while True:
            root = self.dump_ui_with_overlay_recovery(remote_name)
            self.raise_for_lockout_state(root)
            if self.departure_time_rows(root):
                return root
            text = "\n".join(self.strings(root))
            if any(
                label.casefold() in text.casefold()
                for label in self.DEPARTURE_SAVE_FAILURE_LABELS
            ):
                raise RuntimeError("Volkswagen departure-time save failed")
            if re.search(r"S-?PIN", text, re.IGNORECASE):
                if not self.spin:
                    raise RuntimeError(
                        "VW_SPIN is required to save this departure time"
                    )
                if not pin_submitted:
                    try:
                        x, y = self.editable_node_center(root)
                    except RuntimeError:
                        pass
                    else:
                        self.shell("input", "tap", str(x), str(y))
                        self.shell("input", "text", self.spin)
                        pin_submitted = True
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    "Volkswagen departure-time save did not finish"
                )
            time.sleep(0.5)

    def set_departure_time_enabled(
        self, index: int, desired: bool
    ) -> dict[str, object]:
        with self.screen_session():
            self.launch()
            root = self.open_departure_times(require_rows=True, recover_once=True)
            rows = self.departure_time_rows(root)
            if not 1 <= index <= len(rows):
                raise ValueError(
                    f"departure-time index must be between 1 and {len(rows)}"
                )
            row, current = rows[index - 1]
            switches = self.checked_nodes(row)
            if not switches:
                raise RuntimeError("Volkswagen departure-time switch not found")
            switch = switches[0]
            if current["enabled"] is not desired:
                center = self.node_center(switch)
                if center is None:
                    raise RuntimeError("Volkswagen departure-time switch has no geometry")
                self.shell("input", "tap", str(center[0]), str(center[1]))
                root = self.wait_for_departure_times("vw-departure-enabled-verify.xml")
                current = self.departure_time_rows(root)[index - 1][1]
            if current["enabled"] is not desired:
                raise RuntimeError("Volkswagen departure-time enable verification failed")
            return current

    def adjust_number_picker_value(
        self,
        root: ET.Element,
        input_index: int,
        desired: int,
        modulus: int,
        step: int = 1,
    ) -> ET.Element:
        if desired % step:
            raise ValueError(f"picker value must use increments of {step}")
        for attempt in range(modulus // step + 2):
            inputs = sorted(
                self.resource_nodes(root, "/numberpicker_input"),
                key=lambda node: (self.node_center(node) or (0, 0))[0],
            )
            if input_index >= len(inputs):
                raise RuntimeError("Volkswagen departure-time picker not found")
            input_node = inputs[input_index]
            try:
                current = int(input_node.attrib.get("text", ""))
            except ValueError as exc:
                raise RuntimeError(
                    "Volkswagen departure-time picker value not readable"
                ) from exc
            if current == desired:
                return root
            input_center = self.node_center(input_node)
            if input_center is None:
                raise RuntimeError("Volkswagen departure-time picker has no geometry")
            forward = (desired - current) % modulus
            backward = (current - desired) % modulus
            desired_direction = 1 if forward <= backward else -1
            x, y = input_center
            start_y = y + (120 * desired_direction)
            end_y = y - (120 * desired_direction)
            self.shell(
                "input", "swipe", str(x), str(start_y), str(x), str(end_y), "500"
            )
            updated = self.wait_for_departure_editor(
                f"vw-departure-picker-{input_index}-{attempt}.xml"
            )
            updated_inputs = sorted(
                self.resource_nodes(updated, "/numberpicker_input"),
                key=lambda node: (self.node_center(node) or (0, 0))[0],
            )
            try:
                new_value = int(updated_inputs[input_index].attrib.get("text", ""))
            except (IndexError, ValueError) as exc:
                raise RuntimeError(
                    "Volkswagen departure-time picker update not readable"
                ) from exc
            if new_value != (current + desired_direction * step) % modulus:
                raise RuntimeError(
                    f"Volkswagen departure-time picker did not move by {step}"
                )
            root = updated
        raise RuntimeError("Volkswagen departure-time picker adjustment failed")

    def set_departure_time_value(
        self, index: int, kind: str, value: str
    ) -> dict[str, object]:
        if kind == "time":
            if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
                raise ValueError("time must use HH:MM in 24-hour format")
            if int(value[-2:]) % 5:
                raise ValueError("time minutes must use five-minute increments")
        elif kind == "weekdays":
            requested_weekdays = {
                item.strip().casefold() for item in value.split(",") if item.strip()
            }
            unknown = requested_weekdays - self.DEPARTURE_WEEKDAYS.keys()
            if unknown or not requested_weekdays:
                raise ValueError(
                    "weekdays must contain one or more of "
                    f"{list(self.DEPARTURE_WEEKDAYS)}"
                )
        elif kind in ("repeat", "charging", "climate"):
            desired_boolean = value.casefold() in ("1", "true", "on")
        else:
            raise KeyError(kind)

        with self.screen_session():
            self.launch()
            root = self.open_departure_time_editor(index)
            current = self.read_departure_time_editor(index, root)
            if (
                (kind == "time" and current["time"] == value)
                or (
                    kind == "weekdays"
                    and set(current["weekdays"]) == requested_weekdays
                )
                or (
                    kind in ("repeat", "charging", "climate")
                    and current[kind] is desired_boolean
                )
            ):
                return current
            if kind == "time" and current["time"] != value:
                desired_hour, desired_minute = (int(part) for part in value.split(":"))
                root = self.adjust_number_picker_value(root, 0, desired_hour, 24)
                root = self.adjust_number_picker_value(root, 1, desired_minute, 60, 5)
            elif kind == "weekdays":
                for weekday, suffix in self.DEPARTURE_WEEKDAYS.items():
                    root = self.wait_for_departure_editor(
                        "vw-departure-weekdays-current.xml"
                    )
                    nodes = self.resource_nodes(root, suffix)
                    if not nodes:
                        raise RuntimeError(
                            f"Volkswagen departure weekday control not found: {weekday}"
                        )
                    selected = nodes[0].attrib.get("selected") == "true"
                    desired = weekday in requested_weekdays
                    if selected != desired:
                        center = self.node_center(nodes[0])
                        if center is None:
                            raise RuntimeError(
                                "Volkswagen departure weekday has no geometry"
                            )
                        self.shell("input", "tap", str(center[0]), str(center[1]))
            elif (
                kind in ("repeat", "charging", "climate")
                and current[kind] is not desired_boolean
            ):
                resource = {
                    "repeat": "/cta_repeat",
                    "charging": "/cta_charging",
                    "climate": "/cta_clima",
                }[kind]
                nodes = self.resource_nodes(root, resource)
                if not nodes:
                    raise RuntimeError(
                        f"Volkswagen departure {kind} switch not found"
                    )
                center = self.node_center(nodes[0])
                if center is None:
                    raise RuntimeError(
                        f"Volkswagen departure {kind} switch has no geometry"
                    )
                self.shell("input", "tap", str(center[0]), str(center[1]))

            root = self.wait_for_departure_editor("vw-departure-edit-verify.xml")
            result = self.read_departure_time_editor(index, root)
            if kind == "time":
                expected: object = value
            elif kind == "weekdays":
                expected = sorted(requested_weekdays)
            else:
                expected = desired_repeat
            actual: object = (
                sorted(result["weekdays"]) if kind == "weekdays" else result[kind]
            )
            if actual != expected:
                raise RuntimeError(f"Volkswagen departure-time {kind} verification failed")

            # Volkswagen 4.3.2 changes the toolbar from Back to Cancel/Save only
            # after the editor state becomes dirty. The first clickable toolbar
            # item is then Cancel, so select the localized Save action explicitly.
            _save_root, save_center = self.wait_for_departure_save_action(
                "vw-departure-save-action.xml"
            )
            self.shell("input", "tap", str(save_center[0]), str(save_center[1]))
            try:
                saved = self.wait_for_departure_save_completion(
                    "vw-departure-saved.xml", max(self.ui_update_timeout, 45)
                )
            except RuntimeError as exc:
                if str(exc) != "Volkswagen departure-time save did not finish":
                    raise
                LOG.warning(
                    "Volkswagen departure-time list stayed empty after save; "
                    "restarting app once before persistence verification"
                )
                self.shell("am", "force-stop", self.package)
                time.sleep(1)
                saved = self.open_departure_times(require_rows=True)
            # Re-open the editor to verify that the app persisted the change.
            verify = self.open_departure_time_editor_from_list(saved, index)
            persisted = self.read_departure_time_editor(index, verify)
            persisted_actual: object = (
                sorted(persisted["weekdays"])
                if kind == "weekdays"
                else persisted[kind]
            )
            if persisted_actual != expected:
                raise RuntimeError(
                    f"Volkswagen departure-time {kind} persistence verification failed"
                )
            return persisted

    @staticmethod
    def percentage_value(node: ET.Element) -> int | None:
        value = node.attrib.get("text", "").strip()
        match = re.fullmatch(r"(\d{1,3})\s*%", value)
        return int(match.group(1)) if match else None

    @classmethod
    def setting_values(cls, root: ET.Element) -> list[tuple[ET.Element, int]]:
        values: list[tuple[ET.Element, int]] = []
        for node in cls.resource_nodes(root, "/value"):
            value = cls.percentage_value(node)
            if value is not None:
                values.append((node, value))
        return sorted(
            values,
            key=lambda item: (cls.node_center(item[0]) or (0, 0))[1],
        )

    def wait_for_settings_values(
        self, remote_name: str, minimum: int = 1, *, allow_reduced_ac: bool = False
    ) -> ET.Element:
        deadline = time.monotonic() + self.ui_update_timeout
        while True:
            root = self.dump_ui_with_overlay_recovery(remote_name)
            if len(self.setting_values(root)) >= minimum:
                return root
            if allow_reduced_ac:
                # Some PHEVs expose the AC switch without a target SoC slider.
                try:
                    self.checked_node_near_labels(root, self.REDUCED_AC_LABELS)
                except RuntimeError:
                    pass
                else:
                    return root
            if time.monotonic() >= deadline:
                raise RuntimeError("Volkswagen charging settings did not finish loading")
            time.sleep(0.5)

    def find_overview_element(
        self,
        root: ET.Element,
        labels: tuple[str, ...],
        resource_suffix: str = "",
    ) -> tuple[ET.Element, tuple[int, int]]:
        for attempt in range(20):
            try:
                if resource_suffix:
                    return root, self.resource_node_center(root, resource_suffix)
                return root, self.described_node_center_any(root, labels)
            except RuntimeError:
                try:
                    return root, self.described_node_center_any(root, labels)
                except RuntimeError:
                    if attempt == 19:
                        raise
                    width, height = self.viewport_size(root)
                    card_centers = [
                        center
                        for node in root.iter()
                        if (
                            "details öffnen" in node.attrib.get("content-desc", "").casefold()
                            or "open details" in node.attrib.get("content-desc", "").casefold()
                        )
                        and (center := self.node_center(node)) is not None
                    ]
                    swipe_x, swipe_y = (
                        max(card_centers, key=lambda center: center[1])
                        if card_centers
                        else (width // 2, round(height * 0.6))
                    )
                    self.shell(
                        "input", "swipe", str(swipe_x), str(swipe_y),
                        str(swipe_x), str(max(200, swipe_y - round(height * 0.3))),
                        "800",
                    )
                    time.sleep(1.5)
                    root = self.dump_ui_with_overlay_recovery(
                        "vw-overview-scroll.xml"
                    )
        raise RuntimeError("Volkswagen overview element not found")

    def open_charging_settings(
        self, *, require_charging_values: bool = True, allow_reduced_ac: bool = False
    ) -> ET.Element:
        overview = self.open_overview()
        _overview, (x, y) = self.find_overview_element(
            overview,
            (
                "Ladeeinstellungen.",
                "Einstellungen.",
                "Charging settings.",
                "Settings. Open details",
            ),
            "settingsTile",
        )
        self.shell("input", "tap", str(x), str(y))
        if require_charging_values:
            return self.wait_for_settings_values(
                "vw-charging-settings.xml", allow_reduced_ac=allow_reduced_ac
            )
        # Software information also applies to vehicles without charging
        # controls. Wait for actual vehicle-setting content, not EV values.
        deadline = time.monotonic() + self.ui_update_timeout
        while True:
            root = self.dump_ui_with_overlay_recovery("vw-software-settings.xml")
            self.raise_for_rate_limit_state(root)
            self.raise_for_lockout_state(root)
            values = {v.casefold() for v in self.strings(root)}
            if self.setting_values(root) or values.intersection((
                "software-updates", "software updates", "fahrzeugname", "vehicle name",
                "benachrichtigungen", "notifications", "nutzer verwalten", "manage users",
                "hauptnutzer werden", "become primary user",
            )):
                return root
            if time.monotonic() >= deadline:
                raise RuntimeError("Volkswagen vehicle settings did not finish loading")
            time.sleep(.5)

    def save_settings(self, root: ET.Element) -> None:
        for attempt in range(3):
            try:
                x, y = self.resource_node_center(root, "/vwd_save_button")
                break
            except RuntimeError:
                try:
                    x, y = self.described_node_center_any(root, ("Speichern", "Save"))
                    break
                except RuntimeError:
                    if attempt == 2:
                        raise RuntimeError("Volkswagen charging settings save button not found")
                    width, height = self.viewport_size(root)
                    self.shell(
                        "input", "swipe", str(width // 2), str(round(height * 0.8)),
                        str(width // 2), str(round(height * 0.45)), "300",
                    )
                    root = self.dump_ui("vw-settings-save-scroll.xml")
        self.shell("input", "tap", str(x), str(y))
        time.sleep(self.detail_wait)

    def dismiss_setting_notice(self, root: ET.Element) -> ET.Element:
        try:
            x, y = self.described_node_center_any(
                root, ("Verstanden", "Alles klar", "Got it", "OK")
            )
        except RuntimeError:
            return root
        self.shell("input", "tap", str(x), str(y))
        time.sleep(0.5)
        return self.dump_ui("vw-setting-notice-dismissed.xml")

    def set_percentage_slider(
        self,
        root: ET.Element,
        index: int,
        desired: int,
        allowed: tuple[int, ...],
        remote_name: str,
    ) -> ET.Element:
        if desired not in allowed:
            raise ValueError(f"value must be one of {list(allowed)}")
        values = self.setting_values(root)
        if index >= len(values):
            raise RuntimeError("Volkswagen charging percentage control not found")
        value_node, current = values[index]
        if current == desired:
            return root

        subtitles = self.resource_nodes(root, "/subtitle")
        value_bounds = self.node_bounds(value_node)
        if not value_bounds:
            raise RuntimeError("Volkswagen charging slider geometry not found")
        value_center = self.node_center(value_node)
        assert value_center is not None
        nearby = [
            node
            for node in subtitles
            if (self.node_center(node) or (0, -10000))[1] <= value_center[1]
        ]
        anchor = min(
            nearby or subtitles,
            key=lambda node: abs((self.node_center(node) or (0, 0))[1] - value_center[1]),
        ) if (nearby or subtitles) else None
        anchor_bounds = self.node_bounds(anchor) if anchor is not None else None
        if not anchor_bounds:
            raise RuntimeError("Volkswagen charging slider anchor not found")

        low_x = anchor_bounds[0]
        high_x = value_bounds[0] - 5
        # The Compose slider track is rendered slightly below the midpoint
        # between its subtitle and value nodes on the verified VW layout.
        track_y = (anchor_bounds[3] + value_bounds[1]) // 2 + 7
        for _attempt in range(14):
            x = (low_x + high_x) // 2
            self.shell("input", "tap", str(x), str(track_y))
            time.sleep(0.8)
            root = self.dismiss_setting_notice(self.dump_ui(remote_name))
            values = self.setting_values(root)
            if index >= len(values):
                continue
            current = values[index][1]
            if current == desired:
                return root
            if current < desired:
                low_x = x + 1
            else:
                high_x = x - 1
        raise RuntimeError(
            f"Volkswagen charging percentage verification failed: {desired}%"
        )

    @classmethod
    def option_state(cls, root: ET.Element, labels: tuple[str, ...]) -> bool:
        return cls.checked_node_near_labels(root, labels).attrib.get("checked") == "true"

    def checked_option_with_scroll(
        self, root: ET.Element, labels: tuple[str, ...], remote_name: str
    ) -> tuple[ET.Element, ET.Element]:
        for attempt in range(3):
            try:
                option = self.checked_node_near_labels(root, labels)
                width, height = self.viewport_size(root)
                center = self.node_center(option)
                # VW 4.2.1 can expose the last Compose switch while it is
                # still clipped behind the persistent bottom navigation.
                # Tapping that semantic node opens the navigation tab instead
                # of changing the option, so scroll it into the safe viewport.
                if center and center[1] < round(height * 0.85):
                    return root, option
            except RuntimeError:
                if attempt == 2:
                    raise
                width, height = self.viewport_size(root)
            if attempt == 2:
                raise RuntimeError("Volkswagen charging option not safely visible")
            self.shell(
                "input", "swipe", str(width // 2), str(round(height * 0.8)),
                str(width // 2), str(round(height * 0.45)), "300",
            )
            root = self.dump_ui_with_overlay_recovery(remote_name)
        raise RuntimeError("Volkswagen charging option not found")

    def read_charging_settings(self, root: ET.Element) -> ChargingSettingsData:
        values = self.setting_values(root)
        result = ChargingSettingsData(targetSoc=values[0][1] if values else None)
        ampere_values = [
            int(match.group(1))
            for value in self.strings(root)
            if (match := re.fullmatch(r"\s*(\d{1,2})\s*A\s*", value))
        ]
        if ampere_values:
            result.maxChargingCurrentA = ampere_values[0]
        for attribute, labels in (
            ("batteryCare", self.BATTERY_CARE_LABELS),
            ("reducedAc", self.REDUCED_AC_LABELS),
            ("autoReleaseAcConnector", self.AUTO_RELEASE_AC_LABELS),
        ):
            try:
                setattr(result, attribute, self.option_state(root, labels))
            except RuntimeError:
                pass
        return result

    def set_target_soc(self, desired: int) -> ChargingSettingsData:
        with self.screen_session():
            self.launch()
            root = self.open_charging_settings()
            current = self.read_charging_settings(root)
            if current.targetSoc == desired:
                return current
            root = self.set_percentage_slider(
                root, 0, desired, (50, 60, 70, 80, 90, 100),
                "vw-target-soc-adjust.xml",
            )
            result = self.read_charging_settings(root)
            for attribute, labels in (
                ("batteryCare", self.BATTERY_CARE_LABELS),
                ("reducedAc", self.REDUCED_AC_LABELS),
                ("autoReleaseAcConnector", self.AUTO_RELEASE_AC_LABELS),
            ):
                if getattr(result, attribute) is not None:
                    continue
                try:
                    root, switch = self.checked_option_with_scroll(
                        root, labels, "vw-target-soc-settings-scroll.xml"
                    )
                except RuntimeError:
                    continue
                else:
                    setattr(result, attribute, switch.attrib.get("checked") == "true")
            self.save_settings(root)
            return result

    def get_charging_settings(self) -> ChargingSettingsData:
        with self.screen_session():
            self.launch()
            root = self.open_charging_settings(allow_reduced_ac=True)
            result = self.read_charging_settings(root)
            for attribute, labels in (
                ("batteryCare", self.BATTERY_CARE_LABELS),
                ("reducedAc", self.REDUCED_AC_LABELS),
                ("autoReleaseAcConnector", self.AUTO_RELEASE_AC_LABELS),
            ):
                if getattr(result, attribute) is not None:
                    continue
                try:
                    root, switch = self.checked_option_with_scroll(
                        root, labels, "vw-charging-settings-read-scroll.xml"
                    )
                except RuntimeError:
                    continue
                else:
                    setattr(result, attribute, switch.attrib.get("checked") == "true")
            return result

    def set_charging_option(self, option: str, desired: bool) -> ChargingSettingsData:
        specs = {
            "battery-care": ("batteryCare", self.BATTERY_CARE_LABELS),
            "reduced-ac": ("reducedAc", self.REDUCED_AC_LABELS),
            "auto-release-ac": (
                "autoReleaseAcConnector",
                self.AUTO_RELEASE_AC_LABELS,
            ),
        }
        if option not in specs:
            raise KeyError(option)
        attribute, labels = specs[option]
        reduced_ac = option == "reduced-ac"
        with self.screen_session():
            self.launch()
            root = self.open_charging_settings(allow_reduced_ac=reduced_ac)
            result = self.read_charging_settings(root)
            root, switch = self.checked_option_with_scroll(
                root, labels, "vw-charging-option-scroll.xml"
            )
            current = switch.attrib.get("checked") == "true"
            if current != desired:
                center = self.node_center(switch)
                assert center is not None
                self.shell("input", "tap", str(center[0]), str(center[1]))
                self.dismiss_setting_notice(
                    self.dump_ui_with_overlay_recovery(
                        "vw-charging-option-notice.xml"
                    )
                )
                root, _switch = self.wait_for_checked_option(
                    "vw-charging-option-verify.xml", labels, desired
                )
                self.save_settings(root)
                if reduced_ac:
                    saved = self.open_charging_settings(allow_reduced_ac=True)
                    _, switch = self.checked_option_with_scroll(
                        saved, labels, "vw-reduced-ac-saved-scroll.xml"
                    )
                    if (switch.attrib.get("checked") == "true") != desired:
                        raise RuntimeError(
                            "Volkswagen reduced AC charging setting was not saved"
                        )
            setattr(result, attribute, desired)
            return result

    def set_max_charging_current(self, desired: int) -> ChargingSettingsData:
        if not 1 <= desired <= 80:
            raise ValueError("maximum charging current must be between 1 and 80 A")
        with self.screen_session():
            self.launch()
            root = self.open_charging_settings()
            result = self.read_charging_settings(root)
            if result.maxChargingCurrentA == desired:
                return result
            x, y = self.described_node_center_any(
                root,
                ("Max. Ladestrom", "Maximaler Ladestrom", "Max. charging current"),
            )
            self.shell("input", "tap", str(x), str(y))
            _choices, (x, y) = self.wait_for_described_node(
                "vw-max-charging-current.xml", (f"{desired} A",)
            )
            self.shell("input", "tap", str(x), str(y))
            time.sleep(self.detail_wait)
            verify = self.dump_ui_with_overlay_recovery(
                "vw-max-charging-current-verify.xml"
            )
            verify_text = "\n".join(self.strings(verify))
            if not re.search(rf"(?<!\d){desired}\s*A(?!\d)", verify_text):
                raise RuntimeError(
                    "Volkswagen maximum charging current verification failed"
                )
            result.maxChargingCurrentA = desired
            return result

    def set_charging_mode(self, mode: str) -> str:
        modes = self.CHARGING_MODES
        if mode not in modes:
            raise ValueError(f"mode must be one of {list(modes)}")
        with self.screen_session():
            self.launch()
            overview = self.open_overview()
            x, y = self.range_tile_center(overview)
            self.shell("input", "tap", str(x), str(y))
            time.sleep(self.detail_wait)
            detail = self.wait_for_described_node(
                "vw-charge-mode-current.xml",
                (
                    "Ladeverfahren",
                    "Charging mode",
                    "Charging method",
                ),
            )[0]
            x, y = self.described_node_center_any(
                detail,
                (
                    "Ladeverfahren",
                    "Charging mode",
                    "Charging method",
                ),
            )
            self.shell("input", "tap", str(x), str(y))
            choices, (x, y) = self.wait_for_described_node(
                "vw-charge-mode-choices.xml", modes[mode]
            )
            self.shell("input", "tap", str(x), str(y))
            time.sleep(self.detail_wait)
            verify = self.dump_ui("vw-charge-mode-verify.xml")
            text = "\n".join(self.strings(verify))
            if not any(label.casefold() in text.casefold() for label in modes[mode]):
                raise RuntimeError("Volkswagen charging mode verification failed")
            return mode

    def open_charging_location(self, name: str) -> ET.Element:
        overview = self.open_overview()
        _overview, (x, y) = self.find_overview_element(
            overview,
            ("Abfahrtszeiten.", "Departure times."),
            "departureTimesTile",
        )
        self.shell("input", "tap", str(x), str(y))
        departures = self.dump_ui("vw-location-departures.xml")
        x, y = self.described_node_center_any(departures, (name,))
        self.shell("input", "tap", str(x), str(y))
        location = self.dump_ui("vw-location-selected.xml")
        try:
            x, y = self.resource_node_center(location, "/vwd_setting_button")
        except RuntimeError:
            x, y = self.described_node_center_any(
                location, ("Ladeeinstellungen", "Charging settings", "Settings")
            )
        self.shell("input", "tap", str(x), str(y))
        return self.wait_for_settings_values("vw-location-settings.xml", 2)

    def list_charging_locations(self) -> ChargingLocationsData:
        with self.screen_session():
            self.launch()
            overview = self.open_overview()
            _overview, (x, y) = self.find_overview_element(
                overview,
                ("Abfahrtszeiten.", "Departure times."),
                "departureTimesTile",
            )
            self.shell("input", "tap", str(x), str(y))
            root = self.dump_ui("vw-location-list.xml")
            names = [
                node.attrib.get("text", "").strip()
                for node in self.resource_nodes(root, "/name")
                if node.attrib.get("text", "").strip()
            ]
            return ChargingLocationsData(locations=list(dict.fromkeys(names)))

    def get_charging_location_settings(
        self, name: str
    ) -> ChargingLocationSettingsData:
        with self.screen_session():
            self.launch()
            root = self.open_charging_location(name)
            result = self.read_charging_location_settings(name, root)
            for attribute, labels in (
                ("reducedAc", ("Reduzierter AC-Ladestrom", "Reduced AC current")),
                ("autoUnlock", ("Automatisch entriegeln", "Automatic unlock", "Auto unlock")),
            ):
                if getattr(result, attribute) is not None:
                    continue
                root, switch = self.checked_option_with_scroll(
                    root, labels, "vw-location-settings-read-scroll.xml"
                )
                setattr(result, attribute, switch.attrib.get("checked") == "true")
            return result

    def read_charging_location_settings(
        self, name: str, root: ET.Element
    ) -> ChargingLocationSettingsData:
        values = self.setting_values(root)
        result = ChargingLocationSettingsData(
            name=name,
            directSoc=values[0][1] if len(values) > 0 else None,
            targetSoc=values[1][1] if len(values) > 1 else None,
        )
        for attribute, labels in (
            ("reducedAc", ("Reduzierter AC-Ladestrom", "Reduced AC current")),
            ("autoUnlock", ("Automatisch entriegeln", "Automatic unlock", "Auto unlock")),
        ):
            try:
                setattr(result, attribute, self.option_state(root, labels))
            except RuntimeError:
                pass
        return result

    def set_charging_location_percentage(
        self, name: str, kind: str, desired: int
    ) -> ChargingLocationSettingsData:
        specs = {
            "direct-soc": (0, (0, 10, 20, 30, 40, 50)),
            "target-soc": (1, (50, 60, 70, 80, 90, 100)),
        }
        if kind not in specs:
            raise KeyError(kind)
        index, allowed = specs[kind]
        with self.screen_session():
            self.launch()
            root = self.open_charging_location(name)
            current = self.read_charging_location_settings(name, root)
            if getattr(current, "directSoc" if index == 0 else "targetSoc") == desired:
                return current
            root = self.set_percentage_slider(
                root, index, desired, allowed, "vw-location-soc-adjust.xml"
            )
            self.save_settings(root)
            result = self.read_charging_location_settings(name, root)
            if index == 0:
                result.previousDirectSoc = current.directSoc
            else:
                result.previousTargetSoc = current.targetSoc
            return result

    def set_charging_location_option(
        self, name: str, option: str, desired: bool
    ) -> ChargingLocationSettingsData:
        specs = {
            "reduced-ac": ("Reduzierter AC-Ladestrom", "Reduced AC current"),
            "auto-unlock": ("Automatisch entriegeln", "Automatic unlock", "Auto unlock"),
        }
        if option not in specs:
            raise KeyError(option)
        labels = specs[option]
        with self.screen_session():
            self.launch()
            root = self.open_charging_location(name)
            result = self.read_charging_location_settings(name, root)
            root, switch = self.checked_option_with_scroll(
                root, labels, "vw-location-option-scroll.xml"
            )
            current = switch.attrib.get("checked") == "true"
            if current != desired:
                center = self.node_center(switch)
                assert center is not None
                self.shell("input", "tap", str(center[0]), str(center[1]))
                self.dismiss_setting_notice(
                    self.dump_ui_with_overlay_recovery(
                        "vw-location-option-notice.xml"
                    )
                )
                root, _switch = self.wait_for_checked_option(
                    "vw-location-option-verify.xml", labels, desired
                )
                self.save_settings(root)
            setattr(result, "reducedAc" if option == "reduced-ac" else "autoUnlock", desired)
            return result


class ChargeRefreshInterval:
    """Choose the charge-cache interval and bound connected-state follow-ups."""

    def __init__(self, charging_interval: float, idle_interval: float) -> None:
        self.charging_interval = charging_interval
        self.idle_interval = idle_interval
        self.lock = threading.Lock()
        self.initialized = False
        self.last_status: str | None = None
        self.connected_follow_up = False
        self.connected_follow_up_used = False

    @staticmethod
    def status(value: VehicleData | None) -> str | None:
        return value.status if isinstance(value, VehicleData) else None

    def observe(self, value: VehicleData) -> None:
        status = self.status(value)
        with self.lock:
            previous = self.last_status if self.initialized else None
            entering_connected = status == "B" and previous != "B"
            if entering_connected:
                self.connected_follow_up_used = False
            elif status != "B":
                self.connected_follow_up_used = False

            transition_follow_up = status == "B" and previous in (None, "A", "C")
            missing_target_follow_up = (
                status == "B"
                and value.targetSoc is None
                and not self.connected_follow_up_used
            )
            self.connected_follow_up = (
                transition_follow_up or missing_target_follow_up
            )
            if self.connected_follow_up:
                self.connected_follow_up_used = True
            self.last_status = status
            self.initialized = True

    def __call__(self, value: VehicleData | None) -> float:
        status = self.status(value)
        with self.lock:
            if not self.initialized and status is not None:
                # A restored cache value predates this process. Prime the policy
                # without treating it as a newly observed connection transition.
                self.last_status = status
                self.connected_follow_up_used = status == "B"
                self.initialized = True
            connected_follow_up = self.connected_follow_up
        if status == "C" or (status == "B" and connected_follow_up):
            return self.charging_interval
        return self.idle_interval


class BackgroundTransientBackoff:
    """Persist a shared exponential pause for transient Volkswagen states."""

    def __init__(
        self,
        path: Path,
        base_seconds: float = 900,
        max_seconds: float = 7200,
        jitter_ratio: float = 0.1,
    ) -> None:
        self.path = path
        self.base_seconds = max(1.0, base_seconds)
        self.max_seconds = max(self.base_seconds, max_seconds)
        self.jitter_ratio = max(0.0, min(jitter_ratio, 0.5))
        self._probe = threading.local()
        self.on_login_recovered: Callable[[], None] | None = None
        self.lock = threading.Lock()
        self.state: dict[str, object] = {
            "failureCount": 0,
            "reason": "",
            "nextAttemptAt": 0.0,
            "lastFailureAt": "",
        }
        self._load()

    def _load(self) -> None:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
            self.state["failureCount"] = max(0, int(value["failureCount"]))
            self.state["reason"] = str(value.get("reason", ""))
            self.state["loginRequired"] = bool(value.get("loginRequired", False))
            pending = value.get("loginRecovery", [])
            if isinstance(pending, list):
                self.state["loginRecovery"] = [
                    name for name in ("location", "details") if name in pending
                ]
            self.state["nextAttemptAt"] = float(value.get("nextAttemptAt", 0.0))
            self.state["lastFailureAt"] = str(value.get("lastFailureAt", ""))
            if self.state["reason"] == "SOURCE_DATA_STALE":
                # Upgrade persisted exponential pauses without restarting the
                # full retry interval on every connector restart.
                try:
                    failed_at = datetime.fromisoformat(
                        str(self.state["lastFailureAt"])
                    ).timestamp()
                except (ValueError, OverflowError, OSError):
                    failed_at = time.time()
                self.state["nextAttemptAt"] = min(
                    float(self.state["nextAttemptAt"]),
                    failed_at + self.base_seconds,
                    time.time() + self.base_seconds,
                )
        except (
            FileNotFoundError,
            KeyError,
            TypeError,
            ValueError,
            json.JSONDecodeError,
            OSError,
        ):
            return

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.state), encoding="utf-8")
        temporary.chmod(0o600)
        temporary.replace(self.path)

    @contextmanager
    def login_probe(self):
        # Only the charge worker gets this exemption. Keep the persisted
        # pause, health and write quarantine visible to every other caller.
        self._probe.active = True
        try:
            yield
        finally:
            self._probe.active = False

    def retry_in_seconds(self, *, login_probe: bool = False) -> float:
        with self.lock:
            if self.state["reason"] == "LOGIN_REQUIRED" and (
                login_probe or getattr(self._probe, "active", False)
            ):
                return 0.0
            return max(0.0, float(self.state["nextAttemptAt"]) - time.time())

    @property
    def login_required(self) -> bool:
        with self.lock:
            return bool(self.state.get("loginRequired"))

    def confirm_overview(self) -> None:
        # Expiring a timer or resolving a transport error cannot prove login.
        with self.lock:
            if not self.state.get("loginRequired"):
                return
            self.state["loginRequired"] = False
            self.state["loginRecovery"] = ["location", "details"]
            if self.state["reason"] == "LOGIN_REQUIRED":
                self.state.update(failureCount=0, reason="", nextAttemptAt=0.0, lastFailureAt="")
            self._save()
        if self.on_login_recovered:
            self.on_login_recovered()

    def recovery_pending(self, name: str) -> bool:
        with self.lock:
            return not self.state.get("loginRequired") and name in self.state.get("loginRecovery", [])

    def recovery_admitted(self, name: str) -> None:
        with self.lock:
            pending = self.state.get("loginRecovery")
            if isinstance(pending, list) and name in pending:
                pending.remove(name)
                self._save()

    def _record_failure_locked(self, reason: str) -> None:
        count = int(self.state["failureCount"]) + 1
        # Successfully read old data is not a failed app request. Recheck at
        # the normal error interval so newly available SoC is not hidden for
        # hours. Other transient states retain exponential protection.
        limit = self.base_seconds if reason == "SOURCE_DATA_STALE" else self.max_seconds
        delay = min(limit, self.base_seconds * (2 ** min(count - 1, 30)))
        if self.jitter_ratio:
            delay *= random.uniform(1 - self.jitter_ratio, 1 + self.jitter_ratio)
            delay = min(limit, delay)
        if reason == "LOGIN_REQUIRED":
            self.state["loginRequired"] = True
            delay = max(self.base_seconds, 1800)
        self.state.update(
            {
                "failureCount": count,
                "reason": reason,
                "nextAttemptAt": time.time() + delay,
                "lastFailureAt": datetime.now()
                .astimezone()
                .isoformat(timespec="seconds"),
            }
        )
        self._save()

    def record_failure(self, reason: str) -> None:
        with self.lock:
            self._record_failure_locked(reason)

    def record_failure_unless_active(self, reason: str) -> bool:
        with self.lock:
            if float(self.state["nextAttemptAt"]) > time.time():
                if reason == "LOGIN_REQUIRED" and not self.state.get("loginRequired"):
                    self.state["loginRequired"] = True
                    self._save()
                return False
            self._record_failure_locked(reason)
            return True

    def clear(self) -> None:
        with self.lock:
            if not int(self.state["failureCount"]):
                return
            self.state.update(
                {
                    "failureCount": 0,
                    "reason": "",
                    "nextAttemptAt": 0.0,
                    "lastFailureAt": "",
                }
            )
            self._save()

    def clear_if_reason(self, reason: str) -> bool:
        with self.lock:
            if self.state["reason"] != reason:
                return False
            self.state.update(
                {
                    "failureCount": 0,
                    "reason": "",
                    "nextAttemptAt": 0.0,
                    "lastFailureAt": "",
                }
            )
            self._save()
            return True

    def blocking_reason(self) -> str:
        with self.lock:
            reason = str(self.state["reason"])
            if reason == "LOGIN_REQUIRED" and getattr(self._probe, "active", False):
                return ""
            return reason if float(self.state["nextAttemptAt"]) > time.time() else ""

    def snapshot(self) -> dict[str, object]:
        with self.lock:
            next_attempt = float(self.state["nextAttemptAt"])
            retry = max(0, round(next_attempt - time.time()))
            return {
                "seconds": retry,
                "reason": str(self.state["reason"]) if retry else "",
                "until": (
                    datetime.fromtimestamp(next_attempt)
                    .astimezone()
                    .isoformat(timespec="seconds")
                    if retry
                    else ""
                ),
                "failureCount": int(self.state["failureCount"]),
                "lastFailureAt": str(self.state["lastFailureAt"]),
            }


class RestMode:
    """Explicit, persisted manual pause; no automatic vehicle-state policy."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.RLock()
        self.paused = False
        self.since = ""
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.paused = saved.get("paused") is True
            self.since = str(saved.get("since", ""))
        except FileNotFoundError:
            pass

    def set(self, paused: bool) -> bool:
        if self.paused == paused:
            return False
        since = datetime.now().astimezone().isoformat(timespec="seconds") if paused else self.since
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"paused": paused, "since": since}), encoding="utf-8")
        temporary.replace(self.path)
        self.paused, self.since = paused, since
        return True


def current_charge_freshness(value: VehicleData) -> VehicleData:
    """Age an active charge between reads without mutating the saved observation."""
    if value.status != "C" or not value.sourceObservedAt:
        return value
    try:
        elapsed = datetime.now().astimezone() - datetime.fromisoformat(value.sourceObservedAt)
    except (TypeError, ValueError):
        return value
    age = max(value.sourceAgeMinutes or 0, int(elapsed.total_seconds() // 60))
    threshold = min(charging_stale_minutes(), int(os.getenv("SOURCE_STALE_AFTER_MINUTES", "60")))
    return replace(value, sourceAgeMinutes=age, sourceStale=value.sourceStale or age >= threshold)


class BackgroundCache(Generic[T]):
    ACTIVITY_FIELDS = ("refreshing", "refreshRequested", "refreshStartedAt", "retryInSeconds")

    def __init__(
        self,
        name: str,
        loader: Callable[[], T],
        interval: Callable[[T | None], float],
        empty_factory: Callable[[], T],
        initial_delay: float = 0,
        error_retry_interval: float = 900,
        state_path: Path | None = None,
        on_update: Callable[[str, T], None] | None = None,
        prepare_value: Callable[[T, T | None], T] | None = None,
        shared_backoff: BackgroundTransientBackoff | None = None,
        shared_backoff_reason: Callable[[T], str] | None = None,
        clears_shared_backoff: Callable[[T], bool] | None = None,
        error_retry_intervals: dict[str, float] | None = None,
        auto_refresh: bool = True,
        rest_mode: RestMode | None = None,
        on_refresh_state: Callable[[], None] | None = None,
    ) -> None:
        self.name = name
        self.loader = loader
        self.interval = interval
        self.empty_factory = empty_factory
        self.auto_refresh = auto_refresh
        self.rest_mode = rest_mode
        self.lock = threading.Lock()
        self.value: T | None = None
        self.last_success_monotonic = 0.0
        self.last_success_at = ""
        self.last_error = ""
        self.last_error_category = ""
        self.refreshing = False
        self.refresh_started_at = ""
        self.early_refresh_requested = False
        self.login_probe_requested = False
        self.next_attempt_monotonic = 0.0
        self.recovery_wakeup = threading.Event()
        self.wakeup = threading.Event()
        self.initial_delay = initial_delay
        self.error_retry_interval = error_retry_interval
        self.state_path = state_path
        self.on_update = on_update
        self.on_refresh_state = on_refresh_state
        self.prepare_value = prepare_value
        self.shared_backoff = shared_backoff
        self.shared_backoff_reason = shared_backoff_reason
        self.clears_shared_backoff = clears_shared_backoff
        self.error_retry_intervals = error_retry_intervals or {}
        self.last_read_error_category = ""
        self.navigation_error = ""
        self.navigation_failures = 0
        self._load_persisted()
        if auto_refresh:
            self.start_worker()

    def start_worker(self) -> None:
        self.auto_refresh = True
        threading.Thread(target=self._worker, name=f"{self.name}-refresh", daemon=True).start()

    def _load_persisted(self) -> None:
        if self.state_path is None:
            return
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
            raw_value = payload["value"]
            value = self.empty_factory()
            for key in vars(value):
                if key in raw_value and key not in self.ACTIVITY_FIELDS:
                    setattr(value, key, raw_value[key])
            last_success_at = str(getattr(value, "lastSuccessfulAt", ""))
            saved_at = datetime.fromisoformat(last_success_at)
            age = max(
                0.0,
                (datetime.now().astimezone() - saved_at).total_seconds(),
            )
            self.value = value
            self.last_success_at = last_success_at
            self.last_success_monotonic = time.monotonic() - age
            setattr(value, "stale", age >= self.interval(value))
            setattr(value, "error", "")
            setattr(value, "errorCategory", "")
        except (KeyError, TypeError, ValueError, OSError, json.JSONDecodeError):
            return

    def _save_persisted(self, value: T) -> None:
        if self.state_path is None:
            return
        self.state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = self.state_path.with_suffix(".tmp")
        payload = asdict(value)
        for key in self.ACTIVITY_FIELDS:
            payload.pop(key, None)
        temporary.write_text(
            json.dumps({"version": 1, "value": payload}),
            encoding="utf-8",
        )
        temporary.chmod(0o600)
        temporary.replace(self.state_path)

    def _worker(self) -> None:
        if self.initial_delay and self.value is None:
            self.recovery_wakeup.wait(self.initial_delay)
            self.wakeup.clear()
        while True:
            now = time.monotonic()
            with self.lock:
                retry_wait = max(0.0, self.next_attempt_monotonic - now)
                probe = self.login_probe_requested
            if self.shared_backoff is not None:
                retry_wait = max(retry_wait, self.shared_backoff.retry_in_seconds(login_probe=probe))
            due = self.refresh_due()
            if due and retry_wait <= 0:
                with self.shared_backoff.login_probe() if probe and self.shared_backoff else nullcontext():
                    self.refresh()
            if retry_wait > 0:
                delay = max(5.0, retry_wait)
            elif self.early_refresh_requested:
                delay = 5.0
            else:
                delay = max(5.0, self.interval(self.value) - self.age())
            self.wakeup.wait(delay)
            self.wakeup.clear()

    def age(self) -> float:
        if not self.last_success_monotonic:
            return float("inf")
        return time.monotonic() - self.last_success_monotonic

    def refresh_due(self) -> bool:
        if self.rest_mode is not None and self.rest_mode.paused:
            return False
        with self.lock:
            early_refresh_requested = self.early_refresh_requested
            value = self.value
        return (
            early_refresh_requested
            or value is None
            or self.age() >= self.interval(value)
        )

    def trigger(self) -> None:
        self.wakeup.set()

    def request_login_recovery(self) -> None:
        with self.lock:
            if self.last_error_category in ("LOGIN_REQUIRED", "UI_PARSE", "BACKGROUND_BUDGET_PACED"):
                self.next_attempt_monotonic = 0.0
                self.navigation_error = ""
                self.navigation_failures = 0
        self.request_early_refresh()
        self.recovery_wakeup.set()

    def request_early_refresh(self, *, login_probe: bool = False) -> dict[str, object]:
        with self.lock:
            if login_probe and not self.refreshing:
                self.login_probe_requested = True
                if self.last_error_category == "LOGIN_REQUIRED":
                    self.next_attempt_monotonic = 0.0
            if self.early_refresh_requested or self.refreshing:
                request_state = "coalesced"
            else:
                self.early_refresh_requested = True
                request_state = "queued"
        self.wakeup.set()
        if request_state == "queued":
            self.notify_refresh_state()
        return {
            "status": "accepted",
            "state": request_state,
            "cache": self.name,
        }

    def activity(self) -> dict[str, object]:
        with self.lock:
            active = self.refreshing
            requested = self.early_refresh_requested
            probe = self.login_probe_requested
            started_at = self.refresh_started_at
            retry = max(0.0, self.next_attempt_monotonic - time.monotonic())
        if self.shared_backoff is not None:
            retry = max(retry, self.shared_backoff.retry_in_seconds(login_probe=probe))
        return {
            "refreshing": active,
            "refreshRequested": requested,
            "refreshStartedAt": started_at if active else "",
            "retryInSeconds": math.ceil(retry),
        }

    def notify_refresh_state(self) -> None:
        if self.on_refresh_state is not None:
            try:
                self.on_refresh_state()
            except Exception:
                LOG.exception("%s refresh-state notification failed", self.name)

    def shared_backoff_value(self) -> T | None:
        if self.shared_backoff is None:
            return None
        reason = self.shared_backoff.blocking_reason()
        if not reason:
            return None
        with self.lock:
            value = self.value or self.empty_factory()
            message = (
                "Background refresh deferred after transient Volkswagen state "
                f"{reason}"
            )
            setattr(value, "error", message)
            setattr(value, "errorCategory", reason)
            setattr(value, "stale", self.value is not None)
            setattr(value, "lastSuccessfulAt", self.last_success_at)
            self.value = value
            return value

    def update_shared_backoff(self, value: T) -> None:
        if self.shared_backoff is None:
            return
        reason = (
            self.shared_backoff_reason(value)
            if self.shared_backoff_reason is not None
            else ""
        )
        if reason:
            self.shared_backoff.record_failure(reason)
        elif self.shared_backoff.clear_if_reason("ADB_UNAVAILABLE"):
            return
        elif (
            self.clears_shared_backoff is not None
            and self.clears_shared_backoff(value)
        ):
            self.shared_backoff.clear()

    def refresh(self, *, raise_errors: bool = False) -> T:
        deferred = self.shared_backoff_value()
        if deferred is not None:
            return deferred
        with self.lock:
            if self.refreshing:
                return self.value or self.empty_factory()
            self.refreshing = True
            self.refresh_started_at = datetime.now().astimezone().isoformat(timespec="seconds")
        self.notify_refresh_state()
        clear_early_refresh = True
        started = time.monotonic()
        try:
            value = self.loader()
            with self.lock:
                previous = self.value
            if self.prepare_value is not None:
                value = self.prepare_value(value, previous)
            now = datetime.now().astimezone().isoformat(timespec="seconds")
            setattr(value, "error", "")
            setattr(value, "errorCategory", "")
            setattr(value, "stale", False)
            setattr(value, "lastSuccessfulAt", now)
            setattr(value, "refreshDurationSeconds", round(time.monotonic() - started, 2))
            with self.lock:
                self.value = value
                self.last_success_monotonic = time.monotonic()
                self.last_success_at = now
                self.last_error = ""
                self.last_error_category = ""
                self.last_read_error_category = ""
                self.navigation_error = ""
                self.navigation_failures = 0
                self.next_attempt_monotonic = 0.0
            self._save_persisted(value)
            self.update_shared_backoff(value)
            if self.on_update is not None:
                self.on_update(self.name, value)
            return value
        except ActionPriority:
            clear_early_refresh = False
            LOG.info("%s refresh yielded to a pending action", self.name)
            self.trigger()
            with self.lock:
                return self.value or self.empty_factory()
        except Exception as exc:
            category = VolkswagenReader.error_category(exc)
            if (
                self.shared_backoff is not None
                and isinstance(exc, TransientBackgroundState)
            ):
                self.shared_backoff.record_failure_unless_active(exc.reason)
            with self.lock:
                repeated_endpoint_state = (
                    isinstance(exc, TransientEndpointState)
                    and self.last_error_category == category
                )
            if repeated_endpoint_state:
                LOG.info("%s refresh still unavailable: %s", self.name, exc)
            elif isinstance(exc, UsageLimit):
                LOG.warning("%s refresh skipped: %s", self.name, exc)
            else:
                LOG.exception("%s refresh failed", self.name)
            with self.lock:
                self.last_error = str(exc)
                self.last_error_category = category
                if category not in (
                    "BACKGROUND_BUDGET_PACED", "BACKGROUND_BUDGET_RESERVED", "TRIP_REFRESH_PENDING",
                ):
                    self.last_read_error_category = category
                retry_interval = self.error_retry_intervals.get(
                    category, self.error_retry_interval
                )
                if category == "UI_PARSE":
                    # Count consecutive identical navigation failures per cache.
                    signature = str(exc)
                    if signature != self.navigation_error:
                        self.navigation_failures = 0
                    self.navigation_error = signature
                    self.navigation_failures += 1
                    retry_interval = min(
                        max(retry_interval, 7200),
                        retry_interval * 2 ** min(20, self.navigation_failures - 1),
                    )
                elif category not in (
                    "BACKGROUND_BUDGET_PACED", "BACKGROUND_BUDGET_RESERVED", "TRIP_REFRESH_PENDING",
                ):
                    self.navigation_error = ""
                    self.navigation_failures = 0
                explicit_retry = getattr(exc, "retry_after_seconds", None)
                if explicit_retry is not None:
                    retry_interval = max(1.0, explicit_retry)
                if category in ("BACKGROUND_BUDGET_PACED", "BACKGROUND_BUDGET_RESERVED"):
                    clear_early_refresh = False
                self.next_attempt_monotonic = time.monotonic() + retry_interval
                value = self.value or self.empty_factory()
                # Pacing an early request (including startup) does not invalidate
                # a complete, still-current charge read. Keep the retry visible.
                current = (category == "BACKGROUND_BUDGET_PACED" and self.name == "charge"
                           and isinstance(value, VehicleData) and not value.stale
                           and not value.errorCategory and self.age() < self.interval(value))
                if not current:
                    setattr(value, "error", str(exc))
                    setattr(value, "errorCategory", category)
                    setattr(value, "stale", self.value is not None)
                    setattr(value, "lastSuccessfulAt", self.last_success_at)
                    setattr(value, "refreshDurationSeconds", round(time.monotonic() - started, 2))
                self.value = value
            if self.on_update is not None:
                self.on_update(self.name, value)
            if raise_errors:
                raise
            return value
        finally:
            with self.lock:
                self.refreshing = False
                self.login_probe_requested = False
                self.refresh_started_at = ""
                if clear_early_refresh:
                    self.early_refresh_requested = False
            self.notify_refresh_state()

    def get(self, *, trigger_refresh: bool = True) -> T:
        value = self._get_value(trigger_refresh=trigger_refresh)
        if isinstance(value, VehicleData):
            value = current_charge_freshness(value)
        return replace(value, **self.activity())

    def _get_value(self, *, trigger_refresh: bool = True) -> T:
        with self.lock:
            value = self.value
        rest = self.rest_mode
        if rest is not None and (rest.paused or (rest.since and self.last_success_at <= rest.since)):
            return replace(
                value if value is not None else self.empty_factory(),
                stale=True,
                error="Manual rest mode" if rest.paused else "Awaiting fresh data after rest mode",
                errorCategory="REST_MODE_PAUSED" if rest.paused else "REST_MODE_RESUMING",
            )
        if self.shared_backoff is not None and self.shared_backoff.login_required:
            return replace(
                value if value is not None else self.empty_factory(),
                stale=True, errorCategory="LOGIN_REQUIRED",
                error="Sign in to the Volkswagen app on the connector phone",
            )
        if value is None:
            if self.auto_refresh and trigger_refresh:
                self.trigger()
            value = self.empty_factory()
            setattr(value, "error", "Cache is initializing" if self.auto_refresh else "Explicit refresh required")
            setattr(value, "errorCategory", "INITIALIZING" if self.auto_refresh else "NOT_OBSERVED")
            return value
        if self.age() >= self.interval(value):
            if not self.auto_refresh or not trigger_refresh:
                return replace(value, stale=True)
            self.trigger()
            deferred = self.shared_backoff_value()
            if deferred is not None:
                return deferred
            if self.name == "charge" and self.last_error_category == "BACKGROUND_BUDGET_PACED":
                return replace(value, stale=True, errorCategory=self.last_error_category,
                               error=self.last_error)
        return value

    def set_value(self, value: T) -> T:
        with self.lock:
            previous = self.value
        if self.prepare_value is not None:
            value = self.prepare_value(value, previous)
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        setattr(value, "error", "")
        setattr(value, "errorCategory", "")
        setattr(value, "stale", False)
        setattr(value, "lastSuccessfulAt", now)
        with self.lock:
            self.value = value
            self.last_success_monotonic = time.monotonic()
            self.last_success_at = now
            self.last_error = ""
            self.last_error_category = ""
            self.last_read_error_category = ""
        self._save_persisted(value)
        self.update_shared_backoff(value)
        if self.on_update is not None:
            self.on_update(self.name, value)
        return value

    def patch_value(self, value: T) -> T:
        with self.lock:
            has_complete_value = bool(self.last_success_monotonic)
            last_success_at = self.last_success_at
        if has_complete_value:
            setattr(value, "lastSuccessfulAt", last_success_at)
            with self.lock:
                self.value = value
            self._save_persisted(value)
            if self.on_update is not None:
                self.on_update(self.name, value)
            return value
        setattr(value, "lastSuccessfulAt", "")
        with self.lock:
            self.value = value
        self.trigger()
        return value


class ActionJobManager:
    def __init__(
        self,
        executor: Callable[[str, dict[str, list[str]]], object],
        max_history: int = 100,
    ) -> None:
        self.executor = executor
        self.max_history = max_history
        self.jobs: dict[str, dict[str, object]] = {}
        self.order: list[str] = []
        self.idempotency: dict[str, tuple[str, str]] = {}
        self.lock = threading.Lock()
        self.pending: queue.Queue[tuple[str, str, dict[str, list[str]]]] = queue.Queue()
        threading.Thread(
            target=self._worker,
            name="action-job-worker",
            daemon=True,
        ).start()

    @staticmethod
    def now() -> str:
        return datetime.now().astimezone().isoformat(timespec="seconds")

    def submit(
        self,
        action: str,
        query: dict[str, list[str]],
        idempotency_key: str = "",
    ) -> dict[str, object]:
        signature = json.dumps(
            [action, {key: list(values) for key, values in sorted(query.items())}],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        with self.lock:
            existing = self.idempotency.get(idempotency_key) if idempotency_key else None
            if existing is not None:
                job_id, existing_signature = existing
                if signature != existing_signature:
                    raise IdempotencyConflict(
                        "Idempotency-Key was already used for another action"
                    )
                job = self.jobs.get(job_id)
                if job is not None:
                    return json.loads(json.dumps(job, ensure_ascii=False))
            job_id = uuid.uuid4().hex
            job: dict[str, object] = {
                "jobId": job_id,
                "action": action,
                "state": "queued",
                "createdAt": self.now(),
                "startedAt": "",
                "completedAt": "",
                "result": None,
                "error": "",
                "errorCategory": "",
            }
            self.jobs[job_id] = job
            self.order.append(job_id)
            if idempotency_key:
                self.idempotency[idempotency_key] = (job_id, signature)
            while len(self.order) > self.max_history:
                expired = next(
                    (
                        candidate
                        for candidate in self.order
                        if self.jobs[candidate]["state"] in ("succeeded", "failed")
                    ),
                    None,
                )
                if expired is None:
                    break
                self.order.remove(expired)
                self.jobs.pop(expired, None)
                for key, value in list(self.idempotency.items()):
                    if value[0] == expired:
                        self.idempotency.pop(key, None)
            submitted = json.loads(json.dumps(job, ensure_ascii=False))
        copied_query = {key: list(values) for key, values in query.items()}
        self.pending.put((job_id, action, copied_query))
        return submitted

    def snapshot(self, job_id: str) -> dict[str, object] | None:
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                return None
            return json.loads(json.dumps(job, ensure_ascii=False))

    def _update(self, job_id: str, **values: object) -> None:
        with self.lock:
            job = self.jobs.get(job_id)
            if job is not None:
                job.update(values)

    def _worker(self) -> None:
        while True:
            job_id, action, query = self.pending.get()
            self._update(job_id, state="running", startedAt=self.now())
            try:
                value = self.executor(action, query)
                result = asdict(value) if is_dataclass(value) else value
                self._update(
                    job_id,
                    state="succeeded",
                    completedAt=self.now(),
                    result=result,
                )
            except Exception as exc:
                category = (
                    exc.category
                    if isinstance(exc, ActionQuarantined)
                    else VolkswagenReader.error_category(exc)
                )
                self._update(
                    job_id,
                    state="failed",
                    completedAt=self.now(),
                    error=str(exc),
                    errorCategory=category,
                )
            finally:
                self.pending.task_done()


def report_source_time(label: str, observed: str) -> str:
    """Approximate VW's report timestamp from a localized, rounded duration."""
    if re.fullmatch(r"just now|gerade eben|soeben", label.strip(), re.I):
        return observed
    match = re.fullmatch(
        r"(?:vor\s+)?(?:(\d+)\s*(?:days?|tage?n?|d)\s*)?"
        r"(?:(\d+)\s*(?:hours?|stunden?|std\.?|h)\s*)?"
        r"(?:(\d+)\s*(?:minutes?|minuten?|min\.?|m)\s*)?(?:ago)?",
        label.strip(), re.I,
    )
    if not match or not any(match.groups()):
        return ""
    days, hours, minutes = (int(x or 0) for x in match.groups())
    try:
        return (datetime.fromisoformat(observed) - timedelta(
            days=days, hours=hours, minutes=minutes
        )).isoformat(timespec="seconds")
    except (ValueError, OverflowError):
        return ""


class RefreshEvents:
    """Observe cached VW data and the optional meter. Queue all phone work."""

    def __init__(self, sync: VehicleSync) -> None:
        self.sync = sync
        self.app = sync.app
        self.events = dict(sync.data.get("events", {}))

    def queue(self, name: str, reason: str) -> None:
        cache = getattr(self.app, name)
        result = cache.request_early_refresh()
        cache.recovery_wakeup.set()
        self.events[name] = {"reason": reason, "at": self.sync.timestamp()}
        LOG.info("Event refresh %s: %s (%s)", name, reason, result["state"])

    def poll(self) -> None:
        before = self.events.copy()
        now = time.time()
        vehicle = self.app.charge.value
        if (not vehicle or vehicle.stale or vehicle.sourceStale or not vehicle.sourceObservedAt
                or not 0 <= now - datetime.fromisoformat(vehicle.sourceObservedAt).timestamp() < 3600):
            vehicle = None
        charging = self.sync.meter() if self.sync.evcc else (
            vehicle.status == "C" if vehicle and vehicle.status in ("A", "B", "C") else None
        )
        self.observe_charging(charging, now)
        self.observe_trip(vehicle, now)
        self.check_report(vehicle, charging, now)
        self.evaluate_warnings(now)
        if self.events != before:
            self.sync.save(events=self.events.copy())

    def observe_charging(self, charging: bool | None, now: float) -> None:
        events = self.events
        if charging is True:
            events.update(charging=True, stoppedSince=0)
        elif charging is None:
            events.pop("stoppedSince", None)
        elif events.get("charging"):
            # Ignore short interruptions (e.g. phase changes).
            stopped = events.get("stoppedSince") or now
            events["stoppedSince"] = stopped
            if now - stopped >= 120:
                if self.app.details.age() > now - stopped:
                    self.queue("details", "charge_end")
                events.update(charging=False, stoppedSince=0)

    def check_report(
        self, vehicle: VehicleData | None, charging: bool | None, now: float
    ) -> None:
        info = self.sync.snapshot()
        readback = info.get("lastReadbackAt") or info["lastConfirmedAt"]
        if not readback or readback == self.events.get("checkedSync"):
            return
        self.events.update(checkedSync=readback, warningState="unknown")
        if not 0 <= now - datetime.fromisoformat(readback).timestamp() < 1800:
            return
        baseline = info.get("warningBaseline")
        if baseline:
            self.events.update(warningBaseline=baseline, warningState="pending",
                               vehicleConfirmed=readback == info["lastConfirmedAt"],
                               requestedAt=info.get("readbackRequestedAt"))
        if readback != info["lastConfirmedAt"]:
            return
        if self.events.get("unchangedCount", 0) >= 2 or self.events.get("tripDue"):
            return
        details = self.app.details.value
        if (not details or self.app.details.age() < 1800 or self.events.get("stoppedSince")
                or now - self.events.get("lastReportRetry", 0) < 6 * 3600):
            return
        # A charge-end read is imminent when the meter still reports power
        # but the vehicle has already reached its target.
        if (charging and vehicle and vehicle.targetSoc and vehicle.soc is not None
                and vehicle.soc >= vehicle.targetSoc):
            return
        report = details.warningLightsSourceAt
        if report and now - datetime.fromisoformat(report).timestamp() >= 12 * 3600:
            self.queue("details", "old_report")
            self.events["lastReportRetry"] = now

    def evaluate_warnings(self, now: float) -> None:
        events = self.events
        if events.get("warningState") != "pending":
            return
        confirmed = datetime.fromisoformat(events["checkedSync"]).timestamp()
        detail = self.app.details.value
        if now - confirmed >= 1800:
            events["warningState"] = "unknown"
            return
        if (not detail or not detail.observedAt or detail.stale or detail.errorCategory
                or datetime.fromisoformat(detail.observedAt).timestamp() < confirmed):
            return
        events["warningState"] = "unknown"
        if not detail.warningLightsSourceAt or (detail.sectionErrors or {}).get("report"):
            return
        before = datetime.fromisoformat(events["warningBaseline"]).timestamp()
        after = datetime.fromisoformat(detail.warningLightsSourceAt).timestamp()
        # Minute labels round, and the previous read may be several hours old.
        # Only credit a sync when the source also reaches the request time.
        delta = after - before
        if delta > 120:
            requested = events["requestedAt"]
            recent = requested and after >= datetime.fromisoformat(requested).timestamp() - 60
            events.update(warningState="confirmed" if recent else "advanced", unchangedCount=0)
        elif abs(delta) <= 120 and confirmed - before > 180:
            events["warningState"] = "unchanged"
            if events["vehicleConfirmed"]:
                events["unchangedCount"] = min(2, events.get("unchangedCount", 0) + 1)
        LOG.info("Warning lights readback: %s", events["warningState"])

    def observe_trip(self, vehicle: VehicleData | None, now: float) -> None:
        # Some vehicles have no driving data tile. Retain the last connected
        # reading too, since an entire drive can occur between parked reads.
        events = self.events
        reason = ""
        if vehicle and vehicle.soc is not None:
            previous = events.get("baselineSoc", vehicle.soc)
            connected = vehicle.status in ("B", "C")
            parked = vehicle.status == "A" and vehicle.locked is True and not vehicle.climater
            if previous - vehicle.soc >= 2 and (parked or connected):
                reason = "parked_after_use"
            events["baselineSoc"] = vehicle.soc if reason or connected else max(previous, vehicle.soc)

        details = self.app.details.value
        trip = self.app.latest_trip.value if self.app.latest_trip else None
        for key, reading in (("odometer", details.odometerKm if details else None),
                             ("tripOdometer", trip.odometerKmAtObservation if trip else None)):
            if reading is not None:
                if reading > events.get(key, reading):
                    reason = "odometer_changed"
                events[key] = reading
        if reason:
            events.update(unchangedCount=0, lastReportRetry=0)
            if events.get("warningState") == "pending":
                events["warningState"] = "unknown"
            if self.app.location.age() >= 900:
                self.queue("location", reason)
            # If a detail read itself revealed the mileage change, that
            # already supplies the report. Never trigger a feedback loop.
            if reason == "odometer_changed" and self.app.details.age() < 300:
                events.pop("tripDue", None)
            else:
                events["tripDue"] = now + 300
        due = events.get("tripDue")
        if due and now >= due:
            if now - due < 3600 and self.app.details.age() >= now - due:
                self.queue("details", "trip_end")
            events.pop("tripDue", None)


class VehicleSync:
    """One bounded vehicle wake-up with readback, shared by manual and automatic requests."""

    def __init__(self, app: AppState, path: Path) -> None:
        self.app = app
        self.path = path
        self.lock = threading.RLock()
        self.busy = False
        self.auto = os.getenv("VEHICLE_SYNC_AUTO", "false").lower() in ("1", "true", "yes")
        self.interval = max(300, int(os.getenv("VEHICLE_SYNC_MIN_SECONDS", "900")))
        self.limit = max(0, int(os.getenv("VEHICLE_SYNC_DAILY_LIMIT", "48")))
        self.threshold = max(1, int(os.getenv("VEHICLE_SYNC_AGE_MINUTES", "10")))
        self.evcc = os.getenv("VEHICLE_SYNC_EVCC_URL", "").strip()
        self.loadpoint = max(1, int(os.getenv("VEHICLE_SYNC_LOADPOINT", "1")))
        self.data = {"state": "idle", "lastRequestedAt": "", "lastConfirmedAt": "",
                     "used": 0, "day": "", "lastAttempt": 0.0, "failures": 0,
                     "baseline": 0.0, "reason": "", "mode": ""}
        try:
            self.data.update(json.loads(path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            pass
        if self.data["state"] in ("reading", "verifying", "sending"):
            self.data.update(state="unconfirmed", reason="RESTARTED")

    def save(self, **fields: object) -> None:
        with self.lock:
            self.data.update(fields)
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(self.data), encoding="utf-8")
            temporary.chmod(0o600)
            temporary.replace(self.path)

    def snapshot(self) -> dict[str, object]:
        with self.lock:
            used = self.data["used"] if self.data["day"] == UsageLimiter.today() else 0
            return dict(self.data, used=used, limit=self.limit, automatic=self.auto,
                        busy=self.busy, retryInSeconds=max(0, math.ceil(
                            self.data["lastAttempt"] + self.interval - time.time())))

    def charging(self, value: VehicleData) -> bool:
        return self.meter() is True if self.evcc else value.status == "C"

    def meter(self) -> bool | None:
        # A configured external meter is authoritative. Fail closed on outages.
        try:
            with urlopen(self.evcc, timeout=3) as response:
                state = json.load(response)
            point = state.get("result", state)["loadpoints"][self.loadpoint - 1]
            power = float(point["chargePower"])
            if point.get("charging") is False and power < 50:
                return False
            return True if point.get("charging") is True and power > 0 else None
        except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
            return None

    def due(self, value: VehicleData | None) -> bool:
        if not value or not value.sourceObservedAt:
            return False
        try:
            source = datetime.fromisoformat(value.sourceObservedAt).timestamp()
        except ValueError:
            return False
        now = time.time()
        if now - source < self.threshold * 60:
            return False
        info = self.snapshot()
        if info["day"] == UsageLimiter.today() and source <= info["baseline"] + 90:
            if info["failures"] >= 2 or (
                info["failures"] and now < info["lastAttempt"] + self.interval * 2
            ):
                return False
        return self.charging(value)

    def check(self) -> None:
        app = self.app
        app.ensure_action_allowed("vehicle/sync")
        reason = app.background_backoff.blocking_reason()
        if reason and reason != "SOURCE_DATA_STALE":
            raise TransientEndpointState(reason, "App temporarily unavailable")
        usage = app.usage.snapshot()
        if usage["cooldownSeconds"]:
            raise TransientEndpointState("RATE_LIMIT", "Cooldown active")
        if usage["backgroundUsed"] >= usage["backgroundLimit"]:
            raise TransientEndpointState("BACKGROUND_LIMIT", "Background limit reached")

    def request(self, automatic: bool = False) -> dict[str, object]:
        with self.lock:
            if self.busy:
                return {"status": "coalesced"}
            info = self.snapshot()
            if info["used"] >= self.limit:
                return {"status": "blocked", "reason": "SYNC_LIMIT"}
            if info["retryInSeconds"]:
                return {"status": "blocked", "reason": "SYNC_INTERVAL"}
            self.busy = True
        started = False
        try:
            if automatic and (not self.auto or not self.due(self.app.charge.value)):
                return {"status": "not_due"}
            self.check()
            threading.Thread(target=self.run, args=(automatic,), daemon=True,
                             name="vehicle-sync").start()
            started = True
            return {"status": "queued"}
        except (ActionQuarantined, TransientEndpointState) as exc:
            return {"status": "blocked", "reason": exc.reason}
        finally:
            if not started:
                with self.lock:
                    self.busy = False

    def monitor(self) -> None:
        while True:
            time.sleep(60)
            try:
                if self.app.rest_mode.paused:
                    continue
                self.app.refresh_events.poll()
            except Exception:
                LOG.exception("Event refresh check failed")
            if self.auto:
                try:
                    self.request(automatic=True)
                except Exception:
                    LOG.exception("Automatic sync check failed")

    @staticmethod
    def timestamp() -> str:
        return datetime.now().astimezone().isoformat(timespec="seconds")

    def run(self, automatic: bool) -> None:
        app = self.app
        baseline = None
        failures = 0
        try:
            self.save(state="reading", mode="automatic" if automatic else "manual", reason="")
            detail = app.details.value
            warning_before = detail.warningLightsSourceAt if isinstance(detail, DetailData) else ""
            app._begin_action()
            try:
                self.check()
                app.usage.acquire_sync_slot()
                info = self.snapshot()
                cached = app.charge.value
                baseline = (datetime.fromisoformat(cached.sourceObservedAt).timestamp()
                            if cached and cached.sourceObservedAt else 0.0)
                failures = (info["failures"] if info["day"] == UsageLimiter.today()
                            and baseline <= info["baseline"] + 90 else 0)
                self.save(used=info["used"] + 1, day=UsageLimiter.today(), failures=failures)
                with app.rest_mode.lock, app.reader.screen_session():
                    self.check()
                    before = app.charge.set_value(app.reader._read())
                    LOG.info("Vehicle sync baseline age: %s minutes", before.syncAgeMinutes)
                    if automatic and not self.due(before):
                        self.save(state="skipped", reason="NOT_DUE", failures=0,
                                  lastAttempt=time.time())
                        return
                    source = (datetime.fromisoformat(before.sourceObservedAt).timestamp()
                              if before.sourceObservedAt else 0.0)
                    self.save(baseline=source, failures=failures + 1, lastAttempt=time.time())

                    def before_tap() -> None:
                        self.check()
                        if automatic and not self.charging(before):
                            raise TransientEndpointState("CHARGING_STOPPED", "Charging stopped")
                        self.save(state="sending", lastAttempt=time.time(),
                                  lastRequestedAt=self.timestamp())

                    app.reader.press_vehicle_sync(before_tap)
                    self.save(state="verifying")
            finally:
                app._end_action()
            # Release the phone and action priority while VW processes the request.
            time.sleep(90)
            with app.rest_mode.lock:
                self.check()
                after = app.charge.set_value(app.reader.read())
            readback = self.timestamp()
            comparison = dict(lastReadbackAt=readback, warningBaseline=warning_before,
                              readbackRequestedAt=self.data["lastRequestedAt"])
            if self.confirmed(source, self.data["lastAttempt"], after):
                self.save(state="confirmed", lastConfirmedAt=readback, failures=0, **comparison)
            else:
                self.save(state="unconfirmed", reason="NO_NEW_SOURCE", **comparison)
        except Exception as exc:
            if isinstance(exc, VolkswagenRateLimit):
                app.usage.record_rate_limit(exc.reason)
            elif isinstance(exc, TransientBackgroundState):
                app.background_backoff.record_failure_unless_active(exc.reason)
            reason = getattr(exc, "reason", VolkswagenReader.error_category(exc))
            if self.data["state"] == "reading" and baseline is not None:
                self.save(baseline=baseline, failures=failures + 1)
            self.save(state="failed", reason=reason, lastAttempt=time.time())
            LOG.warning("Vehicle sync failed: %s", reason)
        finally:
            with self.lock:
                self.busy = False

    @staticmethod
    def confirmed(source: float, requested: float, after: VehicleData) -> bool:
        if not source or not after.sourceObservedAt:
            return False
        observed = datetime.fromisoformat(after.sourceObservedAt).timestamp()
        # The app rounds source ages to minutes. A rounding change isn't proof.
        return observed > source + 60 and observed >= requested - 60


class AppState:
    READ_ONLY_ACTIONS = {
        "software/refresh",
        "charging/settings",
        "charging-location/settings",
        "charging-locations",
        "departure-time/settings",
    }
    SUPPORTED_ACTIONS = (
        "software/refresh",
        "lock",
        "unlock",
        "charging/start",
        "charging/stop",
        "charging/target-soc",
        "charging/max-current",
        "charging/mode",
        "charging/settings",
        "charging/option/battery-care",
        "charging/option/reduced-ac",
        "charging/option/auto-release-ac",
        "charging-location/direct-soc",
        "charging-location/target-soc",
        "charging-location/settings",
        "charging-location/option/reduced-ac",
        "charging-location/option/auto-unlock",
        "charging-locations",
        "climate/start",
        "climate/stop",
        "climate/temperature",
        "climate/window-heating",
        "climate/option/automatic-window-heating",
        "climate/option/climatisation-from-battery",
        "climate/option/zone-front-left",
        "climate/option/zone-front-right",
        "departure-time/enabled",
        "departure-time/time",
        "departure-time/weekdays",
        "departure-time/repeat",
        "departure-time/charging",
        "departure-time/climate",
        "departure-time/settings",
    )

    @staticmethod
    def annotate_vehicle_source(
        value: VehicleData,
        previous: VehicleData | None,
        stale_after_minutes: int,
        energy_protection_last_seen_at: str = "",
    ) -> VehicleData:
        if value.status == "C":
            stale_after_minutes = min(stale_after_minutes, charging_stale_minutes())
        value.sourceAgeMinutes = value.syncAgeMinutes
        value.sourceFreshnessKnown = value.sourceAgeMinutes is not None
        value.sourceStale = (
            value.sourceFreshnessKnown
            and value.sourceAgeMinutes >= stale_after_minutes
        )
        if value.observedAt and value.sourceAgeMinutes is not None:
            try:
                source_time = datetime.fromisoformat(value.observedAt) - timedelta(
                    minutes=value.sourceAgeMinutes
                )
                value.sourceObservedAt = source_time.isoformat(timespec="seconds")
            except ValueError:
                value.sourceObservedAt = ""
        previous_stale_count = (
            previous.consecutiveSourceStaleReads
            if isinstance(previous, VehicleData) and previous.sourceStale
            else 0
        )
        value.consecutiveSourceStaleReads = (
            previous_stale_count + 1 if value.sourceStale else 0
        )
        if value.sourceStale:
            value.lastFreshVehicleDataAt = (
                previous.lastFreshVehicleDataAt
                if isinstance(previous, VehicleData)
                else ""
            )
        elif value.sourceFreshnessKnown:
            value.lastFreshVehicleDataAt = value.sourceObservedAt or value.observedAt
        else:
            value.lastFreshVehicleDataAt = (
                previous.lastFreshVehicleDataAt
                if isinstance(previous, VehicleData)
                else ""
            )
        value.vehicleEnergyProtectionLastSeenAt = (
            energy_protection_last_seen_at
            or (
                previous.vehicleEnergyProtectionLastSeenAt
                if isinstance(previous, VehicleData)
                else ""
            )
        )
        if isinstance(previous, VehicleData):
            value.capabilities = dict(value.capabilities or {})
            previous_capabilities = previous.capabilities or {}
            for capability in ("charging.max-current",):
                if (
                    capability not in value.capabilities
                    and capability in previous_capabilities
                ):
                    value.capabilities[capability] = previous_capabilities[
                        capability
                    ]
        return value

    def priority_pending(self) -> bool:
        with self.priority_lock:
            return self.priority_waiters > 0

    def background_loader(
        self, loader: Callable[[], T], cost: int, priority: bool = False,
        reserve_charge_budget: bool = False,
        budget_name: str = "",
    ) -> Callable[[], T]:
        def run() -> T:
            rest = getattr(self, "rest_mode", None)
            def yield_background() -> bool:
                if rest is not None and rest.paused:
                    raise ActionPriority("Background refresh paused manually")
                return not priority and self.priority_pending() and time.monotonic() < priority_yield_until

            priority_yield_until = (
                time.monotonic()
                + max(self.usage.background_min_interval, 0.25)
            )
            if priority:
                with self.priority_lock:
                    self.priority_waiters += 1
            try:
                yield_background()
                trip = getattr(self, "latest_trip", None)
                if budget_name in ("details", "location") and isinstance(trip, BackgroundCache):
                    with trip.lock:
                        trip_pending = (
                            trip.early_refresh_requested
                            and trip.next_attempt_monotonic <= time.monotonic()
                        )
                    if trip_pending:
                        raise TransientEndpointState(
                            "TRIP_REFRESH_PENDING",
                            "Routine read yielded to an early trip refresh",
                            retry_after_seconds=60,
                        )
                while self.reader.action_pending.is_set():
                    time.sleep(0.25)
                with self.background_preflight_lock:
                    reason = self.background_backoff.blocking_reason()
                    if reason:
                        raise TransientBackgroundState(
                            reason,
                            "Background refresh deferred by shared backoff",
                        )
                    try:
                        self.reader.require_background_adb_transport()
                    except TransientTransportState as exc:
                        self.background_backoff.record_failure_unless_active(
                            exc.reason
                        )
                        raise
                recovering = budget_name in ("details", "location") and (
                    self.background_backoff.recovery_pending(budget_name)
                )
                early = budget_name in ("details", "location") and getattr(
                    getattr(self, budget_name, None), "early_refresh_requested", False
                )
                self.usage.acquire_background(
                    cost,
                    yield_to=yield_background,
                    reserve=self.charge_budget_reserve if reserve_charge_budget else None,
                    **({"after_login": True} if recovering else {}),
                    **({"event_refresh": True} if early and not recovering else {}),
                    **({"budget_name": budget_name, "schedule": self.background_schedule}
                       if budget_name else {}),
                )
                self.reader.context.background = True
                try:
                    with rest.lock if rest is not None else nullcontext():
                        if rest is not None and rest.paused:
                            raise ActionPriority("Background refresh paused manually")
                        if recovering:
                            self.background_backoff.recovery_admitted(budget_name)
                        return loader()
                except VolkswagenRateLimit as exc:
                    self.usage.record_rate_limit(exc.reason)
                    raise
                finally:
                    self.reader.context.background = False
            finally:
                if priority:
                    with self.priority_lock:
                        self.priority_waiters -= 1

        return run

    def charge_budget_reserve(self) -> int:
        """Protect a short charge buffer without reserving the entire day."""
        interval = self.background_schedule()["charge"][1]
        return min(2, math.ceil(UsageLimiter.seconds_until_midnight(time.time()) / interval))

    @staticmethod
    def annotate_details(value: DetailData, previous: DetailData | None) -> DetailData:
        if not value.reportSourceAt:
            value.reportSourceAt = report_source_time(value.reportSyncAge, value.observedAt)
        if value.sectionErrors:
            repeated = previous is not None and previous.sectionErrors == value.sectionErrors
            value.partialReadCount = 1 + (previous.partialReadCount if repeated else 0)
        return value

    @staticmethod
    def detail_interval(value: DetailData | None, normal: float) -> float:
        if not value or not value.sectionErrors:
            return normal
        return min(normal, 3600 * 2 ** min(8, max(0, value.partialReadCount - 1)))

    def background_schedule(self) -> dict[str, tuple[int, float]]:
        schedule = dict(self.background_intervals)
        charge = getattr(self, "charge", None)
        if charge is not None:
            with charge.lock:
                value = charge.value
            schedule["charge"] = (1, max(1.0, charge.interval(value)))
        details = getattr(self, "details", None)
        if isinstance(details, BackgroundCache):
            schedule["details"] = (3, details.interval(details.value))
        if getattr(details, "last_read_error_category", "") == "VEHICLE_REPORT_NOT_READY":
            # Give an empty report a paced recovery attempt, rather than
            # excluding it for the full normal 12-hour details interval.
            schedule["details"] = (
                3, details.error_retry_intervals["VEHICLE_REPORT_NOT_READY"],
            )
        return schedule

    def __init__(self) -> None:
        self.mqtt: MqttPublisher | None = None
        self.reader = VolkswagenReader()
        self.usage = UsageLimiter()
        self.verified_app_version = os.getenv(
            "VERIFIED_APP_VERSION", "4.12.2"
        ).strip()
        self.priority_lock = threading.Lock()
        self.priority_waiters = 0
        self.action_pending_lock = threading.Lock()
        self.action_pending_count = 0
        charging_interval = float(os.getenv("CHARGING_INTERVAL_SECONDS", "300"))
        idle_interval = float(os.getenv("IDLE_INTERVAL_SECONDS", "900"))
        detail_interval = float(os.getenv("DETAIL_INTERVAL_SECONDS", "43200"))
        location_interval = float(os.getenv("LOCATION_INTERVAL_SECONDS", "14400"))
        trip_enabled = os.getenv("TRIP_POLL_ENABLED", "false").strip().lower() == "true"
        trip_interval = max(300.0, float(os.getenv("TRIP_INTERVAL_SECONDS", "3600")))
        self.background_intervals = {
            "charge": (1, max(1.0, idle_interval)),
            "details": (3, max(1.0, detail_interval)),
            "location": (1, max(1.0, location_interval)),
        }
        if trip_enabled:
            self.background_intervals["latest-trip"] = (2, trip_interval)
        error_retry_interval = float(
            os.getenv("BACKGROUND_ERROR_RETRY_SECONDS", "900")
        )
        transient_backoff_max = float(
            os.getenv("BACKGROUND_TRANSIENT_BACKOFF_MAX_SECONDS", "7200")
        )
        source_stale_after_minutes = int(
            os.getenv("SOURCE_STALE_AFTER_MINUTES", "60")
        )
        cache_dir = Path(
            os.getenv("CACHE_STATE_DIR", "/var/lib/vw-app-connector/cache")
        )
        self.rest_mode = RestMode(cache_dir / "rest-mode.json")
        self.background_backoff = BackgroundTransientBackoff(
            cache_dir / "background-backoff.json",
            base_seconds=error_retry_interval,
            max_seconds=transient_backoff_max,
        )
        self.reader.login_guard = self.background_backoff
        self.background_preflight_lock = threading.Lock()

        charge_interval = ChargeRefreshInterval(charging_interval, idle_interval)
        self.latest_trip = None
        self._last_driving_data_summary = ""

        def read_charge_with_trip_hint() -> VehicleData:
            def observe(summary: str, source_age: int | None) -> None:
                if source_age is None or source_age < source_stale_after_minutes:
                    self.observe_driving_data_summary(summary)

            return self.reader.read(on_driving_data=observe)

        def annotate_charge(
            value: VehicleData, previous: VehicleData | None
        ) -> VehicleData:
            notice_at, _notice_count = self.reader.energy_protection_telemetry()
            return self.annotate_vehicle_source(
                value,
                previous,
                source_stale_after_minutes,
                notice_at,
            )

        def charge_updated(name: str, value: VehicleData) -> None:
            charge_interval.observe(value)
            self._cache_updated(name, value)

        self.charge = BackgroundCache(
            "charge",
            self.background_loader(
                read_charge_with_trip_hint if trip_enabled else self.reader.read, 1,
                budget_name="charge",
            ),
            charge_interval,
            VehicleData,
            rest_mode=self.rest_mode,
            error_retry_interval=error_retry_interval,
            state_path=cache_dir / "charge.json",
            on_update=charge_updated,
            prepare_value=annotate_charge,
            shared_backoff=self.background_backoff,
            shared_backoff_reason=lambda value: (
                # A stricter warning during charging must not strand the other
                # caches behind a shared pause on every successful read.
                "SOURCE_DATA_STALE" if value.sourceStale and (
                    value.sourceAgeMinutes is not None
                    and value.sourceAgeMinutes >= source_stale_after_minutes
                ) else ""
            ),
            clears_shared_backoff=lambda value: (
                value.sourceAgeMinutes is not None
                and value.sourceAgeMinutes < source_stale_after_minutes
            ),
            on_refresh_state=lambda: self._refresh_state_updated("charge"),
        )
        if trip_enabled:
            def load_trip() -> TripData:
                with trip_cache.lock:
                    previous = trip_cache.value
                return self.reader.read_latest_trip(previous)

            trip_cache = BackgroundCache(
                "latest-trip", self.background_loader(
                    load_trip, 2, reserve_charge_budget=True, budget_name="latest-trip"
                ),
                lambda _: trip_interval,
                TripData, state_path=cache_dir / "latest-trip.json", auto_refresh=False,
                initial_delay=60,
                error_retry_interval=error_retry_interval,
                error_retry_intervals={
                    category: max(trip_interval, error_retry_interval)
                    for category in (
                        "TRIPS_NOT_EXPOSED", "TRIP_NOT_UPDATED", "TRIP_NOT_AVAILABLE",
                        "TRIP_ODOMETER_UNAVAILABLE", "TRIP_ODOMETER_REGRESSED",
                        "VEHICLE_REPORT_NOT_READY",
                    )
                },
                rest_mode=self.rest_mode, shared_backoff=self.background_backoff,
                on_refresh_state=lambda: self._refresh_state_updated("latest-trip"),
            )
            self.latest_trip = trip_cache

        self.details = BackgroundCache(
            "details",
            self.background_loader(
                self.reader.read_details, 3, priority=True, reserve_charge_budget=True,
                budget_name="details",
            ),
            lambda value: self.detail_interval(value, detail_interval),
            DetailData,
            prepare_value=self.annotate_details,
            rest_mode=self.rest_mode,
            initial_delay=600,
            error_retry_interval=error_retry_interval,
            state_path=cache_dir / "details.json",
            on_update=self._cache_updated,
            shared_backoff=self.background_backoff,
            error_retry_intervals={"VEHICLE_REPORT_NOT_READY": max(3600, error_retry_interval)},
            on_refresh_state=lambda: self._refresh_state_updated("details"),
        )
        self.location = BackgroundCache(
            "location",
            self.background_loader(
                self.reader.read_location, 1, priority=True, reserve_charge_budget=True,
                budget_name="location",
            ),
            lambda _: location_interval,
            LocationData,
            rest_mode=self.rest_mode,
            initial_delay=300,
            error_retry_interval=error_retry_interval,
            state_path=cache_dir / "location.json",
            on_update=self._cache_updated,
            shared_backoff=self.background_backoff,
            error_retry_intervals={
                "LOCATION_USER_CONTEXT_UNAVAILABLE": location_interval,
                "LOCATION_SERVICES_UNAVAILABLE": location_interval,
                "LOCATION_MAPS_UNAVAILABLE": location_interval,
                "LOCATION_GPS_UNAVAILABLE": location_interval,
            },
            on_refresh_state=lambda: self._refresh_state_updated("location"),
        )
        self.software = BackgroundCache(
            "software", self.reader.read_software, lambda _: detail_interval,
            SoftwareData, state_path=cache_dir / "software.json", auto_refresh=False,
            rest_mode=self.rest_mode,
            on_update=self._cache_updated,
            on_refresh_state=lambda: self._refresh_state_updated("software"),
        )

        # A persisted charge cache can still be younger than the parked
        # interval when the service starts. Queue one protected refresh so a
        # connection event missed while the connector was stopped does not
        # wait for the full idle interval. Existing usage protection remains
        # authoritative inside the background worker.
        self.background_backoff.on_login_recovered = self.queue_login_recovery
        self.queue_login_recovery()
        self.charge.request_early_refresh()

        self.vehicle_sync = VehicleSync(self, cache_dir / "vehicle-sync.json")
        self.refresh_events = RefreshEvents(self.vehicle_sync)
        threading.Thread(target=self.vehicle_sync.monitor, daemon=True,
                         name="sync-monitor").start()
        self.mqtt = MqttPublisher.from_environment(self.mqtt_state)
        if self.mqtt is not None:
            self.mqtt.start()
        self.action_jobs = ActionJobManager(self.action)
        if self.latest_trip is not None:
            self.latest_trip.start_worker()

    def queue_login_recovery(self) -> None:
        for cache in (self.location, self.details):
            if self.background_backoff.recovery_pending(cache.name):
                cache.request_login_recovery()

    def latest_trip_data(self) -> TripData:
        if self.latest_trip is None:
            return TripData(error="Trip polling is disabled", errorCategory="TRIPS_DISABLED")
        return self.latest_trip.get(trigger_refresh=False)

    def observe_driving_data_summary(self, summary: str) -> None:
        if self.latest_trip is None or not summary:
            return
        previous = self._last_driving_data_summary
        self._last_driving_data_summary = summary
        if previous and summary != previous:
            self.latest_trip.request_early_refresh()

    def _cache_updated(self, name: str, value: object) -> None:
        if self.mqtt is None:
            return
        try:
            self.mqtt.publish_state(name, value)
            self.mqtt.publish_state("health", self.health())
        except Exception:
            LOG.exception("MQTT update failed for %s", name)

    def refresh_activity(self) -> dict[str, dict[str, object]]:
        result = {}
        for name, attribute in (
            ("charge", "charge"), ("details", "details"), ("location", "location"),
            ("trips", "latest_trip"), ("software", "software"),
        ):
            cache = getattr(self, attribute, None)
            activity = (
                cache.activity() if isinstance(cache, BackgroundCache) else {
                    "refreshing": False, "refreshRequested": False,
                    "refreshStartedAt": "", "retryInSeconds": 0,
                }
            )
            activity["state"] = (
                "disabled" if cache is None else
                "running" if activity["refreshing"] else
                "waiting" if activity["retryInSeconds"] else
                "queued" if activity["refreshRequested"] else "idle"
            )
            result[name] = activity
        return result

    def _refresh_state_updated(self, name: str) -> None:
        if self.mqtt is None:
            return
        self.mqtt.publish_state("activity", self.refresh_activity())
        cache = getattr(self, "latest_trip" if name == "latest-trip" else name, None)
        if isinstance(cache, BackgroundCache):
            # Publish live progress without taking a new UI reading or changing
            # the timestamps on the retained vehicle measurement.
            self.mqtt.publish_state(name, cache.get(trigger_refresh=False))

    def mqtt_state(self) -> dict[str, object]:
        return {
            "charge": self.charge.get(),
            "details": self.details.get(),
            "location": self.location.get(),
            "software": self.software.get(),
            "health": self.health(),
            "activity": self.refresh_activity(),
        }

    @staticmethod
    def _cache_snapshot(cache: BackgroundCache[object]) -> dict[str, object]:
        with cache.lock:
            value = cache.value
            last_success_at = cache.last_success_at
            last_error_category = cache.last_error_category
        return {
            "available": value is not None and bool(last_success_at),
            "lastSuccessfulAt": last_success_at,
            "ageSeconds": round(cache.age()) if last_success_at else None,
            "stale": (
                bool(getattr(value, "stale", False))
                or (not cache.auto_refresh and cache.age() >= cache.interval(value))
            ) if value is not None else False,
            **cache.activity(),
            "lastErrorCategory": last_error_category,
        }

    def capabilities(self) -> dict[str, object]:
        health = self.health()
        supported = list(self.SUPPORTED_ACTIONS)
        read_only = [name for name in supported if not self.is_write_action(name)]
        write = [name for name in supported if self.is_write_action(name)]
        with self.charge.lock:
            charge_value = self.charge.value
        with self.details.lock:
            detail_value = self.details.value
        software_value = None
        software_cache = getattr(self, "software", None)
        if software_cache is not None:
            with software_cache.lock:
                software_value = software_cache.value
        charge_capabilities = (
            charge_value.capabilities
            if isinstance(charge_value, VehicleData) and charge_value.capabilities
            else {}
        )
        detail_capabilities = dict(
            detail_value.capabilities
            if isinstance(detail_value, DetailData) and detail_value.capabilities
            else {}
        )
        # Persisted detail caches from older connector versions only know the
        # aggregate departure-times.write flag. Normalize them without forcing
        # a Volkswagen app refresh so /capabilities immediately describes the
        # narrower, verified write surface.
        if "departure-times.enabled-write" not in detail_capabilities:
            legacy_departure_write = detail_capabilities.get(
                "departure-times.write"
            )
            if legacy_departure_write is not None:
                detail_capabilities["departure-times.enabled-write"] = bool(
                    legacy_departure_write
                )
        detail_capabilities["departure-times.editor-write"] = bool(
            detail_capabilities.get("departure-times.write")
        )
        evidence: dict[str, bool | None] = {
            "lock": charge_capabilities.get("vehicle.lock"),
            "unlock": charge_capabilities.get("vehicle.lock"),
            "charging/start": charge_capabilities.get("charging.start-stop"),
            "charging/stop": charge_capabilities.get("charging.start-stop"),
            "charging/target-soc": charge_capabilities.get("charging.target-soc"),
            "charging/max-current": charge_capabilities.get(
                "charging.max-current"
            ),
            "charging/mode": charge_capabilities.get("charging.mode"),
            "climate/start": charge_capabilities.get("climate.start-stop"),
            "climate/stop": charge_capabilities.get("climate.start-stop"),
            "climate/temperature": detail_capabilities.get(
                "climate.target-temperature"
            ),
            "climate/window-heating": detail_capabilities.get("climate.window-heating"),
            "climate/option/automatic-window-heating": detail_capabilities.get(
                "climate.automatic-window-heating"
            ),
            "climate/option/climatisation-from-battery": detail_capabilities.get(
                "climate.climatisation-from-battery"
            ),
            "climate/option/zone-front-left": detail_capabilities.get(
                "climate.zone-front-left"
            ),
            "climate/option/zone-front-right": detail_capabilities.get(
                "climate.zone-front-right"
            ),
        }
        evidence["departure-time/enabled"] = detail_capabilities.get(
            "departure-times.enabled-write",
            detail_capabilities.get("departure-times.write"),
        )
        for name in (
            "departure-time/time",
            "departure-time/weekdays",
            "departure-time/repeat",
            "departure-time/settings",
        ):
            evidence[name] = detail_capabilities.get(
                "departure-times.editor-write"
            )
        evidence["departure-time/charging"] = detail_capabilities.get(
            "departure-times.charging-write"
        )
        evidence["departure-time/climate"] = detail_capabilities.get(
            "departure-times.climate-write"
        )

        constraints: dict[str, dict[str, object]] = {
            "charging/target-soc": {
                "allowedValues": [50, 60, 70, 80, 90, 100]
            },
            "charging/mode": {
                "allowedValues": [
                    "immediate",
                    "preferred-times",
                    "departure",
                    "departure-climate",
                    "solar",
                    "bidirectional",
                    "discharge",
                ]
            },
            "climate/temperature": {"minimum": 15.5, "maximum": 30.0, "step": 0.5},
            "climate/window-heating": {"allowedValues": [False, True]},
            "climate/option/climatisation-from-battery": {"allowedValues": [False, True]},
            "departure-time/time": {
                "format": "HH:MM",
                "minuteStep": 5,
            },
            "departure-time/weekdays": {
                "allowedValues": list(VolkswagenReader.DEPARTURE_WEEKDAYS),
                "minimumItems": 1,
            },
            "departure-time/repeat": {
                "allowedValues": [False, True],
            },
            "departure-time/charging": {
                "allowedValues": [False, True],
            },
            "departure-time/climate": {
                "allowedValues": [False, True],
            },
        }
        dynamic_actions: dict[str, dict[str, object]] = {}
        for name in supported:
            observed = evidence.get(name)
            blocked_reason = ""
            if self.is_write_action(name) and not health.actionAvailable:
                blocked_reason = health.actionBlockedReason or "ACTION_UNAVAILABLE"
            elif observed is False:
                blocked_reason = "NOT_EXPOSED_BY_VEHICLE"
            elif observed is None and self.is_write_action(name):
                blocked_reason = "NOT_OBSERVED"
            dynamic_actions[name] = {
                "implemented": True,
                "observed": observed,
                "available": not blocked_reason,
                "reason": blocked_reason,
                **constraints.get(name, {}),
            }

        data_capabilities: dict[str, dict[str, object]] = {}
        data_fields = {
            "vehicle-report.battery-health": (
                detail_capabilities.get("vehicle-report.battery-health"), "details",
            ),
            "vehicle.software": (
                software_value.available
                if isinstance(software_value, SoftwareData)
                else None,
                "software",
            ),
            "charge.state-of-charge": (
                isinstance(charge_value, VehicleData) and charge_value.soc is not None,
                "charge",
            ),
            "charge.range": (
                isinstance(charge_value, VehicleData) and charge_value.range is not None,
                "charge",
            ),
            "vehicle.lock": (charge_capabilities.get("vehicle.lock"), "charge"),
            "vehicle-report.odometer": (
                detail_capabilities.get("vehicle-report.odometer"),
                "details",
            ),
            "vehicle-report.service": (
                detail_capabilities.get("vehicle-report.service"),
                "details",
            ),
            "vehicle-report.oil-service": (
                detail_capabilities.get("vehicle-report.oil-service"),
                "details",
            ),
            "vehicle-report.warnings": (
                detail_capabilities.get("vehicle-report.warnings"),
                "details",
            ),
            "departure-times": (
                detail_capabilities.get("departure-times.read"),
                "details",
            ),
            "charging-locations": (
                detail_capabilities.get("departure-times.charging-locations"),
                "details",
            ),
        }
        for name, (available, source) in data_fields.items():
            data_capabilities[name] = {
                "observed": available,
                "available": available is True,
                "reason": (
                    "" if available is True else
                    "NOT_EXPOSED_BY_VEHICLE" if available is False else
                    "NOT_OBSERVED"
                ),
                "source": source,
            }
        return {
            "version": 2,
            "status": health.status,
            "readEndpoints": {
                "charge": True,
                "details": True,
                "location": True,
                "software": True,
                "latestTrip": True,
                "health": True,
                "capabilities": True,
                "metrics": True,
                "diagnostics": True,
            },
            "administrativeEndpoints": {
                "cooldownProbe": "/admin/cooldown/probe",
                "chargeRefresh": "/admin/refresh/charge",
                "loginCheck": "/admin/login/check",
                "vehicleSync": "/admin/vehicle/sync",
                "tripRefresh": "/admin/refresh/trips",
            },
            "features": {
                "adbMode": health.adbMode,
                "adbTransport": health.adbTransport,
                "adbWifiFallbackConfigured": health.adbWifiConfigured,
                "appVersion": health.appVersion,
                "verifiedAppVersion": health.verifiedAppVersion,
                "appVersionVerified": health.appVersionVerified,
                "mqtt": self.mqtt is not None,
                "cachePersistence": True,
                "tripPolling": getattr(self, "latest_trip", None) is not None,
                "sourceFreshness": True,
                "adaptiveTransientBackoff": True,
                "asyncActions": True,
                "cooldownProbe": True,
                "earlyChargeRefresh": True,
                "diagnosticsIndex": True,
                "germanLocalization": True,
                "englishLocalization": True,
            },
            "actions": {
                "available": health.actionAvailable,
                "blockedReason": health.actionBlockedReason,
                "readOnlyAvailable": True,
                "supported": supported,
                "readOnly": read_only,
                "write": write,
                "byName": dynamic_actions,
            },
            "vehicle": {
                "data": data_capabilities,
                "features": {
                    **charge_capabilities,
                    **detail_capabilities,
                },
            },
            "caches": {
                "charge": self._cache_snapshot(self.charge),  # type: ignore[arg-type]
                "details": self._cache_snapshot(self.details),  # type: ignore[arg-type]
                "location": self._cache_snapshot(self.location),  # type: ignore[arg-type]
                **({"software": self._cache_snapshot(self.software)} if hasattr(self, "software") else {}),
                **({"trips": self._cache_snapshot(self.latest_trip)}
                   if getattr(self, "latest_trip", None) is not None else {}),
            },
            "usage": self.usage.snapshot(),
        }

    @staticmethod
    def _metric_label(value: str) -> str:
        return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")

    def metrics_text(self) -> str:
        health = self.health()
        usage = self.usage.snapshot()
        caches = {
            "charge": self.charge,
            "details": self.details,
            "location": self.location,
            **({"software": self.software} if hasattr(self, "software") else {}),
        }
        lines = [
            "# HELP vw_app_connector_up Connector health status, 1 when not error.",
            "# TYPE vw_app_connector_up gauge",
            f'vw_app_connector_up{{status="{self._metric_label(health.status)}"}} '
            f"{1 if health.status != 'error' else 0}",
            "# HELP vw_app_connector_action_available Write actions allowed by the app-version guard.",
            "# TYPE vw_app_connector_action_available gauge",
            f"vw_app_connector_action_available {1 if health.actionAvailable else 0}",
            "# HELP vw_app_connector_usage_used Current local-day usage counter.",
            "# TYPE vw_app_connector_usage_used gauge",
            f'vw_app_connector_usage_used{{kind="background"}} {usage["backgroundUsed"]}',
            f'vw_app_connector_usage_used{{kind="actions"}} {usage["actionsUsed"]}',
            "# HELP vw_app_connector_usage_limit Current local-day usage limit.",
            "# TYPE vw_app_connector_usage_limit gauge",
            f'vw_app_connector_usage_limit{{kind="background"}} {usage["backgroundLimit"]}',
            f'vw_app_connector_usage_limit{{kind="actions"}} {usage["actionsLimit"]}',
            "# HELP vw_app_connector_cooldown_seconds Active Volkswagen rate-limit cooldown.",
            "# TYPE vw_app_connector_cooldown_seconds gauge",
            f'vw_app_connector_cooldown_seconds {usage["cooldownSeconds"]}',
            "# HELP vw_app_connector_background_backoff_seconds Shared pause after transient Volkswagen states.",
            "# TYPE vw_app_connector_background_backoff_seconds gauge",
            "vw_app_connector_background_backoff_seconds{reason=\""
            f'{self._metric_label(health.backgroundBackoffReason)}"}} '
            f"{health.backgroundBackoffSeconds}",
            "# HELP vw_app_connector_vehicle_source_age_minutes Age reported by the Volkswagen app for vehicle data.",
            "# TYPE vw_app_connector_vehicle_source_age_minutes gauge",
            "# HELP vw_app_connector_phone_battery_level_percent Android phone battery level.",
            "# TYPE vw_app_connector_phone_battery_level_percent gauge",
        ]
        if health.phoneBatteryLevel is not None:
            lines.append(
                f"vw_app_connector_phone_battery_level_percent {health.phoneBatteryLevel}"
            )
        if health.vehicleSourceAgeMinutes is not None:
            lines.append(
                f"vw_app_connector_vehicle_source_age_minutes {health.vehicleSourceAgeMinutes}"
            )
        lines.extend(
            [
                "# HELP vw_app_connector_vehicle_source_stale Vehicle data exceeds the configured source-age threshold.",
                "# TYPE vw_app_connector_vehicle_source_stale gauge",
                f"vw_app_connector_vehicle_source_stale {1 if health.vehicleSourceStale else 0}",
                "# HELP vw_app_connector_vehicle_source_freshness_known Whether the Volkswagen app reported a source age.",
                "# TYPE vw_app_connector_vehicle_source_freshness_known gauge",
                f"vw_app_connector_vehicle_source_freshness_known {1 if health.vehicleSourceFreshnessKnown else 0}",
                "# HELP vw_app_connector_vehicle_source_stale_reads Consecutive source-stale charge reads.",
                "# TYPE vw_app_connector_vehicle_source_stale_reads gauge",
                f"vw_app_connector_vehicle_source_stale_reads {health.vehicleConsecutiveSourceStaleReads}",
                "# HELP vw_app_connector_vehicle_energy_protection_notices_total Energy-protection notices observed in this process.",
                "# TYPE vw_app_connector_vehicle_energy_protection_notices_total counter",
                f"vw_app_connector_vehicle_energy_protection_notices_total {health.vehicleEnergyProtectionNoticeCount}",
            ]
        )
        lines.extend(
            [
                "# HELP vw_app_connector_cache_age_seconds Seconds since a cache last refreshed successfully.",
                "# TYPE vw_app_connector_cache_age_seconds gauge",
            ]
        )
        for name, cache in caches.items():
            with cache.lock:
                last_success_at = cache.last_success_at
                refreshing = cache.refreshing
                last_error_category = cache.last_error_category
            if last_success_at:
                lines.append(
                    f'vw_app_connector_cache_age_seconds{{cache="{name}"}} '
                    f"{round(cache.age())}"
                )
            lines.append(
                f'vw_app_connector_cache_refreshing{{cache="{name}"}} '
                f"{1 if refreshing else 0}"
            )
            lines.append(
                f'vw_app_connector_cache_error{{cache="{name}",category="'
                f'{self._metric_label(last_error_category)}"}} '
                f"{1 if last_error_category else 0}"
            )
        lines.extend(
            [
                "# HELP vw_app_connector_adb_transport Current ADB transport selected by the connector.",
                "# TYPE vw_app_connector_adb_transport gauge",
                f'vw_app_connector_adb_transport{{transport="{self._metric_label(health.adbTransport)}"}} 1',
                "# HELP vw_app_connector_app_version_info Installed and verified Volkswagen app versions.",
                "# TYPE vw_app_connector_app_version_info gauge",
                "vw_app_connector_app_version_info{"
                f'app_version="{self._metric_label(health.appVersion)}",'
                f'verified_app_version="{self._metric_label(health.verifiedAppVersion)}",'
                f'verified="{str(health.appVersionVerified).lower()}"'
                "} 1",
            ]
        )
        return "\n".join(lines) + "\n"

    def diagnostics_index(self, limit: int = 20) -> dict[str, object]:
        groups: dict[str, dict[str, object]] = {}
        try:
            files = sorted(
                self.reader.diagnostics_dir.glob("*"),
                key=lambda path: path.stat().st_mtime,
                reverse=True,
            )
        except OSError:
            files = []
        for path in files:
            if path.suffix not in (".txt", ".xml", ".png"):
                continue
            stem = path.stem
            if "-" not in stem:
                continue
            _stamp, category = stem.rsplit("-", 1)
            group = groups.setdefault(
                stem,
                {
                    "id": stem,
                    "category": category.upper(),
                    "createdAt": "",
                    "artifacts": {
                        "summary": False,
                        "uiDump": False,
                        "screenshot": False,
                    },
                    "errorType": "",
                    "artifactBytes": 0,
                },
            )
            try:
                modified = datetime.fromtimestamp(
                    path.stat().st_mtime
                ).astimezone().isoformat(timespec="seconds")
                if not group["createdAt"] or modified < group["createdAt"]:
                    group["createdAt"] = modified
                group["artifactBytes"] = int(group["artifactBytes"]) + path.stat().st_size
            except OSError:
                pass
            artifacts = group["artifacts"]
            assert isinstance(artifacts, dict)
            if path.suffix == ".txt":
                artifacts["summary"] = True
                try:
                    first_line = path.read_text(encoding="utf-8").splitlines()[0]
                    group["errorType"] = first_line.split(":", 1)[0][:80]
                except (IndexError, OSError, UnicodeDecodeError):
                    pass
            elif path.suffix == ".xml":
                artifacts["uiDump"] = True
            elif path.suffix == ".png":
                artifacts["screenshot"] = True
        entries = sorted(
            groups.values(),
            key=lambda item: str(item.get("createdAt", "")),
            reverse=True,
        )[:limit]
        return {
            "diagnosticsDirConfigured": True,
            "count": len(entries),
            "entries": entries,
        }

    @staticmethod
    def version_policy(
        app_version: str, verified_app_version: str
    ) -> tuple[bool, str]:
        if not verified_app_version:
            return True, ""
        if not app_version:
            return False, "APP_VERSION_UNKNOWN"
        if app_version != verified_app_version:
            return False, "UNVERIFIED_APP_VERSION"
        return True, ""

    @classmethod
    def is_write_action(cls, name: str) -> bool:
        return name not in cls.READ_ONLY_ACTIONS

    @staticmethod
    def supports_action(name: str) -> bool:
        return (
            name in AppState.SUPPORTED_ACTIONS
            or name.startswith("climate/option/")
            or name.startswith("charging/option/")
            or name.startswith("charging-location/option/")
        )

    def ensure_action_allowed(self, name: str, app_version: str | None = None) -> None:
        if getattr(self, "rest_mode", None) is not None and self.rest_mode.paused:
            raise ActionQuarantined("REST_MODE_PAUSED", "", self.verified_app_version)
        if not self.is_write_action(name):
            return
        guard = getattr(self, "background_backoff", None)
        if isinstance(guard, BackgroundTransientBackoff) and guard.login_required:
            raise ActionQuarantined("LOGIN_REQUIRED", app_version or "", self.verified_app_version)
        actual = (
            app_version
            if app_version is not None
            else self.reader.phone_health().appVersion
        )
        available, reason = self.version_policy(
            actual, self.verified_app_version
        )
        if not available:
            raise ActionQuarantined(
                reason,
                actual,
                self.verified_app_version,
            )

    def submit_action(
        self,
        name: str,
        query: dict[str, list[str]],
        idempotency_key: str = "",
    ) -> dict[str, object]:
        if not self.supports_action(name):
            raise KeyError(name)
        self.ensure_action_allowed(name)
        return self.action_jobs.submit(name, query, idempotency_key)

    def action_job(self, job_id: str) -> dict[str, object] | None:
        return self.action_jobs.snapshot(job_id)

    def _begin_action(self) -> None:
        with self.action_pending_lock:
            self.action_pending_count += 1
            self.reader.action_pending.set()

    def _end_action(self) -> None:
        with self.action_pending_lock:
            self.action_pending_count = max(0, self.action_pending_count - 1)
            if not self.action_pending_count:
                self.reader.action_pending.clear()

    def action(self, name: str, query: dict[str, list[str]]) -> object:
        if not self.supports_action(name):
            raise KeyError(name)
        self.ensure_action_allowed(name)
        self._begin_action()
        try:
            self.usage.acquire_action()
            rest = getattr(self, "rest_mode", None)
            with rest.lock if rest is not None else nullcontext():
                self.ensure_action_allowed(name)
                return self._action(name, query)
        except VolkswagenRateLimit as exc:
            self.usage.record_rate_limit(exc.reason)
            raise
        except TransientVolkswagenState as exc:
            self.background_backoff.record_failure(exc.reason)
            raise
        finally:
            self._end_action()

    def _action(self, name: str, query: dict[str, list[str]]) -> object:
        if name == "software/refresh":
            return self.software.refresh(raise_errors=True)
        if name == "climate/stop":
            vehicle, window_heating = self.reader.stop_climate()
            return {
                **asdict(self.charge.set_value(vehicle)),
                "windowHeatingActive": window_heating,
            }
        actions: dict[str, Callable[[], object]] = {
            "lock": lambda: self.reader.set_locked(True),
            "unlock": lambda: self.reader.set_locked(False),
            "charging/start": lambda: self.reader.set_charging(True),
            "charging/stop": lambda: self.reader.set_charging(False),
            "climate/start": lambda: self.reader.set_climater(True),
        }
        if name in actions:
            value = actions[name]()
            return self.charge.set_value(value)  # type: ignore[arg-type]
        if name == "climate/temperature":
            value = float(query["value"][0])
            desired = self.reader.set_target_temperature(value)
            with self.details.lock:
                current = self.details.value or DetailData()
            details = replace(
                current,
                targetTemperatureC=desired,
                observedAt=datetime.now().astimezone().isoformat(timespec="seconds"),
            )
            return self.details.patch_value(details)
        if name == "climate/window-heating" or name.startswith("climate/option/"):
            supplied = query["value"][0].casefold()
            true_values = ("1", "true", "on")
            boolean_values = (*true_values, "0", "false", "off")
            if name in ("climate/window-heating", "climate/option/climatisation-from-battery"):
                if supplied not in boolean_values:
                    raise ValueError("Climate value must be a boolean")
            desired = supplied in true_values
            capability = None
            if name == "climate/window-heating":
                with_climatisation = query.get("withClimatisation", ["false"])[0].casefold()
                if with_climatisation not in boolean_values:
                    raise ValueError("withClimatisation must be a boolean")
                verified = self.reader.set_window_heating(
                    desired, with_climatisation in true_values
                )
                attribute = "windowHeatingActive"
                capability = "climate.window-heating"
            elif name == "climate/option/climatisation-from-battery":
                verified = self.reader.set_climatisation_from_battery(desired)
                attribute = "climatisationFromBattery"
                capability = "climate.climatisation-from-battery"
            else:
                option = name.removeprefix("climate/option/")
                verified = self.reader.set_climate_option(option, desired)
                attribute = {
                    "automatic-window-heating": "automaticWindowHeating",
                    "zone-front-left": "climateZoneFrontLeft",
                    "zone-front-right": "climateZoneFrontRight",
                }[option]
            with self.details.lock:
                current = self.details.value or DetailData()
            changes = {attribute: verified}
            if capability is not None:
                changes["capabilities"] = {**(current.capabilities or {}), capability: True}
            details = replace(
                current,
                observedAt=datetime.now().astimezone().isoformat(timespec="seconds"),
                **changes,
            )
            return self.details.patch_value(details)
        if name.startswith("departure-time/"):
            index = int(query["index"][0])
            kind = name.removeprefix("departure-time/")
            if kind == "settings":
                result = self.reader.get_departure_time_settings(index)
                with self.details.lock:
                    current = self.details.value or DetailData()
                departures = [
                    dict(item) for item in (current.departureTimes or [])
                ]
                while len(departures) < index:
                    departures.append({"index": len(departures) + 1})
                departures[index - 1].update(result)
                capabilities = dict(current.capabilities or {})
                capabilities["departure-times.charging-write"] = (
                    result.get("charging") is not None
                )
                capabilities["departure-times.climate-write"] = (
                    result.get("climate") is not None
                )
                capabilities["departure-times.preferred-times-read"] = bool(
                    result.get("preferredTimesAvailable")
                )
                self.details.patch_value(
                    replace(
                        current,
                        departureTimes=departures,
                        capabilities=capabilities,
                        observedAt=datetime.now()
                        .astimezone()
                        .isoformat(timespec="seconds"),
                    )
                )
                return result
            if kind == "enabled":
                desired = query["value"][0].casefold() in ("1", "true", "on")
                result = self.reader.set_departure_time_enabled(index, desired)
            else:
                result = self.reader.set_departure_time_value(
                    index, kind, query["value"][0]
                )
            with self.details.lock:
                current = self.details.value or DetailData()
            departures = [dict(item) for item in (current.departureTimes or [])]
            while len(departures) < index:
                departures.append({"index": len(departures) + 1})
            departures[index - 1].update(result)
            capabilities = dict(current.capabilities or {})
            capabilities["departure-times.read"] = True
            capabilities["departure-times.write"] = True
            capabilities["departure-times.enabled-write"] = True
            capabilities["departure-times.editor-write"] = True
            details = replace(
                current,
                departureTimes=departures,
                capabilities=capabilities,
                observedAt=datetime.now().astimezone().isoformat(timespec="seconds"),
            )
            self.details.patch_value(details)
            return result
        if name == "charging/target-soc":
            settings = self.reader.set_target_soc(int(query["value"][0]))
            with self.charge.lock:
                current = self.charge.value
            if current is not None:
                self.charge.patch_value(
                    replace(current, targetSoc=settings.targetSoc)
                )
            return settings
        if name == "charging/max-current":
            return self.reader.set_max_charging_current(int(query["value"][0]))
        if name == "charging/mode":
            self.reader.set_charging_mode(query["value"][0])
            return self.charge.set_value(self.reader.read())
        if name == "charging/settings":
            settings = self.reader.get_charging_settings()
            with self.charge.lock:
                current = self.charge.value or VehicleData()
            capabilities = dict(current.capabilities or {})
            capabilities["charging.max-current"] = (
                settings.maxChargingCurrentA is not None
            )
            self.charge.patch_value(
                replace(
                    current,
                    targetSoc=(
                        settings.targetSoc
                        if settings.targetSoc is not None
                        else current.targetSoc
                    ),
                    capabilities=capabilities,
                )
            )
            return settings
        if name.startswith("charging/option/"):
            desired = query["value"][0].casefold() in ("1", "true", "on")
            option = name.removeprefix("charging/option/")
            return self.reader.set_charging_option(option, desired)
        if name.startswith("charging-location/option/"):
            desired = query["value"][0].casefold() in ("1", "true", "on")
            option = name.removeprefix("charging-location/option/")
            return self.reader.set_charging_location_option(
                query["name"][0], option, desired
            )
        if name == "charging-location/settings":
            return self.reader.get_charging_location_settings(query["name"][0])
        if name.startswith("charging-location/"):
            kind = name.removeprefix("charging-location/")
            return self.reader.set_charging_location_percentage(
                query["name"][0], kind, int(query["value"][0])
            )
        if name == "charging-locations":
            return self.reader.list_charging_locations()
        raise KeyError(name)

    def probe_cooldown(self) -> dict[str, object]:
        rest = getattr(self, "rest_mode", None)
        with rest.lock if rest is not None else nullcontext():
            if rest is not None and rest.paused:
                raise CooldownProbeRejected("REST_MODE_PAUSED", "Resume manual rest mode first")
            return self._probe_cooldown()

    def _probe_cooldown(self) -> dict[str, object]:
        health = self.reader.phone_health()
        if health.adbState != "device":
            raise CooldownProbeRejected(
                "ADB_UNAVAILABLE",
                "Cooldown probe requires an authorized ADB device",
            )
        verified, reason = self.version_policy(
            health.appVersion, self.verified_app_version
        )
        if not verified:
            raise CooldownProbeRejected(
                reason,
                "Cooldown probe requires the verified Volkswagen app version",
            )
        expected_until = self.usage.begin_cooldown_probe()
        self.usage.acquire_background(1, bypass_cooldown=True)
        self.reader.context.background = True
        try:
            try:
                value = self.reader.read()
            except TransientVolkswagenState as exc:
                self.background_backoff.record_failure(exc.reason)
                raise
        finally:
            self.reader.context.background = False
        if not self.usage.clear_rate_limit(expected_until):
            raise CooldownProbeRejected(
                "COOLDOWN_CHANGED",
                "Cooldown changed while the probe was running",
            )
        self.charge.set_value(value)
        LOG.info("Volkswagen rate-limit cooldown cleared after successful probe")
        return {
            "status": "succeeded",
            "cooldownCleared": True,
            "usage": self.usage.snapshot(),
            "charge": asdict(value),
        }

    def request_login_check(self) -> dict[str, object]:
        if self.rest_mode.paused:
            return {"status": "paused", "reason": "REST_MODE_PAUSED"}
        if not self.background_backoff.login_required:
            return self.request_charge_refresh()
        result = self.charge.request_early_refresh(login_probe=True)
        result.update(budgetCost=1, minimumIntervalPreserved=True,
                      cooldownPreserved=True, loginCheck=True)
        return result

    def request_charge_refresh(self) -> dict[str, object]:
        if getattr(self, "rest_mode", None) is not None and self.rest_mode.paused:
            return {"status": "paused", "reason": "REST_MODE_PAUSED"}
        result = self.charge.request_early_refresh()
        result["budgetCost"] = 1
        result["minimumIntervalPreserved"] = True
        result["cooldownPreserved"] = True
        result["backgroundBackoffPreserved"] = True
        return result

    def request_trip_refresh(self) -> dict[str, object]:
        trip = getattr(self, "latest_trip", None)
        if trip is None:
            return {"status": "disabled", "reason": "TRIPS_DISABLED"}
        if getattr(self, "rest_mode", None) is not None and self.rest_mode.paused:
            return {"status": "paused", "reason": "REST_MODE_PAUSED"}
        result = trip.request_early_refresh()
        result["budgetCost"] = 2
        result["minimumIntervalPreserved"] = True
        result["cooldownPreserved"] = True
        result["backgroundBackoffPreserved"] = True
        result["budgetPacingPreserved"] = True
        return result

    def set_rest_mode(self, paused: bool) -> dict[str, object]:
        # Drain an already-running background read before acknowledging pause.
        # Synchronize with the usage guard so a waiting worker cannot debit
        # budget after pause has been acknowledged.
        with self.rest_mode.lock:
            with self.usage.lock:
                changed = self.rest_mode.set(paused)
        if not paused and changed:
            self.charge.request_early_refresh()
            if getattr(self, "latest_trip", None) is not None:
                self.latest_trip.request_early_refresh()
        if self.mqtt is not None:
            for name, value in self.mqtt_state().items():
                self.mqtt.publish_state(name, value)
        return {"paused": self.rest_mode.paused, "since": self.rest_mode.since,
                "reason": "manual" if self.rest_mode.paused else "", "changed": changed}

    def health(self) -> HealthData:
        value = self.reader.phone_health()
        if hasattr(self, "vehicle_sync"):
            value.vehicleSync = self.vehicle_sync.snapshot()
            events = value.vehicleSync.get("events", {})
            value.vehicleSync["events"] = {
                name: events[name] for name in ("details", "location") if name in events
            }
            checked = events.get("checkedSync") == value.vehicleSync.get("lastReadbackAt")
            value.vehicleSync["warningLights"] = {
                "state": events.get("warningState", "unknown") if checked else "unknown",
                "unchangedCount": events.get("unchangedCount", 0),
                "paused": events.get("unchangedCount", 0) >= 2,
                "tripDetailsDue": events.get("tripDue", 0),
            }
            detail = self.details.value
            if detail:
                value.vehicleSync["warningLights"]["sourceAt"] = detail.warningLightsSourceAt
                value.vehicleSync["reportSourceAt"] = detail.reportSourceAt or report_source_time(
                    detail.reportSyncAge, detail.observedAt
                )
        rest = getattr(self, "rest_mode", None)
        if rest is not None:
            value.restModePaused = rest.paused
            value.restModeSince = rest.since
            value.restModeReason = "manual" if rest.paused else ""
        value.verifiedAppVersion = self.verified_app_version
        value.appVersionVerified, value.actionBlockedReason = self.version_policy(
            value.appVersion, self.verified_app_version
        )
        value.actionAvailable = value.appVersionVerified
        if value.restModePaused:
            value.actionAvailable = False
            value.actionBlockedReason = "REST_MODE_PAUSED"
        value.chargeLastSuccessfulAt = self.charge.last_success_at
        value.chargeAgeSeconds = (
            round(self.charge.age()) if self.charge.last_success_at else None
        )
        value.chargeRefreshing = self.charge.refreshing
        value.refreshActivity = self.refresh_activity()
        value.detailLastSuccessfulAt = self.details.last_success_at
        value.detailAgeSeconds = (
            round(self.details.age()) if self.details.last_success_at else None
        )
        value.locationLastSuccessfulAt = self.location.last_success_at
        value.locationAgeSeconds = (
            round(self.location.age()) if self.location.last_success_at else None
        )
        value.locationErrorCategory = str(
            getattr(self.location, "last_error_category", "")
        )
        charge_value = self.charge.value
        if isinstance(charge_value, VehicleData):
            charge_value = current_charge_freshness(charge_value)
            value.vehicleSourceAgeMinutes = charge_value.sourceAgeMinutes
            value.vehicleSourceFreshnessKnown = charge_value.sourceFreshnessKnown
            value.vehicleSourceStale = charge_value.sourceStale
            value.vehicleConsecutiveSourceStaleReads = (
                charge_value.consecutiveSourceStaleReads
            )
            value.vehicleLastFreshDataAt = charge_value.lastFreshVehicleDataAt
            value.vehicleEnergyProtectionLastSeenAt = (
                charge_value.vehicleEnergyProtectionLastSeenAt
            )
        if isinstance(self.reader, VolkswagenReader):
            notice_at, notice_count = self.reader.energy_protection_telemetry()
            value.vehicleEnergyProtectionLastSeenAt = (
                notice_at or value.vehicleEnergyProtectionLastSeenAt
            )
            value.vehicleEnergyProtectionNoticeCount = notice_count
        background_backoff = getattr(self, "background_backoff", None)
        if isinstance(background_backoff, BackgroundTransientBackoff):
            value.loginRequired = background_backoff.login_required
            if value.loginRequired and not value.restModePaused:
                value.actionAvailable = False
                value.actionBlockedReason = "LOGIN_REQUIRED"
            backoff = background_backoff.snapshot()
            value.backgroundBackoffSeconds = int(backoff["seconds"])
            value.backgroundBackoffReason = str(backoff["reason"])
            value.backgroundBackoffUntil = str(backoff["until"])
            value.backgroundBackoffFailureCount = int(backoff["failureCount"])
        usage = self.usage.snapshot()
        value.usageBackgroundUsed = int(usage["backgroundUsed"])
        value.usageBackgroundLimit = int(usage["backgroundLimit"])
        value.usageActionsUsed = int(usage["actionsUsed"])
        value.usageActionsLimit = int(usage["actionsLimit"])
        value.usageCooldownSeconds = int(usage["cooldownSeconds"])
        value.usageCooldownReason = str(usage.get("cooldownReason", ""))
        value.usageCooldownUntil = str(usage.get("cooldownUntil", ""))
        value.usageCooldownProbeAvailableInSeconds = int(
            usage.get("cooldownProbeAvailableInSeconds", 0)
        )
        status_reasons: list[str] = []

        def add_status_reason(reason: str) -> None:
            if reason and reason not in status_reasons:
                status_reasons.append(reason)

        if value.loginRequired:
            add_status_reason("LOGIN_REQUIRED")
        if self.charge.value is None:
            add_status_reason("CHARGE_DATA_UNAVAILABLE")
        if value.adbState != "device":
            add_status_reason("ADB_UNAVAILABLE")
        if self.charge.value is None or value.adbState != "device":
            value.status = "error"
        else:
            paced_current = (
                getattr(self.charge, "last_error_category", "") == "BACKGROUND_BUDGET_PACED"
                and isinstance(charge_value, VehicleData) and not charge_value.stale
                and self.charge.age() < self.charge.interval(charge_value)
            )
            if self.charge.last_error and not paced_current and (
                value.loginRequired or getattr(self.charge, "last_error_category", "") != "LOGIN_REQUIRED"
            ):
                add_status_reason(
                    str(
                        getattr(self.charge, "last_error_category", "")
                        or "CHARGE_REFRESH_FAILED"
                    )
                )
            if value.usageCooldownSeconds:
                add_status_reason(
                    value.usageCooldownReason or "RATE_LIMIT_COOLDOWN"
                )
            if (
                value.backgroundBackoffSeconds
                and value.backgroundBackoffReason != "SOURCE_DATA_STALE"
            ):
                add_status_reason(
                    value.backgroundBackoffReason or "BACKGROUND_BACKOFF"
                )
            if not value.actionAvailable:
                add_status_reason(
                    value.actionBlockedReason or "ACTIONS_UNAVAILABLE"
                )
            if value.locationErrorCategory in (
                "LOCATION_USER_CONTEXT_UNAVAILABLE",
                "LOCATION_SERVICES_UNAVAILABLE",
                "LOCATION_MAPS_UNAVAILABLE",
                "LOCATION_GPS_UNAVAILABLE",
            ):
                add_status_reason(value.locationErrorCategory)
            if status_reasons:
                value.status = "degraded"
        if any(
            getattr(cache, "last_error_category", "") == "APP_INTERACTION_REQUIRED"
            for cache in (
                self.charge, self.details, self.location,
                getattr(self, "latest_trip", None), getattr(self, "software", None),
            )
        ):
            add_status_reason("APP_INTERACTION_REQUIRED")
            if value.status == "ok":
                value.status = "degraded"
        section_errors = getattr(getattr(self.details, "value", None), "sectionErrors", None)
        if section_errors:
            add_status_reason("DETAIL_DATA_PARTIAL")
            if "VEHICLE_REPORT_NOT_READY" in section_errors.values():
                add_status_reason("VEHICLE_REPORT_NOT_READY")
        for name, cache in (
            ("DETAIL", self.details), ("LOCATION", self.location),
            ("TRIP", getattr(self, "latest_trip", None)),
        ):
            if (
                getattr(cache, "last_error_category", "") == "VEHICLE_REPORT_NOT_READY"
                or getattr(cache, "last_read_error_category", "") == "VEHICLE_REPORT_NOT_READY"
            ):
                add_status_reason("VEHICLE_REPORT_NOT_READY")
            if (
                isinstance(cache, BackgroundCache)
                and (cache.last_success_at or cache.last_error_category)
                and cache.age() >= max(3600, 2 * cache.interval(cache.value))
            ):
                add_status_reason(f"{name}_DATA_STALE")
        if status_reasons and value.status == "ok":
            value.status = "degraded"
        value.statusReasons = tuple(status_reasons)
        value.dataWarnings = (
            ("SOURCE_DATA_STALE",) if value.vehicleSourceStale else ()
        )
        if any(
            getattr(cache, "last_error_category", "") == "BACKGROUND_BUDGET_RESERVED"
            for cache in (
                self.details, self.location, getattr(self, "latest_trip", None),
            )
        ):
            value.dataWarnings += ("BACKGROUND_BUDGET_RESERVED",)
        if any(
            getattr(cache, "last_error_category", "") == "BACKGROUND_BUDGET_PACED"
            for cache in (
                self.charge, self.details, self.location, getattr(self, "latest_trip", None),
            )
        ):
            value.dataWarnings += ("BACKGROUND_BUDGET_PACED",)
        return value


class RequestHandler(BaseHTTPRequestHandler):
    state: AppState
    api_key: str

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        job_prefix = "/actions/"
        if path.startswith(job_prefix):
            supplied_key = self.headers.get("X-API-Key", "")
            if not self.api_key or not hmac.compare_digest(
                supplied_key, self.api_key
            ):
                self.send_error(401)
                return
            job = self.state.action_job(path.removeprefix(job_prefix))
            if job is None:
                self.send_error(404)
                return
            self.send_json(job, 200)
            return
        if path == "/health":
            value = self.state.health()
            self.send_json(asdict(value), 200 if value.status != "error" else 503)
            return
        if path == "/capabilities":
            self.send_json(self.state.capabilities(), 200)
            return
        if path == "/metrics":
            self.send_text(
                self.state.metrics_text(),
                200,
                "text/plain; version=0.0.4; charset=utf-8",
            )
            return
        if path == "/diagnostics":
            query = parse_qs(urlparse(self.path).query)
            try:
                limit = max(1, min(100, int(query.get("limit", ["20"])[0])))
            except ValueError:
                self.send_error(400)
                return
            self.send_json(self.state.diagnostics_index(limit), 200)
            return
        if path == "/trips/latest":
            trip = self.state.latest_trip_data()
            self.send_json(asdict(trip), 200 if trip.lastSuccessfulAt else 503)
            return
        caches: dict[str, BackgroundCache[object]] = {
            "/software": self.state.software,  # type: ignore[dict-item]
            "/charge": self.state.charge,  # type: ignore[dict-item]
            "/details": self.state.details,  # type: ignore[dict-item]
            "/location": self.state.location,  # type: ignore[dict-item]
        }
        if path not in caches:
            self.send_error(404)
            return
        value = caches[path].get()
        status = 200 if getattr(value, "lastSuccessfulAt", "") else 503
        self.send_json(asdict(value), status)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        prefix = "/action/"
        if parsed.path in ("/admin/rest/pause", "/admin/rest/resume"):
            if not self.authenticated():
                self.send_error(401)
                return
            try:
                self.send_json(self.state.set_rest_mode(parsed.path.endswith("/pause")), 200)
            except Exception:
                LOG.exception("Manual rest-mode transition failed")
                self.send_json({"errorCategory": "REST_MODE_FAILED"}, 503)
            return
        if parsed.path == "/admin/vehicle/sync":
            if not self.authenticated():
                self.send_error(401)
                return
            result = self.state.vehicle_sync.request()
            self.send_json(result, 409 if result["status"] == "blocked" else 202)
            return
        if parsed.path == "/admin/login/check":
            if not self.authenticated():
                self.send_error(401)
                return
            LOG.info("Login check requested")
            self.send_json(self.state.request_login_check(), 202)
            return
        if parsed.path == "/admin/refresh/charge":
            if not self.authenticated():
                self.send_error(401)
                return
            LOG.info("Early charge refresh requested")
            self.send_json(self.state.request_charge_refresh(), 202)
            return
        if parsed.path == "/admin/refresh/trips":
            if not self.authenticated():
                self.send_error(401)
                return
            result = self.state.request_trip_refresh()
            LOG.info("Early trip refresh request: %s", result["status"])
            self.send_json(result, 202 if result["status"] == "accepted" else 409)
            return
        if parsed.path == "/admin/cooldown/probe":
            if not self.authenticated():
                self.send_error(401)
                return
            LOG.info("Cooldown probe requested")
            try:
                self.send_json(self.state.probe_cooldown(), 200)
            except CooldownProbeRejected as exc:
                self.send_json(
                    {
                        "error": str(exc),
                        "errorCategory": "COOLDOWN_PROBE",
                        "reason": exc.reason,
                    },
                    409,
                )
            except TransientVolkswagenState as exc:
                self.send_json(
                    {"error": str(exc), "errorCategory": exc.reason}, 503
                )
            except UsageLimit as exc:
                self.send_json(
                    {"error": str(exc), "errorCategory": "RATE_LIMIT"}, 429
                )
            except Exception as exc:
                self.send_json({"error": str(exc)}, 503)
            return
        if not parsed.path.startswith(prefix):
            self.send_error(404)
            return
        if not self.authenticated():
            self.send_error(401)
            return
        try:
            action = parsed.path[len(prefix):]
            LOG.info("Action requested: %s", action)
            query = parse_qs(parsed.query)
            prefer = self.headers.get("Prefer", "")
            respond_async = any(
                token.strip().casefold() == "respond-async"
                for token in prefer.split(",")
            )
            if respond_async:
                job = self.state.submit_action(
                    action,
                    query,
                    self.headers.get("Idempotency-Key", "").strip(),
                )
                job_id = str(job["jobId"])
                status_url = f"/actions/{job_id}"
                self.send_json(
                    {
                        "jobId": job_id,
                        "state": job["state"],
                        "statusUrl": status_url,
                    },
                    202,
                    {"Location": status_url},
                )
                return
            value = self.state.action(action, query)
        except KeyError:
            self.send_error(404)
            return
        except ActionQuarantined as exc:
            self.send_json(
                {
                    "error": ("Resume manual rest mode before app actions" if exc.reason == "REST_MODE_PAUSED"
                              else "Sign in to the Volkswagen app on the connector phone" if exc.reason == "LOGIN_REQUIRED"
                              else "Vehicle actions are quarantined for this app version"),
                    "errorCategory": exc.category,
                    "reason": exc.reason,
                    "appVersion": exc.app_version,
                    "verifiedAppVersion": exc.verified_version,
                },
                409,
            )
            return
        except IdempotencyConflict as exc:
            self.send_json(
                {
                    "error": str(exc),
                    "errorCategory": "IDEMPOTENCY",
                },
                409,
            )
            return
        except (TransientVolkswagenState, TransientEndpointState) as exc:
            self.send_json(
                {"error": str(exc), "errorCategory": exc.reason}, 503
            )
            return
        except UsageLimit as exc:
            self.send_json({"error": str(exc), "errorCategory": "RATE_LIMIT"}, 429)
            return
        except Exception as exc:
            self.send_json({"error": str(exc)}, 503)
            return
        self.send_json(asdict(value) if is_dataclass(value) else value, 200)

    def authenticated(self) -> bool:
        supplied_key = self.headers.get("X-API-Key", "")
        return bool(self.api_key) and hmac.compare_digest(supplied_key, self.api_key)

    def send_json(
        self,
        value: object,
        status: int,
        headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for name, header_value in (headers or {}).items():
            self.send_header(name, header_value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def send_text(
        self,
        value: str,
        status: int,
        content_type: str,
    ) -> None:
        body = value.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def log_message(self, message: str, *args: object) -> None:
        print(f"{self.address_string()} - {message % args}", flush=True)


def required_env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Missing environment variable: {name}")
    return value


def main() -> None:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    RequestHandler.state = AppState()
    RequestHandler.api_key = os.getenv("API_KEY", "")
    listen = os.getenv("LISTEN_ADDRESS", "127.0.0.1")
    port = int(os.getenv("PORT", "9920"))
    server = ThreadingHTTPServer((listen, port), RequestHandler)
    print(f"Volkswagen app connector listening on {listen}:{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
