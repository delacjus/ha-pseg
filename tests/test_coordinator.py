"""Tests for PSE&G DataUpdateCoordinator error taxonomy, keepalive, and session persistence."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

from homeassistant.components import persistent_notification
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
import requests

from custom_components.pseg.const import (
    AUTH_REASON_OKTA_SESSION_EXPIRED,
    CONF_KNOWN_METER_IDS,
    CONF_METER_ID,
    CONF_OKTA_COOKIES,
    CONF_RENEWAL_ADMISSION,
    DOMAIN,
    OKTA_HOST,
    PORTAL_HOST,
)
from custom_components.pseg.coordinator import (
    PsegDataUpdateCoordinator,
    PsegStatisticsConflictError,
)
from custom_components.pseg.pseg_client import (
    PsegClient,
    PsegOktaSessionExpired,
    PsegTransientError,
)
from custom_components.pseg.sensor import (
    PsegConnectionStatusSensor,
    PsegElectricityConsumptionSensor,
)


async def test_transient_network_error_raises_update_failed(hass: HomeAssistant) -> None:
    """Test transient network error raises UpdateFailed, NOT ConfigEntryAuthFailed."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id="12345",
        data={CONF_OKTA_COOKIES: "idx=test"},
    )
    entry.add_to_hass(hass)

    client = PsegClient(okta_cookies="idx=test")
    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)

    with patch.object(
        client, "fetch_energy_data", side_effect=PsegTransientError("Connection reset")
    ):
        with pytest.raises(UpdateFailed, match="Transient error communicating with PSE&G"):
            await coord._async_update_data()

    assert coord.status == "error"
    assert coord.auth_required is False


async def test_request_exception_raises_update_failed(hass: HomeAssistant) -> None:
    """Test requests.RequestException raises UpdateFailed, NOT ConfigEntryAuthFailed."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id="12345",
        data={CONF_OKTA_COOKIES: "idx=test"},
    )
    entry.add_to_hass(hass)

    client = PsegClient(okta_cookies="idx=test")
    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)

    with patch.object(
        client, "fetch_energy_data", side_effect=requests.RequestException("503 Gateway")
    ):
        with pytest.raises(UpdateFailed, match="Transient error communicating with PSE&G"):
            await coord._async_update_data()

    assert coord.status == "error"
    assert coord.auth_required is False


async def test_okta_session_expired_raises_config_entry_auth_failed(hass: HomeAssistant) -> None:
    """Test Okta widget or expired session raises ConfigEntryAuthFailed and linked notification."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id="12345",
        data={CONF_OKTA_COOKIES: "idx=test"},
    )
    entry.add_to_hass(hass)

    client = PsegClient(okta_cookies="idx=test")
    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)

    with patch.object(
        client, "fetch_energy_data", side_effect=PsegOktaSessionExpired("Widget encountered")
    ):
        with pytest.raises(ConfigEntryAuthFailed, match="Okta session expired"):
            await coord._async_update_data()

    assert coord.auth_required is True
    assert coord.status == "auth_required"

    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"reauth_required_{entry.entry_id}")
    assert issue is None
    notif = hass.data.get(persistent_notification.DOMAIN, {}).get(f"pseg_reauth_{entry.entry_id}")
    assert notif is not None
    assert "(/config/integrations/integration/pseg)" in notif["message"]
    assert "**Re-authenticate**" in notif["message"]
    assert "CAPTCHA" in notif["message"]


async def test_successful_update_dismisses_auth_issues_and_persists_cookies(
    hass: HomeAssistant,
) -> None:
    """Test successful update clears notification, legacy repair issue, and updates cookies."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id="12345",
        data={CONF_OKTA_COOKIES: "idx=test"},
    )
    entry.add_to_hass(hass)

    client = PsegClient(okta_cookies="idx=test")
    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    coord.auth_required = True
    coord._raise_auth_issues("Initial expired state")
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"reauth_required_{entry.entry_id}",
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key="reauth_required",
    )

    sample_data = {
        "meter": "Meter 12345",
        "latest_kwh": 10.0,
        "latest_cost": 2.47,
        "history_14d": [{"date": "2026-10-20", "kwh": 10.0, "cost": 2.47}],
    }

    # Simulate rotated cookies in jar
    client.session.cookies.set(
        "MM_SID", "new_rotated_session", domain="mysmartenergy.nj.pseg.com", path="/"
    )

    with (
        patch.object(client, "fetch_energy_data", return_value=sample_data),
        patch.object(coord, "async_record_statistics", return_value=None),
    ):
        data = await coord._async_update_data()

    assert data["latest_kwh"] == 10.0
    assert coord.auth_required is False
    assert coord.status == "connected"

    # Both persistent notification and legacy issue dismissed
    assert f"pseg_reauth_{entry.entry_id}" not in hass.data.get(persistent_notification.DOMAIN, {})
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"reauth_required_{entry.entry_id}")
    assert issue is None

    # Rotated cookie persisted to entry data
    assert "cookies" in entry.data
    persisted_cookies = {c["name"]: c["value"] for c in entry.data["cookies"]}
    assert persisted_cookies.get("MM_SID") == "new_rotated_session"


async def test_keepalive_handles_transient_error_without_raising(hass: HomeAssistant) -> None:
    """Test keepalive runs without raising exceptions on network blips."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id="12345",
        data={CONF_OKTA_COOKIES: "idx=test"},
    )
    entry.add_to_hass(hass)

    client = PsegClient(okta_cookies="idx=test")
    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)

    with patch.object(client, "keepalive", side_effect=requests.ConnectionError("network down")):
        # Should not raise
        await coord._async_keepalive(datetime.now(UTC))

    assert coord.auth_required is False


async def test_keepalive_detects_expired_okta_session(hass: HomeAssistant) -> None:
    """Test keepalive transitions to auth_required when Okta session is expired."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id="12345",
        data={CONF_OKTA_COOKIES: "idx=test"},
    )
    entry.add_to_hass(hass)

    client = PsegClient(okta_cookies="idx=test")
    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)

    def mock_expired_keepalive():
        client.okta_session_expired_at = datetime.now(UTC).isoformat()
        return False

    with patch.object(client, "keepalive", side_effect=mock_expired_keepalive):
        await coord._async_keepalive(datetime.now(UTC))

    assert coord.auth_required is True
    assert coord.status == "auth_required"


async def test_keepalive_expiry_starts_reauth_once(hass: HomeAssistant) -> None:
    """Okta expiry seen by the keepalive starts one reauth flow and linked notification."""
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id="12345", data={CONF_OKTA_COOKIES: "idx=test"}
    )
    entry.add_to_hass(hass)
    client = PsegClient(okta_cookies="idx=test")
    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)

    with patch.object(client, "keepalive", side_effect=PsegOktaSessionExpired("widget")):
        await coord._async_keepalive(datetime.now(UTC))
        await hass.async_block_till_done()
        await coord._async_keepalive(datetime.now(UTC))
        await hass.async_block_till_done()

    assert coord.status == "auth_required"
    flows = [
        f
        for f in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if f["context"]["source"] == "reauth"
    ]
    assert len(flows) == 1
    assert flows[0]["context"]["entry_id"] == entry.entry_id

    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"reauth_required_{entry.entry_id}")
    assert issue is None
    notif = hass.data.get(persistent_notification.DOMAIN, {}).get(f"pseg_reauth_{entry.entry_id}")
    assert notif is not None
    assert "(/config/integrations/integration/pseg)" in notif["message"]


async def test_recovered_keepalive_clears_sticky_auth_state(hass: HomeAssistant) -> None:
    """A keepalive that succeeds again clears auth_required/status and the prompt.

    Before this fix only a successful poll cleared them, so a session that recovered
    kept showing "auth required" (plus notification/legacy repair) until the next 4-hour poll.
    """
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id="12345", data={CONF_OKTA_COOKIES: "idx=test"}
    )
    entry.add_to_hass(hass)
    client = PsegClient(okta_cookies="idx=test")
    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)

    # A failed poll left the sticky state behind (and a legacy issue from an older version).
    client._mark_auth_failure(AUTH_REASON_OKTA_SESSION_EXPIRED)
    coord.auth_required = True
    coord.status = "auth_required"
    coord._raise_auth_issues("Authentication expired")
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"reauth_required_{entry.entry_id}",
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key="reauth_required",
    )
    await hass.async_block_till_done()
    notification_id = f"pseg_reauth_{entry.entry_id}"
    assert notification_id in hass.data.get(persistent_notification.DOMAIN, {})

    def recovered() -> bool:
        client._mark_session_ok()  # the portal served /Dashboard again
        return True

    with (
        patch.object(client, "keepalive", side_effect=recovered),
        patch(
            "custom_components.pseg.coordinator.persistent_notification.async_dismiss"
        ) as dismiss,
    ):
        await coord._async_keepalive(datetime.now(UTC))
        await hass.async_block_till_done()

    assert coord.auth_required is False
    assert coord.status == "connected"
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"reauth_required_{entry.entry_id}") is None
    dismiss.assert_called_once_with(hass, notification_id=notification_id)


async def test_transient_keepalive_does_not_clear_sticky_auth_state(hass: HomeAssistant) -> None:
    """A keepalive that only hits a network blip is not proof the session recovered."""
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id="12345", data={CONF_OKTA_COOKIES: "idx=test"}
    )
    entry.add_to_hass(hass)
    client = PsegClient(okta_cookies="idx=test")
    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    coord.auth_required = True
    coord.status = "auth_required"
    coord._raise_auth_issues("Authentication expired")

    with patch.object(client, "keepalive", return_value=False):
        await coord._async_keepalive(datetime.now(UTC))

    assert coord.auth_required is True
    assert coord.status == "auth_required"


async def test_stale_keepalive_does_not_clear_auth_state(hass: HomeAssistant) -> None:
    """A keepalive from a retired coordinator must not clear the fresh entry's state."""
    old_jar = [{"name": "idx", "value": "OLD", "domain": OKTA_HOST, "path": "/", "secure": True}]
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id="12345",
        data={CONF_OKTA_COOKIES: "idx=test", "cookies": old_jar},
    )
    entry.add_to_hass(hass)
    client = PsegClient(okta_cookies="idx=test")
    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    coord.auth_required = True
    coord.status = "auth_required"
    coord._raise_auth_issues("Authentication expired")
    # Reauth replaced the jar: this coordinator's session is now stale.
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            "cookies": [
                {"name": "idx", "value": "NEW", "domain": OKTA_HOST, "path": "/", "secure": True}
            ],
        },
    )

    with patch.object(client, "keepalive", return_value=True):
        await coord._async_keepalive(datetime.now(UTC))
        await hass.async_block_till_done()

    assert coord.auth_required is True
    assert coord.status == "auth_required"
    assert f"pseg_reauth_{entry.entry_id}" in hass.data.get(persistent_notification.DOMAIN, {})


async def test_retired_poll_auth_failure_does_not_start_reauth(hass: HomeAssistant) -> None:
    """An in-flight poll on an unloaded coordinator reports UpdateFailed, not reauth."""
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id="12345", data={CONF_OKTA_COOKIES: "idx=test"}
    )
    entry.add_to_hass(hass)
    client = PsegClient(okta_cookies="idx=test")
    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    coord._stopped = True

    with (
        patch.object(client, "fetch_energy_data", side_effect=PsegOktaSessionExpired("widget")),
        pytest.raises(UpdateFailed),
    ):
        await coord._async_update_data()

    assert coord.auth_required is False
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"reauth_required_{entry.entry_id}") is None
    assert f"pseg_reauth_{entry.entry_id}" not in hass.data.get(persistent_notification.DOMAIN, {})


async def test_backfill_of_old_range_leaves_sensor_data_alone(hass: HomeAssistant) -> None:
    """Backfill only imports statistics; latest_* sensor values stay from the poll."""
    client = PsegClient(okta_cookies="idx=test")
    coord = PsegDataUpdateCoordinator(hass, client, {})
    polled = {
        "meter": "Meter 1",
        "latest_date": "2026-10-20",
        "latest_kwh": 12.0,
        "latest_cost": 3.0,
        "previous_date": "2026-10-19",
        "history_14d": [{"date": "2026-10-20", "kwh": 12.0, "cost": 3.0}],
    }
    coord.async_set_updated_data(dict(polled))
    coord._last_valid_data = coord.data
    pushes: list = []
    coord.async_add_listener(lambda: pushes.append(dict(coord.data)))

    history = [
        {"date": "2024-01-01", "kwh": 1.0, "cost": 0.25},
        {"date": "2024-01-02", "kwh": 2.0, "cost": 0.5},
    ]
    with (
        patch.object(client, "fetch_history_range", return_value=history),
        patch.object(coord, "async_record_statistics") as record,
    ):
        assert await coord.async_backfill_history("2024-01-01", "2024-01-02") == 2

    record.assert_awaited_once()
    assert coord.data == polled
    assert coord._last_valid_data == polled
    assert pushes == []


async def test_first_refresh_during_startup_defers_statistics(hass: HomeAssistant) -> None:
    """During bootstrap the import waits for HA started instead of blocking setup.

    The recorder only commits after HA has started, and HA only starts after setup,
    so an inline commit wait here deadlocked startup for 120 s (live 2026-10-21).
    """
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id="12345", data={CONF_OKTA_COOKIES: "idx=test"}
    )
    entry.add_to_hass(hass)
    client = PsegClient(okta_cookies="idx=test")
    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    sample = {
        "meter": "Meter #12345",
        "history_14d": [{"date": "2026-10-20", "kwh": 10.0, "cost": 2.47}],
    }

    hass.set_state(CoreState.starting)
    with (
        patch.object(client, "fetch_energy_data", return_value=sample),
        patch.object(coord, "async_record_statistics", return_value=None) as record,
    ):
        data = await coord._async_update_data()
        assert data["history_14d"] == sample["history_14d"]
        record.assert_not_awaited()

        hass.set_state(CoreState.running)
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await hass.async_block_till_done()

    record.assert_awaited_once_with(sample["history_14d"], meter_id="12345")


async def test_successful_poll_learns_meters_without_retiring_session(hass: HomeAssistant) -> None:
    """A legacy entry persists newly observed meters through the cookie update path."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id="111",
        data={CONF_OKTA_COOKIES: "idx=test", CONF_METER_ID: "222"},
    )
    entry.add_to_hass(hass)
    client = PsegClient(okta_cookies="idx=test")
    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    with patch.object(client, "fetch_energy_data", return_value={"meter_ids": ["333"]}):
        await coord._async_update_data()
        assert set(entry.data[CONF_KNOWN_METER_IDS]) == {"111", "222", "333"}
        assert coord._is_stale() is False
        await coord._async_update_data()
    assert coord._is_stale() is False


async def test_unload_cancels_deferred_statistics_import(hass: HomeAssistant) -> None:
    """Entry unload removes the HA-started callback before it can import."""
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id="12345", data={CONF_OKTA_COOKIES: "idx=test"}
    )
    entry.add_to_hass(hass)
    with patch.object(
        PsegDataUpdateCoordinator, "async_config_entry_first_refresh", new_callable=AsyncMock
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    coord = hass.data[DOMAIN][entry.entry_id]
    sample = {"meter": "Meter #12345", "history_14d": [{"date": "2026-10-20", "kwh": 10.0}]}
    hass.set_state(CoreState.starting)
    with (
        patch.object(coord.client, "fetch_energy_data", return_value=sample),
        patch.object(coord, "async_record_statistics", new_callable=AsyncMock) as record,
        patch("custom_components.pseg.async_unload_entry", AsyncMock(return_value=True)),
    ):
        await coord._async_update_data()
        record.assert_not_awaited()
        assert await hass.config_entries.async_unload(entry.entry_id)
        hass.set_state(CoreState.running)
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await hass.async_block_till_done()
    record.assert_not_awaited()


async def test_stale_coordinator_skips_deferred_statistics_import(hass: HomeAssistant) -> None:
    """A replaced cookie jar retires a queued import at startup."""
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id="12345", data={CONF_OKTA_COOKIES: "idx=test"}
    )
    entry.add_to_hass(hass)
    client = PsegClient(okta_cookies="idx=test")
    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    sample = {"meter": "Meter #12345", "history_14d": [{"date": "2026-10-20", "kwh": 10.0}]}
    hass.set_state(CoreState.starting)
    with (
        patch.object(client, "fetch_energy_data", return_value=sample),
        patch.object(coord, "async_record_statistics", new_callable=AsyncMock) as record,
    ):
        await coord._async_update_data()
        hass.config_entries.async_update_entry(entry, data={**entry.data, "cookies": []})
        assert coord._is_stale() is True
        hass.set_state(CoreState.running)
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await hass.async_block_till_done()
    record.assert_not_awaited()


async def test_deferred_import_carries_hourly_records(hass: HomeAssistant) -> None:
    """A startup-deferred import keeps the hourly records and their granularity."""
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id="12345", data={CONF_OKTA_COOKIES: "idx=test"}
    )
    entry.add_to_hass(hass)
    client = PsegClient(okta_cookies="idx=test")
    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    hourly = [{"start": datetime(2026, 10, 20, 4, 0, tzinfo=UTC), "kwh": 10.0}]
    sample = {
        "meter": "Meter #12345",
        "history_14d": [{"date": "2026-10-20", "kwh": 10.0, "cost": 2.47}],
        "daily_records": [{"date": "2026-10-20", "kwh": 10.0, "cost": 2.47}],
        "hourly_records": hourly,
        "hourly_granularity": "hourly",
    }

    hass.set_state(CoreState.starting)
    with (
        patch.object(client, "fetch_energy_data", return_value=sample),
        patch.object(coord, "async_record_statistics", return_value=None) as record,
    ):
        await coord._async_update_data()
        record.assert_not_awaited()

        hass.set_state(CoreState.running)
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await hass.async_block_till_done()

    record.assert_awaited_once_with(
        sample["daily_records"],
        meter_id="12345",
        hourly_records=hourly,
        hourly_granularity="hourly",
    )


async def test_poll_uses_daily_records_not_hybrid_history(hass: HomeAssistant) -> None:
    """Statistics validation always receives the authoritative daily records."""
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id="12345", data={CONF_OKTA_COOKIES: "idx=test"}
    )
    entry.add_to_hass(hass)
    client = PsegClient(okta_cookies="idx=test")
    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    hybrid = [{"date": "2026-10-20", "kwh": 23.98, "cost": 5.92}]
    daily = [{"date": "2026-10-20", "kwh": 24.02, "cost": 5.93}]
    hourly = [{"start": datetime(2026, 10, 20, 4, 0, tzinfo=UTC), "kwh": 1.0}]
    sample = {
        "meter": "Meter #12345",
        "history_14d": hybrid,
        "daily_records": daily,
        "hourly_records": hourly,
        "hourly_granularity": "hourly",
    }

    with (
        patch.object(client, "fetch_energy_data", return_value=sample),
        patch.object(coord, "async_record_statistics", return_value=None) as record,
    ):
        data = await coord._async_update_data()

    assert data["history_14d"] == hybrid
    record.assert_awaited_once_with(
        daily,
        meter_id="12345",
        hourly_records=hourly,
        hourly_granularity="hourly",
    )


async def test_statistics_conflict_does_not_fail_the_poll(hass: HomeAssistant) -> None:
    """A rejected conflicting import is logged; sensor data still updates."""
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id="12345", data={CONF_OKTA_COOKIES: "idx=test"}
    )
    entry.add_to_hass(hass)
    client = PsegClient(okta_cookies="idx=test")
    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    sample = {
        "meter": "Meter #12345",
        "latest_kwh": 10.0,
        "history_14d": [{"date": "2026-10-20", "kwh": 10.0, "cost": 2.47}],
        "daily_records": [{"date": "2026-10-20", "kwh": 10.0, "cost": 2.47}],
    }

    with (
        patch.object(client, "fetch_energy_data", return_value=sample),
        patch.object(
            coord,
            "async_record_statistics",
            side_effect=PsegStatisticsConflictError("conflict"),
        ),
    ):
        data = await coord._async_update_data()

    assert data["latest_kwh"] == 10.0
    assert coord.status == "connected"
    assert coord.auth_required is False


async def test_consumption_sensor_exposes_hourly_provenance(hass: HomeAssistant) -> None:
    """The sensor reports explicit granularity and completeness attributes."""
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id="12345", data={CONF_OKTA_COOKIES: "idx=test"}
    )
    entry.add_to_hass(hass)
    client = PsegClient(okta_cookies="idx=test")
    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    coord.async_set_updated_data(
        {
            "latest_kwh": 10.0,
            "history_14d": [],
            "statistics_granularity": "hourly",
            "hourly_complete_days": 3,
            "hourly_incomplete_days": 1,
        }
    )

    consumption = PsegElectricityConsumptionSensor(coord, entry)
    attrs = consumption.extra_state_attributes
    assert attrs["statistics_granularity"] == "hourly"
    assert attrs["statistics_hourly_complete_days"] == 3
    assert attrs["statistics_hourly_incomplete_days"] == 1
    assert attrs["statistics_last_import"] is None

    status = PsegConnectionStatusSensor(coord, entry)
    assert status.extra_state_attributes["statistics_imports_enabled"] is True


async def test_poll_persists_a_spent_renewal_slot_without_cookie_values(
    hass: HomeAssistant,
) -> None:
    """A poll-side renewal spends the shared budget and stores no cookie material."""
    jar = [
        {
            "name": "MM_RememberMe",
            "value": "REMEMBER_SECRET",
            "domain": PORTAL_HOST,
            "path": "/",
            "secure": True,
        }
    ]
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id="12345",
        data={"cookies": [dict(c) for c in jar]},
    )
    entry.add_to_hass(hass)
    client = PsegClient(cookie_list=[dict(c) for c in jar])
    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)

    def poll(days_back: int = 14) -> dict:
        client._renewal_admission.reserve(datetime.now(UTC))
        return {"history_14d": [], "daily_records": []}

    with patch.object(client, "fetch_energy_data", side_effect=poll):
        await coord._async_update_data()

    admission = entry.data[CONF_RENEWAL_ADMISSION]
    assert admission["sequences"] == 1
    assert "REMEMBER_SECRET" not in str(admission)
    assert "MM_RememberMe" not in str(admission)


async def test_unconfirmed_cookie_transaction_is_not_persisted(
    hass: HomeAssistant,
) -> None:
    """A rolled-back renewal may not replace the entry's confirmed jar."""
    jar = [
        {
            "name": "MM_SID",
            "value": "CONFIRMED_SID",
            "domain": PORTAL_HOST,
            "path": "/",
            "secure": True,
        }
    ]
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id="12345",
        data={"cookies": [dict(c) for c in jar]},
    )
    entry.add_to_hass(hass)
    client = PsegClient(cookie_list=[dict(c) for c in jar])
    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    client.session.cookies.set("MM_SID", "ROTATED", domain=PORTAL_HOST, path="/")
    client.cookies_confirmed = False

    await coord._async_persist_cookies()

    assert entry.data["cookies"] == jar


async def test_retired_poll_result_is_not_published(hass: HomeAssistant) -> None:
    """A poll that outlived a reauth must not publish status or overwrite the new jar."""
    old_jar = [{"name": "idx", "value": "OLD", "domain": OKTA_HOST, "path": "/"}]
    new_jar = [{"name": "idx", "value": "NEW", "domain": OKTA_HOST, "path": "/"}]
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id="12345",
        data={"cookies": [dict(c) for c in old_jar]},
    )
    entry.add_to_hass(hass)
    client = PsegClient(okta_cookies="idx=OLD")
    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    coord.status = "error"

    # Reauth replaced the jar while this poll was in flight.
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "cookies": [dict(c) for c in new_jar]}
    )
    with patch.object(
        client,
        "fetch_energy_data",
        return_value={"history_14d": [], "daily_records": []},
    ):
        with pytest.raises(UpdateFailed):
            await coord._async_update_data()

    assert coord.status == "error"
    assert coord.last_successful_update is None
    assert coord.next_update_time is None
    assert entry.data["cookies"] == new_jar


async def test_coordinator_cost_mode_properties(hass: HomeAssistant) -> None:
    """The coordinator exposes cost mode properties backed by the cost store."""
    entry = MockConfigEntry(domain=DOMAIN, entry_id="coord_cost_props", data={})
    entry.add_to_hass(hass)
    client = PsegClient()
    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)

    assert coord.cost_mode == "off"
    assert coord.cost_readiness_reason == "mode_off"

    await coord.async_set_cost_mode("evidence")
    assert coord.cost_mode == "evidence"


async def test_cost_permit_is_reserved_before_fetch(hass: HomeAssistant) -> None:
    """Contract: Cost permit is durably reserved in evidence store BEFORE executor fetch."""
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.pseg.const import COST_MODE_EVIDENCE, DOMAIN
    from custom_components.pseg.cost_evidence import NY_TZ

    entry = MockConfigEntry(domain=DOMAIN, entry_id="test-entry-reserve", data={})
    entry.add_to_hass(hass)
    coord = PsegDataUpdateCoordinator(hass, PsegClient(), {}, config_entry=entry)
    await coord.cost_store.async_load()
    await coord.cost_store.async_set_mode(COST_MODE_EVIDENCE)

    observed_permit_ids = []
    observed_store_readiness = []

    def mock_fetch(days=14, cost_permit=None):
        if cost_permit:
            observed_permit_ids.append(cost_permit.permit_id)
            ny_date = dt_util.now(NY_TZ).date()
            observed_store_readiness.append(coord.cost_store.get_readiness_reason(ny_date))
        return {
            "identity_confirmed": True,
            "contributing_meter_ids": ["12345678"],
            "meter_ids": ["12345678"],
            "daily_records": [],
            "history_14d": [],
        }

    with patch.object(coord.client, "fetch_energy_data", side_effect=mock_fetch):
        await coord._async_update_data()

    assert len(observed_permit_ids) == 1
    # Under mutant reserve_after_fetch, permit_id is "unreserved"
    assert observed_permit_ids[0] != "unreserved"
    # Under mutant reserve_after_fetch, store readiness is still "ready" during fetch
    assert observed_store_readiness[0] == "budget_exhausted_for_today"


async def test_raise_auth_issues_clears_legacy_repair_issue_while_notifying(
    hass: HomeAssistant,
) -> None:
    """Raising a new auth notification removes any legacy repair issue immediately."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id="12345",
        data={CONF_OKTA_COOKIES: "idx=test"},
    )
    entry.add_to_hass(hass)
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"reauth_required_{entry.entry_id}",
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key="reauth_required",
    )
    client = PsegClient(okta_cookies="idx=test")
    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    coord.auth_required = True
    coord._raise_auth_issues("expired")

    assert ir.async_get(hass).async_get_issue(DOMAIN, f"reauth_required_{entry.entry_id}") is None
    notif = hass.data.get(persistent_notification.DOMAIN, {}).get(f"pseg_reauth_{entry.entry_id}")
    assert notif is not None
    assert "[Settings > Devices & Services > PSE&G](/config/integrations/integration/pseg)" in notif["message"]
    assert "**Re-authenticate**" in notif["message"]
    assert "CAPTCHA" in notif["message"]


async def test_backfill_auth_expiry_starts_reauth_notifies_and_persists_session(
    hass: HomeAssistant,
) -> None:
    """Terminal session expiry in backfill starts reauth, notifies, clears legacy issue, and hands off."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id="12345",
        data={
            "cookies": [
                {"name": "MM_SID", "value": "OLD", "domain": PORTAL_HOST, "path": "/", "secure": True}
            ]
        },
    )
    entry.add_to_hass(hass)
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"reauth_required_{entry.entry_id}",
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key="reauth_required",
    )
    client = PsegClient(cookie_list=list(entry.data["cookies"]))
    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)

    def expired_backfill(_start: str, _end: str, _chunk: int) -> list:
        client.session.cookies.set("MM_SID", "RENEWED", domain=PORTAL_HOST, path="/")
        client.cookies_confirmed = True
        client._capture_confirmed_session()
        client._mark_auth_failure(AUTH_REASON_OKTA_SESSION_EXPIRED)
        raise PsegOktaSessionExpired("session expired in backfill")

    with (
        patch.object(client, "fetch_history_range", side_effect=expired_backfill),
        pytest.raises(PsegOktaSessionExpired, match="session expired in backfill"),
    ):
        await coord.async_backfill_history("2026-10-01", "2026-10-02")
    await hass.async_block_till_done()

    assert coord.auth_required is True
    assert coord.status == "auth_required"
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"reauth_required_{entry.entry_id}") is None
    assert f"pseg_reauth_{entry.entry_id}" in hass.data.get(persistent_notification.DOMAIN, {})
    flows = [
        f
        for f in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if f["context"]["source"] == "reauth"
    ]
    assert len(flows) == 1
    assert flows[0]["context"]["entry_id"] == entry.entry_id
    # Confirmed session handoff still ran in finally before propagation.
    assert any(c["value"] == "RENEWED" for c in entry.data["cookies"])


async def test_backfill_dedupes_repeated_expiry_and_ignores_transient_or_retired(
    hass: HomeAssistant,
) -> None:
    """Repeated expiry deduplicates; transient errors and retired owners create no prompt."""
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id="12345", data={CONF_OKTA_COOKIES: "idx=test"}
    )
    entry.add_to_hass(hass)
    client = PsegClient(okta_cookies="idx=test")
    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)

    # 1. Transient error creates no notification or reauth flow.
    with (
        patch.object(client, "fetch_history_range", side_effect=PsegTransientError("503")),
        pytest.raises(PsegTransientError),
    ):
        await coord.async_backfill_history("2026-10-01", "2026-10-02")
    await hass.async_block_till_done()
    assert coord.auth_required is False
    assert f"pseg_reauth_{entry.entry_id}" not in hass.data.get(persistent_notification.DOMAIN, {})
    assert hass.config_entries.flow.async_progress_by_handler(DOMAIN) == []

    # 2. Repeated terminal expiry starts one flow and one notification.
    with patch.object(client, "fetch_history_range", side_effect=PsegOktaSessionExpired("expired")):
        with pytest.raises(PsegOktaSessionExpired):
            await coord.async_backfill_history("2026-10-01", "2026-10-02")
        await hass.async_block_till_done()
        with pytest.raises(PsegOktaSessionExpired):
            await coord.async_backfill_history("2026-10-01", "2026-10-02")
        await hass.async_block_till_done()

    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert len(flows) == 1
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"reauth_required_{entry.entry_id}") is None

    # 3. Retired coordinator does not mutate auth state or start prompts.
    entry2 = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id="67890", data={CONF_OKTA_COOKIES: "idx=two"}
    )
    entry2.add_to_hass(hass)
    client2 = PsegClient(okta_cookies="idx=two")
    retired = PsegDataUpdateCoordinator(hass, client2, dict(entry2.data), config_entry=entry2)
    retired._stopped = True
    with (
        patch.object(client2, "fetch_history_range", side_effect=PsegOktaSessionExpired("retired")),
        pytest.raises(PsegOktaSessionExpired),
    ):
        await retired.async_backfill_history("2026-10-01", "2026-10-02")
    await hass.async_block_till_done()
    assert retired.auth_required is False
    assert f"pseg_reauth_{entry2.entry_id}" not in hass.data.get(persistent_notification.DOMAIN, {})
    assert all(f["context"]["entry_id"] != entry2.entry_id for f in hass.config_entries.flow.async_progress_by_handler(DOMAIN))


async def test_setup_auth_failure_starts_built_in_reauth_without_custom_issue(
    hass: HomeAssistant,
) -> None:
    """Initial setup ConfigEntryAuthFailed triggers HA's built-in reauth flow and notification."""
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id="12345", data={CONF_OKTA_COOKIES: "idx=test"}
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.pseg.pseg_client.PsegClient.fetch_energy_data",
        side_effect=PsegOktaSessionExpired("expired at setup"),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id) is False
        await hass.async_block_till_done()

    flows = [
        f
        for f in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if f["context"]["source"] == "reauth"
    ]
    assert len(flows) == 1
    assert flows[0]["context"]["entry_id"] == entry.entry_id
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"reauth_required_{entry.entry_id}") is None
    assert f"pseg_reauth_{entry.entry_id}" in hass.data.get(persistent_notification.DOMAIN, {})


async def test_second_entry_auth_isolation(hass: HomeAssistant) -> None:
    """Auth expiry and legacy cleanup on one entry never alter a second entry."""
    entry_a = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id="11111", data={CONF_OKTA_COOKIES: "idx=a"}
    )
    entry_b = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id="22222", data={CONF_OKTA_COOKIES: "idx=b"}
    )
    entry_a.add_to_hass(hass)
    entry_b.add_to_hass(hass)
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"reauth_required_{entry_b.entry_id}",
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key="reauth_required",
    )

    client_a = PsegClient(okta_cookies="idx=a")
    coord_a = PsegDataUpdateCoordinator(hass, client_a, dict(entry_a.data), config_entry=entry_a)
    client_b = PsegClient(okta_cookies="idx=b")
    coord_b = PsegDataUpdateCoordinator(hass, client_b, dict(entry_b.data), config_entry=entry_b)

    with patch.object(client_a, "keepalive", side_effect=PsegOktaSessionExpired("expired")):
        await coord_a._async_keepalive(datetime.now(UTC))
        await hass.async_block_till_done()

    assert coord_a.auth_required is True
    assert coord_b.auth_required is False
    assert f"pseg_reauth_{entry_a.entry_id}" in hass.data.get(persistent_notification.DOMAIN, {})
    assert f"pseg_reauth_{entry_b.entry_id}" not in hass.data.get(persistent_notification.DOMAIN, {})
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"reauth_required_{entry_b.entry_id}") is not None
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [f["context"]["entry_id"] for f in flows] == [entry_a.entry_id]

