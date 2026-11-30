"""Unit tests for hourly day validation, DST enumeration and merge rules."""

from datetime import UTC, date, datetime, timedelta

from custom_components.pseg.statistics_hourly import (
    cost_tolerance,
    day_records_match,
    detect_hourly_days,
    expected_hour_starts,
    label_matches_ny_time,
    merge_series_rows,
    ny_day_bounds,
    ny_day_of,
    ny_midnight_utc,
    ny_wall_ms_to_utc,
    parse_date_only_label,
    promotion_tolerance,
    unreplaceable_days,
    validate_hourly_day,
    validate_hourly_days,
    values_close,
)

NOW = datetime(2026, 10, 22, 12, 0, tzinfo=UTC)


def test_unreplaceable_rows_require_an_exact_replacement_for_missing_states() -> None:
    first = date(2026, 10, 19)
    second = date(2026, 10, 20)
    third = date(2026, 10, 21)
    midnight = ny_midnight_utc(first)
    unaligned = ny_midnight_utc(second) + timedelta(minutes=30)
    later = ny_midnight_utc(third) + timedelta(hours=1)
    rows = [(midnight, None), (unaligned, 1.0), (later, None)]

    assert unreplaceable_days(rows, {midnight, unaligned, ny_midnight_utc(third)}) == {
        second, third
    }
    assert unreplaceable_days(rows, {midnight, later}) == {second}


def _points(
    day_str: str,
    kwh: float = 1.0,
    *,
    skip: frozenset[int] = frozenset(),
) -> list[dict]:
    day = date.fromisoformat(day_str)
    return [
        {
            "start": start,
            "kwh": kwh,
            "label_ok": True,
            "interval_ok": True,
            "interval_reason": None,
        }
        for index, start in enumerate(expected_hour_starts(day))
        if index not in skip
    ]


def test_normal_day_has_24_new_york_midnight_to_midnight_starts() -> None:
    """A normal local day is 24 UTC hourly starts, not a fixed UTC-day window."""
    starts = expected_hour_starts(date(2026, 10, 20))
    assert len(starts) == 24
    assert starts[0] == datetime(2026, 10, 20, 4, 0, tzinfo=UTC)
    assert starts[-1] == datetime(2026, 10, 21, 3, 0, tzinfo=UTC)
    assert {later - earlier for earlier, later in zip(starts, starts[1:])} == {
        timedelta(hours=1)
    }


def test_spring_dst_day_has_23_hours() -> None:
    """2026-03-08 in New York is 23 hours (05:00Z to 04:00Z next day)."""
    starts = expected_hour_starts(date(2026, 3, 8))
    assert len(starts) == 23
    assert starts[0] == datetime(2026, 3, 8, 5, 0, tzinfo=UTC)
    assert starts[-1] == datetime(2026, 3, 9, 3, 0, tzinfo=UTC)
    assert ny_day_bounds(date(2026, 3, 8))[1] == datetime(
        2026, 3, 9, 4, 0, tzinfo=UTC
    )


def test_fall_dst_day_has_25_hours() -> None:
    """2026-11-01 in New York is 25 hours (04:00Z to 05:00Z next day)."""
    starts = expected_hour_starts(date(2026, 11, 1))
    assert len(starts) == 25
    assert starts[0] == datetime(2026, 11, 1, 4, 0, tzinfo=UTC)
    assert starts[-1] == datetime(2026, 11, 2, 4, 0, tzinfo=UTC)
    assert ny_day_bounds(date(2026, 11, 1))[1] == datetime(
        2026, 11, 2, 5, 0, tzinfo=UTC
    )


def test_grouping_uses_new_york_day_not_utc_day() -> None:
    """A 02:00Z point belongs to the previous New York date in winter."""
    assert ny_day_of(datetime(2026, 1, 15, 2, 0, tzinfo=UTC)) == date(2026, 1, 14)


def test_complete_day_is_promotable() -> None:
    """Exact coverage plus an agreeing daily total promotes the day."""
    result = validate_hourly_day(
        date(2026, 10, 20), _points("2026-10-20"), 24.0, NOW
    )
    assert result.complete is True
    assert result.reason is None
    assert result.total_kwh == 24.0
    assert result.expected_hours == result.received_hours == 24


def test_zero_usage_day_is_promotable() -> None:
    """An explicit all-zero day is complete; zeroes are real data, not missing."""
    result = validate_hourly_day(
        date(2026, 10, 20), _points("2026-10-20", 0.0), 0.0, NOW
    )
    assert result.complete is True
    assert result.total_kwh == 0.0
    assert all(record["kwh"] == 0.0 for record in result.records)


def test_missing_hour_is_not_promotable() -> None:
    """A day with one missing hour keeps the stored daily row."""
    result = validate_hourly_day(
        date(2026, 10, 20),
        _points("2026-10-20", skip=frozenset({5})),
        23.0,
        NOW,
    )
    assert result.complete is False
    assert result.reason == "missing_hours"
    assert result.received_hours == 23


def test_daily_total_mismatch_is_not_promotable() -> None:
    """Point count alone is never proof: the authoritative daily total must agree."""
    result = validate_hourly_day(
        date(2026, 10, 20), _points("2026-10-20"), 30.0, NOW
    )
    assert result.complete is False
    assert result.reason == "sum_mismatch"


def test_open_day_is_not_promotable() -> None:
    """Today's still-open New York day is never promoted."""
    result = validate_hourly_day(
        date(2026, 10, 22), _points("2026-10-22"), 24.0, NOW
    )
    assert result.complete is False
    assert result.reason == "open_day"


def test_missing_daily_total_is_not_promotable() -> None:
    """Hourly data without an independent daily total is kept as provenance only."""
    result = validate_hourly_day(date(2026, 10, 20), _points("2026-10-20"), None, NOW)
    assert result.complete is False
    assert result.reason == "no_daily_total"


def test_daily_granularity_is_not_promotable() -> None:
    """A payload that is not hourly never promotes a day."""
    result = validate_hourly_day(
        date(2026, 10, 20),
        _points("2026-10-20"),
        24.0,
        NOW,
        granularity="daily",
    )
    assert result.complete is False
    assert result.reason == "granularity_not_hourly"


def test_label_mismatch_is_not_promotable() -> None:
    """A raw label that contradicts the UTC hour blocks the whole day."""
    points = _points("2026-10-20")
    points[3] = {**points[3], "label_ok": False}
    result = validate_hourly_day(date(2026, 10, 20), points, 24.0, NOW)
    assert result.complete is False
    assert result.reason == "label_mismatch"


def test_duplicate_starts_are_summed_for_meter_swap_day() -> None:
    """Two meter series can split one hour; their sum is the account total."""
    points = _points("2026-10-20")
    points.append({**points[0], "kwh": 0.5})
    result = validate_hourly_day(date(2026, 10, 20), points, 24.5, NOW)
    assert result.complete is True
    assert result.total_kwh == 24.5
    assert result.records[0]["kwh"] == 1.5


def test_validate_hourly_days_reports_each_candidate_day() -> None:
    """Bulk validation keeps complete and incomplete days distinguishable."""
    records = _points("2026-10-19") + _points("2026-10-20", skip=frozenset({0}))
    results = validate_hourly_days(
        records,
        {date(2026, 10, 19): 24.0, date(2026, 10, 20): 23.0},
        NOW,
    )
    assert results[date(2026, 10, 19)].complete is True
    assert results[date(2026, 10, 20)].reason == "missing_hours"


def test_detect_hourly_days_distinguishes_daily_and_hourly_rows() -> None:
    """The recorder rows alone reveal a promoted day if the store is lost."""
    daily = [(ny_midnight_utc(date(2026, 10, 19)), 10.0)]
    hourly = [
        (start, 1.0)
        for start in expected_hour_starts(date(2026, 10, 20))
    ]
    detected = detect_hourly_days(daily + hourly)
    assert date(2026, 10, 19) not in detected
    assert detected[date(2026, 10, 20)]["total_kwh"] == 24.0


def test_merge_replaces_the_whole_promoted_day() -> None:
    """The daily midnight row becomes the first hourly value, never both rows."""
    existing = [
        (ny_midnight_utc(date(2026, 10, 19)), 10.0),
        (ny_midnight_utc(date(2026, 10, 20)), 24.0),
        (ny_midnight_utc(date(2026, 10, 21)), 10.0),
    ]
    hourly = {
        date(2026, 10, 20): [
            {"start": start, "kwh": 1.0}
            for start in expected_hour_starts(date(2026, 10, 20))
        ]
    }
    rows, changed = merge_series_rows(
        existing,
        {
            ny_midnight_utc(date(2026, 10, 19)): 10.0,
            ny_midnight_utc(date(2026, 10, 20)): 24.0,
            ny_midnight_utc(date(2026, 10, 21)): 10.0,
        },
        hourly,
        {date(2026, 10, 20)},
        0.0,
    )
    assert changed is True
    day_rows = [row for row in rows if ny_day_of(row["start"]) == date(2026, 10, 20)]
    assert len(day_rows) == 24
    assert day_rows[0]["start"] == ny_midnight_utc(date(2026, 10, 20))
    assert day_rows[0]["state"] == 1.0
    assert rows[-1]["sum"] == 44.0


def test_merge_never_rewrites_a_protected_day_from_daily() -> None:
    """A daily fallback for a promoted day leaves the hourly contribution alone."""
    existing = [
        (ny_midnight_utc(date(2026, 10, 20)), 1.0),
        (ny_midnight_utc(date(2026, 10, 20)) + timedelta(hours=1), 1.0),
    ]
    rows, changed = merge_series_rows(
        existing,
        {ny_midnight_utc(date(2026, 10, 20)): 99.0},
        {},
        {date(2026, 10, 20)},
        0.0,
    )
    assert changed is False
    assert [row["state"] for row in rows] == [1.0, 1.0]


def test_day_records_match_uses_tolerance() -> None:
    """Stored rows and canonical rows are compared with a numeric tolerance."""
    start = ny_midnight_utc(date(2026, 10, 20))
    assert day_records_match([(start, 1.0)], [{"start": start, "kwh": 1.0 + 1e-10}])
    assert not day_records_match([(start, 1.0)], [{"start": start, "kwh": 1.1}])


def test_promotion_tolerance_has_an_absolute_floor() -> None:
    """Small days get a rounding floor; large days a relative allowance."""
    assert promotion_tolerance(1.0) >= 0.05
    assert promotion_tolerance(1000.0) > 0.05


def test_cost_tolerance_is_rounding_aware() -> None:
    """Daily cents and hourly six-decimal costs compare with a rounding allowance."""
    assert cost_tolerance(1.0) >= 0.01
    assert values_close(2.47, 2.475, abs_tol=cost_tolerance(2.47))
    assert not values_close(2.47, 2.60, abs_tol=cost_tolerance(2.47))


def test_label_consistency_helpers() -> None:
    """Only labels that carry a clock time can contradict the UTC timestamp."""
    start = datetime(2026, 10, 20, 4, 0, tzinfo=UTC)  # 00:00 New York
    assert label_matches_ny_time("10/20/2026", start) is None
    assert label_matches_ny_time("10/20/2026 12:00 AM", start) is True
    assert label_matches_ny_time("10/20/2026 02:00 AM", start) is False
    assert label_matches_ny_time("2026-10-20T04:00:00+00:00", start) is True
    assert label_matches_ny_time("garbage", start) is None


def test_ny_wall_ms_to_utc() -> None:
    """Unit test ny_wall_ms_to_utc for EDT, EST, fall-back and spring-forward."""
    # EDT: 2026-10-10 00:00 wall -> 04:00Z
    edt_ms = int(datetime(2026, 10, 10, 0, 0, tzinfo=UTC).timestamp() * 1000)
    utc_dt, status = ny_wall_ms_to_utc(edt_ms)
    assert status == "ok"
    assert utc_dt == datetime(2026, 10, 10, 4, 0, tzinfo=UTC)

    # EST: 2026-12-01 00:00 wall -> 05:00Z
    est_ms = int(datetime(2026, 12, 1, 0, 0, tzinfo=UTC).timestamp() * 1000)
    utc_dt, status = ny_wall_ms_to_utc(est_ms)
    assert status == "ok"
    assert utc_dt == datetime(2026, 12, 1, 5, 0, tzinfo=UTC)

    # Fall-back: 2026-11-01 01:00 (ambiguous)
    fall_ms = int(datetime(2026, 11, 1, 1, 0, tzinfo=UTC).timestamp() * 1000)
    utc_dt, status = ny_wall_ms_to_utc(fall_ms)
    assert status == "dst_ambiguous"
    assert utc_dt == datetime(2026, 11, 1, 5, 0, tzinfo=UTC)

    # Spring-forward: 2027-03-14 02:00 (nonexistent)
    spring_ms = int(datetime(2027, 3, 14, 2, 0, tzinfo=UTC).timestamp() * 1000)
    utc_dt, status = ny_wall_ms_to_utc(spring_ms)
    assert status == "dst_nonexistent"
    assert utc_dt is None


def test_parse_date_only_label() -> None:
    """parse_date_only_label strictly parses MM/DD/YYYY and rejects all other formats."""
    assert parse_date_only_label("10/15/2026") == date(2026, 10, 15)
    assert parse_date_only_label(" 10/15/2026 ") == date(2026, 10, 15)
    assert parse_date_only_label("11/1/2026") == date(2026, 11, 1)
    assert parse_date_only_label("1/5/2026") == date(2026, 1, 5)
    assert parse_date_only_label("1/05/2026") == date(2026, 1, 5)
    assert parse_date_only_label("11/01/2026") == date(2026, 11, 1)
    assert parse_date_only_label("2026-10-15") is None
    assert parse_date_only_label("10/15/2026 01:00") is None
    assert parse_date_only_label("20261015") is None
    assert parse_date_only_label("10/15/2026 12:00 AM") is None
    assert parse_date_only_label("10/15/26") is None
    assert parse_date_only_label("11/1/26") is None
    assert parse_date_only_label("0/1/2026") is None
    assert parse_date_only_label("13/1/2026") is None
    assert parse_date_only_label("13/40/2026") is None
    assert parse_date_only_label("2/30/2026") is None
    assert parse_date_only_label("111/1/2026") is None
    assert parse_date_only_label("") is None
    assert parse_date_only_label(None) is None


def test_hourly_unpadded_labels_month_edge_complete() -> None:
    """Month-edge day (Oct 31 2026) with last hour end 11/1/2026 validates complete."""
    from custom_components.pseg.pseg_client import PsegClient
    from tests.support.stats_model import ny_wall_hour_to_x_ms

    client = object.__new__(PsegClient)
    day = date(2026, 10, 31)
    points = []
    for h in range(24):
        start_lbl = "10/31/2026"
        end_lbl = "11/1/2026" if h == 23 else "10/31/2026"
        points.append({
            "x": ny_wall_hour_to_x_ms(day, h),
            "y": 1.0,
            "hs": {"start": start_lbl, "end": end_lbl},
        })
    payload = {"Data": {"series": [{"name": "Meter #1", "data": points}]}}
    parsed = client._parse_hourly_chart(payload)
    checks = validate_hourly_days(
        parsed["hourly_records"],
        {day: 24.0},
        datetime(2028, 1, 1, tzinfo=UTC),
        granularity=parsed["hourly_granularity"],
        days={day: 24.0},
    )
    assert checks[day].complete is True
    assert checks[day].reason is None


def test_hourly_unpadded_labels_single_digit_day_complete() -> None:
    """Single-digit day (Nov 2 2026) with 11/2/2026 labels validates complete (EST midnight 05:00Z)."""
    from custom_components.pseg.pseg_client import PsegClient
    from tests.support.stats_model import ny_wall_hour_to_x_ms

    client = object.__new__(PsegClient)
    day = date(2026, 11, 2)
    points = []
    for h in range(24):
        start_lbl = "11/2/2026"
        end_lbl = "11/3/2026" if h == 23 else "11/2/2026"
        points.append({
            "x": ny_wall_hour_to_x_ms(day, h),
            "y": 1.0,
            "hs": {"start": start_lbl, "end": end_lbl},
        })
    payload = {"Data": {"series": [{"name": "Meter #1", "data": points}]}}
    parsed = client._parse_hourly_chart(payload)
    records = parsed["hourly_records"]
    assert records[0]["start"] == datetime(2026, 11, 2, 5, 0, tzinfo=UTC)
    checks = validate_hourly_days(
        records,
        {day: 24.0},
        datetime(2028, 1, 1, tzinfo=UTC),
        granularity=parsed["hourly_granularity"],
        days={day: 24.0},
    )
    assert checks[day].complete is True
    assert checks[day].reason is None


def test_hourly_unpadded_labels_year_edge_complete() -> None:
    """Year-edge day (Dec 31 2026) with last hour end 1/1/2027 validates complete."""
    from custom_components.pseg.pseg_client import PsegClient
    from tests.support.stats_model import ny_wall_hour_to_x_ms

    client = object.__new__(PsegClient)
    day = date(2026, 12, 31)
    points = []
    for h in range(24):
        start_lbl = "12/31/2026"
        end_lbl = "1/1/2027" if h == 23 else "12/31/2026"
        points.append({
            "x": ny_wall_hour_to_x_ms(day, h),
            "y": 1.0,
            "hs": {"start": start_lbl, "end": end_lbl},
        })
    payload = {"Data": {"series": [{"name": "Meter #1", "data": points}]}}
    parsed = client._parse_hourly_chart(payload)
    checks = validate_hourly_days(
        parsed["hourly_records"],
        {day: 24.0},
        datetime(2028, 1, 1, tzinfo=UTC),
        granularity=parsed["hourly_granularity"],
        days={day: 24.0},
    )
    assert checks[day].complete is True
    assert checks[day].reason is None


def test_hourly_unpadded_labels_fall_back_merged_hours_dst_ambiguous() -> None:
    """Fall-back day (Nov 1 2026) with 24 wall-clock points merged at 01:00 remains dst_ambiguous."""
    from custom_components.pseg.pseg_client import PsegClient
    from tests.support.stats_model import ny_wall_hour_to_x_ms

    client = object.__new__(PsegClient)
    day = date(2026, 11, 1)
    points = []
    for h in range(24):
        kwh = 2.0 if h == 1 else 1.0
        start_lbl = "11/1/2026"
        end_lbl = "11/2/2026" if h == 23 else "11/1/2026"
        points.append({
            "x": ny_wall_hour_to_x_ms(day, h),
            "y": kwh,
            "hs": {"start": start_lbl, "end": end_lbl},
        })
    payload = {"Data": {"series": [{"name": "Meter #1", "data": points}]}}
    parsed = client._parse_hourly_chart(payload)
    checks = validate_hourly_days(
        parsed["hourly_records"],
        {day: 25.0},
        datetime(2028, 1, 1, tzinfo=UTC),
        granularity=parsed["hourly_granularity"],
        days={day: 25.0},
    )
    assert checks[day].complete is False
    assert checks[day].reason == "dst_ambiguous"


def test_hourly_solar_pair_promotes_delivered_day_with_zero_export_invalids() -> None:
    """Negative-first paired export rows never taint delivered totals or invalid point counts."""
    from custom_components.pseg.pseg_client import PsegClient
    from tests.support.stats_model import ny_wall_hour_to_x_ms

    client = object.__new__(PsegClient)
    day = date(2026, 10, 20)
    delivered_points = [
        {
            "x": ny_wall_hour_to_x_ms(day, h),
            "y": 1.0 if h < 12 else 0.0,
            "hs": {"start": "10/20/2026", "end": "10/20/2026"},
        }
        for h in range(24)
    ]
    export_points = [
        {
            "x": ny_wall_hour_to_x_ms(day, h),
            "y": 0.0 if h < 12 else -1.5,
            "hs": {"start": "10/20/2026", "end": "10/20/2026"},
        }
        for h in range(24)
    ]
    payload = {
        "Data": {
            "series": [
                {"name": "Meter #1 (RS)", "data": export_points},
                {"name": "Meter #1 (RS)", "data": delivered_points},
            ]
        }
    }
    parsed = client._parse_hourly_chart(payload)
    assert parsed["hourly_invalid_points"] == 0
    assert parsed["contributing_meter_ids"] == ["1"]
    checks = validate_hourly_days(
        parsed["hourly_records"],
        {day: 12.0},
        datetime(2028, 1, 1, tzinfo=UTC),
        granularity=parsed["hourly_granularity"],
        days={day: 12.0},
    )
    assert checks[day].complete is True
    assert checks[day].reason is None
