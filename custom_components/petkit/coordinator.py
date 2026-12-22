"""DataUpdateCoordinator for Petkit Smart Devices."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
import shutil
from typing import Any

import aiofiles
import aiofiles.os
import aiohttp
from pypetkitapi import (
    DownloadDecryptMedia,
    Feeder,
    Litter,
    MediaCloud,
    MediaFile,
    MediaType,
    Pet,
    PetkitAuthenticationUnregisteredEmailError,
    PetkitRegionalServerNotFoundError,
    PetkitSessionError,
    PetkitSessionExpiredError,
    PetkitTimeoutError,
    Purifier,
    PypetkitError,
    RecordType,
    WaterFountain,
)
from pypetkitapi.const import RecordTypeLST
from pypetkitapi.exceptions import (
    PetkitAuthenticationError,
    PetkitInvalidHTTPResponseCodeError,
    PetkitServerBusyError,
)

from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import Event, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    BT_SECTION,
    CONF_BLE_RELAY_ENABLED,
    CONF_DELETE_AFTER,
    CONF_FREE_TIER_VIDEO,
    CONF_MEDIA_DL_IMAGE,
    CONF_MEDIA_DL_VIDEO,
    CONF_MEDIA_EV_TYPE,
    CONF_MEDIA_PATH,
    DEFAULT_BLUETOOTH_RELAY,
    DEFAULT_DELETE_AFTER,
    DEFAULT_DL_IMAGE,
    DEFAULT_DL_VIDEO,
    DEFAULT_EVENTS,
    DEFAULT_FREE_TIER_VIDEO,
    DEFAULT_MEDIA_PATH,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    FREE_TIER_VIDEO_MAX_ATTEMPTS,
    LOGGER,
    MEDIA_SECTION,
    SCAN_INTERVAL_FAST,
    SCAN_INTERVAL_SLOW,
)

# Media entries that hold an image only but share their event's event id.
_IMAGE_ONLY_EVENTS = frozenset(
    {RecordType.DISH_BEFORE, RecordType.DISH_AFTER, RecordType.WASTE_CHECK}
)

# pypetkitapi raises these before Petkit says anything about a video: the
# request never got through, or the answer was about the session. They are
# checked before the refusal types, which some of them extend.
_NOT_REACHED_ERRORS = (
    aiohttp.ClientError,
    TimeoutError,
    PetkitTimeoutError,
    PetkitServerBusyError,
    PetkitSessionError,
    PetkitSessionExpiredError,
    PetkitAuthenticationError,
    PetkitAuthenticationUnregisteredEmailError,
)

# Petkit answered, and its answer carries no video. A missing mediaApi is a
# bare ValueError, because that is how the library raises it.
_REFUSED_ERRORS = (PypetkitError, ValueError)


def _error_name(err: Exception) -> str:
    """Give an exception's type and message, the type alone when there is none."""
    return f"{type(err).__name__}: {err}" if str(err) else type(err).__name__


def _cloud_refused(err: Exception) -> bool:
    """Tell whether Petkit answered a video request without serving a video.

    Anything else, a request Petkit never answered included, leaves the
    video's attempts as they were.
    """
    if isinstance(err, _NOT_REACHED_ERRORS):
        return False
    if isinstance(err, PetkitInvalidHTTPResponseCodeError):
        # The library raises this one class for every status outside 502-504.
        # The aiohttp error it chains still holds the status.
        status = getattr(err.__cause__, "status", None)
        return status is not None and 400 <= status < 500
    return isinstance(err, _REFUSED_ERRORS)


async def _fill_free_tier_videos(
    client, device, media_lst: list[MediaCloud], attempts: Counter[str]
) -> tuple[list[MediaCloud], set[str]]:
    """Give media entries without a video URL one, to try without Care+.

    pypetkitapi builds a video URL only for an active Care+ subscription, so
    on a free account every entry reaches the download step without one. This
    asks the library to build that same URL and returns copies carrying it,
    plus the URLs it added. The device's own media list is left untouched.
    """
    device_nfo = device.device_nfo
    user = device.user
    if device_nfo is None or user is None:
        return media_lst, set()

    # Pair each media entry with the raw record its event id was built from.
    records: dict[str, Any] = {}
    if isinstance(device, Feeder):
        for record_type in RecordTypeLST:
            for record in getattr(device.device_records, record_type, None) or []:
                for item in record.items or []:
                    records[item.event_id] = item
    elif isinstance(device, (Litter, WaterFountain)):
        for record in device.device_records or []:
            records[f"{device_nfo.device_id}_{record.timestamp}"] = record
    else:
        return media_lst, set()

    filled: list[MediaCloud] = []
    attempted: set[str] = set()
    for media in media_lst:
        record = records.get(media.event_id)
        if (
            media.video
            or media.event_type in _IMAGE_ONLY_EVENTS
            or record is None
            or not record.media_api
        ):
            filled.append(media)
            continue
        # The library gates the URL on the subscription flag; pass it as
        # active so it builds the URL the cloud may then refuse.
        url = await client.media_manager.construct_video_url(
            device_nfo.device_type, record, user.id, True
        )
        if url and attempts[url] < FREE_TIER_VIDEO_MAX_ATTEMPTS:
            media = replace(media, video=url)
            attempted.add(url)
        filled.append(media)
    return filled, attempted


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
            return data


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
        self.free_tier_video = False
        self._free_tier_attempts: Counter[str] = Counter()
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
        self.free_tier_video = media_options.get(
            CONF_FREE_TIER_VIDEO, DEFAULT_FREE_TIER_VIDEO
        )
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
        no_video: list[str] = []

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

                attempted_videos: set[str] = set()
                if self.free_tier_video and MediaType.VIDEO in self.media_type:
                    media_lst, attempted_videos = await _fill_free_tier_videos(
                        client, entity, media_lst, self._free_tier_attempts
                    )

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
                        if media.video in attempted_videos:
                            if reason := await self._async_attempt_video(dl_mgt, media):
                                no_video.append(reason)
                        else:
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
            if no_video:
                LOGGER.warning(
                    "No video for %s attempt(s) this run: %s. A video Petkit "
                    "will not serve is tried at most %s times, then left alone. "
                    "Anything else is tried again next run",
                    len(no_video),
                    "; ".join(dict.fromkeys(no_video)),
                    FREE_TIER_VIDEO_MAX_ATTEMPTS,
                )
            LOGGER.debug("Update media files finished for all devices")
            await self._async_delete_old_media()
            self.async_set_updated_data(self.media_table)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            LOGGER.exception("Failed to update Petkit media files")

    async def _async_attempt_video(
        self, dl_mgt: DownloadDecryptMedia, media: MediaCloud
    ) -> str | None:
        """Download an entry whose video URL is a free-tier attempt.

        Return why no video landed, or None when it did. Only an answer from
        Petkit that carries no video spends one of the video's attempts. A
        request that never got such an answer leaves the count alone, and the
        next run asks again.
        """
        if MediaType.IMAGE in self.media_type:
            # The library fetches the image before the video. Fetched in a
            # call of its own, an image that fails is never taken for the
            # cloud refusing the video.
            try:
                await dl_mgt.download_file(media, [MediaType.IMAGE])
            except Exception as err:  # noqa: BLE001
                return f"not reached, the image failed first: {_error_name(err)}"
        try:
            await dl_mgt.download_file(media, [MediaType.VIDEO])
            video_file = await dl_mgt.get_fpath(
                f"{media.device_id}_{media.timestamp}.{MediaType.VIDEO}"
            )
            if await aiofiles.os.path.exists(str(video_file)):
                return None
            reason = "no video in the response"
        except Exception as err:  # noqa: BLE001
            if not _cloud_refused(err):
                return f"not reached: {_error_name(err)}"
            reason = _error_name(err)
        self._free_tier_attempts[media.video] += 1
        return reason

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
