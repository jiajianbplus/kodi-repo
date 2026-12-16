# -*- coding: utf-8 -*-
"""影院版：授权管理入口已停用。"""
import xbmc
import xbmcgui

def main():
    xbmc.log("[AuthOption] 影院版免授权，无需授权", level=xbmc.LOGINFO)
    try:
        xbmcgui.Dialog().ok("影院版", "本皮肤已移除授权验证，无需登录即可使用。")
    except Exception:
        pass

if __name__ == "__main__":
    main()
