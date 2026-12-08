#!/usr/bin/env python3
"""按组件清单下载固定版本的 Xray 官方压缩包，校验大小和 sha256 后放入输出目录。

用法：fetch-xray.py server/components.json <输出目录>
"""
import hashlib
import json
from pathlib import Path
import shutil
import sys
import urllib.request

URL = "https://github.com/XTLS/Xray-core/releases/download/v{version}/{name}"


def sha256(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def fetch(version, asset, out):
    path = out / asset["name"]
    if path.is_file() and sha256(path) == asset["sha256"]:
        return
    part = path.with_name(path.name + ".part")
    for attempt in range(3):
        try:
            with urllib.request.urlopen(URL.format(version=version, name=asset["name"]), timeout=60) as r, \
                    part.open("wb") as f:
                shutil.copyfileobj(r, f)
        except OSError as exc:
            print(f"{asset['name']}：第 {attempt + 1} 次下载失败：{exc}", file=sys.stderr)
            continue
        if part.stat().st_size == asset["size"] and sha256(part) == asset["sha256"]:
            part.replace(path)
            print(f"{asset['name']}：已校验")
            return
        print(f"{asset['name']}：大小或 sha256 与组件清单不一致", file=sys.stderr)
    part.unlink(missing_ok=True)
    sys.exit(f"{asset['name']}：下载失败")


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    xray = json.loads(Path(sys.argv[1]).read_text())["xray"]
    out = Path(sys.argv[2])
    out.mkdir(parents=True, exist_ok=True)
    for asset in xray["assets"].values():
        fetch(xray["version"], asset, out)


if __name__ == "__main__":
    main()
