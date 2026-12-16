import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.coselig_modbus_hub.protocol import (
    CRCError,
    DeviceException,
    ProtocolError,
    frame,
    read_holding_registers,
    write_single_register,
)
from custom_components.coselig_modbus_hub.s402 import S402Event
from custom_components.coselig_modbus_hub.trace import ProtocolTraceBuffer
from custom_components.coselig_modbus_hub.transport import (
    GatewayError,
    OfflineError,
    Transport,
)
from tests.dimmer_packets import read, write


@pytest.fixture
async def transport(gateway):
    transport = Transport(
        "127.0.0.1",
        gateway.port,
        timeout=0.04,
        stateful_capacity=2,
        action_capacity=2,
    )
    yield transport
    await transport.close()


async def _wait_for_queue(
    transport, *, stateful=None, actions=None, polls=None, total=None
):
    for _ in range(1000):
        if (
            (stateful is None or transport.stateful_depth == stateful)
            and (actions is None or transport.action_depth == actions)
            and (polls is None or transport.poll_depth == polls)
            and (total is None or transport.queue_depth == total)
        ):
            return
        await asyncio.sleep(0)
    raise AssertionError(
        "Transport queue did not reach expected depth: "
        f"stateful={transport.stateful_depth}, actions={transport.action_depth}, "
        f"polls={transport.poll_depth}, total={transport.queue_depth}"
    )


def _circuit_command(index, value):
    slave = 1 + index // 4
    channel = index % 4
    key = (slave, f"ch{channel + 1}", "brightness")
    request = write(slave, 0x082A + channel, value)
    return request, key


def _control_task(transport, request, key):
    return asyncio.create_task(transport.submit(request, key=key))


def _wire_brightness(raw):
    return 0x0500 | raw


async def test_fragmentation_persistent_socket(gateway, transport):
    for request in (read(1, 4), read(2, 2), write(1, 0x082A, 80)):
        assert await transport.submit(request, poll=request[1] == 3)
    assert gateway.connections == 1
    assert transport.statistics.successful_requests == 3


async def test_priority(gateway, transport):
    gateway.block = True
    first = asyncio.create_task(transport.submit(read(1, 4), poll=True))
    await gateway.arrived.wait()
    polls = [
        asyncio.create_task(transport.submit(read(slave, 4), poll=True))
        for slave in (2, 3)
    ]
    control = asyncio.create_task(transport.submit(write(8, 0x082A, 80)))
    await asyncio.sleep(0)
    gateway.release.set()
    await asyncio.gather(first, *polls, control)
    assert [(r[0], r[1]) for r in gateway.requests] == [(1, 3), (8, 6), (2, 3), (3, 3)]


@pytest.mark.parametrize("active", [False, True])
async def test_latest_wins(gateway, transport, active):
    gateway.block = True
    first = asyncio.create_task(
        transport.submit(
            write(1, 0x082A, 20) if active else read(2, 4), poll=not active
        )
    )
    await gateway.arrived.wait()
    pending = [
        asyncio.create_task(transport.submit(write(1, 0x082A, v)))
        for v in ([30, 40, 80] if active else [20, 30, 40, 80])
    ]
    await asyncio.sleep(0)
    gateway.release.set()
    results = await asyncio.gather(first, *pending)
    assert [r[5] for r in gateway.requests if r[1] == 6] == (
        [20, 80] if active else [80]
    )
    assert all(value is None for value in results[1:-1])


async def test_capacity_coalesces_and_rejects(gateway, transport, caplog):
    gateway.block = True
    first = asyncio.create_task(transport.submit(read(1, 4), poll=True))
    await gateway.arrived.wait()
    pending = [
        asyncio.create_task(transport.submit(write(s, 0x082A, 20))) for s in (2, 3)
    ]
    await asyncio.sleep(0)
    replacement = asyncio.create_task(transport.submit(write(2, 0x082A, 80)))
    await asyncio.sleep(0)
    with pytest.raises(asyncio.QueueFull):
        await transport.submit(write(4, 0x082A, 30))
    assert "queue full" in caplog.text
    gateway.release.set()
    await asyncio.gather(first, *pending, replacement)
    assert transport.statistics.queue_peak == 2


@pytest.mark.parametrize(
    "values",
    [
        [0x0501, 0x0501, 0x0501],
        [0x0501, 0x0503, 0x0501],
        [0x0501, 0x0502, 0x0503],
    ],
)
async def test_action_controls_are_fifo_and_never_coalesce(gateway, values):
    transport = Transport("127.0.0.1", gateway.port, timeout=0.04, action_capacity=4)
    gateway.block = True
    try:
        first = asyncio.create_task(transport.submit(read(1, 4), poll=True))
        await gateway.arrived.wait()
        actions = [
            asyncio.create_task(
                transport.submit_action(write_single_register(1, 0x019B, value))
            )
            for value in values
        ]
        for _ in range(100):
            if transport.queue_depth == len(values):
                break
            await asyncio.sleep(0)
        assert transport.queue_depth == len(values)
        gateway.release.set()
        await asyncio.gather(first, *actions)
        assert [value for _slave, address, value in gateway.register_writes] == values
    finally:
        await transport.close()


async def test_action_controls_count_toward_capacity(gateway, transport):
    gateway.block = True
    first = asyncio.create_task(transport.submit(read(1, 4), poll=True))
    await gateway.arrived.wait()
    actions = [
        asyncio.create_task(
            transport.submit_action(write_single_register(1, 0x019B, value))
        )
        for value in (0x0501, 0x0502)
    ]
    await asyncio.sleep(0)
    assert transport.action_depth == transport.action_capacity == 2
    with pytest.raises(asyncio.QueueFull):
        await transport.submit_action(write_single_register(1, 0x019B, 0x0503))
    gateway.release.set()
    await asyncio.gather(first, *actions)


async def test_action_controls_use_default_capacity_32(gateway):
    transport = Transport("127.0.0.1", gateway.port, timeout=0.04)
    gateway.block = True
    try:
        first = asyncio.create_task(transport.submit(read(1, 4), poll=True))
        await gateway.arrived.wait()
        actions = [
            asyncio.create_task(
                transport.submit_action(
                    write_single_register(8, 0x019B, 0x0500 | relay)
                )
            )
            for relay in range(1, 33)
        ]
        for _ in range(100):
            if transport.queue_depth == 32:
                break
            await asyncio.sleep(0)
        assert transport.action_capacity == transport.action_depth == 32
        with pytest.raises(asyncio.QueueFull):
            await transport.submit_action(write_single_register(8, 0x019B, 0x0501))
        gateway.release.set()
        await asyncio.gather(first, *actions)
        assert [value for _slave, _address, value in gateway.register_writes] == [
            0x0500 | relay for relay in range(1, 33)
        ]
    finally:
        await transport.close()


async def test_stateful_capacity_is_256_distinct_pending_keys(gateway):
    transport = Transport("127.0.0.1", gateway.port, timeout=0.5)
    gateway.block = True
    try:
        in_flight = asyncio.create_task(transport.submit(read(247, 4), poll=True))
        await gateway.arrived.wait()
        pending = [
            _control_task(transport, *_circuit_command(index, index % 101))
            for index in range(256)
        ]
        await _wait_for_queue(transport, stateful=256, actions=0, total=256)
        assert transport.stateful_capacity == 256
        assert transport.control_depth == transport.queue_depth == 256
        with pytest.raises(asyncio.QueueFull):
            request, key = _circuit_command(256, 80)
            await transport.submit(request, key=key)

        gateway.release.set()
        await asyncio.gather(in_flight, *pending)
        assert len(gateway.register_writes) == 256
    finally:
        await transport.close()


async def test_full_stateful_capacity_allows_replacement_in_original_position(
    gateway,
):
    transport = Transport("127.0.0.1", gateway.port, timeout=1)
    gateway.block = True
    try:
        in_flight = asyncio.create_task(transport.submit(read(247, 4), poll=True))
        await gateway.arrived.wait()
        pending = [
            _control_task(transport, *_circuit_command(index, 10))
            for index in range(256)
        ]
        await _wait_for_queue(transport, stateful=256)
        replacement_request, replacement_key = _circuit_command(0, 88)
        replacement = _control_task(transport, replacement_request, replacement_key)
        await _wait_for_queue(transport, stateful=256)
        assert await pending[0] is None
        assert transport._controls[replacement_key].request == replacement_request

        gateway.release.set()
        await asyncio.gather(in_flight, *pending, replacement)
        writes = gateway.register_writes
        assert len(writes) == 256
        assert writes[0] == (1, 0x082A, _wire_brightness(88))
        assert all(
            value == _wire_brightness(10) for _slave, _address, value in writes[1:]
        )
    finally:
        await transport.close()


async def test_one_hundred_circuit_burst_is_accepted_and_sent_once(gateway):
    transport = Transport("127.0.0.1", gateway.port, timeout=2)
    gateway.block = True
    try:
        in_flight = asyncio.create_task(transport.submit(read(247, 4), poll=True))
        await gateway.arrived.wait()
        pending = [
            _control_task(transport, *_circuit_command(index, index % 101))
            for index in range(100)
        ]
        await _wait_for_queue(transport, stateful=100)
        gateway.release.set()
        await asyncio.gather(in_flight, *pending)
        assert len(gateway.register_writes) == 100
        assert gateway.register_writes == [
            (
                1 + index // 4,
                0x082A + index % 4,
                _wire_brightness(index % 101),
            )
            for index in range(100)
        ]
    finally:
        await transport.close()


async def test_user_override_replaces_unsent_stateful_command_in_burst(gateway):
    transport = Transport("127.0.0.1", gateway.port, timeout=2)
    gateway.block = True
    try:
        in_flight = asyncio.create_task(transport.submit(read(247, 4), poll=True))
        await gateway.arrived.wait()
        pending = [
            _control_task(transport, *_circuit_command(index, 0))
            for index in range(100)
        ]
        await _wait_for_queue(transport, stateful=100)
        override_request, override_key = _circuit_command(50, 100)
        override = _control_task(transport, override_request, override_key)
        await _wait_for_queue(transport, stateful=100)
        gateway.release.set()
        await asyncio.gather(in_flight, *pending, override)
        writes = gateway.register_writes
        assert len(writes) == 100
        assert writes[50] == (13, 0x082A + 2, _wire_brightness(100))
        assert all(
            value == _wire_brightness(0)
            for index, (_slave, _address, value) in enumerate(writes)
            if index != 50
        )
    finally:
        await transport.close()


async def test_many_same_key_updates_use_one_slot_and_send_only_latest(gateway):
    transport = Transport("127.0.0.1", gateway.port, timeout=1)
    gateway.block = True
    try:
        in_flight = asyncio.create_task(transport.submit(read(247, 4), poll=True))
        await gateway.arrived.wait()
        request, key = _circuit_command(0, 10)
        updates = [_control_task(transport, request, key)]
        for value in range(20, 101, 10):
            update_request, update_key = _circuit_command(0, value)
            updates.append(_control_task(transport, update_request, update_key))
        await _wait_for_queue(transport, stateful=1, actions=0)
        gateway.release.set()
        results = await asyncio.gather(in_flight, *updates)
        assert transport.stateful_depth == 0
        assert gateway.register_writes == [(1, 0x082A, _wire_brightness(100))]
        assert results[1:-1] == [None] * (len(updates) - 1)
        assert results[-1] is not None
    finally:
        await transport.close()


async def test_newer_same_key_command_waits_behind_in_flight_request(gateway):
    transport = Transport("127.0.0.1", gateway.port, timeout=1)
    gateway.block = True
    try:
        first_request, key = _circuit_command(0, 10)
        first = asyncio.create_task(transport.submit(first_request, key=key))
        await gateway.arrived.wait()
        newer_request, _ = _circuit_command(0, 80)
        newer = asyncio.create_task(transport.submit(newer_request, key=key))
        await _wait_for_queue(transport, stateful=1)
        assert not first.done()
        gateway.release.set()
        await asyncio.gather(first, newer)
        assert gateway.register_writes == [
            (1, 0x082A, _wire_brightness(10)),
            (1, 0x082A, _wire_brightness(80)),
        ]
    finally:
        await transport.close()


async def test_independent_capacities_share_one_ordered_control_schedule(gateway):
    transport = Transport("127.0.0.1", gateway.port, timeout=4)
    gateway.block = True
    try:
        in_flight = asyncio.create_task(transport.submit(read(247, 4), poll=True))
        await gateway.arrived.wait()
        stateful = [
            _control_task(transport, *_circuit_command(index, 10))
            for index in range(256)
        ]
        actions = [
            asyncio.create_task(
                transport.submit_action(
                    write_single_register(240, 0x019B, 0x0500 | (index + 1))
                )
            )
            for index in range(32)
        ]
        await _wait_for_queue(transport, stateful=256, actions=32, total=288)
        assert transport.queue_depth == transport.control_depth == 288
        with pytest.raises(asyncio.QueueFull):
            request, key = _circuit_command(256, 20)
            await transport.submit(request, key=key)
        with pytest.raises(asyncio.QueueFull):
            await transport.submit_action(write_single_register(240, 0x019B, 0x05FF))

        replacement_request, replacement_key = _circuit_command(0, 20)
        replacement = _control_task(transport, replacement_request, replacement_key)
        await _wait_for_queue(transport, stateful=256, actions=32, total=288)
        gateway.release.set()
        await asyncio.gather(in_flight, *stateful, *actions, replacement)
        assert len(gateway.register_writes) == 288
        action_writes = [
            write_value
            for _slave, address, write_value in gateway.register_writes
            if address == 0x019B
        ]
        assert action_writes == [0x0500 | (index + 1) for index in range(32)]
        assert gateway.register_writes[0] == (1, 0x082A, _wire_brightness(20))
    finally:
        await transport.close()


async def test_stateful_action_mixed_order_and_replacement_position(gateway):
    transport = Transport("127.0.0.1", gateway.port, timeout=1)
    gateway.block = True
    try:
        in_flight = asyncio.create_task(transport.submit(read(247, 4), poll=True))
        await gateway.arrived.wait()
        first_request, first_key = _circuit_command(0, 10)
        second_request, second_key = _circuit_command(1, 20)
        first = _control_task(transport, first_request, first_key)
        action1 = asyncio.create_task(
            transport.submit_action(write_single_register(240, 0x019B, 0x0501))
        )
        second = _control_task(transport, second_request, second_key)
        action2 = asyncio.create_task(
            transport.submit_action(write_single_register(240, 0x019B, 0x0502))
        )
        await _wait_for_queue(transport, stateful=2, actions=2, total=4)
        replacement_request, _ = _circuit_command(0, 80)
        replacement = _control_task(transport, replacement_request, first_key)
        await _wait_for_queue(transport, stateful=2, actions=2, total=4)
        gateway.release.set()
        await asyncio.gather(in_flight, first, action1, second, action2, replacement)
        assert gateway.requests[1:] == [
            replacement_request,
            write_single_register(240, 0x019B, 0x0501),
            second_request,
            write_single_register(240, 0x019B, 0x0502),
        ]
    finally:
        await transport.close()


@pytest.mark.parametrize(
    ("mode", "error"),
    [("timeout", TimeoutError), ("disconnect", GatewayError), ("crc", CRCError)],
)
async def test_mixed_pending_controls_are_discarded_and_never_replayed(
    gateway, mode, error
):
    transport = Transport("127.0.0.1", gateway.port, timeout=0.05)
    gateway.block = True
    gateway.modes[1] = mode
    try:
        first_request, first_key = _circuit_command(0, 10)
        first = asyncio.create_task(transport.submit(first_request, key=first_key))
        await gateway.arrived.wait()
        action1 = asyncio.create_task(
            transport.submit_action(write_single_register(240, 0x019B, 0x0501))
        )
        pending_request, pending_key = _circuit_command(4, 20)
        stateful = asyncio.create_task(
            transport.submit(pending_request, key=pending_key)
        )
        action2 = asyncio.create_task(
            transport.submit_action(write_single_register(240, 0x019B, 0x0502))
        )
        second_pending_request, second_pending_key = _circuit_command(8, 30)
        second_stateful = asyncio.create_task(
            transport.submit(second_pending_request, key=second_pending_key)
        )
        await _wait_for_queue(transport, stateful=2, actions=2, total=4)
        gateway.release.set()
        with pytest.raises(error):
            await first
        for task in (action1, stateful, action2, second_stateful):
            with pytest.raises(OfflineError):
                await task
        writes_before_reconnect_poll = len(gateway.register_writes)
        gateway.modes.clear()
        await transport.submit(read(247, 4), poll=True)
        assert len(gateway.register_writes) == writes_before_reconnect_poll
        assert [request[1] for request in gateway.requests].count(6) == 1
        assert transport.stateful_depth == transport.action_depth == 0
    finally:
        await transport.close()


async def test_control_burst_drains_before_waiting_polls_and_polling_resumes(gateway):
    transport = Transport("127.0.0.1", gateway.port, timeout=2)
    gateway.block = True
    try:
        in_flight = asyncio.create_task(transport.submit(read(247, 4), poll=True))
        await gateway.arrived.wait()
        polls = [
            asyncio.create_task(transport.submit(read(slave, 4), poll=True))
            for slave in (245, 246)
        ]
        controls = [
            _control_task(transport, *_circuit_command(index, 50))
            for index in range(100)
        ]
        await _wait_for_queue(transport, stateful=100, polls=2)
        gateway.release.set()
        await asyncio.gather(in_flight, *polls, *controls)
        functions = [request[1] for request in gateway.requests]
        assert functions[0] == 3
        first_queued_poll = next(
            index for index, request in enumerate(gateway.requests) if request[0] == 245
        )
        last_control = max(
            index for index, request in enumerate(gateway.requests) if request[1] == 6
        )
        assert last_control < first_queued_poll
        assert [request[0] for request in gateway.requests[-2:]] == [245, 246]
    finally:
        await transport.close()


async def test_scanner_exclusive_waits_for_both_pending_control_classes(gateway):
    transport = Transport("127.0.0.1", gateway.port, timeout=2)
    gateway.block = True
    scan_entered = asyncio.Event()
    try:
        in_flight = asyncio.create_task(transport.submit(read(247, 4), poll=True))
        await gateway.arrived.wait()
        stateful_request, stateful_key = _circuit_command(0, 20)
        stateful = asyncio.create_task(
            transport.submit(stateful_request, key=stateful_key)
        )
        action = asyncio.create_task(
            transport.submit_action(write_single_register(240, 0x019B, 0x0501))
        )
        await _wait_for_queue(transport, stateful=1, actions=1)

        async def scan_one_slave():
            async with transport.exclusive():
                scan_entered.set()
                return await transport.submit(read(245, 1), exclusive=True)

        scan = asyncio.create_task(scan_one_slave())
        await asyncio.sleep(0)
        assert not scan_entered.is_set()
        gateway.release.set()
        await asyncio.gather(in_flight, stateful, action)
        assert await scan
        await scan_entered.wait()
        assert [request[1] for request in gateway.requests] == [3, 6, 6, 3]
    finally:
        await transport.close()


async def test_s402_events_during_control_burst_do_not_consume_capacity(gateway):
    events = []
    transport = Transport(
        "127.0.0.1", gateway.port, timeout=2, on_s402_event=events.append
    )
    gateway.block = True
    try:
        in_flight = asyncio.create_task(transport.submit(read(247, 4), poll=True))
        await gateway.arrived.wait()
        controls = [
            _control_task(transport, *_circuit_command(index, 50))
            for index in range(100)
        ]
        await _wait_for_queue(transport, stateful=100)
        event_arrived = asyncio.Event()
        transport.on_s402_event = lambda event: (
            events.append(event),
            event_arrived.set(),
        )
        await _push(gateway, b"".join(_s402_packet(7, bit) for bit in (1, 2, 4, 8)))
        await asyncio.wait_for(event_arrived.wait(), 1)
        assert transport.stateful_depth == 100
        assert transport.action_depth == 0
        assert transport.statistics.successful_requests == 0
        assert transport.statistics.failed_requests == 0
        gateway.release.set()
        await asyncio.gather(in_flight, *controls)
        assert events == [S402Event(7, di) for di in range(1, 5)]
        assert transport.statistics.successful_requests == 101
        assert transport.statistics.failed_requests == 0
        assert transport.stateful_depth == transport.action_depth == 0
    finally:
        await transport.close()


async def test_action_controls_keep_control_priority_over_pending_polls(
    gateway, transport
):
    gateway.block = True
    first = asyncio.create_task(transport.submit(read(1, 4), poll=True))
    await gateway.arrived.wait()
    polls = [
        asyncio.create_task(transport.submit(read(slave, 4), poll=True))
        for slave in (2, 3)
    ]
    actions = [
        asyncio.create_task(
            transport.submit_action(write_single_register(8, 0x019B, value))
        )
        for value in (0x0501, 0x0502)
    ]
    await asyncio.sleep(0)
    gateway.release.set()
    await asyncio.gather(first, *polls, *actions)
    assert [(request[0], request[1]) for request in gateway.requests] == [
        (1, 3),
        (8, 6),
        (8, 6),
        (2, 3),
        (3, 3),
    ]
    assert [value for _slave, _address, value in gateway.register_writes] == [
        0x0501,
        0x0502,
    ]


@pytest.mark.parametrize(
    ("mode", "error", "sent_values"),
    [
        ("timeout", TimeoutError, [0x0501]),
        ("disconnect", GatewayError, []),
    ],
)
async def test_action_failure_discards_unsent_actions_without_replay(
    gateway, transport, mode, error, sent_values
):
    gateway.block = True
    gateway.modes[1] = mode
    first = asyncio.create_task(
        transport.submit_action(write_single_register(1, 0x019B, 0x0501))
    )
    await gateway.arrived.wait()
    pending = asyncio.create_task(
        transport.submit_action(write_single_register(1, 0x019B, 0x0502))
    )
    await asyncio.sleep(0)
    gateway.release.set()
    with pytest.raises(error):
        await first
    with pytest.raises(OfflineError):
        await pending
    assert [value for _slave, _address, value in gateway.register_writes] == sent_values
    gateway.modes.clear()


@pytest.mark.parametrize(
    "mode,error",
    [
        ("timeout", TimeoutError),
        ("crc", CRCError),
        ("slave", ProtocolError),
        ("function", ProtocolError),
        ("malformed", ProtocolError),
        ("echo", ProtocolError),
        ("disconnect", GatewayError),
        ("exception", DeviceException),
    ],
)
async def test_failure_reconnect_no_replay(gateway, transport, mode, error):
    gateway.modes[1] = mode
    with pytest.raises(error):
        await transport.submit(write(1, 0x082A, 80))
    # Simulator applies a write before sending corrupt/absent echo.
    assert len(gateway.requests) == 1
    gateway.modes.clear()
    assert await transport.submit(read(1, 4), poll=True)
    assert [r[1] for r in gateway.requests] == [6, 3]
    assert transport.statistics.failed_requests == 1
    assert transport.statistics.timeout_count == int(mode == "timeout")
    assert transport.statistics.crc_error_count == int(mode == "crc")
    assert gateway.connections == (1 if mode == "exception" else 2)


async def test_failure_discards_pending(gateway, transport):
    gateway.block = True
    gateway.modes[1] = "timeout"
    first = asyncio.create_task(transport.submit(write(1, 0x082A, 20)))
    await gateway.arrived.wait()
    pending = asyncio.create_task(transport.submit(write(2, 0x082A, 80)))
    await asyncio.sleep(0)
    gateway.release.set()
    with pytest.raises(TimeoutError):
        await first
    with pytest.raises(OfflineError):
        await pending
    assert len(gateway.requests) == 1


async def test_close_cancels_pending(gateway, transport):
    gateway.block = True
    first = asyncio.create_task(transport.submit(read(1, 4), poll=True))
    await gateway.arrived.wait()
    pending = asyncio.create_task(transport.submit(write(2, 0x082A, 80)))
    await asyncio.sleep(0)
    await transport.close()
    results = await asyncio.gather(first, pending, return_exceptions=True)
    assert all(isinstance(r, OfflineError) for r in results)
    with pytest.raises(OfflineError):
        await transport.submit(read(1, 4), poll=True)
    with pytest.raises(OfflineError):
        await transport.connect()


async def test_cancelled_pending_never_sent(gateway, transport):
    gateway.block = True
    first = asyncio.create_task(transport.submit(read(1, 4), poll=True))
    await gateway.arrived.wait()
    pending = asyncio.create_task(transport.submit(write(2, 0x082A, 80)))
    await asyncio.sleep(0)
    pending.cancel()
    await asyncio.gather(pending, return_exceptions=True)
    gateway.release.set()
    await first
    async with transport.exclusive():
        assert len(gateway.requests) == 1


@pytest.mark.parametrize(
    "kwargs",
    [
        {"host": "", "port": 502},
        {"host": "x", "port": 0},
        {"host": "x", "port": 502, "timeout": 0},
        {"host": "x", "port": 502, "stateful_capacity": 0},
        {"host": "x", "port": 502, "action_capacity": 0},
    ],
)
def test_invalid_configuration(kwargs):
    with pytest.raises(ValueError):
        Transport(**kwargs)


async def test_connect_error(socket_enabled):
    transport = Transport("127.0.0.1", 1)
    with pytest.raises(GatewayError):
        await transport.connect()
    await transport.close()


def _s402_packet(device_id=7, di_bit=1):
    return frame(bytes([1, 6, 1, 0xA0, device_id, di_bit]))


async def _push(gateway, data):
    await gateway.connected_event.wait()
    writer = next(iter(gateway.writers))
    writer.write(data)
    await writer.drain()
    return writer


async def test_idle_s402_event_is_received_without_a_request(gateway):
    events = []
    transport = Transport("127.0.0.1", gateway.port, on_s402_event=events.append)
    try:
        await transport.connect()
        arrived = asyncio.Event()
        transport.on_s402_event = lambda event: (events.append(event), arrived.set())
        await _push(gateway, _s402_packet(7, 8))
        await asyncio.wait_for(arrived.wait(), 1)
        assert events == [S402Event(7, 4)]
        assert transport.statistics.successful_requests == 0
        assert transport.statistics.failed_requests == 0
        assert transport.trace is None
    finally:
        await transport.close()


async def test_s402_event_between_tx_and_response_does_not_steal_response(
    gateway, transport
):
    gateway.block = True
    received = asyncio.Event()
    events = []
    transport.on_s402_event = lambda event: (events.append(event), received.set())
    request = asyncio.create_task(transport.submit(read(51, 2), poll=True))
    await gateway.arrived.wait()
    await _push(gateway, _s402_packet(7, 1))
    await asyncio.wait_for(received.wait(), 1)
    gateway.release.set()
    response = await request
    assert response[0:2] == bytes([51, 3])
    assert events == [S402Event(7, 1)]
    assert transport.statistics.successful_requests == 1


async def test_multiple_s402_events_before_pending_response_keep_order(
    gateway, transport
):
    gateway.block = True
    events = []
    received = asyncio.Event()

    def on_event(event):
        events.append(event)
        if len(events) == 4:
            received.set()

    transport.on_s402_event = on_event
    request = asyncio.create_task(transport.submit(read(51, 2), poll=True))
    await gateway.arrived.wait()
    await _push(gateway, b"".join(_s402_packet(7, bit) for bit in (1, 2, 4, 8)))
    await asyncio.wait_for(received.wait(), 1)
    gateway.release.set()
    await request
    assert events == [S402Event(7, di) for di in range(1, 5)]


async def test_s402_event_after_response_is_still_received(gateway, transport):
    events = []
    arrived = asyncio.Event()
    transport.on_s402_event = lambda event: (events.append(event), arrived.set())
    assert await transport.submit(read(51, 2), poll=True)
    await _push(gateway, _s402_packet(7, 2))
    await asyncio.wait_for(arrived.wait(), 1)
    assert events == [S402Event(7, 2)]


@pytest.mark.parametrize("invalid", ["crc", "di"])
async def test_invalid_s402_candidate_is_consumed_without_request_counters(
    gateway, transport, invalid
):
    gateway.block = True
    packet = bytearray(_s402_packet(7, 1))
    if invalid == "crc":
        packet[-1] ^= 0xFF
    else:
        packet[5] = 0x10
        packet[-2:] = frame(bytes(packet[:-2]))[-2:]
    events = []
    transport.on_s402_event = events.append
    request = asyncio.create_task(transport.submit(read(51, 2), poll=True))
    await gateway.arrived.wait()
    await _push(gateway, bytes(packet))
    await asyncio.sleep(0)
    gateway.release.set()
    assert await request
    assert not events
    assert transport.statistics.successful_requests == 1
    assert transport.statistics.failed_requests == 0
    assert transport.statistics.crc_error_count == 0


async def test_s402_frame_can_be_fragmented_across_tcp_chunks(gateway, transport):
    events = []
    arrived = asyncio.Event()
    transport.on_s402_event = lambda event: (events.append(event), arrived.set())
    await transport.connect()
    writer = await _push(gateway, _s402_packet(255, 8)[:3])
    await asyncio.sleep(0.01)
    writer.write(_s402_packet(255, 8)[3:])
    await writer.drain()
    await asyncio.wait_for(arrived.wait(), 1)
    assert events == [S402Event(255, 4)]


async def test_event_and_normal_response_coalesced_in_one_tcp_write(socket_enabled):
    events = []
    connected = asyncio.Event()

    async def handler(reader, writer):
        connected.set()
        request = await reader.readexactly(8)
        writer.write(_s402_packet(12, 8) + frame(bytes([request[0], 3, 2, 0, 42])))
        await writer.drain()
        await reader.read()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    transport = Transport("127.0.0.1", port, on_s402_event=events.append)
    try:
        request = asyncio.create_task(
            transport.submit(read_holding_registers(51, 0x082A, 1), poll=True)
        )
        await connected.wait()
        response = await request
        assert response[0:2] == bytes([51, 3])
        assert events == [S402Event(12, 4)]
    finally:
        await transport.close()
        server.close()
        await server.wait_closed()


async def test_s402_events_do_not_extend_original_request_timeout(gateway):
    transport = Transport("127.0.0.1", gateway.port, timeout=0.08)
    gateway.block = True
    event_received = asyncio.Event()
    transport.on_s402_event = lambda _event: event_received.set()
    try:
        started = asyncio.get_running_loop().time()
        request = asyncio.create_task(transport.submit(read(51, 2), poll=True))
        await gateway.arrived.wait()
        await asyncio.sleep(0.05)
        await _push(gateway, _s402_packet())
        await asyncio.wait_for(event_received.wait(), 1)
        with pytest.raises(TimeoutError):
            await request
        elapsed = asyncio.get_running_loop().time() - started
        assert 0.07 <= elapsed < 0.12
        assert transport.statistics.timeout_count == 1
    finally:
        await transport.close()


async def test_idle_eof_notifies_loss_once_and_disconnect_is_intentional(gateway):
    losses = []
    transport = Transport(
        "127.0.0.1", gateway.port, on_connection_lost=lambda: losses.append(True)
    )
    await transport.connect()
    await gateway.connected_event.wait()
    writer = next(iter(gateway.writers))
    writer.close()
    await writer.wait_closed()
    for _ in range(20):
        if losses:
            break
        await asyncio.sleep(0)
    assert losses == [True]
    await transport.disconnect()
    assert losses == [True]
    await transport.close()


async def test_reconnect_creates_one_reader_and_disconnect_cleans_it(gateway):
    losses = []
    transport = Transport(
        "127.0.0.1", gateway.port, on_connection_lost=lambda: losses.append(True)
    )
    await transport.connect()
    first = transport._reader_task
    assert first is not None and not first.done()
    await transport.disconnect()
    assert first.done()
    assert not losses
    await transport.connect()
    second = transport._reader_task
    assert second is not None and second is not first and not second.done()
    assert (
        sum(
            task.get_name() == "coselig-rx" and not task.done()
            for task in asyncio.all_tasks()
        )
        == 1
    )
    await transport.close()
    assert second.done()


async def test_close_cancels_reader_worker_and_pending_future(gateway):
    gateway.block = True
    transport = Transport("127.0.0.1", gateway.port, timeout=1)
    request = asyncio.create_task(transport.submit(read(51, 2), poll=True))
    await gateway.arrived.wait()
    reader_task = transport._reader_task
    worker_task = transport._worker
    pending_future = transport._pending_response
    await transport.close()
    result = await asyncio.gather(request, return_exceptions=True)
    assert isinstance(result[0], OfflineError)
    assert reader_task is not None and reader_task.done()
    assert worker_task is not None and worker_task.done()
    assert pending_future is not None and pending_future.cancelled()
    assert transport._reader is None and transport._writer is None


@pytest.mark.parametrize("close_error", [OSError("closed"), TimeoutError()])
async def test_disconnect_completes_pending_and_tolerates_writer_close_error(
    close_error,
):
    transport = Transport("gateway", 502)
    writer = Mock()
    writer.close = Mock()
    writer.wait_closed = AsyncMock(side_effect=close_error)
    transport._writer = writer
    pending = asyncio.get_running_loop().create_future()
    transport._pending_response = pending

    await transport.disconnect()

    with pytest.raises(GatewayError, match="disconnected"):
        await pending
    writer.close.assert_called_once()
    assert transport._writer is None
    assert not transport._disconnecting


async def test_idle_normal_frames_and_frames_after_pending_completion_are_consumed(
    gateway,
):
    trace = ProtocolTraceBuffer()
    transport = Transport("127.0.0.1", gateway.port, trace=trace)
    try:
        await transport.connect()
        response = frame(bytes([51, 3, 2, 0, 1]))
        await _push(gateway, response)
        await asyncio.sleep(0.01)
        completed = asyncio.get_running_loop().create_future()
        completed.set_result(b"already handled")
        transport._pending_response = completed
        await _push(gateway, response)
        await asyncio.sleep(0.01)
        assert trace.snapshot() == []
        assert transport.statistics.successful_requests == 0
        assert completed.result() == b"already handled"
    finally:
        transport._pending_response = None
        await transport.close()


@pytest.mark.parametrize("callback_mode", ["none", "raises"])
async def test_s402_callback_is_optional_and_listener_errors_are_isolated(
    gateway, callback_mode
):
    arrived = asyncio.Event()
    transport = Transport("127.0.0.1", gateway.port)
    if callback_mode == "raises":

        def fail(_event):
            arrived.set()
            raise RuntimeError("listener error")

        transport.on_s402_event = fail
    try:
        await transport.connect()
        await _push(gateway, _s402_packet(4, 1))
        if callback_mode == "raises":
            await asyncio.wait_for(arrived.wait(), 1)
        else:
            await asyncio.sleep(0.01)
        assert transport.connected
        assert transport.statistics.successful_requests == 0
        assert transport.statistics.failed_requests == 0
    finally:
        await transport.close()


async def test_protocol_framing_error_is_delivered_to_pending_request(gateway):
    transport = Transport("127.0.0.1", gateway.port)
    try:
        await transport.connect()
        pending = asyncio.get_running_loop().create_future()
        transport._pending_response = pending
        await _push(gateway, b"\x01\x07")
        with pytest.raises(ProtocolError, match="Unsupported response"):
            await pending
        assert transport._reader_task is None
        assert transport.connected
    finally:
        await transport.close()


async def test_idle_protocol_framing_error_uses_connection_loss_callback(gateway):
    lost = asyncio.Event()
    transport = Transport("127.0.0.1", gateway.port, on_connection_lost=lost.set)
    await transport.connect()
    await _push(gateway, b"\x01\x07")
    await asyncio.wait_for(lost.wait(), 1)
    assert not transport.connected
    await transport.close()


async def test_stale_reader_error_does_not_mark_active_connection_lost():
    transport = Transport("gateway", 502)
    losses = []
    transport.on_connection_lost = lambda: losses.append(True)

    class SwitchingReader:
        async def readexactly(self, _count):
            transport._reader = None
            raise OSError("stale reader")

    reader = SwitchingReader()
    transport._reader = reader
    task = asyncio.create_task(transport._read_loop(reader))
    transport._reader_task = task
    await task
    assert not losses
    assert transport._reader_task is None

    other = asyncio.create_task(asyncio.sleep(60))
    transport._reader_task = other
    await transport._read_loop(object())
    assert transport._reader_task is other
    other.cancel()
    await asyncio.gather(other, return_exceptions=True)


@pytest.mark.parametrize("disconnecting,reported", [(True, False), (False, True)])
async def test_connection_loss_report_is_suppressed_during_teardown_or_duplicate(
    disconnecting, reported
):
    losses = []
    transport = Transport(
        "gateway", 502, on_connection_lost=lambda: losses.append(True)
    )
    transport._disconnecting = disconnecting
    transport._loss_reported = reported
    transport._mark_connection_lost(OSError("gone"))
    assert not losses


async def test_connection_loss_callback_errors_do_not_escape(caplog):
    def fail():
        raise RuntimeError("loss listener error")

    transport = Transport("gateway", 502, on_connection_lost=fail)
    transport._mark_connection_lost(OSError("gone"))
    assert "Gateway loss listener failed" in caplog.text


async def test_completed_controls_are_cleared_and_latest_wins_replaces_done_item():
    transport = Transport("gateway", 502)
    hold = asyncio.Event()
    transport._worker = asyncio.create_task(hold.wait())
    key = (1, "082a", "brightness")
    first = transport._enqueue(write(1, 0x082A, 20), False, key, "control")
    first.future.set_result(None)
    replacement = transport._enqueue(write(1, 0x082A, 80), False, key, "control")
    assert transport._controls[key] is replacement
    replacement.future.set_result(None)
    transport.discard_controls()
    assert not transport._controls
    await transport.close()


async def test_exchange_checks_connection_and_cancels_unawaited_response_future():
    transport = Transport("gateway", 502)
    transport.connect = AsyncMock()
    with pytest.raises(GatewayError, match="not connected"):
        await transport._exchange(read(1, 2), "poll")

    class BrokenWriter:
        def write(self, _request):
            raise OSError("write failed")

        async def drain(self):
            return None

    transport._reader = object()
    transport._writer = BrokenWriter()
    with pytest.raises(GatewayError, match="connection lost"):
        await transport._exchange(read(1, 2), "poll")
    assert transport._pending_response is None


async def test_cancelled_active_request_does_not_rewrite_its_completed_future(
    gateway, transport
):
    gateway.block = True
    request = asyncio.create_task(transport.submit(read(1, 4), poll=True))
    await gateway.arrived.wait()
    request.cancel()
    await asyncio.gather(request, return_exceptions=True)
    gateway.modes[1] = "disconnect"
    gateway.release.set()
    for _ in range(100):
        if transport.statistics.failed_requests:
            break
        await asyncio.sleep(0.001)
    assert transport.statistics.failed_requests == 1
    await transport.close()


async def test_stream_reset_shares_reconnect_deadline_for_concurrent_callers(
    gateway, transport, monkeypatch
):
    await transport.connect()
    first_reader = transport._reader_task
    gateway.modes[62] = "p210_signature"
    with pytest.raises(CRCError):
        await transport.submit(read(62, 4), poll=True)
    assert not transport.connected
    assert first_reader.done()
    deadline = transport._reconnect_at
    open_connection = asyncio.open_connection
    opened_at = []

    async def observe_connection(*args, **kwargs):
        opened_at.append(asyncio.get_running_loop().time())
        return await open_connection(*args, **kwargs)

    monkeypatch.setattr(asyncio, "open_connection", observe_connection)
    gateway.modes.clear()
    await asyncio.gather(
        transport.submit(read(62, 2), poll=True),
        transport.connect(),
        transport.connect(),
    )
    assert len(opened_at) == 1
    assert opened_at[0] >= deadline
    assert gateway.connections == 2
    assert transport.statistics.reconnect_count == 1
    assert len(gateway.writers) == 1
    assert transport._reader_task is not first_reader


async def test_close_cancels_active_future_during_error_cleanup(
    gateway, transport, monkeypatch
):
    entered_cleanup = asyncio.Event()
    disconnect = transport._disconnect

    async def hold_first_cleanup():
        if not entered_cleanup.is_set():
            entered_cleanup.set()
            await asyncio.Future()
        await disconnect()

    monkeypatch.setattr(transport, "_disconnect", hold_first_cleanup)
    gateway.modes[62] = "p210_signature"
    active = asyncio.create_task(transport.submit(read(62, 4), poll=True))
    async with asyncio.timeout(2):
        await entered_cleanup.wait()
        await transport.close()
        with pytest.raises(OfflineError, match="closed"):
            await active
    assert transport._worker is None
    assert transport._reader_task is None
    assert not transport.connected


async def test_control_cancelled_while_connecting_is_never_sent(
    gateway, transport, monkeypatch
):
    connecting = asyncio.Event()
    release = asyncio.Event()
    connect = transport.connect

    async def blocked_connect():
        connecting.set()
        await release.wait()
        await connect()

    monkeypatch.setattr(transport, "connect", blocked_connect)
    request = write(1, 0x082A, 80)
    (item,) = await transport.enqueue_controls(((request, (1, "ch1", "brightness")),))
    await connecting.wait()
    item.future.cancel()
    release.set()
    await transport._idle.wait()
    assert not item.sent
    assert transport.statistics.successful_requests == 0
    assert gateway.requests == []


async def test_closed_transport_rejects_stateful_batch(transport):
    await transport.close()
    with pytest.raises(OfflineError, match="Transport closed"):
        await transport.enqueue_controls(
            ((write(1, 0x082A, 80), (1, "ch1", "brightness")),)
        )


@pytest.mark.parametrize("mode", ["disabled", "enabled", "broken"])
async def test_idle_rx_observation_keeps_s402_and_bus_unchanged(
    gateway, transport, mode
):
    transport.passive_rx.enabled = mode != "disabled"
    if mode == "broken":
        transport.passive_rx.record = Mock(side_effect=RuntimeError("observer"))
    arrived = asyncio.Event()
    transport.on_s402_event = lambda _event: arrived.set()
    await transport.connect()
    packet = frame(bytes.fromhex("330302002a"))
    await _push(gateway, packet + _s402_packet(7, 2))
    await asyncio.wait_for(arrived.wait(), 1)
    records = transport.passive_rx.snapshot()
    if mode == "enabled":
        assert len(records) == 1
        assert records[0]["raw_hex"] == packet.hex(" ").upper()
        assert records[0]["crc_valid"]
    else:
        assert not records
    assert transport.statistics.successful_requests == 0
    assert not gateway.requests
    assert await transport.submit(read(51, 2), poll=True)
    assert transport.passive_rx.snapshot() == records


async def test_manual_drains_accepted_control_and_rejects_new_admission(
    gateway, transport
):
    await transport.connect()
    gateway.block = True
    first = asyncio.create_task(transport.submit_action(write(51, 0x082A, 20)))
    await gateway.arrived.wait()
    manual = asyncio.create_task(transport.submit_manual(read(51, 2)))
    await asyncio.sleep(0)
    with pytest.raises(OfflineError, match="maintenance"):
        await transport.submit(read(51, 2), poll=True)
    with pytest.raises(OfflineError, match="maintenance"):
        await transport.enqueue_controls(((write(51, 0x082A, 30), (51, "a", "write")),))
    with pytest.raises(OfflineError, match="reserved"):
        await transport.submit_manual(read(51, 2))
    gateway.release.set()
    assert await first
    assert await manual
    assert gateway.requests == [write(51, 0x082A, 20), read(51, 2)]
    assert await transport.submit_action(write(51, 0x082A, 40))


async def test_cancelled_manual_waiter_holds_isolation_until_worker_finishes(
    gateway, transport
):
    await transport.connect()
    gateway.block = True
    manual = asyncio.create_task(transport.submit_manual(read(51, 2)))
    await gateway.arrived.wait()
    manual.cancel()
    with pytest.raises(asyncio.CancelledError):
        await manual
    with pytest.raises(OfflineError, match="maintenance"):
        await transport.submit_action(write(51, 0x082A, 20))
    gateway.release.set()
    await asyncio.wait_for(transport._idle.wait(), 1)
    assert await transport.submit_action(write(51, 0x082A, 20))


@pytest.mark.parametrize(
    ("mode", "error"),
    [("timeout", TimeoutError), ("crc", CRCError), ("disconnect", GatewayError)],
)
async def test_manual_failure_does_not_replay_or_hold_maintenance(
    gateway, transport, mode, error
):
    with pytest.raises(OfflineError, match="offline"):
        await transport.submit_manual(read(51, 2))
    await transport.connect()
    gateway.modes[51] = mode
    with pytest.raises(error):
        await transport.submit_manual(read(51, 2))
    assert gateway.requests == [read(51, 2)]
    assert not transport._maintenance
    assert not transport.connected


async def test_manual_rejects_scan_and_unload_cancels_active_manual(gateway, transport):
    await transport.connect()
    async with transport.exclusive():
        with pytest.raises(OfflineError, match="scanning"):
            await transport.submit_manual(read(51, 2))
    gateway.block = True
    manual = asyncio.create_task(transport.submit_manual(read(51, 2)))
    await gateway.arrived.wait()
    with pytest.raises(OfflineError, match="maintenance"):
        async with transport.exclusive():
            pytest.fail("Scan entered during manual transaction")
    await transport.close()
    with pytest.raises(OfflineError, match="closed"):
        await manual
    assert not transport._maintenance
    assert not transport.connected


async def test_manual_draining_rejects_if_prior_transaction_loses_connection(
    gateway, transport
):
    await transport.connect()
    gateway.block = True
    gateway.modes[51] = "disconnect"
    accepted = asyncio.create_task(transport.submit(read(51, 2)))
    await gateway.arrived.wait()
    manual = asyncio.create_task(transport.submit_manual(read(52, 2)))
    await asyncio.sleep(0)
    gateway.release.set()
    with pytest.raises(GatewayError):
        await accepted
    with pytest.raises(OfflineError, match="while draining"):
        await manual
    assert gateway.requests == [read(51, 2)]


async def test_manual_bad_crc_is_sent_verbatim_and_s402_signature_is_rejected(
    gateway, transport
):
    await transport.connect()
    with pytest.raises(ValueError, match="S402"):
        await transport.submit_manual(_s402_packet(7, 2))
    gateway.modes[51] = "timeout"
    valid = read(51, 2)
    bad = valid[:-1] + bytes([valid[-1] ^ 1])
    with pytest.raises(TimeoutError):
        await transport.submit_manual(bad)
    assert gateway.requests == [bad]


async def test_caller_cancellation_stays_cancelled_while_close_reports_offline(
    gateway, transport
):
    gateway.block = True
    first = asyncio.create_task(transport.submit(read(1, 4), poll=True))
    await gateway.arrived.wait()
    waiter = asyncio.create_task(transport.submit(write(2, 0x082A, 80)))
    queued = asyncio.create_task(transport.submit(write(3, 0x082A, 80)))
    await asyncio.sleep(0)
    waiter.cancel()
    await transport.close()
    results = await asyncio.gather(first, waiter, queued, return_exceptions=True)
    assert isinstance(results[0], OfflineError)
    assert isinstance(results[1], asyncio.CancelledError)
    assert isinstance(results[2], OfflineError)
