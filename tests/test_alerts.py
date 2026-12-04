"""Tests for FireBoard probe alerts (read from / written to FireBoard Cloud)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.exceptions import HomeAssistantError

from custom_components.fireboard.alerts import (
    BOUND_MAX,
    BOUND_MIN,
    alert_thresholds,
    alert_value,
    build_channel_payload,
    with_alert_value,
)
from custom_components.fireboard.api_client import (
    FireBoardApiClient,
    FireBoardApiClientCommunicationError,
)
from custom_components.fireboard.const import DOMAIN
from custom_components.fireboard.coordinator import FireBoardDataUpdateCoordinator

UUID = "dev-1"

# A channel as devices.json returns it (shape verified on a real account).
CHANNEL = {
    "id": 55669558,
    "channel": 1,
    "channel_label": "Meat 1",
    "enabled": True,
    "color_hex": "E8A00C",
    "color_id": 9,
    "sessionid": 11651093,
    "state": True,
    "created": "2026-08-09T12:37:58Z",
    "alerts": [
        {
            "id": 501,
            "temp_max": 63.0,
            "temp_min": None,
            "notify_app": True,
            "notify_email": False,
            "notify_sms": False,
            "minutes_buffer": 0,
            "minutes_repeat": 30,
            # Extra fields FireBoard returns (seen live) but the app never
            # sends back; they must be left out of the payload.
            "enabled": True,
            "session_id": 12304065,
            "device_id": 353496,
            "channel": 1,
            "created": "2026-12-04T21:31:36.356Z",
            "time_start": None,
            "time_stop": None,
        }
    ],
}


def test_read_thresholds():
    """Values come from the first alert carrying each bound."""
    channel = {"alerts": ["junk", {"temp_min": 100}, {"temp_max": "63"}]}
    assert alert_thresholds(channel) == (100.0, 63.0)
    assert alert_value({"alerts": [{"temp_max": "bad"}]}, BOUND_MAX) is None
    assert alert_thresholds({}) == (None, None)


def test_edit_existing_alert_keeps_its_other_settings():
    """Changing a bound edits the existing alert in place."""
    alerts = with_alert_value(CHANNEL, BOUND_MAX, 65)
    assert alerts == [{**CHANNEL["alerts"][0], "temp_max": 65.0}]
    assert CHANNEL["alerts"][0]["temp_max"] == 63.0  # input not mutated


def test_add_min_to_existing_alert():
    """A second bound goes on the existing alert, like the app's form."""
    alerts = with_alert_value(CHANNEL, BOUND_MIN, 40)
    assert len(alerts) == 1
    assert alerts[0]["temp_min"] == 40.0
    assert alerts[0]["temp_max"] == 63.0


def test_new_alert_uses_app_defaults():
    """A probe without alerts gets one with the app's defaults."""
    alerts = with_alert_value({"alerts": []}, BOUND_MAX, 63)
    assert alerts == [
        {
            "id": -1,
            "notify_app": True,
            "notify_email": False,
            "notify_sms": False,
            "minutes_buffer": 0,
            "minutes_repeat": 30,
            "temp_max": 63.0,
        }
    ]


def test_clear_bound_and_remove_empty_alert():
    """Clearing the only bound removes the alert; clearing nothing is a no-op."""
    assert with_alert_value(CHANNEL, BOUND_MAX, None) == []
    both = {"alerts": [{"id": 1, "temp_max": 90, "temp_min": 40}]}
    assert with_alert_value(both, BOUND_MAX, None) == [
        {"id": 1, "temp_max": None, "temp_min": 40}
    ]
    assert with_alert_value(CHANNEL, BOUND_MIN, None) == CHANNEL["alerts"]


def test_channel_payload_matches_app():
    """The body mirrors FBChannel.toJSON, with id -1 and nulls left out."""
    alerts = with_alert_value(CHANNEL, BOUND_MAX, 65)
    assert build_channel_payload(UUID, CHANNEL, alerts) == {
        "id": -1,
        "channel": 1,
        "channel_label": "Meat 1",
        "enabled": True,
        "color": "E8A00C",
        "device_id": UUID,
        "alerts": [
            {
                "id": 501,
                "notify_app": True,
                "notify_email": False,
                "notify_sms": False,
                "temp_max": 65.0,
                "minutes_buffer": 0,
                "minutes_repeat": 30,
            }
        ],
    }


async def test_api_update_channel_posts_to_channel_json():
    """update_channel POSTs to devices/<uuid>/channel.json."""
    session = MagicMock()
    response = MagicMock(status=200, raise_for_status=MagicMock())
    response.json = AsyncMock(return_value={})
    session.request = AsyncMock(return_value=response)
    client = FireBoardApiClient("a@b.c", "pw", session)
    client._token = "tok"
    client._cookie_jar = [MagicMock(key="sessionid", value="s")]

    await client.update_channel(UUID, {"id": -1, "channel": 1})
    method, url = session.request.call_args.args
    assert method == "POST"
    assert url.endswith(f"/devices/{UUID}/channel.json")
    assert session.request.call_args.kwargs["json"] == {"id": -1, "channel": 1}


@pytest.fixture
def coordinator(hass, mock_config_entry_data):
    """Return a coordinator holding one device with CHANNEL."""
    import copy

    coord = FireBoardDataUpdateCoordinator(
        hass, ConfigEntry(domain=DOMAIN, data=mock_config_entry_data)
    )
    coord.client = AsyncMock()
    coord.data = {
        UUID: {
            "online": False,
            "device_info": {
                "title": "Kamado",
                "degreetype": 1,
                "channels": [copy.deepcopy(CHANNEL)],
            },
        }
    }
    return coord


async def test_set_probe_alert_saves_and_updates_locally(coordinator):
    """The coordinator sends the channel and reflects the change at once."""
    await coordinator.async_set_probe_alert(UUID, 1, BOUND_MAX, 70)

    device_uuid, payload = coordinator.client.update_channel.call_args.args
    assert device_uuid == UUID
    assert payload["alerts"][0]["temp_max"] == 70.0
    channel = coordinator.data[UUID]["device_info"]["channels"][0]
    assert alert_value(channel, BOUND_MAX) == 70.0


async def test_set_probe_alert_errors(coordinator):
    """Unknown probes and API failures surface as HomeAssistantError."""
    with pytest.raises(HomeAssistantError, match="not found"):
        await coordinator.async_set_probe_alert(UUID, 9, BOUND_MAX, 70)

    coordinator.client.update_channel.side_effect = (
        FireBoardApiClientCommunicationError("down")
    )
    with pytest.raises(HomeAssistantError, match="did not accept"):
        await coordinator.async_set_probe_alert(UUID, 1, BOUND_MAX, 70)
    channel = coordinator.data[UUID]["device_info"]["channels"][0]
    assert alert_value(channel, BOUND_MAX) == 63.0  # unchanged on failure


async def test_probe_alert_entities_per_device(hass, coordinator):
    """Each probe gets a maximum and a minimum alert entity on its device."""
    from custom_components.fireboard import number

    entry = ConfigEntry(domain=DOMAIN, options={"drive_controls": False})
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    entities: list = []
    await number.async_setup_entry(hass, entry, entities.extend)

    names = sorted(e.name for e in entities)
    assert names == ["Kamado Meat 1 Maximum Alert", "Kamado Meat 1 Minimum Alert"]
    high = next(e for e in entities if e.name.endswith("Maximum Alert"))
    low = next(e for e in entities if e.name.endswith("Minimum Alert"))

    assert high.unique_id == f"{UUID}_alert_1_max"
    assert high.device_info.identifiers == {(DOMAIN, UUID)}
    assert high.native_value == 63.0
    assert high.native_unit_of_measurement == "°C"
    assert high._attr_entity_category == "config"
    assert high.available is True  # editable while the device is offline
    assert high.extra_state_attributes == {
        "fireboard_app_notification": True,
        "fireboard_email_notification": False,
        "fireboard_sms_notification": False,
    }
    assert low.native_value is None
    assert low.extra_state_attributes == {}

    await low.async_set_native_value(40)
    assert (
        coordinator.client.update_channel.call_args.args[1]["alerts"][0]["temp_min"]
        == 40.0
    )

    await high.async_set_native_value(0)  # 0 removes the maximum alert
    channel = coordinator.data[UUID]["device_info"]["channels"][0]
    assert alert_value(channel, BOUND_MAX) is None
    assert alert_value(channel, BOUND_MIN) == 40.0


async def test_probe_alert_unit_fahrenheit_and_missing_channel(hass, coordinator):
    """Fahrenheit accounts get °F; a vanished probe makes the entity unavailable."""
    from custom_components.fireboard.number import FireBoardProbeAlertNumber

    entity = FireBoardProbeAlertNumber(coordinator, UUID, 1, BOUND_MAX)
    coordinator.data[UUID]["device_info"]["degreetype"] = 2
    assert entity.native_unit_of_measurement == "°F"
    coordinator.data[UUID]["device_info"]["channels"] = []
    assert entity.available is False
