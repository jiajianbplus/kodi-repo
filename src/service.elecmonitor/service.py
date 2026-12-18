# -*- coding: utf-8 -*-
"""播放信息监控插件 —— Kodi 服务型插件入口。

职责很单一：把 collector.py 拉起来，Kodi 退出时一起收掉。这样整套监控跟着
Kodi 的生命周期走，不需要动系统分区、不需要 systemd。

两种托管方式（自动选择）：
  * LibreELEC / CoreELEC —— 有系统 Python，spawn 独立子进程（与 systemd 部署一致）
  * Windows —— 没有可 spawn 的 python.exe（Kodi 内嵌解释器），改为在插件自己的
    解释器里 import collector 并起后台线程，退出时 shutdown

3.38 起还多一个只听 127.0.0.1 的「语控命令桥」（BUILTIN_PORT，见下文）：
语控的 Kodi 内置命令由这里在 Kodi 自己的解释器里执行，不经过插件窗口。
4.5 起这条桥上又加了 JSON-RPC 与图片两条通道：采集进程借它在 Kodi 进程里
executeJSONRPC / xbmcvfs 取播放状态和海报，不再要求用户开启 Kodi 的网页服务（8080）。

安装方式：Kodi → 设置 → 插件 → 从 zip 安装 → 选择本插件 zip。
运行日志：<Kodi 临时目录>/elecmonitor.log
"""
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

ADDON = xbmcaddon.Addon()
ADDON_ID = ADDON.getAddonInfo("id")
ADDON_PATH = xbmcvfs.translatePath(ADDON.getAddonInfo("path"))
LOG_PATH = os.path.join(xbmcvfs.translatePath("special://temp"), "elecmonitor.log")

# 保证同目录下的 collector / lhmprompt 能被 import（进程内模式必需）
if ADDON_PATH and ADDON_PATH not in sys.path:
    sys.path.insert(0, ADDON_PATH)

IS_WIN = (os.name == "nt")
RESTART_DELAY = 3.0
MAX_RESTARTS = 5

# LibreHardwareMonitor 提示的状态文件目录（持久化，跨重启/覆盖升级保留）
LHM_DATA = "special://profile/addon_data/%s" % ADDON_ID


def log(msg, level=xbmc.LOGINFO):
    xbmc.log("[%s] %s" % (ADDON_ID, msg), level)


def port_in_use(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(1.0)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    except OSError:
        return False
    finally:
        s.close()


def python_bin():
    """优先用系统 Python（和 systemd 部署完全一致），退回 Kodi 自带的解释器。"""
    for p in ("/usr/bin/python3", "/usr/local/bin/python3",
              "/usr/bin/python3.12", "/usr/bin/python3.11", "/usr/bin/python3.10",
              "/storage/.kodi/addons/../python3"):
        if os.path.exists(p):
            return p
    return sys.executable


def spawn(port):
    script = os.path.join(ADDON_PATH, "collector.py")
    if not os.path.isfile(script):
        log("找不到 collector.py: %s" % script, xbmc.LOGERROR)
        return None
    try:
        out = open(LOG_PATH, "ab", 0)      # 无缓冲追加，子进程继承该 fd
    except OSError:
        out = subprocess.DEVNULL
    try:
        log("启动监控服务 port=%d python=%s" % (port, python_bin()))
        return subprocess.Popen(
            [python_bin(), script, "-p", str(port)],
            stdout=out, stderr=out, cwd=ADDON_PATH, close_fds=True,
        )
    except Exception as exc:
        log("启动失败: %r" % (exc,), xbmc.LOGERROR)
        return None
    finally:
        try:
            if out is not subprocess.DEVNULL:
                out.close()
        except OSError:
            pass


def stop(proc):
    if proc is None or proc.poll() is not None:
        return
    log("Kodi 正在退出，停止监控服务")
    try:
        proc.terminate()
        for _ in range(20):
            if proc.poll() is not None:
                return
            time.sleep(0.25)
        proc.kill()
    except Exception as exc:
        log("停止子进程出错: %r" % (exc,), xbmc.LOGWARNING)


PPI_INTERVAL = 0.5          # 与 PPI 面板同节拍：数据 0.5s 一采


def ppi_push(port, body):
    """把一帧 PPI 数据推给本机 collector（/api/ppi）。失败静默，下轮再试。"""
    try:
        req = urllib.request.Request(
            "http://127.0.0.1:%d/api/ppi" % port, data=body, method="POST",
            headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=2).read()
    except Exception:
        pass


def ppi_loop(port, monitor):
    """常驻线程：每 0.5s 采一次播放信息。

    必须在 Kodi 进程内跑 —— Player.Process(...) 这类信息标签只有 Kodi 自己有，
    systemd 那份 collector 读不到。
    """
    try:
        import ppiinfo
    except Exception as exc:                            # noqa: BLE001
        log("PPI 采集模块不可用，播放信息浮层将无数据: %r" % (exc,),
            xbmc.LOGWARNING)
        return
    log("PPI 采集已启动（%.1fs，推送至 127.0.0.1:%d）" % (PPI_INTERVAL, port))
    while not monitor.abortRequested():
        try:
            snap = ppiinfo.snapshot()
            ppi_push(port, json.dumps(snap, ensure_ascii=False).encode("utf-8"))
        except Exception as exc:                        # noqa: BLE001
            log("PPI 采样出错: %r" % (exc,), xbmc.LOGWARNING)
        if monitor.waitForAbort(PPI_INTERVAL):
            break


def start_ppi(port, monitor):
    t = threading.Thread(target=ppi_loop, args=(port, monitor),
                         name="elecmonitor-ppi")
    t.daemon = True
    t.start()
    return t


MARKER_KEYMAP_NAME = "99-elecmonitor-marker.xml"


def marker_keymap_xml():
    """4.41：播放中呼出片头片尾设置面板的键位（长按菜单键 / 黄色键）。"""
    act = "RunPlugin(plugin://service.elecmonitor/?action=marker_menu)"
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<keymap>\n'
        '  <!-- 4.41 播放信息监控：长按菜单键或按黄色键呼出「片头片尾设置」 -->\n'
        '  <FullscreenVideo>\n'
        '    <remote>\n'
        '      <menu mod="longpress">%s</menu>\n'
        '      <contentsmenu mod="longpress">%s</contentsmenu>\n'
        '      <rootmenu mod="longpress">%s</rootmenu>\n'
        '      <yellow>%s</yellow>\n'
        '    </remote>\n'
        '    <keyboard>\n'
        '      <menu mod="longpress">%s</menu>\n'
        '      <m mod="longpress">%s</m>\n'
        '    </keyboard>\n'
        '  </FullscreenVideo>\n'
        '</keymap>\n' % (act, act, act, act, act, act)
    )


def ensure_marker_keymap():
    """把呼出设置面板的键位写进 userdata/keymaps；内容没变就不动，失败只告警。"""
    try:
        base = xbmcvfs.translatePath("special://profile/keymaps")
        if not os.path.isdir(base):
            os.makedirs(base)
        path = os.path.join(base, MARKER_KEYMAP_NAME)
        want = marker_keymap_xml()
        old = ""
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    old = f.read()
            except OSError:
                old = ""
        if old == want:
            return True
        with open(path, "w", encoding="utf-8") as f:
            f.write(want)
        log("已写入片头片尾设置键位: %s（Kodi 重启后生效）" % path)
        return True
    except Exception as exc:                            # noqa: BLE001
        log("写入片头片尾设置键位失败: %r" % (exc,), xbmc.LOGWARNING)
        return False


def start_marker_tv(port, monitor):
    """4.41：电视端片头/片尾标记提示线程（markerosd 负责弹 Kodi 对话框）。"""
    try:
        import markerosd
    except Exception as exc:                            # noqa: BLE001
        log("电视端片头/片尾提示模块不可用: %r" % (exc,), xbmc.LOGWARNING)
        return None
    t = threading.Thread(target=markerosd.marker_tv_loop,
                         args=(port, monitor, ADDON_PATH),
                         name="elecmonitor-marker-tv")
    t.daemon = True
    t.start()
    return t


# --------------------------------------------------------------------------
# 4.25：起播瞬间设默认轨（真正无感）
#
# Kodi 的 9090 TCP JSON-RPC 不向普通客户端推 Player.OnAVStart（CoreELEC 盒子实测），
# 所以 collector 里的 9090 事件桥在这台盒子收不到信号，只能退回 1s 轮询 ——
# 用户能听出「起播约 1 秒后音轨/字幕跳一下」。
#
# 正解：本模块跑在 Kodi 进程内，用 xbmc.Player 的 onAVStarted 回调（Kodi 19+，
# 21 已确认支持）在「出画面那一瞬间」拿到事件，立刻 POST 给 collector 的
# /api/avstart，复用 collector 现有的 _on_avstart → _start_deftrack 选轨规则
# （语言/粤语排除/国配简体/sig 去重全在那边，零重复）。随插件 zip 分发，
# 所有安装用户到手即用，不依赖 9090、不依赖网页服务、不动 Kodi 配置。
#
# 只在视频起播时触发；音乐/图片由 collector 侧再次判定忽略。collector 尚未
# 就绪（刚重启）时短重试几次，避免丢失这一次起播事件。
# --------------------------------------------------------------------------
AVSTART_RETRY = 6              # collector 未就绪时最多重试次数
AVSTART_RETRY_GAP = 0.15       # 重试间隔（秒）—— 总共 ~0.9s，覆盖刚重启窗口


def _active_video_playerid():
    """用 Kodi 自己的 JSON-RPC 拿当前 video playerid（不经过网页服务）。"""
    try:
        raw = xbmc.executeJSONRPC(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "Player.GetActivePlayers",
        }))
        players = (json.loads(raw or "{}").get("result") or [])
        for p in players:
            if p.get("type") == "video":
                return p.get("playerid")
    except Exception:                                       # noqa: BLE001
        pass
    return None


def avstart_push(port, playerid):
    """把起播事件推给本机 collector（/api/avstart）。失败静默、短重试。"""
    payload = json.dumps({"playerid": playerid}).encode("utf-8")
    url = "http://127.0.0.1:%d/api/avstart" % port
    for attempt in range(AVSTART_RETRY):
        try:
            req = urllib.request.Request(
                url, data=payload, method="POST",
                headers={"Content-Type": "application/json"})
            resp = urllib.request.urlopen(req, timeout=2)
            body = resp.read()
            if b'"ok":true' in body or b'"ok": true' in body:
                log("起播事件已推送（onAVStart → /api/avstart，playerid=%s）" % playerid)
                return True
        except Exception:                                   # noqa: BLE001
            pass
        if attempt + 1 < AVSTART_RETRY:
            time.sleep(AVSTART_RETRY_GAP)
    log("起播事件推送失败（collector 未就绪？playerid=%s）" % playerid,
        xbmc.LOGWARNING)
    return False


def start_avstart_bridge(port):
    """注册 xbmc.Player 回调，返回 player 对象（需持有引用，否则 Python 侧会被回收）。

    Kodi 19+ 回调名 onAVStarted（音视频真正开始输出）；老版本 Kodi 18 用
    onPlayBackStarted，这里两个都实现，Kodi 只调用它认识的那个，天然兼容。
    """
    class AVStartPlayer(xbmc.Player):
        def onAVStarted(self):                  # Kodi 19+（含 21）
            self._em_fire()

        def onPlayBackStarted(self):            # Kodi 18 兜底
            self._em_fire()

        def _em_fire(self):
            try:
                pid = _active_video_playerid()
                if pid is None:
                    return                      # 音乐/图片/无视频 → 不碰
                avstart_push(port, pid)
            except Exception as exc:            # noqa: BLE001
                log("onAVStart 回调异常: %r" % (exc,), xbmc.LOGWARNING)

    try:
        player = AVStartPlayer()
        log("起播事件桥已注册（onAVStart → 127.0.0.1:%d/api/avstart）" % port)
        return player
    except Exception as exc:                    # noqa: BLE001
        log("起播事件桥注册失败: %r（退回轮询）" % (exc,), xbmc.LOGWARNING)
        return None


# --------------------------------------------------------------------------
# 3.38：语控「Kodi 内置命令」桥（只听 127.0.0.1）
#
# 语控的预设 / 自定义命令（PlayerControl(tempoup)、SetVolume(40)…）最终都要
# xbmc.executebuiltin —— 只有 Kodi 自己的解释器里有 xbmc，而采集进程（collector）
# 是 Kodi 外面的独立 Python，JSON-RPC 又没有 ExecuteBuiltIn。
#
# 不能借 Addons.ExecuteAddon 唤起本插件的 plugin 入口来执行：那样 Kodi 会把
# 当前窗口切到「视频」窗口（CoreELEC 盒子实测：全屏看片时说一句「加速」，画面就退出全屏了；
# 日志 GetDirectory plugin://service.elecmonitor/?action=builtin…）。
# 所以在这里开一个只听本机回环地址的小端口：收到 {"cmd": …} 就在本解释器里执行，
# 任何窗口都不动。xiaoi._run_builtin 先连它，连不上才退回 Addons.ExecuteAddon。
# --------------------------------------------------------------------------
BUILTIN_PORT = 8097            # 被占就依次试后面 9 个，xiaoi 那边按同样顺序探
BUILTIN_TRIES = 10
BUILTIN_MAX = 240              # 命令长度上限（与 xiaoi._sanitize_keymaps 的 120 字留余量）
# 4.5：桥上另开两条只读/直通通道（用户 2026-12-08 要求移植 LE.Monitor 1.1.5 的连接方式：
# 那个插件跑在 Kodi 进程里，用 xbmc.executeJSONRPC / xbmcvfs 直接连 Kodi，所以不需要
# 网页服务 8080）。采集进程先走这两条，8080 只当退路。
BRIDGE_RPC_MAX = 1 << 20       # JSON-RPC 请求体上限（查大媒体库的请求也就几十 KB）
BRIDGE_IMAGE_MAX = 32 << 20    # 单张海报 / 剧照上限（xbmcvfs 一次读出）


# ARM(CoreELEC/Amlogic) 切集时先盖住皮肤主界面：停播等显示模式回界面期间显示
# 全屏纯黑窗口，新视频开始播放后由 collector 调 /cover 关闭。
_SWITCH_COVER = {"lock": threading.Lock(), "dlg": None, "ready": None, "want": False}


def _switch_cover_run(ev):
    dlg = None
    try:
        dlg = xbmcgui.WindowXMLDialog("switch_cover.xml", ADDON_PATH,
                                      "Default", "1080i")
        with _SWITCH_COVER["lock"]:
            if not _SWITCH_COVER.get("want"):
                return
            _SWITCH_COVER["dlg"] = dlg
        ev.set()
        dlg.doModal()
    except Exception as exc:                      # noqa: BLE001
        log("切集黑屏遮罩运行异常: %r" % (exc,), xbmc.LOGWARNING)
    finally:
        ev.set()
        with _SWITCH_COVER["lock"]:
            if _SWITCH_COVER.get("dlg") is dlg:
                _SWITCH_COVER["dlg"] = None


def switch_cover_show():
    """显示全屏纯黑遮罩（避免停播等待显示模式时露出皮肤主界面）。"""
    with _SWITCH_COVER["lock"]:
        if _SWITCH_COVER.get("dlg") is not None:
            return {"ok": True, "already": True}
        _SWITCH_COVER["want"] = True
        ev = threading.Event()
        _SWITCH_COVER["ready"] = ev
    threading.Thread(target=_switch_cover_run, args=(ev,),
                     daemon=True, name="switch-cover").start()
    ev.wait(0.8)
    return {"ok": True}


def switch_cover_hide():
    """关闭全屏纯黑遮罩。"""
    with _SWITCH_COVER["lock"]:
        _SWITCH_COVER["want"] = False
        dlg = _SWITCH_COVER.get("dlg")
    if dlg is not None:
        try:
            dlg.close()
        except Exception as exc:                  # noqa: BLE001
            log("切集黑屏遮罩关闭异常: %r" % (exc,), xbmc.LOGWARNING)
    return {"ok": True}


def switch_cover_reveal():
    """关闭黑屏遮罩并把底层窗口切到全屏视频，避免停在皮肤主界面后台播放。"""
    with _SWITCH_COVER["lock"]:
        _SWITCH_COVER["want"] = False
        dlg = _SWITCH_COVER.get("dlg")
    if dlg is not None:
        try:
            dlg.close()
        except Exception as exc:                  # noqa: BLE001
            log("切集黑屏遮罩关闭异常: %r" % (exc,), xbmc.LOGWARNING)
    ok = False
    deadline = time.time() + 2.5
    while time.time() < deadline:
        try:
            if xbmc.getCondVisibility("Window.IsActive(fullscreenvideo)"):
                ok = True
                break
            xbmc.executebuiltin("ActivateWindow(fullscreenvideo)")
        except Exception:                         # noqa: BLE001
            pass
        time.sleep(0.06)
    return {"ok": ok}


def _builtin_reply(handler, code, obj):
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    try:
        handler.wfile.write(body)
    except OSError:
        pass


def _image_type(data):
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "application/octet-stream"


def make_builtin_server(port):
    """在 127.0.0.1:port 上起命令桥；端口被占抛 OSError，由调用方换下一个。

    4.5 起桥上共三条通道（都只听本机回环地址）：
      GET  /builtin/ping  探活（xiaoi / collector 按端口段找桥用）
      POST /builtin       {"cmd": …} → xbmc.executebuiltin（3.38，语控用）
      POST /jsonrpc       请求体原样交给 xbmc.executeJSONRPC，返回的 JSON 原样回去
      GET  /image?src=…   urlencoded 的 image:// 地址 → xbmcvfs 读出图片字节
    后两条与 Kodi 网页服务（8080）的 /jsonrpc、/image/ 同一套方法、同一套返回格式，
    只是不经过网页服务。"""

    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):              # 不往 Kodi 日志里刷访问记录
            pass

        def _body(self, limit):
            """读请求体；长度头不合法 / 超过上限返回 None。"""
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return None
            if n <= 0 or n > limit:
                return None
            try:
                return self.rfile.read(n)
            except OSError:
                return None

        def do_GET(self):
            if self.path == "/builtin/ping":
                _builtin_reply(self, 200, {"ok": True, "app": "elecmonitor-builtin"})
            elif self.path.startswith("/image?"):
                self._image()
            else:
                _builtin_reply(self, 404, {"ok": False, "error": "not found"})

        def do_POST(self):
            if self.path == "/jsonrpc":
                self._jsonrpc()
                return
            if self.path == "/cover":
                raw = self._body(4096)
                try:
                    show = bool(json.loads((raw or b"{}").decode(
                        "utf-8", "replace")).get("show"))
                except (ValueError, AttributeError):
                    _builtin_reply(self, 400, {"ok": False, "error": "bad json"})
                    return
                res = switch_cover_show() if show else switch_cover_hide()
                _builtin_reply(self, 200, res)
                return
            if self.path == "/reveal_fullscreen":
                self._body(4096)
                _builtin_reply(self, 200, switch_cover_reveal())
                return
            if self.path != "/builtin":
                _builtin_reply(self, 404, {"ok": False, "error": "not found"})
                return
            raw = self._body(4096)
            if raw is None:
                _builtin_reply(self, 400, {"ok": False, "error": "bad length"})
                return
            try:
                cmd = json.loads(raw.decode("utf-8", "replace")).get("cmd")
            except (ValueError, AttributeError):
                cmd = None
            if not isinstance(cmd, str) or not cmd.strip() or len(cmd) > BUILTIN_MAX:
                _builtin_reply(self, 400, {"ok": False, "error": "bad cmd"})
                return
            try:
                ret = xbmc.executebuiltin(cmd)
                log("语控命令（桥）：%s → %r" % (cmd, ret))
                _builtin_reply(self, 200, {"ok": True, "ret": repr(ret)})
            except Exception as exc:                                   # noqa: BLE001
                log("语控命令执行失败：%s（%r）" % (cmd, exc), xbmc.LOGERROR)
                _builtin_reply(self, 500, {"ok": False, "error": str(exc)[:120]})

        def _jsonrpc(self):
            """Kodi JSON-RPC 直通：在 Kodi 自己的解释器里执行，不经过网页服务。"""
            raw = self._body(BRIDGE_RPC_MAX)
            if raw is None:
                _builtin_reply(self, 400, {"ok": False, "error": "bad length"})
                return
            try:
                ret = xbmc.executeJSONRPC(raw.decode("utf-8", "replace"))
            except Exception as exc:                                   # noqa: BLE001
                log("JSON-RPC（桥）执行出错: %r" % (exc,), xbmc.LOGERROR)
                _builtin_reply(self, 500, {"jsonrpc": "2.0", "id": None,
                                           "error": {"code": -32603,
                                                     "message": str(exc)[:150]}})
                return
            body = (ret or "").encode("utf-8") if isinstance(ret, str) else b""
            if not body:
                body = json.dumps({"jsonrpc": "2.0", "id": None,
                                   "error": {"code": -32603,
                                             "message": "executeJSONRPC returned nothing"}
                                   }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass

        def _image(self):
            """海报 / 剧照直读（移植 1.1.5 的 load_poster）：与网页服务 /image/ 走的是
            同一套贴图缓存。读不到 / 超过上限一律 404，由采集进程换退路。"""
            import urllib.parse
            src = (urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                   .get("src", [""])[0])
            data = b""
            if src:
                try:
                    f = xbmcvfs.File(src)
                    try:
                        chunk = f.readBytes(BRIDGE_IMAGE_MAX + 1)
                        data = bytes(chunk) if chunk else b""
                    finally:
                        f.close()
                except (OSError, RuntimeError, ValueError, TypeError):
                    data = b""
            if not data or len(data) > BRIDGE_IMAGE_MAX:
                _builtin_reply(self, 404, {"ok": False, "error": "not found"})
                return
            self.send_response(200)
            self.send_header("Content-Type", _image_type(data))
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "private, max-age=3600")
            self.end_headers()
            try:
                self.wfile.write(data)
            except OSError:
                pass

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def start_builtin_bridge():
    """起命令桥线程，返回 (server, port)；全都被占返回 (None, 0)。"""
    for port in range(BUILTIN_PORT, BUILTIN_PORT + BUILTIN_TRIES):
        try:
            srv = make_builtin_server(port)
        except OSError as exc:
            if getattr(exc, "errno", None) not in (48, 98, 10048):    # EADDRINUSE
                log("语控命令桥启动失败: %r" % (exc,), xbmc.LOGWARNING)
                return None, 0
            continue
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.5},
                             name="elecmonitor-builtin")
        t.daemon = True
        t.start()
        log("语控命令桥已启动（127.0.0.1:%d）" % port)
        return srv, port
    log("语控命令桥：端口 %d–%d 全被占用，语控命令将退回插件窗口方式"
        % (BUILTIN_PORT, BUILTIN_PORT + BUILTIN_TRIES - 1), xbmc.LOGWARNING)
    return None, 0


def stop_builtin_bridge(srv):
    if srv is None:
        return
    try:
        srv.shutdown()
        srv.server_close()
    except Exception:                                               # noqa: BLE001
        pass


def run():
    try:
        port = int(ADDON.getSetting("port") or 8099)
    except (TypeError, ValueError):
        port = 8099
    bridge, _ = start_builtin_bridge()
    try:
        _run(port)
    finally:
        stop_builtin_bridge(bridge)


def _run(port):

    # 安装/首次启动时探测一次本机属于哪套实现（arm / x86），写进 addon 的
    # userdata（platform.json）。之后 PPI 取值按它派发，两套实现互不共用。
    try:
        import platform_profile
        platform_profile.ensure(log)
    except Exception as exc:                            # noqa: BLE001
        log("平台探测失败（PPI 侧会再探一次）: %r" % (exc,), xbmc.LOGWARNING)

    monitor = xbmc.Monitor()
    start_ppi(port, monitor)
    # 4.25：持有 player 对象引用到退出，xbmc.Player 回调才会一直有效。
    av_player = start_avstart_bridge(port)      # noqa: F841
    # 4.41：注册播放中呼出「片头片尾设置」的遥控器键位（长按菜单键 / 黄色键）
    ensure_marker_keymap()
    # 4.41：电视画面内的片头 / 片尾标记提示（轮询 collector 的 /api/marker）
    start_marker_tv(port, monitor)

    # 端口已被占用：多半是 systemd 那份在跑（或上一次没退干净）。
    # 这里只告警并待着，绝不抢端口，避免两个实例互踢。
    if port_in_use(port):
        log("端口 %d 已被占用，本插件不重复启动（可能由 systemd 托管）" % port,
            xbmc.LOGWARNING)
        while not monitor.abortRequested():
            if monitor.waitForAbort(10):
                break
        return

    if IS_WIN:
        run_inprocess(port, monitor)
        return

    proc = spawn(port)
    if proc is None:
        log("未能启动监控服务，插件退出", xbmc.LOGERROR)
        return

    fails = 0
    started = time.time()
    while not monitor.abortRequested():
        if proc.poll() is not None:
            fails += 1
            log("监控进程退出 code=%s（第 %d 次）" % (proc.returncode, fails),
                xbmc.LOGWARNING)
            if fails > MAX_RESTARTS:
                log("连续退出次数过多，停止重启", xbmc.LOGERROR)
                return
            time.sleep(RESTART_DELAY)
            proc = spawn(port)
            if proc is None:
                return
            started = time.time()
        elif time.time() - started > 120:
            # 稳定跑满两分钟就说明上次退出是偶发：清零计数，别让几天里零星
            # 几次退出累加到 MAX_RESTARTS 之后永久不再重启（CoreELEC 盒子 上踩过）。
            fails = 0
            started = time.time()
        if monitor.waitForAbort(5):
            break

    stop(proc)


# --------------------------------------------------------------------------
# Windows 首次运行提示：建议安装 LibreHardwareMonitor
#
# 为什么只在 Windows 提示：盒子（LibreELEC / CoreELEC）有 hwmon / thermal_zone，
# 本来就能读真温度，不需要装任何东西。Windows 用户态读不到 CPU 温度，唯一
# 不装驱动的办法是复用一台已在跑的监控程序，所以值得说一次。
#
# 判定与「只提示一次」的持久化都在 lhmprompt.py（不依赖 Kodi，可单测），
# 这里只做三件事：取探针、用 Kodi 对话框弹、把用户选择记回状态文件。
# --------------------------------------------------------------------------
def lhm_prompt_begin():
    """返回待推进的 Watcher；非 Windows、已下过结论、模块不可用都返回 None。"""
    try:
        import lhmprompt
    except Exception as exc:                        # noqa: BLE001
        if IS_WIN:
            log("LHM 提示模块不可用: %r" % (exc,), xbmc.LOGWARNING)
        return None
    if not lhmprompt.applies_to(IS_WIN):
        return None            # 非 Windows 环境：整块逻辑不触发
    try:
        data_dir = xbmcvfs.translatePath(LHM_DATA)
    except Exception:                               # noqa: BLE001
        return None
    state = lhmprompt.read_state(data_dir)
    if lhmprompt.decided(state):
        log("LHM 提示：此前已处理（%s），不再提示"
            % (state.get("reason") or "已提示过"))
        return None
    log("LHM 提示：开始观察本机是否缺 CPU 温度源（状态目录 %s）" % data_dir)
    return lhmprompt.Watcher(data_dir, state)


def lhm_prompt_tick(w, mod):
    """每次看门狗周期推进一次；返回 None 表示这件事到此结束。"""
    try:
        probe = mod.sensor_probe()
    except Exception as exc:                        # noqa: BLE001
        log("LHM 提示探针出错: %r" % (exc,), xbmc.LOGWARNING)
        probe = {}
    try:
        verdict = w.feed(probe)
    except Exception as exc:                        # noqa: BLE001
        log("LHM 提示判定出错，放弃本次提示: %r" % (exc,), xbmc.LOGWARNING)
        return None
    if verdict is None:
        return w                                    # 继续观察
    if verdict == "prompt":
        lhm_show_dialog(w)
        if not w.saved:
            log("提示状态写入失败：下次启动可能再提示一次", xbmc.LOGWARNING)
    elif verdict == "skip":
        log("LHM 提示跳过：本机已有温度源（%s）" % (w.state.get("reason") or "?"))
    return None


def lhm_show_dialog(w):
    """弹一次说明框。

    两种场景文案不同：没装 → 给下载页；装了但 Web 服务没开 → 只讲怎么勾选，
    绝不再让用户去下载（他已经装好了）。
    """
    try:
        import lhmprompt
    except Exception:                               # noqa: BLE001
        return
    scene = lhmprompt.scene_of(getattr(w, "probe", None))
    heading, message = lhmprompt.dialog_text(scene)
    if scene == lhmprompt.SCENE_WEB_OFF:
        # 已经装了：没有可下载的东西，「前往下载 / 以后再说」两个按钮都失去意义。
        # 用一个「知道了」的单按钮框，把注意力留给正文里的四步操作。
        try:
            xbmcgui.Dialog().ok(heading, message)
        except Exception as exc:                    # noqa: BLE001
            log("LHM 提示框弹出失败: %r" % (exc,), xbmc.LOGWARNING)
            w.record_answer("error")
            return
        w.record_answer("ok")
        log("LHM 提示已弹出：场景=%s（已安装待开启），用户已确认" % scene)
        return
    try:
        yes = xbmcgui.Dialog().yesno(heading, message,
                                     nolabel="以后再说", yeslabel="前往下载")
    except Exception as exc:                        # noqa: BLE001
        # 弹不出来也记「已提示」，否则它会每分钟重试到天荒地老
        log("LHM 提示框弹出失败: %r" % (exc,), xbmc.LOGWARNING)
        w.record_answer("error")
        return
    opened = False
    if yes:
        opened = lhmprompt.open_download()
        if not opened:
            try:
                xbmcgui.Dialog().notification(
                    heading, "浏览器没能打开，请手动访问 " + lhmprompt.LHM_URL,
                    xbmcgui.NOTIFICATION_INFO, 12000)
            except Exception:                       # noqa: BLE001
                pass
    w.record_answer("yes" if yes else "no", opened)
    log("LHM 提示已弹出：场景=%s，用户选择=%s，打开下载页=%s"
        % (scene, "前往下载" if yes else "以后再说", opened))


def run_inprocess(port, monitor):
    """Windows：把采集与 HTTP 服务跑在插件自己的解释器里。

    Kodi for Windows 没有独立的 python.exe，spawn 子进程只会把 kodi.exe 再拉一次，
    所以这里直接 import collector，用后台线程提供服务，Kodi 退出时 shutdown。
    """
    try:
        sys.path.insert(0, ADDON_PATH)
        import collector
    except Exception as exc:                    # noqa: BLE001
        log("导入 collector 失败: %r" % (exc,), xbmc.LOGERROR)
        return
    try:
        log("启动监控服务（进程内） port=%d" % port)
        collector.start_background(port, "0.0.0.0")
    except Exception as exc:                    # noqa: BLE001
        log("启动失败: %r" % (exc,), xbmc.LOGERROR)
        return
    av_player = start_avstart_bridge(port)      # noqa: F841  持有引用
    try:
        # 一次性提示（仅 Windows）：观察本机是否缺 CPU 温度源，缺则建议装 LHM。
        # 放在 collector 起来之后，探针才有数据可读。
        lhm = lhm_prompt_begin()
        # 看门狗：内嵌解释器里若 HTTP 线程意外退出（宿主环境差异、端口被抢等），
        # 自动重建一次，避免「Kodi 开着但页面连不上」。
        while not monitor.abortRequested():
            if monitor.waitForAbort(10):
                break
            if lhm is not None:
                lhm = lhm_prompt_tick(lhm, collector)
            if not collector.http_alive():
                log("监控服务不在运行（%r），尝试重启" % (collector.http_last_error(),),
                    xbmc.LOGWARNING)
                try:
                    collector.start_background(port, "0.0.0.0")
                    log("重启结果 alive=%s" % collector.http_alive())
                except Exception as exc:        # noqa: BLE001
                    log("重启失败: %r" % (exc,), xbmc.LOGERROR)
    finally:
        log("Kodi 正在退出，停止监控服务")
        try:
            collector.stop_background()
        except Exception as exc:                # noqa: BLE001
            log("停止出错: %r" % (exc,), xbmc.LOGWARNING)


if __name__ == "__main__":
    run()
