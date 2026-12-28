"""Run all pure offline tests without putting component dir (select.py) on sys.path."""
import select  # noqa: F401
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

root = Path(__file__).resolve().parents[1]
comp = root / "custom_components/govee-ble-lights"
with tempfile.TemporaryDirectory() as td_str:
    td = Path(td_str)
    for p in comp.glob("*.py"):
        shutil.copy2(p, td / p.name)
    shutil.copy2(comp / "keys.json", td / "keys.json")
    shutil.copytree(comp / "jsons", td / "jsons", dirs_exist_ok=True)
    for test_file in sorted((root / "tests").glob("test_*.py")):
        shutil.copy2(test_file, td / test_file.name)
    suite = unittest.TestLoader().discover(str(td), pattern="test_*.py")
    res = unittest.TextTestRunner(verbosity=2).run(suite)
sys.exit(0 if res.wasSuccessful() else 1)
