"""Tests for the response parser (no Home Assistant needed)."""

import importlib.util
import json
from pathlib import Path

import pytest

_PATH = (
    Path(__file__).parent.parent
    / "custom_components"
    / "forsyningonline"
    / "parser.py"
)
_spec = importlib.util.spec_from_file_location("fo_parser", _PATH)
parser = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(parser)

# Same shape as the portal's real answer for view scope "hour": a page with
# a filter section and a section holding a chart element (elementType 6).
HOURS = [0.002, 0.009, 0, 0.001, 0, 0.002, 0, 0.006, 0, 0.002, 0.001, 0,
         0.026, 0, 0.007, 0.002, 0, 0, 0, 0, 0, 0, 0, 0]


def _response(values=HOURS):
    return json.dumps(
        {
            "elementType": 9,
            "title": "Vandforbrug",
            "sections": [
                {"elementType": 8, "header": "Afgrænsning af visning", "content": []},
                {
                    "elementType": 8,
                    "header": "Forbrug for perioden: 22.11.26",
                    "content": [
                        {
                            "elementType": 6,
                            "chartType": 3,
                            "data": [
                                {"name": f"{h:02d}:00", "value": v}
                                for h, v in enumerate(values)
                            ],
                        }
                    ],
                },
            ],
        }
    )


def test_parses_24_hours():
    hours = parser.parse_hourly(_response())
    assert len(hours) == 24
    assert hours[12] == pytest.approx(0.026)
    assert sum(hours.values()) == pytest.approx(sum(HOURS))


def test_danish_decimal_strings():
    payload = {
        "elementType": 6,
        "data": [
            {"name": "12:00", "value": "0,026"},
            {"name": "13:00", "value": "1.234,5"},
        ],
    }
    hours = parser.parse_hourly(payload)
    assert hours == {12: pytest.approx(0.026), 13: pytest.approx(1234.5)}


def test_partial_day_is_fine():
    hours = parser.parse_hourly(_response(HOURS[:6]))
    assert sorted(hours) == [0, 1, 2, 3, 4, 5]


def test_ignores_non_hour_labels_and_other_charts():
    # A year/month/day chart must not be mistaken for hourly data.
    payload = {
        "sections": [
            {"elementType": 6, "data": [{"name": "Jan", "value": 3}]},
            {"elementType": 6, "data": [{"name": "05:00", "value": 0.5}]},
        ]
    }
    assert parser.parse_hourly(payload) == {5: 0.5}


def test_not_json():
    with pytest.raises(parser.ParseError):
        parser.parse_hourly("<html>nope</html>")


def test_no_chart():
    with pytest.raises(parser.ParseError):
        parser.parse_hourly({"elementType": 9, "sections": []})


def test_series_keeps_order_and_repeated_hours():
    """The day clocks go back, the portal may list 02:00 twice."""
    payload = {
        "elementType": 6,
        "data": [
            {"name": "01:00", "value": 1},
            {"name": "02:00", "value": 2},
            {"name": "02:00", "value": 3},
            {"name": "03:00", "value": 4},
        ],
    }
    assert parser.parse_hourly_series(payload) == [(1, 1.0), (2, 2.0), (2, 3.0), (3, 4.0)]


def _range_label(hour):
    return f"{hour:02d}:00 - {(hour + 1) % 24:02d}:00"


def test_range_labels_give_the_same_hours_as_single_times():
    payload = json.loads(_response())
    data = payload["sections"][1]["content"][0]["data"]
    for hour, item in enumerate(data):
        item["name"] = _range_label(hour)
    assert data[0]["name"] == "00:00 - 01:00"
    assert data[23]["name"] == "23:00 - 00:00"
    data[23]["value"] = 0.004

    expected = [*HOURS[:23], 0.004]
    assert parser.parse_hourly_series(payload) == list(enumerate(expected))
    chart = parser.describe_structure(payload)["charts"][0]
    assert chart["name_kind"] == "hour"


def test_range_labels_keep_the_order_and_the_repeated_hour():
    """The day clocks go back, the portal may list 02:00 twice."""
    hours = [1, 2, 2, 3]
    data = [{"name": _range_label(h), "value": i} for i, h in enumerate(hours)]
    series = parser.parse_hourly_series({"elementType": 6, "data": data})
    assert series == [(1, 0.0), (2, 1.0), (2, 2.0), (3, 3.0)]


@pytest.mark.parametrize(
    ("label", "hour"),
    [
        ("23:00 - 24:00", 23),
        ("01:00 - 03:00", 1),  # one hour, on the day clocks go forward
    ],
)
def test_range_labels_with_a_less_common_end(label, hour):
    payload = {"elementType": 6, "data": [{"name": label, "value": 1}]}
    assert parser.parse_hourly(payload) == {hour: 1.0}


@pytest.mark.parametrize(
    "label",
    ["00:00 -", "- 01:00", "00 - 01", "00:00 - 01:00 - 02:00", "24:00 - 01:00",
     "00:00 - 99:99", "00:00 - 25:00", "00:00 - 24:01", "00:00 - 01:60"],
)
def test_malformed_range_labels_are_not_hours(label):
    with pytest.raises(parser.ParseError):
        parser.parse_hourly({"elementType": 6, "data": [{"name": label, "value": 1}]})


def test_chart_without_hours_is_a_parse_error():
    with pytest.raises(parser.ParseError):
        parser.parse_hourly({"elementType": 6, "data": []})


def test_parse_yearly():
    payload = {"a": [{"elementType": 6, "data": [
        {"name": "2025", "value": 126.935}, {"name": "2026", "value": "112,116"}]}]}
    assert parser.parse_yearly(payload) == {2025: 126.935, 2026: 112.116}


def _day(values):
    return {"elementType": 6, "data": [
        {"name": f"{h:02d}:00", "value": v} for h, v in enumerate(values)]}


def test_manual_reading_placeholder_day_is_rejected():
    # Before the remote meter: one big value at 00:00, zeros elsewhere.
    with pytest.raises(parser.ParseError):
        parser.parse_hourly_series(_day([137.129] + [0] * 23))


def test_placeholder_is_dropped_but_real_hours_survive():
    # The first day with real data still carries the placeholder at 00:00.
    series = parser.parse_hourly_series(_day([18.129, 0.01, 0.02] + [0] * 21))
    assert (0, 18.129) not in series
    assert (1, 0.01) in series


def test_per_day_estimate_at_midnight_is_a_placeholder_day():
    # 3.273 m3 at 00:00 and nothing else, day after day (September 2025).
    with pytest.raises(parser.ParseError):
        parser.parse_hourly_series(_day([3.273] + [0] * 23))


def test_estimate_at_midnight_is_dropped_but_a_little_real_use_survives():
    series = parser.parse_hourly_series(_day([6.546, 0.02, 0.021] + [0] * 21))
    assert (0, 6.546) not in series
    assert (1, 0.02) in series


def test_a_moderate_value_at_midnight_with_normal_use_after_it_is_kept():
    # A timer or a leak at midnight on a normal day: real usage.
    series = parser.parse_hourly_series(_day([3.0, 0.1, 0.2, 0.1] + [0] * 20))
    assert (0, 3.0) in series


def test_a_small_value_at_midnight_is_never_a_placeholder():
    series = parser.parse_hourly_series(_day([1.5] + [0] * 23))
    assert (0, 1.5) in series


def test_the_estimate_is_kept_on_a_recent_day():
    series = parser.parse_hourly_series(_day([3.273] + [0] * 23), drop_placeholder=False)
    assert (0, 3.273) in series


def test_a_large_value_in_another_hour_is_kept():
    # A real leak must not be hidden.
    series = parser.parse_hourly_series(_day([0] * 5 + [12.0] + [0] * 18))
    assert (5, 12.0) in series


def test_placeholder_is_kept_when_dropping_is_off():
    # Recent days are live data: a big value at 00:00 is real usage.
    series = parser.parse_hourly_series(
        _day([12.0, 0.01] + [0] * 22), drop_placeholder=False
    )
    assert (0, 12.0) in series


def test_a_lone_big_value_on_a_recent_day_is_kept():
    series = parser.parse_hourly_series(_day([137.129] + [0] * 23), drop_placeholder=False)
    assert (0, 137.129) in series


# -- structure description ---------------------------------------------------


def test_structure_describes_the_shape_of_an_hourly_response():
    result = parser.describe_structure(_response())
    assert result["json"] is True
    assert result["element_types"] == {"6": 1, "8": 2, "9": 1}
    assert result["charts"] == [
        {"items": 24, "name_kind": "hour", "value_types": ["float", "int"]}
    ]
    top = result["shape"]
    assert top["elementType"] == 9
    assert set(top["keys"]) == {"elementType", "title", "sections"}
    sections = top["keys"]["sections"]
    assert sections["length"] == 2
    chart = sections["items"][1]["shape"]["keys"]["content"]["items"][0]["shape"]
    assert chart["elementType"] == 6 and chart["chartType"] == 3
    # A 24-item chart is folded into one group, not listed hour by hour.
    assert chart["keys"]["data"]["length"] == 24
    assert sum(g["count"] for g in chart["keys"]["data"]["items"]) == 24


def test_structure_describes_a_yearly_chart():
    payload = {
        "elementType": 6,
        "data": [{"name": "2025", "value": 1.5}, {"name": "2026", "value": 2.5}],
    }
    assert parser.describe_structure(payload)["charts"] == [
        {"items": 2, "name_kind": "year", "value_types": ["float"]}
    ]


def test_structure_never_contains_a_value():
    payload = {
        "elementType": 9,
        "title": "Vandforbrug for Hans Hansen, Vejen 1",
        "address": "Vejen 1, 8000 Aarhus",
        "12345678-aaaa-bbbb": "secret-guid-key",
        "sections": [{"elementType": 8, "header": "Forbrug 22.11.26", "content": []}],
    }
    text = json.dumps(parser.describe_structure(payload))
    for leak in ("Hans", "Hansen", "Vejen", "Aarhus", "12345678", "secret", "22.11.26"):
        assert leak not in text
    assert "<key>" in text


def test_structure_of_something_that_is_not_json_is_only_a_length():
    assert parser.describe_structure("<html>oops, Hans</html>") == {
        "json": False,
        "length": 23,
    }


def test_structure_is_bounded_and_never_raises():
    deep = current = {}
    for _ in range(50):
        current["x"] = {}
        current = current["x"]
    assert "truncated" in json.dumps(parser.describe_structure(deep))

    wide = {f"k{i}": i for i in range(500)}
    assert len(parser.describe_structure(wide)["shape"]["keys"]) <= 41

    long = [{"a": i} for i in range(1000)]
    result = parser.describe_structure(long)
    assert result["shape"]["length"] == 1000
    assert len(json.dumps(result)) < 2000

    assert parser.describe_structure(None)["json"] is True
    assert parser.describe_structure(12.5)["json"] is True


def test_texts_keep_the_labels_but_not_the_measurements():
    payload = {
        "elementType": 9,
        "sections": [
            {
                "elementType": 8,
                "header": "Afgrænsning af visning",
                "content": [
                    {"elementType": 5, "label": "Måler", "options": ["Totalt forbrug", "Have"]},
                    {"elementType": 6, "data": [{"name": "12:00", "value": "0,026"}]},
                ],
            }
        ],
    }
    texts = parser.collect_texts(payload)
    flat = {(t["path"], t["text"]) for t in texts}
    assert ("sections[].header", "Afgrænsning af visning") in flat
    assert ("sections[].content[].label", "Måler") in flat
    assert ("sections[].content[].options[]", "Totalt forbrug") in flat
    assert "12:00" not in str(texts) and "0,026" not in str(texts)


def test_texts_mask_ids_numbers_and_emails():
    texts = parser.collect_texts(
        {
            "id": "12345678-1234-1234-1234-123456789abc",
            "meter": "Måler 12345678",
            "mail": "hans@example.com",
            "year": "2026",
        }
    )
    values = {t["path"]: t["text"] for t in texts}
    assert values["id"] == "<id>"
    assert values["meter"] == "Måler <number>"
    assert values["mail"] == "<email>"
    assert values["year"] == "2026"  # short numbers are kept


def test_texts_are_deduplicated_bounded_and_never_raise():
    texts = parser.collect_texts({"items": ["a"] * 50 + [f"t{i}" for i in range(500)]})
    assert len(texts) == 200
    assert len([t for t in texts if t["text"] == "a"]) == 1
    long = parser.collect_texts({"x": "y" * 500})
    assert long[0]["text"].endswith("...") and len(long[0]["text"]) == 83
    assert parser.collect_texts("not json") == []
    assert parser.collect_texts(None) == []


# -- daily view ----------------------------------------------------------------


def test_parse_daily_reads_the_day_chart_with_danish_numbers():
    payload = {
        "elementType": 6,
        "data": [
            {"name": "1", "value": "0,3"},
            {"name": "2", "value": 0.313},
            {"name": "31", "value": 0},
        ],
    }
    assert parser.parse_daily(payload) == {1: 0.3, 2: 0.313, 31: 0.0}


def test_parse_daily_ignores_hour_and_year_charts():
    with pytest.raises(parser.ParseError):
        parser.parse_daily(_response())
    with pytest.raises(parser.ParseError):
        parser.parse_daily(
            {"elementType": 6, "data": [{"name": "2026", "value": 120.3}]}
        )
