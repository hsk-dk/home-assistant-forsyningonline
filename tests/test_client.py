"""Client flow test against a fake portal (no Home Assistant needed).

The fake portal behaves like the real one: page requests fail with HTTP 500
unless the session has picked its location first.
"""

import asyncio
import importlib.util
import sys
import types
from datetime import date
from pathlib import Path

import pytest

# The fake portal listens on localhost; Home Assistant's test plugin (when
# installed) blocks sockets unless a test asks for them.
pytestmark = pytest.mark.usefixtures("socket_enabled")

aiohttp = pytest.importorskip("aiohttp")
from aiohttp import web  # noqa: E402

_DIR = Path(__file__).parent.parent / "custom_components" / "forsyningonline"
_pkg = types.ModuleType("fo_pkg")
_pkg.__path__ = [str(_DIR)]
sys.modules["fo_pkg"] = _pkg
api = importlib.import_module("fo_pkg.api")


def _fake_portal(calls):
    state = {"location_set": False, "tokens": 0}

    async def token(request):
        body = await request.json()
        calls.append("token")
        if body.get("password") != "good":
            return web.Response(status=401, text="nope")
        state["tokens"] += 1
        state["location_set"] = False  # a new login is a new session
        return web.json_response({"token": f"t{state['tokens']}", "role": "User"})

    def _authed(request):
        return request.headers.get("Authorization") == f"Bearer t{state['tokens']}"

    async def current(request):
        calls.append("current")
        if not _authed(request):
            return web.json_response({"message": "UNAUTHORIZED"}, status=401)
        return web.json_response({"sessionId": "s"})

    async def loc_all(request):
        calls.append("loc_all")
        return web.json_response([{"locationGuid": "L1", "relationId": "R1"}])

    async def loc_set(request):
        calls.append("loc_set")
        body = await request.json()
        assert body == {"locationGuid": "L1", "relationId": "R1"}
        state["location_set"] = True
        return web.Response(status=200)

    async def page(request):
        calls.append("page")
        if not _authed(request):
            return web.json_response({"message": "UNAUTHORIZED"}, status=401)
        if not state["location_set"]:
            return web.Response(status=500, text="boom")
        if state.get("empty"):
            return web.json_response({"elementType": 9, "sections": []})
        body = await request.json()
        assert body["option"]["form"]["selectedDate"] == "22-11-2026"
        scope = body["option"]["form"]["selectedViewscope"]
        if state.get("refuse_scope") == scope:
            return web.Response(status=500, text="no such view")
        if scope == "day" and state.get("day_chart"):
            return web.json_response(
                {
                    "elementType": 9,
                    "sections": [
                        {
                            "elementType": 8,
                            "content": [
                                {
                                    "elementType": 6,
                                    "data": [
                                        {"name": "1", "value": 0.3},
                                        {"name": "2", "value": "0,313"},
                                    ],
                                }
                            ],
                        }
                    ],
                }
            )
        if not state.get("explore"):
            assert scope == "hour"
        return web.json_response(
            {
                "elementType": 9,
                "sections": [
                    {
                        "elementType": 8,
                        "content": [
                            {
                                "elementType": 6,
                                "data": [{"name": "12:00", "value": 0.026}],
                            }
                        ],
                    }
                ],
            }
        )

    app = web.Application()
    app.router.add_post("/api/auth/token", token)
    app.router.add_get("/api/user/current", current)
    app.router.add_get("/api/Location/all", loc_all)
    app.router.add_post("/api/relay/Location/set", loc_set)
    app.router.add_post("/api/relay/page", page)
    return app, state


def _sync(coro):
    """Run a coroutine on a private loop.

    ``asyncio.run`` would reset the thread's current loop, which Home
    Assistant's test plugin (when installed) expects to be set.
    """
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


async def _run(password, scenario):
    calls = []
    app, state = _fake_portal(calls)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    api.API_BASE_URL = f"http://127.0.0.1:{port}/api"
    try:
        async with aiohttp.ClientSession() as session:
            client = api.ForsyningOnlineClient(session, "6449-1", password)
            return await scenario(client, state), calls
    finally:
        await runner.cleanup()


def test_login_selects_location_then_reads_page():
    async def scenario(client, state):
        return await client.async_get_day(date(2026, 11, 22))

    hours, calls = _sync(_run("good", scenario))
    assert hours == {12: pytest.approx(0.026)}
    assert calls == ["token", "current", "loc_all", "loc_set", "page"]


def test_bad_password_is_auth_error():
    async def scenario(client, state):
        with pytest.raises(api.ForsyningOnlineAuthError):
            await client.async_login()

    _sync(_run("bad", scenario))


def test_expired_token_logs_in_again():
    async def scenario(client, state):
        await client.async_get_day(date(2026, 11, 22))
        state["tokens"] += 1  # server forgets the client's token
        return await client.async_get_day(date(2026, 11, 22))

    hours, calls = _sync(_run("good", scenario))
    assert hours == {12: pytest.approx(0.026)}
    assert calls.count("token") == 2 and calls.count("loc_set") == 2


def test_expired_token_is_renewed_before_the_request(monkeypatch):
    """A token past its lifetime is replaced up front, not after a 401."""
    now = [1000.0]
    monkeypatch.setattr(api, "_monotonic", lambda: now[0])

    async def scenario(client, state):
        await client.async_get_day(date(2026, 11, 22))
        now[0] += 15 * 60
        return await client.async_get_day(date(2026, 11, 22))

    hours, calls = _sync(_run("good", scenario))
    assert hours == {12: pytest.approx(0.026)}
    assert calls == [
        "token", "current", "loc_all", "loc_set", "page",
        "token", "current", "loc_all", "loc_set", "page",
    ]  # no refused "page" call in between


def test_fresh_token_is_reused(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(api, "_monotonic", lambda: now[0])

    async def scenario(client, state):
        await client.async_get_day(date(2026, 11, 22))
        now[0] += 5 * 60
        return await client.async_get_day(date(2026, 11, 22))

    _, calls = _sync(_run("good", scenario))
    assert calls.count("token") == 1 and calls.count("page") == 2


def test_day_without_hourly_data_is_no_data_error():
    async def scenario(client, state):
        state["empty"] = True
        with pytest.raises(api.ForsyningOnlineNoDataError):
            await client.async_get_day(date(2026, 11, 22))

    _sync(_run("good", scenario))


def test_structure_of_the_latest_answers_is_kept_without_values():
    async def scenario(client, state):
        await client.async_get_day(date(2026, 11, 22))
        return client.structure

    structure, _ = _sync(_run("good", scenario))
    assert structure["locations"] == 1
    hour = structure["hour"]
    assert hour["http_status"] == 200
    assert hour["result"] == "ok: 1 hours"
    assert hour["charts"][0]["name_kind"] == "hour"
    assert "fetched_at" in hour
    assert "0.026" not in str(structure)
    assert "L1" not in str(structure) and "R1" not in str(structure)


def test_structure_records_an_answer_without_hourly_data():
    async def scenario(client, state):
        state["empty"] = True
        with pytest.raises(api.ForsyningOnlineNoDataError):
            await client.async_get_day(date(2026, 11, 22))
        return client.structure

    structure, _ = _sync(_run("good", scenario))
    assert structure["hour"]["result"].startswith("no data")
    assert structure["hour"]["charts"] == []


def test_explore_describes_every_view_scope_and_survives_a_refused_one():
    async def scenario(client, state):
        state["explore"] = True
        state["refuse_scope"] = "month"
        return await client.async_explore(date(2026, 11, 22))

    result, calls = _sync(_run("good", scenario))
    assert set(result) == {"hour", "day", "month", "year"}
    assert result["hour"]["structure"]["charts"][0]["name_kind"] == "hour"
    assert "error" in result["month"]
    assert calls.count("page") == 4
    assert "0.026" not in str(result)


def test_explore_does_not_touch_the_diagnostics_structure():
    async def scenario(client, state):
        state["explore"] = True
        await client.async_get_day(date(2026, 11, 22))
        before = dict(client.structure["hour"])
        await client.async_explore(date(2026, 11, 22))
        return before, client.structure["hour"]

    (before, after), _ = _sync(_run("good", scenario))
    assert before == after


def test_month_days_come_from_the_day_view():
    async def scenario(client, state):
        state["day_chart"] = True
        return await client.async_get_month_days(date(2026, 11, 22))

    days, _ = _sync(_run("good", scenario))
    assert days == {1: pytest.approx(0.3), 2: pytest.approx(0.313)}


def test_month_days_without_a_day_chart_is_no_data():
    async def scenario(client, state):
        state["explore"] = True  # the fake answers with the hour chart
        with pytest.raises(api.ForsyningOnlineNoDataError):
            await client.async_get_month_days(date(2026, 11, 22))

    _sync(_run("good", scenario))


# -- a locked record at login is not a wrong password --------------------------

LOCKED = "The operation could not complete because a record was locked by another user. Please retry the activity."


def _client_answering(monkeypatch, answers):
    monkeypatch.setattr(api, "_LOGIN_RETRY_DELAY", 0)
    client = api.ForsyningOnlineClient(None, "u", "p")
    seen = []

    async def request(method, path, **kwargs):
        if path == "/auth/token":
            seen.append(path)
            return answers[min(len(seen), len(answers)) - 1]
        return 200, "[]"

    async def select_location():
        return None

    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(client, "_select_location", select_location)
    return client, seen


def test_a_locked_record_at_login_is_retried_and_succeeds(monkeypatch):
    client, seen = _client_answering(
        monkeypatch, [(400, LOCKED), (200, '{"token": "t"}')]
    )
    _sync(client.async_login())
    assert len(seen) == 2


def test_a_login_that_stays_locked_is_not_an_auth_error(monkeypatch):
    client, seen = _client_answering(monkeypatch, [(400, LOCKED)])
    with pytest.raises(api.ForsyningOnlineError) as err:
        _sync(client.async_login())
    assert not isinstance(err.value, api.ForsyningOnlineAuthError)
    assert len(seen) == 3


def test_a_plain_400_at_login_is_still_a_rejected_login(monkeypatch):
    client, seen = _client_answering(monkeypatch, [(400, "Invalid credentials")])
    with pytest.raises(api.ForsyningOnlineAuthError):
        _sync(client.async_login())
    assert len(seen) == 1
