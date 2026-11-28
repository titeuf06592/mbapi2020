"""Regression tests for the fixes from the code review.

1. A corrupt protobuf frame must not stop the websocket queue handler.
2. Missing sensors are only added to the platforms of the own config entry.
3. Unloading cancels the dataload fallback timer.
4. A server-side close right after connect is followed by a backoff.
5. Lock/unlock always clear the transition flag and refuse a missing PIN.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.mbapi2020 import websocket as ws_module
from custom_components.mbapi2020.coordinator import MBAPI2020DataUpdateCoordinator
from custom_components.mbapi2020.lock import MercedesMELock
from custom_components.mbapi2020.proto import vehicle_events_pb2
from custom_components.mbapi2020.websocket import Websocket
from homeassistant.exceptions import ServiceValidationError

from .conftest import make_client

# --------------------------------------------------------------------------- helpers


def _bare_websocket() -> Websocket:
    ws = Websocket.__new__(Websocket)  # no hass, no oauth, no network
    ws.is_stopping = False
    ws._queue = asyncio.Queue()
    ws._queue_shutdown_sentinel = object()
    ws._LOGGER = logging.getLogger("test.websocket")
    ws.connection_state = "unknown"
    ws.ws_connect_retry_counter = 0
    ws.component_reload_watcher = SimpleNamespace(trigger=AsyncMock())
    return ws


# --------------------------------------------------------------------------- 1


async def test_corrupt_frame_is_dropped_and_queue_keeps_running() -> None:
    """The regression: DecodeError used to break the handler loop."""
    ws = _bare_websocket()
    received: list[str | None] = []

    def on_data(message):
        received.append(message.WhichOneof("msg"))

    ws._on_data_received = on_data

    valid = vehicle_events_pb2.PushMessage()
    valid.debugMessage.message = "still alive"

    ws._queue.put_nowait(b"\x0a\xff\xff\xff\xff\x0f")  # truncated varint -> DecodeError
    ws._queue.put_nowait(valid.SerializeToString())
    ws._queue.put_nowait(ws._queue_shutdown_sentinel)

    await asyncio.wait_for(ws._queue_handler(), timeout=5)

    assert received == ["debugMessage"]
    assert ws._queue.empty()


# --------------------------------------------------------------------------- 2


def _platform(domain: str, entry_id: str):
    return SimpleNamespace(
        domain=domain,
        config_entry=SimpleNamespace(entry_id=entry_id),
        async_add_entities=MagicMock(name=f"{domain}-{entry_id}"),
    )


async def test_missing_sensors_only_use_own_entry_platforms() -> None:
    """With two accounts, only the own entry's platforms may be used."""
    coordinator = MBAPI2020DataUpdateCoordinator.__new__(MBAPI2020DataUpdateCoordinator)
    coordinator.hass = MagicMock()
    coordinator.entry_setup_complete = True
    coordinator.config_entry = SimpleNamespace(entry_id="mine")
    coordinator.client = SimpleNamespace(cars={"VIN": object()})

    mine = _platform("sensor", "mine")
    other = _platform("sensor", "other")
    mine_bin = _platform("binary_sensor", "mine")
    other_bin = _platform("binary_sensor", "other")

    sensor_mock = AsyncMock(return_value=0)
    binary_mock = AsyncMock(return_value=0)
    with (
        # "other" comes last: the old loop kept the last match, i.e. the wrong entry
        patch(
            "custom_components.mbapi2020.coordinator.async_get_platforms",
            return_value=[mine, mine_bin, other, other_bin],
        ),
        patch("custom_components.mbapi2020.sensor.create_missing_sensors_for_car", sensor_mock),
        patch("custom_components.mbapi2020.binary_sensor.create_missing_binary_sensors_for_car", binary_mock),
    ):
        await coordinator.check_missing_sensors_for_vin("VIN")

    assert sensor_mock.await_args.args[2] is mine.async_add_entities
    assert binary_mock.await_args.args[2] is mine_bin.async_add_entities


# --------------------------------------------------------------------------- 3


def test_cancel_timers_stops_the_fallback() -> None:
    """Unload must cancel the 30 s fallback timer."""
    client = make_client(dataload_complete=False)
    cancel = MagicMock()
    client._dataload_fallback_handle = cancel

    client.async_cancel_timers()

    cancel.assert_called_once()
    assert client._dataload_fallback_handle is None
    assert client._dataload_complete_fired is True


async def test_orphaned_coordinator_does_not_forward_setup() -> None:
    """A late fallback on an unloaded entry must not forward the setup."""
    coordinator = MBAPI2020DataUpdateCoordinator.__new__(MBAPI2020DataUpdateCoordinator)
    coordinator.hass = MagicMock()
    coordinator.hass.data = {"mbapi2020": {}}  # entry already unloaded
    coordinator.hass.config_entries.async_forward_entry_setups = AsyncMock()
    coordinator.config_entry = SimpleNamespace(entry_id="gone")
    coordinator.entry_setup_complete = False
    coordinator._entry_setup_lock = asyncio.Lock()
    coordinator.client = SimpleNamespace(_dataload_complete_fired=False)

    await coordinator.on_dataload_complete()

    coordinator.hass.config_entries.async_forward_entry_setups.assert_not_awaited()
    assert coordinator.entry_setup_complete is False


# --------------------------------------------------------------------------- 4


async def test_quick_server_close_backs_off() -> None:
    """A close right after connect must be followed by a growing pause."""
    ws = _bare_websocket()
    session = SimpleNamespace(closed=False)
    calls = 0

    async def handler(_session):
        nonlocal calls
        calls += 1
        if calls >= 3:
            ws.is_stopping = True  # end the loop

    ws._websocket_handler = handler
    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    with patch.object(ws_module.asyncio, "sleep", fake_sleep):
        await ws._start_websocket_handler(session)

    assert calls == 3
    # two quick closes -> two growing pauses, nothing after the stop
    assert sleeps == [ws_module.RETRY_INITIAL_SECONDS, ws_module.RETRY_INITIAL_SECONDS * 2]


async def test_stable_connection_resets_backoff_without_sleep() -> None:
    """After a long-lived connection the reconnect is immediate."""
    ws = _bare_websocket()
    session = SimpleNamespace(closed=False)
    calls = 0

    async def handler(_session):
        nonlocal calls
        calls += 1
        if calls >= 2:
            ws.is_stopping = True

    ws._websocket_handler = handler
    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    clock = iter([0, ws_module.STABLE_CONNECTION_SECONDS + 1, 1000, 1000])
    with (
        patch.object(ws_module.asyncio, "sleep", fake_sleep),
        patch.object(ws_module.time, "monotonic", lambda: next(clock)),
    ):
        await ws._start_websocket_handler(session)

    assert calls == 2
    assert sleeps == []


async def test_call_without_connection_raises_clear_error() -> None:
    """No connection after waiting -> HomeAssistantError, not AttributeError."""
    ws = _bare_websocket()
    ws._unloaded = False
    ws._connection = None
    ws.async_connect = AsyncMock()

    async def fake_sleep(_seconds):
        return None

    from homeassistant.exceptions import HomeAssistantError  # noqa: PLC0415

    with patch.object(ws_module.asyncio, "sleep", fake_sleep), pytest.raises(HomeAssistantError):
        await ws.call(b"x")


# --------------------------------------------------------------------------- 5


def _lock(pin: str | None = None) -> MercedesMELock:
    lock = MercedesMELock.__new__(MercedesMELock)
    lock.hass = None  # no state writes in the unit test
    lock._vin = "VIN"
    lock._attr_is_locking = False
    lock._attr_is_unlocking = False
    client = SimpleNamespace(
        config_entry=SimpleNamespace(options={"pin": pin} if pin else {}),
        doors_lock=AsyncMock(side_effect=RuntimeError("boom")),
        doors_unlock_with_pin=AsyncMock(),
    )
    lock._coordinator = SimpleNamespace(client=client)
    return lock


async def test_unlock_without_pin_raises_validation_error() -> None:
    """Missing PIN is reported to the user."""
    lock = _lock()
    with patch.object(MercedesMELock, "is_locked", new=True), pytest.raises(ServiceValidationError):
        await lock.async_unlock()
    lock._coordinator.client.doors_unlock_with_pin.assert_not_awaited()
    assert lock._attr_is_unlocking is False


async def test_lock_failure_clears_locking_flag() -> None:
    """A failing command must not leave is_locking set."""
    lock = _lock()
    with patch.object(MercedesMELock, "is_locked", new=False), pytest.raises(RuntimeError):
        await lock.async_lock()
    assert lock._attr_is_locking is False


async def test_unlock_prefers_configured_pin() -> None:
    """The configured PIN still wins over the entered code."""
    lock = _lock(pin="1234")
    states = iter([True, False])  # locked before, unlocked after the command
    with patch.object(MercedesMELock, "is_locked", property(lambda _self: next(states))):
        await lock.async_unlock(code="9999")
    lock._coordinator.client.doors_unlock_with_pin.assert_awaited_once_with("VIN", "1234")
    assert lock._attr_is_unlocking is False
