# -*- coding: utf-8 -*-
"""Windows 首次运行提示：建议安装 LibreHardwareMonitor（LHM）。

为什么需要这个提示
------------------
Windows 不允许普通程序读 CPU 温度 / 封装功耗 / 风扇转速（Tctl 要走 rdmsr，
风扇要走 Super I/O 端口 I/O，都必须内核驱动）。插件自己不提权、不装驱动，
能拿到真值的唯一「用户态」办法是复用一台已经在跑的硬件监控程序——LHM 就是
免费开源的那个。所以 Windows 上第一次跑起来时，主动把这件事实告诉用户，
并把下载页给出来；不装也能用，只是那几项保持「—」或估算值。

为什么单独一个模块
------------------
这段逻辑要能在**没有 Kodi 的环境**里跑单元测试（_t_lhmprompt.py），所以本
模块不 import xbmc*：弹窗由 service.py 用 xbmcgui 弹，决策与持久化留在这里，
两边通过 feed() 的返回值交接。

「只提示一次」怎么保证
----------------------
判定结果（提示过 / 这台机器本来就有温度源、无需提示）写进
`<addon_data>/service.elecmonitor/lhm_prompt.json`。Kodi 升级、覆盖安装插件都
不会删 addon_data，所以无论重启多少次、重装多少次，都不会再弹。
（彻底卸载并勾选「删除插件数据」是唯一会让它重新提示的操作——那是用户明确
表示要从头再来，符合预期。）

判定为什么要拖 30 秒
--------------------
Kodi 开机自启时，LHM 往往还在启动中；此刻探一次没读到就下结论会误报。
所以要求「连续 4 个采样点、跨度 ≥30 秒」都仍然没有侧车、没有 CPU 温度，
才认定这台机器确实缺源（Kodi 启动后约 40 秒才会真的弹）。中间任何一次读到
侧车/温度，直接判「无需提示」。
"""
import json
import os
import tempfile
import time

# 场景标识：写进状态文件，以后换文案/加场景时能分清是哪一次提示
SCENE_INSTALL = "win-no-lhm"          # 没装 LHM → 建议安装
SCENE_WEB_OFF = "win-lhm-web-off"     # 装了但 Web 服务没开 → 只差一个勾
SCENE = SCENE_INSTALL                 # 兼容旧状态文件里的 scene 值
STATE_FILE = "lhm_prompt.json"

LHM_URL = "https://github.com/LibreHardwareMonitor/LibreHardwareMonitor/releases"

# 判定门限：连续观察 MIN_TICKS 次、且跨度 ≥ MIN_WAIT 秒仍无侧车/无温度才提示
MIN_TICKS = 4
MIN_WAIT = 30.0

# 记录进状态文件的探针字段（只留排障有用的，不落整包 metrics）
_PROBE_KEYS = ("plat", "bridge_online", "bridge_provider",
               "cpu_temp_c", "cpu_temp_src", "acpi_state",
               "lhm_installed", "lhm_running", "lhm_web", "lhm_port")


# --------------------------------------------------------------------------
# 持久化
# --------------------------------------------------------------------------
def state_path(data_dir):
    return os.path.join(data_dir, STATE_FILE) if data_dir else ""


def read_state(data_dir):
    """读状态；文件缺失 / 读不动 / 不是 JSON 对象，一律当「从未提示过」。

    宁可按未提示处理（用户最多多看一次说明），也绝不因为一个坏文件把
    提示逻辑焊死。
    """
    p = state_path(data_dir)
    if not p:
        return {}
    try:
        with open(p, "r", encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def save_decision(data_dir, state):
    """原子写：临时文件 → fsync → os.replace。

    断电或崩溃最多丢掉这次记录，绝不会留下半个 JSON（半个 JSON 会被
    read_state 当空状态，反而可能重弹一次）。
    """
    p = state_path(data_dir)
    if not p:
        return False
    tmp = ""
    try:
        os.makedirs(data_dir, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".lhm_prompt.", suffix=".tmp", dir=data_dir)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
        return True
    except (OSError, TypeError, ValueError):
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass
        return False


def decided(state):
    """已经下过结论（提示过，或判定无需提示）→ 以后都不再碰。"""
    return bool((state or {}).get("decided"))


def applies_to(is_windows):
    """只有 Windows 需要这个提示：盒子（LibreELEC / CoreELEC）有 hwmon /
    thermal_zone，本来就能读真温度，不存在「装个软件才有温度」这回事。"""
    return bool(is_windows)


# --------------------------------------------------------------------------
# 判定
# --------------------------------------------------------------------------
def skip_reason(probe):
    """有侧车 / 有 CPU 温度 → 这台机器不缺温度源，返回原因；否则返回空串。"""
    probe = probe or {}
    if probe.get("bridge_online"):
        return "bridge:" + (probe.get("bridge_provider") or "?")
    if probe.get("cpu_temp_c") is not None:
        return "temp:" + (probe.get("cpu_temp_src") or "?")
    return ""


def scene_of(probe):
    """缺温度源时，到底该给哪种建议。

    装了 LHM 却读不到 → 只差「把 Web 服务打开」，再喊"去安装"会让用户以为
    自己装错了。没装 → 建议安装。两个场景文案完全不同，所以分开。
    """
    probe = probe or {}
    if probe.get("lhm_installed"):
        return SCENE_WEB_OFF
    return SCENE_INSTALL


class Watcher(object):
    """把「要不要弹窗」摊到多次采样上，避免开机瞬间的一次失败就误报。

    调用方每个 tick 调 `feed(probe)`，返回：
        None      继续观察（还没到时候）
        "prompt"  需要弹窗（此时判定已落盘，保证只弹一次）
        "skip"    无需提示（已有温度源），判定同样落盘
        "idle"    以前就下过结论，什么都不用做

    `now` 只在测试里显式给，生产环境留空走 time.time()。
    """

    def __init__(self, data_dir, state=None):
        self.data_dir = data_dir
        self.state = dict(read_state(data_dir) if state is None else (state or {}))
        self.done = decided(self.state)
        self.verdict = "idle" if self.done else None
        self.saved = None            # None=还没写, True/False=上次落盘结果
        self.t0 = None
        self.last_ts = None
        self.ticks = 0
        self.probe = {}

    # -- 采样 --------------------------------------------------------
    def feed(self, probe, now=None):
        if self.done:
            self.verdict = "idle"
            return "idle"
        now = time.time() if now is None else float(now)
        if self.t0 is None:
            self.t0 = now
        self.last_ts = now
        self.ticks += 1
        self.probe = dict(probe or {})

        why = skip_reason(self.probe)
        if why:
            return self._finish("skip", why)
        if self.ticks >= MIN_TICKS and (now - self.t0) >= MIN_WAIT:
            return self._finish("prompt", "no_source")
        return None

    # -- 弹窗结果回填 ------------------------------------------------
    def record_answer(self, answer, opened=False):
        """记下用户在弹窗里的选择。answer: yes / no / error。"""
        self.state["answer"] = answer
        self.state["opened_download"] = bool(opened)
        self.saved = save_decision(self.data_dir, self.state)
        return self.saved

    # -- 内部 --------------------------------------------------------
    def _finish(self, verdict, reason):
        self.verdict = verdict
        self.done = True
        self.state.update({
            "decided": True,
            "prompted": verdict == "prompt",
            "reason": reason,
            "scene": scene_of(self.probe) if verdict == "prompt" else SCENE,
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "ticks": self.ticks,
            "elapsed_s": round(max(0.0, (self.last_ts or 0.0) - (self.t0 or 0.0)), 1),
            "probe": dict((k, self.probe.get(k)) for k in _PROBE_KEYS
                          if k in self.probe),
        })
        self.saved = save_decision(self.data_dir, self.state)
        return verdict


# --------------------------------------------------------------------------
# 文案与外部动作（弹窗本身由 service.py 负责，这里只管文字和打开链接）
# --------------------------------------------------------------------------
def dialog_text(scene=None):
    """按场景返回 (标题, 正文)。

    正文刻意压到 3 行以内：Kodi 的 yesno 对话框**不会滚动**，文字超出可视
    区域就被直接裁掉（1.9.3 首版写了 5 段，实测只显示到第二段）。所以每条
    只留「为什么没有真实温度 → 要做什么 → 能得到什么」，完整说明放 README。

    scene:
        SCENE_INSTALL  没装 → 建议安装
        SCENE_WEB_OFF  装了但读不到 → 只差把 Web 服务打开
    """
    if scene == SCENE_WEB_OFF:
        # 用户已经装好了，再喊"去安装"只会让他怀疑自己装错。这里必须给出
        # 精确到菜单项的四步，而且要说清"不用重装、不用改插件"。
        # 「没在运行」和「没勾 Run」两种原因在外部表现完全一样，文案要同时覆盖。
        heading = "LibreHardwareMonitor 需要开 Web 服务"
        message = (
            "已检测到 LibreHardwareMonitor，但插件读不到它的数据。\n"
            "请确认它正在运行，并右键托盘图标 → Options →\n"
            "Remote Web Server → 勾选 Run，无需重装。"
        )
        return heading, message

    heading = "建议安装 LibreHardwareMonitor"
    message = (
        "Windows 不允许普通程序读 CPU 温度与风扇转速，本插件\n"
        "只能显示估算值。装上免费开源的 LibreHardwareMonitor\n"
        "后，插件会自动读取它，显示真实温度、功耗和转速。"
    )
    return heading, message


def open_download(url=None):
    """用默认浏览器打开下载页。返回是否成功（失败时调用方给出可复制的链接）。"""
    url = url or LHM_URL
    try:
        starter = getattr(os, "startfile", None)     # Windows 专用
        if starter is not None:
            starter(url)
            return True
    except Exception:                                # noqa: BLE001
        pass
    try:
        import webbrowser
        return bool(webbrowser.open(url))
    except Exception:                                # noqa: BLE001
        return False
