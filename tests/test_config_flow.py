"""Config Flow intent separation and confirmation regression tests."""

import asyncio
import json
import re
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import probatio
import pytest
from homeassistant.data_entry_flow import FlowResultType

from custom_components.coselig_modbus_hub.config_flow import (
    MODEL_TEXT,
    ConfigFlow,
    CoseligOptionsFlow,
    valid_host,
    validate_gateway,
)
from custom_components.coselig_modbus_hub.const import DOMAIN
from custom_components.coselig_modbus_hub.hub import Hub
from custom_components.coselig_modbus_hub.models import Device, GroupMode, Model
from custom_components.coselig_modbus_hub.profiles import DeviceFamily
from custom_components.coselig_modbus_hub.r410_cover import R410CoverMode
from custom_components.coselig_modbus_hub.scanner import Confidence, ScanResult, scan
from custom_components.coselig_modbus_hub.transport import GatewayError, Transport


def test_model_text_uses_coselig_names_without_legacy_aliases():
    assert MODEL_TEXT == {
        Model.P404: ("4 路 PWM 調光器", "4-channel PWM dimmer"),
        Model.P210: ("2 路 PWM 調光器", "2-channel PWM dimmer"),
        Model.R410: ("4 路繼電器（Relay）", "4-channel relay"),
    }


@pytest.fixture
def flow(hass):
    hass.config.language = "zh-Hant"
    result = ConfigFlow()
    result.hass = hass
    result.handler = DOMAIN
    result.flow_id = "test-flow"
    result.context = {"source": "user"}
    return result


@pytest.fixture
def options(hass, entry):
    hass.config.language = "zh-Hant"
    result = CoseligOptionsFlow()
    result.hass = hass
    result.handler = entry.entry_id
    result.flow_id = "test-options"
    return result


def _selector(result, key):
    return next(
        item
        for schema_key, item in result["data_schema"].schema.items()
        if schema_key.schema == key
    )


def _choices(result, key):
    return _selector(result, key).config["options"]


def _translation_strings(value):
    if isinstance(value, dict):
        for child in value.values():
            yield from _translation_strings(child)
    elif isinstance(value, str):
        yield value


def _translation_placeholders(value):
    return set(re.findall(r"{([A-Za-z_][A-Za-z0-9_]*)}", value))


async def _options_ready(options):
    result = await options.async_step_init()
    assert result["menu_options"] == ["add_device", "manage_devices", "polling"]
    return result


async def _select_modbus(options, slave):
    result = await options.async_step_manage_devices({"device": f"modbus:{slave}"})
    assert result["step_id"] == "device_menu"
    return result


async def _select_s402(options, device_id):
    result = await options.async_step_manage_devices({"device": f"s402:{device_id}"})
    assert result["step_id"] == "s402_device_management"
    return result


async def _open_r410_outputs(options, slave=63):
    await _select_modbus(options, slave)
    return await options.async_step_r410_output_configuration()


async def _add_p404(options, slave):
    options._found = [slave]
    options._detections = {
        slave: ScanResult(
            slave,
            DeviceFamily.DIMMER,
            (Model.P404, Model.P210),
            Model.P404,
            confidence=Confidence.HIGH,
        )
    }
    await options.async_step_scan_result()
    result = await options.async_step_scan_result({"devices": [str(slave)]})
    assert result["step_id"] == "model"
    assert result["data_schema"]({})["model"] == "p404"
    result = await options.async_step_model({"model": "p404"})
    assert result["step_id"] == "groups"
    await options.async_step_groups({"group_a": "single", "group_b": "single"})
    return await options.async_step_groups({"group_a": "single", "group_b": "single"})


@pytest.mark.parametrize(
    "host,expected",
    [
        ("  GATEWAY.local. ", "gateway.local"),
        ("192.168.1.2", "192.168.1.2"),
        ("::1", "::1"),
    ],
)
def test_valid_host(host, expected):
    assert valid_host(host) == expected


@pytest.mark.parametrize(
    "host", ["", "bad host", "-bad", "a" * 64 + ".local", "x" * 254]
)
def test_invalid_host(host):
    with pytest.raises(ValueError):
        valid_host(host)


async def test_validate_gateway_closes_on_success_and_connection_error(gateway):
    assert await validate_gateway({"host": "127.0.0.1", "port": gateway.port}) == {
        "host": "127.0.0.1",
        "port": gateway.port,
    }
    with (
        patch(
            "custom_components.coselig_modbus_hub.config_flow.Transport.connect",
            new=AsyncMock(side_effect=GatewayError),
        ),
        patch(
            "custom_components.coselig_modbus_hub.config_flow.Transport.close",
            new=AsyncMock(),
        ) as close,
    ):
        with pytest.raises(GatewayError):
            await validate_gateway({"host": "gateway", "port": 502})
        close.assert_awaited_once()


async def test_initial_add_flow_has_summary_before_create_and_p404_default(flow):
    scan_results = [
        ScanResult(63, DeviceFamily.RELAY, (Model.R410,), Model.R410),
        ScanResult(
            70,
            DeviceFamily.DIMMER,
            (Model.P404, Model.P210),
            Model.P404,
            "4 個暫存器回覆有效",
            Confidence.HIGH,
        ),
    ]
    with (
        patch(
            "custom_components.coselig_modbus_hub.config_flow.validate_gateway",
            new=AsyncMock(return_value={"host": "test", "port": 502}),
        ),
        patch(
            "custom_components.coselig_modbus_hub.config_flow.scan",
            new=AsyncMock(return_value=scan_results),
        ) as scanner,
    ):
        result = await flow.async_step_user({"host": "test", "port": 502})
        assert result["step_id"] == "setup_devices"
        assert result["menu_options"] == [
            "search_modbus",
            "add_s402",
            "create_gateway_only",
        ]
        scanner.assert_not_awaited()
        assert (await flow.async_step_search_modbus())["step_id"] == "scan_range"
        result = await flow.async_step_scan_range({"scan_start": 51, "scan_end": 80})
        assert result["type"] == FlowResultType.SHOW_PROGRESS
        await flow._scan_task
        assert (await flow.async_step_scan())["step_id"] == "scan_result"
        assert _choices(await flow.async_step_scan_result(), "devices") == [
            {"value": "63", "label": "Slave 63 · R410 繼電器模組"},
            {"value": "70", "label": "Slave 70 · P404 調光器（高可信度）"},
        ]
        result = await flow.async_step_scan_result({"devices": ["63", "70"]})
        assert result["step_id"] == "model"
        assert [device.model for device in flow._working_devices] == [Model.R410]
        assert result["data_schema"]({})["model"] == "p404"
        assert _choices(result, "model") == ["p404", "p210"]
        assert _selector(result, "model").config["translation_key"] == "model"
        assert "可信度：高" in result["description_placeholders"]["model_reason"]
        result = await flow.async_step_model({"model": "p404"})
        assert result["step_id"] == "groups"
        result = await flow.async_step_groups({"group_a": "single", "group_b": "cct"})
        assert result["step_id"] == "add_summary"
        assert result["description_placeholders"]["count"] == "2"
        result = await flow.async_step_confirm_add()
        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert result["options"]["scan_start"] == 51
        assert result["options"]["devices"] == [
            {"slave": 63, "model": "r410"},
            {"slave": 70, "model": "p404", "group_a": "single", "group_b": "cct"},
        ]
        assert result["version"] == 2 and result["minor_version"] == 1


@pytest.mark.parametrize("device_id", [0, 255])
async def test_initial_s402_flow_creates_s402_only_entry_without_scanning(
    flow, device_id
):
    flow._gateway = {"host": "test", "port": 502}
    result = await flow.async_step_setup_devices()
    assert result["menu_options"] == [
        "search_modbus",
        "add_s402",
        "create_gateway_only",
    ]
    with patch(
        "custom_components.coselig_modbus_hub.config_flow.scan",
        new=AsyncMock(side_effect=AssertionError("S402 setup must not scan")),
    ) as scanner:
        result = await flow.async_step_add_s402({"s402_id": device_id})
        assert result["step_id"] == "s402_summary"
        assert (
            "Coselig S402 #" + str(device_id)
            in result["description_placeholders"]["summary"]
        )
        assert "DI1：單擊事件" in result["description_placeholders"]["summary"]
        assert flow._s402_ids == []
        result = await flow.async_step_confirm_s402()
        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert result["options"]["devices"] == []
        assert result["options"]["s402_devices"] == [{"id": device_id}]
        assert result["version"] == 2 and result["minor_version"] == 1
        scanner.assert_not_awaited()


@pytest.mark.parametrize(
    "device_id,error",
    [(-1, "invalid_s402_id"), (256, "invalid_s402_id"), ("bad", "invalid_s402_id")],
)
async def test_s402_id_form_rejects_invalid_range(flow, device_id, error):
    result = await flow.async_step_add_s402({"s402_id": device_id})
    assert result["errors"] == {"s402_id": error}


async def test_s402_initial_cancel_never_creates_entry(flow):
    flow._gateway = {"host": "test", "port": 502}
    await flow.async_step_add_s402({"s402_id": 7})
    result = await flow.async_step_cancel_s402()
    assert result["step_id"] == "setup_devices"
    assert flow._s402_pending_id is None
    assert "options" not in result


async def test_add_s402_rejects_duplicate_id_and_existing_slave_one(
    options, entry, hass
):
    original = {**entry.options, "s402_devices": [{"id": 7}]}
    hass.config_entries.async_update_entry(entry, options=original)
    await _options_ready(options)
    assert options._s402_ids == [7]
    assert (await options.async_step_add_s402({"s402_id": 7}))["errors"] == {
        "s402_id": "duplicate_s402_id"
    }
    options._existing[1] = Device(1, Model.P404)
    assert (await options.async_step_add_s402({"s402_id": 12}))["errors"] == {
        "base": "reserved_slave_one"
    }
    assert entry.options == original


async def test_s402_reserves_scanned_slave_one_but_allows_same_id_as_device(
    options, entry, hass
):
    original = {**entry.options, "s402_devices": [{"id": 51}], "future_option": 9}
    hass.config_entries.async_update_entry(entry, options=original)
    await _options_ready(options)
    options._found = [1, 51]
    options._detections = {1: ScanResult(1), 51: ScanResult(51)}
    result = await options.async_step_scan_result()
    assert _choices(result, "devices") == [
        {"value": "51", "label": "Slave 51 · 需確認型號"}
    ]
    assert "Slave #1 為保留地址" in result["description_placeholders"]["reserved"]
    rejected = await options.async_step_scan_result({"devices": ["1"]})
    assert rejected["errors"] == {"base": "reserved_slave_one"}
    options._working_devices = [Device(51, Model.P404)]
    added = options._persist_add()["data"]
    assert added["devices"][-1] == {
        "slave": 51,
        "model": "p404",
        "group_a": "single",
        "group_b": "single",
    }
    assert added["s402_devices"] == [{"id": 51}]
    assert added["future_option"] == 9


async def test_s402_options_add_remove_confirmation_and_unknown_option_preservation(
    options, entry, hass
):
    original = {
        **entry.options,
        "devices": [],
        "s402_devices": [{"id": 7, "future_device_field": "keep"}],
        "future_option": {"keep": True},
    }
    hass.config_entries.async_update_entry(entry, options=original)
    await _options_ready(options)
    assert (await options.async_step_add_device())["menu_options"] == [
        "search_modbus",
        "add_s402",
        "back_to_options",
    ]
    summary = await options.async_step_add_s402({"s402_id": 12})
    assert summary["step_id"] == "s402_summary"
    assert entry.options == original
    added = await options.async_step_confirm_s402()
    assert added["data"]["devices"] == original["devices"]
    assert added["data"]["s402_devices"] == [
        {"id": 7, "future_device_field": "keep"},
        {"id": 12},
    ]
    assert added["data"]["future_option"] == {"keep": True}
    assert added["data"]["poll_interval"] == original["poll_interval"]
    assert added["data"]["scan_start"] == original["scan_start"]
    assert added["data"]["scan_end"] == original["scan_end"]

    hass.config_entries.async_update_entry(entry, options=added["data"])
    await options.async_step_init()
    device = await _select_s402(options, 7)
    assert device["menu_options"] == [
        "remove_managed_s402",
        "back_to_device_list",
    ]
    assert device["description_placeholders"]["details"] == "DI1\nDI2\nDI3\nDI4"
    result = await options.async_step_remove_managed_s402()
    assert result["step_id"] == "s402_remove_summary"
    assert entry.options == added["data"]
    await options.async_step_cancel_s402_remove()
    assert entry.options == added["data"]
    await options.async_step_remove_managed_s402()
    removed = await options.async_step_confirm_s402_remove()
    assert removed["data"]["s402_devices"] == [{"id": 12}]
    assert removed["data"]["devices"] == original["devices"]
    assert removed["data"]["future_option"] == {"keep": True}


async def test_remove_s402_empty_state_has_return_menu(options, entry, hass):
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "devices": [], "s402_devices": []}
    )
    original = dict(entry.options)
    await _options_ready(options)
    result = await options.async_step_manage_devices()
    assert result["step_id"] == "manage_devices_empty"
    assert result["description_placeholders"] is None
    assert result["menu_options"] == ["back_to_options"]
    assert (await options.async_step_back_to_options())["step_id"] == "init"
    assert entry.options == original


@pytest.mark.parametrize(
    (
        "filename",
        "expected_title",
        "expected_description",
        "expected_empty_title",
        "expected_empty_description",
        "expected_back_label",
    ),
    [
        (
            "strings.json",
            "Select device",
            "Select the device you want to manage.",
            "Installed devices",
            "No devices are configured.",
            "Back to settings",
        ),
        (
            "translations/en.json",
            "Select device",
            "Select the device you want to manage.",
            "Installed devices",
            "No devices are configured.",
            "Back to settings",
        ),
        (
            "translations/zh-Hant.json",
            "選擇裝置",
            "選擇要管理的裝置。",
            "已安裝裝置",
            "尚未設定任何裝置。",
            "返回設定",
        ),
    ],
)
def test_manage_device_translation_steps_use_only_static_text(
    filename,
    expected_title,
    expected_description,
    expected_empty_title,
    expected_empty_description,
    expected_back_label,
):
    path = Path("custom_components/coselig_modbus_hub") / filename
    steps = json.loads(path.read_text())["options"]["step"]
    manage = steps["manage_devices"]
    empty = steps["manage_devices_empty"]

    assert manage["title"] == expected_title
    assert manage["description"] == expected_description
    assert empty["title"] == expected_empty_title
    assert empty["description"] == expected_empty_description
    for step in (manage, empty):
        assert all(
            "{" not in text and "}" not in text for text in _translation_strings(step)
        )
    assert empty["menu_options"]["back_to_options"] == expected_back_label


@pytest.mark.parametrize(
    "filename", ["strings.json", "translations/en.json", "translations/zh-Hant.json"]
)
def test_device_oriented_options_pages_have_static_titles_and_matching_descriptions(
    filename,
):
    path = Path("custom_components/coselig_modbus_hub") / filename
    steps = json.loads(path.read_text())["options"]["step"]
    expected_titles = (
        {
            "device_menu": "裝置管理",
            "s402_device_management": "S402 裝置",
            "model": "確認裝置型號",
            "groups": "輸出模式",
        }
        if filename.endswith("zh-Hant.json")
        else {
            "device_menu": "Device management",
            "s402_device_management": "S402 device",
            "model": "Confirm device model",
            "groups": "Output mode",
        }
    )
    device_oriented_steps = {
        "add_device",
        "manage_devices",
        "manage_devices_empty",
        "device_menu",
        "s402_device_management",
        "r410_output_configuration",
    }

    for step_id in device_oriented_steps:
        assert "{" not in steps[step_id]["title"]
        assert "}" not in steps[step_id]["title"]
    for step_id, expected_title in expected_titles.items():
        assert steps[step_id]["title"] == expected_title

    assert _translation_placeholders(steps["device_menu"]["description"]) == {
        "device",
        "details",
    }
    assert _translation_placeholders(
        steps["s402_device_management"]["description"]
    ) == {"device", "details"}
    assert _translation_placeholders(
        steps["r410_output_configuration"]["description"]
    ) == {"allocations", "reason"}
    assert _translation_placeholders(steps["model"]["description"]) == {
        "slave",
        "family",
        "recommended",
        "model_reason",
    }
    assert _translation_placeholders(steps["groups"]["description"]) == {"slave"}
    assert all(
        not _translation_placeholders(step.get("title", "")) for step in steps.values()
    )

    # The legacy Config Flow title interpolation remains unchanged.
    config_steps = json.loads(path.read_text())["config"]["step"]
    assert _translation_placeholders(config_steps["model"]["title"]) == {"slave"}
    assert _translation_placeholders(config_steps["groups"]["title"]) == {"slave"}


async def test_s402_flows_handle_missing_pending_and_configured_list_safely(
    flow, options, entry
):
    assert (await flow.async_step_back_to_device_management())[
        "step_id"
    ] == "setup_devices"
    assert (await flow.async_step_s402_summary())["step_id"] == "add_s402"
    assert (await flow.async_step_confirm_s402())["step_id"] == "add_s402"
    assert (await options.async_step_cancel_s402())["step_id"] == "add_device"

    await _options_ready(options)
    options._existing = {}
    options._s402_ids = [7]
    original = dict(entry.options)
    result = await options.async_step_manage_devices()
    assert _choices(result, "device") == [
        {"value": "s402:7", "label": "S402 #7 · 4 路場景輸入"}
    ]
    assert result["description_placeholders"] is None
    assert entry.options == original
    result = await options.async_step_manage_devices({"device": "s402:7"})
    assert result["step_id"] == "s402_device_management"
    result = await options.async_step_remove_managed_s402()
    assert result["step_id"] == "s402_remove_summary"
    assert "s402_devices" not in entry.options


async def test_initial_p210_can_be_selected_and_canceled_without_create(flow):
    flow._gateway = {"host": "test", "port": 502}
    flow._detections = {62: ScanResult(62, DeviceFamily.DIMMER)}
    flow._found = [62]
    await flow.async_step_scan_result({"devices": ["62"]})
    result = await flow.async_step_model({"model": "p210"})
    assert result["data_schema"]({}) == {"group_a": "single"}
    result = await flow.async_step_groups({"group_a": "cct"})
    assert result["step_id"] == "add_summary"
    result = await flow.async_step_cancel_add()
    assert result["step_id"] == "setup_devices"
    assert flow._working_devices == [] and flow._found == [] and flow._selected == []


@pytest.mark.parametrize("start,end", [(1, 247), (51, 80), (1, 10)])
async def test_config_flow_custom_range_waits_for_submit(flow, start, end):
    flow._gateway = {"host": "test", "port": 502}
    with patch(
        "custom_components.coselig_modbus_hub.config_flow.scan",
        new=AsyncMock(return_value=[]),
    ) as scanner:
        assert (await flow.async_step_scan_range())["step_id"] == "scan_range"
        scanner.assert_not_awaited()
        result = await flow.async_step_scan_range(
            {"scan_start": start, "scan_end": end}
        )
        assert result["type"] == FlowResultType.SHOW_PROGRESS
        await flow._scan_task
        scanner.assert_awaited_once()
        assert scanner.call_args.args[1:3] == (start, end)
        assert (await flow.async_step_scan())["step_id"] == "scan_failed"


@pytest.mark.parametrize(
    "start,end", [(0, 10), (1, 248), (-1, 32), (248, 248), (1.5, 10), (1, 10.5)]
)
async def test_scan_range_bounds_reject_before_creating_task(flow, start, end):
    schema = (await flow.async_step_scan_range())["data_schema"]
    with pytest.raises(Exception):
        schema({"scan_start": start, "scan_end": end})
    assert flow._scan_task is None


@pytest.mark.parametrize(
    "family,candidates,recommended,expect_model",
    [
        (DeviceFamily.DIMMER, (Model.P404, Model.P210), Model.P404, True),
        (DeviceFamily.RELAY, (Model.R410,), Model.R410, False),
        (DeviceFamily.UNKNOWN, tuple(Model), None, True),
    ],
)
async def test_model_flow_recommendations_and_single_r410_skip(
    flow, family, candidates, recommended, expect_model
):
    flow._gateway = {"host": "test", "port": 502}
    flow._found = [51]
    flow._detections = {51: ScanResult(51, family, candidates, recommended)}
    result = await flow.async_step_scan_result({"devices": ["51"]})
    if expect_model:
        assert result["step_id"] == "model"
        default = recommended or Model.P404
        assert list(result["data_schema"].schema)[0].default is probatio.UNDEFINED
        assert _choices(result, "model") == [model.value for model in candidates]
        assert result["description_placeholders"]["recommended"] == (
            recommended.value.upper() if recommended else "—"
        )
        result = await flow.async_step_model({"model": default.value})
    else:
        assert result["step_id"] == "add_summary"
    assert result["step_id"] == (
        "add_summary" if family == DeviceFamily.RELAY else "groups"
    )
    if family == DeviceFamily.RELAY:
        assert flow._working_devices == [Device(51, Model.R410)]


async def test_scan_error_no_new_and_range_validation(flow, options):
    assert (await flow.async_step_scan_range())["step_id"] == "scan_range"
    assert (await flow.async_step_scan_range({"scan_start": 80, "scan_end": 51}))[
        "errors"
    ] == {"base": "invalid_range"}
    with pytest.raises(Exception):
        (await flow.async_step_scan_range())["data_schema"](
            {"scan_start": 0, "scan_end": 247}
        )
    flow._gateway = {"host": "test", "port": 502}
    with patch(
        "custom_components.coselig_modbus_hub.config_flow.scan",
        new=AsyncMock(side_effect=GatewayError),
    ):
        await flow.async_step_scan_range({"scan_start": 51, "scan_end": 80})
        await asyncio.gather(flow._scan_task, return_exceptions=True)
        assert (await flow.async_step_scan())["step_id"] == "scan_failed"
        assert (await flow.async_step_scan_failed())["menu_options"] == [
            "rescan",
            "scan_range",
            "cancel",
        ]
    options._existing = {1: Device(1, Model.P404), 3: Device(3, Model.P210)}
    options._gateway = {"host": "test", "port": 502}
    with patch(
        "custom_components.coselig_modbus_hub.config_flow.scan",
        new=AsyncMock(return_value=[ScanResult(1)]),
    ):
        await options.async_step_scan_range({"scan_start": 1, "scan_end": 32})
        await options._scan_task
        assert (await options.async_step_scan())["step_id"] == "scan_no_new"
    result = await options.async_step_scan_no_new()
    assert result["menu_options"] == [
        "rescan",
        "scan_range",
        "back_to_add_device",
    ]
    assert "Slave 3 · P210 · 未在線" in result["description_placeholders"]["missing"]
    assert "Slave 1 · P404" in result["description_placeholders"]["existing"]


async def test_progress_rescan_and_summary_entrypoints(flow, options):
    flow._scan_progress(2, 10, 1)
    assert flow._progress == {"current": "2", "total": "10", "found": "1"}
    assert (await flow.async_step_rescan())["step_id"] == "scan_range"
    options._existing = {1: Device(1, Model.P404)}
    options._found = [1]
    assert (await options.async_step_scan_result())["step_id"] == "scan_no_new"
    options._working_devices = [Device(1, Model.P404)]
    assert (await options.async_step_add_summary())["step_id"] == "add_summary"
    options._flow_action = "edit"
    options._edit_old = Device(1, Model.P404)
    assert (await options.async_step_edit_summary())["step_id"] == "edit_summary"
    flow._working_devices = [Device(1, Model.R410)]
    assert (await flow.async_step_confirm_edit())["reason"] == "user_cancelled"


async def test_cancel_scan_task_and_cleanly_returns_to_menu(flow, options):
    flow._gateway = {"host": "test", "port": 502}
    gate = asyncio.Event()
    with patch(
        "custom_components.coselig_modbus_hub.config_flow.scan",
        new=AsyncMock(side_effect=lambda *args: gate.wait()),
    ):
        result = await flow.async_step_scan_range({"scan_start": 33, "scan_end": 247})
        assert result["type"] == FlowResultType.SHOW_PROGRESS
        task = flow._scan_task
        flow.async_remove()
        await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()
    assert (await flow.async_step_cancel())["step_id"] == "setup_devices"
    assert (await options.async_step_cancel())["step_id"] == "add_device"
    options.async_remove()


async def test_options_menus_and_add_only_new_with_confirmation(options, entry, hass):
    original = {
        **entry.options,
        "future_option": {"keep": True},
        "devices": [
            {"slave": 1, "model": "p404", "group_a": "cct", "group_b": "single"},
            {"slave": 3, "model": "p210", "group_a": "cct"},
        ],
    }
    hass.config_entries.async_update_entry(entry, options=original)
    await _options_ready(options)
    assert (await options.async_step_init())["step_id"] == "init"
    assert (await options.async_step_add_device())["menu_options"] == [
        "search_modbus",
        "add_s402",
        "back_to_options",
    ]
    managed = await options.async_step_manage_devices()
    assert [item["value"] for item in _choices(managed, "device")] == [
        "modbus:1",
        "modbus:3",
    ]
    options._found = [1, 3, 63]
    options._detections = {
        63: ScanResult(63, DeviceFamily.DIMMER, (Model.P404, Model.P210), Model.P404)
    }
    result = await options.async_step_scan_result()
    assert _choices(result, "devices") == [
        {"value": "63", "label": "Slave 63 · 調光器（需確認 P404／P210）"}
    ]
    assert "Slave 1 · P404" in result["description_placeholders"]["existing"]
    # Deselecting all New devices raises a validation error; it cannot remove existing.
    empty = await options.async_step_scan_result({"devices": []})
    assert empty["errors"] == {"devices": "no_devices"}
    assert entry.options == original
    result = await options.async_step_scan_result({"devices": ["63"]})
    assert result["step_id"] == "model"
    assert [device.slave for device in options._working_devices] == []
    result = await options.async_step_model({"model": "p404"})
    await options.async_step_groups({"group_a": "single", "group_b": "cct"})
    result = await options.async_step_groups({"group_a": "single", "group_b": "cct"})
    assert result["step_id"] == "add_summary"
    assert entry.options == original
    result = await options.async_step_confirm_add()
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert [device["slave"] for device in result["data"]["devices"]] == [1, 3, 63]
    assert result["data"]["devices"][0]["group_a"] == "cct"
    assert result["data"]["devices"][1]["group_a"] == "cct"
    assert result["data"]["future_option"] == {"keep": True}
    assert result["data"]["poll_interval"] == original["poll_interval"]
    assert result["data"]["scan_start"] == original["scan_start"]
    assert result["data"]["scan_end"] == original["scan_end"]


async def test_unified_device_selector_routes_each_device_to_its_capabilities(
    options, entry, hass
):
    devices = [
        {"slave": 51, "model": "p404", "group_a": "single", "group_b": "cct"},
        {"slave": 22, "model": "p210", "group_a": "cct"},
        {"slave": 63, "model": "r410"},
    ]
    s402 = [{"id": 7}]
    cover = _cover_options(slave=63)
    original = {
        **entry.options,
        "devices": devices,
        "s402_devices": s402,
        "r410_covers": [cover],
        "future_option": {"keep": True},
    }
    hass.config_entries.async_update_entry(entry, options=original)
    await _options_ready(options)
    result = await options.async_step_manage_devices()
    assert result["description_placeholders"] is None
    assert _choices(result, "device") == [
        {"value": "modbus:22", "label": "P210 #22 · 2 路 PWM 調光器"},
        {"value": "modbus:51", "label": "P404 #51 · 4 路 PWM 調光器"},
        {"value": "modbus:63", "label": "R410 #63 · 4 路繼電器（Relay）"},
        {"value": "s402:7", "label": "S402 #7 · 4 路場景輸入"},
    ]
    assert entry.options == original

    p404 = await _select_modbus(options, 51)
    assert p404["description_placeholders"] == {
        "device": "P404 #51",
        "details": "4 路 PWM 調光器",
    }
    assert p404["menu_options"] == [
        "output_mode",
        "edit_model",
        "remove_managed_device",
        "back_to_device_list",
    ]
    result = await options.async_step_output_mode()
    assert result["data_schema"]({}) == {"group_a": "single", "group_b": "cct"}
    assert entry.options == original
    assert (await options.async_step_cancel_edit())["step_id"] == "device_menu"
    assert entry.options == original

    p210 = await options.async_step_manage_devices({"device": "modbus:22"})
    assert p210["step_id"] == "device_menu"
    assert p210["description_placeholders"] == {
        "device": "P210 #22",
        "details": "2 路 PWM 調光器",
    }
    assert (await options.async_step_output_mode())["data_schema"]({}) == {
        "group_a": "cct"
    }
    assert entry.options == original

    r410 = await options.async_step_manage_devices({"device": "modbus:63"})
    assert r410["description_placeholders"] == {
        "device": "R410 #63",
        "details": "4 路繼電器（Relay）",
    }
    assert r410["menu_options"][0] == "r410_output_configuration"
    page = await options.async_step_r410_output_configuration()
    assert set(page["description_placeholders"]) == {"allocations", "reason"}
    assert "Garage" in page["description_placeholders"]["allocations"]
    assert page["menu_options"] == [
        "add_r410_cover",
        "edit_r410_cover",
        "remove_r410_cover",
        "back_to_device_menu",
    ]
    assert entry.options == original

    s402_page = await _select_s402(options, 7)
    assert s402_page["description_placeholders"] == {
        "device": "S402 #7",
        "details": "DI1\nDI2\nDI3\nDI4",
    }
    assert s402_page["menu_options"] == [
        "remove_managed_s402",
        "back_to_device_list",
    ]
    assert entry.options == original

    invalid = await options.async_step_manage_devices({"device": "modbus:999"})
    assert invalid["errors"] == {"device": "device_not_found"}
    malformed = await options.async_step_manage_devices({"device": "bad"})
    assert malformed["errors"] == {"device": "device_not_found"}
    assert entry.options == original


async def test_scan_range_form_remembers_saved_range_and_has_no_separate_entry(
    options, entry, hass
):
    original = {**entry.options, "scan_start": 51, "scan_end": 80}
    hass.config_entries.async_update_entry(entry, options=original)
    await _options_ready(options)
    assert not hasattr(options, "async_step_communication_scan_range")
    form = await options.async_step_scan_range()
    assert form["step_id"] == "scan_range"
    assert form["data_schema"]({}) == {"scan_start": 51, "scan_end": 80}
    assert (await options.async_step_scan_range({"scan_start": 80, "scan_end": 51}))[
        "errors"
    ] == {"base": "invalid_range"}
    with pytest.raises(Exception):
        form["data_schema"]({"scan_start": 0, "scan_end": 248})
    assert entry.options == original


async def test_stale_device_routes_and_back_actions_are_navigation_only(
    options, entry, hass
):
    original = {
        **entry.options,
        "devices": [
            {"slave": 51, "model": "p404", "group_a": "single", "group_b": "single"},
            {"slave": 63, "model": "r410"},
        ],
        "s402_devices": [{"id": 7}],
        "future_option": "keep",
    }
    hass.config_entries.async_update_entry(entry, options=original)
    await _options_ready(options)
    assert (await options.async_step_manage_devices({"device": "bad"}))["errors"] == {
        "device": "device_not_found"
    }
    assert (await options.async_step_manage_devices({"device": "unknown:2"}))[
        "errors"
    ] == {"device": "device_not_found"}
    assert (await options.async_step_manage_devices({"device": None}))["errors"] == {
        "device": "device_not_found"
    }
    assert (await options.async_step_manage_devices({"device": "modbus:999"}))[
        "errors"
    ] == {"device": "device_not_found"}

    await _select_modbus(options, 63)
    assert (await options.async_step_output_mode())["step_id"] == "device_menu"
    assert (await options.async_step_back_to_r410_output_configuration())[
        "step_id"
    ] == "r410_output_configuration"
    assert (await options.async_step_edit_r410_cover())["menu_options"] == [
        "back_to_r410_output_configuration"
    ]
    assert (await options.async_step_back_to_device_menu())["step_id"] == "device_menu"
    assert (await options.async_step_back_to_device_list())[
        "step_id"
    ] == "manage_devices"
    assert (await options.async_step_back_to_add_device())["step_id"] == "add_device"
    assert (await options.async_step_cancel_add())["step_id"] == "add_device"
    options._flow_action = "edit"
    options._managed_id = 999
    assert (await options.async_step_cancel_edit())["step_id"] == "manage_devices"

    options._managed_kind = "invalid"
    options._managed_id = 63
    assert (await options.async_step_device_menu())["step_id"] == "manage_devices"
    assert (await options.async_step_output_mode())["step_id"] == "manage_devices"
    assert (await options.async_step_remove_managed_device())["step_id"] == (
        "manage_devices"
    )
    assert (await options.async_step_s402_device_management())["step_id"] == (
        "manage_devices"
    )
    assert (await options.async_step_remove_managed_s402())["step_id"] == (
        "manage_devices"
    )
    assert entry.options == original


async def test_reconfigure_flow_remains_available_for_gateway_host_and_port(
    flow, entry
):
    flow.context = {"source": "reconfigure", "entry_id": entry.entry_id}
    form = await flow.async_step_reconfigure()
    assert form["step_id"] == "reconfigure"
    assert form["data_schema"]({}) == entry.data
    with (
        patch(
            "custom_components.coselig_modbus_hub.config_flow.validate_gateway",
            new=AsyncMock(return_value={"host": "new-gateway.local", "port": 1502}),
        ),
        patch.object(
            flow,
            "async_update_reload_and_abort",
            return_value={
                "type": FlowResultType.ABORT,
                "reason": "reconfigure_successful",
            },
        ) as update,
    ):
        result = await flow.async_step_reconfigure(
            {"host": "new-gateway.local", "port": 1502}
        )
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    update.assert_called_once_with(
        entry,
        data={"host": "new-gateway.local", "port": 1502},
        title="Coselig new-gateway.local",
        unique_id="new-gateway.local:1502",
    )


async def test_add_r410_jumps_to_summary_and_does_not_replace_existing(options):
    await _options_ready(options)
    options._found = [63]
    options._detections = {
        63: ScanResult(63, DeviceFamily.RELAY, (Model.R410,), Model.R410)
    }
    await options.async_step_scan_result()
    result = await options.async_step_scan_result({"devices": ["63"]})
    assert result["step_id"] == "add_summary"
    assert [device.slave for device in options._working_devices] == [63]
    assert "R410 · 4 路繼電器（Relay）" in result["description_placeholders"]["summary"]


async def test_edit_one_device_preserves_unchanged_groups_and_summary(
    options, entry, hass
):
    existing = [
        {"slave": 1, "model": "p404", "group_a": "cct", "group_b": "single"},
        {"slave": 3, "model": "p210", "group_a": "cct"},
    ]
    original = {**entry.options, "devices": existing, "future_option": 9}
    hass.config_entries.async_update_entry(entry, options=original)
    await _options_ready(options)
    result = await options.async_step_manage_devices()
    assert [item["value"] for item in _choices(result, "device")] == [
        "modbus:1",
        "modbus:3",
    ]
    await _select_modbus(options, 1)
    assert (await options.async_step_device_menu())["menu_options"] == [
        "output_mode",
        "edit_model",
        "remove_managed_device",
        "back_to_device_list",
    ]
    result = await options.async_step_output_mode()
    result = await options.async_step_groups()
    assert result["data_schema"]({}) == {"group_a": "cct", "group_b": "single"}
    result = await options.async_step_groups({"group_a": "cct", "group_b": "single"})
    assert result["step_id"] == "edit_summary"
    assert "目前：P404" in result["description_placeholders"]["summary"]
    assert "新輸出設定" in result["description_placeholders"]["summary"]
    assert entry.options == original
    result = await options.async_step_confirm_edit()
    assert result["data"]["devices"] == existing
    assert result["data"]["devices"][1] == existing[1]
    assert result["data"]["future_option"] == 9


async def test_modbus_management_edits_output_mode_without_changing_model(
    options, entry, hass
):
    original = {
        **entry.options,
        "devices": [
            {"slave": 1, "model": "p404", "group_a": "cct", "group_b": "cct"},
            {"slave": 3, "model": "p210", "group_a": "single"},
        ],
    }
    hass.config_entries.async_update_entry(entry, options=original)
    await _options_ready(options)
    await _select_modbus(options, 1)
    result = await options.async_step_output_mode()
    assert result["step_id"] == "groups"
    assert result["data_schema"]({}) == {"group_a": "cct", "group_b": "cct"}
    result = await options.async_step_groups({"group_a": "single", "group_b": "single"})
    assert result["step_id"] == "edit_summary"
    assert "P404" in result["description_placeholders"]["summary"]
    assert entry.options == original
    assert (await options.async_step_cancel_edit())["step_id"] == "device_menu"
    saved = await options.async_step_confirm_edit()
    assert saved["data"]["devices"][0]["model"] == "p404"
    assert [
        item["value"]
        for item in _choices(await options.async_step_manage_devices(), "device")
    ] == [
        "modbus:1",
        "modbus:3",
    ]


async def test_remove_selected_device_requires_confirmation_and_preserves_options(
    options, entry, hass
):
    original = {
        **entry.options,
        "devices": [
            {"slave": 1, "model": "p404"},
            {"slave": 3, "model": "p210"},
        ],
        "future_option": [1, 2],
    }
    hass.config_entries.async_update_entry(entry, options=original)
    await _options_ready(options)
    result = await options.async_step_manage_devices()
    assert _choices(result, "device") == [
        {"value": "modbus:1", "label": "P404 #1 · 4 路 PWM 調光器"},
        {"value": "modbus:3", "label": "P210 #3 · 2 路 PWM 調光器"},
    ]
    await _select_modbus(options, 3)
    result = await options.async_step_remove_managed_device()
    assert result["step_id"] == "remove_summary"
    assert "P210 #3" in result["description_placeholders"]["devices"]
    assert entry.options == original
    assert (await options.async_step_remove_summary())["step_id"] == "remove_summary"
    assert (await options.async_step_cancel_remove())["step_id"] == "device_menu"
    await options.async_step_remove_managed_device()
    result = await options.async_step_confirm_remove()
    assert result["data"]["devices"] == [{"slave": 1, "model": "p404"}]
    assert result["data"]["future_option"] == [1, 2]
    assert result["data"]["poll_interval"] == original["poll_interval"]
    assert result["data"]["scan_start"] == original["scan_start"]
    assert result["data"]["scan_end"] == original["scan_end"]


async def test_add_and_edit_preserve_raw_unmodified_device_options(
    options, entry, hass
):
    devices = [
        {
            "slave": 1,
            "model": "p404",
            "group_a": "single",
            "group_b": "single",
            "future_device_option": {"keep": True},
        },
        {"slave": 3, "model": "p210"},
    ]
    original = {**entry.options, "devices": devices, "future_option": "preserved"}
    hass.config_entries.async_update_entry(entry, options=original)
    await _options_ready(options)
    options._working_devices = [Device(70, Model.R410)]
    added = options._persist_add()["data"]
    assert added["devices"] == devices + [{"slave": 70, "model": "r410"}]
    assert added["future_option"] == "preserved"

    options._working_devices = [
        Device(1, Model.P404, group_a=GroupMode.CCT, group_b=GroupMode.SINGLE)
    ]
    edited = options._persist_edit()["data"]
    assert edited["devices"] == [
        {
            "slave": 1,
            "model": "p404",
            "group_a": "cct",
            "group_b": "single",
            "future_device_option": {"keep": True},
        },
        devices[1],
    ]


async def test_edit_and_remove_empty_device_lists_have_safe_back_path(
    options, entry, hass
):
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "devices": []}
    )
    original = dict(entry.options)
    await _options_ready(options)
    empty = await options.async_step_manage_devices()
    assert empty["step_id"] == "manage_devices_empty"
    assert empty["description_placeholders"] is None
    assert empty["menu_options"] == ["back_to_options"]
    assert (await options.async_step_back_to_options())["step_id"] == "init"
    assert entry.options == original


async def test_polling_preserves_unknown_options_and_applies_runtime_value(
    options, entry, hass
):
    original = {**entry.options, "future_option": "preserved"}
    hass.config_entries.async_update_entry(entry, options=original)
    await _options_ready(options)
    form = await options.async_step_polling()
    assert form["description_placeholders"] == {"default": "2"}
    assert form["data_schema"]({})["poll_interval"] == 2.0
    assert (await options.async_step_polling({"poll_interval": 0.4}))["errors"] == {
        "poll_interval": "invalid_poll_interval"
    }
    hub = Hub.create(hass, "test", 502, (Device(1, Model.P404),), 2)
    entry.runtime_data = hub
    result = await options.async_step_polling({"poll_interval": 1.0})
    assert result["data"]["poll_interval"] == 1.0
    assert result["data"]["future_option"] == "preserved"
    assert hub.coordinator.poll_interval == 1.0
    await hub.stop()


async def test_polling_without_runtime_and_add_without_local_range(options, entry):
    await _options_ready(options)
    result = await options.async_step_polling({"poll_interval": 0})
    assert result["data"]["poll_interval"] == 0
    assert result["data"]["devices"] == entry.options["devices"]
    options._working_devices = [Device(70, Model.R410)]
    options._options.pop("scan_start")
    options._options.pop("scan_end")
    result = options._persist_add()
    assert result["data"]["scan_start"] == entry.options["scan_start"]
    assert result["data"]["scan_end"] == entry.options["scan_end"]


async def test_options_scan_uses_runtime_hub_and_only_saves_range_after_add(
    options, entry, hass
):
    await _options_ready(options)
    hub = Hub.create(hass, "test", 502, (Device(1, Model.P404),), 0)
    entry.runtime_data = hub
    with patch.object(
        hub, "scan", new=AsyncMock(return_value=[ScanResult(1), ScanResult(60)])
    ) as scanner:
        await options.async_step_search_modbus()
        result = await options.async_step_scan_range({"scan_start": 51, "scan_end": 80})
        assert result["type"] == FlowResultType.SHOW_PROGRESS
        await options._scan_task
        assert (await options.async_step_scan())["step_id"] == "scan_result"
        scanner.assert_awaited_once_with(51, 80, options._scan_progress)
        assert options._found == [1, 60]
    await hub.stop()


async def test_scan_cancel_and_gateway_errors_keep_existing_options_unchanged(
    options, entry
):
    await _options_ready(options)
    original = dict(entry.options)
    with patch(
        "custom_components.coselig_modbus_hub.config_flow.scan",
        new=AsyncMock(return_value=[]),
    ):
        await options.async_step_search_modbus()
        await options.async_step_scan_range({"scan_start": 1, "scan_end": 10})
        await options._scan_task
        result = await options.async_step_scan()
        assert result["step_id"] == "scan_no_new"
        assert entry.options == original


async def test_native_options_save_after_explicit_add_confirmation(hass, entry):
    original = dict(entry.options)
    with patch(
        "custom_components.coselig_modbus_hub.config_flow.scan",
        new=AsyncMock(
            return_value=[ScanResult(70, DeviceFamily.RELAY, (Model.R410,), Model.R410)]
        ),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        flow_id = result["flow_id"]
        assert result["menu_options"] == ["add_device", "manage_devices", "polling"]
        result = await hass.config_entries.options.async_configure(
            flow_id, {"next_step_id": "add_device"}
        )
        assert result["menu_options"] == [
            "search_modbus",
            "add_s402",
            "back_to_options",
        ]
        result = await hass.config_entries.options.async_configure(
            flow_id, {"next_step_id": "search_modbus"}
        )
        assert result["step_id"] == "scan_range"
        result = await hass.config_entries.options.async_configure(
            flow_id, {"scan_start": 70, "scan_end": 70}
        )
        assert result["type"] == FlowResultType.SHOW_PROGRESS
        await hass.async_block_till_done()
        result = await hass.config_entries.options.async_configure(flow_id)
        assert result["step_id"] == "scan_result"
        result = await hass.config_entries.options.async_configure(
            flow_id, {"devices": ["70"]}
        )
        assert result["step_id"] == "add_summary"
        assert entry.options == original
        result = await hass.config_entries.options.async_configure(
            flow_id, {"next_step_id": "confirm_add"}
        )
        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert [item["slave"] for item in entry.options["devices"]] == [1, 3, 70]


async def test_native_remove_flow_requires_separate_confirm_step(hass, entry):
    original = {
        **entry.options,
        "devices": [
            {"slave": 1, "model": "p404"},
            {"slave": 3, "model": "p210"},
        ],
    }
    hass.config_entries.async_update_entry(entry, options=original)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    flow_id = result["flow_id"]
    result = await hass.config_entries.options.async_configure(
        flow_id, {"next_step_id": "manage_devices"}
    )
    assert _choices(result, "device") == [
        {"value": "modbus:1", "label": "P404 #1 · 4-channel PWM dimmer"},
        {"value": "modbus:3", "label": "P210 #3 · 2-channel PWM dimmer"},
    ]
    result = await hass.config_entries.options.async_configure(
        flow_id, {"device": "modbus:3"}
    )
    result = await hass.config_entries.options.async_configure(
        flow_id, {"next_step_id": "remove_managed_device"}
    )
    assert result["step_id"] == "remove_summary"
    assert entry.options == original
    result = await hass.config_entries.options.async_configure(
        flow_id, {"next_step_id": "confirm_remove"}
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"]["devices"] == [{"slave": 1, "model": "p404"}]


async def test_native_initial_flow_creates_entry_only_after_summary_confirmation(hass):
    results = [
        ScanResult(1, DeviceFamily.DIMMER, (Model.P404, Model.P210), Model.P404),
        ScanResult(70, DeviceFamily.RELAY, (Model.R410,), Model.R410),
    ]
    with (
        patch(
            "custom_components.coselig_modbus_hub.config_flow.validate_gateway",
            new=AsyncMock(return_value={"host": "gateway.local", "port": 502}),
        ),
        patch(
            "custom_components.coselig_modbus_hub.config_flow.scan",
            new=AsyncMock(return_value=results),
        ) as scanner,
        patch(
            "custom_components.coselig_modbus_hub.async_setup_entry",
            new=AsyncMock(return_value=True),
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        flow_id = result["flow_id"]
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"host": "gateway.local", "port": 502}
        )
        assert result["step_id"] == "setup_devices"
        scanner.assert_not_awaited()
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"next_step_id": "search_modbus"}
        )
        assert result["step_id"] == "scan_range"
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"scan_start": 1, "scan_end": 80}
        )
        assert result["type"] == FlowResultType.SHOW_PROGRESS
        await hass.async_block_till_done()
        result = await hass.config_entries.flow.async_configure(flow_id)
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"devices": ["1", "70"]}
        )
        assert result["step_id"] == "model"
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"model": "p404"}
        )
        assert result["step_id"] == "groups"
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"group_a": "single", "group_b": "cct"}
        )
        assert result["step_id"] == "add_summary"
        assert len(hass.config_entries.async_entries(DOMAIN)) == 0
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"next_step_id": "confirm_add"}
        )
        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert len(hass.config_entries.async_entries(DOMAIN)) == 1
        assert result["version"] == 2 and result["minor_version"] == 1


async def test_native_s402_only_initial_flow_creates_entry_after_confirm(hass):
    with (
        patch(
            "custom_components.coselig_modbus_hub.config_flow.validate_gateway",
            new=AsyncMock(return_value={"host": "gateway.local", "port": 502}),
        ),
        patch(
            "custom_components.coselig_modbus_hub.config_flow.scan",
            new=AsyncMock(side_effect=AssertionError("Must not scan S402-only bus")),
        ) as scanner,
        patch(
            "custom_components.coselig_modbus_hub.async_setup_entry",
            new=AsyncMock(return_value=True),
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        flow_id = result["flow_id"]
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"host": "gateway.local", "port": 502}
        )
        assert result["step_id"] == "setup_devices"
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"next_step_id": "add_s402"}
        )
        assert result["step_id"] == "add_s402"
        result = await hass.config_entries.flow.async_configure(flow_id, {"s402_id": 7})
        assert result["step_id"] == "s402_summary"
        assert len(hass.config_entries.async_entries(DOMAIN)) == 0
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"next_step_id": "confirm_s402"}
        )
        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert result["options"]["devices"] == []
        assert result["options"]["s402_devices"] == [{"id": 7}]
        assert result["minor_version"] == 1
        assert len(hass.config_entries.async_entries(DOMAIN)) == 1
        scanner.assert_not_awaited()


async def test_native_cancel_during_add_scan_cancels_task_without_entry(hass):
    cancelled = asyncio.Event()

    async def slow_scan(*args):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    with (
        patch(
            "custom_components.coselig_modbus_hub.config_flow.validate_gateway",
            new=AsyncMock(return_value={"host": "gateway.local", "port": 502}),
        ),
        patch("custom_components.coselig_modbus_hub.config_flow.scan", new=slow_scan),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        flow_id = result["flow_id"]
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"host": "gateway.local", "port": 502}
        )
        assert result["step_id"] == "setup_devices"
        await hass.config_entries.flow.async_configure(
            flow_id, {"next_step_id": "search_modbus"}
        )
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"scan_start": 1, "scan_end": 247}
        )
        assert result["type"] == FlowResultType.SHOW_PROGRESS
        await asyncio.sleep(0)
        hass.config_entries.flow.async_abort(flow_id)
        await asyncio.wait_for(cancelled.wait(), 1)
    assert not hass.config_entries.async_entries(DOMAIN)


async def test_duplicate_gateway_aborts_initial_flow(hass, entry):
    with patch(
        "custom_components.coselig_modbus_hub.config_flow.validate_gateway",
        new=AsyncMock(return_value=dict(entry.data)),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], dict(entry.data)
        )
        assert result["type"] == FlowResultType.ABORT
        assert result["reason"] == "already_configured"


async def test_p210_edit_keeps_group_mode_and_other_options(options, entry, hass):
    configured = [
        {"slave": 1, "model": "p404", "group_a": "single", "group_b": "cct"},
        {"slave": 3, "model": "p210", "group_a": "cct"},
    ]
    original = {**entry.options, "devices": configured, "future_option": "keep"}
    hass.config_entries.async_update_entry(entry, options=original)
    await _options_ready(options)
    await _select_modbus(options, 3)
    await options.async_step_output_mode()
    assert (await options.async_step_groups())["data_schema"]({}) == {"group_a": "cct"}
    await options.async_step_groups({"group_a": "cct"})
    assert entry.options == original
    result = await options.async_step_confirm_edit()
    assert result["data"]["devices"] == configured
    assert result["data"]["devices"][0] == configured[0]
    assert result["data"]["future_option"] == "keep"


async def test_user_validation_errors_and_reconfigure(flow, entry):
    assert (await flow.async_step_user())["step_id"] == "user"
    with patch(
        "custom_components.coselig_modbus_hub.config_flow.validate_gateway",
        new=AsyncMock(side_effect=ValueError),
    ):
        assert (await flow.async_step_user({"host": "bad", "port": 502}))["errors"] == {
            "host": "invalid_host"
        }
    with patch(
        "custom_components.coselig_modbus_hub.config_flow.validate_gateway",
        new=AsyncMock(side_effect=GatewayError),
    ):
        assert (await flow.async_step_user({"host": "gateway", "port": 502}))[
            "errors"
        ] == {"base": "cannot_connect"}
    flow.context = {"source": "reconfigure", "entry_id": entry.entry_id}
    with patch(
        "custom_components.coselig_modbus_hub.config_flow.validate_gateway",
        new=AsyncMock(side_effect=ValueError),
    ):
        assert (await flow.async_step_reconfigure({"host": "bad", "port": 502}))[
            "errors"
        ] == {"host": "invalid_host"}
    with patch(
        "custom_components.coselig_modbus_hub.config_flow.validate_gateway",
        new=AsyncMock(side_effect=GatewayError),
    ):
        assert (await flow.async_step_reconfigure({"host": "gateway", "port": 502}))[
            "errors"
        ] == {"base": "cannot_connect"}


def _cover_options(slave=63, *, mode="two_relay", open_relay=1, close_relay=2):
    cover = {
        "id": uuid4().hex,
        "slave": slave,
        "name": "Garage",
        "device_class": "garage",
        "mode": mode,
        "open_relay": open_relay,
        "close_relay": close_relay,
        "pulse_tenths": 5,
        "future_cover_setting": "keep",
    }
    if mode == "three_relay":
        cover["stop_relay"] = 3
    return cover


async def _start_add_cover(options):
    await _open_r410_outputs(options)
    return await options.async_step_add_r410_cover()


async def _open_cover_management(options, slave=63):
    return await _open_r410_outputs(options, slave)


async def _continue_add_cover(options, *, mode="two_relay", mapping=None, pulse=0.5):
    await options.async_step_cover_basic({"name": "車庫鐵捲門", "mode": mode})
    result = await options.async_step_cover_mapping(
        {**(mapping or {"open_relay": "4", "close_relay": "1"}), "pulse_seconds": pulse}
    )
    assert result["step_id"] == "cover_summary"
    return result


async def test_add_two_relay_cover_free_mapping_validation_and_cancel_atomic(
    options, entry, hass
):
    original = {
        **entry.options,
        "devices": [{"slave": 63, "model": "r410"}],
        "future_option": {"keep": True},
    }
    hass.config_entries.async_update_entry(entry, options=original)
    await _options_ready(options)
    page = await _open_r410_outputs(options)
    assert page["menu_options"] == [
        "add_r410_cover",
        "back_to_device_menu",
    ]
    assert (await options.async_step_add_r410_cover())["step_id"] == "cover_basic"
    basic = await options.async_step_cover_basic()
    assert basic["data_schema"]({"name": "x"})["mode"] == "two_relay"
    class_selector = _selector(basic, "device_class")
    assert class_selector.config["domain"] == "cover"
    assert _selector(basic, "mode").config["translation_key"] == "cover_mode"
    assert _choices(basic, "mode") == ["two_relay", "three_relay"]
    assert (await options.async_step_cover_basic({"name": "  ", "mode": "two_relay"}))[
        "errors"
    ] == {"name": "invalid_cover_name"}
    result = await options.async_step_cover_basic(
        {"name": " ", "device_class": "bad", "mode": "bad"}
    )
    assert result["errors"] == {
        "name": "invalid_cover_name",
        "device_class": "invalid_cover_device_class",
        "mode": "invalid_cover_mode",
    }
    assert (
        await options.async_step_cover_basic({"name": "車庫", "mode": "two_relay"})
    )["step_id"] == "cover_mapping"
    pulse = {"pulse_seconds": 0.5}
    assert (await options.async_step_cover_mapping({"open_relay": "bad", **pulse}))[
        "errors"
    ] == {"base": "invalid_cover_relays"}
    assert (
        await options.async_step_cover_mapping(
            {"open_relay": "1", "close_relay": "1", **pulse}
        )
    )["errors"] == {"base": "invalid_cover_relays"}
    for bad in (0, 0.14, "bad", None):
        assert (
            await options.async_step_cover_mapping(
                {"open_relay": "4", "close_relay": "1", "pulse_seconds": bad}
            )
        )["errors"] == {"pulse_seconds": "invalid_cover_pulse"}
    result = await options.async_step_cover_mapping(
        {"open_relay": "4", "close_relay": "1", "pulse_seconds": 0.5}
    )
    assert result["step_id"] == "cover_summary"
    assert "停止：R4 + R1" in result["description_placeholders"]["summary"]
    assert "R2、R3" in result["description_placeholders"]["resource_change"]
    assert (await options.async_step_cancel_cover())["step_id"] == (
        "r410_output_configuration"
    )
    assert entry.options == original

    await _start_add_cover(options)
    await _continue_add_cover(options)
    assert entry.options == original
    result = await options.async_step_confirm_cover()
    assert result["type"] == FlowResultType.CREATE_ENTRY
    saved = result["data"]
    assert saved["future_option"] == {"keep": True}
    assert saved["r410_covers"][0]["mode"] == R410CoverMode.TWO_RELAY
    assert saved["r410_covers"][0]["open_relay"] == 4
    assert saved["r410_covers"][0]["close_relay"] == 1
    assert "stop_relay" not in saved["r410_covers"][0]
    assert saved["r410_covers"][0]["pulse_tenths"] == 5
    assert len(saved["r410_covers"][0]["id"]) == 32


async def test_add_three_relay_cover_custom_pulse(options, entry, hass):
    hass.config_entries.async_update_entry(
        entry,
        options={**entry.options, "devices": [{"slave": 63, "model": "r410"}]},
    )
    await _options_ready(options)
    await _start_add_cover(options)
    await options.async_step_cover_basic(
        {"name": "Store shutter", "device_class": "shutter", "mode": "three_relay"}
    )
    result = await options.async_step_cover_mapping(
        {"open_relay": "3", "stop_relay": "1", "close_relay": "4", "pulse_seconds": 1.0}
    )
    assert result["step_id"] == "cover_summary"
    saved = (await options.async_step_confirm_cover())["data"]["r410_covers"][0]
    assert (saved["open_relay"], saved["stop_relay"], saved["close_relay"]) == (
        3,
        1,
        4,
    )
    assert saved["pulse_tenths"] == 10


async def test_edit_cover_retains_uuid_and_unknown_fields_across_mode_change(
    options, entry, hass
):
    cover = _cover_options()
    original = {
        **entry.options,
        "devices": [{"slave": 63, "model": "r410"}],
        "r410_covers": [cover],
        "future_option": [1, 2],
    }
    hass.config_entries.async_update_entry(entry, options=original)
    await _options_ready(options)
    result = await _open_r410_outputs(options)
    assert "R2" in result["description_placeholders"]["allocations"]
    assert result["menu_options"] == [
        "add_r410_cover",
        "edit_r410_cover",
        "remove_r410_cover",
        "back_to_device_menu",
    ]
    edit = await options.async_step_edit_r410_cover({"id": cover["id"]})
    assert edit["step_id"] == "cover_basic"
    shown = edit["data_schema"]({"name": "x"})
    assert shown["mode"] == "two_relay"
    assert edit["data_schema"].schema
    await options.async_step_cover_basic(
        {"name": "店面鐵捲門", "device_class": "shutter", "mode": "three_relay"}
    )
    summary = await options.async_step_cover_mapping(
        {"open_relay": "3", "stop_relay": "1", "close_relay": "4", "pulse_seconds": 1.2}
    )
    assert "R2" in summary["description_placeholders"]["resource_change"]
    saved = (await options.async_step_confirm_cover())["data"]
    updated = saved["r410_covers"][0]
    assert updated["id"] == cover["id"]
    assert updated["name"] == "店面鐵捲門"
    assert updated["device_class"] == "shutter"
    assert updated["mode"] == "three_relay"
    assert updated["pulse_tenths"] == 12
    assert updated["future_cover_setting"] == "keep"
    assert saved["future_option"] == [1, 2]


async def test_edit_three_relay_cover_to_two_drops_stop_relay(options, entry, hass):
    cover = _cover_options(mode="three_relay")
    original = {
        **entry.options,
        "devices": [{"slave": 63, "model": "r410"}],
        "r410_covers": [cover],
    }
    hass.config_entries.async_update_entry(entry, options=original)
    await _options_ready(options)
    await _open_cover_management(options)
    await options.async_step_edit_r410_cover({"id": cover["id"]})
    await options.async_step_cover_basic(
        {"name": "Garage", "device_class": "garage", "mode": "two_relay"}
    )
    await options.async_step_cover_mapping(
        {"open_relay": "4", "close_relay": "2", "pulse_seconds": 0.5}
    )
    saved = (await options.async_step_confirm_cover())["data"]["r410_covers"][0]
    assert saved["id"] == cover["id"]
    assert saved["mode"] == "two_relay"
    assert "stop_relay" not in saved


async def test_three_relay_allocation_hides_add_when_only_one_relay_free(
    options, entry, hass
):
    hass.config.language = "zh-Hant"
    cover = _cover_options(mode="three_relay", open_relay=1, close_relay=3)
    cover["stop_relay"] = 2
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            "devices": [{"slave": 63, "model": "r410"}],
            "r410_covers": [cover],
        },
    )
    await _options_ready(options)
    result = await _open_r410_outputs(options)
    assert "add_r410_cover" not in result["menu_options"]
    assert "R4：一般繼電器" in result["description_placeholders"]["allocations"]
    result = await options.async_step_add_r410_cover()
    assert "至少需要 2 個未使用的繼電器" in result["description_placeholders"]["reason"]


async def test_remove_cover_requires_confirmation_and_restores_resources(
    options, entry, hass
):
    cover = _cover_options()
    original = {
        **entry.options,
        "devices": [{"slave": 63, "model": "r410"}],
        "r410_covers": [cover],
        "future_option": "preserve",
    }
    hass.config_entries.async_update_entry(entry, options=original)
    await _options_ready(options)
    await _open_cover_management(options)
    assert (await options.async_step_remove_r410_cover())[
        "step_id"
    ] == "remove_r410_cover"
    result = await options.async_step_remove_r410_cover({"id": cover["id"]})
    assert result["step_id"] == "remove_cover_summary"
    assert result["description_placeholders"]["relays"] == "R1、R2"
    assert entry.options == original
    assert (await options.async_step_cancel_remove_cover())[
        "step_id"
    ] == "r410_output_configuration"
    await options.async_step_remove_r410_cover({"id": cover["id"]})
    result = await options.async_step_confirm_remove_cover()
    assert result["data"]["r410_covers"] == []
    assert result["data"]["future_option"] == "preserve"


async def test_remove_one_cover_preserves_other_cover_record(options, entry, hass):
    first = _cover_options()
    second = _cover_options(slave=64, open_relay=3, close_relay=4)
    original = {
        **entry.options,
        "devices": [
            {"slave": 63, "model": "r410"},
            {"slave": 64, "model": "r410"},
        ],
        "r410_covers": [first, second],
    }
    hass.config_entries.async_update_entry(entry, options=original)
    await _options_ready(options)
    await _open_cover_management(options, 63)
    await options.async_step_remove_r410_cover({"id": first["id"]})
    result = await options.async_step_confirm_remove_cover()
    assert result["data"]["r410_covers"] == [second]


async def test_add_second_two_relay_cover_uses_remaining_free_relays(
    options, entry, hass
):
    first = _cover_options()
    original = {
        **entry.options,
        "devices": [{"slave": 63, "model": "r410"}],
        "r410_covers": [first],
    }
    hass.config_entries.async_update_entry(entry, options=original)
    await _options_ready(options)
    await _start_add_cover(options)
    result = await _continue_add_cover(
        options, mapping={"open_relay": "4", "close_relay": "3"}
    )
    assert (
        "一般開關（Switch）：無"
        in result["description_placeholders"]["resource_change"]
    )
    saved = (await options.async_step_confirm_cover())["data"]
    assert len(saved["r410_covers"]) == 2
    assert {item["open_relay"] for item in saved["r410_covers"]} == {1, 4}


async def test_cancel_edit_cover_does_not_persist(options, entry, hass):
    cover = _cover_options()
    original = {
        **entry.options,
        "devices": [{"slave": 63, "model": "r410"}],
        "r410_covers": [cover],
    }
    hass.config_entries.async_update_entry(entry, options=original)
    await _options_ready(options)
    await _open_cover_management(options)
    await options.async_step_edit_r410_cover({"id": cover["id"]})
    await options.async_step_cover_basic(
        {"name": "Changed name", "device_class": "shutter", "mode": "two_relay"}
    )
    assert entry.options == original
    assert (await options.async_step_cancel_cover())["step_id"] == (
        "r410_output_configuration"
    )
    assert entry.options == original


async def test_removing_r410_cascades_cover_only_after_confirmation(
    options, entry, hass
):
    cover = _cover_options()
    original = {
        **entry.options,
        "devices": [
            {"slave": 63, "model": "r410"},
            {"slave": 64, "model": "r410"},
        ],
        "r410_covers": [cover],
        "future_option": {"preserve": True},
    }
    hass.config_entries.async_update_entry(entry, options=original)
    await _options_ready(options)
    await _select_modbus(options, 63)
    summary = await options.async_step_remove_managed_device()
    assert "Garage" in summary["description_placeholders"]["covers"]
    assert entry.options == original
    saved = await options.async_step_confirm_remove()
    assert saved["data"]["devices"] == [{"slave": 64, "model": "r410"}]
    assert saved["data"]["r410_covers"] == []
    assert saved["data"]["future_option"] == {"preserve": True}


async def test_r410_management_has_no_model_change_and_remove_cascades_cover(
    options, entry, hass
):
    cover = _cover_options()
    original = {
        **entry.options,
        "devices": [{"slave": 63, "model": "r410"}],
        "r410_covers": [cover],
        "future_option": "preserve",
    }
    hass.config_entries.async_update_entry(entry, options=original)
    await _options_ready(options)
    menu = await _select_modbus(options, 63)
    assert "output_mode" not in menu["menu_options"]
    summary = await options.async_step_remove_managed_device()
    assert "Garage" in summary["description_placeholders"]["covers"]
    assert entry.options == original
    saved = await options.async_step_confirm_remove()
    assert saved["data"]["devices"] == []
    assert saved["data"]["r410_covers"] == []
    assert saved["data"]["future_option"] == "preserve"


async def test_corrupt_persisted_cover_options_return_controlled_abort(
    options, entry, hass
):
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            "devices": [{"slave": 63, "model": "r410"}],
            "r410_covers": [{"id": "broken"}],
        },
    )
    result = await options.async_step_init()
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "invalid_stored_options"


async def test_empty_management_and_stale_cover_selections_are_controlled(
    options, entry, hass
):
    hass.config.language = "zh-Hant"
    original = {
        **entry.options,
        "devices": [{"slave": 1, "model": "p404"}],
        "r410_covers": [],
    }
    hass.config_entries.async_update_entry(entry, options=original)
    await _options_ready(options)
    await _select_modbus(options, 1)
    management = await options.async_step_r410_output_configuration()
    assert management["step_id"] == "device_menu"
    assert (await options.async_step_edit_r410_cover())["step_id"] == "edit_r410_cover"
    assert (await options.async_step_remove_r410_cover())["step_id"] == (
        "remove_r410_cover"
    )
    assert (await options.async_step_remove_cover_summary())["step_id"] == (
        "device_menu"
    )
    assert (await options.async_step_confirm_remove_cover())["step_id"] == (
        "device_menu"
    )
    assert (await options.async_step_back_to_r410_output_configuration())[
        "step_id"
    ] == ("device_menu")

    cover = _cover_options()
    configured = {
        **original,
        "devices": [
            {"slave": 63, "model": "r410"},
            {"slave": 1, "model": "p404"},
        ],
        "r410_covers": [cover],
    }
    hass.config_entries.async_update_entry(entry, options=configured)
    await _options_ready(options)
    management = await _open_r410_outputs(options, 63)
    assert "R3：一般繼電器" in management["description_placeholders"]["allocations"]
    assert "R4：一般繼電器" in management["description_placeholders"]["allocations"]
    assert management["menu_options"] == [
        "add_r410_cover",
        "edit_r410_cover",
        "remove_r410_cover",
        "back_to_device_menu",
    ]
    assert (await options.async_step_edit_r410_cover())["step_id"] == (
        "edit_r410_cover"
    )
    assert (await options.async_step_edit_r410_cover({"id": "missing"}))["errors"] == {
        "id": "cover_not_found"
    }
    assert (await options.async_step_remove_r410_cover())["step_id"] == (
        "remove_r410_cover"
    )
    assert (await options.async_step_remove_r410_cover({"id": "missing"}))[
        "errors"
    ] == {"id": "cover_not_found"}


async def test_three_relay_mode_requires_three_available_relays(options, entry, hass):
    first = _cover_options(open_relay=1, close_relay=2)
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            "devices": [{"slave": 63, "model": "r410"}],
            "r410_covers": [first],
        },
    )
    await _options_ready(options)
    await _start_add_cover(options)
    result = await options.async_step_cover_basic(
        {"name": "Second cover", "mode": "three_relay"}
    )
    assert result["errors"] == {"base": "insufficient_cover_relays"}


async def test_cover_summary_and_confirmation_revalidate_allocations(
    options, entry, hass
):
    existing = _cover_options()
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            "devices": [{"slave": 63, "model": "r410"}],
            "r410_covers": [existing],
        },
    )
    await _options_ready(options)
    await _start_add_cover(options)
    await options.async_step_cover_basic({"name": "Clash", "mode": "two_relay"})
    options._cover_draft.update(open_relay=1, close_relay=2, pulse_tenths=5)
    result = await options.async_step_cover_summary()
    assert result["errors"] == {"base": "invalid_cover_relays"}

    options._cover_draft = dict(existing)
    options._cover_action = "add"
    result = await options.async_step_confirm_cover()
    assert result["step_id"] == "r410_output_configuration"

    # A concurrently-added Cover may consume the draft's relays before confirmation.
    concurrent = _cover_options(open_relay=3, close_relay=4)
    draft = _cover_options(open_relay=3, close_relay=4)
    options._cover_draft = draft
    options._cover_action = "add"
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            "r410_covers": [existing, concurrent],
        },
    )
    result = await options.async_step_confirm_cover()
    assert result["step_id"] == "cover_mapping"
    assert result["errors"] == {"base": "invalid_cover_relays"}


async def test_edit_missing_cover_and_remove_confirmation_guards(options, entry, hass):
    cover = _cover_options()
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            "devices": [{"slave": 63, "model": "r410"}],
            "r410_covers": [cover],
        },
    )
    await _options_ready(options)
    await _open_r410_outputs(options)
    options._cover_draft = {}
    assert (await options.async_step_confirm_cover())["step_id"] == (
        "r410_output_configuration"
    )
    options._cover_action = "edit"
    options._cover_draft = _cover_options()
    result = await options.async_step_confirm_cover()
    assert result["step_id"] == "r410_output_configuration"

    options._cover_action = "edit"
    options._cover_draft = {**cover, "id": uuid4().hex}
    result = await options.async_step_confirm_cover()
    assert result["step_id"] == "r410_output_configuration"

    second = _cover_options(open_relay=3, close_relay=4)
    hass.config_entries.async_update_entry(
        entry,
        options={**entry.options, "r410_covers": [cover, second]},
    )
    await _options_ready(options)
    await _open_cover_management(options)
    assert (await options.async_step_edit_r410_cover())["step_id"] == (
        "edit_r410_cover"
    )
    result = await options.async_step_edit_r410_cover({"id": cover["id"]})
    assert result["step_id"] == "cover_basic"
    options._cover_action = "edit"
    options._cover_draft = {**cover, "id": uuid4().hex}
    result = await options.async_step_confirm_cover()
    assert result["step_id"] == "r410_output_configuration"
    assert entry.options["r410_covers"] == [cover, second]


@pytest.mark.parametrize("model", [Model.P210, Model.P404])
async def test_model_form_displays_probe_evidence_and_keeps_manual_choice(flow, model):
    flow._found = [62]
    flow._detections = {
        62: ScanResult(
            62,
            DeviceFamily.DIMMER,
            (Model.P404, Model.P210),
            model,
            "FC03 0x082A：實際回覆有效。",
            Confidence.HIGH,
        )
    }
    result = await flow.async_step_scan_result({"devices": ["62"]})
    assert result["description_placeholders"]["recommended"] == model.value.upper()
    assert "FC03 0x082A" in result["description_placeholders"]["model_reason"]
    assert "可信度：高" in result["description_placeholders"]["model_reason"]
    assert result["data_schema"]({})["model"] == model.value
    assert set(_choices(result, "model")) == {"p210", "p404"}


async def test_single_crc_recommends_p210_without_preselecting(flow, gateway):
    gateway.modes[62] = "p210_crc"
    transport = Transport("127.0.0.1", gateway.port)
    try:
        (detection,) = await scan(transport, 62, 62)
    finally:
        await transport.close()
    assert detection.recommended == Model.P210
    assert detection.confidence == Confidence.LOW
    flow._found = [62]
    flow._detections = {62: detection}
    result = await flow.async_step_scan_result({"devices": ["62"]})
    assert "可信度：低" in result["description_placeholders"]["model_reason"]
    assert list(result["data_schema"].schema)[0].default is probatio.UNDEFINED
    for model in (Model.P210, Model.P404):
        assert result["data_schema"]({"model": model.value}) == {"model": model.value}


async def test_same_gateway_cannot_start_two_active_config_flows(hass):
    gateway = {"host": "unique-gateway.local", "port": 1502}
    with patch(
        "custom_components.coselig_modbus_hub.config_flow.validate_gateway",
        new=AsyncMock(return_value=gateway),
    ):
        first = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        second = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        started = await hass.config_entries.flow.async_configure(
            first["flow_id"], gateway
        )
        duplicate = await hass.config_entries.flow.async_configure(
            second["flow_id"], gateway
        )
    assert started["step_id"] == "setup_devices"
    assert duplicate["reason"] == "already_in_progress"
    hass.config_entries.flow.async_abort(first["flow_id"])


@pytest.mark.parametrize("s402", [False, True])
async def test_gateway_created_while_form_open_is_rechecked_on_confirm(
    flow, entry, s402
):
    flow._gateway = dict(entry.data)
    flow._working_devices = [Device(3, Model.P210)]
    flow._s402_pending_id = 7
    from homeassistant.data_entry_flow import AbortFlow

    with pytest.raises(AbortFlow, match="already_configured"):
        if s402:
            await flow.async_step_confirm_s402()
        else:
            await flow.async_step_confirm_add()


@pytest.mark.parametrize("operation", ["add", "edit", "remove"])
async def test_options_confirmation_preserves_unrelated_concurrent_device(
    options, entry, hass, operation
):
    await _options_ready(options)
    current = [*entry.options["devices"], {"slave": 55, "model": "p210"}]
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "devices": current}
    )
    if operation == "add":
        options._working_devices = [Device(56, Model.P210)]
        result = options._persist_add()
    elif operation == "edit":
        options._working_devices = [Device(1, Model.P210)]
        result = options._persist_edit()
    else:
        options._remove_selected = [1]
        result = await options.async_step_confirm_remove()
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert current[-1] in result["data"]["devices"]


@pytest.mark.parametrize("operation", ["add", "edit", "remove", "s402"])
async def test_options_conflicting_concurrent_device_change_aborts(
    options, entry, hass, operation
):
    await _options_ready(options)
    changed = {**entry.options, "devices": [{"slave": 1, "model": "p210"}]}
    hass.config_entries.async_update_entry(entry, options=changed)
    options._working_devices = [Device(1, Model.P404)]
    options._remove_selected = [1]
    options._s402_pending_id = 7
    if operation == "add":
        result = options._persist_add()
    elif operation == "edit":
        result = options._persist_edit()
    elif operation == "remove":
        result = await options.async_step_confirm_remove()
    else:
        result = await options.async_step_confirm_s402()
    assert result["reason"] == "options_changed"
    assert entry.options == changed


@pytest.mark.parametrize(
    "old,new", [(Model.P404, Model.P210), (Model.P210, Model.P404)]
)
async def test_installed_dimmer_model_edit_preserves_group_a(
    options, entry, hass, old, new
):
    hass.config_entries.async_update_entry(
        entry,
        options={**entry.options, "devices": [Device(1, old, GroupMode.CCT).as_dict()]},
    )
    await _options_ready(options)
    await _select_modbus(options, 1)
    form = await options.async_step_edit_model()
    assert form["data_schema"]({})["model"] == old.value
    summary = await options.async_step_edit_model({"model": new.value})
    assert summary["step_id"] == "edit_summary"
    assert entry.options["devices"][0]["model"] == old.value
    confirmed = await options.async_step_confirm_edit()
    assert confirmed["data"]["devices"] == [Device(1, new, GroupMode.CCT).as_dict()]
    options._managed_id = 99
    assert (await options.async_step_edit_model())["step_id"] == "manage_devices"


async def test_model_edit_rejects_r410_route(options, entry, hass):
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "devices": [{"slave": 63, "model": "r410"}]}
    )
    await _options_ready(options)
    await _select_modbus(options, 63)
    assert (await options.async_step_edit_model())["step_id"] == "device_menu"


async def test_remove_r410_rejects_new_cover_added_after_confirmation_opened(
    options, entry, hass
):
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "devices": [{"slave": 63, "model": "r410"}]}
    )
    await _options_ready(options)
    await _select_modbus(options, 63)
    await options.async_step_remove_managed_device()
    cover = _cover_options()
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "r410_covers": [cover]}
    )
    result = await options.async_step_confirm_remove()
    assert result["reason"] == "options_changed"
    assert entry.options["r410_covers"] == [cover]


async def test_add_device_preserves_newer_scan_range(options, entry, hass):
    await _options_ready(options)
    options._options.update(scan_start=50, scan_end=60)
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "scan_start": 70, "scan_end": 80}
    )
    options._working_devices = [Device(55, Model.P210)]
    result = options._persist_add()
    assert (result["data"]["scan_start"], result["data"]["scan_end"]) == (70, 80)
    assert result["data"]["devices"][-1] == Device(55, Model.P210).as_dict()


@pytest.mark.parametrize("operation", ["reload", "unload", "close_transport"])
async def test_borrowed_scan_interrupted_and_retryable(
    options, hass, entry, gateway, operation
):
    hass.config_entries.async_update_entry(
        entry,
        data={"host": "127.0.0.1", "port": gateway.port},
        options={**entry.options, "poll_interval": 0},
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    original_options = dict(entry.options)
    await _options_ready(options)
    hub = entry.runtime_data
    transport = hub.transport
    gateway.block = True
    gateway.arrived.clear()
    assert (await options.async_step_scan_range({"scan_start": 62, "scan_end": 62}))[
        "type"
    ] == FlowResultType.SHOW_PROGRESS
    task = options._scan_task
    await gateway.arrived.wait()
    pending = transport._pending_response
    worker = transport._worker
    reader = transport._reader_task
    gateway.block = False

    try:
        if operation == "reload":
            assert await hass.config_entries.async_reload(entry.entry_id)
        elif operation == "unload":
            assert await hass.config_entries.async_unload(entry.entry_id)
        else:
            await transport.close()
        async with asyncio.timeout(2):
            await asyncio.gather(task, return_exceptions=True)
    finally:
        gateway.release.set()

    result = await options.async_step_scan()
    assert result["step_id"] == "scan_failed"
    reason = (await options.async_step_scan_failed())["description_placeholders"][
        "reason"
    ]
    assert (
        "閘道器連線已關閉"
        if operation == "close_transport"
        else "閘道器已重新載入或停用"
    ) in reason
    assert options._scan_task is None
    assert not options._found and not options._detections
    assert not hub.coordinator.scanning
    assert pending.cancelled() and worker.done() and reader.done()
    assert not transport.connected
    assert (
        transport._worker
        is transport._reader_task
        is transport._pending_response
        is None
    )
    assert entry.options == original_options

    if operation == "close_transport":
        assert await hass.config_entries.async_unload(entry.entry_id)
    assert (await options.async_step_rescan())["step_id"] == "scan_range"
    await options.async_step_scan_range({"scan_start": 62, "scan_end": 62})
    await options._scan_task
    assert (await options.async_step_scan())["step_id"] == "scan_result"
    assert options._found == [62]
    assert options._scan_task is None
    assert entry.options == original_options
    if operation == "reload":
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (asyncio.CancelledError, "搜尋已取消"),
        (RuntimeError, "搜尋失敗"),
    ],
)
async def test_completed_scan_error_is_consumed_and_cleared(flow, error, reason):
    flow._gateway = {"host": "gateway", "port": 502}
    flow._found = [62]
    flow._detections = {62: ScanResult(62)}
    with patch(
        "custom_components.coselig_modbus_hub.config_flow.scan",
        new=AsyncMock(side_effect=error),
    ):
        await flow.async_step_scan()
        task = flow._scan_task
        await asyncio.wait({task})
    assert (await flow.async_step_scan())["step_id"] == "scan_failed"
    assert (
        reason
        in (await flow.async_step_scan_failed())["description_placeholders"]["reason"]
    )
    assert flow._scan_task is None
    assert not flow._found and not flow._detections


async def test_scan_rejects_closed_transport_and_stopped_hub(options, entry, hass):
    await _options_ready(options)
    hub = Hub.create(hass, "gateway", 502, (), 0)
    entry.runtime_data = hub
    await hub.transport.close()
    for reason in ("閘道器連線已關閉", "閘道器已重新載入或停用"):
        await options.async_step_scan()
        await asyncio.wait({options._scan_task})
        assert (await options.async_step_scan())["step_id"] == "scan_failed"
        assert (
            reason
            in (await options.async_step_scan_failed())["description_placeholders"][
                "reason"
            ]
        )
        assert options._scan_task is None
        await hub.stop()


async def test_completed_scan_results_ignored_after_borrowed_hub_stops(
    options, entry, hass
):
    await _options_ready(options)
    hub = Hub.create(hass, "gateway", 502, (), 0)
    entry.runtime_data = hub
    with patch.object(hub, "scan", new=AsyncMock(return_value=[ScanResult(62)])):
        await options.async_step_scan()
        await options._scan_task
    await hub.stop()
    assert (await options.async_step_scan())["step_id"] == "scan_failed"
    assert options._scan_task is None
    assert not options._found


async def test_batch_add_fifty_mixed_devices(flow):
    flow._found = list(range(2, 52))
    flow._detections = {
        slave: ScanResult(
            slave,
            recommended=Model.P404 if slave % 2 else Model.P210,
            confidence=Confidence.HIGH,
        )
        for slave in range(5, 52)
    }
    flow._detections[2] = ScanResult(2, candidates=(Model.R410,))
    flow._detections[3] = ScanResult(
        3, recommended=Model.P404, confidence=Confidence.LOW
    )

    result = await flow.async_step_scan_result(
        {"add_all": True, "devices": [str(slave) for slave in range(2, 52)]}
    )
    assert result["step_id"] == "batch_model"
    assert result["description_placeholders"]["pending"] == "3, 4"
    result = await flow.async_step_batch_model({"devices": [], "model": "p210"})
    assert result["errors"] == {"base": "batch_model_mismatch"}
    result = await flow.async_step_batch_model({"devices": ["3", "4"], "model": "p210"})
    assert result["step_id"] == "add_summary"
    assert result["description_placeholders"]["count"] == "50"
    assert {device.model for device in flow._working_devices} == set(Model)
    assert flow._working_devices[1].group_a == GroupMode.SINGLE
    assert "devices" not in flow._options


async def test_batch_excludes_reserved_address_and_preserves_existing(options):
    options._found = [1, 2, 3]
    options._s402_ids = [1]
    options._existing = {2: Device(2, Model.P210), 4: Device(4, Model.R410)}
    options._detections = {3: ScanResult(3, candidates=(Model.R410,))}
    result = await options.async_step_scan_result({"add_all": True, "devices": ["3"]})
    assert result["step_id"] == "add_summary"
    assert [device.slave for device in options._working_devices] == [3]
    assert set(options._existing) == {2, 4}


async def test_batch_with_only_reserved_slave_has_no_additions(options):
    options._found = [1]
    options._s402_ids = [1]
    assert (await options.async_step_scan_result())["step_id"] == "scan_no_new"
    result = await options.async_step_scan_result({"add_all": True, "devices": []})
    assert result["errors"] == {"devices": "no_devices"}
    assert options._working_devices == []


async def test_scan_result_preselects_all_new_devices_and_describes_each(flow):
    flow._found = [3, 5, 7, 9]
    flow._detections = {
        3: ScanResult(
            3,
            DeviceFamily.DIMMER,
            (Model.P404, Model.P210),
            Model.P404,
            confidence=Confidence.HIGH,
        ),
        5: ScanResult(
            5,
            DeviceFamily.DIMMER,
            (Model.P404, Model.P210),
            Model.P210,
            confidence=Confidence.LOW,
        ),
        7: ScanResult(7, DeviceFamily.RELAY, (Model.R410,)),
        9: ScanResult(9),
    }
    result = await flow.async_step_scan_result()
    assert result["data_schema"]({}) == {
        "devices": ["3", "5", "7", "9"],
        "add_all": False,
    }
    assert [item["label"] for item in _choices(result, "devices")] == [
        "Slave 3 · P404 調光器（高可信度）",
        "Slave 5 · 調光器（需確認 P404／P210）",
        "Slave 7 · R410 繼電器模組",
        "Slave 9 · 需確認型號",
    ]
    flow.hass.config.language = "en"
    result = await flow.async_step_scan_result()
    labels = [item["label"] for item in _choices(result, "devices")]
    assert labels[1] == "Slave 5 · Dimmer (confirm P404 / P210)"
    assert result["data_schema"]({})["add_all"] is False


async def test_quick_add_uses_only_the_checked_devices_and_still_asks_unconfirmed_models(
    flow,
):
    flow._found = [3, 5, 7]
    flow._detections = {
        3: ScanResult(
            3,
            DeviceFamily.DIMMER,
            (Model.P404, Model.P210),
            Model.P404,
            confidence=Confidence.HIGH,
        ),
        5: ScanResult(5, DeviceFamily.DIMMER, (Model.P404, Model.P210)),
        7: ScanResult(7, DeviceFamily.RELAY, (Model.R410,)),
    }
    result = await flow.async_step_scan_result({"add_all": True, "devices": ["5", "7"]})
    assert result["step_id"] == "batch_model"
    assert result["description_placeholders"]["pending"] == "5"
    result = await flow.async_step_batch_model({"devices": ["5"], "model": "p210"})
    assert result["step_id"] == "add_summary"
    assert [device.slave for device in flow._working_devices] == [5, 7]
    assert (await flow.async_step_scan_result({"devices": [], "add_all": True}))[
        "errors"
    ] == {"devices": "no_devices"}


async def test_manage_devices_empty_step_reuses_the_device_list(options, entry, hass):
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "devices": []}
    )
    await _options_ready(options)
    result = await options.async_step_manage_devices_empty()
    assert result["step_id"] == "manage_devices_empty"
    assert result["menu_options"] == ["back_to_options"]


async def test_create_gateway_only_makes_a_zero_device_entry_without_scanning(flow):
    flow._gateway = {"host": "test", "port": 502}
    with patch(
        "custom_components.coselig_modbus_hub.config_flow.scan",
        new=AsyncMock(side_effect=AssertionError("must not scan")),
    ):
        result = await flow.async_step_create_gateway_only()
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["options"]["devices"] == []
    assert "s402_devices" not in result["options"]
    assert result["data"] == {"host": "test", "port": 502}


async def test_zero_device_entry_loads_idle_and_accepts_devices_later(hass, gateway):
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    zero = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        minor_version=1,
        data={"host": "127.0.0.1", "port": gateway.port},
        options={"devices": [], "poll_interval": 0.5},
    )
    zero.add_to_hass(hass)
    assert await hass.config_entries.async_setup(zero.entry_id)
    await hass.async_block_till_done()
    await asyncio.sleep(0.6)
    assert gateway.requests == []
    assert zero.runtime_data.coordinator.devices == ()
    result = await hass.config_entries.options.async_init(zero.entry_id)
    assert result["menu_options"] == ["add_device", "manage_devices", "polling"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "manage_devices"}
    )
    assert result["step_id"] == "manage_devices_empty"
    assert result["menu_options"] == ["back_to_options"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "back_to_options"}
    )
    assert result["step_id"] == "init"
    assert await hass.config_entries.async_unload(zero.entry_id)


async def test_initial_cancel_paths_return_to_device_setup_and_clear_drafts(flow):
    flow._gateway = {"host": "test", "port": 502}
    flow._found = [5]
    flow._selected = [5]
    flow._working_devices = [Device(5, Model.R410)]
    flow._s402_pending_id = 4
    result = await flow.async_step_cancel_edit()
    assert result["step_id"] == "setup_devices"
    assert result["menu_options"][-1] == "create_gateway_only"
    assert (flow._found, flow._selected, flow._working_devices) == ([], [], [])
    assert flow._s402_pending_id is None
    flow._scan_error = "x"
    assert (await flow.async_step_scan_failed())["menu_options"] == [
        "rescan",
        "scan_range",
        "cancel",
    ]
    assert (await flow.async_step_cancel())["step_id"] == "setup_devices"


async def test_user_step_checks_duplicates_before_any_tcp_connection(flow, entry):
    from homeassistant.data_entry_flow import AbortFlow

    with patch(
        "custom_components.coselig_modbus_hub.config_flow.validate_gateway",
        new=AsyncMock(),
    ) as validate:
        with pytest.raises(AbortFlow, match="already_configured"):
            await flow.async_step_user({"host": "GATEWAY.local.", "port": 502})
        validate.assert_not_awaited()
        result = await flow.async_step_user({"host": "bad host", "port": 502})
        assert result["errors"] == {"host": "invalid_host"}
        validate.assert_not_awaited()


async def test_reconfigure_with_unchanged_address_does_not_connect(hass, entry):
    with (
        patch(
            "custom_components.coselig_modbus_hub.config_flow.validate_gateway",
            new=AsyncMock(),
        ) as validate,
        patch.object(hass.config_entries, "async_schedule_reload") as reload,
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "Gateway.local", "port": 502}
        )
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    validate.assert_not_awaited()
    reload.assert_not_called()
    assert entry.data == {"host": "gateway.local", "port": 502}


async def test_cover_allocations_and_summary_are_localised(options, entry, hass):
    cover = _cover_options()
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            "devices": [{"slave": 63, "model": "r410"}],
            "r410_covers": [cover],
        },
    )
    await _options_ready(options)
    hass.config.language = "en"
    page = await _open_r410_outputs(options)
    allocations = page["description_placeholders"]["allocations"]
    assert "Cover settings" in allocations and "Open: R1" in allocations
    assert "R3: General relay" in allocations
    await options.async_step_edit_r410_cover({"id": cover["id"]})
    summary = await options.async_step_cover_mapping(
        {"open_relay": "2", "close_relay": "3", "pulse_seconds": 1.5}
    )
    text = summary["description_placeholders"]
    assert "Mode: Two-relay" in text["summary"]
    assert "Pulse: 1.5 s" in text["summary"]
    assert "Released to general relays: R1" in text["resource_change"]
    assert "General switches afterwards: R1, R4" in text["resource_change"]
    assert (await options.async_step_cover_basic())["data_schema"]({"name": "x"})[
        "mode"
    ] == "two_relay"


async def test_cover_basic_prefills_edit_values_and_keeps_typed_input(
    options, entry, hass
):
    cover = _cover_options()
    cover["device_class"] = "shutter"
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            "devices": [{"slave": 63, "model": "r410"}],
            "r410_covers": [cover],
        },
    )
    await _options_ready(options)
    await _open_r410_outputs(options)
    page = await options.async_step_edit_r410_cover({"id": cover["id"]})
    keys = {key.schema: key for key in page["data_schema"].schema}
    assert keys["name"].default() == cover["name"]
    assert keys["device_class"].description == {"suggested_value": "shutter"}
    assert keys["mode"].default() == cover["mode"]
    failed = await options.async_step_cover_basic(
        {"name": "Typed", "device_class": "bad", "mode": "two_relay"}
    )
    typed = {key.schema: key for key in failed["data_schema"].schema}
    assert typed["name"].default() == "Typed"


def _flatten(value, prefix=""):
    if isinstance(value, dict):
        for key, child in value.items():
            yield from _flatten(child, f"{prefix}{key}.")
    else:
        yield prefix.rstrip(".")


def test_translation_files_have_the_same_keys_and_selectors():
    base = Path("custom_components/coselig_modbus_hub")
    strings = json.loads((base / "strings.json").read_text())
    english = json.loads((base / "translations/en.json").read_text())
    chinese = json.loads((base / "translations/zh-Hant.json").read_text())
    assert english == strings
    assert set(_flatten(chinese)) == set(_flatten(strings))
    for catalogue in (strings, chinese):
        selectors = catalogue["selector"]
        assert set(selectors["model"]["options"]) == {"p404", "p210", "r410"}
        assert set(selectors["group_mode"]["options"]) == {"single", "cct"}
        assert set(selectors["cover_mode"]["options"]) == {"two_relay", "three_relay"}
        assert "options" not in catalogue["options"]["step"].get("cover_mode", {})


def test_options_menu_texts_exist_for_every_menu_and_removed_steps_are_gone():
    base = Path("custom_components/coselig_modbus_hub")
    chinese = json.loads((base / "translations/zh-Hant.json").read_text())
    steps = chinese["options"]["step"]
    assert set(steps["init"]["menu_options"]) == {
        "add_device",
        "manage_devices",
        "polling",
    }
    for gone in (
        "device_management",
        "communication",
        "communication_scan_range",
        "manage_r410_covers",
        "cover_name",
        "cover_class",
        "cover_mode",
        "cover_pulse",
    ):
        assert gone not in steps
    assert set(steps["r410_output_configuration"]["menu_options"]) == {
        "add_r410_cover",
        "edit_r410_cover",
        "remove_r410_cover",
        "back_to_device_menu",
    }
    text = json.dumps(chinese, ensure_ascii=False)
    assert "設備" not in text and "Cover 名稱" not in text
    assert "{default}" in steps["polling"]["description"]
