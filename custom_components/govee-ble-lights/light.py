from __future__ import annotations

import array
import asyncio
import logging
import re
import time

from enum import IntEnum
import bleak_retry_connector

from bleak import BleakClient
from homeassistant.components import bluetooth
from homeassistant.components.light import (ATTR_BRIGHTNESS, ATTR_RGB_COLOR, ATTR_EFFECT, ColorMode, LightEntity,
                                            LightEntityFeature, ATTR_COLOR_TEMP_KELVIN)

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.storage import Store
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.service import async_set_service_schema
import voluptuous as vol
import homeassistant.util.color as color_util

from .const import DOMAIN
from pathlib import Path
import json
from .govee_utils import prepareMultiplePacketsData
import base64
from . import Hub
from .govee_crypto import GoveeSession, frame, GoveeError
from .session_guard import SessionClosedError, SessionGuard, compute_poll_backoff
from datetime import timedelta

SCAN_INTERVAL = timedelta(seconds=60)
SESSION_TIMEOUT = 20  # bound lock hold time so user commands never wait 75 s
EXTRAS_POLL_INTERVAL_SECONDS = 300.0
EXTRAS_RETRY_INTERVAL_SECONDS = 60.0
SCENE_MULTIPACKET_INTERVAL_S = 0.3


_LOGGER = logging.getLogger(__name__)

UUID_CONTROL_CHARACTERISTIC = '00010203-0405-0607-0809-0a0b0c0d2b11'
EFFECT_PARSE = re.compile(r"\[(\d+)/(\d+)/(\d+)/(\d+)]")
SEGMENTED_MODELS = ['H6053', 'H6072', 'H6102', 'H6199', 'H66A1', 'H6604']
# N.o de segmentos: lidos em AA A5 1..4 (4 x [bri R G B] por pagina); o H6604 tem 14 + 1 vazio (2026-10-17)
SEGMENTS = {'H66A1': 14, 'H6604': 14}
# Branco (OpenAPI colorTemperatureK): 33 05 15 01 FF FF FF <K hi lo> FF FF FF <mascara>; o aparelho calcula o RGB
# e devolve o K no modo (AA 05 01 -> 15 01 <K hi lo>). Validado nos dois 2026-10-17.
KELVIN = {'H66A1': (2200, 6500), 'H6604': (2000, 9000)}
# Musica (Sub4Music, Govee 7.2.20): 33 05 13 <codigo> <sens 0-99> <0 dinamico|1 suave> 00 <0 cor auto|1 fixa> R G B;
# le-se igual em AA 05 01. H66A1: 16 estilos na OpenAPI, codigos BLE por mapear.
MUSICA = {'H6604': {5: "Energia", 3: "Ritmo", 4: "Espetro", 6: "Rolar"}}
MUSICA_PREFIXO = "Música - "
LUZES = {}  # entity_id -> GoveeBluetoothLight, para o servico govee_ble_lights.segmentos
# Desligar o H6604 (Sync Box) corta o video HDMI da sala: "apagar" = LEDs a preto
NO_POWER_OFF = {'H6604'}
DREAMVIEW = "DreamView"
HDMI_MODELS = {'H6604'}
VIDEO_PARAMS = {"saturacao": 0x0E, "sensibilidade": 0x01, "barra_preta": 0x0B}
# O que cada modelo aceita no DreamView. "a9": parametro proprio (33 A9 <sub> 01 v); "modo": byte dos bytes do
# modo video [00, !e, efeito, saturacao, som, j, h] (so se aplica com o DreamView ligado).
# H66A1: sem A9 0E, A9 01 aceita mas nao muda (fica 50); efeitos 8..11 aceites, nomes por identificar (o codigo esta
# no modulo on-demand pact_h6099 da app).
VIDEO_MODELOS = {
    "H6604": {"a9": ("saturacao", "sensibilidade", "barra_preta"), "modo": ("suavidade",), "areas": {8: "Parte", 9: "Todos"}},
    "H66A1": {"a9": ("barra_preta",), "modo": ("saturacao", "suavidade"), "areas": {8: "Modo 8", 9: "Modo 9", 10: "Modo 10", 11: "Modo 11"}},
}
BYTE_MODO = {"saturacao": 3, "suavidade": 6}

class LedCommand(IntEnum):
    """ A control command packet's type. """
    POWER = 0x01
    BRIGHTNESS = 0x04
    COLOR = 0x05


class LedMode(IntEnum):
    """
    The mode in which a color change happens in.
    
    Currently only manual is supported.
    """
    MANUAL = 0x02
    MICROPHONE = 0x06
    SCENES = 0x05
    SEGMENTS = 0x15


async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry, async_add_entities):
    if config_entry.entry_id in hass.data[DOMAIN]:
        hub: Hub = hass.data[DOMAIN][config_entry.entry_id]
    else:
        return

    if hub.devices is not None:
        devices = hub.devices
        for device in devices:
            if device['type'] == 'devices.types.light':
                _LOGGER.info("Adding device: %s", device)
                async_add_entities([GoveeAPILight(hub, device)])
    elif hub.address is not None:
        # A Sync Box da sala foi adicionada como H6006 por engano (2026-08-13)
        if config_entry.title.startswith("Govee_H6604") and config_entry.data.get("model") != "H6604":
            hass.config_entries.async_update_entry(config_entry, data={**config_entry.data, "model": "H6604"})
        ble_device = bluetooth.async_ble_device_from_address(hass, hub.address.upper(), False)
        hub.ble_light = GoveeBluetoothLight(hub, ble_device, config_entry)  # usado pelo switch/select
        async_add_entities([hub.ble_light])
        if not hass.services.has_service("govee_ble_lights", "segmentos"):
            async def segmentos(call):
                for eid in call.data["entity_id"]:
                    if eid not in LUZES:
                        raise HomeAssistantError(f"{eid} nao e uma luz Govee por Bluetooth")
                    await LUZES[eid].async_set_segments(
                        call.data.get("segmentos"), call.data.get("rgb_color"), call.data.get("brightness_pct"))
            hass.services.async_register("govee_ble_lights", "segmentos", segmentos, vol.Schema({
                vol.Required("entity_id"): cv.entity_ids,
                vol.Optional("segmentos"): vol.All(cv.ensure_list, [vol.All(vol.Coerce(int), vol.Range(min=1, max=16))]),
                vol.Optional("rgb_color"): vol.All(vol.ExactSequence((cv.byte,) * 3), vol.Coerce(tuple)),
                vol.Optional("brightness_pct"): vol.All(vol.Coerce(int), vol.Range(min=1, max=100)),
            }))
            # descricao em memoria: sem ela o HA procura um services.yaml de "govee_ble_lights" e regista ERROR
            async_set_service_schema(hass, "govee_ble_lights", "segmentos", {
                "name": "Segmentos Govee", "description": "Cor e/ou brilho so de alguns segmentos (1..14; sem lista = todos).",
                "fields": {"entity_id": {"required": True, "selector": {"entity": {"domain": "light"}}},
                           "segmentos": {"example": [1, 2, 3], "selector": {"object": {}}},
                           "rgb_color": {"example": [255, 0, 0], "selector": {"color_rgb": {}}},
                           "brightness_pct": {"selector": {"number": {"min": 1, "max": 100}}}}})


class GoveeAPILight(LightEntity, dict):
    _attr_color_mode = ColorMode.RGB

    def __init__(self, hub: Hub, device: dict) -> None:
        """Initialize an API light."""
        super().__init__()

        self.hub = hub

        self._state = None
        self._brightness = None

        self.device_data = device
        self.sku = self.device_data["sku"]
        self.device = self.device_data["device"]

        self._attr_name = device["deviceName"]

        color_modes: set[ColorMode] = set()

        for cap in device["capabilities"]:
            if cap['instance'] == 'powerSwitch':
                color_modes.add(ColorMode.ONOFF)
            if cap['instance'] == 'brightness':
                color_modes.add(ColorMode.BRIGHTNESS)
            if cap['instance'] == 'colorTemperatureK':
                color_modes.add(ColorMode.COLOR_TEMP)
                self._attr_min_color_temp_kelvin = cap['parameters']['range']['min']
                self._attr_max_color_temp_kelvin = cap['parameters']['range']['max']
                self._attr_min_mireds = color_util.color_temperature_kelvin_to_mired(self._attr_min_color_temp_kelvin)
                self._attr_max_mireds = color_util.color_temperature_kelvin_to_mired(self._attr_max_color_temp_kelvin)
            if cap['instance'] == 'colorRgb':
                color_modes.add(ColorMode.RGB)
            if cap['instance'] == 'lightScene':
                self._attr_supported_features = LightEntityFeature(
                    LightEntityFeature.EFFECT | LightEntityFeature.FLASH | LightEntityFeature.TRANSITION
                )

        if ColorMode.ONOFF in color_modes:
            self._attr_supported_color_modes = {ColorMode.ONOFF}
        if ColorMode.BRIGHTNESS in color_modes:
            self._attr_supported_color_modes = {ColorMode.BRIGHTNESS}
        if ColorMode.COLOR_TEMP in color_modes:
            self._attr_supported_color_modes = {ColorMode.COLOR_TEMP}
        if ColorMode.RGB in color_modes:
            self._attr_supported_color_modes = {ColorMode.RGB}

        self._state = None
        self._brightness = None
        self.update_scenes()

    async def async_update(self):
        """Retrieve latest state."""
        _LOGGER.info("Updating device: %s", self.device_data)

        state = await self.hub.api.get_device_state(self.sku, self.device)
        for cap in state["capabilities"]:
            if cap['instance'] == 'powerSwitch':
                self._state = cap['state']['value'] == 1
            if cap['instance'] == 'brightness':
                self._brightness = cap['state']['value']
            if cap['instance'] == 'colorTemperatureK':
                value = cap['state']['value']
                if value != 0:
                    self._attr_color_temp_kelvin = value
                    self._attr_color_temp = color_util.color_temperature_kelvin_to_mired(value)
            if cap['instance'] == 'colorRgb':
                num = cap['state']['value']
                self._attr_rgb_color = ((num >> 16) & 0xFF, (num >> 8) & 0xFF, num & 0xFF)

    async def update_scenes(self):
        if LightEntityFeature.EFFECT in self.supported_features:
            if self._attr_effect_list is None or len(self._attr_effect_list) == 0:
                _LOGGER.info("Updating device effects: %s", self.device_data)

                store = Store(self.hass, 1, f"{DOMAIN}/effect_list_{self.sku}.json")
                scenes = await self.hub.api.list_scenes(self.sku, self.device)

                await store.async_save(scenes)

                self._attr_effect_list = [scene['name'] for scene in scenes]

    @property
    def name(self) -> str:
        return self._attr_name

    @property
    def unique_id(self) -> str:
        return self.device

    @property
    def brightness(self):
        return self._brightness

    @property
    def is_on(self) -> bool | None:
        return self._state

    async def async_turn_on(self, **kwargs) -> None:
        self._state = True

        if ATTR_BRIGHTNESS in kwargs:
            brightness = kwargs.get(ATTR_BRIGHTNESS, 255)
            await self.hub.api.set_brightness(self.sku, self.device, (brightness / 255) * 100)
            self._brightness = brightness

        if ATTR_RGB_COLOR in kwargs:
            red, green, blue = kwargs.get(ATTR_RGB_COLOR)
            await self.hub.api.set_color_rgb(self.sku, self.device, red, green, blue)

        if ATTR_COLOR_TEMP_KELVIN in kwargs:
            kelvin = kwargs.get(ATTR_COLOR_TEMP_KELVIN)
            await self.hub.api.set_color_temp(self.sku, self.device, kelvin)

        if ATTR_EFFECT in kwargs:
            effect_name = kwargs.get(ATTR_EFFECT)
            store = Store(self.hass, 1, f"{DOMAIN}/effect_list_{self.sku}.json")
            scenes = (
                scene for scene in await store.async_load()
                if scene['name'] == effect_name
            )
            scene = next(scenes)
            _LOGGER.info("Set scene: %s", scene)
            await self.hub.api.set_scene(self.sku, self.device, scene['value'])

        await self.hub.api.toggle_power(self.sku, self.device, 1)

    async def async_turn_off(self, **kwargs) -> None:
        await self.hub.api.toggle_power(self.sku, self.device, 0)
        self._state = False


class GoveeBluetoothLight(LightEntity):
    """Luz Govee por BLE, com encriptacao V1/V2 e estado lido do aparelho (govee_crypto)."""
    _attr_color_mode = ColorMode.RGB
    _attr_supported_color_modes = {ColorMode.RGB}
    # flash/transition kwargs are not handled in async_turn_on, so they are not advertised.
    _attr_supported_features = LightEntityFeature(LightEntityFeature.EFFECT)

    def __init__(self, hub: Hub, ble_device, config_entry: ConfigEntry) -> None:
        """Initialize an bluetooth light."""
        self._mac = hub.address
        self._model = config_entry.data["model"]
        self._is_segmented = self._model in SEGMENTED_MODELS
        n = SEGMENTS.get(self._model, 15)
        self._mask = bytes(0xFF if 8 * (i + 1) <= n else (1 << (n - 8 * i)) - 1 for i in range(-(-n // 8)))
        if self._model in KELVIN:
            self._attr_supported_color_modes = {ColorMode.RGB, ColorMode.COLOR_TEMP}
            self._attr_min_color_temp_kelvin, self._attr_max_color_temp_kelvin = KELVIN[self._model]
        self._kelvin = None  # lido do modo (15 01 <K>): so com branco
        self._segmentos = None  # [(bri, R, G, B)] por segmento, lidos em modo cor
        self._musica = bytes([0x13, 5, 99, 0, 0, 0, 0xFF, 0, 0])  # ultimo modo musica (ou o padrao da app)
        self._ble_device = ble_device
        self._state = None
        self._brightness = None
        self._mode = None
        self._mode_bytes = None
        self._gradient = None
        self._hdmi = None
        self._rgb = None
        self._listeners = []  # switch/select do gradiente e HDMI
        self._dreamview = None  # [00 + 6 bytes] do ultimo modo video lido no aparelho
        self._video = {}  # H6604: saturacao / sensibilidade / barra_preta (AA A9 0E / 01 / 0B)
        self._scenes = {}
        self._scene_by_code = {}
        self._failures = 0
        self._sessions = SessionGuard(SESSION_TIMEOUT)
        self._store = None
        self._extras_next_due = 0.0
        self._poll_backoff_until = 0.0
        self._poll_in_flight = False

    async def async_will_remove_from_hass(self) -> None:
        await self.async_shutdown()
        LUZES.pop(self.entity_id, None)

    async def async_shutdown(self) -> None:
        """Cancela a conversa em curso e as ordens ainda à espera dela."""
        # Ao recarregar a entrada, não deixar uma ordem que esperava o trinco
        # chegar ao aparelho depois de a luz já ter sido removida.
        await self._sessions.cancel_all()

    async def async_added_to_hass(self) -> None:
        LUZES[self.entity_id] = self
        self._store = Store(self.hass, 1, f"{DOMAIN}/dreamview_{self.unique_id}")
        saved = await self._store.async_load() or {}
        saved_hex = saved.get("bytes") if isinstance(saved, dict) else None
        if saved_hex:
            dreamview = None
            if isinstance(saved_hex, str):
                try:
                    candidate = bytes.fromhex(saved_hex)
                    if len(candidate) == 7 and candidate[0] == 0x00:
                        dreamview = candidate
                except ValueError:
                    dreamview = None
            if dreamview is None:
                _LOGGER.warning("Govee %s: ignoring invalid stored DreamView bytes", self._model)
            else:
                self._dreamview = dreamview
                cfg = VIDEO_MODELOS.get(self._model)
                if cfg:
                    for chave in cfg["modo"]:
                        if len(self._dreamview) > BYTE_MODO[chave]:
                            self._video[chave] = self._dreamview[BYTE_MODO[chave]]
        # Biblioteca de cenas do proprio SKU (app2.govee.com/appsku/v1/light-effect-libraries?sku=..., 2026-10-13):
        # uma cena por lightEffect -> (sceneCode, scenceParam em bytes ou None)
        path = Path(__file__).parent / "jsons" / (self._model + ".json")
        lib = await self.hass.async_add_executor_job(
            lambda: json.loads(path.read_text()) if path.exists() else None)
        self._scenes = {}
        for category in (lib or {}).get('data', {}).get('categories', []):
            for scene in category['scenes']:
                for le in scene['lightEffects']:
                    name = f"{category['categoryName']} - {scene['sceneName']}".replace("\xa0", " ")
                    if len(scene['lightEffects']) > 1 or name in self._scenes:
                        name += f" - {le['scenceName'] or le['sceneCode']}"
                    self._scenes[name] = (le['sceneCode'], base64.b64decode(le['scenceParam']) if le.get('scenceParam') else None)
        self._scene_by_code = {code: name for name, (code, _) in self._scenes.items()}

    @property
    def effect_list(self) -> list[str] | None:
        return [DREAMVIEW, *(MUSICA_PREFIXO + n for n in MUSICA.get(self._model, {}).values()), *(self._scenes or {})]

    @property
    def effect(self) -> str | None:
        if self._mode == 0x00:
            return DREAMVIEW
        if self._mode == 0x13 and self._mode_bytes:
            n = MUSICA.get(self._model, {}).get(self._mode_bytes[1])
            return MUSICA_PREFIXO + n if n else None
        if self._mode in (0x04, 0xA1) and self._mode_bytes and self._scenes:  # cena: <code lo> <code hi>
            return self._scene_by_code.get(int.from_bytes(self._mode_bytes[1:3], "little"))
        return None

    @property
    def name(self) -> str:
        return f"Govee {self._model}"

    @property
    def unique_id(self) -> str:
        """Return a unique, Home Assistant friendly identifier for this entity."""
        return self._mac.replace(":", "")

    @property
    def available(self) -> bool:
        return self._failures < 5

    @property
    def brightness(self):
        return self._brightness

    @property
    def rgb_color(self):
        return self._rgb

    @property
    def color_mode(self) -> ColorMode:
        return ColorMode.COLOR_TEMP if self._kelvin and self._model in KELVIN else ColorMode.RGB

    @property
    def color_temp_kelvin(self) -> int | None:
        return self._kelvin

    @property
    def is_on(self) -> bool | None:
        """Return true if light is on."""
        return self._state

    @property
    def extra_state_attributes(self) -> dict:
        return {"modelo": self._model, "modo": None if self._mode is None else f"{self._mode:02x}",
                "dreamview_bytes": self._dreamview.hex(" ") if self._dreamview else None,
                "segmentos_rgb": [list(x[1:]) for x in self._segmentos] if self._segmentos else None,
                "segmentos_brilho": [x[0] for x in self._segmentos] if self._segmentos else None,
                "ble_falhas": self._failures,
                "poll_backoff_restante_s": max(0, round(self._poll_backoff_until - time.monotonic())) if self._poll_backoff_until else 0}

    def _adv_encrypted(self) -> bool:
        """Flag 0x40 no manufacturer data 0x88xx do anuncio (BleUtil.parseBleBroadcastPact)."""
        info = bluetooth.async_last_service_info(self.hass, self._mac.upper(), False)
        return bool(info) and any(k >> 8 == 0x88 and k & 0x40 for k in info.manufacturer_data)

    def _notify_listeners(self) -> None:
        for notify in list(self._listeners):
            try:
                notify()
            except Exception as err:
                _LOGGER.debug("Govee %s: listener ignorado por erro: %s", self._model, err)

    async def _session(self, work, *, urgent: bool = False):
        async def run_session():
            dev = bluetooth.async_ble_device_from_address(self.hass, self._mac.upper(), True) or self._ble_device
            if dev is None:
                raise HomeAssistantError(f"Govee {self._model} fora do alcance do Bluetooth")
            async with GoveeSession(dev, self._adv_encrypted()) as s:
                return await work(s)

        try:
            res = await self._sessions.run(run_session, urgent=urgent)
            if urgent:
                # A confirmed user command restores availability immediately.
                had_failures = self._failures > 0
                self._failures = 0
                self._poll_backoff_until = 0.0
                if had_failures:
                    self._notify_listeners()
            return res
        except SessionClosedError as err:
            raise HomeAssistantError(
                f"Govee {self._model}: a entrada está a descarregar"
            ) from err
        except Exception as err:
            # Cinco falhas seguidas tornam a luz indisponível; leituras também entram em backoff BLE.
            self._failures += 1
            self._poll_backoff_until = time.monotonic() + compute_poll_backoff(self._failures)
            if self.hass:
                self.async_write_ha_state()
            self._notify_listeners()
            if isinstance(err, HomeAssistantError):
                raise
            raise HomeAssistantError(f"Govee {self._model}: {err}") from err

    async def _read_state(self, s: GoveeSession, full: bool = True) -> None:
        # Core (3 requests): power, brightness, mode. Validate lengths before mutating state.
        power = await s.request(frame(0xAA, 0x01))
        if len(power) < 3:
            raise GoveeError(f"Govee {self._model}: short AA 01 response ({len(power)} bytes)")
        bri = await s.request(frame(0xAA, 0x04))
        if len(bri) < 3:
            raise GoveeError(f"Govee {self._model}: short AA 04 response ({len(bri)} bytes)")
        mode = await s.request(frame(0xAA, 0x05, [0x01]))
        if len(mode) < 9:
            raise GoveeError(f"Govee {self._model}: short AA 05 response ({len(mode)} bytes)")
        self._state = power[2] == 1
        self._brightness = min(255, max(1, round(bri[2] * 255 / 100)))
        self._mode, self._mode_bytes = mode[2], bytes(mode[2:9])
        if self._mode == 0x00 and bytes(mode[2:9]) != self._dreamview:
            self._dreamview = bytes(mode[2:9])
            if self._store is not None:
                await self._store.async_save({"bytes": self._dreamview.hex()})
        self._kelvin = (int.from_bytes(mode[4:6], "big") or None) if self._mode == 0x15 and mode[3] == 0x01 else None
        if self._mode == 0x13 and len(mode) >= 11:
            self._musica = bytes(mode[2:11])
        if self._model in MUSICA:
            self._video["sens_musica"] = min(99, max(0, self._musica[2]))
        cfg = VIDEO_MODELOS.get(self._model)
        if cfg:
            for chave in cfg["modo"]:
                if self._dreamview and len(self._dreamview) > BYTE_MODO[chave]:
                    self._video[chave] = self._dreamview[BYTE_MODO[chave]]

        if full:
            # Extras (segments pages, gradient, HDMI, video A9 params) — bounded frequency.
            # Each group is isolated: a failing extra keeps its cached value and never
            # fails the healthy core poll; failed extras are retried sooner.
            extras_failed = False
            if self._mode in (0x15, 0x02, 0x0B, 0x0D):
                try:
                    n = SEGMENTS.get(self._model, 0)
                    seg = []
                    for pagina in range(1, max(1, -(-n // 4)) + 1):
                        c = await s.request(frame(0xAA, 0xA5, [pagina]), 3)
                        if len(c) < 19:
                            raise GoveeError(f"Govee {self._model}: short AA A5 response ({len(c)} bytes)")
                        seg += [tuple(c[3 + 4 * i:7 + 4 * i]) for i in range(4)]
                    if seg:
                        self._rgb = seg[0][1:]
                    self._segmentos = seg[:n] or None
                except Exception as err:
                    extras_failed = True
                    _LOGGER.debug("Govee %s: segment readout failed, keeping cache: %s", self._model, err)
            else:
                self._segmentos = None
            try:
                gradient_resp = await s.request(frame(0xAA, 0xA3))
                if len(gradient_resp) < 3:
                    raise GoveeError(f"Govee {self._model}: short AA A3 response ({len(gradient_resp)} bytes)")
                self._gradient = gradient_resp[2] == 1
            except Exception as err:
                extras_failed = True
                _LOGGER.debug("Govee %s: gradient readout failed, keeping cache: %s", self._model, err)
            if self._model in HDMI_MODELS:
                try:
                    hdmi_resp = await s.request(frame(0xAA, 0xA9, [0x03]), 3)
                    if len(hdmi_resp) < 5:
                        raise GoveeError(f"Govee {self._model}: short AA A9 response ({len(hdmi_resp)} bytes)")
                    self._hdmi = hdmi_resp[4]
                except Exception as err:
                    extras_failed = True
                    _LOGGER.debug("Govee %s: HDMI readout failed, keeping cache: %s", self._model, err)
            if cfg:
                for chave in cfg["a9"]:
                    try:
                        a9_resp = await s.request(frame(0xAA, 0xA9, [VIDEO_PARAMS[chave]]), 3)
                        if len(a9_resp) < 5:
                            raise GoveeError(
                                f"Govee {self._model}: short AA A9 response ({len(a9_resp)} bytes)")
                        self._video[chave] = a9_resp[4]
                    except Exception as err:
                        extras_failed = True
                        _LOGGER.debug(
                            "Govee %s: video param %s readout failed, keeping cache: %s",
                            self._model, chave, err)
            self._extras_next_due = time.monotonic() + (
                EXTRAS_RETRY_INTERVAL_SECONDS if extras_failed else EXTRAS_POLL_INTERVAL_SECONDS)

        self._failures = 0
        self._poll_backoff_until = 0.0
        self._notify_listeners()

    async def async_update(self) -> None:
        now = time.monotonic()
        if self._poll_in_flight:
            _LOGGER.debug("Govee %s: leitura anterior ainda em curso; a ignorar sobreposicao", self._model)
            return
        if self._failures > 0 and now < self._poll_backoff_until:
            _LOGGER.debug("Govee %s: leitura adiada por backoff BLE (%s falhas seguidas)", self._model, self._failures)
            return
        full = self._gradient is None or now >= self._extras_next_due
        self._poll_in_flight = True
        try:
            await self._session(lambda s: self._read_state(s, full=full), urgent=False)
        except Exception as err:
            _LOGGER.debug("Govee %s: leitura falhou (%s/5): %s", self._model, self._failures, err)
        finally:
            self._poll_in_flight = False

    async def async_set_gradient(self, on: bool) -> None:
        async def work(s: GoveeSession):
            await s.request(frame(0x33, 0xA3, [1 if on else 0]))
        await self._session(work, urgent=True)
        self._gradient = bool(on)
        self._notify_listeners()
        self.async_write_ha_state()

    async def async_set_hdmi(self, port: int) -> None:
        async def work(s: GoveeSession):
            await s.request(frame(0x33, 0xA9, [0x03, 0x01, port]))
            # Single quick readback to catch Sync Box port refusal without 10 extra queries.
            resp = await s.request(frame(0xAA, 0xA9, [0x03]), 3)
            if len(resp) < 5:
                raise GoveeError(f"Govee {self._model}: short AA A9 response ({len(resp)} bytes)")
            return resp[4]
        got = await self._session(work, urgent=True)
        self._hdmi = got
        if got != port:
            _LOGGER.warning("Govee %s: pedi HDMI %s mas o aparelho diz %s", self._model, port, got)
        self._notify_listeners()
        self.async_write_ha_state()

    async def async_set_video(self, chave: str, valor: int) -> None:
        """Saturacao/sensibilidade 1-100, barra preta 0/1: 33 A9 <sub> 01 <valor>, ou o byte do modo video."""
        if chave == "sens_musica":
            return await self._set_musica(2, max(0, min(99, int(valor))))
        if chave in VIDEO_MODELOS.get(self._model, {}).get("modo", ()):
            return await self._set_byte_dreamview(BYTE_MODO[chave], int(valor))

        async def work(s: GoveeSession):
            await s.request(frame(0x33, 0xA9, [VIDEO_PARAMS[chave], 0x01, int(valor)]))
        await self._session(work, urgent=True)
        self._video[chave] = int(valor)
        self._notify_listeners()
        self.async_write_ha_state()

    @property
    def area(self) -> int | None:
        return self._dreamview[2] if self._dreamview and len(self._dreamview) > 2 else None

    async def async_set_area(self, valor: int) -> None:
        await self._set_byte_dreamview(2, valor)

    async def async_set_dreamview_voice(self, on: bool) -> None:
        await self._set_byte_dreamview(4, 1 if on else 0)

    async def _set_byte_dreamview(self, idx: int, valor: int) -> None:
        """Change one byte of the stored video mode; apply now when DreamView is on."""
        idx_int = int(idx)
        valor_int = int(valor)
        if not self._dreamview:
            raise HomeAssistantError("Ainda nao li o DreamView deste aparelho: liga-o uma vez na app Govee")
        if not 0 <= idx_int < len(self._dreamview):
            raise HomeAssistantError(f"Govee {self._model}: DreamView byte index out of range: {idx_int}")
        if not 0 <= valor_int <= 255:
            raise HomeAssistantError(f"Govee {self._model}: DreamView byte value out of range: {valor_int}")

        def commit_dreamview(candidate_bytes: bytes) -> None:
            cfg = VIDEO_MODELOS.get(self._model)
            self._dreamview = candidate_bytes
            for chave in (cfg["modo"] if cfg else ()):
                if BYTE_MODO.get(chave) == idx_int:
                    self._video[chave] = valor_int

        if self._mode == 0x00:
            async def work(s: GoveeSession):
                # Commit RAM inside the session lock (before SessionGuard._release hands
                # over to a queued task): SessionGuard runs work in an inner task, so a
                # commit after `await self._session` would run only after the next
                # queued work has already read the stale bytes.
                if not self._dreamview:
                    raise HomeAssistantError(
                        "Ainda nao li o DreamView deste aparelho: liga-o uma vez na app Govee")
                if not 0 <= idx_int < len(self._dreamview):
                    raise HomeAssistantError(
                        f"Govee {self._model}: DreamView byte index out of range: {idx_int}")
                candidate = bytearray(self._dreamview)
                candidate[idx_int] = valor_int
                candidate_bytes = bytes(candidate)
                if self._mode == 0x00:
                    await s.request(frame(0x33, LedCommand.COLOR, candidate_bytes))
                # Commit RAM inside the lock either way: mode active already sent the
                # confirmed frame; mode changed while queued stores the byte locally.
                commit_dreamview(candidate_bytes)
                return candidate_bytes

            candidate_bytes = await self._session(work, urgent=True)
        else:
            # Outside DreamView there is no session and no await in this RMW.
            candidate = bytearray(self._dreamview)
            candidate[idx_int] = valor_int
            candidate_bytes = bytes(candidate)
            commit_dreamview(candidate_bytes)

        try:
            if self._store is not None:
                await self._store.async_save({"bytes": self._dreamview.hex()})
        except Exception as err:
            # The device already confirmed these bytes; RAM must stay truthful to it.
            _LOGGER.warning("Govee %s: failed to persist DreamView bytes: %s", self._model, err)
        self._notify_listeners()
        self.async_write_ha_state()

    async def _set_musica(self, idx: int, valor: int) -> None:
        """Change one byte of the music mode; apply now when in music, otherwise keep it stored."""
        idx_int = int(idx)
        valor_int = int(valor)
        if not 0 <= idx_int < 9:
            raise HomeAssistantError(f"Govee {self._model}: music byte index out of range: {idx_int}")
        if not 0 <= valor_int <= 255:
            raise HomeAssistantError(f"Govee {self._model}: music byte value out of range: {valor_int}")

        def commit_musica(candidate_bytes: bytes) -> None:
            self._musica = candidate_bytes
            self._video["sens_musica"] = min(99, max(0, self._musica[2]))

        if self._mode == 0x13:
            async def work(s: GoveeSession):
                base = bytes(self._musica) if self._musica else b""
                candidate = bytearray(base.ljust(9, b"\0")[:9])
                candidate[idx_int] = valor_int
                candidate_bytes = bytes(candidate)
                if self._mode == 0x13:
                    await s.request(frame(0x33, LedCommand.COLOR, candidate_bytes))
                commit_musica(candidate_bytes)
                return candidate_bytes

            await self._session(work, urgent=True)
        else:
            base = bytes(self._musica) if self._musica else b""
            candidate = bytearray(base.ljust(9, b"\0")[:9])
            candidate[idx_int] = valor_int
            commit_musica(bytes(candidate))

        self._notify_listeners()
        self.async_write_ha_state()

    async def async_set_segments(self, segmentos, rgb, brilho) -> None:
        """Cor e/ou brilho so de alguns segmentos (1..N; sem lista = todos)."""
        n = SEGMENTS.get(self._model)
        if not n:
            raise HomeAssistantError(f"Govee {self._model}: sem segmentos conhecidos")
        if not rgb and not brilho:
            raise HomeAssistantError("Indica rgb_color e/ou brightness_pct")
        idx = sorted({i - 1 for i in (segmentos or range(1, n + 1))})
        if any(not 0 <= i < n for i in idx):
            raise HomeAssistantError(f"Govee {self._model}: segmentos de 1 a {n}")
        m = sum(1 << i for i in idx)
        mask = bytes([m & 0xFF, m >> 8])

        async def work(s: GoveeSession):
            await s.request(frame(0x33, LedCommand.POWER, [0x1]))
            if rgb:
                await s.request(frame(0x33, LedCommand.COLOR, bytes([LedMode.SEGMENTS, 0x01, *rgb, 0, 0, 0, 0, 0]) + mask))
            if brilho:
                await s.request(frame(0x33, LedCommand.COLOR, bytes([LedMode.SEGMENTS, 0x02, int(brilho)]) + mask))
        await self._session(work, urgent=True)

        self._state = True
        self._kelvin = None
        self._mode = 0x15
        self._mode_bytes = bytes([0x15, 0x01])
        segs = list(self._segmentos) if self._segmentos and len(self._segmentos) >= n else [(100, 255, 255, 255)] * n
        for i in idx:
            old = segs[i]
            segs[i] = (int(round(brilho)) if brilho else old[0], *(tuple(rgb) if rgb else old[1:]))
        self._segmentos = segs[:n]
        if 0 in idx and rgb:
            self._rgb = tuple(rgb)
        self._notify_listeners()
        self.async_write_ha_state()

    def _branco(self, kelvin) -> bytes:
        lo, hi = KELVIN[self._model]
        k = max(lo, min(hi, int(kelvin)))
        return frame(0x33, LedCommand.COLOR,
                     bytes([LedMode.SEGMENTS, 0x01, 0xFF, 0xFF, 0xFF, k >> 8, k & 0xFF, 0xFF, 0xFF, 0xFF]) + self._mask)

    def _color(self, red, green, blue) -> bytes:
        if self._is_segmented:
            return frame(0x33, LedCommand.COLOR,
                         bytes([LedMode.SEGMENTS, 0x01, red, green, blue, 0, 0, 0, 0, 0]) + self._mask)
        return frame(0x33, LedCommand.COLOR, [LedMode.MANUAL, red, green, blue])

    async def async_turn_on(self, **kwargs) -> None:
        effect = kwargs.get(ATTR_EFFECT) or ""
        if effect == DREAMVIEW and not self._dreamview:
            raise HomeAssistantError("Ainda nao li o DreamView deste aparelho: liga-o uma vez na app Govee")

        musica_frame = None
        if effect.startswith(MUSICA_PREFIXO):
            code = next((c for c, n in MUSICA.get(self._model, {}).items() if MUSICA_PREFIXO + n == effect), None)
            if code is None:
                raise HomeAssistantError(f"Govee {self._model}: unknown music effect: {effect}")
            musica_frame = bytes([0x13, code]) + self._musica[2:]

        scene_info = None
        if effect and effect != DREAMVIEW and not effect.startswith(MUSICA_PREFIXO):
            scenes = self._scenes or {}
            if effect not in scenes:
                raise HomeAssistantError(f"Govee {self._model}: unknown scene effect: {effect}")
            scene_info = scenes[effect]

        async def work(s: GoveeSession):
            await s.request(frame(0x33, LedCommand.POWER, [0x1]))
            if ATTR_BRIGHTNESS in kwargs:
                pct = max(1, round(kwargs[ATTR_BRIGHTNESS] * 100 / 255))
                await s.request(frame(0x33, LedCommand.BRIGHTNESS, [pct]))
            if ATTR_RGB_COLOR in kwargs:
                await s.request(self._color(*kwargs[ATTR_RGB_COLOR]))
            if ATTR_COLOR_TEMP_KELVIN in kwargs and self._model in KELVIN:
                await s.request(self._branco(kwargs[ATTR_COLOR_TEMP_KELVIN]))
            if effect == DREAMVIEW:
                await s.request(frame(0x33, LedCommand.COLOR, self._dreamview))
            elif musica_frame is not None:
                await s.request(frame(0x33, LedCommand.COLOR, musica_frame))
            elif scene_info is not None:
                code, param = scene_info
                if param:
                    for command in prepareMultiplePacketsData(0xa3, array.array('B', [0x02]), array.array('B', param)):
                        await s.send(bytes(command))
                        await asyncio.sleep(SCENE_MULTIPACKET_INTERVAL_S)
                await s.request(frame(0x33, LedCommand.COLOR, [0x04, code & 0xFF, code >> 8]))

        # s.request on 0x33 frames already waits for the device ACK; reflect confirmed intent locally.
        await self._session(work, urgent=True)

        self._state = True
        if ATTR_BRIGHTNESS in kwargs:
            self._brightness = int(kwargs[ATTR_BRIGHTNESS])
        if ATTR_RGB_COLOR in kwargs:
            self._rgb = tuple(kwargs[ATTR_RGB_COLOR])
            self._kelvin = None
            self._mode = 0x15
        if ATTR_COLOR_TEMP_KELVIN in kwargs and self._model in KELVIN:
            lo, hi = KELVIN[self._model]
            self._kelvin = max(lo, min(hi, int(kwargs[ATTR_COLOR_TEMP_KELVIN])))
            self._mode = 0x15
        if effect == DREAMVIEW:
            self._mode = 0x00
            self._mode_bytes = bytes(self._dreamview) if self._dreamview else b"\x00"
            self._kelvin = None
        elif musica_frame is not None:
            self._musica = musica_frame
            self._mode = 0x13
            self._mode_bytes = bytes(musica_frame[:7])
            self._kelvin = None
            self._video["sens_musica"] = min(99, max(0, musica_frame[2]))
        elif scene_info is not None:
            self._mode = 0x04
            self._mode_bytes = bytes([0x04, scene_info[0] & 0xFF, scene_info[0] >> 8])
            self._kelvin = None
        self._notify_listeners()
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs) -> None:
        async def work(s: GoveeSession):
            if self._model in NO_POWER_OFF:
                await s.request(self._color(0, 0, 0))
                # Single power read keeps Sync Box is_on semantics without full 10-query scan.
                resp = await s.request(frame(0xAA, 0x01))
                if len(resp) < 3:
                    raise GoveeError(f"Govee {self._model}: short AA 01 response ({len(resp)} bytes)")
                return resp[2] == 1
            await s.request(frame(0x33, LedCommand.POWER, [0x0]))
            return False
        power_state = await self._session(work, urgent=True)
        self._state = power_state
        if self._model in NO_POWER_OFF:
            # The LEDs were painted black: cache the segmented color mode locally,
            # exactly as async_turn_on(ATTR_RGB_COLOR) does, so effect is None and a
            # later DreamView byte edit (suavidade, voice) does not re-light the strip.
            self._mode = 0x15
            self._mode_bytes = bytes([0x15, 0x01])
            self._kelvin = None
            self._rgb = (0, 0, 0)
            n = SEGMENTS.get(self._model, 0)
            if n:
                segs = (list(self._segmentos) if self._segmentos and len(self._segmentos) >= n
                        else [(100, 255, 255, 255)] * n)
                self._segmentos = [(seg[0], 0, 0, 0) for seg in segs[:n]]
        self._notify_listeners()
        self.async_write_ha_state()


class GoveeBoundEntity:
    """Shared lifecycle helper for switch/select/number entities bound to a BLE light."""

    def __init__(self, light) -> None:
        self._light = light

    async def async_added_to_hass(self) -> None:
        if self.async_write_ha_state not in self._light._listeners:
            self._light._listeners.append(self.async_write_ha_state)

    async def async_will_remove_from_hass(self) -> None:
        if self.async_write_ha_state in self._light._listeners:
            self._light._listeners.remove(self.async_write_ha_state)
