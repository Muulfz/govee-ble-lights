"""Entrada HDMI da Sync Box (H6604) por BLE: escreve 33 A9 03 01 <porta>, le AA A9 03 pela luz BLE."""
from homeassistant.components.select import SelectEntity

from .const import DOMAIN
from .light import VIDEO_MODELOS

HDMI_MODELS = {"H6604"}


async def async_setup_entry(hass, entry, async_add_entities):
    light = getattr(hass.data[DOMAIN].get(entry.entry_id), "ble_light", None)
    if light is None:
        return
    novas = [GoveeHdmiSelect(light)] if light._model in HDMI_MODELS else []
    if light._model in VIDEO_MODELOS:
        novas.append(GoveeAreaSelect(light))
    async_add_entities(novas)


class GoveeHdmiSelect(SelectEntity):
    _attr_should_poll = False
    _attr_icon = "mdi:video-input-hdmi"
    _attr_options = ["1", "2", "3", "4"]

    def __init__(self, light) -> None:
        self._light = light
        self._attr_unique_id = f"{light.unique_id}_hdmi"
        self._attr_name = f"Govee {light._model} HDMI"

    async def async_added_to_hass(self) -> None:
        self._light._listeners.append(self.async_write_ha_state)

    @property
    def available(self) -> bool:
        return self._light.available

    @property
    def current_option(self) -> str | None:
        return str(self._light._hdmi) if self._light._hdmi in (1, 2, 3, 4) else None

    async def async_select_option(self, option: str) -> None:
        await self._light.async_set_hdmi(int(option))


class GoveeAreaSelect(SelectEntity):
    """Area do DreamView: Parte / Todos (byte do efeito no modo video)."""
    _attr_should_poll = False
    _attr_icon = "mdi:television-ambient-light"
    def __init__(self, light) -> None:
        self._light = light
        self._areas = VIDEO_MODELOS[light._model]["areas"]
        self._attr_options = list(self._areas.values())
        self._attr_unique_id = f"{light.unique_id}_area"
        self._attr_name = f"Govee {light._model} Area"

    async def async_added_to_hass(self) -> None:
        self._light._listeners.append(self.async_write_ha_state)

    @property
    def available(self) -> bool:
        return self._light.available and self._light.area in self._areas

    @property
    def current_option(self) -> str | None:
        return self._areas.get(self._light.area)

    async def async_select_option(self, option: str) -> None:
        await self._light.async_set_area(next(k for k, v in self._areas.items() if v == option))
