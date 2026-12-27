"""Gradiente do Govee por BLE. O estado e lido pela luz BLE da mesma entrada (AA A3)."""
from homeassistant.components.switch import SwitchEntity

from .const import DOMAIN
from .light import VIDEO_MODELOS


async def async_setup_entry(hass, entry, async_add_entities):
    light = getattr(hass.data[DOMAIN].get(entry.entry_id), "ble_light", None)
    if light is not None:
        async_add_entities([GoveeGradientSwitch(light)] + ([GoveeBarraPretaSwitch(light)] if "barra_preta" in VIDEO_MODELOS.get(light._model, {}).get("a9", ()) else []))


class GoveeGradientSwitch(SwitchEntity):
    _attr_should_poll = False
    _attr_icon = "mdi:gradient-horizontal"

    def __init__(self, light) -> None:
        self._light = light
        self._attr_unique_id = f"{light.unique_id}_gradient"
        self._attr_name = f"Govee {light._model} Gradiente"

    async def async_added_to_hass(self) -> None:
        self._light._listeners.append(self.async_write_ha_state)

    @property
    def available(self) -> bool:
        return self._light.available

    @property
    def is_on(self) -> bool | None:
        return self._light._gradient

    async def async_turn_on(self, **kwargs) -> None:
        await self._light.async_set_gradient(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._light.async_set_gradient(False)


class GoveeBarraPretaSwitch(SwitchEntity):
    """Eliminacao da barra preta no DreamView da Sync Box (A9 0B)."""
    _attr_should_poll = False
    _attr_icon = "mdi:fit-to-screen-outline"

    def __init__(self, light) -> None:
        self._light = light
        self._attr_unique_id = f"{light.unique_id}_barra_preta"
        self._attr_name = f"Govee {light._model} Barra preta"

    async def async_added_to_hass(self) -> None:
        self._light._listeners.append(self.async_write_ha_state)

    @property
    def available(self) -> bool:
        return self._light.available and "barra_preta" in self._light._video

    @property
    def is_on(self) -> bool | None:
        v = self._light._video.get("barra_preta")
        return None if v is None else v == 1

    async def async_turn_on(self, **kwargs) -> None:
        await self._light.async_set_video("barra_preta", 1)

    async def async_turn_off(self, **kwargs) -> None:
        await self._light.async_set_video("barra_preta", 0)
