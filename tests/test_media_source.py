"""Tests for the Petkit media source."""

from __future__ import annotations

from types import SimpleNamespace
import unittest

try:
    import pytest_homeassistant_custom_component  # noqa: F401
except ImportError:
    # unittest discover must skip this module too, not fail it.
    raise unittest.SkipTest("Home Assistant test harness is not installed") from None

from custom_components.petkit.const import (
    CONF_MEDIA_PATH,
    COORDINATOR,
    DOMAIN,
    MEDIA_SECTION,
)
from custom_components.petkit.media_source import PetkitMediaSource
from homeassistant.components.media_player import MediaClass
from homeassistant.core import HomeAssistant

DEVICE_ID = 20001106
DEVICE_NAME = "purobot max pro"


def _media_source(
    hass: HomeAssistant, root, devices: dict[int, str]
) -> PetkitMediaSource:
    """Build a media source over root, with a coordinator that knows devices."""
    coordinator = SimpleNamespace(
        config_entry=SimpleNamespace(
            options={MEDIA_SECTION: {CONF_MEDIA_PATH: str(root)}}
        ),
        data={
            device_id: SimpleNamespace(device_nfo=SimpleNamespace(device_name=name))
            for device_id, name in devices.items()
        },
    )
    hass.data[DOMAIN] = {COORDINATOR: coordinator}
    return PetkitMediaSource(hass)


async def _children(source: PetkitMediaSource, identifier: str | None) -> dict:
    """Browse a folder and index its children by identifier."""
    result = await source.async_browse_media(SimpleNamespace(identifier=identifier))
    return {child.identifier: child for child in result.children}


async def test_device_folder_is_titled_by_device_name(hass, tmp_path):
    """A date-like device id is titled by its device name, not as a date."""
    (tmp_path / str(DEVICE_ID)).mkdir()
    source = _media_source(hass, tmp_path, {DEVICE_ID: DEVICE_NAME})

    children = await _children(source, None)

    folder = children[str(DEVICE_ID)]
    assert folder.title == "Purobot max pro"
    assert folder.media_class == MediaClass.DIRECTORY


async def test_unknown_device_folder_keeps_its_raw_id(hass, tmp_path):
    """A first-level folder that matches no device keeps its raw id."""
    (tmp_path / "20250101").mkdir()
    (tmp_path / str(DEVICE_ID)).mkdir()
    source = _media_source(hass, tmp_path, {DEVICE_ID: DEVICE_NAME})

    children = await _children(source, None)

    assert children["20250101"].title == "20250101"


async def test_date_folder_is_titled_day_first(hass, tmp_path):
    """A second-level date folder still renders as DD/MM/YYYY."""
    (tmp_path / str(DEVICE_ID) / "20261223").mkdir(parents=True)
    source = _media_source(hass, tmp_path, {DEVICE_ID: DEVICE_NAME})

    children = await _children(source, str(DEVICE_ID))

    assert children[f"{DEVICE_ID}/20261223"].title == "23/12/2026"


async def test_snapshot_and_video_folders_keep_their_media_class(hass, tmp_path):
    """Snapshot and video folders keep their image and video media class."""
    date_path = tmp_path / str(DEVICE_ID) / "20261223"
    for name in ("snapshot", "video"):
        (date_path / name).mkdir(parents=True)
    source = _media_source(hass, tmp_path, {DEVICE_ID: DEVICE_NAME})

    children = await _children(source, f"{DEVICE_ID}/20261223")

    assert children[f"{DEVICE_ID}/20261223/snapshot"].media_class == (MediaClass.IMAGE)
    assert children[f"{DEVICE_ID}/20261223/video"].media_class == MediaClass.VIDEO
