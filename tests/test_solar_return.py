"""Solar export (return) parsing on net-metered accounts.

Adapted from upstream's paired solar fixture (sidprax/ha-pseg d71829e,
tests/test_solar_return.py) to this fork's contracts: daily points carry New York
``MM/DD/YYYY`` labels, hourly ``x`` is the New York wall-clock hour start, and the
export leg is carried beside the delivered records, never inside them. Export is
known only for a meter that delivered on that day or hour and reported a usable
export reading for it; everything else stays unknown rather than zero.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

import pytest
import requests_mock

from custom_components.pseg.const import PORTAL_BASE_URL
from custom_components.pseg.pseg_client import PsegClient
from custom_components.pseg.statistics_hourly import (
    NY_TZ,
    expected_hour_starts,
    validate_hourly_days,
)

DASHBOARD = (
    '<html><input name="__RequestVerificationToken" value="tok"/>'
    '<a href="/Account/LogOff">Log out</a><script>var loginUrl="/";</script></html>'
)
DAY = date(2026, 10, 20)
NAME = "Meter #12345 (Residential Service (RS))"
EXPORT_HOURS = range(10, 16)


def _daily(name: str, days: dict[str, object]) -> dict:
    """A daily meter series; keys are MM/DD/YYYY portal labels."""
    return {
        "name": name,
        "type": "column",
        "data": [
            {
                "x": int(datetime.strptime(label, "%m/%d/%Y").replace(tzinfo=UTC).timestamp() * 1000),
                "y": y,
                "hs": {"start": label, "end": label},
            }
            for label, y in days.items()
        ],
    }


def _hour(day: date, hour: int, y: object) -> dict:
    """One hourly point: x is NY wall clock as UTC ms, labels are aware [x, x+1h)."""
    start = datetime(day.year, day.month, day.day, hour, tzinfo=NY_TZ).astimezone(UTC)
    wall_ms = int(datetime(day.year, day.month, day.day, hour, tzinfo=UTC).timestamp() * 1000)
    return {
        "x": wall_ms,
        "y": y,
        "hs": {"start": start.isoformat(), "end": (start + timedelta(hours=1)).isoformat()},
    }


def _hourly(name: str, values: dict[int, object], day: date = DAY) -> dict:
    return {"name": name, "data": [_hour(day, hour, y) for hour, y in values.items()]}


def _delivered_hours(day: date = DAY) -> dict[int, object]:
    return dict.fromkeys(range(24), 0.5)


def _export_hours() -> dict[int, object]:
    return {hour: (-1.0 if hour in EXPORT_HOURS else 0.0) for hour in range(24)}


def _payload(*series: dict) -> dict:
    return {
        "Data": {
            "series": [
                {"visible": False, "data": [[1792454400000, 1.0]]},
                *series,
                {"name": "Temperature", "data": [{"x": 1792454400000, "y": 65, "tr": "65°F"}]},
            ]
        }
    }


def _solar_daily(export_first: bool = False) -> dict:
    delivered = _daily(NAME, {"10/20/2026": 12.0})
    export = _daily(NAME, {"10/20/2026": -6.0})
    return _payload(*([export, delivered] if export_first else [delivered, export]))


def _solar_hourly(export_first: bool = False) -> dict:
    delivered = _hourly(NAME, _delivered_hours())
    export = _hourly(NAME, _export_hours())
    return _payload(*([export, delivered] if export_first else [delivered, export]))


def _poll(daily: dict, hourly: dict | int, *, expected: set[str] | None = None):
    """Run one real fetch_energy_data against a fake NJ portal; returns (result, mocker)."""
    client = PsegClient(portal_cookies="MM_SID=x", price_per_kwh=0.2)
    if expected is not None:
        client.set_expected_meter_ids(expected)
    with requests_mock.Mocker(session=client.session) as mocker:
        mocker.get(f"{PORTAL_BASE_URL}/Dashboard", text=DASHBOARD)
        mocker.get(
            f"{PORTAL_BASE_URL}/Dashboard/SetServiceType",
            status_code=302,
            headers={"Location": f"{PORTAL_BASE_URL}/Dashboard"},
        )
        mocker.post(f"{PORTAL_BASE_URL}/Dashboard/Chart", text="ok")
        second = {"status_code": hourly} if isinstance(hourly, int) else {"json": hourly}
        mocker.get(f"{PORTAL_BASE_URL}/Dashboard/ChartData", [{"json": daily}, second])
        result = client.fetch_energy_data()
    return result, mocker


def _requests(mocker, method: str, path: str) -> int:
    return sum(
        1
        for request in mocker.request_history
        if request.method == method and request.path.lower() == path.lower()
    )


@pytest.mark.parametrize("export_first", [False, True])
def test_paired_poll_carries_exact_export_beside_unchanged_delivered(export_first: bool) -> None:
    result, mocker = _poll(_solar_daily(export_first), _solar_hourly(export_first))

    assert result["identity_confirmed"] is True
    assert result["history_14d"] == [
        {"date": "2026-10-20", "kwh": 12.0, "cost": 2.4, "return_kwh": 6.0}
    ]
    assert [list(r.contributing_meter_ids) for r in result["history_14d"]] == [["12345"]]
    assert (result["latest_kwh"], result["latest_cost"]) == (12.0, 2.4)
    assert [r["kwh"] for r in result["hourly_records"]] == [0.5] * 24
    assert result["hourly_invalid_points"] == 0
    assert result["statistics_granularity"] == "hourly"

    export = result["return_hourly_records"]
    assert [r["start"] for r in export] == expected_hour_starts(DAY)
    assert [r["kwh"] for r in export] == [1.0 if h in EXPORT_HOURS else 0.0 for h in range(24)]
    assert {(r["label_ok"], r["interval_ok"], r["interval_reason"]) for r in export} == {
        (True, True, None)
    }
    assert {tuple(r.contributing_meter_ids) for r in export} == {("12345",)}
    assert result["return_hourly_granularity"] == "hourly"
    # Positive control: the paired export day passes the shared promotion rules.
    check = validate_hourly_days(export, {DAY: 6.0}, datetime.now(UTC), days=[DAY])[DAY]
    assert (check.complete, check.total_kwh) == (True, 6.0)

    # Export rides the two existing chart reads; no extra chart request.
    assert _requests(mocker, "POST", "/Dashboard/Chart") == 2
    assert _requests(mocker, "GET", "/Dashboard/ChartData") == 2


def test_non_solar_poll_payload_is_unchanged() -> None:
    solar, _ = _poll(_solar_daily(), _solar_hourly())
    plain, _ = _poll(
        _payload(_daily(NAME, {"10/20/2026": 12.0})), _payload(_hourly(NAME, _delivered_hours()))
    )

    assert "return_kwh" not in plain["history_14d"][0]
    assert set(plain) == set(solar) - {"return_hourly_records", "return_hourly_granularity"}
    for key in ("latest_kwh", "latest_cost", "meter_ids", "statistics_granularity"):
        assert plain[key] == solar[key]
    assert [r["kwh"] for r in plain["hourly_records"]] == [r["kwh"] for r in solar["hourly_records"]]


@pytest.mark.parametrize(
    "sibling",
    [
        pytest.param(_daily(f"{NAME} - Previous Year", {"10/20/2026": -2.0}), id="other_name"),
        pytest.param(_daily(NAME, {"10/20/2026": 0.0}), id="all_zero"),
        pytest.param(_daily(NAME, {"10/20/2026": -1.0, "10/21/2026": 2.0}), id="mixed_signs"),
        pytest.param(
            _daily(NAME, {"10/20/2026": float("nan"), "10/21/2026": "bad", "10/22/2026": True}),
            id="unusable",
        ),
    ],
)
def test_sibling_without_export_evidence_leaves_export_unknown(sibling: dict) -> None:
    parsed = PsegClient(price_per_kwh=0.2)._parse_chart_data(
        _payload(_daily(NAME, {"10/20/2026": 4.0}), sibling)
    )
    assert parsed["history_14d"][0] == {"date": "2026-10-20", "kwh": 4.0, "cost": 0.8}


def test_two_signed_siblings_are_ambiguous() -> None:
    parsed = PsegClient(price_per_kwh=0.2)._parse_chart_data(
        _payload(
            _daily(NAME, {"10/20/2026": 4.0}),
            _daily(NAME, {"10/20/2026": -1.0}),
            _daily(NAME, {"10/20/2026": -2.0}),
        )
    )
    assert parsed["history_14d"] == [{"date": "2026-10-20", "kwh": 4.0, "cost": 0.8}]


def test_explicit_zero_export_is_known_and_missing_day_is_unknown() -> None:
    parsed = PsegClient(price_per_kwh=0.2)._parse_chart_data(
        _payload(
            _daily(NAME, {"10/19/2026": 3.0, "10/20/2026": 4.0, "10/21/2026": 5.0}),
            _daily(NAME, {"10/19/2026": -2.0, "10/20/2026": 0.0}),
        )
    )
    assert parsed["history_14d"] == [
        {"date": "2026-10-19", "kwh": 3.0, "cost": 0.6, "return_kwh": 2.0},
        {"date": "2026-10-20", "kwh": 4.0, "cost": 0.8, "return_kwh": 0.0},
        {"date": "2026-10-21", "kwh": 5.0, "cost": 1.0},
    ]


def test_malformed_export_points_stay_out_of_delivered_and_export() -> None:
    delivered = _daily(NAME, {"10/19/2026": 3.0, "10/20/2026": 4.0, "10/21/2026": 5.0})
    export = _daily(NAME, {"10/21/2026": "bad", "10/22/2026": -9.0})
    export["data"] += [
        {"x": 1, "y": -1.0, "hs": {"start": "13/45/2026"}},
        {"x": 2, "y": -1.0, "hs": {"start": "10/20/2026"}},
        {"x": 3, "y": -2.0, "hs": {"start": "10/20/2026"}},
        {"x": 4, "y": -7.0, "hs": {"start": "10/19/2026"}},
        {"x": 5, "y": -7.0, "hs": {"start": "10/19/2026"}},
    ]
    client = PsegClient(price_per_kwh=0.2)
    parsed = client._parse_chart_data(_payload(delivered, export))
    alone = client._parse_chart_data(_payload(delivered))

    assert parsed["history_14d"] == [
        {"date": "2026-10-19", "kwh": 3.0, "cost": 0.6, "return_kwh": 7.0},
        {"date": "2026-10-20", "kwh": 4.0, "cost": 0.8},
        {"date": "2026-10-21", "kwh": 5.0, "cost": 1.0},
    ]
    for key in ("contributing_meter_ids", "meter_ids", "latest_kwh", "latest_cost"):
        assert parsed[key] == alone[key]


def test_every_delivering_meter_needs_its_own_export_leg() -> None:
    """A swap day sums export once per meter; a missing leg withholds the account total."""
    paired = PsegClient(price_per_kwh=0.2)._parse_chart_data(
        _payload(
            _daily("Meter #111 (RS)", {"10/19/2026": 3.0, "10/20/2026": 4.0}),
            _daily("Meter #111 (RS)", {"10/19/2026": -1.0, "10/20/2026": -2.0}),
            _daily("Meter #222 (RS)", {"10/20/2026": 6.0, "10/21/2026": 8.0}),
            _daily("Meter #222 (RS)", {"10/21/2026": -3.0}),
        )
    )
    to_plain = PsegClient(price_per_kwh=0.2)._parse_chart_data(
        _payload(
            _daily("Meter #111 (RS)", {"10/19/2026": 3.0, "10/20/2026": 4.0}),
            _daily("Meter #111 (RS)", {"10/19/2026": -1.0, "10/20/2026": -2.0}),
            _daily("Meter #222 (RS)", {"10/20/2026": 6.0, "10/21/2026": 8.0}),
        )
    )

    assert [r.get("return_kwh") for r in paired["history_14d"]] == [1.0, None, 3.0]
    assert [r.get("return_kwh") for r in to_plain["history_14d"]] == [1.0, None, None]
    assert [r["kwh"] for r in paired["history_14d"]] == [3.0, 10.0, 8.0]
    assert paired["contributing_meter_ids"] == ["111", "222"]


def test_export_never_rescues_an_untrusted_daily_read() -> None:
    """A known meter with only invalid delivered readings publishes no export at all."""
    daily = _payload(
        _daily("Meter #111 (RS)", {"10/20/2026": "bad"}),
        _daily("Meter #111 (RS)", {"10/20/2026": -2.0}),
        _daily("Meter #999 (RS)", {"10/20/2026": 5.0}),
        _daily("Meter #999 (RS)", {"10/20/2026": -1.0}),
    )
    hourly = _payload(
        _hourly("Meter #111 (RS)", _delivered_hours()),
        _hourly("Meter #111 (RS)", _export_hours()),
    )
    result, _ = _poll(daily, hourly, expected={"111"})

    assert result["identity_confirmed"] is False
    assert result["history_14d"] == []
    assert result["daily_records"] == []
    assert result["return_hourly_records"] == []


def test_hourly_export_needs_trusted_daily_export_from_the_same_meters() -> None:
    conflicting = _daily(NAME, {"10/20/2026": -6.0})
    conflicting["data"].append({"x": 9, "y": -5.0, "hs": {"start": "10/20/2026"}})
    result, _ = _poll(
        _payload(_daily(NAME, {"10/20/2026": 12.0}), conflicting), _solar_hourly()
    )

    assert "return_kwh" not in result["history_14d"][0]
    assert result["return_hourly_records"] == []
    assert len(result["hourly_records"]) == 24


def test_hourly_swap_day_pairs_each_hour_with_its_delivering_meter() -> None:
    first, second = "Meter #111 (RS)", "Meter #222 (RS)"
    daily = _payload(
        _daily(first, {"10/20/2026": 6.0}),
        _daily(first, {"10/20/2026": -1.0}),
        _daily(second, {"10/20/2026": 6.0}),
        _daily(second, {"10/20/2026": -2.0}),
    )
    hourly = _payload(
        _hourly(first, {h: 0.5 for h in range(12)}),
        _hourly(first, {h: (-0.5 if h in (10, 11) else 0.0) for h in range(12)}),
        _hourly(second, {h: 0.5 for h in range(12, 24)}),
        # Hour 23 has no export point from meter 222: that hour is unknown.
        _hourly(second, {h: (-1.0 if h in (12, 13) else 0.0) for h in range(12, 23)}),
    )
    result, _ = _poll(daily, hourly)

    export = result["return_hourly_records"]
    assert len(export) == 23
    assert expected_hour_starts(DAY)[23] not in {r["start"] for r in export}
    assert [tuple(r.contributing_meter_ids) for r in export[:12]] == [("111",)] * 12
    assert sum(r["kwh"] for r in export) == 3.0
    check = validate_hourly_days(export, {DAY: 3.0}, datetime.now(UTC), days=[DAY])[DAY]
    assert (check.complete, check.reason) == (False, "missing_hours")


def test_hour_with_two_delivering_meters_needs_both_export_legs() -> None:
    first, second = "Meter #111 (RS)", "Meter #222 (RS)"
    daily = _payload(
        _daily(first, {"10/20/2026": 12.0}),
        _daily(first, {"10/20/2026": -1.0}),
        _daily(second, {"10/20/2026": 2.4}),
        _daily(second, {"10/20/2026": -1.2}),
    )
    hourly = _payload(
        _hourly(first, _delivered_hours()),
        _hourly(first, {h: (-0.5 if h in (10, 11) else 0.0) for h in range(24)}),
        _hourly(second, {h: 0.1 for h in range(24)}),
        # Meter 222 reports export for every hour except 05:00.
        _hourly(second, {h: (-0.6 if h in (12, 13) else 0.0) for h in range(24) if h != 5}),
    )
    result, _ = _poll(daily, hourly)

    export = result["return_hourly_records"]
    starts = expected_hour_starts(DAY)
    assert [r["start"] for r in export] == starts[:5] + starts[6:]
    assert {tuple(r.contributing_meter_ids) for r in export} == {("111", "222")}
    assert [r["kwh"] for r in export if r["kwh"]] == [0.5, 0.5, 0.6, 0.6]


def test_unusable_hourly_export_keeps_the_delivered_hourly_leg() -> None:
    export = _hourly(NAME, {h: -1.0 for h in range(24)})
    for point in export["data"]:
        point["y"] = "bad"
    result, _ = _poll(_solar_daily(), _payload(_hourly(NAME, _delivered_hours()), export))

    # No usable sign evidence: export is not even a candidate, delivered is intact.
    assert "return_hourly_records" not in result
    assert [r["kwh"] for r in result["hourly_records"]] == [0.5] * 24
    assert result["hourly_invalid_points"] == 0
    assert result["history_14d"][0]["return_kwh"] == 6.0


def test_hourly_export_parse_failure_never_costs_the_delivered_leg() -> None:
    with patch(
        "custom_components.pseg.pseg_client._flip_export_point", side_effect=RuntimeError("boom")
    ):
        result, _ = _poll(_solar_daily(), _solar_hourly())

    assert "return_hourly_records" not in result
    assert len(result["hourly_records"]) == 24
    assert result["statistics_granularity"] == "hourly"
    assert result["history_14d"][0]["return_kwh"] == 6.0


def test_hourly_chart_failure_keeps_daily_export() -> None:
    result, _ = _poll(_solar_daily(), 500)

    assert result["hourly_granularity"] == "unavailable"
    assert "return_hourly_records" not in result
    assert result["history_14d"] == [
        {"date": "2026-10-20", "kwh": 12.0, "cost": 2.4, "return_kwh": 6.0}
    ]


def _backfill(chunks: list[dict], start: str, end: str, chunk_days: int) -> tuple[list, object]:
    client = PsegClient(portal_cookies="MM_SID=x", price_per_kwh=0.2)
    with requests_mock.Mocker(session=client.session) as mocker:
        mocker.get(f"{PORTAL_BASE_URL}/Dashboard", text=DASHBOARD)
        mocker.get(
            f"{PORTAL_BASE_URL}/Dashboard/SetServiceType",
            status_code=302,
            headers={"Location": f"{PORTAL_BASE_URL}/Dashboard"},
        )
        mocker.post(f"{PORTAL_BASE_URL}/Dashboard/Chart", text="ok")
        mocker.get(f"{PORTAL_BASE_URL}/Dashboard/ChartData", [{"json": c} for c in chunks])
        records = client.fetch_history_range(start, end, chunk_days)
    return records, mocker


def test_backfill_overlap_keeps_the_later_chunk_and_never_invents_zero() -> None:
    first = _payload(
        _daily(NAME, {"10/10/2026": 2.0, "10/11/2026": 3.0, "10/12/2026": 4.0}),
        _daily(NAME, {"10/10/2026": -1.0, "10/11/2026": 0.0, "10/12/2026": -1.0}),
    )
    second = _payload(
        _daily(NAME, {"10/12/2026": 4.0, "10/13/2026": 5.0}),
        _daily(NAME, {"10/12/2026": -3.0}),
    )
    records, mocker = _backfill([first, second], "2026-10-01", "2026-10-13", 10)

    assert records == [
        {"date": "2026-10-10", "kwh": 2.0, "cost": 0.4, "return_kwh": 1.0},
        {"date": "2026-10-11", "kwh": 3.0, "cost": 0.6, "return_kwh": 0.0},
        {"date": "2026-10-12", "kwh": 4.0, "cost": 0.8, "return_kwh": 3.0},
        # An export-only gap stays a gap next to a delivered row.
        {"date": "2026-10-13", "kwh": 5.0, "cost": 1.0},
    ]
    assert [list(r.contributing_meter_ids) for r in records] == [["12345"]] * 4
    assert _requests(mocker, "POST", "/Dashboard/Chart") == 2
    assert _requests(mocker, "GET", "/Dashboard/ChartData") == 2


def test_backfill_export_only_chunk_is_not_a_trusted_read() -> None:
    records, _ = _backfill(
        [_payload(_daily(NAME, {}), _daily(NAME, {"10/12/2026": -3.0, "10/13/2026": -1.0}))],
        "2026-10-12",
        "2026-10-13",
        90,
    )
    assert records == []


def _export_day_with_repeat(repeat: dict) -> dict:
    """24 export hours of 0.01 kWh plus one more point for an interval already seen."""
    export = _hourly(NAME, dict.fromkeys(range(24), -0.01))
    export["data"].append(repeat)
    return export


def _repeat_poll(repeat: dict):
    daily = _payload(_daily(NAME, {"10/20/2026": 12.0}), _daily(NAME, {"10/20/2026": -0.24}))
    hourly = _payload(_hourly(NAME, _delivered_hours()), _export_day_with_repeat(repeat))
    result, _ = _poll(daily, hourly)
    return result


def test_identical_repeated_export_hour_counts_once() -> None:
    result = _repeat_poll(_hour(DAY, 5, -0.01))

    export = result["return_hourly_records"]
    assert [r["start"] for r in export] == expected_hour_starts(DAY)
    assert [r["kwh"] for r in export] == [0.01] * 24
    check = validate_hourly_days(export, {DAY: 0.24}, datetime.now(UTC), days=[DAY])[DAY]
    assert check.complete
    assert check.total_kwh == pytest.approx(0.24)


def test_identical_repeat_with_a_wrong_label_leaves_the_hour_unproven() -> None:
    repeat = _hour(DAY, 5, -0.01)
    repeat["hs"] = _hour(DAY, 6, -0.01)["hs"]
    result = _repeat_poll(repeat)

    hour = result["return_hourly_records"][5]
    assert (hour["kwh"], hour["interval_ok"], hour["label_ok"]) == (0.01, False, False)
    check = validate_hourly_days(
        result["return_hourly_records"], {DAY: 0.24}, datetime.now(UTC), days=[DAY]
    )[DAY]
    assert not check.complete


@pytest.mark.parametrize("repeat_kwh", [-0.03, -0.0100002])
def test_conflicting_repeated_export_hour_is_unknown_and_never_promotes(repeat_kwh: float) -> None:
    """Distinct raw export readings conflict even when their rounded values match."""
    result = _repeat_poll(_hour(DAY, 5, repeat_kwh))

    export = result["return_hourly_records"]
    starts = expected_hour_starts(DAY)
    assert [r["start"] for r in export] == starts[:5] + starts[6:]
    assert {r["kwh"] for r in export} == {0.01}
    check = validate_hourly_days(export, {DAY: 0.24}, datetime.now(UTC), days=[DAY])[DAY]
    assert not check.complete
    assert [r["kwh"] for r in result["hourly_records"]] == [0.5] * 24
    assert result["history_14d"][0]["return_kwh"] == 0.24


def test_identical_delivered_repeat_counts_once_and_requires_every_label() -> None:
    client = PsegClient(price_per_kwh=0.2)
    delivered = _hourly(NAME, dict.fromkeys(range(24), 0.01))
    repeat = _hour(DAY, 5, 0.01)
    delivered["data"].append(repeat)

    parsed = client._parse_hourly_chart(_payload(delivered))
    assert [r["kwh"] for r in parsed["hourly_records"]] == [0.01] * 24
    assert validate_hourly_days(
        parsed["hourly_records"], {DAY: 0.24}, datetime.now(UTC), days=[DAY]
    )[DAY].complete

    repeat["hs"] = _hour(DAY, 6, 0.01)["hs"]
    parsed = client._parse_hourly_chart(_payload(delivered))
    hour = parsed["hourly_records"][5]
    assert (hour["kwh"], hour["interval_ok"], hour["label_ok"]) == (0.01, False, False)
    assert not validate_hourly_days(
        parsed["hourly_records"], {DAY: 0.24}, datetime.now(UTC), days=[DAY]
    )[DAY].complete


@pytest.mark.parametrize("repeat_kwh", [0.03, 0.0100002])
def test_conflicting_delivered_repeat_omits_the_account_hour(repeat_kwh: float) -> None:
    first = _hourly(NAME, dict.fromkeys(range(24), 0.01))
    first["data"].extend([_hour(DAY, 5, repeat_kwh), _hour(DAY, 5, 0.01)])
    second_name = "Meter #67890 (Residential Service (RS))"
    second = _hourly(second_name, dict.fromkeys(range(24), 0.03))
    daily = _payload(_daily(NAME, {"10/20/2026": 0.24}), _daily(second_name, {"10/20/2026": 0.72}))
    parsed, _ = _poll(daily, _payload(first, second))

    records = parsed["hourly_records"]
    starts = expected_hour_starts(DAY)
    assert [r["start"] for r in records] == starts[:5] + starts[6:]
    assert all(r["kwh"] == 0.04 and r.contributing_meter_ids == ("12345", "67890") for r in records)
    check = validate_hourly_days(records, {DAY: 0.96}, datetime.now(UTC), days=[DAY])[DAY]
    assert (check.complete, check.reason) == (False, "missing_hours")
    assert parsed["history_14d"][0]["kwh"] == 0.96


@pytest.mark.parametrize("leg", ["daily", "hourly"])
def test_oversized_timestamp_in_selected_delivered_series(leg: str) -> None:
    old = _daily(NAME, {"10/19/2026": 2.0})
    new_name = "Meter #67890 (Residential Service (RS))"
    new = _daily(new_name, {"10/20/2026": 12.0, "10/21/2026": 3.0})
    delivered = _hourly(new_name, _delivered_hours())
    if leg == "daily":
        old["data"][0]["x"] = 10**309
    else:
        delivered["data"].append({**_hour(DAY, 5, 99.0), "x": 10**309})

    parsed, _ = _poll(_payload(old, new), _payload(delivered))

    assert parsed["meter"] == new_name
    assert [r["kwh"] for r in parsed["history_14d"]] == [2.0, 12.0, 3.0]
    assert [r["kwh"] for r in parsed["hourly_records"]] == [0.5] * 24
    direct = PsegClient(price_per_kwh=0.2)._parse_hourly_chart(_payload(delivered))
    assert direct["hourly_invalid_points"] == (1 if leg == "hourly" else 0)


def test_oversized_temperature_reading_leaves_daily_usage_available() -> None:
    daily = _solar_daily()
    daily["Data"]["series"][-1]["data"][0]["y"] = 10**309

    parsed, _ = _poll(daily, _solar_hourly())

    assert parsed["temperature_avg"] is None
    assert parsed["history_14d"][0]["kwh"] == 12.0


def test_invalid_date_negative_is_not_daily_export_sign_evidence() -> None:
    """A valid zero is published only from a series with valid-dated export."""
    delivered = _daily(NAME, {"10/20/2026": 4.0, "10/21/2026": 5.0})
    sibling = _daily(NAME, {"10/21/2026": 0.0})
    sibling["data"].append({"x": 1, "y": -3.0, "hs": {"start": "13/45/2026"}})
    client = PsegClient(price_per_kwh=0.2)

    parsed = client._parse_chart_data(_payload(delivered, sibling))

    assert parsed["history_14d"] == client._parse_chart_data(_payload(delivered))["history_14d"]
    assert all("return_kwh" not in record for record in parsed["history_14d"])


def test_off_hour_negative_is_not_hourly_export_sign_evidence() -> None:
    sibling = _hourly(NAME, dict.fromkeys(range(24), 0.0))
    half_past = _hour(DAY, 12, -1.0)
    half_past["x"] += 30 * 60 * 1000
    sibling["data"].append(half_past)

    result, _ = _poll(_solar_daily(), _payload(_hourly(NAME, _delivered_hours()), sibling))

    assert "return_hourly_records" not in result
    assert [r["kwh"] for r in result["hourly_records"]] == [0.5] * 24
    assert result["history_14d"][0]["return_kwh"] == 6.0


def test_out_of_float_range_x_in_export_sibling_keeps_delivered_hours() -> None:
    """An x beyond float range is no valid hour, never an OverflowError that drops the poll."""
    sibling = _hourly(NAME, dict.fromkeys(range(24), 0.0))
    huge = _hour(DAY, 12, -1.0)
    huge["x"] = 10**309
    sibling["data"].append(huge)

    result, _ = _poll(_solar_daily(), _payload(_hourly(NAME, _delivered_hours()), sibling))

    assert "return_hourly_records" not in result
    assert [r["kwh"] for r in result["hourly_records"]] == [0.5] * 24


def test_invalid_date_reading_is_not_daily_delivered_sign_evidence() -> None:
    zeros = _daily(NAME, {"10/20/2026": 0.0})
    zeros["data"].append({"x": 1, "y": 5.0, "hs": {"start": "13/45/2026"}})

    parsed = PsegClient(price_per_kwh=0.2)._parse_chart_data(
        _payload(zeros, _daily(NAME, {"10/20/2026": 4.0}))
    )

    assert parsed["history_14d"] == [{"date": "2026-10-20", "kwh": 4.0, "cost": 0.8}]


def test_off_hour_reading_is_not_hourly_delivered_sign_evidence() -> None:
    zeros = _hourly(NAME, dict.fromkeys(range(24), 0.0))
    half_past = _hour(DAY, 12, 5.0)
    half_past["x"] += 30 * 60 * 1000
    zeros["data"].append(half_past)

    result, _ = _poll(
        _payload(_daily(NAME, {"10/20/2026": 12.0})),
        _payload(zeros, _hourly(NAME, _delivered_hours())),
    )

    assert [r["kwh"] for r in result["hourly_records"]] == [0.5] * 24
