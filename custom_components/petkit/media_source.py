"""Media Source Implementation."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
import re

from custom_components.petkit.const import (
    CONF_MEDIA_PATH,
    COORDINATOR,
    DEFAULT_MEDIA_PATH,
    DOMAIN,
    LOGGER,
    MEDIA_ROOT,
    MEDIA_SECTION,
)
from homeassistant.components.media_player import (
    MediaClass,
    MediaType,
    async_process_play_media_url,
)
from homeassistant.components.media_source import (
    BrowseMediaSource,
    MediaSource,
    MediaSourceItem,
    PlayMedia,
)
from homeassistant.core import HomeAssistant

EXT_MP4 = ".mp4"
EXT_JPG = ".jpg"


async def async_get_media_source(hass: HomeAssistant) -> PetkitMediaSource:
    """Set up Petkit media source."""
    return PetkitMediaSource(hass)


class PetkitMediaSource(MediaSource):
    """Provide Petkit media source recordings."""

    name: str = "Petkit"

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize PetkitMediaSource."""
        super().__init__(DOMAIN)
        self.hass = hass
        self.coordinator = self.get_coordinator()
        # Normalize like the media coordinator: use absolute paths as-is,
        # prepend /media for relative names (e.g. "petkit" → /media/petkit).
        raw = Path(
            self.coordinator.config_entry.options.get(MEDIA_SECTION, {}).get(
                CONF_MEDIA_PATH, DEFAULT_MEDIA_PATH
            )
        )
        if raw.is_absolute():
            self.media_path = raw.resolve()
        else:
            self.media_path = (Path(DEFAULT_MEDIA_PATH) / raw).resolve()

    def get_coordinator(self):
        """Retrieve the integration's coordinator."""
        if DOMAIN in self.hass.data and COORDINATOR in self.hass.data[DOMAIN]:
            return self.hass.data[DOMAIN][COORDINATOR]
        LOGGER.error("Petkit coordinator not found in hass.data.")
        return None

    def _resolve_media_path(self, identifier: str | None) -> Path:
        """Resolve and validate a media identifier against path traversal (CWE-22)."""
        base_path = self.media_path.resolve()
        raw_id = (identifier or "").strip()
        if Path(raw_id).is_absolute():
            raise ValueError(f"Invalid media identifier: {identifier!r}")

        resolved = (base_path / raw_id).resolve()
        if not resolved.is_relative_to(base_path):
            raise ValueError(f"Path traversal detected for identifier: {identifier!r}")

        return resolved

    async def async_resolve_media(self, item: MediaSourceItem) -> PlayMedia:
        """Resolve media to a URL/path."""
        file_path = self._resolve_media_path(item.identifier)
        if not file_path.exists() or not file_path.is_file():
            raise ValueError(f"File not found: {file_path}")
        LOGGER.debug("Media Source: Resolving media %s", file_path)
        # Convert absolute FS path to URL under /media/local/<relative>.
        # This only works for files stored under /media; paths outside /media
        # (e.g. /config/...) cannot be served via HA's media browser URL.
        try:
            rel = file_path.relative_to(Path(DEFAULT_MEDIA_PATH).resolve())
        except ValueError as err:
            raise ValueError(
                f"Cannot serve '{file_path}' via the HA media browser: "
                "only files stored under /media are accessible via the media browser. "
                "To enable media browsing, set your media path to a directory "
                "under /media (e.g. /media/petkit)."
            ) from err
        url_path = (Path(MEDIA_ROOT) / rel).as_posix()
        url = async_process_play_media_url(
            self.hass,
            url_path,
            allow_relative_url=True,
            for_supervisor_network=True,
        )
        mime_type = self.get_mime_type(file_path.suffix)
        return PlayMedia(url, mime_type)

    async def async_browse_media(self, item: MediaSourceItem) -> BrowseMediaSource:
        """Browse the media source."""
        current_path = self._resolve_media_path(item.identifier)

        if not current_path.exists() or not current_path.is_dir():
            raise ValueError(f"Invalid path: {current_path}")
        LOGGER.debug("Media Source: Browsing %s", current_path)

        children = await asyncio.to_thread(self._get_children_from_path, current_path)
        rel_identifier = (
            ""
            if current_path == self.media_path
            else str(current_path.relative_to(self.media_path))
        )

        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=rel_identifier,
            title=DOMAIN.capitalize(),
            media_class=MediaClass.DIRECTORY,
            media_content_type=MediaType.PLAYLIST,
            can_expand=True,
            can_play=False,
            children=children,
        )

    def _get_children_from_path(self, path: Path):
        """Get children from a path."""
        children = []
        for child in sorted(path.iterdir()):
            LOGGER.debug("Media Source: Processing child %s in %s", child.name, path)
            if child.is_dir():
                if len(child.relative_to(self.media_path).parts) == 1:
                    # A device id can look like a date (20001106), so only
                    # folders below the device level are read as dates.
                    folder_name = child.name
                else:
                    folder_name = self.convert_date(child.name)
                title = self.get_device_name_from_data(folder_name).capitalize()

                if title.lower() == "snapshot":
                    media_class = MediaClass.IMAGE
                elif title.lower() == "video":
                    media_class = MediaClass.VIDEO
                else:
                    media_class = MediaClass.DIRECTORY

                children.append(
                    BrowseMediaSource(
                        domain=DOMAIN,
                        identifier=str(child.relative_to(self.media_path)),
                        title=title,
                        media_class=media_class,
                        media_content_type=MediaType.VIDEO,
                        can_expand=True,
                        can_play=False,
                    )
                )
            elif child.is_file():
                children.append(self._build_file_media_item(child))
        return children

    def _build_file_media_item(self, child: Path) -> BrowseMediaSource:
        """Build a file media item."""
        # Build thumbnail URL under /media/local/<relative>
        rel_snapshot_parent = child.parent.relative_to(
            Path(DEFAULT_MEDIA_PATH).resolve()
        ).with_name("snapshot")
        thumbnail_path = (
            Path(MEDIA_ROOT)
            / rel_snapshot_parent
            / child.name.replace(EXT_MP4, EXT_JPG)
        ).as_posix()

        thumbnail_url = async_process_play_media_url(
            self.hass,
            thumbnail_path,
            allow_relative_url=True,
            for_supervisor_network=True,
        )
        media_class = self.get_media_class(child.suffix)
        media_type = self.get_media_type(child.suffix)

        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=str(child.relative_to(self.media_path)),
            title=self.extract_timestamp_and_convert(child.name),
            media_class=media_class,
            media_content_type=media_type,
            thumbnail=thumbnail_url,
            can_expand=False,
            can_play=True,
        )

    def get_device_name_from_data(self, match_device: str) -> str:
        """Match a string with a key in the data dictionary and extract the device name."""
        data = self.coordinator.data or {}
        for key, value in data.items():
            if match_device in str(key):
                return value.device_nfo.device_name.capitalize()
        return match_device

    @staticmethod
    def convert_date(input_string: str) -> str:
        """Convert a string in the format YYYYMMDD to DD/MM/YYYY."""
        match = re.fullmatch(r"\d{8}", input_string)
        if not match:
            return input_string

        try:
            date_obj = datetime.strptime(input_string, "%Y%m%d")
            return date_obj.strftime("%d/%m/%Y")
        except ValueError:
            return input_string

    @staticmethod
    def extract_timestamp_and_convert(filename: str) -> str:
        """Extract the timestamp from a filename and convert it to HH:MM:SS."""
        try:
            timestamp_str = filename.split("_")[1].split(".", maxsplit=1)[0]
            timestamp = int(timestamp_str)
            time_obj = datetime.fromtimestamp(timestamp).time()
            return time_obj.strftime("%H:%M:%S")
        except (IndexError, ValueError):
            return filename

    @staticmethod
    def get_media_class(extension: str) -> str:
        """Return the media class based on the file extension."""
        if extension == EXT_MP4:
            return MediaClass.VIDEO
        if extension == EXT_JPG:
            return MediaClass.IMAGE
        return MediaClass.APP

    @staticmethod
    def get_media_type(extension: str) -> str:
        """Return the media type based on the file extension."""
        if extension == EXT_MP4:
            return MediaType.VIDEO
        if extension == EXT_JPG:
            return MediaType.IMAGE
        return MediaType.APP

    @staticmethod
    def get_mime_type(extension: str) -> str:
        """Get MIME type for a given file extension."""
        mime_types = {
            EXT_MP4: "video/mp4",
            EXT_JPG: "image/jpeg",
        }
        return mime_types.get(extension, "application/octet-stream")
