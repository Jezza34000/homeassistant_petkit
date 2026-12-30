"""Litter record services, event and sensor, with a Home Assistant instance.

Needs pytest-homeassistant-custom-component. The PetKit client is a stand-in;
the models are pypetkitapi's own, built without the cloud's required fields.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from pypetkitapi import (
    Litter,
    LitterRecord,
    Pet,
    PypetkitError,
    command as petkit_command,
)
from pypetkitapi.command import PetCommand
from pypetkitapi.containers import Device, PetDetails
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
)

from custom_components.petkit import (
    SERVICE_UPDATE_LITTER_BOX_USAGE_RECORD_SCHEMA,
    SERVICE_UPDATE_PET_WEIGHT_SCHEMA,
    _async_handle_update_litter_box_usage_record,
    _async_handle_update_pet_weight,
    async_remove_entry,
    async_setup_entry,
)
from custom_components.petkit.const import DOMAIN, LOGGER, RECORD_TRACKERS
from custom_components.petkit.coordinator import PetkitDataUpdateCoordinator
from custom_components.petkit.sensor import SENSOR_MAPPING, PetkitSensor
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    CONF_PASSWORD,
    CONF_USERNAME,
    EVENT_HOMEASSISTANT_STARTED,
)
from homeassistant.core import CoreState, HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

PETKIT = "custom_components.petkit"
BOX_ID = 42
PET_ID = 111
OTHER_PET_ID = 222


def _device(device_type: str, type_id: int, device_id: int = BOX_ID) -> Device:
    return Device(
        createdAt=1,
        deviceId=device_id,
        deviceType=device_type,
        deviceName="Litter box",
        groupId=1,
        type=type_id,
        uniqueId="made-up",
    )


def _litter(device_type="t5", type_id=21, records=None) -> Litter:
    return Litter.model_construct(
        id=BOX_ID,
        name="Litter Box",
        device_nfo=_device(device_type, type_id),
        device_records=records,
    )


def _pet(pet_id: int) -> Pet:
    return Pet.model_construct(
        pet_id=pet_id,
        id=pet_id,
        device_nfo=_device("pet", 0, pet_id),
        pet_details=PetDetails.model_construct(weight=3.0),
    )


def _record(
    timestamp: int, event_type: int = 10, event_id: str | None = None
) -> LitterRecord:
    return LitterRecord(
        eventId=event_id,
        timestamp=timestamp,
        eventType=event_type,
        petId=PET_ID,
        aesKey="SECRET-aes-key",
        userId="SECRET-user",
        mediaApi="https://example.invalid/SECRET-media",
        content={"timeIn": timestamp - 60, "timeOut": timestamp},
    )


@pytest.fixture
def runtime(hass: HomeAssistant):
    """A config entry whose runtime data holds a stand-in client."""
    client = SimpleNamespace(
        petkit_entities={
            BOX_ID: _litter(),
            PET_ID: _pet(PET_ID),
            OTHER_PET_ID: _pet(OTHER_PET_ID),
        },
        send_api_request=AsyncMock(return_value=True),
    )
    coordinator = SimpleNamespace(async_request_refresh=AsyncMock())
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(client=client, coordinator=coordinator)
    return entry.runtime_data


def _call(hass, schema, service, data) -> ServiceCall:
    return ServiceCall(hass, DOMAIN, service, schema(data))


async def _update_record(hass, data):
    await _async_handle_update_litter_box_usage_record(
        hass,
        _call(
            hass, SERVICE_UPDATE_LITTER_BOX_USAGE_RECORD_SCHEMA, "update_record", data
        ),
    )


async def test_update_record_sends_box_type_and_old_pet(hass, runtime):
    """The setting holds the box's type id and the old pet."""
    await _update_record(
        hass,
        {
            "device_id": str(BOX_ID),
            "new_pet_id": OTHER_PET_ID,
            "old_pet_id": str(PET_ID),
            "time_out": 1_700_000_000,
        },
    )
    runtime.client.send_api_request.assert_awaited_once_with(
        OTHER_PET_ID,
        PetCommand.UPDATE_USAGE_RECORD,
        {
            "device_id": BOX_ID,
            "time_out": 1_700_000_000,
            "type": 21,
            "old_pet_id": PET_ID,
        },
    )
    runtime.coordinator.async_request_refresh.assert_awaited_once()


async def test_update_record_without_old_pet_leaves_it_to_the_library(hass, runtime):
    """No old pet: the library fills in -3."""
    await _update_record(
        hass, {"device_id": BOX_ID, "new_pet_id": PET_ID, "time_out": 5}
    )
    setting = runtime.client.send_api_request.await_args.args[2]
    assert "old_pet_id" not in setting


async def test_update_record_body_matches_the_app(hass, runtime):
    """The library builds the body the PetKit app sends."""
    await _update_record(
        hass, {"device_id": BOX_ID, "new_pet_id": PET_ID, "time_out": 5}
    )
    setting = runtime.client.send_api_request.await_args.args[2]
    params = petkit_command.ACTIONS_MAP[PetCommand.UPDATE_USAGE_RECORD].params(
        _pet(PET_ID), setting
    )
    assert params == {
        "petId": PET_ID,
        "batch": 0,
        "type": 21,
        "oldPetId": -3,
        "deviceId": BOX_ID,
        "timeOut": 5,
    }


@pytest.mark.parametrize("old_pet_id", [0, -1, "-3", None])
async def test_update_record_no_pet_values_are_left_out(hass, runtime, old_pet_id):
    """0 or a negative old pet id means no pet: left to the library (-3)."""
    await _update_record(
        hass,
        {
            "device_id": BOX_ID,
            "new_pet_id": PET_ID,
            "time_out": 5,
            "old_pet_id": old_pet_id,
        },
    )
    setting = runtime.client.send_api_request.await_args.args[2]
    assert "old_pet_id" not in setting


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"device_id": 999, "new_pet_id": PET_ID}, "device 999 not found"),
        ({"device_id": PET_ID, "new_pet_id": PET_ID}, "is not a litter box"),
        ({"device_id": BOX_ID, "new_pet_id": 999}, "Pet 999 not found"),
        ({"device_id": BOX_ID, "new_pet_id": BOX_ID}, "Pet 42 not found"),
    ],
)
async def test_update_record_rejects_unknown_ids(hass, runtime, data, message):
    """Unknown boxes and pets are refused before anything is sent."""
    data["time_out"] = 5
    with pytest.raises(ServiceValidationError, match=message):
        await _update_record(hass, data)
    runtime.client.send_api_request.assert_not_awaited()


async def test_update_record_box_on_two_accounts(hass, runtime):
    """The account that also has the pet sends the request."""
    other = SimpleNamespace(
        client=SimpleNamespace(
            petkit_entities={BOX_ID: _litter(), 333: _pet(333)},
            send_api_request=AsyncMock(return_value=True),
        ),
        coordinator=SimpleNamespace(async_request_refresh=AsyncMock()),
    )
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    entry.runtime_data = other
    await _update_record(hass, {"device_id": BOX_ID, "new_pet_id": 333, "time_out": 5})
    other.client.send_api_request.assert_awaited_once()
    runtime.client.send_api_request.assert_not_awaited()


async def test_update_record_needs_a_type_id(hass, runtime):
    """A box whose type id PetKit didn't give (0) is refused."""
    runtime.client.petkit_entities[BOX_ID] = _litter(type_id=0)
    with pytest.raises(ServiceValidationError, match="type id"):
        await _update_record(
            hass, {"device_id": BOX_ID, "new_pet_id": PET_ID, "time_out": 5}
        )
    runtime.client.send_api_request.assert_not_awaited()


async def test_update_record_cloud_error(hass, runtime):
    """A library error becomes a HomeAssistantError and skips the refresh."""
    runtime.client.send_api_request.side_effect = PypetkitError("code 3")
    with pytest.raises(HomeAssistantError, match="code 3"):
        await _update_record(
            hass, {"device_id": BOX_ID, "new_pet_id": PET_ID, "time_out": 5}
        )
    runtime.coordinator.async_request_refresh.assert_not_awaited()


async def test_update_record_not_sent(hass, runtime):
    """A request the library declined is reported."""
    runtime.client.send_api_request.return_value = False
    with pytest.raises(HomeAssistantError):
        await _update_record(
            hass, {"device_id": BOX_ID, "new_pet_id": PET_ID, "time_out": 5}
        )


async def _update_weight(hass, data):
    await _async_handle_update_pet_weight(
        hass, _call(hass, SERVICE_UPDATE_PET_WEIGHT_SCHEMA, "update_weight", data)
    )


@pytest.mark.parametrize(
    ("weight", "unit", "expected_kg"),
    [
        (4.25, None, 4.2),
        ("4.26", "kg", 4.3),
        (4250, "g", 4.2),
        (9.5, "lbs", 4.3),
        (11, "lbs", 5.0),
    ],
)
async def test_update_weight_sends_kilograms(hass, runtime, weight, unit, expected_kg):
    """Every unit is sent as kilograms rounded to 0.1."""
    data = {"pet_id": PET_ID, "weight": weight}
    if unit:
        data["unit"] = unit
    await _update_weight(hass, data)
    runtime.client.send_api_request.assert_awaited_once_with(
        PET_ID, PetCommand.PET_UPDATE_SETTING, {"weight": expected_kg}
    )
    # The library keeps the old profile, so the entities would too
    pet = runtime.client.petkit_entities[PET_ID]
    assert pet.pet_details.weight == expected_kg
    runtime.coordinator.async_request_refresh.assert_awaited_once()


@pytest.mark.parametrize(
    "data",
    [
        {"pet_id": PET_ID, "weight": 0.94},
        {"pet_id": PET_ID, "weight": 100.1},
        {"pet_id": 999, "weight": 4},
        {"pet_id": BOX_ID, "weight": 4},
    ],
)
async def test_update_weight_rejects(hass, runtime, data):
    """Weights out of range and unknown pets are refused."""
    with pytest.raises(ServiceValidationError):
        await _update_weight(hass, data)
    runtime.client.send_api_request.assert_not_awaited()


async def test_update_weight_cloud_error(hass, runtime):
    """A library error becomes a HomeAssistantError."""
    runtime.client.send_api_request.side_effect = PypetkitError("refused")
    with pytest.raises(HomeAssistantError, match="refused"):
        await _update_weight(hass, {"pet_id": PET_ID, "weight": 4})


async def test_update_weight_not_sent(hass, runtime):
    """A request the library declined is reported, and nothing changes."""
    runtime.client.send_api_request.return_value = False
    with pytest.raises(HomeAssistantError):
        await _update_weight(hass, {"pet_id": PET_ID, "weight": 4})
    pet = runtime.client.petkit_entities[PET_ID]
    assert pet.pet_details.weight == 3.0


def _coordinator(hass: HomeAssistant, entities: dict):
    """A real data coordinator over a stand-in client."""
    client = SimpleNamespace(
        petkit_entities=entities, get_devices_data=AsyncMock(return_value=None)
    )
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(client=client)
    return PetkitDataUpdateCoordinator(
        hass, LOGGER, "petkit", timedelta(seconds=60), entry
    )


async def test_record_events(hass: HomeAssistant):
    """Each refresh fires the records not seen before, once, oldest first."""
    events = async_capture_events(hass, "petkit_record_added")
    entities = {PET_ID: _pet(PET_ID), BOX_ID: _litter(records=None)}
    coordinator = _coordinator(hass, entities)
    start = coordinator._started  # noqa: SLF001

    async def refresh(records):
        entities[BOX_ID] = _litter(records=records)
        await coordinator._async_update_data()  # noqa: SLF001
        await hass.async_block_till_done()

    await refresh(None)
    await refresh([_record(start - 200), _record(start - 100)])
    assert events == []
    later = [_record(start + 20), _record(start - 100), _record(start + 10)]
    await refresh(later)
    await refresh(later)
    assert [e.data["record_timestamp"] for e in events] == [start + 10, start + 20]
    assert events[0].data["duration"] == 60
    # As Home Assistant names the device, not the library's lowercase copy
    assert events[0].data["device_name"] == "Litter Box"
    assert "SECRET" not in repr(events[0].data)


async def test_record_events_after_reload(hass: HomeAssistant):
    """A reload neither repeats a reported record nor loses one."""
    events = async_capture_events(hass, "petkit_record_added")
    entities = {BOX_ID: _litter(records=[])}
    first = _coordinator(hass, entities)
    start = first._started  # noqa: SLF001
    await first._async_update_data()  # noqa: SLF001
    # The box's clock runs ahead, so this is stamped after the reload
    entities[BOX_ID] = _litter(records=[_record(start + 30)])
    await first._async_update_data()  # noqa: SLF001
    # Listed only after the reload, stamped before it
    entities[BOX_ID] = _litter(records=[_record(start - 60), _record(start + 30)])
    reloaded = PetkitDataUpdateCoordinator(
        hass, LOGGER, "petkit", timedelta(seconds=60), first.config_entry
    )
    await reloaded._async_update_data()  # noqa: SLF001
    assert [e.data["record_timestamp"] for e in events] == [start + 30, start - 60]
    # Removing the entry forgets them
    assert first.config_entry.entry_id in hass.data[RECORD_TRACKERS]
    await async_remove_entry(hass, first.config_entry)
    assert first.config_entry.entry_id not in hass.data[RECORD_TRACKERS]


async def test_record_events_per_entry(hass: HomeAssistant):
    """What one config entry has seen doesn't silence another."""
    events = async_capture_events(hass, "petkit_record_added")
    for _ in range(2):
        entities = {BOX_ID: _litter(records=[])}
        coordinator = _coordinator(hass, entities)
        start = coordinator._started  # noqa: SLF001
        await coordinator._async_update_data()  # noqa: SLF001
        entities[BOX_ID] = _litter(records=[_record(start + 5, event_id="same")])
        await coordinator._async_update_data()  # noqa: SLF001
    assert len(events) == 2


async def test_record_events_wait_for_automations(hass: HomeAssistant):
    """A record found while Home Assistant starts fires once it has started."""
    events = async_capture_events(hass, "petkit_record_added")
    hass.set_state(CoreState.not_running)
    entities = {BOX_ID: _litter(records=[])}
    coordinator = _coordinator(hass, entities)
    start = coordinator._started  # noqa: SLF001
    await coordinator._async_update_data()  # noqa: SLF001
    entities[BOX_ID] = _litter(records=[_record(start + 5)])
    await coordinator._async_update_data()  # noqa: SLF001
    await coordinator._async_update_data()  # noqa: SLF001
    assert events == []
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    assert len(events) == 1


async def test_services_through_setup(hass: HomeAssistant):
    """The real setup registers both services, each with its own handler."""
    client = SimpleNamespace(
        petkit_entities={BOX_ID: _litter(), PET_ID: _pet(PET_ID)},
        get_devices_data=AsyncMock(return_value=None),
        send_api_request=AsyncMock(return_value=True),
    )
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_USERNAME: "someone", CONF_PASSWORD: "made-up"}
    )
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    hass.http = MagicMock()
    background = SimpleNamespace(async_start=AsyncMock())
    with (
        patch(f"{PETKIT}.PetKitClient", return_value=client),
        patch(f"{PETKIT}.async_get_loaded_integration"),
        patch(f"{PETKIT}.PetkitIotMqttListener", return_value=background),
        patch(f"{PETKIT}.PetkitNotificationManager", return_value=background),
        patch.object(hass.config_entries, "async_forward_entry_setups"),
    ):
        assert await async_setup_entry(hass, entry)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    await hass.services.async_call(
        DOMAIN,
        "update_litter_box_usage_record",
        {"device_id": BOX_ID, "new_pet_id": PET_ID, "time_out": 5},
        blocking=True,
    )
    await hass.services.async_call(
        DOMAIN,
        "update_pet_weight",
        {"pet_id": PET_ID, "weight": 4200, "unit": "g"},
        blocking=True,
    )
    assert [c.args[1:] for c in client.send_api_request.await_args_list] == [
        (
            PetCommand.UPDATE_USAGE_RECORD,
            {"device_id": BOX_ID, "time_out": 5, "type": 21},
        ),
        (PetCommand.PET_UPDATE_SETTING, {"weight": 4.2}),
    ]
    await entry.runtime_data.coordinator.async_shutdown()


async def test_record_event_error_does_not_fail_refresh(hass: HomeAssistant):
    """A failure while firing events is logged; the refresh still returns data."""
    entities = {BOX_ID: _litter(records=[_record(5)])}
    coordinator = _coordinator(hass, entities)
    with patch(
        "custom_components.petkit.coordinator.RecordTracker.new_records",
        side_effect=RuntimeError("boom"),
    ):
        data = await coordinator._async_update_data()  # noqa: SLF001
    assert data is entities


def _history_desc():
    return next(d for d in SENSOR_MAPPING[Litter] if d.key == "Device records history")


@pytest.mark.parametrize(
    ("device_type", "supported"),
    [("t3", True), ("t4", True), ("t5", False), ("t6", False), ("t7", False)],
)
def test_history_sensor_only_on_boxes_without_camera(device_type, supported):
    """The sensor is made for the T3 and T4 only."""
    litter = _litter(device_type=device_type, records=[_record(100)])
    assert _history_desc().is_supported(litter) is supported


def test_history_sensor_value_and_attributes():
    """State is the newest visit; attributes are safe and newest first."""
    desc = _history_desc()
    litter = _litter(
        device_type="t4",
        type_id=15,
        records=[_record(100), _record(200), _record(300, event_type=5)],
    )
    # The newest record is a cleaning; the state is the newest visit.
    assert desc.value(litter).timestamp() == 200
    assert desc.restore_state
    attributes = desc.attributes(litter)
    assert [r["timestamp"] for r in attributes["records"]] == [300, 200, 100]
    assert "records" in PetkitSensor._unrecorded_attributes  # noqa: SLF001
    assert "SECRET" not in repr(attributes)
