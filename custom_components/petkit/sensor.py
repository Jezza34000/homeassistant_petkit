"""Sensor platform for Petkit Smart Devices integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from pypetkitapi import (
    CTW3,
    D4H,
    D4S,
    D4SH,
    DEVICES_FEEDER,
    DEVICES_LITTER_BOX,
    FOUNTAIN_WITH_CAMERA,
    K2,
    K3,
    LITTER_NO_CAMERA,
    LITTER_WITH_CAMERA,
    T3,
    T4,
    T5,
    T6,
    T7,
    W5,
    W7H,
    BluetoothState,
    Feeder,
    Litter,
    Pet,
    Purifier,
    WaterFountain,
)

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfMass,
    UnitOfTemperature,
    UnitOfTime,
    UnitOfVolume,
)
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo

from .const import (
    DEVICE_STATUS_MAP,
    DEVICE_STATUS_OPTIONS,
    DOMAIN,
    LOGGER,
    NO_ERROR,
    POWER_MAP,
    POWER_OPTIONS,
)
from .entity import PetKitDescSensorBase, PetkitEntity
from .records import EVENT_TYPE_PET_VISIT, latest_record, records_history
from .utils import (
    count_drink_events,
    get_last_drink_attributes,
    get_last_drink_pet,
    get_raw_drink_data,
    get_raw_feed_plan_from_schedule,
    get_raw_schedule,
    map_litter_event,
    map_work_state,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .coordinator import (
        PetkitBluetoothUpdateCoordinator,
        PetkitDataUpdateCoordinator,
    )
    from .data import PetkitConfigEntry, PetkitDevices


@dataclass(frozen=True, kw_only=True)
class PetKitSensorDesc(PetKitDescSensorBase, SensorEntityDescription):
    """A class that describes sensor entities."""

    restore_state: bool = False
    bluetooth_coordinator: bool = False
    smart_poll_trigger: Callable[[PetkitDevices], bool] | None = None


def get_liquid_value(device):
    """Get the liquid value for purifier devices."""
    if (
        hasattr(device.state, "liquid")
        and device.state.liquid is not None
        and 0 <= device.state.liquid <= 100
    ):
        return device.state.liquid
    if (
        hasattr(device, "liquid")
        and device.liquid is not None
        and 0 <= device.liquid <= 100
    ):
        return device.liquid
    return None


def get_bt_state_text(state: BluetoothState) -> str | None:
    """Get the bluetooth state."""
    return {
        BluetoothState.NO_STATE: None,
        BluetoothState.NOT_CONNECTED: "Not connected",
        BluetoothState.CONNECTING: "Connecting…",
        BluetoothState.CONNECTED: "Connected",
        BluetoothState.ERROR: "Error",
    }.get(state, "Unknown")


def get_last_visit_time(device) -> datetime | None:
    """Return the time of the newest pet visit in today's litter records."""
    record = latest_record(device.device_records, EVENT_TYPE_PET_VISIT)
    if record is None:
        return None
    return datetime.fromtimestamp(int(record.timestamp), tz=UTC)


def format_pet_date(timestamp):
    """Convert timestamp as date if available"""
    if timestamp is None:
        return None
    if timestamp == 0:
        return "Unknown"
    return datetime.fromtimestamp(timestamp)


COMMON_ENTITIES = [
    PetKitSensorDesc(
        key="Device status",
        translation_key="device_status",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.ENUM,
        options=DEVICE_STATUS_OPTIONS,
        value=lambda device: DEVICE_STATUS_MAP.get(device.state.pim, "unknown"),
    ),
    PetKitSensorDesc(
        key="Rssi",
        translation_key="rssi",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        value=lambda device: device.state.wifi.rsq,
    ),
    PetKitSensorDesc(
        key="Error message",
        translation_key="error_message",
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda device: (
            device.state.error_msg
            if hasattr(device.state, "error_msg") and device.state.error_msg is not None
            else NO_ERROR
        ),
        force_add=[K2, K3, T7],
    ),
    PetKitSensorDesc(
        key="End date care plus subscription",
        translation_key="end_date_care_plus_subscription",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTime.DAYS,
        value=lambda device: max(
            0,
            (
                datetime.fromtimestamp(device.cloud_product.work_indate, tz=UTC)
                - datetime.now(UTC)
            ).days,
        ),
    ),
]

SENSOR_MAPPING: dict[type[PetkitDevices], list[PetKitSensorDesc]] = {
    Feeder: [
        *COMMON_ENTITIES,
        PetKitSensorDesc(
            key="Desiccant left days",
            translation_key="desiccant_left_days",
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=UnitOfTime.DAYS,
            value=lambda device: device.state.desiccant_left_days,
        ),
        PetKitSensorDesc(
            key="Power type",
            translation_key="power_type",
            entity_category=EntityCategory.DIAGNOSTIC,
            device_class=SensorDeviceClass.ENUM,
            options=POWER_OPTIONS,
            value=lambda device: (
                POWER_MAP.get(device.state.battery_status, "unknown")
            ),
        ),
        PetKitSensorDesc(
            key="Battery level",
            translation_key="battery_level",
            entity_category=EntityCategory.DIAGNOSTIC,
            device_class=SensorDeviceClass.BATTERY,
            native_unit_of_measurement=PERCENTAGE,
            value=lambda device: (
                device.state.battery_power * 25
                if device.state.pim == 2 and device.state.battery_power is not None
                else None
            ),
            force_add=DEVICES_FEEDER,
        ),
        PetKitSensorDesc(
            key="Times dispensed",
            translation_key="times_dispensed",
            entity_category=EntityCategory.DIAGNOSTIC,
            state_class=SensorStateClass.MEASUREMENT,
            value=lambda device: device.state.feed_state.times,
        ),
        PetKitSensorDesc(
            key="Total planned",
            translation_key="total_planned",
            entity_category=EntityCategory.DIAGNOSTIC,
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=UnitOfMass.GRAMS,
            value=lambda device: device.state.feed_state.plan_amount_total,
        ),
        PetKitSensorDesc(
            key="Planned dispensed",
            translation_key="planned_dispensed",
            entity_category=EntityCategory.DIAGNOSTIC,
            state_class=SensorStateClass.TOTAL_INCREASING,
            native_unit_of_measurement=UnitOfMass.GRAMS,
            value=lambda device: device.state.feed_state.plan_real_amountTotal,
        ),
        PetKitSensorDesc(
            key="Total dispensed",
            translation_key="total_dispensed",
            entity_category=EntityCategory.DIAGNOSTIC,
            state_class=SensorStateClass.TOTAL_INCREASING,
            native_unit_of_measurement=UnitOfMass.GRAMS,
            value=lambda device: device.state.feed_state.real_amount_total,
        ),
        PetKitSensorDesc(
            key="Manual dispensed",
            translation_key="manual_dispensed",
            entity_category=EntityCategory.DIAGNOSTIC,
            state_class=SensorStateClass.TOTAL,
            native_unit_of_measurement=UnitOfMass.GRAMS,
            value=lambda device: device.state.feed_state.add_amount_total,
        ),
        PetKitSensorDesc(
            key="Amount eaten",
            translation_key="amount_eaten",
            entity_category=EntityCategory.DIAGNOSTIC,
            state_class=SensorStateClass.TOTAL,
            native_unit_of_measurement=UnitOfMass.GRAMS,
            value=lambda device: device.state.feed_state.eat_amount_total,  # D3
        ),
        PetKitSensorDesc(
            key="Times eaten",
            translation_key="times_eaten",
            entity_category=EntityCategory.DIAGNOSTIC,
            state_class=SensorStateClass.TOTAL,
            value=lambda device: (
                len(device.state.feed_state.eat_times)
                if device.state.feed_state.eat_times is not None
                else None
            ),
            ignore_types=[D4S],
        ),
        PetKitSensorDesc(
            key="Times eaten",
            translation_key="times_eaten",
            entity_category=EntityCategory.DIAGNOSTIC,
            state_class=SensorStateClass.TOTAL,
            value=lambda device: device.state.feed_state.eat_count,
            only_for_types=[D4S],
        ),
        PetKitSensorDesc(
            key="Food in bowl",
            translation_key="food_in_bowl",
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=UnitOfMass.GRAMS,
            value=lambda device: device.state.weight,
        ),
        PetKitSensorDesc(
            key="Avg eating time",
            translation_key="avg_eating_time",
            entity_category=EntityCategory.DIAGNOSTIC,
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=UnitOfTime.SECONDS,
            value=lambda device: device.state.feed_state.eat_avg,
        ),
        PetKitSensorDesc(
            key="Manual dispensed hopper 1",
            translation_key="manual_dispensed_hopper_1",
            entity_category=EntityCategory.DIAGNOSTIC,
            state_class=SensorStateClass.TOTAL,
            value=lambda device: device.state.feed_state.add_amount_total1,
        ),
        PetKitSensorDesc(
            key="Manual dispensed hopper 2",
            translation_key="manual_dispensed_hopper_2",
            entity_category=EntityCategory.DIAGNOSTIC,
            state_class=SensorStateClass.TOTAL,
            value=lambda device: device.state.feed_state.add_amount_total2,
        ),
        PetKitSensorDesc(
            key="Total planned hopper 1",
            translation_key="total_planned_hopper_1",
            entity_category=EntityCategory.DIAGNOSTIC,
            state_class=SensorStateClass.TOTAL,
            value=lambda device: device.state.feed_state.plan_amount_total1,
        ),
        PetKitSensorDesc(
            key="Total planned hopper 2",
            translation_key="total_planned_hopper_2",
            entity_category=EntityCategory.DIAGNOSTIC,
            state_class=SensorStateClass.TOTAL,
            value=lambda device: device.state.feed_state.plan_amount_total2,
        ),
        PetKitSensorDesc(
            key="Planned dispensed hopper 1",
            translation_key="planned_dispensed_hopper_1",
            entity_category=EntityCategory.DIAGNOSTIC,
            state_class=SensorStateClass.TOTAL,
            value=lambda device: device.state.feed_state.plan_real_amount_total1,
        ),
        PetKitSensorDesc(
            key="Planned dispensed hopper 2",
            translation_key="planned_dispensed_hopper_2",
            entity_category=EntityCategory.DIAGNOSTIC,
            state_class=SensorStateClass.TOTAL,
            value=lambda device: device.state.feed_state.plan_real_amount_total2,
        ),
        PetKitSensorDesc(
            key="Total dispensed hopper 1",
            translation_key="total_dispensed_hopper_1",
            entity_category=EntityCategory.DIAGNOSTIC,
            state_class=SensorStateClass.TOTAL,
            value=lambda device: device.state.feed_state.real_amount_total1,
        ),
        PetKitSensorDesc(
            key="Total dispensed hopper 2",
            translation_key="total_dispensed_hopper_2",
            entity_category=EntityCategory.DIAGNOSTIC,
            state_class=SensorStateClass.TOTAL,
            value=lambda device: device.state.feed_state.real_amount_total2,
        ),
        PetKitSensorDesc(
            key="Food bowl percentage",
            translation_key="food_bowl_percentage",
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=PERCENTAGE,
            value=lambda device: (
                max(0, min(100, device.state.bowl))
                if device.state.bowl is not None
                else None
            ),
        ),
        PetKitSensorDesc(
            key="Food left",
            translation_key="food_left",
            entity_category=EntityCategory.DIAGNOSTIC,
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=PERCENTAGE,
            value=lambda device: device.state.percent,
        ),
        PetKitSensorDesc(
            key="RAW distribution data",
            translation_key="raw_distribution_data",
            entity_category=EntityCategory.DIAGNOSTIC,
            value=lambda device: get_raw_feed_plan_from_schedule(device),
            attributes=lambda device: get_raw_schedule(device),
            force_add=[D4H, D4SH],
        ),
    ],
    Litter: [
        *COMMON_ENTITIES,
        PetKitSensorDesc(
            key="Litter level",
            translation_key="litter_level",
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=PERCENTAGE,
            value=lambda device: device.state.sand_percent,
            ignore_types=LITTER_WITH_CAMERA,
        ),
        PetKitSensorDesc(
            key="Litter weight",
            translation_key="litter_weight",
            device_class=SensorDeviceClass.WEIGHT,
            entity_category=EntityCategory.DIAGNOSTIC,
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=UnitOfMass.KILOGRAMS,
            value=lambda device: round((device.state.sand_weight / 1000), 1),
            ignore_types=[T7],
        ),
        PetKitSensorDesc(
            key="State",
            translation_key="litter_state",
            value=lambda device: map_work_state(device.state.work_state),
            smart_poll_trigger=lambda device: map_work_state(device.state.work_state)
            != "idle",
        ),
        PetKitSensorDesc(
            key="Litter last event",
            translation_key="litter_last_event",
            value=lambda device: map_litter_event(device.device_records),
            force_add=DEVICES_LITTER_BOX,
        ),
        PetKitSensorDesc(
            key="Odor eliminator N50 left days",
            translation_key="odor_eliminator_n50_left_days",
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=UnitOfTime.DAYS,
            value=lambda device: device.state.deodorant_left_days,
        ),
        PetKitSensorDesc(
            key="Odor eliminator N60 left days",
            translation_key="odor_eliminator_n60_left_days",
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=UnitOfTime.DAYS,
            value=lambda device: device.state.spray_left_days,
        ),
        PetKitSensorDesc(
            key="Times used T3 T4",
            translation_key="times_used",
            state_class=SensorStateClass.TOTAL,
            value=lambda device: (
                device.device_stats.times if device.device_stats else None
            ),
            force_add=[T3, T4],
            ignore_types=[T5, T6],
        ),
        PetKitSensorDesc(
            key="Times used T5 T6",
            translation_key="times_used",
            state_class=SensorStateClass.TOTAL,
            value=lambda device: device.in_times,
            force_add=[T5, T6],
            ignore_types=[T3, T4],
        ),
        PetKitSensorDesc(
            key="Total time T3 T4",
            translation_key="total_time",
            state_class=SensorStateClass.TOTAL,
            native_unit_of_measurement=UnitOfTime.SECONDS,
            value=lambda device: (
                device.device_stats.total_time if device.device_stats else None
            ),
            force_add=[T3, T4],
            ignore_types=[T5, T6],
        ),
        PetKitSensorDesc(
            key="Total time T5 T6",
            translation_key="total_time",
            state_class=SensorStateClass.TOTAL,
            native_unit_of_measurement=UnitOfTime.SECONDS,
            value=lambda device: device.total_time,
            force_add=[T5, T6],
            ignore_types=[T3, T4],
        ),
        PetKitSensorDesc(
            key="Average time",
            translation_key="average_time",
            entity_category=EntityCategory.DIAGNOSTIC,
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=UnitOfTime.SECONDS,
            value=lambda device: (
                device.device_stats.avg_time if device.device_stats else None
            ),
        ),
        PetKitSensorDesc(
            key="Last used by",
            translation_key="last_used_by",
            value=lambda device: (
                device.device_stats.statistic_info[-1].pet_name
                if device.device_stats and device.device_stats.statistic_info
                else None
            ),
            force_add=LITTER_NO_CAMERA,
            restore_state=True,
        ),
        PetKitSensorDesc(
            key="Last used by",
            translation_key="last_used_by",
            value=lambda device: (
                device.device_pet_graph_out[-1].pet_name
                if device.device_pet_graph_out
                else None
            ),
            force_add=LITTER_WITH_CAMERA,
            restore_state=True,
        ),
        PetKitSensorDesc(
            key="Total package",
            translation_key="total_package",
            entity_category=EntityCategory.DIAGNOSTIC,
            state_class=SensorStateClass.TOTAL,
            value=lambda device: device.package_total_count,
        ),
        PetKitSensorDesc(
            key="Package used",
            translation_key="package_used",
            entity_category=EntityCategory.DIAGNOSTIC,
            state_class=SensorStateClass.MEASUREMENT,
            value=lambda device: device.package_used_count,
        ),
        PetKitSensorDesc(
            key="Garbage bag box state",
            translation_key="garbage_bag_box_state",
            entity_category=EntityCategory.DIAGNOSTIC,
            device_class=SensorDeviceClass.ENUM,
            options=[
                "normal",
                "running_out",
                "used_up",
                "expired",
                "not_available",
                "not_installed",
            ],
            value=lambda device: {
                0: "normal",
                1: "running_out",
                2: "used_up",
                3: "expired",
                4: "not_available",
                5: "not_installed",
            }.get(device.state.package_state),
        ),
        PetKitSensorDesc(
            key="Purification N60 left days",
            translation_key="purification_n60_left_days",
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=UnitOfTime.DAYS,
            value=lambda device: device.state.purification_left_days,
        ),
        PetKitSensorDesc(
            key="Last pack time",
            translation_key="last_pack_time",
            entity_category=EntityCategory.DIAGNOSTIC,
            device_class=SensorDeviceClass.TIMESTAMP,
            value=lambda device: (
                datetime.fromtimestamp(int(device.package_info.package_record), tz=UTC)
                if device.package_info
                and device.package_info.package_record
                and device.package_info.package_record != "-1"
                and int(device.package_info.package_record) > 0
                else None
            ),
            only_for_types=[T6],
        ),
        PetKitSensorDesc(
            key="Last bag replacement time",
            translation_key="last_bag_replacement_time",
            entity_category=EntityCategory.DIAGNOSTIC,
            device_class=SensorDeviceClass.TIMESTAMP,
            value=lambda device: (
                datetime.fromtimestamp(int(device.package_info.package_changed), tz=UTC)
                if device.package_info
                and device.package_info.package_changed
                and device.package_info.package_changed != "-1"
                and int(device.package_info.package_changed) > 0
                else None
            ),
            only_for_types=[T6],
        ),
        PetKitSensorDesc(
            key="Litter level camera",
            translation_key="litter_level",
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=PERCENTAGE,
            value=lambda device: device.state.sand_percent,
            only_for_types=LITTER_WITH_CAMERA,
        ),
        PetKitSensorDesc(
            key="Sand tray left days",
            translation_key="sand_tray_left_days",
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=UnitOfTime.DAYS,
            value=lambda device: device.state.sand_tray_left_day,
            only_for_types=[T7],
        ),
        PetKitSensorDesc(
            key="Device records history",
            translation_key="device_records_history",
            entity_category=EntityCategory.DIAGNOSTIC,
            device_class=SensorDeviceClass.TIMESTAMP,
            value=get_last_visit_time,
            attributes=lambda device: records_history(device.device_records),
            only_for_types=LITTER_NO_CAMERA,
            force_add=LITTER_NO_CAMERA,
            restore_state=True,
        ),
    ],
    WaterFountain: [
        *COMMON_ENTITIES,
        PetKitSensorDesc(
            key="Today pump run time",
            translation_key="today_pump_run_time",
            entity_category=EntityCategory.DIAGNOSTIC,
            device_class=SensorDeviceClass.ENERGY,
            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            value=lambda device: (
                None
                if device.today_pump_run_time is None
                else round(((0.75 * int(device.today_pump_run_time)) / 3600000), 4)
            ),
        ),
        PetKitSensorDesc(
            key="Last update",
            translation_key="last_update",
            entity_category=EntityCategory.DIAGNOSTIC,
            device_class=SensorDeviceClass.TIMESTAMP,
            value=lambda device: datetime.fromisoformat(
                device.update_at.replace(".000Z", "+00:00")
            ),
        ),
        PetKitSensorDesc(
            key="Filter percent",
            translation_key="filter_percent",
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=PERCENTAGE,
            value=lambda device: device.filter_percent,
        ),
        PetKitSensorDesc(
            key="Purified water",
            translation_key="purified_water",
            entity_category=EntityCategory.DIAGNOSTIC,
            state_class=SensorStateClass.MEASUREMENT,
            value=lambda device: (
                None
                if device.today_pump_run_time is None
                else int(((1.5 * int(device.today_pump_run_time)) / 60) / 3.0)
            ),
            only_for_types=[CTW3],
        ),
        PetKitSensorDesc(
            key="Purified water",
            translation_key="purified_water",
            entity_category=EntityCategory.DIAGNOSTIC,
            state_class=SensorStateClass.MEASUREMENT,
            value=lambda device: (
                None
                if device.today_pump_run_time is None
                else int(((1.5 * int(device.today_pump_run_time)) / 60) / 2.0)
            ),
            ignore_types=[CTW3],
        ),
        PetKitSensorDesc(
            key="Drink times",
            translation_key="drink_times",
            state_class=SensorStateClass.TOTAL,
            value=lambda device: count_drink_events(device),
            force_add=FOUNTAIN_WITH_CAMERA,
        ),
        PetKitSensorDesc(
            key="Last drink pet",
            translation_key="last_drink_pet",
            value=lambda device: get_last_drink_pet(device),
            attributes=lambda device: get_last_drink_attributes(device),
            restore_state=True,
            only_for_types=FOUNTAIN_WITH_CAMERA,
            force_add=FOUNTAIN_WITH_CAMERA,
        ),
        PetKitSensorDesc(
            key="RAW drink data",
            translation_key="raw_drink_data",
            entity_category=EntityCategory.DIAGNOSTIC,
            value=lambda device: count_drink_events(device),
            attributes=lambda device: get_raw_drink_data(device),
            only_for_types=FOUNTAIN_WITH_CAMERA,
            force_add=FOUNTAIN_WITH_CAMERA,
        ),
        PetKitSensorDesc(
            key="Battery",
            translation_key="battery",
            entity_category=EntityCategory.DIAGNOSTIC,
            device_class=SensorDeviceClass.BATTERY,
            native_unit_of_measurement=PERCENTAGE,
            value=lambda device: device.electricity.battery_percent,
        ),
        PetKitSensorDesc(
            key="Battery voltage",
            translation_key="battery_voltage",
            entity_category=EntityCategory.DIAGNOSTIC,
            device_class=SensorDeviceClass.VOLTAGE,
            native_unit_of_measurement=UnitOfElectricPotential.VOLT,
            value=lambda device: (
                round(device.electricity.battery_voltage / 1000, 1)
                if isinstance(device.electricity.battery_voltage, (int, float))
                and device.electricity.battery_voltage > 0
                else None
            ),
        ),
        PetKitSensorDesc(
            key="Supply voltage",
            translation_key="supply_voltage",
            entity_category=EntityCategory.DIAGNOSTIC,
            device_class=SensorDeviceClass.VOLTAGE,
            native_unit_of_measurement=UnitOfElectricPotential.VOLT,
            value=lambda device: (
                round(device.electricity.supply_voltage / 1000, 1)
                if isinstance(device.electricity.supply_voltage, (int, float))
                and device.electricity.supply_voltage > 0
                else None
            ),
        ),
        PetKitSensorDesc(
            key="Filter left days",
            translation_key="filter_left_days",
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=UnitOfTime.DAYS,
            value=lambda device: device.state.filter_left_days,
        ),
        PetKitSensorDesc(
            key="Heater real temperature",
            translation_key="heater_real_temp",
            state_class=SensorStateClass.MEASUREMENT,
            device_class=SensorDeviceClass.TEMPERATURE,
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            value=lambda device: (
                None
                if device.state.heat_install == 0
                else round(device.state.heat_real_temp / 10, 1)
            ),
            only_for_types=[W7H],
        ),
        PetKitSensorDesc(
            key="Clean water tank state",
            translation_key="clean_water_tank_state",
            entity_category=EntityCategory.DIAGNOSTIC,
            device_class=SensorDeviceClass.ENUM,
            options=["normal", "empty", "low", "unknown"],
            value=lambda device: {
                0: "normal",
                2: "empty",
                3: "low",
            }.get(device.state.cwt_state, "unknown"),
            only_for_types=[W7H],
        ),
        PetKitSensorDesc(
            key="Drink count",
            translation_key="drink_count",
            state_class=SensorStateClass.TOTAL_INCREASING,
            value=lambda device: device.drink_count,
        ),
        PetKitSensorDesc(
            key="Drink time avg",
            translation_key="drink_time_avg",
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=UnitOfTime.SECONDS,
            value=lambda device: device.drink_time_avg,
        ),
        PetKitSensorDesc(
            key="Next flush",
            translation_key="next_flush_time",
            device_class=SensorDeviceClass.TIMESTAMP,
            value=lambda device: (
                datetime.strptime(device.next_flush_time, "%Y/%m/%d %H:%M").replace(
                    tzinfo=UTC
                )
                if device.next_flush_time
                else None
            ),
        ),
        PetKitSensorDesc(
            key="Next water change",
            translation_key="next_water_change_time",
            device_class=SensorDeviceClass.TIMESTAMP,
            value=lambda device: (
                datetime.strptime(
                    device.next_water_change_time, "%Y/%m/%d %H:%M"
                ).replace(tzinfo=UTC)
                if device.next_water_change_time
                else None
            ),
        ),
        PetKitSensorDesc(
            key="Last drink time",
            translation_key="drink_time",
            device_class=SensorDeviceClass.TIMESTAMP,
            value=lambda device: (
                datetime.fromtimestamp(device.state.drink_time, tz=UTC)
                if device.state.drink_time
                else None
            ),
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ],
    Purifier: [
        *COMMON_ENTITIES,
        PetKitSensorDesc(
            key="Humidity",
            translation_key="humidity",
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=PERCENTAGE,
            device_class=SensorDeviceClass.HUMIDITY,
            value=lambda device: round(device.state.humidity / 10),
        ),
        PetKitSensorDesc(
            key="Temperature",
            translation_key="temperature",
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            device_class=SensorDeviceClass.TEMPERATURE,
            value=lambda device: round(device.state.temp / 10),
        ),
        PetKitSensorDesc(
            key="Air purified",
            translation_key="air_purified",
            state_class=SensorStateClass.TOTAL,
            native_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
            device_class=SensorDeviceClass.VOLUME,
            value=lambda device: round(device.state.refresh),
        ),
        PetKitSensorDesc(
            key="Purifier liquid",
            translation_key="purifier_liquid",
            entity_category=EntityCategory.DIAGNOSTIC,
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=PERCENTAGE,
            value=get_liquid_value,
        ),
        PetKitSensorDesc(
            key="Battery",
            translation_key="battery",
            entity_category=EntityCategory.DIAGNOSTIC,
            device_class=SensorDeviceClass.BATTERY,
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=PERCENTAGE,
            value=lambda device: device.battery,
        ),
        PetKitSensorDesc(
            key="Battery voltage",
            translation_key="battery_voltage",
            entity_category=EntityCategory.DIAGNOSTIC,
            device_class=SensorDeviceClass.VOLTAGE,
            native_unit_of_measurement=UnitOfElectricPotential.VOLT,
            value=lambda device: (
                round(device.voltage / 1000, 1)
                if isinstance(device.voltage, (int, float)) and device.voltage > 0
                else None
            ),
        ),
        # PetKitSensorDesc(
        #     key="Spray times",
        #     translation_key="spray_times",
        #     state_class=SensorStateClass.TOTAL,
        #     value=lambda device: device.spray_times,
        # ),
    ],
    Pet: [
        PetKitSensorDesc(
            key="Pet last weight measurement",
            translation_key="pet_last_weight_measurement",
            entity_picture=lambda pet: pet.avatar,
            device_class=SensorDeviceClass.WEIGHT,
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=UnitOfMass.KILOGRAMS,
            value=lambda pet: (
                round((pet.last_measured_weight / 1000), 2)
                if pet.last_measured_weight is not None
                else None
            ),
            restore_state=True,
        ),
        PetKitSensorDesc(
            key="Pet last use duration",
            translation_key="pet_last_use_duration",
            entity_picture=lambda pet: pet.avatar,
            device_class=SensorDeviceClass.DURATION,
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=UnitOfTime.SECONDS,
            value=lambda pet: pet.last_duration_usage,
            restore_state=True,
        ),
        PetKitSensorDesc(
            key="Pet last device used",
            translation_key="pet_last_device_used",
            entity_picture=lambda pet: pet.avatar,
            value=lambda pet: pet.last_device_used,
            restore_state=True,
        ),
        PetKitSensorDesc(
            key="Pet last use date",
            translation_key="pet_last_use_date",
            entity_picture=lambda pet: pet.avatar,
            value=lambda pet: (
                datetime.fromtimestamp(pet.last_litter_usage)
                if pet.last_litter_usage is not None and pet.last_litter_usage != 0
                else "Unknown"
            ),
            restore_state=True,
        ),
        PetKitSensorDesc(
            key="Urine measured ph",
            translation_key="urine_measured_ph",
            entity_picture=lambda pet: pet.avatar,
            state_class=SensorStateClass.MEASUREMENT,
            value=lambda pet: pet.measured_ph,
            restore_state=True,
        ),
        PetKitSensorDesc(
            key="Pet last urination date",
            translation_key="pet_last_urination_date",
            entity_picture=lambda pet: pet.avatar,
            value=lambda pet: format_pet_date(pet.last_urination),
            restore_state=True,
        ),
        PetKitSensorDesc(
            key="Pet last defecation date",
            translation_key="pet_last_defecation_date",
            entity_picture=lambda pet: pet.avatar,
            value=lambda pet: format_pet_date(pet.last_defecation),
            restore_state=True,
        ),
        PetKitSensorDesc(
            key="Pet last meal date",
            translation_key="pet_last_meal_date",
            entity_picture=lambda pet: pet.avatar,
            value=lambda pet: (
                datetime.fromtimestamp(pet.last_meal_time)
                if pet.last_meal_time is not None and pet.last_meal_time != 0
                else "Unknown"
            ),
            restore_state=True,
        ),
        PetKitSensorDesc(
            key="Pet last meal duration",
            translation_key="pet_last_meal_duration",
            entity_picture=lambda pet: pet.avatar,
            device_class=SensorDeviceClass.DURATION,
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=UnitOfTime.SECONDS,
            value=lambda pet: pet.last_meal_duration or None,
            restore_state=True,
        ),
        PetKitSensorDesc(
            key="Pet last feeder used",
            translation_key="pet_last_feeder_used",
            entity_picture=lambda pet: pet.avatar,
            value=lambda pet: pet.last_feeder_used,
            restore_state=True,
        ),
        PetKitSensorDesc(
            key="Pet meals today",
            translation_key="pet_meals_today",
            entity_picture=lambda pet: pet.avatar,
            state_class=SensorStateClass.TOTAL,
            value=lambda pet: pet.meals_today,
            restore_state=True,
        ),
    ],
}

SENSOR_BT_MAPPING: dict[type[PetkitDevices], list[PetKitSensorDesc]] = {
    WaterFountain: [
        PetKitSensorDesc(
            key="Last connection",
            translation_key="last_connection",
            entity_category=EntityCategory.DIAGNOSTIC,
            device_class=SensorDeviceClass.TIMESTAMP,
            value=lambda device: (
                device.coordinator_bluetooth.last_update_timestamps.get(device.id)
                if hasattr(device, "coordinator_bluetooth")
                and device.coordinator_bluetooth.last_update_timestamps.get(device.id)
                else None
            ),
            bluetooth_coordinator=True,
            force_add=[CTW3, W5],
        ),
        # PetKitSensorDesc(
        #     key="Connection status",
        #     translation_key="connection_state",
        #     entity_category=EntityCategory.DIAGNOSTIC,
        #     value=lambda device: device.coordinator_bluetooth.ble_connection_state,
        #     bluetooth_coordinator=True,
        #     force_add=[CTW3, W5],
        # ),
    ]
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PetkitConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up binary_sensors using config entry."""
    devices = entry.runtime_data.client.petkit_entities.values()
    entities: list[SensorEntity] = [
        PetkitSensor(
            coordinator=entry.runtime_data.coordinator,
            entity_description=entity_description,
            device=device,
        )
        for device in devices
        for device_type, entity_descriptions in SENSOR_MAPPING.items()
        if isinstance(device, device_type)
        for entity_description in entity_descriptions
        if entity_description.is_supported(device)  # Check if the entity is supported
    ]
    LOGGER.debug(
        "SENSOR : Adding %s (on %s available)",
        len(entities),
        len(SENSOR_MAPPING.items()),
    )
    entities_bt = [
        PetkitSensorBt(
            coordinator_bluetooth=entry.runtime_data.coordinator_bluetooth,
            entity_description=entity_description,
            device=device,
        )
        for device in devices
        for device_type, entity_descriptions in SENSOR_BT_MAPPING.items()
        if isinstance(device, device_type)
        for entity_description in entity_descriptions
        if entity_description.is_supported(device)  # Check if the entity is supported
    ]
    LOGGER.debug(
        "SENSOR BT : Adding %s (on %s available)",
        len(entities_bt),
        sum(len(descriptors) for descriptors in SENSOR_MAPPING.values()),
    )

    # Add MQTT diagnostic sensor if listener is active
    mqtt_listener = getattr(entry.runtime_data, "mqtt_listener", None)
    if mqtt_listener is not None:
        entities.append(PetkitMqttStatusSensor(hass, entry, mqtt_listener))

    async_add_entities(entities + entities_bt)


class PetkitSensor(PetkitEntity, RestoreSensor):
    """Petkit Smart Devices BinarySensor class."""

    entity_description: PetKitSensorDesc
    _restored_native_value: Any = None
    # The drink event and litter record lists can outgrow the recorder
    # attribute size limit, and the device keeps them anyway: don't store them
    # in the database.
    _unrecorded_attributes = frozenset({"events", "records"})

    def __init__(
        self,
        coordinator: PetkitDataUpdateCoordinator,
        entity_description: PetKitSensorDesc,
        device: PetkitDevices,
    ) -> None:
        """Initialize the binary_sensor class."""
        super().__init__(coordinator, device)
        self.coordinator = coordinator
        self.entity_description = entity_description
        self.device = device

    async def async_added_to_hass(self) -> None:
        """Restore last known state on startup."""
        await super().async_added_to_hass()

        if (
            self.entity_description.restore_state
            and (last_sensor_data := await self.async_get_last_sensor_data())
            is not None
        ):
            self._restored_native_value = last_sensor_data.native_value

    @property
    def native_value(self) -> Any:
        """Return the state of the sensor."""
        device_data = self.coordinator.data.get(self.device.id)
        if device_data:
            value = self.entity_description.value(device_data)
            if self.entity_description.restore_state:
                # Update the restored value when we have a meaningful reading,
                # otherwise fall back to the last restored value if available.
                if value is not None:
                    self._restored_native_value = value
                    return value
                if self._restored_native_value is not None:
                    return self._restored_native_value
                return None
            return value
        if self.entity_description.restore_state:
            return self._restored_native_value
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra state attributes."""
        if self.entity_description.attributes:
            device_data = self.coordinator.data.get(self.device.id)
            if device_data:
                return self.entity_description.attributes(device_data)
        return None

    @property
    def entity_picture(self) -> str | None:
        """Grab associated pet picture."""
        if self.entity_description.entity_picture:
            return self.entity_description.entity_picture(self.device)
        return None

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Return the unit of measurement."""
        return self.entity_description.native_unit_of_measurement

    def check_smart_poll_trigger(self) -> bool:
        """Check if fast poll trigger condition is met."""
        if self.entity_description.smart_poll_trigger:
            return self.entity_description.smart_poll_trigger(self.device)
        return False


class PetkitSensorBt(PetkitEntity, SensorEntity):
    """Petkit Smart Devices Bluetooth Sensor class."""

    entity_description: PetKitSensorDesc

    def __init__(
        self,
        coordinator_bluetooth: PetkitBluetoothUpdateCoordinator,
        entity_description: PetKitSensorDesc,
        device: PetkitDevices,
    ) -> None:
        """Initialize the Bluetooth sensor class."""
        super().__init__(coordinator_bluetooth, device)
        self.coordinator_bluetooth = coordinator_bluetooth
        self.entity_description = entity_description
        self.device = device

    @property
    def native_value(self) -> Any:
        """Return the state of the Bluetooth sensor."""
        device_data = self.coordinator_bluetooth.data.get(self.device.id)
        if device_data:
            return device_data
        return None

    @property
    def unique_id(self) -> str:
        """Return a unique ID for the Bluetooth sensor."""
        return f"{self.device.device_nfo.device_type}_{self.device.sn}_{self.entity_description.key}"

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Return the unit of measurement."""
        return self.entity_description.native_unit_of_measurement


class PetkitMqttStatusSensor(SensorEntity):
    """Diagnostic sensor showing MQTT connection status."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "mqtt_status"
    _attr_should_poll = True

    def __init__(
        self,
        hass: HomeAssistant,
        entry: PetkitConfigEntry,
        mqtt_listener: Any,
    ) -> None:
        """Initialize the MQTT status sensor."""
        from .iot_mqtt import PetkitIotMqttListener

        self._listener: PetkitIotMqttListener = mqtt_listener
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_mqtt_status"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_mqtt")},
            name="Petkit MQTT",
            manufacturer="Petkit",
            model="IoT MQTT Listener",
            entry_type=DeviceEntryType.SERVICE,
        )

    @property
    def native_value(self) -> str:
        """Return the MQTT connection status."""
        return self._listener.connection_status.value

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra state attributes."""
        diag = self._listener.diagnostics
        return {
            "messages_received": diag["messages_received"],
            "last_message_at": diag["last_message_at"],
            "buffer_size": diag["buffer_size"],
            "topics": diag["topics"],
        }
