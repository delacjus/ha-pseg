"""Pending journals left on disk replay through the strict metadata resolver.

A real recorder and a real Store file: a legacy two-series journal written by an
earlier release replays under the exact legacy metadata, while a journal naming an
unrecognized statistic writes nothing anywhere and stays on disk unchanged.
"""

from __future__ import annotations

from datetime import UTC, datetime
import functools
import json
from pathlib import Path

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_metadata,
    statistics_during_period,
)
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.pseg.coordinator import PsegDataUpdateCoordinator, PsegStatisticsError

CONSUMPTION_ID = "pseg:m1_energy_consumption"
COST_ID = "pseg:m1_energy_cost"
UNKNOWN_ID = "pseg:m1_gas_consumption"
STORE_KEY = "pseg.statistics.default"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_mock, enable_custom_integrations):
    """Recorder must be set up before hass for these tests."""
    yield


class _Client:
    price_per_kwh = 0.25

    def attach_renewal_admission(self, admission, runtime=None, token=None) -> None:
        self.admission = admission

    def set_expected_meter_ids(self, meter_ids) -> None:
        self.expected_meter_ids = frozenset(meter_ids)

    def pending_confirmed_snapshot(self):
        return None


ENERGY_ROWS = [["2026-10-01T04:00:00+00:00", 10.0, 10.0], ["2026-10-02T04:00:00+00:00", 12.5, 22.5]]
COST_ROWS = [["2026-10-01T04:00:00+00:00", 2.5, 2.5], ["2026-10-02T04:00:00+00:00", 3.13, 5.63]]


def _legacy_store(*statistic_ids: str) -> dict:
    return {
        "version": 2,
        "minor_version": 1,
        "key": STORE_KEY,
        "data": {
            "version": 2,
            "promoted": {},
            "pending": {
                "legacy": {
                    "created_at": "2026-10-03T00:00:00+00:00",
                    "first_start": "2026-10-01T04:00:00+00:00",
                    "series": {
                        sid: [list(row) for row in (COST_ROWS if sid == COST_ID else ENERGY_ROWS)]
                        for sid in statistic_ids
                    },
                    "promoted": {},
                }
            },
        },
    }


def _cold_coordinator(hass: HomeAssistant, disk: Path) -> PsegDataUpdateCoordinator:
    coord = PsegDataUpdateCoordinator(hass, _Client(), {})
    coord._stats_state._store.__dict__["path"] = str(disk)
    return coord


async def _rows(hass: HomeAssistant, statistic_id: str) -> list[tuple[datetime, float, float]]:
    result = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2020, 1, 1, tzinfo=UTC),
        None,
        {statistic_id},
        "hour",
        None,
        {"sum", "state"},
    )
    return [
        (datetime.fromtimestamp(row["start"], UTC), float(row["state"]), float(row["sum"]))
        for row in result.get(statistic_id, [])
    ]


async def _metadata(hass: HomeAssistant, *statistic_ids: str) -> dict:
    found = await get_instance(hass).async_add_executor_job(
        functools.partial(get_metadata, hass, statistic_ids=set(statistic_ids))
    )
    return {sid: meta for sid, (_meta_id, meta) in found.items()}


@pytest.mark.slow
async def test_legacy_journal_on_disk_replays_with_exact_legacy_metadata(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    disk = tmp_path / "pseg.statistics.json"
    disk.write_text(json.dumps(_legacy_store(CONSUMPTION_ID, COST_ID)), encoding="utf-8")
    coord = _cold_coordinator(hass, disk)

    await coord.async_record_statistics(
        [{"date": "2026-10-02", "kwh": 12.5, "cost": 3.13}], meter_id="m1"
    )
    await async_wait_recording_done(hass)

    # The follow-up import agrees with the journal, so the rows are the replay's.
    assert await _rows(hass, CONSUMPTION_ID) == [
        (datetime(2026, 10, 1, 4, tzinfo=UTC), 10.0, 10.0),
        (datetime(2026, 10, 2, 4, tzinfo=UTC), 12.5, 22.5),
    ]
    assert await _rows(hass, COST_ID) == [
        (datetime(2026, 10, 1, 4, tzinfo=UTC), 2.5, 2.5),
        (datetime(2026, 10, 2, 4, tzinfo=UTC), 3.13, 5.63),
    ]
    metadata = await _metadata(hass, CONSUMPTION_ID, COST_ID)
    assert {sid: (m["name"], m["unit_of_measurement"], m["source"]) for sid, m in metadata.items()} == {
        CONSUMPTION_ID: ("PSE&G Electricity Consumption", "kWh", "pseg"),
        COST_ID: ("PSE&G Electricity Cost (Estimated)", "USD", "pseg"),
    }
    assert metadata[CONSUMPTION_ID]["has_sum"] and metadata[COST_ID]["has_sum"]
    assert not coord._stats_state.has_pending()
    assert json.loads(disk.read_text(encoding="utf-8"))["data"]["pending"] == {}


@pytest.mark.slow
async def test_unknown_journal_on_disk_writes_nothing_and_stays_unchanged(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    disk = tmp_path / "pseg.statistics.json"
    disk.write_text(
        json.dumps(_legacy_store(CONSUMPTION_ID, UNKNOWN_ID, COST_ID)), encoding="utf-8"
    )
    before = disk.read_bytes()
    coord = _cold_coordinator(hass, disk)

    with pytest.raises(PsegStatisticsError, match="unrecognized statistic"):
        await coord.async_record_statistics(
            [{"date": "2026-10-05", "kwh": 4.0, "cost": 1.0}], meter_id="m1"
        )
    await async_wait_recording_done(hass)

    for statistic_id in (CONSUMPTION_ID, COST_ID, UNKNOWN_ID):
        assert await _rows(hass, statistic_id) == []
    assert await _metadata(hass, CONSUMPTION_ID, COST_ID, UNKNOWN_ID) == {}
    assert disk.read_bytes() == before
    assert set(coord._stats_state.pending_mutations()) == {"legacy"}


@pytest.mark.slow
async def test_off_hour_later_row_on_disk_writes_neither_series(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """HA rejects a 04:30 UTC start; the consumption rows before it must not land."""
    store = _legacy_store(CONSUMPTION_ID, COST_ID)
    store["data"]["pending"]["legacy"]["series"][COST_ID][1][0] = "2026-10-02T04:30:00+00:00"
    disk = tmp_path / "pseg.statistics.json"
    disk.write_text(json.dumps(store), encoding="utf-8")
    before = disk.read_bytes()
    coord = _cold_coordinator(hass, disk)

    with pytest.raises(PsegStatisticsError, match="malformed"):
        await coord.async_record_statistics(
            [{"date": "2026-10-05", "kwh": 4.0, "cost": 1.0}], meter_id="m1"
        )
    await async_wait_recording_done(hass)

    for statistic_id in (CONSUMPTION_ID, COST_ID):
        assert await _rows(hass, statistic_id) == []
    assert disk.read_bytes() == before
    assert set(coord._stats_state.pending_mutations()) == {"legacy"}


@pytest.mark.slow
async def test_unknown_journal_matching_live_rows_is_never_committed(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """Rows already in the recorder do not let an unresolvable journal clear itself."""
    for statistic_id in (CONSUMPTION_ID, UNKNOWN_ID):
        async_add_external_statistics(
            hass,
            {
                "has_mean": False,
                "mean_type": StatisticMeanType.NONE,
                "has_sum": True,
                "name": statistic_id,
                "source": "pseg",
                "statistic_id": statistic_id,
                "unit_class": "energy",
                "unit_of_measurement": "kWh",
            },
            [
                {"start": datetime.fromisoformat(start), "state": state, "sum": total}
                for start, state, total in ENERGY_ROWS
            ],
        )
    await async_wait_recording_done(hass)
    disk = tmp_path / "pseg.statistics.json"
    disk.write_text(json.dumps(_legacy_store(CONSUMPTION_ID, UNKNOWN_ID)), encoding="utf-8")
    before = disk.read_bytes()
    coord = _cold_coordinator(hass, disk)

    with pytest.raises(PsegStatisticsError, match="unrecognized statistic"):
        await coord.async_record_statistics(
            [{"date": "2026-10-05", "kwh": 4.0, "cost": 1.0}], meter_id="m1"
        )
    await async_wait_recording_done(hass)

    assert disk.read_bytes() == before
    assert set(coord._stats_state.pending_mutations()) == {"legacy"}
    # Nothing new was written behind the refused journal.
    assert len(await _rows(hass, CONSUMPTION_ID)) == 2
    assert await _rows(hass, COST_ID) == []
