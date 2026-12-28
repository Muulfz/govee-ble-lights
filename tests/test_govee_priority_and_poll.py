"""Offline tests for Govee 0.2.1 engineering improvements (priority, fast ACK path, core poll, backoff, listeners).

No BLE sockets, no HA instance, no network: fake GoveeSession stateful device + HA stubs.
"""
from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace

_FLAT_SG = Path(__file__).with_name("session_guard.py")
COMP = _FLAT_SG.parent if _FLAT_SG.exists() else Path(__file__).resolve().parents[1] / "custom_components" / "govee-ble-lights"


def _mkmod(name: str, **attrs) -> types.ModuleType:
    m = sys.modules.get(name)
    if m is None:
        m = types.ModuleType(name)
        sys.modules[name] = m
    for k, v in attrs.items():
        setattr(m, k, v)
    if "." in name:
        p, c = name.rsplit(".", 1)
        parent = sys.modules[p] if p in sys.modules else _mkmod(p)
        setattr(parent, c, m)
    return m


# ---------------------------------------------------------------------------
# Pure SessionGuard priority tests (import module directly by file path)
# ---------------------------------------------------------------------------
def _load_sg():
    spec = importlib.util.spec_from_file_location("govee_sg_test", COMP / "session_guard.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class PrioritySessionGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_urgent_jumps_ahead_of_queued_background_polls(self):
        sg = _load_sg()
        guard = sg.SessionGuard(timeout=2)
        order = []
        started = asyncio.Event()
        release = asyncio.Event()

        async def first_work():
            order.append("running")
            started.set()
            await release.wait()
            return "first"

        async def make_work(label, delay=0.0):
            order.append(label)
            if delay:
                await asyncio.sleep(delay)
            return label

        t0 = asyncio.create_task(guard.run(first_work))
        await started.wait()
        n1 = asyncio.create_task(guard.run(lambda: make_work("normal1")))
        await asyncio.sleep(0.01)
        n2 = asyncio.create_task(guard.run(lambda: make_work("normal2")))
        await asyncio.sleep(0.01)
        u1 = asyncio.create_task(guard.run(lambda: make_work("urgent1"), urgent=True))
        await asyncio.sleep(0.01)

        self.assertEqual(order, ["running"])  # nothing queued may start early
        release.set()
        results = await asyncio.gather(t0, n1, n2, u1)
        self.assertEqual(order, ["running", "urgent1", "normal1", "normal2"])
        self.assertEqual(set(results), {"first", "urgent1", "normal1", "normal2"})

    async def test_cancel_all_clears_priority_queues_cleanly(self):
        sg = _load_sg()
        guard = sg.SessionGuard(timeout=2)
        started = asyncio.Event()

        async def blocking():
            started.set()
            await asyncio.Event().wait()

        t1 = asyncio.create_task(guard.run(blocking))
        await started.wait()
        t2 = asyncio.create_task(guard.run(lambda: asyncio.sleep(0), urgent=True))
        await asyncio.sleep(0.01)
        t3 = asyncio.create_task(guard.run(lambda: asyncio.sleep(0)))
        await asyncio.sleep(0.01)
        await guard.cancel_all()
        for t in (t1, t2, t3):
            with self.assertRaises(asyncio.CancelledError):
                await t
        self.assertFalse(guard._busy)
        with self.assertRaises(sg.SessionClosedError):
            await guard.run(lambda: asyncio.sleep(0), urgent=True)

    def test_poll_backoff_pure_bounded(self):
        sg = _load_sg()
        b0 = sg.compute_poll_backoff(0)
        b1 = sg.compute_poll_backoff(1)
        b2 = sg.compute_poll_backoff(2)
        b99 = sg.compute_poll_backoff(99)
        self.assertEqual(b0, 0.0)
        self.assertGreater(b2, b1)
        self.assertEqual(b99, 600.0)


# ---------------------------------------------------------------------------
# HA stubs and stateful fake BLE session for light/switch/config_flow tests
# ---------------------------------------------------------------------------
class _LightBase:
    def __init__(self, *args, **kwargs):
        self.written = 0
        self.hass = None
        self.entity_id = "light.govee_test"

    def async_write_ha_state(self):
        self.written = getattr(self, "written", 0) + 1

    def _attr_supported_color_modes_set(self, v):
        self._attr_supported_color_modes = v


def _setup_stubs():
    for k in list(sys.modules):
        if k.startswith("homeassistant") or k.startswith("bleak") or k.startswith("govee_l211_pkg"):
            if k in ("homeassistant",) or "." in k:
                sys.modules.pop(k, None)

    _mkmod("homeassistant")
    _mkmod("homeassistant.components")
    light_m = _mkmod("homeassistant.components.light")
    import enum
    ColorMode = enum.Enum("ColorMode", {"RGB": "rgb", "COLOR_TEMP": "color_temp", "ONOFF": "onoff", "BRIGHTNESS": "brightness"})
    class _Feat(enum.IntFlag):
        EFFECT = 1
        FLASH = 2
        TRANSITION = 4
    light_m.ATTR_BRIGHTNESS = "brightness"
    light_m.ATTR_RGB_COLOR = "rgb_color"
    light_m.ATTR_EFFECT = "effect"
    light_m.ATTR_COLOR_TEMP_KELVIN = "color_temp_kelvin"
    light_m.ColorMode = ColorMode
    light_m.LightEntity = _LightBase
    light_m.LightEntityFeature = _Feat

    bt = _mkmod("homeassistant.components.bluetooth")
    bt.async_ble_device_from_address = lambda hass, mac, conn: SimpleNamespace(address=mac)
    bt.async_last_service_info = lambda hass, mac, conn: None

    _mkmod("homeassistant.core", HomeAssistant=object, callback=lambda f: f)
    _mkmod("homeassistant.const", CONF_API_KEY="api_key", CONF_MODEL="model", CONF_ADDRESS="address", CONF_TYPE="type", MAJOR_VERSION=2026, MINOR_VERSION=12)
    _mkmod("homeassistant.exceptions", HomeAssistantError=type("HomeAssistantError", (Exception,), {}))
    _mkmod("homeassistant.config_entries", ConfigEntry=object)
    st_m = _mkmod("homeassistant.helpers.storage")

    class FakeStore:
        def __init__(self, hass, version, key):
            self.data = {}
            self.saves = 0
        async def async_load(self):
            return self.data or None
        async def async_save(self, data):
            self.data = data
            self.saves += 1

    st_m.Store = FakeStore
    _mkmod("homeassistant.helpers.color", color_util=SimpleNamespace()) if False else None
    hc = _mkmod("homeassistant.util.color")
    hc.color_util = types.SimpleNamespace()
    hc.color_util.color_temperature_kelvin_to_mired = lambda k: round(1000000 / k, 1)
    hu_c = sys.modules["homeassistant.util"]
    hu_c.color = hc

    cv = _mkmod("homeassistant.helpers.config_validation")
    cv.entity_ids = lambda x: [x] if isinstance(x, str) else list(x)
    cv.ensure_list = lambda x: x if isinstance(x, list) else [x]
    cv.byte = lambda x: max(0, min(255, int(x)))
    svc = _mkmod("homeassistant.helpers.service")
    svc.async_set_service_schema = lambda *a, **k: None

    from homeassistant.helpers import config_validation as _cv  # stubbed above in sys.modules
    bret = _mkmod("bleak_retry_connector")
    bret.BleakClientWithServiceCache = object
    bret.establish_connection = None
    bleak = _mkmod("bleak")
    bleak.BleakClient = object

    ce = _mkmod("homeassistant.config_entries")
    ce.CONN_CLASS_CLOUD_POLL = "cloud_poll"
    ce.ConfigFlow = type("ConfigFlow", (), {"__init_subclass__": classmethod(lambda cls, **kw: None)})
    ce.ConfigEntry = object
    bt.BluetoothServiceInfoBleak = object
    bt.async_discovered_service_info = lambda hass, conn: []
    hc_pkg = _mkmod("homeassistant.components.config_entries") if False else None
    entry_flow = _mkmod("homeassistant.data_entry_flow")
    entry_flow.FlowResult = dict

    _SimpleEnt = type("_SimpleEnt", (_LightBase,), {})
    _mkmod("homeassistant.components.switch", SwitchEntity=_SimpleEnt)
    _mkmod("homeassistant.components.select", SelectEntity=_SimpleEnt)
    _mkmod("homeassistant.components.number", NumberEntity=_SimpleEnt, NumberMode=SimpleNamespace(SLIDER="slider"))
    _mkmod("requests", get=lambda *a, **k: None, post=lambda *a, **k: None)

    # Generic PEP 562 fallback on homeassistant stub modules for any unlisted attribute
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

    for _m in list(sys.modules.values()):
        if getattr(_m, "__name__", "").startswith("homeassistant"):
            _m.__getattr__ = _make_getattr()
    return None


def _load_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, COMP / filename)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# Load package from COMP path with stubs active:
def _load_pkg_cleanly():
    _setup_stubs()
    import importlib.util as iu
    pkg_dir = Path(COMP)
    name = "govee_l211_real"
    spec = iu.spec_from_file_location(name, str(pkg_dir / "__init__.py"), submodule_search_locations=[str(pkg_dir)])
    pkg = iu.module_from_spec(spec)
    sys.modules[name] = pkg
    spec.loader.exec_module(pkg)
    light_m = importlib.import_module(f"{name}.light")
    sw_m = importlib.import_module(f"{name}.switch")
    sel_m = importlib.import_module(f"{name}.select")
    num_m = importlib.import_module(f"{name}.number")
    cf_m = importlib.import_module(f"{name}.config_flow")
    return SimpleNamespace(init=pkg, light=light_m, switch=sw_m, select=sel_m, number=num_m, config_flow=cf_m)


import importlib


class _FakeBleDeviceState:
    """Stateful fake Govee BLE device shared across fake sessions."""

    def __init__(self, model="H66A1"):
        self.model = model
        self.power = 0
        self.brightness_pct = 40
        self.hdmi = 1
        self.gradient = 0
        self.mode = 0x15
        self.mode_tail = bytes([0x01, 0xFF, 0xFF, 0x09, 0xC4, 0x00])  # 7 bytes after mode byte? mode[3:9]
        self.kelvin = 2500
        self.video = {"0b": 1, "0e": 70, "01": 60}
        self.writes = []
        self.reads = []
        self.sessions_opened = 0
        self.fail_connect = False

    def make_session_cls(self):
        dev = self

        class FakeSession:
            def __init__(self, _ble_dev, _adv_enc):
                self.version = 2
            async def __aenter__(self):
                if dev.fail_connect:
                    raise ConnectionError("simulated BLE connect failure")
                dev.sessions_opened += 1
                return self
            async def __aexit__(self, *exc):
                return None
            async def send(self, b):
                pass
            async def request(self, f, n=2, timeout=4.0):
                f = bytes(f)
                head, cmd = f[0], f[1]
                if head == 0x33:
                    # 33 <cmd> payload... -> ACK frame 33 <cmd> 00
                    dev.writes.append((cmd, f[2] if len(f) > 2 else None, bytes(f[2:]).hex()))
                    if cmd == 0x01:
                        dev.power = f[2]
                    elif cmd == 0x04:
                        dev.brightness_pct = f[2]
                    elif cmd == 0xA3:
                        dev.gradient = f[2]
                    elif cmd == 0xA9:
                        sub = f[2]
                        if sub == 0x03:
                            dev.hdmi = f[4]
                        else:
                            dev.video[f"{sub:02x}"] = f[4]
                    return self.mod.frame(0x33, cmd, [0])
                # 0xAA reads: response begins with matching header for n bytes
                dev.reads.append((cmd, f[2] if len(f) > 2 else None))
                if cmd == 0x01:
                    return self.mod.frame(0xAA, 0x01, [dev.power])
                if cmd == 0x04:
                    return self.mod.frame(0xAA, 0x04, [dev.brightness_pct])
                if cmd == 0x05:
                    k = dev.kelvin
                    payload = bytes([dev.mode, 0x01, (k >> 8) & 0xFF, k & 0xFF, 0x00])
                    return self.mod.frame(0xAA, 0x05, payload)
                if cmd == 0xA5:
                    page = f[2]
                    seg_bytes = b"".join(bytes([60, 10 + i * 8, 20, 30]) for i in range(4))
                    return self.mod.frame(0xAA, 0xA5, bytes([page]) + seg_bytes)
                if cmd == 0xA3:
                    return self.mod.frame(0xAA, 0xA3, [dev.gradient])
                if cmd == 0xA9:
                    sub = f[2]
                    key = f"{sub:02x}"
                    val = dev.hdmi if sub == 0x03 else dev.video.get(key, 50)
                    return self.mod.frame(0xAA, 0xA9, bytes([sub, 0x02, val]))
                return self.mod.frame(0xAA, cmd, [0])
        return FakeSession


class LightEngineeringTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = _load_pkg_cleanly()

    def setUp(self):
        self.dev = _FakeBleDeviceState("H66A1")
        cls_light = self.m.light
        self.mod = cls_light
        fake_cls = self.dev.make_session_cls()
        fake_cls.mod = cls_light
        cls_light.GoveeSession = fake_cls

        import homeassistant.helpers.storage as st_mod
        self.store_cls = st_mod.Store

        light = cls_light.GoveeBluetoothLight(
            SimpleNamespace(address="AA:BB:CC:DD:EE:01"),
            SimpleNamespace(address="AA:BB:CC:DD:EE:01"),
            SimpleNamespace(data={"model": "H66A1"}),
        )
        light.hass = self._fake_hass()
        light.entity_id = "light.govee_test"
        light._store = self.store_cls(None, 1, "dreamview_test")
        self.light = light

    def _fake_hass(self):
        async def exec_job(fn, *a):
            return fn(*a)
        return SimpleNamespace(
            async_add_executor_job=exec_job,
            services=SimpleNamespace(has_service=lambda *a: True, async_register=lambda *a, **k: None),
            config_entries=None,
        )

    async def test_first_poll_is_full_then_partial_poll_reads_only_core(self):
        await self.light.async_update()
        self.assertEqual(self.light._failures, 0)
        self.assertIsNotNone(self.light._segmentos)
        self.assertIsNotNone(self.light._gradient)
        self.assertTrue(any(cmd == 0xA5 for cmd, _ in self.dev.reads))

        self.dev.reads.clear()
        await self.light.async_update()
        # Partial poll must do exactly the 3 core reads and NO extras, preserving cached segment values.
        self.assertEqual([cmd for cmd, _ in self.dev.reads], [0x01, 0x04, 0x05])
        self.assertIsNotNone(self.light._segmentos)
        self.assertIsNotNone(self.light._rgb)

    async def test_turn_on_fast_ack_path_has_zero_reads_and_immediate_ha_state(self):
        await self.light.async_update()
        self.dev.reads.clear()
        self.dev.writes.clear()
        w0 = getattr(self.light, "written", 0)

        await self.light.async_turn_on(brightness=200, rgb_color=(10, 20, 30))

        # Writes: power (0x01), brightness (0x04), color (0x05); ZERO AA reads in command session!
        self.assertEqual(self.dev.reads, [])
        write_cmds = [w[0] for w in self.dev.writes]
        self.assertEqual(write_cmds, [0x01, 0x04, 0x05])
        self.assertTrue(self.light.is_on)
        self.assertEqual(self.light.brightness, 200)
        self.assertEqual(self.light.rgb_color, (10, 20, 30))
        self.assertGreater(self.light.written, w0)

    async def test_hdmi_set_does_one_write_and_one_quick_read(self):
        self.dev.hdmi = 1
        self.light._hdmi = 1
        await self.light.async_set_hdmi(3)
        self.assertEqual(self.light._hdmi, 3)
        self.assertEqual(self.dev.hdmi, 3)
        self.assertEqual([r[0] for r in self.dev.reads][-1:], [0xA9])
        self.assertEqual(len(self.dev.reads), 1)

    async def test_turn_off_non_syncbox_sets_local_off_without_extra_poll(self):
        self.dev.power = 1
        self.light._state = True
        self.dev.reads.clear()
        await self.light.async_turn_off()
        self.assertFalse(self.light.is_on)
        self.assertEqual(self.dev.reads, [])

    async def test_failure_backoff_skips_polls_but_user_command_bypasses_and_recovers(self):
        self.dev.fail_connect = True
        await self.light.async_update()
        self.assertEqual(self.light._failures, 1)
        self.assertTrue(self.light.available)

        # Second scheduled poll immediately after must skip without opening a new connection
        opened_before = self.dev.sessions_opened
        await self.light.async_update()
        self.assertEqual(self.dev.sessions_opened, opened_before)
        self.assertEqual(self.light._failures, 1)

        # User command bypasses backoff; with adapter back it succeeds and clears failures/backoff.
        self.dev.fail_connect = False
        await self.light.async_turn_on(brightness=100)
        self.assertEqual(self.light._failures, 0)
        self.assertTrue(self.light.is_on)
        self.assertEqual(self.light.brightness, 100)

    async def test_overlap_poll_coalescing(self):
        started = asyncio.Event()
        release = asyncio.Event()
        orig_session = self.light._session

        async def slow_session(work, *, urgent=False):
            started.set()
            await release.wait()
            return await orig_session(work, urgent=urgent)

        self.light._session = slow_session
        t1 = asyncio.create_task(self.light.async_update())
        await started.wait()
        # Second async_update while first is in flight must return immediately without running work
        await asyncio.wait_for(self.light.async_update(), timeout=0.1)
        release.set()
        await t1
        self.assertFalse(self.light._poll_in_flight)

    async def test_switch_listener_cleanup_on_remove(self):
        sw = self.m.switch.GoveeGradientSwitch(self.light)
        await sw.async_added_to_hass()
        await sw.async_added_to_hass()
        self.assertEqual(len(self.light._listeners), 1)
        await sw.async_will_remove_from_hass()
        self.assertEqual(self.light._listeners, [])

    def test_config_flow_no_deprecated_class_and_model_scan_off_executor(self):
        cf = self.m.config_flow
        self.assertFalse("CONNECTION_CLASS" in cf.GoveeConfigFlow.__dict__)
        self.assertIn("H66A1", cf._scan_model_skus(str(COMP / "jsons")))
        self.assertEqual(cf._scan_model_skus("/nonexistent/dir/xyz"), ())
        # config.py source never calls self._available_models synchronously in __init__
        src = (COMP / "config_flow.py").read_text(encoding="utf-8")
        self.assertIn("async_add_executor_job", src)


if __name__ == "__main__":
    unittest.main()
