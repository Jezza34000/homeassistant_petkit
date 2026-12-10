"""Litter box record helpers: safe projections and new-record detection.

Pure functions with no Home Assistant import, so they can be unit tested on
their own (see tests/test_records.py). Records are read by attribute, which
is how pypetkitapi exposes ``LitterRecord`` and its sub-records.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

# eventType of a pet's toilet visit in the litter box records.
EVENT_TYPE_PET_VISIT = 10

# A record that shows up after startup is reported if its time is no more
# than this before the integration started (or reloaded): a visit in progress
# at startup can carry its start time.
SEED_MARGIN = 600

# How long a reported record is remembered. Litter lists hold one day.
KEEP_SECONDS = 2 * 86400

# The only record fields exposed to the event bus and the state machine. The
# full record also holds the video/picture AES keys (``aesKey``,
# ``shitAesKey``), signed media and picture URLs (``mediaApi``, ``preview``,
# ``shitPictures``) and the account's ``userId``; none of those may leave the
# integration.
_RECORD_FIELDS = (
    "timestamp",
    "event_id",
    "event_type",
    "enum_event_type",
    "related_event",
    "pet_id",
    "pet_name",
)
_CONTENT_FIELDS = (
    "time_in",
    "time_out",
    "pet_weight",
    "start_time",
    "auto_clear",
    "error",
)
_SUB_RECORD_FIELDS = (
    "timestamp",
    "event_id",
    "event_type",
    "enum_event_type",
)


def _copy_fields(source: Any, fields: Iterable[str], target: dict[str, Any]) -> None:
    """Copy the named attributes that are not None into ``target``."""
    for field in fields:
        value = getattr(source, field, None)
        if value is not None:
            target[field] = value


def record_summary(record: Any) -> dict[str, Any]:
    """Return the safe fields of a litter record as a flat dict.

    ``time_in``, ``time_out`` and ``pet_weight`` come up from the record's
    ``content``; sub-records keep only their time and event type.
    """
    summary: dict[str, Any] = {}
    _copy_fields(record, _RECORD_FIELDS, summary)
    content = getattr(record, "content", None)
    if content is not None:
        _copy_fields(content, _CONTENT_FIELDS, summary)
    sub_records = []
    for sub in getattr(record, "sub_content", None) or []:
        sub_summary: dict[str, Any] = {}
        _copy_fields(sub, _SUB_RECORD_FIELDS, sub_summary)
        if sub_summary:
            sub_records.append(sub_summary)
    if sub_records:
        summary["sub_content"] = sub_records
    return summary


def timed_records(records: Iterable[Any] | None) -> list[Any]:
    """Return the records that carry a timestamp, oldest first.

    T3/T4 records arrive oldest first; other models may differ, so nothing
    here relies on the order they arrive in.
    """
    return sorted(
        (r for r in records or [] if getattr(r, "timestamp", None) is not None),
        key=lambda r: r.timestamp,
    )


def latest_record(
    records: Iterable[Any] | None, event_type: int | None = None
) -> Any | None:
    """Return the newest record, optionally only of one ``event_type``."""
    candidates = [
        r
        for r in timed_records(records)
        if event_type is None or getattr(r, "event_type", None) == event_type
    ]
    return candidates[-1] if candidates else None


def records_history(records: Iterable[Any] | None) -> dict[str, Any] | None:
    """Return today's records, newest first, as safe dicts for an attribute."""
    if records is None:
        return None
    return {"records": [record_summary(r) for r in reversed(timed_records(records))]}


def _record_key(record: Any) -> tuple[Any, ...]:
    """Identify a record: by its event id when it has one."""
    event_id = getattr(record, "event_id", None)
    if event_id:
        return ("event", event_id)
    return ("time", record.timestamp, record.event_type)


class RecordTracker:
    """Which litter records of one device have been seen.

    Records already listed on the first fetch are history, not news, so a
    restart does not replay the day. After that, every record not seen before
    is new, even two records in the same second or one the box uploads late
    with an older time, as long as it is stamped no more than ``SEED_MARGIN``
    before startup and within ``KEEP_SECONDS``.
    """

    def __init__(self, started: int) -> None:
        """Start tracking; ``started`` is when the integration started (epoch s)."""
        self._floor = started - SEED_MARGIN
        self._seeded = False
        self._seen: dict[tuple[Any, ...], int] = {}

    def new_records(self, records: Iterable[Any] | None, now: int) -> list[Any]:
        """Return the records not seen before, oldest first, and remember them.

        A list that was not fetched (None) changes nothing.
        """
        if records is None:
            return []
        timed = timed_records(records)
        floor = max(self._floor, now - KEEP_SECONDS)
        if self._seeded:
            new = [
                r
                for r in timed
                if r.timestamp >= floor and _record_key(r) not in self._seen
            ]
        else:
            # The first list: only records stamped after startup are news.
            new = [r for r in timed if r.timestamp >= self._floor + SEED_MARGIN]
            self._seeded = True
        for record in timed:
            self._seen[_record_key(record)] = record.timestamp
        self._seen = {k: ts for k, ts in self._seen.items() if ts >= floor}
        return new


def record_event_data(device_id: int, device_name: str, record: Any) -> dict[str, Any]:
    """Build the ``petkit_record_added`` event data for one record."""
    summary = record_summary(record)
    duration = None
    if "time_in" in summary and "time_out" in summary:
        duration = summary["time_out"] - summary["time_in"]
    return {
        "device_id": device_id,
        "device_name": device_name,
        "device_type": "litter",
        "enum_event_type": summary.get("enum_event_type"),
        "event_type_id": summary.get("event_type"),
        "record_timestamp": summary.get("timestamp"),
        "pet_name": summary.get("pet_name"),
        "pet_id": summary.get("pet_id"),
        "pet_weight": summary.get("pet_weight"),
        "duration": duration,
        "record": summary,
    }
