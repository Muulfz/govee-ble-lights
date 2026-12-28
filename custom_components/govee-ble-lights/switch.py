"""Gradiente do Govee por BLE. O estado e lido pela luz BLE da mesma entrada (AA A3)."""
from homeassistant.components.switch import SwitchEntity

from .const import DOMAIN
from .light import VIDEO_MODELOS, GoveeBoundEntity


async def async_setup_entry(hass, entry, async_add_entities):
    light = getattr(hass.data[DOMAIN].get(entry.entry_id), "ble_light", None)
    if light is not None:
        entities = [GoveeGradientSwitch(light)]
        if "barra_preta" in VIDEO_MODELOS.get(light._model, {}).get("a9", ()):
            entities.append(GoveeBarraPretaSwitch(light))
        if light._model in VIDEO_MODELOS:
            entities.append(GoveeDreamViewVoiceSwitch(light))
        async_add_entities(entities)


class GoveeGradientSwitch(GoveeBoundEntity, SwitchEntity):
    _attr_should_poll = False
    _attr_icon = "mdi:gradient-horizontal"

    def __init__(self, light) -> None:
        super().__init__(light)
        self._attr_unique_id = f"{light.unique_id}_gradient"
        self._attr_name = f"Govee {light._model} Gradiente"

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


class GoveeBarraPretaSwitch(GoveeBoundEntity, SwitchEntity):
    """Eliminacao da barra preta no DreamView da Sync Box (A9 0B)."""
    _attr_should_poll = False
    _attr_icon = "mdi:fit-to-screen-outline"

    def __init__(self, light) -> None:
        super().__init__(light)
        self._attr_unique_id = f"{light.unique_id}_barra_preta"
        self._attr_name = f"Govee {light._model} Barra preta"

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


class GoveeDreamViewVoiceSwitch(GoveeBoundEntity, SwitchEntity):
    """DreamView voice flag (video mode byte 4)."""
    _attr_should_poll = False
    _attr_icon = "mdi:microphone"

    def __init__(self, light) -> None:
        super().__init__(light)
        self._attr_unique_id = f"{light.unique_id}_voz_video"
        self._attr_name = f"Govee {light._model} Voz video"

    @property
    def available(self) -> bool:
        return self._light.available and self._light._dreamview is not None and len(self._light._dreamview) >= 7

    @property
    def is_on(self) -> bool | None:
        if self._light._dreamview is None or len(self._light._dreamview) < 5:
            return None
        return self._light._dreamview[4] == 1

    async def async_turn_on(self, **kwargs) -> None:
        await self._light.async_set_dreamview_voice(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._light.async_set_dreamview_voice(False)
