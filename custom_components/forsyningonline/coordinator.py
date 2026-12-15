"""Data coordinator: fetches hourly usage and imports it as statistics."""

from __future__ import annotations

import asyncio
import logging
from asyncio import Lock
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo

from homeassistant.components import persistent_notification
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    ForsyningOnlineAuthError,
    ForsyningOnlineClient,
    ForsyningOnlineError,
    ForsyningOnlineNoDataError,
)
from .const import (
    CONF_BACKFILL_DAYS,
    CONF_CALIBRATE,
    CONF_PRICE,
    CONF_UPDATE_INTERVAL,
    COST_STATISTIC_ID_SUFFIX,
    DEFAULT_BACKFILL_DAYS,
    DEFAULT_CALIBRATE,
    DEFAULT_PRICE,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    MAX_BACKFILL_DAYS,
    MIN_UPDATE_INTERVAL,
    STATISTIC_ID_SUFFIX,
)

_LOGGER = logging.getLogger(__name__)

# Statistics are written in pieces of this many days, so a failure halfway
# through a long backfill keeps what was already fetched.
CHUNK_DAYS = 7
# Days newer than this are live data. Only older days can hold the portal's
# manual-reading total at 00:00, so only they get it filtered out; a big value
# on a recent day is real usage and must not be hidden.
PLACEHOLDER_MIN_AGE_DAYS = 3
# Days older than this get their hourly values scaled to the portal's day total
# (newer days may still wait for late-delivered hours). Every update re-reads
# the days back to this age, so each day is calibrated once it is old enough.
CALIBRATION_MIN_AGE_DAYS = 3
# A day total further from the hourly sum than this factor is not trusted (the
# portal's day view can hold an estimate the hourly view does not), so that
# day keeps its raw hourly values.
CALIBRATION_MAX_RATIO = 1.5
# How far back to look for the cumulative sum an import continues from.
SUM_LOOKBACK = timedelta(days=30)
# An hour counts as delivered late when it was still 0 at the previous update
# even though it had ended more than this long before (hours normally arrive
# about half an hour after they end).
LATE_DELIVERY_AFTER = timedelta(hours=2)


@dataclass
class UsageData:
    """What the sensors show."""

    today: float | None
    yesterday: float | None
    last_hour: float | None
    last_hour_start: datetime | None
    year_total: float | None = None
    # Consecutive 0-usage hours at the end of the day. The portal fills hours
    # it has not delivered yet with 0, so a high number means "quiet or late".
    today_trailing_zero_hours: int | None = None
    yesterday_trailing_zero_hours: int | None = None
    # End of the newest hour with usage, and the last time hours that were 0
    # turned out to have usage after all (a late delivery by the portal).
    last_usage_end: datetime | None = None
    last_late_delivery: datetime | None = None
    late_hours: int | None = None


def _utc_start(value: float | datetime) -> datetime:
    """A statistics row's ``start`` (a timestamp or a datetime) as UTC."""
    if isinstance(value, (int, float)):
        return dt_util.utc_from_timestamp(value)
    return dt_util.as_utc(value)


def _local_hour_to_utc(
    day: date, hour: int, fold: int, tz: tzinfo
) -> datetime | None:
    """UTC start of a local clock hour, or None if that hour does not exist.

    ``fold`` is 1 for the second pass through a repeated hour (clocks going
    back). An hour skipped when clocks go forward has no UTC start.
    """
    local = datetime.combine(day, time(hour), tzinfo=tz).replace(fold=fold)
    utc = dt_util.as_utc(local)
    back = utc.astimezone(tz)
    if back.date() != day or back.hour != hour:
        return None
    return utc


def _hour_deltas(
    days: list[date],
    per_day: dict[date, list[tuple[int, float]]],
    tz: tzinfo,
    now_utc: datetime,
) -> list[tuple[datetime, float]]:
    """Ordered ``(utc_hour_start, cubic_metres)``, future hours left out."""
    deltas: dict[datetime, float] = {}
    for day in days:
        seen: dict[int, int] = {}
        for hour, value in per_day.get(day, []):
            fold = seen.get(hour, 0)
            seen[hour] = fold + 1
            if fold > 1:
                continue
            start = _local_hour_to_utc(day, hour, fold, tz)
            if start is None or start > now_utc:
                continue
            deltas[start] = value
    return sorted(deltas.items())


def _calibrate_day(
    series: list[tuple[int, float]], day_total: float | None
) -> list[tuple[int, float]]:
    """Scale one day's hourly values so they add up to the portal's day total.

    The hourly profile is kept as the distribution key. The series is returned
    unchanged without a usable day total, without any usage in it, or when the
    two differ by more than ``CALIBRATION_MAX_RATIO``.
    """
    if day_total is None or day_total <= 0:
        return series
    hourly = sum(value for _, value in series)
    if hourly <= 0:
        return series
    ratio = day_total / hourly
    if ratio > CALIBRATION_MAX_RATIO or ratio < 1 / CALIBRATION_MAX_RATIO:
        return series
    return [(hour, value * ratio) for hour, value in series]


def _trailing_zero_hours(
    day: date,
    per_day: dict[date, list[tuple[int, float]]],
    tz: tzinfo,
    now_utc: datetime,
) -> int | None:
    """Number of 0-usage hours at the end of ``day`` (None without any hours).

    For today this stops at the current hour. Uses the UTC-ordered hours, so
    days with 23 or 25 hours are counted correctly.
    """
    ordered = _hour_deltas([day], per_day, tz, now_utc)
    if not ordered:
        return None
    count = 0
    for _, value in reversed(ordered):
        if value > 0:
            break
        count += 1
    return count


def _compare_rows(
    day_totals: dict[int, float],
    per_day: dict[date, list[tuple[int, float]]],
    first: date,
    last: date,
) -> list[dict]:
    """Per day: the portal's day total next to the sum of its hourly values.

    ``shifted_sum`` tests the idea that the hour labels are off by one: hours
    1..23 of the day plus hour 0 of the next day.
    """
    rows: list[dict] = []
    day = first
    while day <= last:
        series = per_day.get(day)
        total = day_totals.get(day.day)
        row: dict = {
            "date": day.isoformat(),
            "day_view": None if total is None else round(total, 3),
            "hourly_sum": None,
            "difference": None,
            "hours": 0,
            "zero_hours": 0,
            "shifted_sum": None,
        }
        if series:
            hourly = sum(value for _, value in series)
            row["hourly_sum"] = round(hourly, 3)
            row["hours"] = len(series)
            row["zero_hours"] = sum(1 for _, value in series if value == 0)
            if total is not None:
                row["difference"] = round(total - hourly, 3)
            following = per_day.get(day + timedelta(days=1))
            if following:
                row["shifted_sum"] = round(
                    sum(value for _, value in series[1:]) + following[0][1], 3
                )
        rows.append(row)
        day += timedelta(days=1)
    return rows


def _metadata(
    name: str,
    statistic_id: str,
    unit: str = UnitOfVolume.CUBIC_METERS,
    unit_class: str | None = "volume",
) -> StatisticMetaData:
    """Build metadata that works across Home Assistant versions."""
    meta: dict = {
        "has_sum": True,
        "name": name,
        "source": DOMAIN,
        "statistic_id": statistic_id,
        "unit_of_measurement": unit,
    }
    annotations = getattr(StatisticMetaData, "__annotations__", {})
    if "mean_type" in annotations:
        try:
            from homeassistant.components.recorder.models import (
                StatisticMeanType,
            )

            meta["mean_type"] = StatisticMeanType.NONE
        except ImportError:  # pragma: no cover
            meta["has_mean"] = False
    if "has_mean" in annotations and "mean_type" not in meta:
        meta["has_mean"] = False
    if "unit_class" in annotations:
        meta["unit_class"] = unit_class
    return StatisticMetaData(**meta)  # type: ignore[typeddict-item]


class ForsyningOnlineCoordinator(DataUpdateCoordinator[UsageData]):
    """Polls the portal and keeps the long-term statistics up to date."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: ForsyningOnlineClient,
    ) -> None:
        interval = max(
            MIN_UPDATE_INTERVAL,
            int(entry.options.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)),
        )
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(minutes=interval),
        )
        self._client = client
        self._entry = entry
        self.statistic_id = f"{DOMAIN}:{STATISTIC_ID_SUFFIX}"
        self.cost_statistic_id = f"{DOMAIN}:{COST_STATISTIC_ID_SUFFIX}"
        self._import_lock = Lock()
        self.history_task: asyncio.Task[None] | None = None
        # What the previous update saw, to spot hours the portal delivers late.
        self._previous_hours: dict[datetime, float] | None = None
        self._previous_fetch: datetime | None = None
        self._last_usage_end: datetime | None = None
        self._last_late: tuple[datetime, int] | None = None

    @property
    def portal_structure(self) -> dict:
        """Shape of the portal's latest answers (no values), for diagnostics."""
        return self._client.structure

    async def async_explore_portal(self, day: date) -> dict:
        """Describe what the portal answers for several view scopes."""
        try:
            return await self._client.async_explore(day)
        except ForsyningOnlineError as err:
            raise HomeAssistantError(f"Could not explore the portal: {err}") from err

    async def async_compare_totals(self, months_back: int) -> dict:
        """Compare the portal's day view with the sum of its hourly values."""
        today = dt_util.now().date()
        month_start = today.replace(day=1)
        for _ in range(months_back):
            month_start = (month_start - timedelta(days=1)).replace(day=1)
        next_month = (month_start + timedelta(days=32)).replace(day=1)
        last = min(next_month - timedelta(days=1), today)
        try:
            day_totals = await self._client.async_get_month_days(month_start)
            per_day: dict[date, list[tuple[int, float]]] = {}
            # One day beyond the month, for the shifted sum of the last day.
            day = month_start
            while day <= min(last + timedelta(days=1), today):
                try:
                    per_day[day] = await self._client.async_get_day_series(day)
                except ForsyningOnlineNoDataError:
                    pass
                await asyncio.sleep(0.3)
                day += timedelta(days=1)
        except ForsyningOnlineError as err:
            raise HomeAssistantError(f"Could not compare the totals: {err}") from err

        rows = _compare_rows(day_totals, per_day, month_start, last)
        both = [r for r in rows if r["difference"] is not None]
        day_sum = round(sum(r["day_view"] for r in both), 3)
        hour_sum = round(sum(r["hourly_sum"] for r in both), 3)
        return {
            "month": month_start.strftime("%Y-%m"),
            "days_compared": len(both),
            "day_view_total": day_sum,
            "hourly_total": hour_sum,
            "hourly_as_share_of_day_view": round(hour_sum / day_sum, 3) if day_sum else None,
            "rows": rows,
        }

    # -- statistics helpers -------------------------------------------------

    async def _last_imported_hour(
        self, statistic_id: str | None = None
    ) -> datetime | None:
        statistic_id = statistic_id or self.statistic_id
        result = await get_instance(self.hass).async_add_executor_job(
            get_last_statistics,
            self.hass,
            1,
            statistic_id,
            True,
            {"sum"},
        )
        rows = result.get(statistic_id)
        if not rows:
            return None
        return _utc_start(rows[0]["start"])

    async def _sum_before(
        self, first_hour: datetime, statistic_id: str | None = None
    ) -> float:
        """Cumulative sum just before ``first_hour`` (0 if nothing earlier).

        Looks back over SUM_LOOKBACK rather than a single hour: if the hour
        right before happens to be missing, starting from 0 would make the
        cumulative sum jump back to zero.
        """
        statistic_id = statistic_id or self.statistic_id
        result = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            first_hour - SUM_LOOKBACK,
            first_hour,
            {statistic_id},
            "hour",
            None,
            {"sum"},
        )
        rows = result.get(statistic_id) or []
        for row in reversed(rows):
            total = row.get("sum")
            if total is not None:
                return float(total)
        return 0.0

    def _calibrate(self) -> bool:
        return bool(self._entry.options.get(CONF_CALIBRATE, DEFAULT_CALIBRATE))

    def _price(self) -> float:
        try:
            return max(0.0, float(self._entry.options.get(CONF_PRICE, DEFAULT_PRICE)))
        except (TypeError, ValueError):
            return 0.0

    def _cost_metadata(self) -> StatisticMetaData:
        return _metadata(
            "Forsyning Online water cost",
            self.cost_statistic_id,
            unit=self.hass.config.currency,
            unit_class=None,
        )

    async def _backfill_cost(self, price: float) -> dict[datetime, float]:
        """Price usage that has no cost yet.

        Covers the first time a price is set and any hours imported while the
        price was off: every imported water hour after the last cost hour gets
        ``usage * price``.

        Returns the cumulative cost it queued, by hour. The recorder may not
        have stored these yet when the main import runs right after, so the
        import continues from this map instead of reading them back.
        """
        written: dict[datetime, float] = {}
        cost_last = await self._last_imported_hour(self.cost_statistic_id)
        start = (
            datetime(2000, 1, 1, tzinfo=dt_util.UTC)
            if cost_last is None
            else cost_last - SUM_LOOKBACK
        )
        result = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            start,
            None,
            {self.statistic_id},
            "hour",
            None,
            {"sum"},
        )
        rows = result.get(self.statistic_id) or []

        cost = 0.0
        previous: float | None = 0.0
        if cost_last is not None:
            cost = await self._sum_before(
                cost_last + timedelta(hours=1), self.cost_statistic_id
            )
            previous = None  # unknown until a row at or before cost_last is seen

        stats: list[StatisticData] = []
        for row in rows:
            total = row.get("sum")
            if total is None:
                continue
            row_start = _utc_start(row["start"])
            total = float(total)
            if cost_last is not None and row_start <= cost_last:
                previous = total
                continue
            if previous is None:
                # No usage figure to measure the first new hour against.
                previous = total
                continue
            cost += max(0.0, total - previous) * price
            previous = total
            stats.append(StatisticData(start=row_start, state=cost, sum=cost))
            written[row_start] = cost
        if stats:
            async_add_external_statistics(self.hass, self._cost_metadata(), stats)
        return written

    async def _cost_base(
        self, first_hour: datetime, written: dict[datetime, float]
    ) -> float:
        """Cumulative cost just before ``first_hour``."""
        earlier = [start for start in written if start < first_hour]
        if earlier:
            return written[max(earlier)]
        return await self._sum_before(first_hour, self.cost_statistic_id)

    # -- main update --------------------------------------------------------

    async def _async_update_data(self) -> UsageData:
        return await self._async_import()

    def async_start_history_import(self, days: int) -> None:
        """Start a history import in the background and return at once.

        The import can take minutes, so it must not block the action call.
        The outcome is reported as a persistent notification.
        """
        if self.history_task is not None and not self.history_task.done():
            raise ServiceValidationError("A history import is already running")
        self.history_task = self._entry.async_create_background_task(
            self.hass,
            self._run_history_import(days),
            name=f"{DOMAIN} history import",
        )

    async def _run_history_import(self, days: int) -> None:
        notification_id = f"{DOMAIN}_import_history_{self._entry.entry_id}"
        try:
            await self.async_import_history(days)
        except ConfigEntryAuthFailed:
            self._entry.async_start_reauth(self.hass)
            message = "The portal rejected the login. Re-enter your password."
        except UpdateFailed as err:
            _LOGGER.error("History import failed: %s", err)
            message = f"The history import failed: {err}"
        else:
            message = f"Imported the last {days} days of water usage."
        persistent_notification.async_create(
            self.hass,
            message,
            title="Forsyning Online: Import history",
            notification_id=notification_id,
        )

    async def async_import_history(self, days: int) -> UsageData:
        """Import ``days`` days of history (the action "import_history").

        Writes the whole range up to now again, so the cumulative sums stay
        consistent whether the range is older or newer than what exists.
        """
        today = dt_util.now().date()
        data = await self._async_import(start_day=today - timedelta(days=max(days, 1)))
        self.async_set_updated_data(data)
        return data

    async def _async_import(self, start_day: date | None = None) -> UsageData:
        async with self._import_lock:
            return await self._async_import_locked(start_day)

    async def _async_import_locked(self, start_day: date | None) -> UsageData:
        tz = dt_util.get_default_time_zone()
        today = dt_util.now().date()
        yesterday = today - timedelta(days=1)

        price = self._price()
        calibrate = self._calibrate()
        month_totals: dict[tuple[int, int], dict[int, float] | None] = {}
        backfilled: dict[datetime, float] = {}
        if price > 0:
            backfilled = await self._backfill_cost(price)

        last_hour_imported = await self._last_imported_hour()
        if start_day is not None:
            pass  # explicit history import
        elif last_hour_imported is None:
            backfill = min(
                int(self._entry.data.get(CONF_BACKFILL_DAYS, DEFAULT_BACKFILL_DAYS)),
                MAX_BACKFILL_DAYS,
            )
            start_day = today - timedelta(days=max(backfill, 1))
        else:
            start_day = min(
                dt_util.as_local(last_hour_imported).date()
                - timedelta(days=1 + (CALIBRATION_MIN_AGE_DAYS if calibrate else 0)),
                yesterday,
            )

        days = [start_day + timedelta(days=i) for i in range((today - start_day).days + 1)]
        per_day: dict[date, list[tuple[int, float]]] = {}
        running: float | None = None
        cost_running: float | None = None
        latest: tuple[datetime, float] | None = None

        try:
            for i in range(0, len(days), CHUNK_DAYS):
                chunk = days[i : i + CHUNK_DAYS]
                for day in chunk:
                    try:
                        per_day[day] = await self._client.async_get_day_series(
                            day,
                            drop_placeholder=day
                            < today - timedelta(days=PLACEHOLDER_MIN_AGE_DAYS),
                        )
                    except ForsyningOnlineNoDataError as err:
                        # Normal just after midnight, or before the meter existed.
                        _LOGGER.debug("No hourly data for %s: %s", day, err)
                    if calibrate and day in per_day and (
                        day < today - timedelta(days=CALIBRATION_MIN_AGE_DAYS)
                    ):
                        per_day[day] = _calibrate_day(
                            per_day[day],
                            await self._day_total(day, month_totals),
                        )
                    if len(days) > 3 and day != today:
                        await asyncio.sleep(0.3)  # gentle during backfill

                ordered = _hour_deltas(chunk, per_day, tz, dt_util.utcnow())
                if not ordered:
                    continue
                if running is None:
                    running = await self._sum_before(ordered[0][0])
                stats: list[StatisticData] = []
                for start, value in ordered:
                    running += value
                    stats.append(StatisticData(start=start, state=running, sum=running))
                async_add_external_statistics(
                    self.hass,
                    _metadata("Forsyning Online water usage", self.statistic_id),
                    stats,
                )
                if price > 0:
                    if cost_running is None:
                        cost_running = await self._cost_base(
                            ordered[0][0], backfilled
                        )
                    cost_stats: list[StatisticData] = []
                    for start, value in ordered:
                        cost_running += value * price
                        cost_stats.append(
                            StatisticData(
                                start=start, state=cost_running, sum=cost_running
                            )
                        )
                    async_add_external_statistics(
                        self.hass, self._cost_metadata(), cost_stats
                    )
                latest = ordered[-1]
        except ForsyningOnlineAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except ForsyningOnlineError as err:
            raise UpdateFailed(str(err)) from err

        if not per_day:
            # Not one day had data: more likely a changed portal than a quiet night.
            raise UpdateFailed("The portal returned no hourly data")

        def day_total(d: date) -> float | None:
            hours = per_day.get(d)
            return round(sum(v for _, v in hours), 3) if hours else None

        # Year to date comes from the portal's own yearly view. A failure here
        # must not break the hourly import, so it only leaves the sensor empty.
        year_total: float | None = None
        try:
            years = await self._client.async_get_years(today.year)
            year_value = years.get(today.year)
            year_total = round(year_value, 3) if year_value is not None else None
        except ForsyningOnlineAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except ForsyningOnlineError as err:
            _LOGGER.debug("Could not fetch yearly usage: %s", err)

        now_utc = dt_util.utcnow()
        self._track_delivery([yesterday, today], per_day, tz, now_utc)

        return UsageData(
            year_total=year_total,
            today=day_total(today),
            yesterday=day_total(yesterday),
            last_hour=latest[1] if latest else None,
            last_hour_start=latest[0] if latest else None,
            today_trailing_zero_hours=_trailing_zero_hours(
                today, per_day, tz, now_utc
            ),
            yesterday_trailing_zero_hours=_trailing_zero_hours(
                yesterday, per_day, tz, now_utc
            ),
            last_usage_end=self._last_usage_end,
            last_late_delivery=self._last_late[0] if self._last_late else None,
            late_hours=self._last_late[1] if self._last_late else None,
        )

    async def _day_total(
        self,
        day: date,
        cache: dict[tuple[int, int], dict[int, float] | None],
    ) -> float | None:
        """The portal's day-view total for ``day`` (None when it is unavailable)."""
        key = (day.year, day.month)
        if key not in cache:
            try:
                cache[key] = await self._client.async_get_month_days(day)
            except ForsyningOnlineAuthError:
                raise
            except ForsyningOnlineError as err:
                _LOGGER.debug("No day totals for %s-%02d: %s", *key, err)
                cache[key] = None
        totals = cache[key]
        return None if totals is None else totals.get(day.day)

    def _track_delivery(
        self,
        days: list[date],
        per_day: dict[date, list[tuple[int, float]]],
        tz: tzinfo,
        now_utc: datetime,
    ) -> None:
        """Remember the newest hour with usage and spot late deliveries."""
        current = dict(_hour_deltas(days, per_day, tz, now_utc))
        used = [start for start, value in current.items() if value > 0]
        if used:
            end = max(used) + timedelta(hours=1)
            if self._last_usage_end is None or end > self._last_usage_end:
                self._last_usage_end = end

        if self._previous_hours is not None and self._previous_fetch is not None:
            late = [
                start
                for start, value in current.items()
                if value > 0
                and self._previous_hours.get(start) == 0
                and self._previous_fetch >= start + LATE_DELIVERY_AFTER
            ]
            if late:
                self._last_late = (now_utc, len(late))
                _LOGGER.debug(
                    "Portal delivered %d hours late: %s",
                    len(late),
                    ", ".join(sorted(h.isoformat() for h in late)),
                )
        self._previous_hours = current
        self._previous_fetch = now_utc
