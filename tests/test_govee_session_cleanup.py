"""Conversas BLE falsas para confirmar limite, fecho e recuperação."""

import asyncio
import importlib.util
import json
import pathlib
import sys
import types
import unittest


class _Services:
    def get_characteristic(self, uuid):
        return None if uuid.endswith("2b12") else types.SimpleNamespace(properties=["notify"])


class _Client:
    def __init__(self, mode):
        self.mode = mode
        self.services = _Services()
        self.mtu_size = 100
        self.callback = None
        self.disconnected = False

    async def start_notify(self, _char, callback):
        self.callback = callback

    async def read_gatt_char(self, _char):
        return b""

    async def write_gatt_char(self, _char, data, response=False):
        if self.mode == "drops":
            raise ConnectionError("ligação BLE caiu")
        if self.mode == "slow":
            asyncio.get_running_loop().call_later(0.005, self.callback, None, bytearray(data + b"\0"))

    async def clear_cache(self):
        pass

    async def disconnect(self):
        self.disconnected = True


def _load_crypto(clients):
    bleak = types.ModuleType("bleak_retry_connector")

    async def establish_connection(*_args):
        return clients.pop(0)

    bleak.BleakClientWithServiceCache = object
    bleak.establish_connection = establish_connection
    previous = sys.modules.get("bleak_retry_connector")
    sys.modules["bleak_retry_connector"] = bleak
    path = pathlib.Path(__file__).with_name("govee_crypto.py")
    spec = importlib.util.spec_from_file_location("govee_crypto_test", path)
    module = importlib.util.module_from_spec(spec)
    original = pathlib.Path.read_text

    def fake_read_text(self, *args, **kwargs):
        if self.name == "keys.json":
            return json.dumps({"comm": "00" * 16, "x": "00" * 16, "y": "00" * 16})
        return original(self, *args, **kwargs)

    pathlib.Path.read_text = fake_read_text
    try:
        spec.loader.exec_module(module)
    finally:
        pathlib.Path.read_text = original
        if previous is None:
            sys.modules.pop("bleak_retry_connector", None)
        else:
            sys.modules["bleak_retry_connector"] = previous
    return module


class GoveeSessionCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_during_disconnect_waits_for_bounded_cleanup(self):
        client = _Client("slow")
        closing = asyncio.Event()
        release = asyncio.Event()

        async def close():
            closing.set()
            await release.wait()
            client.disconnected = True

        client.disconnect = close
        crypto = _load_crypto([client])
        request = asyncio.create_task(self._request(crypto, "slow"))
        await asyncio.wait_for(closing.wait(), timeout=2)
        request.cancel()
        await asyncio.sleep(0)
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await request
        self.assertTrue(client.disconnected)

    async def test_mute_bluetooth_times_out_closes_and_next_session_runs(self):
        mute, next_client = _Client("mute"), _Client("slow")
        crypto = _load_crypto([mute, next_client])
        guard = self._guard(crypto, timeout=0.1)
        with self.assertRaises(guard.SessionTimeoutError):
            await guard.run(lambda: self._request(crypto, "mute"))
        self.assertTrue(mute.disconnected)
        self.assertEqual(b"3\x01", (await guard.run(lambda: self._request(crypto, "slow")))[:2])
        self.assertTrue(next_client.disconnected)

    async def test_connection_drop_closes_and_next_session_runs(self):
        dropped, next_client = _Client("drops"), _Client("slow")
        crypto = _load_crypto([dropped, next_client])
        guard = self._guard(crypto, timeout=1)
        with self.assertRaises(ConnectionError):
            await guard.run(lambda: self._request(crypto, "drops"))
        self.assertTrue(dropped.disconnected)
        self.assertEqual(b"3\x01", (await guard.run(lambda: self._request(crypto, "slow")))[:2])

    @staticmethod
    def _guard(crypto, timeout):
        guard_path = pathlib.Path(__file__).with_name("session_guard.py")
        spec = importlib.util.spec_from_file_location("session_guard_test", guard_path)
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        return types.SimpleNamespace(run=guard.SessionGuard(timeout).run, SessionTimeoutError=guard.SessionTimeoutError)

    @staticmethod
    async def _request(crypto, _mode):
        async with crypto.GoveeSession(types.SimpleNamespace(address="AA:BB"), False) as session:
            return await session.request(b"3\x01\0")


if __name__ == "__main__":
    unittest.main()
