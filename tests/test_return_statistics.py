"""Solar export statistic: identity, inputs, plumbing and journal bounds (plan B2).

The recorder behaviour (exact rows, recovery, conflicts, DST) lives in
``tests/stats_suite/test_return_recorder.py``; these fast cases pin the pieces
those rely on without a database.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.recorder.statistics import valid_statistic_id
from homeassistant.components.recorder.tasks import SynchronizeTask
from homeassistant.core import HomeAssistant
from homeassistant.helpers.recorder import DATA_INSTANCE
import pytest

from custom_components.pseg import coordinator as coord_mod
from custom_components.pseg.coordinator import (
    PsegDataUpdateCoordinator,
    _normalise_daily_return,
    _resolve_statistic_metadata,
    _return_compensation_metadata,
    _return_statistic_metadata,
)
from custom_components.pseg.statistics_hourly import (
    expected_hour_starts,
    ny_midnight_utc,
    unreplaceable_days,
)
from custom_components.pseg.statistics_state import MAX_PENDING_ROWS


def test_return_metadata_is_an_account_scoped_energy_sum() -> None:
    metadata = _return_statistic_metadata("m1")
    assert metadata == {
        "has_mean": False,
        "mean_type": coord_mod.StatisticMeanType.NONE,
        "has_sum": True,
        "name": "PSE&G Electricity Returned to Grid",
        "source": "pseg",
        "statistic_id": "pseg:m1_electricity_return",
        "unit_class": "energy",
        "unit_of_measurement": "kWh",
    }
    assert _resolve_statistic_metadata("pseg:m1_electricity_return") == metadata
    assert _resolve_statistic_metadata("pseg:123_electricity_return")["statistic_id"] == (
        "pseg:123_electricity_return"
    )


def test_compensation_metadata_is_an_account_scoped_estimated_usd_sum() -> None:
    metadata = _return_compensation_metadata("m1")
    assert metadata == {
        "has_mean": False,
        "mean_type": coord_mod.StatisticMeanType.NONE,
        "has_sum": True,
        "name": "PSE&G Electricity Return Compensation (Estimated)",
        "source": "pseg",
        "statistic_id": "pseg:m1_electricity_return_compensation",
        "unit_class": None,
        "unit_of_measurement": "USD",
    }
    assert valid_statistic_id(metadata["statistic_id"])
    # The strict replay resolver returns the writer's exact metadata, and the
    # longer compensation suffix never resolves as the kWh export series.
    assert _resolve_statistic_metadata("pseg:m1_electricity_return_compensation") == metadata
    assert _resolve_statistic_metadata("pseg:m1_electricity_return") == (
        _return_statistic_metadata("m1")
    )
    assert _resolve_statistic_metadata("pseg:123_electricity_return_compensation")[
        "statistic_id"
    ] == "pseg:123_electricity_return_compensation"
    # HA's own id rule still applies: an id it would reject never resolves.
    assert not valid_statistic_id("pseg:m1__electricity_return_compensation")
    assert _resolve_statistic_metadata("pseg:m1__electricity_return_compensation") is None


@pytest.mark.parametrize(
    "statistic_id",
    [
        "pseg:electricity_return",
        "pseg:_electricity_return",
        "pseg:m1_electricity_returned",
        "pseg:m1_electricity_return_compensated",
        "pseg:_electricity_return_compensation",
        "pseg:electricity_return_compensation",
    ],
)
def test_upstream_singleton_and_unimplemented_ids_do_not_resolve(statistic_id: str) -> None:
    assert _resolve_statistic_metadata(statistic_id) is None


def test_daily_export_keeps_only_finite_nonnegative_observations() -> None:
    records = [
        {"date": "2026-10-01", "kwh": 1.0, "return_kwh": 2.5},
        {"date": "2026-10-02", "kwh": 1.0, "return_kwh": 0.0},
        {"date": "2026-10-03", "kwh": 1.0},
        {"date": "2026-10-04", "kwh": 1.0, "return_kwh": None},
        {"date": "2026-10-05", "kwh": 1.0, "return_kwh": True},
        {"date": "2026-10-06", "kwh": 1.0, "return_kwh": float("nan")},
        {"date": "2026-10-07", "kwh": 1.0, "return_kwh": float("inf")},
        {"date": "2026-10-08", "kwh": 1.0, "return_kwh": -1.0},
        {"date": "2026-10-09", "kwh": 1.0, "return_kwh": 10**400},
        {"date": "2026-10-10", "kwh": 1.0, "return_kwh": "3.0"},
        {"date": "not-a-date", "kwh": 1.0, "return_kwh": 1.0},
        {"date": "2026-10-12", "kwh": 1.0, "return_kwh": 7},
    ]
    assert _normalise_daily_return(records) == {
        date(2026, 10, 1): 2.5,
        date(2026, 10, 2): 0.0,
        date(2026, 10, 12): 7.0,
    }


def test_export_family_journal_bound_for_a_default_two_year_backfill() -> None:
    """Bound proof for MAX_PENDING_ROWS with export and compensation in one journal.

    An inclusive two-year span fits in one series even at 25 rows per day.
    A two-series journal covering such a tail exceeds the aggregate cap.
    The recorder test exercises that refusal with a reduced cap and verifies
    that neither series was written and the journal was left clear.
    """
    first = date(2024, 11, 29)
    rows = sum(len(expected_hour_starts(first + timedelta(days=offset))) for offset in range(731))
    assert rows == 731 * 24
    assert 731 * 25 < MAX_PENDING_ROWS
    assert 2 * rows > MAX_PENDING_ROWS


class _Client:
    price_per_kwh = 0.25

    def __init__(self, data: dict) -> None:
        self.data = data

    def attach_renewal_admission(self, admission, runtime=None, token=None) -> None:
        self.admission = admission

    def set_expected_meter_ids(self, meter_ids) -> None:
        self.expected_meter_ids = frozenset(meter_ids)

    def pending_confirmed_snapshot(self):
        return None

    def fetch_energy_data(self, days_back: int = 14) -> dict:
        return dict(self.data)

    def _has_valid_meter_read(self, records, meter_ids=None) -> bool:
        return True


def _poll_data(*, solar: bool = True, **extra) -> dict:
    records = [{"date": "2026-10-01", "kwh": 4.0, "cost": 1.0}]
    if solar:
        records[0]["return_kwh"] = 1.5
    return {"meter": "Meter #7", "history_14d": records, "daily_records": records, **extra}


async def test_poll_passes_export_hours_and_leaves_non_solar_calls_unchanged(
    hass: HomeAssistant,
) -> None:
    hours = [{"start": "h", "kwh": 0.1}]
    solar = PsegDataUpdateCoordinator(
        hass,
        _Client(
            _poll_data(
                hourly_records=[{"start": "g"}],
                hourly_granularity="hourly",
                return_hourly_records=hours,
                return_hourly_granularity="hourly",
            )
        ),
        {},
    )
    daily_only = PsegDataUpdateCoordinator(hass, _Client(_poll_data()), {})
    plain = PsegDataUpdateCoordinator(hass, _Client(_poll_data(solar=False)), {})
    with (
        patch.object(solar, "async_record_statistics", AsyncMock()) as solar_record,
        patch.object(daily_only, "async_record_statistics", AsyncMock()) as daily_only_record,
        patch.object(plain, "async_record_statistics", AsyncMock()) as plain_record,
    ):
        await solar._async_update_data()
        await daily_only._async_update_data()
        await plain._async_update_data()

    assert solar_record.await_args.kwargs == {
        "meter_id": "7",
        "hourly_records": [{"start": "g"}],
        "hourly_granularity": "hourly",
        "return_hourly_records": hours,
        "return_hourly_granularity": "hourly",
    }
    # Daily export rides on the records themselves; nothing else changes.
    assert daily_only_record.await_args.args[0][0]["return_kwh"] == 1.5
    assert daily_only_record.await_args.kwargs == {"meter_id": "7"}
    # A non-solar poll makes exactly the pre-export call.
    assert plain_record.await_args.args[0] == [{"date": "2026-10-01", "kwh": 4.0, "cost": 1.0}]
    assert plain_record.await_args.kwargs == {"meter_id": "7"}


async def test_export_failure_is_logged_and_never_fails_the_poll(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    coord = PsegDataUpdateCoordinator(hass, _Client(_poll_data()), {})
    with patch.object(
        coord,
        "_async_record_return_locked",
        AsyncMock(side_effect=coord_mod.PsegStatisticsError("export boom")),
    ), patch.object(coord, "_async_record_statistics_locked", AsyncMock()) as gross:
        data = await coord._async_update_data()

    gross.assert_awaited_once()
    assert data["next_update"]
    assert coord.status == "connected"
    assert "Could not record statistics into LTS: export boom" in caplog.text


async def test_commit_barrier_waits_for_a_task_queued_behind_the_import(
    hass: HomeAssistant,
) -> None:
    """An empty queue (import already taken by the recorder thread) still waits."""
    queued: list[SynchronizeTask] = []
    instance = MagicMock()
    instance.queue_task.side_effect = queued.append
    instance.async_block_till_done = AsyncMock()

    with patch.dict(hass.data, {DATA_INSTANCE: instance}):
        waiter = asyncio.ensure_future(coord_mod._async_wait_for_recorder_commit(hass))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert [type(task) for task in queued] == [SynchronizeTask]
        assert not waiter.done()

        queued[0].future.set_result(None)
        await asyncio.wait_for(waiter, 1)
    instance.async_block_till_done.assert_awaited_once()


def test_unreplaceable_days_are_off_grid_or_stateless_rows() -> None:
    rows = [
        (ny_midnight_utc(date(2026, 10, 1)), 2.0),
        (datetime(2026, 10, 2, 4, 30, tzinfo=UTC), 0.5),
        (ny_midnight_utc(date(2026, 10, 3)), None),
        (datetime(2026, 10, 4, 5, tzinfo=UTC), 0.1),
        (datetime(2026, 10, 5, 4, 0, 1, tzinfo=UTC), 0.1),
    ]
    assert unreplaceable_days(rows) == {date(2026, 10, 2), date(2026, 10, 3), date(2026, 10, 5)}
    assert unreplaceable_days(rows[:1] + rows[3:4]) == set()


async def test_unreplayable_export_mutation_is_refused_before_the_journal(
    hass: HomeAssistant,
) -> None:
    """A mutation HA would reject or that could never verify is never journaled."""
    coord = PsegDataUpdateCoordinator(hass, _Client(_poll_data()), {})
    await coord._stats_state.async_load()
    metadata = _return_statistic_metadata("m1")
    mutation = {
        "created_at": "2026-10-03T00:00:00+00:00",
        "first_start": "2026-10-01T04:00:00+00:00",
        "series": {
            metadata["statistic_id"]: [
                ["2026-10-01T04:00:00+00:00", 2.0, 2.0],
                ["2026-10-01T04:30:00+00:00", 0.5, 2.5],
            ]
        },
        "promoted": {},
    }
    add = MagicMock()
    with (
        patch.object(coord_mod, "async_add_external_statistics", add),
        patch.object(coord._stats_state, "async_begin", AsyncMock()) as begin,
        pytest.raises(coord_mod.PsegStatisticsError, match="export statistics mutation"),
    ):
        await coord._async_apply_family_mutation(mutation, [(metadata, [])], "export")

    begin.assert_not_awaited()
    add.assert_not_called()
    assert not coord._stats_state.has_pending()
