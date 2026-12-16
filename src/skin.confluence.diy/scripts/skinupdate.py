# -*- coding: utf-8 -*-
"""影院版：在线升级已移除。"""
import xbmc
import xbmcgui

def main():
    xbmc.log("[SkinUpdate] 影院版已移除在线升级", level=xbmc.LOGINFO)
    try:
        xbmcgui.Dialog().ok("影院版", "本皮肤已移除在线升级功能。",
                            "请手动安装新版 zip，或使用皮肤自带的备份/恢复功能。")
    except Exception:
        pass

if __name__ == "__main__":
    main()
