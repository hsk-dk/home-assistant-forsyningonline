"""Parse the hourly consumption out of a Forsyning Online page response.

The portal answers with a server-driven UI description. The hourly values are
in a chart element (``elementType`` 6) whose ``data`` is a list of
``{"name": "HH:MM", "value": 0.002}`` items. Some suppliers name the
hour ``"HH:MM - HH:MM"``. This module is deliberately free of Home Assistant
imports so it can be tested on its own.
"""

from __future__ import annotations

import json
import re
from typing import Any

# Some suppliers label the hour "13:00", others "13:00 - 14:00". The first time is
# the hour the value belongs to; the second only has to be a time of day.
_HOUR_RE = re.compile(
    r"^(\d{1,2}):(\d{2})(?:\s*-\s*(?:(?:[01]?\d|2[0-3]):[0-5]\d|24:00))?$"
)

# Before the remote-reading meter went live the portal shows one large value at
# 00:00 on every day (the consumption between two manual readings, 137 m3 and
# 18 m3 in the author's data) instead of hourly values. A household cannot use
# this much water in one hour, so such a value at 00:00 is not a measurement.
PLACEHOLDER_HOUR_M3 = 10.0
# The portal also fills a stretch without readings with a per-day estimate at
# 00:00 and nothing else (3.273 m3 on twelve days in a row in the author's
# data). That is too small for the limit above, so it is recognised by its
# shape instead: a value over this at 00:00 while all other hours together are
# at most a tenth of it.
PLACEHOLDER_DAY_M3 = 2.0
PLACEHOLDER_REST_SHARE = 0.1


class ParseError(Exception):
    """The response did not contain hourly data in the expected shape."""


def _to_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip().replace("\xa0", "").replace(" ", "")
        if not text:
            return None
        # Danish formatting: "1.234,567" or "0,026"
        if "," in text:
            text = text.replace(".", "").replace(",", ".")
        try:
            return float(text)
        except ValueError:
            return None
    return None


def _iter_chart_data(node: Any):
    """Yield every ``data`` list found on a chart element, at any depth."""
    if isinstance(node, dict):
        data = node.get("data")
        if node.get("elementType") == 6 and isinstance(data, list):
            yield data
        for child in node.values():
            yield from _iter_chart_data(child)
    elif isinstance(node, list):
        for child in node:
            yield from _iter_chart_data(child)


def parse_hourly_series(
    payload: str | dict | list, *, drop_placeholder: bool = True
) -> list[tuple[int, float]]:
    """Return ``[(hour, cubic_metres), ...]`` in the order the portal gave them.

    The order matters on the day clocks go back: the repeated hour appears
    twice and the second one is the hour after the change.

    ``drop_placeholder`` removes the manual-reading total the portal puts at
    00:00 on days before the remote meter. Leave it on for old days only: on a
    recent day a large value at 00:00 is real usage (a leak) and must be kept.

    Raises ParseError when no hourly chart is present.
    """
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError as err:
            raise ParseError(f"Response is not JSON: {err}") from err

    for data in _iter_chart_data(payload):
        series: list[tuple[int, float]] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            match = _HOUR_RE.match(str(item.get("name", "")).strip())
            value = _to_float(item.get("value"))
            if match is None or value is None:
                continue
            hour = int(match.group(1))
            if 0 <= hour <= 23:
                series.append((hour, value))
        if series:
            return _drop_placeholder(series) if drop_placeholder else series

    raise ParseError("No hourly chart data found in response")


def _placeholder_index(series: list[tuple[int, float]]) -> int | None:
    """Index of the manual-reading / estimate value at 00:00, if there is one."""
    for index, (hour, value) in enumerate(series):
        if hour != 0:
            continue
        if value > PLACEHOLDER_HOUR_M3:
            return index
        if value > PLACEHOLDER_DAY_M3:
            rest = sum(v for i, (_, v) in enumerate(series) if i != index)
            if rest <= PLACEHOLDER_REST_SHARE * value:
                return index
        return None
    return None


def _drop_placeholder(series: list[tuple[int, float]]) -> list[tuple[int, float]]:
    """Remove a manual-reading placeholder at 00:00; reject a day that is only that."""
    index = _placeholder_index(series)
    if index is None:
        return series
    cleaned = [item for i, item in enumerate(series) if i != index]
    if not any(value for _, value in cleaned):
        raise ParseError("Day holds a manual-reading total, not hourly values")
    return cleaned


def parse_hourly(
    payload: str | dict | list, *, drop_placeholder: bool = True
) -> dict[int, float]:
    """Return ``{hour: cubic_metres}`` for the day in the response.

    Raises ParseError when no hourly chart is present.
    """
    return dict(parse_hourly_series(payload, drop_placeholder=drop_placeholder))


_YEAR_RE = re.compile(r"^(\d{4})$")


_DAY_RE = re.compile(r"^(\d{1,2})$")


def parse_daily(payload: str | dict | list) -> dict[int, float]:
    """Return ``{day_of_month: cubic_metres}`` from the portal's day view.

    Raises ParseError when no daily chart is present.
    """
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError as err:
            raise ParseError(f"Response is not JSON: {err}") from err

    for data in _iter_chart_data(payload):
        days: dict[int, float] = {}
        for item in data:
            if not isinstance(item, dict):
                continue
            match = _DAY_RE.match(str(item.get("name", "")).strip())
            value = _to_float(item.get("value"))
            if match is not None and value is not None and 1 <= int(match.group(1)) <= 31:
                days[int(match.group(1))] = value
        if days:
            return days

    raise ParseError("No daily chart data found in response")


def parse_yearly(payload: str | dict | list) -> dict[int, float]:
    """Return ``{year: cubic_metres}`` from the portal's yearly chart.

    Raises ParseError when no yearly chart is present.
    """
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError as err:
            raise ParseError(f"Response is not JSON: {err}") from err

    for data in _iter_chart_data(payload):
        years: dict[int, float] = {}
        for item in data:
            if not isinstance(item, dict):
                continue
            match = _YEAR_RE.match(str(item.get("name", "")).strip())
            value = _to_float(item.get("value"))
            if match is not None and value is not None:
                years[int(match.group(1))] = value
        if years:
            return years

    raise ParseError("No yearly chart data found in response")


# -- structure description for diagnostics --------------------------------
#
# The portal's format is undocumented and can change without notice. These
# helpers describe the *shape* of a response (keys, types, list lengths,
# element types) and never copy a value, so a diagnostics download can be
# shared without exposing anything about the customer.

_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,40}$")
# Enumerations the portal uses to say what an element is; plain numbers.
_ENUM_KEYS = ("elementType", "chartType")
_MAX_DEPTH = 12
_MAX_KEYS = 40
_MAX_ITEMS = 12


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "list"
    return type(value).__name__


def _shape(value: Any, depth: int) -> Any:
    if isinstance(value, dict):
        if depth >= _MAX_DEPTH:
            return {"type": "object", "truncated": True}
        keys: dict[str, Any] = {}
        for index, (key, child) in enumerate(value.items()):
            if index >= _MAX_KEYS:
                keys["..."] = f"{len(value) - _MAX_KEYS} more keys"
                break
            # Odd keys (an id used as a key, say) could identify someone.
            name = key if isinstance(key, str) and _KEY_RE.match(key) else "<key>"
            keys[name] = _shape(child, depth + 1)
        shape: dict[str, Any] = {"type": "object", "keys": keys}
        for enum_key in _ENUM_KEYS:
            number = value.get(enum_key)
            if isinstance(number, int) and not isinstance(number, bool):
                shape[enum_key] = number
        return shape
    if isinstance(value, list):
        if depth >= _MAX_DEPTH:
            return {"type": "list", "length": len(value), "truncated": True}
        groups: list[dict[str, Any]] = []
        for item in value[:_MAX_ITEMS]:
            item_shape = _shape(item, depth + 1)
            if groups and groups[-1]["shape"] == item_shape:
                groups[-1]["count"] += 1
            else:
                groups.append({"shape": item_shape, "count": 1})
        result: dict[str, Any] = {"type": "list", "length": len(value), "items": groups}
        if len(value) > _MAX_ITEMS:
            # Same-shaped tails (a 24-hour chart) are folded into the last group.
            tail = _shape(value[-1], depth + 1)
            if groups and groups[-1]["shape"] == tail:
                groups[-1]["count"] += len(value) - _MAX_ITEMS
            else:
                result["more_items_not_shown"] = len(value) - _MAX_ITEMS
        return result
    return _type_name(value)


def _count_element_types(node: Any, counts: dict[str, int]) -> None:
    if isinstance(node, dict):
        element_type = node.get("elementType")
        if isinstance(element_type, int) and not isinstance(element_type, bool):
            counts[str(element_type)] = counts.get(str(element_type), 0) + 1
        for child in node.values():
            _count_element_types(child, counts)
    elif isinstance(node, list):
        for child in node:
            _count_element_types(child, counts)


def _name_kind(data: list) -> str:
    kinds: set[str] = set()
    for item in data:
        name = str(item.get("name", "")).strip() if isinstance(item, dict) else ""
        if _HOUR_RE.match(name):
            kinds.add("hour")
        elif _YEAR_RE.match(name):
            kinds.add("year")
        else:
            kinds.add("other")
    if not kinds:
        return "empty"
    return kinds.pop() if len(kinds) == 1 else "mixed"


def describe_structure(payload: str | dict | list) -> dict[str, Any]:
    """Describe the shape of a response without any of its values. Never raises."""
    try:
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                return {"json": False, "length": len(payload)}
        element_types: dict[str, int] = {}
        _count_element_types(payload, element_types)
        charts = [
            {
                "items": len(data),
                "name_kind": _name_kind(data),
                "value_types": sorted(
                    {
                        _type_name(item.get("value"))
                        for item in data
                        if isinstance(item, dict)
                    }
                ),
            }
            for data in _iter_chart_data(payload)
        ]
        return {
            "json": True,
            "element_types": dict(sorted(element_types.items())),
            "charts": charts,
            "shape": _shape(payload, 0),
        }
    except Exception as err:  # diagnostics must never break an update
        return {"error": type(err).__name__}


# -- texts for exploring the portal ---------------------------------------
#
# Used only by the explore_portal action, which the user starts and reads
# themselves. Unlike the diagnostics structure this keeps the portal's texts
# (labels, headers, the options of the filter), so ids and long numbers are
# masked and the user is told to read the result before sharing it.

_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_LONG_NUMBER_RE = re.compile(r"\d{6,}")
_EMAIL_RE = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")
_MAX_TEXTS = 200
_MAX_TEXT_LENGTH = 80


def _mask(text: str) -> str:
    text = _UUID_RE.sub("<id>", text)
    text = _EMAIL_RE.sub("<email>", text)
    text = _LONG_NUMBER_RE.sub("<number>", text)
    return text if len(text) <= _MAX_TEXT_LENGTH else text[:_MAX_TEXT_LENGTH] + "..."


def collect_texts(payload: str | dict | list) -> list[dict[str, str]]:
    """Return ``[{"path": ..., "text": ...}]`` for the portal's own texts.

    Chart data (the measured values) is skipped, ids and long numbers are
    masked, and the list is deduplicated and bounded. Never raises.
    """
    try:
        if isinstance(payload, str):
            payload = json.loads(payload)
    except ValueError:
        return []

    found: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def walk(node: Any, path: str, depth: int) -> None:
        if len(found) >= _MAX_TEXTS or depth > _MAX_DEPTH:
            return
        if isinstance(node, dict):
            is_chart = node.get("elementType") == 6
            for key, child in node.items():
                if is_chart and key == "data":
                    continue
                name = key if isinstance(key, str) and _KEY_RE.match(key) else "<key>"
                walk(child, f"{path}.{name}" if path else name, depth + 1)
        elif isinstance(node, list):
            for child in node:
                walk(child, f"{path}[]", depth + 1)
        elif isinstance(node, str) and node.strip():
            entry = (path, _mask(node.strip()))
            if entry not in seen:
                seen.add(entry)
                found.append({"path": entry[0], "text": entry[1]})

    try:
        walk(payload, "", 0)
    except Exception:  # exploring must never break anything
        return found
    return found
