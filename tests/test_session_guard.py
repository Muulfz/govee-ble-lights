"""Testes locais do limite e cancelamento das conversas BLE Govee."""

import asyncio
import importlib.util
import pathlib
import unittest


_PATH = pathlib.Path(__file__).with_name("session_guard.py")
_SPEC = importlib.util.spec_from_file_location("govee_session_guard", _PATH)
_MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)
SessionGuard = _MODULE.SessionGuard
SessionClosedError = _MODULE.SessionClosedError
SessionTimeoutError = _MODULE.SessionTimeoutError


class SessionGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_mute_session_times_out_and_next_session_runs(self):
        guard = SessionGuard(timeout=0.02)
        started = asyncio.Event()
        released = asyncio.Event()

        async def mute():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                released.set()

        first = asyncio.create_task(guard.run(mute))
        await started.wait()
        with self.assertRaises(SessionTimeoutError):
            await first
        self.assertTrue(released.is_set())
        self.assertEqual("seguinte", await guard.run(lambda: asyncio.sleep(0, result="seguinte")))

    async def test_slow_session_within_limit_completes(self):
        guard = SessionGuard(timeout=0.05)
        self.assertEqual("lida", await guard.run(lambda: asyncio.sleep(0.01, result="lida")))

    async def test_connection_error_releases_lock_for_next_session(self):
        guard = SessionGuard(timeout=0.05)

        async def drops_midway():
            await asyncio.sleep(0)
            raise ConnectionError("ligação BLE caiu")

        with self.assertRaises(ConnectionError):
            await guard.run(drops_midway)
        self.assertEqual("recuperada", await guard.run(lambda: asyncio.sleep(0, result="recuperada")))

    async def test_work_timeout_is_not_reported_as_session_limit(self):
        guard = SessionGuard(timeout=0.05)

        async def times_out_itself():
            raise TimeoutError("leitura individual expirou")

        with self.assertRaisesRegex(TimeoutError, "leitura individual"):
            await guard.run(times_out_itself)

    async def test_cancel_all_cancels_running_and_queued_work(self):
        guard = SessionGuard(timeout=1)
        started = asyncio.Event()
        sent = []

        async def running():
            started.set()
            await asyncio.Event().wait()

        async def queued():
            sent.append("ordem enviada")

        first = asyncio.create_task(guard.run(running))
        await started.wait()
        second = asyncio.create_task(guard.run(queued))
        await asyncio.sleep(0)
        await guard.cancel_all()
        for task in (first, second):
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual([], sent)
        with self.assertRaises(SessionClosedError):
            await guard.run(lambda: asyncio.sleep(0))


if __name__ == "__main__":
    unittest.main()
