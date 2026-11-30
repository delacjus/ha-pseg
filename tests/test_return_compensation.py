"""Estimated export compensation: rate evidence, valuation and card history (plan B3/B4).

The recorder behaviour (exact rows, journal, recovery) lives in
``tests/stats_suite/test_return_compensation_recorder.py``; these fast cases pin
the pure pricing rules and the published daily history field names.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
import json
from pathlib import Path

from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.pseg.const import ATTR_HISTORY_14D, DOMAIN
from custom_components.pseg.coordinator import (
    PsegDataUpdateCoordinator,
    _allocate_dollars,
    _gross_day_rates,
    _plan_return_compensation,
)
from custom_components.pseg.sensor import PsegElectricityConsumptionSensor
from custom_components.pseg.statistics_hourly import expected_hour_starts, ny_midnight_utc

FIXTURE = Path(__file__).parent / "fixtures" / "solar_card_history.json"


class _Client:
    price_per_kwh = 0.25

    def attach_renewal_admission(self, admission, runtime=None, token=None) -> None:
        self.admission = admission

    def set_expected_meter_ids(self, meter_ids) -> None:
        self.expected_meter_ids = frozenset(meter_ids)

    def pending_confirmed_snapshot(self):
        return None

D1, D2, D3 = date(2026, 10, 1), date(2026, 10, 2), date(2026, 10, 3)


def _midnight(day: date) -> datetime:
    return ny_midnight_utc(day)


def _hours(day: date, value: float | None) -> list[tuple[datetime, float | None]]:
    return [(start, value) for start in expected_hour_starts(day)]


def _micros(values) -> int:
    return sum(round(value * 1_000_000) for value in values)


# --- rate evidence from stored gross states -----------------------------------


def test_daily_pair_and_complete_hourly_coverage_give_a_rate() -> None:
    spring = date(2026, 3, 8)
    consumption = [(_midnight(D1), 10.0), *_hours(D2, 0.5), *_hours(spring, 1.0)]
    cost = [(_midnight(D1), 1.7), *_hours(D2, 0.06), *_hours(spring, 0.2)]
    rates = _gross_day_rates(consumption, cost)
    assert rates == {
        D1: pytest.approx(0.17),
        D2: pytest.approx(0.12),
        spring: pytest.approx(0.2),
    }
    assert len(expected_hour_starts(spring)) == 23


@pytest.mark.parametrize(
    ("consumption", "cost"),
    [
        # Mismatched shapes: daily kWh against hourly dollars, and the reverse.
        ([(_midnight(D1), 12.0)], _hours(D1, 0.1)),
        (_hours(D1, 0.5), [(_midnight(D1), 2.4)]),
        # Partial hourly coverage in both series.
        (_hours(D1, 0.5)[:-1], _hours(D1, 0.1)[:-1]),
        # A lone row that is not New York midnight.
        ([(_midnight(D1) + timedelta(hours=3), 1.0)], [(_midnight(D1) + timedelta(hours=3), 0.2)]),
        # Zero cents alone is ambiguous; zero kWh has no rate.
        ([(_midnight(D1), 0.02)], [(_midnight(D1), 0.0)]),
        ([(_midnight(D1), 0.0)], [(_midnight(D1), 0.0)]),
        ([(_midnight(D1), 0.0)], [(_midnight(D1), 1.0)]),
        # Unusable states.
        ([(_midnight(D1), None)], [(_midnight(D1), 1.0)]),
        ([(_midnight(D1), 10.0)], [(_midnight(D1), -1.0)]),
        ([(_midnight(D1), float("nan"))], [(_midnight(D1), 1.0)]),
        ([(_midnight(D1), 10.0)], [(_midnight(D1), float("inf"))]),
        # Individual finite states can still overflow their total or ratio.
        (_hours(D1, 1e308), _hours(D1, 0.1)),
        ([(_midnight(D1), 1e-308)], [(_midnight(D1), 1e308)]),
        # One series only.
        ([(_midnight(D1), 10.0)], []),
        ([], [(_midnight(D1), 1.0)]),
    ],
)
def test_unusable_gross_evidence_gives_no_rate(consumption, cost) -> None:
    assert _gross_day_rates(consumption, cost) == {}


# --- exact six-decimal allocation ------------------------------------------------


@pytest.mark.parametrize(
    ("total", "weights"),
    [
        (0.5, [0.1] * 24),
        (1.0, [0.3, 0.3, 0.3]),
        (0.123457, [0.01, 2.5, 0.0, 7.25, 0.333333]),
        (2.0, [1.0]),
        (0.000001, [0.5, 0.5]),
    ],
)
def test_allocation_sums_exactly_and_is_never_negative(total, weights) -> None:
    parts = _allocate_dollars(total, weights)
    assert parts is not None and len(parts) == len(weights)
    assert _micros(parts) == round(total * 1_000_000)
    assert all(part >= 0 and part == round(part, 6) for part in parts)
    assert parts == _allocate_dollars(total, weights)
    for part, weight in zip(parts, weights):
        if weight == 0:
            assert part == 0


def test_allocation_without_weight() -> None:
    assert _allocate_dollars(0.0, [0.0, 0.0]) == [0.0, 0.0]
    assert _allocate_dollars(0.4, [0.0, 0.0]) is None
    assert _allocate_dollars(0.4, []) is None


# --- day valuation ------------------------------------------------------------


def _plan(export, stored_export=(), stored_compensation=(), rates=None, fallback=0.25):
    return _plan_return_compensation(
        dict(export), list(stored_export), list(stored_compensation), rates or {}, fallback
    )


def test_first_valuation_uses_the_day_gross_rate_else_the_configured_rate() -> None:
    export = [(_midnight(D1), 2.0), (_midnight(D2), 4.0), *_hours(D3, 0.1)]
    planned, counts = _plan(export, rates={D1: 0.18, D3: 0.3}, fallback=0.25)
    assert planned[_midnight(D1)] == 0.36
    assert planned[_midnight(D2)] == 1.0
    assert [planned[start] for start in expected_hour_starts(D3)] == [0.03] * 24
    assert counts["gross_rate"] == 2 and counts["configured_rate"] == 1


def test_a_configured_zero_fallback_prices_zero() -> None:
    planned, counts = _plan([(_midnight(D1), 3.0)], fallback=0.0)
    assert planned == {_midnight(D1): 0.0}
    assert counts["configured_rate"] == 1


def test_hourly_first_valuation_tracks_the_day_total_at_six_decimals() -> None:
    rows = _hours(D1, 0.1)
    planned, _counts = _plan(rows, rates={D1: 0.123456})
    assert _micros(planned.values()) == 296294


def test_an_unchanged_valued_day_keeps_its_exact_stored_rows() -> None:
    stored = [(_midnight(D1), 2.0)]
    # Valued long ago at a rate no current input can reproduce.
    planned, counts = _plan(
        stored, stored, [(_midnight(D1), 0.333333)], rates={D1: 0.9}, fallback=0.5
    )
    assert planned == {_midnight(D1): 0.333333}
    assert counts == {"gross_rate": 0, "configured_rate": 0, "revalued": 0, "kept": 0, "discrepancy": 0}


def test_promotion_with_an_unchanged_quantity_keeps_the_exact_dollar_total() -> None:
    hours = _hours(D1, 0.1)
    hours[5] = (hours[5][0], 0.12)
    hours[6] = (hours[6][0], 0.08)
    planned, counts = _plan(
        hours, [(_midnight(D1), 2.4)], [(_midnight(D1), 0.431111)], rates={D1: 0.5}
    )
    values = [planned[start] for start in expected_hour_starts(D1)]
    assert _micros(values) == 431111
    assert values[5] > values[0] > values[6] > 0
    assert counts["kept"] == 1 and counts["gross_rate"] == 0


def test_promotion_within_tolerance_counts_as_unchanged_but_a_daily_correction_does_not() -> None:
    hours = _hours(D1, 0.1)
    hours[0] = (hours[0][0], 0.13)  # 2.43 kWh against a stored 2.40: inside 0.05
    planned, _counts = _plan(hours, [(_midnight(D1), 2.4)], [(_midnight(D1), 0.6)])
    assert _micros(planned.values()) == 600000

    planned, counts = _plan([(_midnight(D1), 2.43)], [(_midnight(D1), 2.4)], [(_midnight(D1), 0.6)])
    assert planned == {_midnight(D1): round(2.43 * 0.25, 6)}
    assert counts["revalued"] == 1


def test_a_real_correction_keeps_the_day_own_effective_rate() -> None:
    stored = [(_midnight(D1), 2.0)]
    planned, counts = _plan(
        _hours(D1, 0.1), stored, [(_midnight(D1), 0.36)], rates={D1: 0.5}, fallback=0.9
    )
    # 0.36 / 2.0 = 0.18 per kWh, never today's gross or configured rate.
    assert {planned[start] for start in expected_hour_starts(D1)} == {0.018}
    assert counts["revalued"] == 1


def test_a_zero_day_stays_zero_until_positive_export_arrives() -> None:
    stored = [(_midnight(D1), 0.0)]
    planned, _counts = _plan(_hours(D1, 0.0), stored, [(_midnight(D1), 0.0)], rates={D1: 0.2})
    assert set(planned.values()) == {0.0} and len(planned) == 24

    planned, counts = _plan([(_midnight(D1), 1.5)], stored, [(_midnight(D1), 0.0)], rates={D1: 0.2})
    assert planned == {_midnight(D1): 0.3}
    assert counts["gross_rate"] == 1

    planned, counts = _plan(_hours(D1, 0.001), stored, [(_midnight(D1), 0.0)], rates={D1: 0.2})
    assert _micros(planned.values()) == 4800
    assert counts["gross_rate"] == 1


def test_a_surviving_compensation_day_keeps_its_rows_while_export_is_repaired() -> None:
    planned, counts = _plan(_hours(D1, 0.1), (), [(_midnight(D1), 0.77)], rates={D1: 0.5})
    assert planned == {_midnight(D1): 0.77}
    assert counts["kept"] == 1


def test_a_compensation_day_without_export_rows_is_left_as_stored() -> None:
    planned, counts = _plan([(_midnight(D2), 1.0)], (), [(_midnight(D1), 0.77)])
    assert planned == {_midnight(D1): 0.77, _midnight(D2): 0.25}
    assert counts["configured_rate"] == 1


@pytest.mark.parametrize(
    ("export", "stored_export", "stored_compensation"),
    [
        # Coverage differs: hourly export against a daily compensation row.
        (_hours(D1, 0.2), _hours(D1, 0.1), [(_midnight(D1), 0.6)]),
        # Matching but incomplete old coverage cannot establish a daily rate.
        (_hours(D1, 0.2), _hours(D1, 0.1)[:-1], _hours(D1, 0.02)[:-1]),
        # A stored negative dollar state.
        ([(_midnight(D1), 9.0)], [(_midnight(D1), 2.0)], [(_midnight(D1), -0.5)]),
        # Dollars on a stored zero-export day cannot be repriced.
        ([(_midnight(D1), 9.0)], [(_midnight(D1), 0.0)], [(_midnight(D1), 0.5)]),
    ],
)
def test_unsupported_corrections_keep_the_prior_valuation(
    export, stored_export, stored_compensation
) -> None:
    planned, counts = _plan(export, stored_export, stored_compensation, rates={D1: 0.5})
    assert planned == dict(stored_compensation)
    assert counts["discrepancy"] == 1


def test_a_promotion_to_zero_export_is_a_quantity_correction() -> None:
    planned, counts = _plan(_hours(D1, 0.0), [(_midnight(D1), 0.01)], [(_midnight(D1), 0.4)])
    assert planned == dict(_hours(D1, 0.0))
    assert counts["revalued"] == 1


# --- published daily history -----------------------------------------------------


def _fixture() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _dated(records: list[dict], base: date) -> list[dict]:
    out = []
    for record in records:
        item = {key: value for key, value in record.items() if key != "days_ago"}
        out.append({"date": (base - timedelta(days=record["days_ago"])).isoformat(), **item})
    return out


async def test_published_history_carries_the_card_field_names(hass: HomeAssistant) -> None:
    """The coordinator publishes exactly the daily fields the card fixture uses."""
    fixture = _fixture()
    base = date(2026, 10, 20)
    sensors = {}
    for index, (name, account) in enumerate(fixture["accounts"].items()):
        expected = _dated(account["history_14d"], base)
        entry = MockConfigEntry(domain=DOMAIN, version=2, unique_id=f"acct{index}", data={})
        entry.add_to_hass(hass)
        coord = PsegDataUpdateCoordinator(hass, _Client(), {}, config_entry=entry)
        # What this entry's recorder settled: every day that has an estimate.
        export_states, dollar_states = {}, {}
        for record in expected:
            if "return_cost" in record:
                start = _midnight(date.fromisoformat(record["date"]))
                export_states[start] = record["return_kwh"]
                dollar_states[start] = record["return_cost"]
        coord._remember_return_valuations(export_states, dollar_states)

        published = [
            {key: value for key, value in record.items() if key != "return_cost"}
            for record in expected
        ]
        coord._annotate_return_cost(published)
        assert published == expected, name
        for record in published:
            keys = set(record)
            assert keys <= set(fixture["fields"]), keys
            assert ("return_cost" in keys) <= ("return_kwh" in keys)

        coord.async_set_updated_data({"history_14d": published, "meter": account["meter"]})
        sensors[name] = PsegElectricityConsumptionSensor(coord, entry)

    solar = sensors["solar"].extra_state_attributes[ATTR_HISTORY_14D]
    plain = sensors["plain"].extra_state_attributes[ATTR_HISTORY_14D]
    assert {key for record in solar for key in record} == set(fixture["fields"])
    assert {key for record in plain for key in record} == {"date", "kwh", "cost"}


async def test_an_estimate_for_another_quantity_is_never_published(hass: HomeAssistant) -> None:
    coord = PsegDataUpdateCoordinator(hass, _Client(), {})
    coord._remember_return_valuations(
        {_midnight(D1): 2.0, _midnight(D2): 0.0, **dict(_hours(D3, 0.1))},
        {_midnight(D1): 0.5, _midnight(D2): 0.0, **dict(_hours(D3, 0.02))},
    )
    history = [
        {"date": "2026-10-01", "kwh": 5.0, "cost": 1.25, "return_kwh": 2.02, "return_cost": 9.0},
        {"date": "2026-10-02", "kwh": 5.0, "cost": 1.25, "return_kwh": 0.0},
        {"date": "2026-10-03", "kwh": 5.0, "cost": 1.25, "return_kwh": 2.41},
        {"date": "2026-10-04", "kwh": 5.0, "cost": 1.25, "return_kwh": 1.0},
        {"date": "2026-10-05", "kwh": 5.0, "cost": 1.25},
    ]
    coord._annotate_return_cost(history)
    assert [record.get("return_cost") for record in history] == [None, 0.0, 0.48, None, None]
    assert "return_cost" not in history[4]


async def test_valuations_are_bounded_and_per_entry(hass: HomeAssistant) -> None:
    one = PsegDataUpdateCoordinator(hass, _Client(), {})
    two = PsegDataUpdateCoordinator(hass, _Client(), {})
    first = date(2026, 1, 1)
    days = [first + timedelta(days=offset) for offset in range(40)]
    one._remember_return_valuations(
        {_midnight(day): 1.0 for day in days}, {_midnight(day): 0.2 for day in days}
    )
    assert sorted(one._return_valuations) == days[-31:]
    assert two._return_valuations == {}
    # A day whose compensation rows do not cover its export rows is forgotten.
    one._remember_return_valuations(dict(_hours(days[-1], 0.1)), {_midnight(days[-1]): 0.5})
    assert days[-1] not in one._return_valuations
