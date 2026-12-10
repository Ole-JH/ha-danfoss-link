"""Switches for Danfoss Link on/off devices (e.g. Link plugs and relays) and per-room "home now"."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import MODE_AT_HOME, ZONE_LIVING
from .coordinator import DanfossLinkConfigEntry, DanfossLinkCoordinator
from .entity import DanfossLinkEntity, DanfossLinkRoomEntity

PARALLEL_UPDATES = 1

_NODE_DEAD = "IDS_UA1_ALERTVIEWER_NODE_DEAD_ALERT"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: DanfossLinkConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    entities: list[SwitchEntity] = [
        DanfossLinkOnOffDevice(coordinator, device_id)
        for device_id in coordinator.data.onoffdevices
    ]
    if any(mode.get("type") == MODE_AT_HOME for mode in coordinator.data.modes):
        entities.extend(
            DanfossLinkRoomAtHome(coordinator, room_id) for room_id in coordinator.data.rooms
        )
    async_add_entities(entities)


class DanfossLinkOnOffDevice(DanfossLinkEntity, SwitchEntity):
    """An on/off output controlled by the CC."""

    def __init__(self, coordinator: DanfossLinkCoordinator, device_id: int) -> None:
        super().__init__(coordinator, f"onoff_{device_id}")
        self.device_id = device_id
        self._attr_name = self._device.get("name") or f"On/off device {device_id}"

    @property
    def _device(self) -> dict[str, Any]:
        return self.coordinator.data.onoffdevices.get(self.device_id, {})

    @property
    def available(self) -> bool:
        return (
            super().available
            and self.device_id in self.coordinator.data.onoffdevices
            and not self._node_dead()
        )

    def _node_dead(self) -> bool:
        """Whether the CC has a "no response from unit" alarm for this device.

        The CC still accepts and reports state changes for a dead node, but
        nothing switches. The alarm's node reads "<address>|<device name>".
        """
        name = self._device.get("name")
        return bool(name) and any(
            alarm.get("titleTextId") == _NODE_DEAD
            and str(alarm.get("node") or "").split("|")[-1] == name
            for alarm in self.coordinator.data.alarms
        )

    @property
    def is_on(self) -> bool | None:
        state = self._device.get("state")
        return None if state is None else state == "On"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        device = self._device
        return {
            "regulation": device.get("regulation"),
            "activity_simulation": device.get("activitySimulationEnabled"),
        }

    async def _set(self, state: str) -> None:
        await self.coordinator.async_write(
            "PATCH",
            f"/api/onoffdevices/{self.device_id}",
            {"id": self.device_id, "state": state},
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set("On")

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set("Off")


class DanfossLinkRoomAtHome(DanfossLinkRoomEntity, SwitchEntity):
    """Whether the CC's "home now" override covers this room.

    Like picking rooms on the CC panel. Rooms in the living zone go in and
    out together. When some rooms are left out, the CC ends the override at
    the end of the current schedule period.
    """

    _attr_translation_key = "at_home"

    def __init__(self, coordinator: DanfossLinkCoordinator, room_id: int) -> None:
        super().__init__(coordinator, room_id, "at_home")

    def _rooms(self) -> list[int]:
        if self.room.get("zone") == ZONE_LIVING:
            return self.coordinator.living_zone_rooms()
        return [self.room_id]

    @property
    def is_on(self) -> bool:
        return self.room_id in self.coordinator.at_home_rooms()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        at_home = self.coordinator.active_at_home()
        end = self.coordinator.data.parse_time(at_home, "endTime") if at_home is not None else None
        return {"end": end.isoformat() if end and self.is_on else None}

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_at_home_rooms(add=self._rooms(), remove=[])

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_at_home_rooms(add=[], remove=self._rooms())
