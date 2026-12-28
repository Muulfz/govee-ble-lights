"""Saturacao e sensibilidade do DreamView da Sync Box (H6604) por BLE: 33 A9 0E|01 01 <1-100>."""
from homeassistant.components.number import NumberEntity, NumberMode

from .const import DOMAIN
from .light import MUSICA, VIDEO_MODELOS, GoveeBoundEntity

PARAMS = [("saturacao", "Saturacao", "mdi:palette"), ("sensibilidade", "Sensibilidade", "mdi:pulse"),
          ("sens_musica", "Sensibilidade musica", "mdi:music-note"), ("suavidade", "Suavidade", "mdi:tune")]


async def async_setup_entry(hass, entry, async_add_entities):
    light = getattr(hass.data[DOMAIN].get(entry.entry_id), "ble_light", None)
    if light is None:
        return
    cfg = VIDEO_MODELOS.get(light._model, {"a9": (), "modo": ()})
    chaves = cfg["a9"] + cfg["modo"] + (("sens_musica",) if light._model in MUSICA else ())
    async_add_entities([GoveeVideoNumber(light, *p) for p in PARAMS if p[0] in chaves])


class GoveeVideoNumber(GoveeBoundEntity, NumberEntity):
    _attr_should_poll = False
    _attr_native_min_value = 1
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_mode = NumberMode.SLIDER

    def __init__(self, light, chave: str, nome: str, icone: str) -> None:
        super().__init__(light)
        self._chave = chave
        self._attr_icon = icone
        self._attr_unique_id = f"{light.unique_id}_{chave}"
        self._attr_name = f"Govee {light._model} {nome}"
        if chave == "sens_musica":
            self._attr_native_min_value = 0
            self._attr_native_max_value = 99
        else:
            self._attr_native_min_value = 1
            self._attr_native_max_value = 100

    @property
    def native_min_value(self) -> float:
        return self._attr_native_min_value

    @property
    def native_max_value(self) -> float:
        return self._attr_native_max_value

    @property
    def available(self) -> bool:
        return self._light.available and self._chave in self._light._video

    @property
    def native_value(self) -> float | None:
        return self._light._video.get(self._chave)

    async def async_set_native_value(self, value: float) -> None:
        await self._light.async_set_video(
            self._chave, max(self._attr_native_min_value, min(self._attr_native_max_value, round(value))))
