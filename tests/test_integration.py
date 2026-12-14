"""Whole-integration tests: setup, config flow, options, reauth, action, diagnostics.

The portal client is replaced by a fake. Needs Home Assistant's test plugin.
"""

import asyncio
import types
from datetime import date

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

import voluptuous as vol
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

import custom_components.forsyningonline as integration
import custom_components.forsyningonline.config_flow as config_flow
from custom_components.forsyningonline import coordinator as coordinator_module
from custom_components.forsyningonline.api import (
    ForsyningOnlineAuthError,
    ForsyningOnlineError,
    ForsyningOnlineNoDataError,
)
from custom_components.forsyningonline.const import DOMAIN
from custom_components.forsyningonline.diagnostics import (
    async_get_config_entry_diagnostics,
)

DATA = {
    date(2026, 11, 20): [(h, 0.1) for h in range(24)],
    date(2026, 11, 21): [(h, 0.1) for h in range(24)],
    date(2026, 11, 22): [(h, 0.1) for h in range(13)],
}


class FakeClient:
    """Stands in for ForsyningOnlineClient."""

    last = None

    def __init__(self, session, username, password, **kwargs):
        self.username = username
        self.password = password
        self.fail_auth = False
        self.structure = {"hour": {"http_status": 200, "result": "ok: 13 hours"}}
        FakeClient.last = self

    async def async_login(self):
        if self.password == "bad":
            raise ForsyningOnlineAuthError("wrong password")
        if self.username == "down":
            raise ForsyningOnlineError("cannot reach")

    async def async_get_month_days(self, day):
        return {20: 2.0, 21: 2.4, 22: 1.3}

    async def async_explore(self, day):
        if self.username == "explore-fails":
            raise ForsyningOnlineError("down")
        return {"hour": {"structure": {"json": True}, "texts": [{"path": "a", "text": "Totalt"}]}}

    async def async_get_day_series(self, day, *, drop_placeholder=True):
        if self.fail_auth:
            raise ForsyningOnlineAuthError("rejected")
        if day not in DATA:
            raise ForsyningOnlineNoDataError("no data")
        return DATA[day]

    async def async_get_years(self, first_year):
        return {first_year: 123.456}


@pytest.fixture(autouse=True)
def fake_portal(monkeypatch):
    async def _sleep(_):
        return None

    monkeypatch.setattr(
        coordinator_module, "asyncio", types.SimpleNamespace(sleep=_sleep)
    )
    monkeypatch.setattr(integration, "ForsyningOnlineClient", FakeClient)
    monkeypatch.setattr(config_flow, "ForsyningOnlineClient", FakeClient)


@pytest.fixture
async def env(recorder_mock, enable_custom_integrations, hass, freezer):
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    await hass.config.async_update(currency="DKK")
    freezer.move_to("2026-11-22 12:30:00+00:00")
    return hass


async def _add_entry(hass, options=None):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="u",
        data={"username": "u", "password": "secret", "backfill_days": 2},
        options=options or {},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_setup_creates_the_sensors_and_unloads(env):
    entry = await _add_entry(env)
    assert entry.state is ConfigEntryState.LOADED

    states = {s.entity_id: s.state for s in env.states.async_all("sensor")}
    assert states == {
        "sensor.forsyning_online_water_used_today": "1.3",
        "sensor.forsyning_online_water_used_yesterday": "2.4",
        "sensor.forsyning_online_water_used_this_year": "123.456",
        "sensor.forsyning_online_water_used_last_hour": "0.1",
        "sensor.forsyning_online_last_water_usage": "2026-11-22T12:00:00+00:00",
    }

    assert await env.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_config_flow_creates_an_entry_and_refuses_the_same_account_twice(env):
    result = await env.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await env.config_entries.flow.async_configure(
        result["flow_id"], {"username": "Bob", "password": "p", "backfill_days": 5}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["username"] == "Bob"

    again = await env.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    again = await env.config_entries.flow.async_configure(
        again["flow_id"], {"username": "bob", "password": "x", "backfill_days": 5}
    )
    assert again["type"] is FlowResultType.ABORT
    assert again["reason"] == "already_configured"


@pytest.mark.parametrize(
    ("username", "password", "error"),
    [("u", "bad", "invalid_auth"), ("down", "p", "cannot_connect")],
)
async def test_config_flow_shows_login_errors(env, username, password, error):
    result = await env.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await env.config_entries.flow.async_configure(
        result["flow_id"],
        {"username": username, "password": password, "backfill_days": 5},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}


async def test_sensors_expose_trailing_zero_hours_and_late_deliveries(env):
    await _add_entry(env)
    today = env.states.get("sensor.forsyning_online_water_used_today")
    yesterday = env.states.get("sensor.forsyning_online_water_used_yesterday")
    assert today.attributes["trailing_zero_hours"] == 0
    assert yesterday.attributes["trailing_zero_hours"] == 0
    last_usage = env.states.get("sensor.forsyning_online_last_water_usage")
    assert last_usage.attributes.get("device_class") == "timestamp"
    assert "last_late_delivery" not in last_usage.attributes


async def test_a_rejected_login_starts_reauth_and_a_new_password_fixes_it(env):
    entry = await _add_entry(env)
    FakeClient.last.fail_auth = True
    await entry.runtime_data.async_refresh()
    await env.async_block_till_done()

    flows = [
        f for f in env.config_entries.flow.async_progress()
        if f["context"].get("source") == SOURCE_REAUTH
    ]
    assert len(flows) == 1

    result = await env.config_entries.flow.async_configure(
        flows[0]["flow_id"], {"password": "new-secret"}
    )
    await env.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data["password"] == "new-secret"


async def test_reconfigure_changes_the_password(env):
    entry = await _add_entry(env)
    result = await entry.start_reconfigure_flow(env)
    assert result["type"] is FlowResultType.FORM
    result = await env.config_entries.flow.async_configure(
        result["flow_id"], {"username": "u", "password": "new-secret"}
    )
    await env.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["password"] == "new-secret"
    assert entry.state is ConfigEntryState.LOADED


async def test_reconfigure_can_change_the_username(env):
    entry = await _add_entry(env)
    result = await entry.start_reconfigure_flow(env)
    result = await env.config_entries.flow.async_configure(
        result["flow_id"], {"username": "New.User@example.com", "password": "pw"}
    )
    await env.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["username"] == "New.User@example.com"
    assert entry.unique_id == "new.user@example.com"
    assert entry.title == "Forsyning Online (New.User@example.com)"


async def test_reconfigure_refuses_an_account_that_is_already_set_up(env):
    entry = await _add_entry(env)
    other = MockConfigEntry(
        domain=DOMAIN,
        unique_id="other@example.com",
        data={"username": "other@example.com", "password": "x", "backfill_days": 5},
    )
    other.add_to_hass(env)
    result = await entry.start_reconfigure_flow(env)
    result = await env.config_entries.flow.async_configure(
        result["flow_id"], {"username": "Other@example.com", "password": "pw"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data["username"] == "u"


async def test_reconfigure_shows_an_error_for_a_bad_password(env):
    entry = await _add_entry(env)
    result = await entry.start_reconfigure_flow(env)
    result = await env.config_entries.flow.async_configure(
        result["flow_id"], {"username": "u", "password": "bad"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}
    assert entry.data["password"] != "bad"


def test_sensor_platform_does_not_limit_parallel_updates():
    from custom_components.forsyningonline import sensor

    assert sensor.PARALLEL_UPDATES == 0


async def test_options_flow_saves_the_price_and_reloads(env):
    entry = await _add_entry(env)
    result = await env.config_entries.options.async_init(entry.entry_id)
    result = await env.config_entries.options.async_configure(
        result["flow_id"],
        {"update_interval_minutes": 30, "price_per_m3": 16.2, "page_id": "page"},
    )
    await env.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["price_per_m3"] == 16.2
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.update_interval.total_seconds() == 30 * 60


async def test_import_history_action_runs_in_the_background(env):
    entry = await _add_entry(env)
    FakeClient.last.fail_auth = False
    await env.services.async_call(DOMAIN, "import_history", {"days": 3}, blocking=True)
    # The action has returned; the import is a task that finishes on its own.
    await entry.runtime_data.history_task
    await async_wait_recording_done(env)
    assert entry.runtime_data.data.today == pytest.approx(1.3)
    notes = env.data["persistent_notification"]
    assert any("Imported the last 3 days" in n["message"] for n in notes.values())


async def test_import_history_action_returns_before_the_import_is_done(env):
    entry = await _add_entry(env)
    FakeClient.last.fail_auth = False
    gate = asyncio.Event()
    original = FakeClient.async_get_day_series

    async def slow(self, day, **kwargs):
        await gate.wait()
        return await original(self, day, **kwargs)

    FakeClient.async_get_day_series = slow
    try:
        await env.services.async_call(
            DOMAIN, "import_history", {"days": 3}, blocking=True
        )
        assert not entry.runtime_data.history_task.done()
        with pytest.raises(ServiceValidationError):
            await env.services.async_call(
                DOMAIN, "import_history", {"days": 3}, blocking=True
            )
        gate.set()
        await entry.runtime_data.history_task
    finally:
        FakeClient.async_get_day_series = original


async def test_import_history_failure_is_reported_not_raised(env):
    entry = await _add_entry(env)
    FakeClient.last.fail_auth = False
    original = FakeClient.async_get_day_series

    async def broken(self, day, **kwargs):
        raise ForsyningOnlineError("portal down")

    FakeClient.async_get_day_series = broken
    try:
        await env.services.async_call(
            DOMAIN, "import_history", {"days": 3}, blocking=True
        )
        await entry.runtime_data.history_task
    finally:
        FakeClient.async_get_day_series = original
    notes = env.data["persistent_notification"]
    assert any("import failed" in n["message"] for n in notes.values())


async def test_import_history_rejected_login_starts_reauth(env):
    entry = await _add_entry(env)
    FakeClient.last.fail_auth = True
    await env.services.async_call(DOMAIN, "import_history", {"days": 3}, blocking=True)
    await entry.runtime_data.history_task
    flows = env.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert any(f["context"]["source"] == SOURCE_REAUTH for f in flows)


async def test_explore_portal_returns_what_the_portal_answers(env):
    await _add_entry(env)
    response = await env.services.async_call(
        DOMAIN, "explore_portal", {}, blocking=True, return_response=True
    )
    assert response["day"] == "2026-11-21"
    assert response["accounts"][0]["hour"]["texts"][0]["text"] == "Totalt"
    assert "before sharing" in response["note"]


async def test_explore_portal_reports_a_portal_that_is_down(env):
    entry = await _add_entry(env)
    entry.runtime_data._client.username = "explore-fails"
    with pytest.raises(HomeAssistantError):
        await env.services.async_call(
            DOMAIN, "explore_portal", {}, blocking=True, return_response=True
        )


async def test_compare_portal_totals_returns_the_table(env):
    await _add_entry(env)
    response = await env.services.async_call(
        DOMAIN, "compare_portal_totals", {}, blocking=True, return_response=True
    )
    account = response["accounts"][0]
    assert account["month"] == "2026-11"
    assert account["days_compared"] == 3
    assert {r["date"] for r in account["rows"]} >= {"2026-11-21", "2026-11-22"}


async def test_import_history_action_refuses_nonsense_days(env):
    await _add_entry(env)
    with pytest.raises(vol.Invalid):
        await env.services.async_call(
            DOMAIN, "import_history", {"days": 0}, blocking=True
        )


async def test_diagnostics_redact_the_login(env):
    entry = await _add_entry(env)
    diagnostics = await async_get_config_entry_diagnostics(env, entry)
    text = str(diagnostics)
    assert "secret" not in text
    assert diagnostics["entry"]["data"]["username"] == "**REDACTED**"
    assert diagnostics["entry"]["data"]["password"] == "**REDACTED**"
    assert diagnostics["portal_structure"]["hour"]["result"] == "ok: 13 hours"
    assert diagnostics["data"]["today"] == pytest.approx(1.3)
