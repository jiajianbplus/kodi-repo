# -*- coding: utf-8 -*-
"""最小可用的 Kodi 视频插件骨架：Kodi 19+（Python 3）。"""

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


def list_root():
    items = [
        ("Hello World", "hello"),
        ("插件版本", "version"),
    ]
    listing = []
    for label, action in items:
        url = build_url({"action": action})
        li = xbmcgui.ListItem(label=label)
        listing.append((url, li, action != "version"))

    xbmcplugin.addDirectoryItems(HANDLE, listing, len(listing))
    xbmcplugin.endOfDirectory(HANDLE)


def play_demo():
    li = xbmcgui.ListItem(label="Hello World")
    li.setInfo("video", {"title": "Hello World", "plot": "来自自建仓库的示例条目"})
    xbmcplugin.setResolvedUrl(HANDLE, True, li)


def main():
    args = urllib.parse.parse_qs(sys.argv[2][1:]) if len(sys.argv) > 2 else {}
    action = args.get("action", [None])[0]

    xbmc.log(f"[{ADDON_ID}] action={action}", xbmc.LOGDEBUG)

    if action == "hello":
        play_demo()
    elif action == "version":
        xbmcgui.Dialog().ok(ADDON_NAME, f"当前版本：{ADDON.getAddonInfo('version')}")
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
    else:
        list_root()


if __name__ == "__main__":
    main()
