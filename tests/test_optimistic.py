"""A refused write must not keep its optimistic value; uncertain ones must."""

import asyncio
from unittest.mock import Mock

import pytest

from custom_components.coselig_modbus_hub.optimistic import OptimisticValue
from custom_components.coselig_modbus_hub.protocol import DeviceException
from custom_components.coselig_modbus_hub.transport import OfflineError, Pending


def _staged(error, *, sent=True):
    future = asyncio.get_running_loop().create_future()
    item = Pending(b"", future, "control", sent=sent)
    value = OptimisticValue(10)
    publish = Mock()
    value.stage(80, item, publish)
    assert value.value == 80
    if error is None:
        future.set_result(b"echo")
    else:
        future.set_exception(error)
    return value, future, publish


@pytest.mark.parametrize("code", [1, 2, 3])
async def test_explicit_refusal_restores_the_previous_state(code):
    value, future, publish = _staged(DeviceException(code))
    await asyncio.sleep(0)
    assert value.value == 10
    publish.assert_called_once()
    assert isinstance(future.exception(), DeviceException)


@pytest.mark.parametrize("code", [4, 5, 6])
async def test_other_device_exceptions_stay_uncertain(code):
    value, _future, _publish = _staged(DeviceException(code))
    await asyncio.sleep(0)
    assert value.value == 80


async def test_timeout_and_offline_keep_existing_behaviour():
    for error in (TimeoutError(), OfflineError("x")):
        value, _future, _publish = _staged(error)
        await asyncio.sleep(0)
        assert value.value == 80


async def test_confirmed_and_never_sent_writes_keep_existing_behaviour():
    value, _future, _publish = _staged(None)
    await asyncio.sleep(0)
    assert value.value == 80
    value, _future, _publish = _staged(DeviceException(2), sent=False)
    await asyncio.sleep(0)
    assert value.value == 10


async def test_cancelled_future_is_not_a_refusal():
    value, future, _publish = _staged(None)
    future2 = asyncio.get_running_loop().create_future()
    item = Pending(b"", future2, "control", sent=True)
    other = OptimisticValue(10)
    other.stage(70, item, Mock())
    future2.cancel()
    await asyncio.sleep(0)
    assert other.value == 70
