"""Coordinator tests: the statistics import (needs Home Assistant's test plugin).

The portal client is replaced by a fake that serves hourly series per day.
"""

import types
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import (
    statistics_during_period,
)
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.forsyningonline import coordinator as coordinator_module
from custom_components.forsyningonline.api import (
    ForsyningOnlineAuthError,
    ForsyningOnlineError,
    ForsyningOnlineNoDataError,
)
from custom_components.forsyningonline.const import (
    CONF_BACKFILL_DAYS,
    CONF_CALIBRATE,
    DOMAIN,
)
from custom_components.forsyningonline.coordinator import (
    ForsyningOnlineCoordinator,
    _calibrate_day,
    _hour_deltas,
)

CPH = ZoneInfo("Europe/Copenhagen")
STATISTIC_ID = f"{DOMAIN}:water_total"


class FakeClient:
    """Serves ``{date: [(hour, m3), ...]}``; other days have no data."""

    def __init__(self, data):
        self.data = data
        self.calls = []
        self.drop_flags = {}

    async def async_get_month_days(self, day):
        error = getattr(self, "month_error", None)
        if error is not None:
            raise error
        return getattr(self, "month_totals", {})

    async def async_get_years(self, first_year):
        return {first_year: 12.5}

    async def async_get_day_series(self, day, *, drop_placeholder=True):
        self.calls.append(day)
        self.drop_flags[day] = drop_placeholder
        value = self.data.get(day)
        if value is None:
            raise ForsyningOnlineNoDataError("no data")
        if isinstance(value, Exception):
            raise value
        return value


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    """The coordinator pauses between days during a backfill; skip that."""

    async def _sleep(_):
        return None

    monkeypatch.setattr(
        coordinator_module, "asyncio", types.SimpleNamespace(sleep=_sleep)
    )


@pytest.fixture
async def setup(recorder_mock, hass, freezer):
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    freezer.move_to("2026-11-22 12:30:00+00:00")  # 13:30 in Copenhagen (UTC+1)

    def make(data, backfill_days=2, options=None):
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={"username": "u", "password": "p", CONF_BACKFILL_DAYS: backfill_days},
            options=options or {},
        )
        entry.add_to_hass(hass)
        client = FakeClient(data)
        return ForsyningOnlineCoordinator(hass, entry, client), client

    return make


async def _stat_sums(hass, statistic_id):
    await async_wait_recording_done(hass)
    result = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2026, 1, 1, tzinfo=UTC),
        None,
        {statistic_id},
        "hour",
        None,
        {"sum"},
    )
    return {
        dt_util.utc_from_timestamp(row["start"]): row["sum"]
        for row in result.get(statistic_id, [])
    }


async def _sums(hass):
    return await _stat_sums(hass, STATISTIC_ID)


def _utc(day, hour):
    return datetime(2026, 11, day, hour, tzinfo=UTC)


DATA = {
    date(2026, 11, 20): [(23, 1.0)],
    date(2026, 11, 21): [(0, 2.0), (1, 3.0)],
    date(2026, 11, 22): [(0, 0.5), (14, 9.0)],  # 14:00 has not started yet
}


async def test_first_import_is_cumulative_and_skips_the_future(setup, hass):
    coordinator, _ = setup(DATA)
    data = await coordinator._async_update_data()

    assert await _sums(hass) == {
        _utc(20, 22): pytest.approx(1.0),
        _utc(20, 23): pytest.approx(3.0),
        _utc(21, 0): pytest.approx(6.0),
        _utc(21, 23): pytest.approx(6.5),
    }
    assert data.today == pytest.approx(9.5)
    assert data.yesterday == pytest.approx(5.0)
    assert data.last_hour == pytest.approx(0.5)  # the future hour is not "last"


async def test_next_update_continues_the_sum(setup, hass, freezer):
    coordinator, _ = setup(DATA)
    await coordinator._async_update_data()
    await async_wait_recording_done(hass)

    freezer.move_to("2026-11-22 13:30:00+00:00")  # 14:00 local has now started
    await coordinator._async_update_data()

    sums = await _sums(hass)
    assert sums[_utc(21, 23)] == pytest.approx(6.5)  # re-imported, unchanged
    assert sums[_utc(22, 13)] == pytest.approx(15.5)


async def test_missing_hour_before_the_window_does_not_reset_the_sum(setup, hass, freezer
):
    coordinator, client = setup(DATA)
    await coordinator._async_update_data()
    await async_wait_recording_done(hass)

    # The portal now only has the newest hour; the hour before it is missing.
    client.data = {date(2026, 11, 22): [(14, 9.0)]}
    freezer.move_to("2026-11-22 13:30:00+00:00")
    await coordinator._async_update_data()

    assert (await _sums(hass))[_utc(22, 13)] == pytest.approx(15.5)  # not 9.0


async def test_day_without_data_is_not_an_error(setup, hass):
    coordinator, _ = setup(
        {date(2026, 11, 21): [(10, 1.0), (11, 0.5)]}, backfill_days=1
    )
    data = await coordinator._async_update_data()  # today has no data yet

    assert data.today is None
    assert data.yesterday == pytest.approx(1.5)
    assert data.last_hour == pytest.approx(0.5)


async def test_no_data_at_all_fails_the_update(setup, hass):
    coordinator, _ = setup({})
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


async def test_rejected_login_starts_reauth(setup, hass):
    coordinator, _ = setup({date(2026, 11, 22): ForsyningOnlineAuthError("no")})
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


async def test_failed_chunk_keeps_the_earlier_ones(setup, hass):
    days = [date(2026, 11, d) for d in range(2, 23)]  # 21 days = 3 chunks
    data = {d: [(5, 1.0)] for d in days}
    data[date(2026, 11, 17)] = ForsyningOnlineError("boom")  # in the third chunk
    coordinator, _ = setup(data, backfill_days=20)

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    assert len(await _sums(hass)) == 14  # the first two chunks were written


# -- daylight saving time ------------------------------------------------------


def _deltas(day, series):
    return _hour_deltas([day], {day: series}, CPH, datetime(2030, 1, 1, tzinfo=UTC))


def test_clocks_going_back_gives_two_distinct_hours():
    result = _deltas(date(2026, 10, 25), [(1, 1.0), (2, 2.0), (2, 3.0), (3, 4.0)])
    assert result == [
        (datetime(2026, 10, 24, 23, tzinfo=UTC), 1.0),
        (datetime(2026, 10, 25, 0, tzinfo=UTC), 2.0),
        (datetime(2026, 10, 25, 1, tzinfo=UTC), 3.0),
        (datetime(2026, 10, 25, 2, tzinfo=UTC), 4.0),
    ]


def test_clocks_going_forward_skips_the_missing_hour():
    result = _deltas(date(2026, 3, 29), [(1, 1.0), (2, 2.0), (3, 3.0)])
    assert result == [
        (datetime(2026, 3, 29, 0, tzinfo=UTC), 1.0),
        (datetime(2026, 3, 29, 1, tzinfo=UTC), 3.0),
    ]


def test_an_hour_listed_three_times_ignores_the_extra():
    result = _deltas(date(2026, 10, 25), [(2, 1.0), (2, 2.0), (2, 3.0)])
    assert [v for _, v in result] == [1.0, 2.0]


async def test_cost_statistic_follows_the_price(setup, hass):
    coordinator, _ = setup(DATA, options={"price_per_m3": 16.2})
    await coordinator._async_update_data()
    await async_wait_recording_done(hass)

    cost_id = f"{DOMAIN}:water_cost"
    result = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2026, 1, 1, tzinfo=UTC),
        None,
        {cost_id},
        "hour",
        None,
        {"sum"},
    )
    sums = {
        dt_util.utc_from_timestamp(row["start"]): row["sum"]
        for row in result.get(cost_id, [])
    }
    assert sums[_utc(20, 22)] == pytest.approx(1.0 * 16.2)
    assert sums[_utc(21, 23)] == pytest.approx(6.5 * 16.2)


async def test_hours_imported_without_a_price_are_priced_later(setup, hass, freezer):
    coordinator, _ = setup(DATA, options={"price_per_m3": 10})
    await coordinator._async_update_data()
    await async_wait_recording_done(hass)

    # Price off while 14:00 local is imported, then on again.
    entry = coordinator._entry
    hass.config_entries.async_update_entry(entry, options={})
    freezer.move_to("2026-11-22 13:30:00+00:00")
    await coordinator._async_update_data()
    await async_wait_recording_done(hass)

    hass.config_entries.async_update_entry(entry, options={"price_per_m3": 10})
    await coordinator._async_update_data()
    await async_wait_recording_done(hass)

    cost_id = f"{DOMAIN}:water_cost"
    result = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2026, 1, 1, tzinfo=UTC),
        None,
        {cost_id},
        "hour",
        None,
        {"sum"},
    )
    sums = {
        dt_util.utc_from_timestamp(row["start"]): row["sum"]
        for row in result.get(cost_id, [])
    }
    assert sums[_utc(22, 13)] == pytest.approx(15.5 * 10)


async def test_history_import_reaches_back_before_existing_data(setup, hass):
    data = dict(DATA)
    data[date(2026, 11, 18)] = [(5, 4.0)]
    coordinator, _ = setup(data, backfill_days=1)
    await coordinator._async_update_data()
    await async_wait_recording_done(hass)

    await coordinator.async_import_history(5)

    sums = await _sums(hass)
    assert sums[_utc(18, 4)] == pytest.approx(4.0)  # the new, older start
    assert sums[_utc(20, 22)] == pytest.approx(5.0)
    assert sums[_utc(21, 23)] == pytest.approx(10.5)  # whole range re-based


async def test_price_set_on_existing_history_keeps_the_cost_sum_continuous(
    setup, hass, monkeypatch
):
    """Turning the price on later must not restart the cost sum in the window.

    The cost of the old hours is queued first; the import of the newest days
    must continue from that, not from what the database holds at that moment.
    Whether the recorder has committed by then is a matter of timing, so the
    test holds all writes back until the import is done, which is the worst case.
    """
    full = {date(2026, 11, d): [(h, 0.1) for h in range(24)] for d in (19, 20, 21)}
    full[date(2026, 11, 22)] = [(h, 0.1) for h in range(13)]
    coordinator, _ = setup(full, backfill_days=3)
    await coordinator._async_update_data()
    await async_wait_recording_done(hass)

    held = []
    real_add = coordinator_module.async_add_external_statistics
    monkeypatch.setattr(
        coordinator_module,
        "async_add_external_statistics",
        lambda hass_, meta, stats: held.append((meta, stats)),
    )
    hass.config_entries.async_update_entry(
        coordinator._entry, options={"price_per_m3": 10}
    )
    await coordinator._async_update_data()
    for meta, stats in held:
        real_add(hass, meta, stats)

    water = await _stat_sums(hass, STATISTIC_ID)
    cost = await _stat_sums(hass, f"{DOMAIN}:water_cost")
    assert cost.keys() == water.keys()
    ordered = [cost[k] for k in sorted(cost)]
    assert ordered == sorted(ordered), "the cost sum must never go down"
    last = max(water)
    assert cost[last] == pytest.approx(water[last] * 10)


async def test_only_old_days_get_the_manual_reading_filter(setup, hass):
    """Recent days are live data; a big 00:00 value there is real usage."""
    coordinator, client = setup({date(2026, 11, 21): [(5, 1.0)]}, backfill_days=5)
    await coordinator._async_update_data()

    # Today is 22 November: only days before the 19th may be filtered.
    assert client.drop_flags[date(2026, 11, 17)] is True
    assert client.drop_flags[date(2026, 11, 18)] is True
    assert client.drop_flags[date(2026, 11, 19)] is False
    assert client.drop_flags[date(2026, 11, 22)] is False


# -- how current the day totals are (#17) ------------------------------------


def _day(values):
    return {date(2026, 11, 21): [(h, v) for h, v in enumerate(values)]}


def _trailing(values, day=date(2026, 11, 21), now=None, tz=CPH):
    now = now or datetime(2026, 11, 22, 12, 30, tzinfo=UTC)
    per_day = {day: values}
    return coordinator_module._trailing_zero_hours(day, per_day, tz, now)


def test_trailing_zero_hours_counts_the_zeros_at_the_end_of_the_day():
    assert _trailing([(h, 0.1 if h < 21 else 0.0) for h in range(24)]) == 3
    assert _trailing([(h, 0.0) for h in range(24)]) == 24
    assert _trailing([(h, 0.1) for h in range(24)]) == 0
    assert _trailing([]) is None


def test_trailing_zero_hours_for_today_stop_at_the_current_hour():
    # 13:30 local: 14:00-23:00 are zero-filled future hours and do not count.
    today = date(2026, 11, 22)
    values = [(h, 0.1 if h <= 11 else 0.0) for h in range(24)]
    assert _trailing(values, day=today) == 2  # 12:00 and 13:00


def test_trailing_zero_hours_on_a_25_hour_day():
    day = date(2026, 10, 25)
    later = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)
    values = [(h, 0.1) for h in range(3)] + [(2, 0.1)] + [(h, 0.0) for h in range(3, 24)]
    assert _trailing(values, day=day, now=later) == 21


def test_trailing_zero_hours_on_a_23_hour_day():
    day = date(2026, 3, 29)
    later = datetime(2026, 3, 30, 12, 0, tzinfo=UTC)
    values = [(h, 0.1) for h in (0, 1, 3, 4)] + [(h, 0.0) for h in range(5, 24)]
    assert _trailing(values, day=day, now=later) == 19


async def test_update_reports_trailing_zeros_and_the_last_usage(setup):
    coordinator, _ = setup(
        {
            date(2026, 11, 21): [(h, 0.1 if h < 22 else 0.0) for h in range(24)],
            date(2026, 11, 22): [(0, 0.0), (1, 0.0), (2, 0.2), (3, 0.0), (4, 0.0)],
        }
    )
    data = await coordinator._async_update_data()

    assert data.yesterday_trailing_zero_hours == 2
    assert data.today_trailing_zero_hours == 2
    # The newest usage is the 02:00 local hour, which ends at 03:00 = 02:00 UTC.
    assert data.last_usage_end == _utc(22, 2)


async def test_last_usage_is_kept_when_the_new_window_has_no_usage(setup):
    coordinator, client = setup({date(2026, 11, 22): [(3, 0.2), (4, 0.0)]})
    first = await coordinator._async_update_data()
    assert first.last_usage_end == _utc(22, 3)

    client.data = {date(2026, 11, 22): [(3, 0.0), (4, 0.0)]}
    second = await coordinator._async_update_data()
    assert second.last_usage_end == _utc(22, 3)


async def test_hours_that_turn_from_zero_to_usage_are_a_late_delivery(setup, freezer):
    coordinator, client = setup({date(2026, 11, 22): [(h, 0.0) for h in range(6)]})
    first = await coordinator._async_update_data()
    assert first.last_late_delivery is None

    freezer.move_to("2026-11-22 13:00:00+00:00")
    client.data = {
        date(2026, 11, 22): [(0, 0.0), (1, 0.0), (2, 0.0), (3, 0.04), (4, 0.01), (5, 0.0)]
    }
    second = await coordinator._async_update_data()
    assert second.late_hours == 2
    assert second.last_late_delivery == datetime(2026, 11, 22, 13, 0, tzinfo=UTC)

    # Unchanged data is no new delivery, and the last one is remembered.
    freezer.move_to("2026-11-22 14:00:00+00:00")
    third = await coordinator._async_update_data()
    assert third.last_late_delivery == second.last_late_delivery
    assert third.late_hours == 2


async def test_the_hour_that_just_ended_is_not_a_late_delivery(setup, freezer):
    # 13:00 local is the current hour at 12:30 UTC and still 0; it fills in
    # half an hour after it ends, which is normal.
    coordinator, client = setup({date(2026, 11, 22): [(12, 0.1), (13, 0.0)]})
    await coordinator._async_update_data()

    freezer.move_to("2026-11-22 13:35:00+00:00")  # 14:35 local
    client.data = {date(2026, 11, 22): [(12, 0.1), (13, 0.05), (14, 0.0)]}
    data = await coordinator._async_update_data()
    assert data.last_late_delivery is None


# -- hourly sum against the portal's day view (#19) -------------------------


def test_compare_rows_puts_the_day_total_next_to_the_hourly_sum():
    per_day = {
        date(2026, 12, 1): [(0, 0.1), (1, 0.0), (2, 0.2)],
        date(2026, 12, 2): [(0, 0.5), (1, 0.0)],
    }
    rows = coordinator_module._compare_rows(
        {1: 0.5, 2: 0.4, 3: 0.2}, per_day, date(2026, 12, 1), date(2026, 12, 3)
    )
    first, second, third = rows
    assert first["day_view"] == 0.5 and first["hourly_sum"] == pytest.approx(0.3)
    assert first["difference"] == pytest.approx(0.2)
    assert first["hours"] == 3 and first["zero_hours"] == 1
    # Hours 1..2 of the 1st plus hour 0 of the 2nd.
    assert first["shifted_sum"] == pytest.approx(0.2 + 0.5)
    assert second["shifted_sum"] is None  # the 3rd has no hourly data
    assert third["hourly_sum"] is None and third["difference"] is None
    assert third["day_view"] == 0.2


async def test_compare_totals_reports_the_month_so_far(setup):
    coordinator, client = setup(DATA)
    client.month_totals = {20: 2.0, 21: 6.0, 22: 9.0}
    result = await coordinator.async_compare_totals(0)

    assert result["month"] == "2026-11"
    assert result["days_compared"] == 3
    assert result["day_view_total"] == pytest.approx(17.0)
    assert result["hourly_total"] == pytest.approx(1.0 + 5.0 + 9.5)  # 20th has 23:00 only
    assert result["rows"][-1]["date"] == "2026-11-22"
    assert result["hourly_as_share_of_day_view"] == pytest.approx(15.5 / 17.0, abs=1e-3)


async def test_compare_totals_for_an_earlier_month_has_no_hourly_data(setup):
    coordinator, client = setup(DATA)
    client.month_totals = {1: 0.4}
    result = await coordinator.async_compare_totals(1)
    assert result["month"] == "2026-10"
    assert result["days_compared"] == 0
    assert result["hourly_as_share_of_day_view"] is None
    assert result["rows"][0]["day_view"] == 0.4


# -- scaling the hourly values to the portal's day totals (#19) ---------------


def test_calibrating_keeps_the_hourly_profile_and_hits_the_day_total():
    series = [(8, 1.0), (9, 3.0), (10, 0.0)]
    scaled = _calibrate_day(series, 4.4)
    assert [h for h, _ in scaled] == [8, 9, 10]
    assert [v for _, v in scaled] == pytest.approx([1.1, 3.3, 0.0])
    assert sum(v for _, v in scaled) == pytest.approx(4.4)


@pytest.mark.parametrize("total", [None, 0, -1.0])
def test_calibrating_needs_a_usable_day_total(total):
    series = [(8, 1.0), (9, 3.0)]
    assert _calibrate_day(series, total) == series


def test_calibrating_leaves_a_day_without_usage_alone():
    series = [(8, 0.0), (9, 0.0)]
    assert _calibrate_day(series, 2.0) == series


def test_a_day_total_far_from_the_hourly_sum_is_not_trusted():
    series = [(8, 1.0), (9, 1.0)]
    assert _calibrate_day(series, 20.0) == series  # an estimate, not usage
    assert _calibrate_day(series, 0.5) == series


OLD = date(2026, 11, 16)  # more than three days before the 22nd
RECENT = date(2026, 11, 20)


async def test_old_days_are_scaled_to_the_portal_day_total(setup, hass):
    coordinator, client = setup(
        {OLD: [(8, 1.0), (9, 1.0)], RECENT: [(8, 1.0), (9, 1.0)]}, backfill_days=6
    )
    client.month_totals = {OLD.day: 2.4, RECENT.day: 2.4}
    await coordinator._async_update_data()

    sums = await _sums(hass)
    assert sums[datetime(2026, 11, 16, 7, tzinfo=UTC)] == pytest.approx(1.2)
    assert sums[datetime(2026, 11, 16, 8, tzinfo=UTC)] == pytest.approx(2.4)
    # The recent day may still be waiting for late hours: left as delivered.
    assert sums[datetime(2026, 11, 20, 8, tzinfo=UTC)] == pytest.approx(4.4)


async def test_calibration_can_be_switched_off(setup, hass):
    coordinator, client = setup(
        {OLD: [(8, 1.0), (9, 1.0)]}, backfill_days=6, options={CONF_CALIBRATE: False}
    )
    client.month_totals = {OLD.day: 2.4}
    await coordinator._async_update_data()

    sums = await _sums(hass)
    assert sums[datetime(2026, 11, 16, 8, tzinfo=UTC)] == pytest.approx(2.0)


async def test_missing_day_totals_leave_the_hourly_values_alone(setup, hass):
    coordinator, client = setup({OLD: [(8, 1.0), (9, 1.0)]}, backfill_days=6)
    client.month_error = ForsyningOnlineNoDataError("no day view")
    await coordinator._async_update_data()

    sums = await _sums(hass)
    assert sums[datetime(2026, 11, 16, 8, tzinfo=UTC)] == pytest.approx(2.0)


async def test_rejected_login_while_reading_day_totals_starts_reauth(setup):
    coordinator, client = setup({OLD: [(8, 1.0)]}, backfill_days=6)
    client.month_error = ForsyningOnlineAuthError("rejected")
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


async def test_the_cost_statistic_follows_the_scaled_values(setup, hass):
    coordinator, client = setup(
        {OLD: [(8, 1.0), (9, 1.0)]}, backfill_days=6, options={"price_per_m3": 10.0}
    )
    client.month_totals = {OLD.day: 2.4}
    await coordinator._async_update_data()

    costs = await _stat_sums(hass, f"{DOMAIN}:water_cost")
    assert costs[datetime(2026, 11, 16, 8, tzinfo=UTC)] == pytest.approx(24.0)


async def test_later_updates_reread_days_until_they_are_old_enough(
    setup, hass, freezer
):
    """A day is calibrated once it is three days old, so it must be re-read."""
    day = date(2026, 11, 19)
    coordinator, client = setup({day: [(8, 1.0), (9, 1.0)]}, backfill_days=3)
    client.month_totals = {day.day: 2.4}
    await coordinator._async_update_data()
    await async_wait_recording_done(hass)
    assert (await _sums(hass))[datetime(2026, 11, 19, 8, tzinfo=UTC)] == pytest.approx(2.0)

    freezer.move_to("2026-11-23 12:30:00+00:00")  # the 19th is now old enough
    client.data[date(2026, 11, 22)] = [(8, 1.0)]
    await coordinator._async_update_data()

    sums = await _sums(hass)
    assert sums[datetime(2026, 11, 19, 8, tzinfo=UTC)] == pytest.approx(2.4)
    assert sums[datetime(2026, 11, 22, 7, tzinfo=UTC)] == pytest.approx(3.4)
