"""Lock Support for Mercedes cars with Mercedes ME.

For more details about this component, please refer to the documentation at
https://github.com/ReneNulschDE/mbapi2020/
"""

from __future__ import annotations

import asyncio

from homeassistant.components.lock import LockEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_CODE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from . import MercedesMeEntity
from .const import CONF_FT_DISABLE_CAPABILITY_CHECK, CONF_PIN, DOMAIN, LOCKS, LOGGER, SensorConfigFields as scf
from .coordinator import MBAPI2020DataUpdateCoordinator

LOCK_STATE_WAIT_SECONDS = 30


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create the sensor platform."""

    coordinator: MBAPI2020DataUpdateCoordinator = hass.data[DOMAIN][config_entry.entry_id]

    if not coordinator.client.cars:
        LOGGER.info("No Cars found.")
        return

    sensor_list = []
    for car in coordinator.client.cars.values():
        for key, value in sorted(LOCKS.items()):
            if (
                value[scf.CAPABILITIES_LIST.value] is None
                or config_entry.options.get(CONF_FT_DISABLE_CAPABILITY_CHECK, False) is True
                or car.features.get(value[scf.CAPABILITIES_LIST.value], False) is True
            ):
                device = MercedesMELock(
                    internal_name=key,
                    config=value,
                    vin=car.finorvin,
                    coordinator=coordinator,
                )
                sensor_list.append(device)

    async_add_entities(sensor_list, True)


class MercedesMELock(MercedesMeEntity, LockEntity, RestoreEntity):
    """Representation of a Lock."""

    async def async_lock(self, **kwargs):
        """Lock the device."""
        LOGGER.debug("starting lock")
        await self._run_lock_command(self._coordinator.client.doors_lock(self._vin), locking=True)

    async def async_unlock(self, **kwargs):
        """Unlock the device."""
        LOGGER.debug("starting unlock")
        code = kwargs.get(ATTR_CODE) or ""
        pin = self._coordinator.client.config_entry.options.get(CONF_PIN) or ""

        secret = pin.strip() or code.strip()
        if not secret:
            raise ServiceValidationError("A PIN code is required to unlock the car.")

        await self._run_lock_command(self._coordinator.client.doors_unlock_with_pin(self._vin, secret), locking=False)

    async def _run_lock_command(self, command, locking: bool) -> None:
        """Send a lock/unlock command and wait (max 30 s) for the car to report the new state."""
        action = "lock" if locking else "unlock"
        old_state = self.is_locked
        self._set_transition(locking, True)
        try:
            await command
            LOGGER.debug("%s initiated", action)

            count = 0
            while count < LOCK_STATE_WAIT_SECONDS and old_state == self.is_locked:
                count += 1
                LOGGER.debug("%s running %s", action, count)
                await asyncio.sleep(1)
            LOGGER.debug("%s finalized %s", action, count)
        finally:
            # Always clear the transition flag, also when the command raised.
            self._set_transition(locking, False)

    def _set_transition(self, locking: bool, value: bool) -> None:
        """Set is_locking / is_unlocking and publish it so the UI shows the transition."""
        if locking:
            self._attr_is_locking = value
        else:
            self._attr_is_unlocking = value
        if self.hass is not None:
            self.async_write_ha_state()

    @property
    def is_locked(self):
        """Return true if device is locked."""

        value = self._get_car_value(self._feature_name, self._object_name, self._attrib_name, None)
        if value is None:
            return None

        try:
            status = int(value)
        except (TypeError, ValueError):
            return None

        if status in (1, 2):
            return True

        if status in (0, 3):
            return False

        return None

    @property
    def code_format(self):
        """Return the required four digit code if the PIN is not set in config_entry."""

        pin = self._coordinator.client.config_entry.options.get(CONF_PIN, None)

        if pin and pin.strip():
            # Pin is set --> we don't ask for a pin
            return None

        # Pin is not set --> we ask for a pin
        return "^\\d{4}$"
