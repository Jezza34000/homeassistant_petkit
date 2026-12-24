"""A visit given to another pet leaves the first pet's sensors.

Uses the real PetKit client over a stand-in cloud, because the library is what
fills in the pets' last visits. Needs pytest-homeassistant-custom-component.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from pypetkitapi import Litter, LitterRecord, Pet, PetKitClient
from pypetkitapi.containers import Device
from pypetkitapi.litter_container import PetOutGraph
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.petkit import (
    SERVICE_UPDATE_LITTER_BOX_USAGE_RECORD_SCHEMA,
    _async_handle_update_litter_box_usage_record,
)
from custom_components.petkit.const import DOMAIN, LOGGER
from custom_components.petkit.coordinator import PetkitDataUpdateCoordinator
from homeassistant.core import HomeAssistant, ServiceCall

BOX_ID = 42
FIRST = 111
OTHER = 222
CAMERA = "t5"
NO_CAMERA = "t4"
BOTH = pytest.mark.parametrize("device_type", [NO_CAMERA, CAMERA])


class Home:
    """One litter box and two pets, on a cloud whose visits can be changed."""

    def __init__(self, hass: HomeAssistant, device_type: str) -> None:
        """Set up the client and a data coordinator."""
        self.hass = hass
        self.device_type = device_type
        self.boxes = [BOX_ID]
        self.visits: list[dict] = []
        self.silent: int | None = None  # A box whose lists can't be fetched
        self.dropped = 0  # Visits before this left a camera box's records
        self.client = PetKitClient("u", "p", "US", "UTC", SimpleNamespace())
        self.client.account_data = [SimpleNamespace(device_list=[])]
        self.client.get_session_id = AsyncMock(return_value={})
        self.client.req.request = AsyncMock(side_effect=self._change)
        for pet_id in (FIRST, OTHER):
            self.client.petkit_entities[pet_id] = Pet(
                avatar="",
                createdAt=1,
                petId=pet_id,
                petName=f"Pet {pet_id}",
                device_nfo=self._device("pet", pet_id),
            )
        self.client._collect_devices = self._fetch  # noqa: SLF001
        entry = MockConfigEntry(domain=DOMAIN)
        entry.add_to_hass(hass)
        self.coordinator = PetkitDataUpdateCoordinator(
            hass, LOGGER, "petkit", timedelta(seconds=60), entry
        )
        entry.runtime_data = SimpleNamespace(
            client=self.client, coordinator=self.coordinator
        )

    @staticmethod
    def _device(device_type: str, device_id: int) -> Device:
        return Device(
            createdAt=1,
            deviceId=device_id,
            deviceType=device_type,
            deviceName="litter box",
            groupId=1,
            type=21,
            uniqueId="made-up",
        )

    async def _change(self, *_, data, **__):
        self.give(data["timeOut"], data["petId"])
        return "success"

    def _fetch(self) -> list:
        """Load the boxes and their lists, without the library's own requests."""
        for box_id in self.boxes:
            self._fetch_box(box_id, [v for v in self.visits if v["box"] == box_id])
        return []

    def _fetch_box(self, box_id: int, listed: list[dict]) -> None:
        visits = [
            {
                "eventId": f"event-{v['time']}",
                "petId": v["pet"],
                "content": {
                    "timeIn": v["time"] - v["duration"],
                    "timeOut": v["time"],
                    "petWeight": v["weight"],
                    "petVoice": v["voice"],
                },
                "subContent": [{"content": v["health"]}] if v["health"] else None,
            }
            for v in listed
        ]
        records = [
            LitterRecord(timestamp=v["content"]["timeOut"], eventType=10, **v)
            for v in visits
            if v["content"]["timeOut"] >= self.dropped
        ]
        graph = [
            PetOutGraph(
                time=v["content"]["timeOut"],
                toiletTime=v["content"]["timeOut"] - v["content"]["timeIn"],
                **{k: v[k] for k in ("eventId", "petId", "content")},
            )
            for v in visits
        ]
        self.client.petkit_entities[box_id] = Litter.model_construct(
            id=box_id,
            name="Litter Box",
            settings=None,
            device_nfo=self._device(self.device_type, box_id),
            device_records=None if box_id == self.silent else records,
            device_pet_graph_out=graph if self.device_type == CAMERA else None,
        )

    def visit(
        self,
        time: int,
        pet: int,
        weight: int,
        duration: int,
        *,
        box: int = BOX_ID,
        voice: int = 0,
        health: dict | None = None,
    ) -> None:
        """Add a visit to today's list."""
        self.visits.append(
            {
                "time": time,
                "pet": pet,
                "weight": weight,
                "duration": duration,
                "box": box,
                "voice": voice,
                "health": health,
            }
        )

    def give(self, time: int, pet: int) -> None:
        """Give a visit to another pet, as the PetKit app does."""
        for visit in self.visits:
            if visit["time"] == time:
                visit["pet"] = pet

    async def refresh(self) -> None:
        """Fetch once."""
        await self.coordinator.async_refresh()
        assert self.coordinator.last_update_success

    def shown(self, pet_id: int) -> tuple:
        """Return the pet's last visit, weight and duration."""
        pet = self.client.petkit_entities[pet_id]
        return (
            pet.last_litter_usage,
            pet.last_measured_weight,
            pet.last_duration_usage,
        )


@BOTH
async def test_service_gives_a_visit_away(hass: HomeAssistant, device_type):
    """The first pet goes back to its visit before, the other pet gets this one."""
    home = Home(hass, device_type)
    home.visit(1000, FIRST, 4000, 50)
    home.visit(2000, FIRST, 6100, 70)
    await home.refresh()
    assert home.shown(FIRST) == (2000, 6100, 70)

    await _async_handle_update_litter_box_usage_record(
        hass,
        ServiceCall(
            hass,
            DOMAIN,
            "update_litter_box_usage_record",
            SERVICE_UPDATE_LITTER_BOX_USAGE_RECORD_SCHEMA(
                {
                    "device_id": BOX_ID,
                    "time_out": 2000,
                    "new_pet_id": OTHER,
                    "old_pet_id": FIRST,
                }
            ),
        ),
    )
    await home.refresh()
    assert home.shown(FIRST) == (1000, 4000, 50)
    assert home.shown(OTHER) == (2000, 6100, 70)
    await home.coordinator.async_shutdown()


@BOTH
async def test_visit_before_is_no_longer_listed(hass: HomeAssistant, device_type):
    """Yesterday's visit comes back, also after two wrong ones today."""
    home = Home(hass, device_type)
    home.visit(1000, FIRST, 4000, 50)
    await home.refresh()
    home.visits = []
    for time in (2000, 3000):
        home.visit(time, FIRST, 6100, 70)
        await home.refresh()
    # In the app, so without the service
    home.give(2000, OTHER)
    await home.refresh()
    assert home.shown(FIRST) == (3000, 6100, 70)
    home.give(3000, OTHER)
    await home.refresh()
    assert home.shown(FIRST) == (1000, 4000, 50)
    assert home.shown(OTHER) == (3000, 6100, 70)
    # And it stays that way
    await home.refresh()
    assert home.shown(FIRST) == (1000, 4000, 50)
    await home.coordinator.async_shutdown()


@BOTH
async def test_no_visit_before(hass: HomeAssistant, device_type):
    """Without an earlier visit the pet is as after a restart."""
    home = Home(hass, device_type)
    home.visit(2000, FIRST, 6100, 70)
    await home.refresh()
    home.give(2000, OTHER)
    for _ in range(2):
        await home.refresh()
        assert home.shown(FIRST) == (0, 0, 0)
    home.visit(3000, FIRST, 4000, 50)
    await home.refresh()
    assert home.shown(FIRST) == (3000, 4000, 50)
    await home.coordinator.async_shutdown()


@BOTH
async def test_older_visit_given_away(hass: HomeAssistant, device_type):
    """It is not shown later, when it is no longer listed."""
    home = Home(hass, device_type)
    for time, weight in ((1000, 4000), (2000, 6100), (3000, 6200)):
        home.visit(time, FIRST, weight, 50)
        await home.refresh()
    home.give(2000, OTHER)
    await home.refresh()
    assert home.shown(FIRST) == (3000, 6200, 50)
    home.visits = [v for v in home.visits if v["time"] == 3000]
    home.give(3000, OTHER)
    await home.refresh()
    assert home.shown(FIRST) == (1000, 4000, 50)
    await home.coordinator.async_shutdown()


@BOTH
async def test_given_away_while_a_new_visit_arrives(hass: HomeAssistant, device_type):
    """One update can hold both."""
    home = Home(hass, device_type)
    home.visit(1000, FIRST, 4000, 50)
    await home.refresh()
    home.visit(2000, FIRST, 6100, 70)
    await home.refresh()
    home.give(2000, OTHER)
    home.visit(3000, FIRST, 4100, 60)
    await home.refresh()
    assert home.shown(FIRST) == (3000, 4100, 60)
    home.visits = home.visits[-1:]
    home.give(3000, OTHER)
    await home.refresh()
    assert home.shown(FIRST) == (1000, 4000, 50)
    await home.coordinator.async_shutdown()


@BOTH
async def test_unlisted_visit_stays(hass: HomeAssistant, device_type):
    """An empty list, as after midnight, or none at all changes nothing."""
    home = Home(hass, device_type)
    home.visit(1000, FIRST, 4000, 50)
    await home.refresh()
    home.visits = []
    await home.refresh()
    assert home.shown(FIRST) == (1000, 4000, 50)
    home.visit(1500, OTHER, 6100, 70)
    await home.refresh()
    assert home.shown(FIRST) == (1000, 4000, 50)
    await home.coordinator.async_shutdown()


@BOTH
async def test_given_away_and_back(hass: HomeAssistant, device_type):
    """A visit can come back to the first pet, and to no pet at all."""
    home = Home(hass, device_type)
    home.visit(1000, FIRST, 4000, 50)
    home.visit(2000, FIRST, 6100, 70)
    await home.refresh()
    for pet, first, other in (
        (OTHER, 1000, 2000),
        (FIRST, 2000, 0),
        (0, 1000, 0),
    ):
        home.give(2000, pet)
        await home.refresh()
        assert (home.shown(FIRST)[0], home.shown(OTHER)[0]) == (first, other)
    await home.coordinator.async_shutdown()


async def test_two_pets_corrected_at_once(hass: HomeAssistant):
    """Both pets change when their visits are swapped in one update."""
    home = Home(hass, CAMERA)
    home.visit(1000, FIRST, 4000, 50)
    home.visit(1100, OTHER, 6000, 60)
    home.visit(2000, FIRST, 6100, 70)
    home.visit(3000, OTHER, 4100, 80)
    await home.refresh()
    home.give(2000, OTHER)
    home.give(3000, FIRST)
    await home.refresh()
    assert home.shown(FIRST) == (3000, 4100, 80)
    assert home.shown(OTHER) == (2000, 6100, 70)
    await home.coordinator.async_shutdown()


async def test_same_second_in_two_boxes(hass: HomeAssistant):
    """A visit the pet still has isn't taken for another pet's in that second."""
    home = Home(hass, NO_CAMERA)
    home.boxes = [BOX_ID, 43]
    home.visit(1000, FIRST, 4000, 50)
    home.visit(1000, OTHER, 6100, 70, box=43)
    await home.refresh()
    assert home.shown(FIRST) == (1000, 4000, 50)
    assert home.shown(OTHER) == (1000, 6100, 70)
    await home.coordinator.async_shutdown()


async def test_visit_comes_from_another_box(hass: HomeAssistant):
    """The visit before is found on every box."""
    home = Home(hass, NO_CAMERA)
    home.boxes = [BOX_ID, 43]
    home.visit(1000, FIRST, 4000, 50, box=43)
    home.visit(2000, FIRST, 6100, 70)
    await home.refresh()
    home.give(2000, OTHER)
    await home.refresh()
    assert home.shown(FIRST) == (1000, 4000, 50)
    await home.coordinator.async_shutdown()


async def test_older_visit_given_away_while_a_box_is_silent(hass: HomeAssistant):
    """The pet's newest visit stays when its box's list wasn't fetched."""
    home = Home(hass, NO_CAMERA)
    home.boxes = [BOX_ID, 43]
    home.visit(1000, FIRST, 4000, 50)
    home.visit(2000, FIRST, 6100, 70)
    await home.refresh()
    home.visit(3000, FIRST, 4100, 60, box=43)
    await home.refresh()
    home.give(2000, OTHER)
    home.silent = 43
    await home.refresh()
    assert home.shown(FIRST) == (3000, 4100, 60)
    await home.coordinator.async_shutdown()


async def test_visit_that_left_the_records(hass: HomeAssistant):
    """Camera models list about 15 records, but every visit in the graph."""
    home = Home(hass, CAMERA)
    home.visit(1000, FIRST, 4000, 50)
    home.visit(2000, FIRST, 6100, 70)
    home.dropped = 2001
    await home.refresh()
    home.give(2000, OTHER)
    await home.refresh()
    assert home.shown(FIRST) == (1000, 4000, 50)
    await home.coordinator.async_shutdown()


async def test_health_values_go_back_too(hass: HomeAssistant):
    """Camera models read yowling and more from the last visit's record."""
    home = Home(hass, CAMERA)
    home.visit(1000, FIRST, 4000, 50, voice=0)
    await home.refresh()
    home.visits = []
    home.visit(2000, FIRST, 6100, 70, voice=1)
    await home.refresh()
    pet = home.client.petkit_entities[FIRST]
    assert (pet.last_event_id, pet.yowling_detected) == ("event-2000", 1)
    home.give(2000, OTHER)
    await home.refresh()
    assert (pet.last_event_id, pet.yowling_detected) == ("event-1000", 0)
    await home.coordinator.async_shutdown()


async def test_health_results_that_come_later(hass: HomeAssistant):
    """Values that reach a visit after it was first seen are kept with it."""
    home = Home(hass, CAMERA)
    home.visit(1000, FIRST, 4000, 50)
    await home.refresh()
    home.visits[0]["voice"] = 1
    await home.refresh()
    home.visits = []
    home.visit(2000, FIRST, 6100, 70)
    await home.refresh()
    home.give(2000, OTHER)
    await home.refresh()
    pet = home.client.petkit_entities[FIRST]
    assert (pet.last_event_id, pet.yowling_detected) == ("event-1000", 1)
    await home.coordinator.async_shutdown()


async def test_own_health_values_stay(hass: HomeAssistant):
    """An older visit given away takes nothing from the pet's later ones."""
    home = Home(hass, CAMERA)
    home.visit(1000, FIRST, 6100, 50, health={"urineBolus": 1})
    await home.refresh()
    results = {"detectionInfo": [{"ph": 6.5}], "urineBolus": 1, "hardStools": 1}
    home.visit(2000, FIRST, 4000, 70, voice=1, health=results)
    await home.refresh()
    home.dropped = 2001
    home.give(1000, OTHER)
    await home.refresh()
    pet = home.client.petkit_entities[FIRST]
    assert home.shown(FIRST) == (2000, 4000, 70)
    assert (pet.measured_ph, pet.yowling_detected) == (6.5, 1)
    assert (pet.last_urination, pet.last_defecation) == (2000, 2000)
    await home.coordinator.async_shutdown()


async def test_error_does_not_fail_the_refresh(hass: HomeAssistant, caplog):
    """The rest of the data still arrives."""
    home = Home(hass, NO_CAMERA)
    home.visit(1000, FIRST, 4000, 50)
    home.coordinator._pet_visits = None  # noqa: SLF001
    await home.refresh()
    assert "Could not check the pets' last PetKit visits" in caplog.text
    assert home.shown(FIRST) == (1000, 4000, 50)
    await home.coordinator.async_shutdown()
