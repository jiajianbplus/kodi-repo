#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
免授权引导（影院版 / 基于 2026.12.1.4）
------------------------------------------------
原皮肤开机时的联网授权校验与 OTA 更新机制已整体移除。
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

# 授权展示走“已授权”分支（创始用户：skinauth 非空 + authdate 在 250904..250910）
xbmc.executebuiltin('Skin.SetString(skinauth,10000)')
xbmc.executebuiltin('Skin.SetString(skinauthhide,影院版)')
xbmc.executebuiltin('Skin.SetString(authdate,250905)')
# 清掉可能残留的授权失败窗口属性
xbmc.executebuiltin('ClearProperty(authfail,Home)')

xbmc.log("[NOAUTH] 已设置 authfail=0 skinlogofail=0 skincanupdate=0", level=xbmc.LOGINFO)
