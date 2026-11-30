"""Estimated export compensation against the real recorder (plan B3).

``pseg:<meter>_electricity_return_compensation`` (USD, cumulative) values each
export day at that day's estimated import rate, read from this entry's stored
gross consumption/cost states before the same run's gross write, else at the
configured rate captured once for the import. A valued day keeps its valuation.
Export and compensation share one journal mutation; these cases assert exact
rows and sums, recovery of either series alone, and that gross never moves.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone
import functools
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_metadata,
    statistics_during_period,
)
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.pseg import coordinator as coord_mod
from custom_components.pseg.const import ATTR_HISTORY_14D, DOMAIN
from custom_components.pseg.coordinator import (
    PsegDataUpdateCoordinator,
    PsegStatisticsError,
    _return_compensation_metadata,
    _statistic_metadata,
)
from custom_components.pseg.sensor import PsegElectricityConsumptionSensor
from custom_components.pseg.statistics_hourly import (
    expected_hour_starts,
    ny_day_of,
    ny_midnight_utc,
)

CONSUMPTION_ID = "pseg:m1_energy_consumption"
COST_ID = "pseg:m1_energy_cost"
RETURN_ID = "pseg:m1_electricity_return"
COMPENSATION_ID = "pseg:m1_electricity_return_compensation"
STORE_KEY = "pseg.statistics.default"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_mock, enable_custom_integrations):
    """Recorder must be set up before hass for these tests."""
    yield


class _Client:
    def __init__(self, price: float = 0.25) -> None:
        self.price_per_kwh = price

    def attach_renewal_admission(self, admission, runtime=None, token=None) -> None:
        self.admission = admission

    def set_expected_meter_ids(self, meter_ids) -> None:
        self.expected_meter_ids = frozenset(meter_ids)

    def pending_confirmed_snapshot(self):
        return None


def _coord(hass: HomeAssistant, price: float = 0.25) -> PsegDataUpdateCoordinator:
    return PsegDataUpdateCoordinator(hass, _Client(price), {})


def _rec(day: str, kwh: float, ret: float | None, price: float) -> dict:
    record = {"date": day, "kwh": kwh, "cost": round(kwh * price, 2)}
    if ret is not None:
        record["return_kwh"] = ret
    return record


def _hours(day: str, kwh: float) -> list[dict]:
    """One canonical, label-proven New York day of hourly points."""
    return [
        {
            "start": start,
            "kwh": kwh,
            "label": None,
            "label_ok": True,
            "interval_ok": True,
            "interval_reason": None,
        }
        for start in expected_hour_starts(date.fromisoformat(day))
    ]


def _midnight(day: str) -> datetime:
    return ny_midnight_utc(date.fromisoformat(day))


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
    return sorted(
        (datetime.fromtimestamp(row["start"], UTC), float(row["state"]), float(row["sum"]))
        for row in result.get(statistic_id, [])
    )


def _on(rows: list[tuple[datetime, float, float]], day: str) -> list[tuple[datetime, float, float]]:
    return [row for row in rows if ny_day_of(row[0]) == date.fromisoformat(day)]


def _daily(values: list[tuple[str, float]], prior: float = 0.0) -> list[tuple]:
    rows, running = [], prior
    for day, value in values:
        running = round(running + value, 6)
        rows.append((_midnight(day), value, running))
    return rows


def _day_total(rows: list[tuple[datetime, float, float]], day: str) -> float:
    return round(sum(state for _, state, _ in _on(rows, day)), 6)


class _WriteSpy:
    def __init__(self) -> None:
        self.real = coord_mod.async_add_external_statistics
        self.ids: list[str] = []

    def __call__(self, hass_arg, metadata, stats) -> None:
        self.ids.append(metadata["statistic_id"])
        self.real(hass_arg, metadata, stats)


def _sums_chain(rows: list[tuple[datetime, float, float]]) -> None:
    running = 0.0
    for _start, state, total in rows:
        running = round(running + state, 6)
        assert total == pytest.approx(running, abs=1e-6)


@pytest.mark.slow
async def test_compensation_metadata_and_historical_daily_and_hourly_rates(hass) -> None:
    # Gross imported over time at three different rates, one day promoted hourly.
    coord = _coord(hass, 0.10)
    await coord.async_record_statistics([_rec("2026-10-01", 10.0, None, 0.10)], meter_id="m1")
    coord.client.price_per_kwh = 0.20
    await coord.async_record_statistics([_rec("2026-10-02", 10.0, None, 0.20)], meter_id="m1")
    coord.client.price_per_kwh = 0.30
    await coord.async_record_statistics(
        [_rec("2026-10-03", 12.0, None, 0.30)],
        meter_id="m1",
        hourly_records=_hours("2026-10-03", 0.5),
        hourly_granularity="hourly",
    )
    await async_wait_recording_done(hass)
    assert len(_on(await _rows(hass, CONSUMPTION_ID), "2026-10-03")) == 24

    # Export arrives later, while the configured rate is now 0.40.
    coord.client.price_per_kwh = 0.40
    records = [
        _rec("2026-10-01", 10.0, 2.0, 0.10),
        _rec("2026-10-02", 10.0, 3.0, 0.20),
        _rec("2026-10-03", 12.0, 4.0, 0.30),
        _rec("2026-10-04", 5.0, 1.0, 0.40),
    ]
    records[0]["cost"], records[1]["cost"], records[2]["cost"] = 1.0, 2.0, 3.6
    await coord.async_record_statistics(records, meter_id="m1")
    await async_wait_recording_done(hass)

    found = await get_instance(hass).async_add_executor_job(
        functools.partial(get_metadata, hass, statistic_ids={COMPENSATION_ID})
    )
    meta = found[COMPENSATION_ID][1]
    assert (
        meta["name"],
        meta["unit_of_measurement"],
        meta["unit_class"],
        meta["source"],
        meta["has_sum"],
        meta["has_mean"],
    ) == ("PSE&G Electricity Return Compensation (Estimated)", "USD", None, "pseg", True, False)
    # 10-01 at 0.10, 10-02 at 0.20, 10-03 at 0.30 (hourly gross), 10-04 configured 0.40.
    assert await _rows(hass, COMPENSATION_ID) == _daily(
        [("2026-10-01", 0.2), ("2026-10-02", 0.6), ("2026-10-03", 1.2), ("2026-10-04", 0.4)]
    )
    assert await _rows(hass, RETURN_ID) == _daily(
        [("2026-10-01", 2.0), ("2026-10-02", 3.0), ("2026-10-03", 4.0), ("2026-10-04", 1.0)]
    )
    assert not coord._stats_state.has_pending()


@pytest.mark.slow
async def test_backfill_that_re_estimates_gross_cost_keeps_the_historical_rate(hass) -> None:
    coord = _coord(hass, 0.10)
    old = [_rec(f"2026-10-0{n}", 10.0, None, 0.10) for n in (1, 2)]
    await coord.async_record_statistics(old, meter_id="m1")
    await async_wait_recording_done(hass)
    assert await _rows(hass, COST_ID) == _daily([("2026-10-01", 1.0), ("2026-10-02", 1.0)])

    # The backfill's records carry today's estimate; its gross write replaces
    # the stored cost in the same run that first values the export.
    coord.client.price_per_kwh = 0.30
    backfill = [_rec(f"2026-10-0{n}", 10.0, 5.0, 0.30) for n in (1, 2, 3)]
    await coord.async_record_statistics(backfill, meter_id="m1")
    await async_wait_recording_done(hass)

    assert await _rows(hass, COST_ID) == _daily(
        [("2026-10-01", 3.0), ("2026-10-02", 3.0), ("2026-10-03", 3.0)]
    )
    assert await _rows(hass, COMPENSATION_ID) == _daily(
        [("2026-10-01", 0.5), ("2026-10-02", 0.5), ("2026-10-03", 1.5)]
    )

    # Repeating it, and a later rate change, never move valued days.
    coord.client.price_per_kwh = 0.90
    spy = _WriteSpy()
    with patch.object(coord_mod, "async_add_external_statistics", spy):
        await coord.async_record_statistics(
            [_rec(f"2026-10-0{n}", 10.0, 5.0, 0.30) for n in (1, 2, 3)], meter_id="m1"
        )
    assert spy.ids == []
    await coord.async_record_statistics(
        [_rec("2026-10-04", 10.0, 1.0, 0.90), _rec("2026-10-05", 10.0, 2.0, 0.90)],
        meter_id="m1",
    )
    await async_wait_recording_done(hass)
    compensation = await _rows(hass, COMPENSATION_ID)
    assert [state for _, state, _ in compensation] == [0.5, 0.5, 1.5, 0.9, 1.8]
    _sums_chain(compensation)


@pytest.mark.slow
async def test_a_real_correction_keeps_the_day_own_rate_and_rechains_later_days(hass) -> None:
    coord = _coord(hass, 0.20)
    first = [_rec(f"2026-10-0{n}", 10.0, 2.0, 0.20) for n in (1, 2, 3)]
    await coord.async_record_statistics(first, meter_id="m1")
    await async_wait_recording_done(hass)
    assert [state for _, state, _ in await _rows(hass, COMPENSATION_ID)] == [0.4, 0.4, 0.4]

    coord.client.price_per_kwh = 0.50
    corrected = [_rec(f"2026-10-0{n}", 10.0, 2.0, 0.50) for n in (1, 2, 3)]
    corrected[0]["return_kwh"] = 3.0
    await coord.async_record_statistics(corrected, meter_id="m1")
    await async_wait_recording_done(hass)

    # 10-01 corrected at its own 0.20/kWh; later days keep 0.40 and re-chain.
    assert await _rows(hass, COMPENSATION_ID) == _daily(
        [("2026-10-01", 0.6), ("2026-10-02", 0.4), ("2026-10-03", 0.4)]
    )


@pytest.mark.slow
@pytest.mark.parametrize("time_zone", ["US/Pacific", "Europe/Berlin"])
@pytest.mark.parametrize(("day", "hours"), [("2026-10-20", 24), ("2026-03-08", 23), ("2026-11-02", 24)])
async def test_promotion_keeps_the_exact_dollar_total_and_rechains_later_rows(
    hass, time_zone, day, hours
) -> None:
    await hass.config.async_set_time_zone(time_zone)
    coord = _coord(hass, 0.17)
    after = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    total = round(0.1 * hours, 6)
    await coord.async_record_statistics(
        [_rec(day, 10.0, total, 0.17), _rec(after, 10.0, 1.0, 0.17)], meter_id="m1"
    )
    await async_wait_recording_done(hass)
    stored = _day_total(await _rows(hass, COMPENSATION_ID), day)
    assert stored == round(total * 0.17, 6)

    coord.client.price_per_kwh = 0.33
    await coord.async_record_statistics(
        [_rec(day, 10.0, total, 0.33), _rec(after, 10.0, 1.0, 0.33)],
        meter_id="m1",
        return_hourly_records=_hours(day, 0.1),
        return_hourly_granularity="hourly",
    )
    await async_wait_recording_done(hass)

    compensation = await _rows(hass, COMPENSATION_ID)
    promoted = _on(compensation, day)
    assert [start for start, _, _ in promoted] == expected_hour_starts(date.fromisoformat(day))
    assert len(promoted) == hours
    assert sum(round(state * 1_000_000) for _, state, _ in promoted) == round(stored * 1_000_000)
    assert _on(compensation, after) == [
        (_midnight(after), 0.17, pytest.approx(round(stored + 0.17, 6), abs=1e-9))
    ]
    _sums_chain(compensation)
    assert [start for start, _, _ in _on(await _rows(hass, RETURN_ID), day)] == [
        start for start, _, _ in promoted
    ]


async def _seed(hass: HomeAssistant, metadata, rows: list[tuple[datetime, float]]) -> None:
    stats, running = [], 0.0
    for start, state in rows:
        running = round(running + state, 6)
        stats.append({"start": start, "state": state, "sum": running})
    async_add_external_statistics(hass, metadata, stats)
    await async_wait_recording_done(hass)


@pytest.mark.slow
@pytest.mark.parametrize(
    "shape",
    ["mismatched", "partial_hourly", "zero_cents", "zero_kwh_net_export"],
)
async def test_unusable_gross_evidence_falls_back_to_the_configured_rate(hass, shape) -> None:
    consumption_meta, cost_meta = _statistic_metadata("m1")
    day = "2026-10-05"
    hours = expected_hour_starts(date.fromisoformat(day))
    if shape == "mismatched":
        await _seed(hass, consumption_meta, [(_midnight(day), 12.0)])
        await _seed(hass, cost_meta, [(start, 0.5) for start in hours])
    elif shape == "partial_hourly":
        await _seed(hass, consumption_meta, [(start, 0.5) for start in hours[:-2]])
        await _seed(hass, cost_meta, [(start, 0.5) for start in hours[:-2]])
    elif shape == "zero_cents":
        await _seed(hass, consumption_meta, [(_midnight(day), 0.01)])
        await _seed(hass, cost_meta, [(_midnight(day), 0.0)])
    else:
        await _seed(hass, consumption_meta, [(_midnight(day), 0.0)])
        await _seed(hass, cost_meta, [(_midnight(day), 0.0)])

    coord = _coord(hass, 0.33)
    record = _rec(day, 0.0 if shape == "zero_kwh_net_export" else 12.0, 6.0, 0.33)
    # Gross is not re-imported here so the seeded evidence stays exactly as built.
    with patch.object(coord, "_async_record_statistics_locked", AsyncMock()):
        await coord.async_record_statistics([record], meter_id="m1")
    await async_wait_recording_done(hass)
    assert await _rows(hass, COMPENSATION_ID) == _daily([(day, 1.98)])


@pytest.mark.slow
async def test_a_configured_zero_rate_prices_zero_and_stays_zero(hass) -> None:
    coord = _coord(hass, 0.0)
    await coord.async_record_statistics(
        [_rec("2026-10-01", 0.0, 7.5, 0.0), _rec("2026-10-02", 4.0, 1.0, 0.0)], meter_id="m1"
    )
    await async_wait_recording_done(hass)
    assert await _rows(hass, COMPENSATION_ID) == _daily([("2026-10-01", 0.0), ("2026-10-02", 0.0)])
    assert await _rows(hass, RETURN_ID) == _daily([("2026-10-01", 7.5), ("2026-10-02", 1.0)])

    coord.client.price_per_kwh = 0.25
    spy = _WriteSpy()
    with patch.object(coord_mod, "async_add_external_statistics", spy):
        await coord.async_record_statistics(
            [_rec("2026-10-01", 0.0, 7.5, 0.25), _rec("2026-10-02", 4.0, 1.0, 0.25)],
            meter_id="m1",
        )
    # Gross cost changes with the new rate; the valued zero estimate does not.
    assert spy.ids == [CONSUMPTION_ID, COST_ID]
    assert await _rows(hass, COMPENSATION_ID) == _daily([("2026-10-01", 0.0), ("2026-10-02", 0.0)])


@pytest.mark.slow
async def test_the_configured_fallback_is_sanitized_and_captured_once(hass) -> None:
    coord = _coord(hass, float("nan"))
    real_get = coord_mod._async_get_stats_from

    async def change_rate_during_read(hass_arg, statistic_id, start):
        coord.client.price_per_kwh = 0.99
        return await real_get(hass_arg, statistic_id, start)

    with patch.object(coord_mod, "_async_get_stats_from", change_rate_during_read):
        await coord.async_record_statistics(
            [_rec(f"2026-10-0{n}", 10.0, 2.0, 0.99) for n in (1, 2)], meter_id="m1"
        )
    expected = 2.0 * coord_mod.DEFAULT_PRICE_PER_KWH
    assert await _rows(hass, COMPENSATION_ID) == _daily(
        [("2026-10-01", expected), ("2026-10-02", expected)]
    )


@pytest.mark.slow
async def test_cost_evidence_and_record_cost_never_feed_the_valuation(hass) -> None:
    entry = MockConfigEntry(domain=DOMAIN, version=2, unique_id="m1", data={})
    entry.add_to_hass(hass)
    coord = PsegDataUpdateCoordinator(hass, _Client(0.25), {}, config_entry=entry)
    coord.cost_store = MagicMock()
    record = _rec("2026-10-01", 10.0, 4.0, 0.25)
    # A dollar figure riding on the record (as a portal cost would) is ignored.
    record["cost"] = 9.99
    record["cost_evidence"] = {"status": "captured", "dollars": 7.77}
    await coord.async_record_statistics([record], meter_id="m1")
    await async_wait_recording_done(hass)

    assert coord.cost_store.mock_calls == []
    assert await _rows(hass, COMPENSATION_ID) == _daily([("2026-10-01", 1.0)])
    # The gross pair itself still imports the record's own estimate.
    assert await _rows(hass, COST_ID) == _daily([("2026-10-01", 9.99)])


@pytest.mark.slow
async def test_a_rate_snapshot_read_error_refuses_export_and_never_blocks_gross(hass) -> None:
    coord = _coord(hass, 0.25)
    real_get = coord_mod._async_get_stats_from
    calls: list[str] = []

    async def fail_first_gross_read(hass_arg, statistic_id, start):
        calls.append(statistic_id)
        if len(calls) == 1:
            raise PsegStatisticsError("recorder read failed")
        return await real_get(hass_arg, statistic_id, start)

    with (
        patch.object(coord_mod, "_async_get_stats_from", fail_first_gross_read),
        pytest.raises(PsegStatisticsError, match="price export compensation"),
    ):
        await coord.async_record_statistics([_rec("2026-10-01", 10.0, 2.0, 0.25)], meter_id="m1")
    await async_wait_recording_done(hass)

    assert calls[0] == CONSUMPTION_ID
    assert await _rows(hass, CONSUMPTION_ID) == _daily([("2026-10-01", 10.0)])
    assert await _rows(hass, RETURN_ID) == []
    assert await _rows(hass, COMPENSATION_ID) == []
    assert not coord._stats_state.has_pending()

    await coord.async_record_statistics([_rec("2026-10-01", 10.0, 2.0, 0.25)], meter_id="m1")
    await async_wait_recording_done(hass)
    assert await _rows(hass, COMPENSATION_ID) == _daily([("2026-10-01", 0.5)])


def _store(series: dict[str, list[list]]) -> dict:
    return {
        "version": 2,
        "minor_version": 1,
        "key": STORE_KEY,
        "data": {
            "version": 2,
            "promoted": {},
            "pending": {
                "solar": {
                    "created_at": "2026-10-03T00:00:00+00:00",
                    "first_start": "2026-10-01T04:00:00+00:00",
                    "series": series,
                    "promoted": {},
                }
            },
        },
    }


EXPORT_ROWS = [["2026-10-01T04:00:00+00:00", 2.0, 2.0], ["2026-10-02T04:00:00+00:00", 3.0, 5.0]]
DOLLAR_ROWS = [["2026-10-01T04:00:00+00:00", 0.36, 0.36], ["2026-10-02T04:00:00+00:00", 0.54, 0.9]]


@pytest.mark.slow
@pytest.mark.parametrize(
    "series",
    [{RETURN_ID: EXPORT_ROWS}, {COMPENSATION_ID: DOLLAR_ROWS}, {RETURN_ID: EXPORT_ROWS, COMPENSATION_ID: DOLLAR_ROWS}],
    ids=["export_only", "compensation_only", "both"],
)
async def test_a_pending_export_family_journal_replays_after_restart(
    hass, tmp_path: Path, series
) -> None:
    disk = tmp_path / "pseg.statistics.json"
    disk.write_text(json.dumps(_store(series)), encoding="utf-8")
    coord = _coord(hass, 0.25)
    coord._stats_state._store.__dict__["path"] = str(disk)
    spy = _WriteSpy()
    with patch.object(coord_mod, "async_add_external_statistics", spy):
        # A gross-only poll: recovery settles the solar journal first.
        await coord.async_record_statistics([_rec("2026-10-05", 10.0, None, 0.25)], meter_id="m1")
    await async_wait_recording_done(hass)

    assert spy.ids == [*series, CONSUMPTION_ID, COST_ID]
    expected = {RETURN_ID: EXPORT_ROWS, COMPENSATION_ID: DOLLAR_ROWS}
    for statistic_id in (RETURN_ID, COMPENSATION_ID):
        want = [
            (datetime.fromisoformat(start), state, total)
            for start, state, total in expected[statistic_id]
        ]
        assert await _rows(hass, statistic_id) == (want if statistic_id in series else [])
    assert json.loads(disk.read_text(encoding="utf-8"))["data"]["pending"] == {}
    found = await get_instance(hass).async_add_executor_job(
        functools.partial(get_metadata, hass, statistic_ids=set(series))
    )
    if COMPENSATION_ID in series:
        assert found[COMPENSATION_ID][1]["unit_of_measurement"] == "USD"
        assert found[COMPENSATION_ID][1]["name"] == _return_compensation_metadata("m1")["name"]


@pytest.mark.slow
async def test_the_rate_snapshot_reads_gross_rows_settled_by_recovery(hass, tmp_path: Path) -> None:
    """A gross journal still pending at startup prices export once it is replayed."""
    disk = tmp_path / "pseg.statistics.json"
    disk.write_text(
        json.dumps(
            _store(
                {
                    CONSUMPTION_ID: [["2026-10-01T04:00:00+00:00", 10.0, 10.0]],
                    COST_ID: [["2026-10-01T04:00:00+00:00", 1.0, 1.0]],
                }
            )
        ),
        encoding="utf-8",
    )
    coord = _coord(hass, 0.25)
    coord._stats_state._store.__dict__["path"] = str(disk)
    record = _rec("2026-10-01", 10.0, 2.0, 0.10)
    await coord.async_record_statistics([record], meter_id="m1")
    await async_wait_recording_done(hass)

    # 2 kWh at the replayed day's 0.10/kWh, never the configured 0.25.
    assert await _rows(hass, COMPENSATION_ID) == _daily([("2026-10-01", 0.2)])
    assert await _rows(hass, COST_ID) == _daily([("2026-10-01", 1.0)])
    assert json.loads(disk.read_text(encoding="utf-8"))["data"]["pending"] == {}


@pytest.mark.slow
async def test_a_failed_compensation_commit_replays_without_doubling(hass, tmp_path: Path) -> None:
    disk = tmp_path / "pseg.statistics.json"
    first = _coord(hass, 0.25)
    first._stats_state._store.__dict__["path"] = str(disk)
    real_add = coord_mod.async_add_external_statistics

    def drop_compensation(hass_arg, metadata, stats) -> None:
        if metadata["statistic_id"] != COMPENSATION_ID:
            real_add(hass_arg, metadata, stats)

    records = [_rec(f"2026-10-0{n}", 10.0, 2.0, 0.25) for n in (1, 2)]
    with (
        patch.object(coord_mod, "async_add_external_statistics", drop_compensation),
        pytest.raises(PsegStatisticsError, match="did not persist the export"),
    ):
        await first.async_record_statistics(records, meter_id="m1")
    await async_wait_recording_done(hass)
    assert await _rows(hass, COMPENSATION_ID) == []
    assert len(await _rows(hass, RETURN_ID)) == 2

    first.stop_keepalive()
    hass.data[f"{DOMAIN}_statistics_runtimes"].pop("default", None)
    cold = _coord(hass, 0.80)
    cold._stats_state._store.__dict__["path"] = str(disk)
    await cold.async_record_statistics(records, meter_id="m1")
    await async_wait_recording_done(hass)

    # The journaled valuation (configured 0.25 at the time) replays, not today's.
    assert await _rows(hass, COMPENSATION_ID) == _daily([("2026-10-01", 0.5), ("2026-10-02", 0.5)])
    assert await _rows(hass, RETURN_ID) == _daily([("2026-10-01", 2.0), ("2026-10-02", 2.0)])
    assert json.loads(disk.read_text(encoding="utf-8"))["data"]["pending"] == {}


KOLKATA = timezone(timedelta(hours=5, minutes=30))


@pytest.mark.slow
async def test_an_off_grid_compensation_row_never_blocks_gross_or_export(hass, caplog) -> None:
    coord = _coord(hass, 0.25)
    await coord.async_record_statistics(
        [_rec(f"2026-10-0{n}", 10.0, None, 0.25) for n in (1, 2, 3)], meter_id="m1"
    )
    async_add_external_statistics(
        hass,
        _return_compensation_metadata("m1"),
        [{"start": datetime(2026, 10, 2, 10, tzinfo=KOLKATA), "state": 0.4, "sum": 0.4}],
    )
    await async_wait_recording_done(hass)

    try:
        await coord.async_record_statistics(
            [_rec(f"2026-10-0{n}", 10.0, 2.0, 0.25) for n in (1, 2, 3, 4)], meter_id="m1"
        )
    except PsegStatisticsError as err:
        pytest.fail(f"an off-grid compensation row blocked the export family: {err}")
    await async_wait_recording_done(hass)

    assert "cannot be replaced" in caplog.text
    assert not coord._stats_state.has_pending()
    # Only days after the off-grid 10-02 import, in both export series.
    assert await _rows(hass, RETURN_ID) == _daily([("2026-10-03", 2.0), ("2026-10-04", 2.0)])
    compensation = await _rows(hass, COMPENSATION_ID)
    assert compensation[0] == (datetime(2026, 10, 2, 4, 30, tzinfo=UTC), 0.4, 0.4)
    assert compensation[1:] == _daily([("2026-10-03", 0.5), ("2026-10-04", 0.5)], prior=0.4)
    assert len(await _rows(hass, CONSUMPTION_ID)) == 4


@pytest.mark.slow
async def test_compensation_ids_and_rates_are_scoped_to_each_account(hass) -> None:
    one = _coord(hass, 0.10)
    two = _coord(hass, 0.50)
    await one.async_record_statistics([_rec("2026-10-01", 10.0, 2.0, 0.10)], meter_id="m1")
    await two.async_record_statistics([_rec("2026-10-01", 10.0, 2.0, 0.50)], meter_id="m2")
    await async_wait_recording_done(hass)
    assert await _rows(hass, "pseg:m1_electricity_return_compensation") == _daily(
        [("2026-10-01", 0.2)]
    )
    assert await _rows(hass, "pseg:m2_electricity_return_compensation") == _daily(
        [("2026-10-01", 1.0)]
    )


@pytest.mark.slow
async def test_poll_publishes_return_cost_on_the_sensor_history(hass) -> None:
    entry = MockConfigEntry(domain=DOMAIN, version=2, unique_id="7", data={})
    client = MagicMock()
    client.price_per_kwh = 0.25
    history = [
        _rec("2026-10-01", 10.0, 2.0, 0.25),
        _rec("2026-10-02", 6.0, 0.0, 0.25),
        _rec("2026-10-03", 8.0, None, 0.25),
    ]
    client.fetch_energy_data.return_value = {
        "meter": "Meter #7",
        "history_14d": history,
        "daily_records": history,
        "hourly_records": [],
    }
    coord = PsegDataUpdateCoordinator(hass, client, {})
    data = await coord._async_update_data()
    coord.async_set_updated_data(data)
    await async_wait_recording_done(hass)

    published = PsegElectricityConsumptionSensor(coord, entry).extra_state_attributes[
        ATTR_HISTORY_14D
    ]
    assert published == [
        {"date": "2026-10-01", "kwh": 10.0, "cost": 2.5, "return_kwh": 2.0, "return_cost": 0.5},
        {"date": "2026-10-02", "kwh": 6.0, "cost": 1.5, "return_kwh": 0.0, "return_cost": 0.0},
        {"date": "2026-10-03", "kwh": 8.0, "cost": 2.0},
    ]
    assert await _rows(hass, "pseg:7_electricity_return_compensation") == [
        (_midnight("2026-10-01"), 0.5, 0.5),
        (_midnight("2026-10-02"), 0.0, 0.5),
    ]

    # Paused imports keep publishing the settled estimate for the same quantity.
    history[0] = {"date": "2026-10-01", "kwh": 10.0, "cost": 2.5, "return_kwh": 2.0}
    history[1] = {"date": "2026-10-02", "kwh": 6.0, "cost": 1.5, "return_kwh": 1.0}
    with patch.object(coord, "statistics_imports_enabled", return_value=False):
        data = await coord._async_update_data()
    assert data["history_14d"][0]["return_cost"] == 0.5
    assert "return_cost" not in data["history_14d"][1]
