"""Button entities for opening Дворецкий (Интеллект-Парк) barriers."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import IntelparkConfigEntry
from .api import GateInfo, IntelparkError
from .const import DOMAIN
from .coordinator import IntelparkDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: IntelparkConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up barrier button entities from a config entry."""
    coordinator = entry.runtime_data
    entities = [
        IntelparkGateButton(coordinator, entry.entry_id, gate_id)
        for gate_id in coordinator.data.gates
    ]
    async_add_entities(entities)


class IntelparkGateButton(
    CoordinatorEntity[IntelparkDataUpdateCoordinator], ButtonEntity
):
    """Button entity that opens a single Intelpark barrier."""

    _attr_icon = "mdi:boom-gate-up"

    def __init__(
        self,
        coordinator: IntelparkDataUpdateCoordinator,
        entry_id: str,
        gate_id: str,
    ) -> None:
        super().__init__(coordinator)
        self._gate_id = gate_id
        self._entry_id = entry_id
        self._attr_unique_id = f"{entry_id}_gate_{gate_id}"

    @property
    def _gate(self) -> GateInfo | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.gates.get(self._gate_id)

    @property
    def available(self) -> bool:
        return super().available and self._gate is not None

    @property
    def name(self) -> str:
        gate = self._gate
        if gate is None:
            return f"Шлагбаум {self._gate_id}"
        return gate.name

    @property
    def device_info(self) -> DeviceInfo:
        gate = self._gate
        object_id = gate.oid if gate and gate.oid else self._entry_id
        object_name = (
            gate.object_name if gate and gate.object_name else "Дворецкий (Интеллект-Парк)"
        )
        return DeviceInfo(
            identifiers={(DOMAIN, f"{self._entry_id}_obj_{object_id}")},
            name=object_name,
            manufacturer="Интеллект-Парк",
            model="Дворецкий",
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        gate = self._gate
        if gate is None:
            return {}
        attrs: dict[str, Any] = {
            "gate_id": gate.gid,
            "object_id": gate.oid,
            "object_name": gate.object_name,
        }
        if gate.phone:
            attrs["call_phone"] = gate.phone
        if gate.lat and gate.lng:
            attrs["latitude"] = gate.lat
            attrs["longitude"] = gate.lng
        if gate.live_cam:
            attrs["live_cam"] = gate.live_cam
        return attrs

    async def async_press(self) -> None:
        """Send command to open the barrier."""
        try:
            ok = await self.coordinator.async_open_gate(self._gate_id)
        except IntelparkError as err:
            raise HomeAssistantError(
                f"Не удалось открыть шлагбаум {self.name}: {err}"
            ) from err
        if not ok:
            raise HomeAssistantError(
                f"Сервер отклонил команду открытия шлагбаума {self.name}"
            )
        _LOGGER.info("Barrier %s (%s) open command succeeded", self.name, self._gate_id)
