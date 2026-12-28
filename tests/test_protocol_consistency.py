"""Offline protocol-consistency tests for the Govee BLE integration.

No BLE sockets, no Home Assistant instance, no network: the plugin package is
loaded with stubbed Home Assistant / bleak modules (same pattern as
test_govee_priority_and_poll.py) and driven through scripted fake sessions.
This file is copied flat into a temporary directory by scripts/run_tests.py,
next to the plugin modules and a synthetic keys.json in that directory only.
"""
from __future__ import annotations

import array
import asyncio
import enum
import importlib
import importlib.util
import sys
import time
import types
import unittest
from pathlib import Path
from types import SimpleNamespace

_FLAT_SG = Path(__file__).with_name("session_guard.py")
COMP = _FLAT_SG.parent if _FLAT_SG.exists() else Path(__file__).resolve().parents[1] / "custom_components" / "govee-ble-lights"
PKG_NAME = "govee_proto_real"
DOMAIN = "govee-ble-lights"
DREAMVIEW_BYTES = bytes.fromhex("00 00 08 32 00 02 32")


def _mkmod(name: str, **attrs) -> types.ModuleType:
    mod = sys.modules.get(name)
    if mod is None:
        mod = types.ModuleType(name)
        sys.modules[name] = mod
    for key, value in attrs.items():
        setattr(mod, key, value)
    if "." in name:
        parent_name, child = name.rsplit(".", 1)
        parent = sys.modules[parent_name] if parent_name in sys.modules else _mkmod(parent_name)
        setattr(parent, child, mod)
    return mod


class _EntityBase:
    def __init__(self, *args, **kwargs):
        self.written = 0
        self.hass = None
        self.entity_id = "light.govee_proto_test"

    def async_write_ha_state(self):
        self.written = getattr(self, "written", 0) + 1


class _StubStore:
    """Store stub used by the plugin import; tests assign their own stores too."""

    def __init__(self, hass=None, version=1, key=None):
        self.data = {}
        self.saves = []

    async def async_load(self):
        return self.data or None

    async def async_save(self, data):
        self.data = dict(data)
        self.saves.append(dict(data))


def _setup_stubs():
    for key in list(sys.modules):
        if key.startswith("homeassistant") or key.startswith("bleak") or key == PKG_NAME or key.startswith(PKG_NAME + "."):
            sys.modules.pop(key, None)

    _mkmod("homeassistant")
    _mkmod("homeassistant.components")

    light_mod = _mkmod("homeassistant.components.light")
    light_mod.ATTR_BRIGHTNESS = "brightness"
    light_mod.ATTR_RGB_COLOR = "rgb_color"
    light_mod.ATTR_EFFECT = "effect"
    light_mod.ATTR_COLOR_TEMP_KELVIN = "color_temp_kelvin"
    light_mod.ColorMode = enum.Enum(
        "ColorMode", {"RGB": "rgb", "COLOR_TEMP": "color_temp", "ONOFF": "onoff", "BRIGHTNESS": "brightness"})

    class _Feature(enum.IntFlag):
        EFFECT = 1
        FLASH = 2
        TRANSITION = 4

    light_mod.LightEntity = _EntityBase
    light_mod.LightEntityFeature = _Feature

    bluetooth = _mkmod("homeassistant.components.bluetooth")
    bluetooth.async_ble_device_from_address = lambda hass, mac, conn: SimpleNamespace(address=mac)
    bluetooth.async_last_service_info = lambda hass, mac, conn: None
    bluetooth.BluetoothServiceInfoBleak = object
    bluetooth.async_discovered_service_info = lambda hass, conn: []

    _mkmod("homeassistant.core", HomeAssistant=object, callback=lambda fn: fn)
    _mkmod(
        "homeassistant.const",
        CONF_API_KEY="api_key", CONF_MODEL="model", CONF_ADDRESS="address", CONF_TYPE="type",
        MAJOR_VERSION=2026, MINOR_VERSION=12,
    )
    home_assistant_error = type("HomeAssistantError", (Exception,), {})
    _mkmod(
        "homeassistant.exceptions",
        HomeAssistantError=home_assistant_error,
        ConfigEntryNotReady=type("ConfigEntryNotReady", (Exception,), {}),
    )
    config_entries = _mkmod("homeassistant.config_entries", ConfigEntry=object)
    config_entries.CONN_CLASS_CLOUD_POLL = "cloud_poll"
    config_entries.ConfigFlow = type("ConfigFlow", (), {"__init_subclass__": classmethod(lambda cls, **kw: None)})

    _mkmod("homeassistant.helpers.storage", Store=_StubStore)
    config_validation = _mkmod("homeassistant.helpers.config_validation")
    config_validation.entity_ids = lambda value: [value] if isinstance(value, str) else list(value)
    config_validation.ensure_list = lambda value: value if isinstance(value, list) else [value]
    config_validation.byte = lambda value: max(0, min(255, int(value)))
    _mkmod("homeassistant.helpers.service", async_set_service_schema=lambda *a, **k: None)

    color = _mkmod("homeassistant.util.color")
    color.color_temperature_kelvin_to_mired = lambda kelvin: round(1000000 / kelvin, 1)
    sys.modules["homeassistant.util"].color = color

    _mkmod("homeassistant.data_entry_flow", FlowResult=dict)
    _mkmod("homeassistant.components.switch", SwitchEntity=_EntityBase)
    _mkmod("homeassistant.components.select", SelectEntity=_EntityBase)
    _mkmod(
        "homeassistant.components.number",
        NumberEntity=_EntityBase, NumberMode=SimpleNamespace(SLIDER="slider"),
    )
    _mkmod("requests", get=lambda *a, **k: None, post=lambda *a, **k: None)

    bleak_retry = _mkmod("bleak_retry_connector")
    bleak_retry.BleakClientWithServiceCache = object
    bleak_retry.establish_connection = None
    _mkmod("bleak", BleakClient=object)

    def _make_getattr():
        def __getattr__(name):
            if name.startswith("__"):
                raise AttributeError(name)
            if name.startswith("CONF_"):
                return name.lower()
            if name in ("MAJOR_VERSION", "MINOR_VERSION"):
                return 2026
            if any(tag in name for tag in ("Error", "Exception", "NotReady", "AuthFailed")):
                return type(name, (Exception,), {})
            if name[:1].isupper():
                return type(name, (), {})
            return lambda *a, **k: None

        return __getattr__

    for mod in list(sys.modules.values()):
        if getattr(mod, "__name__", "").startswith("homeassistant"):
            mod.__getattr__ = _make_getattr()


def _load_pkg():
    _setup_stubs()
    spec = importlib.util.spec_from_file_location(
        PKG_NAME, str(COMP / "__init__.py"), submodule_search_locations=[str(COMP)])
    pkg = importlib.util.module_from_spec(spec)
    sys.modules[PKG_NAME] = pkg
    spec.loader.exec_module(pkg)
    light = importlib.import_module(f"{PKG_NAME}.light")
    switch = importlib.import_module(f"{PKG_NAME}.switch")
    number = importlib.import_module(f"{PKG_NAME}.number")
    return SimpleNamespace(init=pkg, light=light, switch=switch, number=number)


class _FakeStore:
    def __init__(self, data=None):
        self.data = dict(data) if data else {}
        self.saves = []

    async def async_load(self):
        return self.data or None

    async def async_save(self, data):
        self.data = dict(data)
        self.saves.append(dict(data))


class _ScriptedSession:
    """Fake GoveeSession: ``handler(frame)`` returns a reply (or raises)."""

    def __init__(self, handler=None, send_handler=None, events=None):
        self.handler = handler
        self.send_handler = send_handler
        self.requests = []
        self.sends = []
        self.events = events if events is not None else []

    async def request(self, frame_bytes, n=2, timeout=4.0):
        frame_bytes = bytes(frame_bytes)
        self.requests.append(frame_bytes)
        self.events.append(("request", frame_bytes))
        if self.handler is not None:
            return self.handler(frame_bytes)
        return bytes(frame_bytes[:2]) + b"\x00"

    async def send(self, data):
        data = bytes(data)
        self.sends.append(data)
        self.events.append(("send", data))
        if self.send_handler is not None:
            self.send_handler(data, len(self.sends))


def _install_session(light, fake_session):
    calls = {"count": 0, "urgent": []}

    async def fake_run(work, *, urgent=False):
        calls["count"] += 1
        calls["urgent"].append(urgent)
        return await work(fake_session)

    light._session = fake_run
    return calls


def _unique_id(entity):
    return getattr(entity, "_attr_unique_id", None) or getattr(entity, "unique_id", None)


def _entity_name(entity):
    return getattr(entity, "_attr_name", None) or getattr(entity, "name", None)


class ProtocolConsistencyTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = _load_pkg()

    def _make_light(self, model="H6604", mac="AA:BB:CC:DD:EE:02"):
        light_mod = self.m.light
        light = light_mod.GoveeBluetoothLight(
            SimpleNamespace(address=mac),
            SimpleNamespace(address=mac),
            SimpleNamespace(data={"model": model}),
        )

        async def exec_job(fn, *args):
            return fn(*args)

        light.hass = SimpleNamespace(
            async_add_executor_job=exec_job,
            services=SimpleNamespace(has_service=lambda *a: True, async_register=lambda *a, **k: None),
            config_entries=None,
        )
        light.entity_id = "light.govee_proto_test"
        light.async_write_ha_state = lambda: None
        light._store = _FakeStore()
        light._scenes = {}
        light._scene_by_code = {}
        return light

    def _core_handler(self, *, power=1, brightness=50, mode_reply=None, extra_handler=None):
        frame = self.m.light.frame
        if mode_reply is None:
            mode_reply = frame(0xAA, 0x05, DREAMVIEW_BYTES)

        def handler(frame_bytes):
            cmd = frame_bytes[1]
            if frame_bytes[0] == 0xAA and cmd == 0x01:
                return frame(0xAA, 0x01, [power])
            if frame_bytes[0] == 0xAA and cmd == 0x04:
                return frame(0xAA, 0x04, [brightness])
            if frame_bytes[0] == 0xAA and cmd == 0x05:
                return mode_reply
            if extra_handler is not None:
                return extra_handler(frame_bytes)
            return frame(frame_bytes[0], cmd, [0])

        return handler

    # -- Section 1: multi-packet A3 pacing --------------------------------

    async def test_scene_a3_packets_paced_300ms_in_exact_order(self):
        light = self._make_light("H66A1")
        param = bytes(range(40))
        code = 0x1234
        light._scenes = {"Test Scene": (code, param)}
        light._state = False
        events = []
        fake = _ScriptedSession(events=events)
        _install_session(light, fake)

        expected_packets = [
            bytes(packet)
            for packet in self.m.light.prepareMultiplePacketsData(
                0xA3, array.array("B", [0x02]), array.array("B", param))
        ]
        self.assertGreater(len(expected_packets), 1)

        original_sleep = asyncio.sleep

        async def fake_sleep(delay):
            events.append(("sleep", delay))

        asyncio.sleep = fake_sleep
        try:
            await light.async_turn_on(effect="Test Scene")
        finally:
            asyncio.sleep = original_sleep

        # Packet bytes (including BCC) are unchanged from the packet builder.
        self.assertEqual(fake.sends, expected_packets)
        # Exact interleaving after the power-on request: send, sleep(0.3), ...
        expected_tail = []
        for packet in expected_packets:
            expected_tail.append(("send", packet))
            expected_tail.append(("sleep", self.m.light.SCENE_MULTIPACKET_INTERVAL_S))
        scene_select = self.m.light.frame(
            0x33, self.m.light.LedCommand.COLOR, [0x04, code & 0xFF, code >> 8])
        expected_tail.append(("request", scene_select))
        self.assertEqual(events[0][0], "request")  # power-on comes first
        self.assertEqual(events[1:], expected_tail)
        self.assertEqual(self.m.light.SCENE_MULTIPACKET_INTERVAL_S, 0.3)
        # The 33 05 04 scene-select command is sent exactly once.
        selects = [req for req in fake.requests if req[:3] == bytes([0x33, 0x05, 0x04])]
        self.assertEqual(selects, [scene_select])
        self.assertTrue(light._state)

    async def test_scene_a3_send_failure_stops_without_scene_select(self):
        light = self._make_light("H66A1")
        light._scenes = {"Test Scene": (0x00AA, bytes(range(40)))}
        light._state = False

        def fail_on_second(_data, count):
            if count == 2:
                raise ConnectionError("simulated BLE write failure")

        events = []
        fake = _ScriptedSession(send_handler=fail_on_second, events=events)
        _install_session(light, fake)

        original_sleep = asyncio.sleep

        async def fake_sleep(delay):
            events.append(("sleep", delay))

        asyncio.sleep = fake_sleep
        try:
            with self.assertRaises(ConnectionError):
                await light.async_turn_on(effect="Test Scene")
        finally:
            asyncio.sleep = original_sleep

        self.assertEqual(len(fake.sends), 2)  # no packet after the failing one
        selects = [req for req in fake.requests if len(req) > 2 and req[2] == 0x04 and req[1] == 0x05]
        self.assertEqual(selects, [])
        self.assertFalse(light._state)

    # -- Section 2: music sensitivity 0..99 --------------------------------

    async def test_music_sensitivity_zero_and_clamp_to_99(self):
        light = self._make_light("H6604")
        light._mode = 0x04  # not in music mode: value is stored, not sent
        calls = _install_session(light, _ScriptedSession())

        await light.async_set_video("sens_musica", 0)
        self.assertEqual(light._musica[2], 0)
        self.assertEqual(light._video["sens_musica"], 0)
        self.assertEqual(len(light._musica), 9)

        await light.async_set_video("sens_musica", 120)
        self.assertEqual(light._musica[2], 99)
        self.assertEqual(light._video["sens_musica"], 99)
        self.assertEqual(calls["count"], 0)

    async def test_music_number_range_0_to_99_and_zero_passes_through(self):
        light = self._make_light("H6604")
        light._mode = 0x04
        params = {entry[0]: entry for entry in self.m.number.PARAMS}
        music_number = self.m.number.GoveeVideoNumber(light, *params["sens_musica"])
        self.assertEqual(music_number.native_min_value, 0)
        self.assertEqual(music_number.native_max_value, 99)
        self.assertEqual(music_number._attr_native_min_value, 0)
        self.assertEqual(music_number._attr_native_max_value, 99)

        light._musica = bytes([0x13, 5, 50, 0, 0, 0, 0xFF, 0, 0])
        light._video["sens_musica"] = 50
        await music_number.async_set_native_value(0)
        self.assertEqual(light._musica[2], 0)
        self.assertEqual(light._video["sens_musica"], 0)

        softness_number = self.m.number.GoveeVideoNumber(light, *params["suavidade"])
        self.assertEqual(softness_number.native_min_value, 1)
        self.assertEqual(softness_number.native_max_value, 100)
        saturation_number = self.m.number.GoveeVideoNumber(light, *params["saturacao"])
        self.assertEqual(saturation_number.native_min_value, 1)
        self.assertEqual(saturation_number.native_max_value, 100)

    # -- Section 3: softness number and DreamView voice switch -------------

    async def _setup_entities(self, module, light):
        added = []
        hass = SimpleNamespace(data={DOMAIN: {"entry1": SimpleNamespace(ble_light=light)}})
        entry = SimpleNamespace(entry_id="entry1")
        await module.async_setup_entry(hass, entry, lambda entities: added.extend(entities))
        return added

    async def test_switch_setup_keeps_existing_and_adds_voice_for_both_models(self):
        for model in ("H6604", "H66A1"):
            with self.subTest(model=model):
                light = self._make_light(model)
                switches = await self._setup_entities(self.m.switch, light)
                by_class = {type(entity).__name__: entity for entity in switches}
                self.assertIn("GoveeGradientSwitch", by_class)
                self.assertIn("GoveeBarraPretaSwitch", by_class)
                self.assertIn("GoveeDreamViewVoiceSwitch", by_class)
                self.assertEqual(
                    _unique_id(by_class["GoveeGradientSwitch"]), f"{light.unique_id}_gradient")
                self.assertEqual(
                    _unique_id(by_class["GoveeBarraPretaSwitch"]), f"{light.unique_id}_barra_preta")
                voice = by_class["GoveeDreamViewVoiceSwitch"]
                self.assertEqual(_unique_id(voice), f"{light.unique_id}_voz_video")
                self.assertEqual(_entity_name(voice), f"Govee {model} Voz video")
                self.assertEqual(voice._attr_icon, "mdi:microphone")
                self.assertFalse(voice._attr_should_poll)

    async def test_softness_number_and_voice_state_from_dreamview_bytes(self):
        light = self._make_light("H66A1")
        fake = _ScriptedSession(handler=self._core_handler())
        await light._read_state(fake, full=False)
        self.assertEqual(light._dreamview, DREAMVIEW_BYTES)
        self.assertEqual(light._video["suavidade"], 50)

        numbers = await self._setup_entities(self.m.number, light)
        softness = [entity for entity in numbers if _unique_id(entity).endswith("_suavidade")]
        self.assertEqual(len(softness), 1)
        self.assertEqual(softness[0].native_value, 50)
        self.assertTrue(softness[0].available)

        voice = self.m.switch.GoveeDreamViewVoiceSwitch(light)
        self.assertFalse(voice.is_on)
        self.assertTrue(voice.available)

        light._dreamview = None
        self.assertIsNone(voice.is_on)
        self.assertFalse(voice.available)

    async def test_voice_switch_turn_on_sends_dreamview_frame_and_updates(self):
        light = self._make_light("H66A1")
        light._dreamview = DREAMVIEW_BYTES
        light._video["suavidade"] = 50
        light._mode = 0x00
        fake = _ScriptedSession()
        calls = _install_session(light, fake)
        voice = self.m.switch.GoveeDreamViewVoiceSwitch(light)

        await voice.async_turn_on()

        expected_payload = bytes.fromhex("00 00 08 32 01 02 32")
        expected_frame = self.m.light.frame(0x33, self.m.light.LedCommand.COLOR, expected_payload)
        self.assertEqual(fake.requests, [expected_frame])
        self.assertEqual(fake.requests[0][:9], bytes.fromhex("33 05 00 00 08 32 01 02 32"))
        self.assertEqual(light._dreamview, expected_payload)
        self.assertEqual(light._dreamview[4], 1)
        self.assertTrue(voice.is_on)
        self.assertEqual(calls["urgent"], [True])
        self.assertEqual(light._store.data, {"bytes": expected_payload.hex()})

        await voice.async_turn_off()
        self.assertEqual(light._dreamview[4], 0)
        self.assertFalse(voice.is_on)

    async def test_softness_outside_dreamview_updates_store_without_ble(self):
        light = self._make_light("H6604")
        light._dreamview = DREAMVIEW_BYTES
        light._video["suavidade"] = 50
        light._mode = 0x04
        fake = _ScriptedSession()
        calls = _install_session(light, fake)

        await light.async_set_video("suavidade", 70)

        self.assertEqual(calls["count"], 0)
        self.assertEqual(fake.requests, [])
        self.assertEqual(light._dreamview[6], 70)
        self.assertEqual(light._video["suavidade"], 70)
        self.assertEqual(light._store.data, {"bytes": light._dreamview.hex()})

    async def test_saved_dreamview_populates_softness_on_added(self):
        light = self._make_light("H66A1")
        store = _FakeStore({"bytes": DREAMVIEW_BYTES.hex()})
        original_store_cls = self.m.light.Store
        self.m.light.Store = lambda *a, **k: store
        try:
            await light.async_added_to_hass()
        finally:
            self.m.light.Store = original_store_cls
        self.assertEqual(light._dreamview, DREAMVIEW_BYTES)
        self.assertEqual(light._video["suavidade"], 50)

    # -- Section 4: atomic local state updates -----------------------------

    async def test_softness_ble_failure_leaves_dreamview_and_store_unchanged(self):
        light = self._make_light("H66A1")
        light._dreamview = DREAMVIEW_BYTES
        light._video["suavidade"] = 50
        light._mode = 0x00
        light._store = _FakeStore({"bytes": DREAMVIEW_BYTES.hex()})

        def failing_handler(_frame_bytes):
            raise ConnectionError("simulated BLE failure")

        fake = _ScriptedSession(handler=failing_handler)
        _install_session(light, fake)

        with self.assertRaises(ConnectionError):
            await light.async_set_video("suavidade", 90)

        self.assertEqual(light._dreamview, DREAMVIEW_BYTES)
        self.assertEqual(light._video["suavidade"], 50)
        self.assertEqual(light._store.data, {"bytes": DREAMVIEW_BYTES.hex()})
        self.assertEqual(light._store.saves, [])
        # Softness is a DreamView byte: it must never go through 33 A9.
        self.assertTrue(all(req[:2] != bytes([0x33, 0xA9]) for req in fake.requests))
        self.assertTrue(all(req[:2] == bytes([0x33, 0x05]) for req in fake.requests))

    async def test_music_ble_failure_leaves_music_state_unchanged(self):
        light = self._make_light("H6604")
        original_music = bytes([0x13, 5, 99, 0, 0, 0, 0xFF, 0, 0])
        light._musica = original_music
        light._video["sens_musica"] = 99
        light._mode = 0x13

        def failing_handler(_frame_bytes):
            raise ConnectionError("simulated BLE failure")

        _install_session(light, _ScriptedSession(handler=failing_handler))

        with self.assertRaises(ConnectionError):
            await light.async_set_video("sens_musica", 10)

        self.assertEqual(light._musica, original_music)
        self.assertEqual(light._video["sens_musica"], 99)

    async def test_music_success_in_music_mode_sends_candidate_then_updates(self):
        light = self._make_light("H6604")
        light._mode = 0x13
        fake = _ScriptedSession()
        _install_session(light, fake)

        await light.async_set_video("sens_musica", 0)

        expected_music = bytes([0x13, 5, 0, 0, 0, 0, 0xFF, 0, 0])
        expected_frame = self.m.light.frame(0x33, self.m.light.LedCommand.COLOR, expected_music)
        self.assertEqual(fake.requests, [expected_frame])
        self.assertEqual(light._musica, expected_music)
        self.assertEqual(light._video["sens_musica"], 0)

    async def test_dreamview_byte_validation_rejects_without_mutation(self):
        light = self._make_light("H66A1")
        light._dreamview = DREAMVIEW_BYTES
        light._mode = 0x04
        calls = _install_session(light, _ScriptedSession())
        error_type = self.m.light.HomeAssistantError

        with self.assertRaises(error_type):
            await light._set_byte_dreamview(7, 10)
        with self.assertRaises(error_type):
            await light._set_byte_dreamview(6, 256)
        with self.assertRaises(error_type):
            await light._set_byte_dreamview(6, -1)

        self.assertEqual(light._dreamview, DREAMVIEW_BYTES)
        self.assertEqual(calls["count"], 0)
        self.assertEqual(light._store.saves, [])

        light._dreamview = None
        with self.assertRaises(error_type):
            await light._set_byte_dreamview(6, 10)
        self.assertIsNone(light._dreamview)

    # -- Section 5: short GATT response guards -----------------------------

    async def test_read_state_short_mode_reply_raises_and_keeps_previous_state(self):
        light = self._make_light("H66A1")
        light._state = True
        light._brightness = 123
        light._mode = 0x15
        light._mode_bytes = b"\x15\x01"
        fake = _ScriptedSession(handler=self._core_handler(mode_reply=b"\xaa\x05\x00\x01\x02"))

        with self.assertRaises(self.m.light.GoveeError):
            await light._read_state(fake, full=False)

        self.assertTrue(light._state)
        self.assertEqual(light._brightness, 123)
        self.assertEqual(light._mode, 0x15)
        self.assertEqual(light._mode_bytes, b"\x15\x01")

    async def test_read_state_short_power_reply_raises_and_keeps_previous_state(self):
        light = self._make_light("H66A1")
        light._state = False
        light._mode = 0x02
        frame = self.m.light.frame

        def handler(frame_bytes):
            if frame_bytes[1] == 0x01:
                return frame(0xAA, 0x01, [1])[:2]
            return frame(frame_bytes[0], frame_bytes[1], [0])

        with self.assertRaises(self.m.light.GoveeError):
            await light._read_state(_ScriptedSession(handler=handler), full=False)
        self.assertFalse(light._state)
        self.assertEqual(light._mode, 0x02)

    async def test_read_state_nine_byte_music_reply_does_not_truncate_music(self):
        light = self._make_light("H6604")
        original_music = bytes([0x13, 5, 99, 0, 0, 0, 0xFF, 0, 0])
        light._musica = original_music
        # Exactly 9 bytes: header (2) + mode byte + 6 more; music update needs 11.
        mode_reply = bytes([0xAA, 0x05, 0x13, 5, 10, 0, 0, 0, 0xFF])
        self.assertEqual(len(mode_reply), 9)
        fake = _ScriptedSession(handler=self._core_handler(mode_reply=mode_reply))

        await light._read_state(fake, full=False)

        self.assertEqual(light._mode, 0x13)
        self.assertEqual(light._musica, original_music)
        self.assertEqual(len(light._musica), 9)
        self.assertEqual(light._video["sens_musica"], 99)

    async def test_read_state_full_music_reply_updates_music_and_clamps(self):
        light = self._make_light("H6604")
        frame = self.m.light.frame
        music_payload = bytes([0x13, 3, 0, 0, 0, 0, 1, 2, 3])
        fake = _ScriptedSession(handler=self._core_handler(mode_reply=frame(0xAA, 0x05, music_payload)))

        await light._read_state(fake, full=False)

        self.assertEqual(light._musica, music_payload)
        self.assertEqual(light._video["sens_musica"], 0)

    async def test_set_hdmi_short_readback_raises_without_updating(self):
        light = self._make_light("H6604")
        light._hdmi = 1
        frame = self.m.light.frame

        def handler(frame_bytes):
            if frame_bytes[0] == 0x33:
                return frame(0x33, frame_bytes[1], [0])
            return b"\xaa\xa9\x03"

        _install_session(light, _ScriptedSession(handler=handler))

        with self.assertRaises(self.m.light.GoveeError):
            await light.async_set_hdmi(3)
        self.assertEqual(light._hdmi, 1)

    async def test_turn_off_sync_box_short_power_reply_raises_without_updating(self):
        light = self._make_light("H6604")
        light._state = True
        frame = self.m.light.frame

        def handler(frame_bytes):
            if frame_bytes[0] == 0x33:
                return frame(0x33, frame_bytes[1], [0])
            return b"\xaa\x01"

        fake = _ScriptedSession(handler=handler)
        _install_session(light, fake)

        with self.assertRaises(self.m.light.GoveeError):
            await light.async_turn_off()
        self.assertTrue(light._state)
        # H6604 turn-off must never send the power-off command (33 01 00).
        power_off = self.m.light.frame(0x33, self.m.light.LedCommand.POWER, [0x00])
        self.assertNotIn(power_off, fake.requests)

    async def test_read_state_short_segment_page_keeps_cache_and_retries_sooner(self):
        light = self._make_light("H66A1")
        frame = self.m.light.frame
        mode_reply = frame(0xAA, 0x05, bytes([0x15, 0x01, 0x09, 0xC4, 0, 0, 0]))

        def extra_handler(frame_bytes):
            if frame_bytes[1] == 0xA5:
                return b"\xaa\xa5\x01\x02\x03"
            return frame(frame_bytes[0], frame_bytes[1], bytes([0, 0, 7]))

        fake = _ScriptedSession(
            handler=self._core_handler(mode_reply=mode_reply, extra_handler=extra_handler))
        light._gradient = True
        light._segmentos = [(50, 1, 2, 3)] * 14
        light._rgb = (9, 9, 9)

        # A failing extra no longer fails the healthy core poll (adversarial review fix 4).
        await light._read_state(fake, full=True)
        self.assertEqual(light._failures, 0)
        self.assertTrue(light._state)
        self.assertEqual(light._mode, 0x15)
        # Cached values survive the short segment page reply.
        self.assertEqual(light._segmentos, [(50, 1, 2, 3)] * 14)
        self.assertEqual(light._rgb, (9, 9, 9))
        # The gradient extra after the failed one still updates normally (reply byte 2 is 0).
        self.assertFalse(light._gradient)
        retry_at = light._extras_next_due - time.monotonic()
        self.assertGreater(retry_at, 0)
        self.assertLessEqual(retry_at, self.m.light.EXTRAS_RETRY_INTERVAL_SECONDS)

    async def test_read_state_short_a9_extra_keeps_cache_and_retries_sooner(self):
        light = self._make_light("H6604")
        frame = self.m.light.frame

        def extra_handler(frame_bytes):
            if frame_bytes[1] == 0xA3:
                return frame(0xAA, 0xA3, [1])
            if frame_bytes[1] == 0xA9:
                return b"\xaa\xa9\x03\x02"
            return frame(frame_bytes[0], frame_bytes[1], [0])

        fake = _ScriptedSession(handler=self._core_handler(extra_handler=extra_handler))
        light._hdmi = 2

        # A failing extra no longer fails the healthy core poll (adversarial review fix 4).
        await light._read_state(fake, full=True)
        self.assertEqual(light._failures, 0)
        # Core poll results are applied despite the failing A9 extras.
        self.assertTrue(light._state)
        self.assertEqual(light._mode, 0x00)
        self.assertEqual(light._dreamview, DREAMVIEW_BYTES)
        # Cached values survive the short extra reply.
        self.assertEqual(light._hdmi, 2)
        self.assertTrue(light._gradient)
        retry_at = light._extras_next_due - time.monotonic()
        self.assertGreater(retry_at, 0)
        self.assertLessEqual(retry_at, self.m.light.EXTRAS_RETRY_INTERVAL_SECONDS)


if __name__ == "__main__":
    unittest.main()
