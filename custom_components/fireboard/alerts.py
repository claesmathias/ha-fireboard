"""FireBoard probe alerts, read from and written to FireBoard Cloud.

Each probe (channel) in devices.json carries a list of alerts, configured in
the FireBoard app. This module mirrors the app's (v4.5.2) data model
(FBChannel / FBAlert) so Home Assistant can show and edit the same alerts.
"""

from __future__ import annotations

import copy
from typing import Any

BOUND_MAX = "temp_max"
BOUND_MIN = "temp_min"

# Fields of an alert as the app sends them (FBAlert.toJSON).
ALERT_FIELDS = (
    "id",
    "notify_app",
    "notify_email",
    "notify_sms",
    "temp_max",
    "temp_min",
    "time_start",
    "time_stop",
    "minutes_buffer",
    "minutes_repeat",
)

# Defaults of a new alert in the app (FBAlert field initialisers).
NEW_ALERT_DEFAULTS = {
    "notify_app": True,
    "notify_email": False,
    "notify_sms": False,
    "minutes_buffer": 0,
    "minutes_repeat": 30,
}


def channel_alerts(channel: dict[str, Any]) -> list[dict[str, Any]]:
    """Return a probe's alerts, ignoring malformed entries."""
    return [a for a in channel.get("alerts") or [] if isinstance(a, dict)]


def alert_value(channel: dict[str, Any], bound: str) -> float | None:
    """Return the first alert's value for a bound (temp_max / temp_min)."""
    for alert in channel_alerts(channel):
        value = alert.get(bound)
        if value is not None:
            try:
                return float(value)
            except (TypeError, ValueError):
                continue
    return None


def alert_thresholds(channel: dict[str, Any]) -> tuple[float | None, float | None]:
    """Return a probe's (minimum, maximum) alert temperatures."""
    return alert_value(channel, BOUND_MIN), alert_value(channel, BOUND_MAX)


def with_alert_value(
    channel: dict[str, Any], bound: str, value: float | None
) -> list[dict[str, Any]]:
    """Return the probe's alert list with one bound set or cleared.

    Edits the first alert that already has this bound, else the first alert,
    else adds a new alert with the app's defaults and a temporary negative
    id (the app's addEmptyAlert; FireBoard assigns the real id). Clearing
    the last bound of an alert removes that alert.
    """
    alerts = copy.deepcopy(channel_alerts(channel))
    target = next((a for a in alerts if a.get(bound) is not None), None)

    if value is None:
        if target is None:
            return alerts
        target[bound] = None
        if target.get(BOUND_MIN) is None and target.get(BOUND_MAX) is None:
            alerts.remove(target)
        return alerts

    if target is None:
        target = alerts[0] if alerts else None
    if target is None:
        ids = [a.get("id") for a in alerts if isinstance(a.get("id"), int)]
        target = {"id": min([0, *ids]) - 1, **NEW_ALERT_DEFAULTS}
        alerts.append(target)
    target[bound] = float(value)
    return alerts


def build_channel_payload(
    device_uuid: str, channel: dict[str, Any], alerts: list[dict[str, Any]]
) -> dict[str, Any]:
    """Build the channel.json body the app sends (FBChannel.toJSON).

    id -1 addresses the probe's current configuration, as the app does for
    the running cook. Null values are left out, as Android's JSONObject does.
    """
    payload: dict[str, Any] = {
        "id": -1,
        "channel": channel.get("channel"),
        "channel_label": channel.get("channel_label"),
        "enabled": channel.get("enabled", True),
        "color": channel.get("color_hex") or channel.get("color"),
        "device_id": device_uuid,
        "alerts": [
            {k: alert[k] for k in ALERT_FIELDS if alert.get(k) is not None}
            for alert in alerts
        ],
    }
    return {k: v for k, v in payload.items() if v is not None}
