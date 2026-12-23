"""Test notification titles without a Home Assistant instance or Petkit account."""

from importlib import import_module
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch


class TestNotificationTitles(unittest.TestCase):
    """Exercise the coordinator listener with a synthetic low-food alert."""

    def setUp(self) -> None:
        """Load the notification manager with fake external dependencies."""
        package = ModuleType("petkit_test")
        package.__path__ = [
            str(Path(__file__).resolve().parents[1] / "custom_components" / "petkit")
        ]
        self.registry = Mock()
        self.registry.async_get_device_by_identifier.return_value = None
        self.create = Mock()
        modules = {
            package.__name__: package,
            "pypetkitapi": Mock(Feeder=SimpleNamespace, Litter=type(None)),
            "homeassistant.components.persistent_notification": Mock(
                async_create=self.create
            ),
            "homeassistant.helpers": Mock(
                device_registry=Mock(async_get=Mock(return_value=self.registry))
            ),
        }
        with patch.dict(sys.modules, modules):
            notifications = import_module("petkit_test.notifications")

        self.feeder = SimpleNamespace(
            id=1,
            sn="abc",
            name="Kitchen Feeder",
            state=SimpleNamespace(food=1),
            device_nfo=SimpleNamespace(
                device_type="mini", device_name="unnamed_device"
            ),
        )
        self.hass = Mock()
        coordinator = Mock(
            data={1: self.feeder}, config_entry=SimpleNamespace(entry_id="entry")
        )
        notifications.PetkitNotificationManager(self.hass, coordinator)
        self.update = coordinator.async_add_listener.call_args.args[0]

    def alert(self, name: str) -> None:
        """Seed the listener and verify the title and stable notification ID."""
        self.update()
        self.create.assert_not_called()
        self.feeder.state.food = 0
        self.update()
        self.update()
        self.create.assert_called_once_with(
            self.hass,
            notification_id="petkit_1_food_low",
            title=f"Petkit — {name}",
            message="Food level is low. Please refill.",
        )

    def test_display_name(self) -> None:
        """The model's default metadata name must not hide the display name."""
        self.alert("Kitchen Feeder")

    def test_user_name(self) -> None:
        """Look up the rename using the same serial and config entry."""
        lookup = self.registry.async_get_device_by_identifier
        lookup.return_value = SimpleNamespace(name_by_user="Breakfast")
        self.alert("Breakfast")
        lookup.assert_called_once_with(("petkit", "abc"), "entry")

    def test_legacy_lookup(self) -> None:
        """Do not use another config entry's rename on older HA releases."""
        del self.registry.async_get_device_by_identifier
        self.registry.async_get_device.return_value = SimpleNamespace(
            name_by_user="Other Feeder", config_entries={"other"}
        )
        self.alert("Kitchen Feeder")

    def test_metadata_name(self) -> None:
        """Use a real metadata name when the display name is blank."""
        self.feeder.name = "  "
        self.feeder.device_nfo.device_name = "Feeder"
        self.alert("Feeder")

    def test_missing_name(self) -> None:
        """Keep the numeric fallback for unnamed devices."""
        self.feeder.name = None
        self.feeder.sn = None
        self.alert("Petkit device 1")
        self.registry.async_get_device_by_identifier.assert_not_called()
