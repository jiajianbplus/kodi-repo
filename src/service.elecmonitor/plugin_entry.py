# -*- coding: utf-8 -*-
"""115 播放路由（Kodi plugin 入口）：把直链交给播放器，同时带上真实片名。

为什么需要这一层
----------------
以前是 ``Player.Open {"item": {"file": 直链}}``。Kodi 对裸 URL 没有任何条目
元数据，屏幕上的「正在播放」只能从 URL 里取文件名 —— 而 115 的在线播放地址
是 ``https://115.com/api/video/m3u8/<pickcode>.m3u8``，于是电视上显示成一串
pickcode（``<pickcode>.m3u8``），看起来像 id 不像片名。

Kodi 的标题来自 **播放项的 ListItem**，插件才有权给它设 label / info。所以
起播改走 ``plugin://service.elecmonitor/play?file_id=…&name=…``：这里现签直链、
建一个带标题的 ListItem，再 ``setResolvedUrl``。设备端、手机副屏、播放列表
从此看到的是同一个片名。

地址里**不带直链**（只带 file_id 与文件名），这样每次生成的路径稳定，
Kodi 的「继续播放」进度记录才不会因为直链参数变化而分裂。
"""
import json
import os
import sys
import urllib.parse
import urllib.request

import xbmc
import xbmcgui
import xbmcplugin

_HERE = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else ""
if _HERE and _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import pan115

LOG = "elecmonitor"
AUDIO_EXT = (".mp3", ".flac", ".wav", ".m4a", ".aac", ".ape", ".ogg", ".wma", ".dsf", ".dff")


def _params():
    """plugin:// 的参数。argv 的形态不固定（handle 可能为空 / -1；Kodi 还会在末尾
    追加自己的片段），所以逐段解析，不只看 argv[2]。

    CoreELEC 盒子 真机实测的坑（2026-12-06）：点开目录时 Kodi 追加了
    ``argv=[url, '19', '?action=candidates&sid=777', 'resume:false']``。
    旧办法是把这些片段用空格拼成一串再解析，``sid`` 就成了 ``'777 resume:false'``
    —— 候选列表永远对不上、电视上恒为「0 项」。现在每段各自解析（有 ``?`` 的只取
    其后、有 ``&`` 开头的去掉），没有 query 的 Kodi 片段（``resume:false`` 之类）自然丢弃。
    整串里没有任何 query 键时才退回老办法（兼容被按空格拆开的多段参数）。"""
    out, pieces = {}, []
    for a in sys.argv[1:]:
        a = str(a)
        if a.lstrip("-").isdigit():
            continue
        i = a.rfind("?")
        pieces.append(a[i + 1:] if i >= 0 else a.lstrip("&"))
    for p in pieces:
        if "=" not in p:                  # Kodi 自己的片段（resume:false / play:0 …）不是 query
            continue
        try:
            for k, v in urllib.parse.parse_qsl(p, keep_blank_values=True):
                out.setdefault(k, v)
        except (ValueError, TypeError):
            pass
    if out:
        return out
    # 退路：老办法 —— 把所有片段拼起来再找第一个 ?
    raw = " ".join(str(a) for a in sys.argv[1:] if not str(a).lstrip("-").isdigit())
    i = raw.find("?")
    if i >= 0:
        raw = raw[i + 1:]
    try:
        return dict(urllib.parse.parse_qsl(raw.lstrip("?"), keep_blank_values=True))
    except (ValueError, TypeError):
        return {}


def _rpc(method, params=None):
    """plugin 入口跑在 Kodi 自己的解释器里：JSON-RPC 直接交给 xbmc.executeJSONRPC
    （4.5，移植 LE.Monitor 1.1.5 的连接方式），不经过 Kodi 的网页服务 8080；
    拿不到返回再退回 8080。只用来看媒体库条目（取播放路径），不发控制指令。"""
    body = {"jsonrpc": "2.0", "method": method, "id": 1, "params": params or {}}
    try:
        ret = xbmc.executeJSONRPC(json.dumps(body))
    except Exception:                                  # noqa: BLE001
        ret = ""
    if isinstance(ret, str) and ret.strip():
        try:
            return json.loads(ret).get("result")
        except ValueError:
            pass
    req = urllib.request.Request("http://127.0.0.1:8080/jsonrpc",
                                 data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=8) as r:
        return json.loads(r.read().decode("utf-8", "replace")).get("result")


def _voice_builtin(cmd):
    """3.38：执行一条 Kodi 内置命令（语控 Keymap 预设 / 自定义命令）。

    采集进程是 Kodi 外面的独立 Python，没有 xbmc 模块，JSON-RPC 也没有
    ExecuteBuiltIn；所以由它 ``Addons.ExecuteAddon(action=builtin&cmd=…)``
    唤起这里，在 Kodi 自己的解释器里 ``executebuiltin``。"""
    try:
        ret = xbmc.executebuiltin(cmd)
        xbmc.log("[%s] 语控命令：%s → %r" % (LOG, cmd, ret), xbmc.LOGINFO)
    except Exception as exc:                       # noqa: BLE001
        xbmc.log("[%s] 语控命令执行失败：%s（%r）" % (LOG, cmd, exc), xbmc.LOGERROR)
    xbmcplugin.endOfDirectory(int(sys.argv[1]) if len(sys.argv) > 1 and
                              str(sys.argv[1]).lstrip("-").isdigit() else -1, False)


def _cand_load(sid):
    """候选会话：先读自己目录下的文件；读不到或 sid 对不上，再向采集进程要。

    两边可能是两处部署、不在同一目录（小主机：systemd 托管 /storage/elec-monitor，
    addon 目录另有一份）—— 采集进程写的是它那边的文件，这里本地读不到就得走
    ``/api/xiaoai/candidates``，否则电视上恒为「0 项」。"""
    import xiaoi
    obj = xiaoi.candidates(sid)
    if obj:
        return obj
    import xbmcaddon                             # 只有这一条退路要用到
    try:
        port = int(xbmcaddon.Addon().getSetting("port") or 8099)
    except (TypeError, ValueError, RuntimeError):
        port = 8099
    url = "http://127.0.0.1:%d/api/xiaoai/candidates?sid=%s" % (
        port, urllib.parse.quote(str(sid or "")))
    try:
        with urllib.request.urlopen(url, timeout=4) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except (OSError, ValueError) as exc:
        xbmc.log("[%s] 候选列表本地没有，向采集进程取也失败：%s（%r）" % (LOG, url, exc), xbmc.LOGERROR)
        return {}
    if not isinstance(data, dict) or str(data.get("sid")) != str(sid):
        xbmc.log("[%s] 候选列表 sid 不符（采集进程）：文件=%r 请求=%r" % (LOG, data.get("sid"), sid),
                 xbmc.LOGERROR)
        return {}
    return data


def _voice_candidates(handle, args):
    """3.38：电视端候选列表（「为您找到以下影片，可以说第几个，或用遥控器选择」）。"""
    obj = _cand_load(args.get("sid"))
    items = obj.get("items") or []
    xbmc.log("[%s] 电视端候选列表：argv=%r args=%r 列出 %d 项" % (LOG, [str(a)[:60] for a in sys.argv], args, len(items)),
             xbmc.LOGINFO)
    base = "plugin://service.elecmonitor/?action=pick&sid=%s" % urllib.parse.quote(str(args.get("sid") or ""))
    listing = []
    for i, it in enumerate(items):
        li = xbmcgui.ListItem(label=str(it.get("label") or ("候选 %d" % (i + 1))),
                              path=base + "&n=%d" % i)
        li.setInfo("video", {"title": str(it.get("label") or "")})
        if it.get("thumb"):
            li.setArt({"thumb": it["thumb"], "poster": it["thumb"], "icon": it["thumb"]})
        li.setProperty("IsPlayable", "false")
        listing.append((base + "&n=%d" % i, li, False))
    for url, li, _folder in listing:
        xbmcplugin.addDirectoryItem(handle, url, li, False)
    xbmcplugin.setContent(handle, "movies")
    xbmcplugin.endOfDirectory(handle, True)


def _voice_pick(handle, args):
    """在电视上按遥控器选了一个候选：播它，然后回到播放画面。"""
    import xiaoi
    obj = _cand_load(args.get("sid"))
    items = obj.get("items") or []
    try:
        it = items[int(args.get("n"))]
    except (IndexError, TypeError, ValueError):
        xbmcplugin.endOfDirectory(handle, False)
        return
    if it.get("kind") == "episode":
        show = {"id": it.get("tvshowid"), "title": it.get("showtitle")}
        res = xiaoi._play_show(show, True)
        xbmc.log("[%s] 电视端选了 %s：%s" % (LOG, it.get("label"), res.get("say") or res.get("message")),
                 xbmc.LOGINFO)
    else:
        ok, why, label = xiaoi._lib_play(it, True, rpc=_rpc)
        xbmc.log("[%s] 电视端选了 %s：%s" % (LOG, it.get("label"), "" if ok else why),
                 xbmc.LOGINFO)
    xbmcplugin.endOfDirectory(handle, False)
    # 回到播放画面：先收掉弹窗，再退一层（这个列表窗口是带 return 打开的）
    try:
        xbmc.executebuiltin("Dialog.Close(all,true)")
        xbmc.executebuiltin("Action(back)")
    except Exception:                              # noqa: BLE001
        pass


def _title_of(name):
    """文件名 → 屏幕标题（去扩展名、去目录）。"""
    base = str(name or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    dot = base.rfind(".")
    if dot > 0:
        base = base[:dot]
    return base.strip() or "115 播放"


def _is_audio(name):
    return os.path.splitext(str(name or ""))[1].lower() in AUDIO_EXT


def _marker_menu(handle):
    """4.41：播放中遥控器长按菜单键 / 黄色键 → 片头片尾设置面板。"""
    try:
        import xbmcaddon
        try:
            port = int(xbmcaddon.Addon().getSetting("port") or 8099)
        except (TypeError, ValueError, RuntimeError):
            port = 8099
        import markerosd
        markerosd.show_marker_menu(port, _HERE)
    except Exception as exc:                       # noqa: BLE001
        xbmc.log("[%s] 片头片尾设置面板打开失败：%r" % (LOG, exc), xbmc.LOGERROR)
        try:
            xbmcgui.Dialog().notification("播放信息监控", "片头片尾设置打开失败",
                                          xbmcgui.NOTIFICATION_ERROR, 4000)
        except Exception:                          # noqa: BLE001
            pass
    try:
        xbmcplugin.endOfDirectory(handle, False)
    except Exception:                              # noqa: BLE001
        pass


def main():
    handle = int(sys.argv[1]) if len(sys.argv) > 1 and \
        str(sys.argv[1]).lstrip("-").isdigit() else -1
    args = _params()
    act = str(args.get("action") or "")
    if act == "marker_menu":
        _marker_menu(handle)
        return
    if act == "builtin":
        _voice_builtin(str(args.get("cmd") or ""))
        return
    if act == "candidates":
        _voice_candidates(handle, args)
        return
    if act == "pick":
        _voice_pick(handle, args)
        return
    fid = str(args.get("file_id") or args.get("fid") or "").strip()
    name = str(args.get("name") or "").strip()
    local = str(args.get("path") or "").strip()
    if not fid and not local:
        xbmc.log("[%s] 115 播放路由缺少 file_id" % LOG, xbmc.LOGERROR)
        xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem())
        return

    if local and os.path.isfile(local):
        # 115 由 CloudDrive 挂成本地目录：直接播本地文件，不碰 115 的下载 CDN
        # （那条 CDN 对扫码凭证一律 403，音频在 web 端一直播不出来就是它）。
        real = _title_of(name or local)
        kind = "music" if _is_audio(name or local) else "video"
        li = xbmcgui.ListItem(label=real)
        li.setPath(local)
        li.setInfo(kind, {"title": real})
        li.setProperty("IsPlayable", "true")
        try:
            li.setContentLookup(False)
        except AttributeError:
            pass
        xbmc.log("[%s] 115 播放（本地挂载）：%s → %s" % (LOG, real, local), xbmc.LOGINFO)
        xbmcplugin.setResolvedUrl(handle, True, li)
        return
    if local:
        # 挂载路径不可用（没挂载/文件被移走）：退回直链，行为与 3.35 一致
        xbmc.log("[%s] 115 挂载路径不可用，改用直链：%s" % (LOG, local), xbmc.LOGWARNING)
    if not fid:
        xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem())
        return

    try:
        info = pan115.play_url(fid, name)
    except pan115.PanError as exc:
        xbmc.log("[%s] 115 播放路由取直链失败：%s" % (LOG, exc), xbmc.LOGERROR)
        xbmcgui.Dialog().notification("115 网盘", str(exc)[:120], xbmcgui.NOTIFICATION_ERROR, 8000)
        xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem())
        return
    except Exception as exc:                       # 兜住网络/解析异常，别让 Kodi 静默失败
        xbmc.log("[%s] 115 播放路由异常：%r" % (LOG, exc), xbmc.LOGERROR)
        xbmcgui.Dialog().notification("115 网盘", "取播放地址失败", xbmcgui.NOTIFICATION_ERROR, 6000)
        xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem())
        return

    url = str(info.get("url") or "").strip()
    if not url:
        xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem())
        return

    real = _title_of(info.get("name") or name)
    kind = "music" if _is_audio(info.get("name") or name) else "video"
    li = xbmcgui.ListItem(label=real)
    li.setPath(url)
    li.setInfo(kind, {"title": real})
    li.setProperty("IsPlayable", "true")
    try:
        li.setContentLookup(False)                 # 别让 Kodi 再拿 URL 去探测/改标题
    except AttributeError:
        pass
    xbmc.log("[%s] 115 播放：%s → %s" % (LOG, real, info.get("kind") or "?"), xbmc.LOGINFO)
    xbmcplugin.setResolvedUrl(handle, True, li)


if __name__ == "__main__":
    main()
