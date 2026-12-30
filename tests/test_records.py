"""Unit tests for the litter record helpers (no Home Assistant)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

from pypetkitapi import LitterRecord
import pytest

ROOT = Path(__file__).resolve().parents[1]
_RECORDS_PATH = ROOT / "custom_components" / "petkit" / "records.py"
_spec = importlib.util.spec_from_file_location("petkit_records", _RECORDS_PATH)
assert _spec and _spec.loader
_mod = importlib.util.module_from_spec(_spec)
sys.modules["petkit_records"] = _mod
_spec.loader.exec_module(_mod)

RecordTracker = _mod.RecordTracker
SEED_MARGIN = _mod.SEED_MARGIN
KEEP_SECONDS = _mod.KEEP_SECONDS
latest_record = _mod.latest_record
record_event_data = _mod.record_event_data
record_summary = _mod.record_summary
records_history = _mod.records_history

# Made-up values; the field names are the cloud's.
SECRET_FIELDS = {
    "aesKey": "SECRET-aes-key",
    "mediaApi": "https://example.invalid/SECRET-media",
    "preview": "https://example.invalid/SECRET-preview.jpg",
    "userId": "SECRET-user",
    "shitPictures": [{"shitPicture": "https://example.invalid/SECRET-p.jpg"}],
}


def _record(timestamp, event_type=10, pet_id=111, **extra):
    data = {
        "eventId": f"ev{event_type}-{timestamp}",
        "eventType": event_type,
        "enumEventType": "pet_out" if event_type == 10 else "clean_over",
        "petId": pet_id,
        "petName": "Mochi",
        "timestamp": timestamp,
        "relatedEvent": "made-up",
        "content": {
            "timeIn": timestamp - 90,
            "timeOut": timestamp,
            "petWeight": 4200,
        },
        "subContent": [
            {
                "eventId": f"sub{timestamp}",
                "eventType": 5,
                "enumEventType": "clean_over",
                "timestamp": timestamp + 60,
                "shitAesKey": "SECRET-shit-key",
                **SECRET_FIELDS,
            }
        ],
        **SECRET_FIELDS,
        **extra,
    }
    return LitterRecord(**data)


def test_summary_keeps_only_safe_fields():
    """Keys, signed URLs and the user id never leave the record."""
    summary = record_summary(_record(1_700_000_100))
    assert summary == {
        "timestamp": 1_700_000_100,
        "event_id": "ev10-1700000100",
        "event_type": 10,
        "enum_event_type": "pet_out",
        "related_event": "made-up",
        "pet_id": 111,
        "pet_name": "Mochi",
        "time_in": 1_700_000_010,
        "time_out": 1_700_000_100,
        "pet_weight": 4200,
        "sub_content": [
            {
                "timestamp": 1_700_000_160,
                "event_id": "sub1700000100",
                "event_type": 5,
                "enum_event_type": "clean_over",
            }
        ],
    }
    assert "SECRET" not in repr(summary)
    # Every secret field really was on the record and its sub-record.
    record = _record(1_700_000_100)
    assert "SECRET" in repr(record.model_dump())
    assert "SECRET" in repr(record.sub_content[0].model_dump())


def test_summary_of_empty_record():
    """A record with no fields gives an empty summary."""
    assert record_summary(LitterRecord()) == {}


def test_latest_record_does_not_rely_on_order():
    """The newest record is found whichever order the cloud uses."""
    oldest_first = [
        _record(100),
        _record(200),
        _record(300, event_type=5),
    ]
    for records in (oldest_first, list(reversed(oldest_first))):
        assert latest_record(records).timestamp == 300
        assert latest_record(records, event_type=10).timestamp == 200
    assert latest_record([], event_type=10) is None
    assert latest_record(None) is None
    assert latest_record([LitterRecord()]) is None


def test_history_is_newest_first_and_none_when_not_fetched():
    """History lists the newest first; records never fetched give None."""
    history = records_history([_record(100), _record(300), _record(200)])
    assert [r["timestamp"] for r in history["records"]] == [300, 200, 100]
    assert records_history([]) == {"records": []}
    assert records_history(None) is None


def test_history_reflects_a_reassigned_pet():
    """Nothing is cached, so a re-assigned pet shows at once."""
    records = [_record(100, pet_id=111)]
    assert records_history(records)["records"][0]["pet_id"] == 111
    records = [_record(100, pet_id=222)]
    assert records_history(records)["records"][0]["pet_id"] == 222


START = 1_700_000_000


def test_tracker_first_list_is_history():
    """Records listed at startup don't fire; later ones fire once, oldest first."""
    tracker = RecordTracker(START)
    assert tracker.new_records(None, START) == []
    assert tracker.new_records([_record(START - 100), _record(START - 50)], START) == []
    tracker_at_start = RecordTracker(START)
    at_start = _record(START)
    assert tracker_at_start.new_records([at_start], START) == [at_start]
    records = [_record(START + 20), _record(START - 100), _record(START + 10)]
    new = tracker.new_records(records, START + 30)
    assert [r.timestamp for r in new] == [START + 10, START + 20]
    assert tracker.new_records(records, START + 40) == []


def test_tracker_first_list_after_a_failed_fetch():
    """A visit between startup and the first good fetch still fires."""
    tracker = RecordTracker(START)
    assert tracker.new_records(None, START) == []
    new = tracker.new_records([_record(START - 100), _record(START + 30)], START + 60)
    assert [r.timestamp for r in new] == [START + 30]


def test_tracker_same_second_and_late_records():
    """Same-second and late (older) records each fire once."""
    tracker = RecordTracker(START)
    tracker.new_records([], START)
    visit = _record(START + 300)
    clean = _record(START + 300, event_type=5)
    assert tracker.new_records([visit], START + 310) == [visit]
    assert tracker.new_records([visit, clean], START + 320) == [clean]
    late = _record(START + 100)
    assert tracker.new_records([visit, clean, late], START + 330) == [late]
    assert tracker.new_records([visit, clean, late], START + 340) == []


def test_tracker_in_progress_visit_at_startup():
    """A record stamped shortly before startup fires; an older one does not."""
    tracker = RecordTracker(START)
    tracker.new_records([], START)
    recent = _record(START - SEED_MARGIN + 60)
    old = _record(START - SEED_MARGIN - 60)
    assert tracker.new_records([recent, old], START + 120) == [recent]


def test_tracker_forgets_old_records():
    """Records older than KEEP_SECONDS are dropped and never fire."""
    tracker = RecordTracker(START)
    tracker.new_records([_record(START + 10)], START + 10)
    later = START + KEEP_SECONDS + 100
    assert tracker.new_records([_record(START + 10)], later) == []
    assert tracker._seen == {}  # noqa: SLF001


def test_event_data():
    """The event carries the flat fields and the safe summary."""
    data = record_event_data(42, "Litter box", _record(1_700_000_100))
    assert data["device_id"] == 42
    assert data["device_name"] == "Litter box"
    assert data["device_type"] == "litter"
    assert data["event_type_id"] == 10
    assert data["enum_event_type"] == "pet_out"
    assert data["record_timestamp"] == 1_700_000_100
    assert data["pet_id"] == 111
    assert data["pet_name"] == "Mochi"
    assert data["pet_weight"] == 4200
    assert data["duration"] == 90
    assert data["record"] == record_summary(_record(1_700_000_100))
    assert "SECRET" not in repr(data)


def test_event_data_without_content():
    """A record without content still makes an event."""
    data = record_event_data(42, "Litter box", LitterRecord(timestamp=5))
    assert data["duration"] is None
    assert data["pet_weight"] is None
    assert data["record"] == {"timestamp": 5}


def test_tracker_keys_on_event_id():
    """A record whose time changes but keeps its event id is not reported again."""
    tracker = RecordTracker(START)
    tracker.new_records([], START)
    first = _record(START + 100)
    assert tracker.new_records([first], START + 110) == [first]
    moved = _record(START + 120, eventId=first.event_id)
    assert tracker.new_records([moved], START + 130) == []


def test_tracker_without_event_ids():
    """Records with no event id are told apart by time and type."""
    tracker = RecordTracker(START)
    tracker.new_records([], START)
    visit = _record(START + 100, eventId=None)
    clean = _record(START + 100, event_type=5, eventId=None)
    assert tracker.new_records([visit], START + 110) == [visit]
    assert tracker.new_records([visit, clean], START + 120) == [clean]


def test_tracker_cleaning_of_a_visit_that_dropped_off():
    """A camera box lists a visit's cleaning on its own once the visit is gone."""
    clean = {"eventId": "c1", "timestamp": 1160, "eventType": 5}
    visit = _record(1100, eventId="v1")
    cleaned = _record(1100, eventId="v1", subContent=[clean])
    tracker = RecordTracker(1000)
    assert tracker.new_records([], 1050) == []
    assert tracker.new_records([visit], 1110) == [visit]
    assert tracker.new_records([cleaned], 1200) == []
    alone = _record(1160, event_type=5, pet_id=None, eventId="c1")
    other = _record(5000, event_type=5, pet_id=None, eventId="c2")
    assert tracker.new_records([alone, other], 5010) == [other]


@pytest.mark.parametrize("stamped", [True, False])
def test_tracker_cleaning_of_a_visit_before_a_restart(stamped):
    """The visit is too old to be reported, its later cleaning is not."""
    start = 10_000
    visit_time, clean_time = start - SEED_MARGIN - 60, start - SEED_MARGIN + 60
    clean = {"eventId": "c1", "eventType": 5}
    if stamped:
        clean["timestamp"] = clean_time
    tracker = RecordTracker(start)
    tracker.new_records([_record(visit_time, eventId="v1", subContent=[clean])], start)
    alone = _record(clean_time, event_type=5, pet_id=None, eventId="c1")
    assert tracker.new_records([alone], start + 9000) == []
