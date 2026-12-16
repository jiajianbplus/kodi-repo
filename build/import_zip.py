#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把一个已经打好的插件 zip 导入仓库源码目录（自动剥掉多余的外层目录）。

用法：
  python build/import_zip.py "C:\\path\\service.ysp.live-1.3.25.zip"
  python build/import_zip.py xxx.zip --force        # 覆盖已存在的同名插件
  python build/import_zip.py xxx.zip --dry-run      # 只看会做什么，不写文件

它解决的问题：
  仓库源码目录 src/<addonid>/ 里要求文件是「扁平」的（addon.xml 直接躺在该目录下），
  而现成的分发包往往是 <addonid>/addon.xml 这样多套一层。导入时把这层剥掉；
  重新打包时 make_repo.py 会再补回来 —— Kodi 要求 zip 顶层有且只有一个目录。
"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

SKIP_DIRS = {".git", "__pycache__", ".idea", ".vscode", ".pytest_cache"}
SKIP_FILES = {".DS_Store", "Thumbs.db", ".gitignore", ".gitattributes"}
SKIP_SUFFIX = {".pyc", ".pyo", ".log", ".orig", ".rej"}


def parse_version(v: str) -> tuple:
    parts = re.findall(r"\d+", v or "")
    return tuple(int(p) for p in parts) if parts else (0,)


def find_manifest(zf: zipfile.ZipFile) -> tuple[str, str]:
    """返回 (前缀, addon.xml 路径)。选层级最浅的那个 addon.xml。"""
    candidates = [n for n in zf.namelist()
                  if n.lower().endswith("addon.xml") and not n.endswith("/")]
    if not candidates:
        raise SystemExit("[x] zip 里没有 addon.xml，不是有效的 Kodi 插件包")

    candidates.sort(key=lambda p: (p.count("/"), len(p)))
    best = candidates[0]
    depth = best.count("/")
    if depth > 1:
        raise SystemExit(f"[x] addon.xml 层级过深（{best}），疑似打包方式有问题")
    prefix = best[: -len("addon.xml")]
    return prefix, best


def main() -> int:
    ap = argparse.ArgumentParser(description="导入插件 zip 到 src/")
    ap.add_argument("zip", help="插件 zip 路径")
    ap.add_argument("--src", default="src", help="仓库源码目录，默认 src")
    ap.add_argument("--force", action="store_true", help="已存在时覆盖")
    ap.add_argument("--dry-run", action="store_true", help="只检查不写")
    args = ap.parse_args()

    root = Path(__file__).resolve().parent.parent
    zip_path = Path(args.zip).expanduser().resolve()
    if not zip_path.is_file():
        print(f"[x] 找不到文件: {zip_path}")
        return 1

    with zipfile.ZipFile(zip_path) as zf:
        prefix, manifest_path = find_manifest(zf)
        raw = zf.read(manifest_path)
        try:
            node = ET.fromstring(raw)
        except ET.ParseError as exc:
            print(f"[x] addon.xml 解析失败: {exc}")
            return 1

        addon_id = node.get("id")
        version = node.get("version")
        name = node.get("name", "")
        if not addon_id or not version:
            print("[x] addon.xml 缺少 id 或 version")
            return 1

        target = (root / args.src / addon_id).resolve()
        exists = target.exists()

        print(f"zip       : {zip_path.name}")
        print(f"外层前缀  : {prefix or '(无，addon.xml 已在根)'}")
        print(f"addon id  : {addon_id}")
        print(f"version   : {version}")
        print(f"name      : {name}")
        print(f"目标目录  : {target}")

        if exists:
            old_xml = target / "addon.xml"
            old_ver = "?"
            if old_xml.is_file():
                try:
                    old_ver = ET.parse(old_xml).getroot().get("version", "?")
                except Exception:
                    pass
            print(f"本地已存在: version={old_ver}")
            if parse_version(version) <= parse_version(old_ver):
                print(f"\n[!] 新版本 {version} 不高于本地 {old_ver}。")
                print("    Kodi 只认版本号递增，同版本或降级推上去用户端不会更新。")
            if not args.force:
                print("\n[x] 目录已存在，未做修改。确认要覆盖请加 --force")
                return 1
        else:
            old_ver = None

        if args.dry_run:
            print("\n(--dry-run，未写入任何文件)")
            return 0

        # 解压：剥掉 prefix
        if exists:
            shutil.rmtree(target)
        target.mkdir(parents=True)

        count = 0
        for info in zf.infolist():
            if info.is_dir():
                continue
            name_in_zip = info.filename
            if prefix and not name_in_zip.startswith(prefix):
                continue
            rel = name_in_zip[len(prefix):] if prefix else name_in_zip
            if not rel:
                continue
            parts = Path(rel).parts
            if any(p in SKIP_DIRS for p in parts[:-1]):
                continue
            if parts[-1] in SKIP_FILES or Path(parts[-1]).suffix.lower() in SKIP_SUFFIX:
                continue
            dst = target / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, dst.open("wb") as out:
                shutil.copyfileobj(src, out)
            count += 1

    try:
        shown = target.relative_to(root)
    except ValueError:
        shown = target
    print(f"\n已导入 {count} 个文件到 {shown}")
    print("\n下一步：")
    print("  1) python build/make_repo.py --check     校验")
    print(f'  2) git add -A; git commit -m "{addon_id}: {version}"; git push')
    return 0


if __name__ == "__main__":
    sys.exit(main())
