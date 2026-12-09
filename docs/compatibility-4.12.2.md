# Volkswagen app 4.12.2 compatibility

Verified on 2026-12-09 with Volkswagen app `4.12.2` (build `412020`),
Android 12 and a Volkswagen ID.7. The phone was connected through USB ADB.

The climate dialog can expose the Start or Stop label as a separate child of
the clickable control. The connector uses the control in the dedicated button
container. The charging parser also recognizes `Laden angehalten` and
`Charging stopped` as explicit idle states, which take precedence over a
visible stop command.

## Real-phone checks

| Check | Result |
| --- | --- |
| German charge read | Fresh charge status, battery level and source-age data |
| German and English climate | Start and stop confirmed with the updated connector |
| German charging | Stop and start confirmed with the wallbox supplying power |
| German lock and unlock | Both states confirmed by the connector's readback |

For the charging test, evcc temporarily supplied power in `now` mode. It
returned to `smart` with the vehicle connected and charging stopped. The
connector restored the configured daily limits and retained the usage counters.

Home Assistant App `0.1.44` uses `4.12.2` as the default verified version.
Existing explicit version settings stay in effect. Check `appVersion` in
`GET /health` before updating an explicit setting to `4.12.2`. The version
check continues to block authenticated write actions for a different version.
