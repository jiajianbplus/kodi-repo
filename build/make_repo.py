#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Kodi 插件仓库构建脚本（无第三方依赖，Python 3.9+）

它做三件事：
  1. 把 src/ 下每个插件目录打包成 zips/<addonid>/<addonid>-<version>.zip（addon.xml 位于 zip 根目录）
  2. 汇总所有 addon.xml 生成仓库根目录的 addons.xml
  3. 计算 addons.xml 的 MD5，写入 addons.xml.md5

用法：
  python build/make_repo.py                       # 默认 --src src --out docs
  python build/make_repo.py --src src --out docs
  python build/make_repo.py --clean               # 先清空输出目录（含历史旧版本 zip）
  python build/make_repo.py --check               # 只校验，不写文件
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

XML_DECL = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'

# 打包时跳过的目录名 / 文件名 / 扩展名
SKIP_DIRS = {".git", "__pycache__", ".idea", ".vscode", ".mypy_cache", ".pytest_cache", "node_modules"}
SKIP_FILES = {".DS_Store", "Thumbs.db", ".gitignore", ".gitattributes"}
SKIP_SUFFIX = {".pyc", ".pyo", ".zip", ".log", ".orig", ".rej"}

CACHE_NAME = ".build-cache.json"


def sha1_file(path: Path) -> str:
    h = hashlib.sha1()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def collect_files(addon_dir: Path) -> list[Path]:
    """返回需要打进 zip 的文件（相对 addon_dir 的路径），已排序。"""
    out: list[Path] = []
    for p in sorted(addon_dir.rglob("*")):
        if p.is_dir():
            continue
        rel_parts = p.relative_to(addon_dir).parts
        if any(part in SKIP_DIRS for part in rel_parts[:-1]):
            continue
        if p.name in SKIP_FILES or p.suffix.lower() in SKIP_SUFFIX:
            continue
        out.append(p.relative_to(addon_dir))
    return out


def fingerprint(addon_dir: Path, files: list[Path]) -> str:
    """内容指纹：路径 + 内容哈希，用于判断"同版本内容是否变了"。"""
    h = hashlib.sha1()
    for rel in files:
        h.update(rel.as_posix().encode("utf-8"))
        h.update(b"\0")
        h.update(sha1_file(addon_dir / rel).encode("ascii"))
        h.update(b"\0")
    return h.hexdigest()


def read_manifest(addon_dir: Path) -> ET.Element:
    manifest = addon_dir / "addon.xml"
    if not manifest.is_file():
        raise ValueError(f"{addon_dir} 缺少 addon.xml")
    return ET.parse(manifest).getroot()


def declare(level: int, msg: str) -> None:
    print(f"{'  ' * level}{msg}")


def build(src: Path, out: Path, clean: bool, check: bool) -> int:
    if not src.is_dir():
        print(f"[!] 源目录不存在: {src}")
        return 1

    addon_dirs = sorted(p for p in src.iterdir() if p.is_dir() and (p / "addon.xml").is_file())
    if not addon_dirs:
        print(f"[!] {src} 下没有找到任何含 addon.xml 的目录")
        return 1

    cache_path = out / CACHE_NAME
    cache: dict[str, dict[str, str]] = {}
    if cache_path.is_file():
        try:
            cache = json.loads(cache_path.read_text("utf-8"))
        except Exception:
            cache = {}

    warnings: list[str] = []
    errors: list[str] = []
    manifests: list[ET.Element] = []
    seen_ids: dict[str, str] = {}

    if clean and out.exists() and not check:
        shutil.rmtree(out)
    if not check:
        out.mkdir(parents=True, exist_ok=True)
        (out / "zips").mkdir(exist_ok=True)

    for addon_dir in addon_dirs:
        try:
            root = read_manifest(addon_dir)
        except Exception as exc:
            errors.append(f"{addon_dir.name}: addon.xml 解析失败 -> {exc}")
            continue

        addon_id = root.get("id")
        version = root.get("version")
        if not addon_id or not version:
            errors.append(f"{addon_dir.name}: addon.xml 缺少 id 或 version 属性")
            continue
        if addon_dir.name != addon_id:
            errors.append(f"{addon_dir.name}: 目录名与 addon id「{addon_id}」不一致（会导致 Kodi 找不到 zip）")
            continue
        if addon_id in seen_ids:
            errors.append(f"{addon_id}: 重复的 addon id")
            continue
        seen_ids[addon_id] = version

        if root.find("extension[@point='xbmc.addon.metadata']") is None:
            warnings.append(f"{addon_id}: 缺少 xbmc.addon.metadata 扩展，Kodi 列表里会缺少简介/图标")

        files = collect_files(addon_dir)
        if Path("addon.xml") not in files:
            errors.append(f"{addon_id}: addon.xml 未包含在打包列表中")
            continue

        # 校验 assets 声明的文件是否存在
        for node in root.iter():
            if node.tag in ("icon", "fanart", "banner", "clearlogo", "screenshot") and (node.text or "").strip():
                rel = node.text.strip()
                if not (addon_dir / rel).is_file():
                    warnings.append(f"{addon_id}: assets 声明的 {rel} 不存在")

        manifests.append(root)

        fp = fingerprint(addon_dir, files)
        prev_version = next(iter(cache.get(addon_id, {})), None)
        prev_fp = cache.get(addon_id, {}).get(version)

        zip_dir = out / "zips" / addon_id
        zip_path = zip_dir / f"{addon_id}-{version}.zip"

        if zip_path.is_file() and prev_fp and prev_fp != fp:
            warnings.append(
                f"{addon_id} {version}: 该版本 zip 已发布过但内容有改动。"
                f"Kodi 只按 version 判断更新，必须把 version 调高才会推送出去。"
            )

        declare(0, f"{addon_id}  {version}  ({len(files)} 个文件)")
        if check:
            continue

        zip_dir.mkdir(parents=True, exist_ok=True)
        tmp = zip_path.with_suffix(".zip.tmp")
        # Kodi 从 zip 安装插件时，要求压缩包顶层「有且只有一个文件夹」：
        #   xbmc/addons/AddonInstaller.cpp  InstallFromZip()
        #   if (!CDirectory::GetDirectory(...) || items.Size() != 1 || !items[0]->m_bIsFolder)
        # 也就是说 addon.xml 必须位于 <addonid>/ 这一层之下，裸露在根会报
        # 「installing addon failed - itemsize: N, first item is folder: false」。
        # 官方镜像 mirrors.kodi.tv 的包同样是这个结构。
        top = f"{addon_id}/"
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            zi = zipfile.ZipInfo(top)
            zi.external_attr = (0o755 << 16) | 0x10  # 标记为目录
            zf.writestr(zi, b"")
            for rel in files:
                zf.write(addon_dir / rel, arcname=top + rel.as_posix())

        # 自检：顶层只能有一个条目，且它就是 <addonid>/
        with zipfile.ZipFile(tmp) as chk:
            tops = {n.split("/")[0] for n in chk.namelist()}
            if tops != {addon_id}:
                raise SystemExit(
                    f"[x] {zip_path.name} 顶层结构异常（{'、'.join(sorted(tops))}），Kodi 会拒绝安装"
                )
        tmp.replace(zip_path)

        # Kodi 在未安装插件时，会从 zips/<id>/ 里找 icon.png / fanart.jpg 来显示
        for asset, dst_name in (("icon.png", "icon.png"), ("fanart.jpg", "fanart.jpg")):
            hit = next((p for p in (addon_dir / "resources").glob(asset) if p.is_file()), None) if (addon_dir / "resources").is_dir() else None
            if hit is None and (addon_dir / asset).is_file():
                hit = addon_dir / asset
            if hit is not None:
                shutil.copy2(hit, zip_dir / dst_name)

        cache.setdefault(addon_id, {})[version] = fp

        old_versions = [v for v in cache[addon_id] if v != version]
        if old_versions and prev_version and prev_version != version:
            declare(1, f"历史版本: {', '.join(sorted(old_versions))}（旧 zip 保留，可手动删除）")

    if errors:
        print("\n构建失败：")
        for e in errors:
            print(f"  [x] {e}")
        return 1

    # ---- 生成 addons.xml ----
    addons_root = ET.Element("addons")
    for node in sorted(manifests, key=lambda n: n.get("id", "")):
        addons_root.append(node)

    tree = ET.ElementTree(addons_root)
    if hasattr(ET, "indent"):
        ET.indent(tree, space="  ")

    body = ET.tostring(addons_root, encoding="unicode")
    content = XML_DECL + body + "\n"
    data = content.encode("utf-8")
    md5 = hashlib.md5(data).hexdigest()

    if check:
        print(f"\n校验通过：{len(manifests)} 个插件。addons.xml 预计 {len(data)} 字节，MD5 {md5}")
        for w in warnings:
            print(f"  [!] {w}")
        return 0

    (out / "addons.xml").write_bytes(data)
    # Kodi 只读取前 32 个字符，所以纯 MD5 十六进制串即可
    (out / "addons.xml.md5").write_text(md5 + "\n", encoding="ascii")
    cache_path.write_text(json.dumps(cache, indent=2, sort_keys=True, ensure_ascii=False), encoding="utf-8")

    print(f"\n输出目录: {out}")
    print(f"  addons.xml      {len(data)} 字节")
    print(f"  addons.xml.md5  {md5}")
    for w in warnings:
        print(f"  [!] {w}")
    print("\n完成。把整个输出目录的内容原样部署到静态站点根目录即可。")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="构建 Kodi 插件仓库（addons.xml + zips）")
    ap.add_argument("--src", default="src", help="插件源码根目录，默认 src")
    ap.add_argument("--out", default="docs", help="输出目录，默认 docs")
    ap.add_argument("--clean", action="store_true", help="构建前清空输出目录")
    ap.add_argument("--check", action="store_true", help="只校验，不写任何文件")
    args = ap.parse_args()

    root_dir = Path(__file__).resolve().parent.parent
    src = (root_dir / args.src).resolve()
    out = (root_dir / args.out).resolve()
    return build(src, out, args.clean, args.check)


if __name__ == "__main__":
    sys.exit(main())
