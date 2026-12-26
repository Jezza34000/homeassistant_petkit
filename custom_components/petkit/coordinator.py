"""DataUpdateCoordinator for Petkit Smart Devices."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
import shutil
from typing import Any

import aiofiles
import aiofiles.os
from pypetkitapi import (
    DownloadDecryptMedia,
    Feeder,
    Litter,
    MediaFile,
    MediaType,
    Pet,
    PetkitAuthenticationUnregisteredEmailError,
    PetkitRegionalServerNotFoundError,
    PetkitSessionError,
    PetkitSessionExpiredError,
    Purifier,
    PypetkitError,
    RecordType,
    WaterFountain,
)

from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    BT_SECTION,
    CONF_BLE_RELAY_ENABLED,
    CONF_DELETE_AFTER,
    CONF_MEDIA_DL_IMAGE,
    CONF_MEDIA_DL_VIDEO,
    CONF_MEDIA_EV_TYPE,
    CONF_MEDIA_PATH,
    DEFAULT_BLUETOOTH_RELAY,
    DEFAULT_DELETE_AFTER,
    DEFAULT_DL_IMAGE,
    DEFAULT_DL_VIDEO,
    DEFAULT_EVENTS,
    DEFAULT_MEDIA_PATH,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    EVENT_RECORD_ADDED,
    LOGGER,
    MEDIA_SECTION,
    RECORD_TRACKERS,
    SCAN_INTERVAL_FAST,
    SCAN_INTERVAL_SLOW,
)
from .records import PetVisits, RecordTracker, record_event_data, visit_owners


class PetkitDataUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching data from the API."""

    def __init__(self, hass, logger, name, update_interval, config_entry):
        """Initialize the data update coordinator."""
        super().__init__(
            hass,
            logger,
            name=name,
            update_interval=update_interval,
            config_entry=config_entry,
        )
        self.config_entry = config_entry
        self.previous_devices = set()
        self.previous_device_identifiers = {}
        self.current_devices = set()
        self.fast_poll_tic = 0
        self.mqtt_connected = False
        # Litter records already seen, per device id. Kept in hass.data so a
        # reload neither repeats nor loses records.
        self._started = int(datetime.now(UTC).timestamp())
        self._record_trackers: dict[int, RecordTracker] = hass.data.setdefault(
            RECORD_TRACKERS, {}
        ).setdefault(config_entry.entry_id, {})
        self._pet_visits = PetVisits()

    def enable_smart_polling(self, nb_tic: int) -> None:
        """Enable smart polling."""
        if self.fast_poll_tic > 0:
            LOGGER.debug(
                "Fast poll tic already enabled for %s tics", self.fast_poll_tic
            )
            return

        self.update_interval = timedelta(seconds=SCAN_INTERVAL_FAST)
        self.fast_poll_tic = nb_tic
        LOGGER.debug(
            "Fast poll tic enabled for %s tics (at %ssec interval)",
            nb_tic,
            SCAN_INTERVAL_FAST,
        )

    async def _update_smart_polling(self) -> None:
        """Update smart polling."""
        if self.fast_poll_tic > 0:
            self.fast_poll_tic -= 1
            LOGGER.debug("Fast poll tic remaining: %s", self.fast_poll_tic)
        else:
            base_interval = (
                SCAN_INTERVAL_SLOW if self.mqtt_connected else DEFAULT_SCAN_INTERVAL
            )

            if self.update_interval != timedelta(seconds=base_interval):
                self.update_interval = timedelta(seconds=base_interval)
                LOGGER.debug(
                    "Fast poll tic ended, reset to %s sec interval", base_interval
                )

    async def _async_update_data(
        self,
    ) -> dict[int, Feeder | Litter | WaterFountain | Purifier | Pet]:
        """Update data via library."""
        await self._update_smart_polling()

        try:
            await self.config_entry.runtime_data.client.get_devices_data()
        except (
            PetkitSessionExpiredError,
            PetkitSessionError,
            PetkitAuthenticationUnregisteredEmailError,
            PetkitRegionalServerNotFoundError,
        ) as exception:
            raise ConfigEntryAuthFailed(exception) from exception
        except PypetkitError as exception:
            raise UpdateFailed(exception) from exception
        else:
            data = self.config_entry.runtime_data.client.petkit_entities
            previous_devices = self.previous_devices
            previous_identifiers = self.previous_device_identifiers
            self.current_devices = set(data)
            self.previous_device_identifiers = {
                device_id: str(getattr(device, "sn", device_id))
                for device_id, device in data.items()
            }

            # Check if there are any stale devices
            if stale_devices := previous_devices - self.current_devices:
                device_registry = dr.async_get(self.hass)
                for device_id in stale_devices:
                    device = device_registry.async_get(
                        identifiers={
                            (DOMAIN, previous_identifiers.get(device_id, device_id))
                        }
                    )
                    if device:
                        device_registry.async_update_device(
                            device_id=device.id,
                            remove_config_entry_id=self.config_entry.entry_id,
                        )
            self.previous_devices = self.current_devices
            try:
                await self._take_back_given_visits(data)
            except Exception:  # noqa: BLE001 - never fail the refresh for this
                LOGGER.exception("Could not check the pets' last PetKit visits")
            try:
                self._fire_new_record_events(data)
            except Exception:  # noqa: BLE001 - never fail the refresh for events
                LOGGER.exception("Could not fire PetKit record events")
            return data

    async def _take_back_given_visits(self, data: dict[int, Any]) -> None:
        """Correct the pets whose last visit was given to another pet."""
        boxes = [device for device in data.values() if isinstance(device, Litter)]
        pets = [device for device in data.values() if isinstance(device, Pet)]
        owners = visit_owners(boxes)
        corrected = [pet for pet in pets if self._pet_visits.take_back(pet, owners)]
        if corrected:
            # Fill in the visits of today that are the pet's own
            for box in boxes:
                await self.config_entry.runtime_data.client.populate_pet_stats(box)
        for pet in pets:
            self._pet_visits.remember(pet)

    def _fire_new_record_events(self, data: dict[int, Any]) -> None:
        """Fire petkit_record_added for each litter record not seen before.

        Records already listed on the first fetch after startup are not
        reported (records.RecordTracker), so a restart does not replay the day.
        """
        now = int(datetime.now(UTC).timestamp())
        for device_id, device in data.items():
            if not isinstance(device, Litter):
                continue
            tracker = self._record_trackers.get(device_id)
            if tracker is None:
                tracker = self._record_trackers[device_id] = RecordTracker(
                    self._started
                )
            new_records = tracker.new_records(device.device_records, now)
            if not new_records:
                continue
            device_name = device.name or f"PetKit {device_id}"
            for record in new_records:
                self._fire_record_event(
                    record_event_data(device_id, device_name, record)
                )

    def _fire_record_event(self, event_data: dict[str, Any]) -> None:
        """Fire a record event, once automations can hear it.

        Home Assistant arms automations at the end of its startup.
        """

        @callback
        def _fire(hass: HomeAssistant) -> None:
            hass.bus.async_fire(EVENT_RECORD_ADDED, event_data)

        async_at_started(self.hass, _fire)


class PetkitMediaUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching data from the API."""

    def __init__(
        self, hass, logger, name, update_interval, config_entry, data_coordinator
    ):
        """Initialize the data update coordinator."""
        super().__init__(
            hass,
            logger,
            name=name,
            update_interval=update_interval,
            config_entry=config_entry,
        )
        self.config_entry = config_entry
        self.data_coordinator = data_coordinator
        self.media_type = []
        self.event_type = []
        self.previous_devices = set()
        self.media_table = {}
        self.delete_after = 0
        self.media_path = Path()
        self._media_task: asyncio.Task[None] | None = None
        self._startup_unsub: Callable[[], None] | None = None
        # Load configuration
        self._get_media_config(config_entry.options)

    def _get_media_config(self, options) -> None:
        """Get media configuration."""
        media_options = options.get(MEDIA_SECTION, {})
        event_type_config = media_options.get(CONF_MEDIA_EV_TYPE, DEFAULT_EVENTS)
        dl_image = media_options.get(CONF_MEDIA_DL_IMAGE, DEFAULT_DL_IMAGE)
        dl_video = media_options.get(CONF_MEDIA_DL_VIDEO, DEFAULT_DL_VIDEO)
        self.delete_after = media_options.get(CONF_DELETE_AFTER, DEFAULT_DELETE_AFTER)
        self.event_type = [RecordType(element.lower()) for element in event_type_config]

        raw = Path(media_options.get(CONF_MEDIA_PATH, DEFAULT_MEDIA_PATH))
        if raw.is_absolute():
            # User supplied a full path (e.g. /config or /config/petkit) — use it as-is.
            self.media_path = raw
        else:
            # Relative name (e.g. "petkit") → store under /media for backward compat.
            self.media_path = Path("/media") / raw

        LOGGER.debug("Media path = %s", self.media_path)

        if dl_image:
            self.media_type.append(MediaType.IMAGE)
        if dl_video:
            self.media_type.append(MediaType.VIDEO)

    async def _async_update_data(
        self,
    ) -> dict[str, list[MediaFile]]:
        """Update data via library."""
        if not self.hass.is_running:
            self._schedule_after_startup()
            return self.media_table

        self._start_media_update_task()
        return self.media_table

    def _schedule_after_startup(self) -> None:
        """Defer initial media sync until Home Assistant has finished starting."""
        if self._startup_unsub is not None:
            return

        @callback
        def _on_ha_started(_event: Event) -> None:
            self._startup_unsub = None
            self._start_media_update_task()

        self._startup_unsub = self.hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STARTED, _on_ha_started
        )
        self.config_entry.async_on_unload(self._cancel_startup_listener)

    @callback
    def _cancel_startup_listener(self) -> None:
        """Cancel pending startup listener on entry unload."""
        if self._startup_unsub is not None:
            self._startup_unsub()
            self._startup_unsub = None

    def _start_media_update_task(self) -> None:
        """Launch media download/scan in a background task without overlapping runs."""
        if self._media_task is not None and not self._media_task.done():
            LOGGER.debug("Media update task is already running, skipping")
            return
        task = self.config_entry.async_create_background_task(
            self.hass,
            self._async_update_media_files(list(self.data_coordinator.current_devices)),
            "petkit_media_update",
        )
        self._media_task = task
        task.add_done_callback(self._clear_media_task)

    @callback
    def _clear_media_task(self, task: asyncio.Task[None]) -> None:
        """Drop reference to the completed media task."""
        if self._media_task is task:
            self._media_task = None

    async def _async_update_media_files(
        self, devices_lst: list[int] | set[int]
    ) -> None:
        """Update media files."""
        client = self.config_entry.runtime_data.client

        try:
            for device in devices_lst:
                entity = client.petkit_entities.get(device)
                if entity is None or not hasattr(entity, "medias"):
                    LOGGER.debug("Device id = %s does not support medias", device)
                    continue

                media_lst = entity.medias

                if not media_lst:
                    LOGGER.debug("No medias found for device id = %s", device)
                    continue

                LOGGER.debug(
                    "Gathering medias files onto disk for device id = %s", device
                )
                disk_media = await client.media_manager.gather_all_media_from_disk(
                    self.media_path, device
                )
                to_dl = await client.media_manager.list_missing_files(
                    media_lst, self.media_type, self.event_type
                )

                if to_dl:
                    dl_mgt = DownloadDecryptMedia(self.media_path, client)
                    for media in to_dl:
                        await dl_mgt.download_file(media, self.media_type)
                    disk_media = await client.media_manager.gather_all_media_from_disk(
                        self.media_path, device
                    )

                LOGGER.debug(
                    "Downloaded all medias for device id = %s is OK (got %s files to download)",
                    device,
                    len(to_dl),
                )
                self.media_table[device] = deepcopy(disk_media)
            LOGGER.debug("Update media files finished for all devices")
            await self._async_delete_old_media()
            self.async_set_updated_data(self.media_table)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            LOGGER.exception("Failed to update Petkit media files")

    async def _async_delete_old_media(self) -> None:
        """Delete old media files based on the retention policy."""
        if self.delete_after == 0:
            LOGGER.debug("Media deletion is disabled by configuration")
            return

        retention_date = datetime.now() - timedelta(days=self.delete_after)

        for device_id in list(self.data_coordinator.current_devices):
            device_media_path = self.media_path / str(device_id)
            if not await aiofiles.os.path.exists(str(device_media_path)):
                continue

            def list_date_directories(path: Path) -> list[Path]:
                return [entry for entry in path.iterdir() if entry.is_dir()]

            try:
                date_dirs = await asyncio.to_thread(
                    list_date_directories, device_media_path
                )
            except FileNotFoundError:
                LOGGER.warning("Device media path not found: %s", device_media_path)
                continue

            for date_dir in date_dirs:
                try:
                    dir_date = datetime.strptime(date_dir.name, "%Y%m%d")
                    if dir_date < retention_date:
                        LOGGER.debug("Deleting old media files in %s", date_dir)
                        await asyncio.to_thread(shutil.rmtree, date_dir)
                except ValueError:
                    LOGGER.warning(
                        "Invalid date format in directory name: %s", date_dir.name
                    )


class PetkitBluetoothUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage bluetooth connection for Petkit Smart Devices."""

    def __init__(
        self, hass, logger, name, update_interval, config_entry, data_coordinator
    ):
        """Initialize the data update coordinator."""
        super().__init__(
            hass,
            logger,
            name=name,
            update_interval=update_interval,
            config_entry=config_entry,
        )
        self.config = config_entry
        self.data_coordinator = data_coordinator
        self.last_update_timestamps = {}
        self._ble_tasks: dict[int, asyncio.Task[bool]] = {}
        self._startup_unsub: Callable[[], None] | None = None

    async def _async_update_data(
        self,
    ) -> dict[int, Any]:
        """Update data via connecting to bluetooth (over API)."""
        if not self.config.options.get(BT_SECTION, {}).get(
            CONF_BLE_RELAY_ENABLED, DEFAULT_BLUETOOTH_RELAY
        ):
            LOGGER.debug("BLE relay is disabled by configuration")
            return {}

        if not self.hass.is_running:
            self._schedule_after_startup()
            return self.last_update_timestamps

        self._start_bluetooth_update_tasks()
        return self.last_update_timestamps

    def _schedule_after_startup(self) -> None:
        """Defer initial BLE relay connections until Home Assistant has finished starting."""
        if self._startup_unsub is not None:
            return

        @callback
        def _on_ha_started(_event: Event) -> None:
            self._startup_unsub = None
            self._start_bluetooth_update_tasks()

        self._startup_unsub = self.hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STARTED, _on_ha_started
        )
        self.config.async_on_unload(self._cancel_startup_listener)

    @callback
    def _cancel_startup_listener(self) -> None:
        """Cancel pending startup listener on entry unload."""
        if self._startup_unsub is not None:
            self._startup_unsub()
            self._startup_unsub = None

    def _start_bluetooth_update_tasks(self) -> None:
        """Schedule per-fountain BLE relay updates in background tasks."""
        LOGGER.debug("Update bluetooth connection for all fountains")
        for device_id in list(self.data_coordinator.current_devices):
            device = self.config.runtime_data.client.petkit_entities.get(device_id)
            if not isinstance(device, WaterFountain):
                continue
            existing_task = self._ble_tasks.get(device_id)
            if existing_task is not None and not existing_task.done():
                LOGGER.debug(
                    "Bluetooth connection update already running for device id = %s",
                    device_id,
                )
                continue
            LOGGER.debug("Updating bluetooth connection for device id = %s", device_id)
            task = self.config.async_create_background_task(
                self.hass,
                self._async_update_bluetooth_connection(device_id),
                f"petkit_ble_update_{device_id}",
            )
            self._ble_tasks[device_id] = task
            task.add_done_callback(
                lambda done_task, dev_id=device_id: self._clear_ble_task(
                    dev_id, done_task
                )
            )

    @callback
    def _clear_ble_task(self, device_id: int, task: asyncio.Task[bool]) -> None:
        """Drop reference to a completed per-device BLE task."""
        if self._ble_tasks.get(device_id) is task:
            self._ble_tasks.pop(device_id, None)

    async def _async_update_bluetooth_connection(self, device_id: int) -> bool:
        """Update bluetooth connection."""
        bt_manager = self.config.runtime_data.client.bluetooth_manager
        try:
            if await bt_manager.open_ble_connection(device_id):
                await asyncio.sleep(5)
                await bt_manager.close_ble_connection(device_id)
                LOGGER.debug("Bluetooth connection for device id = %s is OK", device_id)
                self.last_update_timestamps[device_id] = datetime.now(UTC)
                self.async_set_updated_data(dict(self.last_update_timestamps))
                return True
            LOGGER.debug("Bluetooth connection for device id = %s failed", device_id)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            LOGGER.debug(
                "Bluetooth connection for device id = %s failed with error: %s",
                device_id,
                err,
            )
        return False
