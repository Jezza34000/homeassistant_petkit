"""OpenPetBowl schedule helpers for Petkit dry feeders.

Cloud ``repeats`` stay 1=Sunday inside OEM helpers. ISO 1=Monday…7=Sunday is the
entity/card contract.

PetKit stores feeding plans in two shapes. "Shape A" (Fresh Element D1 and
Fresh Element Mini) is one weekly plan: a single meal list, a shared weekday
mask and a whole-plan ``suspended`` flag. "Shape B" (D3, D4, D4S, D4H, D4SH) is
seven per-day entries, each with its own meals and ``suspended`` flag.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

D4S = "d4s"
D4SH = "d4sh"
D4H = "d4h"
D3 = "d3"
D4 = "d4"
FEEDER = "feeder"
FEEDER_MINI = "feedermini"
DUAL_HOPPER_DEVICES = (D4S, D4SH)

# D1/Mini meal ids are allocated by the client from a local counter that
# starts here; the cloud does not issue them.
_MINI_PLAN_ITEM_ID_START = 100001
# Every meal editor in the app keeps meals at least five minutes apart.
_MIN_GAP_SECS = 300

_SHAPE_A_TYPES = {FEEDER, FEEDER_MINI}
# D1, Mini, D3 and D4 pause the whole plan with suspendFeed/restoreFeed. On
# D4S, D4H and D4SH the app has no whole-plan call: it marks every day
# ``suspended`` and saves the plan again, which ``set_plan_suspended`` does.
PER_DAY_PAUSE_TYPES = {D4S, D4H, D4SH}
# surplusControl skip is a ``state.result`` value, and it differs by family:
# the app reads 6 on D3 and 8 on D4sh/D4h.
_SURPLUS_RESULT_BY_TYPE = {D3: 6, D4SH: 8, D4H: 8}
# Results the app renders as dispensed for the D3-class families.
_DISPENSED_RESULTS = {0, 1, 2, 4, 5, 6, 9, 10, 11, 12, 13}
_GRAM_AMOUNT_TYPES = {D3}
# Families the app shows as a cup fraction rather than a portion count. Wire
# amounts are hundredths of a cup, so one portion is ``divisor / 100`` cup.
# The dual hoppers show bare portions and ignore ``factor`` for display.
_CUP_DISPLAY_TYPES = {FEEDER, FEEDER_MINI, D4, D4H}
_CUP_HUNDREDTHS = 100

# Wire ``amount`` is the displayed portion count times a per-family divisor
# (the app's editor reads it back as amount / divisor). D3 is grams
# and the dual hoppers are raw picker ticks, so neither scales. The card is fed
# display units and the conversion happens here, as it does in the app.
_AMOUNT_DIVISOR: dict[str, int] = {FEEDER: 20, FEEDER_MINI: 5}
_DEFAULT_D4_FACTOR = 10

_AMOUNT_BY_TYPE: dict[str, dict[str, int]] = {
    D3: {"min": 5, "max": 200, "step": 1},
    D4S: {"min": 0, "max": 10, "step": 1},
    D4SH: {"min": 0, "max": 10, "step": 1},
}

_DEFAULT_AMOUNT = {"min": 1, "max": 10, "step": 1}

CANONICAL_STATUSES = (
    "pending",
    "dispensed",
    "dispensing",
    "failed",
    "skipped",
    "disabled",
    "unknown",
)


def oem_weekday_to_iso(oem: int) -> int:
    """Convert PetKit weekday (1=Sunday) to ISO (1=Monday … 7=Sunday)."""
    if oem == 1:
        return 7
    return oem - 1


def iso_weekday_to_oem(iso: int) -> int:
    """Convert ISO weekday (1=Monday … 7=Sunday) to PetKit (1=Sunday)."""
    if iso == 7:
        return 1
    return iso + 1


def parse_oem_repeats(repeats: Any) -> list[int]:
    """Return sorted unique OEM weekday ints from csv or a single int."""
    if repeats is None or repeats == "":
        return [1, 2, 3, 4, 5, 6, 7]
    if isinstance(repeats, int):
        return [repeats] if 1 <= repeats <= 7 else []
    parts: list[int] = []
    for token in str(repeats).split(","):
        token = token.strip()
        if not token:
            continue
        try:
            value = int(token)
        except ValueError:
            continue
        if 1 <= value <= 7:
            parts.append(value)
    return sorted(set(parts))


def feeder_device_type(feeder: Any) -> str:
    """Return lowercase PetKit prefix for this feeder."""
    nfo = getattr(feeder, "device_nfo", None)
    raw = getattr(nfo, "device_type", None) if nfo is not None else None
    return str(raw or "").lower()


def is_dual_hopper(feeder: Any) -> bool:
    """True for D4s / D4sh dual hoppers."""
    return feeder_device_type(feeder) in DUAL_HOPPER_DEVICES


def is_shape_a(feeder: Any) -> bool:
    """True for shared-mask FeederPlan families (D1 / Mini)."""
    return feeder_device_type(feeder) in _SHAPE_A_TYPES


def _amount_divisor(feeder: Any, device_type: str) -> int:
    """Portion size in wire units, or 1 when the family sends raw values."""
    if device_type in (D4, D4H):
        settings = getattr(feeder, "settings", None)
        factor = _coerce_int(getattr(settings, "factor", None), 0)
        return factor or _DEFAULT_D4_FACTOR
    return _AMOUNT_DIVISOR.get(device_type, 1)


def amount_config_for_feeder(feeder: Any) -> dict[str, Any]:
    """Amount bounds in the units the app shows the user."""
    device_type = feeder_device_type(feeder)
    amount = dict(_AMOUNT_BY_TYPE.get(device_type, _DEFAULT_AMOUNT))
    amount["unit"] = "g" if device_type in _GRAM_AMOUNT_TYPES else "portions"
    if device_type in _CUP_DISPLAY_TYPES:
        # Same shape as the card's ``alternate_unit`` option; YAML overrides it.
        divisor = _amount_divisor(feeder, device_type)
        amount["alternate_unit"] = {
            "unit_of_measurement": "cup",
            "conversion_factor": divisor / _CUP_HUNDREDTHS,
        }
    return amount


def _to_display_amount(value: Any, divisor: int) -> int:
    """Wire units -> portions, the way the editors read the value back."""
    return _coerce_int(value, 0) // divisor if divisor > 1 else _coerce_int(value, 0)


def _to_wire_amount(value: Any, divisor: int) -> int:
    """Portions -> wire units, the way the scale pickers emit them."""
    return _coerce_int(value, 0) * divisor


def capabilities_for_feeder(feeder: Any) -> dict[str, Any]:
    """Build the OpenPetBowl capabilities object for this family."""
    device_type = feeder_device_type(feeder)
    compartments = 2 if device_type in DUAL_HOPPER_DEVICES else 1
    amount = amount_config_for_feeder(feeder)
    actions: dict[str, str] = {
        "set": "petkit.set_feeding_schedule",
        "add": "petkit.add_feeding_schedule_entry",
        "edit": "petkit.edit_feeding_schedule_entry",
        "remove": "petkit.remove_feeding_schedule_entry",
        "skip_today": "petkit.skip_scheduled_feed",
        "unskip_today": "petkit.restore_scheduled_feed",
    }
    caps: dict[str, Any] = {
        "compartments": compartments,
        "amount": amount,
        "weekly": device_type not in _SHAPE_A_TYPES,
        "today_skip": True,
        # Every family can pause the whole plan; see PER_DAY_PAUSE_TYPES.
        "global_toggle": True,
        # Every meal editor in the app refuses an empty name.
        "labels": {"required": True},
        "actions": actions,
    }
    return caps


def _item_attr(item: Any, name: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)


def _coerce_int(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _item_values(item: Any, dual: bool, divisor: int = 1) -> list[int]:
    """Displayed amounts for one meal. Dual hoppers never scale."""
    if dual:
        return [
            _coerce_int(_item_attr(item, "amount1"), 0),
            _coerce_int(_item_attr(item, "amount2"), 0),
        ]
    return [_to_display_amount(_item_attr(item, "amount"), divisor)]


def _item_key(item: Any) -> str:
    """Group meals by time, never by ``id``.

    The app keys a meal by (day, time) and forbids duplicate times within a
    day. Item ids are not a per-meal identity: the copy-to-other-days screen
    clones them verbatim, and they are only rewritten when 0, so they go stale
    as soon as a copied meal's time is edited.
    """
    return str(_coerce_int(_item_attr(item, "time"), 0))


def _ids_by_key(days: list[dict[str, Any]]) -> dict[str, int]:
    """Server-assigned ids of the meals already in the plan, keyed by time."""
    out: dict[str, int] = {}
    for day in days:
        for item in day.get("items") or []:
            item_id = _coerce_int(_item_attr(item, "id"), 0)
            if item_id:
                out.setdefault(_item_key(item), item_id)
    return out


def _serialize_item(item: Any) -> dict[str, Any]:
    return {
        "time": _coerce_int(_item_attr(item, "time"), 0),
        "name": _item_attr(item, "name", None),
        "amount": _item_attr(item, "amount", None),
        "amount1": _item_attr(item, "amount1", None),
        "amount2": _item_attr(item, "amount2", None),
        "id": _item_attr(item, "id", None),
        "deviceId": _item_attr(item, "device_id", _item_attr(item, "deviceId", 0)),
        "deviceType": _item_attr(
            item, "device_type", _item_attr(item, "deviceType", 0)
        ),
        "petAmount": _item_attr(item, "pet_amount", _item_attr(item, "petAmount", []))
        or [],
    }


_NATIVE_BY_SRC = {
    1: "dispensed_schedule",
    2: "dispensed_remote",
    3: "dispensed_remote",
    4: "dispensed_local",
}


def _state_attr(state: Any, snake: str, camel: str) -> Any:
    return _item_attr(state, snake, _item_attr(state, camel))


def _real_amount(state: Any) -> int:
    """Food actually dispensed, across both hoppers."""
    return sum(
        _coerce_int(_state_attr(state, snake, camel), 0)
        for snake, camel in (
            ("real_amount", "realAmount"),
            ("real_amount1", "realAmount1"),
            ("real_amount2", "realAmount2"),
        )
    )


def _shape_a_status(state: Any, src: int) -> tuple[str, str | None]:
    """D1/Mini have no ``result``: success is an empty errCode plus a completedAt.

    errCode is a string on these families ("ia-1", "em-1"), and manual-offline
    meals (src 4) report no completedAt.
    """
    err = _state_attr(state, "err_code", "errCode")
    if err is not None and str(err).strip() not in ("", "0"):
        return "failed", "error"
    completed = _state_attr(state, "completed_at", "completedAt")
    if (completed is not None and str(completed).strip()) or src == 4:
        return "dispensed", _NATIVE_BY_SRC.get(src, "dispensed_schedule")
    return "pending", None


def _d3_class_status(state: Any, src: int, device_type: str) -> tuple[str, str | None]:
    """D3/D4-class meals are classified by ``state.result``, not errCode."""
    result = _coerce_int(_state_attr(state, "result", "result"), -1)
    surplus = _SURPLUS_RESULT_BY_TYPE.get(device_type)
    if surplus is not None and result == surplus:
        return "skipped", "surplus_skipped"
    if result == 7:
        return "skipped", "cancelled"
    if result in _DISPENSED_RESULTS and _real_amount(state) > 0:
        return "dispensed", _NATIVE_BY_SRC.get(src, "dispensed_schedule")
    return "failed", "error"


def _status_from_record(
    item: Any, now_secs: int, *, device_type: str = ""
) -> tuple[str, str | None]:
    """Return (canonical_status, native_status) from a daily feed record item."""
    status_val = _coerce_int(_item_attr(item, "status"), 0)
    src = _coerce_int(_item_attr(item, "src"), 0)
    time_sec = _coerce_int(_item_attr(item, "time"), 0)
    state = _item_attr(item, "state", None)

    if status_val == 3:
        return "dispensing", None
    if status_val == 1:
        return "skipped", "cancelled"
    if status_val == 2:
        # Overdue today; the app shows it as "not started", resumes tomorrow.
        return "unknown", "past_unknown"

    if state is None:
        if time_sec < now_secs:
            return "unknown", "past_unknown"
        return "pending", None

    if device_type in _SHAPE_A_TYPES:
        return _shape_a_status(state, src)
    return _d3_class_status(state, src, device_type)


def _today_record_status_by_time(
    feeder: Any,
) -> dict[int, tuple[str, str | None, str | None]]:
    """Map seconds-since-midnight → (status, native_status, daily_id)."""
    out: dict[int, tuple[str, str | None, str | None]] = {}
    records = getattr(feeder, "device_records", None)
    feed = getattr(records, "feed", None) if records is not None else None
    if not feed:
        return out
    device_type = feeder_device_type(feeder)
    now_secs = _seconds_of_day(device_now(feeder))
    for block in feed:
        for item in getattr(block, "items", None) or []:
            time_sec = _coerce_int(_item_attr(item, "time"), -1)
            if time_sec < 0:
                continue
            status, native = _status_from_record(
                item, now_secs, device_type=device_type
            )
            daily_id = _item_attr(item, "id", None)
            out[time_sec] = (
                status,
                native,
                None if daily_id is None else str(daily_id),
            )
    return out


def manual_feeds_today(feeder: Any) -> list[dict[str, Any]] | None:
    """Today's completed feeds that were not part of the feeding plan."""
    feed = getattr(getattr(feeder, "device_records", None), "feed", None)
    if feed is None:
        return None
    now = device_now(feeder)
    today = int(now.strftime("%Y%m%d"))
    device_type = feeder_device_type(feeder)
    sources = {"dispensed_local": "feeder", "dispensed_remote": "app"}
    feeds = []
    for block in feed:
        if _coerce_int(getattr(block, "day", None), -1) != today:
            continue
        for item in getattr(block, "items", None) or []:
            _, native = _status_from_record(
                item, _seconds_of_day(now), device_type=device_type
            )
            if native not in sources:
                continue
            minutes, seconds = divmod(_coerce_int(_item_attr(item, "time"), 0), 60)
            hours, minutes = divmod(minutes, 60)
            feeds.append(
                {
                    "time": f"{hours:02}:{minutes:02}:{seconds:02}",
                    "amount": _real_amount(_item_attr(item, "state")),
                    "source": sources[native],
                }
            )
    return feeds


def device_now(feeder: Any) -> datetime:
    """The current time where the feeder stands.

    The cloud reports the device's zone name as ``locale`` and its UTC offset
    in hours as ``timezone``; the app judges "today" and "already passed" by
    that clock, not the phone's. The offset can be stale after a daylight
    saving change, so the name wins. Falls back to the local clock when both
    are missing.
    """
    try:
        return datetime.now(ZoneInfo(getattr(feeder, "locale", None)))
    except (KeyError, OSError, TypeError, ValueError):
        pass
    offset = getattr(feeder, "timezone", None)
    try:
        hours = float(offset)
    except (TypeError, ValueError):
        return datetime.now()
    return datetime.now(timezone(timedelta(hours=hours)))


def _seconds_of_day(moment: datetime) -> int:
    return moment.hour * 3600 + moment.minute * 60 + moment.second


def find_scheduled_feed(feeder: Any, day: int, seconds: int) -> Any | None:
    """Find the feeding-plan entry scheduled at ``seconds`` on ``day`` (YYYYMMDD).

    Reads the feeder's daily records, which is where the app takes the id it
    sends to removeDailyFeed/restoreDailyFeed. Manual feeds are ignored:
    only src 1 (feeding plan) can be skipped or restored.
    """
    records = getattr(feeder, "device_records", None)
    for record_day in getattr(records, "feed", None) or []:
        if _coerce_int(getattr(record_day, "day", None), -1) != day:
            continue
        for item in getattr(record_day, "items", None) or []:
            if (
                _coerce_int(_item_attr(item, "src"), 0) == 1
                and _coerce_int(_item_attr(item, "time"), -1) == seconds
            ):
                return item
    return None


def scheduled_feed_refusal(item: Any, *, skip: bool, now_secs: int) -> str | None:
    """Why today's meal cannot be skipped or restored right now, or None.

    Mirrors when the app hides its skip checkbox: once the meal is dispensing
    (status 3), was carried over because it never started (status 2), has a
    result, or its time has passed on the device's clock. ``now_secs`` is the
    device-local time of day.
    """
    status = _coerce_int(_item_attr(item, "status"), 0)
    if status == 3:
        return "is being dispensed"
    if status == 2:
        return "did not start and has been moved to tomorrow"
    if _item_attr(item, "state", None) is not None:
        return "has already run"
    if _coerce_int(_item_attr(item, "time"), 0) < now_secs:
        return "has already passed"
    if skip and status == 1:
        return "is already skipped"
    if not skip and status != 1:
        return "is not skipped"
    return None


def feeding_plan_state(feeder: Any) -> int | None:
    """1 while the feeding plan runs, 0 once it is suspended, None without a plan.

    None keeps the switch from being created for a feeder that reports no
    plan at all. D1 and Mini carry no multi_feed_item; their plan comes from
    POST {prefix}/feed, which the library attaches as ``feed_plan``.
    """
    multi = getattr(feeder, "multi_feed_item", None)
    has_days = multi is not None and bool(getattr(multi, "feed_daily_list", None))
    if getattr(feeder, "feed_plan", None) is None and not has_days:
        return None
    return int(is_feeding_plan_enabled(feeder))


def is_feeding_plan_enabled(feeder: Any) -> bool:
    """True when the recurring plan is not globally suspended."""
    plan = getattr(feeder, "feed_plan", None)
    if plan is not None:
        days = getattr(plan, "feed_daily_list", None)
        if days:
            return not all(_coerce_int(getattr(d, "suspended", 0), 0) for d in days)
        return _coerce_int(getattr(plan, "suspended", 0), 0) == 0
    multi = getattr(feeder, "multi_feed_item", None)
    days = getattr(multi, "feed_daily_list", None) if multi is not None else None
    if days:
        return not all(_coerce_int(getattr(d, "suspended", 0), 0) for d in days)
    return True


def _days_from_feed_plan(plan: Any) -> list[dict[str, Any]] | None:
    if plan is None:
        return None
    days = getattr(plan, "feed_daily_list", None)
    if days is not None:
        out = []
        for day in days:
            items = [_serialize_item(it) for it in getattr(day, "items", None) or []]
            out.append(
                {
                    "repeats": getattr(day, "repeats", None),
                    "suspended": getattr(day, "suspended", 0),
                    "count": len(items),
                    "items": items,
                }
            )
        return out
    items_raw = getattr(plan, "items", None)
    if items_raw is None:
        return None
    items = [_serialize_item(it) for it in items_raw]
    mask = set(parse_oem_repeats(getattr(plan, "repeats", None)))
    suspended = _coerce_int(getattr(plan, "suspended", 0), 0)
    # Days outside the mask carry an empty ``repeats`` so the mask can be read
    # back from the days alone, even when the plan holds no meals yet.
    out = []
    for oem in range(1, 8):
        if oem in mask:
            out.append(
                {
                    "repeats": oem,
                    "suspended": suspended,
                    "count": len(items),
                    "items": [dict(it) for it in items],
                }
            )
        else:
            out.append({"repeats": "", "suspended": suspended, "count": 0, "items": []})
    return out


def _fallback_schedule_pairs(feeder: Any) -> list[tuple[int, int]]:
    """Last-resort slots from feedTimes / records (utils), or empty when standalone."""
    try:
        from .utils import resolve_feed_schedule_pairs
    except ImportError:
        return []
    return resolve_feed_schedule_pairs(feeder)


def oem_days_from_feed_plan(feeder: Any) -> list[dict[str, Any]] | None:
    """Return OEM days from GET ``feed`` if the library attached ``feed_plan``."""
    return _days_from_feed_plan(getattr(feeder, "feed_plan", None))


def feed_daily_list_from_feeder(feeder: Any) -> list[dict[str, Any]]:
    """OEM 7-day list (repeats 1=Sunday) from GET feed, else existing fallbacks."""
    days = oem_days_from_feed_plan(feeder)
    if days is not None:
        return days

    multi = getattr(feeder, "multi_feed_item", None)
    if multi is not None and getattr(multi, "feed_daily_list", None) is not None:
        out = []
        for day in multi.feed_daily_list:
            items = [_serialize_item(it) for it in day.items or []]
            out.append(
                {
                    "repeats": getattr(day, "repeats", None),
                    "suspended": getattr(day, "suspended", 0),
                    "count": len(items),
                    "items": items,
                }
            )
        return out

    pairs = _fallback_schedule_pairs(feeder)
    if not pairs:
        return [
            {"repeats": oem, "suspended": 0, "count": 0, "items": []}
            for oem in range(1, 8)
        ]
    synth = [
        {"time": t_sec, "name": None, "amount": amt, "id": str(t_sec)}
        for t_sec, amt in pairs
    ]
    return [
        {
            "repeats": oem,
            "suspended": 0,
            "count": len(synth),
            "items": [dict(it) for it in synth],
        }
        for oem in range(1, 8)
    ]


def _group_items_by_key(
    days: list[dict[str, Any]], dual: bool, divisor: int
) -> dict[str, dict[str, Any]]:
    """Merge the per-day copies of each meal into one group with its OEM days."""
    groups: dict[str, dict[str, Any]] = {}
    for day in days:
        oem_days = parse_oem_repeats(day.get("repeats"))
        day_suspended = _coerce_int(day.get("suspended"), 0) == 1
        for item in day.get("items") or []:
            time_sec = _coerce_int(item.get("time"), 0)
            name = (item.get("name") or "") or ""
            values = _item_values(item, dual, divisor)
            key = _item_key(item)
            group = groups.get(key)
            if group is None:
                group = {
                    "key": key,
                    "hour": time_sec // 3600,
                    "minute": (time_sec % 3600) // 60,
                    "values": values,
                    "label": name,
                    "oem_days": set(),
                    "suspended": True,
                }
                groups[key] = group
            if not day_suspended:
                group["suspended"] = False
            group["oem_days"].update(oem_days)
    return groups


def _row_status(
    plan_enabled: bool, suspended: bool, rec: tuple[str, str | None] | None
) -> tuple[str, str | None]:
    """Status for a row: disabled, today's record status, or pending."""
    if not plan_enabled or suspended:
        return "disabled", None
    if rec:
        return rec[0], rec[1]
    return "pending", None


def flatten_schedule(feeder: Any) -> list[dict[str, Any]]:
    """Flatten OEM plan days into OpenPetBowl rows (ISO weekdays)."""
    dual = is_dual_hopper(feeder)
    divisor = _amount_divisor(feeder, feeder_device_type(feeder))
    days = feed_daily_list_from_feeder(feeder)
    status_by_time = _today_record_status_by_time(feeder)
    today_iso = device_now(feeder).isoweekday()
    plan_enabled = is_feeding_plan_enabled(feeder)
    groups = _group_items_by_key(days, dual, divisor)

    rows: list[dict[str, Any]] = []
    for group in groups.values():
        iso_days = sorted(oem_weekday_to_iso(o) for o in group["oem_days"])
        time_sec = group["hour"] * 3600 + group["minute"] * 60
        status, native = _row_status(
            plan_enabled, group["suspended"], status_by_time.get(time_sec)
        )
        # D1/Mini: the card has no per-meal weekday UI, because the app has
        # none either — the mask is one plan-level Repeat control. Rows carry no
        # weekdays, but ``today`` still reports whether the plan runs today, so
        # skip-today is not offered on a day the meal will not fire.
        row_weekdays = None if is_shape_a(feeder) else iso_days
        rows.append(
            {
                "key": group["key"],
                "hour": group["hour"],
                "minute": group["minute"],
                "values": group["values"],
                "weekdays": row_weekdays,
                "label": group["label"],
                "status": status,
                "native_status": native,
                "enabled": not group["suspended"] and plan_enabled,
                "today": today_iso in iso_days,
                "readonly": False,
            }
        )
    rows.sort(key=lambda r: (r["hour"], r["minute"], r["key"]))
    return rows


def plan_weekdays_iso(feeder: Any) -> list[int] | None:
    """ISO weekdays of the D1/Mini plan-level mask, or None if not Shape A.

    Provider-specific, deliberately outside the OpenPetBowl contract: the app
    edits this as one Repeat control covering every meal, and there is no
    per-meal equivalent to map it onto. Exposed so automations and other
    clients can read and set it; the card ignores it.
    """
    if not is_shape_a(feeder):
        return None
    _items, mask, _suspended = _shape_a_items_and_mask(
        feed_daily_list_from_feeder(feeder)
    )
    if not mask:
        return None
    return sorted(oem_weekday_to_iso(oem) for oem in mask)


def set_plan_weekdays(feeder: Any, weekdays: list[int]) -> str:
    """Validate an ISO weekday list and return the OEM csv the cloud wants."""
    if not is_shape_a(feeder):
        raise ValueError(
            "only the D1 and Mini have a plan-level weekday mask; on this "
            "family set weekdays per meal instead"
        )
    mask = sorted({iso_weekday_to_oem(int(iso)) for iso in weekdays})
    if not mask:
        raise ValueError("weekdays must name at least one day")
    return ",".join(str(oem) for oem in mask)


def get_openpetbowl_attributes(feeder: Any) -> dict[str, Any]:
    """Attributes for the feeding-plan entity (no marker)."""
    attributes: dict[str, Any] = {
        "device_id": getattr(feeder, "id", None),
        "capabilities": capabilities_for_feeder(feeder),
        "schedule": flatten_schedule(feeder),
    }
    plan_weekdays = plan_weekdays_iso(feeder)
    if plan_weekdays is not None:
        attributes["plan_weekdays"] = plan_weekdays
    return attributes


def set_plan_suspended(feeder: Any, suspended: bool) -> list[dict[str, Any]]:
    """The current plan with every day paused or resumed, ready to save.

    This is the whole-plan pause on D4S, D4H and D4SH, which have no
    suspendFeed/restoreFeed in the app: it flips ``suspended`` on all seven
    days and saves the plan again.
    """
    days = feed_daily_list_from_feeder(feeder)
    dual = is_dual_hopper(feeder)
    flag = 1 if suspended else 0
    for day in days:
        day["suspended"] = flag
        _finalize_day(day, dual)
    return days


def _empty_oem_week() -> list[dict[str, Any]]:
    return [
        {"repeats": str(oem), "suspended": 0, "count": 0, "items": []}
        for oem in range(1, 8)
    ]


def _item_from_row(
    row: dict[str, Any],
    dual: bool,
    *,
    item_id: int | None = None,
    divisor: int = 1,
) -> dict[str, Any]:
    """One OEM meal item. ``id`` 0 means "new" — the library rewrites it."""
    time_sec = int(row["hour"]) * 3600 + int(row["minute"]) * 60
    values = list(row.get("values") or [])
    item: dict[str, Any] = {
        "time": time_sec,
        "name": row.get("label") or "",
        "petAmount": row.get("petAmount") or [],
        "id": item_id or 0,
    }
    if dual:
        item["amount"] = 0
        item["amount1"] = int(values[0]) if len(values) > 0 else 0
        item["amount2"] = int(values[1]) if len(values) > 1 else 0
    else:
        item["amount"] = _to_wire_amount(values[0], divisor) if len(values) > 0 else 0
        item["amount1"] = 0
        item["amount2"] = 0
    return item


def schedule_to_feed_daily_list(
    schedule: list[dict[str, Any]],
    feeder: Any,
    previous: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Convert OpenPetBowl ISO rows into OEM 7-day feedDailyList."""
    dual = is_dual_hopper(feeder)
    divisor = _amount_divisor(feeder, feeder_device_type(feeder))
    prev = previous if previous is not None else feed_daily_list_from_feeder(feeder)
    known_ids = _ids_by_key(prev)
    if is_shape_a(feeder):
        _ignored, mask, suspended = _shape_a_items_and_mask(prev)
        items = [
            _item_from_row(
                row,
                dual,
                item_id=known_ids.get(str(row.get("key"))),
                divisor=divisor,
            )
            for row in schedule
        ]
        if not mask:
            mask = {1, 2, 3, 4, 5, 6, 7}
        return _expand_shape_a_days(items, mask, suspended)

    days = _empty_oem_week()
    if previous:
        _carry_suspended(days, previous)

    for row in schedule:
        iso_days = row.get("weekdays") or [1, 2, 3, 4, 5, 6, 7]
        item = _item_from_row(
            row, dual, item_id=known_ids.get(str(row.get("key"))), divisor=divisor
        )
        for iso in iso_days:
            oem = iso_weekday_to_oem(int(iso))
            day = days[oem - 1]
            day["items"].append(dict(item))
    for day in days:
        _finalize_day(day, dual)
    return days


def _carry_suspended(
    days: list[dict[str, Any]], previous: list[dict[str, Any]]
) -> None:
    """Copy each weekday's suspended flag from the previous plan."""
    by_oem = {}
    for day in previous:
        for oem in parse_oem_repeats(day.get("repeats")):
            by_oem[oem] = day
    for oem, prev_day in by_oem.items():
        if 1 <= oem <= 7:
            days[oem - 1]["suspended"] = _coerce_int(prev_day.get("suspended"), 0)


def _finalize_day(day: dict[str, Any], dual: bool) -> None:
    """Sort a day's items and recompute its count and totals."""
    items = day["items"]
    items.sort(key=lambda it: it.get("time") or 0)
    day["count"] = len(items)

    def total(field: str) -> int:
        return sum(_coerce_int(it.get(field), 0) for it in items)

    if dual:
        day["totalAmount"] = 0
        day["totalAmount1"] = total("amount1")
        day["totalAmount2"] = total("amount2")
    else:
        day["totalAmount"] = total("amount")
        day["totalAmount1"] = 0
        day["totalAmount2"] = 0


def _next_mini_id(days: list[dict[str, Any]]) -> int:
    max_id = _MINI_PLAN_ITEM_ID_START - 1
    for day in days:
        for item in day.get("items") or []:
            try:
                max_id = max(max_id, int(item.get("id") or 0))
            except (TypeError, ValueError):
                continue
    return max(max_id + 1, _MINI_PLAN_ITEM_ID_START)


def _existing_times(
    days: list[dict[str, Any]], oem_want: set[int], skip_key: str | None
) -> list[int]:
    """Times of meals on any of ``oem_want`` days, minus the one being edited."""
    times: list[int] = []
    for day in days:
        if not set(parse_oem_repeats(day.get("repeats"))).intersection(oem_want):
            continue
        for item in day.get("items") or []:
            if skip_key is not None and _item_key(item) == str(skip_key):
                continue
            times.append(_coerce_int(item.get("time"), 0))
    return times


def validate_row(
    feeder: Any,
    days: list[dict[str, Any]],
    hour: int,
    minute: int,
    values: list[int],
    weekdays: list[int],
    *,
    skip_key: str | None = None,
    label: str | None = None,
) -> None:
    """Apply the app's meal checks to one new or edited row.

    Every family's editor refuses an empty name, a zero amount, a time another
    meal on the same day already uses, and a time within five minutes of one.
    Only the meal being saved is checked against the others, as the app does.
    """
    caps = capabilities_for_feeder(feeder)
    if len(values) != caps["compartments"]:
        raise ValueError(
            f"values length {len(values)} does not match compartments "
            f"{caps['compartments']}"
        )
    if not (label or "").strip():
        raise ValueError("a meal needs a name")
    if all(_coerce_int(v, 0) <= 0 for v in values):
        raise ValueError("a meal needs an amount above zero")
    time_sec = hour * 3600 + minute * 60
    iso_days = weekdays or [1, 2, 3, 4, 5, 6, 7]
    oem_want = {iso_weekday_to_oem(i) for i in iso_days}
    existing_times = _existing_times(days, oem_want, skip_key)
    if time_sec in existing_times:
        raise ValueError("duplicate hour+minute on the same weekday set")
    if any(abs(other - time_sec) < _MIN_GAP_SECS for other in existing_times):
        raise ValueError("meals must be at least 300 seconds apart")


def _shape_a_items_and_mask(
    days: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], set[int], int]:
    """Deduplicate Shape A items, and collect the mask and the pause flag.

    The mask comes from the days that carry a ``repeats`` value, so it survives
    a plan with no meals in it. Days outside the mask carry an empty one.
    """
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    mask: set[int] = set()
    suspended = 0
    for day in days:
        raw = day.get("repeats")
        if raw not in (None, ""):
            mask.update(parse_oem_repeats(raw))
        if _coerce_int(day.get("suspended"), 0):
            suspended = 1
        for item in day.get("items") or []:
            key = _item_key(item)
            if key in seen:
                continue
            seen.add(key)
            items.append(dict(item))
    return items, mask, suspended


def add_schedule_entry(
    feeder: Any,
    hour: int,
    minute: int,
    values: list[int],
    weekdays: list[int] | None = None,
    label: str | None = None,
) -> list[dict[str, Any]]:
    """Merge one new row into the current OEM plan."""
    days = feed_daily_list_from_feeder(feeder)
    iso_days = weekdays or [1, 2, 3, 4, 5, 6, 7]
    if is_shape_a(feeder):
        _existing_items, existing_oem, _susp = _shape_a_items_and_mask(days)
        if existing_oem:
            iso_days = [oem_weekday_to_iso(o) for o in existing_oem]
    validate_row(feeder, days, hour, minute, values, iso_days, label=label)
    dual = is_dual_hopper(feeder)
    allocate = _next_mini_id(days) if is_shape_a(feeder) else None
    item = _item_from_row(
        {"hour": hour, "minute": minute, "values": values, "label": label or ""},
        dual,
        item_id=allocate,
        divisor=_amount_divisor(feeder, feeder_device_type(feeder)),
    )
    oem_want = {iso_weekday_to_oem(i) for i in iso_days}
    if is_shape_a(feeder):
        existing_items, existing_oem, suspended = _shape_a_items_and_mask(days)
        existing_items.append(dict(item))
        # One meal list × one weekday mask. New meals join the plan; they
        # cannot introduce a different day set.
        mask = existing_oem or oem_want
        return _expand_shape_a_days(existing_items, mask, suspended)
    for day in days:
        oem = parse_oem_repeats(day.get("repeats"))
        if oem and oem[0] in oem_want:
            day["items"].append(dict(item))
            day["count"] = len(day["items"])
    return days


def _expand_shape_a_days(
    items: list[dict[str, Any]], oem_mask: set[int], suspended: int = 0
) -> list[dict[str, Any]]:
    """One meal list × weekday mask expanded to 7 OEM days.

    A day outside the mask carries an EMPTY ``repeats``; the library rebuilds the
    plan mask from the days that have one, so clearing every meal still preserves
    it. Encoding "not in the mask" as ``suspended`` would collide with the
    whole-plan pause, which is a separate flag on the same save.
    """
    out: list[dict[str, Any]] = []
    for oem in range(1, 8):
        if oem in oem_mask:
            copied = [dict(it) for it in items]
            out.append(
                {
                    "repeats": str(oem),
                    "suspended": suspended,
                    "count": len(copied),
                    "items": copied,
                }
            )
        else:
            out.append({"repeats": "", "suspended": suspended, "count": 0, "items": []})
    return out


def edit_schedule_entry(
    feeder: Any,
    key: str,
    hour: int,
    minute: int,
    values: list[int],
    weekdays: list[int] | None = None,
    label: str | None = None,
) -> list[dict[str, Any]]:
    """Patch the matching row then rewrite the OEM plan."""
    days = feed_daily_list_from_feeder(feeder)
    iso_days = weekdays or [1, 2, 3, 4, 5, 6, 7]
    if is_shape_a(feeder) and weekdays is None:
        _items, existing_oem, _susp = _shape_a_items_and_mask(days)
        if existing_oem:
            iso_days = [oem_weekday_to_iso(o) for o in existing_oem]
    validate_row(
        feeder, days, hour, minute, values, iso_days, skip_key=key, label=label
    )
    dual = is_dual_hopper(feeder)
    # Keep the server id of the meal being edited; only its fields change.
    new_item = _item_from_row(
        {"hour": hour, "minute": minute, "values": values, "label": label or ""},
        dual,
        item_id=_ids_by_key(days).get(str(key)),
        divisor=_amount_divisor(feeder, feeder_device_type(feeder)),
    )
    oem_want = {iso_weekday_to_oem(i) for i in iso_days}
    if is_shape_a(feeder):
        return _edit_shape_a(
            days, str(key), new_item, oem_want, keep_mask=weekdays is None
        )
    found = False
    for day in days:
        found = _replace_in_day(day, str(key), new_item, oem_want) or found
    if not found:
        raise ValueError(f"schedule key {key!r} not found")
    return days


def _edit_shape_a(
    days: list[dict[str, Any]],
    key: str,
    new_item: dict[str, Any],
    oem_want: set[int],
    *,
    keep_mask: bool,
) -> list[dict[str, Any]]:
    """Swap ``key`` for ``new_item`` in a D1/Mini plan and re-expand the week."""
    existing_items, existing_oem, suspended = _shape_a_items_and_mask(days)
    kept = [it for it in existing_items if _item_key(it) != key]
    if len(kept) == len(existing_items):
        raise ValueError(f"schedule key {key!r} not found")
    kept.append(dict(new_item))
    mask = (existing_oem if keep_mask else oem_want) or oem_want
    return _expand_shape_a_days(kept, mask, suspended)


def _replace_in_day(
    day: dict[str, Any], key: str, new_item: dict[str, Any], oem_want: set[int]
) -> bool:
    """Drop ``key`` from the day, re-add ``new_item`` if the day is wanted.

    Returns whether ``key`` was present.
    """
    items = day.get("items") or []
    kept = [it for it in items if _item_key(it) != key]
    oem = parse_oem_repeats(day.get("repeats"))
    if oem and oem[0] in oem_want:
        kept.append(dict(new_item))
    day["items"] = kept
    day["count"] = len(kept)
    return any(_item_key(it) == key for it in items)


def remove_schedule_entry(feeder: Any, key: str) -> list[dict[str, Any]]:
    """Drop the matching row from every OEM day."""
    days = feed_daily_list_from_feeder(feeder)
    if is_shape_a(feeder):
        existing_items, mask, suspended = _shape_a_items_and_mask(days)
        kept = [it for it in existing_items if _item_key(it) != str(key)]
        if len(kept) == len(existing_items):
            raise ValueError(f"schedule key {key!r} not found")
        return _expand_shape_a_days(kept, mask, suspended)
    found = False
    for day in days:
        kept = []
        for item in day.get("items") or []:
            if _item_key(item) == str(key):
                found = True
                continue
            kept.append(item)
        day["items"] = kept
        day["count"] = len(kept)
    if not found:
        raise ValueError(f"schedule key {key!r} not found")
    return days
