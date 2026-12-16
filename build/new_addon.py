#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
新建 Kodi 插件骨架（无第三方依赖）

用法：
  python build/new_addon.py --id plugin.video.myplugin --name "我的插件"
  python build/new_addon.py --id service.myservice --name "我的服务" --type service
  python build/new_addon.py --id script.myscript --name "我的脚本" --type script

生成物：
  src/<id>/
    addon.xml
    <入口>.py
    resources/icon.png
    resources/fanart.png

生成后直接 python build/make_repo.py 就能出包；version 从 1.0.0 起。
"""

from __future__ import annotations

import argparse
import colorsys
import hashlib
import struct
import sys
import zlib
from pathlib import Path

# type -> (extension point, 入口文件名, provides 或 None)
TYPES = {
    "video": ("xbmc.python.pluginsource", "addon.py", "video"),
    "audio": ("xbmc.python.pluginsource", "addon.py", "audio"),
    "program": ("xbmc.python.pluginsource", "addon.py", "executable"),
    "script": ("xbmc.python.script", "default.py", None),
    "service": ("xbmc.service", "service.py", None),
}


# ---------------- PNG 生成（纯标准库，不依赖 Pillow） ----------------

def _chunk(typ: bytes, data: bytes) -> bytes:
    return (struct.pack(">I", len(data)) + typ + data
            + struct.pack(">I", zlib.crc32(typ + data) & 0xFFFFFFFF))


def write_gradient_png(path: Path, w: int, h: int, hue: float) -> None:
    """生成对角渐变 PNG，色相由插件 id 决定，保证每个插件颜色不同。"""
    c1 = colorsys.hsv_to_rgb(hue, 0.72, 0.95)
    c2 = colorsys.hsv_to_rgb((hue + 0.08) % 1.0, 0.85, 0.45)
    r1, g1, b1 = (int(v * 255) for v in c1)
    r2, g2, b2 = (int(v * 255) for v in c2)

    rows = []
    denom = max(w + h - 2, 1)
    for y in range(h):
        row = bytearray(w * 3 + 1)
        row[0] = 0  # filter type: None
        i = 1
        base = y / denom
        step = 1.0 / denom
        t = base
        for _ in range(w):
            row[i] = int(r1 + (r2 - r1) * t)
            row[i + 1] = int(g1 + (g2 - g1) * t)
            row[i + 2] = int(b1 + (b2 - b1) * t)
            i += 3
            t += step
        rows.append(bytes(row))

    raw = b"".join(rows)
    png = (b"\x89PNG\r\n\x1a\n"
           + _chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
           + _chunk(b"IDAT", zlib.compress(raw, 9))
           + _chunk(b"IEND", b""))
    path.write_bytes(png)


# ---------------- 模板 ----------------

ADDON_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<addon id="{addon_id}" name="{name}" version="1.0.0" provider-name="{provider}">
    <requires>
        <import addon="xbmc.python" version="3.0.0"/>
    </requires>
    <extension point="{point}" library="{entry}">
{extra}    </extension>
    <extension point="xbmc.addon.metadata">
        <summary lang="zh_CN">{name}</summary>
        <summary lang="en_GB">{name}</summary>
        <description lang="zh_CN">待补充说明。</description>
        <description lang="en_GB">TODO.</description>
        <platform>all</platform>
        <license>GPL-2.0-only</license>
        <assets>
            <icon>resources/icon.png</icon>
            <fanart>resources/fanart.png</fanart>
        </assets>
    </extension>
</addon>
"""

PLUGIN_PY = '''# -*- coding: utf-8 -*-
"""{name} —— Kodi 19+ (Python 3) 插件入口。"""

import sys
import urllib.parse

import xbmc
import xbmcgui
import xbmcplugin
import xbmcaddon

ADDON = xbmcaddon.Addon()
ADDON_ID = ADDON.getAddonInfo("id")
ADDON_NAME = ADDON.getAddonInfo("name")

HANDLE = int(sys.argv[1]) if len(sys.argv) > 1 else -1
BASE_URL = sys.argv[0] if sys.argv else ""


def build_url(query):
    return BASE_URL + "?" + urllib.parse.urlencode(query)


def list_items():
    listing = []
    for label, action in (("示例条目", "play"), ("插件信息", "info")):
        li = xbmcgui.ListItem(label=label)
        listing.append((build_url({{"action": action}}), li, action == "play"))
    xbmcplugin.addDirectoryItems(HANDLE, listing, len(listing))
    xbmcplugin.endOfDirectory(HANDLE)


def play():
    li = xbmcgui.ListItem(label="示例条目")
    li.setInfo("video", {{"title": "示例条目", "plot": "替换成你自己的播放逻辑"}})
    # li.setPath("https://example.com/video.mp4")   # 直链示例
    xbmcplugin.setResolvedUrl(HANDLE, True, li)


def main():
    args = urllib.parse.parse_qs(sys.argv[2][1:]) if len(sys.argv) > 2 else {{}}
    action = args.get("action", [None])[0]
    xbmc.log(f"[{{ADDON_ID}}] action={{action}}", xbmc.LOGDEBUG)

    if action == "play":
        play()
    elif action == "info":
        xbmcgui.Dialog().ok(ADDON_NAME, f"版本 {{ADDON.getAddonInfo('version')}}")
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
    else:
        list_items()


if __name__ == "__main__":
    main()
'''

SERVICE_PY = '''# -*- coding: utf-8 -*-
"""{name} —— 后台服务，随 Kodi 启动。"""

import time

import xbmc
import xbmcaddon

ADDON = xbmcaddon.Addon()
ADDON_ID = ADDON.getAddonInfo("id")


class Worker(xbmc.Monitor):
    def __init__(self):
        super().__init__()

    def run(self):
        xbmc.log(f"[{{ADDON_ID}}] service started", xbmc.LOGINFO)
        while not self.abortRequested():
            # TODO: 这里放你的周期任务
            if self.waitForAbort(30):
                break
        xbmc.log(f"[{{ADDON_ID}}] service stopped", xbmc.LOGINFO)


if __name__ == "__main__":
    Worker().run()
'''


def main() -> int:
    ap = argparse.ArgumentParser(description="新建 Kodi 插件骨架")
    ap.add_argument("--id", required=True, help="插件 id，如 plugin.video.myplugin")
    ap.add_argument("--name", required=True, help="显示名称")
    ap.add_argument("--type", default="video", choices=sorted(TYPES), help="插件类型")
    ap.add_argument("--provider", default="jiajianbplus", help="作者")
    ap.add_argument("--out", default="src", help="输出根目录，默认 src")
    args = ap.parse_args()

    root = Path(__file__).resolve().parent.parent
    out = (root / args.out).resolve()
    addon_dir = out / args.id

    if addon_dir.exists():
        print(f"[x] 已存在: {addon_dir}")
        return 1

    point, entry, provides = TYPES[args.type]
    extra = f"        <provides>{provides}</provides>\n" if provides else ""
    if args.type == "service":
        extra = '        <start>startup</start>\n'

    (addon_dir / "resources").mkdir(parents=True)

    (addon_dir / "addon.xml").write_text(
        ADDON_XML.format(addon_id=args.id, name=args.name, provider=args.provider,
                         point=point, entry=entry, extra=extra),
        encoding="utf-8", newline="\n")

    if args.type == "service":
        src = SERVICE_PY.format(name=args.name)
    else:
        src = PLUGIN_PY.format(name=args.name)
    (addon_dir / entry).write_text(src, encoding="utf-8", newline="\n")

    hue = (int(hashlib.sha1(args.id.encode()).hexdigest()[:6], 16) % 1000) / 1000.0
    write_gradient_png(addon_dir / "resources" / "icon.png", 512, 512, hue)
    write_gradient_png(addon_dir / "resources" / "fanart.png", 1280, 720, hue)

    try:
        shown = addon_dir.relative_to(root)
    except ValueError:
        shown = addon_dir
    print(f"已创建 {shown}")
    print(f"  类型: {args.type}   入口: {entry}   extension: {point}")
    print(f"  版本: 1.0.0")
    print("\n下一步：")
    print("  1) 编辑 addon.xml 补 summary/description")
    print("  2) 替换 resources/icon.png（512x512）和 fanart.png（1280x720）")
    print("  3) python build/make_repo.py      本地出包验证")
    print("  4) git add -A; git commit -m \"add " + args.id + ": 1.0.0\"; git push")
    return 0


if __name__ == "__main__":
    sys.exit(main())
