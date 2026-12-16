#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
免授权引导（影院版 / 基于 2026.10.2.2）
------------------------------------------------
原皮肤在开机时会通过 skinauto.py + skinupdate.py 执行联网授权校验与 OTA 更新。
本脚本在皮肤加载最早期直接把授权相关标志位写为“已通过”，
使整皮中所有依赖 Skin.String(authfail) / skinlogofail 的可见性判断
一律走“已授权”分支，从而彻底跳过授权验证。
同时把 skincanupdate 置 0，屏蔽“皮肤有更新”提示。
"""
import xbmc

xbmc.log("[NOAUTH] 免授权引导开始，跳过全部授权校验", level=xbmc.LOGINFO)

# authfail=0 -> 所有 !String.IsEqual(Skin.String(authfail),1) 判断为真
xbmc.executebuiltin('Skin.SetString(authfail,0)')
# skinlogofail=0 -> $EXP[skinauthid] 为真（自定义开机图/音效等可用）
xbmc.executebuiltin('Skin.SetString(skinlogofail,0)')
# 屏蔽更新提示
xbmc.executebuiltin('Skin.SetString(skincanupdate,0)')
# 清掉可能残留的授权失败窗口属性
xbmc.executebuiltin('ClearProperty(authfail,Home)')

xbmc.log("[NOAUTH] 已设置 authfail=0 skinlogofail=0 skincanupdate=0", level=xbmc.LOGINFO)
