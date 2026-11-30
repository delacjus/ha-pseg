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
    ["m1", "123456789", "Meter #12345", "electric_meter", "meter"],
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
        "pseg:m__1_energy_cost",
        "pseg:m__1_electricity_return",
        "pseg:",
        "",
        None,
        42,
    ],
)
def test_unknown_ids_never_resolve(statistic_id: object) -> None:
    assert _resolve_statistic_metadata(statistic_id) is None


def test_ids_home_assistant_would_reject_never_resolve() -> None:
    """A meter id that cleans to a double underscore gives an id HA refuses at import.

    The gross writer could never have stored such a series, so replay must refuse it
    before queueing any other series of the same mutation.
    """
    consumption, _rows, cost, _cost_rows = build_external_statistics([], "a__b")
    assert consumption["statistic_id"] == "pseg:a__b_energy_consumption"
    assert _resolve_statistic_metadata(consumption["statistic_id"]) is None
    assert _resolve_statistic_metadata(cost["statistic_id"]) is None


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
    [
        "pseg:m1_gas_consumption",
        "other:m1_energy_cost",
        "pseg:M1_energy_cost",
        "pseg:m__1_energy_cost",
    ],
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
    [
        pytest.param(["not-a-date", 1.0, 2.0], id="bad_date"),
        pytest.param(["2026-10-03T04:00:00+00:00", "x", 2.0], id="text_state"),
        pytest.param(["2026-10-01"], id="short_row"),
        pytest.param(["2026-10-03T04:00:00+00:00", 1.0, 2.0, 3.0], id="long_row"),
        pytest.param("2026-10-03T04:00:00+00:00", id="not_a_row"),
        # HA accepts only hour starts: this one made it reject cost after the
        # consumption rows were already queued.
        pytest.param(["2026-10-02T04:30:00+00:00", 1.0, 2.0], id="off_hour_utc"),
        # On the hour locally, 04:30 in UTC: still not a UTC hour start.
        pytest.param(["2026-10-02T10:00:00+05:30", 1.0, 2.0], id="off_hour_offset"),
        pytest.param(["2026-10-03T04:00:00", 1.0, 2.0], id="naive_start"),
        pytest.param(["2026-10-03T04:00:00+00:00", float("nan"), 2.0], id="nan_state"),
        pytest.param(["2026-10-03T04:00:00+00:00", 1.0, float("inf")], id="inf_sum"),
        pytest.param(["2026-10-03T04:00:00+00:00", None, 2.0], id="null_state"),
        pytest.param(["2026-10-03T04:00:00+00:00", True, 2.0], id="bool_state"),
        pytest.param(["2026-10-02T04:00:00+00:00", 1.0, 2.0], id="duplicate_start"),
        pytest.param(["2026-09-30T04:00:00+00:00", 1.0, 2.0], id="before_first_start"),
    ],
)
async def test_malformed_later_series_replays_nothing(coord, bad_row: list) -> None:
    mutation = _journal(CONSUMPTION_ID, COST_ID)
    mutation["series"][COST_ID].append(bad_row)
    add = MagicMock()
    with (
        patch.object(coord_mod, "async_add_external_statistics", add),
        patch.object(coord_mod, "_async_wait_for_recorder_commit", AsyncMock()),
        pytest.raises(PsegStatisticsError, match="malformed"),
    ):
        await coord._async_replay_mutation(mutation)

    add.assert_not_called()


@pytest.mark.parametrize(
    "first_start",
    [None, "", "not-a-date", "2026-10-01T04:00:00", 1790827200],
)
async def test_malformed_mutation_window_replays_nothing(coord, first_start: object) -> None:
    mutation = _journal(CONSUMPTION_ID, COST_ID)
    mutation["first_start"] = first_start
    add = MagicMock()
    with (
        patch.object(coord_mod, "async_add_external_statistics", add),
        patch.object(coord_mod, "_async_wait_for_recorder_commit", AsyncMock()),
        pytest.raises(PsegStatisticsError, match="malformed"),
    ):
        await coord._async_replay_mutation(mutation)

    add.assert_not_called()


async def test_empty_later_series_replays_nothing(coord) -> None:
    mutation = _journal(CONSUMPTION_ID, COST_ID)
    mutation["series"][COST_ID] = []
    add = MagicMock()
    with (
        patch.object(coord_mod, "async_add_external_statistics", add),
        patch.object(coord_mod, "_async_wait_for_recorder_commit", AsyncMock()),
        pytest.raises(PsegStatisticsError, match="malformed"),
    ):
        await coord._async_replay_mutation(mutation)

    add.assert_not_called()


async def test_unknown_series_whose_live_rows_match_is_never_committed(coord) -> None:
    """The matches-live shortcut must not clear a journal the resolver refuses."""
    await coord._stats_state.async_load()
    coord._stats_state._data["pending"]["legacy"] = _journal(
        CONSUMPTION_ID, "pseg:m1_gas_consumption"
    )
    live = [
        (datetime(2026, 10, 1, 4, tzinfo=UTC), 10.0, 110.0),
        (datetime(2026, 10, 2, 4, tzinfo=UTC), 12.5, 122.5),
    ]
    add = MagicMock()
    read = AsyncMock(return_value=live)
    with (
        patch.object(coord_mod, "async_add_external_statistics", add),
        patch.object(coord_mod, "_async_wait_for_recorder_commit", AsyncMock()),
        patch.object(coord_mod, "_async_get_series_with_sums", read),
        patch.object(coord._stats_state, "async_wait_durable", AsyncMock(return_value=True)),
        patch.object(coord._stats_state, "async_commit", AsyncMock()) as commit,
        pytest.raises(PsegStatisticsError, match="unrecognized statistic"),
    ):
        await coord._async_recover_pending()

    read.assert_not_awaited()
    add.assert_not_called()
    commit.assert_not_awaited()
    assert set(coord._stats_state.pending_mutations()) == {"legacy"}


async def test_one_malformed_pending_mutation_blocks_reading_or_replaying_any(coord) -> None:
    """Every pending mutation is validated before the first readback or write."""
    await coord._stats_state.async_load()
    bad = _journal(CONSUMPTION_ID, COST_ID)
    bad["series"][COST_ID].append(["2026-10-02T04:30:00+00:00", 1.0, 2.0])
    coord._stats_state._data["pending"]["good"] = _journal(CONSUMPTION_ID, COST_ID)
    coord._stats_state._data["pending"]["bad"] = bad
    add = MagicMock()
    read = AsyncMock(return_value=[])
    with (
        patch.object(coord_mod, "async_add_external_statistics", add),
        patch.object(coord_mod, "_async_wait_for_recorder_commit", AsyncMock()),
        patch.object(coord_mod, "_async_get_series_with_sums", read),
        patch.object(coord._stats_state, "async_wait_durable", AsyncMock(return_value=True)),
        pytest.raises(PsegStatisticsError, match="malformed"),
    ):
        await coord._async_recover_pending()

    read.assert_not_awaited()
    add.assert_not_called()
    assert set(coord._stats_state.pending_mutations()) == {"good", "bad"}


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
