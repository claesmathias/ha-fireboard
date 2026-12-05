"""Built-in notifications for FireBoard, configured from the options dialog.

Mirrors the FireBoard app's own alerts (probe above target / below minimum)
and adds a few Home Assistant extras: a live cook notification that updates
in place, Drive lid-open, device offline and low battery alerts.

Alerts fire when a value *crosses* its threshold, never on the first value
seen after startup -- otherwise every Home Assistant restart (or settings
change, which reloads the integration) would re-send alerts for a cook
that's already done.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr

from .alerts import alert_thresholds
from .const import (
    CONF_BATTERY_LOW_THRESHOLD,
    CONF_NOTIFY_BATTERY,
    CONF_NOTIFY_LID,
    CONF_NOTIFY_LIVE,
    CONF_NOTIFY_OFFLINE,
    CONF_NOTIFY_PROBE_ALERTS,
    CONF_NOTIFY_TARGETS,
    DEFAULT_BATTERY_LOW_THRESHOLD,
    DOMAIN,
    NOTIFY_TARGET_PERSISTENT,
)
from .util import drive_mode

_LOGGER = logging.getLogger(__name__)

# Degrees a probe must move back past its threshold before the alert can
# fire again, so a reading hovering around the target doesn't spam.
HYSTERESIS = 1.0

ALERT_DATA = {
    # iOS: break through Focus modes. Android: heads-up, delivered at once.
    "push": {"interruption-level": "time-sensitive"},
    "priority": "high",
    "ttl": 0,
    "channel": "FireBoard alerts",
}
LIVE_DATA = {
    # live_update turns the notification into an iOS Live Activity (Lock
    # Screen / Dynamic Island) or an Android 16 Live Update; resending with
    # the same tag updates it in place. Requires Home Assistant 2026.7+.
    "live_update": True,
    "silent": True,  # iOS: quiet, low-priority updates
    "alert_once": True,  # Android: sound only when it starts
    "sticky": True,
    "notification_icon": "mdi:grill",
    "notification_icon_color": "#E8A00C",
    "color": "#E8A00C",
    "channel": "FireBoard live",
}

# iOS ends a Live Activity after at most 8 hours; restart it a little
# before that so long cooks (brisket, pork shoulder) stay visible.
LIVE_ACTIVITY_MAX_AGE = timedelta(hours=7, minutes=45)


def _to_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _fmt(value: float | None, unit: str) -> str:
    if value is None:
        return "–"
    return f"{value:.0f}{unit}"


@dataclass
class _ProbeState:
    """Edge-detection state for one probe."""

    high_armed: bool | None = None  # None = no reading seen yet
    low_armed: bool | None = None


@dataclass
class _DeviceState:
    """Edge-detection state for one device."""

    online: bool | None = None
    lid_paused: bool | None = None
    battery_low: bool | None = None
    live_message: str | None = None
    live_started: datetime | None = None
    probes: dict[int, _ProbeState] = field(default_factory=dict)


class FireBoardNotifier:
    """Send notifications based on coordinator data and the entry's options."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, coordinator) -> None:
        """Initialize the notifier."""
        self.hass = hass
        self.entry = entry
        self.coordinator = coordinator
        self._devices: dict[str, _DeviceState] = {}

    @property
    def _options(self) -> dict[str, Any]:
        return dict(self.entry.options or {})

    @property
    def targets(self) -> list[str]:
        """Return the notify targets chosen in the options."""
        return list(self._options.get(CONF_NOTIFY_TARGETS) or [])

    @callback
    def async_handle_update(self) -> None:
        """Coordinator listener: evaluate alerts on every data update."""
        if not self.targets or not self.coordinator.data:
            return
        self.hass.async_create_task(self.async_process())

    async def async_process(self) -> None:
        """Check every device for alert conditions and send notifications."""
        options = self._options
        for device_uuid, data in (self.coordinator.data or {}).items():
            state = self._devices.setdefault(device_uuid, _DeviceState())
            device_info = data.get("device_info", {})
            title = device_info.get("title") or "FireBoard"

            online = bool(data.get("online"))
            if options.get(CONF_NOTIFY_OFFLINE) and state.online and not online:
                await self._send(
                    f"{title} is offline",
                    "FireBoard Cloud has not received data from the device for "
                    "several minutes. Check its power supply and WiFi connection.",
                    tag=f"fireboard_{device_uuid}_offline",
                    device_uuid=device_uuid,
                )
            if state.online is False and online:
                await self._clear(f"fireboard_{device_uuid}_offline")
            state.online = online

            if options.get(CONF_NOTIFY_PROBE_ALERTS):
                await self._check_probes(device_uuid, data, state, title)

            if options.get(CONF_NOTIFY_LID):
                await self._check_lid(device_uuid, data, state, title)

            if options.get(CONF_NOTIFY_BATTERY):
                await self._check_battery(device_uuid, data, state, title)

            if options.get(CONF_NOTIFY_LIVE):
                await self._update_live(device_uuid, data, state, title)

    async def _check_probes(
        self,
        device_uuid: str,
        data: dict[str, Any],
        state: _DeviceState,
        title: str,
    ) -> None:
        readings = {
            ch.get("channel"): ch
            for ch in data.get("temperatures", {}).get("channels", [])
        }
        for channel_config in data.get("device_info", {}).get("channels", []):
            channel = channel_config.get("channel")
            if channel is None:
                continue
            reading = readings.get(channel) or {}
            temp = _to_float(reading.get("current_temp"))
            if temp is None:
                continue

            # The alerts configured in FireBoard (app or Home Assistant).
            low, high = alert_thresholds(channel_config)

            unit = "°C" if reading.get("degreetype") == 1 else "°F"
            label = channel_config.get("channel_label") or f"Probe {channel}"
            probe = state.probes.setdefault(channel, _ProbeState())

            if high is not None:
                if temp >= high:
                    if probe.high_armed:
                        await self._send(
                            f"{label} reached target temperature",
                            f"{title}: {label} is at {_fmt(temp, unit)} "
                            f"(target {_fmt(high, unit)}).",
                            tag=f"fireboard_{device_uuid}_{channel}_high",
                            device_uuid=device_uuid,
                        )
                    probe.high_armed = False
                elif temp <= high - HYSTERESIS or probe.high_armed is None:
                    probe.high_armed = True

            if low is not None:
                if temp < low:
                    if probe.low_armed:
                        await self._send(
                            f"{label} below minimum temperature",
                            f"{title}: {label} is at {_fmt(temp, unit)} "
                            f"(minimum {_fmt(low, unit)}).",
                            tag=f"fireboard_{device_uuid}_{channel}_low",
                            device_uuid=device_uuid,
                        )
                    probe.low_armed = False
                elif temp >= low + HYSTERESIS:
                    probe.low_armed = True

    async def _check_lid(
        self,
        device_uuid: str,
        data: dict[str, Any],
        state: _DeviceState,
        title: str,
    ) -> None:
        drive_status = data.get("drive_status") or {}
        paused = bool(drive_status.get("lid_paused"))
        if state.lid_paused is False and paused:
            await self._send(
                "Drive paused",
                f"{title}: the FireBoard Drive has paused the fan because the "
                "lid is open.",
                tag=f"fireboard_{device_uuid}_lid",
                device_uuid=device_uuid,
            )
        if state.lid_paused and not paused:
            await self._clear(f"fireboard_{device_uuid}_lid")
        state.lid_paused = paused

    async def _check_battery(
        self,
        device_uuid: str,
        data: dict[str, Any],
        state: _DeviceState,
        title: str,
    ) -> None:
        reading = _to_float(data.get("device_info", {}).get("last_battery_reading"))
        if reading is None:
            return
        percent = round(reading * 100)
        threshold = self._options.get(
            CONF_BATTERY_LOW_THRESHOLD, DEFAULT_BATTERY_LOW_THRESHOLD
        )
        low = percent < threshold
        if state.battery_low is False and low:
            await self._send(
                f"{title} battery low",
                f"Battery level is {percent}%.",
                tag=f"fireboard_{device_uuid}_battery",
                device_uuid=device_uuid,
            )
        state.battery_low = low

    async def _update_live(
        self,
        device_uuid: str,
        data: dict[str, Any],
        state: _DeviceState,
        title: str,
    ) -> None:
        tag = f"fireboard_live_{device_uuid}"
        message = live_message(data) if data.get("online") else None

        if message is None:
            if state.live_message is not None:
                await self._clear(tag)
                state.live_message = None
                state.live_started = None
            return

        now = datetime.now(timezone.utc)
        if state.live_started and now - state.live_started > LIVE_ACTIVITY_MAX_AGE:
            await self._clear(tag)
            state.live_message = None
            state.live_started = None

        if message == state.live_message:
            return
        session = data.get("session") or {}
        active = bool(session) and session.get("end_time") is None
        name = (session.get("title") if active else None) or title
        await self._send(
            live_title(name),
            message,
            tag=tag,
            device_uuid=device_uuid,
            live=True,
            extra_data=live_activity_fields(data),
        )
        state.live_message = message
        if state.live_started is None:
            state.live_started = now

    async def async_send_test(self) -> tuple[list[str], list[str]]:
        """Send a test alert to every configured target.

        Uses the same delivery settings as a real probe alert, so it also
        shows whether time-sensitive alerts get through Focus / Do Not
        Disturb. Returns (delivered, failed) target lists.
        """
        failed = await self._send(
            "FireBoard test notification",
            "Notifications from the FireBoard integration are configured " "correctly.",
            tag="fireboard_test",
        )
        delivered = [t for t in self.targets if t not in failed]
        return delivered, failed

    async def _send(
        self,
        title: str,
        message: str,
        *,
        tag: str,
        device_uuid: str | None = None,
        live: bool = False,
        extra_data: dict[str, Any] | None = None,
    ) -> list[str]:
        """Send to every target; return the targets that failed."""
        extra = {
            **(LIVE_DATA if live else ALERT_DATA),
            **self._open_device_data(device_uuid),
            **(extra_data or {}),
        }
        failed: list[str] = []
        for target in self.targets:
            try:
                if target == NOTIFY_TARGET_PERSISTENT:
                    await self.hass.services.async_call(
                        "persistent_notification",
                        "create",
                        {"title": title, "message": message, "notification_id": tag},
                        blocking=True,
                    )
                else:
                    await self.hass.services.async_call(
                        "notify",
                        target,
                        {
                            "title": title,
                            "message": message,
                            "data": {"tag": tag, **extra},
                        },
                        blocking=True,
                    )
            except Exception as err:  # pylint: disable=broad-except
                failed.append(target)
                _LOGGER.warning(
                    "Could not send FireBoard notification to %s: %s", target, err
                )
        return failed

    def _open_device_data(self, device_uuid: str | None) -> dict[str, str]:
        """Return the data that makes a tap open the device page.

        ``url`` is read by the iOS app and ``clickAction`` by the Android
        app; both take a Home Assistant frontend path.
        """
        path = device_page_path(self.hass, device_uuid, self.entry.entry_id)
        return {"url": path, "clickAction": path} if path else {}

    async def _clear(self, tag: str) -> None:
        for target in self.targets:
            try:
                if target == NOTIFY_TARGET_PERSISTENT:
                    await self.hass.services.async_call(
                        "persistent_notification", "dismiss", {"notification_id": tag}
                    )
                elif target.startswith("mobile_app_"):
                    await self.hass.services.async_call(
                        "notify",
                        target,
                        {"message": "clear_notification", "data": {"tag": tag}},
                    )
            except Exception as err:  # pylint: disable=broad-except
                _LOGGER.debug("Could not clear FireBoard notification: %s", err)


def device_page_path(
    hass: HomeAssistant, device_uuid: str | None, config_entry_id: str | None = None
) -> str | None:
    """Return the frontend path of a FireBoard device's page, if registered."""
    if not device_uuid:
        return None
    identifier = (DOMAIN, device_uuid)
    try:
        registry = dr.async_get(hass)
        if config_entry_id and hasattr(registry, "async_get_device_by_identifier"):
            # Home Assistant 2026.12+: identifiers are unique per entry only.
            device = registry.async_get_device_by_identifier(
                identifier, config_entry_id
            )
        else:
            device = registry.async_get_device(identifiers={identifier})
    except Exception:  # pylint: disable=broad-except
        return None
    return f"/config/devices/device/{device.id}" if device else None


def live_message(data: dict[str, Any]) -> str | None:
    """Build the short live cook summary, or None if nothing is reading.

    Kept compact to fit a Live Activity: degrees without the unit letter
    (the account uses one unit throughout), e.g.
    "Meat 1 63°, Meat 2 58°, Grill 110°, Drive 110°/35%".
    """
    readings = {
        ch.get("channel"): ch for ch in data.get("temperatures", {}).get("channels", [])
    }
    parts: list[str] = []
    for channel_config in data.get("device_info", {}).get("channels", []):
        channel = channel_config.get("channel")
        reading = readings.get(channel) or {}
        temp = _to_float(reading.get("current_temp"))
        if temp is None:
            continue
        label = channel_config.get("channel_label") or f"Probe {channel}"
        parts.append(f"{label} {_fmt(temp, '°')}")

    if not parts:
        return None

    drivelog = data.get("device_info", {}).get("last_drivelog") or {}
    mode = drive_mode(drivelog)
    fan = _to_float(drivelog.get("driveper"))
    if mode == "Auto":
        setpoint = _fmt(_to_float(drivelog.get("setpoint")), "°")
        parts.append(
            f"Drive {setpoint}" + (f"/{fan * 100:.0f}%" if fan is not None else "")
        )
    elif mode == "Manual":
        parts.append(f"Drive {(fan or 0) * 100:.0f}%")

    return ", ".join(parts)


# FireBoard names automatic sessions like "Chicken Drumsticks- Sun Aug 9
# Session"; the date part makes Live Activity titles too long.
_AUTO_SESSION_SUFFIX = re.compile(
    r"\s*-?\s*(Mon|Tue|Wed|Thu|Fri|Sat|Sun) [A-Z][a-z]{2} \d{1,2} Session$"
)
LIVE_TITLE_MAX_LENGTH = 28


def live_title(name: str) -> str:
    """Shorten a session or device name for a Live Activity title."""
    short = _AUTO_SESSION_SUFFIX.sub("", name).strip() or name.strip()
    if len(short) > LIVE_TITLE_MAX_LENGTH:
        short = short[: LIVE_TITLE_MAX_LENGTH - 1].rstrip() + "…"
    return short


def live_activity_fields(data: dict[str, Any]) -> dict[str, Any]:
    """Return the Live Activity's compact text.

    critical_text is the short value shown in the Dynamic Island / Android
    status bar chip: the pit ("Grill"/"Pit"/"Ambient") probe if labelled as
    such, else the first probe with a reading.

    No progress bar is sent: progress in temperature doesn't reflect cook
    time (meat slows down near the end and can stall for hours), so it
    would be misleading.
    """
    readings = {
        ch.get("channel"): ch for ch in data.get("temperatures", {}).get("channels", [])
    }
    fields: dict[str, Any] = {}
    compact: str | None = None
    for channel_config in data.get("device_info", {}).get("channels", []):
        reading = readings.get(channel_config.get("channel")) or {}
        temp = _to_float(reading.get("current_temp"))
        if temp is None:
            continue
        label = (channel_config.get("channel_label") or "").lower()
        if compact is None or any(w in label for w in ("grill", "pit", "ambient")):
            compact = _fmt(temp, "°")
    if compact:
        fields["critical_text"] = compact
    return fields
