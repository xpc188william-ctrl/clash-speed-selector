#!/bin/bash
# 重新构建 “Clash 优选.app”
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -x ".venv/bin/python" ]; then
  python3 -m venv .venv
  .venv/bin/pip install -q --upgrade pip
  .venv/bin/pip install -q -r requirements.txt
fi

.venv/bin/python -m py_compile engine.py app.py

.venv/bin/pyinstaller \
  --noconfirm --clean --windowed \
  --name ClashSpeedSelector \
  --icon assets/icon.icns \
  --add-data "assets/menubarTemplate.png:assets" \
  --osx-bundle-identifier com.clashspeedselector.app \
  --hidden-import rumps --hidden-import yaml \
  app.py

.venv/bin/python - <<'PY'
from pathlib import Path
import plistlib, shutil, subprocess

src = Path("dist/ClashSpeedSelector.app")
plist = src / "Contents/Info.plist"
with open(plist, "rb") as fh:
    info = plistlib.load(fh)
info.update({
    "CFBundleDisplayName": "Clash 优选",
    "CFBundleName": "Clash 优选",
    "CFBundleShortVersionString": "1.1.0",
    "CFBundleVersion": "2",
    "LSUIElement": True,
    "LSMinimumSystemVersion": "13.0",
    "NSHumanReadableCopyright": "本地工具 · 自动测试 Clash 节点带宽并选择最快节点",
})
with open(plist, "wb") as fh:
    plistlib.dump(info, fh)

dst = Path("dist/Clash 优选.app")
if dst.exists():
    shutil.rmtree(dst)
src.rename(dst)

subprocess.run(["codesign", "--force", "--deep", "--sign", "-", str(dst)], check=True)
subprocess.run(["codesign", "--verify", "--deep", "--strict", str(dst)], check=True)
print(f"Built: {dst.resolve()}")
PY
