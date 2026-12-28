"""Offline tests for the adversarial-review fixes on top of Govee BLE 0.3.0.

Covers: atomic DreamView/music setters under concurrency, H6604 black turn-off
mode clearing, listener notification on availability changes, extras isolation
in the full poll, robust Store/scene/music validation, and small correctness
fixes (segment mask dedup, brightness clamp, unload ordering, advertised
features). Pure offline: reuses the stub/fixture helpers from
test_protocol_consistency.py (files are copied flat by scripts/run_tests.py).
"""
from __future__ import annotations

import asyncio
import time
import unittest
from types import SimpleNamespace

import test_protocol_consistency as base

DREAMVIEW_BYTES = bytes.fromhex("00 00 08 32 00 02 32")


class _BlockingSession:
    """Fake session whose first request blocks until the test releases it."""

    def __init__(self):
        self.requests = []
        self.first_started = asyncio.Event()
        self.release_first = asyncio.Event()
        self._count = 0

    async def request(self, frame_bytes, n=2, timeout=4.0):
        frame_bytes = bytes(frame_bytes)
        self.requests.append(frame_bytes)
        self._count += 1
        if self._count == 1:
            self.first_started.set()
            await self.release_first.wait()
        return bytes(frame_bytes[:2]) + b"\x00"


def _install_locking_session(light, session):
    """Fake ``_session`` that serializes work through a real asyncio.Lock."""
    lock = asyncio.Lock()

    async def fake_session(work, *, urgent=False):
        async with lock:
            return await work(session)

    light._session = fake_session


class AdversarialFixTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = base._load_pkg()

    def _make_light(self, model="H6604", mac="AA:BB:CC:DD:EE:42"):
        light = self.m.light.GoveeBluetoothLight(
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
        light.entity_id = "light.govee_adversarial_test"
        light.async_write_ha_state = lambda: None
        light._store = base._FakeStore()
        light._scenes = {}
        light._scene_by_code = {}
        return light

    def _core(self, *, power=1, brightness=50, mode_payload=DREAMVIEW_BYTES, extra_handler=None):
        frame = self.m.light.frame
        mode_reply = frame(0xAA, 0x05, mode_payload)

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

    # -- Fix 1: atomic read-modify-write for DreamView/music setters --------

    async def test_concurrent_voice_and_softness_compose_both_changes(self):
        light = self._make_light("H66A1")
        light._dreamview = DREAMVIEW_BYTES
        light._video["suavidade"] = 50
        light._mode = 0x00
        session = _BlockingSession()
        _install_locking_session(light, session)

        voice_task = asyncio.create_task(light.async_set_dreamview_voice(True))
        await session.first_started.wait()
        soft_task = asyncio.create_task(light.async_set_video("suavidade", 70))
        for _ in range(3):
            await asyncio.sleep(0)  # let the second setter queue on the lock
        session.release_first.set()
        await asyncio.gather(voice_task, soft_task)

        # Both edits landed; neither overwrote the other.
        self.assertEqual(light._dreamview[4], 1)
        self.assertEqual(light._dreamview[6], 70)
        self.assertEqual(light._video["suavidade"], 70)
        self.assertEqual(light._store.data, {"bytes": light._dreamview.hex()})
        self.assertEqual(len(session.requests), 2)
        self.assertEqual(session.requests[0][:9], bytes.fromhex("33 05 00 00 08 32 01 02 32"))
        # The second frame carries BOTH changes (built from the first commit).
        self.assertEqual(session.requests[1][:9], bytes.fromhex("33 05 00 00 08 32 01 02 46"))

    async def test_queued_setter_after_mode_change_sends_no_stale_frame(self):
        light = self._make_light("H66A1")
        light._dreamview = DREAMVIEW_BYTES
        light._mode = 0x00
        session = _BlockingSession()
        _install_locking_session(light, session)

        voice_task = asyncio.create_task(light.async_set_dreamview_voice(True))
        await session.first_started.wait()
        soft_task = asyncio.create_task(light.async_set_video("suavidade", 70))
        for _ in range(3):
            await asyncio.sleep(0)  # softness change is now queued on the lock
        # DreamView is left (scene mode) while the softness change waits.
        light._mode = 0x04
        session.release_first.set()
        await asyncio.gather(voice_task, soft_task)

        # Only the voice change (already mid-write when the mode flipped) went out.
        self.assertEqual(len(session.requests), 1)
        self.assertEqual(session.requests[0][:9], bytes.fromhex("33 05 00 00 08 32 01 02 32"))
        # The queued setter still stored its byte, without a stale BLE write.
        self.assertEqual(light._dreamview[4], 1)
        self.assertEqual(light._dreamview[6], 70)
        self.assertEqual(light._video["suavidade"], 70)

    async def test_queued_setter_with_dreamview_cleared_raises_inside_work(self):
        light = self._make_light("H66A1")
        light._dreamview = DREAMVIEW_BYTES
        light._mode = 0x00
        session = _BlockingSession()
        lock = asyncio.Lock()
        await lock.acquire()  # hold the session lock so the setter queues

        async def fake_session(work, *, urgent=False):
            async with lock:
                return await work(session)

        light._session = fake_session
        soft_task = asyncio.create_task(light.async_set_video("suavidade", 70))
        for _ in range(3):
            await asyncio.sleep(0)  # setter is queued inside _session on the lock
        # The stored bytes vanish while the change waits: work must raise before
        # any BLE write, leaving local state and the store untouched.
        light._dreamview = None
        lock.release()
        with self.assertRaises(self.m.light.HomeAssistantError):
            await soft_task
        self.assertIsNone(light._dreamview)
        self.assertEqual(session.requests, [])
        self.assertEqual(light._store.saves, [])

    # -- Fix 2: H6604 black turn-off clears the active DreamView mode -------

    async def test_h6604_turn_off_clears_dreamview_mode_and_blocks_relit(self):
        light = self._make_light("H6604")
        frame = self.m.light.frame
        light._dreamview = DREAMVIEW_BYTES
        light._video["suavidade"] = 50
        light._mode = 0x00
        light._mode_bytes = DREAMVIEW_BYTES
        light._state = True
        light._segmentos = [(100, 10, 20, 30)] * 14

        def handler(frame_bytes):
            if frame_bytes[0] == 0xAA and frame_bytes[1] == 0x01:
                return frame(0xAA, 0x01, [1])  # Sync Box power stays on
            return frame(frame_bytes[0], frame_bytes[1], [0])

        fake = base._ScriptedSession(handler=handler)
        base._install_session(light, fake)
        self.assertEqual(light.effect, self.m.light.DREAMVIEW)

        await light.async_turn_off()

        self.assertTrue(light._state)  # power readback: the box stays on
        self.assertNotEqual(light._mode, 0x00)
        self.assertEqual(light._mode, 0x15)
        self.assertIsNone(light.effect)
        self.assertIsNone(light._kelvin)
        self.assertEqual(light._rgb, (0, 0, 0))
        self.assertEqual(len(light._segmentos), 14)
        self.assertTrue(all(seg[0] == 100 for seg in light._segmentos))
        self.assertTrue(all(seg[1:] == (0, 0, 0) for seg in light._segmentos))
        # The black-paint frame went out; never a power-off (33 01 00) nor 33 30.
        self.assertIn(light._color(0, 0, 0), fake.requests)
        for req in fake.requests:
            self.assertNotEqual(req[:3], bytes([0x33, 0x01, 0x00]))
            self.assertNotEqual(req[:2], bytes([0x33, 0x30]))

        # A softness edit after the black turn-off must not re-light the LEDs.
        sent_before = list(fake.requests)
        await light.async_set_video("suavidade", 70)
        self.assertEqual(fake.requests, sent_before)
        self.assertEqual(light._dreamview[6], 70)
        self.assertEqual(light._video["suavidade"], 70)

    # -- Fix 3: listeners are notified when availability changes ------------

    async def test_listeners_notified_on_failures_and_recovery(self):
        light = self._make_light("H6604")
        writes = []

        class _Bound:
            def async_write_ha_state(self):
                writes.append(1)

        bound = _Bound()
        light._listeners.append(bound.async_write_ha_state)

        async def failing_run(work, *, urgent=False):
            raise ConnectionError("simulated BLE failure")

        light._sessions.run = failing_run
        error_type = self.m.light.HomeAssistantError

        async def noop_work(s):
            return None

        for expected_failures in range(1, 6):
            with self.assertRaises(error_type):
                await light._session(noop_work)
            self.assertEqual(light._failures, expected_failures)
            self.assertEqual(len(writes), expected_failures)
            # available is True while failures < 5, unavailable exactly at 5.
            self.assertEqual(light.available, expected_failures < 5)

        async def ok_run(work, *, urgent=False):
            return "ok"

        light._sessions.run = ok_run
        result = await light._session(noop_work, urgent=True)
        self.assertEqual(result, "ok")
        self.assertEqual(light._failures, 0)
        self.assertTrue(light.available)
        self.assertEqual(len(writes), 6)  # recovery notifies children again

    # -- Fix 4: extras failures never fail a healthy core poll --------------

    async def test_failed_extra_keeps_core_and_retries_sooner(self):
        light = self._make_light("H6604")
        frame = self.m.light.frame

        def extra_handler(frame_bytes):
            if frame_bytes[1] == 0xA3:
                raise ConnectionError("simulated BLE timeout")
            if frame_bytes[1] == 0xA9:
                return b"\xaa\xa9\x03\x02"
            return frame(frame_bytes[0], frame_bytes[1], [0])

        fake = base._ScriptedSession(handler=self._core(extra_handler=extra_handler))
        light._gradient = True
        light._hdmi = 2
        light._video["saturacao"] = 33
        light._failures = 2
        notified = []
        light._listeners.append(lambda: notified.append(1))

        await light._read_state(fake, full=True)  # must not raise

        self.assertEqual(light._failures, 0)  # core succeeded; extras never count
        self.assertEqual(light._poll_backoff_until, 0.0)
        self.assertTrue(light._state)
        self.assertEqual(light._mode, 0x00)
        self.assertEqual(light._dreamview, DREAMVIEW_BYTES)
        # Failed extras kept their cached values.
        self.assertTrue(light._gradient)
        self.assertEqual(light._hdmi, 2)
        self.assertEqual(light._video["saturacao"], 33)
        retry_at = light._extras_next_due - time.monotonic()
        self.assertGreater(retry_at, 0)
        self.assertLessEqual(retry_at, self.m.light.EXTRAS_RETRY_INTERVAL_SECONDS)
        self.assertEqual(self.m.light.EXTRAS_RETRY_INTERVAL_SECONDS, 60.0)
        self.assertEqual(notified, [1])  # updated core state is published

    async def test_all_extras_ok_use_normal_poll_interval(self):
        light = self._make_light("H6604")
        fake = base._ScriptedSession(handler=self._core())
        light._failures = 1

        await light._read_state(fake, full=True)

        self.assertEqual(light._failures, 0)
        next_in = light._extras_next_due - time.monotonic()
        self.assertGreater(next_in, self.m.light.EXTRAS_RETRY_INTERVAL_SECONDS)
        self.assertLessEqual(next_in, self.m.light.EXTRAS_POLL_INTERVAL_SECONDS)

    # -- Fix 5: robust Store load and scene/music lookup validation ---------

    async def test_corrupt_saved_dreamview_bytes_are_ignored(self):
        sentinel = bytes.fromhex("00 00 08 32 00 02 32")
        corrupt = {
            "not hex": "zz",
            "single byte": "00",
            "eight bytes": "0000083200023299",
            "wrong first byte": "01000832000232",
            "empty string": "",
            "not a string": 12345,
        }
        for label, value in corrupt.items():
            with self.subTest(label=label):
                light = self._make_light("H66A1")
                light._dreamview = sentinel
                store = base._FakeStore({"bytes": value})
                original = self.m.light.Store
                self.m.light.Store = lambda *a, **k: store
                try:
                    await light.async_added_to_hass()  # must not raise
                finally:
                    self.m.light.Store = original
                self.assertEqual(light._dreamview, sentinel)

    async def test_unknown_effects_raise_home_assistant_error_before_ble(self):
        error_type = self.m.light.HomeAssistantError
        for model, effect in (("H6604", "Música - Inexistente"),
                              ("H66A1", "Música - Inexistente"),
                              ("H66A1", "Cena Inexistente")):
            with self.subTest(model=model, effect=effect):
                light = self._make_light(model)
                light._dreamview = DREAMVIEW_BYTES
                fake = base._ScriptedSession()
                calls = base._install_session(light, fake)
                with self.assertRaises(error_type):
                    await light.async_turn_on(effect=effect)
                self.assertEqual(calls["count"], 0)
                self.assertEqual(fake.requests, [])
                self.assertIsNone(light._state)

    async def test_none_scenes_mapping_is_safe(self):
        light = self._make_light("H66A1")
        light._scenes = None
        light._mode = 0x04
        light._mode_bytes = bytes([0x04, 0x34, 0x12])
        self.assertIsNone(light.effect)
        self.assertEqual(light.effect_list, [self.m.light.DREAMVIEW])
        calls = base._install_session(light, base._ScriptedSession())
        with self.assertRaises(self.m.light.HomeAssistantError):
            await light.async_turn_on(effect="Qualquer")
        self.assertEqual(calls["count"], 0)

    async def test_valid_music_effect_populates_sens_musica(self):
        light = self._make_light("H6604")
        fake = base._ScriptedSession()
        base._install_session(light, fake)

        await light.async_turn_on(effect="Música - Ritmo")

        expected_music = bytes([0x13, 3, 99, 0, 0, 0, 0xFF, 0, 0])
        music_frame = self.m.light.frame(0x33, self.m.light.LedCommand.COLOR, expected_music)
        self.assertIn(music_frame, fake.requests)
        self.assertEqual(light._mode, 0x13)
        self.assertEqual(light._musica, expected_music)
        self.assertEqual(light._video["sens_musica"], 99)
        self.assertEqual(light.effect, "Música - Ritmo")

    # -- Fix 6: small correctness fixes -------------------------------------

    async def test_segments_deduplicates_indices_before_mask(self):
        light = self._make_light("H66A1")
        fake = base._ScriptedSession()
        base._install_session(light, fake)

        await light.async_set_segments([1, 1], (255, 0, 0), None)

        expected_color = self.m.light.frame(
            0x33, self.m.light.LedCommand.COLOR,
            bytes([0x15, 0x01, 255, 0, 0, 0, 0, 0, 0, 0]) + bytes([0x01, 0x00]))
        self.assertIn(expected_color, fake.requests)
        self.assertEqual(light._segmentos[0], (100, 255, 0, 0))
        self.assertEqual(light._mode, 0x15)
        self.assertEqual(light._rgb, (255, 0, 0))

    async def test_brightness_readback_clamped_to_255(self):
        light = self._make_light("H66A1")
        fake = base._ScriptedSession(handler=self._core(brightness=150))
        await light._read_state(fake, full=False)
        self.assertEqual(light._brightness, 255)

    async def test_unload_entry_shuts_down_light_only_after_successful_unload(self):
        init = self.m.init
        domain = init.DOMAIN

        for unload_result in (False, True):
            with self.subTest(unload_ok=unload_result):
                shutdowns = []

                class _FakeBleLight:
                    async def async_shutdown(self):
                        shutdowns.append(1)

                hub = SimpleNamespace(ble_light=_FakeBleLight())
                entry = SimpleNamespace(entry_id="e1", data={"model": "H6604"})
                platform_calls = []

                async def unload_platforms(_entry, platforms):
                    platform_calls.append(list(platforms))
                    return unload_result

                hass = SimpleNamespace(
                    data={domain: {"e1": hub}},
                    config_entries=SimpleNamespace(async_unload_platforms=unload_platforms))

                result = await init.async_unload_entry(hass, entry)

                self.assertEqual(result, unload_result)
                self.assertEqual(platform_calls, [init.BLE_PLATFORMS])
                if unload_result:
                    self.assertEqual(shutdowns, [1])
                    self.assertNotIn("e1", hass.data[domain])
                else:
                    self.assertEqual(shutdowns, [])
                    self.assertIn("e1", hass.data[domain])

    def test_ble_light_advertises_only_effect_feature(self):
        light = self._make_light("H66A1")
        features = self.m.light.LightEntityFeature
        self.assertEqual(light._attr_supported_features, features(features.EFFECT))
        self.assertFalse(light._attr_supported_features & features.FLASH)
        self.assertFalse(light._attr_supported_features & features.TRANSITION)


class RealGuardConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = base._load_pkg()

    def _make_light(self):
        light = self.m.light.GoveeBluetoothLight(
            SimpleNamespace(address="AA:BB:CC:DD:EE:99"),
            SimpleNamespace(address="AA:BB:CC:DD:EE:99"),
            SimpleNamespace(data={"model": "H66A1"}),
        )
        light.hass = SimpleNamespace()
        light.entity_id = "light.govee_real_guard_test"
        light.async_write_ha_state = lambda: None
        light._store = base._FakeStore()
        return light

    async def test_concurrent_setters_with_real_session_guard_commit_order(self):
        light = self._make_light()
        light._dreamview = DREAMVIEW_BYTES
        light._video["suavidade"] = 50
        light._mode = 0x00
        session = _BlockingSession()

        async def real_guard_session(work, *, urgent=False):
            async def run_session():
                return await work(session)
            return await light._sessions.run(run_session, urgent=urgent)

        light._session = real_guard_session
        voice_task = asyncio.create_task(light.async_set_dreamview_voice(True))
        await session.first_started.wait()
        soft_task = asyncio.create_task(light.async_set_video("suavidade", 70))
        for _ in range(5):
            await asyncio.sleep(0)
        session.release_first.set()
        await asyncio.gather(voice_task, soft_task)

        self.assertEqual(light._dreamview[4], 1)
        self.assertEqual(light._dreamview[6], 70)
        self.assertEqual(len(session.requests), 2)
        self.assertEqual(session.requests[1][:9], bytes.fromhex("33 05 00 00 08 32 01 02 46"))


if __name__ == "__main__":
    unittest.main()
