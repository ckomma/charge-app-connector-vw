# Changelog

## 0.1.47

- Distinguish the warning lights timestamp from maintenance and detail
  retrieval times. Keep existing report fields for compatibility.
- Schedule details five minutes after a detected trip and retain the immediate
  location request. Avoid a feedback loop when mileage came from fresh details.
- Compare vehicle and warning light updates independently. Pause extra
  sync-triggered report reads after two confirmed vehicle updates with
  unchanged warning timestamps. Trip detection clears this pause.

## 0.1.46

- Queue a detail read when charging has ended and a location read when
  mileage increases or recent battery and parking data suggest a trip ended.
- Check for an old vehicle report after a confirmed vehicle sync. Follow-up
  reads share the normal background budget and respect rest mode.
- Expose the estimated vehicle report timestamp and the last refresh requests
  in `/health`. See the operations guide for thresholds and limitations.

## 0.1.45

- Detect sign-out, pause polling and block vehicle commands until the vehicle
  overview confirms sign-in. The Home Assistant example includes a login check
  button. After sign-in the connector schedules fresh location and detail reads.
- Find the vehicle health report under Service as well as on the overview.
  Recognize the Map and Karte tabs. Keep available detail sections when one
  fails and back off repeated navigation errors.
- Warn about data at least 15 minutes old during charging. A deferred early
  refresh no longer invalidates a current charge reading.
- Add a manual synchronization button to the Home Assistant example and
  report request and confirmation times in `/health.vehicleSync`.
- Set `vehicle_sync_auto` to enable automatic synchronization while charging.
  The default is off because synchronization can wake the vehicle. The default
  data age threshold is 10 minutes. An optional evcc loadpoint can confirm
  charging independently of the app.
- Manual and automatic synchronization share 48 attempts per local day by
  default, independently of the regular action count. The default minimum
  interval is 15 minutes. Existing explicit limits remain in effect. Set
  `vehicle_sync_daily_limit` to 48 if you previously configured a lower value
  and want the new allowance.

## 0.1.44

- Recognize the climate dialog's Start and Stop controls when Volkswagen
  exposes the label separately inside the clickable button.
- Treat explicit `Laden angehalten` and `Charging stopped` status messages as
  idle even when the charging stop control is still visible.
- Use Volkswagen app 4.12.2 as the verified version for vehicle commands.
  Installations with an explicitly configured version can update that setting
  after checking the phone's installed version in `/health`.

## 0.1.43

- Check the climate dialog for the shared Stop control even when the vehicle
  overview reports that climatisation is off. Send Stop once and verify the
  result in the dialog.
- Return `CLIMATE_ACTION_UNCONFIRMED` if a previously observed manual window
  heating state cannot be confirmed off after the shared stop. Live
  confirmation on the Golf 8 PHEV is pending (#38).

## 0.1.42

- Include `windowHeatingActive` in the response to `POST /action/climate/stop`.
  Read the climate dialog after the stop and return `false` only when the app
  confirms that window heating is off. Return `true` if it is still active or
  `null` if its state cannot be read (#38).

## 0.1.41

- Reopen the climate dialog once when Volkswagen returns to the vehicle
  overview after manual window heating starts or stops. Verify window heating
  and air conditioning in the dialog without resending the command.
- Verified the return to the overview with German and English Golf 8 PHEV
  captures. Live confirmation of the updated flow is pending (#38).

## 0.1.40

- Read and set reduced AC charging on layouts without a target SoC slider.
  Read the saved switch state back and preserve any known target SoC in the
  charge cache.
- Add a manual window heating action for supported vehicles. It can start
  window heating on its own or together with climatisation. Guard the shared
  Stop button when only window heating should stop.
- Add a separate climatisation-from-battery setting and report the observed
  values for manual window heating and battery permission in `/details`.
  Report a battery confirmation prompt during start so callers can opt in
  explicitly.
- Exercise the Golf 8 PHEV flows using German and English UI fixtures. Verify
  reduced AC charging and regular climate start/stop live on an ID.7.
  Live verification of the Golf-specific flows is pending.

## 0.1.39

- Add authenticated `POST /admin/refresh/trips` to queue an early paired
  mileage/trip check when the overview summary stays unchanged.
- Coalesce duplicate requests and preserve background cost, pacing, minimum
  intervals, cooldowns, retries and action priority. Reject disabled trip
  polling and manual rest mode with HTTP 409.
- Add a Home Assistant REST command example and expose the endpoint in
  capabilities. Progress uses the existing refresh activity fields.

## 0.1.38

- Show running and queued refreshes, start times and retry pauses in cached API
  responses without changing the last successful vehicle measurement.
- Add per-cache refresh activity to health/capabilities and diagnostic MQTT
  sensors. Publish progress when work is queued, starts and finishes.
- Expose activity attributes in the HA REST example while preserving existing
  entity identities, refresh intervals and usage protection.

## 0.1.37

- Fix trip starvation caused by reserving the entire remaining day for charge
  polling. Keep a short charge buffer and share scarce budget by spacing all
  background schedules further apart. Preserve admission times across restarts.
- Give eligible early trip requests priority over routine detail/location work.
- Wait for contents when the vehicle health report opens empty. Report
  `VEHICLE_REPORT_NOT_READY` and avoid immediate relaunch/retry loops.
- Report empty vehicle reports and prolonged trip/detail/location outages in
  connector health so existing HA problem sensors can show these failures.

## 0.1.36

- Queue an early paired trip/mileage refresh when the visible Driving data
  summary changes during a normal charge read.
- Cap successfully read source-stale data pauses at the configured error retry
  interval, including old persisted pauses after restart.
- Retry unavailable or unchanged trip data at the configured trip interval
  instead of repeatedly spending budget every 15 minutes.
- Reserve background capacity for charge polling until local midnight.
  Deferred optional reads report `BACKGROUND_BUDGET_RESERVED`.

## 0.1.35

- Report the Volkswagen thumbs-up/thumbs-down feedback dialog as
  `APP_INTERACTION_REQUIRED` during charge, details, location, trip, and
  software reads, including in `/health.statusReasons`.
- Leave the dialog for the user to dismiss and retain the last successful
  reading. Cover German and English prompts and unlabeled buttons in tests.

## 0.1.34

- Add optional latest-trip polling for vehicles that expose Driving data.
  `/trips/latest` returns the observed odometer and latest single trip in
  the same response. Polling is off by default.
- Keep the vehicle health report readable on vehicles whose climate settings
  omit the Zones menu.
- Read standalone German and English remaining-charge-time labels when other
  charging statistics are unavailable.
- Preserve unknown MQTT lock states as unavailable and rename the Home
  Assistant lock sensor to clarify its meaning.
- Verify paired trip updates and remaining charge time on a Golf 8 eHybrid
  in English, and remaining charge time on an ID.7 in German.

## 0.1.33

- Display empty connector-status and vehicle-data-warning lists as `None.` in
  Home Assistant; show populated lists as comma-separated messages without
  brackets.
- Preserve existing entity identities and structured REST/MQTT fields.

## 0.1.32

- Rename the Home Assistant source-data warning to `Vehicle data outdated`
  and classify it as a diagnostic entity with a regular on/off state instead
  of the `problem` device class.
- Preserve existing entity identities, API fields, source-age thresholds and
  background retry behavior. Explain the distinction between older vehicle
  data and connector health in the integration and operations guides.

## 0.1.31

- Add an optional manual rest mode, off by default, with authenticated pause
  and resume endpoints and Home Assistant example controls.
- Persist explicit pauses across service restarts; keep REST and MQTT online,
  mark paused vehicle data stale and block app actions until explicit resume.
- Resume with a protected charge refresh; retain normal detail/location
  schedules, usage counters, minimum intervals, cooldowns and version policy.
- Expose rest-mode status through health and MQTT discovery.
- Verify real-phone pause/resume, restart persistence and evcc charging
  start/stop during pause. Restore the original target and operating settings.

## 0.1.30

- Report connected-idle (`B`) when charge details explicitly say charging has
  stopped or the charge target is reached, even if the stop control remains
  visible. Prevent `Lädt gerade nicht` from being classified as active charging.
- Add German and English regression coverage and verify the reached-target
  state on a real phone with Volkswagen app 4.8.1 in German.
- Verify evcc charging start and stop with the connector service paused;
  restore the original charging target and all test settings afterward.
  Preserve existing budgets, cooldowns, authentication and app-version policy.

## 0.1.29

- Support Volkswagen 4.8.1 localized vehicle-location map controls in German
  and English, preserving previous app labels and bounded navigation retries.
- Exclude vehicle-location control labels from address parsing.
- Keep the packaged shell launcher Linux-compatible when staging on Windows.
- Verify the Volkswagen 4.8.1 write-action baseline on a real phone in German
  and English, including climate, charging and physically confirmed unlocking.
  Preserve explicit version settings, usage budgets, cooldowns and API
  authentication.

## 0.1.28

- Recognize spelled-out singular synchronization ages in German and English,
  including `Synchronisiert vor Eine Minute` and `Synced one minute ago`, so
  fresh vehicle data can clear the existing stale-source background pause.
- Verify active charging through the production connector and Home Assistant
  after a fresh charge read. Preserve usage budgets, cooldowns and vehicle state.

## 0.1.27

- Accept the new German `Parkt seit` location label for vehicle-marker
  selection and address parsing, preserving existing German/English labels.

- Keep the climate action page open for bounded command confirmation and
  verify the requested state before reporting success. Unconfirmed commands
  return HTTP 503 with `CLIMATE_ACTION_UNCONFIRMED`, without repeating the tap.
- Expose optional battery state of health and its localized calculation date
  through details and Home Assistant MQTT discovery, separate from charge SoC.
- Add cache-only `/software` and authenticated read-only
  `/action/software/refresh` for vehicle version, update status and release-note
  availability, without additional background polling or vehicle writes.
- Recognize the Volkswagen 4.6.4 data-saving recovery screen in German and
  English as `APP_DATA_UPDATING`, preserving caches and existing backoff without
  changing preferences or treating it as a request-limit cooldown.
- Prepare the 4.6.4 write baseline after German/English real-phone verification.
  Treat pending locking/unlocking labels as unknown, keep the app alive for
  completion feedback and reject unconfirmed lock results.

## 0.1.26

- Report `APP_INTERACTION_REQUIRED` when overview navigation fails with a
  recognized data-consent choice visible. Preserve cached values and normal
  retry limits without choosing a preference or immediately relaunching the app.
- Keep accessible vehicle tiles usable alongside recommendation cards and
  expose the interaction reason in health for charge, details and location.
- Verify normal read navigation in German and English on Redmi and Pixel 10,
  including successful background charge reads on both devices. The specific
  consent prompt remains covered by synthetic tests, not a live reproduction.

## 0.1.25

- Add observed, vehicle-specific data and action availability to the additive
  capabilities v2 response while preserving the existing capability lists.
- Expose structured service, oil-service, warning, report-item and departure-time
  details without adding history, schedules or automation state.
- Add authenticated primitive actions for departure-time activation, time,
  weekdays and repetition with semantic UI and persistence verification.
- Select the localized editor action `Speichern` / `Save`; Back and
  `Abbrechen` / `Cancel` intentionally discard editor changes in Volkswagen
  app 4.3.2.
- Treat already-matching editor values as successful no-ops because the app
  only exposes `Speichern` / `Save` after an actual change.
- Expose a read-only departure-editor settings action, control its charging
  and climate switches, and report preferred-time state without attempting the
  infotainment-only edit.
- Recognize an explicit departure-time save failure without blind retry.
- Add vehicle-specific maximum-current and solar, bidirectional and discharge
  charging-mode primitives using Volkswagen app 4.3.2 semantic labels.
- Open the map route directly with a guarded vehicle-overview fallback and
  distinguish map/GPS errors from global connector failures.
- Distinguish request-limit, offline, active-user and optimized-battery-use
  states; never activate optimized battery use automatically.
- Queue one usage-protected charge refresh on connector startup and expose
  health status reasons and data warnings through MQTT discovery.

## 0.1.24

- Treat ADB transport-probe timeouts as transient transport unavailability so
  background refreshes use bounded recovery and the shared `ADB_UNAVAILABLE`
  backoff instead of emitting an uncaught traceback.
- Keep API-visible ADB timeout details free of device identifiers.

## 0.1.23

- Restructure the project documentation into a concise entry-point README and
  focused API, configuration, operations and integration guides.

## 0.1.22

- Add Volkswagen app `4.3.2` support and make it the guarded write-action
  baseline after German and English real-device verification on Redmi and
  Pixel phones.
- Retry the semantic battery-range tile tap once when the charge overview is
  still visible after the detail-navigation timeout.

## 0.1.21

- Treat Volkswagen `Limited Services` and not-logged-into-vehicle location
  states as endpoint-local availability conditions instead of a global app
  outage.
- Retry those expected states at the normal location interval without delaying
  charge or detail refreshes, and expose precise degraded-health reasons.
- Reduce repeated warning noise while preserving the last successful location
  and usage accounting.

## 0.1.20

- Fix the Home Assistant MQTT vehicle-lock entity so a connector value of
  `locked: true` is displayed as locked instead of unlocked.
- Preserve the existing MQTT discovery unique ID so current Home Assistant
  entity IDs, automations and history continue to work.

## 0.1.19

- Add Volkswagen app `4.2.1` support and make it the guarded write-action
  baseline after German and English real-device verification on Redmi and
  Pixel phones.
- Support the Volkswagen `4.2.1` location card and centered vehicle-marker
  layout.
- Scroll charging switches that are semantically exposed but still clipped
  behind the persistent bottom navigation before tapping them.

## 0.1.18

- Keep successfully read but old Volkswagen source data as a separate data
  warning instead of degrading an otherwise healthy connector.
- Expose machine-readable health reasons and dedicated MQTT entities for
  vehicle source age, stale source data and background backoff.
- Add an authenticated, event-driven charge refresh for wallbox, evcc and Home
  Assistant connection events while preserving usage limits, cooldowns,
  transient backoff and action priority.

## 0.1.17

- Prevent unavailable ADB transports from consuming background usage before
  the Volkswagen app can be reached.
- Coordinate charge, details and location through one persisted exponential
  ADB backoff so parallel retry loops cannot inflate the daily usage counter.
- Treat the Volkswagen `Limited Services` location state as a shared transient
  app outage and clear an ADB-triggered pause after a successful cache refresh.

## 0.1.16

- Recheck the live charging state immediately before start/stop taps to narrow
  races with manual Volkswagen app use or another automation.
- Add a Home Assistant `Actions Ready` guard for failed, stale, source-stale or
  old charge data, app-version quarantine and Volkswagen cooldowns; document a
  single-writer/manual-override policy for charging automations.
- Recover missing, offline and unreachable ADB transports with one bounded
  retry and follow a `C` to `B` transition once at the charging interval.
- Reject stale connector data in the evcc example and preserve a numeric zero
  state of charge for empty PHEV batteries when the detail view shows `--`.

## 0.1.15

- Verify Volkswagen app `4.1.1` in German and English on Redmi and Pixel
  phones and make it the guarded write-action baseline.
- Make concurrent action idempotency atomic and keep background work paused
  until every overlapping action has completed.
- Preserve real cache-success timestamps and shared transient backoff across
  action-result patches; publish cache errors and current backoff through MQTT.
- Redact device identifiers from API-visible ADB errors, cap jittered backoff
  at its configured maximum and bound priority yielding so charge telemetry
  cannot starve indefinitely.
- Avoid immediate retries for semantic Volkswagen stale, unavailable and rate
  limit states; coordinate transient failures through a persisted adaptive
  background backoff.
- Expose vehicle source freshness and intelligent power-saving notice telemetry
  through cached charge data, health and Prometheus metrics.

## 0.1.14

- Perform one bounded five-minute charge follow-up after a newly connected
  vehicle or the first connected read without a target state of charge, then
  return to the idle interval to preserve Volkswagen app usage safeguards.

## 0.1.13

- Distinguish transient stale app data from explicit Volkswagen rate limits,
  expose cooldown reason and expiry, and add an authenticated one-shot recovery
  probe that preserves usage safeguards.

## 0.1.12

- Dismiss the localized intelligent power-saving notice before navigating the
  Volkswagen overview.
- Report an explicitly disconnected charging cable as vehicle status `A`.
- Improve vehicle-marker selection on Volkswagen location maps and accept
  odometer values containing localized spacing separators.
- Let Home Assistant derive tracker state from GPS zones and rename the MQTT
  connector status entity to connector health.

## 0.1.11

- Verify Volkswagen app `4.0.3` in German and English on the production Redmi.
- Make overview, climate and charging selectors tolerant of app `4.0.3`
  punctuation and wording changes.
- Avoid treating `Charging station shows current status` as active charging.
- Improve recovery when Android/MIUI system overlays take focus during UI
  navigation.

## 0.1.10

- Reduce expected Volkswagen cooldown/stale-state log noise by logging
  `UsageLimit` refresh failures as concise warnings instead of stack traces.
- Build the add-on image from the packaged add-on files instead of downloading
  connector sources from a fixed GitHub raw URL.
