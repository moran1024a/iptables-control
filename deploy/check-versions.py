#!/usr/bin/env python3
"""检查组件清单与源码中的版本号一致。"""
import json
from pathlib import Path
import re
import sys

root = Path(__file__).resolve().parent.parent
manifest = json.loads((root / "server/components.json").read_text())
checks = [
    ("server/settings.py", r'^VERSION = "([^"]+)"', manifest["server"]),
    ("deploy/install-server.sh", r'^VERSION="([^"]+)"', manifest["server"]),
    ("agent/passive.sh", r'^VERSION="([^"]+)"', manifest["passive_agent"]),
    ("agent/manage.sh", r'^VERSION="([^"]+)"', manifest["manager"]),
    ("agent/active/model.go", r'^const version = "([^"]+)"', manifest["active_agent"]),
    ("agent/wake/main.go", r'^const version = "([^"]+)"', manifest["wake_agent"]),
    ("deploy/install-agent.sh", r'^VERSION="([^"]+)"', manifest["server"]),
    ("ipt.sh", r'^VERSION=([0-9A-Za-z.-]+)$', manifest["standalone"]),
]
for path, pattern, expected in checks:
    match = re.search(pattern, (root / path).read_text(), re.M)
    if not match or match[1] != expected:
        sys.exit(f"{path}: 版本与组件清单不一致（应为 {expected}）")
# README 的命令始终指向正式版；发布测试版时 README 须注明该测试版。
readme = (root / "README.md").read_text()
stable = re.search(r"\*\*当前版本为 ([^*]+)\*\*", readme)
footer = re.search(r"服务端版本为 \*\*([^*]+)\*\*", readme)
if not stable or not footer or {footer[1], *re.findall(r"releases/download/v([^/]+)/", readme)} != {stable[1]}:
    sys.exit("README.md: 当前版本、安装命令和页尾版本不一致")
if "-rc." in manifest["server"]:
    if f"**测试版：{manifest['server']}**" not in readme:
        sys.exit(f"README.md: 缺少测试版 {manifest['server']} 的说明")
elif stable[1] != manifest["server"]:
    sys.exit(f"README.md: 当前版本应为 {manifest['server']}")
if len(sys.argv) > 1 and sys.argv[1].removeprefix("v") != manifest["server"]:
    sys.exit("发布标签与服务端版本不一致")
print("独立组件版本校验通过")
