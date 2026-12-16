"""Sequential polling, per-slave health, and gateway reconnection."""

from __future__ import annotations

import asyncio
import logging
import math
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import BACKOFF, DOMAIN, SLAVE_POLL_BACKOFF
from .models import Device
from .profiles import ModbusData
from .protocol import ProtocolError
from .transport import (
    CommandKey,
    GatewayError,
    GatewayExchangeError,
    MaintenanceError,
    OfflineError,
    Pending,
    Transport,
)

_LOGGER = logging.getLogger(__name__)


def valid_poll_interval(interval: float) -> bool:
    return math.isfinite(interval) and (interval == 0 or interval >= 0.5)


@dataclass
class DeviceState(ModbusData):
    available: bool = False
    consecutive_failures: int = 0
    poll_started: float = 0
    next_probe_at: float = 0


class Coordinator(DataUpdateCoordinator[dict[int, DeviceState]]):
    """HA listener delivery with one explicit target-period polling loop."""

    def __init__(
        self,
        hass: HomeAssistant,
        transport: Transport,
        devices: tuple[Device, ...],
        poll_interval: float,
    ) -> None:
        super().__init__(hass, _LOGGER, name=DOMAIN)
        if not valid_poll_interval(poll_interval):
            raise ValueError("Poll interval must be 0 or >= 0.5 seconds")
        self.transport, self.devices, self.poll_interval = (
            transport,
            devices,
            poll_interval,
        )
        self.states = {device.slave: DeviceState() for device in devices}
        self.gateway_available = True
        self.gateway_failed = False
        self._stream_reset_pending = False
        self._next_slave_index = 0
        self.scanning = False
        self._runtime_poll_paused = False
        self._round_lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._backoff_index = 0
        self._closed = False
        self._schedule_wake = asyncio.Event()
        self._waiting_for_schedule = False
        transport.on_connected = self.gateway_restored
        transport.on_stream_reset = self.stream_reset
        transport.on_connection_lost = self.gateway_lost
        self._round_times: deque[float] = deque(maxlen=20)
        self.async_set_updated_data(self.states)

    @property
    def polling_paused(self) -> bool:
        """Whether background polling is disabled by the saved configuration."""
        return self.poll_interval == 0

    @property
    def runtime_poll_paused(self) -> bool:
        """Whether background polling is paused for this running Hub only."""
        return self._runtime_poll_paused

    @property
    def background_polling_paused(self) -> bool:
        """Whether the background poll scheduler must remain idle."""
        return self.polling_paused or self.runtime_poll_paused

    @property
    def last_poll_round_ms(self) -> float:
        return self._round_times[-1] if self._round_times else 0.0

    @property
    def average_poll_round_ms(self) -> float:
        return (
            sum(self._round_times) / len(self._round_times)
            if self._round_times
            else 0.0
        )

    def set_poll_interval(self, interval: float) -> None:
        if not valid_poll_interval(interval):
            raise ValueError("Poll interval must be 0 or >= 0.5 seconds")
        self.poll_interval = interval
        self._schedule_wake.set()

    def set_runtime_poll_paused(self, paused: bool) -> bool:
        """Pause or resume background polling without changing saved options."""
        if self.polling_paused:
            return False
        self._runtime_poll_paused = paused
        self._schedule_wake.set()
        return True

    async def _wait_for_schedule(self, timeout: float | None = None) -> None:
        self._waiting_for_schedule = True
        try:
            async with asyncio.timeout(timeout):
                await self._schedule_wake.wait()
        except TimeoutError:
            pass
        finally:
            self._waiting_for_schedule = False
            self._schedule_wake.clear()

    def next_backoff(self) -> int:
        delay = BACKOFF[min(self._backoff_index, len(BACKOFF) - 1)]
        self._backoff_index += 1
        return delay

    def stream_reset(self) -> None:
        """Schedule TCP recovery without changing per-slave health."""
        self._stream_reset_pending = True
        # A round already in progress will check the connection when it ends.
        if self._waiting_for_schedule:
            self._schedule_wake.set()

    def gateway_restored(self) -> None:
        self._stream_reset_pending = False
        if self.gateway_available:
            return
        self.gateway_available = True
        self.gateway_failed = False
        _LOGGER.info("Gateway TCP connected")
        if self.background_polling_paused or not self.devices:
            self._backoff_index = 0
        if self.background_polling_paused:
            for state in self.states.values():
                state.available = state.populated and state.consecutive_failures < 3
        self.async_set_updated_data(self.states)

    def gateway_lost(self) -> None:
        if self.gateway_available:
            _LOGGER.warning("Gateway lost")
        self.gateway_available = False
        self.gateway_failed = True
        self._stream_reset_pending = False
        self._schedule_wake.set()
        self.transport.discard_controls()
        for state in self.states.values():
            state.available = False
        self.async_set_updated_data(self.states)

    async def _async_update_data(self) -> dict[int, DeviceState]:
        """Support explicit HA refreshes through the same serialized scheduler."""
        await self.async_poll_round()
        return self.states

    async def async_poll_round(
        self, *, background: bool = False
    ) -> GatewayError | None:
        async with self._round_lock:
            started = asyncio.get_running_loop().time()
            error = await self._poll_devices(background=background)
            if self.devices:
                self._round_times.append(
                    (asyncio.get_running_loop().time() - started) * 1000
                )

            return error

    async def _poll_devices(self, *, background: bool) -> GatewayError | None:
        for offset in range(len(self.devices)):
            index = (self._next_slave_index + offset) % len(self.devices)
            device = self.devices[index]
            if background and self.background_polling_paused:
                return
            state = self.states[device.slave]
            started = asyncio.get_running_loop().time()
            if background and started < state.next_probe_at:
                continue
            _LOGGER.debug("Poll slave %s", device.slave)
            try:
                data = ModbusData()
                for spec in device.profile.poll_specs(device):
                    if background and self.background_polling_paused:
                        return
                    response = await self.transport.submit(
                        spec.request(device.slave), poll=True
                    )
                    device.profile.decode(spec, response, data)
            except MaintenanceError:
                return None
            except GatewayError as error:
                self.gateway_lost()
                if isinstance(error, GatewayExchangeError):
                    self._record_slave_failure(device.slave, state)
                    self._next_slave_index = (index + 1) % len(self.devices)
                    self.async_set_updated_data(self.states)
                return error
            except TimeoutError, ProtocolError:
                self._record_slave_failure(device.slave, state)
            else:
                self._backoff_index = 0
                if not state.available and state.consecutive_failures >= 3:
                    _LOGGER.info("Slave #%s restored", device.slave)
                state.holding_registers = data.holding_registers
                state.input_registers = data.input_registers
                state.coils = data.coils
                state.discrete_inputs = data.discrete_inputs
                state.poll_started = started
                state.consecutive_failures = 0
                state.next_probe_at = 0
                state.available = True
            self.async_set_updated_data(self.states)

    def _record_slave_failure(self, slave: int, state: DeviceState) -> None:
        state.consecutive_failures += 1
        if state.consecutive_failures >= 3:
            if state.available:
                _LOGGER.warning("Slave #%s unavailable", slave)
            state.available = False
            delay = SLAVE_POLL_BACKOFF[
                min(state.consecutive_failures - 3, len(SLAVE_POLL_BACKOFF) - 1)
            ]
            state.next_probe_at = asyncio.get_running_loop().time() + delay

    def can_control(self, slave: int) -> bool:
        return (
            not self.scanning
            and self.gateway_available
            and not self._stream_reset_pending
            and self.states[slave].available
        )

    async def async_queue_controls(
        self, slave: int, commands: tuple[tuple[bytes, CommandKey], ...]
    ) -> tuple[Pending, ...]:
        if not self.can_control(slave):
            raise OfflineError("Device unavailable or scan in progress")
        return await self.transport.enqueue_controls(commands)

    async def async_command(self, slave: int, request: bytes, key: CommandKey) -> None:
        if not self.can_control(slave):
            raise OfflineError("Device unavailable or scan in progress")
        try:
            await self.transport.submit(request, key=key)
        except GatewayError:
            self.gateway_lost()
            raise
        except TimeoutError, ProtocolError:
            # Transport counters record the error. Poll is the only state authority.
            _LOGGER.debug("Write failed for slave %s; awaiting normal poll", slave)
            raise

    async def async_action_command(self, slave: int, request: bytes) -> None:
        """Send one FIFO action without stateful latest-wins coalescing."""
        if not self.can_control(slave):
            raise OfflineError("Device unavailable or scan in progress")
        try:
            await self.transport.submit_action(request)
        except GatewayError:
            self.gateway_lost()
            raise
        except TimeoutError, ProtocolError:
            _LOGGER.debug(
                "Action write failed for slave %s; it will not be replayed", slave
            )
            raise

    async def _loop(self) -> None:
        while not self._closed:
            if not self.gateway_available or self._stream_reset_pending:
                if not self.gateway_available:
                    await asyncio.sleep(self.next_backoff())
                try:
                    async with self._round_lock:
                        await self.transport.connect()
                except GatewayError:
                    self.gateway_lost()
                    continue
            if self.background_polling_paused:
                await self._wait_for_schedule()
                continue
            self._schedule_wake.clear()
            started = asyncio.get_running_loop().time()
            try:
                await self.async_poll_round(background=True)
            except Exception:
                # An unexpected bug in one round must not end background polling.
                _LOGGER.exception("Background poll round failed")
                await asyncio.sleep(self.next_backoff())
                continue
            if not self.gateway_available or self._stream_reset_pending:
                continue
            remaining = self.poll_interval - (
                asyncio.get_running_loop().time() - started
            )
            if remaining > 0:
                await self._wait_for_schedule(remaining)
            else:
                # Yield after slow rounds without building another poll task.
                await asyncio.sleep(0)

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name="coselig-poll")
        _LOGGER.info("Hub started; configured %s devices", len(self.devices))

    @asynccontextmanager
    async def pause(self) -> AsyncIterator[None]:
        async with self._round_lock:
            self.scanning = True
            try:
                yield
            finally:
                self.scanning = False

    async def stop(self) -> None:
        self._closed = True
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
