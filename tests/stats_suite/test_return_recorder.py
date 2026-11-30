"""Solar export statistics against the real recorder (plan B2).

``pseg:<meter>_electricity_return`` is reconciled after the gross pair under the
same entry lock, from its own rows, prior sum, promoted/detected days and journal
mutation. These cases assert exact UTC rows, units, the state/sum chain and the
per-account id, and that the established gross rows never move because of export.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta, timezone
import functools
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_metadata,
    statistics_during_period,
)
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.pseg import coordinator as coord_mod, statistics_state
from custom_components.pseg.const import CONF_STATISTICS_IMPORT_ENABLED, DOMAIN
from custom_components.pseg.coordinator import (
    PsegDataUpdateCoordinator,
    PsegStatisticsConflictError,
    PsegStatisticsError,
    _return_statistic_metadata,
    _statistic_metadata,
)
from custom_components.pseg.pseg_client import PsegClient
from custom_components.pseg.statistics_hourly import (
    expected_hour_starts,
    ny_day_of,
    ny_midnight_utc,
)

CONSUMPTION_ID = "pseg:m1_energy_consumption"
COST_ID = "pseg:m1_energy_cost"
RETURN_ID = "pseg:m1_electricity_return"
COMPENSATION_ID = "pseg:m1_electricity_return_compensation"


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


@pytest.fixture
async def coord(hass: HomeAssistant) -> PsegDataUpdateCoordinator:
    return PsegDataUpdateCoordinator(hass, _Client(), {})


def _recs(
    start: str,
    n: int,
    kwh: float = 10.0,
    ret: float | None = 2.0,
    *,
    returns: dict[str, float | None] | None = None,
) -> list[dict]:
    """Daily records; ``returns`` overrides export per ISO day (None = unknown)."""
    first = date.fromisoformat(start)
    out = []
    for offset in range(n):
        day = (first + timedelta(days=offset)).isoformat()
        record = {"date": day, "kwh": kwh, "cost": round(kwh * 0.25, 2)}
        value = (returns or {}).get(day, ret)
        if value is not None:
            record["return_kwh"] = value
        out.append(record)
    return out


def _export_hours(day: str, kwh: float) -> list[dict]:
    """One canonical, label-proven New York day of export points."""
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


async def _rows(hass: HomeAssistant, statistic_id: str) -> list[tuple[datetime, float | None, float]]:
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
        (
            datetime.fromtimestamp(row["start"], UTC),
            None if row.get("state") is None else float(row["state"]),
            float(row["sum"]),
        )
        for row in result.get(statistic_id, [])
    )


def _on(
    rows: list[tuple[datetime, float | None, float]], day: str
) -> list[tuple[datetime, float | None, float]]:
    return [row for row in rows if ny_day_of(row[0]) == date.fromisoformat(day)]


def _daily_rows(values: list[tuple[str, float]], prior: float = 0.0) -> list[tuple]:
    rows, running = [], prior
    for day, value in values:
        running = round(running + value, 6)
        rows.append((_midnight(day), value, running))
    return rows


class _WriteSpy:
    """Count recorder submissions per statistic id while still writing them."""

    def __init__(self) -> None:
        self.real = coord_mod.async_add_external_statistics
        self.ids: list[str] = []

    def __call__(self, hass_arg, metadata, stats) -> None:
        self.ids.append(metadata["statistic_id"])
        self.real(hass_arg, metadata, stats)


GROSS_THREE_DAYS = {
    CONSUMPTION_ID: _daily_rows([("2026-10-01", 10.0), ("2026-10-02", 10.0), ("2026-10-03", 10.0)]),
    COST_ID: _daily_rows([("2026-10-01", 2.5), ("2026-10-02", 2.5), ("2026-10-03", 2.5)]),
}


@pytest.mark.slow
async def test_manual_then_hourly_promotes_export_and_never_moves_gross(coord, hass) -> None:
    await coord.async_record_statistics(_recs("2026-10-01", 3), meter_id="m1")
    await async_wait_recording_done(hass)
    assert await _rows(hass, RETURN_ID) == _daily_rows(
        [("2026-10-01", 2.0), ("2026-10-02", 2.0), ("2026-10-03", 2.0)]
    )

    found = await get_instance(hass).async_add_executor_job(
        functools.partial(get_metadata, hass, statistic_ids={RETURN_ID})
    )
    meta = found[RETURN_ID][1]
    assert (meta["name"], meta["unit_of_measurement"], meta["source"], meta["has_sum"]) == (
        "PSE&G Electricity Returned to Grid",
        "kWh",
        "pseg",
        True,
    )

    await coord.async_record_statistics(
        _recs("2026-10-01", 3, returns={"2026-10-02": 2.4}),
        meter_id="m1",
        return_hourly_records=_export_hours("2026-10-02", 0.1),
        return_hourly_granularity="hourly",
    )
    await async_wait_recording_done(hass)

    export = await _rows(hass, RETURN_ID)
    day = _on(export, "2026-10-02")
    assert [start for start, _, _ in day] == expected_hour_starts(date(2026, 10, 2))
    assert day[0][0] == _midnight("2026-10-02")
    assert {state for _, state, _ in day} == {0.1}
    assert _on(export, "2026-10-03") == [(_midnight("2026-10-03"), 2.0, 6.4)]
    assert coord._stats_state.promoted(RETURN_ID)["2026-10-02"]["total_kwh"] == 2.4
    # Export promotion is independent: the gross pair stays daily and unchanged.
    for statistic_id, expected in GROSS_THREE_DAYS.items():
        assert await _rows(hass, statistic_id) == expected
        assert coord._stats_state.promoted(statistic_id) == {}
    assert not coord._stats_state.has_pending()


@pytest.mark.slow
async def test_hourly_then_manual_confirms_or_rejects_only_the_export(coord, hass) -> None:
    await coord.async_record_statistics(
        _recs("2026-10-01", 2, returns={"2026-10-01": 2.4}),
        meter_id="m1",
        return_hourly_records=_export_hours("2026-10-01", 0.1),
        return_hourly_granularity="hourly",
    )
    await async_wait_recording_done(hass)
    promoted = await _rows(hass, RETURN_ID)
    assert len(promoted) == 25

    spy = _WriteSpy()
    with patch.object(coord_mod, "async_add_external_statistics", spy):
        await coord.async_record_statistics(
            _recs("2026-10-01", 2, returns={"2026-10-01": 2.4}), meter_id="m1"
        )
    assert spy.ids == []

    corrected_gross = _recs("2026-10-01", 2, returns={"2026-10-01": 5.0})
    corrected_gross[1]["kwh"], corrected_gross[1]["cost"] = 12.0, 3.0
    with pytest.raises(PsegStatisticsConflictError, match="export"):
        await coord.async_record_statistics(corrected_gross, meter_id="m1")
    await async_wait_recording_done(hass)

    assert await _rows(hass, RETURN_ID) == promoted
    assert await _rows(hass, CONSUMPTION_ID) == _daily_rows(
        [("2026-10-01", 10.0), ("2026-10-02", 12.0)]
    )
    assert not coord._stats_state.has_pending()


@pytest.mark.slow
async def test_gross_conflict_still_lets_export_repair_its_own_rows(coord, hass) -> None:
    daily = _recs("2026-10-01", 2, ret=None)
    daily[0]["kwh"], daily[0]["cost"] = 24.0, 6.0
    # Same canonical hourly shape as export: 24 proven gross hours of 1 kWh.
    await coord.async_record_statistics(
        daily,
        meter_id="m1",
        hourly_records=_export_hours("2026-10-01", 1.0),
        hourly_granularity="hourly",
    )
    await async_wait_recording_done(hass)
    gross = await _rows(hass, CONSUMPTION_ID)

    conflicting = _recs("2026-10-01", 2, ret=1.5)
    with pytest.raises(PsegStatisticsConflictError, match="promoted hourly total"):
        await coord.async_record_statistics(conflicting, meter_id="m1")
    await async_wait_recording_done(hass)

    assert await _rows(hass, CONSUMPTION_ID) == gross
    assert await _rows(hass, RETURN_ID) == _daily_rows([("2026-10-01", 1.5), ("2026-10-02", 1.5)])


@pytest.mark.slow
async def test_repeat_is_idempotent_and_older_days_insert_before_and_between(coord, hass) -> None:
    await coord.async_record_statistics(_recs("2026-10-05", 3), meter_id="m1")
    await async_wait_recording_done(hass)
    spy = _WriteSpy()
    with patch.object(coord_mod, "async_add_external_statistics", spy):
        await coord.async_record_statistics(_recs("2026-10-05", 3), meter_id="m1")
    assert spy.ids == []

    # 10-04 has delivered usage but unknown export: a gap, never a zero row.
    await coord.async_record_statistics(
        _recs("2026-10-01", 4, ret=1.0, returns={"2026-10-04": None}), meter_id="m1"
    )
    await async_wait_recording_done(hass)
    assert await _rows(hass, RETURN_ID) == _daily_rows(
        [
            ("2026-10-01", 1.0),
            ("2026-10-02", 1.0),
            ("2026-10-03", 1.0),
            ("2026-10-05", 2.0),
            ("2026-10-06", 2.0),
            ("2026-10-07", 2.0),
        ]
    )
    assert len(await _rows(hass, CONSUMPTION_ID)) == 7

    await coord.async_record_statistics(_recs("2026-10-04", 1, ret=3.0), meter_id="m1")
    await async_wait_recording_done(hass)
    assert [total for _, _, total in await _rows(hass, RETURN_ID)] == [
        1.0, 2.0, 3.0, 6.0, 8.0, 10.0, 12.0,
    ]


@pytest.mark.slow
async def test_older_backfill_rechains_a_promoted_hourly_export_tail(coord, hass) -> None:
    await coord.async_record_statistics(
        _recs("2026-10-05", 2, returns={"2026-10-06": 2.4}),
        meter_id="m1",
        return_hourly_records=_export_hours("2026-10-06", 0.1),
        return_hourly_granularity="hourly",
    )
    await async_wait_recording_done(hass)
    tail_states = [(start, state) for start, state, _ in _on(await _rows(hass, RETURN_ID), "2026-10-06")]

    await coord.async_record_statistics(_recs("2026-10-01", 4, ret=1.0), meter_id="m1")
    await async_wait_recording_done(hass)

    export = await _rows(hass, RETURN_ID)
    assert [(start, state) for start, state, _ in _on(export, "2026-10-06")] == tail_states
    assert _on(export, "2026-10-05") == [(_midnight("2026-10-05"), 2.0, 6.0)]
    assert export[-1][2] == pytest.approx(8.4)
    sums = [total for _, _, total in export]
    assert sums == sorted(sums)


@pytest.mark.slow
async def test_missing_export_is_repaired_without_rewriting_gross(coord, hass) -> None:
    await coord.async_record_statistics(_recs("2026-10-01", 3, ret=None), meter_id="m1")
    await async_wait_recording_done(hass)
    assert await _rows(hass, RETURN_ID) == []

    spy = _WriteSpy()
    with patch.object(coord_mod, "async_add_external_statistics", spy):
        await coord.async_record_statistics(_recs("2026-10-01", 3), meter_id="m1")
    await async_wait_recording_done(hass)

    assert spy.ids == [RETURN_ID, COMPENSATION_ID]
    assert len(await _rows(hass, RETURN_ID)) == 3
    # 2 kWh at the stored gross estimate of $2.50 / 10 kWh.
    assert await _rows(hass, COMPENSATION_ID) == _daily_rows(
        [("2026-10-01", 0.5), ("2026-10-02", 0.5), ("2026-10-03", 0.5)]
    )
    for statistic_id, expected in GROSS_THREE_DAYS.items():
        assert await _rows(hass, statistic_id) == expected


@pytest.mark.slow
@pytest.mark.parametrize("time_zone", ["US/Pacific", "Europe/Berlin"])
@pytest.mark.parametrize(("day", "hours"), [("2026-03-08", 23), ("2026-11-01", 25)])
async def test_dst_export_day_rows_are_exact_in_any_ha_time_zone(
    coord, hass, time_zone, day, hours
) -> None:
    await hass.config.async_set_time_zone(time_zone)
    previous = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
    total = round(0.1 * hours, 6)
    await coord.async_record_statistics(
        _recs(previous, 3, returns={day: total}),
        meter_id="m1",
        return_hourly_records=_export_hours(day, 0.1),
        return_hourly_granularity="hourly",
    )
    await async_wait_recording_done(hass)

    export = await _rows(hass, RETURN_ID)
    assert [start for start, _, _ in _on(export, day)] == expected_hour_starts(date.fromisoformat(day))
    assert len(_on(export, day)) == hours
    assert _on(export, previous) == [(_midnight(previous), 2.0, 2.0)]
    following = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    assert _on(export, following)[0][0] == _midnight(following)
    assert _on(export, following)[0][2] == pytest.approx(4.0 + total)


def _chart_point(day: date, hour: int, y: float) -> dict:
    label = day.strftime("%m/%d/%Y")
    x = int(datetime(day.year, day.month, day.day, hour, tzinfo=UTC).timestamp() * 1000)
    return {"x": x, "y": y, "hs": {"start": label, "end": label}}


def _parsed_export(day: date, hours: list[int]) -> list[dict]:
    """Delivered + export through the real parsers (repository label/DST rules)."""
    name = "Meter #1 (RS)"
    payload = {
        "Data": {
            "series": [
                {"name": name, "data": [_chart_point(day, h, 0.5) for h in hours]},
                {"name": name, "data": [_chart_point(day, h, -0.1) for h in hours]},
            ]
        }
    }
    client = PsegClient()
    delivered = client._parse_hourly_chart(payload)
    return client._parse_hourly_return(payload, delivered["hourly_records"])["return_hourly_records"]


@pytest.mark.slow
async def test_fall_back_ambiguity_keeps_daily_and_a_proven_day_promotes(coord, hass) -> None:
    fall = date(2026, 11, 1)
    # The portal repeats wall-clock 01:00 on the fall-back night.
    ambiguous = _parsed_export(fall, [0, 1, 1, *range(2, 24)])
    assert {r["interval_reason"] for r in ambiguous if not r["interval_ok"]} == {"dst_ambiguous"}
    control = _parsed_export(date(2026, 10, 20), list(range(24)))
    assert all(r["interval_ok"] for r in control)

    await coord.async_record_statistics(
        _recs("2026-11-01", 1, ret=2.5),
        meter_id="m1",
        return_hourly_records=ambiguous,
        return_hourly_granularity="hourly",
    )
    await coord.async_record_statistics(
        _recs("2026-10-20", 1, ret=2.4),
        meter_id="m1",
        return_hourly_records=control,
        return_hourly_granularity="hourly",
    )
    await async_wait_recording_done(hass)

    export = await _rows(hass, RETURN_ID)
    assert _on(export, "2026-11-01") == [(_midnight("2026-11-01"), 2.5, pytest.approx(4.9))]
    assert len(_on(export, "2026-10-20")) == 24
    assert "2026-11-01" not in coord._stats_state.promoted(RETURN_ID)


def _poll_client(records: list[dict], export_hours: list[dict]) -> MagicMock:
    client = MagicMock()
    client.price_per_kwh = 0.25
    client.fetch_energy_data.return_value = {
        "meter": "Meter #7",
        "history_14d": records,
        "daily_records": records,
        "hourly_records": [],
        "return_hourly_records": export_hours,
        "return_hourly_granularity": "hourly",
    }
    return client


@pytest.mark.slow
async def test_poll_and_deferred_startup_carry_export_hours(hass) -> None:
    records = _recs("2026-10-01", 2, returns={"2026-10-01": 2.4})
    running = PsegDataUpdateCoordinator(
        hass, _poll_client(records, _export_hours("2026-10-01", 0.1)), {}
    )
    await running._async_update_data()
    await async_wait_recording_done(hass)
    assert len(await _rows(hass, "pseg:7_electricity_return")) == 25

    records = _recs("2026-10-01", 2, returns={"2026-10-01": 4.8})
    hass.set_state(CoreState.starting)
    deferred = PsegDataUpdateCoordinator(
        hass, _poll_client(records, _export_hours("2026-10-01", 0.2)), {}
    )
    deferred._get_meter_id = lambda data=None: "8"
    await deferred._async_update_data()
    await async_wait_recording_done(hass)
    assert await _rows(hass, "pseg:8_electricity_return") == []

    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    await async_wait_recording_done(hass)
    export = await _rows(hass, "pseg:8_electricity_return")
    assert len(export) == 25
    assert {state for _, state, _ in _on(export, "2026-10-01")} == {0.2}


@pytest.mark.slow
async def test_disabled_backfill_fetches_nothing_and_writes_no_export(hass) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id="m1",
        data={},
        options={CONF_STATISTICS_IMPORT_ENABLED: False},
    )
    entry.add_to_hass(hass)
    client = MagicMock()
    client.price_per_kwh = 0.25
    client.fetch_history_range.return_value = _recs("2026-10-01", 3)
    coord = PsegDataUpdateCoordinator(hass, client, {}, config_entry=entry)

    assert await coord.async_backfill_history("2026-10-01", "2026-10-03") == 0
    client.fetch_history_range.assert_not_called()
    await async_wait_recording_done(hass)
    assert await _rows(hass, RETURN_ID) == []


@pytest.mark.slow
async def test_concurrent_poll_and_backfill_keep_one_export_chain(coord, hass) -> None:
    await coord.async_record_statistics(_recs("2026-10-10", 3), meter_id="m1")
    await async_wait_recording_done(hass)

    await asyncio.gather(
        coord.async_record_statistics(
            _recs("2026-10-01", 12, ret=1.0, returns={"2026-10-11": 2.0, "2026-10-12": 2.4}),
            meter_id="m1",
        ),
        coord.async_record_statistics(
            _recs("2026-10-11", 3, returns={"2026-10-12": 2.4}),
            meter_id="m1",
            return_hourly_records=_export_hours("2026-10-12", 0.1),
            return_hourly_granularity="hourly",
        ),
    )
    await async_wait_recording_done(hass)

    export = await _rows(hass, RETURN_ID)
    sums = [total for _, _, total in export]
    assert sums == sorted(sums)
    by_day = {ny_day_of(start): total for start, _, total in export}
    assert by_day[date(2026, 10, 10)] == 10.0
    assert by_day[date(2026, 10, 13)] == pytest.approx(16.4)
    assert len(_on(export, "2026-10-12")) == 24
    assert not coord._stats_state.has_pending()


@pytest.mark.slow
@pytest.mark.parametrize("stop", ["pause", "retire"])
async def test_pause_or_retire_before_the_export_write(hass, stop) -> None:
    entry = MockConfigEntry(domain=DOMAIN, version=2, unique_id="m1", data={})
    entry.add_to_hass(hass)
    coord = PsegDataUpdateCoordinator(hass, _Client(), {}, config_entry=entry)
    reached, release = asyncio.Event(), asyncio.Event()
    real_get = coord_mod._async_get_stats_from

    async def hold(hass_arg, statistic_id, start):
        rows = await real_get(hass_arg, statistic_id, start)
        if statistic_id == RETURN_ID:
            reached.set()
            await release.wait()
        return rows

    with patch.object(coord_mod, "_async_get_stats_from", hold):
        task = asyncio.create_task(coord.async_record_statistics(_recs("2026-10-01", 2), meter_id="m1"))
        await asyncio.wait_for(reached.wait(), 5)
        if stop == "pause":
            hass.config_entries.async_update_entry(
                entry, options={CONF_STATISTICS_IMPORT_ENABLED: False}
            )
        else:
            coord._stats_runtime.retire(coord._stats_token)
        release.set()
        await asyncio.wait_for(task, 5)
    await async_wait_recording_done(hass)

    assert await _rows(hass, RETURN_ID) == []
    assert await _rows(hass, COMPENSATION_ID) == []
    assert len(await _rows(hass, CONSUMPTION_ID)) == 2
    assert not coord._stats_state.has_pending()


@pytest.mark.slow
async def test_failed_export_commit_replays_after_restart_without_doubling_gross(
    hass, tmp_path: Path
) -> None:
    disk = tmp_path / "pseg.statistics.json"
    first = PsegDataUpdateCoordinator(hass, _Client(), {})
    first._stats_state._store.__dict__["path"] = str(disk)
    real_add = coord_mod.async_add_external_statistics

    def drop_export(hass_arg, metadata, stats) -> None:
        if metadata["statistic_id"] != RETURN_ID:
            real_add(hass_arg, metadata, stats)

    with (
        patch.object(coord_mod, "async_add_external_statistics", drop_export),
        pytest.raises(PsegStatisticsError, match="did not persist the export"),
    ):
        await first.async_record_statistics(_recs("2026-10-01", 3), meter_id="m1")
    await async_wait_recording_done(hass)

    assert await _rows(hass, RETURN_ID) == []
    for statistic_id, expected in GROSS_THREE_DAYS.items():
        assert await _rows(hass, statistic_id) == expected
    pending = json.loads(disk.read_text(encoding="utf-8"))["data"]["pending"]
    assert [list(mutation["series"]) for mutation in pending.values()] == [
        [RETURN_ID, COMPENSATION_ID]
    ]

    # Restart: a new runtime loads the journal from disk and replays it first.
    first.stop_keepalive()
    hass.data[f"{DOMAIN}_statistics_runtimes"].pop("default", None)
    cold = PsegDataUpdateCoordinator(hass, _Client(), {})
    cold._stats_state._store.__dict__["path"] = str(disk)
    spy = _WriteSpy()
    with patch.object(coord_mod, "async_add_external_statistics", spy):
        await cold.async_record_statistics(_recs("2026-10-01", 3), meter_id="m1")
    await async_wait_recording_done(hass)

    # Recovery replays the journaled pair once; the repeat import then has nothing to do.
    assert spy.ids == [RETURN_ID, COMPENSATION_ID]
    assert await _rows(hass, RETURN_ID) == _daily_rows(
        [("2026-10-01", 2.0), ("2026-10-02", 2.0), ("2026-10-03", 2.0)]
    )
    # Priced at the configured rate: the gross rows did not exist before that run.
    assert await _rows(hass, COMPENSATION_ID) == _daily_rows(
        [("2026-10-01", 0.5), ("2026-10-02", 0.5), ("2026-10-03", 0.5)]
    )
    for statistic_id, expected in GROSS_THREE_DAYS.items():
        assert await _rows(hass, statistic_id) == expected
    assert json.loads(disk.read_text(encoding="utf-8"))["data"]["pending"] == {}


@pytest.mark.slow
async def test_oversized_export_journal_is_refused_before_any_export_write(coord, hass) -> None:
    records = _recs("2026-10-01", 3, returns={"2026-10-02": 2.4})
    hours = _export_hours("2026-10-02", 0.1)
    # Gross needs 6 rows. Return and compensation each need 26, which fit
    # individually but exceed the cap together.
    with (
        patch.object(statistics_state, "MAX_PENDING_ROWS", 40),
        pytest.raises(PsegStatisticsError, match="export.*52 rows, above 40"),
    ):
        await coord.async_record_statistics(
            records, meter_id="m1", return_hourly_records=hours, return_hourly_granularity="hourly"
        )
    await async_wait_recording_done(hass)

    assert await _rows(hass, RETURN_ID) == []
    assert await _rows(hass, COMPENSATION_ID) == []
    for statistic_id, expected in GROSS_THREE_DAYS.items():
        assert await _rows(hass, statistic_id) == expected
    assert not coord._stats_state.has_pending()

    await coord.async_record_statistics(
        records, meter_id="m1", return_hourly_records=hours, return_hourly_granularity="hourly"
    )
    await async_wait_recording_done(hass)
    assert len(await _rows(hass, RETURN_ID)) == 26
    assert len(await _rows(hass, COMPENSATION_ID)) == 26


@pytest.mark.slow
async def test_export_ids_are_scoped_to_each_account(hass) -> None:
    one = PsegDataUpdateCoordinator(hass, _Client(), {})
    two = PsegDataUpdateCoordinator(hass, _Client(), {})
    await one.async_record_statistics(_recs("2026-10-01", 2, ret=1.0), meter_id="m1")
    await two.async_record_statistics(_recs("2026-10-01", 2, ret=3.0), meter_id="m2")
    await async_wait_recording_done(hass)

    assert await _rows(hass, "pseg:m1_electricity_return") == _daily_rows(
        [("2026-10-01", 1.0), ("2026-10-02", 1.0)]
    )
    assert await _rows(hass, "pseg:m2_electricity_return") == _daily_rows(
        [("2026-10-01", 3.0), ("2026-10-02", 3.0)]
    )


# HA's import API checks the hour in the caller's own offset: 10:00+05:30 passes
# and is stored at hh:30 UTC, a start no hourly or daily export row can replace.
KOLKATA = timezone(timedelta(hours=5, minutes=30))


@pytest.mark.slow
@pytest.mark.parametrize(
    ("series_index", "off_grid", "promote"),
    [(0, True, True), (1, True, False), (1, False, False)],
    ids=["consumption-promotion", "cost-daily", "missing-cost-state"],
)
async def test_unreplaceable_gross_row_preserves_prefix_and_allows_next_import(
    coord, hass, caplog: pytest.LogCaptureFixture, tmp_path: Path,
    series_index: int, off_grid: bool, promote: bool,
) -> None:
    disk = tmp_path / "pseg.statistics.json"
    coord._stats_state._store.__dict__["path"] = str(disk)
    await coord.async_record_statistics(_recs("2026-10-01", 4, ret=None), meter_id="m1")
    metadata = _statistic_metadata("m1")[series_index]
    start = datetime(2026, 10, 2, 10, tzinfo=KOLKATA) if off_grid else datetime(
        2026, 10, 2, 5, tzinfo=UTC
    )
    state = 0.5 if off_grid else None
    total = 20.5 if series_index == 0 else 5.5
    async_add_external_statistics(hass, metadata, [{"start": start, "state": state, "sum": total}])
    await async_wait_recording_done(hass)
    ids = (CONSUMPTION_ID, COST_ID)
    before = {stat_id: await _rows(hass, stat_id) for stat_id in ids}
    assert (start.astimezone(UTC), state, total) in before[ids[series_index]]

    # Correct the daily range and try a complete promotion on the frozen day.
    # Both series should keep the prefix and carry its last stored sum forward.
    records = _recs("2026-10-01", 3, kwh=12.0, ret=None)
    if not promote:
        records.pop(1)
    error = None
    try:
        await coord.async_record_statistics(
            records,
            meter_id="m1",
            hourly_records=_export_hours("2026-10-02", 0.5) if promote else None,
            hourly_granularity="hourly",
        )
    except PsegStatisticsError as err:
        error = err
    assert not coord._stats_state.has_pending()
    assert error is None
    assert json.loads(disk.read_text(encoding="utf-8"))["data"]["pending"] == {}
    assert "PSE&G gross statistics" in caplog.text

    await coord.async_record_statistics(_recs("2026-10-05", 1, ret=None), meter_id="m1")
    assert not coord._stats_state.has_pending()
    assert json.loads(disk.read_text(encoding="utf-8"))["data"]["pending"] == {}
    for index, (stat_id, corrected, carried) in enumerate(
        [(CONSUMPTION_ID, 12.0, 10.0), (COST_ID, 3.0, 2.5)]
    ):
        prefix = [row for row in before[stat_id] if row[0] < _midnight("2026-10-03")]
        assert await _rows(hass, stat_id) == prefix + _daily_rows(
            [("2026-10-03", corrected), ("2026-10-04", carried), ("2026-10-05", carried)],
            prior=total if index == series_index else prefix[-1][2],
        )


@pytest.mark.slow
async def test_full_gross_promotion_repairs_an_on_grid_missing_state(coord, hass, caplog) -> None:
    day = "2026-10-02"
    start = _midnight(day) + timedelta(hours=1)
    consumption, cost = _statistic_metadata("m1")
    for metadata in (consumption, cost):
        async_add_external_statistics(hass, metadata, [{"start": start, "state": None, "sum": 0.0}])
    await async_wait_recording_done(hass)
    for statistic_id in (CONSUMPTION_ID, COST_ID):
        assert await _rows(hass, statistic_id) == [(start, None, 0.0)]

    await coord.async_record_statistics(
        _recs(day, 1, kwh=12.0, ret=None), meter_id="m1",
        hourly_records=_export_hours(day, 0.5), hourly_granularity="hourly",
    )
    starts = expected_hour_starts(date.fromisoformat(day))
    for statistic_id, state in ((CONSUMPTION_ID, 0.5), (COST_ID, 0.125)):
        assert await _rows(hass, statistic_id) == [
            (hour, state, index * state) for index, hour in enumerate(starts, 1)
        ]
    assert not coord._stats_state.has_pending()
    assert "PSE&G gross statistics" not in caplog.text


async def _seed_off_grid_export(hass: HomeAssistant, day: date, state: float, total: float) -> None:
    async_add_external_statistics(
        hass,
        _return_statistic_metadata("m1"),
        [{"start": datetime(day.year, day.month, day.day, 10, tzinfo=KOLKATA), "state": state, "sum": total}],
    )
    await async_wait_recording_done(hass)


@pytest.mark.slow
async def test_off_grid_export_row_never_leaves_a_journal_blocking_gross(
    coord, hass, caplog: pytest.LogCaptureFixture
) -> None:
    await coord.async_record_statistics(_recs("2026-10-01", 3), meter_id="m1")
    await async_wait_recording_done(hass)
    await _seed_off_grid_export(hass, date(2026, 10, 2), 0.5, 4.5)
    seeded = await _rows(hass, RETURN_ID)
    assert (datetime(2026, 10, 2, 4, 30, tzinfo=UTC), 0.5, 4.5) in _on(seeded, "2026-10-02")

    # A complete, matching export day for 10-02: promoting it would upsert 24 hours
    # beside the 04:30 row, fail readback and keep a journal nothing can settle.
    spy = _WriteSpy()
    with patch.object(coord_mod, "async_add_external_statistics", spy):
        await coord.async_record_statistics(
            _recs("2026-10-01", 3, returns={"2026-10-02": 2.4}),
            meter_id="m1",
            return_hourly_records=_export_hours("2026-10-02", 0.1),
            return_hourly_granularity="hourly",
        )
    await async_wait_recording_done(hass)

    assert spy.ids == []
    assert await _rows(hass, RETURN_ID) == seeded
    assert coord._stats_state.promoted(RETURN_ID) == {}
    assert not coord._stats_state.has_pending()
    assert "cannot be replaced" in caplog.text

    # The next poll carries gross only; nothing pending may block it.
    await coord.async_record_statistics(_recs("2026-10-04", 1, ret=None), meter_id="m1")
    await async_wait_recording_done(hass)

    days = ["2026-10-01", "2026-10-02", "2026-10-03", "2026-10-04"]
    assert await _rows(hass, CONSUMPTION_ID) == _daily_rows([(day, 10.0) for day in days])
    assert await _rows(hass, COST_ID) == _daily_rows([(day, 2.5) for day in days])
    assert await _rows(hass, RETURN_ID) == seeded
    assert not coord._stats_state.has_pending()


@pytest.mark.slow
async def test_export_after_an_off_grid_day_imports_and_earlier_days_stay(
    coord, hass, caplog: pytest.LogCaptureFixture
) -> None:
    await coord.async_record_statistics(_recs("2026-10-01", 2), meter_id="m1")
    await async_wait_recording_done(hass)
    await _seed_off_grid_export(hass, date(2026, 10, 1), 0.5, 2.5)
    before = await _rows(hass, RETURN_ID)

    # 10-01 agrees with its stored rows but stays out of the mutation: re-chaining
    # through it would re-send the 04:30 row, which HA refuses after the journal.
    # 10-02 promotes and 10-03 is new, both chained from the stored 04:30 sum.
    await coord.async_record_statistics(
        _recs("2026-10-01", 3, returns={"2026-10-01": 2.5, "2026-10-02": 2.4}),
        meter_id="m1",
        return_hourly_records=_export_hours("2026-10-02", 0.1),
        return_hourly_granularity="hourly",
    )
    await async_wait_recording_done(hass)

    export = await _rows(hass, RETURN_ID)
    assert _on(export, "2026-10-01") == _on(before, "2026-10-01")
    day = _on(export, "2026-10-02")
    assert [start for start, _, _ in day] == expected_hour_starts(date(2026, 10, 2))
    assert {state for _, state, _ in day} == {0.1}
    assert (day[0][2], day[-1][2]) == (pytest.approx(2.6), pytest.approx(4.9))
    assert _on(export, "2026-10-03") == [(_midnight("2026-10-03"), 2.0, pytest.approx(6.9))]
    assert coord._stats_state.promoted(RETURN_ID)["2026-10-02"]["total_kwh"] == 2.4
    assert not coord._stats_state.has_pending()
    assert "cannot be replaced" in caplog.text
    assert len(await _rows(hass, CONSUMPTION_ID)) == 3
