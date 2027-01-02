"""Tests for attempting event videos without a Care+ subscription."""

# The media run has no public entry point that completes synchronously, and
# the library's handling of an HTTP answer is reached only by its private name.
# ruff: noqa: SLF001

from __future__ import annotations

from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import timedelta
from functools import partial
from logging import WARNING
from pathlib import Path
from types import SimpleNamespace
from typing import Self
import unittest
from unittest.mock import AsyncMock, patch

try:
    import pytest_homeassistant_custom_component  # noqa: F401
except ImportError:
    # unittest discover must skip this module too, not fail it.
    raise unittest.SkipTest("Home Assistant test harness is not installed") from None

import aiohttp
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad
from pypetkitapi import (
    DownloadDecryptMedia,
    Feeder,
    Litter,
    MediaManager,
    MediaType,
    PetKitClient,
    PetkitSessionError,
    PetkitTimeoutError,
    PypetkitError,
    RecordsItems,
    RecordType,
)
from pypetkitapi.containers import Device, UserDevice
from pypetkitapi.exceptions import PetkitServerBusyError
from pypetkitapi.feeder_container import FeederRecord, RecordsType
from pypetkitapi.litter_container import LitterRecord
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.petkit import async_migrate_entry
from custom_components.petkit.config_flow import PetkitFlowHandler
from custom_components.petkit.const import (
    ADVANCED_SECTION,
    BT_SECTION,
    CODE_TO_COUNTRY_DICT,
    CONF_DELETE_AFTER,
    CONF_FREE_TIER_VIDEO,
    CONF_MEDIA_DL_VIDEO,
    CONF_MEDIA_PATH,
    DEFAULT_MEDIA_PATH,
    DOMAIN,
    FREE_TIER_VIDEO_MAX_ATTEMPTS,
    LOGGER,
    MEDIA_SECTION,
    NOTIFICATION_SECTION,
)
from custom_components.petkit.coordinator import (
    PetkitMediaUpdateCoordinator,
    _fill_free_tier_videos,
)
from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import (
    CONF_PASSWORD,
    CONF_REGION,
    CONF_TIME_ZONE,
    CONF_USERNAME,
)
from homeassistant.data_entry_flow import FlowResultType

USER_ID = 123
FEEDER_VIDEO_URL = (
    "/d4h/cloud/video?startTime=1700000000&deviceId=5&"
    f"userId={USER_ID}&mark=m1&endTime=1700000042"
)
LITTER_VIDEO_URL = (
    f"/t7/cloud/video?startTime=1700000100&deviceId=9&userId={USER_ID}&mark=m2"
)
RUNS = FREE_TIER_VIDEO_MAX_ATTEMPTS + 1
# The library's AES needs a key of 16, 24 or 32 bytes.
IMAGE_KEY = "s0me1magekey1234"
SEGMENT_KEY = "s0mevideokey1234"
IMAGE = b"the image"
VIDEO = b"the video"
PLAYLIST_URL = "https://x/event.m3u8"
KEY_URL = "https://x/key"
SEGMENT_URL = "https://x/0.ts"
PLAYLIST = f"""#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:10
#EXT-X-MEDIA-SEQUENCE:0
#EXT-X-KEY:METHOD=AES-128,URI="{KEY_URL}",IV=0x9c7db8778570d05c3177c349fd9236aa
#EXTINF:10.0,
{SEGMENT_URL}
#EXT-X-ENDLIST
"""


def _camera_nfo(device_id: int, device_type: str) -> Device:
    """Build the device info of a camera device."""
    return Device(
        createdAt=1,
        deviceId=device_id,
        deviceType=device_type,
        groupId=1,
        type=1,
        uniqueId=f"u{device_id}",
    )


def _eat_item(
    event_id: str = "evt1", mark: str = "m1", aes_key: str = "k"
) -> RecordsItems:
    """Build an eat record item that carries a video-capable media API."""
    return RecordsItems(
        eventId=event_id,
        aesKey=aes_key,
        mediaApi=f"https://x/y?startTime=1700000000&deviceId=5&mark={mark}",
        timestamp=1700000000,
        eatEndTime=1700000042,
        preview="img",
    )


async def _feeder(*items: RecordsItems) -> Feeder:
    """Build a camera feeder and gather its cloud media like the library does."""
    feeder = Feeder(
        firmware="1",
        hardware=1,
        id=5,
        sn="SN5",
        device_nfo=_camera_nfo(5, "D4H"),
        user=UserDevice(id=USER_ID),
        device_records=FeederRecord(
            eat=[RecordsType(items=list(items))], feed=[], move=[], pet=[]
        ),
    )
    feeder.medias = await MediaManager().gather_all_media_from_cloud([feeder])
    return feeder


async def _litter(*records: LitterRecord) -> Litter:
    """Build a camera litter box and gather its cloud media."""
    litter = Litter(
        firmwareDetails=[],
        hardware=1,
        id=9,
        sn="SN9",
        device_nfo=_camera_nfo(9, "T7"),
        user=UserDevice(id=USER_ID),
        device_records=list(records),
    )
    litter.medias = await MediaManager().gather_all_media_from_cloud([litter])
    return litter


def _litter_record(media_api: str | None) -> LitterRecord:
    """Build a litter record with or without a media API."""
    return LitterRecord(
        eventId="l1",
        aesKey="k",
        mediaApi=media_api,
        timestamp=1700000100,
        preview="img",
    )


def _client(*devices) -> SimpleNamespace:
    """Build a minimal client over the given entities."""
    return SimpleNamespace(
        media_manager=MediaManager(),
        petkit_entities={device.id: device for device in devices},
    )


def _coordinator(hass, client, root: Path, **media_options):
    """Build a media coordinator with video download enabled."""
    media_options = {CONF_MEDIA_PATH: str(root), **media_options}
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={},
        options={MEDIA_SECTION: {CONF_MEDIA_DL_VIDEO: True, **media_options}},
    )
    entry.runtime_data = SimpleNamespace(client=client)
    return PetkitMediaUpdateCoordinator(
        hass,
        LOGGER,
        "petkit_media_test",
        timedelta(minutes=15),
        entry,
        SimpleNamespace(current_devices=set(client.petkit_entities)),
    )


def _messages(caplog) -> list[str]:
    """Return the warnings logged by the integration."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == WARNING and record.name == LOGGER.name
    ]


def _encrypted(plain: bytes, key: str) -> bytes:
    """Encrypt the way the library decrypts: AES-CBC under the key text."""
    return AES.new(key.encode(), AES.MODE_CBC, b"\x61" * 16).encrypt(pad(plain, 16))


def _files(root: Path) -> dict[str, bytes]:
    """Return the media on disk, by file name and content."""
    return {path.name: path.read_bytes() for path in root.rglob("*") if path.is_file()}


class _Answer:
    """The least HTTP response the library's handling of an answer reads."""

    def __init__(self, status: int = 200, body: dict | str = "") -> None:
        self._status = status
        self._body = body

    @property
    def content_type(self) -> str:
        return "application/json" if isinstance(self._body, dict) else "text/plain"

    def raise_for_status(self) -> None:
        if self._status >= 400:
            raise aiohttp.ClientResponseError(
                request_info=None, history=(), status=self._status
            )

    async def json(self) -> dict:
        return self._body

    async def text(self) -> str:
        return self._body


ADVICE = (
    ". A video Petkit will not serve is tried at most "
    f"{FREE_TIER_VIDEO_MAX_ATTEMPTS} times, then left alone. "
    "Anything else is tried again next run"
)
NO_VIDEO_LINE = f"No video for 1 attempt(s) this run: no video in the response{ADVICE}"
_NO_VIDEO = _Answer(body={"result": []})
_SERVED = {
    FEEDER_VIDEO_URL: _Answer(body={"result": [{"mediaApi": PLAYLIST_URL}]}),
    PLAYLIST_URL: _Answer(body=PLAYLIST),
    KEY_URL: _Answer(body=SEGMENT_KEY),
}


class _Fetch:
    """One file fetch, as the library reads it in DownloadDecryptMedia._get_file."""

    status = 200

    def __init__(self, outcome: bytes | Exception) -> None:
        self._outcome = outcome

    async def __aenter__(self) -> Self:
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def read(self) -> bytes:
        return self._outcome


class _FileHttp:
    """Stand in for the aiohttp session the library opens for each file fetch."""

    def __init__(self, serve: Callable[[str], bytes], **_kwargs) -> None:
        self._serve = serve

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    def get(self, url: str) -> _Fetch:
        return _Fetch(self._serve(url))


def _serve(url: str) -> bytes:
    """Answer a file fetch with the entry's image, or its one encrypted segment."""
    if url == "img":
        return _encrypted(IMAGE, IMAGE_KEY)
    return _encrypted(VIDEO, SEGMENT_KEY)


async def _attempting(
    hass,
    tmp_path,
    answers: dict[str, _Answer | type[Exception]],
    fetch: Callable[[str], bytes] = _serve,
) -> tuple[Callable[[], Awaitable[None]], list[str]]:
    """Build a media run for one camera entry with only Petkit's side faked.

    The library's client, download and decrypt code all run. `answers` maps a
    URL to what Petkit answers it with: an HTTP answer, or the error the
    library raises once its own retries run out. A video request left out is
    answered with no video. The playlist and its key are served unless
    `answers` says otherwise, and `fetch` answers each file fetch.

    Return a `run()` that performs one media update, and the list of video
    requests Petkit has received so far.
    """
    feeder = await _feeder(_eat_item(aes_key=IMAGE_KEY))
    client = PetKitClient("user", "password", "US", "UTC")
    client.petkit_entities[feeder.id] = feeder
    client.get_session_id = AsyncMock(return_value={})
    asked: list[str] = []

    async def request(url: str, **_kwargs):
        if url == FEEDER_VIDEO_URL:
            asked.append(url)
        answer = {**_SERVED, FEEDER_VIDEO_URL: _NO_VIDEO, **answers}[url]
        if isinstance(answer, type):
            raise answer(f"Request to {url} failed")
        return await client.req._handle_response(answer, url)

    client.req.request = request
    # The entry dates from 2023, so the default retention would delete what
    # the run downloads.
    coordinator = _coordinator(
        hass,
        client,
        tmp_path,
        **{CONF_FREE_TIER_VIDEO: True, CONF_DELETE_AFTER: 0},
    )

    async def run() -> None:
        with patch.object(aiohttp, "ClientSession", partial(_FileHttp, fetch)):
            await coordinator._async_update_media_files([feeder.id])

    return run, asked


async def test_helper_builds_feeder_video_url_with_end_time():
    """The helper fills the URL the library builds, endTime included."""
    feeder = await _feeder(_eat_item())

    filled, attempted = await _fill_free_tier_videos(
        _client(feeder), feeder, feeder.medias, Counter()
    )

    assert filled[0].video == FEEDER_VIDEO_URL
    assert attempted == {FEEDER_VIDEO_URL}
    # The library's own list is left untouched.
    assert feeder.medias[0].video is None


async def test_helper_builds_litter_video_url_without_end_time():
    """Litter records have no eat end time, so no endTime lands in the URL."""
    litter = await _litter(
        _litter_record("https://x/y?startTime=1700000100&deviceId=9&mark=m2")
    )

    filled, _ = await _fill_free_tier_videos(
        _client(litter), litter, litter.medias, Counter()
    )

    assert filled[0].video == LITTER_VIDEO_URL


async def test_helper_leaves_image_only_events_alone():
    """A dish entry shares its event id but never receives a video URL."""
    feeder = await _feeder(_eat_item())
    feeder.medias.append(
        replace(feeder.medias[0], event_type=RecordType.DISH_BEFORE, video=None)
    )

    filled, attempted = await _fill_free_tier_videos(
        _client(feeder), feeder, feeder.medias, Counter()
    )

    assert filled[0].video == FEEDER_VIDEO_URL
    assert filled[1].video is None
    assert attempted == {FEEDER_VIDEO_URL}


async def test_helper_skips_a_video_refused_too_often():
    """A URL that hit the attempt cap is not filled again."""
    feeder = await _feeder(_eat_item())
    attempts = Counter({FEEDER_VIDEO_URL: FREE_TIER_VIDEO_MAX_ATTEMPTS})

    filled, attempted = await _fill_free_tier_videos(
        _client(feeder), feeder, feeder.medias, attempts
    )

    assert filled[0].video is None
    assert attempted == set()


async def test_option_off_leaves_video_urls_untouched(hass, tmp_path):
    """With the option off, the media list reaches the download untouched."""
    feeder = await _feeder(_eat_item())
    coordinator = _coordinator(hass, _client(feeder), tmp_path)
    calls = []

    async def record_download(self, media, file_type):
        calls.append(media)

    with patch.object(DownloadDecryptMedia, "download_file", record_download):
        await coordinator._async_update_media_files([feeder.id])

    assert coordinator.free_tier_video is False
    assert calls
    assert all(media.video is None for media in calls)
    assert all(media.video is None for media in feeder.medias)


async def test_option_on_hands_the_video_url_to_the_download(hass, tmp_path):
    """With the option on, the download receives a media carrying the URL."""
    feeder = await _feeder(_eat_item())
    coordinator = _coordinator(
        hass, _client(feeder), tmp_path, **{CONF_FREE_TIER_VIDEO: True}
    )
    calls = []

    async def record_download(self, media, file_type):
        calls.append(media)

    with patch.object(DownloadDecryptMedia, "download_file", record_download):
        await coordinator._async_update_media_files([feeder.id])

    assert calls[0].video == FEEDER_VIDEO_URL
    # The library's own list stays untouched.
    assert feeder.medias[0].video is None


async def test_option_without_video_download_attempts_nothing(hass, tmp_path):
    """With video download off, the option fills no URL and attempts nothing."""
    feeder = await _feeder(_eat_item())
    coordinator = _coordinator(
        hass,
        _client(feeder),
        tmp_path,
        **{CONF_MEDIA_DL_VIDEO: False, CONF_FREE_TIER_VIDEO: True},
    )
    calls = []

    async def record_download(self, media, file_type):
        calls.append(media)

    with patch.object(DownloadDecryptMedia, "download_file", record_download):
        await coordinator._async_update_media_files([feeder.id])

    assert coordinator.free_tier_video is True
    assert calls
    assert all(media.video is None for media in calls)


async def test_refused_video_keeps_the_run_going(hass, tmp_path, caplog):
    """A refused video neither aborts the run nor hides later downloads."""
    caplog.set_level(WARNING, logger=LOGGER.name)
    feeder = await _feeder(_eat_item())
    litter = await _litter(_litter_record(None))
    coordinator = _coordinator(
        hass, _client(feeder, litter), tmp_path, **{CONF_FREE_TIER_VIDEO: True}
    )
    calls = []

    async def refuse_videos(self, media, file_type):
        calls.append(media.event_id)
        if media.video and MediaType.VIDEO in file_type:
            raise PypetkitError("nope")

    with patch.object(DownloadDecryptMedia, "download_file", refuse_videos):
        await coordinator._async_update_media_files([feeder.id, litter.id])

    # evt1 is called twice, for its image and then its refused video. The
    # whole second device still ran after the refusal.
    assert calls == ["evt1", "evt1", "9_1700000100"]
    assert "Failed to update Petkit media files" not in caplog.text
    assert [message.removesuffix(ADVICE) for message in _messages(caplog)] == [
        "No video for 1 attempt(s) this run: PypetkitError: nope"
    ]


async def test_empty_video_response_is_a_refusal(hass, tmp_path, caplog):
    """A download that lands no file counts as refused, once per run."""
    caplog.set_level(WARNING, logger=LOGGER.name)
    feeder = await _feeder(_eat_item(), _eat_item(event_id="evt2", mark="m2"))
    coordinator = _coordinator(
        hass, _client(feeder), tmp_path, **{CONF_FREE_TIER_VIDEO: True}
    )

    async def download_nothing(self, media, file_type):
        self.file_data = media

    with patch.object(DownloadDecryptMedia, "download_file", download_nothing):
        await coordinator._async_update_media_files([feeder.id])

    assert [message.removesuffix(ADVICE) for message in _messages(caplog)] == [
        "No video for 2 attempt(s) this run: no video in the response"
    ]


async def test_landed_video_is_not_a_refusal(hass, tmp_path, caplog):
    """A video that lands on disk logs no warning."""
    caplog.set_level(WARNING, logger=LOGGER.name)
    feeder = await _feeder(_eat_item())
    coordinator = _coordinator(
        hass, _client(feeder), tmp_path, **{CONF_FREE_TIER_VIDEO: True}
    )

    async def write_video(self, media, file_type):
        self.file_data = media
        file_path = await self.get_fpath(f"{media.device_id}_{media.timestamp}.mp4")
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_bytes(b"video")

    with patch.object(DownloadDecryptMedia, "download_file", write_video):
        await coordinator._async_update_media_files([feeder.id])

    assert not _messages(caplog)


async def test_refused_video_is_not_attempted_more_than_the_cap(hass, tmp_path):
    """A refused video is attempted up to the cap across runs, then skipped."""
    feeder = await _feeder(_eat_item())
    coordinator = _coordinator(
        hass, _client(feeder), tmp_path, **{CONF_FREE_TIER_VIDEO: True}
    )
    attempts = []

    async def download_nothing(self, media, file_type):
        self.file_data = media
        if media.video and MediaType.VIDEO in file_type:
            attempts.append(media.video)

    with patch.object(DownloadDecryptMedia, "download_file", download_nothing):
        for _ in range(FREE_TIER_VIDEO_MAX_ATTEMPTS + 1):
            await coordinator._async_update_media_files([feeder.id])

    assert attempts == [FEEDER_VIDEO_URL] * FREE_TIER_VIDEO_MAX_ATTEMPTS


async def test_image_lands_though_petkit_serves_no_video(hass, tmp_path, caplog):
    """The real download saves an entry's image when Petkit serves no video."""
    caplog.set_level(WARNING, logger=LOGGER.name)
    run, asked = await _attempting(hass, tmp_path, {})

    await run()

    assert asked == [FEEDER_VIDEO_URL]
    assert _files(tmp_path) == {"5_1700000000.jpg": IMAGE}
    assert _messages(caplog) == [NO_VIDEO_LINE]


async def test_unreached_cloud_leaves_the_video_its_attempts(hass, tmp_path):
    """A video Petkit could not be asked for is asked again once Petkit answers."""
    answers = {FEEDER_VIDEO_URL: PetkitTimeoutError}
    run, asked = await _attempting(hass, tmp_path, answers)
    for _ in range(FREE_TIER_VIDEO_MAX_ATTEMPTS):
        await run()
    answers[FEEDER_VIDEO_URL] = _SERVED[FEEDER_VIDEO_URL]

    await run()

    assert asked == [FEEDER_VIDEO_URL] * RUNS
    assert _files(tmp_path) == {
        "5_1700000000.jpg": IMAGE,
        "5_1700000000.mp4": VIDEO,
    }


async def test_refusing_cloud_is_asked_no_more_than_the_cap(hass, tmp_path):
    """A video Petkit keeps answering without a video is asked no more."""
    answers = {FEEDER_VIDEO_URL: _NO_VIDEO}
    run, asked = await _attempting(hass, tmp_path, answers)
    for _ in range(FREE_TIER_VIDEO_MAX_ATTEMPTS):
        await run()
    answers[FEEDER_VIDEO_URL] = _SERVED[FEEDER_VIDEO_URL]

    await run()

    assert asked == [FEEDER_VIDEO_URL] * FREE_TIER_VIDEO_MAX_ATTEMPTS
    assert _files(tmp_path) == {"5_1700000000.jpg": IMAGE}


async def test_warning_tells_an_unreached_cloud_from_a_refusal(hass, tmp_path, caplog):
    """The warning says whether Petkit answered without a video or was not asked."""
    caplog.set_level(WARNING, logger=LOGGER.name)
    answers = {FEEDER_VIDEO_URL: PetkitTimeoutError}
    run, _asked = await _attempting(hass, tmp_path, answers)
    await run()
    answers[FEEDER_VIDEO_URL] = _NO_VIDEO

    await run()

    assert [message.removesuffix(ADVICE) for message in _messages(caplog)] == [
        (
            "No video for 1 attempt(s) this run: not reached: PetkitTimeoutError: "
            f"Request to {FEEDER_VIDEO_URL} failed"
        ),
        "No video for 1 attempt(s) this run: no video in the response",
    ]


@pytest.mark.parametrize(
    ("answer", "refused"),
    [
        pytest.param(_Answer(body={"result": []}), True, id="empty video list"),
        pytest.param(
            _Answer(body={"result": [{"something": "else"}]}),
            True,
            id="no mediaApi",
        ),
        pytest.param(
            _Answer(body={"error": {"code": 703, "msg": "gone"}}),
            True,
            id="error body",
        ),
        pytest.param(_Answer(status=403, body="Forbidden"), True, id="HTTP 403"),
        pytest.param(_Answer(status=500, body="oops"), False, id="HTTP 500"),
        pytest.param(_Answer(status=503, body="busy"), False, id="HTTP 503"),
        pytest.param(
            _Answer(body={"error": {"code": 5, "msg": "expired"}}),
            False,
            id="session expired",
        ),
        pytest.param(PetkitTimeoutError, False, id="timeout"),
        pytest.param(PetkitServerBusyError, False, id="server busy"),
        pytest.param(PetkitSessionError, False, id="no session"),
        pytest.param(KeyError, False, id="unforeseen error"),
    ],
)
async def test_only_an_answer_without_video_spends_an_attempt(
    hass, tmp_path, answer, refused
):
    """Of what can happen to a video request, only Petkit's no costs an attempt."""
    answers = {FEEDER_VIDEO_URL: answer}
    run, asked = await _attempting(hass, tmp_path, answers)
    for _ in range(FREE_TIER_VIDEO_MAX_ATTEMPTS):
        await run()
    answers[FEEDER_VIDEO_URL] = _SERVED[FEEDER_VIDEO_URL]

    await run()

    # Petkit serves the video in the last run. A video out of attempts is
    # not asked for it.
    asks = FREE_TIER_VIDEO_MAX_ATTEMPTS + (0 if refused else 1)
    assert asked == [FEEDER_VIDEO_URL] * asks
    landed = {"5_1700000000.jpg": IMAGE}
    if not refused:
        landed["5_1700000000.mp4"] = VIDEO
    assert _files(tmp_path) == landed


@pytest.mark.parametrize(
    ("failing", "asks", "reason"),
    [
        pytest.param("img", 1, "not reached, the image failed first", id="image"),
        pytest.param(SEGMENT_URL, RUNS, "not reached", id="video segment"),
    ],
)
async def test_failed_fetch_costs_the_video_no_attempt(
    hass, tmp_path, caplog, failing, asks, reason
):
    """A connection drop fetching a file leaves the video's attempts as they were."""
    caplog.set_level(WARNING, logger=LOGGER.name)
    dropping = True

    def fetch(url: str) -> bytes:
        if dropping and url == failing:
            raise aiohttp.ClientOSError("connection reset")
        return _serve(url)

    served = {FEEDER_VIDEO_URL: _SERVED[FEEDER_VIDEO_URL]}
    run, asked = await _attempting(hass, tmp_path, served, fetch)
    for _ in range(FREE_TIER_VIDEO_MAX_ATTEMPTS):
        await run()
    dropping = False

    await run()

    assert asked == [FEEDER_VIDEO_URL] * asks
    assert _files(tmp_path) == {
        "5_1700000000.jpg": IMAGE,
        "5_1700000000.mp4": VIDEO,
    }
    warnings = _messages(caplog)
    assert len(warnings) == FREE_TIER_VIDEO_MAX_ATTEMPTS
    assert all(f"this run: {reason}: ClientOSError" in message for message in warnings)


async def test_entry_lacking_the_option_runs_with_it_off(hass, tmp_path):
    """An entry whose stored options lack the key runs with the option off."""
    client = _client(await _feeder(_eat_item()))
    for options in ({}, {MEDIA_SECTION: {CONF_MEDIA_PATH: str(tmp_path)}}):
        entry = MockConfigEntry(domain=DOMAIN, data={}, options=options)
        entry.runtime_data = SimpleNamespace(client=client)
        coordinator = PetkitMediaUpdateCoordinator(
            hass,
            LOGGER,
            "petkit_media_test",
            timedelta(minutes=15),
            entry,
            SimpleNamespace(current_devices=set()),
        )
        assert coordinator.free_tier_video is False


async def test_options_flow_defaults_the_option_off(hass, enable_custom_integrations):
    """The options form defaults the option to off and keeps a stored choice."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_USERNAME: "u"}, options={})
    entry.add_to_hass(hass)
    untouched = {MEDIA_SECTION: {}, BT_SECTION: {}, NOTIFICATION_SECTION: {}}

    async def submit_untouched() -> bool:
        """Submit the options form with every section left empty."""
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input=dict(untouched)
        )
        return result["type"] == FlowResultType.CREATE_ENTRY

    # An entry that lacks the key gets it stored as off.
    assert await submit_untouched()
    assert entry.options[MEDIA_SECTION][CONF_FREE_TIER_VIDEO] is False

    # A stored choice is served as the default the next time the form opens.
    hass.config_entries.async_update_entry(
        entry, options={MEDIA_SECTION: {CONF_FREE_TIER_VIDEO: True}}
    )
    assert await submit_untouched()
    assert entry.options[MEDIA_SECTION][CONF_FREE_TIER_VIDEO] is True


async def test_migrated_entry_gets_the_option_off(hass):
    """An entry migrated from an old schema version gets the key set to off."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USERNAME: "u"},
        version=7,
        options={MEDIA_SECTION: {CONF_MEDIA_PATH: DEFAULT_MEDIA_PATH}},
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry) is True

    assert entry.version == PetkitFlowHandler.VERSION
    assert entry.options[MEDIA_SECTION][CONF_FREE_TIER_VIDEO] is False


async def test_new_entry_starts_with_the_option_off(hass, enable_custom_integrations):
    """The initial config flow stores the option, off."""
    with (
        patch.object(
            PetkitFlowHandler, "_test_credentials", AsyncMock(return_value=None)
        ),
        patch.object(
            PetKitClient, "fetch_region_servers", AsyncMock(return_value=None)
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={
                CONF_USERNAME: "user@example.com",
                CONF_PASSWORD: "secret",
                ADVANCED_SECTION: {
                    CONF_REGION: CODE_TO_COUNTRY_DICT["US"],
                    CONF_TIME_ZONE: "UTC",
                },
            },
        )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["options"][MEDIA_SECTION][CONF_FREE_TIER_VIDEO] is False
