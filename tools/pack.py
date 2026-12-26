#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""打包可直接导入 TgtoDrive 的插件 ZIP。

用法（在仓库根目录执行）：

    python tools/pack.py                    # 只打包仓库里的插件文件（不含 SDK）
    python tools/pack.py --vendor vendor    # 把 vendor/dian115_openapi 一起打进 vendor/
    python tools/pack.py --vendor /path/to/sdk-dir

输出 releases/ttd-dian115-v<version>.zip，并打印 SHA-256、大小和条目数。
ZIP 里只放相对路径（用 / 分隔），不含 __pycache__、.pyc、绝对路径或 ..，
符合 TgtoDrive 对插件包的结构要求。
"""

import argparse
import hashlib
import json
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FILES = ("plugin.json", "plugin.py", "README.md")


def main():
    parser = argparse.ArgumentParser(description="打包 ttd-dian115 插件")
    parser.add_argument("--vendor", help="包含 dian115_openapi 的目录（可选）")
    parser.add_argument("--out", default="releases", help="输出目录，默认 releases")
    args = parser.parse_args()

    manifest = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
    version = manifest["version"]
    out_dir = ROOT / args.out
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / ("ttd-dian115-v%s.zip" % version)

    entries = []
    for name in FILES:
        path = ROOT / name
        if path.is_file():
            entries.append((path, name))
        else:
            print("跳过缺失文件：%s" % name)

    if args.vendor:
        vendor = Path(args.vendor).resolve()
        if not vendor.is_dir():
            raise SystemExit("vendor 目录不存在：%s" % vendor)
        for src in sorted(vendor.rglob("*")):
            if not src.is_file():
                continue
            if "__pycache__" in src.parts or src.name.endswith(".pyc"):
                continue
            arc = "vendor/" + src.relative_to(vendor).as_posix()
            entries.append((src, arc))

    seen = set()
    for _, arc in entries:
        if arc in seen:
            raise SystemExit("包内路径重复：%s" % arc)
        seen.add(arc)

    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
        for src, arc in entries:
            zf.write(src, arc)

    data = target.read_bytes()
    print("zip    : %s" % target)
    print("sha256 : %s" % hashlib.sha256(data).hexdigest())
    print("size   : %d" % len(data))
    print("entries: %d" % len(entries))
    if not args.vendor:
        print("提示   : 没有打入 SDK，导入后只有界面、无法调用癫影接口。")


if __name__ == "__main__":
    main()
