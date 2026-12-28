"""Run deterministic pure offline tests (session guard, cleanup, priority/poll, protocol consistency).

Note: test_copias.py (BlueZ duplicate-notify stress) uses sub-millisecond timer cascades and is
run standalone on the machine where timing is controlled, not in mixed OS discovery.
"""
import select  # noqa: F401 — load stdlib select before component dir
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

root = Path(__file__).resolve().parents[1]
comp = root / "custom_components/govee-ble-lights"
DETERMINISTIC_TESTS = (
    "test_session_guard.py",
    "test_govee_session_cleanup.py",
    "test_govee_priority_and_poll.py",
    "test_protocol_consistency.py",
    "test_adversarial_fixes.py",
    "test_review_regressions.py",
)

with tempfile.TemporaryDirectory() as td_str:
    td = Path(td_str)
    for p in comp.glob("*.py"):
        shutil.copy2(p, td / p.name)
    shutil.copy2(comp / "keys.json", td / "keys.json")
    shutil.copytree(comp / "jsons", td / "jsons", dirs_exist_ok=True)
    for name in DETERMINISTIC_TESTS:
        shutil.copy2(root / "tests" / name, td / name)
    suite = unittest.TestLoader().discover(str(td), pattern="test_*.py")
    res = unittest.TextTestRunner(verbosity=2).run(suite)
sys.exit(0 if res.wasSuccessful() else 1)
