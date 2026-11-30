"""Strict statistic metadata for journal replay.

Replay used to strip known suffixes and treat every non-consumption id as cost, so a
journal naming any other series replayed its rows under the cost name and unit.
The resolver maps recognized suffixes only; anything else is refused before the
first recorder submission and the journal stays pending.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.core import HomeAssistant
import pytest

from custom_components.pseg import coordinator as coord_mod
from custom_components.pseg.coordinator import (
    PsegDataUpdateCoordinator,
    PsegStatisticsError,
    _resolve_statistic_metadata,
    _statistic_metadata,
    build_external_statistics,
)

CONSUMPTION_ID = "pseg:m1_energy_consumption"
COST_ID = "pseg:m1_energy_cost"

# The exact metadata every release since the hourly migration wrote. A pending
# journal from any of them must replay under exactly these values.
LEGACY_CONSUMPTION = {
    "has_mean": False,
    "mean_type": coord_mod.StatisticMeanType.NONE,
    "has_sum": True,
    "name": "PSE&G Electricity Consumption",
    "source": "pseg",
    "statistic_id": CONSUMPTION_ID,
    "unit_class": "energy",
    "unit_of_measurement": "kWh",
}
LEGACY_COST = {
    "has_mean": False,
    "mean_type": coord_mod.StatisticMeanType.NONE,
    "has_sum": True,
    "name": "PSE&G Electricity Cost (Estimated)",
    "source": "pseg",
    "statistic_id": COST_ID,
    "unit_class": None,
    "unit_of_measurement": "USD",
}


class _Client:
    price_per_kwh = 0.25

    def attach_renewal_admission(self, admission, runtime=None, token=None) -> None:
        self.admission = admission

    def set_expected_meter_ids(self, meter_ids) -> None:
        self.expected_meter_ids = frozenset(meter_ids)

    def pending_confirmed_snapshot(self):
        return None


@pytest.fixture
async def coord(hass: HomeAssistant) -> PsegDataUpdateCoordinator:
    return PsegDataUpdateCoordinator(hass, _Client(), {})


def _journal(*statistic_ids: str) -> dict:
    rows = [
        ["2026-10-01T04:00:00+00:00", 10.0, 110.0],
        ["2026-10-02T04:00:00+00:00", 12.5, 122.5],
    ]
    return {
        "created_at": "2026-10-03T00:00:00+00:00",
        "first_start": "2026-10-01T04:00:00+00:00",
        "series": {statistic_id: [list(row) for row in rows] for statistic_id in statistic_ids},
        "promoted": {},
    }


def test_legacy_ids_resolve_to_the_exact_legacy_metadata() -> None:
    assert _resolve_statistic_metadata(CONSUMPTION_ID) == LEGACY_CONSUMPTION
    assert _resolve_statistic_metadata(COST_ID) == LEGACY_COST


@pytest.mark.parametrize(
    "meter_id",
    ["m1", "123456789", "Meter #12345", "electric_meter", "a__b", "meter"],
)
def test_writer_ids_round_trip_through_the_resolver(meter_id: str) -> None:
    """Every id the writer can produce resolves to the writer's own metadata."""
    consumption, _rows, cost, _cost_rows = build_external_statistics([], meter_id)
    assert _resolve_statistic_metadata(consumption["statistic_id"]) == consumption
    assert _resolve_statistic_metadata(cost["statistic_id"]) == cost
    clean = consumption["statistic_id"].removeprefix("pseg:").removesuffix(
        "_energy_consumption"
    )
    assert (consumption, cost) == _statistic_metadata(clean)


@pytest.mark.parametrize(
    "statistic_id",
    [
        "pseg:m1_gas_consumption",
        "pseg:m1_energy_unknown",
        "pseg:m1_energy_cost_extra",
        "pseg:m1_energy_consumption ",
        "other:m1_energy_cost",
        "m1_energy_cost",
        "pseg:_energy_cost",
        "pseg:energy_cost",
        "pseg:M1_energy_cost",
        "pseg:m 1_energy_consumption",
        "pseg:m-1_energy_consumption",
        "pseg:",
        "",
        None,
        42,
    ],
)
def test_unknown_ids_never_resolve(statistic_id: object) -> None:
    assert _resolve_statistic_metadata(statistic_id) is None


async def test_legacy_two_series_journal_replays_with_exact_metadata(coord) -> None:
    add = MagicMock()
    with (
        patch.object(coord_mod, "async_add_external_statistics", add),
        patch.object(coord_mod, "_async_wait_for_recorder_commit", AsyncMock()),
    ):
        await coord._async_replay_mutation(_journal(CONSUMPTION_ID, COST_ID))

    assert [call.args[1] for call in add.call_args_list] == [LEGACY_CONSUMPTION, LEGACY_COST]
    expected_rows = [
        {"start": datetime(2026, 10, 1, 4, tzinfo=UTC), "state": 10.0, "sum": 110.0},
        {"start": datetime(2026, 10, 2, 4, tzinfo=UTC), "state": 12.5, "sum": 122.5},
    ]
    assert [call.args[2] for call in add.call_args_list] == [expected_rows, expected_rows]


@pytest.mark.parametrize(
    "unknown_id",
    ["pseg:m1_gas_consumption", "other:m1_energy_cost", "pseg:M1_energy_cost"],
)
async def test_unknown_series_replays_nothing(coord, unknown_id: str) -> None:
    """A known series listed before the unknown one is not submitted either."""
    add = MagicMock()
    wait = AsyncMock()
    with (
        patch.object(coord_mod, "async_add_external_statistics", add),
        patch.object(coord_mod, "_async_wait_for_recorder_commit", wait),
        pytest.raises(PsegStatisticsError, match="unrecognized statistic"),
    ):
        await coord._async_replay_mutation(_journal(CONSUMPTION_ID, unknown_id, COST_ID))

    add.assert_not_called()
    wait.assert_not_called()


@pytest.mark.parametrize(
    "bad_row",
    [["not-a-date", 1.0, 2.0], ["2026-10-01T04:00:00+00:00", "x", 2.0], ["2026-10-01"]],
)
async def test_malformed_later_series_replays_nothing(coord, bad_row: list) -> None:
    mutation = _journal(CONSUMPTION_ID, COST_ID)
    mutation["series"][COST_ID].append(bad_row)
    add = MagicMock()
    with (
        patch.object(coord_mod, "async_add_external_statistics", add),
        patch.object(coord_mod, "_async_wait_for_recorder_commit", AsyncMock()),
        pytest.raises((TypeError, ValueError)),
    ):
        await coord._async_replay_mutation(mutation)

    add.assert_not_called()


async def test_unknown_pending_journal_blocks_new_imports_and_is_retained(coord) -> None:
    """Recovery refuses the unknown journal and no new rows are written behind it."""
    await coord._stats_state.async_load()
    coord._stats_state._data["pending"]["legacy"] = _journal(
        CONSUMPTION_ID, "pseg:m1_gas_consumption"
    )
    add = MagicMock()
    with (
        patch.object(coord_mod, "async_add_external_statistics", add),
        patch.object(coord_mod, "_async_wait_for_recorder_commit", AsyncMock()),
        patch.object(coord_mod, "_async_get_series_with_sums", AsyncMock(return_value=[])),
        patch.object(coord._stats_state, "async_wait_durable", AsyncMock(return_value=True)),
        pytest.raises(PsegStatisticsError, match="unrecognized statistic"),
    ):
        await coord.async_record_statistics(
            [{"date": "2026-10-05", "kwh": 4.0, "cost": 1.0}], meter_id="m1"
        )

    add.assert_not_called()
    assert set(coord._stats_state.pending_mutations()) == {"legacy"}
