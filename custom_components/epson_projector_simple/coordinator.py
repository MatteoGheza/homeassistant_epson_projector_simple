import asyncio
import logging
import time
from datetime import timedelta
from typing import Any

from epson_projector.const import MUTE, POWER, TURN_OFF, TURN_ON
from epson_projector.projector_tcp import ProjectorTcp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

# The library logs every timeout at ERROR level, which is noisy while the projector
# is in deep standby. Silence it unless the user configured a level for it
# (e.g. `logger: logs: epson_projector: debug` in configuration.yaml).
_LIB_LOGGER = logging.getLogger("epson_projector")
if _LIB_LOGGER.level == logging.NOTSET:
    _LIB_LOGGER.setLevel(logging.CRITICAL)

_LOGGER = logging.getLogger(__name__)

STATE_OFF = "off"
STATE_ON = "on"
STATE_WARMUP = "warmup"
STATE_COOLDOWN = "cooldown"

FREEZE = "FREEZE"

POWER_CODE_MAP = {
    "00": STATE_OFF,  # standby (network off)
    "01": STATE_ON,
    "02": STATE_WARMUP,
    "03": STATE_COOLDOWN,
    "04": STATE_OFF,  # standby (network on)
    "05": STATE_OFF,  # abnormal standby
    "09": STATE_OFF,  # A/V standby
}

COMMAND_TIMEOUT = 5

INTERVAL_ON = timedelta(seconds=10)
INTERVAL_OFF = timedelta(seconds=20)
INTERVAL_TRANSITION = timedelta(seconds=5)
INTERVAL_OFFLINE = timedelta(seconds=30)

# How long after a power command the projector may be silent / drop the
# connection (network module restart, warm-up, cool-down) without being
# reported as unavailable.
TRANSITION_GRACE = 120

# Delay before re-reading the state after a command, so the projector has time
# to apply it. Optimistic state is shown in the meantime.
REFRESH_AFTER_COMMAND = 2


class EpsonCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        host: str,
        password: str,
        name: str,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=name,
            update_interval=INTERVAL_OFFLINE,
        )
        self.host = host
        # An empty password from the config flow means "no password".
        self.password = password or None
        self._device_name = name
        self.projector: ProjectorTcp | None = None

        # Serialises ALL traffic to the projector (polls and commands), so a
        # command can never race with a poll or with a connection teardown.
        self._io_lock = asyncio.Lock()
        self._transition_until = 0.0
        self._expected_power: str | None = None
        self._cancel_delayed_refresh = None

        self.data = {
            "power": STATE_OFF,
            "av_mute": False,
            "freeze": False,
            "available": False,
        }

    # ------------------------------------------------------------------ connection

    def _get_projector(self) -> ProjectorTcp:
        """Get the active projector client, or spin up a new one if missing."""
        if self.projector is None:
            self.projector = ProjectorTcp(
                host=self.host, password=self.password, on_imevent=self._on_imevent
            )
        return self.projector

    def _on_imevent(self, event) -> None:
        """Fire event if alarm or warning is present."""
        if event.alarm_type or event.warning_type:
            warning_val = event.warning_type.name if event.warning_type else None
            self.hass.bus.async_fire(
                "epson_projector_imevent",
                {
                    "host": self.host,
                    "name": self._device_name,
                    "alarm_type": event.alarm_type,
                    "warning_type": warning_val,
                },
            )

    def _drop_connection(self) -> None:
        """
        Tear down the connection.

        Must be called after ANY failed request: the projector may still answer
        it later, and that late reply would otherwise be taken as the answer to
        the next request (responses are matched only by order).
        """
        if self.projector is not None:
            try:
                self.projector.close()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Error closing projector connection: %s", err)
            self.projector = None

    async def async_shutdown(self) -> None:
        """Close the connection when the config entry is unloaded."""
        await super().async_shutdown()
        if self._cancel_delayed_refresh:
            self._cancel_delayed_refresh()
            self._cancel_delayed_refresh = None
        self._drop_connection()

    def _in_transition(self) -> bool:
        return time.monotonic() < self._transition_until

    # ---------------------------------------------------------------------- polling

    async def _async_update_data(self) -> dict[str, Any]:
        async with self._io_lock:
            return await self._async_poll()

    async def _async_poll(self) -> dict[str, Any]:
        data = dict(self.data)

        try:
            power_raw = await self._get_projector().get_property(
                POWER, timeout=COMMAND_TIMEOUT
            )
        except Exception as err:  # noqa: BLE001
            return self._handle_unreachable(data, err)

        power_state = POWER_CODE_MAP.get(power_raw) if power_raw else None
        if power_state is None:
            # ERR or an out-of-order/garbled reply: resync the connection and
            # keep the last known state instead of reporting a bogus one.
            _LOGGER.debug("Unexpected PWR? reply %r, resetting connection", power_raw)
            self._drop_connection()
            self.update_interval = INTERVAL_TRANSITION
            return data

        if not data["available"]:
            _LOGGER.info("Projector %s is reachable again", self.host)
        data["available"] = True

        if self._in_transition():
            if power_state == self._expected_power:
                self._transition_until = 0.0
            elif power_state in (STATE_ON, STATE_OFF):
                # Right after PWR ON the projector may still report standby for
                # a moment (and "on" right after PWR OFF): keep the optimistic
                # warmup/cooldown state instead of flickering back.
                power_state = data["power"]
        data["power"] = power_state

        if power_state == STATE_ON:
            self.update_interval = INTERVAL_ON
            for key, prop in (("av_mute", MUTE), ("freeze", FREEZE)):
                try:
                    raw = await self._get_projector().get_property(
                        prop, timeout=COMMAND_TIMEOUT
                    )
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Failed to read %s: %s", prop, err)
                    self._drop_connection()
                    break
                if raw is False:
                    # ERR (e.g. not supported with the current source): keep old value
                    continue
                data[key] = raw == "ON"
        else:
            data["av_mute"] = False
            data["freeze"] = False
            if power_state in (STATE_WARMUP, STATE_COOLDOWN) or self._in_transition():
                self.update_interval = INTERVAL_TRANSITION
            else:
                self.update_interval = INTERVAL_OFF

        return data

    def _handle_unreachable(self, data: dict[str, Any], err: Exception) -> dict[str, Any]:
        self._drop_connection()

        if self._in_transition():
            # Right after PWR ON/OFF the projector often stops answering or
            # resets its network interface. That is expected: keep the entity
            # available and retry quickly instead of backing off.
            _LOGGER.debug("Projector busy during power transition: %r", err)
            self.update_interval = INTERVAL_TRANSITION
            return data

        if data["available"]:
            _LOGGER.info("Projector %s is unreachable: %r", self.host, err)
        else:
            _LOGGER.debug("Projector %s still unreachable: %r", self.host, err)
        data["available"] = False
        self.update_interval = INTERVAL_OFFLINE
        return data

    # --------------------------------------------------------------------- commands

    async def _async_send(self, command: str, *, timeout_ok: bool = False) -> None:
        """Send a command, raising HomeAssistantError if the projector rejects it."""
        async with self._io_lock:
            try:
                result = await self._get_projector().send_command(
                    command, timeout=COMMAND_TIMEOUT
                )
            except TimeoutError as err:
                self._drop_connection()
                if timeout_ok:
                    # PWR ON/OFF: the ":" ack can arrive only after warm-up or
                    # cool-down. The command was delivered; carry on.
                    _LOGGER.debug("No ack for %s yet, assuming accepted", command)
                    return
                msg = f"Projector did not answer to {command}"
                raise HomeAssistantError(msg) from err
            except Exception as err:
                self._drop_connection()
                msg = f"Failed to send {command} to projector: {err}"
                raise HomeAssistantError(msg) from err

        if result is None:
            self._drop_connection()
            msg = f"Not connected to projector, {command} not sent"
            raise HomeAssistantError(msg)
        if result is False:
            msg = f"Projector rejected {command} (ERR)"
            raise HomeAssistantError(msg)

    async def async_power(self, turn_on: bool) -> None:  # noqa: FBT001
        await self._async_send(TURN_ON if turn_on else TURN_OFF, timeout_ok=True)
        self._expected_power = STATE_ON if turn_on else STATE_OFF
        self._transition_until = time.monotonic() + TRANSITION_GRACE
        self.update_interval = INTERVAL_TRANSITION
        self._apply_optimistic(
            power=STATE_WARMUP if turn_on else STATE_COOLDOWN,
            available=True,
            av_mute=False,
            freeze=False,
        )

    async def async_set_switch(self, key: str, command: str, value: bool) -> None:  # noqa: FBT001
        await self._async_send(command)
        self._apply_optimistic(**{key: value})

    @callback
    def _apply_optimistic(self, **changes: Any) -> None:
        """Show the expected state now and confirm it with a refresh shortly after."""
        self.async_set_updated_data({**self.data, **changes})

        if self._cancel_delayed_refresh:
            self._cancel_delayed_refresh()

        @callback
        def _refresh(_now) -> None:
            self._cancel_delayed_refresh = None
            self.config_entry.async_create_background_task(
                self.hass, self.async_refresh(), "epson_projector_simple refresh"
            )

        self._cancel_delayed_refresh = async_call_later(
            self.hass, REFRESH_AFTER_COMMAND, _refresh
        )
