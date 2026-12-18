# -*- coding: utf-8 -*-
"""4.35：电视端（Kodi 画面内）片头 / 片尾标记提示框（方案1 极简暗色玻璃）。

4.40：标记大窗 / 片头片尾设置面板打开期间，窗口底部常驻显示当前播放进度条
（已播放 / 总时长 / 剩余时间），左右键快进快退时同步刷新，不随弹窗关闭。

collector 只负责算状态（/api/marker 里的 mk.prompt = intro/credits），网页端
播放卡片有自己的非模态提示条；这里在 Kodi 进程里轮询 /api/marker，在电视画面
上弹出真正的 Kodi 对话框：

  * 片头：直接弹大窗，【确定】按“此刻”的播放位置记下片头结束（后端保存）
  * 片尾：距结束 3 分钟先在右下角弹小窗；用户按【确定】后才弹大窗标记片尾，
    避免片尾位置不固定的剧一上来就挡大窗影响观感
  * 【不再提示】  → 该剧此后片头片尾都不再提示（跨季）
  * 【暂不标记】/返回 → 只关掉这一次（本次播放不再提示）
  * 快进 / 快退 / 暂停 / 步进等按键在 onAction 里直接转发给播放器，
    对话框保持显示、不会打断用户看片和拖动。

只依赖 xbmc / xbmcgui / urllib，不 import collector（它在独立进程里跑）。
"""
import json
import threading
import time
import urllib.request

import xbmc
import xbmcgui

LOG_TAG = "[service.elecmonitor] "
POLL_GAP = 0.4
PROMPT_KINDS = ("intro", "credits")

# 播放控制类 action id：遇到这些键不导航按钮，直接透传给 Kodi 播放器。
# 77/78 = 快进/快退，16/17 = 旧版快进/快退，12 = 暂停/继续，79 = 播放，
# 20/21/22/23/76/97/98 = 快进快退步进；13 = 停止（关掉提示框）。
PLAYER_ACTIONS = {
    # 方向键在弹窗里不再给按钮切焦点：电视遥控器/手机遥控在视频全屏时
    # 本来用左右键快退快进，这里统一直通给播放器，保证弹窗期间左右键照样能拖片。
    # 注意 Kodi 的 PlayerControl(StepForward/StepBack) 实测几乎不动（只有 1 秒左右），
    # 所以左右键改成相对跳转 Seek(30)/Seek(-30)，每次 ±30 秒。
    1: "Seek(-30)", 2: "Seek(30)",
    77: "Forward", 78: "Rewind",
    16: "Forward", 17: "Rewind",
    12: "__pause__", 79: "Play",
    20: "Seek(30)", 21: "Seek(-30)",
    22: "BigStepForward", 23: "BigStepBack",
    76: "Seek(-10)",
    97: "BigStepForward", 98: "BigStepBack",
}
STOP_ACTIONS = (13,)
BACK_ACTIONS = (10, 92, 9)          # PREVIOUS_MENU / NAV_BACK / PARENT_DIR
NEVER_ACTIONS = (0x75, 163)          # CONTEXT_MENU / MENU


def _log(msg, level=xbmc.LOGINFO):
    try:
        xbmc.log(LOG_TAG + msg, level)
    except Exception:                   # noqa: BLE001
        pass


def _api_get(port, path, timeout=1.5):
    try:
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path),
                                     method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
        return json.loads(raw.decode("utf-8", "replace"))
    except Exception:                   # noqa: BLE001
        return None


def _api_post(port, path, obj, timeout=2.5):
    try:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path),
                                     data=data, method="POST",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
        return json.loads(raw.decode("utf-8", "replace"))
    except Exception as exc:            # noqa: BLE001
        return {"ok": False, "error": "请求失败: %r" % (exc,)}


def _season_label(season):
    try:
        return "第%d季" % int(season)
    except (TypeError, ValueError):
        return ""


def _forward_player_action(aid):
    """把播放控制类按键透传给 Kodi 播放器。"""
    cmd = PLAYER_ACTIONS.get(aid)
    try:
        if cmd == "__pause__":
            xbmc.Player().pause()
        elif cmd and cmd.startswith("Seek("):
            xbmc.executebuiltin(cmd)
        elif cmd:
            xbmc.executebuiltin("PlayerControl(%s)" % cmd)
        _log("提示框期间透传按键 aid=%s → %s" % (aid, cmd))
    except Exception as exc:            # noqa: BLE001
        _log("提示框透传按键失败 aid=%s: %r" % (aid, exc), xbmc.LOGWARNING)


def _start_end_watchdog(win, name):
    """播放结束后自动收起提示框，避免人已回到主界面还挡着小窗/大窗。"""
    def _run():
        stopped = 0
        while not getattr(win, "_closed_by_user", False):
            try:
                playing = bool(xbmc.Player().isPlaying())
            except Exception:           # noqa: BLE001
                return
            if playing:
                stopped = 0
            else:
                stopped += 1
                if stopped >= 4:        # 连续约 2 秒没有播放
                    _log("%s：播放已结束，自动关闭提示框" % name)
                    try:
                        xbmc.executebuiltin("Action(Back)")
                    except Exception:   # noqa: BLE001
                        pass
                    return
            time.sleep(0.5)
    th = threading.Thread(target=_run, name="elecmonitor-marker-watch")
    th.daemon = True
    th.start()


def build_texts(mk):
    """按 intro / credits 生成对话框标题、说明和按钮文案（纯函数，便于回归）。"""
    kind = str((mk or {}).get("prompt") or "")
    show = str((mk or {}).get("show") or "当前剧集").strip() or "当前剧集"
    season = _season_label((mk or {}).get("season"))
    prefix = "《%s》%s" % (show, season)
    if kind == "credits":
        return {
            "heading": "%s · 是否标记片尾？" % prefix,
            "hint": "片尾曲开始时按【确定】（自动按距本集结束时间生效）；左右键快退/快进，上下键切换按钮",
            "ok": "确定（标记片尾）",
            "never": "不再提示",
            "later": "暂不标记",
        }
    return {
        "heading": "%s · 是否标记片头？" % prefix,
        "hint": "正片开始时按【确定】；左右键快退/快进，上下键切换按钮",
        "ok": "确定（标记片头）",
        "never": "不再提示",
        "later": "暂不标记",
    }


def build_toast_texts():
    """片尾倒计时小窗文案（纯函数，便于回归）。"""
    return {
        "title": "片尾快到了",
        "sub": "距结束约 3 分钟",
        "tip": "按【确定】打开标记窗",
        "ok": "确定",
    }


class MarkerDialog(xbmcgui.WindowXMLDialog):
    """电视画面上的大提示框（方案1 极简暗色玻璃）。"""

    def __init__(self, *args, **kwargs):
        self._port = kwargs.pop("port", 8099)
        self._mk = kwargs.pop("mk", {}) or {}
        self._kind = str(self._mk.get("prompt") or "intro")
        self._busy = False
        self._closed_by_user = False
        self._progress_stop = threading.Event()
        super(MarkerDialog, self).__init__(*args, **kwargs)

    def onInit(self):
        texts = build_texts(self._mk)
        self._focus = 0
        self._focus_ids = (101, 104, 105)
        try:
            self.getControl(102).setLabel(texts["heading"])
            self.getControl(103).setLabel(texts["hint"])
            self.getControl(101).setLabel(texts["ok"])
            self.getControl(104).setLabel(texts["never"])
            self.getControl(105).setLabel(texts["later"])
            self.setFocusId(101)
        except Exception as exc:            # noqa: BLE001
            _log("片头/片尾提示框初始化控件失败: %r" % (exc,), xbmc.LOGWARNING)
        _log("电视端提示框已显示：kind=%s show=%s season=%s"
             % (self._kind, self._mk.get("show"), self._mk.get("season")))
        # 4.40：弹窗期间常驻显示播放进度条与时间，不随弹窗关闭
        _start_progress_watch(self, 1124, 107, 108)
        _start_end_watchdog(self, "片头/片尾提示框")

    def _send(self, action):
        if self._busy or self._closed_by_user:
            return
        self._busy = True
        body = {"action": action, "kind": self._kind}
        res = _api_post(self._port, "/api/control", body) or {}
        self._busy = False
        if action == "mark" and not res.get("ok"):
            err = str(res.get("error") or "标记失败，请稍后再试")
            _log("电视端片头/片尾标记失败: %s" % err, xbmc.LOGWARNING)
            try:
                xbmc.executebuiltin('Notification("播放信息监控", "%s", 4000)'
                                    % err.replace('"', "'"))
            except Exception:               # noqa: BLE001
                pass
            return                    # 保持弹窗：用户还能继续等正片开始时再按确定
        _log("电视端提示选择：action=%s kind=%s ok=%s"
             % (action, self._kind, res.get("ok")))
        _stop_progress(self)
        self._closed_by_user = True
        self.close()

    def onClick(self, controlId):
        if int(controlId) == 101:
            self._send("mark")
        elif int(controlId) == 104:
            self._send("mark_never")
        elif int(controlId) == 105:
            self._send("mark_dismiss")

    def _forward_player(self, aid):
        _forward_player_action(aid)

    def _move_focus(self, step):
        try:
            self._focus = (self._focus + step) % 3
            self.setFocusId((101, 104, 105)[self._focus])
        except Exception as exc:            # noqa: BLE001
            _log("提示框切换按钮焦点失败: %r" % (exc,), xbmc.LOGWARNING)

    def _choose_current(self):
        if getattr(self, "_focus", 0) == 0:
            self._send("mark")
        elif getattr(self, "_focus", 0) == 1:
            self._send("mark_never")
        else:
            self._send("mark_dismiss")

    def onAction(self, action):
        try:
            aid = int(action.getId())
        except Exception:                   # noqa: BLE001
            return
        _log("提示框收到按键 aid=%s" % aid)
        if aid in BACK_ACTIONS:
            self._send("mark_dismiss")
            return
        if aid in NEVER_ACTIONS:
            self._send("mark_never")
            return
        if aid in PLAYER_ACTIONS:
            self._forward_player(aid)
            return
        if aid in STOP_ACTIONS:
            self._send("mark_dismiss")
            return
        if aid == 3:                        # up：切到上一个按钮
            self._move_focus(-1)
            return
        if aid == 4:                        # down：切到下一个按钮
            self._move_focus(1)
            return
        if aid in (7, 135):                 # select / enter
            self._choose_current()
            return
        # 其他按键不拦截

    def onFocus(self, controlId):
        pass


class CreditsToastDialog(xbmcgui.WindowXMLDialog):
    """片尾倒计时小窗：右下角提示，确认后才打开大标记窗。"""

    def __init__(self, *args, **kwargs):
        self._port = kwargs.pop("port", 8099)
        self._mk = kwargs.pop("mk", {}) or {}
        self._busy = False
        self._result = ""                   # "open" 打开大窗 / "dismiss" 本次不标记
        self._closed_by_user = False
        super(CreditsToastDialog, self).__init__(*args, **kwargs)

    def onInit(self):
        texts = build_toast_texts()
        try:
            self.getControl(202).setLabel(texts["title"])
            self.getControl(203).setLabel(texts["sub"])
            self.getControl(204).setLabel(texts["tip"])
            self.getControl(201).setLabel(texts["ok"])
            self.setFocusId(201)
        except Exception as exc:            # noqa: BLE001
            _log("片尾小窗初始化控件失败: %r" % (exc,), xbmc.LOGWARNING)
        _log("电视端片尾小窗已显示：show=%s season=%s"
             % (self._mk.get("show"), self._mk.get("season")))
        _start_end_watchdog(self, "片尾小窗")

    def _finish(self, result):
        if self._closed_by_user:
            return
        self._closed_by_user = True
        self._result = result
        self.close()

    def _open_big(self):
        if self._closed_by_user or self._busy:
            return
        _log("片尾小窗：用户按确定 → 打开片尾标记大窗")
        self._finish("open")

    def _dismiss(self):
        if self._closed_by_user or self._busy:
            return
        self._busy = True
        res = _api_post(self._port, "/api/control",
                        {"action": "mark_dismiss", "kind": "credits"}) or {}
        self._busy = False
        _log("片尾小窗选择：本次不标记 ok=%s" % res.get("ok"))
        self._finish("dismiss")

    def onClick(self, controlId):
        if int(controlId) == 201:
            self._open_big()

    def onAction(self, action):
        try:
            aid = int(action.getId())
        except Exception:                   # noqa: BLE001
            return
        _log("片尾小窗收到按键 aid=%s" % aid)
        if aid in BACK_ACTIONS:
            self._dismiss()
            return
        if aid in PLAYER_ACTIONS:
            _forward_player_action(aid)
            return
        if aid in STOP_ACTIONS:
            self._dismiss()
            return
        if aid in (7, 135):                 # select / enter → 打开大窗
            self._open_big()
            return
        # 其他按键（上下/菜单等）不拦截

    def onFocus(self, controlId):
        pass


def show_tv_prompt(port, addon_path, mk):
    """弹一次电视端大提示框（阻塞到用户选择或按返回）。返回最终动作名。"""
    dlg = MarkerDialog("marker_prompt.xml", addon_path, "Default", "1080i",
                       port=port, mk=mk)
    try:
        dlg.doModal()
    except Exception as exc:                # noqa: BLE001
        _log("电视端提示框弹出失败: %r" % (exc,), xbmc.LOGERROR)
    finally:
        _stop_progress(dlg)
        try:
            dlg.close()
        except Exception:                   # noqa: BLE001
            pass
    return "mark_dismiss" if not dlg._closed_by_user else "handled"


def show_credits_toast(port, addon_path, mk):
    """弹片尾倒计时小窗。返回 "open"（继续弹大窗）或 "dismiss"。"""
    dlg = CreditsToastDialog("credits_toast.xml", addon_path, "Default", "1080i",
                             port=port, mk=mk)
    try:
        dlg.doModal()
    except Exception as exc:                # noqa: BLE001
        _log("片尾小窗弹出失败: %r" % (exc,), xbmc.LOGERROR)
    finally:
        try:
            dlg.close()
        except Exception:                   # noqa: BLE001
            pass
    result = getattr(dlg, "_result", "") or ""
    if not result:
        # 小窗异常没来得及给结果时，退回直接弹大窗，别让片尾提示丢掉
        result = "open"
    return result


MENU_IDS = (304, 305, 306, 307, 308, 309, 310)


def _fmt_sec(v):
    try:
        v = max(0, int(v))
    except (TypeError, ValueError):
        v = 0
    if v >= 3600:
        return "%d:%02d:%02d" % (v // 3600, (v % 3600) // 60, v % 60)
    return "%d:%02d" % (v // 60, v % 60)


def build_progress_text(pos, dur):
    """4.40：标记弹窗内进度条下方的时间文案（纯函数，便于回归）。"""
    try:
        pos = max(0, int(float(pos or 0)))
        dur = max(0, int(float(dur or 0)))
    except (TypeError, ValueError):
        pos, dur = 0, 0
    if dur <= 0:
        return "已播放 %s" % _fmt_sec(pos)
    rem = max(0, dur - pos)
    return "已播放 %s / 总时长 %s · 剩余 %s" % (
        _fmt_sec(pos), _fmt_sec(dur), _fmt_sec(rem))


def _progress_ratio(pos, dur):
    try:
        pos = float(pos or 0)
        dur = float(dur or 0)
    except (TypeError, ValueError):
        return 0.0
    if dur <= 1.0:
        return 0.0
    return max(0.0, min(1.0, pos / dur))


def _stop_progress(dlg):
    evt = getattr(dlg, "_progress_stop", None)
    if evt is not None:
        try:
            evt.set()
        except Exception:               # noqa: BLE001
            pass


def _start_progress_watch(dlg, track_w, fill_id, text_id):
    """4.40：弹窗期间常驻刷新进度条与时间（弹窗打开时进度条不消失）。

    每 0.2 秒从 Kodi 播放器读取当前进度/总时长，更新填充宽度与文案；
    取不到播放信息时退回后端 mk 里的 pos/dur。弹窗关闭或停止播放后线程退出。
    """
    stop_evt = getattr(dlg, "_progress_stop", None)
    if stop_evt is None:
        stop_evt = threading.Event()
        dlg._progress_stop = stop_evt

    def _read_pos_dur():
        try:
            player = xbmc.Player()
            if player.isPlaying():
                pos = float(player.getTime() or 0)
                dur = float(player.getTotalTime() or 0)
                if dur > 0:
                    return pos, dur
        except Exception:               # noqa: BLE001
            pass
        mk = getattr(dlg, "_mk", None) or {}
        try:
            return float(mk.get("pos") or 0), float(mk.get("dur") or 0)
        except (TypeError, ValueError):
            return 0.0, 0.0

    def _refresh():
        pos, dur = _read_pos_dur()
        ratio = _progress_ratio(pos, dur)
        try:
            fill = dlg.getControl(fill_id)
            fill.setVisible(ratio > 0.0)
            fill.setWidth(max(2, int(round(track_w * ratio))) if ratio > 0.0 else 1)
            dlg.getControl(text_id).setLabel(build_progress_text(pos, dur))
        except Exception as exc:        # noqa: BLE001
            _log("标记弹窗进度条刷新失败: %r" % (exc,), xbmc.LOGWARNING)
            return False
        return True

    def _run():
        while (not stop_evt.is_set()
               and not getattr(dlg, "_closed_by_user", False)):
            _refresh()
            if stop_evt.wait(0.2):
                break

    _refresh()
    th = threading.Thread(target=_run, name="elecmonitor-marker-progress")
    th.daemon = True
    th.start()


def _notify(msg, ms=3000):
    try:
        xbmc.executebuiltin('Notification("播放信息监控", "%s", %d)'
                            % (str(msg).replace('"', "'"), int(ms)))
    except Exception:                   # noqa: BLE001
        pass


def build_menu_texts(mk):
    """片头片尾设置面板文案（纯函数，便于回归）。"""
    mk = mk or {}
    show = str(mk.get("show") or "当前剧集").strip() or "当前剧集"
    season = _season_label(mk.get("season"))
    prefix = "《%s》%s" % (show, season)
    ie = int(mk.get("intro_end") or 0)
    # 4.39：片尾按「距本集结束剩余秒数」显示与保存
    cl = int(mk.get("credits_lead") or 0)
    pos = int(mk.get("pos") or 0)
    dur = int(mk.get("dur") or 0)
    pos_s = "当前播放 %s" % _fmt_sec(pos)
    if dur > 0:
        pos_s += " / %s" % _fmt_sec(dur)
    intro_s = _fmt_sec(ie) if ie > 0 else "未标记"
    credits_s = ("结束前 " + _fmt_sec(cl)) if cl > 0 else "未标记"
    no_prompt = bool(mk.get("no_prompt"))
    labels = {
        304: "重新标记片头（用当前播放位置）",
        305: "重新标记片尾（用当前播放位置）",
        306: "清除本季片头（%s）" % intro_s,
        307: "清除本季片尾（%s）" % credits_s,
        308: "清除本季片头与片尾",
        309: ("恢复本剧片头片尾提示" if no_prompt else "恢复提示（当前已开启）"),
        310: "关闭",
    }
    return {
        "heading": "%s · 片头片尾设置" % prefix,
        "sub": "片头 %s · 片尾 %s · %s" % (intro_s, credits_s, pos_s),
        "hint": "上下键选按钮，确定执行；左右键快退/快进 30 秒调整位置；返回键关闭",
        "labels": labels,
        "order": MENU_IDS,
    }


class MarkerSettingsDialog(xbmcgui.WindowXMLDialog):
    """4.41：播放中长按菜单键呼出的片头片尾设置面板。"""

    def __init__(self, *args, **kwargs):
        self._port = kwargs.pop("port", 8099)
        self._mk = kwargs.pop("mk", {}) or {}
        self._focus = 0
        self._busy = False
        self._closed_by_user = False
        self._progress_stop = threading.Event()
        super(MarkerSettingsDialog, self).__init__(*args, **kwargs)

    def onInit(self):
        self._focus = 0
        self._refresh_view()
        try:
            self.setFocusId(MENU_IDS[0])
        except Exception as exc:            # noqa: BLE001
            _log("片头片尾设置面板聚焦失败: %r" % (exc,), xbmc.LOGWARNING)
        _log("片头片尾设置面板已显示：show=%s season=%s"
             % (self._mk.get("show"), self._mk.get("season")))
        # 4.40：设置面板打开期间也常驻显示进度条与时间
        _start_progress_watch(self, 1320, 312, 313)
        _start_end_watchdog(self, "片头片尾设置面板")

    def _refresh_view(self):
        texts = build_menu_texts(self._mk)
        try:
            self.getControl(301).setLabel(texts["heading"])
            self.getControl(302).setLabel(texts["sub"])
            self.getControl(303).setLabel(texts["hint"])
            for cid in MENU_IDS:
                self.getControl(cid).setLabel(texts["labels"][cid])
        except Exception as exc:            # noqa: BLE001
            _log("片头片尾设置面板刷新失败: %r" % (exc,), xbmc.LOGWARNING)

    def _close(self):
        if self._closed_by_user:
            return
        _stop_progress(self)
        self._closed_by_user = True
        try:
            self.close()
        except Exception:                   # noqa: BLE001
            pass

    def _send_action(self, action, kind=None):
        if self._busy or self._closed_by_user:
            return
        self._busy = True
        body = {"action": action}
        if kind:
            body["kind"] = kind
        res = _api_post(self._port, "/api/control", body) or {}
        self._busy = False
        if not res.get("ok"):
            _notify(str(res.get("error") or "操作失败，请稍后再试"), 4000)
            _log("片头片尾设置面板操作失败：%s %s" % (action, res.get("error")))
            return
        if isinstance(res.get("mk"), dict):
            self._mk = res["mk"]
        if action == "mark":
            pos = res.get("position")
            if kind == "intro":
                _notify("已标记片头结束 %s" % _fmt_sec(pos))
            else:
                lead = res.get("lead") or (res.get("mk") or {}).get("credits_lead")
                if lead:
                    _notify("已标记片尾：结束前 %s" % _fmt_sec(lead))
                else:
                    _notify("已标记片尾")
        elif action == "mark_clear":
            _notify("已清除" + ("本季片头与片尾" if kind not in ("intro", "credits")
                                else ("本季片头" if kind == "intro" else "本季片尾")))
        elif action == "mark_restore_prompt":
            _notify("已恢复本剧片头片尾提示")
        self._refresh_view()
        _log("片头片尾设置面板选择：action=%s kind=%s ok=True" % (action, kind))

    def _activate_focus(self):
        cid = MENU_IDS[self._focus % len(MENU_IDS)]
        if cid == 304:
            self._send_action("mark", "intro")
        elif cid == 305:
            self._send_action("mark", "credits")
        elif cid == 306:
            self._send_action("mark_clear", "intro")
        elif cid == 307:
            self._send_action("mark_clear", "credits")
        elif cid == 308:
            self._send_action("mark_clear", "all")
        elif cid == 309:
            self._send_action("mark_restore_prompt")
        elif cid == 310:
            self._close()

    def onClick(self, controlId):
        try:
            cid = int(controlId)
        except (TypeError, ValueError):
            return
        if cid not in MENU_IDS:
            return
        self._focus = MENU_IDS.index(cid)
        self._activate_focus()

    def _move_focus(self, step):
        self._focus = (self._focus + step) % len(MENU_IDS)
        try:
            self.setFocusId(MENU_IDS[self._focus])
        except Exception as exc:            # noqa: BLE001
            _log("片头片尾设置面板切换焦点失败: %r" % (exc,), xbmc.LOGWARNING)

    def _forward_player(self, aid):
        _forward_player_action(aid)
        try:
            player = xbmc.Player()
            if player.isPlaying() and hasattr(player, "getTime"):
                self._mk["pos"] = int(player.getTime())
                if hasattr(player, "getTotalTime"):
                    dur = int(player.getTotalTime() or 0)
                    if dur > 0:
                        self._mk["dur"] = dur
                self._refresh_view()
        except Exception:                   # noqa: BLE001
            pass

    def onAction(self, action):
        try:
            aid = int(action.getId())
        except Exception:                   # noqa: BLE001
            return
        _log("片头片尾设置面板收到按键 aid=%s" % aid)
        if aid in BACK_ACTIONS:
            self._close()
            return
        if aid in PLAYER_ACTIONS:
            self._forward_player(aid)
            return
        if aid in STOP_ACTIONS:
            self._close()
            return
        if aid == 3:
            self._move_focus(-1)
            return
        if aid == 4:
            self._move_focus(1)
            return
        if aid in (7, 135):
            self._activate_focus()
            return

    def onFocus(self, controlId):
        pass


def show_marker_menu(port, addon_path):
    """播放中长按菜单键 / 黄色键呼出的片头片尾设置面板。"""
    # 先压住本次自动提示，避免设置面板开着时轮询线程又弹出片头/片尾提示框
    _api_post(port, "/api/control", {"action": "mark_menu_open"})
    data = _api_get(port, "/api/marker")
    mk = data.get("mk") if isinstance(data, dict) else None
    if not isinstance(mk, dict):
        _notify("当前没有正在播放的剧集")
        return False
    dlg = MarkerSettingsDialog("marker_settings.xml", addon_path, "Default", "1080i",
                               port=port, mk=mk)
    try:
        dlg.doModal()
    except Exception as exc:                # noqa: BLE001
        _log("片头片尾设置面板弹出失败: %r" % (exc,), xbmc.LOGERROR)
    finally:
        _stop_progress(dlg)
        try:
            dlg.close()
        except Exception:                   # noqa: BLE001
            pass
    return True


def marker_tv_loop(port, monitor, addon_path):
    """常驻线程：轮询本机 collector 的片头/片尾提示状态，在电视端弹框。"""
    _log("电视端片头/片尾提示轮询已启动（port=%d）" % port)
    last_key = ""
    offline_logged = False
    while not monitor.abortRequested():
        data = _api_get(port, "/api/marker")
        if data is None:
            if not offline_logged:
                _log("片头/片尾提示轮询：collector 暂未就绪，稍后重试",
                     xbmc.LOGWARNING)
                offline_logged = True
            if monitor.waitForAbort(1.5):
                break
            continue
        offline_logged = False
        mk = data.get("mk") if isinstance(data, dict) else None
        if not isinstance(mk, dict):
            mk = None
        prompt = str((mk or {}).get("prompt") or "")
        if prompt not in PROMPT_KINDS:
            last_key = ""
            if monitor.waitForAbort(POLL_GAP):
                break
            continue
        key = "%s|%s|%s|%s" % (mk.get("key"), mk.get("season"),
                               mk.get("ep"), prompt)
        if key == last_key:
            if monitor.waitForAbort(POLL_GAP):
                break
            continue
        last_key = key
        _log("电视端弹片头/片尾提示：%s" % key)
        if prompt == "credits":
            result = show_credits_toast(port, addon_path, mk)
            _log("片尾小窗结果：%s" % result)
            if result == "open":
                if monitor.waitForAbort(0.15):
                    break
                show_tv_prompt(port, addon_path, mk)
        else:
            show_tv_prompt(port, addon_path, mk)
        # 给后端一个探测节拍刷新 prompt，避免同一集刚关掉又立刻弹出来
        if monitor.waitForAbort(1.2):
            break
    _log("电视端片头/片尾提示轮询已停止")