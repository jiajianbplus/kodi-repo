# -*- coding: utf-8 -*-
"""小爱同学语音控制：小米账号授权、音箱列表、对话轮询、指令映射、音箱播报。

**全部直连小米官方接口，不依赖巨库守护进程**（用户 2026-12-06 明确要求：
后续会删掉巨库插件，本插件必须能单独跑）。

链路（每一段都在 小主机 上实测过）：

    登录  扫码 / Cookie → userId + serviceToken（+ passToken 长期令牌）
    取设备 api.mina.mi.com/admin/v2/device_list
    轮询  userprofile.mina.mi.com/device_profile/v2/conversation（固定 1.3 秒一轮）
    命中  先压制音箱自己的播放 → Kodi JSON-RPC（127.0.0.1:8080）
    播报  api.mina.mi.com/remote/ubus text_to_speech（播完再压制一轮）

保持登录（这是巨库后期修掉「几小时掉一次」的那招，照搬）：
serviceToken 有有效期（几小时~十几小时），passToken 是长期令牌。这里每 12 小时
检查一次、遇到 401 立刻用 passToken 静默换新的 serviceToken 并落盘，用户不再需要
隔几小时重新扫码。换令牌的接口是 account.xiaomi.com/pass/serviceLogin（_json=true）。

落盘：同目录 xiaoi.json（0600，不进安装包）。里面是账号令牌，别外传、别提交。
仅用 Python 标准库（LibreELEC 根分区只读，装不了任何东西）。
"""

import base64
import hashlib
import http.client
import http.cookiejar
import json
import os
import queue
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

# 3.28：这里原来 import pan115（语控点播走网盘直链）。按用户 2026-12-06 的
# 要求「语控播放禁止搜索网盘、只查本地媒体库，这条写死」，依赖已彻底断开 ——
# 本模块不再引用网盘，网盘登录过期也不会再影响语音控制。

APP_NAME = "elec-monitor"
BACKEND = "local"

UA = "MiService"
ACCOUNT = "https://account.xiaomi.com"
MINA = "https://api.mina.mi.com"
PROFILE = "https://userprofile.mina.mi.com"
SID = "micoapi"
SB_UA = "MISoundBox/1.4.0 (iPhone; iOS 16.0)"      # 音箱 ubus / TTS 必须用这个 UA

# 轮询周期：3.38 起对齐原语音服务（Go 版 pollLoop）的 time.NewTicker(1.3s) ——
# 固定节拍、连接复用、执行不占轮询线程。平均检测延迟 ≈ 0.65 秒（原来 2 秒休眠 +
# 每轮新建 TLS ≈ 2.4 秒一轮，平均 1.6 秒，用户反馈「比原来慢」）。
POLL_SEC = 1.3
# 隔多久检查一次 serviceToken（巨库是 12 小时，照搬；401 时不等这个）
REFRESH_SEC = 12 * 3600
# 睡醒 / 拔电回来，超过这么久就不补执行积压的旧指令，只重设基线
STALE_MS = 10 * 60 * 1000
# 同一句话多近算重复（轮询/回声），避免连按两次
DEDUPE_SEC = 4.0
# 「为您找到以下影片，可以说第几个」这个会话保留多久
SESSION_SEC = 60.0

# 4.8：账号令牌等落盘一律在运行时数据目录（Kodi 的 userdata/addon_data/
# service.elecmonitor/）—— zip 安装 / 升级按「整目录换新」装插件，插件目录里的
# 文件会被清掉；数据目录 Kodi 从不动（见 data_dir.py）。可用环境变量覆盖（测试用）。
import data_dir

CONF_PATH = os.environ.get("ELEC_XIAOI_CONF") or data_dir.get("xiaoi.json")

# 最近一次点播（供「继续播放」在没播放器时重放）。与 xiaoi.json 同目录、0600。
LAST_PATH = os.environ.get("ELEC_XIAOI_LAST") or data_dir.get("voice_last.json")

# 3.38：电视端候选列表。采集进程把它写到这里，Kodi 里的 plugin_entry 读出来建列表
# （两边不是同一个 Python 解释器，只能靠文件传；4.8 起两边都落在同一个数据目录，
# 小主机 那种两处部署也不再各写各的）。
CAND_PATH = os.environ.get("ELEC_XIAOI_CAND") or data_dir.get("voice_candidates.json")

# 3.28 起废弃：原来这里还有一份 voice_history.json（记网盘文件号与进度）。
# 语控改成只查 Kodi 媒体库后，进度由库自己维护（GetMovies.resume），
# 那份记录既不准也没用，读写代码已删除。

JUKU_API = os.environ.get("ELEC_JUKU_API", "http://127.0.0.1:17654").rstrip("/")

ACTIONS = ("play_title", "pause", "play", "stop", "next_episode", "prev_episode",
           "fastforward", "rewind", "volumeup", "volumedown", "mute",
           "shutdown", "reboot")

# --------------------------------------------------------------------------
# 3.38：Keymap 预设（分类）+ 自定义 Kodi 命令 + 关键词校验 —— 移植自原语音服务
# （Go 版 PresetKeymapCategories / ValidateKeyword / ValidateKeymap）。
# 数据模型在原 keymap 行上加一个可选字段 ``cmd``：
#   · 预设动作：action = 预设 id，cmd 由 PRESET_CMDS 查表（不信任前端带回来的）；
#   · action == "custom"：cmd 是用户手填的 Kodi 内置 Built-in 命令（原样执行）。
# 原 13 个动作（ACTIONS）照旧走 JSON-RPC，没有 cmd。
# 每条 = (action, 预设名, Kodi 命令, 播报)
# --------------------------------------------------------------------------
PRESETS = [
    # 🎬 播放相关
    ("play", "🎬 播放相关", [
        ("playpause", "播放 / 暂停切换", "playpause", ""),
        ("stepforward", "步进 (微幅快进)", "PlayerControl(stepforward)", "已快进"),
        ("stepback", "步退 (微幅快退)", "PlayerControl(stepback)", "已快退"),
        ("bigstepforward", "大幅步进 (大幅快进)", "PlayerControl(bigstepforward)", "已大幅快进"),
        ("bigstepback", "大幅步退 (大幅快退)", "PlayerControl(bigstepback)", "已大幅快退"),
        ("tempoup", "提升播放倍速 (如 1.2x, 1.5x)", "PlayerControl(tempoup)", "已加速播放"),
        ("tempodown", "降低播放倍速 (如 0.8x, 1.0x)", "PlayerControl(tempodown)", "已减速播放"),
        ("repeat", "循环切换播放模式", "PlayerControl(repeat)", "已切换循环模式"),
        ("nextscene", "跳转到下一章节", "PlayerControl(nextscene)", "已跳到下一章节"),
        ("prevscene", "跳转到上一章节", "PlayerControl(prevscene)", "已跳到上一章节"),
        ("showvideomenu", "打开光盘菜单", "Action(showvideomenu)", "已打开光盘菜单"),
        ("playerprocessinfo", "显示播放信息 (码率信息)", "Action(playerprocessinfo)", "已显示播放信息"),
        ("showosd", "显示播放菜单 (OSD)", "Action(osd)", "已显示播放菜单"),
        ("videoplaylist", "显示当前播放列表", "ActivateWindow(videoplaylist)", "已显示播放列表"),
        ("fullscreen", "全屏/窗口切换", "Action(fullscreen)", ""),
        ("aspectratio", "切换画面比例", "AspectRatio", "已切换画面比例"),
        ("videonextstream", "切换下一视频流", "VideoNextStream", ""),
    ]),
    # 🔊 音频相关
    ("audio", "🔊 音频相关", [
        ("volume_up", "设备音量增加 (调大播放音量)", "VolumeUp", ""),
        ("volume_down", "设备音量减少 (调小播放音量)", "VolumeDown", ""),
        ("audionextlanguage", "切换到下一个音轨 (国语/英语/日语/粤语等)", "AudioNextLanguage", ""),
        ("audionextstream", "切换下一音频流", "AudioNextStream", ""),
        ("audiotoggledigital", "切换音频直通", "audiotoggledigital", "已切换音频直通"),
        ("audiodelayplus", "音频延后", "AudioDelayPlus", ""),
        ("audiodelayminus", "音频提前", "AudioDelayMinus", ""),
    ]),
    # 💬 字幕相关
    ("subtitle", "💬 字幕相关", [
        ("nextsubtitle", "切换到下一个字幕流或关闭/开启", "nextsubtitle", ""),
        ("cyclesubtitle", "轮换切换字幕", "cyclesubtitle", "已轮换字幕"),
        ("showsubtitles", "显示 / 隐藏字幕", "showsubtitles", ""),
        ("closesubtitles", "关闭字幕", "CloseSubtitles", ""),
        ("subtitledelayplus", "字幕延后出现", "SubtitleDelayPlus", ""),
        ("subtitledelayminus", "字幕提前出现", "SubtitleDelayMinus", ""),
        ("subtitlealign", "循环切换字幕位置", "SubtitleAlign", "已切换字幕位置"),
        ("subtitleshiftup", "字幕上移", "SubtitleShiftUp", ""),
        ("subtitleshiftdown", "字幕下移", "SubtitleShiftDown", ""),
        ("subtitlesearch", "打开字幕搜索", "subtitlesearch", "已打开字幕搜索"),
        ("browsesubtitle", "字幕浏览", "browsesubtitle", "已打开字幕浏览"),
    ]),
    # 🧭 界面导航
    ("nav", "🧭 界面导航", [
        ("home", "返回主界面 (主页)", "ActivateWindow(home)", "已返回主页"),
        ("movies", "打开电影库", "ActivateWindow(videos,movietitles)", "已打开电影库"),
        ("tvshows", "打开剧集库", "ActivateWindow(videos,tvshowtitles)", "已打开剧集库"),
        ("settings", "打开系统设置页面", "ActivateWindow(settings)", "已打开设置"),
        ("systemsettings", "打开高级系统设置", "ActivateWindow(systemsettings)", "已打开系统设置"),
        ("filemanager", "打开文件管理器", "ActivateWindow(filemanager)", "已打开文件管理器"),
        ("programs", "打开程序页面", "ActivateWindow(programs)", ""),
        ("favourites", "浏览已收藏的项目", "ActivateWindow(Favourites)", "已打开收藏夹"),
        ("weather", "打开天气信息页面", "ActivateWindow(weather)", "已打开天气"),
        ("systeminfo", "打开系统信息", "ActivateWindow(systeminfo)", "已打开系统信息"),
        ("addonbrowser", "打开插件浏览器", "ActivateWindow(addonbrowser)", "已打开插件浏览器"),
        ("videosettings", "打开视频设置", "ActivateWindow(videosettings)", "已打开视频设置"),
        ("audiosettings", "打开音频设置", "ActivateWindow(audiosettings)", "已打开音频设置"),
        ("osdvideosettings", "打开播放中的视频设置", "ActivateWindow(osdvideosettings)", "已打开视频设置"),
        ("osdaudiosettings", "打开播放中的音频设置", "ActivateWindow(osdaudiosettings)", "已打开音频设置"),
        ("playercontrols", "打开播放控制器面板", "ActivateWindow(playercontrols)", "已显示播放控制器"),
        ("shutdownmenu", "打开关机菜单", "ActivateWindow(shutdownmenu)", "已打开关机菜单"),
        ("contextmenu", "弹出当前选中的项目上下文选项菜单", "Action(contextmenu)", ""),
        ("cursorup", "向上移动焦点", "Action(up)", ""),
        ("cursordown", "向下移动焦点", "Action(down)", ""),
        ("cursorleft", "向左移动焦点", "Action(left)", ""),
        ("cursorright", "向右移动焦点", "Action(right)", ""),
        ("pageup", "向上翻页", "Action(pageup)", ""),
        ("pagedown", "向下翻页", "Action(pagedown)", ""),
        ("firstpage", "直达列表第一项", "Action(firstpage)", ""),
        ("lastpage", "直达列表最后一项", "Action(lastpage)", ""),
        ("back", "返回上一级", "Action(back)", ""),
        ("select", "确认 / 进入", "Action(select)", ""),
    ]),
    # ⚙️ 系统与资料库
    ("system", "⚙️ 系统与资料库", [
        ("updatelibrary_video", "更新视频资料库", "UpdateLibrary(video)", "正在更新视频资料库"),
        ("updatelibrary_music", "更新音乐资料库", "UpdateLibrary(music)", "正在更新音乐资料库"),
        ("cleanlibrary_video", "清理视频资料库", "CleanLibrary(video)", "正在清理视频资料库"),
        ("cleanlibrary_music", "清理音乐资料库", "CleanLibrary(music)", "正在清理音乐资料库"),
        ("reloadskin", "重新加载皮肤", "ReloadSkin", "已重新加载皮肤"),
        ("reloadkeymaps", "重新加载按键映射", "ReloadKeymaps", ""),
        ("screenshot", "屏幕截图", "Screenshot", "已截屏"),
        ("restartapp", "重启 Kodi 应用", "RestartApp", ""),
        ("quitapp", "彻底退出 Kodi 程序", "Quit", ""),
        ("suspend", "休眠 / 挂起 (待机)", "Suspend", ""),
        ("poweroff", "关闭系统", "Shutdown", "正在为您关机"),
        ("rebootsys", "重启系统", "Reboot", "正在为您重启系统"),
    ]),
]
PRESET_CMDS = {a[0]: a[2] for _, _, acts in PRESETS for a in acts}
PRESET_TTS = {a[0]: a[3] for _, _, acts in PRESETS for a in acts}
PRESET_NAME = {a[0]: a[1] for _, _, acts in PRESETS for a in acts}
PRESET_KEYS = {
    "shutdownmenu": ["关机菜单"], "playerprocessinfo": ["播放信息", "码率信息"],
    "audionextlanguage": ["换音轨", "切换音轨"], "nextsubtitle": ["换字幕", "切换字幕"],
    "rebootsys": ["重启", "重启电视"], "poweroff": ["关机", "关闭电视"],
}

# 系统内置保留词（与原语音服务 SystemReservedKeywords 一致）：这些说法会被
# 点播 / 序号选择 / 分集切换意图先接走，自定义规则不许拿它们当关键词。
RESERVED_KEYWORDS = (
    "我想看", "帮我放", "我想听", "放一下", "放一部", "看电影", "看电视剧", "看一下",
    "给我看", "搜一下", "第一个", "第1个", "第一部", "第2个", "最后一个", "倒数",
)

_KW_STRIP = "。！？，,!.?~ 《》\"'“”‘’"


def kw_norm(s):
    return str(s or "").strip().lower().translate({ord(c): None for c in _KW_STRIP})


def validate_keyword(kw, others=()):
    """返回 None 表示可用，否则返回给用户看的原因（文案与原语音服务一致）。"""
    k = kw_norm(kw)
    if len(k) < 2:
        return "关键词【%s】过短，至少需要 2 个字符" % k
    for r in RESERVED_KEYWORDS:
        if k == kw_norm(r):
            return "关键词【%s】与系统内置保留词【%s】完全相同，请更换其他关键词" % (k, r)
    for o in others:
        if k == kw_norm(o):
            return "关键词【%s】已被其他规则使用，不可重复添加" % k
    return None


def _validate_keymaps(rows, old):
    """3.38：对「新增 / 改过关键词」的自定义规则做校验；内置条目不查。"""
    oldk = {}
    for k in old or []:
        if isinstance(k, dict):
            oldk[str(k.get("id") or "")] = [kw_norm(w) for w in k.get("keywords") or []]
    for i, k in enumerate(rows):
        kid = str(k.get("id") or "")
        if kid.startswith("builtin_"):
            continue
        if kid in oldk and oldk[kid] == [kw_norm(w) for w in k.get("keywords") or []]:
            continue                    # 老条目原样带回：不在这次保存的改动范围
        others = []
        for j, o in enumerate(rows):
            if j != i:
                others.extend(o.get("keywords") or [])
        for w in k.get("keywords") or []:
            why = validate_keyword(w, others)
            if why:
                raise XiaoAiError(why)


class XiaoAiError(Exception):
    pass


# --------------------------------------------------------------------------
# 落盘
# --------------------------------------------------------------------------
_LOCK = threading.RLock()


def _read_conf():
    try:
        with open(CONF_PATH, "r", encoding="utf-8") as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else {}
    except (OSError, IOError, ValueError):
        return {}


def _write_conf(cfg):
    data_dir.ensure()
    tmp = CONF_PATH + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=1)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, CONF_PATH)
    except OSError as exc:
        # 4.10：盘只读 / 数据目录建不出来时给上层一个能接住的错（/api/xiaoai/config
        # 只认 XiaoAiError），别让 FileNotFoundError 一路炸成连接中断；残留 tmp 清掉
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise XiaoAiError("写配置失败：%s" % (exc,))


# 3.30：内置指令的行名统一成「命中后执行」下拉里的动词短句。
# 只认 id，只改 name —— 关键词、tts、enabled 一律不动；用户自建的
# （custom_ 开头）条目不在表里，原样保留。
CANON_NAME = {
    "builtin_play_title": "播放",
    "builtin_play": "继续播放",
    "builtin_pause": "暂停",
    "builtin_stop": "停止播放",
    "builtin_next_episode": "播放下一集",
    "builtin_prev_episode": "播放上一集",
    "builtin_fastforward": "快进",
    "builtin_rewind": "快退",
    "builtin_volume_up": "增大音量",
    "builtin_volume_down": "减小音量",
    "builtin_mute": "静音 / 取消静音",
    "builtin_shutdown": "关机",
    "builtin_reboot": "重启",
}


def _keymaps_fix(c):
    """3.29/3.30：把老配置的指令表补成「播放 → 继续播放 → 暂停」开头，并对齐行名。

    - 3.28 之前点播是写死在 handle() 里的，指令表里没有这一条 → 缺就补；
    - 用户要求「继续播放」排在「暂停」上面 → 把这三条按固定次序挪到最前，
      其余条目原顺序不动；
    - 内置条目的 name 按 CANON_NAME 对齐（老配置里是巨库那套叫法）；
    - 只在真的变了才落盘（幂等）。"""
    km = c.get("keymaps")
    if not isinstance(km, list) or not km:
        return c
    renamed = False
    rows = []
    for k in km:
        if not isinstance(k, dict):
            continue
        want = CANON_NAME.get(str(k.get("id") or ""))
        if want and str(k.get("name") or "") != want:
            k = dict(k)
            k["name"] = want
            renamed = True
        rows.append(k)
    head_actions = ("play_title", "play", "pause")
    by_act, rest = {}, []
    for k in rows:                          # 同动作有多条时，只把第一条提到开头
        a = str(k.get("action") or "")
        if a in head_actions and a not in by_act:
            by_act[a] = k
        else:
            rest.append(k)
    defaults = {str(k.get("action")): k for k in default_keymaps()}
    head = [by_act.get(a) or defaults.get(a) for a in head_actions]
    new = [k for k in head if k] + rest       # 缺的那几条用内置的补上
    if renamed or new != rows:
        try:
            _patch(keymaps=new)
        except Exception:                   # noqa: BLE001
            pass
        c = dict(c)
        c["keymaps"] = new
    return c


def _cfg():
    with _LOCK:
        return _keymaps_fix(_read_conf())


def _patch(**kw):
    with _LOCK:
        c = _read_conf()
        c.update(kw)
        c["updated"] = int(time.time())
        _write_conf(c)
        return c


# --------------------------------------------------------------------------
# 内置指令（与前端下拉里的动作一一对应）
# --------------------------------------------------------------------------
def default_keymaps():
    return [
        # 3.29：点播原来只写死在 handle() 里（「播放 xx」先于关键词匹配），
        # 指令表里看不见、也没法开关 —— 用户要一条能看能改的「播放」。
        # 关键词只管「光说播放、没带片名」的情形（带片名的早在 _title_of 里
        # 就被接走了），所以这里只需要几个泛指的短句。
        {"id": "builtin_play_title", "name": "播放",
         "keywords": ["播放", "我要看", "我想看", "放个片"],
         "action": "play_title", "tts": "开始播放", "enabled": True},
        {"id": "builtin_play", "name": "继续播放",
         "keywords": ["继续", "继续播放", "恢复播放", "接着播"],
         "action": "play", "tts": "已恢复播放", "enabled": True},
        {"id": "builtin_pause", "name": "暂停",
         "keywords": ["暂停", "暂停播放", "暂停一下", "停一下"],
         "action": "pause", "tts": "已暂停播放", "enabled": True},
        {"id": "builtin_stop", "name": "停止播放",
         "keywords": ["停止", "停止播放", "关掉", "退出播放"],
         "action": "stop", "tts": "已停止播放", "enabled": True},
        {"id": "builtin_next_episode", "name": "播放下一集",
         "keywords": ["下一集", "下集", "下一个视频", "下一部"],
         "action": "next_episode", "tts": "正在播放下一集", "enabled": True},
        {"id": "builtin_prev_episode", "name": "播放上一集",
         "keywords": ["上一集", "上集", "上一个视频", "上一部"],
         "action": "prev_episode", "tts": "正在播放上一集", "enabled": True},
        {"id": "builtin_fastforward", "name": "快进",
         "keywords": ["快进", "快进一点", "向前快进"],
         "action": "fastforward", "tts": "已快进", "enabled": True},
        {"id": "builtin_rewind", "name": "快退",
         "keywords": ["快退", "倒退", "后退一点"],
         "action": "rewind", "tts": "已快退", "enabled": True},
        {"id": "builtin_volume_up", "name": "增大音量",
         "keywords": ["大声点", "声音大一点", "音量加", "调大音量"],
         "action": "volumeup", "enabled": True},
        {"id": "builtin_volume_down", "name": "减小音量",
         "keywords": ["小声点", "声音小一点", "音量减", "调小音量"],
         "action": "volumedown", "enabled": True},
        {"id": "builtin_mute", "name": "静音 / 取消静音",
         "keywords": ["静音", "闭嘴", "取消静音", "解除静音"],
         "action": "mute", "tts": "已切换静音", "enabled": True},
        {"id": "builtin_shutdown", "name": "关机",
         "keywords": ["关机", "关闭电视", "关闭系统"],
         "action": "shutdown", "tts": "正在为您关机", "enabled": False},
        {"id": "builtin_reboot", "name": "重启",
         "keywords": ["重启", "重启系统", "重启盒子"],
         "action": "reboot", "tts": "正在为您重启系统", "enabled": True},
    ]


def _sanitize_keymaps(raw):
    """只认白名单动作（13 个内置动作 + Keymap 预设 + custom）；关键词去重、限 12 个；
    名称限 16 字。坏条目直接丢掉。

    3.38：``cmd`` —— 预设动作按 PRESET_CMDS 查表（不信任前端）；``action=custom``
    时 cmd 是用户手填的 Kodi 内置命令，限 120 字、必须含 ``(``。"""
    out, seen = [], set()
    for k in raw or []:
        if not isinstance(k, dict):
            continue
        act = str(k.get("action") or "").strip()
        cmd = ""
        if act == "custom":
            cmd = str(k.get("cmd") or k.get("kodi_cmd") or "").strip()[:120]
            if not cmd or "(" not in cmd or ")" not in cmd:
                continue
        elif act not in ACTIONS:
            if act not in PRESET_CMDS:
                continue
            cmd = PRESET_CMDS[act]
        kid = str(k.get("id") or "").strip() or ("custom_%d" % int(time.time() * 1000))
        if kid in seen:
            kid = kid + "_%d" % len(out)
        seen.add(kid)
        name = str(k.get("name") or "").strip()[:16]
        kws = []
        for w in k.get("keywords") or []:
            w = str(w).strip()
            if w and w not in kws and len(kws) < 12:
                kws.append(w)
        if not kws:
            continue
        if not name:
            name = PRESET_NAME.get(act) or act
        row = {"id": kid, "name": name, "keywords": kws, "action": act,
               "tts": str(k.get("tts") or "").strip()[:40],
               "enabled": k.get("enabled") is not False}
        if cmd:
            row["cmd"] = cmd
        out.append(row)
    return out


# --------------------------------------------------------------------------
# HTTP 基础
# --------------------------------------------------------------------------
def _clean(body):
    """小米的 JSON 有时带 JSONP 前缀 &&&START&&&。"""
    s = body.decode("utf-8", "replace").strip()
    i = s.find("&&&START&&&")
    if i >= 0:
        s = s[i + len("&&&START&&&"):]
    return s


def _ctx(verify=True):
    """证书上下文。LibreELEC / CoreELEC 自带 CA；个别精简系统没有根证书，
    这时 SSL 校验会直接失败（不是网络问题）。降级一次并在日志里说清楚。"""
    try:
        import ssl
    except ImportError:                      # pragma: no cover
        return None
    try:
        if verify:
            return ssl.create_default_context()
        return ssl._create_unverified_context()      # noqa: SLF001
    except Exception:                        # noqa: BLE001
        return None


def _open(url, params=None, cookie=None, timeout=10, data=None, headers=None):
    if params:
        url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    h = {"User-Agent": UA, "Accept": "application/json, text/plain, */*"}
    if cookie:
        h["Cookie"] = cookie
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ctx(True)) as r:
            return r.read()
    except urllib.error.URLError as exc:
        import ssl as _ssl
        if not isinstance(exc.reason, _ssl.SSLError):
            raise
        print("[xiaoi] 本机缺少根证书，改用不校验的 TLS（仅限小米接口）", file=sys.stderr)
        with urllib.request.urlopen(req, timeout=timeout, context=_ctx(False)) as r:
            return r.read()


def _json(url, params=None, cookie=None, timeout=10):
    raw = _clean(_open(url, params=params, cookie=cookie, timeout=timeout))
    try:
        return json.loads(raw)
    except ValueError:
        raise XiaoAiError("小米接口返回了非 JSON 内容")


def _cookie_str(user_id, service_token):
    return "userId=%s; serviceToken=%s" % (user_id, service_token)


# --------------------------------------------------------------------------
# 3.38：对话轮询专用的长连接（连接复用）
# Go 版用一个 http.Client 全程 keep-alive；urllib 每次都新建 TCP + TLS，
# CoreELEC 盒子实测每轮多花 ≈150ms（TCP 44 + TLS 110），且固定节拍下这笔开销直接吃掉
# 「说完到动」的时间。这里用 http.client 持有一条连接，坏了/被对端关掉就重连一次。
# 所有调用方共用一把锁（同一时刻只有一个请求在这条连接上）。
# --------------------------------------------------------------------------
_HC = {}                                   # slot -> {"conn", "key"}
_HC_LOCK = {}


def _hc_req(slot, method, url, headers, body=None, timeout=8):
    """在 ``slot`` 自己的长连接上发一个请求，返回 (status, body)。
    失败抛 OSError / http.client.HTTPException / ssl.SSLError。
    slot="poll" 只给对话轮询用，slot="ctl" 给压制 / 播报用 —— 两边互不等待。"""
    import ssl as _ssl
    u = urllib.parse.urlsplit(url)
    path = (u.path or "/") + (("?" + u.query) if u.query else "")
    verify = True
    lock = _HC_LOCK.setdefault(slot, threading.Lock())
    st = _HC.setdefault(slot, {"conn": None, "key": None})
    with lock:
        for attempt in (0, 1):
            conn = st["conn"]
            if conn is None or st["key"] != (u.scheme, u.netloc, verify):
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:                       # noqa: BLE001
                        pass
                ctx = _ctx(verify)
                if u.scheme == "http":
                    conn = http.client.HTTPConnection(u.netloc, timeout=timeout)
                else:
                    conn = http.client.HTTPSConnection(u.netloc, timeout=timeout, context=ctx)
                st["conn"], st["key"] = conn, (u.scheme, u.netloc, verify)
            try:
                conn.request(method, path, body=body, headers=dict(headers))
                r = conn.getresponse()
                out = r.read()
                if r.will_close:
                    conn.close()
                    st["conn"] = None
                return r.status, out
            except _ssl.SSLError:
                st["conn"] = None
                try:
                    conn.close()
                except Exception:                           # noqa: BLE001
                    pass
                # 个别精简系统没有根证书：与 _open() 一致，降级为不校验的 TLS（仅小米接口）
                if verify:
                    verify = False
                    print("[xiaoi] 本机缺少根证书，改用不校验的 TLS（仅限小米接口）", file=sys.stderr)
                    continue
                raise
            except (http.client.HTTPException, OSError):
                st["conn"] = None
                try:
                    conn.close()
                except Exception:                           # noqa: BLE001
                    pass
                if attempt == 0:
                    continue            # keep-alive 被对端掐了：重连一次
                raise
    return 0, b""


def _hc_get(url, headers, timeout=8, slot="poll"):
    return _hc_req(slot, "GET", url, headers, None, timeout)


def _hc_post(url, headers, timeout=6, slot="ctl"):
    """POST 空表单体（query 里带参数）—— 小米 /remote/ubus 的形态。"""
    return _hc_req(slot, "POST", url, dict(headers, **{
        "Content-Type": "application/x-www-form-urlencoded"}), b"", timeout)


def parse_cookie(text):
    """从浏览器复制的那串 Cookie 里挑出 userId / serviceToken / passToken。"""
    out = {}
    for kv in re.split(r"[;\n]+", str(text or "")):
        kv = kv.strip()
        if "=" not in kv:
            continue
        k, v = kv.split("=", 1)
        k, v = k.strip(), v.strip().strip('"')
        if k in ("userId", "serviceToken", "passToken", "cUserId"):
            out[k] = v
    return out


# --------------------------------------------------------------------------
# 登录 / 续期
# --------------------------------------------------------------------------
def _jar_open(url, cookie=None, timeout=12):
    """带 CookieJar 的请求：小米换 serviceToken 是「302 + Set-Cookie」两跳。"""
    import ssl as _ssl
    h = {"User-Agent": UA, "Accept": "application/json, text/plain, */*"}
    if cookie:
        h["Cookie"] = cookie
    req = urllib.request.Request(url, headers=h)
    body = b""
    token = ""
    for verify in (True, False):
        cj = http.cookiejar.CookieJar()
        handlers = [urllib.request.HTTPCookieProcessor(cj)]
        ctx = _ctx(verify)
        if ctx is not None:
            handlers.insert(0, urllib.request.HTTPSHandler(context=ctx))
        op = urllib.request.build_opener(*handlers)
        try:
            try:
                with op.open(req, timeout=timeout) as r:
                    body = r.read()
            except urllib.error.HTTPError as exc:
                body = exc.read() if hasattr(exc, "read") else b""
            break
        except urllib.error.URLError as exc:
            if verify and isinstance(exc.reason, _ssl.SSLError):
                print("[xiaoi] 本机缺少根证书，改用不校验的 TLS（仅限小米接口）", file=sys.stderr)
                continue
            raise
    for c in cj:
        if c.name == "serviceToken" and c.value:
            token = c.value
    return _clean(body), token


def _client_id():
    """本机自己的客户端 deviceId（16 位，写进配置后固定不变）。"""
    c = _read_conf()
    cid = str(c.get("client_id") or "")
    if not cid:
        cid = uuid.uuid4().hex[:16].upper()
        _patch(client_id=cid)
    return cid


def _exchange(pass_token, user_id):
    """用 passToken 换一份新的 serviceToken。返回 (token, c_user_id, new_pass_token)。

    这是整套东西里最容易被忽略的一步，坑有两个（2026-12-06 实测）：
      · clientSign 必须是 ``base64(sha1("nonce=<nonce>&<ssecurity>").digest())``，
        不是 hexdigest；只加这个参数还不够，必须再带 ``_userIdNeedEncrypt=true``；
      · STS 那一步 **必须带 cookie**（userId / passToken / cUserId / deviceId /
        sdkVersion），而且要用 serviceLogin **刚返回的新 passToken**。缺一样就 401。
    另外 passToken 会轮换：响应里的新值必须存回配置，否则一两次之后就废了。

    3.40：不再接受外部给的 location（扫码回包那个）。不带 sign 的 location 一律 401
    （2026-12-07 实测），而 sign 要的 nonce / ssecurity 只有 serviceLogin 才给 —— 所以
    续期和扫码都统一从这里走完整流程。
    """
    if not pass_token:
        raise XiaoAiError("没有 passToken，无法静默续期")
    cid = _client_id()
    ck1 = "userId=%s; passToken=%s; deviceId=%s; sdkVersion=3.8.6" % (
        user_id or "", pass_token, cid)
    obj = _json(ACCOUNT + "/pass/serviceLogin",
                params={"sid": SID, "_json": "true"}, cookie=ck1, timeout=12)
    loc = obj.get("location") or ""
    nonce = str(obj.get("nonce") or "")
    ssec = str(obj.get("ssecurity") or "")
    new_pt = obj.get("passToken") or pass_token
    new_uid = str(obj.get("userId") or (user_id or ""))
    cuid = str(obj.get("cUserId") or "")
    if not loc:
        raise XiaoAiError("续期失败：%s" % (obj.get("description") or obj.get("code")))
    ck2 = "userId=%s; passToken=%s; cUserId=%s; deviceId=%s; sdkVersion=3.8.6" % (
        new_uid, new_pt, cuid, cid)
    if not nonce or not ssec:
        raise XiaoAiError("续期失败：serviceLogin 没给 nonce / ssecurity")
    sign = base64.b64encode(
        hashlib.sha1(("nonce=%s&%s" % (nonce, ssec)).encode("utf-8")).digest()
    ).decode("ascii")
    loc = loc + ("&" if "?" in loc else "?") + \
        "_userIdNeedEncrypt=true&clientSign=" + urllib.parse.quote(sign, safe="")
    body, token = _jar_open(loc, cookie=ck2)
    if not token:
        # 少数情况下 token 在响应体里（而不是 Set-Cookie）
        try:
            o = json.loads(body)
            token = str(o.get("serviceToken") or "")
            cuid = str(o.get("cUserId") or cuid)
            new_pt = o.get("passToken") or new_pt
        except (ValueError, TypeError):
            token = ""
    if not token:
        raise XiaoAiError("续期失败：小米没有下发新的 serviceToken")
    return token, cuid, new_pt


def _login_url():
    q = ("callback=https%3A%2F%2Faccount.xiaomi.com&_qrsize=240&sid=" + SID +
         "&serviceParam=%7B%22checkSafePhone%22%3Afalse%2C%22checkSafeAddress%22%3Afalse%7D"
         "&qs=%3Fsid%3D" + SID + "&timeout=900&_locale=zh_CN&_json=true")
    return ACCOUNT + "/longPolling/loginUrl?" + q


def qr_new():
    """生成登录二维码：qr 给页面直接 <img>，lp 是长轮询地址（当轮询凭据用）。"""
    try:
        obj = _json(_login_url(), timeout=12)
    except (XiaoAiError, urllib.error.URLError, OSError) as exc:
        raise XiaoAiError("二维码生成失败：%s" % (exc,))
    qr, lp = obj.get("qr") or "", obj.get("lp") or ""
    if not qr or not lp:
        raise XiaoAiError("二维码生成失败：小米返回字段不全")
    return {"ok": True, "qr_url": qr, "lp_url": lp}


def _lp_host(lp):
    """轮询地址的主机名（解析不了给空串）。"""
    try:
        parts = urllib.parse.urlsplit(lp)
    except ValueError:
        return ""
    return str(parts.hostname or "").lower()


def _lp_ok(lp):
    """轮询地址白名单：lp 来自浏览器带的查询串，只能打小米自己的长轮询域名。

    2026-12-07 小米把 loginUrl 返回的 lp 从
        https://account.xiaomi.com/longPolling/...
    换成了带机房前缀的
        https://c3.lp.account.xiaomi.com/lp/s?k=lp_...
    只认旧域名会让所有新扫码都报「轮询地址不合法」。两类都放行：
      · account.xiaomi.com        且路径以 /longPolling/ 开头
      · <机房>.lp.account.xiaomi.com 且路径以 /lp/ 开头（前缀任意，以后换机房不用再改）
    必须是 https；其它一律拒绝。
    """
    lp = str(lp or "")
    try:
        parts = urllib.parse.urlsplit(lp)
    except ValueError:
        return False
    if parts.scheme != "https" or parts.username or parts.password or parts.port:
        return False
    host = str(parts.hostname or "").lower()
    path = parts.path or ""
    if host == "account.xiaomi.com":
        return path.startswith("/longPolling/")
    if host.endswith(".lp.account.xiaomi.com"):
        sub = host[:-len(".lp.account.xiaomi.com")]
        return bool(sub) and "." not in sub and path.startswith("/lp/")
    return False


def qr_status(lp):
    """长轮询一次：pending / success / error。成功后立刻换 serviceToken 并落盘。"""
    lp = str(lp or "")
    if not _lp_ok(lp):
        return {"status": "error",
                "message": "轮询地址不合法（%s）" % (_lp_host(lp) or "空")}
    try:
        raw = _open(lp, timeout=4)
    except urllib.error.HTTPError as exc:
        return {"status": "error", "message": "HTTP %s" % exc.code}
    except (urllib.error.URLError, OSError):
        return {"status": "pending"}          # 长轮询超时就是「还没扫」
    try:
        obj = json.loads(_clean(raw))
    except ValueError:
        return {"status": "pending"}
    code = obj.get("code")
    if code != 0:
        # 700 = 等待扫码 / 已扫待确认，继续轮询；其余当作失败
        if code in (700, 701, 702):
            return {"status": "pending"}
        return {"status": "error", "message": obj.get("description") or ("错误码 %s" % code)}
    pass_token = obj.get("passToken") or ""
    user_id = str(obj.get("userId") or "")
    if not pass_token or not user_id:
        return {"status": "error", "message": "扫码成功但没拿到令牌"}
    # 3.40：先把 passToken / userId 存下来 —— 换 serviceToken 万一失败，也不用重扫。
    _patch(user_id=user_id, pass_token=pass_token, c_user_id=str(obj.get("cUserId") or ""),
           logged_out=False)
    # 3.40：不再用扫码返回的 location。那个地址不带 clientSign 会被 401 拒掉、不下发 serviceToken
    # （2026-12-07 在 CoreELEC 盒子 上实测：带 sign 200 / 不带 401），而扫码回包里没有算 sign 要的 nonce。
    # 改走与静默续期完全相同的流程：serviceLogin(passToken) → nonce/ssecurity → 带 sign 请求 location。
    try:
        token, c_uid, rotated = _exchange(pass_token, user_id)
    except (XiaoAiError, urllib.error.URLError, OSError) as exc:
        return {"status": "error", "message": str(exc)}
    _patch(user_id=user_id, service_token=token, pass_token=rotated or pass_token,
           c_user_id=c_uid, logged_out=False, token_ts=int(time.time()))
    try:
        dev = _refresh_device_locked()
    except Exception:                        # noqa: BLE001 —— 设备列表失败不影响登录
        dev = None
    _baseline_reset()
    return {"status": "success", "device": dev}


def login_cookie(text):
    """粘贴的 Cookie：先验一次设备列表，通了才落盘（免得存一份废令牌）。"""
    ck = parse_cookie(text)
    if not ck.get("userId") or not ck.get("serviceToken"):
        raise XiaoAiError("Cookie 里没有 userId / serviceToken，请复制完整的 Cookie")
    old = _cfg()
    _patch(user_id=ck["userId"], service_token=ck["serviceToken"],
           pass_token=ck.get("passToken") or old.get("pass_token") or "",
           logged_out=False, token_ts=int(time.time()))
    try:
        dev = _refresh_device_locked()
    except Exception:
        _patch(user_id=old.get("user_id", ""), service_token=old.get("service_token", ""),
               pass_token=old.get("pass_token", ""))
        raise
    _baseline_reset()
    return {"ok": True, "device": dev}


def logout():
    c = _cfg()
    c.pop("service_token", None)
    c.pop("pass_token", None)
    c.pop("user_id", None)
    c["logged_out"] = True
    with _LOCK:
        _write_conf(c)
    _baseline_reset()
    return {"ok": True}


def _refresh_token_locked(force=False):
    """确保 serviceToken 可用：临近过期（或 401）时用 passToken 换新的。"""
    c = _read_conf()
    tok = c.get("service_token") or ""
    pt = c.get("pass_token") or ""
    uid = str(c.get("user_id") or "")
    if not pt or not uid:
        return tok
    age = int(time.time()) - int(c.get("token_ts") or 0)
    if not force and tok and age < REFRESH_SEC:
        return tok
    try:
        new, c_uid, rotated = _exchange(pt, uid)
    except (XiaoAiError, urllib.error.URLError, OSError) as exc:
        print("[xiaoi] 静默续期失败: %s" % (exc,), file=sys.stderr)
        return tok
    _patch(service_token=new, pass_token=rotated or pt, token_ts=int(time.time()),
           c_user_id=c_uid or c.get("c_user_id", ""))
    print("[xiaoi] 已用 passToken 静默换取新的 serviceToken", file=sys.stderr)
    return new


def _call(path, params=None, timeout=10, retry=True):
    c = _read_conf()
    uid = str(c.get("user_id") or "")
    tok = c.get("service_token") or ""
    if not uid or not tok:
        raise XiaoAiError("未登录")
    try:
        return _json(MINA + path, params=params, cookie=_cookie_str(uid, tok), timeout=timeout)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403) and retry:
            tok = _refresh_token_locked(force=True)
            return _json(MINA + path, params=params,
                         cookie=_cookie_str(uid, tok), timeout=timeout)
        raise XiaoAiError("HTTP %s" % exc.code)
    except urllib.error.URLError as exc:
        raise XiaoAiError("连不上小米服务器：%s" % (getattr(exc, "reason", exc),))


# --------------------------------------------------------------------------
# 设备
# --------------------------------------------------------------------------
def device_list():
    rid = "app_ios_%d" % random.randint(1000000000000, 9999999999999)
    obj = _call("/admin/v2/device_list", {"master": "0", "requestId": rid})
    if obj.get("code") not in (0, None):
        raise XiaoAiError(obj.get("message") or "读取音箱列表失败")
    out = []
    for d in obj.get("data") or []:
        did = d.get("deviceID") or d.get("deviceId") or ""
        if not did:
            continue
        out.append({"id": did, "name": d.get("name") or "小爱音箱",
                    "hardware": d.get("hardware") or "",
                    "miotDID": d.get("miotDID") or ""})
    return out


def _refresh_device_locked():
    """登录后立刻取一次设备列表，并把选中的音箱写进配置。"""
    lst = device_list()
    c = _read_conf()
    want = str(c.get("device_id") or "")
    pick = None
    for d in lst:
        if d["id"] == want:
            pick = d
            break
    if pick is None and lst:
        pick = lst[0]
    if pick:
        _patch(device_id=pick["id"], device=pick, devices=lst)
    else:
        _patch(devices=lst, device={})
    return pick


def devices(save=True):
    """读云端设备列表；save=True 时顺手落盘并校正选中项。

    3.25：面板上的「重新读取设备」原来只重读了本地配置（没去云端问），
    所以看起来「点了没反应」。现在它走这里，真取一次 device_list。
    拉回来的列表同时写回配置 —— 否则新加/改名的音箱在「保存」时对不上号。
    """
    lst = device_list()
    if not save:
        return lst
    c = _read_conf()
    want = str(c.get("device_id") or "")
    keep = None
    for d in lst:
        if d["id"] == want:
            keep = d
            break
    if keep is None and lst:
        keep = lst[0]
    if keep:
        _patch(device_id=keep["id"], device=keep, devices=lst)
        if keep["id"] != want:
            _baseline_reset()       # 换了音箱，别把旧音箱的对话当成新指令
    else:
        _patch(devices=lst, device={})
    return lst


def set_device(device_id):
    lst = device_list()
    for d in lst:
        if d["id"] == device_id:
            _patch(device_id=d["id"], device=d, devices=lst)
            _baseline_reset()
            return d
    raise XiaoAiError("这台音箱不在账号名下")


# --------------------------------------------------------------------------
# 对话
# --------------------------------------------------------------------------
# 云端报错只在日志里留一行，而且要节流 —— 轮询 2 秒一轮，令牌坏了会刷满日志。
_cloud_log = {"t": 0.0, "msg": ""}


def _cloud_note(msg):
    now = time.time()
    if msg == _cloud_log["msg"] and now - _cloud_log["t"] < 60:
        return
    _cloud_log["t"] = now
    _cloud_log["msg"] = msg
    print("[xiaoi] %s" % msg, file=sys.stderr)


def conversation(hardware, timestamp=None, limit=1):
    """取音箱最近的对话记录。3.38：``limit=1``（与原语音服务一致 —— 只要最新一条），
    且走长连接（_hc_get）。轮询线程专用语义不变：失败只记日志、回空列表。"""
    c = _read_conf()
    uid = str(c.get("user_id") or "")
    tok = c.get("service_token") or ""
    if not uid or not tok:
        return []
    did = str((c.get("device") or {}).get("id") or c.get("device_id") or "")
    url = PROFILE + "/device_profile/v2/conversation"
    params = {"source": "dialogue", "hardware": hardware or "LX06",
              "timestamp": int(timestamp or time.time() * 1000), "limit": int(limit)}
    full = url + "?" + urllib.parse.urlencode(params)
    # 401/403 要「换令牌后重试一次」：小米这里返回的是 HTTP 401（抛 HTTPError），
    # 不是 {"code":401} —— 3.28 的写法只认后者，HTTP 401 被下面的 URLError
    # 一起吞成空列表，于是令牌一过期，语控就悄无声息地停摆（面板也看不出）。
    for attempt in (0, 1):
        ck = _cookie_str(uid, tok) + ("; deviceId=" + did if did else "")
        hdr = {"User-Agent": UA, "Accept": "application/json, text/plain, */*",
               "Cookie": ck}
        try:
            status, raw = _hc_get(full, hdr, timeout=8, slot="poll")
            if status >= 400:
                raise urllib.error.HTTPError(full, status, "HTTP %d" % status, {}, None)
            obj = json.loads(_clean(raw))
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403) and attempt == 0:
                _cloud_note("云端对话接口 %d：令牌过期，强制续期后重试" % exc.code)
                _refresh_token_locked(force=True)
                c = _read_conf()
                uid, tok = str(c.get("user_id") or uid), c.get("service_token") or ""
                did = str((c.get("device") or {}).get("id") or did)
                if tok:
                    continue
            _cloud_note("云端对话接口 %d：取不到语音记录" % exc.code)
            return []
        except (XiaoAiError, ValueError, urllib.error.URLError, OSError,
                http.client.HTTPException) as exc:
            _cloud_note("云端对话请求失败：%s" % str(exc)[:60])
            return []
        if obj.get("code") not in (0, None):
            if obj.get("code") in (401, 403) and attempt == 0:
                _cloud_note("云端对话接口 code=%s：令牌过期，强制续期后重试"
                            % obj.get("code"))
                _refresh_token_locked(force=True)
                c = _read_conf()
                uid, tok = str(c.get("user_id") or uid), c.get("service_token") or ""
                did = str((c.get("device") or {}).get("id") or did)
                if tok:
                    continue
            _cloud_note("云端对话接口 code=%s %s"
                        % (obj.get("code"), str(obj.get("message") or "")[:50]))
            return []
        data = obj.get("data")
        if isinstance(data, str):
            data = json.loads(data)
        return (data or {}).get("records") or []
    return []


# --------------------------------------------------------------------------
# Kodi 动作
# --------------------------------------------------------------------------
def _kodi(method, params=None, timeout=4):
    import collector                        # 循环导入：只在调用时取，模块加载期不碰
    return collector.kodi_call(method, params, timeout=timeout)


def _player():
    try:
        act = _kodi("Player.GetActivePlayers") or []
    except Exception:                       # noqa: BLE001
        return None
    for p in act:
        if p.get("type") in ("video", "audio", "picture"):
            return p.get("playerid")
    return None


def _speed(pid):
    try:
        p = _kodi("Player.GetProperties", {"playerid": pid, "properties": ["speed"]}) or {}
        return float(p.get("speed") or 0)
    except Exception:                       # noqa: BLE001
        return 0.0


def _position(pid):
    """当前播放列表里的位置（0 起）；读不到给 -1，调用方自己决定怎么办。"""
    try:
        p = _kodi("Player.GetProperties", {"playerid": pid, "properties": ["position"]}) or {}
        return int(p.get("position"))
    except Exception:                       # noqa: BLE001
        return -1


def _bridge(cmd, timeout=5):
    """走 Kodi 里那份常驻服务（service.py）开的本机命令桥执行内置命令。返回 (ok, 说明)。

    为什么不直接 ``Addons.ExecuteAddon`` 唤起本插件的 plugin 入口：那样 Kodi 会把
    当前窗口切到「视频」窗口 —— 全屏看片时说一句「加速」，画面就退出全屏了
    （CoreELEC 盒子 真机实测，日志 ``GetDirectory plugin://service.elecmonitor/?action=builtin…``）。
    命令桥只听 127.0.0.1，收到 ``{"cmd": …}`` 就在 Kodi 自己的解释器里
    ``executebuiltin``，任何窗口都不动。桥只在 Kodi 进程里；连不上（老版本
    service.py / 桥没起来）返回 False，由调用方退回插件窗口方式。
    端口按 service.BUILTIN_PORT 起依次试（与它换端口的顺序一致），探到一次就记住。"""
    global _BRIDGE_PORT
    ports = (_BRIDGE_PORT,) if _BRIDGE_PORT else tuple(range(BUILTIN_PORT0, BUILTIN_PORT0 + BUILTIN_TRIES))
    body = json.dumps({"cmd": cmd}, ensure_ascii=False).encode("utf-8")
    for port in ports:
        req = urllib.request.Request("http://127.0.0.1:%d/builtin" % port, data=body,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                obj = json.loads(r.read().decode("utf-8", "replace") or "{}")
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):
            continue
        if obj.get("ok"):
            _BRIDGE_PORT = port
            return True, ""
        return False, str(obj.get("error") or "桥拒绝执行")[:60]
    return False, "命令桥不可用"


def _run_builtin(cmd):
    """执行一条 Kodi 内置 Built-in（Keymap 预设 / 自定义命令）。

    采集进程是 Kodi 外面的独立 Python，没有 xbmc 模块；JSON-RPC 也没有
    ExecuteBuiltIn。顺序：
      1. 进程内（Windows 进程内模式）有 xbmc → 直接执行；
      2. ``_bridge``：Kodi 里 service.py 的本机命令桥（不动窗口，正常都走这条）；
      3. 退路：``Addons.ExecuteAddon`` 带参唤起本插件的 plugin 入口（会切到视频窗口，
         只在桥不可用时用；plugin_entry 里同样 ``xbmc.executebuiltin(cmd)``）。"""
    cmd = str(cmd or "").strip()
    if not cmd:
        return False, "这条指令没有对应的 Kodi 命令"
    try:
        import xbmc                          # 进程内模式（Windows）：直接执行
    except ImportError:
        xbmc = None
    if xbmc is not None:
        xbmc.executebuiltin(cmd)
        return True, ""
    ok, why = _bridge(cmd)
    if ok:
        return True, ""
    try:
        _kodi("Addons.ExecuteAddon", {"addonid": "service.elecmonitor",
                                      "params": ["action=builtin",
                                                 "cmd=" + urllib.parse.quote(cmd, safe="")]},
              timeout=6)
    except Exception as exc:                # noqa: BLE001
        return False, "%s；%s" % (why, str(exc)[:60])
    return True, ""


def _close_modal():
    """电视上挂着系统模态对话框（播放失败 / 确认框）时先关掉，否则这次起播 / 开窗会被 Kodi 拒绝。

    CoreELEC 盒子 真机实测（2026-12-06）：Emby 直链某一次没给流 → Kodi 弹「播放失败」确定框 →
    之后说什么都不动（日志 ``Activate of window refused because there are active modal dialogs``，
    ``Player.Open`` 也不报错就是不起播）。Kodi 的对话框窗口号在 12000–12999（注意 12005 是
    全屏视频、12006 可视化、12007 幻灯片，要排除），只在命中时才关，正常流程不多花一次
    调用。关不掉也不影响后续动作。"""
    try:
        r = _kodi("GUI.GetProperties", {"properties": ["currentwindow"]}, timeout=3) or {}
        wid = int((r.get("currentwindow") or {}).get("id") or 0)
    except Exception:                       # noqa: BLE001
        return False
    if 12000 <= wid < 13000 and wid not in (12005, 12006, 12007):
        ok, why = _run_builtin("Dialog.Close(all,true)")
        if not ok:
            print("[xiaoi] 关闭系统对话框失败：%s" % why, file=sys.stderr)
        return ok
    return False


def run_action(action, cmd=""):
    """执行一条 Kodi 动作，返回 (ok, 说明)。没在播放时给出人话，不抛栈。"""
    if action not in ACTIONS:
        return _run_builtin(cmd or PRESET_CMDS.get(action))
    pid = _player()
    if action in ("pause", "stop", "next_episode", "prev_episode",
                  "fastforward", "rewind"):
        if pid is None:
            return False, "现在没有在播放"
    try:
        if action == "play_title":
            # 只说了「播放」两个字、没给片名 —— 接着媒体库里最近看的那条放。
            # 带片名的句子在 handle() 里就被 _title_of 接走了，走不到这里。
            return _replay_last()
        if action == "pause":
            if _speed(pid) > 0:
                _kodi("Player.PlayPause", {"playerid": pid})
            return True, ""
        if action == "play":
            if pid is None:
                # 3.27：没播放器时「继续播放」= 把上次点播的片子重新放起来，
                # 而不是回一句「现在没有在播放」就没了（用户就是被这句卡住的）
                return _replay_last()
            if _speed(pid) == 0:
                _kodi("Player.PlayPause", {"playerid": pid})
            return True, ""
        if action == "stop":
            _kodi("Player.Stop", {"playerid": pid})
            return True, ""
        if action == "next_episode":
            # 3.26：Kodi 的 to:"next" / "previous" 偶尔会被静默吞掉（同样的时序
            # 有时生效有时不生效，实测复现）。改成算准目标位置用整数跳，
            # 跳完读一次 position 校验，没动再补一发。
            cur = _position(pid)
            _kodi("Player.GoTo", {"playerid": pid, "to": "next"})
            if cur >= 0 and _position(pid) == cur:
                try:
                    _kodi("Player.GoTo", {"playerid": pid, "to": cur + 1})
                except Exception:           # noqa: BLE001
                    pass
            return True, ""
        if action == "prev_episode":
            cur = _position(pid)
            if cur <= 0:
                # 已经是第一条：回到开头，比「什么都不做」符合直觉
                _kodi("Player.Seek", {"playerid": pid, "value": {"percentage": 0}})
                return True, ""
            _kodi("Player.GoTo", {"playerid": pid, "to": cur - 1})
            if _position(pid) == cur:
                try:
                    _kodi("Player.GoTo", {"playerid": pid, "to": cur - 1})
                except Exception:           # noqa: BLE001
                    pass
            return True, ""
        if action == "fastforward":
            # Kodi 的 value 必须是个对象，字符串/整数一律 Invalid params；
            # {"step":"smallforward"} 才是相对跳转（约 ±10 秒）
            _kodi("Player.Seek", {"playerid": pid,
                                  "value": {"step": "smallforward"}})
            return True, ""
        if action == "rewind":
            _kodi("Player.Seek", {"playerid": pid,
                                  "value": {"step": "smallbackward"}})
            return True, ""
        if action == "volumeup":
            _kodi("Application.SetVolume", {"volume": "increment"})
            return True, ""
        if action == "volumedown":
            _kodi("Application.SetVolume", {"volume": "decrement"})
            return True, ""
        if action == "mute":
            _kodi("Application.SetMute", {"mute": "toggle"})
            return True, ""
        if action == "shutdown":
            _kodi("System.Shutdown")
            return True, ""
        if action == "reboot":
            _kodi("System.Reboot")
            return True, ""
    except Exception as exc:                # noqa: BLE001
        return False, str(exc)[:80]
    return False, "不支持的动作"


def _dev_cred():
    """(设备 id, userId, serviceToken)；没配齐回三个空串。"""
    c = _read_conf()
    return (str((c.get("device") or {}).get("id") or c.get("device_id") or ""),
            str(c.get("user_id") or ""), str(c.get("service_token") or ""))


def _ubus(method, path, message, timeout=4, device_id=""):
    """对音箱下发一条 ubus 指令（POST /remote/ubus）。返回 (ok, 回码/原因)。

    与 TTS 同一个接口，只是 method/path/message 不同；UA 必须是 ``MISoundBox/…``。
    """
    did, uid, tok = _dev_cred()
    did = device_id or did
    if not (did and uid and tok):
        return False, "未登录或未选音箱"
    params = {"deviceId": did, "method": method, "path": path,
              "message": json.dumps(message, ensure_ascii=False) if not isinstance(message, str)
              else message}
    try:
        full = MINA + "/remote/ubus?" + urllib.parse.urlencode(params)
        _st, raw = _hc_post(full, {"User-Agent": SB_UA, "Accept": "application/json, text/plain, */*",
                                  "Cookie": _cookie_str(uid, tok)}, timeout=timeout)
        obj = json.loads(_clean(raw))
        code = obj.get("code")
        if code in (0, None):
            return True, ""
        return False, "code=%s %s" % (code, str(obj.get("message") or "")[:40])
    except (XiaoAiError, ValueError, urllib.error.URLError, OSError) as exc:
        return False, str(exc)[:60]


# --------------------------------------------------------------------------
# 3.38：压制音箱自己的播放（移植自原语音服务的 SuppressNativePlayback /
# SendPause / SendTTS「保护期后追杀」）。
#
# 为什么必须有：说「播放某某」时，小爱云端同时也把它当成**自己的**音频搜索 ——
# 实测回包是「只找到相关内容，帮你播放预告，以下内容来自喜马拉雅APP」+ 一串
# AUDIO 列表。插件这边把电视点播出去了，音箱那边却自顾自放起了喜马拉雅，
# 而且一直放。原语音服务的办法：一命中指令就往音箱连发 pause/stop 把原生流掐掉；
# 播报完 TTS 之后（按字数估一个保护期）再补三轮，掐灭残留的流媒体。
# --------------------------------------------------------------------------
# 【顺序坑 · 2026-12-06 真机实测】播放控制的 method / path 与 TTS **相反**：
#   TTS      → method="text_to_speech"  path="mibrain"
#   播放控制 → method="player_play_operation"  path="mediaplayer"
# 写成 method="mediaplayer"/path="player_play_operation"（ubus 的常规「对象/方法」语义）
# 小米网关一律回 HTTP 400 ``{"code":601,"Illegal argument exception: Invalid ubus call"}``。
# UA、域名（api / api2）、query 还是表单体、requestId、Cookie 带不带 deviceId 全都无关 ——
# 只有这一对顺序有关。开源 MiNAService / xiaomusic 也是这个写法。
# --------------------------------------------------------------------------
_BRIDGE_PORT = 0                   # 探到的命令桥端口（0 = 还没探）
BUILTIN_PORT0 = 8097               # 与 service.BUILTIN_PORT 一致；被占依次往后试
BUILTIN_TRIES = 10

_UBUS_PLAYER = ("player_play_operation", "mediaplayer")
_SUP_LOCK = threading.Lock()
_SUP = {"gen": 0, "thread": None}      # gen：每一轮压制/播报各有一代，新的一代取消旧的
_UBUS_LOG = {"t": 0.0}


def _send_pause(reason="", device_id=""):
    """连发 4 次：pause(app_ios) → stop(app_ios) → stop(app_ios) → stop。返回成功次数。"""
    ok = 0
    for msg in ({"action": "pause", "media": "app_ios"},
                {"action": "stop", "media": "app_ios"},
                {"action": "stop", "media": "app_ios"},
                {"action": "stop"}):
        good, why = _ubus(_UBUS_PLAYER[0], _UBUS_PLAYER[1], msg, device_id=device_id)
        ok += 1 if good else 0
        if not good:
            now = time.time()
            if now - _UBUS_LOG["t"] > 60:
                _UBUS_LOG["t"] = now
                print("[xiaoi] 压制音箱播放失败（%s）：%s" % (reason or "-", why), file=sys.stderr)
    return ok


def _suppress_now(reason="", device_id=""):
    """立刻连发一轮 pause/stop（同步，约 0.3~1 秒）。"""
    return _send_pause(reason, device_id)


def _cancel_suppression():
    with _SUP_LOCK:
        _SUP["gen"] += 1
        gen = _SUP["gen"]
    return gen


def _sup_gen():
    with _SUP_LOCK:
        return _SUP["gen"]


def _suppress_async(enabled=True):
    """后台线程：立即 → +0.5s → +1.0s 各一轮（共 3 轮「快速无声压制追杀」）。
    新一轮压制 / 播报会取消上一轮。返回本轮代号。"""
    with _SUP_LOCK:
        _SUP["gen"] += 1
        gen = _SUP["gen"]
        if not enabled:
            return gen

    def run():
        for i, wait in enumerate((0.0, 0.5, 0.5)):
            if wait:
                time.sleep(wait)
            if _sup_gen() != gen:
                return
            _send_pause("快速压制第%d次" % (i + 1))
            print("[xiaoi] 针对音箱执行快速无声压制追杀 (第 %d 次)" % (i + 1),
                  file=sys.stderr)

    threading.Thread(target=run, name="xiaoi-suppress", daemon=True).start()
    return gen


def _run_delayed_suppression(delay, gen):
    """保护期结束后 +0 / +0.8s / +1.8s 各补一轮（掐灭原生流媒体）。"""

    def run():
        for i, extra in enumerate((0.0, 0.8, 1.0)):
            time.sleep(delay if i == 0 else extra)
            if _sup_gen() != gen:
                return
            _send_pause("保护期后第%d次" % (i + 1))
            print("[xiaoi] 执行保护期后第 %d 次定点压制追杀 (掐灭原生流媒体)" % (i + 1),
                  file=sys.stderr)

    threading.Thread(target=run, name="xiaoi-suppress2", daemon=True).start()


def tts(text, device_id=""):
    """音箱播报：失败只当没播，不影响指令本身的结果。

    真实接口是 ``POST /remote/ubus``，三个参数缺一不可：
    ``method=text_to_speech & path=mibrain & message={"text":"…"}``，
    并且 UA 要是 ``MISoundBox/…``（MiService 会被挡）。

    3.38 起与原语音服务的 SendTTS 完全一致：
      1. 取消上一轮压制 → 立刻连发一轮 pause/stop（别让原生流盖住播报）；
      2. 发 TTS；
      3. 按字数估保护期 ``max(字数/3.5 + 0.6, 2.0)`` 秒，保护期结束后再追杀 3 轮。
    text 为空时只做「取消 + 压制」。
    """
    text = str(text or "").strip()
    did = device_id or _dev_cred()[0]
    if not did:
        return False
    gen = _cancel_suppression()
    _suppress_now("播报前", did)
    if not text:
        return False
    uid, tok = _dev_cred()[1:]
    if not uid or not tok:
        return False
    params = {"deviceId": did, "method": "text_to_speech", "path": "mibrain",
              "message": json.dumps({"text": text}, ensure_ascii=False)}
    try:
        full = MINA + "/remote/ubus?" + urllib.parse.urlencode(params)
        _st, raw = _hc_post(full, {"User-Agent": SB_UA, "Accept": "application/json, text/plain, */*",
                                   "Cookie": _cookie_str(uid, tok)}, timeout=6)
        obj = json.loads(_clean(raw))
        spoken = obj.get("code") in (0, None)
    except (XiaoAiError, ValueError, urllib.error.URLError, OSError,
            http.client.HTTPException):
        spoken = False
    delay = max(len(text) / 3.5 + 0.6, 2.0)
    _run_delayed_suppression(delay, gen)
    return spoken


# --------------------------------------------------------------------------
# 点播：说「播放 / 继续播放 + 片名」→ 只查 Kodi 本地媒体库（3.28）
# --------------------------------------------------------------------------
# 三条铁律，**后续不得更改**（用户 2026-12-06 明确要求「这条写死」）：
#   1. 语控点播 / 续播只查 Kodi 媒体库（VideoLibrary.*）。任何情况下都不搜索
#      115 网盘、不取网盘直链 —— 本文件这里之后不得再引用网盘模块；
#   2. 续播点取**媒体库自己的播放记录**（GetMovies/GetEpisodes 的 resume 字段），
#      不读别处的进度（voice_history.json 那套已废弃）；
#   3. 库里没有就是没有：回「媒体库里没有这部片」，不找替代、不降级。
#
# 为什么砍掉网盘：CoreELEC 盒子 上的库全是 P115StrmHelper 生成的 .strm，Kodi 自己就能播
# （实测 Open movieid 8 秒进画面），于是网盘登录是否过期与语控彻底解耦 —— 3.27
# 报「接管失败」的真因就是 115 会话过期，直链取不到，电视当然不动。
_VEXT = (".mp4", ".mkv", ".avi", ".ts", ".m2ts", ".mov", ".flv", ".webm",
         ".wmv", ".rmvb", ".mpg", ".mpeg")

# 这些前缀后面跟的可能是片名，也可能是动作词；是动作词的走原来的内置指令
_PLAY_PREFIX = ("继续播放", "继续播", "接着播放", "接着播", "播放", "我要看",
                "我想看", "看一下", "放一下", "放个")
_ACTION_WORDS = ("下一集", "下集", "下一个", "上一集", "上集", "上一个", "暂停",
                 "停止", "继续", "快进", "快退", "静音", "声音", "音量",
                 "关机", "重启", "取消静音", "大声", "小声")


def _strip_prefix(q, enforce=True):
    """去掉配置里的唤醒前缀；enforce 且设了前缀却没带，返回空串。"""
    q = str(q or "").strip()
    p = str(_cfg().get("prefix") or "").strip()
    if not p:
        return q
    if q.startswith(p):
        return q[len(p):].strip()
    return "" if enforce else q


def _title_of(q):
    """从「播放 xx」「继续播放 xx」里取出片名；不是点播句式返回空串。"""
    s = re.sub(r"^[，。、！？!?,~～\s]+|[，。、！？!?,~～\s]+$", "", str(q or ""))
    s = re.sub(r"^(?:小爱同学|请|帮我|给我)+", "", s).strip()
    for p in _PLAY_PREFIX:              # 长前缀在前，否则「播放」会抢走「继续播放」
        if not s.startswith(p):
            continue
        t = s[len(p):].strip(" 　,，。、!！?？~～")
        t = re.sub(r"(吧|啊|呀|哈|呗|好吗|可以吗|好不好|一下)$", "", t).strip()
        if len(t) < 2 or any(t.startswith(w) for w in _ACTION_WORDS):
            return ""
        return t
    return ""


# --------------------------------------------------------------------------
# 3.38：意图解析（移植自原语音服务的 ParseIntent / matchSelectIndexIntent /
# matchEpisodeSwitchIntent / NormalizeSeriesTitle，正则逐字照搬）
#   影视点播   播放 / 看XX → cleanTitle + 第X季 + 第Y集 + 是否「继续」
#   序号选择   第N个 / 最后一个 / 倒数第N个 / N个 → 选电视列表里的第几项
#   分集切换   第X季第Y集（不带片名）→ 当前这部剧跳到那一集
# --------------------------------------------------------------------------
_RE_PLAY = re.compile(
    r"^(?:(?:继续播放|继续观看|恢复播放|恢复观看|继续看|继续播|继续放|接着播放|接着观看|"
    r"接着看|接着播|接着放|我想看|我要看|帮我放|播放|放一下|我想听|放一部|看电影|看电视剧|"
    r"看一下|给我看|搜一下|看|放)\s*)(.+)$")
_RE_EP = re.compile(
    r"^(?:(?:播放|看|放|选|点|打开|点播|切到|切换到|跳到|跳至|换到|换成|转到|调到|来|帮我放|"
    r"帮我播|给我放|给我看|给我播|我想看)\s*)?(?:第\s*([零一二两三四五六七八九十\d]+)\s*季\s*)?"
    r"第\s*([零一二两三四五六七八九十\d]+)\s*[集话期]\s*(?:吧|呢|啊|哦)?$")
_RE_SELECT = re.compile(
    r"^(?:(?:播放|看|放|选|点|打开|点播|切到|切换到|来|帮我放|我想看)\s*)?"
    r"(?:第\s*([零一二两三四五六七八九十\d]+)\s*[个部条项张位本号]?|"
    r"(最后(?:\s*一)?\s*[个部条项张位本号]?)|"
    r"倒数第\s*([零一二两三四五六七八九十\d]+)\s*[个部条项张位本号]?|"
    r"([1-9]|10|[一二两三四五六七八九十])\s*[个部条项张位本号])\s*(?:吧|呢|啊|哦)?$")
_RE_SEASON = re.compile(r"第\s*([零一二两三四五六七八九十\d]+)\s*季")
_RE_EPNUM = re.compile(r"第\s*([零一二两三四五六七八九十\d]+)\s*[集话期]")
_RE_RESUME = re.compile(r"继续|接着|恢复")
_RE_S_NUM = (
    re.compile(r"^([\u4e00-\u9fff\w]{2,})第\s*([一二两三四五六七八九十\d]+)\s*[部篇]$"),
    re.compile(r"^([\u4e00-\u9fff\w]{2,})([一二两三四五六七八九十])$"),
    re.compile(r"^([\u4e00-\u9fff\w]{2,})(\d+)$"),
)
_CN_NUM = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
            "六": 6, "七": 7, "八": 8, "九": 9}


def _zh_num(s):
    """中文数字 / 阿拉伯数字 → int；认不出回 0（「十」=10，「二十一」=21，「十五」=15）。"""
    s = str(s or "").strip()
    if not s:
        return 0
    if s.isdigit():
        return int(s)
    if "十" in s:
        a, _, b = s.partition("十")
        return (_CN_NUM.get(a, 1) if a else 1) * 10 + (_CN_NUM.get(b, 0) if b else 0)
    return _CN_NUM.get(s, 0)


def _n3x(s):
    """比对用的名字：在 _n3 的基础上把「第一部 / 第二季」里的中文数字归成阿拉伯数字，
    这样「封神第1部」与「封神第一部」能对上。"""
    return re.sub(r"第([一二两三四五六七八九十]+)(?=[部季集篇])",
                  lambda m: "第%d" % _zh_num(m.group(1)), _n3(s))


def _tidy(s):
    """去掉首尾标点、语气词与书名号（先去语气词再去书名号：「《封神》吧」→「封神」）。"""
    s = re.sub(r"^[，。、！？!?,~～\s]+|[，。、！？!?,~～\s]+$", "", str(s or ""))
    s = re.sub(r"(吧|啊|呀|哈|呗|呢|哦|好吗|可以吗|好不好|一下)$", "", s).strip()
    s = re.sub(r"^[，。、！？!?,~～\s]+|[，。、！？!?,~～\s]+$", "", s)
    return re.sub(r"^[《“\"'‘]+|[》”\"'’]+$", "", s).strip()


# 「放首歌 / 放一部电影 / 来个视频」这类泛指不是片名（原语音服务 isTitleRelevant）
_TRIVIAL_HEAD = ("一首", "一首歌", "一部", "一个", "一点", "一段", "一些", "首个", "部电", "首曲")


def _title_relevant(t):
    t = str(t or "")
    if len(t) < 2 or t in ("电影", "电视剧", "首歌", "个歌", "点歌", "个视频", "部片", "点音乐"):
        return False
    return not (len(t) <= 4 and t.startswith(_TRIVIAL_HEAD))


def parse_intent(q):
    """把一句（已去唤醒前缀）的话分成影视点播 / 序号选择 / 分集切换；都不是回 None。"""
    s = re.sub(r"^[，。、！？!?,~～\s]+|[，。、！？!?,~～\s]+$", "", str(q or ""))
    s = re.sub(r"^(?:小爱同学|请|帮我|给我|麻烦)+", "", s).strip()
    if not s:
        return None
    m = _RE_SELECT.match(s)
    if m:
        if m.group(1):
            idx = _zh_num(m.group(1))
        elif m.group(2):
            idx = -1
        elif m.group(3):
            idx = -_zh_num(m.group(3))
        else:
            idx = _zh_num(m.group(4))
        if idx:
            return {"kind": "select", "idx": idx, "raw": s}
    m = _RE_EP.match(s)
    if m:
        return {"kind": "episode", "s": _zh_num(m.group(1) or ""), "e": _zh_num(m.group(2) or ""),
                "raw": s}
    m = _RE_PLAY.match(s)
    if m:
        rest = _tidy(m.group(1))
        head = m.group(0)[:len(m.group(0)) - len(m.group(1))]      # 动词部分（含空白）
        if _title_relevant(rest) and not any(rest.startswith(w) for w in _ACTION_WORDS):
            return {"kind": "play", "title": rest, "resume": bool(_RE_RESUME.search(head)),
                    "s": 0, "e": 0, "raw": s}
    return None


def _split_title(title):
    """片名里带「第X季 / 第Y集」的拆出来：返回 (干净片名, 季, 集)。"""
    s = _zh_num((_RE_SEASON.search(title).group(1) if _RE_SEASON.search(title) else ""))
    e = _zh_num((_RE_EPNUM.search(title).group(1) if _RE_EPNUM.search(title) else ""))
    clean = _tidy(_RE_EPNUM.sub("", _RE_SEASON.sub("", title)))
    return (clean or title), s, e


def _series_tries(title):
    """片名归一化（NormalizeSeriesTitle）：「封神1 / 封神一 / 封神第1部」都是「封神」第 1 部。
    返回依次去库里查的 (查询串, 部号)：先原样精确，再「第N部」写法，最后只剩主干。"""
    base, n = "", 0
    for rx in _RE_S_NUM:
        m = rx.match(title)
        if m:
            base, n = m.group(1), _zh_num(m.group(2))
            break
    if not base:
        return [(title, 0)]
    out = [(title, n)]
    for q in ("%s第%d部" % (base, n), "%s第%d季" % (base, n)):
        if q not in [x[0] for x in out]:
            out.append((q, n))
    out.append((base, n))
    return out


def _part_of(s):
    """(主干, 部号) 比对键：「功夫熊猫2 / 功夫熊猫二 / 功夫熊猫第2部 / 功夫熊猫第二部」都是
    ``('功夫熊猫', 2)``；没有部号回 ``(名字, 0)``。

    CoreELEC 盒子 真机实测（2026-12-06）：说「播放功夫熊猫二」播成了第一部 —— 库里正好有一部
    就叫《功夫熊猫》，最后一查带部号时只按「主干 + 第N部」对，没按「主干 + 阿拉伯数字」
    对，于是落到 exact 把第一部播了。统一起见，库里片名与用户说法两边都化成这个键再比。"""
    c = _n3x(s)
    for rx in _RE_S_NUM:
        m = rx.match(c)
        if m:
            return _n3(m.group(1)), _zh_num(m.group(2))
    return _n3(c), 0


def _n3(s):
    """比对用的名字：去掉括号年份 / [tmdbid] / 扩展名 / 标点后的小写。"""
    s = re.sub(r"\[[^\]]*\]|【[^】]*】|\([^)]*\)|（[^）]*）", "", str(s or ""))
    s = re.sub(r"\.(?:%s)$" % "|".join(e.lstrip(".") for e in _VEXT), "", s,
               flags=re.I)
    return re.sub(r"[^0-9a-z\u4e00-\u9fa5]+", "", s.lower())


def _last_read():
    try:
        with open(LAST_PATH, "r", encoding="utf-8") as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def _last_write(title, fid, name, pos=0, dur=0):
    try:
        data_dir.ensure()
        tmp = LAST_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"title": title, "file_id": fid, "name": name,
                       "pos": int(pos or 0), "dur": int(dur or 0),
                       "ts": int(time.time())}, f, ensure_ascii=False)
        os.chmod(tmp, 0o600)
        os.replace(tmp, LAST_PATH)
    except OSError:
        pass


def _pick_lib_score(want, name):
    """名字像不像：精确 3 > 前缀 2 > 包含 1 > 不像 0。"""
    n = _n3x(name)
    if not want or not n:
        return 0
    if n == want:
        return 3
    if n.startswith(want):
        return 2
    if want in n:
        return 1
    return 0


# 注意：movieid / episodeid 是「结果里自带的字段」，**不能**写进 properties —— 
# 写进 properties 会被 Kodi 判成 Invalid params（3.28 首测就栽在这上面）。
_LIB_MOVIE = ("title", "year", "resume", "playcount", "lastplayed", "art")
_LIB_EP = ("title", "showtitle", "season", "episode", "resume", "playcount", "lastplayed")


def _lib_q(method, params):
    """查一次媒体库；失败只记日志、回空字典（点播失败要说人话，不抛栈）。"""
    try:
        return _kodi(method, params) or {}
    except Exception as exc:            # noqa: BLE001
        print("[xiaoi] 媒体库 %s 失败: %r" % (method, exc), file=sys.stderr)
        return {}


def _pos(e):
    try:
        return float((e.get("resume") or {}).get("position") or 0)
    except (TypeError, ValueError):
        return 0.0


def _pick_episode(eps):
    """剧挑哪一集（与原语音服务一致）：最大断点 > 最近播放 > 首个未看 > 第一集。
    返回 (那一集, 是否按断点续播)。其中「最近播放」还要分：
    那一集没看完又没断点 → 重播这一集；已经看完 → 播它的下一集。"""
    if not eps:
        return None, False
    stuck = [e for e in eps if _pos(e) > 5]
    if stuck:
        return max(stuck, key=_pos), True
    played = [(str(e.get("lastplayed") or ""), i, e) for i, e in enumerate(eps)
              if e.get("lastplayed")]
    if played:
        _lp, i, e = max(played, key=lambda x: x[0])
        if int(e.get("playcount") or 0) == 0:
            return e, False                  # 没看完、也没有断点：重播当前集
        return (eps[i + 1] if i + 1 < len(eps) else e), False
    for e in eps:
        if int(e.get("playcount") or 0) == 0:
            return e, False
    return eps[0], False


def _lib_item(row, kind, show=None):
    """把 GetMovies / GetEpisodes 的一行包成统一的条目。"""
    rs = row.get("resume") or {}
    art = row.get("art") or {}
    if kind == "movie":
        label = str(row.get("title") or "")
        iid = int(row.get("movieid") or 0)
        thumb = art.get("poster") or art.get("thumb") or ""
    else:
        label = "%s %d×%02d" % (row.get("showtitle") or (show or {}).get("title") or "",
                                int(row.get("season") or 0),
                                int(row.get("episode") or 0))
        iid = int(row.get("episodeid") or 0)
        thumb = art.get("thumb") or ""
    item = {"kind": kind, "id": iid, "label": label,
            "resume": float(rs.get("position") or 0),
            "total": float(rs.get("total") or 0), "thumb": thumb}
    if kind == "episode":
        item["season"] = int(row.get("season") or 0)
        item["episode"] = int(row.get("episode") or 0)
        item["tvshowid"] = int(row.get("tvshowid") or (show or {}).get("id") or 0)
        item["showtitle"] = row.get("showtitle") or (show or {}).get("title") or ""
    return item


def _sort_eps(eps):
    return sorted(eps, key=lambda e: (int(e.get("season") or 0), int(e.get("episode") or 0)))


def _lib_eps(tvshowid, show=None):
    """一部剧的全部集（按季、集排好序）。"""
    if not tvshowid:
        return []
    rows = _lib_q("VideoLibrary.GetEpisodes", {
        "tvshowid": int(tvshowid), "properties": list(_LIB_EP),
        "sort": {"method": "episode"}}).get("episodes") or []
    out = []
    for r in rows:
        r = dict(r)
        if not r.get("tvshowid"):
            r["tvshowid"] = tvshowid
        if not r.get("showtitle") and show:
            r["showtitle"] = show.get("title") or ""
        out.append(r)
    return _sort_eps(out)


def _lib_all(title, shows=True):
    """在本地媒体库里找这部片，回按「像不像」排好序的候选：[(分, 电影优先级, 条目), …]。"""
    want = _n3x(title)
    if not want:
        return []
    cands = []
    movies = _lib_q("VideoLibrary.GetMovies", {
        "properties": list(_LIB_MOVIE),
        "filter": {"field": "title", "operator": "contains", "value": title},
        "limits": {"end": 60}}).get("movies") or []
    for m in movies:
        sc = _pick_lib_score(want, m.get("title"))
        if sc:
            cands.append((sc, 1, _lib_item(m, "movie")))
    if shows:
        rows = _lib_q("VideoLibrary.GetTVShows", {
            "properties": ["title", "art"],
            "filter": {"field": "title", "operator": "contains", "value": title},
            "limits": {"end": 30}}).get("tvshows") or []
        for s in rows:
            sc = _pick_lib_score(want, s.get("title"))
            if not sc:
                continue
            show = {"id": int(s.get("tvshowid") or 0), "title": s.get("title") or "",
                    "thumb": (s.get("art") or {}).get("poster") or ""}
            ep, _rs = _pick_episode(_lib_eps(show["id"], show))
            if ep:
                cands.append((sc, 0, _lib_item(ep, "episode", show)))
    cands.sort(key=lambda x: (-x[0], -x[1]))
    return cands


def _lib_find(title):
    """在本地媒体库里找这部片：电影按标题、剧按剧名。找不到返回 None。

    评分只认「精确 / 前缀 / 包含」三档；同分时电影优先于剧集 —— 口播的
    「播放第一滴血」这类句子绝大多数指电影。
    """
    cands = _lib_all(title)
    return cands[0][2] if cands else None


def _queue_following(item, rpc=None):
    """3.38：起播一集之后，把这部剧后面的集追加进播放队列（原生连播）。"""
    if not item or item.get("kind") != "episode" or not item.get("tvshowid"):
        return 0
    eps = _lib_eps(item["tvshowid"])
    key = (int(item.get("season") or 0), int(item.get("episode") or 0))
    after = [e for e in eps if (int(e.get("season") or 0), int(e.get("episode") or 0)) > key]
    if not after:
        return 0
    rpc = rpc or _kodi
    pid = None
    for _ in range(32):                  # 等播放器真的起来（最长 8 秒）
        pid = _player()
        if pid is not None:
            break
        time.sleep(0.25)
    if pid is None:
        return 0
    n = 0
    for e in after[:100]:
        try:
            rpc("Playlist.Add", {"playlistid": pid, "item": {"episodeid": int(e["episodeid"])}})
            n += 1
        except Exception:                # noqa: BLE001
            break
    if n:
        print("[xiaoi] 已把《%s》后面的 %d 集追加进播放队列" % (item.get("showtitle") or "", n),
              file=sys.stderr)
    return n


def _lib_play(item, resume, rpc=None):
    """按媒体库条目起播，返回 (ok, 原因, 片名)。

    续播走 `Player.Open` 的 `options.resume=true` —— 让 Kodi **直接从库里的
    记录点起播**，而不是「先从头开播、再 Seek 跳过去」。3.28 那套是后跳：
    得等出画面、等时间稳定在走才敢 Seek（否则被夹回原位），用户看到的是
    先播开头几秒再跳走（3.29 用户指出这不合理）。
    实测（CoreELEC 盒子/ARM）：`Open + options.resume` 后 14 秒到 10:09（记录点 602s），
    一次到位、无需任何 Seek。
    """
    rpc = rpc or _kodi
    if not item or not item.get("id"):
        return False, "媒体库里没有这部片", ""
    key = "movieid" if item.get("kind") == "movie" else "episodeid"
    label = str(item.get("label") or "")
    params = {"item": {key: int(item["id"])}}
    pos, dur = 0, int(item.get("total") or 0)
    if resume:
        rp = int(item.get("resume") or 0)
        # 记录点太靠前（<5s）或已到片尾（剩不到 15s）就不算续播，从头放
        if rp > 5 and (dur <= 0 or rp < dur - 15):
            params["options"] = {"resume": True}
            pos = rp
    _close_modal()                       # 系统对话框挂着时 Player.Open 会被 Kodi 拒绝（不报错、就是不起播）
    try:
        rpc("Player.Open", params)
    except Exception as exc:            # noqa: BLE001
        return False, "打开失败：%s" % str(exc)[:40], ""
    if pos:
        print("[xiaoi] 续播「%s」：Open 直接落在 %ds（options.resume）"
              % (label[:24], pos), file=sys.stderr)
    _last_write(label, "%s:%s" % (item.get("kind"), item.get("id")),
                label, pos, dur)
    if item.get("kind") == "episode":
        _SESSION["show"] = {"id": int(item.get("tvshowid") or 0),
                            "title": item.get("showtitle") or "", "thumb": item.get("thumb") or ""}
        try:
            if QUEUE_THREAD:
                threading.Thread(target=_queue_following, args=(item,), daemon=True,
                                name="xiaoi-queue").start()
            else:
                _queue_following(item)
        except Exception as exc:        # noqa: BLE001 —— 追加失败不影响起播
            print("[xiaoi] 追加后续集失败: %r" % (exc,), file=sys.stderr)
    return True, "", label


def _play_title(title, resume=False):
    """按片名点播 —— 只查 Kodi 本地媒体库，绝不搜索网盘（见本节铁律）。"""
    item = _lib_find(title)
    if not item:
        return False, "媒体库里没有「%s」" % title, ""
    return _lib_play(item, resume)


# --------------------------------------------------------------------------
# 3.38：影视点播的完整流程（原语音服务的 resolveLevel1Kodi / playKodiTVShow）
# --------------------------------------------------------------------------
_SESSION = {"t": 0.0, "cands": [], "title": "", "show": None}
# 起播后「把后面的集追加进队列」放后台线程做（等播放器起来最长 8 秒，不能拖住播报）；
# 回归测试置 False 走同步，好断言 Playlist.Add。
QUEUE_THREAD = True


def _session_alive():
    return bool(_SESSION["cands"]) and time.time() - _SESSION["t"] <= SESSION_SEC


def _current_show():
    """电视上正在播的那部剧（没在播 / 播的不是剧 → None）。"""
    pid = _player()
    if pid is None:
        return None
    try:
        it = (_kodi("Player.GetItem", {"playerid": pid, "properties": [
            "tvshowid", "showtitle", "season", "episode", "episodeid"]}) or {}).get("item") or {}
    except Exception:                   # noqa: BLE001
        return None
    if it.get("tvshowid") and it.get("showtitle"):
        return {"id": int(it["tvshowid"]), "title": str(it["showtitle"]),
                "season": int(it.get("season") or 0)}
    return None


def _play_show(show, resume=False, s=0, e=0, bare=False, part=0):
    """播一部剧：指定季 / 集就放那一集；否则按选集规则挑。回结果字典。

    part（「封神1」这种带部号的）：有第 N 季就从那一季挑，播报「第 N 部」。"""
    name = show.get("title") or ""
    if part and not s and not e:
        s = part
    eps = _lib_eps(show.get("id"), show)
    if not eps:
        return {"ok": False, "say": "媒体库里没有「%s」" % name, "label": name}
    seasons = sorted(set(int(x.get("season") or 0) for x in eps))
    pool = [x for x in eps if not s or int(x.get("season") or 0) == s]
    if s and not pool:
        return {"ok": False, "say": "《%s》没有第%d季" % (name, s), "label": name}
    if e:
        if not s and len(seasons) > 1:
            # 只说了第几集：优先当前季，其次是第 1 季，再次是任何有这一集的季
            cur = _current_show() or _SESSION.get("show") or {}
            for sn in [cur.get("season"), 1] + seasons:
                if sn and any(int(x.get("season") or 0) == sn and
                              int(x.get("episode") or 0) == e for x in eps):
                    s = int(sn)
                    break
        pool = [x for x in eps if int(x.get("episode") or 0) == e and
                (not s or int(x.get("season") or 0) == s)]
        if not pool:
            return {"ok": False, "say": "《%s》没有第%d集" % (name, e), "label": name}
        ep, resume = pool[0], resume
    else:
        ep, resume = _pick_episode(pool)
        if not ep:
            return {"ok": False, "say": "媒体库里没有「%s」" % name, "label": name}
    item = _lib_item(ep, "episode", show)
    ok, why, label = _lib_play(item, resume)
    if not ok:
        return {"ok": False, "say": why, "label": name}
    if bare:
        say = "正在电视为您播放第%d集" % item["episode"]
    elif part:
        say = "正在电视为您播放第%d部《%s》" % (part, name)
    elif len(seasons) > 1:
        say = "正在电视为您播放《%s》第%d季第%d集" % (name, item["season"], item["episode"])
    else:
        say = "正在电视为您播放《%s》第%d集" % (name, item["episode"])
    return {"ok": True, "say": say, "label": label}


def _play_cand(cand, resume=False, s=0, e=0, part=0, show=None):
    """播一个候选（电影 or 剧）。"""
    _sc, _pr, item = cand
    if item.get("kind") == "movie":
        ok, why, label = _lib_play(item, resume)
        if ok:
            if part:
                say = "正在电视为您播放第%d部《%s》" % (part, label)
            elif resume:
                say = "正在电视为您继续播放《%s》" % label
            else:
                say = "正在电视为您播放《%s》" % label
        else:
            say = why
        return {"ok": ok, "say": say, "label": label}
    if show is None:
        show = {"id": item.get("tvshowid"), "title": item.get("showtitle"), "thumb": item.get("thumb")}
    return _play_show(show, resume, s, e, part=part)


def candidates(sid):
    """读回最近一次写到电视端候选列表的会话；sid 对不上 / 读不到一律回空字典。

    3.38 补：采集进程与 Kodi 里的 plugin 入口可能是两处部署、不在同一目录（小主机 就是
    systemd 托管的 /storage/elec-monitor + addon 目录各一份），所以采集进程还会把这个
    会话经 ``/api/xiaoai/candidates`` 交出去 —— plugin 那边本地读不到就向它要。"""
    try:
        with open(CAND_PATH, "r", encoding="utf-8") as f:
            obj = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(obj, dict) or str(obj.get("sid")) != str(sid):
        return {}
    return obj


def _tv_candidates(cands, title):
    """把候选列表写到文件，让电视弹出来（Kodi 的 Videos 窗口里列出来，遥控器能选）。"""
    items = []
    for _sc, _pr, it in cands[:20]:
        items.append({"kind": it.get("kind"), "id": it.get("id"), "label": it.get("label"),
                      "thumb": it.get("thumb") or "", "resume": it.get("resume") or 0,
                      "total": it.get("total") or 0,
                      "tvshowid": it.get("tvshowid") or 0, "showtitle": it.get("showtitle") or ""})
    _SESSION.update(t=time.time(), cands=items, title=title)
    sid = int(time.time() * 1000) % 1000000007
    try:
        data_dir.ensure()
        tmp = CAND_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"sid": sid, "title": title, "items": items}, f, ensure_ascii=False)
        os.chmod(tmp, 0o600)
        os.replace(tmp, CAND_PATH)
    except OSError as exc:
        print("[xiaoi] 候选列表写盘失败: %r" % (exc,), file=sys.stderr)
    url = "plugin://service.elecmonitor/?action=candidates&sid=%d" % sid
    _close_modal()
    try:
        _kodi("GUI.ActivateWindow", {"window": "videos", "parameters": [url]}, timeout=6)
    except Exception:                   # noqa: BLE001 —— JSON-RPC 不认就退回 Built-in
        _run_builtin('ActivateWindow(Videos, "%s", return)' % url)


def _play_intent(it):
    """影视点播意图 → 结果字典 {ok, say, label, pending}。只查 Kodi 媒体库（3.28 铁律）。"""
    title, resume = it.get("title") or "", bool(it.get("resume"))
    s, e = int(it.get("s") or 0), int(it.get("e") or 0)
    clean, ts, te = _split_title(title)
    s, e = s or ts, e or te
    title = clean or title
    tries = _series_tries(title)
    for i, (q, part) in enumerate(tries):
        last = (i == len(tries) - 1)
        cands = _lib_all(q)
        exact = [c for c in cands if c[0] == 3]
        if exact and not (last and part):
            return _play_cand(exact[0], resume, s, e, part)
        if not last or not cands:
            continue
        if part:
            # 「封神1」：库里叫《封神第一部》—— 按「主干 + 第N部」再对一次（中文数字归一）；
            # 「功夫熊猫二」：库里叫《功夫熊猫2》且另有一部就叫《功夫熊猫》—— 按「主干 + 数字」也对
            key, tkey = _part_of("%s第%d部" % (q, part)), _part_of(title)
            same = [c for c in cands if c[2].get("kind") == "movie" and
                    (_part_of(c[2].get("label") or "") in (key, tkey))]
            if same:
                return _play_cand(same[0], resume, s, e, part)
            shows = [c for c in exact if c[2].get("kind") == "episode"]
            if shows and not s and not e:
                return _play_show({"id": shows[0][2].get("tvshowid"),
                                   "title": shows[0][2].get("showtitle")}, resume, part)
        if exact:
            return _play_cand(exact[0], resume, s, e, part)
        if len(cands) == 1:
            return _play_cand(cands[0], resume, s, e, part)
        # 多个候选：电视上列出来 + 音箱提示「可以说第几个」（会话保留 SESSION_SEC 秒）
        _tv_candidates(cands, title)
        return {"ok": True, "say": "为您找到以下相关影片，您可以说播放第几个，或用遥控器选择",
                "label": title, "pending": True}
    return {"ok": False, "say": "媒体库里没有「%s」" % title, "label": title}


def _play_select(idx):
    """「第N个 / 最后一个 / 倒数第N个」→ 选电视列表里的第几项。"""
    cands = _SESSION["cands"]
    i = idx - 1 if idx > 0 else len(cands) + idx
    if i < 0 or i >= len(cands):
        said = ("倒数第%d个" % -idx) if idx < 0 else ("第%d个" % idx)
        return {"ok": False, "say": "没有%s，可以说第一个到第%d个" % (said, len(cands)), "label": ""}
    it = dict(cands[i])
    _SESSION["cands"] = []
    if it.get("kind") == "movie":
        res = _play_cand((3, 1, it), True)
    else:
        res = _play_show({"id": it.get("tvshowid"), "title": it.get("showtitle")}, True)
    return res


def _play_episode_switch(s, e):
    """不带片名的「第X季第Y集」：电视上正在播的剧（或刚点播的那部）跳到那一集。"""
    show = _current_show() or _SESSION.get("show")
    if not show or not show.get("id"):
        return {"ok": False, "say": "现在没有在播放剧集，可以说「播放 片名」点播", "label": ""}
    return _play_show(show, s=s, e=e, bare=True)


# 3.29：这里原来有 `_time_of` / `_seek_when_ready` / `_resume_async` ——
# 那套是「先从头 Open、再后台等画面稳定后 Seek 跳到记录点」。用户明确说这个
# 顺序不合理（观感就是先播开头再跳走），续播已改成 Player.Open 的
# `options.resume=true` 一次到位，这三个函数连同后台线程一并删除。


def _replay_last():
    """没播放器时的「继续播放」：取媒体库里最近播放的那一条，接上记录点。

    只认媒体库的 lastplayed / resume（见本节铁律），不再读 voice_history.json
    那套旧记录 —— 那里面存的是网盘文件号，现在已经没有意义。
    """
    pool = []
    for method, kind, key in (("VideoLibrary.GetMovies", "movie", "movies"),
                              ("VideoLibrary.GetEpisodes", "episode", "episodes")):
        props = list(_LIB_MOVIE if kind == "movie" else _LIB_EP)
        rows = _lib_q(method, {"properties": props,
                               "sort": {"method": "lastplayed",
                                        "order": "descending"},
                               "limits": {"end": 4}}).get(key) or []
        for r in rows:
            it = _lib_item(r, kind)
            if it["resume"] > 5 or int(r.get("playcount") or 0) > 0:
                pool.append((str(r.get("lastplayed") or ""), it))
    pool.sort(key=lambda x: x[0], reverse=True)
    for _lp, it in pool[:3]:
        ok, _why, _label = _lib_play(it, True)
        if ok:
            return True, ""
    # 库里的最近播放都被清过：退回「上次点播的片名」再查一次库
    last = _last_read()
    name = str(last.get("name") or last.get("title") or "")
    if name:
        ok, _why, _label = _play_title(name, True)
        if ok:
            return True, ""
    return False, "现在没有在播放，说「播放 片名」可以直接点播"

# --------------------------------------------------------------------------
# 命中与执行
# --------------------------------------------------------------------------
def _norm(s):
    return re.sub(r"[\s,，。.、!！?？~～]+", "", str(s or "")).lower()


def match(query, enforce_prefix=True):
    """按关键词找一条指令；多关键词命中时取最长的那条（更具体优先）。"""
    c = _cfg()
    q = str(query or "").strip()
    prefix = str(c.get("prefix") or "").strip()
    if prefix and q.startswith(prefix):
        q = q[len(prefix):].strip()
    elif prefix and enforce_prefix:
        return None
    qn = _norm(q)
    if not qn:
        return None
    best, best_len = None, 0
    for k in c.get("keymaps") or []:
        if k.get("enabled") is False:
            continue
        for w in k.get("keywords") or []:
            wn = _norm(w)
            if wn and wn in qn and len(wn) > best_len:
                best, best_len = k, len(wn)
    return best


def _res(**kw):
    out = {"ok": True, "matched": True, "name": "", "action": "", "tts": "",
           "done": False, "message": ""}
    out.update(kw)
    return out


def _speak(out, speak):
    """结果字典里的 say → 真的念出来（tts 自带「播报前压制 + 播报后追杀」）。"""
    text = str(out.get("say") or "")
    return tts(text) if (speak and text) else False


def _do_keymap(k, speak):
    act = str(k.get("action") or "")
    ok, why = run_action(act, k.get("cmd") or "")
    say = str(k.get("tts") or "")
    if not say and ok and act in PRESET_TTS:
        say = PRESET_TTS[act]                 # 预设动作：没配播报就用预设自带的
    spoken = tts(say) if (speak and say) else False
    return _res(name=k.get("name"), action=act, tts=say if spoken else "",
                done=ok, message=why)


def _do_play(it, speak):
    out = _play_intent(it)
    ok = bool(out.get("ok"))
    return _res(name="播放「%s」" % (out.get("label") or it.get("title") or ""),
                action="play_title", tts=out.get("say") if _speak(out, speak) else "",
                done=ok, message="" if ok else out.get("say"))


def _do_select(idx, speak):
    out = _play_select(idx)
    said = ("倒数第%d个" % -idx) if idx < 0 else ("第%d个" % idx)
    ok = bool(out.get("ok"))
    return _res(name="播放" + said, action="select_index",
                tts=out.get("say") if _speak(out, speak) else "",
                done=ok, message="" if ok else out.get("say"))


def _do_episode(it, speak):
    s, e = int(it.get("s") or 0), int(it.get("e") or 0)
    out = _play_episode_switch(s, e)
    ok = bool(out.get("ok"))
    return _res(name="播放" + (("第%d季" % s) if s else "") + "第%d集" % e,
                action="episode_switch",
                tts=out.get("say") if _speak(out, speak) else "",
                done=ok, message="" if ok else out.get("say"))


def handle(query, speak=True, enforce_prefix=True):
    """一句话进来（已说完）：命中就「先压制音箱 → 执行 → 播报」。

    3.38 起顺序与原语音服务的 checkOnce 一致：
      1. 先看意图 —— 序号选择（有候选会话时）/ 分集切换 / 影视点播（片名只查本地
         媒体库，3.28 铁律）；带片名的句子比「播放」这个关键词更具体，必须先判；
      2. 都不是再按关键词匹配指令表；
      3. 命中的**第一步**就是压制音箱自己的播放（否则小爱会把「播放某某」当成
         自己的音频搜索，播起喜马拉雅并且一直放）；
      4. 执行 → 播报。
    """
    q = _strip_prefix(query, enforce_prefix)
    it = parse_intent(q) if q else None
    if it and it.get("kind") == "select" and not _session_alive():
        it = None                            # 没有待选的候选：「第N个」不当指令
    if it is None:
        k = match(query, enforce_prefix=enforce_prefix)
        if not k:
            return {"ok": True, "matched": False}
        it = {"kind": "keymap", "k": k}
    _suppress_async()                       # 命中：立刻开始掐音箱的原生播放
    try:
        kind = it.get("kind")
        if kind == "keymap":
            return _do_keymap(it["k"], speak)
        if kind == "select":
            return _do_select(int(it.get("idx") or 0), speak)
        if kind == "episode":
            return _do_episode(it, speak)
        return _do_play(it, speak)
    except Exception as exc:                # noqa: BLE001 —— 执行失败要说人话，不抛栈
        print("[xiaoi] 执行失败: %r" % (exc,), file=sys.stderr)
        return _res(name=it.get("raw") or "", action="error",
                    tts="执行出错，请再说一遍" if _speak({"say": "执行出错，请再说一遍"}, speak) else "",
                    done=False, message=str(exc)[:80])


def test(query):
    """面板里「说一句试试」：手动触发，不受「停用」开关限制。"""
    c = _cfg()
    if not (c.get("user_id") and c.get("service_token")):
        raise XiaoAiError("还没登录小米账号")
    res = handle(query, speak=True, enforce_prefix=False)
    res["ok"] = True
    return res


# --------------------------------------------------------------------------
# 轮询线程
# --------------------------------------------------------------------------
_state = {"last_ts": 0, "dev": None, "seen": {}, "last_poll": 0,
          "latest": None, "heard": None}
# 调试用：把一句话当成「刚刚听到」塞进下一次轮询（/api/xiaoai/inject）。
# 走的是和真语音完全相同的一条路：匹配 → 去重 → 动作 → 播报。
_inject = []
_baseline = {"ts": 0}
_started = False
_thread = None
_import_tried = False


def _baseline_reset():
    _state["last_ts"] = 0
    _state["dev"] = None
    _state["seen"] = {}
    _state["last_poll"] = 0


def inject(query):
    """把一句话当成「刚说完」排进下一轮（只给排障用，不落盘、不进指令表）。"""
    q = str(query or "").strip()
    if not q:
        raise XiaoAiError("说点什么再试")
    _inject.append({"__inj": True, "time": int(time.time() * 1000), "query": q})
    return {"ok": True, "queued": len(_inject)}


def _poll_once():
    c = _cfg()
    if not c.get("enabled"):
        return
    if not (c.get("user_id") and c.get("service_token")):
        return
    dev = c.get("device") or {}
    hw = dev.get("hardware") or ""
    did = dev.get("id") or ""
    if not did:
        return
    key = (c.get("user_id"), did)
    now = int(time.time() * 1000)
    if _state["dev"] != key:
        # 换了音箱 / 刚起来：先把水位放在此刻，不去补放它积压的旧口令
        _state["dev"] = key
        _state["last_ts"] = now
        _state["last_poll"] = now
        return
    prev = _state.get("last_poll") or 0
    _state["last_poll"] = now
    # 3.26：这里原来拿「最后一条语音的时间」和 now 比，空闲超过 10 分钟就把
    # 每一轮都当成「刚睡醒」直接 return —— 池子里的口令全被吞。改成看
    # 「上一次轮询的时刻」：只有线程真的断档过（休眠唤醒 / 卡死）才是睡醒。
    if prev and now - prev > STALE_MS:
        _state["last_ts"] = now
        return
    last = _state["last_ts"] or now
    _t0 = time.time()
    recs = conversation(hw, now)
    _state["last_ms"] = int((time.time() - _t0) * 1000)
    _state["polls"] = int(_state.get("polls") or 0) + 1
    if not recs and _cloud_log["t"] >= _t0:
        _state["fails"] = int(_state.get("fails") or 0) + 1     # 这一轮云端报了错（999 / 超时…）
    # 面板上「最近听到」：云端这条记录是判断「到底有没有听到」的唯一硬证据，
    # 所以不论这轮是否消费，都先把最新一条记下来（3.26）
    if recs:
        try:
            nb = max(recs, key=lambda r: int(r.get("time") or 0))
            _state["latest"] = {"q": str(nb.get("query") or ""),
                                "t": int(nb.get("time") or 0)}
        except (TypeError, ValueError):
            pass
    inj = list(_inject)
    if inj:
        del _inject[:]
        recs = list(recs) + inj
    fresh = []
    floor = now - 15000                     # 网络抖动恢复后，别补放很久以前的旧口令
    for r in recs:
        try:
            t = int(r.get("time") or 0)
        except (TypeError, ValueError):
            continue
        if not (t > last or r.get("__inj")):
            continue
        if t < floor:
            continue
        fresh.append((t, str(r.get("query") or "")))
    fresh.sort()
    for t, q in fresh:
        _state["last_ts"] = max(_state["last_ts"], t)
        if not q:
            continue
        qn = _norm(q)
        hit = _state["seen"].get(qn, 0)
        if time.time() - hit < DEDUPE_SEC:
            continue
        _state["seen"][qn] = time.time()
        # 3.38：执行交给执行线程（查库 + 起播 + 播报要几秒，不能占着轮询线程）
        _exec_put(t, q)
    # 关键：无论这轮有没有新消息，水位都推到此刻。否则长时间空闲后
    # 水位一直停在启动时刻，下一句话会被当成「积压的旧口令」过滤掉。
    _state["last_ts"] = max(_state["last_ts"], now)


# 3.38：执行线程。轮询线程只负责「取话 → 去重 → 入队」，查库 / 起播 / 播报 /
# 压制都在这里按顺序做（原语音服务是 go func()，同理：不阻塞轮询）。
_EXEC = {"q": queue.Queue(), "thread": None, "idle": threading.Event()}
_EXEC["idle"].set()


def _exec_run(t, q):
    try:
        res = handle(q)
        _state["heard"] = {"q": q, "t": t, "matched": bool(res.get("matched"))}
        if res.get("matched"):
            print("[xiaoi] %s -> %s (%s)" % (q, res.get("name"),
                                             "ok" if res.get("done") else res.get("message")),
                  file=sys.stderr)
        else:
            # 3.26：未命中也要留痕 —— 否则「听到了但没动」和「根本没听到」
            # 在日志里长得一样，排障只能靠猜。
            print("[xiaoi] %s -> 未命中（检查指令表关键词 / 唤醒前缀）" % q,
                  file=sys.stderr)
    except Exception as exc:                # noqa: BLE001
        print("[xiaoi] 执行失败: %r" % (exc,), file=sys.stderr)


def _exec_worker():
    q = _EXEC["q"]
    while True:
        item = q.get()
        try:
            _exec_run(item[0], item[1])
        finally:
            if q.empty():
                _EXEC["idle"].set()


def _exec_put(t, q):
    _EXEC["idle"].clear()
    _EXEC["q"].put((t, q))
    if _EXEC["thread"] is None or not _EXEC["thread"].is_alive():
        _EXEC["thread"] = threading.Thread(target=_exec_worker, name="xiaoi-exec", daemon=True)
        _EXEC["thread"].start()


def _exec_wait(timeout=6.0):
    """等执行线程把排队的句子做完（测试 / 排障用）。"""
    return _EXEC["idle"].wait(timeout)


def _loop():
    """固定节拍（对齐 Go 的 time.NewTicker(1.3s)）：先立刻查一次，再按节拍查；
    某一轮超时太久就丢掉错过的拍子，不补发。"""
    tick = time.monotonic()
    while True:
        try:
            _poll_once()
        except Exception as exc:            # noqa: BLE001
            print("[xiaoi] 轮询异常: %r" % (exc,), file=sys.stderr)
        now = time.monotonic()
        tick = max(tick + POLL_SEC, now)      # Ticker 语义：落后了只补一拍
        time.sleep(max(0.02, tick - now))


def start():
    global _started, _thread
    with _LOCK:
        if _started:
            return
        _started = True
    c = _cfg()
    if c.get("enabled"):
        _state["last_ts"] = int(time.time() * 1000)
        _state["last_poll"] = int(time.time() * 1000)
    _thread = threading.Thread(target=_loop, name="xiaoi-poll", daemon=True)
    _thread.start()
    # 开机后等系统喘口气，再尝试一次性接管本机原有会话（只此一次，失败就等用户扫码）
    threading.Thread(target=_boot_import, name="xiaoi-import", daemon=True).start()


def _boot_import():
    time.sleep(8)
    try:
        status()
    except Exception:                       # noqa: BLE001
        pass


# --------------------------------------------------------------------------
# 一次性接管：没配过账号时，把巨库已登录的会话（含 passToken）接过来，
# 之后完全由本插件自己续期。探测失败就跳过 —— 不给「必须装巨库」留任何依赖。
# --------------------------------------------------------------------------
def import_from_juku(timeout=1.5):
    """没配过账号时，把本机原有语音服务的登录会话（含 passToken）接过来。

    只读它两个接口（config / cookie），拿到就走自己的链路；探测失败（没装、没在跑）
    直接返回 None —— 不给「必须装巨库」留任何依赖。用户明确说过以后会删掉它。
    """
    c = _cfg()
    if c.get("logged_out") or (c.get("user_id") and c.get("service_token")):
        return None
    try:
        cfg = json.loads(_clean(_open(JUKU_API + "/api/xiaoai/config", timeout=timeout)))
        obj = json.loads(_clean(_open(JUKU_API + "/api/xiaoai/cookie", timeout=timeout)))
    except Exception:                       # noqa: BLE001
        return None
    ck = parse_cookie(obj.get("cookie") or "")
    if not ck.get("userId") or not ck.get("serviceToken"):
        return None
    # 先把音箱选到它原来用的那台，再登录（登录里会按 device_id 选设备）
    if cfg.get("device_id"):
        _patch(device_id=str(cfg.get("device_id")))
    try:
        res = login_cookie("userId=%s; serviceToken=%s; passToken=%s"
                           % (ck["userId"], ck["serviceToken"], ck.get("passToken", "")))
    except Exception:                       # noqa: BLE001
        return None
    patch = {}
    km = _sanitize_keymaps(cfg.get("keymaps"))
    if km:
        patch["keymaps"] = km
    if "enabled" in cfg:
        patch["enabled"] = bool(cfg.get("enabled"))
    if cfg.get("prefix") is not None:
        patch["prefix"] = str(cfg.get("prefix") or "")[:16]
    if patch:
        _patch(**patch)
    print("[xiaoi] 已接管本机原有语音服务的登录会话（含 passToken）与指令表",
          file=sys.stderr)
    return res


# --------------------------------------------------------------------------
# 对前端的一份视图
# --------------------------------------------------------------------------
def hint():
    """启动日志用：只看本地配置，不联网、不触发接管。"""
    c = _cfg()
    return (bool(c.get("user_id") and c.get("service_token")),
            str((c.get("device") or {}).get("name") or ""),
            c.get("enabled") is True)


def status():
    c = _cfg()
    # 第一次打开面板、又没有账号时，尝试一次性接管本机原有会话（没装就跳过）
    global _import_tried
    if not (c.get("user_id") and c.get("service_token")) and not c.get("logged_out") \
            and not _import_tried:
        _import_tried = True
        try:
            import_from_juku()
        except Exception:                   # noqa: BLE001
            pass
        c = _cfg()
    uid = str(c.get("user_id") or "")
    tok = c.get("service_token") or ""
    dev = c.get("device") or {}
    return {
        "ok": True,
        "backend": BACKEND,
        "logged_in": bool(uid and tok),
        "user_id": uid,
        "device": dev,
        "devices": c.get("devices") or [],
        # 默认关：一个账号下可能有好几台盒子都装了这个插件，默认开会「一句话三台一起动」
        "enabled": c.get("enabled") is True,
        "prefix": str(c.get("prefix") or ""),
        "keymaps": c.get("keymaps") or default_keymaps(),
        # 3.38：Keymap 预设（分类下拉）/ 保留词 / 自定义 Kodi 命令上限
        "keymapCategories": [
            {"category": cid, "name": name,
             "actions": [{"action": a[0], "name": a[1], "cmd": a[2], "tts": a[3],
                          "keywords": list(PRESET_KEYS.get(a[0], []))}
                         for a in acts]}
            for cid, name, acts in PRESETS],
        "reservedKeywords": list(RESERVED_KEYWORDS),
        "actions": list(ACTIONS),
        # 3.26 排障用：轮询线程活没活、云端最近听到哪句、插件最后消费了哪句。
        # 面板靠它区分「根本没听到」和「听到了但没匹配」。
        "poll": {
            "alive": bool(_thread and _thread.is_alive()),
            "latest": _state.get("latest"),
            "heard": _state.get("heard"),
            "last_ts": int(_state.get("last_ts") or 0),
            "period": POLL_SEC,
            "cloud_err": (_cloud_log["msg"] if time.time() - _cloud_log["t"] < 120 else ""),
            "last_ms": _state.get("last_ms") or 0,
            "polls": int(_state.get("polls") or 0),
            "fails": int(_state.get("fails") or 0),
        },
    }


def save_config(body):
    """面板「保存」：开关 / 唤醒前缀 / 音箱 / 指令表，一次落盘。"""
    body = body if isinstance(body, dict) else {}
    patch = {}
    if "enabled" in body:
        patch["enabled"] = bool(body.get("enabled"))
    if "prefix" in body:
        patch["prefix"] = str(body.get("prefix") or "").strip()[:16]
    if "device_id" in body:
        did = str(body.get("device_id") or "").strip()
        if did:
            patch["device_id"] = did
            pick = None
            for d in _cfg().get("devices") or []:
                if d.get("id") == did:
                    pick = d
                    break
            if pick is None:
                # 3.25：缓存的设备表可能过期（刚重新读取过 / 换了账号）。
                # 找不到就现问一次云端；这一步失败也不该让整单保存失败。
                try:
                    lst = device_list()
                except XiaoAiError:
                    lst = []
                for d in lst:
                    if d.get("id") == did:
                        pick = d
                        break
                if lst:
                    patch["devices"] = lst
            if pick:
                patch["device"] = pick
    if "keymaps" in body:
        rows = _sanitize_keymaps(body.get("keymaps"))
        # 3.38：自定义规则的关键词校验（过短 / 撞保留词 / 与别的规则重复）
        _validate_keymaps(rows, _cfg().get("keymaps"))
        patch["keymaps"] = rows
    if patch:
        _patch(**patch)
        _baseline_reset()
    return {"ok": True}
