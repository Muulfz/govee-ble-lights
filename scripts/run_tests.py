"""Run pure offline Govee tests without adding component dir (select.py) to sys.path."""
import select  # noqa: F401 — carrega stdlib select antes de qualquer dir do componente
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

root = Path(__file__).resolve().parents[1]
comp = root / "custom_components/govee-ble-lights"
with tempfile.TemporaryDirectory() as td:
    td = Path(td)
    for p in comp.glob("*.py"):
        shutil.copy2(p, td / p.name)
    shutil.copy2(comp / "keys.json", td / "keys.json")
    for name in ("test_session_guard.py", "test_govee_session_cleanup.py"):
        shutil.copy2(root / "tests" / name, td / name)
    suite = unittest.TestLoader().discover(str(td), pattern="test_*.py")
    res = unittest.TextTestRunner(verbosity=2).run(suite)
sys.exit(0 if res.wasSuccessful() else 1)
