#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Kodi 兼容层：封装 xbmc / xbmcgui / xbmcvfs 差异，并提供无 Kodi 环境的
回退实现（便于在普通 Python 下做单元测试 / 远程测试）。
"""
import json
import os
import sys
import time
import urllib.request

_IN_KODI = False
xbmc = xbmcgui = xbmcvfs = xbmcaddon = None

try:
    import xbmc as _xbmc
    import xbmcgui as _xbmcgui
    try:
        import xbmcvfs as _xbmcvfs
    except ImportError:
        _xbmcvfs = None
    xbmc, xbmcgui, xbmcvfs = _xbmc, _xbmcgui, _xbmcvfs
    _IN_KODI = True
except Exception:
    pass


def in_kodi():
    return _IN_KODI


def translate_path(special):
    """special:// 路径转真实路径"""
    if _IN_KODI:
        try:
            return xbmcvfs.translatePath(special) if xbmcvfs else xbmc.translatePath(special)
        except Exception:
            try:
                return xbmc.translatePath(special)
            except Exception:
                pass
    # 回退：测试环境假定 /storage/.kodi/
    m = {
        "special://userdata": "/storage/.kodi/userdata",
        "special://profile": "/storage/.kodi/userdata",
        "special://temp": "/storage/.kodi/temp",
        "special://logpath": "/storage/.kodi/temp",
        "special://home": "/storage/.kodi",
        "special://skin": "/storage/.kodi/addons/skin.confluence.diy",
    }
    for k, v in m.items():
        if special.startswith(k):
            return v + special[len(k):]
    return special


# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------
def log(msg, level="info"):
    from .credentials import safe_log
    text = safe_log(msg)
    if _IN_KODI:
        try:
            xbmc.log("[librarySyn] " + text,
                     xbmc.LOGERROR if level == "error" else xbmc.LOGINFO)
            return
        except Exception:
            pass
    prefix = "ERROR" if level == "error" else "INFO"
    print("[%s] %s" % (prefix, text))


# ---------------------------------------------------------------------------
# UI
# ---------------------------------------------------------------------------
class UI:
    def __init__(self):
        self._progress = None

    def notify(self, title, message, icon="info", duration=5000):
        if _IN_KODI:
            try:
                xbmcgui.Dialog().notification(title, message, icon, duration)
                return
            except Exception:
                pass
        log("通知: %s - %s" % (title, message))

    def select(self, heading, options, preselect=-1):
        """返回选中索引；取消返回 -1"""
        if _IN_KODI:
            try:
                return xbmcgui.Dialog().select(heading, options, preselect=preselect)
            except TypeError:
                return xbmcgui.Dialog().select(heading, options)
        log("选择: %s" % heading)
        for i, o in enumerate(options):
            print("  [%d] %s" % (i, o))
        try:
            v = input("请选择序号(回车取消): ").strip()
            return int(v) if v else -1
        except Exception:
            return -1

    def yesno(self, heading, message, yeslabel="是", nolabel="否"):
        if _IN_KODI:
            try:
                return xbmcgui.Dialog().yesno(heading, message,
                                              nolabel=nolabel, yeslabel=yeslabel)
            except TypeError:
                return xbmcgui.Dialog().yesno(heading, message)
        log("确认: %s / %s" % (heading, message.replace("\n", " ")))
        v = input("输入 y/yes 表示是，其它为否: ").strip().lower()
        return v in ("y", "yes", "是")

    def ok(self, heading, message):
        if _IN_KODI:
            try:
                xbmcgui.Dialog().ok(heading, message)
                return
            except Exception:
                pass
        log("消息: %s\n%s" % (heading, message))

    def input(self, heading, default=""):
        if _IN_KODI:
            try:
                return xbmcgui.Dialog().input(heading, defaultt=default)
            except TypeError:
                try:
                    return xbmcgui.Dialog().input(heading)
                except Exception:
                    return default
        v = input("%s [%s]: " % (heading, default))
        return v if v else default

    def input_ip(self, heading, default="0.0.0.0"):
        """输入 IPv4 地址：优先使用 Kodi 的四段数字专用窗口，而不是全字符键盘。

        Kodi 的 INPUT_IPADDRESS 会调出 CGUIDialogNumeric(IP_ADDRESS)，
        只有数字键和四段点分输入框，遥控器/手机遥控器输入最方便。
        老版本 Kodi 没有该常量时退回 numeric(3, ...)，行为一致。
        """
        initial = default or "0.0.0.0"
        if _IN_KODI:
            ip_type = getattr(xbmcgui, "INPUT_IPADDRESS", None)
            if ip_type is not None:
                try:
                    return xbmcgui.Dialog().input(
                        heading, defaultt=initial, type=ip_type)
                except TypeError:
                    pass
                except Exception as e:
                    log("IP 专用输入窗口失败，尝试 numeric: %s" % e, "error")
            try:
                # Kodi numeric 类型 3 == IP 地址输入窗口
                return xbmcgui.Dialog().numeric(3, heading, initial)
            except Exception:
                pass
            # 最后兜底：仍用通用输入窗（保证老皮肤/异常环境不中断）
            return self.input(heading, initial)
        v = input("%s [%s]: " % (heading, initial))
        return v.strip() if v else initial

    def browse_folder(self, heading, default="/storage/backup/"):
        """弹出目录选择窗口，返回选中的目录路径；取消返回 None。
        Kodi Dialog.browse type=0 -> ShowAndGetDirectory。"""
        if _IN_KODI:
            try:
                path = xbmcgui.Dialog().browse(
                    0, heading, "files", "", False, False, default, False)
                if path:
                    return path
                return None
            except Exception as e:
                log("目录选择窗口失败: %s" % e, "error")
                return None
        v = input("%s (目录) [%s]: " % (heading, default)).strip()
        return v or default

    def browse_file(self, heading, default="/storage/backup/", mask=".tar"):
        """弹出文件选择窗口，返回选中的文件路径；取消返回 None。
        Kodi Dialog.browse type=1 -> ShowAndGetFile。"""
        if _IN_KODI:
            try:
                path = xbmcgui.Dialog().browse(
                    1, heading, "files", mask, False, False, default, False)
                if path:
                    return path
                return None
            except Exception as e:
                log("文件选择窗口失败: %s" % e, "error")
                return None
        v = input("%s (%s 文件) [%s]: " % (heading, mask, default)).strip()
        return v or None

    def ask_credentials(self, title, message, default_user="", default_pass=""):
        """
        返回 (user, password) 或 None。凭据默认自动记住，不再询问用户。
        """
        if _IN_KODI:
            try:
                self.ok(title, message)
                user = xbmcgui.Dialog().input("用户名", defaultt=default_user)
                password = ""
                try:
                    password = xbmcgui.Dialog().input(
                        "密码", defaultt="",
                        option=xbmcgui.INPUT_ALPHANUM | xbmcgui.INPUT_PASSWORD)
                except Exception:
                    password = xbmcgui.Dialog().input("密码", defaultt="")
                return (user, password)
            except Exception as e:
                log("凭据对话框失败: %s" % e, "error")
                return None
        # 回退
        self.ok(title, message)
        user = input("用户名 [%s]: " % default_user) or default_user
        import getpass
        try:
            password = getpass.getpass("密码: ")
        except Exception:
            password = input("密码: ")
        return (user, password)

    # ---- 进度条（确认窗形式） ----
    def progress_create(self, heading, message=""):
        if _IN_KODI:
            try:
                p = xbmcgui.DialogProgress()
                p.create(heading, message)
                self._progress = p
                return
            except Exception:
                pass
        self._progress = {"pct": 0, "heading": heading, "last": -1}

    def progress_update(self, pct, message):
        pct = max(0, min(100, int(pct)))
        if _IN_KODI and hasattr(self._progress, "update"):
            try:
                self._progress.update(pct, message)
                if self._progress.iscanceled():
                    return False
                return True
            except Exception:
                return True
        if isinstance(self._progress, dict):
            # 命令行下仅每 10% 打印一次
            bucket = pct // 10
            if bucket != self._progress["last"]:
                self._progress["last"] = bucket
                log("[%3d%%] %s" % (pct, message))
        return True

    def progress_close(self):
        if _IN_KODI and hasattr(self._progress, "close"):
            try:
                self._progress.close()
            except Exception:
                pass
        self._progress = None


def jsonrpc_local(method, params=None):
    """本机 JSON-RPC（Kodi 内用 xbmc.executeJSONRPC，外部回退 HTTP）"""
    payload = {"jsonrpc": "2.0", "method": method, "id": 1}
    if params is not None:
        payload["params"] = params
    if _IN_KODI:
        try:
            return json.loads(xbmc.executeJSONRPC(json.dumps(payload)))
        except Exception:
            pass
    try:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            "http://127.0.0.1:8080/jsonrpc", data=data,
            headers={"Content-Type": "application/json"})
        return json.loads(urllib.request.urlopen(req, timeout=5).read())
    except Exception as e:
        return {"error": str(e)}


def reload_skin():
    """重新加载本机 Kodi 皮肤，使更新后的媒体库立即生效（无需重启）"""
    if _IN_KODI:
        try:
            xbmc.executebuiltin("ReloadSkin()")
            log("已触发 ReloadSkin（本机）")
            return True
        except Exception as e:
            log("ReloadSkin 失败: %s" % e, "error")
            return False
    log("（非 Kodi 环境，跳过 ReloadSkin）")
    return False


# ---------------------------------------------------------------------------
# 本机 Kodi 设置读写（“允许其他设备控制” = services.esenabled）
# ---------------------------------------------------------------------------
def get_local_setting(setting, default=None):
    """读取本机 Kodi 设置值；失败返回 default。"""
    r = jsonrpc_local("Settings.GetSettingValue", {"setting": setting})
    try:
        return r["result"]["value"]
    except Exception:
        return default


def set_local_setting(setting, value):
    """设置本机 Kodi 设置值，立即生效；返回是否成功。"""
    r = jsonrpc_local("Settings.SetSettingValue",
                      {"setting": setting, "value": value})
    return bool(r and r.get("result") is True)


def sleep(ms):
    if _IN_KODI:
        xbmc.sleep(ms)
    else:
        time.sleep(ms / 1000.0)


def abort_requested():
    if _IN_KODI:
        try:
            return xbmc.abortRequested
        except Exception:
            return False
    return False
