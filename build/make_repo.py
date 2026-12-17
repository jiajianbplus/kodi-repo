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

# ── 平台变体 ────────────────────────────────────────────────────────────────
# 一个源码目录可以派生多个 addon id 的包，用来做「同一插件、多个平台」发布。
# 为什么必须换 id：addons.xml 里同一个 id 出现多次时 Kodi 只保留版本最高的一条，
# 而且 <datadir> 的取包路径固定是 zips/<addonid>/<addonid>-<version>.zip，
# 没有「按平台挑文件」的机制 —— 三个平台包用同一个 id 只会互相顶掉。
#
# 键是源码目录名（必须等于 addon.xml 的 id）；命中后该目录本身不再单独出包，
# 只按下面列表逐个出变体：
#   suffix   变体 id = 原 id + suffix
#   name     写进 addon.xml 的显示名（Kodi 插件列表里靠它区分平台）
#   keep_bin 只保留 resources/bin/ 下这几个平台目录，其余不打包
VARIANTS: dict[str, list[dict]] = {
    "plugin.video.simplelive": [
        {"suffix": "-arm64", "name": "Simple Live 直播 (ARM64)", "keep_bin": ["linux-aarch64"]},
        {"suffix": "-arm32", "name": "Simple Live 直播 (ARM32)", "keep_bin": ["linux-armv7"]},
        {"suffix": "-win64", "name": "Simple Live 直播 (Win64)", "keep_bin": ["windows-x86_64"]},
        {"suffix": "-linux64", "name": "Simple Live 直播 (Linux x64)", "keep_bin": ["linux-x86_64"]},
    ],
}


def sha1_file(path: Path) -> str:
    h = hashlib.sha1()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def collect_files(addon_dir: Path, excluded: tuple[str, ...] = ()) -> list[Path]:
    """返回需要打进 zip 的文件（相对 addon_dir 的路径），已排序。

    excluded 是相对路径前缀元组，命中的文件不打包（平台变体用来剔掉别的平台的二进制）。
    """
    out: list[Path] = []
    for p in sorted(addon_dir.rglob("*")):
        if p.is_dir():
            continue
        rel_parts = p.relative_to(addon_dir).parts
        if any(part in SKIP_DIRS for part in rel_parts[:-1]):
            continue
        if p.name in SKIP_FILES:
            continue
        if p.suffix.lower() in SKIP_SUFFIX:
            # resources/packages/ 下的内嵌 zip 是插件离线安装包（安装器要读它），必须保留
            if p.suffix.lower() != ".zip" or "packages" not in rel_parts[:-1]:
                continue
        rel = p.relative_to(addon_dir)
        if excluded and any(rel.as_posix().startswith(prefix) for prefix in excluded):
            continue
        out.append(rel)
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


def expand_variants(addon_dir: Path, root: ET.Element) -> list[dict]:
    """把源码目录展开成若干个出包条目（无变体配置时就是一个原样条目）。"""
    base_id = root.get("id")
    specs = VARIANTS.get(addon_dir.name) or VARIANTS.get(base_id)
    if not specs:
        return [{"addon_id": base_id, "root": root, "excluded": (), "patched": False}]

    bin_root = addon_dir / "resources" / "bin"
    platforms = sorted(p.name for p in bin_root.iterdir() if p.is_dir()) if bin_root.is_dir() else []

    entries: list[dict] = []
    for spec in specs:
        variant_id = f"{base_id}{spec['suffix']}"
        # 深拷贝一份 manifest，只改变体的 id / name，不动源码文件
        vroot = ET.fromstring(ET.tostring(root))
        vroot.set("id", variant_id)
        if spec.get("name"):
            vroot.set("name", spec["name"])
        keep = spec.get("keep_bin")
        excluded: tuple[str, ...] = ()
        if keep:
            drop = [name for name in platforms if name not in keep]
            excluded = tuple(f"resources/bin/{name}/" for name in drop)
        entries.append({"addon_id": variant_id, "root": vroot, "excluded": excluded, "patched": True})
    return entries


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

    def emit(addon_dir: Path, entry: dict) -> None:
        """打包一个出包条目（原插件或某个平台变体）。"""
        addon_id = entry["addon_id"]
        node = entry["root"]
        version = node.get("version")

        if addon_id in seen_ids:
            errors.append(f"{addon_id}: 重复的 addon id")
            return
        seen_ids[addon_id] = version

        if node.find("extension[@point='xbmc.addon.metadata']") is None:
            warnings.append(f"{addon_id}: 缺少 xbmc.addon.metadata 扩展，Kodi 列表里会缺少简介/图标")

        files = collect_files(addon_dir, entry["excluded"])
        if Path("addon.xml") not in files:
            errors.append(f"{addon_id}: addon.xml 未包含在打包列表中")
            return

        # 校验 assets 声明的文件是否存在
        for a in node.iter():
            if a.tag in ("icon", "fanart", "banner", "clearlogo", "screenshot") and (a.text or "").strip():
                rel = a.text.strip()
                if not (addon_dir / rel).is_file():
                    warnings.append(f"{addon_id}: assets 声明的 {rel} 不存在")

        manifests.append(node)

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

        declare(1 if len(entry.get("excluded", ()) or ()) else 0, f"{addon_id}  {version}  ({len(files)} 个文件)")
        if check:
            return

        zip_dir.mkdir(parents=True, exist_ok=True)
        tmp = zip_path.with_suffix(".zip.tmp")
        # Kodi 从 zip 安装插件时，要求压缩包顶层「有且只有一个文件夹」：
        #   xbmc/addons/AddonInstaller.cpp  InstallFromZip()
        #   if (!CDirectory::GetDirectory(...) || items.Size() != 1 || !items[0]->m_bIsFolder)
        # 也就是说 addon.xml 必须位于 <addonid>/ 这一层之下，裸露在根会报
        # 「installing addon failed - itemsize: N, first item is folder: false」。
        # 注意：不要额外写 <addonid>/ 这个目录条目，主流打包工具（以及能在 Kodi 上
        # 正常安装的第三方仓库包）都不写，顶层目录由文件路径推断出来。
        top = f"{addon_id}/"
        # 平台变体的 addon.xml 必须「改写过」再打进包里。Kodi 的流程是先读仓库清单
        # （addons.xml）列出可安装项，用户点安装后才下载 zip，最后按 zip 内 addon.xml
        # 的 id 落地成目录。如果包里还是原 id，装出来的是另一个插件，和清单里的变体 id
        # 对不上 —— 清单显示 arm64、装完却成了无后缀的那个。
        patched_xml = None
        if entry.get("patched"):
            deep = ET.fromstring(ET.tostring(node))
            if hasattr(ET, "indent"):
                ET.indent(deep, space="    ")
            patched_xml = (XML_DECL + ET.tostring(deep, encoding="unicode") + "\n").encode("utf-8")

        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            for rel in files:
                arc = top + rel.as_posix()
                if patched_xml is not None and rel.as_posix() == "addon.xml":
                    zf.writestr(arc, patched_xml)
                else:
                    zf.write(addon_dir / rel, arcname=arc)

        # 自检：顶层只能有一个条目，且它就是 <addonid>/
        with zipfile.ZipFile(tmp) as chk:
            tops = {n.split("/")[0] for n in chk.namelist()}
            if tops != {addon_id}:
                raise SystemExit(
                    f"[x] {zip_path.name} 顶层结构异常（{'、'.join(sorted(tops))}），Kodi 会拒绝安装"
                )
        tmp.replace(zip_path)

        # Kodi 在未安装插件时，会从 zips/<id>/ 里找 icon.png / fanart.jpg 来显示
        for asset in ("icon.png", "fanart.jpg"):
            hit = None
            if (addon_dir / "resources").is_dir():
                hit = next((p for p in (addon_dir / "resources").glob(asset) if p.is_file()), None)
            if hit is None and (addon_dir / asset).is_file():
                hit = addon_dir / asset
            if hit is not None:
                shutil.copy2(hit, zip_dir / asset)

        cache.setdefault(addon_id, {})[version] = fp

        old_versions = [v for v in cache[addon_id] if v != version]
        if old_versions and prev_version and prev_version != version:
            declare(2, f"历史版本: {', '.join(sorted(old_versions))}（旧 zip 保留，可手动删除）")

    for addon_dir in addon_dirs:
        try:
            root = read_manifest(addon_dir)
        except Exception as exc:
            errors.append(f"{addon_dir.name}: addon.xml 解析失败 -> {exc}")
            continue

        base_id = root.get("id")
        if not base_id or not root.get("version"):
            errors.append(f"{addon_dir.name}: addon.xml 缺少 id 或 version 属性")
            continue
        if addon_dir.name != base_id:
            errors.append(f"{addon_dir.name}: 目录名与 addon id「{base_id}」不一致（会导致 Kodi 找不到 zip）")
            continue

        entries = expand_variants(addon_dir, root)
        if len(entries) > 1:
            declare(0, f"{base_id} {root.get('version')}  ->  {len(entries)} 个平台变体（本目录本身不出包）")
        for entry in entries:
            emit(addon_dir, entry)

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
