"""Coordinator review regression tests for Govee BLE 0.3.0.

Pure offline tests reusing the stub/fixture helpers from test_protocol_consistency.py.
Run via scripts/run_tests.py (files are copied flat into a temp directory).
"""
from __future__ import annotations

import unittest
from types import SimpleNamespace

import test_protocol_consistency as base

DREAMVIEW_BYTES = bytes.fromhex("00 00 08 32 00 02 32")


def _uid(entity):
    return base._unique_id(entity)


class ReviewRegressionTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = base._load_pkg()

    def _new_light(self, model):
        light_mod = self.m.light
        mac = "AA:BB:CC:DD:EE:11" if model == "H66A1" else "AA:BB:CC:DD:EE:22"
        light = light_mod.GoveeBluetoothLight(
            SimpleNamespace(address=mac),
            SimpleNamespace(address=mac),
            SimpleNamespace(data={"model": model}),
        )
        light.hass = SimpleNamespace()
        light.entity_id = f"light.review_{model.lower()}"
        light.async_write_ha_state = lambda: None
        light._store = base._FakeStore()
        light._scenes = {}
        light._scene_by_code = {}
        return light

    async def _setup_numbers(self, light):
        captured = []
        hass = SimpleNamespace(data={self.m.number.DOMAIN: {"e1": SimpleNamespace(ble_light=light)}})
        entry = SimpleNamespace(entry_id="e1")
        await self.m.number.async_setup_entry(hass, entry, captured.extend)
        return captured

    async def test_h66a1_keeps_saturacao_and_adds_suavidade_numbers(self):
        light = self._new_light("H66A1")
        entities = await self._setup_numbers(light)
        prefix = f"{light.unique_id}_"
        suffixes = { _uid(e).removeprefix(prefix) for e in entities }
        self.assertEqual(suffixes, {"saturacao", "suavidade"})
        by_key = { _uid(e).removeprefix(prefix): e for e in entities }
        self.assertEqual(by_key["saturacao"]._attr_native_min_value, 1)
        self.assertEqual(by_key["saturacao"]._attr_native_max_value, 100)
        self.assertEqual(by_key["suavidade"]._attr_native_min_value, 1)
        self.assertEqual(by_key["suavidade"]._attr_native_max_value, 100)

    async def test_h6604_keeps_a9_numbers_and_adds_suavidade(self):
        light = self._new_light("H6604")
        entities = await self._setup_numbers(light)
        prefix = f"{light.unique_id}_"
        suffixes = { _uid(e).removeprefix(prefix) for e in entities }
        self.assertEqual(suffixes, {"saturacao", "sensibilidade", "sens_musica", "suavidade"})

    async def test_h66a1_saturacao_still_uses_dreamview_byte3(self):
        light = self._new_light("H66A1")
        light._dreamview = DREAMVIEW_BYTES
        light._mode = 0x00
        fake = base._ScriptedSession()
        base._install_session(light, fake)
        await light.async_set_video("saturacao", 65)
        expected = self.m.light.frame(0x33, self.m.light.LedCommand.COLOR, bytes.fromhex("00 00 08 41 00 02 32"))
        self.assertEqual(fake.requests, [expected])
        self.assertEqual(light._dreamview, bytes.fromhex("00 00 08 41 00 02 32"))
        self.assertEqual(light._video["saturacao"], 65)

    async def test_h6604_saturacao_still_uses_a9_0e(self):
        light = self._new_light("H6604")
        light._dreamview = bytes.fromhex("00 00 08 50 00 02 32")
        light._mode = 0x00
        fake = base._ScriptedSession()
        base._install_session(light, fake)
        await light.async_set_video("saturacao", 65)
        expected_a9 = self.m.light.frame(0x33, 0xA9, [0x0E, 0x01, 65])
        self.assertEqual(fake.requests, [expected_a9])
        self.assertEqual(light._dreamview, bytes.fromhex("00 00 08 50 00 02 32"))
        self.assertEqual(light._video["saturacao"], 65)

    async def test_read_state_updates_dreamview_even_without_store(self):
        light = self._new_light("H66A1")
        light._store = None
        light._dreamview = bytes.fromhex("00 00 08 32 00 02 32")
        new_dv = bytes.fromhex("00 00 09 40 01 02 28")
        frame = self.m.light.frame
        mode_reply = frame(0xAA, 0x05, new_dv)

        def handler(f):
            if f[0] == 0xAA and f[1] == 0x01:
                return frame(0xAA, 0x01, [1])
            if f[0] == 0xAA and f[1] == 0x04:
                return frame(0xAA, 0x04, [50])
            if f[0] == 0xAA and f[1] == 0x05:
                return mode_reply
            raise AssertionError(f"unexpected frame {f.hex()}")

        s = base._ScriptedSession(handler=handler)
        await light._read_state(s, full=False)
        self.assertEqual(light._dreamview, new_dv)
        self.assertEqual(light._video.get("suavidade"), 0x28)


if __name__ == "__main__":
    unittest.main()
