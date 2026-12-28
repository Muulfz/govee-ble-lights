import json
import sys
import zipfile
from pathlib import Path

src = Path("custom_components/govee-ble-lights")
out = Path(sys.argv[1] if len(sys.argv) > 1 else "govee-ble-lights.zip")
m = json.loads((src / "manifest.json").read_text(encoding="utf-8"))
assert m["domain"] == "govee-ble-lights"
assert m["version"] == "0.3.1", m["version"]
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    for p in sorted(src.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc":
            z.write(p, p.relative_to(src).as_posix())
with zipfile.ZipFile(out) as z:
    assert z.testzip() is None
    assert "jsons/H66A1.json" in z.namelist()
    assert "keys.json" in z.namelist()
    assert json.loads(z.read("manifest.json"))["version"] == "0.3.1"
print("zip OK", m["version"], len(z.namelist()), "entries")
