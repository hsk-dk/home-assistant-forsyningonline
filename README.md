[![release](https://img.shields.io/github/v/release/hsk-dk/home-assistant-forsyningonline?style=plastic&labelColor=green)](https://github.com/hsk-dk/home-assistant-forsyningonline/releases) [![Buy me a coffee](https://img.shields.io/static/v1?label=Buy%20me%20a%20coffee&message=and%20say%20thanks&color=orange&logo=buymeacoffee&logoColor=white&style=plastic)](https://www.buymeacoffee.com/hskdk)

# Forsyning Online for Home Assistant

Reads your water usage **hour by hour** from the customer portal at
[forsyningonline.dk](https://forsyningonline.dk) (used by a number of Danish
waterworks) and makes it available in Home Assistant.

> **Unofficial.** The integration uses the same internal API as the portal's
> own website. It is not documented and may change without notice. The project
> is not affiliated with Forsyning Online or your waterworks.

*Dansk: Uofficiel integration der henter timeforbrug af vand fra
forsyningonline.dk. Brugergrænsefladen er oversat til dansk og engelsk.*

## What you get

- **Long-term statistics** `forsyningonline:water_total` (m³, cumulative) with
  hourly resolution. It can be picked directly as a water source under
  **Settings → Dashboards → Energy → Water consumption**.
- Sensors: **Water used today**, **yesterday**, **last hour** and **this year** (m³). The yearly figure comes from the portal's yearly view.
  *Today* and *yesterday* have the attribute `trailing_zero_hours` (see
  Known limitations).
- Diagnostic sensor **Last water usage**: when the newest hour with usage ended.
- History is imported during setup (30 days by default).
- Localisation in English and Danish.

## Installation

### Home Assistant 2026.11 or newer (Marketplace)

From 2026.11 HACS is built in as the **Marketplace**.

1. Open **Settings → Marketplace**. Accept the risk warning the first time.
2. Choose **Add from link** and enter
   `https://github.com/hsk-dk/home-assistant-forsyningonline`.
3. Select **Forsyning Online**, install it and restart Home Assistant.
4. **Settings → Devices & services → Add integration → Forsyning Online**.

### Older versions (HACS)

1. Open **HACS → ⋮ → Custom repositories**.
2. Add `https://github.com/hsk-dk/home-assistant-forsyningonline` with category
   **Integration**.
3. Find **Forsyning Online** in HACS, choose **Download** and restart Home
   Assistant.
4. **Settings → Devices & services → Add integration → Forsyning Online**.

### Manual

Copy the folder `custom_components/forsyningonline` to
`<config>/custom_components/` and restart Home Assistant.

## Setup

Use the **username and password** you log in with on forsyningonline.dk. MitID
does not work, because Home Assistant has to be able to log in again by itself.

Under the integration's **Options** you can change the update interval
(default 60 min, minimum 15 min). Please be kind to the portal: hourly data
only changes once an hour.

Set **Price per m³ (incl. VAT)** in Options to get the statistic
`forsyningonline:water_cost` (in your Home Assistant currency). Pick it as
**Use a cost statistic** on the water source in the Energy dashboard to see
what the water costs. The price is applied to the whole history the first time
it is set, and to any hours imported while it was off; later price changes only
apply to newly imported hours. Fixed charges
(standing and meter fees) are not included. Leave the price at 0 to turn it off.

## Importing more history

Only 30 days are fetched when the integration is first set up. To fetch more,
run the action **Forsyning Online: Import history** (Developer tools →
Actions → `forsyningonline.import_history`) with the number of days, for
example 365. The portal only has real hourly data from 25 February 2025 (about 640 days at
the time of writing); older days hold a single manual-reading total and are
skipped automatically. The portal also puts a per-day estimate at 00:00 on
days without readings (for example 3.273 m³ every day for twelve days in
September 2025); a value over 10 m³ at 00:00, or over 2 m³ when the rest of the
day is at most a tenth of it, is treated as such a placeholder. Placeholders
are only filtered out of days older than three days: on a recent day a big
value at 00:00 is real usage (a leak, say) and is kept. The import runs in the background: the action returns at once, a long period takes a few minutes, and a notification tells you when it is done or if it failed. Only one import runs at a time. Statistics in the
imported period are replaced, and the cost statistic is rebuilt when a price
is set. Note that the rebuilt period is priced at the *current* price.

## Hourly values and the portal's day totals

The portal's hourly values add up to only about 87–90 % of its own day, month
and year views, which agree with each other and with the yearly settlement (for
2025 the settlement said 127 m³, the year view 126.935 m³ and the hourly values
about 110 m³). The hourly values are therefore scaled: for every day that is
more than three days old, the hours are multiplied by the same factor so that
they add up to the portal's day total, and the hourly profile is kept. The
cost statistic follows. Newer days are left as delivered, because late hours
may still arrive; each update re-reads the days back to the calibration age, so
a day is scaled once it is old enough. A day whose total differs more than 50 %
from its hourly sum is not scaled (the day view can hold an estimate), and
neither is a day without usage or without a day total.

Turn **Scale hourly values to the portal's day totals** off in Options to keep
the raw hourly values. Run **Import history** after changing the setting or
after updating the integration to rewrite the older days.

## Changing the login

To change the username or password without losing the imported history, use
the integration's three-dot menu → **Reconfigure**. The new login is checked
against the portal before it is saved. If you only need a new password after the
portal rejected the old one, Home Assistant asks for it by itself (reauth).

## How it works

The portal's token is only valid for about 15 minutes, so the integration logs
in again whenever the token has expired (in practice on every update at the
default interval). It reads the hourly usage for yesterday and today,
calculates a running sum and writes it as external statistics. Future hours are
skipped. After downtime the missing days are fetched on the next update.

## Known limitations

- Only the total meter (`Totalt forbrug`) is used.
- On the day the clocks go back (25 hours) the portal lists only 24 hourly
  values, so the repeated hour is not delivered. The cumulative sum stays
  continuous, but that one hour's usage is not imported. This was checked
  against real data from 25 October 2026. If the portal ever lists the hour
  twice, both are imported.
- The portal delivers the latest hours with a delay, and hours it has not
  delivered yet are listed as 0. In a checked example the last evening hours
  and the first hours after midnight only arrived at about 09:00, so overnight
  and in the morning **Water used yesterday** is still incomplete and **Water
  used today** shows 0. The statistics are not affected: they are continuous
  across midnight and are corrected when the data arrives, and the day total
  then matches the sensor. This was checked against real data from 14 December
  2026. Since a quiet night looks the same as a missing one, the integration
  cannot say whether a day is complete. It shows what it can see instead:
  - `trailing_zero_hours` on *today* and *yesterday*: how many hours at the end
    of the day are 0 (today counts up to the current hour). A high number means
    quiet or not delivered yet.
  - **Last water usage** stays at the end of the newest hour with usage. If it
    stays old although you have used water, the portal is behind. When hours
    that were 0 turn out to have usage after all (more than two hours after
    they ended), the sensor gets the attributes `last_late_delivery` and
    `late_hours`.
- If the portal changes its page id, it can be corrected under Options.

## Diagnostics

Download the diagnostics from the integration's three-dot menu to report a
problem. They hold the settings (login redacted), the latest update and
`portal_structure`: the *shape* of the portal's latest answers (keys, types,
list lengths, element types, whether the chart names look like hours or years,
the HTTP status and what the integration made of it). No value, name or
address is copied, so the file can be attached to an issue. If the portal
changes its format, this shows what it looks like now.

### Exploring the portal

The portal has more views than the integration uses. To see what it offers
(other meters, views, texts) run **Forsyning Online: Explore portal**
(Developer tools → Actions → `forsyningonline.explore_portal`, tick "Return
response"). It asks the usage page for the views hour, day, month and year for
yesterday and shows the page's own texts (such as the options of the filter)
and the structure of each answer. Nothing is saved. Ids, e-mail addresses and
long numbers are masked, but read the result before you share it. A view the
portal refuses is reported as an error, not as a failure of the integration.

### Comparing the hourly values with the day view

The portal's day, month and year views agree with each other, but the hourly
values add up to less (about 13 % in the author's data, see issue #19). To see
this for your own data run **Forsyning Online: Compare portal totals**
(`forsyningonline.compare_portal_totals`, tick "Return response"). It reads the
portal's day view for a month and the hourly values for each of its days, and
returns for every day the day total, the hourly sum, the difference, the number
of hours and zero hours, and `shifted_sum` (the hourly sum if the hour labels
were one hour off). `months_back` picks the month (0 is the current one). It
makes about one request per day, takes a little while, and saves nothing.

## Development

```
pip install -r requirements_test.txt
pytest
```

The requirements include `aiohttp` and Home Assistant's test plugin
(`pytest-homeassistant-custom-component`). Without them pytest skips the
tests that need them and only the rest runs:

- `tests/test_parser.py`: parsing of the portal's responses.
- `tests/test_client.py`: login and token handling against a fake portal that
  enforces the login order below (needs `aiohttp`).
- `tests/test_coordinator.py`: the statistics import against a real recorder,
  including cumulative sums, the cost statistic, days without data, partial
  backfills and daylight saving time (needs the Home Assistant test plugin).
- `tests/test_integration.py`: setup and unload, the config, options and reauth
  flows, the `import_history` action and diagnostics (needs the plugin).
- `tests/test_release_version.py`: the version check used by Create Release.

Code style and types are checked in CI with `ruff check` and `mypy
custom_components --ignore-missing-imports`; run them before pushing.

### Technical background

The portal's API is reverse-engineered and undocumented.

- Base: `https://api-forsyningonline.azurewebsites.net/api`
- The order is enforced, otherwise the server answers HTTP 500:
  1. `POST /auth/token` (username/password) returns a Bearer JWT valid for 15
     minutes. 400/401/403 means wrong login.
  2. `GET /user/current`
  3. `GET /Location/all`
  4. `POST /relay/Location/set` with the first location's `locationGuid` and
     `relationId`
  5. Page calls (server-driven UI JSON, the default page id is in `const.py`).
- Hourly data lives in a chart element (`elementType == 6`). Names are
  `"HH:MM"` or `"HH:MM - HH:MM"`, depending on the supplier, and values may use
  a Danish decimal comma (`"0,026"`). Parsing is in `parser.py`, which imports
  nothing from Home Assistant.
- `api.py` only logs the status and at most 200 characters of error text,
  never the request body. On 401/403 it logs in again once.

Statistics are written with `async_add_external_statistics` as
`forsyningonline:water_total` (cumulative `sum`). The first run fetches the
whole backfill period (default 30 days, at most 365). A wrong login raises
`ConfigEntryAuthFailed` and thereby reauth; other errors raise `UpdateFailed`.
A day without hourly data (just after midnight, or before the meter existed)
is skipped; only when no day has data does the update fail. A backfill is
written in pieces of seven days, so a failure keeps what was already fetched.

## Releases

Release notes are collected automatically by Release Drafter from merged pull
requests. PRs are labelled (`feature`, `fix`, `chore`, `docs` …) automatically
from their title and branch name, and the labels also decide the suggested
version. Use `skip-changelog` to keep a PR out of the notes.

New version:

1. Go to **Actions → Create Release → Run workflow**.
2. Enter the version (e.g. `0.1.3`). It must be higher than the latest release;
   the workflow stops otherwise. Custom notes and pre-release are optional.

The workflow runs the tests, sets the version in `manifest.json`, commits it to
`main`, creates the tag `vX.Y.Z` and publishes the release with
`forsyningonline.zip`. The notes come from custom notes, otherwise the Release
Drafter draft, otherwise auto-generated notes. HACS/Marketplace use the tag as
the version number.

## Support

If you find the integration useful, you can say thanks:

<a href="https://www.buymeacoffee.com/hskdk" target="_blank"><img src="https://www.buymeacoffee.com/assets/img/custom_images/orange_img.png" alt="Buy Me A Coffee" style="height: 41px !important;width: 174px !important;" ></a>

## License

MIT
